from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql as pgsql
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from tests.db.test_phase1_persistence import sample_order

from moex_agent.analytics.daily_report import (
    build_daily_paper_report,
    render_daily_report_markdown,
)
from moex_agent.analytics.service import PostgresAnalyticsService
from moex_agent.brokers.tinvest.transport import BrokerProtocolError
from moex_agent.core.audit import verify_audit_chain
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import KillSwitchMode, OrderSide, OrderStatus
from moex_agent.core.messages import FillEvent, OrderEvent, OrderIntent
from moex_agent.core.time import SystemClock
from moex_agent.execution.approvals_db import EngineL2ApprovalConsumer
from moex_agent.execution.ems import EmsController
from moex_agent.execution.ledger_store import PostgresLedgerStore
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.runtime.telegram_l2 import (
    EmsOrderBundle,
    EmsOrderSubmitter,
    L2OrderCard,
    TelegramBotApiClient,
    TelegramL2Config,
    TelegramL2Error,
    TelegramL2Poller,
    TelegramL2Service,
    decode_l2_callback,
    encode_l2_callback,
)
from moex_agent.runtime.telemetry import RuntimeHealthSnapshot, publish_health_snapshot
from moex_agent.runtime.watchdog import PostgresWatchdog, WatchdogConfig, evaluate_watchdog

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
USER_1 = 910001
USER_2 = 910002
CHAT_1 = -100910001
CHAT_2 = -100910002


@pytest.fixture(scope="module")
def pe_databases(admin_db_params: dict[str, object]) -> Iterator[dict[str, str]]:
    def dsn(dbname: str, user: str, password: str) -> str:
        return (
            f"host={admin_db_params['host']} port={admin_db_params['port']} "
            f"user={user} password={password} dbname={dbname} connect_timeout=5"
        )

    suffix = uuid4().hex[:10]
    test_db = f"moex_pe_{suffix}"
    app_role = f"moex_peapp_{suffix}"
    app_password = secrets.token_urlsafe(24)
    admin_user = str(admin_db_params["user"])
    admin_password = str(admin_db_params["password"])
    admin = psycopg.connect(
        dsn(str(admin_db_params["dbname"]), admin_user, admin_password), autocommit=True
    )
    with admin.cursor() as cur:
        cur.execute(
            pgsql.SQL(
                "CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}"
            ).format(pgsql.Identifier(app_role), pgsql.Literal(app_password))
        )
        cur.execute(pgsql.SQL("CREATE DATABASE {}").format(pgsql.Identifier(test_db)))
    admin.close()

    prev_app_user = os.environ.get("APP_DB_USER")
    prev_db_url = os.environ.get("DATABASE_URL")
    os.environ["APP_DB_USER"] = app_role
    owner_url = (
        f"postgresql+psycopg://{admin_user}:{admin_password}@"
        f"{admin_db_params['host']}:{admin_db_params['port']}/{test_db}"
    )
    app_url = (
        f"postgresql+psycopg://{app_role}:{app_password}@"
        f"{admin_db_params['host']}:{admin_db_params['port']}/{test_db}"
    )
    os.environ["DATABASE_URL"] = owner_url
    try:
        cfg = Config(str(ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(ROOT / "migrations"))
        command.upgrade(cfg, "head")
        yield {
            "app_sa_url": app_url,
            "owner_sa_url": owner_url,
        }
    finally:
        if prev_app_user is None:
            os.environ.pop("APP_DB_USER", None)
        else:
            os.environ["APP_DB_USER"] = prev_app_user
        if prev_db_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_db_url
        admin = psycopg.connect(
            dsn(str(admin_db_params["dbname"]), admin_user, admin_password), autocommit=True
        )
        try:
            with admin.cursor() as cur:
                cur.execute(
                    pgsql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        pgsql.Identifier(test_db)
                    )
                )
                cur.execute(pgsql.SQL("DROP ROLE IF EXISTS {}").format(pgsql.Identifier(app_role)))
        finally:
            admin.close()


@pytest.fixture(scope="module")
def app_engine(pe_databases: dict[str, str]) -> Iterator[Engine]:
    engine = create_engine(pe_databases["app_sa_url"])
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def owner_engine(pe_databases: dict[str, str]) -> Iterator[Engine]:
    engine = create_engine(pe_databases["owner_sa_url"])
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def clean_risk_state(owner_engine: Engine) -> Iterator[None]:
    with owner_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE kill_switch_state SET mode='NORMAL', trigger_class='NONE',"
                " trigger_code='TEST_RESET', cooldown_until=NULL, acknowledged_by=NULL,"
                " state_version=state_version+1, updated_at=clock_timestamp() WHERE id=1"
            )
        )
        conn.execute(text("DELETE FROM reconcile_incidents"))
    yield
    with owner_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE kill_switch_state SET mode='NORMAL', trigger_class='NONE',"
                " trigger_code='TEST_RESET', cooldown_until=NULL, acknowledged_by=NULL,"
                " state_version=state_version+1, updated_at=clock_timestamp() WHERE id=1"
            )
        )
        conn.execute(text("DELETE FROM reconcile_incidents"))


class _FakeExec:
    def __init__(self, clock: SystemClock) -> None:
        self.clock = clock
        self.calls: list[OrderIntent] = []

    async def submit_order(self, intent: OrderIntent) -> OrderEvent:
        self.calls.append(intent)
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
            exchange_order_id=f"EX-{uuid4().hex[:10]}",
            order_request_id=str(intent.idempotency_key),
            event_ts=now,
            recv_ts=now,
            mono_ns=self.clock.monotonic_ns(),
            stream_id="fake-exec",
        )

    async def cancel_order(
        self, *, account_id: str, order_uuid: UUID, exchange_order_id: str
    ) -> OrderEvent:
        raise BrokerProtocolError("NOT_NEEDED", "cancel not used")


