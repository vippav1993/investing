from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from moex_agent.data.iss import IssProtocolError
from moex_agent.data.iss_phase1 import (
    IssHttpClient,
    parse_daily_history_rows,
    parse_rusfar_current,
    parse_rusfar_history,
    parse_security_specs,
    settlement_working_dates_from_overrides,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "iss"
T0 = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def test_specs_history_and_rusfar_rules() -> None:
    payload = json.loads((FIXTURES / "sber_tqbr_securities.json").read_text(encoding="utf-8"))
    specs_raw = payload["securities"]["data"]
    columns = payload["securities"]["columns"]
    rows = [dict(zip(columns, r, strict=True)) for r in specs_raw]
    specs = parse_security_specs(rows, available_ts=T0, board_id="TQBR")
    assert specs[0].lot_size == 1 and specs[0].min_price_increment == Decimal("0.01")
    assert specs[0].currency == "RUB" and specs[0].settledate == date(2026, 12, 25)

    history = [
        {
            "SECID": "SBER",
            "BOARDID": "TQBR",
            "TRADE_SESSION_DATE": "2026-12-23",
            "TRADINGSESSION": 1,
            "OPEN": "100",
            "HIGH": "103",
            "LOW": "99",
            "CLOSE": "102",
            "VOLUME": 15,
        },
        {
            "SECID": "SBER",
            "BOARDID": "TQBR",
            "TRADE_SESSION_DATE": "2026-12-23",
            "TRADINGSESSION": 3,
            "OPEN": "1",
            "HIGH": "3",
            "LOW": "1",
            "CLOSE": "2",
            "VOLUME": 100,
        },
    ]
    daily = parse_daily_history_rows(history)
    assert len(daily) == 1 and daily[0].volume_shares == 15
    event = daily[0].to_bar_event(
        instrument_uid="uid-1",
        ticker="SBER",
        class_code="TQBR",
        lot_size=10,
        start_ts=T0 - timedelta(hours=10),
        end_ts=T0 - timedelta(hours=1),
        feed_delay_ms=1000,
        ingest_seq=5,
        mono_ns=1000,
    )
    assert event.volume_lots == 1 and not event.is_stale and event.available_ts == event.recv_ts
    zero = (
        daily[0]
        .model_copy(update={"volume_shares": 5})
        .to_bar_event(
            instrument_uid="uid-1",
            ticker="SBER",
            class_code="TQBR",
            lot_size=10,
            start_ts=T0 - timedelta(hours=10),
            end_ts=T0 - timedelta(hours=1),
            feed_delay_ms=0,
            ingest_seq=6,
            mono_ns=1001,
        )
    )
    assert zero.volume_lots == 0 and zero.is_stale

    rusfar_rows = [
        {"SECID": "RUSFAR", "BOARDID": "MMIX", "TRADEDATE": "2026-12-23", "CLOSE": 13.75},
        {"SECID": "RUSFAR1M", "BOARDID": "MMIX", "TRADEDATE": "2026-12-23", "CLOSE": 14},
        {"SECID": "RUSFAR", "BOARDID": "OTHER", "TRADEDATE": "2026-12-23", "CLOSE": 99},
    ]
    rates = parse_rusfar_history(rusfar_rows, available_ts_for_day=lambda d: T0)
    assert len(rates) == 1 and rates[0].rate_percent == Decimal("13.75")
    current = parse_rusfar_current(
        [
            {
                "SECID": "RUSFAR",
                "BOARDID": "MMIX",
                "TRADEDATE": "2026-12-24",
                "CURRENTVALUE": 13.8,
                "SYSTIME": "2026-12-24 15:30:00",
            }
        ],
        received_at=T0,
    )
    assert (
        current.rate_percent == Decimal("13.8")
        and current.field_source == "marketdata.CURRENTVALUE"
    )


def test_settlement_calendar_uses_overrides_and_explicit_working_dates() -> None:
    rows = [
        {"tradedate": "2026-12-25", "currencyid": "RUB", "stock_market": 0},
        {"tradedate": "2026-12-28", "currencyid": "USD", "stock_market": 0},
    ]
    base = [date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 28), date(2026, 12, 29)]
    calendar = settlement_working_dates_from_overrides(
        rows, base_working_dates=base, currency_id="RUB"
    )
    assert calendar.add_settlement_days(date(2026, 12, 24)) == date(2026, 12, 28)
    assert calendar.add_settlement_days(date(2026, 12, 24), 2) == date(2026, 12, 29)
    assert not calendar.is_settlement_day(date(2026, 12, 25))
    with pytest.raises(ValueError):
        calendar.add_settlement_days(date(2026, 12, 24), -1)


