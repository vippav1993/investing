from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import Engine
from tests.db.recovery_alert_testkit import MigratedTemplate

from moex_agent.core.audit import verify_audit_chain
from moex_agent.runtime.telegram_alerts import (
    RISK_ALERT_TOPIC,
    TelegramRiskAlertConfig,
    TelegramRiskAlertLoop,
)
from moex_agent.runtime.telegram_l2 import TelegramBotApiClient

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def tmpl(admin_db_params: dict[str, object]) -> Any:
    with MigratedTemplate(admin_db_params) as t:
        yield t


def _seed_risk_events(app_engine: Engine) -> tuple[str, str]:
    now = datetime.now(UTC)
    ks_id = str(uuid4())
    inc_id = str(uuid4())
    with app_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO kill_switch_events ("
                " kill_event_id, mode, previous_mode, reason_code, trigger_class,"
                " triggered_at, trace_id)"
                " VALUES (:k, 'HALT_NEW', 'NORMAL', 'RECONCILE_INCIDENT', 'TECHNICAL', :t, :tr)"
            ),
            {"k": ks_id, "t": now - timedelta(seconds=5), "tr": f"ks-tr-{uuid4().hex[:10]}"},
        )
        conn.execute(
            text(
                "INSERT INTO reconcile_incidents ("
                " incident_id, account_id, kind, severity, expected, observed, detected_at, trace_id)"
                " VALUES (:i, 'ACC-ALERT-T', 'CASH_MISMATCH', 'CRITICAL', '{}'::jsonb, '{}'::jsonb,"
                " :t, :tr)"
            ),
            {"i": inc_id, "t": now - timedelta(seconds=4), "tr": f"inc-tr-{uuid4().hex[:10]}"},
        )
    return ks_id, inc_id


def _count_outbox(app_engine: Engine, topic: str = RISK_ALERT_TOPIC) -> int:
    with app_engine.connect() as c:
        return int(
            c.execute(
                text("SELECT count(*) FROM outbox_events WHERE topic = :t"), {"t": topic}
            ).scalar_one()
        )


def test_collect_is_idempotent_and_survives_restart_without_duplicates(
    tmpl: MigratedTemplate,
) -> None:
    async def run(app_engine: Engine) -> None:
        ks_id, inc_id = _seed_risk_events(app_engine)
        sent: list[tuple[int, str]] = []

        async def send_fn(chat_id: int, text_v: str) -> None:
            sent.append((chat_id, text_v))

        cfg = TelegramRiskAlertConfig(chat_ids=frozenset({745071787}), scan_window_seconds=3600.0)
        loop1 = TelegramRiskAlertLoop(app_engine, config=cfg, send_fn=send_fn)
        n1 = await loop1.collect_once()
        assert n1 == 2, (n1, ks_id, inc_id)
        assert await loop1.collect_once() == 0
        assert _count_outbox(app_engine) == 2

        # Simulate process restart: brand-new loop instance with same DB.
        loop2 = TelegramRiskAlertLoop(app_engine, config=cfg, send_fn=send_fn)
        assert await loop2.collect_once() == 0
        assert _count_outbox(app_engine) == 2

        # Dispatch delivers plain text to whitelisted chat only and marks published_at.
        assert await loop2.dispatch_once() == 2
        assert len(sent) == 2
        assert all(c == 745071787 for c, _ in sent)
        with app_engine.connect() as conn:
            pub_cnt = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM outbox_events WHERE topic = :t AND published_at IS NOT NULL"
                    ),
                    {"t": RISK_ALERT_TOPIC},
                ).scalar_one()
            )
            assert pub_cnt == 2
        # Subsequent dispatch is a no-op (published_at is set).
        assert await loop2.dispatch_once() == 0
        assert len(sent) == 2

    async def wrap() -> None:
        with tmpl.clone() as (app_e, _own_e):
            await run(app_e)

    asyncio.run(wrap())


