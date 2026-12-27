from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql as pgsql
from scripts.run_paper_replay import build_synthetic_stream
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from moex_agent.analytics.service import PostgresAnalyticsService
from moex_agent.core.audit import verify_audit_chain
from moex_agent.core.enums import AutonomyLevel, CashEntryType, SessionProfileName
from moex_agent.core.messages import BarEvent, CashLedgerEntry, QuoteEvent
from moex_agent.core.ports import BrokerCashView, BrokerOpenOrderView, BrokerPositionView
from moex_agent.execution.ledger_store import PostgresLedgerStore
from moex_agent.risk.kernel import InstrumentRiskSpec
from moex_agent.risk.limits import default_risk_limits
from moex_agent.runtime.outbox import (
    OutboxConsumer,
    OutboxConsumerError,
    OutboxError,
    OutboxMessage,
    OutboxRelay,
    insert_outbox_event_sql,
)
from moex_agent.runtime.reconcile_loop import PeriodicReconcileError, PeriodicReconcileRunner
from moex_agent.runtime.strategy_service import StrategyEngineService, StrategyServiceError
from moex_agent.runtime.telemetry import RuntimeHealthSnapshot, publish_health_snapshot

pytestmark = pytest.mark.integration


@pytest.fixture()
def pg_databases(admin_db_params: dict[str, object]) -> Iterator[dict[str, str]]:
    root = Path(__file__).resolve().parents[2]

    def dsn(dbname: str, user: str, password: str) -> str:
        return (
            f"host={admin_db_params['host']} port={admin_db_params['port']} "
            f"user={user} password={password} dbname={dbname} connect_timeout=5"
        )

    suffix = uuid4().hex[:10]
    test_db = f"moex_rt_{suffix}"
    app_role = f"moex_rtapp_{suffix}"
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
        cfg = Config(str(root / "alembic.ini"))
        cfg.set_main_option("script_location", str(root / "migrations"))
        command.upgrade(cfg, "head")
        yield {
            "app_sa_url": app_url,
            "owner_sa_url": owner_url,
            "owner_psycopg_dsn": dsn(test_db, admin_user, admin_password),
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


@pytest.fixture()
def app_engine(pg_databases: dict[str, str]) -> Iterator[Engine]:
    engine = create_engine(pg_databases["app_sa_url"])
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def owner_engine(pg_databases: dict[str, str]) -> Iterator[Engine]:
    engine = create_engine(pg_databases["owner_sa_url"])
    try:
        yield engine
    finally:
        engine.dispose()


def _check_audit_chain(engine: Engine) -> None:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash"
                " FROM audit_log ORDER BY audit_seq"
            )
        ).all()
    verify_audit_chain(
        [
            {
                "occurred_at_iso": r[0].isoformat(),
                "actor": r[1],
                "event_type": r[2],
                "trace_id": r[3],
                "payload": r[4],
                "prev_hash": r[5],
                "entry_hash": r[6],
            }
            for r in rows
        ]
    )


class _FakeBroker:
    def __init__(self) -> None:
        self.positions: list[BrokerPositionView] = []
        self.cash = BrokerCashView(
            account_id="ACC-REC-RT",
            total_cash_rub=Decimal("100000"),
            free_cash_rub=Decimal("100000"),
            reserved_for_orders_rub=Decimal("0"),
            liquid_portfolio_rub=Decimal("100000"),
        )
        self.orders: list[BrokerOpenOrderView] = []
        self.fail_reads = False

    async def fetch_positions(self, account_id: str) -> list[BrokerPositionView]:
        if self.fail_reads:
            raise RuntimeError("simulated broker network down")
        return list(self.positions)

    async def fetch_cash(self, account_id: str) -> BrokerCashView:
        if self.fail_reads:
            raise RuntimeError("simulated broker network down")
        return self.cash.model_copy(update={"account_id": account_id})

    async def fetch_open_orders(self, account_id: str) -> list[BrokerOpenOrderView]:
        if self.fail_reads:
            raise RuntimeError("simulated broker network down")
        return list(self.orders)


