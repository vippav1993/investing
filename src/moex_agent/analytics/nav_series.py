"""Pure daily unitized NAV builder (exact for multiple external flows) and maxDD / Sharpe metrics.

Formula and conventions (mirrors ``backtest.metrics`` formulas without importing ``backtest``,
respecting import-linter isolation of ``analytics``):
- Positions are tracked in **shares**: each TRADE position_ledger delta ``qty_lots_delta`` converts to
  shares via PIT ``lot_size`` at its ``trade_ts`` (never default 1). Non-TRADE position postings raise
  fail-closed ``NavSeriesError('NON_TRADE_POSITION_POSTINGS_UNSUPPORTED')``.
- Market marks at timestamp ``t`` use last bar with ``end_ts <= t`` and ``available_ts <= t`` per
  instrument (strict PIT). If any held instrument lacks a mark at ``t`` or net shares < 0, that point
  has ``complete=False`` and ``unit_nav=None`` (never interpolated).
- External flows (``CASH_DEPOSIT`` / ``CASH_WITHDRAWAL``) are unitized at their ``effective_ts``:
  ``nav_pre`` is NAV just before the flow; ``unit_nav_before = nav_pre / units``;
  ``delta_units = flow / unit_nav_before``; new units change so ``unit_nav`` does not jump on flows.
  First positive external flow initializes units at ``initial_unit_price``.
- ``maxdd_unit_nav`` (non-negative magnitude ``max((peak - v)/peak)``) requires a complete daily series
  spanning >= ``min_span_days_for_maxdd`` calendar days and all unit_nav > 0.
- ``sharpe_unit_nav`` (annualized by sqrt(252)) requires complete series with >= ``min_returns_for_sharpe``
  daily simple returns and non-zero sample variance; rf per period = ``(1 + rf_annual)**(1/252) - 1``.
  Otherwise both return ``None`` with explicit reason codes.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

ZERO = Decimal("0")
ONE = Decimal("1")
CENT = Decimal("0.01")
MSK = ZoneInfo("Europe/Moscow")


class NavSeriesError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class CashLedgerFlowItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    entry_type: str
    amount_rub: Decimal
    effective_ts: datetime
    ingest_seq: int

    def model_post_init(self, __context: object) -> None:
        if self.effective_ts.tzinfo is None or self.effective_ts.utcoffset() is None:
            raise ValueError("effective_ts must be timezone-aware")


class PositionDeltaItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_uid: str
    qty_lots_delta: int
    lot_size_at_trade: int | None = Field(default=None, gt=0)
    trade_ts: datetime
    entry_type: str = "TRADE"

    def model_post_init(self, __context: object) -> None:
        if self.trade_ts.tzinfo is None or self.trade_ts.utcoffset() is None:
            raise ValueError("trade_ts must be timezone-aware")


class PriceBarMarkItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_uid: str
    end_ts: datetime
    available_ts: datetime
    close: Decimal = Field(gt=0)

    def model_post_init(self, __context: object) -> None:
        if self.end_ts.tzinfo is None or self.available_ts.tzinfo is None:
            raise ValueError("bar timestamps must be timezone-aware")


class UnitNavPoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    date: date
    valuation_ts: datetime
    nav_rub: Decimal | None
    units: Decimal
    unit_nav: Decimal | None
    complete: bool
    missing_marks_instruments: list[str]


class UnitNavSeriesResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    basis: str
    valuation_dates_count: int = Field(ge=0)
    complete_points_count: int = Field(ge=0)
    series_complete: bool
    span_days: int = Field(ge=0)
    final_units: Decimal
    final_unit_nav: Decimal | None
    maxdd_unit_nav: Decimal | None
    maxdd_reason: str | None
    sharpe_unit_nav: Decimal | None
    sharpe_unit_nav_periodic: Decimal | None
    sharpe_reason: str | None
    sharpe_risk_free_rate_annual: Decimal
    sharpe_risk_free_per_period: Decimal | None
    sharpe_observations: int = Field(ge=0)
    multi_flow_exact: bool = True
    points: list[UnitNavPoint]


def max_drawdown_magnitude(unit_navs: Sequence[Decimal]) -> Decimal:
    if not unit_navs or any(v <= 0 for v in unit_navs):
        raise NavSeriesError("NAV_SERIES_INVALID", "unit_nav series must be non-empty and > 0")
    peak = unit_navs[0]
    max_dd = ZERO
    for v in unit_navs:
        peak = max(peak, v)
        max_dd = max(max_dd, (peak - v) / peak)
    return max_dd


def sharpe_from_returns(
    returns: Sequence[Decimal],
    *,
    risk_free_per_period: Decimal = ZERO,
) -> tuple[Decimal, Decimal] | None:
    """Return (periodic_sharpe, sample_std) or None on invalid sample / zero variance."""
    n_raw = len(returns)
    if n_raw < 2 or any(not r.is_finite() for r in returns):
        return None
    values = [r - risk_free_per_period for r in returns]
    n = Decimal(n_raw)
    mean = sum(values, ZERO) / n
    variance = sum(((v - mean) ** 2 for v in values), ZERO) / Decimal(n_raw - 1)
    if variance <= 0:
        return None
    std = variance.sqrt()
    return mean / std, std


def _day_eod_ts_utc(d: date) -> datetime:
    local_eod = datetime.combine(d, time(23, 59, 59, 999999), tzinfo=MSK)
    return local_eod.astimezone(UTC)


class _InstrumentTimeline:
    """Pre-sorted PIT bars and position deltas for fast 'state at t' queries."""

    def __init__(
        self,
        deltas: Sequence[PositionDeltaItem],
        bars: Sequence[PriceBarMarkItem],
    ) -> None:
        # Cumulative shares in lots-of-trade*lot_size units, ordered by trade_ts.
        deltas_sorted = sorted(deltas, key=lambda d: d.trade_ts)
        self.delta_ts: list[datetime] = []
        self.cum_shares: list[Decimal] = []
        running = ZERO
        for d in deltas_sorted:
            if d.lot_size_at_trade is None:
                raise NavSeriesError("LOT_SIZE_HISTORY_MISSING", d.instrument_uid)
            running += Decimal(d.qty_lots_delta * d.lot_size_at_trade)
            self.delta_ts.append(d.trade_ts)
            self.cum_shares.append(running)

        bars_sorted = sorted(bars, key=lambda b: (b.end_ts, b.available_ts))
        # For PIT lookup 'end_ts <= t and available_ts <= t', use EOD-safe per-instrument bars sorted by
        # end_ts and binary search; then among matching bar candidates verify available_ts <= t by taking
        # only bars with end_ts <= t and available_ts <= t via sorted available_ts index fallback.
        self.bars_by_end = bars_sorted
        self.end_ts_list = [b.end_ts for b in bars_sorted]

    def shares_at(self, t: datetime) -> Decimal:
        idx = bisect_right(self.delta_ts, t) - 1
        return self.cum_shares[idx] if idx >= 0 else ZERO

    def mark_at(self, t: datetime) -> Decimal | None:
        # Strict PIT: end_ts <= t AND available_ts <= t; first from right with available_ts <= t
        # has max end_ts (and max available_ts on end_ts ties, since sorted ascending).
        idx = bisect_right(self.end_ts_list, t) - 1
        while idx >= 0:
            b = self.bars_by_end[idx]
            if b.available_ts <= t:
                return b.close
            idx -= 1
        return None


def build_unitized_nav_series(
    *,
    valuation_dates: Sequence[date],
    cash_items: Sequence[CashLedgerFlowItem],
    position_items: Sequence[PositionDeltaItem],
    bars: Sequence[PriceBarMarkItem],
    as_of: datetime,
    initial_unit_price: Decimal = Decimal("1"),
    risk_free_rate_annual: Decimal = ZERO,
    min_span_days_for_maxdd: int = 7,
    min_returns_for_sharpe: int = 20,
    max_points_returned: int = 120,
) -> UnitNavSeriesResult:
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise NavSeriesError("AS_OF_NOT_AWARE")
    if initial_unit_price <= 0:
        raise NavSeriesError("INITIAL_UNIT_PRICE_INVALID")
    if risk_free_rate_annual < 0:
        raise NavSeriesError("RISK_FREE_RATE_INVALID")

    ordered_dates = sorted(set(valuation_dates))
    non_trade_rows = [
        p for p in position_items if p.entry_type not in ("TRADE", "INCIDENT_RESOLUTION")
    ]
    if non_trade_rows:
        raise NavSeriesError(
            "NON_TRADE_POSITION_POSTINGS_UNSUPPORTED", non_trade_rows[0].instrument_uid
        )

    external_flow_types = ("CASH_DEPOSIT", "CASH_WITHDRAWAL")
    cash_sorted = sorted(cash_items, key=lambda c: (c.effective_ts, c.ingest_seq))
    cash_ts = [c.effective_ts for c in cash_sorted]
    cum_cash: list[Decimal] = []
    running_cash = ZERO
    for c in cash_sorted:
        running_cash += c.amount_rub
        cum_cash.append(running_cash)

    flows_sorted = [c for c in cash_sorted if c.entry_type in external_flow_types]

    instrument_ids = sorted(
        {p.instrument_uid for p in position_items} | {b.instrument_uid for b in bars}
    )
    timelines = {
        uid: _InstrumentTimeline(
            [p for p in position_items if p.instrument_uid == uid],
            [b for b in bars if b.instrument_uid == uid],
        )
        for uid in instrument_ids
    }

    def cash_at(t: datetime) -> Decimal:
        idx = bisect_right(cash_ts, t) - 1
        return cum_cash[idx] if idx >= 0 else ZERO

    def positions_value_at(
        t: datetime, *, ignore_uids: set[str] | None = None
    ) -> tuple[Decimal, list[str]]:
        total = ZERO
        missing: list[str] = []
        ignore = ignore_uids or set()
        for uid in instrument_ids:
            if uid in ignore:
                continue
            sh = timelines[uid].shares_at(t)
            if sh == 0:
                continue
            if sh < 0:
                missing.append(uid)
                continue
            mark = timelines[uid].mark_at(t)
            if mark is None:
                missing.append(uid)
            else:
                total += sh * mark
        return total, missing

    units = ZERO
    points: list[UnitNavPoint] = []

    flow_pos_by_ingest: dict[int, tuple[Decimal, list[str], Decimal]] = {}
    for fl in flows_sorted:
        pre_cash = ZERO
        for c in cash_sorted:
            if (c.effective_ts, c.ingest_seq) < (fl.effective_ts, fl.ingest_seq):
                pre_cash += c.amount_rub
            else:
                break
        pv, m_pre = positions_value_at(fl.effective_ts)
        flow_pos_by_ingest[fl.ingest_seq] = (pre_cash, m_pre, pv)

    for d in ordered_dates:
        raw_eod = _day_eod_ts_utc(d)
        t_eod = min(raw_eod, as_of)
        prev_eod = t_eod - timedelta(days=1)
        if prev_eod >= t_eod:
            continue

        flows_today = [f for f in flows_sorted if prev_eod < f.effective_ts <= t_eod]
        day_missing: list[str] = []

        for fl in flows_today:
            pre_cash, miss_pre, pv_pre = flow_pos_by_ingest[fl.ingest_seq]
            for m in miss_pre:
                if m not in day_missing:
                    day_missing.append(m)
            nav_pre = pre_cash + pv_pre
            f_amount = fl.amount_rub
            if units == 0:
                if f_amount > 0 and nav_pre + f_amount > 0:
                    units = (nav_pre + f_amount) / initial_unit_price
                else:
                    units = ZERO
            else:
                if nav_pre <= 0 or units <= 0:
                    units = ZERO if nav_pre + f_amount <= 0 else units
                else:
                    unit_nav_before = nav_pre / units
                    units = units + f_amount / unit_nav_before

        nav_eod_cash = cash_at(t_eod)
        pos_val_eod, miss_eod = positions_value_at(t_eod)
        for m in miss_eod:
            if m not in day_missing:
                day_missing.append(m)
        nav_eod = nav_eod_cash + pos_val_eod
        complete = units > 0 and not day_missing and nav_eod >= 0
        unit_nav_eod = (nav_eod / units) if complete else None
        points.append(
            UnitNavPoint(
                date=d,
                valuation_ts=t_eod,
                nav_rub=nav_eod if not day_missing else None,
                units=units,
                unit_nav=unit_nav_eod,
                complete=complete,
                missing_marks_instruments=day_missing,
            )
        )

    with localcontext() as ctx:
        ctx.prec = 40
        complete_points = [p for p in points if p.complete and p.unit_nav is not None]
        series_complete = len(points) >= 2 and len(complete_points) == len(points)
        span_days = (points[-1].date - points[0].date).days if points else 0

        maxdd: Decimal | None = None
        maxdd_reason: str | None = None
        if not series_complete:
            maxdd_reason = "NAV_SERIES_HAS_INCOMPLETE_MARK_DAYS"
        elif span_days < min_span_days_for_maxdd:
            maxdd_reason = "NAV_SERIES_SPAN_BELOW_MIN_DAYS"
        else:
            uvals = [p.unit_nav for p in points if p.unit_nav is not None]
            if any(u <= 0 for u in uvals):
                maxdd_reason = "UNIT_NAV_NON_POSITIVE"
            else:
                maxdd = max_drawdown_magnitude(uvals)

        sharpe: Decimal | None = None
        sharpe_periodic: Decimal | None = None
        sharpe_reason: str | None = None
        rf_period: Decimal | None = None
        returns: list[Decimal] = []
        obs_count = 0
        if series_complete:
            uvals = [p.unit_nav for p in points if p.unit_nav is not None]
            returns = [
                (uvals[i] / uvals[i - 1]) - ONE for i in range(1, len(uvals)) if uvals[i - 1] > 0
            ]
            obs_count = len(returns)
        if not series_complete:
            sharpe_reason = "NAV_SERIES_HAS_INCOMPLETE_MARK_DAYS"
        elif obs_count < min_returns_for_sharpe:
            sharpe_reason = "SHARPE_RETURNS_COUNT_BELOW_MIN"
        else:
            rf_period = (ONE + risk_free_rate_annual) ** (ONE / Decimal("252")) - ONE
            sr_res = sharpe_from_returns(returns, risk_free_per_period=rf_period)
            if sr_res is None:
                sharpe_reason = "ZERO_VARIANCE_OR_INVALID_RETURNS"
            else:
                sharpe_periodic = sr_res[0]
                sharpe = sharpe_periodic * Decimal("252").sqrt()

        final_unit = points[-1].unit_nav if points else None
        final_units = points[-1].units if points else ZERO
        trimmed_points = points[-max_points_returned:] if max_points_returned > 0 else []

    return UnitNavSeriesResult(
        basis="DAILY_PIT_EOD_MARKS_UNITIZED_EXTERNAL_FLOWS",
        valuation_dates_count=len(points),
        complete_points_count=len(complete_points),
        series_complete=series_complete,
        span_days=span_days,
        final_units=final_units,
        final_unit_nav=final_unit,
        maxdd_unit_nav=maxdd,
        maxdd_reason=maxdd_reason,
        sharpe_unit_nav=sharpe,
        sharpe_unit_nav_periodic=sharpe_periodic,
        sharpe_reason=sharpe_reason,
        sharpe_risk_free_rate_annual=risk_free_rate_annual,
        sharpe_risk_free_per_period=rf_period,
        sharpe_observations=obs_count,
        points=trimmed_points,
    )
