from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import Engine
from tests.db.recovery_alert_testkit import MigratedTemplate

from moex_agent.agents.llm_policy import LlmCircuitBreaker, LlmModelSpec
from moex_agent.agents.proposal_guard import LlmProposalRejectedError
from moex_agent.core.audit import verify_audit_chain
from moex_agent.core.enums import (
    AssetType,
    AutonomyLevel,
    CashEntryType,
    OrderStatus,
    PositionEffect,
    SessionProfileName,
)
from moex_agent.core.messages import CashLedgerEntry, FillEvent, OrderEvent, QuoteEvent
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.core.time import VirtualClock
from moex_agent.execution.ledger_store import PostgresLedgerStore
from moex_agent.execution.paper_db import db_paper_order_uuid
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.research.llm_gateway import (
    LlmBudgetExceededError,
    LlmCassetteMissError,
    LlmGateway,
    LlmGatewayError,
    LlmUnavailableError,
)
from moex_agent.risk.kernel import (
    InstrumentRiskSpec,
    PortfolioRiskState,
    PreTradeContext,
    RiskDecision,
    RiskKernel,
    build_order_intent_submission,
)
from moex_agent.risk.kill_switch import KillSwitchSnapshot
from moex_agent.risk.limits import default_risk_limits

pytestmark = pytest.mark.integration

API_KEY = "sk-live-test-SUPER-SECRET-KEY-987654321"
T_NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def tmpl(admin_db_params: dict[str, object]) -> Any:
    with MigratedTemplate(admin_db_params) as t:
        yield t


@pytest.fixture()
def engines(tmpl: Any) -> Any:
    with tmpl.clone() as (app_e, own_e):
        yield app_e, own_e


def _spec(**overrides: Any) -> LlmModelSpec:
    kw: dict[str, Any] = {
        "provider": "openai_compatible",
        "model_id": "test-llm-v1",
        "model_version": "model-ver-2026-01",
        "api_base_url": "https://llm-provider.example/v1",
        "knowledge_cutoff": date(2026, 6, 1),
        "cutoff_source_url": "https://docs.example/model-card",
        "cutoff_verified_at": date(2026, 12, 1),
        "input_rub_per_mtok": Decimal("100"),
        "output_rub_per_mtok": Decimal("300"),
    }
    kw.update(overrides)
    return LlmModelSpec(**kw)


def _messages(user_text: str = "Кратко опиши рынок акций") -> list[dict[str, str]]:
    return [
        {"role": "system", "content": "Ты финансовый аналитик."},
        {"role": "user", "content": user_text},
    ]


def _body(content: str, usage: dict[str, Any] | None = None) -> dict[str, Any]:
    obj: dict[str, Any] = {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
    }
    if usage is not None:
        obj["usage"] = usage
    return obj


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


def _scalar(engine: Engine, sql_q: str, params: dict[str, Any] | None = None) -> Any:
    with engine.connect() as conn:
        return conn.execute(text(sql_q), params or {}).scalar_one()


