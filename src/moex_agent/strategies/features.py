from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from itertools import pairwise
from math import isfinite

from pydantic import BaseModel, ConfigDict, Field

from moex_agent.core.messages import BarEvent
from moex_agent.core.time import MSK, UtcDatetime


class TotalReturnAdjustment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ex_date: date
    factor: Decimal = Field(gt=0)
    available_ts: UtcDatetime


def _positive_window(window: int) -> None:
    if window < 1:
        raise ValueError("window must be >= 1")


def sma_series(values: Sequence[Decimal], window: int) -> list[Decimal | None]:
    _positive_window(window)
    out: list[Decimal | None] = [None] * len(values)
    rolling = Decimal("0")
    for idx, value in enumerate(values):
        rolling += value
        if idx >= window:
            rolling -= values[idx - window]
        if idx >= window - 1:
            out[idx] = rolling / Decimal(window)
    return out


def ema_series(values: Sequence[Decimal], window: int) -> list[Decimal | None]:
    _positive_window(window)
    out: list[Decimal | None] = [None] * len(values)
    if len(values) < window:
        return out
    alpha = Decimal("2") / Decimal(window + 1)
    seed = sum(values[:window], Decimal("0")) / Decimal(window)
    out[window - 1] = seed
    previous = seed
    for idx in range(window, len(values)):
        previous = alpha * values[idx] + (Decimal("1") - alpha) * previous
        out[idx] = previous
    return out


def rma_series(values: Sequence[Decimal], period: int) -> list[Decimal | None]:
    _positive_window(period)
    out: list[Decimal | None] = [None] * len(values)
    if len(values) < period:
        return out
    n = Decimal(period)
    previous = sum(values[:period], Decimal("0")) / n
    out[period - 1] = previous
    for idx in range(period, len(values)):
        previous = (previous * (n - Decimal("1")) + values[idx]) / n
        out[idx] = previous
    return out


def rsi_wilder_series(closes: Sequence[Decimal], period: int = 14) -> list[Decimal | None]:
    _positive_window(period)
    out: list[Decimal | None] = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains: list[Decimal] = []
    losses: list[Decimal] = []
    for idx in range(1, len(closes)):
        change = closes[idx] - closes[idx - 1]
        gains.append(max(change, Decimal("0")))
        losses.append(max(-change, Decimal("0")))
    avg_gains = rma_series(gains, period)
    avg_losses = rma_series(losses, period)
    for idx in range(period, len(avg_gains)):
        gain = avg_gains[idx]
        loss = avg_losses[idx]
        if gain is None or loss is None:
            continue
        if loss == 0:
            value = Decimal("50") if gain == 0 else Decimal("100")
        else:
            rs = gain / loss
            value = Decimal("100") - Decimal("100") / (Decimal("1") + rs)
        out[idx + 1] = value
    return out


def true_range_series(
    highs: Sequence[Decimal], lows: Sequence[Decimal], closes: Sequence[Decimal]
) -> list[Decimal]:
    if not (len(highs) == len(lows) == len(closes)) or not highs:
        raise ValueError("OHLC sequences must be non-empty and have equal length")
    out: list[Decimal] = []
    for idx, (high, low) in enumerate(zip(highs, lows, strict=True)):
        if high < low:
            raise ValueError("high must be >= low")
        if idx == 0:
            out.append(high - low)
        else:
            previous_close = closes[idx - 1]
            out.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
    return out


def atr_wilder_series(
    highs: Sequence[Decimal], lows: Sequence[Decimal], closes: Sequence[Decimal], period: int = 14
) -> list[Decimal | None]:
    return rma_series(true_range_series(highs, lows, closes), period)


def prior_donchian_high(values: Sequence[Decimal], index: int, lookback: int) -> Decimal:
    _positive_window(lookback)
    if index < lookback or index > len(values):
        raise ValueError("Not enough prior observations for Donchian window")
    return max(values[index - lookback : index])


def prior_donchian_low(values: Sequence[Decimal], index: int, lookback: int) -> Decimal:
    _positive_window(lookback)
    if index < lookback or index > len(values):
        raise ValueError("Not enough prior observations for Donchian window")
    return min(values[index - lookback : index])


def rvol(current_volume: Decimal, prior_volumes: Sequence[Decimal]) -> Decimal:
    if current_volume < 0 or not prior_volumes or any(v < 0 for v in prior_volumes):
        raise ValueError("Volumes must be non-negative and prior window non-empty")
    average = sum(prior_volumes, Decimal("0")) / Decimal(len(prior_volumes))
    if average == 0:
        raise ValueError("Average prior volume is zero; RVOL undefined")
    return current_volume / average


