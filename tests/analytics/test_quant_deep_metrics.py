from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from moex_agent.analytics.quant_cycles import (
    compute_mae_mfe,
    enrich_cycle,
    session_phase_for,
    simulate_trailing_1r_on_cycle,
    summarize_enriched_cycles,
)
from moex_agent.analytics.quant_regime import wilder_adx_and_di_series, wilder_atr_series
from moex_agent.analytics.quant_stats import (
    block_bootstrap,
    maturity_badge,
    sharpe_psr_dsr,
    wilson_interval,
)
from moex_agent.analytics.serialization import api_dict
from moex_agent.analytics.trades import FillRecord, build_logical_trades
from moex_agent.backtest.metrics import (
    _expected_maximum_sharpe,
    probabilistic_sharpe_ratio,
    psr_from_returns,
)
from moex_agent.strategies.features import atr_wilder_series
from moex_agent.strategies.top100_trio import adx_wilder_series

T0 = datetime(2026, 12, 28, 8, 0, tzinfo=UTC)  # 11:00 MSK Monday


def mk_cycle(
    net: Decimal,
    *,
    idx: int = 0,
    entry: Decimal = Decimal("100"),
    stop: Decimal | None = Decimal("90"),
    lots: int = 10,
    lot_size: int = 1,
    opened: datetime | None = None,
    closed: datetime | None = None,
    status: str = "CLOSED",
    direction: str = "LONG",
    costs: Decimal = Decimal("0"),
    bars: list[dict] | None = None,
    exit_stop: Decimal | None = None,
    stop_moves: int = 0,
    version: str = "sandbox-trio-v1",
) -> dict:
    opened_at = opened or (T0 + timedelta(minutes=10 * idx))
    closed_at = (
        closed
        if closed is not None
        else (opened_at + timedelta(minutes=30) if status == "CLOSED" else None)
    )
    peak_shares = lots * lot_size
    base = {
        "cycle_id": str(uuid4()),
        "account_id": "acc-" + direction,
        "instrument_uid": "uid-1",
        "ticker": "SBER",
        "sector": "финансы",
        "strategy_id": "s1",
        "direction": direction,
        "status": status,
        "opened_at": opened_at,
        "closed_at": closed_at,
        "entry_vwap": entry,
        "exit_vwap": Decimal("110") if status == "CLOSED" else None,
        "lot_size": lot_size,
        "opened_lots": lots,
        "open_lots": (lots if direction == "LONG" else -lots) if status == "OPEN" else 0,
        "open_shares": (peak_shares if direction == "LONG" else -peak_shares)
        if status == "OPEN"
        else 0,
        "peak_lots": lots,
        "peak_shares": peak_shares,
        "opened_shares": peak_shares,
        "entry_principal_rub": entry * peak_shares,
        "exit_principal_rub": Decimal("110") * peak_shares if status == "CLOSED" else Decimal("0"),
        "gross_realized_pnl_rub": net + costs if status == "CLOSED" else Decimal("0"),
        "net_pnl_rub": net,
        "realized_costs_rub": costs,
        "commission_rub": costs,
        "unrealized_pnl_rub": Decimal("12") if status == "OPEN" else None,
        "mark_price": Decimal("102") if status == "OPEN" else None,
        "cycle_id_in": None,
    }
    base.pop("cycle_id_in", None)
    return enrich_cycle(
        base,
        initial_stop_price=stop,
        exit_stop_price=exit_stop if exit_stop is not None else stop,
        stop_moves_count=stop_moves,
        entry_atr=Decimal("1.5"),
        version_id=version,
        entry_source="L2_HUMAN",
        exit_reason="OPEN" if status == "OPEN" else "SIGNAL_FLAT",
        regime_code="RANGE",
        bars_during=bars or [],
    )


def assert_json_finite(obj: object) -> None:
    s = json.dumps(
        api_dict(obj if isinstance(obj, dict) else {"v": obj}), allow_nan=False, ensure_ascii=False
    )
    assert "NaN" not in s and "Infinity" not in s


