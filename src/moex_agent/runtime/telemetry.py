"""Persisted runtime health telemetry snapshots (append-only in audit_log).

``analytics`` intentionally does NOT import ``runtime`` (isolation); the read-only
analytics service queries ``audit_log`` rows of ``HEALTH_SNAPSHOT_EVENT_TYPE``
directly via SQL and validates freshness by ``occurred_at`` vs snapshot ``as_of``.
Snapshots only confirm green health when fresh and all safety inputs agree.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.engine import Engine

from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.determinism import deterministic_uuid

HEALTH_SNAPSHOT_EVENT_TYPE = "runtime_health_snapshot"

RecoveryPhaseLiteral = Literal["BOOT", "RECONCILING", "READY", "SAFE_WAIT", "HALT_NEW"]


class RuntimeHealthSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    orderbook_consistent: bool
    monotonic_quote_age_ms: Decimal = Field(ge=0)
    recovery_coordinator_state: RecoveryPhaseLiteral
    risk_halt_ms_total: Decimal = Field(default=Decimal("0"), ge=0)
    order_path_latency_ms_p50: Decimal | None = Field(default=None, ge=0)
    order_path_latency_ms_p95: Decimal | None = Field(default=None, ge=0)
    order_path_latency_ms_p99: Decimal | None = Field(default=None, ge=0)
    duplicate_orders_total: int = Field(default=0, ge=0)
    unauthorized_orders_total: int = Field(default=0, ge=0)
    sample_count: int = Field(default=0, ge=0)
    source_service: str = Field(min_length=1, max_length=64)


async def publish_health_snapshot(
    engine: Engine,
    snapshot: RuntimeHealthSnapshot,
    *,
    occurred_at: datetime,
) -> str:
    if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
        raise ValueError("occurred_at must be timezone-aware")
    at_utc = occurred_at.astimezone(UTC)
    return await asyncio.to_thread(_publish_sync, engine, snapshot, at_utc)


def _publish_sync(engine: Engine, snapshot: RuntimeHealthSnapshot, at_utc: datetime) -> str:
    trace_id = deterministic_uuid(
        "ledger", f"health-snapshot:{snapshot.source_service}:{at_utc.isoformat()}"
    ).hex
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL synchronous_commit = on"))
        return append_audit_sqlalchemy(
            conn,
            event_type=HEALTH_SNAPSHOT_EVENT_TYPE,
            actor="runtime-telemetry",
            trace_id=trace_id,
            payload=snapshot.model_dump(mode="json"),
            occurred_at=at_utc,
        )


def latency_percentiles_ms(
    samples_ms: list[float] | tuple[float, ...],
) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """Nearest-rank style interpolated percentiles on monotonic duration samples (empty -> Nones)."""
    if not samples_ms:
        return None, None, None
    vals = sorted(samples_ms)

    def pct(p: float) -> Decimal:
        if len(vals) == 1:
            return Decimal(str(round(vals[0], 3)))
        pos = (len(vals) - 1) * p
        lo = int(pos)
        hi = min(lo + 1, len(vals) - 1)
        frac = pos - lo
        v = vals[lo] * (1.0 - frac) + vals[hi] * frac
        return Decimal(str(round(v, 3)))

    return pct(0.50), pct(0.95), pct(0.99)
