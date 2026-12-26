from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import httpx
import pytest
from google.protobuf.timestamp_pb2 import Timestamp
from pydantic import SecretStr

from moex_agent.brokers.tinvest.broker_contour import (
    CandleInstrumentSpec,
    StreamLoopStats,
    TInvestClosedCandlesPoller,
    fetch_closed_candles_once,
    interval_for_timeframe,
    merge_event_streams,
    run_order_state_stream_loop,
    run_trades_stream_loop,
    session_profile_at_msk,
    unary_quotes_stream,
)
from moex_agent.brokers.tinvest.gen import common_pb2, marketdata_pb2, orders_pb2
from moex_agent.brokers.tinvest.streams import StreamMapperError, StreamSeqGate
from moex_agent.brokers.tinvest.transport import GrpcAioTransport
from moex_agent.core.enums import SessionProfileName
from moex_agent.core.messages import BarEvent, QuoteEvent
from moex_agent.core.time import MSK, VirtualClock
from moex_agent.runtime.telegram_l2 import TelegramBotApiClient


def test_session_profile_and_interval_helpers() -> None:
    with pytest.raises(ValueError):
        session_profile_at_msk(datetime(2026, 12, 25, 12, 0))

    def at_msk(d_day: int, h: int, m: int = 0) -> datetime:
        return datetime(2026, 12, d_day, h, m, tzinfo=MSK).astimezone(UTC)

    assert session_profile_at_msk(at_msk(25, 6, 59)) == SessionProfileName.EVENING
    assert session_profile_at_msk(at_msk(25, 7, 0)) == SessionProfileName.MORNING
    assert session_profile_at_msk(at_msk(25, 9, 59)) == SessionProfileName.MORNING
    assert session_profile_at_msk(at_msk(25, 10, 0)) == SessionProfileName.MAIN
    assert session_profile_at_msk(at_msk(25, 18, 39)) == SessionProfileName.MAIN
    assert session_profile_at_msk(at_msk(25, 18, 40)) == SessionProfileName.EVENING
    assert session_profile_at_msk(at_msk(26, 12, 0)) == SessionProfileName.WEEKEND

    assert interval_for_timeframe("1m")[1] == 60
    assert interval_for_timeframe("5m")[1] == 300
    assert interval_for_timeframe("1h")[1] == 3600
    assert interval_for_timeframe("1d")[1] == 86400
    with pytest.raises(ValueError):
        interval_for_timeframe("3d")


def _qprice(v: float) -> common_pb2.Quotation:
    whole = int(v)
    nano = round((v - whole) * 1_000_000_000)
    return common_pb2.Quotation(units=whole, nano=nano)


def _hc(
    *,
    minute: int,
    open_p: float = 100.0,
    close_p: float = 101.0,
    high_p: float | None = None,
    vol: int = 500,
    complete: bool = True,
    with_time: bool = True,
) -> Any:
    kw: dict[str, Any] = {}
    if with_time:
        ts = datetime(2026, 12, 25, 10, minute, tzinfo=UTC)
        t = Timestamp()
        t.FromDatetime(ts)
        kw["time"] = t
    hi = high_p if high_p is not None else max(open_p, close_p) + 1.0
    return marketdata_pb2.HistoricCandle(
        open=_qprice(open_p),
        close=_qprice(close_p),
        high=_qprice(hi),
        low=_qprice(min(open_p, close_p) - 1.0),
        volume=vol,
        is_complete=complete,
        **kw,
    )


class _FakeUnaryCandles:
    def __init__(self, candles: list[Any]) -> None:
        self.candles = candles
        self.last_req: Any = None

    async def unary(self, **kwargs: Any) -> Any:
        self.last_req = kwargs["request"]
        assert kwargs["method"] == "GetCandles"
        return marketdata_pb2.GetCandlesResponse(candles=self.candles)


