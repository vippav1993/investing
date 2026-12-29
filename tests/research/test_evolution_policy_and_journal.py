from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from moex_agent.research.change_journal import (
    EVENT_PROPOSAL_CREATED,
    ProposalJournalError,
    build_proposal_payload,
    plan_decision,
    reduce_journal_events,
)
from moex_agent.research.evolution_policy import (
    EvolutionPolicyError,
    compute_soft_score_and_size_mult,
    evaluate_hard_kill_switch,
    evaluate_quality_rollback,
    evaluate_stage_gate,
    project_weights_with_hysteresis,
    regime_weight_tilt,
    validate_change_budget,
    validate_mechanical_spec,
)

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)


def test_geometric_multipliers_fixes_old_product_trap_and_hard_vetoes() -> None:
    # 6 x 0.9: old product = 0.531441 (block!), geometric Score = 0.90 (<1.0 -> skip live, 0.25 shadow).
    r_low = compute_soft_score_and_size_mult({f"m{i}": "0.9" for i in range(6)})
    assert r_low["score_float"] == pytest.approx(0.9, abs=1e-4)
    assert (
        r_low["size_mult_float"] == 0.0 and r_low["skipped"] is True and r_low["hard_veto"] is False
    )

    r_sh = compute_soft_score_and_size_mult({f"m{i}": "0.9" for i in range(6)}, shadow_mode=True)
    assert r_sh["size_mult_float"] == 0.25 and r_sh["skipped"] is False

    # 6 x 1.1: old product = 1.771561 (runaway leverage), geometric Score = 1.10 -> SizeMult = 1.0 (capped, not 1.77).
    r_high = compute_soft_score_and_size_mult({f"m{i}": "1.1" for i in range(6)})
    assert r_high["score_float"] == pytest.approx(1.1, abs=1e-4)
    assert r_high["size_mult_float"] == 1.0

    # Neutral 1.00 boundary -> SizeMult 0.5
    r_neu = compute_soft_score_and_size_mult({"a": "1.0", "b": "1.0"})
    assert r_neu["score_float"] == pytest.approx(1.0, abs=1e-4) and r_neu["size_mult_float"] == 0.5

    # Hard veto dominates even with huge soft multipliers 1.5
    r_v = compute_soft_score_and_size_mult(
        {"a": "1.5", "b": "1.5"}, hard_veto_reasons=["Новостное окно ЦБ"]
    )
    assert r_v["hard_veto"] is True and r_v["score_float"] == 0.0 and r_v["size_mult_float"] == 0.0

    for bad in ("0.49", "1.51", "2.0", "0"):
        with pytest.raises(EvolutionPolicyError) as ei:
            compute_soft_score_and_size_mult({"m": bad})
        assert ei.value.code == "MULTIPLIER_OUT_OF_RANGE"

    assert r_high["applied_to_live_orders"] is False


@given(
    st.lists(st.floats(min_value=0, max_value=1, allow_nan=False), min_size=3, max_size=3),
    st.lists(st.floats(min_value=0, max_value=1, allow_nan=False), min_size=3, max_size=3),
)
@settings(max_examples=120)
def test_weight_projection_hysteresis_properties(
    cur_raw: list[float], tgt_raw: list[float]
) -> None:
    if sum(cur_raw) <= 0.01 or sum(tgt_raw) <= 0.01:
        return
    r = project_weights_with_hysteresis([str(x) for x in cur_raw], [str(x) for x in tgt_raw])
    ws = [Decimal(x) for x in r["weights"]]
    cs = [Decimal(x) for x in r["current_weights"]]
    assert sum(ws) == Decimal("1")
    for w in ws:
        assert Decimal("0") <= w <= Decimal("0.600000")
    if not r["step_relaxed_for_cap_feasibility"]:
        for w, c0 in zip(ws, cs, strict=True):
            assert abs(w - c0) <= Decimal("0.100000")


