"""Budget-guarded async LLM gateway (`temperature=0`, `llm_usage_ledger`, cassettes, circuit breaker).

Hard rules (ADR-0007, THREAT_MODEL T-20, T-19):
- `temperature` is literally `Literal[0]` in `LlmModelSpec` (never tuned away).
- Monthly budget ceiling `<= 3000 RUB` is enforced on SUM(cost_rub) of ALL `llm_usage_ledger` rows in the
  current UTC month (NO `is_backtest` exemption — a caller cannot bypass budget by flagging `is_backtest=True`).
  Pre-call check computes `spent_month + estimated_max_cost > budget` and refuses BEFORE any HTTP call.
- Budget check + HTTP call + ledger/cassette insert run under a PostgreSQL session-level advisory lock
  held on one dedicated `Connection` (`pg_advisory_lock` / `pg_advisory_unlock` in `finally`, commit right
  after lock acquire so no open SQL transaction is held during HTTP; per-step DB operations run via
  serialized `asyncio.to_thread` so event loop never blocks on lock wait and the same physical session
  releases the lock). Parallel workers cannot race past the monthly budget.
- Ledger row (`llm_usage_ledger`, append-only INSERT) + raw response cassette (`response_cassettes`,
  `kind='LLM_COMPLETION'`, `request_meta` without secrets) + `audit_log` entry commit atomically AFTER a
  successful HTTP 200. If provider omits `usage` token counts, conservative upper-estimate tokens are
  charged (never 0-cost accounting for a real LLM call).
- `replay_only=True` reads ONLY recorded cassettes from PostgreSQL and never performs network I/O
  (`LlmCassetteMissError` on miss). `is_backtest=True` enforces `assert_llm_backtest_allowed`
  (`knowledge_cutoff` verified and backtest start strictly after cutoff).
- API key lives only in `SecretStr`, is sent solely in the `Authorization` HTTP header, never stored in
  cassettes/audit/ledger and never included in exception strings. TLS verification stays default ON.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from moex_agent.agents.llm_policy import LlmCircuitBreaker, LlmModelSpec
from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.time import ClockPort, SystemClock, ensure_utc

_LLM_BUDGET_ADVISORY_LOCK = 917_300_001
_DEFAULT_MONTHLY_BUDGET = Decimal("3000.00")
_COST_QUANT = Decimal("0.000001")


class LlmGatewayError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class LlmBudgetExceededError(LlmGatewayError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(code, message)


class LlmUnavailableError(LlmGatewayError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(code, message)


class LlmCassetteMissError(LlmGatewayError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(code, message)


@dataclass(frozen=True, slots=True)
class LlmCompletionResult:
    content_text: str
    model_id: str
    model_version: str
    prompt_tokens: int
    completion_tokens: int
    cost_rub: Decimal
    from_cassette: bool
    usage_estimated: bool
    budget_spent_month_rub: Decimal
    duration_ms: int


def _month_bounds(now_utc: datetime) -> tuple[datetime, datetime]:
    m_start = datetime(now_utc.year, now_utc.month, 1, 0, 0, tzinfo=UTC)
    if m_start.month == 12:
        m_end = datetime(m_start.year + 1, 1, 1, 0, 0, tzinfo=UTC)
    else:
        m_end = datetime(m_start.year, m_start.month + 1, 1, 0, 0, tzinfo=UTC)
    return m_start, m_end


class LlmGateway:
    def __init__(
        self,
        engine: Engine,
        *,
        model: LlmModelSpec,
        api_key: SecretStr | None = None,
        monthly_budget_rub: Decimal = _DEFAULT_MONTHLY_BUDGET,
        cassette_set: str = "llm-default",
        timeout_seconds: float = 30.0,
        max_output_tokens: int = 1200,
        use_json_response_format: bool = True,
        clock: ClockPort | None = None,
        breaker: LlmCircuitBreaker | None = None,
        http_client: httpx.AsyncClient | None = None,
        replay_only: bool = False,
    ) -> None:
        if monthly_budget_rub <= 0 or monthly_budget_rub > Decimal("3000.00"):
            raise ValueError("monthly_budget_rub must be in (0, 3000.00] per spec cap")
        if not (1.0 <= timeout_seconds <= 120.0) or not (1 <= max_output_tokens <= 16_384):
            raise ValueError("timeout_seconds or max_output_tokens out of bounds")
        if not replay_only and (api_key is None or not api_key.get_secret_value().strip()):
            raise LlmGatewayError(
                "LLM_API_KEY_REQUIRED", "Non-empty LLM API key required for live calls"
            )
        self.engine = engine
        self.model = model
        self._api_key = api_key
        self.monthly_budget_rub = monthly_budget_rub.quantize(Decimal("0.01"))
        self.cassette_set = cassette_set
        self.timeout_seconds = float(timeout_seconds)
        self.max_output_tokens = int(max_output_tokens)
        self.use_json_response_format = bool(use_json_response_format)
        self.clock = clock if clock is not None else SystemClock()
        self.breaker = breaker if breaker is not None else LlmCircuitBreaker()
        self._http_client = http_client
        self.replay_only = bool(replay_only)
        self.http_calls_attempted = 0
        self.budget_blocks_total = 0

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(provider={self.model.provider!r}, model_id={self.model.model_id!r},"
            f" budget={format(self.monthly_budget_rub, 'f')}, api_key=SecretStr('**********'))"
        )

    def estimate_max_cost_rub(self, messages: list[dict[str, str]]) -> Decimal:
        prompt_chars = sum(len(m.get("content", "")) for m in messages)
        est_prompt_tokens = max(1, (prompt_chars // 2) + 64)
        est_cost = (
            Decimal(est_prompt_tokens) * self.model.input_rub_per_mtok
            + Decimal(self.max_output_tokens) * self.model.output_rub_per_mtok
        ) / Decimal("1_000_000")
        return est_cost.quantize(Decimal("0.000001"))

    def _build_payload(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model.model_id,
            "messages": messages,
            "temperature": 0,
            "max_tokens": self.max_output_tokens,
        }
        if self.use_json_response_format:
            payload["response_format"] = {"type": "json_object"}
        return payload

    def _request_hash(self, payload: Mapping[str, Any]) -> str:
        canonical = json.dumps(
            dict(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        is_backtest: bool = False,
        backtest_start_date: date | None = None,
    ) -> LlmCompletionResult:
        if not messages or not isinstance(messages, list):
            raise LlmGatewayError("LLM_MESSAGES_EMPTY")
        for m in messages:
            if not isinstance(m, dict) or "role" not in m or "content" not in m:
                raise LlmGatewayError("LLM_MESSAGE_FORMAT_INVALID")
        if is_backtest:
            start_d = (
                backtest_start_date if backtest_start_date is not None else self.clock.now().date()
            )
            self.model.assert_backtest_permitted(start_d)

        payload = self._build_payload(messages)
        req_hash = self._request_hash(payload)

        if self.replay_only:
            return await self._replay_from_cassette(req_hash)
        return await self._call_live_async(messages, payload, req_hash, is_backtest)

    def _spent_month(self, conn: Connection, now_utc: datetime) -> Decimal:
        m_start, m_end = _month_bounds(now_utc)
        val: Any = conn.execute(
            text(
                "SELECT COALESCE(SUM(cost_rub), 0) FROM llm_usage_ledger"
                " WHERE called_at >= :ms AND called_at < :me"
            ),
            {"ms": m_start, "me": m_end},
        ).scalar_one()
        return Decimal(str(val))

    def _acquire_budget_lock_sync(self) -> Connection:
        conn = self.engine.connect()
        try:
            conn.exec_driver_sql("SELECT pg_advisory_lock(%s)", (_LLM_BUDGET_ADVISORY_LOCK,))
            conn.commit()
            return conn
        except Exception:
            conn.close()
            raise

    def _read_spent_and_commit_sync(self, conn: Connection, now_utc: datetime) -> Decimal:
        spent = self._spent_month(conn, now_utc)
        conn.commit()
        return spent

    def _release_budget_lock_sync(self, conn: Connection) -> None:
        try:
            conn.exec_driver_sql("SELECT pg_advisory_unlock(%s)", (_LLM_BUDGET_ADVISORY_LOCK,))
            conn.commit()
        finally:
            conn.close()

    async def _replay_from_cassette(self, req_hash: str) -> LlmCompletionResult:
        def _read() -> tuple[int, bytes] | None:
            with self.engine.connect() as conn:
                row = conn.execute(
                    text(
                        "SELECT response_status, response_body FROM response_cassettes"
                        " WHERE cassette_set = :cs AND kind = 'LLM_COMPLETION' AND request_key_hash = :h"
                    ),
                    {"cs": self.cassette_set, "h": req_hash},
                ).first()
            return (int(row[0]), bytes(row[1])) if row is not None else None

        row = await asyncio.to_thread(_read)
        if row is None:
            raise LlmCassetteMissError(
                "LLM_CASSETTE_NOT_FOUND", "Cassette miss in replay_only mode"
            )
        content, pt, ct, est_flag = self._parse_completion_body(row[1])
        now_utc = ensure_utc(self.clock.now())

        def _spent() -> Decimal:
            with self.engine.connect() as conn:
                return self._spent_month(conn, now_utc)

        spent = await asyncio.to_thread(_spent)
        return LlmCompletionResult(
            content_text=content,
            model_id=self.model.model_id,
            model_version=self.model.model_version,
            prompt_tokens=pt,
            completion_tokens=ct,
            cost_rub=Decimal("0.000000"),
            from_cassette=True,
            usage_estimated=est_flag,
            budget_spent_month_rub=spent,
            duration_ms=0,
        )

    async def _call_live_async(
        self,
        messages: list[dict[str, str]],
        payload: dict[str, Any],
        req_hash: str,
        is_backtest: bool,
    ) -> LlmCompletionResult:
        now_utc = ensure_utc(self.clock.now())
        est_cost = self.estimate_max_cost_rub(messages)
        est_prompt_tokens = max(1, sum(len(m.get("content", "")) for m in messages) // 2 + 64)

        lock_conn = await asyncio.to_thread(self._acquire_budget_lock_sync)
        try:
            spent = await asyncio.to_thread(self._read_spent_and_commit_sync, lock_conn, now_utc)
            if spent + est_cost > self.monthly_budget_rub:
                self.budget_blocks_total += 1
                await asyncio.to_thread(
                    self._write_budget_block_sync, now_utc, spent, est_cost, is_backtest
                )
                raise LlmBudgetExceededError(
                    "LLM_MONTHLY_BUDGET_EXCEEDED",
                    f"spent={format(spent, 'f')} + est={format(est_cost, 'f')} > budget={format(self.monthly_budget_rub, 'f')}",
                )

            mono_now_s = self.clock.monotonic_ns() / 1_000_000_000.0
            if not self.breaker.allow(mono_now_s):
                await asyncio.to_thread(
                    self._write_failure_sync, now_utc, "LLM_CIRCUIT_OPEN", None, is_backtest
                )
                raise LlmUnavailableError(
                    "LLM_CIRCUIT_OPEN", "Circuit breaker open — LLM unavailable"
                )

            self.http_calls_attempted += 1
            mono_start = self.clock.monotonic_ns()
            try:
                status_code, raw_bytes = await self._http_post_async(payload)
            except Exception as exc:
                self.breaker.record_failure(self.clock.monotonic_ns() / 1_000_000_000.0)
                await asyncio.to_thread(
                    self._write_failure_sync, now_utc, type(exc).__name__, None, is_backtest
                )
                raise LlmUnavailableError("LLM_TRANSPORT_ERROR", type(exc).__name__) from None

            if status_code != 200:
                self.breaker.record_failure(self.clock.monotonic_ns() / 1_000_000_000.0)
                await asyncio.to_thread(
                    self._write_failure_sync,
                    now_utc,
                    f"HTTP_{status_code}",
                    status_code,
                    is_backtest,
                )
                raise LlmUnavailableError("LLM_HTTP_NON_200", f"HTTP status {status_code}")

            try:
                content_text, pt, ct, usage_est = self._parse_completion_body(raw_bytes)
            except Exception as exc:
                self.breaker.record_failure(self.clock.monotonic_ns() / 1_000_000_000.0)
                await asyncio.to_thread(
                    self._write_failure_sync, now_utc, type(exc).__name__, status_code, is_backtest
                )
                raise LlmUnavailableError("LLM_RESPONSE_INVALID", type(exc).__name__) from None

            if usage_est:
                pt = max(pt, est_prompt_tokens)
                ct = max(ct, self.max_output_tokens)

            cost_rub = (
                (Decimal(pt) * self.model.input_rub_per_mtok)
                + (Decimal(ct) * self.model.output_rub_per_mtok)
            ) / Decimal("1_000_000")
            cost_rub = cost_rub.quantize(_COST_QUANT)
            duration_ms = max(0, (self.clock.monotonic_ns() - mono_start) // 1_000_000)
            self.breaker.record_success()

            spent_after = await asyncio.to_thread(
                self._persist_success_sync,
                raw_bytes=raw_bytes,
                req_hash=req_hash,
                pt=pt,
                ct=ct,
                cost_rub=cost_rub,
                is_backtest=is_backtest,
                occurred_at=now_utc,
                duration_ms=duration_ms,
            )
            return LlmCompletionResult(
                content_text=content_text,
                model_id=self.model.model_id,
                model_version=self.model.model_version,
                prompt_tokens=pt,
                completion_tokens=ct,
                cost_rub=cost_rub,
                from_cassette=False,
                usage_estimated=usage_est,
                budget_spent_month_rub=spent_after,
                duration_ms=duration_ms,
            )
        finally:
            await asyncio.to_thread(self._release_budget_lock_sync, lock_conn)

    async def _http_post_async(self, payload: dict[str, Any]) -> tuple[int, bytes]:
        key = self._api_key.get_secret_value() if self._api_key is not None else ""
        base = self.model.api_base_url.rstrip("/")
        url = f"{base}/chat/completions"
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

        if self._http_client is not None:
            resp = await asyncio.wait_for(
                self._http_client.post(url, json=payload, headers=headers),
                timeout=self.timeout_seconds,
            )
            return int(resp.status_code), resp.content

        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            resp = await asyncio.wait_for(
                client.post(url, json=payload, headers=headers),
                timeout=self.timeout_seconds,
            )
            return int(resp.status_code), resp.content

    def _parse_completion_body(self, raw_bytes: bytes) -> tuple[str, int, int, bool]:
        try:
            obj = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid completion JSON") from exc
        if not isinstance(obj, dict):
            raise ValueError("completion root not object")
        choices = obj.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError("choices missing")
        msg = choices[0].get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), str):
            raise ValueError("message.content missing or non-string")
        content = str(msg["content"])

        usage = obj.get("usage")
        if isinstance(usage, dict):
            pt_raw = usage.get("prompt_tokens")
            ct_raw = usage.get("completion_tokens")
            if (
                isinstance(pt_raw, int)
                and isinstance(ct_raw, int)
                and not isinstance(pt_raw, bool)
                and not isinstance(ct_raw, bool)
                and pt_raw >= 0
                and ct_raw >= 0
            ):
                return content, pt_raw, ct_raw, False
        return content, 0, 0, True

    def _persist_success_sync(
        self,
        *,
        raw_bytes: bytes,
        req_hash: str,
        pt: int,
        ct: int,
        cost_rub: Decimal,
        is_backtest: bool,
        occurred_at: datetime,
        duration_ms: int,
    ) -> Decimal:
        usage_id: UUID = uuid4()
        cassette_id = deterministic_uuid(
            "ledger", f"llm-cassette:{self.cassette_set}:{req_hash}:{usage_id}"
        )
        trace_id = deterministic_uuid("ledger", f"llm-call:{usage_id}").hex
        with self.engine.begin() as conn:
            conn.execute(text("SET LOCAL synchronous_commit = on"))
            conn.execute(
                text(
                    "INSERT INTO llm_usage_ledger ("
                    " usage_id, trace_id, provider, model, model_version, knowledge_cutoff,"
                    " prompt_tokens, completion_tokens, cost_rub, is_backtest, called_at)"
                    " VALUES ("
                    " :uid, :tr, :prov, :mdl, :mver, :kcut, :pt, :ct, :cost, :ibt, :cat)"
                ),
                {
                    "uid": usage_id,
                    "tr": trace_id,
                    "prov": self.model.provider,
                    "mdl": self.model.model_id,
                    "mver": self.model.model_version,
                    "kcut": self.model.knowledge_cutoff,
                    "pt": int(pt),
                    "ct": int(ct),
                    "cost": cost_rub,
                    "ibt": bool(is_backtest),
                    "cat": occurred_at,
                },
            )
            conn.execute(
                text(
                    "INSERT INTO response_cassettes ("
                    " cassette_id, cassette_set, kind, request_key_hash, request_meta,"
                    " response_status, response_content_type, response_body, recorded_at,"
                    " ingested_ts, duration_ms)"
                    " VALUES ("
                    " :cid, :cs, 'LLM_COMPLETION', :rkh, CAST(:meta AS jsonb), 200,"
                    " 'application/json', :body, :rec, :ing, :dur)"
                    " ON CONFLICT (cassette_set, kind, request_key_hash) DO NOTHING"
                ),
                {
                    "cid": cassette_id,
                    "cs": self.cassette_set,
                    "rkh": req_hash,
                    "meta": json.dumps(
                        {
                            "provider": self.model.provider,
                            "model": self.model.model_id,
                            "model_version": self.model.model_version,
                            "temperature": 0,
                            "prompt_sha256": req_hash,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    "body": raw_bytes,
                    "rec": occurred_at,
                    "ing": occurred_at,
                    "dur": int(duration_ms),
                },
            )
            append_audit_sqlalchemy(
                conn,
                event_type="llm_call_completed",
                actor="llm-gateway",
                trace_id=trace_id,
                payload={
                    "provider": self.model.provider,
                    "model": self.model.model_id,
                    "model_version": self.model.model_version,
                    "temperature": 0,
                    "prompt_tokens": int(pt),
                    "completion_tokens": int(ct),
                    "cost_rub": format(cost_rub, "f"),
                    "is_backtest": bool(is_backtest),
                    "usage_id": str(usage_id),
                },
                occurred_at=occurred_at,
            )
            return self._spent_month(conn, occurred_at)

    def _write_budget_block_sync(
        self, now_utc: datetime, spent: Decimal, est_cost: Decimal, is_backtest: bool
    ) -> None:
        with self.engine.begin() as conn:
            append_audit_sqlalchemy(
                conn,
                event_type="llm_budget_blocked",
                actor="llm-gateway",
                trace_id=deterministic_uuid(
                    "ledger", f"llm-block:{now_utc.isoformat()}:{uuid4().hex}"
                ).hex,
                payload={
                    "spent_month_rub": format(spent, "f"),
                    "estimated_cost_rub": format(est_cost, "f"),
                    "budget_rub": format(self.monthly_budget_rub, "f"),
                    "is_backtest": bool(is_backtest),
                },
                occurred_at=now_utc,
            )

    def _write_failure_sync(
        self, now_utc: datetime, error_code: str, http_status: int | None, is_backtest: bool
    ) -> None:
        with self.engine.begin() as conn:
            append_audit_sqlalchemy(
                conn,
                event_type="llm_call_failed",
                actor="llm-gateway",
                trace_id=deterministic_uuid("ledger", f"llm-fail:{uuid4()}").hex,
                payload={
                    "provider": self.model.provider,
                    "model": self.model.model_id,
                    "error_code": error_code[:64],
                    "http_status": http_status,
                    "is_backtest": bool(is_backtest),
                },
                occurred_at=now_utc,
            )
