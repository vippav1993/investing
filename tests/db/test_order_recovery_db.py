from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import grpc
import pytest
from google.protobuf.timestamp_pb2 import Timestamp
from sqlalchemy import text
from sqlalchemy.engine import Engine
from tests.db.recovery_alert_testkit import (
    MigratedTemplate,
    seed_initial_cash,
    set_instrument_params_sync,
)
from tests.db.test_phase1_persistence import sample_order

from moex_agent.brokers.tinvest.broker_contour import make_broker_wal_guard
from moex_agent.brokers.tinvest.execution import TInvestSandboxExecutionAdapter
from moex_agent.brokers.tinvest.gen import common_pb2, operations_pb2, orders_pb2
from moex_agent.brokers.tinvest.order_recovery import TInvestOrderRecovery
from moex_agent.brokers.tinvest.read_client import TInvestSandboxBrokerClient
from moex_agent.brokers.tinvest.streams import PostgresOrderStreamIngestor
from moex_agent.brokers.tinvest.transport import quotation_to_decimal
from moex_agent.core.audit import verify_audit_chain
from moex_agent.core.enums import OrderStatus, SessionProfileName
from moex_agent.core.time import SystemClock
from moex_agent.execution.ems import EmsController
from moex_agent.execution.ledger_store import PostgresLedgerStore
from moex_agent.execution.paper_db import db_paper_order_uuid
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.risk.limits import default_risk_limits
from moex_agent.runtime.reconcile_loop import PeriodicReconcileRunner

pytestmark = pytest.mark.integration

LOT_SIZE = 10
COMM_RATE = Decimal("0.0005")
INITIAL_CASH = Decimal("1000000")


def _mv(value: Decimal, currency: str = "rub") -> common_pb2.MoneyValue:
    q = value.quantize(Decimal("0.000000001"))
    total_nano = int(q * Decimal(1_000_000_000))
    units, nano = divmod(total_nano, 1_000_000_000)
    return common_pb2.MoneyValue(units=units, nano=nano, currency=currency)


def _ts(dt: datetime) -> Timestamp:
    t = Timestamp()
    t.FromDatetime(dt.astimezone(UTC))
    return t


