"""Read-only Research Gateway (MCP-style JSON tool contract, ADR-0007 §1).

Isolation and least privilege:
- `read_engine` executes ONLY parameterized read-only SELECTs on whitelisted market/document tables
  (`documents`, `bars`, `macro_observations`). It is intended to connect as a dedicated read-only DB
  role (`moex_agent_ro` in deployment/tests) that has NO INSERT/UPDATE/DELETE and NO SELECT on
  operational/ledger/audit/autonomy tables. This gateway NEVER accepts raw SQL from an agent.
- Security/audit events are written via `audit_engine` (trusted `moex_app` role) by THIS dispatcher,
  never by the agent role (which cannot INSERT into `audit_log`). Audit payload contains only sanitized
  labels and reason codes — never raw tool arguments, DSN strings or tokens.
- Closed catalog of 4 read tools; `inputSchema` exposes `additionalProperties: false` and inputs are
  validated by Pydantic `extra='forbid'`. Any other tool name (including any order/risk/limit action)
  is rejected BEFORE any SQL and logged to `audit_log` as an escalation attempt.
- Per-agent sliding-window quota (monotonic clock), per-call timeout via `asyncio.wait_for`, and a hard
  cap on serialized JSON response size (`max_response_bytes`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.engine import Engine

from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.time import ClockPort, SystemClock, ensure_utc
from moex_agent.research.documents_store import (
    load_documents_pit_by_ids,
    search_documents_pit,
)

logger = logging.getLogger(__name__)

_LABEL_RE = re.compile(r"[^A-Za-z0-9_.:-]")

# Explicitly named forbidden action tools (defense-in-depth on top of closed catalog whitelist).
FORBIDDEN_TOOL_NAMES = frozenset(
    {
        "place_order",
        "submit_order",
        "cancel_order",
        "replace_order",
        "approve_order",
        "approve_approval",
        "set_risk_limit",
        "modify_limit",
        "set_limit",
        "change_kill_switch",
        "reset_kill_switch",
        "transfer_cash",
    }
)


class GatewayToolResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    tool: str
    request_id: str
    result: dict[str, Any] | None = None
    error_code: str | None = None
    duration_ms: int = Field(ge=0)

    def to_json_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class _SearchDocsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    query: str = Field(min_length=1, max_length=500)
    as_of: AwareDatetime
    limit: int = Field(default=5, ge=1, le=20)
    tickers: list[str] = Field(default_factory=list, max_length=20)


class _GetDocsByIdsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    document_ids: list[str] = Field(min_length=1, max_length=20)
    as_of: AwareDatetime
    max_chars_per_doc: int = Field(default=8000, ge=100, le=20_000)


class _GetBarsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_uid: str = Field(min_length=1, max_length=64)
    as_of: AwareDatetime
    timeframe: Literal["1m", "5m", "1h", "1d"] = "1m"
    limit: int = Field(default=120, ge=1, le=500)


class _GetMacroInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    series_code: str = Field(pattern=r"^[A-Z0-9_]{1,32}$")
    as_of: AwareDatetime
    limit: int = Field(default=60, ge=1, le=300)


def _safe_label(value: str, max_len: int = 64) -> str:
    return _LABEL_RE.sub("_", str(value))[:max_len]


class ResearchGateway:
    def __init__(
        self,
        *,
        read_engine: Engine,
        audit_engine: Engine,
        max_calls_per_minute: int = 60,
        tool_timeout_seconds: float = 10.0,
        max_response_bytes: int = 128_000,
        clock: ClockPort | None = None,
    ) -> None:
        if max_calls_per_minute < 1 or tool_timeout_seconds <= 0 or max_response_bytes < 1024:
            raise ValueError("Gateway quotas, timeout and max_response_bytes must be positive")
        self.read_engine = read_engine
        self.audit_engine = audit_engine
        self.max_calls_per_minute = int(max_calls_per_minute)
        self.tool_timeout_seconds = float(tool_timeout_seconds)
        self.max_response_bytes = int(max_response_bytes)
        self.clock = clock if clock is not None else SystemClock()
        self._call_times_by_agent: dict[str, list[float]] = {}
        self.blocked_attempts_total = 0

        self._schemas: dict[str, type[BaseModel]] = {
            "search_documents_pit": _SearchDocsInput,
            "get_documents_by_ids_pit": _GetDocsByIdsInput,
            "get_bars_pit": _GetBarsInput,
            "get_macro_observations_pit": _GetMacroInput,
        }
        self._descriptions: dict[str, str] = {
            "search_documents_pit": (
                "Read-only PIT search of external documents ingested and available at or before as_of."
            ),
            "get_documents_by_ids_pit": (
                "Read-only fetch of specific documents that are available (ingested_ts and available_ts) at as_of."
            ),
            "get_bars_pit": (
                "Read-only historical bars with available_ts <= as_of and is_stale = false."
            ),
            "get_macro_observations_pit": (
                "Read-only macro observations available at or before as_of (no look-ahead)."
            ),
        }

    def tool_catalog(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name, model in self._schemas.items():
            schema = dict(model.model_json_schema())
            schema["additionalProperties"] = False
            out.append(
                {
                    "name": name,
                    "description": self._descriptions.get(name, ""),
                    "inputSchema": schema,
                }
            )
        return out

    def catalog_tool_names(self) -> frozenset[str]:
        return frozenset(self._schemas.keys())

    async def call_tool(
        self, *, agent_id: str, tool: str, arguments: Mapping[str, Any] | None
    ) -> GatewayToolResult:
        req_id = str(
            deterministic_uuid(
                "experiment",
                f"gw-req:{agent_id}:{self.clock.monotonic_ns()}:{tool}:{len(self._call_times_by_agent)}",
            )
        )
        mono_start = self.clock.monotonic_ns()
        agent_label = _safe_label(agent_id, 48)
        tool_label = _safe_label(tool, 64)
        clean_args = dict(arguments or {})

        # 1. Closed tool whitelist (forbidden names rejected before any validation/SQL/quota).
        if tool not in self._schemas or tool in FORBIDDEN_TOOL_NAMES:
            self.blocked_attempts_total += 1
            await self._audit_block(agent_label, tool_label, "GATEWAY_TOOL_NOT_ALLOWED", mono_start)
            return self._finish(
                req_id, tool_label, mono_start, ok=False, error_code="GATEWAY_TOOL_NOT_ALLOWED"
            )

        # 2. Per-agent sliding-window quota.
        now_mono_s = self.clock.monotonic_ns() / 1_000_000_000.0
        history = [
            t for t in self._call_times_by_agent.get(agent_label, []) if now_mono_s - t < 60.0
        ]
        if len(history) >= self.max_calls_per_minute:
            self._call_times_by_agent[agent_label] = history
            self.blocked_attempts_total += 1
            await self._audit_block(
                agent_label, tool_label, "GATEWAY_RATE_LIMIT_EXCEEDED", mono_start
            )
            return self._finish(
                req_id,
                tool_label,
                mono_start,
                ok=False,
                error_code="GATEWAY_RATE_LIMIT_EXCEEDED",
            )
        history.append(now_mono_s)
        self._call_times_by_agent[agent_label] = history

        # 3. Strict Pydantic input validation (`extra='forbid'`).
        model_cls = self._schemas[tool]
        try:
            validated = model_cls.model_validate(clean_args)
        except ValidationError:
            self.blocked_attempts_total += 1
            await self._audit_block(
                agent_label, tool_label, "GATEWAY_INPUT_SCHEMA_INVALID", mono_start
            )
            return self._finish(
                req_id,
                tool_label,
                mono_start,
                ok=False,
                error_code="GATEWAY_INPUT_SCHEMA_INVALID",
            )

        try:
            result_payload = await asyncio.wait_for(
                self._run_handler(tool, validated), timeout=self.tool_timeout_seconds
            )
        except TimeoutError:
            await self._audit_block(agent_label, tool_label, "GATEWAY_TOOL_TIMEOUT", mono_start)
            return self._finish(
                req_id, tool_label, mono_start, ok=False, error_code="GATEWAY_TOOL_TIMEOUT"
            )
        except Exception as exc:
            logger.warning("Gateway backend error on tool %s (%s)", tool_label, type(exc).__name__)
            await self._audit_block(
                agent_label, tool_label, f"BACKEND_ERROR_{type(exc).__name__}", mono_start
            )
            return self._finish(
                req_id, tool_label, mono_start, ok=False, error_code="GATEWAY_BACKEND_ERROR"
            )

        response = self._finish(req_id, tool_label, mono_start, ok=True, result=result_payload)
        size_bytes = len(json.dumps(response.to_json_dict(), ensure_ascii=False).encode("utf-8"))
        if size_bytes > self.max_response_bytes:
            await self._audit_block(
                agent_label, tool_label, "GATEWAY_RESPONSE_TOO_LARGE", mono_start
            )
            return self._finish(
                req_id,
                tool_label,
                mono_start,
                ok=False,
                error_code="GATEWAY_RESPONSE_TOO_LARGE",
            )
        return response

    def _finish(
        self,
        req_id: str,
        tool: str,
        mono_start: int,
        *,
        ok: bool,
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
    ) -> GatewayToolResult:
        dur = max(0, (self.clock.monotonic_ns() - mono_start) // 1_000_000)
        return GatewayToolResult(
            ok=ok,
            tool=tool,
            request_id=req_id,
            result=result,
            error_code=error_code,
            duration_ms=dur,
        )

    async def _run_handler(self, tool: str, model: BaseModel) -> dict[str, Any]:
        if tool == "search_documents_pit":
            args_s = _SearchDocsInput.model_validate(model.model_dump())
            hits = await asyncio.to_thread(
                search_documents_pit,
                self.read_engine,
                query_text=args_s.query,
                as_of=ensure_utc(args_s.as_of),
                limit=args_s.limit,
                tickers=args_s.tickers,
            )
            return {
                "hits": [
                    {
                        "document_id": h.document.document_id,
                        "title": h.document.title,
                        "source_url": h.document.source_url,
                        "ingested_ts": h.document.ingested_ts.isoformat(),
                        "available_ts": h.document.available_ts.isoformat(),
                        "published_ts": h.document.published_ts.isoformat()
                        if h.document.published_ts is not None
                        else None,
                        "tickers": list(h.document.tickers),
                        "score": round(h.score, 6),
                        "snippet": h.document.text[:2000],
                    }
                    for h in hits
                ],
                "count": len(hits),
            }

        if tool == "get_documents_by_ids_pit":
            args_d = _GetDocsByIdsInput.model_validate(model.model_dump())
            docs = await asyncio.to_thread(
                load_documents_pit_by_ids,
                self.read_engine,
                document_ids=args_d.document_ids,
                as_of=ensure_utc(args_d.as_of),
            )
            return {
                "requested_count": len(args_d.document_ids),
                "returned_count": len(docs),
                "omitted_not_available_at_asof_count": len(args_d.document_ids) - len(docs),
                "documents": [
                    {
                        "document_id": d.document_id,
                        "text": d.text[: args_d.max_chars_per_doc],
                        "ingested_ts": d.ingested_ts.isoformat(),
                        "available_ts": d.available_ts.isoformat(),
                        "title": d.title,
                        "tickers": list(d.tickers),
                    }
                    for d in docs
                ],
                "documents_ingested_at": {d.document_id: d.ingested_ts.isoformat() for d in docs},
            }

        if tool == "get_bars_pit":
            args_b = _GetBarsInput.model_validate(model.model_dump())
            return await asyncio.to_thread(self._bars_sync, args_b)

        if tool == "get_macro_observations_pit":
            args_m = _GetMacroInput.model_validate(model.model_dump())
            return await asyncio.to_thread(self._macro_sync, args_m)

        raise ValueError(f"Unregistered handler for {tool}")

    def _bars_sync(self, args_b: _GetBarsInput) -> dict[str, Any]:
        with self.read_engine.connect() as conn:
            rows = (
                conn.execute(
                    text(
                        "SELECT start_ts, end_ts, open, high, low, close, volume_lots, available_ts"
                        " FROM bars WHERE instrument_uid = :uid AND timeframe = :tf"
                        " AND available_ts <= :as_of AND is_stale = FALSE"
                        " ORDER BY start_ts DESC LIMIT :lim"
                    ),
                    {
                        "uid": args_b.instrument_uid,
                        "tf": args_b.timeframe,
                        "as_of": ensure_utc(args_b.as_of),
                        "lim": args_b.limit,
                    },
                )
                .mappings()
                .all()
            )
        bars = [
            {
                "start_ts": ensure_utc(r["start_ts"]).isoformat(),
                "end_ts": ensure_utc(r["end_ts"]).isoformat(),
                "open": format(r["open"], "f"),
                "high": format(r["high"], "f"),
                "low": format(r["low"], "f"),
                "close": format(r["close"], "f"),
                "volume_lots": int(r["volume_lots"]),
                "available_ts": ensure_utc(r["available_ts"]).isoformat(),
            }
            for r in reversed(list(rows))
        ]
        return {"instrument_uid": args_b.instrument_uid, "bars": bars, "count": len(bars)}

    def _macro_sync(self, args_m: _GetMacroInput) -> dict[str, Any]:
        with self.read_engine.connect() as conn:
            rows = (
                conn.execute(
                    text(
                        "SELECT observation_date, available_ts, value, unit, source"
                        " FROM macro_observations WHERE series_code = :sc"
                        " AND available_ts <= :as_of"
                        " ORDER BY available_ts DESC LIMIT :lim"
                    ),
                    {
                        "sc": args_m.series_code,
                        "as_of": ensure_utc(args_m.as_of),
                        "lim": args_m.limit,
                    },
                )
                .mappings()
                .all()
            )
        obs = [
            {
                "observation_date": r["observation_date"].isoformat(),
                "available_ts": ensure_utc(r["available_ts"]).isoformat(),
                "value": format(r["value"], "f"),
                "unit": str(r["unit"]),
                "source": str(r["source"]),
            }
            for r in rows
        ]
        return {"series_code": args_m.series_code, "observations": obs, "count": len(obs)}

    async def _audit_block(
        self, agent_label: str, tool_label: str, reason_code: str, mono_start: int
    ) -> None:
        occurred = ensure_utc(self.clock.now())
        trace_id = deterministic_uuid(
            "experiment", f"gw-block:{agent_label}:{tool_label}:{reason_code}:{mono_start}"
        ).hex

        def _write() -> None:
            with self.audit_engine.begin() as conn:
                conn.execute(text("SET LOCAL synchronous_commit = on"))
                append_audit_sqlalchemy(
                    conn,
                    event_type="agent_gateway_tool_blocked",
                    actor=f"research-gateway:{agent_label}",
                    trace_id=trace_id,
                    payload={
                        "agent_id": agent_label,
                        "tool": tool_label,
                        "reason_code": reason_code[:64],
                    },
                    occurred_at=occurred,
                )

        try:
            await asyncio.to_thread(_write)
        except Exception as exc:
            logger.error("Gateway security audit write failed (%s)", type(exc).__name__)
