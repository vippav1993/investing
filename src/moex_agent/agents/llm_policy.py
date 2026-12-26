"""LLM model spec (`temperature=0`, verified knowledge_cutoff) and 3-state circuit breaker (pure)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from moex_agent.agents.proposal_guard import assert_llm_backtest_allowed


class LlmModelSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = Field(pattern=r"^[a-z0-9_]{2,32}$")
    model_id: str = Field(min_length=1, max_length=80)
    model_version: str = Field(min_length=7, max_length=80)
    api_base_url: str
    knowledge_cutoff: date | None = None
    cutoff_source_url: str | None = None
    cutoff_verified_at: date | None = None
    input_rub_per_mtok: Decimal = Field(gt=0)
    output_rub_per_mtok: Decimal = Field(gt=0)
    temperature: Literal[0] = 0

    @model_validator(mode="after")
    def _validate_api_url_and_cutoff(self) -> LlmModelSpec:
        parsed = urlsplit(self.api_base_url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("api_base_url must be https:// with hostname (TLS mandatory)")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("Credentials in api_base_url forbidden")
        has_any_cutoff = (
            self.knowledge_cutoff is not None
            or self.cutoff_verified_at is not None
            or self.cutoff_source_url is not None
        )
        if has_any_cutoff and (
            self.knowledge_cutoff is None
            or self.cutoff_verified_at is None
            or not self.cutoff_source_url
        ):
            raise ValueError(
                "knowledge_cutoff, cutoff_source_url and cutoff_verified_at must all be set together"
            )
        return self

    def assert_backtest_permitted(self, backtest_start_date: date) -> None:
        assert_llm_backtest_allowed(
            knowledge_cutoff=self.knowledge_cutoff, backtest_start_date=backtest_start_date
        )


class LlmCircuitBreaker:
    """CLOSED -> OPEN (consecutive failures) -> HALF_OPEN (one trial) -> CLOSED / OPEN.

    Monotonic time is passed explicitly in seconds (`now_mono_s`) so tests and VirtualClock scenarios
    are deterministic and never depend on wall clock jumps.
    """

    def __init__(self, *, failure_threshold: int = 3, open_cooldown_seconds: float = 60.0) -> None:
        if failure_threshold < 1 or open_cooldown_seconds <= 0:
            raise ValueError("failure_threshold >= 1 and open_cooldown_seconds > 0 required")
        self.failure_threshold = int(failure_threshold)
        self.open_cooldown_seconds = float(open_cooldown_seconds)
        self.state: Literal["closed", "open", "half_open"] = "closed"
        self.consecutive_failures = 0
        self.opened_at_mono_s: float | None = None
        self._half_open_in_flight = False
        self.suppressed_calls = 0
        self.trips_total = 0

    def allow(self, now_mono_s: float) -> bool:
        if self.state == "closed":
            return True
        if self.state == "open":
            assert_opened = (
                self.opened_at_mono_s is not None
                and now_mono_s - self.opened_at_mono_s >= self.open_cooldown_seconds
            )
            if assert_opened:
                self.state = "half_open"
                self._half_open_in_flight = False
            else:
                self.suppressed_calls += 1
                return False
        if self.state == "half_open":
            if self._half_open_in_flight:
                self.suppressed_calls += 1
                return False
            self._half_open_in_flight = True
            return True
        return False

    def record_success(self) -> None:
        self.state = "closed"
        self.consecutive_failures = 0
        self.opened_at_mono_s = None
        self._half_open_in_flight = False

    def record_failure(self, now_mono_s: float) -> None:
        prev_state = self.state
        self.consecutive_failures += 1
        self._half_open_in_flight = False
        if prev_state == "half_open" or self.consecutive_failures >= self.failure_threshold:
            if prev_state != "open":
                self.trips_total += 1
            self.state = "open"
            self.opened_at_mono_s = float(now_mono_s)
