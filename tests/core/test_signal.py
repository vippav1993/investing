from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from moex_agent.core.signal import Direction, Signal, SignalSource

T0 = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)


def make_signal(**overrides: object) -> Signal:
    base: dict[str, object] = {
        "signal_id": uuid4(),
        "strategy_id": "mom_vol_baseline_v1",
        "code_version": "abc1234",
        "source": SignalSource.QUANT_RULE,
        "instrument_uid": "e6123145-9665-43e0-8413-cd61b8aa9b13",
        "ticker": "SBER",
        "class_code": "TQBR",
        "direction": Direction.LONG,
        "horizon_seconds": 5 * 86400,
        "generated_at": T0,
        "data_asof": T0 - timedelta(seconds=5),
        "valid_until": T0 + timedelta(hours=4),
        "ref_price": Decimal("300.50"),
        "max_entry_price": Decimal("301.00"),
        "risk_budget_rub": Decimal("5000"),
    }
    base.update(overrides)
    return Signal.model_validate(base)


def test_valid_long_defaults() -> None:
    s = make_signal()
    assert s.direction is Direction.LONG
    assert s.schema_version == 1
    assert s.evidence_refs == []
    assert s.confidence is None
    assert s.invalidation_price is None
    assert s.min_entry_price is None


def test_valid_short_and_flat() -> None:
    s_short = make_signal(
        direction=Direction.SHORT, max_entry_price=None, min_entry_price=Decimal("299.00")
    )
    assert s_short.direction is Direction.SHORT
    s_flat = make_signal(direction=Direction.FLAT, max_entry_price=None, min_entry_price=None)
    assert s_flat.direction is Direction.FLAT


def test_long_max_entry_price_may_be_alone_and_with_min() -> None:
    make_signal(direction=Direction.LONG, max_entry_price=Decimal("301"))
    make_signal(
        direction=Direction.LONG, max_entry_price=Decimal("301"), min_entry_price=Decimal("290")
    )


@pytest.mark.parametrize(
    ("source", "max_ttl", "bad_ttl"),
    [
        (SignalSource.LLM_AGENT, timedelta(minutes=30), timedelta(minutes=30, seconds=1)),
        (SignalSource.ML_MODEL, timedelta(hours=4), timedelta(hours=4, seconds=1)),
        (SignalSource.QUANT_RULE, timedelta(hours=24), timedelta(hours=24, seconds=1)),
    ],
)
def test_ttl_boundaries_per_source(
    source: SignalSource, max_ttl: timedelta, bad_ttl: timedelta
) -> None:
    ok = make_signal(source=source, valid_until=T0 + max_ttl)
    assert ok.valid_until - ok.generated_at == max_ttl
    with pytest.raises(ValidationError, match="TTL"):
        make_signal(source=source, valid_until=T0 + bad_ttl)


