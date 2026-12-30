"""Read-only SQL loaders for quant deep analytics (analytics import-linter compliant).

No writes to any table. Cycle PnL and marks come from PostgresAnalyticsService._load_account_cycles
(which already enforces cash_ledger / position_ledger identity per cycle).
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

import yaml
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Connection

from moex_agent.analytics.ledger_commissions import (
    allocate_order_commission_to_fills,
    load_ledger_order_commissions,
)
from moex_agent.analytics.quant_cycles import enrich_cycle
from moex_agent.analytics.quant_regime import (
    compute_market_regime_from_daily,
    wilder_atr_series,
)
from moex_agent.analytics.quant_stats import ZERO, money_str
from moex_agent.analytics.service import PostgresAnalyticsService
from moex_agent.analytics.strategy_trio_report import _equity_at, _uid_meta_and_lots
from moex_agent.analytics.trades import LogicalTrade

MSK = ZoneInfo("Europe/Moscow")
AUTO_STOP_CODE_VERSION = "autostop-trio-v1"


def _dec(v: Any) -> Decimal | None:
    if v is None:
        return None
    return v if isinstance(v, Decimal) else Decimal(str(v))


def _dt_utc(v: datetime) -> datetime:
    return v.astimezone(UTC) if v.tzinfo is not None else v.replace(tzinfo=UTC)


def find_quant_config_file(name: str) -> Path | None:
    repo_root = Path(__file__).resolve().parents[3]
    for cand in (
        Path("config") / name,
        Path("/app/config") / name,
        Path("/opt/investing/config") / name,
        repo_root / "config" / name,
    ):
        if cand.is_file():
            return cand
    return None


def load_kernel_risk_limits_snapshot() -> dict[str, Any]:
    path = find_quant_config_file("risk_limits.yaml")
    if path is None:
        return {
            "available": False,
            "note_ru": "Файл config/risk_limits.yaml не найден на диске сервера.",
        }
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {"available": False, "note_ru": "risk_limits.yaml не является mapping."}
    keys = (
        "version",
        "notes",
        "risk_per_trade_max",
        "max_daily_loss",
        "max_dd_kill",
        "max_dd_warn",
        "gross_leverage_max",
        "max_ticker",
        "max_sector",
        "min_free_cash",
        "max_abs_net_exposure",
        "short_enabled",
        "signal_cooldown_seconds",
        "max_price_deviation_bps",
        "max_order_notional",
    )
    out = {k: raw.get(k) for k in keys}
    out["available"] = True
    out["source_file"] = str(path)
    return out


def load_sector_map(conn: Connection, as_of: datetime) -> dict[str, str]:
    from moex_agent.data.moex_sectors import SECTOR_INDICES

    sector_codes = [c for c, _ in SECTOR_INDICES]
    rows = conn.execute(
        text(
            "SELECT h.index_code, h.ticker FROM index_constituents_history h"
            " JOIN (SELECT index_code, MAX(available_ts) AS max_av FROM index_constituents_history"
            "       WHERE available_ts <= :now GROUP BY index_code) latest"
            " ON latest.index_code = h.index_code AND latest.max_av = h.available_ts"
            " WHERE h.index_code IN :codes"
        ).bindparams(bindparam("codes", expanding=True)),
        {"codes": sector_codes, "now": as_of},
    ).fetchall()
    by_code: dict[str, list[str]] = {}
    for r in rows:
        by_code.setdefault(str(r[0]), []).append(str(r[1]))
    sector_by_ticker: dict[str, str] = {}
    for code, label in SECTOR_INDICES:
        for t in by_code.get(code, []):
            if code == "MOEXTL" or t not in sector_by_ticker:
                sector_by_ticker[t] = label

    inst_rows = conn.execute(
        text("SELECT ticker, sector FROM instruments WHERE sector IS NOT NULL")
    ).fetchall()
    for r in inst_rows:
        t = str(r[0])
        if t not in sector_by_ticker and r[1]:
            sector_by_ticker[t] = str(r[1])
    return sector_by_ticker


def load_session_close_by_date(conn: Connection) -> dict[str, time]:
    rows = conn.execute(
        text(
            "SELECT calendar_date, MAX(end_ts) AS end_ts FROM session_intervals"
            " WHERE session_profile = 'main' AND interval_type = 'MAIN'"
            " GROUP BY calendar_date"
        )
    ).fetchall()
    out: dict[str, time] = {}
    for r in rows:
        end_ts = _dt_utc(r[1]).astimezone(MSK)
        d_val = r[0].isoformat() if hasattr(r[0], "isoformat") else str(r[0])
        out[d_val] = end_ts.time()
    return out


def load_mcftr_daily(conn: Connection, as_of: datetime) -> list[dict[str, Any]]:
    rows = (
        conn.execute(
            text(
                "SELECT b.start_ts, b.end_ts, b.available_ts, b.open, b.high, b.low, b.close"
                " FROM bars b JOIN instruments i ON i.instrument_uid = b.instrument_uid"
                " WHERE i.ticker = 'MCFTR' AND b.timeframe = '1d' AND b.is_stale = FALSE"
                " AND b.end_ts <= :as_of ORDER BY b.start_ts ASC, b.ingested_at ASC"
            ),
            {"as_of": as_of},
        )
        .mappings()
        .all()
    )
    merged: dict[datetime, dict[str, Any]] = {}
    for r in rows:
        st = _dt_utc(r["start_ts"])
        merged[st] = {
            "start_ts": st,
            "end_ts": _dt_utc(r["end_ts"]),
            "available_ts": _dt_utc(r["available_ts"]),
            "open": _dec(r["open"]),
            "high": _dec(r["high"]),
            "low": _dec(r["low"]),
            "close": _dec(r["close"]),
        }
    return [merged[k] for k in sorted(merged)]


def load_5m_bars_map(
    conn: Connection,
    uids: Sequence[str],
    min_end_ts: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    unique_uids = sorted({str(u) for u in uids if u})
    if not unique_uids:
        return {}
    out: dict[str, dict[datetime, dict[str, Any]]] = {u: {} for u in unique_uids}
    for start_i in range(0, len(unique_uids), 2000):
        chunk = unique_uids[start_i : start_i + 2000]
        sql = (
            "SELECT instrument_uid, start_ts, end_ts, available_ts, open, high, low, close, volume_lots"
            " FROM bars WHERE timeframe = '5m' AND is_stale = FALSE AND volume_lots > 0"
            " AND instrument_uid IN :uids"
        )
        params: dict[str, Any] = {"uids": chunk}
        if min_end_ts is not None:
            sql += " AND end_ts >= :min_end"
            params["min_end"] = min_end_ts
        sql += " ORDER BY instrument_uid, start_ts ASC, ingested_at ASC"
        stmt = text(sql).bindparams(bindparam("uids", expanding=True))
        for r in conn.execute(stmt, params).mappings():
            uid = str(r["instrument_uid"])
            st = _dt_utc(r["start_ts"])
            out[uid][st] = {
                "instrument_uid": uid,
                "start_ts": st,
                "end_ts": _dt_utc(r["end_ts"]),
                "available_ts": _dt_utc(r["available_ts"]),
                "open": _dec(r["open"]),
                "high": _dec(r["high"]),
                "low": _dec(r["low"]),
                "close": _dec(r["close"]),
                "volume_lots": int(r["volume_lots"]),
            }
    return {uid: [m[k] for k in sorted(m)] for uid, m in out.items() if m}


def _chunks(seq: Sequence[Any], size: int) -> list[list[Any]]:
    return [list(seq[i : i + size]) for i in range(0, len(seq), size)]


def _load_orders_map(conn: Connection, order_uuids: Sequence[UUID]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    uniq = sorted(set(order_uuids), key=str)
    if not uniq:
        return out
    sql = """
