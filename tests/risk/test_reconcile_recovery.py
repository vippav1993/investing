from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from moex_agent.core.enums import KillSwitchMode, OrderSide, OrderStatus
from moex_agent.core.ports import BrokerCashView, BrokerOpenOrderView, BrokerPositionView
from moex_agent.execution.recovery import RecoveryCoordinator
from moex_agent.risk.limits import default_risk_limits
from moex_agent.risk.reconcile import ReconcileResult, ReconcileService

T0 = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def broker_cash(**kw) -> BrokerCashView:
    data = {
        "account_id": "ACC",
        "total_cash_rub": Decimal("10000"),
        "free_cash_rub": Decimal("9000"),
        "reserved_for_orders_rub": Decimal("1000"),
        "liquid_portfolio_rub": Decimal("20000"),
    }
    data.update(kw)
    return BrokerCashView(**data)


def test_reconcile_detects_external_trade_order_and_cash_differences() -> None:
    service = ReconcileService(default_risk_limits())
    clean = service.compare(
        account_id="ACC",
        internal_positions_lots={"uid-1": 10},
        broker_positions_lots={"uid-1": 10},
        ledger_cash_rub=Decimal("10000"),
        ledger_free_cash_rub=Decimal("9000"),
        broker_cash=broker_cash(),
        internal_orders=[],
        broker_orders=[],
        now=T0,
    )
    assert clean.is_clean and not clean.halt_new_required

    dirty = service.compare(
        account_id="ACC",
        internal_positions_lots={"uid-1": 10},
        broker_positions_lots={"uid-1": 10, "uid-external": 1},
        ledger_cash_rub=Decimal("10000"),
        ledger_free_cash_rub=Decimal("9000"),
        broker_cash=broker_cash(free_cash_rub=Decimal("100")),
        internal_orders=[],
        broker_orders=[
            BrokerOpenOrderView(
                account_id="ACC",
                exchange_order_id="external-order",
                instrument_uid="uid-1",
                side=OrderSide.BUY,
                status=OrderStatus.ACKED,
                qty_requested_lots=2,
                qty_filled_lots=0,
            )
        ],
        now=T0,
    )
    assert dirty.halt_new_required and not dirty.is_clean
    kinds = {f.kind for f in dirty.findings}
    assert {"EXTERNAL_TRADE", "CASH_MISMATCH", "ORDER_MISMATCH"} <= kinds
    repeat = service.compare(
        account_id="ACC",
        internal_positions_lots={"uid-1": 10},
        broker_positions_lots={"uid-1": 10, "uid-external": 1},
        ledger_cash_rub=Decimal("10000"),
        ledger_free_cash_rub=Decimal("9000"),
        broker_cash=broker_cash(free_cash_rub=Decimal("100")),
        internal_orders=[],
        broker_orders=[
            BrokerOpenOrderView(
                account_id="ACC",
                exchange_order_id="external-order",
                instrument_uid="uid-1",
                side=OrderSide.BUY,
                status=OrderStatus.ACKED,
                qty_requested_lots=2,
                qty_filled_lots=0,
            )
        ],
        now=T0 + timedelta(minutes=5),
    )
    assert {f.incident_id for f in dirty.findings} == {f.incident_id for f in repeat.findings}


class FakeBroker:
    def __init__(self, fail: bool = False, delay_steps: int = 0) -> None:
        self.fail = fail
        self.delay_steps = delay_steps
        self.clock: FakeClock | None = None

    async def fetch_positions(self, account_id: str) -> list[BrokerPositionView]:
        if self.fail:
            raise RuntimeError("token=secret-detail")
        return []

    async def fetch_cash(self, account_id: str) -> BrokerCashView:
        return broker_cash()

    async def fetch_open_orders(self, account_id: str) -> list[BrokerOpenOrderView]:
        return []


class FakeClock:
    def __init__(self) -> None:
        self.mono = 1_000_000_000

    def now(self) -> datetime:
        return T0

    def monotonic_ns(self) -> int:
        return self.mono


class AuditWriter:
    def append(self, conn, **kw) -> str:
        return "a" * 64


class Cursor:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn
        self.rowcount = 1
        self.last_sql = ""

    def __enter__(self) -> Cursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params=None) -> None:
        self.last_sql = sql
        self.conn.executed.append((sql, params))

    def fetchone(self):
        if "FROM kill_switch_state" in self.last_sql:
            return ("NORMAL", "NONE", "BOOT", T0, None, None, None, None, 1)
        return None


class FakeConn:
    def __init__(self) -> None:
        self.executed = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self) -> Cursor:
        return Cursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


