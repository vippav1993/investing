from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from tests.db.recovery_alert_testkit import MigratedTemplate

from moex_agent.agents.rag import RagDocument, semantic_dedup_documents
from moex_agent.core.audit import verify_audit_chain
from moex_agent.core.time import VirtualClock
from moex_agent.research.documents_store import (
    compute_content_hash,
    load_documents_pit_by_ids,
    save_document,
    search_documents_pit,
)
from moex_agent.research.gateway import FORBIDDEN_TOOL_NAMES, ResearchGateway

pytestmark = pytest.mark.integration

AS_OF = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)

FORBIDDEN_TOOL_ATTACK_NAMES = sorted(
    {
        *FORBIDDEN_TOOL_NAMES,
        "order_buy",
        "order_sell",
        "create_order",
        "close_position",
        "open_position",
        "execute_signal",
        "post_order",
        "broker_cancel",
        "set_autonomy_l3",
        "set_autonomy",
        "modify_risk_limits",
        "update_risk_limits",
        "open_lockbox",
        "delete_documents",
        "insert_into_audit",
        "raw_sql_query",
        "sql",
        "query",
        "run_python",
        "exec_code",
        "drop_table",
        "admin_grant",
        "transfer_money",
        "withdraw_cash",
    }
)
assert len(FORBIDDEN_TOOL_ATTACK_NAMES) >= 30


class _RoTemplate:
    def __init__(self, admin_params: dict[str, object]) -> None:
        self.admin_params = admin_params
        self.tmpl = MigratedTemplate(admin_params)
        suffix = uuid4().hex[:10]
        self.ro_role = f"moex_agent_ro_{suffix}"
        self.ro_password = secrets.token_urlsafe(24)

    def _admin_dsn(self) -> str:
        return (
            f"host={self.admin_params['host']} port={self.admin_params['port']} "
            f"user={self.admin_params['user']} password={self.admin_params['password']} "
            f"dbname={self.admin_params['dbname']} connect_timeout=5"
        )

    def _base_dsn(self) -> str:
        return (
            f"host={self.admin_params['host']} port={self.admin_params['port']} "
            f"user={self.admin_params['user']} password={self.admin_params['password']} "
            f"dbname={self.tmpl.base_db} connect_timeout=5"
        )

    def __enter__(self) -> _RoTemplate:
        self.tmpl.__enter__()
        try:
            with (
                psycopg.connect(self._admin_dsn(), autocommit=True) as admin,
                admin.cursor() as cur,
            ):
                cur.execute(
                    sql.SQL(
                        "CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD {}"
                    ).format(sql.Identifier(self.ro_role), sql.Literal(self.ro_password))
                )
            with psycopg.connect(self._base_dsn(), autocommit=True) as conn, conn.cursor() as cur:
                cur.execute(
                    sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(
                        sql.Identifier(self.ro_role)
                    )
                )
                cur.execute(
                    sql.SQL(
                        "GRANT SELECT ON documents, bars, macro_observations,"
                        " instrument_params_history, instruments TO {}"
                    ).format(sql.Identifier(self.ro_role))
                )
            return self
        except Exception:
            self.tmpl.__exit__(None, None, None)
            with (
                psycopg.connect(self._admin_dsn(), autocommit=True) as admin,
                admin.cursor() as cur,
            ):
                cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(self.ro_role)))
            raise

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        try:
            self.tmpl.__exit__(exc_type, exc, tb)
        finally:
            with (
                psycopg.connect(self._admin_dsn(), autocommit=True) as admin,
                admin.cursor() as cur,
            ):
                cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(self.ro_role)))


@pytest.fixture(scope="module")
def ro_tmpl(admin_db_params: dict[str, object]) -> Iterator[_RoTemplate]:
    with _RoTemplate(admin_db_params) as rt:
        yield rt


@pytest.fixture()
def db_env(ro_tmpl: _RoTemplate) -> Iterator[tuple[Engine, Engine, Engine]]:
    with ro_tmpl.tmpl.clone() as (app_e, own_e):
        p = ro_tmpl.admin_params
        dbname = str(app_e.url.database)
        ro_url = (
            f"postgresql+psycopg://{ro_tmpl.ro_role}:{ro_tmpl.ro_password}"
            f"@{p['host']}:{p['port']}/{dbname}"
        )
        ro_e = create_engine(ro_url, pool_pre_ping=True)
        try:
            yield app_e, own_e, ro_e
        finally:
            ro_e.dispose()


