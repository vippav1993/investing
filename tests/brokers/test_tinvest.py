from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from moex_agent.brokers.tinvest.execution import (
    BrokerRpcError,
    TInvestLiveExecutionAdapter,
    TInvestSandboxExecutionAdapter,
)
from moex_agent.brokers.tinvest.marketdata import TInvestMarketData
from moex_agent.brokers.tinvest.operations import iter_operations_by_cursor
from moex_agent.brokers.tinvest.read_client import TInvestBrokerClient, TInvestSandboxBrokerClient
from moex_agent.brokers.tinvest.transport import (
    BrokerProtocolError,
    decimal_to_quotation,
    quotation_to_decimal,
)
from moex_agent.core.enums import AssetType, OrderSide, OrderStatus, SessionProfileName
from moex_agent.core.messages import OrderIntent

T0 = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


class FakeUnary:
    def __init__(self) -> None:
        self.queues: dict[tuple[str, str], list] = {}
        self.calls: list[tuple[str, str, object, float]] = []
        self.on_call = None

    def add(self, service: str, method: str, *items: object) -> None:
        self.queues.setdefault((service, method), []).extend(items)

    async def unary(self, *, service, method, request, response_type, timeout_s):
        self.calls.append((service, method, request, timeout_s))
        if self.on_call is not None:
            self.on_call(service, method)
        items = self.queues[(service, method)]
        if not items:
            raise AssertionError(f"Unexpected RPC {service}/{method}")
        item = items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def intent(**kw) -> OrderIntent:
    data = {
        "intent_id": uuid4(),
        "idempotency_key": uuid4(),
        "signal_id": uuid4(),
        "trace_id": "tinvest-test-trace",
        "account_id": "ACC",
        "instrument_uid": "uid-1",
        "ticker": "SBER",
        "class_code": "TQBR",
        "asset_type": AssetType.EQUITY,
        "side": OrderSide.BUY,
        "qty_lots": 2,
        "limit_price": Decimal("300.10"),
        "created_at": T0,
        "expires_at": T0.replace(hour=13),
    }
    data.update(kw)
    return OrderIntent(**data)


def test_quotation_exact_decimal_and_negative_nano() -> None:
    q = decimal_to_quotation(Decimal("-100.125"))
    assert quotation_to_decimal(q) == Decimal("-100.125")
    assert q.units == -100 and q.nano == -125000000
    with pytest.raises(BrokerProtocolError):
        quotation_to_decimal(
            decimal_to_quotation(Decimal(1)).__class__(units=1, nano=1_000_000_000)
        )


def test_sandbox_and_live_execution_wal_idempotency_and_no_retry() -> None:
    transport = FakeUnary()
    order_events: list[str] = []
    transport.on_call = lambda s, m: order_events.append("RPC")
    it = intent()
    transport.add(
        "tinkoff.public.invest.api.contract.v1.SandboxService",
        "PostSandboxOrder",
        orders_response(it, status=4),
    )
    wal_calls: list[str] = []

    def wal_guard(order: OrderIntent) -> None:
        order_events.append("WAL")
        wal_calls.append(str(order.intent_id))

    adapter = TInvestSandboxExecutionAdapter(
        transport,
        wal_guard=wal_guard,
        tick_for=lambda uid: Decimal("0.01"),
        session_resolver=lambda now: SessionProfileName.MAIN,
    )
    event = asyncio.run(adapter.submit_order(it))
    assert event.to_status == OrderStatus.ACKED and wal_calls == [str(it.intent_id)]
    assert order_events == ["WAL", "RPC"]
    request = transport.calls[0][2]
    assert transport.calls[0][1] == "PostSandboxOrder"
    assert request.order_id == str(it.idempotency_key) and request.quantity == 2
    assert quotation_to_decimal(request.price) == Decimal("300.10")

    timeout_transport = FakeUnary()
    timeout_transport.add(
        "tinkoff.public.invest.api.contract.v1.OrdersService", "PostOrder", TimeoutError("timeout")
    )
    live = TInvestLiveExecutionAdapter(
        timeout_transport,
        wal_guard=lambda order: None,
        tick_for=lambda uid: Decimal("0.01"),
        session_resolver=lambda now: SessionProfileName.MAIN,
    )
    unknown = asyncio.run(live.submit_order(intent()))
    assert unknown.to_status == OrderStatus.SUBMISSION_UNKNOWN and len(timeout_transport.calls) == 1

    no_wal_transport = FakeUnary()

    def deny_wal(order: OrderIntent) -> None:
        raise RuntimeError("WAL_NOT_COMMITTED")

    denied = TInvestLiveExecutionAdapter(
        no_wal_transport,
        wal_guard=deny_wal,
        tick_for=lambda uid: Decimal("0.01"),
        session_resolver=lambda now: SessionProfileName.MAIN,
    )
    with pytest.raises(RuntimeError, match="WAL"):
        asyncio.run(denied.submit_order(intent()))
    assert no_wal_transport.calls == []