async def _make_order_bundle(app_engine: Engine):
    clock = SystemClock()
    limits, signal, decision, submission = sample_order(clock=clock)
    wal = PostgresWalStore(app_engine, limits=limits, clock=clock)
    with app_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type)"
                " VALUES (:uid, :t, :cc, 'EQUITY') ON CONFLICT (instrument_uid) DO NOTHING"
            ),
            {"uid": signal.instrument_uid, "t": signal.ticker, "cc": signal.class_code},
        )
        conn.execute(
            text(
                "INSERT INTO instrument_params_history ("
                " instrument_uid, valid_from, valid_to, lot_size, min_price_increment, currency,"
                " short_allowed, source, available_ts"
                ") VALUES (:uid, :vf, NULL, 10, 0.01, 'RUB', FALSE, 'pkg-e-test', :av)"
                " ON CONFLICT DO NOTHING"
            ),
            {
                "uid": signal.instrument_uid,
                "vf": signal.generated_at - timedelta(days=5),
                "av": signal.generated_at - timedelta(days=5),
            },
        )
    await wal.save_signal_and_decision(signal, decision)
    card = L2OrderCard(
        signal_id=signal.signal_id,
        account_id=submission.intent.account_id,
        instrument_uid=signal.instrument_uid,
        ticker=signal.ticker,
        direction=signal.direction,
        qty_lots=submission.intent.qty_lots,
        limit_price=submission.intent.limit_price,
        position_effect=submission.intent.position_effect,
    )
    return clock, limits, signal, decision, submission, wal, card


def _tg_update(
    callback_data: str, *, from_id: int = USER_1, chat_id: int = CHAT_1, cq_id: str | None = None
) -> dict[str, object]:
    return {
        "update_id": 1,
        "callback_query": {
            "id": cq_id or f"cq-{uuid4().hex[:10]}",
            "from": {"id": from_id, "is_bot": False, "first_name": "Tester"},
            "message": {
                "message_id": 555,
                "chat": {"id": chat_id, "type": "supergroup"},
                "text": "L2 card",
            },
            "data": callback_data,
        },
    }


def _l2_config() -> TelegramL2Config:
    return TelegramL2Config(
        allowed_user_ids=frozenset({USER_1, USER_2}),
        allowed_chat_ids=frozenset({CHAT_1, CHAT_2}),
    )


def _verify_audit(engine: Engine) -> int:
    with engine.connect() as conn:
        rows = conn.execute(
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
            for r in rows
        ]
    )
    return len(rows)


def _nonce_row(owner_engine: Engine, nonce: UUID) -> tuple[object, object, object]:
    with owner_engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT used_at, expires_at, consumed_by_intent_id FROM autonomy_approvals WHERE nonce = :n"
            ),
            {"n": nonce},
        ).one()
    return row[0], row[1], row[2]


async def _pc(
    service: TelegramL2Service,
    account_id: str,
    update: Mapping[str, object],
    *,
    expected_order_hash: str | None = None,
    send_fn=None,
):
    return await service.process_callback(
        update,
        account_id=account_id,
        expected_order_hash=expected_order_hash,
        send_fn=send_fn,
    )


def test_telegram_l2_valid_flow_consumes_once_via_real_ems_and_sends_answers(
    app_engine: Engine, owner_engine: Engine
) -> None:
    async def run() -> None:
        clock, _limits, signal, decision, submission, wal, card = await _make_order_bundle(
            app_engine
        )
        intent = submission.intent
        exec_stub = _FakeExec(clock)
        ems = EmsController(
            executor=exec_stub,
            wal_store=wal,
            approval_consumer=EngineL2ApprovalConsumer(app_engine),
            clock=clock,
            l2_identity=(USER_1, CHAT_1),
        )
        bundle = EmsOrderBundle(
            signal=signal, intent=intent, decision=decision, lineage=submission.lineage
        )
        submitter = EmsOrderSubmitter(
            ems, lambda sid, _oh: bundle if sid == signal.signal_id else None
        )
        service = TelegramL2Service(app_engine, _l2_config(), submitter)

        sent_answers = []

        async def send_fn(ans) -> None:
            sent_answers.append(ans)

        issued = await service.issue_and_send(
            card=card,
            user_id=USER_1,
            chat_id=CHAT_1,
            send_card_fn=_noop_card_sender(),
        )
        assert issued.expires_at - issued.created_at == timedelta(seconds=180)
        assert len(issued.callback_data.encode("utf-8")) <= 64
        assert decode_l2_callback(issued.callback_data) == issued.nonce

        upd = _tg_update(issued.callback_data)
        out1, out2 = await asyncio.gather(
            _pc(service, card.account_id, upd, send_fn=send_fn),
            _pc(service, card.account_id, upd, send_fn=send_fn),
        )
        outcomes = sorted([out1.status, out2.status])
        assert outcomes == ["APPROVED_AND_SUBMITTED", "REJECTED"]
        assert len(exec_stub.calls) == 1
        used_at, _, consumed_by = _nonce_row(owner_engine, issued.nonce)
        assert used_at is not None
        assert str(consumed_by) == str(intent.intent_id)
        assert all(a.text and a.edit_text is not None for a in sent_answers)

        # Sequential replay after completion -> rejected APPROVAL_ALREADY_USED, zero extra broker calls.
        out3 = await _pc(service, card.account_id, upd, send_fn=send_fn)
        assert out3.status == "REJECTED" and out3.code == "APPROVAL_ALREADY_USED"
        assert len(exec_stub.calls) == 1

        ev_types = {
            r[0]
            for r in owner_engine.connect()
            .execute(text("SELECT DISTINCT event_type FROM audit_log"))
            .all()
        }
        assert "l2_approval_issued" in ev_types
        assert "l2_order_submitted" in ev_types
        assert "l2_callback_rejected" in ev_types
        assert _verify_audit(owner_engine) > 0

    asyncio.run(run())


def _noop_card_sender():
    async def send(chat_id: int, text_body: str, markup) -> None:
        assert chat_id != 0
        assert "ВНИМАНИЕ" in text_body

    return send


