from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from moex_agent.core.enums import (
    AssetType,
    AutonomyLevel,
    CashEntryType,
    KillSwitchMode,
    OrderSide,
    OrderStatus,
    OrderTypeKind,
    PositionEffect,
    PriceKind,
    SessionProfileName,
    TimeInForceKind,
)
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.core.time import UtcDatetime

Sha256Hex = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
CurrencyCode = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class BusModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EventMeta(BusModel):
    # ref: spec v2 section 3 (event_ts nullable, recv_ts UTC, mono_ns, stream-local source_seq, ingest_seq).
    event_ts: UtcDatetime | None = None
    recv_ts: UtcDatetime
    mono_ns: int = Field(ge=0)
    stream_id: str = Field(min_length=1, max_length=128)
    source_seq: int | None = Field(default=None, ge=0)
    ingest_seq: int | None = Field(default=None, gt=0)


class QuoteEvent(EventMeta):
    msg_type: Literal["market.quote"] = "market.quote"
    trace_id: str = Field(min_length=8, max_length=64)
    instrument_uid: str = Field(min_length=1)
    ticker: str = Field(min_length=1)
    class_code: str = Field(min_length=1)
    bid_price: Decimal | None = Field(default=None, gt=0)
    ask_price: Decimal | None = Field(default=None, gt=0)
    bid_lots: int | None = Field(default=None, ge=0)
    ask_lots: int | None = Field(default=None, ge=0)
    last_price: Decimal | None = Field(default=None, gt=0)
    trading_status: str = Field(min_length=1)
    venue: Literal["EXCHANGE", "DEALER"] = "EXCHANGE"
    session_profile: SessionProfileName
    orderbook_consistent: bool = True

    @model_validator(mode="after")
    def check_quote(self) -> Self:
        if self.bid_price is None and self.ask_price is None and self.last_price is None:
            raise ValueError("QuoteEvent requires at least one of bid_price/ask_price/last_price")
        if (
            self.bid_price is not None
            and self.ask_price is not None
            and self.bid_price > self.ask_price
        ):
            raise ValueError("Crossed book: bid_price > ask_price")
        return self


class BarEvent(EventMeta):
    msg_type: Literal["market.bar"] = "market.bar"
    trace_id: str = Field(min_length=8, max_length=64)
    instrument_uid: str = Field(min_length=1)
    ticker: str = Field(min_length=1)
    class_code: str = Field(min_length=1)
    timeframe: str = Field(pattern=r"^\d+[smhd]$")
    start_ts: UtcDatetime
    end_ts: UtcDatetime
    feed_delay_ms: int = Field(default=0, ge=0)
    available_ts: UtcDatetime
    open: Decimal = Field(gt=0)
    high: Decimal = Field(gt=0)
    low: Decimal = Field(gt=0)
    close: Decimal = Field(gt=0)
    volume_lots: int = Field(ge=0)
    is_stale: bool = False

    @model_validator(mode="after")
    def check_bar(self) -> Self:
        if self.start_ts >= self.end_ts:
            raise ValueError("Bar start_ts must be < end_ts")
        min_available = self.end_ts + timedelta(milliseconds=self.feed_delay_ms)
        if self.available_ts < min_available:
            raise ValueError("Bar available_ts earlier than end_ts + feed_delay")
        if self.high < max(self.open, self.close, self.low) or self.low > min(
            self.open, self.close, self.high
        ):
            raise ValueError("Invalid OHLC bounds")
        if self.volume_lots == 0 and not self.is_stale:
            raise ValueError(
                "Zero-volume bar must be marked is_stale=True (no zero-return liquid bar)"
            )
        return self


