from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from moex_agent.analytics.l2_quant import compute_l2_from_parts, compute_risk_reject_counterfactual
from moex_agent.analytics.portfolio_quant import (
    compute_account_reconciliation,
    compute_exposure_and_open_risk,
    compute_strategy_correlations_and_mcr,
    compute_stress_tests,
)
from moex_agent.analytics.serialization import api_dict
from moex_agent.research.counterfactual_sim import simulate_counterfactual_trade

T0 = datetime(2026, 12, 29, 7, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)


def assert_finite(obj: dict) -> None:
    s = json.dumps(api_dict(obj), allow_nan=False)
    assert "NaN" not in s and "Infinity" not in s


def test_long_on_s1_short_on_s3_lock_net_gross_open_risk_and_lot_size() -> None:
    positions = [
        {
            "ticker": "SBER",
            "sector": "финансы",
            "account_id": "acc-s1",
            "strategy_id": "s1",
            "strategy_label_ru": "S1",
            "direction": "LONG",
            "qty_lots_signed": 100,
            "lot_size": 10,
            "mark_price": "200",
            "entry_vwap": "198",
            "stop_price": "190",
            "unrealized_pnl_rub": "20000",
        },
        {
            "ticker": "SBER",
            "sector": "финансы",
            "account_id": "acc-s3",
            "strategy_id": "s3",
            "strategy_label_ru": "S3",
            "direction": "SHORT",
            "qty_lots_signed": -60,
            "lot_size": 10,
            "mark_price": "200",
            "entry_vwap": "202",
            "stop_price": "210",
            "unrealized_pnl_rub": "12000",
        },
    ]
    ex = compute_exposure_and_open_risk(positions, portfolio_equity_rub=Decimal("3000000"))
    # lot_size=10 -> long 100*10*200 = 200,000; short 60*10*200 = 120,000.
    assert Decimal(ex["gross_long_rub"]) == Decimal("200000.00")
    assert Decimal(ex["gross_short_rub"]) == Decimal("120000.00")
    assert Decimal(ex["net_exposure_rub"]) == Decimal("80000.00")
    assert Decimal(ex["total_lock_rub"]) == Decimal("120000.00")  # min(200k, 120k)
    assert ex["has_locks"] is True and ex["lock_positions_count"] == 1
    row = ex["tickers"][0]
    assert row["in_lock"] is True and "двойная" in row["lock_note_ru"].lower()

    # Open risk to stops from current mark: LONG (200-190)*1000 = 10000; SHORT (210-200)*600 = 6000.
    assert Decimal(ex["open_risk_to_stops_rub"]) == Decimal("16000.00")
    assert ex["open_risk_pct_of_equity"] == pytest.approx(16000 / 3000000 * 100, abs=1e-3)
    assert ex["open_risk_complete"] is True

    # Profitable stop on LONG (stop 205 > mark 200) gives 0 extra risk; missing stop flags incomplete.
    p2 = positions[0] | {"stop_price": "205"}
    ex2 = compute_exposure_and_open_risk([p2], portfolio_equity_rub=Decimal("3000000"))
    assert Decimal(ex2["open_risk_to_stops_rub"]) == Decimal("0.00")
    ex3 = compute_exposure_and_open_risk(
        [positions[0] | {"stop_price": None}], portfolio_equity_rub=Decimal("3000000")
    )
    assert ex3["open_risk_complete"] is False and ex3["positions_without_stop_or_mark_count"] == 1


