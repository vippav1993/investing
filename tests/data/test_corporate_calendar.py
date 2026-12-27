from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from moex_agent.data.corporate_calendar import (
    SessionSettlement,
    SplitEvent,
    build_session_settlement_map,
    compute_dividend_k_factor,
    dividend_three_dates,
    main_sessions_between,
    official_moex_holiday_overrides_2026_2027,
    plan_dividend_price_adjustment,
)


def test_fixr_three_dates_weekend_ds_session_matches_bundle() -> None:
    # Bundle FIXR: R = 2026-12-28 (Mon), last_buy_cal = 2026-12-25 (Fri),
    # ex_cal = 2026-12-26 (Sat DSV D), ex_trade_session_date = 2026-12-28.
    main_dates = {
        date(2026, 12, 21),
        date(2026, 12, 22),
        date(2026, 12, 23),
        date(2026, 12, 24),
        date(2026, 12, 25),
    }
    smap = build_session_settlement_map(
        main_session_dates=main_dates,
        weekend_sessions={date(2026, 12, 26): date(2026, 12, 28)},
        non_settle_dates=set(),
        horizon_after=date(2026, 12, 27),
        horizon_days=10,
    )
    by_rule = dividend_three_dates(date(2026, 12, 28), smap)
    assert by_rule.last_buy_cal == date(2026, 12, 25)
    assert by_rule.ex_cal == date(2026, 12, 26)
    assert by_rule.ex_trade_session_date == date(2026, 12, 28)
    assert by_rule.last_buy_source == "NCC_SETTLEMENT_RULE_T_PLUS_1"

    by_hint = dividend_three_dates(date(2026, 12, 28), smap, last_buy_hint=date(2026, 12, 25))
    assert by_hint.last_buy_cal == date(2026, 12, 25)
    assert by_hint.ex_cal == date(2026, 12, 26)
    assert by_hint.ex_trade_session_date == date(2026, 12, 28)
    assert by_hint.last_buy_source == "TINVEST_BROKER_CALENDAR"


def test_sber_july_2026_saturday_ex_cal_matches_bundle() -> None:
    main_dates = {
        date(2026, 7, 13),
        date(2026, 7, 14),
        date(2026, 7, 15),
        date(2026, 7, 16),
        date(2026, 7, 17),
        date(2026, 7, 20),
        date(2026, 7, 21),
    }
    smap = build_session_settlement_map(
        main_session_dates=main_dates,
        weekend_sessions={
            date(2026, 7, 18): date(2026, 7, 20),
            date(2026, 7, 19): date(2026, 7, 20),
        },
        non_settle_dates=set(),
        horizon_after=date(2026, 7, 20),
        horizon_days=5,
    )
    res = dividend_three_dates(date(2026, 7, 20), smap)
    assert res.last_buy_cal == date(2026, 7, 17)
    assert res.ex_cal == date(2026, 7, 18)
    assert res.ex_trade_session_date == date(2026, 7, 20)


def test_leas_new_year_holiday_ds_session_ex_cal_jan7_matches_bundle() -> None:
    # Bundle LEAS row: R = 2027-01-08 (Friday settlement day), last_buy_cal = 2027-01-06,
    # ex_cal = 2027-01-07 (holiday DSV D, non-settlement), ex_trade_session_date = 2027-01-08.
    main_dates = {date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30)}
    extra_ns, extra_hds, no_ds = official_moex_holiday_overrides_2026_2027()
    smap = build_session_settlement_map(
        main_session_dates=main_dates,
        weekend_sessions={},
        non_settle_dates=set(),
        horizon_after=date(2026, 12, 30),
        horizon_days=20,
        extra_non_settle=extra_ns,
        extra_holiday_ds=extra_hds,
        no_ds_dates=no_ds,
    )
    res = dividend_three_dates(date(2027, 1, 8), smap)
    assert res.last_buy_cal == date(2027, 1, 6)
    assert res.ex_cal == date(2027, 1, 7)
    assert res.ex_trade_session_date == date(2027, 1, 8)


def test_dividend_three_dates_20_day_guard_avoids_far_stale_session() -> None:
    smap = [
        SessionSettlement(date(2026, 5, 18), date(2026, 5, 18), date(2026, 5, 19), True),
        SessionSettlement(date(2026, 8, 10), date(2026, 8, 10), date(2026, 8, 11), True),
    ]
    res = dividend_three_dates(date(2026, 5, 20), smap, last_buy_hint=date(2026, 5, 18))
    # Next known session in map is ~3 months later -> rejected by 20-day sanity guard, not invented.
    assert res.ex_cal is None and res.ex_trade_session_date is None


