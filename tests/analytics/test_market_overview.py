from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from moex_agent.analytics.market import MarketBarInput, build_market_series
from moex_agent.analytics.overview import (
    compute_paper_criterion,
    compute_unit_nav_snapshot,
    summarize_cash_ledger,
)
from moex_agent.analytics.trades import RegistryDataError
from moex_agent.strategies.features import TotalReturnAdjustment

T0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
AS_OF = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def _bar(
    idx: int,
    *,
    close: str = "100",
    day_offset: int = 0,
    available_ts: datetime | None = None,
    end_ts: datetime | None = None,
    is_stale: bool = False,
    source: str = "test-src",
) -> MarketBarInput:
    start = T0 + timedelta(days=day_offset, minutes=idx)
    end = end_ts if end_ts is not None else start + timedelta(minutes=1)
    start = end - timedelta(minutes=1)
    c = Decimal(close)
    return MarketBarInput(
        instrument_uid="uid-a",
        timeframe="1m",
        ticker="SBER",
        class_code="TQBR",
        start_ts=start,
        end_ts=end,
        available_ts=available_ts if available_ts is not None else end,
        open=c - Decimal("0.1"),
        high=c + Decimal("0.3"),
        low=c - Decimal("0.4"),
        close=c,
        volume_lots=5,
        is_stale=is_stale,
        source=source,
    )


def test_market_series_total_return_factors_alignment_and_warmup() -> None:
    from moex_agent.core.time import MSK

    bars = [_bar(i, close=str(100 + (i % 10)), day_offset=0) for i in range(110)] + [
        _bar(i, close=str(100 + (i % 10)), day_offset=1) for i in range(110, 160)
    ]
    adj = [
        TotalReturnAdjustment(
            ex_date=date(2026, 12, 16),
            factor=Decimal("2"),
            available_ts=T0 - timedelta(days=1),
        )
    ]
    res = build_market_series(bars, adj, as_of=AS_OF, series_limit=100)
    assert res["count"] == 100 and res["warmup_bars_used"] == 60
    items = res["items"]
    assert items[0]["sma_trend_50"] is not None and items[0]["sma_exit_20"] is not None
    assert items[0]["atr_14"] is not None
    assert res["indicator_series_kind"] == "TOTAL_RETURN"
    assert res["indicator_params"] == {
        "trend_sma_window": 50,
        "exit_sma_window": 20,
        "atr_period": 14,
    }
    assert res["has_price_adjustments_in_window"] is True

    for p in items:
        assert p["tr_close"] == p["raw_close"] * p["tr_factor"]
        assert p["tr_high"] == p["raw_high"] * p["tr_factor"]
        assert p["tr_low"] == p["raw_low"] * p["tr_factor"]
        assert p["tr_open"] == p["raw_open"] * p["tr_factor"]
        bar_msk_date = p["start_ts"].astimezone(MSK).date()
        expected_factor = Decimal("2") if bar_msk_date < date(2026, 12, 16) else Decimal("1")
        assert p["tr_factor"] == expected_factor

    factors = [p["tr_factor"] for p in items]
    assert Decimal("2") in factors and Decimal("1") in factors


def test_market_series_pit_filters_future_bars_and_keeps_stale_visible() -> None:
    bars = [
        _bar(0, close="100"),
        _bar(1, close="101", is_stale=True),
        _bar(
            2,
            close="102",
            available_ts=AS_OF + timedelta(seconds=1),
            end_ts=AS_OF - timedelta(seconds=30),
        ),
        _bar(3, close="103", end_ts=AS_OF + timedelta(minutes=5)),
    ]
    res = build_market_series(bars, [], as_of=AS_OF, series_limit=50)
    assert res["count"] == 2
    assert [p["raw_close"] for p in res["items"]] == [Decimal("100"), Decimal("101")]
    assert res["stale_bars_count"] == 1 and res["items"][1]["is_stale"] is True


