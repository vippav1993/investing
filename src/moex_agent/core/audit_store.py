from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb
from sqlalchemy import text as sa_text
from sqlalchemy.engine import Connection as SAConnection

from moex_agent.core.audit import GENESIS_PREV_HASH, compute_entry_hash

AUDIT_ADVISORY_LOCK_ID = 918273645


def json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


class PostgresAuditWriter:
    def append(
        self,
        conn: Connection[Any],
        *,
        event_type: str,
        actor: str,
        trace_id: str,
        payload: Mapping[str, Any],
        occurred_at: datetime,
    ) -> str:
        safe_payload = json_safe(dict(payload))
        if not isinstance(safe_payload, dict):
            raise ValueError("Audit payload must be an object")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(%(lock_id)s)", {"lock_id": AUDIT_ADVISORY_LOCK_ID}
            )
            cur.execute(
                "SELECT prev_hash, entry_hash FROM audit_log ORDER BY audit_seq DESC LIMIT 1"
            )
            previous = cur.fetchone()
        prev_hash = str(previous[1]) if previous is not None else GENESIS_PREV_HASH
        occurred_iso = occurred_at.isoformat()
        entry_hash = compute_entry_hash(
            prev_hash=prev_hash,
            occurred_at_iso=occurred_iso,
            event_type=event_type,
            actor=actor,
            trace_id=trace_id,
            payload=safe_payload,
        )
        with conn.cursor() as cur:
            cur.execute(
                """
INSERT INTO audit_log (
    event_id, occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash
) VALUES (
    %(event_id)s, %(occurred_at)s, %(actor)s, %(event_type)s,
    %(trace_id)s, %(payload)s, %(prev_hash)s, %(entry_hash)s
)
""",
                {
                    "event_id": uuid4(),
                    "occurred_at": occurred_at,
                    "actor": actor,
                    "event_type": event_type,
                    "trace_id": trace_id,
                    "payload": Jsonb(safe_payload),
                    "prev_hash": prev_hash,
                    "entry_hash": entry_hash,
                },
            )
        return entry_hash


def append_audit_sqlalchemy(
    conn: SAConnection,
    *,
    event_type: str,
    actor: str,
    trace_id: str,
    payload: Mapping[str, Any],
    occurred_at: datetime,
) -> str:
    import json

    safe_payload = json_safe(dict(payload))
    if not isinstance(safe_payload, dict):
        raise ValueError("Audit payload must be an object")
    conn.execute(
        sa_text("SELECT pg_advisory_xact_lock(:lock_id)"),
        {"lock_id": AUDIT_ADVISORY_LOCK_ID},
    )
    previous = conn.execute(
        sa_text("SELECT entry_hash FROM audit_log ORDER BY audit_seq DESC LIMIT 1")
    ).fetchone()
    prev_hash = str(previous[0]) if previous is not None else GENESIS_PREV_HASH
    entry_hash = compute_entry_hash(
        prev_hash=prev_hash,
        occurred_at_iso=occurred_at.isoformat(),
        event_type=event_type,
        actor=actor,
        trace_id=trace_id,
        payload=safe_payload,
    )
    conn.execute(
        sa_text(
            """
INSERT INTO audit_log (
    event_id, occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash
) VALUES (
    :event_id, :occurred_at, :actor, :event_type,
    :trace_id, CAST(:payload AS jsonb), :prev_hash, :entry_hash
)
"""
        ),
        {
            "event_id": uuid4(),
            "occurred_at": occurred_at,
            "actor": actor,
            "event_type": event_type,
            "trace_id": trace_id,
            "payload": json.dumps(safe_payload, ensure_ascii=False, sort_keys=True),
            "prev_hash": prev_hash,
            "entry_hash": entry_hash,
        },
    )
    return entry_hash