class RiskDecision(BusModel):
    msg_type: Literal["risk.decision"] = "risk.decision"
    decision_id: UUID
    trace_id: str = Field(min_length=8, max_length=64)
    signal_id: UUID
    approved: bool
    rule_codes: list[str] = Field(default_factory=list)
    qty_lots: int = Field(ge=0)
    limit_price: Decimal | None = Field(default=None, gt=0)
    position_effect: PositionEffect = PositionEffect.OPEN
    limits_sha256: Sha256Hex
    state_hash: Sha256Hex
    kill_switch: KillSwitchMode
    autonomy: AutonomyLevel
    decided_at: UtcDatetime

    @model_validator(mode="after")
    def check_decision(self) -> Self:
        if not self.approved:
            if self.qty_lots != 0 or not self.rule_codes:
                raise ValueError(
                    "Rejected RiskDecision requires qty_lots=0 and non-empty rule_codes"
                )
            return self
        if self.qty_lots < 1 or self.limit_price is None:
            raise ValueError("Approved RiskDecision requires qty_lots>=1 and limit_price")
        if self.autonomy == AutonomyLevel.L1:
            raise ValueError("L1 is signals-only: execution approval is forbidden")
        if (
            self.position_effect == PositionEffect.OPEN
            and self.kill_switch != KillSwitchMode.NORMAL
        ):
            raise ValueError("New OPEN order cannot be approved while kill_switch is not NORMAL")
        return self


class OrderIntent(BusModel):
    msg_type: Literal["oms.order_intent"] = "oms.order_intent"
    intent_id: UUID
    idempotency_key: UUID
    signal_id: UUID
    trace_id: str = Field(min_length=8, max_length=64)
    account_id: str = Field(min_length=1, max_length=64)
    instrument_uid: str = Field(min_length=1)
    ticker: str = Field(min_length=1)
    class_code: str = Field(min_length=1)
    asset_type: AssetType
    side: OrderSide
    position_effect: PositionEffect = PositionEffect.OPEN
    qty_lots: int = Field(gt=0)
    limit_price: Decimal = Field(gt=0)
    order_type: OrderTypeKind = OrderTypeKind.LIMIT
    time_in_force: TimeInForceKind = TimeInForceKind.DAY
    price_kind: PriceKind = PriceKind.CURRENCY
    confirm_margin_trade: bool = False
    margin_trading_verified: bool = False
    created_at: UtcDatetime
    expires_at: UtcDatetime

    @model_validator(mode="after")
    def check_intent(self) -> Self:
        if self.expires_at <= self.created_at:
            raise ValueError("OrderIntent requires created_at < expires_at")
        if self.order_type != OrderTypeKind.LIMIT and self.time_in_force != TimeInForceKind.DAY:
            raise ValueError("time_in_force applies only to LIMIT orders (proto orders.proto)")
        if self.price_kind == PriceKind.POINT and self.asset_type not in (
            AssetType.FUTURE,
            AssetType.BOND,
        ):
            raise ValueError(
                "PRICE_TYPE_POINT allowed only for futures and bonds (proto common.proto)"
            )
        if self.confirm_margin_trade and not self.margin_trading_verified:
            raise ValueError(
                "confirm_margin_trade requires verified margin trading and risk approval"
            )
        return self


class OrderEvent(EventMeta):
    msg_type: Literal["oms.order_event"] = "oms.order_event"
    event_id: UUID
    trace_id: str = Field(min_length=8, max_length=64)
    order_uuid: UUID
    intent_id: UUID
    idempotency_key: UUID
    from_status: OrderStatus
    to_status: OrderStatus
    account_id: str = Field(min_length=1, max_length=64)
    exchange_order_id: str | None = None
    order_request_id: str | None = None
    trade_order_id: str | None = None
    reason_code: str | None = None


class FillEvent(EventMeta):
    msg_type: Literal["oms.fill"] = "oms.fill"
    trace_id: str = Field(min_length=8, max_length=64)
    account_id: str = Field(min_length=1, max_length=64)
    trade_id: str = Field(min_length=1)
    order_uuid: UUID
    instrument_uid: str = Field(min_length=1)
    side: OrderSide
    qty_lots: int = Field(gt=0)
    price: Decimal = Field(gt=0)
    commission_rub: Decimal = Field(ge=0)
    currency: CurrencyCode = "RUB"
    trade_ts: UtcDatetime
    settlement_date: date
    broker_operation_id: str | None = None


