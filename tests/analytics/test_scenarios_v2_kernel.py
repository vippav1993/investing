from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from moex_agent.analytics.scenarios import (
    _mini_trade_stats,
    build_scorecard,
    evaluate_decision,
    render_scenarios_weekly_markdown,
)
from moex_agent.analytics.serialization import api_dict

T0 = datetime(2027, 2, 1, 10, 0, tzinfo=UTC)


def _bar(
    idx: int,
    *,
    open_: str = "100",
    high: str = "101",
    low: str = "99",
    close: str = "100",
) -> dict[str, Any]:
    st = T0 + timedelta(days=idx, hours=21)
    en = st + timedelta(hours=8)
    return {
        "start_ts": st,
        "end_ts": en,
        "available_ts": en + timedelta(minutes=5),
        "open": Decimal(open_),
        "high": Decimal(high),
        "low": Decimal(low),
        "close": Decimal(close),
        "source": "ISS",
        "is_stale": False,
    }


def _decision(**overrides: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "decision_id": "dec-v2",
        "author_kind": "KIMI_ANALYST",
        "ticker": "SBER",
        "class_code": "TQBR",
        "instrument_uid": "uid-sber",
        "action_code": "BUY",
        "horizon_bars": 5,
        "recorded_at_utc": T0,
        "ref_price": Decimal("100"),
        "entry_limit_price": Decimal("100"),
        "invalidation_price": Decimal("97"),
        "target_price": Decimal("106"),
        "thesis_ru": "Тестовое решение v2 для проверки правил исполнения",
        "for_reasons": ["за"],
        "against_reasons": ["против"],
        "noise_notes": ["шум"],
        "tags": ["Тестовый тег"],
    }
    d.update(overrides)
    return d


