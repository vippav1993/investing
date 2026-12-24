from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import structlog

from moex_agent.core.audit import (
    GENESIS_PREV_HASH,
    AuditChainError,
    canonical_json_bytes,
    canonical_sha256,
    compute_entry_hash,
    verify_audit_chain,
)
from moex_agent.core.logging import (
    bind_trace_id,
    configure_logging,
    mask_account_id,
    redact_processor,
    reset_trace_id,
)
from moex_agent.core.ratelimit import TokenBucket
from moex_agent.core.time import VirtualClock


def test_canonical_json_and_chain_verification() -> None:
    d1 = {"b": Decimal("10.50"), "a": 1}
    d2 = {"a": 1, "b": Decimal("10.50")}
    assert canonical_json_bytes(d1) == canonical_json_bytes(d2)
    assert canonical_sha256(d1) == canonical_sha256(d2)
    with pytest.raises(TypeError):
        canonical_json_bytes({"bad": object()})

    occurred = datetime(2026, 12, 24, 10, 0, tzinfo=UTC).isoformat()
    e1_hash = compute_entry_hash(
        prev_hash=GENESIS_PREV_HASH,
        occurred_at_iso=occurred,
        event_type="START",
        actor="system",
        trace_id="t1",
        payload={"x": 1},
    )
    e2_hash = compute_entry_hash(
        prev_hash=e1_hash,
        occurred_at_iso=occurred,
        event_type="STOP",
        actor="user",
        trace_id="t2",
        payload={"y": Decimal("2.0")},
    )
    rows = [
        {
            "prev_hash": GENESIS_PREV_HASH,
            "entry_hash": e1_hash,
            "occurred_at_iso": occurred,
            "event_type": "START",
            "actor": "system",
            "trace_id": "t1",
            "payload": {"x": 1},
        },
        {
            "prev_hash": e1_hash,
            "entry_hash": e2_hash,
            "occurred_at_iso": occurred,
            "event_type": "STOP",
            "actor": "user",
            "trace_id": "t2",
            "payload": {"y": Decimal("2.0")},
        },
    ]
    verify_audit_chain(rows)

    tampered = [dict(rows[0], payload={"x": 999}), rows[1]]
    with pytest.raises(AuditChainError, match="tampered"):
        verify_audit_chain(tampered)

    swapped = [rows[1], rows[0]]
    with pytest.raises(AuditChainError, match="chain link broken"):
        verify_audit_chain(swapped)

    verify_audit_chain([rows[1]], start_prev_hash=e1_hash)


def test_masking_and_log_output_contains_no_secrets(capsys: pytest.CaptureFixture[str]) -> None:
    assert mask_account_id(None) is None
    assert mask_account_id("12") == "****"
    assert mask_account_id("123456789") == "****6789"

    raw_token = "t." + "AbCdEf0123456789" * 3
    secret_pw = "SuperSecretPassword999"
    configure_logging("INFO")
    log = structlog.get_logger("test.security")
    tok = bind_trace_id("0123456789abcdef0123456789abcdef")
    try:
        log.info(
            "test_event",
            api_token=raw_token,
            password=secret_pw,
            account_id="987654321",
            note=f"Authorization: Bearer {raw_token} failed with token {raw_token}",
            nested={"secret_value": "nested-secret", "account_id": "11223344"},
            safe_field="ok-value",
        )
    finally:
        reset_trace_id(tok)

    captured = capsys.readouterr().out
    assert raw_token not in captured
    assert secret_pw not in captured
    assert "nested-secret" not in captured
    assert "987654321" not in captured
    lines = [line for line in captured.splitlines() if '"test_event"' in line]
    assert lines, captured
    parsed = json.loads(lines[-1])
    assert parsed["trace_id"] == "0123456789abcdef0123456789abcdef"
    assert parsed["safe_field"] == "ok-value"
    assert parsed["nested"]["account_id"] == "****3344"
    assert parsed["level"] == "info"


def test_redact_processor_keeps_existing_trace_id() -> None:
    ed = {"event": "x", "trace_id": "explicit-trace", "token_value": "abc"}
    out = redact_processor(None, "info", ed)
    assert out["trace_id"] == "explicit-trace"
    assert out["token_value"] == "***REDACTED***"


def test_token_bucket_with_virtual_clock() -> None:
    clock = VirtualClock(datetime(2026, 12, 24, 10, 0, tzinfo=UTC))
    with pytest.raises(ValueError):
        TokenBucket(rate_per_second=0, capacity=10, clock=clock)
    with pytest.raises(ValueError):
        TokenBucket(rate_per_second=10, capacity=0, clock=clock)

    tb = TokenBucket(rate_per_second=2.0, capacity=3.0, clock=clock)
    assert tb.allow() is True
    assert tb.allow() is True
    assert tb.allow() is True
    assert tb.allow() is False
    assert tb.retry_after_seconds() == pytest.approx(0.5)

    clock.jump_wall(timedelta(hours=2))  # wall jumps must not refill bucket
    assert tb.allow() is False
    clock.advance_monotonic(timedelta(milliseconds=500))
    assert tb.retry_after_seconds() == pytest.approx(0.0)
    assert tb.allow() is True
    with pytest.raises(ValueError):
        tb.allow(0)
    with pytest.raises(ValueError):
        tb.retry_after_seconds(10.0)