def _spec() -> CandleInstrumentSpec:
    return CandleInstrumentSpec(
        instrument_uid="uid-sber",
        ticker="SBER",
        class_code="TQBR",
        lot_size=1,
        timeframe="1m",
        interval=marketdata_pb2.CANDLE_INTERVAL_1_MIN,
        bar_seconds=60,
    )


def test_fetch_closed_candles_filters_and_pit_fields() -> None:
    clock = VirtualClock(datetime(2026, 12, 26, 0, 0, tzinfo=UTC), initial_mono_ns=10**12)
    candles = [
        _hc(minute=1, vol=500),
        _hc(minute=2, complete=False),
        _hc(minute=3, open_p=100.0, close_p=99.0, high_p=90.0),
        _hc(minute=4, vol=0),
        _hc(minute=5, with_time=False),
    ]
    fu = _FakeUnaryCandles(candles)
    out = asyncio.run(
        fetch_closed_candles_once(
            cast(Any, fu),
            _spec(),
            from_ts=datetime(2026, 12, 25, 9, 0, tzinfo=UTC),
            to_ts=datetime(2026, 12, 25, 11, 0, tzinfo=UTC),
            clock=clock,
            seq_start=10,
        )
    )
    assert len(out) == 2
    assert out[0].ingest_seq == 10 and out[1].ingest_seq == 11
    assert out[0].volume_lots == 500 and not out[0].is_stale
    assert out[1].volume_lots == 0 and out[1].is_stale
    assert out[0].available_ts == out[0].end_ts + timedelta(milliseconds=out[0].feed_delay_ms)
    assert out[0].available_ts >= out[0].end_ts
    assert out[0].end_ts == out[0].start_ts + timedelta(seconds=60)
    assert getattr(fu.last_req, "from").ToDatetime(tzinfo=UTC) == datetime(
        2026, 12, 25, 9, 0, tzinfo=UTC
    )


def test_closed_candles_poller_dedups_and_limits_bootstrap() -> None:
    clk = VirtualClock(datetime(2026, 12, 26, 0, 0, tzinfo=UTC), initial_mono_ns=10**12)
    batch = [_hc(minute=i) for i in range(20)]
    fu = _FakeUnaryCandles(batch)
    poller = TInvestClosedCandlesPoller(
        cast(Any, fu),
        [_spec()],
        poll_interval_seconds=0.02,
        history_window_minutes=180,
        max_bootstrap_per_instrument=5,
        clock=clk,
    )
    stop = asyncio.Event()

    async def run() -> list[BarEvent]:
        received: list[BarEvent] = []

        async def consumer() -> None:
            async for b in poller.stream(stop):
                received.append(b)

        task = asyncio.create_task(consumer())
        try:
            for _ in range(50):
                if len(received) >= 5:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.15)
            assert len(received) == 5, f"expected 5 bootstrap bars then dedup, got {len(received)}"
            assert len({b.start_ts for b in received}) == 5

            batch.append(_hc(minute=21, vol=999))
            for _ in range(50):
                if len(received) >= 6:
                    break
                await asyncio.sleep(0.01)
            assert len(received) == 6
            assert received[-1].volume_lots == 999
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=2.0)
        return received

    res = asyncio.run(run())
    assert len(res) == 6


def test_closed_candles_poller_validations() -> None:
    with pytest.raises(ValueError):
        TInvestClosedCandlesPoller(cast(Any, object()), [])
    with pytest.raises(ValueError):
        TInvestClosedCandlesPoller(cast(Any, object()), [_spec()], poll_interval_seconds=0)
    with pytest.raises(ValueError):
        TInvestClosedCandlesPoller(cast(Any, object()), [_spec(), _spec()])


