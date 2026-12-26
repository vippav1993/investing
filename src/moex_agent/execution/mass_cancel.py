"""CANCEL_ONLY mass cancellation with quota token-bucket and confirmed REDUCE_ONLY transition.

Safety:
- Token bucket rate derives from verified broker OrdersService quota with headroom (limits.quotas).
  Refill uses monotonic clock only (backwards time deltas are clamped to zero).
- Orders never transition to REDUCE_ONLY while any non-terminal order remains or any
  `SUBMISSION_UNKNOWN` order is unresolved (no blind assumption that an unknown order was cancelled).
  Only when all non-terminal orders are confirmed cancelled (or terminal FILLED/CANCELED/etc. and
  zero unresolved submission outcomes) does report allow REDUCE_ONLY.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from moex_agent.core.enums import KillSwitchMode, OrderStatus
from moex_agent.core.messages import OrderEvent
from moex_agent.core.ports import ExecutionPort
from moex_agent.core.time import ClockPort
from moex_agent.oms.state_machine import is_terminal
from moex_agent.risk.limits import RiskLimits


class MassCancelError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class TokenBucket:
    """Monotonic token bucket: deterministic refill, no negative refill on clock jumps."""

    def __init__(self, *, rate_per_minute: Decimal, burst: int) -> None:
        if rate_per_minute <= 0 or burst <= 0:
            raise MassCancelError("TOKEN_BUCKET_CONFIG_INVALID")
        self.rate_per_second = Decimal(rate_per_minute) / Decimal("60")
        self.capacity = Decimal(burst)
        self.tokens = Decimal(burst)
        self.last_mono_ns: int | None = None
        self.total_tokens_acquired = 0

    def _refill(self, now_mono_ns: int) -> None:
        if self.last_mono_ns is None:
            self.last_mono_ns = now_mono_ns
            return
        delta_ns = max(0, now_mono_ns - self.last_mono_ns)
        self.last_mono_ns = max(self.last_mono_ns, now_mono_ns)
        added = Decimal(delta_ns) / Decimal(1_000_000_000) * self.rate_per_second
        self.tokens = min(self.capacity, self.tokens + added)

    def try_acquire(self, now_mono_ns: int, amount: int = 1) -> bool:
        if amount < 1:
            raise ValueError("amount must be >= 1")
        self._refill(now_mono_ns)
        req = Decimal(amount)
        if self.tokens >= req:
            self.tokens -= req
            self.total_tokens_acquired += amount
            return True
        return False

    def deficit_seconds(self, amount: int = 1) -> float:
        missing = Decimal(amount) - self.tokens
        if missing <= 0:
            return 0.0
        return float(missing / self.rate_per_second)


class OrderToCancel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    order_uuid: UUID
    exchange_order_id: str | None = None
    status: OrderStatus


class MassCancelReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    account_id: str
    rounds_completed: int = Field(ge=0)
    cancel_attempts: int = Field(ge=0)
    final_statuses: dict[str, str]
    remaining_non_terminal_count: int = Field(ge=0)
    unresolved_submission_unknown_count: int = Field(ge=0)
    filled_during_cancel_count: int = Field(ge=0)
    can_transition_to_reduce_only: bool
    target_kill_switch_mode: KillSwitchMode
    reason_code: str


class MassCancelCoordinator:
    def __init__(
        self,
        *,
        limits: RiskLimits,
        clock: ClockPort,
        executor: ExecutionPort | None = None,
        cancel_fn: Callable[[str, UUID, str], Awaitable[OrderEvent]] | None = None,
        status_confirm_fn: Callable[[str, UUID], Awaitable[OrderStatus | None]] | None = None,
        max_rounds: int = 8,
        on_event: Callable[[OrderEvent], Awaitable[None]] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if executor is None and cancel_fn is None:
            raise MassCancelError("CANCEL_TRANSPORT_MISSING", "executor or cancel_fn required")
        if max_rounds < 1:
            raise MassCancelError("MAX_ROUNDS_INVALID")
        self.limits = limits
        self.clock = clock
        self.executor = executor
        self.cancel_fn = cancel_fn
        self.status_confirm_fn = status_confirm_fn
        self.max_rounds = max_rounds
        self.on_event = on_event
        self.sleep_fn = sleep_fn
        # Headroom already applied in limits.quotas (verified 70/min). Keep burst small (<= 10)
        # to avoid burst spikes above per-second pacing.
        per_min = Decimal(limits.quotas.max_orders_service_unary_per_minute)
        self.bucket = TokenBucket(
            rate_per_minute=per_min, burst=min(10, max(1, int(per_min) // 10))
        )

    async def _send_cancel(self, account_id: str, order_uuid: UUID, exchange_id: str) -> OrderEvent:
        if self.cancel_fn is not None:
            return await self.cancel_fn(account_id, order_uuid, exchange_id)
        if self.executor is None:
            raise MassCancelError("CANCEL_TRANSPORT_MISSING")
        return await self.executor.cancel_order(
            account_id=account_id, order_uuid=order_uuid, exchange_order_id=exchange_id
        )

    async def run_cancel_only(
        self, *, account_id: str, active_orders: Sequence[OrderToCancel]
    ) -> MassCancelReport:
        statuses: dict[UUID, OrderStatus] = {o.order_uuid: o.status for o in active_orders}
        exchange_ids: dict[UUID, str | None] = {
            o.order_uuid: o.exchange_order_id for o in active_orders
        }
        attempts = 0
        rounds_done = 0

        for round_idx in range(1, self.max_rounds + 1):
            rounds_done = round_idx
            pending_ids = [
                oid
                for oid, st in statuses.items()
                if not is_terminal(st) and st != OrderStatus.SUBMISSION_UNKNOWN
            ]
            # SUBMISSION_UNKNOWN orders are NOT blindly cancelled (their request may or may not
            # exist at broker) — they require confirm via status_confirm_fn first.
            for oid in list(statuses.keys()):
                st = statuses[oid]
                if st != OrderStatus.SUBMISSION_UNKNOWN:
                    continue
                resolved = await self._confirm_status(account_id, oid)
                if resolved is not None and resolved != OrderStatus.SUBMISSION_UNKNOWN:
                    statuses[oid] = resolved

            pending_ids = [oid for oid, st in statuses.items() if not is_terminal(st)]
            if not pending_ids:
                break

            made_progress = False
            for oid in pending_ids:
                st = statuses[oid]
                if st == OrderStatus.SUBMISSION_UNKNOWN:
                    continue  # needs explicit broker state resolution before cancel by exchange ID
                ex_id = exchange_ids.get(oid)
                if not ex_id:
                    resolved = await self._confirm_status(account_id, oid)
                    if resolved is not None:
                        statuses[oid] = resolved
                    continue

                while not self.bucket.try_acquire(self.clock.monotonic_ns(), 1):
                    deficit = self.bucket.deficit_seconds(1)
                    if deficit <= 0:
                        break
                    await self.sleep_fn(min(deficit, 0.05))
                attempts += 1
                try:
                    ev = await self._send_cancel(account_id, oid, ex_id)
                    if self.on_event is not None:
                        await self.on_event(ev)
                    new_st = ev.to_status
                    if new_st != OrderStatus.CANCELED:
                        # Re-read authoritative status after ambiguous response.
                        confirmed = await self._confirm_status(account_id, oid)
                        new_st = confirmed if confirmed is not None else st
                    statuses[oid] = new_st
                    if new_st != st:
                        made_progress = True
                except Exception:
                    confirmed = await self._confirm_status(account_id, oid)
                    if confirmed is not None and confirmed != st:
                        statuses[oid] = confirmed
                        made_progress = True
            if not made_progress:
                # Avoid tight API storm loop when broker rejects/times out repeatedly.
                await self.sleep_fn(0.05)

        # Final authoritative confirmation sweep before deciding REDUCE_ONLY.
        for oid in list(statuses.keys()):
            confirmed = await self._confirm_status(account_id, oid)
            if confirmed is not None:
                statuses[oid] = confirmed

        final_map = {str(k): v.value for k, v in statuses.items()}
        remaining_non_term = sum(1 for st in statuses.values() if not is_terminal(st))
        unresolved_unknown = sum(
            1 for st in statuses.values() if st == OrderStatus.SUBMISSION_UNKNOWN
        )
        filled_during = sum(1 for st in statuses.values() if st == OrderStatus.FILLED)

        if unresolved_unknown > 0:
            reason = "SUBMISSION_UNKNOWN_UNRESOLVED"
        elif remaining_non_term > 0:
            reason = "ACTIVE_ORDERS_REMAIN"
        else:
            reason = "ALL_ACTIVE_CANCELLED_CONFIRMED"

        can_reduce = remaining_non_term == 0 and unresolved_unknown == 0
        target_mode = KillSwitchMode.REDUCE_ONLY if can_reduce else KillSwitchMode.CANCEL_ONLY
        return MassCancelReport(
            account_id=account_id,
            rounds_completed=rounds_done,
            cancel_attempts=attempts,
            final_statuses=final_map,
            remaining_non_terminal_count=remaining_non_term,
            unresolved_submission_unknown_count=unresolved_unknown,
            filled_during_cancel_count=filled_during,
            can_transition_to_reduce_only=can_reduce,
            target_kill_switch_mode=target_mode,
            reason_code=reason,
        )

    async def _confirm_status(self, account_id: str, order_uuid: UUID) -> OrderStatus | None:
        if self.status_confirm_fn is None:
            return None
        try:
            return await self.status_confirm_fn(account_id, order_uuid)
        except Exception:
            return None
