from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from scripts.run_phase1_validation import compute_robustness_diagnostics
from scripts.run_strategy_daemon import main as daemon_main
from scripts.run_telegram_l2_bot import main as tg_bot_main
from scripts.run_watchdog import main as watchdog_main

from moex_agent.core.enums import AutonomyLevel, KillSwitchMode, PositionEffect
from moex_agent.core.messages import RiskDecision
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.risk.limits import compute_limits_sha256, default_risk_limits
from moex_agent.runtime.outbox import OutboxMessage
from moex_agent.runtime.paper_daemon import (
    PaperDaemon,
    build_l2_outbox_card_handler,
)
from moex_agent.runtime.telegram_l2 import (
    TelegramBotApiClient,
    TelegramL2Config,
    TelegramL2Error,
    TelegramL2Poller,
    TelegramL2Service,
    build_discovery_payload,
    extract_telegram_chat_identities,
    read_env_or_dotenv,
)
from moex_agent.strategies.features import newey_west_variance_factor

TOKEN = "1234567890:AAUnitTestSecretTokenNeverReal"


def test_read_env_or_dotenv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "# comment\nFOO_BAR='quoted value'\nOTHER=\"double val\"\nEMPTY=\nBAD_LINE\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("FOO_BAR", raising=False)
    assert read_env_or_dotenv("FOO_BAR", dotenv_path=dotenv) == "quoted value"
    assert read_env_or_dotenv("OTHER", dotenv_path=dotenv) == "double val"
    assert read_env_or_dotenv("MISSING_KEY", dotenv_path=dotenv) == ""
    assert read_env_or_dotenv("FOO_BAR", dotenv_path=tmp_path / "absent.env") == ""
    monkeypatch.setenv("FOO_BAR", "from-env")
    assert read_env_or_dotenv("FOO_BAR", dotenv_path=dotenv) == "from-env"
    monkeypatch.delenv("OTHER", raising=False)
    assert read_env_or_dotenv("OTHER") == ""


def test_extract_identities_and_discovery_payload_never_leak_text() -> None:
    secret_message = f"my token is {TOKEN} do not print"
    updates: list[dict[str, Any]] = [
        {
            "update_id": 1,
            "message": {
                "text": "/start",
                "chat": {"id": 101, "type": "private"},
                "from": {
                    "id": 101,
                    "is_bot": False,
                    "username": "alice",
                    "first_name": "Alice",
                },
            },
        },
        {
            "update_id": 2,
            "message": {
                "text": secret_message,
                "chat": {"id": 101, "type": "private"},
                "from": {
                    "id": 101,
                    "is_bot": False,
                    "username": "alice",
                    "first_name": "Alice",
                },
            },
        },
        {
            "update_id": 3,
            "message": {
                "text": "group hi",
                "chat": {"id": -100500, "type": "supergroup"},
                "from": {"id": 202, "is_bot": False, "username": "bob"},
            },
        },
        {
            "update_id": 4,
            "message": {
                "text": "bot echo",
                "chat": {"id": 999, "type": "private"},
                "from": {"id": 999, "is_bot": True},
            },
        },
        {
            "update_id": 5,
            "message": {"text": "bad bool", "chat": {"id": 1}, "from": {"id": True}},
        },
        {
            "update_id": 6,
            "message": {"text": "negative user", "chat": {"id": 1}, "from": {"id": -5}},
        },
        {"update_id": 7, "callback_query": {"id": "cb1"}},
    ]
    identities = extract_telegram_chat_identities(updates)
    assert len(identities) == 2
    assert identities[0]["user_id"] == 101
    assert identities[0]["messages_count"] == 2
    assert identities[0]["saw_start_command"] is True
    assert "text" not in identities[0]
    payload = build_discovery_payload(identities)
    dumped = json.dumps(payload, ensure_ascii=False)
    assert TOKEN not in dumped
    assert "do not print" not in dumped
    assert payload["env_suggestion"] == {
        "TELEGRAM_L2_ALLOWED_USER_IDS": "101,202",
        "TELEGRAM_L2_ALLOWED_CHAT_IDS": "-100500,101",
    }
    empty = build_discovery_payload([])
    assert empty["found"] == [] and empty["env_suggestion"] is None
    assert "Start" in empty["hint_ru"]


