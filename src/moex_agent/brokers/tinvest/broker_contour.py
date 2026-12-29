"""Live T-Invest (sandbox-capable) market/order/trade stream loops for the unified daemon.

Composition blocks verified against live sandbox on 2026-12-25/26:
- ``fetch_closed_candles_once`` / ``TInvestClosedCandlesPoller`` use unary ``MarketDataService/GetCandles``
  and yield ONLY ``HistoricCandle.is_complete == True`` bars (works on sandbox even outside exchange
  hours, unlike push-only ``MarketDataStream`` at night). ``HistoricCandle.volume`` is in LOTS per
  pinned ``marketdata.proto``; OHLC are per 1 instrument. ``available_ts`` is derived from real
  receive time (never earlier than candle end) so decisions on fetched bars have honest availability.
- ``run_order_state_stream_loop`` / ``run_trades_stream_loop`` consume ``OrdersStreamService``
  ``OrderStateStream`` / ``TradesStream`` through ``GrpcAioTransport.open_unary_stream`` into the
  existing ``PostgresOrderStreamIngestor`` (same gate stream_id format, explicit ``gate.on_connect``
  on every reconnect and ``gate.on_disconnect`` on exit, per-frame ``StreamMapperError`` skip without
  killing stream, RPC errors reconnect after interruptible backoff). On filled/partially filled
  order-state frames with ``commission_lookup=True`` cumulative ``executed_commission`` is read via
  ``GetSandboxOrderState`` and passed to ``ingest_order_state`` — never guessed.
- ``make_broker_wal_guard`` runs synchronously inside ``TInvestSandboxExecutionAdapter.submit_order``
  right before broker RPC (after WAL commit): verifies order row + ``wal_committed_at`` in DB and
  inserts ``cash_reservations`` ACTIVE row for BUY orders (amount = principal * (1 + commission_rate),
  explicit parameter from tariff, default sandbox TRADER 5 bps; released/consumed by existing
  WAL/ledger lifecycle). Failures raise before any RPC leaves process.
- ``ensure_opening_cash_from_broker`` records opening ``cash_ledger`` deposit from verified broker
  cash ONLY when local ``cash_ledger`` and ``position_ledger`` for the account are both empty AND
  broker positions are zero; otherwise refuses (never masks existing ledger divergence).

Session profiles follow RiskKernel rules: new entries allowed only in ``main`` session (10:00–18:40 MSK
Mon–Fri); off-hours map conservatively to non-main profiles so kernel vetoes new entries honestly.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.engine import Engine

from moex_agent.brokers.tinvest.gen import marketdata_pb2, orders_pb2
from moex_agent.brokers.tinvest.streams import PostgresOrderStreamIngestor, StreamMapperError
from moex_agent.brokers.tinvest.transport import (
    BrokerProtocolError,
    GrpcAioTransport,
    UnaryTransport,
    money_value_to_decimal,
    quotation_to_decimal,
)
from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import CashEntryType, OrderSide, SessionProfileName
from moex_agent.core.messages import BarEvent, CashLedgerEntry, OrderIntent, QuoteEvent
from moex_agent.core.ports import BrokerPort
from moex_agent.core.time import MSK, ClockPort, SystemClock, ensure_utc
from moex_agent.execution.ledger_store import (
    LedgerStoreError,
    PostgresLedgerStore,
    deterministic_cash_entry_id,
)
from moex_agent.oms.state_machine import InvalidOrderTransitionError
from moex_agent.oms.wal import WAL_SYNCHRONOUS_COMMIT_SQL

logger = logging.getLogger(__name__)

ORDERS_STREAM_SERVICE = "tinkoff.public.invest.api.contract.v1.OrdersStreamService"
SANDBOX_SERVICE = "tinkoff.public.invest.api.contract.v1.SandboxService"
MARKETDATA_SERVICE = "tinkoff.public.invest.api.contract.v1.MarketDataService"

MORNING_START_SEC = 7 * 3600
MAIN_START_SEC = 10 * 3600
MAIN_END_SEC = 18 * 3600 + 40 * 60


class CandleInstrumentSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_uid: str = Field(min_length=1)
    ticker: str = Field(min_length=1)
    class_code: str = Field(min_length=1)
    lot_size: int = Field(gt=0)
    timeframe: str = Field(default="1m", min_length=1)
    interval: int = Field(gt=0)
    bar_seconds: int = Field(default=60, gt=0)
    broker_instrument_id: str | None = Field(default=None, min_length=1)


def interval_for_timeframe(timeframe: str) -> tuple[int, int]:
    """Return (proto CANDLE_INTERVAL_*, bar_seconds) for supported closed-candle timeframes."""
    if timeframe == "1m":
        return int(marketdata_pb2.CANDLE_INTERVAL_1_MIN), 60
    if timeframe == "5m":
        return int(marketdata_pb2.CANDLE_INTERVAL_5_MIN), 300
    if timeframe == "1h":
        return int(marketdata_pb2.CANDLE_INTERVAL_HOUR), 3600
    if timeframe == "1d":
        return int(marketdata_pb2.CANDLE_INTERVAL_DAY), 86400
    raise ValueError(f"unsupported candle timeframe {timeframe!r} (supported: 1m, 5m, 1h, 1d)")


def session_profile_at_msk(dt: datetime) -> SessionProfileName:
    """Conservative Moscow session profile; only main allows new entries in RiskKernel."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("session_profile_at_msk requires timezone-aware datetime")
    local = ensure_utc(dt).astimezone(MSK)
    if local.weekday() >= 5:
        return SessionProfileName.WEEKEND
    secs = local.hour * 3600 + local.minute * 60 + local.second
    if MORNING_START_SEC <= secs < MAIN_START_SEC:
        return SessionProfileName.MORNING
    if MAIN_START_SEC <= secs < MAIN_END_SEC:
        return SessionProfileName.MAIN
    return SessionProfileName.EVENING


