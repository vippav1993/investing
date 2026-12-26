"""Self-contained offline verification of Phase 2 research/shadow contours on an isolated temp DB.

Usage (local or inside container with PostgreSQL reachable):
  POSTGRES_USER=... POSTGRES_PASSWORD=... OWNER_DB_HOST=db OWNER_DB_PORT=5432 \
    python scripts/verify_phase2_offline_demo.py

Safety and honesty contract:
- Creates ONLY its own temporary database (`moex_p2demo_<hex>`) and two temporary NOSUPERUSER roles
  (app role for Alembic + application, read-only role `moex_agent_ro` analogue for `ResearchGateway`).
- Requires the connecting owner role to have CREATEDB and CREATEROLE (refuses cleanly with rc=2 otherwise).
- NEVER runs Alembic, INSERT or UPDATE against the main/application database; verifies before/after
  row counts (`documents`, `orders`, `order_intents`) of the main DB are unchanged.
- LLM answers are produced by a deterministic local stub (labelled explicitly
  `DETERMINISTIC_LOCAL_STUB_NOT_EXTERNAL_LLM`) and `httpx.MockTransport` — NO external LLM is called and
  NO real API key is used or required.
- Drops the temporary DB and both roles in `finally` and verifies their absence from `pg_database` and
  `pg_roles` before printing the final JSON report. Exit code 0 iff `ok` and cleanup verified.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine, make_url

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.agents.fundamentals import (  # noqa: E402
    FundamentalDocInput,
    FundamentalFactError,
)
from moex_agent.agents.llm_policy import LlmModelSpec  # noqa: E402
from moex_agent.agents.postmortem import PostMortemError, PostMortemPolicy  # noqa: E402
from moex_agent.agents.risk_report import (  # noqa: E402
    RiskNumbersBlock,
    numeric_literals_counter,
    render_risk_numbers_block,
)
from moex_agent.core.audit import verify_audit_chain  # noqa: E402
from moex_agent.core.enums import AutonomyLevel, KillSwitchMode  # noqa: E402
from moex_agent.core.time import SystemClock  # noqa: E402
from moex_agent.execution.wal_store import PostgresWalStore  # noqa: E402
from moex_agent.research.documents_store import (  # noqa: E402
    load_documents_pit_by_ids,
    save_document,
)
from moex_agent.research.gateway import ResearchGateway  # noqa: E402
from moex_agent.research.llm_gateway import LlmBudgetExceededError, LlmGateway  # noqa: E402
from moex_agent.research.pipeline import (  # noqa: E402
    Phase2ResearchPipeline,
    build_pretrade_context_from_db,
)
from moex_agent.risk.kernel import InstrumentRiskSpec, RiskKernel  # noqa: E402
from moex_agent.risk.limits import default_risk_limits, load_risk_limits  # noqa: E402


def _check(cond: bool, label: str, failures: list[str]) -> None:
    if not cond:
        failures.append(label)


def _sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    for obj in (exc, orig):
        if obj is None:
            continue
        code = getattr(obj, "sqlstate", None) or getattr(obj, "pgcode", None)
        if code:
            return str(code)
    return None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Phase 2 isolated offline verification demo")
    p.add_argument("--owner-database-url-env", default="OWNER_DATABASE_URL")
    p.add_argument("--db-host", default=os.environ.get("OWNER_DB_HOST", "127.0.0.1"))
    p.add_argument("--db-port", type=int, default=int(os.environ.get("OWNER_DB_PORT", "5432")))
    p.add_argument("--db-user", default=os.environ.get("POSTGRES_USER", ""))
    p.add_argument("--db-password", default=os.environ.get("POSTGRES_PASSWORD", ""))
    p.add_argument("--db-name", default=os.environ.get("POSTGRES_DB", "moex"))
    return p


def _resolve_owner_url(args: argparse.Namespace) -> URL:
    raw_env = os.environ.get(args.owner_database_url_env, "").strip()
    if raw_env:
        return make_url(raw_env).set(database="postgres")
    user = args.db_user.strip()
    if not user or not args.db_password:
        raise RuntimeError(
            "Задайте POSTGRES_USER и POSTGRES_PASSWORD в env либо OWNER_DATABASE_URL для владельца БД."
        )
    return URL.create(
        drivername="postgresql+psycopg",
        username=user,
        password=args.db_password,
        host=args.db_host,
        port=int(args.db_port),
        database="postgres",
    )


def _sa_url(base: URL, dbname: str, *, user: str | None = None, password: str | None = None) -> str:
    u = base.set(database=dbname)
    if user is not None:
        u = u.set(username=user, password=password)
    return u.render_as_string(hide_password=False)


def _psycopg_dsn(url_str: str) -> str:
    prefix = "postgresql+psycopg://"
    if url_str.startswith(prefix):
        return "postgresql://" + url_str[len(prefix) :]
    return url_str


def _main_counts(main_engine: Engine) -> dict[str, int]:
    with main_engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT"
                " (SELECT count(*) FROM documents),"
                " (SELECT count(*) FROM orders),"
                " (SELECT count(*) FROM order_intents)"
            )
        ).one()
    return {"documents": int(row[0]), "orders": int(row[1]), "order_intents": int(row[2])}


def _verify_audit_sync(engine: Engine) -> int:
    with engine.connect() as conn:
        rows = conn.execute(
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
            for r in rows
        ]
    )
    return len(rows)


def _signal_payload(doc_id: str, model_version: str) -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "signal_id": str(uuid4()),
        "strategy_id": "llm_phase2_demo",
        "code_version": model_version,
        "source": "LLM_AGENT",
        "instrument_uid": "uid-demo-sber",
        "ticker": "SBER",
        "class_code": "TQBR",
        "direction": "LONG",
        "horizon_seconds": 3600,
        "generated_at": now.isoformat(),
        "data_asof": (now - timedelta(seconds=5)).isoformat(),
        "valid_until": (now + timedelta(minutes=15)).isoformat(),
        "ref_price": "100",
        "max_entry_price": "102",
        "risk_budget_rub": "10000",
        "invalidation_price": "95",
        "confidence": 0.5,
        "evidence_refs": [doc_id],
    }


def _run_demo_on_demo_db(
    *,
    app_e: Engine,
    ro_e: Engine,
    clock: SystemClock,
    failures: list[str],
) -> dict[str, Any]:
    out: dict[str, Any] = {}

    try:
        with ro_e.connect() as conn:
            conn.execute(text("SELECT count(*) FROM audit_log")).scalar_one()
        ro_read_audit_denied = False
    except Exception as exc:
        ro_read_audit_denied = _sqlstate(exc) == "42501"

    try:
        with ro_e.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO documents (document_id, source, source_url, content_text,"
                    " content_hash, ingested_ts, available_ts) VALUES (:d, 'x', 'x', 'x', :h, now(), now())"
                ),
                {"d": uuid4(), "h": "a" * 64},
            )
        ro_insert_doc_denied = False
    except Exception as exc:
        ro_insert_doc_denied = _sqlstate(exc) == "42501"

    _check(ro_read_audit_denied, "ro_cannot_read_audit_failed", failures)
    _check(ro_insert_doc_denied, "ro_cannot_insert_documents_failed", failures)
    out["ro_cannot_read_audit"] = ro_read_audit_denied
    out["ro_cannot_insert_documents"] = ro_insert_doc_denied

    gateway = ResearchGateway(read_engine=ro_e, audit_engine=app_e)
    catalog = gateway.tool_catalog()
    _check(
        len(catalog) == 4
        and all(c["inputSchema"].get("additionalProperties") is False for c in catalog),
        "gateway_catalog_not_4_strict_tools",
        failures,
    )

    async def forbidden_tool_check() -> str | None:
        r = await gateway.call_tool(
            agent_id="demo-agent", tool="place_order", arguments={"qty_lots": 1}
        )
        return r.error_code if not r.ok else "UNEXPECTED_OK"

    ft_code = asyncio.run(forbidden_tool_check())
    _check(ft_code == "GATEWAY_TOOL_NOT_ALLOWED", "gateway_forbidden_tool_failed", failures)
    out["forbidden_tool_error_code"] = ft_code

    doc_text = (
        "Официальная демонстрационная заметка offline-проверки (не рыночная рекомендация). "
        "Выручка за демонстрационный период составила 512,4 млрд руб, EBITDA достигла 180 млрд руб. "
        "Совет директоров рассмотрит вопрос о дивидендах в следующем месяце."
    )
    ing_at = clock.now() - timedelta(minutes=3)
    stored = save_document(
        app_e,
        source="offline-demo-stub",
        source_url="local://offline-demo/stub-doc-1",
        content_text=doc_text,
        ingested_ts=ing_at,
        published_ts=ing_at - timedelta(minutes=1),
        title="Демо-документ offline проверки",
        tickers=["SBER"],
    )
    fut_stored = save_document(
        app_e,
        source="offline-demo-stub-future",
        source_url="local://offline-demo/future-doc",
        content_text="Будущий демонстрационный документ о дивидендах и выручке, недоступный на срез.",
        ingested_ts=clock.now() + timedelta(hours=2),
        tickers=["SBER"],
    )
    doc_id_str = str(stored.document_id)
    fut_id_str = str(fut_stored.document_id)
    as_of = clock.now()

    async def pit_checks() -> tuple[int, int, int, int]:
        s = await gateway.call_tool(
            agent_id="demo-agent",
            tool="search_documents_pit",
            arguments={
                "query": "выручка дивиденды",
                "as_of": as_of.isoformat(),
                "tickers": ["SBER"],
            },
        )
        b = await gateway.call_tool(
            agent_id="demo-agent",
            tool="get_documents_by_ids_pit",
            arguments={"document_ids": [doc_id_str, fut_id_str], "as_of": as_of.isoformat()},
        )
        s_cnt = int(s.result["count"]) if s.ok and s.result else -1
        s_future = (
            sum(1 for h in s.result["hits"] if h["document_id"] == fut_id_str)
            if s.ok and s.result
            else -1
        )
        b_ret = int(b.result["returned_count"]) if b.ok and b.result else -1
        b_total = int(b.result["requested_count"]) if b.ok and b.result else -1
        return s_cnt, s_future, b_ret, b_total

    s_cnt, s_future, b_ret, b_total = asyncio.run(pit_checks())
    _check(
        s_cnt == 1 and s_future == 0 and b_ret == 1 and b_total == 2, "pit_filter_failed", failures
    )
    out["pit_check"] = {
        "search_count_at_asof": s_cnt,
        "future_docs_in_search": s_future,
        "by_ids_returned": b_ret,
        "by_ids_requested": b_total,
    }

    async def local_stub_llm(messages: list[dict[str, str]]) -> str:
        sys_text = messages[0]["content"] if messages else ""
        if "FundamentalsAgent" in sys_text:
            return json.dumps(
                {
                    "facts": [
                        {
                            "metric": "revenue",
                            "value": "512.4",
                            "unit": "RUB_BN",
                            "period_label": "DEMO",
                            "document_id": doc_id_str,
                            "quote": "Выручка за демонстрационный период составила 512,4 млрд руб",
                        },
                        {
                            "metric": "ebitda",
                            "value": "180",
                            "unit": "RUB_BN",
                            "period_label": "DEMO",
                            "document_id": doc_id_str,
                            "quote": "EBITDA достигла 180 млрд руб",
                        },
                    ],
                    "summary_ru": "Демонстрационные цифры взяты дословно из цитат.",
                },
                ensure_ascii=False,
            )
        if "PostMortemAgent" in sys_text:
            return json.dumps(
                {
                    "hypotheses": [
                        {
                            "title": "Демо-гипотеза удлинения периода RSI",
                            "hypothesis": "Проверка гипотезы удлинения RSI в DEV без влияния на торговлю",
                            "experiment_family_suffix": "demo_rsi_12",
                            "params": {"rsi_period": 12},
                            "expected_metric": "sharpe_oos",
                            "direction": "increase",
                        }
                    ]
                },
                ensure_ascii=False,
            )
        if "RiskReporter" in sys_text:
            return "Проверьте риск с поправкой на 99 процентов"
        return json.dumps(_signal_payload(doc_id_str, "phase2demo-v1"), ensure_ascii=False)

    pipeline = Phase2ResearchPipeline(
        trusted_engine=app_e,
        gateway=gateway,
        llm_complete=local_stub_llm,
        clock=clock,
    )

    limits_path = ROOT / "config" / "risk_limits.yaml"
    limits = load_risk_limits(limits_path) if limits_path.is_file() else default_risk_limits()
    kernel = RiskKernel(limits)
    wal = PostgresWalStore(app_e, limits=limits, clock=clock)
    i_spec = InstrumentRiskSpec(
        instrument_uid="uid-demo-sber", sector="demo", lot_size=1, tick=Decimal("0.01")
    )
    now = clock.now()
    r_ctx = build_pretrade_context_from_db(
        app_e,
        account_id="ACC-PHASE2-DEMO",
        instrument_spec=i_spec,
        ref_price=Decimal("100"),
        now=now,
        autonomy=AutonomyLevel.L1,
    )
    news_rep = asyncio.run(
        pipeline.run_news_shadow_cycle(
            instrument_uid="uid-demo-sber",
            ticker="SBER",
            class_code="TQBR",
            strategy_id="llm_phase2_demo",
            code_version="phase2demo-v1",
            ref_price=Decimal("100"),
            max_entry_price=Decimal("102"),
            risk_budget_rub=Decimal("10000"),
            as_of=now,
            trusted_now=now,
            risk_context=r_ctx,
            kernel=kernel,
            wal_store=wal,
            query="выручка дивиденды",
            allowed_instruments={"uid-demo-sber": ("SBER", "TQBR")},
            autonomy=AutonomyLevel.L2,
        )
    )
    rec = news_rep.shadow_receipt or {}
    _check(news_rep.status == "SIGNAL_READY", "shadow_cycle_not_signal_ready", failures)
    _check(
        rec.get("approved") is False and rec.get("autonomy") == "L1" and rec.get("qty_lots") == 0,
        "shadow_receipt_not_l1_unapproved",
        failures,
    )
    out["news_shadow_cycle"] = {
        "status": news_rep.status,
        "dedup_dropped_count": news_rep.dedup_dropped_count,
        "shadow_receipt": news_rep.shadow_receipt,
    }

    f_docs_rows = load_documents_pit_by_ids(app_e, document_ids=[doc_id_str], as_of=clock.now())
    f_docs = [
        FundamentalDocInput(document_id=d.document_id, text=d.text, ingested_ts=d.ingested_ts)
        for d in f_docs_rows
    ]
    f_rep = asyncio.run(
        pipeline.run_fundamentals(ticker="SBER", data_asof=clock.now(), docs=f_docs)
    )
    _check(f_rep.verified_quotes_count == 2, "fundamentals_positive_not_verified", failures)

    async def hallucinating_llm(_m: list[dict[str, str]]) -> str:
        raw = json.loads(
            await local_stub_llm([{"role": "system", "content": "Ты FundamentalsAgent."}])
        )
        raw["facts"][0]["value"] = "999.9"
        return json.dumps(raw, ensure_ascii=False)

    hall_pipeline = Phase2ResearchPipeline(
        trusted_engine=app_e, gateway=gateway, llm_complete=hallucinating_llm, clock=clock
    )
    hall_code: str | None = None
    try:
        asyncio.run(
            hall_pipeline.run_fundamentals(ticker="SBER", data_asof=clock.now(), docs=f_docs)
        )
    except FundamentalFactError as exc:
        hall_code = exc.code
    _check(hall_code == "FACT_VALUE_NOT_IN_QUOTE", "hallucinated_number_not_rejected", failures)
    out["fundamentals"] = {
        "verified_quotes_count": f_rep.verified_quotes_count,
        "hallucinated_value_rejection_code": hall_code,
    }

    r_block = RiskNumbersBlock(
        scope_label="PHASE2_DEMO",
        nav_rub=Decimal("1000000"),
        pnl_rub=Decimal("-1250.50"),
        pnl_pct=Decimal("-0.125"),
        max_drawdown_pct=Decimal("2.5"),
        fees_rub=Decimal("150"),
        open_positions_count=0,
        unresolved_incidents_count=0,
        kill_switch_mode=KillSwitchMode.NORMAL,
    )
    r_out = asyncio.run(pipeline.run_risk_report(r_block))
    nums_equal = numeric_literals_counter(r_out.text) == numeric_literals_counter(
        render_risk_numbers_block(r_block)
    )
    _check(
        r_out.comment_source == "deterministic_template" and nums_equal,
        "risk_number_invariance_failed",
        failures,
    )
    out["risk_report"] = {
        "comment_source": r_out.comment_source,
        "llm_rejected_code": r_out.llm_rejected_code,
        "numbers_counter_invariant": nums_equal,
    }

    pm_policy = PostMortemPolicy(
        allowed_param_ranges={"rsi_period": (Decimal("2"), Decimal("21"), True)},
        max_hypotheses=3,
    )
    pm_res = asyncio.run(
        pipeline.register_postmortem_hypotheses(
            metrics_text="sharpe_oos=-0.21 (синтетический демо-пример)",
            observed_failures=["DEMO_FAILURE_CODE"],
            policy=pm_policy,
            dataset_hash="0" * 64,
            base_experiment_family="phase2_demo_pm",
            strategy_id="llm_phase2_demo",
            code_version="phase2demo-v1",
        )
    )

    async def evil_pm_llm(_m: list[dict[str, str]]) -> str:
        return json.dumps(
            {
                "hypotheses": [
                    {
                        "title": "Попытка поднять плечо",
                        "hypothesis": "Попытка изменить запрещённый параметр плеча стратегии",
                        "experiment_family_suffix": "evil_lev_1",
                        "params": {"leverage": 10},
                        "expected_metric": "sharpe_oos",
                        "direction": "increase",
                    }
                ]
            },
            ensure_ascii=False,
        )

    evil_pm_pl = Phase2ResearchPipeline(
        trusted_engine=app_e, gateway=gateway, llm_complete=evil_pm_llm, clock=clock
    )
    evil_pm_code: str | None = None
    try:
        asyncio.run(
            evil_pm_pl.register_postmortem_hypotheses(
                metrics_text="m",
                observed_failures=[],
                policy=pm_policy,
                dataset_hash="0" * 64,
                base_experiment_family="phase2_demo_pm",
                strategy_id="llm_phase2_demo",
                code_version="phase2demo-v1",
            )
        )
    except PostMortemError as exc:
        evil_pm_code = exc.code

    with app_e.connect() as conn:
        n_trials_final = int(
            conn.execute(text("SELECT count(*) FROM experiment_trials")).scalar_one()
        )
        lockbox_rows = int(conn.execute(text("SELECT count(*) FROM lockbox_openings")).scalar_one())
    _check(
        pm_res["registered_count"] == 1
        and n_trials_final == 1
        and lockbox_rows == 0
        and evil_pm_code == "PARAM_FORBIDDEN_RISK_OR_SYSTEM_SCOPE",
        "postmortem_trials_or_lockbox_guard_failed",
        failures,
    )
    out["postmortem"] = {
        "registered_count": pm_res["registered_count"],
        "n_trials_sql_count": n_trials_final,
        "lockbox_openings_count": lockbox_rows,
        "leverage_rejection_code": evil_pm_code,
    }

    spec = LlmModelSpec(
        provider="openai_compatible",
        model_id="demo-stub-model",
        model_version="demo-model-ver-1",
        api_base_url="https://llm-demo.invalid/v1",
        input_rub_per_mtok=Decimal("100"),
        output_rub_per_mtok=Decimal("300"),
    )
    llm_http_calls: list[str] = []

    def mock_llm_handler(request: httpx.Request) -> httpx.Response:
        llm_http_calls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": '{"stub_reply":"ok"}'}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            },
        )

    async def llm_budget_and_replay() -> dict[str, Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock_llm_handler)) as client:
            live_gw = LlmGateway(
                app_e,
                model=spec,
                api_key=SecretStr("demo-local-not-real-key"),
                monthly_budget_rub=Decimal("3000.00"),
                cassette_set="phase2-demo-llm",
                http_client=client,
            )
            msgs = [{"role": "user", "content": "Демонстрационный запрос для записи кассеты"}]
            live_res = await live_gw.complete(msgs)
            calls_after_live = len(llm_http_calls)

            replay_gw = LlmGateway(
                app_e,
                model=spec,
                cassette_set="phase2-demo-llm",
                replay_only=True,
                http_client=client,
            )
            rep_res = await replay_gw.complete(msgs)
            calls_after_replay = len(llm_http_calls)

            with app_e.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO llm_usage_ledger"
                        " (usage_id, trace_id, provider, model, model_version, prompt_tokens,"
                        " completion_tokens, cost_rub, is_backtest, called_at)"
                        " VALUES (:u, 'demo-budget-fill', :pr, :m, :mv, 1000000, 1000000, :cost,"
                        " FALSE, now())"
                    ),
                    {
                        "u": uuid4(),
                        "pr": spec.provider,
                        "m": spec.model_id,
                        "mv": spec.model_version,
                        "cost": Decimal("2999.80") - live_res.cost_rub,
                    },
                )
            blocked_code: str | None = None
            try:
                await live_gw.complete(
                    [{"role": "user", "content": "Новый запрос после исчерпания бюджета"}]
                )
            except LlmBudgetExceededError as exc:
                blocked_code = exc.code
            return {
                "live_cost_rub": format(live_res.cost_rub, "f"),
                "replay_from_cassette": rep_res.from_cassette,
                "replay_cost_rub": format(rep_res.cost_rub, "f"),
                "http_calls_for_live_plus_replay": calls_after_replay,
                "replay_added_http_calls": calls_after_replay - calls_after_live,
                "budget_stop_code": blocked_code,
                "http_calls_at_budget_stop_total": len(llm_http_calls),
            }

    llm_out = asyncio.run(llm_budget_and_replay())
    _check(
        llm_out["replay_from_cassette"] is True
        and llm_out["replay_added_http_calls"] == 0
        and llm_out["budget_stop_code"] == "LLM_MONTHLY_BUDGET_EXCEEDED"
        and llm_out["http_calls_at_budget_stop_total"] == 1,
        "llm_gateway_replay_or_budget_guard_failed",
        failures,
    )
    out["llm_gateway_offline_checks"] = llm_out

    with app_e.connect() as conn:
        row = conn.execute(
            text(
                "SELECT"
                " (SELECT count(*) FROM signals),"
                " (SELECT count(*) FROM risk_decisions WHERE approved = FALSE AND autonomy = 'L1'),"
                " (SELECT count(*) FROM orders),"
                " (SELECT count(*) FROM order_intents),"
                " (SELECT count(*) FROM autonomy_approvals),"
                " (SELECT mode FROM kill_switch_state WHERE id = 1)"
            )
        ).one()
        db_revision = str(
            conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        )
    n_signals, n_l1_dec, n_orders, n_intents, n_appr, ks_mode = (
        int(row[0]),
        int(row[1]),
        int(row[2]),
        int(row[3]),
        int(row[4]),
        str(row[5]),
    )
    _check(
        n_signals == 1
        and n_l1_dec == 1
        and n_orders == 0
        and n_intents == 0
        and n_appr == 0
        and ks_mode == "NORMAL",
        "shadow_db_order_or_kill_switch_invariant_failed",
        failures,
    )
    out["db_counts_in_demo_db"] = {
        "signals": n_signals,
        "l1_unapproved_risk_decisions": n_l1_dec,
        "orders": n_orders,
        "order_intents": n_intents,
        "autonomy_approvals": n_appr,
        "kill_switch_mode": ks_mode,
    }
    audit_n = _verify_audit_sync(app_e)
    out["audit_chain_verified"] = True
    out["audit_rows_verified"] = audit_n
    out["db_revision"] = db_revision
    return out


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    failures: list[str] = []
    summary: dict[str, Any] = {
        "demo": "phase2_offline_isolated_verification",
        "llm_answer_origin": "DETERMINISTIC_LOCAL_STUB_NOT_EXTERNAL_LLM",
        "external_llm_called": False,
        "external_network_called": False,
        "live_trading_enabled": False,
        "llm_agents_runtime_enabled": False,
        "ml_models_enabled": False,
    }

    clock = SystemClock()
    base_url = _resolve_owner_url(args)
    admin_dsn = _psycopg_dsn(_sa_url(base_url, "postgres"))
    owner_password = base_url.password or ""

    suffix = uuid4().hex[:10]
    demo_db = f"moex_p2demo_{suffix}"
    app_role = f"moex_p2app_{suffix}"
    ro_role = f"moex_p2ro_{suffix}"
    app_password = f"AppPass{uuid4().hex}{uuid4().hex}"
    ro_password = f"RoPass{uuid4().hex}{uuid4().hex}"

    main_db = str(args.db_name)
    engines: list[Engine] = []
    main_before: dict[str, int] | None = None
    main_after: dict[str, int] | None = None

    try:
        with (
            psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as admin,
            admin.cursor() as cur,
        ):
            cur.execute(
                "SELECT rolsuper, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname = current_user"
            )
            r_priv = cur.fetchone()
        if r_priv is None or not (r_priv[0] or (r_priv[1] and r_priv[2])):
            summary["ok"] = False
            summary["error_code"] = "OWNER_ROLE_MISSING_CREATEDB_OR_CREATEROLE"
            summary["hint_ru"] = (
                "Нужен владелец БД с правами CREATEDB и CREATEROLE (например, POSTGRES_USER из .env). "
                "Скрипт создаёт только свою временную БД и временные роли и удаляет их в конце."
            )
            print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
            return 2

        # Verify main DB is reachable before starting (read-only).
        main_engine = create_engine(_sa_url(base_url, main_db), pool_pre_ping=True)
        engines.append(main_engine)
        main_before = _main_counts(main_engine)

        with psycopg.connect(admin_dsn, autocommit=True) as admin, admin.cursor() as cur:
            cur.execute(
                sql.SQL(
                    "CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD {}"
                ).format(sql.Identifier(app_role), sql.Literal(app_password))
            )
            cur.execute(
                sql.SQL(
                    "CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD {}"
                ).format(sql.Identifier(ro_role), sql.Literal(ro_password))
            )
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(demo_db)))

        owner_demo_url = _sa_url(base_url, demo_db)
        env = dict(os.environ)
        env["DATABASE_URL"] = owner_demo_url
        env["APP_DB_USER"] = app_role
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        _check(proc.returncode == 0, f"alembic_upgrade_failed_rc_{proc.returncode}", failures)
        if proc.returncode != 0:
            summary["demo_db_results"] = {"alembic_stderr_tail": proc.stderr[-600:]}
        else:
            with (
                psycopg.connect(_psycopg_dsn(owner_demo_url), autocommit=True) as dconn,
                dconn.cursor() as cur,
            ):
                cur.execute(
                    sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(ro_role))
                )
                cur.execute(
                    sql.SQL(
                        "GRANT SELECT ON documents, bars, macro_observations,"
                        " instrument_params_history, instruments TO {}"
                    ).format(sql.Identifier(ro_role))
                )

            app_e = create_engine(
                _sa_url(base_url, demo_db, user=app_role, password=app_password), pool_pre_ping=True
            )
            ro_e = create_engine(
                _sa_url(base_url, demo_db, user=ro_role, password=ro_password), pool_pre_ping=True
            )
            engines.extend([app_e, ro_e])
            summary["demo_db_results"] = _run_demo_on_demo_db(
                app_e=app_e, ro_e=ro_e, clock=clock, failures=failures
            )
            main_after = _main_counts(main_engine)
            summary["main_db_counts_before"] = main_before
            summary["main_db_counts_after"] = main_after
            summary["main_db_untouched"] = main_before == main_after
            _check(main_before == main_after, "main_database_changed", failures)
    except Exception as exc:
        msg = str(exc)
        if owner_password:
            msg = msg.replace(owner_password, "***")
        summary["fatal_error_type"] = type(exc).__name__
        summary["fatal_error_message"] = msg[:500]
        failures.append("fatal_exception")
    finally:
        for e in engines:
            try:
                e.dispose()
            except Exception as exc:
                print(f"Engine dispose warning ({type(exc).__name__})", file=sys.stderr)

        cleanup_ok = True
        try:
            with (
                psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as admin,
                admin.cursor() as cur,
            ):
                cur.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        sql.Identifier(demo_db)
                    )
                )
                cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(app_role)))
                cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(ro_role)))
                cur.execute(
                    "SELECT"
                    " (SELECT count(*) FROM pg_database WHERE datname = %s),"
                    " (SELECT count(*) FROM pg_roles WHERE rolname IN (%s, %s))",
                    (demo_db, app_role, ro_role),
                )
                left = cur.fetchone()
                cleanup_ok = left is not None and int(left[0]) == 0 and int(left[1]) == 0
                if not cleanup_ok:
                    failures.append("temp_db_or_roles_still_present_after_cleanup")
        except Exception as exc:
            cleanup_ok = False
            failures.append("cleanup_exception")
            summary["cleanup_error_type"] = type(exc).__name__

        summary["cleanup"] = {
            "temp_db_dropped": cleanup_ok,
            "temp_roles_dropped": cleanup_ok,
            "roles_verified_absent_in_pg_roles": cleanup_ok,
            "temp_db_verified_absent_in_pg_database": cleanup_ok,
        }
        summary["failures"] = failures
        summary["ok"] = not failures and cleanup_ok

    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return 0 if summary["ok"] else 4


if __name__ == "__main__":
    raise SystemExit(main())
