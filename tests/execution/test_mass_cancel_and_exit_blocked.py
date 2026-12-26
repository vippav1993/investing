from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from moex_agent.core.enums import KillSwitchMode, OrderSide, OrderStatus
from moex_agent.core.messages import OrderEvent
from moex_agent.core.time import VirtualClock
from moex_agent.execution.exit_blocked import (
    ExitBlockedRetryController,
    ExitMarketState,
    evaluate_exit_market,
)
from moex_agent.execution.mass_cancel import (
    MassCancelCoordinator,
    OrderToCancel,
    TokenBucket,
)
from moex_agent.risk.limits import default_risk_limits

T0 = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)


def _ev(order_id, account_id: str, dst: OrderStatus) -> OrderEvent:
    return OrderEvent(
        event_id=uuid4(),
        trace_id="mass-cancel-test",
        order_uuid=order_id,
        intent_id=uuid4(),
        idempotency_key=uuid4(),
        from_status=OrderStatus.ACKED,
        to_status=dst,
        account_id=account_id,
        event_ts=T0,
        recv_ts=T0,
        mono_ns=0,
        stream_id="test",
    )


def test_token_bucket_monotonic_refill_and_backwards_clock() -> None:
    tb = TokenBucket(rate_per_minute=Decimal("60"), burst=3)  # 1 token/sec, burst 3
    assert tb.try_acquire(1_000_000_000, 3) is True
    assert tb.try_acquire(1_000_000_000, 1) is False  # burst exhausted
    # Backwards monotonic jump does not mint tokens.
    assert tb.try_acquire(500_000_000, 1) is False
    # Advance 2 seconds from last_mono (stays 1_000_000_000 due to monotonic clamp) -> 2 tokens refilled.
    assert tb.try_acquire(3_000_000_000, 2) is True
    assert tb.try_acquire(3_000_000_000, 1) is False


def test_mass_cancel_only_confirms_before_reduce_only() -> None:
    clock = VirtualClock(T0)
    limits = default_risk_limits()

    async def fast_sleep(_: float) -> None:
        clock.advance(timedelta(milliseconds=20))

    # 1. All cancelled cleanly -> REDUCE_ONLY allowed.
    statuses: dict = {}
    cancel_calls: list = []

    async def ok_cancel(account_id: str, order_uuid, exchange_id: str) -> OrderEvent:
        cancel_calls.append(order_uuid)
        statuses[order_uuid] = OrderStatus.CANCELED
        return _ev(order_uuid, account_id, OrderStatus.CANCELED)

    async def confirm(account_id: str, order_uuid):
        return statuses.get(order_uuid, OrderStatus.ACKED)

    c1 = MassCancelCoordinator(
        limits=limits,
        clock=clock,
        cancel_fn=ok_cancel,
        status_confirm_fn=confirm,
        sleep_fn=fast_sleep,
        max_rounds=4,
    )
    uuids = [uuid4(), uuid4(), uuid4()]
    orders = [
        OrderToCancel(order_uuid=u, exchange_order_id=f"ex-{i}", status=OrderStatus.ACKED)
        for i, u in enumerate(uuids)
    ]
    import asyncio

    rep1 = asyncio.run(c1.run_cancel_only(account_id="ACC-1", active_orders=orders))
    assert rep1.can_transition_to_reduce_only is True
    assert rep1.target_kill_switch_mode == KillSwitchMode.REDUCE_ONLY
    assert rep1.reason_code == "ALL_ACTIVE_CANCELLED_CONFIRMED"
    assert set(cancel_calls) == set(uuids)

    # 2. One order stays ACKED (cancel times out, status not confirmed cancelled) -> CANCEL_ONLY, no REDUCE_ONLY.
    clock2 = VirtualClock(T0)
    statuses2 = dict.fromkeys(uuids, OrderStatus.ACKED)

    async def stuck_cancel(account_id: str, order_uuid, exchange_id: str) -> OrderEvent:
        if order_uuid == uuids[-1]:
            raise RuntimeError("timeout on CancelOrder")
        statuses2[order_uuid] = OrderStatus.CANCELED
        return _ev(order_uuid, account_id, OrderStatus.CANCELED)

    async def confirm2(account_id: str, order_uuid):
        return statuses2[order_uuid]

    c2 = MassCancelCoordinator(
        limits=limits,
        clock=clock2,
        cancel_fn=stuck_cancel,
        status_confirm_fn=confirm2,
        sleep_fn=fast_sleep,
        max_rounds=2,
    )
    rep2 = asyncio.run(c2.run_cancel_only(account_id="ACC-1", active_orders=orders))
    assert rep2.can_transition_to_reduce_only is False
    assert rep2.target_kill_switch_mode == KillSwitchMode.CANCEL_ONLY
    assert rep2.remaining_non_terminal_count == 1

    # 3. SUBMISSION_UNKNOWN order is NEVER blindly cancelled via exchange ID and blocks REDUCE_ONLY.
    clock3 = VirtualClock(T0)
    sent_unknown_calls: list = []

    async def should_not_cancel_unknown(
        account_id: str, order_uuid, exchange_id: str
    ) -> OrderEvent:
        sent_unknown_calls.append(order_uuid)
        return _ev(order_uuid, account_id, OrderStatus.CANCELED)

    async def confirm_unknown(account_id: str, order_uuid):
        return OrderStatus.SUBMISSION_UNKNOWN

    c3 = MassCancelCoordinator(
        limits=limits,
        clock=clock3,
        cancel_fn=should_not_cancel_unknown,
        status_confirm_fn=confirm_unknown,
        sleep_fn=fast_sleep,
        max_rounds=2,
    )
    unk = uuid4()
    rep3 = asyncio.run(
        c3.run_cancel_only(
            account_id="ACC-1",
            active_orders=[
                OrderToCancel(
                    order_uuid=unk, exchange_order_id="ex-u", status=OrderStatus.SUBMISSION_UNKNOWN
                )
            ],
        )
    )
    assert sent_unknown_calls == []
    assert rep3.unresolved_submission_unknown_count == 1
    assert rep3.can_transition_to_reduce_only is False
    assert rep3.reason_code == "SUBMISSION_UNKNOWN_UNRESOLVED"


