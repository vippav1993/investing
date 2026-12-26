from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import errors
from psycopg import sql as pgsql
from pydantic import SecretStr
from sqlalchemy import create_engine, text

from moex_agent.core.audit import verify_audit_chain
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import (
    AssetType,
    AutonomyLevel,
    KillSwitchMode,
    OrderSide,
    OrderStatus,
)
from moex_agent.core.messages import (
    FillEvent,
    OrderEvent,
    OrderIntent,
    RiskDecision,
)
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.core.time import SystemClock
from moex_agent.execution.approvals_db import (
    PostgresL2ApprovalConsumer,
    consume_approval_once_server_time,
)
from moex_agent.execution.ems import EmsController
from moex_agent.execution.ledger_store import PostgresLedgerStore
from moex_agent.execution.wal_store import PostgresWalStore, WalStoreError
from moex_agent.risk.approvals import compute_order_approval_hash
from moex_agent.risk.kernel import build_order_intent_submission
from moex_agent.risk.limits import compute_limits_sha256, default_risk_limits

pytestmark = pytest.mark.integration


@pytest.fixture()
def pg_databases(admin_db_params) -> Iterator[dict[str, str]]:
    """Fresh migrated database and application role per test (committed audit_log stays isolated)."""
    import psycopg

    def dsn(dbname: str, user: str, password: str) -> str:
        return (
            f"host={admin_db_params['host']} port={admin_db_params['port']} "
            f"user={user} password={password} dbname={dbname} connect_timeout=5"
        )

    suffix = uuid4().hex[:10]
    test_db = f"moex_p1test_{suffix}"
    app_role = f"moex_p1app_{suffix}"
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
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        cfg = Config(str(root / "alembic.ini"))
        cfg.set_main_option("script_location", str(root / "migrations"))
        command.upgrade(cfg, "head")
        yield {
            "test_db": test_db,
            "app_role": app_role,
            "app_password": app_password,
            "owner_sa_url": owner_url,
            "app_sa_url": app_url,
            "owner_psycopg_dsn": dsn(test_db, admin_user, admin_password),
            "app_psycopg_dsn": dsn(test_db, app_role, app_password),
        }
    finally:
        if prev_app_user is None:
            os.environ.pop("APP_DB_USER", None)
        else:
            os.environ["APP_DB_USER"] = prev_app_user
        if prev_db_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_db_url
        cleanup_admin = psycopg.connect(
            dsn(str(admin_db_params["dbname"]), admin_user, admin_password), autocommit=True
        )
        with cleanup_admin.cursor() as cur:
            cur.execute(
                pgsql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    pgsql.Identifier(test_db)
                )
            )
            cur.execute(pgsql.SQL("DROP ROLE IF EXISTS {}").format(pgsql.Identifier(app_role)))
        cleanup_admin.close()


def sample_order(
    *, clock: SystemClock, signal_id: UUID | None = None, autonomy: AutonomyLevel = AutonomyLevel.L2
):
    now = clock.now()
    limits = default_risk_limits()
    ticker = f"T{uuid4().hex[:8].upper()}"
    signal = Signal(
        signal_id=signal_id or uuid4(),
        strategy_id="phase1_persistence_test",
        code_version="0123456789abcdef",
        source=SignalSource.QUANT_RULE,
        instrument_uid=f"uid-{uuid4().hex[:16]}",
        ticker=ticker,
        class_code="TQBR",
        direction=Direction.LONG,
        horizon_seconds=3600,
        generated_at=now - timedelta(seconds=2),
        data_asof=now - timedelta(seconds=3),
        valid_until=now + timedelta(minutes=10),
        ref_price=Decimal("100"),
        max_entry_price=Decimal("101"),
        risk_budget_rub=Decimal("1000"),
        invalidation_price=Decimal("95"),
    )
    decision = RiskDecision(
        decision_id=uuid4(),
        trace_id=f"dec-{uuid4().hex}",
        signal_id=signal.signal_id,
        approved=True,
        rule_codes=[],
        qty_lots=2,
        limit_price=Decimal("100.50"),
        position_effect="OPEN",
        limits_sha256=compute_limits_sha256(limits),
        state_hash="b" * 64,
        kill_switch=KillSwitchMode.NORMAL,
        autonomy=autonomy,
        decided_at=now,
    )
    submission = build_order_intent_submission(
        signal,
        decision,
        account_id=f"ACC-{uuid4().hex[:10]}",
        asset_type=AssetType.EQUITY,
        position_lots=0,
    )
    return limits, signal, decision, submission