def t_plus_1_settlement_date(at: datetime) -> date:
    day = ensure_utc(at).astimezone(MSK).date() + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


async def fetch_closed_candles_once(
    transport: UnaryTransport,
    spec: CandleInstrumentSpec,
    *,
    from_ts: datetime,
    to_ts: datetime,
    clock: ClockPort | None = None,
    timeout_s: float = 15.0,
    seq_start: int = 1,
) -> list[BarEvent]:
    """Fetch one page/range of candles from GetCandles and return complete, valid OHLC bars sorted."""
    if not from_ts < to_ts:
        raise ValueError("from_ts must be < to_ts")
    clk = clock if clock is not None else SystemClock()
    req = marketdata_pb2.GetCandlesRequest(
        instrument_id=spec.broker_instrument_id or spec.instrument_uid,
        interval=cast(Any, spec.interval),
    )
    getattr(req, "from").FromDatetime(ensure_utc(from_ts))
    req.to.FromDatetime(ensure_utc(to_ts))
    resp = await transport.unary(
        service=MARKETDATA_SERVICE,
        method="GetCandles",
        request=req,
        response_type=marketdata_pb2.GetCandlesResponse,
        timeout_s=timeout_s,
    )
    received_at = ensure_utc(clk.now())
    out: list[BarEvent] = []
    seen_starts: set[datetime] = set()
    for c in resp.candles:
        if not bool(c.is_complete) or not c.HasField("time"):
            continue
        st = ensure_utc(c.time.ToDatetime(tzinfo=UTC))
        if st in seen_starts:
            continue
        seen_starts.add(st)
        en = st + timedelta(seconds=spec.bar_seconds)
        raw_delay_ms = max(0, int((received_at - en).total_seconds() * 1000))
        feed_delay_ms = raw_delay_ms
        av = en + timedelta(milliseconds=feed_delay_ms)
        open_p = quotation_to_decimal(c.open)
        high_p = quotation_to_decimal(c.high)
        low_p = quotation_to_decimal(c.low)
        close_p = quotation_to_decimal(c.close)
        if min(open_p, high_p, low_p, close_p) <= 0:
            continue
        if high_p < max(open_p, close_p, low_p) or low_p > min(open_p, close_p, high_p):
            continue
        vol_lots = max(0, int(c.volume))
        try:
            bar = BarEvent(
                instrument_uid=spec.instrument_uid,
                ticker=spec.ticker,
                class_code=spec.class_code,
                timeframe=spec.timeframe,
                start_ts=st,
                end_ts=en,
                feed_delay_ms=feed_delay_ms,
                available_ts=av,
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume_lots=vol_lots,
                is_stale=(vol_lots == 0),
                event_ts=en,
                recv_ts=av,
                mono_ns=clk.monotonic_ns(),
                stream_id="tinvest-getcandles-closed",
                ingest_seq=1,
                trace_id=deterministic_uuid(
                    "strategy", f"bc-candle:{spec.instrument_uid}:{st.isoformat()}"
                ).hex,
            )
        except ValidationError:
            continue
        out.append(bar)
    out.sort(key=lambda b: b.start_ts)
    return [b.model_copy(update={"ingest_seq": seq_start + i}) for i, b in enumerate(out)]


