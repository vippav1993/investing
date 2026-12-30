from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from moex_agent.analytics.strategy_trio_report import compute_strategy_exit_level
from moex_agent.core.messages import BarEvent
from moex_agent.core.signal import Direction
from moex_agent.strategies.baseline import PositionContext
from moex_agent.strategies.top100_trio import (
    BollingerRsiReversionStrategy,
    DonchianRvolBreakoutStrategy,
    TrendPullbackStrategy,
)

UID = "uid-exit-level-unit"
T0 = datetime(2026, 12, 30, 8, 0, 0, tzinfo=UTC)


def _mk_bars(closes: list[Decimal], *, vols: list[int] | None = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i, c in enumerate(closes):
        st = T0 + timedelta(minutes=5 * i)
        en = st + timedelta(minutes=5)
        hi = c + Decimal("0.30")
        lo = c - Decimal("0.30")
        if i > 0:
            pc = closes[i - 1]
            hi = max(hi, pc + Decimal("0.05"))
            lo = min(lo, pc - Decimal("0.05"))
        v = vols[i] if vols is not None else 5000
        out.append(
            {
                "start_ts": st,
                "end_ts": en,
                "available_ts": en + timedelta(seconds=8),
                "open": c,
                "high": hi,
                "low": lo,
                "close": c,
                "volume_lots": v,
                "is_stale": False,
            }
        )
    return out


def _with_last_close(bars: list[dict[str, Any]], close: Decimal) -> list[dict[str, Any]]:
    out = [dict(b) for b in bars]
    last = dict(out[-1])
    last["open"] = close
    last["close"] = close
    last["high"] = close + Decimal("0.30")
    last["low"] = close - Decimal("0.30")
    out[-1] = last
    return out


def _base_closes() -> list[Decimal]:
    out: list[Decimal] = []
    for i in range(80):
        wave = Decimal((i % 7) - 3) * Decimal("0.18") + Decimal(i % 3) * Decimal("0.07")
        out.append(Decimal("100") + wave)
    return out


def _eval_signal(strategy: Any, bars: list[dict[str, Any]], qty: int, as_of: datetime) -> Any:
    events = [
        BarEvent(
            instrument_uid=UID,
            ticker="TST",
            class_code="TQBR",
            timeframe="5m",
            start_ts=b["start_ts"],
            end_ts=b["end_ts"],
            open=b["open"],
            high=b["high"],
            low=b["low"],
            close=b["close"],
            volume_lots=b["volume_lots"],
            is_stale=b["is_stale"],
            available_ts=b["available_ts"],
            trace_id=f"trace-{i:08d}",
            recv_ts=b["available_ts"],
            mono_ns=(i + 1) * 1_000_000,
            stream_id="unit-bars",
            ingest_seq=i + 1,
        )
        for i, b in enumerate(bars)
    ]
    return strategy.evaluate(
        instrument_uid=UID,
        ticker="TST",
        class_code="TQBR",
        bars=events,
        adjustments=[],
        position=PositionContext(qty_lots=qty, opened_at=events[-1].end_ts, bars_held=1),
        now=as_of,
        risk_budget_rub=Decimal("10000"),
        code_version="exit-level-test-v1",
        evidence_refs=["bar:1"],
    )


def test_s1_sma20_level_matches_real_strategy_exit_reason() -> None:
    strat = TrendPullbackStrategy()
    sid = strat.params.strategy_id
    base = _mk_bars(_base_closes())
    as_of = base[-1]["available_ts"] + timedelta(seconds=1)

    for qty in (10, -10):
        info = compute_strategy_exit_level(sid, qty, base, as_of=as_of)
        closes = [b["close"] for b in base]
        expected_sma = sum(closes[-20:], Decimal("0")) / Decimal(20)
        assert info["price"] is not None
        assert Decimal(info["price"]) == expected_sma
        assert info["basis_ru"] == "SMA20"

        # Force last close below level for LONG (or above for SHORT) -> trigger_met True AND strategy emits FLAT with SMA reason.
        forced_trig_close = (
            (expected_sma - Decimal("3.0")) if qty > 0 else (expected_sma + Decimal("3.0"))
        )
        b_trig = _with_last_close(base, forced_trig_close)
        info_t = compute_strategy_exit_level(sid, qty, b_trig, as_of=as_of)
        assert info_t["trigger_met"] is True
        sig_t = _eval_signal(strat, b_trig, qty, as_of)
        assert sig_t is not None and sig_t.direction == Direction.FLAT
        assert "SMA(" in sig_t.invalidation_note

        # Force last close on the non-trigger side of SMA -> level trigger not met.
        trig_sma = Decimal(info_t["price"])
        not_trig_close = (trig_sma + Decimal("5.0")) if qty > 0 else (trig_sma - Decimal("5.0"))
        b_not = _with_last_close(base, not_trig_close)
        info_n = compute_strategy_exit_level(sid, qty, b_not, as_of=as_of)
        assert info_n["trigger_met"] is False
        sig_n = _eval_signal(strat, b_not, qty, as_of)
        if sig_n is not None:
            assert "SMA(" not in sig_n.invalidation_note


def test_s2_channel_excludes_last_bar_and_matches_real_strategy() -> None:
    strat = DonchianRvolBreakoutStrategy()
    sid = strat.params.strategy_id
    base = _mk_bars(_base_closes())
    as_of = base[-1]["available_ts"] + timedelta(seconds=1)

    for qty in (25, -25):
        info = compute_strategy_exit_level(sid, qty, base, as_of=as_of)
        assert info["price"] is not None
        if qty > 0:
            exp = min(b["low"] for b in base[-11:-1])
            assert Decimal(info["price"]) == exp
            assert info["basis_ru"] == "канал low 10"
        else:
            exp = max(b["high"] for b in base[-11:-1])
            assert Decimal(info["price"]) == exp
            assert info["basis_ru"] == "канал high 10"

        lvl = Decimal(info["price"])
        # Last bar close beyond channel: S2 channel excludes last bar -> level unchanged and trigger fires in strategy.
        trig_close = (lvl - Decimal("1.0")) if qty > 0 else (lvl + Decimal("1.0"))
        b_trig = _with_last_close(base, trig_close)
        info_t = compute_strategy_exit_level(sid, qty, b_trig, as_of=as_of)
        assert Decimal(info_t["price"]) == lvl
        assert info_t["trigger_met"] is True
        sig_t = _eval_signal(strat, b_trig, qty, as_of)
        assert sig_t is not None and sig_t.direction == Direction.FLAT
        assert "пробой" in sig_t.invalidation_note

        not_trig_close = (lvl + Decimal("1.0")) if qty > 0 else (lvl - Decimal("1.0"))
        b_not = _with_last_close(base, not_trig_close)
        info_n = compute_strategy_exit_level(sid, qty, b_not, as_of=as_of)
        assert Decimal(info_n["price"]) == lvl
        assert info_n["trigger_met"] is False
        sig_n = _eval_signal(strat, b_not, qty, as_of)
        if sig_n is not None:
            assert "пробой" not in sig_n.invalidation_note


def test_s3_mean_target_matches_real_strategy() -> None:
    strat = BollingerRsiReversionStrategy()
    sid = strat.params.strategy_id
    base = _mk_bars(_base_closes())
    as_of = base[-1]["available_ts"] + timedelta(seconds=1)

    for qty in (30, -30):
        info = compute_strategy_exit_level(sid, qty, base, as_of=as_of)
        closes = [b["close"] for b in base]
        expected_mid = sum(closes[-20:], Decimal("0")) / Decimal(20)
        assert info["price"] is not None
        assert Decimal(info["price"]) == expected_mid
        assert info["basis_ru"] == "цель SMA20"

        lvl = expected_mid
        trig_close = (lvl + Decimal("3.0")) if qty > 0 else (lvl - Decimal("3.0"))
        b_trig = _with_last_close(base, trig_close)
        info_t = compute_strategy_exit_level(sid, qty, b_trig, as_of=as_of)
        assert info_t["trigger_met"] is True
        sig_t = _eval_signal(strat, b_trig, qty, as_of)
        assert sig_t is not None and sig_t.direction == Direction.FLAT
        assert "средней SMA(" in sig_t.invalidation_note

        trig_mid = Decimal(info_t["price"])
        not_trig_close = (trig_mid - Decimal("3.0")) if qty > 0 else (trig_mid + Decimal("3.0"))
        b_not = _with_last_close(base, not_trig_close)
        info_n = compute_strategy_exit_level(sid, qty, b_not, as_of=as_of)
        assert info_n["trigger_met"] is False
        sig_n = _eval_signal(strat, b_not, qty, as_of)
        if sig_n is not None:
            assert "средней SMA(" not in sig_n.invalidation_note


def test_pit_stale_and_future_bars_excluded_and_insufficient_bars() -> None:
    sid = DonchianRvolBreakoutStrategy().params.strategy_id
    base = _mk_bars(_base_closes())
    as_of = base[-1]["end_ts"] + timedelta(seconds=30)
    clean_info = compute_strategy_exit_level(sid, 10, base, as_of=as_of)

    poison_stale = dict(base[-1])
    poison_stale["start_ts"] = base[-1]["start_ts"] + timedelta(minutes=5)
    poison_stale["end_ts"] = base[-1]["end_ts"] + timedelta(minutes=5)
    poison_stale["available_ts"] = base[-1]["available_ts"] + timedelta(minutes=5)
    poison_stale["is_stale"] = True
    poison_stale["low"] = Decimal("0.01")

    future_av = dict(base[-1])
    future_av["start_ts"] = poison_stale["end_ts"]
    future_av["end_ts"] = poison_stale["end_ts"] + timedelta(minutes=5)
    future_av["available_ts"] = as_of + timedelta(minutes=10)
    future_av["low"] = Decimal("0.02")

    mixed = [*base, poison_stale, future_av]
    got = compute_strategy_exit_level(sid, 10, mixed, as_of=as_of)
    assert got["price"] == clean_info["price"]

    few = compute_strategy_exit_level(sid, 10, base[:30], as_of=as_of)
    assert few["price"] is None
    assert "Недостаточно" in few["rule_ru"]
