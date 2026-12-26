from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import OrderSide, OrderTypeKind, SessionProfileName
from moex_agent.core.messages import FillEvent, OrderIntent, QuoteEvent
from moex_agent.execution.costs import (
    ExecutionCostModel,
    TariffProfile,
    commission_for_fill,
    impacted_price,
    investor_tariff,
)
from moex_agent.execution.policy import ExecutionPolicyError, check_order_execution_constraints

NORMAL_TRADING_STATUSES = frozenset({"NORMAL_TRADING", "SECURITY_TRADING_STATUS_NORMAL_TRADING"})


class MatchingError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class MatchingInstrumentContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_uid: str = Field(min_length=1)
    lot_size: int = Field(gt=0)
    tick: Decimal = Field(gt=0)
    limit_up: Decimal | None = Field(default=None, gt=0)
    limit_down: Decimal | None = Field(default=None, gt=0)
    adv_shares: Decimal = Field(gt=0)
    sigma_day_bps: Decimal = Field(ge=0)
    tariff: TariffProfile = Field(default_factory=investor_tariff)
    cost_model: ExecutionCostModel = Field(default_factory=ExecutionCostModel)

    @model_validator(mode="after")
    def check_bands(self) -> Self:
        if (
            self.limit_up is not None
            and self.limit_down is not None
            and self.limit_down > self.limit_up
        ):
            raise ValueError("limit_down must be <= limit_up")
        return self


class MatchResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    matched: bool
    reason_code: str
    fill: FillEvent | None = None
    reference_price: Decimal | None = None
    price_before_impact: Decimal | None = None
    impact_bps: Decimal | None = None
    available_lots_cap: int = Field(default=0, ge=0)


