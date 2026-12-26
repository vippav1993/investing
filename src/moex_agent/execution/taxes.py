"""Deterministic personal income tax (НДФЛ НК РФ) engine driven by verified YAML rules.

Verified 2026-12-25 against ConsultantPlus / zakonrf.info texts (sources in config/tax_rules.yaml):
- Separate bases (п. 6 ст. 210 НК РФ): dividends (пп. 3) never offset by securities losses or expenses and
  never double-taxed when ``withheld_tax_rub`` is reported; non-IIS organized vs non-organized securities
  bases are computed separately without cross-offsetting (п. 14 ст. 214.1).
- FIFO cost recognition (п. 13 ст. 214.1); cost and buy-fee pools are conserved exactly across partial
  sales, splits and transfers (full-lot consumption takes exact remaining pool amounts).
- Loss carryforward (п. 16 ст. 214.1, ст. 220.1): only non-IIS organized-market losses, FIFO by origin year,
  usable in the 10 tax periods following the loss year, bounded by the year's base; taxpayer declaration
  result (with carryforward) is reported separately from agent year-end tax (without prior-year carryforward,
  п. 5 ст. 220.1). Non-organized market losses never carry forward (п. 16 ст. 214.1).
- LDV (пп. 1 п. 1, п. 2 ст. 219.1): strictly more than 3 years of continuous holding (calendar anniversary
  ``date > anniversary``), excludes lots ever held on an IIS (п. 2 пп. 6), ``Кцб`` from holding years and
  proceeds ``Vi`` of profitable lots, annual limit ``Кцб * 3 000 000`` RUB, capped by positive base.
- Non-residents: no deductions (п. 3 ст. 210), flat rates from schedule (30% securities / 15% RU dividends,
  п. 3 ст. 224).
- IIS (ст. 214.9): base is cumulative net financial result from contract start; losses offset gains across
  periods inside the contract life (backward and forward via net unassessed pool), never after closure
  (п. 6 ст. 220.1) and never against non-IIS scopes (п. 2 ст. 214.9). Agent assesses tax on external cash
  payouts (capped by unassessed result and payout size) and contract termination; transfers of all assets
  to another IIS defer tax and carry cumulative pools. Income deduction on closure requires minimum term
  (ст. 219.2 п. 4 year schedule: 5y for 2024-2026, 6..9y for 2027-2030, 10y after; legacy IIS 3y) and contract
  count limit, capped at 30M RUB per tax year across IIS-3 closures (legacy IIS income deduction uncapped by
  30M limit per п. 4 ст. 219.1). Early voluntary closure without asset transfer before minimum term claws back
  granted contribution-deduction tax benefit (п. 2 пп. 6 ст. 219.2, п. 3 пп. 4 ст. 219.1); penalties on tax
  are outside scope and flagged explicitly. Contribution benefit is a taxpayer-level deduction reported
  outside Sharpe/alpha and never netted against trade profit tax bases.
- Schedules from YAML by tax year (2025-2026: п. 1.1 ст. 224 13%/15%; 2027+: ФЗ № 363-ФЗ scale 13..22%).
  Years before the first verified schedule fail closed with TAX_SCHEDULE_NOT_VERIFIED_FOR_YEAR.
- Tax amounts rounded to whole RUB by п. 6 ст. 52 НК РФ (>= 50 kopecks rounds up).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext
from pathlib import Path
from typing import Annotated, Any, Literal, Self, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from moex_agent.core.time import UtcDatetime

ZERO = Decimal("0")
ONE = Decimal("1")
CENT = Decimal("0.01")


class TaxError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class _StrictFrozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TaxBracket(_StrictFrozen):
    up_to: Decimal | None = Field(default=None, gt=0)
    rate: Decimal = Field(gt=0, le=1)


class TaxSchedule(_StrictFrozen):
    effective_from: date
    law_ref: str = Field(min_length=1)
    brackets: list[TaxBracket] = Field(min_length=1)
    nonresident_securities_rate: Decimal = Field(gt=0, le=1)
    nonresident_dividend_rate: Decimal = Field(gt=0, le=1)
    law_ref_nonresident: str = Field(min_length=1)

    @model_validator(mode="after")
    def check_brackets(self) -> Self:
        previous: Decimal | None = None
        for idx, bracket in enumerate(self.brackets):
            if idx < len(self.brackets) - 1 and bracket.up_to is None:
                raise ValueError("only the last tax bracket may have up_to=null")
            if idx == len(self.brackets) - 1 and bracket.up_to is not None:
                raise ValueError("last tax bracket must be open-ended (up_to=null)")
            if bracket.up_to is not None:
                if previous is not None and bracket.up_to <= previous:
                    raise ValueError("tax bracket upper bounds must strictly increase")
                previous = bracket.up_to
        return self


class TaxRules(_StrictFrozen):
    version: int = Field(ge=1)
    verified_at: date
    notes: str = Field(min_length=1)
    sources: list[str] = Field(min_length=1)
    schedules: list[TaxSchedule] = Field(min_length=1)

    ldv_annual_base_rub: Decimal = Field(gt=0)
    ldv_min_holding_years_exclusive: int = Field(ge=1)
    ldv_law_ref: str = Field(min_length=1)

    loss_carryforward_years: int = Field(ge=1)
    loss_carryforward_law_ref: str = Field(min_length=1)

    iis3_opened_from: date
    iis_contribution_base_limit_rub: Decimal = Field(gt=0)
    iis3_income_deduction_limit_rub: Decimal = Field(gt=0)
    iis3_min_years_by_open_year: dict[int, int]
    iis_min_years_after_schedule_end: int = Field(ge=1)
    legacy_iis_income_deduction_min_years: int = Field(ge=1)
    iis3_max_other_iis_contracts: int = Field(ge=0)
    legacy_iis_max_other_iis_contracts: int = Field(ge=0)
    iis_law_ref: str = Field(min_length=1)

    rounding_mode: Literal["WHOLE_RUB_HALF_UP"]
    rounding_law_ref: str = Field(min_length=1)

    @model_validator(mode="after")
    def check_schedules(self) -> Self:
        prev_date: date | None = None
        for schedule in self.schedules:
            if prev_date is not None and schedule.effective_from <= prev_date:
                raise ValueError("schedules effective_from dates must strictly increase")
            prev_date = schedule.effective_from
        for key, value in self.iis3_min_years_by_open_year.items():
            if key < 2024 or value < 1:
                raise ValueError("iis3_min_years_by_open_year has invalid year or years value")
        return self

    def schedule_for_year(self, tax_year: int) -> TaxSchedule:
        chosen: TaxSchedule | None = None
        start = date(tax_year, 1, 1)
        for schedule in self.schedules:
            if schedule.effective_from <= start:
                chosen = schedule
            else:
                break
        if chosen is None:
            raise TaxError(
                "TAX_SCHEDULE_NOT_VERIFIED_FOR_YEAR",
                f"no verified schedule for tax year {tax_year}",
            )
        return chosen

    def is_iis3(self, opened_at: date) -> bool:
        return opened_at >= self.iis3_opened_from

    def min_years_for_iis(self, opened_at: date) -> int:
        if not self.is_iis3(opened_at):
            return self.legacy_iis_income_deduction_min_years
        year = opened_at.year
        if year in self.iis3_min_years_by_open_year:
            return self.iis3_min_years_by_open_year[year]
        if year > max(self.iis3_min_years_by_open_year):
            return self.iis_min_years_after_schedule_end
        return self.legacy_iis_income_deduction_min_years


class TaxAccountSpec(_StrictFrozen):
    scope: str = Field(min_length=1)
    is_iis: bool = False
    iis_opened_at: date | None = None
    tax_resident: bool = True
    legacy_iis_income_deduction_chosen: bool = False

    @model_validator(mode="after")
    def check_iis_fields(self) -> Self:
        if self.is_iis and self.iis_opened_at is None:
            raise ValueError("iis_opened_at is required for IIS scopes")
        if not self.is_iis and self.iis_opened_at is not None:
            raise ValueError("iis_opened_at is only allowed for IIS scopes")
        if self.legacy_iis_income_deduction_chosen and (not self.is_iis or not self.tax_resident):
            raise ValueError("legacy IIS income deduction requires resident IIS account")
        return self


class _EventBase(_StrictFrozen):
    event_id: str = Field(min_length=1)
    ts: UtcDatetime


class BuyTaxEvent(_EventBase):
    kind: Literal["BUY"] = "BUY"
    scope: str = Field(min_length=1)
    instrument_uid: str = Field(min_length=1)
    qty_shares: Decimal = Field(gt=0)
    price_rub: Decimal = Field(gt=0)
    fee_rub: Decimal = Field(default=ZERO, ge=0)
    recognition_date: date
    organized_market: bool = True


class SellTaxEvent(_EventBase):
    kind: Literal["SELL"] = "SELL"
    scope: str = Field(min_length=1)
    instrument_uid: str = Field(min_length=1)
    qty_shares: Decimal = Field(gt=0)
    price_rub: Decimal = Field(gt=0)
    fee_rub: Decimal = Field(default=ZERO, ge=0)
    recognition_date: date
    organized_market: bool = True


class DividendTaxEvent(_EventBase):
    kind: Literal["DIVIDEND"] = "DIVIDEND"
    scope: str = Field(min_length=1)
    instrument_uid: str = Field(min_length=1)
    gross_rub: Decimal = Field(gt=0)
    withheld_tax_rub: Decimal = Field(default=ZERO, ge=0)
    payment_date: date
    is_russian_issuer: bool = True

    @model_validator(mode="after")
    def check_withheld(self) -> Self:
        if self.withheld_tax_rub > self.gross_rub:
            raise ValueError("withheld_tax_rub cannot exceed gross_rub")
        return self


class CashFlowTaxEvent(_EventBase):
    kind: Literal["CASH_FLOW"] = "CASH_FLOW"
    scope: str = Field(min_length=1)
    direction: Literal["DEPOSIT", "WITHDRAWAL"]
    amount_rub: Decimal = Field(gt=0)
    flow_date: date
    contribution_eligible: bool = True
    external_withdrawal: bool = True


class TransferSecuritiesEvent(_EventBase):
    kind: Literal["TRANSFER_SECURITIES"] = "TRANSFER_SECURITIES"
    from_scope: str = Field(min_length=1)
    to_scope: str = Field(min_length=1)
    instrument_uid: str = Field(min_length=1)
    qty_shares: Decimal = Field(gt=0)

    @model_validator(mode="after")
    def check_distinct_scopes(self) -> Self:
        if self.from_scope == self.to_scope:
            raise ValueError("from_scope and to_scope must differ")
        return self


class SplitTaxEvent(_EventBase):
    kind: Literal["SPLIT"] = "SPLIT"
    instrument_uid: str = Field(min_length=1)
    ratio_new: Decimal = Field(gt=0)
    ratio_old: Decimal = Field(gt=0)
    effective_date: date


class IisContributionDeductionEvent(_EventBase):
    kind: Literal["IIS_CONTRIBUTION_DEDUCTION"] = "IIS_CONTRIBUTION_DEDUCTION"
    scope: str = Field(min_length=1)
    claim_year: int
    other_shared_limit_used_rub: Decimal = Field(default=ZERO, ge=0)
    taxable_income_for_deduction_rub: Decimal = Field(ge=0)
    already_paid_tax_rub: Decimal | None = Field(default=None, ge=0)


class IisCloseTaxEvent(_EventBase):
    kind: Literal["IIS_CLOSE"] = "IIS_CLOSE"
    scope: str = Field(min_length=1)
    closed_date: date
    transfer_target_scope: str | None = None
    other_active_iis_contracts: int = Field(default=0, ge=0)
    voluntary_without_transfer: bool = True

    @model_validator(mode="after")
    def check_target(self) -> Self:
        if self.transfer_target_scope is not None and self.transfer_target_scope == self.scope:
            raise ValueError("transfer_target_scope must differ from scope")
        return self


TaxEvent = Annotated[
    BuyTaxEvent
    | SellTaxEvent
    | DividendTaxEvent
    | CashFlowTaxEvent
    | TransferSecuritiesEvent
    | SplitTaxEvent
    | IisContributionDeductionEvent
    | IisCloseTaxEvent,
    Field(discriminator="kind"),
]

TAX_EVENT_ADAPTER: TypeAdapter[TaxEvent] = TypeAdapter(cast(Any, TaxEvent))


def load_tax_rules(path: Path) -> TaxRules:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TaxError("TAX_YAML_INVALID", "YAML root must be a mapping")
    return TaxRules.model_validate(raw)


def round_tax_rub(value: Decimal) -> Decimal:
    if value < 0:
        raise TaxError("TAX_NEGATIVE_TAX", f"cannot round negative tax {value}")
    return value.quantize(ONE, rounding=ROUND_HALF_UP)


def compute_progressive_tax(base: Decimal, brackets: Sequence[TaxBracket]) -> Decimal:
    if base <= 0:
        return ZERO
    tax = ZERO
    lower = ZERO
    for bracket in brackets:
        upper = bracket.up_to if bracket.up_to is not None else base
        effective_upper = min(base, upper)
        if effective_upper > lower:
            tax += (effective_upper - lower) * bracket.rate
            lower = effective_upper
        if base <= lower:
            break
    return tax


def compute_scale_tax(
    base: Decimal, schedule: TaxSchedule, *, flat_rate: Decimal | None = None
) -> Decimal:
    if base <= 0:
        return ZERO
    raw = (
        compute_progressive_tax(base, schedule.brackets) if flat_rate is None else base * flat_rate
    )
    return round_tax_rub(raw)


def _add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:
        return date(d.year + years, 2, 28)


def full_years_between(start: date, end: date) -> int:
    if end < start:
        raise TaxError("DATE_ORDER_INVALID", f"{end} < {start}")
    years = end.year - start.year
    if end < _add_years(start, years):
        years -= 1
    return years


def xirr(flows: Sequence[tuple[date, Decimal]]) -> Decimal | None:
    """Deterministic XIRR (ACT/365) via bisection with bracket expansion.

    Returns None when cash flows lack sign change (both negative or both positive) or no root
    is bracketed within rates in (-0.9999, 1000.0] (annual effective rate in decimal).
    """
    if not flows:
        return None
    ordered = sorted(flows, key=lambda item: item[0])
    values = [float(v) for _, v in ordered]
    if not (any(v < 0 for v in values) and any(v > 0 for v in values)):
        return None
    d0 = ordered[0][0]
    times = [(d - d0).days / 365.0 for d, _ in ordered]

    def npv(rate: float) -> float:
        total = 0.0
        for t, v in zip(times, values, strict=True):
            total += v / ((1.0 + rate) ** t)
        return total

    lo = -0.9999
    f_lo = npv(lo)
    hi = 10.0
    f_hi = npv(hi)
    for _ in range(8):
        if (f_lo <= 0 <= f_hi) or (f_hi <= 0 <= f_lo):
            break
        hi *= 10.0
        f_hi = npv(hi)
    else:
        return None
    if (f_lo <= 0 <= f_hi) is False and (f_hi <= 0 <= f_lo) is False:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2.0
        f_mid = npv(mid)
        if abs(f_mid) < 1e-11 or (hi - lo) < 1e-13:
            return Decimal(str(round(mid, 12)))
        if (f_lo < 0 and f_mid > 0) or (f_lo > 0 and f_mid < 0):
            hi = mid
            f_hi = f_mid
        else:
            lo = mid
            f_lo = f_mid
    return Decimal(str(round((lo + hi) / 2.0, 12)))


class LotCloseDetail(_StrictFrozen):
    scope: str
    instrument_uid: str
    origin_buy_event_id: str
    sell_event_id: str
    acquired_on: date
    closed_on: date
    qty_shares: Decimal
    gross_proceeds_rub: Decimal
    cost_basis_rub: Decimal
    buy_fee_rub: Decimal
    sell_fee_rub: Decimal
    gain_loss_rub: Decimal
    full_years_held: int = Field(ge=0)
    was_on_iis: bool
    is_organized_market: bool
    ldv_eligible: bool


class OpenTaxLotView(_StrictFrozen):
    scope: str
    instrument_uid: str
    origin_buy_event_id: str
    qty_shares: Decimal
    cost_basis_rub: Decimal
    buy_fee_rub: Decimal
    acquired_on: date
    was_on_iis: bool
    organized_market: bool


class YearTaxSummary(_StrictFrozen):
    year: int
    law_ref_rates: str
    securities_organized_net_result_rub: Decimal
    ldv_limit_rub: Decimal
    ldv_kcb: Decimal
    ldv_deduction_rub: Decimal
    loss_carryforward_used_rub: Decimal
    loss_carryforward_used_by_origin_year: dict[int, Decimal]
    expired_loss_rub: Decimal
    securities_organized_loss_generated_rub: Decimal
    securities_non_organized_taxable_rub: Decimal
    securities_non_organized_loss_not_carried_rub: Decimal
    securities_taxable_base_agent_rub: Decimal
    securities_taxable_base_taxpayer_rub: Decimal
    agent_securities_tax_rub: Decimal
    taxpayer_securities_tax_rub: Decimal
    loss_carryforward_tax_saving_rub: Decimal
    dividend_taxable_base_rub: Decimal
    dividend_tax_assessed_rub: Decimal
    dividend_tax_withheld_rub: Decimal
    dividend_tax_additional_due_rub: Decimal
    dividend_tax_overpaid_vs_assessed_rub: Decimal
    iis_taxable_base_assessed_rub: Decimal
    iis_income_deduction_applied_rub: Decimal
    iis_agent_tax_assessed_rub: Decimal
    iis_unused_loss_lapsed_rub: Decimal
    iis_contribution_deduction_base_rub: Decimal
    iis_contribution_tax_benefit_rub: Decimal
    iis_contribution_tax_clawback_rub: Decimal
    agent_total_tax_rub: Decimal
    taxpayer_total_tax_after_loss_carryforward_rub: Decimal

    @property
    def total_tax_for_portfolio_result_rub(self) -> Decimal:
        """Tax burden on trading/dividend results after legal loss carryforward (excl. contribution benefit)."""
        return self.taxpayer_total_tax_after_loss_carryforward_rub


class IisClosureDetail(_StrictFrozen):
    scope: str
    closed_date: date
    year: int
    transfer_to_other_iis: bool
    min_holding_term_ok: bool
    contract_count_ok: bool
    income_deduction_applied_rub: Decimal
    unused_loss_lapsed_rub: Decimal
    clawback_contribution_tax_rub: Decimal


class TaxLedgerResult(_StrictFrozen):
    rules_version: int
    rules_verified_at: date
    events_processed: int
    years: list[YearTaxSummary]
    closes: list[LotCloseDetail]
    open_lots: list[OpenTaxLotView]
    iis_closures: list[IisClosureDetail]
    remaining_loss_carryforward_by_year: dict[int, Decimal]
    total_agent_tax_rub: Decimal
    total_taxpayer_tax_after_loss_carryforward_rub: Decimal
    total_contribution_tax_benefit_rub: Decimal
    total_contribution_tax_clawback_rub: Decimal
    scope_note: str = (
        "Суммы налогов налогового агента и налогоплательщика разделены (ст. 220.1 п. 5). Вычет на взнос ИИС "
        "не уменьшает базу прибыли сделок и показ отдельно (декларационная льгота вне Sharpe/alpha). "
        "Пени при восстановлении налога за досрочное закрытие ИИС не рассчитываются (нужны даты фактического "
        "возврата в бюджет)."
    )


@dataclass
class _Lot:
    instrument_uid: str
    qty_shares: Decimal
    cost_rub: Decimal
    buy_fee_rub: Decimal
    acquired_on: date
    was_on_iis: bool
    organized_market: bool
    origin_event_id: str


@dataclass
class _AccountState:
    spec: TaxAccountSpec
    lots: dict[str, list[_Lot]] = field(default_factory=dict)
    cum_realized_pnl: Decimal = ZERO
    already_taxed_base: Decimal = ZERO
    granted_contribution_benefit_rub: Decimal = ZERO
    claimed_contribution: bool = False
    used_income_deduction: bool = False
    closed: bool = False
    closed_by_transfer: bool = False
    contribution_disqualified: bool = False


@dataclass
class _IisAssessmentRecord:
    year: int
    taxable_base_rub: Decimal
    income_deduction_rub: Decimal
    tax_rub: Decimal
    unused_loss_lapsed_rub: Decimal


@dataclass
class _ContributionClaimRecord:
    year: int
    deduction_base_rub: Decimal
    benefit_rub: Decimal


class TaxEngine:
    """Stateful chronological simulator; call ``run()`` once per event sequence."""

    def __init__(self, rules: TaxRules, accounts: Sequence[TaxAccountSpec]) -> None:
        if not accounts:
            raise TaxError("TAX_ACCOUNTS_EMPTY", "at least one account spec required")
        self.rules = rules
        self._states: dict[str, _AccountState] = {}
        residency = accounts[0].tax_resident
        for spec in accounts:
            if spec.tax_resident != residency:
                raise TaxError(
                    "TAX_RESIDENCY_MIXED",
                    "all accounts in one taxpayer run must share tax_residency",
                )
            if spec.scope in self._states:
                raise TaxError("TAX_DUPLICATE_SCOPE", spec.scope)
            self._states[spec.scope] = _AccountState(spec=spec)
        self._closes: list[LotCloseDetail] = []
        self._dividends: list[DividendTaxEvent] = []
        self._cash_flows: list[CashFlowTaxEvent] = []
        self._iis_assessments: list[_IisAssessmentRecord] = []
        self._iis_closures: list[IisClosureDetail] = []
        self._contribution_claims: list[_ContributionClaimRecord] = []
        self._clawbacks_by_year: dict[int, Decimal] = {}
        self._iis3_income_ded_used_by_year: dict[int, Decimal] = {}
        self._events_count = 0

    def _open_state(self, scope: str) -> _AccountState:
        state = self._states.get(scope)
        if state is None:
            raise TaxError("TAX_SCOPE_UNKNOWN", scope)
        if state.closed:
            raise TaxError("TAX_SCOPE_CLOSED", scope)
        return state

    def run(self, events: Sequence[TaxEvent]) -> TaxLedgerResult:
        ordered = sorted(events, key=lambda e: (e.ts, e.event_id))
        seen_ids: set[str] = set()
        with localcontext() as ctx:
            ctx.prec = 50
            for ev in ordered:
                if ev.event_id in seen_ids:
                    raise TaxError("DUPLICATE_TAX_EVENT_ID", ev.event_id)
                seen_ids.add(ev.event_id)
                self._apply(ev)
            self._events_count = len(ordered)
            years, remaining_losses = self._summarize_years()
            open_lots = self._collect_open_lots()
        total_agent = sum((y.agent_total_tax_rub for y in years), ZERO)
        total_taxpayer = sum(
            (y.taxpayer_total_tax_after_loss_carryforward_rub for y in years), ZERO
        )
        total_benefit = sum((y.iis_contribution_tax_benefit_rub for y in years), ZERO)
        total_clawback = sum((y.iis_contribution_tax_clawback_rub for y in years), ZERO)
        return TaxLedgerResult(
            rules_version=self.rules.version,
            rules_verified_at=self.rules.verified_at,
            events_processed=self._events_count,
            years=years,
            closes=self._closes,
            open_lots=open_lots,
            iis_closures=self._iis_closures,
            remaining_loss_carryforward_by_year=remaining_losses,
            total_agent_tax_rub=total_agent,
            total_taxpayer_tax_after_loss_carryforward_rub=total_taxpayer,
            total_contribution_tax_benefit_rub=total_benefit,
            total_contribution_tax_clawback_rub=total_clawback,
        )

    def _apply(self, ev: TaxEvent) -> None:
        if isinstance(ev, BuyTaxEvent):
            state = self._open_state(ev.scope)
            lot = _Lot(
                instrument_uid=ev.instrument_uid,
                qty_shares=ev.qty_shares,
                cost_rub=(ev.qty_shares * ev.price_rub).quantize(CENT),
                buy_fee_rub=ev.fee_rub.quantize(CENT),
                acquired_on=ev.recognition_date,
                was_on_iis=state.spec.is_iis,
                organized_market=ev.organized_market,
                origin_event_id=ev.event_id,
            )
            state.lots.setdefault(ev.instrument_uid, []).append(lot)
            return
        if isinstance(ev, SellTaxEvent):
            self._apply_sell(ev)
            return
        if isinstance(ev, DividendTaxEvent):
            self._open_state(ev.scope)
            self._dividends.append(ev)
            return
        if isinstance(ev, CashFlowTaxEvent):
            self._apply_cash_flow(ev)
            return
        if isinstance(ev, TransferSecuritiesEvent):
            self._apply_transfer(ev)
            return
        if isinstance(ev, SplitTaxEvent):
            ratio = ev.ratio_new / ev.ratio_old
            for state in self._states.values():
                queue = state.lots.get(ev.instrument_uid, [])
                for lot in queue:
                    lot.qty_shares = lot.qty_shares * ratio
            return
        if isinstance(ev, IisContributionDeductionEvent):
            self._apply_contribution_claim(ev)
            return
        self._apply_iis_close(ev)

    def _consume_fifo(
        self, queue: list[_Lot], qty: Decimal
    ) -> list[tuple[_Lot, Decimal, Decimal, Decimal]]:
        total_available = sum((lot.qty_shares for lot in queue), ZERO)
        if qty > total_available:
            raise TaxError(
                "TAX_OVERSELL",
                f"requested {qty} shares, available {total_available} (short disabled)",
            )
        remaining = qty
        parts: list[tuple[_Lot, Decimal, Decimal, Decimal]] = []
        keep_from = 0
        for idx, lot in enumerate(queue):
            if remaining <= 0:
                break
            if remaining >= lot.qty_shares:
                take = lot.qty_shares
                cost_part = lot.cost_rub
                fee_part = lot.buy_fee_rub
                snapshot = _Lot(
                    instrument_uid=lot.instrument_uid,
                    qty_shares=take,
                    cost_rub=cost_part,
                    buy_fee_rub=fee_part,
                    acquired_on=lot.acquired_on,
                    was_on_iis=lot.was_on_iis,
                    organized_market=lot.organized_market,
                    origin_event_id=lot.origin_event_id,
                )
                parts.append((snapshot, take, cost_part, fee_part))
                remaining -= take
                keep_from = idx + 1
            else:
                take = remaining
                cost_part = lot.cost_rub * (take / lot.qty_shares)
                fee_part = lot.buy_fee_rub * (take / lot.qty_shares)
                snapshot = _Lot(
                    instrument_uid=lot.instrument_uid,
                    qty_shares=take,
                    cost_rub=cost_part,
                    buy_fee_rub=fee_part,
                    acquired_on=lot.acquired_on,
                    was_on_iis=lot.was_on_iis,
                    organized_market=lot.organized_market,
                    origin_event_id=lot.origin_event_id,
                )
                parts.append((snapshot, take, cost_part, fee_part))
                lot.qty_shares -= take
                lot.cost_rub -= cost_part
                lot.buy_fee_rub -= fee_part
                remaining = ZERO
                keep_from = idx
                break
        del queue[:keep_from]
        return parts

    def _apply_sell(self, ev: SellTaxEvent) -> None:
        state = self._open_state(ev.scope)
        queue = state.lots.get(ev.instrument_uid, [])
        parts = self._consume_fifo(queue, ev.qty_shares)
        total_gross = ev.qty_shares * ev.price_rub
        fee_allocated = ZERO
        gross_allocated = ZERO
        for idx, (lot, take, cost_part, buy_fee_part) in enumerate(parts):
            is_last = idx == len(parts) - 1
            if is_last:
                sell_fee_part = ev.fee_rub - fee_allocated
                gross_part = total_gross - gross_allocated
            else:
                share_frac = take / ev.qty_shares
                sell_fee_part = ev.fee_rub * share_frac
                gross_part = total_gross * share_frac
            fee_allocated += sell_fee_part
            gross_allocated += gross_part
            gain_loss = gross_part - sell_fee_part - cost_part - buy_fee_part
            closed_on = ev.recognition_date
            full_years = full_years_between(lot.acquired_on, closed_on)
            held_more_than_min = closed_on > _add_years(
                lot.acquired_on, self.rules.ldv_min_holding_years_exclusive
            )
            is_org = lot.organized_market and ev.organized_market
            ldv_eligible = (
                state.spec.tax_resident and is_org and not lot.was_on_iis and held_more_than_min
            )
            detail = LotCloseDetail(
                scope=ev.scope,
                instrument_uid=lot.instrument_uid,
                origin_buy_event_id=lot.origin_event_id,
                sell_event_id=ev.event_id,
                acquired_on=lot.acquired_on,
                closed_on=closed_on,
                qty_shares=take.quantize(Decimal("0.000000000001")),
                gross_proceeds_rub=gross_part.quantize(CENT),
                cost_basis_rub=cost_part.quantize(CENT),
                buy_fee_rub=buy_fee_part.quantize(CENT),
                sell_fee_rub=sell_fee_part.quantize(CENT),
                gain_loss_rub=gain_loss.quantize(CENT),
                full_years_held=full_years,
                was_on_iis=lot.was_on_iis,
                is_organized_market=is_org,
                ldv_eligible=ldv_eligible,
            )
            self._closes.append(detail)
            if state.spec.is_iis:
                state.cum_realized_pnl += detail.gain_loss_rub

    def _apply_cash_flow(self, ev: CashFlowTaxEvent) -> None:
        self._cash_flows.append(ev)
        if ev.direction == "WITHDRAWAL":
            state = self._states.get(ev.scope)
            if state is None or state.closed:
                raise TaxError("TAX_SCOPE_UNKNOWN_OR_CLOSED", ev.scope)
            if state.spec.is_iis and ev.external_withdrawal:
                net_untaxed = state.cum_realized_pnl - state.already_taxed_base
                base = max(ZERO, min(ev.amount_rub, net_untaxed)).quantize(CENT)
                state.already_taxed_base += base
                schedule = self.rules.schedule_for_year(ev.flow_date.year)
                tax = compute_scale_tax(
                    base,
                    schedule,
                    flat_rate=None
                    if state.spec.tax_resident
                    else schedule.nonresident_securities_rate,
                )
                self._iis_assessments.append(
                    _IisAssessmentRecord(
                        year=ev.flow_date.year,
                        taxable_base_rub=base,
                        income_deduction_rub=ZERO,
                        tax_rub=tax,
                        unused_loss_lapsed_rub=ZERO,
                    )
                )

    def _apply_transfer(self, ev: TransferSecuritiesEvent) -> None:
        src = self._open_state(ev.from_scope)
        dst = self._open_state(ev.to_scope)
        queue = src.lots.get(ev.instrument_uid, [])
        parts = self._consume_fifo(queue, ev.qty_shares)
        dst_queue = dst.lots.setdefault(ev.instrument_uid, [])
        for snapshot, take, cost_part, fee_part in parts:
            dst_queue.append(
                _Lot(
                    instrument_uid=snapshot.instrument_uid,
                    qty_shares=take,
                    cost_rub=cost_part,
                    buy_fee_rub=fee_part,
                    acquired_on=snapshot.acquired_on,
                    was_on_iis=snapshot.was_on_iis,
                    organized_market=snapshot.organized_market,
                    origin_event_id=snapshot.origin_event_id,
                )
            )

    def _apply_contribution_claim(self, ev: IisContributionDeductionEvent) -> None:
        state = self._states.get(ev.scope)
        if state is None or (state.closed and not state.closed_by_transfer):
            raise TaxError("TAX_SCOPE_UNKNOWN_OR_CLOSED", ev.scope)
        spec = state.spec
        if not spec.is_iis or spec.iis_opened_at is None:
            raise TaxError("TAX_DEDUCTION_REQUIRES_IIS", ev.scope)
        if not spec.tax_resident:
            raise TaxError("TAX_DEDUCTION_NONRESIDENT_FORBIDDEN", ev.scope)
        if state.contribution_disqualified:
            raise TaxError("TAX_IIS_CONTRIBUTION_DISQUALIFIED", ev.scope)
        if not self.rules.is_iis3(spec.iis_opened_at) and (
            spec.legacy_iis_income_deduction_chosen or state.used_income_deduction
        ):
            raise TaxError("TAX_IIS_LEGACY_DEDUCTION_CONFLICT", ev.scope)

        year = ev.claim_year
        schedule = self.rules.schedule_for_year(year)
        claimed_bases = sum(
            (c.deduction_base_rub for c in self._contribution_claims if c.year == year), ZERO
        )
        limit = self.rules.iis_contribution_base_limit_rub
        already_used = max(claimed_bases, ev.other_shared_limit_used_rub)
        remaining_limit = max(ZERO, limit - already_used)
        eligible_contrib = sum(
            (
                c.amount_rub
                for c in self._cash_flows
                if c.scope == ev.scope
                and c.direction == "DEPOSIT"
                and c.contribution_eligible
                and c.flow_date.year == year
            ),
            ZERO,
        ).quantize(CENT)
        ded_base = min(eligible_contrib, remaining_limit).quantize(CENT)
        income_before = ev.taxable_income_for_deduction_rub
        income_after = max(ZERO, income_before - ded_base)
        flat = None if spec.tax_resident else schedule.nonresident_securities_rate
        tax_before = compute_scale_tax(income_before, schedule, flat_rate=flat)
        tax_after = compute_scale_tax(income_after, schedule, flat_rate=flat)
        benefit = max(ZERO, tax_before - tax_after)
        if ev.already_paid_tax_rub is not None:
            benefit = min(benefit, round_tax_rub(ev.already_paid_tax_rub))
        self._contribution_claims.append(
            _ContributionClaimRecord(year=year, deduction_base_rub=ded_base, benefit_rub=benefit)
        )
        state.granted_contribution_benefit_rub += benefit
        state.claimed_contribution = True

    def _apply_iis_close(self, ev: IisCloseTaxEvent) -> None:
        state = self._open_state(ev.scope)
        spec = state.spec
        if not spec.is_iis or spec.iis_opened_at is None:
            raise TaxError("TAX_CLOSE_REQUIRES_IIS_SCOPE", ev.scope)
        year = ev.closed_date.year
        schedule = self.rules.schedule_for_year(year)

        if ev.transfer_target_scope is not None:
            target = self._open_state(ev.transfer_target_scope)
            if not target.spec.is_iis:
                raise TaxError("TAX_TRANSFER_TARGET_NOT_IIS", ev.transfer_target_scope)
            for uid in sorted(state.lots):
                target_queue = target.lots.setdefault(uid, [])
                for lot in state.lots[uid]:
                    if lot.qty_shares > 0:
                        target_queue.append(lot)
            target.cum_realized_pnl += state.cum_realized_pnl
            target.already_taxed_base += state.already_taxed_base
            state.cum_realized_pnl = ZERO
            state.already_taxed_base = ZERO
            state.lots.clear()
            state.closed = True
            state.closed_by_transfer = True
            self._iis_closures.append(
                IisClosureDetail(
                    scope=ev.scope,
                    closed_date=ev.closed_date,
                    year=year,
                    transfer_to_other_iis=True,
                    min_holding_term_ok=True,
                    contract_count_ok=True,
                    income_deduction_applied_rub=ZERO,
                    unused_loss_lapsed_rub=ZERO,
                    clawback_contribution_tax_rub=ZERO,
                )
            )
            return

        is_iis3 = self.rules.is_iis3(spec.iis_opened_at)
        min_years = self.rules.min_years_for_iis(spec.iis_opened_at)
        min_term_ok = ev.closed_date >= _add_years(spec.iis_opened_at, min_years)
        count_limit = (
            self.rules.iis3_max_other_iis_contracts
            if is_iis3
            else self.rules.legacy_iis_max_other_iis_contracts
        )
        count_ok = ev.other_active_iis_contracts <= count_limit

        untaxed_before = state.cum_realized_pnl - state.already_taxed_base
        raw_base = max(ZERO, untaxed_before).quantize(CENT)
        unused_loss_lapsed = max(ZERO, -untaxed_before).quantize(CENT)

        deduction = ZERO
        if spec.tax_resident and min_term_ok and count_ok:
            mode_ok = (
                True
                if is_iis3
                else (spec.legacy_iis_income_deduction_chosen and not state.claimed_contribution)
            )
            if mode_ok and raw_base > 0:
                if is_iis3:
                    used_already = self._iis3_income_ded_used_by_year.get(year, ZERO)
                    cap_left = max(ZERO, self.rules.iis3_income_deduction_limit_rub - used_already)
                    deduction = min(raw_base, cap_left).quantize(CENT)
                    self._iis3_income_ded_used_by_year[year] = used_already + deduction
                else:
                    deduction = raw_base
                state.used_income_deduction = True

        taxable_base = max(ZERO, raw_base - deduction).quantize(CENT)
        flat = None if spec.tax_resident else schedule.nonresident_securities_rate
        tax = compute_scale_tax(taxable_base, schedule, flat_rate=flat)
        self._iis_assessments.append(
            _IisAssessmentRecord(
                year=year,
                taxable_base_rub=taxable_base,
                income_deduction_rub=deduction,
                tax_rub=tax,
                unused_loss_lapsed_rub=unused_loss_lapsed,
            )
        )

        clawback = ZERO
        if ev.voluntary_without_transfer and not min_term_ok:
            clawback = state.granted_contribution_benefit_rub
            if clawback > 0:
                self._clawbacks_by_year[year] = self._clawbacks_by_year.get(year, ZERO) + clawback
            state.contribution_disqualified = True
            state.granted_contribution_benefit_rub = ZERO

        state.already_taxed_base += taxable_base
        state.closed = True
        self._iis_closures.append(
            IisClosureDetail(
                scope=ev.scope,
                closed_date=ev.closed_date,
                year=year,
                transfer_to_other_iis=False,
                min_holding_term_ok=min_term_ok,
                contract_count_ok=count_ok,
                income_deduction_applied_rub=deduction,
                unused_loss_lapsed_rub=unused_loss_lapsed,
                clawback_contribution_tax_rub=clawback,
            )
        )

    def _collect_open_lots(self) -> list[OpenTaxLotView]:
        out: list[OpenTaxLotView] = []
        for scope in sorted(self._states):
            state = self._states[scope]
            for uid in sorted(state.lots):
                for lot in state.lots[uid]:
                    if lot.qty_shares <= 0:
                        continue
                    out.append(
                        OpenTaxLotView(
                            scope=scope,
                            instrument_uid=uid,
                            origin_buy_event_id=lot.origin_event_id,
                            qty_shares=lot.qty_shares.quantize(Decimal("0.000000000001")),
                            cost_basis_rub=lot.cost_rub.quantize(CENT),
                            buy_fee_rub=lot.buy_fee_rub.quantize(CENT),
                            acquired_on=lot.acquired_on,
                            was_on_iis=lot.was_on_iis,
                            organized_market=lot.organized_market,
                        )
                    )
        return out

    def _summarize_years(self) -> tuple[list[YearTaxSummary], dict[int, Decimal]]:
        resident = next(iter(self._states.values())).spec.tax_resident
        all_years: set[int] = set()
        non_iis_closes_by_year: dict[int, list[LotCloseDetail]] = {}
        for cl in self._closes:
            if self._states[cl.scope].spec.is_iis:
                continue
            all_years.add(cl.closed_on.year)
            non_iis_closes_by_year.setdefault(cl.closed_on.year, []).append(cl)
        for div in self._dividends:
            all_years.add(div.payment_date.year)
        for ass in self._iis_assessments:
            all_years.add(ass.year)
        for claim in self._contribution_claims:
            all_years.add(claim.year)
        for y in self._clawbacks_by_year:
            all_years.add(y)

        losses: dict[int, Decimal] = {}
        summaries: list[YearTaxSummary] = []
        for year in sorted(all_years):
            schedule = self.rules.schedule_for_year(year)
            year_closes = non_iis_closes_by_year.get(year, [])
            org_closes = [c for c in year_closes if c.is_organized_market]
            non_org_closes = [c for c in year_closes if not c.is_organized_market]

            net_org = sum((c.gain_loss_rub for c in org_closes), ZERO).quantize(CENT)
            ldv_pieces = [c for c in org_closes if c.ldv_eligible] if resident else []
            vi_by_years: dict[int, Decimal] = {}
            for piece in ldv_pieces:
                if piece.gain_loss_rub > 0:
                    vi_by_years[piece.full_years_held] = (
                        vi_by_years.get(piece.full_years_held, ZERO) + piece.gross_proceeds_rub
                    )
            vi_sum = sum(vi_by_years.values(), ZERO)
            kcb = (
                (sum((v * k for k, v in vi_by_years.items()), ZERO) / vi_sum).quantize(
                    Decimal("0.0000000001")
                )
                if vi_sum > 0
                else Decimal("0.0000000000")
            )
            ldv_limit = (kcb * self.rules.ldv_annual_base_rub).quantize(CENT) if resident else ZERO
            ldv_pool = max(ZERO, sum((c.gain_loss_rub for c in ldv_pieces), ZERO)).quantize(CENT)
            ldv_deduction = (
                min(ldv_limit, ldv_pool, max(ZERO, net_org)).quantize(CENT) if resident else ZERO
            )

            base_org_before_cf = max(ZERO, net_org - ldv_deduction).quantize(CENT)

            used_by_origin: dict[int, Decimal] = {}
            expired_loss = ZERO
            if resident:
                remaining_after_expiry: dict[int, Decimal] = {}
                for loss_year in sorted(losses):
                    amount = losses[loss_year]
                    if year - loss_year > self.rules.loss_carryforward_years:
                        expired_loss += amount
                    else:
                        remaining_after_expiry[loss_year] = amount
                losses = remaining_after_expiry

                taxable_org_after_cf = base_org_before_cf
                for loss_year in sorted(losses):
                    if taxable_org_after_cf <= 0:
                        break
                    available_loss = losses[loss_year]
                    if available_loss <= 0:
                        continue
                    use = min(taxable_org_after_cf, available_loss)
                    taxable_org_after_cf -= use
                    losses[loss_year] = available_loss - use
                    used_by_origin[loss_year] = use.quantize(CENT)
                losses = {k: v for k, v in losses.items() if v > 0}
                loss_generated = max(ZERO, -net_org).quantize(CENT)
                if loss_generated > 0:
                    losses[year] = losses.get(year, ZERO) + loss_generated
            else:
                taxable_org_after_cf = base_org_before_cf
                loss_generated = max(ZERO, -net_org).quantize(CENT)

            carryforward_used = sum(used_by_origin.values(), ZERO).quantize(CENT)
            non_org_net = sum((c.gain_loss_rub for c in non_org_closes), ZERO).quantize(CENT)
            non_org_taxable = max(ZERO, non_org_net).quantize(CENT)
            non_org_loss_not_carried = max(ZERO, -non_org_net).quantize(CENT)

            agent_base = (base_org_before_cf + non_org_taxable).quantize(CENT)
            taxpayer_base = (taxable_org_after_cf + non_org_taxable).quantize(CENT)
            sec_flat = None if resident else schedule.nonresident_securities_rate
            agent_sec_tax = compute_scale_tax(agent_base, schedule, flat_rate=sec_flat)
            taxpayer_sec_tax = compute_scale_tax(taxpayer_base, schedule, flat_rate=sec_flat)
            loss_cf_saving = max(ZERO, agent_sec_tax - taxpayer_sec_tax)

            year_dividends = [d for d in self._dividends if d.payment_date.year == year]
            div_base = sum((d.gross_rub for d in year_dividends), ZERO).quantize(CENT)
            if resident:
                div_tax = compute_scale_tax(div_base, schedule, flat_rate=None)
            else:
                ru_div = sum((d.gross_rub for d in year_dividends if d.is_russian_issuer), ZERO)
                other_div = sum(
                    (d.gross_rub for d in year_dividends if not d.is_russian_issuer), ZERO
                )
                div_tax = (
                    round_tax_rub(
                        ru_div * schedule.nonresident_dividend_rate
                        + other_div * schedule.nonresident_securities_rate
                    )
                    if div_base > 0
                    else ZERO
                )
            div_withheld_raw = sum((d.withheld_tax_rub for d in year_dividends), ZERO)
            div_withheld = div_withheld_raw.quantize(CENT)
            div_withheld_whole = round_tax_rub(div_withheld_raw) if div_withheld_raw > 0 else ZERO
            div_additional = max(ZERO, div_tax - div_withheld_whole)
            div_overpaid = max(ZERO, div_withheld_whole - div_tax)

            year_assessments = [a for a in self._iis_assessments if a.year == year]
            iis_taxable_base = sum((a.taxable_base_rub for a in year_assessments), ZERO).quantize(
                CENT
            )
            iis_income_ded = sum((a.income_deduction_rub for a in year_assessments), ZERO).quantize(
                CENT
            )
            iis_agent_tax = sum((a.tax_rub for a in year_assessments), ZERO)
            iis_unused_loss = sum(
                (a.unused_loss_lapsed_rub for a in year_assessments), ZERO
            ).quantize(CENT)

            year_claims = [c for c in self._contribution_claims if c.year == year]
            contrib_base = sum((c.deduction_base_rub for c in year_claims), ZERO).quantize(CENT)
            contrib_benefit = sum((c.benefit_rub for c in year_claims), ZERO)
            clawback = self._clawbacks_by_year.get(year, ZERO)

            agent_total = agent_sec_tax + div_tax + iis_agent_tax + clawback
            taxpayer_total = taxpayer_sec_tax + div_tax + iis_agent_tax + clawback
            summaries.append(
                YearTaxSummary(
                    year=year,
                    law_ref_rates=schedule.law_ref,
                    securities_organized_net_result_rub=net_org,
                    ldv_limit_rub=ldv_limit,
                    ldv_kcb=kcb,
                    ldv_deduction_rub=ldv_deduction,
                    loss_carryforward_used_rub=carryforward_used,
                    loss_carryforward_used_by_origin_year=used_by_origin,
                    expired_loss_rub=expired_loss.quantize(CENT),
                    securities_organized_loss_generated_rub=loss_generated,
                    securities_non_organized_taxable_rub=non_org_taxable,
                    securities_non_organized_loss_not_carried_rub=non_org_loss_not_carried,
                    securities_taxable_base_agent_rub=agent_base,
                    securities_taxable_base_taxpayer_rub=taxpayer_base,
                    agent_securities_tax_rub=agent_sec_tax,
                    taxpayer_securities_tax_rub=taxpayer_sec_tax,
                    loss_carryforward_tax_saving_rub=loss_cf_saving,
                    dividend_taxable_base_rub=div_base,
                    dividend_tax_assessed_rub=div_tax,
                    dividend_tax_withheld_rub=div_withheld,
                    dividend_tax_additional_due_rub=div_additional,
                    dividend_tax_overpaid_vs_assessed_rub=div_overpaid,
                    iis_taxable_base_assessed_rub=iis_taxable_base,
                    iis_income_deduction_applied_rub=iis_income_ded,
                    iis_agent_tax_assessed_rub=iis_agent_tax,
                    iis_unused_loss_lapsed_rub=iis_unused_loss,
                    iis_contribution_deduction_base_rub=contrib_base,
                    iis_contribution_tax_benefit_rub=contrib_benefit,
                    iis_contribution_tax_clawback_rub=clawback,
                    agent_total_tax_rub=agent_total,
                    taxpayer_total_tax_after_loss_carryforward_rub=taxpayer_total,
                )
            )
        return summaries, {k: v.quantize(CENT) for k, v in losses.items()}