def orders_response(it: OrderIntent, status: int):
    from moex_agent.brokers.tinvest.gen import orders_pb2

    return orders_pb2.PostOrderResponse(
        order_id="EX-123",
        execution_report_status=status,
        lots_requested=it.qty_lots,
        lots_executed=it.qty_lots if status == 1 else 0,
        order_request_id=str(it.idempotency_key),
        instrument_uid=it.instrument_uid,
    )


def test_mismatched_request_key_and_cancel_outcome() -> None:
    transport = FakeUnary()
    it = intent()
    bad = orders_response(it, status=4)
    bad.order_request_id = str(uuid4())
    transport.add("tinkoff.public.invest.api.contract.v1.SandboxService", "PostSandboxOrder", bad)
    adapter = TInvestSandboxExecutionAdapter(
        transport,
        wal_guard=lambda o: None,
        tick_for=lambda uid: Decimal("0.01"),
        session_resolver=lambda now: SessionProfileName.MAIN,
    )
    with pytest.raises(BrokerProtocolError):
        asyncio.run(adapter.submit_order(it))

    cancel_transport = FakeUnary()
    good = orders_response(it, status=4)
    cancel_transport.add("tinkoff.public.invest.api.contract.v1.OrdersService", "PostOrder", good)
    cancel_transport.add(
        "tinkoff.public.invest.api.contract.v1.OrdersService",
        "CancelOrder",
        TimeoutError("timeout"),
    )
    live = TInvestLiveExecutionAdapter(
        cancel_transport,
        wal_guard=lambda o: None,
        tick_for=lambda uid: Decimal("0.01"),
        session_resolver=lambda now: SessionProfileName.MAIN,
    )
    posted = asyncio.run(live.submit_order(it))
    with pytest.raises(BrokerRpcError):
        asyncio.run(
            live.cancel_order(
                account_id=it.account_id,
                order_uuid=posted.order_uuid,
                exchange_order_id="EX-123",
            )
        )
    assert len(cancel_transport.calls) == 2


def test_broker_read_mapping_positions_cash_and_orders() -> None:
    from moex_agent.brokers.tinvest.gen import common_pb2, operations_pb2, orders_pb2

    transport = FakeUnary()
    transport.add(
        "tinkoff.public.invest.api.contract.v1.OperationsService",
        "GetPositions",
        operations_pb2.PositionsResponse(
            securities=[
                operations_pb2.PositionsSecurities(instrument_uid="uid-1", balance=8, blocked=2)
            ],
            money=[common_pb2.MoneyValue(currency="RUB", units=1000, nano=500000000)],
            blocked=[common_pb2.MoneyValue(currency="RUB", units=100)],
        ),
        operations_pb2.PositionsResponse(
            money=[common_pb2.MoneyValue(currency="RUB", units=1000, nano=500000000)],
            blocked=[common_pb2.MoneyValue(currency="RUB", units=100)],
        ),
    )
    transport.add(
        "tinkoff.public.invest.api.contract.v1.OperationsService",
        "GetPortfolio",
        operations_pb2.PortfolioResponse(
            total_amount_portfolio=common_pb2.MoneyValue(currency="RUB", units=5000)
        ),
    )
    transport.add(
        "tinkoff.public.invest.api.contract.v1.OrdersService",
        "GetOrders",
        orders_pb2.GetOrdersResponse(
            orders=[
                orders_pb2.OrderState(
                    order_id="EX1",
                    execution_report_status=orders_pb2.EXECUTION_REPORT_STATUS_NEW,
                    lots_requested=10,
                    lots_executed=0,
                    direction=orders_pb2.ORDER_DIRECTION_BUY,
                    instrument_uid="uid-1",
                    initial_security_price=common_pb2.MoneyValue(currency="RUB", units=300),
                    order_request_id="req-1",
                )
            ]
        ),
    )
    client = TInvestBrokerClient(transport, lot_sizes={"uid-1": 2})
    positions = asyncio.run(client.fetch_positions("ACC"))
    cash = asyncio.run(client.fetch_cash("ACC"))
    orders = asyncio.run(client.fetch_open_orders("ACC"))
    assert positions[0].qty_lots == 5 and positions[0].settled_qty_lots is None
    assert cash.total_cash_rub == Decimal("1100.5") and cash.free_cash_rub == Decimal("1000.5")
    assert orders[0].status == OrderStatus.ACKED and orders[0].limit_price == Decimal(300)

    sb_transport = FakeUnary()
    sb_transport.add(
        "tinkoff.public.invest.api.contract.v1.SandboxService",
        "GetSandboxPositions",
        operations_pb2.PositionsResponse(limits_loading_in_progress=True),
    )
    sb = TInvestSandboxBrokerClient(sb_transport, lot_sizes={})
    with pytest.raises(BrokerProtocolError, match="POSITION_LIMITS_LOADING"):
        asyncio.run(sb.fetch_positions("ACC"))


