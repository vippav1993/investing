"""Deterministic kill-switch transition policy (spec §7). Pure in-memory rules; state in DB."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from moex_agent.core.enums import KillSwitchMode, OrderTypeKind, PositionEffect
from moex_agent.core.time import UtcDatetime

TriggerClass = Literal["NONE", "TECHNICAL", "LOSS_OR_DD", "HUMAN"]

TECH_HALT_TRIGGERS = frozenset(
    {
        "TECH_STREAM_STALE",
        "TECH_MARKET_DATA_STALE",
        "TECH_ORDERS_STREAM_STALE",
        "TECH_RECONCILE_MISMATCH",
        "TECH_REJECT_STREAK",
        "TECH_LATENCY_BUDGET",
        "TECH_AUDIT_DISK_FAILURE",
        "TECH_CLOCK_NTP_JUMP",
    }
)
LOSS_TO_CANCEL_ONLY_TRIGGERS = frozenset({"RISK_DAILY_LOSS", "RISK_DD_KILL"})
LOSS_TO_HALT_NEW_TRIGGERS = frozenset({"RISK_DD_WARN"})
HUMAN_TRIGGERS = frozenset({"HUMAN_HALT_NEW", "HUMAN_CANCEL_ONLY", "HUMAN_REDUCE_ONLY"})


class KillSwitchPolicyError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class KillSwitchSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: KillSwitchMode
    trigger_class: TriggerClass
    trigger_code: str = Field(min_length=1)
    triggered_at: UtcDatetime
    cooldown_until: UtcDatetime | None = None
    last_reconcile_clean_at: UtcDatetime | None = None
    acknowledged_by: str | None = None
    state_version: int = Field(default=1, ge=1)

    @classmethod
    def initial_normal(cls, at: datetime) -> KillSwitchSnapshot:
        return cls(
            mode=KillSwitchMode.NORMAL,
            trigger_class="NONE",
            trigger_code="BOOT_NORMAL",
            triggered_at=at,
        )

    @model_validator(mode="after")
    def check_consistency(self) -> Self:
        if self.mode == KillSwitchMode.NORMAL and self.trigger_class != "NONE":
            raise ValueError("NORMAL mode requires trigger_class NONE")
        if self.mode != KillSwitchMode.NORMAL and self.trigger_class == "NONE":
            raise ValueError("Non-NORMAL mode requires explicit trigger_class")
        return self


def apply_kill_switch_trigger(
    current: KillSwitchSnapshot,
    *,
    trigger_code: str,
    occurred_at: datetime,
    tech_cooldown_minutes: int = 15,
) -> KillSwitchSnapshot:
    if tech_cooldown_minutes < 15:
        raise KillSwitchPolicyError(
            "KS_COOLDOWN_BELOW_15M", "Technical reset cooldown must be >= 15 minutes"
        )
    occurred_at_utc = occurred_at

    target_mode: KillSwitchMode
    target_class: TriggerClass
    cooldown_until: datetime | None = None
    effective_triggered_at = occurred_at_utc

    if trigger_code in TECH_HALT_TRIGGERS:
        target_mode, target_class = KillSwitchMode.HALT_NEW, "TECHNICAL"
    elif trigger_code in LOSS_TO_HALT_NEW_TRIGGERS:
        target_mode, target_class = KillSwitchMode.HALT_NEW, "LOSS_OR_DD"
    elif trigger_code in LOSS_TO_CANCEL_ONLY_TRIGGERS:
        target_mode, target_class = KillSwitchMode.CANCEL_ONLY, "LOSS_OR_DD"
    elif trigger_code in HUMAN_TRIGGERS:
        target_class = "HUMAN"
        if trigger_code == "HUMAN_HALT_NEW":
            target_mode = KillSwitchMode.HALT_NEW
        elif trigger_code == "HUMAN_CANCEL_ONLY":
            target_mode = KillSwitchMode.CANCEL_ONLY
        else:
            target_mode = KillSwitchMode.REDUCE_ONLY
    else:
        raise KillSwitchPolicyError("KS_UNKNOWN_TRIGGER", f"Unknown trigger {trigger_code}")

    if current.mode == KillSwitchMode.REDUCE_ONLY:
        return current
    if current.mode == KillSwitchMode.CANCEL_ONLY and target_mode != KillSwitchMode.REDUCE_ONLY:
        return current

    if current.mode != KillSwitchMode.NORMAL and target_class == "TECHNICAL":
        # Repeated technical triggers must not extend cooldown forever.
        effective_triggered_at = current.triggered_at
        cooldown_until = current.cooldown_until

    if target_class == "TECHNICAL" and cooldown_until is None:
        cooldown_until = effective_triggered_at + timedelta(minutes=tech_cooldown_minutes)

    return KillSwitchSnapshot(
        mode=target_mode,
        trigger_class=target_class,
        trigger_code=trigger_code,
        triggered_at=effective_triggered_at,
        cooldown_until=cooldown_until,
        last_reconcile_clean_at=current.last_reconcile_clean_at,
        state_version=current.state_version + 1,
    )


def escalate_cancel_only_to_reduce_only(
    current: KillSwitchSnapshot, *, occurred_at: datetime
) -> KillSwitchSnapshot:
    """After throttled cancels are issued/confirmed (spec §7: CANCEL_ONLY -> REDUCE_ONLY)."""
    if current.mode != KillSwitchMode.CANCEL_ONLY:
        raise KillSwitchPolicyError(
            "KS_ESCALATION_REQUIRES_CANCEL_ONLY",
            f"Cannot escalate to REDUCE_ONLY from {current.mode.value}",
        )
    return KillSwitchSnapshot(
        mode=KillSwitchMode.REDUCE_ONLY,
        trigger_class=current.trigger_class,
        trigger_code=f"{current.trigger_code}->REDUCE_ONLY",
        triggered_at=current.triggered_at,
        cooldown_until=current.cooldown_until,
        last_reconcile_clean_at=current.last_reconcile_clean_at,
        acknowledged_by=current.acknowledged_by,
        state_version=current.state_version + 1,
    )


def reset_kill_switch(
    current: KillSwitchSnapshot,
    *,
    actor: str | None,
    reconcile_clean: bool,
    reconcile_completed_at: datetime | None,
    now: datetime,
) -> KillSwitchSnapshot:
    """Persistent reset rules: restarts NEVER reset state.

    - Any LOSS_OR_DD or HUMAN trigger -> only human `actor` with reconcile_clean=True.
    - TECHNICAL HALT_NEW -> reconcile_clean=True AND monotonic/clock cooldown elapsed (>=15 min).
    """
    if current.mode == KillSwitchMode.NORMAL:
        return current
    if not reconcile_clean or reconcile_completed_at is None:
        raise KillSwitchPolicyError("KS_RESET_REQUIRES_RECONCILE", "Clean reconcile is required")
    if not actor or not actor.strip():
        raise KillSwitchPolicyError("KS_RESET_REQUIRES_ACTOR", "acknowledged_by actor is required")

    if current.trigger_class in ("LOSS_OR_DD", "HUMAN"):
        ack_by = actor
    elif current.trigger_class == "TECHNICAL":
        if current.cooldown_until is None or now < current.cooldown_until:
            raise KillSwitchPolicyError(
                "KS_RESET_COOLDOWN_ACTIVE", "Technical cooldown not elapsed"
            )
        ack_by = actor
    else:
        raise KillSwitchPolicyError("KS_RESET_INVALID_CLASS", "Invalid trigger_class on non-NORMAL")

    return KillSwitchSnapshot(
        mode=KillSwitchMode.NORMAL,
        trigger_class="NONE",
        trigger_code=f"HUMAN_RESET_BY:{ack_by}"
        if current.trigger_class != "TECHNICAL"
        else "TECH_RECONCILE_COOLDOWN_RESET",
        triggered_at=now,
        cooldown_until=None,
        last_reconcile_clean_at=reconcile_completed_at,
        acknowledged_by=ack_by,
        state_version=current.state_version + 1,
    )


def allows_new_order_in_mode(
    mode: KillSwitchMode, position_effect: PositionEffect, order_type: OrderTypeKind
) -> bool:
    if mode == KillSwitchMode.NORMAL:
        return True
    if position_effect != PositionEffect.CLOSE:
        return False
    if mode == KillSwitchMode.REDUCE_ONLY:
        return order_type == OrderTypeKind.LIMIT
    # HALT_NEW and CANCEL_ONLY allow risk-reducing exits only (limit-only conservative default).
    return order_type == OrderTypeKind.LIMIT


def allows_cancel_in_mode(mode: KillSwitchMode) -> bool:
    """Cancels are always permitted for valid modes (throttled in CANCEL_ONLY; §7)."""
    return isinstance(mode, KillSwitchMode)


def compute_max_closing_lots(position_qty_lots: int, pending_close_qty_lots: int) -> int:
    """Max risk-reducing order qty without over-closing or flipping into opposite position."""
    if position_qty_lots == 0:
        return 0
    open_lots = abs(position_qty_lots)
    pending = max(0, pending_close_qty_lots)
    remaining = open_lots - pending
    return max(0, remaining)
