from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import OrderStatus
from moex_agent.core.messages import OrderEvent, OrderIntent, RiskDecision
from moex_agent.core.ports import ExecutionPort
from moex_agent.core.signal import Signal
from moex_agent.core.time import ClockPort, SystemClock
from moex_agent.oms.state_machine import can_transition, transition
from moex_agent.risk.approvals import compute_order_approval_hash
from moex_agent.risk.kernel import OrderIntentLineage


class EmsError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class WalStore(Protocol):
    async def save_signal_and_decision(self, signal: Signal, decision: RiskDecision) -> None: ...

    async def commit_intent(
        self,
        intent: OrderIntent,
        decision: RiskDecision,
        lineage: OrderIntentLineage | None = None,
    ) -> None: ...

    async def is_committed(self, intent: OrderIntent) -> bool: ...

    async def record_event(self, event: OrderEvent) -> None: ...


ApprovalConsumer = Callable[[UUID, int, int, str, datetime], Awaitable[bool]]


class EmsSubmitResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: Literal["EXECUTED_PATH", "L2_REJECTED", "RISK_REJECTED"]
    final_status: OrderStatus | None = None
    last_event: OrderEvent | None = None


class EmsController:
    def __init__(
        self,
        *,
        executor: ExecutionPort,
        wal_store: WalStore,
        approval_consumer: ApprovalConsumer | None,
        clock: ClockPort | None = None,
        l2_identity: tuple[int, int] | None = None,
    ) -> None:
        self.executor = executor
        self.wal_store = wal_store
        self.approval_consumer = approval_consumer
        self.clock = clock if clock is not None else SystemClock()
        self.l2_identity = l2_identity

    async def submit(
        self,
        *,
        signal: Signal,
        decision: RiskDecision,
        intent: OrderIntent,
        approval_nonce: UUID | None = None,
        lineage: OrderIntentLineage | None = None,
    ) -> EmsSubmitResult:
        if not decision.approved:
            return EmsSubmitResult(outcome="RISK_REJECTED")
        self._validate_intent_matches_decision(signal, decision, intent)
        await self.wal_store.save_signal_and_decision(signal, decision)
        if decision.autonomy.value == "L2":
            if approval_nonce is None or self.approval_consumer is None or self.l2_identity is None:
                raise EmsError(
                    "L2_APPROVAL_REQUIRED",
                    "L2 order requires nonce consumer and whitelist identity",
                )
            order_hash = compute_order_approval_hash(
                instrument_uid=intent.instrument_uid,
                direction=signal.direction,
                qty_lots=intent.qty_lots,
                limit_price=intent.limit_price,
                account_id=intent.account_id,
                signal_id=signal.signal_id,
            )
            now = self.clock.now()
            consumed = await self.approval_consumer(
                approval_nonce, self.l2_identity[0], self.l2_identity[1], order_hash, now
            )
            if not consumed:
                return EmsSubmitResult(outcome="L2_REJECTED")

        status = transition(OrderStatus.CREATED, OrderStatus.RISK_APPROVED)
        await self.wal_store.commit_intent(intent, decision, lineage)
        if not await self.wal_store.is_committed(intent):
            raise EmsError("WAL_NOT_COMMITTED", "Executor WAL callback did not commit order")
        status = transition(status, OrderStatus.WAL_WRITTEN)
        status = await self._advance(
            status, OrderStatus.SENT, intent, "NETWORK_SEND_BEGIN", record=True
        )

        try:
            broker_event = await self.executor.submit_order(intent)
        except Exception:
            status = transition(status, OrderStatus.SUBMISSION_UNKNOWN)
            event = self._event(
                intent=intent,
                order_uuid=deterministic_uuid("paper", f"order:{intent.intent_id}"),
                from_status=OrderStatus.SENT,
                to_status=status,
                reason="EMS_EXECUTOR_EXCEPTION_UNKNOWN",
            )
            await self.wal_store.record_event(event)
            return EmsSubmitResult(outcome="EXECUTED_PATH", final_status=status, last_event=event)

        self._validate_broker_event(intent, broker_event)
        rpc_recorder = getattr(self.wal_store, "record_broker_rpc_outcome", None)
        if rpc_recorder is not None:
            status = await rpc_recorder(broker_event)
            return EmsSubmitResult(
                outcome="EXECUTED_PATH", final_status=status, last_event=broker_event
            )
        if not can_transition(status, broker_event.to_status):
            raise EmsError("BROKER_EVENT_INVALID_TRANSITION", "Broker event violates OMS FSM")
        status = transition(status, broker_event.to_status)
        await self.wal_store.record_event(broker_event)
        return EmsSubmitResult(
            outcome="EXECUTED_PATH", final_status=status, last_event=broker_event
        )

    async def cancel(
        self,
        *,
        account_id: str,
        order_uuid: UUID,
        exchange_order_id: str,
        current_status: OrderStatus,
    ) -> OrderEvent:
        event = await self.executor.cancel_order(
            account_id=account_id, order_uuid=order_uuid, exchange_order_id=exchange_order_id
        )
        if event.to_status != OrderStatus.CANCELED:
            raise EmsError("CANCEL_TRANSITION_INVALID", "Cancel event must target CANCELED")
        rpc_recorder = getattr(self.wal_store, "record_broker_rpc_outcome", None)
        if rpc_recorder is not None:
            await rpc_recorder(event)
            return event
        if not can_transition(current_status, OrderStatus.CANCELED):
            raise EmsError(
                "CANCEL_TRANSITION_INVALID", "Cancel event is incompatible with local FSM"
            )
        await self.wal_store.record_event(event)
        return event

    async def _advance(
        self,
        status: OrderStatus,
        target: OrderStatus,
        intent: OrderIntent,
        reason: str,
        *,
        record: bool = True,
    ) -> OrderStatus:
        new_status = transition(status, target)
        if record:
            event = self._event(
                intent=intent,
                order_uuid=deterministic_uuid("paper", f"order:{intent.intent_id}"),
                from_status=status,
                to_status=target,
                reason=reason,
            )
            await self.wal_store.record_event(event)
        return new_status

    def _event(
        self,
        *,
        intent: OrderIntent,
        order_uuid: UUID,
        from_status: OrderStatus,
        to_status: OrderStatus,
        reason: str,
    ) -> OrderEvent:
        now = self.clock.now()
        return OrderEvent(
            event_id=deterministic_uuid(
                "paper", f"ems:{order_uuid}:{from_status}:{to_status}:{now.isoformat()}"
            ),
            event_ts=now,
            recv_ts=now,
            mono_ns=self.clock.monotonic_ns(),
            stream_id="ems",
            trace_id=intent.trace_id,
            order_uuid=order_uuid,
            intent_id=intent.intent_id,
            idempotency_key=intent.idempotency_key,
            from_status=from_status,
            to_status=to_status,
            account_id=intent.account_id,
            reason_code=reason,
        )

    @staticmethod
    def _validate_intent_matches_decision(
        signal: Signal, decision: RiskDecision, intent: OrderIntent
    ) -> None:
        if (
            intent.signal_id != signal.signal_id
            or decision.signal_id != signal.signal_id
            or intent.qty_lots != decision.qty_lots
            or intent.limit_price != decision.limit_price
            or intent.position_effect != decision.position_effect
        ):
            raise EmsError("INTENT_RISK_MISMATCH", "OrderIntent differs from approved RiskDecision")

    @staticmethod
    def _validate_broker_event(intent: OrderIntent, event: OrderEvent) -> None:
        if (
            event.intent_id != intent.intent_id
            or event.idempotency_key != intent.idempotency_key
            or event.account_id != intent.account_id
        ):
            raise EmsError(
                "BROKER_EVENT_IDENTITY_MISMATCH", "Broker event belongs to another order intent"
            )