def test_weight_projection_infeasible_cur_relaxed_explicitly_and_regime_scale() -> None:
    r = project_weights_with_hysteresis(["0", "1"], ["0.5", "0.5"])
    assert r["step_relaxed_for_cap_feasibility"] is True and r["step_relaxed_note_ru"]
    ws = [Decimal(x) for x in r["weights"]]
    assert sum(ws) == Decimal("1") and all(Decimal("0") <= w <= Decimal("0.6") for w in ws)

    sh = regime_weight_tilt("SHOCK", ["s1", "s2", "s3"])
    assert (
        sh["risk_budget_scale"] == "0.5"
        and abs(sum(float(x) for x in sh["target_weights"]) - 1.0) < 1e-9
    )
    tr = regime_weight_tilt(
        "TREND_UP",
        ["trio_trend_pullback_5m_v1", "trio_donchian_rvol_5m_v1", "trio_bb_rsi_reversion_5m_v1"],
    )
    assert float(tr["factors"]["trio_trend_pullback_5m_v1"]) > float(
        tr["factors"]["trio_bb_rsi_reversion_5m_v1"]
    )


def test_stage_gates_thresholds_and_probation_retirement_triggers() -> None:
    # S0/S1..S3 3-day local history must FAIL shadow gate on 6m history and N>=50 OOS, never painted green.
    g_short = evaluate_stage_gate(
        "SHADOW",
        {
            "history_months": 0.3,
            "is_trades": 10,
            "oos_trades": 8,
            "is_sharpe": 1.5,
            "oos_sharpe": 1.4,
            "psr": 0.99,
            "dsr": 0.99,
            "param_plateau_ok": True,
        },
    )
    assert g_short["all_passed"] is False
    failed_codes = {c["code"] for c in g_short["checks"] if not c["passed"]}
    assert "history_6m" in failed_codes and "oos_n_50" in failed_codes

    g_ok = evaluate_stage_gate(
        "SHADOW",
        {
            "history_months": 8,
            "is_trades": 120,
            "oos_trades": 80,
            "is_sharpe": 1.6,
            "oos_sharpe": 1.3,
            "psr": 0.97,
            "dsr": 0.96,
            "param_plateau_ok": True,
        },
    )
    assert g_ok["all_passed"] is True

    # DSR below 0.95 (overfitting after multiple testing) blocks even if PF/Sharpe good.
    g_dsr_bad = evaluate_stage_gate(
        "SHADOW",
        {
            "history_months": 8,
            "is_trades": 120,
            "oos_trades": 80,
            "is_sharpe": 1.6,
            "oos_sharpe": 1.3,
            "psr": 0.97,
            "dsr": 0.90,
            "param_plateau_ok": True,
        },
    )
    assert g_dsr_bad["all_passed"] is False

    g_prom_bad_n = evaluate_stage_gate(
        "PROMOTION", {"canary_trades": 30, "canary_days": 15, "canary_pf": 1.4}
    )
    assert g_prom_bad_n["all_passed"] is False
    g_prom_ok = evaluate_stage_gate(
        "PROMOTION", {"canary_trades": 45, "canary_days": 15, "canary_pf": 1.2}
    )
    assert g_prom_ok["all_passed"] is True and g_prom_ok["requires_human"] is True
    assert g_prom_ok["suggested_initial_weight_range"] == [0.10, 0.15]

    # Probation does NOT trigger on emotional small sample 20 trades; triggers on N>=70 with ExpR<0 (ANY comb).
    g_prob_small = evaluate_stage_gate(
        "PROBATION", {"window_trades": 20, "expectancy_r_window": -0.5, "pf_window": 0.4}
    )
    assert g_prob_small["all_passed"] is False
    g_prob = evaluate_stage_gate(
        "PROBATION", {"window_trades": 70, "expectancy_r_window": -0.1, "pf_window": 0.9}
    )
    assert (
        g_prob["all_passed"] is True
        and g_prob["combination"] == "ANY"
        and g_prob["recommended_weight_mult"] == "0.25"
    )

    g_ret = evaluate_stage_gate(
        "RETIREMENT",
        {"window_trades_150_200": 160, "pf_retire_window": 1.05, "expectancy_retire": -0.02},
    )
    assert g_ret["all_passed"] is True
    g_ret_no = evaluate_stage_gate(
        "RETIREMENT",
        {"window_trades_150_200": 160, "pf_retire_window": 1.2, "expectancy_retire": -0.02},
    )
    assert g_ret_no["all_passed"] is False


