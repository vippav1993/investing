from __future__ import annotations

import ssl
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from moex_agent.core.enums import SessionProfileName
from moex_agent.core.messages import BarEvent
from moex_agent.core.time import MSK, UtcDatetime
from moex_agent.data.iss import (
    ISS_BASE_URL,
    IndexWeightRow,
    IssCalendarPayload,
    IssProtocolError,
    iter_iss_pages,
    normalize_iss_currency,
    parse_calendar_stock_response,
)

MAX_ISS_RESPONSE_BYTES = 25 * 1024 * 1024


class SecuritySpecPoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    secid: str
    boardid: str
    lot_size: int = Field(gt=0)
    min_price_increment: Decimal = Field(gt=0)
    currency: str
    status: str
    settledate: date | None = None
    isin: str | None = None
    available_ts: UtcDatetime


class RawDailyBar(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    secid: str
    boardid: str
    trade_session_date: date
    open: Decimal = Field(gt=0)
    high: Decimal = Field(gt=0)
    low: Decimal = Field(gt=0)
    close: Decimal = Field(gt=0)
    volume_shares: int = Field(ge=0)
    session_profile: SessionProfileName

    @model_validator(mode="after")
    def check_ohlc(self) -> RawDailyBar:
        if self.high < max(self.open, self.close, self.low) or self.low > min(
            self.open, self.close, self.high
        ):
            raise ValueError("Invalid OHLC bounds")
        return self

    def to_bar_event(
        self,
        *,
        instrument_uid: str,
        ticker: str,
        class_code: str,
        lot_size: int,
        start_ts: datetime,
        end_ts: datetime,
        feed_delay_ms: int,
        ingest_seq: int,
        mono_ns: int,
    ) -> BarEvent:
        if lot_size < 1:
            raise ValueError("lot_size must be positive")
        volume_lots = self.volume_shares // lot_size
        is_stale = volume_lots == 0
        available_ts = end_ts + timedelta(milliseconds=feed_delay_ms)
        return BarEvent(
            instrument_uid=instrument_uid,
            ticker=ticker,
            class_code=class_code,
            timeframe="1d",
            start_ts=start_ts,
            end_ts=end_ts,
            feed_delay_ms=feed_delay_ms,
            available_ts=available_ts,
            open=self.open,
            high=self.high,
            low=self.low,
            close=self.close,
            volume_lots=volume_lots,
            is_stale=is_stale,
            event_ts=end_ts,
            recv_ts=available_ts,
            mono_ns=mono_ns,
            stream_id="iss-history-daily",
            ingest_seq=ingest_seq,
            trace_id=f"iss-bar-{ingest_seq:012d}",
        )


class RusfarRatePoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    trade_date: date
    rate_percent: Decimal = Field(gt=0)
    available_ts: UtcDatetime
    secid: str = "RUSFAR"
    boardid: str = "MMIX"
    field_source: str = "history.CLOSE"


class SettlementCalendar:
    def __init__(self, working_dates: Iterable[date]) -> None:
        dates = sorted(set(working_dates))
        if not dates:
            raise ValueError("Settlement working dates cannot be empty")
        self._dates = tuple(dates)

    def add_settlement_days(self, trade_date: date, count: int = 1) -> date:
        if count < 0:
            raise ValueError("count must be >= 0")
        if count == 0:
            return trade_date
        found = 0
        for day in self._dates:
            if day <= trade_date:
                continue
            found += 1
            if found == count:
                return day
        raise ValueError("Insufficient future settlement working dates in calendar")

    def is_settlement_day(self, day: date) -> bool:
        return day in set(self._dates)


def parse_security_specs(
    rows: Iterable[Mapping[str, Any]], *, available_ts: datetime, board_id: str | None = None
) -> list[SecuritySpecPoint]:
    output: list[SecuritySpecPoint] = []
    for row in rows:
        board = str(row.get("BOARDID", ""))
        if board_id is not None and board != board_id:
            continue
        settled_raw = row.get("SETTLEDATE")
        output.append(
            SecuritySpecPoint(
                secid=str(row["SECID"]),
                boardid=board,
                lot_size=int(row["LOTSIZE"]),
                min_price_increment=Decimal(str(row["MINSTEP"])),
                currency=normalize_iss_currency(str(row.get("CURRENCYID", "SUR"))) or "RUB",
                status=str(row.get("STATUS", "")),
                settledate=date.fromisoformat(str(settled_raw)) if settled_raw else None,
                isin=str(row["ISIN"]) if row.get("ISIN") else None,
                available_ts=available_ts,
            )
        )
    return output


def parse_daily_history_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    session_profile: SessionProfileName = SessionProfileName.MAIN,
    tradingsession: int = 1,
) -> list[RawDailyBar]:
    expected_profile = session_profile
    output: list[RawDailyBar] = []
    for row in rows:
        raw_session = row.get("TRADINGSESSION")
        if raw_session is not None and int(raw_session) != tradingsession:
            continue
        raw_prices = (row.get("OPEN"), row.get("HIGH"), row.get("LOW"), row.get("CLOSE"))
        if any(v is None for v in raw_prices):
            continue
        raw_tsd = row.get("TRADE_SESSION_DATE") or row.get("TRADEDATE")
        if raw_tsd is None:
            raise ValueError("daily history row missing both TRADE_SESSION_DATE and TRADEDATE")
        open_price = Decimal(str(row["OPEN"]))
        close_price = Decimal(str(row["CLOSE"]))
        high_price = Decimal(str(row["HIGH"]))
        low_price = Decimal(str(row["LOW"]))
        output.append(
            RawDailyBar(
                secid=str(row["SECID"]),
                boardid=str(row["BOARDID"]),
                trade_session_date=date.fromisoformat(str(raw_tsd)),
                open=open_price,
                high=high_price,
                low=low_price,
                close=close_price,
                volume_shares=int(row.get("VOLUME") or 0),
                session_profile=expected_profile,
            )
        )
    return output


