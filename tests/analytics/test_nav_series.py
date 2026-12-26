from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from moex_agent.analytics.nav_series import (
    CashLedgerFlowItem,
    NavSeriesError,
    PositionDeltaItem,
    PriceBarMarkItem,
    build_unitized_nav_series,
    max_drawdown_magnitude,
    sharpe_from_returns,
)
from moex_agent.backtest.metrics import max_drawdown as bt_max_drawdown
from moex_agent.backtest.metrics import sharpe_ratio as bt_sharpe_ratio

D = Decimal


def t_at(day: int, hour: int = 12) -> datetime:
    return datetime(2025, 1, day, hour, 0, tzinfo=UTC)


def cash(eid_seq: int, etype: str, amount: str, day: int, hour: int = 12) -> CashLedgerFlowItem:
    return CashLedgerFlowItem(
        entry_type=etype,
        amount_rub=D(amount),
        effective_ts=t_at(day, hour),
        ingest_seq=eid_seq,
    )


def pos(lots_delta: int, day: int, hour: int = 9, lot_size: int = 10) -> PositionDeltaItem:
    return PositionDeltaItem(
        instrument_uid="U1",
        qty_lots_delta=lots_delta,
        lot_size_at_trade=lot_size,
        trade_ts=t_at(day, hour),
        entry_type="TRADE",
    )


def bar(
    day: int,
    close: str,
    *,
    hour: int = 18,
    avail_day: int | None = None,
    avail_hour: int | None = None,
) -> PriceBarMarkItem:
    return PriceBarMarkItem(
        instrument_uid="U1",
        end_ts=t_at(day, hour),
        available_ts=t_at(
            avail_day if avail_day is not None else day,
            avail_hour if avail_hour is not None else hour + 1,
        ),
        close=D(close),
    )


def test_unitized_nav_exact_with_multiple_external_flows_and_metrics_parity() -> None:
    days = [date(2025, 1, i) for i in range(1, 26)]
    cash_items = [
        cash(1, "CASH_DEPOSIT", "1000000", 1, 8),
        cash(2, "TRADE_PRINCIPAL", "-500000", 1, 9),
        # External deposit of 220 000 on day 3 midday and withdrawal of 110 000 on day 5 morning.
        cash(3, "CASH_DEPOSIT", "220000", 3, 12),
        cash(4, "CASH_WITHDRAWAL", "-110000", 5, 9),
    ]
    positions = [pos(1000, 1, 9, lot_size=10)]  # 10 000 shares
    bars = [bar(d.day, "50" if d.day == 1 else "60") for d in days[:2]]
    bars.append(bar(3, "55"))
    for d in range(4, 26):
        bars.append(bar(d, "55" if d == 4 else "66"))

    # Add consistent principal cash for buy (already -500 000 -> cash 500 000; after +220 000 = 720 000; after -110 000 = 610 000).
    res = build_unitized_nav_series(
        valuation_dates=days,
        cash_items=cash_items,
        position_items=positions,
        bars=bars,
        as_of=t_at(25, 20),
        risk_free_rate_annual=D("0.12"),
        min_span_days_for_maxdd=7,
        min_returns_for_sharpe=5,
    )
    assert res.series_complete is True
    assert res.valuation_dates_count == 25 and res.complete_points_count == 25
    assert res.maxdd_reason is None and res.maxdd_unit_nav is not None
    assert res.sharpe_unit_nav is not None and res.sharpe_reason is None
    assert res.sharpe_unit_nav_periodic is not None

    p1 = res.points[0].unit_nav
    p2 = res.points[1].unit_nav
    p3 = res.points[2].unit_nav
    assert p1 is not None and abs(p1 - D("1")) < D("1e-20")
    assert p2 is not None and abs(p2 - D("1.1")) < D("1e-20")
    # On day 3 flow at midday price 60: units grow 1.0M -> 1.2M; EOD price 55 -> NAV = 720k + 550k = 1.27M.
    assert p3 is not None and abs(p3 - D("1270000") / D("1200000")) < D("1e-20")

    # Cross-check maxDD formula parity with backtest.metrics.max_drawdown.
    uvals = [p.unit_nav for p in res.points if p.unit_nav is not None]
    assert abs(max_drawdown_magnitude(uvals) - bt_max_drawdown(uvals)) < D("1e-25")
    assert abs(res.maxdd_unit_nav - max_drawdown_magnitude(uvals)) < D("1e-25")
    assert res.maxdd_unit_nav > D("0")


def test_unitized_nav_withdrawal_does_not_change_unit_price() -> None:
    days = [date(2025, 1, 1), date(2025, 1, 2), date(2025, 1, 3)]
    cash_items = [
        cash(1, "CASH_DEPOSIT", "100000", 1, 8),
        cash(2, "CASH_WITHDRAWAL", "-40000", 2, 12),
    ]
    bars = [bar(1, "100"), bar(2, "100"), bar(3, "100")]
    res = build_unitized_nav_series(
        valuation_dates=days,
        cash_items=cash_items,
        position_items=[],
        bars=bars,
        as_of=t_at(3, 20),
    )
    units = [p.units for p in res.points]
    assert units[0] == D("100000")
    assert abs(units[1] - D("60000")) < D("1e-20")
    assert all(p.unit_nav is not None and abs(p.unit_nav - D("1")) < D("1e-20") for p in res.points)