def test_reconciliation_exact_identity_and_detects_corrupted_pnl_red() -> None:
    # Start deposit 1,000,000, closed net +500, open unrealized +300 -> equity 1,000,800.
    ctx = {
        "account_id": "a",
        "strategy_id": "s1",
        "equity_rub": Decimal("1000800"),
        "cash_rub": Decimal("990000"),
        "mark_value_signed_rub": Decimal("10800"),
        "enriched_cycles": [
            {
                "status": "CLOSED",
                "net_pnl_rub": Decimal("500"),
                "unrealized_pnl_rub": None,
                "mark_price": None,
            },
            {
                "status": "OPEN",
                "net_pnl_rub": Decimal("0"),
                "unrealized_pnl_rub": Decimal("300"),
                "mark_price": Decimal("101"),
            },
        ],
        "cash_ledger_by_type": {
            "CASH_DEPOSIT": {"count": 1, "amount_rub": Decimal("1000000")},
            "TRADE_PRINCIPAL": {"count": 4, "amount_rub": Decimal("-99500")},
            "COMMISSION": {"count": 2, "amount_rub": Decimal("-5")},
        },
    }
    rec = compute_account_reconciliation(ctx)
    assert rec["reconciled"] is True and rec["discrepancy_rub"] == "0.00" and rec["tone"] == "ok"
    assert "Сверено" in rec["status_label_ru"]

    # Corrupt equity / balance by +1240 -> red discrepancy, never masked.
    bad = dict(ctx)
    bad["equity_rub"] = Decimal("1002040")  # +1240
    rec_bad = compute_account_reconciliation(bad)
    assert rec_bad["reconciled"] is False and rec_bad["tone"] == "danger"
    assert "Расхождение учёта" in rec_bad["status_label_ru"] and "1" in rec_bad["discrepancy_rub"]
    assert Decimal(rec_bad["discrepancy_rub"]) == Decimal("1240.00")


def test_stress_tests_and_correlations_and_mcr_math() -> None:
    pos = [
        {
            "ticker": "A",
            "account_id": "a1",
            "strategy_id": "s1",
            "direction": "LONG",
            "qty_lots_signed": 10,
            "lot_size": 1,
            "mark_price": "100",
            "stop_price": "95",
        },
        {
            "ticker": "B",
            "account_id": "a2",
            "strategy_id": "s2",
            "direction": "SHORT",
            "qty_lots_signed": -10,
            "lot_size": 1,
            "mark_price": "100",
            "stop_price": "105",
        },
    ]
    st = compute_stress_tests(
        pos,
        portfolio_equity_rub=Decimal("100000"),
        betas_by_ticker={"A": Decimal("1"), "B": Decimal("1")},
    )
    sc_map = {s["code"]: s for s in st["scenarios"]}
    assert "IDX_UP_3" in sc_map and "CRISIS_CORR_09" in sc_map
    # Directional -3%: long -3*10=-30, short gains +30 -> net 0 gap PnL; stops at 95/105 not crossed at 97/97.
    assert Decimal(sc_map["IDX_DOWN_3"]["pnl_gap_unmitigated_rub"]) == Decimal("0.00")
    # Crisis adverse to both: -30 each -> -60.
    assert Decimal(sc_map["CRISIS_CORR_09"]["pnl_gap_unmitigated_rub"]) == Decimal("-60.00")
    assert sc_map["CRISIS_CORR_09"]["stops_triggered_count"] == 0
    assert sc_map["IDX_DOWN_5"]["stops_triggered_count"] == 1

    # Correlations: identical +5/-3 series -> r=1; inverse -> -1; zero variance -> None (not fake 1/0).
    d_pnl = {
        "s1": {"d1": Decimal("10"), "d2": Decimal("-5"), "d3": Decimal("8")},
        "s2": {"d1": Decimal("20"), "d2": Decimal("-10"), "d3": Decimal("16")},
        "s3": {"d1": Decimal("-10"), "d2": Decimal("5"), "d3": Decimal("-8")},
        "s0": {"d1": Decimal("0"), "d2": Decimal("0"), "d3": Decimal("0")},
    }
    cm = compute_strategy_correlations_and_mcr(d_pnl, trading_dates=["d1", "d2", "d3"])
    m = cm["windows"]["20"]["all"]["matrix"]
    ids = cm["strategy_ids"]
    i1 = ids.index("s1")
    assert m[i1][ids.index("s2")] == pytest.approx(1.0) and m[i1][ids.index("s3")] == pytest.approx(
        -1.0
    )
    assert m[i1][ids.index("s0")] is None  # zero variance -> honest null

    # Covariance uncorrelated equal variance -> MCR shares equal target weights.
    from moex_agent.analytics.quant_stats import component_risk_shares

    cov = [[Decimal("1"), Decimal("0")], [Decimal("0"), Decimal("1")]]
    shares = component_risk_shares(cov, [Decimal("0.2"), Decimal("0.8")])
    assert (
        shares is not None
        and shares[0] == pytest.approx(1 / 17, abs=1e-4)
        and shares[1] == pytest.approx(16 / 17, abs=1e-4)
    )


