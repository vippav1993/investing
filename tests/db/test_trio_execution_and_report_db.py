from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from moex_agent.analytics.strategy_trio_report import (
    build_strategy_trio_report,
    build_trio_telegram_digest_ru,
)
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import (
    AssetType,
    AutonomyLevel,
    OrderSide,
    OrderStatus,
    PositionEffect,
    SessionProfileName,
)
from moex_agent.core.messages import OrderEvent, OrderIntent, QuoteEvent, RiskDecision
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.core.time import SystemClock
from moex_agent.execution.approvals_db import EngineL2ApprovalConsumer
from moex_agent.execution.ems import EmsController
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.risk.kernel import (
    InstrumentRiskSpec,
    PortfolioRiskState,
    PreTradeContext,
    RiskKernel,
    build_order_intent_submission,
)
from moex_agent.risk.limits import RiskLimits, load_risk_limits
from moex_agent.runtime.outbox import OutboxMessage
from moex_agent.runtime.strategy_service import DECISION_OUTBOX_TOPIC, _ks_snapshot_from_row
from moex_agent.runtime.telegram_l2 import (
    EmsOrderSubmitter,
    TelegramBotApiClient,
    TelegramCallbackAnswer,
    TelegramL2Config,
    make_db_order_bundle_resolver,
)
from moex_agent.runtime.trio_execution import (
    L2CardRateLimiter,
    MultiAccountEmsOrderSubmitter,
    MultiAccountTelegramL2Service,
    ProtectiveStopMonitor,
    build_trio_l2_card_handler,
)
from moex_agent.strategies.top100_trio import TRIO_STRATEGY_IDS

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]

UID_A = "uid-trio-test-a"
UID_B = "uid-trio-test-b"
ACC_1 = "acc-trio-test-1"
ACC_2 = "acc-trio-test-2"
UID_A_INT = "11111111-1111-1111-1111-111111111101"
UID_B_INT = "22222222-2222-2222-2222-222222222202"


class RecordingBot(TelegramBotApiClient):
    def __init__(self) -> None:
        super().__init__(bot_token=SecretStr("tok" + "x" * 40))
        self.cards: list[tuple[int, str, dict[str, Any]]] = []
        self.messages: list[tuple[int, str]] = []

    async def send_card(
        self, chat_id: int, text_value: str, reply_markup: Mapping[str, Any]
    ) -> None:
        self.cards.append((chat_id, text_value, dict(reply_markup)))

    async def send_message(self, chat_id: int, text_value: str) -> None:
        self.messages.append((chat_id, text_value))

    async def aclose(self) -> None:
        return None


class FakeSandboxExecutor:
    def __init__(self, clock: SystemClock) -> None:
        self.clock = clock
        self.submitted: list[OrderIntent] = []

    async def submit_order(self, intent: OrderIntent) -> OrderEvent:
        self.submitted.append(intent)
        now = self.clock.now()
        return OrderEvent(
            event_id=uuid4(),
            trace_id=intent.trace_id,
            order_uuid=deterministic_uuid("paper", f"order:{intent.intent_id}"),
            intent_id=intent.intent_id,
            idempotency_key=intent.idempotency_key,
            from_status=OrderStatus.SENT,
            to_status=OrderStatus.ACKED,
            account_id=intent.account_id,
            exchange_order_id=f"EX-{len(self.submitted)}",
            order_request_id=str(intent.idempotency_key),
            reason_code="FAKE_SANDBOX_ACK",
            event_ts=now,
            recv_ts=now,
            mono_ns=self.clock.monotonic_ns(),
            stream_id="fake-exec",
        )

    async def cancel_order(
        self, *, account_id: str, order_uuid: UUID, exchange_order_id: str
    ) -> OrderEvent:
        now = self.clock.now()
        return OrderEvent(
            event_id=uuid4(),
            trace_id="cancel-trace-1234",
            order_uuid=order_uuid,
            intent_id=deterministic_uuid("paper", f"intent-of:{order_uuid}"),
            idempotency_key=uuid4(),
            from_status=OrderStatus.ACKED,
            to_status=OrderStatus.CANCELED,
            account_id=account_id,
            exchange_order_id=exchange_order_id,
            reason_code="FAKE_CANCEL",
            event_ts=now,
            recv_ts=now,
            mono_ns=self.clock.monotonic_ns(),
            stream_id="fake-exec",
        )