def parse_rusfar_history(
    rows: Iterable[Mapping[str, Any]],
    *,
    available_ts_for_day: Callable[[date], datetime],
) -> list[RusfarRatePoint]:
    output: list[RusfarRatePoint] = []
    for row in rows:
        if str(row.get("SECID")) != "RUSFAR" or str(row.get("BOARDID")) != "MMIX":
            continue
        close = row.get("CLOSE")
        if close is None:
            continue
        trade_date = date.fromisoformat(str(row["TRADEDATE"]))
        output.append(
            RusfarRatePoint(
                trade_date=trade_date,
                rate_percent=Decimal(str(close)),
                available_ts=available_ts_for_day(trade_date),
            )
        )
    return output


def parse_rusfar_current(
    marketdata_rows: Iterable[Mapping[str, Any]], *, received_at: datetime
) -> RusfarRatePoint:
    for row in marketdata_rows:
        if str(row.get("SECID")) != "RUSFAR" or str(row.get("BOARDID")) != "MMIX":
            continue
        raw_rate = row.get("CURRENTVALUE") or row.get("LASTVALUE")
        if raw_rate is None:
            continue
        source_ts = _moscow_naive_datetime(row.get("SYSTIME"))
        available = max(received_at, source_ts) if source_ts is not None else received_at
        return RusfarRatePoint(
            trade_date=date.fromisoformat(str(row["TRADEDATE"])),
            rate_percent=Decimal(str(raw_rate)),
            available_ts=available,
            field_source="marketdata.CURRENTVALUE",
        )
    raise IssProtocolError("RUSFAR_CURRENT_MISSING", "RUSFAR MMIX row missing from marketdata")


def settlement_working_dates_from_overrides(
    rows: Iterable[Mapping[str, Any]],
    *,
    base_working_dates: Iterable[date],
    currency_id: str = "RUB",
) -> SettlementCalendar:
    closed: set[date] = set()
    for row in rows:
        if str(row.get("currencyid")) != currency_id:
            continue
        value = row.get("stock_market")
        if value is not None and int(value) == 0:
            closed.add(date.fromisoformat(str(row["tradedate"])))
    return SettlementCalendar(day for day in base_working_dates if day not in closed)


