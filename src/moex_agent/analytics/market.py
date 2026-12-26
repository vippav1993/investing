from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from moex_agent.analytics.serialization import to_utc
from moex_agent.analytics.trades import RegistryDataError
from moex_agent.core.messages import BarEvent
from moex_agent.strategies.features import (
    TotalReturnAdjustment,
    atr_wilder_series,
    sma_series,
    total_return_price_factors,
)

TREND_SMA_WINDOW = 50
EXIT_SMA_WINDOW = 20
ATR_PERIOD = 14
INDICATOR_WARMUP_BARS = 60


class MarketBarInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_uid: str = Field(min_length=1)
    timeframe: str = Field(pattern=r"^\d+[smhd]$")
    ticker: str = Field(min_length=1)
    class_code: str = Field(min_length=1)
    start_ts: datetime
    end_ts: datetime
    available_ts: datetime
    open: Decimal = Field(gt=0)
    high: Decimal = Field(gt=0)
    low: Decimal = Field(gt=0)
    close: Decimal = Field(gt=0)
    volume_lots: int = Field(ge=0)
    is_stale: bool = False
    source: str = Field(min_length=1)

    @field_validator("start_ts", "end_ts", "available_ts")
    @classmethod
    def _normalize_ts(cls, value: datetime) -> datetime:
        return to_utc(value)


def _to_bar_event(bar: MarketBarInput) -> BarEvent:
    try:
        return BarEvent(
            trace_id="analytics-bars-read",
            event_ts=bar.start_ts,
            recv_ts=bar.available_ts,
            mono_ns=0,
            stream_id="postgres-bars",
            instrument_uid=bar.instrument_uid,
            ticker=bar.ticker,
            class_code=bar.class_code,
            timeframe=bar.timeframe,
            start_ts=bar.start_ts,
            end_ts=bar.end_ts,
            available_ts=bar.available_ts,
            open=bar.open,
            high=bar.high,
            low=bar.low,
            close=bar.close,
            volume_lots=bar.volume_lots,
            is_stale=bar.is_stale,
        )
    except ValidationError as exc:
        raise RegistryDataError("BAR_ROW_INVALID", "OHLC/PIT bounds check failed") from exc


def build_market_series(
    bars: Sequence[MarketBarInput],
    adjustments: Sequence[TotalReturnAdjustment],
    *,
    as_of: datetime,
    series_limit: int,
) -> dict[str, Any]:
    """Build aligned RAW and TOTAL_RETURN points plus baseline indicators on TOTAL_RETURN.

    Indicators (SMA 50 trend, SMA 20 exit, ATR 14) match BaselineParams defaults and are
    computed strictly on TOTAL_RETURN prices. Extra leading bars up to series_limit are
    used only as past warmup; output items are the last series_limit points in PIT window.
    """
    if series_limit < 1:
        raise ValueError("series_limit must be >= 1")
    as_of_utc = to_utc(as_of)
    visible = [b for b in bars if b.available_ts <= as_of_utc and b.end_ts <= as_of_utc]
    visible.sort(key=lambda b: b.start_ts)
    start_ts_seen = [b.start_ts for b in visible]
    if len(set(start_ts_seen)) != len(start_ts_seen):
        raise RegistryDataError("DUPLICATE_BAR_START_TS", "duplicate start_ts in series")

    events = [_to_bar_event(b) for b in visible]
    if events:
        try:
            factors = total_return_price_factors(events, adjustments, as_of_utc)
            tr_closes = [b.close * f for b, f in zip(visible, factors, strict=True)]
            tr_highs = [b.high * f for b, f in zip(visible, factors, strict=True)]
            tr_lows = [b.low * f for b, f in zip(visible, factors, strict=True)]
            sma_trend = sma_series(tr_closes, TREND_SMA_WINDOW)
            sma_exit = sma_series(tr_closes, EXIT_SMA_WINDOW)
            atr = atr_wilder_series(tr_highs, tr_lows, tr_closes, ATR_PERIOD)
        except ValueError as exc:
            raise RegistryDataError(
                "BAR_SERIES_INVALID", "indicator/TR computation failed"
            ) from exc
    else:
        factors = []
        tr_closes = []
        tr_highs = []
        tr_lows = []
        sma_trend = []
        sma_exit = []
        atr = []

    all_points: list[dict[str, Any]] = []
    for idx, bar in enumerate(visible):
        factor = factors[idx]
        all_points.append(
            {
                "start_ts": bar.start_ts,
                "end_ts": bar.end_ts,
                "available_ts": bar.available_ts,
                "source": bar.source,
                "is_stale": bar.is_stale,
                "volume_lots": bar.volume_lots,
                "tr_factor": factor,
                "raw_open": bar.open,
                "raw_high": bar.high,
                "raw_low": bar.low,
                "raw_close": bar.close,
                "tr_open": bar.open * factor,
                "tr_high": bar.high * factor,
                "tr_low": bar.low * factor,
                "tr_close": tr_closes[idx],
                "sma_trend_50": sma_trend[idx],
                "sma_exit_20": sma_exit[idx],
                "atr_14": atr[idx],
            }
        )

    limit = min(series_limit, len(all_points))
    items = all_points[len(all_points) - limit :] if limit else []
    warmup_used = len(all_points) - len(items)
    has_factor_adjustments = any(p["tr_factor"] != Decimal("1") for p in items)

    return {
        "items": items,
        "count": len(items),
        "requested_limit": series_limit,
        "warmup_bars_used": warmup_used,
        "indicator_series_kind": "TOTAL_RETURN",
        "indicator_source": "strategies.features (SMA/ATR Wilder) on total_return_price_factors",
        "indicator_params": {
            "trend_sma_window": TREND_SMA_WINDOW,
            "exit_sma_window": EXIT_SMA_WINDOW,
            "atr_period": ATR_PERIOD,
        },
        "has_price_adjustments_in_window": has_factor_adjustments,
        "stale_bars_count": sum(1 for p in items if p["is_stale"]),
    }
