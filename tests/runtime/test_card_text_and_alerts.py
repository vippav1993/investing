from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

from moex_agent.core.enums import PositionEffect
from moex_agent.core.signal import Direction
from moex_agent.runtime.telegram_alerts import format_risk_alert_message
from moex_agent.runtime.telegram_l2 import (
    DEFAULT_RISK_WARNING_RU,
    L2OrderCard,
    build_l2_card_text,
)


def _card(**kw: object) -> L2OrderCard:
    base: dict[str, object] = {
        "signal_id": uuid4(),
        "account_id": "50cf639d-5e4a-4fa5-8558-50a57f4f82b5",
        "instrument_uid": "e6123145-9665-43e0-8413-cd61b8aa9b13",
        "ticker": "SBER",
        "direction": Direction.LONG,
        "qty_lots": 5,
        "limit_price": Decimal("301.25"),
        "position_effect": PositionEffect.OPEN,
    }
    base.update(kw)
    return L2OrderCard(**base)  # type: ignore[arg-type]


def test_l2_card_text_buy_has_operation_ticker_basis_and_warning() -> None:
    nonce = uuid4()
    card = _card(
        class_code="TQBR",
        rationale_ru="Основание покупки — отскок в восходящем тренде: RSI(14)=38.50.",
        ref_price=Decimal("302.00"),
        stop_price=Decimal("295.00"),
        horizon_seconds=432000,
    )
    txt = build_l2_card_text(card, nonce=nonce, ttl_seconds=45)
    assert "Операция: ПОКУПКА" in txt
    assert "Тикер: SBER (режим TQBR)" in txt
    assert "ОСНОВАНИЕ СДЕЛКИ:" in txt
    assert "RSI(14)=38.50" in txt
    assert "не выше 301.25 ₽" in txt
    assert "Горизонт сценария:" in txt
    assert DEFAULT_RISK_WARNING_RU in txt
    assert "FLAT" not in txt and len(txt) <= 4096
    assert str(nonce)[:13] in txt


def test_l2_card_text_close_and_fallback_never_show_raw_flat() -> None:
    close_card = _card(
        direction=Direction.FLAT,
        position_effect=PositionEffect.CLOSE,
        class_code="TQBR",
        rationale_ru="Основание выхода из позиции (продажа): достигнут горизонт удержания.",
    )
    txt = build_l2_card_text(
        close_card, nonce=uuid4(), ttl_seconds=60, risk_warning_ru=DEFAULT_RISK_WARNING_RU
    )
    assert "Операция: ПРОДАЖА" in txt
    assert "не ниже" in txt
    assert "FLAT" not in txt
    assert "достигнут горизонт удержания" in txt

    fallback = build_l2_card_text(
        _card(rationale_ru=None, class_code=None), nonce=uuid4(), ttl_seconds=60
    )
    assert "Текстовое основание в сигнале не заполнено" in fallback
    assert "Тикер: SBER\n" in fallback
    assert DEFAULT_RISK_WARNING_RU in fallback

    long_rationale = "Очень длинное основание. " * 100
    long_txt = build_l2_card_text(
        _card(rationale_ru=long_rationale[:1500]), nonce=uuid4(), ttl_seconds=60
    )
    assert len(long_txt) <= 4096 and DEFAULT_RISK_WARNING_RU in long_txt

    drill_txt = build_l2_card_text(
        _card(rationale_ru="OPERATOR_L2_DRILL_BUY_OPEN"), nonce=uuid4(), ttl_seconds=60
    )
    assert "OPERATOR_L2_DRILL_BUY_OPEN" not in drill_txt
    assert "тестовый прогон" in drill_txt.lower()


def test_l2_approval_hash_ignores_display_only_fields() -> None:
    sid = uuid4()
    c1 = _card(signal_id=sid)
    c2 = _card(
        signal_id=sid,
        class_code="TQBR",
        rationale_ru="Другое текстовое описание для человека",
        stop_price=Decimal("290"),
        ref_price=Decimal("301"),
        horizon_seconds=600,
    )
    assert c1.approval_hash() == c2.approval_hash()


def test_risk_alert_messages_are_clear_russian_with_codes_kept() -> None:
    ks = format_risk_alert_message(
        {
            "kind": "KILL_SWITCH",
            "previous_mode": "NORMAL",
            "mode": "CANCEL_ONLY",
            "reason_code": "SUBMISSION_UNKNOWN",
            "trigger_class": "TECHNICAL",
            "triggered_at": "2026-12-26T09:00:00+00:00",
        },
        outbox_id=10,
    )
    assert "ТОЛЬКО ОТМЕНА ОРДЕРОВ" in ks
    assert "защита от двойного ордера" in ks
    assert "NORMAL → CANCEL_ONLY" in ks and "ID уведомления: 10" in ks
    assert "<b>" not in ks and "inline_keyboard" not in ks

    inc = format_risk_alert_message(
        {
            "kind": "RECONCILE_INCIDENT",
            "incident_id": "inc-9",
            "account_id": "ACC-1",
            "incident_kind": "POSITION_MISMATCH",
            "severity": "CRITICAL",
            "detected_at": "2026-12-26T09:00:00+00:00",
        },
        outbox_id=11,
    )
    assert "количество бумаг" in inc
    assert "КРИТИЧЕСКАЯ" in inc
    assert "POSITION_MISMATCH" in inc and "CRITICAL" in inc and "inc-9" in inc
    assert "молча НЕ перезаписываются" in inc

    su = format_risk_alert_message(
        {
            "kind": "SUBMISSION_UNKNOWN",
            "account_id": "ACC-2",
            "order_uuid": "ou-123",
            "exchange_order_id": None,
            "reason_code": "BROKER_POST_UNKNOWN:DEADLINE_EXCEEDED",
            "occurred_at": "2026-12-26T09:00:00+00:00",
            "side": "SELL",
            "ticker": "SBER",
            "class_code": "TQBR",
            "qty_lots": 3,
        },
        outbox_id=12,
    )
    assert "ПРОДАЖА SBER (TQBR), объём 3 лот(ов)" in su
    assert "ЗАПРЕЩЕНА" in su and "пока неизвестен" in su and "SUBMISSION_UNKNOWN" in su

    su_buy = format_risk_alert_message(
        {"kind": "SUBMISSION_UNKNOWN", "side": "BUY", "ticker": "GAZP", "qty_lots": 1},
        outbox_id=13,
    )
    assert "ПОКУПКА GAZP" in su_buy
