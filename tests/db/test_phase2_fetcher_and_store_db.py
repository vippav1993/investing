from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from tests.db.recovery_alert_testkit import MigratedTemplate

from moex_agent.core.audit import verify_audit_chain
from moex_agent.core.time import VirtualClock
from moex_agent.research.documents_store import (
    compute_content_hash,
    load_documents_ingested_at_pit,
    load_documents_pit_by_ids,
    save_document,
    search_documents_pit,
)
from moex_agent.research.gateway import ResearchGateway
from moex_agent.research.pinned_http import PinnedHttpFetcher

pytestmark = pytest.mark.integration

T_NOW = datetime(2026, 12, 26, 15, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def tmpl(admin_db_params: dict[str, object]) -> Any:
    with MigratedTemplate(admin_db_params) as t:
        yield t


@pytest.fixture()
def app_e(tmpl: Any) -> Any:
    with tmpl.clone() as (app_engine, own_e):
        own_e.dispose()
        yield app_engine


class _Resp:
    def __init__(self, status: int, headers: list[tuple[bytes, bytes]], body: bytes) -> None:
        self.status = status
        self.headers = headers
        self._body = body
        self.closed = False

    async def aiter_stream(self) -> Any:
        mid = max(1, len(self._body) // 2)
        yield self._body[:mid]
        yield self._body[mid:]

    async def aclose(self) -> None:
        self.closed = True


class _Pool:
    scripted: ClassVar[list[_Resp]] = []
    instances: ClassVar[list[_Pool]] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.closed = False
        _Pool.instances.append(self)

    async def handle_async_request(self, req: Any) -> _Resp:
        assert _Pool.scripted
        return _Pool.scripted.pop(0)

    async def aclose(self) -> None:
        self.closed = True


def _script(monkeypatch: pytest.MonkeyPatch, resp: _Resp) -> None:
    _Pool.scripted = [resp]
    _Pool.instances = []
    monkeypatch.setattr("moex_agent.research.pinned_http.httpcore.AsyncConnectionPool", _Pool)


def test_fetch_and_persist_writes_cassette_and_document_atomically_and_idempotently(
    app_e: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = (
        "Выручка по МСФО за квартал выросла до 900 млрд руб, чистая прибыль составила 210 млрд руб."
    ).encode()
    hdrs = [
        (b"content-length", str(len(body)).encode()),
        (b"content-type", b"text/plain; charset=utf-8"),
    ]

    fetcher = PinnedHttpFetcher(
        allowed_domains=frozenset({"allowed.example.com"}),
        timeout_seconds=5.0,
        resolver=lambda _h: ["93.184.216.34"],
        clock=VirtualClock(T_NOW),
    )
    url = "https://allowed.example.com/reports/q4"

    _script(monkeypatch, _Resp(200, hdrs, body))
    res1 = asyncio.run(
        fetcher.fetch_and_persist(
            app_e, url=url, source="iss-news-it", tickers=("SBER",), publisher="TestWire"
        )
    )
    assert res1.status_code == 200 and res1.document is not None
    assert res1.document.inserted_new is True and res1.cassette_id is not None
    assert res1.pinned_ips_per_hop == ["93.184.216.34"]
    assert all(p.closed for p in _Pool.instances)

    # Repeat exact fetch -> cassette ON CONFLICT DO NOTHING and document content_hash dedup.
    _script(monkeypatch, _Resp(200, hdrs, body))
    res2 = asyncio.run(
        fetcher.fetch_and_persist(app_e, url=url, source="iss-news-it", tickers=("SBER",))
    )
    assert res2.document is not None and res2.document.inserted_new is False
    assert res2.document.document_id == res1.document.document_id

    # Non-2xx -> raw cassette recorded, documents table NOT polluted.
    err_body = b"Not Found on upstream"
    _script(
        monkeypatch,
        _Resp(
            404,
            [(b"content-length", str(len(err_body)).encode()), (b"content-type", b"text/plain")],
            err_body,
        ),
    )
    res404 = asyncio.run(
        fetcher.fetch_and_persist(
            app_e, url="https://allowed.example.com/missing", source="iss-news-it"
        )
    )
    assert res404.status_code == 404 and res404.document is None

    with app_e.connect() as conn:
        n_docs = int(conn.execute(text("SELECT count(*) FROM documents")).scalar_one())
        n_cass = int(
            conn.execute(
                text("SELECT count(*) FROM response_cassettes WHERE kind = 'HTTP_NEWS'")
            ).scalar_one()
        )
        doc_trust = conn.execute(text("SELECT trust_level FROM documents")).scalar_one()
        meta_cass = conn.execute(
            text("SELECT metadata->>'cassette_id' FROM documents")
        ).scalar_one()
        req_meta = conn.execute(
            text(
                "SELECT request_meta::text FROM response_cassettes WHERE kind = 'HTTP_NEWS'"
                " ORDER BY response_status LIMIT 1"
            )
        ).scalar_one()
    assert n_docs == 1 and n_cass == 2
    assert doc_trust == "EXTERNAL_UNTRUSTED"
    assert meta_cass == res1.cassette_id
    assert '"pinned_ips": ["93.184.216.34"]' in str(req_meta)
    assert "Authorization" not in str(req_meta) and "token" not in str(req_meta).lower()


def test_documents_store_pit_helpers_and_input_guards(app_e: Engine) -> None:
    for bad_txt in ("", "   \n\t  "):
        with pytest.raises(ValueError):
            compute_content_hash(bad_txt)

    assert load_documents_pit_by_ids(app_e, document_ids=[], as_of=T_NOW) == []
    assert load_documents_ingested_at_pit(app_e, document_ids=[], as_of=T_NOW) == {}
    with pytest.raises(ValueError):
        load_documents_pit_by_ids(app_e, document_ids=["not-a-uuid"], as_of=T_NOW)

    d1 = save_document(
        app_e,
        source="s1",
        source_url="https://example.com/1",
        content_text="Дивиденды Сбербанка по итогам года одобрены",
        ingested_ts=T_NOW - timedelta(minutes=10),
        tickers=["SBER", "sber"],
    )
    save_document(
        app_e,
        source="s2",
        source_url="https://example.com/2",
        content_text="Дивиденды Газпрома обсуждаются наблюдательным советом",
        ingested_ts=T_NOW - timedelta(minutes=8),
        tickers=["GAZP"],
    )
    assert d1.inserted_new is True

    ing_map = load_documents_ingested_at_pit(app_e, document_ids=[str(d1.document_id)], as_of=T_NOW)
    assert list(ing_map.keys()) == [str(d1.document_id)]
    assert ing_map[str(d1.document_id)].tzinfo is not None
    # Before ingest time PIT returns nothing.
    assert (
        load_documents_ingested_at_pit(
            app_e,
            document_ids=[str(d1.document_id)],
            as_of=T_NOW - timedelta(hours=1),
        )
        == {}
    )

    hits_sber = search_documents_pit(
        app_e, query_text="дивиденды", as_of=T_NOW, limit=10, tickers=["SBER"]
    )
    assert len(hits_sber) == 1 and hits_sber[0].document.tickers == ("SBER",)
    assert hits_sber[0].score > 0

    hits_no_tickers = search_documents_pit(
        app_e, query_text="дивиденды", as_of=T_NOW, limit=10, tickers=()
    )
    assert len(hits_no_tickers) == 2

    with pytest.raises(ValueError):
        search_documents_pit(app_e, query_text="x", as_of=T_NOW, limit=0)
    with pytest.raises(ValueError):
        search_documents_pit(app_e, query_text="x", as_of=T_NOW, limit=51)


def test_gateway_timeout_and_init_validation_on_db(
    app_e: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError):
        ResearchGateway(read_engine=app_e, audit_engine=app_e, max_calls_per_minute=0)
    with pytest.raises(ValueError):
        ResearchGateway(read_engine=app_e, audit_engine=app_e, tool_timeout_seconds=0)
    with pytest.raises(ValueError):
        ResearchGateway(read_engine=app_e, audit_engine=app_e, max_response_bytes=10)

    gw = ResearchGateway(read_engine=app_e, audit_engine=app_e, tool_timeout_seconds=0.05)

    async def slow_handler(*a: Any, **kw: Any) -> Any:
        await asyncio.sleep(2.0)
        return {}

    monkeypatch.setattr(gw, "_run_handler", slow_handler)
    res = asyncio.run(
        gw.call_tool(
            agent_id="slow-agent",
            tool="get_macro_observations_pit",
            arguments={"series_code": "KEY_RATE", "as_of": T_NOW.isoformat()},
        )
    )
    assert res.ok is False and res.error_code == "GATEWAY_TOOL_TIMEOUT"
    assert res.duration_ms >= 0

    with app_e.connect() as conn:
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
    assert any(r[2] == "agent_gateway_tool_blocked" for r in rows)