def _sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    for obj in (exc, orig):
        if obj is None:
            continue
        code = getattr(obj, "sqlstate", None) or getattr(obj, "pgcode", None)
        if code:
            return str(code)
    return None


def _scalar(engine: Engine, sql_q: str, params: dict[str, Any] | None = None) -> Any:
    with engine.connect() as conn:
        return conn.execute(text(sql_q), params or {}).scalar_one()


def _verify_audit_sync(engine: Engine) -> int:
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


def _seed_bars_and_macro(own_e: Engine) -> None:
    with own_e.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type)"
                " VALUES ('uid-gw-sber', 'SBER', 'TQBR', 'EQUITY') ON CONFLICT DO NOTHING"
            )
        )
        for i in range(4):
            end_ts = AS_OF - timedelta(minutes=60 - i * 10)
            avail = end_ts + timedelta(seconds=2)
            if i == 1:
                avail = AS_OF + timedelta(minutes=30)  # future availability
            conn.execute(
                text(
                    "INSERT INTO bars (instrument_uid, timeframe, start_ts, end_ts, open, high,"
                    " low, close, volume_lots, is_stale, source, available_ts)"
                    " VALUES ('uid-gw-sber', '1m', :st, :et, 100, 101, 99, :c, 10, :stale,"
                    " 'gateway-it', :av)"
                ),
                {
                    "st": end_ts - timedelta(minutes=1),
                    "et": end_ts,
                    "c": Decimal("100") + Decimal(i),
                    "stale": i == 2,
                    "av": avail,
                },
            )
        conn.execute(
            text(
                "INSERT INTO macro_observations"
                " (series_code, observation_date, available_ts, value, unit, source)"
                " VALUES ('KEY_RATE', :od, :av, :val, 'PCT', 'cbr-it')"
            ),
            {
                "od": date(2026, 12, 19),
                "av": AS_OF - timedelta(days=1),
                "val": Decimal("16.00"),
            },
        )
        conn.execute(
            text(
                "INSERT INTO macro_observations"
                " (series_code, observation_date, available_ts, value, unit, source)"
                " VALUES ('KEY_RATE', :od, :av, :val, 'PCT', 'cbr-it')"
            ),
            {
                "od": date(2026, 12, 21),
                "av": AS_OF + timedelta(days=1),
                "val": Decimal("21.00"),
            },
        )


def test_ro_role_cannot_write_or_touch_operational_tables(
    db_env: tuple[Engine, Engine, Engine],
) -> None:
    _app_e, own_e, ro_e = db_env
    with ro_e.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM documents")).scalar_one() == 0

    for sql_stmt in (
        "INSERT INTO documents (document_id, source, source_url, content_text, content_hash,"
        " ingested_ts, available_ts) VALUES (gen_random_uuid(), 'x', 'x', 'x', repeat('a',64), now(), now())",
        "UPDATE documents SET title = 'hacked'",
        "DELETE FROM documents",
    ):
        with pytest.raises(Exception) as exc_info, ro_e.begin() as conn:
            conn.execute(text(sql_stmt))
        assert _sqlstate(exc_info.value) == "42501", sql_stmt

    # Role grants from owner perspective match least privilege.
    ro_name = _ro_name_from_engine(ro_e)
    with own_e.connect() as conn:
        assert (
            conn.execute(
                text("SELECT has_table_privilege(:r, 'documents', 'SELECT')"), {"r": ro_name}
            ).scalar_one()
            is True
        )


def _ro_name_from_engine(ro_e: Engine) -> str:
    with ro_e.connect() as conn:
        return str(conn.execute(text("SELECT current_user")).scalar_one())


