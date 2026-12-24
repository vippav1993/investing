from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from moex_agent.core.enums import AssetType, OrderSide, OrderStatus
from moex_agent.core.messages import OrderIntent
from moex_agent.oms.ids import OrderIdBook, OrderIdentityMismatchError
from moex_agent.oms.recovery import classify_startup_recovery
from moex_agent.oms.wal import (
    WAL_SYNCHRONOUS_COMMIT_SQL,
    WalOrderStateError,
    assert_wal_written_before_network_send,
    build_wal_record,
)

T0 = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)


def _book() -> OrderIdBook:
    return OrderIdBook(order_uuid=uuid4(), intent_id=uuid4(), idempotency_keys=(uuid4(),))


def _intent() -> OrderIntent:
    return OrderIntent(
        intent_id=uuid4(),
        idempotency_key=uuid4(),
        signal_id=uuid4(),
        trace_id="abcdef1234567890",
        account_id="123456",
        instrument_uid="uid-1",
        ticker="SBER",
        class_code="TQBR",
        asset_type=AssetType.EQUITY,
        side=OrderSide.BUY,
        qty_lots=10,
        limit_price=Decimal("300.10"),
        created_at=T0,
        expires_at=T0 + timedelta(seconds=30),
    )


def test_idempotency_key_rotation_and_never_reuse() -> None:
    b0 = _book()
    k0 = b0.latest_idempotency_key
    k1 = uuid4()
    b1 = b0.with_new_idempotency_key(k1)
    assert b1.latest_idempotency_key == k1
    assert b1.idempotency_keys == (k0, k1)
    assert b0.latest_idempotency_key == k0  # frozen original unchanged
    with pytest.raises(OrderIdentityMismatchError):
        b1.with_new_idempotency_key(k0)
    with pytest.raises(OrderIdentityMismatchError):
        b1.with_new_idempotency_key(k1)


def test_ack_and_order_request_id_check() -> None:
    b = _book()
    k = b.latest_idempotency_key
    with pytest.raises(OrderIdentityMismatchError):
        b.register_broker_ack(exchange_order_id="EX-1", order_request_id=uuid4())
    with pytest.raises(OrderIdentityMismatchError):
        b.register_broker_ack(exchange_order_id="", order_request_id=k)

    b1 = b.register_broker_ack(
        exchange_order_id="EX-1", order_request_id=k, trade_order_id="TO-99", trade_intent_id="TI-1"
    )
    assert b1.current_exchange_order_id == "EX-1"
    assert b1.exchange_order_ids_history == ("EX-1",)
    assert b1.trade_order_id == "TO-99"
    assert b1.trade_intent_id == "TI-1"

    b2 = b1.register_broker_ack(exchange_order_id="EX-1", order_request_id=None)
    assert b2.exchange_order_ids_history == ("EX-1",)
    assert b2.trade_order_id == "TO-99"


def test_provisional_stream_ids_separated_from_exchange_ids() -> None:
    b = _book()
    b1 = b.register_broker_ack(exchange_order_id="EX-1", order_request_id=b.latest_idempotency_key)
    p1 = b1.register_provisional_stream_id("INT-777")
    assert p1.provisional_stream_ids == ("INT-777",)
    assert p1.exchange_order_ids_history == ("EX-1",)
    assert p1.register_provisional_stream_id("INT-777") is p1
    assert p1.register_provisional_stream_id("EX-1") is p1
    with pytest.raises(OrderIdentityMismatchError):
        p1.register_provisional_stream_id("")


def test_forts_clearing_reissue_keeps_trade_order_id_and_history() -> None:
    b = _book()
    b = b.register_broker_ack(
        exchange_order_id="EX-OLD",
        order_request_id=b.latest_idempotency_key,
        trade_order_id="TRADE-TICKET-1",
    )
    re = b.record_clearing_or_exchange_reissue(new_exchange_order_id="EX-NEW")
    assert re.current_exchange_order_id == "EX-NEW"
    assert re.trade_order_id == "TRADE-TICKET-1"  # unchanged across clearing
    assert re.exchange_order_ids_history == ("EX-OLD", "EX-NEW")
    assert re.exchange_lookup_ids() == ("EX-OLD", "EX-NEW")
    re2 = re.record_clearing_or_exchange_reissue(
        new_exchange_order_id="EX-NEW", trade_order_id="TRADE-TICKET-2"
    )
    assert re2.exchange_order_ids_history == ("EX-OLD", "EX-NEW")  # dedup history
    assert re2.trade_order_id == "TRADE-TICKET-2"
    with pytest.raises(OrderIdentityMismatchError):
        re.record_clearing_or_exchange_reissue(new_exchange_order_id="")


def test_wal_record_and_guard() -> None:
    assert WAL_SYNCHRONOUS_COMMIT_SQL == "SET LOCAL synchronous_commit = on"
    intent = _intent()
    h64 = "c" * 64
    r1 = build_wal_record(intent, risk_decision_id=uuid4(), limits_sha256=h64, now=T0)
    r2 = build_wal_record(
        intent, risk_decision_id=r1["risk_decision_id"], limits_sha256=h64, now=T0
    )
    assert r1["payload_sha256"] == r2["payload_sha256"]
    assert r1["limit_price"] == Decimal("300.10")
    assert len(r1["payload_sha256"]) == 64
    with pytest.raises(WalOrderStateError) as ei:
        build_wal_record(intent, risk_decision_id=uuid4(), limits_sha256="short", now=T0)
    assert ei.value.code == "WAL_LIMITS_HASH_INVALID"

    assert_wal_written_before_network_send(OrderStatus.WAL_WRITTEN)
    for st in OrderStatus:
        if st != OrderStatus.WAL_WRITTEN:
            with pytest.raises(WalOrderStateError) as ex:
                assert_wal_written_before_network_send(st)
            assert ex.value.code == "WAL_NOT_COMMITTED"


@pytest.mark.parametrize("st", list(OrderStatus))
def test_recovery_matrix_all_statuses(st: OrderStatus) -> None:
    action_fresh = classify_startup_recovery(
        st, signal_valid_until=T0 + timedelta(minutes=5), now=T0
    )
    action_expired = classify_startup_recovery(st, signal_valid_until=T0, now=T0)
    if st in (OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED):
        assert action_fresh == "ALREADY_TERMINAL_NOOP"
        assert action_expired == "ALREADY_TERMINAL_NOOP"
    elif st in (OrderStatus.CREATED, OrderStatus.RISK_APPROVED, OrderStatus.WAL_WRITTEN):
        assert action_fresh == "RECONCILE_BEFORE_ANY_SEND"
        assert action_expired == "EXPIRE_NO_CATCHUP"
    else:
        assert action_fresh == "RECONCILE_OPEN_BROKER_ORDER"
        assert action_expired == "RECONCILE_OPEN_BROKER_ORDER"
