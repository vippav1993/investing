from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import grpc
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql as pgsql
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from tests.db.test_phase1_persistence import sample_order

from moex_agent.brokers.tinvest.execution import TInvestSandboxExecutionAdapter
from moex_agent.brokers.tinvest.gen import (
    common_pb2,
    orders_pb2,
    orders_pb2_grpc,
    sandbox_pb2_grpc,
)
from moex_agent.brokers.tinvest.streams import (
    PostgresOrderStreamIngestor,
    StreamMapperError,
    StreamSeqGate,
    decide_order_id_history_kind,
)
from moex_agent.brokers.tinvest.transport import GrpcAioTransport, decimal_to_quotation
from moex_agent.core.audit import verify_audit_chain
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import OrderStatus, SessionProfileName
from moex_agent.core.ports import BrokerPositionView
from moex_agent.core.time import SystemClock, VirtualClock, quote_age_ms
from moex_agent.execution.approvals_db import EngineL2ApprovalConsumer
from moex_agent.execution.ems import EmsController
from moex_agent.execution.ledger_store import PostgresLedgerStore
from moex_agent.execution.retry_policy import classify_retry
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.oms.state_machine import can_transition
from moex_agent.risk.approvals import compute_order_approval_hash
from moex_agent.runtime.reconcile_loop import PeriodicReconcileRunner
from moex_agent.runtime.tcp_fault_proxy import TcpFaultProxy

pytestmark = pytest.mark.integration

USER_ID = 998877
CHAT_ID = 776655


@pytest.fixture()
def pg_databases(admin_db_params: dict[str, object]) -> Iterator[dict[str, str]]:
    root = Path(__file__).resolve().parents[2]

    def dsn(dbname: str, user: str, password: str) -> str:
        return (
            f"host={admin_db_params['host']} port={admin_db_params['port']} "
            f"user={user} password={password} dbname={dbname} connect_timeout=5"
        )

    suffix = uuid4().hex[:10]
    test_db = f"moex_chaos_{suffix}"
    app_role = f"moex_chapp_{suffix}"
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


def _ts(dt: datetime) -> common_pb2.Timestamp:
    from google.protobuf.timestamp_pb2 import Timestamp

    t = Timestamp()
    t.FromDatetime(dt.astimezone(UTC))
    return t


def _money(value: str) -> common_pb2.MoneyValue:
    q = decimal_to_quotation(Decimal(value))
    return common_pb2.MoneyValue(currency="rub", units=q.units, nano=q.nano)


def _verify_audit(engine: Engine) -> int:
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
    return len(rows)


async def _insert_l2_nonce(
    wal: PostgresWalStore, signal: Any, decision: Any, intent: Any, nonce: UUID
) -> None:
    await wal.save_signal_and_decision(signal, decision)
    engine = wal.engine
    oh = compute_order_approval_hash(
        instrument_uid=intent.instrument_uid,
        direction=signal.direction,
        qty_lots=intent.qty_lots,
        limit_price=intent.limit_price,
        account_id=intent.account_id,
        signal_id=signal.signal_id,
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO autonomy_approvals ("
                " nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at"
                ") VALUES (:n, :u, :c, :oh, :sid, statement_timestamp(),"
                " statement_timestamp() + interval '60 seconds')"
            ),
            {"n": nonce, "u": USER_ID, "c": CHAT_ID, "oh": oh, "sid": signal.signal_id},
        )


async def _prepare_order_bundle(
    app_engine: Engine, clock: Any
) -> tuple[Any, Any, Any, Any, PostgresWalStore, PostgresLedgerStore]:
    limits, signal, decision, submission = sample_order(clock=clock)  # type: ignore[arg-type]
    wal = PostgresWalStore(app_engine, limits=limits, clock=clock)
    ledger = PostgresLedgerStore(app_engine)
    with app_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type)"
                " VALUES (:uid, :t, :cc, 'EQUITY') ON CONFLICT (instrument_uid) DO NOTHING"
            ),
            {"uid": signal.instrument_uid, "t": signal.ticker, "cc": signal.class_code},
        )
        conn.execute(
            text(
                "INSERT INTO instrument_params_history ("
                " instrument_uid, valid_from, valid_to, lot_size, min_price_increment, currency,"
                " short_allowed, source, available_ts"
                ") VALUES (:uid, :vf, NULL, 10, 0.01, 'RUB', FALSE, 'chaos-test', :av)"
                " ON CONFLICT DO NOTHING"
            ),
            {
                "uid": signal.instrument_uid,
                "vf": signal.generated_at - timedelta(days=5),
                "av": signal.generated_at - timedelta(days=5),
            },
        )
    return limits, signal, decision, submission, wal, ledger


def _record_sent_sync(engine: Engine, intent: Any, order_uuid: UUID) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE orders SET status = 'SENT', updated_at = now() WHERE order_uuid = :u"),
            {"u": order_uuid},
        )