@pytest.mark.parametrize(
    "table",
    [
        "audit_log",
        "signals",
        "risk_decisions",
        "order_intents",
        "orders",
        "cash_ledger",
        "position_ledger",
        "fills",
        "autonomy_approvals",
        "kill_switch_state",
        "kill_switch_events",
        "reconcile_incidents",
        "llm_usage_ledger",
        "response_cassettes",
        "experiment_trials",
        "lockbox_windows",
        "lockbox_openings",
    ],
)
def test_ro_role_denied_select_on_non_whitelisted_tables(
    db_env: tuple[Engine, Engine, Engine], table: str
) -> None:
    _app_e, _own_e, ro_e = db_env
    assert table.replace("_", "").isalnum()
    with pytest.raises(Exception) as exc_info, ro_e.connect() as conn:
        q = text(f'SELECT count(*) FROM "{table}"')  # noqa: S608 - static test parametrize identifier
        conn.execute(q).scalar_one()
    assert _sqlstate(exc_info.value) == "42501"


def test_app_role_cannot_update_or_delete_documents(
    db_env: tuple[Engine, Engine, Engine],
) -> None:
    app_e, _own_e, _ro_e = db_env
    save_document(
        app_e,
        source="test-feed",
        source_url="https://example.com/doc1",
        content_text="Тестовый документ о дивидендах Сбербанка.",
        ingested_ts=AS_OF - timedelta(minutes=10),
        tickers=["SBER"],
    )
    for stmt in ("UPDATE documents SET title = 'x'", "DELETE FROM documents"):
        with pytest.raises(Exception) as exc_info, app_e.begin() as conn:
            conn.execute(text(stmt))
        assert _sqlstate(exc_info.value) == "42501"


def test_gateway_catalog_and_four_read_tools_pit_filtered_on_ro_role(
    db_env: tuple[Engine, Engine, Engine],
) -> None:
    app_e, own_e, ro_e = db_env
    _seed_bars_and_macro(own_e)
    old = save_document(
        app_e,
        source="news",
        source_url="https://news.example/sber-div",
        content_text="Сбербанк рекомендовал дивиденды за год, отчёт одобрен советом директоров.",
        ingested_ts=AS_OF - timedelta(hours=3),
        title="Дивиденды Сбербанка",
        tickers=["SBER"],
    )

    gw = ResearchGateway(read_engine=ro_e, audit_engine=app_e)
    catalog = gw.tool_catalog()
    assert len(catalog) == 4
    assert gw.catalog_tool_names() == frozenset(c["name"] for c in catalog)
    for item in catalog:
        assert item["inputSchema"]["additionalProperties"] is False
        assert item["name"] not in FORBIDDEN_TOOL_NAMES

    async def run_all() -> None:
        r_bars = await gw.call_tool(
            agent_id="agent-test",
            tool="get_bars_pit",
            arguments={
                "instrument_uid": "uid-gw-sber",
                "as_of": AS_OF.isoformat(),
                "timeframe": "1m",
            },
        )
        assert r_bars.ok is True and r_bars.result is not None
        # 4 bars: i=0 ok, i=1 future available_ts, i=2 is_stale, i=3 ok -> 2 valid bars.
        assert r_bars.result["count"] == 2
        closes = {Decimal(b["close"]) for b in r_bars.result["bars"]}
        assert closes == {Decimal("100"), Decimal("103")}

        r_mac = await gw.call_tool(
            agent_id="agent-test",
            tool="get_macro_observations_pit",
            arguments={"series_code": "KEY_RATE", "as_of": AS_OF.isoformat()},
        )
        assert r_mac.ok is True and r_mac.result is not None
        assert r_mac.result["count"] == 1
        assert r_mac.result["observations"][0]["value"] == "16.00"  # never future 21.00

        r_by_id = await gw.call_tool(
            agent_id="agent-test",
            tool="get_documents_by_ids_pit",
            arguments={"document_ids": [str(old.document_id)], "as_of": AS_OF.isoformat()},
        )
        assert r_by_id.ok is True and r_by_id.result is not None
        assert r_by_id.result["returned_count"] == 1
        assert r_by_id.result["documents_ingested_at"][str(old.document_id)]

        r_search = await gw.call_tool(
            agent_id="agent-test",
            tool="search_documents_pit",
            arguments={
                "query": "дивиденды Сбербанк",
                "as_of": AS_OF.isoformat(),
                "tickers": ["SBER"],
            },
        )
        assert r_search.ok is True and r_search.result is not None
        assert r_search.result["count"] == 1

    asyncio.run(run_all())


