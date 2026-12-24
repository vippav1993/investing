from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from moex_agent.backtest.replay_order import (
    ReplayOrderError,
    bar_available_for_decision,
    replay_order_key,
    validate_ingest_seq_strictly_increasing,
)
from moex_agent.core.enums import SessionProfileName
from moex_agent.core.messages import BarEvent
from moex_agent.core.time import (
    MSK,
    SystemClock,
    VirtualClock,
    ensure_utc,
    quote_age_ms,
    signal_not_expired,
)

T0 = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)


def make_bar(**overrides: object) -> BarEvent:
    base: dict[str, object] = {
        "instrument_uid": "uid-sber",
        "ticker": "SBER",
        "class_code": "TQBR",
        "timeframe": "5m",
        "start_ts": T0 - timedelta(minutes=5),
        "end_ts": T0,
        "feed_delay_ms": 1500,
        "available_ts": T0 + timedelta(milliseconds=1500),
        "open": Decimal("100"),
        "high": Decimal("102"),
        "low": Decimal("99"),
        "close": Decimal("101"),
        "volume_lots": 500,
        "is_stale": False,
        "recv_ts": T0 + timedelta(milliseconds=1600),
        "mono_ns": 1_000_000,
        "stream_id": "iss-bars",
        "trace_id": "abcdef1234567890",
    }
    base.update(overrides)
    return BarEvent.model_validate(base)


def test_ensure_utc_rules() -> None:
    assert ensure_utc(T0) == T0
    with pytest.raises(ValueError, match="timezone-aware"):
        ensure_utc(datetime(2026, 12, 24, 10, 0))
    with pytest.raises(ValueError, match="utcoffset"):
        ensure_utc(datetime(2026, 12, 24, 13, 0, tzinfo=MSK))
    msk_utc = datetime(2026, 12, 24, 13, 0, tzinfo=MSK).astimezone(UTC)
    assert ensure_utc(msk_utc) == datetime(2026, 12, 24, 10, 0, tzinfo=UTC)


def test_virtual_clock_monotonic_independence_from_wall_jumps() -> None:
    vc = VirtualClock(T0)
    sys_c = SystemClock()
    assert sys_c.now().tzinfo is not None
    assert sys_c.monotonic_ns() > 0

    q_mono = vc.monotonic_ns()
    vc.jump_wall(timedelta(hours=5))
    assert quote_age_ms(q_mono, vc) == 0
    vc.jump_wall(timedelta(hours=-10))
    assert quote_age_ms(q_mono, vc) == 0

    vc.advance_monotonic(timedelta(milliseconds=250))
    assert quote_age_ms(q_mono, vc) == 250
    assert quote_age_ms(q_mono + 10**9, vc) == 0

    vc.advance(timedelta(seconds=2))
    assert vc.now() == T0 + timedelta(hours=-5, seconds=2)
    assert quote_age_ms(q_mono, vc) == 2250


def test_virtual_clock_rejects_negative_advances_and_naive_start() -> None:
    vc = VirtualClock(T0)
    with pytest.raises(ValueError):
        vc.advance(timedelta(seconds=-1))
    with pytest.raises(ValueError):
        vc.advance_monotonic(timedelta(milliseconds=-1))
    with pytest.raises(ValueError):
        VirtualClock(datetime(2026, 12, 24, 10, 0))


def test_signal_not_expired_and_quote_age_guards() -> None:
    assert signal_not_expired(T0 + timedelta(seconds=1), T0) is True
    assert signal_not_expired(T0, T0) is False
    with pytest.raises(ValueError):
        signal_not_expired(T0, datetime(2026, 12, 24, 10, 0))
    with pytest.raises(ValueError):
        quote_age_ms(-1, VirtualClock(T0))


def test_bar_availability_and_stale_rules() -> None:
    bar = make_bar()
    assert bar.available_ts == T0 + timedelta(milliseconds=1500)
    assert bar_available_for_decision(bar, T0 + timedelta(milliseconds=1499)) is False
    assert bar_available_for_decision(bar, T0 + timedelta(milliseconds=1500)) is True
    stale = make_bar(volume_lots=0, is_stale=True)
    assert bar_available_for_decision(stale, T0 + timedelta(seconds=10)) is False
    with pytest.raises(ValueError):
        bar_available_for_decision(bar, datetime(2026, 12, 24, 10, 0))


def test_bar_model_validation_errors() -> None:
    with pytest.raises(ValidationError):
        make_bar(volume_lots=0, is_stale=False)
    with pytest.raises(ValidationError):
        make_bar(start_ts=T0, end_ts=T0)
    with pytest.raises(ValidationError):
        make_bar(available_ts=T0 + timedelta(milliseconds=100))
    with pytest.raises(ValidationError):
        make_bar(high=Decimal("98"))


def test_bar_non_utc_recv_rejected_and_extra_forbid() -> None:
    with pytest.raises(ValidationError):
        make_bar(recv_ts=T0.astimezone(timezone(timedelta(hours=3))))
    with pytest.raises(ValidationError):
        make_bar(bogus_field=1)


def test_replay_order_rules() -> None:
    bar_ok = make_bar(ingest_seq=42)
    assert replay_order_key(bar_ok) == 42
    bar_no_seq = make_bar(ingest_seq=None)
    with pytest.raises(ReplayOrderError) as ei:
        replay_order_key(bar_no_seq)
    assert ei.value.code == "INGEST_SEQ_MISSING"

    validate_ingest_seq_strictly_increasing([1, 2, 5, 10])
    with pytest.raises(ReplayOrderError) as ei2:
        validate_ingest_seq_strictly_increasing([10, 3, 11])
    assert ei2.value.code == "INGEST_SEQ_NOT_MONOTONIC"
    with pytest.raises(ReplayOrderError):
        validate_ingest_seq_strictly_increasing([4, 4])
    with pytest.raises(ReplayOrderError) as ei3:
        validate_ingest_seq_strictly_increasing([0, 1])
    assert ei3.value.code == "INGEST_SEQ_NOT_POSITIVE"


def test_session_profile_enum_values() -> None:
    assert SessionProfileName.MAIN.value == "main"
    assert SessionProfileName.WEEKEND.value == "weekend"
