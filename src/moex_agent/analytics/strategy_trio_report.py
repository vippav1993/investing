"""Read-only per-strategy analytics for the 3-strategy sandbox trio (ADR-0023).

Import-linter contract: analytics never imports brokers/execution/risk/backtest/api.
All inputs come from read-only PostgreSQL SELECTs on ledger/OMS/signals/audit tables.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Connection

from moex_agent.strategies.features import prior_donchian_high, prior_donchian_low, sma_series
from moex_agent.strategies.top100_trio import (
    BollingerRsiParams,
    DonchianRvolParams,
    TrendPullbackParams,
    build_trio_strategies,
)

ZERO = Decimal("0")
ONE_HUNDRED = Decimal("100")


def _d(val: Any) -> Decimal:
    if val is None:
        return ZERO
    return Decimal(str(val))


def _price_short(val: Any) -> str:
    if val is None:
        return "н/д"
    s = format(_d(val), "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def _money(val: Decimal) -> str:
    return format(val.quantize(Decimal("0.01")), "f")


def _signed_money(val: Decimal) -> str:
    q = val.quantize(Decimal("0.01"))
    return f"+{format(q, 'f')}" if q > 0 else format(q, "f")


def _pct(num: Decimal, den: Decimal) -> float | None:
    if den <= 0:
        return None
    return float((num / den * ONE_HUNDRED).quantize(Decimal("0.01")))


def day_bounds_utc(report_date: date, timezone_name: str) -> tuple[datetime, datetime]:
    tz = ZoneInfo(timezone_name)
    start_local = datetime.combine(report_date, time(0, 0, 0), tzinfo=tz)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


def compute_fifo_cycles(
    fills: Sequence[Mapping[str, Any]],
    *,
    default_lot_sizes: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Pure FIFO closed-cycle accounting on fills ordered by (trade_ts, ingest_seq).

    Each closed cycle starts when net position of an instrument moves 0 -> non-zero and ends when
    net position returns to 0 (flips close prior cycle and immediately open a new one).
    Realized PnL legs include pro-rata entry and exit commissions so cycle net PnL is net of fees.
    """
    lot_map = default_lot_sizes or {}
    queues: dict[str, list[list[Any]]] = {}
    pos_sign: dict[str, int] = {}
    net_lots: dict[str, int] = {}
    cyc_active: dict[str, bool] = {}
    cyc_dir: dict[str, str] = {}
    cyc_opened_ts: dict[str, datetime] = {}
    cyc_gross: dict[str, Decimal] = {}
    cyc_comm: dict[str, Decimal] = {}
    cyc_net: dict[str, Decimal] = {}

    cycles: list[dict[str, Any]] = []
    realized_legs_net = ZERO
    realized_legs_gross = ZERO
    comm_total_all = ZERO
    turnover_total = ZERO

    def _close_leg(uid: str, take: int, fill_price: Decimal, fill_cpl: Decimal) -> None:
        nonlocal realized_legs_net, realized_legs_gross
        q = queues[uid]
        need = take
        ps = pos_sign[uid]
        while need > 0 and q:
            front = q[0]
            avail = int(front[0])
            use = min(need, avail)
            lot_price = Decimal(str(front[1]))
            lot_cpl = Decimal(str(front[2]))
            gross = (
                (fill_price - lot_price) * Decimal(use) * Decimal(lot_map.get(uid, 1)) * Decimal(ps)
            )
            comm = Decimal(use) * (lot_cpl + fill_cpl)
            net = gross - comm
            realized_legs_gross += gross
            realized_legs_net += net
            cyc_gross[uid] += gross
            cyc_comm[uid] += comm
            cyc_net[uid] += net
            front[0] = avail - use
            need -= use
            if int(front[0]) == 0:
                q.pop(0)

    for f in sorted(fills, key=lambda r: (r["trade_ts"], int(r.get("ingest_seq") or 0))):
        uid = str(f["instrument_uid"])
        side = str(f["side"]).upper()
        qty = int(f["qty_lots"])
        if qty < 1:
            continue
        price = _d(f["price"])
        comm = _d(f["commission_rub"])
        ts = f["trade_ts"]
        if not isinstance(ts, datetime):
            continue
        comm_total_all += comm
        turnover_total += price * Decimal(qty) * Decimal(lot_map.get(uid, 1))
        cpl = comm / Decimal(qty)
        s_sign = 1 if side == "BUY" else -1

        queues.setdefault(uid, [])
        pos_sign.setdefault(uid, 0)
        net_lots.setdefault(uid, 0)
        cyc_active.setdefault(uid, False)
        cyc_gross.setdefault(uid, ZERO)
        cyc_comm.setdefault(uid, ZERO)
        cyc_net.setdefault(uid, ZERO)

        cur_sign = pos_sign[uid]
        if cur_sign == 0 or s_sign == cur_sign:
            if not cyc_active[uid]:
                cyc_active[uid] = True
                cyc_dir[uid] = "LONG" if s_sign > 0 else "SHORT"
                cyc_opened_ts[uid] = ts
                cyc_gross[uid] = ZERO
                cyc_comm[uid] = ZERO
                cyc_net[uid] = ZERO
            queues[uid].append([qty, price, cpl])
            net_lots[uid] += s_sign * qty
            pos_sign[uid] = s_sign
            continue

        open_abs = abs(net_lots[uid])
        closing = min(open_abs, qty)
        _close_leg(uid, closing, price, cpl)
        net_lots[uid] += s_sign * closing
        rem = qty - closing

        if net_lots[uid] == 0:
            dur = max(0, int((ts - cyc_opened_ts[uid]).total_seconds()))
            cycles.append(
                {
                    "instrument_uid": uid,
                    "direction": cyc_dir[uid],
                    "opened_ts": cyc_opened_ts[uid].isoformat(),
                    "closed_ts": ts.isoformat(),
                    "duration_seconds": dur,
                    "gross_pnl_rub": _money(cyc_gross[uid]),
                    "commission_rub": _money(cyc_comm[uid]),
                    "net_pnl_rub_dec": cyc_net[uid],
                }
            )
            cyc_active[uid] = False
            pos_sign[uid] = 0
            queues[uid] = []

        if rem > 0:
            cyc_active[uid] = True
            cyc_dir[uid] = "LONG" if s_sign > 0 else "SHORT"
            cyc_opened_ts[uid] = ts
            cyc_gross[uid] = ZERO
            cyc_comm[uid] = ZERO
            cyc_net[uid] = ZERO
            queues[uid].append([rem, price, cpl])
            net_lots[uid] = s_sign * rem
            pos_sign[uid] = s_sign

    clean_cycles = [
        {k: v for k, v in c.items() if k != "net_pnl_rub_dec"}
        | {"net_pnl_rub": _money(c["net_pnl_rub_dec"])}
        for c in cycles
    ]
    return {
        "cycles": clean_cycles,
        "cycles_with_dec": cycles,
        "realized_legs_net_rub": _money(realized_legs_net),
        "realized_legs_gross_rub": _money(realized_legs_gross),
        "commissions_all_fills_rub": _money(comm_total_all),
        "turnover_all_fills_rub": _money(turnover_total),
        "open_lots_by_uid": {u: n for u, n in net_lots.items() if n != 0},
    }