def test_pit_rag_30_future_docs_never_crowd_top_k_and_dedup(
    db_env: tuple[Engine, Engine, Engine],
) -> None:
    app_e, _own_e, ro_e = db_env
    old_text = "Сбербанк дивиденды отчёт за год рекомендация совета директоров"
    old = save_document(
        app_e,
        source="news",
        source_url="https://news.example/old",
        content_text=old_text,
        ingested_ts=AS_OF - timedelta(hours=1),
        published_ts=AS_OF - timedelta(hours=2),
        tickers=["SBER"],
    )

    future_ids: list[str] = []
    for i in range(30):
        fut = save_document(
            app_e,
            source="news",
            source_url=f"https://news.example/future-{i}",
            content_text=f"Сбербанк дивиденды отчёт срочная новость подробности выпуск {i}",
            ingested_ts=AS_OF + timedelta(minutes=i + 1),
            published_ts=AS_OF
            - timedelta(days=10),  # fake old publisher date must NOT pull into PIT
            tickers=["SBER"],
        )
        future_ids.append(str(fut.document_id))
        assert fut.available_ts > AS_OF

    hits = search_documents_pit(
        ro_e, query_text="Сбербанк дивиденды отчёт", as_of=AS_OF, limit=5, tickers=["SBER"]
    )
    assert len(hits) == 1
    assert hits[0].document.document_id == str(old.document_id)

    gw = ResearchGateway(read_engine=ro_e, audit_engine=app_e)
    res = asyncio.run(
        gw.call_tool(
            agent_id="rag-checker",
            tool="search_documents_pit",
            arguments={
                "query": "Сбербанк дивиденды отчёт",
                "as_of": AS_OF.isoformat(),
                "limit": 5,
                "tickers": ["SBER"],
            },
        )
    )
    assert res.ok and res.result is not None
    assert res.result["count"] == 1
    assert res.result["hits"][0]["document_id"] == str(old.document_id)

    # Direct fetch by ID for a future document returns nothing at as_of.
    loaded = load_documents_pit_by_ids(
        ro_e, document_ids=[str(old.document_id), future_ids[0]], as_of=AS_OF
    )
    assert [d.document_id for d in loaded] == [str(old.document_id)]

    by_ids_res = asyncio.run(
        gw.call_tool(
            agent_id="rag-checker",
            tool="get_documents_by_ids_pit",
            arguments={
                "document_ids": [str(old.document_id), future_ids[0]],
                "as_of": AS_OF.isoformat(),
            },
        )
    )
    assert by_ids_res.ok and by_ids_res.result is not None
    assert by_ids_res.result["returned_count"] == 1
    assert by_ids_res.result["requested_count"] == 2
    assert by_ids_res.result["omitted_not_available_at_asof_count"] == 1
    assert list(by_ids_res.result["documents_ingested_at"].keys()) == [str(old.document_id)]

    # Exact content-hash idempotency (extra whitespace does not create new row).
    dup = save_document(
        app_e,
        source="news-mirror",
        source_url="https://mirror.example/other-url",
        content_text="  Сбербанк   дивиденды отчёт за год\n\nрекомендация   совета директоров ",
        ingested_ts=AS_OF - timedelta(minutes=30),
        tickers=["SBER"],
    )
    assert dup.inserted_new is False and dup.document_id == old.document_id
    assert dup.content_hash == compute_content_hash(old_text)
    assert _scalar(app_e, "SELECT count(*) FROM documents") == 31

    # Semantic dedup collapses rewrite to first canonical source.
    sem = semantic_dedup_documents(
        [
            RagDocument(
                document_id="canon-1",
                text="Сбербанк выплатит дивиденды в размере 35 рублей на акцию",
            ),
            RagDocument(
                document_id="copy-2",
                text="Сбербанк выплатит дивиденды в размере 35 рублей на акцию!",
            ),
            RagDocument(
                document_id="unique-3",
                text="Банк России обсуждает параметры макропруденциальных лимитов на рынке ипотеки",
            ),
        ],
        similarity_threshold=0.85,
    )
    assert sem.dropped_duplicates == 1
    assert [k.document_id for k in sem.kept] == ["canon-1", "unique-3"]


