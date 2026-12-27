"""CLI for the week-1 agent decision journal (analytical track, no orders).

Modes:
  context     Print real server-side PIT metrics (volume/ATR/RSI/SMA/benchmark/docs noise/layers) as JSON.
  rubric      Generate deterministic rubric decisions and record them idempotently.
  record-json Record KIMI_ANALYST / rubric decisions from a JSON file (array or {"decisions": [...]}).
  score       Print current scorecard computed from audit_log + PIT bars as JSON.
  weekly      Print (or write to --out) weekly Markdown report «Что работает сейчас».
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.analytics.scenarios import build_scenarios_analytics  # noqa: E402
from moex_agent.analytics.service import PostgresAnalyticsService  # noqa: E402
from moex_agent.research.scenario_journal import (  # noqa: E402
    ScenarioDecisionInput,
    ScenarioJournalError,
    build_context_snapshot,
    generate_rubric_decisions,
    record_scenario_decision,
)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Week-1 agent decision journal (read/evaluate/audit only)"
    )
    p.add_argument(
        "--mode",
        required=True,
        choices=["context", "rubric", "record-json", "score", "weekly"],
    )
    p.add_argument("--tickers", default="SBER,GAZP,LKOH", help="Comma-separated tickers")
    p.add_argument("--class-code", default="TQBR")
    p.add_argument("--limit", type=int, default=3)
    p.add_argument("--horizon-bars", type=int, default=5)
    p.add_argument("--file", type=Path, default=None, help="JSON file for --mode record-json")
    p.add_argument("--out", type=Path, default=None, help="Output .md path for --mode weekly")
    p.add_argument("--database-url-env", default="DATABASE_URL")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    dsn = os.environ.get(args.database_url_env, "").strip()
    if not dsn:
        print(f"{args.database_url_env} не задан в окружении — отказ запуска.", file=sys.stderr)
        return 2

    engine = create_engine(dsn, pool_pre_ping=True, hide_parameters=True)
    tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
    try:
        if args.mode == "context":
            out = build_context_snapshot(engine, tickers=tickers, class_code=args.class_code)
            svc = PostgresAnalyticsService(engine, load_default_paper_acceptance=False)
            out["fund_sentiment_by_ticker"] = asyncio.run(svc.get_fund_cards_for_tickers(tickers))
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0

        if args.mode == "rubric":
            items = generate_rubric_decisions(
                engine,
                tickers=tickers,
                limit=args.limit,
                horizon_bars=args.horizon_bars,
                class_code=args.class_code,
            )
            results = [record_scenario_decision(engine, it) for it in items]
            summary = {
                "mode": "rubric",
                "generated": len(items),
                "recorded": sum(1 for r in results if r["status"] == "RECORDED"),
                "duplicates_ignored": sum(1 for r in results if r["status"] == "DUPLICATE_IGNORED"),
                "results": results,
            }
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0

        if args.mode == "record-json":
            if args.file is None:
                print("--file обязателен для --mode record-json", file=sys.stderr)
                return 2
            raw = json.loads(args.file.read_text(encoding="utf-8"))
            rows = raw["decisions"] if isinstance(raw, dict) else raw
            if not isinstance(rows, list) or not rows:
                print("JSON должен содержать непустой массив решений", file=sys.stderr)
                return 2
            out_results: list[dict[str, Any]] = []
            errors: list[dict[str, Any]] = []
            for idx, entry in enumerate(rows):
                try:
                    model = ScenarioDecisionInput.model_validate(entry)
                    res = record_scenario_decision(engine, model)
                    out_results.append(res)
                except ScenarioJournalError as exc:
                    errors.append({"index": idx, "code": exc.code, "message": str(exc)[:300]})
                except Exception as exc:
                    errors.append(
                        {
                            "index": idx,
                            "code": "INVALID_DECISION",
                            "error_type": type(exc).__name__,
                            "message": str(exc)[:300],
                        }
                    )
            print(
                json.dumps(
                    {
                        "mode": "record-json",
                        "input_count": len(rows),
                        "processed_ok": len(out_results),
                        "recorded": sum(1 for r in out_results if r["status"] == "RECORDED"),
                        "duplicates_ignored": sum(
                            1 for r in out_results if r["status"] == "DUPLICATE_IGNORED"
                        ),
                        "failed": len(errors),
                        "results": out_results,
                        "errors": errors,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0 if not errors else 1

        service = PostgresAnalyticsService(engine)
        if args.mode == "weekly":
            out = asyncio.run(build_scenarios_analytics(service, limit=200))
            md: str = str(out["weekly_report_markdown"])
            out_path: Path | None = args.out
            if out_path is not None:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                text_body = md.rstrip("\n") + "\n"
                out_path.write_text(text_body, encoding="utf-8")
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "mode": "weekly",
                            "path": str(out_path),
                            "chars": len(text_body),
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                print(md)
            return 0

        out = asyncio.run(build_scenarios_analytics(service, limit=max(1, min(200, args.limit))))
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