class SimBrokerTransport:
    """Stateful fake T-Invest Sandbox RPC server: models orders, blocked cash, fills and 50005 errors."""

    def __init__(self) -> None:
        self.cash_total = INITIAL_CASH
        self.cash_blocked = Decimal("0")
        self.positions_shares: dict[str, int] = {}
        self.orders: dict[str, dict[str, Any]] = {}
        self.post_attempts = 0
        self.cancel_attempts = 0
        self.get_state_calls: list[tuple[str, int]] = []
        self.trade_log: list[dict[str, Any]] = []
        self.timeout_after_accept = False
        self.timeout_without_accept = False
        self.fail_get_state_unavailable = False

    def _block_amount(self, price: Decimal, qty_lots: int) -> Decimal:
        return (price * Decimal(LOT_SIZE * qty_lots) * (Decimal("1") + COMM_RATE)).quantize(
            Decimal("0.000001")
        )

    def _to_proto_state(self, o: dict[str, Any]) -> orders_pb2.OrderState:
        return orders_pb2.OrderState(
            order_id=o["exchange_order_id"],
            execution_report_status=o["status"],
            lots_requested=o["lots_requested"],
            lots_executed=o["lots_executed"],
            initial_order_price=_mv(o["limit_price"]),
            initial_security_price=_mv(o["limit_price"]),
            direction=o["direction"],
            currency="rub",
            order_date=_ts(o["created_at"]),
            instrument_uid=o["instrument_uid"],
            order_request_id=o["order_request_id"],
            ticker="SBER",
            class_code="TQBR",
            executed_commission=_mv(o["comm_total"]),
            stages=[],
        )

    def fill_order(
        self,
        exchange_order_id: str,
        *,
        qty_lots: int,
        price: Decimal,
        trade_id: str,
        commission: Decimal,
    ) -> None:
        o = self.orders[exchange_order_id]
        rel_block = (
            o["block_amount"]
            if o["lots_executed"] + qty_lots >= o["lots_requested"]
            else (
                o["block_amount"]
                * Decimal(qty_lots)
                / Decimal(o["lots_requested"] - o["lots_executed"])
            )
        )
        cost = price * Decimal(LOT_SIZE * qty_lots)
        self.cash_total = self.cash_total - cost - commission
        self.cash_blocked = self.cash_blocked - rel_block
        uid = o["instrument_uid"]
        self.positions_shares[uid] = self.positions_shares.get(uid, 0) + qty_lots * LOT_SIZE
        o["lots_executed"] += qty_lots
        o["comm_total"] = o["comm_total"] + commission
        # Sandbox GetSandboxOrderState returns stages=[]; trades live in operations endpoints.
        tid = (
            trade_id
            if trade_id and trade_id.startswith("SIM-")
            else f"{trade_id}-{uuid4().hex[:8]}"
        )
        o["stages"].append(
            orders_pb2.OrderStage(
                price=_mv(price),
                quantity=qty_lots,
                trade_id=tid,
                execution_time=_ts(datetime.now(UTC)),
            )
        )
        self.trade_log.append(
            {
                "trade_id": tid,
                "order_id": o["exchange_order_id"],
                "account_id": o["account_id"],
                "instrument_uid": uid,
                "operation_type": (
                    operations_pb2.OPERATION_TYPE_BUY
                    if int(o["direction"]) == orders_pb2.ORDER_DIRECTION_BUY
                    else operations_pb2.OPERATION_TYPE_SELL
                ),
                "qty_shares": qty_lots * LOT_SIZE,
                "price": price,
                "ts": datetime.now(UTC),
            }
        )
        o["status"] = (
            orders_pb2.EXECUTION_REPORT_STATUS_FILL
            if o["lots_executed"] >= o["lots_requested"]
            else orders_pb2.EXECUTION_REPORT_STATUS_PARTIALLYFILL
        )

    async def unary(
        self,
        *,
        service: str,
        method: str,
        request: Any,
        response_type: type[Any],
        timeout_s: float,
    ) -> Any:
        if method == "PostSandboxOrder":
            self.post_attempts += 1
            if self.timeout_without_accept:
                raise grpc.aio.AioRpcError(
                    grpc.StatusCode.DEADLINE_EXCEEDED, None, None, "timeout no accept", ""
                )
            price = quotation_to_decimal(request.price)
            ex_id = f"SIM-EX-{uuid4().hex[:12]}"
            block_amt = self._block_amount(price, int(request.quantity))
            self.cash_blocked += block_amt
            self.orders[ex_id] = {
                "exchange_order_id": ex_id,
                "order_request_id": request.order_id,
                "account_id": request.account_id,
                "instrument_uid": request.instrument_id,
                "direction": request.direction,
                "lots_requested": int(request.quantity),
                "lots_executed": 0,
                "status": orders_pb2.EXECUTION_REPORT_STATUS_NEW,
                "limit_price": price,
                "block_amount": block_amt,
                "stages": [],
                "comm_total": Decimal("0"),
                "created_at": datetime.now(UTC),
            }
            if self.timeout_after_accept:
                raise grpc.aio.AioRpcError(
                    grpc.StatusCode.DEADLINE_EXCEEDED,
                    None,
                    None,
                    "timeout after accept",
                    "",
                )
            return orders_pb2.PostOrderResponse(
                order_id=ex_id,
                execution_report_status=orders_pb2.EXECUTION_REPORT_STATUS_NEW,
                lots_requested=request.quantity,
                order_request_id=request.order_id,
                instrument_uid=request.instrument_id,
            )

        if method == "GetSandboxOrderState":
            self.get_state_calls.append((str(request.order_id), int(request.order_id_type)))
            if self.fail_get_state_unavailable:
                raise grpc.aio.AioRpcError(
                    grpc.StatusCode.UNAVAILABLE, None, None, "simulated unavailable", ""
                )
            found: dict[str, Any] | None = None
            if int(request.order_id_type) == orders_pb2.ORDER_ID_TYPE_REQUEST:
                for o in self.orders.values():
                    if o["order_request_id"] == str(request.order_id):
                        found = o
                        break
            else:
                found = self.orders.get(str(request.order_id))
            if found is None:
                raise grpc.aio.AioRpcError(grpc.StatusCode.NOT_FOUND, None, None, "50005", "")
            return self._to_proto_state(found)

        if method == "CancelSandboxOrder":
            self.cancel_attempts += 1
            ex_id = str(request.order_id)
            o = self.orders.get(ex_id)
            if o is None:
                raise grpc.aio.AioRpcError(grpc.StatusCode.NOT_FOUND, None, None, "50005", "")
            if int(o["status"]) in (
                orders_pb2.EXECUTION_REPORT_STATUS_NEW,
                orders_pb2.EXECUTION_REPORT_STATUS_PARTIALLYFILL,
            ):
                remaining_ratio = Decimal(o["lots_requested"] - o["lots_executed"]) / Decimal(
                    o["lots_requested"]
                )
                self.cash_blocked -= o["block_amount"] * remaining_ratio
                self.cash_blocked = self.cash_blocked.quantize(Decimal("0.000001"))
                o["status"] = orders_pb2.EXECUTION_REPORT_STATUS_CANCELLED
            return orders_pb2.CancelOrderResponse(time=_ts(datetime.now(UTC)))

        if method == "GetSandboxPositions":
            securities = [
                operations_pb2.PositionsSecurities(instrument_uid=uid, balance=sh, blocked=0)
                for uid, sh in self.positions_shares.items()
                if sh != 0
            ]
            return operations_pb2.PositionsResponse(
                money=[_mv(self.cash_total - self.cash_blocked)],
                blocked=[_mv(self.cash_blocked)] if self.cash_blocked != 0 else [],
                securities=securities,
                limits_loading_in_progress=False,
                account_id=request.account_id,
            )

        if method == "GetSandboxPortfolio":
            return operations_pb2.PortfolioResponse(
                total_amount_portfolio=_mv(self.cash_total), account_id=request.account_id
            )

        if method == "GetSandboxOrders":
            active = [
                self._to_proto_state(o)
                for o in self.orders.values()
                if int(o["status"])
                in (
                    orders_pb2.EXECUTION_REPORT_STATUS_NEW,
                    orders_pb2.EXECUTION_REPORT_STATUS_PARTIALLYFILL,
                )
            ]
            return orders_pb2.GetOrdersResponse(orders=active)

        if method in ("GetSandboxOperationsByCursor", "GetSandboxOperations"):
            f_ts = (
                getattr(request, "from").ToDatetime(tzinfo=UTC)
                if request.HasField("from")
                else None
            )
            t_ts = request.to.ToDatetime(tzinfo=UTC) if request.HasField("to") else None
            rows_t = [
                tr
                for tr in self.trade_log
                if (f_ts is None or tr["ts"] >= f_ts) and (t_ts is None or tr["ts"] <= t_ts)
            ]
            if method == "GetSandboxOperationsByCursor":
                items = [
                    operations_pb2.OperationItem(
                        cursor=tr["trade_id"],
                        id=tr["order_id"],
                        type=tr["operation_type"],
                        state=operations_pb2.OPERATION_STATE_EXECUTED,
                        instrument_uid=tr["instrument_uid"],
                        date=_ts(tr["ts"]),
                        trades_info=operations_pb2.OperationItemTrades(
                            trades=[
                                operations_pb2.OperationItemTrade(
                                    num=tr["order_id"],
                                    date=_ts(tr["ts"]),
                                    quantity=tr["qty_shares"],
                                    price=_mv(tr["price"]),
                                )
                            ]
                        ),
                    )
                    for tr in rows_t
                ]
                return operations_pb2.GetOperationsByCursorResponse(
                    items=items, has_next=False, next_cursor=""
                )
            ops = [
                operations_pb2.Operation(
                    id=tr["trade_id"],
                    operation_type=tr["operation_type"],
                    state=operations_pb2.OPERATION_STATE_EXECUTED,
                    instrument_uid=tr["instrument_uid"],
                    quantity=tr["qty_shares"],
                    date=_ts(tr["ts"]),
                    price=_mv(tr["price"]),
                    trades=[
                        operations_pb2.OperationTrade(
                            trade_id=tr["trade_id"],
                            date_time=_ts(tr["ts"]),
                            quantity=tr["qty_shares"],
                            price=_mv(tr["price"]),
                        )
                    ],
                )
                for tr in rows_t
            ]
            return operations_pb2.OperationsResponse(operations=ops)

        raise AssertionError(f"Unexpected method {method}")


