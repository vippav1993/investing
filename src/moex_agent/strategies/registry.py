from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from moex_agent.core.time import UtcDatetime


class StrategyStatus(str, Enum):
    UNVALIDATED = "UNVALIDATED"
    L1_SIGNAL_ONLY = "L1_SIGNAL_ONLY"
    REJECTED_BY_QUANT_GATE = "REJECTED_BY_QUANT_GATE"
    ADMITTED = "ADMITTED"


class StrategyRecord(BaseModel):
    """Strategy lifecycle: hypothesis fixed before parameter sweeps; no silent retro-fitting."""

    model_config = ConfigDict(extra="forbid")

    strategy_id: str = Field(min_length=1, max_length=64)
    code_version: str = Field(min_length=7)
    hypothesis_statement: str = Field(min_length=20)
    hypothesis_fixed_at: UtcDatetime
    status: StrategyStatus = StrategyStatus.UNVALIDATED
    feature_flag_enabled: bool = False
    gate_evidence_ref: str | None = None

    @model_validator(mode="after")
    def check_admission_consistency(self) -> Self:
        if self.status == StrategyStatus.ADMITTED and not self.gate_evidence_ref:
            raise ValueError("ADMITTED strategy requires gate_evidence_ref")
        if self.status == StrategyStatus.REJECTED_BY_QUANT_GATE and self.feature_flag_enabled:
            raise ValueError("REJECTED_BY_QUANT_GATE strategy must have feature_flag_enabled=False")
        return self


def register_hypothesis(
    *,
    strategy_id: str,
    code_version: str,
    hypothesis_statement: str,
    fixed_at_utc: datetime,
) -> StrategyRecord:
    return StrategyRecord(
        strategy_id=strategy_id,
        code_version=code_version,
        hypothesis_statement=hypothesis_statement,
        hypothesis_fixed_at=fixed_at_utc,
        status=StrategyStatus.UNVALIDATED,
        feature_flag_enabled=False,
    )


def apply_quant_gate_result(
    record: StrategyRecord,
    *,
    verdict: Literal["ADMITTED", "REJECTED"],
    evidence_ref: str,
) -> StrategyRecord:
    if verdict == "REJECTED":
        return record.model_copy(
            update={
                "status": StrategyStatus.REJECTED_BY_QUANT_GATE,
                "feature_flag_enabled": False,
                "gate_evidence_ref": evidence_ref,
            }
        )
    return record.model_copy(
        update={
            "status": StrategyStatus.ADMITTED,
            "feature_flag_enabled": False,
            "gate_evidence_ref": evidence_ref,
        }
    )


def promote_to_feature_flag(record: StrategyRecord, *, enable: bool) -> StrategyRecord:
    """Enabling a strategy feature flag is allowed ONLY when ADMITTED (§4, §10)."""
    if enable and record.status != StrategyStatus.ADMITTED:
        raise ValueError("Cannot enable strategy feature flag before ADMITTED quant gate verdict")
    return record.model_copy(update={"feature_flag_enabled": enable})


def strategy_may_emit_for_execution(record: StrategyRecord) -> bool:
    return record.status == StrategyStatus.ADMITTED and record.feature_flag_enabled
