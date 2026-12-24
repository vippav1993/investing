from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from moex_agent.strategies.registry import (
    StrategyRecord,
    StrategyStatus,
    apply_quant_gate_result,
    promote_to_feature_flag,
    register_hypothesis,
    strategy_may_emit_for_execution,
)

T0 = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)


def test_strategy_lifecycle_rejected_by_quant_gate_stays_l1_paper() -> None:
    r = register_hypothesis(
        strategy_id="mom_vol_baseline_v1",
        code_version="deadbeef123",
        hypothesis_statement="Cross-sectional momentum with volatility filter beats MCFTR OOS net of costs",
        fixed_at_utc=T0,
    )
    assert r.status is StrategyStatus.UNVALIDATED
    assert strategy_may_emit_for_execution(r) is False
    with pytest.raises(ValueError, match="ADMITTED"):
        promote_to_feature_flag(r, enable=True)

    rejected = apply_quant_gate_result(
        r, verdict="REJECTED", evidence_ref="reports/phase1_validation.md"
    )
    assert rejected.status is StrategyStatus.REJECTED_BY_QUANT_GATE
    assert rejected.feature_flag_enabled is False
    assert strategy_may_emit_for_execution(rejected) is False
    with pytest.raises(ValueError):
        promote_to_feature_flag(rejected, enable=True)
    # Turning OFF feature flag is always allowed (risk-tightening direction).
    assert promote_to_feature_flag(rejected, enable=False).feature_flag_enabled is False


def test_strategy_admitted_then_explicit_flag_enables() -> None:
    r = register_hypothesis(
        strategy_id="mom_vol_baseline_v1",
        code_version="deadbeef123",
        hypothesis_statement="Cross-sectional momentum with volatility filter beats MCFTR OOS net of costs",
        fixed_at_utc=T0,
    )
    admitted = apply_quant_gate_result(
        r, verdict="ADMITTED", evidence_ref="reports/validation.json"
    )
    assert admitted.status is StrategyStatus.ADMITTED
    assert admitted.feature_flag_enabled is False
    enabled = promote_to_feature_flag(admitted, enable=True)
    assert strategy_may_emit_for_execution(enabled) is True
    disabled = promote_to_feature_flag(enabled, enable=False)
    assert strategy_may_emit_for_execution(disabled) is False


def test_hypothesis_min_length_and_admitted_requires_evidence() -> None:
    with pytest.raises(ValidationError):
        register_hypothesis(
            strategy_id="s",
            code_version="abcdef1",
            hypothesis_statement="too short",
            fixed_at_utc=T0,
        )
    with pytest.raises(ValidationError, match="gate_evidence_ref"):
        StrategyRecord(
            strategy_id="s",
            code_version="abcdef1",
            hypothesis_statement="A sufficiently long hypothesis statement",
            hypothesis_fixed_at=T0,
            status=StrategyStatus.ADMITTED,
        )
    with pytest.raises(ValidationError):
        StrategyRecord(
            strategy_id="s",
            code_version="abcdef1",
            hypothesis_statement="A sufficiently long hypothesis statement",
            hypothesis_fixed_at=T0,
            status=StrategyStatus.REJECTED_BY_QUANT_GATE,
            feature_flag_enabled=True,
        )
