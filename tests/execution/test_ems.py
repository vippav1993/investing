from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from moex_agent.core.enums import AutonomyLevel, KillSwitchMode, OrderStatus, PositionEffect
from moex_agent.core.messages import OrderEvent, OrderIntent, RiskDecision
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.execution.ems import EmsController, EmsError
from moex_agent.risk.limits import compute_limits_sha256, default_risk_limits

T0 = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


class Clock:
    def now(self) -> datetime:
        return T0

    def monotonic_ns(self) -> int:
        return 123456


class FakeWal:
    def __init__(self, committed: bool = True) -> None:
        self.committed = committed
        self.calls: list[str] = []

    async def save_signal_and_decision(self, signal, decision) -> None:
        self.calls.append("save_signal")

    async def commit_intent(self, intent, decision, lineage=None) -> None:
        self.calls.append("commit")

    async def is_committed(self, intent) -> bool:
        self.calls.append("is_committed")
        return self.committed

    async def record_event(self, event) -> None:
        self.calls.append(f"event:{event.to_status.value}")


class FakeExecutor:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[OrderIntent] = []

    async def submit_order(self, intent: OrderIntent) -> OrderEvent:
        self.calls.append(intent)
        if self.fail:
            raise TimeoutError("broker timeout")
        return OrderEvent(
            event_id=uuid4(),
            trace_id=intent.trace_id,
            order_uuid=UUID(int=99),
            intent_id=intent.intent_id,
            idempotency_key=intent.idempotency_key,
            from_status=OrderStatus.SENT,
            to_status=OrderStatus.ACKED,
            account_id=intent.account_id,
            exchange_order_id="EX-1",
            recv_ts=T0,
            mono_ns=1,
            stream_id="fake-broker",
        )

    async def cancel_order(self, *, account_id, order_uuid, exchange_order_id) -> OrderEvent:
        return OrderEvent(
            event_id=uuid4(),
            trace_id="cancel-trace",
            order_uuid=order_uuid,
            intent_id=UUID(int=55),
            idempotency_key=uuid4(),
            from_status=OrderStatus.ACKED,
            to_status=OrderStatus.CANCELED,
            account_id=account_id,
            recv_ts=T0,
            mono_ns=1,
            stream_id="fake-broker",
        )


def signal() -> Signal:
    return Signal(
        signal_id=uuid4(),
        strategy_id="strategy",
        code_version="0123456",
        source=SignalSource.QUANT_RULE,
        instrument_uid="uid-1",
        ticker="SBER",
        class_code="TQBR",
        direction=Direction.LONG,
        horizon_seconds=3600,
        generated_at=T0 - timedelta(seconds=5),
        data_asof=T0 - timedelta(seconds=10),
        valid_until=T0 + timedelta(minutes=5),
        ref_price=Decimal(100),
        max_entry_price=Decimal(101),
        risk_budget_rub=Decimal(1000),
        invalidation_price=Decimal(95),
    )


def decision(s: Signal, autonomy: AutonomyLevel = AutonomyLevel.L2) -> RiskDecision:
    return RiskDecision(
        decision_id=uuid4(),
        trace_id="decision-trace",
        signal_id=s.signal_id,
        approved=True,
        qty_lots=3,
        limit_price=Decimal("100.50"),
        position_effect=PositionEffect.OPEN,
        limits_sha256=compute_limits_sha256(default_risk_limits()),
        state_hash="b" * 64,
        kill_switch=KillSwitchMode.NORMAL,
        autonomy=autonomy,
        decided_at=T0,
    )


def intent_for(s: Signal) -> OrderIntent:
    return OrderIntent(
        intent_id=uuid4(),
        idempotency_key=uuid4(),
        signal_id=s.signal_id,
        trace_id="decision-trace",
        account_id="ACC",
        instrument_uid=s.instrument_uid,
        ticker=s.ticker,
        class_code=s.class_code,
        asset_type="EQUITY",
        side="BUY",
        qty_lots=3,
        limit_price=Decimal("100.50"),
        created_at=T0,
        expires_at=T0 + timedelta(minutes=1),
    )


