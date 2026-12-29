"""Pure market regime and ATR/ADX helpers — formulas identical to project strategies.

Matches `moex_agent.strategies.features.atr_wilder_series` and
`moex_agent.strategies.top100_trio.adx_wilder_series` index-by-index (verified by tests).
No imports outside stdlib and analytics.quant_*.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from statistics import median
from typing import Any

from moex_agent.analytics.quant_cycles import REGIME_LABELS_RU
from moex_agent.analytics.quant_stats import finite_float, quantile_sorted

ZERO = Decimal("0")
ONE_HUNDRED = Decimal("100")


def _d(v: Any) -> Decimal:
    return v if isinstance(v, Decimal) else Decimal(str(v))


def _wilder_rma(values: Sequence[Decimal], period: int) -> list[Decimal | None]:
    out: list[Decimal | None] = [None] * len(values)
    if period < 1 or len(values) < period:
        return out
    p_dec = Decimal(period)
    prev = sum(values[:period], ZERO) / p_dec
    out[period - 1] = prev
    for i in range(period, len(values)):
        prev = (prev * Decimal(period - 1) + values[i]) / p_dec
        out[i] = prev
    return out


def wilder_atr_series(
    highs: Sequence[Decimal], lows: Sequence[Decimal], closes: Sequence[Decimal], period: int = 14
) -> list[Decimal | None]:
    if not highs or not (len(highs) == len(lows) == len(closes)):
        return []
    trs: list[Decimal] = []
    for i in range(len(closes)):
        if i == 0:
            trs.append(highs[i] - lows[i])
        else:
            trs.append(
                max(
                    highs[i] - lows[i],
                    abs(highs[i] - closes[i - 1]),
                    abs(lows[i] - closes[i - 1]),
                )
            )
    return _wilder_rma(trs, period)


def wilder_adx_and_di_series(
    highs: Sequence[Decimal], lows: Sequence[Decimal], closes: Sequence[Decimal], period: int = 14
) -> tuple[list[Decimal | None], list[Decimal | None], list[Decimal | None]]:
    n = len(closes)
    adx_out: list[Decimal | None] = [None] * n
    pdi_out: list[Decimal | None] = [None] * n
    mdi_out: list[Decimal | None] = [None] * n
    if len(highs) != n or len(lows) != n or n < 2 * period + 1 or period < 1:
        return adx_out, pdi_out, mdi_out

    trs: list[Decimal] = []
    pdm: list[Decimal] = []
    mdm: list[Decimal] = []
    for i in range(1, n):
        trs.append(
            max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            )
        )
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        pdm.append(up if up > dn and up > 0 else ZERO)
        mdm.append(dn if dn > up and dn > 0 else ZERO)

    str_s = _wilder_rma(trs, period)
    spdm_s = _wilder_rma(pdm, period)
    smdm_s = _wilder_rma(mdm, period)

    dxs: list[Decimal] = []
    dx_bar_indices: list[int] = []
    pdis_at_dx: list[Decimal] = []
    mdis_at_dx: list[Decimal] = []
    for j in range(period - 1, len(trs)):
        st, sp, sm = str_s[j], spdm_s[j], smdm_s[j]
        if st is None or sp is None or sm is None or st <= 0:
            continue
        denom = sp + sm
        pdi = ONE_HUNDRED * sp / st
        mdi = ONE_HUNDRED * sm / st
        dxs.append((ONE_HUNDRED * abs(sp - sm) / denom) if denom > 0 else ZERO)
        dx_bar_indices.append(j + 1)
        pdis_at_dx.append(pdi)
        mdis_at_dx.append(mdi)

    adx_rma = _wilder_rma(dxs, period)
    for k in range(period - 1, len(adx_rma)):
        v = adx_rma[k]
        if v is not None and k < len(dx_bar_indices):
            bi = dx_bar_indices[k]
            adx_out[bi] = v
            pdi_out[bi] = pdis_at_dx[k]
            mdi_out[bi] = mdis_at_dx[k]
    return adx_out, pdi_out, mdi_out


def atr_at_ts_from_bars(
    bars: Sequence[Mapping[str, Any]], ts: datetime, period: int = 14
) -> Decimal | None:
    eligible = [b for b in bars if _bar_available_before(b, ts)]
    eligible.sort(key=lambda b: b["start_ts"])
    highs = [_d(b["high"]) for b in eligible]
    lows = [_d(b["low"]) for b in eligible]
    closes = [_d(b["close"]) for b in eligible]
    atrs = wilder_atr_series(highs, lows, closes, period)
    return atrs[-1] if atrs else None


def _bar_available_before(b: Mapping[str, Any], ts: datetime) -> bool:
    en = b.get("end_ts")
    if not isinstance(en, datetime) or en > ts:
        return False
    av = b.get("available_ts")
    return not (isinstance(av, datetime) and av > ts)


def compute_market_regime_from_daily(
    daily_bars: Sequence[Mapping[str, Any]], at_ts: datetime
) -> dict[str, Any]:
    eligible = [b for b in daily_bars if _bar_available_before(b, at_ts)]
    eligible.sort(key=lambda x: x["start_ts"])

    if len(eligible) < 60:
        last_en = eligible[-1].get("end_ts") if eligible else None
        return {
            "regime_code": "UNKNOWN",
            "regime_ru": REGIME_LABELS_RU["UNKNOWN"],
            "mcftr_last_close": None,
            "mcftr_sma20": None,
            "mcftr_sma50": None,
            "mcftr_adx": None,
            "mcftr_plus_di": None,
            "mcftr_minus_di": None,
            "atr14_pct": None,
            "atr_percentile_120d": None,
            "bars_used": len(eligible),
            "last_daily_bar_end": last_en.isoformat() if isinstance(last_en, datetime) else None,
            "methodology_ru": "Нужно >= 60 закрытых дневных баров MCFTR до момента входа — режим не выдумывается.",
        }

    highs = [_d(b["high"]) for b in eligible]
    lows = [_d(b["low"]) for b in eligible]
    closes = [_d(b["close"]) for b in eligible]
    atrs = wilder_atr_series(highs, lows, closes, 14)
    adxs, pdis, mdis = wilder_adx_and_di_series(highs, lows, closes, 14)

    atr_pcts = [
        (a / c * ONE_HUNDRED) for a, c in zip(atrs, closes, strict=True) if a is not None and c > 0
    ][-120:]
    atr_now = atrs[-1]
    adx_now = adxs[-1]
    pdi_now = pdis[-1]
    mdi_now = mdis[-1]
    close_now = closes[-1]
    sma20 = sum(closes[-20:], ZERO) / Decimal("20")
    sma50 = sum(closes[-50:], ZERO) / Decimal("50")
    last_en = eligible[-1].get("end_ts")
    last_en_iso = last_en.isoformat() if isinstance(last_en, datetime) else None

    if (
        atr_now is None
        or adx_now is None
        or pdi_now is None
        or mdi_now is None
        or len(atr_pcts) < 20
    ):
        return {
            "regime_code": "UNKNOWN",
            "regime_ru": REGIME_LABELS_RU["UNKNOWN"],
            "mcftr_last_close": format(close_now, "f"),
            "mcftr_sma20": format(sma20, "f"),
            "mcftr_sma50": format(sma50, "f"),
            "mcftr_adx": None,
            "mcftr_plus_di": None,
            "mcftr_minus_di": None,
            "atr14_pct": None,
            "atr_percentile_120d": None,
            "bars_used": len(eligible),
            "last_daily_bar_end": last_en_iso,
            "methodology_ru": "Недостаточно посчитанных точек ATR/ADX для классификации режима.",
        }

    atr_pct_now = atr_now / close_now * ONE_HUNDRED
    p90 = quantile_sorted(sorted(atr_pcts), Decimal("0.9"))
    pct_rank = (
        Decimal(sum(1 for x in atr_pcts if x <= atr_pct_now)) / Decimal(len(atr_pcts)) * ONE_HUNDRED
    )

    if atr_pct_now >= p90:
        code = "SHOCK"
    elif adx_now >= Decimal("22") and close_now > sma20 and pdi_now > mdi_now:
        code = "TREND_UP"
    elif adx_now >= Decimal("22") and close_now < sma20 and mdi_now > pdi_now:
        code = "TREND_DOWN"
    else:
        code = "RANGE"

    return {
        "regime_code": code,
        "regime_ru": REGIME_LABELS_RU[code],
        "mcftr_last_close": format(close_now, "f"),
        "mcftr_sma20": format(sma20.quantize(Decimal("0.01")), "f"),
        "mcftr_sma50": format(sma50.quantize(Decimal("0.01")), "f"),
        "mcftr_adx": finite_float(adx_now, 2),
        "mcftr_plus_di": finite_float(pdi_now, 2),
        "mcftr_minus_di": finite_float(mdi_now, 2),
        "atr14_pct": finite_float(atr_pct_now, 4),
        "atr_percentile_120d": finite_float(pct_rank, 2),
        "bars_used": len(eligible),
        "last_daily_bar_end": last_en_iso,
        "methodology_ru": "Режим по дневным барам MCFTR с end_ts <= момент входа: SHOCK если ATR14% >= P90(120 дней), TREND_UP/DOWN при ADX>=22 и согласии цены с SMA20 и +DI/-DI, иначе RANGE. Lookahead исключён.",
    }


def compute_breadth_from_5m(
    bars_map: Mapping[str, Sequence[Mapping[str, Any]]], at_ts: datetime
) -> dict[str, Any]:
    above = 0
    eligible_n = 0
    rvols: list[Decimal] = []
    last_bar_ends: list[datetime] = []
    for _uid, bars in bars_map.items():
        hist: list[Mapping[str, Any]] = []
        for b in bars:
            en = b.get("end_ts")
            if not isinstance(en, datetime) or en > at_ts:
                continue
            av = b.get("available_ts")
            if isinstance(av, datetime) and av > at_ts:
                continue
            hist.append(b)
        if len(hist) < 21:
            continue
        eligible_n += 1
        closes = [_d(b["close"]) for b in hist[-20:]]
        sma20 = sum(closes, ZERO) / Decimal("20")
        last_c = _d(hist[-1]["close"])
        if last_c > sma20:
            above += 1
        prev_vols = [_d(b.get("volume_lots") or 0) for b in hist[-21:-1]]
        mean_v = sum(prev_vols, ZERO) / Decimal(len(prev_vols)) if prev_vols else ZERO
        if mean_v > 0:
            rvols.append(_d(hist[-1].get("volume_lots") or 0) / mean_v)
        en_last = hist[-1]["end_ts"]
        if isinstance(en_last, datetime):
            last_bar_ends.append(en_last)

    return {
        "as_of": at_ts.isoformat(),
        "tickers_with_5m_history": eligible_n,
        "above_sma20_5m_count": above if eligible_n else None,
        "breadth_above_sma20_pct": finite_float(
            Decimal(above) / Decimal(eligible_n) * ONE_HUNDRED, 2
        )
        if eligible_n
        else None,
        "median_rvol_5m": finite_float(Decimal(str(median(rvols))), 3) if rvols else None,
        "last_5m_bar_end": max(last_bar_ends).isoformat() if last_bar_ends else None,
    }
