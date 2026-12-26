"""Generate daily paper report (JSON + Russian Markdown) from PostgreSQL read-only snapshots.

Example:
  python scripts/generate_paper_report.py --account-id ACC-1 --date 2026-12-25 --out-dir reports/daily
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import SecretStr
from sqlalchemy import create_engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.analytics.daily_report import (  # noqa: E402
    build_daily_paper_report,
    build_telegram_digest_ru,
    render_daily_report_markdown,
)
from moex_agent.analytics.service import PostgresAnalyticsService  # noqa: E402
from moex_agent.runtime.telegram_l2 import TelegramBotApiClient  # noqa: E402


def safe_account_slug(account_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", account_id)[:80] or "account"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Generate daily paper report (JSON + MD)")
    p.add_argument("--account-id", required=True)
    p.add_argument("--date", default=None, help="YYYY-MM-DD (default: yesterday in --timezone)")
    p.add_argument("--timezone", default="Europe/Moscow")
    p.add_argument("--out-dir", type=Path, default=Path("reports/daily"))
    p.add_argument("--database-url-env", default="DATABASE_URL")
    p.add_argument("--bars-stale-after-seconds", type=int, default=3600)
    p.add_argument(
        "--send-telegram", action="store_true", help="Send plain-text digest to whitelist chats"
    )
    p.add_argument("--telegram-chat-ids", default=None, help="Comma-separated chat IDs override")
    return p


def _parse_chat_ids(raw: str) -> list[int]:
    out: list[int] = []
    for part in raw.split(","):
        s = part.strip()
        if not s:
            continue
        cid = int(s)
        if cid == 0:
            raise ValueError("chat_id must be non-zero")
        if cid not in out:
            out.append(cid)
    if not out or len(out) > 20:
        raise ValueError("chat_ids whitelist must contain 1..20 unique IDs")
    return out


async def _run(args: argparse.Namespace, dsn: str) -> tuple[Path, Path]:
    tz = ZoneInfo(args.timezone)
    report_date = (
        datetime.strptime(args.date, "%Y-%m-%d").date()
        if args.date is not None
        else (datetime.now(tz).date() - timedelta(days=1))
    )
    engine = create_engine(dsn, pool_pre_ping=True, hide_parameters=True)
    try:
        service = PostgresAnalyticsService(
            engine, mark_stale_after_seconds=args.bars_stale_after_seconds
        )
        report = await build_daily_paper_report(
            service,
            account_id=args.account_id,
            report_date=report_date,
            timezone_name=args.timezone,
            bars_stale_after_seconds=args.bars_stale_after_seconds,
        )
    finally:
        engine.dispose()

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{report_date.isoformat()}_{safe_account_slug(args.account_id)}"
    json_path = out_dir / f"{stem}.json"
    md_path = out_dir / f"{stem}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_daily_report_markdown(report), encoding="utf-8")
    return json_path, md_path


def main() -> int:
    args = build_parser().parse_args()
    dsn = os.environ.get(args.database_url_env, "").strip()
    if not dsn:
        print(
            f"DATABASE_URL не задан в переменной окружения {args.database_url_env}.",
            file=sys.stderr,
        )
        return 2
    json_path, md_path = asyncio.run(_run(args, dsn))
    print(f"JSON: {json_path}\nMarkdown: {md_path}")
    if args.send_telegram:
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        raw_chats = (
            args.telegram_chat_ids
            or os.environ.get("TELEGRAM_ALERT_CHAT_IDS")
            or os.environ.get("TELEGRAM_L2_ALLOWED_CHAT_IDS")
            or ""
        )
        try:
            if not token:
                raise ValueError("TELEGRAM_BOT_TOKEN is empty")
            chat_ids = _parse_chat_ids(str(raw_chats))
            report = json.loads(json_path.read_text(encoding="utf-8"))
            digest = build_telegram_digest_ru(report)
        except Exception as exc:
            print(f"Telegram digest config invalid: {type(exc).__name__}", file=sys.stderr)
            return 4
        client = TelegramBotApiClient(bot_token=SecretStr(token))
        try:
            for cid in chat_ids:
                client.send_message_sync(cid, digest)
        except Exception as exc:
            print(f"Telegram digest delivery failed ({type(exc).__name__})", file=sys.stderr)
            return 4
        finally:
            client.close_sync()
        print(f"Telegram digest sent to {len(chat_ids)} whitelisted chat(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
