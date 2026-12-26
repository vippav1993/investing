from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from math import e
from statistics import NormalDist
from typing import Any

from psycopg import Connection

from moex_agent.risk.quant_gate import fetch_n_trials

EULER_MASCHERONI = Decimal("0.57721566490153286060651209008240243104215933593992")


class MetricsInputError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def sharpe_ratio(
    returns: Sequence[Decimal],
    *,
    risk_free_per_period: Decimal = Decimal("0"),
) -> Decimal:
    values = [value - risk_free_per_period for value in returns]
    _require_sample(values)
    n = Decimal(len(values))
    mean = sum(values, Decimal("0")) / n
    variance = sum(((value - mean) ** 2 for value in values), Decimal("0")) / Decimal(
        len(values) - 1
    )
    if variance == 0:
        raise MetricsInputError("ZERO_VARIANCE", "Sharpe ratio is undefined for zero variance")
    return mean / variance.sqrt()


def probabilistic_sharpe_ratio(
    *,
    sr_hat: Decimal,
    benchmark_sr: Decimal,
    sample_length: int,
    skew: Decimal,
    kurtosis: Decimal,
) -> Decimal:
    if (
        sample_length < 2
        or kurtosis < 1
        or not all(v.is_finite() for v in (sr_hat, benchmark_sr, skew, kurtosis))
    ):
        raise MetricsInputError("PSR_INPUT_INVALID", "Invalid PSR moments or sample length")
    t = Decimal(sample_length)
    variance_term = (
        Decimal("1") - skew * sr_hat + ((kurtosis - Decimal("1")) / Decimal("4")) * sr_hat * sr_hat
    )
    if variance_term <= 0:
        raise MetricsInputError(
            "PSR_SE_NON_POSITIVE", "Non-positive Sharpe estimator variance term"
        )
    se = (variance_term / (t - Decimal("1"))).sqrt()
    probability = Decimal(str(NormalDist().cdf(float((sr_hat - benchmark_sr) / se))))
    if not (Decimal("0") < probability < Decimal("1")):
        raise MetricsInputError("PSR_PROBABILITY_BOUNDARY", "PSR rounded to 0 or 1")
    return probability


def psr_from_returns(
    returns: Sequence[Decimal],
    *,
    benchmark_sr: Decimal = Decimal("0"),
    risk_free_per_period: Decimal = Decimal("0"),
) -> Decimal:
    moments = _moments(returns)
    sr = sharpe_ratio(returns, risk_free_per_period=risk_free_per_period)
    return probabilistic_sharpe_ratio(
        sr_hat=sr,
        benchmark_sr=benchmark_sr,
        sample_length=len(returns),
        skew=moments[0],
        kurtosis=moments[1],
    )


def minimum_track_record_length(
    *,
    sr_hat: Decimal,
    benchmark_sr: Decimal,
    skew: Decimal,
    kurtosis: Decimal,
    confidence: Decimal = Decimal("0.95"),
) -> Decimal:
    if not (Decimal("0.5") < confidence < Decimal("1")) or sr_hat <= benchmark_sr:
        raise MetricsInputError(
            "MINTRL_INPUT_INVALID", "Require confidence in (0.5,1) and SR > benchmark"
        )
    factor = (
        Decimal("1") - skew * sr_hat + ((kurtosis - Decimal("1")) / Decimal("4")) * sr_hat * sr_hat
    )
    if factor <= 0:
        raise MetricsInputError(
            "MINTRL_VARIANCE_NON_POSITIVE", "Non-positive Sharpe variance factor"
        )
    z = Decimal(str(NormalDist().inv_cdf(float(confidence))))
    return Decimal("1") + factor * (z / (sr_hat - benchmark_sr)) ** 2


def max_drawdown(nav_series: Sequence[Decimal]) -> Decimal:
    if not nav_series or any(value <= 0 for value in nav_series):
        raise MetricsInputError("NAV_SERIES_INVALID", "NAV series must be non-empty and positive")
    peak = nav_series[0]
    max_dd = Decimal("0")
    for value in nav_series:
        peak = max(peak, value)
        max_dd = max(max_dd, (peak - value) / peak)
    return max_dd


