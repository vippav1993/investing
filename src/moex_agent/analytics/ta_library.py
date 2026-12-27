"""Pure Decimal technical-analysis library, confluence scoring (model 5.3) and conditional plans.

Methodology sources:
- User's 20-indicator library table: every indicator is computed and shown with its group and
  `role_in_ensemble` (`ensemble` for the 8-indicator compact set, `reference_only` for context so
  correlated groups are never presented as 20 independent confirming votes).
- Bundle MOEX_TA_AI_Agent_2026-12-27 methodology section 5.3 for independent Long / Short 0-100
  confluence scores (weights, penalties, vetoes, labels). Scores are NOT probabilities, Short scores
  are analytical references only (short trading is disabled in this contour), and an A/B label never
  becomes a trade without the R:R gate and an entry trigger.

All functions are pure (no network, no DB, no float money/price math) and linear O(n) in bar count.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Any

ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")
PRICE_Q = Decimal("0.0001")
PCT_Q = Decimal("0.01")
CENT = Decimal("0.01")

ENSEMBLE_INDICES = frozenset({1, 2, 4, 7, 12, 16, 19, 20})

INDICATOR_GROUPS_RU = {
    "trend": "Тренд",
    "oscillator": "Осцилляторы",
    "volume": "Объём и денежный поток",
    "volatility": "Волатильность и диапазон",
    "relative_strength": "Относительная сила",
    "market_breadth": "Ширина рынка",
}

VETO_LABELS_RU = {
    "LOW_LIQUIDITY": "Низкая ликвидность: среднедневной оборот ОС за 20 дней ниже 100 млн ₽ (или неизвестен)",
    "DIV_WINDOW_LONG": "Дивидендное окно лонга: до ex-даты не более 3 календарных дней (или ≤ 2 основных сессий)",
    "DIV_WINDOW_SHORT": "Дивидендное окно шорта: до ex-даты не более 7 календарных дней (обязанность возместить дивиденд)",
}


def _q(value: Decimal | None, quantum: Decimal = PRICE_Q) -> Decimal | None:
    if value is None:
        return None
    return value.quantize(quantum, rounding=ROUND_HALF_UP)


def _cap_first(text: str) -> str:
    return (text[0].upper() + text[1:]) if text else text


def _fmt(value: Decimal | None, places: str = "0.01", signed: bool = False) -> str:
    if value is None:
        return "н/д"
    q = value.quantize(Decimal(places), rounding=ROUND_HALF_UP)
    txt = format(q, "f")
    if signed and q > 0:
        txt = "+" + txt
    return txt


def _sma_series(values: Sequence[Decimal], window: int) -> list[Decimal | None]:
    out: list[Decimal | None] = [None] * len(values)
    acc = ZERO
    for i, v in enumerate(values):
        acc += v
        if i >= window:
            acc -= values[i - window]
        if i >= window - 1:
            out[i] = acc / Decimal(window)
    return out


def _ema_series(values: Sequence[Decimal], span: int) -> list[Decimal | None]:
    """EMA matching pandas ewm(span=span, adjust=False, min_periods=span) (seed = first value)."""
    out: list[Decimal | None] = [None] * len(values)
    if not values:
        return out
    alpha = Decimal("2") / Decimal(span + 1)
    prev = values[0]
    for i, v in enumerate(values):
        prev = v if i == 0 else alpha * v + (ONE - alpha) * prev
        if prev == 0:
            prev = ZERO
        if i >= span - 1:
            out[i] = prev
    return out


def _ema_from_optional(values: Sequence[Decimal | None], span: int) -> list[Decimal | None]:
    out: list[Decimal | None] = [None] * len(values)
    alpha = Decimal("2") / Decimal(span + 1)
    prev: Decimal | None = None
    count = 0
    for i, v in enumerate(values):
        if v is None:
            continue
        prev = v if prev is None else alpha * v + (ONE - alpha) * prev
        if prev == 0:
            prev = ZERO
        count += 1
        if count >= span:
            out[i] = prev
    return out


def _wilder_series(values: Sequence[Decimal | None], period: int) -> list[Decimal | None]:
    """Wilder RMA matching ewm(alpha=1/period, adjust=False, min_periods=period) skipping None inputs."""
    out: list[Decimal | None] = [None] * len(values)
    alpha = ONE / Decimal(period)
    prev: Decimal | None = None
    count = 0
    for i, v in enumerate(values):
        if v is None:
            continue
        prev = v if prev is None else alpha * v + (ONE - alpha) * prev
        if prev == 0:
            prev = ZERO
        count += 1
        if count >= period:
            out[i] = prev
    return out


def _rolling_sum(values: Sequence[Decimal], window: int) -> list[Decimal | None]:
    out: list[Decimal | None] = [None] * len(values)
    acc = ZERO
    for i, v in enumerate(values):
        acc += v
        if i >= window:
            acc -= values[i - window]
        if i >= window - 1:
            out[i] = acc
    return out


def _last(values: Sequence[Decimal | None]) -> Decimal | None:
    return values[-1] if values else None


def _pct_return(closes: Sequence[Decimal], bars: int) -> Decimal | None:
    if len(closes) <= bars or closes[-1 - bars] <= 0:
        return None
    return (closes[-1] / closes[-1 - bars] - ONE) * HUNDRED


def _pct_return_at(closes: Sequence[Decimal], idx: int, bars: int) -> Decimal | None:
    if idx < bars or idx >= len(closes) or closes[idx - bars] <= 0:
        return None
    return (closes[idx] / closes[idx - bars] - ONE) * HUNDRED


@dataclass(frozen=True)
class BenchmarkContext:
    available: bool
    close: Decimal | None = None
    sma50: Decimal | None = None
    plus_di: Decimal | None = None
    minus_di: Decimal | None = None
    ret5_pct: Decimal | None = None
    ret20_pct: Decimal | None = None
    ret60_pct: Decimal | None = None
    label_ru: str = "MCFTR (индекс полной доходности MOEX)"


@dataclass(frozen=True)
class DividendWindowInput:
    days_to_ex_cal: int | None = None
    main_sessions_to_ex: int | None = None
    already_ex: bool = False
    info_ru: str | None = None
    source_status_ru: str = "Активных записей о предстоящих дивидендах в БД нет"


@dataclass
class IndicatorSeries:
    n: int
    closes: tuple[Decimal, ...]
    highs: tuple[Decimal, ...]
    lows: tuple[Decimal, ...]
    opens: tuple[Decimal, ...]
    vols_adj: tuple[Decimal, ...]
    sma20: list[Decimal | None] = field(default_factory=list)
    sma50: list[Decimal | None] = field(default_factory=list)
    sma200: list[Decimal | None] = field(default_factory=list)
    ema20: list[Decimal | None] = field(default_factory=list)
    ema50: list[Decimal | None] = field(default_factory=list)
    macd: list[Decimal | None] = field(default_factory=list)
    macd_signal: list[Decimal | None] = field(default_factory=list)
    macd_hist: list[Decimal | None] = field(default_factory=list)
    rsi14: list[Decimal | None] = field(default_factory=list)
    rsi2: list[Decimal | None] = field(default_factory=list)
    atr14: list[Decimal | None] = field(default_factory=list)
    atr10: list[Decimal | None] = field(default_factory=list)
    plus_di: list[Decimal | None] = field(default_factory=list)
    minus_di: list[Decimal | None] = field(default_factory=list)
    adx14: list[Decimal | None] = field(default_factory=list)
    stoch_k: list[Decimal | None] = field(default_factory=list)
    stoch_d: list[Decimal | None] = field(default_factory=list)
    roc20: list[Decimal | None] = field(default_factory=list)
    roc60: list[Decimal | None] = field(default_factory=list)
    cci20: list[Decimal | None] = field(default_factory=list)
    mfi14: list[Decimal | None] = field(default_factory=list)
    obv: list[Decimal | None] = field(default_factory=list)
    cmf20: list[Decimal | None] = field(default_factory=list)
    rvol20: list[Decimal | None] = field(default_factory=list)
    bb_up: list[Decimal | None] = field(default_factory=list)
    bb_mid: list[Decimal | None] = field(default_factory=list)
    bb_low: list[Decimal | None] = field(default_factory=list)
    bb_width_pct: list[Decimal | None] = field(default_factory=list)
    bb_width_percentile: list[Decimal | None] = field(default_factory=list)
    kc_up: list[Decimal | None] = field(default_factory=list)
    kc_low: list[Decimal | None] = field(default_factory=list)
    squeeze_on: list[bool | None] = field(default_factory=list)
    supertrend_dir: list[int | None] = field(default_factory=list)
    supertrend_line: list[Decimal | None] = field(default_factory=list)
    psar: list[Decimal | None] = field(default_factory=list)
    psar_dir: list[int | None] = field(default_factory=list)
    tenkan: list[Decimal | None] = field(default_factory=list)
    kijun: list[Decimal | None] = field(default_factory=list)
    span_a: list[Decimal | None] = field(default_factory=list)
    span_b: list[Decimal | None] = field(default_factory=list)


def _compute_rsi(closes: Sequence[Decimal], period: int) -> list[Decimal | None]:
    if not closes:
        return []
    diffs: list[Decimal | None] = [None]
    gains: list[Decimal | None] = [None]
    losses: list[Decimal | None] = [None]
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        diffs.append(d)
        gains.append(d if d > 0 else ZERO)
        losses.append(-d if d < 0 else ZERO)
    ag = _wilder_series(gains, period)
    al = _wilder_series(losses, period)
    out: list[Decimal | None] = []
    for gain_avg, loss_avg in zip(ag, al, strict=True):
        if gain_avg is None or loss_avg is None:
            out.append(None)
        elif loss_avg == 0:
            out.append(HUNDRED if gain_avg > 0 else Decimal("50"))
        else:
            out.append(HUNDRED - HUNDRED / (ONE + gain_avg / loss_avg))
    return out


def _range_channel(values: Sequence[Decimal], window: int, is_max: bool) -> list[Decimal | None]:
    out: list[Decimal | None] = [None] * len(values)
    for i in range(window - 1, len(values)):
        seg = values[i - window + 1 : i + 1]
        out[i] = max(seg) if is_max else min(seg)
    return out


def _percentile_rank_window(
    series: Sequence[Decimal | None], idx: int, lookback: int
) -> Decimal | None:
    cur = series[idx]
    if cur is None:
        return None
    hist = [v for v in series[max(0, idx - lookback + 1) : idx + 1] if v is not None]
    if not hist:
        return None
    less = sum(1 for v in hist if v < cur)
    eq = sum(1 for v in hist if v == cur)
    return (Decimal(less) + Decimal("0.5") * Decimal(eq)) / Decimal(len(hist)) * HUNDRED


def build_indicator_series(
    opens: Sequence[Decimal],
    highs: Sequence[Decimal],
    lows: Sequence[Decimal],
    closes: Sequence[Decimal],
    vols: Sequence[Decimal],
) -> IndicatorSeries:
    n = len(closes)
    if not (len(opens) == len(highs) == len(lows) == len(vols) == n):
        raise ValueError("OHLCV sequences must have equal length")

    sma20 = _sma_series(closes, 20)
    sma50 = _sma_series(closes, 50)
    sma200 = _sma_series(closes, 200)
    ema20 = _ema_series(closes, 20)
    ema50 = _ema_series(closes, 50)
    ema12 = _ema_series(closes, 12)
    ema26 = _ema_series(closes, 26)
    macd: list[Decimal | None] = [
        (a - b) if (a is not None and b is not None) else None
        for a, b in zip(ema12, ema26, strict=True)
    ]
    macd_signal = _ema_from_optional(macd, 9)
    macd_hist: list[Decimal | None] = [
        (m - sig) if (m is not None and sig is not None) else None
        for m, sig in zip(macd, macd_signal, strict=True)
    ]
    rsi14 = _compute_rsi(closes, 14)
    rsi2 = _compute_rsi(closes, 2)

    tr: list[Decimal] = []
    pdm: list[Decimal | None] = [ZERO] if n else []
    mdm: list[Decimal | None] = [ZERO] if n else []
    for i in range(n):
        if i == 0:
            tr.append(highs[i] - lows[i])
            continue
        pc = closes[i - 1]
        tr.append(max(highs[i] - lows[i], abs(highs[i] - pc), abs(lows[i] - pc)))
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        pdm.append(up if (up > dn and up > 0) else ZERO)
        mdm.append(dn if (dn > up and dn > 0) else ZERO)

    atr14 = _wilder_series(tr, 14)
    atr10 = _wilder_series(tr, 10)
    s_pdm = _wilder_series(pdm, 14)
    s_mdm = _wilder_series(mdm, 14)
    plus_di: list[Decimal | None] = []
    minus_di: list[Decimal | None] = []
    dx: list[Decimal | None] = []
    for i in range(n):
        a = atr14[i]
        p = s_pdm[i]
        m = s_mdm[i]
        if a is not None and a > 0 and p is not None and m is not None:
            pdi_v = HUNDRED * p / a
            mdi_v = HUNDRED * m / a
            plus_di.append(pdi_v)
            minus_di.append(mdi_v)
            denom = pdi_v + mdi_v
            dx.append(HUNDRED * abs(pdi_v - mdi_v) / denom if denom > 0 else ZERO)
        else:
            plus_di.append(None)
            minus_di.append(None)
            dx.append(None)
    adx14 = _wilder_series(dx, 14)

    hh14 = _range_channel(highs, 14, True)
    ll14 = _range_channel(lows, 14, False)
    raw_k_opt: list[Decimal | None] = []
    prev_rk = Decimal("50")
    for i in range(n):
        hi_v, lo_v = hh14[i], ll14[i]
        if hi_v is None or lo_v is None:
            raw_k_opt.append(None)
            continue
        rk = (closes[i] - lo_v) / (hi_v - lo_v) * HUNDRED if hi_v > lo_v else prev_rk
        prev_rk = rk
        raw_k_opt.append(rk)
    stoch_k = _sma_series_opt(raw_k_opt, 3)
    stoch_d = _sma_series_opt(stoch_k, 3)

    roc20: list[Decimal | None] = [_pct_return_at(closes, i, 20) for i in range(n)]
    roc60: list[Decimal | None] = [_pct_return_at(closes, i, 60) for i in range(n)]

    tp: list[Decimal] = [(highs[i] + lows[i] + closes[i]) / Decimal("3") for i in range(n)]
    tp_ma = _sma_series(tp, 20)
    cci20: list[Decimal | None] = []
    for i in range(n):
        mean_v = tp_ma[i]
        if mean_v is None:
            cci20.append(None)
        else:
            seg_tp = tp[i - 19 : i + 1]
            md = sum((abs(x - mean_v) for x in seg_tp), ZERO) / Decimal("20")
            cci20.append((tp[i] - mean_v) / (Decimal("0.015") * md) if md > 0 else ZERO)

    rmf: list[Decimal] = [tp[i] * vols[i] for i in range(n)]
    pos_f: list[Decimal] = []
    neg_f: list[Decimal] = []
    for i in range(n):
        if i == 0 or tp[i] == tp[i - 1]:
            pos_f.append(ZERO)
            neg_f.append(ZERO)
        elif tp[i] > tp[i - 1]:
            pos_f.append(rmf[i])
            neg_f.append(ZERO)
        else:
            pos_f.append(ZERO)
            neg_f.append(rmf[i])
    ps = _rolling_sum(pos_f, 14)
    ns = _rolling_sum(neg_f, 14)
    mfi14: list[Decimal | None] = []
    for p_sum, n_sum in zip(ps, ns, strict=True):
        if p_sum is None or n_sum is None:
            mfi14.append(None)
        elif n_sum == 0:
            mfi14.append(HUNDRED if p_sum > 0 else Decimal("50"))
        else:
            mfi14.append(HUNDRED - HUNDRED / (ONE + p_sum / n_sum))

    mfv: list[Decimal] = []
    for i in range(n):
        hv, lv, cv = highs[i], lows[i], closes[i]
        mfm = ((cv - lv) - (hv - cv)) / (hv - lv) if hv > lv else ZERO
        mfv.append(mfm * vols[i])
    mfv_sum = _rolling_sum(mfv, 20)
    v_sum20 = _rolling_sum(list(vols), 20)
    rvol20: list[Decimal | None] = []
    obv: list[Decimal | None] = []
    cmf20: list[Decimal | None] = []
    obv_acc = ZERO
    for i in range(n):
        if i > 0:
            if closes[i] > closes[i - 1]:
                obv_acc += vols[i]
            elif closes[i] < closes[i - 1]:
                obv_acc -= vols[i]
        obv.append(obv_acc)
        vprev_mean: Decimal | None = None
        if i >= 20:
            vprev_mean = sum(vols[i - 20 : i], ZERO) / Decimal("20")
        rvol20.append(vols[i] / vprev_mean if (vprev_mean is not None and vprev_mean > 0) else None)
        ms = mfv_sum[i]
        vs = v_sum20[i]
        cmf20.append((ms / vs) if (ms is not None and vs is not None and vs > 0) else None)

    bb_up: list[Decimal | None] = []
    bb_low: list[Decimal | None] = []
    bb_width_pct: list[Decimal | None] = []
    for i in range(n):
        mid = sma20[i]
        if mid is None:
            bb_up.append(None)
            bb_low.append(None)
            bb_width_pct.append(None)
        else:
            seg_c = closes[i - 19 : i + 1]
            var = sum(((x - mid) * (x - mid) for x in seg_c), ZERO) / Decimal("20")
            sd = var.sqrt()
            up_v = mid + Decimal("2") * sd
            lo_v = mid - Decimal("2") * sd
            bb_up.append(up_v)
            bb_low.append(lo_v)
            bb_width_pct.append((HUNDRED * (up_v - lo_v) / mid) if mid > 0 else ZERO)
    bb_width_percentile: list[Decimal | None] = [None] * n
    for i in range(max(0, n - 300), n):
        bb_width_percentile[i] = _percentile_rank_window(bb_width_pct, i, 252)

    kc_up: list[Decimal | None] = []
    kc_low: list[Decimal | None] = []
    squeeze_on: list[bool | None] = []
    for i in range(n):
        e20 = ema20[i]
        a10 = atr10[i]
        if e20 is not None and a10 is not None:
            kc_hi = e20 + Decimal("1.5") * a10
            kc_lo = e20 - Decimal("1.5") * a10
            kc_up.append(kc_hi)
            kc_low.append(kc_lo)
            bu, bl = bb_up[i], bb_low[i]
            squeeze_on.append(
                bu < kc_hi and bl > kc_lo if (bu is not None and bl is not None) else None
            )
        else:
            kc_up.append(None)
            kc_low.append(None)
            squeeze_on.append(None)

    supertrend_dir: list[int | None] = [None] * n
    supertrend_line: list[Decimal | None] = [None] * n
    fub: list[Decimal | None] = [None] * n
    flb: list[Decimal | None] = [None] * n
    for i in range(n):
        a10 = atr10[i]
        if a10 is None:
            continue
        hl2 = (highs[i] + lows[i]) / Decimal("2")
        bub = hl2 + Decimal("3") * a10
        blb = hl2 - Decimal("3") * a10
        prev_ub = fub[i - 1] if i >= 1 else None
        prev_lb = flb[i - 1] if i >= 1 else None
        cur_ub = (
            bub
            if (prev_ub is None or prev_lb is None or closes[i - 1] > prev_ub)
            else min(bub, prev_ub)
        )
        cur_lb = blb if (prev_lb is None or closes[i - 1] < prev_lb) else max(blb, prev_lb)
        fub[i] = cur_ub
        flb[i] = cur_lb
        prev_dir = supertrend_dir[i - 1] if i >= 1 else None
        if closes[i] > cur_ub:
            d = 1
        elif closes[i] < cur_lb:
            d = -1
        elif prev_dir is not None:
            d = prev_dir
        else:
            d = 1 if closes[i] >= hl2 else -1
        supertrend_dir[i] = d
        supertrend_line[i] = cur_lb if d == 1 else cur_ub

    psar, psar_dir = _compute_psar(highs, lows, closes)

    hh9 = _range_channel(highs, 9, True)
    ll9 = _range_channel(lows, 9, False)
    hh26 = _range_channel(highs, 26, True)
    ll26 = _range_channel(lows, 26, False)
    hh52 = _range_channel(highs, 52, True)
    ll52 = _range_channel(lows, 52, False)
    tenkan: list[Decimal | None] = []
    kijun: list[Decimal | None] = []
    span_b_raw: list[Decimal | None] = []
    span_a: list[Decimal | None] = []
    span_b: list[Decimal | None] = []
    for i in range(n):
        h9, l9 = hh9[i], ll9[i]
        h26, l26 = hh26[i], ll26[i]
        h52, l52 = hh52[i], ll52[i]
        t_v = (h9 + l9) / Decimal("2") if (h9 is not None and l9 is not None) else None
        k_v = (h26 + l26) / Decimal("2") if (h26 is not None and l26 is not None) else None
        b_raw = (h52 + l52) / Decimal("2") if (h52 is not None and l52 is not None) else None
        tenkan.append(t_v)
        kijun.append(k_v)
        span_b_raw.append(b_raw)
    for i in range(n):
        if i >= 26:
            t26, k26 = tenkan[i - 26], kijun[i - 26]
            span_a.append(
                (t26 + k26) / Decimal("2") if (t26 is not None and k26 is not None) else None
            )
            span_b.append(span_b_raw[i - 26])
        else:
            span_a.append(None)
            span_b.append(None)

    return IndicatorSeries(
        n=n,
        opens=tuple(opens),
        highs=tuple(highs),
        lows=tuple(lows),
        closes=tuple(closes),
        vols_adj=tuple(vols),
        sma20=sma20,
        sma50=sma50,
        sma200=sma200,
        ema20=ema20,
        ema50=ema50,
        macd=macd,
        macd_signal=macd_signal,
        macd_hist=macd_hist,
        rsi14=rsi14,
        rsi2=rsi2,
        atr14=atr14,
        atr10=atr10,
        plus_di=plus_di,
        minus_di=minus_di,
        adx14=adx14,
        stoch_k=stoch_k,
        stoch_d=stoch_d,
        roc20=roc20,
        roc60=roc60,
        cci20=cci20,
        mfi14=mfi14,
        obv=obv,
        cmf20=cmf20,
        rvol20=rvol20,
        bb_up=bb_up,
        bb_mid=sma20,
        bb_low=bb_low,
        bb_width_pct=bb_width_pct,
        bb_width_percentile=bb_width_percentile,
        kc_up=kc_up,
        kc_low=kc_low,
        squeeze_on=squeeze_on,
        supertrend_dir=supertrend_dir,
        supertrend_line=supertrend_line,
        psar=psar,
        psar_dir=psar_dir,
        tenkan=tenkan,
        kijun=kijun,
        span_a=span_a,
        span_b=span_b,
    )


def _sma_series_opt(values: Sequence[Decimal | None], window: int) -> list[Decimal | None]:
    out: list[Decimal | None] = [None] * len(values)
    for i in range(window - 1, len(values)):
        seg = values[i - window + 1 : i + 1]
        if all(v is not None for v in seg):
            out[i] = sum((v for v in seg if v is not None), ZERO) / Decimal(window)
    return out


def _compute_psar(
    highs: Sequence[Decimal], lows: Sequence[Decimal], closes: Sequence[Decimal]
) -> tuple[list[Decimal | None], list[int | None]]:
    n = len(closes)
    sar_out: list[Decimal | None] = [None] * n
    dir_out: list[int | None] = [None] * n
    if n < 2:
        return sar_out, dir_out
    af0, af_step, af_max = Decimal("0.02"), Decimal("0.02"), Decimal("0.2")
    trend_up = closes[1] >= closes[0]
    sar = min(lows[0], lows[1]) if trend_up else max(highs[0], highs[1])
    ep = max(highs[0], highs[1]) if trend_up else min(lows[0], lows[1])
    af = af0
    sar_out[0] = sar
    dir_out[0] = 1 if trend_up else -1
    for i in range(1, n):
        sar = sar + af * (ep - sar)
        if trend_up:
            sar = min(sar, lows[i - 1])
            if i >= 2:
                sar = min(sar, lows[i - 2])
            if lows[i] < sar:
                trend_up = False
                sar = ep
                ep = lows[i]
                af = af0
            elif highs[i] > ep:
                ep = highs[i]
                af = min(af + af_step, af_max)
        else:
            sar = max(sar, highs[i - 1])
            if i >= 2:
                sar = max(sar, highs[i - 2])
            if highs[i] > sar:
                trend_up = True
                sar = ep
                ep = highs[i]
                af = af0
            elif lows[i] < ep:
                ep = lows[i]
                af = min(af + af_step, af_max)
        sar_out[i] = sar
        dir_out[i] = 1 if trend_up else -1
    return sar_out, dir_out


def structural_levels(
    highs: Sequence[Decimal],
    lows: Sequence[Decimal],
    atr14: Decimal | None,
    p_ref: Decimal,
    *,
    k: int = 3,
    window: int = 120,
    tol_atr: Decimal = Decimal("0.45"),
    min_dist_atr: Decimal = Decimal("0.25"),
) -> dict[str, Any]:
    """Swing pivots (k bars left/right, last 120 bars) clustered with 0.45 ATR tolerance.

    A pivot at index i is only knowable after bar i + k closes (no look-ahead on rightmost k bars).
    Clusters are compared against the running cluster mean; supports are centers strictly below
    p_ref - 0.25*ATR (descending, top 3) and resistances strictly above p_ref + 0.25*ATR (ascending, top 3).
    """
    n = len(highs)
    if n == 0 or atr14 is None or atr14 <= 0 or p_ref <= 0:
        return {
            "supports": [],
            "resistances": [],
            "supports_detail": [],
            "resistances_detail": [],
            "atr14": _q(atr14),
            "window_bars_used": n,
            "k": k,
            "note_ru": "Недостаточно данных ATR/баров для структурных уровней",
        }
    start = max(k, n - window)
    end = n - k
    pts: list[Decimal] = []
    for i in range(start, end):
        if i < 0:
            continue
        h_i = highs[i]
        l_i = lows[i]
        is_high = True
        is_low = True
        for j in range(i - k, i + k + 1):
            if highs[j] > h_i:
                is_high = False
            if lows[j] < l_i:
                is_low = False
        if is_high:
            pts.append(h_i)
        if is_low:
            pts.append(l_i)
    pts.sort()
    tol = tol_atr * atr14
    clusters: list[list[Decimal]] = []
    for p in pts:
        if not clusters:
            clusters.append([p])
            continue
        mean_c = sum(clusters[-1], ZERO) / Decimal(len(clusters[-1]))
        if abs(p - mean_c) > tol:
            clusters.append([p])
        else:
            clusters[-1].append(p)

    centers: list[tuple[Decimal, int]] = [
        (sum(c, ZERO) / Decimal(len(c)), len(c)) for c in clusters if c
    ]
    sups = sorted(
        [(c, cnt) for c, cnt in centers if c < p_ref - min_dist_atr * atr14],
        key=lambda x: x[0],
        reverse=True,
    )[:3]
    ress = sorted(
        [(c, cnt) for c, cnt in centers if c > p_ref + min_dist_atr * atr14],
        key=lambda x: x[0],
    )[:3]

    sup_levels = [_q(c) for c, _ in sups]
    res_levels = [_q(c) for c, _ in ress]
    sup_det = [
        {
            "level": _q(c),
            "touches": cnt,
            "dist_atr": _q((p_ref - c) / atr14, Decimal("0.01")),
        }
        for c, cnt in sups
    ]
    res_det = [
        {
            "level": _q(c),
            "touches": cnt,
            "dist_atr": _q((c - p_ref) / atr14, Decimal("0.01")),
        }
        for c, cnt in ress
    ]
    return {
        "supports": [x for x in sup_levels if x is not None],
        "resistances": [x for x in res_levels if x is not None],
        "supports_detail": sup_det,
        "resistances_detail": res_det,
        "atr14": _q(atr14),
        "window_bars_used": max(0, n - start),
        "k": k,
        "note_ru": None,
    }


def _build_stop_and_levels(
    *,
    side: str,
    entry_ref: Decimal,
    atr14: Decimal,
    supports_below: Sequence[Decimal],
    res_above: Sequence[Decimal],
) -> tuple[Decimal, Decimal, Decimal, Decimal, str, str, Decimal | None]:
    """Return (sl, tp1, tp2, rr_to_tp1, target_source, target_source_ru, rr_to_nearest_obstacle)."""
    if side == "LONG":
        s1 = supports_below[0] if supports_below else entry_ref - Decimal("2") * atr14
        stop_dist = max(
            Decimal("1.5") * atr14,
            min(Decimal("3") * atr14, (entry_ref - s1) + Decimal("0.3") * atr14),
        )
        sl = entry_ref - stop_dist
        risk = entry_ref - sl
        nearest_r = res_above[0] if res_above else None
        rr_near = (nearest_r - entry_ref) / risk if nearest_r is not None and risk > 0 else None
        tp1_struct = next(
            (r for r in res_above if risk > 0 and (r - entry_ref) / risk >= Decimal("1.5")),
            None,
        )
        if tp1_struct is not None:
            tp1 = tp1_struct
            src = "STRUCTURE"
            src_ru = "первое структурное сопротивление с R:R ≥ 1,5"
        else:
            tp1 = entry_ref + Decimal("2") * risk
            src = "CALC_2R"
            src_ru = "расчётная цель 2R (структурное сопротивление ближе, чем 1,5R)"
        tp2_struct = next((r for r in res_above if r > tp1), None)
        tp2 = tp2_struct if tp2_struct is not None else entry_ref + Decimal("3") * risk
    else:
        r1 = res_above[0] if res_above else entry_ref + Decimal("2") * atr14
        stop_dist = max(
            Decimal("1.5") * atr14,
            min(Decimal("3") * atr14, (r1 - entry_ref) + Decimal("0.3") * atr14),
        )
        sl = entry_ref + stop_dist
        risk = sl - entry_ref
        nearest_s = supports_below[0] if supports_below else None
        rr_near = (entry_ref - nearest_s) / risk if nearest_s is not None and risk > 0 else None
        tp1_struct = next(
            (s for s in supports_below if risk > 0 and (entry_ref - s) / risk >= Decimal("1.5")),
            None,
        )
        if tp1_struct is not None:
            tp1 = tp1_struct
            src = "STRUCTURE"
            src_ru = "первая поддержка ниже цены с R:R ≥ 1,5"
        else:
            tp1 = entry_ref - Decimal("2") * risk
            src = "CALC_2R"
            src_ru = "расчётная цель 2R вниз (поддержка с R:R ≥ 1,5 от этой цены не найдена)"
        tp2_struct = next((s for s in supports_below if s < tp1), None)
        tp2 = tp2_struct if tp2_struct is not None else entry_ref - Decimal("3") * risk
    rr_tp1 = abs(tp1 - entry_ref) / risk if risk > 0 else ZERO
    return sl, tp1, tp2, rr_tp1, src, src_ru, rr_near


def build_trade_plan(
    *,
    side: str,
    entry_ref: Decimal,
    atr14: Decimal | None,
    supports: Sequence[Decimal],
    resistances: Sequence[Decimal],
    lot_size: int = 1,
    equity_rub: Decimal = Decimal("1000000"),
    risk_pct: Decimal = Decimal("0.5"),
    max_pos_pct: Decimal = Decimal("15"),
    side_veto_flags: Sequence[str] = (),
    entry_mode_ru: str = "от цены последнего закрытия",
) -> dict[str, Any]:
    """Conditional plan with structural 1.5-3.0 ATR stop, honest R:R gate and lot sizing."""
    side_u = side.upper()
    is_short = side_u == "SHORT"
    lot = max(1, int(lot_size))
    base: dict[str, Any] = {
        "side": side_u,
        "entry_mode_ru": entry_mode_ru,
        "entry_ref": _q(entry_ref) if entry_ref > 0 else None,
        "stop_loss": None,
        "tp1": None,
        "tp2": None,
        "rr_to_tp1": None,
        "rr_to_nearest_obstacle": None,
        "stop_distance_atr": None,
        "target_source": None,
        "target_source_ru": None,
        "decision": "NO_TRADE",
        "decision_label_ru": "NO_TRADE",
        "reason_ru": None,
        "lot_size": lot,
        "position_lots": 0,
        "position_shares": 0,
        "notional_rub": Decimal("0.00"),
        "risk_budget_rub": _q(equity_rub * risk_pct / HUNDRED, CENT) or ZERO,
        "effective_risk_rub": Decimal("0.00"),
        "effective_risk_pct_equity": Decimal("0.000"),
        "equity_ref_rub": _q(equity_rub, CENT) or equity_rub,
        "risk_pct_ref": risk_pct,
        "max_pos_notional_pct_ref": max_pos_pct,
        "veto_flags": list(side_veto_flags),
        "is_conditional_not_market_order": True,
        "short_trading_enabled_in_contour": not is_short,
        "contour_note_ru": (
            "Короткие продажи в нашем контуре запрещены (SHORT_DISABLED): план SHORT — только эталон риска снижения, ордер не выставляется."
            if is_short
            else "План Long информационный: решения в Decision Track принимает Kimi, ордера автоматически не выставляются."
        ),
    }
    if entry_ref <= 0 or atr14 is None or atr14 <= 0:
        base["reason_ru"] = (
            "Недостаточно корректной истории ATR(14) или цены для расчёта стопа и R:R"
        )
        return base

    res_above = sorted([r for r in resistances if r > entry_ref])
    sup_below = sorted([s for s in supports if s < entry_ref], reverse=True)
    sl, tp1, tp2, rr_tp1, src, src_ru, rr_near = _build_stop_and_levels(
        side="SHORT" if is_short else "LONG",
        entry_ref=entry_ref,
        atr14=atr14,
        supports_below=sup_below,
        res_above=res_above,
    )

    base["stop_loss"] = _q(sl)
    base["tp1"] = _q(tp1) if tp1 > 0 else _q(entry_ref * Decimal("0.5"))
    base["tp2"] = _q(tp2) if tp2 > 0 else _q(entry_ref * Decimal("0.25"))
    base["rr_to_tp1"] = _q(rr_tp1, PCT_Q)
    base["rr_to_nearest_obstacle"] = _q(rr_near, PCT_Q) if rr_near is not None else None
    base["stop_distance_atr"] = _q(abs(entry_ref - sl) / atr14, PCT_Q)
    base["target_source"] = src
    base["target_source_ru"] = src_ru

    risk_per_share = abs(entry_ref - sl)
    risk_budget = equity_rub * risk_pct / HUNDRED
    lots_by_risk = int(
        (risk_budget / (risk_per_share * Decimal(lot))).to_integral_value(rounding=ROUND_FLOOR)
    )
    notional_cap = equity_rub * max_pos_pct / HUNDRED
    lots_by_notional = int(
        (notional_cap / (entry_ref * Decimal(lot))).to_integral_value(rounding=ROUND_FLOOR)
    )
    lots = max(0, min(lots_by_risk, lots_by_notional))
    shares = lots * lot
    eff_risk = Decimal(shares) * risk_per_share
    base["position_lots"] = lots
    base["position_shares"] = shares
    base["notional_rub"] = _q(Decimal(shares) * entry_ref, CENT) or ZERO
    base["effective_risk_rub"] = _q(eff_risk, CENT) or ZERO
    if equity_rub > 0:
        base["effective_risk_pct_equity"] = (
            _q(eff_risk / equity_rub * HUNDRED, Decimal("0.001")) or ZERO
        )

    side_short = side_u
    vetoes = list(dict.fromkeys(side_veto_flags))
    base["veto_flags"] = vetoes
    if vetoes:
        labels = ", ".join(VETO_LABELS_RU.get(v, v) for v in vetoes)
        base["decision"] = "NO_TRADE"
        base["decision_label_ru"] = "NO_TRADE (вето)"
        base["position_lots"] = 0
        base["position_shares"] = 0
        base["notional_rub"] = Decimal("0.00")
        base["effective_risk_rub"] = Decimal("0.00")
        base["effective_risk_pct_equity"] = Decimal("0.000")
        base["reason_ru"] = f"Активное вето: {labels}"
    elif tp1 <= 0:
        base["decision"] = "WATCH"
        base["decision_label_ru"] = "WATCH (проверка уровня)"
        base["reason_ru"] = (
            "Расчётная цель вышла некорректной (≤ 0) — план требует пересмотра входа и стопа"
        )
    elif rr_near is not None and rr_near < Decimal("1.5"):
        base["decision"] = "WATCH"
        base["decision_label_ru"] = "WATCH (R:R < 1,5)"
        base["reason_ru"] = (
            f"{_cap_first(entry_mode_ru)}: до ближайшего реального препятствия R:R = {_fmt(rr_near)} < 1,5 — "
            "ждать отката/ретеста к выгодной цене, а не входить «вдогонку»"
        )
    else:
        base["decision"] = side_short
        base["decision_label_ru"] = (
            f"{side_short} — условный план (только по триггеру, не рыночным ордером)"
        )
        base["reason_ru"] = (
            f"{_cap_first(entry_mode_ru)}: структурный стоп в коридоре 1,5–3,0 ATR, "
            f"R:R к цели TP1 = {_fmt(rr_tp1)} ≥ 1,5; размер ограничен риском и потолком номинала. "
            "Вход только после подтверждающего триггера."
        )
    return base


def _score_label(score: int, other: int, side_vetoes: Sequence[str]) -> str:
    if side_vetoes:
        return "NO_TRADE (вето)"
    diff = score - other
    if score >= 78 and diff >= 10:
        return "A: сильный сетап"
    if score >= 65 and diff >= 8:
        return "B: рабочий сетап / условный вход"
    if score >= 50:
        return "WATCH: наблюдение, ждать триггер"
    return "Нет преимущества"


def score_confluence(inp: ConfluenceInputs) -> dict[str, Any]:
    """Model 5.3 independent Long and Short confluence scores (0-100, integer weights)."""
    notes: list[str] = []
    c = inp.close
    atr = inp.atr14 if (inp.atr14 is not None and inp.atr14 > 0) else None

    t_long = 0
    t_short = 0
    if c is not None and inp.sma20 is not None:
        t_long += 6 if c > inp.sma20 else 0
        t_short += 6 if c < inp.sma20 else 0
    if inp.sma20 is not None and inp.sma50 is not None:
        t_long += 6 if inp.sma20 > inp.sma50 else 0
        t_short += 6 if inp.sma20 < inp.sma50 else 0
    if c is not None and inp.sma200 is not None:
        t_long += 6 if c > inp.sma200 else 0
        t_short += 6 if c < inp.sma200 else 0
    if inp.sma50 is not None and inp.sma50_10d_ago is not None:
        t_long += 6 if inp.sma50 > inp.sma50_10d_ago else 0
        t_short += 6 if inp.sma50 < inp.sma50_10d_ago else 0
    if inp.supertrend_dir is not None:
        t_long += 6 if inp.supertrend_dir == 1 else 0
        t_short += 6 if inp.supertrend_dir == -1 else 0

    m_long = 0
    m_short = 0
    if inp.macd_hist is not None:
        if inp.macd_hist > 0:
            if inp.macd_hist_prev is not None and inp.macd_hist >= inp.macd_hist_prev:
                m_long += 5
            else:
                m_long += 3
        if inp.macd_hist < 0:
            if inp.macd_hist_prev is not None and inp.macd_hist <= inp.macd_hist_prev:
                m_short += 5
            else:
                m_short += 3
    if inp.rsi14 is not None:
        r = inp.rsi14
        if Decimal("48") <= r <= Decimal("68"):
            m_long += 5
        elif Decimal("40") <= r < Decimal("48") or Decimal("68") < r <= Decimal("74"):
            m_long += 3
        if Decimal("32") <= r <= Decimal("52"):
            m_short += 5
        elif Decimal("26") <= r < Decimal("32") or Decimal("52") < r <= Decimal("60"):
            m_short += 3
    if inp.stoch_k is not None and inp.stoch_d is not None:
        if inp.stoch_k > inp.stoch_d and inp.stoch_k < 85:
            m_long += 5
        if inp.stoch_k < inp.stoch_d and inp.stoch_k > 15:
            m_short += 5
    if inp.plus_di is not None and inp.minus_di is not None:
        if inp.plus_di > inp.minus_di:
            m_long += 5 if (inp.adx14 is not None and inp.adx14 >= 20) else 2
        if inp.minus_di > inp.plus_di:
            m_short += 5 if (inp.adx14 is not None and inp.adx14 >= 20) else 2

    loc_long = 0
    loc_short = 0
    stop_l: Decimal | None = None
    stop_s: Decimal | None = None
    rr_r1: Decimal | None = None
    rr_s1: Decimal | None = None
    ext_l: Decimal | None = None
    ext_s: Decimal | None = None
    if c is not None and atr is not None:
        s1_real = inp.supports[0] if inp.supports else None
        r1_real = inp.resistances[0] if inp.resistances else None
        s1_fb = s1_real if s1_real is not None else c - Decimal("2") * atr
        r1_fb = r1_real if r1_real is not None else c + Decimal("2") * atr
        stop_l = max(
            Decimal("1.5") * atr, min(Decimal("3") * atr, (c - s1_fb) + Decimal("0.3") * atr)
        )
        stop_s = max(
            Decimal("1.5") * atr, min(Decimal("3") * atr, (r1_fb - c) + Decimal("0.3") * atr)
        )

        if s1_real is not None and (c - s1_real) <= Decimal("1.2") * atr:
            loc_long += 7
        elif inp.sma20 is not None and ZERO <= (c - inp.sma20) <= Decimal("1.5") * atr:
            loc_long += 3

        if r1_real is not None and stop_l > 0:
            rr_r1 = (r1_real - c) / stop_l if r1_real > c else ZERO
            if rr_r1 >= Decimal("2"):
                loc_long += 7
            elif rr_r1 >= Decimal("1.3"):
                loc_long += 4
        elif r1_real is None:
            loc_long += 7
            notes.append(
                "Лонг-блок локации: выше всех сопротивлений свингов за 120 баров (открытое пространство) — +7."
            )

        if atr is not None and inp.sma20 is not None:
            ext_l = (c - inp.sma20) / atr
            if ZERO <= ext_l <= Decimal("2.2"):
                loc_long += 6

        if r1_real is not None and (r1_real - c) <= Decimal("1.2") * atr:
            loc_short += 7
        elif inp.sma20 is not None and Decimal("-1.5") * atr <= (c - inp.sma20) <= ZERO:
            loc_short += 3

        if s1_real is not None and stop_s > 0:
            rr_s1 = (c - s1_real) / stop_s if s1_real < c else ZERO
            if rr_s1 >= Decimal("2"):
                loc_short += 7
            elif rr_s1 >= Decimal("1.3"):
                loc_short += 4
        elif s1_real is None:
            loc_short += 7
            notes.append(
                "Шорт-блок локации: ниже всех поддержек свингов за 120 баров (открытое пространство вниз) — +7."
            )

        if atr is not None and inp.sma20 is not None:
            ext_s = (inp.sma20 - c) / atr
            if ZERO <= ext_s <= Decimal("2.2"):
                loc_short += 6
    else:
        notes.append(
            "Блок локации: ATR(14) или цена недоступны — 0 баллов блока (без выдуманного стопа)."
        )

    v_long = 0
    v_short = 0
    if inp.cmf20 is not None:
        if inp.cmf20 > Decimal("0.05"):
            v_long += 5
        elif inp.cmf20 > 0:
            v_long += 3
        if inp.cmf20 < Decimal("-0.05"):
            v_short += 5
        elif inp.cmf20 < 0:
            v_short += 3
    if inp.obv_chg10_norm is not None:
        if inp.obv_chg10_norm > Decimal("0.05"):
            v_long += 5
        if inp.obv_chg10_norm < Decimal("-0.05"):
            v_short += 5
    if inp.rvol20 is not None:
        up_day = c is not None and inp.prev_close is not None and c > inp.prev_close
        dn_day = c is not None and inp.prev_close is not None and c < inp.prev_close
        if inp.rvol20 >= Decimal("1.3") and up_day:
            v_long += 5
        elif inp.rvol20 >= Decimal("0.9"):
            v_long += 3
        if inp.rvol20 >= Decimal("1.3") and dn_day:
            v_short += 5
        elif inp.rvol20 >= Decimal("0.9"):
            v_short += 3

    mk_long = 0
    mk_short = 0
    market_missing = True
    if (
        inp.market_close is not None
        and inp.market_sma50 is not None
        and inp.market_sma50 > 0
        and inp.market_plus_di is not None
        and inp.market_minus_di is not None
    ):
        market_missing = False
        mc, ms = inp.market_close, inp.market_sma50
        if mc > ms and inp.market_plus_di > inp.market_minus_di:
            mk_long += 6
        elif abs(mc / ms - ONE) * HUNDRED < Decimal("3"):
            mk_long += 2
        if mc < ms and inp.market_minus_di > inp.market_plus_di:
            mk_short += 6
        elif abs(mc / ms - ONE) * HUNDRED < Decimal("3"):
            mk_short += 2
    else:
        mk_long += 2
        mk_short += 2
        notes.append(
            "Рыночный контекст (MCFTR) неполон — начислен нейтральный +2 вместо угадывания режима рынка."
        )

    if inp.rs20_pp is not None:
        rs = inp.rs20_pp
        if rs > 0:
            mk_long += 5
        elif rs > Decimal("-2"):
            mk_long += 1
        if rs < 0:
            mk_short += 5
        elif rs < 2:
            mk_short += 1

    h1_pts_long = 2
    h1_pts_short = 2
    if inp.h1_rsi14 is not None and inp.h1_close is not None and inp.h1_ema20 is not None:
        h1_pts_long = (
            4
            if (inp.h1_rsi14 > 50 and inp.h1_close > inp.h1_ema20)
            else (1 if inp.h1_rsi14 < 45 else 0)
        )
        h1_pts_short = (
            4
            if (inp.h1_rsi14 < 50 and inp.h1_close < inp.h1_ema20)
            else (1 if inp.h1_rsi14 > 55 else 0)
        )
        mk_long += h1_pts_long
        mk_short += h1_pts_short
    else:
        mk_long += 2
        mk_short += 2
        notes.append(
            "Таймфрейм H1 в сканере не загружается — фиксированные +2 по правилу автора при отсутствии H1."
        )

    adv = inp.adv_turnover_20d_mln
    low_liq = adv is None or adv < Decimal("100")
    long_div_veto = bool(
        not inp.div_already_ex
        and inp.div_days_to_ex_cal is not None
        and (
            inp.div_days_to_ex_cal <= 3
            or (inp.div_main_sessions_to_ex is not None and inp.div_main_sessions_to_ex <= 2)
        )
    )
    short_div_veto = bool(
        not inp.div_already_ex
        and inp.div_days_to_ex_cal is not None
        and inp.div_days_to_ex_cal <= 7
    )

    long_vetoes: list[str] = []
    short_vetoes: list[str] = []
    if low_liq:
        long_vetoes.append("LOW_LIQUIDITY")
        short_vetoes.append("LOW_LIQUIDITY")
    if long_div_veto:
        long_vetoes.append("DIV_WINDOW_LONG")
    if short_div_veto:
        short_vetoes.append("DIV_WINDOW_SHORT")

    pen_long_list: list[dict[str, Any]] = []
    pen_short_list: list[dict[str, Any]] = []

    if inp.spread_bps is not None and inp.spread_bps > 60:
        pen_long_list.append(
            {
                "code": "WIDE_SPREAD",
                "points": -8,
                "reason_ru": f"Спред {_fmt(inp.spread_bps, '0.1')} б.п. > 60 б.п.",
            }
        )
        pen_short_list.append(
            {
                "code": "WIDE_SPREAD",
                "points": -8,
                "reason_ru": f"Спред {_fmt(inp.spread_bps, '0.1')} б.п. > 60 б.п.",
            }
        )
    else:
        notes.append(
            "Стакан/спред в сканере не запрашивается — штраф за спред > 60 б.п. не применялся."
        )

    ret20 = inp.ret20_pct
    if ext_l is not None and (
        ext_l > Decimal("3.0") or (ret20 is not None and ret20 > Decimal("20"))
    ):
        pen_long_list.append(
            {
                "code": "OVEREXTENDED_LONG",
                "points": -7,
                "reason_ru": f"Перерастянутость лонга: отклонение от SMA20 {_fmt(ext_l, '0.01')} ATR или доходность 20д {_fmt(ret20)}%",
            }
        )
    if ext_s is not None and (
        ext_s > Decimal("2.6") or (ret20 is not None and ret20 < Decimal("-16"))
    ):
        pen_short_list.append(
            {
                "code": "OVEREXTENDED_SHORT",
                "points": -9,
                "reason_ru": f"Перерастянутость шорта вдогонку: отклонение {_fmt(ext_s, '0.01')} ATR или доходность 20д {_fmt(ret20)}%",
            }
        )
    if inp.rsi14 is not None and ext_l is not None and inp.rsi14 > 78 and ext_l > Decimal("2.5"):
        pen_long_list.append(
            {
                "code": "EXTREME_RSI_STRETCH_LONG",
                "points": -8,
                "reason_ru": "RSI14 > 78 одновременно с растяжением цены над SMA20 > 2,5 ATR",
            }
        )
    if inp.rsi14 is not None and ext_s is not None and inp.rsi14 < 22 and ext_s > Decimal("2.5"):
        pen_short_list.append(
            {
                "code": "EXTREME_RSI_STRETCH_SHORT",
                "points": -8,
                "reason_ru": "RSI14 < 22 одновременно с перепроданностью под SMA20 > 2,5 ATR",
            }
        )
    if long_div_veto:
        pen_long_list.append(
            {
                "code": "DIV_WINDOW_PENALTY_LONG",
                "points": -10,
                "reason_ru": "Попадание в дивидендное окно лонга (штраф §5.3)",
            }
        )
    if short_div_veto:
        pen_short_list.append(
            {
                "code": "DIV_WINDOW_PENALTY_SHORT",
                "points": -10,
                "reason_ru": "Попадание в дивидендное окно шорта (штраф §5.3)",
            }
        )
    if adv is not None and Decimal("100") <= adv <= Decimal("200"):
        msg = f"Средний оборот ОС за 20 дней {_fmt(adv, '0.1')} млн ₽ в полосе 100–200 млн ₽"
        pen_long_list.append({"code": "THIN_TURNOVER_100_200M", "points": -10, "reason_ru": msg})
        pen_short_list.append({"code": "THIN_TURNOVER_100_200M", "points": -10, "reason_ru": msg})
    if low_liq:
        notes.append(
            "Вето ликвидности LOW_LIQUIDITY: среднедневной оборот основной сессии < 100 млн ₽ "
            "(или неизвестен) — итоговые баллы ограничены сверху 45 и метка NO_TRADE (вето)."
        )

    pen_l = -sum(int(p["points"]) for p in pen_long_list)
    pen_s = -sum(int(p["points"]) for p in pen_short_list)
    raw_l = max(0, min(100, t_long + m_long + loc_long + v_long + mk_long - pen_l))
    raw_s = max(0, min(100, t_short + m_short + loc_short + v_short + mk_short - pen_s))
    capped_l = min(raw_l, 45) if long_vetoes else raw_l
    capped_s = min(raw_s, 45) if short_vetoes else raw_s
    score_l = int(Decimal(capped_l).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    score_s = int(Decimal(capped_s).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    news_check = bool(
        c is not None
        and inp.prev_close is not None
        and atr is not None
        and atr > 0
        and abs(c - inp.prev_close) > Decimal("2") * atr
    )
    if inp.div_already_ex:
        notes.append(
            "Ближайшая известная первая ex-сессия уже прошла (already_ex = True) — нового дивидендного вето от неё нет."
        )
    notes.append("RS в блоке 5 считается по " + inp.rs_basis_ru + ".")

    union_vetoes = list(dict.fromkeys(long_vetoes + short_vetoes))
    return {
        "long_score": score_l,
        "short_score": score_s,
        "label_long_ru": _score_label(score_l, score_s, long_vetoes),
        "label_short_ru": _score_label(score_s, score_l, short_vetoes),
        "long_veto_flags": long_vetoes,
        "short_veto_flags": short_vetoes,
        "veto_flags": union_vetoes,
        "veto_labels_ru": [VETO_LABELS_RU.get(v, v) for v in union_vetoes],
        "blocks_long": {
            "trend": t_long,
            "momentum": m_long,
            "location": loc_long,
            "volume": v_long,
            "market_sector_h1": mk_long,
        },
        "blocks_short": {
            "trend": t_short,
            "momentum": m_short,
            "location": loc_short,
            "volume": v_short,
            "market_sector_h1": mk_short,
        },
        "penalty_long_points": pen_l,
        "penalty_short_points": pen_s,
        "penalties_long": pen_long_list,
        "penalties_short": pen_short_list,
        "h1_points_long": h1_pts_long,
        "h1_points_short": h1_pts_short,
        "market_context_missing_neutral_fill": market_missing,
        "rs20_pp_used": _q(inp.rs20_pp, PCT_Q) if inp.rs20_pp is not None else None,
        "rr_to_r1_at_close": _q(rr_r1, PCT_Q) if rr_r1 is not None else None,
        "rr_to_s1_at_close": _q(rr_s1, PCT_Q) if rr_s1 is not None else None,
        "ext_l_atr": _q(ext_l, Decimal("0.01")) if ext_l is not None else None,
        "ext_s_atr": _q(ext_s, Decimal("0.01")) if ext_s is not None else None,
        "news_context_check": news_check,
        "score_is_probability": False,
        "notes_ru": notes,
    }


@dataclass(frozen=True)
class ConfluenceInputs:
    close: Decimal | None
    prev_close: Decimal | None = None
    sma20: Decimal | None = None
    sma50: Decimal | None = None
    sma200: Decimal | None = None
    sma50_10d_ago: Decimal | None = None
    supertrend_dir: int | None = None
    macd_hist: Decimal | None = None
    macd_hist_prev: Decimal | None = None
    rsi14: Decimal | None = None
    stoch_k: Decimal | None = None
    stoch_d: Decimal | None = None
    plus_di: Decimal | None = None
    minus_di: Decimal | None = None
    adx14: Decimal | None = None
    atr14: Decimal | None = None
    ret20_pct: Decimal | None = None
    supports: tuple[Decimal, ...] = ()
    resistances: tuple[Decimal, ...] = ()
    cmf20: Decimal | None = None
    obv_chg10_norm: Decimal | None = None
    rvol20: Decimal | None = None
    adv_turnover_20d_mln: Decimal | None = None
    market_close: Decimal | None = None
    market_sma50: Decimal | None = None
    market_plus_di: Decimal | None = None
    market_minus_di: Decimal | None = None
    rs20_pp: Decimal | None = None
    rs_basis_ru: str = (
        "относительной силе самой бумаги к MCFTR за 20 сессий (секторные индексы в БД не загружены)"
    )
    h1_rsi14: Decimal | None = None
    h1_close: Decimal | None = None
    h1_ema20: Decimal | None = None
    spread_bps: Decimal | None = None
    div_days_to_ex_cal: int | None = None
    div_main_sessions_to_ex: int | None = None
    div_already_ex: bool = False


def build_benchmark_context(
    closes: Sequence[Decimal], highs: Sequence[Decimal], lows: Sequence[Decimal]
) -> BenchmarkContext:
    if len(closes) < 50:
        return BenchmarkContext(available=False, close=closes[-1] if closes else None)
    s = build_indicator_series(closes, highs, lows, closes, [ONE] * len(closes))
    return BenchmarkContext(
        available=True,
        close=closes[-1],
        sma50=_last(s.sma50),
        plus_di=_last(s.plus_di),
        minus_di=_last(s.minus_di),
        ret5_pct=_pct_return(closes, 5),
        ret20_pct=_pct_return(closes, 20),
        ret60_pct=_pct_return(closes, 60),
    )


def _card(
    idx: int,
    key: str,
    name_ru: str,
    group: str,
    ensemble_reason_ru: str,
    ref_reason_ru: str,
    *,
    available: bool,
    value_text_ru: str,
    signal_ru: str,
    signal_tone: str,
    interpretation_ru: str,
    metrics: Mapping[str, Any],
) -> dict[str, Any]:
    is_ens = idx in ENSEMBLE_INDICES
    return {
        "index": idx,
        "key": key,
        "name_ru": name_ru,
        "group": group,
        "group_ru": INDICATOR_GROUPS_RU[group],
        "role_in_ensemble": "ensemble" if is_ens else "reference_only",
        "role_label_ru": "В компактной сборке" if is_ens else "Справочно (группа уже представлена)",
        "role_reason_ru": ensemble_reason_ru if is_ens else ref_reason_ru,
        "available": available,
        "value_text_ru": value_text_ru,
        "signal_ru": signal_ru if available else "Недостаточно истории",
        "signal_tone": signal_tone if available else "flat",
        "interpretation_ru": interpretation_ru,
        "metrics": dict(metrics),
    }


_REF_REASON = {
    3: "Справочно: моментум/тренд в сборке уже представлены EMA20/50 (№2) и ADX (№4) — не даём третьего трендового голоса.",
    5: "Справочно: трендовая группа уже представлена SMA200 (№1) и EMA20/50 (№2); SAR полезен как трейлинг при ADX > 20.",
    6: "Справочно: трендовая группа уже представлена SMA200 (№1) и EMA20/50 (№2); облако — фильтр режима, а не отдельный голос.",
    8: "Справочно: осцилляторная группа в сборке уже представлена RSI(14) (№7) — два осциллятора одновременно не складываем.",
    9: "Справочно: импульс цены уже виден через EMA20/50 (№2) и относительную силу к индексу (№19).",
    10: "Справочно: осцилляторная группа в сборке уже представлена RSI(14) (№7).",
    11: "Справочно: MFI совмещает RSI и объём — дублировал бы сразу две группы (RSI №7 и RVOL №12).",
    13: "Справочно: средняя цена сделок — полезный ориентир уровня, но коррелирует с трендовыми средними (№1–2).",
    14: "Справочно: объёмная группа в сборке представлена RVOL (№12); OBV входит в объёмный блок скора §5.3.",
    15: "Справочно: объёмная группа в сборке представлена RVOL (№12); CMF показывает качество закрытий свечей.",
    17: "Справочно: волатильность и размер стопа в сборке представлены ATR(14) (№16); BB важны для сжатия и %B.",
    18: "Справочно: пробойный фильтр канала — направление тренда уже оценено SMA200 (№1) и EMA20/50 (№2).",
}


def build_indicator_cards(
    s: IndicatorSeries,
    *,
    levels: Mapping[str, Any],
    benchmark: BenchmarkContext,
    breadth: Mapping[str, Any] | None,
    rs20_pp: Decimal | None,
    rs60_pp: Decimal | None,
    obv_chg10_norm: Decimal | None,
    vwap20: Decimal | None,
    avwap: Decimal | None,
    avwap_bars_ago: int | None,
    turnovers_rub: Sequence[Decimal | None],
) -> list[dict[str, Any]]:
    i = s.n - 1
    c = s.closes[i] if s.n else None
    cards: list[dict[str, Any]] = []

    sma50, sma200 = _last(s.sma50), _last(s.sma200)
    if c is not None and sma50 is not None and sma200 is not None:
        above_200 = c > sma200
        above_50 = c > sma50
        ma50_gt_200 = sma50 > sma200
        if above_200 and above_50 and ma50_gt_200:
            sig, tone = "Восходящий порядок (C > SMA50 > SMA200)", "up"
        elif not above_200 and not above_50 and not ma50_gt_200:
            sig, tone = "Нисходящий порядок (C < SMA50 < SMA200)", "down"
        elif above_200 and ma50_gt_200 and not above_50:
            sig, tone = "Выше SMA200, но под SMA50 (откат вверх по фону)", "flat"
        elif not above_200 and not ma50_gt_200 and above_50:
            sig, tone = "Ниже SMA200, но выше SMA50 (отскок)", "flat"
        else:
            sig, tone = "Смешанный расклад к SMA", "flat"
        interp = (
            f"Фактически цена сейчас {('выше' if above_200 else 'ниже')} SMA200 и {('выше' if above_50 else 'ниже')} SMA50; "
            f"SMA50 {('выше' if ma50_gt_200 else 'ниже')} SMA200. SMA200 задаёт долгосрочный фон из сборки, а SMA50 — "
            "среднесрочный тренд: при расхождении (откат или отскок) важно, куда именно возвращается цена относительно обеих средних."
        )
        cards.append(
            _card(
                1,
                "sma_50_200",
                "SMA — простая скользящая средняя (50 и 200)",
                "trend",
                "SMA200 — фильтр долгосрочного тренда (п.1 компактной сборки); SMA50 — контекст среднего тренда.",
                "",
                available=True,
                value_text_ru=f"SMA50 {_fmt(sma50)} · SMA200 {_fmt(sma200)}",
                signal_ru=sig,
                signal_tone=tone,
                interpretation_ru=interp,
                metrics={"sma50": _q(sma50), "sma200": _q(sma200), "close": _q(c)},
            )
        )
    else:
        cards.append(
            _card(
                1,
                "sma_50_200",
                "SMA — простая скользящая средняя (50 и 200)",
                "trend",
                "SMA200 — фильтр долгосрочного тренда (п.1 компактной сборки); SMA50 — контекст среднего тренда.",
                "",
                available=False,
                value_text_ru=f"SMA50 {_fmt(sma50)} · SMA200 {_fmt(sma200)} (баров истории: {s.n}, для SMA200 нужно ≥ 200)",
                signal_ru="Недостаточно истории",
                signal_tone="flat",
                interpretation_ru="SMA200 не выдумывается на короткой истории: нужно не менее 200 дневных баров.",
                metrics={"sma50": _q(sma50), "sma200": _q(sma200), "bars_count": s.n},
            )
        )

    ema20, ema50 = _last(s.ema20), _last(s.ema50)
    if c is not None and ema20 is not None and ema50 is not None:
        diff_pct = (ema20 / ema50 - ONE) * HUNDRED if ema50 > 0 else ZERO
        if ema20 > ema50 and c > ema20:
            sig, tone = "Короткий тренд вверх", "up"
        elif ema20 < ema50 and c < ema20:
            sig, tone = "Короткий тренд вниз", "down"
        else:
            sig, tone = "Смешанный", "flat"
        cards.append(
            _card(
                2,
                "ema_20_50",
                "EMA — экспоненциальная средняя (20 и 50)",
                "trend",
                "EMA20/EMA50 — более быстрая оценка короткого и среднего тренда (п.2 сборки).",
                "",
                available=True,
                value_text_ru=f"EMA20 {_fmt(ema20)} · EMA50 {_fmt(ema50)} ({_fmt(diff_pct, '0.01', signed=True)} %)",
                signal_ru=sig,
                signal_tone=tone,
                interpretation_ru=f"Фактически EMA20 {('выше' if ema20 > ema50 else 'ниже' if ema20 < ema50 else 'равна')} EMA50, а цена {('выше' if c > ema20 else 'ниже')} EMA20. EMA20/50 быстрее реагируют на смену тренда, но в боковике дают ложные пересечения — читаются вместе с ADX (№4).",
                metrics={
                    "ema20": _q(ema20),
                    "ema50": _q(ema50),
                    "ema20_vs_ema50_pct": _q(diff_pct, PCT_Q),
                },
            )
        )
    else:
        cards.append(
            _card(
                2,
                "ema_20_50",
                "EMA — экспоненциальная средняя (20 и 50)",
                "trend",
                "",
                "",
                available=False,
                value_text_ru=f"EMA20 {_fmt(ema20)} · EMA50 {_fmt(ema50)}",
                signal_ru="Недостаточно истории",
                signal_tone="flat",
                interpretation_ru="Нужно минимум 50 дневных баров.",
                metrics={"ema20": _q(ema20), "ema50": _q(ema50)},
            )
        )

    macd, msig, mhist = _last(s.macd), _last(s.macd_signal), _last(s.macd_hist)
    mhist_prev = s.macd_hist[i - 1] if i >= 1 else None
    if macd is not None and msig is not None and mhist is not None:
        rising = mhist_prev is not None and mhist > mhist_prev
        if mhist > 0 and rising:
            sig, tone = "Бычий импульс растёт", "up"
        elif mhist > 0:
            sig, tone = "Бычий, но замедляется", "flat"
        elif mhist < 0 and rising:
            sig, tone = "Медвежий, но слабеет", "flat"
        else:
            sig, tone = "Медвежий импульс", "down"
        cards.append(
            _card(
                3,
                "macd_12_26_9",
                "MACD (12, 26, 9)",
                "trend",
                "",
                _REF_REASON[3],
                available=True,
                value_text_ru=f"MACD {_fmt(macd)} · сигн. {_fmt(msig)} · гист. {_fmt(mhist, '0.0001')}",
                signal_ru=sig,
                signal_tone=tone,
                interpretation_ru="Гистограмма = MACD − сигнальная (без множителя 2). В скоре §5.3 учитываются знак и динамика гистограммы.",
                metrics={
                    "macd": _q(macd, Decimal("0.0001")),
                    "signal": _q(msig, Decimal("0.0001")),
                    "hist": _q(mhist, Decimal("0.0001")),
                    "hist_prev": _q(mhist_prev, Decimal("0.0001")),
                },
            )
        )
    else:
        cards.append(
            _card(
                3,
                "macd_12_26_9",
                "MACD (12, 26, 9)",
                "trend",
                "",
                _REF_REASON[3],
                available=False,
                value_text_ru="н/д (нужно ≥ 34 бара)",
                signal_ru="н/д",
                signal_tone="flat",
                interpretation_ru="Нужен прогрев EMA26 и сигнальной EMA9.",
                metrics={},
            )
        )

    adx, pdi, mdi = _last(s.adx14), _last(s.plus_di), _last(s.minus_di)
    adx_prev = s.adx14[i - 1] if i >= 1 else None
    if adx is not None and pdi is not None and mdi is not None:
        regime = (
            "Сильный тренд"
            if adx >= 25
            else ("Формирующийся тренд" if adx >= 20 else "Боковик / слабый тренд")
        )
        direction = (
            "+DI выше −DI (рост доминирует)"
            if pdi > mdi
            else ("−DI выше +DI (падение доминирует)" if mdi > pdi else "DI равны")
        )
        trend_word = "усиливается" if (adx_prev is not None and adx > adx_prev) else "слабеет"
        cards.append(
            _card(
                4,
                "adx_14",
                "ADX — сила тренда (14)",
                "trend",
                "Режимный индикатор силы движения без направления (п.3 сборки) — читается вместе с +DI/−DI.",
                "",
                available=True,
                value_text_ru=f"ADX {_fmt(adx, '0.1')} · +DI {_fmt(pdi, '0.1')} / −DI {_fmt(mdi, '0.1')}",
                signal_ru=regime,
                signal_tone="regime",
                interpretation_ru=f"{regime} ({_fmt(adx, '0.1')}), тренд {trend_word}; {direction}. Сам по себе ADX не говорит «покупать».",
                metrics={
                    "adx14": _q(adx, Decimal("0.1")),
                    "plus_di": _q(pdi, Decimal("0.1")),
                    "minus_di": _q(mdi, Decimal("0.1")),
                    "adx_prev": _q(adx_prev, Decimal("0.1")),
                },
            )
        )
    else:
        cards.append(
            _card(
                4,
                "adx_14",
                "ADX — сила тренда (14)",
                "trend",
                "",
                "",
                available=False,
                value_text_ru="н/д",
                signal_ru="н/д",
                signal_tone="regime",
                interpretation_ru="Недостаточно баров для ADX(14).",
                metrics={},
            )
        )

    psar = _last(s.psar)
    pdir = s.psar_dir[i] if i < len(s.psar_dir) else None
    if psar is not None and pdir is not None and c is not None:
        sig = "Точки под ценой (лонг-режим)" if pdir == 1 else "Точки над ценой (шорт-режим)"
        tone = "up" if pdir == 1 else "down"
        cards.append(
            _card(
                5,
                "parabolic_sar",
                "Parabolic SAR (0,02 / 0,2)",
                "trend",
                "",
                _REF_REASON[5],
                available=True,
                value_text_ru=f"SAR {_fmt(psar)} ({'ниже' if psar < c else 'выше'} цены)",
                signal_ru=sig,
                signal_tone=tone,
                interpretation_ru="Динамический трейлинг-стоп. В боковике (ADX < 20) даёт частые ложные переключения.",
                metrics={
                    "sar": _q(psar),
                    "dir": pdir,
                    "adx_filter_ok": (adx >= 20) if adx is not None else None,
                },
            )
        )
    else:
        cards.append(
            _card(
                5,
                "parabolic_sar",
                "Parabolic SAR (0,02 / 0,2)",
                "trend",
                "",
                _REF_REASON[5],
                available=False,
                value_text_ru="н/д",
                signal_ru="н/д",
                signal_tone="flat",
                interpretation_ru="Нужно минимум 2 бара.",
                metrics={},
            )
        )

    ten, kij = _last(s.tenkan), _last(s.kijun)
    sa, sb = _last(s.span_a), _last(s.span_b)
    if c is not None and sa is not None and sb is not None and ten is not None and kij is not None:
        top_c, bot_c = max(sa, sb), min(sa, sb)
        chikou_ok = s.closes[i] > s.closes[i - 26] if i >= 26 else None
        if c > top_c and sa > sb:
            sig, tone = "Выше облака (бычье)", "up"
        elif c < bot_c and sa < sb:
            sig, tone = "Ниже облака (медвежье)", "down"
        else:
            sig, tone = "В облаке / между линиями (пила)", "flat"
        cards.append(
            _card(
                6,
                "ichimoku_9_26_52",
                "Ichimoku Cloud (9, 26, 52)",
                "trend",
                "",
                _REF_REASON[6],
                available=True,
                value_text_ru=f"Облако {_fmt(bot_c)}–{_fmt(top_c)} · Tenkan {_fmt(ten)} · Kijun {_fmt(kij)}",
                signal_ru=sig,
                signal_tone=tone,
                interpretation_ru="Span A и Span B взяты со сдвигом 26 баров (как на графике в точке t). Внутри облака сигнал считается нейтральной зоной пиления.",
                metrics={
                    "tenkan": _q(ten),
                    "kijun": _q(kij),
                    "span_a": _q(sa),
                    "span_b": _q(sb),
                    "cloud_top": _q(top_c),
                    "cloud_bottom": _q(bot_c),
                    "chikou_confirm_bull": chikou_ok,
                },
            )
        )
    else:
        cards.append(
            _card(
                6,
                "ichimoku_9_26_52",
                "Ichimoku Cloud (9, 26, 52)",
                "trend",
                "",
                _REF_REASON[6],
                available=False,
                value_text_ru=f"н/д (баров {s.n}, для облака на текущем баре нужно ≥ 78)",
                signal_ru="н/д",
                signal_tone="flat",
                interpretation_ru="Из-за сдвига Senkou Span на 26 баров вперёд для чтения облака на текущем баре нужно минимум 52+26=78 баров.",
                metrics={"bars_count": s.n},
            )
        )

    rsi = _last(s.rsi14)
    if rsi is not None:
        if rsi >= 70:
            sig, tone = "Перекупленность (>70)", "flat"
        elif rsi < 30:
            sig, tone = "Перепроданность (<30)", "flat"
        elif rsi >= 50:
            sig, tone = "Выше 50 (покупатели активнее)", "up"
        else:
            sig, tone = "Ниже 50 (продавцы активнее)", "down"
        cards.append(
            _card(
                7,
                "rsi_14",
                "RSI — индекс относительной силы (14)",
                "oscillator",
                "Единственный осциллятор в сборке (п.4): перекупленность/перепроданность, но НЕ самостоятельный сигнал покупки.",
                "",
                available=True,
                value_text_ru=f"RSI(14) = {_fmt(rsi, '0.1')}",
                signal_ru=sig,
                signal_tone=tone,
                interpretation_ru="Скорость и амплитуда движения Уайлдера. На восходящем тренде рабочий коридор часто 40–80, на нисходящем 20–60 (не шортовать просто за RSI > 70).",
                metrics={"rsi14": _q(rsi, Decimal("0.1"))},
            )
        )
    else:
        cards.append(
            _card(
                7,
                "rsi_14",
                "RSI — индекс относительной силы (14)",
                "oscillator",
                "",
                "",
                available=False,
                value_text_ru="н/д",
                signal_ru="н/д",
                signal_tone="flat",
                interpretation_ru="Недостаточно баров.",
                metrics={},
            )
        )

    sk, sd = _last(s.stoch_k), _last(s.stoch_d)
    if sk is not None and sd is not None:
        zone = (
            "Перекуплен (>80)" if sk > 80 else ("Перепродан (<20)" if sk < 20 else "Средняя зона")
        )
        cross = "%K > %D" if sk > sd else ("%K < %D" if sk < sd else "%K = %D")
        sig = (
            "Бычье пересечение"
            if (sk > sd and sk < 85)
            else ("Медвежье пересечение" if (sk < sd and sk > 15) else "Нейтрально/экстремум")
        )
        tone = (
            "up"
            if sig == "Бычье пересечение"
            else ("down" if sig == "Медвежье пересечение" else "flat")
        )
        cards.append(
            _card(
                8,
                "stochastic_14_3_3",
                "Stochastic Oscillator (14, 3, 3)",
                "oscillator",
                "",
                _REF_REASON[8],
                available=True,
                value_text_ru=f"%K {_fmt(sk, '0.1')} · %D {_fmt(sd, '0.1')} · {cross}",
                signal_ru=f"{sig} ({zone})",
                signal_tone=tone,
                interpretation_ru="Медленный стохастик: %K сглажен SMA(3) исходного %K(14), %D = SMA(3) от %K. Кросс вне экстремумов надёжнее, чем по касанию 80/20.",
                metrics={"k": _q(sk, Decimal("0.1")), "d": _q(sd, Decimal("0.1"))},
            )
        )
    else:
        cards.append(
            _card(
                8,
                "stochastic_14_3_3",
                "Stochastic Oscillator (14, 3, 3)",
                "oscillator",
                "",
                _REF_REASON[8],
                available=False,
                value_text_ru="н/д",
                signal_ru="н/д",
                signal_tone="flat",
                interpretation_ru="Нужно минимум 19 баров.",
                metrics={},
            )
        )

    roc20, roc60 = _last(s.roc20), _last(s.roc60)
    if roc20 is not None or roc60 is not None:
        sig = "Импульс вверх" if (roc20 is not None and roc20 > 0) else "Импульс вниз/слабый"
        tone = "up" if (roc20 is not None and roc20 > 0) else "down"
        cards.append(
            _card(
                9,
                "roc_20_60",
                "ROC — Rate of Change (20 и 60 баров)",
                "oscillator",
                "",
                _REF_REASON[9],
                available=True,
                value_text_ru=f"ROC20 {_fmt(roc20, '0.01', signed=True)} % · ROC60 {_fmt(roc60, '0.01', signed=True)} %",
                signal_ru=sig,
                signal_tone=tone,
                interpretation_ru="Процентное изменение цены за N сессий на скорректированном ряде (дивиденды и сплиты не дают фантомного падения).",
                metrics={"roc20_pct": _q(roc20, PCT_Q), "roc60_pct": _q(roc60, PCT_Q)},
            )
        )
    else:
        cards.append(
            _card(
                9,
                "roc_20_60",
                "ROC — Rate of Change (20 и 60 баров)",
                "oscillator",
                "",
                _REF_REASON[9],
                available=False,
                value_text_ru="н/д",
                signal_ru="н/д",
                signal_tone="flat",
                interpretation_ru="Нужно ≥ 21 бар для ROC20.",
                metrics={},
            )
        )

    cci = _last(s.cci20)
    if cci is not None:
        sig = (
            "Выход выше +100 (сильное движение)"
            if cci > 100
            else ("Ниже −100 (сильная распродажа)" if cci < -100 else "Обычный диапазон ±100")
        )
        tone = "up" if cci > 100 else ("down" if cci < -100 else "flat")
        cards.append(
            _card(
                10,
                "cci_20",
                "CCI — Commodity Channel Index (20)",
                "oscillator",
                "",
                _REF_REASON[10],
                available=True,
                value_text_ru=f"CCI(20) = {_fmt(cci, '0.1')}",
                signal_ru=sig,
                signal_tone=tone,
                interpretation_ru="Отклонение типичной цены от её SMA20 в единицах среднего отклонения (масштаб 0,015). Подтверждение нетипичной скорости.",
                metrics={"cci20": _q(cci, Decimal("0.1"))},
            )
        )
    else:
        cards.append(
            _card(
                10,
                "cci_20",
                "CCI — Commodity Channel Index (20)",
                "oscillator",
                "",
                _REF_REASON[10],
                available=False,
                value_text_ru="н/д",
                signal_ru="н/д",
                signal_tone="flat",
                interpretation_ru="Нужно ≥ 20 баров.",
                metrics={},
            )
        )

    mfi = _last(s.mfi14)
    if mfi is not None:
        sig = (
            "Приток денег с объёмом"
            if mfi > 55
            else ("Отток денег" if mfi < 45 else "Баланс потоков")
        )
        tone = "up" if mfi > 55 else ("down" if mfi < 45 else "flat")
        cards.append(
            _card(
                11,
                "mfi_14",
                "MFI — Money Flow Index (14)",
                "oscillator",
                "",
                _REF_REASON[11],
                available=True,
                value_text_ru=f"MFI(14) = {_fmt(mfi, '0.1')}",
                signal_ru=sig,
                signal_tone=tone,
                interpretation_ru="«Объёмный RSI»: денежный поток TP×Volume взвешивает дни роста и падения типичной цены.",
                metrics={"mfi14": _q(mfi, Decimal("0.1"))},
            )
        )
    else:
        cards.append(
            _card(
                11,
                "mfi_14",
                "MFI — Money Flow Index (14)",
                "oscillator",
                "",
                _REF_REASON[11],
                available=False,
                value_text_ru="н/д",
                signal_ru="н/д",
                signal_tone="flat",
                interpretation_ru="Нужно ≥ 15 баров с объёмом.",
                metrics={},
            )
        )

    vr = _last(s.rvol20)
    adv_mln: Decimal | None = None
    last_turn_vals = [v for v in turnovers_rub[-20:] if v is not None]
    if len(turnovers_rub) >= 20 and len(last_turn_vals) >= 10:
        adv_mln = sum(last_turn_vals, ZERO) / Decimal(len(last_turn_vals)) / Decimal("1000000")
    if vr is not None:
        if vr >= Decimal("1.3"):
            sig, tone = "Объём выше нормы", "up"
        elif vr >= Decimal("0.8"):
            sig, tone = "Обычный объём", "flat"
        else:
            sig, tone = "Объём ниже нормы", "flat"
        cards.append(
            _card(
                12,
                "volume_rvol_20",
                "Объём + RVOL (средний за 20 дней)",
                "volume",
                "Подтверждение движения объёмом (п.6 сборки): RVOL к среднему объёму предыдущих 20 баров (без текущего).",
                "",
                available=True,
                value_text_ru=f"RVOL {_fmt(vr, '0.00')}× · оборот 20д ~{_fmt(adv_mln, '0.1')} млн ₽/д",
                signal_ru=sig,
                signal_tone=tone,
                interpretation_ru=f"RVOL = объём последнего закрытого бара / средний объём предыдущих 20 баров. Средний денежный оборот {_fmt(adv_mln, '0.1')} млн ₽/день (порог гейта ликвидности — 100 млн ₽).",
                metrics={
                    "rvol20": _q(vr, Decimal("0.001")),
                    "adv_turnover_20d_mln_rub": _q(adv_mln, Decimal("0.1")),
                },
            )
        )
    else:
        cards.append(
            _card(
                12,
                "volume_rvol_20",
                "Объём + RVOL (средний за 20 дней)",
                "volume",
                "",
                "",
                available=False,
                value_text_ru="н/д",
                signal_ru="н/д",
                signal_tone="flat",
                interpretation_ru="Нужно ≥ 21 бар с ненулевым объёмом.",
                metrics={},
            )
        )

    if vwap20 is not None and c is not None:
        above_v = c >= vwap20
        above_a = (c >= avwap) if avwap is not None else None
        cards.append(
            _card(
                13,
                "vwap",
                "VWAP (20 дней) и Anchored VWAP",
                "volume",
                "",
                _REF_REASON[13],
                available=True,
                value_text_ru=f"VWAP20 {_fmt(vwap20)} · AVWAP {_fmt(avwap)}",
                signal_ru="Выше VWAP20" if above_v else "Ниже VWAP20",
                signal_tone="up" if above_v else "down",
                interpretation_ru=f"Цена {'выше' if above_v else 'ниже'} 20-дневной средневзвешенной цены. AVWAP закреплён от минимума последних 60 баров ({avwap_bars_ago} баров назад): цена {'выше' if above_a else 'ниже'} него. Средние взвешены по объёму, а не средним арифметическим дневных VWAP.",
                metrics={
                    "vwap20": _q(vwap20),
                    "avwap": _q(avwap),
                    "avwap_bars_ago": avwap_bars_ago,
                },
            )
        )
    else:
        cards.append(
            _card(
                13,
                "vwap",
                "VWAP (20 дней) и Anchored VWAP",
                "volume",
                "",
                _REF_REASON[13],
                available=False,
                value_text_ru="н/д",
                signal_ru="н/д",
                signal_tone="flat",
                interpretation_ru="Нужен ненулевой объём за 20 баров.",
                metrics={},
            )
        )

    obv_now = _last(s.obv)
    if obv_now is not None and obv_chg10_norm is not None:
        sig = (
            "Накопление объёма"
            if obv_chg10_norm > Decimal("0.05")
            else (
                "Распределение объёма" if obv_chg10_norm < Decimal("-0.05") else "Нейтральный поток"
            )
        )
        tone = (
            "up"
            if sig == "Накопление объёма"
            else ("down" if sig == "Распределение объёма" else "flat")
        )
        cards.append(
            _card(
                14,
                "obv",
                "OBV — On-Balance Volume",
                "volume",
                "",
                _REF_REASON[14],
                available=True,
                value_text_ru=f"OBV Δ10 норм. {_fmt(obv_chg10_norm, '0.01', signed=True)}",
                signal_ru=sig,
                signal_tone=tone,
                interpretation_ru="Нормированное изменение OBV за 10 баров = (OBV_t − OBV_{t−10}) / (10 × средний объём 20 дней): сколько «среднедневных объёмов» накоплено/потеряно. Порог ±0,05.",
                metrics={
                    "obv_last": _q(obv_now, Decimal("1")),
                    "obv_chg10_norm": _q(obv_chg10_norm, Decimal("0.0001")),
                },
            )
        )
    else:
        cards.append(
            _card(
                14,
                "obv",
                "OBV — On-Balance Volume",
                "volume",
                "",
                _REF_REASON[14],
                available=False,
                value_text_ru="н/д",
                signal_ru="н/д",
                signal_tone="flat",
                interpretation_ru="Нужно ≥ 20 баров.",
                metrics={},
            )
        )

    cmf = _last(s.cmf20)
    if cmf is not None:
        sig = (
            "Приток капитала"
            if cmf > Decimal("0.05")
            else ("Отток капитала" if cmf < Decimal("-0.05") else "Нейтрально")
        )
        tone = "up" if cmf > Decimal("0.05") else ("down" if cmf < Decimal("-0.05") else "flat")
        cards.append(
            _card(
                15,
                "cmf_20",
                "Chaikin Money Flow (20)",
                "volume",
                "",
                _REF_REASON[15],
                available=True,
                value_text_ru=f"CMF(20) = {_fmt(cmf, '0.001', signed=True)}",
                signal_ru=sig,
                signal_tone=tone,
                interpretation_ru="Закрытия ближе к максимуму бара = накопление, ближе к минимуму = давление продавцов. Диапазон от −1 до +1, рабочие пороги ±0,05.",
                metrics={"cmf20": _q(cmf, Decimal("0.0001"))},
            )
        )
    else:
        cards.append(
            _card(
                15,
                "cmf_20",
                "Chaikin Money Flow (20)",
                "volume",
                "",
                _REF_REASON[15],
                available=False,
                value_text_ru="н/д",
                signal_ru="н/д",
                signal_tone="flat",
                interpretation_ru="Нужно ≥ 20 баров.",
                metrics={},
            )
        )

    atr14 = _last(s.atr14)
    atr_pct = (atr14 / c * HUNDRED) if (atr14 is not None and c is not None and c > 0) else None
    if atr14 is not None and atr_pct is not None:
        cards.append(
            _card(
                16,
                "atr_14",
                "ATR — Average True Range (14)",
                "volatility",
                "Режимный параметр волатильности и размера стопа (п.7 сборки) — не «голос за рост или падение».",
                "",
                available=True,
                value_text_ru=f"ATR14 = {_fmt(atr14)} ₽ ({_fmt(atr_pct, '0.01')} % от цены)",
                signal_ru="Режимный (риск)",
                signal_tone="regime",
                interpretation_ru=f"Средний истинный диапазон включает гэпы между сессиями. Стоп в коридоре 1,5–3,0 ATR от структуры — это {_fmt(atr14 * Decimal('1.5'))}–{_fmt(atr14 * Decimal('3'))} ₽ чистого диапазона шума.",
                metrics={"atr14": _q(atr14), "atr14_pct": _q(atr_pct, PCT_Q)},
            )
        )
    else:
        cards.append(
            _card(
                16,
                "atr_14",
                "ATR — Average True Range (14)",
                "volatility",
                "",
                "",
                available=False,
                value_text_ru="н/д",
                signal_ru="н/д",
                signal_tone="regime",
                interpretation_ru="Недостаточно баров для ATR(14).",
                metrics={},
            )
        )

    bbu, bbm, bbl, bbw, bbwp = (
        _last(s.bb_up),
        _last(s.bb_mid),
        _last(s.bb_low),
        _last(s.bb_width_pct),
        _last(s.bb_width_percentile),
    )
    sq = s.squeeze_on[i] if i < len(s.squeeze_on) else None
    if (
        bbu is not None
        and bbl is not None
        and bbm is not None
        and c is not None
        and bbw is not None
    ):
        pct_b = (c - bbl) / (bbu - bbl) if bbu > bbl else Decimal("0.5")
        sq_txt = "Сжатие TTM Squeeze (BB внутри Keltner)" if sq else "Сжатия TTM нет"
        squeeze_low = bbwp is not None and bbwp < 20
        cards.append(
            _card(
                17,
                "bollinger_20_2",
                "Bollinger Bands (20, отклонение 2)",
                "volatility",
                "",
                _REF_REASON[17],
                available=True,
                value_text_ru=f"Верх {_fmt(bbu)} · середина {_fmt(bbm)} · низ {_fmt(bbl)} · %B {_fmt(pct_b, '0.00')}",
                signal_ru="Низкий перцентиль ширины (<20) — сжатие" if squeeze_low else sq_txt,
                signal_tone="regime",
                interpretation_ru=f"σ с ddof=0 (популяционная). Ширина полос {_fmt(bbw, '0.01')} % — перцентиль {_fmt(bbwp, '0.0')} за год (<20 = волатильностное сжатие, само по себе не задаёт направление). %B > 1 в сильном тренде — ход по ленте, а не автоматический шорт.",
                metrics={
                    "upper": _q(bbu),
                    "mid": _q(bbm),
                    "lower": _q(bbl),
                    "percent_b": _q(pct_b, Decimal("0.001")),
                    "bb_width_pct": _q(bbw, PCT_Q),
                    "bb_width_percentile": _q(bbwp, Decimal("0.1")),
                    "squeeze_on": sq,
                },
            )
        )
    else:
        cards.append(
            _card(
                17,
                "bollinger_20_2",
                "Bollinger Bands (20, отклонение 2)",
                "volatility",
                "",
                _REF_REASON[17],
                available=False,
                value_text_ru="н/д",
                signal_ru="н/д",
                signal_tone="flat",
                interpretation_ru="Нужно ≥ 20 баров.",
                metrics={},
            )
        )

    n = s.n
    d20u = max(s.highs[n - 21 : n - 1]) if n >= 21 else None
    d20l = min(s.lows[n - 21 : n - 1]) if n >= 21 else None
    d55u = max(s.highs[n - 56 : n - 1]) if n >= 56 else None
    d55l = min(s.lows[n - 56 : n - 1]) if n >= 56 else None
    if d20u is not None and d20l is not None and c is not None:
        if c > d20u:
            sig, tone = "Пробой верхней границы 20 дней", "up"
        elif c < d20l:
            sig, tone = "Пробой нижней границы 20 дней", "down"
        else:
            pos_pct = (c - d20l) / (d20u - d20l) * HUNDRED if d20u > d20l else Decimal("50")
            sig, tone = f"Внутри канала ({_fmt(pos_pct, '0.0')} % высоты)", "flat"
        cards.append(
            _card(
                18,
                "donchian_20_55",
                "Donchian Channels (20 и 55 дней)",
                "trend",
                "",
                _REF_REASON[18],
                available=True,
                value_text_ru=f"20д: {_fmt(d20l)}–{_fmt(d20u)} · 55д: {_fmt(d55l)}–{_fmt(d55u)}",
                signal_ru=sig,
                signal_tone=tone,
                interpretation_ru="Границы посчитаны по ПРЕДЫДУЩИМ 20/55 барам без текущего (иначе текущий максимум всегда совпадает с собственным каналом). Пробой подтверждается закрытием и объёмом RVOL ≥ 1,3.",
                metrics={
                    "donchian20_high": _q(d20u),
                    "donchian20_low": _q(d20l),
                    "donchian55_high": _q(d55u),
                    "donchian55_low": _q(d55l),
                },
            )
        )
    else:
        cards.append(
            _card(
                18,
                "donchian_20_55",
                "Donchian Channels (20 и 55 дней)",
                "trend",
                "",
                _REF_REASON[18],
                available=False,
                value_text_ru="н/д",
                signal_ru="н/д",
                signal_tone="flat",
                interpretation_ru="Нужно ≥ 21 бар для канала без текущего.",
                metrics={},
            )
        )

    if rs20_pp is not None or rs60_pp is not None:
        sig = "Обгоняет рынок" if (rs20_pp is not None and rs20_pp > 0) else "Отстаёт от рынка"
        tone = "up" if (rs20_pp is not None and rs20_pp > 0) else "down"
        cards.append(
            _card(
                19,
                "relative_strength",
                "Относительная сила к индексу (RS к MCFTR)",
                "relative_strength",
                "Показывает, сильнее ли бумага самого рынка, а не просто растёт вместе с ним (п.5 сборки).",
                "",
                available=True,
                value_text_ru=f"RS20 {_fmt(rs20_pp, '0.01', signed=True)} п.п. · RS60 {_fmt(rs60_pp, '0.01', signed=True)} п.п.",
                signal_ru=sig,
                signal_tone=tone,
                interpretation_ru=f"Избыточная доходность бумаги (на скорректированном ряде) минус доходность MCFTR: за 20 сессий {_fmt(rs20_pp, '0.01', signed=True)} п.п., за 60 сессий {_fmt(rs60_pp, '0.01', signed=True)} п.п. Эталон MCFTR — индекс полной доходности, сопоставимый со скорректированной ценой акции.",
                metrics={
                    "rs20_pp": _q(rs20_pp, PCT_Q),
                    "rs60_pp": _q(rs60_pp, PCT_Q),
                    "mcftr_ret5_pct": _q(benchmark.ret5_pct, PCT_Q),
                    "mcftr_ret20_pct": _q(benchmark.ret20_pct, PCT_Q),
                },
            )
        )
    else:
        cards.append(
            _card(
                19,
                "relative_strength",
                "Относительная сила к индексу (RS к MCFTR)",
                "relative_strength",
                "",
                "",
                available=False,
                value_text_ru="н/д (нужны история MCFTR и ≥ 21 бара бумаги)",
                signal_ru="н/д",
                signal_tone="flat",
                interpretation_ru="MCFTR — индекс полной доходности MOEX; сравнение со скорректированной доходностью акции не смешивает ценовой и полной доходности индексов.",
                metrics={},
            )
        )

    if breadth is not None:
        cards.append(build_breadth_card(breadth))
    else:
        cards.append(
            _card(
                20,
                "market_breadth",
                "Ширина рынка: % акций выше MA200",
                "market_breadth",
                "Рыночный режим (п.8 сборки): растёт ли рынок широко или только за счёт нескольких тяжеловесов.",
                "",
                available=False,
                value_text_ru="Рассчитывается по общему срезу сканера",
                signal_ru="Режимный (фон рынка)",
                signal_tone="regime",
                interpretation_ru="Доля бумаг выше SMA200 считается среди акций с достаточной историей (без деления на непрогретые тикеры).",
                metrics={},
            )
        )
    return cards


def build_breadth_card(breadth: Mapping[str, Any]) -> dict[str, Any]:
    p200 = breadth.get("pct_above_ma200")
    p50 = breadth.get("pct_above_ma50")
    p20 = breadth.get("pct_above_ma20")
    n200 = breadth.get("n_with_ma200", 0)
    n_tot = breadth.get("n_total", 0)
    p200_dec = Decimal(str(p200)) if p200 is not None else None
    if p200_dec is not None and p200_dec >= 60:
        sig, tone = "Широкий позитивный фон", "up"
        interp = f"Большинство бумаг ({_fmt(p200_dec, '0.1')} %) выше MA200 — движение подкреплено широтой рынка."
    elif p200_dec is not None and p200_dec < 40:
        sig, tone = "Слабый рыночный фон", "down"
        interp = f"Только {_fmt(p200_dec, '0.1')} % бумаг выше MA200 — фон большинства акций медвежий, индекс могут держать единицы лидеров."
    elif p200_dec is not None:
        sig, tone = "Смешанный фон (40–60 %)", "flat"
        interp = f"{_fmt(p200_dec, '0.1')} % бумаг выше MA200 — рынок в зоне баланса/ротации, выбор отдельных лидеров важнее общего индекса."
    else:
        sig, tone = "История MA200 ещё догружается", "regime"
        interp = "Пока ни одна бумага в БД не имеет 200 дневных баров — ширина по MA200 честно не считается (см. % выше MA50/MA20)."
    return _card(
        20,
        "market_breadth",
        "Ширина рынка: % акций выше MA200",
        "market_breadth",
        "Рыночный режим (п.8 сборки): растёт ли рынок широко или только за счёт нескольких тяжеловесов.",
        "",
        available=(p200_dec is not None),
        value_text_ru=f">MA200: {_fmt(p200_dec, '0.1')} % · >MA50: {_fmt(Decimal(str(p50)) if p50 is not None else None, '0.1')} % · >MA20: {_fmt(Decimal(str(p20)) if p20 is not None else None, '0.1')} %",
        signal_ru=sig,
        signal_tone=tone,
        interpretation_ru=interp
        + f" В расчёте MA200 учтено {n200} бумаг с историей ≥200 баров из {n_tot} в сканере.",
        metrics=dict(breadth),
    )


def detect_setup_hints(
    s: IndicatorSeries,
    *,
    rs20_pp: Decimal | None,
    supports: Sequence[Decimal],
    resistances: Sequence[Decimal],
) -> list[dict[str, Any]]:
    """D1-context matches from the S1-S6 setup library (triggers on H1 are never claimed)."""
    i = s.n - 1
    if i < 20:
        return []
    c = s.closes[i]
    atr = _last(s.atr14)
    adx = _last(s.adx14)
    pdi, mdi = _last(s.plus_di), _last(s.minus_di)
    ema20, sma20, sma50 = _last(s.ema20), _last(s.sma20), _last(s.sma50)
    sma50_prev10 = s.sma50[i - 10] if i >= 10 else None
    rsi2 = _last(s.rsi2)
    vr = _last(s.rvol20)
    sq_now = s.squeeze_on[i] if i < len(s.squeeze_on) else None
    sq_prev_any = any(bool(x) for x in s.squeeze_on[max(0, i - 4) : i] if x is not None)
    bbwp = _last(s.bb_width_percentile)
    bbl, bbm, bbu = _last(s.bb_low), _last(s.bb_mid), _last(s.bb_up)
    o_v, h_v, l_v = s.opens[i], s.highs[i], s.lows[i]

    hints: list[dict[str, Any]] = []

    def add(code: str, name_ru: str, side: str, reason_ru: str, trigger_note_ru: str) -> None:
        hints.append(
            {
                "setup_code": code,
                "setup_name_ru": name_ru,
                "side_context": side,
                "context_matched_on_d1": True,
                "trigger_checked": False,
                "trigger_note_ru": trigger_note_ru,
                "reason_ru": reason_ru,
                "short_disabled_in_contour": side == "SHORT",
            }
        )

    # S1: Trend pullback context
    if (
        c is not None
        and atr is not None
        and sma20 is not None
        and sma50 is not None
        and sma50_prev10 is not None
        and ema20 is not None
        and pdi is not None
        and mdi is not None
        and c > sma50
        and sma20 > sma50
        and sma50 > sma50_prev10
        and pdi > mdi
        and (rs20_pp is None or rs20_pp >= -2)
    ):
        near_mean = abs(c - ema20) <= Decimal("1.2") * atr or min(s.lows[i - 2 : i + 1]) <= ema20
        low_rvol = vr is not None and vr < Decimal("1.3")
        if near_mean and low_rvol:
            add(
                "S1",
                "S1. Откат к средней/поддержке по тренду (Trend Pullback)",
                "LONG",
                f"Восходящий порядок цены и средних (C > SMA20 > SMA50, SMA50 растёт, +DI > −DI), цена вернулась в зону EMA20/SMA20 на объёме RVOL {_fmt(vr, '0.00')} < 1,3.",
                "Нужен подтверждающий триггер на H1 (бычье поглощение/молот с пробоем максимума или закрытие выше EMA20 H1) — на дневном ряде не проверяется.",
            )

    # S2: Breakout + retest context (D1 part)
    if atr is not None and vr is not None:
        d20_prev_high = max(s.highs[i - 20 : i]) if i >= 20 else None
        recent_high_base = max(s.highs[i - 15 : i - 1]) if i >= 16 else None
        recent_low_base = min(s.lows[i - 15 : i - 1]) if i >= 16 else None
        tight_base = False
        if recent_high_base is not None and recent_low_base is not None:
            tight_base = (recent_high_base - recent_low_base) <= Decimal("6") * atr or (
                bbwp is not None and bbwp < 35
            )
        breakout_close = (
            d20_prev_high is not None and c > d20_prev_high + Decimal("0.2") * atr
        ) or (
            recent_high_base is not None
            and c > recent_high_base + Decimal("0.2") * atr
            and c <= (recent_high_base + Decimal("0.8") * atr)
        )
        if tight_base and breakout_close and vr >= Decimal("1.3"):
            add(
                "S2",
                "S2. Пробой диапазона и ретест (Breakout + Retest)",
                "LONG",
                f"Плотный базовый диапазон (высота ≤ 6 ATR или низкий перцентиль ширины BB) и закрытие у/за границей с повышенным объёмом RVOL {_fmt(vr, '0.00')} ≥ 1,3.",
                "Проверить, что это не ложный пробой (Bull Trap): закрепление за границей или ретест 1–8 сессий спустя с меньшим объёмом и удержанием выше пробитой границы.",
            )

    # S3: Squeeze release (true release on this bar vs prior squeeze)
    if (
        sq_now is False
        and (sq_prev_any or (bbwp is not None and bbwp < 20))
        and bbm is not None
        and atr is not None
        and vr is not None
        and vr >= Decimal("1.2")
        and c != bbm
    ):
        up_rel = c > bbm
        add(
            "S3",
            "S3. Выход из волатильностного сжатия (Squeeze Release)",
            "LONG" if up_rel else "SHORT",
            f"После сжатия волатильности (TTM squeeze / перцентиль BB < 20) закрытие {('выше' if up_rel else 'ниже')} средней полосы BB на объёме RVOL {_fmt(vr, '0.00')} ≥ 1,2.",
            "Направление пробоя выхода из сжатия само по себе не гарантировано; проверить закрепление за локальным экстремумом базы и отсутствие возврата в канал Кельтнера в 1–2 бара."
            + ("" if up_rel else " Шорт в контуре запрещён — информационный контекст."),
        )

    # S4: Range mean reversion (ADX < 20, flat SMA50, RSI(2) extreme)
    if (
        adx is not None
        and adx < 20
        and sma50 is not None
        and sma50_prev10 is not None
        and atr is not None
        and abs(sma50 - sma50_prev10) <= Decimal("2") * atr
        and rsi2 is not None
        and bbl is not None
        and bbu is not None
    ):
        if rsi2 < 10 and c > bbl:
            add(
                "S4",
                "S4. Возврат к среднему из крайней точки диапазона (Mean Reversion)",
                "LONG",
                f"Боковик (ADX {_fmt(adx, '0.1')} < 20, плоская SMA50), короткий перекос RSI(2) = {_fmt(rsi2, '0.1')} < 10 и закрытие вернулось выше нижней полосы BB.",
                "Работает только в настоящем боковике; отмена — закрепление за границей на объёме RVOL > 1,5 два закрытия подряд. Ориентир цели — середина BB.",
            )
        elif rsi2 > 90 and c < bbu:
            add(
                "S4",
                "S4. Возврат к среднему из крайней точки диапазона (Mean Reversion)",
                "SHORT",
                f"Боковик (ADX {_fmt(adx, '0.1')} < 20), RSI(2) = {_fmt(rsi2, '0.1')} > 90 и закрытие ниже верхней полосы BB.",
                "Шорт в контуре запрещён — только информационный контекст перекупленности диапазона.",
            )

    # S5: Spring / Upthrust on previous 20-bar extremes
    if atr is not None and s.n >= 21 and i >= 1:
        prev20_low = min(s.lows[i - 20 : i])
        prev20_high = max(s.highs[i - 20 : i])
        rng = h_v - l_v
        lower_ratio = (min(o_v, c) - l_v) / rng if rng > 0 else ZERO
        upper_ratio = (h_v - max(o_v, c)) / rng if rng > 0 else ZERO
        if l_v < prev20_low and c > prev20_low and lower_ratio >= Decimal("0.4"):
            add(
                "S5",
                "S5. Пружина / вынос стопов (Spring / Bear Trap)",
                "LONG",
                f"Прокол минимума предыдущих 20 сессий ({_fmt(prev20_low)}) и закрытие того же дня обратно выше него ({_fmt(c)}), доля нижней тени {_fmt(lower_ratio, '0.00')} ≥ 0,4.",
                "Стоп по смыслу сетапа ставится строго под минимум прокола минус 0,2–0,3 ATR (а не по общему шаблону). Подтверждение — закрепление выше максимума свечи прокола.",
            )
        elif h_v > prev20_high and c < prev20_high and upper_ratio >= Decimal("0.4"):
            add(
                "S5",
                "S5. Вынос вверх / Upthrust (Bearish Spring)",
                "SHORT",
                f"Прокол максимума 20 сессий ({_fmt(prev20_high)}) и возврат закрытия ниже ({_fmt(c)}), доля верхней тени {_fmt(upper_ratio, '0.00')} ≥ 0,4.",
                "Шорт в контуре запрещён — информационный сигнал ложного пробоя вверх; для лонга это предупреждение о слабости на сопротивлении.",
            )

    # S6: Trend short retest (D1 context only, short disabled in contour)
    sma50_now = _last(s.sma50)
    s6_down_order = bool(
        (
            c is not None
            and sma20 is not None
            and sma50_now is not None
            and c < sma20
            and sma20 < sma50_now
        )
        or (c is not None and ema20 is not None and c < ema20)
    )
    if (
        s6_down_order
        and atr is not None
        and ema20 is not None
        and adx is not None
        and adx >= 20
        and pdi is not None
        and mdi is not None
        and mdi > pdi
    ):
        bounce_high = max(s.highs[max(0, i - 4) : i + 1])
        if bounce_high >= ema20 - Decimal("0.5") * atr:
            add(
                "S6",
                "S6. Трендовый отскок к сопротивлению (Trend Retest, информационно)",
                "SHORT",
                f"Цена под EMA20/SMA20, −DI ({_fmt(mdi, '0.1')}) выше +DI ({_fmt(pdi, '0.1')}) при ADX {_fmt(adx, '0.1')} ≥ 20, недавний отскок в зону EMA20 ({_fmt(ema20)}).",
                "Шорт в контуре запрещён (SHORT_DISABLED) — показано как описание слабого режима бумаги; отдельное вето шорта — дивидендная отсечка ≤ 7 дней.",
            )

    # Deduplicate by (setup_code, side_context) preserving priority order S1..S6
    seen: set[tuple[str, str]] = set()
    uniq: list[dict[str, Any]] = []
    for h_item in hints:
        key = (str(h_item["setup_code"]), str(h_item["side_context"]))
        if key not in seen:
            seen.add(key)
            uniq.append(h_item)
    return uniq


def compute_market_breadth(
    items: Sequence[Mapping[str, Any]],
    *,
    benchmark: BenchmarkContext,
) -> dict[str, Any]:
    """Market breadth over scanner items; MA200 percentage excludes stocks lacking 200-bar history."""
    n_total = len(items)
    with_ma200 = [it for it in items if it.get("above_ma200") is not None]
    with_ma50 = [it for it in items if it.get("above_ma50") is not None]
    with_ma20 = [it for it in items if it.get("above_ma20") is not None]
    n_ma200 = len(with_ma200)
    n_ma50 = len(with_ma50)
    n_ma20 = len(with_ma20)

    def pct(num: int, den: int) -> Decimal | None:
        return (
            (Decimal(num) / Decimal(den) * HUNDRED).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
            if den > 0
            else None
        )

    n_above_200 = sum(1 for it in with_ma200 if it.get("above_ma200") is True)
    n_above_50 = sum(1 for it in with_ma50 if it.get("above_ma50") is True)
    n_above_20 = sum(1 for it in with_ma20 if it.get("above_ma20") is True)
    n_st_bull = sum(1 for it in items if it.get("supertrend_dir") == 1)
    n_st_known = sum(1 for it in items if it.get("supertrend_dir") is not None)
    n_macd_pos = sum(
        1 for it in items if it.get("macd_hist") is not None and Decimal(str(it["macd_hist"])) > 0
    )
    n_macd_known = sum(1 for it in items if it.get("macd_hist") is not None)
    n_rsi50 = sum(
        1 for it in items if it.get("rsi14") is not None and Decimal(str(it["rsi14"])) > 50
    )
    n_rsi_known = sum(1 for it in items if it.get("rsi14") is not None)
    n_new_high = sum(1 for it in items if it.get("new_20d_high") is True)
    n_new_low = sum(1 for it in items if it.get("new_20d_low") is True)
    advancers = sum(
        1
        for it in items
        if it.get("change_1d_pct") is not None and Decimal(str(it["change_1d_pct"])) > 0
    )
    decliners = sum(
        1
        for it in items
        if it.get("change_1d_pct") is not None and Decimal(str(it["change_1d_pct"])) < 0
    )
    liquid_ok = sum(
        1
        for it in items
        if it.get("adv_turnover_20d_mln_rub") is not None
        and Decimal(str(it["adv_turnover_20d_mln_rub"])) >= Decimal("100")
    )
    long_a = sum(1 for it in items if str(it.get("label_long_ru", "")).startswith("A:"))
    long_ab = sum(1 for it in items if str(it.get("label_long_ru", "")).startswith(("A:", "B:")))
    short_a = sum(1 for it in items if str(it.get("label_short_ru", "")).startswith("A:"))

    ad_ratio = (
        (Decimal(advancers) / Decimal(decliners)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if decliners > 0
        else None
    )
    note = (
        f"Ширина по MA200: {n_above_200} из {n_ma200} бумаг с достаточной историей (всего в сканере {n_total}). "
        "Знаменатель MA200 исключает бумаги без 200 дневных баров (по правилу методологии). "
        f"Порог ликвидности ≥ 100 млн ₽/день проходят {liquid_ok} из {n_total} бумаг."
    )
    if n_ma200 == 0:
        note += " История глубиной 200 дневных баров ещё загружается в БД — процент выше MA200 честно равен «н/д» до её появления."
    return {
        "n_total": n_total,
        "n_with_ma200": n_ma200,
        "n_above_ma200": n_above_200,
        "pct_above_ma200": pct(n_above_200, n_ma200),
        "n_with_ma50": n_ma50,
        "pct_above_ma50": pct(n_above_50, n_ma50),
        "n_with_ma20": n_ma20,
        "pct_above_ma20": pct(n_above_20, n_ma20),
        "n_supertrend_bull": n_st_bull,
        "pct_supertrend_bull": pct(n_st_bull, n_st_known),
        "pct_macd_hist_pos": pct(n_macd_pos, n_macd_known),
        "pct_rsi_above_50": pct(n_rsi50, n_rsi_known),
        "n_new_20d_high": n_new_high,
        "n_new_20d_low": n_new_low,
        "advancers_1d": advancers,
        "decliners_1d": decliners,
        "advance_decline_ratio": ad_ratio,
        "n_liquid_ge_100m": liquid_ok,
        "n_low_liquidity_veto": n_total - liquid_ok if n_total >= liquid_ok else 0,
        "n_long_a": long_a,
        "n_long_a_b": long_ab,
        "n_short_a_info_only": short_a,
        "benchmark_label_ru": benchmark.label_ru,
        "note_ru": note,
    }


def analyze_stock_bars(
    *,
    opens: Sequence[Decimal],
    highs: Sequence[Decimal],
    lows: Sequence[Decimal],
    closes: Sequence[Decimal],
    vols_adj: Sequence[Decimal],
    turnovers_rub: Sequence[Decimal | None],
    lot_size: int = 1,
    benchmark: BenchmarkContext | None = None,
    dividend: DividendWindowInput | None = None,
    equity_rub: Decimal = Decimal("1000000"),
    risk_pct: Decimal = Decimal("0.5"),
    max_pos_pct: Decimal = Decimal("15"),
) -> dict[str, Any]:
    """Compute indicators, levels, model 5.3 scores and conditional Long/Short plans on adjusted OHLCV."""
    bm = benchmark if benchmark is not None else BenchmarkContext(available=False)
    div = dividend if dividend is not None else DividendWindowInput()
    s = build_indicator_series(opens, highs, lows, closes, vols_adj)
    n = s.n
    if n == 0:
        raise ValueError("analyze_stock_bars requires at least 1 bar")
    c = closes[-1]
    atr = _last(s.atr14)

    levels = structural_levels(highs, lows, atr, c)
    supports: tuple[Decimal, ...] = tuple(levels["supports"])
    resistances: tuple[Decimal, ...] = tuple(levels["resistances"])

    chg20 = _pct_return(closes, 20)
    chg60 = _pct_return(closes, 60)
    rs20_pp = (
        chg20 - bm.ret20_pct
        if (chg20 is not None and bm.available and bm.ret20_pct is not None)
        else None
    )
    rs60_pp = (
        chg60 - bm.ret60_pct
        if (chg60 is not None and bm.available and bm.ret60_pct is not None)
        else None
    )
    obv_now = _last(s.obv)
    prev_obv = s.obv[n - 11] if n >= 11 else None
    obv_chg10: Decimal | None = None
    if obv_now is not None and prev_obv is not None and n >= 20:
        mean_v20 = sum(vols_adj[n - 20 : n], ZERO) / Decimal("20")
        if mean_v20 > 0:
            obv_chg10 = (obv_now - prev_obv) / (Decimal("10") * mean_v20)

    tp = [(highs[i] + lows[i] + closes[i]) / Decimal("3") for i in range(n)]
    vwap20: Decimal | None = None
    avwap: Decimal | None = None
    avwap_bars_ago: int | None = None
    if n >= 20:
        seg_v = vols_adj[n - 20 : n]
        sum_v = sum(seg_v, ZERO)
        if sum_v > 0:
            vwap20 = sum((tp[i] * vols_adj[i] for i in range(n - 20, n)), ZERO) / sum_v

    start60 = max(0, n - 60)
    anchor_idx = start60
    anchor_low = lows[start60]
    for idx in range(start60, n):
        if lows[idx] <= anchor_low:
            anchor_low = lows[idx]
            anchor_idx = idx
    av_v = sum(vols_adj[anchor_idx:n], ZERO)
    if av_v > 0:
        avwap = sum((tp[idx] * vols_adj[idx] for idx in range(anchor_idx, n)), ZERO) / av_v
        avwap_bars_ago = n - 1 - anchor_idx

    last_turn_vals = [v for v in turnovers_rub[-20:] if v is not None]
    adv_mln: Decimal | None = None
    if len(turnovers_rub) >= 20 and len(last_turn_vals) >= 10:
        adv_mln = sum(last_turn_vals, ZERO) / Decimal(len(last_turn_vals)) / Decimal("1000000")

    rsi14 = _last(s.rsi14)
    pdi, mdi, adx = _last(s.plus_di), _last(s.minus_di), _last(s.adx14)
    sk, sd = _last(s.stoch_k), _last(s.stoch_d)
    sq = s.squeeze_on[n - 1] if n >= 1 else None
    bbwp = _last(s.bb_width_percentile)

    inputs = ConfluenceInputs(
        close=c,
        prev_close=closes[-2] if n >= 2 else None,
        sma20=_last(s.sma20),
        sma50=_last(s.sma50),
        sma200=_last(s.sma200),
        sma50_10d_ago=s.sma50[n - 11] if n >= 11 else None,
        supertrend_dir=s.supertrend_dir[n - 1] if n >= 1 else None,
        macd_hist=_last(s.macd_hist),
        macd_hist_prev=s.macd_hist[n - 2] if n >= 2 else None,
        rsi14=rsi14,
        stoch_k=sk,
        stoch_d=sd,
        plus_di=pdi,
        minus_di=mdi,
        adx14=adx,
        atr14=atr,
        ret20_pct=chg20,
        supports=supports,
        resistances=resistances,
        cmf20=_last(s.cmf20),
        obv_chg10_norm=obv_chg10,
        rvol20=_last(s.rvol20),
        adv_turnover_20d_mln=adv_mln,
        market_close=bm.close if bm.available else None,
        market_sma50=bm.sma50 if bm.available else None,
        market_plus_di=bm.plus_di if bm.available else None,
        market_minus_di=bm.minus_di if bm.available else None,
        rs20_pp=rs20_pp,
        div_days_to_ex_cal=div.days_to_ex_cal,
        div_main_sessions_to_ex=div.main_sessions_to_ex,
        div_already_ex=div.already_ex,
    )
    conf = score_confluence(inputs)
    if div.info_ru:
        conf["notes_ru"].append("Дивиденды: " + div.info_ru)
    conf["notes_ru"].append("Источник дивидендного календаря: " + div.source_status_ru)

    lot = max(1, int(lot_size))
    plan_long_close = build_trade_plan(
        side="LONG",
        entry_ref=c,
        atr14=atr,
        supports=supports,
        resistances=resistances,
        lot_size=lot,
        equity_rub=equity_rub,
        risk_pct=risk_pct,
        max_pos_pct=max_pos_pct,
        side_veto_flags=conf["long_veto_flags"],
        entry_mode_ru="Вход-ориентир от последнего закрытия ОС",
    )
    plan_short_close = build_trade_plan(
        side="SHORT",
        entry_ref=c,
        atr14=atr,
        supports=supports,
        resistances=resistances,
        lot_size=lot,
        equity_rub=equity_rub,
        risk_pct=risk_pct,
        max_pos_pct=max_pos_pct,
        side_veto_flags=conf["short_veto_flags"],
        entry_mode_ru="Ориентир от последнего закрытия ОС",
    )

    s1 = supports[0] if supports else None
    r1 = resistances[0] if resistances else None
    ema20 = _last(s.ema20)
    sma20 = _last(s.sma20)

    pull_l_entry: Decimal | None = None
    pull_l_why: str | None = None
    pull_l_mode: str | None = None
    if s1 is not None and sma20 is not None and s1 < sma20 < c:
        pull_l_entry = (s1 + sma20) / Decimal("2")
        pull_l_why = "Середина зоны между поддержкой S1 и SMA20 (entry_mid)"
        pull_l_mode = "Лимитный откат к зоне S1–SMA20"
    elif s1 is not None and s1 < c:
        pull_l_entry = s1
        pull_l_why = "Ближайшая структурная поддержка S1"
        pull_l_mode = "Лимитный откат к поддержке S1"
    elif sma20 is not None and sma20 < c:
        pull_l_entry = sma20
        pull_l_why = "Скользящая средняя SMA20 ниже текущей цены"
        pull_l_mode = "Лимитный откат к SMA20"

    pull_s_entry: Decimal | None = None
    pull_s_why: str | None = None
    pull_s_mode: str | None = None
    if r1 is not None and ema20 is not None and c < ema20 < r1:
        pull_s_entry = (ema20 + r1) / Decimal("2")
        pull_s_why = "Середина зоны между EMA20 и сопротивлением R1 (информационно)"
        pull_s_mode = "Отскок к зоне EMA20–R1 (инфо)"
    elif r1 is not None and r1 > c:
        pull_s_entry = r1
        pull_s_why = "Ближайшее сопротивление R1 выше цены (информационно)"
        pull_s_mode = "Отскок к сопротивлению R1 (инфо)"
    elif ema20 is not None and ema20 > c:
        pull_s_entry = ema20
        pull_s_why = "EMA20 выше текущей цены (информационно)"
        pull_s_mode = "Отскок к EMA20 (инфо)"

    plan_long_pull = (
        build_trade_plan(
            side="LONG",
            entry_ref=pull_l_entry,
            atr14=atr,
            supports=supports,
            resistances=resistances,
            lot_size=lot,
            equity_rub=equity_rub,
            risk_pct=risk_pct,
            max_pos_pct=max_pos_pct,
            side_veto_flags=conf["long_veto_flags"],
            entry_mode_ru=pull_l_mode or "Лимитный откат",
        )
        if pull_l_entry is not None and pull_l_entry > 0
        else None
    )
    plan_short_pull = (
        build_trade_plan(
            side="SHORT",
            entry_ref=pull_s_entry,
            atr14=atr,
            supports=supports,
            resistances=resistances,
            lot_size=lot,
            equity_rub=equity_rub,
            risk_pct=risk_pct,
            max_pos_pct=max_pos_pct,
            side_veto_flags=conf["short_veto_flags"],
            entry_mode_ru=pull_s_mode or "Отскок (инфо)",
        )
        if pull_s_entry is not None and pull_s_entry > 0
        else None
    )

    cards = build_indicator_cards(
        s,
        levels=levels,
        benchmark=bm,
        breadth=None,
        rs20_pp=rs20_pp,
        rs60_pp=rs60_pp,
        obv_chg10_norm=obv_chg10,
        vwap20=vwap20,
        avwap=avwap,
        avwap_bars_ago=avwap_bars_ago,
        turnovers_rub=turnovers_rub,
    )

    d20u = max(highs[n - 21 : n - 1]) if n >= 21 else None
    d20l = min(lows[n - 21 : n - 1]) if n >= 21 else None
    hints = detect_setup_hints(s, rs20_pp=rs20_pp, supports=supports, resistances=resistances)
    best_hint = hints[0] if hints else None

    atr_pct = (atr / c * HUNDRED) if (atr is not None and c > 0) else None
    s200_v = _last(s.sma200)
    s50_v = _last(s.sma50)
    return {
        "long_score": conf["long_score"],
        "short_score": conf["short_score"],
        "label_long_ru": conf["label_long_ru"],
        "label_short_ru": conf["label_short_ru"],
        "veto_flags": conf["veto_flags"],
        "veto_labels_ru": conf["veto_labels_ru"],
        "confluence": conf,
        "indicators": cards,
        "levels": {
            "supports": list(supports),
            "resistances": list(resistances),
            "supports_detail": levels["supports_detail"],
            "resistances_detail": levels["resistances_detail"],
            "s1": s1,
            "s2": supports[1] if len(supports) > 1 else None,
            "s3": supports[2] if len(supports) > 2 else None,
            "r1": r1,
            "r2": resistances[1] if len(resistances) > 1 else None,
            "r3": resistances[2] if len(resistances) > 2 else None,
            "donchian_20_high": _q(d20u),
            "donchian_20_low": _q(d20l),
            "basis_ru": "Уровни в текущей ценовой шкале скорректированного ряда (последняя скорректированная цена совпадает с фактическим закрытием ОС)",
        },
        "plan_long": {
            "at_close": plan_long_close,
            "on_pullback": plan_long_pull,
            "pullback_entry_ref": _q(pull_l_entry) if pull_l_entry is not None else None,
            "pullback_rationale_ru": pull_l_why,
        },
        "plan_short": {
            "at_close": plan_short_close,
            "on_pullback": plan_short_pull,
            "pullback_entry_ref": _q(pull_s_entry) if pull_s_entry is not None else None,
            "pullback_rationale_ru": pull_s_why,
            "short_disabled_ru": "Короткие продажи в контуре запрещены — блок SHORT только аналитический эталон.",
        },
        "setup_hints": hints[:3],
        "setup_hint_code": str(best_hint["setup_code"]) if best_hint else None,
        "setup_hint_ru": (
            f"{best_hint['setup_name_ru']} — контекст D1 совпадает (триггер H1 не проверялся)"
            + (
                " · шорт в контуре запрещён (инфо)"
                if best_hint["short_disabled_in_contour"]
                else ""
            )
            if best_hint
            else "По дневному контексту чистый сетап S1–S6 сейчас не сформирован — наблюдение"
        ),
        "sma200": _q(s200_v),
        "sma50": _q(s50_v),
        "sma20": _q(sma20),
        "atr14": _q(atr),
        "atr14_pct_calc": _q(atr_pct, PCT_Q),
        "adx14": _q(adx, Decimal("0.1")),
        "plus_di": _q(pdi, Decimal("0.1")),
        "minus_di": _q(mdi, Decimal("0.1")),
        "cmf20": _q(_last(s.cmf20), Decimal("0.0001")),
        "macd_hist": _q(_last(s.macd_hist), Decimal("0.0001")),
        "stoch_k": _q(sk, Decimal("0.1")),
        "stoch_d": _q(sd, Decimal("0.1")),
        "supertrend_dir": s.supertrend_dir[n - 1],
        "supertrend_line": _q(_last(s.supertrend_line)),
        "squeeze_on": sq,
        "bb_width_percentile": _q(bbwp, Decimal("0.1")),
        "obv_chg10_norm": _q(obv_chg10, Decimal("0.0001")),
        "adv_turnover_20d_mln_rub": _q(adv_mln, Decimal("0.1")),
        "rs_vs_mcftr_20d_pct": _q(rs20_pp, PCT_Q),
        "rs_vs_mcftr_60d_pct": _q(rs60_pp, PCT_Q),
        "change_60d_pct_calc": _q(chg60, PCT_Q),
        "above_ma200": (c > s200_v) if s200_v is not None else None,
        "above_ma50": (c > s50_v) if s50_v is not None else None,
        "above_ma20": (c > sma20) if sma20 is not None else None,
        "new_20d_high": (c > d20u) if d20u is not None else None,
        "new_20d_low": (c < d20l) if d20l is not None else None,
    }