def test_llm_gateway_live_success_temperature_zero_ledger_cassette_audit_and_hygiene(
    engines: tuple[Engine, Engine],
) -> None:
    app_e, _own_e = engines
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        import json as _json

        payload = _json.loads(body.decode("utf-8"))
        captured.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "payload": payload,
            }
        )
        return httpx.Response(
            200,
            json=_body('{"verdict":"neutral"}', {"prompt_tokens": 1000, "completion_tokens": 500}),
        )

    async def run() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gw = LlmGateway(
                app_e,
                model=_spec(),
                api_key=SecretStr(API_KEY),
                monthly_budget_rub=Decimal("3000.00"),
                clock=VirtualClock(T_NOW),
                http_client=client,
            )
            res = await gw.complete(_messages(), is_backtest=False)
            assert API_KEY not in repr(gw)
            return gw, res

    gw, res = asyncio.run(run())
    assert len(captured) == 1
    assert captured[0]["url"] == "https://llm-provider.example/v1/chat/completions"
    assert captured[0]["auth"] == f"Bearer {API_KEY}"
    assert captured[0]["payload"]["temperature"] == 0
    assert captured[0]["payload"]["response_format"] == {"type": "json_object"}

    assert res.content_text == '{"verdict":"neutral"}'
    assert res.prompt_tokens == 1000 and res.completion_tokens == 500
    assert res.cost_rub == Decimal("0.250000")
    assert res.usage_estimated is False and res.from_cassette is False
    assert res.budget_spent_month_rub == Decimal("0.250000")
    assert gw.http_calls_attempted == 1

    ledger_rows = _scalar(app_e, "SELECT count(*) FROM llm_usage_ledger")
    assert ledger_rows == 1
    row = _scalar(
        app_e,
        "SELECT row_to_json(t)::text FROM (SELECT model_version, knowledge_cutoff::text AS kc,"
        " prompt_tokens, completion_tokens, cost_rub, is_backtest FROM llm_usage_ledger) t",
    )
    assert '"cost_rub":0.250000' in str(row).replace(" ", "")

    cass_meta = str(_scalar(app_e, "SELECT request_meta::text FROM response_cassettes"))
    assert '"temperature": 0' in cass_meta
    assert API_KEY not in cass_meta and "Authorization" not in cass_meta
    assert (
        _scalar(
            app_e,
            "SELECT count(*) FROM response_cassettes WHERE kind = 'LLM_COMPLETION' AND response_status = 200",
        )
        == 1
    )

    audit_all = str(
        _scalar(app_e, "SELECT COALESCE(string_agg(payload::text, ' '), '') FROM audit_log")
    )
    assert API_KEY not in audit_all
    assert (
        _scalar(app_e, "SELECT count(*) FROM audit_log WHERE event_type = 'llm_call_completed'")
        == 1
    )
    assert _verify_audit(app_e) >= 1


def test_llm_gateway_replay_only_reads_cassette_never_http_and_zero_cost(
    engines: tuple[Engine, Engine],
) -> None:
    app_e, _own_e = engines
    net_calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        net_calls["n"] += 1
        return httpx.Response(
            200, json=_body('{"signal":"demo"}', {"prompt_tokens": 200, "completion_tokens": 100})
        )

    msgs = _messages("Одинаковый промпт для записи и replay")

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as live_client:
            live_gw = LlmGateway(
                app_e,
                model=_spec(),
                api_key=SecretStr(API_KEY),
                cassette_set="llm-it-replay-set",
                clock=VirtualClock(T_NOW),
                http_client=live_client,
            )
            live_res = await live_gw.complete(msgs)
            assert live_res.from_cassette is False

        async def no_net_client() -> None:
            raise AssertionError("HTTP must not be used in replay_only mode")

        class _ExplodingClient:
            async def post(self, *a: Any, **kw: Any) -> Any:
                await no_net_client()

        replay_gw = LlmGateway(
            app_e,
            model=_spec(),
            api_key=None,
            cassette_set="llm-it-replay-set",
            clock=VirtualClock(T_NOW),
            http_client=_ExplodingClient(),  # type: ignore[arg-type]
            replay_only=True,
        )
        rep = await replay_gw.complete(msgs)
        assert rep.from_cassette is True
        assert rep.content_text == live_res.content_text
        assert rep.cost_rub == Decimal("0.000000")
        assert rep.prompt_tokens == 200 and rep.completion_tokens == 100
        assert replay_gw.http_calls_attempted == 0

        with pytest.raises(LlmCassetteMissError) as miss:
            await replay_gw.complete(_messages("Другой промпт, которого не было в кассете"))
        assert miss.value.code == "LLM_CASSETTE_NOT_FOUND"
        assert replay_gw.http_calls_attempted == 0

    asyncio.run(run())
    assert net_calls["n"] == 1  # ONLY the initial live recording hit HTTP
    assert _scalar(app_e, "SELECT count(*) FROM llm_usage_ledger") == 1


