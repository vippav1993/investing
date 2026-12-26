"""Unified long-running paper contour daemon CLI (one process, one EmsController).

Usage:
  python scripts/run_strategy_daemon.py --account-id ACC-PAPER-LIVE-1 --run-seconds 120
  python scripts/run_strategy_daemon.py --account-id ACC-PAPER-LIVE-1 --enable-telegram \
      --l2-recipient 123456789:123456789

Safety and honesty boundaries:
- Refuses TRADING_ENV=live AND TRADING_ENV=sandbox in this CLI: order execution here is local
  DbPaperExecutor (DbPaperExecutor fills paper orders from quotes), never broker sandbox/live RPCs.
  Running live/sandbox labels over local paper fills would misrepresent provenance.
- StrategyEngineService produces signals/risk_decisions/outbox only (never calls EMS/broker).
- EMS is reachable ONLY via TelegramL2Service -> EmsOrderSubmitter (DB order bundle resolver +
  per-callback presser identity) or direct explicit service calls. Base EmsController is built with
  l2_identity=None so direct L2 submit without EmsOrderSubmitter raises L2_APPROVAL_REQUIRED.
- Initial opening cash deposit is recorded once per account_id with deterministic entry_id (safe
  on restart) as settled opening cash; trade settlements use T+1 settlement_date_for.
- Periodic broker reconcile runs only when a real BrokerPort is supplied to PaperDaemon (in-process
  API); this CLI never reconciles position_ledger against itself to fake a green dashboard.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import date, datetime, timedelta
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

from moex_agent.core.determinism import deterministic_uuid  # noqa: E402
from moex_agent.core.enums import (  # noqa: E402
    AutonomyLevel,
    CashEntryType,
    SessionProfileName,
    TradingEnv,
)
from moex_agent.core.messages import BarEvent, CashLedgerEntry, QuoteEvent  # noqa: E402
from moex_agent.core.time import MSK, SystemClock, ensure_utc  # noqa: E402
from moex_agent.execution.approvals_db import EngineL2ApprovalConsumer  # noqa: E402
from moex_agent.execution.ems import EmsController  # noqa: E402
from moex_agent.execution.ledger_store import (  # noqa: E402
    PostgresLedgerStore,
    deterministic_cash_entry_id,
)
from moex_agent.execution.matching import MatchingInstrumentContext  # noqa: E402
from moex_agent.execution.paper_db import DbPaperExecutor  # noqa: E402
from moex_agent.execution.wal_store import PostgresWalStore  # noqa: E402
from moex_agent.risk.kernel import InstrumentRiskSpec  # noqa: E402
from moex_agent.risk.limits import load_risk_limits  # noqa: E402
from moex_agent.runtime.paper_daemon import PaperDaemon, PaperQuoteMatcher  # noqa: E402
from moex_agent.runtime.strategy_service import StrategyEngineService  # noqa: E402
from moex_agent.runtime.telegram_l2 import (  # noqa: E402
    TelegramBotApiClient,
    TelegramL2Config,
    build_telegram_l2_service_for_ems,
    read_env_or_dotenv,
)

EXPECTED_REVISION = "0001_phase0_schema"


def _t_plus_1_settlement_date(at: datetime) -> date:
    day = ensure_utc(at).astimezone(MSK).date() + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def resolve_database_url(args: argparse.Namespace) -> URL | str | None:
    env_name: str = args.database_url_env
    explicit = os.environ.get(env_name, "").strip()
    if explicit:
        return explicit
    dotenv = ROOT / ".env"
    from_env_file = read_env_or_dotenv(env_name, dotenv_path=dotenv)
    if from_env_file:
        return from_env_file
    user = read_env_or_dotenv("POSTGRES_USER", dotenv_path=dotenv) or "moex_owner"
    password = read_env_or_dotenv("POSTGRES_PASSWORD", dotenv_path=dotenv)
    dbname = read_env_or_dotenv("POSTGRES_DB", dotenv_path=dotenv) or "moex"
    host = read_env_or_dotenv("POSTGRES_HOST", dotenv_path=dotenv) or "127.0.0.1"
    port_raw = read_env_or_dotenv("DB_PORT", dotenv_path=dotenv) or "5432"
    try:
        port = int(port_raw)
    except ValueError:
        return None
    return URL.create(
        drivername="postgresql+psycopg",
        username=user,
        password=password or None,
        host=host,
        port=port,
        database=dbname,
    )


def parse_csv_ints(raw: str) -> frozenset[int]:
    items = [part.strip() for part in raw.split(",") if part.strip()]
    out: list[int] = []
    for item in items:
        out.append(int(item))
    return frozenset(out)


def parse_recipients(raw_items: list[str]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for item in raw_items:
        for piece in item.split(","):
            p = piece.strip()
            if not p:
                continue
            if ":" not in p:
                raise ValueError(f"recipient must be user_id:chat_id, got {p!r}")
            u_raw, c_raw = p.split(":", 1)
            out.append((int(u_raw.strip()), int(c_raw.strip())))
    return out


async def synthetic_live_stream(
    *,
    instrument_uid: str,
    ticker: str,
    class_code: str,
    timeframe: str,
    tick: Decimal,
    clock: SystemClock,
    interval_seconds: float,
    stop_event: asyncio.Event,
) -> AsyncIterator[BarEvent | QuoteEvent]:
    price = Decimal("100")
    pattern = [
        Decimal("0.6"),
        Decimal("0.5"),
        Decimal("0.4"),
        Decimal("-0.3"),
        Decimal("-0.4"),
        Decimal("-0.5"),
        Decimal("0.2"),
        Decimal("0.3"),
    ]
    i = 0
    while not stop_event.is_set():
        delta = pattern[i % len(pattern)]
        open_p = price
        price = max(Decimal("1"), price + delta)
        close = price
        high = max(open_p, close) + Decimal("0.3")
        low = min(open_p, close) - Decimal("0.3")
        now = clock.now()
        end_ts = now - timedelta(seconds=1)
        start_ts = end_ts - timedelta(minutes=1)
        av_ts = now - timedelta(milliseconds=200)
        half_spread = max(tick / Decimal("2"), Decimal("0.01"))
        mono_ns = clock.monotonic_ns()
        bar = BarEvent(
            instrument_uid=instrument_uid,
            ticker=ticker,
            class_code=class_code,
            timeframe=timeframe,
            start_ts=start_ts,
            end_ts=end_ts,
            available_ts=av_ts,
            open=open_p,
            high=high,
            low=low,
            close=close,
            volume_lots=100_000,
            is_stale=False,
            trace_id=f"syn-live-bar-{i:012d}",
            recv_ts=av_ts,
            mono_ns=max(0, mono_ns - 200_000_000),
            stream_id="synthetic-live-daemon-bars",
            ingest_seq=i * 2 + 1,
        )
        quote = QuoteEvent(
            instrument_uid=instrument_uid,
            ticker=ticker,
            class_code=class_code,
            bid_price=close - half_spread,
            ask_price=close + half_spread,
            bid_lots=10_000,
            ask_lots=10_000,
            last_price=close,
            trading_status="SECURITY_TRADING_STATUS_NORMAL_TRADING",
            session_profile=SessionProfileName.MAIN,
            orderbook_consistent=True,
            recv_ts=now,
            mono_ns=mono_ns,
            stream_id="synthetic-live-daemon-quotes",
            trace_id=f"syn-live-quote-{i:012d}",
            ingest_seq=i * 2 + 2,
        )
        i += 1
        yield bar
        yield quote
        with suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)


async def postgres_bars_stream(
    events: list[BarEvent | QuoteEvent],
    *,
    events_per_second: float,
    stop_event: asyncio.Event,
) -> AsyncIterator[BarEvent | QuoteEvent]:
    delay = 1.0 / max(0.1, events_per_second)
    for ev in events:
        if stop_event.is_set():
            break
        yield ev
        with suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=delay)


async def run_daemon_async(
    args: argparse.Namespace,
    *,
    engine: Engine,
    tg_config: TelegramL2Config | None,
    recipients: list[tuple[int, int]],
) -> dict[str, Any]:
    limits = load_risk_limits(ROOT / "config" / "risk_limits.yaml")
    clock = SystemClock()
    account_id: str = args.account_id

    uid: str | None = args.instrument_uid
    sector = args.sector or "unknown"
    lot_size = int(args.lot_size)
    tick = Decimal(str(args.tick))
    with engine.begin() as conn:
        row = conn.execute(
            text(
                "SELECT instrument_uid, sector FROM instruments"
                " WHERE ticker = :t AND class_code = :cc"
            ),
            {"t": args.ticker, "cc": args.class_code},
        ).first()
        if row is not None:
            if uid is None:
                uid = str(row[0])
            if args.sector is None and row[1] is not None:
                sector = str(row[1])
        effective_uid = uid or f"uid-{args.ticker.lower()}-paper-daemon"
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector)"
                " VALUES (:uid, :t, :cc, 'EQUITY', :sec) ON CONFLICT (instrument_uid) DO NOTHING"
            ),
            {
                "uid": effective_uid,
                "t": args.ticker,
                "cc": args.class_code,
                "sec": sector,
            },
        )
        p_row = conn.execute(
            text(
                "SELECT lot_size, min_price_increment FROM instrument_params_history"
                " WHERE instrument_uid = :uid ORDER BY valid_from DESC LIMIT 1"
            ),
            {"uid": effective_uid},
        ).first()
        if p_row is not None:
            lot_size = int(p_row[0])
            tick = Decimal(str(p_row[1]))
    uid = effective_uid

    risk_spec = InstrumentRiskSpec(
        instrument_uid=uid,
        sector=sector,
        lot_size=lot_size,
        tick=tick,
        limit_up=None,
        limit_down=None,
    )
    matching_ctx = MatchingInstrumentContext(
        instrument_uid=uid,
        lot_size=lot_size,
        tick=tick,
        adv_shares=Decimal("100000000"),
        sigma_day_bps=Decimal("100"),
    )

    now = clock.now()
    ledger_store = PostgresLedgerStore(engine)
    deposit = CashLedgerEntry(
        entry_id=deterministic_cash_entry_id(f"daemon-initial-deposit:{account_id}"),
        trace_id=deterministic_uuid("ledger", f"daemon-deposit-trace:{account_id}").hex,
        account_id=account_id,
        entry_type=CashEntryType.CASH_DEPOSIT,
        amount_rub=Decimal(str(args.initial_cash)),
        settlement_date=now.astimezone(MSK).date(),
        effective_ts=now,
        note="daemon opening settled cash deposit (idempotent per account_id)",
    )
    await ledger_store.record_cash_entry(deposit)

    wal = PostgresWalStore(engine, limits=limits, clock=clock)
    paper_exec = DbPaperExecutor(clock=clock)
    ems = EmsController(
        executor=paper_exec,
        wal_store=wal,
        approval_consumer=EngineL2ApprovalConsumer(engine),
        clock=clock,
        l2_identity=None,
    )
    quote_matcher = PaperQuoteMatcher(
        executor=paper_exec,
        wal_store=wal,
        ledger_store=ledger_store,
        limits=limits,
        matching_contexts={uid: matching_ctx},
        lot_sizes={uid: lot_size},
        clock=clock,
        settlement_date_for=_t_plus_1_settlement_date,
    )

    svc = StrategyEngineService(
        engine,
        account_id=account_id,
        instruments={uid: risk_spec},
        limits=limits,
        start_time=now,
        initial_nav_rub=Decimal(str(args.initial_cash)),
        code_version=args.code_version,
        service_id="strategy-daemon-paper",
        autonomy=AutonomyLevel(args.autonomy),
        timeframe=args.timeframe,
    )

    bot_client: TelegramBotApiClient | None = None
    tg_service = None
    if tg_config is not None:
        bot_client = TelegramBotApiClient(tg_config)
        tg_service = build_telegram_l2_service_for_ems(
            engine, tg_config, ems, account_id=account_id
        )

    daemon = PaperDaemon(
        svc,
        health_interval_seconds=args.health_interval_seconds,
        reconcile_runner=None,
        quote_matcher=quote_matcher,
        telegram_service=tg_service,
        telegram_client=bot_client,
        telegram_account_id=account_id,
        l2_card_recipients=recipients if tg_service is not None else None,
        run_for_seconds=args.run_seconds,
    )
    ext_stop = asyncio.Event()
    try:
        if args.source == "synthetic-live":
            source = synthetic_live_stream(
                instrument_uid=uid,
                ticker=args.ticker,
                class_code=args.class_code,
                timeframe=args.timeframe,
                tick=tick,
                clock=clock,
                interval_seconds=args.quote_interval_ms / 1000.0,
                stop_event=ext_stop,
            )
        else:
            from importlib import import_module

            load_postgres_bars_stream = import_module(
                "scripts.run_paper_replay"
            ).load_postgres_bars_stream
            _spec, events = load_postgres_bars_stream(
                engine,
                ticker=args.ticker,
                class_code=args.class_code,
                timeframe=args.timeframe,
                instrument_uid=uid,
            )
            source = postgres_bars_stream(
                events,
                events_per_second=args.source_events_per_second,
                stop_event=ext_stop,
            )
        result = await daemon.run(source, ext_stop)
        out = result.model_dump(mode="json")
        out["paper_fills_persisted"] = quote_matcher.fills_persisted_total
        out["paper_expired_orders"] = quote_matcher.expired_orders_total
        out["l2_dispatch"] = (
            {
                "cards_sent": daemon.l2_dispatch_stats.cards_sent,
                "cards_send_failed": daemon.l2_dispatch_stats.cards_send_failed,
                "skipped_not_executable": daemon.l2_dispatch_stats.skipped_not_executable,
                "skipped_expired": daemon.l2_dispatch_stats.skipped_expired,
                "skipped_duplicate": daemon.l2_dispatch_stats.skipped_duplicate,
            }
            if daemon.l2_dispatch_stats is not None
            else None
        )
        out["reconcile_note"] = (
            "BrokerPort для независимой сверки в CLI не подключён — last_reconcile_clean_at не "
            "выставляется искусственно. Подключение реального брокера идёт через PaperDaemon API."
        )
        return out
    finally:
        ext_stop.set()
        if bot_client is not None:
            await bot_client.aclose()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="MOEX-Agent unified paper contour daemon")
    p.add_argument("--account-id", required=True)
    p.add_argument(
        "--source", choices=["synthetic-live", "postgres-bars"], default="synthetic-live"
    )
    p.add_argument("--ticker", default="SBER")
    p.add_argument("--class-code", default="TQBR")
    p.add_argument("--instrument-uid", default=None)
    p.add_argument("--sector", default=None)
    p.add_argument("--lot-size", type=int, default=10)
    p.add_argument("--tick", type=Decimal, default=Decimal("0.01"))
    p.add_argument("--timeframe", default="1m")
    p.add_argument("--initial-cash", type=Decimal, default=Decimal("1000000"))
    p.add_argument("--code-version", default="paper-daemon-v1")
    p.add_argument("--autonomy", choices=["L1", "L2"], default="L2")
    p.add_argument("--run-seconds", type=float, default=None)
    p.add_argument("--quote-interval-ms", type=int, default=500)
    p.add_argument("--source-events-per-second", type=float, default=5.0)
    p.add_argument("--health-interval-seconds", type=float, default=5.0)
    p.add_argument("--database-url-env", default="DATABASE_URL")
    p.add_argument("--enable-telegram", action="store_true")
    p.add_argument("--telegram-token-env", default="TELEGRAM_BOT_TOKEN")
    p.add_argument("--telegram-api-base-url", default="https://api.telegram.org")
    p.add_argument(
        "--l2-recipient",
        action="append",
        default=None,
        help="Explicit user_id:chat_id recipient for L2 cards (repeatable or comma-separated)",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    raw_env = os.environ.get("TRADING_ENV", "").strip().lower()
    file_env = read_env_or_dotenv("TRADING_ENV", dotenv_path=ROOT / ".env").lower()
    trading_env = (raw_env or file_env or TradingEnv.PAPER.value).lower()
    if trading_env == "live":
        print(
            "Refused: TRADING_ENV=live запрещён для scripts/run_strategy_daemon.py.",
            file=sys.stderr,
        )
        return 2
    if trading_env != "paper":
        print(
            f"Refused: этот CLI использует локальный DbPaperExecutor и поддерживает только "
            f"TRADING_ENV=paper (получено {trading_env!r}). Живой sandbox Т-Инвест требует отдельного "
            f"брокерского адаптера, чтобы paper-исполнение не выдавалось за брокерское.",
            file=sys.stderr,
        )
        return 2
    if len(args.code_version.strip()) < 7:
        print("--code-version должен содержать не менее 7 символов.", file=sys.stderr)
        return 2
    if args.initial_cash <= 0 or args.lot_size <= 0 or args.tick <= 0:
        print("--initial-cash, --lot-size и --tick должны быть > 0.", file=sys.stderr)
        return 2
    if args.quote_interval_ms < 20:
        print("--quote-interval-ms должен быть >= 20 мс.", file=sys.stderr)
        return 2

    tg_config: TelegramL2Config | None = None
    recipients: list[tuple[int, int]] = []
    if args.enable_telegram:
        token = read_env_or_dotenv(args.telegram_token_env, dotenv_path=ROOT / ".env")
        if not token:
            print(
                f"Включён --enable-telegram, но токен не найден в {args.telegram_token_env} / .env.",
                file=sys.stderr,
            )
            return 2
        try:
            allowed_users = parse_csv_ints(
                read_env_or_dotenv("TELEGRAM_L2_ALLOWED_USER_IDS", dotenv_path=ROOT / ".env")
            )
            allowed_chats = parse_csv_ints(
                read_env_or_dotenv("TELEGRAM_L2_ALLOWED_CHAT_IDS", dotenv_path=ROOT / ".env")
            )
            tg_config = TelegramL2Config(
                allowed_user_ids=allowed_users,
                allowed_chat_ids=allowed_chats,
                bot_token=SecretStr(token),
                api_base_url=args.telegram_api_base_url,
            )
            raw_recips = args.l2_recipient
            if raw_recips is None:
                env_recips = read_env_or_dotenv("TELEGRAM_L2_RECIPIENTS", dotenv_path=ROOT / ".env")
                raw_recips = [env_recips] if env_recips else []
            recipients = parse_recipients(raw_recips)
            if not recipients:
                if len(allowed_users) == 1 and len(allowed_chats) == 1:
                    recipients = [(next(iter(allowed_users)), next(iter(allowed_chats)))]
                else:
                    print(
                        "Задайте --l2-recipient user_id:chat_id явно (несколько пар user/chat "
                        "нельзя смешивать декартовым произведением).",
                        file=sys.stderr,
                    )
                    return 2
        except (ValueError, ValidationError) as exc:
            print(
                f"Ошибка конфигурации Telegram whitelist/recipients: {type(exc).__name__} "
                "(проверьте TELEGRAM_L2_ALLOWED_USER_IDS / TELEGRAM_L2_ALLOWED_CHAT_IDS).",
                file=sys.stderr,
            )
            return 2
        for u, c in recipients:
            if u not in tg_config.allowed_user_ids or c not in tg_config.allowed_chat_ids:
                print(
                    f"Пара получателя ({u}, {c}) не входит в whitelist — отказ запуска.",
                    file=sys.stderr,
                )
                return 2

    dsn = resolve_database_url(args)
    if dsn is None:
        print(
            f"DATABASE_URL не задан в {args.database_url_env}, а параметры подключения в .env "
            "не удалось разобрать — отказ запуска.",
            file=sys.stderr,
        )
        return 2

    engine = create_engine(dsn, pool_pre_ping=True, hide_parameters=True)
    try:
        with engine.connect() as conn:
            revision: Any = conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
        if str(revision) != EXPECTED_REVISION:
            print(
                f"Версия схемы БД {revision} != {EXPECTED_REVISION}. Сначала примените alembic upgrade head.",
                file=sys.stderr,
            )
            return 3
        summary = asyncio.run(
            run_daemon_async(args, engine=engine, tg_config=tg_config, recipients=recipients)
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
        return 0 if not summary["failed_tasks"] else 4
    except KeyboardInterrupt:
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
