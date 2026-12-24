from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Literal

from moex_agent.core.enums import (
    AssetType,
    OrderSide,
    OrderTypeKind,
    PriceKind,
    SessionProfileName,
    TimeInForceKind,
)
from moex_agent.core.messages import OrderIntent

# ref: third_party/investapi/proto/orders.proto TimeInForceType / OrderType (commit 3eaf23a, verified 2026-12-24)
TINVEST_TIME_IN_FORCE_NAME: dict[TimeInForceKind, str] = {
    TimeInForceKind.DAY: "TIME_IN_FORCE_DAY",
    TimeInForceKind.IOC: "TIME_IN_FORCE_FILL_AND_KILL",
    TimeInForceKind.FOK: "TIME_IN_FORCE_FILL_OR_KILL",
}
TINVEST_ORDER_TYPE_NAME: dict[OrderTypeKind, str] = {
    OrderTypeKind.LIMIT: "ORDER_TYPE_LIMIT",
    OrderTypeKind.MARKET: "ORDER_TYPE_MARKET",
    OrderTypeKind.BESTPRICE: "ORDER_TYPE_BESTPRICE",
}
# ref: third_party/investapi/proto/common.proto PriceType (verified 2026-12-24)
TINVEST_PRICE_TYPE_NAME: dict[PriceKind, str] = {
    PriceKind.CURRENCY: "PRICE_TYPE_CURRENCY",
    PriceKind.POINT: "PRICE_TYPE_POINT",
}


class ExecutionPolicyError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def quantize_price_to_tick(price: Decimal, tick: Decimal, rounding: str) -> Decimal:
    if price <= 0 or tick <= 0:
        raise ExecutionPolicyError(
            "PRICE_TICK_NON_POSITIVE", "price and min_price_increment must be > 0"
        )
    steps = (price / tick).to_integral_value(rounding=rounding)
    return (steps * tick).quantize(tick)


def build_compliant_limit_price(
    *,
    desired_price: Decimal,
    tick: Decimal,
    side: OrderSide,
    max_entry_price: Decimal | None = None,
    min_entry_price: Decimal | None = None,
) -> Decimal:
    """Align to min_price_increment without violating Signal max/min entry bounds (§6.3).

    BUY rounds DOWN toward its cap; SELL rounds UP toward its floor.
    """
    if desired_price <= 0 or tick <= 0:
        raise ExecutionPolicyError("PRICE_TICK_NON_POSITIVE", "desired_price and tick must be > 0")
    if side == OrderSide.BUY:
        cap = desired_price if max_entry_price is None else min(desired_price, max_entry_price)
        rounded = quantize_price_to_tick(cap, tick, ROUND_FLOOR)
        if rounded <= 0:
            raise ExecutionPolicyError("PRICE_BELOW_TICK", "BUY cap below min_price_increment")
        if max_entry_price is not None and rounded > max_entry_price:
            raise ExecutionPolicyError(
                "MAX_ENTRY_PRICE_VIOLATED", "BUY limit exceeds max_entry_price"
            )
        return rounded
    floor_price = desired_price if min_entry_price is None else max(desired_price, min_entry_price)
    rounded = quantize_price_to_tick(floor_price, tick, ROUND_CEILING)
    if rounded <= 0:
        raise ExecutionPolicyError("PRICE_BELOW_TICK", "Computed limit price below tick")
    if min_entry_price is not None and rounded < min_entry_price:
        raise ExecutionPolicyError("MIN_ENTRY_PRICE_VIOLATED", "SELL limit below min_entry_price")
    return rounded


def check_order_execution_constraints(
    intent: OrderIntent,
    *,
    session_profile: SessionProfileName,
    venue: Literal["EXCHANGE", "DEALER"] = "EXCHANGE",
    min_price_increment: Decimal,
    limit_up: Decimal | None = None,
    limit_down: Decimal | None = None,
    allow_market_orders: bool = False,
    allow_dealer_venue: bool = False,
) -> None:
    if min_price_increment <= 0:
        raise ExecutionPolicyError("TICK_INVALID", "min_price_increment must be > 0")
    if intent.limit_price % min_price_increment != Decimal("0"):
        raise ExecutionPolicyError(
            "PRICE_NOT_ON_TICK", "limit_price is not an integer multiple of min_price_increment"
        )
    if limit_up is not None and limit_down is not None and limit_down > limit_up:
        # orders_details.md text conflicts with OrderBook proto comments -> fail closed, never guess.
        raise ExecutionPolicyError(
            "PRICE_BAND_INVERTED", "Broker reported limit_down > limit_up; veto until verified"
        )
    if limit_up is not None and intent.limit_price > limit_up:
        raise ExecutionPolicyError("PRICE_ABOVE_LIMIT_UP", "limit_price above limit_up")
    if limit_down is not None and intent.limit_price < limit_down:
        raise ExecutionPolicyError("PRICE_BELOW_LIMIT_DOWN", "limit_price below limit_down")

    if intent.time_in_force == TimeInForceKind.FOK and intent.asset_type == AssetType.FUTURE:
        raise ExecutionPolicyError(
            "FOK_FORBIDDEN_FORTS",
            "FOK unavailable on derivatives market (TimeInForceType proto comment)",
        )
    if (
        intent.time_in_force == TimeInForceKind.FOK
        and session_profile == SessionProfileName.WEEKEND
    ):
        raise ExecutionPolicyError(
            "FOK_FORBIDDEN_WEEKEND", "FOK unavailable on weekend trading (proto + weekend.md)"
        )

    if venue == "DEALER" and not allow_dealer_venue:
        raise ExecutionPolicyError(
            "DEALER_VENUE_DISABLED", "Broker dealer/internal liquidity venue disabled by default"
        )
    if (
        venue == "DEALER"
        and session_profile == SessionProfileName.WEEKEND
        and intent.order_type == OrderTypeKind.MARKET
    ):
        raise ExecutionPolicyError(
            "MARKET_ORDER_FORBIDDEN_DEALER_WEEKEND",
            "Market orders unavailable in weekend dealer session",
        )

    if intent.order_type == OrderTypeKind.BESTPRICE:
        raise ExecutionPolicyError(
            "BESTPRICE_DISABLED", "BESTPRICE (+0.3% collar) order type is not enabled on MVP"
        )
    if intent.order_type == OrderTypeKind.MARKET and not allow_market_orders:
        raise ExecutionPolicyError(
            "MARKET_ORDER_DISABLED", "MVP default uses limit orders (allow_market_orders=False)"
        )
