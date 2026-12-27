from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from scripts.build_fund_snapshot_from_md import (
    build_snapshot_payload,
    extract_fund_cards_from_markdown,
    normalize_dividends,
)

from moex_agent.analytics.fund_sentiment import (
    broker_mood_score,
    build_fund_card_detail,
    bundle_percentile_0_100,
    classify_fund_regime,
    classify_moex_notice,
    compute_fund_indexes,
    compute_live_exchange_metrics,
    compute_live_mood,
    compute_live_valuation,
    extract_tickers_from_notice,
    is_dividend_price_adjustment,
    load_fund_snapshot,
    noise_regime_info,
    summarize_card_core,
)
from moex_agent.analytics.serialization import api_dict


def test_bundle_percentile_exact_formula_and_ties() -> None:
    out = bundle_percentile_0_100(
        [Decimal("10"), Decimal("20"), Decimal("20"), Decimal("30"), None]
    )
    assert out == [Decimal("0.00"), Decimal("50.00"), Decimal("50.00"), Decimal("100.00"), None]
    assert bundle_percentile_0_100([None, None]) == [None, None]
    assert bundle_percentile_0_100([Decimal("5")]) == [Decimal("50.00")]


def test_broker_mood_score_breadth_and_soft_plateau() -> None:
    assert broker_mood_score(0, 0, 0, None, None) is None
    wide = broker_mood_score(5, 0, 5, Decimal("5"), Decimal("30"))
    single = broker_mood_score(1, 0, 1, Decimal("1"), Decimal("30"))
    assert wide is not None and single is not None
    assert wide > single > Decimal("50")
    pot25 = broker_mood_score(5, 0, 5, Decimal("5"), Decimal("25"))
    pot100 = broker_mood_score(5, 0, 5, Decimal("5"), Decimal("100"))
    assert pot25 is not None and pot100 is not None and pot100 > pot25
    no_target = broker_mood_score(2, 0, 2, Decimal("2"), None)
    bearish_no_target = broker_mood_score(0, 2, 2, Decimal("2"), None)
    assert no_target is not None and bearish_no_target is not None
    assert no_target > Decimal("50") > bearish_no_target


def test_snapshot_reference_consistency_and_null_discipline() -> None:
    snap = load_fund_snapshot()
    assert snap["as_of_date"] == "2026-12-27"
    cards = snap["cards"]
    assert len(cards) == 100
    today = date(2026, 12, 27)
    prices = {t: Decimal(str(c["price_ref_close"])) for t, c in cards.items()}
    idx = compute_fund_indexes(cards, prices, today)
    assert idx["f_valid_count"] == 85
    assert idx["median_f_score"] == Decimal("51.61")
    assert idx["mood_valid_count"] == 76

    mood_present = 0
    pe_usable_n = 0
    for t, card in cards.items():
        pr = prices[t]
        v = compute_live_valuation(card, pr, today)
        m = compute_live_mood(card, pr)
        if m["mood_ba_now"] is None:
            assert m["mood_coverage"] == "none"
        else:
            mood_present += 1
            assert Decimal("0") <= m["mood_ba_now"] <= Decimal("100")
        if v["pe_usable_now"]:
            pe_usable_n += 1
            assert v["pe_now"] is not None and Decimal("0") < v["pe_now"] <= Decimal("150")
        if v["pb_usable_now"]:
            assert v["pb_now"] is not None and Decimal("0") < v["pb_now"] <= Decimal("30")
        if v["ev_usable_now"]:
            assert v["ev_ebitda_now"] is not None and Decimal("0") < v["ev_ebitda_now"] <= Decimal(
                "50"
            )
        if v["stale_now"]:
            assert not v["pe_usable_now"] and not v["pb_usable_now"] and not v["ev_usable_now"]
            assert v["roe_ltm_pct"] is None
    assert mood_present == 76
    assert pe_usable_n > 40

    for t in ("SNGSP", "SNGS", "UPRO", "BANEP"):
        v = compute_live_valuation(cards[t], prices[t], today)
        assert v["stale_now"] is True and v["pe_usable_now"] is False

    assert cards["FEES"]["trap_flags"], "FEES dividend moratorium trap flag must be preserved"
    assert cards["MGKL"]["fund_score"] is None
    assert compute_live_valuation(cards["DATA"], prices["DATA"], today)["pe_usable_now"] is False
    assert compute_live_valuation(cards["DIAS"], prices["DIAS"], today)["pe_usable_now"] is False
    gazp_v = compute_live_valuation(cards["GAZP"], prices["GAZP"], today)
    assert gazp_v["pe_usable_now"] is True and gazp_v["pe_now"] < Decimal("2.0")

    # Dynamic price sensitivity: lower price -> higher potential to fixed target and lower P/E.
    sber_c = cards["SBER"]
    p0 = prices["SBER"]
    m0 = compute_live_mood(sber_c, p0)
    m_low = compute_live_mood(sber_c, (p0 * Decimal("0.8")).quantize(Decimal("0.0001")))
    v0 = compute_live_valuation(sber_c, p0, today)
    v_low = compute_live_valuation(sber_c, (p0 * Decimal("0.8")).quantize(Decimal("0.0001")), today)
    assert m_low["mood_pot_now_pct"] is not None and m0["mood_pot_now_pct"] is not None
    assert m_low["mood_pot_now_pct"] > m0["mood_pot_now_pct"]
    assert (
        v_low["pe_now"] is not None and v0["pe_now"] is not None and v_low["pe_now"] < v0["pe_now"]
    )

    # Dynamic staleness after 211 days from LTM period end.
    ltm_d = date.fromisoformat(str(sber_c["ltm_period_end"]))
    future_today = ltm_d + timedelta(days=211)
    assert compute_live_valuation(sber_c, p0, future_today)["stale_now"] is True

    # PE ceiling > 150 disables usability dynamically.
    tiny_earn = dict(sber_c, pe_basis_earnings_bln="0.0001", pe_usable_ref=True, stale_flag=False)
    v_tiny = compute_live_valuation(tiny_earn, Decimal("100"), today)
    assert v_tiny["pe_now"] is not None and v_tiny["pe_now"] > Decimal("150")
    assert v_tiny["pe_usable_now"] is False


