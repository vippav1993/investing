"""Continuous live T-Invest Sandbox broker-backed contour daemon (ONE EmsController).

Usage:
  python scripts/run_sandbox_contour.py --database-url-env DATABASE_URL --sync-opening-cash --run-seconds 120
  python scripts/run_sandbox_contour.py --database-url-env DATABASE_URL --enable-telegram

What runs in ONE supervised PaperDaemon process:
- Closed 1m (or chosen --timeframe) real candles from T-Invest GetCandles (is_complete=True only).
- Live quotes: default unary-poll GetOrderBook+GetTradingStatus (24/7 on sandbox; honest
  orderbook_consistent=False because unary response lacks broker stream consistency flag) or
  --quote-source stream (MarketDataStream orderbook frames with broker is_consistent flag,
  auto-reconnect on RPC deadline/stream close with backoff, rolling stream timeout 1800s).
- StrategyEngineService: signals/risk_decisions/outbox (never calls EMS directly).
- Real PeriodicReconcileRunner against TInvestSandboxBrokerClient (live broker positions/cash/open
  orders vs PostgreSQL ledgers; pre-start reconcile MUST be clean or script refuses to start).
- Real OrderStateStream and TradesStream loops into PostgresOrderStreamIngestor (fills to ledgers,
  commission delta via verified GetSandboxOrderState executed_commission lookup, reconnect gate).
- Real TInvestSandboxExecutionAdapter behind EmsController + PostgresWalStore + EngineL2ApprovalConsumer
  (L2 orders reachable ONLY via TelegramL2Service when --enable-telegram; base l2_identity=None).
- Refuses TRADING_ENV=live always; endpoint restricted to SANDBOX_GRPC_ENDPOINTS; uses sandbox token.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import SecretStr, ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from moex_agent.brokers.tinvest.broker_contour import (  # noqa: E402
    CandleInstrumentSpec,
    StreamLoopStats,
    TInvestClosedCandlesPoller,
    ensure_opening_cash_from_broker,
    interval_for_timeframe,
    make_broker_wal_guard,
    merge_event_streams,
    run_order_state_stream_loop,
    run_trades_stream_loop,
    session_profile_at_msk,
    t_plus_1_settlement_date,
    unary_quotes_stream,
)
from moex_agent.brokers.tinvest.execution import TInvestSandboxExecutionAdapter  # noqa: E402
from moex_agent.brokers.tinvest.gen import common_pb2, instruments_pb2, users_pb2  # noqa: E402
from moex_agent.brokers.tinvest.marketdata import TInvestMarketData  # noqa: E402
from moex_agent.brokers.tinvest.order_recovery import TInvestOrderRecovery  # noqa: E402
from moex_agent.brokers.tinvest.read_client import TInvestSandboxBrokerClient  # noqa: E402
from moex_agent.brokers.tinvest.streams import PostgresOrderStreamIngestor  # noqa: E402
from moex_agent.brokers.tinvest.transport import (  # noqa: E402
    GrpcAioTransport,
    default_grpc_root_certificates,
    pinned_root_certificate_pem,
    quotation_to_decimal,
)
from moex_agent.core.barriers import (  # noqa: E402
    SANDBOX_GRPC_ENDPOINTS,
    LiveBarrierError,
    StartupBarrierContext,
    check_startup_barriers,
)
from moex_agent.core.enums import AssetType, AutonomyLevel, KillSwitchMode, TradingEnv  # noqa: E402
from moex_agent.core.messages import QuoteEvent  # noqa: E402
from moex_agent.core.time import SystemClock  # noqa: E402
from moex_agent.execution.approvals_db import EngineL2ApprovalConsumer  # noqa: E402
from moex_agent.execution.ems import EmsController  # noqa: E402
from moex_agent.execution.ledger_store import PostgresLedgerStore  # noqa: E402
from moex_agent.execution.wal_store import PostgresWalStore  # noqa: E402
from moex_agent.risk.kernel import InstrumentRiskSpec  # noqa: E402
from moex_agent.risk.limits import load_risk_limits  # noqa: E402
from moex_agent.runtime.paper_daemon import PaperDaemon  # noqa: E402
from moex_agent.runtime.reconcile_loop import PeriodicReconcileRunner  # noqa: E402
from moex_agent.runtime.strategy_service import StrategyEngineService  # noqa: E402
from moex_agent.runtime.telegram_alerts import (  # noqa: E402
    TelegramRiskAlertConfig,
    TelegramRiskAlertLoop,
)
from moex_agent.runtime.telegram_l2 import (  # noqa: E402
    TelegramBotApiClient,
    TelegramL2Config,
    build_telegram_l2_service_for_ems,
    read_env_or_dotenv,
)

SANDBOX_SERVICE = "tinkoff.public.invest.api.contract.v1.SandboxService"
INSTRUMENTS_SERVICE = "tinkoff.public.invest.api.contract.v1.InstrumentsService"
DEFAULT_ENDPOINT = "sandbox-invest-public-api.tbank.ru:443"
EXPECTED_REVISION = "0001_phase0_schema"
NUC_CRT = ROOT / "infra" / "certs" / "russian-trusted-root-ca.crt"
logger = logging.getLogger("run_sandbox_contour")


async def reconnecting_quotes_stream(
    md: TInvestMarketData,
    instrument_uids: Sequence[str],
    *,
    stop_event: asyncio.Event,
    reconnect_delay_s: float = 3.0,
) -> AsyncIterator[QuoteEvent]:
    """Re-subscribe MarketDataStream quotes on RPC deadline, error or clean close until stop_event.

    gRPC stream ``timeout`` bounds total RPC lifetime, so a long-running stream is periodically closed
    by deadline or by the broker. Reconnecting here (like order/trades stream loops) prevents transient
    quote stream closures from failing merge_event_streams and stopping PaperDaemon's ingest worker.
    """
    if reconnect_delay_s <= 0:
        raise ValueError("reconnect_delay_s must be > 0")
    uids = list(instrument_uids)
    if not uids:
        raise ValueError("instrument_uids must be non-empty")

    while not stop_event.is_set():
        reason = "stream_closed"
        try:
            async for quote in md.stream_quotes(uids):
                if stop_event.is_set():
                    return
                yield quote
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reason = type(exc).__name__
            logger.warning(
                "market data quote stream interrupted (%s); reconnecting in %.1fs",
                reason,
                reconnect_delay_s,
            )
        if stop_event.is_set():
            return
        with suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=reconnect_delay_s)


def install_graceful_stop_signal_handlers(
    stop_event: asyncio.Event, loop: asyncio.AbstractEventLoop | None = None
) -> None:
    """Route SIGINT/SIGTERM into stop_event so PaperDaemon finishes via stop_event and prints summary JSON.

    Without this, KeyboardInterrupt aborts asyncio.run and main() returns 0 in `except KeyboardInterrupt`
    before printing the summary, while docker stop waits out its full timeout.
    """
    target_loop = loop if loop is not None else asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError, RuntimeError):
            target_loop.add_signal_handler(sig, stop_event.set)


def _csv_ints(raw: str) -> frozenset[int]:
    return frozenset(int(p.strip()) for p in raw.split(",") if p.strip())


def _parse_recips(raw_items: list[str]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for item in raw_items:
        for piece in item.split(","):
            p = piece.strip()
            if not p:
                continue
            u_raw, c_raw = p.split(":", 1)
            out.append((int(u_raw.strip()), int(c_raw.strip())))
    return out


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


async def _run_sandbox_daemon(
    args: argparse.Namespace,
    *,
    engine: Engine,
    sb_token: str,
    tg_token: str | None,
    tg_allowed_users: frozenset[int],
    tg_allowed_chats: frozenset[int],
    recipients: list[tuple[int, int]],
    alert_tg_token: str | None = None,
    alert_chat_ids: frozenset[int] = frozenset(),
) -> dict[str, Any]:
    clock = SystemClock()
    nuc_extra = [pinned_root_certificate_pem(NUC_CRT.read_bytes())] if NUC_CRT.is_file() else []
    transport = GrpcAioTransport(
        args.endpoint,
        SecretStr(sb_token),
        root_certificates=default_grpc_root_certificates(extra_pinned_root_pem=nuc_extra),
    )
    bot_client: TelegramBotApiClient | None = None
    alert_bot_client: TelegramBotApiClient | None = None
    try:
        accounts = await transport.unary(
            service=SANDBOX_SERVICE,
            method="GetSandboxAccounts",
            request=users_pb2.GetAccountsRequest(),
            response_type=users_pb2.GetAccountsResponse,
            timeout_s=15.0,
        )
        sb_ids = [str(a.id) for a in accounts.accounts if a.id]
        account_id = (args.account_id or "").strip()
        if not account_id:
            if len(sb_ids) != 1:
                raise RuntimeError(
                    f"Expected exactly 1 sandbox account or explicit --account-id, got {len(sb_ids)}"
                )
            account_id = sb_ids[0]
        elif account_id not in sb_ids:
            raise RuntimeError("account_id is not an account of this SANDBOX token")

        share_resp = await transport.unary(
            service="tinkoff.public.invest.api.contract.v1.InstrumentsService",
            method="Shares",
            request=instruments_pb2.InstrumentsRequest(
                instrument_status=common_pb2.INSTRUMENT_STATUS_BASE
            ),
            response_type=instruments_pb2.SharesResponse,
            timeout_s=20.0,
        )
        lot_sizes: dict[str, int] = {}
        by_key: dict[tuple[str, str], Any] = {}
        for s in share_resp.instruments:
            if s.uid and int(s.lot) >= 1:
                lot_sizes[str(s.uid)] = int(s.lot)
            by_key[(str(s.ticker), str(s.class_code))] = s

        clean_tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
        risk_specs: dict[str, InstrumentRiskSpec] = {}
        tick_by_uid: dict[str, Decimal] = {}
        candle_specs: list[CandleInstrumentSpec] = []
        interval_val, bar_seconds = interval_for_timeframe(args.timeframe)
        now0 = datetime.now(UTC)

        with engine.begin() as conn:
            for t in clean_tickers:
                s = by_key.get((t, args.class_code))
                if s is None or not s.uid:
                    raise RuntimeError(f"Share {t}/{args.class_code} not found in Shares")
                row = conn.execute(
                    text(
                        "SELECT instrument_uid FROM instruments WHERE ticker=:t AND class_code=:cc"
                    ),
                    {"t": t, "cc": args.class_code},
                ).first()
                uid = str(row[0]) if row is not None else str(s.uid)
                if row is None:
                    conn.execute(
                        text(
                            "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector)"
                            " VALUES (:u, :t, :cc, 'EQUITY', :sec) ON CONFLICT (instrument_uid) DO NOTHING"
                        ),
                        {
                            "u": uid,
                            "t": t,
                            "cc": args.class_code,
                            "sec": str(s.sector) if s.sector else "unknown",
                        },
                    )
                ls = int(s.lot)
                tick = quotation_to_decimal(s.min_price_increment)
                risk_specs[uid] = InstrumentRiskSpec(
                    instrument_uid=uid,
                    sector=str(s.sector) if s.sector else "unknown",
                    asset_type=AssetType.EQUITY,
                    lot_size=ls,
                    tick=tick,
                    limit_up=None,
                    limit_down=None,
                    short_allowed=False,
                )
                tick_by_uid[uid] = tick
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
                            ") VALUES (:u, :vf, NULL, :ls, :tick, 'RUB', FALSE, 'tinvest-sandbox-live', :av)"
                        ),
                        {"u": uid, "vf": now0, "ls": ls, "tick": tick, "av": now0},
                    )
                candle_specs.append(
                    CandleInstrumentSpec(
                        instrument_uid=uid,
                        ticker=t,
                        class_code=args.class_code,
                        lot_size=ls,
                        timeframe=args.timeframe,
                        interval=interval_val,
                        bar_seconds=bar_seconds,
                    )
                )

        broker = TInvestSandboxBrokerClient(
            transport, lot_sizes=lot_sizes, positions_timeout_s=10.0, orders_timeout_s=10.0
        )
        opening_sync: dict[str, Any] = {"requested": bool(args.sync_opening_cash)}
        if args.sync_opening_cash:
            opening_sync = await ensure_opening_cash_from_broker(
                engine, broker, account_id=account_id, clock=clock
            )

        limits = load_risk_limits(ROOT / "config" / "risk_limits.yaml")
        rec_runner = PeriodicReconcileRunner(
            engine,
            broker=broker,
            account_id=account_id,
            limits=limits,
            clock=clock,
            interval_seconds=args.reconcile_interval_seconds,
        )

        wal = PostgresWalStore(engine, limits=limits, clock=clock)
        ledger_store = PostgresLedgerStore(engine)
        ingestor = PostgresOrderStreamIngestor(
            engine,
            wal_store=wal,
            ledger_store=ledger_store,
            settlement_date_for=t_plus_1_settlement_date,
            clock=clock,
        )
        exec_adapter = TInvestSandboxExecutionAdapter(
            transport,
            wal_guard=make_broker_wal_guard(
                engine, lot_sizes=lot_sizes, commission_rate=args.commission_rate
            ),
            tick_for=lambda u: tick_by_uid.get(u, Decimal("0.01")),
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
            l2_identity=None,
        )

        recovery_summary: dict[str, Any] = {"skipped": bool(args.skip_order_recovery)}
        if not args.skip_order_recovery:
            recovery = TInvestOrderRecovery(
                engine,
                transport,
                ingestor,
                wal,
                clock=clock,
                timeout_s=10.0,
                not_found_grace_seconds=args.recovery_grace_seconds,
                grace_poll_interval_seconds=5.0,
                max_grace_polls=args.recovery_max_grace_polls,
                executor=exec_adapter,
                ems=ems,
            )
            rec_report = await recovery.recover_non_terminal(
                account_id,
                cancel_open_orders=bool(args.cancel_orphaned_open_orders),
            )
            recovery_summary = rec_report.model_dump(mode="json")
            recovery_summary["all_resolved"] = rec_report.all_resolved
            recovery_summary["ready_for_new_orders"] = rec_report.ready_for_new_orders
            if not rec_report.ready_for_new_orders:
                raise RuntimeError(
                    "Order recovery left unresolved SUBMISSION_UNKNOWN/SENT orders "
                    f"(unresolved={len(rec_report.unresolved_order_uuids)}, "
                    f"errors={len(rec_report.errors)}) — refusing to start signal loop"
                )

        pre_rec = await rec_runner.reconcile_once()
        if not pre_rec.is_clean:
            raise RuntimeError(
                f"Pre-start reconcile is NOT clean ({len(pre_rec.findings)} findings) — refusing to start"
            )

        b_cash = await broker.fetch_cash(account_id)
        nav = (
            b_cash.liquid_portfolio_rub
            if b_cash.liquid_portfolio_rub > 0
            else b_cash.total_cash_rub
        )
        if nav <= 0:
            nav = Decimal("1000000")

        tg_cfg: TelegramL2Config | None = None
        tg_service = None
        if tg_token is not None:
            tg_cfg = TelegramL2Config(
                allowed_user_ids=tg_allowed_users,
                allowed_chat_ids=tg_allowed_chats,
                bot_token=SecretStr(tg_token),
            )
            bot_client = TelegramBotApiClient(tg_cfg)
            tg_service = build_telegram_l2_service_for_ems(
                engine, tg_cfg, ems, account_id=account_id
            )

        svc = StrategyEngineService(
            engine,
            account_id=account_id,
            instruments=risk_specs,
            limits=limits,
            start_time=now0,
            initial_nav_rub=nav,
            code_version="sandbox-contour-v1",
            service_id="sandbox-contour-engine",
            autonomy=AutonomyLevel(args.autonomy),
            timeframe=args.timeframe,
        )

        os_stats = StreamLoopStats()
        ts_stats = StreamLoopStats()

        async def order_loop(stop: asyncio.Event) -> None:
            await run_order_state_stream_loop(
                transport,
                ingestor,
                account_id=account_id,
                stop_event=stop,
                stats=os_stats,
                reconnect_delay_s=3.0,
                stream_timeout_s=1800.0,
            )

        async def trades_loop(stop: asyncio.Event) -> None:
            await run_trades_stream_loop(
                transport,
                ingestor,
                account_id=account_id,
                stop_event=stop,
                stats=ts_stats,
                reconnect_delay_s=3.0,
                stream_timeout_s=1800.0,
            )

        risk_alert_loop: TelegramRiskAlertLoop | None = None
        if alert_tg_token is not None:
            alert_bot_client = TelegramBotApiClient(bot_token=SecretStr(alert_tg_token))
            risk_alert_loop = TelegramRiskAlertLoop(
                engine,
                config=TelegramRiskAlertConfig(
                    chat_ids=alert_chat_ids,
                    max_attempts=args.alert_max_attempts,
                    poll_interval_seconds=args.alert_poll_seconds,
                ),
                bot_client=alert_bot_client,
                clock=clock,
            )
            extra_loops = (
                [order_loop, trades_loop, risk_alert_loop.run]
                if risk_alert_loop is not None
                else [order_loop, trades_loop]
            )
        else:
            extra_loops = [order_loop, trades_loop]

        daemon = PaperDaemon(
            svc,
            health_interval_seconds=args.health_interval_seconds,
            reconcile_runner=rec_runner,
            quote_matcher=None,
            telegram_service=tg_service,
            telegram_client=bot_client,
            telegram_account_id=account_id,
            l2_card_recipients=recipients if tg_service is not None else None,
            run_for_seconds=args.run_seconds,
            extra_loops=extra_loops,
        )

        candle_poller = TInvestClosedCandlesPoller(
            transport,
            candle_specs,
            poll_interval_seconds=args.candle_poll_seconds,
            history_window_minutes=args.history_window_minutes,
            clock=clock,
        )
        src_stop = asyncio.Event()
        install_graceful_stop_signal_handlers(src_stop)
        bars_stream = candle_poller.stream(src_stop)
        if args.quote_source == "stream":
            md = TInvestMarketData(
                transport,
                stream_transport=transport,
                clock=clock,
                session_resolver=session_profile_at_msk,
                timeout_s=5.0,
                stream_timeout_s=args.quote_stream_timeout_seconds,
            )
            quotes_stream = reconnecting_quotes_stream(
                md,
                list(risk_specs.keys()),
                stop_event=src_stop,
                reconnect_delay_s=args.quote_stream_reconnect_seconds,
            )
        else:
            md_u = TInvestMarketData(
                transport,
                clock=clock,
                session_resolver=session_profile_at_msk,
                timeout_s=5.0,
            )
            quotes_stream = unary_quotes_stream(
                md_u,
                [(s.instrument_uid, s.class_code) for s in candle_specs],
                stop_event=src_stop,
                poll_interval_seconds=args.quote_poll_seconds,
            )
        merged = merge_event_streams([bars_stream, quotes_stream], stop_event=src_stop)
        try:
            res = await daemon.run(merged, src_stop)
        finally:
            src_stop.set()

        summary = res.model_dump(mode="json")
        summary["account_id"] = account_id
        summary["broker_mode"] = "TINVEST_SANDBOX"
        summary["opening_cash_sync"] = opening_sync
        summary["pre_start_reconcile_clean"] = pre_rec.is_clean
        summary["order_recovery"] = recovery_summary
        summary["reconcile_stats"] = rec_runner.stats.model_dump(mode="json")
        summary["order_state_stream"] = os_stats.__dict__
        summary["trades_stream"] = ts_stats.__dict__
        summary["ingestor_stats"] = ingestor.stats
        summary["candles_poller"] = {
            "polls_total": candle_poller.polls_total,
            "errors_total": candle_poller.errors_total,
            "emitted_total": candle_poller.emitted_total,
        }
        summary["telegram_risk_alerts"] = (
            {
                "enabled": True,
                "chat_count": len(alert_chat_ids),
                **risk_alert_loop.stats.__dict__,
            }
            if risk_alert_loop is not None
            else {"enabled": False}
        )
        return summary
    finally:
        if alert_bot_client is not None:
            await alert_bot_client.aclose()
        if bot_client is not None:
            await bot_client.aclose()
        await transport.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Continuous live T-Invest Sandbox contour daemon")
    p.add_argument("--account-id", default=None)
    p.add_argument("--tickers", default="SBER")
    p.add_argument("--class-code", default="TQBR")
    p.add_argument("--timeframe", choices=["1m", "5m", "1h", "1d"], default="1m")
    p.add_argument("--candle-poll-seconds", type=float, default=5.0)
    p.add_argument("--history-window-minutes", type=int, default=240)
    p.add_argument("--quote-source", choices=["unary-poll", "stream"], default="unary-poll")
    p.add_argument("--quote-poll-seconds", type=float, default=1.0)
    p.add_argument("--quote-stream-timeout-seconds", type=float, default=1800.0)
    p.add_argument("--quote-stream-reconnect-seconds", type=float, default=3.0)
    p.add_argument("--reconcile-interval-seconds", type=float, default=60.0)
    p.add_argument("--health-interval-seconds", type=float, default=3.0)
    p.add_argument("--commission-rate", type=Decimal, default=Decimal("0.0005"))
    p.add_argument("--autonomy", choices=["L1", "L2"], default="L2")
    p.add_argument("--sync-opening-cash", action="store_true")
    p.add_argument("--run-seconds", type=float, default=None)
    p.add_argument("--enable-telegram", action="store_true")
    p.add_argument("--telegram-token-env", default="TELEGRAM_BOT_TOKEN")
    p.add_argument("--sandbox-token-env", default="TINVEST_SANDBOX_TOKEN")
    p.add_argument("--l2-recipient", action="append", default=None)
    p.add_argument("--skip-order-recovery", action="store_true")
    p.add_argument("--cancel-orphaned-open-orders", action="store_true")
    p.add_argument("--recovery-grace-seconds", type=float, default=30.0)
    p.add_argument("--recovery-max-grace-polls", type=int, default=14)
    p.add_argument("--enable-telegram-alerts", action="store_true")
    p.add_argument("--alert-max-attempts", type=int, default=8)
    p.add_argument("--alert-poll-seconds", type=float, default=3.0)
    p.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    p.add_argument("--database-url-env", default="DATABASE_URL")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    trading_env_raw = (
        os.environ.get("TRADING_ENV", "").strip()
        or read_env_or_dotenv("TRADING_ENV", dotenv_path=ROOT / ".env")
        or "sandbox"
    ).lower()
    if trading_env_raw == "live" or args.endpoint not in SANDBOX_GRPC_ENDPOINTS:
        print("Отказ: live / prod endpoint запрещён для sandbox контура.", file=sys.stderr)
        return 2
    if (
        args.candle_poll_seconds <= 0
        or args.quote_poll_seconds <= 0
        or args.quote_stream_timeout_seconds <= 0
        or args.quote_stream_reconnect_seconds <= 0
        or args.reconcile_interval_seconds < 10
    ):
        print(
            "Интервалы опроса и таймауты стрима должны быть > 0, а --reconcile-interval-seconds >= 10.",
            file=sys.stderr,
        )
        return 2
    if args.commission_rate < 0:
        print("--commission-rate должен быть >= 0.", file=sys.stderr)
        return 2

    sb_token = read_env_or_dotenv(args.sandbox_token_env, dotenv_path=ROOT / ".env")
    if not sb_token:
        print(f"Токен {args.sandbox_token_env} не найден в env или .env.", file=sys.stderr)
        return 2
    prod_in_env = bool(
        read_env_or_dotenv("TINVEST_TOKEN", dotenv_path=ROOT / ".env")
        or os.environ.get("TINVEST_TOKEN", "").strip()
    )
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

    tg_token: str | None = None
    allowed_users: frozenset[int] = frozenset()
    allowed_chats: frozenset[int] = frozenset()
    recipients: list[tuple[int, int]] = []
    if args.enable_telegram:
        tg_token = read_env_or_dotenv(args.telegram_token_env, dotenv_path=ROOT / ".env")
        if not tg_token:
            print(
                f"--enable-telegram задан, но токен {args.telegram_token_env} пуст в env/.env.",
                file=sys.stderr,
            )
            return 2
        try:
            allowed_users = _csv_ints(
                read_env_or_dotenv("TELEGRAM_L2_ALLOWED_USER_IDS", dotenv_path=ROOT / ".env")
            )
            allowed_chats = _csv_ints(
                read_env_or_dotenv("TELEGRAM_L2_ALLOWED_CHAT_IDS", dotenv_path=ROOT / ".env")
            )
            TelegramL2Config(
                allowed_user_ids=allowed_users,
                allowed_chat_ids=allowed_chats,
                bot_token=SecretStr(tg_token),
            )
            raw_r = args.l2_recipient or []
            recipients = _parse_recips(raw_r)
            if not recipients:
                if len(allowed_users) == 1 and len(allowed_chats) == 1:
                    recipients = [(next(iter(allowed_users)), next(iter(allowed_chats)))]
                else:
                    print("Задайте --l2-recipient user_id:chat_id явно.", file=sys.stderr)
                    return 2
        except (ValueError, ValidationError):
            print("Некорректный Telegram whitelist / --l2-recipient.", file=sys.stderr)
            return 2
        for u, c in recipients:
            if u not in allowed_users or c not in allowed_chats:
                print("Пара --l2-recipient не входит в whitelist.", file=sys.stderr)
                return 2

    alert_tg_token: str | None = None
    alert_chat_ids: frozenset[int] = frozenset()
    if args.recovery_grace_seconds < 0 or args.recovery_max_grace_polls < 0:
        print("Параметры grace recovery должны быть >= 0.", file=sys.stderr)
        return 2
    if args.alert_max_attempts < 1 or args.alert_poll_seconds <= 0:
        print("--alert-max-attempts >= 1 и --alert-poll-seconds > 0 обязательны.", file=sys.stderr)
        return 2
    if args.enable_telegram_alerts:
        alert_tg_token = read_env_or_dotenv(args.telegram_token_env, dotenv_path=ROOT / ".env")
        if not alert_tg_token:
            print(
                f"--enable-telegram-alerts задан, но токен {args.telegram_token_env} пуст в env/.env.",
                file=sys.stderr,
            )
            return 2
        try:
            alert_chat_ids = _csv_ints(
                read_env_or_dotenv("TELEGRAM_L2_ALLOWED_CHAT_IDS", dotenv_path=ROOT / ".env")
            )
            TelegramRiskAlertConfig(chat_ids=alert_chat_ids)
        except (ValueError, ValidationError):
            print(
                "Whitelist TELEGRAM_L2_ALLOWED_CHAT_IDS пуст или некорректен для алертов.",
                file=sys.stderr,
            )
            return 2

    dsn = _resolve_dsn(args.database_url_env)
    if not dsn:
        print("DATABASE_URL не задан (env или .env).", file=sys.stderr)
        return 2
    engine = create_engine(dsn, pool_pre_ping=True, hide_parameters=True)
    try:
        with engine.connect() as conn:
            rev: Any = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        if str(rev) != EXPECTED_REVISION:
            print(
                f"DB schema {rev} != {EXPECTED_REVISION}; примените alembic upgrade head.",
                file=sys.stderr,
            )
            return 3
        summary = asyncio.run(
            _run_sandbox_daemon(
                args,
                engine=engine,
                sb_token=sb_token,
                tg_token=tg_token,
                tg_allowed_users=allowed_users,
                tg_allowed_chats=allowed_chats,
                recipients=recipients,
                alert_tg_token=alert_tg_token,
                alert_chat_ids=alert_chat_ids,
            )
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
        return 0 if not summary["failed_tasks"] else 4
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        safe = str(exc).replace(sb_token, "***")[:500]
        if tg_token:
            safe = safe.replace(tg_token, "***")
        if alert_tg_token:
            safe = safe.replace(alert_tg_token, "***")
        print(f"Ошибка sandbox-контура ({type(exc).__name__}): {safe}", file=sys.stderr)
        return 3
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
