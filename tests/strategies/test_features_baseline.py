from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from moex_agent.core.messages import BarEvent
from moex_agent.core.signal import Direction
from moex_agent.strategies.baseline import (
    BASELINE_HYPOTHESIS,
    BaselineParams,
    BaselineStrategy,
    PositionContext,
)
from moex_agent.strategies.features import (
    TotalReturnAdjustment,
    atr_wilder_series,
    ema_series,
    newey_west_variance_factor,
    pearson_correlation,
    prior_donchian_high,
    prior_donchian_low,
    rma_series,
    rolling_beta,
    rsi_wilder_series,
    rvol,
    sma_series,
    total_return_close_series,
    true_range_series,
    uniqueness_weights,
)

T0 = datetime(2026, 1, 5, 16, 0, tzinfo=UTC)


def bar(index: int, close: str, *, ingest_seq: int | None = None) -> BarEvent:
    price = Decimal(close)
    start = T0 + timedelta(days=index)
    return BarEvent(
        instrument_uid="uid-1",
        ticker="SBER",
        class_code="TQBR",
        timeframe="1d",
        start_ts=start,
        end_ts=start + timedelta(hours=10),
        available_ts=start + timedelta(hours=11),
        open=price,
        high=price + Decimal("2"),
        low=price - Decimal("2"),
        close=price,
        volume_lots=100,
        trace_id=f"trace-{index:08d}",
        recv_ts=start + timedelta(hours=11),
        mono_ns=index * 1_000_000,
        stream_id="bars",
        ingest_seq=ingest_seq if ingest_seq is not None else index + 1,
    )


def test_moving_averages_and_rsi_known_formulas() -> None:
    values = [Decimal(x) for x in (1, 2, 3, 4, 5)]
    assert sma_series(values, 3) == [None, None, Decimal(2), Decimal(3), Decimal(4)]
    ema = ema_series(values, 3)
    assert ema[:2] == [None, None]
    assert ema[2] == Decimal(2)
    assert ema[3] == Decimal("3.0")
    rma = rma_series(values, 3)
    assert rma[2] == Decimal(2)
    assert rma[3] == Decimal("2.666666666666666666666666667")
    assert rsi_wilder_series(values, 2)[-1] == Decimal(100)
    flat = rsi_wilder_series([Decimal(5)] * 6, 2)
    assert flat[-1] == Decimal(50)
    assert rsi_wilder_series(values, 10)[-1] is None


def test_atr_and_donchian_and_rvol_pit() -> None:
    closes = [Decimal(10), Decimal(12), Decimal(11), Decimal(13)]
    highs = [Decimal(11), Decimal(13), Decimal(12), Decimal(14)]
    lows = [Decimal(9), Decimal(10), Decimal(10), Decimal(10)]
    tr = true_range_series(highs, lows, closes)
    assert tr == [Decimal(2), Decimal(3), Decimal(2), Decimal(4)]
    atr = atr_wilder_series(highs, lows, closes, 2)
    assert atr[-1] == Decimal("3.125")
    series = [Decimal(x) for x in (10, 12, 11, 15)]
    assert prior_donchian_high(series, 3, 2) == Decimal(12)
    assert prior_donchian_low(series, 3, 2) == Decimal(11)
    with pytest.raises(ValueError):
        prior_donchian_high(series, 1, 2)
    assert rvol(Decimal(30), [Decimal(10), Decimal(20)]) == Decimal(2)
    with pytest.raises(ValueError, match="zero"):
        rvol(Decimal(1), [Decimal(0)])


def test_correlation_beta_uniqueness_and_newey_west() -> None:
    xs = [Decimal(x) for x in (1, 2, 3, 4)]
    assert pearson_correlation(xs, [x * 2 for x in xs]) == Decimal(1)
    assert rolling_beta(xs, [x / 2 for x in xs]) == Decimal(2)
    with pytest.raises(ValueError):
        pearson_correlation([Decimal(1), Decimal(1)], [Decimal(1), Decimal(2)])
    t = T0
    weights = uniqueness_weights(
        [(t, t + timedelta(seconds=10)), (t + timedelta(seconds=5), t + timedelta(seconds=15))]
    )
    assert weights == [Decimal("0.75"), Decimal("0.75")]
    with pytest.raises(ValueError):
        uniqueness_weights([(t, t)])
    factor = newey_west_variance_factor(
        [Decimal("1"), Decimal("1.1"), Decimal("0.9"), Decimal("1.2"), Decimal("0.8")], 1
    )
    assert factor > 0
    with pytest.raises(ValueError):
        newey_west_variance_factor([Decimal(1), Decimal(1), Decimal(1)], 1)


