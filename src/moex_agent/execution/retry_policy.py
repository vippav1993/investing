from __future__ import annotations

from dataclasses import dataclass

TRADING_POST_METHODS = frozenset(
    {
        "PostOrder",
        "PostOrderAsync",
        "CancelOrder",
        "ReplaceOrder",
        "PostStopOrder",
        "CancelStopOrder",
    }
)
# Spec §6: backoff+jitter ONLY for market/reference READS on 5xx / UNAVAILABLE / RESOURCE_EXHAUSTED.
RETRYABLE_GRPC_READ_CODES = frozenset({"UNAVAILABLE", "RESOURCE_EXHAUSTED"})

# Verified business codes from investAPI errors.md (verified 2026-12-24):
CODE_DUPLICATE_30057 = 30057


@dataclass(frozen=True, slots=True)
class RetryDecision:
    should_retry: bool
    delay_seconds: float
    reason_code: str


def classify_retry(
    *,
    method_name: str,
    grpc_status: str | None,
    http_status: int | None,
    attempt: int,
    max_attempts: int = 4,
    retry_after_seconds: float | None = None,
    jitter_unit: float = 0.0,
) -> RetryDecision:
    """Deterministic backoff decision given jitter_unit in [0, 1) (production passes random)."""
    if not (0.0 <= jitter_unit < 1.0):
        raise ValueError("jitter_unit must be in [0, 1)")
    if method_name in TRADING_POST_METHODS:
        return RetryDecision(False, 0.0, "TRADING_POST_NO_AUTO_RETRY")

    is_retryable_status = (grpc_status in RETRYABLE_GRPC_READ_CODES) or (
        http_status is not None and 500 <= http_status <= 599
    )
    if not is_retryable_status:
        return RetryDecision(False, 0.0, "STATUS_NOT_RETRYABLE")
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    if attempt >= max_attempts:
        return RetryDecision(False, 0.0, "MAX_ATTEMPTS_REACHED")

    backoff = min(30.0, 0.5 * (2 ** (attempt - 1)))
    jittered = backoff * (0.5 + 0.5 * jitter_unit)
    delay = max(jittered, retry_after_seconds or 0.0)
    return RetryDecision(True, delay, "READ_BACKOFF_RETRY")


def post_result_requires_submission_unknown(
    *, timed_out: bool, grpc_status: str | None, business_error_code: int | None
) -> bool:
    """When PostOrder outcome is unknown, transition SENT -> SUBMISSION_UNKNOWN and reconcile.

    Includes code 30057: head-orders.md says repeat returns 30057 while faq_orders.md claims it returns
    current state, and errors.md describes 30057 as 'duplicate but report not found' — ambiguous state.
    """
    if timed_out or business_error_code == CODE_DUPLICATE_30057:
        return True
    return grpc_status in ("DEADLINE_EXCEEDED", "UNAVAILABLE", "INTERNAL")
