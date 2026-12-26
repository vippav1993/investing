from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from moex_agent.analytics.outcomes import OutcomeFill, compute_signal_outcome
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.messages import BarEvent
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.strategies.features import TotalReturnAdjustment

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
H_END = T0 + timedelta(hours=1)


def _signal(
    direction: Direction = Direction.LONG, horizon_seconds: int = 3600, ref: str = "100"
) -> Signal:
    return Signal(
        signal_id=uuid4(),
        strategy_id="outcome_test_strategy",
        code_version="0123456789abcdef",
        source=SignalSource.QUANT_RULE,
        instrument_uid="uid-sber",
        ticker="SBER",
        class_code="TQBR",
        direction=direction,
        horizon_seconds=horizon_seconds,
        generated_at=T0,
        data_asof=T0 - timedelta(seconds=5),
        valid_until=T0 + timedelta(hours=3),
        ref_price=Decimal(ref),
        max_entry_price=Decimal("102") if direction == Direction.LONG else None,
        min_entry_price=Decimal("99") if direction == Direction.SHORT else None,
        risk_budget_rub=Decimal("100000"),
    )


def _fill(
    side: str, qty_lots: int, price: str, fee: str, ts: datetime, seq: int, lot_size: int = 10
) -> OutcomeFill:
    return OutcomeFill(
        fill_id=uuid4(),
        order_uuid=uuid4(),
        side=side,  # type: ignore[arg-type]
        qty_lots=qty_lots,
        lot_size=lot_size,
        price=Decimal(price),
        commission_rub=Decimal(fee),
        trade_ts=ts,
        ingest_seq=seq,
    )


def _bar(
    start: datetime,
    end: datetime,
    high: str,
    low: str,
    close: str,
    available: datetime | None = None,
) -> BarEvent:
    return BarEvent(
        trace_id="outcome-test-bar",
        event_ts=start,
        recv_ts=available or end,
        mono_ns=0,
        stream_id="outcome-test",
        instrument_uid="uid-sber",
        ticker="SBER",
        class_code="TQBR",
        timeframe="1m",
        start_ts=start,
        end_ts=end,
        available_ts=available or end,
        open=close,
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal(close),
        volume_lots=10,
        is_stale=False,
    )


def _window_bars() -> list[BarEvent]:
    b1 = _bar(T0, T0 + timedelta(minutes=20), "105", "99", "103")
    b2 = _bar(T0 + timedelta(minutes=20), T0 + timedelta(minutes=40), "108", "101", "105")
    future_end = _bar(T0 + timedelta(minutes=55), T0 + timedelta(minutes=70), "999", "900", "950")
    late_avail = _bar(
        T0 + timedelta(minutes=42),
        T0 + timedelta(minutes=44),
        "500",
        "495",
        "500",
        available=H_END + timedelta(seconds=1),
    )
    return [b2, future_end, late_avail, b1]


def test_executed_closed_roundtrip_exact_cash_pnl_costs_vwap_and_excursions() -> None:
    s = _signal()
    fills = [
        _fill("BUY", 1, "100", "1", T0 + timedelta(minutes=5), 1),
        _fill("SELL", 1, "110", "1", T0 + timedelta(minutes=30), 2),
    ]
    out = compute_signal_outcome(
        signal=s, fills=fills, bars=_window_bars(), adjustments=[], as_of=H_END, timeframe="1m"
    )
    assert out is not None and out.was_executed is True
    assert out.entry_vwap == Decimal("100") and out.exit_vwap == Decimal("110")
    assert out.realized_pnl_rub == Decimal("98") and out.costs_rub == Decimal("2")
    assert out.hypothetical_return_bps is None
    assert out.mfe_bps == Decimal("800") and out.mae_bps == Decimal("-100")
    assert out.horizon_end_ts == H_END and out.computed_at == H_END
    assert out.outcome_id == deterministic_uuid("ledger", f"signal-outcome:{s.signal_id}")


def test_executed_residual_position_marks_to_pit_horizon_close_not_future_bars() -> None:
    s = _signal()
    fills = [
        _fill("BUY", 2, "100", "2", T0 + timedelta(minutes=5), 1),
        _fill("SELL", 1, "104", "1", T0 + timedelta(minutes=30), 2),
    ]
    out = compute_signal_outcome(
        signal=s,
        fills=fills,
        bars=_window_bars(),
        adjustments=[],
        as_of=H_END + timedelta(days=2),
        timeframe="1m",
    )
    assert out is not None and out.was_executed is True
    # Cash net = -2000 - 2 + 1040 - 1 = -963; residual 10 shares at PIT close 105 = 1050 -> 87.
    assert out.realized_pnl_rub == Decimal("87")
    assert (
        out.costs_rub == Decimal("3")
        and out.entry_vwap == Decimal("100")
        and out.exit_vwap == Decimal("105")
    )


