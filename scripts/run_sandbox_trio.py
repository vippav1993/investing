#!/usr/bin/env python3
"""Run the 3-strategy top-100 MOEX sandbox trio (ADR-0023).

T-Invest Sandbox only (hard refusal on TRADING_ENV=live or non-sandbox endpoint).
Starts 3 isolated strategy accounts (LONG/SHORT via Telegram L2 buttons, auto-stop CLOSE via EMS/WAL).
Graceful SIGINT/SIGTERM sets stop_event and prints a JSON summary before exit (code 0).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
from decimal import Decimal
from pathlib import Path

from pydantic import SecretStr, ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from moex_agent.brokers.tinvest.transport import (  # noqa: E402
    GrpcAioTransport,
    default_grpc_root_certificates,
    pinned_root_certificate_pem,
)
from moex_agent.core.barriers import (  # noqa: E402
    SANDBOX_GRPC_ENDPOINTS,
    LiveBarrierError,
    StartupBarrierContext,
    check_startup_barriers,
)
from moex_agent.core.enums import AutonomyLevel, KillSwitchMode, TradingEnv  # noqa: E402
from moex_agent.risk.limits import load_risk_limits  # noqa: E402
from moex_agent.runtime.telegram_l2 import read_env_or_dotenv  # noqa: E402
from moex_agent.runtime.trio_config import (  # noqa: E402
    TrioRuntimeConfigError,
    build_trio_strategy_with_runtime,
    load_trio_runtime_config,
)
from moex_agent.runtime.trio_contour import TrioAccountsConfig, TrioOrchestrator  # noqa: E402

NUC_CRT = ROOT / "infra" / "certs" / "russian-trusted-root-ca.crt"
DEFAULT_ENDPOINT = "sandbox-invest-public-api.tbank.ru:443"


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


def _csv_ints(raw: str) -> frozenset[int]:
    out: set[int] = set()
    for part in raw.split(","):
        p = part.strip()
        if p:
            out.add(int(p))
    return frozenset(out)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="3-strategy top-100 T-Invest Sandbox contour (ADR-0023)"
    )
    p.add_argument(
        "--accounts-config",
        type=Path,
        default=ROOT / "config" / "sandbox_three_accounts.json",
    )
    p.add_argument(
        "--runtime-params-config",
        type=Path,
        default=ROOT / "config" / "trio_runtime_params.json",
    )
    p.add_argument("--timeframe", default="5m")
    p.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    p.add_argument("--sandbox-token-env", default="TINVEST_SANDBOX_TOKEN")
    p.add_argument("--telegram-token-env", default="TELEGRAM_BOT_TOKEN")
    p.add_argument("--database-url-env", default="DATABASE_URL")
    p.add_argument("--commission-rate", type=Decimal, default=Decimal("0.0005"))
    p.add_argument("--run-seconds", type=float, default=None)
    p.add_argument("--step-delay-seconds", type=float, default=0.2)
    p.add_argument("--reconcile-interval-seconds", type=float, default=45.0)
    p.add_argument("--order-ttl-seconds", type=float, default=45.0)
    p.add_argument("--bootstrap-window-minutes", type=int, default=1440)
    p.add_argument("--enable-telegram", action="store_true")
    p.add_argument("--disable-telegram-alerts", action="store_true")
    p.add_argument("--skip-cancel-open-orders", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    trading_env_raw = (
        os.environ.get("TRADING_ENV", "").strip()
        or read_env_or_dotenv("TRADING_ENV", dotenv_path=ROOT / ".env")
        or "sandbox"
    ).lower()
    if trading_env_raw == "live" or args.endpoint not in SANDBOX_GRPC_ENDPOINTS:
        print("Отказ: live / prod endpoint запрещён для trio sandbox контура.", file=sys.stderr)
        return 2
    if args.timeframe != "5m":
        print(
            "Отказ: стратегии trio настроены под таймфрейм 5m (параметры 5m); другой timeframe запрещён.",
            file=sys.stderr,
        )
        return 2

    limits = load_risk_limits(ROOT / "config" / "risk_limits.yaml")
    if not limits.short_enabled:
        print(
            "Отказ: в risk_limits.yaml short_enabled=false — двусторонняя торговля требует ADR-0023.",
            file=sys.stderr,
        )
        return 2

    sb_token = read_env_or_dotenv(args.sandbox_token_env, dotenv_path=ROOT / ".env")
    if not sb_token and not args.dry_run:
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

    if not args.accounts_config.is_file():
        print(
            f"Файл маппинга трёх счетов не найден: {args.accounts_config}. Сначала запустите scripts/ops/ensure_trio_sandbox_accounts.py.",
            file=sys.stderr,
        )
        return 2
    try:
        acc_cfg = TrioAccountsConfig.model_validate_json(
            args.accounts_config.read_text(encoding="utf-8")
        )
    except ValidationError as exc:
        print(f"Некорректный {args.accounts_config}: {exc}", file=sys.stderr)
        return 2
    try:
        rt_cfg = load_trio_runtime_config(args.runtime_params_config)
        rt_preview = {
            sid: build_trio_strategy_with_runtime(sid, rt_cfg)[1] for sid in rt_cfg.strategies
        }
    except TrioRuntimeConfigError as exc:
        print(
            f"Отказ: runtime-параметры трио некорректны ({exc.code}): {exc.message_ru}",
            file=sys.stderr,
        )
        return 2

    tg_token: str | None = None
    allowed_users: frozenset[int] = frozenset()
    allowed_chats: frozenset[int] = frozenset()
    recipients: list[tuple[int, int]] = []
    if args.enable_telegram:
        tg_token = read_env_or_dotenv(args.telegram_token_env, dotenv_path=ROOT / ".env")
        if not tg_token and not args.dry_run:
            print(
                f"--enable-telegram задан, но токен {args.telegram_token_env} пуст.",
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
        except ValueError:
            print("Некорректный TELEGRAM_L2_ALLOWED_USER_IDS/CHAT_IDS.", file=sys.stderr)
            return 2
        if not allowed_users or not allowed_chats:
            print("Пустой whitelist Telegram L2.", file=sys.stderr)
            return 2
        recipients = [
            (u, c) for u in sorted(allowed_users) for c in sorted(allowed_chats) if u == c
        ]
        if not recipients:
            recipients = [(next(iter(sorted(allowed_users))), next(iter(sorted(allowed_chats))))]

    dsn = _resolve_dsn(args.database_url_env)
    if not dsn:
        print("DATABASE_URL не задан.", file=sys.stderr)
        return 2

    if args.dry_run:
        engine: Engine = create_engine(dsn, pool_pre_ping=True)
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        finally:
            engine.dispose()
        print(
            json.dumps(
                {
                    "ok": True,
                    "mode": "dry_run_barriers_and_config_ok",
                    "accounts": [b.account_id for b in acc_cfg.bindings],
                    "short_enabled": limits.short_enabled,
                    "limits_version": limits.version,
                    "runtime_strategies": rt_preview,
                },
                ensure_ascii=False,
            )
        )
        return 0

    if sb_token is None:
        print("sandbox token missing after validation", file=sys.stderr)
        return 2
    nuc_extra = [pinned_root_certificate_pem(NUC_CRT.read_bytes())] if NUC_CRT.is_file() else []
    engine = create_engine(dsn, pool_pre_ping=True)

    async def _amain() -> dict[str, object]:
        stop_event = asyncio.Event()
        transport = GrpcAioTransport(
            args.endpoint,
            SecretStr(sb_token),
            root_certificates=default_grpc_root_certificates(extra_pinned_root_pem=nuc_extra),
        )
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, ValueError):
                loop.add_signal_handler(sig, stop_event.set)

        async def _dur() -> None:
            if args.run_seconds is not None and args.run_seconds > 0:
                await asyncio.sleep(args.run_seconds)
                stop_event.set()

        dur_task = (
            asyncio.create_task(_dur(), name="trio-duration-stop") if args.run_seconds else None
        )
        orch = TrioOrchestrator(
            engine=engine,
            transport=transport,
            accounts_config=acc_cfg,
            limits=limits,
            timeframe=args.timeframe,
            commission_rate=args.commission_rate,
            reconcile_interval_seconds=args.reconcile_interval_seconds,
            tg_token=tg_token,
            tg_allowed_users=allowed_users,
            tg_allowed_chats=allowed_chats,
            tg_recipients=recipients,
            enable_telegram_alerts=not args.disable_telegram_alerts,
            bootstrap_window_minutes=args.bootstrap_window_minutes,
            step_delay_seconds=args.step_delay_seconds,
            order_ttl_seconds=args.order_ttl_seconds,
            cancel_open_orders_on_start=not args.skip_cancel_open_orders,
            runtime_params_config_path=args.runtime_params_config,
        )
        try:
            return await orch.run(stop_event, run_seconds=None)
        finally:
            if dur_task is not None:
                dur_task.cancel()
            await transport.close()
            engine.dispose()

    try:
        summary = asyncio.run(_amain())
    except Exception as exc:
        msg = str(exc).replace(sb_token, "***")[:400]
        print(
            json.dumps(
                {"ok": False, "error_type": type(exc).__name__, "error": msg},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 3
    summary["ok"] = True
    print(json.dumps(summary, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
