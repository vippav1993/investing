from __future__ import annotations

import asyncio
import re
import secrets
from collections.abc import AsyncIterator, Coroutine, Mapping
from contextlib import asynccontextmanager
from datetime import date as date_type
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, TypeVar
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
from moex_agent.core.config import Settings
from moex_agent.core.logging import configure_logging, new_trace_id
from moex_agent.core.signal import Signal

_ResultT = TypeVar("_ResultT")

EXPECTED_ALEMBIC_REVISION = "0001_phase0_schema"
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

    # Static UI shell only: contains no data, tokens or secrets. Every data request from JS
    # calls the X-API-Key protected endpoints above. Fixed filenames -> no path traversal.
    dashboard_html = (_STATIC_UI_DIR / "dashboard.html").read_text(encoding="utf-8")
    dashboard_boot_js = (_STATIC_UI_DIR / "boot.js").read_text(encoding="utf-8")
    dashboard_js = (_STATIC_UI_DIR / "dashboard.js").read_text(encoding="utf-8")
    dashboard_css = (_STATIC_UI_DIR / "dashboard.css").read_text(encoding="utf-8")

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

    @app.get("/dashboard/dashboard.css", response_model=None, include_in_schema=False)
    async def dashboard_styles() -> Response:
        return Response(
            content=dashboard_css,
            media_type="text/css; charset=utf-8",
            headers=_UI_SECURITY_HEADERS,
        )

    return app
