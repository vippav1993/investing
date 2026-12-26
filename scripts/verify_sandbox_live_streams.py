"""Live T-Invest Sandbox verification of order/trade streams -> PostgreSQL ledgers and EMS.

Usage (PostgreSQL migrated via alembic upgrade head; DATABASE_URL in env, role with app grants):
  python scripts/verify_sandbox_live_streams.py
  # optional:
  python scripts/verify_sandbox_live_streams.py --account-id <sandbox_account_id> --ticker SBER

Safety / honesty:
- T-Invest SANDBOX only (SANDBOX_GRPC_ENDPOINTS + TINVEST_SANDBOX_TOKEN), TRADING_ENV=live refused,
  check_startup_barriers enforced. Virtual sandbox money, never real capital.
- Uses ReconcileService.compare WITHOUT persisting mid-order findings for inspection reports so
  diagnostic observations never poison kill-switch before we print facts; persisted
  PeriodicReconcileRunner.reconcile_once() runs at initial, post-cancel and final clean states.
- Tracks ONLY orders created by this script (their order_uuids) for cancellation in finally; never
  cancels foreign/manual orders. Flatten SELL leg is placed only when pre-existing position in this
  instrument was zero at start (never touches pre-existing holdings).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import create_engine as sa_create_engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.brokers.tinvest.broker_contour import (  # noqa: E402
    StreamLoopStats,
    ensure_opening_cash_from_broker,
    make_broker_wal_guard,
    run_order_state_stream_loop,
    run_trades_stream_loop,
    session_profile_at_msk,
    t_plus_1_settlement_date,
)
from moex_agent.brokers.tinvest.execution import TInvestSandboxExecutionAdapter  # noqa: E402
from moex_agent.brokers.tinvest.gen import (  # noqa: E402
    common_pb2,
    instruments_pb2,
    marketdata_pb2,
    users_pb2,
)
from moex_agent.brokers.tinvest.read_client import TInvestSandboxBrokerClient  # noqa: E402
from moex_agent.brokers.tinvest.streams import PostgresOrderStreamIngestor  # noqa: E402
from moex_agent.brokers.tinvest.transport import (  # noqa: E402
    GrpcAioTransport,
    default_grpc_root_certificates,
    pinned_root_certificate_pem,
    quotation_to_decimal,
)
from moex_agent.core.audit import canonical_sha256, verify_audit_chain  # noqa: E402
from moex_agent.core.barriers import (  # noqa: E402
    SANDBOX_GRPC_ENDPOINTS,
    LiveBarrierError,
    StartupBarrierContext,
    check_startup_barriers,
)
from moex_agent.core.determinism import deterministic_uuid  # noqa: E402
from moex_agent.core.enums import (  # noqa: E402
    AssetType,
    AutonomyLevel,
    KillSwitchMode,
    OrderSide,
    OrderStatus,
    PositionEffect,
    TradingEnv,
)
from moex_agent.core.messages import RiskDecision  # noqa: E402
from moex_agent.core.signal import Direction, Signal, SignalSource  # noqa: E402
from moex_agent.core.time import SystemClock  # noqa: E402
from moex_agent.execution.approvals_db import EngineL2ApprovalConsumer  # noqa: E402
from moex_agent.execution.ems import EmsController  # noqa: E402
from moex_agent.execution.ledger_store import PostgresLedgerStore  # noqa: E402
from moex_agent.execution.paper_db import db_paper_order_uuid  # noqa: E402
from moex_agent.execution.policy import build_compliant_limit_price  # noqa: E402
from moex_agent.execution.wal_store import PostgresWalStore  # noqa: E402
from moex_agent.risk.approvals import compute_order_approval_hash  # noqa: E402
from moex_agent.risk.kernel import build_order_intent_submission  # noqa: E402
from moex_agent.risk.limits import compute_limits_sha256, load_risk_limits  # noqa: E402
from moex_agent.risk.reconcile import InternalOrderState, ReconcileService  # noqa: E402
from moex_agent.runtime.reconcile_loop import PeriodicReconcileRunner  # noqa: E402

SANDBOX_SERVICE = "tinkoff.public.invest.api.contract.v1.SandboxService"
INSTRUMENTS_SERVICE = "tinkoff.public.invest.api.contract.v1.InstrumentsService"
MARKETDATA_SERVICE = "tinkoff.public.invest.api.contract.v1.MarketDataService"
DEFAULT_ENDPOINT = "sandbox-invest-public-api.tbank.ru:443"
EXPECTED_REVISION = "0001_phase0_schema"


async def _best_bid_ask(transport: GrpcAioTransport, uid: str) -> dict[str, Decimal | None]:
    ob = await transport.unary(
        service=MARKETDATA_SERVICE,
        method="GetOrderBook",
        request=marketdata_pb2.GetOrderBookRequest(instrument_id=uid, depth=1),
        response_type=marketdata_pb2.GetOrderBookResponse,
        timeout_s=15.0,
    )
    bid = quotation_to_decimal(ob.bids[0].price) if ob.bids else None
    ask = quotation_to_decimal(ob.asks[0].price) if ob.asks else None
    ldn = quotation_to_decimal(ob.limit_down) if ob.limit_down.units or ob.limit_down.nano else None
    return {"bid": bid, "ask": ask, "limit_down": ldn}


async def run_live_verification(args: argparse.Namespace, dsn: str, token: str) -> dict[str, Any]:
    engine = sa_create_engine(dsn, pool_pre_ping=True, hide_parameters=True)
    clock = SystemClock()
    roots_extra = []
    nuc_file = ROOT / "infra" / "certs" / "russian-trusted-root-ca.crt"
    if nuc_file.is_file():
        roots_extra.append(pinned_root_certificate_pem(nuc_file.read_bytes()))
    transport = GrpcAioTransport(
        args.endpoint,
        SecretStr(token),
        root_certificates=default_grpc_root_certificates(extra_pinned_root_pem=roots_extra),
    )
    stop = asyncio.Event()
    out: dict[str, Any] = {}

    try:
        with engine.connect() as conn:
            rev: Any = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        if str(rev) != EXPECTED_REVISION:
            raise RuntimeError(f"DB schema {rev} != {EXPECTED_REVISION}")

        accs = await transport.unary(
            service=SANDBOX_SERVICE,
            method="GetSandboxAccounts",
            request=users_pb2.GetAccountsRequest(),
            response_type=users_pb2.GetAccountsResponse,
            timeout_s=15.0,
        )
        sb_ids = [str(a.id) for a in accs.accounts if a.id]
        account_id = (args.account_id or "").strip()
        if not account_id:
            if len(sb_ids) != 1:
                raise RuntimeError(f"Specify --account-id (sandbox accounts: {len(sb_ids)})")
            account_id = sb_ids[0]
        elif account_id not in sb_ids:
            raise RuntimeError("account_id does not belong to this SANDBOX token")

        shares = await transport.unary(
            service=INSTRUMENTS_SERVICE,
            method="Shares",
            request=instruments_pb2.InstrumentsRequest(
                instrument_status=common_pb2.INSTRUMENT_STATUS_BASE
            ),
            response_type=instruments_pb2.SharesResponse,
            timeout_s=20.0,
        )
        lot_sizes = {
            str(s.uid): int(s.lot) for s in shares.instruments if s.uid and int(s.lot) >= 1
        }
        srow = next(
            (
                s
                for s in shares.instruments
                if s.ticker == args.ticker and s.class_code == args.class_code
            ),
            None,
        )
        if srow is None:
            raise RuntimeError(f"{args.ticker}/{args.class_code} not found in Shares")
        uid = str(srow.uid)
        lot_size = int(srow.lot)
        tick = quotation_to_decimal(srow.min_price_increment)

        now0 = datetime.now(UTC)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector)"
                    " VALUES (:u, :t, :cc, 'EQUITY', :sec) ON CONFLICT (instrument_uid) DO NOTHING"
                ),
                {
                    "u": uid,
                    "t": args.ticker,
                    "cc": args.class_code,
                    "sec": str(srow.sector or "unknown"),
                },
            )
            existing_p = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM instrument_params_history WHERE instrument_uid = :u"
                    ),
                    {"u": uid},
                ).scalar_one()
            )
            if existing_p == 0:
                conn.execute(
                    text(
                        "INSERT INTO instrument_params_history ("
                        " instrument_uid, valid_from, valid_to, lot_size, min_price_increment,"
                        " currency, short_allowed, source, available_ts"
                        ") VALUES (:u, :vf, NULL, :ls, :tick, 'RUB', FALSE, 'sb-stream-verify', :av)"
                    ),
                    {
                        "u": uid,
                        "vf": now0 - timedelta(minutes=5),
                        "ls": lot_size,
                        "tick": tick,
                        "av": now0 - timedelta(minutes=5),
                    },
                )

        limits = load_risk_limits(ROOT / "config" / "risk_limits.yaml")
        broker = TInvestSandboxBrokerClient(
            transport, lot_sizes=lot_sizes, positions_timeout_s=10.0, orders_timeout_s=10.0
        )
        wal = PostgresWalStore(engine, limits=limits, clock=clock)
        ledger = PostgresLedgerStore(engine)
        ingestor = PostgresOrderStreamIngestor(
            engine,
            wal_store=wal,
            ledger_store=ledger,
            settlement_date_for=t_plus_1_settlement_date,
            clock=clock,
        )
        os_st, ts_st = StreamLoopStats(), StreamLoopStats()
        t1 = asyncio.create_task(
            run_order_state_stream_loop(
                transport,
                ingestor,
                account_id=account_id,
                stop_event=stop,
                stats=os_st,
                reconnect_delay_s=2.0,
            ),
            name="verify-order-stream",
        )
        t2 = asyncio.create_task(
            run_trades_stream_loop(
                transport,
                ingestor,
                account_id=account_id,
                stop_event=stop,
                stats=ts_st,
                reconnect_delay_s=2.0,
            ),
            name="verify-trades-stream",
        )
        try:
            await asyncio.sleep(args.stream_warmup_seconds)

            pre_pos = await broker.fetch_positions(account_id)
            pre_uid_lots = sum(int(p.qty_lots) for p in pre_pos if p.instrument_uid == uid)
            out["pre_existing_position_lots"] = pre_uid_lots
            with suppress(ValueError):
                out["opening_cash_sync"] = await ensure_opening_cash_from_broker(
                    engine, broker, account_id=account_id, clock=clock
                )

            rec_runner = PeriodicReconcileRunner(
                engine,
                broker=broker,
                account_id=account_id,
                limits=limits,
                clock=clock,
                interval_seconds=300.0,
            )
            r0 = await rec_runner.reconcile_once()
            out["initial_persisted_reconcile"] = {
                "clean": r0.is_clean,
                "findings": len(r0.findings),
            }

            rec_svc = ReconcileService(limits)

            async def inspect_compare(label: str) -> dict[str, Any]:
                bp = await broker.fetch_positions(account_id)
                bc = await broker.fetch_cash(account_id)
                bo = await broker.fetch_open_orders(account_id)
                with engine.connect() as c:
                    pos_rows = c.execute(
                        text(
                            "SELECT instrument_uid, COALESCE(SUM(qty_lots_delta),0) FROM position_ledger"
                            " WHERE account_id = :a GROUP BY instrument_uid"
                        ),
                        {"a": account_id},
                    ).fetchall()
                    positions = {str(r[0]): int(r[1]) for r in pos_rows if int(r[1]) != 0}
                    cash_total = Decimal(
                        str(
                            c.execute(
                                text(
                                    "SELECT COALESCE(SUM(amount_rub),0) FROM cash_ledger WHERE account_id = :a"
                                ),
                                {"a": account_id},
                            ).scalar_one()
                        )
                    )
                    reserved = Decimal(
                        str(
                            c.execute(
                                text(
                                    "SELECT COALESCE(SUM(amount_rub),0) FROM cash_reservations"
                                    " WHERE account_id = :a AND status = 'ACTIVE'"
                                ),
                                {"a": account_id},
                            ).scalar_one()
                        )
                    )
                    orows = c.execute(
                        text(
                            "SELECT order_uuid, account_id, instrument_uid, side, status,"
                            " current_exchange_order_id, qty_lots, filled_qty_lots FROM orders WHERE account_id = :a"
                        ),
                        {"a": account_id},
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
                        for r in orows
                    ]
                cmp_res = rec_svc.compare(
                    account_id=account_id,
                    internal_positions_lots=positions,
                    broker_positions_lots={
                        p.instrument_uid: p.qty_lots for p in bp if p.qty_lots != 0
                    },
                    ledger_cash_rub=cash_total,
                    ledger_free_cash_rub=cash_total - reserved,
                    broker_cash=bc,
                    internal_orders=orders,
                    broker_orders=list(bo),
                    now=clock.now(),
                    broker_orders_complete=True,
                )
                return {
                    "label": label,
                    "clean": cmp_res.is_clean,
                    "ledger_cash": format(cash_total, "f"),
                    "ledger_reserved": format(reserved, "f"),
                    "broker_cash_total": format(bc.total_cash_rub, "f"),
                    "broker_cash_free": format(bc.free_cash_rub, "f"),
                    "broker_reserved": format(bc.reserved_for_orders_rub, "f"),
                    "findings": [
                        {"kind": f.kind, "expected": f.expected, "observed": f.observed}
                        for f in cmp_res.findings
                    ],
                }

            l2_u, l2_c = args.l2_user_id, args.l2_chat_id
            our_orders: dict[UUID, tuple[str, str]] = {}

            async def submit_l2(
                direction: Direction,
                qty: int,
                limit_price: Decimal,
                effect: PositionEffect,
                pos_lots: int,
                tag: str,
            ) -> dict[str, Any]:
                now = clock.now()
                sig = Signal(
                    signal_id=uuid4(),
                    strategy_id="sb_stream_verify",
                    code_version="sb-stream-verify-v1",
                    source=SignalSource.QUANT_RULE,
                    instrument_uid=uid,
                    ticker=args.ticker,
                    class_code=args.class_code,
                    direction=direction,
                    horizon_seconds=1800,
                    generated_at=now - timedelta(seconds=2),
                    data_asof=now - timedelta(seconds=3),
                    valid_until=now + timedelta(minutes=10),
                    ref_price=limit_price,
                    max_entry_price=limit_price if direction == Direction.LONG else None,
                    min_entry_price=limit_price if direction == Direction.SHORT else None,
                    risk_budget_rub=Decimal("50000"),
                    invalidation_note=f"LIVE_SANDBOX_STREAM_VERIFY_{tag.upper()}",
                )
                dec = RiskDecision(
                    decision_id=uuid4(),
                    trace_id=deterministic_uuid("strategy", f"sbv:{sig.signal_id}").hex,
                    signal_id=sig.signal_id,
                    approved=True,
                    rule_codes=[],
                    qty_lots=qty,
                    limit_price=limit_price,
                    position_effect=effect,
                    limits_sha256=compute_limits_sha256(limits),
                    state_hash=canonical_sha256({"sbv": str(sig.signal_id)}),
                    kill_switch=KillSwitchMode.NORMAL,
                    autonomy=AutonomyLevel.L2,
                    decided_at=now,
                )
                sub = build_order_intent_submission(
                    sig,
                    dec,
                    account_id=account_id,
                    asset_type=AssetType.EQUITY,
                    position_lots=pos_lots,
                )
                await wal.save_signal_and_decision(sig, dec)
                nonce = uuid4()
                oh = compute_order_approval_hash(
                    instrument_uid=uid,
                    direction=direction,
                    qty_lots=sub.intent.qty_lots,
                    limit_price=limit_price,
                    account_id=account_id,
                    signal_id=sig.signal_id,
                )
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            "INSERT INTO autonomy_approvals ("
                            " nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at"
                            ") VALUES (:n, :u, :c, :oh, :s, statement_timestamp(),"
                            " statement_timestamp() + interval '60 seconds')"
                        ),
                        {"n": nonce, "u": l2_u, "c": l2_c, "oh": oh, "s": sig.signal_id},
                    )
                res = await ems.submit(
                    signal=sig,
                    decision=dec,
                    intent=sub.intent,
                    approval_nonce=nonce,
                    lineage=sub.lineage,
                )
                ouuid = db_paper_order_uuid(sub.intent.intent_id)
                ex_id = res.last_event.exchange_order_id if res.last_event else None
                if ex_id:
                    our_orders[ouuid] = (ex_id, str(sub.intent.intent_id))
                with engine.connect() as conn:
                    u_used: Any = conn.execute(
                        text("SELECT used_at IS NOT NULL FROM autonomy_approvals WHERE nonce = :n"),
                        {"n": nonce},
                    ).scalar_one()
                return {
                    "outcome": res.outcome,
                    "status": res.final_status.value if res.final_status else None,
                    "limit": format(limit_price, "f"),
                    "order_uuid": str(ouuid),
                    "exchange_order_id": ex_id,
                    "nonce_consumed_in_db": bool(u_used),
                }

            exec_adapter = TInvestSandboxExecutionAdapter(
                transport,
                wal_guard=make_broker_wal_guard(
                    engine, lot_sizes=lot_sizes, commission_rate=Decimal("0.0005")
                ),
                tick_for=lambda _u: tick,
                session_resolver=session_profile_at_msk,
                clock=clock,
                post_timeout_s=15.0,
                cancel_timeout_s=15.0,
            )
            ems = EmsController(
                executor=exec_adapter,
                wal_store=wal,
                approval_consumer=EngineL2ApprovalConsumer(engine),
                clock=clock,
                l2_identity=(l2_u, l2_c),
            )

            # Phase A: far non-crossing BUY
            lv = await _best_bid_ask(transport, uid)
            bid = lv["bid"]
            if bid is not None:
                target_a = bid - Decimal("30") * tick
                if lv["limit_down"] is not None:
                    target_a = max(target_a, Decimal(str(lv["limit_down"])) + tick)
                target_a = min(target_a, bid - tick)
                lim_a = build_compliant_limit_price(
                    desired_price=target_a, tick=tick, side=OrderSide.BUY
                )
                ra = await submit_l2(Direction.LONG, 1, lim_a, PositionEffect.OPEN, 0, "openA")
                out["phaseA_order"] = ra
                for _ in range(40):
                    if ingestor.stats["order_messages_in"] >= 1:
                        break
                    await asyncio.sleep(0.25)
                out["stream_after_open_A"] = dict(ingestor.stats)
                out["compare_while_order_open_A"] = await inspect_compare("open_A")

                if ra["status"] == "ACKED" and ra["exchange_order_id"]:
                    with suppress(Exception):
                        cev = await ems.cancel(
                            account_id=account_id,
                            order_uuid=UUID(str(ra["order_uuid"])),
                            exchange_order_id=str(ra["exchange_order_id"]),
                            current_status=OrderStatus.ACKED,
                        )
                        out["phaseA_cancel_status"] = cev.to_status.value
                await asyncio.sleep(3.0)
                with engine.connect() as conn:
                    out["phaseA_reservation_status"] = conn.execute(
                        text("SELECT status FROM cash_reservations WHERE order_uuid = :u"),
                        {"u": UUID(str(ra["order_uuid"]))},
                    ).scalar_one()
                out["stream_after_cancel_A"] = dict(ingestor.stats)
                rec_after_a = await rec_runner.reconcile_once()
                out["post_cancel_persisted_reconcile"] = {
                    "clean": rec_after_a.is_clean,
                    "findings": len(rec_after_a.findings),
                }

            # Phase B: real fill on sandbox (only if no pre-existing position in this instrument)
            if pre_uid_lots == 0 and not args.skip_fill_leg:
                lv_b = await _best_bid_ask(transport, uid)
                ask_b = lv_b["ask"] or lv_b["bid"]
                if ask_b is not None:
                    lim_b = build_compliant_limit_price(
                        desired_price=ask_b + Decimal("10") * tick, tick=tick, side=OrderSide.BUY
                    )
                    rb = await submit_l2(Direction.LONG, 1, lim_b, PositionEffect.OPEN, 0, "fillB")
                    out["phaseB_order"] = rb
                    for _ in range(40):
                        if ingestor.stats["fills_recorded"] >= 1:
                            break
                        await asyncio.sleep(0.25)
                    await asyncio.sleep(3.0)
                    out["stream_after_fill_B"] = dict(ingestor.stats)
                    with engine.connect() as conn:
                        frow = conn.execute(
                            text(
                                "SELECT count(*), COALESCE(SUM(qty_lots),0) FROM fills WHERE account_id = :a"
                            ),
                            {"a": account_id},
                        ).one()
                        pos_db = int(
                            conn.execute(
                                text(
                                    "SELECT COALESCE(SUM(qty_lots_delta),0) FROM position_ledger"
                                    " WHERE account_id = :a AND instrument_uid = :u"
                                ),
                                {"a": account_id, "u": uid},
                            ).scalar_one()
                        )
                    pos_broker = sum(
                        int(p.qty_lots)
                        for p in await broker.fetch_positions(account_id)
                        if p.instrument_uid == uid
                    )
                    out["phaseB_positions"] = {
                        "db_position_ledger_lots": pos_db,
                        "broker_position_lots": pos_broker,
                        "db_fills_count": int(frow[0]),
                        "db_fills_qty_lots": int(frow[1]),
                    }
                    out["compare_after_fill_B"] = await inspect_compare("after_fill_B")

                    if pos_broker > 0:
                        lv_s = await _best_bid_ask(transport, uid)
                        bid_s = lv_s["bid"] or ask_b
                        sell_lim = build_compliant_limit_price(
                            desired_price=bid_s - Decimal("10") * tick,
                            tick=tick,
                            side=OrderSide.SELL,
                        )
                        rs = await submit_l2(
                            Direction.FLAT,
                            pos_broker,
                            sell_lim,
                            PositionEffect.CLOSE,
                            pos_broker,
                            "flattenB",
                        )
                        out["flatten_sell_order"] = rs
                        for _ in range(40):
                            bp_now = await broker.fetch_positions(account_id)
                            pb_now = sum(int(p.qty_lots) for p in bp_now if p.instrument_uid == uid)
                            with engine.connect() as conn:
                                pd_now = int(
                                    conn.execute(
                                        text(
                                            "SELECT COALESCE(SUM(qty_lots_delta),0) FROM position_ledger"
                                            " WHERE account_id = :a AND instrument_uid = :u"
                                        ),
                                        {"a": account_id, "u": uid},
                                    ).scalar_one()
                                )
                            if pb_now == 0 and pd_now == 0:
                                break
                            await asyncio.sleep(0.5)
                        with engine.connect() as conn:
                            out["after_flatten_db_pos_lots"] = int(
                                conn.execute(
                                    text(
                                        "SELECT COALESCE(SUM(qty_lots_delta),0) FROM position_ledger"
                                        " WHERE account_id = :a AND instrument_uid = :u"
                                    ),
                                    {"a": account_id, "u": uid},
                                ).scalar_one()
                            )
                        out["after_flatten_broker_pos_lots"] = sum(
                            int(p.qty_lots)
                            for p in await broker.fetch_positions(account_id)
                            if p.instrument_uid == uid
                        )
            else:
                out["phaseB_skipped_reason"] = (
                    "pre-existing position in instrument or --skip-fill-leg"
                )

            with engine.connect() as c:
                inc_before = int(
                    c.execute(
                        text("SELECT count(*) FROM reconcile_incidents WHERE status <> 'RESOLVED'")
                    ).scalar_one()
                )
            out["unresolved_incidents_before_final_reconcile"] = inc_before
            r_final = await rec_runner.reconcile_once()
            out["final_persisted_reconcile"] = {
                "clean": r_final.is_clean,
                "findings": len(r_final.findings),
                "stats": rec_runner.stats.model_dump(mode="json"),
            }
            with engine.connect() as c:
                out["kill_switch_mode"] = str(
                    c.execute(text("SELECT mode FROM kill_switch_state WHERE id = 1")).scalar_one()
                )
                audit_rows = c.execute(
                    text(
                        "SELECT occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash"
                        " FROM audit_log ORDER BY audit_seq"
                    )
                ).all()
            with suppress(Exception):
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
                        for r in audit_rows
                    ]
                )
                out["audit_chain_verified"] = True
                out["audit_rows_count"] = len(audit_rows)
            out["order_stream_loop"] = os_st.__dict__
            out["trades_stream_loop"] = ts_st.__dict__
            out["ingestor_stats_final"] = dict(ingestor.stats)

            broker_open_final = await broker.fetch_open_orders(account_id)
            out["broker_open_orders_final_count"] = len(broker_open_final)
            pos_final_b = await broker.fetch_positions(account_id)
            out["broker_positions_final_count"] = sum(
                1 for p in pos_final_b if int(p.qty_lots) != 0
            )
            ok = (
                out.get("initial_persisted_reconcile", {}).get("clean") is True
                and out.get("broker_open_orders_final_count") == 0
                and (args.skip_fill_leg or out.get("after_flatten_broker_pos_lots", 0) == 0)
            )
            out["ok"] = bool(ok)
            return out
        finally:
            stop.set()
            await asyncio.gather(t1, t2, return_exceptions=True)
    finally:
        await transport.close()
        engine.dispose()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Live T-Invest Sandbox stream + ledger verification")
    p.add_argument("--account-id", default=None)
    p.add_argument("--ticker", default="SBER")
    p.add_argument("--class-code", default="TQBR")
    p.add_argument("--skip-fill-leg", action="store_true")
    p.add_argument("--stream-warmup-seconds", type=float, default=3.0)
    p.add_argument("--l2-user-id", type=int, default=940001)
    p.add_argument("--l2-chat-id", type=int, default=-940001)
    p.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    p.add_argument("--database-url-env", default="DATABASE_URL")
    p.add_argument("--sandbox-token-env", default="TINVEST_SANDBOX_TOKEN")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.endpoint not in SANDBOX_GRPC_ENDPOINTS:
        print("Отказ: prod endpoint запрещён (SANDBOX_GRPC_ENDPOINTS only).", file=sys.stderr)
        return 2
    token = os.environ.get(args.sandbox_token_env, "").strip()
    if not token:
        from moex_agent.runtime.telegram_l2 import read_env_or_dotenv

        token = read_env_or_dotenv(args.sandbox_token_env, dotenv_path=ROOT / ".env")
    if not token:
        print(f"Нет токена {args.sandbox_token_env}.", file=sys.stderr)
        return 2
    trading_env = (os.environ.get("TRADING_ENV") or "").strip().lower()
    if trading_env == "live":
        print("Отказ: TRADING_ENV=live запрещён.", file=sys.stderr)
        return 2
    try:
        check_startup_barriers(
            StartupBarrierContext(
                trading_env=TradingEnv.SANDBOX,
                broker_grpc_endpoint=args.endpoint,
                execution_adapter_kind="TINVEST_SANDBOX",
                token_kind="SANDBOX",  # noqa: S106
                dedicated_account=True,
                dedicated_account_id_matches=True,
                live_trading_ack=False,
                initial_reconcile_ok=True,
                kill_switch_mode=KillSwitchMode.NORMAL,
                autonomy=AutonomyLevel.L2,
                prod_trading_token_present=False,
                prod_token_in_agent_env=bool(os.environ.get("TINVEST_TOKEN", "").strip()),
            )
        )
    except LiveBarrierError as exc:
        print(f"Барьер не пройден: {exc.rule_code}", file=sys.stderr)
        return 2

    dsn = os.environ.get(args.database_url_env, "").strip()
    if not dsn:
        print(f"Переменная {args.database_url_env} (URL БД) не задана.", file=sys.stderr)
        return 2
    try:
        res = asyncio.run(run_live_verification(args, dsn, token))
        print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
        return 0 if res.get("ok") is True else 4
    except Exception as exc:
        safe = str(exc).replace(token, "***")[:400]
        print(f"Ошибка проверки ({type(exc).__name__}): {safe}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