def mk_card(i: int, **kw) -> dict:
    base = {
        "nonce": f"nonce-{i}",
        "signal_id": f"sig-{i}",
        "strategy_id": "s1",
        "ticker": "SBER",
        "instrument_uid": "uid-1",
        "direction": "LONG",
        "card_price": Decimal("100"),
        "initial_stop_price": Decimal("95"),
        "horizon_seconds": 3600,
        "code_version": "sandbox-trio-v1",
        "risk_budget_rub": Decimal("5000"),
        "created_at": T0 + timedelta(minutes=i * 10),
        "expires_at": T0 + timedelta(minutes=i * 10, seconds=180),
        "used_at": None,
        "consumed_by_intent_id": None,
    }
    base.update(kw)
    return base


def test_l2_funnel_revocation_late_click_partial_reject_and_selection_bias_banner() -> None:
    c1 = mk_card(1, used_at=T0 + timedelta(minutes=10, seconds=10), consumed_by_intent_id="int-1")
    c2 = mk_card(2, used_at=T0 + timedelta(minutes=20, seconds=25), consumed_by_intent_id="int-2")
    c3 = mk_card(3, used_at=T0 + timedelta(minutes=30, seconds=40), consumed_by_intent_id="int-3")
    c4 = mk_card(4)  # expired with late click attempt
    c5 = mk_card(5)  # expired silent
    c6 = mk_card(6, used_at=T0 + timedelta(minutes=60, seconds=5))  # revoked -> NOT clicked!
    c7 = mk_card(7)  # pending active -> expires_at still in future
    c7["expires_at"] = NOW + timedelta(seconds=90)

    cards = [c1, c2, c3, c4, c5, c6, c7]
    audit_events = [
        {
            "event_type": "l2_callback_rejected",
            "occurred_at": c4["expires_at"] + timedelta(seconds=15),
            "nonce": c4["nonce"],
            "code": "APPROVAL_EXPIRED",
            "intent_id": None,
        },
        {
            "event_type": "l2_order_submitted",
            "occurred_at": c1["used_at"],
            "nonce": c1["nonce"],
            "code": "OK",
            "intent_id": "int-1",
        },
    ]
    orders = [
        {
            "order_uuid": "ord-1",
            "intent_id": "int-1",
            "side": "BUY",
            "status": "FILLED",
            "qty_lots": 10,
            "filled_qty_lots": 10,
            "limit_price": Decimal("100.5"),
            "created_at": c1["used_at"],
        },
        {
            "order_uuid": "ord-2",
            "intent_id": "int-2",
            "side": "BUY",
            "status": "PARTIALLY_FILLED",
            "qty_lots": 10,
            "filled_qty_lots": 5,
            "limit_price": Decimal("100.5"),
            "created_at": c2["used_at"],
        },
        {
            "order_uuid": "ord-3",
            "intent_id": "int-3",
            "side": "BUY",
            "status": "REJECTED",
            "qty_lots": 10,
            "filled_qty_lots": 0,
            "limit_price": Decimal("100.5"),
            "created_at": c3["used_at"],
        },
    ]
    fills = [
        {
            "order_uuid": "ord-1",
            "qty_lots": 10,
            "price": Decimal("101"),
            "commission_rub": Decimal("1"),
            "trade_ts": c1["used_at"],
        },
        {
            "order_uuid": "ord-2",
            "qty_lots": 5,
            "price": Decimal("101.5"),
            "commission_rub": Decimal("0.5"),
            "trade_ts": c2["used_at"],
        },
    ]
    bars = [
        {
            "start_ts": T0 - timedelta(minutes=30) + timedelta(minutes=5 * k),
            "end_ts": T0 - timedelta(minutes=25) + timedelta(minutes=5 * k),
            "available_ts": T0 - timedelta(minutes=25) + timedelta(minutes=5 * k),
            "open": Decimal("100"),
            "high": Decimal("102"),
            "low": Decimal("99"),
            "close": Decimal("100.5"),
            "volume_lots": 100,
        }
        for k in range(40)
    ]
    cycles_by_nonce = {
        "nonce-1": [
            {
                "cycle_id": "cyc-1",
                "status": "CLOSED",
                "net_pnl_rub": "50",
                "r_multiple": 0.5,
                "closed_at": T0.isoformat(),
            }
        ],
    }
    out = compute_l2_from_parts(
        cards=cards,
        revoked_nonces={"nonce-6"},
        audit_events=audit_events,
        orders=orders,
        fills=fills,
        reason_by_order_uuid={"ord-3": "INSUFFICIENT_MARGIN"},
        cycles_by_nonce=cycles_by_nonce,
        bars_map={"uid-1": bars},
        lot_size_by_uid={"uid-1": 1},
        max_hold_by_strategy={"s1": 24},
        risk_reject_top=[],
        now=NOW,
        excluded_non_trio_approvals_count=22,
    )
    sc = out["summary_counts"]
    assert sc == {
        "issued_total": 7,
        "delivered": 6,
        "revoked_undelivered": 1,
        "clicked": 3,
        "expired_no_click": 2,
        "expired_with_late_attempt": 1,
        "pending_active": 1,
        "submitted": 3,
        "executed": 2,
        "closed_cycles": 1,
        "open_cycles_still_open": 0,
    }
    assert (
        out["funnel"][2]["step_conversion"]["k"] == 3
        and out["funnel"][2]["step_conversion"]["n"] == 6
    )
    assert out["funnel"][2]["step_conversion"]["pct"] == pytest.approx(50.0)
    assert out["operator_reaction"]["median_seconds"] == pytest.approx(25.0)
    assert out["operator_reaction"]["mean_ttl_seconds"] == pytest.approx(180.0)

    sb = out["selection_bias"]
    assert sb["model_meta"]["is_model_estimate"] is True
    assert "Модельная оценка несостоявшихся сделок" in sb["model_meta"]["rule_ru"]
    assert "start_ts >= expires_at" in sb["model_meta"]["rule_ru"]
    assert sb["group_clicked_actual"]["n_cycles"] == 1
    assert sb["verdict_tone"] == "neutral"  # N<30 -> never claims operator bias proven
    assert "Недостаточно данных" in sb["verdict_ru"]
    # Slippage positive = worse: BUY at 101 vs card 100 -> +99 bps approx (1%) -> positive.
    assert out["slippage"]["by_side"][0]["mean_bps"] > 0
    assert_finite(out)


