"""Deterministic closed-bar backtest simulator for bar-close LONG/SHORT strategies.

Supports fresh IS/OOS window runs and incremental continuation via exported `state`:
- Fresh run: pass `eval_from_ts`/`eval_to_ts` (bars before `eval_from_ts` warm indicators only),
  `close_open_at_end=True` closes leftovers at window end so IS/OOS never share positions.
- Incremental run: pass `initial_state=prev_result.state` and
  `actions_from_start_ts = prev_last_start_ts + timeframe_delta`, `close_open_at_end=False`.
  Bars with `start_ts < actions_from_start_ts` are used ONLY inside indicator history slices.

Execution rules (no lookahead):
- Signals produced on bar close `end_ts` are queued and executed at the NEXT bar's `open`.
- Bar eligibility uses `end_ts <= now_close_ts` (exchange bar period end), NOT `available_ts`:
  in `bars` `available_ts` is our poller ingestion/backfill wall time (can be seconds or hours
  after `end_ts`), so gating on it would tie model trades to collector restart timing. Feed/
  approval latency vs next-open price is bounded by `entry_cap_bps` and `slippage_bps_per_side`.
- Entry price caps (`max_entry_price` LONG / `min_entry_price` SHORT) are honored on slipped price.
- Protective stop uses the initial signal stop (never trailed); stop checked intrabar after open
  executions (same-bar entry+stop -> stop counted conservatively). Gap through stop fills at open.
- One position per instrument (no averaging / martingale). Position sizing by risk budget, max
  notional share of equity, and cash (for LONG).
"""

from __future__ import annotations

import hashlib
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from moex_agent.core.messages import BarEvent
from moex_agent.core.signal import Direction, Signal
from moex_agent.strategies.baseline import PositionContext
from moex_agent.strategies.features import TotalReturnAdjustment
from moex_agent.strategies.protocol import BarStrategy

ZERO = Decimal("0")
ONE = Decimal("1")
TEN_K = Decimal("10000")
MSK = ZoneInfo("Europe/Moscow")


@dataclass
class _OpenPos:
    direction: str
    qty_lots: int
    shares: int
    entry_price: Decimal
    initial_stop: Decimal
    opened_at: datetime
    entry_fee_rub: Decimal
    bars_held: int = 0
    mfe_price: Decimal = ZERO
    mae_price: Decimal = ZERO

    def to_state(self) -> dict[str, Any]:
        return {
            "direction": self.direction,
            "qty_lots": self.qty_lots,
            "shares": self.shares,
            "entry_price": format(self.entry_price, "f"),
            "initial_stop": format(self.initial_stop, "f"),
            "opened_at": self.opened_at.isoformat(),
            "entry_fee_rub": format(self.entry_fee_rub, "f"),
            "bars_held": self.bars_held,
            "mfe_price": format(self.mfe_price, "f"),
            "mae_price": format(self.mae_price, "f"),
        }

    @classmethod
    def from_state(cls, d: Mapping[str, Any]) -> _OpenPos:
        return cls(
            direction=str(d["direction"]),
            qty_lots=int(d["qty_lots"]),
            shares=int(d["shares"]),
            entry_price=Decimal(str(d["entry_price"])),
            initial_stop=Decimal(str(d["initial_stop"])),
            opened_at=datetime.fromisoformat(str(d["opened_at"]).replace("Z", "+00:00")).astimezone(
                ZoneInfo("UTC")
            ),
            entry_fee_rub=Decimal(str(d["entry_fee_rub"])),
            bars_held=int(d.get("bars_held") or 0),
            mfe_price=Decimal(str(d.get("mfe_price") or "0")),
            mae_price=Decimal(str(d.get("mae_price") or "0")),
        )


@dataclass
class BarSimResult:
    closed_cycles: list[dict[str, Any]] = field(default_factory=list)
    daily_nav: list[tuple[date, Decimal]] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)


