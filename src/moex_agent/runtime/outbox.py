"""Transactional outbox helper, bounded-queue relay and idempotent consumer (DoD №1).

Guarantees:
- ``insert_outbox_event_sql`` is called inside the caller's domain transaction, so business rows
  and their outbox row commit or roll back together. ``dedup_key`` UNIQUE prevents duplicate outbox
  entries on idempotent retries. Headers never carry authorization/token/password keys.
- ``OutboxRelay`` refuses an unbounded ``asyncio.Queue`` (``maxsize == 0``). Claimed rows are NOT
  marked published before ``queue.put`` completes; on a full queue ``asyncio.wait_for`` times out
  (backpressure) and unpublished rows remain in ``outbox_events`` for retry — messages are never
  dropped. Delivery is at-least-once (crash between ``queue.put`` and the published_at UPDATE can
  redeliver), which is handled by consumer dedup and idempotent business keys.
- ``OutboxConsumer`` dedups ``outbox_id`` in a bounded LRU cache and never silently swallows a
  failing handler: after ``max_handler_attempts`` failed attempts it raises ``OutboxConsumerError``.
"""

from __future__ import annotations

import asyncio
import json
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Connection, Engine

from moex_agent.oms.wal import WAL_SYNCHRONOUS_COMMIT_SQL

_FORBIDDEN_HEADER_KEYS = frozenset(
    {"authorization", "token", "password", "Authorization", "api_key", "apikey"}
)


class OutboxError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class OutboxConsumerError(RuntimeError):
    pass


class OutboxMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    outbox_id: int = Field(gt=0)
    topic: str = Field(min_length=1)
    message_key: str | None = None
    payload: dict[str, Any]
    headers: dict[str, Any] = Field(default_factory=dict)
    dedup_key: str | None = None
    attempts: int = Field(default=0, ge=0)


class OutboxPumpStats(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    claimed: int = Field(ge=0)
    published: int = Field(ge=0)
    backpressure_timeouts: int = Field(ge=0)
    remaining_unpublished: int = Field(ge=0)


def insert_outbox_event_sql(
    conn: Connection,
    *,
    topic: str,
    message_key: str | None,
    payload: Mapping[str, Any],
    headers: Mapping[str, Any] | None = None,
    dedup_key: str | None = None,
) -> bool:
    if not topic.strip():
        raise OutboxError("OUTBOX_TOPIC_EMPTY")
    hdrs = dict(headers or {})
    if any(k in _FORBIDDEN_HEADER_KEYS for k in hdrs):
        raise OutboxError("OUTBOX_FORBIDDEN_HEADER_KEY")
    result = conn.execute(
        text(
            "INSERT INTO outbox_events (topic, message_key, payload, headers, dedup_key)"
            " VALUES (:t, :mk, CAST(:p AS jsonb), CAST(:h AS jsonb), :dk)"
            " ON CONFLICT (dedup_key) DO NOTHING"
        ),
        {
            "t": topic,
            "mk": message_key,
            "p": json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, default=str),
            "h": json.dumps(hdrs, ensure_ascii=False, sort_keys=True, default=str),
            "dk": dedup_key,
        },
    )
    return result.rowcount == 1


