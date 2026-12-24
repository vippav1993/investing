from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

from moex_agent.core.enums import (
    AssetType,
    AutonomyLevel,
    CashEntryType,
    KillSwitchMode,
    OrderSide,
    OrderStatus,
    OrderTypeKind,
    PositionEffect,
    PriceKind,
    SessionProfileName,
    TimeInForceKind,
)
from moex_agent.core.messages import (
    BUS_ADAPTER,
    BarEvent,
    CashLedgerEntry,
    FillEvent,
    KillSwitchEvent,
    OrderEvent,
    OrderIntent,
    QuoteEvent,
    RiskDecision,
    SignalEnvelope,
    SignalOutcome,
)
from moex_agent.core.signal import Direction, Signal, SignalSource


def make_signal() -> Signal:
    return Signal.model_validate(
        {
            "signal_id": uuid4(),
            "strategy_id": "mom_v1",
            "code_version": "abc1234",
            "source": SignalSource.QUANT_RULE,
            "instrument_uid": "u1",
            "ticker": "SBER",
            "class_code": "TQBR",
            "direction": Direction.LONG,
            "horizon_seconds": 3600,
            "generated_at": T0,
            "data_asof": T0 - timedelta(seconds=5),
            "valid_until": T0 + timedelta(minutes=30),
            "ref_price": Decimal("300.50"),
            "max_entry_price": Decimal("301.00"),
            "risk_budget_rub": Decimal("5000"),
        }
    )


T0 = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
H64 = "a" * 64
H64B = "b" * 64


def _common_event() -> dict[str, object]:
    return {"recv_ts": T0, "mono_ns": 100, "stream_id": "s1", "trace_id": "abcdef1234567890"}


def make_quote(**kw: object) -> QuoteEvent:
    d: dict[str, object] = {
        **_common_event(),
        "instrument_uid": "u1",
        "ticker": "SBER",
        "class_code": "TQBR",
        "bid_price": Decimal("300"),
        "ask_price": Decimal("300.5"),
        "session_profile": SessionProfileName.MAIN,
        "trading_status": "SECURITY_TRADING_STATUS_NORMAL_TRADING",
    }
    d.update(kw)
    return QuoteEvent.model_validate(d)


def make_bar() -> BarEvent:
    return BarEvent.model_validate(
        {
            **_common_event(),
            "instrument_uid": "u1",
            "ticker": "SBER",
            "class_code": "TQBR",
            "timeframe": "5m",
            "start_ts": T0,
            "end_ts": T0 + timedelta(minutes=5),
            "available_ts": T0 + timedelta(minutes=5, milliseconds=200),
            "open": Decimal("100"),
            "high": Decimal("101"),
            "low": Decimal("99"),
            "close": Decimal("100.5"),
            "volume_lots": 10,
        }
    )


def make_risk_decision(**kw: object) -> RiskDecision:
    d: dict[str, object] = {
        "decision_id": uuid4(),
        "trace_id": "abcdef1234567890",
        "signal_id": uuid4(),
        "approved": True,
        "rule_codes": ["OK"],
        "qty_lots": 5,
        "limit_price": Decimal("300"),
        "limits_sha256": H64,
        "state_hash": H64B,
        "kill_switch": KillSwitchMode.NORMAL,
        "autonomy": AutonomyLevel.L2,
        "decided_at": T0,
    }
    d.update(kw)
    return RiskDecision.model_validate(d)


def make_order_intent(**kw: object) -> OrderIntent:
    d: dict[str, object] = {
        "intent_id": uuid4(),
        "idempotency_key": uuid4(),
        "signal_id": uuid4(),
        "trace_id": "abcdef1234567890",
        "account_id": "123456789",
        "instrument_uid": "u1",
        "ticker": "SBER",
        "class_code": "TQBR",
        "asset_type": AssetType.EQUITY,
        "side": OrderSide.BUY,
        "qty_lots": 10,
        "limit_price": Decimal("300.50"),
        "created_at": T0,
        "expires_at": T0 + timedelta(seconds=45),
    }
    d.update(kw)
    return OrderIntent.model_validate(d)