@pytest.fixture(scope="module")
def tmpl(admin_db_params: dict[str, object]) -> Any:
    with MigratedTemplate(admin_db_params) as t:
        yield t


def _make_stack(app_engine: Engine, sim: SimBrokerTransport, clock: SystemClock, uid: str):
    limits = default_risk_limits()
    wal = PostgresWalStore(app_engine, limits=limits, clock=clock)
    adapter = TInvestSandboxExecutionAdapter(
        sim,
        wal_guard=make_broker_wal_guard(app_engine, lot_sizes={uid: LOT_SIZE}, clock=clock),
        tick_for=lambda _u: Decimal("0.01"),
        session_resolver=lambda _dt: SessionProfileName.MAIN,
        clock=clock,
    )
    ems = EmsController(executor=adapter, wal_store=wal, approval_consumer=None, clock=clock)
    return limits, wal, adapter, ems


def _make_recovery(
    app_engine: Engine,
    sim: SimBrokerTransport,
    clock: SystemClock,
    adapter: Any,
    ems: EmsController,
    *,
    grace_s: float,
    max_polls: int = 0,
) -> TInvestOrderRecovery:
    limits = default_risk_limits()
    wal = PostgresWalStore(app_engine, limits=limits, clock=clock)
    ingestor = PostgresOrderStreamIngestor(
        app_engine,
        wal_store=wal,
        ledger_store=PostgresLedgerStore(app_engine),
        settlement_date_for=lambda at: at.date() + timedelta(days=1),
        clock=clock,
    )
    return TInvestOrderRecovery(
        app_engine,
        sim,
        ingestor,
        wal,
        clock=clock,
        timeout_s=5.0,
        not_found_grace_seconds=grace_s,
        grace_poll_interval_seconds=0.0,
        max_grace_polls=max_polls,
        executor=adapter,
        ems=ems,
    )


