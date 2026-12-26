from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from google.protobuf.timestamp_pb2 import Timestamp
from psycopg import sql as pgsql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from tests.db.test_phase1_persistence import sample_order

from moex_agent.brokers.tinvest.broker_contour import (
    ensure_opening_cash_from_broker,
    make_broker_wal_guard,
)
from moex_agent.brokers.tinvest.execution import TInvestSandboxExecutionAdapter
from moex_agent.brokers.tinvest.gen import orders_pb2
from moex_agent.brokers.tinvest.transport import BrokerProtocolError
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import (
    CashEntryType,
    OrderStatus,
    SessionProfileName,
)
from moex_agent.core.messages import CashLedgerEntry
from moex_agent.core.ports import BrokerCashView, BrokerOpenOrderView, BrokerPositionView
from moex_agent.core.time import SystemClock
from moex_agent.execution.approvals_db import EngineL2ApprovalConsumer
from moex_agent.execution.ems import EmsController
from moex_agent.execution.ledger_store import PostgresLedgerStore, deterministic_cash_entry_id
from moex_agent.execution.paper_db import db_paper_order_uuid
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.risk.approvals import compute_order_approval_hash
from moex_agent.risk.kernel import InstrumentRiskSpec
from moex_agent.risk.limits import default_risk_limits
from moex_agent.runtime.paper_daemon import PaperDaemon
from moex_agent.runtime.strategy_service import StrategyEngineService

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def bc_databases(admin_db_params: dict[str, object]) -> Iterator[dict[str, str]]:
    def dsn(dbname: str, user: str, password: str) -> str:
        return (
            f"host={admin_db_params['host']} port={admin_db_params['port']} "
            f"user={user} password={password} dbname={dbname} connect_timeout=5"
        )

    suffix = uuid4().hex[:10]
    test_db = f"moex_bc_{suffix}"
    app_role = f"moex_bcapp_{suffix}"
    app_password = secrets.token_urlsafe(24)
    admin_user = str(admin_db_params["user"])
    admin_password = str(admin_db_params["password"])
    admin = psycopg.connect(
        dsn(str(admin_db_params["dbname"]), admin_user, admin_password), autocommit=True
    )
    with admin.cursor() as cur:
        cur.execute(
            pgsql.SQL(
                "CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}"
            ).format(pgsql.Identifier(app_role), pgsql.Literal(app_password))
        )
        cur.execute(pgsql.SQL("CREATE DATABASE {}").format(pgsql.Identifier(test_db)))
    admin.close()

    prev_app_user = os.environ.get("APP_DB_USER")
    prev_db_url = os.environ.get("DATABASE_URL")
    os.environ["APP_DB_USER"] = app_role
    owner_url = (
        f"postgresql+psycopg://{admin_user}:{admin_password}@"
        f"{admin_db_params['host']}:{admin_db_params['port']}/{test_db}"
    )
    app_url = (
        f"postgresql+psycopg://{app_role}:{app_password}@"
        f"{admin_db_params['host']}:{admin_db_params['port']}/{test_db}"
    )
    os.environ["DATABASE_URL"] = owner_url
    try:
        cfg = Config(str(ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(ROOT / "migrations"))
        command.upgrade(cfg, "head")
        yield {"app_sa_url": app_url, "owner_sa_url": owner_url}
    finally:
        if prev_app_user is None:
            os.environ.pop("APP_DB_USER", None)
        else:
            os.environ["APP_DB_USER"] = prev_app_user
        if prev_db_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_db_url
        admin = psycopg.connect(
            dsn(str(admin_db_params["dbname"]), admin_user, admin_password), autocommit=True
        )
        try:
            with admin.cursor() as cur:
                cur.execute(
                    pgsql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        pgsql.Identifier(test_db)
                    )
                )
                cur.execute(pgsql.SQL("DROP ROLE IF EXISTS {}").format(pgsql.Identifier(app_role)))
        finally:
            admin.close()


