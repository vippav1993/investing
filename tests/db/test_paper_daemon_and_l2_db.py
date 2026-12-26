from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql as pgsql
from pydantic import SecretStr
from scripts.run_watchdog import main as watchdog_main
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from tests.db.test_phase1_persistence import sample_order

from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import (
    AssetType,
    AutonomyLevel,
    CashEntryType,
    KillSwitchMode,
    OrderStatus,
    PositionEffect,
    SessionProfileName,
)
from moex_agent.core.messages import (
    BarEvent,
    CashLedgerEntry,
    OrderEvent,
    OrderIntent,
    QuoteEvent,
    RiskDecision,
)
from moex_agent.core.ports import BrokerCashView, BrokerOpenOrderView, BrokerPositionView
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.core.time import SystemClock, VirtualClock
from moex_agent.execution.approvals_db import EngineL2ApprovalConsumer
from moex_agent.execution.ems import EmsController
from moex_agent.execution.ledger_store import PostgresLedgerStore, deterministic_cash_entry_id
from moex_agent.execution.matching import MatchingInstrumentContext
from moex_agent.execution.paper_db import DbPaperExecutor, db_paper_order_uuid
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.risk.approvals import compute_order_approval_hash
from moex_agent.risk.kernel import InstrumentRiskSpec, build_order_intent_submission
from moex_agent.risk.limits import default_risk_limits
from moex_agent.runtime.outbox import OutboxMessage, insert_outbox_event_sql
from moex_agent.runtime.paper_daemon import (
    PaperDaemon,
    PaperQuoteMatcher,
    build_l2_outbox_card_handler,
)
from moex_agent.runtime.reconcile_loop import PeriodicReconcileRunner
from moex_agent.runtime.strategy_service import DECISION_OUTBOX_TOPIC, StrategyEngineService
from moex_agent.runtime.telegram_l2 import (
    L2OrderCard,
    TelegramBotApiClient,
    TelegramL2Config,
    TelegramL2Error,
    build_telegram_l2_service_for_ems,
    make_db_order_bundle_resolver,
)
from moex_agent.strategies.baseline import BaselineParams, BaselineStrategy

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
USER_1 = 920001
USER_2 = 920002
CHAT_1 = -920001
CHAT_2 = -920002


@pytest.fixture(scope="module")
def pd_databases(admin_db_params: dict[str, object]) -> Iterator[dict[str, str]]:
    def dsn(dbname: str, user: str, password: str) -> str:
        return (
            f"host={admin_db_params['host']} port={admin_db_params['port']} "
            f"user={user} password={password} dbname={dbname} connect_timeout=5"
        )

    suffix = uuid4().hex[:10]
    test_db = f"moex_pd_{suffix}"
    app_role = f"moex_pdapp_{suffix}"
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
        yield {
            "app_sa_url": app_url,
            "owner_sa_url": owner_url,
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


@pytest.fixture(scope="module")
def app_engine(pd_databases: dict[str, str]) -> Iterator[Engine]:
    engine = create_engine(pd_databases["app_sa_url"])
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def owner_engine(pd_databases: dict[str, str]) -> Iterator[Engine]:
    engine = create_engine(pd_databases["owner_sa_url"])
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def clean_risk_state(owner_engine: Engine) -> Iterator[None]:
    def _reset() -> None:
        with owner_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE kill_switch_state SET mode='NORMAL', trigger_class='NONE',"
                    " trigger_code='TEST_RESET', cooldown_until=NULL, acknowledged_by=NULL,"
                    " last_reconcile_clean_at=NULL, state_version=state_version+1,"
                    " updated_at=clock_timestamp() WHERE id=1"
                )
            )
            conn.execute(text("DELETE FROM reconcile_incidents"))

    _reset()
    yield
    _reset()


class _FakeExec:
    def __init__(self) -> None:
        self.calls: list[OrderIntent] = []

    async def submit_order(self, intent: OrderIntent) -> OrderEvent:
        self.calls.append(intent)
        now = SystemClock().now()
        return OrderEvent(
            event_id=uuid4(),
            trace_id=intent.trace_id,
            order_uuid=db_paper_order_uuid(intent.intent_id),
            intent_id=intent.intent_id,
            idempotency_key=intent.idempotency_key,
            from_status=OrderStatus.SENT,
            to_status=OrderStatus.ACKED,
            account_id=intent.account_id,
            exchange_order_id=f"EX-{uuid4().hex[:10]}",
            order_request_id=str(intent.idempotency_key),
            event_ts=now,
            recv_ts=now,
            mono_ns=time.monotonic_ns(),
            stream_id="fake-exec-db-resolver-test",
        )

    async def cancel_order(
        self, *, account_id: str, order_uuid: UUID, exchange_order_id: str
    ) -> OrderEvent:
        raise RuntimeError("not used")