@pytest.fixture()
def app_eng(pg_databases: dict[str, str]) -> Iterator[Engine]:
    eng = create_engine(pg_databases["app_sa_url"], pool_pre_ping=True)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture()
def owner_eng(pg_databases: dict[str, str]) -> Iterator[Engine]:
    eng = create_engine(pg_databases["owner_sa_url"], pool_pre_ping=True)
    try:
        yield eng
    finally:
        eng.dispose()


def _quote(clock: SystemClock, uid: str, bid: str = "100.00", ask: str = "100.05") -> QuoteEvent:
    now = clock.now()
    return QuoteEvent(
        instrument_uid=uid,
        ticker="SBER" if uid == UID_A else "GAZP",
        class_code="TQBR",
        bid_price=Decimal(bid),
        ask_price=Decimal(ask),
        last_price=(Decimal(bid) + Decimal(ask)) / 2,
        trading_status="SECURITY_TRADING_STATUS_NORMAL_TRADING",
        venue="EXCHANGE",
        session_profile=SessionProfileName.MAIN,
        orderbook_consistent=True,
        event_ts=now,
        recv_ts=now,
        mono_ns=clock.monotonic_ns(),
        stream_id="test-quote-stream",
        source_seq=1,
        trace_id=f"quote-trace-{uid}",
    )


def _ctx(
    conn: Any,
    limits: RiskLimits,
    clock: SystemClock,
    spec: InstrumentRiskSpec,
    quote: QuoteEvent | None,
    pos_lots: int,
    cash: Decimal = Decimal("1000000"),
) -> PreTradeContext:
    ks_row = conn.execute(text("SELECT * FROM kill_switch_state WHERE id = 1")).mappings().one()
    ks = _ks_snapshot_from_row(dict(ks_row))
    pf = PortfolioRiskState(
        nav_rub=cash,
        unit_nav=Decimal("1"),
        high_watermark_unit_nav=Decimal("1"),
        day_start_unit_nav=Decimal("1"),
        settled_cash_rub=cash,
        active_reservation_rub=Decimal("0"),
        gross_exposure_rub=Decimal("0"),
        positions_lots={} if pos_lots == 0 else {spec.instrument_uid: pos_lots},
        pending_close_lots={},
        last_signal_at={},
        kill_switch=ks,
        reconcile_clean=True,
    )
    now = clock.now()
    return PreTradeContext(
        portfolio=pf,
        instrument=spec,
        quote=quote,
        now=now,
        monotonic_ns=clock.monotonic_ns(),
        session_volume_lots_available=Decimal("1000000"),
        autonomy=AutonomyLevel.L2,
    )


def _signal(
    sid_tag: str,
    strategy_id: str,
    uid: str,
    direction: Direction,
    price: str,
    stop: str,
    ticker: str = "SBER",
    code_version: str = "trio-test-code-1",
) -> Signal:
    now = datetime.now(UTC)
    p = Decimal(price)
    max_e = (
        (p * Decimal("1.006")).quantize(Decimal("0.01")) if direction == Direction.LONG else None
    )
    min_e = (
        (p * Decimal("0.994")).quantize(Decimal("0.01")) if direction == Direction.SHORT else None
    )
    return Signal(
        signal_id=deterministic_uuid("strategy", f"test:{sid_tag}:{uuid4()}"),
        strategy_id=strategy_id,
        code_version=code_version,
        source=SignalSource.QUANT_RULE,
        instrument_uid=uid,
        ticker=ticker,
        class_code="TQBR",
        direction=direction,
        horizon_seconds=14400,
        generated_at=now,
        data_asof=now - timedelta(seconds=5),
        valid_until=now + timedelta(seconds=240),
        ref_price=p,
        max_entry_price=max_e,
        min_entry_price=min_e,
        risk_budget_rub=Decimal("7500"),
        invalidation_price=Decimal(stop),
        invalidation_note=f"Тестовое основание сигнала {sid_tag}.",
        evidence_refs=["test-db"],
    )


