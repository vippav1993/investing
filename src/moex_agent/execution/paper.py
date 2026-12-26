"""Own paper execution adapter (spec §6).

Hard isolation: this module NEVER imports a broker client, NEVER holds a broker token, and NEVER
calls broker RPCs. It implements the order registry and state machine on OrderIntent/FillEvent and optional
quote matching shared with backtest (feature flag `paper_quote_matching_enabled=False` by default).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from moex_agent.core.enums import OrderStatus
from moex_agent.core.messages import FillEvent, OrderEvent, OrderIntent, QuoteEvent
from moex_agent.core.ports import ExecutionPort
from moex_agent.execution.matching import MatchingInstrumentContext, match_limit_order
from moex_agent.oms.state_machine import (
    apply_fill_lots,
    status_for_fill_progression,
    transition,
)


class PaperOrderNotFoundError(KeyError):
    def __init__(self, key: str) -> None:
        super().__init__(key)


@dataclass
class _PaperOrder:
    intent: OrderIntent
    order_uuid: UUID
    status: OrderStatus
    filled_lots: int = 0
    last_event: OrderEvent | None = None


class PaperExecutionAdapter(ExecutionPort):
    """Deterministic order-state paper adapter (isolated from broker clients and tokens)."""

    def __init__(self, *, quote_matching_enabled: bool = False) -> None:
        self._quote_matching_enabled = quote_matching_enabled
        self._orders_by_key: dict[UUID, _PaperOrder] = {}
        self._order_key_by_uuid: dict[UUID, UUID] = {}
        self._processed_fill_keys: set[tuple[str, str]] = set()
        self._matching_contexts: dict[str, MatchingInstrumentContext] = {}
        self._generated_fills: list[FillEvent] = []
        self._match_sequence = 0

    async def submit_order(self, intent: OrderIntent) -> OrderEvent:
        existing = self._orders_by_key.get(intent.idempotency_key)
        if existing is not None:
            if existing.intent != intent:
                raise ValueError("idempotency_key reused with different OrderIntent payload")
            if existing.last_event is None:
                raise RuntimeError("Paper order exists without an event record")
            return existing.last_event

        order_uuid = uuid4()
        record = _PaperOrder(intent=intent, order_uuid=order_uuid, status=OrderStatus.CREATED)
        self._orders_by_key[intent.idempotency_key] = record
        self._order_key_by_uuid[order_uuid] = intent.idempotency_key
        return self._move(
            record, OrderStatus.RISK_APPROVED, intent.created_at, "RISK_APPROVED_INTO_PAPER"
        )

    def record_wal_written(self, intent_id: UUID, occurred_at: datetime) -> OrderEvent:
        record = self._find_by_intent(intent_id)
        return self._move(record, OrderStatus.WAL_WRITTEN, occurred_at, "PAPER_LOCAL_WAL")

    def record_sent(self, intent_id: UUID, occurred_at: datetime) -> OrderEvent:
        record = self._find_by_intent(intent_id)
        return self._move(record, OrderStatus.SENT, occurred_at, "PAPER_SENT_INTERNAL")

    def apply_fill(self, fill: FillEvent) -> OrderEvent:
        dedup_key = (fill.account_id, fill.trade_id)
        if dedup_key in self._processed_fill_keys:
            record = self._find_by_uuid(fill.order_uuid)
            if record.last_event is None:
                raise RuntimeError("Missing last event on paper order")
            return record.last_event
        record = self._find_by_uuid(fill.order_uuid)
        new_filled = apply_fill_lots(record.intent.qty_lots, record.filled_lots, fill.qty_lots)
        target_status = status_for_fill_progression(record.intent.qty_lots, new_filled)
        record.filled_lots = new_filled
        self._processed_fill_keys.add(dedup_key)
        return self._move(record, target_status, fill.trade_ts, "PAPER_FILL")

    async def cancel_order(
        self, *, account_id: str, order_uuid: UUID, exchange_order_id: str
    ) -> OrderEvent:
        record = self._find_by_uuid(order_uuid)
        if record.intent.account_id != account_id:
            raise PaperOrderNotFoundError("Order account_id mismatch")
        return self._move(record, OrderStatus.CANCELED, datetime.now(UTC), "PAPER_CANCELED")

    def status_of(self, order_uuid: UUID) -> OrderStatus:
        return self._find_by_uuid(order_uuid).status

    def filled_lots_of(self, order_uuid: UUID) -> int:
        return self._find_by_uuid(order_uuid).filled_lots

    def register_matching_context(self, context: MatchingInstrumentContext) -> None:
        if not self._quote_matching_enabled:
            raise ValueError("Paper quote matching is disabled")
        self._matching_contexts[context.instrument_uid] = context

    @property
    def fills(self) -> tuple[FillEvent, ...]:
        return tuple(self._generated_fills)

    async def on_quote(
        self,
        quote: QuoteEvent,
        *,
        settlement_date: date,
        occurred_at: datetime | None = None,
        remaining_window_volume_shares: Decimal = Decimal("0"),
        max_quote_age_ms: int = 1000,
        quote_age_ms: int = 0,
        participation_limit: Decimal = Decimal("0.05"),
    ) -> list[tuple[FillEvent, OrderEvent]]:
        if not self._quote_matching_enabled:
            raise ValueError("Paper quote matching is disabled")
        context = self._matching_contexts.get(quote.instrument_uid)
        if context is None:
            raise ValueError(f"No paper matching context for {quote.instrument_uid}")
        at = occurred_at if occurred_at is not None else datetime.now(UTC)
        volume_left = remaining_window_volume_shares
        results: list[tuple[FillEvent, OrderEvent]] = []
        for record in list(self._orders_by_key.values()):
            if record.status not in (
                OrderStatus.SENT,
                OrderStatus.ACKED,
                OrderStatus.PARTIALLY_FILLED,
            ):
                continue
            if record.intent.instrument_uid != quote.instrument_uid:
                continue
            remaining_lots = record.intent.qty_lots - record.filled_lots
            if remaining_lots < 1:
                continue
            self._match_sequence += 1
            partial_intent = record.intent.model_copy(update={"qty_lots": remaining_lots})
            matched = match_limit_order(
                partial_intent,
                order_uuid=record.order_uuid,
                quote=quote,
                context=context,
                occurred_at=at,
                mono_ns=quote.mono_ns,
                settlement_date=settlement_date,
                remaining_window_volume_shares=volume_left,
                max_quote_age_ms=max_quote_age_ms,
                quote_age_ms=quote_age_ms,
                participation_limit=participation_limit,
                fill_sequence=self._match_sequence,
            )
            if not matched.matched or matched.fill is None:
                continue
            volume_left = max(
                Decimal("0"), volume_left - Decimal(matched.fill.qty_lots * context.lot_size)
            )
            order_event = self.apply_fill(matched.fill)
            self._generated_fills.append(matched.fill)
            results.append((matched.fill, order_event))
        return results

    def _find_by_intent(self, intent_id: UUID) -> _PaperOrder:
        for record in self._orders_by_key.values():
            if record.intent.intent_id == intent_id:
                return record
        raise PaperOrderNotFoundError(str(intent_id))

    def _find_by_uuid(self, order_uuid: UUID) -> _PaperOrder:
        key = self._order_key_by_uuid.get(order_uuid)
        if key is None:
            raise PaperOrderNotFoundError(str(order_uuid))
        return self._orders_by_key[key]

    def _move(
        self, record: _PaperOrder, target: OrderStatus, at: datetime, reason: str
    ) -> OrderEvent:
        prev = record.status
        new_status = transition(prev, target)
        record.status = new_status
        event = OrderEvent(
            event_id=uuid4(),
            trace_id=record.intent.trace_id,
            order_uuid=record.order_uuid,
            intent_id=record.intent.intent_id,
            idempotency_key=record.intent.idempotency_key,
            from_status=prev,
            to_status=new_status,
            account_id=record.intent.account_id,
            exchange_order_id=None,
            order_request_id=str(record.intent.idempotency_key),
            reason_code=reason,
            recv_ts=at,
            mono_ns=0,
            stream_id="paper-execution",
        )
        record.last_event = event
        return event