def test_exit_blocked_market_cases() -> None:
    base = ExitMarketState(
        instrument_uid="uid1",
        trading_status_name="SECURITY_TRADING_STATUS_NORMAL_TRADING",
        bid_price=Decimal("99.9"),
        ask_price=Decimal("100.1"),
        limit_up=Decimal("110"),
        limit_down=Decimal("90"),
        limit_order_available=True,
    )
    assert evaluate_exit_market(base, side=OrderSide.SELL).blocked is False
    assert evaluate_exit_market(base, side=OrderSide.BUY).blocked is False

    at_down = base.model_copy(update={"bid_price": Decimal("90"), "limit_down": Decimal("90")})
    a1 = evaluate_exit_market(at_down, side=OrderSide.SELL)
    assert (
        a1.blocked
        and a1.reason_code == "EXIT_BLOCKED_BY_MARKET"
        and a1.sub_reason == "AT_LIMIT_DOWN_BAND"
    )

    at_up = base.model_copy(update={"ask_price": Decimal("110")})
    a2 = evaluate_exit_market(at_up, side=OrderSide.BUY)
    assert a2.blocked and a2.sub_reason == "AT_LIMIT_UP_BAND"

    auc = base.model_copy(update={"trading_status_name": "SECURITY_TRADING_STATUS_CLOSING_AUCTION"})
    a3 = evaluate_exit_market(auc, side=OrderSide.SELL)
    assert a3.blocked and a3.sub_reason == "AUCTION_PERIOD" and a3.retryable

    halt = base.model_copy(
        update={"trading_status_name": "SECURITY_TRADING_STATUS_BREAK_IN_TRADING"}
    )
    a4 = evaluate_exit_market(halt, side=OrderSide.SELL)
    assert a4.blocked and a4.sub_reason == "TRADING_HALT_OR_SESSION_CLOSED"

    dealer = base.model_copy(
        update={"trading_status_name": "SECURITY_TRADING_STATUS_DEALER_NORMAL_TRADING"}
    )
    a5 = evaluate_exit_market(dealer, side=OrderSide.SELL)
    assert a5.blocked and a5.retryable is False and a5.sub_reason == "DEALER_VENUE_FORBIDDEN"

    no_bid = base.model_copy(update={"bid_price": None})
    assert evaluate_exit_market(no_bid, side=OrderSide.SELL).sub_reason == "NO_BID_LIQUIDITY"

    no_lim = base.model_copy(update={"limit_order_available": False})
    assert (
        evaluate_exit_market(no_lim, side=OrderSide.SELL).sub_reason == "LIMIT_ORDERS_NOT_AVAILABLE"
    )


def test_exit_retry_controller_monotonic_throttle_and_escalation() -> None:
    clock = VirtualClock(T0)
    ctl = ExitBlockedRetryController(
        clock=clock,
        initial_backoff_ms=500,
        max_backoff_ms=2000,
        min_interval_ms=500,
        max_wait_seconds=60.0,
        max_attempts_before_escalation=4,
    )
    key = "order-1"
    assert ctl.can_attempt(key) is True
    info1 = ctl.record_blocked(key)
    assert info1["next_backoff_ms"] == 500
    assert ctl.can_attempt(key) is False

    # Wall clock jump +10 hours must NOT bypass monotonic retry throttle.
    clock.jump_wall(timedelta(hours=10))
    assert ctl.can_attempt(key) is False
    clock.advance(timedelta(milliseconds=500))
    assert ctl.can_attempt(key) is True

    ctl.record_blocked(key)
    clock.advance(timedelta(milliseconds=500))  # 2nd backoff is 1000 ms -> still throttled
    assert ctl.can_attempt(key) is False
    clock.advance(timedelta(milliseconds=500))
    assert ctl.can_attempt(key) is True
    ctl.record_blocked(key)  # attempt 3

    clock.advance(timedelta(seconds=2))
    info4 = ctl.record_blocked(key)  # attempt 4 == max_attempts_before_escalation
    assert info4["escalate_to_operator"] is True
    assert info4["escalation_action"] == "HALT_NEW_AND_OPERATOR_ALERT"

    ctl.reset(key)
    assert ctl.can_attempt(key) is True
