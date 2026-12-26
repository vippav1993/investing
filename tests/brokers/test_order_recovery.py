from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from google.protobuf.timestamp_pb2 import Timestamp
from tests.db.test_phase1_persistence import sample_order

from moex_agent.brokers.tinvest.execution import TInvestSandboxExecutionAdapter
from moex_agent.brokers.tinvest.gen import common_pb2, orders_pb2
from moex_agent.brokers.tinvest.order_recovery import (
    OrderRecoveryError,
    order_state_to_stream_frame,
)
from moex_agent.core.enums import OrderStatus, SessionProfileName
from moex_agent.core.time import SystemClock
from moex_agent.execution.paper_db import db_paper_order_uuid

LOT_SIZE = 10


def _mv(value: str, currency: str = "rub") -> common_pb2.MoneyValue:
    total_nano = int(Decimal(value) * Decimal(1_000_000_000))
    units, nano = divmod(total_nano, 1_000_000_000)
    return common_pb2.MoneyValue(units=units, nano=nano, currency=currency)


def test_unary_order_state_maps_lots_to_shares_and_keeps_real_trade_ids() -> None:
    now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    ts = Timestamp()
    ts.FromDatetime(now)
    lot_size_seen: list[datetime] = []

    def lot_size_at(ts_val: datetime) -> int | None:
        lot_size_seen.append(ts_val)
        return LOT_SIZE

    st = orders_pb2.OrderState(
        order_id="EXCH-9001",
        execution_report_status=orders_pb2.EXECUTION_REPORT_STATUS_FILL,
        lots_requested=2,
        lots_executed=2,
        direction=orders_pb2.ORDER_DIRECTION_BUY,
        instrument_uid="uid-sber",
        ticker="SBER",
        class_code="TQBR",
        currency="rub",
        order_date=ts,
        order_request_id="",
        executed_commission=_mv("3.3"),
        stages=[
            orders_pb2.OrderStage(
                price=_mv("276.40"),
                quantity=2,
                trade_id="TRADE-REAL-77",
                execution_time=ts,
            )
        ],
    )
    frame = order_state_to_stream_frame(
        st,
        account_id="SB-ACCT-1",
        lot_size_for_ts=lot_size_at,
        fallback_request_id="11111111-1111-1111-1111-111111111111",
        received_at=now,
    )
    inner = frame.order_state
    assert inner.account_id == "SB-ACCT-1"
    assert inner.order_id == "EXCH-9001"
    assert inner.order_request_id == "11111111-1111-1111-1111-111111111111"
    assert inner.direction == orders_pb2.ORDER_DIRECTION_BUY
    assert inner.currency == "rub"
    assert len(inner.trades) == 1
    tr = inner.trades[0]
    assert tr.trade_id == "TRADE-REAL-77"
    assert int(tr.quantity) == 20
    assert Decimal(tr.price.units) + Decimal(tr.price.nano) / Decimal("1000000000") == Decimal(
        "276.40"
    )
    assert tr.HasField("date_time")
    assert inner.HasField("completion_time")
    assert lot_size_seen == [now]


def test_unary_order_state_non_terminal_has_no_completion_time_and_preserves_request_id() -> None:
    now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    ts = Timestamp()
    ts.FromDatetime(now)
    st = orders_pb2.OrderState(
        order_id="EXCH-1",
        execution_report_status=orders_pb2.EXECUTION_REPORT_STATUS_NEW,
        lots_requested=1,
        direction=orders_pb2.ORDER_DIRECTION_SELL,
        instrument_uid="uid-1",
        currency="RUB",
        order_request_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        order_date=ts,
    )
    frame = order_state_to_stream_frame(
        st,
        account_id="ACC-X",
        lot_size_for_ts=lambda _t: 1,
        fallback_request_id="fallback-id",
        received_at=now,
    )
    assert frame.order_state.order_request_id == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    assert frame.order_state.lot_size == 0
    assert not frame.order_state.HasField("completion_time")


def test_empty_stage_trade_id_is_never_fabricated() -> None:
    st = orders_pb2.OrderState(
        execution_report_status=orders_pb2.EXECUTION_REPORT_STATUS_FILL,
        direction=orders_pb2.ORDER_DIRECTION_BUY,
        stages=[orders_pb2.OrderStage(quantity=1, trade_id="", price=_mv("10"))],
    )
    with pytest.raises(OrderRecoveryError) as err:
        order_state_to_stream_frame(
            st,
            account_id="A1",
            lot_size_for_ts=lambda _t: 1,
            fallback_request_id="rid",
            received_at=datetime(2026, 12, 26, tzinfo=UTC),
        )
    assert err.value.code == "RECOVERY_STAGE_TRADE_ID_EMPTY"


