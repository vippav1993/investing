"""Pure cycle-level and strategy-level quant analytics (LONG/SHORT, R from initial stop only).

All monetary values inside calculations are Decimal. Public summarize_* outputs are JSON-safe
primitives via api_safe-compatible conversion (Decimal serialized as strings by api_dict).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from moex_agent.analytics.quant_stats import (
    ZERO,
    block_bootstrap,
    finite_float,
    maturity_badge,
    money_str,
    pearson,
    sharpe_psr_dsr,
    wilson_interval,
)

MSK = ZoneInfo("Europe/Moscow")
HUNDRED = Decimal("100")


@dataclass(frozen=True)
class SessionPhaseConfig:
    open_end: time = time(10, 30)
    morning_end: time = time(12, 0)
    midday_end: time = time(16, 30)
    us_open_end: time = time(18, 0)
    default_session_close: time = time(18, 40)
    close_window_minutes: int = 30


DEFAULT_PHASE_CONFIG = SessionPhaseConfig()

PHASE_LABELS_RU: dict[str, str] = {
    "OPEN": "Открытие (10:00–10:30)",
    "MORNING": "Утро (10:30–12:00)",
    "MIDDAY": "Обед (12:00–16:30)",
    "US_OPEN": "Открытие США (16:30–18:00)",
    "EVENING": "Вечер",
    "CLOSE": "Закрытие (последние 30 мин)",
    "OUTSIDE_MAIN": "Вне основной сессии",
}

REGIME_LABELS_RU: dict[str, str] = {
    "TREND_UP": "Тренд вверх",
    "TREND_DOWN": "Тренд вниз",
    "RANGE": "Флэт",
    "SHOCK": "Высоковолатильный шок",
    "UNKNOWN": "Нет снимка режима",
}

ENTRY_SOURCE_LABELS_RU: dict[str, str] = {
    "L2_HUMAN": "L2: нажата человеком",
    "AUTO": "Автоматический вход",
    "UNKNOWN": "Источник не определён",
}

EXIT_REASON_LABELS_RU: dict[str, str] = {
    "OPEN": "Позиция ещё открыта",
    "AUTO_STOP": "Автоматический защитный стоп",
    "SIGNAL_FLAT": "Выход по сигналу стратегии (FLAT)",
    "OPERATOR_CLOSE": "Закрытие по ручному/иному сигналу CLOSE",
    "INCIDENT_RESOLUTION": "Корректировка инцидента сверки",
    "OTHER": "Иное закрытие",
}

WEEKDAY_LABELS_RU: dict[int, str] = {
    0: "Пн",
    1: "Вт",
    2: "Ср",
    3: "Чт",
    4: "Пт",
    5: "Сб",
    6: "Вс",
}


def session_phase_for(
    ts: datetime,
    *,
    session_close_msk: time | None = None,
    cfg: SessionPhaseConfig = DEFAULT_PHASE_CONFIG,
) -> str:
    local_t = ts.astimezone(MSK).time()
    close_t = session_close_msk if session_close_msk is not None else cfg.default_session_close
    close_minutes = close_t.hour * 60 + close_t.minute
    close_window_start = close_minutes - cfg.close_window_minutes
    t_minutes = local_t.hour * 60 + local_t.minute
    if t_minutes < 10 * 60 or t_minutes >= close_minutes:
        return "OUTSIDE_MAIN"
    if t_minutes >= close_window_start:
        return "CLOSE"
    if t_minutes < cfg.open_end.hour * 60 + cfg.open_end.minute:
        return "OPEN"
    if t_minutes < cfg.morning_end.hour * 60 + cfg.morning_end.minute:
        return "MORNING"
    if t_minutes < cfg.midday_end.hour * 60 + cfg.midday_end.minute:
        return "MIDDAY"
    if t_minutes < cfg.us_open_end.hour * 60 + cfg.us_open_end.minute:
        return "US_OPEN"
    return "EVENING"


def _d(val: Any) -> Decimal:
    if val is None:
        return ZERO
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


def compute_mae_mfe(
    bars: Sequence[Mapping[str, Any]],
    *,
    entry_vwap: Decimal,
    direction: str,
    stop_distance: Decimal | None,
    peak_shares: int,
) -> dict[str, Any]:
    """MAE/MFE from closed 5m bar high/low extremes during holding (no lookahead).

    MAE_r and MFE_r are positive magnitudes in units of initial stop distance (stop = 1R).
    RUB amounts use peak absolute position size (shares) inside the cycle.
    """
    highs: list[Decimal] = []
    lows: list[Decimal] = []
    for b in bars:
        hi = b.get("high")
        lo = b.get("low")
        if hi is None or lo is None:
            continue
        hi_d = _d(hi)
        lo_d = _d(lo)
        if hi_d > 0 and lo_d > 0:
            highs.append(hi_d)
            lows.append(lo_d)
    if not highs or entry_vwap <= 0:
        return {
            "has_bars": False,
            "bars_count": 0,
            "mae_rub": None,
            "mfe_rub": None,
            "mae_pct": None,
            "mfe_pct": None,
            "mae_r": None,
            "mfe_r": None,
            "mae_price": None,
            "mfe_price": None,
            "give_back_rub": None,
        }
    is_long = direction == "LONG"
    fav_per_share = max(
        ((hi - entry_vwap) if is_long else (entry_vwap - lo))
        for hi, lo in zip(highs, lows, strict=True)
    )
    adv_signed = min(
        ((lo - entry_vwap) if is_long else (entry_vwap - hi))
        for hi, lo in zip(highs, lows, strict=True)
    )
    mfe_price = max(ZERO, fav_per_share)
    mae_price = max(ZERO, -adv_signed)
    sh = Decimal(max(0, peak_shares))
    mfe_rub = mfe_price * sh
    mae_rub = mae_price * sh
    return {
        "has_bars": True,
        "bars_count": len(highs),
        "mae_rub": money_str(mae_rub),
        "mfe_rub": money_str(mfe_rub),
        "mae_pct": finite_float(mae_price / entry_vwap * HUNDRED, 4),
        "mfe_pct": finite_float(mfe_price / entry_vwap * HUNDRED, 4),
        "mae_r": finite_float(mae_price / stop_distance, 4)
        if stop_distance is not None and stop_distance > 0
        else None,
        "mfe_r": finite_float(mfe_price / stop_distance, 4)
        if stop_distance is not None and stop_distance > 0
        else None,
        "mae_price": format(mae_price, "f"),
        "mfe_price": format(mfe_price, "f"),
        "give_back_rub": None,
        "_mfe_rub_dec": mfe_rub,
    }


def enrich_cycle(
    cycle: Mapping[str, Any],
    *,
    initial_stop_price: Decimal | None,
    exit_stop_price: Decimal | None = None,
    stop_moves_count: int = 0,
    entry_atr: Decimal | None,
    version_id: str | None,
    entry_source: str,
    exit_reason: str,
    regime_code: str,
    session_close_msk: time | None = None,
    bars_during: Sequence[Mapping[str, Any]] = (),
    l2_info: Mapping[str, Any] | None = None,
    why_entered: Mapping[str, Any] | None = None,
    phase_cfg: SessionPhaseConfig = DEFAULT_PHASE_CONFIG,
) -> dict[str, Any]:
    entry_vwap = _d(cycle.get("entry_vwap"))
    lot_size = int(cycle.get("lot_size") or 1)
    peak_lots = int(cycle.get("peak_lots") or abs(int(cycle.get("open_lots") or 0)))
    if peak_lots <= 0:
        peak_lots = max(1, int(cycle.get("opened_lots") or 1))
    peak_shares = int(cycle.get("peak_shares") or peak_lots * lot_size)
    if peak_shares <= 0:
        peak_shares = max(1, abs(int(cycle.get("opened_shares") or lot_size)))

    opened_at = cycle["opened_at"]
    if not isinstance(opened_at, datetime):
        raise ValueError("cycle.opened_at must be datetime")
    closed_at = cycle.get("closed_at")
    closed_ts = closed_at if isinstance(closed_at, datetime) else None
    is_closed = str(cycle.get("status")) == "CLOSED"
    net_pnl = _d(cycle.get("net_pnl_rub"))
    realized_costs = _d(
        cycle.get("realized_costs_rub")
        if cycle.get("realized_costs_rub") is not None
        else cycle.get("commission_rub")
    )
    commission_total = _d(cycle.get("commission_rub"))
    gross_realized = _d(cycle.get("gross_realized_pnl_rub"))
    unrealized = (
        _d(cycle.get("unrealized_pnl_rub")) if cycle.get("unrealized_pnl_rub") is not None else None
    )

    has_initial_stop = False
    stop_exclusion_reason: str | None = None
    stop_dist: Decimal | None = None
    initial_risk_rub: Decimal | None = None
    initial_risk_gross_rub: Decimal | None = None
    r_multiple: Decimal | None = None

    if initial_stop_price is None or initial_stop_price <= 0:
        stop_exclusion_reason = "INITIAL_STOP_NOT_FOUND"
    else:
        is_long = str(cycle.get("direction")) == "LONG"
        on_right_side = (
            initial_stop_price < entry_vwap if is_long else initial_stop_price > entry_vwap
        )
        if not on_right_side or entry_vwap <= 0:
            stop_exclusion_reason = "INITIAL_STOP_WRONG_SIDE_OF_VWAP"
        else:
            stop_dist = abs(entry_vwap - initial_stop_price)
            initial_risk_gross_rub = stop_dist * Decimal(peak_shares)
            est_costs = realized_costs if is_closed else (commission_total or ZERO)
            initial_risk_rub = initial_risk_gross_rub + est_costs
            if initial_risk_rub > 0:
                has_initial_stop = True
                if is_closed:
                    r_multiple = net_pnl / initial_risk_rub
            else:
                stop_exclusion_reason = "INITIAL_RISK_NON_POSITIVE"

    phase_code = session_phase_for(opened_at, session_close_msk=session_close_msk, cfg=phase_cfg)
    mae_mfe = compute_mae_mfe(
        bars_during,
        entry_vwap=entry_vwap,
        direction=str(cycle.get("direction")),
        stop_distance=stop_dist if has_initial_stop else None,
        peak_shares=peak_shares,
    )
    mfe_rub_dec = mae_mfe.pop("_mfe_rub_dec", None)
    if is_closed and isinstance(mfe_rub_dec, Decimal):
        mae_mfe["give_back_rub"] = money_str(mfe_rub_dec - net_pnl)

    end_for_dur = closed_ts if closed_ts is not None else cycle.get("as_of")
    dur_s = (
        max(0.0, (end_for_dur - opened_at).total_seconds())
        if isinstance(end_for_dur, datetime)
        else None
    )
    opened_msk = opened_at.astimezone(MSK)
    closed_msk = closed_ts.astimezone(MSK) if closed_ts is not None else None

    entry_price_for_card = _d(l2_info.get("card_price")) if l2_info else None
    return {
        "cycle_id": str(cycle.get("cycle_id")),
        "account_id": str(cycle.get("account_id")),
        "instrument_uid": str(cycle.get("instrument_uid")),
        "ticker": str(cycle.get("ticker")),
        "sector": cycle.get("sector"),
        "strategy_id": str(cycle.get("strategy_id") or ""),
        "version_id": version_id,
        "direction": str(cycle.get("direction")),
        "status": str(cycle.get("status")),
        "opened_at": opened_at.isoformat(),
        "closed_at": closed_ts.isoformat() if closed_ts is not None else None,
        "opened_date_msk": opened_msk.date().isoformat(),
        "closed_date_msk": closed_msk.date().isoformat() if closed_msk is not None else None,
        "duration_seconds": int(dur_s) if dur_s is not None else None,
        "lot_size": lot_size,
        "opened_lots": int(cycle.get("opened_lots") or 0),
        "open_lots": int(cycle.get("open_lots") or 0),
        "peak_lots": peak_lots,
        "peak_shares": peak_shares,
        "entry_vwap": format(entry_vwap, "f"),
        "exit_vwap": (
            format(_d(cycle.get("exit_vwap")), "f") if cycle.get("exit_vwap") is not None else None
        ),
        "mark_price": (
            format(_d(cycle.get("mark_price")), "f")
            if cycle.get("mark_price") is not None
            else None
        ),
        "initial_stop_price": format(initial_stop_price, "f")
        if initial_stop_price is not None
        else None,
        "exit_stop_price": format(exit_stop_price, "f") if exit_stop_price is not None else None,
        "final_stop_price": (
            format(exit_stop_price, "f")
            if exit_stop_price is not None
            else (format(initial_stop_price, "f") if initial_stop_price is not None else None)
        ),
        "stop_moves_count": int(stop_moves_count),
        "stop_tracking_note_ru": (
            "ProtectiveStopMonitor не переносит стоп: уровень стопа фиксирован по первому "
            "исполненному OPEN-сигналу (журнал переносов в БД не ведётся)."
        ),
        "has_initial_stop": has_initial_stop,
        "stop_exclusion_reason": stop_exclusion_reason,
        "initial_risk_rub": money_str(initial_risk_rub) if initial_risk_rub is not None else None,
        "initial_risk_gross_rub": (
            money_str(initial_risk_gross_rub) if initial_risk_gross_rub is not None else None
        ),
        "r_multiple": finite_float(r_multiple, 6) if r_multiple is not None else None,
        "entry_atr": format(entry_atr, "f") if entry_atr is not None else None,
        "gross_pnl_rub": money_str(gross_realized),
        "net_pnl_rub": money_str(net_pnl),
        "realized_costs_rub": money_str(realized_costs),
        "commission_rub": money_str(commission_total),
        "turnover_rub": money_str(
            _d(cycle.get("entry_principal_rub")) + _d(cycle.get("exit_principal_rub"))
        ),
        "unrealized_pnl_rub": money_str(unrealized) if unrealized is not None else None,
        "entry_source": entry_source,
        "entry_source_ru": ENTRY_SOURCE_LABELS_RU.get(entry_source, entry_source),
        "exit_reason": exit_reason,
        "exit_reason_ru": EXIT_REASON_LABELS_RU.get(exit_reason, exit_reason),
        "session_phase": phase_code,
        "session_phase_ru": PHASE_LABELS_RU.get(phase_code, phase_code),
        "entry_weekday": opened_msk.weekday(),
        "entry_weekday_ru": WEEKDAY_LABELS_RU[opened_msk.weekday()],
        "close_hour_msk": closed_msk.hour if closed_msk is not None else None,
        "entry_regime": regime_code,
        "entry_regime_ru": REGIME_LABELS_RU.get(regime_code, regime_code),
        "news_window": None,
        "news_window_note_ru": "Флаг новостного окна на входе в БД агента не пишется — не подменяется выдумкой.",
        "mae_mfe": mae_mfe,
        "l2": dict(l2_info) if l2_info is not None else None,
        "why_entered": dict(why_entered) if why_entered is not None else {},
        "fills": list(cycle.get("fill_details") or []),
        "_day_key": closed_msk.date().isoformat() if closed_msk is not None else None,
        "_entry_price_card_dec": entry_price_for_card,
        "_net_dec": net_pnl,
        "_r_dec": r_multiple,
        "_risk_dec": initial_risk_rub if has_initial_stop else None,
        "_comm_dec": realized_costs if is_closed else ZERO,
        "_turnover_dec": _d(cycle.get("entry_principal_rub")) + _d(cycle.get("exit_principal_rub")),
        "_gross_dec": gross_realized,
    }


def _pf_fields(gains: Decimal, losses_abs: Decimal) -> dict[str, Any]:
    if losses_abs > 0:
        return {
            "pf": finite_float(gains / losses_abs, 6),
            "pf_infinite": False,
            "pf_display_note": None,
        }
    if gains > 0:
        return {
            "pf": None,
            "pf_infinite": True,
            "pf_display_note": "∞ (убытков: 0)",
        }
    return {
        "pf": None,
        "pf_infinite": False,
        "pf_display_note": "— (прибыльных и убыточных циклов нет)",
    }


def compute_drawdown_stats(
    closed_cycles: Sequence[Mapping[str, Any]],
    *,
    initial_equity_rub: Decimal = Decimal("1000000"),
    avg_initial_risk_rub: Decimal | None = None,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    items = sorted(
        closed_cycles,
        key=lambda c: (
            str(c.get("closed_at") or c.get("opened_at") or ""),
            str(c.get("cycle_id") or ""),
        ),
    )
    eq = initial_equity_rub
    peak = initial_equity_rub
    first_ts: datetime | None = None
    peak_ts: datetime | None = None
    max_dd_rub = ZERO
    max_dd_pct = ZERO
    max_dd_dur = 0.0
    cur_dd_rub = ZERO
    cur_dd_pct = ZERO
    episodes: list[dict[str, Any]] = []
    points: list[dict[str, Any]] = []

    for c in items:
        pnl = _d(c.get("_net_dec") if c.get("_net_dec") is not None else c.get("net_pnl_rub"))
        eq += pnl
        ts_raw = c.get("closed_at")
        ts: datetime | None = None
        if isinstance(ts_raw, datetime):
            ts = ts_raw
        elif isinstance(ts_raw, str):
            ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00")).astimezone(UTC)
        if first_ts is None:
            first_ts = ts
            peak_ts = ts
        if eq >= peak:
            if peak_ts is not None and ts is not None and ts > peak_ts and cur_dd_rub > 0:
                dur = (ts - peak_ts).total_seconds()
                max_dd_dur = max(max_dd_dur, dur)
                episodes.append(
                    {
                        "start_ts": peak_ts.isoformat(),
                        "recovered_ts": ts.isoformat(),
                        "duration_seconds": int(dur),
                    }
                )
            peak = eq
            peak_ts = ts
            cur_dd_rub = ZERO
            cur_dd_pct = ZERO
        else:
            cur_dd_rub = peak - eq
            cur_dd_pct = (cur_dd_rub / peak * HUNDRED) if peak > 0 else ZERO
            if cur_dd_rub > max_dd_rub:
                max_dd_rub = cur_dd_rub
            if cur_dd_pct > max_dd_pct:
                max_dd_pct = cur_dd_pct
        points.append(
            {
                "ts": ts.isoformat() if ts is not None else None,
                "equity_rub": money_str(eq),
                "cum_net_pnl_rub": money_str(eq - initial_equity_rub),
                "drawdown_rub": money_str(max(ZERO, peak - eq)),
                "drawdown_pct": finite_float(max(ZERO, peak - eq) / peak * HUNDRED, 4)
                if peak > 0
                else None,
            }
        )

    ongoing_dur = 0.0
    if cur_dd_rub > 0 and peak_ts is not None and as_of is not None:
        ongoing_dur = max(0.0, (as_of - peak_ts).total_seconds())
    overall_max_dur = max(max_dd_dur, ongoing_dur)
    max_dd_r = (
        max_dd_rub / avg_initial_risk_rub
        if avg_initial_risk_rub is not None and avg_initial_risk_rub > 0
        else None
    )
    cur_dd_r = (
        cur_dd_rub / avg_initial_risk_rub
        if avg_initial_risk_rub is not None and avg_initial_risk_rub > 0
        else None
    )
    return {
        "max_drawdown_rub": money_str(max_dd_rub),
        "max_drawdown_pct": finite_float(max_dd_pct, 4),
        "max_drawdown_r": finite_float(max_dd_r, 4) if max_dd_r is not None else None,
        "current_drawdown_rub": money_str(cur_dd_rub),
        "current_drawdown_pct": finite_float(cur_dd_pct, 4),
        "current_drawdown_r": finite_float(cur_dd_r, 4) if cur_dd_r is not None else None,
        "max_drawdown_duration_seconds": int(overall_max_dur),
        "current_drawdown_duration_seconds": int(ongoing_dur),
        "initial_equity_basis_rub": money_str(initial_equity_rub),
        "equity_curve": points,
        "drawdown_episodes_count": len(episodes),
    }


def summarize_enriched_cycles(
    cycles: Sequence[Mapping[str, Any]],
    *,
    initial_equity_rub: Decimal = Decimal("1000000"),
    n_trials: int = 1,
    trial_sharpe_variance: Decimal | None = None,
    bootstrap_iterations: int = 2000,
    bootstrap_seed: int = 20261230,
    include_bootstrap: bool = True,
    include_curve: bool = False,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    closed = [c for c in cycles if str(c.get("status")) == "CLOSED"]
    n = len(closed)
    wins_list = [c for c in closed if _d(c.get("net_pnl_rub")) > 0]
    loss_list = [c for c in closed if _d(c.get("net_pnl_rub")) < 0]
    be_count = n - len(wins_list) - len(loss_list)
    wins = len(wins_list)
    losses = len(loss_list)

    net_total = sum((_d(c.get("net_pnl_rub")) for c in closed), ZERO)
    comm_total = sum(
        (
            _d(c.get("realized_costs_rub"))
            if c.get("realized_costs_rub") is not None
            else _d(c.get("commission_rub"))
            for c in closed
        ),
        ZERO,
    )
    gross_net_basis = net_total + comm_total
    turnover = sum((_d(c.get("turnover_rub")) for c in closed), ZERO)

    gains_net = sum((_d(c.get("net_pnl_rub")) for c in wins_list), ZERO)
    losses_abs_net = -sum((_d(c.get("net_pnl_rub")) for c in loss_list), ZERO)
    pf_net = _pf_fields(gains_net, losses_abs_net)

    gross_gains = sum(
        (
            max(
                ZERO,
                _d(c.get("net_pnl_rub"))
                + _d(c.get("realized_costs_rub") or c.get("commission_rub")),
            )
            for c in closed
        ),
        ZERO,
    )
    gross_losses_abs = -sum(
        (
            min(
                ZERO,
                _d(c.get("net_pnl_rub"))
                + _d(c.get("realized_costs_rub") or c.get("commission_rub")),
            )
            for c in closed
        ),
        ZERO,
    )
    pf_gross = _pf_fields(gross_gains, gross_losses_abs)

    r_cycles = [c for c in closed if c.get("has_initial_stop") and c.get("r_multiple") is not None]
    n_r = len(r_cycles)
    missing_stop_n = n - n_r
    missing_stop_pct = (
        finite_float(Decimal(missing_stop_n) / Decimal(n) * HUNDRED, 2) if n else None
    )

    r_values = [Decimal(str(c["r_multiple"])) for c in r_cycles]
    exp_r = sum(r_values, ZERO) / Decimal(n_r) if n_r else None
    exp_rub = net_total / Decimal(n) if n else None

    avg_win = gains_net / Decimal(wins) if wins else None
    avg_loss_abs = losses_abs_net / Decimal(losses) if losses else None
    payoff = (
        avg_win / avg_loss_abs
        if avg_win is not None and avg_loss_abs is not None and avg_loss_abs > 0
        else None
    )

    top5_sorted = sorted((_d(c.get("net_pnl_rub")) for c in wins_list), reverse=True)[:5]
    top5_sum = sum(top5_sorted, ZERO)
    top5_share = (top5_sum / gains_net) if gains_net > 0 else None
    pnl_without_top5 = net_total - top5_sum
    outlier_warn = bool(n > 0 and top5_sum > 0 and pnl_without_top5 < 0)

    cost_drag_pct = comm_total / gross_net_basis * HUNDRED if gross_net_basis > 0 else None
    cost_bps_turnover = comm_total / turnover * Decimal("10000") if turnover > 0 else None

    max_streak = 0
    streak = 0
    for c in sorted(
        closed, key=lambda x: (str(x.get("closed_at") or ""), str(x.get("cycle_id") or ""))
    ):
        if _d(c.get("net_pnl_rub")) < 0:
            streak += 1
            max_streak = max(max_streak, streak)
        else:
            streak = 0

    avg_risk = (
        sum((_d(c["initial_risk_rub"]) for c in r_cycles), ZERO) / Decimal(n_r) if n_r else None
    )
    dd = compute_drawdown_stats(
        closed,
        initial_equity_rub=initial_equity_rub,
        avg_initial_risk_rub=avg_risk,
        as_of=as_of,
    )

    daily_net: dict[str, Decimal] = {}
    daily_r: dict[str, list[Decimal]] = {}
    daily_pnl: dict[str, list[Decimal]] = {}
    for c in closed:
        day = str(c.get("_day_key") or str(c.get("closed_date_msk") or ""))
        if not day or day == "None":
            continue
        daily_net[day] = daily_net.get(day, ZERO) + _d(c.get("net_pnl_rub"))
        daily_pnl.setdefault(day, []).append(_d(c.get("net_pnl_rub")))
        if c.get("r_multiple") is not None:
            daily_r.setdefault(day, []).append(Decimal(str(c["r_multiple"])))

    sorted_days = sorted(daily_net)
    daily_rets = [daily_net[d] / initial_equity_rub for d in sorted_days if initial_equity_rub > 0]
    sharpe_block = sharpe_psr_dsr(
        daily_rets, n_trials=max(1, n_trials), trial_sharpe_variance=trial_sharpe_variance
    )

    wr_ci_lo, wr_ci_hi = wilson_interval(wins, n)

    if include_bootstrap:
        boot_rub = block_bootstrap(
            daily_pnl, statistic="mean", iterations=bootstrap_iterations, seed=bootstrap_seed
        )
        boot_r = block_bootstrap(
            daily_r, statistic="mean", iterations=bootstrap_iterations, seed=bootstrap_seed + 1
        )
        boot_pf = block_bootstrap(
            daily_pnl, statistic="pf", iterations=bootstrap_iterations, seed=bootstrap_seed + 2
        )
    else:
        empty_boot = {
            "point": None,
            "point_infinite": False,
            "ci_low": None,
            "ci_high": None,
            "covers_zero": None,
            "days": len(sorted_days),
            "iterations": 0,
            "infinite_resample_share": None,
            "note": "Бутстрэп не запрошен для этого среза",
        }
        boot_rub = dict(empty_boot)
        boot_r = dict(empty_boot)
        boot_pf = dict(empty_boot)

    def _mm(c: Mapping[str, Any]) -> Mapping[str, Any]:
        v = c.get("mae_mfe")
        return v if isinstance(v, Mapping) else {}

    mfe_present = [c for c in closed if _mm(c).get("give_back_rub") is not None]
    gb_all = (
        sum((_d(_mm(c).get("give_back_rub")) for c in mfe_present), ZERO)
        / Decimal(len(mfe_present))
        if mfe_present
        else None
    )
    gb_win_rows = [c for c in mfe_present if _d(c.get("net_pnl_rub")) > 0]
    gb_win = (
        sum((_d(_mm(c).get("give_back_rub")) for c in gb_win_rows), ZERO)
        / Decimal(len(gb_win_rows))
        if gb_win_rows
        else None
    )
    gb_sig_rows = [
        c
        for c in mfe_present
        if str(c.get("exit_reason")) in ("SIGNAL_FLAT", "TIME_STOP", "WINDOW_END", "OTHER")
    ]
    gb_sig = (
        sum((_d(_mm(c).get("give_back_rub")) for c in gb_sig_rows), ZERO)
        / Decimal(len(gb_sig_rows))
        if gb_sig_rows
        else None
    )
    reached_15r_closed_neg = sum(
        1
        for c in closed
        if _mm(c).get("mfe_r") is not None
        and float(_mm(c)["mfe_r"]) >= 1.5
        and _d(c.get("net_pnl_rub")) < 0
    )

    result: dict[str, Any] = {
        "closed_cycles": n,
        "wins": wins,
        "losses": losses,
        "breakeven": be_count,
        "win_rate": finite_float(Decimal(wins) / Decimal(n), 6) if n else None,
        "win_rate_ratio": f"{wins}/{n}" if n else None,
        "win_rate_ci95_low": wr_ci_lo,
        "win_rate_ci95_high": wr_ci_hi,
        "net_pnl_rub": money_str(net_total),
        "long_net_pnl_rub": money_str(
            sum(
                (_d(c.get("net_pnl_rub")) for c in closed if str(c.get("direction")) == "LONG"),
                ZERO,
            )
        ),
        "short_net_pnl_rub": money_str(
            sum(
                (_d(c.get("net_pnl_rub")) for c in closed if str(c.get("direction")) == "SHORT"),
                ZERO,
            )
        ),
        "gross_pnl_before_costs_rub": money_str(gross_net_basis),
        "gross_realized_pnl_rub": money_str(
            sum((_d(c.get("gross_pnl_rub")) for c in closed), ZERO)
        ),
        "commission_rub": money_str(comm_total),
        "turnover_rub": money_str(turnover),
        "profit_factor_net": pf_net["pf"],
        "pf_net_infinite": pf_net["pf_infinite"],
        "pf_net_display_note": pf_net["pf_display_note"],
        "profit_factor_gross": pf_gross["pf"],
        "pf_gross_infinite": pf_gross["pf_infinite"],
        "expectancy_rub": finite_float(exp_rub, 4) if exp_rub is not None else None,
        "expectancy_r": finite_float(exp_r, 6) if exp_r is not None else None,
        "n_r_cycles": n_r,
        "avg_initial_risk_rub": money_str(avg_risk) if avg_risk is not None else None,
        "initial_stop_missing_count": missing_stop_n,
        "initial_stop_missing_pct": missing_stop_pct,
        "avg_win_rub": money_str(avg_win) if avg_win is not None else None,
        "avg_loss_abs_rub": money_str(avg_loss_abs) if avg_loss_abs is not None else None,
        "payoff_ratio": finite_float(payoff, 4) if payoff is not None else None,
        "payoff_note_ru": (
            None
            if payoff is not None
            else "Payoff не определён (нет прибыльных или нет убыточных циклов)"
        ),
        "top5_profit_share": finite_float(top5_share, 4) if top5_share is not None else None,
        "top5_profit_sum_rub": money_str(top5_sum),
        "pnl_without_top5_rub": money_str(pnl_without_top5),
        "outlier_dependency_warning": outlier_warn,
        "cost_drag_pct": finite_float(cost_drag_pct, 2) if cost_drag_pct is not None else None,
        "cost_drag_note_ru": (
            None
            if cost_drag_pct is not None
            else "Валовый результат до комиссий <= 0: доля комиссий в валовой прибыли не выводится (комиссии в ₽ показаны)"
        ),
        "cost_drag_warn_30": cost_drag_pct is not None and cost_drag_pct > Decimal("30"),
        "cost_drag_red_40": cost_drag_pct is not None and cost_drag_pct > Decimal("40"),
        "cost_bps_of_turnover": finite_float(cost_bps_turnover, 3)
        if cost_bps_turnover is not None
        else None,
        "max_consecutive_losses": max_streak,
        "max_drawdown_rub": dd["max_drawdown_rub"],
        "max_drawdown_pct": dd["max_drawdown_pct"],
        "max_drawdown_r": dd["max_drawdown_r"],
        "current_drawdown_rub": dd["current_drawdown_rub"],
        "current_drawdown_pct": dd["current_drawdown_pct"],
        "current_drawdown_r": dd["current_drawdown_r"],
        "max_drawdown_duration_seconds": dd["max_drawdown_duration_seconds"],
        "current_drawdown_duration_seconds": dd["current_drawdown_duration_seconds"],
        "bootstrap_expectancy_rub": boot_rub,
        "bootstrap_expectancy_r": boot_r,
        "bootstrap_pf": boot_pf,
        "sharpe_daily": sharpe_block,
        "giveback_avg_all_rub": money_str(gb_all) if gb_all is not None else None,
        "giveback_avg_winners_rub": money_str(gb_win) if gb_win is not None else None,
        "giveback_avg_signal_exit_rub": money_str(gb_sig) if gb_sig is not None else None,
        "reached_1_5r_closed_negative_count": reached_15r_closed_neg,
        "sample_maturity": maturity_badge(n),
        "attribution_rule_ru": "Закрытый цикл относится к дате его закрытия по МСК; R считается только от первоначального стопа на момент первого входа.",
    }
    if include_curve:
        result["equity_curve"] = dd["equity_curve"]
    return result


def build_slice_rows(
    cycles: Sequence[Mapping[str, Any]],
    *,
    key_fn: Callable[[Mapping[str, Any]], str],
    label_fn: Callable[[Mapping[str, Any]], str],
    min_group_n: int = 0,
) -> list[dict[str, Any]]:
    groups: dict[str, list[Mapping[str, Any]]] = {}
    labels: dict[str, str] = {}
    for c in cycles:
        if str(c.get("status")) != "CLOSED":
            continue
        k = key_fn(c)
        groups.setdefault(k, []).append(c)
        labels[k] = label_fn(c)
    out: list[dict[str, Any]] = []
    for k in sorted(groups):
        s = summarize_enriched_cycles(groups[k], include_bootstrap=False, include_curve=False)
        if s["closed_cycles"] < min_group_n:
            continue
        out.append(
            {
                "key": k,
                "label_ru": labels[k],
                "n": s["closed_cycles"],
                "n_r": s["n_r_cycles"],
                "net_pnl_rub": s["net_pnl_rub"],
                "expectancy_r": s["expectancy_r"],
                "expectancy_rub": s["expectancy_rub"],
                "pf_net": s["profit_factor_net"],
                "pf_infinite": s["pf_net_infinite"],
                "win_rate": s["win_rate"],
                "win_rate_ratio": s["win_rate_ratio"],
                "sample_maturity": s["sample_maturity"],
                "dim_out": s["closed_cycles"] < 10,
            }
        )
    out.sort(key=lambda r: (-int(r["n"]), str(r["key"])))
    return out


def build_phase_heatmap(
    cycles: Sequence[Mapping[str, Any]], dimension: str = "direction"
) -> dict[str, Any]:
    if dimension not in ("direction", "weekday"):
        raise ValueError("dimension must be direction or weekday")
    phases = ["OPEN", "MORNING", "MIDDAY", "US_OPEN", "EVENING", "CLOSE", "OUTSIDE_MAIN"]
    if dimension == "direction":
        cols: list[tuple[str, str]] = [("LONG", "Лонг ▲"), ("SHORT", "Шорт ▼")]
    else:
        cols = [(str(i), WEEKDAY_LABELS_RU[i]) for i in range(7)]
    rows: list[dict[str, Any]] = []
    all_vals: list[float] = []
    for ph in phases:
        cells: list[dict[str, Any]] = []
        for ckey, _clabel in cols:
            if dimension == "direction":
                sub = [
                    c
                    for c in cycles
                    if str(c.get("status")) == "CLOSED"
                    and c.get("session_phase") == ph
                    and c.get("direction") == ckey
                ]
            else:
                sub = [
                    c
                    for c in cycles
                    if str(c.get("status")) == "CLOSED"
                    and c.get("session_phase") == ph
                    and str(c.get("entry_weekday")) == ckey
                ]
            r_vals = [Decimal(str(c["r_multiple"])) for c in sub if c.get("r_multiple") is not None]
            exp_r = float(sum(r_vals, ZERO) / Decimal(len(r_vals))) if r_vals else None
            if exp_r is not None:
                all_vals.append(exp_r)
            cells.append(
                {
                    "key": ckey,
                    "n": len(sub),
                    "n_r": len(r_vals),
                    "expectancy_r": round(exp_r, 4) if exp_r is not None else None,
                    "net_pnl_rub": money_str(sum((_d(c.get("net_pnl_rub")) for c in sub), ZERO)),
                    "dim_out": len(sub) < 10,
                }
            )
        rows.append(
            {
                "phase": ph,
                "phase_ru": PHASE_LABELS_RU[ph],
                "cells": cells,
            }
        )
    return {
        "dimension": dimension,
        "columns": [{"key": k, "label_ru": lbl} for k, lbl in cols],
        "rows": rows,
        "max_abs_r": round(max((abs(v) for v in all_vals), default=0.0), 4),
        "scale_note_ru": "Цветовая шкала всегда центрирована на 0 (нейтральный цвет), не на середине мин/макс; N<10 затенено.",
    }


def correlation_of_series(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> float | None:
    return pearson(xs, ys)


def simulate_trailing_1r_on_cycle(
    *,
    entry_vwap: Decimal,
    initial_stop_price: Decimal | None,
    direction: str,
    peak_shares: int,
    bars: Sequence[Mapping[str, Any]],
    actual_exit_price: Decimal | None,
    initial_risk_rub_basis: Decimal | None,
    comm_bps_per_side: Decimal = Decimal("4"),
) -> dict[str, Any]:
    """Model-only trailing-from-1R exit recalculation (conservative bar ordering).

    Rule: stop checked BEFORE updating bar peak (no intrabar lookahead). When favorable extreme
    reaches +1R, trailing activates at breakeven and follows extreme -/+ 1R; stop never loosens.
    If trailing never exits, actual cycle exit price is used (apples-to-apples exit comparison).
    """
    if initial_stop_price is None or initial_stop_price <= 0 or entry_vwap <= 0:
        return {"computed": False, "reason": "NO_INITIAL_STOP"}
    is_long = direction == "LONG"
    dir_sign = Decimal("1") if is_long else Decimal("-1")
    ok_side = (initial_stop_price < entry_vwap) if is_long else (initial_stop_price > entry_vwap)
    if not ok_side:
        return {"computed": False, "reason": "STOP_WRONG_SIDE"}
    ordered = sorted(
        [b for b in bars if b.get("high") is not None and b.get("low") is not None],
        key=lambda b: str(b.get("start_ts")),
    )
    if not ordered:
        return {"computed": False, "reason": "NO_BARS_DURING_CYCLE"}

    s_dist = abs(entry_vwap - initial_stop_price)
    cur_stop = initial_stop_price
    activated = False
    trail_peak = entry_vwap
    comm_rate = comm_bps_per_side / Decimal("10000")

    def calc_out(exit_price: Decimal, trig: bool, fin_stop: Decimal) -> dict[str, Any]:
        gross_ps = (exit_price - entry_vwap) * dir_sign
        cost_ps = (entry_vwap + exit_price) * comm_rate
        net_ps = gross_ps - cost_ps
        net_rub = net_ps * Decimal(max(1, peak_shares))
        m_r = (
            (net_rub / initial_risk_rub_basis)
            if (initial_risk_rub_basis is not None and initial_risk_rub_basis > 0)
            else None
        )
        return {
            "computed": True,
            "model_exit_price": format(exit_price.quantize(Decimal("0.0001")), "f"),
            "model_final_stop_price": format(fin_stop.quantize(Decimal("0.0001")), "f"),
            "trail_activated": activated,
            "trail_exit_triggered": trig,
            "model_r": float(round(m_r, 6)) if m_r is not None else None,
            "model_net_rub": money_str(net_rub),
        }

    for b in ordered:
        hi = _d(b.get("high"))
        lo = _d(b.get("low"))
        op = _d(b.get("open")) if b.get("open") is not None else lo
        hit = (lo <= cur_stop) if is_long else (hi >= cur_stop)
        if hit:
            model_px = min(op, cur_stop) if is_long else max(op, cur_stop)
            return calc_out(model_px, activated, cur_stop)
        trail_peak = max(trail_peak, hi) if is_long else min(trail_peak, lo)
        if not activated:
            reach_1r = (
                (trail_peak >= entry_vwap + s_dist)
                if is_long
                else (trail_peak <= entry_vwap - s_dist)
            )
            if reach_1r:
                activated = True
        if activated:
            cand = trail_peak - s_dist if is_long else trail_peak + s_dist
            cand = max(entry_vwap, cand) if is_long else min(entry_vwap, cand)
            cur_stop = max(cur_stop, cand) if is_long else min(cur_stop, cand)

    exit_price = (
        actual_exit_price
        if actual_exit_price is not None and actual_exit_price > 0
        else _d(ordered[-1]["close"])
    )
    return calc_out(exit_price, False, cur_stop)