def test_merge_event_streams_merges_and_fails_loud() -> None:
    async def s1() -> Any:
        yield "a"
        yield "b"

    async def s2() -> Any:
        yield "x"

    async def run_merge() -> list[Any]:
        stop = asyncio.Event()
        got: list[Any] = []
        async for item in merge_event_streams([s1(), s2()], stop_event=stop):
            got.append(item)
            if len(got) == 3:
                stop.set()
        return sorted(got)

    assert asyncio.run(run_merge()) == ["a", "b", "x"]

    async def bad_s() -> Any:
        yield "1"
        raise RuntimeError("source exploded")

    async def run_err() -> None:
        stop = asyncio.Event()
        async for _item in merge_event_streams([bad_s()], stop_event=stop):
            continue

    with pytest.raises(RuntimeError, match="source exploded"):
        asyncio.run(asyncio.wait_for(run_err(), timeout=3.0))
    with pytest.raises(ValueError):
        asyncio.run(merge_event_streams([], stop_event=asyncio.Event(), max_buffer=0).__anext__())


def test_unary_quotes_stream_handles_none_and_errors() -> None:
    q = QuoteEvent(
        instrument_uid="u1",
        ticker="T1",
        class_code="TQBR",
        bid_price=Decimal("10"),
        ask_price=Decimal("11"),
        trading_status="SECURITY_TRADING_STATUS_NORMAL_TRADING",
        session_profile=SessionProfileName.MAIN,
        orderbook_consistent=False,
        recv_ts=datetime.now(UTC),
        mono_ns=100,
        stream_id="u",
        trace_id="q-trace-000001",
    )

    class _Md:
        async def get_latest_quote(self, uid: str, cc: str) -> Any:
            if uid == "bad":
                raise RuntimeError("rpc fail")
            if uid == "none":
                return None
            return q

    async def drive() -> list[Any]:
        stop = asyncio.Event()
        out: list[Any] = []
        async for item in unary_quotes_stream(
            _Md(),
            [("bad", "TQBR"), ("none", "TQBR"), ("u1", "TQBR")],
            stop_event=stop,
            poll_interval_seconds=0.01,
        ):
            out.append(item)
            stop.set()
        return out

    res = asyncio.run(drive())
    assert len(res) == 1


class _FakeIngestorForStream:
    def __init__(self) -> None:
        self.gate = StreamSeqGate()
        self.order_calls: list[tuple[int, Decimal | None]] = []
        self.trade_calls = 0
        self.flush_calls = 0
        self.stop: asyncio.Event | None = None
        self.target_orders = 2

    async def ingest_order_state(
        self,
        msg: Any,
        *,
        source_seq: int | None = None,
        reported_cumulative_commission_rub: Decimal | None = None,
        **kw: Any,
    ) -> None:
        self.order_calls.append((int(source_seq or 0), reported_cumulative_commission_rub))
        if len(self.order_calls) >= self.target_orders and self.stop is not None:
            self.stop.set()

    async def ingest_trades(self, msg: Any, *, source_seq: int | None = None) -> None:
        self.trade_calls += 1
        if self.trade_calls >= 1 and self.stop is not None:
            self.stop.set()

    async def flush_pending_trades(self) -> int:
        self.flush_calls += 1
        return 0


class _FakeStreamTransport:
    def __init__(
        self, batches: list[list[Any]], open_stream_error: Exception | None = None
    ) -> None:
        self.batches = batches
        self.open_calls = 0
        self.open_stream_error = open_stream_error

    def open_unary_stream(self, **kwargs: Any) -> Any:
        idx = self.open_calls
        self.open_calls += 1

        async def gen():
            if idx < len(self.batches):
                for m in self.batches[idx]:
                    yield m
            if self.open_stream_error is not None and idx == 0:
                raise self.open_stream_error
            await asyncio.sleep(0.05)

        return gen()

    async def unary(self, **kwargs: Any) -> Any:
        assert kwargs["method"] == "GetSandboxOrderState"
        return orders_pb2.OrderState(
            executed_commission=common_pb2.MoneyValue(currency="rub", units=1, nano=500_000_000)
        )


def _order_frame(order_id: str, *, lots_exec: int = 0, direction: int = 1) -> Any:
    resp = orders_pb2.OrderStateStreamResponse()
    resp.order_state.order_id = order_id
    resp.order_state.account_id = "SB-ACC"
    resp.order_state.lots_executed = lots_exec
    resp.order_state.direction = direction
    resp.order_state.execution_report_status = (
        orders_pb2.EXECUTION_REPORT_STATUS_FILL
        if lots_exec > 0
        else orders_pb2.EXECUTION_REPORT_STATUS_NEW
    )
    return resp


