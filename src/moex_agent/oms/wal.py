from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from moex_agent.core.audit import canonical_sha256
from moex_agent.core.enums import OrderStatus
from moex_agent.core.messages import OrderIntent
from moex_agent.core.time import UtcDatetime

# Run inside the SAME PostgreSQL transaction as the order_intents INSERT, before COMMIT and before send.
WAL_SYNCHRONOUS_COMMIT_SQL = "SET LOCAL synchronous_commit = on"


class WalOrderStateError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def build_wal_record(
    intent: OrderIntent, *, risk_decision_id: UUID, limits_sha256: str, now: datetime
) -> dict[str, Any]:
    """Deterministic parameter mapping for transactional outbox + order_intents WAL insert."""
    if not limits_sha256 or len(limits_sha256) != 64:
        raise WalOrderStateError("WAL_LIMITS_HASH_INVALID", "limits_sha256 must be 64 hex chars")
    ts: UtcDatetime = now  # type-check aware UTC consistency with model fields
    payload_hash = canonical_sha256(
        {
            "intent_id": str(intent.intent_id),
            "idempotency_key": str(intent.idempotency_key),
            "signal_id": str(intent.signal_id),
            "account_id": intent.account_id,
            "instrument_uid": intent.instrument_uid,
            "side": intent.side.value,
            "position_effect": intent.position_effect.value,
            "qty_lots": intent.qty_lots,
            "limit_price": format(intent.limit_price, "f"),
            "created_at": intent.created_at.isoformat(),
        }
    )
    return {
        "intent_id": intent.intent_id,
        "idempotency_key": intent.idempotency_key,
        "risk_decision_id": risk_decision_id,
        "limits_sha256": limits_sha256,
        "account_id": intent.account_id,
        "instrument_uid": intent.instrument_uid,
        "qty_lots": intent.qty_lots,
        "limit_price": intent.limit_price,
        "wal_committed_at": ts,
        "payload_sha256": payload_hash,
    }


def assert_wal_written_before_network_send(status: OrderStatus) -> None:
    """Broker network call is forbidden until the WAL transaction is committed."""
    if status != OrderStatus.WAL_WRITTEN:
        raise WalOrderStateError(
            "WAL_NOT_COMMITTED",
            f"Cannot send to broker from status {status.value}; need WAL_WRITTEN",
        )
