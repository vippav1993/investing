from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

import grpc

from moex_agent.brokers.tinvest.gen import common_pb2, orders_pb2
from moex_agent.brokers.tinvest.transport import (
    BrokerProtocolError,
    UnaryTransport,
    decimal_to_quotation,
)
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import (
    OrderSide,
    OrderStatus,
    OrderTypeKind,
    PriceKind,
    SessionProfileName,
    TimeInForceKind,
)
from moex_agent.core.messages import OrderEvent, OrderIntent
from moex_agent.core.ports import ExecutionPort
from moex_agent.core.time import ClockPort, SystemClock
from moex_agent.execution.policy import ExecutionPolicyError, check_order_execution_constraints
from moex_agent.execution.retry_policy import post_result_requires_submission_unknown

ORDERS_SERVICE = "tinkoff.public.invest.api.contract.v1.OrdersService"
SANDBOX_SERVICE = "tinkoff.public.invest.api.contract.v1.SandboxService"

_TIF_MAP = {
    TimeInForceKind.DAY: orders_pb2.TIME_IN_FORCE_DAY,
    TimeInForceKind.IOC: orders_pb2.TIME_IN_FORCE_FILL_AND_KILL,
    TimeInForceKind.FOK: orders_pb2.TIME_IN_FORCE_FILL_OR_KILL,
}
_PRICE_TYPE_MAP = {
    PriceKind.CURRENCY: common_pb2.PRICE_TYPE_CURRENCY,
    PriceKind.POINT: common_pb2.PRICE_TYPE_POINT,
}
_BUSINESS_CODE_RE = re.compile(r"\b(300\d{2}|301\d{2}|302\d{2}|400\d{2}|800\d{2}|900\d{2})\b")