async def _persist_sample_with_account(engine: Engine, wal: PostgresWalStore, account_id: str):
    _limits, signal, decision, _sub = sample_order(clock=SystemClock())
    sub = build_order_intent_submission(
        signal,
        decision,
        account_id=account_id,
        asset_type=AssetType.EQUITY,
        position_lots=0,
    )
    await wal.save_signal_and_decision(signal, decision)
    card = L2OrderCard(
        signal_id=signal.signal_id,
        account_id=account_id,
        instrument_uid=signal.instrument_uid,
        ticker=signal.ticker,
        direction=signal.direction,
        qty_lots=sub.intent.qty_lots,
        limit_price=sub.intent.limit_price,
        position_effect=sub.intent.position_effect,
    )
    return signal, decision, sub, card


def _tg_update(cb_data: str, *, user_id: int, chat_id: int) -> dict[str, Any]:
    return {
        "update_id": 1,
        "callback_query": {
            "id": f"cq-{uuid4().hex[:12]}",
            "from": {"id": user_id, "is_bot": False, "first_name": "T"},
            "message": {"message_id": 77, "chat": {"id": chat_id, "type": "private"}},
            "data": cb_data,
        },
    }


def test_db_order_bundle_resolver_and_multi_user_identity(
    app_engine: Engine, owner_engine: Engine
) -> None:
    async def run() -> None:
        clock = SystemClock()
        limits = default_risk_limits()
        acct = f"ACC-DBRES-{uuid4().hex[:8]}"
        wal = PostgresWalStore(app_engine, limits=limits, clock=clock)

        signal1, decision1, sub1, card1 = await _persist_sample_with_account(app_engine, wal, acct)
        _signal2, _decision2, _sub2, card2 = await _persist_sample_with_account(
            app_engine, wal, acct
        )

        past = clock.now() - timedelta(minutes=20)
        s_exp_past = signal1.model_copy(
            update={
                "signal_id": uuid4(),
                "generated_at": past - timedelta(seconds=5),
                "data_asof": past - timedelta(seconds=10),
                "valid_until": clock.now() + timedelta(minutes=10),
            }
        )
        d_exp_past = decision1.model_copy(
            update={
                "decision_id": uuid4(),
                "signal_id": s_exp_past.signal_id,
                "decided_at": past,
            }
        )
        await wal.save_signal_and_decision(s_exp_past, d_exp_past)

        resolver = make_db_order_bundle_resolver(app_engine, account_id=acct)
        b1 = resolver(signal1.signal_id, card1.approval_hash())
        assert b1 is not None
        assert b1.intent.intent_id == sub1.intent.intent_id
        assert b1.intent.idempotency_key == sub1.intent.idempotency_key
        assert b1.lineage == sub1.lineage
        assert b1.decision.decision_id == decision1.decision_id

        assert resolver(uuid4(), card1.approval_hash()) is None
        assert resolver(signal1.signal_id, "0" * 64) is None
        wrong_acct_resolver = make_db_order_bundle_resolver(app_engine, account_id="WRONG-ACCOUNT")
        assert wrong_acct_resolver(signal1.signal_id, card1.approval_hash()) is None

        expired_card_hash = compute_order_approval_hash(
            instrument_uid=s_exp_past.instrument_uid,
            direction=s_exp_past.direction,
            qty_lots=d_exp_past.qty_lots,
            limit_price=d_exp_past.limit_price,
            account_id=acct,
            signal_id=s_exp_past.signal_id,
        )
        assert resolver(s_exp_past.signal_id, expired_card_hash) is None

        exec_stub = _FakeExec()
        ems = EmsController(
            executor=exec_stub,
            wal_store=wal,
            approval_consumer=EngineL2ApprovalConsumer(app_engine),
            clock=clock,
            l2_identity=(1, 1),
        )
        cfg = TelegramL2Config(
            allowed_user_ids=frozenset({USER_1, USER_2}),
            allowed_chat_ids=frozenset({CHAT_1, CHAT_2}),
        )
        service = build_telegram_l2_service_for_ems(app_engine, cfg, ems, account_id=acct)

        issued1 = await service.issue_approval(card=card1, user_id=USER_1, chat_id=CHAT_1)
        issued2 = await service.issue_approval(card=card2, user_id=USER_2, chat_id=CHAT_2)
        o1 = await service.process_callback(
            _tg_update(issued1.callback_data, user_id=USER_1, chat_id=CHAT_1),
            account_id=acct,
        )
        o2 = await service.process_callback(
            _tg_update(issued2.callback_data, user_id=USER_2, chat_id=CHAT_2),
            account_id=acct,
        )
        assert o1.status == "APPROVED_AND_SUBMITTED", o1
        assert o2.status == "APPROVED_AND_SUBMITTED", o2
        assert len(exec_stub.calls) == 2

        with owner_engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT nonce, used_at, consumed_by_intent_id FROM autonomy_approvals"
                    " WHERE nonce IN (:n1, :n2)"
                ),
                {"n1": issued1.nonce, "n2": issued2.nonce},
            ).all()
        assert len(rows) == 2
        for r in rows:
            assert r[1] is not None and r[2] is not None
        consumed_ids = {str(r[2]) for r in rows}
        assert consumed_ids == {
            str(sub1.intent.intent_id),
            str(_sub2.intent.intent_id),
        }

        now = clock.now()
        flat_sig = Signal(
            signal_id=uuid4(),
            strategy_id="flat_test",
            code_version="0123456789abcdef",
            source=SignalSource.QUANT_RULE,
            instrument_uid=signal1.instrument_uid,
            ticker=signal1.ticker,
            class_code=signal1.class_code,
            direction=Direction.FLAT,
            horizon_seconds=3600,
            generated_at=now - timedelta(seconds=2),
            data_asof=now - timedelta(seconds=3),
            valid_until=now + timedelta(minutes=10),
            ref_price=Decimal("100"),
            risk_budget_rub=Decimal("1000"),
        )
        flat_dec = RiskDecision(
            decision_id=uuid4(),
            trace_id="flat-dec-trace-0001",
            signal_id=flat_sig.signal_id,
            approved=True,
            rule_codes=[],
            qty_lots=1,
            limit_price=Decimal("100"),
            position_effect=PositionEffect.OPEN,
            limits_sha256=decision1.limits_sha256,
            state_hash="c" * 64,
            kill_switch=KillSwitchMode.NORMAL,
            autonomy=AutonomyLevel.L2,
            decided_at=now,
        )
        await wal.save_signal_and_decision(flat_sig, flat_dec)
        assert resolver(flat_sig.signal_id, "0" * 64) is None

        sq_engine = create_engine("sqlite://")
        try:
            bad_resolver = make_db_order_bundle_resolver(sq_engine, account_id=acct)
            assert bad_resolver(signal1.signal_id, card1.approval_hash()) is None
        finally:
            sq_engine.dispose()

    asyncio.run(run())


