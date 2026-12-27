"""MOEX sector classification from free official sector index compositions (ISS analytics).

Sectors come from constituents of MOEX sector indices via
`/iss/statistics/engines/stock/markets/index/analytics/{index_id}` — verifiable per index,
not hand-assigned. MOEXTL (telecom) is applied last with overwrite so its explicit telecom
label wins over broader IT index membership (same convention as the reference study).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

SECTOR_INDICES: tuple[tuple[str, str], ...] = (
    ("MOEXOG", "нефтегаз"),
    ("MOEXFN", "финансы"),
    ("MOEXMM", "металлы_и_добыча"),
    ("MOEXIT", "IT"),
    ("MOEXCH", "химия_и_нефтехимия"),
    ("MOEXCN", "потребительский_сектор"),
    ("MOEXTN", "транспорт"),
    ("MOEXEU", "электроэнергетика"),
    ("MOEXRE", "недвижимость"),
    ("MOEXTL", "телеком"),
)

SECTOR_LABEL_BY_CODE: dict[str, str] = dict(SECTOR_INDICES)
SECTOR_CODES: tuple[str, ...] = tuple(code for code, _ in SECTOR_INDICES)
UNIVERSE_INDEX_CODE = "MOEX_EQIN_TOP100"


def parse_sector_analytics_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Pure parse of ISS analytics rows -> deduped [{ticker, weight, constituent_date}]."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    clean_dates: list[str] = []
    for r in rows:
        td = r.get("tradedate")
        if td is not None:
            s_td = str(td)[:10]
            try:
                date.fromisoformat(s_td)
            except ValueError:
                pass
            else:
                clean_dates.append(s_td)
    default_cdate = max(clean_dates) if clean_dates else None

    for r in rows:
        raw_t = r.get("ticker")
        if raw_t is None or not str(raw_t).strip():
            continue
        t = str(raw_t).strip().upper()
        if t in seen:
            continue
        seen.add(t)
        w: Decimal | None = None
        if r.get("weight") is not None:
            try:
                cand = Decimal(str(r["weight"]))
                if cand >= 0:
                    w = cand
            except (InvalidOperation, ValueError):
                w = None
        cdate = default_cdate
        if r.get("tradedate") is not None:
            s_td = str(r["tradedate"])[:10]
            try:
                date.fromisoformat(s_td)
                cdate = s_td
            except ValueError:
                pass
        out.append({"ticker": t, "weight": w, "constituent_date": cdate})
    return out


def fetch_sector_index_members(client: Any, index_code: str) -> list[dict[str, Any]]:
    """Fetch full analytics block for one MOEX sector index via cursor pagination."""
    from moex_agent.data.iss import iter_iss_pages

    path = f"/iss/statistics/engines/stock/markets/index/analytics/{index_code}.json"
    rows = list(
        iter_iss_pages(
            lambda start: client.get_body(
                path,
                {
                    "iss.meta": "off",
                    "analytics.columns": "ticker,weight,tradedate,trade_session_date",
                    "start": start,
                },
            ),
            block_name="analytics",
            cursor_block_name="analytics.cursor",
        )
    )
    return parse_sector_analytics_rows(rows)
