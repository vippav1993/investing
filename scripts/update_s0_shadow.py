#!/usr/bin/env python3
"""Incremental S0 Frozen Baseline shadow recomputation on closed 5m bars in PostgreSQL.

S0 = the three UNCHANGED default strategies from `moex_agent.strategies.top100_trio.build_trio_strategies()`
with fixed `S0_CODE_VERSION`, no L2 human delay and explicit bar-sim costs. State is persisted via an
append-only `quant_s0_shadow_snapshot` event in `audit_log` (no schema migration, backed up by DB backups).

On subsequent runs only bars after the saved cursor are simulated; earlier bars serve as indicator warmup.
Read by `/internal/v1/analytics/quant/*` endpoints (read-only GET; API never blocks on this computation).

Usage (inside app container or with DATABASE_URL in env):
  python scripts/update_s0_shadow.py [--slippage-bps 2.0] [--risk-per-trade-rub 7500]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import bindparam, create_engine, text
from sqlalchemy.engine import Engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.analytics.quant_loaders import load_5m_bars_map  # noqa: E402
from moex_agent.analytics.strategy_trio_report import (  # noqa: E402
    find_trio_accounts_config,
    load_trio_bindings_from_config,
)
from moex_agent.backtest.trio_bar_sim import run_bar_simulation  # noqa: E402
from moex_agent.core.audit_store import append_audit_sqlalchemy  # noqa: E402
from moex_agent.core.messages import BarEvent  # noqa: E402
from moex_agent.strategies.top100_trio import build_trio_strategies  # noqa: E402

S0_CODE_VERSION = "sandbox-s0-frozen-v2"
S0_SNAPSHOT_EVENT = "quant_s0_shadow_snapshot"


def _d(val: Any) -> Decimal:
    return val if isinstance(val, Decimal) else Decimal(str(val))


def _dt_utc(val: datetime) -> datetime:
    return val.astimezone(UTC) if val.tzinfo is not None else val.replace(tzinfo=UTC)


def load_latest_s0_state_sync(conn: Any) -> dict[str, Any] | None:
    row = conn.execute(
        text(
            "SELECT payload FROM audit_log WHERE event_type = :et ORDER BY audit_seq DESC LIMIT 1"
        ),
        {"et": S0_SNAPSHOT_EVENT},
    ).scalar_one_or_none()
    return dict(row) if isinstance(row, dict) else None


def _rows_to_bar_events(
    rows: list[dict[str, Any]], meta_by_uid: Mapping[str, tuple[str, str, int]]
) -> dict[str, list[BarEvent]]:
    out: dict[str, list[BarEvent]] = {}
    for idx, r in enumerate(rows):
        uid = str(r["instrument_uid"])
        if uid not in meta_by_uid:
            continue
        ticker, cc, _ls = meta_by_uid[uid]
        en = _dt_utc(r["end_ts"])
        av = _dt_utc(r["available_ts"])
        if av < en:
            av = en
        out.setdefault(uid, []).append(
            BarEvent(
                instrument_uid=uid,
                ticker=ticker,
                class_code=cc,
                timeframe="5m",
                start_ts=_dt_utc(r["start_ts"]),
                end_ts=en,
                available_ts=av,
                open=_d(r["open"]),
                high=_d(r["high"]),
                low=_d(r["low"]),
                close=_d(r["close"]),
                volume_lots=int(r["volume_lots"]),
                is_stale=False,
                recv_ts=en,
                mono_ns=max(1, idx + 1),
                stream_id="s0-shadow-db-bars",
                trace_id=f"s0shadow-{idx + 1:016d}",
            )
        )
    return out


def update_s0_snapshot(
    engine: Engine,
    *,
    slippage_bps: Decimal = Decimal("2"),
    risk_per_trade_rub: Decimal | None = None,
    max_concurrent_positions: int = 8,
    now: datetime | None = None,
) -> dict[str, Any]:
    cfg_path = find_trio_accounts_config()
    if cfg_path is None:
        raise RuntimeError("sandbox_three_accounts.json not found")
    bindings = load_trio_bindings_from_config(cfg_path)
    raw_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    initial_cash = _d(raw_cfg.get("initial_cash_rub", "1000000"))

    strategies = build_trio_strategies()  # Frozen default params — S0 by definition.

    now_utc = (now or datetime.now(UTC)).astimezone(UTC)

    with engine.begin() as conn:
        prev = load_latest_s0_state_sync(conn)

        urow = conn.execute(
            text(
                "SELECT payload FROM audit_log WHERE event_type = 'trio_universe_prepared'"
                " ORDER BY audit_seq DESC LIMIT 1"
            )
        ).scalar_one_or_none()
        up: dict[str, Any] = dict(urow) if isinstance(urow, dict) else {}
        raw_uids = up.get("uids")
        uids = [str(x) for x in raw_uids] if isinstance(raw_uids, list) else []
        if not uids:
            raise RuntimeError("trio_universe_prepared not found in audit_log — no universe uids")

        meta_stmt = text(
            "SELECT i.instrument_uid, i.ticker, i.class_code, p.lot_size"
            " FROM instruments i JOIN LATERAL ("
            "   SELECT lot_size FROM instrument_params_history ph"
            "   WHERE ph.instrument_uid = i.instrument_uid ORDER BY ph.valid_from DESC LIMIT 1"
            " ) p ON TRUE WHERE i.instrument_uid IN :uids"
        ).bindparams(bindparam("uids", expanding=True))
        meta_rows = conn.execute(meta_stmt, {"uids": uids}).fetchall()
        meta_by_uid: dict[str, tuple[str, str, int]] = {
            str(r[0]): (str(r[1]), str(r[2]), int(r[3])) for r in meta_rows
        }
        # `= ANY(:uids)` with psycopg works with list parameter; fallback if driver complains handled above.

        all_5m_rows = (
            conn.execute(
                text(
                    "SELECT instrument_uid, start_ts, end_ts, available_ts, open, high, low, close, volume_lots"
                    " FROM bars WHERE timeframe = '5m' AND is_stale = FALSE AND volume_lots > 0"
                    " AND end_ts <= :now ORDER BY instrument_uid, start_ts ASC, ingested_at ASC"
                ),
                {"now": now_utc},
            )
            .mappings()
            .all()
        )
        # Deduplicate by (uid, start_ts) keeping latest ingested_at.
        dedup: dict[tuple[str, datetime], dict[str, Any]] = {}
        for r in all_5m_rows:
            d = dict(r)
            key = (str(d["instrument_uid"]), _dt_utc(d["start_ts"]))
            dedup[key] = d
        clean_rows = [dedup[k] for k in sorted(dedup)]

        # Observed average commission bps on trio fills (net of fallback 4 bps when no fills).
        f_stmt = text(
            "SELECT COALESCE(SUM(f.commission_rub), 0),"
            " COALESCE(SUM(f.price * f.qty_lots * COALESCE(p.lot_size, 1)), 0)"
            " FROM fills f JOIN orders o ON o.order_uuid = f.order_uuid"
            " JOIN LATERAL (SELECT lot_size FROM instrument_params_history ph"
            "   WHERE ph.instrument_uid = f.instrument_uid AND ph.valid_from <= f.trade_ts"
            "   AND (ph.valid_to IS NULL OR f.trade_ts < ph.valid_to) LIMIT 1) p ON TRUE"
            " WHERE o.account_id IN :aids"
        ).bindparams(bindparam("aids", expanding=True))
        f_row = conn.execute(f_stmt, {"aids": [str(b["account_id"]) for b in bindings]}).first()
        comm_bps = Decimal("4")
        if f_row is not None and _d(f_row[1]) > 0:
            obs = _d(f_row[0]) / _d(f_row[1]) * Decimal("10000")
            if obs > 0:
                comm_bps = obs.quantize(Decimal("0.01"))

        risk_pt = risk_per_trade_rub
        if risk_pt is None:
            rb_med = conn.execute(
                text(
                    "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY risk_budget_rub)"
                    " FROM signals WHERE strategy_id LIKE 'trio_%' AND direction IN ('LONG','SHORT')"
                    " AND risk_budget_rub > 0"
                )
            ).scalar_one_or_none()
            risk_pt = _d(rb_med).quantize(Decimal("1")) if rb_med is not None else Decimal("7500")

        events_by_uid = _rows_to_bar_events(clean_rows, meta_by_uid)
        bars_map_dict = load_5m_bars_map(conn, list(meta_by_uid.keys()), None)
        bars_from_iso = (
            min(b["start_ts"] for v in bars_map_dict.values() for b in v).isoformat()
            if bars_map_dict
            else None
        )
        bars_to_iso = (
            max(b["end_ts"] for v in bars_map_dict.values() for b in v).isoformat()
            if bars_map_dict
            else None
        )

        strategies_out: dict[str, Any] = {}
        prev_strats = (prev or {}).get("strategies") if isinstance(prev, Mapping) else {}
        if not isinstance(prev_strats, Mapping):
            prev_strats = {}
        resumed_any = False

        for strat, binding in zip(strategies, bindings, strict=True):
            sid = str(strat.params.strategy_id)
            prev_entry: Any = prev_strats.get(sid)
            prev_state: dict[str, Any] | None = None
            actions_from: datetime | None = None
            raw_ps: Any = prev_entry.get("state") if isinstance(prev_entry, Mapping) else None
            if isinstance(raw_ps, dict):
                cand_state: dict[str, Any] = dict(raw_ps)
                last_s = cand_state.get("last_start_ts")
                raw_pe: Any = cand_state.get("params_echo")
                params_prev: Mapping[str, Any] = raw_pe if isinstance(raw_pe, Mapping) else {}
                same_cfg = (
                    params_prev.get("code_version") == S0_CODE_VERSION
                    and abs(_d(params_prev.get("risk_per_trade_rub") or 0) - risk_pt)
                    < Decimal("0.01")
                    and int(params_prev.get("max_concurrent_positions") or 0)
                    == max_concurrent_positions
                    and abs(_d(params_prev.get("slippage_bps_per_side") or 0) - slippage_bps)
                    < Decimal("0.0001")
                    and abs(_d(params_prev.get("commission_bps_per_side") or 0) - comm_bps)
                    < Decimal("0.02")
                )
                if last_s and same_cfg:
                    last_dt = datetime.fromisoformat(str(last_s).replace("Z", "+00:00")).astimezone(
                        UTC
                    )
                    prev_state = cand_state
                    actions_from = last_dt + timedelta(minutes=5)
                    resumed_any = True

            sim = run_bar_simulation(
                strategy=strat,
                bars_by_uid=events_by_uid,
                meta_by_uid=meta_by_uid,
                code_version=S0_CODE_VERSION,
                risk_per_trade_rub=risk_pt,
                initial_cash_rub=initial_cash,
                max_position_notional_share=Decimal("0.05"),
                max_concurrent_positions=max_concurrent_positions,
                commission_bps_per_side=comm_bps,
                slippage_bps_per_side=slippage_bps,
                eval_from_ts=actions_from,
                actions_from_start_ts=actions_from,
                close_open_at_end=False,
                initial_state=prev_state,
            )
            compact_st = _compact_state_for_storage(sim.state)
            strategies_out[sid] = {
                "strategy_id": sid,
                "label_ru": str(binding.get("label_ru") or sid),
                "state": compact_st,
                "stored_cycles_count": len(compact_st.get("cycles") or []),
            }

        payload = {
            "snapshot_version": 1,
            "computed_at": now_utc.isoformat(),
            "bars_from": bars_from_iso,
            "bars_to": bars_to_iso,
            "universe_uids_count": len(meta_by_uid),
            "s0_code_version": S0_CODE_VERSION,
            "incremental": resumed_any,
            "costs": {
                "commission_bps_per_side": float(comm_bps),
                "slippage_bps_per_side": float(slippage_bps),
            },
            "sizing": {
                "risk_per_trade_rub": format(risk_pt, "f"),
                "max_position_notional_share": "0.05",
                "max_concurrent_positions": max_concurrent_positions,
            },
            "model_assumption_ru": (
                "Теневой пересчёт S0 Frozen Baseline: три НЕИЗМЕНЁННЫХ стратегии с параметрами по умолчанию "
                "из strategies/top100_trio.py на тех же закрытых 5m барах БД и той же вселенной топ-100, "
                "без ордеров брокеру и без L2-задержки человека (S0 берёт все сигналы механически). "
                "Исполнение только на OPEN следующего бара после закрытия бара сигнала; начальный стоп "
                "проверяется внутри бара (стоп приоритетнее, гэп через стоп — по open); выход FLAT/max_hold "
                "на open следующего бара. Комиссия и проскальзывание взяты из поля costs. Риск на сделку и "
                "лимит номинала позиции соответствуют ядру песочницы (risk_budget ~7500 ₽, max_order_notional 5% NAV, "
                "максимум max_concurrent_positions одновременных позиций на стратегию). Это МОДЕЛЬНЫЙ теневой ряд, "
                "не реальный PnL счетов; для оценки превосходства нужна выборка недель/месяцев и N сделок. "
                "Отбор баров ведётся по биржевому времени закрытия end_ts (поле available_ts в bars — время "
                "загрузки поллером и на бэкфилле отстаёт на часы; сигнал исполняется на open следующего бара)."
            ),
            "strategies": strategies_out,
        }
        append_audit_sqlalchemy(
            conn,
            event_type=S0_SNAPSHOT_EVENT,
            actor="quant-s0-shadow-updater",
            trace_id=f"s0shadow-{now_utc.strftime('%Y%m%d%H%M%S')}",
            payload=payload,
            occurred_at=now_utc,
        )
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Incremental S0 Frozen Baseline shadow update")
    parser.add_argument("--slippage-bps", type=float, default=2.0)
    parser.add_argument("--risk-per-trade-rub", type=float, default=0.0)
    parser.add_argument("--max-concurrent-positions", type=int, default=8)
    args = parser.parse_args()

    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise SystemExit("DATABASE_URL is required")
    engine = create_engine(url, pool_pre_ping=True, future=True)
    try:
        payload = update_s0_snapshot(
            engine,
            slippage_bps=Decimal(str(args.slippage_bps)),
            risk_per_trade_rub=(
                Decimal(str(args.risk_per_trade_rub)) if args.risk_per_trade_rub > 0 else None
            ),
            max_concurrent_positions=int(args.max_concurrent_positions),
        )
    finally:
        engine.dispose()
    summary = {
        k: len(v.get("state", {}).get("cycles", [])) for k, v in payload["strategies"].items()
    }
    print(
        json.dumps(
            {
                "ok": True,
                "computed_at": payload["computed_at"],
                "incremental": payload["incremental"],
                "bars_to": payload["bars_to"],
                "s0_closed_cycles_per_strategy": summary,
            },
            ensure_ascii=False,
        )
    )
    return 0


def _compact_state_for_storage(state: Mapping[str, Any]) -> dict[str, Any]:
    """Bound snapshot size in audit_log without affecting simulation continuity.

    Positions/pending/cash/last_prices/stats are exact resume inputs; only display history arrays
    (closed cycles list and daily NAV map) are trimmed to a bounded tail.
    """
    out = dict(state)
    cyc = list(out.get("cycles") or [])
    out["cycles"] = cyc[-300:]
    dn = list(out.get("daily_nav") or [])
    out["daily_nav"] = dn[-90:]
    out["history_tail_note"] = (
        "В снимке хранятся последние до 300 циклов и до 90 дневных точек NAV; непрерывность позиций/кэша/очереди точная (state для resume полный)."
    )
    return out


if __name__ == "__main__":
    raise SystemExit(main())
