"""Unified long-running paper contour daemon over PostgreSQL.

Single-process composition:
- ``StrategyEngineService`` (bounded queue, transactional signal/decision/outbox commit, DB cursor).
- Periodic ``RuntimeHealthSnapshot`` persistence via ``publish_health_snapshot``. Quote age is
  conservatively max(engine monotonic delta, wall time since last processed quote) — never forced
  to zero; orderbook_consistent and recovery_coordinator_state come unchanged from engine/DB flags.
- Optional ``PeriodicReconcileRunner`` against a real ``BrokerPort`` (skips on broker read outage
  without touching ``last_reconcile_clean_at``; never reconciles a table against itself unless a
  caller explicitly injects such a port).
- Optional L2 outbox card dispatcher: ``OutboxRelay`` + ``OutboxConsumer`` over ``DECISION_OUTBOX_TOPIC``
  issuing cards ONLY for approved L2 decisions on non-expired signals, idempotent across restarts
  via ``autonomy_approvals(signal_id, order_hash, user_id, chat_id)`` lookup; failed Telegram sends
  are revoked by ``TelegramL2Service.issue_and_send`` and counted, never silently approved.
- Optional Telegram L2 callback poller sharing the caller's single ``EmsController`` and resolving
  order bundles from PostgreSQL (no second independent EMS writer in another process).
- Optional ``PaperQuoteMatcher`` bridging ``DbPaperExecutor`` matches into ``PostgresWalStore`` and
  ``PostgresLedgerStore`` on incoming quotes.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterable, Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.engine import Engine

from moex_agent.core.enums import AutonomyLevel, SessionProfileName
from moex_agent.core.messages import BarEvent, QuoteEvent, RiskDecision
from moex_agent.core.signal import Direction, Signal
from moex_agent.core.time import ClockPort, ensure_utc
from moex_agent.execution.ledger_store import PostgresLedgerStore
from moex_agent.execution.matching import MatchingInstrumentContext
from moex_agent.execution.paper_db import DbPaperExecutor
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.risk.limits import RiskLimits
from moex_agent.runtime.outbox import OutboxConsumer, OutboxMessage, OutboxRelay
from moex_agent.runtime.reconcile_loop import PeriodicReconcileError, PeriodicReconcileRunner
from moex_agent.runtime.strategy_service import DECISION_OUTBOX_TOPIC, StrategyEngineService
from moex_agent.runtime.telegram_l2 import (
    L2OrderCard,
    TelegramBotApiClient,
    TelegramL2Error,
    TelegramL2Service,
    start_telegram_l2_poller_task,
)
from moex_agent.runtime.telemetry import publish_health_snapshot

logger = logging.getLogger(__name__)


class PaperQuoteMatcher:
    """Persist paper fills/expirations from DbPaperExecutor into WAL and ledgers on quotes."""

    def __init__(
        self,
        *,
        executor: DbPaperExecutor,
        wal_store: PostgresWalStore,
        ledger_store: PostgresLedgerStore,
        limits: RiskLimits,
        matching_contexts: Mapping[str, MatchingInstrumentContext],
        lot_sizes: Mapping[str, int],
        session_volume_lots: Decimal = Decimal("1000000"),
        clock: ClockPort,
        settlement_date_for: Callable[[datetime], date],
    ) -> None:
        if session_volume_lots <= 0:
            raise ValueError("session_volume_lots must be > 0")
        self._executor = executor
        self._wal = wal_store
        self._ledger = ledger_store
        self._limits = limits
        self._matching = dict(matching_contexts)
        self._lot_sizes = dict(lot_sizes)
        self._session_volume_shares = Decimal(session_volume_lots)
        self._clock = clock
        self._settlement_date_for = settlement_date_for
        self._lock = asyncio.Lock()
        self.fills_persisted_total = 0
        self.expired_orders_total = 0

    async def match_on_quote(self, quote: QuoteEvent) -> int:
        async with self._lock:
            ctx = self._matching.get(quote.instrument_uid)
            if ctx is None or not quote.orderbook_consistent:
                return 0
            now = ensure_utc(self._clock.now())
            mono_ns = self._clock.monotonic_ns()
            quote_age_ms = max(0, int((mono_ns - quote.mono_ns) // 1_000_000))
            profile = (
                self._limits.session_profiles.get(quote.session_profile)
                or self._limits.session_profiles[SessionProfileName.MAIN]
            )
            pairs = self._executor.match_quote(
                quote,
                context=ctx,
                settlement_date=self._settlement_date_for(now),
                occurred_at=now,
                mono_ns=mono_ns,
                remaining_window_volume_shares=Decimal(self._session_volume_shares),
                max_quote_age_ms=profile.max_quote_age_ms,
                quote_age_ms=quote_age_ms,
                participation_limit=profile.max_session_volume_participation,
            )
            for fill, order_event in pairs:
                await self._wal.record_event(order_event)
                await self._ledger.record_fill(fill, lot_size=self._lot_sizes[quote.instrument_uid])
            expired = self._executor.expire_due(at=now)
            for ev in expired:
                await self._wal.record_event(ev)
            self.fills_persisted_total += len(pairs)
            self.expired_orders_total += len(expired)
            return len(pairs)


@dataclass
class L2DispatchStats:
    cards_sent: int = 0
    cards_send_failed: int = 0
    skipped_not_executable: int = 0
    skipped_expired: int = 0
    skipped_duplicate: int = 0
    skipped_whitelist: int = 0
    invalid_payload: int = 0


def build_l2_outbox_card_handler(
    engine: Engine,
    telegram_service: TelegramL2Service,
    bot_client: TelegramBotApiClient,
    *,
    account_id: str,
    recipients: Sequence[tuple[int, int]],
) -> tuple[Callable[[OutboxMessage], Awaitable[None]], L2DispatchStats]:
    """Build an idempotent outbox handler issuing L2 cards only for approved, fresh L2 signals."""
    if not recipients:
        raise ValueError("At least one (user_id, chat_id) L2 recipient pair is required")
    stats = L2DispatchStats()

    async def _already_issued(signal_id: Any, order_hash: str, user_id: int, chat_id: int) -> bool:
        def _q() -> bool:
            with engine.connect() as conn:
                row = conn.execute(
                    text(
                        "SELECT 1 FROM autonomy_approvals"
                        " WHERE signal_id = :sid AND order_hash = :oh"
                        " AND user_id = :uid AND chat_id = :cid LIMIT 1"
                    ),
                    {"sid": signal_id, "oh": order_hash, "uid": user_id, "cid": chat_id},
                ).first()
            return row is not None

        return await asyncio.to_thread(_q)

    async def handler(msg: OutboxMessage) -> None:
        if msg.topic != DECISION_OUTBOX_TOPIC:
            return
        try:
            signal = Signal.model_validate(msg.payload["signal"])
            decision = RiskDecision.model_validate(msg.payload["decision"])
        except (KeyError, ValidationError) as exc:
            stats.invalid_payload += 1
            logger.warning("l2 outbox payload invalid: %s", type(exc).__name__)
            return

        if (
            not decision.approved
            or decision.autonomy != AutonomyLevel.L2
            or decision.limit_price is None
            or decision.qty_lots < 1
            or signal.direction == Direction.FLAT
        ):
            stats.skipped_not_executable += 1
            return
        if ensure_utc(signal.valid_until) <= datetime.now(UTC):
            stats.skipped_expired += 1
            return

        card = L2OrderCard(
            signal_id=signal.signal_id,
            account_id=account_id,
            instrument_uid=signal.instrument_uid,
            ticker=signal.ticker,
            direction=signal.direction,
            qty_lots=decision.qty_lots,
            limit_price=decision.limit_price,
            position_effect=decision.position_effect,
            class_code=signal.class_code,
            rationale_ru=signal.invalidation_note,
            stop_price=signal.invalidation_price,
            ref_price=signal.ref_price,
            horizon_seconds=signal.horizon_seconds,
        )
        for user_id, chat_id in recipients:
            cfg = telegram_service.config
            if user_id not in cfg.allowed_user_ids or chat_id not in cfg.allowed_chat_ids:
                stats.skipped_whitelist += 1
                continue
            if await _already_issued(signal.signal_id, card.approval_hash(), user_id, chat_id):
                stats.skipped_duplicate += 1
                continue
            try:
                await telegram_service.issue_and_send(
                    card=card,
                    user_id=user_id,
                    chat_id=chat_id,
                    send_card_fn=bot_client.send_card,
                    ttl_seconds=60,
                )
                stats.cards_sent += 1
            except TelegramL2Error as exc:
                # issue_and_send revokes an undelivered nonce in DB before raising.
                stats.cards_send_failed += 1
                logger.warning("l2 card delivery failed (%s); nonce revoked if created", exc.code)

    return handler, stats


class PaperDaemonResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    account_id: str
    processed_bars: int = Field(ge=0)
    processed_quotes: int = Field(ge=0)
    signals_emitted: int = Field(ge=0)
    decisions_approved: int = Field(ge=0)
    decisions_rejected: int = Field(ge=0)
    duplicates_skipped: int = Field(ge=0)
    last_ingest_seq: int = Field(ge=0)
    health_snapshots_published: int = Field(ge=0)
    reconcile_runs_completed: int = Field(ge=0)
    reconcile_clean_runs: int = Field(ge=0)
    reconcile_incident_runs: int = Field(ge=0)
    reconcile_broker_unavailable_skips: int = Field(ge=0)
    telegram_poller_enabled: bool
    outbox_dispatcher_enabled: bool
    source_events_ingested: int = Field(ge=0)
    stopped_by: str = Field(min_length=1)
    failed_tasks: list[str]


class PaperDaemon:
    def __init__(
        self,
        strategy_service: StrategyEngineService,
        *,
        health_interval_seconds: float = 5.0,
        reconcile_runner: PeriodicReconcileRunner | None = None,
        quote_matcher: PaperQuoteMatcher | None = None,
        telegram_service: TelegramL2Service | None = None,
        telegram_client: TelegramBotApiClient | None = None,
        telegram_account_id: str | None = None,
        telegram_poll_timeout_s: int = 20,
        l2_card_recipients: Sequence[tuple[int, int]] | None = None,
        stop_when_source_exhausted: bool = False,
        drain_timeout_seconds: float = 10.0,
        graceful_stop_timeout_seconds: float = 5.0,
        run_for_seconds: float | None = None,
        extra_loops: Sequence[Callable[[asyncio.Event], Coroutine[Any, Any, None]]] | None = None,
    ) -> None:
        if not (0 < health_interval_seconds <= 25.0):
            raise ValueError(
                "health_interval_seconds must be in (0, 25] seconds (under 30s stale gate)"
            )
        if (telegram_service is None) != (telegram_client is None):
            raise ValueError("telegram_service and telegram_client must be provided together")
        if not (1 <= telegram_poll_timeout_s <= 25):
            raise ValueError("telegram_poll_timeout_s must be in 1..25")
        if drain_timeout_seconds <= 0 or graceful_stop_timeout_seconds <= 0:
            raise ValueError("drain/stop timeouts must be > 0")
        if run_for_seconds is not None and run_for_seconds <= 0:
            raise ValueError("run_for_seconds must be > 0 or None")
        if l2_card_recipients and telegram_service is None:
            raise ValueError("l2_card_recipients requires telegram_service and telegram_client")

        self.strategy_service = strategy_service
        self.health_interval_seconds = float(health_interval_seconds)
        self.reconcile_runner = reconcile_runner
        self.quote_matcher = quote_matcher
        self.telegram_service = telegram_service
        self.telegram_client = telegram_client
        self.telegram_account_id = telegram_account_id or strategy_service.account_id
        self.telegram_poll_timeout_s = int(telegram_poll_timeout_s)
        self.stop_when_source_exhausted = bool(stop_when_source_exhausted)
        self.drain_timeout_seconds = float(drain_timeout_seconds)
        self.graceful_stop_timeout_seconds = float(graceful_stop_timeout_seconds)
        self.run_for_seconds = run_for_seconds
        self.extra_loops = tuple(extra_loops or ())

        self._l2_card_handler: Callable[[OutboxMessage], Awaitable[None]] | None = None
        self.l2_dispatch_stats: L2DispatchStats | None = None
        self.outbox_relay: OutboxRelay | None = None
        self.outbox_consumer: OutboxConsumer | None = None
        if l2_card_recipients:
            if telegram_service is None or telegram_client is None:
                raise ValueError("telegram_service/telegram_client required for L2 card recipients")
            engine = strategy_service.engine
            handler, stats = build_l2_outbox_card_handler(
                engine,
                telegram_service,
                telegram_client,
                account_id=self.telegram_account_id,
                recipients=l2_card_recipients,
            )
            self._l2_card_handler = handler
            self.l2_dispatch_stats = stats
            self.outbox_relay = OutboxRelay(
                engine,
                topics=[DECISION_OUTBOX_TOPIC],
                max_queue_size=256,
            )
            self.outbox_consumer = OutboxConsumer(self.outbox_relay.queue, handler)

        self._next_ingest_seq = 0
        self.source_events_ingested = 0
        self.health_snapshots_published = 0
        self._last_seen_processed_quotes = 0
        self._last_quote_processed_wall_ns: int | None = None

    async def run(
        self,
        source: AsyncIterable[BarEvent | QuoteEvent] | None,
        stop_event: asyncio.Event,
        *,
        initial_ingest_seq: int | None = None,
    ) -> PaperDaemonResult:
        await self.strategy_service.start()
        self._next_ingest_seq = max(self.strategy_service.last_ingest_seq, initial_ingest_seq or 0)
        internal_stop = asyncio.Event()
        stopped_by = "stop_event"
        failed_tasks: list[str] = []

        async def _request_stop(reason: str) -> None:
            nonlocal stopped_by
            if not internal_stop.is_set():
                stopped_by = reason
                internal_stop.set()

        async def _watch_external() -> None:
            await stop_event.wait()
            await _request_stop("stop_event")

        async def _watch_duration(seconds: float) -> None:
            await asyncio.sleep(seconds)
            await _request_stop("duration_limit")

        async def _on_source_exhausted() -> None:
            if self.stop_when_source_exhausted:
                deadline = time.monotonic() + self.drain_timeout_seconds
                while time.monotonic() < deadline and not self.strategy_service.queue.empty():
                    drained = await self.strategy_service.process_up_to(32)
                    if drained == 0:
                        await asyncio.sleep(0.02)
                await _request_stop("source_exhausted")

        workers: list[asyncio.Task[None]] = [
            asyncio.create_task(
                self.strategy_service.run(internal_stop), name="sd-strategy-engine"
            ),
            asyncio.create_task(self._health_loop(internal_stop), name="sd-health"),
        ]
        if self.reconcile_runner is not None:
            workers.append(
                asyncio.create_task(self._reconcile_loop(internal_stop), name="sd-reconcile")
            )
        if self.telegram_service is not None and self.telegram_client is not None:
            workers.append(
                start_telegram_l2_poller_task(
                    self.telegram_service,
                    self.telegram_client,
                    account_id=self.telegram_account_id,
                    stop_event=internal_stop,
                    poll_timeout_s=self.telegram_poll_timeout_s,
                )
            )
        if self.outbox_relay is not None and self.outbox_consumer is not None:
            workers.append(
                asyncio.create_task(self.outbox_relay.run(internal_stop), name="sd-outbox-relay")
            )
            workers.append(
                asyncio.create_task(
                    self.outbox_consumer.run(internal_stop), name="sd-outbox-consumer"
                )
            )
        if source is not None:
            workers.append(
                asyncio.create_task(
                    self._ingest_loop(source, internal_stop, _on_source_exhausted),
                    name="sd-ingest",
                )
            )
        for idx, loop_fn in enumerate(self.extra_loops):
            workers.append(asyncio.create_task(loop_fn(internal_stop), name=f"sd-extra-{idx}"))

        waiters: list[asyncio.Task[Any]] = [
            asyncio.create_task(_watch_external(), name="sd-ext-stop-waiter")
        ]
        if self.run_for_seconds is not None:
            waiters.append(
                asyncio.create_task(
                    _watch_duration(self.run_for_seconds), name="sd-duration-waiter"
                )
            )
        all_tasks = [*workers, *waiters]
        try:
            while not internal_stop.is_set():
                done, _ = await asyncio.wait(
                    workers, return_when=asyncio.FIRST_COMPLETED, timeout=0.2
                )
                crashed = False
                for task in done:
                    if task.cancelled():
                        continue
                    exc = task.exception()
                    if exc is not None:
                        crashed = True
                        failed_tasks.append(f"{task.get_name()}:{type(exc).__name__}")
                        logger.error(
                            "paper daemon worker %s failed: %s",
                            task.get_name(),
                            type(exc).__name__,
                        )
                if crashed:
                    stopped_by = "task_failure"
                    internal_stop.set()

            if workers:
                _done_w, pending_w = await asyncio.wait(
                    workers, timeout=self.graceful_stop_timeout_seconds
                )
                for task in pending_w:
                    task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
        finally:
            internal_stop.set()
            for w in waiters:
                w.cancel()
            await asyncio.gather(*all_tasks, return_exceptions=True)

        svc = self.strategy_service
        rec_stats = self.reconcile_runner.stats if self.reconcile_runner is not None else None
        return PaperDaemonResult(
            account_id=svc.account_id,
            processed_bars=svc.processed_bars,
            processed_quotes=svc.processed_quotes,
            signals_emitted=svc.signals_emitted,
            decisions_approved=svc.decisions_approved,
            decisions_rejected=svc.decisions_rejected,
            duplicates_skipped=svc.duplicates_skipped,
            last_ingest_seq=svc.last_ingest_seq,
            health_snapshots_published=self.health_snapshots_published,
            reconcile_runs_completed=rec_stats.runs_completed if rec_stats else 0,
            reconcile_clean_runs=rec_stats.clean_runs if rec_stats else 0,
            reconcile_incident_runs=rec_stats.incident_runs if rec_stats else 0,
            reconcile_broker_unavailable_skips=(
                rec_stats.broker_unavailable_skips if rec_stats else 0
            ),
            telegram_poller_enabled=self.telegram_service is not None,
            outbox_dispatcher_enabled=self.outbox_relay is not None,
            source_events_ingested=self.source_events_ingested,
            stopped_by=stopped_by,
            failed_tasks=failed_tasks,
        )

    async def _ingest_loop(
        self,
        source: AsyncIterable[BarEvent | QuoteEvent],
        stop: asyncio.Event,
        on_source_exhausted: Callable[[], Awaitable[None]],
    ) -> None:
        async for event in source:
            if stop.is_set():
                break
            self._next_ingest_seq += 1
            seq_event = event.model_copy(update={"ingest_seq": self._next_ingest_seq})
            await self.strategy_service.ingest(seq_event)
            self.source_events_ingested += 1
            if self.quote_matcher is not None and isinstance(seq_event, QuoteEvent):
                await self.quote_matcher.match_on_quote(seq_event)
        if not stop.is_set():
            await on_source_exhausted()

    async def _health_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            pq = self.strategy_service.processed_quotes
            if pq != self._last_seen_processed_quotes:
                self._last_seen_processed_quotes = pq
                self._last_quote_processed_wall_ns = time.monotonic_ns()
            base = await asyncio.to_thread(self.strategy_service.build_health_snapshot)
            qa_ms = base.monotonic_quote_age_ms
            if self._last_quote_processed_wall_ns is not None:
                wall_age = Decimal(
                    max(0, (time.monotonic_ns() - self._last_quote_processed_wall_ns) // 1_000_000)
                )
                qa_ms = max(qa_ms, wall_age)
            snap = base.model_copy(update={"monotonic_quote_age_ms": qa_ms})
            await publish_health_snapshot(
                self.strategy_service.engine,
                snap,
                occurred_at=datetime.now(UTC),
            )
            self.health_snapshots_published += 1
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self.health_interval_seconds)

    async def _reconcile_loop(self, stop: asyncio.Event) -> None:
        runner = self.reconcile_runner
        if runner is None:
            raise ValueError("reconcile_runner is required for _reconcile_loop")
        while not stop.is_set():
            try:
                await runner.reconcile_once()
            except PeriodicReconcileError as exc:
                logger.warning("periodic reconcile skipped (%s)", exc.code)
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=runner.interval_seconds)