def test_paper_quote_matcher_fills_and_expiry_on_live_db(app_engine: Engine) -> None:
    async def run() -> None:
        clock = VirtualClock(
            datetime.now(UTC) - timedelta(minutes=1), initial_mono_ns=10_000_000_000
        )
        limits = default_risk_limits()
        acct = f"ACC-MATCH-{uuid4().hex[:8]}"
        uid = f"uid-matcher-{uuid4().hex[:10]}"
        ledger = PostgresLedgerStore(app_engine)
        await ledger.record_cash_entry(
            CashLedgerEntry(
                entry_id=deterministic_cash_entry_id(f"matcher-deposit:{acct}"),
                trace_id=deterministic_uuid("ledger", f"matcher-dep-tr:{acct}").hex,
                account_id=acct,
                entry_type=CashEntryType.CASH_DEPOSIT,
                amount_rub=Decimal("1000000"),
                settlement_date=clock.now().date(),
                effective_ts=clock.now(),
            )
        )
        wal = PostgresWalStore(app_engine, limits=limits, clock=clock)
        exec_paper = DbPaperExecutor(clock=clock)
        matcher = PaperQuoteMatcher(
            executor=exec_paper,
            wal_store=wal,
            ledger_store=ledger,
            limits=limits,
            matching_contexts={
                uid: MatchingInstrumentContext(
                    instrument_uid=uid,
                    lot_size=10,
                    tick=Decimal("0.01"),
                    adv_shares=Decimal("10000000"),
                    sigma_day_bps=Decimal("50"),
                )
            },
            lot_sizes={uid: 10},
            clock=clock,
            settlement_date_for=lambda _dt: date(2030, 1, 1),
        )
        _l1, sig1, dec1, _s1 = sample_order(clock=clock)
        _l2, sig2, dec2, _s2 = sample_order(clock=clock)
        uid2 = f"uid-matcher2-{uuid4().hex[:10]}"
        sig1 = sig1.model_copy(
            update={
                "instrument_uid": uid,
                "ticker": "MTCH",
                "valid_until": clock.now() + timedelta(minutes=5),
            }
        )
        dec1 = dec1.model_copy(
            update={
                "limit_price": Decimal("101"),
                "qty_lots": 2,
                "autonomy": AutonomyLevel.L3,
                "limits_sha256": compute_limits_sha256_local(limits),
            }
        )
        sig2 = sig2.model_copy(
            update={
                "instrument_uid": uid2,
                "ticker": "MTC2",
                "valid_until": clock.now() + timedelta(minutes=5),
            }
        )
        dec2 = dec2.model_copy(
            update={
                "signal_id": sig2.signal_id,
                "limit_price": Decimal("50"),
                "qty_lots": 2,
                "autonomy": AutonomyLevel.L3,
                "limits_sha256": compute_limits_sha256_local(limits),
            }
        )
        sub1 = build_order_intent_submission(
            sig1, dec1, account_id=acct, asset_type=AssetType.EQUITY, position_lots=0
        )
        sub2 = build_order_intent_submission(
            sig2,
            dec2,
            account_id=acct,
            asset_type=AssetType.EQUITY,
            position_lots=0,
            intent_ttl_seconds=10,
        )
        with app_engine.begin() as conn:
            for u, t in ((uid, "MTCH"), (uid2, "MTC2")):
                conn.execute(
                    text(
                        "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type)"
                        " VALUES (:u, :t, 'TQBR', 'EQUITY') ON CONFLICT (instrument_uid) DO NOTHING"
                    ),
                    {"u": u, "t": t},
                )
        await wal.save_signal_and_decision(sig1, dec1)
        await wal.save_signal_and_decision(sig2, dec2)
        ems = EmsController(
            executor=exec_paper,
            wal_store=wal,
            approval_consumer=None,
            clock=clock,
        )
        r1 = await ems.submit(signal=sig1, decision=dec1, intent=sub1.intent)
        assert r1.outcome == "EXECUTED_PATH"
        r2 = await ems.submit(signal=sig2, decision=dec2, intent=sub2.intent)
        assert r2.outcome == "EXECUTED_PATH"

        q_now = clock.now()
        quote = QuoteEvent(
            instrument_uid=uid,
            ticker="MTCH",
            class_code="TQBR",
            bid_price=Decimal("99.5"),
            ask_price=Decimal("100.0"),
            bid_lots=1000,
            ask_lots=1000,
            last_price=Decimal("99.8"),
            trading_status="SECURITY_TRADING_STATUS_NORMAL_TRADING",
            session_profile=SessionProfileName.MAIN,
            orderbook_consistent=True,
            recv_ts=q_now,
            mono_ns=clock.monotonic_ns(),
            stream_id="matcher-test-quote",
            trace_id="matcher-quote-0001",
            ingest_seq=1,
        )
        assert (
            await matcher.match_on_quote(quote.model_copy(update={"orderbook_consistent": False}))
            == 0
        )
        assert (
            await matcher.match_on_quote(quote.model_copy(update={"instrument_uid": "other-uid"}))
            == 0
        )
        n = await matcher.match_on_quote(quote)
        assert n >= 1
        assert matcher.fills_persisted_total >= 1
        pos_lots = await ledger.position_lots(acct, uid)
        assert pos_lots > 0

        clock.advance(timedelta(seconds=20))
        q_after = quote.model_copy(update={"recv_ts": clock.now(), "mono_ns": clock.monotonic_ns()})
        n2 = await matcher.match_on_quote(q_after)
        assert n2 == 0
        assert matcher.expired_orders_total >= 1

    asyncio.run(run())


