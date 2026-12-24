from __future__ import annotations

from typing import Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class OrderIdentityMismatchError(ValueError):
    def __init__(self, message: str) -> None:
        super().__init__(message)


class OrderIdBook(BaseModel):
    """Three-ID tracking (spec §6.1) + provisional stream IDs and FORTS clearing reissues.

    - Internal identity: `order_uuid` (our DB PK, immutable) and `intent_id`.
    - Client idempotency key: UUID -> T-Invest `PostOrderRequest.order_id` and `order_request_id`
      in responses/streams (broker tracks uniqueness ~1 month without hard guarantee; our DB is forever).
    - Exchange order ID: `PostOrderResponse.order_id` -> `GetOrderState` / `CancelOrder` / `ReplaceOrder`
      (with `OrderIdType` `ORDER_ID_TYPE_EXCHANGE`), can change after FORTS clearing or internal->exchange
      assignment in stream -> full history retained.
    - `trade_order_id` / `trade_intent_id`: order-ticket identifier (kept stable across exchange reissue).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    order_uuid: UUID
    intent_id: UUID
    idempotency_keys: tuple[UUID, ...] = Field(min_length=1)
    current_exchange_order_id: str | None = None
    exchange_order_ids_history: tuple[str, ...] = ()
    provisional_stream_ids: tuple[str, ...] = ()
    trade_order_id: str | None = None
    trade_intent_id: str | None = None

    @property
    def latest_idempotency_key(self) -> UUID:
        return self.idempotency_keys[-1]

    def with_new_idempotency_key(self, new_key: UUID) -> Self:
        """New key for a confirmed-absent retry under the same intent_id (spec §6)."""
        if new_key in self.idempotency_keys:
            raise OrderIdentityMismatchError("Idempotency key reuse is forbidden for an intent")
        return self.model_copy(update={"idempotency_keys": (*self.idempotency_keys, new_key)})

    def register_broker_ack(
        self,
        *,
        exchange_order_id: str,
        order_request_id: UUID | None,
        trade_order_id: str | None = None,
        trade_intent_id: str | None = None,
    ) -> Self:
        if not exchange_order_id:
            raise OrderIdentityMismatchError("exchange_order_id must be non-empty on broker ACK")
        if order_request_id is not None and order_request_id != self.latest_idempotency_key:
            raise OrderIdentityMismatchError(
                "order_request_id does not match current idempotency key (response mix-up)"
            )
        history = self.exchange_order_ids_history
        if exchange_order_id not in history:
            history = (*history, exchange_order_id)
        effective_trade_order_id = (
            trade_order_id if trade_order_id is not None else self.trade_order_id
        )
        effective_trade_intent_id = (
            trade_intent_id if trade_intent_id is not None else self.trade_intent_id
        )
        return self.model_copy(
            update={
                "current_exchange_order_id": exchange_order_id,
                "exchange_order_ids_history": history,
                "trade_order_id": effective_trade_order_id,
                "trade_intent_id": effective_trade_intent_id,
            }
        )

    def register_provisional_stream_id(self, provisional_id: str) -> Self:
        """First OrderStateStream message may carry internal broker number before exchange ID."""
        if not provisional_id:
            raise OrderIdentityMismatchError("provisional stream id must be non-empty")
        if provisional_id == self.current_exchange_order_id:
            return self
        if provisional_id in self.provisional_stream_ids:
            return self
        return self.model_copy(
            update={"provisional_stream_ids": (*self.provisional_stream_ids, provisional_id)}
        )

    def record_clearing_or_exchange_reissue(
        self, *, new_exchange_order_id: str, trade_order_id: str | None = None
    ) -> Self:
        """FORTS clearing / reissue: exchange order_id changes, trade_order_id stays (spec §6)."""
        if not new_exchange_order_id:
            raise OrderIdentityMismatchError("new exchange_order_id must be non-empty")
        history = self.exchange_order_ids_history
        if new_exchange_order_id not in history:
            history = (*history, new_exchange_order_id)
        effective_trade_order_id = (
            trade_order_id if trade_order_id is not None else self.trade_order_id
        )
        return self.model_copy(
            update={
                "current_exchange_order_id": new_exchange_order_id,
                "exchange_order_ids_history": history,
                "trade_order_id": effective_trade_order_id,
            }
        )

    def exchange_lookup_ids(self) -> tuple[str, ...]:
        """All known exchange IDs to query with OrderIdType=ORDER_ID_TYPE_EXCHANGE."""
        return self.exchange_order_ids_history
