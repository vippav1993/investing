from __future__ import annotations

from decimal import Decimal

import pytest

from moex_agent.backtest.metrics import (
    MetricsInputError,
    _deflated_from_moments,
    max_drawdown,
    minimum_track_record_length,
    probabilistic_sharpe_ratio,
    psr_from_returns,
    sharpe_ratio,
)


def test_paper_2014_worked_example_dsr_table() -> None:
    sr_periodic = Decimal("2.5") / Decimal(250).sqrt()
    expected = {
        10: Decimal("0.9939"),
        25: Decimal("0.9753"),
        46: Decimal("0.9505"),
        88: Decimal("0.9102"),
        100: Decimal("0.9004"),
        250: Decimal("0.8137"),
        1000: Decimal("0.6399"),
    }
    for n_trials, value in expected.items():
        got = _deflated_from_moments(
            sr_hat=sr_periodic,
            sample_length=1250,
            skew=Decimal("-3"),
            kurtosis=Decimal("10"),
            variance_trials=Decimal("0.5") / Decimal(250),
            n_trials=n_trials,
        )
        assert got.quantize(Decimal("0.0001")) == value

    normal_returns_dsr = _deflated_from_moments(
        sr_hat=sr_periodic,
        sample_length=1250,
        skew=Decimal("0"),
        kurtosis=Decimal("3"),
        variance_trials=Decimal("0.5") / Decimal(250),
        n_trials=88,
    )
    assert normal_returns_dsr >= Decimal("0.95")


def test_paper_2012_min_track_record_examples() -> None:
    z_sr = Decimal("2")
    z_bench = Decimal("1")
    for periods_per_year, expected_years in (
        (250, Decimal("2.73")),
        (52, Decimal("2.83")),
        (12, Decimal("3.24")),
    ):
        observations = minimum_track_record_length(
            sr_hat=z_sr / Decimal(periods_per_year).sqrt(),
            benchmark_sr=z_bench / Decimal(periods_per_year).sqrt(),
            skew=Decimal("0"),
            kurtosis=Decimal("3"),
        )
        assert (observations / Decimal(periods_per_year)).quantize(
            Decimal("0.01")
        ) == expected_years


def test_psr_invariants_and_validation_errors() -> None:
    assert probabilistic_sharpe_ratio(
        sr_hat=Decimal("0.2"),
        benchmark_sr=Decimal("0.2"),
        sample_length=100,
        skew=Decimal(0),
        kurtosis=Decimal(3),
    ) == Decimal("0.5")
    series = [
        Decimal("0.001"),
        Decimal("-0.002"),
        Decimal("0.004"),
        Decimal("0.001"),
        Decimal("0.003"),
    ] * 20
    sr = sharpe_ratio(series)
    assert 0 < psr_from_returns(series) < 1
    assert 0 < psr_from_returns(series, benchmark_sr=sr) < 1
    assert max_drawdown([Decimal(100), Decimal(120), Decimal(90), Decimal(110)]) == Decimal("0.25")
    with pytest.raises(MetricsInputError):
        sharpe_ratio([Decimal(1), Decimal(1)])
    with pytest.raises(MetricsInputError):
        probabilistic_sharpe_ratio(
            sr_hat=Decimal("10"),
            benchmark_sr=Decimal(0),
            sample_length=2,
            skew=Decimal(100),
            kurtosis=Decimal(1),
        )