def test_outbox_atomic_insert_relay_backpressure_and_consumer_dedup(app_engine: Engine) -> None:
    with app_engine.begin() as conn:
        assert insert_outbox_event_sql(
            conn, topic="test.t", message_key="m1", payload={"n": 0}, dedup_key="k0"
        )
        assert not insert_outbox_event_sql(
            conn, topic="test.t", message_key="m0-dup", payload={"n": 999}, dedup_key="k0"
        )
        for i in range(1, 10):
            insert_outbox_event_sql(
                conn,
                topic="test.t",
                message_key=f"m{i}",
                payload={"n": i},
                dedup_key=f"k{i}",
            )
    with pytest.raises(OutboxError) as bad_hdr, app_engine.begin() as c2:
        insert_outbox_event_sql(
            c2, topic="t", message_key=None, payload={}, headers={"token": "secret"}
        )
    assert bad_hdr.value.code == "OUTBOX_FORBIDDEN_HEADER_KEY"

    with pytest.raises(OutboxError):
        OutboxRelay(app_engine, queue=asyncio.Queue(maxsize=0))

    async def scenario() -> None:
        q: asyncio.Queue[OutboxMessage] = asyncio.Queue(maxsize=3)
        relay = OutboxRelay(
            app_engine,
            queue=q,
            batch_size=20,
            queue_put_timeout_seconds=0.05,
            topics=["test.t"],
        )
        st1 = await relay.pump_once()
        assert st1.published == 3 and q.qsize() == 3 and st1.backpressure_timeouts == 1
        assert st1.remaining_unpublished == 7  # 10 - 3

        st2 = await relay.pump_once()  # still full -> 0 published, nothing lost
        assert st2.published == 0 and st2.backpressure_timeouts == 1

        seen_handler_ids: list[int] = []

        async def handler(msg: OutboxMessage) -> None:
            seen_handler_ids.append(int(msg.payload["n"]))

        # Consume 3 queued via handler to make room.
        for _ in range(3):
            m = q.get_nowait()
            await handler(m)
            q.task_done()
        st3 = await relay.pump_once()
        assert st3.published == 3

        # Now drain all remaining via relay + consumer until unpublished = 0.
        consumer_msgs: list[OutboxMessage] = []

        async def consumer_handler(msg: OutboxMessage) -> None:
            consumer_msgs.append(msg)
            await handler(msg)

        consumer = OutboxConsumer(q, consumer_handler, idle_timeout_seconds=0.01)
        for _ in range(30):
            await relay.pump_once()
            for _ in range(10):
                await consumer.process_one()
            rem = await asyncio.to_thread(_unpublished_count, app_engine)
            if rem == 0 and q.empty():
                break
        assert rem == 0
        assert sorted(seen_handler_ids) == list(range(10))

        # Duplicate outbox_id already seen by THIS consumer is skipped.
        dup_msg = consumer_msgs[0]
        q.put_nowait(dup_msg)
        await consumer.process_one()
        assert consumer.duplicate_skipped_count == 1
        assert sorted(seen_handler_ids) == list(range(10))

        # Poison handler always failing stops after max_handler_attempts (never loops forever).
        calls = 0

        async def poison(msg: OutboxMessage) -> None:
            nonlocal calls
            calls += 1
            raise RuntimeError("boom")

        p_q: asyncio.Queue[OutboxMessage] = asyncio.Queue(maxsize=5)
        p_q.put_nowait(OutboxMessage(outbox_id=555, topic="t", payload={}))
        p_consumer = OutboxConsumer(p_q, poison, max_handler_attempts=3, idle_timeout_seconds=0.01)
        with pytest.raises(OutboxConsumerError):
            for _ in range(5):
                await p_consumer.process_one()
        assert calls == 3

    asyncio.run(scenario())
    with app_engine.connect() as conn:
        row = conn.execute(text("SELECT payload FROM outbox_events WHERE dedup_key = 'k0'")).one()
    assert dict(row[0]) == {"n": 0}


def _unpublished_count(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT count(*)::bigint FROM outbox_events WHERE published_at IS NULL")
            ).scalar_one()
        )


def _fresh_quote_for_bar(bar_ts: datetime, close: Decimal, mono_ns: int) -> QuoteEvent:
    return QuoteEvent(
        instrument_uid="uid-strat-1",
        ticker="STRATS",
        class_code="TQBR",
        bid_price=(close * Decimal("0.9995")).quantize(Decimal("0.01")),
        ask_price=(close * Decimal("1.0005")).quantize(Decimal("0.01")),
        bid_lots=10000,
        ask_lots=10000,
        last_price=close,
        trading_status="SECURITY_TRADING_STATUS_NORMAL_TRADING",
        session_profile=SessionProfileName.MAIN,
        orderbook_consistent=True,
        trace_id=f"qtrace-{mono_ns}",
        recv_ts=bar_ts,
        mono_ns=mono_ns,
        stream_id="fresh-quotes",
        ingest_seq=None,
    )


