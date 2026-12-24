"""Programmatic gate for LLM outputs before a Signal is allowed out of the agent boundary.

This package cannot import OrderIntent, OMS, execution, risk or broker clients (enforced by import-linter).
Passing this guard yields ONLY a validated `Signal`, which must still pass deterministic Risk Kernel
and L1/L2 autonomy rules downstream. `LLM_AGENT` NEVER creates an order intent by itself.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from moex_agent.agents.security import SecurityGuardError, check_evidence_refs
from moex_agent.core.enums import AutonomyLevel
from moex_agent.core.signal import Direction, Signal, SignalSource

LLM_MAX_TTL = timedelta(minutes=30)


class LlmProposalRejectedError(ValueError):
    def __init__(self, rule_codes: list[str]) -> None:
        self.rule_codes = sorted(set(rule_codes))
        super().__init__(f"LLM proposal rejected: {self.rule_codes}")


@dataclass(frozen=True, slots=True)
class LlmValidationContext:
    trusted_now: datetime
    autonomy: AutonomyLevel
    allowed_instruments: Mapping[str, tuple[str, str]]  # instrument_uid -> (ticker, class_code)
    documents_ingested_at: Mapping[str, datetime]
    expected_strategy_id: str
    llm_signals_last_hour: int = 0
    llm_portfolio_risk_share_after: Decimal = Decimal("0")
    max_signals_per_hour: int = 6
    max_portfolio_risk_share: Decimal = Decimal("0.25")
    max_clock_skew_seconds: int = 30
    max_past_generated_age_seconds: int = 120
    allowed_code_versions: frozenset[str] = field(default_factory=frozenset)


def assert_llm_backtest_allowed(
    *, knowledge_cutoff: date | None, backtest_start_date: date
) -> None:
    """Spec §5: unknown cutoff -> LLM backtest forbidden; window strictly after knowledge_cutoff."""
    if knowledge_cutoff is None:
        raise LlmProposalRejectedError(["LLM_CUTOFF_UNKNOWN_BACKTEST_FORBIDDEN"])
    if backtest_start_date <= knowledge_cutoff:
        raise LlmProposalRejectedError(["LLM_BACKTEST_START_NOT_AFTER_CUTOFF"])


def validate_llm_proposal(
    raw_llm_output: Mapping[str, Any], context: LlmValidationContext
) -> Signal:
    if context.trusted_now.tzinfo is None or context.trusted_now.utcoffset() is None:
        raise LlmProposalRejectedError(["TRUSTED_NOW_NAIVE"])

    try:
        signal = Signal.model_validate(dict(raw_llm_output))
    except ValidationError as exc:
        raise LlmProposalRejectedError(["SCHEMA_INVALID"]) from exc

    errors: list[str] = []
    if signal.source != SignalSource.LLM_AGENT:
        # Prevent injection from forging source=QUANT_RULE to bypass LLM caps or get 24h TTL.
        errors.append("SOURCE_NOT_LLM_AGENT")
    if signal.strategy_id != context.expected_strategy_id or not signal.strategy_id.startswith(
        "llm_"
    ):
        errors.append("STRATEGY_ID_MISMATCH")
    if context.allowed_code_versions and signal.code_version not in context.allowed_code_versions:
        errors.append("MODEL_VERSION_NOT_ALLOWED")

    expected_pair = context.allowed_instruments.get(signal.instrument_uid)
    if expected_pair is None:
        errors.append("INSTRUMENT_NOT_IN_WHITELIST")
    elif expected_pair != (signal.ticker, signal.class_code):
        errors.append("TICKER_CLASS_CODE_MISMATCH")

    if signal.direction == Direction.SHORT:
        errors.append("LLM_SHORT_FORBIDDEN")
    if context.autonomy == AutonomyLevel.L3:
        errors.append("LLM_L3_FORBIDDEN")
    if context.llm_signals_last_hour >= context.max_signals_per_hour:
        errors.append("LLM_RATE_LIMIT_EXCEEDED")
    if context.llm_portfolio_risk_share_after > context.max_portfolio_risk_share:
        errors.append("LLM_RISK_SHARE_EXCEEDED")

    if signal.valid_until <= context.trusted_now:
        errors.append("SIGNAL_EXPIRED")
    if signal.generated_at > context.trusted_now + timedelta(
        seconds=context.max_clock_skew_seconds
    ):
        errors.append("GENERATED_AT_IN_FUTURE")
    if context.trusted_now - signal.generated_at > timedelta(
        seconds=context.max_past_generated_age_seconds
    ):
        errors.append("GENERATED_AT_TOO_OLD")
    if signal.valid_until - context.trusted_now > LLM_MAX_TTL:
        errors.append("LLM_REMAINING_TTL_FROM_NOW_EXCEEDED")

    try:
        check_evidence_refs(
            evidence_refs=signal.evidence_refs,
            documents_ingested_at=context.documents_ingested_at,
            signal_generated_at=signal.generated_at,
        )
    except SecurityGuardError as exc:
        errors.append(exc.code)

    if errors:
        raise LlmProposalRejectedError(errors)
    return signal
