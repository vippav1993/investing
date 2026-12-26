from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from moex_agent.analytics.serialization import to_utc
from moex_agent.analytics.trades import seconds_between

EXTERNAL_CASH_ENTRY_TYPES = ("CASH_DEPOSIT", "CASH_WITHDRAWAL")

PAPER_MIN_REAL_DAYS = 28
PAPER_MIN_MAIN_TRADING_DAYS = 20
PAPER_MIN_CLOSED_LOGICAL_TRADES = 30
PAPER_MAX_UNRESOLVED_RECONCILE = 0


def summarize_cash_ledger(
    by_type_rows: Sequence[tuple[str, Decimal, int]],
    *,
    settled_cash_rub: Decimal,
) -> dict[str, Any]:
    by_type: dict[str, dict[str, Any]] = {}
    cash_total = Decimal("0")
    deposits = Decimal("0")
    withdrawals_signed = Decimal("0")
    non_external = Decimal("0")

    for entry_type, amount, count in by_type_rows:
        amt = Decimal(amount)
        by_type[entry_type] = {"amount_rub": amt, "rows_count": int(count)}
        cash_total += amt
        if entry_type == "CASH_DEPOSIT":
            deposits += amt
        elif entry_type == "CASH_WITHDRAWAL":
            withdrawals_signed += amt
        else:
            non_external += amt

    external_net = deposits + withdrawals_signed

    def bucket_sum(*types: str) -> Decimal:
        return sum((Decimal(by_type[t]["amount_rub"]) for t in types if t in by_type), Decimal("0"))

    principal_net = bucket_sum("TRADE_PRINCIPAL")
    commission_net = bucket_sum("COMMISSION")
    exchange_fee_net = bucket_sum("EXCHANGE_FEE")
    dividend_coupon_net = bucket_sum("DIVIDEND", "COUPON", "COUPON_AMORTIZATION")
    tax_net = bucket_sum("TAX")
    named_non_external = (
        principal_net + commission_net + exchange_fee_net + dividend_coupon_net + tax_net
    )
    other_non_external = non_external - named_non_external

    breakdown = {
        "trade_principal_net_rub": principal_net,
        "commission_rub": commission_net,
        "exchange_fee_rub": exchange_fee_net,
        "dividend_coupon_net_rub": dividend_coupon_net,
        "tax_net_rub": tax_net,
        "other_non_external_net_rub": other_non_external,
    }
    breakdown_sum = sum(breakdown.values(), Decimal("0"))

    return {
        "by_type": by_type,
        "cash_ledger_total_rub": cash_total,
        "settled_cash_rub": Decimal(settled_cash_rub),
        "external_deposits_rub": deposits,
        "external_withdrawals_signed_rub": withdrawals_signed,
        "external_withdrawals_abs_rub": -withdrawals_signed,
        "external_flows_net_rub": external_net,
        "non_external_cash_rub": non_external,
        "non_external_breakdown": breakdown,
        "cash_identity_reconciles": (
            cash_total == external_net + non_external and non_external == breakdown_sum
        ),
        "reconciliation_rule": (
            "cash_ledger_total_rub = external_flows_net_rub (CASH_DEPOSIT и CASH_WITHDRAWAL — внешние потоки, "
            "исключены из торгового PnL) + non_external_cash_rub (принципал сделок, комиссии/сборы, "
            "дивиденды/купоны, налоги и прочие не-внешние проводки); NAV = cash_ledger_total_rub + positions_market_value_rub"
        ),
    }


def compute_unit_nav_snapshot(
    *,
    nav_rub: Decimal | None,
    external_flow_amounts: Sequence[Decimal],
) -> dict[str, Any]:
    if nav_rub is None:
        return {
            "unit_nav": None,
            "initial_unit_price": Decimal("1"),
            "unit_nav_basis": "NAV_INCOMPLETE_MARKS",
            "unit_nav_is_exact": False,
        }
    if len(external_flow_amounts) == 1 and external_flow_amounts[0] > 0:
        initial = Decimal(external_flow_amounts[0])
        return {
            "unit_nav": nav_rub / initial,
            "initial_unit_price": Decimal("1"),
            "unit_nav_basis": "SINGLE_INITIAL_EXTERNAL_FLOW_ONLY",
            "unit_nav_is_exact": True,
        }
    basis = (
        "NO_EXTERNAL_FLOWS"
        if not external_flow_amounts
        else "MULTIPLE_EXTERNAL_FLOWS_REQUIRE_FLOW_TIME_NAV_MARKS"
    )
    return {
        "unit_nav": None,
        "initial_unit_price": Decimal("1"),
        "unit_nav_basis": basis,
        "unit_nav_is_exact": False,
    }