def test_market_series_empty_and_invalid_rows_fail_closed() -> None:
    empty = build_market_series([], [], as_of=AS_OF, series_limit=10)
    assert empty["count"] == 0 and empty["items"] == [] and empty["warmup_bars_used"] == 0

    short = build_market_series([_bar(i) for i in range(5)], [], as_of=AS_OF, series_limit=100)
    assert short["count"] == 5 and short["warmup_bars_used"] == 0
    assert all(p["sma_trend_50"] is None for p in short["items"])

    b1 = _bar(0, close="100")
    with pytest.raises(RegistryDataError) as dup:
        build_market_series(
            [b1, b1.model_copy(update={"close": Decimal("101")})], [], as_of=AS_OF, series_limit=10
        )
    assert dup.value.code == "DUPLICATE_BAR_START_TS"

    bad_ohlc = MarketBarInput(
        instrument_uid="uid-a",
        timeframe="1m",
        ticker="SBER",
        class_code="TQBR",
        start_ts=T0,
        end_ts=T0 + timedelta(minutes=1),
        available_ts=T0 + timedelta(minutes=1),
        open=Decimal("100"),
        high=Decimal("99"),
        low=Decimal("98"),
        close=Decimal("100"),
        volume_lots=1,
        is_stale=False,
        source="test",
    )
    with pytest.raises(RegistryDataError) as bad:
        build_market_series([bad_ohlc], [], as_of=AS_OF, series_limit=10)
    assert bad.value.code == "BAR_ROW_INVALID"

    with pytest.raises(ValueError, match="series_limit"):
        build_market_series([b1], [], as_of=AS_OF, series_limit=0)

    # Bar with available_ts earlier than end_ts violates BarEvent schema.
    bad_ts = MarketBarInput(
        instrument_uid="uid-a",
        timeframe="1m",
        ticker="SBER",
        class_code="TQBR",
        start_ts=T0,
        end_ts=T0 + timedelta(minutes=5),
        available_ts=T0 + timedelta(minutes=1),
        open=Decimal("100"),
        high=Decimal("101"),
        low=Decimal("99"),
        close=Decimal("100"),
        volume_lots=1,
        is_stale=False,
        source="test",
    )
    with pytest.raises(RegistryDataError) as bad_avail:
        build_market_series([bad_ts], [], as_of=AS_OF, series_limit=10)
    assert bad_avail.value.code == "BAR_ROW_INVALID"


def test_cash_ledger_breakdown_separates_external_flows_and_reconciles() -> None:
    rows = [
        ("CASH_DEPOSIT", Decimal("100000"), 1),
        ("TRADE_PRINCIPAL", Decimal("-850"), 4),
        ("COMMISSION", Decimal("-5"), 4),
        ("DIVIDEND", Decimal("120"), 1),
    ]
    s = summarize_cash_ledger(rows, settled_cash_rub=Decimal("99111"))
    assert s["external_deposits_rub"] == Decimal("100000")
    assert s["external_withdrawals_abs_rub"] == Decimal("0")
    assert s["external_flows_net_rub"] == Decimal("100000")
    assert s["non_external_cash_rub"] == Decimal("-735")
    assert s["cash_ledger_total_rub"] == Decimal("99265")
    assert s["settled_cash_rub"] == Decimal("99111")
    assert s["cash_identity_reconciles"] is True
    assert s["non_external_breakdown"]["trade_principal_net_rub"] == Decimal("-850")
    assert s["non_external_breakdown"]["commission_rub"] == Decimal("-5")
    assert s["non_external_breakdown"]["dividend_coupon_net_rub"] == Decimal("120")

    rows2 = [
        *rows,
        ("CASH_WITHDRAWAL", Decimal("-20000"), 1),
        ("TAX", Decimal("-13"), 1),
        ("RUSFAR_YIELD", Decimal("7"), 1),
    ]
    s2 = summarize_cash_ledger(rows2, settled_cash_rub=Decimal("1"))
    assert s2["external_withdrawals_signed_rub"] == Decimal("-20000")
    assert s2["external_withdrawals_abs_rub"] == Decimal("20000")
    assert s2["external_flows_net_rub"] == Decimal("80000")
    assert s2["non_external_cash_rub"] == Decimal("-741")
    assert s2["non_external_breakdown"]["other_non_external_net_rub"] == Decimal("7")
    assert s2["cash_identity_reconciles"] is True