def test_real_telegram_bot_client_dispatch_uses_sendmessage_without_token_leak(
    tmpl: MigratedTemplate,
) -> None:
    token_value = "776655:SUPER_SECRET_TG_TOKEN_123"

    async def run(app_engine: Engine) -> None:
        _ks_id, _inc_id = _seed_risk_events(app_engine)
        bodies: list[tuple[str, dict[str, Any]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            body = json.loads(request.content.decode("utf-8"))
            bodies.append((path, body))
            assert "reply_markup" not in body
            assert "parse_mode" not in body
            assert body["chat_id"] == 745071787
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 555}})

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        bot = TelegramBotApiClient(bot_token=SecretStr(token_value), client=http_client)
        try:
            cfg = TelegramRiskAlertConfig(chat_ids=frozenset({745071787}))
            loop = TelegramRiskAlertLoop(app_engine, config=cfg, bot_client=bot)
            assert await loop.collect_once() == 2
            assert await loop.dispatch_once() == 2
            assert len(bodies) == 2
            assert all(p.endswith("/sendMessage") for p, _ in bodies)
        finally:
            await bot.aclose()
            await http_client.aclose()

        with app_engine.connect() as conn:
            for row in conn.execute(
                text("SELECT payload::text, headers::text FROM outbox_events")
            ).all():
                assert token_value not in str(row[0])
                assert token_value not in str(row[1])
            audit_rows = conn.execute(
                text(
                    "SELECT occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash"
                    " FROM audit_log ORDER BY audit_seq"
                )
            ).all()
            verify_audit_chain(
                [
                    {
                        "occurred_at_iso": r[0].isoformat(),
                        "actor": r[1],
                        "event_type": r[2],
                        "trace_id": r[3],
                        "payload": r[4],
                        "prev_hash": r[5],
                        "entry_hash": r[6],
                    }
                    for r in audit_rows
                ]
            )

    async def wrap() -> None:
        with tmpl.clone() as (app_e, _own_e):
            await run(app_e)

    asyncio.run(wrap())


def test_partial_recipient_failure_never_redelivers_to_already_served_chat(
    tmpl: MigratedTemplate,
) -> None:
    async def run(app_engine: Engine) -> None:
        _seed_risk_events(app_engine)
        chat_ok = 745071787
        chat_fail = 745071799
        counts: dict[int, int] = {chat_ok: 0, chat_fail: 0}
        fail_enabled = True
        secret_frag = "t.SECRET_BEARER_SHOULD_NOT_APPEAR"

        async def send_fn(chat_id: int, _t: str) -> None:
            nonlocal fail_enabled
            counts[chat_id] += 1
            if chat_id == chat_fail and fail_enabled:
                raise RuntimeError(f"network down {secret_frag}")

        cfg = TelegramRiskAlertConfig(
            chat_ids=frozenset({chat_ok, chat_fail}), max_attempts=5, batch_size=50
        )
        loop = TelegramRiskAlertLoop(app_engine, config=cfg, send_fn=send_fn)
        await loop.collect_once()
        await loop.dispatch_once()
        assert counts[chat_ok] == 2  # 2 risk events
        assert counts[chat_fail] == 2

        with app_engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT published_at, attempts, headers::text FROM outbox_events"
                    " WHERE topic = :t ORDER BY outbox_id LIMIT 1"
                ),
                {"t": RISK_ALERT_TOPIC},
            ).one()
            assert row[0] is None
            assert int(row[1]) == 1
            headers = json.loads(str(row[2]))
            assert headers["delivered_chat_ids"] == [chat_ok]
            assert headers["delivery_status"] == "RETRYING"
            assert headers["last_error_type"] == "RuntimeError"
            assert secret_frag not in str(row[2])

        fail_enabled = False
        await loop.dispatch_once()
        # chat_ok received nothing new; chat_fail now received both pending alerts.
        assert counts[chat_ok] == 2
        assert counts[chat_fail] == 4
        with app_engine.connect() as conn:
            unpub = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM outbox_events WHERE topic = :t AND published_at IS NULL"
                    ),
                    {"t": RISK_ALERT_TOPIC},
                ).scalar_one()
            )
            assert unpub == 0

    async def wrap() -> None:
        with tmpl.clone() as (app_e, _own_e):
            await run(app_e)

    asyncio.run(wrap())