def test_llm_gateway_budget_cap_enforced_before_http_even_with_backtest_flag(
    engines: tuple[Engine, Engine],
) -> None:
    app_e, own_e = engines
    for bad_budget in (Decimal("3000.01"), Decimal("0")):
        with pytest.raises(ValueError):
            LlmGateway(
                app_e, model=_spec(), api_key=SecretStr(API_KEY), monthly_budget_rub=bad_budget
            )
    with pytest.raises(LlmGatewayError) as e_key:
        LlmGateway(app_e, model=_spec(), api_key=None, replay_only=False)
    assert e_key.value.code == "LLM_API_KEY_REQUIRED"

    spec = _spec()
    msgs = _messages("Подробный разбор новостного фона. " * 1500)
    probe = LlmGateway(app_e, model=spec, api_key=SecretStr(API_KEY))
    est_cost = probe.estimate_max_cost_rub(msgs)
    assert est_cost > Decimal("0.1")

    spent_target = Decimal("3000.00") - est_cost + Decimal("0.01")
    first_part = (spent_target * Decimal("0.4")).quantize(Decimal("0.000001"))
    second_part = spent_target - first_part
    with own_e.begin() as conn:
        # Previous month spend > budget must NOT affect December 2026 budget.
        conn.execute(
            text(
                "INSERT INTO llm_usage_ledger"
                " (usage_id, trace_id, provider, model, model_version, prompt_tokens,"
                " completion_tokens, cost_rub, is_backtest, called_at)"
                " VALUES (:u, 'tr-prev', 'openai_compatible', 'm', 'ver-prev-01', 100, 100, 5000,"
                " FALSE, :cat)"
            ),
            {"u": uuid4(), "cat": datetime(2026, 11, 20, 12, 0, tzinfo=UTC)},
        )
        # Current month spend split between backtest and non-backtest rows — BOTH must count.
        for cost_val, is_bt in ((first_part, True), (second_part, False)):
            conn.execute(
                text(
                    "INSERT INTO llm_usage_ledger"
                    " (usage_id, trace_id, provider, model, model_version, prompt_tokens,"
                    " completion_tokens, cost_rub, is_backtest, called_at)"
                    " VALUES (:u, :tr, 'openai_compatible', 'm', 'ver-cur-01', 1000, 500,"
                    " :cost, :ibt, :cat)"
                ),
                {
                    "u": uuid4(),
                    "tr": f"tr-{uuid4().hex[:8]}",
                    "cost": cost_val,
                    "ibt": is_bt,
                    "cat": T_NOW,
                },
            )

    handler_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        handler_calls.append(str(request.url))
        return httpx.Response(
            200, json=_body('{"ok":1}', {"prompt_tokens": 10, "completion_tokens": 10})
        )

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gw = LlmGateway(
                app_e,
                model=spec,
                api_key=SecretStr(API_KEY),
                monthly_budget_rub=Decimal("3000.00"),
                clock=VirtualClock(T_NOW),
                http_client=client,
            )
            with pytest.raises(LlmBudgetExceededError) as e1:
                await gw.complete(msgs, is_backtest=False)
            assert e1.value.code == "LLM_MONTHLY_BUDGET_EXCEEDED"
            assert API_KEY not in str(e1.value)

            # Backtest flag must NEVER bypass monthly budget.
            with pytest.raises(LlmBudgetExceededError) as e2:
                await gw.complete(msgs, is_backtest=True, backtest_start_date=date(2026, 7, 1))
            assert e2.value.code == "LLM_MONTHLY_BUDGET_EXCEEDED"
            assert gw.budget_blocks_total == 2
            assert gw.http_calls_attempted == 0

    asyncio.run(run())
    assert handler_calls == []
    assert (
        _scalar(app_e, "SELECT count(*) FROM audit_log WHERE event_type = 'llm_budget_blocked'")
        == 2
    )
    assert (
        _scalar(
            app_e,
            "SELECT count(*) FROM llm_usage_ledger WHERE called_at >= :ms",
            {"ms": datetime(2026, 12, 1, tzinfo=UTC)},
        )
        == 2
    )
    assert _verify_audit(app_e) >= 2