def _db_scalar_sync(engine: Engine, sql_q: str, params: dict[str, Any] | None = None) -> Any:
    with engine.connect() as c:
        return c.execute(text(sql_q), params or {}).scalar_one()


def _verify_audit_sync(engine: Engine) -> int:
    with engine.connect() as c:
        rows = c.execute(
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


async def _create_timeout_submission_unknown(
    app_engine: Engine,
    sim: SimBrokerTransport,
    clock: SystemClock,
    *,
    timeout_after_accept: bool,
) -> tuple[Any, Any, Any, Any]:
    from moex_agent.core.enums import AutonomyLevel
    from moex_agent.execution.approvals_db import EngineL2ApprovalConsumer
    from moex_agent.risk.approvals import compute_order_approval_hash

    limits, signal, decision, sub = sample_order(clock=clock, autonomy=AutonomyLevel.L2)
    intent = sub.intent
    sim.timeout_after_accept = timeout_after_accept
    sim.timeout_without_accept = not timeout_after_accept
    wal = PostgresWalStore(app_engine, limits=limits, clock=clock)
    await wal.save_signal_and_decision(signal, decision)
    set_instrument_params_sync(app_engine, intent.instrument_uid, LOT_SIZE)
    await seed_initial_cash(app_engine, intent.account_id, INITIAL_CASH)

    l2_u, l2_c = 941001, -941001
    nonce = uuid4()
    oh = compute_order_approval_hash(
        instrument_uid=intent.instrument_uid,
        direction=signal.direction,
        qty_lots=intent.qty_lots,
        limit_price=intent.limit_price,
        account_id=intent.account_id,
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

    adapter = TInvestSandboxExecutionAdapter(
        sim,
        wal_guard=make_broker_wal_guard(
            app_engine, lot_sizes={intent.instrument_uid: LOT_SIZE}, clock=clock
        ),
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
    res = await ems.submit(signal=signal, decision=decision, intent=intent, approval_nonce=nonce)
    assert res.final_status == OrderStatus.SUBMISSION_UNKNOWN
    sim.timeout_after_accept = False
    sim.timeout_without_accept = False
    return limits, signal, intent, res


def test_restart_submission_unknown_found_by_request_id_cancelled_and_reconciled_clean(
    tmpl: MigratedTemplate,
) -> None:
    async def run(app_engine: Engine) -> None:
        sim = SimBrokerTransport()
        clock = SystemClock()
        limits, _signal, intent, _res = await _create_timeout_submission_unknown(
            app_engine, sim, clock, timeout_after_accept=True
        )
        ou = db_paper_order_uuid(intent.intent_id)
        assert (
            _db_scalar_sync(app_engine, "SELECT status FROM orders WHERE order_uuid=:u", {"u": ou})
            == "SUBMISSION_UNKNOWN"
        )
        assert sim.post_attempts == 1
        assert sim.cash_blocked > 0

        # Fresh process adapters (empty in-memory order context, as after process restart).
        adapter2 = TInvestSandboxExecutionAdapter(
            sim,
            wal_guard=make_broker_wal_guard(
                app_engine, lot_sizes={intent.instrument_uid: LOT_SIZE}, clock=clock
            ),
            tick_for=lambda _u: Decimal("0.01"),
            session_resolver=lambda _dt: SessionProfileName.MAIN,
            clock=clock,
        )
        wal2 = PostgresWalStore(app_engine, limits=limits, clock=clock)
        ems2 = EmsController(executor=adapter2, wal_store=wal2, approval_consumer=None, clock=clock)
        recovery = _make_recovery(app_engine, sim, clock, adapter2, ems2, grace_s=30.0, max_polls=0)
        report = await recovery.recover_non_terminal(intent.account_id)
        assert report.all_resolved and report.ready_for_new_orders, report.model_dump()
        assert report.scanned_non_terminal == 1
        item = report.items[0]
        assert item.action == "SYNCED_FROM_BROKER"
        assert item.final_status == OrderStatus.ACKED
        assert sim.post_attempts == 1  # never re-posted!
        ex_id = str(item.exchange_order_id)
        assert ex_id.startswith("SIM-EX-")
        assert (
            _db_scalar_sync(
                app_engine,
                "SELECT current_exchange_order_id FROM orders WHERE order_uuid=:u",
                {"u": ou},
            )
            == ex_id
        )
        assert (
            str(intent.idempotency_key),
            orders_pb2.ORDER_ID_TYPE_REQUEST,
        ) in sim.get_state_calls

        # Cancel through fresh EmsController (context was restored by recovery).
        await ems2.cancel(
            account_id=intent.account_id,
            order_uuid=ou,
            exchange_order_id=ex_id,
            current_status=OrderStatus.ACKED,
        )
        assert sim.cancel_attempts == 1
        assert (
            _db_scalar_sync(app_engine, "SELECT status FROM orders WHERE order_uuid=:u", {"u": ou})
            == "CANCELED"
        )
        active_res = int(
            _db_scalar_sync(
                app_engine,
                "SELECT count(*) FROM cash_reservations WHERE order_uuid=:u AND status='ACTIVE'",
                {"u": ou},
            )
        )
        assert active_res == 0
        assert sim.cash_blocked == 0

        broker_client = TInvestSandboxBrokerClient(sim, lot_sizes={intent.instrument_uid: LOT_SIZE})
        rec_runner = PeriodicReconcileRunner(
            app_engine,
            broker=broker_client,
            account_id=intent.account_id,
            limits=limits,
            clock=clock,
            interval_seconds=300.0,
        )
        rec = await rec_runner.reconcile_once()
        assert rec.is_clean, rec.findings
        assert (
            _db_scalar_sync(app_engine, "SELECT mode FROM kill_switch_state WHERE id=1") == "NORMAL"
        )
        assert _verify_audit_sync(app_engine) > 0

    async def wrap() -> None:
        with tmpl.clone() as (app_e, _own_e):
            await run(app_e)

    asyncio.run(wrap())


def test_restart_partial_fill_recovers_lots_shares_commission_and_is_idempotent(
    tmpl: MigratedTemplate,
) -> None:
    async def run(app_engine: Engine) -> None:
        sim = SimBrokerTransport()
        clock = SystemClock()
        _limits, _signal, intent, _res = await _create_timeout_submission_unknown(
            app_engine, sim, clock, timeout_after_accept=True
        )
        ex_id = next(iter(sim.orders.keys()))
        # Fill 1 of 2 lots at broker while client was disconnected.
        sim.fill_order(
            ex_id,
            qty_lots=1,
            price=Decimal("100.40"),
            trade_id="SIM-TRADE-1001",
            commission=Decimal("0.2008"),
        )

        adapter2 = TInvestSandboxExecutionAdapter(
            sim,
            wal_guard=lambda _i: None,
            tick_for=lambda _u: Decimal("0.01"),
            session_resolver=lambda _dt: SessionProfileName.MAIN,
            clock=clock,
        )
        ems2 = EmsController(
            executor=adapter2,
            wal_store=PostgresWalStore(app_engine, limits=_limits, clock=clock),
            approval_consumer=None,
            clock=clock,
        )
        recovery = _make_recovery(app_engine, sim, clock, adapter2, ems2, grace_s=30.0)
        r1 = await recovery.recover_non_terminal(intent.account_id)
        assert r1.all_resolved, r1.model_dump()
        assert r1.items[0].action == "SYNCED_FROM_BROKER"
        assert r1.items[0].fills_recorded == 1
        assert r1.items[0].final_status == OrderStatus.PARTIALLY_FILLED

        ou = db_paper_order_uuid(intent.intent_id)
        fills_cnt = int(
            _db_scalar_sync(
                app_engine,
                "SELECT count(*) FROM fills WHERE order_uuid=:u",
                {"u": ou},
            )
        )
        assert fills_cnt == 1
        # qty_lots in DB must be 1 lot (not 10 shares, not 10 lots).
        assert (
            int(
                _db_scalar_sync(
                    app_engine,
                    "SELECT qty_lots FROM fills WHERE order_uuid=:u",
                    {"u": ou},
                )
            )
            == 1
        )
        pos_lots = int(
            _db_scalar_sync(
                app_engine,
                "SELECT COALESCE(SUM(qty_lots_delta),0) FROM position_ledger WHERE account_id=:a",
                {"a": intent.account_id},
            )
        )
        assert pos_lots == 1

        # Second recovery sweep (repeat restart) must dedup fill and commission.
        r2 = await recovery.recover_non_terminal(intent.account_id)
        assert r2.all_resolved
        assert r2.items[0].fills_recorded == 0
        assert r2.items[0].fills_duplicate_skipped == 1
        assert int(_db_scalar_sync(app_engine, "SELECT count(*) FROM fills")) == 1
        comm_rows = int(
            _db_scalar_sync(
                app_engine,
                "SELECT count(*) FROM cash_ledger WHERE account_id=:a AND entry_type='COMMISSION'",
                {"a": intent.account_id},
            )
        )
        assert comm_rows == 1
        assert sim.post_attempts == 1

    async def wrap() -> None:
        with tmpl.clone() as (app_e, _own_e):
            await run(app_e)

    asyncio.run(wrap())


def test_not_found_50005_outside_grace_rejects_releases_reservation_no_retry_clean_reconcile(
    tmpl: MigratedTemplate,
) -> None:
    async def run(app_engine: Engine) -> None:
        sim = SimBrokerTransport()
        clock = SystemClock()
        limits, _signal, intent, _res = await _create_timeout_submission_unknown(
            app_engine, sim, clock, timeout_after_accept=False
        )
        assert len(sim.orders) == 0  # broker never accepted the order
        ou = db_paper_order_uuid(intent.intent_id)

        adapter2 = TInvestSandboxExecutionAdapter(
            sim,
            wal_guard=lambda _i: None,
            tick_for=lambda _u: Decimal("0.01"),
            session_resolver=lambda _dt: SessionProfileName.MAIN,
            clock=clock,
        )
        ems2 = EmsController(
            executor=adapter2,
            wal_store=PostgresWalStore(app_engine, limits=limits, clock=clock),
            approval_consumer=None,
            clock=clock,
        )
        recovery = _make_recovery(app_engine, sim, clock, adapter2, ems2, grace_s=0.0)
        report = await recovery.recover_non_terminal(intent.account_id)
        assert report.all_resolved, report.model_dump()
        assert report.not_found_50005_count >= 1
        assert report.items[0].action == "NOT_FOUND_50005_REJECTED"
        assert report.items[0].final_status == OrderStatus.REJECTED
        assert sim.post_attempts == 1  # NO blind resend after 50005!
        assert sim.cancel_attempts == 0
        assert (
            int(
                _db_scalar_sync(
                    app_engine,
                    "SELECT count(*) FROM cash_reservations WHERE order_uuid=:u AND status='ACTIVE'",
                    {"u": ou},
                )
            )
            == 0
        )

        broker_client = TInvestSandboxBrokerClient(sim, lot_sizes={intent.instrument_uid: LOT_SIZE})
        rec_runner = PeriodicReconcileRunner(
            app_engine,
            broker=broker_client,
            account_id=intent.account_id,
            limits=limits,
            clock=clock,
            interval_seconds=300.0,
        )
        rec = await rec_runner.reconcile_once()
        assert rec.is_clean, rec.findings
        assert _verify_audit_sync(app_engine) > 0

    async def wrap() -> None:
        with tmpl.clone() as (app_e, _own_e):
            await run(app_e)

    asyncio.run(wrap())


def test_not_found_50005_within_grace_stays_pending_and_blocks_new_entries(
    tmpl: MigratedTemplate,
) -> None:
    async def run(app_engine: Engine) -> None:
        sim = SimBrokerTransport()
        clock = SystemClock()
        _limits, _signal, intent, _res = await _create_timeout_submission_unknown(
            app_engine, sim, clock, timeout_after_accept=False
        )
        adapter2 = TInvestSandboxExecutionAdapter(
            sim,
            wal_guard=lambda _i: None,
            tick_for=lambda _u: Decimal("0.01"),
            session_resolver=lambda _dt: SessionProfileName.MAIN,
            clock=clock,
        )
        recovery = _make_recovery(
            app_engine, sim, clock, adapter2, None, grace_s=3600.0, max_polls=1
        )
        report = await recovery.recover_non_terminal(intent.account_id)
        assert report.items[0].action == "NOT_FOUND_GRACE_PENDING"
        assert report.items[0].final_status == OrderStatus.SUBMISSION_UNKNOWN
        assert not report.all_resolved
        assert not report.ready_for_new_orders
        assert report.unresolved_order_uuids == [str(db_paper_order_uuid(intent.intent_id))]
        assert sim.post_attempts == 1

    async def wrap() -> None:
        with tmpl.clone() as (app_e, _own_e):
            await run(app_e)

    asyncio.run(wrap())


def test_expired_local_wal_written_anti_catchup_expires_only_after_broker_50005(
    tmpl: MigratedTemplate,
) -> None:
    async def run(app_engine: Engine) -> None:
        sim = SimBrokerTransport()
        clock = SystemClock()
        from moex_agent.core.enums import AutonomyLevel

        limits, signal, decision, sub = sample_order(clock=clock, autonomy=AutonomyLevel.L2)
        now = clock.now()
        signal = signal.model_copy(
            update={
                "generated_at": now - timedelta(seconds=5),
                "data_asof": now - timedelta(seconds=6),
                "valid_until": now + timedelta(seconds=3),
            }
        )
        intent = sub.intent.model_copy(update={"expires_at": signal.valid_until})
        uid = intent.instrument_uid
        wal = PostgresWalStore(app_engine, limits=limits, clock=clock)
        await wal.save_signal_and_decision(signal, decision)
        set_instrument_params_sync(app_engine, uid, LOT_SIZE)
        await seed_initial_cash(app_engine, intent.account_id, INITIAL_CASH)
        await wal.commit_intent(intent, decision)
        guard = make_broker_wal_guard(app_engine, lot_sizes={uid: LOT_SIZE}, clock=clock)
        guard(intent)
        ou = db_paper_order_uuid(intent.intent_id)
        assert (
            _db_scalar_sync(app_engine, "SELECT status FROM orders WHERE order_uuid=:u", {"u": ou})
            == "WAL_WRITTEN"
        )

        class _ShiftedClock(SystemClock):
            def now(self) -> datetime:
                return super().now() + timedelta(seconds=10)

        recovery = _make_recovery(
            app_engine, sim, _ShiftedClock(), None, None, grace_s=3600.0, max_polls=0
        )
        report = await recovery.recover_non_terminal(intent.account_id)
        assert report.all_resolved, report.model_dump()
        assert report.items[0].action == "EXPIRE_NO_CATCHUP_CONFIRMED_ABSENT"
        assert report.items[0].final_status == OrderStatus.EXPIRED
        assert sim.post_attempts == 0  # NEVER sent to broker!
        assert (
            int(
                _db_scalar_sync(
                    app_engine,
                    "SELECT count(*) FROM cash_reservations WHERE order_uuid=:u AND status='ACTIVE'",
                    {"u": ou},
                )
            )
            == 0
        )

    async def wrap() -> None:
        with tmpl.clone() as (app_e, _own_e):
            await run(app_e)

    asyncio.run(wrap())


def test_broker_unavailable_and_cancel_open_orders_modes(
    tmpl: MigratedTemplate,
) -> None:
    async def run(app_engine: Engine) -> None:
        # Part A: broker UNAVAILABLE -> untouched, fail-closed, reconcile not run.
        sim = SimBrokerTransport()
        clock = SystemClock()
        limits, _signal, intent, _res = await _create_timeout_submission_unknown(
            app_engine, sim, clock, timeout_after_accept=True
        )
        sim.fail_get_state_unavailable = True
        adapter2 = TInvestSandboxExecutionAdapter(
            sim,
            wal_guard=lambda _i: None,
            tick_for=lambda _u: Decimal("0.01"),
            session_resolver=lambda _dt: SessionProfileName.MAIN,
            clock=clock,
        )
        recovery = _make_recovery(app_engine, sim, clock, adapter2, None, grace_s=0.0)
        rep_err = await recovery.recover_non_terminal(
            intent.account_id, reconcile_fn=lambda: asyncio.sleep(0, result=True)
        )
        assert not rep_err.all_resolved
        assert not rep_err.ready_for_new_orders
        assert rep_err.errors[0]["code"] == "BROKER_ORDER_STATE_READ_FAILED"
        assert not rep_err.reconcile_attempted
        assert sim.post_attempts == 1
        sim.fail_get_state_unavailable = False

        # Part B: recover and immediately cancel orphaned broker open order via EMS.
        ems2 = EmsController(
            executor=adapter2,
            wal_store=PostgresWalStore(app_engine, limits=limits, clock=clock),
            approval_consumer=None,
            clock=clock,
        )
        rec_c = _make_recovery(app_engine, sim, clock, adapter2, ems2, grace_s=30.0)
        rep_c = await rec_c.recover_non_terminal(intent.account_id, cancel_open_orders=True)
        assert rep_c.all_resolved, rep_c.model_dump()
        assert rep_c.items[0].final_status == OrderStatus.CANCELED
        assert rep_c.items[0].cancel_note == "CANCELED_OK:CANCELED"
        assert sim.cancel_attempts == 1
        assert sim.post_attempts == 1

    async def wrap() -> None:
        with tmpl.clone() as (app_e, _own_e):
            await run(app_e)

    asyncio.run(wrap())


def test_filled_order_missing_local_fills_healed_and_reconciles_clean(
    tmpl: MigratedTemplate,
) -> None:
    async def run(app_engine: Engine) -> None:
        sim = SimBrokerTransport()
        clock = SystemClock()
        limits, _signal, intent, _res = await _create_timeout_submission_unknown(
            app_engine, sim, clock, timeout_after_accept=True
        )
        ou = db_paper_order_uuid(intent.intent_id)
        ex_id = str(next(iter(sim.orders)))

        comm = (intent.limit_price * Decimal(LOT_SIZE * intent.qty_lots) * COMM_RATE).quantize(
            Decimal("0.000000001")
        )
        sim.fill_order(
            ex_id,
            qty_lots=intent.qty_lots,
            price=intent.limit_price,
            trade_id=f"SIM-{uuid4().hex[:10]}",
            commission=comm,
        )

        # Model PostOrder synchronous FILLED RPC outcome recorded before TradesStream delivered fills:
        # orders.status is already FILLED, but fills / position_ledger / cash postings are absent.
        with app_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE orders SET status = 'FILLED', current_exchange_order_id = :ex"
                    " WHERE order_uuid = :u"
                ),
                {"ex": ex_id, "u": ou},
            )

        assert (
            _db_scalar_sync(
                app_engine, "SELECT count(*) FROM fills WHERE order_uuid = :u", {"u": ou}
            )
            == 0
        )
        local_pos_before = _db_scalar_sync(
            app_engine,
            "SELECT COALESCE(SUM(qty_lots_delta), 0) FROM position_ledger"
            " WHERE account_id = :a AND instrument_uid = :u",
            {"a": intent.account_id, "u": intent.instrument_uid},
        )
        assert int(local_pos_before) == 0
        assert sim.positions_shares[intent.instrument_uid] == intent.qty_lots * LOT_SIZE

        adapter2 = TInvestSandboxExecutionAdapter(
            sim,
            wal_guard=lambda _i: None,
            tick_for=lambda _u: Decimal("0.01"),
            session_resolver=lambda _dt: SessionProfileName.MAIN,
            clock=clock,
        )
        ems2 = EmsController(
            executor=adapter2,
            wal_store=PostgresWalStore(app_engine, limits=limits, clock=clock),
            approval_consumer=None,
            clock=clock,
        )
        recovery = _make_recovery(app_engine, sim, clock, adapter2, ems2, grace_s=0.0)
        report = await recovery.recover_non_terminal(intent.account_id)

        assert report.all_resolved and report.ready_for_new_orders, report.model_dump()
        assert len(report.items) == 1
        item = report.items[0]
        assert item.action == "SYNCED_MISSING_FILLS_ON_FILLED_ORDER", item.model_dump()
        assert item.prior_status == OrderStatus.FILLED and item.final_status == OrderStatus.FILLED
        assert item.status_transitioned is False
        assert item.fills_recorded == 1
        assert item.filled_lots_db_after == intent.qty_lots
        assert item.broker_lots_executed == intent.qty_lots

        assert (
            _db_scalar_sync(
                app_engine, "SELECT status FROM orders WHERE order_uuid = :u", {"u": ou}
            )
            == "FILLED"
        )
        assert (
            int(
                _db_scalar_sync(
                    app_engine,
                    "SELECT qty_lots FROM fills WHERE order_uuid = :u",
                    {"u": ou},
                )
            )
            == intent.qty_lots
        )
        local_pos_after = int(
            _db_scalar_sync(
                app_engine,
                "SELECT COALESCE(SUM(qty_lots_delta), 0) FROM position_ledger"
                " WHERE account_id = :a AND instrument_uid = :u",
                {"a": intent.account_id, "u": intent.instrument_uid},
            )
        )
        assert local_pos_after * LOT_SIZE == sim.positions_shares[intent.instrument_uid]

        comm_posted = _db_scalar_sync(
            app_engine,
            "SELECT COALESCE(SUM(-amount_rub), 0) FROM cash_ledger"
            " WHERE account_id = :a AND entry_type = 'COMMISSION'",
            {"a": intent.account_id},
        )
        assert Decimal(str(comm_posted)) == comm

        # Idempotent re-run: no duplicate fills and no extra commission delta.
        report2 = await recovery.recover_non_terminal(intent.account_id)
        assert report2.all_resolved and report2.scanned_non_terminal == 0

        broker_client = TInvestSandboxBrokerClient(sim, lot_sizes={intent.instrument_uid: LOT_SIZE})
        rec_runner = PeriodicReconcileRunner(
            app_engine,
            broker=broker_client,
            account_id=intent.account_id,
            limits=limits,
            clock=clock,
            interval_seconds=300.0,
        )
        rec = await rec_runner.reconcile_once()
        assert rec.is_clean, rec.findings
        assert _verify_audit_sync(app_engine) > 0

    async def wrap() -> None:
        with tmpl.clone() as (app_e, _own_e):
            await run(app_e)

    asyncio.run(wrap())
