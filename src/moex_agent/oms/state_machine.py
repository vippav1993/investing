"""Deterministic OMS order state machine (spec §6). Pure domain module, 100% branch-tested."""

from typing import Final

from moex_agent.core.enums import OrderStatus

TERMINAL_STATUSES: Final[frozenset[OrderStatus]] = frozenset(
    {
        OrderStatus.FILLED,
        OrderStatus.CANCELED,
        OrderStatus.REJECTED,
        OrderStatus.EXPIRED,
    }
)

_TRANSITIONS: Final[dict[OrderStatus, frozenset[OrderStatus]]] = {
    OrderStatus.CREATED: frozenset(
        {
            OrderStatus.RISK_APPROVED,
            OrderStatus.REJECTED,
            OrderStatus.CANCELED,
            OrderStatus.EXPIRED,
        }
    ),
    OrderStatus.RISK_APPROVED: frozenset(
        {
            OrderStatus.WAL_WRITTEN,
            OrderStatus.REJECTED,
            OrderStatus.CANCELED,
            OrderStatus.EXPIRED,
        }
    ),
    OrderStatus.WAL_WRITTEN: frozenset(
        {OrderStatus.SENT, OrderStatus.CANCELED, OrderStatus.EXPIRED}
    ),
    # Fills/cancels/rejects can arrive on OrderStateStream before unary HTTP ACK (race-safe).
    OrderStatus.SENT: frozenset(
        {
            OrderStatus.ACKED,
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.REJECTED,
            OrderStatus.EXPIRED,
            OrderStatus.SUBMISSION_UNKNOWN,
        }
    ),
    # Resolution ONLY via reconcile. Never SUBMISSION_UNKNOWN -> SENT (no blind resend).
    OrderStatus.SUBMISSION_UNKNOWN: frozenset(
        {
            OrderStatus.ACKED,
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.REJECTED,
            OrderStatus.EXPIRED,
        }
    ),
    OrderStatus.ACKED: frozenset(
        {
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.REJECTED,
            OrderStatus.EXPIRED,
            OrderStatus.REPLACING,
        }
    ),
    OrderStatus.PARTIALLY_FILLED: frozenset(
        {
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.REJECTED,
            OrderStatus.EXPIRED,
            OrderStatus.REPLACING,
        }
    ),
    OrderStatus.REPLACING: frozenset(
        {
            OrderStatus.ACKED,
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.REJECTED,
            OrderStatus.EXPIRED,
            OrderStatus.SUBMISSION_UNKNOWN,
        }
    ),
    OrderStatus.FILLED: frozenset(),
    OrderStatus.CANCELED: frozenset(),
    OrderStatus.REJECTED: frozenset(),
    OrderStatus.EXPIRED: frozenset(),
}


class InvalidOrderTransitionError(ValueError):
    def __init__(self, src: OrderStatus, dst: OrderStatus) -> None:
        super().__init__(f"Invalid order transition: {src.value} -> {dst.value}")
        self.src = src
        self.dst = dst


class OverfillError(ValueError):
    def __init__(self, message: str) -> None:
        super().__init__(message)


def allowed_targets(src: OrderStatus) -> frozenset[OrderStatus]:
    return _TRANSITIONS[src]


def is_terminal(status: OrderStatus) -> bool:
    return status in TERMINAL_STATUSES


def can_transition(src: OrderStatus, dst: OrderStatus) -> bool:
    return dst in _TRANSITIONS[src]


def transition(src: OrderStatus, dst: OrderStatus) -> OrderStatus:
    if not can_transition(src, dst):
        raise InvalidOrderTransitionError(src, dst)
    return dst


def apply_fill_lots(qty_requested_lots: int, qty_filled_lots_before: int, delta_lots: int) -> int:
    if qty_requested_lots < 1:
        raise ValueError("qty_requested_lots must be >= 1")
    if qty_filled_lots_before < 0:
        raise ValueError("qty_filled_lots_before must be >= 0")
    if delta_lots <= 0:
        raise ValueError("fill delta_lots must be > 0")
    total = qty_filled_lots_before + delta_lots
    if total > qty_requested_lots:
        raise OverfillError(
            f"Cumulative fills {total} exceed requested {qty_requested_lots} lots (overfill/duplicate)"
        )
    return total


def status_for_fill_progression(qty_requested_lots: int, qty_filled_lots: int) -> OrderStatus:
    if qty_requested_lots < 1:
        raise ValueError("qty_requested_lots must be >= 1")
    if qty_filled_lots <= 0:
        raise ValueError("qty_filled_lots must be > 0 for a fill-driven status")
    if qty_filled_lots > qty_requested_lots:
        raise OverfillError("qty_filled_lots exceeds qty_requested_lots")
    if qty_filled_lots == qty_requested_lots:
        return OrderStatus.FILLED
    return OrderStatus.PARTIALLY_FILLED
