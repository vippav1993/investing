from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from moex_agent.analytics.rationale import (
    basis_tag_for_signal,
    build_signal_rationale_fields,
    no_signal_trade_rationale,
    short_action_label,
    summarize_signal_basis,
    summarize_trade_basis,
)
from moex_agent.analytics.scenarios import (
    build_scorecard,
    evaluate_decision,
)
from moex_agent.analytics.serialization import api_dict
from moex_agent.research.scenario_journal import ScenarioDecisionInput

T0 = datetime(2027, 2, 1, 10, 0, tzinfo=UTC)


def _bar(
    idx: int,
    *,
    open_: str = "100",
    high: str = "101",
    low: str = "99",
    close: str = "100",
    source: str = "ISS",
    avail_shift_min: int = 5,
) -> dict[str, Any]:
    st = T0 + timedelta(days=idx, hours=21)
    en = st + timedelta(hours=8)
    return {
        "start_ts": st,
        "end_ts": en,
        "available_ts": en + timedelta(minutes=avail_shift_min),
        "open": Decimal(open_),
        "high": Decimal(high),
        "low": Decimal(low),
        "close": Decimal(close),
        "source": source,
        "is_stale": False,
    }


def _decision(**overrides: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "decision_id": "dec-1",
        "author_kind": "KIMI_ANALYST",
        "ticker": "SBER",
        "class_code": "TQBR",
        "instrument_uid": "uid-sber",
        "action_code": "BUY",
        "horizon_bars": 5,
        "recorded_at_utc": T0,
        "ref_price": Decimal("100"),
        "entry_limit_price": Decimal("100"),
        "entry_zone_low": Decimal("100"),
        "entry_zone_high": Decimal("100.5"),
        "invalidation_price": Decimal("97"),
        "target_price": Decimal("104"),
        "thesis_ru": "Тестовое обоснование сценария покупки",
        "for_reasons": ["за 1"],
        "against_reasons": ["против 1"],
        "noise_notes": ["шум"],
        "tags": ["Тестовый сценарий"],
    }
    d.update(overrides)
    return d


def test_action_labels_and_short_action_ru() -> None:
    assert short_action_label("LONG", "OPEN") == "ПОКУПКА"
    assert short_action_label("SHORT", "OPEN") == "ПРОДАЖА"
    assert short_action_label("LONG", "CLOSE") == "ПРОДАЖА"
    assert short_action_label("SHORT", "CLOSE") == "ПОКУПКА"
    assert short_action_label("FLAT") == "ПРОДАЖА (выход)"
    assert short_action_label("LONG", side="SELL") == "ПРОДАЖА"


