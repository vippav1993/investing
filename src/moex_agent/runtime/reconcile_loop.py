"""Periodic reconciliation service against ``BrokerPort`` persisting via risk.ReconcileService.

Safety rules:
- Positions, cash and open orders are read from PostgreSQL ledgers/orders; broker state comes from
  read-only ``BrokerPort``. Ledger tables are NEVER overwritten to match broker.
- Uses existing ``risk.reconcile.ReconcileService.compare`` and ``.persist`` (idempotent incident
  IDs, optimistic kill-switch transition to HALT_NEW with ``TECH_RECONCILE_MISMATCH`` and
  ``kill_switch_events`` row on CRITICAL findings, ``last_reconcile_clean_at`` update on clean runs,
  audit event per run).
- If broker read calls fail (network/API down), reconciliation does NOT report clean, does NOT touch
  ``last_reconcile_clean_at`` and raises ``PeriodicReconcileError('BROKER_UNAVAILABLE_RECONCILE_SKIPPED')``
  after recording an append-only audit event (service can enter SAFE_WAIT via RecoveryCoordinator).
- ``persist`` commits the shared DB connection internally; ``run_forever``/loop never overlaps runs.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from decimal import Decimal
from typing import Any

import psycopg
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.engine import Engine

from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.enums import OrderSide, OrderStatus
from moex_agent.core.ports import BrokerPort
from moex_agent.core.time import ClockPort, SystemClock, ensure_utc
from moex_agent.oms.wal import WAL_SYNCHRONOUS_COMMIT_SQL
from moex_agent.risk.limits import RiskLimits
from moex_agent.risk.reconcile import (
    InternalOrderState,
    ReconcileResult,
    ReconcileService,
)


class PeriodicReconcileError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class ReconcileLoopStats(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runs_completed: int = Field(ge=0)
    clean_runs: int = Field(ge=0)
    incident_runs: int = Field(ge=0)
    broker_unavailable_skips: int = Field(ge=0)
    last_run_at: str | None = None


class PeriodicReconcileRunner:
    def __init__(
        self,
        engine: Engine,
        *,
        broker: BrokerPort,
        account_id: str,
        limits: RiskLimits,
        clock: ClockPort | None = None,
        interval_seconds: float | None = None,
    ) -> None:
        if not account_id.strip():
            raise ValueError("account_id must be non-empty")
        self.engine = engine
        self.broker = broker
        self.account_id = account_id
        self.limits = limits
        self.clock = clock if clock is not None else SystemClock()
        self.interval_seconds = (
            float(interval_seconds)
            if interval_seconds is not None
            else float(limits.reconcile_interval_minutes) * 60.0
        )
        if self.interval_seconds <= 0:
            raise ValueError("interval_seconds must be > 0")
        self._core = ReconcileService(limits)
        self.stats = ReconcileLoopStats(
            runs_completed=0, clean_runs=0, incident_runs=0, broker_unavailable_skips=0
        )

    async def reconcile_once(self) -> ReconcileResult:
        try:
            b_positions, b_cash, b_orders = await asyncio.gather(
                self.broker.fetch_positions(self.account_id),
                self.broker.fetch_cash(self.account_id),
                self.broker.fetch_open_orders(self.account_id),
            )
        except Exception as exc:
            await asyncio.to_thread(self._record_broker_unavailable, type(exc).__name__)
            self.stats.broker_unavailable_skips += 1
            raise PeriodicReconcileError(
                "BROKER_UNAVAILABLE_RECONCILE_SKIPPED",
                "broker read RPC failed; reconcile not confirmed clean",
            ) from exc

        now = ensure_utc(self.clock.now())
        internal = await asyncio.to_thread(self._load_internal_state)

        result = self._core.compare(
            account_id=self.account_id,
            internal_positions_lots=internal["positions"],
            broker_positions_lots={
                p.instrument_uid: p.qty_lots for p in b_positions if p.qty_lots != 0
            },
            ledger_cash_rub=internal["cash_total"],
            ledger_free_cash_rub=internal["cash_free"],
            broker_cash=b_cash,
            internal_orders=internal["orders"],
            broker_orders=list(b_orders),
            now=now,
            broker_orders_complete=True,
        )
        await asyncio.to_thread(self._persist_result, result)
        self.stats.runs_completed += 1
        if result.is_clean:
            self.stats.clean_runs += 1
        else:
            self.stats.incident_runs += 1
        return result

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            with suppress(PeriodicReconcileError):
                await self.reconcile_once()
            with suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.interval_seconds)

    def _load_internal_state(self) -> dict[str, Any]:
        with self.engine.connect() as conn:
            pos_rows = conn.execute(
                text(
                    "SELECT instrument_uid, COALESCE(SUM(qty_lots_delta), 0)::bigint"
                    " FROM position_ledger WHERE account_id = :acc"
                    " GROUP BY instrument_uid"
                ),
                {"acc": self.account_id},
            ).fetchall()
            positions = {str(r[0]): int(r[1]) for r in pos_rows if int(r[1]) != 0}
            cash_total = Decimal(
                str(
                    conn.execute(
                        text(
                            "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger WHERE account_id = :acc"
                        ),
                        {"acc": self.account_id},
                    ).scalar_one()
                )
            )
            reserved = Decimal(
                str(
                    conn.execute(
                        text(
                            "SELECT COALESCE(SUM(cr.amount_rub), 0) FROM cash_reservations cr"
                            " JOIN orders o ON o.order_uuid = cr.order_uuid"
                            " WHERE cr.account_id = :acc AND cr.status = 'ACTIVE'"
                            " AND o.status NOT IN ('FILLED', 'CANCELED', 'REJECTED', 'EXPIRED')"
                        ),
                        {"acc": self.account_id},
                    ).scalar_one()
                )
            )
            order_rows = conn.execute(
                text(
                    "SELECT order_uuid, account_id, instrument_uid, side, status,"
                    " current_exchange_order_id, qty_lots, filled_qty_lots"
                    " FROM orders WHERE account_id = :acc"
                ),
                {"acc": self.account_id},
            ).fetchall()
        orders = [
            InternalOrderState(
                order_uuid=r[0],
                account_id=str(r[1]),
                instrument_uid=str(r[2]),
                side=OrderSide(str(r[3])),
                status=OrderStatus(str(r[4])),
                exchange_order_id=str(r[5]) if r[5] is not None else None,
                order_request_id=None,
                qty_lots=int(r[6]),
                qty_filled_lots=int(r[7]),
            )
            for r in order_rows
        ]
        return {
            "positions": positions,
            "cash_total": cash_total,
            "cash_free": cash_total - reserved,
            "orders": orders,
        }

    def _persist_result(self, result: ReconcileResult) -> None:
        raw = self.engine.raw_connection()
        try:
            driver_conn = raw.driver_connection
            if not isinstance(driver_conn, psycopg.Connection):
                raise PeriodicReconcileError(
                    "DRIVER_CONNECTION_UNEXPECTED", "expected psycopg driver connection"
                )
            if not driver_conn.autocommit:
                driver_conn.execute("SET LOCAL synchronous_commit = on")
            self._core.persist(driver_conn, result, actor="periodic-reconcile")
        finally:
            raw.close()

    def _record_broker_unavailable(self, error_type: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
            append_audit_sqlalchemy(
                conn,
                event_type="reconcile_broker_unavailable",
                actor="periodic-reconcile",
                trace_id=f"rec-unavail-{self.account_id}"[:64],
                payload={
                    "account_id": self.account_id,
                    "broker_error_type": error_type,
                    "last_reconcile_clean_at_untouched": True,
                },
                occurred_at=ensure_utc(self.clock.now()),
            )