def test_telegram_l2_whitelist_user_chat_hash_and_expiry_rejections(
    app_engine: Engine, owner_engine: Engine
) -> None:
    async def run() -> None:
        calls: list[object] = []

        async def fake_submitter(req):
            calls.append(req)
            from moex_agent.runtime.telegram_l2 import L2SubmissionResult

            return L2SubmissionResult(accepted_for_submission=True, outcome_code="EXECUTED_PATH")

        service = TelegramL2Service(app_engine, _l2_config(), fake_submitter)
        _c, _l, signal, _d, _submission, _w, card = await _make_order_bundle(app_engine)

        async def no_send(ans) -> None:
            assert ans.text

        # User in whitelist (USER_2) pressing USER_1's card -> TG_USER_MISMATCH, nonce NOT burned.
        i1 = await service.issue_approval(card=card, user_id=USER_1, chat_id=CHAT_1)
        o_wrong_user = await _pc(
            service,
            card.account_id,
            _tg_update(i1.callback_data, from_id=USER_2, chat_id=CHAT_1),
            send_fn=no_send,
        )
        assert o_wrong_user.status == "REJECTED" and o_wrong_user.code == "TG_USER_MISMATCH"
        # Non-whitelist user -> TG_USER_NOT_WHITELISTED.
        o_non_wl = await _pc(
            service,
            card.account_id,
            _tg_update(i1.callback_data, from_id=777777, chat_id=CHAT_1),
            send_fn=no_send,
        )
        assert o_non_wl.code == "TG_USER_NOT_WHITELISTED"
        # Whitelisted other chat -> TG_CHAT_MISMATCH.
        o_wrong_chat = await _pc(
            service,
            card.account_id,
            _tg_update(i1.callback_data, from_id=USER_1, chat_id=CHAT_2),
            send_fn=no_send,
        )
        assert o_wrong_chat.code == "TG_CHAT_MISMATCH"
        # Non-whitelist chat -> TG_CHAT_NOT_WHITELISTED.
        o_non_wl_chat = await _pc(
            service,
            card.account_id,
            _tg_update(i1.callback_data, from_id=USER_1, chat_id=-99999),
            send_fn=no_send,
        )
        assert o_non_wl_chat.code == "TG_CHAT_NOT_WHITELISTED"
        # Wrong expected order_hash -> APPROVAL_HASH_MISMATCH.
        o_hash = await _pc(
            service,
            card.account_id,
            _tg_update(i1.callback_data, from_id=USER_1, chat_id=CHAT_1),
            expected_order_hash="0" * 64,
            send_fn=no_send,
        )
        assert o_hash.code == "APPROVAL_HASH_MISMATCH"
        assert len(calls) == 0
        assert _nonce_row(owner_engine, i1.nonce)[0] is None

        # Expired nonce (created 30 s ago, expired 5 s ago, TTL 25 s <= 60 s) -> APPROVAL_EXPIRED.
        exp_nonce = uuid4()
        oh = card.approval_hash()
        with app_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO autonomy_approvals ("
                    " nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at"
                    ") VALUES (:n, :u, :c, :oh, :s,"
                    " statement_timestamp() - interval '30 seconds',"
                    " statement_timestamp() - interval '5 seconds')"
                ),
                {"n": exp_nonce, "u": USER_1, "c": CHAT_1, "oh": oh, "s": signal.signal_id},
            )
        o_exp = await _pc(
            service,
            card.account_id,
            _tg_update(encode_l2_callback(exp_nonce), from_id=USER_1, chat_id=CHAT_1),
            send_fn=no_send,
        )
        assert o_exp.status == "REJECTED" and o_exp.code == "APPROVAL_EXPIRED"
        assert len(calls) == 0

        # Card whose limit_price disagrees with stored approved decision -> hash mismatch vs DB truth.
        bad_card = card.model_copy(update={"limit_price": card.limit_price + Decimal("1")})
        i_bad = await service.issue_approval(card=bad_card, user_id=USER_1, chat_id=CHAT_1)
        o_db_hash = await _pc(
            service,
            card.account_id,
            _tg_update(i_bad.callback_data, from_id=USER_1, chat_id=CHAT_1),
            send_fn=no_send,
        )
        assert o_db_hash.code == "APPROVAL_HASH_MISMATCH"
        assert len(calls) == 0

        # Non-callback update ignored without side effects; garbage callback rejected cleanly.
        o_ign = await _pc(service, card.account_id, {"update_id": 5, "message": {"text": "hi"}})
        assert o_ign.status == "IGNORED"
        o_garbage = await _pc(service, card.account_id, _tg_update("l2:nothex"), send_fn=no_send)
        assert o_garbage.code == "L2_CALLBACK_DATA_INVALID"
        o_unknown = await _pc(
            service, card.account_id, _tg_update(encode_l2_callback(uuid4())), send_fn=no_send
        )
        assert o_unknown.code == "L2_NONCE_UNKNOWN"
        assert _verify_audit(owner_engine) > 0

    asyncio.run(run())