def test_strategy_service_continuous_backpressure_crash_restart_and_outbox(
    app_engine: Engine, owner_engine: Engine
) -> None:
    limits = default_risk_limits()
    start_dt = datetime(2025, 3, 3, 7, 0, tzinfo=UTC)
    _, raw_events = build_synthetic_stream(
        instrument_uid="uid-strat-1",
        ticker="STRATS",
        class_code="TQBR",
        lot_size=10,
        tick=Decimal("0.01"),
        days=100,
        start_time=start_dt,
    )
    bars = [e for e in raw_events if isinstance(e, BarEvent)]
    # Interleave a fresh quote right before each bar with sequential ingest_seq.
    stream: list = []
    seq_counter = 1
    for b in bars:
        q = _fresh_quote_for_bar(b.available_ts - timedelta(milliseconds=50), b.close, b.mono_ns)
        stream.append(q.model_copy(update={"ingest_seq": seq_counter}))
        seq_counter += 1
        stream.append(
            b.model_copy(update={"ingest_seq": seq_counter, "stream_id": "strat-bars-src"})
        )
        seq_counter += 1

    risk_spec = InstrumentRiskSpec(
        instrument_uid="uid-strat-1",
        sector="banks",
        lot_size=10,
        tick=Decimal("0.01"),
    )

    async def scenario() -> None:
        svc = StrategyEngineService(
            app_engine,
            account_id="ACC-STRAT-RT",
            instruments={"uid-strat-1": risk_spec},
            limits=limits,
            start_time=start_dt,
            initial_nav_rub=Decimal("1000000"),
            code_version="rt-code-v1",
            service_id="svc-strat-rt",
            max_queue_size=3,
            queue_put_timeout_seconds=0.05,
        )
        with pytest.raises(StrategyServiceError) as unbounded:
            StrategyEngineService(
                app_engine,
                account_id="ACC-STRAT-RT",
                instruments={"uid-strat-1": risk_spec},
                limits=limits,
                start_time=start_dt,
                initial_nav_rub=Decimal("1000000"),
                code_version="rt-code-v1",
                max_queue_size=0,
            )
        assert unbounded.value.code == "STRATEGY_QUEUE_MUST_BE_BOUNDED"

        # 1. Bounded ingest backpressure: fill queue to maxsize 3, 4th ingest times out explicitly.
        for ev in stream[:3]:
            await svc.ingest(ev)
        assert svc.queue.qsize() == 3
        with pytest.raises(StrategyServiceError) as bp_err:
            await svc.ingest(stream[3])
        assert bp_err.value.code == "STRATEGY_QUEUE_BACKPRESSURE_TIMEOUT"
        assert svc.queue.qsize() == 3  # nothing silently dropped

        processed = await svc.process_up_to(10)
        assert processed == 3
        assert svc.queue.qsize() == 0

        # 2. Crash atomicity: before_commit_hook raises after inserts -> entire tx (bars+cursor+signal+outbox) rolls back.
        crash_pos = next(i for i in range(3, len(stream)) if isinstance(stream[i], BarEvent))
        crash_bar = stream[crash_pos]
        assert isinstance(crash_bar, BarEvent)
        hook_calls = 0

        def failing_hook(conn, seq: int) -> None:
            nonlocal hook_calls
            hook_calls += 1
            raise RuntimeError("simulated disk write failure")

        svc.before_commit_hook = failing_hook
        await svc.ingest(crash_bar)
        with pytest.raises(RuntimeError, match="simulated disk write failure"):
            await svc.process_one()
        assert hook_calls == 1
        assert svc.last_ingest_seq == stream[2].ingest_seq  # cursor did not advance on failed event

        def count_bar_start() -> int:
            with owner_engine.connect() as c:
                return int(
                    c.execute(
                        text(
                            "SELECT count(*)::bigint FROM bars WHERE instrument_uid = 'uid-strat-1'"
                            " AND start_ts = :st"
                        ),
                        {"st": crash_bar.start_ts},
                    ).scalar_one()
                )

        assert await asyncio.to_thread(count_bar_start) == 0
        svc.before_commit_hook = None

        # Re-ingest failed event and remaining stream sequentially.
        remaining = stream[crash_pos:]
        for ev in remaining:
            await svc.ingest(ev)
            while await svc.process_one():
                pass
        assert svc.last_ingest_seq == stream[-1].ingest_seq
        assert await asyncio.to_thread(count_bar_start) == 1
        assert svc.signals_emitted > 0

        sig_count_before_replay = _scalar_int(app_engine, "SELECT count(*) FROM signals")
        # Replaying already committed ingest_seq values skips them without new signals.
        for ev in stream[:20]:
            await svc.ingest(ev)
            await svc.process_one()
        assert svc.duplicates_skipped >= 20
        assert _scalar_int(app_engine, "SELECT count(*) FROM signals") == sig_count_before_replay

        # 3. Outbox -> bounded relay queue -> consumer delivers every risk.decision exactly once, 0 order_intents.
        relay = OutboxRelay(
            app_engine,
            max_queue_size=3,
            topics=["risk.decision"],
            batch_size=10,
            queue_put_timeout_seconds=0.05,
        )
        got_decisions: list[str] = []

        async def on_decision(msg: OutboxMessage) -> None:
            dec = msg.payload["decision"]
            got_decisions.append(str(dec["decision_id"]))

        consumer = OutboxConsumer(relay.queue, on_decision, idle_timeout_seconds=0.01)
        for _ in range(300):
            await relay.pump_once()
            for _ in range(20):
                await consumer.process_one()
            if relay.queue.empty() and await asyncio.to_thread(_unpublished_count, app_engine) == 0:
                break
        assert await asyncio.to_thread(_unpublished_count, app_engine) == 0
        assert len(got_decisions) == len(set(got_decisions))
        assert len(got_decisions) == sig_count_before_replay
        assert _scalar_int(app_engine, "SELECT count(*) FROM order_intents") == 0

        # 4. Restart recovery: new instance with same service_id recovers cursor and PIT bar history.
        svc2 = StrategyEngineService(
            app_engine,
            account_id="ACC-STRAT-RT",
            instruments={"uid-strat-1": risk_spec},
            limits=limits,
            start_time=start_dt,
            initial_nav_rub=Decimal("1000000"),
            code_version="rt-code-v1",
            service_id="svc-strat-rt",
            max_queue_size=50,
        )
        await svc2.start()
        assert svc2.last_ingest_seq == svc.last_ingest_seq
        assert len(svc2._bars["uid-strat-1"]) > 40  # restored indicator history

        # New events with ingest_seq > cursor produce new signals/decisions without conflict.
        next_seq = svc.last_ingest_seq + 1
        for ev in stream[60:80]:
            cloned = ev.model_copy(update={"ingest_seq": next_seq})
            next_seq += 1
            await svc2.ingest(cloned)
            await svc2.process_one()
        assert svc2.last_ingest_seq == next_seq - 1
        assert _scalar_int(app_engine, "SELECT count(*) FROM signals") >= sig_count_before_replay

        # 5. L1 autonomy: signals and risk_decisions with approved=False only, zero intents.
        svc_l1 = StrategyEngineService(
            app_engine,
            account_id="ACC-STRAT-L1",
            instruments={"uid-strat-1": risk_spec},
            limits=limits,
            start_time=start_dt,
            initial_nav_rub=Decimal("1000000"),
            code_version="rt-code-l1",
            service_id="svc-strat-l1",
            autonomy=AutonomyLevel.L1,
            max_queue_size=20,
        )
        for ev in stream:
            await svc_l1.ingest(ev)
            await svc_l1.process_one()
        assert svc_l1.signals_emitted > 0
        assert svc_l1.signals_emitted == svc.signals_emitted
        with owner_engine.connect() as c:
            l1_tot, l1_appr, l1_l1code = c.execute(
                text(
                    "SELECT count(*)::bigint,"
                    " count(*) FILTER (WHERE rd.approved = TRUE)::bigint,"
                    " count(*) FILTER (WHERE rd.rule_codes ? 'L1_SIGNALS_ONLY')::bigint"
                    " FROM risk_decisions rd JOIN signals s ON s.signal_id = rd.signal_id"
                    " WHERE s.code_version = 'rt-code-l1'"
                )
            ).one()
        assert int(l1_tot) == svc_l1.signals_emitted > 0
        assert int(l1_appr) == 0 and int(l1_l1code) == int(l1_tot)

        # Telemetry snapshot from runtime -> publish -> /context reads (stale test in separate test).
        _check_audit_chain(owner_engine)

    asyncio.run(asyncio.wait_for(scenario(), timeout=60))


