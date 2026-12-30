#!/usr/bin/env python3
"""CLI bridge for the Quant Research Agent (v3) — context briefing and journal-only proposals.

No secrets or tokens are needed: uses local DATABASE_URL inside the container and writes ONLY to
append-only `audit_log` via `change_journal` (advisory lock + hash chain). Never touches orders,
risk_limits.yaml or running trading processes.

Commands:
  context [--out PATH | --stdout]   Build real JSON briefing (overview, strategy deep summaries, risk, L2, pipeline).
  propose [--stdin | --file PATH]   File a ChangeProposal with source="AGENT_API" (TTL 12..24h enforced).
  candidate [--stdin | --file PATH] Register a mechanical strategy idea in stage IDEA (cemetery & limit checks).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

from moex_agent.analytics.service import PostgresAnalyticsService

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.analytics.quant_service import (  # noqa: E402
    build_l2_from_bundle,
    build_overview_from_bundle,
    build_pipeline_from_bundle,
    build_risk_exposure_from_bundle,
    build_strategy_deep_from_bundle,
    load_quant_bundle,
)
from moex_agent.analytics.serialization import api_dict  # noqa: E402
from moex_agent.analytics.strategy_trio_report import (  # noqa: E402
    find_trio_accounts_config,
    load_trio_bindings_from_config,
)
from moex_agent.api.quant_support import (  # noqa: E402
    load_initial_cash_rub,
    make_exit_eval_factory,
    trio_max_hold_by_strategy,
)
from moex_agent.research.change_journal import (  # noqa: E402
    ProposalJournalError,
    create_proposal_db,
    load_journal_events_sync,
    reduce_journal_events,
    register_candidate_db,
)


def build_agent_context(engine: Engine, *, now: datetime | None = None) -> dict[str, Any]:
    cfg_p = find_trio_accounts_config()
    if cfg_p is None:
        raise RuntimeError("sandbox_three_accounts.json not found")
    bindings = load_trio_bindings_from_config(cfg_p)
    init_cash = load_initial_cash_rub()

    with engine.connect() as raw_conn:
        conn = raw_conn.execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        )
        with conn.begin():
            bundle = load_quant_bundle(
                conn, PostgresAnalyticsService(engine), bindings, initial_cash_rub=init_cash
            )
            jstate = reduce_journal_events(load_journal_events_sync(conn), datetime.now(UTC))

    max_hold = trio_max_hold_by_strategy()
    exit_factory = make_exit_eval_factory()
    overview = build_overview_from_bundle(
        bundle, proposals_pending_count=int(jstate["stats"]["pending_now"])
    )
    risk = build_risk_exposure_from_bundle(
        bundle, evaluate_exit_factory=exit_factory, max_hold_by_strategy=max_hold
    )
    l2 = build_l2_from_bundle(
        bundle, evaluate_exit_factory=exit_factory, max_hold_by_strategy=max_hold
    )
    pipeline = build_pipeline_from_bundle(bundle, journal_state=jstate)

    deep_briefs: dict[str, Any] = {}
    for b in bindings:
        sid = str(b["strategy_id"])
        d = build_strategy_deep_from_bundle(bundle, strategy_id=sid, limit=30, offset=0)
        deep_briefs[sid] = {
            "title_ru": d["title_ru"],
            "metrics_all": d["metrics_all"],
            "versions": d["versions"],
            "champion_vs_s0_table": d["champion_vs_s0_table"],
            "slices": d["slices"],
            "journal_first_30_cycles": (d["journal"]["items"] or [])[:30],
            "journal_total_count": d["journal"]["total_count"],
        }

    out = {
        "generated_at": (now or datetime.now(UTC)).astimezone(UTC).isoformat(),
        "role_ru": "Контекст для Head of Quant Research (промпт v3): реальные данные из PostgreSQL песочницы. Модельные блоки помечены is_model_estimate.",
        "overview": overview,
        "strategy_deep_briefs": deep_briefs,
        "risk_exposure": risk,
        "l2_execution": l2,
        "pipeline_and_proposals": pipeline,
    }
    return api_dict(out)


def _read_input_json(args: argparse.Namespace) -> dict[str, Any]:
    if args.stdin or not args.file:
        raw = sys.stdin.read()
    else:
        raw = Path(args.file).read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("JSON body must be an object")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Quant evolution agent CLI (journal-only proposals)"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ctx = sub.add_parser("context", help="Build JSON briefing from real PostgreSQL data")
    p_ctx.add_argument(
        "--out", default=str(Path(tempfile.gettempdir()) / "quant_context_latest.json")
    )
    p_ctx.add_argument("--stdout", action="store_true")

    for name in ("propose", "candidate"):
        p = sub.add_parser(name)
        p.add_argument("--stdin", action="store_true", help="Read JSON body from stdin")
        p.add_argument("--file", default=None, help="Read JSON body from file path")

    args = parser.parse_args(argv)
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        print(json.dumps({"ok": False, "error": "DATABASE_URL not set"}), file=sys.stderr)
        return 2

    engine = create_engine(url, pool_pre_ping=True, future=True)
    try:
        if args.cmd == "context":
            ctx = build_agent_context(engine)
            if args.stdout:
                print(json.dumps(ctx, ensure_ascii=False, default=str))
            else:
                out_p = Path(args.out)
                out_p.parent.mkdir(parents=True, exist_ok=True)
                tmp_p = out_p.with_suffix(".tmp")
                tmp_p.write_text(
                    json.dumps(ctx, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
                )
                tmp_p.replace(out_p)
                print(
                    json.dumps(
                        {"ok": True, "path": str(out_p), "bytes": out_p.stat().st_size},
                        ensure_ascii=False,
                    )
                )
            return 0

        body = _read_input_json(args)
        now = datetime.now(UTC)
        if args.cmd == "propose":
            prop = create_proposal_db(
                engine,
                kind=str(body.get("kind") or ""),
                target_strategy_id=str(body.get("target_strategy_id") or ""),
                title=str(body.get("title") or ""),
                diff=dict(body.get("diff") or {}),
                rationale=str(body.get("rationale") or ""),
                risk_note=str(body.get("risk_note") or ""),
                ttl_hours=int(body.get("ttl_hours") or 18),
                base_version_id=body.get("base_version_id"),
                proposed_version_id=body.get("proposed_version_id"),
                context=dict(body.get("context") or {}),
                source="AGENT_API",
                actor="quant-agent:v3",
                trace_id=f"qagent-{now.strftime('%Y%m%d%H%M%S')}-"
                + hashlib.sha256(
                    json.dumps(body, sort_keys=True, default=str).encode()
                ).hexdigest()[:10],
                now=now,
            )
            print(
                json.dumps(
                    {
                        "ok": True,
                        "proposal_id": prop["proposal_id"],
                        "status": prop["status"],
                        "proposed_version_id": prop["proposed_version_id"],
                        "expires_at": prop["expires_at"],
                        "applied_to_live_trading": False,
                    },
                    ensure_ascii=False,
                )
            )
            return 0

        cand = register_candidate_db(
            engine,
            candidate_id=str(body.get("candidate_id") or ""),
            name_ru=str(body.get("name_ru") or ""),
            strategy_id=str(body.get("strategy_id") or ""),
            spec=dict(body.get("spec") or {}),
            version_id=body.get("version_id"),
            new_evidence=str(body.get("new_evidence") or ""),
            actor="quant-agent:v3",
            trace_id=f"qcand-{now.strftime('%Y%m%d%H%M%S')}",
            now=now,
        )
        print(
            json.dumps(
                {"ok": True, "candidate_id": cand["candidate_id"], "stage": cand["stage"]},
                ensure_ascii=False,
            )
        )
        return 0
    except ProposalJournalError as exc:
        print(
            json.dumps(
                {"ok": False, "code": exc.code, "message_ru": exc.message_ru}, ensure_ascii=False
            ),
            file=sys.stderr,
        )
        return 2
    except (ValueError, KeyError) as exc:
        print(
            json.dumps(
                {"ok": False, "code": "INVALID_JSON_INPUT", "message_ru": str(exc)[:500]},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    except Exception as exc:
        # Do not print raw str(exc): DB/driver errors can contain credentials in DSNs.
        print(
            json.dumps(
                {"ok": False, "code": "INTERNAL_ERROR", "error_type": type(exc).__name__},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
