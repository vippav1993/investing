"""Convert a `fund_stock_card` Markdown bundle into a compact curated JSON snapshot.

Pure stdlib parser: extracts fenced ```json blocks, json.loads each, keeps only dicts with
type == 'fund_stock_card' and normalizes a bounded, reviewable set of fields per ticker.
Never executes code from the document. The resulting file goes into config/ and is read
by the API with explicit snapshot/price-reference dates (never presented as live feed).
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import date
from pathlib import Path
from typing import Any

FENCE = chr(96) * 3


def _trim(val: Any, limit: int) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    if len(s) <= limit:
        return s
    return s[: limit - 1].rstrip() + "…"


def _f(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _i(val: Any) -> int | None:
    f = _f(val)
    return int(f) if f is not None else None


def _b(val: Any) -> bool:
    return val is True


def _iso_date(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()[:10]
    try:
        date.fromisoformat(s)
    except ValueError:
        return None
    return s


def _ru_date_to_iso(s: str) -> str | None:
    try:
        d, m, y = s.split(".")
        return date(int(y), int(m), int(d)).isoformat()
    except (ValueError, IndexError):
        return None


def extract_fund_cards_from_markdown(text: str) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    in_fence = False
    kind = ""
    buf: list[str] = []
    for ln in text.splitlines():
        st = ln.strip()
        if not in_fence and st.startswith(FENCE):
            tag = st[len(FENCE) :].strip().lower()
            in_fence, kind, buf = True, tag, []
        elif in_fence and st == FENCE:
            if kind == "json":
                obj = json.loads("".join(buf))
                if isinstance(obj, dict) and obj.get("type") == "fund_stock_card":
                    cards.append(obj)
            in_fence, kind, buf = False, "", []
        elif in_fence:
            buf.append(ln + "\n")
    return cards


def normalize_dividends(raw_list: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        st = str(item.get("status") or "")
        up = st.upper()
        low = st.lower()
        if "УТВЕРЖДЕНО" in up:
            code = "APPROVED"
            label = "УТВЕРЖДЕНО акционерами"
        elif "ТОЛЬКО РЕКОМЕНДОВАНО" in up:
            code = "BOARD_ONLY"
            label = "Только рекомендация СД (ВОСА впереди)"
        elif ("не найден" in low and "итог" in low) or "итоги проверить" in low:
            code = "PENDING_RESULTS"
            label = "ВОСА проводилась, итоги не подтверждены в срезе"
        else:
            code = "OTHER"
            label = "Статус проверить по источнику"

        amt = _f(item.get("total_recommended_package_rub_if_approved"))
        if amt is None:
            amt = _f(item.get("amount_rub"))
        vosa = _iso_date(item.get("vosa_date"))
        if vosa is None:
            m = re.search(r"ВОСА[^0-9]{0,30}(\d{2}\.\d{2}\.\d{4})", st)
            if m:
                vosa = _ru_date_to_iso(m.group(1))
        last_buy = _iso_date(item.get("last_buy_date_t1"))
        if last_buy is None:
            s_lb = str(item.get("last_buy_date_t1_if_reg_2027_01_10_unchanged") or "")
            m_lb = re.search(r"\d{2}\.\d{2}\.\d{4}", s_lb)
            if m_lb:
                last_buy = _ru_date_to_iso(m_lb.group(0))
        reg = _iso_date(item.get("reg_date")) or _iso_date(item.get("proposed_reg_date_pr_text"))
        urls = item.get("source_urls")
        u0 = item.get("source_url")
        if not u0 and isinstance(urls, list) and urls:
            u0 = urls[0]
        out.append(
            {
                "amount_rub": amt,
                "approval_code": code,
                "approval_label_ru": label,
                "vosa_date": vosa,
                "last_buy_date": last_buy,
                "reg_date": reg,
                "status_text": _trim(st, 320) or "",
                "url": str(u0) if u0 else None,
            }
        )
    return out


def curate_one_card(c: dict[str, Any]) -> dict[str, Any]:
    m = c.get("market") or {}
    lv = (c.get("ltm_ifrs_sl_snapshot") or {}).get("values_bln_rub") or {}
    br = (c.get("ltm_ifrs_sl_snapshot") or {}).get("bank_ratios_sl_ltm_pct") or {}
    rc = (c.get("ltm_ifrs_sl_snapshot") or {}).get("ratios_calc") or {}
    sec = c.get("sector") or {}
    v = c.get("valuation_at_close_2512") or {}
    fs = c.get("fundamental_score") or {}
    a = c.get("analyst_sentiment") or {}
    ext = a.get("external_broker_press_30d_summary") or {}
    moi = a.get("moex_open_ideas") or {}
    oi_inst = moi.get("open_institutional_summary") or {}
    oi_all = moi.get("open_all_authors_summary") or {}
    noise = c.get("info_noise") or {}
    measures = noise.get("moex_exchange_measures") or {}
    tone = noise.get("headline_tone_counts_rule_based_30d") or {}
    dmd = c.get("dividends_and_model_dohod") or {}
    dohod_f = dmd.get("dohod_factor_model_2026_12_03") or {}
    dohod_n = dmd.get("dohod_next_12m_model_forecast") or {}
    ltm = c.get("ltm_ifrs_sl_snapshot") or {}

    price_ref = _f(m.get("close_main_25_12_rub")) or 0.0
    close_date = _iso_date(c.get("price_close_main_date")) or ""
    pot_used = _f(a.get("median_potential_pct_used"))
    pot_target_med: float | None = None
    pot_src = str(a.get("potential_source") or "")
    if pot_used is not None and price_ref > 0:
        if "институциональн" in pot_src or a.get("score_basis") == "moex_institutional_open_ideas":
            t_inst = _f(oi_inst.get("median_target_rub"))
            pot_target_med = (
                t_inst if t_inst is not None else round(price_ref * (1.0 + pot_used / 100.0), 4)
            )
        else:
            pot_target_med = round(price_ref * (1.0 + pot_used / 100.0), 4)

    views_raw = ext.get("latest_views_per_broker") or []
    views: list[dict[str, Any]] = []
    dates_all: list[str] = []
    for r in views_raw:
        if not isinstance(r, dict):
            continue
        d = _iso_date(r.get("date"))
        if d:
            dates_all.append(d)
        if len(views) < 6:
            views.append(
                {
                    "broker": _trim(r.get("broker"), 40) or "—",
                    "date": d,
                    "rating": _trim(r.get("rating"), 24),
                    "dir": _i(r.get("sentiment_dir")),
                    "target_rub": _f(r.get("target_price_rub")),
                    "scope": _trim(r.get("share_class_scope"), 20),
                    "aff": _b(r.get("is_self_or_affiliate")),
                    "url": r.get("source_url") if isinstance(r.get("source_url"), str) else None,
                }
            )
    views.sort(key=lambda x: (x["date"] or "", x["broker"]), reverse=True)
    oi_last_date = _iso_date(oi_inst.get("last_idea_date"))
    score_basis = str(a.get("score_basis") or "")
    if score_basis == "external_broker_latest_per_house":
        mood_base_date = max(dates_all) if dates_all else oi_last_date
    elif score_basis == "moex_institutional_open_ideas":
        mood_base_date = oi_last_date or (max(dates_all) if dates_all else None)
    else:
        cand = dates_all + ([oi_last_date] if oi_last_date else [])
        mood_base_date = max(cand) if cand else None

    top_news: list[dict[str, Any]] = []
    for n in (noise.get("top_news") or [])[:4]:
        if isinstance(n, dict):
            top_news.append(
                {
                    "date": _iso_date(n.get("date")),
                    "title": _trim(n.get("title"), 150) or "",
                    "topic": _trim(n.get("topic"), 36),
                    "url": n.get("url") if isinstance(n.get("url"), str) else None,
                    "direct": _b(n.get("company_or_issuer_in_title")),
                }
            )

    notices: list[dict[str, Any]] = []
    for n in (measures.get("top_notices") or [])[:2]:
        if isinstance(n, dict):
            notices.append(
                {
                    "date": _trim(n.get("date_msk"), 16) or "",
                    "category": _trim(n.get("category"), 32),
                    "title": _trim(n.get("title"), 150) or "",
                    "url": n.get("url") if isinstance(n.get("url"), str) else None,
                }
            )

    facts: list[dict[str, Any]] = []
    for f_item in (c.get("verified_context_notes") or [])[:3]:
        if isinstance(f_item, dict):
            facts.append(
                {
                    "date": _iso_date(f_item.get("date")),
                    "text": _trim(f_item.get("fact"), 240) or "",
                    "url": f_item.get("source_url")
                    if isinstance(f_item.get("source_url"), str)
                    else None,
                }
            )

    events: list[dict[str, Any]] = []
    ev_seen: set[tuple[str, str]] = set()
    raw_events = list(c.get("upcoming_events") or []) + list(c.get("upcoming_calendar_sl_ir") or [])
    raw_events.sort(key=lambda x: str(x.get("date") or "") if isinstance(x, dict) else "")
    for e in raw_events:
        if not isinstance(e, dict):
            continue
        d = _iso_date(e.get("date")) or ""
        title = _trim(e.get("title"), 120) or ""
        key = (d, title)
        if key in ev_seen or not title:
            continue
        ev_seen.add(key)
        events.append(
            {
                "date": d or None,
                "title": title,
                "url": e.get("url") if isinstance(e.get("url"), str) else None,
            }
        )
        if len(events) >= 5:
            break

    is_bank = _b(sec.get("is_bank"))
    bv_basis = (
        _f(lv.get("equity_or_capital"))
        if is_bank and lv.get("equity_or_capital") is not None
        else _f(lv.get("balance_value_parent_bv_sl"))
    )
    if is_bank and _f(lv.get("balance_value_parent_bv_sl")) is not None:
        bv_basis = _f(lv.get("balance_value_parent_bv_sl"))
    roe_val = _f(br.get("roe_pct")) if is_bank else _f(rc.get("roe_sl_ltm_pct"))

    comps = []
    for comp in fs.get("components") or []:
        if isinstance(comp, dict):
            comps.append(
                {
                    "component": str(comp.get("component") or ""),
                    "raw": _f(comp.get("raw_value")),
                    "pct": _f(comp.get("percentile_in_pool_0_100")),
                    "w": _f(comp.get("weight")),
                    "used": _b(comp.get("used")),
                }
            )

    wins = noise.get("windows") or {}
    w7 = str(wins.get("window_7d") or "")
    w30 = str(wins.get("window_30d") or "")
    win7_from = _iso_date(w7.split("..")[0]) if ".." in w7 else None
    win30_from = _iso_date(w30.split("..")[0]) if ".." in w30 else None

    return {
        "ticker": str(c["ticker"]),
        "ord_ticker": str(c.get("ord_ticker") or c["ticker"]),
        "share_class": str(c.get("share_class") or ""),
        "company_short": _trim(c.get("company_short") or c.get("company_display_name"), 60)
        or str(c["ticker"]),
        "isin": c.get("isin") if isinstance(c.get("isin"), str) else None,
        "sector_group": _trim(sec.get("sector_group"), 50) or "прочее",
        "peer_pool_label": _trim(sec.get("peer_pool_label"), 60) or "прочее",
        "is_bank": is_bank,
        "fin_sub_type": _trim(sec.get("fin_sub_type"), 40),
        "price_ref_close": price_ref,
        "price_ref_date": close_date,
        "shares_total": _f(m.get("total_shares_all_classes_used")),
        "issuer_cap_ref_bln": _f(m.get("issuer_cap_2512_bln_rub")),
        "ltm_period_end": _iso_date(ltm.get("ltm_period_end")),
        "stale_flag": _b(ltm.get("stale_flag_before_2026_06_30")) or _b(v.get("stale_basis_flag")),
        "loss_making": _b(v.get("loss_making_ltm_flag")),
        "pe_basis_earnings_bln": _f(v.get("pe_earnings_basis_bln_rub")),
        "bv_basis_bln": bv_basis,
        "net_debt_bln": _f(lv.get("net_debt_calc_td_minus_cash")),
        "ebitda_bln": _f(lv.get("ebitda")),
        "fcf_bln": _f(lv.get("fcf")),
        "revenue_bln": _f(lv.get("revenue_or_op_income")),
        "roe_ltm_pct": roe_val,
        "nd_ebitda": _f(rc.get("nd_ebitda_calc")),
        "ebitda_margin_pct": _f(rc.get("ebitda_margin_pct")),
        "bank_ratios": (
            {k: _f(br.get(k)) for k in ("nim_pct", "cir_pct", "npl_pct", "car_total_pct")}
            if is_bank and br
            else None
        ),
        "pe_usable_ref": _b(v.get("pe_usable_in_screen")),
        "pb_usable_ref": _b(v.get("pb_usable_in_screen")),
        "ev_usable_ref": _b(v.get("ev_ebitda_usable_in_screen")),
        "fcf_usable_ref": _b(v.get("fcf_usable_in_screen")),
        "pe_excl_reason": _trim(v.get("pe_exclusion_reason"), 180),
        "ev_excl_reason": _trim(v.get("ev_ebitda_exclusion_reason"), 180),
        "div_ltm_ps": _f(v.get("dividend_ltm_ps_class_rub")),
        "div_ltm_yield_ref_pct": _f(v.get("dividend_ltm_yield_class_at_2512_pct")),
        "fcf_yield_ref_pct": _f(v.get("fcf_yield_ltm_pct")),
        "fund_score": _f(fs.get("fundamental_score_0_100")),
        "fund_null_reason": _trim(fs.get("null_reason"), 220),
        "fund_cov_w_pct": _f(fs.get("data_coverage_weight_share_pct")),
        "trap_flags": [_trim(x, 180) for x in (fs.get("risk_and_value_trap_flags") or []) if x][:4],
        "fund_components": comps,
        "mood": {
            "score_basis": score_basis or None,
            "coverage": _trim(a.get("coverage_confidence"), 12) or "none",
            "n_views": _i(a.get("n_views_used")) or 0,
            "n_bull": _i(a.get("n_bullish")) or 0,
            "n_bear": _i(a.get("n_bearish")) or 0,
            "n_eff": _f(a.get("breadth_n_independent_sources_used")),
            "pot_target_med_rub": pot_target_med,
            "pot_med_pct_ref": pot_used,
            "polarized": "поляризован" in str(a.get("mood_label") or "").lower(),
            "mood_label_ref": _trim(a.get("mood_label"), 200) or "",
            "base_date": mood_base_date,
            "affiliate_n": _i(ext.get("n_self_or_affiliate_views")) or 0,
            "views": views,
            "open_ideas_inst": {
                "n_open": _i(oi_inst.get("n_open")) or 0,
                "n_growth": _i(oi_inst.get("n_growth_strategy")) or 0,
                "share_growth_pct": _f(oi_inst.get("share_growth_pct")),
                "median_target_rub": _f(oi_inst.get("median_target_rub")),
                "last_idea_date": oi_last_date,
            },
            "open_ideas_all_n": _i(oi_all.get("n_open")) or 0,
        },
        "noise": {
            "score": _f(noise.get("info_noise_score_0_100")),
            "news_7d": _i(noise.get("news_7d_n")) or 0,
            "news_30d": _i(noise.get("news_30d_n")) or 0,
            "direct_share_pct": _f(noise.get("news_direct_share_30d_pct")),
            "fund_topic_share_pct": _f(noise.get("fundamental_event_topics_share_30d_pct")),
            "mc_share_pct": _f(noise.get("market_commentary_share_30d_pct")),
            "tone_pos": _i(tone.get("positive")) or 0,
            "tone_neg": _i(tone.get("negative")) or 0,
            "tone_neut": _i(tone.get("neutral_or_mixed")) or 0,
            "win7_from": win7_from,
            "win30_from": win30_from,
            "top_news": top_news,
            "top_notices_snap": notices,
        },
        "dividends": normalize_dividends(dmd.get("verified_upcoming_dividends")),
        "dohod_model": {
            "model_date": _iso_date(dohod_f.get("model_update_date")) or "2026-12-03",
            "available": _b(dohod_f.get("available")),
            "dcf": _f(dohod_f.get("dcf_score_0_20")),
            "value": _f(dohod_f.get("value_strategy_score_0_20")),
            "dv": _f(dohod_f.get("dv_strategy_score_0_20")),
            "se": _f(dohod_f.get("se_strategy_score_0_20")),
            "div": _f(dohod_f.get("div_strategy_score_0_20")),
            "dsi": _f(dohod_f.get("div_dsi_0_1")),
            "fwd_div_12m_rub": _f(dohod_n.get("div_next_12m_rub")),
            "fwd_div_12m_yield_ref_pct": _f(dohod_n.get("dohod_next_12m_yield_at_2512_pct")),
        },
        "risks": [_trim(r, 180) for r in (c.get("risks") or []) if r][:4],
        "facts": facts,
        "events": events,
        "source_url_ifrs": (
            ltm.get("source_url") if isinstance(ltm.get("source_url"), str) else None
        ),
    }


def build_snapshot_payload(text: str, source_label: str) -> dict[str, Any]:
    cards = extract_fund_cards_from_markdown(text)
    by_t: dict[str, dict[str, Any]] = {}
    for c in cards:
        row = curate_one_card(c)
        by_t[row["ticker"]] = row
    snap_dates = sorted(
        {_iso_date(c.get("as_of_date")) or "" for c in cards if _iso_date(c.get("as_of_date"))}
    )
    ref_dates = sorted({r["price_ref_date"] for r in by_t.values() if r["price_ref_date"]})
    as_of = snap_dates[-1] if snap_dates else date.today().isoformat()
    return {
        "schema": "moex_curated_fund_sentiment_snapshot_v1",
        "as_of_date": as_of,
        "price_ref_date": ref_dates[-1] if ref_dates else "",
        "source_label": source_label,
        "tickers_count": len(by_t),
        "provenance_note_ru": (
            "Курируемый снимок из верифицированного пакета карточек fund_stock_card v1.0: МСФО LTM с перекрытиями первичными отчётами, "
            "флаги пригодности мультипликаторов, настроение брокеров и открытых идей MOEX (раздельно), инфошум с оговорками. "
            "Ценовые мультипликаторы и потенциалы пересчитываются в терминале к актуальному закрытию ОС из БД; даты исходных мнений и окон сохранены."
        ),
        "cards": dict(sorted(by_t.items())),
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Build curated fund snapshot JSON from bundle MD")
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--source-label", default="fund_stock_card markdown bundle")
    args = p.parse_args(argv)
    text = args.input.read_text(encoding="utf-8")
    payload = build_snapshot_payload(text, args.source_label)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), indent=None) + "\n",
        encoding="utf-8",
    )
    size = args.output.stat().st_size
    print(
        json.dumps(
            {
                "ok": True,
                "tickers": payload["tickers_count"],
                "as_of_date": payload["as_of_date"],
                "bytes": size,
                "output": str(args.output),
            },
            ensure_ascii=False,
        )
    )
    return 0 if payload["tickers_count"] > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
