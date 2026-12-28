"""Pure corporate-action calendar and backward price-adjustment math (MOEX T+1 and weekend sessions).

Stdlib-only deterministic functions. Rules follow the verified MOEX T+1 model:
- Three distinct dates per dividend: registry date R, last_buy_cal (last calendar session whose
  settlement date S(cal_d) <= R), ex_cal (first calendar session after last_buy_cal with S > R).
- Settlement date S(d) for a calendar session is the first NCC settlement day strictly after
  its exchange trade_session_date (weekend/holiday DSV D sessions belong to the next main-session day).
- Splits from ISS: `tradedate` is the first trading day in new share units; price factor is before/after,
  share-volume factor is after/before.
- Dividend cash amounts from the broker calendar are already expressed in current (post-split) share units,
  whereas historical raw bars are in the share units of their own date. We convert C_prev to current units
  with the cumulative split price factor of splits that took effect after C_prev's bar date.
- A backward dividend adjustment row is emitted only once the first main-session bar strictly after
  last_buy_date has already been observed (the ex-gap on main-session bars has factually happened).
  Future dividends stay in corporate_actions (for veto windows) and are never applied early.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

CENT = Decimal("0.01")
ONE = Decimal("1")
ZERO = Decimal("0")


@dataclass(frozen=True)
class SplitEvent:
    resume_date: date
    before: Decimal
    after: Decimal

    def __post_init__(self) -> None:
        if self.before <= 0 or self.after <= 0:
            raise ValueError("split before/after must be positive")

    @property
    def price_factor(self) -> Decimal:
        return self.before / self.after

    @property
    def volume_factor(self) -> Decimal:
        return self.after / self.before


@dataclass(frozen=True)
class SessionSettlement:
    cal_date: date
    trade_session_date: date
    settlement_date: date
    is_main_session: bool


@dataclass(frozen=True)
class DividendDates:
    reg_date: date
    last_buy_cal: date | None
    ex_cal: date | None
    ex_trade_session_date: date | None
    last_buy_source: str


def _next_settle_after(tsd: date, non_settle: set[date]) -> date:
    d = tsd + timedelta(days=1)
    for _ in range(45):
        if d.weekday() < 5 and d not in non_settle:
            return d
        d += timedelta(days=1)
    raise ValueError(f"no settlement date within 45 days after {tsd.isoformat()}")


def build_session_settlement_map(
    *,
    main_session_dates: Iterable[date],
    weekend_sessions: Mapping[date, date],
    non_settle_dates: Iterable[date],
    horizon_after: date,
    horizon_days: int = 60,
    extra_non_settle: Iterable[date] = (),
    extra_holiday_ds: Mapping[date, date] | None = None,
    no_ds_dates: Iterable[date] = (),
) -> list[SessionSettlement]:
    """Build ordered (calendar session date, exchange trade_session_date, settlement date) rows.

    `weekend_sessions` maps observed calendar DSV D date -> exchange TRADE_SESSION_DATE (from ISS sessions/5).
    Future main sessions are projected on weekdays not in non_settle (or extra_non_settle); future weekend
    DSV D sessions on Sat/Sun except no_ds_dates, projected onto next main-session day.
    """
    non_settle = set(non_settle_dates) | set(extra_non_settle)
    holiday_ds = dict(extra_holiday_ds or {})
    no_ds = set(no_ds_dates)

    hist_main = {d for d in main_session_dates if d <= horizon_after}
    ord_main = set(hist_main)
    for i in range(1, horizon_days + 1):
        d = horizon_after + timedelta(days=i)
        if d.weekday() < 5 and d not in non_settle and d not in holiday_ds:
            ord_main.add(d)
    ord_main_sorted = sorted(ord_main)

    ds_map: dict[date, date] = {k: v for k, v in weekend_sessions.items() if k <= horizon_after}
    for i in range(0, horizon_days + 1):
        d = horizon_after + timedelta(days=i)
        if d.weekday() >= 5 and d not in no_ds and d not in non_settle and d not in ds_map:
            after = [x for x in ord_main_sorted if x > d]
            if after:
                ds_map[d] = after[0]
    ds_map.update(holiday_ds)

    by_cal: dict[date, SessionSettlement] = {}
    for tsd in ord_main_sorted:
        by_cal[tsd] = SessionSettlement(
            cal_date=tsd,
            trade_session_date=tsd,
            settlement_date=_next_settle_after(tsd, non_settle),
            is_main_session=True,
        )
    for cal_d, tsd in ds_map.items():
        if cal_d not in by_cal:
            by_cal[cal_d] = SessionSettlement(
                cal_date=cal_d,
                trade_session_date=tsd,
                settlement_date=_next_settle_after(tsd, non_settle),
                is_main_session=False,
            )
    return sorted(by_cal.values(), key=lambda s: s.cal_date)


def dividend_three_dates(
    reg_date: date,
    sessions_map: Sequence[SessionSettlement],
    *,
    last_buy_hint: date | None = None,
) -> DividendDates:
    """Compute last_buy_cal / ex_cal / ex_trade_session_date; broker last_buy hint takes precedence."""
    calc_last_buy: date | None = None
    calc_ex_cal: date | None = None
    calc_ex_tsd: date | None = None
    for s in sorted(sessions_map, key=lambda x: x.cal_date):
        if s.settlement_date <= reg_date:
            calc_last_buy = s.cal_date
        else:
            calc_ex_cal, calc_ex_tsd = s.cal_date, s.trade_session_date
            break

    if last_buy_hint is not None:
        ex_cal: date | None = None
        ex_tsd: date | None = None
        for s in sorted(sessions_map, key=lambda x: x.cal_date):
            if s.cal_date > last_buy_hint and (s.cal_date - last_buy_hint).days <= 20:
                ex_cal, ex_tsd = s.cal_date, s.trade_session_date
                break
        return DividendDates(
            reg_date=reg_date,
            last_buy_cal=last_buy_hint,
            ex_cal=ex_cal,
            ex_trade_session_date=ex_tsd,
            last_buy_source="TINVEST_BROKER_CALENDAR",
        )
    return DividendDates(
        reg_date=reg_date,
        last_buy_cal=calc_last_buy,
        ex_cal=calc_ex_cal,
        ex_trade_session_date=calc_ex_tsd,
        last_buy_source="NCC_SETTLEMENT_RULE_T_PLUS_1",
    )


def main_sessions_between(
    sessions_map: Sequence[SessionSettlement], start_inclusive: date, end_exclusive: date
) -> int:
    return sum(
        1
        for s in sessions_map
        if s.is_main_session and start_inclusive <= s.cal_date < end_exclusive
    )


def split_price_factor_for_bar(bar_date: date, splits: Sequence[SplitEvent]) -> Decimal:
    factor = ONE
    for sp in splits:
        if sp.resume_date > bar_date:
            factor *= sp.price_factor
    return factor


def official_moex_holiday_overrides_2026_2027() -> tuple[set[date], dict[date, date], set[date]]:
    """Official MOEX New-Year calendar 2026-2027 facts (MOEX press release 25.12.2026, moex.com/n107479).

    Returns (extra_non_settle_weekdays, extra_holiday_ds {session_date: tsd}, no_ds_dates):
    - 2026-12-31 and 2027-01-01: no trading at all and non-settlement weekdays; 2027-01-02/03 no trading.
    - 2027-01-04, 05, 06, 08: regular trading AND settlement days (weekdays, not in non_settle).
    - 2027-01-07: non-settlement holiday with DSV D only (trade_session_date 2027-01-08).
    - 2027-01-09, 10: weekend DSV D (projected on next main-session day by build_session_settlement_map).
    """
    extra_non_settle = {date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 7)}
    extra_holiday_ds = {date(2027, 1, 7): date(2027, 1, 8)}
    no_ds_dates = {date(2027, 1, 2), date(2027, 1, 3)}
    return extra_non_settle, extra_holiday_ds, no_ds_dates


def is_moex_main_trading_day(day: date) -> bool:
    """True for weekdays with MOEX main session (Mon-Fri excluding official no-main-session holiday weekdays).

    Derived directly from official_moex_holiday_overrides_2026_2027() so there is a single source of truth.
    """
    extra_non_settle, _extra_ds, _no_ds = official_moex_holiday_overrides_2026_2027()
    non_main_weekdays = {d for d in extra_non_settle if d.weekday() < 5}
    return day.weekday() < 5 and day not in non_main_weekdays


def compute_dividend_k_factor(
    *,
    c_prev_raw: Decimal,
    c_prev_date: date,
    dividend_current_units: Decimal,
    splits: Sequence[SplitEvent],
) -> Decimal | None:
    """k_div = 1 - D_current_units / C_prev_in_current_units; None when input is implausible."""
    if c_prev_raw <= 0 or dividend_current_units <= 0:
        return None
    c_prev_current = c_prev_raw * split_price_factor_for_bar(c_prev_date, splits)
    if c_prev_current <= 0 or dividend_current_units >= c_prev_current * Decimal("0.5"):
        return None
    k = (c_prev_current - dividend_current_units) / c_prev_current
    if k <= ZERO or k > ONE:
        return None
    return k


def plan_dividend_price_adjustment(
    *,
    main_bars_asc: Sequence[tuple[date, Decimal]],
    last_buy_date: date,
    dividend_current_units: Decimal,
    splits: Sequence[SplitEvent],
    today_msk: date,
) -> tuple[date, Decimal] | None:
    """Return (ex_date_for_price_adjustments, k_factor) only after main-session ex-gap is observed.

    `main_bars_asc` is (main session bar date, raw main-session close) strictly sorted by date.
    ex_date is the first main-session bar date strictly after last_buy_date; bars with date < ex_date
    are multiplied by k_factor (so last_buy_date bar and earlier are adjusted, ex-date bar and later are not).
    """
    before = [(d, c) for d, c in main_bars_asc if d <= last_buy_date]
    after = [(d, c) for d, c in main_bars_asc if d > last_buy_date]
    if not before or not after:
        return None
    ex_main_date, _ = after[0]
    if ex_main_date > today_msk:
        return None
    d_prev_date, c_prev_raw = before[-1]
    if d_prev_date >= ex_main_date:
        return None
    k = compute_dividend_k_factor(
        c_prev_raw=c_prev_raw,
        c_prev_date=d_prev_date,
        dividend_current_units=dividend_current_units,
        splits=splits,
    )
    if k is None:
        return None
    return ex_main_date, k


def split_volume_multiplier_for_bar(bar_date: date, splits: Sequence[SplitEvent]) -> Decimal:
    factor = ONE
    for sp in splits:
        if sp.resume_date > bar_date:
            factor *= sp.volume_factor
    return factor