def order_event(
    intent: OrderIntent, order_uuid: UUID, src: OrderStatus, dst: OrderStatus, at: datetime
) -> OrderEvent:
    return OrderEvent(
        event_id=uuid4(),
        event_ts=at,
        recv_ts=at,
        mono_ns=1234,
        stream_id="integration-test",
        trace_id=intent.trace_id,
        order_uuid=order_uuid,
        intent_id=intent.intent_id,
        idempotency_key=intent.idempotency_key,
        from_status=src,
        to_status=dst,
        account_id=intent.account_id,
        reason_code="INTEGRATION_TEST",
    )


class CheckingExecutor:
    def __init__(self, engine) -> None:
        self.engine = engine
        self.statuses_seen_at_rpc: list[str] = []
        self.calls = 0

    async def submit_order(self, intent: OrderIntent) -> OrderEvent:
        self.calls += 1
        with self.engine.connect() as conn:
            status = conn.execute(
                text("SELECT status FROM orders WHERE intent_id = :iid"),
                {"iid": intent.intent_id},
            ).scalar_one()
        self.statuses_seen_at_rpc.append(str(status))
        return order_event(
            intent,
            deterministic_uuid("paper", f"order:{intent.intent_id}"),
            OrderStatus.SENT,
            OrderStatus.ACKED,
            datetime.now(UTC),
        )