def test_non_executed_separates_zero_realized_and_counterfactual_costs_and_direction() -> None:
    s_long = _signal(Direction.LONG)
    out_l = compute_signal_outcome(
        signal=s_long, fills=[], bars=_window_bars(), adjustments=[], as_of=H_END, timeframe="1m"
    )
    assert out_l is not None and out_l.was_executed is False
    assert out_l.realized_pnl_rub == Decimal("0") and out_l.costs_rub == Decimal("0")
    assert out_l.entry_vwap is None and out_l.exit_vwap is None
    assert out_l.hypothetical_return_bps == Decimal("440")  # 500 bps gross - 60 bps cost
    assert out_l.mfe_bps == Decimal("800") and out_l.mae_bps == Decimal("-100")

    out_l_cust = compute_signal_outcome(
        signal=s_long,
        fills=[],
        bars=_window_bars(),
        adjustments=[],
        as_of=H_END,
        timeframe="1m",
        roundtrip_cost_bps=Decimal("10"),
    )
    assert out_l_cust is not None and out_l_cust.hypothetical_return_bps == Decimal("490")

    s_short = _signal(Direction.SHORT)
    out_s = compute_signal_outcome(
        signal=s_short, fills=[], bars=_window_bars(), adjustments=[], as_of=H_END, timeframe="1m"
    )
    assert out_s is not None
    # ref 100 -> exit 105 -> short loses 500 bps, minus 60 cost = -560 bps.
    assert out_s.hypothetical_return_bps == Decimal("-560")
    assert out_s.realized_pnl_rub == Decimal("0")

    s_flat = _signal(Direction.FLAT)
    out_f = compute_signal_outcome(
        signal=s_flat, fills=[], bars=_window_bars(), adjustments=[], as_of=H_END, timeframe="1m"
    )
    assert out_f is not None and out_f.was_executed is False
    assert out_f.realized_pnl_rub == Decimal("0")
    assert out_f.hypothetical_return_bps is None and out_f.mfe_bps is None and out_f.mae_bps is None


def test_readiness_gates_horizon_end_pit_availability_and_timeframe() -> None:
    s = _signal()
    assert (
        compute_signal_outcome(
            signal=s,
            fills=[],
            bars=_window_bars(),
            adjustments=[],
            as_of=H_END - timedelta(seconds=1),
            timeframe="1m",
        )
        is None
    )
    assert (
        compute_signal_outcome(
            signal=s, fills=[], bars=[], adjustments=[], as_of=H_END, timeframe="1m"
        )
        is None
    )
    assert (
        compute_signal_outcome(
            signal=s, fills=[], bars=_window_bars(), adjustments=[], as_of=H_END, timeframe="1d"
        )
        is None
    )

    with pytest.raises(ValueError, match="roundtrip_cost_bps"):
        compute_signal_outcome(
            signal=s,
            fills=[],
            bars=_window_bars(),
            adjustments=[],
            as_of=H_END,
            timeframe="1m",
            roundtrip_cost_bps=Decimal("-1"),
        )
    with pytest.raises(ValueError, match="timeframe"):
        compute_signal_outcome(
            signal=s, fills=[], bars=_window_bars(), adjustments=[], as_of=H_END, timeframe="bad"
        )


def test_corporate_action_factor_neutralizes_split_jump_in_counterfactual() -> None:
    t1 = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
    s = _signal(Direction.LONG, horizon_seconds=90000, ref="200").model_copy(
        update={
            "generated_at": t1,
            "data_asof": t1 - timedelta(seconds=5),
            "valid_until": t1 + timedelta(days=2),
        }
    )
    h_end = t1 + timedelta(seconds=90000)  # 2026-12-01 11:00 UTC
    pre_bar = _bar(t1, t1 + timedelta(minutes=30), "205", "195", "200")
    exit_bar = _bar(
        datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
        datetime(2026, 12, 1, 10, 30, tzinfo=UTC),
        "107",
        "103",
        "105",
    )
    # For a 2-for-1 split pre-ex prices halve: factor 0.5 on 200 gives 100 post-split scale.
    adj = [
        TotalReturnAdjustment(
            ex_date=date(2026, 12, 1),
            factor=Decimal("0.5"),
            available_ts=t1 - timedelta(days=1),
        )
    ]
    out = compute_signal_outcome(
        signal=s,
        fills=[],
        bars=[pre_bar, exit_bar],
        adjustments=adj,
        as_of=h_end,
        timeframe="1m",
        roundtrip_cost_bps=Decimal("0"),
    )
    assert out is not None and out.was_executed is False
    assert out.hypothetical_return_bps == Decimal(
        "500"
    )  # 200 raw before split = 100 after split -> 105 (+5%)


def test_benchmark_prices_optional_produce_exact_bps() -> None:
    s = _signal()
    out = compute_signal_outcome(
        signal=s,
        fills=[],
        bars=_window_bars(),
        adjustments=[],
        as_of=H_END,
        timeframe="1m",
        benchmark_prices=(Decimal("200"), Decimal("202")),
    )
    assert out is not None and out.benchmark_mcftr_return_bps == Decimal("100")
    out_default = compute_signal_outcome(
        signal=s, fills=[], bars=_window_bars(), adjustments=[], as_of=H_END, timeframe="1m"
    )
    assert out_default is not None and out_default.benchmark_mcftr_return_bps is None