def test_manual_12_cycles_reference_dataset_exact_pf_expectancy_top5_drawdown() -> None:
    nets = [
        Decimal("100"),
        Decimal("-50"),
        Decimal("20"),
        Decimal("200"),
        Decimal("-100"),
        Decimal("-30"),
        Decimal("40"),
        Decimal("-80"),
        Decimal("150"),
        Decimal("-40"),
        Decimal("60"),
        Decimal("-100"),
    ]
    cycles = [mk_cycle(v, idx=i) for i, v in enumerate(nets)]
    s = summarize_enriched_cycles(
        cycles,
        initial_equity_rub=Decimal("1000000"),
        include_bootstrap=True,
        bootstrap_iterations=200,
    )

    assert s["closed_cycles"] == 12
    assert s["wins"] == 6 and s["losses"] == 6 and s["breakeven"] == 0
    assert s["win_rate"] == pytest.approx(0.5) and s["win_rate_ratio"] == "6/12"
    assert Decimal(s["net_pnl_rub"]) == Decimal("170.00")
    assert s["profit_factor_net"] == pytest.approx(1.425)
    assert s["pf_net_infinite"] is False
    assert s["expectancy_rub"] == pytest.approx(170.0 / 12.0, rel=1e-5)
    assert s["expectancy_r"] == pytest.approx(1.7 / 12.0, rel=1e-5)
    assert s["n_r_cycles"] == 12
    assert s["payoff_ratio"] == pytest.approx(1.425, rel=1e-4)

    # Top-5 gains = 200+150+100+60+40 = 550 out of 570 total positive; without top-5 -> -380 < 0.
    assert s["top5_profit_share"] == pytest.approx(550 / 570, rel=1e-4)
    assert Decimal(s["pnl_without_top5_rub"]) == Decimal("-380.00")
    assert s["outlier_dependency_warning"] is True

    # Hand-traced running peak 270 maxDD 170, recovered at 11th cycle to 270 then -100 -> current DD 100.
    assert Decimal(s["max_drawdown_rub"]) == Decimal("170.00")
    assert Decimal(s["current_drawdown_rub"]) == Decimal("100.00")
    assert s["max_drawdown_pct"] == pytest.approx(170.0 / 1_000_270.0 * 100.0, rel=1e-3)
    assert s["sample_maturity"]["code"] == "NOISE"  # N=12 < 30 never painted as proven
    assert_json_finite(s)


def test_initial_stop_only_for_r_and_missing_stop_counter_and_open_separate() -> None:
    # Moved stop from 90 to 104 after entry: R must still use initial 90 (stop_dist=10 -> risk=100).
    moved = mk_cycle(
        Decimal("50"), idx=1, stop=Decimal("90"), exit_stop=Decimal("104"), stop_moves=3
    )
    assert moved["r_multiple"] == pytest.approx(0.5)
    assert moved["initial_risk_rub"] == "100.00"

    no_stop = mk_cycle(Decimal("999"), idx=2, stop=None)
    assert no_stop["has_initial_stop"] is False and no_stop["r_multiple"] is None

    wrong_side = mk_cycle(Decimal("-20"), idx=3, stop=Decimal("110"))  # LONG stop above entry
    assert wrong_side["has_initial_stop"] is False
    assert wrong_side["stop_exclusion_reason"] == "INITIAL_STOP_WRONG_SIDE_OF_VWAP"

    open_c = mk_cycle(Decimal("0"), idx=4, status="OPEN")
    assert open_c["status"] == "OPEN" and open_c["r_multiple"] is None

    s = summarize_enriched_cycles([moved, no_stop, wrong_side, open_c])
    assert s["closed_cycles"] == 3  # open cycle excluded from closed stats
    # All 3 closed cycles stay in net PnL even though 2 lack valid initial stop:
    assert Decimal(s["net_pnl_rub"]) == Decimal("1029.00")
    assert s["n_r_cycles"] == 1
    assert s["initial_stop_missing_count"] == 2
    assert s["initial_stop_missing_pct"] == pytest.approx(66.67)