def test_two_level_rollback_no_emotional_drop_on_10_trades() -> None:
    hk = evaluate_hard_kill_switch(day_drawdown_pct=Decimal("2.6"))
    assert hk["triggered"] is True and hk["auto_applied_to_trading"] is False
    assert evaluate_hard_kill_switch(day_drawdown_pct=Decimal("2.4"))["triggered"] is False
    assert evaluate_hard_kill_switch(dd_vs_hist_maxdd=Decimal("1.6"))["triggered"] is True

    qr_small = evaluate_quality_rollback(
        n_trades_new=12, n_trades_control=90, pf_new=Decimal("0.5"), prob_new_worse=0.99
    )
    assert qr_small["rollback_recommended"] is False
    assert (
        qr_small["verdict"] == "INSUFFICIENT_DATA"
        and "продолжаем наблюдение" in qr_small["verdict_ru"]
    )

    qr_yes = evaluate_quality_rollback(
        n_trades_new=60, n_trades_control=80, pf_new=Decimal("0.8"), prob_new_worse=0.91
    )
    assert qr_yes["rollback_recommended"] is True and qr_yes["auto_applied_to_trading"] is False


def test_mechanical_spec_and_change_budget_rules() -> None:
    spec_good = {
        "universe": "Топ-100 MOEX TQBR с дневным оборотом >= 100 млн ₽ (проверка PIT)",
        "entry_rule": "Вход LONG при RSI(14) < 30 и закрытии выше нижней полосы Боллинджера(20, 2.0)",
        "exit_rule": "Выход при возврате закрытия 5m к SMA20 или появлении сигнала FLAT",
        "stop_rule": "Стоп 2.0×ATR(14) от цены входа на стороне убытка",
        "take_or_time_stop": "Тейк 2.0R или выход через 20 баров (100 минут)",
        "timeframe": "5m",
        "regime_filter": "Торговля только при ADX(14) индекса ниже 22 (флэт)",
        "alpha_rationale": "Возврат к среднему из-за перепроданности внутридневных перекосов маркет-мейкеров",
        "expected_frequency": "Около 6 сделок в день по вселенной",
    }
    assert validate_mechanical_spec(spec_good) == []

    bad_spec = dict(spec_good, entry_rule="Покупаем по настроению когда красиво")
    errs = validate_mechanical_spec(bad_spec)
    assert errs and any("умозритель" in e for e in errs)

    no_digit = dict(spec_good, stop_rule="Стоп ставим недалеко за локальным минимумом")
    assert validate_mechanical_spec(no_digit)

    # Change budget: >3 params in one diff -> error; >3 daily -> error; existing PENDING -> error.
    with pytest.raises(EvolutionPolicyError) as e1:
        validate_change_budget(
            kind="param_change",
            target_strategy_id="s1",
            diff={"a": 1, "b": 2, "c": 3, "d": 4},
            changed_param_keys_today=[],
            active_pending_count_for_strategy=0,
        )
    assert e1.value.code == "CHANGE_BUDGET_TOO_MANY_PARAMS"

    with pytest.raises(EvolutionPolicyError) as e2:
        validate_change_budget(
            kind="param_change",
            target_strategy_id="s1",
            diff={"c": 3},
            changed_param_keys_today=["a", "b", "d"],
            active_pending_count_for_strategy=0,
        )
    assert e2.value.code == "CHANGE_BUDGET_DAILY_LIMIT"

    with pytest.raises(EvolutionPolicyError) as e3:
        validate_change_budget(
            kind="param_change",
            target_strategy_id="s1",
            diff={"a": 1},
            changed_param_keys_today=[],
            active_pending_count_for_strategy=1,
        )
    assert e3.value.code == "ONE_ACTIVE_CHANGE_PER_VERSION"

    with pytest.raises(EvolutionPolicyError) as e4:
        validate_change_budget(
            kind="stage_change",
            target_strategy_id="c4",
            diff={"to_stage": "BACKTEST"},
            changed_param_keys_today=[],
            active_pending_count_for_strategy=0,
            active_new_ideas_count=3,
            is_new_candidate=True,
            candidate_stage="IDEA",
        )
    assert e4.value.code == "PIPELINE_ACTIVE_LIMIT_REACHED"


