from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from moex_agent.core.enums import KillSwitchMode, OrderTypeKind, PositionEffect
from moex_agent.risk.kill_switch import (
    HUMAN_TRIGGERS,
    LOSS_TO_CANCEL_ONLY_TRIGGERS,
    LOSS_TO_HALT_NEW_TRIGGERS,
    TECH_HALT_TRIGGERS,
    KillSwitchPolicyError,
    KillSwitchSnapshot,
    allows_cancel_in_mode,
    allows_new_order_in_mode,
    apply_kill_switch_trigger,
    compute_max_closing_lots,
    escalate_cancel_only_to_reduce_only,
    reset_kill_switch,
)

T0 = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)


def test_initial_and_all_trigger_families() -> None:
    normal = KillSwitchSnapshot.initial_normal(T0)
    assert normal.mode is KillSwitchMode.NORMAL
    assert normal.trigger_class == "NONE"

    for code in sorted(TECH_HALT_TRIGGERS):
        s = apply_kill_switch_trigger(normal, trigger_code=code, occurred_at=T0)
        assert s.mode is KillSwitchMode.HALT_NEW and s.trigger_class == "TECHNICAL"
        assert s.cooldown_until == T0 + timedelta(minutes=15)
        assert s.state_version == 2

    for code in sorted(LOSS_TO_HALT_NEW_TRIGGERS):
        s = apply_kill_switch_trigger(normal, trigger_code=code, occurred_at=T0)
        assert s.mode is KillSwitchMode.HALT_NEW and s.trigger_class == "LOSS_OR_DD"
        assert s.cooldown_until is None

    for code in sorted(LOSS_TO_CANCEL_ONLY_TRIGGERS):
        s = apply_kill_switch_trigger(normal, trigger_code=code, occurred_at=T0)
        assert s.mode is KillSwitchMode.CANCEL_ONLY and s.trigger_class == "LOSS_OR_DD"

    expected_map = {
        "HUMAN_HALT_NEW": KillSwitchMode.HALT_NEW,
        "HUMAN_CANCEL_ONLY": KillSwitchMode.CANCEL_ONLY,
        "HUMAN_REDUCE_ONLY": KillSwitchMode.REDUCE_ONLY,
    }
    assert frozenset(expected_map) == HUMAN_TRIGGERS
    for code in sorted(HUMAN_TRIGGERS):
        s = apply_kill_switch_trigger(normal, trigger_code=code, occurred_at=T0)
        assert s.mode is expected_map[code] and s.trigger_class == "HUMAN"


def test_custom_cooldown_minimum_and_unknown_trigger() -> None:
    normal = KillSwitchSnapshot.initial_normal(T0)
    with pytest.raises(KillSwitchPolicyError) as ei:
        apply_kill_switch_trigger(
            normal, trigger_code="TECH_STREAM_STALE", occurred_at=T0, tech_cooldown_minutes=5
        )
    assert ei.value.code == "KS_COOLDOWN_BELOW_15M"
    with pytest.raises(KillSwitchPolicyError) as ei2:
        apply_kill_switch_trigger(normal, trigger_code="BOGUS_TRIGGER", occurred_at=T0)
    assert ei2.value.code == "KS_UNKNOWN_TRIGGER"


