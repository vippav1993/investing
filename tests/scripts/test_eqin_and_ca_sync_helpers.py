from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal

import pytest
from scripts.sync_corporate_actions import quotation_to_decimal, timestamp_utc_date
from scripts.sync_daily_iss_bars import (
    adv20_turnover_from_history,
    fetch_all_iss_history_rows,
    select_eqin_candidates,
)


def test_select_eqin_candidates_excludes_etfs_funds_and_inactive() -> None:
    securities = [
        {"SECID": "EQBIG", "INSTRID": "EQIN", "STATUS": "A"},
        {"SECID": "LQDT", "INSTRID": "IFTF", "STATUS": "A"},  # money-market fund
        {"SECID": "SBMM", "INSTRID": "IFTF", "STATUS": "A"},  # money-market fund
        {"SECID": "EQMX", "INSTRID": "IFAY", "STATUS": "A"},  # ETF fund type
        {"SECID": "FNDX", "INSTRID": "IFA1", "STATUS": "A"},  # fund type
        {"SECID": "PAUSE", "INSTRID": "EQIN", "STATUS": "S"},  # not active status
        {"SECID": "EQMID", "INSTRID": "EQIN", "STATUS": "A"},
    ]
    marketdata = [
        {"SECID": "LQDT", "VALTODAY": 99999999999},
        {"SECID": "SBMM", "VALTODAY": 88888888888},
        {"SECID": "EQMX", "VALTODAY": 77777777777},
        {"SECID": "EQBIG", "VALTODAY": 500000000},
        {"SECID": "EQMID", "VALTODAY": 200000000},
        {"SECID": "PAUSE", "VALTODAY": 600000000},
    ]
    chosen = select_eqin_candidates(securities, marketdata, prefilter_n=10)
    assert chosen == ["EQBIG", "EQMID"]
    assert select_eqin_candidates(securities, marketdata, prefilter_n=1) == ["EQBIG"]
    assert select_eqin_candidates(securities, marketdata, prefilter_n=0) == []


def test_adv20_turnover_from_history_skips_suspensions_and_sessions_other_than_1() -> None:
    rows: list[dict[str, object]] = []
    # 25 main sessions with VALUE 100m, plus 5 suspension rows (CLOSE None, VALUE 0) and evening rows (TRADINGSESSION=3)
    for i in range(25):
        rows.append(
            {
                "TRADEDATE": f"2026-11-{i + 1:02d}" if i < 9 else f"2026-12-{i - 8:02d}",
                "TRADE_SESSION_DATE": None,
                "TRADINGSESSION": 1,
                "CLOSE": 100.0,
                "VALUE": 100_000_000,
            }
        )
    # Explicit clean ordered dates so sorting is well-defined
    rows = []
    from datetime import timedelta

    d0 = date(2026, 11, 1)
    for i in range(25):
        d = d0 + timedelta(days=i)
        rows.append(
            {
                "TRADEDATE": d.isoformat(),
                "TRADE_SESSION_DATE": d.isoformat(),
                "TRADINGSESSION": 1,
                "CLOSE": 100.0,
                "VALUE": 100_000_000 + i * 1_000_000,
            }
        )
    rows.extend(
        [
            {"TRADEDATE": "2026-12-10", "TRADINGSESSION": 1, "CLOSE": None, "VALUE": 0},
            {"TRADEDATE": "2026-12-11", "TRADINGSESSION": 3, "CLOSE": 101.0, "VALUE": 999_999_999},
        ]
    )
    adv, value_map = adv20_turnover_from_history(rows)
    assert adv is not None
    # Last 20 valid main-session rows are i=5..24 -> VALUE = 105m .. 124m mean = 114.5m
    assert adv == Decimal("114500000")
    assert Decimal("999999999") not in value_map.values()
    # Only 5 valid sessions -> adv None (fewer than 10)
    few_adv, _ = adv20_turnover_from_history(rows[:5])
    assert few_adv is None


def test_fetch_all_iss_history_rows_manual_offset_without_cursor() -> None:
    # Simulate ISS sessions/5 behavior: 142 total rows, no history.cursor block, pages of 100 and 42.
    page1 = [
        {"TRADEDATE": f"2025-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}", "CLOSE": 10.0}
        for i in range(100)
    ]
    page2 = [
        {"TRADEDATE": f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}", "CLOSE": 11.0}
        for i in range(42)
    ]
    calls: list[dict[str, object]] = []

    class FakeClient:
        def get_body(self, path: str, params: dict[str, object]) -> tuple[bytes, str]:
            calls.append(dict(params))
            start = int(params["start"])
            rows = (page1 + page2)[start : start + 100]
            cols = ["TRADEDATE", "CLOSE"]
            data = [[r["TRADEDATE"], r["CLOSE"]] for r in rows]
            body = json.dumps({"history": {"columns": cols, "data": data}}).encode("utf-8")
            return body, "application/json; charset=utf-8"

    out = fetch_all_iss_history_rows(FakeClient(), "/iss/test.json", {"from": "2025-01-01"})  # type: ignore[arg-type]
    assert len(out) == 142
    assert len(calls) == 2 and calls[0]["start"] == 0 and calls[1]["start"] == 100
    assert "history.cursor" not in json.dumps(calls)


def test_quotation_to_decimal_and_timestamp_date() -> None:
    assert quotation_to_decimal(535, 0) == Decimal("535")
    assert quotation_to_decimal(0, 100000000) == Decimal("0.1")
    assert quotation_to_decimal(37, 640000000) == Decimal("37.64")

    class FakeTs:
        seconds = 1767225600  # 2026-01-01 00:00:00 UTC

        def ToDatetime(self, tzinfo: object = None) -> datetime:  # noqa: N802 - protobuf API name
            return datetime.fromtimestamp(self.seconds, tz=tzinfo)

    assert timestamp_utc_date(FakeTs()) == date(2026, 1, 1)

    class ZeroTs:
        seconds = 0

    assert timestamp_utc_date(ZeroTs()) is None
    assert timestamp_utc_date(None) is None


def test_run_sync_validation_rejects_bad_combinations() -> None:
    from scripts.sync_daily_iss_bars import run_sync

    with pytest.raises(ValueError):
        run_sync(
            engine=None,  # type: ignore[arg-type]
            tickers=[],
            class_code="TQBR",
            days_back=60,
            nuc_pem_path=None,  # type: ignore[arg-type]
            top_eqin=0,
        )
    with pytest.raises(ValueError):
        run_sync(
            engine=None,  # type: ignore[arg-type]
            tickers=["SBER"],
            class_code="TQBR",
            days_back=3,
            nuc_pem_path=None,  # type: ignore[arg-type]
            top_eqin=0,
        )