def test_regime_priorities_and_noise_classification() -> None:
    ex_stress = {"discrete_auctions_30d_n": 1, "halts_30d_n": 0, "_live_present": True}
    r1 = classify_fund_regime(
        fund_score=Decimal("80"),
        median_f=Decimal("50"),
        mood_pct=Decimal("80"),
        mood_coverage="high",
        trap_flags=["мораторий"],
        noise_score_snap=Decimal("20"),
        live_exch=ex_stress,
    )
    assert r1["code"] == "EXCHANGE_STRESS"

    r2 = classify_fund_regime(
        fund_score=Decimal("78.71"),
        median_f=Decimal("51.61"),
        mood_pct=Decimal("80"),
        mood_coverage="high",
        trap_flags=["мораторий дивидендов до 2028"],
        noise_score_snap=Decimal("20"),
        live_exch={"discrete_auctions_30d_n": 0, "halts_30d_n": 0, "_live_present": True},
    )
    assert r2["code"] == "VALUE_TRAP_FLAG"

    r_low_cov = classify_fund_regime(
        fund_score=Decimal("80"),
        median_f=Decimal("50"),
        mood_pct=Decimal("80"),
        mood_coverage="low",
        trap_flags=[],
        noise_score_snap=Decimal("20"),
        live_exch=None,
    )
    assert r_low_cov["code"] != "FUND_MOOD_CONFLUENCE"

    r_noise = classify_fund_regime(
        fund_score=None,
        median_f=Decimal("50"),
        mood_pct=None,
        mood_coverage="none",
        trap_flags=[],
        noise_score_snap=Decimal("70"),
        live_exch=None,
    )
    assert r_noise["code"] == "NOISE_WITHOUT_FUND"

    assert noise_regime_info(Decimal("70"), Decimal("40"), Decimal("5"), 50)["code"] == "HIGH_EVENT"
    assert noise_regime_info(Decimal("70"), Decimal("10"), Decimal("5"), 50)["code"] == "HIGH_NOISE"
    quiet_short_news = noise_regime_info(Decimal("20"), Decimal("10"), Decimal("5"), 50)
    assert quiet_short_news["code"] != "QUIET"
    assert noise_regime_info(Decimal("20"), Decimal("10"), Decimal("5"), 10)["code"] == "QUIET"
    assert (
        noise_regime_info(Decimal("50"), Decimal("10"), Decimal("35"), 50)["mc_heavy_flag"] is True
    )