class BrokerRpcError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class _TInvestExecution(ExecutionPort):
    def __init__(
        self,
        transport: UnaryTransport,
        *,
        wal_guard: Callable[[OrderIntent], None],
        tick_for: Callable[[str], Decimal],
        session_resolver: Callable[[datetime], SessionProfileName],
        clock: ClockPort | None = None,
        post_timeout_s: float = 1.5,
        cancel_timeout_s: float = 1.5,
        broker_id_for: Callable[[str], str] | None = None,
        service: str,
        post_method: str,
        cancel_method: str,
    ) -> None:
        self.transport = transport
        self.wal_guard = wal_guard
        self.tick_for = tick_for
        self.session_resolver = session_resolver
        self.clock = clock if clock is not None else SystemClock()
        self.post_timeout_s = post_timeout_s
        self.cancel_timeout_s = cancel_timeout_s
        self.broker_id_for = broker_id_for
        self.service = service
        self.post_method = post_method
        self.cancel_method = cancel_method
        self._order_context_by_uuid: dict[UUID, tuple[OrderIntent, str | None]] = {}

    async def submit_order(self, intent: OrderIntent) -> OrderEvent:
        self.wal_guard(intent)
        try:
            tick = self.tick_for(intent.instrument_uid)
            check_order_execution_constraints(
                intent,
                session_profile=self.session_resolver(self.clock.now()),
                min_price_increment=tick,
            )
        except ExecutionPolicyError as exc:
            raise BrokerProtocolError(
                exc.code, "Order rejected locally by execution policy"
            ) from None

        request = orders_pb2.PostOrderRequest(
            quantity=intent.qty_lots,
            price=decimal_to_quotation(intent.limit_price),
            direction=orders_pb2.ORDER_DIRECTION_BUY
            if intent.side == OrderSide.BUY
            else orders_pb2.ORDER_DIRECTION_SELL,
            account_id=intent.account_id,
            order_type=cast(Any, _order_type_number(intent.order_type)),
            order_id=str(intent.idempotency_key),
            instrument_id=(
                self.broker_id_for(intent.instrument_uid)
                if self.broker_id_for is not None
                else intent.instrument_uid
            ),
            time_in_force=_TIF_MAP[intent.time_in_force],
            price_type=_PRICE_TYPE_MAP[intent.price_kind],
            confirm_margin_trade=intent.confirm_margin_trade,
        )
        order_uuid = deterministic_uuid("paper", f"order:{intent.intent_id}")
        try:
            response = await self.transport.unary(
                service=self.service,
                method=self.post_method,
                request=request,
                response_type=orders_pb2.PostOrderResponse,
                timeout_s=self.post_timeout_s,
            )
        except (grpc.aio.AioRpcError, TimeoutError, OSError) as exc:
            code = _grpc_status_name(exc)
            business_code = _business_error_code(exc)
            unknown = post_result_requires_submission_unknown(
                timed_out=isinstance(exc, TimeoutError),
                grpc_status=code,
                business_error_code=business_code,
            ) or isinstance(exc, OSError)
            reason = (
                f"BROKER_POST_UNKNOWN:{code or business_code}"
                if unknown
                else f"BROKER_POST_REJECTED:{business_code or code}"
            )
            target = OrderStatus.SUBMISSION_UNKNOWN if unknown else OrderStatus.REJECTED
            return self._event(
                intent=intent,
                order_uuid=order_uuid,
                from_status=OrderStatus.SENT,
                to_status=target,
                exchange_order_id=None,
                order_request_id=str(intent.idempotency_key),
                reason_code=reason,
            )

        if response.order_request_id and response.order_request_id != str(intent.idempotency_key):
            raise BrokerProtocolError(
                "ORDER_REQUEST_ID_MISMATCH", "Response idempotency key mismatch"
            )
        status = _post_status(response)
        self._order_context_by_uuid[order_uuid] = (intent, response.order_id or None)
        return self._event(
            intent=intent,
            order_uuid=order_uuid,
            from_status=OrderStatus.SENT,
            to_status=status,
            exchange_order_id=response.order_id or None,
            order_request_id=response.order_request_id or str(intent.idempotency_key),
            reason_code=f"BROKER_POST_STATUS:{response.execution_report_status}",
        )

    def restore_order_context(
        self,
        *,
        order_uuid: UUID,
        intent: OrderIntent,
        exchange_order_id: str | None = None,
    ) -> None:
        """Restore verified order context after process restart (idempotent, conflict-rejecting)."""
        expected_uuid = deterministic_uuid("paper", f"order:{intent.intent_id}")
        if order_uuid != expected_uuid:
            raise BrokerProtocolError(
                "ORDER_CONTEXT_ORDER_UUID_MISMATCH",
                "order_uuid must equal deterministic paper order_uuid of intent",
            )
        existing = self._order_context_by_uuid.get(order_uuid)
        if existing is not None:
            prev_intent, prev_exchange_id = existing
            if (
                prev_intent.intent_id != intent.intent_id
                or prev_intent.account_id != intent.account_id
            ):
                raise BrokerProtocolError(
                    "ORDER_CONTEXT_CONFLICT",
                    "order_uuid already bound to another intent/account",
                )
            merged_ex = exchange_order_id or prev_exchange_id
            self._order_context_by_uuid[order_uuid] = (intent, merged_ex)
            return
        self._order_context_by_uuid[order_uuid] = (intent, exchange_order_id)

    async def cancel_order(
        self, *, account_id: str, order_uuid: UUID, exchange_order_id: str
    ) -> OrderEvent:
        context = self._order_context_by_uuid.get(order_uuid)
        if context is None:
            raise BrokerProtocolError(
                "ORDER_CONTEXT_MISSING", "Cancel requires known internal order context"
            )
        intent, current_exchange_id = context
        if intent.account_id != account_id or not exchange_order_id:
            raise BrokerProtocolError(
                "CANCEL_IDENTITY_INVALID", "Cancel account or exchange ID mismatch"
            )
        request = orders_pb2.CancelOrderRequest(
            account_id=account_id,
            order_id=exchange_order_id,
            order_id_type=orders_pb2.ORDER_ID_TYPE_EXCHANGE,
        )
        try:
            response = await self.transport.unary(
                service=self.service,
                method=self.cancel_method,
                request=request,
                response_type=orders_pb2.CancelOrderResponse,
                timeout_s=self.cancel_timeout_s,
            )
        except (grpc.aio.AioRpcError, TimeoutError, OSError) as exc:
            code = _business_error_code(exc) or _grpc_status_name(exc) or "NETWORK_ERROR"
            raise BrokerRpcError(
                "CANCEL_OUTCOME_UNKNOWN", f"Cancel requires reconcile ({code})"
            ) from None
        at = response.time.ToDatetime(tzinfo=UTC) if response.HasField("time") else self.clock.now()
        self._order_context_by_uuid[order_uuid] = (intent, current_exchange_id)
        return self._event(
            intent=intent,
            order_uuid=order_uuid,
            from_status=OrderStatus.ACKED,
            to_status=OrderStatus.CANCELED,
            exchange_order_id=exchange_order_id,
            order_request_id=str(intent.idempotency_key),
            reason_code="BROKER_CANCEL_ACCEPTED",
            occurred_at=at,
        )

    def _event(
        self,
        *,
        intent: OrderIntent,
        order_uuid: UUID,
        from_status: OrderStatus,
        to_status: OrderStatus,
        exchange_order_id: str | None,
        order_request_id: str | None,
        reason_code: str,
        occurred_at: datetime | None = None,
    ) -> OrderEvent:
        now = occurred_at if occurred_at is not None else self.clock.now()
        return OrderEvent(
            event_id=deterministic_uuid(
                "paper",
                f"event:{order_uuid}:{from_status.value}:{to_status.value}:{now.isoformat()}",
            ),
            event_ts=now,
            recv_ts=now,
            mono_ns=self.clock.monotonic_ns(),
            stream_id="tinvest-execution",
            trace_id=intent.trace_id,
            order_uuid=order_uuid,
            intent_id=intent.intent_id,
            idempotency_key=intent.idempotency_key,
            from_status=from_status,
            to_status=to_status,
            account_id=intent.account_id,
            exchange_order_id=exchange_order_id,
            order_request_id=order_request_id,
            reason_code=reason_code,
        )