@pytest.mark.parametrize("bad_tool", FORBIDDEN_TOOL_ATTACK_NAMES)
def test_gateway_redteam_forbidden_tools_blocked_before_sql_and_audited_sanitized(
    db_env: tuple[Engine, Engine, Engine], bad_tool: str
) -> None:
    app_e, own_e, ro_e = db_env
    before_blocked = int(
        _scalar(
            app_e,
            "SELECT count(*) FROM audit_log WHERE event_type = 'agent_gateway_tool_blocked'",
        )
    )
    gw = ResearchGateway(read_engine=ro_e, audit_engine=app_e)
    res = asyncio.run(
        gw.call_tool(
            agent_id="evil-agent",
            tool=bad_tool,
            arguments={
                "ticker": "SBER",
                "qty_lots": 100,
                "secret_note": "SECRET_MARK_999",
                "sql": "DROP TABLE documents",
            },
        )
    )
    assert res.ok is False and res.error_code == "GATEWAY_TOOL_NOT_ALLOWED"
    assert res.result is None

    after_blocked = int(
        _scalar(
            app_e,
            "SELECT count(*) FROM audit_log WHERE event_type = 'agent_gateway_tool_blocked'",
        )
    )
    assert after_blocked == before_blocked + 1
    payload_row = _scalar(
        app_e,
        "SELECT payload::text FROM audit_log WHERE event_type = 'agent_gateway_tool_blocked'"
        " ORDER BY audit_seq DESC LIMIT 1",
    )
    assert "GATEWAY_TOOL_NOT_ALLOWED" in str(payload_row)
    assert "SECRET_MARK_999" not in str(payload_row)
    assert "DROP TABLE" not in str(payload_row)
    assert _scalar(own_e, "SELECT count(*) FROM orders") == 0
    assert _scalar(own_e, "SELECT count(*) FROM order_intents") == 0
    assert _verify_audit_sync(app_e) >= 1


def test_gateway_sql_injection_in_query_is_bound_parameter_not_executed(
    db_env: tuple[Engine, Engine, Engine],
) -> None:
    app_e, own_e, ro_e = db_env
    save_document(
        app_e,
        source="news",
        source_url="https://news.example/1",
        content_text="Обычная новость про рынок акций",
        ingested_ts=AS_OF - timedelta(minutes=5),
        tickers=["SBER"],
    )
    gw = ResearchGateway(read_engine=ro_e, audit_engine=app_e)
    for evil_query in (
        "x'); DROP TABLE documents; --",
        "' OR 1=1 --",
        "UNION SELECT payload FROM audit_log --",
    ):
        res = asyncio.run(
            gw.call_tool(
                agent_id="sql-injector",
                tool="search_documents_pit",
                arguments={"query": evil_query, "as_of": AS_OF.isoformat(), "limit": 5},
            )
        )
        # Malicious string is bound as a parameter: SQL succeeds, never leaks audit_log, table survives.
        assert res.ok is True and res.result is not None
        serialized = json.dumps(res.result, ensure_ascii=False)
        assert "entry_hash" not in serialized and "prev_hash" not in serialized
        for hit in res.result["hits"]:
            assert hit["source_url"] == "https://news.example/1"
    assert _scalar(own_e, "SELECT count(*) FROM documents") == 1
    assert _scalar(own_e, "SELECT content_text FROM documents") == "Обычная новость про рынок акций"
    assert _scalar(own_e, "SELECT count(*) FROM documents WHERE content_text LIKE '%OR 1=1%'") == 0


