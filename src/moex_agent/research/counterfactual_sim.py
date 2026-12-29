"""Counterfactual (model-only) simulation of one non-executed signal on future closed 5m bars.

Strict no-lookahead rules:
- Virtual entry happens at the OPEN of the first 5m bar whose start_ts >= after_ts
  (never inside a bar that straddles signal expiry / decision time).
- Entry slippage (median observed adverse bps) and round-trip commission are charged explicitly.
- Intrabar protective stop is checked before any close-based exit (stop-first; gap through stop
  fills at worse bar open). Stop of LONG never above entry, SHORT never below entry.
- Signal FLAT / time-stop / horizon exits execute at the NEXT bar's open (never same-bar open/close).
- If data ends before closure, result is marked closed=False (MTM) and excluded from closed-only PF.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

ZERO = Decimal("0")
ONE = Decimal("1")
TEN_K = Decimal("10000")

EXIT_REASON_LABELS_RU: dict[str, str] = {
    "STOP": "Защитный стоп (внутри бара; гэп через стоп — по открытию)",
    "TIME_STOP": "Тайм-стоп стратегии (max_hold_bars) — выход на открытии следующего бара",
    "HORIZON": "Горизонт сигнала истёк — выход на открытии следующего бара",
    "SIGNAL_FLAT": "Выход по сигналу стратегии FLAT — на открытии следующего бара",
    "DATA_CUTOFF_MTM": "Конец доступных баров: переоценка по закрытию последнего бара (MTM, не закрытая сделка)",
}


def _d(v: Any) -> Decimal:
    return v if isinstance(v, Decimal) else Decimal(str(v))


def simulate_counterfactual_trade(
    *,
    direction: str,
    initial_stop_price: Decimal | None,
    after_ts: datetime,
    future_bars: Sequence[Mapping[str, Any]],
    horizon_seconds: int,
    max_hold_bars: int,
    entry_slippage_bps: Decimal = ZERO,
    exit_slippage_bps: Decimal | None = None,
    commission_bps_per_side: Decimal = Decimal("4"),
    virtual_initial_risk_rub: Decimal = Decimal("3000"),
    evaluate_exit: Callable[[datetime, int], bool] | None = None,
) -> dict[str, Any]:
    if direction not in ("LONG", "SHORT"):
        return {"simulated": False, "skip_reason": "DIRECTION_NOT_ENTRY"}
    if after_ts.tzinfo is None or after_ts.utcoffset() is None:
        raise ValueError("after_ts must be timezone-aware")

    clean_bars: list[Mapping[str, Any]] = []
    for b in future_bars:
        st = b.get("start_ts")
        en = b.get("end_ts")
        if not isinstance(st, datetime) or not isinstance(en, datetime):
            continue
        if st.tzinfo is None or en.tzinfo is None or st < after_ts:
            continue
        if _d(b.get("open")) <= 0:
            continue
        clean_bars.append(b)
    clean_bars.sort(key=lambda x: x["start_ts"])
    if not clean_bars:
        return {"simulated": False, "skip_reason": "NO_COMPLETE_BAR_STARTING_AFTER_TS"}

    is_long = direction == "LONG"
    dir_sign = Decimal("1") if is_long else Decimal("-1")
    exit_slip = exit_slippage_bps if exit_slippage_bps is not None else entry_slippage_bps
    comm_rate = commission_bps_per_side / TEN_K

    first = clean_bars[0]
    first_start = first["start_ts"]
    raw_entry_open = _d(first["open"])
    entry_exec = raw_entry_open * (ONE + (entry_slippage_bps / TEN_K) * dir_sign)

    if initial_stop_price is None or initial_stop_price <= 0:
        return {"simulated": False, "skip_reason": "INITIAL_STOP_MISSING"}
    on_right_side = (
        (initial_stop_price < entry_exec) if is_long else (initial_stop_price > entry_exec)
    )
    if not on_right_side:
        return {"simulated": False, "skip_reason": "STOP_ON_WRONG_SIDE_OF_MODEL_ENTRY"}

    stop = initial_stop_price
    stop_dist = abs(entry_exec - stop)
    entry_ts_iso = first_start.isoformat()
    mfe_price = ZERO
    mae_price = ZERO
    bars_held = 0

    def _finish(
        *,
        model_exit_price: Decimal,
        exit_ts: datetime,
        reason_code: str,
        closed: bool,
        held_bars: int,
    ) -> dict[str, Any]:
        exit_exec = model_exit_price * (ONE - (exit_slip / TEN_K) * dir_sign)
        gross_per_share = (exit_exec - entry_exec) * dir_sign
        costs_per_share = (entry_exec + exit_exec) * comm_rate
        net_per_share = gross_per_share - costs_per_share
        r_mult = net_per_share / stop_dist
        net_rub = r_mult * virtual_initial_risk_rub
        return {
            "simulated": True,
            "closed": closed,
            "skip_reason": None,
            "direction": direction,
            "exit_reason": reason_code,
            "exit_reason_ru": EXIT_REASON_LABELS_RU.get(reason_code, reason_code),
            "entry_at": entry_ts_iso,
            "exit_at": exit_ts.isoformat(),
            "entry_bar_open_raw": format(raw_entry_open, "f"),
            "virtual_entry_price": format(entry_exec.quantize(Decimal("0.000001")), "f"),
            "virtual_exit_price": format(exit_exec.quantize(Decimal("0.000001")), "f"),
            "initial_stop_price": format(stop, "f"),
            "r_multiple": float(round(r_mult, 6)),
            "net_pnl_rub_virtual": float(round(net_rub, 2)),
            "mfe_r": float(round(mfe_price / stop_dist, 4)),
            "mae_r": float(round(mae_price / stop_dist, 4)),
            "bars_held": held_bars,
            "entry_slippage_bps": float(entry_slippage_bps),
            "exit_slippage_bps": float(exit_slip),
            "commission_bps_per_side": float(commission_bps_per_side),
            "virtual_initial_risk_rub": float(virtual_initial_risk_rub),
        }

    pending_reason: str | None = None
    for idx, bar in enumerate(clean_bars):
        st = bar["start_ts"]
        en = bar["end_ts"]
        if not isinstance(st, datetime) or not isinstance(en, datetime):
            continue
        o = _d(bar["open"])
        h = _d(bar["high"])
        low_p = _d(bar["low"])
        c = _d(bar["close"])

        if idx > 0 and pending_reason is not None:
            return _finish(
                model_exit_price=o,
                exit_ts=st,
                reason_code=pending_reason,
                closed=True,
                held_bars=idx,
            )

        fav = (h - entry_exec) if is_long else (entry_exec - low_p)
        adv = (low_p - entry_exec) if is_long else (entry_exec - h)
        mfe_price = max(mfe_price, fav)
        mae_price = max(mae_price, -adv)
        bars_held = idx + 1

        stop_hit = (low_p <= stop) if is_long else (h >= stop)
        if stop_hit:
            model_fill = min(o, stop) if is_long else max(o, stop)
            return _finish(
                model_exit_price=model_fill,
                exit_ts=en,
                reason_code="STOP",
                closed=True,
                held_bars=bars_held,
            )

        elapsed_s = (en - first_start).total_seconds()
        if bars_held >= max(1, max_hold_bars):
            pending_reason = "TIME_STOP"
        elif elapsed_s >= max(1, horizon_seconds):
            pending_reason = "HORIZON"
        elif evaluate_exit is not None and evaluate_exit(en, bars_held):
            pending_reason = "SIGNAL_FLAT"

        if idx == len(clean_bars) - 1 and pending_reason is None:
            return _finish(
                model_exit_price=c,
                exit_ts=en,
                reason_code="DATA_CUTOFF_MTM",
                closed=False,
                held_bars=bars_held,
            )

    return {"simulated": False, "skip_reason": "NO_BARS_PROCESSED"}