def compute_limits_sha256_local(limits: Any) -> str:
    from moex_agent.risk.limits import compute_limits_sha256

    return compute_limits_sha256(limits)


class _StaticBroker:
    def __init__(self, account_id: str, cash_rub: Decimal) -> None:
        self.account_id = account_id
        self.cash_rub = cash_rub
        self.fail = False

    async def fetch_positions(self, account_id: str) -> list[BrokerPositionView]:
        if self.fail:
            raise RuntimeError("simulated broker unavailable")
        return []

    async def fetch_cash(self, account_id: str) -> BrokerCashView:
        if self.fail:
            raise RuntimeError("simulated broker unavailable")
        return BrokerCashView(
            account_id=self.account_id,
            total_cash_rub=self.cash_rub,
            free_cash_rub=self.cash_rub,
            reserved_for_orders_rub=Decimal("0"),
            liquid_portfolio_rub=self.cash_rub,
        )

    async def fetch_open_orders(self, account_id: str) -> list[BrokerOpenOrderView]:
        if self.fail:
            raise RuntimeError("simulated broker unavailable")
        return []


def _daemon_events(uid: str, count: int = 40) -> list[BarEvent | QuoteEvent]:
    t0 = datetime.now(UTC) - timedelta(minutes=count + 2)
    events: list[BarEvent | QuoteEvent] = []
    price = Decimal("100")
    pattern = [
        Decimal("2"),
        Decimal("2"),
        Decimal("2"),
        Decimal("-3"),
        Decimal("-2"),
        Decimal("1"),
        Decimal("2"),
        Decimal("1"),
    ]
    seq = 1
    for i in range(count):
        price = max(Decimal("10"), price + pattern[i % len(pattern)])
        st = t0 + timedelta(minutes=i)
        en = st + timedelta(minutes=1)
        av = en + timedelta(seconds=1)
        q_ts = av - timedelta(milliseconds=500)
        mono = int((q_ts - t0).total_seconds() * 1_000_000_000) + 10_000_000_000
        events.append(
            QuoteEvent(
                instrument_uid=uid,
                ticker="PDMN",
                class_code="TQBR",
                bid_price=price - Decimal("0.05"),
                ask_price=price + Decimal("0.05"),
                bid_lots=5000,
                ask_lots=5000,
                last_price=price,
                trading_status="SECURITY_TRADING_STATUS_NORMAL_TRADING",
                session_profile=SessionProfileName.MAIN,
                orderbook_consistent=True,
                recv_ts=q_ts,
                mono_ns=mono,
                stream_id="pd-test-quotes",
                trace_id=f"pdq-{i:06d}",
                ingest_seq=seq,
            )
        )
        seq += 1
        events.append(
            BarEvent(
                instrument_uid=uid,
                ticker="PDMN",
                class_code="TQBR",
                timeframe="1m",
                start_ts=st,
                end_ts=en,
                available_ts=av,
                open=price - Decimal("0.5"),
                high=price + Decimal("0.5"),
                low=price - Decimal("1"),
                close=price,
                volume_lots=50000,
                is_stale=False,
                trace_id=f"pdb-{i:06d}",
                recv_ts=av,
                mono_ns=mono + 500_000_000,
                stream_id="pd-test-bars",
                ingest_seq=seq,
            )
        )
        seq += 1
    return events