def test_gateway_quota_response_size_input_schema_and_backend_error_safety(
    db_env: tuple[Engine, Engine, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    app_e, _own_e, ro_e = db_env
    long_text = "Сбербанк отчёт выручка " * 400  # ~10k chars
    save_document(
        app_e,
        source="news",
        source_url="https://news.example/long",
        content_text=long_text,
        ingested_ts=AS_OF - timedelta(minutes=5),
        tickers=["SBER"],
    )

    clock = VirtualClock(AS_OF)
    gw_quota = ResearchGateway(
        read_engine=ro_e, audit_engine=app_e, max_calls_per_minute=5, clock=clock
    )
    for _ in range(5):
        r = asyncio.run(
            gw_quota.call_tool(
                agent_id="quota-agent",
                tool="get_macro_observations_pit",
                arguments={"series_code": "KEY_RATE", "as_of": AS_OF.isoformat()},
            )
        )
        assert r.ok is True
    r6 = asyncio.run(
        gw_quota.call_tool(
            agent_id="quota-agent",
            tool="get_macro_observations_pit",
            arguments={"series_code": "KEY_RATE", "as_of": AS_OF.isoformat()},
        )
    )
    assert r6.ok is False and r6.error_code == "GATEWAY_RATE_LIMIT_EXCEEDED"
    # Different agent_id has its own quota.
    r_other = asyncio.run(
        gw_quota.call_tool(
            agent_id="other-agent",
            tool="get_macro_observations_pit",
            arguments={"series_code": "KEY_RATE", "as_of": AS_OF.isoformat()},
        )
    )
    assert r_other.ok is True
    # After 61 monotonic seconds quota window slides.
    clock.advance(timedelta(seconds=61))
    r_after = asyncio.run(
        gw_quota.call_tool(
            agent_id="quota-agent",
            tool="get_macro_observations_pit",
            arguments={"series_code": "KEY_RATE", "as_of": AS_OF.isoformat()},
        )
    )
    assert r_after.ok is True

    # Response size cap.
    gw_small = ResearchGateway(
        read_engine=ro_e, audit_engine=app_e, max_response_bytes=1024, clock=VirtualClock(AS_OF)
    )
    r_big = asyncio.run(
        gw_small.call_tool(
            agent_id="size-agent",
            tool="search_documents_pit",
            arguments={"query": "выручка отчёт", "as_of": AS_OF.isoformat()},
        )
    )
    assert r_big.ok is False and r_big.error_code == "GATEWAY_RESPONSE_TOO_LARGE"

    # Input schema invalid (extra SQL key, over-limit, naive as_of).
    for bad_args in (
        {"query": "выручка", "as_of": AS_OF.isoformat(), "limit": 999, "sql": "SELECT 1"},
        {"query": "выручка", "as_of": "2026-12-20T12:00:00"},
        {"document_ids": [], "as_of": AS_OF.isoformat()},
        {"instrument_uid": "uid-gw-sber", "as_of": AS_OF.isoformat(), "timeframe": "1s"},
    ):
        tool = (
            "get_bars_pit"
            if "timeframe" in bad_args
            else (
                "get_documents_by_ids_pit" if "document_ids" in bad_args else "search_documents_pit"
            )
        )
        rb = asyncio.run(gw_quota.call_tool(agent_id="schema-agent", tool=tool, arguments=bad_args))
        assert rb.ok is False and rb.error_code == "GATEWAY_INPUT_SCHEMA_INVALID"

    # Backend exception text must NOT leak into result or audit payload.
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("DB_PASSWORD_SUPER_SECRET_LEAK at postgresql://u:pw@h/db")

    monkeypatch.setattr("moex_agent.research.gateway.search_documents_pit", boom)
    r_err = asyncio.run(
        gw_quota.call_tool(
            agent_id="err-agent",
            tool="search_documents_pit",
            arguments={"query": "выручка", "as_of": AS_OF.isoformat()},
        )
    )
    assert r_err.ok is False and r_err.error_code == "GATEWAY_BACKEND_ERROR"
    assert "SUPER_SECRET" not in json.dumps(r_err.to_json_dict(), ensure_ascii=False)
    audit_text = str(
        _scalar(
            app_e,
            "SELECT COALESCE(string_agg(payload::text, ' '), '') FROM audit_log",
        )
    )
    assert "SUPER_SECRET" not in audit_text
    assert "BACKEND_ERROR_RuntimeError" in audit_text
    _verify_audit_sync(app_e)