class OutboxRelay:
    def __init__(
        self,
        engine: Engine,
        *,
        queue: asyncio.Queue[OutboxMessage] | None = None,
        max_queue_size: int = 1000,
        topics: Sequence[str] | None = None,
        batch_size: int = 50,
        poll_interval_seconds: float = 0.05,
        max_attempts: int = 100,
        queue_put_timeout_seconds: float = 0.5,
    ) -> None:
        if queue is not None and queue.maxsize <= 0:
            raise OutboxError("OUTBOX_QUEUE_MUST_BE_BOUNDED")
        if max_queue_size <= 0 or batch_size <= 0 or max_attempts <= 0:
            raise OutboxError(
                "OUTBOX_CONFIG_INVALID", "max_queue_size/batch_size/max_attempts must be > 0"
            )
        if queue_put_timeout_seconds <= 0 or poll_interval_seconds <= 0:
            raise OutboxError("OUTBOX_TIMEOUT_INVALID")
        self.engine = engine
        self.queue: asyncio.Queue[OutboxMessage] = (
            queue if queue is not None else asyncio.Queue(maxsize=max_queue_size)
        )
        self.topics = tuple(topics) if topics is not None else None
        self.batch_size = batch_size
        self.poll_interval_seconds = poll_interval_seconds
        self.max_attempts = max_attempts
        self.queue_put_timeout_seconds = queue_put_timeout_seconds
        self._lock = asyncio.Lock()

    def _claim_batch_sync(self) -> list[OutboxMessage]:
        with self.engine.begin() as conn:
            conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
            sql = (
                "SELECT outbox_id, topic, message_key, payload, headers, dedup_key, attempts"
                " FROM outbox_events WHERE published_at IS NULL AND attempts < :max_a"
            )
            params: dict[str, Any] = {"max_a": self.max_attempts}
            if self.topics is not None:
                if not self.topics:
                    return []
                sql += " AND topic IN :topics"
            sql += " ORDER BY outbox_id ASC LIMIT :bs FOR UPDATE SKIP LOCKED"
            stmt = text(sql)
            if self.topics is not None:
                stmt = stmt.bindparams(bindparam("topics", expanding=True))
                params["topics"] = list(self.topics)
            params["bs"] = self.batch_size
            rows = conn.execute(stmt, params).mappings().all()
            return [
                OutboxMessage(
                    outbox_id=int(r["outbox_id"]),
                    topic=str(r["topic"]),
                    message_key=str(r["message_key"]) if r["message_key"] is not None else None,
                    payload=dict(r["payload"]),
                    headers=dict(r["headers"]),
                    dedup_key=str(r["dedup_key"]) if r["dedup_key"] is not None else None,
                    attempts=int(r["attempts"]),
                )
                for r in rows
            ]

    def _mark_published_sync(self, ids: list[int]) -> None:
        if not ids:
            return
        with self.engine.begin() as conn:
            conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
            conn.execute(
                text(
                    "UPDATE outbox_events SET published_at = statement_timestamp()"
                    " WHERE outbox_id IN :ids AND published_at IS NULL"
                ).bindparams(bindparam("ids", expanding=True)),
                {"ids": ids},
            )

    def _count_unpublished_sync(self) -> int:
        with self.engine.connect() as conn:
            return int(
                conn.execute(
                    text("SELECT count(*)::bigint FROM outbox_events WHERE published_at IS NULL")
                ).scalar_one()
            )

    async def pump_once(self) -> OutboxPumpStats:
        async with self._lock:
            batch = await asyncio.to_thread(self._claim_batch_sync)
            delivered: list[int] = []
            backpressure = 0
            for msg in batch:
                try:
                    await asyncio.wait_for(
                        self.queue.put(msg), timeout=self.queue_put_timeout_seconds
                    )
                    delivered.append(msg.outbox_id)
                except TimeoutError:
                    backpressure += 1
                    break
            await asyncio.to_thread(self._mark_published_sync, delivered)
            remaining = await asyncio.to_thread(self._count_unpublished_sync)
            return OutboxPumpStats(
                claimed=len(batch),
                published=len(delivered),
                backpressure_timeouts=backpressure,
                remaining_unpublished=remaining,
            )

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await self.pump_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Never spin on persistent DB failure; back off for poll interval and retry.
                await _sleep_or_stop(stop_event, max(self.poll_interval_seconds, 0.2))
                continue
            if self.queue.full():
                await _sleep_or_stop(stop_event, self.poll_interval_seconds)
            else:
                await _sleep_or_stop(stop_event, self.poll_interval_seconds)


class OutboxConsumer:
    def __init__(
        self,
        queue: asyncio.Queue[OutboxMessage],
        handler: Callable[[OutboxMessage], Awaitable[None]],
        *,
        dedup_cache_size: int = 10_000,
        max_handler_attempts: int = 3,
        idle_timeout_seconds: float = 0.05,
    ) -> None:
        if dedup_cache_size <= 0 or max_handler_attempts <= 0:
            raise OutboxError("OUTBOX_CONSUMER_CONFIG_INVALID")
        self.queue = queue
        self.handler = handler
        self.dedup_cache_size = dedup_cache_size
        self.max_handler_attempts = max_handler_attempts
        self.idle_timeout_seconds = idle_timeout_seconds
        self._seen: OrderedDict[int, None] = OrderedDict()
        self._attempts_by_id: dict[int, int] = {}
        self.processed_count = 0
        self.duplicate_skipped_count = 0

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            await self.process_one()

    async def process_one(self) -> bool:
        """Process at most one queued item; returns False if queue stayed empty."""
        try:
            msg = await asyncio.wait_for(self.queue.get(), timeout=self.idle_timeout_seconds)
        except TimeoutError:
            return False
        try:
            if msg.outbox_id in self._seen:
                self.duplicate_skipped_count += 1
                self._seen.move_to_end(msg.outbox_id)
                return True
            attempt = self._attempts_by_id.get(msg.outbox_id, 0) + 1
            self._attempts_by_id[msg.outbox_id] = attempt
            try:
                await self.handler(msg)
            except Exception as exc:
                if attempt >= self.max_handler_attempts:
                    raise OutboxConsumerError(
                        f"outbox message {msg.outbox_id} failed {attempt} times: {type(exc).__name__}"
                    ) from exc
                # Retry without losing message: put back into bounded queue (waits if full).
                await self.queue.put(msg)
                return True
            self._seen[msg.outbox_id] = None
            self._seen.move_to_end(msg.outbox_id)
            while len(self._seen) > self.dedup_cache_size:
                self._seen.popitem(last=False)
            self._attempts_by_id.pop(msg.outbox_id, None)
            self.processed_count += 1
            return True
        finally:
            self.queue.task_done()


async def _sleep_or_stop(stop_event: asyncio.Event, seconds: float) -> None:
    with suppress(TimeoutError):
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
