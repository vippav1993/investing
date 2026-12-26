from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

GENESIS_PREV_HASH = "0" * 64


class AuditChainError(ValueError):
    """Raised when an audit hash chain link or payload hash is broken."""


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    raise TypeError(f"Unsupported audit payload type: {type(value).__name__}")


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_json_default,
    ).encode("utf-8")


def canonical_sha256(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def compute_entry_hash(
    *,
    prev_hash: str,
    occurred_at_iso: str,
    event_type: str,
    actor: str,
    trace_id: str,
    payload: Mapping[str, Any],
) -> str:
    occurred = datetime.fromisoformat(occurred_at_iso)
    if occurred.tzinfo is None or occurred.utcoffset() is None:
        raise ValueError("occurred_at_iso must be timezone-aware")
    canonical_time = occurred.astimezone(UTC).isoformat()
    body = canonical_json_bytes(
        {
            "prev_hash": prev_hash,
            "occurred_at": canonical_time,
            "event_type": event_type,
            "actor": actor,
            "trace_id": trace_id,
            "payload": dict(payload),
        }
    )
    return hashlib.sha256(body).hexdigest()


def verify_audit_chain(
    rows: Iterable[Mapping[str, Any]], *, start_prev_hash: str = GENESIS_PREV_HASH
) -> None:
    expected_prev = start_prev_hash
    for idx, row in enumerate(rows):
        prev_hash = str(row["prev_hash"])
        if prev_hash != expected_prev:
            raise AuditChainError(f"Row {idx} prev_hash mismatch: chain link broken")
        expected_hash = compute_entry_hash(
            prev_hash=prev_hash,
            occurred_at_iso=str(row["occurred_at_iso"]),
            event_type=str(row["event_type"]),
            actor=str(row["actor"]),
            trace_id=str(row["trace_id"]),
            payload=dict(row["payload"]),
        )
        if str(row["entry_hash"]) != expected_hash:
            raise AuditChainError(f"Row {idx} entry_hash mismatch: payload or hash tampered")
        expected_prev = expected_hash