def test_escalation_and_non_deescalation_rules() -> None:
    tech = apply_kill_switch_trigger(
        KillSwitchSnapshot.initial_normal(T0), trigger_code="TECH_STREAM_STALE", occurred_at=T0
    )
    repeat = apply_kill_switch_trigger(
        tech, trigger_code="TECH_REJECT_STREAK", occurred_at=T0 + timedelta(minutes=3)
    )
    assert repeat.cooldown_until == tech.cooldown_until  # repeated stale must not extend forever
    assert repeat.triggered_at == tech.triggered_at
    assert repeat.trigger_code == "TECH_REJECT_STREAK"

    loss = apply_kill_switch_trigger(
        tech, trigger_code="RISK_DD_KILL", occurred_at=T0 + timedelta(minutes=5)
    )
    assert loss.mode is KillSwitchMode.CANCEL_ONLY and loss.trigger_class == "LOSS_OR_DD"

    still_cancel = apply_kill_switch_trigger(
        loss, trigger_code="TECH_STREAM_STALE", occurred_at=T0 + timedelta(minutes=6)
    )
    assert still_cancel is loss
    human_halt = apply_kill_switch_trigger(
        loss, trigger_code="HUMAN_HALT_NEW", occurred_at=T0 + timedelta(minutes=7)
    )
    assert human_halt is loss

    escalated = escalate_cancel_only_to_reduce_only(loss, occurred_at=T0 + timedelta(minutes=8))
    assert escalated.mode is KillSwitchMode.REDUCE_ONLY
    assert escalated.trigger_class == "LOSS_OR_DD"
    assert escalated.triggered_at == loss.triggered_at
    assert escalated.state_version == loss.state_version + 1

    with pytest.raises(KillSwitchPolicyError) as ei:
        escalate_cancel_only_to_reduce_only(tech, occurred_at=T0)
    assert ei.value.code == "KS_ESCALATION_REQUIRES_CANCEL_ONLY"

    after_reduce = apply_kill_switch_trigger(
        escalated, trigger_code="HUMAN_CANCEL_ONLY", occurred_at=T0 + timedelta(minutes=9)
    )
    assert after_reduce is escalated

    from_normal_human_reduce = apply_kill_switch_trigger(
        KillSwitchSnapshot.initial_normal(T0), trigger_code="HUMAN_REDUCE_ONLY", occurred_at=T0
    )
    assert from_normal_human_reduce.mode is KillSwitchMode.REDUCE_ONLY


def test_reset_rules_human_and_technical() -> None:
    normal = KillSwitchSnapshot.initial_normal(T0)
    assert (
        reset_kill_switch(
            normal, actor=None, reconcile_clean=True, reconcile_completed_at=T0, now=T0
        )
        is normal
    )

    dd = apply_kill_switch_trigger(normal, trigger_code="RISK_DD_KILL", occurred_at=T0)
    with pytest.raises(KillSwitchPolicyError) as e1:
        reset_kill_switch(dd, actor="u1", reconcile_clean=False, reconcile_completed_at=T0, now=T0)
    assert e1.value.code == "KS_RESET_REQUIRES_RECONCILE"
    with pytest.raises(KillSwitchPolicyError) as e2:
        reset_kill_switch(dd, actor=None, reconcile_clean=True, reconcile_completed_at=T0, now=T0)
    assert e2.value.code == "KS_RESET_REQUIRES_ACTOR"
    with pytest.raises(KillSwitchPolicyError) as e2b:
        reset_kill_switch(dd, actor="  ", reconcile_clean=True, reconcile_completed_at=T0, now=T0)
    assert e2b.value.code == "KS_RESET_REQUIRES_ACTOR"
    with pytest.raises(KillSwitchPolicyError) as e3:
        reset_kill_switch(dd, actor="u1", reconcile_clean=True, reconcile_completed_at=None, now=T0)
    assert e3.value.code == "KS_RESET_REQUIRES_RECONCILE"

    ok_dd = reset_kill_switch(
        dd,
        actor="head_of_risk",
        reconcile_clean=True,
        reconcile_completed_at=T0 + timedelta(minutes=20),
        now=T0 + timedelta(minutes=21),
    )
    assert ok_dd.mode is KillSwitchMode.NORMAL
    assert ok_dd.trigger_class == "NONE"
    assert ok_dd.acknowledged_by == "head_of_risk"
    assert ok_dd.trigger_code == "HUMAN_RESET_BY:head_of_risk"

    tech = apply_kill_switch_trigger(normal, trigger_code="TECH_STREAM_STALE", occurred_at=T0)
    with pytest.raises(KillSwitchPolicyError) as e4:
        reset_kill_switch(
            tech,
            actor="ops",
            reconcile_clean=True,
            reconcile_completed_at=T0 + timedelta(minutes=14),
            now=T0 + timedelta(minutes=14, seconds=59),
        )
    assert e4.value.code == "KS_RESET_COOLDOWN_ACTIVE"

    tech_no_cd = tech.model_copy(update={"cooldown_until": None})
    with pytest.raises(KillSwitchPolicyError) as e5:
        reset_kill_switch(
            tech_no_cd,
            actor="ops",
            reconcile_clean=True,
            reconcile_completed_at=T0,
            now=T0 + timedelta(hours=2),
        )
    assert e5.value.code == "KS_RESET_COOLDOWN_ACTIVE"

    at_boundary = reset_kill_switch(
        tech,
        actor="ops",
        reconcile_clean=True,
        reconcile_completed_at=T0 + timedelta(minutes=15),
        now=T0 + timedelta(minutes=15),
    )
    assert at_boundary.mode is KillSwitchMode.NORMAL
    assert at_boundary.acknowledged_by == "ops"
    assert at_boundary.trigger_code == "TECH_RECONCILE_COOLDOWN_RESET"

    # Human-triggered HALT_NEW also requires explicit human actor.
    hh = apply_kill_switch_trigger(normal, trigger_code="HUMAN_HALT_NEW", occurred_at=T0)
    ok_hh = reset_kill_switch(
        hh, actor="boss", reconcile_clean=True, reconcile_completed_at=T0, now=T0
    )
    assert ok_hh.acknowledged_by == "boss"


