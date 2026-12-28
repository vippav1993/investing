from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Self, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.messages import BarEvent
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.core.time import UtcDatetime
from moex_agent.strategies.features import (
    TotalReturnAdjustment,
    atr_wilder_series,
    rsi_wilder_series,
    sma_series,
    total_return_price_factors,
)
from moex_agent.strategies.registry import StrategyRecord, register_hypothesis

BASELINE_STRATEGY_ID = "baseline_pullback_trend_v1"
BASELINE_HYPOTHESIS = (
    "На дневных TOTAL_RETURN рядах акций покупаем краткосрочный отскок RSI(14)<=45 и падение за 3 дня "
    "только при цене выше растущей SMA(50); выход по закрытию ниже SMA(20), инвалидации 2*ATR(14) "
    "или максимального горизонта 5 торговых дней; только LONG, целые лоты и фиксированный риск."
)


class BaselineParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy_id: str = Field(default=BASELINE_STRATEGY_ID, min_length=1, max_length=64)
    trend_sma_window: int = Field(default=50, ge=10, le=300)
    exit_sma_window: int = Field(default=20, ge=2, le=200)
    rsi_period: int = Field(default=14, ge=2, le=100)
    pullback_lookback: int = Field(default=3, ge=1, le=20)
    pullback_rsi_max: Decimal = Field(default=Decimal("45"), gt=0, lt=100)
    rsi_floor: Decimal = Field(default=Decimal("20"), ge=0, lt=100)
    atr_period: int = Field(default=14, ge=2, le=100)
    atr_stop_mult: Decimal = Field(default=Decimal("2"), gt=0)
    horizon_trading_days: int = Field(default=5, ge=2, le=10)
    signal_ttl_seconds: int = Field(default=3600, ge=1, le=86400)
    entry_cap_bps: Decimal = Field(default=Decimal("20"), gt=0, le=500)

    @model_validator(mode="after")
    def check_windows(self) -> Self:
        if self.exit_sma_window >= self.trend_sma_window:
            raise ValueError("exit_sma_window must be smaller than trend_sma_window")
        if self.rsi_floor >= self.pullback_rsi_max:
            raise ValueError("rsi_floor must be below pullback_rsi_max")
        return self


class PositionContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    qty_lots: int = Field(default=0)
    opened_at: UtcDatetime | None = None
    stop_price: Decimal | None = Field(default=None, gt=0)
    bars_held: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def check_position(self) -> Self:
        if self.qty_lots != 0 and self.opened_at is None:
            raise ValueError("opened_at is required for a non-zero position")
        if self.qty_lots == 0 and self.opened_at is not None:
            raise ValueError("opened_at must be absent when position is flat")
        return self