def match_limit_order(
    intent: OrderIntent,
    *,
    order_uuid: UUID,
    quote: QuoteEvent,
    context: MatchingInstrumentContext,
    occurred_at: datetime,
    mono_ns: int,
    settlement_date: date,
    remaining_window_volume_shares: Decimal,
    max_quote_age_ms: int,
    quote_age_ms: int,
    participation_limit: Decimal,
    fill_sequence: int,
) -> MatchResult:
    if (
        intent.instrument_uid != quote.instrument_uid
        or quote.instrument_uid != context.instrument_uid
    ):
        raise MatchingError(
            "MATCH_INSTRUMENT_MISMATCH", "Intent, quote and context instruments differ"
        )
    if occurred_at.tzinfo is None or occurred_at.utcoffset() != timedelta(0):
        raise MatchingError("MATCH_TIME_INVALID", "occurred_at must be timezone-aware UTC")
    if intent.order_type != OrderTypeKind.LIMIT:
        return MatchResult(matched=False, reason_code="ONLY_LIMIT_SUPPORTED")
    if occurred_at >= intent.expires_at:
        return MatchResult(matched=False, reason_code="ORDER_EXPIRED")
    if quote.venue != "EXCHANGE":
        return MatchResult(matched=False, reason_code="DEALER_VENUE_DISABLED")
    if not quote.orderbook_consistent:
        return MatchResult(matched=False, reason_code="ORDERBOOK_INCONSISTENT")
    if quote.trading_status not in NORMAL_TRADING_STATUSES:
        return MatchResult(matched=False, reason_code="TRADING_STATUS_NOT_NORMAL")
    if quote.session_profile in (SessionProfileName.EVENING, SessionProfileName.WEEKEND):
        return MatchResult(matched=False, reason_code="SESSION_DISABLED")
    if quote_age_ms < 0 or quote_age_ms > max_quote_age_ms:
        return MatchResult(matched=False, reason_code="QUOTE_STALE")
    if remaining_window_volume_shares < 0 or not (0 < participation_limit <= 1):
        raise MatchingError("VOLUME_INPUT_INVALID", "Invalid window volume or participation limit")
    try:
        check_order_execution_constraints(
            intent,
            session_profile=quote.session_profile,
            venue=quote.venue,
            min_price_increment=context.tick,
            limit_up=context.limit_up,
            limit_down=context.limit_down,
        )
    except ExecutionPolicyError as exc:
        return MatchResult(matched=False, reason_code=exc.code)

    best_price = quote.ask_price if intent.side == OrderSide.BUY else quote.bid_price
    best_lots = quote.ask_lots if intent.side == OrderSide.BUY else quote.bid_lots
    if best_price is None or best_price <= 0:
        return MatchResult(matched=False, reason_code="BEST_PRICE_MISSING")
    is_passive = (
        intent.limit_price < best_price
        if intent.side == OrderSide.BUY
        else intent.limit_price > best_price
    )
    if is_passive:
        return MatchResult(
            matched=False,
            reason_code="PASSIVE_ORDER_QUEUED",
            reference_price=best_price,
            price_before_impact=best_price,
        )
    if best_lots is None or best_lots <= 0:
        return MatchResult(
            matched=False,
            reason_code="BEST_VOLUME_UNKNOWN_OR_ZERO",
            reference_price=best_price,
            price_before_impact=best_price,
        )

    capped_window_shares = remaining_window_volume_shares * participation_limit
    opposing_shares = Decimal(best_lots * context.lot_size)
    available_shares = (
        min(capped_window_shares, opposing_shares) * context.cost_model.liquidity_haircut
    )
    available_lots = min(intent.qty_lots, int(available_shares / Decimal(context.lot_size)))
    if available_lots < 1:
        return MatchResult(
            matched=False,
            reason_code="NO_AVAILABLE_VOLUME",
            reference_price=best_price,
            price_before_impact=best_price,
        )

    fill_shares = available_lots * context.lot_size
    execution_price = impacted_price(
        side=intent.side,
        base_price=best_price,
        qty_shares=fill_shares,
        adv_shares=context.adv_shares,
        sigma_day_bps=context.sigma_day_bps,
        model=context.cost_model,
        tick=context.tick,
    )
    if intent.side == OrderSide.BUY and execution_price > intent.limit_price:
        return MatchResult(
            matched=False,
            reason_code="LIMIT_PRICE_CAP",
            reference_price=best_price,
            price_before_impact=execution_price,
            available_lots_cap=available_lots,
        )
    if intent.side == OrderSide.SELL and execution_price < intent.limit_price:
        return MatchResult(
            matched=False,
            reason_code="LIMIT_PRICE_FLOOR",
            reference_price=best_price,
            price_before_impact=execution_price,
            available_lots_cap=available_lots,
        )
    if context.limit_up is not None and execution_price > context.limit_up:
        return MatchResult(matched=False, reason_code="PRICE_ABOVE_LIMIT_UP")
    if context.limit_down is not None and execution_price < context.limit_down:
        return MatchResult(matched=False, reason_code="PRICE_BELOW_LIMIT_DOWN")

    commission = commission_for_fill(
        context.tariff, qty_shares=fill_shares, fill_price=execution_price
    )
    bps = (execution_price - best_price) / best_price * Decimal("10000")
    if intent.side == OrderSide.SELL:
        bps = -bps
    trade_uuid = deterministic_uuid(
        "paper", f"{intent.idempotency_key}:fill-sequence:{fill_sequence}"
    )
    fill = FillEvent(
        account_id=intent.account_id,
        trade_id=str(trade_uuid),
        order_uuid=order_uuid,
        instrument_uid=intent.instrument_uid,
        side=intent.side,
        qty_lots=available_lots,
        price=execution_price,
        commission_rub=commission,
        trade_ts=occurred_at,
        settlement_date=settlement_date,
        event_ts=occurred_at,
        recv_ts=occurred_at,
        mono_ns=mono_ns,
        stream_id="paper-matching",
        trace_id=intent.trace_id,
    )
    return MatchResult(
        matched=True,
        reason_code="PARTIAL_FILL" if available_lots < intent.qty_lots else "FILLED",
        fill=fill,
        reference_price=best_price,
        price_before_impact=execution_price,
        impact_bps=abs(bps),
        available_lots_cap=available_lots,
    )


def passive_queue_fill_lots(
    *,
    limit_price: Decimal,
    side: OrderSide,
    subsequent_low: Decimal,
    subsequent_high: Decimal,
    queue_ahead_lots: int,
    subsequent_volume_at_price_lots: int,
    max_fill_lots: int,
    tick: Decimal,
) -> int:
    if min(queue_ahead_lots, subsequent_volume_at_price_lots, max_fill_lots) < 0:
        raise MatchingError("QUEUE_INPUT_NEGATIVE", "Queue and volume values must be non-negative")
    if limit_price <= 0 or tick <= 0:
        raise MatchingError("PASSIVE_PRICE_INVALID", "limit_price and tick must be positive")
    trade_through = (
        subsequent_low <= limit_price - tick
        if side == OrderSide.BUY
        else subsequent_high >= limit_price + tick
    )
    volume_beyond_queue = (
        max_fill_lots
        if trade_through
        else max(0, subsequent_volume_at_price_lots - queue_ahead_lots)
    )
    return min(max_fill_lots, volume_beyond_queue)