def test_total_return_adjustment_is_point_in_time() -> None:
    bars = [bar(0, "100"), bar(1, "95"), bar(2, "96")]
    future_div = TotalReturnAdjustment(
        ex_date=(T0 + timedelta(days=1)).date(),
        factor=Decimal("0.95"),
        available_ts=T0 + timedelta(days=1, hours=11),
    )
    at_ex = T0 + timedelta(days=1, hours=12)
    series = total_return_close_series(bars, [future_div], at_ex)
    assert series == [Decimal("95.00"), Decimal("95"), Decimal("96")]
    before_available = total_return_close_series(bars, [future_div], T0 + timedelta(hours=12))
    assert before_available == [Decimal(100), Decimal(95), Decimal(96)]


def test_baseline_signal_and_exit_are_deterministic() -> None:
    bars: list[BarEvent] = []
    price = 100
    for i in range(60):
        if i < 52:
            price += 2
        else:
            price -= 4
        bars.append(bar(i, str(price)))
    now = bars[-1].available_ts
    strategy = BaselineStrategy()
    signal = strategy.evaluate(
        instrument_uid="uid-1",
        ticker="SBER",
        class_code="TQBR",
        bars=bars,
        adjustments=[],
        position=PositionContext(qty_lots=0),
        now=now,
        risk_budget_rub=Decimal("1000"),
        code_version="0123456789abcdef",
    )
    assert signal is not None and signal.direction == Direction.LONG
    assert signal.invalidation_price is not None and signal.invalidation_price < signal.ref_price
    repeat = strategy.evaluate(
        instrument_uid="uid-1",
        ticker="SBER",
        class_code="TQBR",
        bars=bars,
        adjustments=[],
        position=PositionContext(qty_lots=0),
        now=now,
        risk_budget_rub=Decimal("1000"),
        code_version="0123456789abcdef",
    )
    assert repeat == signal
    assert (
        BASELINE_HYPOTHESIS
        in strategy.hypothesis_record(
            code_version="0123456789abcdef", fixed_at=now
        ).hypothesis_statement
    )
    opened = now - timedelta(days=6)
    exit_signal = strategy.evaluate(
        instrument_uid="uid-1",
        ticker="SBER",
        class_code="TQBR",
        bars=bars,
        adjustments=[],
        position=PositionContext(
            qty_lots=1, opened_at=opened, stop_price=Decimal("50"), bars_held=5
        ),
        now=now,
        risk_budget_rub=Decimal("1000"),
        code_version="0123456789abcdef",
    )
    assert exit_signal is not None and exit_signal.direction == Direction.FLAT
    assert "горизонт удержания" in (exit_signal.invalidation_note or "")
    assert signal.invalidation_note is not None
    assert "Основание покупки" in signal.invalidation_note
    assert "RSI(" in signal.invalidation_note
    assert BaselineParams().exit_sma_window < BaselineParams().trend_sma_window


def test_baseline_rejects_bad_inputs_and_short_history() -> None:
    strategy = BaselineStrategy()
    now = T0 + timedelta(days=100)
    assert (
        strategy.evaluate(
            instrument_uid="uid-1",
            ticker="SBER",
            class_code="TQBR",
            bars=[bar(i, "100") for i in range(10)],
            adjustments=[],
            position=PositionContext(qty_lots=0),
            now=now,
            risk_budget_rub=Decimal(10),
            code_version="0123456",
        )
        is None
    )
    with pytest.raises(ValueError):
        strategy.evaluate(
            instrument_uid="uid-1",
            ticker="SBER",
            class_code="TQBR",
            bars=[bar(i, "100") for i in range(60)],
            adjustments=[],
            position=PositionContext(qty_lots=0),
            now=now,
            risk_budget_rub=Decimal(0),
            code_version="0123456",
        )
    with pytest.raises(ValueError):
        PositionContext(qty_lots=1)
    with pytest.raises(ValueError):
        BaselineParams(trend_sma_window=20, exit_sma_window=20)
