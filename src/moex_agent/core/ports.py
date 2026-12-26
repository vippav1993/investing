from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from moex_agent.core.enums import OrderSide, OrderStatus
from moex_agent.core.messages import OrderEvent, OrderIntent, QuoteEvent
from moex_agent.core.time import ClockPort

__all__ = [
    "BrokerCashView",
    "BrokerOpenOrderView",
    "BrokerPort",
    "BrokerPositionView",
    "ClockPort",
    "ExecutionPort",
    "MarketDataPort",
]


class _PortModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BrokerPositionView(_PortModel):
    account_id: str = Field(min_length=1)
    instrument_uid: str = Field(min_length=1)
    qty_lots: int
    settled_qty_lots: int | None = None
    settlement_date_hint: str | None = None
    average_price: Decimal | None = Field(default=None, gt=0)


class BrokerCashView(_PortModel):
    account_id: str = Field(min_length=1)
    total_cash_rub: Decimal
    free_cash_rub: Decimal
    reserved_for_orders_rub: Decimal
    liquid_portfolio_rub: Decimal
    funds_sufficiency_ratio: Decimal | None = None


class BrokerOpenOrderView(_PortModel):
    account_id: str = Field(min_length=1)
    exchange_order_id: str | None = None
    order_request_id: str | None = None
    trade_order_id: str | None = None
    instrument_uid: str = Field(min_length=1)
    side: OrderSide
    status: OrderStatus
    qty_requested_lots: int = Field(ge=0)
    qty_filled_lots: int = Field(ge=0)
    limit_price: Decimal | None = Field(default=None, gt=0)


class MarketDataPort(Protocol):
    def stream_quotes(self, instrument_uids: Sequence[str]) -> AsyncIterator[QuoteEvent]:
        """Yield normalized quote events in arrival order (recv_ts/mono_ns recorded by gateway)."""
        ...

    async def get_latest_quote(self, instrument_uid: str, class_code: str) -> QuoteEvent | None:
        """Last cached quote (caller checks quote_age via monotonic clock)."""
        ...


class ExecutionPort(Protocol):
    """Order execution port. Live broker RPCs are reachable only behind EMS/OMS adapters."""

    async def submit_order(self, intent: OrderIntent) -> OrderEvent: ...

    async def cancel_order(
        self, *, account_id: str, order_uuid: UUID, exchange_order_id: str
    ) -> OrderEvent: ...


class BrokerPort(Protocol):
    """Read-only broker state for reconciliation (never used to submit orders directly)."""

    async def fetch_positions(self, account_id: str) -> list[BrokerPositionView]: ...

    async def fetch_cash(self, account_id: str) -> BrokerCashView: ...

    async def fetch_open_orders(self, account_id: str) -> list[BrokerOpenOrderView]: ...


class AuditPort(Protocol):
    def append_audit(self, record: Mapping[str, Any]) -> None: ...
