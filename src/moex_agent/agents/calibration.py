"""Calibration metrics for agent/ML probabilities (pure functions, deterministic)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ReliabilityBin:
    lower: float
    upper: float
    count: int
    mean_predicted: float | None
    empirical_frequency: float | None


def _validate_probs_outcomes(probabilities: Sequence[float], outcomes: Sequence[int]) -> None:
    if not probabilities or len(probabilities) != len(outcomes):
        raise ValueError("probabilities and outcomes must be non-empty and equal length")
    for p in probabilities:
        if not math.isfinite(p) or p < 0.0 or p > 1.0:
            raise ValueError(f"Probability out of [0,1]: {p}")
    for y in outcomes:
        if y not in (0, 1):
            raise ValueError(f"Outcome must be 0 or 1: {y}")


def brier_score(probabilities: Sequence[float], outcomes: Sequence[int]) -> float:
    _validate_probs_outcomes(probabilities, outcomes)
    total = 0.0
    for p, y in zip(probabilities, outcomes, strict=True):
        diff = p - y
        total += diff * diff
    return total / len(probabilities)


def reliability_curve(
    probabilities: Sequence[float], outcomes: Sequence[int], *, bins: int = 10
) -> list[ReliabilityBin]:
    _validate_probs_outcomes(probabilities, outcomes)
    if bins < 1 or bins > 100:
        raise ValueError("bins must be in [1, 100]")
    result: list[ReliabilityBin] = []
    for i in range(bins):
        lo = i / bins
        hi = (i + 1) / bins
        is_last = i == bins - 1
        pairs = [
            (p, y)
            for p, y in zip(probabilities, outcomes, strict=True)
            if (lo <= p <= hi if is_last else lo <= p < hi)
        ]
        if not pairs:
            result.append(ReliabilityBin(lo, hi, 0, None, None))
            continue
        mean_p = sum(p for p, _ in pairs) / len(pairs)
        freq = sum(y for _, y in pairs) / len(pairs)
        result.append(ReliabilityBin(lo, hi, len(pairs), mean_p, freq))
    return result


def population_stability_index(
    expected_share: Sequence[float], actual_share: Sequence[float], *, eps: float = 1e-6
) -> float:
    if not expected_share or len(expected_share) != len(actual_share) or len(expected_share) < 2:
        raise ValueError("Distributions must be non-empty and have equal length >= 2")
    if any(x < 0 for x in expected_share) or any(y < 0 for y in actual_share):
        raise ValueError("Distribution shares must be non-negative")
    sum_e = sum(expected_share)
    sum_a = sum(actual_share)
    if sum_e <= 0 or sum_a <= 0:
        raise ValueError("Distribution sums must be positive")

    psi = 0.0
    for e_raw, a_raw in zip(expected_share, actual_share, strict=True):
        e = max(eps, e_raw / sum_e)
        a = max(eps, a_raw / sum_a)
        psi += (a - e) * math.log(a / e)
    return psi
