from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from moex_agent.research.scenario_journal import (
    LAYER_PRIOR_WEIGHTS,
    ScenarioDecisionInput,
    _build_expert_layers,
    _build_reference_sizing,
    _default_setup_kind,
    _ols_residuals,
    _pearson_corr,
    is_synthetic_document,
)


def _metrics(**overrides: object) -> dict[str, object]:
    m: dict[str, object] = {
        "atr14": Decimal("3"),
        "atr14_bps": Decimal("100"),
        "rsi14": Decimal("55"),
        "sma20": Decimal("290"),
        "sma50": Decimal("285"),
        "sma20_slope_atr5": Decimal("0.4"),
        "er_10": Decimal("0.6"),
        "close_location_in_bar_pct": Decimal("80"),
        "volume_ratio_20d": Decimal("1.3"),
        "volume_lots_last": Decimal("130000"),
        "volume_avg20_lots": Decimal("100000"),
        "change_1d_bps": Decimal("120"),
        "change_5d_bps": Decimal("350"),
        "change_10d_bps": Decimal("500"),
        "dist_to_sma20_bps": Decimal("344"),
        "mcftr_change_5d_bps": Decimal("150"),
        "mcftr_change_20d_bps": Decimal("200"),
        "rs_vs_mcftr_5d_bps": Decimal("200"),
        "rs_vs_mcftr_20d_bps": Decimal("300"),
        "docs_global_72h_count": 3,
        "docs_ticker_72h_count": 2,
        "docs_ticker_72h_sources": 1,
        "real_docs_ticker_72h_count": 0,
        "synthetic_docs_excluded_ticker_count": 2,
        "synthetic_docs_excluded_global_count": 3,
    }
    m.update(overrides)
    return m


def test_is_synthetic_document_detection() -> None:
    assert is_synthetic_document("operator_offline_demo", "operator", "Офлайн тест") is True
    assert (
        is_synthetic_document("ISS_NEWS", "Тест", "Офлайн тестовый документ SBER для Phase 2")
        is True
    )
    assert is_synthetic_document("synth_test", "x", "обычный") is True
    assert is_synthetic_document("test_feed", "x", "новость") is True
    assert (
        is_synthetic_document("INTERFAX", "Интерфакс", "Тестирование новой системы торгов на бирже")
        is False
    )
    assert is_synthetic_document("MOEX", "MOEX", "Компания отчиталась о прибыли") is False
    assert is_synthetic_document(None, None, None) is False


def test_pearson_and_ols_residuals_math() -> None:
    xs = [Decimal(i) for i in range(1, 16)]
    ys = [Decimal(2 * i + 1) for i in range(1, 16)]
    assert _pearson_corr(xs, ys) == Decimal("1.0000")
    neg = [Decimal(-i) for i in range(1, 16)]
    assert _pearson_corr(xs, neg) == Decimal("-1.0000")
    assert _pearson_corr(xs, [Decimal("5")] * 15) is None
    assert _pearson_corr(xs[:4], ys[:4]) is None

    mkt = [Decimal("0.01") * Decimal(str(((i * 7) % 5) - 2)) for i in range(40)]
    noise = [Decimal("0.001") * Decimal(str(((i * 3) % 7) - 3)) for i in range(40)]
    own = [m + n for m, n in zip(mkt, noise, strict=True)]
    res = _ols_residuals(own, mkt)
    assert res is not None and len(res) == len(own)
    assert abs(sum(res, Decimal("0"))) < Decimal("1e-20")
    assert _ols_residuals(own[:4], mkt[:4]) is None


def test_expert_layers_news_disabled_redistributes_weight_no_fake_probability() -> None:
    cl = _build_expert_layers(_metrics(), "TREND_UP_VOL_NORMAL", Decimal("60"))
    assert cl["calibrated"] is False and cl["p_up"] is None
    assert cl["ensemble_score"] is not None
    w_eff = cl["weights_effective"]
    assert sum(w_eff.values(), Decimal("0")) == Decimal("1.0000")
    assert w_eff["news_noise_and_calendar"] == Decimal("0")

    active_sum_prior = sum(
        (w for k, w in LAYER_PRIOR_WEIGHTS.items() if k != "news_noise_and_calendar"),
        Decimal("0"),
    )
    assert active_sum_prior == Decimal("0.85")
    for k, prior_w in LAYER_PRIOR_WEIGHTS.items():
        if k == "news_noise_and_calendar":
            continue
        expected = (prior_w / active_sum_prior).quantize(Decimal("0.0001"))
        assert abs(w_eff[k] - expected) <= Decimal("0.0002")
        assert w_eff[k] > prior_w

    news_layer = cl["layers"]["news_noise_and_calendar"]
    assert news_layer["score"] is None and news_layer["data_quality"] == Decimal("0")
    assert "data_quality=0" in str(news_layer["disabled_reason"])
    assert cl["layers"]["trend_structure"]["score"] is not None
    assert cl["layers"]["momentum_cluster"]["score"] is not None