class TInvestClosedCandlesPoller:
    """Poll GetCandles for complete candles and yield each (uid, timeframe, start_ts) once."""

    def __init__(
        self,
        transport: UnaryTransport,
        specs: Sequence[CandleInstrumentSpec],
        *,
        poll_interval_seconds: float = 5.0,
        history_window_minutes: int = 180,
        max_bootstrap_per_instrument: int = 120,
        clock: ClockPort | None = None,
    ) -> None:
        if not specs:
            raise ValueError("CandleInstrumentSpec list must be non-empty")
        if poll_interval_seconds <= 0 or history_window_minutes <= 0:
            raise ValueError("poll_interval_seconds and history_window_minutes must be > 0")
        if max_bootstrap_per_instrument < 1:
            raise ValueError("max_bootstrap_per_instrument must be >= 1")
        keys = {(s.instrument_uid, s.timeframe) for s in specs}
        if len(keys) != len(specs):
            raise ValueError("duplicate (instrument_uid, timeframe) in candle specs")
        self.transport = transport
        self.specs = list(specs)
        self.poll_interval_seconds = float(poll_interval_seconds)
        self.history_window_minutes = int(history_window_minutes)
        self.max_bootstrap_per_instrument = int(max_bootstrap_per_instrument)
        self.clock = clock if clock is not None else SystemClock()
        self.seen: set[tuple[str, str, datetime]] = set()
        self.polls_total = 0
        self.errors_total = 0
        self.emitted_total = 0
        self._bootstrap_completed = False
        self._skipped_bootstrap: set[tuple[str, str, datetime]] = set()

    async def _collect_new_once(self, now: datetime) -> list[BarEvent]:
        window = timedelta(minutes=self.history_window_minutes)
        fresh: list[BarEvent] = []
        skipped_now: set[tuple[str, str, datetime]] = set()
        for spec in self.specs:
            bars = await fetch_closed_candles_once(
                self.transport,
                spec,
                from_ts=now - window,
                to_ts=now,
                clock=self.clock,
            )
            per_inst_new = [
                b
                for b in bars
                if (b.instrument_uid, b.timeframe, b.start_ts) not in self.seen
                and (b.instrument_uid, b.timeframe, b.start_ts) not in self._skipped_bootstrap
            ]
            if (
                not self._bootstrap_completed
                and len(per_inst_new) > self.max_bootstrap_per_instrument
            ):
                keep = per_inst_new[-self.max_bootstrap_per_instrument :]
                for b in per_inst_new[: -self.max_bootstrap_per_instrument]:
                    skipped_now.add((b.instrument_uid, b.timeframe, b.start_ts))
                per_inst_new = keep
            fresh.extend(per_inst_new)
        if not self._bootstrap_completed:
            self._skipped_bootstrap.update(skipped_now)
            self._bootstrap_completed = True
        fresh.sort(key=lambda b: (b.start_ts, b.instrument_uid, b.timeframe))
        return fresh

    async def stream(self, stop_event: asyncio.Event) -> AsyncIterator[BarEvent]:
        while not stop_event.is_set():
            self.polls_total += 1
            try:
                fresh = await self._collect_new_once(ensure_utc(self.clock.now()))
            except Exception as exc:
                self.errors_total += 1
                logger.warning(
                    "GetCandles poll failed (%s); retry next interval", type(exc).__name__
                )
                fresh = []
            for b in fresh:
                if stop_event.is_set():
                    break
                key = (b.instrument_uid, b.timeframe, b.start_ts)
                if key in self.seen:
                    continue
                self.seen.add(key)
                self.emitted_total += 1
                yield b
            if len(self.seen) > 50_000:
                sorted_keys = sorted(self.seen, key=lambda k: k[2])
                self.seen = set(sorted_keys[25_000:])
            with suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.poll_interval_seconds)


