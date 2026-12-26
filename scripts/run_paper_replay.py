"""Run one paper replay session into PostgreSQL through the real EMS/WAL/L2/ledger/outcomes path.

Usage examples:
  python scripts/run_paper_replay.py --account-id ACC-PAPER-REPLAY-1 --source synthetic --allow-simulated-l2
  python scripts/run_paper_replay.py --account-id ACC-PAPER-BARS-1 --source postgres-bars --ticker SBER --timeframe 1d

Safety:
- Refuses TRADING_ENV=live (both Settings and explicit environment check).
- Simulated L2 approvals require explicit --allow-simulated-l2 and are recorded in audit_log
  with provenance HISTORICAL_SIMULATED_L2_REPLAY. Without the flag, L2 signals/decisions are
  persisted and orders wait for external human nonce (APPROVED_NO_INTENT in UI).
- Requires alembic revision 0001_phase0_schema already applied and an account_id with no prior fills.
- Loads canonical config/risk_limits.yaml when present so (version, sha256) matches other runtime
  writers on a shared DB (risk_limits_versions enforces UNIQUE(kind, version) and UNIQUE(sha256)).
- Replay matching uses a derived top-of-book quote around bar close when replaying bars; this is
  a documented simplified bar-replay quote model, not a broker quote tape.
- `postgres-bars` reads ONE deterministic bar per start_ts (`DISTINCT ON` across sources) and does
  NOT re-insert bars into append-only `bars` (`store_bars_to_db=False`).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from moex_agent.analytics.serialization import api_dict
from moex_agent.core.enums import AutonomyLevel, SessionProfileName, TradingEnv
from moex_agent.core.messages import BarEvent, QuoteEvent
from moex_agent.execution.matching import MatchingInstrumentContext
from moex_agent.execution.paper_session import (
    PaperSessionInstrument,
    PostgresPaperSession,
)
from moex_agent.risk.kernel import InstrumentRiskSpec
from moex_agent.risk.limits import RiskLimits, default_risk_limits, load_risk_limits

EXPECTED_REVISION = "0001_phase0_schema"
ROOT = Path(__file__).resolve().parents[1]


def load_replay_limits() -> RiskLimits:
    limits_path = ROOT / "config" / "risk_limits.yaml"
    return load_risk_limits(limits_path) if limits_path.is_file() else default_risk_limits()


def _settlement_for(at: datetime) -> date:
    day = at.astimezone(UTC).date() + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def build_synthetic_stream(
    *,
    instrument_uid: str,
    ticker: str,
    class_code: str,
    lot_size: int,
    tick: Decimal,
    days: int = 90,
    start_time: datetime = datetime(2025, 1, 6, 7, 0, tzinfo=UTC),
) -> tuple[PaperSessionInstrument, list[BarEvent | QuoteEvent]]:
    """Deterministic multi-phase price stream (pure Decimal, monotonic ingest_seq)."""
    if days < 30:
        raise ValueError("days must be >= 30 for baseline lookback and horizon outcomes")
    risk = InstrumentRiskSpec(
        instrument_uid=instrument_uid,
        sector="synthetic_replay",
        lot_size=lot_size,
        tick=tick,
        limit_up=None,
        limit_down=None,
    )
    matching = MatchingInstrumentContext(
        instrument_uid=instrument_uid,
        lot_size=lot_size,
        tick=tick,
        adv_shares=Decimal("100000000"),
        sigma_day_bps=Decimal("100"),
    )
    spec = PaperSessionInstrument(
        risk=risk,
        matching=matching,
        ticker=ticker,
        class_code=class_code,
        session_volume_lots=Decimal("1000000"),
    )
    events: list[BarEvent | QuoteEvent] = []
    price = Decimal("100")
    seq = 1
    for i in range(days):
        phase = i % 75
        if phase < 52:
            price += Decimal("2")
        elif phase < 60:
            price -= Decimal("4")
        elif phase < 66:
            price -= Decimal("3")
        else:
            price += Decimal("2")
        close = price
        start = start_time + timedelta(days=i)
        end = start + timedelta(hours=10)
        available = start + timedelta(hours=11)
        mono_ns = int((available - start_time).total_seconds() * 1_000_000_000)
        bar = BarEvent(
            instrument_uid=instrument_uid,
            ticker=ticker,
            class_code=class_code,
            timeframe="1d",
            start_ts=start,
            end_ts=end,
            available_ts=available,
            open=close - Decimal("1"),
            high=close + Decimal("2"),
            low=close - Decimal("3"),
            close=close,
            volume_lots=100_000,
            trace_id=f"syn-bar-{i:08d}",
            recv_ts=available,
            mono_ns=mono_ns,
            stream_id="synthetic-replay-bars",
            ingest_seq=seq,
        )
        events.append(bar)
        seq += 1
        qtime = available + timedelta(seconds=1)
        quote = QuoteEvent(
            instrument_uid=instrument_uid,
            ticker=ticker,
            class_code=class_code,
            bid_price=close * Decimal("0.999"),
            ask_price=close * Decimal("1.001"),
            bid_lots=10000,
            ask_lots=10000,
            last_price=close,
            trading_status="SECURITY_TRADING_STATUS_NORMAL_TRADING",
            session_profile=SessionProfileName.MAIN,
            orderbook_consistent=True,
            recv_ts=qtime,
            mono_ns=bar.mono_ns + 1_000_000_000,
            stream_id="synthetic-replay-quotes",
            trace_id=f"syn-quote-{i:08d}",
            ingest_seq=seq,
        )
        events.append(quote)
        seq += 1
    return spec, events


def load_postgres_bars_stream(
    engine: Engine,
    *,
    ticker: str,
    class_code: str,
    timeframe: str,
    instrument_uid: str | None,
) -> tuple[PaperSessionInstrument, list[BarEvent | QuoteEvent]]:
    with engine.connect() as conn:
        if instrument_uid is None:
            row = conn.execute(
                text(
                    "SELECT instrument_uid FROM instruments WHERE ticker = :t AND class_code = :cc"
                ),
                {"t": ticker, "cc": class_code},
            ).first()
            if row is None:
                raise ValueError(f"instrument {ticker}/{class_code} not found in instruments")
            instrument_uid = str(row[0])
        uid = instrument_uid
        bars_rows = (
            conn.execute(
                text(
                    "SELECT instrument_uid, timeframe, start_ts, end_ts, open, high, low, close,"
                    " volume_lots, is_stale, source, available_ts FROM ("
                    " SELECT DISTINCT ON (start_ts) instrument_uid, timeframe, start_ts, end_ts,"
                    " open, high, low, close, volume_lots, is_stale, source, available_ts"
                    " FROM bars WHERE instrument_uid = :uid AND timeframe = :tf"
                    " ORDER BY start_ts ASC, end_ts ASC, source ASC, available_ts ASC"
                    " ) dedup ORDER BY start_ts ASC, end_ts ASC"
                ),
                {"uid": uid, "tf": timeframe},
            )
            .mappings()
            .all()
        )
        if not bars_rows:
            raise ValueError(f"no bars for instrument_uid={uid} timeframe={timeframe}")
        last_start = bars_rows[-1]["start_ts"]
        lot_row = conn.execute(
            text(
                "SELECT lot_size, min_price_increment FROM instrument_params_history"
                " WHERE instrument_uid = :uid AND valid_from <= :ts"
                " AND (valid_to IS NULL OR valid_to > :ts) AND available_ts <= :ts"
                " ORDER BY valid_from DESC LIMIT 1"
            ),
            {"uid": uid, "ts": last_start},
        ).first()
        if lot_row is None:
            raise ValueError(f"PIT lot_size missing for {uid} at {last_start}; refusing default 1")

    lot_size = int(lot_row[0])
    tick = Decimal(str(lot_row[1]))
    risk = InstrumentRiskSpec(
        instrument_uid=uid,
        sector="replay_instrument",
        lot_size=lot_size,
        tick=tick,
    )
    matching = MatchingInstrumentContext(
        instrument_uid=uid,
        lot_size=lot_size,
        tick=tick,
        adv_shares=Decimal("100000000"),
        sigma_day_bps=Decimal("100"),
    )
    max_vol = max(int(r["volume_lots"]) for r in bars_rows)
    spec = PaperSessionInstrument(
        risk=risk,
        matching=matching,
        ticker=ticker,
        class_code=class_code,
        session_volume_lots=Decimal(max(1_000_000, max_vol * 10)),
    )

    events: list[BarEvent | QuoteEvent] = []
    seq = 1
    prev_avail: datetime | None = None
    base_available = bars_rows[0]["available_ts"].astimezone(UTC)
    for r in bars_rows:
        start_ts = r["start_ts"].astimezone(UTC)
        end_ts = r["end_ts"].astimezone(UTC)
        available_ts = r["available_ts"].astimezone(UTC)
        if prev_avail is not None and available_ts <= prev_avail:
            available_ts = prev_avail + timedelta(microseconds=1)
        prev_avail = available_ts
        elapsed_mono = max(0, int((available_ts - base_available).total_seconds() * 1_000_000_000))
        close = Decimal(str(r["close"]))
        o = Decimal(str(r["open"]))
        h = Decimal(str(r["high"]))
        low = Decimal(str(r["low"]))
        bar = BarEvent(
            instrument_uid=uid,
            ticker=ticker,
            class_code=class_code,
            timeframe=timeframe,
            start_ts=start_ts,
            end_ts=end_ts,
            available_ts=available_ts,
            open=o,
            high=h,
            low=low,
            close=close,
            volume_lots=max(0, int(r["volume_lots"])),
            is_stale=bool(r["is_stale"]) or int(r["volume_lots"]) == 0,
            trace_id=f"pgbar-{uid[-8:]}-{seq:08d}",
            recv_ts=available_ts,
            mono_ns=elapsed_mono,
            stream_id="postgres-bars-replay",
            ingest_seq=seq,
        )
        events.append(bar)
        seq += 1
        qtime = available_ts + timedelta(seconds=1)
        quote = QuoteEvent(
            instrument_uid=uid,
            ticker=ticker,
            class_code=class_code,
            bid_price=close * Decimal("0.999"),
            ask_price=close * Decimal("1.001"),
            bid_lots=max(1000, int(r["volume_lots"]) * 5),
            ask_lots=max(1000, int(r["volume_lots"]) * 5),
            last_price=close,
            trading_status="SECURITY_TRADING_STATUS_NORMAL_TRADING",
            session_profile=SessionProfileName.MAIN,
            orderbook_consistent=True,
            recv_ts=qtime,
            mono_ns=bar.mono_ns + 1_000_000_000,
            stream_id="postgres-replay-derived-quotes",
            trace_id=f"pgquote-{uid[-8:]}-{seq:08d}",
            ingest_seq=seq,
        )
        events.append(quote)
        seq += 1
    return spec, events


def run_replay_job(
    *,
    engine: Engine,
    account_id: str,
    source: Literal["synthetic", "postgres-bars"] = "synthetic",
    allow_simulated_l2: bool = False,
    trading_env: str = "paper",
    days: int = 90,
    lot_size: int = 10,
    initial_cash_rub: Decimal = Decimal("1000000"),
    code_version: str = "paper-replay-v1",
    ticker: str = "SBER",
    class_code: str = "TQBR",
    instrument_uid: str | None = None,
    timeframe: str = "1d",
) -> dict[str, Any]:
    if trading_env == TradingEnv.LIVE.value or trading_env.lower() == "live":
        raise ValueError("paper replay refuses TRADING_ENV=live")

    with engine.connect() as conn:
        revision: Any = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        if str(revision) != EXPECTED_REVISION:
            raise ValueError(
                f"schema revision {revision} != {EXPECTED_REVISION}; run alembic upgrade head first"
            )
        # Reuse existing instrument row for (ticker, class_code) to respect UNIQUE(ticker, class_code).
        if instrument_uid is None:
            row = conn.execute(
                text(
                    "SELECT instrument_uid FROM instruments WHERE ticker = :t AND class_code = :cc"
                ),
                {"t": ticker, "cc": class_code},
            ).first()
            if row is not None:
                instrument_uid = str(row[0])

    if source == "synthetic":
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT instrument_uid FROM instruments WHERE ticker = :t AND class_code = :cc"
                ),
                {"t": ticker, "cc": class_code},
            ).first()
        existing_uid = str(row[0]) if row is not None else None
        uid = existing_uid or instrument_uid or f"uid-{ticker.lower()}-paper-replay"
        spec, events = build_synthetic_stream(
            instrument_uid=uid,
            ticker=ticker,
            class_code=class_code,
            lot_size=lot_size,
            tick=Decimal("0.01"),
            days=days,
        )
        tf = "1d"
    elif source == "postgres-bars":
        spec, events = load_postgres_bars_stream(
            engine,
            ticker=ticker,
            class_code=class_code,
            timeframe=timeframe,
            instrument_uid=instrument_uid,
        )
        tf = timeframe
    else:
        raise ValueError(f"unsupported source {source}")

    start_time = events[0].available_ts if isinstance(events[0], BarEvent) else events[0].recv_ts
    start_time = start_time.astimezone(UTC)
    limits = load_replay_limits()
    session = PostgresPaperSession(
        engine=engine,
        account_id=account_id,
        instruments={spec.risk.instrument_uid: spec},
        limits=limits,
        initial_cash_rub=initial_cash_rub,
        start_time=start_time,
        initial_settlement_date=_settlement_for(start_time),
        settlement_date_for=_settlement_for,
        code_version=code_version,
        autonomy=AutonomyLevel.L2,
        allow_simulated_l2_approvals=allow_simulated_l2,
        outcome_timeframe=tf,
        compute_outcomes=True,
        store_bars_to_db=(source == "synthetic"),
    )
    res = asyncio.run(session.run(events))

    with engine.connect() as conn:
        sig_n = int(
            conn.execute(text("SELECT count(DISTINCT signal_id) FROM risk_decisions")).scalar_one()
        )
        oc_n = int(conn.execute(text("SELECT count(*) FROM signal_outcomes")).scalar_one())

    return api_dict(
        {
            "account_id": account_id,
            "source": source,
            "simulated_l2": allow_simulated_l2,
            "trading_env": trading_env,
            "decisions_count": len(res.decisions),
            "approved_decisions_count": sum(1 for d in res.decisions if d.approved),
            "intents_count": len(res.intents),
            "fills_count": len(res.fills),
            "closed_trades_in_memory": len(res.closed_trades),
            "veto_counts": res.veto_counts,
            "l2_awaiting_human_approvals": res.l2_awaiting_human_approvals,
            "l2_rejected_by_consumer": res.l2_rejected_by_consumer,
            "outcome_computed_this_run": res.outcome_computed_count,
            "signal_outcomes_total_in_db": oc_n,
            "distinct_decided_signals_total_in_db": sig_n,
            "db_position_reconciles": res.db_position_reconciles,
            "db_cash_reconciles": res.db_cash_reconciles,
            "dashboard_path": f"/dashboard (account_id={account_id})",
        }
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--account-id", required=True, help="Dedicated clean account_id for this run"
    )
    parser.add_argument("--source", choices=["synthetic", "postgres-bars"], default="synthetic")
    parser.add_argument(
        "--allow-simulated-l2",
        action="store_true",
        help="Explicitly simulate L2 nonces (marked in audit_log)",
    )
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--lot-size", type=int, default=10)
    parser.add_argument("--initial-cash", default="1000000")
    parser.add_argument("--ticker", default="SBER")
    parser.add_argument("--class-code", default="TQBR")
    parser.add_argument("--instrument-uid", default=None)
    parser.add_argument("--timeframe", default="1d")
    parser.add_argument("--code-version", default="paper-replay-v1")
    args = parser.parse_args(argv)

    if os.environ.get("TRADING_ENV", "").strip().lower() == "live":
        print("Refused: TRADING_ENV=live is not allowed for paper replay", file=sys.stderr)
        return 2

    from moex_agent.core.config import Settings

    env_trading = os.environ.get("TRADING_ENV")
    settings = Settings()
    trading_env = (env_trading or settings.trading_env.value).lower()
    if trading_env == "live" or settings.trading_env == TradingEnv.LIVE:
        print("Refused: TRADING_ENV=live is not allowed for paper replay", file=sys.stderr)
        return 2

    engine = create_engine(settings.database_url.get_secret_value(), pool_pre_ping=True)
    try:
        summary = run_replay_job(
            engine=engine,
            account_id=args.account_id,
            source=args.source,
            allow_simulated_l2=args.allow_simulated_l2,
            trading_env=trading_env,
            days=args.days,
            lot_size=args.lot_size,
            initial_cash_rub=Decimal(args.initial_cash),
            code_version=args.code_version,
            ticker=args.ticker,
            class_code=args.class_code,
            instrument_uid=args.instrument_uid,
            timeframe=args.timeframe,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