def _mk_prop(
    pid: str,
    kind: str = "param_change",
    ttl_h: int = 18,
    diff: dict | None = None,
    ctx: dict | None = None,
    metrics_stale: bool = False,
) -> dict:
    return build_proposal_payload(
        kind=kind,
        target_strategy_id="s1",
        title=f"test {pid}",
        diff=diff or {"x": 1},
        rationale="гипотеза проверена на барах",
        risk_note="риск зафиксирован",
        proposed_version_id=f"ver-{pid}-12345",
        base_version_id="sandbox-trio-v1",
        ttl_hours=ttl_h,
        now=NOW,
        context=ctx,
        proposal_id=pid,
        metrics_stale=metrics_stale,
    )


def _ev(pid_payload: dict, at: datetime = NOW, et: str = EVENT_PROPOSAL_CREATED) -> dict:
    return {"event_type": et, "occurred_at": at, "actor": "test", "payload": pid_payload}


def _apply_decision(
    events: list[dict],
    pid: str,
    action: str,
    at: datetime,
    comment: str = "",
    new_pid: str = "new-pid-1",
) -> list[dict]:
    planned = plan_decision(
        events,
        proposal_id=pid,
        action=action,
        comment=comment,
        now=at,
        decided_by="op",
        trace_id="tr",
        new_proposal_id=new_pid,
    )
    out = list(events)
    for et, _tr, pl in planned:
        out.append({"event_type": et, "occurred_at": at, "actor": "op", "payload": dict(pl)})
    return out


def test_journal_ttl_double_approve_recalc_stale_metrics_and_risk_limit_adr_block() -> None:
    ev = [_ev(_mk_prop("p1"))]
    at1 = NOW + timedelta(hours=1)
    st = reduce_journal_events(ev, at1)
    assert st["proposals"][0]["can_approve_now"] is True
    ev2 = _apply_decision(ev, "p1", "approve_sandbox", at1)
    st2 = reduce_journal_events(ev2, at1)
    assert st2["proposals"][0]["status"] == "APPROVED_SANDBOX"

    with pytest.raises(ProposalJournalError) as e_dup:
        plan_decision(
            ev2,
            proposal_id="p1",
            action="approve_sandbox",
            comment="",
            now=at1 + timedelta(minutes=1),
            decided_by="op",
            trace_id="t",
        )
    assert e_dup.value.code == "PROPOSAL_NOT_PENDING"

    # Expired after 18h: cannot approve or send to shadow; recalc makes metrics_stale proposal.
    ev_exp = [_ev(_mk_prop("p2", ttl_h=12))]
    at_exp = NOW + timedelta(hours=13)
    st_exp = reduce_journal_events(ev_exp, at_exp)
    assert (
        st_exp["proposals"][0]["status"] == "EXPIRED"
        and st_exp["proposals"][0]["can_approve_now"] is False
    )
    for act in ("approve_sandbox", "send_to_shadow"):
        with pytest.raises(ProposalJournalError) as ee:
            plan_decision(
                ev_exp,
                proposal_id="p2",
                action=act,
                comment="",
                now=at_exp,
                decided_by="op",
                trace_id="t",
            )  # type: ignore[arg-type]
        assert ee.value.code == "PROPOSAL_TTL_EXPIRED"

    ev_rec = _apply_decision(
        ev_exp, "p2", "request_recalc", at_exp, comment="пересчитай", new_pid="p2-recalc"
    )
    st_rec = reduce_journal_events(ev_rec, at_exp + timedelta(minutes=1))
    by = {p["proposal_id"]: p for p in st_rec["proposals"]}
    assert by["p2"]["status"] == "SUPERSEDED_BY_RECALC"
    assert by["p2-recalc"]["status"] == "PENDING" and by["p2-recalc"]["metrics_stale"] is True
    with pytest.raises(ProposalJournalError) as es:
        plan_decision(
            ev_rec,
            proposal_id="p2-recalc",
            action="approve_sandbox",
            comment="",
            now=at_exp + timedelta(minutes=2),
            decided_by="op",
            trace_id="t",
        )
    assert es.value.code == "PROPOSAL_NEEDS_FRESH_METRICS"

    # risk_limit_change can NEVER be approved via button even before TTL.
    ev_rl = [_ev(_mk_prop("p3", kind="risk_limit_change", diff={"risk_per_trade_max": "0.01"}))]
    for act in ("approve_sandbox", "send_to_shadow"):
        with pytest.raises(ProposalJournalError) as er:
            plan_decision(
                ev_rl,
                proposal_id="p3",
                action=act,
                comment="ok",
                now=at1,
                decided_by="op",
                trace_id="t",
            )  # type: ignore[arg-type]
        assert er.value.code == "RISK_LIMIT_REQUIRES_ADR_PROCEDURE"


