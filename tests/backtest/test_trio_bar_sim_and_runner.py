from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from scripts.run_trio_backtest import make_strategy_instance, run_experiment_job

from moex_agent.backtest.trio_bar_sim import run_bar_simulation
from moex_agent.core.messages import BarEvent
from moex_agent.core.signal import Direction, Signal
from moex_agent.strategies.baseline import PositionContext

T0 = datetime(2026, 12, 28, 7, 0, tzinfo=UTC)


def mk_bars(uid: str, n: int, base_px: Decimal = Decimal("100")) -> list[BarEvent]:
    out = []
    for i in range(n):
        st = T0 + timedelta(minutes=5 * i)
        px = base_px + Decimal(str((i % 9) - 4)) + Decimal(str(i // 40))
        o = px
        c = px + Decimal("0.4" if i % 2 == 0 else "-0.3")
        h = max(o, c) + Decimal("0.5")
        lo = min(o, c) - Decimal("0.5")
        out.append(
            BarEvent(
                instrument_uid=uid,
                ticker="TEST",
                class_code="TQBR",
                timeframe="5m",
                start_ts=st,
                end_ts=st + timedelta(minutes=5),
                available_ts=st + timedelta(minutes=5),
                open=o,
                high=h,
                low=lo,
                close=c,
                volume_lots=100 + i,
                recv_ts=st + timedelta(minutes=5),
                mono_ns=i + 1,
                stream_id="test-sim",
                trace_id=f"sim-trace-{i:06d}",
            )
        )
    return out


class ScriptedStrategy:
    """Deterministic script with valid bar-close now timestamps (no lookahead)."""

    def __init__(self, mode: str = "cycle") -> None:
        self.mode = mode
        self.step = 0

    def evaluate(
        self,
        *,
        position: PositionContext,
        now: datetime,
        bars: list[BarEvent],
        code_version: str,
        **kw,
    ) -> Signal | None:
        # Find index of this bar from its end_ts (deterministic across fresh vs resume runs!)
        bar_i = int((now - T0).total_seconds() // 300) - 1
        last = bars[-1]
        cv = code_version

        def mk(d: Direction, tag: str, st: Decimal | None, cap: Decimal | None = None) -> Signal:
            ref = last.close
            stop_p = (
                st
                if st is not None
                else (ref * Decimal("0.95") if d == Direction.LONG else ref * Decimal("1.05"))
            )
            uid = str(
                uuid.UUID(hex=hashlib.sha256(f"{tag}:{now.isoformat()}".encode()).hexdigest()[:32])
            )
            return Signal(
                signal_id=uid,
                strategy_id="test-sim",
                code_version=cv,
                source=Direction and "QUANT_RULE",
                instrument_uid="u1",
                ticker="TEST",
                class_code="TQBR",
                direction=d,
                horizon_seconds=3600,
                generated_at=now,
                data_asof=now - timedelta(seconds=5),
                valid_until=now + timedelta(minutes=30),
                ref_price=ref,
                max_entry_price=(cap if cap is not None else ref * Decimal("1.05"))
                if d == Direction.LONG
                else None,
                min_entry_price=(ref * Decimal("0.95")) if d == Direction.SHORT else None,
                risk_budget_rub=Decimal("3000"),
                invalidation_price=stop_p if d != Direction.FLAT else None,
            )

        if self.mode == "single":
            if bar_i == 2 and position.qty_lots == 0:
                return mk(Direction.LONG, "open", Decimal("90"), Decimal("500"))
            if bar_i == 8 and position.qty_lots > 0:
                return mk(Direction.FLAT, "close", None)
            return None
        if self.mode == "cap":
            if bar_i == 2 and position.qty_lots == 0:
                return mk(
                    Direction.LONG, "cap", Decimal("90"), Decimal("50")
                )  # next bar open ~100 > cap 50
            return None
        # Cycle script keyed ONLY by bar_i (stateless across resume):
        mod = bar_i % 23
        if position.qty_lots == 0 and mod in (2, 7, 15):
            d = Direction.SHORT if mod == 7 else Direction.LONG
            stop = last.close * (Decimal("0.94") if d == Direction.LONG else Decimal("1.06"))
            return mk(d, f"open-{bar_i}", stop)
        if position.qty_lots != 0 and mod in (12, 20):
            return mk(Direction.FLAT, f"close-{bar_i}", None)
        return None


def test_next_bar_open_execution_no_lookahead_and_price_cap_and_window_end() -> None:
    bars = mk_bars("u1", 40, Decimal("100"))
    # Make bar index 3 (bar open at T0+15m) jump to open 150 to prove entry used bar open after signal, not signal bar close.
    bars[3] = bars[3].model_copy(
        update={
            "open": Decimal("150"),
            "high": Decimal("155"),
            "low": Decimal("149"),
            "close": Decimal("152"),
        }
    )
    bmap = {"u1": bars}
    meta = {"u1": ("TEST", "TQBR", 1)}

    res = run_bar_simulation(
        strategy=ScriptedStrategy("single"),
        bars_by_uid=bmap,
        meta_by_uid=meta,
        code_version="test-sim-v1",
        slippage_bps_per_side=Decimal("0"),
        commission_bps_per_side=Decimal("0"),
        risk_per_trade_rub=Decimal("10000"),
        eval_from_ts=T0 + timedelta(minutes=5),
        close_open_at_end=True,
    )
    assert len(res.closed_cycles) == 1
    c = res.closed_cycles[0]
    # Signal generated at bar_i=2 close (T0 + 15m = bar3 open time). Entry executed at bar3 open = 150, NOT bar2 close!
    assert Decimal(c["entry_vwap"]) == Decimal("150")
    assert c["opened_at"] == (T0 + timedelta(minutes=15)).isoformat()
    assert c["initial_stop_price"] == "90" and c["exit_reason"] in ("SIGNAL_FLAT", "WINDOW_END")
    assert res.state["positions"] == {}  # close_open_at_end left zero open positions

    # Price cap rejection: cap 50 vs open ~100 -> zero entries, canceled_entry_cap == 1
    res_cap = run_bar_simulation(
        strategy=ScriptedStrategy("cap"),
        bars_by_uid=bmap,
        meta_by_uid=meta,
        code_version="test-sim-v1",
        slippage_bps_per_side=Decimal("0"),
        commission_bps_per_side=Decimal("0"),
    )
    assert len(res_cap.closed_cycles) == 0 and res_cap.stats["canceled_entry_cap"] == 1


def test_short_pnl_cash_consistency_and_incremental_resume_matches_full_run_exactly() -> None:
    bars = mk_bars("u1", 220, Decimal("100"))
    # Add a strong down leg to trigger SHORT profits and intrabar stops occasionally.
    for i in range(40, 70):
        st = T0 + timedelta(minutes=5 * i)
        px = Decimal("120") - Decimal(i - 40) * Decimal("1.5")
        bars[i] = bars[i].model_copy(
            update={
                "start_ts": st,
                "end_ts": st + timedelta(minutes=5),
                "available_ts": st + timedelta(minutes=5),
                "open": px,
                "high": px + Decimal("0.5"),
                "low": px - Decimal("2.0"),
                "close": px - Decimal("1.0"),
            }
        )
    bmap = {"u1": bars}
    meta = {"u1": ("TEST", "TQBR", 1)}

    full = run_bar_simulation(
        strategy=ScriptedStrategy("cycle"),
        bars_by_uid=bmap,
        meta_by_uid=meta,
        code_version="test-sim-v1",
        slippage_bps_per_side=Decimal("1"),
        commission_bps_per_side=Decimal("3"),
        close_open_at_end=False,
    )
    # Split after bar index 109 (start_ts = T0 + 109*5m).
    split_start = T0 + timedelta(minutes=109 * 5)
    part1 = run_bar_simulation(
        strategy=ScriptedStrategy("cycle"),
        bars_by_uid=bmap,
        meta_by_uid=meta,
        code_version="test-sim-v1",
        slippage_bps_per_side=Decimal("1"),
        commission_bps_per_side=Decimal("3"),
        actions_from_start_ts=T0,
        eval_from_ts=T0 + timedelta(minutes=5),
        close_open_at_end=False,
    )
    part1 = run_bar_simulation(
        strategy=ScriptedStrategy("cycle"),
        bars_by_uid=bmap,
        meta_by_uid=meta,
        code_version="test-sim-v1",
        slippage_bps_per_side=Decimal("1"),
        commission_bps_per_side=Decimal("3"),
        eval_to_ts=split_start,
        close_open_at_end=False,
    )
    last_s = part1.state["last_start_ts"]
    assert last_s is not None
    from datetime import datetime as dt

    last_dt = dt.fromisoformat(str(last_s))
    part2 = run_bar_simulation(
        strategy=ScriptedStrategy("cycle"),
        bars_by_uid=bmap,
        meta_by_uid=meta,
        code_version="test-sim-v1",
        slippage_bps_per_side=Decimal("1"),
        commission_bps_per_side=Decimal("3"),
        initial_state=part1.state,
        actions_from_start_ts=last_dt + timedelta(minutes=5),
        eval_from_ts=last_dt + timedelta(minutes=5),
        close_open_at_end=False,
    )

    def cyc_key(c: dict) -> tuple:
        return (
            c["opened_at"],
            c["closed_at"],
            c["direction"],
            Decimal(c["entry_vwap"]),
            Decimal(c["exit_vwap"]),
            Decimal(c["net_pnl_rub"]),
            c["exit_reason"],
        )

    assert [cyc_key(c) for c in part2.closed_cycles] == [cyc_key(c) for c in full.closed_cycles]
    assert Decimal(str(part2.state["cash"])) == Decimal(str(full.state["cash"]))
    assert part2.state["positions"].keys() == full.state["positions"].keys()
    # Sanity that script actually produced closed cycles (non-vacuous test):
    assert len(full.closed_cycles) >= 3


def test_backtest_runner_dry_run_is_oos_embargo_plateau_and_json_finite() -> None:
    events = {}
    meta = {}
    for k in range(3):
        uid = f"uid-{k}"
        bl = mk_bars(uid, 300, Decimal("100") + k * 10)
        events[uid] = bl
        meta[uid] = (f"TST{k}", "TQBR", 1)
    out = run_experiment_job(
        engine=None,  # type: ignore[arg-type]
        psy=None,
        strategy_id="trio_trend_pullback_5m_v1",
        params_overrides={"rsi_long_max": "42"},
        events_by_uid=events,
        meta_by_uid=meta,
        commission_bps=Decimal("4"),
        slippage_bps=Decimal("2"),
        risk_per_trade_rub=Decimal("3000"),
        skip_plateau=False,
        force_new=False,
        dry_run=True,
    )
    assert out["dry_run"] is True and out["n_trials_family"] == 0
    ds = out["dataset"]
    t_is_end = datetime.fromisoformat(ds["is_window"][1])
    t_oos_start = datetime.fromisoformat(ds["oos_window"][0])
    assert (
        t_oos_start > t_is_end and (t_oos_start - t_is_end).total_seconds() == ds["embargo_seconds"]
    )
    assert out["plateau"] is not None and "param_plateau_ok" in out["plateau"]
    s = json.dumps(out, allow_nan=False, default=str)
    assert "NaN" not in s and "Infinity" not in s
    st = make_strategy_instance("trio_trend_pullback_5m_v1", {"rsi_long_max": "41"})
    assert st.params.rsi_long_max == Decimal("41")


def test_poller_ingestion_lag_available_ts_does_not_suppress_signals() -> None:
    base = mk_bars("u1", 220, Decimal("100"))
    for i in range(40, 70):
        st = T0 + timedelta(minutes=5 * i)
        px = Decimal("120") - Decimal(i - 40) * Decimal("1.5")
        base[i] = base[i].model_copy(
            update={
                "start_ts": st,
                "end_ts": st + timedelta(minutes=5),
                "available_ts": st + timedelta(minutes=5),
                "open": px,
                "high": px + Decimal("0.5"),
                "low": px - Decimal("2.0"),
                "close": px - Decimal("1.0"),
            }
        )
    lagged = []
    for i, b in enumerate(base):
        lag = timedelta(hours=14) if i < 50 else timedelta(seconds=37)
        lagged.append(b.model_copy(update={"available_ts": b.end_ts + lag}))

    common = {
        "bars_by_uid": {"u1": base},
        "meta_by_uid": {"u1": ("TEST", "TQBR", 1)},
        "code_version": "test-sim-v1",
        "slippage_bps_per_side": Decimal("1"),
        "commission_bps_per_side": Decimal("3"),
        "close_open_at_end": False,
    }
    r_base = run_bar_simulation(strategy=ScriptedStrategy("cycle"), **common)
    r_lag = run_bar_simulation(
        strategy=ScriptedStrategy("cycle"),
        **(common | {"bars_by_uid": {"u1": lagged}}),
    )
    assert len(r_base.closed_cycles) > 0
    assert r_lag.stats == r_base.stats
    assert [c["net_pnl_rub"] for c in r_lag.closed_cycles] == [
        c["net_pnl_rub"] for c in r_base.closed_cycles
    ]


def test_run_sim_window_restricts_daily_returns_to_eval_window_without_warmup_zeros() -> None:
    import scripts.run_trio_backtest as bt

    bars = mk_bars("u1", 240, Decimal("100"))
    common = {
        "meta_by_uid": {"u1": ("TEST", "TQBR", 1)},
        "initial_cash": Decimal("1000000"),
        "risk_per_trade": Decimal("3000"),
        "commission_bps": Decimal("4"),
        "slippage_bps": Decimal("1"),
        "max_notional_share": Decimal("0.05"),
        "max_concurrent": 8,
        "code_version": "test-sim-window-v1",
    }
    ev_from = T0 + timedelta(minutes=5 * 120)
    ev_to = T0 + timedelta(minutes=5 * 239)

    summ_win, cyc_win = bt.run_sim_window(
        strategy=ScriptedStrategy("cycle"),
        events_by_uid={"u1": bars},
        eval_from=ev_from,
        eval_to=ev_to,
        **common,
    )
    full = run_bar_simulation(
        strategy=ScriptedStrategy("cycle"),
        bars_by_uid={"u1": bars},
        meta_by_uid={"u1": ("TEST", "TQBR", 1)},
        code_version="test-sim-window-v1",
        slippage_bps_per_side=Decimal("1"),
        commission_bps_per_side=Decimal("4"),
        risk_per_trade_rub=Decimal("3000"),
        eval_from_ts=ev_from,
        eval_to_ts=ev_to,
        close_open_at_end=True,
    )
    assert [c["opened_at"] for c in cyc_win] == [c["opened_at"] for c in full.closed_cycles]
    assert summ_win["daily_nav_points_window"] <= 2
    assert len(summ_win["daily_returns"]) <= 1
    assert summ_win["sharpe_periodic"] is None


def test_quant_gate_verdict_fails_closed_on_rounded_boundary_probabilities() -> None:
    import scripts.run_trio_backtest as bt

    from moex_agent.risk.limits import QuantGateThresholds

    th = QuantGateThresholds(
        version=1,
        oos_sharpe_min=Decimal("1"),
        oos_is_ratio_min=Decimal("0.5"),
        psr_min=Decimal("0.95"),
        dsr_min=Decimal("0.95"),
    )
    is_m = {"sharpe_periodic": "1.5"}
    oos_m = {"sharpe_periodic": "1.2"}
    for bad_p in (0.0, 1.0):
        out = bt._quant_gate_verdict(
            is_m=is_m, oos_m=oos_m, dsr_oos=0.95, psr_oos=bad_p, thresholds=th
        )
        assert out["verdict"] == "REJECTED"
    good = bt._quant_gate_verdict(is_m=is_m, oos_m=oos_m, dsr_oos=0.96, psr_oos=0.97, thresholds=th)
    assert good["verdict"] == "ADMITTED"