def test_ems_l2_order_wal_and_executor_sequence() -> None:
    s = signal()
    d = decision(s)
    it = intent_for(s)
    wal = FakeWal()
    executor = FakeExecutor()
    approval_calls = []

    async def consume(nonce, user_id, chat_id, order_hash, now):
        approval_calls.append((nonce, user_id, chat_id, len(order_hash)))
        assert "commit" not in wal.calls, (
            "L2 nonce must be checked before new WAL/network order flow"
        )
        return True

    ems = EmsController(
        executor=executor,
        wal_store=wal,
        approval_consumer=consume,
        clock=Clock(),
        l2_identity=(1001, -2002),
    )
    nonce = uuid4()
    result = asyncio.run(ems.submit(signal=s, decision=d, intent=it, approval_nonce=nonce))
    assert result.outcome == "EXECUTED_PATH" and result.final_status == OrderStatus.ACKED
    assert len(executor.calls) == 1 and len(approval_calls) == 1
    sequence = [
        "save_signal",
        "commit",
        "is_committed",
        "event:SENT",
        "event:ACKED",
    ]
    positions = [wal.calls.index(item) for item in sequence]
    assert positions == sorted(positions)

    denied_wal = FakeWal(committed=False)
    denied_executor = FakeExecutor()
    denied_ems = EmsController(
        executor=denied_executor,
        wal_store=denied_wal,
        approval_consumer=lambda *args: None,
        clock=Clock(),
        l2_identity=(1, 2),
    )

    async def always_yes(*args):
        return True

    denied_ems.approval_consumer = always_yes
    with pytest.raises(EmsError, match="WAL"):
        asyncio.run(denied_ems.submit(signal=s, decision=d, intent=it, approval_nonce=nonce))
    assert denied_executor.calls == []


def test_ems_l2_reject_mismatch_and_unknown_path_no_retry() -> None:
    s = signal()
    d = decision(s)
    it = intent_for(s)

    async def no_consume(*args):
        return False

    no_executor = FakeExecutor()
    no = asyncio.run(
        EmsController(
            executor=no_executor,
            wal_store=FakeWal(),
            approval_consumer=no_consume,
            clock=Clock(),
            l2_identity=(1, 2),
        ).submit(signal=s, decision=d, intent=it, approval_nonce=uuid4())
    )
    assert no.outcome == "L2_REJECTED" and no_executor.calls == []

    mismatch = it.model_copy(update={"qty_lots": 4})
    with pytest.raises(EmsError, match="differs"):
        asyncio.run(
            EmsController(
                executor=FakeExecutor(),
                wal_store=FakeWal(),
                approval_consumer=None,
                clock=Clock(),
            ).submit(signal=s, decision=d, intent=mismatch)
        )

    flaky_executor = FakeExecutor(fail=True)
    unknown = asyncio.run(
        EmsController(
            executor=flaky_executor,
            wal_store=FakeWal(),
            approval_consumer=None,
            clock=Clock(),
        ).submit(
            signal=s,
            decision=decision(s, autonomy=AutonomyLevel.L3),
            intent=it,
        )
    )
    assert unknown.final_status == OrderStatus.SUBMISSION_UNKNOWN and len(flaky_executor.calls) == 1

    cancel_ems = EmsController(
        executor=FakeExecutor(),
        wal_store=FakeWal(),
        approval_consumer=None,
        clock=Clock(),
    )
    canceled = asyncio.run(
        cancel_ems.cancel(
            account_id="ACC",
            order_uuid=UUID(int=99),
            exchange_order_id="EX-1",
            current_status=OrderStatus.ACKED,
        )
    )
    assert canceled.to_status == OrderStatus.CANCELED
