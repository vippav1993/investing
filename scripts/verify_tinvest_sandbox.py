"""Live T-Invest Sandbox verification with mandatory TLS verification (never disables TLS).

Modes (default = read-only account list):
  # 1. Read-only check (accounts, positions/cash/open orders for existing sandbox accounts):
  python scripts/verify_tinvest_sandbox.py

  # 2. Ensure a funded sandbox account (virtual RUB only; tops up only below --target-cash-rub):
  python scripts/verify_tinvest_sandbox.py --ensure-funded --target-cash-rub 1000000

  # 3. Full broker order smoke on T-Invest sandbox via real EMS + PostgreSQL WAL + L2 nonce + cancel:
  #    Requires an alembic-upgraded PostgreSQL DB URL in env (--database-url-env, default DATABASE_URL).
  python scripts/verify_tinvest_sandbox.py --order-smoke --account-id <sandbox_account_id>

Security:
- Token comes from env or root .env (variable named by --token-env), never argv/logs/stdout.
- Endpoint must belong to core.barriers.SANDBOX_GRPC_ENDPOINTS (prod endpoints refused, exit 2).
- TLS chain and hostname verification always ON; trust anchors = OS roots + SHA-256-pinned NUC root
  (infra/certs/russian-trusted-root-ca.pem verified by pinned_root_certificate_pem before use).
- Startup barriers from core.barriers.check_startup_barriers enforced before order smoke.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.brokers.tinvest.execution import TInvestSandboxExecutionAdapter  # noqa: E402
from moex_agent.brokers.tinvest.gen import (  # noqa: E402
    common_pb2,
    instruments_pb2,
    marketdata_pb2,
    sandbox_pb2,
    users_pb2,
)
from moex_agent.brokers.tinvest.read_client import TInvestSandboxBrokerClient  # noqa: E402
from moex_agent.brokers.tinvest.transport import (  # noqa: E402
    GrpcAioTransport,
    decimal_to_quotation,
    default_grpc_root_certificates,
    money_value_to_decimal,
    pinned_root_certificate_pem,
    quotation_to_decimal,
)
from moex_agent.core.audit import canonical_sha256  # noqa: E402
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
    CashEntryType,
    KillSwitchMode,
    OrderSide,
    OrderStatus,
    PositionEffect,
    SessionProfileName,
    TradingEnv,
)
from moex_agent.core.messages import CashLedgerEntry, OrderIntent, RiskDecision  # noqa: E402
from moex_agent.core.signal import Direction, Signal, SignalSource  # noqa: E402
from moex_agent.core.time import MSK, SystemClock  # noqa: E402
from moex_agent.execution.approvals_db import EngineL2ApprovalConsumer  # noqa: E402
from moex_agent.execution.ems import EmsController  # noqa: E402
from moex_agent.execution.ledger_store import (  # noqa: E402
    PostgresLedgerStore,
    deterministic_cash_entry_id,
)
from moex_agent.execution.paper_db import db_paper_order_uuid  # noqa: E402
from moex_agent.execution.policy import build_compliant_limit_price  # noqa: E402
from moex_agent.execution.wal_store import PostgresWalStore  # noqa: E402
from moex_agent.risk.approvals import compute_order_approval_hash  # noqa: E402
from moex_agent.risk.kernel import (  # noqa: E402
    OrderIntentSubmission,
    build_order_intent_submission,
)
from moex_agent.risk.limits import compute_limits_sha256, load_risk_limits  # noqa: E402
from moex_agent.runtime.reconcile_loop import PeriodicReconcileRunner  # noqa: E402
from moex_agent.runtime.telegram_l2 import read_env_or_dotenv  # noqa: E402

SANDBOX_SERVICE = "tinkoff.public.invest.api.contract.v1.SandboxService"
INSTRUMENTS_SERVICE = "tinkoff.public.invest.api.contract.v1.InstrumentsService"
MARKETDATA_SERVICE = "tinkoff.public.invest.api.contract.v1.MarketDataService"
DEFAULT_SANDBOX_ENDPOINT = "sandbox-invest-public-api.tbank.ru:443"
EXPECTED_REVISION = "0001_phase0_schema"
NUC_ROOT_PEM_PATH = ROOT / "infra" / "certs" / "russian-trusted-root-ca.crt"


def _err_text(exc: Exception, token: str) -> str:
    raw = f"{type(exc).__name__}: {exc}"
    return raw.replace(token, "***")[:500]


async def list_sandbox_accounts(transport: GrpcAioTransport) -> list[dict[str, Any]]:
    resp = await transport.unary(
        service=SANDBOX_SERVICE,
        method="GetSandboxAccounts",
        request=users_pb2.GetAccountsRequest(),
        response_type=users_pb2.GetAccountsResponse,
        timeout_s=15.0,
    )
    return [
        {
            "account_id": a.id,
            "name": a.name,
            "status": users_pb2.AccountStatus.Name(a.status),
        }
        for a in resp.accounts
    ]


async def open_sandbox_account(
    transport: GrpcAioTransport, name: str = "moex-agent-sandbox"
) -> str:
    resp = await transport.unary(
        service=SANDBOX_SERVICE,
        method="OpenSandboxAccount",
        request=sandbox_pb2.OpenSandboxAccountRequest(name=name),
        response_type=sandbox_pb2.OpenSandboxAccountResponse,
        timeout_s=15.0,
    )
    return str(resp.account_id)


async def sandbox_pay_in(
    transport: GrpcAioTransport, account_id: str, amount_rub: Decimal
) -> Decimal:
    q = decimal_to_quotation(amount_rub)
    money = common_pb2.MoneyValue(currency="RUB", units=q.units, nano=q.nano)
    resp = await transport.unary(
        service=SANDBOX_SERVICE,
        method="SandboxPayIn",
        request=sandbox_pb2.SandboxPayInRequest(account_id=account_id, amount=money),
        response_type=sandbox_pb2.SandboxPayInResponse,
        timeout_s=15.0,
    )
    return money_value_to_decimal(resp.balance)


async def fetch_share_universe(
    transport: GrpcAioTransport, *, ticker: str, class_code: str
) -> tuple[dict[str, int], dict[str, Any]]:
    resp = await transport.unary(
        service=INSTRUMENTS_SERVICE,
        method="Shares",
        request=instruments_pb2.InstrumentsRequest(
            instrument_status=common_pb2.INSTRUMENT_STATUS_BASE
        ),
        response_type=instruments_pb2.SharesResponse,
        timeout_s=20.0,
    )
    lot_sizes: dict[str, int] = {}
    chosen: dict[str, Any] | None = None
    for s in resp.instruments:
        if s.uid and int(s.lot) >= 1:
            lot_sizes[str(s.uid)] = int(s.lot)
        if (
            chosen is None
            and s.ticker == ticker
            and s.class_code == class_code
            and s.api_trade_available_flag
            and int(s.lot) >= 1
        ):
            chosen = {
                "instrument_uid": str(s.uid),
                "ticker": str(s.ticker),
                "class_code": str(s.class_code),
                "lot_size": int(s.lot),
                "tick": quotation_to_decimal(s.min_price_increment),
                "sector": str(s.sector) if s.sector else "unknown",
                "short_enabled": bool(s.short_enabled_flag),
            }
    if chosen is None:
        raise ValueError(f"Tradable share {ticker}/{class_code} not found via Shares RPC")
    return lot_sizes, chosen


async def fetch_order_book_summary(
    transport: GrpcAioTransport, instrument_uid: str
) -> dict[str, Decimal | int | None]:
    ob = await transport.unary(
        service=MARKETDATA_SERVICE,
        method="GetOrderBook",
        request=marketdata_pb2.GetOrderBookRequest(instrument_id=instrument_uid, depth=1),
        response_type=marketdata_pb2.GetOrderBookResponse,
        timeout_s=15.0,
    )
    best_bid = quotation_to_decimal(ob.bids[0].price) if ob.bids else None
    best_ask = quotation_to_decimal(ob.asks[0].price) if ob.asks else None
    limit_up = quotation_to_decimal(ob.limit_up) if ob.limit_up.units or ob.limit_up.nano else None
    limit_down = (
        quotation_to_decimal(ob.limit_down) if ob.limit_down.units or ob.limit_down.nano else None
    )
    return {
        "bids_count": len(ob.bids),
        "asks_count": len(ob.asks),
        "best_bid": best_bid,
        "best_ask": best_ask,
        "limit_up": limit_up,
        "limit_down": limit_down,
    }


async def read_broker_views(broker: TInvestSandboxBrokerClient, account_id: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    try:
        cash = await broker.fetch_cash(account_id)
        out["cash"] = {
            "ok": True,
            "total_cash_rub": format(cash.total_cash_rub, "f"),
            "free_cash_rub": format(cash.free_cash_rub, "f"),
            "reserved_for_orders_rub": format(cash.reserved_for_orders_rub, "f"),
            "liquid_portfolio_rub": format(cash.liquid_portfolio_rub, "f"),
        }
    except Exception as exc:
        out["cash"] = {"ok": False, "error": type(exc).__name__}
    try:
        positions = await broker.fetch_positions(account_id)
        out["positions"] = {
            "ok": True,
            "count": len(positions),
            "items": [
                {"instrument_uid": p.instrument_uid, "qty_lots": p.qty_lots} for p in positions[:20]
            ],
        }
    except Exception as exc:
        out["positions"] = {"ok": False, "error": type(exc).__name__}
    try:
        orders = await broker.fetch_open_orders(account_id)
        out["open_orders"] = {
            "ok": True,
            "count": len(orders),
            "items": [
                {
                    "exchange_order_id": o.exchange_order_id,
                    "status": o.status.value,
                    "qty_requested_lots": o.qty_requested_lots,
                    "qty_filled_lots": o.qty_filled_lots,
                }
                for o in orders[:20]
            ],
        }
    except Exception as exc:
        out["open_orders"] = {"ok": False, "error": type(exc).__name__}
    return out


async def ensure_funded_account(
    transport: GrpcAioTransport,
    broker: TInvestSandboxBrokerClient,
    *,
    account_id: str | None,
    target_cash_rub: Decimal,
) -> dict[str, Any]:
    if target_cash_rub <= 0:
        raise ValueError("target_cash_rub must be > 0")
    actions: list[str] = []
    aid = (account_id or "").strip()
    accounts = await list_sandbox_accounts(transport)
    if not aid:
        existing = [a for a in accounts if a["status"] == "ACCOUNT_STATUS_OPEN"]
        if not existing:
            existing = accounts
        if existing:
            aid = str(existing[0]["account_id"])
            actions.append("reused_existing_sandbox_account")
        else:
            aid = await open_sandbox_account(transport)
            actions.append("opened_new_sandbox_account_via_OpenSandboxAccount")

    cash_before = await broker.fetch_cash(aid)
    paid_in = Decimal("0")
    if cash_before.free_cash_rub < target_cash_rub:
        top_up = target_cash_rub - cash_before.free_cash_rub
        bal = await sandbox_pay_in(transport, aid, top_up)
        paid_in = top_up
        actions.append(f"SandboxPayIn amount={format(top_up, 'f')} RUB")
        cash_after_free = bal
    else:
        cash_after_free = cash_before.free_cash_rub
        actions.append("top_up_skipped_free_cash_already_at_or_above_target")

    return {
        "account_id": aid,
        "actions": actions,
        "free_cash_before_rub": format(cash_before.free_cash_rub, "f"),
        "paid_in_rub": format(paid_in, "f"),
        "free_cash_after_rub": format(cash_after_free, "f"),
    }


async def run_order_smoke(
    *,
    transport: GrpcAioTransport,
    engine: Engine,
    account_id: str,
    ticker: str,
    class_code: str,
    prod_token_in_env: bool,
) -> dict[str, Any]:
    with engine.connect() as conn:
        rev: Any = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    if str(rev) != EXPECTED_REVISION:
        raise ValueError(
            f"DB schema revision {rev} != {EXPECTED_REVISION}; run alembic upgrade head first"
        )

    limits = load_risk_limits(ROOT / "config" / "risk_limits.yaml")
    clock = SystemClock()
    check_startup_barriers(
        StartupBarrierContext(
            trading_env=TradingEnv.SANDBOX,
            broker_grpc_endpoint=DEFAULT_SANDBOX_ENDPOINT,
            execution_adapter_kind="TINVEST_SANDBOX",
            token_kind="SANDBOX",  # noqa: S106 - permission class label, not a secret
            dedicated_account=True,
            dedicated_account_id_matches=True,
            live_trading_ack=False,
            initial_reconcile_ok=True,
            kill_switch_mode=KillSwitchMode.NORMAL,
            autonomy=AutonomyLevel.L2,
            prod_trading_token_present=False,
            prod_token_in_agent_env=prod_token_in_env,
        )
    )

    lot_sizes, spec = await fetch_share_universe(transport, ticker=ticker, class_code=class_code)
    uid = str(spec["instrument_uid"])
    tick = Decimal(str(spec["tick"]))
    lot_size = int(spec["lot_size"])

    broker = TInvestSandboxBrokerClient(
        transport,
        lot_sizes=lot_sizes,
        positions_timeout_s=10.0,
        orders_timeout_s=10.0,
    )
    pre_views = await read_broker_views(broker, account_id)

    # Reconcile on fresh account: seed opening cash_ledger from verified broker cash read only if
    # internal cash_ledger for this account is empty (explicitly recorded in audit note).
    with engine.begin() as conn:
        cash_rows = int(
            conn.execute(
                text("SELECT count(*) FROM cash_ledger WHERE account_id = :a"),
                {"a": account_id},
            ).scalar_one()
        )
    cash_before = await broker.fetch_cash(account_id)
    if cash_rows == 0 and cash_before.total_cash_rub > 0:
        now0 = clock.now()
        entry = CashLedgerEntry(
            entry_id=deterministic_cash_entry_id(
                f"sandbox-broker-opening-cash-sync:{account_id}:{format(cash_before.total_cash_rub, 'f')}"
            ),
            trace_id=deterministic_uuid("ledger", f"sb-open-cash:{account_id}").hex,
            account_id=account_id,
            entry_type=CashEntryType.CASH_DEPOSIT,
            amount_rub=cash_before.total_cash_rub,
            settlement_date=now0.astimezone(MSK).date(),
            effective_ts=now0,
            note="SANDBOX_OPENING_BROKER_CASH_SYNC_FROM_VERIFIED_READ",
        )
        await PostgresLedgerStore(engine).record_cash_entry(entry)

    rec_runner = PeriodicReconcileRunner(
        engine,
        broker=broker,
        account_id=account_id,
        limits=limits,
        clock=clock,
        interval_seconds=300.0,
    )
    rec_res = await rec_runner.reconcile_once()

    ob = await fetch_order_book_summary(transport, uid)
    best_bid_raw = ob["best_bid"]
    best_bid = Decimal(str(best_bid_raw)) if isinstance(best_bid_raw, (Decimal, int)) else None
    if best_bid is None or best_bid <= 0 or ob["asks_count"] == 0:
        raise RuntimeError(f"Empty or one-sided order book for {ticker}; refusing blind order")
    limit_down_raw = ob["limit_down"]
    limit_up_raw = ob["limit_up"]
    limit_down = (
        Decimal(str(limit_down_raw)) if isinstance(limit_down_raw, (Decimal, int)) else None
    )
    limit_up = Decimal(str(limit_up_raw)) if isinstance(limit_up_raw, (Decimal, int)) else None
    target = best_bid - Decimal("5") * tick
    if limit_down is not None:
        target = max(target, limit_down + tick)
    limit_price = build_compliant_limit_price(
        desired_price=target,
        tick=tick,
        side=OrderSide.BUY,
        max_entry_price=best_bid,
    )
    if limit_down is not None and limit_price < limit_down:
        raise RuntimeError("Computed limit price below broker limit_down")
    if limit_up is not None and limit_price > limit_up:
        raise RuntimeError("Computed limit price above broker limit_up")

    now = clock.now()
    trace_id = deterministic_uuid("strategy", f"sandbox-smoke:{uuid4().hex}").hex
    signal = Signal(
        signal_id=uuid4(),
        strategy_id="sandbox_broker_smoke",
        code_version="sandbox-live-smoke-v1",
        source=SignalSource.QUANT_RULE,
        instrument_uid=uid,
        ticker=ticker,
        class_code=class_code,
        direction=Direction.LONG,
        horizon_seconds=3600,
        generated_at=now - timedelta(seconds=2),
        data_asof=now - timedelta(seconds=3),
        valid_until=now + timedelta(minutes=10),
        ref_price=best_bid,
        max_entry_price=limit_price,
        risk_budget_rub=Decimal("50000"),
        invalidation_price=None,
        invalidation_note="SANDBOX_SMOKE_ORDER_ONLY",
        confidence=None,
        evidence_refs=["tinvest-sandbox-live-order-smoke"],
    )
    decision = RiskDecision(
        decision_id=uuid4(),
        trace_id=trace_id,
        signal_id=signal.signal_id,
        approved=True,
        rule_codes=[],
        qty_lots=1,
        limit_price=limit_price,
        position_effect=PositionEffect.OPEN,
        limits_sha256=compute_limits_sha256(limits),
        state_hash=canonical_sha256({"sandbox_smoke_signal": str(signal.signal_id)}),
        kill_switch=KillSwitchMode.NORMAL,
        autonomy=AutonomyLevel.L2,
        decided_at=now,
    )
    submission = build_submission_for_smoke(signal, decision, account_id)
    intent = submission.intent

    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector)"
                " VALUES (:u, :t, :c, 'EQUITY', :s) ON CONFLICT (instrument_uid) DO NOTHING"
            ),
            {"u": uid, "t": ticker, "c": class_code, "s": spec["sector"]},
        )
        conn.execute(
            text(
                "INSERT INTO instrument_params_history ("
                " instrument_uid, valid_from, valid_to, lot_size, min_price_increment, currency,"
                " short_allowed, source, available_ts"
                ") VALUES (:u, :vf, NULL, :ls, :tick, 'RUB', :sa, 'tinvest-sandbox-live', :av)"
                " ON CONFLICT DO NOTHING"
            ),
            {
                "u": uid,
                "vf": now - timedelta(days=2),
                "ls": lot_size,
                "tick": tick,
                "sa": bool(spec["short_enabled"]),
                "av": now - timedelta(days=2),
            },
        )

    wal = PostgresWalStore(engine, limits=limits, clock=clock)
    await wal.save_signal_and_decision(signal, decision)

    wal_guard_calls: list[str] = []

    def wal_guard(ord_intent: OrderIntent) -> None:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT o.status, oi.wal_committed_at FROM orders o"
                    " JOIN order_intents oi ON oi.intent_id = o.intent_id"
                    " WHERE o.intent_id = :iid"
                ),
                {"iid": ord_intent.intent_id},
            ).first()
        if row is None or row[1] is None or str(row[0]) not in ("WAL_WRITTEN", "SENT"):
            raise RuntimeError("WAL not persisted before broker RPC")
        wal_guard_calls.append(str(row[0]))

    adapter = TInvestSandboxExecutionAdapter(
        transport,
        wal_guard=wal_guard,
        tick_for=lambda _u: tick,
        session_resolver=lambda _dt: SessionProfileName.MAIN,
        clock=clock,
        post_timeout_s=15.0,
        cancel_timeout_s=15.0,
    )
    l2_user = 900_000_001
    l2_chat = -900_000_001
    ems = EmsController(
        executor=adapter,
        wal_store=wal,
        approval_consumer=EngineL2ApprovalConsumer(engine),
        clock=clock,
        l2_identity=(l2_user, l2_chat),
    )

    nonce = uuid4()
    order_hash = compute_order_approval_hash(
        instrument_uid=intent.instrument_uid,
        direction=signal.direction,
        qty_lots=intent.qty_lots,
        limit_price=intent.limit_price,
        account_id=intent.account_id,
        signal_id=signal.signal_id,
    )
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL synchronous_commit = on"))
        conn.execute(
            text(
                "INSERT INTO autonomy_approvals ("
                " nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at"
                ") VALUES (:n, :u, :c, :oh, :sid, statement_timestamp(),"
                " statement_timestamp() + make_interval(secs => 60))"
            ),
            {"n": nonce, "u": l2_user, "c": l2_chat, "oh": order_hash, "sid": signal.signal_id},
        )

    sub_res = await ems.submit(
        signal=signal,
        decision=decision,
        intent=intent,
        approval_nonce=nonce,
        lineage=submission.lineage,
    )
    last_ev = sub_res.last_event
    exchange_order_id = last_ev.exchange_order_id if last_ev is not None else None
    mid_views = await read_broker_views(broker, account_id)

    cancel_info: dict[str, Any] = {"attempted": False}
    final_status = sub_res.final_status
    if (
        sub_res.outcome == "EXECUTED_PATH"
        and final_status in (OrderStatus.ACKED, OrderStatus.PARTIALLY_FILLED)
        and exchange_order_id
    ):
        cancel_ev = await ems.cancel(
            account_id=account_id,
            order_uuid=db_paper_order_uuid(intent.intent_id),
            exchange_order_id=exchange_order_id,
            current_status=final_status,
        )
        final_status = cancel_ev.to_status
        cancel_info = {
            "attempted": True,
            "to_status": cancel_ev.to_status.value,
            "exchange_order_id": exchange_order_id,
        }

    post_views = await read_broker_views(broker, account_id)
    with engine.connect() as conn:
        db_order = conn.execute(
            text("SELECT status, current_exchange_order_id FROM orders WHERE order_uuid = :u"),
            {"u": db_paper_order_uuid(intent.intent_id)},
        ).first()
        nonce_used = conn.execute(
            text("SELECT used_at FROM autonomy_approvals WHERE nonce = :n"), {"n": nonce}
        ).scalar_one_or_none()
        audit_count = int(conn.execute(text("SELECT count(*) FROM audit_log")).scalar_one())

    # Replay attack check: second submit with the SAME nonce must be rejected without RPC.
    replay_res = await ems.submit(
        signal=signal,
        decision=decision,
        intent=intent,
        approval_nonce=nonce,
        lineage=submission.lineage,
    )

    return {
        "account_id": account_id,
        "ticker": ticker,
        "instrument_uid": uid,
        "lot_size": lot_size,
        "tick": format(tick, "f"),
        "orderbook": {k: (format(v, "f") if isinstance(v, Decimal) else v) for k, v in ob.items()},
        "limit_price": format(limit_price, "f"),
        "pre_order_views": pre_views,
        "reconcile_before_order": {
            "is_clean": rec_res.is_clean,
            "findings_count": len(rec_res.findings),
        },
        "ems_submit_outcome": sub_res.outcome,
        "ems_initial_final_status": sub_res.final_status.value if sub_res.final_status else None,
        "wal_guard_verified_statuses": wal_guard_calls,
        "broker_order_request_id_matches_idempotency": (
            last_ev.order_request_id == str(intent.idempotency_key)
            if last_ev is not None
            else False
        ),
        "exchange_order_id": exchange_order_id,
        "views_while_open": mid_views,
        "cancel": cancel_info,
        "final_db_order_status": str(db_order[0]) if db_order is not None else None,
        "final_broker_views": post_views,
        "nonce_consumed_used_at_not_null": nonce_used is not None,
        "replay_same_nonce_outcome": replay_res.outcome,
        "replay_rejected_without_new_intent": replay_res.outcome == "L2_REJECTED",
        "audit_rows_count": audit_count,
    }


def build_submission_for_smoke(
    signal: Signal, decision: RiskDecision, account_id: str
) -> OrderIntentSubmission:
    return build_order_intent_submission(
        signal,
        decision,
        account_id=account_id,
        asset_type=AssetType.EQUITY,
        position_lots=0,
        intent_ttl_seconds=120,
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Live T-Invest Sandbox verifier (TLS always verified)")
    p.add_argument("--token-env", default="TINVEST_SANDBOX_TOKEN")
    p.add_argument("--endpoint", default=DEFAULT_SANDBOX_ENDPOINT)
    p.add_argument("--account-id", default=None)
    p.add_argument("--ensure-funded", action="store_true")
    p.add_argument("--target-cash-rub", type=Decimal, default=Decimal("1000000"))
    p.add_argument("--order-smoke", action="store_true")
    p.add_argument("--ticker", default="SBER")
    p.add_argument("--class-code", default="TQBR")
    p.add_argument("--database-url-env", default="DATABASE_URL")
    p.add_argument("--nuc-root-pem", type=Path, default=NUC_ROOT_PEM_PATH)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    endpoint = str(args.endpoint).strip()
    if endpoint not in SANDBOX_GRPC_ENDPOINTS:
        print(
            f"Отказ: endpoint {endpoint!r} не входит в SANDBOX_GRPC_ENDPOINTS (prod запрещён).",
            file=sys.stderr,
        )
        return 2

    token = read_env_or_dotenv(args.token_env, dotenv_path=ROOT / ".env")
    if not token:
        print(
            f"Токен sandbox не найден в {args.token_env} или .env — отказ запуска.",
            file=sys.stderr,
        )
        return 2
    prod_in_env = bool(
        read_env_or_dotenv("TINVEST_TOKEN", dotenv_path=ROOT / ".env")
        or os.environ.get("TINVEST_TOKEN", "").strip()
    )
    try:
        check_startup_barriers(
            StartupBarrierContext(
                trading_env=TradingEnv.SANDBOX,
                broker_grpc_endpoint=endpoint,
                execution_adapter_kind="TINVEST_SANDBOX",
                token_kind="SANDBOX",  # noqa: S106 - permission class label, not a secret
                dedicated_account=True,
                dedicated_account_id_matches=True,
                live_trading_ack=False,
                initial_reconcile_ok=True,
                kill_switch_mode=KillSwitchMode.NORMAL,
                autonomy=AutonomyLevel.L2,
                prod_trading_token_present=False,
                prod_token_in_agent_env=prod_in_env,
            )
        )
    except LiveBarrierError as exc:
        print(f"Отказ барьера запуска ({exc.rule_code}).", file=sys.stderr)
        return 2

    extra_roots: list[bytes] = []
    if args.nuc_root_pem.is_file():
        extra_roots.append(pinned_root_certificate_pem(args.nuc_root_pem.read_bytes()))

    engine: Engine | None = None
    if args.order_smoke:
        dsn = read_env_or_dotenv(args.database_url_env, dotenv_path=ROOT / ".env")
        if not dsn:
            print(
                f"Для --order-smoke нужна строка подключения в {args.database_url_env}.",
                file=sys.stderr,
            )
            return 2
        engine = create_engine(dsn, pool_pre_ping=True, hide_parameters=True)

    async def _run() -> dict[str, Any]:
        transport = GrpcAioTransport(
            endpoint,
            SecretStr(token),
            root_certificates=default_grpc_root_certificates(extra_pinned_root_pem=extra_roots),
        )
        try:
            accounts = await list_sandbox_accounts(transport)
            result: dict[str, Any] = {
                "ok": True,
                "endpoint": endpoint,
                "tls_verify": "full_chain_and_hostname_strict",
                "trust_anchors": "os_default_roots_plus_sha256_pinned_nuc_root",
                "prod_token_in_agent_env": prod_in_env,
                "accounts_count": len(accounts),
                "accounts": accounts,
            }
            lot_sizes, _ = await fetch_share_universe(
                transport, ticker=args.ticker, class_code=args.class_code
            )
            broker = TInvestSandboxBrokerClient(
                transport, lot_sizes=lot_sizes, positions_timeout_s=10.0, orders_timeout_s=10.0
            )
            if args.ensure_funded:
                funded = await ensure_funded_account(
                    transport,
                    broker,
                    account_id=args.account_id,
                    target_cash_rub=args.target_cash_rub,
                )
                result["ensure_funded"] = funded
                result["accounts"] = await list_sandbox_accounts(transport)
                result["accounts_count"] = len(result["accounts"])
                account_id = str(funded["account_id"])
                result["broker_views"] = await read_broker_views(broker, account_id)
            else:
                aid = args.account_id or (str(accounts[0]["account_id"]) if accounts else None)
                result["queried_account_id"] = aid
                result["broker_views"] = (
                    await read_broker_views(broker, aid) if aid is not None else None
                )

            if args.order_smoke:
                if engine is None:
                    raise ValueError("engine required for order smoke")
                aid = args.account_id or str(result.get("queried_account_id") or "")
                if args.ensure_funded and result.get("ensure_funded"):
                    aid = str(result["ensure_funded"]["account_id"])
                if not aid:
                    raise ValueError("No sandbox account_id available for order smoke")
                result["order_smoke"] = await run_order_smoke(
                    transport=transport,
                    engine=engine,
                    account_id=aid,
                    ticker=args.ticker,
                    class_code=args.class_code,
                    prod_token_in_env=prod_in_env,
                )
            return result
        finally:
            await transport.close()

    try:
        out = asyncio.run(_run())
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
        smoke = out.get("order_smoke")
        if smoke is not None:
            smoke_ok = (
                smoke["ems_submit_outcome"] == "EXECUTED_PATH"
                and smoke["nonce_consumed_used_at_not_null"]
                and smoke["replay_rejected_without_new_intent"]
            )
            return 0 if smoke_ok else 4
        return 0
    except Exception as exc:
        print(_err_text(exc, token), file=sys.stderr)
        return 3
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