def test_basis_tags_and_legacy_note_humanization() -> None:
    tag, _ = basis_tag_for_signal(
        source="QUANT_RULE",
        strategy_id="baseline_pullback_trend_v1",
        invalidation_note="Основание покупки — отскок в восходящем тренде: RSI(14)=38.20",
        direction="LONG",
    )
    assert tag == "TREND_PULLBACK"

    tag, label = basis_tag_for_signal(
        source="QUANT_RULE",
        strategy_id="baseline_pullback_trend_v1",
        invalidation_note="Основание выхода из позиции (продажа): пробит защитный стоп (закрытие 100 <= стоп 101).",
        direction="FLAT",
    )
    assert tag == "ATR_STOP_EXIT" and "стоп" in label.lower()

    tag, _ = basis_tag_for_signal(
        source="QUANT_RULE", strategy_id="baseline", invalidation_note=None, direction="FLAT"
    )
    assert tag == "EXIT_OTHER"
    tag, _ = basis_tag_for_signal(
        source="LLM_AGENT", strategy_id="news", invalidation_note="любой", direction="LONG"
    )
    assert tag == "LLM_NEWS"
    tag, _ = basis_tag_for_signal(
        source="QUANT_RULE",
        strategy_id="l2_drill_buy_open",
        invalidation_note=None,
        direction="LONG",
    )
    assert tag == "CONTOUR_TEST"
    tag, _ = basis_tag_for_signal(
        source="QUANT_RULE", strategy_id="s", invalidation_note=None, direction="SHORT"
    )
    assert tag == "SHORT_RULE"

    r = build_signal_rationale_fields(
        {
            "source": "QUANT_RULE",
            "strategy_id": "baseline_pullback_trend_v1",
            "direction": "FLAT",
            "invalidation_note": "Выход baseline: HORIZON, TREND_EXIT",
            "invalidation_price": Decimal("310"),
            "horizon_seconds": 3600,
        }
    )
    assert r["action_short_ru"] == "ПРОДАЖА (выход)"
    assert "HORIZON" not in r["text_ru"] and "TREND_EXIT" not in r["text_ru"]
    assert "горизонт удержания" in r["text_ru"]
    assert r["basis_tag"] == "TREND_EXIT"

    drill_r = build_signal_rationale_fields(
        {
            "source": "QUANT_RULE",
            "strategy_id": "l2_drill_buy_open",
            "direction": "LONG",
            "invalidation_note": "OPERATOR_L2_DRILL_BUY_OPEN",
        }
    )
    assert "OPERATOR_L2_DRILL" not in drill_r["text_ru"] and "тестовый прогон" in drill_r["text_ru"]
    rec_r = build_signal_rationale_fields(
        {
            "source": "QUANT_RULE",
            "strategy_id": "sb_recovery",
            "direction": "LONG",
            "invalidation_note": "LIVE_SANDBOX_RECOVERY_PHASEA",
        }
    )
    assert "LIVE_SANDBOX_RECOVERY" not in rec_r["text_ru"] and "восстановления" in rec_r["text_ru"]

    r_empty = build_signal_rationale_fields(
        {
            "source": "QUANT_RULE",
            "strategy_id": "custom_s",
            "direction": "LONG",
            "invalidation_note": None,
        }
    )
    assert "не записано" in r_empty["text_ru"] and "custom_s" in r_empty["text_ru"]


def test_summarize_signal_and_trade_basis() -> None:
    rows = [
        {
            "source": "QUANT_RULE",
            "strategy_id": "baseline",
            "direction": "LONG",
            "invalidation_note": "отскок",
            "risk_approved": True,
            "was_executed": True,
        },
        {
            "source": "QUANT_RULE",
            "strategy_id": "baseline",
            "direction": "LONG",
            "invalidation_note": "отскок",
            "risk_approved": False,
            "was_executed": False,
        },
        {
            "source": "LLM_AGENT",
            "strategy_id": "llm",
            "direction": "LONG",
            "invalidation_note": "новость",
            "risk_approved": True,
            "was_executed": False,
        },
    ]
    s = summarize_signal_basis(rows, total=5, truncated=False)
    assert s["signals_in_scope"] == 3 and s["signals_total_in_scope"] == 5
    assert s["summary_truncated"] is False
    by_tag = {r["basis_tag"]: r for r in s["by_basis"]}
    assert by_tag["TREND_PULLBACK"]["signals_count"] == 2
    assert by_tag["TREND_PULLBACK"]["risk_approved_count"] == 1
    assert by_tag["TREND_PULLBACK"]["executed_count"] == 1
    assert Decimal(by_tag["LLM_NEWS"]["share_of_signals_pct"]) == Decimal("33.33")

    cycles = [
        {
            "basis_tag": "A",
            "basis_label": "Основание А",
            "status": "CLOSED",
            "net_pnl_rub": Decimal("100"),
            "return_bps": Decimal("50"),
        },
        {
            "basis_tag": "A",
            "basis_label": "Основание А",
            "status": "CLOSED",
            "net_pnl_rub": Decimal("-40"),
            "return_bps": Decimal("-20"),
        },
        {
            "basis_tag": "A",
            "basis_label": "Основание А",
            "status": "OPEN",
            "net_pnl_rub": Decimal("999"),
            "return_bps": None,
        },
        {
            "basis_tag": "B",
            "basis_label": "Основание Б",
            "status": "OPEN",
            "net_pnl_rub": Decimal("0"),
            "return_bps": None,
        },
    ]
    ts = summarize_trade_basis(cycles)
    tmap = {r["basis_tag"]: r for r in ts["by_entry_basis"]}
    a = tmap["A"]
    assert a["cycles_total"] == 3 and a["closed_count"] == 2 and a["open_count"] == 1
    assert a["win_rate_pct"] == Decimal("50.00")
    assert a["closed_net_pnl_rub"] == Decimal("60")
    assert a["avg_net_return_bps"] == Decimal("15")
    assert tmap["B"]["win_rate_pct"] is None
    assert tmap["B"]["avg_net_return_bps"] is None
    assert no_signal_trade_rationale()["basis_tag"] == "NO_SIGNAL_REF"


