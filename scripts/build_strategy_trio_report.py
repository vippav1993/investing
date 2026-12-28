#!/usr/bin/env python3
"""Build combined + per-strategy analytics report for the 3-strategy sandbox trio (ADR-0023)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import SecretStr
from sqlalchemy import create_engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.analytics.strategy_trio_report import (  # noqa: E402
    build_strategy_trio_report,
    build_trio_telegram_digest_ru,
    load_universe_summary_from_audit,
    render_trio_markdown_ru,
)
from moex_agent.runtime.telegram_l2 import TelegramBotApiClient  # noqa: E402
from moex_agent.runtime.trio_contour import TrioAccountsConfig  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="3-strategy sandbox analytics report (JSON + MD + Telegram)"
    )
    p.add_argument(
        "--accounts-config", type=Path, default=ROOT / "config" / "sandbox_three_accounts.json"
    )
    p.add_argument("--date", default=None, help="YYYY-MM-DD (default: today in --timezone)")
    p.add_argument("--timezone", default="Europe/Moscow")
    p.add_argument("--out-dir", type=Path, default=Path("reports/daily"))
    p.add_argument("--database-url-env", default="DATABASE_URL")
    p.add_argument("--send-telegram", action="store_true")
    p.add_argument("--telegram-chat-ids", default=None)
    p.add_argument(
        "--universe-meta", type=Path, default=None, help="Optional JSON with universe summary"
    )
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


def main() -> int:
    args = build_parser().parse_args()
    dsn = os.environ.get(args.database_url_env, "").strip()
    if not dsn:
        print(f"DATABASE_URL не задан в {args.database_url_env}.", file=sys.stderr)
        return 2
    if not args.accounts_config.is_file():
        print(f"Не найден {args.accounts_config}", file=sys.stderr)
        return 2

    cfg = TrioAccountsConfig.model_validate_json(args.accounts_config.read_text(encoding="utf-8"))
    bindings = [
        {
            "strategy_id": b.strategy_id,
            "account_id": b.account_id,
            "label_ru": b.label_ru,
            "sandbox_account_name": b.sandbox_account_name,
        }
        for b in cfg.bindings
    ]
    tz = ZoneInfo(args.timezone)
    report_date = (
        datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else datetime.now(tz).date()
    )

    engine = create_engine(dsn, pool_pre_ping=True, hide_parameters=True)
    uni_summary: dict[str, object] = {}
    try:
        with engine.connect() as conn:
            uni_summary = load_universe_summary_from_audit(conn)
            report = build_strategy_trio_report(
                conn,
                bindings=bindings,
                report_date=report_date,
                timezone_name=args.timezone,
                universe_summary=uni_summary,
            )
    finally:
        engine.dispose()

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"strategy_trio_{report_date.isoformat()}"
    json_path = out_dir / f"{stem}.json"
    md_path = out_dir / f"{stem}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_trio_markdown_ru(report), encoding="utf-8")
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
            digest = build_trio_telegram_digest_ru(report)
        except Exception as exc:
            print(f"Telegram trio digest config invalid: {type(exc).__name__}", file=sys.stderr)
            return 4
        client = TelegramBotApiClient(bot_token=SecretStr(token))
        try:
            for cid in chat_ids:
                client.send_message_sync(cid, digest)
        except Exception as exc:
            print(f"Telegram trio digest delivery failed ({type(exc).__name__})", file=sys.stderr)
            return 4
        finally:
            client.close_sync()
        print(f"Telegram trio digest sent to {len(chat_ids)} whitelisted chat(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