@pytest.mark.parametrize(
    "override",
    [
        {"data_asof": T0 + timedelta(seconds=1)},
        {"valid_until": T0},
        {"valid_until": T0 - timedelta(seconds=1)},
        {"data_asof": T0 + timedelta(seconds=1), "valid_until": T0 + timedelta(hours=2)},
    ],
)
def test_time_order_invariants(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make_signal(**override)


def test_data_asof_equal_generated_at_allowed() -> None:
    s = make_signal(data_asof=T0, generated_at=T0)
    assert s.data_asof == s.generated_at


def test_long_requires_max_entry_price() -> None:
    with pytest.raises(ValidationError, match="LONG"):
        make_signal(direction=Direction.LONG, max_entry_price=None)
    with pytest.raises(ValidationError):
        make_signal(direction=Direction.LONG, max_entry_price=None, min_entry_price=Decimal("1"))


def test_short_requires_min_entry_price() -> None:
    with pytest.raises(ValidationError, match="SHORT"):
        make_signal(direction=Direction.SHORT, min_entry_price=None)
    with pytest.raises(ValidationError):
        make_signal(direction=Direction.SHORT, min_entry_price=None, max_entry_price=Decimal("500"))


@pytest.mark.parametrize("field", ["generated_at", "data_asof", "valid_until"])
def test_naive_datetime_rejected(field: str) -> None:
    naive = datetime(2026, 12, 23, 12, 0, 0)
    overrides = {field: naive}
    if field == "valid_until":
        overrides["valid_until"] = naive
        with pytest.raises(ValidationError):
            make_signal(generated_at=datetime(2026, 12, 23, 11, 0, 0, tzinfo=UTC), **overrides)
    else:
        with pytest.raises(ValidationError):
            make_signal(**overrides)


def test_naive_valid_until_explicit() -> None:
    with pytest.raises(ValidationError):
        make_signal(valid_until=datetime(2026, 12, 23, 15, 0, 0))


def test_aware_non_utc_offset_allowed_by_spec_aware_datetime() -> None:
    msk = timezone(timedelta(hours=3))
    s = make_signal(
        generated_at=T0.astimezone(msk),
        data_asof=(T0 - timedelta(minutes=1)).astimezone(msk),
        valid_until=(T0 + timedelta(hours=1)).astimezone(msk),
    )
    assert s.generated_at.utcoffset() == timedelta(hours=3)


@pytest.mark.parametrize("extra", [{"action": "SELL"}, {"order_id": "123"}, {"unknown_field": 1}])
def test_extra_forbid(extra: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="extra_forbidden"):
        make_signal(**extra)


@pytest.mark.parametrize(
    "overrides",
    [
        {"ref_price": Decimal("0")},
        {"ref_price": Decimal("-1")},
        {"risk_budget_rub": Decimal("0")},
        {"risk_budget_rub": Decimal("-10")},
        {"max_entry_price": Decimal("0")},
        {"max_entry_price": Decimal("-5")},
        {"min_entry_price": Decimal("0")},
        {"horizon_seconds": 0},
        {"horizon_seconds": -10},
        {"confidence": -0.0001},
        {"confidence": 1.0001},
        {"code_version": "abc123"},
        {"code_version": ""},
        {"strategy_id": ""},
        {"strategy_id": "x" * 65},
        {"instrument_uid": ""},
        {"ticker": ""},
        {"class_code": ""},
        {"invalidation_price": Decimal("0")},
    ],
)
def test_field_constraints_fail(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make_signal(**overrides)


def test_field_boundaries_pass() -> None:
    s = make_signal(confidence=0.0, code_version="1234567", invalidation_price=Decimal("280.00"))
    assert s.confidence == 0.0
    s2 = make_signal(confidence=1.0, invalidation_note="Close below prior swing low")
    assert s2.confidence == 1.0 and s2.invalidation_note is not None


def test_decimal_precision_and_independent_evidence_lists() -> None:
    s1 = make_signal(ref_price=Decimal("123.4567890123456789"), evidence_refs=["doc-1"])
    s2 = make_signal()
    s1.evidence_refs.append("doc-2")
    assert s2.evidence_refs == []
    dumped = s1.model_dump(mode="json")
    assert dumped["ref_price"] == "123.4567890123456789"
    restored = Signal.model_validate(dumped)
    assert restored.ref_price == Decimal("123.4567890123456789")
    assert restored == s1


@given(
    source=st.sampled_from(list(SignalSource)),
    ttl_offset_seconds=st.integers(min_value=-5, max_value=90000),
    direction=st.sampled_from(list(Direction)),
    max_entry=st.none() | st.decimals(min_value="0.01", max_value="100000", places=2),
    min_entry=st.none() | st.decimals(min_value="0.01", max_value="100000", places=2),
)
def test_hypothesis_signal_invariants_match_reference(
    source: SignalSource,
    ttl_offset_seconds: int,
    direction: Direction,
    max_entry: Decimal | None,
    min_entry: Decimal | None,
) -> None:
    max_ttls = {
        SignalSource.LLM_AGENT: timedelta(minutes=30),
        SignalSource.ML_MODEL: timedelta(hours=4),
        SignalSource.QUANT_RULE: timedelta(hours=24),
    }
    # 3600-second base TTL plus deterministic offsets bounded per source.
    base_offsets = {
        SignalSource.LLM_AGENT: st.integers(min_value=-5, max_value=1805),
        SignalSource.ML_MODEL: st.integers(min_value=-5, max_value=14405),
        SignalSource.QUANT_RULE: st.integers(min_value=-5, max_value=86405),
    }
    _ = base_offsets
    ttl_seconds = {
        SignalSource.LLM_AGENT: 1800,
        SignalSource.ML_MODEL: 14400,
        SignalSource.QUANT_RULE: 86400,
    }[source] + ttl_offset_seconds
    valid_until = T0 + timedelta(seconds=ttl_seconds)
    data_asof = T0 - timedelta(seconds=1)
    should_pass = (
        ttl_seconds > 0
        and ttl_seconds <= int(max_ttls[source].total_seconds())
        and (direction != Direction.LONG or max_entry is not None)
        and (direction != Direction.SHORT or min_entry is not None)
    )
    payload = {
        "signal_id": uuid4(),
        "strategy_id": "s1",
        "code_version": "abcdef0",
        "source": source,
        "instrument_uid": "uid1",
        "ticker": "GAZP",
        "class_code": "TQBR",
        "direction": direction,
        "horizon_seconds": 3600,
        "generated_at": T0,
        "data_asof": data_asof,
        "valid_until": valid_until,
        "ref_price": Decimal("100"),
        "max_entry_price": max_entry,
        "min_entry_price": min_entry,
        "risk_budget_rub": Decimal("1000"),
    }
    if should_pass:
        sig = Signal.model_validate(payload)
        assert sig.source == source
    else:
        with pytest.raises(ValidationError):
            Signal.model_validate(payload)