def _entry_fill(raw_open: Decimal, slip_bps: Decimal, is_long: bool) -> Decimal:
    return raw_open * (ONE + slip_bps / TEN_K) if is_long else raw_open * (ONE - slip_bps / TEN_K)


def _exit_fill(raw_price: Decimal, slip_bps: Decimal, is_long: bool) -> Decimal:
    return raw_price * (ONE - slip_bps / TEN_K) if is_long else raw_price * (ONE + slip_bps / TEN_K)


def run_bar_simulation(
    *,
    strategy: BarStrategy,
    bars_by_uid: Mapping[str, Sequence[BarEvent]],
    meta_by_uid: Mapping[str, tuple[str, str, int]],
    code_version: str,
    risk_per_trade_rub: Decimal = Decimal("3000"),
    initial_cash_rub: Decimal = Decimal("1000000"),
    max_position_notional_share: Decimal = Decimal("0.10"),
    max_concurrent_positions: int = 5,
    commission_bps_per_side: Decimal = Decimal("4"),
    slippage_bps_per_side: Decimal = Decimal("2"),
    eval_from_ts: datetime | None = None,
    eval_to_ts: datetime | None = None,
    actions_from_start_ts: datetime | None = None,
    close_open_at_end: bool = True,
    initial_state: Mapping[str, Any] | None = None,
    warmup_bars_count: int = 300,
    timeframe_delta: timedelta = timedelta(minutes=5),
    adjustments_by_uid: Mapping[str, Sequence[TotalReturnAdjustment]] | None = None,
) -> BarSimResult:
    if len(code_version.strip()) < 7:
        raise ValueError("code_version must contain >= 7 characters")
    if risk_per_trade_rub <= 0 or initial_cash_rub <= 0:
        raise ValueError("risk_per_trade_rub and initial_cash_rub must be > 0")

    clean_by_uid: dict[str, list[BarEvent]] = {}
    ends_by_uid: dict[str, list[datetime]] = {}
    grouped_by_start: dict[datetime, dict[str, BarEvent]] = {}
    all_starts: set[datetime] = set()

    for uid, raw_bars in bars_by_uid.items():
        if uid not in meta_by_uid:
            continue
        merged: dict[datetime, BarEvent] = {}
        for b in raw_bars:
            if b.is_stale or b.volume_lots <= 0:
                continue
            merged[b.start_ts] = b
        ordered = [merged[k] for k in sorted(merged)]
        clean_by_uid[uid] = ordered
        ends_by_uid[uid] = [b.end_ts for b in ordered]
        for b in ordered:
            grouped_by_start.setdefault(b.start_ts, {})[uid] = b
            all_starts.add(b.start_ts)

    timestamps = sorted(all_starts)
    st0 = dict(initial_state or {})
    positions: dict[str, _OpenPos] = {
        str(k): _OpenPos.from_state(v)
        for k, v in (st0.get("positions") or {}).items()
        if isinstance(v, Mapping)
    }
    pending: dict[str, Signal] = {
        str(k): Signal.model_validate(v)
        for k, v in (st0.get("pending") or {}).items()
        if isinstance(v, Mapping)
    }
    cash = Decimal(str(st0["cash"])) if st0.get("cash") is not None else initial_cash_rub
    comm_rate = commission_bps_per_side / TEN_K
    cycles: list[dict[str, Any]] = [dict(c) for c in (st0.get("cycles") or [])]
    daily_nav: dict[str, Decimal] = {}
    for item in st0.get("daily_nav") or []:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            daily_nav[str(item[0])] = Decimal(str(item[1]))
    stats: dict[str, int] = {
        "entries_executed": 0,
        "exits_signal": 0,
        "exits_stop": 0,
        "exits_window_end": 0,
        "canceled_entry_cap": 0,
        "skipped_size": 0,
        "skipped_expired_signal": 0,
        "skipped_position_already_open": 0,
    }
    for k in stats:
        stats[k] = int((st0.get("stats") or {}).get(k) or 0)

    last_prices: dict[str, Decimal] = {
        str(k): Decimal(str(v)) for k, v in (st0.get("last_prices") or {}).items()
    }
    last_start_ts: datetime | None = None
    last_eval_ts: datetime | None = None
    last_bars_at_last_eval: dict[str, BarEvent] = {}

    def current_equity() -> Decimal:
        eq = cash
        for uid, pos in positions.items():
            px = last_prices.get(uid, pos.entry_price)
            eq += Decimal(pos.shares) * px if pos.direction == "LONG" else -Decimal(pos.shares) * px
        return eq

    def close_position(uid: str, raw_price: Decimal, exit_ts: datetime, reason: str) -> None:
        nonlocal cash
        pos = positions.pop(uid)
        is_long = pos.direction == "LONG"
        fill_price = _exit_fill(raw_price, slippage_bps_per_side, is_long)
        exit_fee = Decimal(pos.shares) * fill_price * comm_rate
        gross = (
            (fill_price - pos.entry_price) * Decimal(pos.shares)
            if is_long
            else (pos.entry_price - fill_price) * Decimal(pos.shares)
        )
        net = gross - pos.entry_fee_rub - exit_fee
        proceeds = Decimal(pos.shares) * fill_price
        cash += (proceeds - exit_fee) if is_long else (-proceeds - exit_fee)
        stop_dist = abs(pos.entry_price - pos.initial_stop)
        risk_rub = stop_dist * Decimal(pos.shares) + pos.entry_fee_rub + exit_fee
        r_mult = net / risk_rub if risk_rub > 0 else None
        _ticker, _cc, lot_size = meta_by_uid[uid]
        cycles.append(
            {
                "cycle_id": "s0-"
                + hashlib.sha256(f"{uid}:{pos.opened_at.isoformat()}".encode()).hexdigest()[:20],
                "instrument_uid": uid,
                "ticker": _ticker,
                "direction": pos.direction,
                "status": "CLOSED",
                "opened_at": pos.opened_at.isoformat(),
                "closed_at": exit_ts.isoformat(),
                "entry_vwap": format(pos.entry_price, "f"),
                "exit_vwap": format(fill_price, "f"),
                "lot_size": lot_size,
                "opened_lots": pos.qty_lots,
                "peak_lots": pos.qty_lots,
                "peak_shares": pos.shares,
                "entry_principal_rub": format(pos.entry_price * Decimal(pos.shares), "f"),
                "exit_principal_rub": format(proceeds, "f"),
                "gross_pnl_rub": format(gross, "f"),
                "net_pnl_rub": format(net, "f"),
                "commission_rub": format(pos.entry_fee_rub + exit_fee, "f"),
                "realized_costs_rub": format(pos.entry_fee_rub + exit_fee, "f"),
                "turnover_rub": format(pos.entry_price * Decimal(pos.shares) + proceeds, "f"),
                "initial_stop_price": format(pos.initial_stop, "f"),
                "final_stop_price": format(pos.initial_stop, "f"),
                "stop_moves_count": 0,
                "has_initial_stop": stop_dist > 0,
                "initial_risk_rub": format(risk_rub, "f"),
                "r_multiple": float(r_mult) if r_mult is not None else None,
                "exit_reason": reason,
                "mae_r": float(pos.mae_price / stop_dist) if stop_dist > 0 else None,
                "mfe_r": float(pos.mfe_price / stop_dist) if stop_dist > 0 else None,
                "closed_date_msk": exit_ts.astimezone(MSK).date().isoformat(),
                "_day_key": exit_ts.astimezone(MSK).date().isoformat(),
            }
        )

    for start_ts in timestamps:
        if eval_to_ts is not None and start_ts >= eval_to_ts:
            break
        if actions_from_start_ts is not None and start_ts < actions_from_start_ts:
            continue

        now_close_ts = start_ts + timeframe_delta
        bars_here = grouped_by_start[start_ts]
        last_start_ts = start_ts

        # 1. Queued signals from earlier closes execute at this bar's open.
        for uid in sorted(pending):
            sig = pending[uid]
            if sig.valid_until <= start_ts:
                pending.pop(uid)
                stats["skipped_expired_signal"] += 1
                continue
            bar = bars_here.get(uid)
            if bar is None:
                continue
            pending.pop(uid)

            if sig.direction == Direction.FLAT:
                if uid in positions:
                    close_position(uid, bar.open, start_ts, "SIGNAL_FLAT")
                    stats["exits_signal"] += 1
            elif sig.direction in (Direction.LONG, Direction.SHORT):
                if uid in positions:
                    stats["skipped_position_already_open"] += 1
                    continue
                if len(positions) >= max_concurrent_positions:
                    stats["skipped_size"] += 1
                    continue
                is_long = sig.direction == Direction.LONG
                fill_price = _entry_fill(bar.open, slippage_bps_per_side, is_long)
                if is_long and sig.max_entry_price is not None and fill_price > sig.max_entry_price:
                    stats["canceled_entry_cap"] += 1
                    continue
                if (
                    (not is_long)
                    and sig.min_entry_price is not None
                    and fill_price < sig.min_entry_price
                ):
                    stats["canceled_entry_cap"] += 1
                    continue
                stop = sig.invalidation_price
                if stop is None or stop <= 0:
                    stats["skipped_size"] += 1
                    continue
                stop_dist = (fill_price - stop) if is_long else (stop - fill_price)
                if stop_dist <= 0:
                    stats["skipped_size"] += 1
                    continue
                lot_size = meta_by_uid[uid][2]
                eq_open = current_equity()
                risk_lots = int(risk_per_trade_rub / (stop_dist * Decimal(lot_size)))
                notional_cap_lots = int(
                    (eq_open * max_position_notional_share) / (fill_price * Decimal(lot_size))
                )
                cash_cap_lots = (
                    int(cash / (fill_price * Decimal(lot_size) * (ONE + comm_rate)))
                    if is_long
                    else notional_cap_lots
                )
                lots = (
                    min(risk_lots, notional_cap_lots, cash_cap_lots)
                    if is_long
                    else min(risk_lots, notional_cap_lots)
                )
                if lots < 1:
                    stats["skipped_size"] += 1
                    continue
                entry_fee = fill_price * Decimal(lots * lot_size) * comm_rate
                proceeds = fill_price * Decimal(lots * lot_size)
                cash += (-proceeds - entry_fee) if is_long else (proceeds - entry_fee)
                positions[uid] = _OpenPos(
                    direction="LONG" if is_long else "SHORT",
                    qty_lots=lots,
                    shares=lots * lot_size,
                    entry_price=fill_price,
                    initial_stop=stop,
                    opened_at=start_ts,
                    entry_fee_rub=entry_fee,
                )
                stats["entries_executed"] += 1

        # 2. Intrabar protective stops and MAE/MFE tracking.
        for uid, bar in sorted(bars_here.items()):
            last_prices[uid] = bar.close
            pos = positions.get(uid)
            if pos is None:
                continue
            is_long = pos.direction == "LONG"
            if is_long:
                pos.mfe_price = max(pos.mfe_price, bar.high - pos.entry_price)
                pos.mae_price = max(pos.mae_price, pos.entry_price - bar.low)
            else:
                pos.mfe_price = max(pos.mfe_price, pos.entry_price - bar.low)
                pos.mae_price = max(pos.mae_price, bar.high - pos.entry_price)
            stop_hit = (bar.low <= pos.initial_stop) if is_long else (bar.high >= pos.initial_stop)
            if stop_hit:
                raw_stop = (
                    min(bar.open, pos.initial_stop) if is_long else max(bar.open, pos.initial_stop)
                )
                close_position(uid, raw_stop, now_close_ts, "STOP")
                stats["exits_stop"] += 1
            else:
                pos.bars_held += 1

        in_eval_window = True
        if eval_from_ts is not None and now_close_ts < eval_from_ts:
            in_eval_window = False
        if eval_to_ts is not None and now_close_ts > eval_to_ts:
            in_eval_window = False
        if in_eval_window:
            last_eval_ts = now_close_ts
            last_bars_at_last_eval = dict(bars_here)

        # 3. Strategy evaluation on bar close.
        if in_eval_window:
            for uid, bar in sorted(bars_here.items()):
                if bar.end_ts != now_close_ts:
                    continue
                all_b = clean_by_uid.get(uid, [])
                end_idx = bisect_right(ends_by_uid.get(uid, []), now_close_ts)
                hist = [
                    b
                    for b in all_b[max(0, end_idx - warmup_bars_count) : end_idx]
                    if b.end_ts <= now_close_ts
                ]
                if not hist:
                    continue
                pos = positions.get(uid)
                pctx = PositionContext(
                    qty_lots=(pos.qty_lots if pos.direction == "LONG" else -pos.qty_lots)
                    if pos
                    else 0,
                    opened_at=pos.opened_at if pos else None,
                    stop_price=pos.initial_stop if pos else None,
                    bars_held=pos.bars_held if pos else 0,
                )
                ticker, cc, _ls = meta_by_uid[uid]
                ev_sig = strategy.evaluate(
                    instrument_uid=uid,
                    ticker=ticker,
                    class_code=cc,
                    bars=hist,
                    adjustments=(adjustments_by_uid or {}).get(uid, ()),
                    position=pctx,
                    now=now_close_ts,
                    risk_budget_rub=risk_per_trade_rub,
                    code_version=code_version,
                    evidence_refs=["trio-bar-sim"],
                )
                if ev_sig is not None:
                    pending[uid] = ev_sig

        daily_nav[now_close_ts.astimezone(MSK).date().isoformat()] = current_equity()

    if close_open_at_end and positions and last_eval_ts is not None:
        for uid in sorted(positions):
            pos = positions[uid]
            bar = last_bars_at_last_eval.get(uid)
            model_px = bar.close if bar is not None else last_prices.get(uid, pos.entry_price)
            close_position(uid, model_px, last_eval_ts, "WINDOW_END")
            stats["exits_window_end"] += 1
        daily_nav[last_eval_ts.astimezone(MSK).date().isoformat()] = current_equity()

    daily_items = sorted(daily_nav.items(), key=lambda kv: kv[0])
    exported_state = {
        "last_start_ts": last_start_ts.isoformat()
        if last_start_ts is not None
        else st0.get("last_start_ts"),
        "cash": format(cash, "f"),
        "positions": {k: p.to_state() for k, p in positions.items()},
        "pending": {k: s.model_dump(mode="json") for k, s in pending.items()},
        "last_prices": {k: format(v, "f") for k, v in last_prices.items()},
        "cycles": cycles,
        "daily_nav": [[d, format(v, "f")] for d, v in daily_items],
        "stats": stats,
        "params_echo": {
            "risk_per_trade_rub": format(risk_per_trade_rub, "f"),
            "initial_cash_rub": format(initial_cash_rub, "f"),
            "max_position_notional_share": format(max_position_notional_share, "f"),
            "max_concurrent_positions": max_concurrent_positions,
            "commission_bps_per_side": format(commission_bps_per_side, "f"),
            "slippage_bps_per_side": format(slippage_bps_per_side, "f"),
            "code_version": code_version,
        },
    }
    return BarSimResult(
        closed_cycles=cycles,
        daily_nav=[(date.fromisoformat(d), v) for d, v in daily_items],
        stats=stats,
        state=exported_state,
    )