SELECT o.order_uuid, o.intent_id, o.status AS order_status, o.qty_lots AS order_qty_lots,
       o.filled_qty_lots, o.limit_price AS order_limit_price, o.created_at AS order_created_at,
       oi.signal_id, oi.side, oi.position_effect, oi.qty_lots AS intent_qty_lots,
       oi.limit_price AS intent_limit_price, oi.created_at AS intent_created_at,
       s.code_version, s.strategy_id, s.direction AS signal_direction, s.invalidation_price,
       s.ref_price AS signal_ref_price, s.max_entry_price, s.min_entry_price,
       s.invalidation_note, s.risk_budget_rub, s.horizon_seconds, s.evidence_refs,
       rd.autonomy, rd.qty_lots AS risk_qty_lots, rd.approved AS risk_approved,
       rd.rule_codes, rd.decision_id, rd.limit_price AS risk_limit_price
FROM orders o
JOIN order_intents oi ON oi.intent_id = o.intent_id
LEFT JOIN signals s ON s.signal_id = oi.signal_id
JOIN risk_decisions rd ON rd.decision_id = oi.risk_decision_id
WHERE o.order_uuid IN :ouuids
"""
    for chunk in _chunks(uniq, 2000):
        stmt = text(sql).bindparams(bindparam("ouuids", expanding=True))
        for r in conn.execute(stmt, {"ouuids": chunk}).mappings():
            d = dict(r)
            out[str(d["order_uuid"])] = d
    return out


def _fallback_open_order(
    conn: Connection,
    account_id: str,
    instrument_uid: str,
    opened_at: datetime,
    closed_at: datetime | None,
) -> dict[str, Any] | None:
    sql = """
SELECT o.order_uuid, o.intent_id, o.status AS order_status, o.qty_lots AS order_qty_lots,
       o.filled_qty_lots, o.limit_price AS order_limit_price, o.created_at AS order_created_at,
       oi.signal_id, oi.side, oi.position_effect, oi.qty_lots AS intent_qty_lots,
       oi.limit_price AS intent_limit_price, oi.created_at AS intent_created_at,
       s.code_version, s.strategy_id, s.direction AS signal_direction, s.invalidation_price,
       s.ref_price AS signal_ref_price, s.max_entry_price, s.min_entry_price,
       s.invalidation_note, s.risk_budget_rub, s.horizon_seconds, s.evidence_refs,
       rd.autonomy, rd.qty_lots AS risk_qty_lots, rd.approved AS risk_approved,
       rd.rule_codes, rd.decision_id, rd.limit_price AS risk_limit_price
FROM order_intents oi
JOIN orders o ON o.intent_id = o.intent_id
LEFT JOIN signals s ON s.signal_id = oi.signal_id
JOIN risk_decisions rd ON rd.decision_id = oi.risk_decision_id
WHERE oi.account_id = :a AND oi.instrument_uid = :u AND oi.position_effect = 'OPEN'
  AND o.filled_qty_lots > 0 AND oi.created_at >= :from_ts AND oi.created_at <= :to_ts