def test_snapshot_consistency_validator() -> None:
    with pytest.raises(ValueError):
        KillSwitchSnapshot(
            mode=KillSwitchMode.NORMAL, trigger_class="TECHNICAL", trigger_code="X", triggered_at=T0
        )
    with pytest.raises(ValueError):
        KillSwitchSnapshot(
            mode=KillSwitchMode.HALT_NEW, trigger_class="NONE", trigger_code="X", triggered_at=T0
        )


def test_new_order_and_cancel_permissions_matrix() -> None:
    assert allows_new_order_in_mode(
        KillSwitchMode.NORMAL, PositionEffect.OPEN, OrderTypeKind.MARKET
    )
    assert allows_new_order_in_mode(
        KillSwitchMode.NORMAL, PositionEffect.CLOSE, OrderTypeKind.LIMIT
    )
    for mode in (KillSwitchMode.HALT_NEW, KillSwitchMode.CANCEL_ONLY):
        assert not allows_new_order_in_mode(mode, PositionEffect.OPEN, OrderTypeKind.LIMIT)
        assert allows_new_order_in_mode(mode, PositionEffect.CLOSE, OrderTypeKind.LIMIT)
        assert not allows_new_order_in_mode(mode, PositionEffect.CLOSE, OrderTypeKind.MARKET)
    assert not allows_new_order_in_mode(
        KillSwitchMode.REDUCE_ONLY, PositionEffect.OPEN, OrderTypeKind.LIMIT
    )
    assert allows_new_order_in_mode(
        KillSwitchMode.REDUCE_ONLY, PositionEffect.CLOSE, OrderTypeKind.LIMIT
    )
    assert not allows_new_order_in_mode(
        KillSwitchMode.REDUCE_ONLY, PositionEffect.CLOSE, OrderTypeKind.MARKET
    )

    for mode in KillSwitchMode:
        assert allows_cancel_in_mode(mode) is True
    assert allows_cancel_in_mode("BROKEN") is False  # type: ignore[arg-type]


def test_closing_lots_never_reverses_position() -> None:
    assert compute_max_closing_lots(0, 0) == 0
    assert compute_max_closing_lots(10, 4) == 6
    assert compute_max_closing_lots(10, 10) == 0
    assert compute_max_closing_lots(10, 15) == 0
    assert compute_max_closing_lots(-10, 3) == 7
    assert compute_max_closing_lots(10, -2) == 10


@given(
    position=st.integers(min_value=-10000, max_value=10000),
    pending=st.integers(min_value=-100, max_value=20000),
)
def test_hypothesis_closing_qty_bounded(position: int, pending: int) -> None:
    q = compute_max_closing_lots(position, pending)
    assert 0 <= q <= abs(position)