def test_counterfactual_strict_next_open_entry_gap_stop_next_open_exit_and_mtm() -> None:
    after = T0 + timedelta(minutes=3)  # inside first bar [T0, T0+5m) -> must NOT use it for entry!
    fut = [
        {
            "start_ts": T0,
            "end_ts": T0 + timedelta(minutes=5),
            "open": Decimal("100"),
            "high": Decimal("120"),
            "low": Decimal("99"),
            "close": Decimal("118"),
        },
        {
            "start_ts": T0 + timedelta(minutes=5),
            "end_ts": T0 + timedelta(minutes=10),
            "open": Decimal("101"),
            "high": Decimal("103"),
            "low": Decimal("99"),
            "close": Decimal("102"),
        },
        {
            "start_ts": T0 + timedelta(minutes=10),
            "end_ts": T0 + timedelta(minutes=15),
            "open": Decimal("80"),
            "high": Decimal("104"),
            "low": Decimal("78"),
            "close": Decimal("85"),
        },
    ]
    # 1. Straddling bar (low 99 high 120) ignored for entry: virtual entry at open of bar2 = 101 (plus 0 slip).
    #    On bar3 gap down to 80 vs stop 90 -> fills at worse open 80 (not 90)!
    r1 = simulate_counterfactual_trade(
        direction="LONG",
        initial_stop_price=Decimal("90"),
        after_ts=after,
        future_bars=fut,
        horizon_seconds=7200,
        max_hold_bars=50,
        entry_slippage_bps=Decimal("0"),
        commission_bps_per_side=Decimal("0"),
    )
    assert r1["simulated"] is True and r1["closed"] is True
    assert r1["entry_at"] == (T0 + timedelta(minutes=5)).isoformat()
    assert Decimal(r1["entry_bar_open_raw"]) == Decimal("101")
    assert r1["exit_reason"] == "STOP" and Decimal(r1["virtual_exit_price"]) == Decimal("80")
    assert r1["r_multiple"] < -1.0  # gap worse than -1R stop (-11 / 11 -> r < -1)

    # 2. Exit signal on bar2 close executes at bar3 OPEN (not bar2 close):
    calls = []

    def eval_exit(en: datetime, bars_held: int) -> bool:
        calls.append((en, bars_held))
        return len(calls) == 1

    fut_clean = [dict(b) for b in fut]
    fut_clean[2] = {
        "start_ts": T0 + timedelta(minutes=10),
        "end_ts": T0 + timedelta(minutes=15),
        "open": Decimal("108"),
        "high": Decimal("110"),
        "low": Decimal("107"),
        "close": Decimal("109"),
    }
    r2 = simulate_counterfactual_trade(
        direction="LONG",
        initial_stop_price=Decimal("90"),
        after_ts=after,
        future_bars=fut_clean,
        horizon_seconds=7200,
        max_hold_bars=50,
        evaluate_exit=eval_exit,
    )
    assert r2["exit_reason"] == "SIGNAL_FLAT"
    assert r2["exit_at"] == (T0 + timedelta(minutes=10)).isoformat()  # bar3 start, not bar2 close

    # 3. Only one bar available and no stop -> MTM unresolved (closed=False):
    r3 = simulate_counterfactual_trade(
        direction="LONG",
        initial_stop_price=Decimal("90"),
        after_ts=after,
        future_bars=fut_clean[:2],
        horizon_seconds=999999,
        max_hold_bars=999,
    )
    assert r3["closed"] is False and r3["exit_reason"] == "DATA_CUTOFF_MTM"

    # No future bar at all -> skip with explicit reason (never extrapolate):
    r4 = simulate_counterfactual_trade(
        direction="LONG",
        initial_stop_price=Decimal("90"),
        after_ts=T0 + timedelta(days=5),
        future_bars=fut,
        horizon_seconds=3600,
        max_hold_bars=10,
    )
    assert r4["simulated"] is False and r4["skip_reason"] == "NO_COMPLETE_BAR_STARTING_AFTER_TS"