def _spec(uid: str) -> InstrumentRiskSpec:
    return InstrumentRiskSpec(
        instrument_uid=uid,
        sector="finance",
        asset_type=AssetType.EQUITY,
        lot_size=10,
        tick=Decimal("0.01"),
        short_allowed=True,
        short_list_valid_until=datetime.now(UTC) + timedelta(hours=2),
    )


def _seed_entry_position(
    app_eng: Engine,
    owner_eng: Engine,
    limits: RiskLimits,
    clock: SystemClock,
    account_id: str,
    uid: str,
    strategy_id: str,
    entry_dir: Direction,
    qty_lots: int,
    entry_price: str,
    stop_price: str,
    ticker: str = "SBER",
) -> tuple[Signal, RiskDecision]:
    spec = _spec(uid)
    kernel = RiskKernel(limits)
    price = Decimal(entry_price)
    q = _quote(clock, uid, entry_price, str(price + Decimal("0.05")))
    ref_p = q.ask_price if entry_dir == Direction.LONG else q.bid_price
    assert ref_p is not None
    sig = _signal(
        f"seed-entry-{account_id}-{uid}",
        strategy_id,
        uid,
        entry_dir,
        str(ref_p),
        stop_price,
        ticker=ticker,
    )
    with owner_eng.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector)"
                " VALUES (:u, :t, 'TQBR', 'EQUITY', 'finance') ON CONFLICT (instrument_uid) DO NOTHING"
            ),
            {"u": uid, "t": ticker},
        )
        dec = kernel.check_pre_trade(sig, _ctx(conn, limits, clock, spec, q, 0))
    assert dec.approved, dec.rule_codes
    wal = PostgresWalStore(app_eng, limits=limits, clock=clock)
    asyncio.run(wal.save_signal_and_decision(sig, dec))
    sub = build_order_intent_submission(
        sig, dec, account_id=account_id, asset_type=AssetType.EQUITY, position_lots=0
    )

    asyncio.run(wal.commit_intent(sub.intent, dec, sub.lineage))
    intent = sub.intent
    order_uuid = deterministic_uuid("paper", f"order:{intent.intent_id}")
    now = clock.now()
    ev_sent = OrderEvent(
        event_id=uuid4(),
        trace_id=intent.trace_id,
        order_uuid=order_uuid,
        intent_id=intent.intent_id,
        idempotency_key=intent.idempotency_key,
        from_status=OrderStatus.WAL_WRITTEN,
        to_status=OrderStatus.SENT,
        account_id=account_id,
        reason_code="TEST_SENT",
        event_ts=now,
        recv_ts=now,
        mono_ns=clock.monotonic_ns(),
        stream_id="test-seed",
    )
    asyncio.run(wal.record_event(ev_sent))
    ev_ack = OrderEvent(
        event_id=uuid4(),
        trace_id=intent.trace_id,
        order_uuid=order_uuid,
        intent_id=intent.intent_id,
        idempotency_key=intent.idempotency_key,
        from_status=OrderStatus.SENT,
        to_status=OrderStatus.ACKED,
        account_id=account_id,
        exchange_order_id=f"SEED-{intent.intent_id.hex[:10]}",
        reason_code="TEST_ACK",
        event_ts=now,
        recv_ts=now,
        mono_ns=clock.monotonic_ns(),
        stream_id="test-seed",
    )
    asyncio.run(wal.record_broker_rpc_outcome(ev_ack))

    # Insert cash deposit + fill + position_ledger entries (trigger updates orders.filled_qty_lots).
    side = "BUY" if entry_dir == Direction.LONG else "SELL"
    signed_lots = qty_lots if entry_dir == Direction.LONG else -qty_lots
    principal = price * Decimal(10 * qty_lots)
    cash_delta = -principal if side == "BUY" else principal
    with owner_eng.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO cash_ledger (entry_id, account_id, entry_type, amount_rub, settlement_date, effective_ts, trace_id)"
                " VALUES (:e1, :a, 'CASH_DEPOSIT', 1000000, :sd, :ts, 'seed-cash')"
                " ON CONFLICT DO NOTHING"
            ),
            {
                "e1": deterministic_uuid("ledger", f"dep:{account_id}"),
                "a": account_id,
                "sd": date.today(),
                "ts": now,
            },
        )
        fid = deterministic_uuid("ledger", f"seedfill:{account_id}:{uid}:{uuid4()}")
        conn.execute(
            text(
                "INSERT INTO fills (fill_id, account_id, trade_id, order_uuid, instrument_uid, side, qty_lots, price,"
                " commission_rub, trade_ts, settlement_date, recv_ts, trace_id)"
                " VALUES (:fid, :a, :tid, :ou, :u, :side, :q, :p, 5, :ts, :sd, :ts, 'seed-fill')"
            ),
            {
                "fid": fid,
                "a": account_id,
                "tid": f"SEEDTRADE-{uuid4().hex[:12]}",
                "ou": order_uuid,
                "u": uid,
                "side": side,
                "q": qty_lots,
                "p": price,
                "ts": now,
                "sd": date.today(),
            },
        )
        conn.execute(
            text(
                "INSERT INTO position_ledger (entry_id, account_id, instrument_uid, fill_id, qty_lots_delta,"
                " trade_ts, settlement_date, entry_type, trace_id)"
                " VALUES (:pe, :a, :u, :fid, :d, :ts, :sd, 'TRADE', 'seed-pos')"
            ),
            {
                "pe": deterministic_uuid("ledger", f"pe:{fid}"),
                "a": account_id,
                "u": uid,
                "fid": fid,
                "d": signed_lots,
                "ts": now,
                "sd": date.today(),
            },
        )
        conn.execute(
            text(
                "INSERT INTO cash_ledger (entry_id, account_id, entry_type, amount_rub, settlement_date, effective_ts, ref_fill_id, trace_id)"
                " VALUES (:ce, :a, 'TRADE_PRINCIPAL', :amt, :sd, :ts, :fid, 'seed-principal')"
            ),
            {
                "ce": deterministic_uuid("ledger", f"cash:{fid}"),
                "a": account_id,
                "amt": cash_delta,
                "sd": date.today(),
                "ts": now,
                "fid": fid,
            },
        )
    return sig, dec