def test_max_attempts_exhaustion_stops_storm_keeps_unpublished_and_audits_once(
    tmpl: MigratedTemplate,
) -> None:
    async def run(app_engine: Engine) -> None:
        _seed_risk_events(app_engine)
        calls: list[int] = []

        async def always_fail(chat_id: int, _t: str) -> None:
            calls.append(chat_id)
            raise RuntimeError("telegram unreachable")

        cfg = TelegramRiskAlertConfig(
            chat_ids=frozenset({745071787}), max_attempts=3, poll_interval_seconds=0.05
        )
        loop = TelegramRiskAlertLoop(app_engine, config=cfg, send_fn=always_fail)
        await loop.collect_once()
        for _ in range(5):
            assert await loop.dispatch_once() == 0
        # 2 events * max 3 attempts = 6 HTTP attempts, never an infinite storm.
        assert len(calls) == 6

        with app_engine.connect() as conn:
            unpub = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM outbox_events WHERE topic = :t AND published_at IS NULL"
                    ),
                    {"t": RISK_ALERT_TOPIC},
                ).scalar_one()
            )
            assert unpub == 2
            statuses = [
                str(r[0])
                for r in conn.execute(
                    text("SELECT headers->>'delivery_status' FROM outbox_events")
                ).all()
            ]
            assert statuses == ["EXHAUSTED_UNDELIVERED", "EXHAUSTED_UNDELIVERED"]
            exhausted_audits = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM audit_log"
                        " WHERE event_type = 'telegram_risk_alert_delivery_exhausted'"
                    )
                ).scalar_one()
            )
            assert exhausted_audits == 2

        # `run()` loop catches transport errors internally and stops cleanly on stop_event.
        stop = asyncio.Event()
        task = asyncio.create_task(loop.run(stop))
        await asyncio.sleep(0.15)
        stop.set()
        await asyncio.wait_for(task, timeout=3.0)

        with app_engine.connect() as conn:
            audit_rows = conn.execute(
                text(
                    "SELECT occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash"
                    " FROM audit_log ORDER BY audit_seq"
                )
            ).all()
            verify_audit_chain(
                [
                    {
                        "occurred_at_iso": r[0].isoformat(),
                        "actor": r[1],
                        "event_type": r[2],
                        "trace_id": r[3],
                        "payload": r[4],
                        "prev_hash": r[5],
                        "entry_hash": r[6],
                    }
                    for r in audit_rows
                ]
            )

    async def wrap() -> None:
        with tmpl.clone() as (app_e, _own_e):
            await run(app_e)

    asyncio.run(wrap())


def test_narrowed_whitelist_never_sends_to_removed_chat(tmpl: MigratedTemplate) -> None:
    async def run(app_engine: Engine) -> None:
        _seed_risk_events(app_engine)
        old_chat = 745071787
        seen_old: list[str] = []
        seen_other: list[str] = []

        async def send_old(chat_id: int, text_v: str) -> None:
            if chat_id == old_chat:
                raise RuntimeError("old chat failing")
            await asyncio.sleep(0)

        cfg_all = TelegramRiskAlertConfig(chat_ids=frozenset({old_chat}), max_attempts=5)
        loop_old = TelegramRiskAlertLoop(app_engine, config=cfg_all, send_fn=send_old)
        await loop_old.collect_once()
        await loop_old.dispatch_once()

        async def send_new(chat_id: int, text_v: str) -> None:
            seen_new.append(f"{chat_id}:{text_v[:12]}")

        seen_new: list[str] = []
        new_chat = 745071799
        cfg_new = TelegramRiskAlertConfig(chat_ids=frozenset({new_chat}), max_attempts=5)
        loop_new = TelegramRiskAlertLoop(app_engine, config=cfg_new, send_fn=send_new)
        await loop_new.dispatch_once()
        assert len(seen_new) == 2
        assert all(s.startswith(f"{new_chat}:") for s in seen_new)
        assert seen_old == []
        assert seen_other == []

    async def wrap() -> None:
        with tmpl.clone() as (app_e, _own_e):
            await run(app_e)

    asyncio.run(wrap())
