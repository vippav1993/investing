from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from moex_agent.core.enums import AutonomyLevel, OrderSide, PositionEffect
from moex_agent.core.messages import RiskDecision
from moex_agent.core.signal import Direction, Signal
from moex_agent.runtime.outbox import OutboxMessage
from moex_agent.runtime.strategy_service import DECISION_OUTBOX_TOPIC
from moex_agent.runtime.telegram_l2 import (
    L2OrderCard,
    TelegramL2Error,
    TelegramL2Service,
)
from moex_agent.runtime.trio_execution import L2CardRateLimiter, build_trio_l2_card_handler


def _card() -> L2OrderCard:
    return L2OrderCard(
        signal_id=uuid4(),
        account_id="acc-1",
        instrument_uid="u1",
        ticker="TEST",
        direction=Direction.LONG,
        qty_lots=10,
        limit_price=Decimal("100"),
        position_effect=PositionEffect.OPEN,
        order_side=OrderSide.BUY,
        strategy_id="trio_donchian_rvol_5m_v1",
        class_code="TQBR",
        rationale_ru="тест",
        stop_price=Decimal("99"),
        ref_price=Decimal("100"),
        horizon_seconds=3600,
    )


def _make_service(monkeypatch: pytest.MonkeyPatch, revoked: list[Any]) -> TelegramL2Service:
    svc = TelegramL2Service.__new__(TelegramL2Service)
    svc._config = SimpleNamespace(risk_warning_ru="Песочница")

    async def fake_issue_approval(**kw):
        nonce = uuid4()
        return SimpleNamespace(nonce=nonce, callback_data=f"l2:{nonce.hex}")

    monkeypatch.setattr(svc, "issue_approval", fake_issue_approval)
    monkeypatch.setattr(svc, "_revoke_undelivered_sync", lambda n, kind: revoked.append((n, kind)))
    return svc


def test_issue_and_send_retries_network_timeout_with_same_nonce_and_succeeds(monkeypatch) -> None:
    revoked: list = []
    svc = _make_service(monkeypatch, revoked)
    seen_nonces: list[str] = []

    async def flaky_sender(chat_id, text, markup):
        seen_nonces.append(markup["inline_keyboard"][0][0]["callback_data"])
        if len(seen_nonces) < 3:
            raise TelegramL2Error("TELEGRAM_API_HTTP_ERROR", "ReadTimeout")

    out = asyncio.run(
        svc.issue_and_send(
            card=_card(), user_id=1, chat_id=1, send_card_fn=flaky_sender, retry_backoff_s=0.0
        )
    )
    assert out.nonce is not None
    assert len(seen_nonces) == 3
    assert len(set(seen_nonces)) == 1  # same nonce -> idempotent if first reached Telegram
    assert revoked == []


def test_issue_and_send_does_not_retry_api_rejection_and_revokes() -> None:
    async def run():
        revoked: list = []
        svc = TelegramL2Service.__new__(TelegramL2Service)
        svc._config = SimpleNamespace(risk_warning_ru="Песочница")
        nonce = uuid4()

        async def fake_issue(**kw):
            return SimpleNamespace(nonce=nonce, callback_data=f"l2:{nonce.hex}")

        svc.issue_approval = fake_issue  # type: ignore[method-assign]
        svc._revoke_undelivered_sync = lambda n, k: revoked.append((n, k))  # type: ignore[method-assign]
        calls = 0

        async def rejected_sender(chat_id, text, markup):
            nonlocal calls
            calls += 1
            raise TelegramL2Error("TELEGRAM_API_REJECTED", "Forbidden")

        with pytest.raises(TelegramL2Error) as err:
            await svc.issue_and_send(
                card=_card(),
                user_id=1,
                chat_id=1,
                send_card_fn=rejected_sender,
                retry_backoff_s=0.0,
            )
        assert err.value.code == "TELEGRAM_CARD_SEND_FAILED"
        assert calls == 1
        assert len(revoked) == 1

    asyncio.run(run())


def test_issue_and_send_bounded_attempts_then_revokes_once() -> None:
    async def run():
        revoked: list = []
        svc = TelegramL2Service.__new__(TelegramL2Service)
        svc._config = SimpleNamespace(risk_warning_ru="Песочница")
        nonce = uuid4()

        async def fake_issue(**kw):
            return SimpleNamespace(nonce=nonce, callback_data=f"l2:{nonce.hex}")

        svc.issue_approval = fake_issue  # type: ignore[method-assign]
        svc._revoke_undelivered_sync = lambda n, k: revoked.append((n, k))  # type: ignore[method-assign]
        calls = 0

        async def always_timeout_sender(chat_id, text, markup):
            nonlocal calls
            calls += 1
            raise TelegramL2Error("TELEGRAM_API_HTTP_ERROR", "timeout")

        with pytest.raises(TelegramL2Error):
            await svc.issue_and_send(
                card=_card(),
                user_id=1,
                chat_id=1,
                send_card_fn=always_timeout_sender,
                retry_backoff_s=0.0,
            )
        assert calls == 3
        assert len(revoked) == 1

    asyncio.run(run())