def test_reconcile_persistence_halts_new_and_commits_once() -> None:
    service = ReconcileService(default_risk_limits(), audit_writer=AuditWriter())  # type: ignore[arg-type]
    result = service.compare(
        account_id="ACC",
        internal_positions_lots={},
        broker_positions_lots={"uid-external": 1},
        ledger_cash_rub=Decimal(10000),
        ledger_free_cash_rub=Decimal(9000),
        broker_cash=broker_cash(),
        internal_orders=[],
        broker_orders=[],
        now=T0,
    )
    conn = FakeConn()
    service.persist(conn, result, actor="test")  # type: ignore[arg-type]
    assert conn.commits == 1 and conn.rollbacks == 0
    sql_text = "\n".join(sql for sql, _ in conn.executed)
    assert "INSERT INTO reconcile_incidents" in sql_text
    assert "UPDATE kill_switch_state" in sql_text
    assert "TECH_RECONCILE_MISMATCH" in str(conn.executed) or "HALT_NEW" in sql_text


def test_recovery_ready_safe_wait_rto_and_kill_switch_gates() -> None:
    async def clean_assess(snapshot) -> ReconcileResult:
        return ReconcileResult(account_id="ACC", detected_at=T0, findings=())

    clock = FakeClock()
    coordinator = RecoveryCoordinator(
        FakeBroker(), clock=clock, initial_kill_switch_mode=KillSwitchMode.NORMAL
    )  # type: ignore[arg-type]
    ready = asyncio.run(coordinator.recover("ACC", clean_assess))
    assert ready.phase == "READY" and ready.can_send_new_orders and ready.rto_ms == 0

    unavailable = asyncio.run(
        RecoveryCoordinator(
            FakeBroker(fail=True),
            clock=clock,
            initial_kill_switch_mode=KillSwitchMode.NORMAL,  # type: ignore[arg-type]
        ).recover("ACC", clean_assess)
    )
    assert unavailable.phase == "SAFE_WAIT" and not unavailable.can_send_new_orders

    async def slow_assess(snapshot) -> ReconcileResult:
        clock.mono += 301 * 1_000_000_000
        return ReconcileResult(account_id="ACC", detected_at=T0, findings=())

    slow = asyncio.run(
        RecoveryCoordinator(
            FakeBroker(),
            clock=clock,
            initial_kill_switch_mode=KillSwitchMode.NORMAL,  # type: ignore[arg-type]
        ).recover("ACC", slow_assess)
    )
    assert slow.phase == "HALT_NEW" and slow.reason_code == "RTO_BUDGET_EXCEEDED"

    coordinator.note_kill_switch(KillSwitchMode.HALT_NEW)
    assert not coordinator.status.can_send_new_orders


class RecordingAuditWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def append(self, conn, event_type, **kw) -> str:  # type: ignore[no-untyped-def]
        self.events.append((str(event_type), kw))
        return "b" * 64


def test_reconcile_persist_auto_resolves_cleared_incidents_and_audits() -> None:
    writer = RecordingAuditWriter()
    service = ReconcileService(default_risk_limits(), audit_writer=writer)  # type: ignore[arg-type]
    dirty = service.compare(
        account_id="ACC",
        internal_positions_lots={},
        broker_positions_lots={"uid-external": 1},
        ledger_cash_rub=Decimal(10000),
        ledger_free_cash_rub=Decimal(9000),
        broker_cash=broker_cash(),
        internal_orders=[],
        broker_orders=[],
        now=T0,
    )
    conn = FakeConn()
    service.persist(conn, dirty, actor="test")  # type: ignore[arg-type]
    resolve_calls_dirty = [s for s, _ in conn.executed if "UPDATE reconcile_incidents" in s]
    assert len(resolve_calls_dirty) == 1
    params_dirty = next(p for s, p in conn.executed if "UPDATE reconcile_incidents" in s)
    assert len(params_dirty["ids"]) == len(dirty.findings)
    assert "NOT (incident_id = ANY(%(ids)s))" in resolve_calls_dirty[0]

    # Clean reconcile -> resolves ALL non-resolved incidents for account (no exclusion clause)
    conn_clean = FakeConn()
    clean = service.compare(
        account_id="ACC",
        internal_positions_lots={"uid-1": 5},
        broker_positions_lots={"uid-1": 5},
        ledger_cash_rub=Decimal("10000"),
        ledger_free_cash_rub=Decimal("9000"),
        broker_cash=broker_cash(),
        internal_orders=[],
        broker_orders=[],
        now=T0 + timedelta(minutes=20),
    )
    assert clean.is_clean
    service.persist(conn_clean, clean, actor="test")  # type: ignore[arg-type]
    clean_sql = "\n".join(s for s, _ in conn_clean.executed if "UPDATE reconcile_incidents" in s)
    assert "WHERE account_id = %(acc)s AND status <> 'RESOLVED'" in clean_sql
    assert "NOT (incident_id" not in clean_sql
    assert "resolved_at" in clean_sql and "resolution_note" in clean_sql
    types = [t for t, _ in writer.events]
    assert "reconcile_incidents_auto_resolved" in types and "reconcile_clean" in types
