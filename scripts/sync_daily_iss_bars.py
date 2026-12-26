"""Daily PIT sync of MOEX ISS daily bars (TQBR), MCFTR index and RUSFAR into PostgreSQL.

Lightweight daily updater (no parquet export, no lockbox writes). Inserts only bars whose
conservative availability timestamp `available_ts` (18:45 MSK of trade date) has already
passed relative to DB/server UTC clock, with `ON CONFLICT DO NOTHING`.
Uses strict TLS (CERT_REQUIRED + hostname check + pinned NUC root) and never disables verification.
"""

from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine, make_url

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.brokers.tinvest.transport import pinned_root_certificate_pem  # noqa: E402
from moex_agent.core.determinism import deterministic_uuid  # noqa: E402
from moex_agent.core.enums import SessionProfileName  # noqa: E402
from moex_agent.core.time import MSK  # noqa: E402
from moex_agent.data.iss import iter_iss_pages, parse_iss_block  # noqa: E402
from moex_agent.data.iss_phase1 import (  # noqa: E402
    IssHttpClient,
    SecuritySpecPoint,
    parse_security_specs,
)

INDEX_HISTORY_SERVICE_PATH = "/iss/history/engines/stock/markets/index/securities/MCFTR.json"
DEFAULT_NUC_PEM = ROOT / "infra" / "certs" / "russian-trusted-root-ca.crt"


def _bar_times(d: date) -> tuple[datetime, datetime, datetime]:
    start_ts = datetime(d.year, d.month, d.day, 7, 0, tzinfo=UTC)
    end_ts = datetime(d.year, d.month, d.day, 15, 40, tzinfo=UTC)
    return start_ts, end_ts, end_ts + timedelta(minutes=5)


def build_verified_ssl_context(nuc_pem_path: Path) -> ssl.SSLContext:
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    ctx.load_default_certs(ssl.Purpose.SERVER_AUTH)
    pem = pinned_root_certificate_pem(nuc_pem_path.read_bytes())
    ctx.load_verify_locations(cadata=pem.decode("ascii"))
    if ctx.verify_mode != ssl.CERT_REQUIRED or not ctx.check_hostname:
        raise RuntimeError("TLS context must keep CERT_REQUIRED and check_hostname=True")
    return ctx


def _ensure_instrument(
    conn: Any,
    *,
    ticker: str,
    class_code: str,
    asset_type: str,
    sector: str,
    isin: str | None,
    preferred_uid: str,
    lot_size: int,
    tick: Decimal,
    valid_from: datetime,
    available_ts: datetime,
    params_source: str,
) -> str:
    uid_existing = conn.execute(
        text("SELECT instrument_uid FROM instruments WHERE ticker = :t AND class_code = :c"),
        {"t": ticker, "c": class_code},
    ).scalar_one_or_none()
    if uid_existing is not None:
        uid = str(uid_existing)
    else:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, exchange, isin,"
                " currency, asset_type, sector) VALUES (:u, :t, :c, 'MOEX', :isin, 'RUB', :at, :sec)"
                " ON CONFLICT (ticker, class_code) DO NOTHING"
            ),
            {
                "u": preferred_uid,
                "t": ticker,
                "c": class_code,
                "isin": isin,
                "at": asset_type,
                "sec": sector,
            },
        )
        uid = str(
            conn.execute(
                text(
                    "SELECT instrument_uid FROM instruments WHERE ticker = :t AND class_code = :c"
                ),
                {"t": ticker, "c": class_code},
            ).scalar_one()
        )

    n_params = int(
        conn.execute(
            text("SELECT count(*) FROM instrument_params_history WHERE instrument_uid = :u"),
            {"u": uid},
        ).scalar_one()
    )
    if n_params == 0:
        conn.execute(
            text(
                "INSERT INTO instrument_params_history ("
                " instrument_uid, valid_from, valid_to, lot_size, min_price_increment,"
                " currency, short_allowed, source, available_ts"
                ") VALUES (:u, :vf, NULL, :ls, :tick, 'RUB', FALSE, :src, :av)"
            ),
            {
                "u": uid,
                "vf": valid_from,
                "ls": lot_size,
                "tick": tick,
                "src": params_source,
                "av": available_ts,
            },
        )
    return uid


