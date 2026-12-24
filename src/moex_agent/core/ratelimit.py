from __future__ import annotations

from moex_agent.core.time import ClockPort


class TokenBucket:
    """Monotonic-clock token bucket for rate limits (API quotas with safety headroom)."""

    def __init__(self, *, rate_per_second: float, capacity: float, clock: ClockPort) -> None:
        if rate_per_second <= 0 or capacity <= 0:
            raise ValueError("rate_per_second and capacity must be > 0")
        self._rate = rate_per_second
        self._capacity = capacity
        self._clock = clock
        self._tokens = capacity
        self._last_mono_ns = clock.monotonic_ns()

    def _refill(self) -> None:
        now_ns = self._clock.monotonic_ns()
        elapsed_ns = now_ns - self._last_mono_ns
        if elapsed_ns > 0:
            self._tokens = min(self._capacity, self._tokens + (elapsed_ns / 1e9) * self._rate)
            self._last_mono_ns = now_ns

    def _validate_amount(self, amount: float) -> None:
        if amount <= 0 or amount > self._capacity:
            raise ValueError("Requested tokens must be > 0 and <= capacity")

    def allow(self, amount: float = 1.0) -> bool:
        self._validate_amount(amount)
        self._refill()
        if self._tokens >= amount:
            self._tokens -= amount
            return True
        return False

    def retry_after_seconds(self, amount: float = 1.0) -> float:
        self._validate_amount(amount)
        self._refill()
        missing = amount - self._tokens
        return 0.0 if missing <= 0 else missing / self._rate
