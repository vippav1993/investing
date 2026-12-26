"""Telegram L2 helper CLI: safe discovery of user_id/chat_id and delegated L2 daemon start.

Default mode (no arguments) is SAFE discovery:
  python scripts/run_telegram_l2_bot.py
  python scripts/run_telegram_l2_bot.py --mode discover --token-env TELEGRAM_BOT_TOKEN

Discovery:
- Reads TELEGRAM_BOT_TOKEN from process env or root .env (never prints token or message text).
- Calls getUpdates WITHOUT offset so updates are NOT confirmed/consumed on Telegram servers.
- Does not touch PostgreSQL and exits immediately.

Serve mode (delegates to unified strategy/paper daemon so ONE process owns ONE EmsController):
  python scripts/run_telegram_l2_bot.py --mode serve --account-id ACC-PAPER-1 --enable-telegram
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from moex_agent.runtime.telegram_l2 import (  # noqa: E402
    TelegramBotApiClient,
    TelegramL2Error,
    build_discovery_payload,
    extract_telegram_chat_identities,
    read_env_or_dotenv,
)


async def discover_updates(
    token: str, *, limit: int = 50, client: TelegramBotApiClient | None = None
) -> dict[str, Any]:
    owns_client = client is None
    bot_client = client if client is not None else TelegramBotApiClient(bot_token=SecretStr(token))
    try:
        updates = await bot_client.get_updates_for_discovery(limit=limit)
        identities = extract_telegram_chat_identities(updates)
        return build_discovery_payload(identities)
    finally:
        if owns_client:
            await bot_client.aclose()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="MOEX-Agent Telegram L2 CLI (safe discover by default)")
    p.add_argument(
        "--mode",
        choices=["discover", "serve"],
        default="discover",
        help="discover (default, one-shot, no DB) or serve (delegates to unified paper daemon)",
    )
    p.add_argument(
        "--token-env",
        default="TELEGRAM_BOT_TOKEN",
        help="Env var name holding bot token (token value never passed via argv or printed)",
    )
    p.add_argument("--limit", type=int, default=50, help="Max updates to read in discover (1..100)")
    p.add_argument(
        "--account-id",
        default=None,
        help="Account id for serve mode (passed to unified strategy daemon)",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args, extra = parser.parse_known_args(argv)

    if args.mode == "serve":
        account_id = (args.account_id or "").strip()
        if not account_id:
            print(
                "Для --mode serve требуется --account-id (единый демон контура с L2-поллером).",
                file=sys.stderr,
            )
            return 2
        from importlib import import_module

        daemon_main = import_module("scripts.run_strategy_daemon").main
        code: int = int(
            daemon_main(
                [
                    "--account-id",
                    account_id,
                    "--enable-telegram",
                    "--telegram-token-env",
                    args.token_env,
                    *extra,
                ]
            )
        )
        return code

    if extra:
        parser.error(f"неизвестные аргументы для discover: {extra}")

    token = read_env_or_dotenv(args.token_env, dotenv_path=ROOT / ".env")
    if not token:
        print(
            f"Токен Telegram не найден в переменной окружения {args.token_env} или в .env. "
            f"Добавьте {args.token_env}=<токен> в .env и повторите запуск (токен в чат присылать не нужно).",
            file=sys.stderr,
        )
        return 2

    try:
        payload = asyncio.run(discover_updates(token, limit=args.limit))
    except TelegramL2Error as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error_code": exc.code,
                    "message_ru": (
                        "Telegram Bot API отклонил запрос. Проверьте токен (revoke через @BotFather "
                        "при подозрении на утечку) и отсутствие активного webhook (getUpdates не "
                        "работает при включённом webhook). Детали ошибки маскированы."
                    ),
                    "detail_masked": str(exc),
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 3
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
