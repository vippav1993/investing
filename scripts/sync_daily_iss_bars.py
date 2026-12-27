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
from collections.abc import Iterable, Mapping, Sequence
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
from moex_agent.data.iss import IssProtocolError, iter_iss_pages, parse_iss_block  # noqa: E402
from moex_agent.data.iss_phase1 import (  # noqa: E402
    IssHttpClient,
    SecuritySpecPoint,
    parse_daily_history_rows,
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


def fetch_all_iss_history_rows(
    client: IssHttpClient,
    path: str,
    base_params: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Offset pagination by len(rows) that works even when ISS omits history.cursor (e.g. sessions/5)."""
    out: list[dict[str, Any]] = []
    start = 0
    first_page_len: int | None = None
    while True:
        params = dict(base_params)
        params["start"] = start
        body, ct = client.get_body(path, params)
        rows = parse_iss_block(body, ct, "history")
        if first_page_len is None:
            first_page_len = max(1, len(rows))
        out.extend(rows)
        if not rows or len(rows) < first_page_len:
            break
        start += len(rows)
        if start > 200_000:
            raise IssProtocolError("ISS_HISTORY_OFFSET_LIMIT", f"Offset exceeded 200000 for {path}")
    return out


def _fetch_main_history_rows(
    client: IssHttpClient,
    *,
    board_id: str,
    ticker: str,
    from_date: date,
    till_date: date,
) -> list[dict[str, Any]]:
    path = f"/iss/history/engines/stock/markets/shares/boards/{board_id}/securities/{ticker}.json"
    return fetch_all_iss_history_rows(
        client,
        path,
        {
            "from": from_date.isoformat(),
            "till": till_date.isoformat(),
            "tradingsession": 1,
        },
    )


def select_eqin_candidates(
    securities_rows: Iterable[Mapping[str, Any]],
    marketdata_rows: Iterable[Mapping[str, Any]],
    *,
    prefilter_n: int,
) -> list[str]:
    """Pure filter of pure company stocks (INSTRID == 'EQIN', STATUS == 'A') sorted by VALTODAY.

    Funds of money market and ETFs (IFTF, IFAY, IFA1 etc.) are excluded structurally by INSTRID,
    never by ticker naming guesses.
    """
    val_by_sec: dict[str, Decimal] = {}
    for m in marketdata_rows:
        raw_v = m.get("VALTODAY")
        val_by_sec[str(m.get("SECID"))] = Decimal(str(raw_v)) if raw_v is not None else Decimal("0")
    eqin = [
        str(s.get("SECID"))
        for s in securities_rows
        if str(s.get("INSTRID")) == "EQIN" and str(s.get("STATUS")) == "A" and s.get("SECID")
    ]
    eqin_sorted = sorted(set(eqin), key=lambda t: (-val_by_sec.get(t, Decimal("0")), t))
    if prefilter_n <= 0:
        return []
    return eqin_sorted[:prefilter_n]


def adv20_turnover_from_history(
    history_rows: Sequence[Mapping[str, Any]],
) -> tuple[Decimal | None, dict[date, Decimal]]:
    """Average main-session VALUE (rub) of last 20 valid sessions and value map by session date."""
    value_by_d: dict[date, Decimal] = {}
    for r in history_rows:
        sess = r.get("TRADINGSESSION")
        if sess is not None and int(sess) != 1:
            continue
        if r.get("CLOSE") is None:
            continue
        td_raw = r.get("TRADE_SESSION_DATE") or r.get("TRADEDATE")
        val_raw = r.get("VALUE")
        if td_raw is None or val_raw is None:
            continue
        vd = Decimal(str(val_raw))
        if vd <= 0:
            continue
        d_key = date.fromisoformat(str(td_raw))
        value_by_d[d_key] = vd
    last_vals = [value_by_d[k] for k in sorted(value_by_d)[-20:]]
    if len(last_vals) < 10:
        return None, value_by_d
    return sum(last_vals, Decimal("0")) / Decimal(len(last_vals)), value_by_d


def run_sync(
    *,
    engine: Engine,
    tickers: list[str],
    class_code: str,
    days_back: int,
    nuc_pem_path: Path,
    timeout_s: float = 30.0,
    top_eqin: int = 0,
) -> dict[str, Any]:
    clean = sorted({t.strip().upper() for t in tickers if t.strip()})
    if not clean and top_eqin <= 0:
        raise ValueError("tickers must be non-empty unless top_eqin > 0")
    if days_back < 5 or days_back > 800:
        raise ValueError("days_back must be in [5, 800]")
    if top_eqin < 0 or top_eqin > 300:
        raise ValueError("top_eqin must be in [0, 300]")
    if top_eqin > 0 and class_code != "TQBR":
        raise ValueError("top_eqin EQIN selection is supported only on class_code TQBR")

    ctx = build_verified_ssl_context(nuc_pem_path)
    today_msk = datetime.now(MSK).date()
    from_date = today_msk - timedelta(days=days_back)
    till_date = today_msk
    now_utc = datetime.now(UTC)

    counts: dict[str, dict[str, Any]] = {}
    skipped: dict[str, str] = {}
    raw_cache: dict[str, list[dict[str, Any]]] = {}
    top_eqin_summary: dict[str, Any] = {"enabled": top_eqin > 0, "requested": top_eqin}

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

        if top_eqin > 0:
            pre_n = min(max(top_eqin + 20, top_eqin + top_eqin // 4), 280)
            mb, mct = client.get_body(
                "/iss/engines/stock/markets/shares/boards/TQBR/securities.json",
                {
                    "iss.meta": "off",
                    "iss.only": "securities,marketdata",
                    "securities.columns": "SECID,INSTRID,STATUS",
                    "marketdata.columns": "SECID,VALTODAY",
                },
            )
            sec_md = parse_iss_block(mb, mct, "securities")
            md_rows = parse_iss_block(mb, mct, "marketdata")
            cands = select_eqin_candidates(sec_md, md_rows, prefilter_n=pre_n)
            fetch_set = sorted(set(cands) | set(clean))
            fetch_from = min(from_date, today_msk - timedelta(days=45))
            adv_map: dict[str, Decimal] = {}
            for t in fetch_set:
                try:
                    h_rows = _fetch_main_history_rows(
                        client,
                        board_id=class_code,
                        ticker=t,
                        from_date=fetch_from,
                        till_date=till_date,
                    )
                except IssProtocolError as exc:
                    skipped[t] = (
                        f"ISS history fetch error during top-EQIN ranking: {str(exc)[:200]}"
                    )
                    continue
                raw_cache[t] = h_rows
                adv_v, _ = adv20_turnover_from_history(h_rows)
                if adv_v is not None:
                    adv_map[t] = adv_v
            ranked_eqin = sorted(adv_map.items(), key=lambda kv: (-kv[1], kv[0]))[:top_eqin]
            chosen_auto = [t for t, _ in ranked_eqin]
            clean = sorted(set(clean) | set(chosen_auto))
            top_eqin_summary.update(
                {
                    "candidates_evaluated": len(fetch_set),
                    "selected_count": len(chosen_auto),
                    "selected_tickers": chosen_auto,
                    "min_selected_adv20_mln_rub": (
                        str((ranked_eqin[-1][1] / Decimal("1000000")).quantize(Decimal("0.01")))
                        if ranked_eqin
                        else None
                    ),
                    "note_ru": (
                        "Выборка INSTRID == 'EQIN' и STATUS == 'A' (только акции компаний, без БПИФ и фондов "
                        "денежного рынка), рейтинг по среднему денежному обороту VALUE основной сессии "
                        "за последние 20 торговых сессий из ISS history (tradingsession=1). "
                        "Явно переданные в --tickers бумаги добавляются объединением."
                    ),
                }
            )

        for ticker in clean:
            spec = spec_by_ticker.get(ticker)
            if spec is None or spec.currency != "RUB":
                skipped[ticker] = "no TQBR RUB security spec in ISS reference"
                continue
            raw_hist = raw_cache.get(ticker)
            if raw_hist is None:
                raw_hist = _fetch_main_history_rows(
                    client,
                    board_id=class_code,
                    ticker=ticker,
                    from_date=from_date,
                    till_date=till_date,
                )
                raw_cache[ticker] = raw_hist
            bars = parse_daily_history_rows(
                raw_hist,
                session_profile=SessionProfileName.MAIN,
                tradingsession=1,
            )
            _, value_by_d = adv20_turnover_from_history(raw_hist)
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
                        "vr": value_by_d.get(b.trade_session_date),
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
                # bars is append-only (SELECT/INSERT only for moex_app, UPDATE blocked by trigger):
                # ON CONFLICT DO NOTHING never mutates existing rows. New rows carry exact value_rub.
                res = conn.execute(
                    text(
                        "INSERT INTO bars (instrument_uid, timeframe, start_ts, end_ts, open,"
                        " high, low, close, volume_lots, value_rub, is_stale, source, trade_session_date,"
                        " available_ts) VALUES (:uid, '1d', :st, :en, :o, :h, :l, :c, :v, :vr, :stale,"
                        " 'ISS', :tsd, :av) ON CONFLICT DO NOTHING"
                    ),
                    rows_to_insert,
                )
                adv_val, _ = adv20_turnover_from_history(raw_hist)
                counts[ticker] = {
                    "instrument_uid": uid,
                    "completed_rows_in_window": len(rows_to_insert),
                    "new_rows_inserted": int(res.rowcount if res.rowcount is not None else 0),
                    "last_bar_session_date": max(r["tsd"] for r in rows_to_insert).isoformat(),
                    "adv20_mln_rub": (
                        format((adv_val / Decimal("1000000")).quantize(Decimal("0.01")), "f")
                        if adv_val is not None
                        else None
                    ),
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
        "top_eqin": top_eqin_summary,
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
    p.add_argument(
        "--top-eqin",
        type=int,
        default=0,
        help="Also select top-N EQIN company stocks by 20-session main-session turnover VALUE (union with --tickers)",
    )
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
            top_eqin=args.top_eqin,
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
