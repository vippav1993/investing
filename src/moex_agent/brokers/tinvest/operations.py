from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from google.protobuf.timestamp_pb2 import Timestamp

from moex_agent.brokers.tinvest.gen import operations_pb2
from moex_agent.brokers.tinvest.transport import BrokerProtocolError, UnaryTransport

OPERATIONS_SERVICE = "tinkoff.public.invest.api.contract.v1.OperationsService"
SANDBOX_SERVICE = "tinkoff.public.invest.api.contract.v1.SandboxService"


async def iter_operations_by_cursor(
    transport: UnaryTransport,
    *,
    account_id: str,
    timeout_s: float,
    limit: int = 500,
    max_pages: int = 10_000,
    from_time: datetime | None = None,
    to_time: datetime | None = None,
    service: str = OPERATIONS_SERVICE,
    method: str = "GetOperationsByCursor",
) -> AsyncIterator[operations_pb2.OperationItem]:
    if not (3 <= limit <= 1000):
        raise BrokerProtocolError(
            "OPERATIONS_LIMIT_INVALID", "Broker operations limit must be in 3..1000"
        )
    if max_pages < 1 or not account_id:
        raise BrokerProtocolError("OPERATIONS_INPUT_INVALID", "Invalid account or max_pages")
    cursor: str | None = None
    seen_cursors: set[str] = set()
    seen_operation_ids: set[str] = set()
    page_count = 0

    while True:
        if page_count >= max_pages:
            raise BrokerProtocolError(
                "OPERATIONS_MAX_PAGES", "Operations cursor page limit exceeded"
            )
        fields: dict[str, Any] = {"account_id": account_id, "limit": limit}
        if cursor is not None:
            fields["cursor"] = cursor
        if from_time is not None:
            fields["from"] = _timestamp(from_time)
        if to_time is not None:
            fields["to"] = _timestamp(to_time)
        response = await transport.unary(
            service=service,
            method=method,
            request=operations_pb2.GetOperationsByCursorRequest(**fields),
            response_type=operations_pb2.GetOperationsByCursorResponse,
            timeout_s=timeout_s,
        )
        page_count += 1
        for item in response.items:
            dedup_key = item.id or item.cursor
            if dedup_key and dedup_key in seen_operation_ids:
                continue
            if dedup_key:
                seen_operation_ids.add(dedup_key)
            yield item

        if not response.has_next:
            return
        next_cursor = response.next_cursor
        if not next_cursor or next_cursor == cursor or next_cursor in seen_cursors:
            raise BrokerProtocolError("OPERATIONS_CURSOR_STUCK", "next_cursor did not advance")
        seen_cursors.add(next_cursor)
        cursor = next_cursor


def _timestamp(value: datetime) -> Timestamp:
    ts = Timestamp()
    ts.FromDatetime(value)
    return ts
