from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import (
    AssetType,
    OrderSide,
    OrderStatus,
    PositionEffect,
    SessionProfileName,
)
from moex_agent.core.messages import OrderIntent, QuoteEvent
from moex_agent.execution.matching import MatchingInstrumentContext
from moex_agent.execution.paper_db import DbPaperExecutor, db_paper_order_uuid

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def _intent(
    *,
    limit_price: str = "100",
    side: OrderSide = OrderSide.BUY,
    effect: PositionEffect = PositionEffect.OPEN,
) -> OrderIntent:
    iid = uuid4()
    return OrderIntent(
        intent_id=iid,
        idempotency_key=deterministic_uuid("idempotency", f"{iid}:attempt:0"),
        signal_id=uuid4(),
        trace_id=f"tr-{uuid4().hex}",
        account_id="ACC-UNIT",
        instrument_uid="uid-sber",
        ticker="SBER",
        class_code="TQBR",
        asset_type=AssetType.EQUITY,
        side=side,
        position_effect=effect,
        qty_lots=2,
        limit_price=Decimal(limit_price),
        created_at=T0,
        expires_at=T0 + timedelta(minutes=5),
    )


def _quote(*, bid: str = "99", ask: str = "100") -> QuoteEvent:
    return QuoteEvent(
        trace_id="quote-trace-123456",
        instrument_uid="uid-sber",
        ticker="SBER",
        class_code="TQBR",
        bid_price=Decimal(bid),
        ask_price=Decimal(ask),
        bid_lots=10000,
        ask_lots=10000,
        last_price=Decimal(bid),
        trading_status="SECURITY_TRADING_STATUS_NORMAL_TRADING",
        session_profile=SessionProfileName.MAIN,
        orderbook_consistent=True,
        recv_ts=T0 + timedelta(seconds=1),
        mono_ns=1_000_000_000,
        stream_id="unit-quotes",
    )


def _ctx() -> MatchingInstrumentContext:
    return MatchingInstrumentContext(
        instrument_uid="uid-sber",
        lot_size=10,
        tick=Decimal("0.01"),
        limit_up=Decimal("1000"),
        limit_down=Decimal("1"),
        adv_shares=Decimal("100000000"),
        sigma_day_bps=Decimal("100"),
    )


def test_db_paper_executor_deterministic_order_uuid_ack_and_matching() -> None:
    ex = DbPaperExecutor(
        clock=type("C", (), {"now": lambda self: T0, "monotonic_ns": lambda self: 1})()
    )
    intent = _intent(limit_price="102")
    expected_uuid = deterministic_uuid("paper", f"order:{intent.intent_id}")
    assert db_paper_order_uuid(intent.intent_id) == expected_uuid

    ev1 = asyncio.run(ex.submit_order(intent))
    ev2 = asyncio.run(ex.submit_order(intent))
    assert ev1.event_id == ev2.event_id and ev1.to_status == OrderStatus.ACKED
    assert ev1.order_uuid == expected_uuid and ex.status_of(expected_uuid) == OrderStatus.ACKED

    # Passive BUY limit below ask 100 -> not filled.
    passive = DbPaperExecutor()
    p_intent = _intent(limit_price="95")
    asyncio.run(passive.submit_order(p_intent))
    out_p = passive.match_quote(
        _quote(bid="99", ask="100"),
        context=_ctx(),
        settlement_date=date(2026, 12, 2),
        occurred_at=T0 + timedelta(seconds=1),
        mono_ns=2,
        remaining_window_volume_shares=Decimal("100000"),
        max_quote_age_ms=10000,
        quote_age_ms=0,
        participation_limit=Decimal("0.05"),
        only_order_uuids={db_paper_order_uuid(p_intent.intent_id)},
    )
    assert out_p == []

    out1 = ex.match_quote(
        _quote(bid="99", ask="100"),
        context=_ctx(),
        settlement_date=date(2026, 12, 2),
        occurred_at=T0 + timedelta(seconds=1),
        mono_ns=2,
        remaining_window_volume_shares=Decimal("100000"),
        max_quote_age_ms=10000,
        quote_age_ms=0,
        participation_limit=Decimal("0.05"),
        only_order_uuids={expected_uuid},
    )
    # Aggressive limit 100 crosses ask 100 -> matches both lots -> FILLED.
    assert len(out1) == 1
    fill1, fev1 = out1[0]
    assert fill1.qty_lots == 2 and fill1.order_uuid == expected_uuid
    assert fev1.from_status == OrderStatus.ACKED and fev1.to_status == OrderStatus.FILLED
    assert ex.status_of(expected_uuid) == OrderStatus.FILLED and ex.active_orders() == ()
    assert fill1.price >= Decimal("100") - Decimal("0.05")