def test_pit_never_uses_future_available_bar_and_fail_closed_on_missing_mark() -> None:
    days = [
        date(2025, 1, 1),
        date(2025, 1, 2),
        date(2025, 1, 3),
        date(2025, 1, 4),
        date(2025, 1, 5),
        date(2025, 1, 6),
        date(2025, 1, 7),
        date(2025, 1, 8),
        date(2025, 1, 9),
        date(2025, 1, 10),
    ]
    cash_items = [
        cash(1, "CASH_DEPOSIT", "100000", 1, 8),
        cash(2, "TRADE_PRINCIPAL", "-50000", 1, 9),
    ]
    positions = [pos(10, 1, 9, lot_size=5)]  # 50 shares
    # Bars for days 4..10 have close=2000 (would ~2x unit_nav if leaked!) and become available only on Jan 20.
    # Last-known PIT mark from day 2 (close=1000) IS legitimately known on later days -> used, 2000 never used.
    bars = [bar(1, "1000"), bar(2, "1000")] + [bar(d, "2000", avail_day=20) for d in range(4, 11)]
    res = build_unitized_nav_series(
        valuation_dates=days,
        cash_items=cash_items,
        position_items=positions,
        bars=bars,
        as_of=datetime(2025, 2, 1, 0, 0, tzinfo=UTC),
        max_points_returned=20,
    )
    assert res.series_complete is True
    for p in res.points[1:]:
        assert p.unit_nav is not None and abs(p.unit_nav - D("1")) < D("1e-20")

    # Separate: held position with NO PIT bar available before valuation -> fail-closed incomplete.
    res_missing = build_unitized_nav_series(
        valuation_dates=days[:5],
        cash_items=cash_items,
        position_items=positions,
        bars=[bar(d, "2000", avail_day=20) for d in range(1, 6)],
        as_of=datetime(2025, 2, 1, 0, 0, tzinfo=UTC),
    )
    assert all(not p.complete and p.unit_nav is None for p in res_missing.points)
    assert res_missing.series_complete is False and res_missing.maxdd_unit_nav is None


def test_zero_variance_sharpe_none_and_span_guard() -> None:
    days = [date(2025, 1, i) for i in range(1, 31)]
    cash_items = [cash(1, "CASH_DEPOSIT", "100000", 1, 8)]
    bars = [bar(d.day, "100") for d in days]
    res = build_unitized_nav_series(
        valuation_dates=days,
        cash_items=cash_items,
        position_items=[],
        bars=bars,
        as_of=t_at(30, 20),
        min_span_days_for_maxdd=7,
        min_returns_for_sharpe=20,
    )
    assert res.series_complete is True and res.maxdd_unit_nav == D("0")
    assert res.sharpe_unit_nav is None and res.sharpe_reason == "ZERO_VARIANCE_OR_INVALID_RETURNS"

    short_res = build_unitized_nav_series(
        valuation_dates=days[:3],
        cash_items=cash_items,
        position_items=[],
        bars=bars[:3],
        as_of=t_at(3, 20),
        min_span_days_for_maxdd=7,
    )
    assert short_res.maxdd_unit_nav is None
    assert short_res.maxdd_reason == "NAV_SERIES_SPAN_BELOW_MIN_DAYS"


def test_non_trade_and_lot_size_fail_closed() -> None:
    cash_items = [cash(1, "CASH_DEPOSIT", "1000", 1, 8)]
    with pytest.raises(NavSeriesError) as e1:
        build_unitized_nav_series(
            valuation_dates=[date(2025, 1, 1), date(2025, 1, 2)],
            cash_items=cash_items,
            position_items=[
                PositionDeltaItem(
                    instrument_uid="U1",
                    qty_lots_delta=5,
                    lot_size_at_trade=1,
                    trade_ts=t_at(1, 10),
                    entry_type="SPLIT",
                )
            ],
            bars=[],
            as_of=t_at(2, 20),
        )
    assert e1.value.code == "NON_TRADE_POSITION_POSTINGS_UNSUPPORTED"

    with pytest.raises(NavSeriesError) as e2:
        build_unitized_nav_series(
            valuation_dates=[date(2025, 1, 1), date(2025, 1, 2)],
            cash_items=cash_items,
            position_items=[
                PositionDeltaItem(
                    instrument_uid="U1",
                    qty_lots_delta=5,
                    lot_size_at_trade=None,
                    trade_ts=t_at(1, 10),
                    entry_type="TRADE",
                )
            ],
            bars=[],
            as_of=t_at(2, 20),
        )
    assert e2.value.code == "LOT_SIZE_HISTORY_MISSING"


def test_sharpe_formula_matches_backtest_metrics() -> None:
    rets = [D("0.01"), D("-0.02"), D("0.03"), D("0.005"), D("-0.01")]
    sr_res = sharpe_from_returns(rets, risk_free_per_period=D("0.0001"))
    assert sr_res is not None
    sr, _ = sr_res
    bt_sr = bt_sharpe_ratio(rets, risk_free_per_period=D("0.0001"))
    assert abs(sr - bt_sr) < D("1e-30")
