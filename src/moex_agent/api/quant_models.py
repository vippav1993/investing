"""Strict request bodies for quant journal endpoints (API layer)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class QuantProposalCreateRequest(_StrictBody):
    kind: Literal[
        "param_change",
        "multiplier_change",
        "weight_change",
        "stage_change",
        "risk_limit_change",
    ]
    target_strategy_id: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=3, max_length=240)
    diff: dict[str, Any] = Field(default_factory=dict)
    rationale: str = Field(min_length=5, max_length=4000)
    risk_note: str = Field(default="", max_length=4000)
    ttl_hours: int = Field(default=18, ge=12, le=24)
    base_version_id: str | None = Field(default=None, max_length=128)
    proposed_version_id: str | None = Field(default=None, max_length=128)
    context: dict[str, Any] = Field(default_factory=dict)
    source: str = Field(default="OPERATOR_UI", pattern=r"^(OPERATOR_UI|AGENT_API)$")


class QuantProposalDecisionRequest(_StrictBody):
    proposal_id: str = Field(min_length=8, max_length=64)
    action: Literal["approve_sandbox", "send_to_shadow", "reject", "request_recalc"]
    comment: str = Field(default="", max_length=2000)


class QuantCandidateCreateRequest(_StrictBody):
    candidate_id: str = Field(min_length=2, max_length=80, pattern=r"^[A-Za-z0-9_.:-]+$")
    name_ru: str = Field(min_length=2, max_length=200)
    strategy_id: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")
    spec: dict[str, Any] = Field(default_factory=dict)
    version_id: str | None = Field(default=None, min_length=7, max_length=128)
    new_evidence: str = Field(default="", max_length=2000)


class QuantDeployConfirmRequest(_StrictBody):
    proposal_id: str = Field(min_length=8, max_length=64)
    deployed_version_id: str = Field(min_length=7, max_length=128)
    config_sha256: str = Field(min_length=64, max_length=64)
    deployment_mode: Literal["SANDBOX", "SHADOW"]