@pytest.fixture(scope="module")
def app_engine(bc_databases: dict[str, str]) -> Iterator[Engine]:
    e = create_engine(bc_databases["app_sa_url"])
    try:
        yield e
    finally:
        e.dispose()


@pytest.fixture(scope="module")
def owner_engine(bc_databases: dict[str, str]) -> Iterator[Engine]:
    e = create_engine(bc_databases["owner_sa_url"])
    try:
        yield e
    finally:
        e.dispose()


@pytest.fixture(autouse=True)
def clean_ks(owner_engine: Engine) -> Iterator[None]:
    def _reset() -> None:
        with owner_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE kill_switch_state SET mode='NORMAL', trigger_class='NONE',"
                    " trigger_code='TEST_RESET', cooldown_until=NULL, acknowledged_by=NULL,"
                    " state_version=state_version+1, updated_at=clock_timestamp() WHERE id=1"
                )
            )
            conn.execute(text("DELETE FROM reconcile_incidents"))

    _reset()
    yield
    _reset()


class _FakeUnaryBrokerRpc:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def unary(
        self,
        *,
        service: str,
        method: str,
        request: Any,
        response_type: type[Any],
        timeout_s: float,
    ) -> Any:
        self.calls.append(method)
        if method == "PostSandboxOrder":
            return orders_pb2.PostOrderResponse(
                order_id="SB-EX-" + uuid4().hex[:12],
                execution_report_status=orders_pb2.EXECUTION_REPORT_STATUS_NEW,
                lots_requested=request.quantity,
                order_request_id=request.order_id,
                instrument_uid=request.instrument_id,
            )
        if method == "CancelSandboxOrder":
            ts = Timestamp()
            ts.FromDatetime(datetime.now(UTC))
            return orders_pb2.CancelOrderResponse(time=ts)
        raise AssertionError(f"unexpected method {method}")


