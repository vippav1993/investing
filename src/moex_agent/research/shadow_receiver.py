"""Trusted shadow signal receiver (`ShadowSignalReceiver`) — outside `agents`.

Accepts a `Signal` produced by the agent graph (`validate_llm_proposal`) and runs REAL `RiskKernel`
pre-trade evaluation against a caller-supplied portfolio/instrument/quote context built from trusted
DB/broker state (never from LLM JSON). Forces `autonomy = L1` (`L1` is signals-only in `RiskDecision`
validation AND DB trigger — `approved=True` is forbidden), double-checks `approved is False` and
`qty_lots == 0`, persists ONLY `signals` + `risk_decisions` through `PostgresWalStore.save_signal_and_decision`
(so downstream outcome engine can score hypothetical outcomes with `was_executed = False`), and NEVER
calls `commit_intent` / EMS / broker execution.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.engine import Engine

from moex_agent.core.enums import AutonomyLevel
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.risk.kernel import PreTradeContext, RiskKernel


class ShadowReceiverError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ShadowReceipt:
    signal_id: str
    decision_id: str
    approved: bool
    autonomy: str
    qty_lots: int
    rule_codes: list[str]
    shadow_only: bool = True


class ShadowSignalReceiver:
    def __init__(
        self,
        *,
        engine: Engine,
        kernel: RiskKernel,
        wal_store: PostgresWalStore,
    ) -> None:
        self.engine = engine
        self.kernel = kernel
        self.wal_store = wal_store

    async def accept_for_shadow(
        self,
        signal: Signal,
        context: PreTradeContext,
        *,
        allowed_instrument_uids: frozenset[str] | None = None,
    ) -> ShadowReceipt:
        if signal.source != SignalSource.LLM_AGENT:
            raise ShadowReceiverError("SHADOW_SOURCE_NOT_LLM_AGENT")
        if not signal.strategy_id.startswith("llm_"):
            raise ShadowReceiverError("SHADOW_STRATEGY_ID_NOT_LLM_PREFIX")
        if signal.direction == Direction.SHORT:
            raise ShadowReceiverError("SHADOW_SHORT_FORBIDDEN")
        if (
            allowed_instrument_uids is not None
            and signal.instrument_uid not in allowed_instrument_uids
        ):
            raise ShadowReceiverError("SHADOW_INSTRUMENT_NOT_WHITELISTED")

        forced_ctx = context.model_copy(update={"autonomy": AutonomyLevel.L1})
        decision = self.kernel.check_pre_trade(signal, forced_ctx)
        if decision.approved or decision.autonomy != AutonomyLevel.L1:
            raise ShadowReceiverError("SHADOW_RECEIVER_REFUSED_NON_L1_OR_APPROVED")
        if decision.qty_lots != 0:
            raise ShadowReceiverError("SHADOW_RECEIVER_NONZERO_QTY_FORBIDDEN")

        await self.wal_store.save_signal_and_decision(signal, decision)
        return ShadowReceipt(
            signal_id=str(signal.signal_id),
            decision_id=str(decision.decision_id),
            approved=False,
            autonomy=decision.autonomy.value,
            qty_lots=decision.qty_lots,
            rule_codes=list(decision.rule_codes),
        )