def test_paper_daemon_health_reconcile_and_stop_modes(
    app_engine: Engine, owner_engine: Engine
) -> None:
    async def run() -> None:
        limits = default_risk_limits()
        acct = f"ACC-PDMN-{uuid4().hex[:8]}"
        uid = f"uid-pdmn-{uuid4().hex[:10]}"
        cash_init = Decimal("1000000")
        risk_spec = InstrumentRiskSpec(
            instrument_uid=uid,
            sector="tech",
            lot_size=10,
            tick=Decimal("0.01"),
        )
        svc = StrategyEngineService(
            app_engine,
            account_id=acct,
            instruments={uid: risk_spec},
            limits=limits,
            start_time=datetime.now(UTC) - timedelta(hours=2),
            initial_nav_rub=cash_init,
            code_version="paper-daemon-test-v1",
            service_id=f"pd-svc-{uuid4().hex[:8]}",
            autonomy=AutonomyLevel.L2,
            timeframe="1m",
            strategy=BaselineStrategy(
                BaselineParams(
                    trend_sma_window=12,
                    exit_sma_window=5,
                    rsi_period=5,
                    atr_period=5,
                    pullback_lookback=2,
                )
            ),
        )
        ledger = PostgresLedgerStore(app_engine)
        await ledger.record_cash_entry(
            CashLedgerEntry(
                entry_id=deterministic_cash_entry_id(f"pd-init-deposit:{acct}"),
                trace_id=deterministic_uuid("ledger", f"pd-dep-tr:{acct}").hex,
                account_id=acct,
                entry_type=CashEntryType.CASH_DEPOSIT,
                amount_rub=cash_init,
                settlement_date=datetime.now(UTC).date(),
                effective_ts=datetime.now(UTC) - timedelta(minutes=5),
            )
        )
        broker = _StaticBroker(acct, cash_init)
        rec_runner = PeriodicReconcileRunner(
            app_engine,
            broker=broker,  # type: ignore[arg-type]
            account_id=acct,
            limits=limits,
            interval_seconds=0.3,
        )
        daemon = PaperDaemon(
            svc,
            health_interval_seconds=0.2,
            reconcile_runner=rec_runner,
            run_for_seconds=2.8,
        )

        async def src() -> AsyncIterator[BarEvent | QuoteEvent]:
            for ev in _daemon_events(uid, 45):
                yield ev
                await asyncio.sleep(0.01)

        res = await daemon.run(src(), asyncio.Event())
        assert res.stopped_by == "duration_limit", res
        assert res.failed_tasks == [], res.failed_tasks
        assert res.processed_bars >= 40
        assert res.processed_quotes >= 40
        assert res.health_snapshots_published >= 2
        assert res.reconcile_runs_completed >= 1, res
        assert res.reconcile_clean_runs >= 1

        broker.fail = True
        external_stop = asyncio.Event()
        daemon2 = PaperDaemon(
            svc,
            health_interval_seconds=0.2,
            reconcile_runner=rec_runner,
        )

        async def trigger_stop() -> None:
            await asyncio.sleep(1.3)
            external_stop.set()

        res2, _ = await asyncio.gather(daemon2.run(None, external_stop), trigger_stop())
        assert res2.stopped_by == "stop_event"
        assert res2.failed_tasks == []
        assert res2.reconcile_broker_unavailable_skips >= 1

        with owner_engine.connect() as conn:
            health_cnt = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM audit_log WHERE event_type = 'runtime_health_snapshot'"
                    )
                ).scalar_one()
            )
            last_rec = conn.execute(
                text("SELECT last_reconcile_clean_at FROM kill_switch_state WHERE id = 1")
            ).scalar_one()
            unavail_audit = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM audit_log WHERE event_type = 'reconcile_broker_unavailable'"
                    )
                ).scalar_one()
            )
        assert health_cnt >= 3
        assert last_rec is not None
        assert unavail_audit >= 1

        svc3 = StrategyEngineService(
            app_engine,
            account_id=f"ACC-PDMN-EXH-{uuid4().hex[:6]}",
            instruments={uid: risk_spec},
            limits=limits,
            start_time=datetime.now(UTC),
            initial_nav_rub=cash_init,
            code_version="paper-daemon-test-v1",
            service_id=f"pd-exh-{uuid4().hex[:8]}",
            timeframe="1m",
        )
        daemon3 = PaperDaemon(svc3, health_interval_seconds=5.0, stop_when_source_exhausted=True)

        async def tiny_src() -> AsyncIterator[BarEvent | QuoteEvent]:
            for ev in _daemon_events(uid, 3):
                yield ev

        res3 = await asyncio.wait_for(daemon3.run(tiny_src(), asyncio.Event()), timeout=15.0)
        assert res3.stopped_by == "source_exhausted"
        assert res3.failed_tasks == []

    asyncio.run(run())