async def unary_quotes_stream(
    md: Any,
    instruments: Sequence[tuple[str, str]],
    *,
    stop_event: asyncio.Event,
    poll_interval_seconds: float = 1.0,
) -> AsyncIterator[QuoteEvent]:
    """Poll TInvestMarketData.get_latest_quote for (uid, class_code) pairs (orderbook_consistent=False).

    Unary snapshots carry no broker stream consistency flag, so orderbook_consistent stays False:
    RiskKernel vetoes automated OPEN entries on them, while bars/decisions/health still advance.
    """
    if poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be > 0")
    if not instruments:
        raise ValueError("instruments must be non-empty")
    while not stop_event.is_set():
        for uid, cc in instruments:
            if stop_event.is_set():
                break
            try:
                q = await md.get_latest_quote(uid, cc)
            except Exception as exc:
                logger.warning(
                    "unary GetOrderBook/GetTradingStatus failed for %s (%s)",
                    uid[:8],
                    type(exc).__name__,
                )
                continue
            if q is not None:
                yield q
        with suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=poll_interval_seconds)


async def merge_event_streams(
    streams: Sequence[AsyncIterable[BarEvent | QuoteEvent]],
    *,
    stop_event: asyncio.Event,
    max_buffer: int = 512,
) -> AsyncIterator[BarEvent | QuoteEvent]:
    """Merge multiple async event streams into one bounded queue; fail-loud if a producer crashes."""
    if max_buffer < 1:
        raise ValueError("max_buffer must be >= 1")
    queue: asyncio.Queue[BarEvent | QuoteEvent | None] = asyncio.Queue(maxsize=max_buffer)
    errors: list[str] = []
    tasks: list[asyncio.Task[None]] = []

    async def pump(it: AsyncIterable[BarEvent | QuoteEvent]) -> None:
        try:
            async for item in it:
                if stop_event.is_set():
                    break
                await queue.put(item)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {str(exc)[:120]}")
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(queue.put(None), timeout=0.2)

    for s in streams:
        tasks.append(asyncio.create_task(pump(s), name="merge-pump"))
    try:
        producers_alive = len(tasks)
        while not stop_event.is_set() and producers_alive > 0:
            item = await queue.get()
            if item is None:
                producers_alive -= 1
                continue
            yield item
            if errors:
                raise RuntimeError(f"market source producer failed: {errors[0]}")
        if errors and not stop_event.is_set():
            raise RuntimeError(f"market source producer failed: {errors[0]}")
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@dataclass
class StreamLoopStats:
    loops_started: int = 0
    connections_opened: int = 0
    frames_received: int = 0
    frames_ingested: int = 0
    rpc_errors: int = 0
    mapper_errors: int = 0
    last_error_type: str | None = None


