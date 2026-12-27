"""Sync official MOEX ISS exchange notices (/sitenews) into documents table.

Append-only, idempotent (deterministic UUID + sha256 content_hash of notice id), allowed
for moex_app (SELECT, INSERT on documents). Routine repo notices are excluded; HTML bodies
are stripped to plain text; tickers are matched on exact word boundaries and exact ISINs.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.analytics.fund_sentiment import (  # noqa: E402
    classify_moex_notice,
    extract_tickers_from_notice,
    is_dividend_price_adjustment,
)
from moex_agent.core.time import MSK  # noqa: E402
from moex_agent.data.iss import parse_iss_block  # noqa: E402
from moex_agent.data.iss_phase1 import IssHttpClient  # noqa: E402
from moex_agent.data.iss_tls import build_strict_iss_ssl_context  # noqa: E402

DEFAULT_NUC_PEM = ROOT / "infra" / "certs" / "russian-trusted-root-ca.crt"
SOURCE_TAG = "MOEX_ISS_SITENEWS"
MAX_BODY_FETCHES_PER_RUN = 150
MAX_CONTENT_CHARS = 8000
_TICKER_SAFE_RE = re.compile(r"[A-Z0-9]{1,16}")


def pg_text_array_literal(values: list[str]) -> str:
    clean = []
    for v in values:
        s = str(v).strip().upper()
        if _TICKER_SAFE_RE.fullmatch(s):
            clean.append(s)
    return "{" + ",".join(clean) + "}"


def html_to_plain_text(raw_html: str) -> str:
    no_tags = re.sub(r"<[^>]+>", " ", raw_html or "")
    unescaped = html.unescape(no_tags)
    return re.sub(r"\s+", " ", unescaped).strip()


def parse_moscow_ts(raw: Any) -> datetime | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=MSK)
    return dt.astimezone(UTC)


def notice_document_id(notice_id: Any) -> str:
    return str(uuid5(NAMESPACE_URL, f"https://www.moex.com/iss/sitenews/{notice_id}"))


def build_notice_document_row(
    *,
    notice_id: Any,
    title: str,
    source_url: str,
    pub_utc: datetime,
    now_utc: datetime,
    body_text: str,
    body_fetched: bool,
    tickers: list[str],
) -> dict[str, Any]:
    category, base_w = classify_moex_notice(title)
    breadth = len(tickers)
    w_mult = Decimal("0.15") if breadth > 15 else Decimal("1")
    w_eff = base_w * w_mult
    div_adj = is_dividend_price_adjustment(title, body_text)
    meta = {
        "notice_id": int(notice_id) if str(notice_id).isdigit() else str(notice_id),
        "category": category,
        "base_weight": str(base_w),
        "weight_effective": str(w_eff),
        "breadth_n": breadth,
        "dividend_price_adjustment": div_adj,
        "body_fetched": body_fetched,
    }
    content = (
        body_text[:MAX_CONTENT_CHARS] if (body_fetched and body_text) else title[:MAX_CONTENT_CHARS]
    )
    return {
        "document_id": notice_document_id(notice_id),
        "source": SOURCE_TAG,
        "source_url": source_url,
        "publisher": "MOEX",
        "title": title[:1000],
        "content_text": content,
        "content_hash": hashlib.sha256(f"{SOURCE_TAG}:{notice_id}".encode()).hexdigest(),
        "published_ts": pub_utc,
        "ingested_ts": now_utc,
        "available_ts": now_utc,
        "tickers": pg_text_array_literal(tickers),
        "language": "ru",
        "trust_level": "EXTERNAL_UNTRUSTED",
        "meta_json": json.dumps(meta, ensure_ascii=False, sort_keys=True),
    }


def fetch_notice_list(
    client: IssHttpClient,
    *,
    now_utc: datetime,
    list_days_back: int,
) -> tuple[list[dict[str, Any]], int]:
    cutoff_msk = now_utc.astimezone(MSK) - timedelta(days=max(1, list_days_back))
    collected: list[dict[str, Any]] = []
    start = 0
    pages_fetched = 0
    max_pages = max(10, min(60, list_days_back * 3 + 10))
    while pages_fetched < max_pages:
        body, ctype = client.get_body("/iss/sitenews.json", {"iss.meta": "off", "start": start})
        rows = parse_iss_block(body, ctype, "sitenews")
        pages_fetched += 1
        if not rows:
            break
        collected.extend(rows)
        oldest: datetime | None = None
        for r in rows:
            pub = parse_moscow_ts(r.get("published_at"))
            if pub is not None and (oldest is None or pub < oldest):
                oldest = pub
        if oldest is not None and oldest < cutoff_msk.astimezone(UTC):
            break
        start += len(rows)
    return collected, pages_fetched


def fetch_notice_body_text(client: IssHttpClient, notice_id: Any) -> str:
    nid_str = str(notice_id).strip()
    if not nid_str.isdigit():
        return ""
    body, ctype = client.get_body(f"/iss/sitenews/{nid_str}.json", {"iss.meta": "off"})
    rows = parse_iss_block(body, ctype, "content")
    if not rows:
        return ""
    raw = rows[0].get("body")
    return html_to_plain_text(str(raw or ""))


def notice_body_priority(title: str, title_tickers: list[str]) -> int:
    cat, _ = classify_moex_notice(title)
    by_cat = {
        "discrete_auction": 0,
        "trading_halt_or_resume": 1,
        "destabilization_measures": 2,
        "listing_event": 3,
        "lot_or_minstep_change": 3,
        "risk_parameters": 4,
        "index_composition_change": 4,
    }
    if cat in by_cat:
        return by_cat[cat]
    return 5 if title_tickers else 6


def run_exchange_measures_sync(
    *,
    engine: Engine,
    nuc_pem_path: Path,
    timeout_s: float = 25.0,
    list_days_back: int = 3,
    class_code: str = "TQBR",
    now_utc: datetime | None = None,
    client: IssHttpClient | None = None,
    max_bodies: int = MAX_BODY_FETCHES_PER_RUN,
) -> dict[str, Any]:
    now_u = (now_utc or datetime.now(UTC)).astimezone(UTC)
    min_pub_utc = (now_u.astimezone(MSK) - timedelta(days=32)).astimezone(UTC)

    with engine.begin() as conn:
        inst_rows = (
            conn.execute(
                text(
                    "SELECT ticker, COALESCE(isin, '') AS isin FROM instruments"
                    " WHERE class_code = :cc"
                ),
                {"cc": class_code},
            )
            .mappings()
            .all()
        )
        existing_ids = {
            str(r[0])
            for r in conn.execute(
                text("SELECT document_id FROM documents WHERE source = :src"),
                {"src": SOURCE_TAG},
            ).fetchall()
        }

    known_tickers = sorted({str(r["ticker"]).strip().upper() for r in inst_rows if r.get("ticker")})
    isin_to_ticker = {
        str(r["isin"]).strip().upper(): str(r["ticker"]).strip().upper()
        for r in inst_rows
        if r.get("ticker") and r.get("isin")
    }

    owns_client = client is None
    http = (
        client
        if client is not None
        else IssHttpClient(
            ssl_context=build_strict_iss_ssl_context(nuc_pem_path), timeout_s=timeout_s
        )
    )
    bodies_fetched = 0
    errors_count = 0
    list_rows_count = 0
    pages_fetched = 0
    candidates: list[tuple[dict[str, Any], datetime]] = []
    try:
        list_rows, pages_fetched = fetch_notice_list(
            http, now_utc=now_u, list_days_back=list_days_back
        )
        list_rows_count = len(list_rows)
        seen_nids: set[str] = set()
        for row in list_rows:
            nid = row.get("id")
            if nid is None:
                continue
            nid_key = str(nid)
            if nid_key in seen_nids:
                continue
            seen_nids.add(nid_key)
            pub_utc = parse_moscow_ts(row.get("published_at"))
            if pub_utc is None or pub_utc > now_u or pub_utc < min_pub_utc:
                continue
            title = str(row.get("title") or "").strip()
            if not title:
                continue
            cat, _ = classify_moex_notice(title)
            if cat == "repo_routine":
                continue
            doc_id = notice_document_id(nid)
            if doc_id in existing_ids:
                continue
            candidates.append((row, pub_utc))

        body_budget = max(0, int(max_bodies))
        decorated: list[tuple[int, float, dict[str, Any], datetime, list[str]]] = []
        for row, pub_utc in candidates:
            t_txt = str(row.get("title") or "").strip()
            t_tickers = extract_tickers_from_notice(t_txt, "", known_tickers, None)
            decorated.append(
                (
                    notice_body_priority(t_txt, t_tickers),
                    -pub_utc.timestamp(),
                    row,
                    pub_utc,
                    t_tickers,
                )
            )
        decorated.sort(key=lambda x: (x[0], x[1]))
        to_insert: list[dict[str, Any]] = []
        for _prio, _neg_ts, row, pub_utc, title_tickers in decorated:
            nid = row["id"]
            title = str(row.get("title") or "").strip()
            cat, _ = classify_moex_notice(title)
            want_body = bool(
                cat
                in (
                    "discrete_auction",
                    "trading_halt_or_resume",
                    "destabilization_measures",
                    "listing_event",
                    "lot_or_minstep_change",
                )
                or not title_tickers
            )
            body_text = ""
            body_fetched = False
            if want_body and bodies_fetched < body_budget:
                try:
                    body_text = fetch_notice_body_text(http, nid)
                    bodies_fetched += 1
                    body_fetched = True
                except Exception:
                    errors_count += 1
                    body_text = ""
                    body_fetched = False
            tickers = extract_tickers_from_notice(title, body_text, known_tickers, isin_to_ticker)
            if not tickers:
                continue
            url = (
                f"https://www.moex.com/n{int(nid)}"
                if str(nid).isdigit()
                else "https://www.moex.com/"
            )
            to_insert.append(
                build_notice_document_row(
                    notice_id=nid,
                    title=title,
                    source_url=url,
                    pub_utc=pub_utc,
                    now_utc=now_u,
                    body_text=body_text,
                    body_fetched=body_fetched,
                    tickers=tickers,
                )
            )
    finally:
        if owns_client:
            http.close()

    inserted = 0
    if to_insert:
        with engine.begin() as conn:
            for r in to_insert:
                res = conn.execute(
                    text(
                        "INSERT INTO documents (document_id, source, source_url, publisher,"
                        " title, content_text, content_hash, published_ts, ingested_ts,"
                        " available_ts, tickers, language, trust_level, metadata)"
                        " VALUES (CAST(:document_id AS uuid), :source, :source_url, :publisher,"
                        " :title, :content_text, :content_hash, :published_ts, :ingested_ts,"
                        " :available_ts, CAST(:tickers AS text[]), :language, :trust_level,"
                        " CAST(:meta_json AS jsonb))"
                        " ON CONFLICT DO NOTHING"
                    ),
                    r,
                )
                if res.rowcount and res.rowcount > 0:
                    inserted += 1

    return {
        "ok": errors_count == 0 or inserted > 0,
        "fetched_list_rows": list_rows_count,
        "pages_fetched": pages_fetched,
        "candidates_new_non_repo": len(candidates),
        "bodies_fetched": bodies_fetched,
        "body_errors": errors_count,
        "docs_matched_to_universe": len(to_insert),
        "docs_inserted": inserted,
        "list_days_back": list_days_back,
        "as_of_utc": now_u.isoformat(),
        "note_ru": (
            "Официальные уведомления MOEX ISS /sitenews (append-only в documents, source=MOEX_ISS_SITENEWS). "
            "Рутинное РЕПО исключено; корректировка расчётной цены на дивидендный гэп помечена отдельно и не равна штрафу."
        ),
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Sync MOEX ISS exchange notices into documents")
    p.add_argument("--database-url-env", default="DATABASE_URL")
    p.add_argument("--class-code", default="TQBR")
    p.add_argument("--nuc-root-crt", type=Path, default=DEFAULT_NUC_PEM)
    p.add_argument("--timeout-s", type=float, default=25.0)
    p.add_argument("--list-days-back", type=int, default=3)
    p.add_argument("--max-bodies", type=int, default=MAX_BODY_FETCHES_PER_RUN)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    dsn = os.environ.get(args.database_url_env, "").strip()
    if not dsn:
        print(f"{args.database_url_env} не задан — отказ запуска.", file=sys.stderr)
        return 2
    url = make_url(dsn).set(drivername="postgresql+psycopg")
    engine = create_engine(url, pool_pre_ping=True, hide_parameters=True)
    try:
        out = run_exchange_measures_sync(
            engine=engine,
            nuc_pem_path=args.nuc_root_crt,
            timeout_s=args.timeout_s,
            list_days_back=max(1, args.list_days_back),
            class_code=args.class_code,
            max_bodies=args.max_bodies,
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out["ok"] else 3
    except Exception as exc:
        print(
            f"ОШИБКА синхронизации уведомлений MOEX: {type(exc).__name__}: {str(exc)[:400]}",
            file=sys.stderr,
        )
        return 3
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