def test_bot_client_tls_token_checks_and_discovery_no_offset() -> None:
    with pytest.raises(TelegramL2Error) as e1:
        TelegramBotApiClient(api_base_url="http://api.telegram.org", bot_token=SecretStr(TOKEN))
    assert e1.value.code == "TELEGRAM_API_TLS_REQUIRED"
    with pytest.raises(TelegramL2Error) as e2:
        TelegramBotApiClient()
    assert e2.value.code == "TELEGRAM_BOT_TOKEN_REQUIRED"

    seen_payloads: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append((request.url.path, body))
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": [
                    {
                        "update_id": 55,
                        "message": {
                            "text": "/start",
                            "chat": {"id": 42, "type": "private"},
                            "from": {"id": 42, "is_bot": False},
                        },
                    }
                ],
            },
        )

    async def run() -> None:
        client = TelegramBotApiClient(
            bot_token=SecretStr(TOKEN),
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        try:
            assert TOKEN not in repr(client)
            disc = await client.get_updates_for_discovery(limit=500)
            pol = await client.get_updates(offset=56, timeout_s=10)
            assert len(disc) == 1 and len(pol) == 1
        finally:
            await client.aclose()

    asyncio.run(run())
    disc_path, disc_body = seen_payloads[0]
    assert disc_path.endswith("/getUpdates")
    assert "offset" not in disc_body
    assert disc_body["timeout"] == 0
    assert disc_body["allowed_updates"] == ["message", "callback_query"]
    _pol_path, pol_body = seen_payloads[1]
    assert pol_body["offset"] == 56 and pol_body["allowed_updates"] == ["callback_query"]


def test_send_message_sync_masks_token_in_all_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    real_client_cls = httpx.Client
    mode = {"kind": "ok"}

    def handler(request: httpx.Request) -> httpx.Response:
        if mode["kind"] == "ok":
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        if mode["kind"] == "reject":
            return httpx.Response(
                401, json={"ok": False, "description": f"Unauthorized bad token {TOKEN}"}
            )
        if mode["kind"] == "http":
            raise httpx.ConnectError(f"TLS failed for bot{TOKEN}", request=request)
        return httpx.Response(502, content=b"<html>Bad gateway</html>")

    def factory(*args: Any, **kwargs: Any) -> httpx.Client:
        return real_client_cls(transport=httpx.MockTransport(handler), timeout=5.0)

    monkeypatch.setattr("moex_agent.runtime.telegram_l2.httpx.Client", factory)

    async def run() -> None:
        client = TelegramBotApiClient(bot_token=SecretStr(TOKEN))
        try:
            client.send_message_sync(777, "alert text")
            mode["kind"] = "reject"
            with pytest.raises(TelegramL2Error) as er:
                client.send_message_sync(777, "alert text")
            assert TOKEN not in str(er.value) and "***" in str(er.value)
            assert er.value.code == "TELEGRAM_API_REJECTED"

            mode["kind"] = "http"
            with pytest.raises(TelegramL2Error) as eh:
                client.send_message_sync(777, "alert text")
            assert TOKEN not in str(eh.value)
            assert eh.value.code == "TELEGRAM_API_HTTP_ERROR"

            mode["kind"] = "badjson"
            with pytest.raises(TelegramL2Error) as eb:
                client.send_message_sync(777, "alert text")
            assert eb.value.code == "TELEGRAM_API_BAD_JSON"
            assert TOKEN not in str(eb.value)
        finally:
            client.close_sync()
            client.close_sync()
            await client.aclose()

    asyncio.run(run())


def test_poller_survives_unexpected_error_and_stops_on_backoff() -> None:
    class _FlakyService:
        def __init__(self) -> None:
            self.calls = 0

        async def process_callback(self, upd: Any, **kwargs: Any) -> Any:
            self.calls += 1
            raise RuntimeError("simulated DB outage in resolver/prepare")

    class _FakeClient:
        async def get_updates(
            self, *, offset: int | None = None, timeout_s: int = 25
        ) -> list[dict[str, Any]]:
            return [{"update_id": 1, "callback_query": {"id": "x"}}]

        async def answer_callback(self, answer: Any) -> None:
            return None

    async def run() -> tuple[float, int]:
        svc = _FlakyService()
        poller = TelegramL2Poller(cast(Any, _FakeClient()), cast(Any, svc))
        stop = asyncio.Event()

        async def stop_soon() -> None:
            await asyncio.sleep(0.1)
            stop.set()

        t0 = time.monotonic()
        await asyncio.gather(poller.run_forever(stop, poll_timeout_s=1), stop_soon())
        return time.monotonic() - t0, svc.calls

    elapsed, calls = asyncio.run(run())
    assert elapsed < 2.0 and calls == 1


def test_telegram_cli_discover_and_serve_flags(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env_name = "UNIT_TEST_TG_TOKEN_DISCOVER"
    monkeypatch.setenv(env_name, TOKEN)

    async def fake_get_updates(
        self: TelegramBotApiClient, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        assert 1 <= limit <= 100
        return [
            {
                "update_id": 1,
                "message": {
                    "text": f"/start {TOKEN}",
                    "chat": {"id": 101, "type": "private"},
                    "from": {
                        "id": 101,
                        "is_bot": False,
                        "username": "alice",
                        "first_name": "Alice",
                    },
                },
            }
        ]

    monkeypatch.setattr(TelegramBotApiClient, "get_updates_for_discovery", fake_get_updates)
    rc = tg_bot_main(["--token-env", env_name])
    cap = capsys.readouterr()
    assert rc == 0
    assert TOKEN not in cap.out and TOKEN not in cap.err
    parsed = json.loads(cap.out)
    assert parsed["found"][0]["user_id"] == 101
    assert parsed["found"][0]["saw_start_command"] is True

    missing_env = "UNIT_TEST_TG_TOKEN_DEFINITELY_ABSENT_98765"
    monkeypatch.delenv(missing_env, raising=False)
    rc_missing = tg_bot_main(["--token-env", missing_env])
    cap2 = capsys.readouterr()
    assert rc_missing == 2
    assert missing_env in cap2.err
    assert TOKEN not in cap2.err

    assert tg_bot_main(["--mode", "serve"]) == 2
    assert "account-id" in capsys.readouterr().err


def test_telegram_cli_masks_api_rejection_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env_name = "UNIT_TEST_TG_TOKEN_REJECT"
    monkeypatch.setenv(env_name, TOKEN)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401, json={"ok": False, "description": f"Invalid token {TOKEN} revoked"}
        )

    orig_init = TelegramBotApiClient.__init__

    def patched_init(self: TelegramBotApiClient, *args: Any, **kwargs: Any) -> None:
        kwargs["client"] = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(TelegramBotApiClient, "__init__", patched_init)
    rc = tg_bot_main(["--token-env", env_name])
    cap = capsys.readouterr()
    assert rc == 3
    assert TOKEN not in cap.err and TOKEN not in cap.out
    assert "***" in cap.err


def test_watchdog_cli_token_checked_before_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    absent = "UNIT_TEST_WATCHDOG_TG_ABSENT_555"
    monkeypatch.delenv(absent, raising=False)
    rc = watchdog_main(
        [
            "--once",
            "--alert-telegram-chat-id",
            "12345",
            "--telegram-token-env",
            absent,
        ]
    )
    assert rc == 2


def test_strategy_daemon_pre_db_refusals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADING_ENV", "live")
    assert daemon_main(["--account-id", "ACC-U1"]) == 2

    monkeypatch.setenv("TRADING_ENV", "sandbox")
    assert daemon_main(["--account-id", "ACC-U1"]) == 2

    monkeypatch.setenv("TRADING_ENV", "paper")
    assert daemon_main(["--account-id", "ACC-U1", "--code-version", "abc"]) == 2
    assert daemon_main(["--account-id", "ACC-U1", "--initial-cash", "0"]) == 2
    assert daemon_main(["--account-id", "ACC-U1", "--quote-interval-ms", "5"]) == 2

    absent_tok = "UNIT_TEST_DAEMON_TG_TOKEN_ABSENT_777"
    monkeypatch.delenv(absent_tok, raising=False)
    assert (
        daemon_main(
            [
                "--account-id",
                "ACC-U1",
                "--enable-telegram",
                "--telegram-token-env",
                absent_tok,
            ]
        )
        == 2
    )

    tg_env = "UNIT_TEST_DAEMON_TG_TOKEN_PRESENT"
    monkeypatch.setenv(tg_env, TOKEN)
    monkeypatch.setenv("TELEGRAM_L2_ALLOWED_USER_IDS", "101,102")
    monkeypatch.setenv("TELEGRAM_L2_ALLOWED_CHAT_IDS", "201,202")
    base = [
        "--account-id",
        "ACC-U1",
        "--enable-telegram",
        "--telegram-token-env",
        tg_env,
    ]
    assert daemon_main(base) == 2
    assert daemon_main([*base, "--l2-recipient", "999:999"]) == 2


def test_compute_robustness_diagnostics_hac_and_uniqueness() -> None:
    rets: list[Decimal] = []
    cur = Decimal("0.001")
    shocks = [
        Decimal("0.0012"),
        Decimal("-0.0008"),
        Decimal("0.0004"),
        Decimal("-0.0011"),
        Decimal("0.0007"),
    ]
    for i in range(120):
        cur = Decimal("0.0005") + Decimal("0.65") * cur + shocks[i % len(shocks)]
        rets.append(cur)
    dates = [date(2026, 1, 5) + timedelta(days=i) for i in range(10)]
    diag = compute_robustness_diagnostics(rets, dates, 5)
    assert diag["gate_verdict_uses_base_psr_dsr"] is True
    hac = diag["hac_newey_west"]
    assert hac["computed"] is True
    assert hac["max_lag"] >= 1 and hac["max_lag"] <= len(rets) - 2
    expected_factor = newey_west_variance_factor(rets, hac["max_lag"])
    assert Decimal(hac["newey_west_factor"]) == expected_factor

    uniq = diag["uniqueness_weights"]
    assert uniq["intervals_count"] == 10
    mean_u = Decimal(uniq["mean"])
    assert Decimal("0") < mean_u < Decimal("1")
    assert Decimal(uniq["min"]) <= mean_u <= Decimal(uniq["max"])
    json.dumps(diag, allow_nan=False)

    zero_var = compute_robustness_diagnostics([Decimal("0.001")] * 20, dates, 5)
    assert zero_var["hac_newey_west"]["computed"] is False
    assert zero_var["hac_newey_west"]["t_stat_mean_hac"] is None
    tiny = compute_robustness_diagnostics([Decimal("0.01"), Decimal("0.02")], dates, 1)
    assert tiny["hac_newey_west"]["computed"] is False
    json.dumps([zero_var, tiny], allow_nan=False)


def test_build_l2_outbox_handler_rejects_non_executable_and_expired() -> None:
    now = datetime.now(UTC)
    limits = default_risk_limits()

    def mk_sig_dec(
        *,
        approved: bool,
        valid_until: datetime,
    ) -> tuple[Signal, RiskDecision]:
        sig = Signal(
            signal_id=uuid4(),
            strategy_id="unit_l2_handler",
            code_version="unit-test-v1",
            source=SignalSource.QUANT_RULE,
            instrument_uid="uid-unit-l2",
            ticker="UNIT",
            class_code="TQBR",
            direction=Direction.LONG,
            horizon_seconds=3600,
            generated_at=valid_until - timedelta(minutes=30),
            data_asof=valid_until - timedelta(minutes=31),
            valid_until=valid_until,
            ref_price=Decimal("100"),
            max_entry_price=Decimal("101"),
            risk_budget_rub=Decimal("1000"),
        )
        dec = RiskDecision(
            decision_id=uuid4(),
            trace_id="unit-trace-l2-0001",
            signal_id=sig.signal_id,
            approved=approved,
            rule_codes=[] if approved else ["RISK_VETO"],
            qty_lots=1 if approved else 0,
            limit_price=Decimal("100") if approved else None,
            position_effect=PositionEffect.OPEN,
            limits_sha256=compute_limits_sha256(limits),
            state_hash="a" * 64,
            kill_switch=KillSwitchMode.NORMAL,
            autonomy=AutonomyLevel.L2,
            decided_at=now,
        )
        return sig, dec

    cfg = TelegramL2Config(allowed_user_ids=frozenset({101}), allowed_chat_ids=frozenset({201}))
    bot_client = cast(TelegramBotApiClient, object())

    class _FakeService:
        config = cfg

    handler, stats = build_l2_outbox_card_handler(
        cast(Any, object()),
        cast(TelegramL2Service, _FakeService()),
        bot_client,
        account_id="ACC-UNIT-L2",
        recipients=[(101, 201)],
    )

    async def run() -> None:
        sig_rej, dec_rej = mk_sig_dec(approved=False, valid_until=now + timedelta(minutes=10))
        await handler(
            OutboxMessage(
                outbox_id=1,
                topic="risk.decision",
                payload={
                    "signal": sig_rej.model_dump(mode="json"),
                    "decision": dec_rej.model_dump(mode="json"),
                },
            )
        )
        assert stats.skipped_not_executable == 1

        sig_exp, dec_exp = mk_sig_dec(
            approved=True,
            valid_until=now - timedelta(minutes=1),
        )
        assert sig_exp.generated_at < sig_exp.valid_until
        await handler(
            OutboxMessage(
                outbox_id=2,
                topic="risk.decision",
                payload={
                    "signal": sig_exp.model_dump(mode="json"),
                    "decision": dec_exp.model_dump(mode="json"),
                },
            )
        )
        assert stats.skipped_expired == 1

        await handler(OutboxMessage(outbox_id=3, topic="risk.decision", payload={}))
        assert stats.invalid_payload == 1
        await handler(OutboxMessage(outbox_id=4, topic="other.topic", payload={}))

    asyncio.run(run())


def test_paper_daemon_init_validations() -> None:
    svc = cast(Any, None)
    for bad in (0.0, -1.0, 25.5):
        with pytest.raises(ValueError):
            PaperDaemon(svc, health_interval_seconds=bad)
    with pytest.raises(ValueError):
        PaperDaemon(svc, telegram_service=cast(Any, object()))
    with pytest.raises(ValueError):
        PaperDaemon(svc, telegram_poll_timeout_s=0)
    with pytest.raises(ValueError):
        PaperDaemon(svc, l2_card_recipients=[(1, 2)])
    with pytest.raises(ValueError):
        PaperDaemon(svc, run_for_seconds=0.0)
    with pytest.raises(ValueError):
        PaperDaemon(svc, drain_timeout_seconds=0.0)


def test_benchmark_mcftr_filtered_to_window_dates() -> None:
    from scripts.run_phase1_validation import _benchmarks_for_window

    rows = [
        {
            "ticker": "MCFTR",
            "close": "100",
            "start_ts": datetime(2026, 1, 1, tzinfo=UTC),
            "business_date": date(2026, 1, 1),
        },
        {
            "ticker": "MCFTR",
            "close": "200",
            "start_ts": datetime(2026, 1, 10, tzinfo=UTC),
            "business_date": date(2026, 1, 10),
        },
        {
            "ticker": "MCFTR",
            "close": "300",
            "start_ts": datetime(2026, 1, 20, tzinfo=UTC),
            "business_date": date(2026, 1, 20),
        },
        {
            "ticker": "MCFTR",
            "close": "400",
            "start_ts": datetime(2026, 2, 10, tzinfo=UTC),
            "business_date": date(2026, 2, 10),
        },
    ]
    b = _benchmarks_for_window(
        bars_rows=rows,
        macro_rows=[],
        window_start=date(2026, 1, 10),
        window_end_inclusive=date(2026, 1, 20),
        initial_cash=Decimal("1000000"),
    )
    # Only closes 200 and 300 are in window -> (300-200)/200 = 50% = 5000 bps.
    assert Decimal(b["mcftr_return_bps"]) == Decimal("5000.000000000000000000000000")
    assert b["mcftr_bars_count"] == 2
    assert "2026-01-10" in b["mcftr_basis"] and "2026-01-20" in b["mcftr_basis"]