def _fetch_mcftr_bars(
    client: IssHttpClient, from_date: date, till_date: date
) -> list[dict[str, Any]]:
    rows = list(
        iter_iss_pages(
            lambda start: client.get_body(
                INDEX_HISTORY_SERVICE_PATH,
                {"from": from_date.isoformat(), "till": till_date.isoformat(), "start": start},
            ),
            block_name="history",
            cursor_block_name="history.cursor",
        )
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        vals = (r.get("OPEN"), r.get("HIGH"), r.get("LOW"), r.get("CLOSE"))
        if any(v is None for v in vals):
            continue
        d = date.fromisoformat(str(r["TRADEDATE"]))
        out.append(
            {
                "d": d,
                "o": Decimal(str(vals[0])),
                "h": Decimal(str(vals[1])),
                "l": Decimal(str(vals[2])),
                "c": Decimal(str(vals[3])),
                "vol_shares": int(r.get("VOLUME") or 0),
            }
        )
    return out


def run_sync(
    *,
    engine: Engine,
    tickers: list[str],
    class_code: str,
    days_back: int,
    nuc_pem_path: Path,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    clean = sorted({t.strip().upper() for t in tickers if t.strip()})
    if not clean:
        raise ValueError("tickers must be non-empty")
    if days_back < 5 or days_back > 800:
        raise ValueError("days_back must be in [5, 800]")

    ctx = build_verified_ssl_context(nuc_pem_path)
    today_msk = datetime.now(MSK).date()
    from_date = today_msk - timedelta(days=days_back)
    till_date = today_msk
    now_utc = datetime.now(UTC)

    counts: dict[str, dict[str, Any]] = {}
    skipped: dict[str, str] = {}

    with IssHttpClient(ssl_context=ctx, timeout_s=timeout_s) as client:
        body, ct = client.get_body(
            "/iss/engines/stock/markets/shares/boards/TQBR/securities.json",
            {"iss.meta": "off"},
        )
        spec_rows = parse_iss_block(body, ct, "securities")
        specs_all: list[SecuritySpecPoint] = parse_security_specs(
            spec_rows, available_ts=now_utc, board_id="TQBR"
        )
        spec_by_ticker = {s.secid: s for s in specs_all}

        for ticker in clean:
            spec = spec_by_ticker.get(ticker)
            if spec is None or spec.currency != "RUB":
                skipped[ticker] = "no TQBR RUB security spec in ISS reference"
                continue
            bars = client.fetch_daily_history(
                board_id="TQBR",
                ticker=ticker,
                from_date=from_date,
                till_date=till_date,
                session_profile=SessionProfileName.MAIN,
            )
            lot_size = int(spec.lot_size)
            rows_to_insert: list[dict[str, Any]] = []
            for b in bars:
                st, en, av = _bar_times(b.trade_session_date)
                if av > now_utc:
                    continue
                vl = b.volume_shares // lot_size
                rows_to_insert.append(
                    {
                        "st": st,
                        "en": en,
                        "o": b.open,
                        "h": b.high,
                        "l": b.low,
                        "c": b.close,
                        "v": vl,
                        "stale": vl == 0,
                        "tsd": b.trade_session_date,
                        "av": av,
                    }
                )
            rows_to_insert.sort(key=lambda x: x["st"])
            if not rows_to_insert:
                skipped[ticker] = "no completed available ISS bars in window"
                continue
            first_st: datetime = rows_to_insert[0]["st"]
            valid_from = datetime(first_st.year, first_st.month, first_st.day, tzinfo=UTC)
            with engine.begin() as conn:
                uid = _ensure_instrument(
                    conn,
                    ticker=ticker,
                    class_code=class_code,
                    asset_type="EQUITY",
                    sector="unknown",
                    isin=spec.isin,
                    preferred_uid=str(
                        deterministic_uuid("experiment", f"iss-moex:{ticker}:{class_code}")
                    ),
                    lot_size=lot_size,
                    tick=Decimal(str(spec.min_price_increment)),
                    valid_from=valid_from,
                    available_ts=now_utc,
                    params_source="MOEX_ISS_DAILY_SYNC",
                )
                for rp in rows_to_insert:
                    rp["uid"] = uid
                res = conn.execute(
                    text(
                        "INSERT INTO bars (instrument_uid, timeframe, start_ts, end_ts, open,"
                        " high, low, close, volume_lots, is_stale, source, trade_session_date,"
                        " available_ts) VALUES (:uid, '1d', :st, :en, :o, :h, :l, :c, :v, :stale,"
                        " 'ISS', :tsd, :av) ON CONFLICT DO NOTHING"
                    ),
                    rows_to_insert,
                )
                counts[ticker] = {
                    "instrument_uid": uid,
                    "completed_rows_in_window": len(rows_to_insert),
                    "new_rows_inserted": int(res.rowcount if res.rowcount is not None else 0),
                    "last_bar_session_date": max(r["tsd"] for r in rows_to_insert).isoformat(),
                }

        mcftr_rows = _fetch_mcftr_bars(client, from_date, till_date)
        m_params: list[dict[str, Any]] = []
        for r in mcftr_rows:
            st, en, av = _bar_times(r["d"])
            if av > now_utc:
                continue
            vol = int(r["vol_shares"])
            m_params.append(
                {
                    "st": st,
                    "en": en,
                    "o": r["o"],
                    "h": r["h"],
                    "l": r["l"],
                    "c": r["c"],
                    "v": vol,
                    "stale": vol == 0,
                    "tsd": r["d"],
                    "av": av,
                }
            )
        mcftr_summary: dict[str, Any] = {"candidates": len(m_params)}
        if m_params:
            with engine.begin() as conn:
                m_uid = _ensure_instrument(
                    conn,
                    ticker="MCFTR",
                    class_code="INDX",
                    asset_type="EQUITY",
                    sector="index",
                    isin=None,
                    preferred_uid=str(deterministic_uuid("experiment", "iss-moex:MCFTR:index")),
                    lot_size=1,
                    tick=Decimal("0.01"),
                    valid_from=datetime(
                        m_params[0]["st"].year,
                        m_params[0]["st"].month,
                        m_params[0]["st"].day,
                        tzinfo=UTC,
                    ),
                    available_ts=now_utc,
                    params_source="INDEX_POINT_UNIT",
                )
                for mp in m_params:
                    mp["uid"] = m_uid
                res = conn.execute(
                    text(
                        "INSERT INTO bars (instrument_uid, timeframe, start_ts, end_ts, open,"
                        " high, low, close, volume_lots, is_stale, source, trade_session_date,"
                        " available_ts) VALUES (:uid, '1d', :st, :en, :o, :h, :l, :c, :v, :stale,"
                        " 'ISS', :tsd, :av) ON CONFLICT DO NOTHING"
                    ),
                    m_params,
                )
                mcftr_summary["new_rows_inserted"] = int(
                    res.rowcount if res.rowcount is not None else 0
                )

        rusfar_pts = client.fetch_rusfar_history(
            from_date=from_date,
            till_date=till_date,
            available_ts_for_day=lambda d: datetime(d.year, d.month, d.day, 17, 0, tzinfo=UTC),
        )
        r_params = [
            {"od": pt.trade_date, "av": pt.available_ts, "val": pt.rate_percent}
            for pt in rusfar_pts
            if pt.available_ts <= now_utc
        ]
        rusfar_inserted = 0
        if r_params:
            with engine.begin() as conn:
                res = conn.execute(
                    text(
                        "INSERT INTO macro_observations (series_code, observation_date,"
                        " available_ts, value, unit, source) VALUES ('RUSFAR', :od, :av, :val,"
                        " 'PERCENT_ANNUAL', 'ISS') ON CONFLICT DO NOTHING"
                    ),
                    r_params,
                )
                rusfar_inserted = int(res.rowcount if res.rowcount is not None else 0)

    return {
        "ok": True,
        "window": [from_date.isoformat(), till_date.isoformat()],
        "equities": counts,
        "skipped_tickers": skipped,
        "mcftr": mcftr_summary,
        "rusfar_new_rows_inserted": rusfar_inserted,
        "as_of_sync_utc": now_utc.isoformat(),
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Sync completed MOEX ISS 1d bars + MCFTR + RUSFAR into DB"
    )
    p.add_argument("--tickers", default="SBER,GAZP,LKOH")
    p.add_argument("--class-code", default="TQBR")
    p.add_argument("--days-back", type=int, default=60)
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
    url: URL = make_url(dsn).set(drivername="postgresql+psycopg")
    engine = create_engine(url, pool_pre_ping=True, hide_parameters=True)
    try:
        out = run_sync(
            engine=engine,
            tickers=[t.strip() for t in args.tickers.split(",") if t.strip()],
            class_code=args.class_code,
            days_back=args.days_back,
            nuc_pem_path=args.nuc_root_crt,
            timeout_s=args.timeout_s,
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"ОШИБКА догрузки ISS баров: {type(exc).__name__}: {str(exc)[:400]}", file=sys.stderr)
        return 3
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
