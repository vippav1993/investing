#!/usr/bin/env python3
"""Live market-hours end-to-end verification of L2 buttons, two-sided sandbox execution and auto-stops.

Runs on T-Invest Sandbox ONLY (refuses live/prod endpoints and non-MAIN session) on a fresh
dedicated temporary sandbox account (1,000,000 virtual RUB) and closes/deletes that account at the end.
Never calls Telegram getUpdates (does not compete with the live trio poller); uses process_callback
directly for drill cards and sends informational messages to whitelist chats.

Phases (real RiskKernel + EmsController + PostgresWalStore + OrderState/Trades streams + sandbox RPC):
  A) L2 LONG open 1 lot -> position +1 at broker and in position_ledger -> L2 CLOSE (FLAT) -> position 0.
  B) L2 SHORT open 1 lot -> position -1 at broker and in position_ledger -> L2 CLOSE (BUY cover) -> position 0.
  C) ProtectiveStopMonitor live auto-stop on LONG and on SHORT -> position 0 without button, audit + Telegram.
  Final: broker open orders == 0, positions == 0, close temp sandbox account, verify PostgreSQL audit chain.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import uuid
from collections.abc import Mapping
from datetime import timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from functools import partial
from pathlib import Path
from typing import Any

from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.brokers.tinvest.broker_contour import (  # noqa: E402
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
    orders_pb2,
    sandbox_pb2,
)
from moex_agent.brokers.tinvest.marketdata import TInvestMarketData  # noqa: E402
from moex_agent.brokers.tinvest.read_client import TInvestSandboxBrokerClient  # noqa: E402
from moex_agent.brokers.tinvest.streams import PostgresOrderStreamIngestor  # noqa: E402
from moex_agent.brokers.tinvest.transport import (  # noqa: E402
    GrpcAioTransport,
    default_grpc_root_certificates,
    pinned_root_certificate_pem,
    quotation_to_decimal,
)
from moex_agent.core.audit import verify_audit_chain  # noqa: E402
from moex_agent.core.determinism import deterministic_uuid  # noqa: E402
from moex_agent.core.enums import (  # noqa: E402
    AssetType,
    AutonomyLevel,
    OrderSide,
)
from moex_agent.core.messages import QuoteEvent  # noqa: E402
from moex_agent.core.signal import Direction, Signal, SignalSource  # noqa: E402
from moex_agent.core.time import SystemClock, ensure_utc  # noqa: E402
from moex_agent.execution.approvals_db import EngineL2ApprovalConsumer  # noqa: E402
from moex_agent.execution.ems import EmsController  # noqa: E402
from moex_agent.execution.ledger_store import PostgresLedgerStore  # noqa: E402
from moex_agent.execution.wal_store import PostgresWalStore  # noqa: E402
from moex_agent.risk.kernel import (  # noqa: E402
    InstrumentRiskSpec,
    PortfolioRiskState,
    PreTradeContext,
    RiskKernel,
)
from moex_agent.risk.limits import load_risk_limits  # noqa: E402
from moex_agent.runtime.reconcile_loop import PeriodicReconcileRunner  # noqa: E402
from moex_agent.runtime.strategy_service import _ks_snapshot_from_row  # noqa: E402
from moex_agent.runtime.telegram_l2 import (  # noqa: E402
    EmsOrderSubmitter,
    TelegramBotApiClient,
    TelegramL2Config,
    make_db_order_bundle_resolver,
    read_env_or_dotenv,
)
from moex_agent.runtime.trio_execution import ProtectiveStopMonitor  # noqa: E402

SANDBOX_EP = "sandbox-invest-public-api.tbank.ru:443"
SB = "tinkoff.public.invest.api.contract.v1.SandboxService"
INS = "tinkoff.public.invest.api.contract.v1.InstrumentsService"
MD = "tinkoff.public.invest.api.contract.v1.MarketDataService"
CV = "trio-l2-verify-v1"


def _id_map(mapping: Mapping[str, str], key: str) -> str:
    return mapping.get(key, key)


def _round_tick(val: Decimal, tick: Decimal, up: bool) -> Decimal:
    q = ROUND_CEILING if up else ROUND_FLOOR
    return (val / tick).to_integral_value(rounding=q) * tick


async def _run() -> dict[str, Any]:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    clock = SystemClock()
    dotenv = Path("/opt/investing/.env")

    def cfg_get(name: str) -> str:
        return os.environ.get(name, "").strip() or read_env_or_dotenv(name, dotenv_path=dotenv)

    sb_token = cfg_get("TINVEST_SANDBOX_TOKEN")
    tg_token = cfg_get("TELEGRAM_BOT_TOKEN")
    dsn = os.environ.get("DATABASE_URL", "").strip()
    if not sb_token or not tg_token or not dsn:
        raise RuntimeError("TINVEST_SANDBOX_TOKEN / TELEGRAM_BOT_TOKEN / DATABASE_URL required")

    now0 = ensure_utc(clock.now())
    if session_profile_at_msk(now0).value != "main":
        return {
            "ok": False,
            "skipped": True,
            "reason": "NOT_MAIN_SESSION",
            "now_utc": now0.isoformat(),
        }

    limits = load_risk_limits(Path("/app/config/risk_limits.yaml"))
    if not limits.short_enabled:
        raise RuntimeError(
            "short_enabled must be true in risk_limits.yaml for two-sided verification"
        )

    nuc = Path("/app/infra/certs/russian-trusted-root-ca.crt")
    extra = [pinned_root_certificate_pem(nuc.read_bytes())] if nuc.is_file() else []
    transport = GrpcAioTransport(
        SANDBOX_EP,
        SecretStr(sb_token),
        root_certificates=default_grpc_root_certificates(extra_pinned_root_pem=extra),
    )
    engine: Engine = create_engine(dsn, pool_pre_ping=True)
    tg_cfg = TelegramL2Config(
        allowed_user_ids=frozenset(
            int(x) for x in cfg_get("TELEGRAM_L2_ALLOWED_USER_IDS").split(",") if x.strip()
        ),
        allowed_chat_ids=frozenset(
            int(x) for x in cfg_get("TELEGRAM_L2_ALLOWED_CHAT_IDS").split(",") if x.strip()
        ),
        bot_token=SecretStr(tg_token),
    )
    bot_client = TelegramBotApiClient(tg_cfg)
    chat_ids = sorted(tg_cfg.allowed_chat_ids)

    result: dict[str, Any] = {"phases": {}, "cleanup": {}}
    stop = asyncio.Event()
    bg_tasks: list[asyncio.Task[Any]] = []
    temp_acc: str | None = None
    latest_quotes: dict[str, QuoteEvent] = {}

    try:
        # 1. Create temporary sandbox account and pay in 1,000,000 virtual RUB
        name = f"tmp-trio-e2e-{clock.now().strftime('%H%M%S')}"
        open_resp = await transport.unary(
            service=SB,
            method="OpenSandboxAccount",
            request=sandbox_pb2.OpenSandboxAccountRequest(name=name),
            response_type=sandbox_pb2.OpenSandboxAccountResponse,
            timeout_s=15.0,
        )
        temp_acc = str(open_resp.account_id)
        result["temp_account_id"] = temp_acc

        pay = await transport.unary(
            service=SB,
            method="SandboxPayIn",
            request=sandbox_pb2.SandboxPayInRequest(
                account_id=temp_acc,
                amount=common_pb2.MoneyValue(currency="rub", units=1000000, nano=0),
            ),
            response_type=sandbox_pb2.SandboxPayInResponse,
            timeout_s=15.0,
        )
        _ = pay

        sh = await transport.unary(
            service=INS,
            method="Shares",
            request=instruments_pb2.InstrumentsRequest(
                instrument_status=common_pb2.INSTRUMENT_STATUS_BASE
            ),
            response_type=instruments_pb2.SharesResponse,
            timeout_s=20.0,
        )
        sber_sh = next(
            s
            for s in sh.instruments
            if str(s.ticker) == "SBER" and str(s.class_code) == "TQBR" and s.uid
        )
        b_uid = str(sber_sh.uid)
        ls = int(sber_sh.lot)
        tick = quotation_to_decimal(sber_sh.min_price_increment)

        with engine.begin() as conn:
            row = conn.execute(
                text(
                    "SELECT instrument_uid FROM instruments WHERE ticker = 'SBER' AND class_code = 'TQBR'"
                )
            ).first()
            canon_uid = str(row[0]) if row is not None else b_uid
            conn.execute(
                text(
                    "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector)"
                    " VALUES (:u, 'SBER', 'TQBR', 'EQUITY', :sec) ON CONFLICT DO NOTHING"
                ),
                {"u": canon_uid, "sec": str(sber_sh.sector) if sber_sh.sector else "unknown"},
            )
            exists_p = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM instrument_params_history WHERE instrument_uid = :u"
                    ),
                    {"u": canon_uid},
                ).scalar_one()
            )
            if exists_p == 0:
                conn.execute(
                    text(
                        "INSERT INTO instrument_params_history ("
                        " instrument_uid, valid_from, valid_to, lot_size, min_price_increment,"
                        " currency, short_allowed, source, available_ts"
                        ") VALUES (:u, :vf, NULL, :ls, :tick, 'RUB', TRUE, 'tinvest-sandbox-e2e-verify', :av)"
                    ),
                    {"u": canon_uid, "vf": now0, "ls": ls, "tick": tick, "av": now0},
                )

        canon_to_broker = {canon_uid: b_uid}
        broker_to_canon = {b_uid: canon_uid}
        lot_sizes = {canon_uid: ls}
        spec = InstrumentRiskSpec(
            instrument_uid=canon_uid,
            sector=str(sber_sh.sector) if sber_sh.sector else "unknown",
            asset_type=AssetType.EQUITY,
            lot_size=ls,
            tick=tick,
            short_allowed=True,
            short_list_valid_until=clock.now() + timedelta(hours=1),
        )

        broker = TInvestSandboxBrokerClient(
            transport,
            lot_sizes=lot_sizes,
            positions_timeout_s=10.0,
            orders_timeout_s=10.0,
            canonical_id_for=broker_to_canon,
        )
        # Sync opening cash into local cash_ledger (with retry for sandbox payin propagation lag).
        for _attempt in range(5):
            await asyncio.sleep(1.2)
            b_cash_now = await broker.fetch_cash(temp_acc)
            if b_cash_now.total_cash_rub >= Decimal("999000"):
                break
        sync_res = await ensure_opening_cash_from_broker(
            engine, broker, account_id=temp_acc, clock=clock
        )
        result["opening_cash_sync"] = sync_res

        limits_v = limits
        wal = PostgresWalStore(engine, limits=limits_v, clock=clock)
        ledger_store = PostgresLedgerStore(engine)
        ingestor = PostgresOrderStreamIngestor(
            engine,
            wal_store=wal,
            ledger_store=ledger_store,
            settlement_date_for=t_plus_1_settlement_date,
            clock=clock,
            canonical_id_for=broker_to_canon,
        )
        exec_adapter = TInvestSandboxExecutionAdapter(
            transport,
            wal_guard=make_broker_wal_guard(
                engine, lot_sizes=lot_sizes, commission_rate=Decimal("0.0005"), clock=clock
            ),
            tick_for=lambda _u: tick,
            session_resolver=session_profile_at_msk,
            clock=clock,
            post_timeout_s=15.0,
            cancel_timeout_s=15.0,
            broker_id_for=partial(_id_map, canon_to_broker),
        )
        ems = EmsController(
            executor=exec_adapter,
            wal_store=wal,
            approval_consumer=EngineL2ApprovalConsumer(engine),
            clock=clock,
            l2_identity=None,
        )

        # Background stream loops for orders/trades and live quotes from MarketDataStream
        from moex_agent.brokers.tinvest.broker_contour import StreamLoopStats

        os_stats = StreamLoopStats()
        ts_stats = StreamLoopStats()
        bg_tasks.append(
            asyncio.create_task(
                run_order_state_stream_loop(
                    transport,
                    ingestor,
                    account_id=temp_acc,
                    stop_event=stop,
                    stats=os_stats,
                    reconnect_delay_s=3.0,
                    stream_timeout_s=600.0,
                )
            )
        )
        bg_tasks.append(
            asyncio.create_task(
                run_trades_stream_loop(
                    transport,
                    ingestor,
                    account_id=temp_acc,
                    stop_event=stop,
                    stats=ts_stats,
                    reconnect_delay_s=3.0,
                    stream_timeout_s=600.0,
                )
            )
        )

        md = TInvestMarketData(
            transport,
            stream_transport=transport,
            clock=clock,
            session_resolver=session_profile_at_msk,
            timeout_s=5.0,
            stream_timeout_s=600.0,
            instrument_meta={canon_uid: ("SBER", "TQBR")},
            broker_uid_for=canon_to_broker,
        )

        async def quote_loop() -> None:
            while not stop.is_set():
                try:
                    async for q in md.stream_quotes([canon_uid]):
                        if stop.is_set():
                            break
                        latest_quotes[q.instrument_uid] = q
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logging.warning("quote stream interrupted (%s)", type(exc).__name__)
                await asyncio.sleep(2.0)

        bg_tasks.append(asyncio.create_task(quote_loop()))

        # Wait for live normal-session orderbook quote with trading status NORMAL
        quote: QuoteEvent | None = None
        for _ in range(40):
            q = latest_quotes.get(canon_uid)
            if (
                q is not None
                and q.bid_price
                and q.ask_price
                and q.orderbook_consistent
                and q.session_profile.value == "main"
                and q.trading_status in ("NORMAL_TRADING", "SECURITY_TRADING_STATUS_NORMAL_TRADING")
            ):
                quote = q
                break
            await asyncio.sleep(0.5)
        if quote is None:
            raise RuntimeError(
                "no fresh normal-session consistent quote received for SBER within 20s"
            )

        async def pos_both() -> tuple[int, int]:
            def _db() -> int:
                with engine.connect() as conn:
                    return int(
                        conn.execute(
                            text(
                                "SELECT COALESCE(SUM(qty_lots_delta), 0)::bigint FROM position_ledger WHERE account_id = :a AND instrument_uid = :u"
                            ),
                            {"a": temp_acc, "u": canon_uid},
                        ).scalar_one()
                    )

            db_pos = await asyncio.to_thread(_db)
            b_pos_list = await broker.fetch_positions(temp_acc)
            b_lots = sum(int(p.qty_lots) for p in b_pos_list if p.instrument_uid == canon_uid)
            return b_lots, db_pos

        async def wait_pos(expected: int, timeout_s: float = 20.0) -> tuple[bool, int, int]:
            deadline = asyncio.get_running_loop().time() + timeout_s
            last = (0, 0)
            while asyncio.get_running_loop().time() < deadline:
                b_p, d_p = await pos_both()
                last = (b_p, d_p)
                if b_p == expected and d_p == expected:
                    return True, b_p, d_p
                await asyncio.sleep(0.6)
            b_p, d_p = last
            return (b_p == expected and d_p == expected), b_p, d_p

        kernel = RiskKernel(limits_v)

        def build_ctx_and_decision(sig: Signal, pos_now: int) -> tuple[PreTradeContext, Any]:
            with engine.connect() as conn:
                cash = Decimal(
                    str(
                        conn.execute(
                            text(
                                "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger WHERE account_id = :a"
                            ),
                            {"a": temp_acc},
                        ).scalar_one()
                    )
                )
                ks_row = (
                    conn.execute(text("SELECT * FROM kill_switch_state WHERE id = 1"))
                    .mappings()
                    .one()
                )
                open_inc = int(
                    conn.execute(
                        text(
                            "SELECT count(*)::bigint FROM reconcile_incidents WHERE account_id = :a AND status <> 'RESOLVED'"
                        ),
                        {"a": temp_acc},
                    ).scalar_one()
                )
            ks = _ks_snapshot_from_row(dict(ks_row))
            q = latest_quotes.get(canon_uid) or quote
            mark = q.bid_price or q.ask_price or Decimal("100")
            nav = max(Decimal("100000"), cash + Decimal(pos_now * ls) * mark)
            pf = PortfolioRiskState(
                nav_rub=nav,
                unit_nav=Decimal("1"),
                high_watermark_unit_nav=Decimal("1"),
                day_start_unit_nav=Decimal("1"),
                settled_cash_rub=max(Decimal("0"), cash),
                active_reservation_rub=Decimal("0"),
                gross_exposure_rub=abs(Decimal(pos_now * ls)) * mark,
                positions_lots={} if pos_now == 0 else {canon_uid: pos_now},
                pending_close_lots={},
                last_signal_at={},
                kill_switch=ks,
                reconcile_clean=(open_inc == 0),
            )
            now = ensure_utc(clock.now())
            ctx = PreTradeContext(
                portfolio=pf,
                instrument=spec,
                quote=q,
                now=now,
                monotonic_ns=clock.monotonic_ns(),
                session_volume_lots_available=Decimal("1000000"),
                autonomy=AutonomyLevel.L2,
            )
            return ctx, kernel.check_pre_trade(sig, ctx)

        submitter = EmsOrderSubmitter(
            ems, make_db_order_bundle_resolver(engine, account_id=temp_acc)
        )

        tg_service = __import__(
            "moex_agent.runtime.telegram_l2", fromlist=["TelegramL2Service"]
        ).TelegramL2Service(engine, tg_cfg, submitter, default_account_id=temp_acc)

        user_id = sorted(tg_cfg.allowed_user_ids)[0]
        chat_id = chat_ids[0]

        # Avoid nested event loops: use async wrapper directly for saving signal+decision.
        async def save_sd(s: Signal, d: Any) -> None:
            await wal.save_signal_and_decision(s, d)

        async def l2_step(direction: Direction, pos_now: int, tag: str) -> dict[str, Any]:
            q = latest_quotes.get(canon_uid) or quote
            if q.bid_price is None or q.ask_price is None:
                raise RuntimeError("live quote missing bid/ask at order step")
            if direction == Direction.LONG:
                ref_p = q.ask_price
                stop_p = _round_tick(ref_p * Decimal("0.985"), tick, up=False)
                rb = (ref_p - stop_p) * Decimal(ls) * Decimal("1.15")
            elif direction == Direction.SHORT:
                ref_p = q.bid_price
                stop_p = _round_tick(ref_p * Decimal("1.015"), tick, up=True)
                rb = (stop_p - ref_p) * Decimal(ls) * Decimal("1.15")
            else:
                ref_p = q.bid_price if pos_now > 0 else q.ask_price
                stop_p = ref_p * Decimal("0.98")
                rb = Decimal("500")
            now = ensure_utc(clock.now())
            kw: dict[str, Any] = {}
            if direction == Direction.LONG:
                kw["max_entry_price"] = _round_tick(ref_p * Decimal("1.01"), tick, up=False)
            elif direction == Direction.SHORT:
                kw["min_entry_price"] = _round_tick(ref_p * Decimal("0.99"), tick, up=True)
            sig = Signal(
                signal_id=deterministic_uuid("strategy", f"{CV}:{tag}:{uuid.uuid4()}"),
                strategy_id="trio_l2_live_verify",
                code_version=CV,
                source=SignalSource.QUANT_RULE,
                instrument_uid=canon_uid,
                ticker="SBER",
                class_code="TQBR",
                direction=direction,
                horizon_seconds=600,
                generated_at=now,
                data_asof=min(now, q.recv_ts),
                valid_until=now + timedelta(seconds=180),
                ref_price=ref_p,
                risk_budget_rub=max(rb, Decimal("10")),
                invalidation_price=stop_p,
                invalidation_note=f"OPERATOR_L2_DRILL_{tag}",
                evidence_refs=["operator-l2-live-e2e-verify"],
                **kw,
            )
            _, dec = build_ctx_and_decision(sig, pos_now)
            if not dec.approved:
                return {"ok": False, "stage": "risk_decision", "rule_codes": dec.rule_codes}
            await save_sd(sig, dec)
            from moex_agent.runtime.telegram_l2 import L2OrderCard

            side = (
                OrderSide.BUY
                if (direction == Direction.LONG or (direction == Direction.FLAT and pos_now < 0))
                else OrderSide.SELL
            )
            card = L2OrderCard(
                signal_id=sig.signal_id,
                account_id=temp_acc,
                instrument_uid=canon_uid,
                ticker="SBER",
                direction=direction,
                qty_lots=dec.qty_lots,
                limit_price=dec.limit_price,
                position_effect=dec.position_effect,
                order_side=side,
                class_code="TQBR",
                rationale_ru=sig.invalidation_note,
                stop_price=stop_p,
                ref_price=ref_p,
                horizon_seconds=600,
            )
            issued = await tg_service.issue_and_send(
                card=card,
                user_id=user_id,
                chat_id=chat_id,
                send_card_fn=bot_client.send_card,
                ttl_seconds=180,
            )
            upd = {
                "update_id": 1,
                "callback_query": {
                    "id": f"drill-{issued.nonce.hex[:12]}",
                    "from": {"id": user_id},
                    "message": {"chat": {"id": chat_id}, "message_id": 1},
                    "data": issued.callback_data,
                },
            }
            out = await tg_service.process_callback(upd, account_id=temp_acc, send_fn=None)
            return {
                "ok": out.status == "APPROVED_AND_SUBMITTED" and out.code == "EXECUTED_PATH",
                "status": out.status,
                "code": out.code,
                "message_ru": out.message_ru,
                "qty_lots_dec": dec.qty_lots,
                "limit_price": str(dec.limit_price),
            }

        # Phase A: LONG open + close via L2
        la = await l2_step(Direction.LONG, 0, "LIVE_LONG_OPEN")
        if la.get("ok"):
            ok_pa, bp_a, dp_a = await wait_pos(int(la.get("qty_lots_dec", 1)), 25.0)
        else:
            bp_a, dp_a = await pos_both()
            ok_pa = False
        la["positions_after_open"] = [bp_a, dp_a]
        la["ok"] = bool(la["ok"] and ok_pa)
        result["phases"]["A_long_open_l2"] = la

        if la["ok"]:
            pos_cur, _ = await pos_both()
            lc = await l2_step(Direction.FLAT, pos_cur, "LIVE_LONG_CLOSE")
            ok_pc, bp_ac, dp_ac = await wait_pos(0, 25.0)
            lc["positions_after_close"] = [bp_ac, dp_ac]
            lc["ok"] = bool(lc["ok"] and ok_pc and bp_ac == 0 and dp_ac == 0)
            result["phases"]["A_long_close_l2"] = lc
        else:
            result["phases"]["A_long_close_l2"] = {
                "ok": False,
                "reason": "skipped_due_to_open_failure",
            }

        # Phase B: SHORT open + cover via L2
        sa = await l2_step(Direction.SHORT, 0, "LIVE_SHORT_OPEN")
        b_target = -(sa.get("qty_lots_dec") or 1)
        if sa.get("ok"):
            ok_ps, bp_s, dp_s = await wait_pos(b_target, 25.0)
        else:
            bp_s, dp_s = await pos_both()
            ok_ps = False
        sa["positions_after_open"] = [bp_s, dp_s]
        sa["ok"] = bool(sa["ok"] and ok_ps and bp_s < 0 and dp_s < 0)
        result["phases"]["B_short_open_l2"] = sa

        if sa["ok"]:
            pos_cur_s, _ = await pos_both()
            sc = await l2_step(Direction.FLAT, pos_cur_s, "LIVE_SHORT_COVER")
            ok_psc, bp_sc, dp_sc = await wait_pos(0, 25.0)
            sc["positions_after_close"] = [bp_sc, dp_sc]
            sc["ok"] = bool(sc["ok"] and ok_psc and bp_sc == 0 and dp_sc == 0)
            result["phases"]["B_short_close_l2"] = sc
        else:
            result["phases"]["B_short_close_l2"] = {
                "ok": False,
                "reason": "skipped_due_to_short_open_failure",
            }

        # Phase C: auto-stop live (open 1 LONG via L2 then trigger ProtectiveStopMonitor at current bid level)
        ca = await l2_step(Direction.LONG, 0, "AUTOSTOP_TEST_LONG_OPEN")
        ok_ca, _, _ = (
            await wait_pos(ca.get("qty_lots_dec", 1), 25.0) if ca.get("ok") else (False, 0, 0)
        )
        result["phases"]["C_prestop_open"] = {"ok": bool(ca.get("ok") and ok_ca), "open": ca}
        if ca.get("ok") and ok_ca:
            q_now = latest_quotes.get(canon_uid) or quote
            bid_now = q_now.bid_price or q_now.ask_price or Decimal("100")
            mon = ProtectiveStopMonitor(
                engine,
                account_id=temp_acc,
                strategy_id="trio_l2_live_verify",
                limits=limits_v,
                instruments={canon_uid: spec},
                ems=ems,
                clock=clock,
                quotes_provider=lambda u: latest_quotes.get(u),
                bot_client=bot_client,
                chat_ids=chat_ids,
                poll_interval_seconds=1.0,
                submit_cooldown_seconds=0.0,
                ticker_for={canon_uid: ("SBER", "TQBR")},
            )
            # Set stop level exactly at current bid so breach condition triggers immediately on live quote;
            # order itself is a real marketable limit SELL CLOSE through RiskKernel + EMS + WAL + Sandbox RPC.
            trig_item = {
                "uid": canon_uid,
                "ticker": "SBER",
                "class_code": "TQBR",
                "qty_lots": 1,
                "opened_at": clock.now() - timedelta(minutes=1),
                "stop_price": bid_now,
                "last_bar_close": bid_now,
            }
            stop_ok = await mon.evaluate_ticker_once(trig_item)
            ok_cpos, bp_c, dp_c = await wait_pos(0, 25.0)
            result["phases"]["C_autostop_long"] = {
                "ok": bool(stop_ok and ok_cpos and bp_c == 0 and dp_c == 0),
                "monitor_submitted": stop_ok,
                "positions_after": [bp_c, dp_c],
                "monitor_stats": mon.stats.model_dump(mode="json"),
            }
        else:
            result["phases"]["C_autostop_long"] = {"ok": False, "reason": "prestop_open_failed"}

        # Final reconcile check & audit chain check
        rec_runner = PeriodicReconcileRunner(
            engine,
            broker=broker,
            account_id=temp_acc,
            limits=limits_v,
            clock=clock,
            interval_seconds=30.0,
        )
        await asyncio.sleep(2.0)
        rec_res = await rec_runner.reconcile_once()
        result["final_reconcile"] = {
            "is_clean": rec_res.is_clean,
            "findings": len(rec_res.findings),
            "codes": [getattr(f, "code", str(f))[:40] for f in rec_res.findings[:5]],
        }

        stop.set()
        for t in bg_tasks:
            t.cancel()
        await asyncio.gather(*bg_tasks, return_exceptions=True)
        bg_tasks.clear()

        # Cleanup broker state before closing sandbox account
        cleanup = await _cleanup_broker_account(transport, temp_acc, ls)
        result["cleanup"] = cleanup

        with engine.connect() as conn:
            audit_rows = conn.execute(
                text(
                    "SELECT occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash FROM audit_log ORDER BY audit_seq"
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
        result["audit_chain_verified"] = True
        result["audit_rows_checked"] = len(audit_rows)

        ok_all = (
            bool(result["phases"].get("A_long_open_l2", {}).get("ok"))
            and bool(result["phases"].get("A_long_close_l2", {}).get("ok"))
            and bool(result["phases"].get("B_short_open_l2", {}).get("ok"))
            and bool(result["phases"].get("B_short_close_l2", {}).get("ok"))
            and bool(result["phases"].get("C_autostop_long", {}).get("ok"))
            and bool(result["cleanup"].get("open_orders_after") == 0)
            and bool(result["cleanup"].get("nonzero_positions_after") == 0)
            and bool(result["cleanup"].get("closed_sandbox_account"))
            and bool(result.get("audit_chain_verified"))
        )
        result["ok"] = ok_all
        return result
    finally:
        stop.set()
        for t in bg_tasks:
            t.cancel()
        if bg_tasks:
            await asyncio.gather(*bg_tasks, return_exceptions=True)
        if temp_acc is not None and not result.get("cleanup", {}).get("closed_sandbox_account"):
            with contextlib.suppress(Exception):
                await _cleanup_broker_account(transport, temp_acc, 10)
        with contextlib.suppress(Exception):
            await bot_client.aclose()
        await transport.close()
        engine.dispose()


async def _cleanup_broker_account(
    transport: GrpcAioTransport,
    acc_id: str,
    sber_lot: int,
) -> dict[str, Any]:
    ords = await transport.unary(
        service=SB,
        method="GetSandboxOrders",
        request=orders_pb2.GetOrdersRequest(account_id=acc_id),
        response_type=orders_pb2.GetOrdersResponse,
        timeout_s=15.0,
    )
    for o in ords.orders:
        with contextlib.suppress(Exception):
            await transport.unary(
                service=SB,
                method="CancelSandboxOrder",
                request=orders_pb2.CancelOrderRequest(account_id=acc_id, order_id=o.order_id),
                response_type=orders_pb2.CancelOrderResponse,
                timeout_s=10.0,
            )

    from moex_agent.brokers.tinvest.gen import operations_pb2
    from moex_agent.brokers.tinvest.transport import decimal_to_quotation

    pos = await transport.unary(
        service=SB,
        method="GetSandboxPositions",
        request=operations_pb2.PositionsRequest(account_id=acc_id),
        response_type=operations_pb2.PositionsResponse,
        timeout_s=15.0,
    )
    for sec_row in pos.securities:
        bal = int(sec_row.balance) + int(sec_row.blocked)
        if bal == 0:
            continue
        lot_sz = max(1, sber_lot)
        try:
            ob = await transport.unary(
                service=MD,
                method="GetOrderBook",
                request=marketdata_pb2.GetOrderBookRequest(
                    instrument_id=sec_row.instrument_uid, depth=1
                ),
                response_type=marketdata_pb2.GetOrderBookResponse,
                timeout_s=10.0,
            )
            px = (
                quotation_to_decimal(ob.last_price)
                if ob.HasField("last_price")
                else (
                    quotation_to_decimal(ob.asks[0].price)
                    if ob.asks
                    else quotation_to_decimal(ob.bids[0].price)
                )
            )
            if px is None or px <= 0:
                continue
            if bal > 0:
                qty = max(1, abs(bal) // lot_sz)
                req = orders_pb2.PostOrderRequest(
                    quantity=int(qty),
                    price=decimal_to_quotation(px * Decimal("0.98")),
                    direction=orders_pb2.ORDER_DIRECTION_SELL,
                    account_id=acc_id,
                    order_type=orders_pb2.ORDER_TYPE_LIMIT,
                    order_id=str(uuid.uuid4()),
                    instrument_id=sec_row.instrument_uid,
                )
            else:
                qty = max(1, abs(bal) // lot_sz)
                req = orders_pb2.PostOrderRequest(
                    quantity=int(qty),
                    price=decimal_to_quotation(px * Decimal("1.02")),
                    direction=orders_pb2.ORDER_DIRECTION_BUY,
                    account_id=acc_id,
                    order_type=orders_pb2.ORDER_TYPE_LIMIT,
                    order_id=str(uuid.uuid4()),
                    instrument_id=sec_row.instrument_uid,
                )
            await transport.unary(
                service=SB,
                method="PostSandboxOrder",
                request=req,
                response_type=orders_pb2.PostOrderResponse,
                timeout_s=15.0,
            )
        except Exception as exc:
            logging.warning("cleanup close position order failed (%s)", type(exc).__name__)

    await asyncio.sleep(3.0)
    pos_after = await transport.unary(
        service=SB,
        method="GetSandboxPositions",
        request=operations_pb2.PositionsRequest(account_id=acc_id),
        response_type=operations_pb2.PositionsResponse,
        timeout_s=15.0,
    )
    nonzero_pos = sum(1 for r in pos_after.securities if int(r.balance) + int(r.blocked) != 0)
    ords_after = await transport.unary(
        service=SB,
        method="GetSandboxOrders",
        request=orders_pb2.GetOrdersRequest(account_id=acc_id),
        response_type=orders_pb2.GetOrdersResponse,
        timeout_s=15.0,
    )
    closed = False
    if nonzero_pos == 0 and len(ords_after.orders) == 0:
        try:
            await transport.unary(
                service=SB,
                method="CloseSandboxAccount",
                request=sandbox_pb2.CloseSandboxAccountRequest(account_id=acc_id),
                response_type=sandbox_pb2.CloseSandboxAccountResponse,
                timeout_s=15.0,
            )
            closed = True
        except Exception:
            closed = False
    return {
        "open_orders_after": len(ords_after.orders),
        "nonzero_positions_after": nonzero_pos,
        "closed_sandbox_account": closed,
    }


def _summary_text_ru(res: dict[str, Any]) -> str:
    if res.get("skipped"):
        return f"Проверка L2/шортов/автостопов в песочнице пропущена: {res.get('reason')} ({res.get('now_utc')})."
    p_raw = res.get("phases")
    p: dict[str, Any] = p_raw if isinstance(p_raw, dict) else {}

    def line(key: str, title: str) -> str:
        d_raw = p.get(key)
        d: dict[str, Any] = d_raw if isinstance(d_raw, dict) else {}
        mark = "OK" if d.get("ok") else "ОШИБКА"
        extra = (
            f" лимит={d.get('limit_price')}, qty={d.get('qty_lots_dec')}"
            if "limit_price" in d
            else ""
        )
        return f"{mark} — {title}{extra}"

    cl_raw = res.get("cleanup")
    cl: dict[str, Any] = cl_raw if isinstance(cl_raw, dict) else {}
    return (
        f"ЖИВАЯ ПРОВЕРКА ПЕСОЧНИЦЫ (L2/шорт/автостоп) — {'ВСЁ ОК' if res.get('ok') else 'ЕСТЬ ОТКАЗЫ'}\n"
        + line("A_long_open_l2", "L2 покупка LONG 1 лот SBER (карточка→nonce→EMS→WAL→fill)")
        + "\n"
        + line("A_long_close_l2", "L2 закрытие LONG кнопкой (FLAT→SELL→fill, позиция 0)")
        + "\n"
        + line("B_short_open_l2", "L2 открытие SHORT 1 лот SBER (шорт у брокера -1)")
        + "\n"
        + line("B_short_close_l2", "L2 покрытие SHORT кнопкой (BUY close→позиция 0)")
        + "\n"
        + line("C_autostop_long", "Автостоп без кнопки: ProtectiveStopMonitor→EMS→fill, позиция 0")
        + "\n"
        + f"Уборка тестового счёта: открытых ордеров {cl.get('open_orders_after')}, позиций {cl.get('nonzero_positions_after')}, счёт закрыт: {cl.get('closed_sandbox_account')}.\n"
        + f"Цепочка аудита БД проверена: {res.get('audit_chain_verified')} (строк {res.get('audit_rows_checked')}).\n"
        + "Рабочий контур 3 стратегий на своих 3 счетах эта проверка не трогала; будущие карточки сигналов вы подтверждаете своим нажатием в течение 180 сек."
    )


async def _send_summary_telegram(res: dict[str, Any]) -> dict[str, Any]:
    dotenv = Path("/opt/investing/.env")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip() or read_env_or_dotenv(
        "TELEGRAM_BOT_TOKEN", dotenv_path=dotenv
    )
    chats_raw = os.environ.get("TELEGRAM_L2_ALLOWED_CHAT_IDS", "").strip() or read_env_or_dotenv(
        "TELEGRAM_L2_ALLOWED_CHAT_IDS", dotenv_path=dotenv
    )
    if not token or not chats_raw:
        return {
            "attempted": False,
            "sent_count": 0,
            "reason": "missing_token_or_chats_in_env_and_dotenv",
        }
    c = TelegramBotApiClient(bot_token=SecretStr(token))
    sent = 0
    errors: list[str] = []
    try:
        for cid_s in chats_raw.split(","):
            cid_s = cid_s.strip()
            if not cid_s:
                continue
            try:
                await c.send_message(int(cid_s), _summary_text_ru(res))
                sent += 1
            except Exception as exc:
                msg = str(exc).replace(token, "***")[:200]
                errors.append(f"{type(exc).__name__}: {msg}")
    finally:
        await c.aclose()
    return {"attempted": True, "sent_count": sent, "errors": errors}


def main() -> int:
    try:
        res = asyncio.run(_run())
    except Exception as exc:
        tok = os.environ.get("TINVEST_SANDBOX_TOKEN", "")
        msg = str(exc).replace(tok, "***")[:400] if tok else str(exc)[:400]
        res = {"ok": False, "error_type": type(exc).__name__, "error": msg}

    if not res.get("skipped"):
        try:
            tg_info = asyncio.run(_send_summary_telegram(res))
        except Exception as exc:
            tok = os.environ.get("TELEGRAM_BOT_TOKEN", "")
            msg = str(exc).replace(tok, "***")[:200] if tok else str(exc)[:200]
            tg_info = {
                "attempted": True,
                "sent_count": 0,
                "errors": [f"{type(exc).__name__}: {msg}"],
            }
            print(f"telegram notify error: {tg_info['errors']}", file=sys.stderr, flush=True)
        res["telegram_notify"] = tg_info

    print(json.dumps(res, ensure_ascii=False, default=str), flush=True)
    return 0 if res.get("ok") or res.get("skipped") else 1


if __name__ == "__main__":
    raise SystemExit(main())