def test_evaluate_buy_target_and_conservative_rules() -> None:
    d = _decision()
    now = T0 + timedelta(days=40)
    bars = [
        _bar(1, open_="101", high="101.5", low="99.5", close="100.8"),
        _bar(2, open_="100.8", high="104.5", low="100.0", close="104.0"),
    ] + [_bar(i) for i in range(3, 7)]
    r = evaluate_decision(d, bars, now=now)
    assert r["status"] == "COMPLETED_TARGET"
    assert r["ta_overview"]["planned_rr_calc"] is not None
    assert len(r["ta_overview"]["bullets_ru"]) >= 5
    r_ta = evaluate_decision(
        _decision(
            target_price=Decimal("106"),
            metrics={
                "sma20": Decimal("98"),
                "sma50": Decimal("95"),
                "rsi14": Decimal("58"),
                "atr14": Decimal("2.0"),
                "atr14_bps": Decimal("200"),
                "volume_ratio_20d": Decimal("1.4"),
                "change_1d_bps": Decimal("50"),
                "change_5d_bps": Decimal("250"),
                "change_20d_bps": Decimal("500"),
                "mcftr_change_5d_bps": Decimal("100"),
            },
        ),
        bars,
        now=now,
    )
    assert r_ta["ta_overview"]["stop_atr_mult_calc"] == Decimal("1.50")
    assert r_ta["ta_overview"]["planned_rr_calc"] == Decimal("2.00")
    assert any("RSI(14)" in b for b in r_ta["ta_overview"]["bullets_ru"])
    assert any("100.00 ₽" in b for b in r_ta["ta_overview"]["bullets_ru"])
    assert all("E+" not in b and "E-" not in b for b in r_ta["ta_overview"]["bullets_ru"])
    assert "E+" not in (r["counterfactual_now_entry_note_ru"] or "")
    assert r["entry_fill_price"] == Decimal("100")
    assert r["exit_price"] == Decimal("104")
    assert r["counts_in_win_rate"] is True and r["is_win"] is True
    assert r["net_bps"] == Decimal("390.00")

    bars_both = [
        bars[0],
        _bar(2, open_="100.8", high="105", low="96", close="100"),
        _bar(3),
    ]
    r_both = evaluate_decision(d, bars_both, now=now)
    assert r_both["status"] == "COMPLETED_STOP"
    assert r_both["both_touched_same_bar"] is True and r_both["is_win"] is False
    assert r_both["exit_price"] == Decimal("97")

    bars_gap = [
        bars[0],
        _bar(2, open_="94", high="95", low="93", close="94"),
    ]
    r_gap = evaluate_decision(d, bars_gap, now=now)
    assert r_gap["status"] == "COMPLETED_STOP"
    assert r_gap["exit_price"] == Decimal("94")