class IssHttpClient:
    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        timeout_s: float = 15.0,
        ssl_context: ssl.SSLContext | None = None,
        max_response_bytes: int = MAX_ISS_RESPONSE_BYTES,
    ) -> None:
        if max_response_bytes < 1024:
            raise ValueError("max_response_bytes too small")
        self.max_response_bytes = max_response_bytes
        self._owns_client = client is None
        self.client = client or httpx.Client(
            base_url=ISS_BASE_URL,
            timeout=timeout_s,
            verify=ssl_context if ssl_context is not None else True,
            follow_redirects=False,
            headers={"User-Agent": "moex-agent/1.0 (+deterministic-iss-gateway)"},
        )
        if client is not None:
            base = str(client.base_url).rstrip("/")
            if base != ISS_BASE_URL:
                raise ValueError("ISS base_url must remain https://iss.moex.com/iss")

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def __enter__(self) -> IssHttpClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def get_body(self, path: str, params: Mapping[str, Any] | None = None) -> tuple[bytes, str]:
        clean = PurePosixPath(path)
        if (
            ".." in clean.parts
            or not path.startswith("/iss/")
            or any(ch in path for ch in ("?", "#", "\\"))
        ):
            raise IssProtocolError(
                "ISS_PATH_FORBIDDEN",
                "ISS path must be an absolute /iss/ path without .., query, fragment or backslash",
            )
        target_url = f"{ISS_BASE_URL.removesuffix('/iss')}{path}"
        safe_params = _params_to_strings(params or {})
        with self.client.stream("GET", target_url, params=safe_params) as response:
            if 300 <= response.status_code < 400:
                raise IssProtocolError(
                    "ISS_REDIRECT_FORBIDDEN", f"Unexpected redirect {response.status_code}"
                )
            if response.status_code != 200:
                raise IssProtocolError(
                    "ISS_HTTP_STATUS", f"Unexpected ISS HTTP status {response.status_code}"
                )
            content_type = response.headers.get("content-type", "")
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > self.max_response_bytes:
                    raise IssProtocolError(
                        "ISS_RESPONSE_TOO_LARGE", "ISS response exceeded byte limit"
                    )
            return bytes(body), content_type

    def fetch_calendar(self) -> IssCalendarPayload:
        body, content_type = self.get_body("/iss/engines/stock/calendars.json")
        return parse_calendar_stock_response(body, content_type)

    def fetch_index_weights(
        self,
        *,
        index_id: str = "IMOEX",
        on_date: date,
        tradingsession: int = 1,
        top_n: int = 40,
    ) -> list[IndexWeightRow]:
        if top_n < 1 or not index_id.isalnum():
            raise ValueError("Invalid index_id or top_n")
        path = f"/iss/statistics/engines/stock/markets/index/analytics/{index_id}.json"

        def fetch_page(start: int) -> tuple[bytes, str]:
            return self.get_body(
                path,
                {"date": on_date.isoformat(), "tradingsession": tradingsession, "start": start},
            )

        rows = list(
            iter_iss_pages(
                fetch_page,
                block_name="analytics",
                cursor_block_name="analytics.cursor",
            )
        )
        models = [IndexWeightRow.model_validate(r) for r in rows]
        filtered = [m for m in models if m.tradingsession == tradingsession]
        filtered.sort(key=lambda m: (-m.weight, m.ticker))
        return filtered[:top_n]

    def fetch_daily_history(
        self,
        *,
        board_id: str,
        ticker: str,
        from_date: date,
        till_date: date,
        session_profile: SessionProfileName = SessionProfileName.MAIN,
    ) -> list[RawDailyBar]:
        tradingsession = 1 if session_profile == SessionProfileName.MAIN else None
        if tradingsession is None:
            raise ValueError("Only MAIN session history is enabled in Phase 1")
        path = (
            f"/iss/history/engines/stock/markets/shares/boards/{board_id}/securities/{ticker}.json"
        )

        def fetch_page(start: int) -> tuple[bytes, str]:
            return self.get_body(
                path,
                {
                    "from": from_date.isoformat(),
                    "till": till_date.isoformat(),
                    "start": start,
                    "tradingsession": tradingsession,
                },
            )

        rows = list(
            iter_iss_pages(fetch_page, block_name="history", cursor_block_name="history.cursor")
        )
        return parse_daily_history_rows(rows, session_profile=session_profile, tradingsession=1)

    def fetch_rusfar_history(
        self,
        *,
        from_date: date,
        till_date: date,
        available_ts_for_day: Callable[[date], datetime],
    ) -> list[RusfarRatePoint]:
        path = "/iss/history/engines/stock/markets/index/securities/RUSFAR.json"

        def fetch_page(start: int) -> tuple[bytes, str]:
            return self.get_body(
                path,
                {"from": from_date.isoformat(), "till": till_date.isoformat(), "start": start},
            )

        rows = list(
            iter_iss_pages(fetch_page, block_name="history", cursor_block_name="history.cursor")
        )
        return parse_rusfar_history(rows, available_ts_for_day=available_ts_for_day)


def _params_to_strings(params: Mapping[str, Any]) -> dict[str, str]:
    return {key: str(value) for key, value in params.items() if value is not None}


def _moscow_naive_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    text = str(value)
    naive = datetime.fromisoformat(text)
    if naive.tzinfo is not None:
        return naive.astimezone(UTC)
    return naive.replace(tzinfo=MSK).astimezone(UTC)
