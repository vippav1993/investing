from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from moex_agent.analytics.strategy_trio_report import (
    compute_fifo_cycles,
    summarize_cycles,
)
from moex_agent.core.enums import AssetType, OrderSide, PositionEffect
from moex_agent.core.signal import Direction
from moex_agent.runtime.telegram_l2 import (
    L2OrderCard,
    L2SubmissionRequest,
    L2SubmissionResult,
    TelegramL2Config,
    build_l2_card_text,
)
from moex_agent.runtime.trio_execution import (
    L2CardRateLimiter,
    MultiAccountEmsOrderSubmitter,
    MultiAccountTelegramL2Service,
    UnfilledOrderSweeper,
)


def test_rate_limiter_sliding_window() -> None:
    rl = L2CardRateLimiter(max_per_strategy=1, max_global=3, window_seconds=60.0)
    assert rl.allow("s1", now_mono=100.0) is True
    assert rl.allow("s1", now_mono=120.0) is False
    assert rl.allow("s2", now_mono=120.0) is True
    assert rl.allow("s3", now_mono=121.0) is True
    assert rl.allow("s4", now_mono=122.0) is False  # global 3 reached
    # after window passes for s1 (t=160.1 > 100+60), global still has 120,121 entries -> s1 allowed
    assert rl.allow("s1", now_mono=160.5) is True
    assert (
        rl.allow("s2", now_mono=160.6) is False
    )  # s2 last at 120, within 60s? 160.6-120=40.6 -> per-strategy blocks
    with pytest.raises(ValueError):
        L2CardRateLimiter(max_per_strategy=0)


def test_card_text_side_accurate_for_open_close_and_short() -> None:
    nonce = uuid4()
    cases = [
        (
            Direction.LONG,
            PositionEffect.OPEN,
            OrderSide.BUY,
            "ПОКУПКА",
            "не выше",
            "открытие длинной",
        ),
        (
            Direction.SHORT,
            PositionEffect.OPEN,
            OrderSide.SELL,
            "ПРОДАЖА",
            "не ниже",
            "открытие короткой",
        ),
        (
            Direction.FLAT,
            PositionEffect.CLOSE,
            OrderSide.SELL,
            "ПРОДАЖА",
            "не ниже",
            "закрытие длинной",
        ),
        (
            Direction.FLAT,
            PositionEffect.CLOSE,
            OrderSide.BUY,
            "ПОКУПКА",
            "не выше",
            "покрытие шорта",
        ),
    ]
    for direction, effect, side, op_label, rule_label, desc in cases:
        card = L2OrderCard(
            signal_id=uuid4(),
            account_id="acc-123",
            instrument_uid="uid-1",
            ticker="GAZP",
            direction=direction,
            qty_lots=3,
            limit_price=Decimal("170.50"),
            position_effect=effect,
            order_side=side,
            strategy_id="trio_donchian_rvol_5m_v1",
            class_code="TQBR",
            rationale_ru="Тестовое основание сделки.",
        )
        txt = build_l2_card_text(card, nonce=nonce, ttl_seconds=60)
        assert f"Операция: {op_label}" in txt
        assert rule_label in txt
        assert desc in txt
        assert "FLAT" not in txt
        assert "Стратегия: 2." in txt


def test_multi_account_submitter_and_service_validation() -> None:
    calls: list[str] = []

    async def sub_a(req: L2SubmissionRequest) -> L2SubmissionResult:
        calls.append("A:" + req.account_id)
        return L2SubmissionResult(accepted_for_submission=True, outcome_code="OK")

    async def sub_b(req: L2SubmissionRequest) -> L2SubmissionResult:
        calls.append("B:" + req.account_id)
        return L2SubmissionResult(accepted_for_submission=True, outcome_code="OK")

    from pydantic import SecretStr
    from sqlalchemy import create_engine

    eng = create_engine("postgresql+psycopg://u:p@127.0.0.1:1/none")  # never connected in this test
    try:
        with pytest.raises(ValueError):
            MultiAccountTelegramL2Service(
                eng,
                TelegramL2Config(
                    allowed_user_ids=frozenset({1}),
                    allowed_chat_ids=frozenset({2}),
                    bot_token=SecretStr("x" * 30),
                ),
                sub_a,
                strategy_to_account={"s1": "dup", "s2": "dup"},
            )
    finally:
        eng.dispose()

    multi = MultiAccountEmsOrderSubmitter({"accA": sub_a, "accB": sub_b})  # type: ignore[dict-item]

    async def run() -> None:
        r1 = await multi(
            L2SubmissionRequest(
                nonce=uuid4(),
                user_id=1,
                chat_id=1,
                order_hash="a" * 64,
                signal_id=uuid4(),
                account_id="accB",
            )
        )
        assert r1.accepted_for_submission
        r2 = await multi(
            L2SubmissionRequest(
                nonce=uuid4(),
                user_id=1,
                chat_id=1,
                order_hash="a" * 64,
                signal_id=uuid4(),
                account_id="unknown-acc",
            )
        )
        assert not r2.accepted_for_submission and r2.outcome_code == "ACCOUNT_NOT_IN_TRIO"

    asyncio.run(run())
    assert calls == ["B:accB"]