def test_evaluate_not_reached_pending_insufficient_and_pit() -> None:
    d = _decision()
    now = T0 + timedelta(days=40)
    high_bars = [_bar(i, open_="102", high="103", low="101", close="102") for i in range(1, 7)]
    r_nr = evaluate_decision(d, high_bars, now=now)
    assert r_nr["status"] == "ENTRY_NOT_REACHED"
    assert r_nr["counts_in_win_rate"] is False and r_nr["is_win"] is None

    two_bars = [
        _bar(1, open_="101", high="102", low="99.5", close="101"),
        _bar(2, open_="101", high="102", low="100", close="101.5"),
    ]
    r_pend = evaluate_decision(d, two_bars, now=T0 + timedelta(days=5))
    assert r_pend["status"] == "PENDING_HORIZON"
    r_pend_entry = evaluate_decision(d, high_bars[:1], now=T0 + timedelta(days=3))
    assert r_pend_entry["status"] == "PENDING_ENTRY"
    assert "правила v1 без TTL" in r_pend_entry["outcome_note_ru"]
    assert r_pend["counts_in_win_rate"] is False
    assert r_pend["net_bps"] is None
    assert r_pend["mark_to_market_net_bps"] is not None

    r_insuf = evaluate_decision(d, two_bars, now=now)
    assert r_insuf["status"] == "INSUFFICIENT_BARS"
    assert r_insuf["counts_in_win_rate"] is False

    before_decision_bar = {
        "start_ts": T0 - timedelta(hours=6),
        "end_ts": T0 + timedelta(hours=2),
        "available_ts": T0 + timedelta(hours=2, minutes=5),
        "open": Decimal("99"),
        "high": Decimal("99.5"),
        "low": Decimal("90"),
        "close": Decimal("99"),
        "source": "ISS",
        "is_stale": False,
    }
    pit_bars = [
        before_decision_bar,
        dict(_bar(1, open_="101", high="102", low="99.5", close="101"), is_stale=True),
        dict(
            _bar(2, open_="101", high="105", low="100", close="104"),
            available_ts=now + timedelta(days=1),
        ),
    ]
    r_pit = evaluate_decision(d, pit_bars, now=now)
    assert r_pit["entry_reached"] is False
    assert r_pit["bars_observed_in_window"] == 0


def test_evaluate_watch_and_sell_and_scorecard() -> None:
    now = T0 + timedelta(days=40)
    bars = [_bar(i, open_="100", high="102", low="98", close=str(100 + i)) for i in range(1, 8)]
    w = evaluate_decision(
        _decision(action_code="WATCH", invalidation_price=None, target_price=None), bars, now=now
    )
    assert w["status"] == "WATCH_COMPLETED" and w["counts_in_win_rate"] is False
    assert w["price_move_from_ref_bps"] == Decimal("500.00")

    s = evaluate_decision(
        _decision(
            action_code="SELL",
            entry_limit_price=Decimal("101"),
            invalidation_price=Decimal("104"),
            target_price=Decimal("97"),
        ),
        [
            _bar(1, open_="100.5", high="101.2", low="100", close="100.8"),
            _bar(2, open_="100.8", high="101", low="96.5", close="97.5"),
        ],
        now=now,
    )
    assert s["status"] == "COMPLETED_TARGET" and s["is_win"] is True
    assert s["entry_fill_price"] == Decimal("101")

    items = [
        _decision(action_code="WATCH", tags=["Шум — отказ"], author_kind="KIMI_ANALYST"),
        evaluate_decision(
            _decision(decision_id="w1", action_code="WATCH", tags=["Шум — отказ"]), bars, now=now
        ),
        evaluate_decision(
            _decision(decision_id="t1", tags=["Тренд"], author_kind="DETERMINISTIC_RUBRIC"),
            [
                _bar(1, open_="100", high="101", low="99", close="100"),
                _bar(2, open_="100", high="105", low="99", close="104"),
            ],
            now=now,
        ),
    ]
    items[0] = evaluate_decision(items[0], bars, now=now)
    sc = build_scorecard(items)
    assert sc["decisions_total"] == 3
    assert sc["evaluated_trades_count"] == 1 and sc["wins_count"] == 1
    assert sc["win_rate_pct"] == Decimal("100.00")
    assert sc["watch_total_count"] == 2 and sc["watch_completed_count"] == 2
    assert sc["by_author"]["KIMI_ANALYST"]["decisions_total"] == 2
    assert sc["by_author"]["KIMI_ANALYST"]["evaluated_trades_count"] == 0
    assert sc["by_author"]["KIMI_ANALYST"]["win_rate_pct"] is None

    empty_sc = build_scorecard([])
    assert empty_sc["win_rate_pct"] is None and empty_sc["mean_net_bps"] is None
    api = api_dict({"s": sc})
    assert isinstance(api["s"]["win_rate"], str) or api["s"]["win_rate"] is None


