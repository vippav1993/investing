"""Run the dead man's switch / heartbeat watchdog against PostgreSQL (separate process).

Examples:
  python scripts/run_watchdog.py --once --threshold-seconds 30 --main-session-active
  python scripts/run_watchdog.py --interval-seconds 5 --threshold-seconds 30 --session-from-calendar
  python scripts/run_watchdog.py --once --main-session-active --alert-telegram-chat-id 123456789

Telegram alerts use TELEGRAM_BOT_TOKEN from process env or root .env (token value is never printed).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

from pydantic import SecretStr
from sqlalchemy import create_engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.runtime.telegram_l2 import (  # noqa: E402
    TelegramBotApiClient,
    read_env_or_dotenv,
)
from moex_agent.runtime.watchdog import PostgresWatchdog, WatchdogConfig  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="MOEX-Agent dead man's switch watchdog")
    p.add_argument(
        "--database-url-env",
        default="DATABASE_URL",
        help="Name of env var holding SQLAlchemy DB URL (DSN never passed via argv)",
    )
    p.add_argument("--threshold-seconds", type=Decimal, default=Decimal("30"))
    p.add_argument("--cooldown-minutes", type=int, default=15)
    p.add_argument("--once", action="store_true", help="Run a single evaluation and exit")
    p.add_argument("--interval-seconds", type=float, default=5.0)
    p.add_argument(
        "--alert-telegram-chat-id",
        type=int,
        default=None,
        help="Optional Telegram chat_id to receive HALT_NEW alert via sendMessage after commit",
    )
    p.add_argument(
        "--telegram-token-env",
        default="TELEGRAM_BOT_TOKEN",
        help="Env var name holding Telegram bot token (value never logged or passed via argv)",
    )
    mode_group = p.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--main-session-active",
        action="store_true",
        help="Force main_session_active=True on every pass",
    )
    mode_group.add_argument(
        "--outside-main-session",
        action="store_true",
        help="Force main_session_active=False (dry observation without triggering)",
    )
    return p


async def run_loop(
    args: argparse.Namespace,
    dsn: str,
    *,
    telegram_token: str | None = None,
) -> int:
    cfg = WatchdogConfig(
        threshold_seconds=args.threshold_seconds,
        tech_cooldown_minutes=args.cooldown_minutes,
    )
    bot_client: TelegramBotApiClient | None = None
    alert_fn: Callable[[str], None] | None = None
    if telegram_token is not None and args.alert_telegram_chat_id is not None:
        bot_client = TelegramBotApiClient(bot_token=SecretStr(telegram_token))
        chat_id: int = args.alert_telegram_chat_id

        def _send_alert(text_value: str) -> None:
            bot_client.send_message_sync(chat_id, text_value)

        alert_fn = _send_alert

    engine = create_engine(dsn, pool_pre_ping=True, hide_parameters=True)
    try:
        wd = PostgresWatchdog(engine, cfg, alert_fn=alert_fn)
        main_active: bool | None
        if args.main_session_active:
            main_active = True
        elif args.outside_main_session:
            main_active = False
        else:
            main_active = None

        async def one_pass() -> None:
            res = await wd.run_once(main_session_active=main_active)
            print(
                json.dumps(res.model_dump(mode="json"), ensure_ascii=False, default=str),
                flush=True,
            )

        if args.once:
            await one_pass()
            return 0
        if args.interval_seconds <= 0:
            raise ValueError("interval-seconds must be > 0")
        while True:
            await one_pass()
            await asyncio.sleep(args.interval_seconds)
    finally:
        engine.dispose()
        if bot_client is not None:
            bot_client.close_sync()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.threshold_seconds <= 0:
        print("--threshold-seconds должен быть > 0.", file=sys.stderr)
        return 2
    telegram_token: str | None = None
    if args.alert_telegram_chat_id is not None:
        token = read_env_or_dotenv(args.telegram_token_env, dotenv_path=ROOT / ".env")
        if not token:
            print(
                f"Telegram-алерт включён (--alert-telegram-chat-id), но токен не найден "
                f"в переменной окружения {args.telegram_token_env} или .env — отказ запуска.",
                file=sys.stderr,
            )
            return 2
        telegram_token = token
    dsn = os.environ.get(args.database_url_env, "").strip()
    if not dsn:
        print(
            f"DATABASE_URL не задан в переменной окружения {args.database_url_env} — отказ запуска.",
            file=sys.stderr,
        )
        return 2
    try:
        return asyncio.run(run_loop(args, dsn, telegram_token=telegram_token))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