def test_telegram_l2_kill_switch_and_unresolved_reconcile_block_and_burn_nonce(
    app_engine: Engine, owner_engine: Engine
) -> None:
    async def run() -> None:
        calls: list[object] = []

        async def fake_submitter(req):
            calls.append(req)
            from moex_agent.runtime.telegram_l2 import L2SubmissionResult

            return L2SubmissionResult(accepted_for_submission=True, outcome_code="EXECUTED_PATH")

        service = TelegramL2Service(app_engine, _l2_config(), fake_submitter)
        _c, _l, _s, _d, _sub, _w, card = await _make_order_bundle(app_engine)

        # Kill-switch HALT_NEW between issue and callback -> CONSUMED_BUT_RISK_BLOCKED, nonce burned.
        i1 = await service.issue_approval(card=card, user_id=USER_1, chat_id=CHAT_1)
        with owner_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE kill_switch_state SET mode='HALT_NEW', trigger_class='TECHNICAL',"
                    " trigger_code='TECH_STREAM_STALE', cooldown_until=clock_timestamp() + interval '15 minutes',"
                    " state_version=state_version+1 WHERE id=1"
                )
            )
        out_ks = await _pc(service, card.account_id, _tg_update(i1.callback_data))
        assert out_ks.status == "CONSUMED_BUT_RISK_BLOCKED"
        assert out_ks.code == "KILL_SWITCH_NOT_NORMAL"
        assert _nonce_row(owner_engine, i1.nonce)[0] is not None
        assert len(calls) == 0

        # After manual reset to NORMAL, burned nonce still cannot fire.
        with owner_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE kill_switch_state SET mode='NORMAL', trigger_class='NONE',"
                    " trigger_code='TEST_RESET', cooldown_until=NULL, state_version=state_version+1 WHERE id=1"
                )
            )
        out_again = await _pc(service, card.account_id, _tg_update(i1.callback_data))
        assert out_again.status == "REJECTED" and out_again.code == "APPROVAL_ALREADY_USED"
        assert len(calls) == 0

        # Unresolved reconcile incident on account -> CONSUMED_BUT_RISK_BLOCKED (RECONCILE_UNRESOLVED).
        i2 = await service.issue_approval(card=card, user_id=USER_1, chat_id=CHAT_1)
        with owner_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO reconcile_incidents ("
                    " incident_id, account_id, kind, severity, expected, observed, status,"
                    " detected_at, trace_id"
                    ") VALUES (:id, :a, 'EXTERNAL_TRADE', 'CRITICAL', '{}'::jsonb, '{}'::jsonb,"
                    " 'OPEN', clock_timestamp(), 'pe-rec-test')"
                ),
                {"id": uuid4(), "a": card.account_id},
            )
        out_rec = await _pc(service, card.account_id, _tg_update(i2.callback_data))
        assert out_rec.status == "CONSUMED_BUT_RISK_BLOCKED"
        assert out_rec.code == "RECONCILE_UNRESOLVED"
        assert _nonce_row(owner_engine, i2.nonce)[0] is not None
        assert len(calls) == 0

        types = {
            r[0]
            for r in owner_engine.connect()
            .execute(text("SELECT DISTINCT event_type FROM audit_log"))
            .all()
        }
        assert "l2_consumed_but_risk_blocked" in types
        assert _verify_audit(owner_engine) > 0

    asyncio.run(run())


def test_telegram_issue_and_send_revokes_nonce_on_delivery_failure_and_nonces_db_ttl(
    app_engine: Engine, owner_engine: Engine
) -> None:
    async def run() -> None:
        async def unused_submitter(req):
            raise AssertionError("submitter must not be called")

        service = TelegramL2Service(app_engine, _l2_config(), unused_submitter)
        _c, _l, _signal, _d, _sub, _w, card = await _make_order_bundle(app_engine)

        with pytest.raises(TelegramL2Error) as err_uid:
            await service.issue_approval(card=card, user_id=777001, chat_id=CHAT_1)
        assert err_uid.value.code == "TG_USER_NOT_WHITELISTED"
        with pytest.raises(TelegramL2Error) as err_cid:
            await service.issue_approval(card=card, user_id=USER_1, chat_id=-123)
        assert err_cid.value.code == "TG_CHAT_NOT_WHITELISTED"
        with pytest.raises(TelegramL2Error) as err_ttl:
            await service.issue_approval(card=card, user_id=USER_1, chat_id=CHAT_1, ttl_seconds=181)
        assert err_ttl.value.code == "APPROVAL_TTL_INVALID"

        async def failing_card_sender(chat_id: int, text_body: str, markup) -> None:
            raise RuntimeError("simulated telegram outage")

        with pytest.raises(TelegramL2Error) as err_send:
            await service.issue_and_send(
                card=card,
                user_id=USER_1,
                chat_id=CHAT_1,
                send_card_fn=failing_card_sender,
            )
        assert err_send.value.code == "TELEGRAM_CARD_SEND_FAILED"
        with owner_engine.connect() as conn:
            revoked_cnt = int(
                conn.execute(
                    text(
                        "SELECT COUNT(*)::bigint FROM audit_log"
                        " WHERE event_type = 'l2_approval_revoked_send_failed'"
                    )
                ).scalar_one()
            )
        assert revoked_cnt >= 1
        assert _verify_audit(owner_engine) > 0

    asyncio.run(run())


def test_telegram_bot_api_client_tls_token_required_masking_and_poller() -> None:
    with pytest.raises(TelegramL2Error) as err:
        TelegramBotApiClient(_l2_config())
    assert err.value.code == "TELEGRAM_BOT_TOKEN_REQUIRED"

    token = "123456789:AAFakeSecretTokenForMaskTest_987654321"
    cfg = TelegramL2Config(
        allowed_user_ids=frozenset({USER_1}),
        allowed_chat_ids=frozenset({CHAT_1}),
        bot_token=SecretStr(token),
    )

    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_urls.append(url)
        body = json.loads(request.content.decode("utf-8"))
        if url.endswith("/answerCallbackQuery"):
            return httpx.Response(200, json={"ok": True, "result": True})
        if url.endswith("/editMessageText"):
            assert body["reply_markup"] == {"inline_keyboard": []}
            return httpx.Response(200, json={"ok": True, "result": {}})
        if url.endswith("/sendMessage"):
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        if url.endswith("/getUpdates"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {"update_id": 40, "callback_query": {"id": "c1"}},
                        {"update_id": 41},
                    ],
                },
            )
        if url.endswith("/bad"):
            return httpx.Response(500, json={"ok": False, "description": f"bad token {token}"})
        return httpx.Response(401, json={"ok": False, "description": f"Unauthorized {token}"})

    async def run() -> None:
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client = TelegramBotApiClient(cfg, client=http_client)
        assert token not in repr(client)
        from moex_agent.runtime.telegram_l2 import TelegramCallbackAnswer

        await client.answer_callback(
            TelegramCallbackAnswer(
                callback_query_id="cq1",
                text="ok",
                show_alert=False,
                chat_id=CHAT_1,
                message_id=10,
                edit_text="done",
            )
        )
        await client.send_card(CHAT_1, "card", {"inline_keyboard": []})
        upds = await client.get_updates(offset=40, timeout_s=5)
        assert len(upds) == 2
        assert any(u.endswith("/bot" + token + "/getUpdates") for u in seen_urls)

        failing_handler = lambda request: httpx.Response(  # noqa: E731
            401, json={"ok": False, "description": f"Unauthorized {token}"}
        )
        bad_client = TelegramBotApiClient(
            cfg, client=httpx.AsyncClient(transport=httpx.MockTransport(failing_handler))
        )
        with pytest.raises(TelegramL2Error) as err_call:
            await bad_client.get_updates()
        assert token not in str(err_call.value)
        assert "***" in str(err_call.value)

        # Poller processes callback_query items, forwards account_id, advances offset.
        processed: list[int] = []
        seen_accounts: list[str | None] = []

        class _StubService:
            async def process_callback(self, upd, *, account_id=None, send_fn=None) -> None:
                processed.append(int(upd["update_id"]))
                seen_accounts.append(account_id)

        poller = TelegramL2Poller(client, _StubService(), account_id="ACC-POL")  # type: ignore[arg-type]
        next_off = await poller.run_once(offset=40, poll_timeout_s=1)
        assert next_off == 42
        assert processed == [40, 41]
        assert seen_accounts == ["ACC-POL", "ACC-POL"]
        await client.aclose()
        await http_client.aclose()

    asyncio.run(run())