async def _run_stream_loop(
    *,
    label: str,
    stop_event: asyncio.Event,
    reconnect_delay_s: float,
    open_stream: Callable[[], AsyncIterator[Any]],
    on_frame: Callable[[Any, int], Awaitable[None]],
    on_connect: Callable[[], None],
    on_disconnect: Callable[[], None],
    stats: StreamLoopStats,
) -> None:
    while not stop_event.is_set():
        stats.loops_started += 1
        seq = 0
        on_connect()
        try:
            stats.connections_opened += 1
            async for msg in open_stream():
                if stop_event.is_set():
                    break
                stats.frames_received += 1
                seq += 1
                try:
                    await on_frame(msg, seq)
                    stats.frames_ingested += 1
                except StreamMapperError as exc:
                    stats.mapper_errors += 1
                    stats.last_error_type = f"{type(exc).__name__}:{exc.code}"
                except (LedgerStoreError, InvalidOrderTransitionError) as exc:
                    stats.mapper_errors += 1
                    stats.last_error_type = type(exc).__name__
                    logger.warning(
                        "%s frame domain error (%s); skipping frame without reconnect",
                        label,
                        type(exc).__name__,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            stats.rpc_errors += 1
            stats.last_error_type = type(exc).__name__
            logger.warning(
                "%s stream error (%s); reconnecting after backoff",
                label,
                type(exc).__name__,
            )
        finally:
            on_disconnect()
        if not stop_event.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=reconnect_delay_s)


async def run_order_state_stream_loop(
    transport: GrpcAioTransport,
    ingestor: PostgresOrderStreamIngestor,
    *,
    account_id: str,
    stop_event: asyncio.Event,
    stats: StreamLoopStats | None = None,
    reconnect_delay_s: float = 5.0,
    stream_timeout_s: float = 1800.0,
    commission_lookup: bool = True,
) -> None:
    if reconnect_delay_s <= 0 or stream_timeout_s <= 0:
        raise ValueError("reconnect_delay_s and stream_timeout_s must be > 0")
    st_out = stats if stats is not None else StreamLoopStats()
    gate_stream_id = f"order-state:{account_id}"

    def open_stream() -> AsyncIterator[Any]:
        return transport.open_unary_stream(
            service=ORDERS_STREAM_SERVICE,
            method="OrderStateStream",
            request=orders_pb2.OrderStateStreamRequest(accounts=[account_id]),
            response_type=orders_pb2.OrderStateStreamResponse,
            timeout_s=stream_timeout_s,
        )

    async def fetch_exec_comm(order_id: str) -> Decimal | None:
        try:
            st = await transport.unary(
                service=SANDBOX_SERVICE,
                method="GetSandboxOrderState",
                request=orders_pb2.GetOrderStateRequest(
                    account_id=account_id,
                    order_id=order_id,
                    order_id_type=orders_pb2.ORDER_ID_TYPE_EXCHANGE,
                ),
                response_type=orders_pb2.OrderState,
                timeout_s=5.0,
            )
            if st.HasField("executed_commission"):
                return money_value_to_decimal(st.executed_commission)
            return None
        except Exception as exc:
            logger.warning(
                "GetSandboxOrderState commission lookup failed (%s); commission not guessed",
                type(exc).__name__,
            )
            return None

    async def on_frame(msg: Any, seq: int) -> None:
        reported_comm: Decimal | None = None
        if (
            commission_lookup
            and isinstance(msg, orders_pb2.OrderStateStreamResponse)
            and msg.HasField("order_state")
            and int(msg.order_state.lots_executed) > 0
            and msg.order_state.order_id
        ):
            reported_comm = await fetch_exec_comm(str(msg.order_state.order_id))
        await ingestor.ingest_order_state(
            msg, source_seq=seq, reported_cumulative_commission_rub=reported_comm
        )

    await _run_stream_loop(
        label="OrderStateStream",
        stop_event=stop_event,
        reconnect_delay_s=reconnect_delay_s,
        open_stream=open_stream,
        on_frame=on_frame,
        on_connect=lambda: ingestor.gate.on_connect(gate_stream_id),
        on_disconnect=lambda: ingestor.gate.on_disconnect(gate_stream_id),
        stats=st_out,
    )


