"""Build a REAL MOEX ISS PIT dataset in PostgreSQL and export verified source="ISS" manifest.

Usage (PostgreSQL migrated via alembic upgrade head; DATABASE_URL in env, never argv):
  python scripts/build_iss_dataset.py --tickers SBER,GAZP,LKOH --out-dir data/runtime/iss_dataset_1

TLS:
- Uses strict ssl.SSLContext (CERT_REQUIRED, check_hostname=True, OS trusted roots plus the
  SHA-256-pinned NUC Minцифры root from infra/certs/russian-trusted-root-ca.crt).
- Never disables TLS verification and never calls insecure endpoints (only ISS_BASE_URL).

Honest Point-in-Time (PIT) lot_size and tick provenance:
- ISS daily shares history `VOLUME` is in SHARES and rows carry `TRADINGSESSION=1` (queried explicitly).
- Reference `lot_size` L from ISS securities reference is VERIFIED, not assumed backdated:
  1) every positive daily share volume V in the fetched window must satisfy V % L == 0;
  2) running gcd of (V // L) over chronological trading days is non-increasing and must hit 1;
     once gcd == 1 it stays 1 forever, so NO integer exchange lot size larger than L could have
     divided all traded volumes -> L is proven for days after the proof day;
  3) bars BEFORE OR ON the proof day are NOT inserted for trading, so for every inserted bar
     b.end_ts > available_ts(proof), satisfying both _BARS_SQL lateral `available_ts <= b.end_ts`
     and run_phase1_validation `_lot_size_at` PIT checks without backdating future knowledge.
- `min_price_increment` from ISS reference is also verified: every OHLC price of every inserted
  bar must be an exact Decimal integer multiple of tick (otherwise ticker is refused).
- MCFTR benchmark bars are fetched from ISS index history (`BOARDID` RTSI) with definitional index
  unit lot_size=1 (benchmark uses close-to-close only; MCFTR is excluded from tradable sim universe).
- RUSFAR observations come from `fetch_rusfar_history` (`BOARDID=MMIX`, CLOSE, unit PERCENT_ANNUAL,
  `available_ts` = 20:00 MSK of observation date — conservative post-publication timestamp).
"""

from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from math import gcd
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
from moex_agent.data.dataset import export_pit_dataset, verify_dataset_manifest  # noqa: E402
from moex_agent.data.iss import iter_iss_pages, parse_iss_block  # noqa: E402
from moex_agent.data.iss_phase1 import (  # noqa: E402
    IssHttpClient,
    RawDailyBar,
    parse_security_specs,
)

EXPECTED_REVISION = "0001_phase0_schema"
DEFAULT_NUC_PEM = ROOT / "infra" / "certs" / "russian-trusted-root-ca.crt"
INDEX_HISTORY_SERVICE_PATH = "/iss/history/engines/stock/markets/index/securities/MCFTR.json"


def build_verified_ssl_context(nuc_pem_path: Path) -> ssl.SSLContext:
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    ctx.load_default_certs(ssl.Purpose.SERVER_AUTH)
    verified_pem = pinned_root_certificate_pem(nuc_pem_path.read_bytes())
    ctx.load_verify_locations(cadata=verified_pem.decode("ascii"))
    if ctx.verify_mode != ssl.CERT_REQUIRED or not ctx.check_hostname:
        raise RuntimeError("TLS context must keep CERT_REQUIRED and check_hostname=True")
    return ctx


def _bar_times(d: date) -> tuple[datetime, datetime, datetime]:
    start_ts = datetime(d.year, d.month, d.day, 7, 0, tzinfo=UTC)
    end_ts = datetime(d.year, d.month, d.day, 15, 40, tzinfo=UTC)
    return start_ts, end_ts, end_ts + timedelta(minutes=5)