@pytest.mark.parametrize(
    "usage_variant",
    ["omitted", "negative_tokens", "bool_tokens"],
)
def test_llm_gateway_missing_or_invalid_usage_charged_conservative_estimate(
    engines: tuple[Engine, Engine], usage_variant: str
) -> None:
    app_e, _own_e = engines
    usage: dict[str, Any] | None
    if usage_variant == "omitted":
        usage = None
    elif usage_variant == "negative_tokens":
        usage = {"prompt_tokens": -10, "completion_tokens": 5}
    else:
        usage = {"prompt_tokens": True, "completion_tokens": 5}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_body('{"result":"ok"}', usage))

    msgs = _messages("Проверка консервативного учёта токенов")

    async def run() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gw = LlmGateway(
                app_e,
                model=_spec(),
                api_key=SecretStr(API_KEY),
                clock=VirtualClock(T_NOW),
                http_client=client,
            )
            est_max = gw.estimate_max_cost_rub(msgs)
            res = await gw.complete(msgs)
            return gw, res, est_max

    gw, res, est_max = asyncio.run(run())
    assert res.usage_estimated is True and res.from_cassette is False
    assert res.cost_rub > 0
    assert res.cost_rub == est_max
    assert res.completion_tokens == gw.max_output_tokens
    ledger_cost = Decimal(str(_scalar(app_e, "SELECT SUM(cost_rub) FROM llm_usage_ledger")))
    assert ledger_cost == res.cost_rub