async def run_trades_stream_loop(
    transport: GrpcAioTransport,
    ingestor: PostgresOrderStreamIngestor,
    *,
    account_id: str,
    stop_event: asyncio.Event,
    stats: StreamLoopStats | None = None,
    reconnect_delay_s: float = 5.0,
    stream_timeout_s: float = 1800.0,
) -> None:
    if reconnect_delay_s <= 0 or stream_timeout_s <= 0:
        raise ValueError("reconnect_delay_s and stream_timeout_s must be > 0")
    st_out = stats if stats is not None else StreamLoopStats()
    gate_stream_id = f"trades:{account_id}"

    def open_stream() -> AsyncIterator[Any]:
        return transport.open_unary_stream(
            service=ORDERS_STREAM_SERVICE,
            method="TradesStream",
            request=orders_pb2.TradesStreamRequest(accounts=[account_id]),
            response_type=orders_pb2.TradesStreamResponse,
            timeout_s=stream_timeout_s,
        )

    async def on_frame(msg: Any, seq: int) -> None:
        await ingestor.ingest_trades(msg, source_seq=seq)
        await ingestor.flush_pending_trades()

    await _run_stream_loop(
        label="TradesStream",
        stop_event=stop_event,
        reconnect_delay_s=reconnect_delay_s,
        open_stream=open_stream,
        on_frame=on_frame,
        on_connect=lambda: ingestor.gate.on_connect(gate_stream_id),
        on_disconnect=lambda: ingestor.gate.on_disconnect(gate_stream_id),
        stats=st_out,
    )


def make_broker_wal_guard(
    engine: Engine,
    *,
    lot_sizes: Mapping[str, int],
    commission_rate: Decimal = Decimal("0.0005"),
    clock: ClockPort | None = None,
) -> Callable[[OrderIntent], None]:
    """Pre-RPC guard: verify WAL commit visible and create BUY cash reservation atomically.

    commission_rate is explicit tariff parameter (sandbox TRADER default 0.0005 = 5 bps matched
    live sandbox block of 276.87 -> 277.008435). Never modifies limits or risk rules.
    """
    if commission_rate < 0:
        raise ValueError("commission_rate must be >= 0")
    clk = clock if clock is not None else SystemClock()
    factor = Decimal("1") + commission_rate

    def guard(intent: OrderIntent) -> None:
        with engine.begin() as conn:
            conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
            row = conn.execute(
                text(
                    "SELECT o.status, o.order_uuid, o.account_id, oi.wal_committed_at"
                    " FROM orders o JOIN order_intents oi ON oi.intent_id = o.intent_id"
                    " WHERE o.intent_id = :iid FOR UPDATE OF o"
                ),
                {"iid": intent.intent_id},
            ).first()
            if row is None or row[3] is None or str(row[0]) not in ("WAL_WRITTEN", "SENT"):
                raise BrokerProtocolError(
                    "WAL_NOT_PERSISTED_BEFORE_RPC",
                    "WAL order/intent not committed before broker RPC",
                )
            if intent.side == OrderSide.BUY:
                lot_size = lot_sizes.get(intent.instrument_uid)
                if lot_size is None or lot_size < 1:
                    raise BrokerProtocolError(
                        "LOT_SIZE_UNKNOWN_FOR_RESERVE",
                        f"No lot_size registered for {intent.instrument_uid}",
                    )
                amount = (
                    intent.limit_price * Decimal(lot_size * intent.qty_lots) * factor
                ).quantize(Decimal("0.000001"))
                conn.execute(
                    text(
                        "INSERT INTO cash_reservations ("
                        " reservation_id, account_id, order_uuid, amount_rub, status, created_at"
                        ") SELECT :rid, :acc, :ou, :amt, 'ACTIVE', :at"
                        " WHERE NOT EXISTS ("
                        "   SELECT 1 FROM cash_reservations WHERE order_uuid = :ou AND status = 'ACTIVE'"
                        " )"
                    ),
                    {
                        "rid": deterministic_uuid("ledger", f"reservation:{row[1]}"),
                        "acc": str(row[2]),
                        "ou": row[1],
                        "amt": amount,
                        "at": ensure_utc(clk.now()),
                    },
                )

    return guard