def test_zero_cycles_and_zero_losses_and_70pct_win_but_negative_pnl() -> None:
    s0 = summarize_enriched_cycles([], include_bootstrap=True)
    assert s0["closed_cycles"] == 0 and s0["win_rate"] is None and s0["profit_factor_net"] is None
    assert (
        s0["expectancy_r"] is None
        and s0["cost_drag_pct"] is None
        and s0["pf_net_infinite"] is False
    )
    assert s0["sample_maturity"]["code"] == "NO_DATA"
    assert_json_finite(s0)

    wins_only = [mk_cycle(Decimal("100"), idx=i) for i in range(3)]
    sw = summarize_enriched_cycles(wins_only)
    assert sw["pf_net_infinite"] is True and sw["profit_factor_net"] is None
    assert "∞" in sw["pf_net_display_note"]
    assert sw["sample_maturity"]["code"] == "NOISE"  # tiny sample -> never green
    assert sw["payoff_ratio"] is None
    assert_json_finite(sw)

    # 7 wins of +10 and 3 losses of -100 -> win_rate 70% but net -230, PF = 70/300 < 1.
    mix = [mk_cycle(Decimal("10"), idx=i) for i in range(7)] + [
        mk_cycle(Decimal("-100"), idx=10 + i) for i in range(3)
    ]
    sm = summarize_enriched_cycles(mix)
    assert sm["win_rate"] == pytest.approx(0.7) and sm["win_rate_ratio"] == "7/10"
    assert sm["expectancy_rub"] == pytest.approx(-23.0)
    assert Decimal(sm["net_pnl_rub"]) == Decimal("-230.00")
    assert sm["profit_factor_net"] == pytest.approx(70.0 / 300.0, abs=1e-5)
    assert sm["profit_factor_net"] < 1.0
    assert sm["cost_drag_pct"] is None  # gross before costs is negative -> never show fake %


def test_maturity_badge_boundaries_and_wilson_and_bootstrap() -> None:
    expected = {
        0: ("NO_DATA", "neutral"),
        1: ("NOISE", "neutral"),
        29: ("NOISE", "neutral"),
        30: ("PRELIMINARY", "warn"),
        99: ("PRELIMINARY", "warn"),
        100: ("MODERATE", "info"),
        199: ("MODERATE", "info"),
        200: ("SUFFICIENT", "ok"),
    }
    for n, (code, tone) in expected.items():
        b = maturity_badge(n)
        assert b["code"] == code and b["tone"] == tone and b["n"] == n

    assert wilson_interval(0, 0) == (None, None)
    lo, hi = wilson_interval(5, 10)
    assert lo is not None and hi is not None and lo < 0.5 < hi

    by_day_sym = {f"2026-12-{20 + i}": [Decimal("10"), Decimal("-10")] for i in range(1, 7)}
    b1 = block_bootstrap(by_day_sym, statistic="mean", iterations=500, seed=123)
    b2 = block_bootstrap(by_day_sym, statistic="mean", iterations=500, seed=123)
    assert b1 == b2  # deterministic PRNG with fixed seed
    assert b1["covers_zero"] is True

    by_day_pos = {f"2026-12-{20 + i}": [Decimal("100"), Decimal("120")] for i in range(1, 9)}
    bp = block_bootstrap(by_day_pos, statistic="mean", iterations=500, seed=7)
    assert bp["covers_zero"] is False and bp["ci_low"] > 0

    single_day = block_bootstrap({"2026-12-28": [Decimal("1"), Decimal("2")]}, iterations=100)
    assert single_day["ci_low"] is None and bool(single_day["note"])
    assert_json_finite(b1)
    assert_json_finite(single_day)


