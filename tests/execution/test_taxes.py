from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from moex_agent.core.time import ensure_utc
from moex_agent.execution.taxes import (
    BuyTaxEvent,
    CashFlowTaxEvent,
    DividendTaxEvent,
    IisCloseTaxEvent,
    IisContributionDeductionEvent,
    SellTaxEvent,
    SplitTaxEvent,
    TaxAccountSpec,
    TaxEngine,
    TaxError,
    TaxLedgerResult,
    TaxRules,
    TransferSecuritiesEvent,
    YearTaxSummary,
    compute_progressive_tax,
    full_years_between,
    load_tax_rules,
    xirr,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
TAX_YAML = REPO_ROOT / "config" / "tax_rules.yaml"
D = Decimal


@pytest.fixture(scope="module")
def rules() -> TaxRules:
    return load_tax_rules(TAX_YAML)


def ts(y: int, m: int = 1, d: int = 1) -> datetime:
    return ensure_utc(datetime(y, m, d, 12, 0, tzinfo=UTC))


def buy(
    eid: str,
    scope: str,
    qty: str,
    price: str,
    y: int,
    m: int = 1,
    d: int = 1,
    fee: str = "0",
    org: bool = True,
) -> BuyTaxEvent:
    return BuyTaxEvent(
        event_id=eid,
        ts=ts(y, m, d),
        scope=scope,
        instrument_uid="SBER",
        qty_shares=D(qty),
        price_rub=D(price),
        fee_rub=D(fee),
        recognition_date=date(y, m, d),
        organized_market=org,
    )


def sell(
    eid: str,
    scope: str,
    qty: str,
    price: str,
    y: int,
    m: int = 1,
    d: int = 1,
    fee: str = "0",
    org: bool = True,
) -> SellTaxEvent:
    return SellTaxEvent(
        event_id=eid,
        ts=ts(y, m, d),
        scope=scope,
        instrument_uid="SBER",
        qty_shares=D(qty),
        price_rub=D(price),
        fee_rub=D(fee),
        recognition_date=date(y, m, d),
        organized_market=org,
    )


def year_view(result: TaxLedgerResult, year: int) -> YearTaxSummary:
    matches = [y for y in result.years if y.year == year]
    assert len(matches) == 1
    return matches[0]


def test_rules_load_and_meta(rules: TaxRules) -> None:
    assert rules.version == 1
    assert rules.verified_at == date(2026, 12, 25)
    assert rules.verified_at.isoformat() in str(rules.verified_at)
    assert len(rules.sources) >= 5
    assert all(s.startswith("https://") for s in rules.sources)
    with pytest.raises(ValidationError):
        TaxRules.model_validate({**rules.model_dump(mode="python"), "unknown_key": 1})


def test_schedules_2025_2026_and_2027_plus(rules: TaxRules) -> None:
    s25 = rules.schedule_for_year(2025)
    s26 = rules.schedule_for_year(2026)
    s27 = rules.schedule_for_year(2027)
    assert s25 == s26
    assert compute_progressive_tax(D("2400000"), s25.brackets) == D("312000")
    assert compute_progressive_tax(D("2500000"), s25.brackets) == D("327000")
    assert compute_progressive_tax(D("3000000"), s27.brackets) == D("402000")
    assert compute_progressive_tax(D("10000000"), s27.brackets) == D("1602000")
    assert compute_progressive_tax(D("100000000"), s27.brackets) == D("20402000")
    assert compute_progressive_tax(D("0"), s27.brackets) == D("0")
    with pytest.raises(TaxError) as exc:
        rules.schedule_for_year(2024)
    assert exc.value.code == "TAX_SCHEDULE_NOT_VERIFIED_FOR_YEAR"


def test_fifo_cost_and_fee_conservation_and_exact_numbers(rules: TaxRules) -> None:
    spec = TaxAccountSpec(scope="BRK")
    events = [
        buy("b1", "BRK", "10", "100", 2026, 3, 1, fee="10"),
        buy("b2", "BRK", "10", "120", 2026, 6, 1, fee="20"),
        sell("s1", "BRK", "15", "150", 2026, 9, 1, fee="15"),
    ]
    res = TaxEngine(rules, [spec]).run(events)
    assert len(res.closes) == 2
    c1, c2 = res.closes
    assert c1.qty_shares == D("10") and c1.cost_basis_rub == D("1000") and c1.buy_fee_rub == D("10")
    assert c2.qty_shares == D("5") and c2.cost_basis_rub == D("600") and c2.buy_fee_rub == D("10")
    assert sum(c.sell_fee_rub for c in res.closes) == D("15.00")
    assert sum(c.gross_proceeds_rub for c in res.closes) == D("2250.00")
    y = year_view(res, 2026)
    assert y.securities_organized_net_result_rub == D("615.00")
    assert y.agent_securities_tax_rub == D("80")
    assert y.taxpayer_securities_tax_rub == D("80")


def test_split_and_transfer_conserve_cost_and_block_ldv_after_iis(rules: TaxRules) -> None:
    brk = TaxAccountSpec(scope="BRK")
    iis = TaxAccountSpec(scope="IIS", is_iis=True, iis_opened_at=date(2024, 1, 10))
    events = [
        buy("b1", "IIS", "100", "200", 2024, 2, 1),
        SplitTaxEvent(
            event_id="sp1",
            ts=ts(2024, 6, 1),
            instrument_uid="SBER",
            ratio_new=D("3"),
            ratio_old=D("2"),
            effective_date=date(2024, 6, 1),
        ),
        TransferSecuritiesEvent(
            event_id="tr1",
            ts=ts(2025, 1, 10),
            from_scope="IIS",
            to_scope="BRK",
            instrument_uid="SBER",
            qty_shares=D("150"),
        ),
        sell("s1", "BRK", "150", "50", 2028, 2, 2),
    ]
    res = TaxEngine(rules, [brk, iis]).run(events)
    assert len(res.closes) == 1
    c = res.closes[0]
    assert c.qty_shares == D("150")
    assert c.cost_basis_rub == D("20000.00")
    assert c.was_on_iis is True
    assert c.ldv_eligible is False
    assert c.full_years_held == 4
    y = year_view(res, 2028)
    assert y.ldv_deduction_rub == D("0")
    assert y.securities_organized_net_result_rub == D("-12500.00")


def test_ldv_strictly_more_than_3_years_and_kcb_limit(rules: TaxRules) -> None:
    spec = TaxAccountSpec(scope="BRK")
    base_buy = buy("b1", "BRK", "1000", "100", 2022, 6, 15)
    exact_3y = TaxEngine(rules, [spec]).run(
        [base_buy, sell("s1", "BRK", "1000", "400", 2025, 6, 15)]
    )
    assert year_view(exact_3y, 2025).ldv_deduction_rub == D("0")
    assert year_view(exact_3y, 2025).taxpayer_securities_tax_rub == D("39000")

    after_3y = TaxEngine(rules, [spec]).run(
        [base_buy, sell("s1", "BRK", "1000", "400", 2025, 6, 16)]
    )
    assert year_view(after_3y, 2025).ldv_deduction_rub == D("300000.00")
    assert year_view(after_3y, 2025).taxpayer_securities_tax_rub == D("0")

    multi = [
        buy("m1", "BRK", "10000", "100", 2020, 1, 1),
        buy("m2", "BRK", "10000", "100", 2019, 1, 1),
        sell("ms1", "BRK", "20000", "1100", 2025, 6, 1),
    ]
    m_res = TaxEngine(rules, [spec]).run(multi)
    my = year_view(m_res, 2025)
    assert my.ldv_kcb == D("5.5000000000")
    assert my.ldv_limit_rub == D("16500000.00")
    assert my.ldv_deduction_rub == D("16500000.00")
    assert my.securities_taxable_base_taxpayer_rub == D("3500000.00")


def test_loss_carryforward_10y_boundary_and_non_organized_separate(rules: TaxRules) -> None:
    spec = TaxAccountSpec(scope="BRK")
    ok10 = TaxEngine(rules, [spec]).run(
        [
            buy("b25", "BRK", "1000", "100", 2025, 2, 1),
            sell("s25", "BRK", "1000", "50", 2025, 3, 1),
            buy("b35", "BRK", "1000", "100", 2035, 2, 1),
            sell("s35", "BRK", "1000", "150", 2035, 3, 1),
        ]
    )
    y25 = year_view(ok10, 2025)
    y35 = year_view(ok10, 2035)
    assert y25.securities_organized_loss_generated_rub == D("50000.00")
    assert y35.loss_carryforward_used_rub == D("50000.00")
    assert y35.taxpayer_securities_tax_rub == D("0")
    assert y35.agent_securities_tax_rub == D("6500")
    assert y35.loss_carryforward_tax_saving_rub == D("6500")
    assert y35.loss_carryforward_used_by_origin_year == {2025: D("50000.00")}

    expired = TaxEngine(rules, [spec]).run(
        [
            buy("b25", "BRK", "1000", "100", 2025, 2, 1),
            sell("s25", "BRK", "1000", "50", 2025, 3, 1),
            buy("b36", "BRK", "1000", "100", 2036, 2, 1),
            sell("s36", "BRK", "1000", "150", 2036, 3, 1),
        ]
    )
    y36 = year_view(expired, 2036)
    assert y36.expired_loss_rub == D("50000.00")
    assert y36.loss_carryforward_used_rub == D("0")
    assert y36.taxpayer_securities_tax_rub == D("6500")

    mixed = TaxEngine(rules, [spec]).run(
        [
            buy("nb1", "BRK", "10", "100", 2025, 1, 10, org=False),
            sell("ns1", "BRK", "10", "50", 2025, 2, 10, org=False),
            DividendTaxEvent(
                event_id="d1",
                ts=ts(2025, 5, 1),
                scope="BRK",
                instrument_uid="SBER",
                gross_rub=D("10000"),
                withheld_tax_rub=D("1300"),
                payment_date=date(2025, 5, 1),
            ),
        ]
    )
    my25 = year_view(mixed, 2025)
    assert my25.securities_non_organized_taxable_rub == D("0")
    assert my25.securities_non_organized_loss_not_carried_rub == D("500.00")
    assert mixed.remaining_loss_carryforward_by_year == {}
    assert my25.dividend_tax_assessed_rub == D("1300")
    assert my25.dividend_tax_additional_due_rub == D("0")
    assert my25.dividend_tax_overpaid_vs_assessed_rub == D("0")


def test_dividend_without_double_tax_and_loss_not_offset(rules: TaxRules) -> None:
    spec = TaxAccountSpec(scope="BRK")
    res = TaxEngine(rules, [spec]).run(
        [
            buy("b1", "BRK", "100", "100", 2026, 1, 5),
            sell("s1", "BRK", "100", "80", 2026, 2, 5),
            DividendTaxEvent(
                event_id="d1",
                ts=ts(2026, 7, 1),
                scope="BRK",
                instrument_uid="SBER",
                gross_rub=D("100000"),
                withheld_tax_rub=D("13000"),
                payment_date=date(2026, 7, 1),
            ),
            DividendTaxEvent(
                event_id="d2",
                ts=ts(2026, 8, 1),
                scope="BRK",
                instrument_uid="SBER",
                gross_rub=D("10000"),
                withheld_tax_rub=D("0"),
                payment_date=date(2026, 8, 1),
            ),
        ]
    )
    y = year_view(res, 2026)
    assert y.dividend_taxable_base_rub == D("110000.00")
    assert y.dividend_tax_assessed_rub == D("14300")
    assert y.dividend_tax_withheld_rub == D("13000.00")
    assert y.dividend_tax_additional_due_rub == D("1300")
    assert y.securities_organized_net_result_rub == D("-2000.00")
    assert y.taxpayer_total_tax_after_loss_carryforward_rub == D("14300")


def test_nonresident_flat_rates_and_no_deductions(rules: TaxRules) -> None:
    spec = TaxAccountSpec(scope="NR", tax_resident=False)
    res = TaxEngine(rules, [spec]).run(
        [
            buy("b1", "NR", "100", "100", 2026, 1, 5),
            sell("s1", "NR", "100", "300", 2026, 6, 5),
            DividendTaxEvent(
                event_id="d1",
                ts=ts(2026, 7, 1),
                scope="NR",
                instrument_uid="SBER",
                gross_rub=D("1000"),
                withheld_tax_rub=D("150"),
                payment_date=date(2026, 7, 1),
                is_russian_issuer=True,
            ),
        ]
    )
    y = year_view(res, 2026)
    assert y.agent_securities_tax_rub == D("6000")
    assert y.dividend_tax_assessed_rub == D("150")
    assert y.ldv_deduction_rub == D("0")


def test_iis_cumulative_lifetime_losses_and_withdrawal_caps(rules: TaxRules) -> None:
    iis = TaxAccountSpec(scope="IIS", is_iis=True, iis_opened_at=date(2025, 1, 10))

    def base_events(sell2_price: str) -> list:
        return [
            buy("b1", "IIS", "100", "1000", 2025, 2, 1),
            sell("s1", "IIS", "100", "1500", 2025, 3, 1),
            CashFlowTaxEvent(
                event_id="w1",
                ts=ts(2025, 4, 1),
                scope="IIS",
                direction="WITHDRAWAL",
                amount_rub=D("50000"),
                flow_date=date(2025, 4, 1),
            ),
            buy("b2", "IIS", "100", "1000", 2025, 5, 1),
            sell("s2", "IIS", "100", sell2_price, 2025, 6, 1),
            CashFlowTaxEvent(
                event_id="w2",
                ts=ts(2026, 1, 15),
                scope="IIS",
                direction="WITHDRAWAL",
                amount_rub=D("50000"),
                flow_date=date(2026, 1, 15),
            ),
        ]

    # Round 1 profit = 50 000; taxed base 50 000 in 2025 -> 6 500; already_taxed_base = 50 000.
    # sell2 @ 1600 -> profit 60 000 -> cum = 110 000, untaxed = 60 000, withdrawal 50 000 taxed on 50 000.
    r_up = TaxEngine(rules, [iis]).run(base_events("1600"))
    assert year_view(r_up, 2025).iis_agent_tax_assessed_rub == D("6500")
    assert year_view(r_up, 2026).iis_agent_tax_assessed_rub == D("6500")

    # sell2 @ 1000 -> loss 0 -> cum = 50 000 == already_taxed_base -> untaxed 0 -> tax 0.
    r_eq = TaxEngine(rules, [iis]).run(base_events("1000"))
    assert year_view(r_eq, 2026).iis_agent_tax_assessed_rub == D("0")

    # sell2 @ 500 -> loss -50 000 -> cum = 0 < already_taxed 50 000 -> payout NOT taxed twice.
    r_below = TaxEngine(rules, [iis]).run(base_events("500"))
    assert year_view(r_below, 2026).iis_agent_tax_assessed_rub == D("0")


def test_iis3_contribution_benefit_clawback_and_income_deduction(rules: TaxRules) -> None:
    iis = TaxAccountSpec(scope="IIS3", is_iis=True, iis_opened_at=date(2024, 3, 1))
    res = TaxEngine(rules, [iis]).run(
        [
            CashFlowTaxEvent(
                event_id="dep1",
                ts=ts(2025, 3, 5),
                scope="IIS3",
                direction="DEPOSIT",
                amount_rub=D("500000"),
                flow_date=date(2025, 3, 5),
            ),
            IisContributionDeductionEvent(
                event_id="cd1",
                ts=ts(2025, 4, 1),
                scope="IIS3",
                claim_year=2025,
                other_shared_limit_used_rub=D("0"),
                taxable_income_for_deduction_rub=D("1000000"),
                already_paid_tax_rub=D("40000"),
            ),
            buy("b1", "IIS3", "100", "1000", 2025, 4, 2),
            sell("s1", "IIS3", "100", "3000", 2025, 5, 1),
            IisCloseTaxEvent(
                event_id="cl1",
                ts=ts(2027, 3, 1),
                scope="IIS3",
                closed_date=date(2027, 3, 1),
                voluntary_without_transfer=True,
            ),
        ]
    )
    y25 = year_view(res, 2025)
    y27 = year_view(res, 2027)
    assert y25.iis_contribution_deduction_base_rub == D("400000.00")
    assert y25.iis_contribution_tax_benefit_rub == D("40000")
    closure = res.iis_closures[0]
    assert closure.min_holding_term_ok is False
    assert closure.income_deduction_applied_rub == D("0")
    assert closure.clawback_contribution_tax_rub == D("40000")
    assert y27.iis_contribution_tax_clawback_rub == D("40000")
    assert y27.iis_agent_tax_assessed_rub == D("26000")

    mature = TaxEngine(rules, [iis]).run(
        [
            buy("b1", "IIS3", "100", "1000", 2025, 4, 1),
            sell("s1", "IIS3", "100", "3000", 2025, 5, 1),
            DividendTaxEvent(
                event_id="div1",
                ts=ts(2025, 6, 1),
                scope="IIS3",
                instrument_uid="SBER",
                gross_rub=D("500000"),
                withheld_tax_rub=D("65000"),
                payment_date=date(2025, 6, 1),
            ),
            IisCloseTaxEvent(
                event_id="cl1",
                ts=ts(2029, 3, 1),
                scope="IIS3",
                closed_date=date(2029, 3, 1),
            ),
        ]
    )
    y29 = year_view(mature, 2029)
    assert mature.iis_closures[0].min_holding_term_ok is True
    assert y29.iis_income_deduction_applied_rub == D("200000.00")
    assert y29.iis_agent_tax_assessed_rub == D("0")
    assert y29.iis_contribution_tax_clawback_rub == D("0")
    assert year_view(mature, 2025).dividend_tax_assessed_rub == D("65000")

    transfer = TaxEngine(
        rules,
        [
            TaxAccountSpec(scope="IIS3A", is_iis=True, iis_opened_at=date(2025, 1, 15)),
            TaxAccountSpec(scope="IIS3B", is_iis=True, iis_opened_at=date(2025, 6, 15)),
        ],
    ).run(
        [
            CashFlowTaxEvent(
                event_id="dep1",
                ts=ts(2025, 1, 20),
                scope="IIS3A",
                direction="DEPOSIT",
                amount_rub=D("300000"),
                flow_date=date(2025, 1, 20),
            ),
            buy("b1", "IIS3A", "100", "1000", 2025, 2, 1),
            sell("s1", "IIS3A", "100", "3000", 2025, 3, 1),
            IisCloseTaxEvent(
                event_id="cl1",
                ts=ts(2025, 7, 1),
                scope="IIS3A",
                closed_date=date(2025, 7, 1),
                transfer_target_scope="IIS3B",
            ),
            CashFlowTaxEvent(
                event_id="w1",
                ts=ts(2025, 8, 1),
                scope="IIS3B",
                direction="WITHDRAWAL",
                amount_rub=D("100000"),
                flow_date=date(2025, 8, 1),
            ),
            IisContributionDeductionEvent(
                event_id="cd1",
                ts=ts(2026, 4, 1),
                scope="IIS3A",
                claim_year=2025,
                taxable_income_for_deduction_rub=D("1000000"),
            ),
        ]
    )
    assert transfer.iis_closures[0].transfer_to_other_iis is True
    assert transfer.iis_closures[0].clawback_contribution_tax_rub == D("0")
    assert year_view(transfer, 2025).iis_agent_tax_assessed_rub == D("13000")
    assert year_view(transfer, 2025).iis_contribution_tax_benefit_rub == D("39000")


def test_iis3_30m_cap_and_count_limit_and_legacy_iis(rules: TaxRules) -> None:
    a = TaxAccountSpec(scope="A", is_iis=True, iis_opened_at=date(2024, 1, 10))
    b = TaxAccountSpec(scope="B", is_iis=True, iis_opened_at=date(2024, 1, 10))
    events = []
    for scope in ("A", "B"):
        events.append(buy(f"b-{scope}", scope, "10", "100000", 2024, 2, 1))
        events.append(sell(f"s-{scope}", scope, "10", "3100000", 2025, 2, 1))
    events.extend(
        [
            IisCloseTaxEvent(
                event_id="c1",
                ts=ts(2029, 1, 10),
                scope="A",
                closed_date=date(2029, 1, 10),
                other_active_iis_contracts=1,
            ),
            IisCloseTaxEvent(
                event_id="c2",
                ts=ts(2029, 1, 11),
                scope="B",
                closed_date=date(2029, 1, 11),
                other_active_iis_contracts=1,
            ),
        ]
    )
    res = TaxEngine(rules, [a, b]).run(events)
    y29 = year_view(res, 2029)
    assert y29.iis_income_deduction_applied_rub == D("30000000.00")
    assert y29.iis_taxable_base_assessed_rub == D("30000000.00")
    assert y29.iis_agent_tax_assessed_rub == D("5402000")
    assert res.iis_closures[0].income_deduction_applied_rub == D("30000000.00")
    assert res.iis_closures[1].income_deduction_applied_rub == D("0")

    over_count = TaxEngine(rules, [a]).run(
        [
            buy("b1", "A", "10", "100000", 2024, 2, 1),
            sell("s1", "A", "10", "110000", 2024, 3, 1),
            IisCloseTaxEvent(
                event_id="c1",
                ts=ts(2029, 1, 10),
                scope="A",
                closed_date=date(2029, 1, 10),
                other_active_iis_contracts=3,
            ),
        ]
    )
    assert over_count.iis_closures[0].min_holding_term_ok is True
    assert over_count.iis_closures[0].contract_count_ok is False
    assert over_count.iis_closures[0].income_deduction_applied_rub == D("0")
    assert over_count.iis_closures[0].clawback_contribution_tax_rub == D("0")

    legacy_income = TaxAccountSpec(
        scope="OLD",
        is_iis=True,
        iis_opened_at=date(2022, 5, 1),
        legacy_iis_income_deduction_chosen=True,
    )
    leg_res = TaxEngine(rules, [legacy_income]).run(
        [
            buy("b1", "OLD", "10", "100000", 2022, 6, 1),
            sell("s1", "OLD", "10", "5100000", 2024, 6, 1),
            IisCloseTaxEvent(
                event_id="c1",
                ts=ts(2025, 5, 1),
                scope="OLD",
                closed_date=date(2025, 5, 1),
            ),
        ]
    )
    assert leg_res.iis_closures[0].income_deduction_applied_rub == D("50000000.00")
    assert year_view(leg_res, 2025).iis_agent_tax_assessed_rub == D("0")

    with pytest.raises(TaxError) as exc:
        TaxEngine(rules, [legacy_income]).run(
            [
                CashFlowTaxEvent(
                    event_id="dep",
                    ts=ts(2025, 1, 15),
                    scope="OLD",
                    direction="DEPOSIT",
                    amount_rub=D("100000"),
                    flow_date=date(2025, 1, 15),
                ),
                IisContributionDeductionEvent(
                    event_id="cd",
                    ts=ts(2025, 4, 1),
                    scope="OLD",
                    claim_year=2025,
                    taxable_income_for_deduction_rub=D("500000"),
                ),
            ]
        )
    assert exc.value.code == "TAX_IIS_LEGACY_DEDUCTION_CONFLICT"


def test_errors_and_determinism_and_extra_forbid(rules: TaxRules) -> None:
    spec = TaxAccountSpec(scope="BRK")
    with pytest.raises(TaxError) as e1:
        TaxEngine(rules, [spec]).run([sell("s1", "BRK", "1", "100", 2026, 2, 1)])
    assert e1.value.code == "TAX_OVERSELL"

    with pytest.raises(TaxError) as e2:
        TaxEngine(rules, [spec]).run(
            [
                buy("b1", "BRK", "10", "100", 2026, 1, 1),
                buy("b1", "BRK", "10", "100", 2026, 1, 2),
            ]
        )
    assert e2.value.code == "DUPLICATE_TAX_EVENT_ID"

    evs = [
        buy("b1", "BRK", "10", "100", 2026, 1, 1),
        buy("b2", "BRK", "5", "120", 2026, 2, 1),
        sell("s1", "BRK", "12", "150", 2026, 3, 1, fee="7"),
    ]
    r1 = TaxEngine(rules, [spec]).run(evs)
    r2 = TaxEngine(rules, [spec]).run(list(reversed(evs)))
    assert r1.model_dump(mode="json") == r2.model_dump(mode="json")

    with pytest.raises(TaxError) as e3:
        TaxEngine(
            rules,
            [spec, TaxAccountSpec(scope="NR", tax_resident=False)],
        )
    assert e3.value.code == "TAX_RESIDENCY_MIXED"


def test_xirr_cases() -> None:
    val = xirr([(date(2025, 1, 1), D("-100000")), (date(2026, 1, 1), D("110000"))])
    assert val is not None and abs(val - D("0.1")) < D("0.000001")
    assert xirr([(date(2025, 1, 1), D("-100")), (date(2025, 2, 1), D("-50"))]) is None
    assert xirr([(date(2025, 1, 1), D("100")), (date(2025, 2, 1), D("50"))]) is None
    assert xirr([]) is None


def test_helpers_full_years_between() -> None:
    assert full_years_between(date(2024, 2, 29), date(2027, 2, 28)) == 3
    assert full_years_between(date(2024, 2, 29), date(2027, 3, 1)) == 3


@given(
    st.lists(
        st.tuples(
            st.integers(min_value=1, max_value=3),
            st.integers(min_value=1, max_value=50),
            st.integers(min_value=50, max_value=500),
            st.integers(min_value=0, max_value=5),
        ),
        min_size=2,
        max_size=10,
    )
)
@settings(max_examples=80, deadline=None)
def test_property_cost_and_share_conservation(raw: list[tuple[int, int, int, int]]) -> None:
    tax_rules = load_tax_rules(TAX_YAML)
    lots: list[int] = []
    events: list = []
    total_buys_cost = D("0")
    for seq, (kind, qty, price, fee) in enumerate(raw, start=1):
        day = date(2025, 1, 1) + timedelta(days=seq)
        moment = ensure_utc(datetime(day.year, day.month, day.day, 12, 0, tzinfo=UTC))
        if kind <= 2:
            lots.append(qty)
            total_buys_cost += D(qty) * D(price)
            events.append(
                BuyTaxEvent(
                    event_id=f"e{seq:03d}",
                    ts=moment,
                    scope="BRK",
                    instrument_uid="SBER",
                    qty_shares=D(qty),
                    price_rub=D(price),
                    fee_rub=D(fee),
                    recognition_date=day,
                )
            )
        elif sum(lots) >= qty:
            rem = qty
            new_lots: list[int] = []
            for lq in lots:
                take = min(lq, rem)
                rem -= take
                if lq > take:
                    new_lots.append(lq - take)
            lots = new_lots
            events.append(
                SellTaxEvent(
                    event_id=f"e{seq:03d}",
                    ts=moment,
                    scope="BRK",
                    instrument_uid="SBER",
                    qty_shares=D(qty),
                    price_rub=D(price),
                    fee_rub=D(fee),
                    recognition_date=day,
                )
            )

    spec = TaxAccountSpec(scope="BRK")
    res = TaxEngine(tax_rules, [spec]).run(events)
    total_closed_cost = sum((c.cost_basis_rub for c in res.closes), D("0"))
    total_open_cost = sum((lot.cost_basis_rub for lot in res.open_lots), D("0"))
    assert abs(total_closed_cost + total_open_cost - total_buys_cost) < D("0.5")
    closed_shares = sum((c.qty_shares for c in res.closes), D("0"))
    open_shares = sum((lot.qty_shares for lot in res.open_lots), D("0"))
    sold_shares = sum((e.qty_shares for e in events if isinstance(e, SellTaxEvent)), D("0"))
    assert closed_shares == D(sold_shares)
    assert open_shares == D(sum(lots))
    for y in res.years:
        assert y.securities_taxable_base_taxpayer_rub >= 0
        assert y.securities_taxable_base_agent_rub >= 0
        assert y.ldv_deduction_rub >= 0
        assert y.loss_carryforward_used_rub >= 0