def test_compute_dividend_k_factor_lkoh_and_presplit_t_and_guard() -> None:
    # LKOH 535 rub before 2026-12-09, C_prev 5813 on 2026-12-08 -> k = 5278 / 5813.
    k_lkoh = compute_dividend_k_factor(
        c_prev_raw=Decimal("5813"),
        c_prev_date=date(2026, 12, 8),
        dividend_current_units=Decimal("535"),
        splits=[],
    )
    assert k_lkoh is not None
    assert abs(Decimal("5813") * k_lkoh - Decimal("5278")) < Decimal("1e-20")

    # T pre-split dividend 3.5 in current units with split 1->10 on 2026-04-17:
    # C_prev_raw = 3014 on 2025-10-03 in OLD units -> current units = 3014 * 0.1 = 301.4, k = 297.9 / 301.4.
    k_t = compute_dividend_k_factor(
        c_prev_raw=Decimal("3014"),
        c_prev_date=date(2025, 10, 3),
        dividend_current_units=Decimal("3.5"),
        splits=[SplitEvent(date(2026, 4, 17), Decimal("1"), Decimal("10"))],
    )
    assert k_t is not None
    assert abs(k_t * Decimal("301.4") - Decimal("297.9")) < Decimal("1e-20")

    # Guard against implausible dividend >= 50% of price or non-positive amounts.
    assert (
        compute_dividend_k_factor(
            c_prev_raw=Decimal("10"),
            c_prev_date=date(2026, 1, 1),
            dividend_current_units=Decimal("6"),
            splits=[],
        )
        is None
    )


def test_plan_dividend_price_adjustment_only_after_observed_main_ex_bar() -> None:
    main_bars = [
        (date(2026, 12, 8), Decimal("5813")),
        (date(2026, 12, 9), Decimal("5310")),
        (date(2026, 12, 10), Decimal("5330")),
    ]
    # Before ex-bar observed (today = 2026-12-08) -> None even though known dividend.
    assert (
        plan_dividend_price_adjustment(
            main_bars_asc=main_bars[:1],
            last_buy_date=date(2026, 12, 8),
            dividend_current_units=Decimal("535"),
            splits=[],
            today_msk=date(2026, 12, 8),
        )
        is None
    )
    # Ex date 2026-12-09 is after today 2026-12-08 -> None.
    assert (
        plan_dividend_price_adjustment(
            main_bars_asc=main_bars,
            last_buy_date=date(2026, 12, 8),
            dividend_current_units=Decimal("535"),
            splits=[],
            today_msk=date(2026, 12, 8),
        )
        is None
    )
    # Once today >= ex date and bar 2026-12-09 is observed -> returns (2026-12-09, k).
    plan = plan_dividend_price_adjustment(
        main_bars_asc=main_bars,
        last_buy_date=date(2026, 12, 8),
        dividend_current_units=Decimal("535"),
        splits=[],
        today_msk=date(2026, 12, 9),
    )
    assert plan is not None
    ex_d, k = plan
    assert ex_d == date(2026, 12, 9)
    # Bars with date < ex_d (2026-12-08 and earlier) get k, bar on 2026-12-09 does not.
    assert ex_d > date(2026, 12, 8)
    assert abs(k * Decimal("5813") - Decimal("5278")) < Decimal("1e-20")


def test_main_sessions_between_counts_only_main_sessions() -> None:
    smap = [
        SessionSettlement(date(2026, 12, 25), date(2026, 12, 25), date(2026, 12, 28), True),
        SessionSettlement(date(2026, 12, 26), date(2026, 12, 28), date(2026, 12, 29), False),
        SessionSettlement(date(2026, 12, 27), date(2026, 12, 28), date(2026, 12, 29), False),
        SessionSettlement(date(2026, 12, 28), date(2026, 12, 28), date(2026, 12, 29), True),
        SessionSettlement(date(2026, 12, 29), date(2026, 12, 29), date(2026, 12, 30), True),
    ]
    # Between today 2026-12-25 and ex_cal 2026-12-28 -> only main session 2026-12-25 is in [25, 28): count 1.
    assert main_sessions_between(smap, date(2026, 12, 25), date(2026, 12, 28)) == 1


def test_split_event_validation() -> None:
    with pytest.raises(ValueError):
        SplitEvent(date(2026, 1, 1), Decimal("0"), Decimal("10"))
