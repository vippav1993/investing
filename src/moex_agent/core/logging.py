from __future__ import annotations

import logging
import re
from collections.abc import Mapping, MutableMapping
from contextvars import ContextVar, Token
from typing import Any
from uuid import uuid4

import structlog

trace_id_var: ContextVar[str | None] = ContextVar("trace_id", default=None)

SENSITIVE_KEYS = frozenset(
    {
        "token",
        "password",
        "secret",
        "authorization",
        "api_key",
        "apikey",
        "cookie",
        "access_token",
        "refresh_token",
        "app_db_password",
        "postgres_password",
        "api_token",
        "database_url",
    }
)
TOKEN_REGEX = re.compile(r"(t\.[A-Za-z0-9_\-]{20,}|Bearer\s+[A-Za-z0-9_.\-]+)")
REDACTED = "***REDACTED***"


def new_trace_id() -> str:
    return uuid4().hex


def bind_trace_id(trace_id: str) -> Token[str | None]:
    return trace_id_var.set(trace_id)


def reset_trace_id(token: Token[str | None]) -> None:
    trace_id_var.reset(token)


def mask_account_id(account_id: str | None) -> str | None:
    if account_id is None:
        return None
    if len(account_id) < 4:
        return "****"
    return "****" + account_id[-4:]


def _redact_string(text: str) -> str:
    return TOKEN_REGEX.sub(REDACTED, text)


def _redact_value(key: str, value: Any) -> Any:
    lowered = key.lower()
    if lowered in SENSITIVE_KEYS or any(
        part in lowered for part in ("password", "token", "secret")
    ):
        return REDACTED
    if lowered == "account_id":
        return mask_account_id(str(value)) if value is not None else None
    return _redact_any(value)


def _redact_any(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _redact_value(str(k), v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_redact_any(v) for v in value]
    if isinstance(value, str):
        return _redact_string(value)
    return value


def redact_processor(
    logger: Any,
    method_name: str,
    event_dict: MutableMapping[str, Any],
) -> Mapping[str, Any]:
    trace_id = trace_id_var.get()
    if trace_id is not None and "trace_id" not in event_dict:
        event_dict["trace_id"] = trace_id
    return {k: _redact_value(str(k), v) for k, v in event_dict.items()}


def configure_logging(level: str = "INFO") -> None:
    levelno = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(level=levelno, format="%(message)s")
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            redact_processor,
            structlog.processors.JSONRenderer(),
        ],
        logger_factory=structlog.PrintLoggerFactory(),
        wrapper_class=structlog.make_filtering_bound_logger(levelno),
        cache_logger_on_first_use=False,
    )
