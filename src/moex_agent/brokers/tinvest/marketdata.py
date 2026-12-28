from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import UTC, datetime

from google.protobuf.timestamp_pb2 import Timestamp

from moex_agent.brokers.tinvest.gen import common_pb2, marketdata_pb2
from moex_agent.brokers.tinvest.transport import (
    BrokerProtocolError,
    MarketStreamTransport,
    UnaryTransport,
    quotation_to_decimal,
)
from moex_agent.core.enums import SessionProfileName
from moex_agent.core.messages import QuoteEvent
from moex_agent.core.ports import MarketDataPort
from moex_agent.core.time import ClockPort, SystemClock

MARKETDATA_SERVICE = "tinkoff.public.invest.api.contract.v1.MarketDataService"
logger = logging.getLogger(__name__)


class TInvestMarketData(MarketDataPort):
    def __init__(
        self,
        transport: UnaryTransport,
        *,
        stream_transport: MarketStreamTransport | None = None,
        clock: ClockPort | None = None,
        session_resolver: Callable[[datetime], SessionProfileName],
        timeout_s: float = 1.0,
        stream_timeout_s: float = 120.0,
        ping_interval_s: float = 30.0,
        instrument_meta: Mapping[str, tuple[str, str]] | None = None,
        broker_uid_for: Mapping[str, str] | None = None,
    ) -> None:
        if ping_interval_s <= 0:
            raise ValueError("ping_interval_s must be positive")
        self._instrument_meta = dict(instrument_meta) if instrument_meta is not None else {}
        self._broker_uid_for = dict(broker_uid_for) if broker_uid_for is not None else {}
        self._canon_by_broker = {b: c for c, b in self._broker_uid_for.items()}
        self.skipped_quote_frames = 0
        self.ping_interval_s = ping_interval_s
        self.transport = transport
        from typing import cast

        self.stream_transport = (
            stream_transport
            if stream_transport is not None
            else cast(MarketStreamTransport, transport)
        )
        self.clock = clock if clock is not None else SystemClock()
        self.session_resolver = session_resolver
        self.timeout_s = timeout_s
        self.stream_timeout_s = stream_timeout_s
        self._cache: dict[str, QuoteEvent] = {}
        self._status: dict[str, str] = {}
        self._source_seq = 0

    def stream_quotes(self, instrument_uids: Sequence[str]) -> AsyncIterator[QuoteEvent]:
        return self._stream_quotes(list(instrument_uids))

    async def _stream_quotes(self, uids: list[str]) -> AsyncIterator[QuoteEvent]:
        if not uids:
            return

        async def requests() -> AsyncIterator[marketdata_pb2.MarketDataRequest]:
            yield marketdata_pb2.MarketDataRequest(
                subscribe_order_book_request=marketdata_pb2.SubscribeOrderBookRequest(
                    subscription_action=marketdata_pb2.SUBSCRIPTION_ACTION_SUBSCRIBE,
                    instruments=[
                        marketdata_pb2.OrderBookInstrument(
                            instrument_id=self._broker_uid_for.get(uid, uid),
                            depth=1,
                            order_book_type=marketdata_pb2.ORDERBOOK_TYPE_EXCHANGE,
                        )
                        for uid in uids
                    ],
                )
            )
            yield marketdata_pb2.MarketDataRequest(
                subscribe_info_request=marketdata_pb2.SubscribeInfoRequest(
                    subscription_action=marketdata_pb2.SUBSCRIPTION_ACTION_SUBSCRIBE,
                    instruments=[
                        marketdata_pb2.InfoInstrument(
                            instrument_id=self._broker_uid_for.get(uid, uid)
                        )
                        for uid in uids
                    ],
                )
            )
            while True:
                await asyncio.sleep(self.ping_interval_s)
                ts = Timestamp()
                ts.FromDatetime(self.clock.now())
                yield marketdata_pb2.MarketDataRequest(ping=common_pb2.PingRequest(time=ts))

        stream = self.stream_transport.open_market_stream(
            requests(), timeout_s=self.stream_timeout_s
        )
        async for response in stream:
            self._source_seq += 1
            payload = response.WhichOneof("payload")
            if payload == "trading_status":
                row = response.trading_status
                status_name = common_pb2.SecurityTradingStatus.Name(row.trading_status)
                self._status[self._canon_by_broker.get(row.instrument_uid, row.instrument_uid)] = (
                    status_name
                )
                continue
            if payload == "subscribe_order_book_response":
                for sub in response.subscribe_order_book_response.order_book_subscriptions:
                    if sub.subscription_status != marketdata_pb2.SUBSCRIPTION_STATUS_SUCCESS:
                        raise BrokerProtocolError(
                            "SUBSCRIPTION_REJECTED", "Order book subscription failed"
                        )
                continue
            if payload != "orderbook":
                continue
            book = response.orderbook
            try:
                quote = self._quote_from_orderbook(book)
            except (ValueError, BrokerProtocolError) as exc:
                self.skipped_quote_frames += 1
                logger.debug(
                    "skip invalid orderbook frame (%s) uid=%s; stream continues",
                    type(exc).__name__,
                    book.instrument_uid,
                )
                continue
            self._cache[quote.instrument_uid] = quote
            yield quote

    async def get_latest_quote(self, instrument_uid: str, class_code: str) -> QuoteEvent | None:
        del class_code
        cached = self._cache.get(instrument_uid)
        if cached is not None:
            return cached
        book = await self.transport.unary(
            service=MARKETDATA_SERVICE,
            method="GetOrderBook",
            request=marketdata_pb2.GetOrderBookRequest(
                instrument_id=self._broker_uid_for.get(instrument_uid, instrument_uid), depth=1
            ),
            response_type=marketdata_pb2.GetOrderBookResponse,
            timeout_s=self.timeout_s,
        )
        status = await self.transport.unary(
            service=MARKETDATA_SERVICE,
            method="GetTradingStatus",
            request=marketdata_pb2.GetTradingStatusRequest(
                instrument_id=self._broker_uid_for.get(instrument_uid, instrument_uid)
            ),
            response_type=marketdata_pb2.GetTradingStatusResponse,
            timeout_s=self.timeout_s,
        )
        now = self.clock.now()
        bid = quotation_to_decimal(book.bids[0].price) if book.bids else None
        ask = quotation_to_decimal(book.asks[0].price) if book.asks else None
        last = quotation_to_decimal(book.last_price) if book.HasField("last_price") else None
        if bid is None and ask is None and (last is None or last <= 0):
            return None
        event_ts = (
            book.orderbook_ts.ToDatetime(tzinfo=UTC) if book.HasField("orderbook_ts") else None
        )
        quote = QuoteEvent(
            instrument_uid=instrument_uid,
            ticker=book.ticker or self._instrument_meta.get(instrument_uid, ("", ""))[0],
            class_code=book.class_code or self._instrument_meta.get(instrument_uid, ("", ""))[1],
            bid_price=bid if bid and bid > 0 else None,
            ask_price=ask if ask and ask > 0 else None,
            bid_lots=int(book.bids[0].quantity) if book.bids else None,
            ask_lots=int(book.asks[0].quantity) if book.asks else None,
            last_price=last if last and last > 0 else None,
            trading_status=common_pb2.SecurityTradingStatus.Name(status.trading_status),
            venue="EXCHANGE",
            session_profile=self.session_resolver(now),
            orderbook_consistent=False,
            event_ts=event_ts,
            recv_ts=now,
            mono_ns=self.clock.monotonic_ns(),
            stream_id="tinvest-unary-snapshot",
            source_seq=None,
            trace_id="unary-quote-snapshot",
        )
        return quote

    def _quote_from_orderbook(self, book: marketdata_pb2.OrderBook) -> QuoteEvent:
        now = self.clock.now()
        if book.order_book_type == marketdata_pb2.ORDERBOOK_TYPE_EXCHANGE:
            venue = "EXCHANGE"
        elif book.order_book_type == marketdata_pb2.ORDERBOOK_TYPE_DEALER:
            venue = "DEALER"
        else:
            raise BrokerProtocolError(
                "ORDERBOOK_TYPE_AMBIGUOUS", "OrderBook type is neither exchange nor dealer"
            )
        bid = quotation_to_decimal(book.bids[0].price) if book.bids else None
        ask = quotation_to_decimal(book.asks[0].price) if book.asks else None
        event_ts = book.time.ToDatetime(tzinfo=UTC) if book.HasField("time") else None
        uid = self._canon_by_broker.get(book.instrument_uid, book.instrument_uid)
        meta_t, meta_cc = self._instrument_meta.get(uid, ("", ""))
        ticker = book.ticker or meta_t
        class_code = book.class_code or meta_cc
        return QuoteEvent(
            instrument_uid=uid,
            ticker=ticker,
            class_code=class_code,
            bid_price=bid if bid and bid > 0 else None,
            ask_price=ask if ask and ask > 0 else None,
            bid_lots=int(book.bids[0].quantity) if book.bids else None,
            ask_lots=int(book.asks[0].quantity) if book.asks else None,
            last_price=None,
            trading_status=self._status.get(uid, "SECURITY_TRADING_STATUS_UNSPECIFIED"),
            venue=venue,
            session_profile=self.session_resolver(now),
            orderbook_consistent=bool(book.is_consistent),
            event_ts=event_ts,
            recv_ts=now,
            mono_ns=self.clock.monotonic_ns(),
            stream_id="tinvest-marketdata-stream",
            source_seq=self._source_seq,
            trace_id=f"md-{self._source_seq:012d}",
        )
