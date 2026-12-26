from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from moex_agent.core.enums import AssetType, OrderSide, SessionProfileName
from moex_agent.core.messages import OrderIntent, QuoteEvent
from moex_agent.execution.matching import (
    MatchingError,
    MatchingInstrumentContext,
    match_limit_order,
    passive_queue_fill_lots,
)
from moex_agent.execution.paper import PaperExecutionAdapter

T0 = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


def intent(**kw) -> OrderIntent:
    data = {
        "intent_id": uuid4(),
        "idempotency_key": uuid4(),
        "signal_id": uuid4(),
        "trace_id": "matching-trace",
        "account_id": "ACC",
        "instrument_uid": "uid-1",
        "ticker": "SBER",
        "class_code": "TQBR",
        "asset_type": AssetType.EQUITY,
        "side": OrderSide.BUY,
        "qty_lots": 10,
        "limit_price": Decimal("100.50"),
        "created_at": T0,
        "expires_at": T0 + timedelta(minutes=10),
    }
    data.update(kw)
    return OrderIntent(**data)


def quote(**kw) -> QuoteEvent:
    data = {
        "instrument_uid": "uid-1",
        "ticker": "SBER",
        "class_code": "TQBR",
        "bid_price": Decimal("99.90"),
        "ask_price": Decimal("100.00"),
        "bid_lots": 50,
        "ask_lots": 50,
        "last_price": Decimal("100"),
        "trading_status": "SECURITY_TRADING_STATUS_NORMAL_TRADING",
        "session_profile": SessionProfileName.MAIN,
        "orderbook_consistent": True,
        "recv_ts": T0,
        "mono_ns": 1_000_000,
        "stream_id": "quotes",
        "trace_id": "quote-trace-1",
    }
    data.update(kw)
    return QuoteEvent(**data)


def context(**kw) -> MatchingInstrumentContext:
    data = {
        "instrument_uid": "uid-1",
        "lot_size": 1,
        "tick": Decimal("0.01"),
        "limit_up": Decimal("110"),
        "limit_down": Decimal("90"),
        "adv_shares": Decimal("1000000"),
        "sigma_day_bps": Decimal("20"),
    }
    data.update(kw)
    return MatchingInstrumentContext(**data)


def match(it: OrderIntent, q: QuoteEvent, **kw):
    args = {
        "order_uuid": UUID(int=5),
        "quote": q,
        "context": context(),
        "occurred_at": T0,
        "mono_ns": 2_000_000,
        "settlement_date": date(2026, 12, 25),
        "remaining_window_volume_shares": Decimal("100000"),
        "max_quote_age_ms": 1000,
        "quote_age_ms": 10,
        "participation_limit": Decimal("0.05"),
        "fill_sequence": 1,
    }
    args.update(kw)
    return match_limit_order(it, **args)


def test_aggressive_and_partial_matching_rules() -> None:
    result = match(intent(), quote())
    assert result.matched and result.fill is not None
    assert result.fill.qty_lots == 10
    assert result.fill.price >= Decimal("100.00")
    assert result.fill.commission_rub > 0
    assert result.impact_bps is not None and result.impact_bps > 0

    passive = match(intent(limit_price=Decimal("99")), quote())
    assert not passive.matched and passive.reason_code == "PASSIVE_ORDER_QUEUED"
    tiny_volume = match(intent(), quote(), remaining_window_volume_shares=Decimal("5"))
    assert not tiny_volume.matched and tiny_volume.reason_code == "NO_AVAILABLE_VOLUME"
    partial = match(
        intent(qty_lots=100), quote(ask_lots=3), remaining_window_volume_shares=Decimal("1000")
    )
    assert partial.matched and partial.fill is not None and partial.fill.qty_lots == 1


def test_matching_rejects_market_guards_and_respects_limit() -> None:
    it = intent()
    assert match(it, quote(orderbook_consistent=False)).reason_code == "ORDERBOOK_INCONSISTENT"
    assert (
        match(it, quote(trading_status="DISCRETE_AUCTION")).reason_code
        == "TRADING_STATUS_NOT_NORMAL"
    )
    assert match(it, quote(venue="DEALER")).reason_code == "DEALER_VENUE_DISABLED"
    assert match(it, quote(), quote_age_ms=1001).reason_code == "QUOTE_STALE"
    assert match(it, quote(), occurred_at=it.expires_at).reason_code == "ORDER_EXPIRED"
    tight_limit = intent(limit_price=Decimal("100.01"))
    result = match(tight_limit, quote(), context=context(sigma_day_bps=Decimal("500")))
    assert not result.matched and result.reason_code == "LIMIT_PRICE_CAP"
    assert (
        match(it, quote(), context=context(limit_up=Decimal("100.01"))).reason_code
        == "PRICE_ABOVE_LIMIT_UP"
    )
    with pytest.raises(MatchingError):
        match_limit_order(
            it,
            order_uuid=UUID(int=1),
            quote=quote(instrument_uid="uid-other"),
            context=context(),
            occurred_at=T0,
            mono_ns=1,
            settlement_date=date(2026, 12, 25),
            remaining_window_volume_shares=Decimal(10),
            max_quote_age_ms=100,
            quote_age_ms=1,
            participation_limit=Decimal("0.05"),
            fill_sequence=1,
        )


def test_passive_queue_model() -> None:
    assert (
        passive_queue_fill_lots(
            limit_price=Decimal(100),
            side=OrderSide.BUY,
            subsequent_low=Decimal(100),
            subsequent_high=Decimal(101),
            queue_ahead_lots=20,
            subsequent_volume_at_price_lots=25,
            max_fill_lots=10,
            tick=Decimal("0.01"),
        )
        == 5
    )
    assert (
        passive_queue_fill_lots(
            limit_price=Decimal(100),
            side=OrderSide.BUY,
            subsequent_low=Decimal("99.99"),
            subsequent_high=Decimal(101),
            queue_ahead_lots=100,
            subsequent_volume_at_price_lots=5,
            max_fill_lots=10,
            tick=Decimal("0.01"),
        )
        == 10
    )


def test_paper_quote_matching_is_opt_in_and_books_fills() -> None:
    adapter = PaperExecutionAdapter(quote_matching_enabled=True)
    adapter.register_matching_context(context())

    async def scenario() -> None:
        with pytest.raises(ValueError, match="No paper matching context"):
            await adapter.on_quote(
                quote(instrument_uid="uid-other"), settlement_date=date(2026, 12, 25)
            )
        with pytest.raises(ValueError, match="disabled"):
            await PaperExecutionAdapter().on_quote(quote(), settlement_date=date(2026, 12, 25))
        it = intent(qty_lots=5)
        await adapter.submit_order(it)
        adapter.record_wal_written(it.intent_id, T0)
        adapter.record_sent(it.intent_id, T0)
        results = await adapter.on_quote(
            quote(),
            occurred_at=T0,
            settlement_date=date(2026, 12, 25),
            remaining_window_volume_shares=Decimal(100000),
            max_quote_age_ms=1000,
            quote_age_ms=1,
            participation_limit=Decimal("0.05"),
        )
        assert len(results) == 1
        fill_event, order_event = results[0]
        assert fill_event.qty_lots == 5 and order_event.to_status.value == "FILLED"
        assert adapter.fills == (fill_event,)

    asyncio.run(scenario())