def test_risk_reject_counterfactual_smoke_finite() -> None:
    bars = [
        {
            "start_ts": T0 + timedelta(minutes=5 * k),
            "end_ts": T0 + timedelta(minutes=5 * (k + 1)),
            "available_ts": T0 + timedelta(minutes=5 * (k + 1)),
            "open": Decimal("100"),
            "high": Decimal("101"),
            "low": Decimal("99"),
            "close": Decimal("100"),
            "volume_lots": 50,
        }
        for k in range(40)
    ]
    sigs = [
        {
            "signal_id": "s1",
            "strategy_id": "s1",
            "ticker": "A",
            "instrument_uid": "u1",
            "direction": "LONG",
            "ref_price": Decimal("100"),
            "invalidation_price": Decimal("95"),
            "horizon_seconds": 1800,
            "decided_at": T0 + timedelta(minutes=1),
            "rule_codes": ["SPREAD_ABOVE_MAX"],
        },
        {
            "signal_id": "s2",
            "strategy_id": "s1",
            "ticker": "A",
            "instrument_uid": "u1",
            "direction": "LONG",
            "ref_price": Decimal("100"),
            "invalidation_price": Decimal("95"),
            "horizon_seconds": 1800,
            "decided_at": T0 + timedelta(minutes=2),
            "rule_codes": ["QUOTE_STALE"],
        },
    ]
    out = compute_risk_reject_counterfactual(
        rejected_open_signals=sigs,
        total_rejected_open_count=479,
        bars_map={"u1": bars},
        max_hold_by_strategy={"s1": 24},
        virtual_risk_rub=Decimal("1000"),
    )
    assert out["total_rejected_open_count"] == 479 and out["evaluated_sample_count"] == 2
    assert "Модельный" in out["model_banner_ru"] or "модельн" in out["model_banner_ru"].lower()
    assert "НЕ делается" in out["verdict_ru"] or "не " in out["verdict_ru"].lower()
    assert_finite(out)
