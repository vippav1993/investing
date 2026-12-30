from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

from moex_agent.analytics.strategy_trio_report import planned_exit_level_for_position
from moex_agent.strategies.features import prior_donchian_high, prior_donchian_low, sma_series
from moex_agent.strategies.top100_trio import build_trio_strategies

T0_HLCS = []
for i in range(35):
    base = Decimal("100") + Decimal(i) * Decimal("1.3")
    T0_HLCS.append((base + Decimal("2"), base - Decimal("2"), base + Decimal("0.5")))


def test_default_windows_match_live_strategy_params() -> None:
    params = {s.params.strategy_id: s.params for s in build_trio_strategies()}
    assert params["trio_trend_pullback_5m_v1"].exit_sma_window == 20
    assert params["trio_donchian_rvol_5m_v1"].exit_lookback == 10
    assert params["trio_bb_rsi_reversion_5m_v1"].bb_window == 20


def test_s1_level_matches_sma20_and_handles_short_and_long() -> None:
    closes = [r[2] for r in T0_HLCS]
    expected = sma_series(closes, 20)[-1]
    for qty in (10, -10):
        r = planned_exit_level_for_position("trio_trend_pullback_5m_v1", qty, T0_HLCS)
        assert r["price"] == expected.quantize(Decimal("0.0001"))
        assert r["basis_ru"] == "SMA20"


def test_s2_level_matches_prior_donchian_excluding_last_bar() -> None:
    lows = [r[1] for r in T0_HLCS]
    highs = [r[0] for r in T0_HLCS]
    idx = len(lows) - 1
    exp_l = prior_donchian_low(lows, idx, 10)
    exp_s = prior_donchian_high(highs, idx, 10)
    rl = planned_exit_level_for_position("trio_donchian_rvol_5m_v1", 5, T0_HLCS)
    rs = planned_exit_level_for_position("trio_donchian_rvol_5m_v1", -5, T0_HLCS)
    assert rl["price"] == exp_l and rl["basis_ru"] == "min 10 баров"
    assert rs["price"] == exp_s and rs["basis_ru"] == "max 10 баров"


def test_s3_level_matches_bb_mid() -> None:
    closes = [r[2] for r in T0_HLCS]
    exp_mid = sum(closes[-20:], Decimal("0")) / Decimal("20")
    r = planned_exit_level_for_position("trio_bb_rsi_reversion_5m_v1", -7, T0_HLCS)
    assert r["price"] == exp_mid.quantize(Decimal("0.0001"))
    assert "SMA20" in r["basis_ru"]


def test_insufficient_bars_gives_honest_none() -> None:
    assert (
        planned_exit_level_for_position("trio_trend_pullback_5m_v1", 1, T0_HLCS[:15])["price"]
        is None
    )
    assert (
        planned_exit_level_for_position("trio_bb_rsi_reversion_5m_v1", 1, T0_HLCS[:19])["price"]
        is None
    )
    assert (
        planned_exit_level_for_position("trio_donchian_rvol_5m_v1", 1, T0_HLCS[:10])["price"]
        is None
    )
    assert (
        planned_exit_level_for_position("trio_donchian_rvol_5m_v1", 1, T0_HLCS[:11])["price"]
        is not None
    )
    assert planned_exit_level_for_position("unknown_sid", 1, T0_HLCS)["price"] is None
    _ = uuid4()