def test_order_state_stream_loop_reconnect_seq_reset_and_commission_lookup() -> None:
    frame_sub = orders_pb2.OrderStateStreamResponse(subscription=orders_pb2.SubscriptionResponse())
    frame_order = _order_frame("ex-order-1", lots_exec=1)
    tr = _FakeStreamTransport(
        [[frame_sub], [frame_order]], open_stream_error=RuntimeError("conn reset")
    )
    ingestor = _FakeIngestorForStream()
    ingestor.stop = asyncio.Event()
    stats = StreamLoopStats()
    asyncio.run(
        asyncio.wait_for(
            run_order_state_stream_loop(
                cast(GrpcAioTransport, tr),
                cast(Any, ingestor),
                account_id="SB-ACC",
                stop_event=ingestor.stop,
                stats=stats,
                reconnect_delay_s=0.01,
            ),
            timeout=3.0,
        )
    )
    assert stats.connections_opened == 2
    assert stats.rpc_errors == 1
    assert [c[0] for c in ingestor.order_calls] == [1, 1]
    assert ingestor.order_calls[-1][1] == Decimal("1.5")


def test_order_state_stream_mapper_error_skipped_without_reconnect() -> None:
    bad_frame = _order_frame("bad", direction=0)
    good_frame = _order_frame("ok1")

    class _MapperFailIngestor(_FakeIngestorForStream):
        async def ingest_order_state(self, msg: Any, **kw: Any) -> None:
            if len(self.order_calls) == 0:
                self.order_calls.append((int(kw.get("source_seq") or 0), None))
                raise StreamMapperError("BAD_FRAME", "simulated")
            await super().ingest_order_state(msg, **kw)

    tr = _FakeStreamTransport([[bad_frame, good_frame]], open_stream_error=None)
    ing = _MapperFailIngestor()
    ing.stop = asyncio.Event()
    ing.target_orders = 1
    stats = StreamLoopStats()
    asyncio.run(
        asyncio.wait_for(
            run_order_state_stream_loop(
                cast(GrpcAioTransport, tr),
                cast(Any, ing),
                account_id="SB-ACC",
                stop_event=ing.stop,
                stats=stats,
                reconnect_delay_s=0.01,
                commission_lookup=False,
            ),
            timeout=3.0,
        )
    )
    assert stats.mapper_errors == 1
    assert stats.connections_opened == 1


def test_trades_stream_loop_consumes_and_stops() -> None:
    frame = orders_pb2.TradesStreamResponse(subscription=orders_pb2.SubscriptionResponse())
    tr = _FakeStreamTransport([[frame]])
    ing = _FakeIngestorForStream()
    ing.stop = asyncio.Event()
    stats = StreamLoopStats()
    asyncio.run(
        asyncio.wait_for(
            run_trades_stream_loop(
                cast(GrpcAioTransport, tr),
                cast(Any, ing),
                account_id="SB-ACC",
                stop_event=ing.stop,
                stats=stats,
                reconnect_delay_s=0.01,
            ),
            timeout=3.0,
        )
    )
    assert ing.trade_calls >= 1 and ing.flush_calls >= 1


def test_telegram_get_me_filters_public_fields() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "id": 555,
                    "is_bot": True,
                    "username": "moex_test_bot",
                    "first_name": "Bot",
                    "can_join_groups": True,
                },
            },
        )

    async def run() -> None:
        c = TelegramBotApiClient(
            bot_token=SecretStr("test-token"),
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        try:
            me = await c.get_me()
            assert me == {
                "id": 555,
                "is_bot": True,
                "username": "moex_test_bot",
                "first_name": "Bot",
            }
        finally:
            await c.aclose()

    asyncio.run(run())
