"""Live T-Invest Sandbox end-to-end verification of crash/restart order recovery (ADR-0019).

Usage (fresh/migrated PostgreSQL DB with alembic upgrade head; DATABASE_URL env or --database-url-env):
  python scripts/verify_sandbox_order_recovery.py
  python scripts/verify_sandbox_order_recovery.py --account-id <sandbox_account_id> --ticker SBER

Safety:
- T-Invest SANDBOX only (SANDBOX_GRPC_ENDPOINTS + TINVEST_SANDBOX_TOKEN), TRADING_ENV=live refused,
  check_startup_barriers enforced. Virtual money only. Tokens never printed (masked on errors).
- Never fabricates trade IDs and never replays PostOrder for an unknown order. `before_send` drop mode
  does NOT send PostSandboxOrder to the broker at all (simulates network cut before request reached broker);
  `after_accept` drop mode sends the real RPC to sandbox and raises DEADLINE_EXCEEDED to our EMS AFTER the
  broker accepted the order (simulates lost response after acceptance — textbook SUBMISSION_UNKNOWN).
- Cleanup tracks ONLY order intents created by this script and never touches foreign/manual orders. Flatten
  SELL leg is placed only if pre-existing position in this instrument was zero at start and --keep-position
  is not set.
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
from typing import Any, Literal, TypeVar
from uuid import UUID, uuid4

import grpc
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.brokers.tinvest.broker_contour import (  # noqa: E402
    StreamLoopStats,
    ensure_opening_cash_from_broker,
    make_broker_wal_guard,
    run_order_state_stream_loop,
    session_profile_at_msk,
    t_plus_1_settlement_date,
)
from moex_agent.brokers.tinvest.execution import TInvestSandboxExecutionAdapter  # noqa: E402
from moex_agent.brokers.tinvest.gen import (  # noqa: E402
    common_pb2,
    instruments_pb2,
    marketdata_pb2,
    orders_pb2,
    users_pb2,
)
from moex_agent.brokers.tinvest.order_recovery import TInvestOrderRecovery  # noqa: E402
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
from moex_agent.runtime.reconcile_loop import PeriodicReconcileRunner  # noqa: E402
from moex_agent.runtime.telegram_l2 import read_env_or_dotenv  # noqa: E402

_T = TypeVar("_T")

SANDBOX_SERVICE = "tinkoff.public.invest.api.contract.v1.SandboxService"
INSTRUMENTS_SERVICE = "tinkoff.public.invest.api.contract.v1.InstrumentsService"
MARKETDATA_SERVICE = "tinkoff.public.invest.api.contract.v1.MarketDataService"
DEFAULT_ENDPOINT = "sandbox-invest-public-api.tbank.ru:443"
EXPECTED_REVISION = "0001_phase0_schema"

DropMode = Literal["none", "after_accept", "before_send"]


class ScriptedDropTransport:
    """Wraps real GrpcAioTransport and selectively drops PostSandboxOrder response/request once."""

    def __init__(self, real: GrpcAioTransport) -> None:
        self.real = real
        self.mode: DropMode = "none"
        self.post_calls = 0
        self.get_order_state_calls: list[tuple[str, int]] = []

    async def unary(
        self,
        *,
        service: str,
        method: str,
        request: Any,
        response_type: type[_T],
        timeout_s: float,
    ) -> _T:
        if method == "PostSandboxOrder":
            self.post_calls += 1
            mode = self.mode
            self.mode = "none"
            if mode == "before_send":
                raise grpc.aio.AioRpcError(
                    grpc.StatusCode.DEADLINE_EXCEEDED,
                    None,
                    None,
                    "simulated drop before broker request reached server",
                    "",
                )
            resp = await self.real.unary(
                service=service,
                method=method,
                request=request,
                response_type=response_type,
                timeout_s=timeout_s,
            )
            if mode == "after_accept":
                raise grpc.aio.AioRpcError(
                    grpc.StatusCode.DEADLINE_EXCEEDED,
                    None,
                    None,
                    "simulated drop AFTER broker accepted PostOrder",
                    "",
                )
            return resp

        if method == "GetSandboxOrderState":
            self.get_order_state_calls.append((str(request.order_id), int(request.order_id_type)))
        return await self.real.unary(
            service=service,
            method=method,
            request=request,
            response_type=response_type,
            timeout_s=timeout_s,
        )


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
    engine = create_engine(dsn, pool_pre_ping=True, hide_parameters=True)
    clock = SystemClock()
    roots_extra = []
    nuc_file = ROOT / "infra" / "certs" / "russian-trusted-root-ca.crt"
    if nuc_file.is_file():
        roots_extra.append(pinned_root_certificate_pem(nuc_file.read_bytes()))
    real_transport = GrpcAioTransport(
        args.endpoint,
        SecretStr(token),
        root_certificates=default_grpc_root_certificates(extra_pinned_root_pem=roots_extra),
    )
    transport = ScriptedDropTransport(real_transport)
    out: dict[str, Any] = {"cleanup_errors": []}

    account_id = ""
    uid = ""
    lot_sizes: dict[str, int] = {}
    tick = Decimal("0.01")
    limits: Any = load_risk_limits(ROOT / "config" / "risk_limits.yaml")
    our_order_uuids: set[UUID] = set()
    our_idem_keys: set[str] = set()
    pre_existing_pos_lots = 0
    rec_runner: PeriodicReconcileRunner | None = None

    try:
        with engine.connect() as conn:
            rev: Any = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        if str(rev) != EXPECTED_REVISION:
            raise RuntimeError(f"DB schema {rev} != {EXPECTED_REVISION}")

        accs = await real_transport.unary(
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

        shares = await real_transport.unary(
            service=INSTRUMENTS_SERVICE,
            method="Shares",
            request=instruments_pb2.InstrumentsRequest(
                instrument_status=common_pb2.INSTRUMENT_STATUS_BASE
            ),
            response_type=instruments_pb2.SharesResponse,
            timeout_s=20.0,
        )
        lot_sizes = {}
        srow: Any = None
        for s in shares.instruments:
            if s.uid and int(s.lot) >= 1:
                lot_sizes[str(s.uid)] = int(s.lot)
            if str(s.ticker) == args.ticker and str(s.class_code) == args.class_code:
                srow = s
        if srow is None:
            raise RuntimeError(f"{args.ticker}/{args.class_code} not found in Shares")
        uid = str(srow.uid)
        lot_size = int(srow.lot)
        tick = quotation_to_decimal(srow.min_price_increment)
        lot_sizes[uid] = lot_size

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
            conn.execute(
                text(
                    "INSERT INTO instrument_params_history ("
                    " instrument_uid, valid_from, lot_size, min_price_increment, currency,"
                    " short_allowed, source, available_ts)"
                    " SELECT :u, :vf, :ls, :tick, 'RUB', FALSE, 'sb-recovery-verify', :av"
                    " WHERE NOT EXISTS ("
                    "   SELECT 1 FROM instrument_params_history WHERE instrument_uid = :u"
                    " )"
                ),
                {
                    "u": uid,
                    "vf": now0 - timedelta(minutes=10),
                    "ls": lot_size,
                    "tick": tick,
                    "av": now0 - timedelta(minutes=10),
                },
            )

        limits = load_risk_limits(ROOT / "config" / "risk_limits.yaml")
        broker = TInvestSandboxBrokerClient(
            real_transport, lot_sizes=lot_sizes, positions_timeout_s=10.0, orders_timeout_s=10.0
        )

        def make_ems_stack() -> tuple[PostgresWalStore, EmsController]:
            wal_s = PostgresWalStore(engine, limits=limits, clock=clock)
            adapter_s = TInvestSandboxExecutionAdapter(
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
            ems_s = EmsController(
                executor=adapter_s,
                wal_store=wal_s,
                approval_consumer=EngineL2ApprovalConsumer(engine),
                clock=clock,
                l2_identity=(args.l2_user_id, args.l2_chat_id),
            )
            return wal_s, ems_s

        def make_recovery(
            *, grace_s: float, poll_interval_s: float, max_polls: int
        ) -> tuple[TInvestOrderRecovery, EmsController]:
            wal_s = PostgresWalStore(engine, limits=limits, clock=clock)
            adapter_s = TInvestSandboxExecutionAdapter(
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
            ems_s = EmsController(
                executor=adapter_s,
                wal_store=wal_s,
                approval_consumer=EngineL2ApprovalConsumer(engine),
                clock=clock,
                l2_identity=(args.l2_user_id, args.l2_chat_id),
            )
            ing_s = PostgresOrderStreamIngestor(
                engine,
                wal_store=wal_s,
                ledger_store=PostgresLedgerStore(engine),
                settlement_date_for=t_plus_1_settlement_date,
                clock=clock,
            )
            rec_s = TInvestOrderRecovery(
                engine,
                transport,
                ing_s,
                wal_s,
                clock=clock,
                timeout_s=10.0,
                not_found_grace_seconds=grace_s,
                grace_poll_interval_seconds=poll_interval_s,
                max_grace_polls=max_polls,
                executor=adapter_s,
                ems=ems_s,
            )
            return rec_s, ems_s

        pre_pos = await broker.fetch_positions(account_id)
        pre_existing_pos_lots = sum(int(p.qty_lots) for p in pre_pos if p.instrument_uid == uid)
        out["pre_existing_position_lots"] = pre_existing_pos_lots
        out["pre_existing_open_orders"] = len(await broker.fetch_open_orders(account_id))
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
        out["initial_reconcile_clean"] = bool(r0.is_clean)

        async def submit_once(
            ems_s: EmsController,
            wal_s: PostgresWalStore,
            *,
            direction: Direction,
            effect: PositionEffect,
            qty: int,
            limit_price: Decimal,
            pos_lots: int,
            tag: str,
        ) -> tuple[Any, dict[str, Any]]:
            now = clock.now()
            sig = Signal(
                signal_id=uuid4(),
                strategy_id="sb_recovery_verify",
                code_version="sb-recovery-verify-v1",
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
                min_entry_price=None,
                risk_budget_rub=Decimal("50000"),
                invalidation_note=f"LIVE_SANDBOX_RECOVERY_{tag.upper()}",
            )
            dec = RiskDecision(
                decision_id=uuid4(),
                trace_id=deterministic_uuid("strategy", f"sbrv:{sig.signal_id}").hex,
                signal_id=sig.signal_id,
                approved=True,
                rule_codes=[],
                qty_lots=qty,
                limit_price=limit_price,
                position_effect=effect,
                limits_sha256=compute_limits_sha256(limits),
                state_hash=canonical_sha256({"sbrv": str(sig.signal_id)}),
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
            our_order_uuids.add(db_paper_order_uuid(sub.intent.intent_id))
            our_idem_keys.add(str(sub.intent.idempotency_key))
            await wal_s.save_signal_and_decision(sig, dec)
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
                    {
                        "n": nonce,
                        "u": args.l2_user_id,
                        "c": args.l2_chat_id,
                        "oh": oh,
                        "s": sig.signal_id,
                    },
                )
            res = await ems_s.submit(
                signal=sig,
                decision=dec,
                intent=sub.intent,
                approval_nonce=nonce,
                lineage=sub.lineage,
            )
            info = {
                "outcome": res.outcome,
                "status": res.final_status.value if res.final_status else None,
                "order_uuid": str(db_paper_order_uuid(sub.intent.intent_id)),
                "idempotency_key": str(sub.intent.idempotency_key),
                "limit": format(limit_price, "f"),
            }
            return sub.intent, info

        def db_order_row(ou: UUID) -> dict[str, Any]:
            with engine.connect() as conn:
                row = conn.execute(
                    text(
                        "SELECT status, current_exchange_order_id FROM orders WHERE order_uuid = :u"
                    ),
                    {"u": ou},
                ).one()
                active_res = int(
                    conn.execute(
                        text(
                            "SELECT count(*) FROM cash_reservations"
                            " WHERE order_uuid = :u AND status = 'ACTIVE'"
                        ),
                        {"u": ou},
                    ).scalar_one()
                )
            return {
                "status": str(row[0]),
                "exchange_order_id": str(row[1]) if row[1] else None,
                "active_reservations": active_res,
            }

        def db_pos_lots() -> int:
            with engine.connect() as conn:
                return int(
                    conn.execute(
                        text(
                            "SELECT COALESCE(SUM(qty_lots_delta),0) FROM position_ledger"
                            " WHERE account_id = :a AND instrument_uid = :u"
                        ),
                        {"a": account_id, "u": uid},
                    ).scalar_one()
                )

        async def rec_once_bool() -> bool:
            if rec_runner is None:
                return False
            res = await rec_runner.reconcile_once()
            return bool(res.is_clean)

        # ---- Phase A: broker accepted order, PostOrder response lost -> restart -> recover -> cancel
        if args.skip_phase_a is False:
            lv_a = await _best_bid_ask(real_transport, uid)
            bid_a = lv_a["bid"]
            if bid_a is not None:
                target_a = bid_a - Decimal("15") * tick
                if lv_a["limit_down"] is not None and target_a < lv_a["limit_down"]:
                    target_a = lv_a["limit_down"] + tick
                lim_a = build_compliant_limit_price(
                    desired_price=target_a, tick=tick, side=OrderSide.BUY
                )
                wal0, ems0 = make_ems_stack()
                transport.mode = "after_accept"
                posts_before_a = transport.post_calls
                intent_a, sub_info_a = await submit_once(
                    ems0,
                    wal0,
                    direction=Direction.LONG,
                    effect=PositionEffect.OPEN,
                    qty=1,
                    limit_price=lim_a,
                    pos_lots=0,
                    tag="phaseA",
                )
                ou_a = db_paper_order_uuid(intent_a.intent_id)
                db_a_before = db_order_row(ou_a)
                open_at_broker = [
                    o
                    for o in await broker.fetch_open_orders(account_id)
                    if o.order_request_id == str(intent_a.idempotency_key)
                ]
                broker_ex_a = open_at_broker[0].exchange_order_id if open_at_broker else None
                out["phaseA_lost_ack"] = {
                    "submit": sub_info_a,
                    "db_before_recovery": db_a_before,
                    "broker_open_order_found": len(open_at_broker) == 1,
                    "broker_exchange_order_id": broker_ex_a,
                    "post_rpc_count": transport.post_calls - posts_before_a,
                }

                # Full restart: brand-new recovery stack with empty in-memory adapter context.
                recovery_a, ems_restart_a = make_recovery(
                    grace_s=5.0, poll_interval_s=1.0, max_polls=5
                )
                rep_a = await recovery_a.recover_non_terminal(account_id, cancel_open_orders=False)
                db_a_after = db_order_row(ou_a)
                no_resend_a = (transport.post_calls - posts_before_a) == 1
                out["phaseA_recovery"] = {
                    "all_resolved": rep_a.all_resolved,
                    "ready_for_new_orders": rep_a.ready_for_new_orders,
                    "items": [i.model_dump(mode="json") for i in rep_a.items],
                    "errors": rep_a.errors,
                    "db_after_recovery": db_a_after,
                    "exchange_id_matches_broker": (
                        broker_ex_a is not None and db_a_after["exchange_order_id"] == broker_ex_a
                    ),
                    "no_resend": no_resend_a,
                    "request_type_lookup_seen": (
                        str(intent_a.idempotency_key),
                        orders_pb2.ORDER_ID_TYPE_REQUEST,
                    )
                    in transport.get_order_state_calls,
                }

                cancel_ok_a: dict[str, Any] = {}
                if db_a_after["status"] == "ACKED" and db_a_after["exchange_order_id"]:
                    ev_c = await ems_restart_a.cancel(
                        account_id=account_id,
                        order_uuid=ou_a,
                        exchange_order_id=str(db_a_after["exchange_order_id"]),
                        current_status=OrderStatus.ACKED,
                    )
                    db_a_c = db_order_row(ou_a)
                    rec_a = await rec_runner.reconcile_once()
                    cancel_ok_a = {
                        "cancel_event_status": ev_c.to_status.value,
                        "db_after_cancel": db_a_c,
                        "post_cancel_reconcile_clean": bool(rec_a.is_clean),
                        "post_cancel_findings_count": len(rec_a.findings),
                    }
                else:
                    cancel_ok_a = {
                        "skipped_reason": "Order did not reach ACKED after recovery — cleanup will handle"
                    }
                out["phaseA_after_restart_cancel"] = cancel_ok_a

        # ---- Phase B: request never reached broker -> real broker 50005 -> anti-catch-up, no retry
        if args.skip_phase_b is False:
            lv_b = await _best_bid_ask(real_transport, uid)
            bid_b = lv_b["bid"]
            if bid_b is not None:
                target_b = bid_b - Decimal("25") * tick
                if lv_b["limit_down"] is not None and target_b < lv_b["limit_down"]:
                    target_b = lv_b["limit_down"] + tick
                lim_b = build_compliant_limit_price(
                    desired_price=target_b, tick=tick, side=OrderSide.BUY
                )
                wal_b, ems_b = make_ems_stack()
                transport.mode = "before_send"
                posts_before_b = transport.post_calls
                intent_b, sub_info_b = await submit_once(
                    ems_b,
                    wal_b,
                    direction=Direction.LONG,
                    effect=PositionEffect.OPEN,
                    qty=1,
                    limit_price=lim_b,
                    pos_lots=0,
                    tag="phaseB",
                )
                ou_b = db_paper_order_uuid(intent_b.intent_id)
                db_b_before = db_order_row(ou_b)
                open_b_mid = await broker.fetch_open_orders(account_id)
                our_open_b_mid = sum(
                    1 for o in open_b_mid if o.order_request_id == str(intent_b.idempotency_key)
                )
                out["phaseB_never_reached_broker"] = {
                    "submit": sub_info_b,
                    "db_before_recovery": db_b_before,
                    "broker_open_orders_for_our_key": our_open_b_mid,
                    "post_rpc_attempts": transport.post_calls - posts_before_b,
                }

                rec_b_obj, _ems_b_unused = make_recovery(
                    grace_s=args.grace_seconds,
                    poll_interval_s=0.5,
                    max_polls=40,
                )
                rep_b = await rec_b_obj.recover_non_terminal(
                    account_id,
                    cancel_open_orders=False,
                    reconcile_fn=rec_once_bool,
                )
                db_b_after = db_order_row(ou_b)
                out["phaseB_recovery"] = {
                    "all_resolved": rep_b.all_resolved,
                    "ready_for_new_orders": rep_b.ready_for_new_orders,
                    "items": [i.model_dump(mode="json") for i in rep_b.items],
                    "errors": rep_b.errors,
                    "not_found_50005_count": rep_b.not_found_50005_count,
                    "db_after_recovery": db_b_after,
                    "post_rpc_attempts_after": transport.post_calls - posts_before_b,
                    "no_resend": (transport.post_calls - posts_before_b) == 1,
                    "reconcile_attempted": rep_b.reconcile_attempted,
                    "reconcile_clean": rep_b.reconcile_clean,
                }

        # ---- Phase C: real fill while PostOrder response dropped -> recovery syncs stages/fills
        if not args.skip_fill_leg:
            if pre_existing_pos_lots != 0:
                out["phaseC_skipped_reason"] = "Pre-existing position in instrument is non-zero"
            else:
                lv_c = await _best_bid_ask(real_transport, uid)
                ask_c = lv_c["ask"] or lv_c["bid"]
                if ask_c is not None:
                    lim_c = build_compliant_limit_price(
                        desired_price=ask_c + Decimal("5") * tick,
                        tick=tick,
                        side=OrderSide.BUY,
                    )
                    wal_c, ems_c = make_ems_stack()
                    transport.mode = "after_accept"
                    posts_before_c = transport.post_calls
                    intent_c, sub_info_c = await submit_once(
                        ems_c,
                        wal_c,
                        direction=Direction.LONG,
                        effect=PositionEffect.OPEN,
                        qty=1,
                        limit_price=lim_c,
                        pos_lots=0,
                        tag="phaseC",
                    )
                    ou_c = db_paper_order_uuid(intent_c.intent_id)
                    await asyncio.sleep(2.5)
                    with engine.connect() as conn:
                        fills_before_c = int(
                            conn.execute(
                                text("SELECT count(*) FROM fills WHERE order_uuid = :u"),
                                {"u": ou_c},
                            ).scalar_one()
                        )
                    db_c_before = db_order_row(ou_c)
                    bp_before_c = await broker.fetch_positions(account_id)
                    bpos_before_c = sum(
                        int(p.qty_lots) for p in bp_before_c if p.instrument_uid == uid
                    )
                    out["phaseC_fill_lost_before_recovery"] = {
                        "submit": sub_info_c,
                        "db_order_before_recovery": db_c_before,
                        "db_fills_before_recovery": fills_before_c,
                        "db_position_lots_before_recovery": db_pos_lots(),
                        "broker_position_lots_before_recovery": bpos_before_c,
                        "post_rpc_count": transport.post_calls - posts_before_c,
                    }

                    rec_c_obj, _ems_c_unused = make_recovery(
                        grace_s=5.0, poll_interval_s=1.0, max_polls=5
                    )
                    rep_c = await rec_c_obj.recover_non_terminal(
                        account_id,
                        cancel_open_orders=False,
                        reconcile_fn=rec_once_bool,
                    )
                    with engine.connect() as conn:
                        fills_after_c = int(
                            conn.execute(
                                text("SELECT count(*) FROM fills WHERE order_uuid = :u"),
                                {"u": ou_c},
                            ).scalar_one()
                        )
                    bp_after_c = await broker.fetch_positions(account_id)
                    bpos_after_c = sum(
                        int(p.qty_lots) for p in bp_after_c if p.instrument_uid == uid
                    )
                    out["phaseC_recovery"] = {
                        "all_resolved": rep_c.all_resolved,
                        "ready_for_new_orders": rep_c.ready_for_new_orders,
                        "items": [i.model_dump(mode="json") for i in rep_c.items],
                        "errors": rep_c.errors,
                        "db_fills_after_recovery": fills_after_c,
                        "db_position_lots_after_recovery": db_pos_lots(),
                        "broker_position_lots_after_recovery": bpos_after_c,
                        "reconcile_attempted": rep_c.reconcile_attempted,
                        "reconcile_clean": rep_c.reconcile_clean,
                        "no_resend": (transport.post_calls - posts_before_c) == 1,
                    }

    except Exception as exc:
        safe = str(exc).replace(token, "***")[:400]
        out["fatal_error"] = {"type": type(exc).__name__, "message": safe}

    finally:
        transport.mode = "none"
        # Cleanup ONLY our own orders/positions. Never touches foreign broker orders.
        try:
            if account_id and uid and lot_sizes:
                broker_cl = real_broker_client(real_transport, lot_sizes)
                wal_cl = PostgresWalStore(engine, limits=limits, clock=clock)
                adapter_cl = TInvestSandboxExecutionAdapter(
                    transport,
                    wal_guard=make_broker_wal_guard(
                        engine,
                        lot_sizes=lot_sizes,
                        commission_rate=Decimal("0.0005"),
                    ),
                    tick_for=lambda _u: tick,
                    session_resolver=session_profile_at_msk,
                    clock=clock,
                    post_timeout_s=15.0,
                    cancel_timeout_s=15.0,
                )
                ems_cl = EmsController(
                    executor=adapter_cl,
                    wal_store=wal_cl,
                    approval_consumer=EngineL2ApprovalConsumer(engine),
                    clock=clock,
                    l2_identity=(args.l2_user_id, args.l2_chat_id),
                )
                ing_cl = PostgresOrderStreamIngestor(
                    engine,
                    wal_store=wal_cl,
                    ledger_store=PostgresLedgerStore(engine),
                    settlement_date_for=t_plus_1_settlement_date,
                    clock=clock,
                )
                recovery_cl = TInvestOrderRecovery(
                    engine,
                    transport,
                    ing_cl,
                    wal_cl,
                    clock=clock,
                    timeout_s=10.0,
                    not_found_grace_seconds=2.0,
                    grace_poll_interval_seconds=1.0,
                    max_grace_polls=4,
                    executor=adapter_cl,
                    ems=ems_cl,
                )
                rep_cl = await recovery_cl.recover_non_terminal(
                    account_id, cancel_open_orders=False
                )
                out["cleanup_recovery_sync"] = {
                    "all_resolved": rep_cl.all_resolved,
                    "errors_count": len(rep_cl.errors),
                }

                # Cancel remaining open broker orders belonging to THIS script by idempotency key.
                open_b = await broker_cl.fetch_open_orders(account_id)
                our_open_b = [o for o in open_b if str(o.order_request_id or "") in our_idem_keys]
                cancel_notes: list[str] = []
                for bo in our_open_b:
                    ou_b_match = await _find_our_order_uuid_by_exchange(
                        engine, account_id, bo.exchange_order_id
                    )
                    if ou_b_match is None:
                        continue
                    st_row = _order_status_and_ex(engine, ou_b_match)
                    if st_row[0] and st_row[1]:
                        try:
                            ev_c = await ems_cl.cancel(
                                account_id=account_id,
                                order_uuid=ou_b_match,
                                exchange_order_id=str(st_row[1]),
                                current_status=OrderStatus(str(st_row[0])),
                            )
                            cancel_notes.append(f"{ou_b_match}:{ev_c.to_status.value}")
                        except Exception as exc_c:
                            cancel_notes.append(f"{ou_b_match}:ERR_{type(exc_c).__name__}")
                out["cleanup_cancel_notes"] = cancel_notes

                # Flatten position we opened if pre-existing was zero and not --keep-position.
                bp_cl = await broker_cl.fetch_positions(account_id)
                pos_lots_now = sum(int(p.qty_lots) for p in bp_cl if p.instrument_uid == uid)
                out["cleanup_position_lots_before_flatten"] = pos_lots_now
                if pos_lots_now > 0 and pre_existing_pos_lots == 0 and not args.keep_position:
                    lv_cl = await _best_bid_ask(real_transport, uid)
                    bid_cl = lv_cl["bid"] or lv_cl["ask"]
                    if bid_cl is not None:
                        sell_lim = build_compliant_limit_price(
                            desired_price=bid_cl - Decimal("5") * tick,
                            tick=tick,
                            side=OrderSide.SELL,
                        )
                        wal_fl = PostgresWalStore(engine, limits=limits, clock=clock)
                        adapter_fl = TInvestSandboxExecutionAdapter(
                            transport,
                            wal_guard=make_broker_wal_guard(
                                engine,
                                lot_sizes=lot_sizes,
                                commission_rate=Decimal("0.0005"),
                            ),
                            tick_for=lambda _u: tick,
                            session_resolver=session_profile_at_msk,
                            clock=clock,
                            post_timeout_s=15.0,
                            cancel_timeout_s=15.0,
                        )
                        ems_fl = EmsController(
                            executor=adapter_fl,
                            wal_store=wal_fl,
                            approval_consumer=EngineL2ApprovalConsumer(engine),
                            clock=clock,
                            l2_identity=(args.l2_user_id, args.l2_chat_id),
                        )
                        ing_fl = PostgresOrderStreamIngestor(
                            engine,
                            wal_store=wal_fl,
                            ledger_store=PostgresLedgerStore(engine),
                            settlement_date_for=t_plus_1_settlement_date,
                            clock=clock,
                        )
                        stop_fl = asyncio.Event()
                        st_fl = StreamLoopStats()
                        t_fl = asyncio.create_task(
                            run_order_state_stream_loop(
                                real_transport,
                                ing_fl,
                                account_id=account_id,
                                stop_event=stop_fl,
                                stats=st_fl,
                                reconnect_delay_s=2.0,
                            )
                        )
                        try:
                            await asyncio.sleep(2.0)
                            out["cleanup_flatten_sell"] = await _submit_flatten_direct(
                                engine=engine,
                                ems_fl=ems_fl,
                                wal_fl=wal_fl,
                                account_id=account_id,
                                uid=uid,
                                ticker=args.ticker,
                                class_code=args.class_code,
                                qty=pos_lots_now,
                                limit_price=sell_lim,
                                limits=limits,
                                clock=clock,
                                our_order_uuids=our_order_uuids,
                                l2_user_id=args.l2_user_id,
                                l2_chat_id=args.l2_chat_id,
                            )
                            for _ in range(30):
                                bp_chk = await broker_cl.fetch_positions(account_id)
                                pl_chk = sum(
                                    int(p.qty_lots) for p in bp_chk if p.instrument_uid == uid
                                )
                                if pl_chk == 0:
                                    break
                                await asyncio.sleep(0.5)
                            await asyncio.sleep(2.0)
                        finally:
                            stop_fl.set()
                            t_fl.cancel()
                            with suppress(asyncio.CancelledError):
                                await t_fl

                open_after_cl = await broker_cl.fetch_open_orders(account_id)
                out["cleanup_broker_open_orders_total"] = len(open_after_cl)
                out["cleanup_our_open_orders_left"] = sum(
                    1 for o in open_after_cl if str(o.order_request_id or "") in our_idem_keys
                )
                bp_fin = await broker_cl.fetch_positions(account_id)
                out["cleanup_broker_pos_lots"] = sum(
                    int(p.qty_lots) for p in bp_fin if p.instrument_uid == uid
                )
                out["cleanup_db_pos_lots"] = _db_pos_lots_for(engine, account_id, uid)
                if rec_runner is None:
                    rec_runner = PeriodicReconcileRunner(
                        engine,
                        broker=broker_cl,
                        account_id=account_id,
                        limits=limits,
                        clock=clock,
                        interval_seconds=300.0,
                    )
                r_fin = await rec_runner.reconcile_once()
                out["final_persisted_reconcile"] = {
                    "clean": bool(r_fin.is_clean),
                    "findings": len(r_fin.findings),
                }
                with engine.connect() as conn:
                    out["kill_switch_mode"] = str(
                        conn.execute(
                            text("SELECT mode FROM kill_switch_state WHERE id = 1")
                        ).scalar_one()
                    )
                    audit_rows = conn.execute(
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
                        for r in audit_rows
                    ]
                )
                out["audit_chain_verified"] = True
                out["audit_rows_count"] = len(audit_rows)
        except Exception as exc:
            out["cleanup_errors"].append(
                {"type": type(exc).__name__, "code": str(getattr(exc, "code", "") or "")}
            )

        await real_transport.close()
        engine.dispose()

    out["ok"] = compute_ok(out, args)
    return out


def _db_pos_lots_for(engine: Engine, account_id: str, uid: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text(
                    "SELECT COALESCE(SUM(qty_lots_delta),0) FROM position_ledger"
                    " WHERE account_id = :a AND instrument_uid = :u"
                ),
                {"a": account_id, "u": uid},
            ).scalar_one()
        )


def _order_status_and_ex(engine: Engine, order_uuid: UUID) -> tuple[Any, Any]:
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT status, current_exchange_order_id FROM orders WHERE order_uuid = :u"),
            {"u": order_uuid},
        ).one()
    return row[0], row[1]


async def _find_our_order_uuid_by_exchange(
    engine: Engine, account_id: str, exchange_order_id: str | None
) -> UUID | None:
    if not exchange_order_id:
        return None
    with engine.connect() as conn:
        val: Any = conn.execute(
            text(
                "SELECT order_uuid FROM orders"
                " WHERE account_id = :a AND current_exchange_order_id = :ex"
            ),
            {"a": account_id, "ex": exchange_order_id},
        ).first()
    return UUID(str(val[0])) if val is not None else None


def real_broker_client(
    transport: GrpcAioTransport, lot_sizes: dict[str, int]
) -> TInvestSandboxBrokerClient:
    return TInvestSandboxBrokerClient(
        transport, lot_sizes=lot_sizes, positions_timeout_s=10.0, orders_timeout_s=10.0
    )


async def _submit_flatten_direct(
    *,
    engine: Engine,
    ems_fl: EmsController,
    wal_fl: PostgresWalStore,
    account_id: str,
    uid: str,
    ticker: str,
    class_code: str,
    qty: int,
    limit_price: Decimal,
    limits: Any,
    clock: SystemClock,
    our_order_uuids: set[UUID],
    l2_user_id: int,
    l2_chat_id: int,
) -> dict[str, Any]:
    now = clock.now()
    sig = Signal(
        signal_id=uuid4(),
        strategy_id="sb_recovery_cleanup",
        code_version="sb-recovery-verify-v1",
        source=SignalSource.QUANT_RULE,
        instrument_uid=uid,
        ticker=ticker,
        class_code=class_code,
        direction=Direction.FLAT,
        horizon_seconds=1800,
        generated_at=now - timedelta(seconds=2),
        data_asof=now - timedelta(seconds=3),
        valid_until=now + timedelta(minutes=10),
        ref_price=limit_price,
        max_entry_price=None,
        min_entry_price=None,
        risk_budget_rub=Decimal("50000"),
        invalidation_note="LIVE_SANDBOX_RECOVERY_AUTO_FLATTEN",
    )
    dec = RiskDecision(
        decision_id=uuid4(),
        trace_id=deterministic_uuid("strategy", f"sbrvfl:{sig.signal_id}").hex,
        signal_id=sig.signal_id,
        approved=True,
        rule_codes=[],
        qty_lots=qty,
        limit_price=limit_price,
        position_effect=PositionEffect.CLOSE,
        limits_sha256=compute_limits_sha256(limits),
        state_hash=canonical_sha256({"sbrvfl": str(sig.signal_id)}),
        kill_switch=KillSwitchMode.NORMAL,
        autonomy=AutonomyLevel.L2,
        decided_at=now,
    )
    sub = build_order_intent_submission(
        sig,
        dec,
        account_id=account_id,
        asset_type=AssetType.EQUITY,
        position_lots=qty,
    )
    our_order_uuids.add(db_paper_order_uuid(sub.intent.intent_id))
    await wal_fl.save_signal_and_decision(sig, dec)
    nonce = uuid4()
    oh = compute_order_approval_hash(
        instrument_uid=uid,
        direction=sig.direction,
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
            {"n": nonce, "u": l2_user_id, "c": l2_chat_id, "oh": oh, "s": sig.signal_id},
        )
    res = await ems_fl.submit(
        signal=sig,
        decision=dec,
        intent=sub.intent,
        approval_nonce=nonce,
        lineage=sub.lineage,
    )
    return {
        "outcome": res.outcome,
        "status": res.final_status.value if res.final_status else None,
        "order_uuid": str(db_paper_order_uuid(sub.intent.intent_id)),
        "limit": format(limit_price, "f"),
    }


def compute_ok(out: dict[str, Any], args: argparse.Namespace) -> bool:
    checks: list[bool] = [
        out.get("initial_reconcile_clean") is True,
        "fatal_error" not in out,
        out.get("cleanup_errors") == [],
    ]
    if not args.skip_phase_a:
        pa = out.get("phaseA_lost_ack", {})
        par = out.get("phaseA_recovery", {})
        pac = out.get("phaseA_after_restart_cancel", {})
        checks.extend(
            [
                pa.get("broker_open_order_found") is True,
                pa.get("db_before_recovery", {}).get("status") == "SUBMISSION_UNKNOWN",
                pa.get("db_before_recovery", {}).get("exchange_order_id") is None,
                pa.get("post_rpc_count") == 1,
                par.get("all_resolved") is True,
                par.get("exchange_id_matches_broker") is True,
                par.get("no_resend") is True,
                par.get("request_type_lookup_seen") is True,
                par.get("db_after_recovery", {}).get("status") == "ACKED",
                pac.get("cancel_event_status") == "CANCELED",
                pac.get("db_after_cancel", {}).get("status") == "CANCELED",
                pac.get("db_after_cancel", {}).get("active_reservations") == 0,
                pac.get("post_cancel_reconcile_clean") is True,
            ]
        )
    if not args.skip_phase_b:
        pb = out.get("phaseB_never_reached_broker", {})
        pbr = out.get("phaseB_recovery", {})
        checks.extend(
            [
                pb.get("db_before_recovery", {}).get("status") == "SUBMISSION_UNKNOWN",
                pb.get("broker_open_orders_for_our_key") == 0,
                pbr.get("all_resolved") is True,
                pbr.get("db_after_recovery", {}).get("status") in ("REJECTED", "EXPIRED"),
                pbr.get("db_after_recovery", {}).get("active_reservations") == 0,
                pbr.get("no_resend") is True,
                pbr.get("reconcile_clean") is True,
            ]
        )
    if not args.skip_fill_leg and out.get("pre_existing_position_lots") == 0:
        pc0 = out.get("phaseC_fill_lost_before_recovery", {})
        pc1 = out.get("phaseC_recovery", {})
        checks.extend(
            [
                pc0.get("db_fills_before_recovery") == 0,
                pc0.get("broker_position_lots_before_recovery") == 1,
                pc1.get("all_resolved") is True,
                pc1.get("db_fills_after_recovery", 0) >= 1,
                pc1.get("db_position_lots_after_recovery") == 1,
                pc1.get("broker_position_lots_after_recovery") == 1,
                pc1.get("reconcile_clean") is True,
            ]
        )
    checks.extend(
        [
            out.get("cleanup_our_open_orders_left") == 0,
            out.get("final_persisted_reconcile", {}).get("clean") is True,
            out.get("audit_chain_verified") is True,
        ]
    )
    if not args.keep_position and out.get("pre_existing_position_lots") == 0:
        checks.append(out.get("cleanup_broker_pos_lots") == 0)
        checks.append(out.get("cleanup_db_pos_lots") == 0)
    return all(checks)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Live T-Invest Sandbox crash/restart order recovery check"
    )
    p.add_argument("--account-id", default=None)
    p.add_argument("--ticker", default="SBER")
    p.add_argument("--class-code", default="TQBR")
    p.add_argument("--grace-seconds", type=float, default=3.0)
    p.add_argument("--skip-phase-a", action="store_true")
    p.add_argument("--skip-phase-b", action="store_true")
    p.add_argument("--skip-fill-leg", action="store_true")
    p.add_argument("--keep-position", action="store_true")
    p.add_argument("--l2-user-id", type=int, default=940002)
    p.add_argument("--l2-chat-id", type=int, default=-940002)
    p.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    p.add_argument("--database-url-env", default="DATABASE_URL")
    p.add_argument("--sandbox-token-env", default="TINVEST_SANDBOX_TOKEN")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.endpoint not in SANDBOX_GRPC_ENDPOINTS:
        print("Отказ: prod endpoint запрещён (SANDBOX_GRPC_ENDPOINTS only).", file=sys.stderr)
        return 2
    token = os.environ.get(args.sandbox_token_env, "").strip() or read_env_or_dotenv(
        args.sandbox_token_env, dotenv_path=ROOT / ".env"
    )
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
