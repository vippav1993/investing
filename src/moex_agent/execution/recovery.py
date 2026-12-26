from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from moex_agent.core.enums import KillSwitchMode
from moex_agent.core.ports import (
    BrokerCashView,
    BrokerOpenOrderView,
    BrokerPort,
    BrokerPositionView,
)
from moex_agent.core.time import ClockPort
from moex_agent.risk.reconcile import ReconcileResult

RecoveryPhase = Literal["BOOT", "RECONCILING", "READY", "SAFE_WAIT", "HALT_NEW"]


class RecoveryStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    phase: RecoveryPhase
    reason_code: str
    started_mono_ns: int = Field(ge=0)
    finished_mono_ns: int = Field(ge=0)
    rto_ms: int = Field(ge=0)
    reconcile_clean: bool
    kill_switch_mode: KillSwitchMode

    @property
    def can_send_new_orders(self) -> bool:
        return (
            self.phase == "READY"
            and self.reconcile_clean
            and self.kill_switch_mode == KillSwitchMode.NORMAL
        )


class _BrokerSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    positions: list[BrokerPositionView]
    cash: BrokerCashView
    open_orders: list[BrokerOpenOrderView]


AssessFn = Callable[[_BrokerSnapshot], Awaitable[ReconcileResult]]


class RecoveryCoordinator:
    def __init__(
        self,
        broker: BrokerPort,
        *,
        clock: ClockPort,
        initial_kill_switch_mode: KillSwitchMode,
        rto_budget_seconds: int = 300,
    ) -> None:
        if rto_budget_seconds < 1:
            raise ValueError("rto_budget_seconds must be >= 1")
        self.broker = broker
        self.clock = clock
        self.kill_switch_mode = initial_kill_switch_mode
        self.rto_budget_ns = rto_budget_seconds * 1_000_000_000
        self.status = RecoveryStatus(
            phase="BOOT",
            reason_code="NOT_STARTED",
            started_mono_ns=0,
            finished_mono_ns=0,
            rto_ms=0,
            reconcile_clean=False,
            kill_switch_mode=initial_kill_switch_mode,
        )

    async def recover(self, account_id: str, assess: AssessFn) -> RecoveryStatus:
        start = self.clock.monotonic_ns()
        self.status = RecoveryStatus(
            phase="RECONCILING",
            reason_code="RECONCILE_IN_PROGRESS",
            started_mono_ns=start,
            finished_mono_ns=start,
            rto_ms=0,
            reconcile_clean=False,
            kill_switch_mode=self.kill_switch_mode,
        )
        try:
            import asyncio

            positions, cash, open_orders = await asyncio.gather(
                self.broker.fetch_positions(account_id),
                self.broker.fetch_cash(account_id),
                self.broker.fetch_open_orders(account_id),
            )
            snapshot = _BrokerSnapshot(positions=positions, cash=cash, open_orders=open_orders)
            result = await assess(snapshot)
        except Exception:
            return self._finish("SAFE_WAIT", "BROKER_API_UNAVAILABLE", reconcile_clean=False)

        if not result.is_clean:
            return self._finish("HALT_NEW", "RECONCILE_NOT_CLEAN", reconcile_clean=False)
        elapsed_ns = max(0, self.clock.monotonic_ns() - start)
        if elapsed_ns >= self.rto_budget_ns:
            return self._finish("HALT_NEW", "RTO_BUDGET_EXCEEDED", reconcile_clean=True)
        return self._finish("READY", "RECONCILE_OK", reconcile_clean=True)

    def note_kill_switch(self, mode: KillSwitchMode) -> None:
        self.kill_switch_mode = mode
        self.status = self.status.model_copy(update={"kill_switch_mode": mode})

    def _finish(
        self, phase: RecoveryPhase, reason: str, *, reconcile_clean: bool
    ) -> RecoveryStatus:
        start = self.status.started_mono_ns
        end = self.clock.monotonic_ns()
        self.status = RecoveryStatus(
            phase=phase,
            reason_code=reason,
            started_mono_ns=start,
            finished_mono_ns=end,
            rto_ms=max(0, end - start) // 1_000_000,
            reconcile_clean=reconcile_clean,
            kill_switch_mode=self.kill_switch_mode,
        )
        return self.status