def make_order_event(**kw: object) -> OrderEvent:
    d: dict[str, object] = {
        **_common_event(),
        "event_id": uuid4(),
        "order_uuid": uuid4(),
        "intent_id": uuid4(),
        "idempotency_key": uuid4(),
        "from_status": OrderStatus.SENT,
        "to_status": OrderStatus.SUBMISSION_UNKNOWN,
        "account_id": "123",
    }
    d.update(kw)
    return OrderEvent.model_validate(d)


def make_fill(**kw: object) -> FillEvent:
    d: dict[str, object] = {
        **_common_event(),
        "account_id": "123",
        "trade_id": "T-1",
        "order_uuid": uuid4(),
        "instrument_uid": "u1",
        "side": OrderSide.BUY,
        "qty_lots": 3,
        "price": Decimal("300"),
        "commission_rub": Decimal("0.45"),
        "trade_ts": T0,
        "settlement_date": date(2026, 12, 25),
    }
    d.update(kw)
    return FillEvent.model_validate(d)


def make_ks_event() -> KillSwitchEvent:
    return KillSwitchEvent.model_validate(
        {
            "trace_id": "abcdef1234567890",
            "mode": KillSwitchMode.HALT_NEW,
            "previous_mode": KillSwitchMode.NORMAL,
            "reason_code": "TECH_STREAM_STALE",
            "trigger_class": "TECHNICAL",
            "triggered_at": T0,
            "cooldown_until": T0 + timedelta(minutes=15),
            "limits_sha256": H64,
        }
    )


def make_cash_entry(**kw: object) -> CashLedgerEntry:
    d: dict[str, object] = {
        "entry_id": uuid4(),
        "trace_id": "abcdef1234567890",
        "account_id": "123",
        "entry_type": CashEntryType.COMMISSION,
        "amount_rub": Decimal("-0.45"),
        "settlement_date": date(2026, 12, 25),
        "effective_ts": T0,
    }
    d.update(kw)
    return CashLedgerEntry.model_validate(d)


def make_outcome(**kw: object) -> SignalOutcome:
    d: dict[str, object] = {
        "outcome_id": uuid4(),
        "trace_id": "abcdef1234567890",
        "signal_id": uuid4(),
        "instrument_uid": "u1",
        "ticker": "SBER",
        "direction": Direction.LONG,
        "source": SignalSource.QUANT_RULE,
        "was_executed": True,
        "horizon_end_ts": T0 + timedelta(days=5),
        "entry_vwap": Decimal("300"),
        "exit_vwap": Decimal("310"),
        "realized_pnl_rub": Decimal("98.50"),
        "costs_rub": Decimal("1.50"),
        "computed_at": T0 + timedelta(days=5, minutes=10),
    }
    d.update(kw)
    return SignalOutcome.model_validate(d)


def all_messages() -> list[BaseModel]:
    return [
        make_quote(),
        make_bar(),
        SignalEnvelope(signal=make_signal()),
        make_risk_decision(),
        make_order_intent(),
        make_order_event(),
        make_fill(),
        make_ks_event(),
        make_cash_entry(),
        make_outcome(),
    ]


@pytest.mark.parametrize("msg", all_messages(), ids=lambda m: type(m).__name__)
def test_bus_round_trip_exact_decimal_and_types(msg: BaseModel) -> None:
    dumped = msg.model_dump(mode="json")
    restored = BUS_ADAPTER.validate_python(dumped)
    assert restored == msg


@pytest.mark.parametrize("msg", all_messages(), ids=lambda m: type(m).__name__)
def test_extra_forbid_on_every_bus_model(msg: BaseModel) -> None:
    payload = msg.model_dump()
    payload["unexpected_extra_key"] = "evil"
    with pytest.raises(ValidationError) as ei:
        type(msg).model_validate(payload)
    assert any(e["type"] == "extra_forbidden" for e in ei.value.errors())