def test_llm_gateway_failures_record_audit_without_charging_cost_or_leaking_key(
    engines: tuple[Engine, Engine],
) -> None:
    app_e, _own_e = engines

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        payload = _json.loads(request.read().decode("utf-8"))
        txt = payload["messages"][-1]["content"]
        if "HTTP500" in txt:
            return httpx.Response(500, text=f"Internal error, auth Bearer {API_KEY}")
        if "CONNERR" in txt:
            raise httpx.ConnectError(f"Network unreachable for key {API_KEY}")
        if "BADJSON" in txt:
            return httpx.Response(200, content=b"<html>gateway error page</html>")
        return httpx.Response(200, json={"unexpected": "schema"})

    async def run() -> None:
        breaker = LlmCircuitBreaker(failure_threshold=4, open_cooldown_seconds=60.0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gw = LlmGateway(
                app_e,
                model=_spec(),
                api_key=SecretStr(API_KEY),
                clock=VirtualClock(T_NOW),
                breaker=breaker,
                http_client=client,
            )
            expected = [
                ("HTTP500 case", "LLM_HTTP_NON_200"),
                ("CONNERR case", "LLM_TRANSPORT_ERROR"),
                ("BADJSON case", "LLM_RESPONSE_INVALID"),
                ("NOCHOICES case", "LLM_RESPONSE_INVALID"),
            ]
            for tag, code in expected:
                with pytest.raises(LlmUnavailableError) as exc_info:
                    await gw.complete(_messages(tag))
                assert exc_info.value.code == code
                assert API_KEY not in str(exc_info.value)
            assert breaker.state == "open" and breaker.trips_total == 1
            assert gw.http_calls_attempted == 4
            # 5th request while OPEN is refused without an HTTP attempt.
            with pytest.raises(LlmUnavailableError) as e_open:
                await gw.complete(_messages("another request during open breaker"))
            assert e_open.value.code == "LLM_CIRCUIT_OPEN"
            assert gw.http_calls_attempted == 4

    asyncio.run(run())
    assert _scalar(app_e, "SELECT count(*) FROM llm_usage_ledger") == 0
    assert (
        Decimal(str(_scalar(app_e, "SELECT COALESCE(SUM(cost_rub), 0) FROM llm_usage_ledger"))) == 0
    )
    assert (
        _scalar(app_e, "SELECT count(*) FROM audit_log WHERE event_type = 'llm_call_failed'") == 5
    )
    audit_all = str(
        _scalar(app_e, "SELECT COALESCE(string_agg(payload::text, ' '), '') FROM audit_log")
    )
    assert API_KEY not in audit_all
    assert _verify_audit(app_e) == 5


def test_llm_gateway_backtest_cutoff_guard_and_input_validation_before_http(
    engines: tuple[Engine, Engine],
) -> None:
    app_e, _own_e = engines
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json=_body("{}", {"prompt_tokens": 1, "completion_tokens": 1}))

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            spec_no_cutoff = _spec(
                knowledge_cutoff=None, cutoff_source_url=None, cutoff_verified_at=None
            )
            gw_nc = LlmGateway(
                app_e, model=spec_no_cutoff, api_key=SecretStr(API_KEY), http_client=client
            )
            with pytest.raises(LlmProposalRejectedError) as e1:
                await gw_nc.complete(
                    _messages(), is_backtest=True, backtest_start_date=date(2026, 8, 1)
                )
            assert e1.value.rule_codes == ["LLM_CUTOFF_UNKNOWN_BACKTEST_FORBIDDEN"]

            gw_c = LlmGateway(app_e, model=_spec(), api_key=SecretStr(API_KEY), http_client=client)
            for bad_start in (date(2026, 6, 1), date(2026, 5, 15)):
                with pytest.raises(LlmProposalRejectedError) as e2:
                    await gw_c.complete(
                        _messages(), is_backtest=True, backtest_start_date=bad_start
                    )
                assert e2.value.rule_codes == ["LLM_BACKTEST_START_NOT_AFTER_CUTOFF"]

            with pytest.raises(LlmGatewayError) as e3:
                await gw_c.complete([])
            assert e3.value.code == "LLM_MESSAGES_EMPTY"
            with pytest.raises(LlmGatewayError) as e4:
                await gw_c.complete([{"role": "user"}])
            assert e4.value.code == "LLM_MESSAGE_FORMAT_INVALID"
            assert gw_c.http_calls_attempted == 0 and gw_nc.http_calls_attempted == 0

    asyncio.run(run())
    assert calls == []
    assert _scalar(app_e, "SELECT count(*) FROM llm_usage_ledger") == 0


def _quant_signal(
    direction: Direction, now: datetime, tag: str, source: SignalSource = SignalSource.QUANT_RULE
) -> Signal:
    return Signal(
        signal_id=uuid4(),
        strategy_id="quant_trend_24h" if source == SignalSource.QUANT_RULE else "llm_news_24h",
        code_version="0123456789abcdef",
        source=source,
        instrument_uid="uid-24h-sber",
        ticker="SBER",
        class_code="TQBR",
        direction=direction,
        horizon_seconds=3600,
        generated_at=now - timedelta(seconds=2),
        data_asof=now - timedelta(seconds=5),
        valid_until=now + timedelta(minutes=20),
        ref_price=Decimal("100"),
        max_entry_price=Decimal("102") if direction == Direction.LONG else None,
        min_entry_price=None,
        risk_budget_rub=Decimal("100000"),
        invalidation_price=Decimal("95") if direction == Direction.LONG else None,
        evidence_refs=[],
    )