class BaselineStrategy:
    def __init__(self, params: BaselineParams | None = None) -> None:
        self.params = params if params is not None else BaselineParams()

    def hypothesis_record(self, *, code_version: str, fixed_at: datetime) -> StrategyRecord:
        return register_hypothesis(
            strategy_id=self.params.strategy_id,
            code_version=code_version,
            hypothesis_statement=BASELINE_HYPOTHESIS,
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
        if now.tzinfo is None or now.utcoffset() is None or now.utcoffset() != timedelta(0):
            raise ValueError("now must be timezone-aware UTC")
        if risk_budget_rub <= 0:
            raise ValueError("risk_budget_rub must be positive")
        if code_version.strip() == "" or len(code_version) < 7:
            raise ValueError("code_version must contain at least 7 characters")
        available = [
            bar
            for bar in bars
            if not bar.is_stale and bar.available_ts <= now and bar.instrument_uid == instrument_uid
        ]
        p = self.params
        min_bars = max(
            p.trend_sma_window + 1, p.atr_period + 1, p.rsi_period + 1, p.pullback_lookback + 1
        )
        if len(available) < min_bars:
            return None

        factors = total_return_price_factors(available, adjustments, now)
        tr_closes = [bar.close * factor for bar, factor in zip(available, factors, strict=True)]
        highs = [bar.high * factor for bar, factor in zip(available, factors, strict=True)]
        lows = [bar.low * factor for bar, factor in zip(available, factors, strict=True)]
        atr = atr_wilder_series(highs, lows, tr_closes, p.atr_period)
        trend = sma_series(tr_closes, p.trend_sma_window)
        exit_average = sma_series(tr_closes, p.exit_sma_window)
        rsi = rsi_wilder_series(tr_closes, p.rsi_period)
        current_atr = atr[-1]
        current_trend = trend[-1]
        previous_trend = trend[-2]
        current_exit_average = exit_average[-1]
        current_rsi = rsi[-1]
        if None in (current_atr, current_trend, previous_trend, current_exit_average, current_rsi):
            return None
        current_atr = cast(Decimal, current_atr)
        current_trend = cast(Decimal, current_trend)
        previous_trend = cast(Decimal, previous_trend)
        current_exit_average = cast(Decimal, current_exit_average)
        current_rsi = cast(Decimal, current_rsi)

        last = available[-1]
        raw_close = last.close
        tr_close = tr_closes[-1]
        if tr_close <= 0 or current_atr <= 0:
            return None
        stop_distance_raw = current_atr * p.atr_stop_mult * raw_close / tr_close
        stop_price = raw_close - stop_distance_raw
        if stop_price <= 0:
            return None

        if position.qty_lots > 0:
            held_long_enough = position.bars_held >= p.horizon_trading_days
            trend_exit = tr_close < current_exit_average
            stop_exit = position.stop_price is not None and raw_close <= position.stop_price
            if held_long_enough or trend_exit or stop_exit:
                reasons: list[str] = []
                if held_long_enough:
                    reasons.append(
                        f"достигнут горизонт удержания ({position.bars_held} бар(ов) >= "
                        f"{p.horizon_trading_days} торг. дн.)"
                    )
                if trend_exit:
                    reasons.append(
                        f"скорректированная цена {tr_close:.4f} ниже средней SMA({p.exit_sma_window}) "
                        f"{current_exit_average:.4f} — сломан краткосрочный тренд"
                    )
                if stop_exit and position.stop_price is not None:
                    reasons.append(
                        f"пробит защитный стоп (закрытие {raw_close:.4f} ₽ <= стоп "
                        f"{position.stop_price:.4f} ₽)"
                    )
                return self._build_signal(
                    now=now,
                    instrument_uid=instrument_uid,
                    ticker=ticker,
                    class_code=class_code,
                    direction=Direction.FLAT,
                    raw_close=raw_close,
                    stop_price=stop_price,
                    risk_budget_rub=risk_budget_rub,
                    code_version=code_version,
                    trigger_key=f"{last.end_ts.isoformat()}:exit:{last.ingest_seq}",
                    note="Основание выхода из позиции (продажа): " + "; ".join(reasons) + ".",
                    evidence_refs=evidence_refs,
                    trigger_seq=last.ingest_seq,
                    data_asof=min(now, max(b.recv_ts for b in available)),
                )
            return None

        prior_close = tr_closes[-1 - p.pullback_lookback]
        uptrend = tr_close > current_trend and current_trend > previous_trend
        pullback = tr_close < prior_close and p.rsi_floor <= current_rsi <= p.pullback_rsi_max
        if not (uptrend and pullback):
            return None
        return self._build_signal(
            now=now,
            instrument_uid=instrument_uid,
            ticker=ticker,
            class_code=class_code,
            direction=Direction.LONG,
            raw_close=raw_close,
            stop_price=stop_price,
            risk_budget_rub=risk_budget_rub,
            code_version=code_version,
            trigger_key=f"{last.end_ts.isoformat()}:entry:{last.ingest_seq}",
            note=(
                f"Основание покупки — отскок в восходящем тренде: скорректированная цена "
                f"{tr_close:.4f} выше растущей SMA({p.trend_sma_window}) ({current_trend:.4f} > "
                f"{previous_trend:.4f}), откат ниже цены {p.pullback_lookback} бар(а) назад "
                f"({prior_close:.4f}), RSI({p.rsi_period})={current_rsi:.2f} в зоне "
                f"{p.rsi_floor}–{p.pullback_rsi_max}. Защитный стоп ≈ {stop_price:.4f} ₽ "
                f"({p.atr_stop_mult}×ATR({p.atr_period})), горизонт {p.horizon_trading_days} торг. дн."
            ),
            evidence_refs=evidence_refs,
            trigger_seq=last.ingest_seq,
            data_asof=min(now, max(b.recv_ts for b in available)),
        )

    def _build_signal(
        self,
        *,
        now: datetime,
        instrument_uid: str,
        ticker: str,
        class_code: str,
        direction: Direction,
        raw_close: Decimal,
        stop_price: Decimal,
        risk_budget_rub: Decimal,
        code_version: str,
        trigger_key: str,
        note: str,
        evidence_refs: Sequence[str],
        trigger_seq: int | None,
        data_asof: datetime,
    ) -> Signal:
        p = self.params
        max_entry = (
            raw_close * (Decimal("1") + p.entry_cap_bps / Decimal("10000"))
            if direction == Direction.LONG
            else None
        )
        signal_id = deterministic_uuid(
            "strategy", f"{code_version}:{p.strategy_id}:{instrument_uid}:{trigger_key}"
        )
        return Signal(
            signal_id=signal_id,
            strategy_id=p.strategy_id,
            code_version=code_version,
            source=SignalSource.QUANT_RULE,
            instrument_uid=instrument_uid,
            ticker=ticker,
            class_code=class_code,
            direction=direction,
            horizon_seconds=p.horizon_trading_days * 86400,
            generated_at=now,
            data_asof=data_asof,
            valid_until=now + timedelta(seconds=p.signal_ttl_seconds),
            ref_price=raw_close,
            max_entry_price=max_entry,
            risk_budget_rub=risk_budget_rub,
            invalidation_price=stop_price,
            invalidation_note=note,
            evidence_refs=list(evidence_refs) or [f"bar-ingest:{trigger_seq}"],
        )