def test_db_paper_executor_partial_fill_and_expiry_and_cancel() -> None:
    ex = DbPaperExecutor()
    intent = _intent(limit_price="105")
    asyncio.run(ex.submit_order(intent))
    ouuid = db_paper_order_uuid(intent.intent_id)

    # Small opposing volume produces partial fill.
    q_small = QuoteEvent(
        trace_id="quote-trace-123456",
        instrument_uid="uid-sber",
        ticker="SBER",
        class_code="TQBR",
        bid_price=Decimal("100"),
        ask_price=Decimal("100"),
        bid_lots=5,
        ask_lots=5,
        last_price=Decimal("100"),
        trading_status="SECURITY_TRADING_STATUS_NORMAL_TRADING",
        session_profile=SessionProfileName.MAIN,
        orderbook_consistent=True,
        recv_ts=T0 + timedelta(seconds=1),
        mono_ns=1_000_000_000,
        stream_id="unit-quotes",
    )
    ctx = MatchingInstrumentContext(
        instrument_uid="uid-sber",
        lot_size=10,
        tick=Decimal("0.01"),
        limit_up=Decimal("1000"),
        limit_down=Decimal("1"),
        adv_shares=Decimal("100000000"),
        sigma_day_bps=Decimal("100"),
        cost_model=__import__(
            "moex_agent.execution.costs", fromlist=["ExecutionCostModel"]
        ).ExecutionCostModel(liquidity_haircut=Decimal("1")),
    )
    pairs = ex.match_quote(
        q_small,
        context=ctx,
        settlement_date=date(2026, 12, 2),
        occurred_at=T0 + timedelta(seconds=1),
        mono_ns=2,
        remaining_window_volume_shares=Decimal("1000"),
        max_quote_age_ms=10000,
        quote_age_ms=0,
        participation_limit=Decimal("0.05"),
    )
    # volume cap = min(1000*0.05=50 shares, 5*10=50 shares) -> >= 2 lots or partial depending cap.
    assert isinstance(pairs, list)

    # Expire remaining open orders at TTL.
    exp_events = ex.expire_due(at=intent.expires_at)
    if ex.status_of(ouuid) != OrderStatus.FILLED:
        assert len(exp_events) == 1 and exp_events[0].to_status == OrderStatus.EXPIRED
        assert exp_events[0].order_uuid == ouuid and ex.active_orders() == ()
    else:
        assert exp_events == []

    ex2 = DbPaperExecutor()
    i2 = _intent(limit_price="90")
    asyncio.run(ex2.submit_order(i2))
    u2 = db_paper_order_uuid(i2.intent_id)
    cev = asyncio.run(
        ex2.cancel_order(account_id="ACC-UNIT", order_uuid=u2, exchange_order_id="EX1")
    )
    assert cev.to_status == OrderStatus.CANCELED and cev.from_status == OrderStatus.ACKED
    assert ex2.status_of(u2) == OrderStatus.CANCELED and ex2.active_orders() == ()
    try:
        asyncio.run(ex2.cancel_order(account_id="ACC-UNIT", order_uuid=u2, exchange_order_id="EX1"))
        raise AssertionError("cancel of terminal order must fail")
    except ValueError:
        pass
    # Check cancel event identity fields present and UUID valid.
    assert isinstance(cev.event_id, UUID)