ORDER BY oi.created_at ASC LIMIT 1
"""
    end_ts = closed_at if closed_at is not None else datetime.now(UTC)
    r = (
        conn.execute(
            text(sql),
            {
                "a": account_id,
                "u": instrument_uid,
                "from_ts": opened_at - timedelta(120),
                "to_ts": end_ts + timedelta(60),
            },
        )
        .mappings()
        .first()
    )
    return dict(r) if r is not None else None


def _load_approvals_for_signals(
    conn: Connection, signal_ids: Sequence[UUID], from_ts: datetime | None
) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    by_signal: dict[str, list[dict[str, Any]]] = {}
    uniq_sids = sorted(set(signal_ids), key=str)
    if uniq_sids:
        sql = (
            "SELECT nonce, signal_id, created_at, expires_at, used_at, consumed_by_intent_id"
            " FROM autonomy_approvals WHERE signal_id IN :sids"
        )
        for chunk in _chunks(uniq_sids, 2000):
            stmt = text(sql).bindparams(bindparam("sids", expanding=True))
            for r in conn.execute(stmt, {"sids": chunk}).mappings():
                d = dict(r)
                sid = str(d["signal_id"])
                by_signal.setdefault(sid, []).append(d)

    revoked: set[str] = set()
    rv_sql = (
        "SELECT DISTINCT payload->>'nonce' AS nonce FROM audit_log"
        " WHERE event_type = 'l2_approval_revoked_send_failed' AND payload->>'nonce' IS NOT NULL"
    )
    rv_params: dict[str, Any] = {}
    if from_ts is not None:
        rv_sql += " AND occurred_at >= :fts"
        rv_params["fts"] = from_ts
    for rv_row in conn.execute(text(rv_sql), rv_params).mappings().all():
        if rv_row["nonce"] is not None:
            revoked.add(str(rv_row["nonce"]))
    return by_signal, revoked


def _is_valid_click(row: Mapping[str, Any], revoked: set[str]) -> bool:
    return row.get("used_at") is not None and str(row.get("nonce")) not in revoked


def _adverse_slippage(
    fill_price: Decimal,
    ref_price: Decimal | None,
    is_long: bool,
    qty_shares: int,
    atr: Decimal | None,
) -> dict[str, Any]:
    if ref_price is None or ref_price <= 0:
        return {
            "slippage_bps_vs_card": None,
            "slippage_rub_vs_card": None,
            "slippage_atr": None,
        }
    signed_cost_per_share = (fill_price - ref_price) if is_long else (ref_price - fill_price)
    bps = signed_cost_per_share / ref_price * Decimal("10000")
    rub = signed_cost_per_share * Decimal(max(0, qty_shares))
    atr_units = (
        float(round(abs(signed_cost_per_share) / atr, 4)) if atr is not None and atr > 0 else None
    )
    return {
        "slippage_bps_vs_card": float(round(bps, 4)),
        "slippage_rub_vs_card": format(rub, "f"),
        "slippage_atr": atr_units,
        "adverse_diff_price": format(signed_cost_per_share, "f"),
    }


class CycleLoader(Protocol):
    def _load_account_cycles(
        self, conn: Connection, account_id: str, as_of: datetime
    ) -> list[LogicalTrade]: ...


def build_strategy_context(
    conn: Connection,
    service: CycleLoader,
    binding: Mapping[str, Any],
    *,
    as_of: datetime,
    initial_cash_rub: Decimal,
    sector_map: Mapping[str, str],
    session_close_by_date: Mapping[str, time],
    daily_bars: Sequence[Mapping[str, Any]],
    bars_map: Mapping[str, Sequence[Mapping[str, Any]]],
    order_map: dict[str, dict[str, Any]],
    approvals_by_signal: Mapping[str, list[dict[str, Any]]],
    revoked_nonces: set[str],
) -> dict[str, Any]:
    sid = str(binding["strategy_id"])
    aid = str(binding["account_id"])
    label = str(binding.get("label_ru") or sid)

    logical_trades: list[LogicalTrade] = service._load_account_cycles(conn, aid, as_of)
    # Fills & incident adjustments for peak size and details
    fill_rows = (
        conn.execute(
            text(
                "SELECT instrument_uid, order_uuid, side, qty_lots, price, commission_rub, trade_ts, ingest_seq"
                " FROM fills WHERE account_id = :a ORDER BY trade_ts ASC, ingest_seq ASC"
            ),
            {"a": aid},
        )
        .mappings()
        .all()
    )
    order_comm_map = load_ledger_order_commissions(conn, account_ids=[aid])
    alloc_fill_rows = allocate_order_commission_to_fills(
        [dict(r) for r in fill_rows], order_comm_map
    )
    fills_by_uid: dict[str, list[dict[str, Any]]] = {}
    for d in alloc_fill_rows:
        fills_by_uid.setdefault(str(d["instrument_uid"]), []).append(d)

    inc_rows = (
        conn.execute(
            text(
                "SELECT instrument_uid, trade_ts, qty_lots_delta FROM position_ledger"
                " WHERE account_id = :a AND entry_type = 'INCIDENT_RESOLUTION'"
            ),
            {"a": aid},
        )
        .mappings()
        .all()
    )
    inc_by_uid: dict[str, list[datetime]] = {}
    for r in inc_rows:
        inc_by_uid.setdefault(str(r["instrument_uid"]), []).append(_dt_utc(r["trade_ts"]))

    meta_uids, params_hist = _uid_meta_and_lots(conn, aid)
    eq_end, cash_end, mv_end, pos_detail = _equity_at(
        conn, aid, as_of + timedelta(1), meta_uids, params_hist
    )
    day_start_local = as_of.astimezone(MSK).replace(hour=0, minute=0, second=0, microsecond=0)
    d0 = day_start_local.astimezone(UTC)
    eq_day_start, _c0, _m0, _p0 = _equity_at(conn, aid, d0, meta_uids, params_hist)

    cash_by_type_rows = (
        conn.execute(
            text(
                "SELECT entry_type, count(*)::bigint AS n, COALESCE(SUM(amount_rub), 0) AS s"
                " FROM cash_ledger WHERE account_id = :a GROUP BY entry_type"
            ),
            {"a": aid},
        )
        .mappings()
        .all()
    )
    cash_by_type = {
        str(r["entry_type"]): {"count": int(r["n"]), "amount_rub": _dec(r["s"])}
        for r in cash_by_type_rows
    }
    ext_flow_total = sum(
        (
            v["amount_rub"] if isinstance(v["amount_rub"], Decimal) else ZERO
            for k, v in cash_by_type.items()
            if k in ("CASH_DEPOSIT", "CASH_WITHDRAWAL")
        ),
        ZERO,
    )
    ext_flow_day = (
        _dec(
            conn.execute(
                text(
                    "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger WHERE account_id = :a"
                    " AND entry_type IN ('CASH_DEPOSIT','CASH_WITHDRAWAL') AND effective_ts >= :d0"
                ),
                {"a": aid, "d0": d0},
            ).scalar_one()
        )
        or ZERO
    )

    # Precompute ATR14 series and end-ts index per uid (once per uid).
    atr_index: dict[str, tuple[list[datetime], list[Decimal | None]]] = {}

    def get_atr_before(uid: str, ts: datetime) -> Decimal | None:
        if uid not in atr_index:
            rows_b = list(bars_map.get(uid, ()))
            ends = [b["end_ts"] for b in rows_b if isinstance(b.get("end_ts"), datetime)]
            ordered = [b for b in rows_b if isinstance(b.get("end_ts"), datetime)]
            atrs = wilder_atr_series(
                [_dec(b["high"]) or ZERO for b in ordered],
                [_dec(b["low"]) or ZERO for b in ordered],
                [_dec(b["close"]) or ZERO for b in ordered],
                14,
            )
            atr_index[uid] = (ends, atrs)
        ends, atrs = atr_index[uid]
        idx = bisect_right(ends, ts) - 1
        if idx < 0 or idx >= len(atrs):
            return None
        return atrs[idx]

    regime_by_msk_date: dict[str, dict[str, Any]] = {}
    enriched: list[dict[str, Any]] = []
    l2_cycles_by_cycle_id: dict[str, dict[str, Any]] = {}

    for t in logical_trades:
        o_at = t.opened_at
        c_at = t.closed_at if isinstance(t.closed_at, datetime) else None
        end_bound = c_at if c_at is not None else as_of

        oms = [order_map[str(ou)] for ou in t.order_uuids if str(ou) in order_map]
        open_filled = [
            r
            for r in oms
            if r.get("position_effect") == "OPEN" and int(r.get("filled_qty_lots") or 0) > 0
        ]
        open_filled.sort(key=lambda r: (r["intent_created_at"], str(r["order_uuid"])))
        first_open = open_filled[0] if open_filled else None
        if first_open is None:
            fb = _fallback_open_order(conn, aid, t.instrument_uid, o_at, c_at)
            if fb is not None:
                first_open = fb
                oms.append(fb)

        entry_ver: str | None = None
        if first_open is not None and first_open.get("code_version"):
            cv = str(first_open["code_version"])
            if cv != AUTO_STOP_CODE_VERSION:
                entry_ver = cv
        vers_all = sorted(
            {
                str(r["code_version"])
                for r in oms
                if r.get("code_version") and str(r["code_version"]) != AUTO_STOP_CODE_VERSION
            }
        )

        initial_stop = (
            _dec(first_open.get("invalidation_price")) if first_open is not None else None
        )
        entry_atr = get_atr_before(t.instrument_uid, o_at)
        msk_day = o_at.astimezone(MSK).date().isoformat()
        if msk_day not in regime_by_msk_date:
            regime_by_msk_date[msk_day] = compute_market_regime_from_daily(daily_bars, o_at)
        reg_code = str(regime_by_msk_date[msk_day]["regime_code"])

        # L2 matching: exact consumed_by_intent_id first, then signal_id click before entry.
        l2_row: dict[str, Any] | None = None
        if first_open is not None:
            iid_str = str(first_open.get("intent_id"))
            sid_str = str(first_open.get("signal_id"))
            cand_rows = approvals_by_signal.get(sid_str, [])
            for ar in cand_rows:
                if (
                    ar.get("consumed_by_intent_id") is not None
                    and str(ar["consumed_by_intent_id"]) == iid_str
                    and _is_valid_click(ar, revoked_nonces)
                ):
                    l2_row = ar
                    break
            if l2_row is None:
                clicks = [
                    ar
                    for ar in cand_rows
                    if _is_valid_click(ar, revoked_nonces)
                    and ar["created_at"] <= o_at + timedelta(5)
                    and ar["used_at"] <= o_at + timedelta(60)
                ]
                if clicks:
                    clicks.sort(key=lambda r: r["used_at"])
                    l2_row = clicks[0]

        entry_source = "L2_HUMAN" if l2_row is not None else ("AUTO" if oms else "UNKNOWN")

        # Peak lots inside cycle (cycle begins from flat).
        u_fills = [
            f
            for f in fills_by_uid.get(t.instrument_uid, [])
            if o_at <= _dt_utc(f["trade_ts"]) <= end_bound
        ]
        run_lots = 0
        peak_lots = 0
        fill_details: list[dict[str, Any]] = []
        for f in u_fills:
            qty = int(f["qty_lots"])
            signed = qty if str(f["side"]).upper() == "BUY" else -qty
            run_lots += signed
            peak_lots = max(peak_lots, abs(run_lots))
            fill_details.append(
                {
                    "ts": _dt_utc(f["trade_ts"]).isoformat(),
                    "side": str(f["side"]),
                    "qty_lots": qty,
                    "price": format(_dec(f["price"]) or ZERO, "f"),
                    "commission_rub": format(_dec(f["commission_rub"]) or ZERO, "f"),
                    "order_uuid": str(f["order_uuid"]),
                }
            )
        if peak_lots <= 0:
            peak_lots = max(1, abs(int(t.open_lots or t.opened_lots)))
        peak_shares = peak_lots * int(t.lot_size)

        is_auto_stop = any(str(r.get("code_version") or "") == AUTO_STOP_CODE_VERSION for r in oms)
        has_inc_res = any(
            (c_at is None and ts <= as_of and ts >= o_at)
            or (c_at is not None and o_at <= ts <= c_at)
            for ts in inc_by_uid.get(t.instrument_uid, [])
        )
        if t.status == "OPEN":
            exit_reason = "OPEN"
        elif is_auto_stop:
            exit_reason = "AUTO_STOP"
        elif has_inc_res:
            exit_reason = "INCIDENT_RESOLUTION"
        elif any(
            r.get("position_effect") == "CLOSE"
            and r.get("signal_direction") == "FLAT"
            and str(r.get("code_version") or "") not in ("", AUTO_STOP_CODE_VERSION)
            for r in oms
        ):
            exit_reason = "SIGNAL_FLAT"
        else:
            exit_reason = "OPERATOR_CLOSE"

        l2_info: dict[str, Any] | None = None
        if l2_row is not None:
            card_price = _dec(first_open.get("signal_ref_price")) if first_open else None
            created_ts = _dt_utc(l2_row["created_at"])
            used_ts = _dt_utc(l2_row["used_at"])
            exp_ts = _dt_utc(l2_row["expires_at"])
            slip = _adverse_slippage(
                t.entry_vwap, card_price, t.direction == "LONG", peak_shares, entry_atr
            )
            l2_info = {
                "nonce": str(l2_row["nonce"]),
                "card_created_at": created_ts.isoformat(),
                "click_ts": used_ts.isoformat(),
                "expires_at": exp_ts.isoformat(),
                "ttl_seconds": int((exp_ts - created_ts).total_seconds()),
                "reaction_seconds": round(max(0.0, (used_ts - created_ts).total_seconds()), 3),
                "card_price": format(card_price, "f") if card_price is not None else None,
                "order_limit_price": (
                    format(_dec(first_open.get("order_limit_price")), "f")
                    if first_open is not None and first_open.get("order_limit_price") is not None
                    else None
                ),
                **slip,
            }
            l2_cycles_by_cycle_id[str(t.cycle_id)] = {
                "nonce": str(l2_row["nonce"]),
                "net_pnl_rub": t.net_pnl_rub,
                "r_multiple": None,  # filled after enrich below
                "initial_risk_rub": None,
                "closed_at": c_at,
                "status": t.status,
                "ticker": t.ticker,
            }

        why: dict[str, Any] = {
            "signal_id": str(first_open["signal_id"])
            if first_open and first_open.get("signal_id")
            else None,
            "signal_created_at": (
                first_open["intent_created_at"].isoformat()
                if first_open and isinstance(first_open.get("intent_created_at"), datetime)
                else None
            ),
            "signal_direction": first_open.get("signal_direction") if first_open else None,
            "signal_ref_price": (
                format(_dec(first_open.get("signal_ref_price")), "f")
                if first_open and first_open.get("signal_ref_price") is not None
                else None
            ),
            "max_entry_price": (
                format(_dec(first_open.get("max_entry_price")), "f")
                if first_open and first_open.get("max_entry_price") is not None
                else None
            ),
            "min_entry_price": (
                format(_dec(first_open.get("min_entry_price")), "f")
                if first_open and first_open.get("min_entry_price") is not None
                else None
            ),
            "stop_price": format(initial_stop, "f") if initial_stop is not None else None,
            "invalidation_note_ru": first_open.get("invalidation_note") if first_open else None,
            "evidence_refs": first_open.get("evidence_refs") if first_open else [],
            "risk_budget_rub": (
                format(_dec(first_open.get("risk_budget_rub")), "f")
                if first_open and first_open.get("risk_budget_rub") is not None
                else None
            ),
            "risk_qty_lots_approved": first_open.get("risk_qty_lots") if first_open else None,
            "risk_limit_price": (
                format(_dec(first_open.get("risk_limit_price")), "f")
                if first_open and first_open.get("risk_limit_price") is not None
                else None
            ),
            "risk_autonomy": first_open.get("autonomy") if first_open else None,
            "entry_atr_5m": format(entry_atr, "f") if entry_atr is not None else None,
            "version_id": entry_ver,
            "all_non_autostop_versions_in_cycle": vers_all,
            "version_changed_during_cycle": len(vers_all) > 1,
            "entry_source_ru": "L2: нажата человеком"
            if l2_row is not None
            else ("Автоматический вход" if oms else "Не определён"),
            "multipliers_snapshot_v3": None,
            "multipliers_note_ru": "Множители SizeMult из ТЗ v3 не применяются в ядре песочницы (размер считает RiskKernel по риск-бюджету, цене стопа и лимитам) — вместо выдуманных множителей показаны реальный риск-бюджет, одобренные лоты и причина сигнала.",
        }

        bars_during: list[Mapping[str, Any]] = []
        for b in bars_map.get(t.instrument_uid, []):
            b_st = b.get("start_ts")
            b_en = b.get("end_ts")
            if not isinstance(b_st, datetime) or not isinstance(b_en, datetime):
                continue
            if b_en > o_at and b_st < end_bound:
                bars_during.append(b)

        base_c = t.model_dump()
        base_c.update(
            {
                "strategy_id": sid,
                "sector": sector_map.get(t.ticker),
                "peak_lots": peak_lots,
                "peak_shares": peak_shares,
                "fill_details": fill_details,
                "as_of": as_of,
            }
        )
        enr = enrich_cycle(
            base_c,
            initial_stop_price=initial_stop,
            exit_stop_price=initial_stop,
            stop_moves_count=0,
            entry_atr=entry_atr,
            version_id=entry_ver,
            entry_source=entry_source,
            exit_reason=exit_reason,
            regime_code=reg_code,
            session_close_msk=session_close_by_date.get(msk_day),
            bars_during=bars_during,
            l2_info=l2_info,
            why_entered=why,
        )
        enr["entry_sector"] = sector_map.get(t.ticker)
        enr["why_entered"]["session_phase_ru"] = enr["session_phase_ru"]
        enr["why_entered"]["entry_regime_ru"] = enr["entry_regime_ru"]
        enr["why_entered"]["l2_nonce"] = l2_info["nonce"] if l2_info else None
        enr["why_entered"]["l2_reaction_seconds"] = l2_info["reaction_seconds"] if l2_info else None
        enriched.append(enr)
        if (
            t.cycle_id
            and str(t.cycle_id) in l2_cycles_by_cycle_id
            and enr["r_multiple"] is not None
        ):
            l2_cycles_by_cycle_id[str(t.cycle_id)]["r_multiple"] = enr["r_multiple"]
            l2_cycles_by_cycle_id[str(t.cycle_id)]["initial_risk_rub"] = enr["initial_risk_rub"]
            l2_cycles_by_cycle_id[str(t.cycle_id)]["net_pnl_rub"] = enr["net_pnl_rub"]

    open_cycles = [e for e in enriched if e["status"] == "OPEN"]
    open_positions_view: list[dict[str, Any]] = []
    for c in open_cycles:
        # Signed current mark-to-stops additional loss from current equity.
        open_positions_view.append(
            {
                "ticker": c["ticker"],
                "instrument_uid": c["instrument_uid"],
                "account_id": aid,
                "strategy_id": sid,
                "strategy_label_ru": label,
                "sector": c["sector"] or "Сектор не классифицирован",
                "direction": c["direction"],
                "open_lots": c["open_lots"],
                "qty_lots_signed": int(c["open_lots"]),
                "lot_size": c["lot_size"],
                "entry_vwap": c["entry_vwap"],
                "mark_price": c["mark_price"],
                "stop_price": c["initial_stop_price"],
                "initial_stop_price": c["initial_stop_price"],
                "unrealized_pnl_rub": c["unrealized_pnl_rub"],
                "opened_at": c["opened_at"],
                "version_id": c["version_id"],
                "cycle_id": c["cycle_id"],
            }
        )

    # Current protective stop from latest filled OPEN signal for any pos_detail entry not in cycles
    # (positions always have matching open cycles unless cycle reconciliation failed earlier).
    return {
        "strategy_id": sid,
        "account_id": aid,
        "label_ru": label,
        "equity_rub": eq_end,
        "cash_rub": cash_end,
        "mark_value_signed_rub": mv_end,
        "day_pnl_rub": eq_end - eq_day_start - ext_flow_day,
        "day_external_flow_rub": ext_flow_day,
        "external_flow_total_rub": ext_flow_total,
        "day_start_equity_rub": eq_day_start,
        "initial_cash_rub": initial_cash_rub,
        "pos_detail_count": len(pos_detail),
        "pos_detail": pos_detail,
        "open_positions": open_positions_view,
        "enriched_cycles": enriched,
        "l2_cycles_by_cycle_id": l2_cycles_by_cycle_id,
        "cash_ledger_by_type": cash_by_type,
        "session_close_msk_today": session_close_by_date.get(
            as_of.astimezone(MSK).date().isoformat(), time(18, 40)
        ),
    }


def load_enriched_all(
    conn: Connection,
    service: PostgresAnalyticsService,
    bindings: Sequence[Mapping[str, Any]],
    *,
    initial_cash_rub: Decimal = Decimal("1000000"),
    as_of: datetime | None = None,
) -> dict[str, Any]:
    db_now: Any = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
    now_utc = _dt_utc(db_now)
    as_of_utc = as_of.astimezone(UTC) if as_of is not None else now_utc

    sids = [str(b["strategy_id"]) for b in bindings]
    aids = [str(b["account_id"]) for b in bindings]
    uids_rows = conn.execute(
        text(
            "SELECT instrument_uid FROM signals WHERE strategy_id IN :sids"
            " UNION SELECT instrument_uid FROM fills WHERE account_id IN :aids"
            " UNION SELECT instrument_uid FROM position_ledger WHERE account_id IN :aids"
        ).bindparams(bindparam("sids", expanding=True), bindparam("aids", expanding=True)),
        {"sids": sids, "aids": aids},
    ).fetchall()
    all_uids = [str(r[0]) for r in uids_rows]

    bars_map = load_5m_bars_map(conn, all_uids)
    daily_bars = load_mcftr_daily(conn, as_of_utc)
    sector_map = load_sector_map(conn, as_of_utc)
    session_close_map = load_session_close_by_date(conn)

    all_logical: dict[str, list[LogicalTrade]] = {}
    all_order_uuids: list[UUID] = []
    all_signal_ids: set[UUID] = set()
    for b in bindings:
        aid = str(b["account_id"])
        trades = service._load_account_cycles(conn, aid, as_of_utc)
        all_logical[aid] = trades
        for t in trades:
            all_order_uuids.extend(t.order_uuids)
            all_signal_ids.update(t.signal_ids)

    order_map = _load_orders_map(conn, all_order_uuids)
    # Fallback orders for incident-adjusted cycles missing opening order in order_map.
    for b in bindings:
        aid = str(b["account_id"])
        for t in all_logical[aid]:
            has_open = any(
                (om := order_map.get(str(ou))) is not None
                and om.get("position_effect") == "OPEN"
                and int(om.get("filled_qty_lots") or 0) > 0
                for ou in t.order_uuids
            )
            if not has_open:
                fb = _fallback_open_order(conn, aid, t.instrument_uid, t.opened_at, t.closed_at)
                if fb is not None:
                    order_map[str(fb["order_uuid"])] = fb
    all_signal_ids.update(
        UUID(str(om["signal_id"])) for om in order_map.values() if om.get("signal_id")
    )
    min_opened = min((t.opened_at for trs in all_logical.values() for t in trs), default=None)
    approvals_by_signal, revoked_nonces = _load_approvals_for_signals(
        conn, sorted(all_signal_ids, key=str), min_opened
    )

    # Avoid re-calling _load_account_cycles inside build_strategy_context by passing cached trades:
    # monkeypatch-free: use service instance cache via wrapper object.
    class _CachedCycleService:
        mark_stale_after_seconds = service.mark_stale_after_seconds

        def _load_account_cycles(
            self, _conn: Connection, account_id: str, _as_of: datetime
        ) -> list[LogicalTrade]:
            return all_logical.get(account_id, [])

    cached_service = _CachedCycleService()
    strategies_ctx: list[dict[str, Any]] = []
    for b in bindings:
        ctx = build_strategy_context(
            conn,
            cached_service,
            b,
            as_of=as_of_utc,
            initial_cash_rub=initial_cash_rub,
            sector_map=sector_map,
            session_close_by_date=session_close_map,
            daily_bars=daily_bars,
            bars_map=bars_map,
            order_map=order_map,
            approvals_by_signal=approvals_by_signal,
            revoked_nonces=revoked_nonces,
        )
        strategies_ctx.append(ctx)

    lot_rows = conn.execute(
        text(
            "SELECT DISTINCT ON (instrument_uid) instrument_uid, lot_size"
            " FROM instrument_params_history WHERE instrument_uid IN :uids"
            " ORDER BY instrument_uid, valid_from DESC"
        ).bindparams(bindparam("uids", expanding=True)),
        {"uids": all_uids or ["__none__"]},
    ).fetchall()
    global_lot_map = {str(r[0]): int(r[1]) for r in lot_rows}
    for ctx_row in strategies_ctx:
        ctx_row["lot_size_by_uid"] = global_lot_map

    return {
        "as_of": as_of_utc.isoformat(),
        "db_clock_now": now_utc.isoformat(),
        "lot_size_by_uid": global_lot_map,
        "strategies": strategies_ctx,
        "bars_map": bars_map,
        "daily_bars": daily_bars,
        "sector_map": sector_map,
        "session_close_by_date": session_close_map,
        "order_map": order_map,
        "approvals_by_signal": approvals_by_signal,
        "revoked_nonces": revoked_nonces,
        "all_uids": all_uids,
    }


def load_trials_summary(conn: Connection) -> dict[str, Any]:
    fam_rows = (
        conn.execute(
            text(
                "SELECT experiment_family, count(*)::bigint AS n_all,"
                " count(*) FILTER (WHERE status = 'COMPLETED')::bigint AS n_completed"
                " FROM experiment_trials GROUP BY experiment_family"
            )
        )
        .mappings()
        .all()
    )
    family_counts = {str(r["experiment_family"]): int(r["n_all"]) for r in fam_rows}
    family_completed = {str(r["experiment_family"]): int(r["n_completed"]) for r in fam_rows}
    total_n = sum(family_counts.values())

    sharpe_rows = conn.execute(
        text(
            "SELECT experiment_family, (metrics->>'sharpe_periodic')::numeric AS sr"
            " FROM experiment_trials"
            " WHERE metrics IS NOT NULL AND (metrics->>'sharpe_periodic') IS NOT NULL"
        )
    ).fetchall()
    by_family_sr: dict[str, list[Decimal]] = {}
    for fam, sr in sharpe_rows:
        if sr is not None:
            by_family_sr.setdefault(str(fam), []).append(_dec(sr) or ZERO)
    fam_var: dict[str, str] = {}
    for fam, vals in by_family_sr.items():
        if len(vals) >= 2:
            m = sum(vals, ZERO) / Decimal(len(vals))
            var = sum(((x - m) ** 2 for x in vals), ZERO) / Decimal(len(vals) - 1)
            fam_var[fam] = format(var, "f")

    recent = [
        dict(r)
        for r in conn.execute(
            text(
                "SELECT trial_id, experiment_family, strategy_id, code_version, params, params_sha256, split,"
                " is_lockbox, status, created_by, metrics, failure_reason, started_at, finished_at"
                " FROM experiment_trials ORDER BY registered_at DESC LIMIT 200"
            )
        ).mappings()
    ]
    return {
        "total_n_trials": total_n,
        "family_counts": family_counts,
        "family_completed_counts": family_completed,
        "family_sharpe_variances": fam_var,
        "latest_is_oos_by_strategy": _load_latest_is_oos_trials(conn),
        "recent_trials": recent,
        "backtest_summaries": _load_backtest_summaries(conn),
        "source_table": "experiment_trials (реестр запусков; N_trials считает все запуски семейства, включая неуспешные и сетку перебора — без фильтра по статусу)",
    }


def load_telemetry_health(conn: Connection, as_of: datetime) -> dict[str, Any]:
    rows = (
        conn.execute(
            text(
                "SELECT payload->>'source_service' AS svc, MAX(occurred_at) AS last_at,"
                " (array_agg(payload->>'monotonic_quote_age_ms' ORDER BY occurred_at DESC))[1] AS quote_age_ms,"
                " (array_agg(payload->>'kill_switch_mode' ORDER BY occurred_at DESC))[1] AS ks_mode"
                " FROM audit_log WHERE event_type = 'runtime_health_snapshot'"
                " GROUP BY 1 ORDER BY last_at DESC LIMIT 20"
            )
        )
        .mappings()
        .all()
    )
    out = []
    for r in rows:
        last_at = _dt_utc(r["last_at"])
        out.append(
            {
                "source_service": r["svc"],
                "last_heartbeat_at": last_at.isoformat(),
                "heartbeat_age_seconds": round(max(0.0, (as_of - last_at).total_seconds()), 2),
                "monotonic_quote_age_ms": r["quote_age_ms"],
                "kill_switch_mode": r["ks_mode"],
            }
        )
    return {
        "services": out,
        "note_ru": "Heartbeat сервисов стратегий публикуется в runtime_health_snapshot (только когда процесс торгового окна запущен).",
    }


S0_SNAPSHOT_EVENT_TYPE = "quant_s0_shadow_snapshot"


def load_latest_s0_snapshot(conn: Connection) -> dict[str, Any] | None:
    row = (
        conn.execute(
            text(
                "SELECT occurred_at, payload FROM audit_log WHERE event_type = :et"
                " ORDER BY audit_seq DESC LIMIT 1"
            ),
            {"et": S0_SNAPSHOT_EVENT_TYPE},
        )
        .mappings()
        .first()
    )
    if row is None or not isinstance(row["payload"], Mapping):
        return None
    return dict(row["payload"])


def load_main_trading_dates(conn: Connection, as_of: datetime) -> list[str]:
    rows = conn.execute(
        text(
            "SELECT DISTINCT trade_session_date FROM session_calendar"
            " WHERE session_profile = 'main' AND is_trading_day = TRUE"
            " AND available_ts <= :now ORDER BY trade_session_date ASC"
        ),
        {"now": as_of},
    ).fetchall()
    return [r[0].isoformat() for r in rows]


def load_daily_bars_map(
    conn: Connection, uids: Sequence[str], as_of: datetime, limit_per_uid: int = 120
) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    uniq = sorted({str(u) for u in uids if u})
    if not uniq:
        return out
    for chunk in _chunks(uniq, 1000):
        stmt = text(
            "SELECT instrument_uid, start_ts, end_ts, trade_session_date, close FROM ("
            "  SELECT instrument_uid, start_ts, end_ts, trade_session_date, close,"
            "         row_number() OVER (PARTITION BY instrument_uid ORDER BY start_ts DESC) AS rn"
            "  FROM bars WHERE timeframe = '1d' AND is_stale = FALSE AND end_ts <= :as_of"
            "  AND instrument_uid IN :uids"
            ") sub WHERE rn <= :lim ORDER BY instrument_uid, start_ts ASC"
        ).bindparams(bindparam("uids", expanding=True))
        for r in conn.execute(
            stmt, {"uids": chunk, "as_of": as_of, "lim": limit_per_uid}
        ).mappings():
            st = _dt_utc(r["start_ts"])
            en = _dt_utc(r["end_ts"])
            td = (
                r["trade_session_date"].isoformat()
                if r["trade_session_date"] is not None
                else st.astimezone(MSK).date().isoformat()
            )
            out.setdefault(str(r["instrument_uid"]), []).append(
                {
                    "start_ts": st,
                    "end_ts": en,
                    "trade_date": td,
                    "close": _dec(r["close"]),
                }
            )
    return out


def compute_daily_mtm_equity_curves(
    conn: Connection,
    strategies_ctx: Sequence[Mapping[str, Any]],
    bars_map: Mapping[str, Sequence[Mapping[str, Any]]],
    session_close_by_date: Mapping[str, time],
    as_of: datetime,
    trading_dates: Sequence[str],
) -> dict[str, Any]:
    """Exact daily close MTM equity per strategy from cash_ledger + position_ledger + 5m closes."""
    from datetime import date as _date

    today_msk = as_of.astimezone(MSK).date()
    ledger_cache: dict[
        str, tuple[list[tuple[datetime, Decimal]], list[tuple[datetime, str, int]]]
    ] = {}
    ledger_dates: set[str] = set()
    for sc in strategies_ctx:
        aid = str(sc["account_id"])
        cash_rows = [
            (_dt_utc(r["effective_ts"]), _dec(r["amount_rub"]) or ZERO)
            for r in conn.execute(
                text(
                    "SELECT effective_ts, amount_rub FROM cash_ledger WHERE account_id = :a"
                    " ORDER BY effective_ts ASC"
                ),
                {"a": aid},
            ).mappings()
        ]
        pos_rows = [
            (_dt_utc(r["trade_ts"]), str(r["instrument_uid"]), int(r["qty_lots_delta"]))
            for r in conn.execute(
                text(
                    "SELECT trade_ts, instrument_uid, qty_lots_delta FROM position_ledger"
                    " WHERE account_id = :a ORDER BY trade_ts ASC"
                ),
                {"a": aid},
            ).mappings()
        ]
        ledger_cache[aid] = (cash_rows, pos_rows)
        for ts, _amt in cash_rows:
            ledger_dates.add(ts.astimezone(MSK).date().isoformat())
        for ts, _uid, _dlt in pos_rows:
            ledger_dates.add(ts.astimezone(MSK).date().isoformat())

    start_d_str = min(ledger_dates) if ledger_dates else today_msk.isoformat()
    pool = set(trading_dates) | ledger_dates | {today_msk.isoformat()}
    candidate_dates = sorted(d for d in pool if start_d_str <= d <= today_msk.isoformat())
    if not candidate_dates:
        candidate_dates = [today_msk.isoformat()]

    uids = sorted(
        set(bars_map) | {uid for _a, (_c, pr) in ledger_cache.items() for _t, uid, _dl in pr}
    )
    ends_by_uid: dict[str, list[datetime]] = {}
    bars_by_uid_sorted: dict[str, list[Mapping[str, Any]]] = {}
    for uid in uids:
        brows = list(bars_map.get(uid, []))
        brows.sort(
            key=lambda b: (
                b["end_ts"]
                if isinstance(b.get("end_ts"), datetime)
                else datetime.min.replace(tzinfo=UTC)
            )
        )
        bars_by_uid_sorted[uid] = brows
        ends_by_uid[uid] = [b["end_ts"] for b in brows if isinstance(b.get("end_ts"), datetime)]

    result_by_strategy: dict[str, list[dict[str, Any]]] = {}
    for sc in strategies_ctx:
        aid = str(sc["account_id"])
        init_cash = _dec(sc.get("initial_cash_rub")) or Decimal("1000000")
        ls_raw = sc.get("lot_size_by_uid")
        ls_map: Mapping[str, Any] = ls_raw if isinstance(ls_raw, Mapping) else {}
        cr, pr = ledger_cache[aid]
        pts: list[dict[str, Any]] = []
        for d_iso in candidate_dates:
            d_obj = _date.fromisoformat(d_iso)
            close_t = session_close_by_date.get(d_iso, time(18, 40))
            cut = datetime.combine(d_obj, close_t, tzinfo=MSK).astimezone(UTC)
            if cut > as_of:
                cut = as_of
            cash = sum((amt for ts, amt in cr if ts <= cut), ZERO)
            lots_by_uid: dict[str, int] = {}
            for ts, uid, delta in pr:
                if ts <= cut:
                    lots_by_uid[uid] = lots_by_uid.get(uid, 0) + delta
            mv = ZERO
            missing_mark = False
            for uid, qty in lots_by_uid.items():
                if qty == 0:
                    continue
                en_list = ends_by_uid.get(uid, [])
                idx = bisect_right(en_list, cut) - 1
                brows = bars_by_uid_sorted.get(uid, [])
                if idx < 0 or idx >= len(brows):
                    missing_mark = True
                    continue
                px = _dec(brows[idx]["close"]) or ZERO
                lot_sz = int(_dec(ls_map.get(uid)) or Decimal("1"))
                mv += Decimal(qty * lot_sz) * px
            pts.append(
                {
                    "date_msk": d_iso,
                    "cut_ts": cut.isoformat(),
                    "equity_rub": money_str(cash + mv),
                    "pnl_since_start_rub": money_str(cash + mv - init_cash),
                    "cash_rub": money_str(cash),
                    "mark_value_rub": money_str(mv),
                    "missing_marks_flag": missing_mark,
                }
            )
        result_by_strategy[str(sc["strategy_id"])] = pts

    dates_union = sorted({p["date_msk"] for pts in result_by_strategy.values() for p in pts})
    combined: list[dict[str, Any]] = []
    init_total = sum(
        (_dec(sc.get("initial_cash_rub")) or Decimal("1000000")) for sc in strategies_ctx
    )
    peak = init_total
    for d_iso in dates_union:
        eq_sum = ZERO
        for pts in result_by_strategy.values():
            match = next((p for p in pts if p["date_msk"] == d_iso), None)
            if match is not None:
                eq_sum += _dec(match["equity_rub"]) or ZERO
        peak = max(peak, eq_sum)
        combined.append(
            {
                "date_msk": d_iso,
                "equity_rub": money_str(eq_sum),
                "pnl_since_start_rub": money_str(eq_sum - init_total),
                "drawdown_from_running_peak_rub": money_str(max(ZERO, peak - eq_sum)),
            }
        )

    return {
        "by_strategy": result_by_strategy,
        "portfolio": combined,
        "methodology_ru": "Дневной MTM эквити на конец основной сессии (cut по session_intervals MAIN, на сегодня — на as_of): наличные cash_ledger + позиции position_ledger × последний закрытый 5m бар до cut (PIT). Комиссии и вводы уже в cash_ledger.",
    }


def _load_latest_is_oos_trials(conn: Connection) -> dict[str, dict[str, Any]]:
    rows = (
        conn.execute(
            text(
                "SELECT DISTINCT ON (strategy_id, split) strategy_id, split, trial_id, params_sha256,"
                " params, metrics, finished_at, started_at FROM experiment_trials"
                " WHERE status = 'COMPLETED' AND split IN ('IS', 'OOS', 'DEV')"
                " ORDER BY strategy_id, split, finished_at DESC NULLS LAST, started_at DESC"
            )
        )
        .mappings()
        .all()
    )
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        d = dict(r)
        sid = str(d["strategy_id"])
        sp = str(d["split"])
        key_sp = "IS" if sp in ("IS", "DEV") else "OOS"
        entry = out.setdefault(sid, {})
        if key_sp not in entry:
            entry[key_sp] = d
    return out


def _load_backtest_summaries(conn: Connection) -> list[dict[str, Any]]:
    rows = (
        conn.execute(
            text(
                "SELECT occurred_at, actor, payload FROM audit_log"
                " WHERE event_type = 'quant_backtest_summary'"
                " ORDER BY audit_seq DESC LIMIT 20"
            )
        )
        .mappings()
        .all()
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        out.append(
            {
                "occurred_at": r["occurred_at"].isoformat()
                if isinstance(r["occurred_at"], datetime)
                else str(r["occurred_at"]),
                "actor": str(r["actor"]),
                "summary": dict(r["payload"]) if isinstance(r["payload"], Mapping) else {},
            }
        )
    return out
