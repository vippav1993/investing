from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql as pgsql
from scripts.run_paper_replay import build_synthetic_stream
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from moex_agent.analytics.outcomes import PostgresOutcomeStore
from moex_agent.analytics.service import PostgresAnalyticsService
from moex_agent.core.enums import AutonomyLevel, CashEntryType
from moex_agent.core.messages import CashLedgerEntry
from moex_agent.execution.ledger_store import PostgresLedgerStore
from moex_agent.execution.paper_session import PostgresPaperSession
from moex_agent.risk.limits import default_risk_limits

pytestmark = pytest.mark.integration


@pytest.fixture()
def pg_databases(admin_db_params: dict[str, object]) -> Iterator[dict[str, str]]:
    root = Path(__file__).resolve().parents[2]

    def dsn(dbname: str, user: str, password: str) -> str:
        return (
            f"host={admin_db_params['host']} port={admin_db_params['port']} "
            f"user={user} password={password} dbname={dbname} connect_timeout=5"
        )

    suffix = uuid4().hex[:10]
    test_db = f"moex_pnav_{suffix}"
    app_role = f"moex_nvapp_{suffix}"
    app_password = secrets.token_urlsafe(24)
    admin_user = str(admin_db_params["user"])
    admin_password = str(admin_db_params["password"])
    admin = psycopg.connect(
        dsn(str(admin_db_params["dbname"]), admin_user, admin_password), autocommit=True
    )
    with admin.cursor() as cur:
        cur.execute(
            pgsql.SQL(
                "CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}"
            ).format(pgsql.Identifier(app_role), pgsql.Literal(app_password))
        )
        cur.execute(pgsql.SQL("CREATE DATABASE {}").format(pgsql.Identifier(test_db)))
    admin.close()

    prev_app_user = os.environ.get("APP_DB_USER")
    prev_db_url = os.environ.get("DATABASE_URL")
    os.environ["APP_DB_USER"] = app_role
    owner_url = (
        f"postgresql+psycopg://{admin_user}:{admin_password}@"
        f"{admin_db_params['host']}:{admin_db_params['port']}/{test_db}"
    )
    app_url = (
        f"postgresql+psycopg://{app_role}:{app_password}@"
        f"{admin_db_params['host']}:{admin_db_params['port']}/{test_db}"
    )
    os.environ["DATABASE_URL"] = owner_url
    try:
        cfg = Config(str(root / "alembic.ini"))
        cfg.set_main_option("script_location", str(root / "migrations"))
        command.upgrade(cfg, "head")
        yield {
            "app_sa_url": app_url,
            "owner_sa_url": owner_url,
            "app_psycopg_dsn": dsn(test_db, app_role, app_password),
        }
    finally:
        if prev_app_user is None:
            os.environ.pop("APP_DB_USER", None)
        else:
            os.environ["APP_DB_USER"] = prev_app_user
        if prev_db_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_db_url
        admin = psycopg.connect(
            dsn(str(admin_db_params["dbname"]), admin_user, admin_password), autocommit=True
        )
        try:
            with admin.cursor() as cur:
                cur.execute(
                    pgsql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        pgsql.Identifier(test_db)
                    )
                )
                cur.execute(pgsql.SQL("DROP ROLE IF EXISTS {}").format(pgsql.Identifier(app_role)))
        finally:
            admin.close()


@pytest.fixture()
def owner_engine(pg_databases: dict[str, str]) -> Iterator[Engine]:
    engine = create_engine(pg_databases["owner_sa_url"])
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def app_engine(pg_databases: dict[str, str]) -> Iterator[Engine]:
    engine = create_engine(pg_databases["app_sa_url"])
    try:
        yield engine
    finally:
        engine.dispose()


def _next_workday(d: date) -> date:
    cur = d + timedelta(days=1)
    while cur.weekday() >= 5:
        cur += timedelta(days=1)
    return cur