def test_trio_l2_cards_multiclick_and_report_on_pg(app_eng: Engine, owner_eng: Engine) -> None:
    limits = load_risk_limits(REPO_ROOT / "config" / "risk_limits.yaml")
    clock = SystemClock()
    strategy_to_acc = {
        TRIO_STRATEGY_IDS[0]: ACC_1,
        TRIO_STRATEGY_IDS[1]: ACC_2,
        TRIO_STRATEGY_IDS[2]: "acc-trio-test-3",
    }
    bot = RecordingBot()
    cfg = TelegramL2Config(
        allowed_user_ids=frozenset({745071787}),
        allowed_chat_ids=frozenset({745071787}),
        bot_token=SecretStr("tok" + "y" * 40),
    )
    wal = PostgresWalStore(app_eng, limits=limits, clock=clock)

    ex1 = FakeSandboxExecutor(clock)
    ex2 = FakeSandboxExecutor(clock)
    ems1 = EmsController(
        executor=ex1,
        wal_store=wal,
        approval_consumer=EngineL2ApprovalConsumer(app_eng),
        clock=clock,
    )
    ems2 = EmsController(
        executor=ex2,
        wal_store=wal,
        approval_consumer=EngineL2ApprovalConsumer(app_eng),
        clock=clock,
    )
    subs = {
        ACC_1: EmsOrderSubmitter(ems1, make_db_order_bundle_resolver(app_eng, account_id=ACC_1)),
        ACC_2: EmsOrderSubmitter(ems2, make_db_order_bundle_resolver(app_eng, account_id=ACC_2)),
    }
    multi_sub = MultiAccountEmsOrderSubmitter(subs)
    tg_service = MultiAccountTelegramL2Service(
        app_eng, cfg, multi_sub, strategy_to_account=strategy_to_acc
    )

    handler, l2_stats, extra = build_trio_l2_card_handler(
        app_eng,
        tg_service,
        bot,
        strategy_to_account=strategy_to_acc,
        recipients=[(745071787, 745071787)],
        rate_limiter=L2CardRateLimiter(max_per_strategy=50, max_global=50),
        ttl_seconds=60,
    )

    kernel = RiskKernel(limits)
    # 1) S1 LONG OPEN on ACC_1
    with owner_eng.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector)"
                " VALUES (:u, 'SBER', 'TQBR', 'EQUITY', 'finance') ON CONFLICT (instrument_uid) DO NOTHING"
            ),
            {"u": UID_A},
        )
    sig1 = _signal(
        "long-s1", TRIO_STRATEGY_IDS[0], UID_A, Direction.LONG, "100.00", "95.00", ticker="SBER"
    )
    q1 = _quote(clock, UID_A, "100.00", "100.05")
    spec_a = _spec(UID_A)
    with owner_eng.begin() as conn:
        dec1 = kernel.check_pre_trade(sig1, _ctx(conn, limits, clock, spec_a, q1, 0))
    assert dec1.approved, dec1.rule_codes
    asyncio.run(wal.save_signal_and_decision(sig1, dec1))

    msg1 = OutboxMessage(
        outbox_id=1,
        topic=DECISION_OUTBOX_TOPIC,
        payload={"signal": sig1.model_dump(mode="json"), "decision": dec1.model_dump(mode="json")},
    )
    asyncio.run(handler(msg1))
    assert l2_stats.cards_sent == 1, (l2_stats, extra)
    assert "Операция: ПОКУПКА" in bot.cards[-1][1] and "не выше" in bot.cards[-1][1]

    # 2) S2 SHORT OPEN on ACC_2 -> click callback -> must route to ACC_2 & ex2, consume nonce once
    with owner_eng.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector)"
                " VALUES (:u, 'GAZP', 'TQBR', 'EQUITY', 'finance') ON CONFLICT (instrument_uid) DO NOTHING"
            ),
            {"u": UID_B},
        )
    sig2 = _signal(
        "short-s2", TRIO_STRATEGY_IDS[1], UID_B, Direction.SHORT, "100.05", "105.00", ticker="GAZP"
    )
    q2 = _quote(clock, UID_B, "100.00", "100.05")
    spec_b = _spec(UID_B)
    with owner_eng.begin() as conn:
        dec2 = kernel.check_pre_trade(sig2, _ctx(conn, limits, clock, spec_b, q2, 0))
    assert dec2.approved, dec2.rule_codes
    asyncio.run(wal.save_signal_and_decision(sig2, dec2))

    msg2 = OutboxMessage(
        outbox_id=2,
        topic=DECISION_OUTBOX_TOPIC,
        payload={"signal": sig2.model_dump(mode="json"), "decision": dec2.model_dump(mode="json")},
    )
    asyncio.run(handler(msg2))
    assert l2_stats.cards_sent == 2
    short_card_text = bot.cards[-1][1]
    assert "ПРОДАЖА — открытие короткой позиции" in short_card_text and "не ниже" in short_card_text

    nonce_short: UUID | None = None
    cb_data = bot.cards[-1][2]["inline_keyboard"][0][0]["callback_data"]
    assert isinstance(cb_data, str)

    answers: list[TelegramCallbackAnswer] = []

    async def fake_answer(ans: TelegramCallbackAnswer) -> None:
        answers.append(ans)

    upd = {
        "update_id": 101,
        "callback_query": {
            "id": "cq-short-1",
            "from": {"id": 745071787},
            "message": {"chat": {"id": 745071787}, "message_id": 5001},
            "data": cb_data,
        },
    }
    out1 = asyncio.run(tg_service.process_callback(upd, account_id=None, send_fn=fake_answer))
    assert out1.status == "APPROVED_AND_SUBMITTED", (out1.status, out1.code, out1.message_ru)
    assert len(ex2.submitted) == 1 and len(ex1.submitted) == 0
    assert ex2.submitted[0].account_id == ACC_2 and ex2.submitted[0].side == OrderSide.SELL

    # Replay same callback -> rejected, no new order
    out2 = asyncio.run(tg_service.process_callback(upd, account_id=None, send_fn=fake_answer))
    assert out2.status == "REJECTED" and out2.code == "APPROVAL_ALREADY_USED"
    assert len(ex2.submitted) == 1

    # Seed a real LONG position of 5 lots on ACC_1 -> FLAT close card must be SELL (ПРОДАЖА, закрытие длинной)
    _seed_entry_position(
        app_eng,
        owner_eng,
        limits,
        clock,
        ACC_1,
        UID_A,
        TRIO_STRATEGY_IDS[0],
        Direction.LONG,
        5,
        "100.05",
        "95.00",
    )
    sig_close = _signal(
        "close-s1", TRIO_STRATEGY_IDS[0], UID_A, Direction.FLAT, "100.00", "95.00", ticker="SBER"
    )
    with owner_eng.begin() as conn:
        dec_c = kernel.check_pre_trade(sig_close, _ctx(conn, limits, clock, spec_a, q1, 5))
    assert dec_c.approved and dec_c.position_effect == PositionEffect.CLOSE, dec_c.rule_codes
    asyncio.run(wal.save_signal_and_decision(sig_close, dec_c))
    msg_c = OutboxMessage(
        outbox_id=3,
        topic=DECISION_OUTBOX_TOPIC,
        payload={
            "signal": sig_close.model_dump(mode="json"),
            "decision": dec_c.model_dump(mode="json"),
        },
    )
    asyncio.run(handler(msg_c))
    close_txt = bot.cards[-1][1]
    assert (
        "ПРОДАЖА — закрытие длинной позиции" in close_txt
        and "не ниже" in close_txt
        and "FLAT" not in close_txt
    )

    # Analytics report should reflect 2 cards on s1/s2, orders, fills and open positions without errors
    with owner_eng.connect() as conn:
        rep = build_strategy_trio_report(
            conn,
            bindings=[
                {
                    "strategy_id": TRIO_STRATEGY_IDS[0],
                    "account_id": ACC_1,
                    "label_ru": "Стратегия 1",
                },
                {
                    "strategy_id": TRIO_STRATEGY_IDS[1],
                    "account_id": ACC_2,
                    "label_ru": "Стратегия 2",
                },
                {
                    "strategy_id": TRIO_STRATEGY_IDS[2],
                    "account_id": "acc-trio-test-3",
                    "label_ru": "Стратегия 3",
                },
            ],
            report_date=datetime.now(ZoneInfo("Europe/Moscow")).date(),
        )
    assert len(rep["strategies"]) == 3
    s1_rep = rep["strategies"][0]
    assert s1_rep["l2_cards_day"]["issued"] >= 1
    assert s1_rep["open_positions_count"] >= 1
    digest = build_trio_telegram_digest_ru(rep)
    assert "ТРИ СТРАТЕГИИ ТОП-100" in digest and len(digest) <= 3900
    del nonce_short


