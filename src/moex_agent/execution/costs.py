from __future__ import annotations

from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from moex_agent.core.enums import OrderSide

CENT = Decimal("0.01")


class CostModelError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class TariffProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: Literal["INVESTOR", "TRADER", "PREMIUM", "CUSTOM"]
    commission_rate: Decimal = Field(ge=0, le=1)
    min_commission_rub: Decimal = Field(default=Decimal("0"), ge=0)
    exchange_fee_rate: Decimal = Field(default=Decimal("0"), ge=0, le=1)
    monthly_fee_rub: Decimal = Field(default=Decimal("0"), ge=0)
    monthly_fee_waiver_balance_rub: Decimal | None = Field(default=None, gt=0)
    waiver_mode: Literal["NONE", "AT_OR_ABOVE", "STRICTLY_ABOVE"] = "NONE"
    verified_at: date
    source_url: str = Field(pattern=r"^https://")

    @model_validator(mode="after")
    def check_waiver(self) -> Self:
        if self.waiver_mode == "NONE" and self.monthly_fee_waiver_balance_rub is not None:
            raise ValueError("waiver balance requires an active waiver_mode")
        if self.waiver_mode != "NONE" and self.monthly_fee_waiver_balance_rub is None:
            raise ValueError("waiver_mode requires monthly_fee_waiver_balance_rub")
        return self


class ExecutionCostModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    liquidity_haircut: Decimal = Field(default=Decimal("0.5"), gt=0, le=1)
    impact_y: Decimal = Field(default=Decimal("1.0"), gt=0)
    rounding: Literal["DECIMAL_EXACT"] = "DECIMAL_EXACT"


def investor_tariff() -> TariffProfile:
    return TariffProfile(
        name="INVESTOR",
        commission_rate=Decimal("0.003"),
        monthly_fee_rub=Decimal("0"),
        verified_at=date(2026, 12, 24),
        source_url="https://www.tbank.ru/invest/tariffs/",
    )


def trader_tariff() -> TariffProfile:
    return TariffProfile(
        name="TRADER",
        commission_rate=Decimal("0.0005"),
        monthly_fee_rub=Decimal("390"),
        monthly_fee_waiver_balance_rub=Decimal("1500000"),
        waiver_mode="AT_OR_ABOVE",
        verified_at=date(2026, 12, 24),
        source_url="https://www.tbank.ru/invest/tariffs/",
    )


def premium_tariff() -> TariffProfile:
    return TariffProfile(
        name="PREMIUM",
        commission_rate=Decimal("0.0004"),
        monthly_fee_rub=Decimal("2990"),
        monthly_fee_waiver_balance_rub=Decimal("3000000"),
        waiver_mode="STRICTLY_ABOVE",
        verified_at=date(2026, 12, 24),
        source_url="https://www.tbank.ru/invest/tariffs/",
    )


def commission_for_fill(profile: TariffProfile, *, qty_shares: int, fill_price: Decimal) -> Decimal:
    if qty_shares < 1 or fill_price <= 0:
        raise CostModelError("FILL_AMOUNT_INVALID", "qty_shares must be >= 1 and price > 0")
    notional = Decimal(qty_shares) * fill_price
    broker_commission = max(profile.min_commission_rub, notional * profile.commission_rate)
    exchange_fee = notional * profile.exchange_fee_rate
    return (broker_commission + exchange_fee).quantize(CENT, rounding=ROUND_HALF_UP)


def impact_bps(
    *, qty_shares: int, adv_shares: Decimal, sigma_day_bps: Decimal, impact_y: Decimal
) -> Decimal:
    if qty_shares < 1 or adv_shares <= 0 or sigma_day_bps < 0 or impact_y <= 0:
        raise CostModelError("IMPACT_INPUT_INVALID", "Invalid impact model inputs")
    participation = Decimal(qty_shares) / adv_shares
    return impact_y * sigma_day_bps * participation.sqrt()


def impacted_price(
    *,
    side: OrderSide,
    base_price: Decimal,
    qty_shares: int,
    adv_shares: Decimal,
    sigma_day_bps: Decimal,
    model: ExecutionCostModel,
    tick: Decimal,
) -> Decimal:
    if base_price <= 0 or tick <= 0:
        raise CostModelError("BASE_PRICE_INVALID", "base_price and tick must be positive")
    bps = impact_bps(
        qty_shares=qty_shares,
        adv_shares=adv_shares,
        sigma_day_bps=sigma_day_bps,
        impact_y=model.impact_y,
    )
    direction = Decimal("1") if side == OrderSide.BUY else Decimal("-1")
    raw = base_price * (Decimal("1") + direction * bps / Decimal("10000"))
    rounding = ROUND_CEILING if side == OrderSide.BUY else ROUND_FLOOR
    result = (raw / tick).to_integral_value(rounding=rounding) * tick
    if result <= 0:
        raise CostModelError("IMPACTED_PRICE_NON_POSITIVE", "Impact produced non-positive price")
    return result.quantize(tick)


def monthly_fee_for_profile(
    profile: TariffProfile,
    *,
    account_balance_rub: Decimal,
    had_operations: bool,
) -> Decimal:
    if account_balance_rub < 0:
        raise CostModelError("BALANCE_NEGATIVE", "Account balance cannot be negative")
    if profile.monthly_fee_rub == 0 or not had_operations:
        return Decimal("0.00")
    waiver_balance = profile.monthly_fee_waiver_balance_rub
    if waiver_balance is not None:
        waived = (
            account_balance_rub >= waiver_balance
            if profile.waiver_mode == "AT_OR_ABOVE"
            else account_balance_rub > waiver_balance
        )
        if waived:
            return Decimal("0.00")
    return profile.monthly_fee_rub.quantize(CENT)