def _expected_maximum_sharpe(variance_trials: Decimal, n_trials: int) -> Decimal:
    if variance_trials < 0 or n_trials < 1:
        raise MetricsInputError("DSR_TRIALS_INVALID", "Require variance >= 0 and n_trials >= 1")
    if variance_trials == 0 or n_trials == 1:
        return Decimal("0")
    nd = NormalDist()
    n = float(n_trials)
    gamma = float(EULER_MASCHERONI)
    z_factor = (1 - gamma) * nd.inv_cdf(1 - 1 / n) + gamma * nd.inv_cdf(1 - 1 / (n * e))
    return variance_trials.sqrt() * Decimal(str(z_factor))


def _deflated_from_moments(
    *,
    sr_hat: Decimal,
    sample_length: int,
    skew: Decimal,
    kurtosis: Decimal,
    variance_trials: Decimal,
    n_trials: int,
) -> Decimal:
    threshold = _expected_maximum_sharpe(variance_trials, n_trials)
    return probabilistic_sharpe_ratio(
        sr_hat=sr_hat,
        benchmark_sr=threshold,
        sample_length=sample_length,
        skew=skew,
        kurtosis=kurtosis,
    )


def deflated_sharpe_ratio_from_registry(
    conn: Connection[Any],
    experiment_family: str,
    returns: Sequence[Decimal],
    *,
    risk_free_per_period: Decimal = Decimal("0"),
) -> Decimal:
    n_trials = fetch_n_trials(conn, experiment_family)
    variance_trials = _fetch_trial_sharpe_variance(conn, experiment_family)
    sr = sharpe_ratio(returns, risk_free_per_period=risk_free_per_period)
    skew, kurtosis = _moments(returns)
    return _deflated_from_moments(
        sr_hat=sr,
        sample_length=len(returns),
        skew=skew,
        kurtosis=kurtosis,
        variance_trials=variance_trials,
        n_trials=n_trials,
    )


def _fetch_trial_sharpe_variance(conn: Connection[Any], experiment_family: str) -> Decimal:
    sql = """
SELECT (metrics ->> 'sharpe_periodic')::numeric
FROM experiment_trials
WHERE experiment_family = %(family)s
  AND metrics IS NOT NULL
  AND (metrics ->> 'sharpe_periodic') IS NOT NULL
"""
    with conn.cursor() as cur:
        cur.execute(sql, {"family": experiment_family})
        rows = cur.fetchall()
    values = [Decimal(str(row[0])) for row in rows if row[0] is not None]
    if len(values) < 2:
        raise MetricsInputError(
            "TRIAL_VARIANCE_INSUFFICIENT", "At least two recorded Sharpe estimates are required"
        )
    mean = sum(values, Decimal("0")) / Decimal(len(values))
    return sum(((v - mean) ** 2 for v in values), Decimal("0")) / Decimal(len(values) - 1)


def _moments(returns: Sequence[Decimal]) -> tuple[Decimal, Decimal]:
    _require_sample(returns)
    n = Decimal(len(returns))
    mean = sum(returns, Decimal("0")) / n
    m2 = sum(((x - mean) ** 2 for x in returns), Decimal("0")) / n
    if m2 == 0:
        raise MetricsInputError("ZERO_VARIANCE", "Moment estimates undefined for zero variance")
    m3 = sum(((x - mean) ** 3 for x in returns), Decimal("0")) / n
    m4 = sum(((x - mean) ** 4 for x in returns), Decimal("0")) / n
    skew = m3 / (m2 * m2.sqrt())
    kurtosis = m4 / (m2 * m2)
    return skew, kurtosis


def _require_sample(values: Sequence[Decimal]) -> None:
    if len(values) < 2 or any(not value.is_finite() for value in values):
        raise MetricsInputError("RETURN_SAMPLE_INVALID", "At least two finite returns are required")