def summarize_cycles(cycles_with_dec: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    n = len(cycles_with_dec)
    wins = 0
    sum_net = ZERO
    sum_long = ZERO
    sum_short = ZERO
    n_long = 0
    n_short = 0
    vals: list[Decimal] = []
    for c in cycles_with_dec:
        v = c["net_pnl_rub_dec"]
        if not isinstance(v, Decimal):
            v = _d(v)
        vals.append(v)
        sum_net += v
        if v > 0:
            wins += 1
        if str(c["direction"]) == "LONG":
            n_long += 1
            sum_long += v
        else:
            n_short += 1
            sum_short += v
    avg = (sum_net / Decimal(n)).quantize(Decimal("0.01")) if n else None
    return {
        "closed_cycles": n,
        "closed_cycles_long": n_long,
        "closed_cycles_short": n_short,
        "wins": wins,
        "win_rate_pct": _pct(Decimal(wins), Decimal(n)),
        "closed_cycles_net_pnl_rub": _money(sum_net),
        "long_closed_net_pnl_rub": _money(sum_long),
        "short_closed_net_pnl_rub": _money(sum_short),
        "avg_closed_cycle_net_rub": format(avg, "f") if avg is not None else None,
        "best_closed_cycle_rub": _money(max(vals)) if vals else None,
        "worst_closed_cycle_rub": _money(min(vals)) if vals else None,
    }


def _uid_meta_and_lots(
    conn: Connection, account_id: str
) -> tuple[dict[str, dict[str, str]], list[dict[str, Any]]]:
    uid_rows = conn.execute(
        text(
            "SELECT instrument_uid FROM fills WHERE account_id = :a UNION SELECT instrument_uid FROM position_ledger WHERE account_id = :a"
        ),
        {"a": account_id},
    ).fetchall()
    uids = [str(r[0]) for r in uid_rows]
    meta: dict[str, dict[str, str]] = {}
    params: list[dict[str, Any]] = []
    if not uids:
        return meta, params
    stmt_m = text(
        "SELECT instrument_uid, ticker, class_code FROM instruments WHERE instrument_uid IN :uids"
    ).bindparams(bindparam("uids", expanding=True))
    for r in conn.execute(stmt_m, {"uids": uids}).fetchall():
        meta[str(r[0])] = {"ticker": str(r[1]), "class_code": str(r[2])}
    stmt_p = text(
        "SELECT instrument_uid, lot_size, valid_from, valid_to, min_price_increment"
        " FROM instrument_params_history"
        " WHERE instrument_uid IN :uids ORDER BY valid_from ASC"
    ).bindparams(bindparam("uids", expanding=True))
    for r in conn.execute(stmt_p, {"uids": uids}).fetchall():
        params.append(
            {
                "uid": str(r[0]),
                "lot_size": int(r[1]),
                "vf": r[2].astimezone(UTC),
                "vt": r[3].astimezone(UTC) if r[3] is not None else None,
                "tick": r[4],
            }
        )
    return meta, params


_TRIO_PARAMS_BY_ID: dict[str, Any] = {
    str(st.params.strategy_id): st.params for st in build_trio_strategies()
}


def _price4(val: Any) -> str:
    if val is None:
        return "н/д"
    return _price_short(_d(val).quantize(Decimal("0.0001")))


def _lot_at(params: Sequence[Mapping[str, Any]], uid: str, ts: datetime) -> int:
    best: int | None = None
    for p in params:
        if p["uid"] == uid and p["vf"] <= ts and (p["vt"] is None or ts < p["vt"]):
            best = int(p["lot_size"])
    if best is not None:
        return best
    for p in params:
        if p["uid"] == uid:
            return int(p["lot_size"])
    return 1


def _positions_at(conn: Connection, account_id: str, cutoff: datetime) -> dict[str, int]:
    rows = conn.execute(
        text(
            "SELECT instrument_uid, COALESCE(SUM(qty_lots_delta), 0)::bigint FROM position_ledger"
            " WHERE account_id = :a AND trade_ts < :cut GROUP BY instrument_uid"
            " HAVING COALESCE(SUM(qty_lots_delta), 0) <> 0"
        ),
        {"a": account_id, "cut": cutoff},
    ).fetchall()
    return {str(r[0]): int(r[1]) for r in rows}


def _bar_ts_utc(val: Any) -> datetime | None:
    if not isinstance(val, datetime) or val.tzinfo is None or val.utcoffset() is None:
        return None
    return val.astimezone(UTC)


def fifo_open_entry_price(
    fills: Sequence[Mapping[str, Any]], *, instrument_uid: str
) -> Decimal | None:
    """Average entry price per share of currently open FIFO lots (commission excluded, pure math)."""
    q: list[list[Any]] = []
    pos = 0
    rows = [f for f in fills if str(f["instrument_uid"]) == instrument_uid]
    rows.sort(key=lambda r: (r["trade_ts"], int(r.get("ingest_seq") or 0)))
    for f in rows:
        side = str(f["side"]).upper()
        qty = int(f["qty_lots"])
        if qty < 1 or side not in ("BUY", "SELL"):
            continue
        delta = qty if side == "BUY" else -qty
        price = _d(f["price"])
        if price <= 0:
            continue
        prev = pos
        pos += delta
        rem = delta
        if prev == 0 or (prev > 0) == (delta > 0):
            q.append([abs(delta), price])
            continue
        take = min(abs(prev), abs(rem))
        left_to_close = take
        while left_to_close > 0 and q:
            front = q[0]
            use = min(int(front[0]), left_to_close)
            front[0] = int(front[0]) - use
            left_to_close -= use
            if int(front[0]) == 0:
                q.pop(0)
        if (prev > 0) != (pos > 0) and pos != 0:
            new_qty = abs(pos)
            q.append([new_qty, price])
    total_lots = sum(int(x[0]) for x in q)
    if total_lots <= 0 or pos == 0:
        return None
    total_cost = sum(Decimal(int(x[0])) * Decimal(str(x[1])) for x in q)
    return total_cost / Decimal(total_lots)


def compute_exit_level_metrics(
    *,
    mark_price: Decimal | None,
    level_price: Decimal | None,
    qty_lots: int,
    lot_size: int,
    entry_price: Decimal | None,
) -> dict[str, str | None]:
    """Signed % from current mark to exit level and expected PnL RUB at level vs open FIFO cost basis."""
    dist_pct: str | None = None
    if mark_price is not None and mark_price > 0 and level_price is not None and level_price > 0:
        q = ((level_price - mark_price) / mark_price * Decimal("100")).quantize(Decimal("0.01"))
        sign_txt = "+" if q > 0 else ""
        dist_pct = f"{sign_txt}{format(q, 'f')}"
    pnl_rub: str | None = None
    if entry_price is not None and level_price is not None and qty_lots != 0 and lot_size >= 1:
        raw = (level_price - entry_price) * Decimal(lot_size) * Decimal(qty_lots)
        pnl_rub = _signed_money(raw)
    return {"distance_pct": dist_pct, "pnl_at_level_rub": pnl_rub}


def compute_strategy_exit_level(
    strategy_id: str,
    qty_lots: int,
    bars: Sequence[Mapping[str, Any]],
    *,
    as_of: datetime,
    bars_history_used: int = 120,
) -> dict[str, Any]:
    """Current price trigger/target level of the strategy's exit rule (pure Decimal, read-only).

    Mirrors exact formulas in top100_trio on the same PIT-clean closed 5m bar window:
    - S1 (TrendPullback): SMA(exit_sma_window=20) of closes; LONG exits on close < SMA20, SHORT on close > SMA20.
    - S2 (DonchianRvol): min(low) / max(high) of exit_lookback=10 prior bars (excluding the last closed bar);
      LONG exits on close < prior low channel, SHORT on close > prior high channel.
    - S3 (BollingerRsiReversion): SMA(bb_window=20) target `mid` including last bar;
      LONG target close >= mid, SHORT target close <= mid (plus ADX>30 / time-stop exits).
    """
    as_of_utc = as_of.astimezone(UTC)
    merged: dict[datetime, Mapping[str, Any]] = {}
    for b in bars:
        if b.get("is_stale"):
            continue
        st = _bar_ts_utc(b.get("start_ts"))
        en = _bar_ts_utc(b.get("end_ts"))
        av = _bar_ts_utc(b.get("available_ts"))
        if st is None or en is None or av is None:
            continue
        if en <= as_of_utc and av <= as_of_utc:
            merged[st] = b
    ordered = [merged[k] for k in sorted(merged)][-max(1, int(bars_history_used)) :]

    p = _TRIO_PARAMS_BY_ID.get(strategy_id)
    if p is None:
        return {
            "price": None,
            "basis_ru": None,
            "trigger_met": False,
            "rule_ru": "Неизвестный strategy_id трио — уровень выхода не рассчитывается.",
        }
    min_bars = int(p.min_bars)
    if len(ordered) < min_bars:
        return {
            "price": None,
            "basis_ru": None,
            "trigger_met": False,
            "rule_ru": f"Недостаточно закрытых 5m баров ({len(ordered)} из {min_bars}) для расчёта уровня выхода стратегии.",
        }

    closes = [_d(b["close"]) for b in ordered]
    highs = [_d(b["high"]) for b in ordered]
    lows = [_d(b["low"]) for b in ordered]
    idx = len(closes) - 1
    last_close = closes[idx]
    is_long = qty_lots > 0
    side_txt = "LONG" if is_long else "SHORT"
    common_tail = (
        " Уровень динамический и пересчитывается на каждом новом закрытом 5m баре (не фиксированная лимитная заявка). "
        "Закрытие по этому сигналу выполняется после нажатия L2-карточки в Telegram (TTL 180 с). "
        "Колонка «Стоп» закрывает позицию автоматически и сразу, без кнопки."
    )

    if isinstance(p, TrendPullbackParams):
        sma_val = sma_series(closes, p.exit_sma_window)[-1]
        if sma_val is None or sma_val <= 0:
            return {
                "price": None,
                "basis_ru": None,
                "trigger_met": False,
                "rule_ru": "SMA20 не рассчитана по доступным барам.",
            }
        level = sma_val
        trigger_met = (last_close < level) if is_long else (last_close > level)
        basis = f"SMA{p.exit_sma_window}"
        cmp_txt = "ниже" if is_long else "выше"
        rule = (
            f"Плановый выход S1 (тренд-откат): сигнал закрытия {side_txt} формируется при закрытии 5m бара {cmp_txt} "
            f"{basis} ({_price4(level)} ₽; последнее закрытие 5m — {_price4(last_close)} ₽). "
            f"Дополнительный выход — тайм-стоп после {p.max_hold_bars} баров (~2 ч) удержания; фиксированного тейк-профита нет."
            + common_tail
        )
    elif isinstance(p, DonchianRvolParams):
        if idx < p.exit_lookback:
            return {
                "price": None,
                "basis_ru": None,
                "trigger_met": False,
                "rule_ru": "Недостаточно баров для канала Дончиана выхода.",
            }
        if is_long:
            level = prior_donchian_low(lows, idx, p.exit_lookback)
            basis = f"канал low {p.exit_lookback}"
            cond_desc = f"ниже минимума low {p.exit_lookback} предыдущих баров (без последнего закрытого бара)"
            trigger_met = last_close < level
        else:
            level = prior_donchian_high(highs, idx, p.exit_lookback)
            basis = f"канал high {p.exit_lookback}"
            cond_desc = f"выше максимума high {p.exit_lookback} предыдущих баров (без последнего закрытого бара)"
            trigger_met = last_close > level
        rule = (
            f"Плановый выход S2 (Дончиан): сигнал закрытия {side_txt} формируется при закрытии 5m бара {cond_desc} = "
            f"{_price4(level)} ₽ (последнее закрытие 5m — {_price4(last_close)} ₽). "
            f"Дополнительный выход — тайм-стоп после {p.max_hold_bars} баров (~3 ч) удержания; фиксированного тейк-профита нет."
            + common_tail
        )
    elif isinstance(p, BollingerRsiParams):
        if idx + 1 < p.bb_window:
            return {
                "price": None,
                "basis_ru": None,
                "trigger_met": False,
                "rule_ru": "Недостаточно баров для SMA20 Боллинджера.",
            }
        win = closes[idx - p.bb_window + 1 : idx + 1]
        level = sum(win, Decimal("0")) / Decimal(len(win))
        basis = f"цель SMA{p.bb_window}"
        trigger_met = (last_close >= level) if is_long else (last_close <= level)
        cmp_txt = ">= (достигла или выше)" if is_long else "<= (достигла или ниже)"
        rule = (
            f"Цель закрытия S3 (возврат к средней): сигнал закрытия {side_txt} по цели формируется при закрытии 5m бара "
            f"{cmp_txt} средней SMA({p.bb_window}) = {_price4(level)} ₽ (последнее закрытие 5m — {_price4(last_close)} ₽). "
            f"Другие выходы S3: ADX > {p.adx_trend_break} (выход из боковика) или тайм-стоп {p.max_hold_bars} баров (~80 мин); "
            "фиксированного тейк-профита нет." + common_tail
        )
    else:
        return {
            "price": None,
            "basis_ru": None,
            "trigger_met": False,
            "rule_ru": "Тип параметров стратегии не поддерживается.",
        }

    return {
        "price": format(level, "f"),
        "basis_ru": basis,
        "trigger_met": trigger_met,
        "last_bar_close": format(last_close, "f"),
        "rule_ru": rule,
    }


def _mark_price(conn: Connection, account_id: str, uid: str, cutoff: datetime) -> Decimal | None:
    row = conn.execute(
        text(
            "SELECT close FROM bars WHERE instrument_uid = :u AND end_ts <= :cut"
            " ORDER BY end_ts DESC LIMIT 1"
        ),
        {"u": uid, "cut": cutoff},
    ).first()
    if row is not None and row[0] is not None:
        return _d(row[0])
    f = conn.execute(
        text(
            "SELECT price FROM fills WHERE account_id = :a AND instrument_uid = :u AND trade_ts <= :cut"
            " ORDER BY trade_ts DESC LIMIT 1"
        ),
        {"a": account_id, "u": uid, "cut": cutoff},
    ).first()
    return _d(f[0]) if f is not None and f[0] is not None else None


def _equity_at(
    conn: Connection,
    account_id: str,
    cutoff: datetime,
    meta: Mapping[str, Mapping[str, str]],
    params: Sequence[Mapping[str, Any]],
) -> tuple[Decimal, Decimal, Decimal, list[dict[str, Any]]]:
    cash = _d(
        conn.execute(
            text(
                "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger WHERE account_id = :a AND effective_ts < :cut"
            ),
            {"a": account_id, "cut": cutoff},
        ).scalar_one()
    )
    pos = _positions_at(conn, account_id, cutoff)
    mv = ZERO
    positions_detail: list[dict[str, Any]] = []
    for uid, qty in sorted(pos.items(), key=lambda kv: meta.get(kv[0], {}).get("ticker", kv[0])):
        ls = _lot_at(params, uid, cutoff)
        px = _mark_price(conn, account_id, uid, cutoff)
        val = Decimal(qty * ls) * px if px is not None else ZERO
        mv += val
        info = meta.get(uid, {})
        positions_detail.append(
            {
                "instrument_uid": uid,
                "ticker": info.get("ticker", uid[:8]),
                "class_code": info.get("class_code", ""),
                "qty_lots": qty,
                "side_ru": "LONG" if qty > 0 else "SHORT",
                "lot_size": ls,
                "mark_price": format(px, "f") if px is not None else None,
                "market_value_signed_rub": _money(val),
            }
        )
    equity = cash + mv
    return equity, cash, mv, positions_detail


def build_strategy_trio_report(
    conn: Connection,
    *,
    bindings: Sequence[Mapping[str, Any]],
    report_date: date,
    timezone_name: str = "Europe/Moscow",
    universe_summary: Mapping[str, Any] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    now = (now_utc or datetime.now(UTC)).astimezone(UTC)
    d0, d1 = day_bounds_utc(report_date, timezone_name)
    day_end_capped = min(d1, now + timedelta(seconds=1))

    strategies_out: list[dict[str, Any]] = []
    for b in bindings:
        sid = str(b["strategy_id"])
        aid = str(b["account_id"])
        label = str(b.get("label_ru") or sid)

        meta, params = _uid_meta_and_lots(conn, aid)
        lot_defaults: dict[str, int] = {}
        for p in params:
            lot_defaults.setdefault(str(p["uid"]), int(p["lot_size"]))

        fills_rows = (
            conn.execute(
                text(
                    "SELECT instrument_uid, side, qty_lots, price, commission_rub, trade_ts, ingest_seq"
                    " FROM fills WHERE account_id = :a AND trade_ts < :cut ORDER BY trade_ts ASC, ingest_seq ASC"
                ),
                {"a": aid, "cut": day_end_capped},
            )
            .mappings()
            .all()
        )
        fills = [dict(r) for r in fills_rows]

        day_fills_count = sum(1 for f in fills if d0 <= f["trade_ts"] < d1)
        day_comm = sum((_d(f["commission_rub"]) for f in fills if d0 <= f["trade_ts"] < d1), ZERO)
        day_turnover = sum(
            (
                _d(f["price"])
                * Decimal(int(f["qty_lots"]))
                * Decimal(_lot_at(params, str(f["instrument_uid"]), f["trade_ts"]))
                for f in fills
                if d0 <= f["trade_ts"] < d1
            ),
            ZERO,
        )

        fifo_all = compute_fifo_cycles(fills, default_lot_sizes=lot_defaults)
        cycles_all_dec = fifo_all["cycles_with_dec"]
        cycles_day_dec = [
            c for c in cycles_all_dec if d0 <= datetime.fromisoformat(str(c["closed_ts"])) < d1
        ]

        eq_end, cash_end, mv_end, pos_detail = _equity_at(conn, aid, day_end_capped, meta, params)
        eq_start, _c0, _m0, _pd0 = _equity_at(conn, aid, d0, meta, params)
        ext_flow_day = _d(
            conn.execute(
                text(
                    "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger"
                    " WHERE account_id = :a AND entry_type IN ('CASH_DEPOSIT','CASH_WITHDRAWAL')"
                    " AND effective_ts >= :d0 AND effective_ts < :d1"
                ),
                {"a": aid, "d0": d0, "d1": day_end_capped},
            ).scalar_one()
        )
        ext_flow_all = _d(
            conn.execute(
                text(
                    "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger"
                    " WHERE account_id = :a AND entry_type IN ('CASH_DEPOSIT','CASH_WITHDRAWAL') AND effective_ts < :cut"
                ),
                {"a": aid, "cut": day_end_capped},
            ).scalar_one()
        )
        day_pnl = eq_end - eq_start - ext_flow_day
        total_pnl = eq_end - ext_flow_all

        # Attach protective stop and strategy exit trigger/target level to open positions.
        cut_bars = min(day_end_capped, now)
        for pd_row in pos_detail:
            uid = str(pd_row["instrument_uid"])
            st_row = conn.execute(
                text(
                    "SELECT s.invalidation_price FROM order_intents oi"
                    " JOIN signals s ON s.signal_id = oi.signal_id"
                    " JOIN orders o ON o.intent_id = o.intent_id"
                    " WHERE oi.account_id = :a AND oi.instrument_uid = :u AND oi.position_effect = 'OPEN'"
                    " AND o.filled_qty_lots > 0 AND s.invalidation_price IS NOT NULL"
                    " ORDER BY oi.created_at DESC LIMIT 1"
                ),
                {"a": aid, "u": uid},
            ).first()
            pd_row["stop_price"] = (
                format(_d(st_row[0]), "f") if st_row is not None and st_row[0] is not None else None
            )
            bar_rows = (
                conn.execute(
                    text(
                        "SELECT start_ts, end_ts, available_ts, open, high, low, close, is_stale"
                        " FROM bars WHERE instrument_uid = :u AND timeframe = '5m' AND is_stale = FALSE"
                        " AND end_ts <= :cut AND available_ts <= :cut"
                        " ORDER BY start_ts DESC, available_ts DESC LIMIT 120"
                    ),
                    {"u": uid, "cut": cut_bars},
                )
                .mappings()
                .all()
            )
            pe_info = compute_strategy_exit_level(
                sid,
                int(pd_row["qty_lots"]),
                [dict(r) for r in bar_rows],
                as_of=cut_bars,
            )
            fl_row = conn.execute(
                text(
                    "SELECT ref_price, valid_until FROM signals"
                    " WHERE strategy_id = :s AND instrument_uid = :u AND direction = 'FLAT'"
                    " AND code_version <> 'autostop-trio-v1' AND valid_until > :now"
                    " ORDER BY generated_at DESC LIMIT 1"
                ),
                {"s": sid, "u": uid, "now": now},
            ).first()
            signal_active = fl_row is not None
            pd_row["planned_exit_price"] = pe_info["price"]
            pd_row["planned_exit_basis_ru"] = pe_info["basis_ru"]
            pd_row["planned_exit_trigger_met"] = bool(pe_info["trigger_met"])
            pd_row["close_signal_active"] = signal_active
            active_note = ""
            if signal_active and fl_row is not None:
                vu = fl_row[1]
                vu_msk = (
                    vu.astimezone(ZoneInfo("Europe/Moscow")).strftime("%H:%M")
                    if isinstance(vu, datetime)
                    else ""
                )
                active_note = (
                    f" Сейчас уже действует сигнал закрытия (FLAT, до {vu_msk} МСК): если L2-карточка пришла в Telegram —"
                    " закрытие по её кнопке; если карточки нет, она могла не пройти лимит частоты отправки карточек или риск-фильтр."
                )
            entry_px = fifo_open_entry_price(fills, instrument_uid=uid)
            pd_row["entry_price"] = format(entry_px, "f") if entry_px is not None else None
            mark_val = _d(pd_row["mark_price"]) if pd_row.get("mark_price") is not None else None
            level_val = _d(pe_info["price"]) if pe_info.get("price") is not None else None
            metrics = compute_exit_level_metrics(
                mark_price=mark_val,
                level_price=level_val,
                qty_lots=int(pd_row["qty_lots"]),
                lot_size=int(pd_row.get("lot_size") or 1),
                entry_price=entry_px,
            )
            pd_row["planned_exit_distance_pct"] = metrics["distance_pct"]
            pd_row["planned_pnl_at_level_rub"] = metrics["pnl_at_level_rub"]
            pd_row["planned_exit_rule_ru"] = (
                str(pe_info["rule_ru"])
                + active_note
                + (
                    f" Средняя цена открытых лотов (FIFO): {_price4(entry_px)} ₽; "
                    f"ожидаемый PnL при закрытии по этому уровню: {metrics['pnl_at_level_rub'] or 'н/д'} ₽ (до комиссии и без учёта проскальзывания)."
                    if entry_px is not None
                    else ""
                )
            )
        long_open = sum(1 for p in pos_detail if int(p["qty_lots"]) > 0)
        short_open = sum(1 for p in pos_detail if int(p["qty_lots"]) < 0)

        # Signal & risk statistics (exclude synthetic auto-stop signal rows via code_version).
        sig_rows = conn.execute(
            text(
                "SELECT direction, count(*)::bigint AS n FROM signals"
                " WHERE strategy_id = :s AND code_version <> 'autostop-trio-v1'"
                " AND generated_at >= :d0 AND generated_at < :d1 GROUP BY direction"
            ),
            {"s": sid, "d0": d0, "d1": day_end_capped},
        ).fetchall()
        sig_dir = {str(r[0]): int(r[1]) for r in sig_rows}
        sig_tot_row = conn.execute(
            text(
                "SELECT direction, count(*)::bigint FROM signals"
                " WHERE strategy_id = :s AND code_version <> 'autostop-trio-v1'"
                " AND generated_at < :cut GROUP BY direction"
            ),
            {"s": sid, "cut": day_end_capped},
        ).fetchall()
        sig_tot = {str(r[0]): int(r[1]) for r in sig_tot_row}

        risk_rows = conn.execute(
            text(
                "SELECT rd.approved, count(*)::bigint FROM risk_decisions rd"
                " JOIN signals s ON s.signal_id = rd.signal_id"
                " WHERE s.strategy_id = :s AND s.code_version <> 'autostop-trio-v1'"
                " AND rd.decided_at >= :d0 AND rd.decided_at < :d1 GROUP BY rd.approved"
            ),
            {"s": sid, "d0": d0, "d1": day_end_capped},
        ).fetchall()
        risk_map = {bool(r[0]): int(r[1]) for r in risk_rows}

        rule_rows = conn.execute(
            text(
                "SELECT rcode, count(*)::bigint AS n FROM risk_decisions rd"
                " JOIN signals s ON s.signal_id = rd.signal_id"
                " CROSS JOIN LATERAL jsonb_array_elements_text(rd.rule_codes) AS rcode"
                " WHERE s.strategy_id = :s AND s.code_version <> 'autostop-trio-v1'"
                " AND rd.approved = FALSE AND rd.decided_at >= :d0 AND rd.decided_at < :d1"
                " GROUP BY rcode ORDER BY n DESC, rcode ASC LIMIT 5"
            ),
            {"s": sid, "d0": d0, "d1": day_end_capped},
        ).fetchall()
        top_rules = [{"code": str(r[0]), "count": int(r[1])} for r in rule_rows]

        ap_row = (
            conn.execute(
                text(
                    "SELECT count(*)::bigint AS issued,"
                    " count(*) FILTER (WHERE a.used_at IS NOT NULL)::bigint AS used,"
                    " count(*) FILTER (WHERE a.used_at IS NULL AND a.expires_at <= :now)::bigint AS expired"
                    " FROM autonomy_approvals a JOIN signals s ON s.signal_id = a.signal_id"
                    " WHERE s.strategy_id = :s AND a.created_at >= :d0 AND a.created_at < :d1"
                ),
                {"s": sid, "now": now, "d0": d0, "d1": day_end_capped},
            )
            .mappings()
            .one()
        )

        ap_tot_row = (
            conn.execute(
                text(
                    "SELECT count(*)::bigint AS issued,"
                    " count(*) FILTER (WHERE a.used_at IS NOT NULL)::bigint AS used,"
                    " count(*) FILTER (WHERE a.used_at IS NULL AND a.expires_at <= :now)::bigint AS expired"
                    " FROM autonomy_approvals a JOIN signals s ON s.signal_id = a.signal_id"
                    " WHERE s.strategy_id = :s AND a.created_at < :now"
                ),
                {"s": sid, "now": now},
            )
            .mappings()
            .one()
        )

        stops_day = int(
            conn.execute(
                text(
                    "SELECT count(*)::bigint FROM audit_log"
                    " WHERE event_type = 'auto_protective_stop_executed'"
                    " AND payload->>'strategy_id' = :s AND occurred_at >= :d0 AND occurred_at < :d1"
                ),
                {"s": sid, "d0": d0, "d1": day_end_capped},
            ).scalar_one()
        )
        stops_tot = int(
            conn.execute(
                text(
                    "SELECT count(*)::bigint FROM audit_log"
                    " WHERE event_type = 'auto_protective_stop_executed'"
                    " AND payload->>'strategy_id' = :s AND occurred_at < :now"
                ),
                {"s": sid, "now": now},
            ).scalar_one()
        )

        open_orders_cnt = int(
            conn.execute(
                text(
                    "SELECT count(*)::bigint FROM orders WHERE account_id = :a"
                    " AND status IN ('ACKED','PARTIALLY_FILLED','REPLACING')"
                ),
                {"a": aid},
            ).scalar_one()
        )

        strategies_out.append(
            {
                "strategy_id": sid,
                "label_ru": label,
                "account_id": aid,
                "equity_rub": _money(eq_end),
                "cash_rub": _money(cash_end),
                "positions_value_signed_rub": _money(mv_end),
                "day_pnl_rub": _money(day_pnl),
                "day_pnl_signed_ru": _signed_money(day_pnl),
                "total_pnl_rub": _money(total_pnl),
                "total_pnl_signed_ru": _signed_money(total_pnl),
                "external_deposits_total_rub": _money(ext_flow_all),
                "day_commissions_rub": _money(day_comm),
                "day_turnover_rub": _money(day_turnover),
                "day_fills_count": day_fills_count,
                "open_positions_count": len(pos_detail),
                "open_long_count": long_open,
                "open_short_count": short_open,
                "open_orders_count": open_orders_cnt,
                "open_positions": pos_detail,
                "closed_day": summarize_cycles(cycles_day_dec),
                "closed_total": summarize_cycles(cycles_all_dec),
                "realized_legs_net_total_rub": fifo_all["realized_legs_net_rub"],
                "commissions_all_fills_total_rub": fifo_all["commissions_all_fills_rub"],
                "turnover_all_fills_total_rub": fifo_all["turnover_all_fills_rub"],
                "signals_day": {
                    "LONG": sig_dir.get("LONG", 0),
                    "SHORT": sig_dir.get("SHORT", 0),
                    "EXIT": sig_dir.get("FLAT", 0),
                    "risk_approved": risk_map.get(True, 0),
                    "risk_rejected": risk_map.get(False, 0),
                },
                "signals_total": {
                    "LONG": sig_tot.get("LONG", 0),
                    "SHORT": sig_tot.get("SHORT", 0),
                    "EXIT": sig_tot.get("FLAT", 0),
                },
                "top_risk_reject_codes_day": top_rules,
                "l2_cards_day": {
                    "issued": int(ap_row["issued"]),
                    "used": int(ap_row["used"]),
                    "expired": int(ap_row["expired"]),
                },
                "l2_cards_total": {
                    "issued": int(ap_tot_row["issued"]),
                    "used": int(ap_tot_row["used"]),
                    "expired": int(ap_tot_row["expired"]),
                },
                "auto_stops_day": stops_day,
                "auto_stops_total": stops_tot,
            }
        )

    total_eq = sum((_d(s["equity_rub"]) for s in strategies_out), ZERO)
    total_day_pnl = sum((_d(s["day_pnl_rub"]) for s in strategies_out), ZERO)
    total_pnl = sum((_d(s["total_pnl_rub"]) for s in strategies_out), ZERO)

    return {
        "report_date": report_date.isoformat(),
        "timezone": timezone_name,
        "as_of_utc": now.isoformat(),
        "window_utc": [d0.isoformat(), d1.isoformat()],
        "mode": "TINVEST_SANDBOX_ONLY",
        "universe": dict(universe_summary or {}),
        "combined": {
            "equity_rub": _money(total_eq),
            "day_pnl_rub": _money(total_day_pnl),
            "day_pnl_signed_ru": _signed_money(total_day_pnl),
            "total_pnl_rub": _money(total_pnl),
            "total_pnl_signed_ru": _signed_money(total_pnl),
        },
        "strategies": strategies_out,
        "methodology_ru": (
            "Каждая стратегия торгует на отдельном sandbox-счёте Т-Инвест. Эквити = сумма cash_ledger + "
            "знаковая рыночная стоимость позиций (шорт со знаком минус) по цене последнего бара БД <= момента среза. "
            "Дневной PnL очищен от внешних вводов/выводов CASH_DEPOSIT/CASH_WITHDRAWAL. Закрытые циклы FIFO "
            "учитывают комиссии входа и выхода пропорционально закрытым лотам; незакрытые циклы в статистику "
            "win-rate не попадают. Сигналы/карточки считаются по strategy_id (автостопы выделены отдельно по аудиту). "
            "Реальные деньги и боевой брокер не используются."
        ),
    }


def build_trio_telegram_digest_ru(report: Mapping[str, Any]) -> str:
    lines = [
        f"ТРИ СТРАТЕГИИ ТОП-100 — отчёт песочницы за {report.get('report_date', '')} (МСК)",
        "Торговля только в песочнице Т-Инвест. Открытие/закрытие по сигналу — кнопка L2 (180 с); стопы — автоматически.",
    ]
    uni = report.get("universe") if isinstance(report.get("universe"), Mapping) else {}
    if uni:
        inc = uni.get("tickers_included_count")
        req = uni.get("tickers_requested")
        sh = uni.get("short_allowed_count")
        excl = uni.get("excluded_tickers")
        excl_txt = ", ".join(str(x) for x in excl) if isinstance(excl, list) and excl else "нет"
        if inc is not None:
            lines.append(
                f"Вселенная: {inc} из {req} бумаг доступны у брокера (шорт разрешён у {sh}); исключены: {excl_txt}."
            )
    comb = report.get("combined")
    if isinstance(comb, Mapping):
        lines.append(
            f"Суммарно по 3 счетам: эквити {comb.get('equity_rub')} ₽ · PnL дня {comb.get('day_pnl_signed_ru')} ₽ · всего {comb.get('total_pnl_signed_ru')} ₽."
        )

    raw_strategies = report.get("strategies")
    strategies: list[Any] = raw_strategies if isinstance(raw_strategies, list) else []
    for s in strategies:
        if not isinstance(s, Mapping):
            continue
        cd_raw = s.get("closed_day")
        cd: Mapping[str, Any] = cd_raw if isinstance(cd_raw, Mapping) else {}
        ct_raw = s.get("closed_total")
        ct: Mapping[str, Any] = ct_raw if isinstance(ct_raw, Mapping) else {}
        sd_raw = s.get("signals_day")
        sd: Mapping[str, Any] = sd_raw if isinstance(sd_raw, Mapping) else {}
        ld_raw = s.get("l2_cards_day")
        ld: Mapping[str, Any] = ld_raw if isinstance(ld_raw, Mapping) else {}
        wr = ct.get("win_rate_pct")
        wr_txt = f"{wr}%" if wr is not None else "н/д (0 закрытых циклов)"
        rules_raw = s.get("top_risk_reject_codes_day")
        rules: list[Any] = rules_raw if isinstance(rules_raw, list) else []
        rules_txt = (
            ", ".join(
                f"{r.get('code')}×{r.get('count')}" for r in rules[:3] if isinstance(r, Mapping)
            )
            or "нет"
        )
        lines.extend(
            [
                "",
                f"• {s.get('label_ru', s.get('strategy_id'))}",
                f"Эквити {s.get('equity_rub')} ₽ (день {s.get('day_pnl_signed_ru')} ₽, всего {s.get('total_pnl_signed_ru')} ₽) · комиссии дня {s.get('day_commissions_rub')} ₽",
                f"Циклы закрыто: день {cd.get('closed_cycles', 0)} / всего {ct.get('closed_cycles', 0)} (win-rate {wr_txt}); PnL циклов лонг {ct.get('long_closed_net_pnl_rub', '0.00')} / шорт {ct.get('short_closed_net_pnl_rub', '0.00')} ₽",
                f"Позиции: открыто {s.get('open_positions_count', 0)} (лонг {s.get('open_long_count', 0)} / шорт {s.get('open_short_count', 0)}) · рабочих ордеров {s.get('open_orders_count', 0)}",
                f"Сигналы дня L/S/выход: {sd.get('LONG', 0)}/{sd.get('SHORT', 0)}/{sd.get('EXIT', 0)} · риск одобрил {sd.get('risk_approved', 0)}, отклонил {sd.get('risk_rejected', 0)}",
                f"L2-карточки дня: выдано {ld.get('issued', 0)} / нажато {ld.get('used', 0)} / истекло {ld.get('expired', 0)} · автостопов: {s.get('auto_stops_day', 0)}",
                f"Топ причин отказа риска: {rules_txt}",
            ]
        )

    pos_lines: list[str] = []
    for s in strategies:
        if not isinstance(s, Mapping):
            continue
        op = s.get("open_positions")
        if not isinstance(op, list):
            continue
        for p in op[:6]:
            if isinstance(p, Mapping):
                plan_txt = (
                    f" · план закр. {_price4(p.get('planned_exit_price'))} ({p.get('planned_exit_basis_ru')})"
                    if p.get("planned_exit_price")
                    else ""
                )
                pos_lines.append(
                    f"  · {p.get('ticker')} {p.get('side_ru')} {p.get('qty_lots')} л. · марк {_price4(p.get('mark_price'))} ₽ · стоп {_price4(p.get('stop_price'))}{plan_txt} ({str(s.get('strategy_id'))[:18]}…)"
                )
    lines.append("")
    if pos_lines:
        lines.append("Открытые позиции (по стратегиям, первые 6 на стратегию):")
        lines.extend(pos_lines[:18])
        if len(pos_lines) > 18:
            lines.append(
                f"  … и ещё {len(pos_lines) - 18} (полный список в MD/JSON отчёте и на дашборде)."
            )
    else:
        lines.append("Открытых позиций на счетах трёх стратегий нет.")

    text_out = "\n".join(lines)
    return text_out[:3900]


def render_trio_markdown_ru(report: Mapping[str, Any]) -> str:
    lines = [
        f"# Отчёт трёх стратегий топ-100 MOEX (песочница, 5m) — {report.get('report_date')}",
        "",
        f"- Сформировано (UTC): `{report.get('as_of_utc')}`",
        f"- Режим: `{report.get('mode')}` (боевой брокер и реальные деньги не используются).",
    ]
    uni = report.get("universe")
    if isinstance(uni, Mapping) and uni:
        lines.append(f"- Вселенная: `{uni}`")
    lines.extend(["", str(report.get("methodology_ru", "")), ""])
    raw_strategies_md = report.get("strategies")
    strategies_md: list[Any] = raw_strategies_md if isinstance(raw_strategies_md, list) else []
    for s in strategies_md:
        if not isinstance(s, Mapping):
            continue
        cd_raw = s.get("closed_day")
        cd: Mapping[str, Any] = cd_raw if isinstance(cd_raw, Mapping) else {}
        ct_raw = s.get("closed_total")
        ct: Mapping[str, Any] = ct_raw if isinstance(ct_raw, Mapping) else {}
        lines.extend(
            [
                f"## {s.get('label_ru')} (`{s.get('strategy_id')}`)",
                "",
                f"- Sandbox-счёт: `{s.get('account_id')}`",
                f"- Эквити на срез: **{s.get('equity_rub')} ₽** (кэш {s.get('cash_rub')} ₽, позиции со знаком {s.get('positions_value_signed_rub')} ₽)",
                f"- PnL дня: **{s.get('day_pnl_signed_ru')} ₽** · PnL с начала учёта (без вводов кэша): **{s.get('total_pnl_signed_ru')} ₽**",
                f"- Закрыто циклов за день: {cd.get('closed_cycles')} (net PnL {cd.get('closed_cycles_net_pnl_rub')} ₽, win-rate {cd.get('win_rate_pct')})",
                f"- Закрыто циклов суммарно: {ct.get('closed_cycles')} — лонг {ct.get('closed_cycles_long')} (PnL {ct.get('long_closed_net_pnl_rub')} ₽), шорт {ct.get('closed_cycles_short')} (PnL {ct.get('short_closed_net_pnl_rub')} ₽); win-rate {ct.get('win_rate_pct')}, средний цикл {ct.get('avg_closed_cycle_net_rub')} ₽, лучший {ct.get('best_closed_cycle_rub')}, худший {ct.get('worst_closed_cycle_rub')}",
                f"- Сигналы дня: `{s.get('signals_day')}`; L2 карточки дня: `{s.get('l2_cards_day')}`; всего: `{s.get('l2_cards_total')}`",
                f"- Автостопов: день {s.get('auto_stops_day')}, всего {s.get('auto_stops_total')}. Топ кодов отказа риска: `{s.get('top_risk_reject_codes_day')}`",
                "",
                "| Тикер | Сторона | Лоты | Лот шт. | Цена марка | Стоимость (знак) ₽ | Стоп (авто) | План закрытия (уровень выхода стратегии) |",
                "|---|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
        op_raw = s.get("open_positions")
        op: list[Any] = op_raw if isinstance(op_raw, list) else []
        if not op:
            lines.append("| — | открытых позиций нет | 0 | — | — | 0 | — | — |")
        for p in op:
            if isinstance(p, Mapping):
                pe_px = (
                    _price4(p.get("planned_exit_price"))
                    + (
                        f" ({p.get('planned_exit_basis_ru')})"
                        if p.get("planned_exit_basis_ru")
                        else ""
                    )
                    + (" — сигнал выхода активен" if p.get("close_signal_active") else "")
                    if p.get("planned_exit_price")
                    else "н/д"
                )
                lines.append(
                    f"| {p.get('ticker')} ({p.get('class_code')}) | {p.get('side_ru')} | {p.get('qty_lots')} | {p.get('lot_size')} | {_price_short(p.get('mark_price'))} | {p.get('market_value_signed_rub')} | {_price4(p.get('stop_price'))} | {pe_px} |"
                )
        lines.append("")
    lines.append(
        "План закрытия — текущий ценовой триггер/цель выхода стратегии по закрытым 5m барам (пересчитывается каждый бар): S1 — SMA20 (лонг закрывается при закрытии 5m ниже SMA20, шорт — выше), S2 — канал 10 предыдущих баров (лонг — ниже min low, шорт — выше max high), S3 — цель возврата к средней SMA20 (лонг — >= SMA20, шорт — <=). Выход по этому сигналу — после клика L2 в Telegram (TTL 180 с). «Стоп» закрывает автоматически сразу. Дополнительно действуют тайм-стопы удержания (S1 24, S2 36, S3 16 баров) и выход S3 при ADX>30; фиксированного тейк-профита у текущих правил S1–S3 нет."
    )
    return "\n".join(lines) + "\n"


def load_universe_summary_from_audit(conn: Connection) -> dict[str, Any]:
    urow = conn.execute(
        text(
            "SELECT payload FROM audit_log WHERE event_type = 'trio_universe_prepared'"
            " ORDER BY audit_seq DESC LIMIT 1"
        )
    ).scalar_one_or_none()
    u: dict[str, Any] = urow if isinstance(urow, dict) else {}
    inc = u.get("tickers_included")
    sh = u.get("short_allowed_tickers")
    excl = u.get("excluded")
    return {
        "tickers_included_count": len(inc) if isinstance(inc, list) else 0,
        "tickers_requested": u.get("tickers_requested"),
        "short_allowed_count": len(sh) if isinstance(sh, list) else 0,
        "excluded_tickers": (
            [e.get("ticker") for e in excl if isinstance(e, dict)] if isinstance(excl, list) else []
        ),
        "snapshot_at": u.get("snapshot_at"),
    }


def find_trio_accounts_config() -> Path | None:
    for cand in (
        Path("config/sandbox_three_accounts.json"),
        Path("/app/config/sandbox_three_accounts.json"),
        Path("/opt/investing/config/sandbox_three_accounts.json"),
    ):
        if cand.is_file():
            return cand
    return None


def load_trio_bindings_from_config(path: Path) -> list[dict[str, Any]]:
    import json

    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw.get("bindings") if isinstance(raw, dict) else None
    if not isinstance(items, list) or len(items) != 3:
        raise ValueError("sandbox_three_accounts.json must contain 3 bindings")
    out: list[dict[str, Any]] = []
    for b in items:
        if not isinstance(b, dict) or not b.get("strategy_id") or not b.get("account_id"):
            raise ValueError("binding must include strategy_id and account_id")
        out.append(
            {
                "strategy_id": str(b["strategy_id"]),
                "account_id": str(b["account_id"]),
                "label_ru": str(b.get("label_ru") or b["strategy_id"]),
                "sandbox_account_name": str(b.get("sandbox_account_name") or ""),
            }
        )
    return out