def compute_paper_criterion(
    *,
    now: datetime,
    trading_env: str,
    window_started_at: datetime | None,
    main_trading_days_in_window: int | None,
    main_days_fact_unverified: int | None,
    closed_logical_trades_in_window: int | None,
    closed_logical_trades_total_observed: int,
    unresolved_reconcile_incidents: int,
    tca_threshold_configured: bool = False,
    tca_within_threshold: bool | None = None,
    tca_incomplete_note: str | None = None,
) -> dict[str, Any]:
    now_utc = to_utc(now)
    start_utc = to_utc(window_started_at) if window_started_at is not None else None
    real_days: Decimal | None = None
    four_weeks_met = False
    if start_utc is not None and start_utc <= now_utc:
        real_days = seconds_between(start_utc, now_utc) / Decimal(86400)
        four_weeks_met = (now_utc - start_utc) >= timedelta(days=PAPER_MIN_REAL_DAYS)

    mode_met = trading_env == "paper"
    window_met = start_utc is not None
    main_days_met = (
        main_trading_days_in_window is not None
        and main_trading_days_in_window >= PAPER_MIN_MAIN_TRADING_DAYS
    )
    closed_met = (
        closed_logical_trades_in_window is not None
        and closed_logical_trades_in_window >= PAPER_MIN_CLOSED_LOGICAL_TRADES
    )
    reconcile_met = unresolved_reconcile_incidents <= PAPER_MAX_UNRESOLVED_RECONCILE
    tca_met = tca_threshold_configured and tca_within_threshold is True

    criteria = [
        {
            "code": "MODE_PAPER",
            "label": "Сервис работает в режиме TRADING_ENV=paper",
            "met": mode_met,
            "observed": trading_env,
            "required": "paper",
        },
        {
            "code": "WINDOW_STARTED",
            "label": "Зафиксировано начало окна живого paper",
            "met": window_met,
            "observed": start_utc,
            "required": "configured paper_window_started_at",
        },
        {
            "code": "REAL_TIME_4_WEEKS",
            "label": "Прошло не менее 4 календарных недель реального времени",
            "met": four_weeks_met,
            "observed": real_days,
            "required": PAPER_MIN_REAL_DAYS,
            "unit": "days",
        },
        {
            "code": "MAIN_TRADING_DAYS_20",
            "label": "Не менее 20 торговых дней MAIN по биржевому календарю в окне",
            "met": main_days_met,
            "observed": main_trading_days_in_window,
            "required": PAPER_MIN_MAIN_TRADING_DAYS,
            "unit": "days",
        },
        {
            "code": "CLOSED_LOGICAL_TRADES_30",
            "label": "Не менее 30 закрытых логических позиций в окне (не отдельных fills)",
            "met": closed_met,
            "observed": closed_logical_trades_in_window,
            "required": PAPER_MIN_CLOSED_LOGICAL_TRADES,
            "unit": "positions",
        },
        {
            "code": "ZERO_UNRESOLVED_RECONCILE",
            "label": "0 неразрешённых расхождений reconcile по счёту",
            "met": reconcile_met,
            "observed": unresolved_reconcile_incidents,
            "required": PAPER_MAX_UNRESOLVED_RECONCILE,
        },
        {
            "code": "TCA_WITHIN_THRESHOLD",
            "label": "Отклонение издержек от модели в пределах заранее заданного порога YAML",
            "met": tca_met,
            "observed": tca_within_threshold,
            "required": "verified threshold in config/paper_acceptance.yaml",
            "note": (
                "TCA_THRESHOLD_NOT_CONFIGURED"
                if not tca_threshold_configured
                else (
                    None
                    if tca_within_threshold is not None
                    else (tca_incomplete_note or "TCA_MODEL_EVALUATION_INCOMPLETE")
                )
            ),
        },
    ]
    all_met = all(bool(c["met"]) for c in criteria)
    return {
        "status": "ELIGIBLE_FOR_HUMAN_REVIEW" if all_met else "CODE_READY_WAITING_LIVE_TIME",
        "all_criteria_met": all_met,
        "window_started_at": start_utc,
        "window_configured": window_met,
        "real_days_elapsed": real_days,
        "main_days_fact_unverified": main_days_fact_unverified,
        "closed_logical_trades_total_observed": closed_logical_trades_total_observed,
        "thresholds": {
            "min_real_days": PAPER_MIN_REAL_DAYS,
            "min_main_trading_days": PAPER_MIN_MAIN_TRADING_DAYS,
            "min_closed_logical_trades": PAPER_MIN_CLOSED_LOGICAL_TRADES,
            "max_unresolved_reconcile_incidents": PAPER_MAX_UNRESOLVED_RECONCILE,
            "tca_threshold_configured": tca_threshold_configured,
        },
        "criteria": criteria,
        "historical_replay_excluded": True,
        "note": (
            "Статус CODE_READY_WAITING_LIVE_TIME не ускоряется историческим replay/backtest. "
            "Даже ELIGIBLE_FOR_HUMAN_REVIEW не открывает live и требует разбора человеком."
        ),
    }