def test_marketdata_stream_and_unary_consistency() -> None:
    from moex_agent.brokers.tinvest.gen import common_pb2, marketdata_pb2

    class StreamTransport(FakeUnary):
        def __init__(self, responses: list[object]) -> None:
            super().__init__()
            self.responses = responses
            self.requests_iterator = None

        def open_market_stream(self, requests, *, timeout_s: float):
            self.requests_iterator = requests

            async def gen():
                for response in self.responses:
                    yield response

            return gen()

    trading_status = marketdata_pb2.MarketDataResponse(
        trading_status=marketdata_pb2.TradingStatus(
            instrument_uid="uid-1",
            ticker="SBER",
            class_code="TQBR",
            trading_status=common_pb2.SECURITY_TRADING_STATUS_NORMAL_TRADING,
        )
    )
    book = marketdata_pb2.MarketDataResponse(
        orderbook=marketdata_pb2.OrderBook(
            instrument_uid="uid-1",
            ticker="SBER",
            class_code="TQBR",
            is_consistent=True,
            bids=[marketdata_pb2.Order(price=common_pb2.Quotation(units=100), quantity=10)],
            asks=[marketdata_pb2.Order(price=common_pb2.Quotation(units=101), quantity=12)],
            order_book_type=marketdata_pb2.ORDERBOOK_TYPE_EXCHANGE,
        )
    )
    stream = StreamTransport([trading_status, book])
    md = TInvestMarketData(
        stream,
        stream_transport=stream,
        session_resolver=lambda now: SessionProfileName.MAIN,
        ping_interval_s=0.01,
    )

    async def collect():
        return [q async for q in md.stream_quotes(["uid-1"])]

    quotes = asyncio.run(collect())
    assert len(quotes) == 1 and quotes[0].orderbook_consistent
    assert quotes[0].trading_status == "SECURITY_TRADING_STATUS_NORMAL_TRADING"
    assert asyncio.run(md.get_latest_quote("uid-1", "TQBR")) == quotes[0]

    async def first_requests() -> list:
        iterator = stream.requests_iterator
        first = await anext(iterator)
        second = await anext(iterator)
        third = await anext(iterator)
        return [first, second, third]

    requests = asyncio.run(first_requests())
    assert (
        len(requests) == 3 and requests[0].WhichOneof("payload") == "subscribe_order_book_request"
    )
    assert requests[2].WhichOneof("payload") == "ping"

    unary = FakeUnary()
    unary.add(
        "tinkoff.public.invest.api.contract.v1.MarketDataService",
        "GetOrderBook",
        marketdata_pb2.GetOrderBookResponse(
            instrument_uid="uid-2",
            ticker="GAZP",
            class_code="TQBR",
            bids=[marketdata_pb2.Order(price=common_pb2.Quotation(units=100))],
            asks=[marketdata_pb2.Order(price=common_pb2.Quotation(units=101))],
        ),
    )
    unary.add(
        "tinkoff.public.invest.api.contract.v1.MarketDataService",
        "GetTradingStatus",
        marketdata_pb2.GetTradingStatusResponse(
            trading_status=common_pb2.SECURITY_TRADING_STATUS_NORMAL_TRADING
        ),
    )
    snapshot = asyncio.run(
        TInvestMarketData(
            unary, session_resolver=lambda now: SessionProfileName.MAIN
        ).get_latest_quote("uid-2", "TQBR")
    )
    assert snapshot is not None and not snapshot.orderbook_consistent


async def _drain(iterator) -> list:
    return [item async for item in iterator]


def test_operations_cursor_dedup_and_stuck_detection() -> None:
    from moex_agent.brokers.tinvest.gen import operations_pb2

    transport = FakeUnary()
    service = "tinkoff.public.invest.api.contract.v1.OperationsService"
    transport.add(
        service,
        "GetOperationsByCursor",
        operations_pb2.GetOperationsByCursorResponse(
            has_next=True,
            next_cursor="c2",
            items=[operations_pb2.OperationItem(id="op1", cursor="c1")],
        ),
        operations_pb2.GetOperationsByCursorResponse(
            has_next=False,
            items=[
                operations_pb2.OperationItem(id="op1", cursor="c1"),
                operations_pb2.OperationItem(id="op2", cursor="c2"),
            ],
        ),
    )

    async def collect():
        return [
            item
            async for item in iter_operations_by_cursor(transport, account_id="ACC", timeout_s=1)
        ]

    items = asyncio.run(collect())
    assert [item.id for item in items] == ["op1", "op2"] and len(transport.calls) == 2

    stuck = FakeUnary()
    stuck.add(
        service,
        "GetOperationsByCursor",
        operations_pb2.GetOperationsByCursorResponse(has_next=True, next_cursor="same"),
        operations_pb2.GetOperationsByCursorResponse(has_next=True, next_cursor="same"),
    )

    async def consume_stuck():
        async for _ in iter_operations_by_cursor(stuck, account_id="ACC", timeout_s=1):
            pass

    with pytest.raises(BrokerProtocolError, match="OPERATIONS_CURSOR_STUCK"):
        asyncio.run(consume_stuck())
