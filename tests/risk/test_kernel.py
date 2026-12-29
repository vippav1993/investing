from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from moex_agent.core.enums import AssetType, AutonomyLevel, KillSwitchMode, PositionEffect
from moex_agent.core.messages import QuoteEvent
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.risk.kernel import (
    InstrumentRiskSpec,
    PortfolioRiskState,
    PreTradeContext,
    RiskKernel,
    build_order_intent,
    evaluate_nav_kill_switch,
    measure_pre_trade_latency,
)
from moex_agent.risk.kill_switch import KillSwitchSnapshot, apply_kill_switch_trigger
from moex_agent.risk.limits import default_risk_limits

T0 = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


def make_signal(direction: Direction = Direction.LONG, **kw: object) -> Signal:
    data: dict[str, object] = {
        "signal_id": UUID(int=42),
        "strategy_id": "baseline_pullback_trend_v1",
        "code_version": "0123456789abcdef",
        "source": SignalSource.QUANT_RULE,
        "instrument_uid": "uid-1",
        "ticker": "SBER",
        "class_code": "TQBR",
        "direction": direction,
        "horizon_seconds": 5 * 86400,
        "generated_at": T0 - timedelta(seconds=10),
        "data_asof": T0 - timedelta(seconds=20),
        "valid_until": T0 + timedelta(minutes=20),
        "ref_price": Decimal("100"),
        "max_entry_price": Decimal("101") if direction == Direction.LONG else None,
        "min_entry_price": Decimal("99") if direction == Direction.SHORT else None,
        "risk_budget_rub": Decimal("1000"),
        "invalidation_price": Decimal("95"),
    }
    data.update(kw)
    return Signal(**data)


def quote(**kw: object) -> QuoteEvent:
    data: dict[str, object] = {
        "instrument_uid": "uid-1",
        "ticker": "SBER",
        "class_code": "TQBR",
        "bid_price": Decimal("99.95"),
        "ask_price": Decimal("100.00"),
        "bid_lots": 1000,
        "ask_lots": 1000,
        "trading_status": "SECURITY_TRADING_STATUS_NORMAL_TRADING",
        "session_profile": "main",
        "orderbook_consistent": True,
        "recv_ts": T0,
        "mono_ns": 10_000_000_000,
        "stream_id": "quotes",
        "trace_id": "risk-kernel-test",
    }
    data.update(kw)
    return QuoteEvent(**data)


def portfolio(**kw: object) -> PortfolioRiskState:
    data: dict[str, object] = {
        "nav_rub": Decimal("100000"),
        "unit_nav": Decimal("1"),
        "high_watermark_unit_nav": Decimal("1"),
        "day_start_unit_nav": Decimal("1"),
        "settled_cash_rub": Decimal("100000"),
        "active_reservation_rub": Decimal("0"),
        "gross_exposure_rub": Decimal("0"),
        "kill_switch": KillSwitchSnapshot.initial_normal(T0),
        "reconcile_clean": True,
    }
    data.update(kw)
    return PortfolioRiskState(**data)


def context(**kw: object) -> PreTradeContext:
    data: dict[str, object] = {
        "portfolio": portfolio(),
        "instrument": InstrumentRiskSpec(
            instrument_uid="uid-1",
            sector="banks",
            lot_size=1,
            tick=Decimal("0.01"),
        ),
        "quote": quote(),
        "now": T0,
        "monotonic_ns": 10_000_100_000,
        "session_volume_lots_available": Decimal("10000"),
        "autonomy": AutonomyLevel.L2,
    }
    data.update(kw)
    return PreTradeContext(**data)


def test_approval_sizing_l1_and_intent_determinism() -> None:
    kernel = RiskKernel(default_risk_limits())
    signal = make_signal()
    decision = kernel.check_pre_trade(signal, context())
    assert decision.approved and decision.qty_lots >= 1
    assert decision.limit_price is not None and decision.limit_price <= Decimal("101")
    intent1 = build_order_intent(
        signal, decision, account_id="ACC", asset_type=AssetType.EQUITY, position_lots=0
    )
    intent2 = build_order_intent(
        signal, decision, account_id="ACC", asset_type=AssetType.EQUITY, position_lots=0
    )
    assert intent1 == intent2
    l1 = kernel.check_pre_trade(signal, context(autonomy=AutonomyLevel.L1))
    assert not l1.approved and l1.rule_codes == ["L1_SIGNALS_ONLY"]
    assert l1.qty_lots == 0 and l1.limit_price is None