def test_outbox_l2_card_handler_db_dedup_and_revoke(
    app_engine: Engine, owner_engine: Engine
) -> None:
    async def run() -> None:
        with owner_engine.begin() as conn:
            conn.execute(text("DELETE FROM autonomy_approvals"))
            conn.execute(text("DELETE FROM outbox_events"))

        limits = default_risk_limits()
        acct = f"ACC-L2OUT-{uuid4().hex[:8]}"
        clock = SystemClock()
        wal = PostgresWalStore(app_engine, limits=limits, clock=clock)
        s1, d1, _sub1, _card1 = await _persist_sample_with_account(app_engine, wal, acct)

        sent_payloads: list[dict[str, Any]] = []
        fail_send = {"on": False}

        async def tg_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/getUpdates"):
                await asyncio.sleep(0.05)
                return httpx.Response(200, json={"ok": True, "result": []})
            if request.url.path.endswith("/sendMessage"):
                if fail_send["on"]:
                    return httpx.Response(
                        500, json={"ok": False, "description": "simulated Telegram outage"}
                    )
                body = json.loads(request.content.decode("utf-8"))
                sent_payloads.append(body)
                return httpx.Response(
                    200,
                    json={"ok": True, "result": {"message_id": len(sent_payloads)}},
                )
            return httpx.Response(200, json={"ok": True, "result": True})

        cfg = TelegramL2Config(
            allowed_user_ids=frozenset({USER_1}),
            allowed_chat_ids=frozenset({CHAT_1}),
            bot_token=SecretStr("unit-l2-outbox-token"),
        )
        bot_client = TelegramBotApiClient(
            cfg, client=httpx.AsyncClient(transport=httpx.MockTransport(tg_handler))
        )
        exec_stub = _FakeExec()
        ems = EmsController(
            executor=exec_stub,
            wal_store=wal,
            approval_consumer=EngineL2ApprovalConsumer(app_engine),
            clock=clock,
        )
        tg_service = build_telegram_l2_service_for_ems(app_engine, cfg, ems, account_id=acct)

        s_rej = s1.model_copy(update={"signal_id": uuid4()})
        d_rej = RiskDecision(
            decision_id=uuid4(),
            trace_id="l2out-rej-trace-001",
            signal_id=s_rej.signal_id,
            approved=False,
            rule_codes=["RISK_TEST_VETO"],
            qty_lots=0,
            limit_price=None,
            position_effect=PositionEffect.OPEN,
            limits_sha256=d1.limits_sha256,
            state_hash="d" * 64,
            kill_switch=KillSwitchMode.NORMAL,
            autonomy=AutonomyLevel.L2,
            decided_at=clock.now(),
        )
        await wal.save_signal_and_decision(s_rej, d_rej)

        def _ins_outbox(sig: Signal, dec: RiskDecision, tag: str) -> None:
            with app_engine.begin() as conn:
                insert_outbox_event_sql(
                    conn,
                    topic=DECISION_OUTBOX_TOPIC,
                    message_key=str(sig.signal_id),
                    payload={
                        "signal": sig.model_dump(mode="json"),
                        "decision": dec.model_dump(mode="json"),
                    },
                    dedup_key=f"unit-l2out-{tag}",
                )

        _ins_outbox(s1, d1, f"ok-{s1.signal_id}")
        _ins_outbox(s_rej, d_rej, f"rej-{s_rej.signal_id}")

        svc = StrategyEngineService(
            app_engine,
            account_id=acct,
            instruments={
                s1.instrument_uid: InstrumentRiskSpec(
                    instrument_uid=s1.instrument_uid,
                    sector="tech",
                    lot_size=10,
                    tick=Decimal("0.01"),
                )
            },
            limits=limits,
            start_time=clock.now(),
            initial_nav_rub=Decimal("1000000"),
            code_version="paper-daemon-test-v1",
            service_id=f"pd-outbox-{uuid4().hex[:8]}",
        )
        daemon = PaperDaemon(
            svc,
            health_interval_seconds=1.0,
            telegram_service=tg_service,
            telegram_client=bot_client,
            l2_card_recipients=[(USER_1, CHAT_1), (999_999, CHAT_1)],
            run_for_seconds=2.5,
        )
        res = await daemon.run(None, asyncio.Event())
        assert res.stopped_by == "duration_limit"
        assert res.failed_tasks == []
        assert res.telegram_poller_enabled is True
        assert res.outbox_dispatcher_enabled is True
        assert len(sent_payloads) == 1, (sent_payloads, daemon.l2_dispatch_stats)
        assert daemon.l2_dispatch_stats is not None
        assert daemon.l2_dispatch_stats.cards_sent == 1
        assert daemon.l2_dispatch_stats.skipped_not_executable >= 1
        assert daemon.l2_dispatch_stats.skipped_whitelist >= 1
        assert daemon.outbox_consumer is not None
        assert daemon.outbox_consumer.processed_count >= 2

        handler, stats = build_l2_outbox_card_handler(
            app_engine,
            tg_service,
            bot_client,
            account_id=acct,
            recipients=[(USER_1, CHAT_1)],
        )
        approved_payload = {
            "signal": s1.model_dump(mode="json"),
            "decision": d1.model_dump(mode="json"),
        }
        await handler(
            OutboxMessage(outbox_id=10, topic=DECISION_OUTBOX_TOPIC, payload=approved_payload)
        )
        assert stats.skipped_duplicate == 1
        assert len(sent_payloads) == 1

        expired_sig = s1.model_copy(
            update={
                "signal_id": uuid4(),
                "generated_at": clock.now() - timedelta(minutes=10),
                "data_asof": clock.now() - timedelta(minutes=11),
                "valid_until": clock.now() - timedelta(minutes=5),
            }
        )
        expired_dec = d1.model_copy(update={"signal_id": expired_sig.signal_id})
        await handler(
            OutboxMessage(
                outbox_id=11,
                topic=DECISION_OUTBOX_TOPIC,
                payload={
                    "signal": expired_sig.model_dump(mode="json"),
                    "decision": expired_dec.model_dump(mode="json"),
                },
            )
        )
        assert stats.skipped_expired == 1

        fail_send["on"] = True
        s_fail, d_fail, _subf, _cardf = await _persist_sample_with_account(app_engine, wal, acct)
        await handler(
            OutboxMessage(
                outbox_id=12,
                topic=DECISION_OUTBOX_TOPIC,
                payload={
                    "signal": s_fail.model_dump(mode="json"),
                    "decision": d_fail.model_dump(mode="json"),
                },
            )
        )
        assert stats.cards_send_failed == 1
        with owner_engine.connect() as conn:
            rev_row = conn.execute(
                text("SELECT used_at FROM autonomy_approvals WHERE signal_id = :sid"),
                {"sid": s_fail.signal_id},
            ).first()
        assert rev_row is not None and rev_row[0] is not None

        await bot_client.aclose()

    asyncio.run(run())


