from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from moex_agent.analytics.strategy_trio_report import (
    close_limit_session_profile_name,
    estimate_close_limit_price,
    max_slippage_bps_by_profile,
)
from moex_agent.brokers.tinvest.broker_contour import session_profile_at_msk
from moex_agent.core.enums import OrderSide
from moex_agent.risk.kernel import RiskKernel
from moex_agent.risk.limits import load_risk_limits


def test_session_profile_matches_live_classifier() -> None:
    base = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)  # Monday 03:00 MSK
    for mins in range(0, 7 * 24 * 60, 17):
        dt = base + timedelta(minutes=mins)
        assert close_limit_session_profile_name(dt) == session_profile_at_msk(dt).value
    # Exact boundaries in UTC (MSK-3): 04:00 UTC = 07:00 MSK, 07:00 UTC = 10:00 MSK, 15:40 UTC = 18:40 MSK
    for ts in [
        "2026-12-28T03:59:59+00:00",
        "2026-12-28T04:00:00+00:00",
        "2026-12-28T07:00:00+00:00",
        "2026-12-28T15:40:00+00:00",
    ]:
        dt = datetime.fromisoformat(ts)
        assert close_limit_session_profile_name(dt) == session_profile_at_msk(dt).value


def test_slippage_yaml_values_loaded() -> None:
    m = max_slippage_bps_by_profile()
    assert m["main"] == Decimal("25")
    assert (
        m["morning"] == Decimal("40")
        and m["evening"] == Decimal("40")
        and m["weekend"] == Decimal("60")
    )


def test_estimate_matches_real_risk_kernel_limit_price() -> None:
    limits = load_risk_limits(Path(__file__).resolve().parents[2] / "config" / "risk_limits.yaml")
    kernel = RiskKernel(limits)

    for mark_s, tick_s, qty_sell, qty_buy in [
        ("2415.0", "0.5", 20, -20),
        ("35.74", "0.01", 1399, -1399),
        ("935.2", "0.2", 53, -53),
        ("0.19765", "0.00001", 100, -100),
        ("128.7", "0.05", 10, -10),
    ]:
        mark = Decimal(mark_s)
        tick = Decimal(tick_s)
        bps = Decimal("25")
        # For SELL (close LONG) RiskKernel uses bid_price -> set bid=mark; for BUY uses ask_price -> set ask=mark
        for side, bid, ask, qty_pos in (
            (OrderSide.SELL, mark, mark + tick * 2, qty_sell),
            (OrderSide.BUY, mark - tick * 2, mark, qty_buy),
        ):
            ref = bid if side == OrderSide.SELL else ask
            r = estimate_close_limit_price(ref, qty_pos, tick=tick, max_slippage_bps=bps)
            fake_signal = SimpleNamespace(
                max_entry_price=None, min_entry_price=None, direction="FLAT"
            )
            fake_ctx = SimpleNamespace(
                quote=SimpleNamespace(bid_price=bid, ask_price=ask, session_profile="main"),
                instrument=SimpleNamespace(tick=tick, limit_up=None, limit_down=None),
            )
            expected = kernel._limit_price(fake_signal, fake_ctx, side)  # type: ignore[arg-type]
            assert expected is not None
            assert Decimal(r["price"]) == expected, (mark_s, tick_s, side, r, expected)
            assert expected / tick == (expected / tick).to_integral_value()


def test_unavailable_mark_gives_honest_none() -> None:
    assert (
        estimate_close_limit_price(None, 10, tick=Decimal("0.01"), max_slippage_bps=Decimal("25"))[
            "price"
        ]
        is None
    )
    assert (
        estimate_close_limit_price(
            Decimal("0"), 10, tick=Decimal("0.01"), max_slippage_bps=Decimal("25")
        )["price"]
        is None
    )
    _ = uuid4()
