"""Pure statistical primitives for quant analytics (no DB, no NaN/Infinity outputs).

Import-linter: analytics imports only stdlib and analytics/core.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from statistics import NormalDist
from typing import Any, Literal

ZERO = Decimal("0")
EULER_MASCHERONI = Decimal("0.57721566490153286060651209008240243104215933593992")


def finite_float(value: Decimal | float | int | None, digits: int = 6) -> float | None:
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f):
        return None
    rounded = round(f, digits)
    return 0.0 if rounded == 0 else rounded


def money_str(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.01")), "f")


def quantile_sorted(sorted_vals: Sequence[Decimal], q: Decimal) -> Decimal:
    if not sorted_vals:
        raise ValueError("quantile of empty sequence")
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (Decimal(len(sorted_vals) - 1)) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - Decimal(lo)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def quantile_floats(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(float(v) for v in values if math.isfinite(float(v)))
    if not s:
        return None
    pos = (len(s) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    frac = pos - lo
    out = s[lo] + (s[hi] - s[lo]) * frac
    return round(out, 6) if math.isfinite(out) else None


def maturity_badge(n: int) -> dict[str, Any]:
    n_clean = max(0, int(n))
    if n_clean == 0:
        return {
            "code": "NO_DATA",
            "label_ru": "Нет данных",
            "tone": "neutral",
            "n": n_clean,
        }
    if n_clean < 30:
        return {
            "code": "NOISE",
            "label_ru": "Шум, не выводы",
            "tone": "neutral",
            "n": n_clean,
        }
    if n_clean < 100:
        return {
            "code": "PRELIMINARY",
            "label_ru": "Предварительно",
            "tone": "warn",
            "n": n_clean,
        }
    if n_clean < 200:
        return {
            "code": "MODERATE",
            "label_ru": "Умеренная выборка",
            "tone": "info",
            "n": n_clean,
        }
    return {
        "code": "SUFFICIENT",
        "label_ru": "Достаточная выборка",
        "tone": "ok",
        "n": n_clean,
    }


def wilson_interval(
    successes: int, n: int, confidence: float = 0.95
) -> tuple[float | None, float | None]:
    if n <= 0:
        return (None, None)
    k = min(max(int(successes), 0), int(n))
    z = NormalDist().inv_cdf(0.5 + confidence / 2.0)
    t = float(n)
    phat = k / t
    z2 = z * z
    denom = 1.0 + z2 / t
    center = (phat + z2 / (2.0 * t)) / denom
    half = (z / denom) * math.sqrt(max(0.0, phat * (1.0 - phat) / t + z2 / (4.0 * t * t)))
    lo = max(0.0, center - half)
    hi = min(1.0, center + half)
    return (round(lo, 4), round(hi, 4))


class _SplitMix64:
    """Deterministic PRNG (no global RNG state, reproducible across Python versions)."""

    _MASK = (1 << 64) - 1

    def __init__(self, seed: int) -> None:
        self._state = seed & self._MASK

    def next_u64(self) -> int:
        self._state = (self._state + 0x9E3779B97F4A7C15) & self._MASK
        z = self._state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & self._MASK
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & self._MASK
        return (z ^ (z >> 31)) & self._MASK

    def randbelow(self, bound: int) -> int:
        if bound <= 1:
            return 0
        return self.next_u64() % bound


def _statistic(
    values: Sequence[Decimal], kind: Literal["mean", "pf"]
) -> tuple[Decimal | None, bool]:
    if not values:
        return (None, False)
    if kind == "mean":
        return (sum(values, ZERO) / Decimal(len(values)), False)
    wins = sum((v for v in values if v > 0), ZERO)
    losses = -sum((v for v in values if v < 0), ZERO)
    if losses == 0:
        return (None, wins > 0)
    return (wins / losses, False)


def block_bootstrap(
    by_day: Mapping[str, Sequence[Decimal]],
    *,
    statistic: Literal["mean", "pf"] = "mean",
    iterations: int = 2000,
    seed: int = 20261230,
    confidence: float = 0.95,
) -> dict[str, Any]:
    clean_days = sorted(k for k, vals in by_day.items() if len(vals) > 0)
    flat: list[Decimal] = []
    for d in clean_days:
        flat.extend(by_day[d])
    point, point_inf = _statistic(flat, statistic)
    days_n = len(clean_days)
    if days_n < 2 or iterations < 10:
        return {
            "point": finite_float(point),
            "point_infinite": point_inf,
            "ci_low": None,
            "ci_high": None,
            "covers_zero": None,
            "days": days_n,
            "iterations": 0,
            "infinite_resample_share": None,
            "note": "Блочный бутстрэп требует минимум 2 торговых дня и >=10 итераций",
        }
    rng = _SplitMix64(seed + (0 if statistic == "mean" else 7919))
    samples: list[Decimal] = []
    infinite_hits = 0
    alpha = Decimal(str((1.0 - confidence) / 2.0))
    for _ in range(iterations):
        draw: list[Decimal] = []
        for _j in range(days_n):
            draw.extend(by_day[clean_days[rng.randbelow(days_n)]])
        est, is_inf = _statistic(draw, statistic)
        if is_inf or est is None:
            infinite_hits += 1
        elif est.is_finite():
            samples.append(est)
    samples.sort()
    if len(samples) < max(10, iterations // 10):
        return {
            "point": finite_float(point),
            "point_infinite": point_inf,
            "ci_low": None,
            "ci_high": None,
            "covers_zero": None,
            "days": days_n,
            "iterations": iterations,
            "infinite_resample_share": finite_float(Decimal(infinite_hits) / Decimal(iterations)),
            "note": "Слишком мало конечных повторов бутстрэпа для устойчивого интервала",
        }
    lo_d = quantile_sorted(samples, alpha)
    hi_d = quantile_sorted(samples, Decimal("1") - alpha)
    lo_f = finite_float(lo_d)
    hi_f = finite_float(hi_d)
    covers = (lo_d <= 0 <= hi_d) if not point_inf else None
    return {
        "point": finite_float(point),
        "point_infinite": point_inf,
        "ci_low": lo_f,
        "ci_high": hi_f,
        "covers_zero": covers,
        "days": days_n,
        "iterations": iterations,
        "infinite_resample_share": finite_float(Decimal(infinite_hits) / Decimal(iterations)),
        "note": None,
    }


def bootstrap_prob_less(
    sample_a_by_day: Mapping[str, Sequence[Decimal]],
    sample_b_by_day: Mapping[str, Sequence[Decimal]],
    *,
    iterations: int = 2000,
    seed: int = 77123,
) -> float | None:
    """P(mean(A) < mean(B)) via independent day-block bootstrap resampling."""
    days_a = sorted(k for k, v in sample_a_by_day.items() if v)
    days_b = sorted(k for k, v in sample_b_by_day.items() if v)
    if not days_a or not days_b or iterations < 10:
        return None
    rng = _SplitMix64(seed)
    hits = 0
    for _ in range(iterations):
        da: list[Decimal] = []
        db: list[Decimal] = []
        for _i in range(len(days_a)):
            da.extend(sample_a_by_day[days_a[rng.randbelow(len(days_a))]])
        for _j in range(len(days_b)):
            db.extend(sample_b_by_day[days_b[rng.randbelow(len(days_b))]])
        if sum(da, ZERO) / Decimal(len(da)) < sum(db, ZERO) / Decimal(len(db)):
            hits += 1
    return round(hits / iterations, 4)


def _sharpe_and_moments(returns: Sequence[Decimal]) -> tuple[Decimal, Decimal, Decimal] | None:
    n = len(returns)
    if n < 2:
        return None
    dn = Decimal(n)
    mean = sum(returns, ZERO) / dn
    var = sum(((x - mean) ** 2 for x in returns), ZERO) / Decimal(n - 1)
    if var <= 0:
        return None
    sr = mean / var.sqrt()
    m2 = sum(((x - mean) ** 2 for x in returns), ZERO) / dn
    if m2 <= 0:
        return None
    m3 = sum(((x - mean) ** 3 for x in returns), ZERO) / dn
    m4 = sum(((x - mean) ** 4 for x in returns), ZERO) / dn
    skew = m3 / (m2 * m2.sqrt())
    kurt = m4 / (m2 * m2)
    return (sr, skew, kurt)


def _psr_value(
    sr_hat: Decimal, benchmark_sr: Decimal, t: int, skew: Decimal, kurt: Decimal
) -> float | None:
    if t < 2 or kurt < 1:
        return None
    dt = Decimal(t)
    var_term = (
        Decimal("1") - skew * sr_hat + ((kurt - Decimal("1")) / Decimal("4")) * sr_hat * sr_hat
    )
    if var_term <= 0:
        return None
    se = (var_term / (dt - Decimal("1"))).sqrt()
    if se <= 0:
        return None
    z = float((sr_hat - benchmark_sr) / se)
    if not math.isfinite(z):
        return None
    p = NormalDist().cdf(z)
    if not (0.0 < p < 1.0):
        return None
    return round(p, 6)


def expected_max_sharpe(variance_trials: Decimal, n_trials: int) -> Decimal:
    if variance_trials <= 0 or n_trials <= 1:
        return ZERO
    nd = NormalDist()
    n_f = float(n_trials)
    gamma = float(EULER_MASCHERONI)
    z_factor = (1.0 - gamma) * nd.inv_cdf(1.0 - 1.0 / n_f) + gamma * nd.inv_cdf(
        1.0 - 1.0 / (n_f * math.e)
    )
    return variance_trials.sqrt() * Decimal(str(z_factor))


def sharpe_psr_dsr(
    returns: Sequence[Decimal],
    *,
    n_trials: int = 1,
    trial_sharpe_variance: Decimal | None = None,
    benchmark_sr: Decimal = Decimal("0"),
) -> dict[str, Any]:
    clean = [r for r in returns if r is not None and r.is_finite()]
    n = len(clean)
    stats = _sharpe_and_moments(clean)
    if stats is None:
        return {
            "n": n,
            "sharpe": None,
            "psr": None,
            "dsr": None,
            "expected_max_sr": None,
            "n_trials": max(0, int(n_trials)),
            "note": "Sharpe не определён: нужно >=2 значений доходности с ненулевой дисперсией",
        }
    sr, skew, kurt = stats
    psr = _psr_value(sr, benchmark_sr, n, skew, kurt)
    exp_max = expected_max_sharpe(
        trial_sharpe_variance if trial_sharpe_variance is not None else ZERO, n_trials
    )
    dsr = _psr_value(sr, exp_max, n, skew, kurt)
    note: str | None = None
    if trial_sharpe_variance is None or trial_sharpe_variance <= 0 or n_trials <= 1:
        note = (
            "Пока менее 2 различающихся по Sharpe испытаний семейства в experiment_trials — "
            "ожидаемый максимум Sharpe случайного перебора = 0; при накоплении испытаний DSR "
            "автоматически применяет поправку на множественные проверки."
        )
    return {
        "n": n,
        "sharpe": finite_float(sr, 6),
        "psr": psr,
        "dsr": dsr,
        "expected_max_sr": finite_float(exp_max, 6),
        "n_trials": max(0, int(n_trials)),
        "note": note,
    }


def pearson(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> float | None:
    n = min(len(xs), len(ys))
    if n < 2:
        return None
    a = xs[:n]
    b = ys[:n]
    dn = Decimal(n)
    ma = sum(a, ZERO) / dn
    mb = sum(b, ZERO) / dn
    cov = sum(((x - ma) * (y - mb) for x, y in zip(a, b, strict=True)), ZERO)
    va = sum(((x - ma) ** 2 for x in a), ZERO)
    vb = sum(((y - mb) ** 2 for y in b), ZERO)
    if va <= 0 or vb <= 0:
        return None
    r = cov / (va * vb).sqrt()
    if r < Decimal("-1"):
        r = Decimal("-1")
    if r > Decimal("1"):
        r = Decimal("1")
    return finite_float(r, 4)


def covariance_matrix(vectors: Sequence[Sequence[Decimal]]) -> list[list[Decimal]] | None:
    k = len(vectors)
    if k == 0:
        return None
    n = min(len(v) for v in vectors)
    if n < 2:
        return None
    means = [sum(v[:n], ZERO) / Decimal(n) for v in vectors]
    cov: list[list[Decimal]] = []
    for i in range(k):
        row: list[Decimal] = []
        for j in range(k):
            s = sum(
                ((vectors[i][t] - means[i]) * (vectors[j][t] - means[j]) for t in range(n)),
                ZERO,
            )
            row.append(s / Decimal(n - 1))
        cov.append(row)
    return cov


def component_risk_shares(
    cov: Sequence[Sequence[Decimal]], weights: Sequence[Decimal]
) -> list[float] | None:
    """w_i * (Sigma w)_i / (w' Sigma w); shares sum to 1 (compare directly with target W_i)."""
    k = len(weights)
    if k == 0 or len(cov) != k or any(len(r) != k for r in cov):
        return None
    sigma_w = [sum((cov[i][j] * weights[j] for j in range(k)), ZERO) for i in range(k)]
    port_var = sum((weights[i] * sigma_w[i] for i in range(k)), ZERO)
    if port_var <= 0:
        return None
    shares = [(weights[i] * sigma_w[i]) / port_var for i in range(k)]
    out = [finite_float(s, 4) for s in shares]
    if any(v is None for v in out):
        return None
    return [v for v in out if v is not None]
