"""Week-1 agent scenario decision journal (write path) and deterministic rubric.

Safety & integrity guarantees:
- Writes ONLY to ``audit_log`` via canonical hash-chain writer ``append_audit_sqlalchemy``
  under advisory locks (journal lock first, then audit lock — fixed order, no deadlock).
- NEVER writes to ``signals``, ``order_intents``, ``orders``, ``risk_decisions`` or
  ``experiment_trials``. Never calls brokers or execution. Pure analytical Decision Track.
- Reference price, entry limit, stop/target, ATR/RSI/SMA, lot_size and document counts are
  computed SERVER-SIDE from PostgreSQL PIT rows (``available_ts <= clock_timestamp()``).
  Callers supply thesis/reasons/noise/tags and distances, never reference prices.
- New records are written with ``schema_version=2`` (TTL + queue buffer + cancel-before-entry).
  Previously recorded ``schema_version=1`` rows stay untouched and are evaluated by v1 rules.
- Idempotency via optional ``client_request_id``: repeated calls with the same
  ``client_request_id`` return ``DUPLICATE_IGNORED`` and never duplicate chain rows.
- Layer ensemble scores measure deterministic rule agreement, NEVER calibrated probabilities:
  ``calibrated=False`` and ``p_up=None`` are always emitted.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from moex_agent.analytics.scenarios import (
    DEFAULT_ROUND_TRIP_COST_BPS,
    SCENARIO_AUDIT_EVENT_TYPE,
)
from moex_agent.analytics.serialization import api_dict, to_utc
from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.time import MSK
from moex_agent.strategies.features import atr_wilder_series, rsi_wilder_series, sma_series

SCENARIO_JOURNAL_LOCK_ID = 726_410_593
MIN_DAILY_BARS_REQUIRED = 25
SCHEMA_VERSION_V2 = 2

REFERENCE_CAPITAL_RUB = Decimal("1000000")
MAX_TICKER_NOTIONAL_PCT = Decimal("15")
RESIDUAL_CORR_THRESHOLD = Decimal("0.7")
MIN_CORR_OBSERVATIONS = 20

LAYER_PRIOR_WEIGHTS: dict[str, Decimal] = {
    "trend_structure": Decimal("0.30"),
    "momentum_cluster": Decimal("0.15"),
    "volume_flow": Decimal("0.20"),
    "market_regime_and_rs": Decimal("0.20"),
    "news_noise_and_calendar": Decimal("0.15"),
}

SETUP_KINDS = (
    "TREND_PULLBACK",
    "VOLUME_BREAKOUT",
    "RETEST_SMA",
    "MEAN_REVERSION",
    "OVERSOLD_BOUNCE",
    "NEWS_CATALYST",
    "ABSTAIN_NOISE",
    "DIRECTIONAL_VIEW",
)

COST_ASSUMPTION_RU = (
    "Модельные круговые издержки round_trip_cost_bps (по умолчанию 10 б.п. = ~5 б.п. туда + ~5 б.п. "
    "обратно по подтверждённому тарифу) вычитаются из результата каждой завершённой направленной "
    "сделки. Для SELL (прогноз снижения) считается ценовая доходность шорта (entry-exit)/entry "
    "без платы за заём и без выставления реальных ордеров."
)

EXECUTION_BOUNDARY_RU = (
    "Аналитический журнал решений (Decision Track). Не является ордером или поручением брокеру. "
    "Боевые ордера LLM/ИИ не выставляют: live_trading_enabled=false, llm_agents_runtime_enabled=False, "
    "в sandbox/paper допуск L2 только по кнопке человека в Telegram."
)


class ScenarioJournalError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class ScenarioDecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ticker: str = Field(min_length=1, max_length=20)
    class_code: str = Field(default="TQBR", min_length=1, max_length=16)
    action_code: Literal["BUY", "SELL", "WATCH"]
    horizon_bars: int = Field(default=5, ge=1, le=30)
    thesis_ru: str = Field(min_length=10, max_length=1500)
    for_reasons: list[str] = Field(min_length=1, max_length=8)
    against_reasons: list[str] = Field(min_length=1, max_length=8)
    noise_notes: list[str] = Field(default_factory=list, max_length=8)
    tags: list[str] = Field(min_length=1, max_length=6)
    entry_offset_bps: Decimal = Field(default=Decimal("20"), ge=0, le=500)
    stop_distance_bps: Decimal | None = Field(default=None, gt=10, le=1500)
    target_distance_bps: Decimal | None = Field(default=None, gt=10, le=6000)
    author_kind: Literal["KIMI_ANALYST", "DETERMINISTIC_RUBRIC"] = "KIMI_ANALYST"
    client_request_id: str | None = Field(default=None, min_length=8, max_length=120)
    setup_kind: (
        Literal[
            "TREND_PULLBACK",
            "VOLUME_BREAKOUT",
            "RETEST_SMA",
            "MEAN_REVERSION",
            "OVERSOLD_BOUNCE",
            "NEWS_CATALYST",
            "ABSTAIN_NOISE",
            "DIRECTIONAL_VIEW",
        ]
        | None
    ) = None
    limit_ttl_bars: int | None = Field(default=None, ge=1, le=20)
    queue_buffer_bps: Decimal = Field(default=Decimal("2"), ge=0, le=50)
    risk_budget_rub: Decimal = Field(default=Decimal("5000"), gt=0, le=100000)
    invalidation_rule_ru: str | None = Field(default=None, max_length=500)

    @field_validator("ticker", "class_code", "thesis_ru")
    @classmethod
    def _strip_nonempty(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("строковое поле не должно быть пустым")
        return s

    @field_validator("for_reasons", "against_reasons", "noise_notes", "tags")
    @classmethod
    def _clean_str_list(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for item in v:
            s = str(item).strip()
            if not s:
                raise ValueError("элемент списка не должен быть пустой строкой")
            if len(s) > 400:
                raise ValueError("элемент списка длиннее 400 символов")
            out.append(s)
        return out

    @field_validator("client_request_id", "invalidation_rule_ru")
    @classmethod
    def _strip_opt(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        return s or None


def _fmt_d(value: Decimal | str | None, places: str = "0.01", suffix: str = "") -> str:
    if value is None:
        return "н/д"
    return format(Decimal(str(value)).quantize(Decimal(places)), "f") + suffix


def _fmt_signed(value: Decimal | str | None, places: str = "0.01", suffix: str = "") -> str:
    if value is None:
        return "н/д"
    d = Decimal(str(value)).quantize(Decimal(places))
    return ("+" if d > 0 else "") + format(d, "f") + suffix


def _clamp(value: Decimal, lo: Decimal = Decimal("-1"), hi: Decimal = Decimal("1")) -> Decimal:
    return max(lo, min(hi, value))


def _q4(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.0001"))


def _blend(parts: Sequence[tuple[Decimal, Decimal | None]]) -> Decimal | None:
    active = [(w, v) for w, v in parts if v is not None]
    w_sum = sum((w for w, _ in active), Decimal("0"))
    if w_sum <= 0:
        return None
    total = sum((w * v for w, v in active if v is not None), Decimal("0"))
    return _clamp(_q4(total / w_sum))


def is_synthetic_document(source: str | None, publisher: str | None, title: str | None) -> bool:
    s_l = (source or "").strip().lower()
    p_l = (publisher or "").strip().lower()
    t_l = (title or "").strip().lower()
    if s_l.startswith(("operator_offline", "synth", "test_")):
        return True
    if p_l in ("offline_demo", "operator_offline_demo"):
        return True
    return "тестовый документ" in t_l or "офлайн тестовый" in t_l


def _pearson_corr(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> Decimal | None:
    n = min(len(xs), len(ys))
    if n < 5:
        return None
    xa = xs[-n:]
    ya = ys[-n:]
    mx = sum(xa, Decimal("0")) / Decimal(n)
    my = sum(ya, Decimal("0")) / Decimal(n)
    cov = sum(((x - mx) * (y - my) for x, y in zip(xa, ya, strict=True)), Decimal("0"))
    vx = sum(((x - mx) ** 2 for x in xa), Decimal("0"))
    vy = sum(((y - my) ** 2 for y in ya), Decimal("0"))
    if vx <= 0 or vy <= 0:
        return None
    r = cov / (vx * vy).sqrt()
    return _q4(_clamp(r))


def _ols_residuals(
    own_rets: Sequence[Decimal], mkt_rets: Sequence[Decimal]
) -> list[Decimal] | None:
    n = min(len(own_rets), len(mkt_rets))
    if n < 5:
        return None
    own = own_rets[-n:]
    mkt = mkt_rets[-n:]
    mo = sum(own, Decimal("0")) / Decimal(n)
    mm = sum(mkt, Decimal("0")) / Decimal(n)
    var_m = sum(((m - mm) ** 2 for m in mkt), Decimal("0"))
    if var_m <= 0:
        return None
    cov = sum(((o - mo) * (m - mm) for o, m in zip(own, mkt, strict=True)), Decimal("0"))
    beta = cov / var_m
    return [(o - mo) - beta * (m - mm) for o, m in zip(own, mkt, strict=True)]


def _log_returns_by_date(bars: Sequence[Mapping[str, Any]]) -> dict[str, Decimal]:
    closes: dict[str, Decimal] = {}
    for b in bars:
        d = (
            b["trade_session_date"].isoformat()
            if b.get("trade_session_date") is not None
            else b["start_ts"].date().isoformat()
        )
        closes[d] = Decimal(str(b["close_d"])) if "close_d" in b else Decimal(str(b["close"]))
    dates = sorted(closes)
    out: dict[str, Decimal] = {}
    for i in range(1, len(dates)):
        c_prev = closes[dates[i - 1]]
        c_cur = closes[dates[i]]
        if c_prev > 0 and c_cur > 0:
            out[dates[i]] = (c_cur / c_prev).ln()
    return out


def _normalize_effective_weights(
    raw_weights: Mapping[str, Decimal],
) -> dict[str, Decimal]:
    total = sum(raw_weights.values(), Decimal("0"))
    if total <= 0:
        eq = _q4(Decimal("1") / Decimal(len(raw_weights)))
        out = dict.fromkeys(raw_weights, eq)
        diff = Decimal("1.0000") - sum(out.values(), Decimal("0"))
        first = next(iter(out))
        out[first] = _q4(out[first] + diff)
        return out
    scaled = {k: _q4(v / total) for k, v in raw_weights.items()}
    diff = Decimal("1.0000") - sum(scaled.values(), Decimal("0"))
    top_key = max(scaled, key=lambda k: (scaled[k], -list(raw_weights).index(k)))
    scaled[top_key] = _q4(scaled[top_key] + diff)
    return scaled


def _build_expert_layers(
    metrics: Mapping[str, Any],
    regime_bucket: str | None,
    breadth_pct_above_sma20: Decimal | None,
) -> dict[str, Any]:
    atr = Decimal(str(metrics["atr14"])) if metrics.get("atr14") is not None else None
    atr_bps = Decimal(str(metrics["atr14_bps"])) if metrics.get("atr14_bps") is not None else None
    sma20 = Decimal(str(metrics["sma20"])) if metrics.get("sma20") is not None else None
    sma50 = Decimal(str(metrics["sma50"])) if metrics.get("sma50") is not None else None
    rsi14 = Decimal(str(metrics["rsi14"])) if metrics.get("rsi14") is not None else None
    vr = (
        Decimal(str(metrics["volume_ratio_20d"]))
        if metrics.get("volume_ratio_20d") is not None
        else None
    )
    chg1 = (
        Decimal(str(metrics["change_1d_bps"])) if metrics.get("change_1d_bps") is not None else None
    )
    chg5 = (
        Decimal(str(metrics["change_5d_bps"])) if metrics.get("change_5d_bps") is not None else None
    )
    chg10 = (
        Decimal(str(metrics["change_10d_bps"]))
        if metrics.get("change_10d_bps") is not None
        else None
    )
    er10 = Decimal(str(metrics["er_10"])) if metrics.get("er_10") is not None else None
    slope5 = (
        Decimal(str(metrics["sma20_slope_atr5"]))
        if metrics.get("sma20_slope_atr5") is not None
        else None
    )
    clv_pct = (
        Decimal(str(metrics["close_location_in_bar_pct"]))
        if metrics.get("close_location_in_bar_pct") is not None
        else None
    )
    mcftr5 = (
        Decimal(str(metrics["mcftr_change_5d_bps"]))
        if metrics.get("mcftr_change_5d_bps") is not None
        else None
    )
    rs5 = (
        Decimal(str(metrics["rs_vs_mcftr_5d_bps"]))
        if metrics.get("rs_vs_mcftr_5d_bps") is not None
        else None
    )
    rs20 = (
        Decimal(str(metrics["rs_vs_mcftr_20d_bps"]))
        if metrics.get("rs_vs_mcftr_20d_bps") is not None
        else None
    )

    # 1. Trend & structure cluster (SMA alignment, slope, Kaufman ER, position vs SMA20 in ATR).
    pos_sma20_atr: Decimal | None = None
    if metrics.get("dist_to_sma20_bps") is not None and atr_bps is not None and atr_bps > 0:
        pos_sma20_atr = _clamp(
            Decimal(str(metrics["dist_to_sma20_bps"])) / (Decimal("2") * atr_bps)
        )
    sma_align: Decimal | None = None
    if sma20 is not None and sma50 is not None:
        sma_align = Decimal("1") if sma20 >= sma50 else Decimal("-1")
    er_signed: Decimal | None = None
    if er10 is not None and chg10 is not None:
        er_signed = _clamp(er10 * (Decimal("1") if chg10 >= 0 else Decimal("-1")))
    slope_norm = _clamp(slope5 / Decimal("2")) if slope5 is not None else None
    trend_score = _blend(
        [
            (Decimal("0.30"), pos_sma20_atr),
            (Decimal("0.20"), sma_align),
            (Decimal("0.25"), er_signed),
            (Decimal("0.25"), slope_norm),
        ]
    )
    trend_dq = (
        Decimal("1.00") if (sma20 is not None and atr is not None and atr > 0) else Decimal("0")
    )
    if sma50 is None and trend_dq > 0:
        trend_dq = Decimal("0.70")
    trend_layer = {
        "key": "trend_structure",
        "name_ru": "Тренд и рыночная структура (SMA20/50, наклон SMA20 в ATR, Kaufman ER-10)",
        "score": trend_score,
        "data_quality": trend_dq,
        "raw_evidence": [
            f"Закрытие относительно SMA20 ({_fmt_d(sma20)}): {_fmt_signed(metrics.get('dist_to_sma20_bps'), '0.1', ' б.п.')}; в единицах ATR-расстояния для балла: {_fmt_d(pos_sma20_atr, '0.0001')}",
            f"Порядок средних SMA20 {_fmt_d(sma20)} vs SMA50 {_fmt_d(sma50)} (SMA20 >= SMA50: {'да' if sma_align == 1 else ('нет' if sma_align == -1 else 'н/д')})",
            f"Efficiency Ratio Kaufman за 10 баров ER(10) = {_fmt_d(er10, '0.000')} (1 — чистый тренд без шума, 0 — пила/флэт), наклон SMA20 за 5 баров = {_fmt_d(slope5, '0.000')} ATR",
        ],
        "disabled_reason": None
        if (trend_dq > 0 and trend_score is not None)
        else "Недостаточно данных SMA/ATR",
    }

    # 2. Momentum oscillator+rate-of-change cluster (explicitly ONE cluster, no double count).
    rsi_comp = _clamp((rsi14 - Decimal("50")) / Decimal("20")) if rsi14 is not None else None
    roc_comp = (
        _clamp((chg5 / atr_bps) / Decimal("2.5"))
        if (chg5 is not None and atr_bps is not None and atr_bps > 0)
        else None
    )
    mom_score = _blend([(Decimal("0.5"), rsi_comp), (Decimal("0.5"), roc_comp)])
    mom_layer = {
        "key": "momentum_cluster",
        "name_ru": "Кластер импульса и осцилляторов (RSI-14 + темп цены за 5 баров в одном кластере)",
        "score": mom_score,
        "data_quality": Decimal("1.00")
        if (rsi14 is not None and roc_comp is not None)
        else Decimal("0.50"),
        "raw_evidence": [
            f"RSI(14) = {_fmt_d(rsi14)} (внутренний балл осциллятора {_fmt_d(rsi_comp, '0.0001')}); темп за 5 баров = {_fmt_signed(chg5, '0.1', ' б.п.')} ≈ {_fmt_d(chg5 / atr_bps if (chg5 is not None and atr_bps and atr_bps > 0) else None, '0.00')} ATR",
            "RSI и темп изменения цены коррелируют между собой, поэтому объединены в ОДИН кластер с общим весом слоя 0.15 — двойной счёт одного и того же движения исключён.",
        ],
        "disabled_reason": None if mom_score is not None else "Недостаточно данных импульса",
    }

    # 3. Volume & bar-pressure flow (direction of move x relative volume + close location in bar).
    vol_confirm: Decimal | None = None
    if chg1 is not None and atr_bps is not None and atr_bps > 0:
        vol_mult = _clamp(vr, Decimal("0"), Decimal("3")) if vr is not None else Decimal("1")
        vol_confirm = _clamp((chg1 / atr_bps) * vol_mult)
    clv_comp = _clamp((clv_pct - Decimal("50")) / Decimal("50")) if clv_pct is not None else None
    vol_score = _blend([(Decimal("0.6"), vol_confirm), (Decimal("0.4"), clv_comp)])
    vol_layer = {
        "key": "volume_flow",
        "name_ru": "Объём и давление внутри дневной свечи (движение, подтверждённое объёмом + закрытие в диапазоне)",
        "score": vol_score,
        "data_quality": Decimal("1.00")
        if (vr is not None and clv_comp is not None)
        else Decimal("0.60"),
        "raw_evidence": [
            f"Объём последней сессии к среднему за 20 дней: {_fmt_d(vr, '0.00')}× (лотов {_fmt_d(metrics.get('volume_lots_last'), '0')} против средних {_fmt_d(metrics.get('volume_avg20_lots'), '0')})",
            f"Изменение цены за день {_fmt_signed(chg1, '0.1', ' б.п.')}; закрытие внутри диапазона дневной свечи: {_fmt_d(clv_pct, '0.1', '%')} (100% = ровно на максимуме, 0% = на минимуме)",
            "Высокий объём сам по себе НЕ считается покупкой: он усиливает направление движения цены, а закрытие у хая/лоу показывает, кто удержал день.",
        ],
        "disabled_reason": None if vol_score is not None else "Нет данных объёма/свечи",
    }

    # 4. Market regime + relative strength vs MCFTR + breadth of loaded universe.
    trend_part = (regime_bucket or "").startswith("TREND_UP")
    down_part = (regime_bucket or "").startswith("TREND_DOWN")
    mkt_dir: Decimal | None = None
    if trend_part:
        mkt_dir = Decimal("0.5")
    elif down_part:
        mkt_dir = Decimal("-0.5")
    elif regime_bucket and not regime_bucket.startswith("UNKNOWN"):
        mkt_dir = Decimal("0")

    rs5_c = (
        _clamp(rs5 / (Decimal("2") * atr_bps))
        if (rs5 is not None and atr_bps and atr_bps > 0)
        else None
    )
    rs20_c = (
        _clamp(rs20 / (Decimal("4") * atr_bps))
        if (rs20 is not None and atr_bps and atr_bps > 0)
        else None
    )
    rs_comp = _blend([(Decimal("0.5"), rs5_c), (Decimal("0.5"), rs20_c)])
    breadth_comp = (
        _clamp((breadth_pct_above_sma20 - Decimal("50")) / Decimal("50"))
        if breadth_pct_above_sma20 is not None
        else None
    )
    mkt_score = _blend(
        [(Decimal("0.4"), mkt_dir), (Decimal("0.4"), rs_comp), (Decimal("0.2"), breadth_comp)]
    )
    mkt_layer = {
        "key": "market_regime_and_rs",
        "name_ru": "Рыночный режим MCFTR, относительная сила (RS) тикера и ширина рынка",
        "score": mkt_score,
        "data_quality": Decimal("1.00") if mcftr5 is not None else Decimal("0.30"),
        "raw_evidence": [
            f"Режим MCFTR (эвристика по тренду и волатильности, не HMM): {regime_bucket or 'н/д'}; MCFTR за 5 баров {_fmt_signed(mcftr5, '0.1', ' б.п.')}",
            f"Относительная сила тикера к MCFTR: за 5 баров {_fmt_signed(rs5, '0.1', ' б.п.')}, за 20 баров {_fmt_signed(rs20, '0.1', ' б.п.')}",
            f"Ширина рынка (только инструменты с историей в нашей БД): {_fmt_d(breadth_pct_above_sma20, '0.1', '%')} выше своей SMA20",
        ],
        "disabled_reason": None if mkt_score is not None else "Нет данных режима рынка",
    }

    # 5. News & noise layer: NEVER fabricate sentiment or weight when unverified/unscored.
    real_docs_t = int(metrics.get("real_docs_ticker_72h_count") or 0)
    real_docs_g = int(metrics.get("real_docs_global_72h_count") or 0)
    synth_excl_t = int(metrics.get("synthetic_docs_excluded_ticker_count") or 0)
    synth_excl_g = int(metrics.get("synthetic_docs_excluded_global_count") or 0)
    docs_all_t = int(metrics.get("docs_ticker_72h_count") or 0)
    news_reason: str
    if real_docs_t == 0:
        news_dq = Decimal("0")
        news_reason = (
            f"data_quality=0: за 72 ч по тикеру нет проверенных не-тестовых документов "
            f"(всего записей в БД по тикеру {docs_all_t}, из них исключено тестовых/операторских {synth_excl_t}; "
            f"реальных документов по всему корпусу БД за 72 ч: {real_docs_g}, исключено синтетики по корпусу: {synth_excl_g}). "
            "Живой новостной поток в контур не поступает — слой отключён, его вес перераспределён, а НЕ записан в нейтральный 0."
        )
    else:
        news_dq = Decimal("0.60")
        news_reason = (
            f"В БД есть {real_docs_t} не-тестовых записей по тикеру за 72 ч, но детерминированный движок не оценивает "
            "тональность текста и не отличает повтор одного сюжета без смысловой модели: числовой скор не присваивается, "
            "слой передан только как контекст шума, его вес перераспределён остальным слоям."
        )
    news_layer = {
        "key": "news_noise_and_calendar",
        "name_ru": "Новостной фон, информационный шум и календарь",
        "score": None,
        "data_quality": news_dq,
        "raw_evidence": [
            f"Документов по тикеру в БД за 72 ч: {docs_all_t} (реальных не-тестовых: {real_docs_t}); источников всего: {metrics.get('docs_ticker_72h_sources', 0)}",
            f"Исключено операторских/офлайн-тестовых записей по тикеру: {synth_excl_t} из {docs_all_t}; исключено по всему корпусу БД за 72 ч: {synth_excl_g} из {int(metrics.get('docs_global_72h_count') or 0)}",
            news_reason,
        ],
        "disabled_reason": news_reason,
    }

    layers: dict[str, dict[str, Any]] = {
        "trend_structure": trend_layer,
        "momentum_cluster": mom_layer,
        "volume_flow": vol_layer,
        "market_regime_and_rs": mkt_layer,
        "news_noise_and_calendar": news_layer,
    }

    raw_eff: dict[str, Decimal] = {}
    for k, layer in layers.items():
        dq = Decimal(str(layer["data_quality"]))
        active = layer["score"] is not None and dq > 0
        raw_eff[k] = LAYER_PRIOR_WEIGHTS[k] * dq if active else Decimal("0")
    weights_eff = _normalize_effective_weights(raw_eff)

    ens_sum = Decimal("0")
    for k, layer in layers.items():
        if layer["score"] is not None and weights_eff[k] > 0:
            ens_sum += weights_eff[k] * Decimal(str(layer["score"]))
    ensemble_score: Decimal | None = (
        _q4(_clamp(ens_sum))
        if sum(
            (1 for k, layer in layers.items() if layer["score"] is not None and weights_eff[k] > 0)
        )
        > 0
        else None
    )

    if ensemble_score is None:
        posture = "Нет активных слоёв — основания для направленного балла нет."
    elif ensemble_score >= Decimal("0.35"):
        posture = "Правила в основном согласны с ростом (не вероятность!); проверить стоп, объём и риски режима."
    elif ensemble_score >= Decimal("0.15"):
        posture = "Умеренное согласие правил за рост; допустим осторожный сценарий с широким стопом и подтверждением."
    elif ensemble_score <= Decimal("-0.35"):
        posture = "Правила в основном против роста (давление вниз); для покупки нужны веские особые основания."
    elif ensemble_score <= Decimal("-0.15"):
        posture = "Умеренное преобладание медвежьих сигналов слоёв."
    else:
        posture = "Сигналы слоёв противоречат друг другу (зона около нуля) — классическая зона шума и NO_TRADE."

    return {
        "model_name_ru": "Детерминированный ансамбль правил v2 (5 слоёв, data_quality, перераспределение веса)",
        "horizon_assumption_ru": (
            "Приоры весов (тренд 0.30, объём 0.20, режим/RS 0.20, импульс-кластер 0.15, новости 0.15) заданы "
            "экономически под горизонт ~5 торговых баров и НЕ подобраны по историческим результатам."
        ),
        "weights_prior": LAYER_PRIOR_WEIGHTS,
        "weights_effective": weights_eff,
        "layers": layers,
        "ensemble_score": ensemble_score,
        "rule_posture_ru": posture,
        "calibrated": False,
        "p_up": None,
        "probability_note_ru": (
            "calibrated=false, p_up=null: ensemble_score — взвешенное согласие детерминированных правил в [-1, +1], "
            "а НЕ вероятность роста. Вероятности в процентах («p_up=62%») без проверенного калибратора на независимой "
            "выборке методология запрещает. При недостаточном качестве данных слой отключается (score=null), и его вес "
            "перераспределяется пропорционально приорам оставшихся активных слоёв, а не зануляется."
        ),
        "double_count_note_ru": (
            "Антидвойной счёт: RSI(14) и темп цены объединены в один кластер импульса; SMA20, порядок SMA20/50, наклон "
            "и ER — внутри одного трендового слоя. Отсутствие тикового стакана, CVD, опционного потока и проверенного "
            "новостного потока не подменяется выдуманными числами."
        ),
    }


def _dedup_daily_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    by_start: dict[datetime, tuple[tuple[int, str], dict[str, Any]]] = {}
    for r in rows:
        st = to_utc(r["start_ts"])
        src = str(r["source"] or "")
        rank = (0 if src == "ISS" else 1, str(r.get("available_ts") or ""))
        item = dict(r)
        item["start_ts"] = st
        item["end_ts"] = to_utc(r["end_ts"])
        item["close_d"] = Decimal(str(r["close"]))
        item["high_d"] = Decimal(str(r["high"]))
        item["low_d"] = Decimal(str(r["low"]))
        prev = by_start.get(st)
        if prev is None or rank < prev[0]:
            by_start[st] = (rank, item)
    return [by_start[k][1] for k in sorted(by_start)]


def _load_daily_bars(
    conn: Connection,
    instrument_uid: str,
    now: datetime,
    *,
    limit: int = 120,
    end_ts_lte: datetime | None = None,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "uid": instrument_uid,
        "now": now,
        "lim": limit,
        "en_lte": end_ts_lte,
    }
    stmt = text(
        "SELECT instrument_uid, start_ts, end_ts, available_ts, open, high, low, close,"
        " volume_lots, trade_session_date, source, is_stale FROM bars"
        " WHERE instrument_uid = :uid AND timeframe = '1d' AND is_stale = FALSE"
        " AND available_ts <= :now AND end_ts <= :now"
        " AND (CAST(:en_lte AS timestamptz) IS NULL OR end_ts <= CAST(:en_lte AS timestamptz))"
        " ORDER BY start_ts DESC LIMIT :lim"
    )
    rows = conn.execute(stmt, params).mappings().all()
    return _dedup_daily_rows([dict(r) for r in rows])


def _load_pit_lot_size(conn: Connection, instrument_uid: str, now: datetime) -> int | None:
    row = (
        conn.execute(
            text(
                "SELECT lot_size FROM instrument_params_history"
                " WHERE instrument_uid = :uid AND valid_from <= :now"
                " AND (valid_to IS NULL OR valid_to > :now) AND available_ts <= :now"
                " ORDER BY valid_from DESC, available_ts DESC LIMIT 1"
            ),
            {"uid": instrument_uid, "now": now},
        )
        .mappings()
        .first()
    )
    return int(row["lot_size"]) if row is not None and row["lot_size"] is not None else None


def _compute_instrument_metrics(
    conn: Connection,
    *,
    ticker: str,
    class_code: str,
    now: datetime,
    include_docs_detail: bool,
) -> dict[str, Any]:
    inst = (
        conn.execute(
            text(
                "SELECT instrument_uid, ticker, class_code FROM instruments"
                " WHERE ticker = :t AND class_code = :c"
            ),
            {"t": ticker, "c": class_code},
        )
        .mappings()
        .first()
    )
    if inst is None:
        raise ScenarioJournalError("SCENARIO_INSTRUMENT_NOT_FOUND", f"{ticker}/{class_code}")

    uid = str(inst["instrument_uid"])
    bars = _load_daily_bars(conn, uid, now, limit=120)
    if len(bars) < MIN_DAILY_BARS_REQUIRED:
        raise ScenarioJournalError(
            "SCENARIO_INSUFFICIENT_PIT_BARS",
            f"{ticker}: доступно {len(bars)} дневных баров, требуется >= {MIN_DAILY_BARS_REQUIRED}",
        )

    closes = [b["close_d"] for b in bars]
    highs = [b["high_d"] for b in bars]
    lows = [b["low_d"] for b in bars]
    vols = [int(b["volume_lots"]) for b in bars]

    sma20_ser = sma_series(closes, 20)
    sma20 = sma20_ser[-1]
    sma50 = sma_series(closes, 50)[-1]
    rsi14 = rsi_wilder_series(closes, 14)[-1]
    atr_ser = [x for x in atr_wilder_series(highs, lows, closes, 14) if x is not None]
    atr14 = atr_ser[-1] if atr_ser else None
    if atr14 is None or rsi14 is None or sma20 is None:
        raise ScenarioJournalError("SCENARIO_INDICATOR_WARMUP_INCOMPLETE", ticker)

    ref_price = closes[-1]
    last_end_ts: datetime = bars[-1]["end_ts"]
    atr14_bps = atr14 / ref_price * Decimal("10000")
    atr_hist = atr_ser[-60:]
    atr_percentile = (
        Decimal(sum(1 for v in atr_hist if v <= atr14)) / Decimal(len(atr_hist)) * Decimal("100")
        if atr_hist
        else None
    )
    vol_last = vols[-1]
    prev_20_vols = vols[-21:-1]
    vol_avg20 = Decimal(sum(prev_20_vols)) / Decimal(len(prev_20_vols))
    vol_ratio = (Decimal(vol_last) / vol_avg20) if vol_avg20 > 0 else None

    chg1 = (closes[-1] / closes[-2] - 1) * Decimal("10000")
    chg5 = (closes[-1] / closes[-6] - 1) * Decimal("10000")
    chg10 = (closes[-1] / closes[-11] - 1) * Decimal("10000")
    chg20 = (closes[-1] / closes[-21] - 1) * Decimal("10000")
    dist_sma20_bps = (ref_price / sma20 - 1) * Decimal("10000")

    path10 = sum(
        (abs(closes[i] - closes[i - 1]) for i in range(len(closes) - 10, len(closes))),
        Decimal("0"),
    )
    er10 = abs(closes[-1] - closes[-11]) / path10 if path10 > 0 else None
    sma20_5ago = sma20_ser[-6]
    sma20_slope_atr5 = (
        (sma20 - sma20_5ago) / atr14 if (sma20_5ago is not None and atr14 > 0) else None
    )
    bar_range_last = highs[-1] - lows[-1]
    close_loc_pct = (
        (closes[-1] - lows[-1]) / bar_range_last * Decimal("100") if bar_range_last > 0 else None
    )
    lot_size = _load_pit_lot_size(conn, uid, now)

    rusfar_row = (
        conn.execute(
            text(
                "SELECT value, observation_date, available_ts FROM macro_observations"
                " WHERE series_code = 'RUSFAR' AND available_ts <= :now"
                " ORDER BY observation_date DESC, available_ts DESC LIMIT 1"
            ),
            {"now": now},
        )
        .mappings()
        .first()
    )

    since72 = now - timedelta(hours=72)
    since24 = now - timedelta(hours=24)
    docs_global = (
        conn.execute(
            text(
                "SELECT COUNT(*)::bigint AS n, COUNT(DISTINCT source)::bigint AS sources"
                " FROM documents WHERE available_ts <= :now AND available_ts >= :s72"
            ),
            {"now": now, "s72": since72},
        )
        .mappings()
        .one()
    )
    docs_ticker = (
        conn.execute(
            text(
                "SELECT COUNT(*)::bigint AS n72,"
                " COUNT(*) FILTER (WHERE available_ts >= :s24)::bigint AS n24,"
                " COUNT(DISTINCT source)::bigint AS sources72,"
                " MAX(available_ts) AS last_av"
                " FROM documents WHERE available_ts <= :now AND available_ts >= :s72"
                " AND :t = ANY(tickers)"
            ),
            {"now": now, "s72": since72, "s24": since24, "t": ticker},
        )
        .mappings()
        .one()
    )
    real_ticker_docs = (
        conn.execute(
            text(
                "SELECT COUNT(*)::bigint AS n72,"
                " COUNT(DISTINCT COALESCE(publisher, source))::bigint AS pub72"
                " FROM documents WHERE available_ts <= :now AND available_ts >= :s72"
                " AND :t = ANY(tickers)"
                " AND source NOT ILIKE 'operator_offline%' AND source NOT ILIKE 'synth%'"
                " AND source NOT ILIKE 'test_%' AND title NOT ILIKE '%тестовый документ%'"
                " AND title NOT ILIKE '%офлайн тестовый%'"
            ),
            {"now": now, "s72": since72, "t": ticker},
        )
        .mappings()
        .one()
    )
    real_global_docs = (
        conn.execute(
            text(
                "SELECT COUNT(*)::bigint AS n72 FROM documents"
                " WHERE available_ts <= :now AND available_ts >= :s72"
                " AND source NOT ILIKE 'operator_offline%' AND source NOT ILIKE 'synth%'"
                " AND source NOT ILIKE 'test_%' AND title NOT ILIKE '%тестовый документ%'"
                " AND title NOT ILIKE '%офлайн тестовый%'"
            ),
            {"now": now, "s72": since72},
        )
        .mappings()
        .one()
    )
    last_doc_av = docs_ticker["last_av"]
    doc_age_h = (
        Decimal(str((now - to_utc(last_doc_av)).total_seconds())) / Decimal("3600")
        if isinstance(last_doc_av, datetime)
        else None
    )

    docs_detail: list[dict[str, Any]] = []
    if include_docs_detail:
        drows = (
            conn.execute(
                text(
                    "SELECT title, source, publisher, published_ts, available_ts, content_text"
                    " FROM documents WHERE available_ts <= :now AND :t = ANY(tickers)"
                    " ORDER BY available_ts DESC LIMIT 4"
                ),
                {"now": now, "t": ticker},
            )
            .mappings()
            .all()
        )
        for d in drows:
            syn = is_synthetic_document(d["source"], d["publisher"], d["title"])
            docs_detail.append(
                {
                    "title": str(d["title"] or "")[:240],
                    "source": str(d["source"] or ""),
                    "publisher": str(d["publisher"] or ""),
                    "published_ts": to_utc(d["published_ts"]).isoformat()
                    if d["published_ts"]
                    else None,
                    "available_ts": to_utc(d["available_ts"]).isoformat(),
                    "snippet": str(d["content_text"] or "")[:500],
                    "is_synthetic": syn,
                    "reliability_note_ru": (
                        "Исключено из новостного слоя: операторский/офлайн-тестовый документ, не рыночная новость."
                        if syn
                        else "Источник не помечен как тестовый; тональность и перепосты отдельно проверяет аналитик."
                    ),
                }
            )

    metrics = {
        "atr14": atr14,
        "atr14_bps": atr14_bps,
        "atr_percentile_60d": atr_percentile,
        "rsi14": rsi14,
        "sma20": sma20,
        "sma50": sma50,
        "sma20_slope_atr5": sma20_slope_atr5,
        "er_10": er10,
        "donchian_high_20": max(highs[-20:]),
        "donchian_low_20": min(lows[-20:]),
        "swing_high_10": max(highs[-10:]),
        "swing_low_10": min(lows[-10:]),
        "prev_day_high": highs[-2],
        "prev_day_low": lows[-2],
        "close_location_in_bar_pct": close_loc_pct,
        "lot_size": lot_size,
        "volume_lots_last": Decimal(vol_last),
        "volume_avg20_lots": vol_avg20,
        "volume_ratio_20d": vol_ratio,
        "change_1d_bps": chg1,
        "change_5d_bps": chg5,
        "change_10d_bps": chg10,
        "change_20d_bps": chg20,
        "dist_to_sma20_bps": dist_sma20_bps,
        "docs_global_72h_count": int(docs_global["n"]),
        "docs_global_72h_sources": int(docs_global["sources"]),
        "docs_ticker_72h_count": int(docs_ticker["n72"]),
        "docs_ticker_24h_count": int(docs_ticker["n24"]),
        "docs_ticker_72h_sources": int(docs_ticker["sources72"]),
        "real_docs_ticker_72h_count": int(real_ticker_docs["n72"]),
        "real_docs_ticker_publishers_72h": int(real_ticker_docs["pub72"]),
        "real_docs_global_72h_count": int(real_global_docs["n72"]),
        "synthetic_docs_excluded_ticker_count": max(
            0, int(docs_ticker["n72"]) - int(real_ticker_docs["n72"])
        ),
        "synthetic_docs_excluded_global_count": max(
            0, int(docs_global["n"]) - int(real_global_docs["n72"])
        ),
        "last_ticker_doc_age_hours": doc_age_h,
    }

    recent_bars: list[dict[str, Any]] = []
    if include_docs_detail:
        for b in bars[-10:]:
            recent_bars.append(
                {
                    "session_date": (
                        b["trade_session_date"].isoformat()
                        if b.get("trade_session_date") is not None
                        else b["start_ts"].date().isoformat()
                    ),
                    "start_ts": b["start_ts"],
                    "end_ts": b["end_ts"],
                    "available_ts": to_utc(b["available_ts"]),
                    "open": b["open"],
                    "high": b["high"],
                    "low": b["low"],
                    "close": b["close"],
                    "volume_lots": int(b["volume_lots"]),
                    "source": str(b["source"]),
                }
            )

    return {
        "ok": True,
        "ticker": ticker,
        "class_code": class_code,
        "instrument_uid": uid,
        "ref_price": ref_price,
        "data_asof_utc": last_end_ts,
        "last_session_date": (
            bars[-1]["trade_session_date"].isoformat()
            if bars[-1].get("trade_session_date") is not None
            else last_end_ts.date().isoformat()
        ),
        "bars_available_total_1d": len(bars),
        "price_basis": "RAW_ISS_DAILY_CLOSE_1D",
        "metrics": metrics,
        "rusfar_percent_annual": str(rusfar_row["value"]) if rusfar_row is not None else None,
        "recent_bars_10d": recent_bars,
        "recent_docs_sample": docs_detail,
    }


def _compute_market_benchmarks(conn: Connection, now: datetime) -> dict[str, Any]:
    m_row = (
        conn.execute(
            text("SELECT instrument_uid FROM instruments WHERE ticker = 'MCFTR' LIMIT 1"),
        )
        .mappings()
        .first()
    )
    mcftr_chg5: Decimal | None = None
    mcftr_chg20: Decimal | None = None
    mcftr_last_date: str | None = None
    mcftr_close: Decimal | None = None
    mcftr_sma20: Decimal | None = None
    mcftr_sma50: Decimal | None = None
    mcftr_atr_bps: Decimal | None = None
    mcftr_atr_pct: Decimal | None = None

    if m_row is not None:
        mb = _load_daily_bars(conn, str(m_row["instrument_uid"]), now, limit=80)
        if len(mb) >= 6:
            mcftr_chg5 = (mb[-1]["close_d"] / mb[-6]["close_d"] - 1) * Decimal("10000")
            mcftr_last_date = mb[-1]["end_ts"].date().isoformat()
        if len(mb) >= 21:
            mcftr_chg20 = (mb[-1]["close_d"] / mb[-21]["close_d"] - 1) * Decimal("10000")
        if mb:
            mcftr_close = mb[-1]["close_d"]
            m_closes = [b["close_d"] for b in mb]
            mcftr_sma20 = sma_series(m_closes, 20)[-1] if len(m_closes) >= 20 else None
            mcftr_sma50 = sma_series(m_closes, 50)[-1] if len(m_closes) >= 50 else None
            m_atr_ser = [
                v
                for v in atr_wilder_series(
                    [b["high_d"] for b in mb], [b["low_d"] for b in mb], m_closes, 14
                )
                if v is not None
            ]
            if m_atr_ser and mcftr_close and mcftr_close > 0:
                m_atr = m_atr_ser[-1]
                mcftr_atr_bps = m_atr / mcftr_close * Decimal("10000")
                if len(m_atr_ser) >= 15:
                    m_hist = m_atr_ser[-60:]
                    mcftr_atr_pct = (
                        Decimal(sum(1 for v in m_hist if v <= m_atr))
                        / Decimal(len(m_hist))
                        * Decimal("100")
                    )

    trend_regime = "UNKNOWN"
    if mcftr_close is not None and mcftr_sma20 is not None:
        if mcftr_close > mcftr_sma20 and (mcftr_sma50 is None or mcftr_sma20 >= mcftr_sma50):
            trend_regime = "TREND_UP"
        elif mcftr_close < mcftr_sma20 and (mcftr_sma50 is None or mcftr_sma20 <= mcftr_sma50):
            trend_regime = "TREND_DOWN"
        else:
            trend_regime = "RANGE"

    if mcftr_atr_pct is None:
        vol_regime = "VOL_UNKNOWN"
    elif mcftr_atr_pct >= Decimal("75"):
        vol_regime = "VOL_HIGH"
    else:
        vol_regime = "VOL_NORMAL"

    regime_bucket = (
        f"{trend_regime}_{vol_regime}" if trend_regime != "UNKNOWN" else "REGIME_UNKNOWN"
    )
    return {
        "mcftr_change_5d_bps": mcftr_chg5,
        "mcftr_change_20d_bps": mcftr_chg20,
        "mcftr_last_bar_date": mcftr_last_date,
        "mcftr_close": mcftr_close,
        "mcftr_sma20": mcftr_sma20,
        "mcftr_sma50": mcftr_sma50,
        "mcftr_atr_bps": mcftr_atr_bps,
        "mcftr_atr_percentile": mcftr_atr_pct,
        "trend_regime": trend_regime,
        "vol_regime": vol_regime,
        "regime_bucket": regime_bucket,
        "regime_note_ru": (
            "Грубый эвристический режим 3×3 (тренд MCFTR по цене/SMA20/SMA50 × волатильность ATR-перцентиль): "
            "TREND_UP/DOWN/RANGE × VOL_NORMAL/VOL_HIGH (UNKNOWN — когда истории MCFTR недостаточно). "
            "Это запаздывающий фильтр режима, а не вероятности HMM и не команда к сделке."
        ),
    }


def _enrich_with_benchmark(item: dict[str, Any], bench: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(item)
    m = dict(out["metrics"])
    m["mcftr_change_5d_bps"] = bench["mcftr_change_5d_bps"]
    m["mcftr_change_20d_bps"] = bench["mcftr_change_20d_bps"]
    m["mcftr_atr_percentile"] = bench["mcftr_atr_percentile"]
    chg5 = m.get("change_5d_bps")
    chg20 = m.get("change_20d_bps")
    m["rs_vs_mcftr_5d_bps"] = (
        Decimal(str(chg5)) - Decimal(str(bench["mcftr_change_5d_bps"]))
        if (chg5 is not None and bench.get("mcftr_change_5d_bps") is not None)
        else None
    )
    m["rs_vs_mcftr_20d_bps"] = (
        Decimal(str(chg20)) - Decimal(str(bench["mcftr_change_20d_bps"]))
        if (chg20 is not None and bench.get("mcftr_change_20d_bps") is not None)
        else None
    )
    m["regime_bucket"] = bench["regime_bucket"]
    out["metrics"] = m
    out["mcftr_last_bar_date"] = bench["mcftr_last_bar_date"]
    out["regime_bucket"] = bench["regime_bucket"]
    return out


def _compute_universe_breadth(conn: Connection, now: datetime) -> dict[str, Any]:
    since = now - timedelta(days=45)
    cand_rows = (
        conn.execute(
            text(
                "SELECT b.instrument_uid AS uid FROM bars b"
                " JOIN instruments i ON i.instrument_uid = b.instrument_uid"
                " WHERE i.asset_type = 'EQUITY' AND i.ticker <> 'MCFTR'"
                " AND b.timeframe = '1d' AND b.is_stale = FALSE"
                " AND b.available_ts <= :now AND b.end_ts <= :now AND b.start_ts >= :since"
                " GROUP BY b.instrument_uid HAVING COUNT(DISTINCT b.start_ts) >= 21"
                " ORDER BY MAX(b.end_ts) DESC LIMIT 50"
            ),
            {"now": now, "since": since},
        )
        .mappings()
        .all()
    )
    tracked = 0
    above = 0
    for r in cand_rows:
        bs = _load_daily_bars(conn, str(r["uid"]), now, limit=21)
        if len(bs) < 21:
            continue
        s20 = sma_series([b["close_d"] for b in bs], 20)[-1]
        if s20 is None:
            continue
        tracked += 1
        if bs[-1]["close_d"] > s20:
            above += 1
    pct = (
        (Decimal(above) / Decimal(tracked) * Decimal("100")).quantize(Decimal("0.01"))
        if tracked > 0
        else None
    )
    return {
        "tracked_count": tracked,
        "above_sma20_count": above,
        "pct_above_sma20": pct,
        "note_ru": (
            f"Ширина посчитана только по {tracked} акциям, для которых в нашей БД есть >=21 дневного PIT-бара "
            "за последние 45 дней (до 50 инструментов), а не по всему рынку MOEX. Не экстраполировать на весь рынок."
        ),
    }


def _compute_correlation_context(
    conn: Connection,
    now: datetime,
    *,
    current_uid: str,
    current_ticker: str,
    current_bars: Sequence[Mapping[str, Any]],
    action_code: str,
) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "checked": False,
        "correlations": [],
        "risk_flags": [],
        "risk_flags_ru": [],
        "scope_note_ru": (
            "Корреляционный контекст активных BUY-идей считается для решений BUY (для SELL/WATCH направленный "
            "риск длинной корзины не удваивается)."
        ),
    }
    if action_code != "BUY":
        return empty

    since = now - timedelta(days=10)
    rows = (
        conn.execute(
            text(
                "SELECT payload->>'instrument_uid' AS iuid, payload->>'ticker' AS ticker,"
                " MAX(occurred_at) AS last_at FROM audit_log"
                " WHERE event_type = :et AND payload->>'action_code' = 'BUY' AND occurred_at >= :since"
                " GROUP BY payload->>'instrument_uid', payload->>'ticker'"
                " ORDER BY MAX(occurred_at) DESC LIMIT 8"
            ),
            {"et": SCENARIO_AUDIT_EVENT_TYPE, "since": since},
        )
        .mappings()
        .all()
    )
    m_row = (
        conn.execute(text("SELECT instrument_uid FROM instruments WHERE ticker = 'MCFTR' LIMIT 1"))
        .mappings()
        .first()
    )
    if m_row is None:
        out = dict(empty)
        out["checked"] = True
        out["scope_note_ru"] = (
            "В справочнике БД нет инструмента MCFTR — рыночно-нейтральные (остаточные) корреляции "
            "не рассчитываются, сырые корреляции не подменяют их без пометки."
        )
        return out

    m_bars = _load_daily_bars(conn, str(m_row["instrument_uid"]), now, limit=60)
    m_rets_map = _log_returns_by_date(m_bars)
    own_rets_map = _log_returns_by_date(current_bars)

    details: list[dict[str, Any]] = []
    flags: list[str] = []
    flags_ru: list[str] = []
    seen_tickers: set[str] = {current_ticker}
    for r in rows:
        t = str(r["ticker"] or "")
        iuid = str(r["iuid"] or "")
        if not t or not iuid or t in seen_tickers:
            continue
        seen_tickers.add(t)
        if len(seen_tickers) - 1 > 6:
            break
        cand_bars = _load_daily_bars(conn, iuid, now, limit=60)
        cand_rets_map = _log_returns_by_date(cand_bars)
        common_dates = sorted(set(own_rets_map) & set(cand_rets_map) & set(m_rets_map))[
            -(MIN_CORR_OBSERVATIONS + 1) :
        ]
        if len(common_dates) < MIN_CORR_OBSERVATIONS:
            details.append(
                {
                    "ticker": t,
                    "common_return_obs": max(0, len(common_dates) - 1),
                    "residual_corr": None,
                    "flagged": False,
                    "note_ru": "Мало общих торговых дат с MCFTR для остаточной корреляции — не флагуем.",
                }
            )
            continue
        own_r = [own_rets_map[d] for d in common_dates]
        cand_r = [cand_rets_map[d] for d in common_dates]
        mkt_r = [m_rets_map[d] for d in common_dates]
        res_o = _ols_residuals(own_r, mkt_r)
        res_c = _ols_residuals(cand_r, mkt_r)
        corr_res = (
            _pearson_corr(res_o, res_c) if (res_o is not None and res_c is not None) else None
        )
        corr_raw = _pearson_corr(own_r, cand_r)
        flagged = corr_res is not None and corr_res > RESIDUAL_CORR_THRESHOLD
        details.append(
            {
                "ticker": t,
                "common_return_obs": len(own_r),
                "residual_corr": corr_res,
                "raw_corr": corr_raw,
                "flagged": flagged,
            }
        )
        if flagged and corr_res is not None:
            flags.append(f"RESIDUAL_CORR_GT_0_7:{t}")
            flags_ru.append(
                f"Высокая остаточная корреляция с недавней BUY-идеей {t}: {format(corr_res, '0.000')} (> 0,70) "
                f"на {len(own_r)} общих дневных доходностях после вычета беты к MCFTR. Эти идеи — один "
                "рисковый кластер: совокупный риск на них суммируется, а не считается независимым."
            )

    return {
        "checked": True,
        "correlations": details,
        "risk_flags": flags,
        "risk_flags_ru": flags_ru,
        "scope_note_ru": (
            "Сравнение с BUY-записями нашего журнала за последние 10 календарных дней по другим инструментам — "
            "это приближение набора параллельных идей Decision Track, а НЕ сверка фактических открытых позиций "
            "брокера. Корреляции считаются на лог-доходностях после вычета линейной зависимости от MCFTR."
        ),
    }


def _build_reference_sizing(
    item: ScenarioDecisionInput,
    levels: Mapping[str, Any],
    metrics: Mapping[str, Any],
    round_trip_cost_bps: Decimal,
) -> dict[str, Any]:
    limit_px = Decimal(str(levels["limit_q"]))
    stop_px = Decimal(str(levels["stop_q"])) if levels.get("stop_q") is not None else None
    lot_raw = metrics.get("lot_size")
    lot_size = int(lot_raw) if lot_raw is not None else None
    risk_budget = item.risk_budget_rub
    max_notional = REFERENCE_CAPITAL_RUB * MAX_TICKER_NOTIONAL_PCT / Decimal("100")

    base: dict[str, Any] = {
        "reference_capital_rub": REFERENCE_CAPITAL_RUB,
        "risk_budget_rub": risk_budget,
        "max_single_ticker_notional_rub": max_notional,
        "max_single_ticker_pct_of_ref_cap": MAX_TICKER_NOTIONAL_PCT,
        "lot_size": lot_size,
        "reference_lots": None,
        "lots_by_risk_budget": None,
        "lots_by_notional_cap": None,
        "risk_per_lot_incl_cost_rub": None,
        "notional_per_lot_rub": None,
        "position_notional_rub": None,
        "position_share_of_ref_cap_pct": None,
        "sizing_warning": None,
        "reason_ru": None,
        "formula_ru": (
            "risk_per_lot = (|limit − stop| + limit × round_trip_cost_bps / 10000) × lot_size; "
            "lots_by_risk = floor(risk_budget_rub / risk_per_lot); "
            "lots_by_cap = floor((15% × 1 000 000 ₽) / (limit × lot_size)); "
            "reference_lots = max(0, min(lots_by_risk, lots_by_cap)). Стоп ради увеличения объёма не сдвигается."
        ),
        "boundary_note_ru": (
            "Справочный расчёт на виртуальный эталонный капитал 1 000 000 ₽ и риск-бюджет 0,5% (по умолчанию 5 000 ₽). "
            "Не является лимитом RiskKernel и не создаёт ордеров."
        ),
    }
    if item.action_code == "WATCH":
        base["reason_ru"] = "Решение WATCH — позиция не планируется; размер в лотах не назначается."
        return base
    if stop_px is None:
        base["reason_ru"] = "Уровень стопа не задан — риск позиции посчитать нельзя."
        return base
    if lot_size is None or lot_size <= 0:
        base["reason_ru"] = (
            "В PIT-таблице instrument_params_history на момент записи нет актуальной записи lot_size — "
            "лотность не выдумываем, размер в лотах = н/д (проверьте загрузку параметров инструмента)."
        )
        return base

    stop_dist_share = abs(limit_px - stop_px)
    cost_per_share = limit_px * round_trip_cost_bps / Decimal("10000")
    risk_per_share_total = stop_dist_share + cost_per_share
    risk_per_lot = risk_per_share_total * Decimal(lot_size)
    notional_per_lot = limit_px * Decimal(lot_size)

    lots_by_risk = (
        int((risk_budget / risk_per_lot).to_integral_value(rounding=ROUND_FLOOR))
        if risk_per_lot > 0
        else 0
    )
    lots_by_cap = (
        int((max_notional / notional_per_lot).to_integral_value(rounding=ROUND_FLOOR))
        if notional_per_lot > 0
        else 0
    )
    ref_lots = max(0, min(lots_by_risk, lots_by_cap))
    pos_notional = Decimal(ref_lots) * notional_per_lot
    pos_share_pct = (pos_notional / REFERENCE_CAPITAL_RUB * Decimal("100")).quantize(
        Decimal("0.01")
    )

    base.update(
        {
            "reference_lots": ref_lots,
            "lots_by_risk_budget": lots_by_risk,
            "lots_by_notional_cap": lots_by_cap,
            "risk_per_lot_incl_cost_rub": risk_per_lot.quantize(Decimal("0.01")),
            "notional_per_lot_rub": notional_per_lot.quantize(Decimal("0.01")),
            "position_notional_rub": pos_notional.quantize(Decimal("0.01")),
            "position_share_of_ref_cap_pct": pos_share_pct,
            "sizing_warning": (
                "По бюджету риска или потолку доли тикера получается 0 лотов: либо риск на 1 лот выше бюджета риска, "
                "либо 1 лот дороже 15% эталонного капитала. Стоп ради объёма НЕ сдвигаем — такой сетап пропускается."
                if ref_lots == 0
                else None
            ),
            "reason_ru": (
                f"По риск-бюджету помещается {lots_by_risk} лот(ов), по потолку 15% эталонного капитала — {lots_by_cap}; "
                f"итог min = {ref_lots} лот(ов)."
            ),
        }
    )
    return base


def _build_prices_and_stops(
    item: ScenarioDecisionInput, metrics: Mapping[str, Any]
) -> dict[str, Any]:
    ref_price = Decimal(str(metrics["ref_price"]))
    offset_bps = item.entry_offset_bps
    atr_bps = Decimal(str(metrics["atr14_bps"]))

    if item.action_code == "BUY":
        limit_price = ref_price * (Decimal("1") - offset_bps / Decimal("10000"))
        z_low, z_high = limit_price, ref_price
    elif item.action_code == "SELL":
        limit_price = ref_price * (Decimal("1") + offset_bps / Decimal("10000"))
        z_low, z_high = ref_price, limit_price
    else:
        limit_price = ref_price
        z_low, z_high = ref_price, ref_price

    default_stop_bps = min(max(atr_bps * Decimal("1.5"), Decimal("80")), Decimal("1200"))
    sd_bps = (
        item.stop_distance_bps
        if item.stop_distance_bps is not None
        else default_stop_bps.quantize(Decimal("0.1"))
    )
    stop_rule_ru = (
        f"Стоп задан явно: {format(sd_bps, 'f')} б.п. от лимита входа"
        if item.stop_distance_bps is not None
        else f"Стоп по умолчанию сервера = max(1.5×ATR14, 80 б.п.) ≈ {format(sd_bps, 'f')} б.п. от лимита входа"
    )

    stop_price: Decimal | None = None
    target_price: Decimal | None = None
    td_bps: Decimal | None = None
    target_rule_ru = "Для WATCH цель не ставится (позиция не открывается)"

    if item.action_code in ("BUY", "SELL"):
        td_bps = (
            item.target_distance_bps
            if item.target_distance_bps is not None
            else (sd_bps * Decimal("2")).quantize(Decimal("0.1"))
        )
        target_rule_ru = (
            f"Цель задана явно: {format(td_bps, 'f')} б.п. от лимита входа"
            if item.target_distance_bps is not None
            else f"Цель по умолчанию сервера = 2× дистанции стопа (RR=2) = {format(td_bps, 'f')} б.п."
        )
        if item.action_code == "BUY":
            stop_price = limit_price * (Decimal("1") - sd_bps / Decimal("10000"))
            target_price = limit_price * (Decimal("1") + td_bps / Decimal("10000"))
        else:
            stop_price = limit_price * (Decimal("1") + sd_bps / Decimal("10000"))
            target_price = limit_price * (Decimal("1") - td_bps / Decimal("10000"))

    q = Decimal("0.01")
    limit_q = limit_price.quantize(q)
    zl_q = z_low.quantize(q)
    zh_q = z_high.quantize(q)
    stop_q = stop_price.quantize(q) if stop_price is not None else None
    tgt_q = target_price.quantize(q) if target_price is not None else None

    if stop_q is not None:
        if item.action_code == "BUY" and not (
            stop_q < limit_q and (tgt_q is None or tgt_q > limit_q)
        ):
            raise ScenarioJournalError(
                "SCENARIO_LEVELS_INVALID",
                f"BUY levels inconsistent: limit={limit_q}, stop={stop_q}, target={tgt_q}",
            )
        if item.action_code == "SELL" and not (
            stop_q > limit_q and (tgt_q is None or tgt_q < limit_q)
        ):
            raise ScenarioJournalError(
                "SCENARIO_LEVELS_INVALID",
                f"SELL levels inconsistent: limit={limit_q}, stop={stop_q}, target={tgt_q}",
            )

    return {
        "limit_q": limit_q,
        "zl_q": zl_q,
        "zh_q": zh_q,
        "stop_q": stop_q,
        "tgt_q": tgt_q,
        "sd_bps": sd_bps,
        "td_bps": td_bps,
        "stop_rule_ru": stop_rule_ru,
        "target_rule_ru": target_rule_ru,
    }


def build_context_snapshot(
    engine: Engine,
    *,
    tickers: Sequence[str],
    class_code: str = "TQBR",
    include_doc_snippets: bool = True,
) -> dict[str, Any]:
    clean_tickers = list(dict.fromkeys(t.strip().upper() for t in tickers if t.strip()))
    if not clean_tickers:
        raise ValueError("tickers list must be non-empty")
    with engine.connect() as raw_conn:
        conn = raw_conn.execution_options(postgresql_readonly=True)
        with conn.begin():
            now_raw: Any = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
            if not isinstance(now_raw, datetime):
                raise ScenarioJournalError("SCENARIO_DB_CLOCK_INVALID")
            now = to_utc(now_raw)
            bench = _compute_market_benchmarks(conn, now)
            breadth = _compute_universe_breadth(conn, now)
            items: list[dict[str, Any]] = []
            for t in clean_tickers:
                try:
                    it = _compute_instrument_metrics(
                        conn,
                        ticker=t,
                        class_code=class_code,
                        now=now,
                        include_docs_detail=include_doc_snippets,
                    )
                    it = _enrich_with_benchmark(it, bench)
                    it["context_layers"] = _build_expert_layers(
                        it["metrics"], bench["regime_bucket"], breadth["pct_above_sma20"]
                    )
                    it["market_breadth"] = breadth
                    it["market_regime"] = bench
                    items.append(it)
                except ScenarioJournalError as exc:
                    items.append(
                        {
                            "ok": False,
                            "ticker": t,
                            "class_code": class_code,
                            "error_code": exc.code,
                            "message": str(exc),
                        }
                    )
            ks_row = (
                conn.execute(text("SELECT mode FROM kill_switch_state WHERE id = 1"))
                .mappings()
                .first()
            )
    return api_dict(
        {
            "as_of": now,
            "timezone_display": "Europe/Moscow",
            "kill_switch_mode_now": str(ks_row["mode"]) if ks_row is not None else None,
            "market_benchmarks": bench,
            "market_breadth": breadth,
            "rusfar_note": "Ставка денежного рынка RUSFAR в % годовых из macro_observations (PIT available_ts <= now).",
            "tickers": items,
            "execution_boundary_ru": EXECUTION_BOUNDARY_RU,
        }
    )


def _default_setup_kind(item: ScenarioDecisionInput) -> str:
    if item.setup_kind is not None:
        return item.setup_kind
    if item.action_code == "WATCH":
        return "ABSTAIN_NOISE"
    tag_blob = " ".join(item.tags).lower()
    if "пробой" in tag_blob or "всплеск объ" in tag_blob:
        return "VOLUME_BREAKOUT"
    if "sma" in tag_blob or "средн" in tag_blob:
        return "RETEST_SMA"
    if "перепродан" in tag_blob or "oversold" in tag_blob:
        return "OVERSOLD_BOUNCE"
    if "возврат" in tag_blob or "mean" in tag_blob:
        return "MEAN_REVERSION"
    if "тренд" in tag_blob or "отскок" in tag_blob or "откат" in tag_blob:
        return "TREND_PULLBACK"
    return "DIRECTIONAL_VIEW"


def _default_invalidation_rule_ru(
    item: ScenarioDecisionInput, levels: Mapping[str, Any], ttl: int | None
) -> str:
    if item.invalidation_rule_ru:
        return item.invalidation_rule_ru
    if item.action_code == "BUY":
        return (
            f"До входа лимит снимается по истечении {ttl} торговых баров (TTL) или если дневное закрытие "
            f"бара уйдёт ниже {levels['stop_q']} ₽ без исполнения лимита. После входа защитный выход по стопу "
            f"{levels['stop_q']} ₽, цель {levels['tgt_q']} ₽ или закрытие окна через {item.horizon_bars} баров."
        )
    if item.action_code == "SELL":
        return (
            f"Прогноз снижения (не шортовый ордер). Лимит на отскок вверх снимается по истечении {ttl} "
            f"торговых баров (TTL) или если дневное закрытие уйдёт выше {levels['stop_q']} ₽ без исполнения. "
            f"После модельного входа выход по стопу {levels['stop_q']} ₽, цель {levels['tgt_q']} ₽ или горизонт."
        )
    return (
        "Позиция не открывается (WATCH). Пересмотр воздержания возможен только при появлении новых фактов "
        "по цене, объёму или рыночному режиму — не раньше и не задним числом."
    )


def record_scenario_decision(
    engine: Engine,
    item: ScenarioDecisionInput,
    *,
    round_trip_cost_bps: Decimal = DEFAULT_ROUND_TRIP_COST_BPS,
) -> dict[str, Any]:
    if round_trip_cost_bps < 0 or round_trip_cost_bps > Decimal("200"):
        raise ScenarioJournalError("SCENARIO_COST_BPS_INVALID")

    with engine.begin() as conn:
        conn.execute(text("SET LOCAL synchronous_commit = on"))
        conn.execute(
            text("SELECT pg_advisory_xact_lock(:k)"),
            {"k": SCENARIO_JOURNAL_LOCK_ID},
        )

        if item.client_request_id is not None:
            existing = (
                conn.execute(
                    text(
                        "SELECT payload, entry_hash FROM audit_log"
                        " WHERE event_type = :et AND payload->>'client_request_id' = :rid"
                        " ORDER BY audit_seq DESC LIMIT 1"
                    ),
                    {"et": SCENARIO_AUDIT_EVENT_TYPE, "rid": item.client_request_id},
                )
                .mappings()
                .first()
            )
            if existing is not None:
                p = dict(existing["payload"])
                return api_dict(
                    {
                        "status": "DUPLICATE_IGNORED",
                        "decision_id": p.get("decision_id"),
                        "client_request_id": item.client_request_id,
                        "entry_hash": str(existing["entry_hash"]),
                        "recorded_at_utc": p.get("recorded_at_utc"),
                        "ref_price": p.get("ref_price"),
                        "entry_limit_price": p.get("entry_limit_price"),
                        "invalidation_price": p.get("invalidation_price"),
                        "target_price": p.get("target_price"),
                        "schema_version": p.get("schema_version"),
                    }
                )

        now_raw: Any = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
        if not isinstance(now_raw, datetime):
            raise ScenarioJournalError("SCENARIO_DB_CLOCK_INVALID")
        now = to_utc(now_raw)

        ctx = _compute_instrument_metrics(
            conn,
            ticker=item.ticker,
            class_code=item.class_code,
            now=now,
            include_docs_detail=False,
        )
        levels = _build_prices_and_stops(
            item, {"ref_price": ctx["ref_price"], "atr14_bps": ctx["metrics"]["atr14_bps"]}
        )
        bench = _compute_market_benchmarks(conn, now)
        ctx = _enrich_with_benchmark(ctx, bench)
        raw_metrics: dict[str, Any] = dict(ctx["metrics"])
        breadth = _compute_universe_breadth(conn, now)
        raw_metrics["breadth_pct_above_sma20"] = breadth["pct_above_sma20"]
        raw_metrics["breadth_tracked_count"] = breadth["tracked_count"]

        layers = _build_expert_layers(
            raw_metrics, str(bench["regime_bucket"]), breadth["pct_above_sma20"]
        )

        current_bars = _load_daily_bars(conn, str(ctx["instrument_uid"]), now, limit=60)
        corr_ctx = _compute_correlation_context(
            conn,
            now,
            current_uid=str(ctx["instrument_uid"]),
            current_ticker=str(ctx["ticker"]),
            current_bars=current_bars,
            action_code=item.action_code,
        )

        limit_q: Decimal = levels["limit_q"]
        stop_q: Decimal | None = levels["stop_q"]
        atr14: Decimal = Decimal(str(raw_metrics["atr14"]))
        sd_bps: Decimal = levels["sd_bps"]
        td_bps: Decimal | None = levels["td_bps"]

        ttl_bars: int | None = (
            (item.limit_ttl_bars if item.limit_ttl_bars is not None else min(3, item.horizon_bars))
            if item.action_code != "WATCH"
            else None
        )
        cancel_price: Decimal | None = stop_q if item.action_code != "WATCH" else None
        planned_rr = (
            (td_bps / sd_bps).quantize(Decimal("0.01"))
            if (td_bps is not None and sd_bps > 0)
            else None
        )
        stop_atr_mult = (
            (abs(limit_q - stop_q) / atr14).quantize(Decimal("0.01"))
            if (stop_q is not None and atr14 > 0)
            else None
        )

        pv_codes: list[str] = []
        pv_codes_ru: list[str] = []
        if (
            item.action_code in ("BUY", "SELL")
            and stop_q is not None
            and atr14 > 0
            and abs(limit_q - stop_q) < Decimal("0.8") * atr14
        ):
            pv_codes.append("STOP_INSIDE_NOISE_0_8_ATR")
            pv_codes_ru.append(
                f"Стоп на дистанции {stop_atr_mult}×ATR ближе порога 0,8×ATR ({_fmt_d(atr14 * Decimal('0.8'))} ₽) — стоп стоит внутри рыночного шума."
            )
        if planned_rr is not None and planned_rr < Decimal("1.2"):
            pv_codes.append("PLANNED_RR_BELOW_1_2")
            pv_codes_ru.append(
                f"Плановый R:R = {planned_rr} ниже порога дисциплины 1,2 — потенциальная цель не окупает риск до стопа."
            )

        sizing = _build_reference_sizing(item, levels, raw_metrics, round_trip_cost_bps)
        invalidation_ru = _default_invalidation_rule_ru(item, levels, ttl_bars)
        setup_kind = _default_setup_kind(item)

        occurred_at = now.astimezone(UTC)
        decision_id = str(uuid4())
        trace_id = f"scen-{decision_id.replace('-', '')[:24]}"
        author = (
            "kimi-analyst-week1" if item.author_kind == "KIMI_ANALYST" else "scenario-rubric-v2"
        )

        payload = api_dict(
            {
                "schema_version": SCHEMA_VERSION_V2,
                "decision_id": decision_id,
                "client_request_id": item.client_request_id,
                "author_kind": item.author_kind,
                "action_code": item.action_code,
                "ticker": ctx["ticker"],
                "class_code": ctx["class_code"],
                "instrument_uid": ctx["instrument_uid"],
                "bar_timeframe": "1d",
                "horizon_bars": item.horizon_bars,
                "recorded_at_utc": occurred_at,
                "data_asof_utc": ctx["data_asof_utc"],
                "last_session_date_used": ctx["last_session_date"],
                "price_basis": ctx["price_basis"],
                "ref_price": ctx["ref_price"],
                "entry_limit_price": limit_q,
                "entry_zone_low": levels["zl_q"],
                "entry_zone_high": levels["zh_q"],
                "entry_offset_bps": item.entry_offset_bps,
                "invalidation_price": stop_q,
                "target_price": levels["tgt_q"],
                "stop_distance_bps": sd_bps,
                "target_distance_bps": td_bps,
                "stop_rule_ru": levels["stop_rule_ru"],
                "target_rule_ru": levels["target_rule_ru"],
                "thesis_ru": item.thesis_ru,
                "for_reasons": list(item.for_reasons),
                "against_reasons": list(item.against_reasons),
                "noise_notes": list(item.noise_notes),
                "tags": list(item.tags),
                "setup_kind": setup_kind,
                "limit_ttl_bars": ttl_bars,
                "queue_buffer_bps": item.queue_buffer_bps,
                "cancel_before_entry_price": cancel_price,
                "invalidation_rule_ru": invalidation_ru,
                "planned_rr": planned_rr,
                "stop_atr_mult": stop_atr_mult,
                "process_violation": bool(pv_codes),
                "process_violation_codes": pv_codes,
                "process_violation_ru": pv_codes_ru,
                "reference_position_sizing": sizing,
                "risk_flags": list(corr_ctx["risk_flags"]),
                "risk_flags_ru": list(corr_ctx["risk_flags_ru"]),
                "correlation_context": corr_ctx,
                "regime_bucket": ctx["regime_bucket"],
                "market_regime": bench,
                "market_breadth": breadth,
                "context_layers": layers,
                "metrics": raw_metrics,
                "round_trip_cost_bps": round_trip_cost_bps,
                "cost_assumption_ru": COST_ASSUMPTION_RU,
                "execution_boundary_ru": EXECUTION_BOUNDARY_RU,
            }
        )

        entry_hash = append_audit_sqlalchemy(
            conn,
            event_type=SCENARIO_AUDIT_EVENT_TYPE,
            actor=author,
            trace_id=trace_id,
            payload=payload,
            occurred_at=occurred_at,
        )

    return {
        "status": "RECORDED",
        "decision_id": decision_id,
        "entry_hash": entry_hash,
        "recorded_at_utc": payload["recorded_at_utc"],
        "schema_version": SCHEMA_VERSION_V2,
        "ticker": ctx["ticker"],
        "action_code": item.action_code,
        "ref_price": payload["ref_price"],
        "entry_limit_price": payload["entry_limit_price"],
        "invalidation_price": payload["invalidation_price"],
        "target_price": payload["target_price"],
        "horizon_bars": item.horizon_bars,
        "limit_ttl_bars": ttl_bars,
        "setup_kind": setup_kind,
        "process_violation": bool(pv_codes),
        "process_violation_codes": pv_codes,
        "reference_lots": sizing["reference_lots"],
        "risk_flags": list(corr_ctx["risk_flags"]),
        "client_request_id": item.client_request_id,
    }


def generate_rubric_decisions(
    engine: Engine,
    *,
    tickers: Sequence[str],
    limit: int = 3,
    horizon_bars: int = 5,
    class_code: str = "TQBR",
) -> list[ScenarioDecisionInput]:
    if limit < 1 or limit > 50:
        raise ValueError("limit must be in [1, 50]")
    snap = build_context_snapshot(
        engine, tickers=tickers, class_code=class_code, include_doc_snippets=False
    )
    day_msk = datetime.now(UTC).astimezone(MSK).date().isoformat()

    candidates: list[tuple[tuple[Any, ...], ScenarioDecisionInput]] = []
    for raw_it in snap["tickers"]:
        it: dict[str, Any] = dict(raw_it)
        if not it.get("ok"):
            continue
        ticker = str(it["ticker"])
        ref = Decimal(str(it["ref_price"]))
        m = it["metrics"]
        sma20 = Decimal(str(m["sma20"])) if m.get("sma20") is not None else None
        sma50 = Decimal(str(m["sma50"])) if m.get("sma50") is not None else None
        rsi14 = Decimal(str(m["rsi14"])) if m.get("rsi14") is not None else None
        vr = Decimal(str(m["volume_ratio_20d"])) if m.get("volume_ratio_20d") is not None else None
        atr_bps = Decimal(str(m["atr14_bps"]))
        chg5 = Decimal(str(m["change_5d_bps"]))
        mcftr5 = (
            Decimal(str(m["mcftr_change_5d_bps"]))
            if m.get("mcftr_change_5d_bps") is not None
            else None
        )
        docs_g = int(m["docs_global_72h_count"])
        docs_t = int(m["docs_ticker_72h_count"])
        real_docs_t = int(m.get("real_docs_ticker_72h_count") or 0)
        synth_excl_t = int(m.get("synthetic_docs_excluded_ticker_count") or 0)
        regime_bucket = str(it.get("regime_bucket") or "REGIME_UNKNOWN")
        cl_raw = it.get("context_layers")
        cl: Mapping[str, Any] = cl_raw if isinstance(cl_raw, Mapping) else {}
        ens_raw = cl.get("ensemble_score")
        ens_score = Decimal(str(ens_raw)) if ens_raw is not None else None
        w_eff_raw = cl.get("weights_effective")
        w_eff: Mapping[str, Any] = w_eff_raw if isinstance(w_eff_raw, Mapping) else {}

        trend_ok = sma20 is not None and ref > sma20 and (sma50 is None or sma20 >= sma50)
        rsi_ok = rsi14 is not None and Decimal("40") <= rsi14 <= Decimal("65")
        vol_ok = vr is None or vr >= Decimal("0.9")
        mkt_ok = mcftr5 is None or mcftr5 > Decimal("-150")
        regime_ok = not regime_bucket.startswith("TREND_DOWN")
        ens_ok = ens_score is None or ens_score >= Decimal("0.15")
        ttl_bars = max(1, min(3, horizon_bars))

        for_reasons = [
            f"Цена {format(ref, 'f')} ₽ относительно SMA20 ({_fmt_d(sma20)} ₽): дистанция {_fmt_d(m['dist_to_sma20_bps'])} б.п.; SMA50 = {_fmt_d(sma50)} ₽.",
            f"RSI(14) = {_fmt_d(rsi14)}; отношение объёма последней сессии к среднему 20 дней = {_fmt_d(vr)}×.",
            f"Изменение цены за 5 баров: {_fmt_d(chg5)} б.п.; относительная сила к MCFTR за 5 баров: {_fmt_d(m.get('rs_vs_mcftr_5d_bps'))} б.п.; ATR14 ≈ {_fmt_d(atr_bps, '0.1')} б.п.",
            f"Балл согласия правил слоёв ensemble_score = {_fmt_d(ens_score, '0.000')} (НЕ вероятность, calibrated=false): веса слоёв после перераспределения — тренд {_fmt_d(w_eff.get('trend_structure'), '0.000')}, объём {_fmt_d(w_eff.get('volume_flow'), '0.000')}, режим/RS {_fmt_d(w_eff.get('market_regime_and_rs'), '0.000')}, импульс-кластер {_fmt_d(w_eff.get('momentum_cluster'), '0.000')}.",
        ]
        against_reasons: list[str] = []
        if not trend_ok:
            against_reasons.append(
                "Цена ниже SMA20 или краткосрочный тренд (SMA20 < SMA50) не подтверждён"
            )
        if not rsi_ok:
            against_reasons.append(
                f"RSI(14)={_fmt_d(rsi14)} вне рабочей зоны рубрики 40–65 (перекупленность или слабость)"
            )
        if not vol_ok:
            against_reasons.append(
                f"Объём последней сессии ниже 0.9× от среднего 20 дней ({_fmt_d(vr)}×) — движение без подтверждения ликвидности"
            )
        if not mkt_ok:
            against_reasons.append(
                f"Рыночный фон слабый: MCFTR за 5 баров {_fmt_d(mcftr5)} б.п. (хуже -150 б.п.)"
            )
        if not regime_ok:
            against_reasons.append(
                f"Рыночный режим MCFTR = {regime_bucket} (медвежий тренд индекса — рубрика не покупает против него)"
            )
        if not ens_ok:
            against_reasons.append(
                f"Балл согласия слоёв ensemble_score = {_fmt_d(ens_score, '0.000')} ниже порога допуска рубрики +0.15 (слои противоречат или против роста)"
            )
        if not against_reasons:
            against_reasons.append(
                "Рубрика механическая: не видит внутридневного стакана и смысла новостей; фильтр только по дневным OHLCV и режиму MCFTR."
            )

        noise_notes = [
            f"Документов в БД за 72 ч: всего {docs_g} (по тикеру {docs_t}, реальных не-тестовых по тикеру {real_docs_t}); исключено тестовых/операторских записей по тикеру: {synth_excl_t}.",
            "Новостной слой имеет score=null (тональность без проверенного классификатора не выдумывается), его вес перераспределён между ценовыми и объёмными слоями.",
        ]
        if real_docs_t == 0 and docs_t > 0:
            noise_notes.append(
                "Все свежие записи БД по тикеру за 72 ч оказались операторскими/офлайн-тестовыми — они не засчитаны как новостной катализатор."
            )
        elif docs_g > 50 and real_docs_t == 0:
            noise_notes.append(
                "Общий новостной поток активен, но конкретно по этому тикеру проверенных документов в базе нет — движение цены идёт без подтверждённого новостного драйвера в нашем корпусе."
            )

        is_buy = trend_ok and rsi_ok and vol_ok and mkt_ok and regime_ok and ens_ok
        if is_buy:
            action: Literal["BUY", "WATCH"] = "BUY"
            tags = ["Тренд + объём (рубрика)"]
            if vr is not None and vr >= Decimal("1.2"):
                tags.append("Всплеск объёма")
                setup_kind: Literal[
                    "TREND_PULLBACK", "VOLUME_BREAKOUT", "RETEST_SMA", "ABSTAIN_NOISE"
                ] = "VOLUME_BREAKOUT"
            else:
                tags.append("Объём в пределах нормы")
                setup_kind = "TREND_PULLBACK"
            thesis = (
                f"Детерминированная рубрика v2 (без LLM): закрытие {format(ref, 'f')} ₽ выше подтверждённой SMA20, "
                f"RSI={_fmt_d(rsi14)} в зоне 40–65, объём {_fmt_d(vr)}× от нормы 20 дней, режим MCFTR {regime_bucket} не медвежий, "
                f"балл согласия слоёв {_fmt_d(ens_score, '0.000')} ≥ +0.15. Лимит на откат (entry_offset 20 б.п. ниже закрытия), "
                f"TTL лимитки {ttl_bars} бара (неисполненный лимит снимается, а не висит вечно), стоп и цель по серверному ATR/RR."
            )
            sort_key = (0, -ens_score if ens_score is not None else Decimal("0"), ticker)
        else:
            action = "WATCH"
            setup_kind = "ABSTAIN_NOISE"
            if rsi14 is not None and rsi14 > Decimal("65"):
                tags = ["Перекупленность RSI — воздержание (рубрика)"]
            elif vr is not None and vr < Decimal("0.7"):
                tags = ["Слабый объём без подтверждения (рубрика)"]
            elif not regime_ok:
                tags = ["Медвежий режим MCFTR — воздержание (рубрика)"]
            elif not ens_ok:
                tags = ["Слои правил противоречат — шум (рубрика)"]
            elif docs_g >= 50 and real_docs_t <= 2:
                tags = ["Информационный шум без драйвера тикера (рубрика)"]
            else:
                tags = ["Нет трендового подтверждения — наблюдение (рубрика)"]
            thesis = (
                f"Детерминированная рубрика v2 (без LLM): решение ВОЗДЕРЖАТЬСЯ по {ticker}. "
                f"Условия входа (тренд SMA20/SMA50 + RSI 40–65 + объём >=0.9× + фон MCFTR + режим не TREND_DOWN + согласие слоёв >=0.15) выполнены не все: "
                + "; ".join(
                    a for a in against_reasons[:2] if not a.startswith("Рубрика механическая")
                )
                + ". Оцениваем фактическое движение цены за окно без открытия позиции."
            )
            sort_key = (1, -(vr if vr is not None else Decimal("0")), ticker)

        di = ScenarioDecisionInput(
            ticker=ticker,
            class_code=class_code,
            action_code=action,
            horizon_bars=horizon_bars,
            thesis_ru=thesis,
            for_reasons=for_reasons,
            against_reasons=against_reasons,
            noise_notes=noise_notes,
            tags=tags,
            entry_offset_bps=Decimal("20"),
            author_kind="DETERMINISTIC_RUBRIC",
            client_request_id=f"rubric:{day_msk}:{ticker}:{action}",
            setup_kind=setup_kind,
            limit_ttl_bars=ttl_bars,
        )
        candidates.append((sort_key, di))

    candidates.sort(key=lambda pair: pair[0])
    return [c[1] for c in candidates[:limit]]