def _scalar_int(engine: Engine, sql: str) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text(sql)).scalar_one())


def test_periodic_reconcile_and_health_telemetry_in_context(
    app_engine: Engine, owner_engine: Engine
) -> None:
    account_id = "ACC-REC-RT"
    ledger = PostgresLedgerStore(app_engine)
    asyncio.run(
        ledger.record_cash_entry(
            CashLedgerEntry(
                entry_id=uuid4(),
                trace_id="cash-init-rec-rt",
                account_id=account_id,
                entry_type=CashEntryType.CASH_DEPOSIT,
                amount_rub=Decimal("100000"),
                settlement_date=date(2025, 1, 7),
                effective_ts=datetime(2025, 1, 6, 12, 0, tzinfo=UTC),
                note="initial deposit",
            )
        )
    )
    broker = _FakeBroker()
    limits = default_risk_limits()
    runner = PeriodicReconcileRunner(
        app_engine, broker=broker, account_id=account_id, limits=limits, interval_seconds=0.05
    )
    clean = asyncio.run(runner.reconcile_once())
    assert clean.is_clean is True

    svc = PostgresAnalyticsService(app_engine, telemetry_stale_after_seconds=30)
    ctx0 = asyncio.run(svc.get_context())
    assert ctx0["reconcile"]["reconcile_confirmed_clean"] is True
    assert ctx0["health"]["healthy_confirmed"] is False  # no telemetry snapshot yet
    avail = ctx0["available_accounts"]
    assert isinstance(avail, list) and any(a["account_id"] == account_id for a in avail)
    row_rt = next(a for a in avail if a["account_id"] == account_id)
    assert row_rt["fills_count"] == 0 and isinstance(row_rt["label_ru"], str) and row_rt["label_ru"]
    assert len({a["account_id"] for a in avail}) == len(avail)

    from moex_agent.analytics.service import _build_available_accounts

    now_d = datetime.now(UTC)
    demo_rows = [
        {
            "account_id": "76ad9f6c-1111-2222-3333-444444444444",
            "fills_count": 2,
            "last_trade_ts": now_d,
        },
        {"account_id": "ACC-PAPER-ISS-VPS-LKOH-1", "fills_count": 10, "last_trade_ts": now_d},
        {
            "account_id": "50cf639d-5e4a-4fa5-8558-50a57f4f82b5",
            "fills_count": 0,
            "last_trade_ts": None,
        },
    ]
    built = _build_available_accounts(demo_rows, ["50cf639d-5e4a-4fa5-8558-50a57f4f82b5"])
    assert [b["kind"] for b in built] == ["WINDOW", "ISS_REPLAY", "SANDBOX_OTHER"]
    assert "основное" in built[0]["label_ru"] and built[0]["fills_count"] == 0
    assert "LKOH-1" in built[1]["label_ru"] and "10" in built[1]["label_ru"]
    assert built[2]["last_trade_day_msk"] is not None

    assert "market_scanner" in ctx0
    ms = ctx0["market_scanner"]
    assert isinstance(ms["items"], list) and ms["tracked_count"] == len(ms["items"])
    from moex_agent.analytics.service import _build_scanner_row

    def mk_bars(rising: bool) -> list[dict[str, object]]:
        out_b: list[dict[str, object]] = []
        for i in range(60):
            cl = (
                Decimal("100") + Decimal("0.5") * Decimal(i)
                if rising
                else Decimal("200") - Decimal("0.5") * Decimal(i)
            )
            out_b.append(
                {
                    "open": cl - Decimal("0.2"),
                    "high": cl + Decimal("1"),
                    "low": cl - Decimal("1"),
                    "close": cl,
                    "volume_lots": 1000 + i * 15,
                    "d": "2026-12-25",
                }
            )
        return out_b

    up_row = _build_scanner_row("u1", "AAA", mk_bars(True), Decimal("1"))
    dn_row = _build_scanner_row("u2", "BBB", mk_bars(False), Decimal("1"))
    assert up_row["trend_label_ru"] == "Тренд вверх" and up_row["ta_score"] > 0
    assert dn_row["trend_label_ru"] == "Тренд вниз" and dn_row["ta_score"] < 0
    assert up_row["summary_ru"] and up_row["change_5d_pct"] is not None

    # Clean reconcile + fresh bar + fresh healthy telemetry -> health.status == OK and healthy_confirmed True.
    now = datetime.now(UTC)
    with app_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type)"
                " VALUES ('uid-tele-bar', 'TELE', 'TQBR', 'EQUITY') ON CONFLICT DO NOTHING"
            )
        )
        conn.execute(
            text(
                "INSERT INTO bars ("
                " instrument_uid, timeframe, start_ts, end_ts, open, high, low, close,"
                " volume_lots, is_stale, source, available_ts"
                ") VALUES ('uid-tele-bar', '1m', :st, :et, 100, 101, 99, 100, 50, FALSE, 'tele-test', :av)"
            ),
            {
                "st": now - timedelta(seconds=120),
                "et": now - timedelta(seconds=60),
                "av": now - timedelta(seconds=55),
            },
        )

    snap = RuntimeHealthSnapshot(
        orderbook_consistent=True,
        monotonic_quote_age_ms=Decimal("150"),
        recovery_coordinator_state="READY",
        order_path_latency_ms_p50=Decimal("4.2"),
        order_path_latency_ms_p95=Decimal("9.1"),
        order_path_latency_ms_p99=Decimal("12.7"),
        duplicate_orders_total=0,
        unauthorized_orders_total=0,
        sample_count=42,
        source_service="strategy-engine-test",
    )
    asyncio.run(publish_health_snapshot(app_engine, snap, occurred_at=now))
    ctx_ok = asyncio.run(svc.get_context())
    assert ctx_ok["health"]["status"] == "OK", ctx_ok["health"]
    assert ctx_ok["health"]["healthy_confirmed"] is True
    assert Decimal(ctx_ok["health"]["monotonic_quote_age_ms"]) == Decimal("150")
    assert ctx_ok["health"]["recovery_coordinator_state"] == "READY"
    assert ctx_ok["health"]["order_path_latency_ms_p99"] == "12.7"

    # Orderbook inconsistent -> never green OK.
    bad_book = snap.model_copy(update={"orderbook_consistent": False})
    asyncio.run(publish_health_snapshot(app_engine, bad_book, occurred_at=datetime.now(UTC)))
    ctx_not_ok = asyncio.run(svc.get_context())
    assert ctx_not_ok["health"]["healthy_confirmed"] is False
    assert ctx_not_ok["health"]["status"] == "TELEMETRY_PRESENT_NOT_HEALTHY"

    # Stale snapshot (occurred_at 5 min ago, inserted last) -> fields hidden null, status STALE.
    stale_snap = snap.model_copy(update={"source_service": "old-service"})
    asyncio.run(
        publish_health_snapshot(
            app_engine, stale_snap, occurred_at=datetime.now(UTC) - timedelta(minutes=5)
        )
    )
    ctx_stale = asyncio.run(svc.get_context())
    assert ctx_stale["health"]["status"] == "DATA_PRESENT_TELEMETRY_STALE"
    assert ctx_stale["health"]["telemetry_fresh"] is False
    assert ctx_stale["health"]["orderbook_consistent"] is None
    assert ctx_stale["health"]["monotonic_quote_age_ms"] is None

    # External position at broker -> POSITION/EXTERNAL_TRADE incident + HALT_NEW, ledger untouched.
    broker.positions = [
        BrokerPositionView(account_id=account_id, instrument_uid="uid-external-x", qty_lots=3)
    ]
    rec_bad = asyncio.run(runner.reconcile_once())
    assert rec_bad.is_clean is False and rec_bad.halt_new_required is True
    assert rec_bad.findings[0].kind == "EXTERNAL_TRADE"

    with owner_engine.connect() as conn:
        ks_mode = conn.execute(text("SELECT mode FROM kill_switch_state WHERE id = 1")).scalar_one()
        inc_n = conn.execute(
            text(
                "SELECT count(*) FROM reconcile_incidents WHERE account_id = :a AND status = 'OPEN'"
            ),
            {"a": account_id},
        ).scalar_one()
        cash_unchanged = Decimal(
            str(
                conn.execute(
                    text("SELECT SUM(amount_rub) FROM cash_ledger WHERE account_id = :a"),
                    {"a": account_id},
                ).scalar_one()
            )
        )
    assert ks_mode == "HALT_NEW" and int(inc_n) >= 1 and cash_unchanged == Decimal("100000")

    # Broker read failure -> never updates last_reconcile_clean_at, raises explicit error.
    last_clean_before = _last_clean_at(owner_engine)
    broker.fail_reads = True
    with pytest.raises(PeriodicReconcileError) as exc:
        asyncio.run(runner.reconcile_once())
    assert exc.value.code == "BROKER_UNAVAILABLE_RECONCILE_SKIPPED"
    assert _last_clean_at(owner_engine) == last_clean_before

    _check_audit_chain(owner_engine)


def _last_clean_at(engine: Engine):
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT last_reconcile_clean_at FROM kill_switch_state WHERE id = 1")
        ).scalar_one()