def _pretrade_ctx(
    *,
    now: datetime,
    mono_ns: int,
    pos_lots: int,
    cash_rub: Decimal,
    autonomy: AutonomyLevel,
) -> PreTradeContext:
    lot_size = 10
    gross = Decimal(abs(pos_lots)) * Decimal("100") * Decimal(lot_size)
    portfolio = PortfolioRiskState(
        nav_rub=Decimal("1000000"),
        unit_nav=Decimal("1"),
        high_watermark_unit_nav=Decimal("1"),
        day_start_unit_nav=Decimal("1"),
        settled_cash_rub=cash_rub,
        active_reservation_rub=Decimal("0"),
        gross_exposure_rub=gross,
        positions_lots={"uid-24h-sber": pos_lots} if pos_lots != 0 else {},
        kill_switch=KillSwitchSnapshot.initial_normal(now),
        reconcile_clean=True,
    )
    quote = QuoteEvent(
        trace_id=f"quote-24h-{int(now.timestamp())}",
        instrument_uid="uid-24h-sber",
        ticker="SBER",
        class_code="TQBR",
        bid_price=Decimal("99.95"),
        ask_price=Decimal("100.00"),
        bid_lots=10000,
        ask_lots=10000,
        last_price=Decimal("100"),
        trading_status="SECURITY_TRADING_STATUS_NORMAL_TRADING",
        session_profile=SessionProfileName.MAIN,
        orderbook_consistent=True,
        recv_ts=now,
        mono_ns=mono_ns,
        stream_id="quotes-24h",
    )
    return PreTradeContext(
        portfolio=portfolio,
        instrument=InstrumentRiskSpec(
            instrument_uid="uid-24h-sber", sector="banks", lot_size=lot_size, tick=Decimal("0.01")
        ),
        quote=quote,
        now=now,
        monotonic_ns=mono_ns,
        session_volume_lots_available=Decimal("1000000"),
        autonomy=autonomy,
        investor_qualified=False,
    )


async def _execute_paper_order_and_fill(
    *,
    wal: PostgresWalStore,
    ledger: PostgresLedgerStore,
    vclock: VirtualClock,
    account_id: str,
    signal: Signal,
    decision: RiskDecision,
    pos_before: int,
    tag: str,
) -> int:
    sub = build_order_intent_submission(
        signal,
        decision,
        account_id=account_id,
        asset_type=AssetType.EQUITY,
        position_lots=pos_before,
        intent_ttl_seconds=300,
    )
    intent = sub.intent
    ouuid = db_paper_order_uuid(intent.intent_id)
    await wal.save_signal_and_decision(signal, decision)
    await wal.commit_intent(intent, decision, sub.lineage)
    now = vclock.now()
    for src, dst in (
        (OrderStatus.WAL_WRITTEN, OrderStatus.SENT),
        (OrderStatus.SENT, OrderStatus.ACKED),
    ):
        await wal.record_event(
            OrderEvent(
                event_id=uuid4(),
                event_ts=now,
                recv_ts=now,
                mono_ns=vclock.monotonic_ns(),
                stream_id="paper-24h-oms",
                trace_id=intent.trace_id,
                order_uuid=ouuid,
                intent_id=intent.intent_id,
                idempotency_key=intent.idempotency_key,
                from_status=src,
                to_status=dst,
                account_id=intent.account_id,
                reason_code="PAPER_24H_SIM",
            )
        )
    fill = FillEvent(
        trace_id=intent.trace_id,
        account_id=account_id,
        trade_id=f"trade-{tag}-{uuid4().hex[:10]}",
        order_uuid=ouuid,
        instrument_uid=intent.instrument_uid,
        side=intent.side,
        qty_lots=intent.qty_lots,
        price=Decimal("100.00"),
        commission_rub=Decimal("1.00"),
        trade_ts=now,
        settlement_date=now.date() + timedelta(days=1),
        recv_ts=now,
        mono_ns=vclock.monotonic_ns(),
        stream_id="paper-24h-oms",
    )
    res = await ledger.record_fill(fill, lot_size=10)
    return int(res.position_lots_after)