class _FakeBrokerServicer(sandbox_pb2_grpc.SandboxServiceServicer):
    def __init__(self, backend: dict[str, Any]) -> None:
        self.b = backend

    async def PostSandboxOrder(self, request, context):  # noqa: N802 - proto method name
        self.b["post_calls"] += 1
        md = dict(context.invocation_metadata())
        self.b["saw_auth_header"] = "authorization" in md

        existing = self.b["by_request_id"].get(request.order_id)
        if existing is not None and self.b.get("duplicate_30057_on_repeat", False):
            await context.abort(
                grpc.StatusCode.ALREADY_EXISTS, f"30057 duplicate order {request.order_id}"
            )
        if existing is not None and not self.b.get("force_new_on_repeat", False):
            return self.b["_response_for"](existing)

        ex_id = f"EX-{1000 + self.b['post_calls']}"
        qty_lots = int(request.quantity)
        direction = request.direction
        side_str = "BUY" if direction == orders_pb2.ORDER_DIRECTION_BUY else "SELL"
        order = {
            "exchange_id": ex_id,
            "request_id": request.order_id,
            "account_id": request.account_id,
            "instrument_uid": request.instrument_id,
            "direction": direction,
            "side_str": side_str,
            "qty_lots": qty_lots,
            "filled_lots": 0,
            "price": Decimal(request.price.units) + Decimal(request.price.nano) / Decimal("1e9"),
            "status": orders_pb2.EXECUTION_REPORT_STATUS_NEW,
            "trades": [],
        }
        self.b["orders_by_ex"][ex_id] = order
        self.b["by_request_id"][request.order_id] = order

        if self.b.get("auto_fill_on_post", False):
            self.b["_fill_order"](order, max(1, qty_lots // 2))

        if self.b.get("hold_ack_event") is not None:
            self.b["fill_pushed_event"].set()
            await self.b["hold_ack_event"].wait()

        if self.b.get("abort_unavailable_after_accept", False):
            await context.abort(grpc.StatusCode.UNAVAILABLE, "connection reset after PostOrder")

        delay = self.b.get("post_response_delay_s", 0.0)
        if delay > 0:
            await asyncio.sleep(delay)
        return self.b["_response_for"](order)

    async def CancelSandboxOrder(self, request, context):  # noqa: N802
        self.b["cancel_calls"] += 1
        order = self.b["orders_by_ex"].get(request.order_id)
        if order is None:
            await context.abort(grpc.StatusCode.NOT_FOUND, "order not found")
        if order["status"] not in (
            orders_pb2.EXECUTION_REPORT_STATUS_FILL,
            orders_pb2.EXECUTION_REPORT_STATUS_CANCELLED,
        ):
            order["status"] = orders_pb2.EXECUTION_REPORT_STATUS_CANCELLED
        from google.protobuf.timestamp_pb2 import Timestamp

        ts = Timestamp()
        ts.FromDatetime(datetime.now(UTC))
        return orders_pb2.CancelOrderResponse(time=ts)

    async def GetSandboxOrderState(self, request, context):  # noqa: N802
        return self._get_state(request)

    async def GetOrderState(self, request, context):  # noqa: N802
        return self._get_state(request)

    def _get_state(self, request):
        order = None
        if request.order_id_type == orders_pb2.ORDER_ID_TYPE_REQUEST:
            order = self.b["by_request_id"].get(request.order_id)
        if order is None:
            order = self.b["orders_by_ex"].get(request.order_id)
        assert order is not None
        return self.b["_order_state_proto"](order)


class _FakeStreamServicer(orders_pb2_grpc.OrdersStreamServiceServicer):
    def __init__(self, backend: dict[str, Any]) -> None:
        self.b = backend

    async def TradesStream(self, request, context):  # noqa: N802
        if self.b.get("live_trades_queue") is not None:
            q = self.b["live_trades_queue"]
            while True:
                item = await q.get()
                if item is None:
                    break
                yield item
            return
        for item in self.b.get("trades_script", []):
            yield item

    async def OrderStateStream(self, request, context):  # noqa: N802
        for item in self.b.get("order_state_script", []):
            yield item


def _make_backend() -> dict[str, Any]:
    b: dict[str, Any] = {
        "post_calls": 0,
        "cancel_calls": 0,
        "orders_by_ex": {},
        "by_request_id": {},
        "saw_auth_header": False,
    }

    def _response_for(order: dict[str, Any]) -> orders_pb2.PostOrderResponse:
        return orders_pb2.PostOrderResponse(
            order_id=order["exchange_id"],
            execution_report_status=b.get("ack_status_override") or order["status"],
            lots_requested=order["qty_lots"],
            lots_executed=order["filled_lots"],
            order_request_id=order["request_id"],
            instrument_uid=order["instrument_uid"],
        )

    def _fill_order(order: dict[str, Any], lots: int) -> None:
        new_shares = lots * 10
        tr = orders_pb2.OrderTrade(
            trade_id=f"trade-{order['exchange_id']}-{len(order['trades']) + 1}",
            price=decimal_to_quotation(order["price"]),
            quantity=new_shares,
            date_time=_ts(datetime.now(UTC)),
        )
        order["trades"].append(tr)
        order["filled_lots"] += lots
        order["status"] = (
            orders_pb2.EXECUTION_REPORT_STATUS_FILL
            if order["filled_lots"] >= order["qty_lots"]
            else orders_pb2.EXECUTION_REPORT_STATUS_PARTIALLYFILL
        )
        if b.get("live_trades_queue") is not None and b.get("push_to_live_queue", True):
            msg = orders_pb2.TradesStreamResponse(
                order_trades=orders_pb2.OrderTrades(
                    order_id=order["exchange_id"],
                    created_at=_ts(datetime.now(UTC)),
                    direction=order["direction"],
                    account_id=order["account_id"],
                    instrument_uid=order["instrument_uid"],
                    trades=[tr],
                )
            )
            b["live_trades_queue"].put_nowait(msg)

    def _order_state_proto(order: dict[str, Any]) -> orders_pb2.OrderState:
        return orders_pb2.OrderState(
            order_id=order["exchange_id"],
            order_request_id=order["request_id"],
            execution_report_status=order["status"],
            lots_requested=order["qty_lots"],
            lots_executed=order["filled_lots"],
            instrument_uid=order["instrument_uid"],
            direction=order["direction"],
            ticker="SBER",
            class_code="TQBR",
        )

    b["_response_for"] = _response_for
    b["_fill_order"] = _fill_order
    b["_order_state_proto"] = _order_state_proto
    return b


class _FakeOrdersServicer(orders_pb2_grpc.OrdersServiceServicer):
    def __init__(self, backend: dict[str, Any]) -> None:
        self.b = backend

    async def GetOrderState(self, request, context):  # noqa: N802
        return self.b["_order_state_for_request"](request)


async def _start_local_broker(b: dict[str, Any]) -> tuple[Any, int]:
    b["_order_state_for_request"] = _FakeBrokerServicer(b)._get_state
    server = grpc.aio.server()
    sandbox_pb2_grpc.add_SandboxServiceServicer_to_server(_FakeBrokerServicer(b), server)
    orders_pb2_grpc.add_OrdersStreamServiceServicer_to_server(_FakeStreamServicer(b), server)
    orders_pb2_grpc.add_OrdersServiceServicer_to_server(_FakeOrdersServicer(b), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    return server, port


def _make_adapter(
    engine: Engine,
    endpoint: str,
    channel: Any,
    clock: Any,
    timeout_s: float = 0.4,
    allow_statuses: tuple[str, ...] = ("WAL_WRITTEN", "SENT"),
):
    transport = GrpcAioTransport(
        endpoint, SecretStr("sandbox-test-token-not-real"), channel=channel
    )
    wal_guard_seen: list[str] = []

    def wal_guard(intent: Any) -> None:
        with engine.connect() as conn:
            st = conn.execute(
                text("SELECT status FROM orders WHERE intent_id = :iid"),
                {"iid": intent.intent_id},
            ).scalar_one_or_none()
        wal_guard_seen.append(str(st))
        if str(st) not in allow_statuses:
            raise RuntimeError(f"WAL not persisted before broker RPC: {st}")

    adapter = TInvestSandboxExecutionAdapter(
        transport,
        wal_guard=wal_guard,
        tick_for=lambda uid: Decimal("0.01"),
        session_resolver=lambda dt: SessionProfileName.MAIN,
        clock=clock,
        post_timeout_s=timeout_s,
        cancel_timeout_s=timeout_s,
    )
    return adapter, transport, wal_guard_seen


def _ws_event(
    intent: Any, order_uuid: UUID, src: OrderStatus, dst: OrderStatus, at: datetime, clock: Any
):
    from moex_agent.core.messages import OrderEvent

    return OrderEvent(
        event_id=uuid4(),
        trace_id=intent.trace_id,
        order_uuid=order_uuid,
        intent_id=intent.intent_id,
        idempotency_key=intent.idempotency_key,
        from_status=src,
        to_status=dst,
        account_id=intent.account_id,
        event_ts=at,
        recv_ts=at,
        mono_ns=clock.monotonic_ns(),
        stream_id="test-direct",
    )


def test_stream_ingest_lot_size_id_history_commission_dedup_and_external(
    app_engine: Engine, owner_engine: Engine
) -> None:
    clock = SystemClock()

    async def run() -> None:
        # Order 1: real WAL commit + SENT before stream frames arrive.
        _limits, signal, decision, submission, wal, ledger = await _prepare_order_bundle(
            app_engine, clock
        )
        intent = submission.intent
        await wal.save_signal_and_decision(signal, decision)
        await wal.commit_intent(intent, decision, submission.lineage)
        order_uuid = deterministic_uuid("paper", f"order:{intent.intent_id}")
        await wal.record_event(
            _ws_event(
                intent, order_uuid, OrderStatus.WAL_WRITTEN, OrderStatus.SENT, clock.now(), clock
            )
        )

        ingestor = PostgresOrderStreamIngestor(
            app_engine,
            wal_store=wal,
            ledger_store=ledger,
            settlement_date_for=lambda at: at.astimezone(UTC).date() + timedelta(days=1),
            clock=clock,
        )

        now = datetime.now(UTC)
        st_proto = orders_pb2.OrderStateStreamResponse.OrderState(
            order_id="EX-9001",
            order_request_id=str(intent.idempotency_key),
            execution_report_status=orders_pb2.EXECUTION_REPORT_STATUS_PARTIALLYFILL,
            account_id=intent.account_id,
            instrument_uid=intent.instrument_uid,
            lot_size=10,
            currency="rub",
            direction=orders_pb2.ORDER_DIRECTION_BUY,
            created_at=_ts(now - timedelta(seconds=5)),
            trades=[
                orders_pb2.OrderTrade(
                    trade_id="T-1",
                    price=decimal_to_quotation(Decimal("105")),
                    quantity=10,  # 10 shares = 1 lot at lot_size 10 (order qty_lots=2 -> partial)
                    date_time=_ts(now - timedelta(seconds=2)),
                )
            ],
        )

        # Non-whole-lot shares (15 shares with lot_size 10) must fail closed, never rounded.
        bad_st = orders_pb2.OrderStateStreamResponse(
            order_state=orders_pb2.OrderStateStreamResponse.OrderState(
                order_id="EX-9001",
                order_request_id=str(intent.idempotency_key),
                execution_report_status=orders_pb2.EXECUTION_REPORT_STATUS_PARTIALLYFILL,
                account_id=intent.account_id,
                instrument_uid=intent.instrument_uid,
                lot_size=10,
                currency="rub",
                direction=orders_pb2.ORDER_DIRECTION_BUY,
                trades=[
                    orders_pb2.OrderTrade(
                        trade_id="T-bad",
                        price=decimal_to_quotation(Decimal("105")),
                        quantity=15,
                        date_time=_ts(now),
                    )
                ],
            )
        )
        with pytest.raises(StreamMapperError) as bad_exc:
            await ingestor.ingest_order_state(bad_st)
        assert bad_exc.value.code == "TRADE_QTY_NOT_WHOLE_LOTS"

        r1 = await ingestor.ingest_order_state(
            orders_pb2.OrderStateStreamResponse(order_state=st_proto),
            reported_cumulative_commission_rub=Decimal("15.00"),
        )
        assert r1 is not None and r1.known_internal_order and r1.fills_recorded == 1
        assert r1.commission_delta_posted_rub == Decimal("15.00")
        assert r1.id_history_entries_added == 1

        # Duplicate redelivery of identical stream frame -> no new fill, no double commission.
        r_dup = await ingestor.ingest_order_state(
            orders_pb2.OrderStateStreamResponse(order_state=st_proto)
        )
        assert r_dup is not None
        assert r_dup.fills_recorded == 0 and r_dup.fills_duplicate_skipped == 1
        assert r_dup.commission_delta_posted_rub == Decimal("0")
        assert r_dup.id_history_entries_added == 0

        # Stale ACKED status after partial fill -> skipped, status not rewound.
        stale_st = orders_pb2.OrderStateStreamResponse(
            order_state=orders_pb2.OrderStateStreamResponse.OrderState(
                order_id="EX-9001",
                order_request_id=str(intent.idempotency_key),
                execution_report_status=orders_pb2.EXECUTION_REPORT_STATUS_NEW,
                account_id=intent.account_id,
                instrument_uid=intent.instrument_uid,
                lot_size=10,
                currency="rub",
                direction=orders_pb2.ORDER_DIRECTION_BUY,
                trades=[],
            )
        )
        r_stale = await ingestor.ingest_order_state(stale_st)
        assert r_stale is not None and r_stale.stale_or_duplicate_status_skipped is True
        assert _order_db_status(owner_engine, order_uuid) == "PARTIALLY_FILLED"

        # TradesStream adds second trade (10 shares = 1 lot via DB PIT lot_size), cumulative commission 22.50.
        tr_msg = orders_pb2.TradesStreamResponse(
            order_trades=orders_pb2.OrderTrades(
                order_id="EX-9001",
                account_id=intent.account_id,
                instrument_uid=intent.instrument_uid,
                direction=orders_pb2.ORDER_DIRECTION_BUY,
                created_at=_ts(now),
                trades=[
                    orders_pb2.OrderTrade(
                        trade_id="T-2",
                        price=decimal_to_quotation(Decimal("106")),
                        quantity=10,
                        date_time=_ts(now + timedelta(seconds=1)),
                    )
                ],
            )
        )
        rt1 = await ingestor.ingest_trades(tr_msg)
        assert rt1 is not None and rt1.fills_recorded == 1
        # Post commission via OrderState cumulative now 22.50 (delta 7.50).
        st2 = orders_pb2.OrderStateStreamResponse()
        st2.order_state.CopyFrom(st_proto)
        st2.order_state.ClearField("trades")
        rc2 = await ingestor.ingest_order_state(
            st2, reported_cumulative_commission_rub=Decimal("22.50")
        )
        assert rc2 is not None and rc2.commission_delta_posted_rub == Decimal("7.50")

        # Provisional first ID then exchange reissue history test on pure rule:
        p_dec = decide_order_id_history_kind(
            order_id="INT-77",
            order_request_id="req-1",
            current_exchange_order_id=None,
            known_exchange_ids=[],
            known_provisional_ids=[],
        )
        assert p_dec.id_kind == "PROVISIONAL_INTERNAL"
        re_dec = decide_order_id_history_kind(
            order_id="EX-NEW-77",
            order_request_id="req-1",
            current_exchange_order_id="EX-100",
            known_exchange_ids=["EX-100"],
            known_provisional_ids=[],
        )
        assert re_dec.id_kind == "EXCHANGE" and re_dec.is_new_exchange_reissue is True

        # Order is already terminal FILLED after T-1 (1 lot) + T-2 (1 lot) on a 2-lot order,
        # so no open candidate internal order remains on this instrument.
        assert _order_db_status(owner_engine, order_uuid) == "FILLED"

        # Unknown external order -> no internal order/fill created, audit written once.
        ext = orders_pb2.TradesStreamResponse(
            order_trades=orders_pb2.OrderTrades(
                order_id="MANUAL-ORDER-EXT-1",
                account_id=intent.account_id,
                instrument_uid=intent.instrument_uid,
                direction=orders_pb2.ORDER_DIRECTION_BUY,
                created_at=_ts(now),
                trades=[
                    orders_pb2.OrderTrade(
                        trade_id="EXT-TR-1",
                        price=decimal_to_quotation(Decimal("100")),
                        quantity=10,
                        date_time=_ts(now),
                    )
                ],
            )
        )
        ext1 = await ingestor.ingest_trades(ext)
        assert ext1 is not None and ext1.known_internal_order is False
        ext2 = await ingestor.ingest_trades(ext)
        assert ext2 is not None and ext2.known_internal_order is False

        # Seq gate rejects non-increasing source_seq within connection.
        gate = StreamSeqGate()
        gate.on_connect("s1")
        assert gate.accept("s1", 10) and not gate.accept("s1", 9) and not gate.accept("s1", 10)
        gate.on_disconnect("s1")
        gate.on_connect("s1")
        assert gate.accept("s1", 10)

        with owner_engine.connect() as conn:
            fills_n = int(
                conn.execute(
                    text("SELECT count(*)::bigint FROM fills WHERE order_uuid = :u"),
                    {"u": order_uuid},
                ).scalar_one()
            )
            pos_net = int(
                conn.execute(
                    text(
                        "SELECT COALESCE(SUM(qty_lots_delta), 0)::bigint FROM position_ledger"
                        " WHERE account_id = :a AND instrument_uid = :i"
                    ),
                    {"a": intent.account_id, "i": intent.instrument_uid},
                ).scalar_one()
            )
            comm_sum = Decimal(
                str(
                    conn.execute(
                        text(
                            "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger"
                            " WHERE account_id = :a AND entry_type = 'COMMISSION'"
                            " AND note LIKE 'order_stream_exec_comm:%'"
                        ),
                        {"a": intent.account_id},
                    ).scalar_one()
                )
            )
            status_now = str(
                conn.execute(
                    text("SELECT status FROM orders WHERE order_uuid = :u"), {"u": order_uuid}
                ).scalar_one()
            )
            ext_orders = int(
                conn.execute(
                    text(
                        "SELECT count(*)::bigint FROM orders WHERE current_exchange_order_id = 'MANUAL-ORDER-EXT-1'"
                    )
                ).scalar_one()
            )
            hist_cnt = int(
                conn.execute(
                    text("SELECT count(*)::bigint FROM order_id_history WHERE order_uuid = :u"),
                    {"u": order_uuid},
                ).scalar_one()
            )
            ext_audits = int(
                conn.execute(
                    text(
                        "SELECT count(*)::bigint FROM audit_log WHERE event_type = 'external_order_stream_observed'"
                    )
                ).scalar_one()
            )
        assert fills_n == 2 and pos_net == 2  # 1 lot + 1 lot, no duplicates from redelivery
        assert comm_sum == Decimal("-22.50")
        assert status_now == "FILLED"  # terminal FILLED reached by ledger; not rewound by stream
        assert ext_orders == 0 and ext_audits == 1
        assert hist_cnt >= 1
        assert _verify_audit(owner_engine) > 0

    asyncio.run(run())


def test_local_grpc_ems_tcp_proxy_chaos_timeouts_30057_disconnect_and_wal_audit(
    app_engine: Engine, owner_engine: Engine
) -> None:
    async def run() -> None:
        clock = SystemClock()
        b = _make_backend()
        server, upstream_port = await _start_local_broker(b)
        proxy = await TcpFaultProxy("127.0.0.1", upstream_port).start()
        channel = grpc.aio.insecure_channel(proxy.endpoint)
        try:
            # 0. Clean baseline through real TCP proxy: WAL committed before network RPC + L2 nonce consume.
            adapter_ok, transport_ok, guard_seen_ok = _make_adapter(
                app_engine, proxy.endpoint, channel, clock, timeout_s=0.5
            )
            limits, sig1, dec1, sub1, wal1, _ = await _prepare_order_bundle(app_engine, clock)
            ems1 = EmsController(
                executor=adapter_ok,
                wal_store=wal1,
                approval_consumer=EngineL2ApprovalConsumer(app_engine),
                clock=clock,
                l2_identity=(USER_ID, CHAT_ID),
            )
            nonce1 = uuid4()
            await _insert_l2_nonce(wal1, sig1, dec1, sub1.intent, nonce1)
            r_ok = await ems1.submit(
                signal=sig1,
                decision=dec1,
                intent=sub1.intent,
                approval_nonce=nonce1,
                lineage=sub1.lineage,
            )
            assert r_ok.outcome == "EXECUTED_PATH" and r_ok.final_status == OrderStatus.ACKED
            assert b["saw_auth_header"] is True
            assert guard_seen_ok[-1] == "SENT"  # SENT/WAL was in DB before broker RPC
            # Nonce cannot be reused a second time (L2 replay protection).
            r_replay = await ems1.submit(
                signal=sig1,
                decision=dec1,
                intent=sub1.intent,
                approval_nonce=nonce1,
                lineage=sub1.lineage,
            )
            assert r_replay.outcome == "L2_REJECTED"
            assert b["post_calls"] == 1  # replay rejected before network!

            # 1. Timeout AFTER order accepted by broker (server books order then delays response > client timeout).
            b["post_response_delay_s"] = 0.8
            adapter_to, tr_to, _ = _make_adapter(
                app_engine, proxy.endpoint, channel, clock, timeout_s=0.12
            )
            _, sig2, dec2, sub2, wal2, _ = await _prepare_order_bundle(app_engine, clock)
            ems2 = EmsController(
                executor=adapter_to,
                wal_store=wal2,
                approval_consumer=EngineL2ApprovalConsumer(app_engine),
                clock=clock,
                l2_identity=(USER_ID, CHAT_ID),
            )
            nonce2 = uuid4()
            await _insert_l2_nonce(wal2, sig2, dec2, sub2.intent, nonce2)
            calls_before_to = b["post_calls"]
            r_to = await ems2.submit(
                signal=sig2,
                decision=dec2,
                intent=sub2.intent,
                approval_nonce=nonce2,
                lineage=sub2.lineage,
            )
            assert r_to.outcome == "EXECUTED_PATH"
            assert r_to.final_status == OrderStatus.SUBMISSION_UNKNOWN
            assert b["post_calls"] == calls_before_to + 1  # NO auto-retry POST!
            assert (
                sub2.intent.idempotency_key.hex
                and str(sub2.intent.idempotency_key) in b["by_request_id"]
            )
            order_uuid2 = deterministic_uuid("paper", f"order:{sub2.intent.intent_id}")
            assert _order_db_status(owner_engine, order_uuid2) == "SUBMISSION_UNKNOWN"
            b["post_response_delay_s"] = 0.0
            assert (
                classify_retry(
                    method_name="PostOrder",
                    grpc_status="DEADLINE_EXCEEDED",
                    http_status=None,
                    attempt=1,
                ).should_retry
                is False
            )

            # Broker idempotency by client order_id: direct query of existing order state after timeout.
            sb_stub = sandbox_pb2_grpc.SandboxServiceStub(channel)

            st_at_broker = await sb_stub.GetSandboxOrderState(
                orders_pb2.GetOrderStateRequest(
                    account_id=sub2.intent.account_id,
                    order_id=str(sub2.intent.idempotency_key),
                    order_id_type=orders_pb2.ORDER_ID_TYPE_REQUEST,
                ),
                timeout=2.0,
            )
            assert st_at_broker.order_request_id == str(sub2.intent.idempotency_key)
            # Resolve via OrderStateStream ingest from SUBMISSION_UNKNOWN -> ACKED (FSM allows).
            ingestor = PostgresOrderStreamIngestor(
                app_engine,
                wal_store=wal2,
                ledger_store=PostgresLedgerStore(app_engine),
                settlement_date_for=lambda at: at.date() + timedelta(days=1),
                clock=clock,
            )
            osr = orders_pb2.OrderStateStreamResponse(
                order_state=orders_pb2.OrderStateStreamResponse.OrderState(
                    order_id=st_at_broker.order_id,
                    order_request_id=st_at_broker.order_request_id,
                    execution_report_status=orders_pb2.EXECUTION_REPORT_STATUS_NEW,
                    account_id=sub2.intent.account_id,
                    instrument_uid=sub2.intent.instrument_uid,
                    lot_size=10,
                    currency="rub",
                    direction=orders_pb2.ORDER_DIRECTION_BUY,
                )
            )
            ing_r = await ingestor.ingest_order_state(osr)
            assert ing_r is not None and ing_r.order_uuid == order_uuid2
            assert _order_db_status(owner_engine, order_uuid2) == "ACKED"
            # SUBMISSION_UNKNOWN -> SENT is strictly forbidden by FSM.
            assert can_transition(OrderStatus.SUBMISSION_UNKNOWN, OrderStatus.SENT) is False

            # 2. 30057 duplicate business code -> SUBMISSION_UNKNOWN (never auto-retry, server count unchanged).
            b["duplicate_30057_on_repeat"] = True
            adapter_57, tr57, _ = _make_adapter(
                app_engine,
                proxy.endpoint,
                channel,
                clock,
                timeout_s=0.5,
                allow_statuses=("WAL_WRITTEN", "SENT", "ACKED"),
            )
            # Direct adapter retry on already booked intent1 order_id triggers server 30057 abort.
            from moex_agent.execution.retry_policy import post_result_requires_submission_unknown

            assert (
                post_result_requires_submission_unknown(
                    timed_out=False, grpc_status="ALREADY_EXISTS", business_error_code=30057
                )
                is True
            )
            ev_57 = await adapter_57.submit_order(sub1.intent)
            assert ev_57.to_status == OrderStatus.SUBMISSION_UNKNOWN
            assert ev_57.reason_code == "BROKER_POST_UNKNOWN:ALREADY_EXISTS"
            assert (
                len(b["orders_by_ex"]) == 2
            )  # still only 2 unique broker orders (no duplicate created)
            b["duplicate_30057_on_repeat"] = False
            del tr57

            # 3. Connection disconnect AFTER PostOrder accepted before response (disconnect_after_ms < response delay).
            b["post_response_delay_s"] = 0.7
            proxy.rule.disconnect_after_ms = None
            channel_dc = grpc.aio.insecure_channel(
                proxy.endpoint, options=(("grpc.use_local_subchannel_pool", 1),)
            )
            adapter_dc, _tr_dc, _ = _make_adapter(
                app_engine, proxy.endpoint, channel_dc, clock, timeout_s=1.5
            )
            base_guard_dc = adapter_dc.wal_guard

            def guard_then_arm_dc(intent: Any) -> None:
                base_guard_dc(intent)
                proxy.rule.disconnect_after_ms = 120.0

            adapter_dc.wal_guard = guard_then_arm_dc
            _, sig3, dec3, sub3, wal3, _ = await _prepare_order_bundle(app_engine, clock)
            ems3 = EmsController(
                executor=adapter_dc,
                wal_store=wal3,
                approval_consumer=EngineL2ApprovalConsumer(app_engine),
                clock=clock,
                l2_identity=(USER_ID, CHAT_ID),
            )
            nonce3 = uuid4()
            await _insert_l2_nonce(wal3, sig3, dec3, sub3.intent, nonce3)
            r_dc = await ems3.submit(
                signal=sig3,
                decision=dec3,
                intent=sub3.intent,
                approval_nonce=nonce3,
                lineage=sub3.lineage,
            )
            assert r_dc.final_status == OrderStatus.SUBMISSION_UNKNOWN
            assert (
                str(sub3.intent.idempotency_key) in b["by_request_id"]
            )  # broker DID receive and keep order
            assert (
                _order_db_status(
                    owner_engine, deterministic_uuid("paper", f"order:{sub3.intent.intent_id}")
                )
                == "SUBMISSION_UNKNOWN"
            )
            await channel_dc.close()

            # Heal proxy & server, verify channel reconnects cleanly on subsequent calls.
            proxy.rule.disconnect_after_ms = None
            b["post_response_delay_s"] = 0.0
            await asyncio.sleep(0.1)
            st_rec = await sb_stub.GetSandboxOrderState(
                orders_pb2.GetOrderStateRequest(
                    account_id=sub3.intent.account_id,
                    order_id=str(sub3.intent.idempotency_key),
                    order_id_type=orders_pb2.ORDER_ID_TYPE_REQUEST,
                ),
                timeout=2.0,
            )
            assert st_rec.order_request_id == str(sub3.intent.idempotency_key)

            # 8a. WAL/audit write failure BEFORE network -> transaction rolls back and ZERO PostOrder RPC sent.
            def broken_audit(*args: Any, **kwargs: Any) -> str:
                raise RuntimeError("audit disk full")

            bad_wal = PostgresWalStore(
                app_engine, limits=limits, clock=clock, audit_append=broken_audit
            )
            _, sig4, dec4, sub4, _, _ = await _prepare_order_bundle(app_engine, clock)
            ems_bad = EmsController(
                executor=adapter_ok,
                wal_store=bad_wal,
                approval_consumer=EngineL2ApprovalConsumer(app_engine),
                clock=clock,
                l2_identity=(USER_ID, CHAT_ID),
            )
            nonce4 = uuid4()
            await _insert_l2_nonce(bad_wal, sig4, dec4, sub4.intent, nonce4)
            post_calls_before_audit_fail = b["post_calls"]
            with pytest.raises(RuntimeError, match="audit disk full"):
                await ems_bad.submit(
                    signal=sig4,
                    decision=dec4,
                    intent=sub4.intent,
                    approval_nonce=nonce4,
                    lineage=sub4.lineage,
                )
            assert b["post_calls"] == post_calls_before_audit_fail  # ZERO network calls without WAL
            assert (
                _count_where(owner_engine, "order_intents", "intent_id", sub4.intent.intent_id) == 0
            )

            del transport_ok, tr_to, adapter_dc, adapter_57
            await channel.close()
        finally:
            await proxy.close()
            await server.stop(0.2)

    asyncio.run(asyncio.wait_for(run(), timeout=60))
    assert _verify_audit(owner_engine) > 0


def _order_db_status(engine: Engine, order_uuid: UUID) -> str:
    with engine.connect() as conn:
        return str(
            conn.execute(
                text("SELECT status FROM orders WHERE order_uuid = :u"), {"u": order_uuid}
            ).scalar_one()
        )


def _scalar_int(engine: Engine, sql: str, params: dict[str, Any] | None = None) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text(sql), params or {}).scalar_one())


def _count_where(engine: Engine, table: str, col: str, value: Any) -> int:
    allowed = {
        ("order_intents", "intent_id"),
        ("fills", "order_uuid"),
        ("orders", "order_uuid"),
    }
    if (table, col) not in allowed:
        raise ValueError("unsupported count filter")
    return _scalar_int(
        engine,
        f"SELECT count(*) FROM {table} WHERE {col} = :v",  # noqa: S608 - table/col from fixed allowlist
        {"v": value},
    )


def test_chaos_fill_before_ack_reconnect_duplicates_wall_jump_and_external_halt(
    app_engine: Engine, owner_engine: Engine
) -> None:
    async def run() -> None:
        clock = SystemClock()
        b = _make_backend()
        b["live_trades_queue"] = asyncio.Queue()
        b["hold_ack_event"] = asyncio.Event()
        b["fill_pushed_event"] = asyncio.Event()
        b["auto_fill_on_post"] = True
        b["ack_status_override"] = orders_pb2.EXECUTION_REPORT_STATUS_NEW
        server, upstream_port = await _start_local_broker(b)
        proxy = await TcpFaultProxy("127.0.0.1", upstream_port).start()
        channel = grpc.aio.insecure_channel(proxy.endpoint)
        try:
            adapter, transport, _ = _make_adapter(
                app_engine, proxy.endpoint, channel, clock, timeout_s=5.0
            )
            limits, sig, dec, sub, wal, ledger = await _prepare_order_bundle(app_engine, clock)
            ingestor = PostgresOrderStreamIngestor(
                app_engine,
                wal_store=wal,
                ledger_store=ledger,
                settlement_date_for=lambda at: at.date() + timedelta(days=1),
                clock=clock,
            )
            ems = EmsController(
                executor=adapter,
                wal_store=wal,
                approval_consumer=EngineL2ApprovalConsumer(app_engine),
                clock=clock,
                l2_identity=(USER_ID, CHAT_ID),
            )
            nonce = uuid4()
            await _insert_l2_nonce(wal, sig, dec, sub.intent, nonce)

            # Open real gRPC TradesStream through proxy BEFORE submitting order.
            stream_stub = orders_pb2_grpc.OrdersStreamServiceStub(channel)
            stream_call = stream_stub.TradesStream(
                orders_pb2.TradesStreamRequest(accounts=[sub.intent.account_id])
            )
            stream_iter = stream_call.__aiter__()

            ems_task = asyncio.create_task(
                ems.submit(
                    signal=sig,
                    decision=dec,
                    intent=sub.intent,
                    approval_nonce=nonce,
                    lineage=sub.lineage,
                )
            )
            # Server fills order and enqueues TradesStream BEFORE returning PostOrder ACK.
            await asyncio.wait_for(b["fill_pushed_event"].wait(), timeout=5.0)
            first_msg = await asyncio.wait_for(stream_iter.__anext__(), timeout=5.0)
            ing_first = await ingestor.ingest_trades(first_msg)
            assert ing_first is not None and ing_first.fills_recorded == 0
            assert ing_first.reason_code == "TRADES_BUFFERED_AWAITING_ORDER_ID_BINDING"

            # OrderStateStream frame carries both order_id and order_request_id -> binds mapping
            # and flushes buffered TradesStream fill BEFORE PostOrder ACK is released.
            ex_id_pre = first_msg.order_trades.order_id
            osr_pre = orders_pb2.OrderStateStreamResponse(
                order_state=orders_pb2.OrderStateStreamResponse.OrderState(
                    order_id=ex_id_pre,
                    order_request_id=str(sub.intent.idempotency_key),
                    execution_report_status=orders_pb2.EXECUTION_REPORT_STATUS_PARTIALLYFILL,
                    account_id=sub.intent.account_id,
                    instrument_uid=sub.intent.instrument_uid,
                    lot_size=10,
                    currency="rub",
                    direction=orders_pb2.ORDER_DIRECTION_BUY,
                )
            )
            await ingestor.ingest_order_state(osr_pre)

            order_uuid = deterministic_uuid("paper", f"order:{sub.intent.intent_id}")
            status_before_ack = _order_db_status(owner_engine, order_uuid)
            assert status_before_ack == "PARTIALLY_FILLED"
            assert not ems_task.done()  # ACK still held by server -> true fill-before-ACK race!

            # Release ACK: EMS receives NEW (ACKED) after stream PARTIALLY_FILLED -> late ACK superseded.
            b["hold_ack_event"].set()
            ems_res = await asyncio.wait_for(ems_task, timeout=5.0)
            assert ems_res.outcome == "EXECUTED_PATH"
            assert ems_res.final_status == OrderStatus.PARTIALLY_FILLED
            assert _order_db_status(owner_engine, order_uuid) == "PARTIALLY_FILLED"
            assert _count_where(owner_engine, "fills", "order_uuid", order_uuid) == 1

            # Cancel live stream cleanly (cancel() is synchronous on grpc.aio calls).
            stream_call.cancel()

            # Scenarios 4 & 6: stream loss/duplicates/reconnect anti-catch-up via script replay.
            base_order = b["orders_by_ex"][first_msg.order_trades.order_id]
            ex_id = base_order["exchange_id"]
            t_existing = first_msg.order_trades.trades[0]
            # New trade T-reconnect (second lot) created during simulated disconnect window.
            t_new = orders_pb2.OrderTrade(
                trade_id="trade-reconnect-new-1",
                price=decimal_to_quotation(Decimal("101")),
                quantity=10,
                date_time=_ts(datetime.now(UTC)),
            )

            def tr_frame(trade: Any, oid: str) -> orders_pb2.TradesStreamResponse:
                return orders_pb2.TradesStreamResponse(
                    order_trades=orders_pb2.OrderTrades(
                        order_id=oid,
                        account_id=sub.intent.account_id,
                        instrument_uid=sub.intent.instrument_uid,
                        direction=orders_pb2.ORDER_DIRECTION_BUY,
                        created_at=_ts(datetime.now(UTC)),
                        trades=[trade],
                    )
                )

            # Batch 1 on connection A: duplicate t_existing twice + seq gate test via source_seq.
            ingestor.gate.on_connect(f"trades:{sub.intent.account_id}")
            d1 = await ingestor.ingest_trades(tr_frame(t_existing, ex_id), source_seq=10)
            assert d1 is not None and d1.fills_duplicate_skipped == 1
            d_old_seq = await ingestor.ingest_trades(tr_frame(t_new, ex_id), source_seq=9)
            assert d_old_seq is None  # rejected by source_seq gate -> NOT ingested yet
            # Reconnect (disconnect + connect): anti-catch-up dedups t_existing and now accepts t_new once.
            ingestor.gate.on_disconnect(f"trades:{sub.intent.account_id}")
            ingestor.gate.on_connect(f"trades:{sub.intent.account_id}")
            r_rec1 = await ingestor.ingest_trades(tr_frame(t_existing, ex_id), source_seq=5)
            r_rec2 = await ingestor.ingest_trades(tr_frame(t_new, ex_id), source_seq=6)
            r_rec3 = await ingestor.ingest_trades(tr_frame(t_new, ex_id), source_seq=7)
            assert r_rec1 is not None and r_rec1.fills_duplicate_skipped == 1
            assert r_rec2 is not None and r_rec2.fills_recorded == 1
            assert r_rec3 is not None and r_rec3.fills_duplicate_skipped == 1
            # Order was FILLED; duplicate fills never create position or fills rows twice.
            assert _count_where(owner_engine, "fills", "order_uuid", order_uuid) == 2
            # Second lot arrived on reconnect -> order progressed legitimately to FILLED and stays FILLED.
            assert _order_db_status(owner_engine, order_uuid) == "FILLED"

            # Scenario 7: wall clock jumps ±5 / +10 hours do not move monotonic quote age.
            vclock = VirtualClock(datetime.now(UTC))
            quote_mono = vclock.monotonic_ns() - 50_000_000  # 50 ms ago on monotonic clock
            age_before = quote_age_ms(quote_mono, vclock)
            vclock.jump_wall(timedelta(hours=-5))
            assert quote_age_ms(quote_mono, vclock) == age_before
            vclock.jump_wall(timedelta(hours=10))
            assert quote_age_ms(quote_mono, vclock) == age_before

            # L2 consume still governed by DB server time despite local clock wall jump on adapter/EMS clock.
            _, sig7, dec7, sub7, wal7, _ = await _prepare_order_bundle(app_engine, vclock)
            ems7 = EmsController(
                executor=adapter,
                wal_store=wal7,
                approval_consumer=EngineL2ApprovalConsumer(app_engine),
                clock=vclock,
                l2_identity=(USER_ID, CHAT_ID),
            )
            nonce7 = uuid4()
            await _insert_l2_nonce(wal7, sig7, dec7, sub7.intent, nonce7)
            vclock.jump_wall(timedelta(hours=-5))
            # Order 2 has qty_lots=2 (sample_order) and server fills 2 lots (20 shares) -> distinct account/order no collision.
            # WAL committed before wall jump? EMS computes signal/decision hashes — run submit and verify audit chain intact.
            r7 = await ems7.submit(
                signal=sig7,
                decision=dec7,
                intent=sub7.intent,
                approval_nonce=nonce7,
                lineage=sub7.lineage,
            )
            assert r7.outcome == "EXECUTED_PATH"
            assert _verify_audit(owner_engine) > 0

            # Scenario 8b: external manual trade -> reconcile EXTERNAL_TRADE -> HALT_NEW, ledger untouched.
            broker_pos = [
                BrokerPositionView(
                    account_id=sub.intent.account_id,
                    instrument_uid="uid-external-manual-stock",
                    qty_lots=5,
                )
            ]

            class _B:
                async def fetch_positions(self, account_id: str):
                    return broker_pos if account_id == sub.intent.account_id else []

                async def fetch_cash(self, account_id: str):
                    from moex_agent.core.ports import BrokerCashView

                    with owner_engine.connect() as conn:
                        cash = Decimal(
                            str(
                                conn.execute(
                                    text(
                                        "SELECT COALESCE(SUM(amount_rub),0) FROM cash_ledger WHERE account_id = :a"
                                    ),
                                    {"a": account_id},
                                ).scalar_one()
                            )
                        )
                    return BrokerCashView(
                        account_id=account_id,
                        total_cash_rub=cash,
                        free_cash_rub=cash,
                        reserved_for_orders_rub=Decimal("0"),
                        liquid_portfolio_rub=cash,
                    )

                async def fetch_open_orders(self, account_id: str):
                    return []

            runner = PeriodicReconcileRunner(
                app_engine,
                broker=_B(),
                account_id=sub.intent.account_id,
                limits=limits,
            )
            # Unresolved prior external/reconcile incidents could exist; check result includes EXTERNAL_TRADE kind.
            # Note earlier order1 external? None in this test (order1/order7 are internal); position mismatch:
            # position_ledger for sub.intent.account_id has positions from order1+order7 (2+2=4 lots?) vs broker_pos only external -> also POSITION_MISMATCH.
            # Both are CRITICAL -> HALT_NEW. Check explicit EXTERNAL_TRADE finding present when internal position for uid-external-manual-stock is 0.
            rec = await runner.reconcile_once()
            assert any(f.kind == "EXTERNAL_TRADE" for f in rec.findings)
            assert _ks_mode(owner_engine) == "HALT_NEW"

            await transport.close()
        finally:
            await proxy.close()
            await server.stop(0.2)

    asyncio.run(asyncio.wait_for(run(), timeout=90))


def _ks_mode(engine: Engine) -> str:
    with engine.connect() as conn:
        return str(
            conn.execute(text("SELECT mode FROM kill_switch_state WHERE id = 1")).scalar_one()
        )
