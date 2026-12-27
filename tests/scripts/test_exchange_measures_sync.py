from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from scripts.sync_moex_exchange_measures import (
    SOURCE_TAG,
    build_notice_document_row,
    fetch_notice_list,
    html_to_plain_text,
    main,
    notice_body_priority,
    notice_document_id,
    parse_moscow_ts,
    pg_text_array_literal,
)


def test_cli_requires_database_url_env(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    rc = main([])
    assert rc == 2
    err = capsys.readouterr().err
    assert "DATABASE_URL" in err


def test_html_to_plain_and_msk_ts_conversion() -> None:
    txt = html_to_plain_text("<p>Торги <b>SBER</b>&nbsp;приостановлены</p><p>ISIN RU0009029540</p>")
    assert txt == "Торги SBER приостановлены ISIN RU0009029540"

    ts = parse_moscow_ts("2026-12-26 00:15:07")
    assert ts == datetime(2026, 12, 25, 21, 15, 7, tzinfo=UTC)
    assert parse_moscow_ts("2026-12-25T21:15:07Z") == datetime(2026, 12, 25, 21, 15, 7, tzinfo=UTC)
    assert parse_moscow_ts("bad-date") is None and parse_moscow_ts(None) is None


def test_notice_body_priority_ordering() -> None:
    p_disc = notice_body_priority("О проведении дискретного аукциона", [])
    p_halt = notice_body_priority("Приостановление торгов ценными бумагами", [])
    p_destab = notice_body_priority("Меры против дестабилизации цен", [])
    p_list = notice_body_priority("Изменение листинга ценной бумаги", [])
    p_risk = notice_body_priority("Изменение ставок риска", [])
    p_other_t = notice_body_priority("Общее уведомление по SBER", ["SBER"])
    p_other_none = notice_body_priority("Общее уведомление биржи", [])
    assert p_disc < p_halt < p_destab < p_list < p_risk < p_other_t < p_other_none


def test_pg_text_array_literal_safety() -> None:
    lit = pg_text_array_literal(["SBER", "lkoh", 'BAD"); DROP TABLE--', "", "T"])
    assert lit == "{SBER,LKOH,T}"


def test_build_notice_document_row_metadata_and_hash() -> None:
    now_u = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    pub_u = datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
    many = ["SBER"] + [f"T{i}" for i in range(16)]
    row = build_notice_document_row(
        notice_id=107525,
        title="Об изменении дополнительных мер по противодействию дестабилизации цен для FIXR",
        source_url="https://www.moex.com/n107525",
        pub_utc=pub_u,
        now_utc=now_u,
        body_text="Корректировка расчётной цены в связи с дивидендом FIXR",
        body_fetched=True,
        tickers=many,
    )
    assert row["source"] == SOURCE_TAG and row["trust_level"] == "EXTERNAL_UNTRUSTED"
    assert len(row["content_hash"]) == 64
    int(row["content_hash"], 16)
    meta = json.loads(row["meta_json"])
    assert meta["category"] == "destabilization_measures"
    assert meta["dividend_price_adjustment"] is True
    assert meta["weight_effective"] == str(Decimal("3") * Decimal("0.15"))
    assert row["document_id"] == notice_document_id(107525)


class _FakeIssClient:
    def __init__(self, pages: dict[int, list[dict[str, Any]]]) -> None:
        self.pages = pages
        self.calls: list[int] = []

    def get_body(self, path: str, params: dict[str, Any] | None = None) -> tuple[bytes, str]:
        assert path == "/iss/sitenews.json"
        start = int((params or {}).get("start", 0))
        self.calls.append(start)
        rows = self.pages.get(start, [])
        payload = {
            "sitenews": {
                "columns": ["id", "tag", "title", "published_at", "modified_at"],
                "data": [
                    [r["id"], "test", r["title"], r["published_at"], r["published_at"]]
                    for r in rows
                ],
            }
        }
        return json.dumps(payload).encode("utf-8"), "application/json"


def test_fetch_notice_list_stops_when_older_than_cutoff() -> None:
    now_u = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    p0 = [
        {"id": 1, "title": "Свежее 1", "published_at": "2026-12-27 11:00:00"},
        {"id": 2, "title": "Свежее 2", "published_at": "2026-12-26 11:00:00"},
    ]
    # Page of 2 rows (in tests list_pages len=2 increments start by len(rows)=2)
    p1 = [{"id": 3, "title": "Старое за пределами окна", "published_at": "2026-12-20 11:00:00"}]
    cli = _FakeIssClient({0: p0, 2: p1})
    rows, pages = fetch_notice_list(cli, now_utc=now_u, list_days_back=3)
    assert pages == 2 and len(rows) == 3
    assert cli.calls == [0, 2]