async def ensure_opening_cash_from_broker(
    engine: Engine,
    broker: BrokerPort,
    *,
    account_id: str,
    clock: ClockPort | None = None,
) -> dict[str, Any]:
    """Seed opening cash_ledger from verified broker cash only on completely clean local ledger."""
    clk = clock if clock is not None else SystemClock()
    b_pos, b_cash = await asyncio.gather(
        broker.fetch_positions(account_id), broker.fetch_cash(account_id)
    )
    nonzero_pos = [p for p in b_pos if int(p.qty_lots) != 0]
    if nonzero_pos:
        raise ValueError(
            "Broker positions are non-zero; refusing auto opening cash sync (would not reflect positions)"
        )
    with engine.connect() as conn:
        cash_rows = int(
            conn.execute(
                text("SELECT count(*) FROM cash_ledger WHERE account_id = :a"),
                {"a": account_id},
            ).scalar_one()
        )
        pos_rows = int(
            conn.execute(
                text("SELECT count(*) FROM position_ledger WHERE account_id = :a"),
                {"a": account_id},
            ).scalar_one()
        )
    if pos_rows > 0:
        raise ValueError("Local position_ledger already non-empty for account; refusing sync")
    if cash_rows > 0:
        return {
            "synced": False,
            "reason": "cash_ledger already populated (idempotent skip, no second deposit)",
            "broker_total_cash_rub": format(b_cash.total_cash_rub, "f"),
        }
    if b_cash.total_cash_rub <= 0:
        return {
            "synced": False,
            "reason": "broker total_cash_rub is zero — nothing to deposit",
            "broker_total_cash_rub": format(b_cash.total_cash_rub, "f"),
        }
    now = ensure_utc(clk.now())
    ledger = PostgresLedgerStore(engine)
    entry = CashLedgerEntry(
        entry_id=deterministic_cash_entry_id(
            f"broker-opening-cash-sync:{account_id}:{format(b_cash.total_cash_rub, 'f')}"
        ),
        trace_id=deterministic_uuid("ledger", f"open-cash-trace:{account_id}").hex,
        account_id=account_id,
        entry_type=CashEntryType.CASH_DEPOSIT,
        amount_rub=b_cash.total_cash_rub,
        settlement_date=now.astimezone(MSK).date(),
        effective_ts=now,
        note="BROKER_OPENING_CASH_SYNC_FROM_VERIFIED_BROKER_READ",
    )
    res = await ledger.record_cash_entry(entry)
    with engine.begin() as conn:
        conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
        append_audit_sqlalchemy(
            conn,
            event_type="broker_opening_cash_sync",
            actor="broker-contour",
            trace_id=deterministic_uuid("ledger", f"open-cash-audit:{account_id}").hex,
            payload={
                "account_id": account_id,
                "amount_rub": format(b_cash.total_cash_rub, "f"),
                "cash_entry_id": str(entry.entry_id),
                "duplicate": res.duplicate,
                "basis": "cash_ledger + position_ledger empty, broker positions zero; verified fetch_cash read",
            },
            occurred_at=now,
        )
    return {
        "synced": not res.duplicate,
        "duplicate": res.duplicate,
        "broker_total_cash_rub": format(b_cash.total_cash_rub, "f"),
        "cash_entry_id": str(entry.entry_id),
    }