def test_expert_layers_news_has_records_but_still_unscored_sentiment() -> None:
    cl = _build_expert_layers(
        _metrics(real_docs_ticker_72h_count=3, synthetic_docs_excluded_ticker_count=0),
        "RANGE_VOL_NORMAL",
        Decimal("50"),
    )
    news_layer = cl["layers"]["news_noise_and_calendar"]
    assert news_layer["data_quality"] == Decimal("0.60")
    assert news_layer["score"] is None
    assert news_layer["disabled_reason"] is not None
    assert cl["weights_effective"]["news_noise_and_calendar"] == Decimal("0")
    assert sum(cl["weights_effective"].values(), Decimal("0")) == Decimal("1.0000")


def test_reference_sizing_from_stop_lot_and_cap() -> None:
    item = ScenarioDecisionInput(
        ticker="SBER",
        action_code="BUY",
        thesis_ru="Проверка справочного расчёта размера позиции от стопа.",
        for_reasons=["за"],
        against_reasons=["против"],
        tags=["Трендовый отскок"],
        risk_budget_rub=Decimal("5000"),
    )
    levels = {"limit_q": Decimal("100"), "stop_q": Decimal("97")}
    sizing = _build_reference_sizing(item, levels, {"lot_size": 10}, Decimal("10"))
    # risk per lot = (3 + 0.1) * 10 = 31 RUB; floor(5000 / 31) = 161
    # cap per lot = floor(150000 / 1000) = 150 -> min(161, 150) = 150
    assert sizing["lots_by_risk_budget"] == 161
    assert sizing["lots_by_notional_cap"] == 150
    assert sizing["reference_lots"] == 150
    assert sizing["risk_per_lot_incl_cost_rub"] == Decimal("31.00")
    assert sizing["position_notional_rub"] == Decimal("150000.00")
    assert sizing["position_share_of_ref_cap_pct"] == Decimal("15.00")

    wide_levels = {"limit_q": Decimal("100"), "stop_q": Decimal("90")}
    sizing2 = _build_reference_sizing(item, wide_levels, {"lot_size": 10}, Decimal("10"))
    # risk per lot = (10 + 0.1) * 10 = 101 -> floor(5000/101) = 49
    assert sizing2["reference_lots"] == 49

    no_lot = _build_reference_sizing(item, levels, {"lot_size": None}, Decimal("10"))
    assert no_lot["reference_lots"] is None and "lot_size" in str(no_lot["reason_ru"])

    w_item = ScenarioDecisionInput(
        ticker="SBER",
        action_code="WATCH",
        thesis_ru="Воздержание — размер позиции не планируется вовсе.",
        for_reasons=["шум"],
        against_reasons=["упущенный рост"],
        tags=["Информационный шум — воздержание"],
    )
    w_sizing = _build_reference_sizing(
        w_item, {"limit_q": Decimal("100"), "stop_q": None}, {"lot_size": 10}, Decimal("10")
    )
    assert w_sizing["reference_lots"] is None


def test_input_v2_fields_and_default_setup_kind() -> None:
    ok = ScenarioDecisionInput(
        ticker=" GMKN ",
        action_code="BUY",
        thesis_ru="Покупка на откате к поддержке с контролем TTL лимитной заявки.",
        for_reasons=["объём 1.6×"],
        against_reasons=["риск отката"],
        tags=["Всплеск объёма"],
        setup_kind="VOLUME_BREAKOUT",
        limit_ttl_bars=2,
        queue_buffer_bps=Decimal("3"),
        invalidation_rule_ru="  Отмена при закрытии ниже 101 ₽  ",
    )
    assert ok.ticker == "GMKN" and ok.limit_ttl_bars == 2
    assert ok.invalidation_rule_ru == "Отмена при закрытии ниже 101 ₽"
    assert _default_setup_kind(ok) == "VOLUME_BREAKOUT"

    auto_w = ScenarioDecisionInput(
        ticker="SBER",
        action_code="WATCH",
        thesis_ru="Воздержание по шуму и отсутствию драйвера.",
        for_reasons=["тихо"],
        against_reasons=["рост"],
        tags=["Информационный шум — воздержание"],
    )
    assert _default_setup_kind(auto_w) == "ABSTAIN_NOISE"

    with pytest.raises(ValidationError):
        ScenarioDecisionInput(
            ticker="SBER",
            action_code="BUY",
            thesis_ru="Нормальный текст тезиса покупки.",
            for_reasons=["за"],
            against_reasons=["против"],
            tags=["Трендовый отскок"],
            limit_ttl_bars=0,
        )
    with pytest.raises(ValidationError):
        ScenarioDecisionInput(
            ticker="SBER",
            action_code="BUY",
            thesis_ru="Нормальный текст тезиса покупки.",
            for_reasons=["за"],
            against_reasons=["против"],
            tags=["Трендовый отскок"],
            risk_budget_rub=Decimal("0"),
        )