def test_wal_store_and_ems_work_under_restricted_role(pg_databases, sa_tx_conn) -> None:
    engine = create_engine(pg_databases["app_sa_url"], pool_pre_ping=True)
    clock = SystemClock()
    limits, signal, decision, submission = sample_order(clock=clock)
    store = PostgresWalStore(engine, limits=limits, clock=clock)
    consumer = PostgresL2ApprovalConsumer(SecretStr(pg_databases["app_psycopg_dsn"]))
    assert "SecretStr" not in str(engine.url)

    async def scenario() -> None:
        await store.save_signal_and_decision(signal, decision)
        order_hash = compute_order_approval_hash(
            instrument_uid=signal.instrument_uid,
            direction=signal.direction,
            qty_lots=submission.intent.qty_lots,
            limit_price=submission.intent.limit_price,
            account_id=submission.intent.account_id,
            signal_id=signal.signal_id,
        )
        nonce = uuid4()
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
INSERT INTO autonomy_approvals (
    nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at
) VALUES (
    :nonce, 1001, -2002, :hash, :sid, statement_timestamp(), statement_timestamp() + interval '60 seconds'
)
"""
                ),
                {
                    "nonce": nonce,
                    "hash": order_hash,
                    "sid": signal.signal_id,
                },
            )
        executor = CheckingExecutor(engine)
        ems = EmsController(
            executor=executor,
            wal_store=store,
            approval_consumer=consumer,
            clock=clock,
            l2_identity=(1001, -2002),
        )
        result = await ems.submit(
            signal=signal,
            decision=decision,
            intent=submission.intent,
            approval_nonce=nonce,
            lineage=submission.lineage,
        )
        assert result.outcome == "EXECUTED_PATH" and result.final_status == OrderStatus.ACKED
        assert executor.statuses_seen_at_rpc == ["SENT"]

        replay = await ems.submit(
            signal=signal,
            decision=decision,
            intent=submission.intent,
            approval_nonce=nonce,
            lineage=submission.lineage,
        )
        assert replay.outcome == "L2_REJECTED" and executor.calls == 1

    try:
        asyncio.run(scenario())
        with engine.connect() as conn:
            order_count = conn.execute(
                text("SELECT count(*) FROM orders WHERE intent_id = :iid"),
                {"iid": submission.intent.intent_id},
            ).scalar_one()
            intent_count = conn.execute(
                text("SELECT count(*) FROM order_intents WHERE intent_id = :iid"),
                {"iid": submission.intent.intent_id},
            ).scalar_one()
            events = [
                str(r[0])
                for r in conn.execute(
                    text(
                        "SELECT to_status FROM order_events WHERE intent_id = :iid ORDER BY ingest_seq"
                    ),
                    {"iid": submission.intent.intent_id},
                ).fetchall()
            ]
            status = conn.execute(
                text("SELECT status FROM orders WHERE intent_id = :iid"),
                {"iid": submission.intent.intent_id},
            ).scalar_one()
            privs = conn.execute(
                text(
                    "SELECT has_table_privilege(current_user, 'orders', 'DELETE'), has_table_privilege(current_user, 'audit_log', 'UPDATE')"
                )
            ).fetchone()
        assert order_count == intent_count == 1
        assert events == ["RISK_APPROVED", "WAL_WRITTEN", "SENT", "ACKED"]
        assert status == "ACKED" and privs == (False, False)

        audit_rows = (
            sa_tx_conn.execute(
                text(
                    "SELECT occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash FROM audit_log ORDER BY audit_seq"
                )
            )
            .mappings()
            .all()
        )
        verify_audit_chain(
            [
                {
                    "occurred_at_iso": row["occurred_at"].isoformat(),
                    "actor": row["actor"],
                    "event_type": row["event_type"],
                    "trace_id": row["trace_id"],
                    "payload": row["payload"],
                    "prev_hash": row["prev_hash"],
                    "entry_hash": row["entry_hash"],
                }
                for row in audit_rows
            ]
        )
    finally:
        engine.dispose()


def test_audit_failure_rolls_back_wal_order_and_outbox(pg_databases) -> None:
    engine = create_engine(pg_databases["app_sa_url"])
    clock = SystemClock()
    limits, signal, decision, submission = sample_order(clock=clock)

    def broken_audit(*args: object, **kwargs: object) -> str:
        raise RuntimeError("simulated audit disk failure")

    bad_store = PostgresWalStore(engine, limits=limits, clock=clock, audit_append=broken_audit)
    try:
        asyncio.run(bad_store.save_signal_and_decision(signal, decision))
        with pytest.raises(RuntimeError, match="audit disk"):
            asyncio.run(bad_store.commit_intent(submission.intent, decision, submission.lineage))
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT count(*) FROM order_intents WHERE intent_id = :iid"),
                    {"iid": submission.intent.intent_id},
                ).scalar_one()
                == 0
            )
            assert (
                conn.execute(
                    text("SELECT count(*) FROM orders WHERE intent_id = :iid"),
                    {"iid": submission.intent.intent_id},
                ).scalar_one()
                == 0
            )
            assert (
                conn.execute(
                    text("SELECT count(*) FROM outbox_events WHERE dedup_key = :key"),
                    {"key": f"wal:{submission.intent.idempotency_key}"},
                ).scalar_one()
                == 0
            )
    finally:
        engine.dispose()


def test_idempotency_and_retry_lineage_on_postgres(pg_databases, sa_tx_conn) -> None:
    engine = create_engine(pg_databases["app_sa_url"])
    clock = SystemClock()
    limits, signal, decision, submission = sample_order(clock=clock)
    store = PostgresWalStore(engine, limits=limits, clock=clock)
    try:

        async def scenario() -> None:
            await store.save_signal_and_decision(signal, decision)
            await store.commit_intent(submission.intent, decision, submission.lineage)
            await store.commit_intent(submission.intent, decision, submission.lineage)
            assert await store.is_committed(submission.intent)

        asyncio.run(scenario())
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT count(*) FROM order_intents WHERE signal_id = :sid"),
                    {"sid": signal.signal_id},
                ).scalar_one()
                == 1
            )
            assert (
                conn.execute(
                    text("SELECT count(*) FROM orders WHERE intent_id = :iid"),
                    {"iid": submission.intent.intent_id},
                ).scalar_one()
                == 1
            )

        retry_decision = decision.model_copy(
            update={"decision_id": uuid4(), "decided_at": clock.now()}
        )
        retry_submission = build_order_intent_submission(
            signal,
            retry_decision,
            account_id=submission.intent.account_id,
            asset_type=AssetType.EQUITY,
            position_lots=0,
            retry_seq=1,
            root_intent_id=submission.lineage.root_intent_id,
            parent_intent_id=submission.intent.intent_id,
        )
        asyncio.run(store.save_signal_and_decision(signal, retry_decision))
        asyncio.run(
            store.commit_intent(retry_submission.intent, retry_decision, retry_submission.lineage)
        )
        row = sa_tx_conn.execute(
            text(
                "SELECT root_intent_id, parent_intent_id, retry_seq FROM order_intents WHERE intent_id = :iid"
            ),
            {"iid": retry_submission.intent.intent_id},
        ).fetchone()
        assert tuple(row) == (
            submission.intent.intent_id,
            submission.intent.intent_id,
            1,
        )

        conflict_intent = submission.intent.model_copy(update={"qty_lots": 3})
        conflict_decision = decision.model_copy(update={"qty_lots": 3})
        with pytest.raises(WalStoreError, match="IDEMPOTENCY_PAYLOAD_CONFLICT"):
            asyncio.run(store.commit_intent(conflict_intent, conflict_decision, submission.lineage))
    finally:
        engine.dispose()


def test_l2_server_time_atomic_race_and_ttl(pg_databases, sa_tx_conn) -> None:
    dsn = pg_databases["app_psycopg_dsn"]
    with psycopg.connect(dsn) as setup:
        uid = f"uid-{uuid4().hex}"
        ticker = f"T{uuid4().hex[:8].upper()}"
        sid = uuid4()
        setup.execute(
            "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type) VALUES (%s, %s, 'TQBR', 'EQUITY')",
            (uid, ticker),
        )
        setup.execute(
            "INSERT INTO signals (signal_id, strategy_id, code_version, source, instrument_uid, ticker, class_code, direction, horizon_seconds, generated_at, data_asof, valid_until, ref_price, max_entry_price, risk_budget_rub, signal_hash, trace_id) VALUES (%s, 'l2-test', 'abc1234', 'QUANT_RULE', %s, %s, 'TQBR', 'LONG', 3600, now(), now(), now() + interval '1 hour', 100, 101, 1000, %s, 'l2-test-trace')",
            (sid, uid, ticker, "a" * 64),
        )
        nonce = uuid4()
        order_hash = "c" * 64
        setup.execute(
            "INSERT INTO autonomy_approvals (nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at) VALUES (%s, 1001, -2002, %s, %s, statement_timestamp(), statement_timestamp() + interval '60 seconds')",
            (nonce, order_hash, sid),
        )
        expired_nonce = uuid4()
        setup.execute(
            "INSERT INTO autonomy_approvals (nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at) VALUES (%s, 1001, -2002, %s, %s, clock_timestamp() - interval '10 seconds', clock_timestamp() - interval '5 seconds')",
            (expired_nonce, "d" * 64, sid),
        )
        setup.commit()

    def consume_one(_: int) -> bool:
        with psycopg.connect(dsn) as conn:
            result = consume_approval_once_server_time(
                conn,
                nonce=nonce,
                expected_user_id=1001,
                expected_chat_id=-2002,
                expected_order_hash=order_hash,
            )
            conn.commit()
            return result

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(consume_one, range(6)))
    assert results.count(True) == 1 and results.count(False) == 5

    with psycopg.connect(dsn) as conn:
        assert not consume_approval_once_server_time(
            conn,
            nonce=expired_nonce,
            expected_user_id=1001,
            expected_chat_id=-2002,
            expected_order_hash="d" * 64,
        )
        assert not consume_approval_once_server_time(
            conn,
            nonce=expired_nonce,
            expected_user_id=9999,
            expected_chat_id=-2002,
            expected_order_hash="d" * 64,
        )


def test_ledger_store_fills_reservations_and_t_plus_one(pg_databases, sa_tx_conn) -> None:
    engine = create_engine(pg_databases["app_sa_url"])
    clock = SystemClock()
    limits, signal, decision, submission = sample_order(clock=clock)
    store = PostgresWalStore(engine, limits=limits, clock=clock)
    ledger = PostgresLedgerStore(engine)
    intent = submission.intent
    order_uuid = deterministic_uuid("paper", f"order:{intent.intent_id}")

    async def setup_order() -> None:
        await store.save_signal_and_decision(signal, decision)
        await store.commit_intent(intent, decision, submission.lineage)
        now = clock.now()
        await store.record_event(
            order_event(intent, order_uuid, OrderStatus.WAL_WRITTEN, OrderStatus.SENT, now)
        )
        await store.record_event(
            order_event(intent, order_uuid, OrderStatus.SENT, OrderStatus.ACKED, now)
        )

    try:
        asyncio.run(setup_order())
        asyncio.run(
            ledger.reserve_cash(
                account_id=intent.account_id,
                order_uuid=order_uuid,
                amount_rub=Decimal("200"),
                at=clock.now(),
            )
        )
        today = clock.now().date()
        settlement = today + timedelta(days=1)
        fill1 = FillEvent(
            account_id=intent.account_id,
            trade_id=f"trade-{uuid4().hex}",
            order_uuid=order_uuid,
            instrument_uid=intent.instrument_uid,
            side=OrderSide.BUY,
            qty_lots=1,
            price=Decimal("101"),
            commission_rub=Decimal("1"),
            trade_ts=clock.now(),
            settlement_date=settlement,
            recv_ts=clock.now(),
            mono_ns=1,
            stream_id="fills-test",
            trace_id=intent.trace_id,
        )
        result1 = asyncio.run(ledger.record_fill(fill1, lot_size=1))
        duplicate = asyncio.run(ledger.record_fill(fill1, lot_size=1))
        assert result1.order_status == OrderStatus.PARTIALLY_FILLED
        assert result1.position_lots_after == 1 and duplicate.duplicate

        fill2 = fill1.model_copy(
            update={
                "trade_id": f"trade-{uuid4().hex}",
                "price": Decimal("102"),
                "trade_ts": clock.now(),
                "recv_ts": clock.now(),
            }
        )
        result2 = asyncio.run(ledger.record_fill(fill2, lot_size=1))
        assert result2.order_status == OrderStatus.FILLED and result2.position_lots_after == 2
        assert result2.order_filled_lots_after == 2
        assert (
            asyncio.run(
                ledger.position_lots(
                    intent.account_id, intent.instrument_uid, settlement_cutoff=today
                )
            )
            == 0
        )
        assert (
            asyncio.run(
                ledger.position_lots(
                    intent.account_id, intent.instrument_uid, settlement_cutoff=settlement
                )
            )
            == 2
        )

        with engine.connect() as conn:
            fill_count = conn.execute(
                text("SELECT count(*) FROM fills WHERE account_id = :a"),
                {"a": intent.account_id},
            ).scalar_one()
            cash_sum = conn.execute(
                text("SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger WHERE account_id = :a"),
                {"a": intent.account_id},
            ).scalar_one()
            active_reserve = conn.execute(
                text(
                    "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_reservations WHERE order_uuid = :uuid AND status = 'ACTIVE'"
                ),
                {"uuid": order_uuid},
            ).scalar_one()
            db_filled = conn.execute(
                text("SELECT filled_qty_lots FROM orders WHERE order_uuid = :uuid"),
                {"uuid": order_uuid},
            ).scalar_one()
        assert fill_count == 2
        assert cash_sum == Decimal("-205")
        assert active_reserve == 0 and db_filled == 2
    finally:
        engine.dispose()


def test_experiment_registration_and_lockbox_trigger_on_postgres(pg_databases) -> None:
    from moex_agent.backtest.experiments import run_registered_experiment
    from moex_agent.risk.quant_gate import fetch_n_trials

    family = f"family-{uuid4().hex}"
    with psycopg.connect(pg_databases["app_psycopg_dsn"]) as conn:
        trial_id, _ = run_registered_experiment(
            conn,
            experiment_family=family,
            strategy_id="baseline",
            code_version="0123456",
            params={"lookback": 3},
            dataset_hash="e" * 64,
            split="IS",
            created_by="CI",
            started_at=datetime.now(UTC),
            compute=lambda: {"sharpe_periodic": "0.05"},
            finished_at=lambda: datetime.now(UTC),
        )
        assert trial_id is not None and fetch_n_trials(conn, family) == 1

        def fail() -> dict[str, str]:
            raise ValueError("deliberate trial failure")

        with pytest.raises(ValueError, match="deliberate"):
            run_registered_experiment(
                conn,
                experiment_family=family,
                strategy_id="baseline",
                code_version="0123456",
                params={"lookback": 5},
                dataset_hash="e" * 64,
                split="IS",
                created_by="CI",
                started_at=datetime.now(UTC),
                compute=fail,
                finished_at=lambda: datetime.now(UTC),
            )
        assert fetch_n_trials(conn, family) == 2

        with pytest.raises(errors.CheckViolation), conn.transaction():
            run_registered_experiment(
                conn,
                experiment_family=f"{family}-locked",
                strategy_id="baseline",
                code_version="0123456",
                params={"lookback": 3},
                dataset_hash="f" * 64,
                split="LOCKBOX",
                created_by="CI",
                started_at=datetime.now(UTC),
                compute=lambda: {"x": 1},
                finished_at=lambda: datetime.now(UTC),
            )


def test_reconcile_persist_survives_new_connection_and_keeps_ledgers(pg_databases) -> None:
    from moex_agent.core.ports import BrokerCashView
    from moex_agent.risk.limits import default_risk_limits
    from moex_agent.risk.reconcile import ReconcileService

    dsn = pg_databases["app_psycopg_dsn"]
    with psycopg.connect(pg_databases["owner_psycopg_dsn"]) as owner_conn:
        original = owner_conn.execute(
            "SELECT mode, trigger_class, trigger_code, triggered_at, cooldown_until, last_reconcile_clean_at, acknowledged_by, state_version FROM kill_switch_state WHERE id=1"
        ).fetchone()

    try:
        service = ReconcileService(default_risk_limits())
        account_id = f"ACC-{uuid4().hex[:8]}"
        result = service.compare(
            account_id=account_id,
            internal_positions_lots={},
            broker_positions_lots={"uid-external": 1},
            ledger_cash_rub=Decimal("10000"),
            ledger_free_cash_rub=Decimal("9000"),
            broker_cash=BrokerCashView(
                account_id=account_id,
                total_cash_rub=Decimal("10000"),
                free_cash_rub=Decimal("9000"),
                reserved_for_orders_rub=Decimal("0"),
                liquid_portfolio_rub=Decimal("10000"),
            ),
            internal_orders=[],
            broker_orders=[],
            now=datetime.now(UTC),
        )

        with psycopg.connect(dsn) as conn:
            before_ledger_count = conn.execute("SELECT count(*) FROM position_ledger").fetchone()[0]
            service.persist(conn, result, actor="integration-test")
            with psycopg.connect(dsn) as restarted:
                mode, trigger_class, code = restarted.execute(
                    "SELECT mode, trigger_class, trigger_code FROM kill_switch_state WHERE id=1"
                ).fetchone()
                incidents = restarted.execute(
                    "SELECT count(*) FROM reconcile_incidents WHERE trace_id = %s",
                    (result.findings[0].trace_id,),
                ).fetchone()[0]
            after_ledger_count = conn.execute("SELECT count(*) FROM position_ledger").fetchone()[0]
        assert (mode, trigger_class, code) == ("HALT_NEW", "TECHNICAL", "TECH_RECONCILE_MISMATCH")
        assert incidents == 1 and before_ledger_count == after_ledger_count
    finally:
        with psycopg.connect(pg_databases["owner_psycopg_dsn"]) as owner_conn:
            owner_conn.execute(
                """
