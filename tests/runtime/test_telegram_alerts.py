from __future__ import annotations

import asyncio
from typing import Any

import pytest

from moex_agent.runtime.telegram_alerts import (
    RISK_ALERT_TOPIC,
    TelegramRiskAlertConfig,
    TelegramRiskAlertLoop,
    format_risk_alert_message,
)


def test_risk_alert_config_rejects_invalid_whitelist_and_intervals() -> None:
    with pytest.raises(ValueError):
        TelegramRiskAlertConfig(chat_ids=frozenset())
    with pytest.raises(ValueError):
        TelegramRiskAlertConfig(chat_ids=frozenset(range(100, 130)))
    with pytest.raises(ValueError):
        TelegramRiskAlertConfig.model_validate({"chat_ids": [True]})
    with pytest.raises(ValueError):
        TelegramRiskAlertConfig(chat_ids=frozenset({123}), scan_window_seconds=0)
    with pytest.raises(ValueError):
        TelegramRiskAlertConfig(chat_ids=frozenset({123}), batch_size=0)
    with pytest.raises(ValueError):
        TelegramRiskAlertConfig(chat_ids=frozenset({123}), max_attempts=0)
    ok = TelegramRiskAlertConfig(chat_ids=frozenset({745071787}))
    assert ok.max_attempts == 8
    assert ok.scan_window_seconds == 3600.0


def test_loop_requires_exactly_one_transport() -> None:
    class _DummyEngine:
        pass

    cfg = TelegramRiskAlertConfig(chat_ids=frozenset({1}))

    async def _send(_c: int, _t: str) -> None:
        return None

    with pytest.raises(ValueError):
        TelegramRiskAlertLoop(_DummyEngine(), config=cfg)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        TelegramRiskAlertLoop(  # type: ignore[arg-type]
            _DummyEngine(),
            config=cfg,
            bot_client=object(),  # type: ignore[arg-type]
            send_fn=_send,
        )


def test_format_messages_are_plain_text_and_cover_all_event_kinds() -> None:
    ks = format_risk_alert_message(
        {
            "kind": "KILL_SWITCH",
            "previous_mode": "NORMAL",
            "mode": "HALT_NEW",
            "reason_code": "RECONCILE_INCIDENT",
            "trigger_class": "TECHNICAL",
            "triggered_at": "2026-12-26T09:00:00+00:00",
        },
        outbox_id=42,
    )
    assert "NORMAL → HALT_NEW" in ks
    assert "RECONCILE_INCIDENT" in ks
    assert "ID уведомления: 42" in ks
    assert "<b>" not in ks and "inline_keyboard" not in ks

    inc = format_risk_alert_message(
        {
            "kind": "RECONCILE_INCIDENT",
            "incident_id": "inc-1",
            "account_id": "ACC-1",
            "incident_kind": "CASH_MISMATCH",
            "severity": "CRITICAL",
            "detected_at": "2026-12-26T09:00:00+00:00",
        },
        outbox_id=43,
    )
    assert "CASH_MISMATCH" in inc and "CRITICAL" in inc and "inc-1" in inc

    su = format_risk_alert_message(
        {
            "kind": "SUBMISSION_UNKNOWN",
            "account_id": "ACC-2",
            "order_uuid": "ou-123",
            "exchange_order_id": None,
            "reason_code": "BROKER_POST_UNKNOWN:DEADLINE_EXCEEDED",
            "occurred_at": "2026-12-26T09:00:00+00:00",
        },
        outbox_id=44,
    )
    assert "SUBMISSION_UNKNOWN" in su
    assert "пока неизвестен" in su
    assert "ЗАПРЕЩЕНА" in su

    su_ex = format_risk_alert_message(
        {"kind": "SUBMISSION_UNKNOWN", "exchange_order_id": "EX-1"}, outbox_id=45
    )
    assert "EX-1" in su_ex

    unk = format_risk_alert_message({"kind": "OTHER"}, outbox_id=46)
    assert "OTHER" in unk and "46" in unk
    assert RISK_ALERT_TOPIC == "telegram_risk_alert"


def test_send_message_async_in_client_sends_plain_text_without_keyboard() -> None:
    import json

    import httpx
    from pydantic import SecretStr

    from moex_agent.runtime.telegram_l2 import TelegramBotApiClient, TelegramL2Error

    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 99}})

    async def run() -> None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        bot = TelegramBotApiClient(bot_token=SecretStr("987654:TEST_TOKEN_VALUE"), client=client)
        try:
            with pytest.raises(TelegramL2Error):
                await bot.send_message(True, "bad chat")  # type: ignore[arg-type]
            with pytest.raises(TelegramL2Error):
                await bot.send_message(745071787, "   ")
            await bot.send_message(745071787, "Тестовое риск-уведомление")
        finally:
            await bot.aclose()
            await client.aclose()

    asyncio.run(run())
    assert len(seen) == 1
    body = seen[0]
    assert body["chat_id"] == 745071787
    assert body["text"] == "Тестовое риск-уведомление"
    assert "reply_markup" not in body
    assert "parse_mode" not in body
