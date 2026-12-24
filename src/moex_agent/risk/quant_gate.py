from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from psycopg import Connection
from pydantic import BaseModel, ConfigDict

from moex_agent.risk.limits import QuantGateThresholds

# Counts EVERY real launch of the family (grid, failed, manual, LLM) — never filters on status.
N_TRIALS_SQL = "SELECT count(*) FROM experiment_trials WHERE experiment_family = %(family)s"


class QuantGateInputError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class QuantGateEvaluation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    verdict: Literal["ADMITTED", "REJECTED"]
    rule_codes: list[str]
    oos_is_ratio: Decimal | None


def fetch_n_trials(conn: Connection[Any], experiment_family: str) -> int:
    """Read n_trials strictly from experiment_trials (manual n_trials argument does not exist)."""
    if not experiment_family or not experiment_family.strip():
        raise ValueError("experiment_family must be non-empty")
    with conn.cursor() as cur:
        cur.execute(N_TRIALS_SQL, {"family": experiment_family})
        row = cur.fetchone()
    if row is None:
        raise QuantGateInputError(
            "N_TRIALS_QUERY_EMPTY", "COUNT(*) query unexpectedly returned no row"
        )
    return int(row[0])


def evaluate_quant_gate_metrics(
    *,
    is_sharpe: Decimal,
    oos_sharpe: Decimal,
    psr: Decimal,
    dsr: Decimal,
    thresholds: QuantGateThresholds,
) -> QuantGateEvaluation:
    """Threshold comparison part of §4 (PSR/DSR estimation itself is computed from returns in Phase 1).

    PSR and DSR must be probabilities strictly in (0, 1). If IS Sharpe <= 0 -> REJECTED without division.
    """
    if not (Decimal("0") < psr < Decimal("1")) or not (Decimal("0") < dsr < Decimal("1")):
        raise QuantGateInputError(
            "PSR_DSR_NOT_PROBABILITY", "PSR and DSR must be probabilities in (0, 1)"
        )

    if is_sharpe <= Decimal("0"):
        return QuantGateEvaluation(
            verdict="REJECTED",
            rule_codes=["IS_SHARPE_NOT_POSITIVE"],
            oos_is_ratio=None,
        )

    ratio = oos_sharpe / is_sharpe
    failed: list[str] = []
    if oos_sharpe < thresholds.oos_sharpe_min:
        failed.append("OOS_SHARPE_BELOW_MIN")
    if ratio < thresholds.oos_is_ratio_min:
        failed.append("OOS_IS_RATIO_BELOW_MIN")
    if psr < thresholds.psr_min:
        failed.append("PSR_BELOW_MIN")
    if dsr < thresholds.dsr_min:
        failed.append("DSR_BELOW_MIN")

    if failed:
        return QuantGateEvaluation(verdict="REJECTED", rule_codes=failed, oos_is_ratio=ratio)
    return QuantGateEvaluation(verdict="ADMITTED", rule_codes=[], oos_is_ratio=ratio)