def test_unfilled_sweeper_intent_rebuild() -> None:
    now = datetime.now(UTC)
    iid = uuid4()
    row = {
        "intent_id": iid,
        "idempotency_key": uuid4(),
        "signal_id": uuid4(),
        "trace_id": "trace-123456",
        "o_account_id": "acc-9",
        "instrument_uid": "uid-9",
        "ticker": "LKOH",
        "class_code": "TQBR",
        "asset_type": "EQUITY",
        "side": "BUY",
        "position_effect": "CLOSE",
        "qty_lots": 2,
        "limit_price": Decimal("7000.10"),
        "order_type": "LIMIT",
        "time_in_force": "DAY",
        "price_kind": "CURRENCY",
        "confirm_margin_trade": False,
        "margin_trading_verified": False,
        "intent_created_at": now,
        "intent_expires_at": now + timedelta(minutes=2),
    }
    intent = UnfilledOrderSweeper._intent_from_row(row)
    assert intent.intent_id == iid
    assert intent.asset_type == AssetType.EQUITY
    assert intent.side == OrderSide.BUY and intent.position_effect == PositionEffect.CLOSE
    assert intent.limit_price == Decimal("7000.10")


def test_fifo_cycles_long_short_partial_and_commissions_conservation() -> None:
    now = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
    # Long: buy 4 lots @100 comm 4 -> sell 2 @110 comm 2 -> sell 2 @90 comm 2
    # Gross total = 2*10*10 + 2*(-10)*10 = 0; total comm = 4+2+2 = 8 -> net cycle must be -8.
    fills = [
        {
            "instrument_uid": "u1",
            "side": "BUY",
            "qty_lots": 4,
            "price": Decimal("100"),
            "commission_rub": Decimal("4"),
            "trade_ts": now,
            "ingest_seq": 1,
        },
        {
            "instrument_uid": "u1",
            "side": "SELL",
            "qty_lots": 2,
            "price": Decimal("110"),
            "commission_rub": Decimal("2"),
            "trade_ts": now + timedelta(minutes=10),
            "ingest_seq": 2,
        },
    ]
    p1 = compute_fifo_cycles(fills, default_lot_sizes={"u1": 10})
    assert p1["cycles"] == []
    assert p1["open_lots_by_uid"] == {"u1": 2}
    assert Decimal(p1["realized_legs_net_rub"]) == Decimal("196.00")

    fills.append(
        {
            "instrument_uid": "u1",
            "side": "SELL",
            "qty_lots": 2,
            "price": Decimal("90"),
            "commission_rub": Decimal("2"),
            "trade_ts": now + timedelta(minutes=20),
            "ingest_seq": 3,
        }
    )
    p2 = compute_fifo_cycles(fills, default_lot_sizes={"u1": 10})
    assert len(p2["cycles"]) == 1
    c = p2["cycles"][0]
    assert (
        c["direction"] == "LONG"
        and c["net_pnl_rub"] == "-8.00"
        and c["gross_pnl_rub"] == "0.00"
        and c["commission_rub"] == "8.00"
    )
    assert p2["open_lots_by_uid"] == {}
    s2 = summarize_cycles(p2["cycles_with_dec"])
    assert s2["closed_cycles"] == 1 and s2["wins"] == 0 and s2["win_rate_pct"] == 0.0

    # Short profitable cycle: sell short 3 @200 comm 3 -> cover buy 3 @180 comm 2.7 -> gross +600, comm 5.7, net 594.3
    sf = [
        {
            "instrument_uid": "u2",
            "side": "SELL",
            "qty_lots": 3,
            "price": Decimal("200"),
            "commission_rub": Decimal("3"),
            "trade_ts": now,
            "ingest_seq": 1,
        },
        {
            "instrument_uid": "u2",
            "side": "BUY",
            "qty_lots": 3,
            "price": Decimal("180"),
            "commission_rub": Decimal("2.7"),
            "trade_ts": now + timedelta(minutes=30),
            "ingest_seq": 2,
        },
    ]
    ps = compute_fifo_cycles(sf, default_lot_sizes={"u2": 10})
    assert len(ps["cycles"]) == 1
    sc = ps["cycles"][0]
    assert (
        sc["direction"] == "SHORT"
        and sc["net_pnl_rub"] == "594.30"
        and sc["gross_pnl_rub"] == "600.00"
    )
    ss = summarize_cycles(ps["cycles_with_dec"])
    assert (
        ss["closed_cycles_short"] == 1
        and ss["short_closed_net_pnl_rub"] == "594.30"
        and ss["win_rate_pct"] == 100.0
    )


def test_multi_account_submitter_shutdown_gate_blocks_before_submission() -> None:
    calls: list[str] = []

    async def sub_a(req: L2SubmissionRequest) -> L2SubmissionResult:
        calls.append(req.account_id)
        return L2SubmissionResult(accepted_for_submission=True, outcome_code="OK")

    allowed = False
    multi = MultiAccountEmsOrderSubmitter(  # type: ignore[arg-type]
        {"accA": sub_a}, can_submit=lambda: allowed
    )
    req = L2SubmissionRequest(
        nonce=uuid4(),
        user_id=1,
        chat_id=1,
        order_hash="b" * 64,
        signal_id=uuid4(),
        account_id="accA",
    )

    async def run() -> None:
        nonlocal allowed
        r_blocked = await multi(req)
        assert not r_blocked.accepted_for_submission
        assert r_blocked.outcome_code == "CONTOUR_STOPPING"
        assert r_blocked.detail_ru and "НЕ отправлена" in r_blocked.detail_ru
        assert calls == []

        allowed = True
        r_ok = await multi(req)
        assert r_ok.accepted_for_submission and r_ok.outcome_code == "OK"
        assert calls == ["accA"]

    asyncio.run(run())
