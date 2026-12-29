"""L2 human approval rules: whitelist user/chat, TTL 60 s, single use, bound to order hash (§7.1)."""

from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from psycopg import Connection
from pydantic import BaseModel, ConfigDict, Field

from moex_agent.core.audit import canonical_json_bytes
from moex_agent.core.signal import Direction
from moex_agent.core.time import UtcDatetime


class ApprovalValidationError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class ApprovalGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    nonce: UUID
    user_id: int
    chat_id: int
    order_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    signal_id: UUID
    created_at: UtcDatetime
    expires_at: UtcDatetime
    used_at: UtcDatetime | None = None


def _decimal_canonical(value: Decimal) -> str:
    return format(value.normalize(), "f")


def compute_order_approval_hash(
    *,
    instrument_uid: str,
    direction: Direction,
    qty_lots: int,
    limit_price: Decimal,
    account_id: str,
    signal_id: UUID,
) -> str:
    """SHA-256 over canonical (instrument_uid, direction, qty_lots, limit_price, account_id, signal_id)."""
    if limit_price <= 0 or qty_lots < 1 or not instrument_uid or not account_id:
        raise ValueError("Invalid components for order approval hash")
    body = canonical_json_bytes(
        {
            "account_id": account_id,
            "direction": direction.value,
            "instrument_uid": instrument_uid,
            "limit_price": _decimal_canonical(limit_price),
            "qty_lots": qty_lots,
            "signal_id": str(signal_id),
        }
    )
    return hashlib.sha256(body).hexdigest()


def validate_approval_grant(
    grant: ApprovalGrant,
    *,
    expected_user_id: int,
    expected_chat_id: int,
    expected_order_hash: str,
    now: datetime,
    max_ttl_seconds: int = 180,
) -> None:
    if grant.user_id != expected_user_id:
        raise ApprovalValidationError("TG_USER_NOT_WHITELISTED", "user_id not in whitelist")
    if grant.chat_id != expected_chat_id:
        raise ApprovalValidationError("TG_CHAT_NOT_WHITELISTED", "chat_id not in whitelist")
    if grant.used_at is not None:
        raise ApprovalValidationError("APPROVAL_ALREADY_USED", "One-time approval already consumed")
    ttl = grant.expires_at - grant.created_at
    if ttl <= timedelta(0) or ttl > timedelta(seconds=max_ttl_seconds):
        raise ApprovalValidationError(
            "APPROVAL_TTL_INVALID", "TTL exceeds allowed maximum or non-positive"
        )
    if now >= grant.expires_at:
        raise ApprovalValidationError("APPROVAL_EXPIRED", "Approval TTL expired")
    if not hmac.compare_digest(grant.order_hash, expected_order_hash):
        raise ApprovalValidationError(
            "APPROVAL_HASH_MISMATCH", "Approval bound to a different order hash"
        )


CONSUME_APPROVAL_SQL = """
UPDATE autonomy_approvals
SET used_at = %(now)s
WHERE nonce = %(nonce)s
  AND user_id = %(user_id)s
  AND chat_id = %(chat_id)s
  AND order_hash = %(order_hash)s
  AND used_at IS NULL
  AND expires_at > %(now)s
  AND (expires_at - created_at) <= interval '180 seconds'
RETURNING nonce
"""


def consume_approval_once(
    conn: Connection[Any],
    *,
    nonce: UUID,
    expected_user_id: int,
    expected_chat_id: int,
    expected_order_hash: str,
    now: datetime,
) -> bool:
    """Atomic single-use consume in PostgreSQL; returns True iff this call consumed it."""
    params = {
        "now": now,
        "nonce": nonce,
        "user_id": expected_user_id,
        "chat_id": expected_chat_id,
        "order_hash": expected_order_hash,
    }
    with conn.cursor() as cur:
        cur.execute(CONSUME_APPROVAL_SQL, params)
        row = cur.fetchone()
    return row is not None
