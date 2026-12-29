from __future__ import annotations

import asyncio
import importlib.util
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.engine import Engine

from moex_agent.brokers.tinvest.broker_contour import (
    StreamLoopStats,
    _run_stream_loop,
)
from moex_agent.brokers.tinvest.streams import (
    NormalizedOrderStreamMessage,
    NormalizedStreamTrade,
    PostgresOrderStreamIngestor,
    StreamSeqGate,
)
from moex_agent.core.enums import OrderSide, OrderStatus
from moex_agent.core.time import SystemClock
from moex_agent.execution.ledger_store import LedgerStoreError
from moex_agent.oms.state_machine import InvalidOrderTransitionError
from moex_agent.runtime.trio_contour import TrioOrchestrator

T0 = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)


def _load_verify_module() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "verify_trio_live_sandbox.py"
    spec = importlib.util.spec_from_file_location("verify_trio_live_sandbox_mod", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_stream_loop_does_not_reconnect_on_domain_frame_errors() -> None:
    stop = asyncio.Event()
    seen: list[str] = []

    async def gen() -> Any:
        for item in ("m1", "m2", "m3"):
            yield item

    async def on_frame(msg: Any, seq: int) -> None:
        seen.append(str(msg))
        if msg == "m1":
            raise LedgerStoreError("RACE", "terminal status race")
        if msg == "m2":
            raise InvalidOrderTransitionError(OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED)
        stop.set()

    stats = StreamLoopStats()
    asyncio.run(
        _run_stream_loop(
            label="unit",
            stop_event=stop,
            reconnect_delay_s=0.001,
            open_stream=lambda: gen(),
            on_frame=on_frame,
            on_connect=lambda: None,
            on_disconnect=lambda: None,
            stats=stats,
        )
    )
    assert seen == ["m1", "m2", "m3"]
    assert stats.loops_started == 1
    assert stats.rpc_errors == 0
    assert stats.mapper_errors == 2 and stats.frames_ingested == 1


@pytest.mark.parametrize("fail_kind", ["ledger_error", "invalid_transition"])
def test_commission_delta_still_posted_when_record_fill_fails(fail_kind: str) -> None:
    ing = object.__new__(PostgresOrderStreamIngestor)
    ing.engine = cast(Engine, None)
    ing.wal_store = cast(Any, None)
    ing.ledger_store = cast(Any, None)
    ing.settlement_date_for = lambda dt: dt.date()
    ing.clock = SystemClock()
    ing.gate = StreamSeqGate()
    ing._canon_id = {}
    ing._external_reported = set()
    ing._pending_trade_batches = {}
    ing.stats = {
        "order_messages_in": 0,
        "external_order_messages": 0,
        "stale_status_skipped": 0,
        "duplicate_fills_skipped": 0,
        "fills_recorded": 0,
        "seq_gate_rejected": 0,
        "trade_ids_recorded_count": 0,
        "fill_ingest_errors_skipped": 0,
    }

    order_uuid, intent_id, idem_key = uuid4(), uuid4(), uuid4()

    async def fake_resolve(norm: Any) -> dict[str, Any]:
        return {
            "order_uuid": str(order_uuid),
            "intent_id": str(intent_id),
            "idempotency_key": str(idem_key),
            "account_id": "ACC",
            "instrument_uid": "uid-1",
            "side": "BUY",
            "current_exchange_order_id": "ex-1",
        }

    async def fake_ls(*a: Any, **kw: Any) -> int:
        return 10

    async def fake_hist(*a: Any, **kw: Any) -> tuple[int, str]:
        return (0, "ex-1")

    fill_calls: list[Any] = []

    async def fake_record_fill(fill: Any, *, lot_size: int) -> Any:
        fill_calls.append(fill)
        if fail_kind == "ledger_error":
            raise LedgerStoreError("DUPLICATE_TRADE_ID_CONFLICT", "simulated race")
        raise InvalidOrderTransitionError(OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED)

    comm_calls: list[tuple[Decimal, datetime]] = []

    async def fake_comm(
        *, order_account: str, order_uuid: UUID, reported_total: Decimal, effective_ts: datetime
    ) -> Decimal:
        comm_calls.append((reported_total, effective_ts))
        return reported_total

    ing._resolve_order = fake_resolve
    ing._resolve_lot_size = fake_ls
    ing._record_id_history = fake_hist
    ing.ledger_store = SimpleNamespace(record_fill=fake_record_fill)
    ing._post_commission_delta = fake_comm

    norm = NormalizedOrderStreamMessage(
        order_id="ex-1",
        order_request_id=str(idem_key),
        account_id="ACC",
        instrument_uid="uid-1",
        ticker="SNGSP",
        class_code="TQBR",
        direction=OrderSide.BUY,
        target_status=OrderStatus.FILLED,
        lots_requested=120,
        lots_executed=120,
        lot_size_broker=10,
        executed_commission_rub=Decimal("24.909"),
        currency="RUB",
        trades=[
            NormalizedStreamTrade(
                trade_id="t-1", price=Decimal("41.515"), quantity_shares=1200, trade_ts=T0
            )
        ],
        event_time=T0,
    )

    res = asyncio.run(
        ing._ingest_normalized(norm, source="order_state", received_at=T0, apply_status=False)
    )
    assert res is not None
    assert len(fill_calls) == 1
    assert ing.stats["fill_ingest_errors_skipped"] == 1
    assert len(comm_calls) == 1 and comm_calls[0][0] == Decimal("24.909")


def _make_orchestrator_shell() -> Any:
    orch = object.__new__(TrioOrchestrator)
    orch.clock = SystemClock()
    orch.health_snapshot_interval_seconds = 0.01
    orch._commission_sync_posted_total = 0
    return orch


def test_health_loop_round_robin_publishes_one_per_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    orch = _make_orchestrator_shell()
    order: list[str] = []

    def snap(name: str) -> Any:
        return SimpleNamespace(name=name)

    slots = [
        SimpleNamespace(svc=SimpleNamespace(build_health_snapshot=lambda n=n: snap(n)))
        for n in ("s1", "s2", "s3")
    ]
    orch.slots = slots
    orch.engine = cast(Engine, None)
    stop = asyncio.Event()

    import moex_agent.runtime.trio_contour as tc

    published: list[str] = []

    async def fake_pub(engine: Any, s: Any, *, occurred_at: datetime) -> str:
        published.append(s.name)
        if len(published) >= 4:
            stop.set()
        return "x"

    monkeypatch.setattr(tc, "publish_health_snapshot", fake_pub)
    asyncio.run(orch._health_loop(stop))
    assert published == ["s1", "s2", "s3", "s1"]
    assert order == []


def test_commission_sync_once_queries_broker_and_posts_delta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orch = _make_orchestrator_shell()
    ou = uuid4()
    posted: list[dict[str, Any]] = []

    orch.slots = [
        SimpleNamespace(
            binding=SimpleNamespace(account_id="ACC-1"),
            ingestor=SimpleNamespace(
                post_commission_delta_for_order=None,
            ),
        )
    ]
    orch.slots[0].ingestor.post_commission_delta_for_order = None

    class FakeIngestor:
        async def post_commission_delta_for_order(self, **kw: Any) -> Decimal:
            posted.append(kw)
            return Decimal("24.909")

    orch.slots[0].ingestor = FakeIngestor()
    orch._recent_filled_orders_sync = lambda acc: [(ou, "ex-1", T0)]
    orch.transport = SimpleNamespace(unary=None)

    import moex_agent.brokers.tinvest.gen.orders_pb2 as orders_pb2

    st = orders_pb2.OrderState(order_id="ex-1")
    st.executed_commission.units = 24
    st.executed_commission.nano = 909_000_000

    async def fake_unary(**kw: Any) -> Any:
        return st

    orch.transport = SimpleNamespace(unary=fake_unary)
    assert asyncio.run(orch._commission_sync_once()) == 1
    assert len(posted) == 1
    assert posted[0]["order_uuid"] == ou
    assert posted[0]["reported_total"] == Decimal("24.909")
    assert posted[0]["effective_ts"] == T0
    assert orch._commission_sync_posted_total == 1


def test_verify_telegram_summary_sends_and_records_errors_without_swallow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_verify_module()
    sent: list[tuple[int, str]] = []

    class FakeBotOk:
        def __init__(self, *, bot_token: Any) -> None:
            pass

        async def send_message(self, chat_id: int, text: str) -> None:
            sent.append((chat_id, text))

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(mod, "TelegramBotApiClient", FakeBotOk)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t1.testtoken")
    monkeypatch.setenv("TELEGRAM_L2_ALLOWED_CHAT_IDS", "12345")
    res = {"ok": False, "phases": {}, "cleanup": {}, "audit_chain_verified": True}
    info = asyncio.run(mod._send_summary_telegram(res))
    assert info["attempted"] is True and info["sent_count"] == 1 and info["errors"] == []
    assert sent and sent[0][0] == 12345 and "180 сек" in sent[0][1]

    class FakeBotFail(FakeBotOk):
        async def send_message(self, chat_id: int, text: str) -> None:
            raise RuntimeError("telegram network down")

    monkeypatch.setattr(mod, "TelegramBotApiClient", FakeBotFail)
    info2 = asyncio.run(mod._send_summary_telegram(res))
    assert info2["sent_count"] == 0 and len(info2["errors"]) == 1
    assert "RuntimeError" in info2["errors"][0]