def test_notice_classification_dividend_adjustment_and_ticker_match() -> None:
    assert classify_moex_notice("Проведение аукционов РЕПО с ЦБ") == ("repo_routine", Decimal("0"))
    assert (
        classify_moex_notice("О проведении дискретного аукциона по SBER")[0] == "discrete_auction"
    )
    assert classify_moex_notice("Дискретные аукционы по бумаге X")[1] == Decimal("2")
    assert classify_moex_notice("Меры по противодействию дестабилизации цен")[1] == Decimal("3")
    assert classify_moex_notice("Приостановлены торги акциями X")[0] == "trading_halt_or_resume"
    assert (
        classify_moex_notice("Изменение параметра лот: изменен размер лота")[0]
        == "lot_or_minstep_change"
    )
    assert (
        classify_moex_notice("Пересмотр состава индекса МосБиржи")[0] == "index_composition_change"
    )
    assert classify_moex_notice("Изменение ставок риска (маржинальность)")[0] == "risk_parameters"
    assert classify_moex_notice("Очередное информационное сообщение")[0] == "other_exchange_notice"

    fixr_title = "Об изменении дополнительных мер по противодействию дестабилизации цен для FIXR"
    fixr_body = "В связи с дивидендным гэпом проводится корректировка расчётной цены ценной бумаги."
    assert is_dividend_price_adjustment(fixr_title, fixr_body) is True
    assert (
        is_dividend_price_adjustment(
            "Меры против дестабилизации цен FIXR", "Ограничение волатильности"
        )
        is False
    )

    tickers = extract_tickers_from_notice(
        "По бумаге «T» и TQBR, но не THE; упомянут SBERP",
        "ISIN RU0009029540 указан в теле.",
        ["T", "SBER", "SBERP"],
        {"RU0009029540": "SBER"},
    )
    assert tickers == ["SBER", "SBERP", "T"]


def test_compute_live_exchange_metrics_window_pit_breadth_and_json() -> None:
    today = date(2026, 12, 27)
    now_u = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    universe = ["SBER", "LKOH", "SMLT"] + [f"U{i}" for i in range(20)]
    many = ["SBER"] + [f"U{i}" for i in range(16)]
    assert len(many) == 17

    doc_rows: list[dict[str, Any]] = [
        {
            "title": "О проведении дискретного аукциона по SBER",
            "source_url": "https://www.moex.com/n1",
            "published_ts": datetime(2026, 12, 25, 10, 0, tzinfo=UTC),
            "tickers": ["SBER"],
            "metadata": {"category": "discrete_auction", "base_weight": "2"},
        },
        {
            "title": "Об изменении дополнительных мер по противодействию дестабилизации цен для SBER",
            "source_url": "https://www.moex.com/n2",
            "published_ts": datetime(2026, 12, 26, 10, 0, tzinfo=UTC),
            "tickers": ["SBER"],
            "metadata": {
                "category": "destabilization_measures",
                "base_weight": "3",
                "dividend_price_adjustment": True,
            },
        },
        {
            "title": "Широкое уведомление листинга для многих бумаг",
            "source_url": "https://www.moex.com/n3",
            "published_ts": datetime(2026, 12, 24, 10, 0, tzinfo=UTC),
            "tickers": many,
            "metadata": {"category": "listing_event", "base_weight": "2"},
        },
        # Outside 30d window (today - 30 = 27.11, window starts 28.11):
        {
            "title": "Старый дискретный аукцион SBER",
            "source_url": "https://www.moex.com/n4",
            "published_ts": datetime(2026, 11, 20, 10, 0, tzinfo=UTC),
            "tickers": ["SBER"],
            "metadata": {"category": "discrete_auction", "base_weight": "2"},
        },
        # Future published_ts (after now_utc) -> PIT excluded:
        {
            "title": "Будущая остановка торгов LKOH",
            "source_url": "https://www.moex.com/n5",
            "published_ts": datetime(2026, 12, 28, 10, 0, tzinfo=UTC),
            "tickers": ["LKOH"],
            "metadata": {"category": "trading_halt_or_resume", "base_weight": "2.5"},
        },
        # Repo routine excluded:
        {
            "title": "Аукцион РЕПО SBER",
            "source_url": "https://www.moex.com/n6",
            "published_ts": datetime(2026, 12, 25, 10, 0, tzinfo=UTC),
            "tickers": ["SBER"],
            "metadata": {"category": "repo_routine", "base_weight": "0"},
        },
    ]
    res = compute_live_exchange_metrics(doc_rows, universe, today, now_u)
    sb = res["by_ticker"]["SBER"]
    assert sb["discrete_auctions_30d_n"] == 1
    assert sb["halts_30d_n"] == 0
    assert sb["non_div_destab_30d_n"] == 0
    assert sb["non_repo_30d_n"] == 3
    assert sb["weighted_exchange_30d"] == Decimal("5.30")  # 2 + 3 + 2*0.15
    assert sb["listing_events_30d_n"] == 1
    cats_ru = [x["category_ru"] for x in sb["top_notices_live"]]
    assert any("не штраф" in c for c in cats_ru)
    assert res["by_ticker"]["LKOH"]["halts_30d_n"] == 0
    assert res["meta"]["live_docs_present"] is True
    assert res["meta"]["docs_in_window_count"] == 3

    empty_res = compute_live_exchange_metrics([], universe, today, now_u)
    assert empty_res["meta"]["live_docs_present"] is False
    assert (
        "НЕ доказывает" in empty_res["meta"]["note_ru"]
        or "ОТСУТСТВИЕ ЗАГРУЖЕННЫХ" in empty_res["meta"]["note_ru"]
    )

    snap = load_fund_snapshot()
    card = snap["cards"]["SBER"]
    detail = build_fund_card_detail(
        card,
        ticker="SBER",
        price_now=Decimal("300"),
        last_bar_date="2026-12-25",
        today_msk=today,
        snap_as_of=today,
        snap_meta={"as_of_date": "2026-12-27"},
        mood_pct=Decimal("80.00"),
        median_f=Decimal("51.61"),
        live_exch=res["by_ticker"]["SBER"],
        live_meta=res["meta"],
    )
    assert detail["fund_regime"]["code"] == "EXCHANGE_STRESS"
    encoded = json.dumps(
        api_dict(
            {
                "detail": detail,
                "res": res,
                "core": summarize_card_core(
                    card, Decimal("300"), today, today, None, None, None, False
                ),
            }
        ),
        ensure_ascii=False,
    )
    assert "SBER" in encoded and "NaN" not in encoded


