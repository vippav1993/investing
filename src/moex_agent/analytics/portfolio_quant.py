"""Pure portfolio consolidation, reconciliation, exposure, stress and correlation analytics.

No DB, no execution/risk imports (analytics import-linter clean).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from itertools import pairwise
from typing import Any

from moex_agent.analytics.quant_stats import (
    ZERO,
    covariance_matrix,
    finite_float,
    money_str,
    pearson,
)

ONE = Decimal("1")
HUNDRED = Decimal("100")


def _d(v: Any) -> Decimal:
    if v is None:
        return ZERO
    return v if isinstance(v, Decimal) else Decimal(str(v))


def compute_account_reconciliation(ctx: Mapping[str, Any]) -> dict[str, Any]:
    eq_end = _d(ctx.get("equity_rub"))
    cash_end = _d(ctx.get("cash_rub"))
    mv_end = _d(ctx.get("mark_value_signed_rub"))
    cycles = ctx.get("enriched_cycles") or []

    closed_net = ZERO
    open_partial_net = ZERO
    unreal_open = ZERO
    missing_marks = 0
    for c in cycles:
        net = _d(c.get("net_pnl_rub"))
        if str(c.get("status")) == "CLOSED":
            closed_net += net
        else:
            open_partial_net += net
            up = c.get("unrealized_pnl_rub")
            if up is None or c.get("mark_price") is None:
                missing_marks += 1
            else:
                unreal_open += _d(up)

    cash_by_type: Mapping[str, Any] = ctx.get("cash_ledger_by_type") or {}
    ext_flow = ZERO
    other_cash_sum = ZERO
    other_breakdown: list[dict[str, Any]] = []
    for et, info in sorted(cash_by_type.items()):
        amt = _d(info.get("amount_rub") if isinstance(info, Mapping) else info)
        cnt = int(info.get("count") or 0) if isinstance(info, Mapping) else 0
        if et in ("CASH_DEPOSIT", "CASH_WITHDRAWAL"):
            ext_flow += amt
        elif et not in ("TRADE_PRINCIPAL", "COMMISSION"):
            other_cash_sum += amt
            other_breakdown.append({"entry_type": et, "count": cnt, "amount_rub": money_str(amt)})

    all_cycle_net = closed_net + open_partial_net
    expected_eq = ext_flow + other_cash_sum + all_cycle_net + unreal_open
    discrepancy = eq_end - expected_eq
    tolerance = Decimal("0.05")
    reconciled = abs(discrepancy) <= tolerance and missing_marks == 0

    if missing_marks > 0:
        label = f"Сверка неполна: нет марк-прайса у {missing_marks} открытых позиций"
    elif reconciled:
        label = f"Сверено (расхождение {money_str(abs(discrepancy))} ₽)"
    else:
        sign = "+" if discrepancy > 0 else "−"
        label = f"Расхождение учёта: {sign}{money_str(abs(discrepancy))} ₽"

    return {
        "account_id": str(ctx.get("account_id")),
        "strategy_id": str(ctx.get("strategy_id")),
        "equity_rub": money_str(eq_end),
        "cash_rub": money_str(cash_end),
        "positions_mark_value_signed_rub": money_str(mv_end),
        "expected_equity_rub": money_str(expected_eq),
        "discrepancy_rub": money_str(discrepancy),
        "tolerance_rub": money_str(tolerance),
        "reconciled": reconciled,
        "unrealized_missing_mark_count": missing_marks,
        "status_label_ru": label,
        "tone": "ok" if reconciled else ("warn" if missing_marks else "danger"),
        "components": {
            "external_flows_net_rub": money_str(ext_flow),
            "other_cash_adjustments_rub": money_str(other_cash_sum),
            "other_cash_breakdown": other_breakdown,
            "closed_cycles_net_pnl_rub": money_str(closed_net),
            "open_cycles_partial_realized_net_rub": money_str(open_partial_net),
            "open_positions_unrealized_pnl_rub": money_str(unreal_open),
            "day_pnl_from_balance_clean_rub": money_str(_d(ctx.get("day_pnl_rub"))),
        },
        "formula_ru": "Эквити = Наличные + переоценка позиций. Ожидаемая эквити = Чистый ввод/вывод + прочие операции (дивиденды/налоги/корректировки поимённо) + Net PnL закрытых циклов + частичный реализованный PnL открытых + нереализованный PnL открытых. Расхождение показывается явно и никогда не скрывается.",
    }


def _position_values(p: Mapping[str, Any]) -> dict[str, Any]:
    lot_size = int(p.get("lot_size") or 1)
    raw_q = p.get("qty_lots_signed") if p.get("qty_lots_signed") is not None else p.get("open_lots")
    qty_signed = int(raw_q or 0)
    shares_abs = Decimal(abs(qty_signed) * lot_size)
    signed_shares = Decimal(qty_signed * lot_size)
    mark = _d(p.get("mark_price")) if p.get("mark_price") is not None else None
    entry = _d(p.get("entry_vwap")) if p.get("entry_vwap") is not None else None
    stop = _d(p.get("stop_price")) if p.get("stop_price") is not None else None
    is_long = qty_signed > 0 or (qty_signed == 0 and str(p.get("direction")) == "LONG")

    mv_signed = signed_shares * mark if mark is not None else ZERO
    long_rub = Decimal(max(ZERO, mv_signed))
    short_rub = -min(ZERO, mv_signed)  # positive magnitude

    open_risk_rub: Decimal | None = None
    if mark is not None and stop is not None and stop > 0 and shares_abs > 0:
        if is_long:
            open_risk_rub = max(ZERO, mark - stop) * shares_abs
        else:
            open_risk_rub = max(ZERO, stop - mark) * shares_abs

    entry_risk_rub: Decimal | None = None
    if entry is not None and stop is not None and stop > 0 and shares_abs > 0:
        entry_risk_rub = (
            max(ZERO, entry - stop) if is_long else max(ZERO, stop - entry)
        ) * shares_abs

    return {
        "shares_abs": shares_abs,
        "signed_shares": signed_shares,
        "mark": mark,
        "stop": stop,
        "is_long": is_long,
        "mv_signed": mv_signed,
        "long_rub": long_rub,
        "short_rub": short_rub,
        "open_risk_rub": open_risk_rub,
        "entry_risk_rub": entry_risk_rub,
        "has_stop_and_mark": open_risk_rub is not None,
    }


def compute_exposure_and_open_risk(
    positions: Sequence[Mapping[str, Any]],
    *,
    portfolio_equity_rub: Decimal,
    kernel_limits: Mapping[str, Any] | None = None,
    day_pnl_rub: Decimal = ZERO,
    avg_comm_bps_per_side: Decimal | None = None,
    v3_ticker_stop_risk_pct: Decimal = Decimal("0.6"),
    v3_portfolio_stop_risk_pct: Decimal = Decimal("2.0"),
) -> dict[str, Any]:
    kl = dict(kernel_limits or {})
    gross_lev_max = (
        _d(kl.get("gross_leverage_max"))
        if kl.get("gross_leverage_max") is not None
        else Decimal("1")
    )
    ticker_cap = _d(kl.get("max_ticker")) if kl.get("max_ticker") is not None else Decimal("0.10")
    sector_cap = _d(kl.get("max_sector")) if kl.get("max_sector") is not None else Decimal("0.25")
    daily_loss_max = (
        _d(kl.get("max_daily_loss")) if kl.get("max_daily_loss") is not None else Decimal("0.02")
    )

    by_ticker: dict[str, dict[str, Any]] = {}
    by_sector: dict[str, dict[str, Any]] = {}
    missing_stop_or_mark = 0
    total_open_risk = ZERO
    total_entry_risk = ZERO

    for p in positions:
        vals = _position_values(p)
        t = str(p.get("ticker"))
        sec = str(p.get("sector") or "Сектор не классифицирован")
        aid = str(p.get("account_id"))
        sid = str(p.get("strategy_id"))
        acc_label = str(p.get("strategy_label_ru") or sid)
        leg_info = {
            "account_id": aid,
            "strategy_id": sid,
            "strategy_label_ru": acc_label,
            "direction": "LONG" if vals["is_long"] else "SHORT",
            "qty_lots": int(p.get("qty_lots_signed") or 0),
            "lot_size": int(p.get("lot_size") or 1),
            "mark_price": format(vals["mark"], "f") if vals["mark"] is not None else None,
            "stop_price": format(vals["stop"], "f") if vals["stop"] is not None else None,
            "market_value_signed_rub": money_str(vals["mv_signed"]),
            "open_risk_rub": money_str(vals["open_risk_rub"])
            if vals["open_risk_rub"] is not None
            else None,
            "unrealized_pnl_rub": (
                money_str(_d(p.get("unrealized_pnl_rub")))
                if p.get("unrealized_pnl_rub") is not None
                else None
            ),
        }

        for bucket_map, key in ((by_ticker, t), (by_sector, sec)):
            b = bucket_map.setdefault(
                key,
                {
                    "key": key,
                    "long_rub": ZERO,
                    "short_rub": ZERO,
                    "long_accounts": set(),
                    "short_accounts": set(),
                    "legs": [],
                    "open_risk_rub": ZERO,
                    "entry_risk_rub": ZERO,
                    "lock_rub_sum_of_tickers": ZERO,
                },
            )
            b["long_rub"] += vals["long_rub"]
            b["short_rub"] += vals["short_rub"]
            if vals["is_long"]:
                b["long_accounts"].add(aid)
            else:
                b["short_accounts"].add(aid)
            b["legs"].append(leg_info)
            if vals["open_risk_rub"] is not None:
                b["open_risk_rub"] += vals["open_risk_rub"]
            if vals["entry_risk_rub"] is not None:
                b["entry_risk_rub"] += vals["entry_risk_rub"]

        if vals["open_risk_rub"] is not None:
            total_open_risk += vals["open_risk_rub"]
        else:
            missing_stop_or_mark += 1
        if vals["entry_risk_rub"] is not None:
            total_entry_risk += vals["entry_risk_rub"]

    tickers_out: list[dict[str, Any]] = []
    total_lock = ZERO
    max_ticker_risk_pct = ZERO
    max_ticker_key: str | None = None
    max_ticker_notional_pct = ZERO

    for t, b in sorted(by_ticker.items()):
        long_r = b["long_rub"]
        short_r = b["short_rub"]
        lock_r = min(long_r, short_r)
        total_lock += lock_r
        net_r = long_r - short_r
        risk_r = b["open_risk_rub"]
        risk_pct_eq = risk_r / portfolio_equity_rub * HUNDRED if portfolio_equity_rub > 0 else None
        if risk_pct_eq is not None and risk_pct_eq > max_ticker_risk_pct:
            max_ticker_risk_pct = risk_pct_eq
            max_ticker_key = t
        notional_pct_eq = (
            (long_r + short_r) / portfolio_equity_rub * HUNDRED
            if portfolio_equity_rub > 0
            else None
        )
        if notional_pct_eq is not None and notional_pct_eq > max_ticker_notional_pct:
            max_ticker_notional_pct = notional_pct_eq

        extra_comm_est = (
            lock_r * Decimal("2") * avg_comm_bps_per_side / Decimal("10000")
            if lock_r > 0 and avg_comm_bps_per_side is not None
            else None
        )
        legs_sides = ", ".join(
            f"{lg['strategy_label_ru'].split('—')[0].strip()} {('лонг' if lg['direction'] == 'LONG' else 'шорт')} {abs(lg['qty_lots'])} л."
            for lg in b["legs"]
        )
        tickers_out.append(
            {
                "ticker": t,
                "sector": None,
                "long_rub": money_str(long_r),
                "short_rub": money_str(short_r),
                "net_rub": money_str(net_r),
                "gross_rub": money_str(long_r + short_r),
                "lock_rub": money_str(lock_r),
                "in_lock": lock_r > 0,
                "lock_note_ru": (
                    f"Лок по тикеру на разных счетах ({legs_sides}): объём {money_str(lock_r)} ₽ — двойная оплата спреда и комиссий, рыночная позиция по нему ≈ 0"
                    if lock_r > 0
                    else None
                ),
                "lock_extra_comm_est_rub": money_str(extra_comm_est)
                if extra_comm_est is not None
                else None,
                "open_risk_to_stops_rub": money_str(risk_r),
                "open_risk_pct_of_equity": finite_float(risk_pct_eq, 4)
                if risk_pct_eq is not None
                else None,
                "ticker_stop_risk_pct_limit_v3": float(v3_ticker_stop_risk_pct),
                "ticker_stop_risk_exceeds_v3": bool(
                    risk_pct_eq is not None and risk_pct_eq > v3_ticker_stop_risk_pct
                ),
                "ticker_notional_pct_of_equity": finite_float(notional_pct_eq, 3)
                if notional_pct_eq is not None
                else None,
                "ticker_notional_cap_pct_kernel": float(ticker_cap * HUNDRED),
                "legs": b["legs"],
            }
        )

    # Fill ticker -> sector from positions
    ticker_to_sector: dict[str, str] = {}
    for p in positions:
        ticker_to_sector[str(p.get("ticker"))] = str(p.get("sector") or "Сектор не классифицирован")
    for row in tickers_out:
        row["sector"] = ticker_to_sector.get(str(row["ticker"]), "Сектор не классифицирован")

    sectors_out: list[dict[str, Any]] = []
    max_sector_notional_pct = ZERO
    for s, b in sorted(by_sector.items()):
        net_r = b["long_rub"] - b["short_rub"]
        notional_pct = (
            (b["long_rub"] + b["short_rub"]) / portfolio_equity_rub * HUNDRED
            if portfolio_equity_rub > 0
            else None
        )
        if notional_pct is not None and notional_pct > max_sector_notional_pct:
            max_sector_notional_pct = notional_pct
        sectors_out.append(
            {
                "sector": s,
                "long_rub": money_str(b["long_rub"]),
                "short_rub": money_str(b["short_rub"]),
                "net_rub": money_str(net_r),
                "gross_rub": money_str(b["long_rub"] + b["short_rub"]),
                "open_risk_rub": money_str(b["open_risk_rub"]),
                "sector_notional_pct_of_equity": finite_float(notional_pct, 3)
                if notional_pct is not None
                else None,
                "sector_notional_cap_pct_kernel": float(sector_cap * HUNDRED),
                "sector_notional_exceeds": bool(
                    notional_pct is not None and notional_pct > sector_cap * HUNDRED
                ),
            }
        )

    gl = sum((_position_values(p)["long_rub"] for p in positions), ZERO)
    gs = sum((_position_values(p)["short_rub"] for p in positions), ZERO)
    net_exp = gl - gs
    gross_exp = gl + gs

    eq = portfolio_equity_rub
    open_risk_pct = total_open_risk / eq * HUNDRED if eq > 0 else None
    gross_pct = gross_exp / eq * HUNDRED if eq > 0 else None
    daily_limit_abs = eq * daily_loss_max if eq > 0 else Decimal("0")
    day_loss_abs = max(ZERO, -day_pnl_rub)
    daily_loss_used_pct = (
        (day_loss_abs / daily_limit_abs * HUNDRED) if daily_limit_abs > 0 else None
    )

    open_risk_complete = missing_stop_or_mark == 0
    limits = [
        {
            "code": "V3_PORTFOLIO_STOP_RISK",
            "label_ru": "Открытый риск до стопов портфеля (% эквити)",
            "scope": "Рекомендательный лимит ТЗ v3 (1.5–2.0%; показан верхний 2.0%) — НЕ правило RiskKernel",
            "current_pct": finite_float(open_risk_pct, 3) if open_risk_pct is not None else None,
            "limit_pct": float(v3_portfolio_stop_risk_pct),
            "used_of_limit_pct": finite_float(
                open_risk_pct / v3_portfolio_stop_risk_pct * HUNDRED, 2
            )
            if open_risk_pct is not None and v3_portfolio_stop_risk_pct > 0
            else None,
            "exceeds": bool(
                open_risk_pct is not None and open_risk_pct > v3_portfolio_stop_risk_pct
            ),
            "complete": open_risk_complete,
        },
        {
            "code": "KERNEL_GROSS_LEVERAGE",
            "label_ru": "Гросс-экспозиция (лонг + |шорт|) к эквити",
            "scope": "Лимит RiskKernel gross_leverage_max",
            "current_pct": finite_float(gross_pct, 2) if gross_pct is not None else None,
            "limit_pct": float(gross_lev_max * HUNDRED),
            "used_of_limit_pct": finite_float(gross_pct / (gross_lev_max * HUNDRED) * HUNDRED, 2)
            if gross_pct is not None and gross_lev_max > 0
            else None,
            "exceeds": bool(gross_pct is not None and gross_pct > gross_lev_max * HUNDRED),
            "complete": True,
        },
        {
            "code": "KERNEL_DAILY_LOSS",
            "label_ru": "Использование дневного лимита убытка",
            "scope": "Лимит RiskKernel max_daily_loss от текущего эквити; учтён дневной PnL баланса (без вводов)",
            "current_pct": finite_float(-day_pnl_rub / eq * HUNDRED, 3)
            if day_pnl_rub < 0 and eq > 0
            else (0.0 if day_pnl_rub >= 0 and eq > 0 else None),
            "limit_pct": float(daily_loss_max * HUNDRED),
            "used_of_limit_pct": finite_float(daily_loss_used_pct, 2)
            if daily_loss_used_pct is not None
            else None,
            "exceeds": bool(
                daily_loss_used_pct is not None and daily_loss_used_pct >= Decimal("100")
            ),
            "complete": True,
        },
    ]

    lock_rows = [r for r in tickers_out if r["in_lock"]]
    return {
        "portfolio_equity_rub": money_str(eq),
        "gross_long_rub": money_str(gl),
        "gross_short_rub": money_str(gs),
        "net_exposure_rub": money_str(net_exp),
        "gross_exposure_rub": money_str(gross_exp),
        "total_lock_rub": money_str(total_lock),
        "lock_positions_count": len(lock_rows),
        "has_locks": total_lock > 0,
        "lock_cost_note_ru": (
            "По локованному объёму портфель фактически не имеет рыночной экспозиции, но платит комиссии и спред дважды (на двух счетах)."
            + (
                " Оценка комиссий на один лишний круговорот локового объёма рассчитана по средней комиссии исполненных сделок (без учёта спреда — реальные потери выше)."
                if avg_comm_bps_per_side is not None
                else " Средняя комиссия сделок пока не известна — сумма комиссий в локе не выдумана."
            )
        ),
        "open_risk_to_stops_rub": money_str(total_open_risk),
        "open_risk_pct_of_equity": finite_float(open_risk_pct, 4)
        if open_risk_pct is not None
        else None,
        "open_risk_complete": open_risk_complete,
        "positions_without_stop_or_mark_count": missing_stop_or_mark,
        "entry_to_stop_risk_total_rub": money_str(total_entry_risk),
        "max_ticker_stop_risk_pct": finite_float(max_ticker_risk_pct, 4),
        "max_ticker_stop_risk_ticker": max_ticker_key,
        "max_ticker_notional_pct": finite_float(max_ticker_notional_pct, 3)
        if max_ticker_notional_pct is not None
        else None,
        "max_sector_notional_pct": finite_float(max_sector_notional_pct, 3)
        if max_sector_notional_pct is not None
        else None,
        "open_risk_formula_ru": "Риск до стопов = дополнительный убыток от ТЕКУЩЕЙ марки до стопа (для LONG: max(0, марка−стоп)×акций; для SHORT: max(0, стоп−марка)×акций). Стоп в безубытке/прибыли даёт 0 дополнительного риска к текущему эквити. Позиции без стопа/марки НЕ зануляются молча — счётчик выводится и флаг open_risk_complete=false.",
        "limits": limits,
        "tickers": tickers_out,
        "sectors": sectors_out,
    }


def positions_values_total(positions: Sequence[Mapping[str, Any]]) -> list[dict[str, Decimal]]:
    return [_position_values(p) for p in positions]


def compute_beta_series(
    asset_daily: Sequence[Mapping[str, Any]],
    index_daily: Sequence[Mapping[str, Any]],
    at_ts: datetime,
    window: int = 60,
) -> tuple[Decimal | None, int]:
    a_map: dict[str, Decimal] = {}
    for b in asset_daily:
        en = b.get("end_ts")
        if isinstance(en, datetime) and en <= at_ts:
            a_map[b.get("trade_date") or str(b["start_ts"])[:10]] = _d(b["close"])
    i_map: dict[str, Decimal] = {}
    for b in index_daily:
        en = b.get("end_ts")
        if isinstance(en, datetime) and en <= at_ts:
            i_map[b.get("trade_date") or str(b["start_ts"])[:10]] = _d(b["close"])
    common = sorted(set(a_map) & set(i_map))
    if len(common) < 3:
        return (None, 0)
    common = common[-(window + 1) :]
    a_ret: list[Decimal] = []
    i_ret: list[Decimal] = []
    for prev, cur in pairwise(common):
        ap, ac = a_map[prev], a_map[cur]
        ip, ic = i_map[prev], i_map[cur]
        if ap > 0 and ip > 0:
            a_ret.append(ac / ap - ONE)
            i_ret.append(ic / ip - ONE)
    n = len(a_ret)
    if n < 10:
        return (None, n)
    ma = sum(a_ret, ZERO) / Decimal(n)
    mi = sum(i_ret, ZERO) / Decimal(n)
    cov = sum(((x - ma) * (y - mi) for x, y in zip(a_ret, i_ret, strict=True)), ZERO)
    var_i = sum(((y - mi) ** 2 for y in i_ret), ZERO)
    if var_i <= 0:
        return (None, n)
    return (cov / var_i, n)


def compute_stress_tests(
    positions: Sequence[Mapping[str, Any]],
    *,
    portfolio_equity_rub: Decimal,
    betas_by_ticker: Mapping[str, Decimal | None] | None = None,
) -> dict[str, Any]:
    betas_map = dict(betas_by_ticker or {})
    scenarios_def: list[dict[str, Any]] = [
        {
            "code": "IDX_DOWN_1",
            "label_ru": "Падение индекса −1%",
            "shock": Decimal("-0.01"),
            "kind": "directional",
            "assumed_corr": None,
        },
        {
            "code": "IDX_DOWN_3",
            "label_ru": "Падение индекса −3%",
            "shock": Decimal("-0.03"),
            "kind": "directional",
            "assumed_corr": None,
        },
        {
            "code": "IDX_DOWN_5",
            "label_ru": "Падение индекса −5%",
            "shock": Decimal("-0.05"),
            "kind": "directional",
            "assumed_corr": None,
        },
        {
            "code": "IDX_UP_3",
            "label_ru": "Рост индекса +3% (гэп вверх против шортов)",
            "shock": Decimal("0.03"),
            "kind": "directional",
            "assumed_corr": None,
        },
        {
            "code": "CRISIS_CORR_09",
            "label_ru": "Кризис: рынок −3%, корреляции → 0.9 против позиций (движение против каждой позиции)",
            "shock": Decimal("0.03"),
            "kind": "adverse_all",
            "assumed_corr": 0.9,
        },
    ]

    out_scenarios: list[dict[str, Any]] = []
    eq = portfolio_equity_rub
    any_beta_estimated = False
    for sc in scenarios_def:
        pnl_with_stop_total = ZERO
        pnl_gap_total = ZERO
        stops_triggered: list[dict[str, Any]] = []
        by_strategy: dict[str, Decimal] = {}
        positions_rows: list[dict[str, Any]] = []
        for p in positions:
            vals = _position_values(p)
            mark = vals["mark"]
            stop = vals["stop"]
            sh_abs = vals["shares_abs"]
            t = str(p.get("ticker"))
            b_raw = betas_map.get(t)
            beta = b_raw if b_raw is not None else Decimal("1")
            if b_raw is not None:
                any_beta_estimated = True
            is_long = vals["is_long"]
            mv_abs = (sh_abs * mark) if mark is not None else Decimal(0)

            if sc["kind"] == "directional":
                shock = sc["shock"]
                pnl_gap = (
                    (sh_abs * Decimal("1") if is_long else -sh_abs * Decimal("1"))
                    * (mark if mark is not None else ZERO)
                    * beta
                    * shock
                )
                pnl_gap = (mv_abs if is_long else -mv_abs) * beta * shock
                stressed_price = mark * (ONE + beta * shock) if mark is not None else None
            else:
                pnl_gap = -mv_abs * beta * sc["shock"]
                shock_signed = -sc["shock"] if is_long else sc["shock"]
                stressed_price = mark * (ONE + beta * shock_signed) if mark is not None else None

            triggered = False
            pnl_stop = pnl_gap
            if stop is not None and stop > 0 and stressed_price is not None:
                crosses = (stressed_price <= stop) if is_long else (stressed_price >= stop)
                if crosses:
                    triggered = True
                    if mark is not None:
                        signed_sh = sh_abs if is_long else -sh_abs
                        pnl_stop = (
                            stop - mark
                        ) * signed_sh  # from current mark to stop, no extra slippage
                    else:
                        pnl_stop = pnl_gap
                    stops_triggered.append(
                        {
                            "ticker": t,
                            "account_id": p.get("account_id"),
                            "strategy_id": p.get("strategy_id"),
                            "direction": "LONG" if is_long else "SHORT",
                            "stop_price": format(stop, "f"),
                            "stressed_price_est": format(
                                stressed_price.quantize(Decimal("0.0001")), "f"
                            ),
                            "loss_at_stop_rub": money_str(min(ZERO, pnl_stop)),
                        }
                    )

            pnl_with_stop_total += pnl_stop
            pnl_gap_total += pnl_gap
            sid = str(p.get("strategy_id"))
            by_strategy[sid] = by_strategy.get(sid, ZERO) + pnl_stop
            positions_rows.append(
                {
                    "ticker": t,
                    "account_id": p.get("account_id"),
                    "strategy_id": sid,
                    "direction": "LONG" if is_long else "SHORT",
                    "beta": float(round(beta, 4)),
                    "pnl_with_stop_rub": money_str(pnl_stop),
                    "pnl_gap_rub": money_str(pnl_gap),
                    "stop_triggered": triggered,
                }
            )

        out_scenarios.append(
            {
                "code": sc["code"],
                "label_ru": sc["label_ru"],
                "assumed_correlation": sc["assumed_corr"],
                "pnl_with_stop_rub": money_str(pnl_with_stop_total),
                "pnl_with_stop_pct": finite_float(pnl_with_stop_total / eq * HUNDRED, 3)
                if eq > 0
                else None,
                "pnl_gap_unmitigated_rub": money_str(pnl_gap_total),
                "pnl_gap_unmitigated_pct": finite_float(pnl_gap_total / eq * HUNDRED, 3)
                if eq > 0
                else None,
                "stops_triggered_count": len(stops_triggered),
                "stops_triggered": stops_triggered,
                "by_strategy_pnl_with_stop_rub": {k: money_str(v) for k, v in by_strategy.items()},
                "positions": positions_rows,
            }
        )

    return {
        "scenarios": out_scenarios,
        "beta_note_ru": (
            "Бета акций к MCFTR оценена по последним <=60 дневным доходностям (>=10 общих дней); где истории недостаточно — принята β=1.0 (помечено в methodology)."
            if any_beta_estimated
            else "Открытых позиций нет или бета не оценена: расчёт при пустом портфеле даёт 0 ₽ (не «безопасность на будущее», а текущее состояние портфеля)."
        ),
        "methodology_ru": (
            "Две колонки: (1) «С учётом срабатывания стопов» — стрессованная цена позиции mark×(1+β×шок); при пересечении стопа позиция закрывается по цене стопа без проскальзывания; "
            "(2) «Гэп без защиты стопов» — консервативная оценка несрабатывания стопов на гэпе (вся beta-оценка PnL до стопов игнорируется). "
            "Сценарий «Кризис (корреляции → 0.9)» моделирует срыв хеджирования: против каждой позиции идёт |номинал|×β×|шок| (лонги падают, шорты растут)."
        ),
    }


def compute_strategy_correlations_and_mcr(
    daily_pnl_by_strategy: Mapping[str, Mapping[str, Decimal]],
    *,
    trading_dates: Sequence[str] | None = None,
    labels_ru: Mapping[str, str] | None = None,
    target_weights: Mapping[str, Decimal] | None = None,
    windows: Sequence[int] = (20, 60),
) -> dict[str, Any]:
    sids = sorted(daily_pnl_by_strategy.keys())
    lbls = dict(labels_ru or {})
    tw = dict(target_weights or {})
    active_from: dict[str, str | None] = {
        sid: (min(m.keys()) if m else None) for sid, m in daily_pnl_by_strategy.items()
    }
    cal_dates = (
        sorted(set(trading_dates))
        if trading_dates
        else sorted({d for m in daily_pnl_by_strategy.values() for d in m})
    )
    all_signal_dates = sorted({d for m in daily_pnl_by_strategy.values() for d in m})
    latest_signal_date = (
        all_signal_dates[-1] if all_signal_dates else (cal_dates[-1] if cal_dates else None)
    )

    def pair_series(
        vectors: Mapping[str, list[Decimal | None]],
        dts: Sequence[str],
        si: str,
        sj: str,
        mode: str,
    ) -> tuple[list[Decimal], list[Decimal]]:
        xs: list[Decimal] = []
        ys: list[Decimal] = []
        vi, vj = vectors[si], vectors[sj]
        for idx in range(len(dts)):
            a, b = vi[idx], vj[idx]
            if a is None or b is None:
                continue
            if mode == "loss" and not (a < 0 or b < 0):
                continue
            xs.append(a)
            ys.append(b)
        return xs, ys

    out_windows: dict[str, Any] = {}
    for w in windows:
        pool = [d for d in cal_dates if latest_signal_date is None or d <= latest_signal_date]
        dts = pool[-w:]
        vectors: dict[str, list[Decimal | None]] = {}
        for sid in sids:
            m = daily_pnl_by_strategy.get(sid, {})
            af = active_from[sid]
            vectors[sid] = [(m.get(d, ZERO) if (af is None or d >= af) else None) for d in dts]

        matrices: dict[str, Any] = {}
        for mode in ("all", "loss"):
            mat: list[list[float | None]] = []
            n_mat: list[list[int]] = []
            for si in sids:
                row_r: list[float | None] = []
                row_n: list[int] = []
                for sj in sids:
                    xs, ys = pair_series(vectors, dts, si, sj, mode)
                    if si == sj:
                        ok = len(xs) >= 2 and any(x != 0 for x in xs)
                        row_r.append(1.0 if ok else None)
                    else:
                        row_r.append(pearson(xs, ys))
                    row_n.append(len(xs))
                mat.append(row_r)
                n_mat.append(row_n)
            matrices[mode] = {"matrix": mat, "n_days": n_mat}

        common_vecs: list[list[Decimal]] = []
        for sid in sids:
            vec = vectors[sid]
            common_vecs.append([v if v is not None else ZERO for v in vec])
        # Build covariance only on dates where every strategy is already active.
        active_common_dates = [
            idx for idx in range(len(dts)) if all(vectors[sid][idx] is not None for sid in sids)
        ]
        cov = None
        if len(active_common_dates) >= 2:
            cov = covariance_matrix(
                [[vectors[sid][idx] or ZERO for idx in active_common_dates] for sid in sids]
            )
        weights: list[Decimal] = [
            tw.get(sid, Decimal("1") / Decimal(max(1, len(sids)))) for sid in sids
        ]
        w_sum = sum(weights, ZERO)
        weights_norm = [x / w_sum for x in weights] if w_sum > 0 else weights
        mcr_shares: list[float] | None = None
        if cov is not None:
            from moex_agent.analytics.quant_stats import component_risk_shares

            mcr_shares = component_risk_shares(cov, weights_norm)
        mcr_note: str | None = None
        if mcr_shares is None:
            mcr_note = "MCR не оценён: недостаточно общих активных дней (>=2) или ковариационная матрица вырождена (например все дневные PnL = 0). Не подменяется равными весами."

        out_windows[str(w)] = {
            "window_days": w,
            "dates_used": dts,
            "all": matrices["all"],
            "loss": matrices["loss"],
            "mcr_vs_target": [
                {
                    "strategy_id": sid,
                    "label_ru": lbls.get(sid, sid),
                    "target_weight": float(round(weights_norm[i], 6)),
                    "component_risk_share": mcr_shares[i] if mcr_shares is not None else None,
                    "delta_share_minus_target_pp": (
                        round((mcr_shares[i] - float(weights_norm[i])) * 100.0, 2)
                        if mcr_shares is not None
                        else None
                    ),
                }
                for i, sid in enumerate(sids)
            ],
            "mcr_note_ru": mcr_note,
        }

    return {
        "strategy_ids": sids,
        "labels_ru": {sid: lbls.get(sid, sid) for sid in sids},
        "windows": out_windows,
        "interpretation_ru": "Матрица корреляций дневных PnL закрытых циклов (по дате закрытия МСК). Дни без сделок активной стратегии = 0 ₽ PnL; дни до первого цикла стратегии исключены попарно (N дней указано отдельно). 'Только убыточные дни' — дни, когда хотя бы одна из двух стратегий пары закрылась в минус («корреляция боли»). Переключатель 20/60 дней и Все/Убыточные мгновенный на клиенте.",
    }
