"""Daily PIT sync of MOEX ISS daily bars (TQBR), MCFTR index and RUSFAR into PostgreSQL.

Lightweight daily updater (no parquet export, no lockbox writes). Inserts only bars whose
conservative availability timestamp `available_ts` (19:15 MSK of trade date — after official
main-session auction settlement is published) has already passed relative to DB/server UTC
clock, with `ON CONFLICT DO NOTHING`. Uses strict TLS (CERT_REQUIRED + hostname check +
pinned NUC root) and never disables verification.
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

from sqlalchemy import bindparam, create_engine, text
from sqlalchemy.engine import URL, Engine, make_url

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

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
from moex_agent.data.iss_tls import build_strict_iss_ssl_context  # noqa: E402
from moex_agent.data.moex_sectors import UNIVERSE_INDEX_CODE  # noqa: E402

INDEX_HISTORY_SERVICE_PATH = "/iss/history/engines/stock/markets/index/securities/MCFTR.json"
IMOEX_CALENDAR_HISTORY_PATH = "/iss/history/engines/stock/markets/index/securities/IMOEX.json"
DEFAULT_NUC_PEM = ROOT / "infra" / "certs" / "russian-trusted-root-ca.crt"


def _bar_times(d: date) -> tuple[datetime, datetime, datetime]:
    start_ts = datetime(d.year, d.month, d.day, 7, 0, tzinfo=UTC)
    end_ts = datetime(d.year, d.month, d.day, 15, 40, tzinfo=UTC)
    avail_ts = datetime(d.year, d.month, d.day, 16, 15, tzinfo=UTC)
    return start_ts, end_ts, avail_ts


def build_verified_ssl_context(nuc_pem_path: Path) -> ssl.SSLContext:
    return build_strict_iss_ssl_context(nuc_pem_path)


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


def _is_share_spec_row(s: Mapping[str, Any], *, include_preferred: bool = True) -> bool:
    if str(s.get("INSTRID")) != "EQIN" or not s.get("SECID"):
        return False
    st = s.get("STATUS")
    if not (st is None or str(st) in ("A", "", "None")):
        return False
    raw_type = s.get("SECTYPE")
    if raw_type is not None and str(raw_type).strip() != "":
        allowed = ("1", "2") if include_preferred else ("1",)
        if str(raw_type).strip() not in allowed:
            return False
    return True


def _dedup_isin_sorted_secids(secids: Iterable[str], isin_by_sec: Mapping[str, str]) -> list[str]:
    out: list[str] = []
    seen_isin: set[str] = set()
    seen_sec: set[str] = set()
    for sec in sorted(secids):
        if sec in seen_sec:
            continue
        seen_sec.add(sec)
        isin = isin_by_sec.get(sec, "").strip()
        if isin and isin in seen_isin:
            continue
        if isin:
            seen_isin.add(isin)
        out.append(sec)
    return out


def select_eqin_candidates(
    securities_rows: Iterable[Mapping[str, Any]],
    marketdata_rows: Iterable[Mapping[str, Any]],
    *,
    prefilter_n: int,
    include_preferred: bool = True,
) -> list[str]:
    """Pure filter of pure company shares (INSTRID='EQIN', SECTYPE 1/2) sorted by supplied marketdata.

    Funds of money market and ETFs (IFTF, IFAY, IFA1 etc.) are excluded structurally by INSTRID
    and SECTYPE (since 22.06.2026 funds trade on TQBR too), never by ticker naming guesses.
    Production top-N universe ranking uses official ADV20 instead of live VALTODAY (weekend
    VALTODAY reflects weekend session turnover and must not drive prefiltering).
    """
    val_by_sec: dict[str, Decimal] = {}
    for m in marketdata_rows:
        raw_v = m.get("VALTODAY")
        val_by_sec[str(m.get("SECID"))] = Decimal(str(raw_v)) if raw_v is not None else Decimal("0")
    isin_by_sec = {
        str(s.get("SECID")): str(s.get("ISIN") or "") for s in securities_rows if s.get("SECID")
    }
    eqin = [
        str(s.get("SECID"))
        for s in securities_rows
        if _is_share_spec_row(s, include_preferred=include_preferred)
    ]
    dedup = _dedup_isin_sorted_secids(eqin, isin_by_sec)
    eqin_sorted = sorted(dedup, key=lambda t: (-val_by_sec.get(t, Decimal("0")), t))
    if prefilter_n <= 0:
        return []
    return eqin_sorted[:prefilter_n]


def _median_dec(vals: Sequence[Decimal]) -> Decimal:
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return (s[mid - 1] + s[mid]) / Decimal("2")


def official_completed_dates(
    index_rows: Iterable[Mapping[str, Any]], now_utc: datetime
) -> list[date]:
    """Official trading dates from IMOEX index history whose main-session bar is available (>=19:15 MSK)."""
    out: set[date] = set()
    for r in index_rows:
        td = r.get("TRADEDATE")
        if td is None or r.get("CLOSE") is None:
            continue
        try:
            d = date.fromisoformat(str(td)[:10])
        except ValueError:
            continue
        if _bar_times(d)[2] <= now_utc:
            out.add(d)
    return sorted(out)


def rank_eqin_by_official_adv20(
    securities_rows: Iterable[Mapping[str, Any]],
    board_rows_by_date: Mapping[date, Sequence[Mapping[str, Any]]],
    win_dates: Sequence[date],
    *,
    min_active_days: int = 15,
    include_preferred: bool = True,
    top_n: int = 100,
) -> dict[str, Any]:
    """Exact ADV20 over a FIXED window of official trading dates using session=3 board totals.

    VALUE is summed over the exact official window (missing/suspended days contribute 0 to the
    numerator, denominator stays len(win_dates)); eligible shares need >= min_active_days
    active days with VALUE>0 and CLOSE present. Deterministic tie-break by SECID.
    """
    if not win_dates:
        raise ValueError("win_dates must be non-empty")
    if min_active_days < 1 or min_active_days > len(win_dates):
        raise ValueError("min_active_days must be in [1, len(win_dates)]")

    sec_list = list(securities_rows)
    isin_by_sec = {
        str(s.get("SECID")): str(s.get("ISIN") or "") for s in sec_list if s.get("SECID")
    }
    allowed_secids = _dedup_isin_sorted_secids(
        [
            str(s.get("SECID"))
            for s in sec_list
            if _is_share_spec_row(s, include_preferred=include_preferred)
        ],
        isin_by_sec,
    )

    day_maps: dict[date, dict[str, tuple[Decimal, bool]]] = {}
    for d in win_dates:
        dm: dict[str, tuple[Decimal, bool]] = {}
        for r in board_rows_by_date.get(d, ()):
            if r.get("TRADINGSESSION") is not None and int(r["TRADINGSESSION"]) != 3:
                continue
            sec = str(r.get("SECID") or "")
            if not sec:
                continue
            raw_v = r.get("VALUE")
            val = Decimal(str(raw_v)) if raw_v is not None else Decimal("0")
            if val < 0:
                val = Decimal("0")
            active = val > 0 and r.get("CLOSE") is not None
            prev = dm.get(sec)
            if prev is None or val > prev[0]:
                dm[sec] = (val, active)
        day_maps[d] = dm

    n_days = len(win_dates)
    eligible: list[tuple[Decimal, Decimal, str, int]] = []
    excluded_under_min = 0
    for sec in allowed_secids:
        vals: list[Decimal] = []
        active_cnt = 0
        for d in win_dates:
            row_v = day_maps[d].get(sec)
            val = row_v[0] if row_v is not None else Decimal("0")
            vals.append(val)
            if row_v is not None and row_v[1]:
                active_cnt += 1
        mean_adv = sum(vals, Decimal("0")) / Decimal(n_days)
        med_adv = _median_dec(vals)
        if active_cnt < min_active_days:
            excluded_under_min += 1
            continue
        if mean_adv <= 0:
            continue
        eligible.append((mean_adv, med_adv, sec, active_cnt))

    eligible.sort(key=lambda x: (-x[0], -x[1], x[2]))
    chosen = [
        {
            "secid": sec,
            "adv_rank": i + 1,
            "adv20_mean_rub": mean_adv,
            "adv20_median_rub": med_adv,
            "active_days_20": active_cnt,
        }
        for i, (mean_adv, med_adv, sec, active_cnt) in enumerate(
            eligible[:top_n] if top_n > 0 else []
        )
    ]
    return {
        "chosen": chosen,
        "candidates_eqin_count": len(allowed_secids),
        "eligible_count": len(eligible),
        "excluded_under_min_active_count": excluded_under_min,
        "min_active_days": min_active_days,
        "window_days": n_days,
    }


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
    chosen_auto_list_for_snapshot: list[str] = []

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
            cal_from = today_msk - timedelta(days=120)
            imoex_rows = fetch_all_iss_history_rows(
                client,
                IMOEX_CALENDAR_HISTORY_PATH,
                {
                    "from": cal_from.isoformat(),
                    "till": till_date.isoformat(),
                    "iss.meta": "off",
                },
            )
            comp_dates = official_completed_dates(imoex_rows, now_utc)
            win_dates = comp_dates[-20:]
            if len(win_dates) < 20:
                raise IssProtocolError(
                    "EQIN_ADV20_WINDOW_TOO_SHORT",
                    f"Only {len(win_dates)} official completed dates available for ADV20 window",
                )
            board_by_date: dict[date, list[dict[str, Any]]] = {}
            s3_path = f"/iss/history/engines/stock/markets/shares/sessions/3/boards/{class_code}/securities.json"
            for wd in win_dates:
                board_by_date[wd] = fetch_all_iss_history_rows(
                    client,
                    s3_path,
                    {"date": wd.isoformat(), "iss.meta": "off"},
                )
            rank_res = rank_eqin_by_official_adv20(
                spec_rows,
                board_by_date,
                win_dates,
                min_active_days=15,
                include_preferred=True,
                top_n=top_eqin,
            )
            chosen_items: list[dict[str, Any]] = rank_res["chosen"]
            chosen_auto = [str(c["secid"]) for c in chosen_items]
            chosen_auto_list_for_snapshot = chosen_auto
            fetch_set = sorted(set(chosen_auto) | set(clean))
            fetch_from = min(from_date, today_msk - timedelta(days=45))
            for t in chosen_auto:
                if t in raw_cache:
                    continue
                try:
                    raw_cache[t] = _fetch_main_history_rows(
                        client,
                        board_id=class_code,
                        ticker=t,
                        from_date=fetch_from,
                        till_date=till_date,
                    )
                except IssProtocolError as exc:
                    skipped[t] = (
                        f"ISS history fetch error during top-EQIN prefetch: {str(exc)[:200]}"
                    )
            clean = fetch_set
            top_eqin_summary.update(
                {
                    "candidates_evaluated": rank_res["candidates_eqin_count"],
                    "eligible_count": rank_res["eligible_count"],
                    "excluded_under_min_active_count": rank_res["excluded_under_min_active_count"],
                    "min_active_days_required": 15,
                    "window_start": win_dates[0].isoformat(),
                    "window_end": win_dates[-1].isoformat(),
                    "selected_count": len(chosen_auto),
                    "selected_tickers": chosen_auto,
                    "min_selected_adv20_mln_rub": (
                        format(
                            (chosen_items[-1]["adv20_mean_rub"] / Decimal("1000000")).quantize(
                                Decimal("0.01")
                            ),
                            "f",
                        )
                        if chosen_items
                        else None
                    ),
                    "note_ru": (
                        "Выборка INSTRID == 'EQIN', SECTYPE in ('1','2') и активный статус (без БПИФ и паёв фондов "
                        "денежного рынка на TQBR с 22.06.2026), дедуп по ISIN. ADV20 — средний официальный денежный "
                        "оборот дня (ISS session=3) по ФИКСИРОВАННОМУ окну последних 20 завершённых официальных торговых "
                        "дней календаря IMOEX с доступностью >= 19:15 МСК, минимум 15 активных дней из 20 (день паузы "
                        "с VALUE=0 входит в знаменатель 20). Живой VALTODAY текущего/выходного дня в отборе не используется. "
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

        if top_eqin > 0 and chosen_auto_list_for_snapshot:
            with engine.begin() as conn:
                m_inst_rows = (
                    conn.execute(
                        text(
                            "SELECT instrument_uid, ticker FROM instruments"
                            " WHERE class_code = :cc AND ticker IN :ts"
                        ).bindparams(bindparam("ts", expanding=True)),
                        {"cc": class_code, "ts": chosen_auto_list_for_snapshot},
                    )
                    .mappings()
                    .all()
                )
                m_snap_rows = [
                    {
                        "ic": UNIVERSE_INDEX_CODE,
                        "uid": str(r["instrument_uid"]),
                        "t": str(r["ticker"]),
                        "ef": today_msk,
                        "et": today_msk + timedelta(days=1),
                        "src": "MOEX_ISS_EQIN_ADV20_SYNC",
                        "av": now_utc,
                    }
                    for r in m_inst_rows
                ]
                snap_res = (
                    conn.execute(
                        text(
                            "INSERT INTO index_constituents_history (index_code, instrument_uid,"
                            " ticker, effective_from, effective_to, weight, source, available_ts)"
                            " VALUES (:ic, :uid, :t, :ef, :et, NULL, :src, :av)"
                            " ON CONFLICT DO NOTHING"
                        ),
                        m_snap_rows,
                    )
                    if m_snap_rows
                    else None
                )
                top_eqin_summary["universe_snapshot_tickers"] = len(m_snap_rows)
                top_eqin_summary["universe_snapshot_rows_inserted"] = int(
                    snap_res.rowcount
                    if snap_res is not None and snap_res.rowcount is not None
                    else 0
                )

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
