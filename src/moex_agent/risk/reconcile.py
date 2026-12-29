from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from moex_agent.core.audit_store import PostgresAuditWriter
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import KillSwitchMode, OrderSide, OrderStatus
from moex_agent.core.ports import BrokerCashView, BrokerOpenOrderView
from moex_agent.core.time import UtcDatetime
from moex_agent.risk.kill_switch import KillSwitchSnapshot, apply_kill_switch_trigger
from moex_agent.risk.limits import RiskLimits

IncidentKind = Literal[
    "POSITION_MISMATCH",
    "CASH_MISMATCH",
    "ORDER_MISMATCH",
    "EXTERNAL_TRADE",
    "MISSING_FILL",
    "SETTLEMENT_MISMATCH",
]


class ReconcileError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class InternalOrderState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    order_uuid: UUID
    account_id: str
    instrument_uid: str
    side: OrderSide
    status: OrderStatus
    exchange_order_id: str | None = None
    order_request_id: str | None = None
    qty_lots: int = Field(ge=1)
    qty_filled_lots: int = Field(ge=0)


class ReconcileFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    incident_id: UUID
    kind: IncidentKind
    severity: Literal["WARN", "CRITICAL"]
    expected: dict[str, Any]
    observed: dict[str, Any]
    trace_id: str


class ReconcileResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    account_id: str
    detected_at: UtcDatetime
    findings: tuple[ReconcileFinding, ...]

    @property
    def is_clean(self) -> bool:
        return not self.findings

    @property
    def halt_new_required(self) -> bool:
        return any(f.severity == "CRITICAL" for f in self.findings)


