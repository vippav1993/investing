"""Fundamentals, analyst sentiment and info-noise integration (pure compute + local snapshot load).

Methodology & formulas come from the verified fund_stock_card v1.0 study:
- `null` is never converted to zero; missing mood is not "neutral".
- Multiples are only shown with usability flags; dynamic staleness also checked vs LTM period end.
- Broker mood breadth-adjusted score uses sqrt(n_eff/(n_eff+2)); percentile uses avg_idx/(N-1)*100.
- Dohod UK factor model is never mixed with broker consensus; forum stats are not facts.
- Snapshot fields carry explicit as_of_date; price-dependent multiples and target potentials are
  recomputed against current main-session close from our DB.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from moex_agent.analytics.serialization import to_utc
from moex_agent.core.time import MSK

_Q2 = Decimal("0.01")
_LTM_MAX_AGE_DAYS = 210

D_COMPONENT_RU: dict[str, str] = {
    "value_pe_earnings_yield": "Доходность прибыли E/P (обратный P/E)",
    "value_ev_ebitda_inverse": "Обратный EV/EBITDA",
    "value_fcf_yield": "Доходность FCF",
    "quality_roe": "Рентабельность капитала ROE",
    "quality_ebitda_margin": "Маржа EBITDA",
    "balance_net_debt_ebitda": "Долговая нагрузка (обратная ЧД/EBITDA)",
    "growth_revenue_fy": "Рост выручки/дохода FY г/г",
    "growth_net_income_fy_or_override": "Рост ЧП г/г (с перекрытием из релиза)",
}

GUARDRAILS_RU: list[str] = [
    "null — это отсутствие данных, а не 0; настроение брокеров null — не «нейтральное мнение».",
    "Мультипликаторы смотреть только при *_usable == true; убыточный LTM, старый LTM и доказанно битые данные агрегатора исключены.",
    "Фундаментальный балл LTM смотрит назад и не является вероятностью роста; высокий скор не отменяет дивидендные моратории и шоки после даты LTM.",
    "Модель УК «ДОХОДЪ» — отдельная факторная модель УК, а не консенсус аналитиков рынка.",
    "Активность форума и лайки постов — поток внимания/эмоции, а не проверенные факты; кредитные рейтинги не приравниваются к рейтингам акций.",
    "Целевые цены аналитиков указаны с их датой; старые таргеты до движения рынка не равны свежему консенсусу — проверяйте дату и уверенность охвата.",
]


def default_fund_snapshot_path() -> Path:
    env_path = os.environ.get("MOEX_FUND_SNAPSHOT_PATH", "").strip()
    if env_path:
        return Path(env_path)
    cfg_dir = Path(__file__).resolve().parents[3] / "config"
    candidates = sorted(cfg_dir.glob("fund_sentiment_snapshot_*.json"))
    if candidates:
        return candidates[-1]
    return cfg_dir / "fund_sentiment_snapshot_2026_12_27.json"


@lru_cache(maxsize=4)
def _read_snapshot_cached(path_str: str) -> dict[str, Any]:
    raw = json.loads(Path(path_str).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("cards"), dict):
        raise ValueError("FUND_SNAPSHOT_INVALID")
    return raw


def load_fund_snapshot(path: Path | None = None) -> dict[str, Any]:
    p = path if path is not None else default_fund_snapshot_path()
    return _read_snapshot_cached(str(p.resolve()))


def _d(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = Decimal(str(value))
    except Exception:
        return None
    return out


def median_d(values: Sequence[Decimal]) -> Decimal | None:
    s = sorted(values)
    n = len(s)
    if n == 0:
        return None
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return (s[mid - 1] + s[mid]) / Decimal("2")


def bundle_percentile_0_100(values: Sequence[Decimal | None]) -> list[Decimal | None]:
    """Exact study percentile: avg_idx(0-based mean index)/(N-1)*100 rounded to 0.01."""
    indexed = sorted((v, i) for i, v in enumerate(values) if v is not None)
    n = len(indexed)
    out: list[Decimal | None] = [None] * len(values)
    if n == 0:
        return out
    if n == 1:
        out[indexed[0][1]] = Decimal("50.00")
        return out
    pos = 0
    while pos < n:
        end = pos + 1
        while end < n and indexed[end][0] == indexed[pos][0]:
            end += 1
        avg_idx = (Decimal(pos) + Decimal(end - 1)) / Decimal("2")
        p = (avg_idx / Decimal(n - 1) * Decimal("100")).quantize(_Q2, rounding=ROUND_HALF_UP)
        for k in range(pos, end):
            out[indexed[k][1]] = p
        pos = end
    return out


def broker_mood_score(
    n_bull: int,
    n_bear: int,
    n_views: int,
    n_eff: Decimal | None,
    pot_med_pct: Decimal | None,
) -> Decimal | None:
    if n_views <= 0 or n_eff is None or n_eff <= 0:
        return None
    balance = Decimal(n_bull - n_bear) / Decimal(n_views)
    pot_soft = (
        Decimal("20") * pot_med_pct / (abs(pot_med_pct) + Decimal("20"))
        if pot_med_pct is not None
        else Decimal("0")
    )
    raw_cont = Decimal("50") + Decimal("25") * balance + pot_soft
    bm = (n_eff / (n_eff + Decimal("2"))).sqrt()
    mood = Decimal("50") + (raw_cont - Decimal("50")) * bm
    clamped = max(Decimal("0"), min(Decimal("100"), mood))
    return clamped.quantize(_Q2, rounding=ROUND_HALF_UP)


def compute_live_valuation(
    card: Mapping[str, Any], price_now: Decimal | None, today_msk: date
) -> dict[str, Any]:
    ltm_end_str = card.get("ltm_period_end")
    ltm_date: date | None = None
    if isinstance(ltm_end_str, str) and ltm_end_str:
        try:
            ltm_date = date.fromisoformat(ltm_end_str)
        except ValueError:
            ltm_date = None
    ltm_age_days = (today_msk - ltm_date).days if ltm_date is not None else None
    stale_now = (
        bool(card.get("stale_flag"))
        or ltm_date is None
        or (ltm_age_days is not None and ltm_age_days > _LTM_MAX_AGE_DAYS)
    )

    price_ref = _d(card.get("price_ref_close"))
    shares = _d(card.get("shares_total"))
    pe_b = _d(card.get("pe_basis_earnings_bln"))
    bv_b = _d(card.get("bv_basis_bln"))
    nd_b = _d(card.get("net_debt_bln"))
    eb_b = _d(card.get("ebitda_bln"))
    cap_ref = _d(card.get("issuer_cap_ref_bln"))

    pe_now: Decimal | None = None
    pb_now: Decimal | None = None
    ev_now: Decimal | None = None
    fcf_now: Decimal | None = None
    div_ltm_yield_now: Decimal | None = None

    if price_now is not None and price_now > 0:
        if pe_b is not None and pe_b > 0 and shares is not None and shares > 0:
            pe_now = (price_now / (pe_b * Decimal("1e9") / shares)).quantize(
                Decimal("0.001"), rounding=ROUND_HALF_UP
            )
        if bv_b is not None and bv_b > 0 and shares is not None and shares > 0:
            pb_now = (price_now / (bv_b * Decimal("1e9") / shares)).quantize(
                Decimal("0.001"), rounding=ROUND_HALF_UP
            )
        if (
            cap_ref is not None
            and price_ref is not None
            and price_ref > 0
            and nd_b is not None
            and eb_b is not None
            and eb_b > 0
        ):
            cap_now = cap_ref * (price_now / price_ref)
            ev_now = ((cap_now + nd_b) / eb_b).quantize(_Q2, rounding=ROUND_HALF_UP)
        fcf_ref = _d(card.get("fcf_yield_ref_pct"))
        if fcf_ref is not None and price_ref is not None and price_ref > 0:
            fcf_now = (fcf_ref * (price_ref / price_now)).quantize(_Q2, rounding=ROUND_HALF_UP)
        div_ref = _d(card.get("div_ltm_yield_ref_pct"))
        if div_ref is not None and price_ref is not None and price_ref > 0:
            div_ltm_yield_now = (div_ref * (price_ref / price_now)).quantize(
                _Q2, rounding=ROUND_HALF_UP
            )

    pe_u = (
        bool(card.get("pe_usable_ref"))
        and not stale_now
        and pe_now is not None
        and Decimal("0") < pe_now <= Decimal("150")
    )
    pb_u = (
        bool(card.get("pb_usable_ref"))
        and not stale_now
        and pb_now is not None
        and Decimal("0") < pb_now <= Decimal("30")
    )
    ev_u = (
        bool(card.get("ev_usable_ref"))
        and not stale_now
        and ev_now is not None
        and Decimal("0") < ev_now <= Decimal("50")
    )

    return {
        "price_now": price_now,
        "ltm_period_end": ltm_end_str,
        "ltm_age_days": ltm_age_days,
        "stale_now": stale_now,
        "loss_making": bool(card.get("loss_making")),
        "pe_now": pe_now,
        "pe_usable_now": pe_u,
        "pb_now": pb_now,
        "pb_usable_now": pb_u,
        "ev_ebitda_now": ev_now,
        "ev_usable_now": ev_u,
        "fcf_yield_now_pct": fcf_now,
        "div_ltm_yield_now_pct": div_ltm_yield_now,
        "roe_ltm_pct": card.get("roe_ltm_pct") if not stale_now else None,
        "nd_ebitda": card.get("nd_ebitda") if not stale_now else None,
        "ebitda_margin_pct": card.get("ebitda_margin_pct") if not stale_now else None,
    }


def compute_live_mood(card: Mapping[str, Any], price_now: Decimal | None) -> dict[str, Any]:
    m = card.get("mood") or {}
    n_views = int(m.get("n_views") or 0)
    cov = str(m.get("coverage") or ("none" if n_views == 0 else "low"))
    n_eff = _d(m.get("n_eff"))
    t_med = _d(m.get("pot_target_med_rub"))
    pot_now: Decimal | None = None
    if t_med is not None and t_med > 0 and price_now is not None and price_now > 0:
        pot_now = ((t_med / price_now) - Decimal("1")) * Decimal("100")
    mood_ba = (
        broker_mood_score(
            int(m.get("n_bull") or 0),
            int(m.get("n_bear") or 0),
            n_views,
            n_eff if n_eff is not None else (Decimal("1") if n_views == 1 else None),
            pot_now,
        )
        if n_views > 0
        else None
    )
    return {
        "mood_ba_now": mood_ba,
        "mood_coverage": cov if mood_ba is not None else "none",
        "mood_n_views": n_views,
        "mood_n_bull": int(m.get("n_bull") or 0),
        "mood_n_bear": int(m.get("n_bear") or 0),
        "mood_n_neutral": max(0, n_views - int(m.get("n_bull") or 0) - int(m.get("n_bear") or 0)),
        "mood_pot_now_pct": pot_now.quantize(_Q2) if pot_now is not None else None,
        "mood_target_med_rub": t_med,
        "mood_base_date": m.get("base_date"),
        "mood_polarized": bool(m.get("polarized")),
        "mood_affiliate_n": int(m.get("affiliate_n") or 0),
        "mood_score_basis": m.get("score_basis"),
    }


def noise_regime_info(
    score: Decimal | None,
    fund_share: Any,
    mc_share: Any,
    news_30d: int,
) -> dict[str, Any]:
    fs = _d(fund_share)
    mc = _d(mc_share)
    f_pct = fs if fs is not None else Decimal("0")
    mc_pct = mc if mc is not None else Decimal("0")
    s = score if score is not None else Decimal("0")
    if score is None:
        code, label = "NO_DATA", "Инфошум: нет данных снимка"
    elif s >= Decimal("67") and f_pct >= Decimal("35"):
        code, label = "HIGH_EVENT", "Высокий событийный поток (доля фундаментальных триггеров ≥35%)"
    elif s >= Decimal("67"):
        code, label = (
            "HIGH_NOISE",
            "Экстремальный инфошум (перегрев внимания — проверять сигнал на шум)",
        )
    elif s <= Decimal("33") and news_30d < 40:
        code, label = "QUIET", "Относительно тихий новостной фон"
    else:
        code, label = "MEDIUM", "Средняя новостная активность"
    mc_heavy = mc_pct >= Decimal("30") and f_pct < Decimal("25")
    return {
        "code": code,
        "label_ru": label,
        "mc_heavy_flag": mc_heavy,
        "mc_note_ru": "Высокая доля комментариев движения цены в ленте при малой доле фундаментальных тем — шумовой характер потока."
        if mc_heavy
        else None,
    }


def classify_moex_notice(title: str) -> tuple[str, Decimal]:
    """Exact ordered if-rules and weights from study §1.7 (repo routine weight 0)."""
    low = title.lower()
    if "репо" in low:
        return "repo_routine", Decimal("0")
    if "дискретн" in low and "аукцион" in low:
        return "discrete_auction", Decimal("2")
    if "дестабилизаци" in low:
        return "destabilization_measures", Decimal("3")
    if ("приостановлен" in low or "возобновлен" in low) and ("торгов" in low or "торги" in low):
        return "trading_halt_or_resume", Decimal("2.5")
    if "листинг" in low or (("включение" in low or "исключение" in low) and "торгов" in low):
        return "listing_event", Decimal("2")
    if ("лот" in low or "шаг цены" in low) and "изменен" in low:
        return "lot_or_minstep_change", Decimal("1.5")
    if "индекс" in low and any(
        w in low for w in ("состав", "пересмотр", "базу расчета", "базу расчёта")
    ):
        return "index_composition_change", Decimal("1")
    if "риск" in low or "маржинальн" in low:
        return "risk_parameters", Decimal("1")
    return "other_exchange_notice", Decimal("0.5")


def is_dividend_price_adjustment(title: str, body: str = "") -> bool:
    low = (title + " " + body[:2000]).lower()
    has_adj = "корректировка расчётной цены" in low or "корректировка расчетной цены" in low
    return has_adj and "дивиденд" in low


@lru_cache(maxsize=512)
def _ticker_re(t: str) -> re.Pattern[str]:
    return re.compile(r"(?<![A-Za-z0-9А-Яа-яЁё])" + re.escape(t) + r"(?![A-Za-z0-9А-Яа-яЁё])")


def extract_tickers_from_notice(
    title: str,
    body: str,
    known_tickers: Sequence[str],
    isin_to_ticker: Mapping[str, str] | None = None,
) -> list[str]:
    """Exact boundary ticker match in title + exact ISIN match in title/body."""
    found: set[str] = set()
    for t in known_tickers:
        if t and _ticker_re(t).search(title):
            found.add(t)
    if isin_to_ticker:
        for isin in set(re.findall(r"RU[A-Z0-9]{10}", (title + " " + body).upper())):
            mapped_t = isin_to_ticker.get(isin)
            if mapped_t:
                found.add(mapped_t)
    return sorted(found)


def _parse_pub_ts(val: Any) -> datetime | None:
    if isinstance(val, datetime):
        return to_utc(val)
    if isinstance(val, str) and val:
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return to_utc(dt)
    return None


def compute_live_exchange_metrics(
    doc_rows: Sequence[Mapping[str, Any]],
    universe_tickers: Sequence[str],
    today_msk: date,
    now_utc: datetime,
) -> dict[str, Any]:
    """Live 30-day MOEX exchange-notice metrics from documents rows (PIT available_ts <= now)."""
    u_list = sorted(set(universe_tickers))
    u_set = set(u_list)
    now_u = to_utc(now_utc)
    win30_from = today_msk - timedelta(days=29)
    win30_to = today_msk

    acc: dict[str, dict[str, Any]] = {
        t: {
            "non_repo": 0,
            "w_sum": Decimal("0"),
            "disc": 0,
            "halt": 0,
            "listing": 0,
            "non_div_destab": 0,
            "notices": [],
        }
        for t in u_list
    }
    docs_used = 0
    for row in doc_rows:
        pub = _parse_pub_ts(row.get("published_ts"))
        if pub is None or pub > now_u:
            continue
        pub_d = pub.astimezone(MSK).date()
        if pub_d < win30_from or pub_d > win30_to:
            continue
        meta = row.get("metadata") or {}
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except ValueError:
                meta = {}
        title = str(row.get("title") or "")
        cat = str(meta.get("category") or classify_moex_notice(title)[0])
        if cat == "repo_routine":
            continue
        docs_used += 1
        raw_hits = row.get("tickers") or []
        if isinstance(raw_hits, str):
            raw_hits = [raw_hits]
        tickers_doc = [str(x) for x in raw_hits]
        breadth = len(tickers_doc)
        base_w = _d(meta.get("base_weight")) or classify_moex_notice(title)[1]
        w_mult = Decimal("0.15") if breadth > 15 else Decimal("1")
        w_eff = base_w * w_mult
        div_adj = bool(meta.get("dividend_price_adjustment")) or is_dividend_price_adjustment(title)
        cat_ru = {
            "discrete_auction": "Дискретный аукцион",
            "destabilization_measures": (
                "Корректировка расчётной цены на дивидендный гэп (не штраф)"
                if div_adj
                else "Мера против дестабилизации цен"
            ),
            "trading_halt_or_resume": "Остановка/возобновление торгов",
            "listing_event": "Изменение листинга/списка",
            "lot_or_minstep_change": "Лот / шаг цены",
            "index_composition_change": "Состав/пересмотр индекса",
            "risk_parameters": "Параметры риска / маржинальности",
        }.get(cat, "Уведомление биржи")

        item_info = {
            "date": pub_d.isoformat(),
            "category": cat,
            "category_ru": cat_ru,
            "title": title,
            "url": str(row.get("source_url") or ""),
            "w": w_eff,
            "pub_ts": pub,
            "div_adj": div_adj,
        }
        for t in tickers_doc:
            if t not in u_set:
                continue
            a = acc[t]
            a["non_repo"] += 1
            a["w_sum"] += w_eff
            if cat == "discrete_auction":
                a["disc"] += 1
            elif cat == "trading_halt_or_resume":
                a["halt"] += 1
            elif cat == "listing_event":
                a["listing"] += 1
            elif cat == "destabilization_measures" and not div_adj:
                a["non_div_destab"] += 1
            a["notices"].append(item_info)

    w_series = [acc[t]["w_sum"] for t in u_list]
    pcts = bundle_percentile_0_100(w_series)
    by_t: dict[str, dict[str, Any]] = {}
    for i, t in enumerate(u_list):
        a = acc[t]
        ns = sorted(a["notices"], key=lambda x: (-x["w"], x["pub_ts"], x["title"]))
        latest = max(a["notices"], key=lambda x: (x["pub_ts"], x["title"]), default=None)
        top_out = [
            {
                "date": x["date"],
                "category_ru": x["category_ru"],
                "title": x["title"],
                "url": x["url"],
            }
            for x in ns[:3]
        ]
        lat_out = None
        if latest is not None:
            lat_out = {
                "date": latest["date"],
                "title": latest["title"],
                "category_ru": latest["category_ru"],
                "url": latest["url"],
            }
        by_t[t] = {
            "non_repo_30d_n": a["non_repo"],
            "weighted_exchange_30d": a["w_sum"].quantize(_Q2),
            "weighted_exchange_pct": pcts[i],
            "discrete_auctions_30d_n": a["disc"],
            "halts_30d_n": a["halt"],
            "listing_events_30d_n": a["listing"],
            "non_div_destab_30d_n": a["non_div_destab"],
            "latest_notice": lat_out,
            "top_notices_live": top_out,
        }
    meta_out = {
        "live_source": "documents: MOEX_ISS_SITENEWS (официальный ISS уведомлений MOEX)",
        "live_docs_present": docs_used > 0,
        "docs_in_window_count": docs_used,
        "window_30d_from": win30_from.isoformat(),
        "window_30d_to": win30_to.isoformat(),
        "note_ru": (
            "Живые уведомления MOEX ISS /sitenews без рутинного РЕПО за 30 календарных дат; дискретные аукционы и остановки — счётчики фактических событий. "
            "Категория дестабилизации отдельно помечает штатную корректировку расчётной цены на дивидендный гэп — она не приравнивается к штрафу биржи."
            if docs_used > 0
            else "Таблица живых уведомлений MOEX в БД пока пуста за окно (синхронизация по cron/скрипту) — нулевые счётчики ниже означают ОТСУТСТВИЕ ЗАГРУЖЕННЫХ ДАННЫХ, а не доказанное отсутствие мер биржи!"
        ),
    }
    return {"by_ticker": by_t, "meta": meta_out}


def classify_fund_regime(
    *,
    fund_score: Decimal | None,
    median_f: Decimal | None,
    mood_pct: Decimal | None,
    mood_coverage: str,
    trap_flags: Sequence[str],
    noise_score_snap: Decimal | None,
    live_exch: Mapping[str, Any] | None,
) -> dict[str, Any]:
    live_present = bool(live_exch and live_exch.get("_live_present", True))
    disc = int((live_exch or {}).get("discrete_auctions_30d_n") or 0)
    halt = int((live_exch or {}).get("halts_30d_n") or 0)
    fs_txt = f"{fund_score.quantize(_Q2)}" if fund_score is not None else "н/д"
    med_txt = f"{median_f.quantize(_Q2)}" if median_f is not None else "н/д"

    if live_present and (disc > 0 or halt > 0):
        return {
            "code": "EXCHANGE_STRESS",
            "badge_ru": "Мера биржи: аукцион/пауза",
            "reason_ru": f"За 30 календ. дней в уведомлениях MOEX: {disc} дискретных аукционов и {halt} остановок торгов — принудительная волатильность и риск исполнения заявки (не обычный фундаментальный сигнал).",
        }
    if trap_flags and fund_score is not None and median_f is not None and fund_score >= median_f:
        return {
            "code": "VALUE_TRAP_FLAG",
            "badge_ru": "Ловушка высокого LTM-скора",
            "reason_ru": f"LTM-скор {fs_txt} ≥ медианы сечения {med_txt}, но есть флаг-ловушка: {trap_flags[0]} Не покупать только по механической дешевизне LTM.",
        }
    if (
        noise_score_snap is not None
        and noise_score_snap >= Decimal("67")
        and (fund_score is None or fund_score < Decimal("40"))
    ):
        return {
            "code": "NOISE_WITHOUT_FUND",
            "badge_ru": "Шум без фунд. подушки",
            "reason_ru": f"Инфошум снимка {noise_score_snap} ≥ 67 при слабом или отключённом фундаментальном скоре ({fs_txt}) — событийный поток без фундаментальной подушки.",
        }
    if (
        fund_score is not None
        and median_f is not None
        and fund_score >= median_f
        and mood_pct is not None
        and mood_pct >= Decimal("65")
        and mood_coverage in ("high", "medium")
    ):
        return {
            "code": "FUND_MOOD_CONFLUENCE",
            "badge_ru": "Фундамент + брокеры совпадают",
            "reason_ru": f"LTM-скор {fs_txt} ≥ медианы {med_txt}, перцентиль настроения брокеров {mood_pct} ≥ 65 при уверенности охвата {mood_coverage}. Это кандидат на глубокий разбор, а не автосигнал — проверить ценовой триггер TA и дату мнений.",
        }
    if (
        mood_pct is not None
        and mood_pct <= Decimal("25")
        and mood_coverage != "none"
        and fund_score is not None
        and median_f is not None
        and fund_score >= median_f
    ):
        return {
            "code": "LTM_ABOVE_MOOD",
            "badge_ru": "LTM выше настроения брокеров",
            "reason_ru": f"Высокий LTM-скор ({fs_txt}) при нижнем перцентиле настроения брокеров ({mood_pct}) — расхождение LTM-отчёта и ожиданий; проверить свежие шоки после даты LTM.",
        }
    if (
        fund_score is not None
        and median_f is not None
        and fund_score < median_f
        and mood_pct is not None
        and mood_pct <= Decimal("25")
        and mood_coverage != "none"
    ):
        return {
            "code": "WEAK_FUND_AND_MOOD",
            "badge_ru": "Слабы фундамент и брокеры",
            "reason_ru": f"LTM-скор {fs_txt} ниже медианы {med_txt} и настроение в нижних 25% (перцентиль {mood_pct}) — усреднение падения без перелома фундаментала рискованно.",
        }
    return {
        "code": "MIXED_FUND",
        "badge_ru": "Смешанный фон",
        "reason_ru": f"Выраженного совпадения трёх осей нет (LTM-скор {fs_txt}, перцентиль настроения {str(mood_pct) if mood_pct is not None else 'нет данных'}, рыночных аварий биржи в live не выявлено{'' if live_present else ', live-уведомления MOEX ещё не загружены'}) — смотреть TA-триггер, план и риски карточки.",
    }


def compute_fund_indexes(
    cards: Mapping[str, Mapping[str, Any]],
    price_by_ticker: Mapping[str, Decimal | None],
    today_msk: date,
) -> dict[str, Any]:
    t_list = sorted(price_by_ticker.keys())
    moods = [
        compute_live_mood(cards[t], price_by_ticker[t]) if t in cards else None for t in t_list
    ]
    mood_vals = [m["mood_ba_now"] if m is not None else None for m in moods]
    pcts = bundle_percentile_0_100(mood_vals)
    f_vals: list[Decimal | None] = []
    for t in t_list:
        if t not in cards:
            f_vals.append(None)
            continue
        raw_f = _d(cards[t].get("fund_score"))
        v = compute_live_valuation(cards[t], price_by_ticker[t], today_msk)
        f_vals.append(raw_f if not v["stale_now"] else None)
    f_non = [x for x in f_vals if x is not None]
    med_f = median_d(f_non)
    mood_pct_map = {t: pcts[i] for i, t in enumerate(t_list)}
    mood_now_map = {t: mood_vals[i] for i, t in enumerate(t_list)}
    return {
        "mood_pct_by_ticker": mood_pct_map,
        "mood_now_by_ticker": mood_now_map,
        "median_f_score": med_f,
        "f_valid_count": len(f_non),
        "mood_valid_count": sum(1 for x in mood_vals if x is not None),
    }


def summarize_card_core(
    card: Mapping[str, Any] | None,
    price_now: Decimal | None,
    today_msk: date,
    snap_as_of: date | None,
    mood_pct: Decimal | None,
    median_f: Decimal | None,
    live_exch: Mapping[str, Any] | None,
    live_present: bool,
) -> dict[str, Any]:
    if card is None:
        return {
            "available": False,
            "fund_regime": {
                "code": "NO_CARD",
                "badge_ru": "Нет карточки фундамента",
                "reason_ru": "По этой бумаге нет карточки в загруженном снимке фундамента/шума — скрининг только по TA и настроению невозможен.",
            },
        }
    val = compute_live_valuation(card, price_now, today_msk)
    m = compute_live_mood(card, price_now)
    nsec = card["noise"]
    nr = noise_regime_info(
        _d(nsec.get("score")),
        nsec.get("fund_topic_share_pct"),
        nsec.get("mc_share_pct"),
        int(nsec.get("news_30d") or 0),
    )
    raw_f = _d(card.get("fund_score"))
    f_score_now = raw_f if not val["stale_now"] else None
    ex_for_reg = dict(live_exch or {})
    ex_for_reg["_live_present"] = live_present
    regime = classify_fund_regime(
        fund_score=f_score_now,
        median_f=median_f,
        mood_pct=mood_pct,
        mood_coverage=m["mood_coverage"],
        trap_flags=[str(x) for x in (card.get("trap_flags") or [])],
        noise_score_snap=_d(nsec.get("score")),
        live_exch=ex_for_reg,
    )
    div = card.get("dividends") or []
    next_div = div[0] if div else None
    age_days = (today_msk - snap_as_of).days if snap_as_of is not None else None
    ex_counts = (
        {
            "disc": int(live_exch.get("discrete_auctions_30d_n") or 0),
            "halt": int(live_exch.get("halts_30d_n") or 0),
            "w_exch": live_exch.get("weighted_exchange_30d"),
            "non_repo": int(live_exch.get("non_repo_30d_n") or 0),
        }
        if live_exch and live_present
        else {"disc": None, "halt": None, "w_exch": None, "non_repo": None}
    )
    return {
        "available": True,
        "fund_score": f_score_now,
        "fund_cov_w_pct": card.get("fund_cov_w_pct"),
        "has_trap_flag": bool(card.get("trap_flags")),
        "pe_now": val["pe_now"] if val["pe_usable_now"] else None,
        "pe_usable_now": val["pe_usable_now"],
        "ev_now": val["ev_ebitda_now"] if val["ev_usable_now"] else None,
        "roe_ltm_pct": val["roe_ltm_pct"],
        "ltm_period_end": val["ltm_period_end"],
        "stale_now": val["stale_now"],
        "div_ltm_yield_now_pct": val["div_ltm_yield_now_pct"],
        "mood_ba_now": m["mood_ba_now"],
        "mood_pct_now": mood_pct,
        "mood_coverage": m["mood_coverage"],
        "mood_polarized": m["mood_polarized"],
        "mood_base_date": m["mood_base_date"],
        "noise_score_snap": nsec.get("score"),
        "noise_regime_code": nr["code"],
        "noise_regime_label": nr["label_ru"],
        "noise_direct_share_pct": nsec.get("direct_share_pct"),
        "noise_snap_date": snap_as_of.isoformat() if snap_as_of else None,
        "snap_age_days": age_days,
        "live_disc_30d": ex_counts["disc"],
        "live_halt_30d": ex_counts["halt"],
        "live_w_exch_30d": ex_counts["w_exch"],
        "next_div": (
            {
                "amount_rub": next_div.get("amount_rub"),
                "code": next_div.get("approval_code"),
                "label_ru": next_div.get("approval_label_ru"),
                "reg_date": next_div.get("reg_date"),
                "last_buy": next_div.get("last_buy_date"),
                "vosa": next_div.get("vosa_date"),
            }
            if next_div
            else None
        ),
        "fund_regime": regime,
    }


def build_fund_card_detail(
    card: Mapping[str, Any] | None,
    *,
    ticker: str,
    price_now: Decimal | None,
    last_bar_date: str | None,
    today_msk: date,
    snap_as_of: date | None,
    snap_meta: Mapping[str, Any],
    mood_pct: Decimal | None,
    median_f: Decimal | None,
    live_exch: Mapping[str, Any] | None,
    live_meta: Mapping[str, Any],
    cash_hurdle: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    core = summarize_card_core(
        card,
        price_now,
        today_msk,
        snap_as_of,
        mood_pct,
        median_f,
        live_exch,
        bool(live_meta.get("live_docs_present")),
    )
    if card is None:
        return {
            "ticker": ticker,
            "found": False,
            "summary": core,
            "guardrails_ru": GUARDRAILS_RU,
        }
    val = compute_live_valuation(card, price_now, today_msk)
    m_full = card["mood"]
    m_live = compute_live_mood(card, price_now)
    views_out = []
    for v in (m_full.get("views") or [])[:5]:
        vr = dict(v)
        tp = _d(v.get("target_rub"))
        if tp is not None and price_now is not None and price_now > 0:
            vr["pot_now_pct"] = (((tp / price_now) - Decimal("1")) * Decimal("100")).quantize(_Q2)
        else:
            vr["pot_now_pct"] = None
        views_out.append(vr)

    comps_out = []
    for c in card.get("fund_components") or []:
        if c.get("used"):
            comps_out.append(
                {
                    "label_ru": D_COMPONENT_RU.get(
                        str(c.get("component")), str(c.get("component"))
                    ),
                    "raw": c.get("raw"),
                    "pct": c.get("pct"),
                    "weight": c.get("w"),
                }
            )

    next_div_list = card.get("dividends") or []
    ex_le = live_exch or {}

    basis_note = (
        f"Мультипликаторы и потенциал целей пересчитаны к закрытию основной сессии {last_bar_date or '—'} из нашей БД"
        + (
            f" ({price_now} ₽)"
            if price_now is not None
            else " (цена в БД отсутствует — пересчёт невозможен)"
        )
        + f"; исходный ценовой эталон пакета — закрытие ОС {card.get('price_ref_date')} ({card.get('price_ref_close')} ₽). "
        f"Потенциал целей без будущих дивидендов, если брокер явно не указал совокупную доходность. Снимок карточек собран {snap_meta.get('as_of_date')}."
    )

    return {
        "ticker": ticker,
        "found": True,
        "company_short": card.get("company_short"),
        "share_class": card.get("share_class"),
        "ord_ticker": card.get("ord_ticker"),
        "sector_group": card.get("sector_group"),
        "peer_pool_label": card.get("peer_pool_label"),
        "price_now": price_now,
        "last_bar_date": last_bar_date,
        "snapshot_as_of_date": snap_meta.get("as_of_date"),
        "snapshot_age_days": core["snap_age_days"],
        "basis_note_ru": basis_note,
        "fund_regime": core["fund_regime"],
        "fundamental": {
            "score": core["fund_score"],
            "score_is_verified_at_ref_price": True,
            "null_reason": card.get("fund_null_reason"),
            "coverage_w_pct": card.get("fund_cov_w_pct"),
            "trap_flags": card.get("trap_flags") or [],
            "ltm_period_end": val["ltm_period_end"],
            "stale_now": val["stale_now"],
            "loss_making": val["loss_making"],
            "pe_now": val["pe_now"],
            "pe_usable_now": val["pe_usable_now"],
            "pe_excl_reason": card.get("pe_excl_reason"),
            "pb_now": val["pb_now"],
            "pb_usable_now": val["pb_usable_now"],
            "ev_ebitda_now": val["ev_ebitda_now"],
            "ev_usable_now": val["ev_usable_now"],
            "ev_excl_reason": card.get("ev_excl_reason"),
            "fcf_yield_now_pct": val["fcf_yield_now_pct"] if not val["stale_now"] else None,
            "div_ltm_yield_now_pct": val["div_ltm_yield_now_pct"] if not val["stale_now"] else None,
            "div_ltm_ps": card.get("div_ltm_ps"),
            "roe_ltm_pct": val["roe_ltm_pct"],
            "nd_ebitda": val["nd_ebitda"],
            "ebitda_margin_pct": val["ebitda_margin_pct"],
            "bank_ratios": card.get("bank_ratios") if not val["stale_now"] else None,
            "components_used": comps_out,
            "source_url_ifrs": card.get("source_url_ifrs"),
        },
        "sentiment": {
            "mood_ba_now": m_live["mood_ba_now"],
            "mood_pct_now": mood_pct,
            "coverage_confidence": m_live["mood_coverage"],
            "score_basis": m_live["mood_score_basis"],
            "n_views": m_live["mood_n_views"],
            "n_bull": m_live["mood_n_bull"],
            "n_neutral": m_live["mood_n_neutral"],
            "n_bear": m_live["mood_n_bear"],
            "pot_now_pct": m_live["mood_pot_now_pct"],
            "target_med_rub": m_live["mood_target_med_rub"],
            "base_date": m_live["mood_base_date"],
            "polarized": m_live["mood_polarized"],
            "affiliate_n": m_live["mood_affiliate_n"],
            "mood_label_ref_snapshot": m_full.get("mood_label_ref"),
            "views": views_out,
            "open_ideas_inst": m_full.get("open_ideas_inst"),
            "open_ideas_all_n": m_full.get("open_ideas_all_n"),
        },
        "noise_snapshot": {
            **card["noise"],
            "regime_info": noise_regime_info(
                _d(card["noise"].get("score")),
                card["noise"].get("fund_topic_share_pct"),
                card["noise"].get("mc_share_pct"),
                int(card["noise"].get("news_30d") or 0),
            ),
        },
        "exchange_measures_live": {
            **ex_le,
            "meta": dict(live_meta),
        },
        "dividends_verified": next_div_list,
        "dohod_model_separate": {
            **(card.get("dohod_model") or {}),
            "label_ru": "Модель УК «ДОХОДЪ» (не консенсус брокеров и не решение ВОСА; прогнозные веса/баллы модели УК)",
        },
        "cash_hurdle": dict(cash_hurdle) if cash_hurdle else None,
        "risks": card.get("risks") or [],
        "verified_facts": card.get("facts") or [],
        "upcoming_events": card.get("events") or [],
        "guardrails_ru": GUARDRAILS_RU,
    }


def compute_peer_pool_summary(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    pools: dict[str, list[Mapping[str, Any]]] = {}
    for r in rows:
        pools.setdefault(str(r.get("peer_pool_label") or "прочее"), []).append(r)
    out: list[dict[str, Any]] = []
    for label, items in pools.items():
        pe_vals = [_d(r.get("pe_now")) for r in items if r.get("pe_usable_now")]
        pe_vals_c = [x for x in pe_vals if x is not None]
        pb_vals = [_d(r.get("pb_now")) for r in items if r.get("pb_usable_now")]
        pb_vals_c = [x for x in pb_vals if x is not None]
        ev_vals = [_d(r.get("ev_now")) for r in items if r.get("ev_usable_now")]
        ev_vals_c = [x for x in ev_vals if x is not None]
        roe_vals = [_d(r.get("roe_ltm_pct")) for r in items if r.get("roe_ltm_pct") is not None]
        roe_vals_c = [x for x in roe_vals if x is not None]
        md_vals = [_d(r.get("mood_ba_now")) for r in items if r.get("mood_ba_now") is not None]
        md_vals_c = [x for x in md_vals if x is not None]
        ns_vals = [
            _d(r.get("noise_score_snap")) for r in items if r.get("noise_score_snap") is not None
        ]
        ns_vals_c = [x for x in ns_vals if x is not None]
        pe_m = median_d(pe_vals_c)
        pb_m = median_d(pb_vals_c)
        ev_m = median_d(ev_vals_c)
        roe_m = median_d(roe_vals_c)
        md_m = median_d(md_vals_c)
        ns_m = median_d(ns_vals_c)
        out.append(
            {
                "peer_pool": label,
                "n_tickers": len(items),
                "pe_median": pe_m.quantize(_Q2) if pe_m is not None else None,
                "pe_n": len(pe_vals_c),
                "pb_median": pb_m.quantize(Decimal("0.01")) if pb_m is not None else None,
                "pb_n": len(pb_vals_c),
                "ev_median": ev_m.quantize(_Q2) if ev_m is not None else None,
                "ev_n": len(ev_vals_c),
                "roe_median_pct": roe_m.quantize(_Q2) if roe_m is not None else None,
                "roe_n": len(roe_vals_c),
                "mood_median": md_m.quantize(_Q2) if md_m is not None else None,
                "mood_n": len(md_vals_c),
                "noise_median": ns_m.quantize(_Q2) if ns_m is not None else None,
            }
        )
    out.sort(key=lambda r: (-int(r["n_tickers"]), str(r["peer_pool"])))
    return out
