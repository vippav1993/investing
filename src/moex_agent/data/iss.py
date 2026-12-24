"""MOEX ISS parsing, cursor pagination and calendar rules.

Verified live on 2026-12-24:
- # ref: https://iss.moex.com/iss/engines/stock/calendars.json (HTTP 200 application/json)
- # ref: https://iss.moex.com/iss/statistics/engines/stock/markets/index/analytics/IMOEX.json
- # ref: https://iss.moex.com/iss/statistics/engines/stock/markets/index/analytics/IMOEX/tickers.json
- CRITICAL: unknown ISS paths can return HTTP 200 with text/html body (soft-404). Never trust status 200 alone.
- ISS free `shares` market has `has_delay=1` in /iss/index.json (`stock/index` has `has_delay=0`).
- ISS currency code in equity `CURRENCYID` is `'SUR'` -> normalized to ISO `'RUB'`.
- ISS times (e.g. marketdata `SYSTIME`) are Moscow local naive strings -> localize via Europe/Moscow.
- `dailytable` non-trading rows may have `start_time=null`, `stop_time=null` (verified in live fixture).
- Cursor pagination on partial last page: next `start` = `cursor.index + len(rows)`, never `index + PAGESIZE`
  (verified: page 3 INDEX=40, TOTAL=44, PAGESIZE=20, rows=4 -> next offset is 44, not 60).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from datetime import date
from decimal import Decimal
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from moex_agent.core.enums import SessionProfileName

ISS_BASE_URL = "https://iss.moex.com/iss"


class IssProtocolError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class WeekdaySchedule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    week_day: int = Field(ge=1, le=7)
    is_work_day: bool
    start_time: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}:\d{2}$")
    stop_time: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}:\d{2}$")


class DailyCalendarOverride(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    date: date
    is_work_day: bool
    start_time: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}:\d{2}$")
    stop_time: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}:\d{2}$")

    @model_validator(mode="after")
    def check_work_day_hours(self) -> Self:
        if self.is_work_day and (self.start_time is None or self.stop_time is None):
            raise ValueError("Working calendar day must provide start_time and stop_time")
        return self


class IssCalendarPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    timetable: tuple[WeekdaySchedule, ...]
    dailytable: tuple[DailyCalendarOverride, ...]

    def is_work_day_on(self, day: date) -> bool | None:
        """Date-specific override (`dailytable`) wins over weekday default (`timetable`)."""
        for d_row in self.dailytable:
            if d_row.date == day:
                return d_row.is_work_day
        iso_wd = day.isoweekday()
        for w_row in self.timetable:
            if w_row.week_day == iso_wd:
                return w_row.is_work_day
        return None


class IndexWeightRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    indexid: str
    tradedate: date
    ticker: str
    shortnames: str | None = None
    secids: str
    weight: Decimal = Field(ge=0)
    tradingsession: int
    trade_session_date: date


class IssCursorInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    index: int = Field(ge=0)
    total: int = Field(ge=0)
    page_size: int = Field(gt=0)

    def next_start(self, rows_received: int) -> int:
        if rows_received <= 0:
            raise ValueError("rows_received must be > 0")
        return self.index + rows_received


def normalize_iss_currency(currency_id: str | None) -> str | None:
    if currency_id is None:
        return None
    code = currency_id.strip().upper()
    return "RUB" if code == "SUR" else code


def parse_iss_block(body: bytes, content_type: str, block_name: str) -> list[dict[str, Any]]:
    """Strict JSON + block check; rejects HTTP 200 HTML soft-404 pages."""
    if "application/json" not in content_type.lower():
        raise IssProtocolError(
            "ISS_NON_JSON_CONTENT_TYPE",
            f"Expected application/json for {block_name}, got {content_type!r} (possible soft-404)",
        )
    stripped = body.lstrip()
    if stripped.startswith(b"<"):
        raise IssProtocolError("ISS_HTML_BODY", "Body is HTML despite JSON header (soft-404)")
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise IssProtocolError("ISS_JSON_DECODE_FAILED", str(exc)) from exc
    if not isinstance(parsed, dict):
        raise IssProtocolError("ISS_ROOT_NOT_OBJECT", "ISS JSON root must be an object")
    block = parsed.get(block_name)
    if not isinstance(block, dict):
        raise IssProtocolError("ISS_BLOCK_MISSING", f"Block {block_name!r} absent in ISS response")
    columns = block.get("columns")
    data = block.get("data")
    if not isinstance(columns, list) or not isinstance(data, list):
        raise IssProtocolError("ISS_BLOCK_MALFORMED", f"{block_name} lacks columns/data lists")

    rows: list[dict[str, Any]] = []
    for idx, raw_row in enumerate(data):
        if not isinstance(raw_row, list) or len(raw_row) != len(columns):
            raise IssProtocolError(
                "ISS_ROW_WIDTH_MISMATCH", f"{block_name} row {idx} width mismatch"
            )
        rows.append(dict(zip(columns, raw_row, strict=True)))
    return rows


def parse_calendar_stock_response(body: bytes, content_type: str) -> IssCalendarPayload:
    t_rows = parse_iss_block(body, content_type, "timetable")
    d_rows = parse_iss_block(body, content_type, "dailytable")
    return IssCalendarPayload(
        timetable=tuple(WeekdaySchedule.model_validate(r) for r in t_rows),
        dailytable=tuple(DailyCalendarOverride.model_validate(r) for r in d_rows),
    )


def parse_index_weight_rows(
    body: bytes, content_type: str, *, tradingsession: int | None = None
) -> list[IndexWeightRow]:
    rows = parse_iss_block(body, content_type, "analytics")
    models = [IndexWeightRow.model_validate(r) for r in rows]
    if tradingsession is None:
        return models
    return [m for m in models if m.tradingsession == tradingsession]


def _parse_cursor_info(
    payload: Mapping[str, Any], cursor_block_name: str | None
) -> IssCursorInfo | None:
    candidates: list[str] = []
    if cursor_block_name is not None:
        candidates.append(cursor_block_name)
    else:
        candidates.extend(k for k in payload if isinstance(k, str) and k.endswith(".cursor"))
    for name in candidates:
        raw = payload.get(name)
        if not isinstance(raw, dict):
            continue
        rows = parse_iss_block(json.dumps({name: raw}).encode("utf-8"), "application/json", name)
        if not rows:
            continue
        r = rows[0]
        return IssCursorInfo(
            index=int(r["INDEX"]), total=int(r["TOTAL"]), page_size=int(r["PAGESIZE"])
        )
    return None


PageFetcher = Callable[[int], tuple[bytes, str]]


def iter_iss_pages(
    fetch_page: PageFetcher,
    *,
    block_name: str,
    cursor_block_name: str | None = None,
    max_pages: int = 10_000,
) -> Iterator[dict[str, Any]]:
    """Paginate via `start` row offsets using ISS `*.cursor` (`INDEX` = current row offset).

    Blocks without a cursor block (e.g. full reference `securities` block) yield exactly one page.
    Stops when `next_start >= TOTAL` (handles partial final page) or on empty page.
    """
    current_start = 0
    seen_cursor_starts: set[int] = {0}
    pages_fetched = 0

    while True:
        if pages_fetched >= max_pages:
            raise IssProtocolError("ISS_MAX_PAGES_EXCEEDED", f"Exceeded {max_pages} pages")
        body, content_type = fetch_page(current_start)
        pages_fetched += 1
        rows = parse_iss_block(body, content_type, block_name)
        yield from rows

        payload: dict[str, Any] = json.loads(body.decode("utf-8"))
        cursor = _parse_cursor_info(payload, cursor_block_name)
        if cursor is None or not rows:
            return
        next_start = cursor.next_start(len(rows))
        if next_start >= cursor.total:
            return
        if next_start <= current_start or next_start in seen_cursor_starts:
            raise IssProtocolError("CURSOR_NOT_ADVANCING", f"Cursor stuck at start={current_start}")
        seen_cursor_starts.add(current_start)
        current_start = next_start


def session_profile_for_interval(interval_type: str, on_weekend: bool) -> SessionProfileName | None:
    """Map verified T-Invest TradingInterval / ISS session types to session profile.

    ref: third_party/investapi/proto/instruments.proto TradingInterval + proto session_schedule.types
    (verified 2026-12-24). Auction/clearing/break intervals return None (no new entries).
    """
    normalized = interval_type.lower()
    if normalized == "weekend_session":
        return SessionProfileName.WEEKEND
    if normalized in ("main_session", "core", "основная торговая сессия"):
        return SessionProfileName.WEEKEND if on_weekend else SessionProfileName.MAIN
    if normalized in ("morning_session", "morning", "утренняя торговая сессия"):
        return SessionProfileName.MORNING
    if normalized in ("evening_session", "evening", "вечерняя торговая сессия"):
        return SessionProfileName.EVENING
    return None