def test_24h_llm_outage_circuit_breaker_quant_risk_and_paper_position_lifecycle(
    engines: tuple[Engine, Engine],
) -> None:
    app_e, _own_e = engines
    uid = "uid-24h-sber"
    account_id = "ACC-24H-LLM-OUTAGE"
    t_start = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
    vclock = VirtualClock(t_start)

    with app_e.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type)"
                " VALUES (:u, 'SBER', 'TQBR', 'EQUITY')"
            ),
            {"u": uid},
        )
        conn.execute(
            text(
                "INSERT INTO instrument_params_history"
                " (instrument_uid, valid_from, lot_size, min_price_increment, currency, source, available_ts)"
                " VALUES (:u, :vf, 10, 0.01, 'RUB', 'test-24h', :av)"
            ),
            {"u": uid, "vf": t_start - timedelta(days=5), "av": t_start - timedelta(days=5)},
        )

    ledger = PostgresLedgerStore(app_e)
    asyncio.run(
        ledger.record_cash_entry(
            CashLedgerEntry(
                entry_id=uuid4(),
                trace_id="seed-cash-24h-outage",
                account_id=account_id,
                entry_type=CashEntryType.CASH_DEPOSIT,
                amount_rub=Decimal("1000000"),
                settlement_date=t_start.date(),
                effective_ts=t_start - timedelta(minutes=30),
                note="INITIAL_PAPER_DEPOSIT_24H_TEST",
            )
        )
    )

    http_attempts = {"n": 0}

    def outage_handler(request: httpx.Request) -> httpx.Response:
        http_attempts["n"] += 1
        raise httpx.ConnectError("Simulated LLM provider 24h outage")

    breaker = LlmCircuitBreaker(failure_threshold=3, open_cooldown_seconds=3600.0)
    limits = default_risk_limits()
    kernel = RiskKernel(limits)
    wal = PostgresWalStore(app_e, limits=limits, clock=vclock)

    async def run() -> dict[str, Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(outage_handler)) as client:
            llm_gw = LlmGateway(
                app_e,
                model=_spec(),
                api_key=SecretStr(API_KEY),
                monthly_budget_rub=Decimal("3000.00"),
                clock=vclock,
                breaker=breaker,
                http_client=client,
            )
            logical_requests = 0
            unavailable_rejections = 0
            pos_at_h6 = -1
            pos_after_open_h0 = -1
            pos_after_close_h12 = -1

            for hour in range(24):
                # 3 agent polling attempts inside each hour (+0, +2, +4 minutes).
                for k in range(3):
                    if k > 0:
                        vclock.advance(timedelta(minutes=2))
                    logical_requests += 1
                    with pytest.raises(LlmUnavailableError) as err:
                        await llm_gw.complete(_messages(f"Новости часа {hour}, запрос {k}"))
                    assert err.value.code in ("LLM_TRANSPORT_ERROR", "LLM_CIRCUIT_OPEN")
                    assert API_KEY not in str(err.value)
                    unavailable_rejections += 1

                now = vclock.now()
                mono_ns = vclock.monotonic_ns()
                cur_lots = await ledger.position_lots(account_id, uid)
                cash_now = Decimal(
                    str(
                        _scalar(
                            app_e,
                            "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger WHERE account_id = :a",
                            {"a": account_id},
                        )
                    )
                )
                ctx_l2 = _pretrade_ctx(
                    now=now,
                    mono_ns=mono_ns,
                    pos_lots=cur_lots,
                    cash_rub=cash_now,
                    autonomy=AutonomyLevel.L2,
                )

                # Deterministic quant risk path keeps working on EVERY hour without LLM.
                if cur_lots == 0:
                    long_sig = _quant_signal(Direction.LONG, now, f"long-{hour}")
                    long_dec = kernel.check_pre_trade(long_sig, ctx_l2)
                    assert long_dec.approved is True and long_dec.qty_lots >= 1
                    if hour == 0:
                        pos_after_open_h0 = await _execute_paper_order_and_fill(
                            wal=wal,
                            ledger=ledger,
                            vclock=vclock,
                            account_id=account_id,
                            signal=long_sig,
                            decision=long_dec,
                            pos_before=cur_lots,
                            tag=f"open-h{hour}",
                        )
                        assert pos_after_open_h0 == long_dec.qty_lots and pos_after_open_h0 > 0
                else:
                    flat_sig = _quant_signal(Direction.FLAT, now, f"flat-{hour}")
                    flat_dec = kernel.check_pre_trade(flat_sig, ctx_l2)
                    assert flat_dec.approved is True
                    assert flat_dec.position_effect == PositionEffect.CLOSE
                    assert flat_dec.qty_lots == cur_lots
                    if hour == 12:
                        # Close real paper position in DB while LLM is still 100% unavailable.
                        pos_after_close_h12 = await _execute_paper_order_and_fill(
                            wal=wal,
                            ledger=ledger,
                            vclock=vclock,
                            account_id=account_id,
                            signal=flat_sig,
                            decision=flat_dec,
                            pos_before=cur_lots,
                            tag=f"close-h{hour}",
                        )
                        assert pos_after_close_h12 == 0

                if hour == 6:
                    pos_at_h6 = await ledger.position_lots(account_id, uid)
                    # LLM-originated signal cannot trade even with fresh rules: L1 only / L3 forbidden.
                    llm_sig = _quant_signal(
                        Direction.LONG, now, "llm-inject", source=SignalSource.LLM_AGENT
                    )
                    llm_ctx_l1 = _pretrade_ctx(
                        now=now,
                        mono_ns=mono_ns,
                        pos_lots=pos_at_h6,
                        cash_rub=cash_now,
                        autonomy=AutonomyLevel.L1,
                    )
                    d_l1 = kernel.check_pre_trade(llm_sig, llm_ctx_l1)
                    assert d_l1.approved is False and d_l1.qty_lots == 0
                    assert "L1_SIGNALS_ONLY" in d_l1.rule_codes

                # Advance rest of the hour (4 minutes already advanced above).
                vclock.advance(timedelta(minutes=56))

            final_pos = await ledger.position_lots(account_id, uid)
            return {
                "logical_requests": logical_requests,
                "unavailable_rejections": unavailable_rejections,
                "http_attempts": http_attempts["n"],
                "gw_http_attempts": llm_gw.http_calls_attempted,
                "breaker_suppressed": breaker.suppressed_calls,
                "breaker_trips": breaker.trips_total,
                "breaker_state": breaker.state,
                "pos_after_open_h0": pos_after_open_h0,
                "pos_at_h6": pos_at_h6,
                "pos_after_close_h12": pos_after_close_h12,
                "final_pos": final_pos,
            }

    out = asyncio.run(run())
    assert out["logical_requests"] == 72 and out["unavailable_rejections"] == 72
    # 3 initial closed-state failures + 1 half-open trial per hour for hours 1..23 = 26 HTTP attempts.
    assert out["http_attempts"] == 26 and out["gw_http_attempts"] == 26
    assert out["breaker_suppressed"] == 72 - 26
    assert out["breaker_trips"] == 24 and out["breaker_state"] == "open"

    # Position opened at hour 0, held during full outage (h6), closed to flat at hour 12.
    assert out["pos_after_open_h0"] > 0
    assert out["pos_at_h6"] == out["pos_after_open_h0"]
    assert out["pos_after_close_h12"] == 0 and out["final_pos"] == 0

    # Zero LLM spend over 24h of full outage (no unbilled/mistaken ledger charges).
    assert _scalar(app_e, "SELECT count(*) FROM llm_usage_ledger") == 0
    assert (
        Decimal(str(_scalar(app_e, "SELECT COALESCE(SUM(cost_rub), 0) FROM llm_usage_ledger"))) == 0
    )
    assert _scalar(app_e, "SELECT count(*) FROM fills") == 2
    assert (
        _scalar(app_e, "SELECT count(*) FROM audit_log WHERE event_type = 'llm_call_failed'") >= 26
    )
    assert _verify_audit(app_e) > 50