def test_watchdog_cli_delivers_and_records_telegram_alert_state(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    owner_engine: Engine,
    pd_databases: dict[str, str],
) -> None:
    env_db = "UNIT_TEST_WATCHDOG_DB_URL"
    env_tok = "UNIT_TEST_WATCHDOG_TG_TOKEN"
    token_val = "watchdog-test-token-123456"
    monkeypatch.setenv(env_db, pd_databases["app_sa_url"])
    monkeypatch.setenv(env_tok, token_val)

    sent: list[tuple[int, str]] = []

    def ok_send(self: TelegramBotApiClient, chat_id: int, text_value: str) -> None:
        sent.append((chat_id, text_value))

    monkeypatch.setattr(TelegramBotApiClient, "send_message_sync", ok_send)
    rc1 = watchdog_main(
        [
            "--once",
            "--main-session-active",
            "--threshold-seconds",
            "0.0001",
            "--database-url-env",
            env_db,
            "--alert-telegram-chat-id",
            str(CHAT_1),
            "--telegram-token-env",
            env_tok,
        ]
    )
    cap1 = capsys.readouterr()
    assert rc1 == 0
    lines1 = [ln for ln in cap1.out.splitlines() if ln.strip().startswith("{")]
    assert lines1
    data1 = json.loads(lines1[-1])
    assert data1["triggered"] is True
    assert data1["alert_delivered"] is True
    assert len(sent) == 1 and sent[0][0] == CHAT_1
    assert token_val not in cap1.out and token_val not in cap1.err

    with owner_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE kill_switch_state SET mode='NORMAL', trigger_class='NONE',"
                " trigger_code='TEST_RESET2', cooldown_until=NULL, state_version=state_version+1,"
                " updated_at=clock_timestamp() WHERE id=1"
            )
        )

    def fail_send(self: TelegramBotApiClient, chat_id: int, text_value: str) -> None:
        raise TelegramL2Error("TELEGRAM_API_REJECTED", "401 unauthorized")

    monkeypatch.setattr(TelegramBotApiClient, "send_message_sync", fail_send)
    rc2 = watchdog_main(
        [
            "--once",
            "--main-session-active",
            "--threshold-seconds",
            "0.0001",
            "--database-url-env",
            env_db,
            "--alert-telegram-chat-id",
            str(CHAT_1),
            "--telegram-token-env",
            env_tok,
        ]
    )
    cap2 = capsys.readouterr()
    assert rc2 == 0
    lines2 = [ln for ln in cap2.out.splitlines() if ln.strip().startswith("{")]
    data2 = json.loads(lines2[-1])
    assert data2["triggered"] is True
    assert data2["alert_delivered"] is False
    assert data2["alert_error"] == "TelegramL2Error"
    assert token_val not in cap2.out
    with owner_engine.connect() as conn:
        mode = conn.execute(text("SELECT mode FROM kill_switch_state WHERE id = 1")).scalar_one()
    assert str(mode) == "HALT_NEW"


