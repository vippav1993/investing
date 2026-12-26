from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from moex_agent.analytics.paper_config import (
    PaperAcceptanceConfig,
    load_paper_acceptance,
)
from moex_agent.analytics.tca import TcaFillInput, TcaPriorBar, compute_tca
from moex_agent.data.benchmarks import (
    RusfarObservation,
    rusfar_cash_yield,
    rusfar_compounded_return_bps,
    window_return_bps,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PA_YAML = REPO_ROOT / "config" / "paper_acceptance.yaml"
D = Decimal


@pytest.fixture(scope="module")
def pa() -> PaperAcceptanceConfig:
    return load_paper_acceptance(PA_YAML)


def _prior_bars(n: int = 25, *, avail_offset_hours: int = 1) -> list[TcaPriorBar]:
    bars: list[TcaPriorBar] = []
    base_end = datetime(2025, 1, 1, 16, 0, tzinfo=UTC)
    price = D("100")
    for i in range(n):
        end = base_end + timedelta(days=i)
        price = price * (D("1.01") if i % 2 == 0 else D("0.99"))
        bars.append(
            TcaPriorBar(
                end_ts=end,
                available_ts=end + timedelta(hours=avail_offset_hours),
                close=price,
                volume_shares=D("1000000"),
            )
        )
    return bars


def _fill(
    idx: int,
    trade_ts: datetime,
    price: str,
    arrival: str,
    prior: list[TcaPriorBar],
    commission: str | None = None,
) -> TcaFillInput:
    qty_shares = 100
    p = D(price)
    comm = (
        D(commission)
        if commission is not None
        else (p * D(qty_shares) * D("0.0005")).quantize(D("0.01"))
    )
    return TcaFillInput(
        fill_id=uuid4(),
        side="BUY",
        price=p,
        qty_lots=10,
        lot_size=10,
        commission_rub=comm,
        trade_ts=trade_ts,
        arrival_price=D(arrival),
        prior_bars=prior,
    )


def test_paper_acceptance_yaml_load_and_validation(pa: PaperAcceptanceConfig) -> None:
    assert pa.version == 1 and pa.tca_threshold_configured is True
    assert pa.tca_max_mean_abs_deviation_bps == D("25")
    assert pa.model_tariff_name == "CUSTOM"
    assert pa.model_tariff_commission_rate == D("0.0005")
    with pytest.raises(ValidationError):
        PaperAcceptanceConfig.model_validate({**pa.model_dump(mode="python"), "extra_field": 1})


def test_tca_complete_within_and_above_threshold(pa: PaperAcceptanceConfig) -> None:
    prior = _prior_bars(30)
    last_bar_end = prior[-1].end_ts
    trade_ts = last_bar_end + timedelta(hours=3)
    arrival = str(prior[-1].close)

    # Small slippage of 1 bps vs arrival + exact model commission -> abs deviation well below 25 bps.
    p_small = str((D(arrival) * D("1.0001")).quantize(D("0.0001")))
    fills_small = [
        _fill(i, trade_ts + timedelta(minutes=i), p_small, arrival, prior) for i in range(3)
    ]
    s_ok = compute_tca(fills_small, config=pa)
    assert s_ok.tca_complete is True and s_ok.fills_evaluated == 3
    assert s_ok.mean_abs_deviation_bps is not None and s_ok.mean_abs_deviation_bps < D("25")
    assert s_ok.tca_within_threshold is True

    # Large adverse slippage ~ +500 bps above arrival -> mean abs deviation >> 25 bps -> within=False.
    p_big = str((D(arrival) * D("1.05")).quantize(D("0.01")))
    fills_big = [
        _fill(10 + i, trade_ts + timedelta(minutes=i), p_big, arrival, prior) for i in range(2)
    ]
    s_bad = compute_tca(fills_big, config=pa)
    assert s_bad.tca_complete is True and s_bad.tca_within_threshold is False
    assert s_bad.mean_abs_deviation_bps is not None and s_bad.mean_abs_deviation_bps > D("100")


def test_tca_fail_closed_on_incomplete_model_and_future_bars_excluded(
    pa: PaperAcceptanceConfig,
) -> None:
    few_prior = _prior_bars(5)
    trade_ts = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    s_few = compute_tca([_fill(0, trade_ts, "100.1", "100", few_prior)], config=pa)
    assert s_few.tca_complete is False and s_few.tca_within_threshold is None
    assert s_few.mean_abs_deviation_bps is None
    assert s_few.items[0].reason_code == "INSUFFICIENT_PIT_BARS_FOR_MODEL"

    # Bars with end_ts <= trade_ts but published AFTER trade_ts (available_ts > trade_ts) must not count.
    leaky = _prior_bars(25, avail_offset_hours=48)
    s_leak = compute_tca([_fill(0, trade_ts, "100.1", "100", leaky)], config=pa)
    assert s_leak.tca_complete is False
    assert s_leak.items[0].reason_code == "INSUFFICIENT_PIT_BARS_FOR_MODEL"

    s_empty = compute_tca([], config=pa)
    assert s_empty.tca_complete is False and s_empty.mean_abs_deviation_bps is None
    assert s_empty.tca_within_threshold is None

    s_no_cfg = compute_tca([], config=None)
    assert s_no_cfg.tca_threshold_configured is False and s_no_cfg.tca_within_threshold is None


def test_rusfar_cash_yield_pit_and_fail_closed_and_haircut() -> None:
    d1, d2, d3 = date(2026, 2, 2), date(2026, 2, 3), date(2026, 2, 4)
    daily_cash = [(d1, D("1000000")), (d2, D("1000000")), (d3, D("1000000"))]
    obs = [
        RusfarObservation(
            observation_date=d1,
            rate_percent=D("20"),
            available_ts=datetime(2026, 2, 2, 12, 0, tzinfo=UTC),
            source="iss",
        ),
        # Rate for d2 (Feb 3) is only published on Feb 4 morning -> invisible on d2 (Feb 3), visible on d3 (Feb 4)!
        RusfarObservation(
            observation_date=d2,
            rate_percent=D("10"),
            available_ts=datetime(2026, 2, 4, 9, 0, tzinfo=UTC),
            source="iss",
        ),
    ]
    res = rusfar_cash_yield(daily_cash, obs, haircut_bps=D("0"))
    assert res.available is True and res.yield_rub is not None
    # Day 1 uses 20% (day2 obs not published yet at day1 end), Day 2 also uses 20% (day2 obs published day3 09:00 > day2 end) -> 2 days at 20%, 1 day at 10%.
    expected = (D("2000000") * D("0.20") / D("365") + D("1000000") * D("0.10") / D("365")).quantize(
        D("0.01")
    )
    assert res.yield_rub == expected
    assert res.included_in_cash_ledger is False

    res_hair = rusfar_cash_yield(
        daily_cash, obs, haircut_bps=D("100")
    )  # 1% haircut -> 19% eff on early obs
    assert res_hair.available is True
    assert res_hair.yield_rub is not None and res_hair.yield_rub < res.yield_rub

    # Missing observation for first day -> fail closed (never partial sum).
    late_only = [
        RusfarObservation(
            observation_date=d2,
            rate_percent=D("20"),
            available_ts=datetime(2026, 2, 3, 12, 0, tzinfo=UTC),
            source="iss",
        )
    ]
    res_missing = rusfar_cash_yield(daily_cash, late_only)
    assert res_missing.available is False and res_missing.yield_rub is None
    assert res_missing.missing_rate_days_count == 1


def test_benchmark_helpers() -> None:
    assert window_return_bps(D("100"), D("105")) == D("500")
    assert window_return_bps(None, D("105")) is None
    assert window_return_bps(D("0"), D("105")) is None
    r = rusfar_compounded_return_bps([D("36.5"), D("36.5")], days_per_point=1)
    # Two days at 36.5% annual = 0.1% per day -> (1.001^2 - 1)*10000 = 20.01 bps
    assert abs(r - D("20.01")) < D("0.0001")
