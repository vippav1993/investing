from __future__ import annotations

from decimal import Decimal

import pytest

from moex_agent.core.enums import OrderSide
from moex_agent.execution.costs import (
    CostModelError,
    ExecutionCostModel,
    TariffProfile,
    commission_for_fill,
    impact_bps,
    impacted_price,
    investor_tariff,
    monthly_fee_for_profile,
    premium_tariff,
    trader_tariff,
)


def test_commission_per_fill_and_minimum() -> None:
    profile = investor_tariff()
    assert commission_for_fill(profile, qty_shares=10, fill_price=Decimal(100)) == Decimal("3.00")
    minimum = profile.model_copy(update={"min_commission_rub": Decimal("50")})
    assert commission_for_fill(minimum, qty_shares=10, fill_price=Decimal(100)) == Decimal("50.00")
    with pytest.raises(CostModelError):
        commission_for_fill(profile, qty_shares=0, fill_price=Decimal(100))


def test_impact_direction_and_tick_conservatism() -> None:
    model = ExecutionCostModel(impact_y=Decimal("1"))
    buy = impacted_price(
        side=OrderSide.BUY,
        base_price=Decimal("100"),
        qty_shares=100,
        adv_shares=Decimal("10000"),
        sigma_day_bps=Decimal("200"),
        model=model,
        tick=Decimal("0.01"),
    )
    sell = impacted_price(
        side=OrderSide.SELL,
        base_price=Decimal("100"),
        qty_shares=100,
        adv_shares=Decimal("10000"),
        sigma_day_bps=Decimal("200"),
        model=model,
        tick=Decimal("0.01"),
    )
    assert buy > Decimal(100) > sell
    assert impact_bps(
        qty_shares=100, adv_shares=Decimal(10000), sigma_day_bps=Decimal(200), impact_y=Decimal(1)
    ) == Decimal(20)
    with pytest.raises(CostModelError):
        impact_bps(
            qty_shares=1, adv_shares=Decimal(0), sigma_day_bps=Decimal(1), impact_y=Decimal(1)
        )


def test_monthly_fee_rules() -> None:
    trader = trader_tariff()
    premium = premium_tariff()
    investor = investor_tariff()
    assert (
        monthly_fee_for_profile(investor, account_balance_rub=Decimal(0), had_operations=False) == 0
    )
    assert (
        monthly_fee_for_profile(trader, account_balance_rub=Decimal(1000), had_operations=False)
        == 0
    )
    assert monthly_fee_for_profile(
        trader, account_balance_rub=Decimal(1000), had_operations=True
    ) == Decimal("390.00")
    assert (
        monthly_fee_for_profile(trader, account_balance_rub=Decimal("1500000"), had_operations=True)
        == 0
    )
    assert monthly_fee_for_profile(
        premium, account_balance_rub=Decimal("3000000"), had_operations=True
    ) == Decimal("2990.00")
    assert (
        monthly_fee_for_profile(
            premium, account_balance_rub=Decimal("3000000.01"), had_operations=True
        )
        == 0
    )
    with pytest.raises(ValueError):
        TariffProfile(
            name="CUSTOM",
            commission_rate=Decimal("0.001"),
            monthly_fee_waiver_balance_rub=Decimal(10),
            waiver_mode="NONE",
            verified_at=investor.verified_at,
            source_url="https://example.com/tariff",
        )
