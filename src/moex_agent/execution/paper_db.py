"""DB-coupled paper ExecutionPort: deterministic order_uuid aligned with PostgresWalStore.

Isolated from broker clients. Resting orders are matched asynchronously via the shared
match_limit_order model (same cost, tick, liquidity and participation model as backtest).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import OrderStatus
from moex_agent.core.messages import FillEvent, OrderEvent, OrderIntent, QuoteEvent
from moex_agent.core.ports import ExecutionPort
from moex_agent.core.time import ClockPort, SystemClock
from moex_agent.execution.matching import MatchingInstrumentContext, match_limit_order
from moex_agent.oms.state_machine import (
    apply_fill_lots,
    can_transition,
    status_for_fill_progression,
    transition,
)


def db_paper_order_uuid(intent_id: UUID) -> UUID:
    return deterministic_uuid("paper", f"order:{intent_id}")


@dataclass(frozen=True)
class ActivePaperOrderView:
    intent: OrderIntent
    order_uuid: UUID
    status: OrderStatus
    filled_lots: int

    @property
    def remaining_lots(self) -> int:
        return self.intent.qty_lots - self.filled_lots


@dataclass
class _DbPaperOrder:
    intent: OrderIntent
    order_uuid: UUID
    status: OrderStatus
    filled_lots: int = 0
    last_event: OrderEvent | None = None


class DbPaperExecutor(ExecutionPort):
    """Paper execution adapter for PostgresWalStore/EmsController with DB-stable order_uuid."""

    def __init__(self, *, clock: ClockPort | None = None) -> None:
        self._orders: dict[UUID, _DbPaperOrder] = {}
        self._clock: ClockPort = clock if clock is not None else SystemClock()
        self._fills_produced = 0

    async def submit_order(self, intent: OrderIntent) -> OrderEvent:
        order_uuid = db_paper_order_uuid(intent.intent_id)
        existing = self._orders.get(order_uuid)
        if existing is not None:
            if existing.intent != intent:
                raise ValueError("order_uuid reused with different OrderIntent")
            if existing.last_event is not None:
                return existing.last_event
            raise RuntimeError("Paper order exists without event")

        prev = OrderStatus.SENT
        target = OrderStatus.ACKED
        status = transition(prev, target)
        at = self._clock.now()
        event = OrderEvent(
            event_id=deterministic_uuid("paper", f"db-paper-ack:{intent.intent_id}"),
            trace_id=intent.trace_id,
            order_uuid=order_uuid,
            intent_id=intent.intent_id,
            idempotency_key=intent.idempotency_key,
            from_status=prev,
            to_status=status,
            account_id=intent.account_id,
            exchange_order_id=f"PGPAPER-{intent.intent_id.hex[:16]}",
            order_request_id=str(intent.idempotency_key),
            reason_code="PAPER_ACKNOWLEDGED",
            event_ts=at,
            recv_ts=at,
            mono_ns=0,
            stream_id="paper-db-executor",
        )
        self._orders[order_uuid] = _DbPaperOrder(
            intent=intent,
            order_uuid=order_uuid,
            status=status,
            last_event=event,
        )
        return event

    async def cancel_order(
        self, *, account_id: str, order_uuid: UUID, exchange_order_id: str
    ) -> OrderEvent:
        record = self._orders.get(order_uuid)
        if record is None or record.intent.account_id != account_id:
            raise KeyError(f"Unknown paper order_uuid {order_uuid}")
        if record.status in (
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.EXPIRED,
            OrderStatus.REJECTED,
        ):
            raise ValueError(f"Cannot cancel terminal paper order in {record.status.value}")
        target = OrderStatus.CANCELED
        if not can_transition(record.status, target):
            raise ValueError(f"Cannot transition {record.status.value} to CANCELED")
        prev = record.status
        at = self._clock.now()
        event = OrderEvent(
            event_id=deterministic_uuid(
                "paper", f"db-paper-cancel:{order_uuid}:{record.filled_lots}"
            ),
            trace_id=record.intent.trace_id,
            order_uuid=order_uuid,
            intent_id=record.intent.intent_id,
            idempotency_key=record.intent.idempotency_key,
            from_status=prev,
            to_status=target,
            account_id=record.intent.account_id,
            exchange_order_id=exchange_order_id,
            order_request_id=str(record.intent.idempotency_key),
            reason_code="PAPER_CANCELLED",
            event_ts=at,
            recv_ts=at,
            mono_ns=0,
            stream_id="paper-db-executor",
        )
        record.status = target
        record.last_event = event
        return event

    def active_orders(self) -> tuple[ActivePaperOrderView, ...]:
        return tuple(
            ActivePaperOrderView(
                intent=r.intent,
                order_uuid=r.order_uuid,
                status=r.status,
                filled_lots=r.filled_lots,
            )
            for r in self._orders.values()
            if r.status in (OrderStatus.SENT, OrderStatus.ACKED, OrderStatus.PARTIALLY_FILLED)
        )

    def status_of(self, order_uuid: UUID) -> OrderStatus:
        record = self._orders.get(order_uuid)
        if record is None:
            raise KeyError(str(order_uuid))
        return record.status

    def match_quote(
        self,
        quote: QuoteEvent,
        *,
        context: MatchingInstrumentContext,
        settlement_date: date,
        occurred_at: datetime,
        mono_ns: int,
        remaining_window_volume_shares: Decimal,
        max_quote_age_ms: int,
        quote_age_ms: int,
        participation_limit: Decimal,
        only_order_uuids: set[UUID] | None = None,
    ) -> list[tuple[FillEvent, OrderEvent]]:
        """Match active orders on one quote without mutating DB (caller persists in order)."""
        out: list[tuple[FillEvent, OrderEvent]] = []
        for order_uuid, record in list(self._orders.items()):
            if only_order_uuids is not None and order_uuid not in only_order_uuids:
                continue
            if record.status not in (
                OrderStatus.SENT,
                OrderStatus.ACKED,
                OrderStatus.PARTIALLY_FILLED,
            ):
                continue
            if record.intent.instrument_uid != quote.instrument_uid:
                continue
            remaining = record.intent.qty_lots - record.filled_lots
            if remaining < 1:
                continue
            sequence = self._fills_produced + 1
            partial_intent = record.intent.model_copy(update={"qty_lots": remaining})
            matched = match_limit_order(
                partial_intent,
                order_uuid=order_uuid,
                quote=quote,
                context=context,
                occurred_at=occurred_at,
                mono_ns=mono_ns,
                settlement_date=settlement_date,
                remaining_window_volume_shares=remaining_window_volume_shares,
                max_quote_age_ms=max_quote_age_ms,
                quote_age_ms=quote_age_ms,
                participation_limit=participation_limit,
                fill_sequence=sequence,
            )
            if not matched.matched or matched.fill is None:
                continue
            self._fills_produced += 1
            fill = matched.fill
            new_filled = apply_fill_lots(record.intent.qty_lots, record.filled_lots, fill.qty_lots)
            target = status_for_fill_progression(record.intent.qty_lots, new_filled)
            prev = record.status
            new_status = target if target == prev else transition(prev, target)
            event = OrderEvent(
                event_id=deterministic_uuid("paper", f"db-paper-fev:{fill.trade_id}"),
                trace_id=record.intent.trace_id,
                order_uuid=order_uuid,
                intent_id=record.intent.intent_id,
                idempotency_key=record.intent.idempotency_key,
                from_status=prev,
                to_status=new_status,
                account_id=record.intent.account_id,
                exchange_order_id=record.last_event.exchange_order_id
                if record.last_event is not None
                else None,
                order_request_id=str(record.intent.idempotency_key),
                reason_code="PAPER_FILL",
                event_ts=fill.trade_ts,
                recv_ts=fill.recv_ts,
                mono_ns=mono_ns,
                stream_id="paper-db-executor",
            )
            record.filled_lots = new_filled
            record.status = new_status
            record.last_event = event
            remaining_window_volume_shares = max(
                Decimal("0"),
                remaining_window_volume_shares - Decimal(fill.qty_lots * context.lot_size),
            )
            out.append((fill, event))
        return out

    def expire_due(self, *, at: datetime) -> list[OrderEvent]:
        events: list[OrderEvent] = []
        for order_uuid, record in list(self._orders.items()):
            if record.status not in (
                OrderStatus.SENT,
                OrderStatus.ACKED,
                OrderStatus.PARTIALLY_FILLED,
            ):
                continue
            if record.intent.expires_at > at:
                continue
            prev = record.status
            target = OrderStatus.EXPIRED
            if not can_transition(prev, target):
                continue
            new_status = transition(prev, target)
            event = OrderEvent(
                event_id=deterministic_uuid(
                    "paper", f"db-paper-exp:{order_uuid}:{prev.value}:{at.isoformat()}"
                ),
                trace_id=record.intent.trace_id,
                order_uuid=order_uuid,
                intent_id=record.intent.intent_id,
                idempotency_key=record.intent.idempotency_key,
                from_status=prev,
                to_status=new_status,
                account_id=record.intent.account_id,
                order_request_id=str(record.intent.idempotency_key),
                reason_code="ORDER_TTL_EXPIRED",
                event_ts=at,
                recv_ts=at,
                mono_ns=0,
                stream_id="paper-db-executor",
            )
            record.status = new_status
            record.last_event = event
            events.append(event)
        return events