def test_market_time_reconcile_and_price_guards() -> None:
    kernel = RiskKernel(default_risk_limits())
    signal = make_signal()
    cases = [
        (context(quote=None), "QUOTE_MISSING"),
        (context(quote=quote(orderbook_consistent=False)), "ORDERBOOK_INCONSISTENT"),
        (context(quote=quote(session_profile="evening")), "SESSION_NOT_ENABLED"),
        (context(quote=quote(trading_status="DISCRETE_AUCTION")), "TRADING_STATUS_NOT_NORMAL"),
        (context(quote=quote(venue="DEALER")), "DEALER_VENUE_DISABLED"),
        (context(monotonic_ns=20_000_000_000), "QUOTE_STALE"),
        (context(portfolio=portfolio(reconcile_clean=False)), "RECONCILE_NOT_READY"),
        (context(portfolio=portfolio(ntp_offset_ms=500)), "NTP_OFFSET_EXCEEDED"),
        (context(now=T0 + timedelta(minutes=21)), "SIGNAL_EXPIRED"),
    ]
    for ctx, code in cases:
        decision = kernel.check_pre_trade(signal, ctx)
        assert not decision.approved and code in decision.rule_codes
    spread = kernel.check_pre_trade(
        signal, context(quote=quote(bid_price=Decimal("90"), ask_price=Decimal("100")))
    )
    assert "SPREAD_ABOVE_MAX" in spread.rule_codes


def test_close_rules_kill_switch_and_nav_triggers() -> None:
    limits = default_risk_limits()
    kernel = RiskKernel(limits)
    flat = make_signal(Direction.FLAT, max_entry_price=None, ref_price=Decimal("100"))
    assert "NO_POSITION_TO_CLOSE" in kernel.check_pre_trade(flat, context()).rule_codes
    close = kernel.check_pre_trade(
        flat,
        context(portfolio=portfolio(positions_lots={"uid-1": 10}, pending_close_lots={"uid-1": 4})),
    )
    assert close.approved and close.position_effect == PositionEffect.CLOSE and close.qty_lots == 6
    ks = apply_kill_switch_trigger(
        KillSwitchSnapshot.initial_normal(T0), trigger_code="TECH_MARKET_DATA_STALE", occurred_at=T0
    )
    open_during_halt = kernel.check_pre_trade(
        make_signal(), context(portfolio=portfolio(kill_switch=ks))
    )
    assert (
        not open_during_halt.approved and "KILL_SWITCH_BLOCKS_ORDER" in open_during_halt.rule_codes
    )
    close_during_halt = kernel.check_pre_trade(
        flat, context(portfolio=portfolio(kill_switch=ks, positions_lots={"uid-1": 10}))
    )
    assert close_during_halt.approved

    dd_state = portfolio(unit_nav=Decimal("0.92"), day_start_unit_nav=Decimal("0.93"))
    dd_ks = evaluate_nav_kill_switch(
        KillSwitchSnapshot.initial_normal(T0), dd_state, limits, occurred_at=T0
    )
    assert dd_ks.mode == KillSwitchMode.HALT_NEW and dd_ks.trigger_code == "RISK_DD_WARN"
    severe = portfolio(unit_nav=Decimal("0.89"))
    severe_ks = evaluate_nav_kill_switch(
        KillSwitchSnapshot.initial_normal(T0), severe, limits, occurred_at=T0
    )
    assert severe_ks.mode == KillSwitchMode.CANCEL_ONLY and severe_ks.trigger_code == "RISK_DD_KILL"