def test_journal_reject_comment_weight_hysteresis_weekly_and_stage_gate() -> None:
    ev = [_ev(_mk_prop("p4"))]
    with pytest.raises(ProposalJournalError) as ec:
        plan_decision(
            ev,
            proposal_id="p4",
            action="reject",
            comment="  ",
            now=NOW + timedelta(minutes=5),
            decided_by="op",
            trace_id="t",
        )
    assert ec.value.code == "REJECT_COMMENT_REQUIRED"
    ev_r = _apply_decision(
        ev, "p4", "reject", NOW + timedelta(minutes=5), comment="слишком мало сделок OOS"
    )
    st_r = reduce_journal_events(ev_r, NOW + timedelta(minutes=6))
    assert st_r["proposals"][0]["status"] == "REJECTED"
    assert st_r["proposals"][0]["decisions"][0]["comment"] == "слишком мало сделок OOS"

    # Weight hysteresis violation (>10pp delta) blocked at approval.
    ev_w = [
        _ev(
            _mk_prop(
                "pw",
                kind="weight_change",
                diff={"weights": [0.2, 0.4, 0.4]},
                ctx={"current_weights": [0.333333, 0.333333, 0.333334]},
            )
        )
    ]
    with pytest.raises(ProposalJournalError) as ew:
        plan_decision(
            ev_w,
            proposal_id="pw",
            action="approve_sandbox",
            comment="",
            now=at_w(),
            decided_by="op",
            trace_id="t",
        )
    assert ew.value.code == "WEIGHT_HYSTERESIS_VIOLATION"

    # Weekly frequency block (<7 days since previous weight approval without emergency reason).
    ev_w2 = [
        _ev(
            _mk_prop(
                "pw2",
                kind="weight_change",
                diff={"weights": [0.4, 0.3, 0.3]},
                ctx={
                    "current_weights": [0.333333, 0.333333, 0.333334],
                    "recent_weight_approvals_ts": [(NOW - timedelta(days=2)).isoformat()],
                },
            )
        )
    ]
    with pytest.raises(ProposalJournalError) as ew2:
        plan_decision(
            ev_w2,
            proposal_id="pw2",
            action="approve_sandbox",
            comment="",
            now=NOW + timedelta(minutes=1),
            decided_by="op",
            trace_id="t",
        )
    assert ew2.value.code == "WEIGHT_REVIEW_TOO_FREQUENT"

    # Stage transition gate red -> approve blocked with failing criteria names.
    ev_st = [
        _ev(
            _mk_prop(
                "ps",
                kind="stage_change",
                diff={"to_stage": "SHADOW", "from_stage": "BACKTEST"},
                ctx={
                    "candidate_id": "c1",
                    "stage_gate": {
                        "all_passed": False,
                        "checks": [{"label_ru": "DSR", "passed": False}],
                    },
                },
            )
        )
    ]
    ev_st.append(
        {
            "event_type": "quant_candidate_registered",
            "occurred_at": NOW,
            "actor": "test",
            "payload": {
                "candidate_id": "c1",
                "name_ru": "C1",
                "strategy_id": "s1",
                "initial_stage": "BACKTEST",
                "spec_fingerprint": "abc",
            },
        }
    )
    with pytest.raises(ProposalJournalError) as est:
        plan_decision(
            ev_st,
            proposal_id="ps",
            action="approve_sandbox",
            comment="",
            now=NOW + timedelta(minutes=1),
            decided_by="op",
            trace_id="t",
        )
    assert est.value.code == "STAGE_GATE_CRITERIA_NOT_MET"


def at_w() -> datetime:
    return NOW + timedelta(minutes=5)
