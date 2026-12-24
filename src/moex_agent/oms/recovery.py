from __future__ import annotations

from datetime import datetime
from typing import Literal

from moex_agent.core.enums import OrderStatus
from moex_agent.oms.state_machine import is_terminal

StartupRecoveryAction = Literal[
    "ALREADY_TERMINAL_NOOP",
    "EXPIRE_NO_CATCHUP",
    "RECONCILE_BEFORE_ANY_SEND",
    "RECONCILE_OPEN_BROKER_ORDER",
]


def classify_startup_recovery(
    status: OrderStatus, *, signal_valid_until: datetime, now: datetime
) -> StartupRecoveryAction:
    """Anti-catch-up and safe restart decision (spec §6, §8 RPO/RTO).

    - Unsent intent past signal TTL -> EXPIRED + alert (no catch-up after restart/reconnect).
    - Unsent intent still in TTL -> no blind send; full broker reconcile + fresh risk check first.
    - Anything that may exist at the broker (SENT / SUBMISSION_UNKNOWN / REPLACING / active ACKed) ->
      full reconcile against broker state, streams and operations cursor before any action.
    """
    if is_terminal(status):
        return "ALREADY_TERMINAL_NOOP"
    unsent_local = status in (
        OrderStatus.CREATED,
        OrderStatus.RISK_APPROVED,
        OrderStatus.WAL_WRITTEN,
    )
    if unsent_local:
        if now >= signal_valid_until:
            return "EXPIRE_NO_CATCHUP"
        return "RECONCILE_BEFORE_ANY_SEND"
    return "RECONCILE_OPEN_BROKER_ORDER"