def pearson_correlation(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> Decimal:
    if len(xs) != len(ys) or len(xs) < 2:
        raise ValueError("Series must have equal length >= 2")
    n = Decimal(len(xs))
    mean_x = sum(xs, Decimal("0")) / n
    mean_y = sum(ys, Decimal("0")) / n
    cov = sum(((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True)), Decimal("0"))
    var_x = sum(((x - mean_x) ** 2 for x in xs), Decimal("0"))
    var_y = sum(((y - mean_y) ** 2 for y in ys), Decimal("0"))
    denominator = (var_x * var_y).sqrt()
    if denominator == 0:
        raise ValueError("Correlation undefined for zero variance")
    return cov / denominator


def rolling_beta(asset_returns: Sequence[Decimal], index_returns: Sequence[Decimal]) -> Decimal:
    if len(asset_returns) != len(index_returns) or len(asset_returns) < 2:
        raise ValueError("Return series must have equal length >= 2")
    n = Decimal(len(asset_returns))
    mean_a = sum(asset_returns, Decimal("0")) / n
    mean_i = sum(index_returns, Decimal("0")) / n
    cov = sum(
        ((a - mean_a) * (i - mean_i) for a, i in zip(asset_returns, index_returns, strict=True)),
        Decimal("0"),
    )
    var_i = sum(((i - mean_i) ** 2 for i in index_returns), Decimal("0"))
    if var_i == 0:
        raise ValueError("Index variance is zero")
    return cov / var_i


def uniqueness_weights(intervals: Sequence[tuple[datetime, datetime]]) -> list[Decimal]:
    if not intervals:
        return []
    for start, end in intervals:
        if start.tzinfo is None or end.tzinfo is None or start >= end:
            raise ValueError("Intervals must be aware, non-empty and ordered start < end")
    boundaries = sorted({point for interval in intervals for point in interval})
    numerators = [Decimal("0") for _ in intervals]
    durations = [Decimal("0") for _ in intervals]
    for left, right in pairwise(boundaries):
        seconds = Decimal(str((right - left).total_seconds()))
        if seconds == 0:
            continue
        active = [idx for idx, (start, end) in enumerate(intervals) if start < right and end > left]
        if not active:
            continue
        share = seconds / Decimal(len(active))
        for idx in active:
            numerators[idx] += share
            durations[idx] += seconds
    weights = [
        numerator / duration if duration > 0 else Decimal("0")
        for numerator, duration in zip(numerators, durations, strict=True)
    ]
    return weights


def newey_west_variance_factor(returns: Sequence[Decimal], max_lag: int) -> Decimal:
    if max_lag < 0 or max_lag >= len(returns) - 1:
        raise ValueError("max_lag must be >= 0 and smaller than len(returns)-1")
    if len(returns) < 2:
        raise ValueError("At least two returns are required")
    n = Decimal(len(returns))
    mean = sum(returns, Decimal("0")) / n
    demeaned = [value - mean for value in returns]
    variance = sum((value * value for value in demeaned), Decimal("0")) / n
    if variance == 0:
        raise ValueError("Return variance is zero")
    factor = Decimal("1")
    for lag in range(1, max_lag + 1):
        autocov = (
            sum(
                (demeaned[idx] * demeaned[idx - lag] for idx in range(lag, len(returns))),
                Decimal("0"),
            )
            / n
        )
        rho = autocov / variance
        weight = Decimal("1") - Decimal(lag) / Decimal(max_lag + 1)
        factor += Decimal("2") * weight * rho
    if factor <= 0 or not isfinite(float(factor)):
        raise ValueError("Newey-West variance factor is non-positive or non-finite")
    return factor


def total_return_price_factors(
    bars: Sequence[BarEvent],
    adjustments: Sequence[TotalReturnAdjustment],
    asof: datetime,
) -> list[Decimal]:
    if asof.tzinfo is None or asof.utcoffset() is None:
        raise ValueError("asof must be timezone-aware")
    asof_local_date = asof.astimezone(MSK).date()
    known = [a for a in adjustments if a.available_ts <= asof and a.ex_date <= asof_local_date]
    previous_start: datetime | None = None
    out: list[Decimal] = []
    for bar in bars:
        if previous_start is not None and bar.start_ts <= previous_start:
            raise ValueError("bars must be ordered by strictly increasing start_ts")
        previous_start = bar.start_ts
        bar_date = bar.start_ts.astimezone(MSK).date()
        factor = Decimal("1")
        for adjustment in known:
            if adjustment.ex_date > bar_date:
                factor *= adjustment.factor
        out.append(factor)
    return out


def total_return_close_series(
    bars: Sequence[BarEvent],
    adjustments: Sequence[TotalReturnAdjustment],
    asof: datetime,
) -> list[Decimal]:
    factors = total_return_price_factors(bars, adjustments, asof)
    return [bar.close * factor for bar, factor in zip(bars, factors, strict=True)]