def test_unit_nav_snapshot_exact_only_for_single_initial_flow() -> None:
    ok = compute_unit_nav_snapshot(
        nav_rub=Decimal("105000"), external_flow_amounts=[Decimal("100000")]
    )
    assert ok["unit_nav"] == Decimal("1.05") and ok["unit_nav_is_exact"] is True

    multi = compute_unit_nav_snapshot(
        nav_rub=Decimal("105000"), external_flow_amounts=[Decimal("100000"), Decimal("-5000")]
    )
    assert multi["unit_nav"] is None and multi["unit_nav_is_exact"] is False
    assert multi["unit_nav_basis"] == "MULTIPLE_EXTERNAL_FLOWS_REQUIRE_FLOW_TIME_NAV_MARKS"

    none_nav = compute_unit_nav_snapshot(nav_rub=None, external_flow_amounts=[Decimal("100000")])
    assert none_nav["unit_nav"] is None and none_nav["unit_nav_basis"] == "NAV_INCOMPLETE_MARKS"

    no_flows = compute_unit_nav_snapshot(nav_rub=Decimal("5000"), external_flow_amounts=[])
    assert no_flows["unit_nav"] is None and no_flows["unit_nav_basis"] == "NO_EXTERNAL_FLOWS"


def test_paper_criterion_status_logic_and_thresholds() -> None:
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    default = compute_paper_criterion(
        now=now,
        trading_env="paper",
        window_started_at=None,
        main_trading_days_in_window=None,
        main_days_fact_unverified=None,
        closed_logical_trades_in_window=None,
        closed_logical_trades_total_observed=5,
        unresolved_reconcile_incidents=0,
    )
    assert default["status"] == "CODE_READY_WAITING_LIVE_TIME"
    assert default["all_criteria_met"] is False and default["window_configured"] is False
    assert default["real_days_elapsed"] is None

    full_kwargs: dict[str, Any] = {
        "now": now,
        "trading_env": "paper",
        "window_started_at": now - timedelta(days=30),
        "main_trading_days_in_window": 22,
        "main_days_fact_unverified": 0,
        "closed_logical_trades_in_window": 31,
        "closed_logical_trades_total_observed": 35,
        "unresolved_reconcile_incidents": 0,
    }
    tca_off = compute_paper_criterion(**full_kwargs, tca_threshold_configured=False)
    assert tca_off["status"] == "CODE_READY_WAITING_LIVE_TIME"
    tca_criterion = next(c for c in tca_off["criteria"] if c["code"] == "TCA_WITHIN_THRESHOLD")
    assert tca_criterion["met"] is False and tca_criterion["note"] == "TCA_THRESHOLD_NOT_CONFIGURED"
    assert tca_off["real_days_elapsed"] is not None and tca_off["real_days_elapsed"] >= Decimal(
        "30"
    )

    all_ok = compute_paper_criterion(
        **full_kwargs, tca_threshold_configured=True, tca_within_threshold=True
    )
    assert all_ok["status"] == "ELIGIBLE_FOR_HUMAN_REVIEW" and all_ok["all_criteria_met"] is True

    sandbox = compute_paper_criterion(
        **{**full_kwargs, "trading_env": "sandbox"},
        tca_threshold_configured=True,
        tca_within_threshold=True,
    )
    assert sandbox["status"] == "CODE_READY_WAITING_LIVE_TIME"

    open_incident = compute_paper_criterion(
        **{**full_kwargs, "unresolved_reconcile_incidents": 1},
        tca_threshold_configured=True,
        tca_within_threshold=True,
    )
    assert open_incident["status"] == "CODE_READY_WAITING_LIVE_TIME"

    with pytest.raises(ValueError, match="timezone-aware"):
        compute_paper_criterion(
            **{**full_kwargs, "window_started_at": datetime(2026, 11, 25, 12, 0)}
        )