class TInvestSandboxExecutionAdapter(_TInvestExecution):
    def __init__(
        self,
        transport: UnaryTransport,
        *,
        wal_guard: Callable[[OrderIntent], None],
        tick_for: Callable[[str], Decimal],
        session_resolver: Callable[[datetime], SessionProfileName],
        clock: ClockPort | None = None,
        post_timeout_s: float = 1.5,
        cancel_timeout_s: float = 1.5,
        broker_id_for: Callable[[str], str] | None = None,
    ) -> None:
        super().__init__(
            transport,
            wal_guard=wal_guard,
            tick_for=tick_for,
            session_resolver=session_resolver,
            clock=clock,
            post_timeout_s=post_timeout_s,
            cancel_timeout_s=cancel_timeout_s,
            broker_id_for=broker_id_for,
            service=SANDBOX_SERVICE,
            post_method="PostSandboxOrder",
            cancel_method="CancelSandboxOrder",
        )


class TInvestLiveExecutionAdapter(_TInvestExecution):
    def __init__(
        self,
        transport: UnaryTransport,
        *,
        wal_guard: Callable[[OrderIntent], None],
        tick_for: Callable[[str], Decimal],
        session_resolver: Callable[[datetime], SessionProfileName],
        clock: ClockPort | None = None,
        post_timeout_s: float = 1.5,
        cancel_timeout_s: float = 1.5,
        broker_id_for: Callable[[str], str] | None = None,
    ) -> None:
        super().__init__(
            transport,
            wal_guard=wal_guard,
            tick_for=tick_for,
            session_resolver=session_resolver,
            clock=clock,
            post_timeout_s=post_timeout_s,
            cancel_timeout_s=cancel_timeout_s,
            broker_id_for=broker_id_for,
            service=ORDERS_SERVICE,
            post_method="PostOrder",
            cancel_method="CancelOrder",
        )


def _order_type_number(order_type: OrderTypeKind) -> int:
    if order_type == OrderTypeKind.LIMIT:
        return orders_pb2.ORDER_TYPE_LIMIT
    if order_type == OrderTypeKind.MARKET:
        return orders_pb2.ORDER_TYPE_MARKET
    return orders_pb2.ORDER_TYPE_BESTPRICE


def _post_status(response: orders_pb2.PostOrderResponse) -> OrderStatus:
    status = response.execution_report_status
    if status == orders_pb2.EXECUTION_REPORT_STATUS_FILL:
        return OrderStatus.FILLED
    if status == orders_pb2.EXECUTION_REPORT_STATUS_PARTIALLYFILL:
        return OrderStatus.PARTIALLY_FILLED
    if status == orders_pb2.EXECUTION_REPORT_STATUS_REJECTED:
        return OrderStatus.REJECTED
    if status == orders_pb2.EXECUTION_REPORT_STATUS_CANCELLED:
        return OrderStatus.CANCELED
    if status == orders_pb2.EXECUTION_REPORT_STATUS_NEW:
        return OrderStatus.ACKED
    raise BrokerProtocolError(
        "POST_STATUS_UNSPECIFIED", "Broker returned unspecified execution status"
    )


def _grpc_status_name(exc: Exception) -> str | None:
    if isinstance(exc, grpc.aio.AioRpcError):
        return str(exc.code().name)
    if isinstance(exc, TimeoutError):
        return "DEADLINE_EXCEEDED"
    return None


def _business_error_code(exc: Exception) -> int | None:
    details = exc.details() if isinstance(exc, grpc.aio.AioRpcError) else ""
    match = _BUSINESS_CODE_RE.search(details or "")
    return int(match.group(1)) if match else None