class KillSwitchEvent(BusModel):
    msg_type: Literal["risk.kill_switch"] = "risk.kill_switch"
    trace_id: str = Field(min_length=8, max_length=64)
    mode: KillSwitchMode
    previous_mode: KillSwitchMode
    reason_code: str = Field(min_length=1)
    trigger_class: Literal["NONE", "TECHNICAL", "LOSS_OR_DD", "HUMAN"]
    triggered_at: UtcDatetime
    cooldown_until: UtcDatetime | None = None
    acknowledged_by: str | None = None
    limits_sha256: Sha256Hex


class CashLedgerEntry(BusModel):
    msg_type: Literal["account.cash_ledger"] = "account.cash_ledger"
    entry_id: UUID
    trace_id: str = Field(min_length=8, max_length=64)
    account_id: str = Field(min_length=1, max_length=64)
    entry_type: CashEntryType
    amount_rub: Decimal
    currency: CurrencyCode = "RUB"
    settlement_date: date
    effective_ts: UtcDatetime
    ref_fill_id: UUID | None = None
    note: str | None = None

    @model_validator(mode="after")
    def check_nonzero(self) -> Self:
        if self.amount_rub == Decimal("0"):
            raise ValueError("cash_ledger postings must be non-zero")
        return self


class SignalOutcome(BusModel):
    msg_type: Literal["analytics.signal_outcome"] = "analytics.signal_outcome"
    outcome_id: UUID
    trace_id: str = Field(min_length=8, max_length=64)
    signal_id: UUID
    instrument_uid: str = Field(min_length=1)
    ticker: str = Field(min_length=1)
    direction: Direction
    source: SignalSource
    was_executed: bool
    horizon_end_ts: UtcDatetime
    entry_vwap: Decimal | None = Field(default=None, gt=0)
    exit_vwap: Decimal | None = Field(default=None, gt=0)
    realized_pnl_rub: Decimal
    costs_rub: Decimal = Field(ge=0)
    hypothetical_return_bps: Decimal | None = None
    benchmark_mcftr_return_bps: Decimal | None = None
    mfe_bps: Decimal | None = None
    mae_bps: Decimal | None = None
    computed_at: UtcDatetime

    @model_validator(mode="after")
    def check_realized_vs_counterfactual(self) -> Self:
        if not self.was_executed and self.realized_pnl_rub != Decimal("0"):
            raise ValueError(
                "Non-executed signal must have zero realized_pnl_rub (counterfactual only)"
            )
        return self


class SignalEnvelope(BusModel):
    msg_type: Literal["strategy.signal"] = "strategy.signal"
    signal: Signal


type BusMessage = Annotated[
    QuoteEvent
    | BarEvent
    | SignalEnvelope
    | RiskDecision
    | OrderIntent
    | OrderEvent
    | FillEvent
    | KillSwitchEvent
    | CashLedgerEntry
    | SignalOutcome,
    Field(discriminator="msg_type"),
]

BUS_ADAPTER: TypeAdapter[Any] = TypeAdapter(BusMessage)  # type: ignore[arg-type]
SIGNAL_ADAPTER: TypeAdapter[Signal] = TypeAdapter(Signal)

__all__ = [
    "BUS_ADAPTER",
    "SIGNAL_ADAPTER",
    "BarEvent",
    "BusMessage",
    "BusModel",
    "CashLedgerEntry",
    "Direction",
    "FillEvent",
    "KillSwitchEvent",
    "OrderEvent",
    "OrderIntent",
    "QuoteEvent",
    "RiskDecision",
    "Signal",
    "SignalEnvelope",
    "SignalOutcome",
    "SignalSource",
]