@given(
    nav=st.integers(min_value=50_000, max_value=100_000_000),
    cash=st.integers(min_value=0, max_value=100_000_000),
    budget=st.integers(min_value=100, max_value=1_000_000),
    stop=st.integers(min_value=50, max_value=99),
)
@settings(derandomize=True, deadline=None)
def test_size_never_breaks_notional_ticker_cash_or_gross_caps(
    nav: int, cash: int, budget: int, stop: int
) -> None:
    cash_capped = min(cash, nav * 10)
    state = portfolio(nav_rub=Decimal(nav), settled_cash_rub=Decimal(cash_capped))
    signal = make_signal(
        risk_budget_rub=Decimal(budget),
        invalidation_price=Decimal(stop),
        max_entry_price=Decimal("101"),
    )
    decision = RiskKernel(default_risk_limits()).check_pre_trade(signal, context(portfolio=state))
    assert decision.qty_lots >= 0
    if decision.approved and decision.limit_price is not None:
        notional = decision.limit_price * decision.qty_lots
        assert notional <= Decimal(nav) * Decimal("0.05")
        assert notional <= Decimal(nav) * Decimal("0.10")
        assert notional * Decimal("1.003") <= Decimal(cash_capped) - Decimal(nav) * Decimal("0.20")


def test_short_and_benchmark_guards() -> None:
    kernel = RiskKernel(default_risk_limits())
    short = kernel.check_pre_trade(make_signal(Direction.SHORT), context())
    assert not short.approved and "SHORT_DISABLED" in short.rule_codes
    stats = measure_pre_trade_latency(kernel, make_signal(), context(), samples=2000, warmup=100)
    assert stats.samples == 2000 and stats.p99_ms <= Decimal("5")
    rejected = kernel.check_pre_trade(make_signal(), context(autonomy=AutonomyLevel.L1))
    with pytest.raises(ValueError):
        build_order_intent(
            make_signal(),
            rejected,
            account_id="ACC",
            asset_type=AssetType.EQUITY,
            position_lots=0,
        )


def test_close_never_blocked_by_dirty_reconcile_halt_or_off_main_session() -> None:
    kernel = RiskKernel(default_risk_limits())
    ks = apply_kill_switch_trigger(
        KillSwitchSnapshot.initial_normal(T0),
        trigger_code="TECH_RECONCILE_MISMATCH",
        occurred_at=T0 - timedelta(minutes=30),
    )

    # Long close during dirty reconcile + HALT_NEW + evening session + wide spread -> approved SELL CLOSE
    flat_long = make_signal(
        Direction.FLAT,
        ref_price=Decimal("120"),
        max_entry_price=None,
        min_entry_price=None,
    )
    ctx_long_close = context(
        portfolio=portfolio(
            positions_lots={"uid-1": 10},
            reconcile_clean=False,
            kill_switch=ks,
        ),
        quote=quote(
            session_profile="evening",
            bid_price=Decimal("95"),
            ask_price=Decimal("99"),
        ),
    )
    d_long = kernel.check_pre_trade(flat_long, ctx_long_close)
    assert d_long.approved and d_long.position_effect == PositionEffect.CLOSE
    assert d_long.limit_price is not None and d_long.qty_lots == 10

    # Short cover close (position_lots=-10, direction FLAT -> BUY CLOSE) during dirty reconcile
    d_short_cover = kernel.check_pre_trade(
        flat_long,
        context(
            portfolio=portfolio(
                positions_lots={"uid-1": -10},
                reconcile_clean=False,
                kill_switch=ks,
            ),
            quote=quote(session_profile="evening"),
        ),
    )
    assert d_short_cover.approved and d_short_cover.position_effect == PositionEffect.CLOSE
    assert d_short_cover.qty_lots == 10

    # OPEN is still blocked by dirty reconcile and non-main session (policy preserved for entries)
    d_open_dirty = kernel.check_pre_trade(
        make_signal(Direction.LONG),
        context(portfolio=portfolio(reconcile_clean=False)),
    )
    assert not d_open_dirty.approved and "RECONCILE_NOT_READY" in d_open_dirty.rule_codes
    d_open_evening = kernel.check_pre_trade(
        make_signal(Direction.LONG),
        context(quote=quote(session_profile="evening")),
    )
    assert not d_open_evening.approved and "SESSION_NOT_ENABLED" in d_open_evening.rule_codes

    # CLOSE still refuses genuinely broken market data (stale quote or non-normal trading status)
    d_stale_close = kernel.check_pre_trade(
        flat_long,
        context(
            portfolio=portfolio(positions_lots={"uid-1": 10}, reconcile_clean=False),
            quote=quote(
                session_profile="evening",
                mono_ns=1_000_000_000,
            ),
        ),
    )
    assert not d_stale_close.approved and "QUOTE_STALE" in d_stale_close.rule_codes