def test_psr_dsr_match_backtest_metrics_formulas_and_atr_adx_match_strategies() -> None:
    rets = [
        Decimal(str(x))
        for x in (
            "0.01",
            "-0.004",
            "0.006",
            "0.012",
            "-0.003",
            "0.008",
            "0.004",
            "-0.002",
            "0.009",
            "0.005",
        )
    ]
    block = sharpe_psr_dsr(rets, n_trials=20, trial_sharpe_variance=Decimal("0.25"))
    assert block["psr"] is not None
    expected_psr = float(psr_from_returns(rets))
    assert block["psr"] == pytest.approx(expected_psr, abs=1e-5)

    # DSR exact comparison with probabilistic_sharpe_ratio at expected max SR threshold:
    sr_dec = Decimal(str(block["sharpe"]))
    # Use backtest internal moment helper via probabilistic function matching:
    from moex_agent.backtest.metrics import _moments

    skew, kurt = _moments(rets)
    exp_max = _expected_maximum_sharpe(Decimal("0.25"), 20)
    exp_dsr = float(
        probabilistic_sharpe_ratio(
            sr_hat=sr_dec, benchmark_sr=exp_max, sample_length=len(rets), skew=skew, kurtosis=kurt
        )
    )
    assert block["dsr"] == pytest.approx(exp_dsr, abs=1e-5)

    degenerate = sharpe_psr_dsr([Decimal("1"), Decimal("1"), Decimal("1")])
    assert degenerate["sharpe"] is None and degenerate["psr"] is None and degenerate["dsr"] is None
    assert_json_finite(degenerate)

    highs = [Decimal("100") + Decimal(i) * Decimal("0.4") + Decimal(i % 5) for i in range(120)]
    lows = [h - Decimal("2") for h in highs]
    closes = [(h + low_v) / Decimal("2") for h, low_v in zip(highs, lows, strict=True)]
    assert wilder_atr_series(highs, lows, closes, 14) == atr_wilder_series(highs, lows, closes, 14)
    assert wilder_adx_and_di_series(highs, lows, closes, 14)[0] == adx_wilder_series(
        highs, lows, closes, 14
    )


def test_scale_in_and_partial_close_vwap_real_fifo_and_lot_size_and_short() -> None:
    day = date(2026, 12, 29)
    t = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)

    def f(i: int, side: str, qty: int, px: str, comm: str) -> FillRecord:
        return FillRecord(
            fill_id=uuid4(),
            account_id="a1",
            trade_id=f"t{i}",
            order_uuid=uuid4(),
            instrument_uid="u-sber",
            ticker="SBER",
            class_code="TQBR",
            side=side,  # type: ignore[arg-type]
            qty_lots=qty,
            price=Decimal(px),
            commission_rub=Decimal(comm),
            trade_ts=t + timedelta(minutes=i * 5),
            settlement_date=day,
            ingest_seq=i + 1,
            lot_size=1,
        )

    fills = [
        f(0, "BUY", 10, "100", "1"),
        f(1, "BUY", 10, "110", "1"),
        f(2, "SELL", 5, "120", "0.5"),
        f(3, "SELL", 15, "130", "1.5"),
    ]
    lt = build_logical_trades(fills, {}, as_of=t + timedelta(hours=2))
    assert len(lt) == 1 and lt[0].status == "CLOSED" and lt[0].direction == "LONG"
    assert lt[0].entry_vwap == Decimal("105") and lt[0].exit_vwap == Decimal("127.5")
    assert lt[0].gross_realized_pnl_rub == Decimal("450")
    assert lt[0].net_pnl_rub == Decimal("446")
    assert lt[0].commission_rub == Decimal("4")

    # Enrich and verify peak_lots from fills = 20 (10+10-5 -> peak 20 lots)
    base = lt[0].model_dump()
    base.update(
        {"peak_lots": 20, "peak_shares": 20, "strategy_id": "s1", "as_of": t + timedelta(hours=2)}
    )
    enr = enrich_cycle(
        base,
        initial_stop_price=Decimal("95"),
        entry_atr=Decimal("2"),
        version_id="v-scale-1",
        entry_source="L2_HUMAN",
        exit_reason="SIGNAL_FLAT",
        regime_code="TREND_UP",
    )
    assert enr["peak_lots"] == 20 and Decimal(enr["entry_vwap"]) == Decimal("105")

    # SHORT cycle: sell 10 @ 200, buy to cover 10 @ 180 -> profit +200 minus fees; lot_size=10 multiplies shares.
    s_short = FillRecord(
        fill_id=uuid4(),
        account_id="a2",
        trade_id="s1",
        order_uuid=uuid4(),
        instrument_uid="u-x",
        ticker="X",
        class_code="TQBR",
        side="SELL",
        qty_lots=10,
        price=Decimal("200"),
        commission_rub=Decimal("2"),
        trade_ts=t,
        settlement_date=day,
        ingest_seq=1,
        lot_size=10,
    )
    b_cov = s_short.model_copy(
        update={
            "fill_id": uuid4(),
            "trade_id": "s2",
            "side": "BUY",
            "price": Decimal("180"),
            "trade_ts": t + timedelta(minutes=10),
            "ingest_seq": 2,
        }
    )
    lst = build_logical_trades([s_short, b_cov], {}, as_of=t + timedelta(hours=1))
    assert len(lst) == 1 and lst[0].direction == "SHORT" and lst[0].status == "CLOSED"
    # (200 - 180) * 10 lots * 10 shares = 2000 gross, minus 4 comm = 1996 net.
    assert lst[0].net_pnl_rub == Decimal("1996")
    assert lst[0].entry_vwap == Decimal("200")


