from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from moex_agent.core.enums import SessionProfileName
from moex_agent.data.iss import (
    IndexWeightRow,
    IssCalendarPayload,
    IssProtocolError,
    iter_iss_pages,
    normalize_iss_currency,
    parse_calendar_stock_response,
    parse_index_weight_rows,
    parse_iss_block,
    session_profile_for_interval,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "iss"


def test_calendar_fixture_date_overrides_win_over_weekday_timetable() -> None:
    raw = (FIXTURES / "calendars_stock.json").read_bytes()
    cal = parse_calendar_stock_response(raw, "application/json; charset=utf-8")
    assert len(cal.timetable) == 7
    assert len(cal.dailytable) >= 70
    sunday_tt = [r for r in cal.timetable if r.week_day == 7]
    assert sunday_tt and sunday_tt[0].is_work_day is True

    assert date(2025, 11, 1).weekday() == 5
    assert cal.is_work_day_on(date(2025, 11, 1)) is True
    assert date(2026, 12, 31).weekday() == 3
    assert cal.is_work_day_on(date(2026, 12, 31)) is False
    assert cal.is_work_day_on(date(2026, 11, 29)) is False

    d_unknown = date(2027, 6, 15)
    assert d_unknown not in {r.date for r in cal.dailytable}
    assert cal.is_work_day_on(d_unknown) is True
    empty_cal = IssCalendarPayload(timetable=(), dailytable=())
    assert empty_cal.is_work_day_on(date(2026, 12, 24)) is None


def test_real_multipage_cursor_pagination_returns_all_44_imoex_rows() -> None:
    pages = {s: (FIXTURES / f"imoex_analytics_start{s}.json").read_bytes() for s in (0, 20, 40)}
    calls: list[int] = []

    def fetch(start: int) -> tuple[bytes, str]:
        calls.append(start)
        return pages[start], "application/json; charset=utf-8"

    rows = list(iter_iss_pages(fetch, block_name="analytics", cursor_block_name="analytics.cursor"))
    assert calls == [0, 20, 40]
    assert len(rows) == 44
    models = [IndexWeightRow.model_validate(r) for r in rows]
    assert sum(m.weight for m in models) == pytest.approx(Decimal("100"), abs=Decimal("1.5"))
    assert all(m.weight >= 0 and m.indexid == "IMOEX" for m in models)


def test_parse_index_weight_rows_filter_session() -> None:
    p0 = (FIXTURES / "imoex_analytics_start0.json").read_bytes()
    assert len(parse_index_weight_rows(p0, "application/json", tradingsession=1)) == 20
    assert len(parse_index_weight_rows(p0, "application/json", tradingsession=2)) == 0
    assert len(parse_index_weight_rows(p0, "application/json", tradingsession=None)) == 20


def test_pagination_single_page_without_cursor_and_stuck_guard() -> None:
    single = {"securities": {"columns": ["SECID", "LOTSIZE"], "data": [["SBER", 1], ["GAZP", 10]]}}
    body = json.dumps(single).encode()
    calls: list[int] = []

    def fetch_one(start: int) -> tuple[bytes, str]:
        calls.append(start)
        return body, "application/json"

    got = list(iter_iss_pages(fetch_one, block_name="securities"))
    assert [r["SECID"] for r in got] == ["SBER", "GAZP"]
    assert calls == [0]

    def stuck_fetch(start: int) -> tuple[bytes, str]:
        page = {
            "analytics": {"columns": ["ticker"], "data": [["AAA"], ["BBB"]]},
            "analytics.cursor": {
                "columns": ["INDEX", "TOTAL", "PAGESIZE"],
                "data": [[0, 40, 20]],
            },
        }
        return json.dumps(page).encode(), "application/json"

    with pytest.raises(IssProtocolError) as ei:
        list(iter_iss_pages(stuck_fetch, block_name="analytics"))
    assert ei.value.code == "CURSOR_NOT_ADVANCING"

    with pytest.raises(IssProtocolError) as em:
        list(
            iter_iss_pages(
                lambda s: (
                    (FIXTURES / "imoex_analytics_start0.json").read_bytes(),
                    "application/json",
                ),
                block_name="analytics",
                max_pages=1,
            )
        )
    assert em.value.code == "ISS_MAX_PAGES_EXCEEDED"


def test_soft_404_html_and_malformed_payloads_rejected() -> None:
    html = b"<!DOCTYPE html><html><body>Page not found</body></html>"
    with pytest.raises(IssProtocolError) as e1:
        parse_iss_block(html, "text/html", "analytics")
    assert e1.value.code == "ISS_NON_JSON_CONTENT_TYPE"
    with pytest.raises(IssProtocolError) as e2:
        parse_iss_block(html, "application/json", "analytics")
    assert e2.value.code == "ISS_HTML_BODY"
    with pytest.raises(IssProtocolError) as e3:
        parse_iss_block(b"{not json", "application/json", "analytics")
    assert e3.value.code == "ISS_JSON_DECODE_FAILED"
    with pytest.raises(IssProtocolError) as e4:
        parse_iss_block(b"[1,2,3]", "application/json", "analytics")
    assert e4.value.code == "ISS_ROOT_NOT_OBJECT"
    with pytest.raises(IssProtocolError) as e5:
        parse_iss_block(b'{"other": {}}', "application/json", "analytics")
    assert e5.value.code == "ISS_BLOCK_MISSING"
    with pytest.raises(IssProtocolError) as e6:
        parse_iss_block(
            b'{"analytics": {"columns": "bad", "data": []}}', "application/json", "analytics"
        )
    assert e6.value.code == "ISS_BLOCK_MALFORMED"
    with pytest.raises(IssProtocolError) as e7:
        parse_iss_block(
            b'{"analytics": {"columns": ["a", "b"], "data": [[1]]}}',
            "application/json",
            "analytics",
        )
    assert e7.value.code == "ISS_ROW_WIDTH_MISMATCH"


def test_survivorship_free_index_composition_2020_vs_2026_fixtures() -> None:
    raw_2020 = (FIXTURES / "imoex_tickers_2020-01-10_p0.json").read_bytes()
    rows_2020 = parse_iss_block(raw_2020, "application/json", "tickers")
    tickers_2020 = {r["ticker"] for r in rows_2020}
    assert len(tickers_2020) == 39
    assert {"FIVE", "DSKY"} <= tickers_2020

    all_2026: list[str] = []
    for s in (0, 20, 40):
        body = (FIXTURES / f"imoex_analytics_start{s}.json").read_bytes()
        all_2026.extend(
            r.ticker for r in parse_index_weight_rows(body, "application/json", tradingsession=1)
        )
    assert len(all_2026) == 44
    assert "FIVE" not in all_2026 and "DSKY" not in all_2026
    assert "SBER" in tickers_2020 and "SBER" in all_2026


def test_currency_normalization_and_session_interval_mapping() -> None:
    assert normalize_iss_currency("SUR") == "RUB"
    assert normalize_iss_currency("sur ") == "RUB"
    assert normalize_iss_currency("USD") == "USD"
    assert normalize_iss_currency("CNY") == "CNY"
    assert normalize_iss_currency(None) is None

    assert session_profile_for_interval("weekend_session", False) is SessionProfileName.WEEKEND
    assert session_profile_for_interval("main_session", True) is SessionProfileName.WEEKEND
    assert session_profile_for_interval("main_session", False) is SessionProfileName.MAIN
    assert session_profile_for_interval("core", False) is SessionProfileName.MAIN
    assert session_profile_for_interval("morning_session", False) is SessionProfileName.MORNING
    assert session_profile_for_interval("evening_session", False) is SessionProfileName.EVENING
    assert session_profile_for_interval("clearing_session", False) is None
    assert session_profile_for_interval("oa_booking", False) is None
    assert session_profile_for_interval("oa_pricing", False) is None