def test_scenario_input_validation() -> None:
    ok = ScenarioDecisionInput(
        ticker=" SBER ",
        action_code="BUY",
        thesis_ru="  Покупка на отскоке с подтверждением объёма  ",
        for_reasons=[" объём вырос "],
        against_reasons=[" рынок слабый "],
        tags=["Трендовый отскок"],
    )
    assert ok.ticker == "SBER" and ok.entry_offset_bps == Decimal("20")
    with pytest.raises(ValidationError):
        ScenarioDecisionInput(
            ticker="SBER",
            action_code="BUY",
            thesis_ru="короткий",
            for_reasons=["а"],
            against_reasons=["б"],
            tags=["т"],
        )
    with pytest.raises(ValidationError):
        ScenarioDecisionInput(
            ticker="SBER",
            action_code="BUY",
            thesis_ru="Нормальная длина тезиса для проверки",
            for_reasons=["   "],
            against_reasons=["б"],
            tags=["т"],
        )
    with pytest.raises(ValidationError):
        ScenarioDecisionInput(
            ticker="SBER",
            action_code="BUY",
            thesis_ru="Нормальная длина тезиса для проверки",
            for_reasons=["а"],
            against_reasons=["б"],
            tags=["т"],
            entry_offset_bps=Decimal("900"),
        )


def test_r_multiple_and_watch_quality_metrics() -> None:
    now = T0 + timedelta(days=40)
    target_bars = [
        _bar(1, open_="100", high="101", low="99", close="100"),
        _bar(2, open_="100", high="105", low="99", close="104"),
    ]
    r_win = evaluate_decision(_decision(tags=["Сценарий R"]), target_bars, now=now)
    # entry 100, stop 97 -> risk 3; net gain = 3.9 -> R = 1.30
    assert r_win["r_multiple"] == Decimal("1.30")

    gap_bars = [
        _bar(1, open_="100", high="101", low="99", close="100"),
        _bar(2, open_="94", high="95", low="93", close="94"),
    ]
    r_gap = evaluate_decision(_decision(tags=["Сценарий R"]), gap_bars, now=now)
    assert r_gap["r_multiple"] == Decimal("-2.03")
    assert r_gap["counts_in_win_rate"] is True and r_gap["is_win"] is False

    watch_down_bars = [_bar(i, close=str(100 - i)) for i in range(1, 7)]
    w_down = evaluate_decision(
        _decision(
            action_code="WATCH",
            tags=["Удачное воздержание"],
            invalidation_price=None,
            target_price=None,
        ),
        watch_down_bars,
        now=now,
    )
    assert w_down["status"] == "WATCH_COMPLETED"
    assert w_down["r_multiple"] is None

    sc = build_scorecard([r_win, r_gap, w_down])
    assert sc["evaluated_trades_count"] == 2
    # (1.30 + (-2.03)) / 2 = -0.365 -> quantized -0.36 (Decimal ROUND_HALF_EVEN)
    assert sc["mean_r_multiple"] in (Decimal("-0.36"), Decimal("-0.37"))
    tag_map = {t["tag"]: t for t in sc["by_tag"]}
    assert tag_map["Сценарий R"]["mean_r_multiple"] is not None
    assert tag_map["Удачное воздержание"]["watch_completed_count"] == 1
    assert tag_map["Удачное воздержание"]["watch_completed_down_count"] == 1
    assert tag_map["Удачное воздержание"]["evaluated_trades_count"] == 0
    assert tag_map["Удачное воздержание"]["mean_r_multiple"] is None
