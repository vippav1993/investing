from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

from moex_agent.brokers.tinvest.broker_contour import (
    CandleInstrumentSpec,
    fetch_closed_candles_once,
    interval_for_timeframe,
)
from moex_agent.brokers.tinvest.execution import TInvestSandboxExecutionAdapter
from moex_agent.brokers.tinvest.gen import (
    common_pb2,
    marketdata_pb2,
    operations_pb2,
    orders_pb2,
)
from moex_agent.brokers.tinvest.marketdata import TInvestMarketData
from moex_agent.brokers.tinvest.read_client import TInvestSandboxBrokerClient
from moex_agent.brokers.tinvest.transport import decimal_to_quotation
from moex_agent.core.enums import OrderSide, SessionProfileName
from moex_agent.core.messages import OrderIntent

CANON = "11111111-1111-5111-8111-111111111111"
BROKER = "e6123145-9665-43e0-8413-cd61b8aa9b13"


class FakeUnaryTransport:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.requests: list[tuple[str, Any]] = []

    async def unary(
        self,
        *,
        service: str,
        method: str,
        request: Any,
        response_type: type[Any],
        timeout_s: float,
    ) -> Any:
        del service, response_type, timeout_s
        self.requests.append((method, request))
        return self.responses[method]


def _intent() -> OrderIntent:
    now = datetime.now(UTC)
    return OrderIntent(
        intent_id=uuid4(),
        idempotency_key=uuid4(),
        signal_id=uuid4(),
        trace_id="bridge-trace-123",
        account_id="acc-bridge-1",
        instrument_uid=CANON,
        ticker="SBER",
        class_code="TQBR",
        asset_type="EQUITY",
        side=OrderSide.BUY,
        qty_lots=1,
        limit_price=Decimal("100.00"),
        created_at=now,
        expires_at=now + timedelta(minutes=2),
    )


def test_execution_adapter_translates_canon_uid_to_broker_uid_on_wire() -> None:
    resp = orders_pb2.PostOrderResponse(
        order_id="EX-ORDER-1",
        execution_report_status=orders_pb2.EXECUTION_REPORT_STATUS_NEW,
        order_request_id="",
        lots_requested=1,
        lots_executed=0,
        initial_security_price=common_pb2.MoneyValue(currency="rub", units=100, nano=0),
        executed_order_price=common_pb2.MoneyValue(currency="rub", units=100, nano=0),
    )
    # order_request_id must match idempotency key for adapter validation -> build dynamically
    intent = _intent()
    resp.order_request_id = str(intent.idempotency_key)
    tr = FakeUnaryTransport({"PostSandboxOrder": resp})
    ad = TInvestSandboxExecutionAdapter(
        tr,
        wal_guard=lambda _i: None,
        tick_for=lambda _u: Decimal("0.01"),
        session_resolver=lambda _dt: SessionProfileName.MAIN,
        broker_id_for=lambda u: BROKER if u == CANON else u,
    )
    ev = asyncio.run(ad.submit_order(intent))
    assert ev.order_uuid is not None
    _, req = tr.requests[0]
    assert isinstance(req, orders_pb2.PostOrderRequest)
    assert req.instrument_id == BROKER
    assert ev.account_id == "acc-bridge-1"


def test_get_candles_uses_broker_id_for_rpc_and_canon_uid_for_bar_events() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    c_ts = (now - timedelta(minutes=20)).replace(second=0, microsecond=0)
    hc = marketdata_pb2.HistoricCandle(
        open=decimal_to_quotation(Decimal("100")),
        high=decimal_to_quotation(Decimal("102")),
        low=decimal_to_quotation(Decimal("99")),
        close=decimal_to_quotation(Decimal("101")),
        volume=50,
        is_complete=True,
    )
    hc.time.FromDatetime(c_ts)
    resp = marketdata_pb2.GetCandlesResponse(candles=[hc])
    tr = FakeUnaryTransport({"GetCandles": resp})
    iv, bs = interval_for_timeframe("5m")
    spec = CandleInstrumentSpec(
        instrument_uid=CANON,
        broker_instrument_id=BROKER,
        ticker="SBER",
        class_code="TQBR",
        lot_size=10,
        timeframe="5m",
        interval=iv,
        bar_seconds=bs,
    )
    bars = asyncio.run(
        fetch_closed_candles_once(
            tr, spec, from_ts=now - timedelta(hours=1), to_ts=now + timedelta(minutes=1)
        )
    )
    assert len(bars) == 1
    _, req = tr.requests[0]
    assert req.instrument_id == BROKER
    assert bars[0].instrument_uid == CANON


def test_marketdata_stream_maps_broker_orderbook_uid_to_canonical() -> None:
    tr = FakeUnaryTransport({})
    md = TInvestMarketData(
        tr,
        session_resolver=lambda _dt: SessionProfileName.MAIN,
        instrument_meta={CANON: ("SBER", "TQBR")},
        broker_uid_for={CANON: BROKER},
    )
    book = marketdata_pb2.OrderBook(
        instrument_uid=BROKER,
        ticker="",
        class_code="",
        is_consistent=True,
        order_book_type=marketdata_pb2.ORDERBOOK_TYPE_EXCHANGE,
        bids=[marketdata_pb2.Order(price=decimal_to_quotation(Decimal("100")), quantity=10)],
        asks=[marketdata_pb2.Order(price=decimal_to_quotation(Decimal("100.05")), quantity=10)],
    )
    q = md._quote_from_orderbook(book)
    assert q.instrument_uid == CANON and q.ticker == "SBER" and q.class_code == "TQBR"
    assert q.trading_status == "SECURITY_TRADING_STATUS_UNSPECIFIED"
    md._status[CANON] = "SECURITY_TRADING_STATUS_NORMAL_TRADING"
    q2 = md._quote_from_orderbook(book)
    assert (
        q2.instrument_uid == CANON and q2.trading_status == "SECURITY_TRADING_STATUS_NORMAL_TRADING"
    )


def test_broker_reader_positions_and_orders_map_to_canonical_uid() -> None:
    pos = operations_pb2.PositionsResponse(
        securities=[
            operations_pb2.PositionsSecurities(
                instrument_uid=BROKER,
                balance=30,
                blocked=0,
            )
        ]
    )
    ords = orders_pb2.GetOrdersResponse(
        orders=[
            orders_pb2.OrderState(
                order_id="EX-9",
                execution_report_status=orders_pb2.EXECUTION_REPORT_STATUS_NEW,
                direction=orders_pb2.ORDER_DIRECTION_BUY,
                lots_requested=1,
                lots_executed=0,
                initial_security_price=common_pb2.MoneyValue(currency="rub", units=100, nano=0),
                instrument_uid=BROKER,
            )
        ]
    )
    tr = FakeUnaryTransport({"GetSandboxPositions": pos, "GetSandboxOrders": ords})
    client = TInvestSandboxBrokerClient(
        tr,
        lot_sizes={CANON: 10},
        canonical_id_for={BROKER: CANON},
    )
    ps = asyncio.run(client.fetch_positions("acc-bridge-1"))
    assert len(ps) == 1 and ps[0].instrument_uid == CANON and ps[0].qty_lots == 3
    os_list = asyncio.run(client.fetch_open_orders("acc-bridge-1"))
    assert len(os_list) == 1 and os_list[0].instrument_uid == CANON