def test_run_strategy_daemon_cli_subprocess_end_to_end(
    pd_databases: dict[str, str], owner_engine: Engine
) -> None:
    import subprocess
    import sys

    acct = f"ACC-CLIDAEMON-{uuid4().hex[:8]}"
    ticker = f"CD{uuid4().hex[:4].upper()}"
    uid = f"uid-clidaemon-{uuid4().hex[:10]}"
    env = os.environ.copy()
    env["DATABASE_URL"] = pd_databases["owner_sa_url"]
    env["TRADING_ENV"] = "paper"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    base_args = [
        sys.executable,
        str(ROOT / "scripts" / "run_strategy_daemon.py"),
        "--account-id",
        acct,
        "--ticker",
        ticker,
        "--class-code",
        "TQBR",
        "--instrument-uid",
        uid,
        "--lot-size",
        "10",
        "--tick",
        "0.01",
        "--run-seconds",
        "3.5",
        "--quote-interval-ms",
        "150",
        "--health-interval-seconds",
        "1.0",
    ]
    p1 = subprocess.run(
        base_args, cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60
    )
    assert p1.returncode == 0, p1.stderr[-1500:]
    j1 = json.loads(p1.stdout)
    assert j1["failed_tasks"] == []
    assert j1["stopped_by"] == "duration_limit"
    assert j1["processed_bars"] > 0 and j1["processed_quotes"] > 0
    assert j1["health_snapshots_published"] >= 1

    p2 = subprocess.run(
        base_args, cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60
    )
    assert p2.returncode == 0, p2.stderr[-1500:]
    with owner_engine.connect() as conn:
        cash_sum = conn.execute(
            text("SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger WHERE account_id = :a"),
            {"a": acct},
        ).scalar_one()
        bars_cnt = conn.execute(
            text("SELECT count(*) FROM bars WHERE instrument_uid = :u"), {"u": uid}
        ).scalar_one()
    assert Decimal(str(cash_sum)) == Decimal("1000000")
    assert int(bars_cnt) > 0