def test_portfolio_nav_series_tca_rusfar_and_mcftr_outcomes(
    owner_engine: Engine, app_engine: Engine
) -> None:
    account_id = "ACC-PB-NAV-1"
    today_utc = datetime.now(UTC).date()
    start_day = today_utc - timedelta(days=110)
    start_dt = datetime.combine(start_day, time(7, 0), tzinfo=UTC)

    # Use custom ticker PBTEST so bars are cleanly namespaced, lot_size=10.
    spec, events = build_synthetic_stream(
        instrument_uid="uid-pbtest",
        ticker="PBTEST",
        class_code="TQBR",
        lot_size=10,
        tick=Decimal("0.01"),
        days=110,
        start_time=start_dt,
    )

    session = PostgresPaperSession(
        engine=app_engine,
        account_id=account_id,
        instruments={"uid-pbtest": spec},
        limits=default_risk_limits(),
        initial_cash_rub=Decimal("1000000"),
        start_time=start_dt,
        initial_settlement_date=_next_workday(start_day),
        settlement_date_for=lambda at: _next_workday(at.astimezone(UTC).date()),
        code_version="0123456789abcdef",
        autonomy=AutonomyLevel.L2,
        allow_simulated_l2_approvals=True,
        compute_outcomes=False,
    )
    asyncio.run(session.run(events))

    # Session already wrote initial 1 000 000 CASH_DEPOSIT. Add mid-window second external deposit
    # so external flow unitization is tested with >1 external flow.
    ledger = PostgresLedgerStore(app_engine)
    mid_day = start_day + timedelta(days=75)
    mid_ts = datetime.combine(mid_day, time(12, 0), tzinfo=UTC)
    asyncio.run(
        ledger.record_cash_entry(
            CashLedgerEntry(
                trace_id="cash-dep-mid-pb02",
                account_id=account_id,
                entry_id=uuid4(),
                entry_type=CashEntryType.CASH_DEPOSIT,
                amount_rub=Decimal("200000"),
                settlement_date=_next_workday(mid_day),
                effective_ts=mid_ts,
                note="external topup",
            )
        )
    )

    # Seed MCFTR instrument, lot history and 1d bars over the same 110 days (strict PIT).
    with app_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector)"
                " VALUES ('uid-mcftr-1', 'MCFTR', 'INDX', 'ETF', 'index') ON CONFLICT DO NOTHING"
            )
        )
        conn.execute(
            text(
                "INSERT INTO instrument_params_history ("
                " instrument_uid, valid_from, valid_to, lot_size, min_price_increment, currency,"
                " short_allowed, source, available_ts"
                ") VALUES ('uid-mcftr-1', :vf, NULL, 1, 0.01, 'RUB', FALSE, 'test-pit', :av)"
            ),
            {"vf": start_dt - timedelta(days=5), "av": start_dt - timedelta(days=5)},
        )
        for i in range(-1, 110):
            d = start_day + timedelta(days=i)
            st = datetime.combine(d, time(7, 0), tzinfo=UTC)
            en = st + timedelta(hours=10)
            av = st + timedelta(hours=11)
            close = Decimal("1000") + Decimal(i) * Decimal("2")
            conn.execute(
                text(
                    "INSERT INTO bars ("
                    " instrument_uid, timeframe, start_ts, end_ts, open, high, low, close,"
                    " volume_lots, is_stale, source, trade_session_date, available_ts"
                    ") VALUES ("
                    " 'uid-mcftr-1', '1d', :st, :en, :o, :h, :l, :c, 10000, FALSE, 'test-iss', :tsd, :av"
                    ") ON CONFLICT DO NOTHING"
                ),
                {
                    "st": st,
                    "en": en,
                    "o": close - Decimal("1"),
                    "h": close + Decimal("3"),
                    "l": close - Decimal("2"),
                    "c": close,
                    "tsd": d,
                    "av": av,
                },
            )
            # RUSFAR daily rate (percent per annum) PIT-available that day.
            conn.execute(
                text(
                    "INSERT INTO macro_observations ("
                    " series_code, observation_date, effective_from, available_ts, value, unit, source"
                    ") VALUES ('RUSFAR', :od, :ef, :av, :val, 'PERCENT_ANNUAL', 'test-iss-rusfar')"
                ),
                {"od": d, "ef": en, "av": av, "val": Decimal("20.0")},
            )

    store_out = PostgresOutcomeStore(app_engine)
    oc = asyncio.run(store_out.compute_due_outcomes(timeframe="1d", limit=200))
    assert oc.computed_count > 0, oc

    with owner_engine.connect() as conn:
        mcftr_filled = conn.execute(
            text(
                "SELECT count(*)::bigint FROM signal_outcomes"
                " WHERE benchmark_mcftr_return_bps IS NOT NULL"
            )
        ).scalar_one()
    assert int(mcftr_filled) > 0

    svc = PostgresAnalyticsService(
        app_engine, mark_stale_after_seconds=86400 * 200, trading_env="paper"
    )
    portfolio = asyncio.run(svc.get_portfolio(account_id=account_id))
    nav = portfolio["nav"]
    series = nav["unit_nav_series"]
    assert series["series_complete"] is True, series
    assert series["valuation_dates_count"] > 40
    assert series["complete_points_count"] == series["valuation_dates_count"]
    assert nav["maxdd_unit_nav"] is not None and Decimal(nav["maxdd_unit_nav"]) >= 0
    assert nav["sharpe_unit_nav"] is not None

    # With multiple external flows, snapshot-only unit_nav stays None, while series unit_nav is exact and non-null.
    assert nav["unit_nav_basis"] == "MULTIPLE_EXTERNAL_FLOWS_REQUIRE_FLOW_TIME_NAV_MARKS"
    assert nav["series_unit_nav"] is not None

    assert nav["benchmark_mcftr_return_bps"] is not None
    assert Decimal(nav["benchmark_mcftr_return_bps"]) > 0
    assert nav["benchmark_mcftr_return_rub"] is not None

    assert nav["cash_yield_rusfar_rub"] is not None
    assert Decimal(nav["cash_yield_rusfar_rub"]) > 0
    assert nav["cash_yield_rusfar_detail"]["included_in_cash_ledger"] is False

    tca = nav["tca"]
    assert tca["tca_threshold_configured"] is True
    assert Decimal(tca["tca_max_mean_abs_deviation_bps"]) == Decimal("25")
    if tca["fills_total_in_window"] > 0:
        assert tca["tca_complete"] is True, tca
        assert tca["mean_abs_deviation_bps"] is not None
        assert isinstance(tca["tca_within_threshold"], bool)
        tc_crit = next(
            c
            for c in portfolio["paper_criterion"]["criteria"]
            if c["code"] == "TCA_WITHIN_THRESHOLD"
        )
        assert tc_crit["met"] == tca["tca_within_threshold"]
        assert portfolio["paper_criterion"]["status"] == "CODE_READY_WAITING_LIVE_TIME"