def _mk_trade_rows(specs: list[tuple[str, str, str, bool]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for i, (tag, gross, rt, pv) in enumerate(specs):
        rows.append(
            {
                "decision_id": f"r-{i}",
                "counts_in_win_rate": True,
                "is_win": Decimal(gross) - Decimal(rt) > 0,
                "gross_bps": Decimal(gross),
                "net_bps": Decimal(gross) - Decimal(rt),
                "round_trip_cost_bps": Decimal(rt),
                "r_multiple": Decimal("1.00")
                if Decimal(gross) - Decimal(rt) > 0
                else Decimal("-1.00"),
                "entry_fill_price": Decimal("100"),
                "invalidation_price": Decimal("97"),
                "mae_bps": Decimal("-50"),
                "mfe_bps": Decimal("80"),
                "tags": [tag],
                "process_violation": pv,
                "process_violation_codes": ["STOP_INSIDE_NOISE_0_8_ATR"] if pv else [],
                "regime_bucket": "TREND_UP_VOL_NORMAL",
                "setup_kind": "TREND_PULLBACK",
            }
        )
    return rows


def test_v1_immutable_and_absent_schema_version() -> None:
    bars = [
        _bar(1, open_="101", high="102", low="100.0", close="100.5"),
        _bar(2, open_="100.5", high="107", low="100", close="106"),
    ]
    r = evaluate_decision(_decision(), bars, now=T0 + timedelta(days=30))
    assert r["rules_version"] == 1 and r["schema_version"] == 1
    assert r["limit_ttl_bars"] is None and r["queue_buffer_bps"] is None
    assert r["status"] == "COMPLETED_TARGET" and r["entry_fill_price"] == Decimal("100")
    assert "без срока жизни лимитки (TTL)" in r["rules_version_ru"]


def test_v2_queue_buffer_and_gap_open_fill() -> None:
    now = T0 + timedelta(days=30)
    d = _decision(schema_version=2, queue_buffer_bps=Decimal("10"), limit_ttl_bars=3)
    touch_only = [
        _bar(1, open_="101", high="102", low="99.95", close="100.5"),
        _bar(2, open_="100.5", high="101", low="100.2", close="100.4"),
    ]
    r1 = evaluate_decision(d, touch_only, now=T0 + timedelta(days=4))
    assert r1["entry_reached"] is False and r1["status"] == "PENDING_ENTRY"

    penetrate = [
        touch_only[0],
        _bar(2, open_="100.5", high="101", low="99.85", close="100.0"),
        _bar(3, open_="100.0", high="107", low="99.8", close="106"),
    ]
    r2 = evaluate_decision(d, penetrate, now=now)
    assert r2["entry_reached"] is True and r2["entry_fill_price"] == Decimal("100")
    assert r2["status"] == "COMPLETED_TARGET"

    gap_open = [
        _bar(1, open_="99.5", high="100.2", low="99.2", close="99.8"),
        _bar(2, open_="100", high="107", low="99.5", close="106"),
    ]
    r3 = evaluate_decision(d, gap_open, now=now)
    assert r3["entry_reached"] is True and r3["entry_fill_price"] == Decimal("99.5")


def test_v2_limit_ttl_expires_and_ignores_later_touch() -> None:
    now = T0 + timedelta(days=30)
    d = _decision(schema_version=2, limit_ttl_bars=2, queue_buffer_bps=Decimal("2"))
    one_bar = [_bar(1, open_="102", high="103", low="101.5", close="102.5")]
    r_early = evaluate_decision(d, one_bar, now=T0 + timedelta(days=2))
    assert r_early["status"] == "PENDING_ENTRY"
    assert "TTL ещё действует" in r_early["outcome_note_ru"]

    bars = [
        _bar(1, open_="102", high="103", low="101.5", close="102.5"),
        _bar(2, open_="102.5", high="103", low="101.2", close="102.2"),
        _bar(3, open_="102", high="108", low="95", close="107"),
        _bar(4, open_="107", high="120", low="106", close="119"),
        _bar(5, open_="119", high="121", low="118", close="120"),
    ]
    r_v2 = evaluate_decision(d, bars, now=now)
    assert r_v2["status"] == "ENTRY_TTL_EXPIRED"
    assert r_v2["entry_reached"] is False and r_v2["counts_in_win_rate"] is False
    assert r_v2["net_bps"] is None

    r_v1 = evaluate_decision(_decision(schema_version=1), bars, now=now)
    assert r_v1["entry_reached"] is True

    partial_ttl = bars[:2]
    r_exp_now = evaluate_decision(d, partial_ttl, now=T0 + timedelta(days=4))
    assert r_exp_now["status"] == "ENTRY_TTL_EXPIRED"


def test_v2_cancelled_invalidated_before_entry() -> None:
    now = T0 + timedelta(days=30)
    d = _decision(
        schema_version=2,
        entry_limit_price=Decimal("95"),
        invalidation_price=Decimal("93"),
        target_price=Decimal("105"),
        cancel_before_entry_price=Decimal("99"),
        limit_ttl_bars=3,
        queue_buffer_bps=Decimal("2"),
    )
    bars = [
        _bar(1, open_="100.5", high="101", low="99.5", close="98.8"),
        _bar(2, open_="98", high="99", low="94", close="95"),
    ]
    r = evaluate_decision(d, bars, now=now)
    assert r["status"] == "CANCELLED_INVALIDATED"
    assert r["entry_reached"] is False and r["counts_in_win_rate"] is False


def test_limit_execution_economics_terminal_pairs_and_counterfactual() -> None:
    now = T0 + timedelta(days=30)
    d1 = _decision(decision_id="d1", schema_version=2, limit_ttl_bars=1, horizon_bars=2)
    b1 = [
        _bar(1, open_="100", high="101", low="99.5", close="100.5"),
        _bar(2, open_="100.5", high="107", low="100", close="106"),
    ]
    r1 = evaluate_decision(d1, b1, now=now)
    assert r1["status"] == "COMPLETED_TARGET" and r1["net_bps"] == Decimal("590.00")
    assert r1["counterfactual_now_entry_status"] == "COMPLETED_TARGET"
    assert r1["counterfactual_now_entry_net_bps"] == Decimal("590.00")

    d2 = _decision(decision_id="d2", schema_version=2, limit_ttl_bars=1, horizon_bars=2)
    b2 = [
        _bar(1, open_="102", high="105", low="101", close="104.8"),
        _bar(2, open_="105", high="110", low="104", close="109"),
    ]
    r2 = evaluate_decision(d2, b2, now=now)
    assert r2["status"] == "ENTRY_TTL_EXPIRED" and r2["counts_in_win_rate"] is False
    assert r2["counterfactual_now_entry_net_bps"] == Decimal("590.00")

    d3 = _decision(
        decision_id="d3",
        action_code="SELL",
        entry_limit_price=Decimal("102"),
        invalidation_price=Decimal("104"),
        target_price=Decimal("96"),
        schema_version=2,
        limit_ttl_bars=1,
        horizon_bars=2,
    )
    b3 = [
        _bar(1, open_="100", high="100.5", low="96", close="96.5"),
        _bar(2, open_="97", high="105", low="96.8", close="104"),
    ]
    r3 = evaluate_decision(d3, b3, now=now)
    assert r3["status"] == "ENTRY_TTL_EXPIRED" and r3["counts_in_win_rate"] is False
    assert r3["counterfactual_now_entry_status"] == "COMPLETED_STOP"
    assert Decimal(str(r3["counterfactual_now_entry_net_bps"])) < 0

    sc = build_scorecard([r1, r2, r3])
    le = sc["limit_execution_economics"]
    assert le["limit_terminal_count"] == 3
    assert le["limit_filled_in_terminal_count"] == 1
    assert le["limit_entry_fill_rate_pct"] == Decimal("33.33")
    assert le["unfilled_terminal_count"] == 2
    assert le["missed_profitable_moves_count"] == 1
    assert le["avoided_losing_moves_count"] == 1
    assert le["limit_strategy_total_net_bps"] == Decimal("590.00")
    expected_imm = (
        r1["counterfactual_now_entry_net_bps"]
        + r2["counterfactual_now_entry_net_bps"]
        + r3["counterfactual_now_entry_net_bps"]
    ).quantize(Decimal("0.01"))
    assert le["immediate_strategy_total_net_bps"] == expected_imm
    assert le["limit_vs_immediate_total_delta_bps"] == (
        le["limit_strategy_total_net_bps"] - le["immediate_strategy_total_net_bps"]
    ).quantize(Decimal("0.01"))
    assert sc["entry_ttl_expired_count"] == 2


def test_limit_economics_honest_none_when_no_terminal_pairs() -> None:
    r = evaluate_decision(_decision(schema_version=2), [], now=T0 + timedelta(days=1))
    sc = build_scorecard([r])
    le = sc["limit_execution_economics"]
    assert le["limit_terminal_count"] == 0
    assert le["limit_vs_immediate_total_delta_bps"] is None
    assert le["limit_entry_fill_rate_pct"] is None


def test_shrinkage_wilson_and_m0_math() -> None:
    stats = _mini_trade_stats(
        _mk_trade_rows([("A", "50", "10", False)]),
        prior_win_rate=Decimal("0.5"),
        prior_mean_r=Decimal("0"),
    )
    # (1 + 20*0.5) / (1 + 20) = 11/21 -> 52.38%
    assert stats["win_rate_pct"] == Decimal("100.00")
    assert stats["win_rate_shrunk_pct"] == Decimal("52.38")
    assert stats["small_sample"] is True and stats["evaluated_trades_count"] == 1
    assert stats["win_rate_wilson95_low_pct"] is not None
    assert (
        stats["win_rate_wilson95_low_pct"] < Decimal("100") <= stats["win_rate_wilson95_high_pct"]
    )

    ten = _mini_trade_stats(
        _mk_trade_rows([("A", "50", "10", False)] * 8 + [("A", "-50", "10", False)] * 2)
    )
    assert ten["win_rate_pct"] == Decimal("80.00")
    assert ten["win_rate_wilson95_low_pct"] < Decimal("80") < ten["win_rate_wilson95_high_pct"]
    assert ten["win_rate_wilson95_high_pct"] - ten["win_rate_wilson95_low_pct"] > Decimal("20")

    empty = _mini_trade_stats([])
    assert empty["win_rate_pct"] is None
    assert empty["win_rate_shrunk_pct"] is None
    assert empty["win_rate_wilson95_low_pct"] is None
    assert empty["win_rate_cost2x_pct"] is None


def test_cost_2x_stress_breakeven_and_process_violation() -> None:
    specs = [
        ("Тонкий край", "15", "10", False),
        ("Тонкий край", "15", "10", True),
        ("Другой", "200", "10", False),
        ("Другой", "-100", "10", False),
    ]
    # Тонкий край: net = +5 (win при обычных издержках), но при x2: 15 - 20 = -5 -> не победа.
    rows = _mk_trade_rows(specs)
    sc = build_scorecard(rows)
    assert sc["evaluated_trades_count"] == 4 and sc["wins_count"] == 3
    assert sc["win_rate_pct"] == Decimal("75.00")
    # net2x: -5, -5, +180, -120 -> wins=1 of 4
    assert sc["win_rate_cost2x_pct"] == Decimal("25.00")
    assert sc["process_violation_count"] == 1
    assert sc["discipline_clean_scorecard"]["evaluated_trades_count"] == 3
    assert sc["by_tag"][0]["win_rate_pct"] is not None
    tag_map = {t["tag"]: t for t in sc["by_tag"]}
    assert tag_map["Тонкий край"]["win_rate_cost2x_pct"] == Decimal("0.00")
    assert "by_regime" in sc and "by_setup" in sc
    assert sc["by_regime"][0]["tag"] == "TREND_UP_VOL_NORMAL"

    be_rows = _mk_trade_rows([("BE", "210", "10", False), ("BE", "-90", "10", False)])
    be_sc = build_scorecard(be_rows)
    # avg win net = 200, avg loss net = -100 -> 100 / 300 = 33.33%
    assert be_sc["breakeven_win_rate_pct"] == Decimal("33.33")


def test_build_scorecard_global_prior_and_weekly_markdown_render() -> None:
    rows = _mk_trade_rows(
        [("Победитель", "50", "10", False)]
        + [("Фон", "50", "10", False)] * 25
        + [("Фон", "-50", "10", False)] * 25
    )
    sc = build_scorecard(rows)
    tag_map = {t["tag"]: t for t in sc["by_tag"]}
    rare = tag_map["Победитель"]
    # global p0 = 26 / 51; shrunk for n=1, w=1 = (1 + 20*(26/51)) / 21 * 100
    expected = (
        (Decimal("1") + Decimal("20") * (Decimal("26") / Decimal("51")))
        / Decimal("21")
        * Decimal("100")
    ).quantize(Decimal("0.01"))
    assert rare["win_rate_shrunk_pct"] == expected
    assert rare["small_sample"] is True

    md = render_scenarios_weekly_markdown(sc, as_of=T0)
    for needle in (
        "Что работает сейчас",
        "Стресс издержек ×2",
        "Точка безубыточности",
        "Не принимаем за сигнал (не прошли предохранитель выборки)",
        "Экономика лимитного входа",
        "process_violation",
        "Champion",
        "Challenger",
    ):
        assert needle in md
    api_sc = api_dict(sc)
    md_from_api_strings = render_scenarios_weekly_markdown(api_sc, as_of=T0.isoformat())
    assert "Что работает сейчас" in md_from_api_strings

    empty_md = render_scenarios_weekly_markdown(build_scorecard([]), as_of=T0)
    assert "Побед ещё нет" in empty_md
    assert "н/д" in empty_md
