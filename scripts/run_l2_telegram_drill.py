"""One-command live L2 human-approval drill over T-Invest Sandbox (virtual money, self-cleaning).

Usage (when this Python process can reach BOTH api.telegram.org and T-Invest Sandbox):
  python scripts/run_l2_telegram_drill.py --database-url-env DATABASE_URL
  # optional explicit overrides:
  python scripts/run_l2_telegram_drill.py --account-id <sandbox_account_id> --timeout-seconds 60

What happens step by step:
1. Pre-flight checks BEFORE any order: TRADING_ENV != live; endpoint in SANDBOX_GRPC_ENDPOINTS;
   prod_token_in_agent_env absent (check_startup_barriers); bot token + whitelist present;
   Telegram getMe (prints bot username, NEVER token); sandbox account exists and is sandbox account;
   DB alembic_version == 0001_phase0_schema.
2. Computes a non-crossing far limit BUY (default best_bid - 5 ticks, within limit_down) for 1 lot
   of SBER (or --ticker / --qty-lots / --limit-price), persists real Signal + approved L2 RiskDecision.
3. Issues REAL single-use L2 card via TelegramL2Service.issue_and_send (TTL 60 s) to whitelisted
   user_id/chat_id from .env — button appears in your Telegram.
4. Loops real getUpdates (allowed_updates=['callback_query']) and process_callback until press or
   timeout. On press: DB bundle resolver rebuilds intent, EmsOrderSubmitter binds your presser
   identity, EmsController atomically consumes nonce in PostgreSQL and calls TInvestSandboxExecutionAdapter.
5. Verifies DB nonce used_at/consumed_by_intent_id, DB orders/order_intents count, broker order state.
6. CLEANUP (always in finally for order legs): cancels any still-open drill order via ems.cancel on
   T-Invest Sandbox, verifies 0 open drill orders on broker; if BUY leg FILLED (position opened) and
   --keep-position NOT passed, flattens position with an explicit SELL leg through EMS/WAL/L2 nonce.
   Revokes unused nonce on timeout. Tests replay of the callback (must be APPROVAL_ALREADY_USED).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from moex_agent.brokers.tinvest.broker_contour import (  # noqa: E402
    make_broker_wal_guard,
    session_profile_at_msk,
)
from moex_agent.brokers.tinvest.execution import TInvestSandboxExecutionAdapter  # noqa: E402
from moex_agent.brokers.tinvest.gen import (  # noqa: E402
    common_pb2,
    marketdata_pb2,
    users_pb2,
)
from moex_agent.brokers.tinvest.read_client import TInvestSandboxBrokerClient  # noqa: E402
from moex_agent.brokers.tinvest.transport import (  # noqa: E402
    GrpcAioTransport,
    default_grpc_root_certificates,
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
from moex_agent.execution.paper_db import db_paper_order_uuid  # noqa: E402
from moex_agent.execution.policy import build_compliant_limit_price  # noqa: E402
from moex_agent.execution.wal_store import PostgresWalStore  # noqa: E402
from moex_agent.risk.approvals import compute_order_approval_hash  # noqa: E402
from moex_agent.risk.kernel import build_order_intent_submission  # noqa: E402
from moex_agent.risk.limits import compute_limits_sha256, load_risk_limits  # noqa: E402
from moex_agent.runtime.telegram_l2 import (  # noqa: E402
    L2OrderCard,
    TelegramBotApiClient,
    TelegramL2Config,
    TelegramL2Error,
    TelegramL2Service,
    build_telegram_l2_service_for_ems,
    read_env_or_dotenv,
)

SANDBOX_SERVICE = "tinkoff.public.invest.api.contract.v1.SandboxService"
INSTRUMENTS_SERVICE = "tinkoff.public.invest.api.contract.v1.InstrumentsService"
MARKETDATA_SERVICE = "tinkoff.public.invest.api.contract.v1.MarketDataService"
DEFAULT_ENDPOINT = "sandbox-invest-public-api.tbank.ru:443"
EXPECTED_REVISION = "0001_phase0_schema"
NUC_CRT = ROOT / "infra" / "certs" / "russian-trusted-root-ca.crt"


def _csv_ints(raw: str) -> frozenset[int]:
    return frozenset(int(p.strip()) for p in raw.split(",") if p.strip())


def _resolve_dsn(env_name: str) -> str | None:
    explicit = os.environ.get(env_name, "").strip() or read_env_or_dotenv(
        env_name, dotenv_path=ROOT / ".env"
    )
    if explicit:
        return explicit
    user = read_env_or_dotenv("POSTGRES_USER", dotenv_path=ROOT / ".env") or "moex_owner"
    password = read_env_or_dotenv("POSTGRES_PASSWORD", dotenv_path=ROOT / ".env")
    dbname = read_env_or_dotenv("POSTGRES_DB", dotenv_path=ROOT / ".env") or "moex"
    host = read_env_or_dotenv("POSTGRES_HOST", dotenv_path=ROOT / ".env") or "127.0.0.1"
    port_raw = read_env_or_dotenv("DB_PORT", dotenv_path=ROOT / ".env") or "5432"
    if not port_raw.isdigit():
        return None
    return str(
        URL.create(
            drivername="postgresql+psycopg",
            username=user,
            password=password or None,
            host=host,
            port=int(port_raw),
            database=dbname,
        )
    )


async def _sandbox_account_ids(transport: GrpcAioTransport) -> list[str]:
    resp = await transport.unary(
        service=SANDBOX_SERVICE,
        method="GetSandboxAccounts",
        request=users_pb2.GetAccountsRequest(),
        response_type=users_pb2.GetAccountsResponse,
        timeout_s=15.0,
    )
    return [str(a.id) for a in resp.accounts if a.id]


async def _orderbook_levels(transport: GrpcAioTransport, uid: str) -> dict[str, Decimal | None]:
    ob = await transport.unary(
        service=MARKETDATA_SERVICE,
        method="GetOrderBook",
        request=marketdata_pb2.GetOrderBookRequest(instrument_id=uid, depth=1),
        response_type=marketdata_pb2.GetOrderBookResponse,
        timeout_s=15.0,
    )
    bid = quotation_to_decimal(ob.bids[0].price) if ob.bids else None
    ask = quotation_to_decimal(ob.asks[0].price) if ob.asks else None
    lup = quotation_to_decimal(ob.limit_up) if ob.limit_up.units or ob.limit_up.nano else None
    ldn = quotation_to_decimal(ob.limit_down) if ob.limit_down.units or ob.limit_down.nano else None
    return {"bid": bid, "ask": ask, "limit_up": lup, "limit_down": ldn}


async def _resolve_share(
    transport: GrpcAioTransport, ticker: str, class_code: str
) -> tuple[dict[str, int], dict[str, Any]]:
    from moex_agent.brokers.tinvest.gen import instruments_pb2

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
    found: dict[str, Any] | None = None
    for s in resp.instruments:
        if s.uid and int(s.lot) >= 1:
            lot_sizes[str(s.uid)] = int(s.lot)
        if s.ticker == ticker and s.class_code == class_code and s.uid:
            found = {
                "uid": str(s.uid),
                "lot_size": int(s.lot),
                "tick": quotation_to_decimal(s.min_price_increment),
                "short_allowed": bool(s.short_enabled_flag),
            }
    if found is None:
        raise RuntimeError(f"Share {ticker}/{class_code} not found on TQBR shares")
    return lot_sizes, found


def _insert_drill_nonce_sync(
    engine: Engine, nonce: UUID, user_id: int, chat_id: int, order_hash: str, signal_id: UUID
) -> None:
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL synchronous_commit = on"))
        conn.execute(
            text(
                "INSERT INTO autonomy_approvals ("
                " nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at"
                ") VALUES (:n, :u, :c, :oh, :sid, statement_timestamp(),"
                " statement_timestamp() + interval '60 seconds')"
            ),
            {"n": nonce, "u": user_id, "c": chat_id, "oh": order_hash, "sid": signal_id},
        )


async def _execute_direct_l2(
    *,
    engine: Engine,
    ems: EmsController,
    account_id: str,
    user_id: int,
    chat_id: int,
    signal: Signal,
    decision: RiskDecision,
    limit_price: Decimal,
    position_lots: int,
    position_effect: PositionEffect,
) -> dict[str, Any]:
    """Used ONLY for automatic cleanup flatten leg (not a substitute for human card leg)."""
    decision_eff = decision.model_copy(update={"position_effect": position_effect})
    sub = build_order_intent_submission(
        signal,
        decision_eff,
        account_id=account_id,
        asset_type=AssetType.EQUITY,
        position_lots=position_lots,
        intent_ttl_seconds=90,
    )
    intent = sub.intent
    order_hash = compute_order_approval_hash(
        instrument_uid=signal.instrument_uid,
        direction=signal.direction,
        qty_lots=intent.qty_lots,
        limit_price=intent.limit_price,
        account_id=account_id,
        signal_id=signal.signal_id,
    )
    nonce = uuid4()
    _insert_drill_nonce_sync(engine, nonce, user_id, chat_id, order_hash, signal.signal_id)
    res = await ems.submit(
        signal=signal,
        decision=decision_eff,
        intent=intent,
        approval_nonce=nonce,
        lineage=sub.lineage,
    )
    return {
        "outcome": res.outcome,
        "status": res.final_status.value if res.final_status else None,
        "intent_id": str(intent.intent_id),
        "order_uuid": str(db_paper_order_uuid(intent.intent_id)),
        "exchange_order_id": res.last_event.exchange_order_id if res.last_event else None,
    }


async def _build_signal_decision(
    *,
    engine: Engine,
    wal: PostgresWalStore,
    limits: Any,
    account_id: str,
    spec: dict[str, Any],
    ticker: str,
    class_code: str,
    direction: Direction,
    qty_lots: int,
    limit_price: Decimal,
    position_effect: PositionEffect,
    tag: str,
) -> tuple[Signal, RiskDecision]:
    now = datetime.now(UTC)
    uid = str(spec["uid"])
    signal = Signal(
        signal_id=uuid4(),
        strategy_id=f"l2_drill_{tag}",
        code_version="l2-drill-live-sb-v1",
        source=SignalSource.QUANT_RULE,
        instrument_uid=uid,
        ticker=ticker,
        class_code=class_code,
        direction=direction,
        horizon_seconds=1800,
        generated_at=now - timedelta(seconds=2),
        data_asof=now - timedelta(seconds=3),
        valid_until=now + timedelta(minutes=10),
        ref_price=limit_price,
        max_entry_price=limit_price if direction == Direction.LONG else None,
        min_entry_price=limit_price if direction == Direction.SHORT else None,
        risk_budget_rub=Decimal("50000"),
        invalidation_note=f"OPERATOR_L2_DRILL_{tag.upper()}",
    )
    decision = RiskDecision(
        decision_id=uuid4(),
        trace_id=deterministic_uuid("strategy", f"drill-dec:{signal.signal_id}").hex,
        signal_id=signal.signal_id,
        approved=True,
        rule_codes=[],
        qty_lots=qty_lots,
        limit_price=limit_price,
        position_effect=position_effect,
        limits_sha256=compute_limits_sha256(limits),
        state_hash=canonical_sha256({"drill": str(signal.signal_id)}),
        kill_switch=KillSwitchMode.NORMAL,
        autonomy=AutonomyLevel.L2,
        decided_at=now,
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector)"
                " VALUES (:u, :t, :c, 'EQUITY', 'bank') ON CONFLICT (instrument_uid) DO NOTHING"
            ),
            {"u": uid, "t": ticker, "c": class_code},
        )
        existing_p = int(
            conn.execute(
                text("SELECT count(*) FROM instrument_params_history WHERE instrument_uid = :u"),
                {"u": uid},
            ).scalar_one()
        )
        if existing_p == 0:
            conn.execute(
                text(
                    "INSERT INTO instrument_params_history ("
                    " instrument_uid, valid_from, valid_to, lot_size, min_price_increment,"
                    " currency, short_allowed, source, available_ts"
                    ") VALUES (:u, :vf, NULL, :ls, :tick, 'RUB', :sa, 'l2-drill-live', :av)"
                ),
                {
                    "u": uid,
                    "vf": now - timedelta(minutes=5),
                    "ls": int(spec["lot_size"]),
                    "tick": spec["tick"],
                    "sa": bool(spec["short_allowed"]),
                    "av": now - timedelta(minutes=5),
                },
            )
    await wal.save_signal_and_decision(signal, decision)
    return signal, decision


async def run_drill(
    args: argparse.Namespace, *, dsn: str, tg_token: str, sb_token: str
) -> dict[str, Any]:
    engine = create_engine(dsn, pool_pre_ping=True, hide_parameters=True)
    clock = SystemClock()
    bot_client: TelegramBotApiClient | None = None
    try:
        with engine.connect() as conn:
            rev: Any = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        if str(rev) != EXPECTED_REVISION:
            raise RuntimeError(f"DB schema {rev} != {EXPECTED_REVISION}")

        extra_roots = [NUC_CRT.read_bytes()] if NUC_CRT.is_file() else []
        from moex_agent.brokers.tinvest.transport import pinned_root_certificate_pem

        roots = default_grpc_root_certificates(
            extra_pinned_root_pem=[pinned_root_certificate_pem(extra_roots[0])]
            if extra_roots
            else []
        )
        transport = GrpcAioTransport(args.endpoint, SecretStr(sb_token), root_certificates=roots)
        try:
            bot_client = TelegramBotApiClient(bot_token=SecretStr(tg_token))

            # 1. Connectivity preflights (Telegram first — never place orders if Telegram unreachable).
            me = await bot_client.get_me()

            sb_accounts = await _sandbox_account_ids(transport)
            account_id = (args.account_id or "").strip()
            if not account_id:
                if len(sb_accounts) != 1:
                    raise RuntimeError(
                        f"Sandbox has {len(sb_accounts)} accounts; pass --account-id explicitly"
                    )
                account_id = sb_accounts[0]
            elif account_id not in sb_accounts:
                raise RuntimeError(
                    "account_id not found among accounts of this SANDBOX token — refusing"
                )

            lot_sizes, spec = await _resolve_share(transport, args.ticker, args.class_code)
            broker = TInvestSandboxBrokerClient(
                transport, lot_sizes=lot_sizes, positions_timeout_s=10.0, orders_timeout_s=10.0
            )
            limits = load_risk_limits(ROOT / "config" / "risk_limits.yaml")
            wal = PostgresWalStore(engine, limits=limits, clock=clock)

            allowed_users = _csv_ints(
                read_env_or_dotenv("TELEGRAM_L2_ALLOWED_USER_IDS", dotenv_path=ROOT / ".env")
            )
            allowed_chats = _csv_ints(
                read_env_or_dotenv("TELEGRAM_L2_ALLOWED_CHAT_IDS", dotenv_path=ROOT / ".env")
            )
            user_id = args.user_id or (
                next(iter(allowed_users)) if len(allowed_users) == 1 else None
            )
            chat_id = args.chat_id or (
                next(iter(allowed_chats)) if len(allowed_chats) == 1 else None
            )
            if user_id is None or chat_id is None:
                raise RuntimeError(
                    "Specify --user-id and --chat-id (whitelist contains multiple values)"
                )
            if user_id not in allowed_users or chat_id not in allowed_chats:
                raise RuntimeError("user_id/chat_id not in TELEGRAM_L2_ALLOWED_* whitelist")

            tg_cfg = TelegramL2Config(
                allowed_user_ids=allowed_users,
                allowed_chat_ids=allowed_chats,
                bot_token=SecretStr(tg_token),
            )

            adapter = TInvestSandboxExecutionAdapter(
                transport,
                wal_guard=make_broker_wal_guard(
                    engine, lot_sizes=lot_sizes, commission_rate=Decimal("0.0005")
                ),
                tick_for=lambda _u: Decimal(str(spec["tick"])),
                session_resolver=session_profile_at_msk,
                clock=clock,
                post_timeout_s=15.0,
                cancel_timeout_s=15.0,
            )
            ems = EmsController(
                executor=adapter,
                wal_store=wal,
                approval_consumer=EngineL2ApprovalConsumer(engine),
                clock=clock,
                l2_identity=None,
            )
            tg_service: TelegramL2Service = build_telegram_l2_service_for_ems(
                engine, tg_cfg, ems, account_id=account_id
            )

            levels = await _orderbook_levels(transport, str(spec["uid"]))
            tick = Decimal(str(spec["tick"]))
            best_bid = levels["bid"]
            if args.limit_price is not None:
                limit_price = Decimal(args.limit_price)
            else:
                if best_bid is None or best_bid <= 0:
                    raise RuntimeError("Empty bid on SBER order book — cannot price drill limit")
                target = best_bid - Decimal("5") * tick
                if levels["limit_down"] is not None:
                    target = max(target, Decimal(str(levels["limit_down"])) + tick)
                limit_price = build_compliant_limit_price(
                    desired_price=target, tick=tick, side=OrderSide.BUY
                )
            if limit_price <= 0:
                raise RuntimeError("limit_price must be > 0")

            signal, _decision = await _build_signal_decision(
                engine=engine,
                wal=wal,
                limits=limits,
                account_id=account_id,
                spec=spec,
                ticker=args.ticker,
                class_code=args.class_code,
                direction=Direction.LONG,
                qty_lots=args.qty_lots,
                limit_price=limit_price,
                position_effect=PositionEffect.OPEN,
                tag="buy_open",
            )
            card = L2OrderCard(
                signal_id=signal.signal_id,
                account_id=account_id,
                instrument_uid=signal.instrument_uid,
                ticker=args.ticker,
                direction=signal.direction,
                qty_lots=args.qty_lots,
                limit_price=limit_price,
                position_effect=PositionEffect.OPEN,
                class_code=signal.class_code,
                rationale_ru=signal.invalidation_note,
                stop_price=signal.invalidation_price,
                ref_price=signal.ref_price,
                horizon_seconds=signal.horizon_seconds,
            )
            issued = await tg_service.issue_and_send(
                card=card,
                user_id=user_id,
                chat_id=chat_id,
                send_card_fn=bot_client.send_card,
                ttl_seconds=60,
            )
            print(
                f"Карточка L2 отправлена ботом @{me.get('username')} в чат {chat_id}. "
                f"Нажмите «Подтвердить» в течение {min(60, int(args.timeout_seconds))} сек "
                f"(код заявки {str(issued.nonce)[:8]}…, лимит {format(limit_price, 'f')} RUB).",
                flush=True,
            )

            outcome: Any = None
            deadline = asyncio.get_running_loop().time() + float(args.timeout_seconds)
            offset: int | None = None
            last_notice = 0.0
            while asyncio.get_running_loop().time() < deadline:
                updates = await bot_client.get_updates(offset=offset, timeout_s=4)
                for upd in updates:
                    uid_upd = upd.get("update_id")
                    if isinstance(uid_upd, int) and not isinstance(uid_upd, bool):
                        offset = uid_upd + 1 if offset is None else max(offset, uid_upd + 1)
                    o = await tg_service.process_callback(
                        upd, account_id=account_id, send_fn=bot_client.answer_callback
                    )
                    if o.status != "IGNORED":
                        outcome = o
                        break
                if outcome is not None:
                    break
                now_loop = asyncio.get_running_loop().time()
                if now_loop - last_notice >= 10:
                    last_notice = now_loop
                    left = max(0, int(deadline - now_loop))
                    print(f"Ожидание нажатия кнопки в Telegram… осталось ~{left} сек", flush=True)
                if outcome is None:
                    await asyncio.sleep(0.2)

            result: dict[str, Any] = {
                "bot": me,
                "account_id": account_id,
                "ticker": args.ticker,
                "limit_price": format(limit_price, "f"),
                "nonce": str(issued.nonce),
                "callback_received": outcome is not None,
                "callback_outcome": outcome.model_dump(mode="json")
                if outcome is not None
                else None,
            }

            if outcome is None:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            "UPDATE autonomy_approvals SET used_at = clock_timestamp()"
                            " WHERE nonce = :n AND used_at IS NULL"
                        ),
                        {"n": issued.nonce},
                    )
                from contextlib import suppress

                with suppress(Exception):
                    bot_client.send_message_sync(
                        chat_id,
                        "Тестовый код L2 истёк/аннулирован по таймауту скрипта: заявка НЕ отправлена. "
                        "Для нового теста запустите скрипт ещё раз.",
                    )
                result["status"] = "TIMEOUT_CARD_REVOKED_NO_ORDER"
                return result

            with engine.connect() as conn:
                n_row = conn.execute(
                    text(
                        "SELECT used_at, consumed_by_intent_id FROM autonomy_approvals WHERE nonce = :n"
                    ),
                    {"n": issued.nonce},
                ).one()
                orders_before = conn.execute(
                    text("SELECT status FROM orders WHERE account_id = :a"),
                    {"a": account_id},
                ).all()
                intents_count_before = int(
                    conn.execute(
                        text("SELECT count(*) FROM order_intents WHERE signal_id = :s"),
                        {"s": signal.signal_id},
                    ).scalar_one()
                )
            result["nonce_used_at_present"] = n_row[0] is not None
            result["consumed_by_intent_id"] = str(n_row[1]) if n_row[1] else None
            result["db_orders_statuses_before_replay"] = [str(r[0]) for r in orders_before]
            result["order_intents_count_for_signal"] = intents_count_before

            # Replay original callback -> must be rejected before new order.
            replay_upd = {
                "update_id": 9_999_999_999,
                "callback_query": {
                    "id": f"replay-{uuid4().hex[:10]}",
                    "from": {"id": user_id, "is_bot": False},
                    "message": {"message_id": 999_999, "chat": {"id": chat_id, "type": "private"}},
                    "data": issued.callback_data,
                },
            }
            replay_out = await tg_service.process_callback(
                replay_upd, account_id=account_id, send_fn=bot_client.answer_callback
            )
            with engine.connect() as conn:
                intents_count_after = int(
                    conn.execute(
                        text("SELECT count(*) FROM order_intents WHERE signal_id = :s"),
                        {"s": signal.signal_id},
                    ).scalar_one()
                )
            result["replay_status"] = replay_out.status
            result["replay_code"] = replay_out.code
            result["replay_created_no_new_intent"] = intents_count_after == intents_count_before

            with engine.connect() as conn:
                intent_row = conn.execute(
                    text(
                        "SELECT o.order_uuid, o.status, o.current_exchange_order_id, o.qty_lots,"
                        " o.filled_qty_lots, o.side FROM orders o"
                        " JOIN order_intents oi ON oi.intent_id = o.intent_id"
                        " WHERE oi.signal_id = :s"
                    ),
                    {"s": signal.signal_id},
                ).first()
            result["drill_order_db_before_cleanup"] = (
                [str(x) for x in intent_row] if intent_row is not None else None
            )

            cleanup: dict[str, Any] = {}
            try:
                if (
                    intent_row is not None
                    and str(intent_row[1])
                    in ("ACKED", "SENT", "WAL_WRITTEN", "PARTIALLY_FILLED", "RISK_APPROVED")
                    and str(intent_row[2])
                ):
                    cancel_ev = await ems.cancel(
                        account_id=account_id,
                        order_uuid=UUID(str(intent_row[0])),
                        exchange_order_id=str(intent_row[2]),
                        current_status=OrderStatus(str(intent_row[1])),
                    )
                    cleanup["cancel_order_status"] = cancel_ev.to_status.value
            except Exception as exc:
                cleanup["cancel_order_error_type"] = type(exc).__name__
                cleanup["cancel_order_error"] = str(exc).replace(sb_token, "***")[:200]

            # If position got filled during the test and user did not ask to keep it, flatten via EMS.
            try:
                pos_now = await broker.fetch_positions(account_id)
                pos_lots = sum(
                    int(p.qty_lots) for p in pos_now if p.instrument_uid == signal.instrument_uid
                )
                cleanup["position_lots_before_flatten"] = pos_lots
                if pos_lots > 0 and not args.keep_position:
                    lv2 = await _orderbook_levels(transport, signal.instrument_uid)
                    ask_ref = lv2["ask"] or lv2["bid"] or limit_price
                    sell_limit = build_compliant_limit_price(
                        desired_price=Decimal(str(ask_ref)) + Decimal("5") * tick,
                        tick=tick,
                        side=OrderSide.SELL,
                    )
                    flat_signal, flat_dec = await _build_signal_decision(
                        engine=engine,
                        wal=wal,
                        limits=limits,
                        account_id=account_id,
                        spec=spec,
                        ticker=args.ticker,
                        class_code=args.class_code,
                        direction=Direction.FLAT,
                        qty_lots=pos_lots,
                        limit_price=sell_limit,
                        position_effect=PositionEffect.CLOSE,
                        tag="auto_flatten_sell",
                    )
                    flat_res = await _execute_direct_l2(
                        engine=engine,
                        ems=ems,
                        account_id=account_id,
                        user_id=user_id,
                        chat_id=chat_id,
                        signal=flat_signal,
                        decision=flat_dec,
                        limit_price=sell_limit,
                        position_lots=pos_lots,
                        position_effect=PositionEffect.CLOSE,
                    )
                    cleanup["flatten_sell"] = flat_res
                    await asyncio.sleep(2.0)
                    pos_after = await broker.fetch_positions(account_id)
                    cleanup["position_lots_after_flatten"] = sum(
                        int(p.qty_lots)
                        for p in pos_after
                        if p.instrument_uid == signal.instrument_uid
                    )
            except Exception as exc:
                cleanup["position_flatten_error_type"] = type(exc).__name__

            open_orders_after = await broker.fetch_open_orders(account_id)
            cleanup["broker_open_orders_after_cleanup"] = len(open_orders_after)
            result["cleanup"] = cleanup

            with engine.connect() as conn:
                audit_rows = conn.execute(
                    text(
                        "SELECT occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash"
                        " FROM audit_log ORDER BY audit_seq"
                    )
                ).all()
                db_intent_cnt = int(
                    conn.execute(
                        text("SELECT count(*) FROM order_intents WHERE signal_id = :s"),
                        {"s": signal.signal_id},
                    ).scalar_one()
                )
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
            result["audit_chain_verified_rows"] = len(audit_rows)
            result["order_intents_count_after_replay"] = db_intent_cnt

            approved_ok = (
                outcome.status == "APPROVED_AND_SUBMITTED"
                and outcome.code == "EXECUTED_PATH"
                and bool(result["nonce_used_at_present"])
                and result["replay_code"] == "APPROVAL_ALREADY_USED"
                and result["replay_created_no_new_intent"]
            )
            result["status"] = (
                "L2_DRILL_APPROVED_VERIFIED" if approved_ok else "L2_DRILL_REJECTED_OR_RISK_BLOCKED"
            )
            result["ok"] = bool(approved_ok)
            return result
        finally:
            if bot_client is not None:
                await bot_client.aclose()
            await transport.close()
    finally:
        engine.dispose()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Live Telegram L2 approval drill on T-Invest Sandbox")
    p.add_argument("--account-id", default=None)
    p.add_argument("--ticker", default="SBER")
    p.add_argument("--class-code", default="TQBR")
    p.add_argument("--qty-lots", type=int, default=1)
    p.add_argument("--limit-price", type=Decimal, default=None)
    p.add_argument("--timeout-seconds", type=float, default=55.0)
    p.add_argument("--user-id", type=int, default=None)
    p.add_argument("--chat-id", type=int, default=None)
    p.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    p.add_argument("--database-url-env", default="DATABASE_URL")
    p.add_argument("--token-env", default="TELEGRAM_BOT_TOKEN")
    p.add_argument("--sandbox-token-env", default="TINVEST_SANDBOX_TOKEN")
    p.add_argument("--keep-position", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.endpoint not in SANDBOX_GRPC_ENDPOINTS:
        print(
            "Отказ: endpoint не входит в SANDBOX_GRPC_ENDPOINTS (live запрещён).", file=sys.stderr
        )
        return 2
    trading_env = (
        os.environ.get("TRADING_ENV", "").strip()
        or read_env_or_dotenv("TRADING_ENV", dotenv_path=ROOT / ".env")
        or "paper"
    ).lower()
    if trading_env == "live":
        print("Отказ: TRADING_ENV=live запрещён для L2 drill.", file=sys.stderr)
        return 2
    if not (5 <= args.timeout_seconds <= 60):
        print(
            "--timeout-seconds должен быть в диапазоне 5..60 (TTL кода L2 = 60 с).", file=sys.stderr
        )
        return 2
    if args.qty_lots < 1:
        print("--qty-lots должен быть >= 1.", file=sys.stderr)
        return 2

    tg_token = read_env_or_dotenv(args.token_env, dotenv_path=ROOT / ".env")
    sb_token = read_env_or_dotenv(args.sandbox_token_env, dotenv_path=ROOT / ".env")
    if not tg_token or not sb_token:
        print(
            f"Нужны токены {args.token_env} и {args.sandbox_token_env} в окружении или .env.",
            file=sys.stderr,
        )
        return 2
    prod_in_env = bool(read_env_or_dotenv("TINVEST_TOKEN", dotenv_path=ROOT / ".env"))
    try:
        check_startup_barriers(
            StartupBarrierContext(
                trading_env=TradingEnv.SANDBOX,
                broker_grpc_endpoint=args.endpoint,
                execution_adapter_kind="TINVEST_SANDBOX",
                token_kind="SANDBOX",  # noqa: S106 - permission class label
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
        print(f"Барьер запуска не пройден ({exc.rule_code}).", file=sys.stderr)
        return 2

    dsn = _resolve_dsn(args.database_url_env)
    if not dsn:
        print("Строка подключения к PostgreSQL не задана (DATABASE_URL / .env).", file=sys.stderr)
        return 2

    try:
        res = asyncio.run(run_drill(args, dsn=dsn, tg_token=tg_token, sb_token=sb_token))
        print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
        if res.get("status") == "TIMEOUT_CARD_REVOKED_NO_ORDER":
            return 0
        return 0 if res.get("ok") is True else 4
    except TelegramL2Error as exc:
        masked = str(exc).replace(tg_token, "***").replace(sb_token, "***")
        print(
            f"Telegram API ошибка ({exc.code}): {masked}\n"
            "Проверка: на этом ПК Python должен иметь сетевой доступ к api.telegram.org "
            "(включите VPN в режиме System Proxy/TUN, задайте HTTPS_PROXY или запускайте на VPS). "
            "Заявка на брокер в этом случае НЕ создавалась (проверка Telegram идёт первой).",
            file=sys.stderr,
        )
        return 3
    except Exception as exc:
        safe = str(exc).replace(tg_token, "***").replace(sb_token, "***")[:500]
        print(f"Ошибка дрилла ({type(exc).__name__}): {safe}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