def test_protective_stop_monitor_auto_closes_long_and_short_on_pg(
    app_eng: Engine, owner_eng: Engine
) -> None:
    limits = load_risk_limits(REPO_ROOT / "config" / "risk_limits.yaml")
    clock = SystemClock()

    # Session DB is shared across tests: isolate this test with unique account_id and instrument_uids.
    stop_acc = f"acc-stop-{uuid4().hex[:10]}"
    stop_uid_a = f"uid-stop-a-{uuid4().hex[:8]}"
    stop_uid_b = f"uid-stop-b-{uuid4().hex[:8]}"
    stop_tkr_a = f"SA{uuid4().hex[:5].upper()}"
    stop_tkr_b = f"SB{uuid4().hex[:5].upper()}"
    _seed_entry_position(
        app_eng,
        owner_eng,
        limits,
        clock,
        stop_acc,
        stop_uid_a,
        TRIO_STRATEGY_IDS[0],
        Direction.LONG,
        5,
        "100.05",
        "95.00",
        ticker=stop_tkr_a,
    )
    _seed_entry_position(
        app_eng,
        owner_eng,
        limits,
        clock,
        stop_acc,
        stop_uid_b,
        TRIO_STRATEGY_IDS[0],
        Direction.SHORT,
        3,
        "100.00",
        "105.00",
        ticker=stop_tkr_b,
    )

    wal = PostgresWalStore(app_eng, limits=limits, clock=clock)
    ex = FakeSandboxExecutor(clock)
    ems = EmsController(
        executor=ex,
        wal_store=wal,
        approval_consumer=EngineL2ApprovalConsumer(app_eng),
        clock=clock,
    )

    quotes: dict[str, QuoteEvent] = {
        stop_uid_a: _quote(clock, stop_uid_a, "100.00", "100.05"),  # above stop -> no stop trigger
        stop_uid_b: _quote(
            clock, stop_uid_b, "104.00", "104.05"
        ),  # ask 104.05 < stop 105 -> no stop trigger
    }
    bot = RecordingBot()
    monitor = ProtectiveStopMonitor(
        app_eng,
        account_id=stop_acc,
        strategy_id=TRIO_STRATEGY_IDS[0],
        limits=limits,
        instruments={stop_uid_a: _spec(stop_uid_a), stop_uid_b: _spec(stop_uid_b)},
        ems=ems,
        clock=clock,
        quotes_provider=lambda u: quotes.get(u),
        bot_client=bot,
        chat_ids=[745071787],
        poll_interval_seconds=1.0,
        submit_cooldown_seconds=1.0,
        ticker_for={stop_uid_a: (stop_tkr_a, "TQBR"), stop_uid_b: (stop_tkr_b, "TQBR")},
    )

    # No breach -> 0 auto-stops
    sent0 = asyncio.run(monitor.run_once())
    assert sent0 == 0 and len(ex.submitted) == 0

    # Breach BOTH: long bid drops to 94.00 (<95 stop); short ask jumps to 106.00 (>105 stop)
    quotes[stop_uid_a] = _quote(clock, stop_uid_a, "94.00", "94.10")
    quotes[stop_uid_b] = _quote(clock, stop_uid_b, "105.90", "106.00")
    sent1 = asyncio.run(monitor.run_once())
    assert sent1 == 2, monitor.stats.model_dump()
    assert len(ex.submitted) == 2

    long_close = next(o for o in ex.submitted if o.instrument_uid == stop_uid_a)
    short_close = next(o for o in ex.submitted if o.instrument_uid == stop_uid_b)
    assert long_close.position_effect == PositionEffect.CLOSE and long_close.side == OrderSide.SELL
    assert short_close.position_effect == PositionEffect.CLOSE and short_close.side == OrderSide.BUY
    assert long_close.qty_lots == 5 and short_close.qty_lots == 3

    with owner_eng.connect() as conn:
        # Decisions persisted with system autonomy L3 and position_effect CLOSE; ZERO OPEN L3 intents exist.
        bad_open_l3 = int(
            conn.execute(
                text(
                    "SELECT count(*) FROM order_intents WHERE position_effect = 'OPEN' AND account_id = :a AND trace_id IN (SELECT rd.trace_id FROM risk_decisions rd WHERE rd.autonomy = 'L3')"
                ),
                {"a": stop_acc},
            ).scalar_one()
        )
        l3_close_cnt = int(
            conn.execute(
                text(
                    "SELECT count(*) FROM order_intents oi"
                    " JOIN risk_decisions rd ON rd.decision_id = oi.risk_decision_id"
                    " WHERE oi.account_id = :acc AND rd.autonomy = 'L3'"
                    " AND oi.position_effect = 'CLOSE' AND rd.approved = TRUE"
                ),
                {"acc": stop_acc},
            ).scalar_one()
        )
        audit_cnt = int(
            conn.execute(
                text(
                    "SELECT count(*) FROM audit_log WHERE event_type = 'auto_protective_stop_executed'"
                    " AND actor = 'system:protective-stop-monitor' AND payload->>'account_id' = :acc"
                ),
                {"acc": stop_acc},
            ).scalar_one()
        )
    assert bad_open_l3 == 0
    assert l3_close_cnt == 2
    assert audit_cnt == 2
    assert any("АВТОСТОП сработал" in m[1] for m in bot.messages)

    # Immediate second pass -> cooldown + pending CLOSE lots prevent duplicate stop orders
    sent2 = asyncio.run(monitor.run_once())
    assert sent2 == 0 and len(ex.submitted) == 2