def test_wal_guard_creates_reservation_lifecycle_via_real_ems(app_engine: Engine) -> None:
    async def run() -> None:
        clock = SystemClock()
        limits = default_risk_limits()
        _l, signal, decision, sub = sample_order(clock=clock)
        acct = f"ACC-WALG-{uuid4().hex[:8]}"
        intent = sub.intent.model_copy(
            update={
                "intent_id": uuid4(),
                "idempotency_key": uuid4(),
                "account_id": acct,
                "limit_price": Decimal("276.87"),
            }
        )
        decision = decision.model_copy(
            update={"qty_lots": intent.qty_lots, "limit_price": Decimal("276.87")}
        )
        wal = PostgresWalStore(app_engine, limits=limits, clock=clock)
        await wal.save_signal_and_decision(signal, decision)

        guard = make_broker_wal_guard(
            app_engine,
            lot_sizes={intent.instrument_uid: 10},
            commission_rate=Decimal("0.0005"),
        )
        with pytest.raises(BrokerProtocolError) as err:
            guard(intent)
        assert err.value.code == "WAL_NOT_PERSISTED_BEFORE_RPC"

        l2_u, l2_c = 931001, -931001
        nonce = uuid4()
        oh = compute_order_approval_hash(
            instrument_uid=intent.instrument_uid,
            direction=signal.direction,
            qty_lots=intent.qty_lots,
            limit_price=intent.limit_price,
            account_id=acct,
            signal_id=signal.signal_id,
        )
        with app_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO autonomy_approvals (nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at)"
                    " VALUES (:n, :u, :c, :oh, :s, statement_timestamp(), statement_timestamp() + interval '60 seconds')"
                ),
                {"n": nonce, "u": l2_u, "c": l2_c, "oh": oh, "s": signal.signal_id},
            )

        # Idempotency on WAL-committed non-terminal order (before broker RPC).
        await wal.commit_intent(intent, decision)
        guard(intent)
        guard(intent)
        order_uuid = db_paper_order_uuid(intent.intent_id)
        with app_engine.connect() as conn:
            cnt_pre = conn.execute(
                text(
                    "SELECT count(*) FROM cash_reservations WHERE order_uuid = :u AND status='ACTIVE'"
                ),
                {"u": order_uuid},
            ).scalar_one()
        assert int(cnt_pre) == 1

        rpc = _FakeUnaryBrokerRpc()
        adapter = TInvestSandboxExecutionAdapter(
            rpc,
            wal_guard=guard,
            tick_for=lambda _u: Decimal("0.01"),
            session_resolver=lambda _dt: SessionProfileName.MAIN,
            clock=clock,
        )
        ems = EmsController(
            executor=adapter,
            wal_store=wal,
            approval_consumer=EngineL2ApprovalConsumer(app_engine),
            clock=clock,
            l2_identity=(l2_u, l2_c),
        )
        res = await ems.submit(
            signal=signal, decision=decision, intent=intent, approval_nonce=nonce
        )
        assert res.outcome == "EXECUTED_PATH"
        assert res.final_status == OrderStatus.ACKED
        expected_amt = (
            Decimal("276.87") * Decimal(10 * intent.qty_lots) * Decimal("1.0005")
        ).quantize(Decimal("0.000001"))
        with app_engine.connect() as conn:
            rows = conn.execute(
                text("SELECT status, amount_rub FROM cash_reservations WHERE order_uuid = :u"),
                {"u": order_uuid},
            ).all()
        assert len(rows) == 1 and rows[0][0] == "ACTIVE"
        assert Decimal(str(rows[0][1])) == expected_amt
        with app_engine.connect() as conn:
            cnt = conn.execute(
                text(
                    "SELECT count(*) FROM cash_reservations WHERE order_uuid = :u AND status='ACTIVE'"
                ),
                {"u": order_uuid},
            ).scalar_one()
        assert int(cnt) == 1

        cancel_ev = await ems.cancel(
            account_id=acct,
            order_uuid=order_uuid,
            exchange_order_id=str(res.last_event.exchange_order_id),
            current_status=OrderStatus.ACKED,
        )
        assert cancel_ev.to_status == OrderStatus.CANCELED
        with app_engine.connect() as conn:
            st = conn.execute(
                text("SELECT status FROM cash_reservations WHERE order_uuid = :u"),
                {"u": order_uuid},
            ).scalar_one()
        assert str(st) == "RELEASED"

    asyncio.run(run())


class _FakeBroker:
    def __init__(self, cash: Decimal, qty_lots: int = 0, uid: str = "u1") -> None:
        self.cash = cash
        self.qty_lots = qty_lots
        self.uid = uid

    async def fetch_positions(self, account_id: str) -> list[BrokerPositionView]:
        if self.qty_lots == 0:
            return []
        return [
            BrokerPositionView(
                account_id=account_id, instrument_uid=self.uid, qty_lots=self.qty_lots
            )
        ]

    async def fetch_cash(self, account_id: str) -> BrokerCashView:
        return BrokerCashView(
            account_id=account_id,
            total_cash_rub=self.cash,
            free_cash_rub=self.cash,
            reserved_for_orders_rub=Decimal("0"),
            liquid_portfolio_rub=self.cash,
        )

    async def fetch_open_orders(self, account_id: str) -> list[BrokerOpenOrderView]:
        return []


