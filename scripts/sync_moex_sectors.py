"""Sync MOEX sector index compositions (ISS analytics) into index_constituents_history.

Append-only daily snapshot rows per (index_code, instrument_uid, effective_from) with a
1-day half-open interval [d, d+1): never overlaps, never UPDATEs, allowed for moex_app
(SELECT, INSERT only). A scanner reads the latest snapshot per index by available_ts.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.core.time import MSK  # noqa: E402
from moex_agent.data.iss_phase1 import IssHttpClient  # noqa: E402
from moex_agent.data.iss_tls import build_strict_iss_ssl_context  # noqa: E402
from moex_agent.data.moex_sectors import (  # noqa: E402
    SECTOR_CODES,
    SECTOR_INDICES,
    fetch_sector_index_members,
)

DEFAULT_NUC_PEM = ROOT / "infra" / "certs" / "russian-trusted-root-ca.crt"
SOURCE_TAG = "MOEX_ISS_ANALYTICS_SECTOR"


def build_sector_snapshot_rows(
    members_by_index: Mapping[str, Sequence[Mapping[str, Any]]],
    uid_by_ticker: Mapping[str, str],
    *,
    snapshot_date: date,
    now_utc: datetime,
) -> list[dict[str, Any]]:
    """Pure builder of append-only 1-day snapshot insert rows (sorted deterministically)."""
    out: list[dict[str, Any]] = []
    for code, _label in SECTOR_INDICES:
        members = members_by_index.get(code)
        if members is None:
            continue
        for m in members:
            t = str(m.get("ticker") or "").strip().upper()
            if not t or t not in uid_by_ticker:
                continue
            w_raw = m.get("weight")
            w = Decimal(str(w_raw)) if w_raw is not None and Decimal(str(w_raw)) >= 0 else None
            out.append(
                {
                    "index_code": code,
                    "instrument_uid": uid_by_ticker[t],
                    "ticker": t,
                    "effective_from": snapshot_date,
                    "effective_to": snapshot_date + timedelta(days=1),
                    "weight": w,
                    "source": SOURCE_TAG,
                    "available_ts": now_utc,
                }
            )
    out.sort(key=lambda r: (str(r["index_code"]), str(r["ticker"])))
    return out


def run_sector_sync(
    *,
    engine: Engine,
    class_code: str,
    nuc_pem_path: Path,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    ctx = build_strict_iss_ssl_context(nuc_pem_path)
    members_by_index: dict[str, Sequence[Mapping[str, Any]]] = {}
    per_index_counts: dict[str, int] = {}
    per_index_constituent_date: dict[str, str | None] = {}
    errors: dict[str, str] = {}

    with IssHttpClient(ssl_context=ctx, timeout_s=timeout_s) as client:
        for code, _label in SECTOR_INDICES:
            try:
                members = fetch_sector_index_members(client, code)
            except Exception as exc:
                errors[code] = f"{type(exc).__name__}: {str(exc)[:200]}"
                continue
            members_by_index[code] = members
            per_index_counts[code] = len(members)
            cdates = [
                str(m["constituent_date"]) for m in members if m.get("constituent_date") is not None
            ]
            per_index_constituent_date[code] = max(cdates) if cdates else None

    now_utc = datetime.now(UTC)
    snapshot_date = now_utc.astimezone(MSK).date()
    with engine.begin() as conn:
        inst_rows = (
            conn.execute(
                text("SELECT instrument_uid, ticker FROM instruments WHERE class_code = :cc"),
                {"cc": class_code},
            )
            .mappings()
            .all()
        )
        uid_by_ticker = {
            str(r["ticker"]).strip().upper(): str(r["instrument_uid"])
            for r in inst_rows
            if r.get("ticker")
        }
        rows = build_sector_snapshot_rows(
            members_by_index,
            uid_by_ticker,
            snapshot_date=snapshot_date,
            now_utc=now_utc,
        )
        inserted = 0
        if rows:
            res = conn.execute(
                text(
                    "INSERT INTO index_constituents_history (index_code, instrument_uid,"
                    " ticker, effective_from, effective_to, weight, source, available_ts)"
                    " VALUES (:index_code, :instrument_uid, :ticker, :effective_from,"
                    " :effective_to, :weight, :source, :available_ts)"
                    " ON CONFLICT DO NOTHING"
                ),
                rows,
            )
            inserted = int(res.rowcount if res.rowcount is not None else 0)

    mapped_tickers = sorted(
        {
            str(r["ticker"])
            for rows_list in members_by_index.values()
            for r in rows_list
            if str(r.get("ticker")) in uid_by_ticker
        }
    )
    ok = len(members_by_index) > 0
    return {
        "ok": ok,
        "snapshot_date_msk": snapshot_date.isoformat(),
        "available_ts_utc": now_utc.isoformat(),
        "indices_ok": len(members_by_index),
        "indices_failed": len(errors),
        "indices_order": list(SECTOR_CODES),
        "per_index_member_count": per_index_counts,
        "per_index_constituent_date": per_index_constituent_date,
        "errors": errors,
        "mapped_top_tickers_count": len(mapped_tickers),
        "candidate_rows_built": len(rows) if ok else 0,
        "rows_inserted": inserted,
        "source": SOURCE_TAG,
        "note_ru": (
            "Сектора — из составов официальных отраслевых индексов MOEX (ISS analytics). Снимки append-only в "
            "index_constituents_history (эффективны в день снимка МСК, available_ts — момент загрузки). MOEXTL применяется "
            "последним и перезаписывает ярлык телеком-индекса (его состав в ISS обновляется редко — как в эталонном исследовании)."
        ),
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Sync MOEX sector index members into DB")
    p.add_argument("--class-code", default="TQBR")
    p.add_argument("--database-url-env", default="DATABASE_URL")
    p.add_argument("--nuc-root-crt", type=Path, default=DEFAULT_NUC_PEM)
    p.add_argument("--timeout-s", type=float, default=30.0)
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
        out = run_sector_sync(
            engine=engine,
            class_code=args.class_code,
            nuc_pem_path=args.nuc_root_crt,
            timeout_s=args.timeout_s,
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out["ok"] else 3
    except Exception as exc:
        print(
            f"ОШИБКА синхронизации секторов MOEX: {type(exc).__name__}: {str(exc)[:400]}",
            file=sys.stderr,
        )
        return 3
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