def test_discriminated_union_rejects_unknown_msg_type() -> None:
    with pytest.raises(ValidationError):
        BUS_ADAPTER.validate_python({"msg_type": "unknown.topic"})


def test_quote_validations() -> None:
    assert (
        make_quote(bid_price=None, ask_price=None, last_price=Decimal("300")).last_price is not None
    )
    make_quote(bid_price=Decimal("300"), ask_price=Decimal("300"))
    with pytest.raises(ValidationError, match="Crossed book"):
        make_quote(bid_price=Decimal("301"), ask_price=Decimal("300"))
    with pytest.raises(ValidationError):
        make_quote(bid_price=None, ask_price=None, last_price=None)
    from datetime import timezone

    with pytest.raises(ValidationError):
        make_quote(recv_ts=T0.astimezone(timezone(timedelta(hours=3))))
    assert make_quote(event_ts=None, source_seq=None).event_ts is None


def test_risk_decision_invariants() -> None:
    make_risk_decision(
        approved=True,
        kill_switch=KillSwitchMode.REDUCE_ONLY,
        position_effect=PositionEffect.CLOSE,
    )
    with pytest.raises(ValidationError, match="Rejected RiskDecision"):
        make_risk_decision(approved=False, qty_lots=0, rule_codes=[])
    with pytest.raises(ValidationError, match="Rejected RiskDecision"):
        make_risk_decision(approved=False, qty_lots=2, rule_codes=["X"])
    make_risk_decision(approved=False, qty_lots=0, rule_codes=["VETO"])
    with pytest.raises(ValidationError, match="RiskDecision requires qty_lots"):
        make_risk_decision(approved=True, qty_lots=0)
    with pytest.raises(ValidationError, match="limit_price"):
        make_risk_decision(approved=True, limit_price=None)
    with pytest.raises(ValidationError, match="L1"):
        make_risk_decision(approved=True, autonomy=AutonomyLevel.L1)
    with pytest.raises(ValidationError, match="kill_switch"):
        make_risk_decision(
            approved=True, kill_switch=KillSwitchMode.HALT_NEW, position_effect=PositionEffect.OPEN
        )


def test_order_intent_invariants() -> None:
    make_order_intent(time_in_force=TimeInForceKind.FOK, order_type=OrderTypeKind.LIMIT)
    make_order_intent(order_type=OrderTypeKind.MARKET, time_in_force=TimeInForceKind.DAY)
    with pytest.raises(ValidationError, match="created_at < expires_at"):
        make_order_intent(expires_at=T0)
    with pytest.raises(ValidationError, match="time_in_force applies only"):
        make_order_intent(order_type=OrderTypeKind.MARKET, time_in_force=TimeInForceKind.FOK)
    with pytest.raises(ValidationError, match="PRICE_TYPE_POINT"):
        make_order_intent(price_kind=PriceKind.POINT, asset_type=AssetType.EQUITY)
    make_order_intent(price_kind=PriceKind.POINT, asset_type=AssetType.FUTURE)
    make_order_intent(price_kind=PriceKind.POINT, asset_type=AssetType.BOND)
    with pytest.raises(ValidationError, match="confirm_margin_trade"):
        make_order_intent(confirm_margin_trade=True, margin_trading_verified=False)
    make_order_intent(confirm_margin_trade=True, margin_trading_verified=True)
    assert make_order_intent().confirm_margin_trade is False


def test_cash_ledger_and_signal_outcome_invariants() -> None:
    make_cash_entry(entry_type=CashEntryType.CASH_DEPOSIT, amount_rub=Decimal("50000"))
    with pytest.raises(ValidationError, match="non-zero"):
        make_cash_entry(amount_rub=Decimal("0"))
    counterfactual = make_outcome(
        was_executed=False, realized_pnl_rub=Decimal("0"), hypothetical_return_bps=Decimal("35")
    )
    assert counterfactual.realized_pnl_rub == 0
    with pytest.raises(ValidationError, match="zero realized_pnl_rub"):
        make_outcome(was_executed=False, realized_pnl_rub=Decimal("100"))
