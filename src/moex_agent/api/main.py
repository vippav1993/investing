from __future__ import annotations

import secrets
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Annotated, Any

import structlog
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from moex_agent.core.config import Settings
from moex_agent.core.logging import configure_logging, new_trace_id
from moex_agent.core.signal import Signal

EXPECTED_ALEMBIC_REVISION = "0001_phase0_schema"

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

    app.state.settings = cfg
    return app
