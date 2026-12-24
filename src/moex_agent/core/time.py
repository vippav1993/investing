from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Annotated, Protocol
from zoneinfo import ZoneInfo

from pydantic import AfterValidator

MSK = ZoneInfo("Europe/Moscow")


def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware UTC")
    if value.utcoffset() != timedelta(0):
        raise ValueError("datetime must be in UTC (utcoffset == 0)")
    return value


UtcDatetime = Annotated[datetime, AfterValidator(ensure_utc)]


class ClockPort(Protocol):
    def now(self) -> datetime:
        """Aware UTC wall-clock timestamp."""
        ...

    def monotonic_ns(self) -> int:
        """Monotonic nanoseconds that never move backwards (TTL, quote_age, durations)."""
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic_ns(self) -> int:
        return time.monotonic_ns()


class VirtualClock:
    """Deterministic clock for backtest/replay/tests; wall jumps do not move monotonic time."""

    def __init__(self, start: datetime, *, initial_mono_ns: int = 10_000_000_000) -> None:
        self._wall = ensure_utc(start)
        self._mono_ns = initial_mono_ns

    def now(self) -> datetime:
        return self._wall

    def monotonic_ns(self) -> int:
        return self._mono_ns

    def advance(self, delta: timedelta) -> None:
        """Advance wall and monotonic together by a non-negative duration."""
        if delta < timedelta(0):
            raise ValueError("advance() delta must be >= 0; use jump_wall() for wall-clock jumps")
        self._wall += delta
        self._mono_ns += int(delta.total_seconds() * 1_000_000_000)

    def advance_monotonic(self, delta: timedelta) -> None:
        if delta < timedelta(0):
            raise ValueError("monotonic time cannot move backwards")
        self._mono_ns += int(delta.total_seconds() * 1_000_000_000)

    def jump_wall(self, delta: timedelta) -> None:
        """Simulate NTP/manual wall-clock jump without touching monotonic time."""
        self._wall += delta


def signal_not_expired(valid_until: datetime, now: datetime) -> bool:
    """Half-open validity: signal is valid iff now < valid_until (all timestamps aware)."""
    if valid_until.tzinfo is None or now.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return now < valid_until


def quote_age_ms(quote_mono_ns: int, clock: ClockPort) -> int:
    """Age of quote measured strictly on monotonic clock (immune to wall/NTP jumps)."""
    if quote_mono_ns < 0:
        raise ValueError("quote_mono_ns must be >= 0")
    diff_ns = clock.monotonic_ns() - quote_mono_ns
    return max(0, diff_ns) // 1_000_000