def test_dividend_normalizer_and_markdown_card_extractor() -> None:
    raw_divs = [
        {
            "amount_rub": 10.5,
            "status": "УТВЕРЖДЕНО ВОСА 20.12.2026",
            "vosa_date": "2026-12-20",
            "reg_date": "2027-01-10",
            "last_buy_date_t1": "2027-01-08",
        },
        {
            "amount_rub": 16,
            "total_recommended_package_rub_if_approved": 64,
            "status": "ТОЛЬКО РЕКОМЕНДОВАНО СД; ВОСА 30.12.2026",
            "proposed_reg_date_pr_text": "10.01.2027",
            "vosa_date": "2026-12-30",
        },
        {"status": "ВОСА прошла 25.12.2026, но итоги голосования в выдаче не найдены"},
    ]
    out = normalize_dividends(raw_divs)
    assert out[0]["approval_code"] == "APPROVED"
    assert (
        out[1]["amount_rub"] == 64
        and out[1]["approval_code"] == "BOARD_ONLY"
        and out[1]["vosa_date"] == "2026-12-30"
    )
    assert out[2]["approval_code"] == "PENDING_RESULTS"

    md = (
        'Пример схемы (не карточка):\n```json\n{"type": "example_other", "ticker": "FAKE"}\n```\n'
        + "\n".join(
            "```json\n"
            + json.dumps(
                {
                    "type": "fund_stock_card",
                    "ticker": t,
                    "rank": i + 1,
                    "as_of_date": "2026-12-27",
                    "market": {"close_main_25_12_rub": 100},
                    "price_close_main_date": "2026-12-25",
                    "analyst_sentiment": {},
                    "info_noise": {},
                    "fundamental_score": {},
                    "sector": {},
                    "dividends_and_model_dohod": {},
                },
                ensure_ascii=False,
            )
            + "\n```"
            for i, t in enumerate(["SBER", "LKOH"])
        )
    )
    extracted = extract_fund_cards_from_markdown(md)
    assert sorted(c["ticker"] for c in extracted) == ["LKOH", "SBER"]
    built = build_snapshot_payload(md, "unit-test")
    assert built["tickers_count"] == 2 and set(built["cards"]) == {"SBER", "LKOH"}
