from __future__ import annotations

import asyncio
import re
import secrets
import time as time_mod
from collections.abc import AsyncIterator, Coroutine, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from datetime import date as date_type
from pathlib import Path
from typing import Annotated, Any, TypeVar, cast
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from moex_agent.analytics.daily_report import (
    build_daily_paper_report,
    render_daily_report_markdown,
)
from moex_agent.analytics.quant_service import (
    build_l2_from_bundle,
    build_overview_from_bundle,
    build_pipeline_from_bundle,
    build_risk_exposure_from_bundle,
    build_strategy_deep_from_bundle,
    load_quant_bundle,
)
from moex_agent.analytics.scenarios import build_scenarios_analytics
from moex_agent.analytics.serialization import api_dict
from moex_agent.analytics.service import (
    DirectionFilter,
    PostgresAnalyticsService,
    SourceFilter,
    TradeSort,
    TradeStatusFilter,
    build_scanner_item_payload,
    lightweight_context_payload,
)
from moex_agent.analytics.strategy_trio_report import (
    build_strategy_trio_report,
    build_trio_telegram_digest_ru,
    find_trio_accounts_config,
    load_trio_bindings_from_config,
    load_universe_summary_from_audit,
)
from moex_agent.analytics.trades import RegistryDataError
from moex_agent.api.quant_models import (
    QuantCandidateCreateRequest,
    QuantDeployConfirmRequest,
    QuantProposalCreateRequest,
    QuantProposalDecisionRequest,
)
from moex_agent.api.quant_support import (
    load_initial_cash_rub,
    make_exit_eval_factory,
    trio_max_hold_by_strategy,
)
from moex_agent.core.config import Settings
from moex_agent.core.logging import configure_logging, new_trace_id
from moex_agent.core.signal import Signal
from moex_agent.research.change_journal import (
    ProposalJournalError,
    create_proposal_db,
    decide_proposal_db,
    load_journal_events_sync,
    mark_deployed_db,
    reduce_journal_events,
    register_candidate_db,
)

_ResultT = TypeVar("_ResultT")

EXPECTED_ALEMBIC_REVISION = "0002_l2_ttl_180"
_STATIC_UI_DIR = Path(__file__).resolve().parent / "static"
_UI_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; font-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'; object-src 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
}

