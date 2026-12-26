"""EXIT_BLOCKED_BY_MARKET detection and throttled retry / escalation controller.

Covers limit board lock (price pinned at limit_up/limit_down without opposing liquidity), trading
halt/break/session close, auction periods, missing opposite quote, and broker-disallowed limit orders.
Retry schedule uses monotonic time (immune to NTP/wall jumps) with capped exponential backoff so a
blocked exit never causes an API storm; exceeding time or attempt budget raises operator escalation.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from moex_agent.core.enums import OrderSide
from moex_agent.core.time import ClockPort


class ExitMarketState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_uid: str = Field(min_length=1)
    trading_status_name: str = Field(min_length=1)
    bid_price: Decimal | None = Field(default=None, gt=0)
    ask_price: Decimal | None = Field(default=None, gt=0)
    limit_up: Decimal | None = Field(default=None, gt=0)
    limit_down: Decimal | None = Field(default=None, gt=0)
    limit_order_available: bool | None = None


class ExitMarketAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    blocked: bool
    reason_code: str | None = None
    sub_reason: str | None = None
    retryable: bool = False


_AUCTION_STATUSES = frozenset(
    {
        "SECURITY_TRADING_STATUS_OPENING_PERIOD",
        "SECURITY_TRADING_STATUS_CLOSING_PERIOD",
        "SECURITY_TRADING_STATUS_CLOSING_AUCTION",
        "SECURITY_TRADING_STATUS_DARK_POOL_AUCTION",
        "SECURITY_TRADING_STATUS_DISCRETE_AUCTION",
        "SECURITY_TRADING_STATUS_OPENING_AUCTION_PERIOD",
        "SECURITY_TRADING_STATUS_TRADING_AT_CLOSING_AUCTION_PRICE",
    }
)
_HALT_STATUSES = frozenset(
    {
        "SECURITY_TRADING_STATUS_NOT_AVAILABLE_FOR_TRADING",
        "SECURITY_TRADING_STATUS_BREAK_IN_TRADING",
        "SECURITY_TRADING_STATUS_SESSION_CLOSE",
        "SECURITY_TRADING_STATUS_UNSPECIFIED",
    }
)
_DEALER_STATUSES = frozenset(
    {
        "SECURITY_TRADING_STATUS_DEALER_NORMAL_TRADING",
        "SECURITY_TRADING_STATUS_DEALER_BREAK_IN_TRADING",
        "SECURITY_TRADING_STATUS_DEALER_NOT_AVAILABLE_FOR_TRADING",
    }
)


def evaluate_exit_market(state: ExitMarketState, *, side: OrderSide) -> ExitMarketAssessment:
    """Assess whether an exit order on `side` (SELL to close LONG, BUY to close SHORT) can execute."""
    st = state.trading_status_name
    if st in _DEALER_STATUSES:
        return ExitMarketAssessment(
            blocked=True,
            reason_code="EXIT_BLOCKED_BY_MARKET",
            sub_reason="DEALER_VENUE_FORBIDDEN",
            retryable=False,
        )
    if (
        st in _HALT_STATUSES
        or st == "SECURITY_TRADING_STATUS_SESSION_ASSIGNED"
        or st == "SECURITY_TRADING_STATUS_SESSION_OPEN"
    ):
        # Session open/assigned labels are transitional non-continuous trading states.
        return ExitMarketAssessment(
            blocked=True,
            reason_code="EXIT_BLOCKED_BY_MARKET",
            sub_reason="TRADING_HALT_OR_SESSION_CLOSED"
            if st in _HALT_STATUSES
            else "SESSION_TRANSITION",
            retryable=st not in ("SECURITY_TRADING_STATUS_SESSION_CLOSE",),
        )
    if st in _AUCTION_STATUSES:
        return ExitMarketAssessment(
            blocked=True,
            reason_code="EXIT_BLOCKED_BY_MARKET",
            sub_reason="AUCTION_PERIOD",
            retryable=True,
        )
    if state.limit_order_available is False:
        return ExitMarketAssessment(
            blocked=True,
            reason_code="EXIT_BLOCKED_BY_MARKET",
            sub_reason="LIMIT_ORDERS_NOT_AVAILABLE",
            retryable=True,
        )

    if side == OrderSide.SELL:
        if state.bid_price is None:
            return ExitMarketAssessment(
                blocked=True,
                reason_code="EXIT_BLOCKED_BY_MARKET",
                sub_reason="NO_BID_LIQUIDITY",
                retryable=True,
            )
        if state.limit_down is not None and state.bid_price <= state.limit_down:
            return ExitMarketAssessment(
                blocked=True,
                reason_code="EXIT_BLOCKED_BY_MARKET",
                sub_reason="AT_LIMIT_DOWN_BAND",
                retryable=True,
            )
    elif side == OrderSide.BUY:
        if state.ask_price is None:
            return ExitMarketAssessment(
                blocked=True,
                reason_code="EXIT_BLOCKED_BY_MARKET",
                sub_reason="NO_ASK_LIQUIDITY",
                retryable=True,
            )
        if state.limit_up is not None and state.ask_price >= state.limit_up:
            return ExitMarketAssessment(
                blocked=True,
                reason_code="EXIT_BLOCKED_BY_MARKET",
                sub_reason="AT_LIMIT_UP_BAND",
                retryable=True,
            )

    return ExitMarketAssessment(blocked=False)


class ExitBlockedRetryController:
    """Per-key throttled backoff for EXIT_BLOCKED_BY_MARKET retries (monotonic clock only)."""

    def __init__(
        self,
        *,
        clock: ClockPort,
        initial_backoff_ms: int = 500,
        max_backoff_ms: int = 30_000,
        min_interval_ms: int = 500,
        max_wait_seconds: float = 120.0,
        max_attempts_before_escalation: int = 20,
    ) -> None:
        if initial_backoff_ms < 1 or max_backoff_ms < initial_backoff_ms or min_interval_ms < 1:
            raise ValueError("invalid backoff bounds")
        if max_wait_seconds <= 0 or max_attempts_before_escalation < 1:
            raise ValueError("invalid escalation budget")
        self.clock = clock
        self.initial_backoff_ms = initial_backoff_ms
        self.max_backoff_ms = max_backoff_ms
        self.min_interval_ms = min_interval_ms
        self.max_wait_seconds = max_wait_seconds
        self.max_attempts_before_escalation = max_attempts_before_escalation
        self._state: dict[
            str, tuple[int, int, int]
        ] = {}  # key -> (first_mono_ns, next_mono_ns, attempts)

    def can_attempt(self, key: str) -> bool:
        now_ns = self.clock.monotonic_ns()
        if key not in self._state:
            self._state[key] = (now_ns, now_ns, 0)
            return True
        return now_ns >= self._state[key][1]

    def record_blocked(self, key: str) -> dict[str, object]:
        now_ns = self.clock.monotonic_ns()
        first_ns, _, attempts = self._state.get(key, (now_ns, now_ns, 0))
        attempts += 1
        backoff_ms = min(
            self.max_backoff_ms,
            self.initial_backoff_ms * (2 ** min(attempts - 1, 20)),
        )
        backoff_ms = max(backoff_ms, self.min_interval_ms)
        next_ns = now_ns + int(backoff_ms * 1_000_000)
        self._state[key] = (first_ns, next_ns, attempts)
        waited_s = Decimal(max(0, now_ns - first_ns)) / Decimal(1_000_000_000)
        escalate = (
            waited_s >= Decimal(str(self.max_wait_seconds))
            or attempts >= self.max_attempts_before_escalation
        )
        return {
            "code": "EXIT_BLOCKED_BY_MARKET",
            "attempts": attempts,
            "next_backoff_ms": backoff_ms,
            "waited_seconds": str(waited_s),
            "escalate_to_operator": escalate,
            "escalation_action": "HALT_NEW_AND_OPERATOR_ALERT" if escalate else None,
        }

    def reset(self, key: str) -> None:
        self._state.pop(key, None)
