"""Cross-sectional MOEX factor ranks and RUSFAR cash hurdle (pure, PIT-safe, no I/O).

Methodology distilled from empirical MOEX 2023-2026 cross-sectional study:
- 5-day price reversal has near-zero RankIC (-0.0027) on MOEX -> reference only, weight 0.
- Long-horizon momentum (126/252d, proximity to 252d high), low 20d volatility and
  downside tail guard (min daily return over 20d) carry the cross-sectional signal.
- Every feature is transformed to a cross-sectional percentile rank inside the evaluated
  date's universe (ties get averaged ranks); missing values never use future data.
- Composite is a transparent average of group percentile scores, NOT a fitted ML model
  and NOT a probability of profit.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

_Q2 = Decimal("0.01")
_Q3 = Decimal("0.001")
_Q4 = Decimal("0.0001")
_Q1 = Decimal("0.1")
_SQRT_252 = Decimal("252").sqrt()

FACTOR_METHODOLOGY_RU = (
    "Прозрачный кросс-секционный факторный ранг внутри сечения этой даты (не ML-модель и не вероятность доходности): "
    "композит — среднее перцентильных рангов 0–100 трёх групп равного веса: долгий моментум (mom_126 и mom_252 по доступным барам, "
    "чем выше, тем лучше), низкая волатильность 20д (меньше годовая волатильность, тем выше ранг) и хвостовой запас (минимальный "
    "дневной ход за 20д). factor_score — перцентиль этого композита в сечении (0–100), factor_rank — место 1..N (1 = лучший). "
    "Ряд цен — PIT-скорректированная основная сессия; композит допускается при наличии mom_126, vol_20_ann и ≥2 групп (иначе н/д). "
    "5-дневный разворот (rev_5d) показан справочно с весом 0: в проверке MOEX 2023–2026 его RankIC ≈ −0.003. "
    "Amihud — б.п. хода цены на 1 млн ₽ точного оборота value_rub (нужно ≥15 точных баров из 20, иначе н/д). "
    "Внешний ML-бэктест на MOEX имел RankIC ансамбля ~0.098, но Sharpe сверх RUSFAR ~0.19 и DSR ~0.66 (<0.95)."
)


def _d(value: Any) -> Decimal:
    return Decimal(str(value))


def _opt_d(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        out = _d(value)
    except Exception:
        return None
    return out


def _mean(vals: Sequence[Decimal]) -> Decimal | None:
    if not vals:
        return None
    return sum(vals, Decimal("0")) / Decimal(len(vals))


def _std_sample(vals: Sequence[Decimal]) -> Decimal | None:
    n = len(vals)
    if n < 2:
        return None
    m = _mean(vals)
    if m is None:
        return None
    var = sum(((v - m) ** 2 for v in vals), Decimal("0")) / Decimal(n - 1)
    if var <= 0:
        return Decimal("0")
    return var.sqrt()


def stock_factor_metrics(bars: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    clean: list[Mapping[str, Any]] = []
    for b in bars:
        c = _opt_d(b.get("close"))
        if c is not None and c > 0:
            clean.append(b)
    closes = [_d(b["close"]) for b in clean]
    n = len(closes)
    rets: list[Decimal] = [
        closes[i] / closes[i - 1] - Decimal("1") for i in range(1, n) if closes[i - 1] > 0
    ]

    mom_21 = closes[-1] / closes[-22] - Decimal("1") if n >= 22 else None
    mom_126 = closes[-1] / closes[-127] - Decimal("1") if n >= 127 else None
    mom_252 = closes[-1] / closes[-253] - Decimal("1") if n >= 253 else None
    high_252_dist: Decimal | None = None
    if n >= 60:
        win = closes[-252:]
        hi = max(win)
        high_252_dist = closes[-1] / hi - Decimal("1") if hi > 0 else None

    last20_r = rets[-20:] if len(rets) >= 20 else []
    vol_20 = _std_sample(last20_r)
    vol_20_ann = vol_20 * _SQRT_252 if vol_20 is not None else None
    min_ret_20 = min(last20_r) if len(last20_r) == 20 else None
    rev_5 = closes[-1] / closes[-6] - Decimal("1") if n >= 6 else None

    amihud_terms: list[Decimal] = []
    start_i = max(1, n - 20)
    for i in range(start_i, n):
        if closes[i - 1] <= 0:
            continue
        vr = _opt_d(clean[i].get("value_rub"))
        if vr is None or vr <= 0:
            continue
        abs_ret = abs(closes[i] / closes[i - 1] - Decimal("1"))
        amihud_terms.append((abs_ret / (vr / Decimal("1000000"))) * Decimal("10000"))
    amihud_val = _mean(amihud_terms) if len(amihud_terms) >= 15 else None

    return {
        "mom_21": mom_21,
        "mom_126": mom_126,
        "mom_252": mom_252,
        "high_252_dist": high_252_dist,
        "vol_20_ann": vol_20_ann,
        "min_ret_20": min_ret_20,
        "rev_5": rev_5,
        "amihud_bps_per_mln": amihud_val,
        "amihud_exact_days": len(amihud_terms),
        "bars_used": n,
    }


def percentile_scores_0_100(values: Sequence[Decimal | None]) -> list[Decimal | None]:
    """Average-rank percentiles in (0, 100] per non-None value; None stays None.

    Ties share the mean rank, so result never depends on input row ordering.
    """
    indexed = [(i, v) for i, v in enumerate(values) if v is not None]
    n = len(indexed)
    out: list[Decimal | None] = [None] * len(values)
    if n == 0:
        return out
    ordered = sorted(indexed, key=lambda kv: kv[1])
    pos = 0
    while pos < n:
        end = pos + 1
        while end < n and ordered[end][1] == ordered[pos][1]:
            end += 1
        avg_rank_1based = (Decimal(pos + 1) + Decimal(end)) / Decimal("2")
        score = (avg_rank_1based / Decimal(n)) * Decimal("100")
        for k in range(pos, end):
            out[ordered[k][0]] = score
        pos = end
    return out


def compute_cross_sectional_factors(
    bars_by_ticker: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, dict[str, Any]]:
    tickers = sorted(bars_by_ticker.keys())
    metrics = {t: stock_factor_metrics(bars_by_ticker[t]) for t in tickers}

    mom126_p = percentile_scores_0_100([metrics[t]["mom_126"] for t in tickers])
    mom252_p = percentile_scores_0_100([metrics[t]["mom_252"] for t in tickers])
    lowvol_p = percentile_scores_0_100(
        [(-v if v is not None else None) for v in (metrics[t]["vol_20_ann"] for t in tickers)]
    )
    tail_p = percentile_scores_0_100([metrics[t]["min_ret_20"] for t in tickers])

    out: dict[str, dict[str, Any]] = {}
    for idx, t in enumerate(tickers):
        m = metrics[t]
        mom_parts = [p for p in (mom126_p[idx], mom252_p[idx]) if p is not None]
        mom_score = _mean(mom_parts)
        lv_score = lowvol_p[idx]
        tl_score = tail_p[idx]
        parts = [s for s in (mom_score, lv_score, tl_score) if s is not None]
        n_groups = len(parts)
        eligible = n_groups >= 2 and m["mom_126"] is not None and m["vol_20_ann"] is not None
        comp_raw = _mean(parts) if (eligible and parts) else None
        out[t] = {
            "eligible": eligible,
            "groups_present": n_groups,
            "composite_raw": comp_raw,
            "mom_score": mom_score,
            "lowvol_score": lv_score,
            "tail_score": tl_score,
            "metrics": m,
        }

    n_elig = sum(1 for t in tickers if out[t]["eligible"])
    if n_elig:
        comp_scores = percentile_scores_0_100([out[t]["composite_raw"] for t in tickers])
        ordered_elig = sorted(
            (t for t in tickers if out[t]["eligible"]),
            key=lambda t: (-(out[t]["composite_raw"] or Decimal("0")), t),
        )
        rank_pos_by_t = {t: pos + 1 for pos, t in enumerate(ordered_elig)}
    else:
        comp_scores = [None] * len(tickers)
        rank_pos_by_t = {}

    result: dict[str, dict[str, Any]] = {}
    for idx, t in enumerate(tickers):
        entry = out[t]
        m = entry["metrics"]
        cs_val = comp_scores[idx]
        f_score = cs_val.quantize(_Q1) if cs_val is not None else None
        f_rank = rank_pos_by_t.get(t) if entry["eligible"] else None
        result[t] = {
            "eligible": bool(entry["eligible"]),
            "factor_score": f_score,
            "factor_rank": f_rank,
            "universe_n": len(tickers),
            "eligible_n": n_elig,
            "groups_present": entry["groups_present"],
            "mom_rank_0_100": entry["mom_score"].quantize(_Q1)
            if entry["mom_score"] is not None
            else None,
            "lowvol_rank_0_100": entry["lowvol_score"].quantize(_Q1)
            if entry["lowvol_score"] is not None
            else None,
            "tail_rank_0_100": entry["tail_score"].quantize(_Q1)
            if entry["tail_score"] is not None
            else None,
            "mom_21_pct": (m["mom_21"] * Decimal("100")).quantize(_Q2)
            if m["mom_21"] is not None
            else None,
            "mom_126_pct": (m["mom_126"] * Decimal("100")).quantize(_Q2)
            if m["mom_126"] is not None
            else None,
            "mom_252_pct": (m["mom_252"] * Decimal("100")).quantize(_Q2)
            if m["mom_252"] is not None
            else None,
            "high_252_dist_pct": (m["high_252_dist"] * Decimal("100")).quantize(_Q2)
            if m["high_252_dist"] is not None
            else None,
            "vol_20_ann_pct": (m["vol_20_ann"] * Decimal("100")).quantize(_Q2)
            if m["vol_20_ann"] is not None
            else None,
            "min_ret_20_pct": (m["min_ret_20"] * Decimal("100")).quantize(_Q2)
            if m["min_ret_20"] is not None
            else None,
            "rev_5d_pct": (m["rev_5"] * Decimal("100")).quantize(_Q2)
            if m["rev_5"] is not None
            else None,
            "amihud_bps_per_mln": m["amihud_bps_per_mln"].quantize(_Q4)
            if m["amihud_bps_per_mln"] is not None
            else None,
            "amihud_exact_days": m["amihud_exact_days"],
            "bars_used": m["bars_used"],
        }
    return result


def build_cash_hurdle(rate_pct: Decimal | None, obs_date: Any) -> dict[str, Any]:
    obs_str: str | None
    if obs_date is None:
        obs_str = None
    elif hasattr(obs_date, "isoformat"):
        obs_str = obs_date.isoformat()
    else:
        obs_str = str(obs_date)
    if rate_pct is None or rate_pct <= 0:
        return {
            "rate_pct": None,
            "observation_date": obs_str,
            "cash_7d_pct": None,
            "note_ru": (
                "Ставка денежного рынка RUSFAR в БД на этот срез недоступна — планка кэша не подменяется выдуманным числом."
            ),
        }
    c7 = (rate_pct * Decimal("7") / Decimal("365")).quantize(_Q3)
    return {
        "rate_pct": rate_pct.quantize(_Q2),
        "observation_date": obs_str,
        "cash_7d_pct": c7,
        "note_ru": (
            f"RUSFAR {rate_pct.quantize(_Q2)} % годовых (наблюдение {obs_str or '—'}, MOEX ISS). Доход свободного рубля в кэше "
            f"за 7 календарных дней ~{c7} % без учёта комиссии фонда ликвидности и налогов. Это планка стоимости денег: "
            "короткая идея должна оправдывать волатильность относительно безрисковой альтернативы кэша, а не только рост к нулю."
        ),
    }


def summarize_sector_concentration(
    sector_rank_pairs: Sequence[tuple[str, int | None]], top_n: int = 20
) -> dict[str, Any]:
    ranked = sorted(
        ((sec, r) for sec, r in sector_rank_pairs if r is not None),
        key=lambda pair: (pair[1] if pair[1] is not None else 10**9, pair[0]),
    )
    top = ranked[:top_n] if top_n > 0 else []
    n_in = len(top)
    counts: dict[str, int] = {}
    for sector, _r in top:
        counts[sector] = counts.get(sector, 0) + 1
    if not n_in:
        return {
            "n_in_top": 0,
            "top_sector_ru": None,
            "top_sector_count": 0,
            "top_sector_share_pct": None,
            "note_ru": "Факторный топ сейчас не сформирован — концентрация секторов не считается.",
        }
    top_sector = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]
    share = (Decimal(top_sector[1]) * Decimal("100") / Decimal(n_in)).quantize(_Q1)
    return {
        "n_in_top": n_in,
        "top_sector_ru": top_sector[0],
        "top_sector_count": top_sector[1],
        "top_sector_share_pct": share,
        "note_ru": (
            f"В топ-{n_in} по факторному рангу самый крупный сектор — {top_sector[0]}: {top_sector[1]} из {n_in} "
            f"бумаг ({share} %). Проверка отраслевого скучивания перед набором корзины (урок отчёта: сетевые активы "
            "могут сразу занять верх рейтинга и собрать весь допустимый секторный кап)."
        ),
    }


def build_plan_cash_compare(
    plan: Mapping[str, Any] | None, cash_hurdle: Mapping[str, Any]
) -> str | None:
    if not plan:
        return None
    c7 = _opt_d(cash_hurdle.get("cash_7d_pct"))
    entry = _opt_d(plan.get("entry_ref"))
    tp1 = _opt_d(plan.get("tp1"))
    if c7 is None or entry is None or tp1 is None or entry <= 0 or tp1 <= entry:
        return None
    tp1_pct = ((tp1 / entry) - Decimal("1")) * Decimal("100")
    tp1_q = tp1_pct.quantize(_Q2)
    diff_q = (tp1_pct - c7).quantize(_Q2)
    return (
        f"Потенциал до TP1 +{tp1_q} % от ориентира входа против ~{c7} % дохода рублёвого кэша под RUSFAR за 7 календ. дней "
        f"(Δ {diff_q} п.п. до комиссий/спреда — оценка масштаба премии к цене денег, а не прогноз срока достижения TP1)."
    )