def test_opening_cash_sync_idempotent_and_refusals(app_engine: Engine) -> None:
    async def run() -> None:
        acct = f"ACC-OPENCASH-{uuid4().hex[:8]}"
        broker = _FakeBroker(Decimal("100000"))
        r1 = await ensure_opening_cash_from_broker(app_engine, broker, account_id=acct)
        assert r1["synced"] is True
        r2 = await ensure_opening_cash_from_broker(app_engine, broker, account_id=acct)
        assert r2["synced"] is False
        assert "already populated" in r2["reason"]
        with app_engine.connect() as conn:
            total_cash = Decimal(
                str(
                    conn.execute(
                        text("SELECT SUM(amount_rub) FROM cash_ledger WHERE account_id = :a"),
                        {"a": acct},
                    ).scalar_one()
                )
            )
            audit_cnt = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM audit_log WHERE event_type='broker_opening_cash_sync'"
                        " AND payload->>'account_id' = :a"
                    ),
                    {"a": acct},
                ).scalar_one()
            )
        assert total_cash == Decimal("100000") and audit_cnt == 1

        with pytest.raises(ValueError, match="Broker positions are non-zero"):
            await ensure_opening_cash_from_broker(
                app_engine,
                _FakeBroker(Decimal("50000"), qty_lots=3, uid="other"),
                account_id=f"ACC-OPOS-{uuid4().hex[:6]}",
            )

        acct2 = f"ACC-LCASH-{uuid4().hex[:8]}"
        ledger = PostgresLedgerStore(app_engine)
        now = datetime.now(UTC)
        await ledger.record_cash_entry(
            CashLedgerEntry(
                entry_id=deterministic_cash_entry_id(f"lcash-dep:{acct2}"),
                trace_id=deterministic_uuid("ledger", f"lcash-tr:{acct2}").hex,
                account_id=acct2,
                entry_type=CashEntryType.CASH_DEPOSIT,
                amount_rub=Decimal("100"),
                settlement_date=now.date(),
                effective_ts=now,
            )
        )
        r_skip = await ensure_opening_cash_from_broker(app_engine, broker, account_id=acct2)
        assert r_skip["synced"] is False

    asyncio.run(run())


def test_paper_daemon_extra_loops_normal_and_fail_stop(app_engine: Engine) -> None:
    async def run() -> None:
        limits = default_risk_limits()
        uid = f"uid-extra-{uuid4().hex[:8]}"
        spec = InstrumentRiskSpec(
            instrument_uid=uid, sector="tech", lot_size=1, tick=Decimal("0.01")
        )
        svc = StrategyEngineService(
            app_engine,
            account_id=f"ACC-EXTRA-{uuid4().hex[:8]}",
            instruments={uid: spec},
            limits=limits,
            start_time=datetime.now(UTC),
            initial_nav_rub=Decimal("1000000"),
            code_version="extra-loops-test-v1",
            service_id=f"extra-svc-{uuid4().hex[:8]}",
        )
        calls: list[str] = []

        async def good_loop(stop: asyncio.Event) -> None:
            while not stop.is_set():
                calls.append("tick")
                await asyncio.sleep(0.02)

        daemon = PaperDaemon(
            svc,
            health_interval_seconds=1.0,
            extra_loops=[good_loop],
            run_for_seconds=0.5,
        )
        res = await daemon.run(None, asyncio.Event())
        assert res.failed_tasks == [] and res.stopped_by == "duration_limit"
        assert len(calls) >= 2

        async def bad_loop(stop: asyncio.Event) -> None:
            await asyncio.sleep(0.05)
            raise RuntimeError("extra loop crashed")

        svc2 = StrategyEngineService(
            app_engine,
            account_id=f"ACC-EXTRA2-{uuid4().hex[:8]}",
            instruments={uid: spec},
            limits=limits,
            start_time=datetime.now(UTC),
            initial_nav_rub=Decimal("1000000"),
            code_version="extra-loops-test-v1",
            service_id=f"extra2-svc-{uuid4().hex[:8]}",
        )
        daemon2 = PaperDaemon(svc2, health_interval_seconds=1.0, extra_loops=[bad_loop])
        res2 = await asyncio.wait_for(daemon2.run(None, asyncio.Event()), timeout=10.0)
        assert res2.stopped_by == "task_failure"
        assert any("sd-extra-0" in item for item in res2.failed_tasks)

    asyncio.run(run())
