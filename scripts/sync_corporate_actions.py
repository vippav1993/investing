"""Append-only PIT sync of corporate actions (dividends, splits) into PostgreSQL.

Sources (strict TLS, pinned NUC root, no verification disabling):
- Splits: MOEX ISS `/iss/statistics/engines/stock/splits/{ticker}.json` (secid exact match; `tradedate` is the
  first trading date in new share units; price factor = before/after).
- Dividends: T-Invest `InstrumentsService` read-only methods `Shares` and `GetDividends` ONLY (never any
  order/trading RPC). Uses T-Invest broker `last_buy_date` and gross `dividend_net` (verified to be gross
  cash per current share unit, e.g. LKOH 535.0, SBER 37.64, T pre-split 3.5 in post-split units).

Storage is strictly INSERT ... ON CONFLICT DO NOTHING (no UPDATE/DELETE anywhere):
- `corporate_actions` and `price_adjustments` both grant SELECT, INSERT to moex_app (least privilege).
- Dividend price factors `k_div` are written to `price_adjustments` ONLY after the first main-session bar
  strictly after `last_buy_date` has been observed in `bars` (ex-gap has factually occurred). Upcoming
  dividends exist only in `corporate_actions` for veto windows and are never applied to prices early.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine, make_url

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from moex_agent.brokers.tinvest.gen import instruments_pb2  # noqa: E402
from moex_agent.brokers.tinvest.transport import (  # noqa: E402
    GrpcAioTransport,
    default_grpc_root_certificates,
)
from moex_agent.core.enums import SessionProfileName  # noqa: E402
from moex_agent.core.time import MSK  # noqa: E402
from moex_agent.data.corporate_calendar import (  # noqa: E402
    SessionSettlement,
    SplitEvent,
    build_session_settlement_map,
    dividend_three_dates,
    official_moex_holiday_overrides_2026_2027,
    plan_dividend_price_adjustment,
)
from moex_agent.data.iss import IssProtocolError, parse_iss_block  # noqa: E402
from moex_agent.data.iss_phase1 import IssHttpClient  # noqa: E402
from sync_daily_iss_bars import (  # noqa: E402
    DEFAULT_NUC_PEM,
    build_verified_ssl_context,
    fetch_all_iss_history_rows,
)

INSTRUMENTS_GRPC_SERVICE = "tinkoff.public.invest.api.contract.v1.InstrumentsService"
DEFAULT_TINVEST_ENDPOINT = "invest-public-api.tbank.ru:443"
SOURCE_TINVEST_DIV = "TINVEST_INSTRUMENTS"
SOURCE_TINVEST_BACKADJ = "TINVEST_DIV_BACKADJ"
SOURCE_ISS_SPLITS = "MOEX_ISS_SPLITS"
K_QUANTUM = Decimal("0.000000000001")


def quotation_to_decimal(units: int, nano: int) -> Decimal:
    return Decimal(units) + Decimal(nano) / Decimal("1000000000")


def timestamp_utc_date(ts: Any) -> date | None:
    if ts is None or int(getattr(ts, "seconds", 0)) <= 0:
        return None
    dt_val: datetime = ts.ToDatetime(tzinfo=UTC)
    return dt_val.date()


async def fetch_tinvest_reference(
    *,
    token: str,
    endpoint: str,
    nuc_pem_path: Path,
    tickers: Sequence[str],
    timeout_s: float = 25.0,
) -> dict[str, dict[str, Any]]:
    """Read-only Shares + GetDividends via T-Invest InstrumentsService over pinned TLS."""
    if not token.strip():
        raise ValueError("T-Invest token is empty (set TINVEST_SANDBOX_TOKEN or TINVEST_TOKEN)")
    roots = default_grpc_root_certificates(extra_pinned_root_pem=[nuc_pem_path.read_bytes()])
    transport = GrpcAioTransport(endpoint, SecretStr(token.strip()), root_certificates=roots)
    out: dict[str, dict[str, Any]] = {}
    try:
        sh = await transport.unary(
            service=INSTRUMENTS_GRPC_SERVICE,
            method="Shares",
            request=instruments_pb2.InstrumentsRequest(),
            response_type=instruments_pb2.SharesResponse,
            timeout_s=timeout_s,
        )
        share_by_ticker: dict[str, Any] = {}
        for s in sh.instruments:
            if str(s.class_code) == "TQBR":
                share_by_ticker[str(s.ticker)] = s
        for ticker in tickers:
            s = share_by_ticker.get(ticker)
            if s is None:
                out[ticker] = {"error": "Ticker not found in T-Invest TQBR Shares reference"}
                continue
            try:
                dv = await transport.unary(
                    service=INSTRUMENTS_GRPC_SERVICE,
                    method="GetDividends",
                    request=instruments_pb2.GetDividendsRequest(instrument_id=str(s.figi)),
                    response_type=instruments_pb2.GetDividendsResponse,
                    timeout_s=timeout_s,
                )
            except Exception as exc:
                out[ticker] = {
                    "figi": str(s.figi),
                    "lot": int(s.lot),
                    "sector": str(s.sector or ""),
                    "error": f"GetDividends RPC failed: {type(exc).__name__}: {str(exc)[:160]}",
                }
                continue
            divs: list[dict[str, Any]] = []
            for d in dv.dividends:
                dtype = str(d.dividend_type or "")
                rd = timestamp_utc_date(d.record_date if d.HasField("record_date") else None)
                lb = timestamp_utc_date(d.last_buy_date if d.HasField("last_buy_date") else None)
                pd_ = timestamp_utc_date(d.payment_date if d.HasField("payment_date") else None)
                ca_dt = (
                    d.created_at.ToDatetime(tzinfo=UTC)
                    if d.HasField("created_at") and int(d.created_at.seconds) > 0
                    else None
                )
                mv = d.dividend_net
                amount = quotation_to_decimal(int(mv.units), int(mv.nano))
                ccy = str(mv.currency or "rub").upper()
                if ccy in ("RUR", "RUBLE"):
                    ccy = "RUB"
                divs.append(
                    {
                        "record_date": rd,
                        "last_buy_date": lb,
                        "payment_date": pd_,
                        "dividend_type": dtype or "Regular Cash",
                        "status": "CANCELLED" if dtype == "Cancelled" else "ACTIVE",
                        "amount": amount if amount > 0 else None,
                        "currency": ccy[:3],
                        "created_at_utc": ca_dt,
                    }
                )
            out[ticker] = {
                "figi": str(s.figi),
                "lot": int(s.lot),
                "sector": str(s.sector or ""),
                "dividends": divs,
            }
    finally:
        await transport.close()
    return out


def _fetch_split_events(client: IssHttpClient, ticker: str) -> list[SplitEvent]:
    body, ct = client.get_body(
        f"/iss/statistics/engines/stock/splits/{ticker}.json",
        {"iss.meta": "off", "iss.only": "splits"},
    )
    rows = parse_iss_block(body, ct, "splits")
    out: list[SplitEvent] = []
    for r in rows:
        if str(r.get("secid")) != ticker:
            continue
        raw_d = r.get("tradedate")
        raw_b, raw_a = r.get("before"), r.get("after")
        if raw_d is None or raw_b is None or raw_a is None:
            continue
        b, a = Decimal(str(raw_b)), Decimal(str(raw_a))
        if b <= 0 or a <= 0:
            continue
        out.append(SplitEvent(resume_date=date.fromisoformat(str(raw_d)), before=b, after=a))
    out.sort(key=lambda sp: sp.resume_date)
    return out


def _fetch_sessions_context(
    client: IssHttpClient, today_msk: date, horizon_days: int = 90
) -> tuple[list[SessionSettlement], int, str]:
    """Build settlement session map from observed ISS sessions 1 & 5 plus NCC non-settle calendar."""
    note_parts: list[str] = []
    main_dates: set[date] = set()
    weekend_sessions: dict[date, date] = {}
    non_settle: set[date] = set()

    try:
        h1 = client.fetch_daily_history(
            board_id="TQBR",
            ticker="SBER",
            from_date=today_msk - timedelta(days=650),
            till_date=today_msk,
            session_profile=SessionProfileName.MAIN,
        )
        main_dates = {b.trade_session_date for b in h1}
        note_parts.append(f"ISS sessions/1 Сбер: {len(main_dates)} дат ОС")
    except IssProtocolError as exc:
        note_parts.append(
            f"ISS sessions/1 недоступна ({str(exc)[:80]}) — расчёт по календарным будням"
        )

    try:
        h5 = fetch_all_iss_history_rows(
            client,
            "/iss/history/engines/stock/markets/shares/sessions/5/boards/TQBR/securities/SBER.json",
            {"from": (today_msk - timedelta(days=650)).isoformat(), "tradingsession": 5},
        )
        for r in h5:
            if r.get("CLOSE") is None or r.get("TRADEDATE") is None:
                continue
            cd = date.fromisoformat(str(r["TRADEDATE"]))
            tsd_raw = r.get("TRADE_SESSION_DATE")
            tsd = date.fromisoformat(str(tsd_raw)) if tsd_raw else cd
            if cd.weekday() >= 5 or cd != tsd:
                weekend_sessions[cd] = tsd
        note_parts.append(f"ISS sessions/5 Сбер: {len(weekend_sessions)} ДСВД")
    except IssProtocolError as exc:
        note_parts.append(
            f"ISS sessions/5 недоступна ({str(exc)[:80]}) — будущие ДСВД моделируются"
        )

    try:
        body, ct = client.get_body(
            "/iss/rms/engines/stock/objects/settlementscalendar.json",
            {"iss.meta": "off", "iss.only": "settlements_calendar"},
        )
        rows = parse_iss_block(body, ct, "settlements_calendar")
        for r in rows:
            if (
                str(r.get("currencyid")) == "RUB"
                and r.get("stock_market") is not None
                and int(r["stock_market"]) == 0
            ):
                non_settle.add(date.fromisoformat(str(r["tradedate"])))
        note_parts.append(
            f"NCC settlementscalendar RUB: {len(non_settle)} неторговых/нерасчётных дней"
        )
    except IssProtocolError as exc:
        note_parts.append(f"NCC settlementscalendar недоступен ({str(exc)[:80]})")

    extra_ns, extra_hds, no_ds = official_moex_holiday_overrides_2026_2027()
    smap = build_session_settlement_map(
        main_session_dates=main_dates,
        weekend_sessions=weekend_sessions,
        non_settle_dates=non_settle,
        horizon_after=today_msk,
        horizon_days=horizon_days,
        extra_non_settle=extra_ns,
        extra_holiday_ds=extra_hds,
        no_ds_dates=no_ds,
    )
    return smap, len(weekend_sessions), "; ".join(note_parts)


def _load_main_bars_from_db(
    conn: Any, instrument_uid: str, as_of: datetime
) -> list[tuple[date, Decimal]]:
    rows = (
        conn.execute(
            text(
                "SELECT trade_session_date, close, start_ts FROM bars"
                " WHERE instrument_uid = :u AND timeframe = '1d' AND is_stale = FALSE"
                " AND source = 'ISS' AND end_ts <= :now AND available_ts <= :now"
                " ORDER BY start_ts ASC"
            ),
            {"u": instrument_uid, "now": as_of},
        )
        .mappings()
        .all()
    )
    by_d: dict[date, Decimal] = {}
    for r in rows:
        st = r["start_ts"]
        d_val = (
            r["trade_session_date"]
            if r["trade_session_date"] is not None
            else st.astimezone(MSK).date()
        )
        if isinstance(d_val, date) and d_val not in by_d:
            by_d[d_val] = Decimal(str(r["close"]))
    return sorted(by_d.items(), key=lambda kv: kv[0])


def run_corporate_sync(
    *,
    engine: Engine,
    tickers: list[str],
    nuc_pem_path: Path = DEFAULT_NUC_PEM,
    token_env_preference: tuple[str, ...] = ("TINVEST_TOKEN", "TINVEST_SANDBOX_TOKEN"),
    tinvest_endpoint: str = DEFAULT_TINVEST_ENDPOINT,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    clean_explicit = sorted({t.strip().upper() for t in tickers if t.strip()})
    with engine.connect() as conn:
        db_tickers = [
            str(r[0])
            for r in conn.execute(
                text(
                    "SELECT DISTINCT ticker FROM instruments"
                    " WHERE class_code = 'TQBR' AND asset_type = 'EQUITY' AND ticker <> 'MCFTR'"
                    " ORDER BY ticker ASC"
                )
            ).fetchall()
        ]
        uid_rows = conn.execute(
            text("SELECT instrument_uid, ticker FROM instruments WHERE class_code = 'TQBR'")
        ).fetchall()
        uid_by_ticker = {str(r[1]): str(r[0]) for r in uid_rows}

    target_tickers = sorted(set(db_tickers) | set(clean_explicit))
    if not target_tickers:
        raise ValueError("No TQBR equity tickers found in DB or --tickers")

    token = ""
    used_token_env = ""
    for env_name in token_env_preference:
        v = os.environ.get(env_name, "").strip()
        if v:
            token = v
            used_token_env = env_name
            break

    ref_data = asyncio.run(
        fetch_tinvest_reference(
            token=token,
            endpoint=tinvest_endpoint,
            nuc_pem_path=nuc_pem_path,
            tickers=target_tickers,
            timeout_s=timeout_s,
        )
    )

    ctx = build_verified_ssl_context(nuc_pem_path)
    today_msk = datetime.now(MSK).date()
    now_utc = datetime.now(UTC)
    min_record_date = today_msk - timedelta(days=560)
    max_record_date = today_msk + timedelta(days=240)

    per_ticker: dict[str, dict[str, Any]] = {}
    totals = {
        "corporate_actions_inserted": 0,
        "price_adjustments_inserted": 0,
        "dividend_rows_considered": 0,
        "splits_considered": 0,
    }
    errors: dict[str, str] = {}

    with IssHttpClient(ssl_context=ctx, timeout_s=timeout_s) as client:
        sessions_map, ds_count, cal_note = _fetch_sessions_context(client, today_msk)

        for ticker in target_tickers:
            uid = uid_by_ticker.get(ticker)
            t_ref = ref_data.get(ticker) or {}
            t_err = t_ref.get("error")
            stats: dict[str, Any] = {
                "dividends_seen": 0,
                "ca_inserted": 0,
                "pa_inserted": 0,
                "splits_seen": 0,
                "notes": [],
            }
            if t_err:
                stats["notes"].append(str(t_err))

            try:
                splits = _fetch_split_events(client, ticker)
            except IssProtocolError as exc:
                splits = []
                stats["notes"].append(f"ISS splits endpoint error: {str(exc)[:120]}")

            stats["splits_seen"] = len(splits)
            totals["splits_considered"] += len(splits)

            if uid is None:
                errors[ticker] = (
                    "instrument not present in instruments table — run sync_daily_iss_bars first"
                )
                per_ticker[ticker] = stats
                continue

            divs_raw: list[dict[str, Any]] = t_ref.get("dividends") or []
            divs: list[dict[str, Any]] = []
            for d in divs_raw:
                rd = d.get("record_date")
                if not isinstance(rd, date) or rd < min_record_date or rd > max_record_date:
                    continue
                divs.append(d)
            stats["dividends_seen"] = len(divs)
            totals["dividend_rows_considered"] += len(divs)

            try:
                with engine.connect() as conn_ro:
                    main_bars = _load_main_bars_from_db(conn_ro, uid, now_utc)
            except Exception as exc:
                errors[ticker] = f"DB read bars failed: {type(exc).__name__}: {str(exc)[:160]}"
                per_ticker[ticker] = stats
                continue

            with engine.begin() as conn:
                for sp in splits:
                    ex_d = sp.resume_date
                    av_ts = datetime.combine(ex_d, time(0, 0), tzinfo=UTC)
                    if av_ts > now_utc:
                        av_ts = now_utc
                    fac = (sp.price_factor).quantize(K_QUANTUM, rounding=ROUND_HALF_UP)
                    r1 = conn.execute(
                        text(
                            "INSERT INTO price_adjustments (instrument_uid, ex_date, action_type,"
                            " adjustment_factor, cash_amount, currency, source, available_ts)"
                            " VALUES (:u, :exd, 'SPLIT', :fac, NULL, 'RUB', :src, :av)"
                            " ON CONFLICT DO NOTHING"
                        ),
                        {"u": uid, "exd": ex_d, "fac": fac, "src": SOURCE_ISS_SPLITS, "av": av_ts},
                    )
                    stats["pa_inserted"] += max(0, int(r1.rowcount or 0))
                    r2 = conn.execute(
                        text(
                            "INSERT INTO corporate_actions (instrument_uid, action_type, status,"
                            " ex_date, ratio_new, ratio_old, currency, source, available_ts)"
                            " VALUES (:u, 'SPLIT', 'ACTIVE', :exd, :rn, :ro, 'RUB', :src, :av)"
                            " ON CONFLICT DO NOTHING"
                        ),
                        {
                            "u": uid,
                            "exd": ex_d,
                            "rn": sp.after,
                            "ro": sp.before,
                            "src": SOURCE_ISS_SPLITS,
                            "av": av_ts,
                        },
                    )
                    stats["ca_inserted"] += max(0, int(r2.rowcount or 0))

                for d in divs:
                    rec_date: date = d["record_date"]
                    lb: date | None = d.get("last_buy_date")
                    pd_: date | None = d.get("payment_date")
                    amt: Decimal | None = d.get("amount")
                    ccy = str(d.get("currency") or "RUB")
                    status = str(d.get("status") or "ACTIVE")
                    ca_dt: datetime | None = d.get("created_at_utc")
                    av_d = min(ca_dt, now_utc) if ca_dt is not None else now_utc
                    if av_d < datetime(2020, 1, 1, tzinfo=UTC):
                        av_d = now_utc

                    ex_cal_est: date | None = None
                    if status != "CANCELLED" and lb is not None:
                        dd = dividend_three_dates(rec_date, sessions_map, last_buy_hint=lb)
                        ex_cal_est = dd.ex_cal
                    ex_col = ex_cal_est or (lb + timedelta(days=1) if lb is not None else rec_date)

                    r_ca = conn.execute(
                        text(
                            "INSERT INTO corporate_actions (instrument_uid, action_type, dividend_type,"
                            " status, record_date, last_buy_date, ex_date, payment_date, amount_per_share,"
                            " currency, source, available_ts)"
                            " VALUES (:u, 'DIVIDEND', :dt, :st, :rd, :lb, :exd, :pd, :amt, :ccy, :src, :av)"
                            " ON CONFLICT DO NOTHING"
                        ),
                        {
                            "u": uid,
                            "dt": str(d.get("dividend_type") or "")[:80],
                            "st": status,
                            "rd": rec_date,
                            "lb": lb,
                            "exd": ex_col,
                            "pd": pd_,
                            "amt": amt,
                            "ccy": ccy,
                            "src": SOURCE_TINVEST_DIV,
                            "av": av_d,
                        },
                    )
                    stats["ca_inserted"] += max(0, int(r_ca.rowcount or 0))

                    if (
                        status == "ACTIVE"
                        and amt is not None
                        and amt > 0
                        and ccy == "RUB"
                        and lb is not None
                        and rec_date >= min_record_date
                    ):
                        plan = plan_dividend_price_adjustment(
                            main_bars_asc=main_bars,
                            last_buy_date=lb,
                            dividend_current_units=amt,
                            splits=splits,
                            today_msk=today_msk,
                        )
                        if plan is not None:
                            ex_main_date, k_val = plan
                            k_q = k_val.quantize(K_QUANTUM, rounding=ROUND_HALF_UP)
                            r_pa = conn.execute(
                                text(
                                    "INSERT INTO price_adjustments (instrument_uid, ex_date, action_type,"
                                    " adjustment_factor, cash_amount, currency, source, available_ts)"
                                    " VALUES (:u, :exd, 'DIVIDEND', :fac, :cash, 'RUB', :src, :av)"
                                    " ON CONFLICT DO NOTHING"
                                ),
                                {
                                    "u": uid,
                                    "exd": ex_main_date,
                                    "fac": k_q,
                                    "cash": amt,
                                    "src": SOURCE_TINVEST_BACKADJ,
                                    "av": av_d,
                                },
                            )
                            stats["pa_inserted"] += max(0, int(r_pa.rowcount or 0))
                        else:
                            stats["notes"].append(
                                f"Дивиденд {amt} ₽ (реестр {rec_date.isoformat()}, last_buy {lb.isoformat()}): "
                                "фактор в price_adjustments пока не создан (отсечка на ОС ещё не состоялась "
                                "или нет C_prev — вето берётся из corporate_actions)"
                            )
                    elif status == "ACTIVE" and amt is not None and amt > 0 and ccy != "RUB":
                        stats["notes"].append(
                            f"Пропуск ценового фактора для дивиденда в валюте {ccy} ({amt} {ccy}, реестр {rec_date.isoformat()}): "
                            "без FX-курса корректировать RUB-цену нельзя (защита от смешения валют)"
                        )

            totals["corporate_actions_inserted"] += int(stats["ca_inserted"])
            totals["price_adjustments_inserted"] += int(stats["pa_inserted"])
            per_ticker[ticker] = stats

    return {
        "ok": len(errors) == 0,
        "tickers_targeted": len(target_tickers),
        "tickers_processed": len(per_ticker),
        "totals": totals,
        "token_env_used": used_token_env or None,
        "tinvest_endpoint": tinvest_endpoint,
        "sessions_calendar_note_ru": cal_note,
        "observed_ds_sessions": ds_count,
        "errors": errors,
        "per_ticker_sample": {k: per_ticker[k] for k in sorted(per_ticker)[:8]},
        "as_of_sync_utc": now_utc.isoformat(),
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Sync dividends (T-Invest read-only) and splits (MOEX ISS) into corporate_actions and price_adjustments"
    )
    p.add_argument(
        "--tickers",
        default="",
        help="Optional comma-separated extra tickers (DB TQBR EQUITY tickers are always included)",
    )
    p.add_argument("--nuc-root-crt", type=Path, default=DEFAULT_NUC_PEM)
    p.add_argument("--tinvest-endpoint", default=DEFAULT_TINVEST_ENDPOINT)
    p.add_argument("--database-url-env", default="DATABASE_URL")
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
        out = run_corporate_sync(
            engine=engine,
            tickers=[t.strip() for t in args.tickers.split(",") if t.strip()],
            nuc_pem_path=args.nuc_root_crt,
            tinvest_endpoint=args.tinvest_endpoint,
            timeout_s=args.timeout_s,
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if not out["errors"] else 3
    except Exception as exc:
        print(
            f"ОШИБКА синхронизации корпоративных действий: {type(exc).__name__}: {str(exc)[:400]}",
            file=sys.stderr,
        )
        return 3
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