class ReconcileService:
    def __init__(
        self, limits: RiskLimits, *, audit_writer: PostgresAuditWriter | None = None
    ) -> None:
        self.limits = limits
        self.audit_writer = audit_writer if audit_writer is not None else PostgresAuditWriter()

    def compare(
        self,
        *,
        account_id: str,
        internal_positions_lots: Mapping[str, int],
        broker_positions_lots: Mapping[str, int],
        ledger_cash_rub: Decimal,
        ledger_free_cash_rub: Decimal,
        broker_cash: BrokerCashView,
        internal_orders: Sequence[InternalOrderState],
        broker_orders: Sequence[BrokerOpenOrderView],
        now: datetime,
        broker_orders_complete: bool = False,
    ) -> ReconcileResult:
        findings: list[ReconcileFinding] = []
        all_uids = sorted(set(internal_positions_lots) | set(broker_positions_lots))
        for uid in all_uids:
            expected_qty = internal_positions_lots.get(uid, 0)
            observed_qty = broker_positions_lots.get(uid, 0)
            difference = abs(expected_qty - observed_qty)
            if difference <= self.limits.reconcile_position_tolerance_lots:
                continue
            kind: IncidentKind = (
                "EXTERNAL_TRADE" if expected_qty == 0 and observed_qty != 0 else "POSITION_MISMATCH"
            )
            findings.append(
                self._finding(
                    kind=kind,
                    expected={"instrument_uid": uid, "qty_lots": expected_qty},
                    observed={
                        "instrument_uid": uid,
                        "qty_lots": observed_qty,
                        "difference_lots": difference,
                    },
                    now=now,
                )
            )

        cash_total_diff = abs(ledger_cash_rub - broker_cash.total_cash_rub)
        cash_free_diff = abs(ledger_free_cash_rub - broker_cash.free_cash_rub)
        if max(cash_total_diff, cash_free_diff) > self.limits.reconcile_cash_tolerance_rub:
            findings.append(
                self._finding(
                    kind="CASH_MISMATCH",
                    expected={
                        "ledger_total_cash_rub": str(ledger_cash_rub),
                        "ledger_free_cash_rub": str(ledger_free_cash_rub),
                    },
                    observed={
                        "broker_total_cash_rub": str(broker_cash.total_cash_rub),
                        "broker_free_cash_rub": str(broker_cash.free_cash_rub),
                    },
                    now=now,
                )
            )

        internal_active = [
            order
            for order in internal_orders
            if order.account_id == account_id
            and order.status
            not in (
                OrderStatus.FILLED,
                OrderStatus.CANCELED,
                OrderStatus.REJECTED,
                OrderStatus.EXPIRED,
            )
        ]
        used_internal: set[UUID] = set()
        for broker_order in broker_orders:
            if broker_order.account_id != account_id:
                continue
            match = _find_internal_order(broker_order, internal_active)
            if match is None:
                findings.append(
                    self._finding(
                        kind="ORDER_MISMATCH",
                        expected={"order_absent_in_internal_book": True},
                        observed=_broker_order_dict(broker_order),
                        now=now,
                    )
                )
                continue
            used_internal.add(match.order_uuid)
            if (
                match.instrument_uid != broker_order.instrument_uid
                or match.side != broker_order.side
                or match.qty_filled_lots != broker_order.qty_filled_lots
                or match.qty_lots != broker_order.qty_requested_lots
            ):
                findings.append(
                    self._finding(
                        kind="ORDER_MISMATCH",
                        expected=_internal_order_dict(match),
                        observed=_broker_order_dict(broker_order),
                        now=now,
                    )
                )
        if broker_orders_complete:
            for internal in internal_active:
                if internal.order_uuid not in used_internal:
                    findings.append(
                        self._finding(
                            kind="ORDER_MISMATCH",
                            expected=_internal_order_dict(internal),
                            observed={"active_order_found_at_broker": False},
                            now=now,
                        )
                    )

        return ReconcileResult(account_id=account_id, detected_at=now, findings=tuple(findings))

    def persist(
        self, conn: Connection[Any], result: ReconcileResult, *, actor: str = "reconcile-service"
    ) -> None:
        try:
            for finding in result.findings:
                with conn.cursor() as cur:
                    cur.execute(
                        """
INSERT INTO reconcile_incidents (
    incident_id, account_id, kind, severity, expected, observed,
    status, detected_at, trace_id
) VALUES (
    %(incident_id)s, %(account_id)s, %(kind)s, %(severity)s,
    %(expected)s, %(observed)s, 'OPEN', %(detected_at)s, %(trace_id)s
)
ON CONFLICT (incident_id) DO NOTHING
""",
                        {
                            "incident_id": finding.incident_id,
                            "account_id": result.account_id,
                            "kind": finding.kind,
                            "severity": finding.severity,
                            "expected": Jsonb(finding.expected),
                            "observed": Jsonb(finding.observed),
                            "detected_at": result.detected_at,
                            "trace_id": finding.trace_id,
                        },
                    )
            current_ids = [f.incident_id for f in result.findings]
            resolve_params: dict[str, Any] = {
                "now": result.detected_at,
                "acc": result.account_id,
                "actor": actor,
                "note": "auto_resolved_condition_cleared_in_current_reconcile",
                "ids": current_ids,
            }
            with conn.cursor() as cur:
                if current_ids:
                    cur.execute(
                        """
UPDATE reconcile_incidents
SET status = 'RESOLVED', resolved_at = %(now)s, resolved_by = %(actor)s,
    resolution_note = %(note)s
WHERE account_id = %(acc)s AND status <> 'RESOLVED'
  AND NOT (incident_id = ANY(%(ids)s))
""",
                        resolve_params,
                    )
                else:
                    cur.execute(
                        """
UPDATE reconcile_incidents
SET status = 'RESOLVED', resolved_at = %(now)s, resolved_by = %(actor)s,
    resolution_note = %(note)s
WHERE account_id = %(acc)s AND status <> 'RESOLVED'
""",
                        resolve_params,
                    )
                resolved_count = int(cur.rowcount)
            if resolved_count > 0:
                self.audit_writer.append(
                    conn,
                    event_type="reconcile_incidents_auto_resolved",
                    actor=actor,
                    trace_id=(
                        result.findings[0].trace_id
                        if result.findings
                        else f"reconcile-auto-res-{int(result.detected_at.timestamp())}"
                    ),
                    payload={
                        "account_id": result.account_id,
                        "resolved_count": resolved_count,
                        "still_open_incident_ids": [str(i) for i in current_ids],
                    },
                    occurred_at=result.detected_at,
                )

            with conn.cursor() as cur:
                cur.execute(
                    """
SELECT mode, trigger_class, trigger_code, triggered_at, cooldown_until,
       last_reconcile_clean_at, acknowledged_by, limits_sha256, state_version
FROM kill_switch_state WHERE id = 1 FOR UPDATE
"""
                )
                row = cur.fetchone()
            if row is None:
                raise ReconcileError("KS_SINGLETON_MISSING", "kill_switch_state id=1 missing")

            if result.halt_new_required:
                current = _snapshot_from_row(row)
                if current.mode == KillSwitchMode.NORMAL:
                    updated = apply_kill_switch_trigger(
                        current,
                        trigger_code="TECH_RECONCILE_MISMATCH",
                        occurred_at=result.detected_at,
                        tech_cooldown_minutes=self.limits.kill_switch_tech_reset_cooldown_minutes,
                    )
                    self._update_kill_switch(conn, current, updated, limits_sha256=row[7])
            elif result.is_clean:
                with conn.cursor() as cur:
                    cur.execute(
                        """
UPDATE kill_switch_state
SET last_reconcile_clean_at = %(now)s, state_version = state_version + 1, updated_at = %(now)s
WHERE id = 1
""",
                        {"now": result.detected_at},
                    )

            trace_id = (
                result.findings[0].trace_id
                if result.findings
                else f"reconcile-clean-{int(result.detected_at.timestamp())}"
            )
            self.audit_writer.append(
                conn,
                event_type="reconcile_halt_new"
                if result.halt_new_required
                else ("reconcile_clean" if result.is_clean else "reconcile_warning"),
                actor=actor,
                trace_id=trace_id,
                payload={
                    "account_id": result.account_id,
                    "incident_ids": [str(f.incident_id) for f in result.findings],
                    "is_clean": result.is_clean,
                    "halt_new_required": result.halt_new_required,
                },
                occurred_at=result.detected_at,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    @staticmethod
    def _update_kill_switch(
        conn: Connection[Any],
        old: KillSwitchSnapshot,
        new: KillSwitchSnapshot,
        *,
        limits_sha256: str | None,
    ) -> None:
        with conn.cursor() as cur:
            cur.execute(
                """
UPDATE kill_switch_state
SET mode = %(mode)s, trigger_class = %(trigger_class)s, trigger_code = %(trigger_code)s,
    triggered_at = %(triggered_at)s, cooldown_until = %(cooldown_until)s,
    acknowledged_by = %(acknowledged_by)s, state_version = %(new_version)s, updated_at = %(now)s
WHERE id = 1 AND state_version = %(old_version)s
""",
                {
                    "mode": new.mode.value,
                    "trigger_class": new.trigger_class,
                    "trigger_code": new.trigger_code,
                    "triggered_at": new.triggered_at,
                    "cooldown_until": new.cooldown_until,
                    "acknowledged_by": new.acknowledged_by,
                    "new_version": new.state_version,
                    "now": new.triggered_at,
                    "old_version": old.state_version,
                },
            )
            if cur.rowcount != 1:
                raise ReconcileError(
                    "KS_OPTIMISTIC_LOCK_CONFLICT", "Concurrent kill-switch update detected"
                )
            cur.execute(
                """
INSERT INTO kill_switch_events (
    kill_event_id, mode, previous_mode, reason_code, trigger_class,
    triggered_at, cooldown_until, acknowledged_by, limits_sha256, trace_id
) VALUES (
    %(event_id)s, %(mode)s, %(previous_mode)s, %(reason)s, %(trigger_class)s,
    %(triggered_at)s, %(cooldown_until)s, %(acknowledged_by)s, %(limits_sha256)s, %(trace_id)s
)
""",
                {
                    "event_id": deterministic_uuid(
                        "incident", f"ks:{new.state_version}:{new.trigger_code}"
                    ),
                    "mode": new.mode.value,
                    "previous_mode": old.mode.value,
                    "reason": new.trigger_code,
                    "trigger_class": new.trigger_class,
                    "triggered_at": new.triggered_at,
                    "cooldown_until": new.cooldown_until,
                    "acknowledged_by": new.acknowledged_by,
                    "limits_sha256": limits_sha256,
                    "trace_id": f"ks-{new.state_version}",
                },
            )

    @staticmethod
    def _finding(
        *, kind: IncidentKind, expected: dict[str, Any], observed: dict[str, Any], now: datetime
    ) -> ReconcileFinding:
        identity = repr((kind, sorted(expected.items()), sorted(observed.items())))
        incident_id = deterministic_uuid("incident", identity)
        return ReconcileFinding(
            incident_id=incident_id,
            kind=kind,
            severity="CRITICAL",
            expected=expected,
            observed=observed,
            trace_id=f"reconcile-{str(incident_id).replace('-', '')[:24]}",
        )


def _snapshot_from_row(row: Sequence[Any]) -> KillSwitchSnapshot:
    return KillSwitchSnapshot.model_validate(
        {
            "mode": row[0],
            "trigger_class": row[1],
            "trigger_code": row[2],
            "triggered_at": _to_utc(row[3]),
            "cooldown_until": _to_utc(row[4]) if row[4] is not None else None,
            "last_reconcile_clean_at": _to_utc(row[5]) if row[5] is not None else None,
            "acknowledged_by": row[6],
            "state_version": row[8],
        }
    )


def _find_internal_order(
    broker_order: BrokerOpenOrderView, internal: Sequence[InternalOrderState]
) -> InternalOrderState | None:
    for order in internal:
        if (
            broker_order.order_request_id
            and order.order_request_id == broker_order.order_request_id
        ):
            return order
        if (
            broker_order.exchange_order_id
            and order.exchange_order_id == broker_order.exchange_order_id
        ):
            return order
    return None


def _broker_order_dict(order: BrokerOpenOrderView) -> dict[str, Any]:
    return {
        "exchange_order_id": order.exchange_order_id,
        "order_request_id": order.order_request_id,
        "instrument_uid": order.instrument_uid,
        "side": order.side.value,
        "status": order.status.value,
        "qty_requested_lots": order.qty_requested_lots,
        "qty_filled_lots": order.qty_filled_lots,
    }


def _internal_order_dict(order: InternalOrderState) -> dict[str, Any]:
    return {
        "order_uuid": str(order.order_uuid),
        "exchange_order_id": order.exchange_order_id,
        "order_request_id": order.order_request_id,
        "instrument_uid": order.instrument_uid,
        "side": order.side.value,
        "status": order.status.value,
        "qty_requested_lots": order.qty_lots,
        "qty_filled_lots": order.qty_filled_lots,
    }


def _to_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Database timestamp must be timezone-aware")
    return value.astimezone(UTC)
