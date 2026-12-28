"""Three complementary LONG/SHORT 5-minute strategies for the MOEX top-100 sandbox trio (ADR-0023).

Pure Decimal, closed non-stale bars only, no lookahead, deterministic signal_id per bar end_ts
(no ingest_seq inside trigger_key so process restarts never duplicate signals on the same bar).
Only QUANT_RULE source; stops sit strictly on the invalidation side of ref_price.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Self, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.messages import BarEvent
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.strategies.baseline import PositionContext
from moex_agent.strategies.features import (
    TotalReturnAdjustment,
    atr_wilder_series,
    prior_donchian_high,
    prior_donchian_low,
    rsi_wilder_series,
    rvol,
    sma_series,
    total_return_price_factors,
)
from moex_agent.strategies.registry import StrategyRecord, register_hypothesis

TRIO_STRATEGY_IDS: tuple[str, str, str] = (
    "trio_trend_pullback_5m_v1",
    "trio_donchian_rvol_5m_v1",
    "trio_bb_rsi_reversion_5m_v1",
)

TRIO_STRATEGY_LABELS_RU: dict[str, str] = {
    "trio_trend_pullback_5m_v1": "1. Отскок в тренде (SMA50/RSI, 5m)",
    "trio_donchian_rvol_5m_v1": "2. Пробой Дончиана с объёмом (5m)",
    "trio_bb_rsi_reversion_5m_v1": "3. Возврат к среднему (Боллинджер+RSI, 5m)",
}

_COMMON_CODE_VERSION_LEN = 7
_ZERO = Decimal("0")
_BP_DIV = Decimal("10000")


def _validate_common(
    bars: Sequence[BarEvent],
    instrument_uid: str,
    now: datetime,
    risk_budget_rub: Decimal,
    code_version: str,
    min_bars: int,
) -> list[BarEvent]:
    if now.tzinfo is None or now.utcoffset() is None or now.utcoffset() != timedelta(0):
        raise ValueError("now must be timezone-aware UTC")
    if risk_budget_rub <= 0:
        raise ValueError("risk_budget_rub must be positive")
    if len(code_version.strip()) < _COMMON_CODE_VERSION_LEN:
        raise ValueError("code_version must contain at least 7 characters")
    merged: dict[datetime, BarEvent] = {}
    for b in bars:
        if b.instrument_uid == instrument_uid and not b.is_stale and b.available_ts <= now:
            merged[b.start_ts] = b
    available = [merged[k] for k in sorted(merged)]
    return available if len(available) >= min_bars else []


def _make_signal(
    *,
    strategy_id: str,
    code_version: str,
    instrument_uid: str,
    ticker: str,
    class_code: str,
    direction: Direction,
    now: datetime,
    data_asof: datetime,
    last_end_ts: datetime,
    tag: str,
    raw_close: Decimal,
    stop_price: Decimal | None,
    risk_budget_rub: Decimal,
    entry_cap_bps: Decimal,
    signal_ttl_seconds: int,
    horizon_seconds: int,
    note: str,
    evidence_refs: Sequence[str],
    trigger_seq: int | None,
) -> Signal:
    if "FLAT" in note:
        raise ValueError("card rationale must not contain raw FLAT token")
    if direction == Direction.LONG:
        stop_price_val = stop_price
        if stop_price_val is None or stop_price_val <= 0 or stop_price_val >= raw_close:
            raise ValueError("LONG stop must be strictly between 0 and raw_close")
        max_entry: Decimal | None = raw_close * (Decimal("1") + entry_cap_bps / _BP_DIV)
        min_entry: Decimal | None = None
    elif direction == Direction.SHORT:
        stop_price_val = stop_price
        if stop_price_val is None or stop_price_val <= raw_close:
            raise ValueError("SHORT stop must be strictly above raw_close")
        max_entry = None
        min_entry = raw_close * (Decimal("1") - entry_cap_bps / _BP_DIV)
    else:
        stop_price_val = stop_price if stop_price is not None and stop_price > 0 else None
        max_entry = None
        min_entry = None

    signal_id = deterministic_uuid(
        "strategy", f"{code_version}:{strategy_id}:{instrument_uid}:{last_end_ts.isoformat()}:{tag}"
    )
    return Signal(
        signal_id=signal_id,
        strategy_id=strategy_id,
        code_version=code_version,
        source=SignalSource.QUANT_RULE,
        instrument_uid=instrument_uid,
        ticker=ticker,
        class_code=class_code,
        direction=direction,
        horizon_seconds=horizon_seconds,
        generated_at=now,
        data_asof=data_asof,
        valid_until=now + timedelta(seconds=signal_ttl_seconds),
        ref_price=raw_close,
        max_entry_price=max_entry,
        min_entry_price=min_entry,
        risk_budget_rub=risk_budget_rub,
        invalidation_price=stop_price_val,
        invalidation_note=note,
        evidence_refs=list(evidence_refs) or [f"bar-end:{last_end_ts.isoformat()}"],
    )


def _data_asof(available: Sequence[BarEvent], now: datetime) -> datetime:
    return min(now, max(b.recv_ts for b in available))


def _pct(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.01")), "f")


class _TrioParamsBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy_id: str = Field(min_length=1, max_length=64)
    atr_period: int = Field(default=14, ge=2, le=100)
    entry_cap_bps: Decimal = Field(default=Decimal("60"), gt=0, le=500)
    signal_ttl_seconds: int = Field(default=300, ge=30, le=3600)
    horizon_seconds: int = Field(default=14400, ge=300, le=86400)


# ---------------------------------------------------------------------------
# 1. Trend pullback on SMA50 with RSI pullback and rejection bar
# ---------------------------------------------------------------------------


class TrendPullbackParams(_TrioParamsBase):
    strategy_id: str = Field(default=TRIO_STRATEGY_IDS[0], min_length=1, max_length=64)
    trend_sma_window: int = Field(default=50, ge=20, le=200)
    exit_sma_window: int = Field(default=20, ge=3, le=100)
    slope_lookback: int = Field(default=5, ge=1, le=20)
    rsi_period: int = Field(default=14, ge=2, le=50)
    rsi_long_min: Decimal = Field(default=Decimal("22"), gt=0, lt=100)
    rsi_long_max: Decimal = Field(default=Decimal("45"), gt=0, lt=100)
    rsi_short_min: Decimal = Field(default=Decimal("55"), gt=0, lt=100)
    rsi_short_max: Decimal = Field(default=Decimal("78"), gt=0, lt=100)
    pullback_lookback: int = Field(default=3, ge=1, le=10)
    atr_stop_mult: Decimal = Field(default=Decimal("2.0"), gt=0)
    max_hold_bars: int = Field(default=24, ge=1, le=200)
    min_bars: int = Field(default=60, ge=30, le=300)

    @model_validator(mode="after")
    def check_consistency(self) -> Self:
        if self.exit_sma_window >= self.trend_sma_window:
            raise ValueError("exit_sma_window must be smaller than trend_sma_window")
        if self.rsi_long_min >= self.rsi_long_max or self.rsi_short_min >= self.rsi_short_max:
            raise ValueError("RSI bands must have min < max")
        if self.min_bars <= self.trend_sma_window + self.slope_lookback:
            raise ValueError("min_bars must exceed trend_sma_window + slope_lookback")
        return self


class TrendPullbackStrategy:
    def __init__(self, params: TrendPullbackParams | None = None) -> None:
        self.params = params if params is not None else TrendPullbackParams()

    def hypothesis_record(self, *, code_version: str, fixed_at: datetime) -> StrategyRecord:
        return register_hypothesis(
            strategy_id=self.params.strategy_id,
            code_version=code_version,
            hypothesis_statement=(
                "5m: LONG на откате (RSI 22-45, ниже закрытия 3 баров назад, бычий бар) выше растущей SMA50, "
                "SHORT на отскоке (RSI 55-78, выше закрытия 3 баров назад, медвежий бар) ниже падающей SMA50; "
                "выход по возврату за SMA20 или 24 бара; стоп 2xATR(14)."
            ),
            fixed_at_utc=fixed_at,
        )

    def evaluate(
        self,
        *,
        instrument_uid: str,
        ticker: str,
        class_code: str,
        bars: Sequence[BarEvent],
        adjustments: Sequence[TotalReturnAdjustment],
        position: PositionContext,
        now: datetime,
        risk_budget_rub: Decimal,
        code_version: str,
        evidence_refs: Sequence[str] = (),
    ) -> Signal | None:
        p = self.params
        available = _validate_common(
            bars, instrument_uid, now, risk_budget_rub, code_version, p.min_bars
        )
        if not available:
            return None
        factors = total_return_price_factors(available, adjustments, now)
        closes = [b.close * f for b, f in zip(available, factors, strict=True)]
        highs = [b.high * f for b, f in zip(available, factors, strict=True)]
        lows = [b.low * f for b, f in zip(available, factors, strict=True)]
        atr_s = atr_wilder_series(highs, lows, closes, p.atr_period)
        sma50_s = sma_series(closes, p.trend_sma_window)
        sma20_s = sma_series(closes, p.exit_sma_window)
        rsi_s = rsi_wilder_series(closes, p.rsi_period)
        idx = len(closes) - 1
        atr, sma50, sma50_prev, sma20, rsi = (
            atr_s[idx],
            sma50_s[idx],
            sma50_s[idx - p.slope_lookback],
            sma20_s[idx],
            rsi_s[idx],
        )
        if None in (atr, sma50, sma50_prev, sma20, rsi):
            return None
        atr_d = cast(Decimal, atr)
        sma50_d = cast(Decimal, sma50)
        sma50_prev_d = cast(Decimal, sma50_prev)
        sma20_d = cast(Decimal, sma20)
        rsi_d = cast(Decimal, rsi)
        last = available[-1]
        raw_close = last.close
        tr_close = closes[idx]
        if atr_d <= 0 or raw_close <= 0 or tr_close <= 0:
            return None

        stop_dist = atr_d * p.atr_stop_mult
        data_asof = _data_asof(available, now)

        if position.qty_lots > 0:
            reasons: list[str] = []
            if position.bars_held >= p.max_hold_bars:
                reasons.append(
                    f"удержано {position.bars_held} баров (лимит {p.max_hold_bars} баров по 5 мин)"
                )
            if tr_close < sma20_d:
                reasons.append(
                    f"закрытие {tr_close:.4f} ушло ниже SMA({p.exit_sma_window}) {sma20_d:.4f}"
                )
            if not reasons:
                return None
            stop_ref = raw_close - stop_dist
            return _make_signal(
                strategy_id=p.strategy_id,
                code_version=code_version,
                instrument_uid=instrument_uid,
                ticker=ticker,
                class_code=class_code,
                direction=Direction.FLAT,
                now=now,
                data_asof=data_asof,
                last_end_ts=last.end_ts,
                tag="exit-long",
                raw_close=raw_close,
                stop_price=stop_ref if stop_ref > 0 else None,
                risk_budget_rub=risk_budget_rub,
                entry_cap_bps=p.entry_cap_bps,
                signal_ttl_seconds=p.signal_ttl_seconds,
                horizon_seconds=p.horizon_seconds,
                note=("Закрытие длинной позиции (продажа лотов): " + "; ".join(reasons) + "."),
                evidence_refs=evidence_refs,
                trigger_seq=last.ingest_seq,
            )

        if position.qty_lots < 0:
            reasons_s: list[str] = []
            if position.bars_held >= p.max_hold_bars:
                reasons_s.append(
                    f"удержано {position.bars_held} баров (лимит {p.max_hold_bars} баров по 5 мин)"
                )
            if tr_close > sma20_d:
                reasons_s.append(
                    f"закрытие {tr_close:.4f} поднялось выше SMA({p.exit_sma_window}) {sma20_d:.4f}"
                )
            if not reasons_s:
                return None
            return _make_signal(
                strategy_id=p.strategy_id,
                code_version=code_version,
                instrument_uid=instrument_uid,
                ticker=ticker,
                class_code=class_code,
                direction=Direction.FLAT,
                now=now,
                data_asof=data_asof,
                last_end_ts=last.end_ts,
                tag="exit-short",
                raw_close=raw_close,
                stop_price=raw_close + stop_dist,
                risk_budget_rub=risk_budget_rub,
                entry_cap_bps=p.entry_cap_bps,
                signal_ttl_seconds=p.signal_ttl_seconds,
                horizon_seconds=p.horizon_seconds,
                note=(
                    "Закрытие короткой позиции (покупка лотов в покрытие шорта): "
                    + "; ".join(reasons_s)
                    + "."
                ),
                evidence_refs=evidence_refs,
                trigger_seq=last.ingest_seq,
            )

        prior_close = closes[idx - p.pullback_lookback]
        rising = sma50_d > sma50_prev_d
        falling = sma50_d < sma50_prev_d
        bull_bar = last.close >= last.open
        bear_bar = last.close <= last.open

        if (
            tr_close > sma50_d
            and rising
            and tr_close < prior_close
            and p.rsi_long_min <= rsi_d <= p.rsi_long_max
            and bull_bar
        ):
            stop_l = raw_close - stop_dist
            if stop_l <= 0:
                return None
            note = (
                f"Стратегия 1 (отскок в тренде): цена {tr_close:.4f} выше растущей "
                f"SMA({p.trend_sma_window}) {sma50_d:.4f} (5 баров назад {sma50_prev_d:.4f}), откат ниже "
                f"закрытия {p.pullback_lookback} баров назад ({prior_close:.4f}), RSI({p.rsi_period})="
                f"{rsi_d:.2f} в зоне {p.rsi_long_min}–{p.rsi_long_max}, бычье закрытие бара "
                f"{raw_close:.2f} ₽. Стоп {stop_l:.2f} ₽ (2×ATR={atr_d:.3f})."
            )
            return _make_signal(
                strategy_id=p.strategy_id,
                code_version=code_version,
                instrument_uid=instrument_uid,
                ticker=ticker,
                class_code=class_code,
                direction=Direction.LONG,
                now=now,
                data_asof=data_asof,
                last_end_ts=last.end_ts,
                tag="entry-long",
                raw_close=raw_close,
                stop_price=stop_l,
                risk_budget_rub=risk_budget_rub,
                entry_cap_bps=p.entry_cap_bps,
                signal_ttl_seconds=p.signal_ttl_seconds,
                horizon_seconds=p.horizon_seconds,
                note=note,
                evidence_refs=evidence_refs,
                trigger_seq=last.ingest_seq,
            )

        if (
            tr_close < sma50_d
            and falling
            and tr_close > prior_close
            and p.rsi_short_min <= rsi_d <= p.rsi_short_max
            and bear_bar
        ):
            stop_s = raw_close + stop_dist
            note_s = (
                f"Стратегия 1 (шорт отскока в нисходящем тренде): цена {tr_close:.4f} ниже падающей "
                f"SMA({p.trend_sma_window}) {sma50_d:.4f} (5 баров назад {sma50_prev_d:.4f}), отскок выше "
                f"закрытия {p.pullback_lookback} баров назад ({prior_close:.4f}), RSI({p.rsi_period})="
                f"{rsi_d:.2f} в зоне {p.rsi_short_min}–{p.rsi_short_max}, медвежье закрытие бара "
                f"{raw_close:.2f} ₽. Стоп шорта {stop_s:.2f} ₽ (2×ATR={atr_d:.3f})."
            )
            return _make_signal(
                strategy_id=p.strategy_id,
                code_version=code_version,
                instrument_uid=instrument_uid,
                ticker=ticker,
                class_code=class_code,
                direction=Direction.SHORT,
                now=now,
                data_asof=data_asof,
                last_end_ts=last.end_ts,
                tag="entry-short",
                raw_close=raw_close,
                stop_price=stop_s,
                risk_budget_rub=risk_budget_rub,
                entry_cap_bps=p.entry_cap_bps,
                signal_ttl_seconds=p.signal_ttl_seconds,
                horizon_seconds=p.horizon_seconds,
                note=note_s,
                evidence_refs=evidence_refs,
                trigger_seq=last.ingest_seq,
            )
        return None


# ---------------------------------------------------------------------------
# 2. Donchian breakout confirmed by relative volume (RVOL)
# ---------------------------------------------------------------------------


class DonchianRvolParams(_TrioParamsBase):
    strategy_id: str = Field(default=TRIO_STRATEGY_IDS[1], min_length=1, max_length=64)
    entry_lookback: int = Field(default=20, ge=5, le=100)
    exit_lookback: int = Field(default=10, ge=2, le=50)
    volume_window: int = Field(default=20, ge=5, le=100)
    rvol_min: Decimal = Field(default=Decimal("1.3"), gt=1)
    atr_stop_mult: Decimal = Field(default=Decimal("2.2"), gt=0)
    max_hold_bars: int = Field(default=36, ge=2, le=200)
    min_bars: int = Field(default=60, ge=25, le=300)

    @model_validator(mode="after")
    def check_windows(self) -> Self:
        if self.exit_lookback >= self.entry_lookback:
            raise ValueError("exit_lookback must be smaller than entry_lookback")
        if self.min_bars <= max(self.entry_lookback, self.volume_window):
            raise ValueError("min_bars must exceed lookback windows")
        return self


class DonchianRvolBreakoutStrategy:
    def __init__(self, params: DonchianRvolParams | None = None) -> None:
        self.params = params if params is not None else DonchianRvolParams()

    def hypothesis_record(self, *, code_version: str, fixed_at: datetime) -> StrategyRecord:
        return register_hypothesis(
            strategy_id=self.params.strategy_id,
            code_version=code_version,
            hypothesis_statement=(
                "5m: LONG выше max(high) предыдущих 20 баров с RVOL>=1.3, SHORT ниже min(low) предыдущих "
                "20 баров с RVOL>=1.3; выход через канал 10 баров или 36 баров; стоп 2.2xATR(14)."
            ),
            fixed_at_utc=fixed_at,
        )

    def evaluate(
        self,
        *,
        instrument_uid: str,
        ticker: str,
        class_code: str,
        bars: Sequence[BarEvent],
        adjustments: Sequence[TotalReturnAdjustment],
        position: PositionContext,
        now: datetime,
        risk_budget_rub: Decimal,
        code_version: str,
        evidence_refs: Sequence[str] = (),
    ) -> Signal | None:
        p = self.params
        available = _validate_common(
            bars, instrument_uid, now, risk_budget_rub, code_version, p.min_bars
        )
        if not available:
            return None
        factors = total_return_price_factors(available, adjustments, now)
        closes = [b.close * f for b, f in zip(available, factors, strict=True)]
        highs = [b.high * f for b, f in zip(available, factors, strict=True)]
        lows = [b.low * f for b, f in zip(available, factors, strict=True)]
        atr_s = atr_wilder_series(highs, lows, closes, p.atr_period)
        idx = len(closes) - 1
        atr = atr_s[idx]
        if atr is None or atr <= 0:
            return None
        atr_d = atr
        last = available[-1]
        raw_close = last.close
        tr_close = closes[idx]
        if raw_close <= 0 or tr_close <= 0:
            return None
        stop_dist = atr_d * p.atr_stop_mult
        data_asof = _data_asof(available, now)

        if position.qty_lots > 0:
            exit_low = prior_donchian_low(lows, idx, p.exit_lookback)
            reasons_l: list[str] = []
            if position.bars_held >= p.max_hold_bars:
                reasons_l.append(f"достигнут лимит удержания {position.bars_held} баров")
            if tr_close < exit_low:
                reasons_l.append(
                    f"пробой вниз минимума {p.exit_lookback} предыдущих баров ({exit_low:.4f})"
                )
            if not reasons_l:
                return None
            sl_ref = raw_close - stop_dist
            return _make_signal(
                strategy_id=p.strategy_id,
                code_version=code_version,
                instrument_uid=instrument_uid,
                ticker=ticker,
                class_code=class_code,
                direction=Direction.FLAT,
                now=now,
                data_asof=data_asof,
                last_end_ts=last.end_ts,
                tag="exit-long",
                raw_close=raw_close,
                stop_price=sl_ref if sl_ref > 0 else None,
                risk_budget_rub=risk_budget_rub,
                entry_cap_bps=p.entry_cap_bps,
                signal_ttl_seconds=p.signal_ttl_seconds,
                horizon_seconds=p.horizon_seconds,
                note="Стратегия 2 (Дончиан): закрытие длинной позиции — "
                + "; ".join(reasons_l)
                + ".",
                evidence_refs=evidence_refs,
                trigger_seq=last.ingest_seq,
            )

        if position.qty_lots < 0:
            exit_high = prior_donchian_high(highs, idx, p.exit_lookback)
            reasons_s: list[str] = []
            if position.bars_held >= p.max_hold_bars:
                reasons_s.append(f"достигнут лимит удержания {position.bars_held} баров")
            if tr_close > exit_high:
                reasons_s.append(
                    f"пробой вверх максимума {p.exit_lookback} предыдущих баров ({exit_high:.4f})"
                )
            if not reasons_s:
                return None
            return _make_signal(
                strategy_id=p.strategy_id,
                code_version=code_version,
                instrument_uid=instrument_uid,
                ticker=ticker,
                class_code=class_code,
                direction=Direction.FLAT,
                now=now,
                data_asof=data_asof,
                last_end_ts=last.end_ts,
                tag="exit-short",
                raw_close=raw_close,
                stop_price=raw_close + stop_dist,
                risk_budget_rub=risk_budget_rub,
                entry_cap_bps=p.entry_cap_bps,
                signal_ttl_seconds=p.signal_ttl_seconds,
                horizon_seconds=p.horizon_seconds,
                note=(
                    "Стратегия 2 (Дончиан): закрытие короткой позиции (покупка в покрытие) — "
                    + "; ".join(reasons_s)
                    + "."
                ),
                evidence_refs=evidence_refs,
                trigger_seq=last.ingest_seq,
            )

        prior_vols = [Decimal(b.volume_lots) for b in available[idx - p.volume_window : idx]]
        avg_vol = sum(prior_vols, _ZERO) / Decimal(len(prior_vols))
        if avg_vol <= 0 or last.volume_lots <= 0:
            return None
        vr = rvol(Decimal(last.volume_lots), prior_vols)
        if vr < p.rvol_min:
            return None

        dh = prior_donchian_high(highs, idx, p.entry_lookback)
        dl = prior_donchian_low(lows, idx, p.entry_lookback)
        if tr_close > dh:
            stop_l = raw_close - stop_dist
            if stop_l <= 0:
                return None
            return _make_signal(
                strategy_id=p.strategy_id,
                code_version=code_version,
                instrument_uid=instrument_uid,
                ticker=ticker,
                class_code=class_code,
                direction=Direction.LONG,
                now=now,
                data_asof=data_asof,
                last_end_ts=last.end_ts,
                tag="entry-long",
                raw_close=raw_close,
                stop_price=stop_l,
                risk_budget_rub=risk_budget_rub,
                entry_cap_bps=p.entry_cap_bps,
                signal_ttl_seconds=p.signal_ttl_seconds,
                horizon_seconds=p.horizon_seconds,
                note=(
                    f"Стратегия 2 (пробой Дончиана вверх): закрытие {tr_close:.4f} выше максимума "
                    f"{p.entry_lookback} предыдущих баров {dh:.4f} при RVOL {_pct(vr)}× "
                    f"(порог {p.rvol_min}×). Стоп {stop_l:.2f} ₽ (2.2×ATR={atr_d:.3f})."
                ),
                evidence_refs=evidence_refs,
                trigger_seq=last.ingest_seq,
            )
        if tr_close < dl:
            return _make_signal(
                strategy_id=p.strategy_id,
                code_version=code_version,
                instrument_uid=instrument_uid,
                ticker=ticker,
                class_code=class_code,
                direction=Direction.SHORT,
                now=now,
                data_asof=data_asof,
                last_end_ts=last.end_ts,
                tag="entry-short",
                raw_close=raw_close,
                stop_price=raw_close + stop_dist,
                risk_budget_rub=risk_budget_rub,
                entry_cap_bps=p.entry_cap_bps,
                signal_ttl_seconds=p.signal_ttl_seconds,
                horizon_seconds=p.horizon_seconds,
                note=(
                    f"Стратегия 2 (пробой Дончиана вниз, шорт): закрытие {tr_close:.4f} ниже минимума "
                    f"{p.entry_lookback} предыдущих баров {dl:.4f} при RVOL {_pct(vr)}× "
                    f"(порог {p.rvol_min}×). Стоп {raw_close + stop_dist:.2f} ₽."
                ),
                evidence_refs=evidence_refs,
                trigger_seq=last.ingest_seq,
            )
        return None


# ---------------------------------------------------------------------------
# 3. Bollinger + RSI mean reversion in low-ADX ranges
# ---------------------------------------------------------------------------


def _wilder_rma(values: Sequence[Decimal], period: int) -> list[Decimal | None]:
    out: list[Decimal | None] = [None] * len(values)
    if len(values) < period or period < 1:
        return out
    prev = sum(values[:period], _ZERO) / Decimal(period)
    out[period - 1] = prev
    p_dec = Decimal(period)
    for i in range(period, len(values)):
        prev = (prev * Decimal(period - 1) + values[i]) / p_dec
        out[i] = prev
    return out


def adx_wilder_series(
    highs: Sequence[Decimal], lows: Sequence[Decimal], closes: Sequence[Decimal], period: int = 14
) -> list[Decimal | None]:
    """Wilder ADX(period) aligned to input index (index 0 is None)."""
    n = len(closes)
    if len(highs) != n or len(lows) != n or n < 2 * period + 1 or period < 1:
        return [None] * n
    trs: list[Decimal] = []
    pdm: list[Decimal] = []
    mdm: list[Decimal] = []
    for i in range(1, n):
        tr = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        trs.append(tr)
        pdm.append(up if up > dn and up > 0 else _ZERO)
        mdm.append(dn if dn > up and dn > 0 else _ZERO)
    str_s = _wilder_rma(trs, period)
    spdm_s = _wilder_rma(pdm, period)
    smdm_s = _wilder_rma(mdm, period)
    dxs: list[Decimal] = []
    dx_bar_indices: list[int] = []
    for j in range(period - 1, len(trs)):
        st, sp, sm = str_s[j], spdm_s[j], smdm_s[j]
        if st is None or sp is None or sm is None or st <= 0:
            continue
        denom = sp + sm
        dxs.append((Decimal("100") * abs(sp - sm) / denom) if denom > 0 else _ZERO)
        dx_bar_indices.append(j + 1)
    adx_rma = _wilder_rma(dxs, period)
    out: list[Decimal | None] = [None] * n
    for k in range(period - 1, len(adx_rma)):
        v = adx_rma[k]
        if v is not None and k < len(dx_bar_indices):
            out[dx_bar_indices[k]] = v
    return out


class BollingerRsiParams(_TrioParamsBase):
    strategy_id: str = Field(default=TRIO_STRATEGY_IDS[2], min_length=1, max_length=64)
    bb_window: int = Field(default=20, ge=5, le=100)
    bb_std_mult: Decimal = Field(default=Decimal("2"), gt=0, le=5)
    rsi_period: int = Field(default=14, ge=2, le=50)
    rsi_long_max: Decimal = Field(default=Decimal("30"), gt=0, lt=50)
    rsi_short_min: Decimal = Field(default=Decimal("70"), gt=50, lt=100)
    adx_period: int = Field(default=14, ge=2, le=50)
    adx_max_range: Decimal = Field(default=Decimal("22"), gt=0, le=60)
    adx_trend_break: Decimal = Field(default=Decimal("30"), gt=0, le=80)
    atr_stop_mult: Decimal = Field(default=Decimal("2.0"), gt=0)
    max_hold_bars: int = Field(default=16, ge=1, le=200)
    min_bars: int = Field(default=60, ge=30, le=300)

    @model_validator(mode="after")
    def check_thresholds(self) -> Self:
        if self.adx_max_range >= self.adx_trend_break:
            raise ValueError("adx_max_range must be below adx_trend_break")
        if self.min_bars < 3 * self.adx_period + 2:
            raise ValueError("min_bars too small for stable ADX")
        return self


class BollingerRsiReversionStrategy:
    def __init__(self, params: BollingerRsiParams | None = None) -> None:
        self.params = params if params is not None else BollingerRsiParams()

    def hypothesis_record(self, *, code_version: str, fixed_at: datetime) -> StrategyRecord:
        return register_hypothesis(
            strategy_id=self.params.strategy_id,
            code_version=code_version,
            hypothesis_statement=(
                "5m боковик (ADX<22): LONG ниже нижней полосы Боллинджера(20,2) при RSI<=30, SHORT выше "
                "верхней полосы при RSI>=70; выход к SMA20 или при сломе режима ADX>30; стоп 2xATR(14)."
            ),
            fixed_at_utc=fixed_at,
        )

    def evaluate(
        self,
        *,
        instrument_uid: str,
        ticker: str,
        class_code: str,
        bars: Sequence[BarEvent],
        adjustments: Sequence[TotalReturnAdjustment],
        position: PositionContext,
        now: datetime,
        risk_budget_rub: Decimal,
        code_version: str,
        evidence_refs: Sequence[str] = (),
    ) -> Signal | None:
        p = self.params
        available = _validate_common(
            bars, instrument_uid, now, risk_budget_rub, code_version, p.min_bars
        )
        if not available:
            return None
        factors = total_return_price_factors(available, adjustments, now)
        closes = [b.close * f for b, f in zip(available, factors, strict=True)]
        highs = [b.high * f for b, f in zip(available, factors, strict=True)]
        lows = [b.low * f for b, f in zip(available, factors, strict=True)]
        idx = len(closes) - 1
        atr = atr_wilder_series(highs, lows, closes, p.atr_period)[idx]
        rsi = rsi_wilder_series(closes, p.rsi_period)[idx]
        adx = adx_wilder_series(highs, lows, closes, p.adx_period)[idx]
        win = closes[idx - p.bb_window + 1 : idx + 1]
        mid = sum(win, _ZERO) / Decimal(len(win))
        var = sum(((c - mid) ** 2 for c in win), _ZERO) / Decimal(len(win))
        std = var.sqrt()
        upper = mid + p.bb_std_mult * std
        lower = mid - p.bb_std_mult * std
        if atr is None or rsi is None or adx is None:
            return None
        atr_d, rsi_d, adx_d = atr, rsi, adx
        last = available[-1]
        raw_close = last.close
        tr_close = closes[idx]
        if atr_d <= 0 or raw_close <= 0 or tr_close <= 0:
            return None
        stop_dist = atr_d * p.atr_stop_mult
        data_asof = _data_asof(available, now)

        if position.qty_lots > 0:
            reasons_l: list[str] = []
            if tr_close >= mid:
                reasons_l.append(
                    f"цена вернулась к средней SMA({p.bb_window}) ({tr_close:.4f} >= {mid:.4f})"
                )
            if adx_d > p.adx_trend_break:
                reasons_l.append(f"рынок вышел из боковика: ADX {adx_d:.1f} > {p.adx_trend_break}")
            if position.bars_held >= p.max_hold_bars:
                reasons_l.append(f"истёк лимит удержания {position.bars_held} баров")
            if not reasons_l:
                return None
            sl_ref = raw_close - stop_dist
            return _make_signal(
                strategy_id=p.strategy_id,
                code_version=code_version,
                instrument_uid=instrument_uid,
                ticker=ticker,
                class_code=class_code,
                direction=Direction.FLAT,
                now=now,
                data_asof=data_asof,
                last_end_ts=last.end_ts,
                tag="exit-long",
                raw_close=raw_close,
                stop_price=sl_ref if sl_ref > 0 else None,
                risk_budget_rub=risk_budget_rub,
                entry_cap_bps=p.entry_cap_bps,
                signal_ttl_seconds=p.signal_ttl_seconds,
                horizon_seconds=p.horizon_seconds,
                note="Стратегия 3 (возврат к среднему): закрытие длинной позиции — "
                + "; ".join(reasons_l)
                + ".",
                evidence_refs=evidence_refs,
                trigger_seq=last.ingest_seq,
            )

        if position.qty_lots < 0:
            reasons_s: list[str] = []
            if tr_close <= mid:
                reasons_s.append(
                    f"цена вернулась к средней SMA({p.bb_window}) ({tr_close:.4f} <= {mid:.4f})"
                )
            if adx_d > p.adx_trend_break:
                reasons_s.append(f"рынок вышел из боковика: ADX {adx_d:.1f} > {p.adx_trend_break}")
            if position.bars_held >= p.max_hold_bars:
                reasons_s.append(f"истёк лимит удержания {position.bars_held} баров")
            if not reasons_s:
                return None
            return _make_signal(
                strategy_id=p.strategy_id,
                code_version=code_version,
                instrument_uid=instrument_uid,
                ticker=ticker,
                class_code=class_code,
                direction=Direction.FLAT,
                now=now,
                data_asof=data_asof,
                last_end_ts=last.end_ts,
                tag="exit-short",
                raw_close=raw_close,
                stop_price=raw_close + stop_dist,
                risk_budget_rub=risk_budget_rub,
                entry_cap_bps=p.entry_cap_bps,
                signal_ttl_seconds=p.signal_ttl_seconds,
                horizon_seconds=p.horizon_seconds,
                note="Стратегия 3 (возврат к среднему): закрытие короткой позиции — "
                + "; ".join(reasons_s)
                + ".",
                evidence_refs=evidence_refs,
                trigger_seq=last.ingest_seq,
            )

        if adx_d >= p.adx_max_range or std <= 0:
            return None

        if tr_close < lower and rsi_d <= p.rsi_long_max:
            stop_l = raw_close - stop_dist
            if stop_l <= 0:
                return None
            return _make_signal(
                strategy_id=p.strategy_id,
                code_version=code_version,
                instrument_uid=instrument_uid,
                ticker=ticker,
                class_code=class_code,
                direction=Direction.LONG,
                now=now,
                data_asof=data_asof,
                last_end_ts=last.end_ts,
                tag="entry-long",
                raw_close=raw_close,
                stop_price=stop_l,
                risk_budget_rub=risk_budget_rub,
                entry_cap_bps=p.entry_cap_bps,
                signal_ttl_seconds=p.signal_ttl_seconds,
                horizon_seconds=p.horizon_seconds,
                note=(
                    f"Стратегия 3 (перепроданность в боковике): ADX {adx_d:.1f} < {p.adx_max_range}, "
                    f"закрытие {tr_close:.4f} ниже нижней полосы Боллинджера {lower:.4f}, RSI "
                    f"{rsi_d:.1f} <= {p.rsi_long_max}. Цель возврата к SMA({p.bb_window}) {mid:.4f}, "
                    f"стоп {stop_l:.2f} ₽."
                ),
                evidence_refs=evidence_refs,
                trigger_seq=last.ingest_seq,
            )
        if tr_close > upper and rsi_d >= p.rsi_short_min:
            return _make_signal(
                strategy_id=p.strategy_id,
                code_version=code_version,
                instrument_uid=instrument_uid,
                ticker=ticker,
                class_code=class_code,
                direction=Direction.SHORT,
                now=now,
                data_asof=data_asof,
                last_end_ts=last.end_ts,
                tag="entry-short",
                raw_close=raw_close,
                stop_price=raw_close + stop_dist,
                risk_budget_rub=risk_budget_rub,
                entry_cap_bps=p.entry_cap_bps,
                signal_ttl_seconds=p.signal_ttl_seconds,
                horizon_seconds=p.horizon_seconds,
                note=(
                    f"Стратегия 3 (перекупленность в боковике, шорт): ADX {adx_d:.1f} < "
                    f"{p.adx_max_range}, закрытие {tr_close:.4f} выше верхней полосы Боллинджера "
                    f"{upper:.4f}, RSI {rsi_d:.1f} >= {p.rsi_short_min}. Цель возврата к SMA "
                    f"{mid:.4f}, стоп {raw_close + stop_dist:.2f} ₽."
                ),
                evidence_refs=evidence_refs,
                trigger_seq=last.ingest_seq,
            )
        return None


def build_trio_strategies() -> list[
    TrendPullbackStrategy | DonchianRvolBreakoutStrategy | BollingerRsiReversionStrategy
]:
    return [
        TrendPullbackStrategy(),
        DonchianRvolBreakoutStrategy(),
        BollingerRsiReversionStrategy(),
    ]