def test_overnight_attribution_session_phases_and_trailing_1r_conservative_stop_first() -> None:
    opened = datetime(2026, 12, 29, 15, 0, tzinfo=UTC)  # 18:00 MSK
    closed = datetime(2026, 12, 30, 7, 15, tzinfo=UTC)  # next day 10:15 MSK
    c = mk_cycle(Decimal("100"), idx=1, opened=opened, closed=closed)
    assert c["closed_date_msk"] == "2026-12-30" and c["opened_date_msk"] == "2026-12-29"
    assert session_phase_for(opened) == "EVENING" or session_phase_for(opened) == "US_OPEN"
    assert session_phase_for(datetime(2026, 12, 29, 7, 5, tzinfo=UTC)) == "OPEN"  # 10:05 MSK
    assert session_phase_for(datetime(2026, 12, 29, 15, 30, tzinfo=UTC)) == "CLOSE"  # 18:30 MSK

    # Bars: bar1 spikes high 120 (passes +1R = 110? entry 100 stop 90 -> 1R=10 -> +1R = 110) and hits low 89 same bar.
    # Conservative rule: OLD stop (90) checked BEFORE peak update -> must exit at stop 90, NOT activate trail on bar high 120!
    bars_both = [
        {
            "start_ts": T0 + timedelta(minutes=5),
            "end_ts": T0 + timedelta(minutes=10),
            "open": Decimal("100"),
            "high": Decimal("120"),
            "low": Decimal("89"),
            "close": Decimal("115"),
        }
    ]
    mm = compute_mae_mfe(
        bars_both,
        entry_vwap=Decimal("100"),
        direction="LONG",
        stop_distance=Decimal("10"),
        peak_shares=10,
    )
    assert mm["mfe_price"] == "20" and mm["mae_price"] == "11"

    tr_both = simulate_trailing_1r_on_cycle(
        entry_vwap=Decimal("100"),
        initial_stop_price=Decimal("90"),
        direction="LONG",
        peak_shares=10,
        bars=bars_both,
        actual_exit_price=Decimal("115"),
        initial_risk_rub_basis=Decimal("100"),
    )
    assert tr_both["computed"] is True and tr_both["trail_exit_triggered"] is False
    assert Decimal(tr_both["model_exit_price"]) <= Decimal(
        "90.01"
    )  # exited at initial stop ~90, never at peak

    # Next sequence: bar1 reaches high 115 without touching stop (low 99), bar2 drops to low 95 -> breakeven floor entry 100 stop triggers.
    bars_pullback = [
        {
            "start_ts": T0,
            "end_ts": T0 + timedelta(minutes=5),
            "open": Decimal("100"),
            "high": Decimal("115"),
            "low": Decimal("99"),
            "close": Decimal("114"),
        },
        {
            "start_ts": T0 + timedelta(minutes=5),
            "end_ts": T0 + timedelta(minutes=10),
            "open": Decimal("114"),
            "high": Decimal("114"),
            "low": Decimal("95"),
            "close": Decimal("96"),
        },
    ]
    tr_be = simulate_trailing_1r_on_cycle(
        entry_vwap=Decimal("100"),
        initial_stop_price=Decimal("90"),
        direction="LONG",
        peak_shares=10,
        bars=bars_pullback,
        actual_exit_price=Decimal("96"),
        initial_risk_rub_basis=Decimal("100"),
    )
    assert tr_be["trail_activated"] is True and tr_be["trail_exit_triggered"] is True
    # Breakeven floor is 100 -> model exit >= 100 (trailing peak 115 -> trail candidate 105 actually!)
    assert Decimal(tr_be["model_exit_price"]) >= Decimal("100") and Decimal(
        tr_be["model_exit_price"]
    ) <= Decimal("106")
