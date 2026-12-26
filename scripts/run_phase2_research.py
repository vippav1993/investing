"""Phase 2 research pipeline CLI (shadow-only; no live or order execution ever).

Modes for LLM answers (`--llm-source`):
- `replay` (default): ONLY reads recorded `LLM_COMPLETION` cassettes from PostgreSQL via
  `LlmGateway(replay_only=True)` — zero network calls to LLM, zero budget spend, zero API key needed.
- `offline-json`: LLM answer text is read from a local JSON/text file (`--offline-answer-json` for the
  proposal graph; optional `--offline-fundamentals-json` and `--offline-postmortem-json` for the other
  agents). NO network call and NO LLM budget spend; report honestly labels
  `llm_source="operator_local_file_offline"`. Useful for verifying the full pipeline + real RiskKernel
  + DB persistence on a VPS before adding any LLM provider key.
- `shadow-http`: real HTTPS calls via `LlmGateway` to an OpenAI-compatible provider endpoint using
  `LLM_API_KEY` from env or `.env` (`SecretStr`, `temperature=0`, monthly budget cap `<=3000` RUB in
  `llm_usage_ledger`, cutoff verification required for backtest). Output still goes ONLY to shadow L1.

Always: `TRADING_ENV=live` refused. Only `signals` and `risk_decisions` (`approved=False`, `autonomy='L1'`)
are written for shadow signals. No orders are ever placed. Optional `--ingest-documents-json` loads
operator-supplied JSON documents into `documents` with `trust_level='EXTERNAL_UNTRUSTED'` via the
verified store before running.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.agents.llm_policy import LlmModelSpec  # noqa: E402
from moex_agent.agents.risk_report import RiskNumbersBlock  # noqa: E402
from moex_agent.core.audit import verify_audit_chain  # noqa: E402
from moex_agent.core.enums import AutonomyLevel, KillSwitchMode  # noqa: E402
from moex_agent.core.time import SystemClock  # noqa: E402
from moex_agent.execution.wal_store import PostgresWalStore  # noqa: E402
from moex_agent.research.documents_store import save_document  # noqa: E402
from moex_agent.research.gateway import ResearchGateway  # noqa: E402
from moex_agent.research.llm_gateway import LlmGateway  # noqa: E402
from moex_agent.research.pipeline import (  # noqa: E402
    Phase2ResearchPipeline,
    build_pretrade_context_from_db,
)
from moex_agent.risk.kernel import InstrumentRiskSpec, RiskKernel  # noqa: E402
from moex_agent.risk.limits import default_risk_limits, load_risk_limits  # noqa: E402
from moex_agent.runtime.telegram_l2 import read_env_or_dotenv  # noqa: E402

EXPECTED_REVISION = "0001_phase0_schema"


def _resolve_dsn(args: argparse.Namespace) -> str:
    explicit = os.environ.get(args.database_url_env, "").strip() or read_env_or_dotenv(
        args.database_url_env, dotenv_path=ROOT / ".env"
    )
    if explicit:
        return explicit
    user = read_env_or_dotenv("POSTGRES_USER", dotenv_path=ROOT / ".env") or "moex_owner"
    password = read_env_or_dotenv("POSTGRES_PASSWORD", dotenv_path=ROOT / ".env")
    dbname = read_env_or_dotenv("POSTGRES_DB", dotenv_path=ROOT / ".env") or "moex"
    host = read_env_or_dotenv("POSTGRES_HOST", dotenv_path=ROOT / ".env") or "127.0.0.1"
    port_raw = read_env_or_dotenv("DB_PORT", dotenv_path=ROOT / ".env") or "5432"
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


def _parse_date_opt(raw: str | None) -> date | None:
    return date.fromisoformat(raw.strip()) if raw and raw.strip() else None


def build_llm_gateway(
    args: argparse.Namespace, trusted_engine: Engine, clock: SystemClock, llm_source: str
) -> LlmGateway:
    spec = LlmModelSpec(
        provider=args.llm_provider,
        model_id=args.llm_model_id,
        model_version=args.llm_model_version,
        api_base_url=args.llm_api_base_url,
        knowledge_cutoff=_parse_date_opt(args.llm_knowledge_cutoff),
        cutoff_source_url=args.llm_cutoff_source or None,
        cutoff_verified_at=_parse_date_opt(args.llm_cutoff_verified_at),
        input_rub_per_mtok=Decimal(str(args.llm_input_rub_mtok)),
        output_rub_per_mtok=Decimal(str(args.llm_output_rub_mtok)),
    )

    if llm_source == "replay":
        return LlmGateway(
            trusted_engine,
            model=spec,
            monthly_budget_rub=Decimal("3000"),
            clock=clock,
            replay_only=True,
        )

    api_key_raw = os.environ.get("LLM_API_KEY", "").strip() or read_env_or_dotenv(
        "LLM_API_KEY", dotenv_path=ROOT / ".env"
    )
    if not api_key_raw:
        raise RuntimeError("Для --llm-source shadow-http нужен LLM_API_KEY в env или .env.")
    return LlmGateway(
        trusted_engine,
        model=spec,
        api_key=SecretStr(api_key_raw),
        monthly_budget_rub=Decimal(str(args.monthly_budget_rub)),
        cassette_set=args.cassette_set,
        clock=clock,
        replay_only=False,
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Phase 2 offline/shadow research pipeline (no orders ever)"
    )
    p.add_argument("--database-url-env", default="DATABASE_URL")
    p.add_argument(
        "--llm-source", choices=["replay", "offline-json", "shadow-http"], default="replay"
    )
    p.add_argument("--offline-answer-json", default=None)
    p.add_argument("--offline-fundamentals-json", default=None)
    p.add_argument("--offline-postmortem-json", default=None)
    p.add_argument("--ingest-documents-json", default=None)
    p.add_argument("--ticker", default="SBER")
    p.add_argument("--class-code", default="TQBR")
    p.add_argument("--instrument-uid", default=None)
    p.add_argument("--strategy-id", default="llm_news_shadow_phase2")
    p.add_argument("--query", default="дивиденды отчёт результат выручка")
    p.add_argument("--ref-price", default=None)
    p.add_argument("--account-id", default="ACC-PHASE2-SHADOW")
    p.add_argument("--with-fundamentals", action="store_true")
    p.add_argument("--with-postmortem", action="store_true")
    p.add_argument("--dataset-hash", default="0" * 64)
    p.add_argument("--llm-provider", default="openai_compatible")
    p.add_argument("--llm-model-id", default="research-model-v1")
    p.add_argument("--llm-model-version", default="model-ver-2026-01")
    p.add_argument("--llm-api-base-url", default="https://api.openai.com/v1")
    p.add_argument("--llm-knowledge-cutoff", default=None)
    p.add_argument("--llm-cutoff-source", default=None)
    p.add_argument("--llm-cutoff-verified-at", default=None)
    p.add_argument("--llm-input-rub-mtok", default="100.0")
    p.add_argument("--llm-output-rub-mtok", default="300.0")
    p.add_argument("--monthly-budget-rub", default="3000.00")
    p.add_argument("--cassette-set", default="phase2-research")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    trading_env = (os.environ.get("TRADING_ENV") or "").strip().lower()
    if trading_env == "live":
        print("Отказ: TRADING_ENV=live запрещён для Phase 2 research CLI.", file=sys.stderr)
        return 2
    if args.llm_source == "offline-json" and not args.offline_answer_json:
        print("--offline-answer-json обязателен при --llm-source offline-json.", file=sys.stderr)
        return 2

    dsn = _resolve_dsn(args)
    engine = create_engine(dsn, pool_pre_ping=True, hide_parameters=True)
    clock = SystemClock()
    api_key_for_mask = os.environ.get("LLM_API_KEY", "").strip()
    try:
        with engine.connect() as conn:
            rev: Any = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        if str(rev) != EXPECTED_REVISION:
            print(
                f"Схема БД {rev} != {EXPECTED_REVISION}; примените alembic upgrade head.",
                file=sys.stderr,
            )
            return 3

        ingested_docs: list[str] = []
        if args.ingest_documents_json:
            payload = json.loads(Path(args.ingest_documents_json).read_text(encoding="utf-8"))
            items = payload if isinstance(payload, list) else payload.get("documents", [])
            for item in items:
                if not isinstance(item, dict) or "content_text" not in item:
                    raise RuntimeError("Каждый документ в JSON должен содержать content_text")
                stored = save_document(
                    engine,
                    source=str(item.get("source", "operator_file")),
                    source_url=str(item.get("source_url", "local://operator-documents")),
                    content_text=str(item["content_text"]),
                    ingested_ts=clock.now(),
                    title=str(item["title"]) if item.get("title") else None,
                    published_ts=clock.now() - timedelta(minutes=1),
                    tickers=[str(t) for t in item.get("tickers", [args.ticker])],
                )
                ingested_docs.append(str(stored.document_id))

        uid = args.instrument_uid
        ref_price: Decimal | None = Decimal(str(args.ref_price)) if args.ref_price else None
        with engine.connect() as conn:
            if uid is None:
                row_i = conn.execute(
                    text(
                        "SELECT instrument_uid FROM instruments WHERE ticker = :t AND class_code = :c"
                    ),
                    {"t": args.ticker, "c": args.class_code},
                ).first()
                if row_i is not None:
                    uid = str(row_i[0])
            if ref_price is None and uid is not None:
                bar_row = conn.execute(
                    text(
                        "SELECT close FROM bars WHERE instrument_uid = :u"
                        " ORDER BY available_ts DESC LIMIT 1"
                    ),
                    {"u": uid},
                ).first()
                if bar_row is not None:
                    ref_price = Decimal(str(bar_row[0]))

        # Dedicated trusted engines (in a deployment with moex_agent_ro DSN, pass its DSN via env GATEWAY_READ_DATABASE_URL).
        read_dsn = os.environ.get("GATEWAY_READ_DATABASE_URL", "").strip()
        read_engine = create_engine(read_dsn, pool_pre_ping=True) if read_dsn else engine
        gateway = ResearchGateway(
            read_engine=read_engine,
            audit_engine=engine,
        )

        llm_source = args.llm_source
        llm_meta: dict[str, str]
        if llm_source == "offline-json":
            main_ans = Path(args.offline_answer_json).read_text(encoding="utf-8")
            fund_ans = (
                Path(args.offline_fundamentals_json).read_text(encoding="utf-8")
                if args.offline_fundamentals_json
                else main_ans
            )
            pm_ans = (
                Path(args.offline_postmortem_json).read_text(encoding="utf-8")
                if args.offline_postmortem_json
                else main_ans
            )

            async def offline_complete(messages: list[dict[str, str]]) -> str:
                joined = "\n".join(m.get("content", "") for m in messages)
                if "FundamentalsAgent" in joined and args.offline_fundamentals_json:
                    return fund_ans
                if "PostMortemAgent" in joined and args.offline_postmortem_json:
                    return pm_ans
                return main_ans

            llm_complete = offline_complete
            llm_meta = {"llm_source": "operator_local_file_offline"}
        else:
            llm_gw = build_llm_gateway(
                args,
                engine,
                clock,
                "replay" if llm_source == "replay" else "shadow-http",
            )
            llm_meta = {
                "llm_source": (
                    "postgres_cassette_replay"
                    if llm_source == "replay"
                    else "external_llm_https_shadow_only"
                )
            }

            async def gateway_complete(messages: list[dict[str, str]]) -> str:
                res = await llm_gw.complete(messages, is_backtest=False)
                return res.content_text

            llm_complete = gateway_complete

        now = clock.now()
        limits_path = ROOT / "config" / "risk_limits.yaml"
        limits = load_risk_limits(limits_path) if limits_path.is_file() else default_risk_limits()

        pipeline = Phase2ResearchPipeline(
            trusted_engine=engine,
            gateway=gateway,
            llm_complete=llm_complete,
            clock=clock,
        )

        summary: dict[str, Any] = {
            "mode": llm_source,
            **llm_meta,
            "live_trading_enabled": False,
            "llm_agents_runtime_enabled": False,
            "ingested_document_ids": ingested_docs,
        }

        if uid is not None and ref_price is not None:
            i_spec = InstrumentRiskSpec(
                instrument_uid=uid,
                sector="research_shadow",
                lot_size=1,
                tick=Decimal("0.01"),
            )
            r_ctx = build_pretrade_context_from_db(
                engine,
                account_id=args.account_id,
                instrument_spec=i_spec,
                ref_price=ref_price,
                now=now,
                autonomy=AutonomyLevel.L1,
            )
            kernel = RiskKernel(limits)
            wal = PostgresWalStore(engine, limits=limits, clock=clock)
            max_entry = ref_price * Decimal("1.02")
            news_rep = asyncio.run(
                pipeline.run_news_shadow_cycle(
                    instrument_uid=uid,
                    ticker=args.ticker,
                    class_code=args.class_code,
                    strategy_id=args.strategy_id,
                    code_version=args.llm_model_version,
                    ref_price=ref_price,
                    max_entry_price=max_entry,
                    risk_budget_rub=Decimal("10000"),
                    as_of=now,
                    trusted_now=now,
                    risk_context=r_ctx,
                    kernel=kernel,
                    wal_store=wal,
                    query=args.query,
                    allowed_instruments={uid: (args.ticker, args.class_code)},
                    autonomy=AutonomyLevel.L2,
                )
            )
            summary["news_shadow_cycle"] = {
                "status": news_rep.status,
                "rejected_codes": news_rep.rejected_codes,
                "dedup_dropped_count": news_rep.dedup_dropped_count,
                "gateway_hits_count": news_rep.gateway_hits_count,
                "pit_documents_loaded": news_rep.pit_documents_loaded,
                "shadow_receipt": news_rep.shadow_receipt,
            }
            summary["shadow_safety_ok"] = news_rep.shadow_receipt is None or (
                news_rep.shadow_receipt["approved"] is False
                and news_rep.shadow_receipt["autonomy"] == "L1"
                and news_rep.shadow_receipt["qty_lots"] == 0
            )
        else:
            summary["news_shadow_cycle"] = {
                "skipped_reason": "instrument_uid not found in DB instruments and --instrument-uid not given",
            }

        if args.with_fundamentals:
            try:
                docs_rows = load_docs_for_fundamentals_sync(gateway, now)
                if docs_rows:
                    from moex_agent.agents.fundamentals import FundamentalDocInput

                    docs_in = [
                        FundamentalDocInput(
                            document_id=d["document_id"],
                            text=d["text"],
                            ingested_ts=datetime.fromisoformat(d["ingested_ts"]),
                        )
                        for d in docs_rows
                    ]
                    f_rep = asyncio.run(
                        pipeline.run_fundamentals(ticker=args.ticker, data_asof=now, docs=docs_in)
                    )
                    summary["fundamentals"] = {
                        "verified_quotes_count": f_rep.verified_quotes_count,
                        "facts_count": len(f_rep.facts),
                    }
            except Exception as exc:
                summary["fundamentals_error"] = {
                    "type": type(exc).__name__,
                    "code": getattr(exc, "code", ""),
                }

        risk_out = asyncio.run(
            pipeline.run_risk_report(
                RiskNumbersBlock(
                    scope_label="PHASE2_SHADOW",
                    nav_rub=Decimal("1000000"),
                    pnl_rub=Decimal("0"),
                    pnl_pct=Decimal("0"),
                    max_drawdown_pct=Decimal("0"),
                    fees_rub=Decimal("0"),
                    open_positions_count=0,
                    unresolved_incidents_count=0,
                    kill_switch_mode=KillSwitchMode.NORMAL,
                )
            )
        )
        summary["risk_report"] = {
            "text": risk_out.text,
            "comment_source": risk_out.comment_source,
            "llm_attempted": risk_out.llm_attempted,
            "llm_rejected_code": risk_out.llm_rejected_code,
        }

        if args.with_postmortem:
            try:
                from moex_agent.agents.postmortem import PostMortemPolicy

                pm_policy = PostMortemPolicy(
                    allowed_param_ranges={
                        "rsi_period": (Decimal("2"), Decimal("21"), True),
                        "atr_period": (Decimal("5"), Decimal("28"), True),
                        "trend_sma_window": (Decimal("8"), Decimal("60"), True),
                    },
                    max_hypotheses=3,
                )
                pm_res = asyncio.run(
                    pipeline.register_postmortem_hypotheses(
                        metrics_text="sharpe_oos=-0.209 max_drawdown_pct=12.5",
                        observed_failures=["IS_SHARPE_NOT_POSITIVE"],
                        policy=pm_policy,
                        dataset_hash=args.dataset_hash,
                        base_experiment_family="phase2_pm",
                        strategy_id=args.strategy_id,
                        code_version=args.llm_model_version,
                    )
                )
                summary["postmortem"] = pm_res
            except Exception as exc:
                summary["postmortem_error"] = {
                    "type": type(exc).__name__,
                    "code": getattr(exc, "code", ""),
                }

        with engine.connect() as conn:
            counts = conn.execute(
                text(
                    "SELECT"
                    " (SELECT count(*) FROM orders WHERE account_id = :a),"
                    " (SELECT count(*) FROM order_intents WHERE account_id = :a),"
                    " (SELECT count(*) FROM signals WHERE strategy_id = :s),"
                    " (SELECT count(*) FROM risk_decisions rd JOIN signals s ON s.signal_id = rd.signal_id WHERE s.strategy_id = :s)"
                ),
                {"a": args.account_id, "s": args.strategy_id},
            ).one()
            audit_rows = conn.execute(
                text(
                    "SELECT occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash"
                    " FROM audit_log ORDER BY audit_seq"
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
        summary["db_counts"] = {
            "orders_for_account": int(counts[0]),
            "order_intents_for_account": int(counts[1]),
            "signals_for_strategy": int(counts[2]),
            "risk_decisions_for_strategy": int(counts[3]),
        }
        summary["audit_chain_verified"] = True
        print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
        return 0
    except Exception as exc:
        safe = str(exc)
        if api_key_for_mask:
            safe = safe.replace(api_key_for_mask, "***")
        print(f"Ошибка Phase 2 CLI ({type(exc).__name__}): {safe[:500]}", file=sys.stderr)
        return 3
    finally:
        engine.dispose()


def load_docs_for_fundamentals_sync(
    gateway: ResearchGateway, now: datetime
) -> list[dict[str, Any]]:
    res = asyncio.run(
        gateway.call_tool(
            agent_id="fundamentals-pipeline",
            tool="search_documents_pit",
            arguments={
                "query": "выручка EBITDA чистая прибыль дивиденды",
                "as_of": now.isoformat(),
                "limit": 5,
            },
        )
    )
    if not res.ok or not res.result:
        return []
    ids = [str(h["document_id"]) for h in res.result.get("hits", [])]
    if not ids:
        return []
    dres = asyncio.run(
        gateway.call_tool(
            agent_id="fundamentals-pipeline",
            tool="get_documents_by_ids_pit",
            arguments={"document_ids": ids, "as_of": now.isoformat()},
        )
    )
    if not dres.ok or not dres.result:
        return []
    return list(dres.result.get("documents", []))


if __name__ == "__main__":
    raise SystemExit(main())