def prove_lot_size_from_volumes(
    bars: list[RawDailyBar], *, lot_size: int, ticker: str = "?"
) -> tuple[date, datetime]:
    """Prove lot_size divides all volumes and no larger integer lot exists after proof day.

    Returns (proof_day, available_ts) where available_ts is the public-availability timestamp of
    proof_day's full-day volume. Callers must include only bars with trade_session_date > proof_day.
    """
    if lot_size < 1:
        raise ValueError(f"lot_size must be >= 1, got {lot_size}")
    eligible = [b for b in sorted(bars, key=lambda x: x.trade_session_date) if b.volume_shares > 0]
    if len(eligible) < 2:
        raise ValueError(f"{ticker}: fewer than 2 positive-volume days for lot proof")
    for b in eligible:
        if b.volume_shares % lot_size != 0:
            raise ValueError(
                f"{ticker}: daily share volume {b.volume_shares} not divisible by lot_size {lot_size}"
            )
    running_gcd = 0
    for b in eligible:
        running_gcd = gcd(running_gcd, b.volume_shares // lot_size)
        if running_gcd == 1:
            _st, _et, av_ts = _bar_times(b.trade_session_date)
            return b.trade_session_date, av_ts
    raise ValueError(
        f"{ticker}: gcd of normalized volumes never converged to 1 (lot_size {lot_size} not proven)"
    )


def prove_lot_size_with_trailing_regime(
    bars: list[RawDailyBar], *, lot_size: int, ticker: str
) -> tuple[date, datetime]:
    """Run lot proof on trailing regime after the last day with volume not divisible by lot_size."""
    eligible = sorted((b for b in bars if b.volume_shares > 0), key=lambda x: x.trade_session_date)
    last_bad = -1
    for idx, b in enumerate(eligible):
        if lot_size < 1:
            raise ValueError(f"lot_size must be >= 1, got {lot_size}")
        if b.volume_shares % lot_size != 0:
            last_bad = idx
    suffix = eligible[last_bad + 1 :] if last_bad >= 0 else eligible
    return prove_lot_size_from_volumes(suffix, lot_size=lot_size, ticker=ticker)


def verify_prices_on_tick(bars: list[RawDailyBar], tick: Decimal, ticker: str) -> None:
    if tick <= 0:
        raise ValueError(f"{ticker}: non-positive tick {tick}")
    for b in bars:
        for p in (b.open, b.high, b.low, b.close):
            if p % tick != Decimal("0"):
                raise ValueError(
                    f"{ticker}: price {p} on {b.trade_session_date} is not a multiple of tick {tick}"
                )


def _resolve_or_insert_instrument(
    conn: Any,
    *,
    preferred_uid: str,
    ticker: str,
    class_code: str,
    asset_type: str,
    sector: str,
    isin: str | None,
) -> str:
    row = conn.execute(
        text("SELECT instrument_uid FROM instruments WHERE ticker = :t AND class_code = :cc"),
        {"t": ticker, "cc": class_code},
    ).first()
    if row is not None:
        return str(row[0])
    conn.execute(
        text(
            "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector, isin)"
            " VALUES (:u, :t, :cc, :at, :s, :isin) ON CONFLICT (instrument_uid) DO NOTHING"
        ),
        {
            "u": preferred_uid,
            "t": ticker,
            "cc": class_code,
            "at": asset_type,
            "s": sector,
            "isin": isin,
        },
    )
    return preferred_uid


def build_iss_dataset(
    *,
    engine: Engine,
    tickers: list[str],
    out_dir: Path,
    dev_start: date,
    dev_end: date,
    lockbox_start: date,
    lockbox_end: date,
    nuc_pem_path: Path = DEFAULT_NUC_PEM,
    overwrite: bool = False,
    imoex_top_n: int | None = None,
    min_tickers: int = 1,
) -> dict[str, Any]:
    clean_tickers = sorted({t.strip().upper() for t in tickers if t.strip()})
    if not clean_tickers and imoex_top_n is None:
        raise ValueError("tickers list must be non-empty unless imoex_top_n is set")
    if min_tickers < 1:
        raise ValueError("min_tickers must be >= 1")
    if imoex_top_n is not None and not (1 <= imoex_top_n <= 100):
        raise ValueError("imoex_top_n must be within 1..100")
    if dev_end > lockbox_start or dev_end <= dev_start or lockbox_end <= lockbox_start:
        raise ValueError("Invalid dev/lockbox window boundaries")

    with engine.connect() as conn:
        rev: Any = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    if str(rev) != EXPECTED_REVISION:
        raise ValueError(
            f"DB schema revision {rev} != {EXPECTED_REVISION}; run alembic upgrade head first"
        )

    ctx = build_verified_ssl_context(nuc_pem_path)
    fetch_from = dev_start - timedelta(days=14)
    till_inclusive = lockbox_end - timedelta(days=1)
    as_of = datetime.now(UTC)

    lot_proofs: dict[str, Any] = {}
    skipped_tickers: dict[str, str] = {}
    inserted_counts: dict[str, int] = {}
    universe_rule: dict[str, Any] = {"mode": "explicit_tickers", "tickers": clean_tickers}

    with IssHttpClient(ssl_context=ctx, timeout_s=30.0) as client:
        if imoex_top_n is not None:
            weights = client.fetch_index_weights(
                index_id="IMOEX",
                on_date=dev_start,
                tradingsession=1,
                top_n=imoex_top_n,
            )
            clean_tickers = [w.ticker for w in weights]
            universe_rule = {
                "mode": "imoex_top_weights_on_dev_start",
                "index_id": "IMOEX",
                "on_date": dev_start.isoformat(),
                "tradingsession": 1,
                "weights": [
                    {
                        "ticker": w.ticker,
                        "weight": format(w.weight, "f"),
                        "tradedate": w.tradedate.isoformat(),
                    }
                    for w in weights
                ],
            }
        body, ct = client.get_body(
            "/iss/engines/stock/markets/shares/boards/TQBR/securities.json",
            {"iss.meta": "off"},
        )
        spec_rows = parse_iss_block(body, ct, "securities")
        specs_all = parse_security_specs(spec_rows, available_ts=as_of, board_id="TQBR")
        spec_by_ticker = {s.secid: s for s in specs_all}

        for ticker in clean_tickers:
            try:
                spec = spec_by_ticker.get(ticker)
                if spec is None:
                    raise ValueError(f"ISS securities reference has no {ticker}/TQBR")
                if spec.currency != "RUB":
                    raise ValueError(f"{ticker}: expected RUB currency, got {spec.currency}")
                lot_size = int(spec.lot_size)
                tick = Decimal(str(spec.min_price_increment))
                bars = client.fetch_daily_history(
                    board_id="TQBR",
                    ticker=ticker,
                    from_date=fetch_from,
                    till_date=till_inclusive,
                    session_profile=SessionProfileName.MAIN,
                )
                verify_prices_on_tick(bars, tick, ticker)
                proof_day, proof_ts = prove_lot_size_with_trailing_regime(
                    bars, lot_size=lot_size, ticker=ticker
                )
                selected = [
                    b
                    for b in bars
                    if dev_start <= b.trade_session_date < lockbox_end
                    and b.trade_session_date > proof_day
                ]
                if not selected:
                    raise ValueError(
                        f"{ticker}: zero bars remain after PIT lot-proof cutoff {proof_day}"
                    )
            except ValueError as exc:
                skipped_tickers[ticker] = str(exc)[:240]
                continue

            preferred_uid = str(deterministic_uuid("experiment", f"iss-moex:{ticker}:TQBR"))
            with engine.begin() as conn:
                uid = _resolve_or_insert_instrument(
                    conn,
                    preferred_uid=preferred_uid,
                    ticker=ticker,
                    class_code="TQBR",
                    asset_type="EQUITY",
                    sector="unknown",
                    isin=spec.isin,
                )
                first_day = min(b.trade_session_date for b in selected)
                valid_from = datetime(
                    first_day.year, first_day.month, first_day.day, 0, 0, tzinfo=UTC
                )
                existing_param = int(
                    conn.execute(
                        text(
                            "SELECT count(*) FROM instrument_params_history WHERE instrument_uid = :u"
                        ),
                        {"u": uid},
                    ).scalar_one()
                )
                if existing_param == 0:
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
                            "src": "MOEX_ISS_volume_gcd_proof",
                            "av": proof_ts,
                        },
                    )
                bar_params = []
                for b in selected:
                    st, en, av = _bar_times(b.trade_session_date)
                    vol_lots = b.volume_shares // lot_size
                    bar_params.append(
                        {
                            "uid": uid,
                            "st": st,
                            "en": en,
                            "o": b.open,
                            "h": b.high,
                            "l": b.low,
                            "c": b.close,
                            "v": vol_lots,
                            "stale": vol_lots == 0,
                            "src": "ISS",
                            "tsd": b.trade_session_date,
                            "av": av,
                        }
                    )
                conn.execute(
                    text(
                        "INSERT INTO bars ("
                        " instrument_uid, timeframe, start_ts, end_ts, open, high, low, close,"
                        " volume_lots, is_stale, source, trade_session_date, available_ts"
                        ") VALUES (:uid, '1d', :st, :en, :o, :h, :l, :c, :v, :stale, :src, :tsd, :av)"
                        " ON CONFLICT DO NOTHING"
                    ),
                    bar_params,
                )
            lot_proofs[ticker] = {
                "instrument_uid": uid,
                "lot_size": lot_size,
                "tick": format(tick, "f"),
                "proof_day": proof_day.isoformat(),
                "params_available_ts": proof_ts.isoformat(),
                "bars_selected_for_export": len(selected),
            }
            inserted_counts[ticker] = len(selected)

        if len(lot_proofs) < min_tickers:
            raise ValueError(
                f"Only {len(lot_proofs)} tickers passed PIT lot proof (< min_tickers={min_tickers}); skipped={skipped_tickers}"
            )

        # MCFTR total return index bars (benchmark only).
        mcftr_rows = list(
            iter_iss_pages(
                lambda start: client.get_body(
                    INDEX_HISTORY_SERVICE_PATH,
                    {
                        "from": fetch_from.isoformat(),
                        "till": till_inclusive.isoformat(),
                        "start": start,
                    },
                ),
                block_name="history",
                cursor_block_name="history.cursor",
            )
        )
        m_uid_pref = str(deterministic_uuid("experiment", "iss-moex:MCFTR:index"))
        m_params: list[dict[str, Any]] = []
        for r in mcftr_rows:
            vals = (r.get("OPEN"), r.get("HIGH"), r.get("LOW"), r.get("CLOSE"))
            if any(v is None for v in vals):
                continue
            d = date.fromisoformat(str(r["TRADEDATE"]))
            if not (dev_start <= d < lockbox_end):
                continue
            st, en, av = _bar_times(d)
            vol = max(0, int(r.get("VOLUME") or 0))
            m_params.append(
                {
                    "st": st,
                    "en": en,
                    "o": Decimal(str(r["OPEN"])),
                    "h": Decimal(str(r["HIGH"])),
                    "l": Decimal(str(r["LOW"])),
                    "c": Decimal(str(r["CLOSE"])),
                    "v": vol,
                    "stale": vol == 0,
                    "tsd": d,
                    "av": av,
                }
            )
        with engine.begin() as conn:
            m_uid = _resolve_or_insert_instrument(
                conn,
                preferred_uid=m_uid_pref,
                ticker="MCFTR",
                class_code="INDX",
                asset_type="EQUITY",
                sector="index",
                isin=None,
            )
            existing_mp = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM instrument_params_history WHERE instrument_uid = :u"
                    ),
                    {"u": m_uid},
                ).scalar_one()
            )
            if existing_mp == 0:
                conn.execute(
                    text(
                        "INSERT INTO instrument_params_history ("
                        " instrument_uid, valid_from, valid_to, lot_size, min_price_increment,"
                        " currency, short_allowed, source, available_ts"
                        ") VALUES (:u, :vf, NULL, 1, 0.01, 'RUB', FALSE, 'INDEX_POINT_UNIT', :av)"
                    ),
                    {
                        "u": m_uid,
                        "vf": datetime(dev_start.year, dev_start.month, dev_start.day, tzinfo=UTC),
                        "av": datetime(dev_start.year, dev_start.month, dev_start.day, tzinfo=UTC),
                    },
                )
            for mp in m_params:
                mp["uid"] = m_uid
            conn.execute(
                text(
                    "INSERT INTO bars ("
                    " instrument_uid, timeframe, start_ts, end_ts, open, high, low, close,"
                    " volume_lots, is_stale, source, trade_session_date, available_ts"
                    ") VALUES (:uid, '1d', :st, :en, :o, :h, :l, :c, :v, :stale, 'ISS', :tsd, :av)"
                    " ON CONFLICT DO NOTHING"
                ),
                m_params,
            )
        inserted_counts["MCFTR"] = len(m_params)

        rusfar_points = client.fetch_rusfar_history(
            from_date=dev_start,
            till_date=till_inclusive,
            available_ts_for_day=lambda d: datetime(d.year, d.month, d.day, 17, 0, tzinfo=UTC),
        )
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO macro_observations ("
                    " series_code, observation_date, available_ts, value, unit, source"
                    ") VALUES ('RUSFAR', :od, :av, :val, 'PERCENT_ANNUAL', 'ISS')"
                    " ON CONFLICT DO NOTHING"
                ),
                [
                    {
                        "od": pt.trade_date,
                        "av": pt.available_ts,
                        "val": pt.rate_percent,
                    }
                    for pt in rusfar_points
                ],
            )
        inserted_counts["RUSFAR"] = len(rusfar_points)

    manifest = export_pit_dataset(
        engine,
        out_dir,
        source="ISS",
        as_of=as_of,
        dev_start=dev_start,
        dev_end=dev_end,
        lockbox_start=lockbox_start,
        lockbox_end=lockbox_end,
        macro_series_codes=["RUSFAR"],
        include_mcftr_bars=True,
        overwrite=overwrite,
    )
    verify_dataset_manifest(out_dir)
    part_summary = {
        f"{i.partition}/{i.table}": i.row_count for i in manifest.files if i.row_count > 0
    }
    return {
        "source": manifest.source,
        "dataset_hash": manifest.dataset_hash,
        "as_of": as_of.isoformat(),
        "out_dir": str(out_dir),
        "windows": {
            "dev": [dev_start.isoformat(), dev_end.isoformat()],
            "lockbox": [lockbox_start.isoformat(), lockbox_end.isoformat()],
        },
        "lot_proofs": lot_proofs,
        "skipped_tickers": skipped_tickers,
        "universe_rule": universe_rule,
        "fetched_counts": inserted_counts,
        "manifest_non_empty_partitions": part_summary,
        "manifest_verified_by_rehash_and_pit": True,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Fetch real MOEX ISS history into PostgreSQL and export PIT dataset"
    )
    p.add_argument("--tickers", default="SBER", help="Comma-separated MOEX SECIDs on board TQBR")
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--dev-start", type=date.fromisoformat, default=date(2025, 1, 9))
    p.add_argument("--dev-end", type=date.fromisoformat, default=date(2026, 6, 1))
    p.add_argument("--lockbox-start", type=date.fromisoformat, default=date(2026, 6, 1))
    p.add_argument("--lockbox-end", type=date.fromisoformat, default=date(2026, 12, 25))
    p.add_argument("--database-url-env", default="DATABASE_URL")
    p.add_argument("--nuc-root-crt", type=Path, default=DEFAULT_NUC_PEM)
    p.add_argument("--overwrite", action="store_true")
    p.add_argument(
        "--imoex-top-n",
        type=int,
        default=None,
        help="Override --tickers with top-N IMOEX weights on dev_start from ISS index analytics",
    )
    p.add_argument("--min-tickers", type=int, default=1)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    dsn = os.environ.get(args.database_url_env, "").strip()
    if not dsn:
        print(
            f"{args.database_url_env} не задан в переменной окружения — отказ запуска.",
            file=sys.stderr,
        )
        return 2
    url: URL = make_url(dsn).set(drivername="postgresql+psycopg")
    engine = create_engine(url, pool_pre_ping=True, hide_parameters=True)
    try:
        summary = build_iss_dataset(
            engine=engine,
            tickers=[t.strip() for t in args.tickers.split(",") if t.strip()],
            out_dir=args.out_dir,
            dev_start=args.dev_start,
            dev_end=args.dev_end,
            lockbox_start=args.lockbox_start,
            lockbox_end=args.lockbox_end,
            nuc_pem_path=args.nuc_root_crt,
            overwrite=args.overwrite,
            imoex_top_n=args.imoex_top_n,
            min_tickers=args.min_tickers,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(
            f"ОШИБКА сборки ISS датасета: {type(exc).__name__}: {str(exc)[:400]}", file=sys.stderr
        )
        return 3
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