def test_http_client_strict_content_type_redirect_and_size() -> None:
    cal = (FIXTURES / "calendars_stock.json").read_bytes()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        path = request.url.path
        if path.endswith("calendars.json"):
            return httpx.Response(
                200, content=cal, headers={"content-type": "application/json; charset=utf-8"}
            )
        if path.endswith("redirect.json"):
            return httpx.Response(302, headers={"location": "https://evil.example/"})
        if path.endswith("soft.json"):
            return httpx.Response(
                200, content=b"<html>soft404</html>", headers={"content-type": "text/html"}
            )
        return httpx.Response(200, content=b"{}", headers={"content-type": "application/json"})

    http_client = httpx.Client(
        base_url="https://iss.moex.com/iss",
        transport=httpx.MockTransport(handler),
    )
    with IssHttpClient(client=http_client) as client:
        parsed = client.fetch_calendar()
        assert len(parsed.dailytable) > 0
        with pytest.raises(IssProtocolError, match="ISS_REDIRECT_FORBIDDEN"):
            client.get_body("/iss/redirect.json")
        with pytest.raises(IssProtocolError, match="ISS_NON_JSON_CONTENT_TYPE"):
            body, ct = client.get_body("/iss/soft.json")
            from moex_agent.data.iss import parse_iss_block

            parse_iss_block(body, ct, "x")
        with pytest.raises(IssProtocolError, match="ISS_PATH_FORBIDDEN"):
            client.get_body("/iss/../secret.json")
    assert any("engines/stock/calendars.json" in url for url in seen)


def test_http_client_real_iss_url_tradingsession_and_trade_date_fallback() -> None:
    seen: list[tuple[str, str, dict[str, str]]] = []
    history_payload = {
        "history": {
            "columns": [
                "SECID",
                "BOARDID",
                "TRADEDATE",
                "TRADE_SESSION_DATE",
                "TRADINGSESSION",
                "OPEN",
                "HIGH",
                "LOW",
                "CLOSE",
                "VOLUME",
                "CURRENCYID",
            ],
            "data": [
                [
                    "SBER",
                    "TQBR",
                    "2025-01-06",
                    None,
                    1,
                    270.88,
                    274.41,
                    270.07,
                    274.37,
                    28454750,
                    "SUR",
                ],
                ["SBER", "TQBR", "2025-01-07", None, 1, None, None, None, None, 0, "SUR"],
                ["SBER", "TQBR", "2025-01-06", None, 3, 1.0, 3.0, 1.0, 2.0, 100, "SUR"],
            ],
        },
        "history.cursor": {
            "columns": ["INDEX", "TOTAL", "PAGESIZE"],
            "data": [[0, 3, 100]],
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, str(request.url), dict(request.url.params)))
        assert not request.url.path.startswith("/iss/iss/")
        if request.url.path.endswith("SBER.json"):
            return httpx.Response(
                200,
                content=json.dumps(history_payload).encode("utf-8"),
                headers={"content-type": "application/json; charset=utf-8"},
            )
        return httpx.Response(
            200, content=b'{"ok":true}', headers={"content-type": "application/json"}
        )

    hc = httpx.Client(
        base_url="https://iss.moex.com/iss",
        transport=httpx.MockTransport(handler),
    )
    with IssHttpClient(client=hc) as client:
        body, _ct = client.get_body("/iss/engines/stock/calendars.json")
        assert json.loads(body) == {"ok": True}
        bars = client.fetch_daily_history(
            board_id="TQBR",
            ticker="SBER",
            from_date=date(2025, 1, 6),
            till_date=date(2025, 1, 10),
        )
        assert len(bars) == 1
        assert bars[0].trade_session_date == date(2025, 1, 6)
        assert bars[0].volume_shares == 28454750
        assert bars[0].close == Decimal("274.37")
        for bad in ("/iss/a\\b.json", "/iss/a.json?x=1", "/iss/a.json#frag"):
            with pytest.raises(IssProtocolError, match="ISS_PATH_FORBIDDEN"):
                client.get_body(bad)

    assert seen[0][0] == "/iss/engines/stock/calendars.json"
    assert seen[0][1].startswith("https://iss.moex.com/iss/engines/stock/calendars.json")
    assert seen[1][0] == (
        "/iss/history/engines/stock/markets/shares/boards/TQBR/securities/SBER.json"
    )
    assert seen[1][2].get("tradingsession") == "1"

    rows = [
        {
            "SECID": "SBER",
            "BOARDID": "TQBR",
            "TRADEDATE": "2025-01-06",
            "TRADE_SESSION_DATE": "2025-01-07",
            "TRADINGSESSION": 1,
            "OPEN": "100",
            "HIGH": "101",
            "LOW": "99",
            "CLOSE": "100.5",
            "VOLUME": "10",
        }
    ]
    out = parse_daily_history_rows(rows)
    assert out[0].trade_session_date == date(2025, 1, 7)
    bad_row = dict(rows[0], TRADE_SESSION_DATE=None, TRADEDATE=None)
    with pytest.raises(ValueError, match="missing both TRADE_SESSION_DATE and TRADEDATE"):
        parse_daily_history_rows([bad_row])