def test_invalid_stage_quantity_and_missing_lot_size_fail_closed() -> None:
    ts = Timestamp()
    ts.FromDatetime(datetime(2026, 12, 26, tzinfo=UTC))
    st_zero = orders_pb2.OrderState(
        execution_report_status=orders_pb2.EXECUTION_REPORT_STATUS_FILL,
        direction=orders_pb2.ORDER_DIRECTION_BUY,
        stages=[
            orders_pb2.OrderStage(quantity=0, trade_id="T0", price=_mv("10"), execution_time=ts)
        ],
    )
    with pytest.raises(OrderRecoveryError) as e_zero:
        order_state_to_stream_frame(
            st_zero,
            account_id="A1",
            lot_size_for_ts=lambda _t: 1,
            fallback_request_id="rid",
            received_at=datetime(2026, 12, 26, tzinfo=UTC),
        )
    assert e_zero.value.code == "RECOVERY_STAGE_QTY_INVALID"

    st_ok = orders_pb2.OrderState(
        instrument_uid="uid-no-lot",
        execution_report_status=orders_pb2.EXECUTION_REPORT_STATUS_FILL,
        direction=orders_pb2.ORDER_DIRECTION_BUY,
        stages=[
            orders_pb2.OrderStage(quantity=1, trade_id="T1", price=_mv("10"), execution_time=ts)
        ],
    )
    with pytest.raises(OrderRecoveryError) as e_lot:
        order_state_to_stream_frame(
            st_ok,
            account_id="A1",
            lot_size_for_ts=lambda _t: None,
            fallback_request_id="rid",
            received_at=datetime(2026, 12, 26, tzinfo=UTC),
        )
    assert e_lot.value.code == "LOT_SIZE_HISTORY_MISSING"

    with pytest.raises(OrderRecoveryError) as e_acc:
        order_state_to_stream_frame(
            st_ok,
            account_id="",
            lot_size_for_ts=lambda _t: 1,
            fallback_request_id="rid",
            received_at=datetime(2026, 12, 26, tzinfo=UTC),
        )
    assert e_acc.value.code == "RECOVERY_ACCOUNT_EMPTY"


class _CancelRpc:
    def __init__(self) -> None:
        self.cancel_calls: list[object] = []

    async def unary(
        self,
        *,
        service: str,
        method: str,
        request: object,
        response_type: type[object],
        timeout_s: float,
    ) -> object:
        assert method == "CancelSandboxOrder"
        self.cancel_calls.append(request)
        ts = Timestamp()
        ts.FromDatetime(datetime.now(UTC))
        return orders_pb2.CancelOrderResponse(time=ts)


def test_cancel_after_restart_fails_without_context_and_succeeds_after_restore() -> None:
    clock = SystemClock()
    _l, _s, _d, sub = sample_order(clock=clock)
    intent = sub.intent
    order_uuid = db_paper_order_uuid(intent.intent_id)
    ex_id = "SB-EX-RESTART-42"

    rpc1 = _CancelRpc()
    fresh_adapter1 = TInvestSandboxExecutionAdapter(
        rpc1,
        wal_guard=lambda _i: None,
        tick_for=lambda _u: Decimal("0.01"),
        session_resolver=lambda _dt: SessionProfileName.MAIN,
        clock=clock,
    )
    with pytest.raises(Exception) as err_no_ctx:
        asyncio.run(
            fresh_adapter1.cancel_order(
                account_id=intent.account_id, order_uuid=order_uuid, exchange_order_id=ex_id
            )
        )
    assert "ORDER_CONTEXT_MISSING" in str(err_no_ctx.value)

    with pytest.raises(Exception) as err_bad_uuid:
        fresh_adapter1.restore_order_context(
            order_uuid=uuid4(), intent=intent, exchange_order_id=ex_id
        )
    assert "ORDER_CONTEXT_ORDER_UUID_MISMATCH" in str(err_bad_uuid.value)

    rpc2 = _CancelRpc()
    fresh_adapter2 = TInvestSandboxExecutionAdapter(
        rpc2,
        wal_guard=lambda _i: None,
        tick_for=lambda _u: Decimal("0.01"),
        session_resolver=lambda _dt: SessionProfileName.MAIN,
        clock=clock,
    )
    fresh_adapter2.restore_order_context(
        order_uuid=order_uuid, intent=intent, exchange_order_id=ex_id
    )
    fresh_adapter2.restore_order_context(
        order_uuid=order_uuid, intent=intent, exchange_order_id=ex_id
    )
    ev = asyncio.run(
        fresh_adapter2.cancel_order(
            account_id=intent.account_id, order_uuid=order_uuid, exchange_order_id=ex_id
        )
    )
    assert ev.to_status == OrderStatus.CANCELED
    assert ev.intent_id == intent.intent_id
    assert ev.idempotency_key == intent.idempotency_key
    assert ev.exchange_order_id == ex_id
    assert len(rpc2.cancel_calls) == 1

    bad_intent = intent.model_copy(update={"account_id": "OTHER-ACCOUNT-999"})
    with pytest.raises(Exception) as err_conflict:
        fresh_adapter2.restore_order_context(
            order_uuid=order_uuid, intent=bad_intent, exchange_order_id=ex_id
        )
    assert "ORDER_CONTEXT_CONFLICT" in str(err_conflict.value)