def test_send_card_timeout_8s_and_default_call_untouched() -> None:
    captured: list[dict[str, Any]] = []

    class _FakeAsyncClient:
        timeout = 30.0

        async def post(self, url, json=None, timeout=None):
            captured.append({"url": url.split("/bot")[1].split("/")[-1], "timeout": timeout})
            return SimpleNamespace(status_code=200, json=lambda: {"ok": True, "result": {"id": 1}})

        async def aclose(self):
            return None

    from moex_agent.runtime.telegram_l2 import TelegramBotApiClient

    cli = TelegramBotApiClient(
        bot_token=__import__("pydantic").SecretStr("x" * 10), client=_FakeAsyncClient()
    )
    asyncio.run(cli.send_card(1, "hi", {"inline_keyboard": []}))
    asyncio.run(cli.get_me())
    assert captured[0] == {"url": "sendMessage", "timeout": 8.0}
    assert captured[1] == {"url": "getMe", "timeout": None}


def test_handler_releases_rate_limit_on_failed_delivery_so_next_signal_passes() -> None:
    sent: list[str] = []
    attempts: list[str] = []

    class _FakeTelegramService:
        config = SimpleNamespace(allowed_user_ids=frozenset({1}), allowed_chat_ids=frozenset({1}))

        async def issue_and_send(self, card, user_id, chat_id, send_card_fn, ttl_seconds):
            attempts.append(card.ticker)
            if len(attempts) == 1:
                raise TelegramL2Error("TELEGRAM_CARD_SEND_FAILED", "timeout")
            sent.append(card.ticker)

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def execute(self, *a, **k):
            class _R:
                def scalar_one(self):
                    return 0

                def first(self):
                    return None

            return _R()

    class _FakeEngine:
        def connect(self):
            return _FakeConn()

    now = datetime.now(UTC)
    rate_limiter = L2CardRateLimiter(max_per_strategy=1, max_global=3, window_seconds=60.0)

    def msg_for(ticker: str, sid: str) -> OutboxMessage:
        sig = Signal(
            signal_id=uuid4(),
            strategy_id=sid,
            code_version="test-v1",
            source="QUANT_RULE",
            instrument_uid="u-" + ticker,
            ticker=ticker,
            class_code="TQBR",
            direction=Direction.LONG,
            horizon_seconds=14400,
            generated_at=now,
            data_asof=now,
            valid_until=now + timedelta(minutes=5),
            ref_price=Decimal("100"),
            max_entry_price=Decimal("101"),
            invalidation_price=Decimal("98"),
            risk_budget_rub=Decimal("3000"),
        )
        dec = RiskDecision(
            msg_type="risk.decision",
            decision_id=uuid4(),
            trace_id="trace-test-1",
            signal_id=sig.signal_id,
            approved=True,
            rule_codes=[],
            qty_lots=10,
            limit_price=Decimal("100"),
            position_effect=PositionEffect.OPEN,
            limits_sha256="0" * 64,
            state_hash="1" * 64,
            kill_switch="NORMAL",
            autonomy=AutonomyLevel.L2,
            decided_at=now,
        )
        return OutboxMessage(
            outbox_id=1,
            topic=DECISION_OUTBOX_TOPIC,
            message_key=ticker,
            payload={
                "signal": sig.model_dump(mode="json"),
                "decision": dec.model_dump(mode="json"),
            },
            headers={},
            dedup_key=None,
            attempts=0,
        )

    sid = "trio_donchian_rvol_5m_v1"
    handler, stats, extra = build_trio_l2_card_handler(
        _FakeEngine(),  # type: ignore[arg-type]
        _FakeTelegramService(),  # type: ignore[arg-type]
        SimpleNamespace(send_card=lambda *a, **k: None),
        strategy_to_account={sid: "acc-1"},
        recipients=[(1, 1)],
        rate_limiter=rate_limiter,
        ttl_seconds=180,
    )
    asyncio.run(handler(msg_for("AAA", sid)))  # fails delivery -> slot released
    asyncio.run(handler(msg_for("BBB", sid)))  # must now pass limiter and succeed!
    assert attempts == ["AAA", "BBB"]
    assert sent == ["BBB"]
    assert stats.cards_send_failed == 1 and stats.cards_sent == 1
    assert extra.get("skipped_rate_limited", 0) == 0
    assert extra["rate_limit_released_on_failed_delivery"] == 1