def test_watchdog_pure_decision_boundaries() -> None:
    cfg = WatchdogConfig(threshold_seconds=Decimal("30"))
    assert (
        evaluate_watchdog(
            main_session_active=True,
            heartbeat_age_seconds=Decimal("30"),
            current_mode=KillSwitchMode.NORMAL,
            config=cfg,
        ).should_trigger
        is False
    )
    stale = evaluate_watchdog(
        main_session_active=True,
        heartbeat_age_seconds=Decimal("30.001"),
        current_mode=KillSwitchMode.NORMAL,
        config=cfg,
    )
    assert stale.should_trigger and stale.reason_code == "WATCHDOG_HEARTBEAT_STALE"
    assert (
        evaluate_watchdog(
            main_session_active=False,
            heartbeat_age_seconds=Decimal("9999"),
            current_mode=KillSwitchMode.NORMAL,
            config=cfg,
        ).should_trigger
        is False
    )
    assert (
        evaluate_watchdog(
            main_session_active=True,
            heartbeat_age_seconds=Decimal("9999"),
            current_mode=KillSwitchMode.HALT_NEW,
            config=cfg,
        ).reason_code
        == "WATCHDOG_ALREADY_NON_NORMAL"
    )
    assert (
        evaluate_watchdog(
            main_session_active=True,
            heartbeat_age_seconds=None,
            current_mode=KillSwitchMode.NORMAL,
            config=cfg,
            service_started_age_seconds=Decimal("10"),
        ).reason_code
        == "WATCHDOG_BOOT_GRACE"
    )
    assert evaluate_watchdog(
        main_session_active=True,
        heartbeat_age_seconds=None,
        current_mode=KillSwitchMode.NORMAL,
        config=cfg,
        service_started_age_seconds=Decimal("31"),
    ).should_trigger
    assert (
        evaluate_watchdog(
            main_session_active=True,
            heartbeat_age_seconds=Decimal("-60"),
            current_mode=KillSwitchMode.NORMAL,
            config=cfg,
        ).reason_code
        == "WATCHDOG_HEARTBEAT_FUTURE_TIMESTAMP"
    )

    with pytest.raises(ValueError):
        WatchdogConfig(threshold_seconds=Decimal("10"), tech_cooldown_minutes=5)
    with pytest.raises(ValueError):
        WatchdogConfig(threshold_seconds=Decimal("10"), trigger_code="RISK_DD_KILL")


