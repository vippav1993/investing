from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from moex_agent.core.enums import OrderStatus
from moex_agent.oms.state_machine import (
    TERMINAL_STATUSES,
    InvalidOrderTransitionError,
    OverfillError,
    allowed_targets,
    apply_fill_lots,
    can_transition,
    is_terminal,
    status_for_fill_progression,
    transition,
)

ALL_STATUSES = list(OrderStatus)


def test_transitions_cover_all_statuses() -> None:
    assert len(ALL_STATUSES) == 12
    assert set(ALL_STATUSES) == set(OrderStatus)


@pytest.mark.parametrize("src", ALL_STATUSES, ids=lambda s: s.value)
def test_exhaustive_transition_matrix_row(src: OrderStatus) -> None:
    expected_targets = allowed_targets(src)
    for dst in ALL_STATUSES:
        expected_ok = dst in expected_targets
        assert can_transition(src, dst) is expected_ok
        if expected_ok:
            assert transition(src, dst) is dst
        else:
            with pytest.raises(InvalidOrderTransitionError) as exc_info:
                transition(src, dst)
            assert exc_info.value.src is src
            assert exc_info.value.dst is dst
            assert src.value in str(exc_info.value) and dst.value in str(exc_info.value)


def test_terminal_statuses_exact_set() -> None:
    assert (
        frozenset(
            {OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED}
        )
        == TERMINAL_STATUSES
    )
    for s in ALL_STATUSES:
        assert is_terminal(s) is (s in TERMINAL_STATUSES)
        if is_terminal(s):
            assert allowed_targets(s) == frozenset()


@pytest.mark.parametrize(
    ("src", "dst"),
    [
        (OrderStatus.CREATED, OrderStatus.WAL_WRITTEN),
        (OrderStatus.CREATED, OrderStatus.SENT),
        (OrderStatus.CREATED, OrderStatus.FILLED),
        (OrderStatus.RISK_APPROVED, OrderStatus.SENT),
        (OrderStatus.WAL_WRITTEN, OrderStatus.ACKED),
        (OrderStatus.WAL_WRITTEN, OrderStatus.FILLED),
        (OrderStatus.SUBMISSION_UNKNOWN, OrderStatus.SENT),
        (OrderStatus.ACKED, OrderStatus.SENT),
        (OrderStatus.FILLED, OrderStatus.CANCELED),
        (OrderStatus.CANCELED, OrderStatus.ACKED),
        (OrderStatus.REJECTED, OrderStatus.SENT),
        (OrderStatus.EXPIRED, OrderStatus.SENT),
    ],
)
def test_key_forbidden_transitions(src: OrderStatus, dst: OrderStatus) -> None:
    with pytest.raises(InvalidOrderTransitionError):
        transition(src, dst)


def test_canonical_spec_chain_allowed() -> None:
    chain = [
        OrderStatus.CREATED,
        OrderStatus.RISK_APPROVED,
        OrderStatus.WAL_WRITTEN,
        OrderStatus.SENT,
        OrderStatus.ACKED,
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.FILLED,
    ]
    cur = chain[0]
    for nxt in chain[1:]:
        cur = transition(cur, nxt)
    assert cur == OrderStatus.FILLED


@given(src=st.sampled_from(ALL_STATUSES), dst=st.sampled_from(ALL_STATUSES))
def test_hypothesis_transition_consistency(src: OrderStatus, dst: OrderStatus) -> None:
    if can_transition(src, dst):
        assert transition(src, dst) is dst
        assert not is_terminal(src)
    else:
        with pytest.raises(InvalidOrderTransitionError):
            transition(src, dst)


@given(st.sampled_from(list(TERMINAL_STATUSES)), st.sampled_from(ALL_STATUSES))
def test_hypothesis_terminal_never_transitions(src: OrderStatus, dst: OrderStatus) -> None:
    assert is_terminal(src)
    assert not can_transition(src, dst)
    with pytest.raises(InvalidOrderTransitionError):
        transition(src, dst)


@given(st.integers(min_value=-5, max_value=0), st.integers(min_value=1, max_value=100))
def test_hypothesis_submission_unknown_never_sends_directly(_unused: int, n: int) -> None:
    assert not can_transition(OrderStatus.SUBMISSION_UNKNOWN, OrderStatus.SENT)
    with pytest.raises(InvalidOrderTransitionError):
        transition(OrderStatus.SUBMISSION_UNKNOWN, OrderStatus.SENT)
    assert n >= 1


def test_apply_fill_lots_all_branches() -> None:
    assert apply_fill_lots(10, 3, 4) == 7
    assert apply_fill_lots(10, 7, 3) == 10
    with pytest.raises(ValueError, match="qty_requested_lots"):
        apply_fill_lots(0, 0, 1)
    with pytest.raises(ValueError, match="qty_filled_lots_before"):
        apply_fill_lots(10, -1, 1)
    with pytest.raises(ValueError, match="delta_lots"):
        apply_fill_lots(10, 0, 0)
    with pytest.raises(ValueError, match="delta_lots"):
        apply_fill_lots(10, 0, -2)
    with pytest.raises(OverfillError):
        apply_fill_lots(10, 8, 3)


def test_status_for_fill_progression_all_branches() -> None:
    assert status_for_fill_progression(10, 4) is OrderStatus.PARTIALLY_FILLED
    assert status_for_fill_progression(10, 10) is OrderStatus.FILLED
    with pytest.raises(ValueError, match="qty_requested_lots"):
        status_for_fill_progression(0, 1)
    with pytest.raises(ValueError, match="qty_filled_lots must be > 0"):
        status_for_fill_progression(10, 0)
    with pytest.raises(OverfillError):
        status_for_fill_progression(10, 11)


@given(
    requested=st.integers(min_value=1, max_value=100_000),
    before=st.integers(min_value=0, max_value=100_000),
    delta=st.integers(min_value=1, max_value=100_000),
)
def test_hypothesis_fill_progression_invariants(requested: int, before: int, delta: int) -> None:
    valid = before <= requested and before + delta <= requested
    if valid:
        new_total = apply_fill_lots(requested, before, delta)
        assert new_total == before + delta
        status = status_for_fill_progression(requested, new_total)
        if new_total == requested:
            assert status is OrderStatus.FILLED
        else:
            assert status is OrderStatus.PARTIALLY_FILLED
    else:
        with pytest.raises((OverfillError, ValueError)):
            status_for_fill_progression(requested, before + delta)