UNAUTHORIZED_REQUESTS = Counter(
    "moex_agent_unauthorized_requests_total",
    "Rejected API requests due to missing/invalid X-API-Key",
)
UNAUTHORIZED_ORDERS = Counter(
    "moex_agent_unauthorized_orders_total",
    "Unauthorized trading orders (must remain 0; no order endpoint exists in Phase 0)",
)


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings if settings is not None else Settings()
    configure_logging("INFO")
    logger = structlog.get_logger("moex_agent.api")

    engine: Engine = create_engine(
        cfg.database_url.get_secret_value(),
        pool_pre_ping=True,
        connect_args={"connect_timeout": 3},
        future=True,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.db_engine = engine
        yield
        engine.dispose()

    app = FastAPI(
        title="MOEX-Agent Internal API",
        version="0.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)
    expected_token = cfg.api_token.get_secret_value()

    def require_api_token(x_api_key: Annotated[str | None, Header()] = None) -> None:
        if x_api_key is None or not secrets.compare_digest(x_api_key, expected_token):
            UNAUTHORIZED_REQUESTS.inc()
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "moex-agent",
            "trading_env": cfg.trading_env.value,
            "live_trading_enabled": False,  # Phase 0 has no live order path at all.
        }

    @app.get("/readyz", response_model=None)
    async def readyz() -> Any:
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
                row = conn.execute(text("SELECT version_num FROM alembic_version")).fetchone()
                ks_row = conn.execute(
                    text("SELECT mode FROM kill_switch_state WHERE id = 1")
                ).fetchone()
            if row is None or ks_row is None:
                raise RuntimeError("Missing alembic_version or kill_switch_state singleton")
            revision = str(row[0])
            if revision != EXPECTED_ALEMBIC_REVISION:
                return JSONResponse(
                    status_code=503,
                    content={"status": "not_ready", "reason": "schema_revision_mismatch"},
                )
            return {
                "status": "ready",
                "schema_revision": revision,
                "kill_switch_mode": str(ks_row[0]),
            }
        except Exception:
            trace_id = new_trace_id()
            logger.error("readyz_failed", trace_id=trace_id)
            return JSONResponse(
                status_code=503,
                content={"status": "not_ready", "reason": "database_or_schema_unavailable"},
            )

    @app.get("/metrics", response_class=PlainTextResponse)
    async def metrics() -> PlainTextResponse:
        return PlainTextResponse(generate_latest().decode("utf-8"), media_type=CONTENT_TYPE_LATEST)

    @app.post("/internal/v1/signals/validate", dependencies=[Depends(require_api_token)])
    async def validate_signal_endpoint(payload: Mapping[str, Any]) -> dict[str, Any]:
        try:
            signal = Signal.model_validate(dict(payload))
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail=exc.errors(include_url=False, include_context=False),
            ) from exc
        logger.info("signal_validated", signal_id=str(signal.signal_id), source=signal.source.value)
        return {
            "valid": True,
            "signal_id": str(signal.signal_id),
            "ticker": signal.ticker,
            "class_code": signal.class_code,
            "direction": signal.direction.value,
            "executable_directly": False,
            "note": "Validation only in Phase 0. Execution requires Risk Kernel + L1/L2 downstream.",
        }

    analytics_service = PostgresAnalyticsService(
        engine,
        mark_stale_after_seconds=cfg.analytics_mark_stale_after_seconds,
        trading_env=cfg.trading_env.value,
        paper_window_started_at=cfg.paper_window_started_at,
    )
    app.state.settings = cfg
    app.state.analytics_service = analytics_service

    async def _run_analytics(call: Coroutine[Any, Any, _ResultT]) -> _ResultT:
        try:
            return await call
        except RegistryDataError as exc:
            trace_id = new_trace_id()
            logger.warning("analytics_data_incomplete", trace_id=trace_id, reason_code=exc.code)
            raise HTTPException(
                status_code=503,
                detail={"code": "analytics_data_incomplete", "reason_code": exc.code},
            ) from exc
        except Exception as exc:
            trace_id = new_trace_id()
            logger.error("analytics_unavailable", trace_id=trace_id, error_type=type(exc).__name__)
            raise HTTPException(status_code=503, detail={"code": "analytics_unavailable"}) from exc

    @app.get("/internal/v1/analytics/signals", dependencies=[Depends(require_api_token)])
    async def list_signals_analytics(
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
        offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
        ticker: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
        class_code: Annotated[str | None, Query(min_length=1, max_length=16)] = None,
        strategy_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
        source: SourceFilter | None = None,
        direction: DirectionFilter | None = None,
        risk_approved: bool | None = None,
        was_executed: bool | None = None,
        active_only: bool = False,
        signal_id: UUID | None = None,
    ) -> dict[str, Any]:
        return await _run_analytics(
            analytics_service.list_signals(
                limit=limit,
                offset=offset,
                ticker=ticker,
                class_code=class_code,
                strategy_id=strategy_id,
                source=source,
                direction=direction,
                risk_approved=risk_approved,
                was_executed=was_executed,
                active_only=active_only,
                signal_id=signal_id,
            )
        )

    @app.get(
        "/internal/v1/analytics/signals/{signal_id}",
        dependencies=[Depends(require_api_token)],
    )
    async def get_signal_analytics_chain(signal_id: UUID) -> dict[str, Any]:
        result = await _run_analytics(analytics_service.get_signal_chain(signal_id))
        if result is None:
            raise HTTPException(status_code=404, detail="signal_not_found")
        return result

    @app.get("/internal/v1/analytics/trades", dependencies=[Depends(require_api_token)])
    async def list_trades_analytics(
        account_id: Annotated[str, Query(min_length=1, max_length=64)],
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
        offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
        ticker: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
        class_code: Annotated[str | None, Query(min_length=1, max_length=16)] = None,
        status: TradeStatusFilter | None = None,
        signal_id: UUID | None = None,
        sort: TradeSort = "opened_at",
    ) -> dict[str, Any]:
        return await _run_analytics(
            analytics_service.list_trades(
                account_id=account_id,
                limit=limit,
                offset=offset,
                ticker=ticker,
                class_code=class_code,
                status=status,
                signal_id=signal_id,
                sort=sort,
            )
        )

    @app.get(
        "/internal/v1/analytics/trades/{cycle_id}",
        dependencies=[Depends(require_api_token)],
    )
    async def get_trade_analytics_detail(
        cycle_id: UUID,
        account_id: Annotated[str, Query(min_length=1, max_length=64)],
    ) -> dict[str, Any]:
        result = await _run_analytics(
            analytics_service.get_trade_detail(account_id=account_id, cycle_id=cycle_id)
        )
        if result is None:
            raise HTTPException(status_code=404, detail="trade_not_found")
        return result

    @app.get("/internal/v1/analytics/market/bars", dependencies=[Depends(require_api_token)])
    async def get_market_bars_analytics(
        instrument_uid: Annotated[str, Query(min_length=1, max_length=128)],
        timeframe: Annotated[str, Query(pattern=r"^\d+[smhd]$")] = "1m",
        limit: Annotated[int, Query(ge=1, le=2000)] = 300,
        source: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    ) -> dict[str, Any]:
        return await _run_analytics(
            analytics_service.list_bars(
                instrument_uid=instrument_uid,
                timeframe=timeframe,
                limit=limit,
                source=source,
            )
        )

    @app.get("/internal/v1/analytics/context", dependencies=[Depends(require_api_token)])
    async def get_context_analytics(
        include_scanner_details: Annotated[bool, Query()] = True,
    ) -> dict[str, Any]:
        data = await _run_analytics(analytics_service.get_context())
        if include_scanner_details:
            return data
        return lightweight_context_payload(data)

    @app.get(
        "/internal/v1/analytics/market/scanner-item",
        dependencies=[Depends(require_api_token)],
    )
    async def get_scanner_item_analytics(
        ticker: Annotated[str, Query(min_length=1, max_length=16)],
    ) -> dict[str, Any]:
        data = await _run_analytics(analytics_service.get_context())
        return build_scanner_item_payload(data, ticker)

    @app.get(
        "/internal/v1/analytics/market/fund-card",
        dependencies=[Depends(require_api_token)],
    )
    async def get_fund_card_analytics(
        ticker: Annotated[str, Query(min_length=1, max_length=16)],
    ) -> dict[str, Any]:
        return await _run_analytics(analytics_service.get_fund_card(ticker))

    @app.get("/internal/v1/analytics/portfolio", dependencies=[Depends(require_api_token)])
    async def get_portfolio_analytics(
        account_id: Annotated[str, Query(min_length=1, max_length=64)],
    ) -> dict[str, Any]:
        return await _run_analytics(analytics_service.get_portfolio(account_id=account_id))

    @app.get("/internal/v1/analytics/daily-report", dependencies=[Depends(require_api_token)])
    async def get_daily_paper_report_analytics(
        account_id: Annotated[str, Query(min_length=1, max_length=64)],
        report_date: Annotated[date_type | None, Query(alias="date")] = None,
        timezone_name: Annotated[
            str, Query(alias="timezone", min_length=1, max_length=64)
        ] = "Europe/Moscow",
    ) -> dict[str, Any]:
        if not account_id.strip():
            raise HTTPException(status_code=422, detail={"code": "account_id_blank"})
        try:
            tz = ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=422, detail={"code": "invalid_timezone"}) from exc
        resolved_date = report_date if report_date is not None else datetime.now(tz).date()
        slug = re.sub(r"[^A-Za-z0-9_.-]", "_", account_id)[:80] or "account"
        date_iso = resolved_date.isoformat()

        async def _build_report() -> dict[str, Any]:
            rep = await build_daily_paper_report(
                analytics_service,
                account_id=account_id,
                report_date=resolved_date,
                timezone_name=timezone_name,
            )
            return api_dict(
                {
                    "report": rep,
                    "markdown": render_daily_report_markdown(rep),
                    "markdown_filename": f"daily_report_{slug}_{date_iso}.md",
                    "json_filename": f"daily_report_{slug}_{date_iso}.json",
                }
            )

        return await _run_analytics(_build_report())

    @app.get("/internal/v1/analytics/scenarios", dependencies=[Depends(require_api_token)])
    async def get_scenarios_analytics(
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> dict[str, Any]:
        return await _run_analytics(build_scenarios_analytics(analytics_service, limit=limit))

    @app.get("/internal/v1/analytics/strategy-trio", dependencies=[Depends(require_api_token)])
    async def get_strategy_trio_analytics(
        report_date: Annotated[date_type | None, Query(alias="date")] = None,
        timezone_name: Annotated[
            str, Query(alias="timezone", min_length=1, max_length=64)
        ] = "Europe/Moscow",
    ) -> dict[str, Any]:
        try:
            tz = ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=422, detail={"code": "invalid_timezone"}) from exc
        resolved_date = report_date if report_date is not None else datetime.now(tz).date()

        def _sync_build() -> dict[str, Any]:
            cfg_path = find_trio_accounts_config()
            if cfg_path is None:
                return {
                    "configured": False,
                    "report_date": resolved_date.isoformat(),
                    "note_ru": "Маппинг трёх sandbox-счетов (config/sandbox_three_accounts.json) ещё не создан.",
                }
            bindings = load_trio_bindings_from_config(cfg_path)
            with engine.connect() as conn:
                uni = load_universe_summary_from_audit(conn)
                rep = build_strategy_trio_report(
                    conn,
                    bindings=bindings,
                    report_date=resolved_date,
                    timezone_name=timezone_name,
                    universe_summary=uni,
                )
            return {
                "configured": True,
                "report": rep,
                "digest_ru": build_trio_telegram_digest_ru(rep),
            }

        return await _run_analytics(asyncio.to_thread(_sync_build))

    # --- Quant evolution & terminal analytics (ADR-0024) ---
    # GET endpoints are strictly read-only (REPEATABLE READ read-only snapshot for bundle).
    # POST endpoints write ONLY to append-only `audit_log` via change_journal (never orders/risk limits).
    app.state.quant_bundle_cache = None  # tuple[float, dict[str, Any]] | None
    app.state.quant_result_cache = {}  # dict[tuple[str, str], dict[str, Any]] keyed by bundle as_of
    app.state.quant_journal_events_cache = None  # tuple[float, list[dict[str, Any]]] | None

    def _quant_bindings_and_cash() -> tuple[list[dict[str, Any]], Any] | None:
        cfg_path = find_trio_accounts_config()
        if cfg_path is None:
            return None
        bindings = load_trio_bindings_from_config(cfg_path)
        return bindings, load_initial_cash_rub()

    def _get_bundle_sync(force: bool = False) -> dict[str, Any]:
        cached = app.state.quant_bundle_cache
        now_m = time_mod.monotonic()
        if not force and cached is not None and (now_m - cached[0]) < 10.0:
            return cast(dict[str, Any], cached[1])
        bc = _quant_bindings_and_cash()
        if bc is None:
            raise RegistryDataError("TRIO_CONFIG_MISSING")
        bindings, init_cash = bc

        def _load() -> dict[str, Any]:
            with engine.connect() as raw_conn:
                conn = raw_conn.execution_options(
                    isolation_level="REPEATABLE READ", postgresql_readonly=True
                )
                with conn.begin():
                    return load_quant_bundle(
                        conn,
                        analytics_service,
                        bindings,
                        initial_cash_rub=init_cash,
                    )

        bundle = _load()
        app.state.quant_bundle_cache = (time_mod.monotonic(), bundle)
        return bundle

    def _get_journal_state_sync() -> dict[str, Any]:
        cached = app.state.quant_journal_events_cache
        now_m = time_mod.monotonic()
        if cached is not None and (now_m - cached[0]) < 5.0:
            events = cached[1]
        else:
            with engine.connect() as conn:
                events = load_journal_events_sync(conn)
            app.state.quant_journal_events_cache = (time_mod.monotonic(), events)
        return reduce_journal_events(events, datetime.now(UTC))

    def _invalidate_quant_caches() -> None:
        app.state.quant_bundle_cache = None
        app.state.quant_journal_events_cache = None
        app.state.quant_result_cache.clear()

    def _quant_post_error(exc: Exception, trace_id: str, op: str) -> HTTPException:
        if isinstance(exc, ProposalJournalError):
            return HTTPException(
                status_code=exc.http_status,
                detail={"code": exc.code, "message_ru": exc.message_ru},
            )
        if isinstance(exc, ValueError) and not isinstance(exc, RegistryDataError):
            msg = str(exc)
            return HTTPException(
                status_code=422,
                detail={"code": "quant_validation_error", "message_ru": msg[:500]},
            )
        logger.error(
            "quant_endpoint_failed", trace_id=trace_id, op=op, error_type=type(exc).__name__
        )
        return HTTPException(
            status_code=503,
            detail={
                "code": "quant_endpoint_unavailable",
                "message_ru": "Сервис квант-аналитики временно недоступен — попробуйте повторить запрос.",
            },
        )

    @app.get("/internal/v1/analytics/quant/overview", dependencies=[Depends(require_api_token)])
    async def get_quant_overview() -> dict[str, Any]:
        try:
            st = await asyncio.to_thread(_get_journal_state_sync)
            bundle = await asyncio.to_thread(_get_bundle_sync)
        except Exception as exc:
            trace_id = new_trace_id()
            if isinstance(exc, RegistryDataError) and exc.code == "TRIO_CONFIG_MISSING":
                return {
                    "configured": False,
                    "note_ru": "config/sandbox_three_accounts.json не найден.",
                }
            raise _quant_post_error(exc, trace_id, "quant_overview") from exc
        payload = build_overview_from_bundle(
            bundle, proposals_pending_count=int(st["stats"]["pending_now"])
        )
        payload["configured"] = True
        return api_dict(payload)

    @app.get(
        "/internal/v1/analytics/quant/strategy-deep", dependencies=[Depends(require_api_token)]
    )
    async def get_quant_strategy_deep(
        strategy_id: Annotated[str | None, Query(max_length=80)] = None,
        limit: Annotated[int, Query(ge=1, le=2000)] = 500,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> dict[str, Any]:
        try:
            bundle = await asyncio.to_thread(_get_bundle_sync)
        except Exception as exc:
            trace_id = new_trace_id()
            raise _quant_post_error(exc, trace_id, "quant_strategy_deep") from exc
        payload = build_strategy_deep_from_bundle(
            bundle, strategy_id=strategy_id, limit=limit, offset=offset
        )
        payload["configured"] = True
        return api_dict(payload)

    @app.get(
        "/internal/v1/analytics/quant/risk-exposure", dependencies=[Depends(require_api_token)]
    )
    async def get_quant_risk_exposure() -> dict[str, Any]:
        try:
            bundle = await asyncio.to_thread(_get_bundle_sync)
            max_hold = await asyncio.to_thread(trio_max_hold_by_strategy)
            exit_factory = make_exit_eval_factory()
            rc_key = ("risk_exposure", str(bundle["as_of"]))
            rc_store = app.state.quant_result_cache
            cached_res = rc_store.get(rc_key)
            if cached_res is not None:
                payload = cached_res
            else:
                payload = await asyncio.to_thread(
                    build_risk_exposure_from_bundle,
                    bundle,
                    evaluate_exit_factory=exit_factory,
                    max_hold_by_strategy=max_hold,
                )
                if len(rc_store) > 8:
                    rc_store.clear()
                rc_store[rc_key] = payload
        except Exception as exc:
            trace_id = new_trace_id()
            raise _quant_post_error(exc, trace_id, "quant_risk_exposure") from exc
        payload["configured"] = True
        return api_dict(payload)

    @app.get("/internal/v1/analytics/quant/l2-execution", dependencies=[Depends(require_api_token)])
    async def get_quant_l2_execution() -> dict[str, Any]:
        try:
            bundle = await asyncio.to_thread(_get_bundle_sync)
            max_hold = await asyncio.to_thread(trio_max_hold_by_strategy)
            exit_factory = make_exit_eval_factory()
            rc_key = ("l2_execution", str(bundle["as_of"]))
            rc_store = app.state.quant_result_cache
            cached_res = rc_store.get(rc_key)
            if cached_res is not None:
                payload = cached_res
            else:
                payload = await asyncio.to_thread(
                    build_l2_from_bundle,
                    bundle,
                    evaluate_exit_factory=exit_factory,
                    max_hold_by_strategy=max_hold,
                )
                if len(rc_store) > 8:
                    rc_store.clear()
                rc_store[rc_key] = payload
        except Exception as exc:
            trace_id = new_trace_id()
            raise _quant_post_error(exc, trace_id, "quant_l2_execution") from exc
        payload["configured"] = True
        return api_dict(payload)

    @app.get("/internal/v1/analytics/quant/pipeline", dependencies=[Depends(require_api_token)])
    async def get_quant_pipeline() -> dict[str, Any]:
        try:
            st = await asyncio.to_thread(_get_journal_state_sync)
            bundle = await asyncio.to_thread(_get_bundle_sync)
            payload = await asyncio.to_thread(build_pipeline_from_bundle, bundle, journal_state=st)
        except Exception as exc:
            trace_id = new_trace_id()
            raise _quant_post_error(exc, trace_id, "quant_pipeline") from exc
        payload["configured"] = True
        return api_dict(payload)

    @app.post("/internal/v1/quant-governance/proposals", dependencies=[Depends(require_api_token)])
    async def post_quant_proposal(req: QuantProposalCreateRequest) -> dict[str, Any]:
        trace_id = new_trace_id()
        is_agent = req.source == "AGENT_API"

        def _run() -> dict[str, Any]:
            return create_proposal_db(
                engine,
                kind=req.kind,
                target_strategy_id=req.target_strategy_id,
                title=req.title,
                diff=req.diff,
                rationale=req.rationale,
                risk_note=req.risk_note,
                ttl_hours=req.ttl_hours,
                base_version_id=req.base_version_id,
                proposed_version_id=req.proposed_version_id,
                context=req.context,
                source=req.source,
                actor="quant-agent:api" if is_agent else "operator:api",
                trace_id=trace_id,
            )

        try:
            created = await asyncio.to_thread(_run)
        except Exception as exc:
            raise _quant_post_error(exc, trace_id, "post_quant_proposal") from exc
        _invalidate_quant_caches()
        return api_dict({"ok": True, "server_confirmed": True, "proposal": created})

    @app.post(
        "/internal/v1/quant-governance/proposals/decision",
        dependencies=[Depends(require_api_token)],
    )
    async def post_quant_proposal_decision(req: QuantProposalDecisionRequest) -> dict[str, Any]:
        trace_id = new_trace_id()

        def _run() -> dict[str, Any]:
            return decide_proposal_db(
                engine,
                proposal_id=req.proposal_id,
                action=req.action,
                comment=req.comment,
                decided_by="operator:api-key",
                trace_id=trace_id,
            )

        try:
            updated = await asyncio.to_thread(_run)
        except Exception as exc:
            raise _quant_post_error(exc, trace_id, "post_quant_proposal_decision") from exc
        _invalidate_quant_caches()
        return api_dict({"ok": True, "server_confirmed": True, "proposal": updated})

    @app.post("/internal/v1/quant-governance/candidates", dependencies=[Depends(require_api_token)])
    async def post_quant_candidate(req: QuantCandidateCreateRequest) -> dict[str, Any]:
        trace_id = new_trace_id()

        def _run() -> dict[str, Any]:
            return register_candidate_db(
                engine,
                candidate_id=req.candidate_id,
                name_ru=req.name_ru,
                strategy_id=req.strategy_id,
                spec=req.spec,
                version_id=req.version_id,
                new_evidence=req.new_evidence,
                actor="quant-agent:api",
                trace_id=trace_id,
            )

        try:
            cand = await asyncio.to_thread(_run)
        except Exception as exc:
            raise _quant_post_error(exc, trace_id, "post_quant_candidate") from exc
        _invalidate_quant_caches()
        return api_dict({"ok": True, "server_confirmed": True, "candidate": cand})

    @app.post(
        "/internal/v1/quant-governance/proposals/mark-deployed",
        dependencies=[Depends(require_api_token)],
    )
    async def post_quant_mark_deployed(req: QuantDeployConfirmRequest) -> dict[str, Any]:
        trace_id = new_trace_id()

        def _run() -> dict[str, Any]:
            return mark_deployed_db(
                engine,
                proposal_id=req.proposal_id,
                deployed_version_id=req.deployed_version_id,
                config_sha256=req.config_sha256,
                deployment_mode=req.deployment_mode,
                actor="operator:deploy-confirm-api",
                trace_id=trace_id,
            )

        try:
            updated = await asyncio.to_thread(_run)
        except Exception as exc:
            raise _quant_post_error(exc, trace_id, "post_quant_mark_deployed") from exc
        _invalidate_quant_caches()
        return api_dict({"ok": True, "server_confirmed": True, "proposal": updated})

    # Static UI shell only: contains no data, tokens or secrets. Every data request from JS
    # calls the X-API-Key protected endpoints above. Fixed filenames -> no path traversal.
    dashboard_html = (_STATIC_UI_DIR / "dashboard.html").read_text(encoding="utf-8")
    dashboard_boot_js = (_STATIC_UI_DIR / "boot.js").read_text(encoding="utf-8")
    dashboard_js = (_STATIC_UI_DIR / "dashboard.js").read_text(encoding="utf-8")
    dashboard_css = (_STATIC_UI_DIR / "dashboard.css").read_text(encoding="utf-8")
    quant_dashboard_js = (_STATIC_UI_DIR / "quant_dashboard.js").read_text(encoding="utf-8")
    quant_dashboard_css = (_STATIC_UI_DIR / "quant_dashboard.css").read_text(encoding="utf-8")

    @app.get("/favicon.ico", response_model=None, include_in_schema=False)
    async def favicon() -> Response:
        return Response(status_code=204, headers=_UI_SECURITY_HEADERS)

    @app.get("/dashboard", response_model=None)
    @app.get("/dashboard/", response_model=None, include_in_schema=False)
    async def dashboard_page() -> HTMLResponse:
        return HTMLResponse(
            content=dashboard_html,
            media_type="text/html; charset=utf-8",
            headers=_UI_SECURITY_HEADERS,
        )

    @app.get("/dashboard/boot.js", response_model=None, include_in_schema=False)
    async def dashboard_boot_script() -> Response:
        return Response(
            content=dashboard_boot_js,
            media_type="text/javascript; charset=utf-8",
            headers=_UI_SECURITY_HEADERS,
        )

    @app.get("/dashboard/dashboard.js", response_model=None, include_in_schema=False)
    async def dashboard_script() -> Response:
        return Response(
            content=dashboard_js,
            media_type="text/javascript; charset=utf-8",
            headers=_UI_SECURITY_HEADERS,
        )

    @app.get("/dashboard/quant_dashboard.js", response_model=None, include_in_schema=False)
    async def quant_dashboard_script() -> Response:
        return Response(
            content=quant_dashboard_js,
            media_type="text/javascript; charset=utf-8",
            headers=_UI_SECURITY_HEADERS,
        )

    @app.get("/dashboard/quant_dashboard.css", response_model=None, include_in_schema=False)
    async def quant_dashboard_styles() -> Response:
        return Response(
            content=quant_dashboard_css,
            media_type="text/css; charset=utf-8",
            headers=_UI_SECURITY_HEADERS,
        )

    @app.get("/dashboard/dashboard.css", response_model=None, include_in_schema=False)
    async def dashboard_styles() -> Response:
        return Response(
            content=dashboard_css,
            media_type="text/css; charset=utf-8",
            headers=_UI_SECURITY_HEADERS,
        )

    return app
