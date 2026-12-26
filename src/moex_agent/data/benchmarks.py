"""Pure PIT benchmark helpers: RUSFAR money-market yield and benchmark window returns.

RUSFAR values are annual percentage rates in percent (e.g. ``21.5`` means 21.5% per annum), matching
``data/iss_phase1.py`` ``RusfarRatePoint.rate_percent`` from ISS ``history.CLOSE`` on ``MMIX`` (verified
field 2026-12-25). In ``macro_observations`` RUSFAR rows are stored with ``series_code='RUSFAR'`` and
``unit='PERCENT_ANNUAL'``.

Cash yield convention (documented reference/benchmark accrual, NOT an automatic ledger cash posting):
for each calendar day ``d`` we use the latest PIT RUSFAR observation with ``observation_date <= d`` and
``available_ts <= end_of_day(d)``. Effective annual rate = ``max(0, rate_percent - haircut_bps / 100)``,
day accrual = ``max(0, cash_at_day_start_rub) * rate_eff / 100 / 365`` (ACT/365). If any day in the
requested window lacks a PIT RUSFAR observation, the result fails closed with ``available=False`` and
``yield_rub=None`` (partial sum is never presented as full yield).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal, localcontext

from pydantic import BaseModel, ConfigDict, Field

from moex_agent.core.time import UtcDatetime

CENT = Decimal("0.01")
ZERO = Decimal("0")


class RusfarObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    observation_date: date
    rate_percent: Decimal = Field(gt=0)
    available_ts: UtcDatetime
    source: str = Field(min_length=1)
    unit: str = "PERCENT_ANNUAL"


class RusfarCashYieldResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    available: bool
    yield_rub: Decimal | None
    total_days: int = Field(ge=0)
    covered_days: int = Field(ge=0)
    missing_rate_days_count: int = Field(ge=0)
    missing_rate_sample_dates: list[date] = Field(default_factory=list)
    cash_weighted_avg_rate_percent: Decimal | None = None
    haircut_bps: Decimal = ZERO
    basis: str = "ACT_365_DAILY_PIT_RUSFAR_MINUS_HAIRCUT"
    included_in_cash_ledger: bool = False
    note: str = (
        "Справочный доход/бенчмарк денежного рынка по PIT ставкам RUSFAR на остаток свободного кэша; "
        "не является проводкой cash_ledger (фактический процентный доход брокера попадает в кассу только "
        "из реальных операций брокера, иначе NAV был бы завышен дважды)."
    )


def _day_end_utc(d: date) -> datetime:
    return datetime.combine(d, time(23, 59, 59, 999999), tzinfo=UTC)


def rusfar_cash_yield(
    daily_cash_at_start: Sequence[tuple[date, Decimal]],
    observations: Sequence[RusfarObservation],
    *,
    haircut_bps: Decimal = ZERO,
) -> RusfarCashYieldResult:
    if haircut_bps < 0:
        raise ValueError("haircut_bps must be >= 0")
    ordered_obs = sorted(observations, key=lambda o: (o.available_ts, o.observation_date))
    valid_obs = [o for o in ordered_obs if o.unit == "PERCENT_ANNUAL"]

    days_sorted = sorted(daily_cash_at_start, key=lambda item: item[0])
    seen_days: set[date] = set()
    for d, _ in days_sorted:
        if d in seen_days:
            raise ValueError(f"duplicate daily_cash date {d}")
        seen_days.add(d)

    total_yield = ZERO
    weighted_rate_num = ZERO
    weight_den = ZERO
    missing: list[date] = []
    covered = 0

    for d, cash_start in days_sorted:
        cutoff = _day_end_utc(d)
        chosen: RusfarObservation | None = None
        for obs in valid_obs:
            if obs.observation_date <= d and obs.available_ts <= cutoff:
                chosen = obs
            elif obs.available_ts > cutoff:
                break
        base_cash = max(ZERO, cash_start)
        if chosen is None:
            missing.append(d)
            continue
        covered += 1
        eff_pct = max(ZERO, chosen.rate_percent - haircut_bps / Decimal("100"))
        daily_frac = eff_pct / Decimal("100") / Decimal("365")
        total_yield += base_cash * daily_frac
        weighted_rate_num += base_cash * eff_pct
        weight_den += base_cash

    complete = not missing and len(days_sorted) > 0
    avg_rate = (weighted_rate_num / weight_den) if weight_den > 0 else None
    return RusfarCashYieldResult(
        available=complete,
        yield_rub=total_yield.quantize(CENT, rounding=ROUND_HALF_UP) if complete else None,
        total_days=len(days_sorted),
        covered_days=covered,
        missing_rate_days_count=len(missing),
        missing_rate_sample_dates=missing[:5],
        cash_weighted_avg_rate_percent=avg_rate,
        haircut_bps=haircut_bps,
    )


def rusfar_compounded_return_bps(
    rate_points_pct: Sequence[Decimal], *, days_per_point: int = 1
) -> Decimal:
    """Compound money-market benchmark return in bps from annualized percent rates (ACT/365 per day)."""
    if not rate_points_pct or days_per_point < 1:
        raise ValueError("rate_points_pct non-empty and days_per_point >= 1 required")
    with localcontext() as ctx:
        ctx.prec = 50
        factor = Decimal("1")
        for r in rate_points_pct:
            if r < 0:
                raise ValueError("RUSFAR rate must be non-negative")
            daily = (r / Decimal("100")) / Decimal("365")
            factor *= (Decimal("1") + daily) ** days_per_point
        return (factor - Decimal("1")) * Decimal("10000")


def window_return_bps(p0: Decimal | None, p1: Decimal | None) -> Decimal | None:
    if p0 is None or p1 is None or p0 <= 0:
        return None
    return (p1 - p0) / p0 * Decimal("10000")


def macro_row_to_rusfar(
    observation_date: date,
    value: Decimal,
    available_ts: datetime,
    source: str,
    unit: str,
) -> RusfarObservation:
    return RusfarObservation(
        observation_date=observation_date,
        rate_percent=value,
        available_ts=available_ts,
        source=source,
        unit=unit,
    )