def test_watchdog_db_stale_triggers_halt_new_alert_and_idempotency(
    app_engine: Engine, owner_engine: Engine
) -> None:
    from moex_agent.core.audit_store import append_audit_sqlalchemy

    def write_hb(et: str, at: datetime) -> None:
        with app_engine.begin() as conn:
            conn.execute(text("SET LOCAL synchronous_commit = on"))
            append_audit_sqlalchemy(
                conn,
                event_type=et,
                actor="pkg-e-wd-test",
                trace_id=f"wdhb-{uuid4().hex[:24]}",
                payload={"test_hb": True},
                occurred_at=at,
            )

    async def run() -> None:
        now = datetime.now(UTC)
        et_fresh = f"test_wd_fresh_{uuid4().hex[:8]}"
        write_hb(et_fresh, now)
        wd_fresh = PostgresWatchdog(
            app_engine,
            WatchdogConfig(threshold_seconds=Decimal("60"), heartbeat_event_type=et_fresh),
        )
        r_fresh = await wd_fresh.run_once(main_session_active=True)
        assert r_fresh.triggered is False and r_fresh.reason_code == "WATCHDOG_HEARTBEAT_FRESH"
        assert r_fresh.kill_switch_mode_after == "NORMAL"

        # Missing heartbeat on an empty event_type stream -> HALT_NEW (fail-closed in MAIN).
        et_missing = f"test_wd_missing_{uuid4().hex[:8]}"
        wd_missing = PostgresWatchdog(
            app_engine,
            WatchdogConfig(threshold_seconds=Decimal("30"), heartbeat_event_type=et_missing),
        )
        r_miss = await wd_missing.run_once(main_session_active=True)
        assert r_miss.triggered is True and r_miss.reason_code == "WATCHDOG_HEARTBEAT_MISSING"
        with owner_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE kill_switch_state SET mode='NORMAL', trigger_class='NONE',"
                    " trigger_code='TEST_RESET', cooldown_until=NULL, state_version=state_version+1 WHERE id=1"
                )
            )

        # Stale heartbeat (120 s old as the ONLY row for this event_type) triggers HALT_NEW on app role.
        et_stale = f"test_wd_stale_{uuid4().hex[:8]}"
        write_hb(et_stale, now - timedelta(seconds=120))
        alerts: list[str] = []
        wd_stale_cfg = WatchdogConfig(
            threshold_seconds=Decimal("30"), heartbeat_event_type=et_stale
        )
        wd_stale = PostgresWatchdog(app_engine, wd_stale_cfg, alert_fn=alerts.append)
        r1 = await wd_stale.run_once(main_session_active=True)
        assert r1.triggered is True
        assert r1.reason_code == "WATCHDOG_HEARTBEAT_STALE"
        assert r1.kill_switch_mode_after == "HALT_NEW"
        assert r1.alert_delivered is True and len(alerts) == 1

        with owner_engine.connect() as conn:
            ks = conn.execute(
                text(
                    "SELECT mode, trigger_class, cooldown_until, state_version FROM kill_switch_state WHERE id = 1"
                )
            ).one()
            ev_cnt = int(
                conn.execute(
                    text(
                        "SELECT COUNT(*)::bigint FROM kill_switch_events"
                        " WHERE reason_code = 'TECH_STREAM_STALE'"
                    )
                ).scalar_one()
            )
        assert ks[0] == "HALT_NEW" and ks[1] == "TECHNICAL" and ks[2] is not None
        ev_cnt_before = ev_cnt

        r2 = await wd_stale.run_once(main_session_active=True)
        assert r2.triggered is False and r2.reason_code == "WATCHDOG_ALREADY_NON_NORMAL"
        with owner_engine.connect() as conn:
            ks2 = conn.execute(
                text("SELECT state_version FROM kill_switch_state WHERE id = 1")
            ).one()
            ev_cnt_after = int(
                conn.execute(
                    text(
                        "SELECT COUNT(*)::bigint FROM kill_switch_events"
                        " WHERE reason_code = 'TECH_STREAM_STALE'"
                    )
                ).scalar_one()
            )
        assert int(ks2[0]) == int(ks[3])
        assert ev_cnt_after == ev_cnt_before

        # Alert failure does NOT roll back HALT_NEW (reuses stale stream et_stale).
        with owner_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE kill_switch_state SET mode='NORMAL', trigger_class='NONE',"
                    " trigger_code='TEST_RESET', cooldown_until=NULL, state_version=state_version+1 WHERE id=1"
                )
            )

        def broken_alert(msg: str) -> None:
            raise RuntimeError("alert channel down")

        wd_bad_alert = PostgresWatchdog(app_engine, wd_stale_cfg, alert_fn=broken_alert)
        r3 = await wd_bad_alert.run_once(main_session_active=True)
        assert r3.triggered is True and r3.alert_delivered is False
        assert r3.alert_error == "RuntimeError"
        with owner_engine.connect() as conn:
            mode_now = conn.execute(
                text("SELECT mode FROM kill_switch_state WHERE id = 1")
            ).scalar_one()
        assert mode_now == "HALT_NEW"

        # Outside main session does not trigger even on stale heartbeat.
        with owner_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE kill_switch_state SET mode='NORMAL', trigger_class='NONE',"
                    " trigger_code='TEST_RESET', cooldown_until=NULL, state_version=state_version+1 WHERE id=1"
                )
            )
        r4 = await wd_bad_alert.run_once(main_session_active=False)
        assert r4.triggered is False and r4.reason_code == "WATCHDOG_OUTSIDE_MAIN_SESSION"

        # Session active resolution from DB session_intervals (PIT available_ts <= now).
        now_utc = datetime.now(UTC)
        with owner_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO session_intervals ("
                    " exchange, boardid, calendar_date, trade_session_date, interval_type,"
                    " session_profile, start_ts, end_ts, source, available_ts"
                    ") VALUES ('MOEX', 'TQBR', :d, :d, 'MAIN', 'main', :st, :en, 'pkg-e-test', :av)"
                    " ON CONFLICT DO NOTHING"
                ),
                {
                    "d": now_utc.date(),
                    "st": now_utc - timedelta(hours=1),
                    "en": now_utc + timedelta(hours=1),
                    "av": now_utc - timedelta(hours=2),
                },
            )
        try:
            r5 = await wd_stale.run_once(main_session_active=None)
            assert r5.main_session_active is True and r5.triggered is True
        finally:
            with owner_engine.begin() as conn:
                conn.execute(
                    text(
                        "DELETE FROM session_intervals"
                        " WHERE exchange = 'MOEX' AND source = 'pkg-e-test'"
                    )
                )
        assert _verify_audit(owner_engine) > 0

    asyncio.run(run())


def _insert_cash_entry(
    engine: Engine,
    *,
    account_id: str,
    entry_type: str,
    amount: Decimal,
    at: datetime,
    settlement: date,
) -> None:
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL synchronous_commit = on"))
        conn.execute(
            text(
                "INSERT INTO cash_ledger ("
                " entry_id, account_id, entry_type, amount_rub, currency, settlement_date,"
                " effective_ts, ref_fill_id, note, trace_id"
                ") VALUES (:eid, :a, :t, :amt, 'RUB', :sd, :ets, NULL, 'pkg-e-report-test', :tr)"
            ),
            {
                "eid": uuid4(),
                "a": account_id,
                "t": entry_type,
                "amt": amount,
                "sd": settlement,
                "ets": at,
                "tr": f"pe-cash-{uuid4().hex[:12]}",
            },
        )