UPDATE kill_switch_state
SET mode=%s, trigger_class=%s, trigger_code=%s, triggered_at=%s, cooldown_until=%s,
    last_reconcile_clean_at=%s, acknowledged_by=%s, state_version=%s
WHERE id=1
""",
                original,
            )
            owner_conn.commit()


def test_registered_backtest_runner_writes_trial_metrics_on_postgres(pg_databases) -> None:
    from tests.backtest.test_engine import factory, sample_events

    from moex_agent.backtest.runner import run_backtest
    from moex_agent.risk.quant_gate import fetch_n_trials

    events = sample_events()
    family = f"backtest-{uuid4().hex}"
    with psycopg.connect(pg_databases["app_psycopg_dsn"]) as conn:
        run = run_backtest(
            conn,
            engine_factory=factory,
            events=events,
            experiment_family=family,
            strategy_id="baseline_pullback_trend_v1",
            code_version="0123456789abcdef",
            params={"synthetic_fixture": True},
            dataset_hash="d" * 64,
            split="DEV",
            created_by="CI",
            started_at=datetime.now(UTC),
            finished_at=lambda: datetime.now(UTC),
        )
        assert run.trial_id is not None
        assert fetch_n_trials(conn, family) == 1
        row = conn.execute(
            "SELECT status, metrics, is_lockbox FROM experiment_trials WHERE trial_id = %s",
            (str(run.trial_id),),
        ).fetchone()
    assert row is not None and row[0] == "COMPLETED" and row[2] is False
    metrics = row[1]
    assert metrics["decisions_sha256"] == run.result.decisions_sha256()
    assert metrics["intents_sha256"] == run.result.intents_sha256()