def test_daily_report_db_fields_halt_minutes_unauthorized_and_cli(
    app_engine: Engine, owner_engine: Engine, pe_databases: dict[str, str], tmp_path: Path
) -> None:
    rep_day = date(2026, 11, 20)
    d_start = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)
    rep_acc = f"ACC-REP-{uuid4().hex[:8]}"

    async def seed() -> None:
        clock, _limits, signal, decision, _submission, wal, _card = await _make_order_bundle(
            app_engine
        )
        # Force signal/positions account to rep_acc via new submission bundle on same decision.
        from moex_agent.core.enums import AssetType
        from moex_agent.risk.kernel import build_order_intent_submission

        sub2 = build_order_intent_submission(
            signal, decision, account_id=rep_acc, asset_type=AssetType.EQUITY, position_lots=0
        )
        intent = sub2.intent
        await wal.commit_intent(intent, decision, sub2.lineage)
        for idx, (src_st, dst_st) in enumerate(
            [(OrderStatus.WAL_WRITTEN, OrderStatus.SENT), (OrderStatus.SENT, OrderStatus.ACKED)]
        ):
            ts_ev = d_start + timedelta(hours=9, minutes=50 + idx)
            await wal.record_event(
                OrderEvent(
                    event_id=uuid4(),
                    trace_id=intent.trace_id,
                    order_uuid=deterministic_uuid("paper", f"order:{intent.intent_id}"),
                    intent_id=intent.intent_id,
                    idempotency_key=intent.idempotency_key,
                    from_status=src_st,
                    to_status=dst_st,
                    account_id=rep_acc,
                    event_ts=ts_ev,
                    recv_ts=ts_ev,
                    mono_ns=clock.monotonic_ns(),
                    stream_id="pkg-e-rep",
                )
            )
        # Fill inside report day -> real principal/commission in cash_ledger and position_ledger.
        trade_ts = d_start + timedelta(hours=10)
        with app_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO instrument_params_history ("
                    " instrument_uid, valid_from, valid_to, lot_size, min_price_increment, currency,"
                    " short_allowed, source, available_ts"
                    ") SELECT h.instrument_uid, TIMESTAMPTZ '2026-11-01 00:00:00+00', h.valid_from,"
                    " 10, 0.01, 'RUB', FALSE, 'pkg-e-pit', TIMESTAMPTZ '2026-11-01 00:00:00+00'"
                    " FROM instrument_params_history h"
                    " WHERE h.instrument_uid = :uid AND h.valid_to IS NULL"
                    " ON CONFLICT DO NOTHING"
                ),
                {"uid": intent.instrument_uid},
            )
        ledger = PostgresLedgerStore(app_engine)
        fill = FillEvent(
            account_id=rep_acc,
            trade_id=f"TR-{uuid4().hex[:10]}",
            order_uuid=deterministic_uuid("paper", f"order:{intent.intent_id}"),
            instrument_uid=intent.instrument_uid,
            side=OrderSide.BUY,
            qty_lots=1,
            price=Decimal("105"),
            commission_rub=Decimal("15.50"),
            currency="RUB",
            trade_ts=trade_ts,
            settlement_date=rep_day + timedelta(days=1),
            event_ts=trade_ts,
            recv_ts=trade_ts,
            mono_ns=clock.monotonic_ns(),
            stream_id="pkg-e-rep",
            trace_id=deterministic_uuid("oms", f"fill:{intent.intent_id}").hex,
        )
        res = await ledger.record_fill(fill, lot_size=10)
        assert res.duplicate is False

        _insert_cash_entry(
            app_engine,
            account_id=rep_acc,
            entry_type="CASH_DEPOSIT",
            amount=Decimal("100000"),
            at=d_start + timedelta(hours=8),
            settlement=rep_day,
        )
        _insert_cash_entry(
            app_engine,
            account_id=rep_acc,
            entry_type="CASH_WITHDRAWAL",
            amount=Decimal("-15000"),
            at=d_start + timedelta(hours=11),
            settlement=rep_day,
        )
        _insert_cash_entry(
            app_engine,
            account_id=rep_acc,
            entry_type="DIVIDEND",
            amount=Decimal("1200.75"),
            at=d_start + timedelta(hours=12),
            settlement=rep_day,
        )
        _insert_cash_entry(
            app_engine,
            account_id=rep_acc,
            entry_type="TAX",
            amount=Decimal("-200.50"),
            at=d_start + timedelta(hours=13),
            settlement=rep_day,
        )

        # Kill-switch events around midnight & inside day (UTC day [00:00, next 00:00)):
        ks_seed = [
            (datetime(2026, 11, 19, 23, 30, tzinfo=UTC), "HALT_NEW", "NORMAL", "TECHNICAL"),
            (datetime(2026, 11, 20, 0, 30, tzinfo=UTC), "NORMAL", "HALT_NEW", "NONE"),
            (datetime(2026, 11, 20, 12, 0, tzinfo=UTC), "HALT_NEW", "NORMAL", "TECHNICAL"),
            (datetime(2026, 11, 20, 12, 15, tzinfo=UTC), "CANCEL_ONLY", "HALT_NEW", "LOSS_OR_DD"),
            (datetime(2026, 11, 20, 13, 15, tzinfo=UTC), "NORMAL", "CANCEL_ONLY", "NONE"),
            (datetime(2026, 11, 21, 0, 0, tzinfo=UTC), "HALT_NEW", "NORMAL", "TECHNICAL"),
        ]
        with owner_engine.begin() as conn:
            for ts, mode, prev_mode, tclass in ks_seed:
                conn.execute(
                    text(
                        "INSERT INTO kill_switch_events ("
                        " kill_event_id, mode, previous_mode, reason_code, trigger_class,"
                        " triggered_at, trace_id"
                        ") VALUES (:id, :m, :pm, :rc, :tc, :ts, :tr)"
                    ),
                    {
                        "id": uuid4(),
                        "m": mode,
                        "pm": prev_mode,
                        "rc": "PKG_E_SEED",
                        "tc": tclass,
                        "ts": ts,
                        "tr": f"pe-ks-{uuid4().hex[:10]}",
                    },
                )

        await publish_health_snapshot(
            app_engine,
            RuntimeHealthSnapshot(
                orderbook_consistent=True,
                monotonic_quote_age_ms=Decimal("15"),
                recovery_coordinator_state="READY",
                order_path_latency_ms_p50=Decimal("4.5"),
                order_path_latency_ms_p95=Decimal("8.25"),
                order_path_latency_ms_p99=Decimal("11.75"),
                duplicate_orders_total=7,
                unauthorized_orders_total=0,
                source_service="pkg-e-rep",
            ),
            occurred_at=datetime.now(UTC),
        )

        # Prove DB trigger itself blocks any order_intent without approved risk decision.
        _c2, _l2, sig_bad, dec_bad, sub_bad, wal_bad, _card_bad = await _make_order_bundle(
            app_engine
        )
        dec_rej = dec_bad.model_copy(
            update={
                "decision_id": uuid4(),
                "approved": False,
                "qty_lots": 0,
                "limit_price": None,
                "rule_codes": ["RISK_REJECT_TEST"],
            }
        )
        await wal_bad.save_signal_and_decision(sig_bad, dec_rej)
        with pytest.raises(IntegrityError), app_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO order_intents ("
                    " intent_id, root_intent_id, retry_seq, idempotency_key, signal_id,"
                    " risk_decision_id, limits_sha256, account_id, instrument_uid, side,"
                    " position_effect, qty_lots, limit_price, created_at, expires_at, trace_id"
                    ") VALUES (:iid, :iid, 0, :idem, :sid, :rdid, :lsha, :acc, :uid, 'BUY',"
                    " 'OPEN', 1, 100, :cat, :eat, :tr)"
                ),
                {
                    "iid": uuid4(),
                    "idem": uuid4(),
                    "sid": sig_bad.signal_id,
                    "rdid": dec_rej.decision_id,
                    "lsha": dec_rej.limits_sha256,
                    "acc": rep_acc,
                    "uid": sig_bad.instrument_uid,
                    "cat": sub_bad.intent.created_at,
                    "eat": sub_bad.intent.expires_at,
                    "tr": f"pe-bad-{uuid4().hex[:10]}",
                },
            )

    asyncio.run(seed())

    service = PostgresAnalyticsService(app_engine)
    report = asyncio.run(
        build_daily_paper_report(
            service,
            account_id=rep_acc,
            report_date=rep_day,
            timezone_name="UTC",
        )
    )
    assert report["risk"]["risk_halt_minutes"] == "105.000000"
    assert len(report["risk"]["risk_halt_intervals_utc"]) == 2
    assert report["risk"]["kill_switch_events_in_day_count"] == 4
    assert report["unauthorized_orders_total"] == 0
    flows = report["day_cash_flows_rub"]
    assert Decimal(flows["external_deposits_rub"]) == Decimal("100000")
    assert Decimal(flows["external_withdrawals_signed_rub"]) == Decimal("-15000")
    assert Decimal(flows["external_net_flow_rub"]) == Decimal("85000")
    assert Decimal(flows["dividends_net_received_rub"]) == Decimal("1200.75")
    assert Decimal(flows["tax_posted_paid_positive_rub"]) == Decimal("200.50")
    assert Decimal(flows["commission_paid_positive_rub"]) == Decimal("15.50")
    assert Decimal(flows["turnover_principal_abs_rub"]) == Decimal("1050")
    assert report["day_execution"]["fills_count"] == 1
    assert report["telemetry"]["telemetry_present"] is True
    assert report["telemetry"]["order_path_latency_ms_p50"] == "4.5"
    assert report["telemetry"]["duplicate_orders_total_from_telemetry"] == 7

    md = render_daily_report_markdown(report)
    assert "105.000000" in md and "unauthorized_orders_total" in md
    assert "None" not in md and "undefined" not in md

    # Real CLI scripts (run against tmp_path only for outputs).
    env = {
        **os.environ,
        "DATABASE_URL": pe_databases["owner_sa_url"],
        "PYTHONIOENCODING": "utf-8",
    }
    out_dir = tmp_path / "reports_out"
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "generate_paper_report.py"),
            "--account-id",
            rep_acc,
            "--date",
            "2026-11-20",
            "--timezone",
            "UTC",
            "--out-dir",
            str(out_dir),
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    json_files = list(out_dir.glob("2026-11-20_*.json"))
    md_files = list(out_dir.glob("2026-11-20_*.md"))
    assert len(json_files) == 1 and len(md_files) == 1
    loaded = json.loads(json_files[0].read_text(encoding="utf-8"))
    assert loaded["risk"]["risk_halt_minutes"] == "105.000000"
    assert not list(ROOT.glob("2026-11-20_*.json"))

    # Watchdog CLI --once in outside-main mode (non-triggering) and then real HALT_NEW pass + reset.
    proc_wd_obs = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "run_watchdog.py"),
            "--once",
            "--outside-main-session",
        ],
        cwd=str(tmp_path),
        env={**env, "DATABASE_URL": pe_databases["app_sa_url"]},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_wd_obs.returncode == 0, proc_wd_obs.stderr
    last_line = proc_wd_obs.stdout.strip().splitlines()[-1]
    assert json.loads(last_line)["triggered"] is False

    try:
        proc_wd_fire = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "run_watchdog.py"),
                "--once",
                "--main-session-active",
                "--threshold-seconds",
                "0.0001",
            ],
            cwd=str(tmp_path),
            env={**env, "DATABASE_URL": pe_databases["app_sa_url"]},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc_wd_fire.returncode == 0, proc_wd_fire.stderr
        wd_json = json.loads(proc_wd_fire.stdout.strip().splitlines()[-1])
        assert wd_json["triggered"] is True and wd_json["kill_switch_mode_after"] == "HALT_NEW"
        with owner_engine.connect() as conn:
            assert (
                conn.execute(text("SELECT mode FROM kill_switch_state WHERE id = 1")).scalar_one()
                == "HALT_NEW"
            )
    finally:
        with owner_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE kill_switch_state SET mode='NORMAL', trigger_class='NONE',"
                    " trigger_code='TEST_RESET', cooldown_until=NULL, state_version=state_version+1 WHERE id=1"
                )
            )
    assert _verify_audit(owner_engine) > 0
