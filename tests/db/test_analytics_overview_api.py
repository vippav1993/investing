from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from psycopg import sql as pgsql
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from tests.db.test_analytics_registry import (
    _build_decision,
    _build_signal,
    _fill,
    _insert_params,
    _place_order,
)

from moex_agent.api.main import create_app
from moex_agent.core.config import Settings
from moex_agent.core.enums import PositionEffect
from moex_agent.core.messages import CashLedgerEntry
from moex_agent.core.signal import Direction
from moex_agent.execution.ledger_store import PostgresLedgerStore
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.risk.limits import default_risk_limits

pytestmark = pytest.mark.integration

TOKEN = "analytics-overview-it-token-abcdef123456"


@pytest.fixture()
def pg_databases(admin_db_params: dict[str, Any]) -> Iterator[dict[str, str]]:
    """Fresh migrated DB and restricted role per test for committed append-only rows."""
    root = Path(__file__).resolve().parents[2]

    def dsn(dbname: str, user: str, password: str) -> str:
        return (
            f"host={admin_db_params['host']} port={admin_db_params['port']} "
            f"user={user} password={password} dbname={dbname} connect_timeout=5"
        )

    suffix = uuid4().hex[:10]
    test_db = f"moex_anov_{suffix}"
    app_role = f"moex_anovapp_{suffix}"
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
            "test_db": test_db,
            "app_role": app_role,
            "app_password": app_password,
            "app_sa_url": app_url,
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
        cleanup_admin = psycopg.connect(
            dsn(str(admin_db_params["dbname"]), admin_user, admin_password), autocommit=True
        )
        with cleanup_admin.cursor() as cur:
            cur.execute(
                pgsql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    pgsql.Identifier(test_db)
                )
            )
            cur.execute(pgsql.SQL("DROP ROLE IF EXISTS {}").format(pgsql.Identifier(app_role)))
        cleanup_admin.close()


def _settings(db_url: str, *, window_start: datetime | None = None) -> Settings:
    return Settings(
        _env_file=None,
        database_url=SecretStr(db_url),
        api_token=SecretStr(TOKEN),
        paper_window_started_at=window_start,
    )


def _seed_bars_with_adjustment(engine: Engine) -> tuple[date, date, datetime]:
    d1 = date.today() - timedelta(days=4)
    d2 = d1 + timedelta(days=1)
    base1 = datetime(d1.year, d1.month, d1.day, 10, 0, tzinfo=UTC)
    base2 = datetime(d2.year, d2.month, d2.day, 15, 0, tzinfo=UTC)

    rows = []
    for i in range(90):
        base = base1 + timedelta(minutes=i) if i < 45 else base2 + timedelta(minutes=i - 45)
        close = Decimal("100") + Decimal(i % 10) / Decimal("10")
        end_ts = base + timedelta(minutes=1)
        rows.append(
            {
                "st": base,
                "et": end_ts,
                "av": end_ts,
                "o": close - Decimal("0.1"),
                "h": close + Decimal("0.2"),
                "l": close - Decimal("0.2"),
                "c": close,
                "stale": i == 60,
            }
        )
    future_start = datetime.now(UTC) + timedelta(hours=1)
    rows.append(
        {
            "st": future_start,
            "et": future_start + timedelta(minutes=1),
            "av": future_start + timedelta(minutes=1),
            "o": Decimal("500"),
            "h": Decimal("501"),
            "l": Decimal("499"),
            "c": Decimal("500"),
            "stale": False,
        }
    )
    recent_end = datetime.now(UTC) - timedelta(minutes=2)
    rows.append(
        {
            "st": recent_end - timedelta(minutes=1),
            "et": recent_end,
            "av": recent_end,
            "o": Decimal("100.8"),
            "h": Decimal("101.1"),
            "l": Decimal("100.6"),
            "c": Decimal("100.9"),
            "stale": False,
        }
    )

    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type)"
                " VALUES ('uid-sber', 'SBER', 'TQBR', 'EQUITY')"
                " ON CONFLICT (instrument_uid) DO NOTHING"
            )
        )
        for r in rows:
            conn.execute(
                text(
                    "INSERT INTO bars ("
                    "instrument_uid, timeframe, start_ts, end_ts, open, high, low, close,"
                    " volume_lots, is_stale, source, available_ts"
                    ") VALUES ('uid-sber', '1m', :st, :et, :o, :h, :l, :c, 5, :stale,"
                    " 'itest-bars', :av)"
                ),
                r,
            )
        conn.execute(
            text(
                "INSERT INTO price_adjustments ("
                "instrument_uid, ex_date, action_type, adjustment_factor, source, available_ts"
                ") VALUES ('uid-sber', :exd, 'SPLIT', 2, 'itest-adj', :av)"
            ),
            {"exd": d2, "av": datetime.combine(d1, datetime.min.time(), tzinfo=UTC)},
        )
    # Non-future last bar ends at recent_end; return it for assertions.
    return d1, d2, recent_end


async def _seed_account_trades(engine: Engine, account_id: str, t_day2: date) -> None:
    limits = default_risk_limits()
    from moex_agent.risk.limits import compute_limits_sha256

    limits_sha = compute_limits_sha256(limits)
    wal = PostgresWalStore(engine, limits=limits)
    ledger = PostgresLedgerStore(engine)
    settlement = t_day2 + timedelta(days=1)
    t_base = datetime(t_day2.year, t_day2.month, t_day2.day, 10, 55, tzinfo=UTC)

    await ledger.record_cash_entry(
        CashLedgerEntry(
            entry_id=uuid4(),
            trace_id="cash-dep-ov-0001",
            account_id=account_id,
            entry_type="CASH_DEPOSIT",
            amount_rub=Decimal("100000"),
            settlement_date=settlement,
            effective_ts=t_base - timedelta(hours=1),
            note="initial paper deposit",
        )
    )

    s1 = _build_signal(ticker="SBER", uid="uid-sber", direction=Direction.LONG, generated_at=t_base)
    d1 = _build_decision(s1, limits_sha, qty_lots=1, limit_price="105", effect=PositionEffect.OPEN)
    i1 = await _place_order(wal, s1, d1, account_id=account_id, position_lots=0)
    await ledger.record_fill(
        _fill(i1, qty=1, price="100", fee="1", trade_ts=t_base + timedelta(minutes=5)), lot_size=10
    )

    sc1 = _build_signal(
        ticker="SBER",
        uid="uid-sber",
        direction=Direction.FLAT,
        generated_at=t_base + timedelta(minutes=8),
        strategy_id="strat_close_1",
    )
    dc1 = _build_decision(
        sc1, limits_sha, qty_lots=1, limit_price="105", effect=PositionEffect.CLOSE
    )
    ic1 = await _place_order(wal, sc1, dc1, account_id=account_id, position_lots=1)
    await ledger.record_fill(
        _fill(ic1, qty=1, price="110", fee="1", trade_ts=t_base + timedelta(minutes=10)),
        lot_size=10,
    )

    s2 = _build_signal(
        ticker="SBER",
        uid="uid-sber",
        direction=Direction.LONG,
        generated_at=t_base + timedelta(hours=1),
        strategy_id="strat_open_2",
    )
    d2 = _build_decision(s2, limits_sha, qty_lots=2, limit_price="105", effect=PositionEffect.OPEN)
    i2 = await _place_order(wal, s2, d2, account_id=account_id, position_lots=0)
    await ledger.record_fill(
        _fill(i2, qty=2, price="100", fee="2", trade_ts=t_base + timedelta(hours=1, minutes=5)),
        lot_size=10,
    )

    sc2 = _build_signal(
        ticker="SBER",
        uid="uid-sber",
        direction=Direction.FLAT,
        generated_at=t_base + timedelta(hours=1, minutes=8),
        strategy_id="strat_close_2",
    )
    dc2 = _build_decision(
        sc2, limits_sha, qty_lots=1, limit_price="105", effect=PositionEffect.CLOSE
    )
    ic2 = await _place_order(wal, sc2, dc2, account_id=account_id, position_lots=2)
    await ledger.record_fill(
        _fill(ic2, qty=1, price="105", fee="1", trade_ts=t_base + timedelta(hours=1, minutes=15)),
        lot_size=10,
    )


def test_overview_endpoints_on_postgres_restricted_role_and_ledger_math(pg_databases) -> None:
    engine = create_engine(pg_databases["app_sa_url"])
    account_id = "ACC-OV"
    _d1, d2, recent_end = _seed_bars_with_adjustment(engine)
    try:
        _insert_params(
            engine,
            "uid-sber",
            "SBER",
            lot_size=10,
            valid_from=datetime.now(UTC) - timedelta(days=10),
            available_ts=datetime.now(UTC) - timedelta(days=10),
        )
        asyncio.run(_seed_account_trades(engine, account_id, d2))

        app = create_app(_settings(pg_databases["app_sa_url"]))
        headers = {"X-API-Key": TOKEN}
        with TestClient(app) as client:
            # Auth on all three new endpoints.
            assert (
                client.get("/internal/v1/analytics/market/bars?instrument_uid=uid-sber").status_code
                == 401
            )
            assert client.get("/internal/v1/analytics/context").status_code == 401
            assert (
                client.get(f"/internal/v1/analytics/portfolio?account_id={account_id}").status_code
                == 401
            )

            # 1. Bars: PIT exclusion of future bar, TR factors, SMA warmup, stale flag.
            rb = client.get(
                "/internal/v1/analytics/market/bars?instrument_uid=uid-sber&timeframe=1m&limit=90",
                headers=headers,
            )
            assert rb.status_code == 200, rb.text
            b = rb.json()
            assert b["count"] == 90 and b["timeframe"] == "1m" and b["ticker"] == "SBER"
            assert b["available_timeframes"] == ["1m"]
            assert b["indicator_series_kind"] == "TOTAL_RETURN"
            assert b["has_price_adjustments_in_window"] is True
            assert b["stale_bars_count"] == 1
            as_of_dt = datetime.fromisoformat(b["as_of"])
            items = b["items"]
            for p in items:
                assert datetime.fromisoformat(p["end_ts"]) <= as_of_dt
                assert datetime.fromisoformat(p["available_ts"]) <= as_of_dt
            # 91 non-future bars exist (indices 0..90), last 90 are original indices 1..90.
            assert Decimal(items[0]["tr_factor"]) == Decimal("2")
            assert Decimal(items[43]["tr_factor"]) == Decimal("2")
            assert Decimal(items[44]["tr_factor"]) == Decimal("1")
            assert Decimal(items[0]["tr_close"]) == Decimal(items[0]["raw_close"]) * Decimal("2")
            assert Decimal(items[-1]["raw_close"]) == Decimal("100.9")
            assert Decimal(items[-1]["tr_close"]) == Decimal("100.9")
            assert datetime.fromisoformat(items[-1]["end_ts"]) == recent_end

            warm = client.get(
                "/internal/v1/analytics/market/bars?instrument_uid=uid-sber&timeframe=1m&limit=40",
                headers=headers,
            ).json()
            assert warm["count"] == 40 and warm["warmup_bars_used"] == 51
            assert all(p["sma_trend_50"] is not None for p in warm["items"])

            empty_src = client.get(
                "/internal/v1/analytics/market/bars?instrument_uid=uid-sber&source=missing-source",
                headers=headers,
            ).json()
            assert empty_src["count"] == 0 and empty_src["items"] == []
            empty_uid = client.get(
                "/internal/v1/analytics/market/bars?instrument_uid=uid-no-bars",
                headers=headers,
            ).json()
            assert empty_uid["count"] == 0 and empty_uid["ticker"] is None
            assert empty_uid["available_timeframes"] == []

            # 2. Context before any incident.
            rc = client.get("/internal/v1/analytics/context", headers=headers)
            assert rc.status_code == 200, rc.text
            ctx = rc.json()
            assert ctx["trading_env"] == "paper" and ctx["live_trading_enabled"] is False
            assert ctx["kill_switch"]["mode"] == "NORMAL"
            assert ctx["reconcile"]["unresolved_count"] == 0
            assert ctx["reconcile"]["reconcile_confirmed_clean"] is False
            assert ctx["health"]["healthy_confirmed"] is False
            assert ctx["health"]["orderbook_consistent"] is None
            assert ctx["health"]["status"] == "DATA_PRESENT_TELEMETRY_INCOMPLETE"
            assert datetime.fromisoformat(ctx["market_data"]["last_bar_end_ts"]) == recent_end

            # 3. Portfolio & ledger reconciliation with open + closed cycles.
            rp = client.get(
                f"/internal/v1/analytics/portfolio?account_id={account_id}", headers=headers
            )
            assert rp.status_code == 200, rp.text
            p = rp.json()
            cash = p["cash"]
            assert Decimal(cash["external_deposits_rub"]) == Decimal("100000")
            assert Decimal(cash["external_withdrawals_abs_rub"]) == Decimal("0")
            assert Decimal(cash["non_external_cash_rub"]) == Decimal("-855")
            assert Decimal(cash["cash_ledger_total_rub"]) == Decimal("99145")
            assert Decimal(cash["non_external_breakdown"]["trade_principal_net_rub"]) == Decimal(
                "-850"
            )
            assert Decimal(cash["non_external_breakdown"]["commission_rub"]) == Decimal("-5")
            assert cash["cash_identity_reconciles"] is True

            pos = p["positions"]
            assert pos["open_positions_count"] == 1 and pos["closed_cycles_observed_count"] == 1
            assert Decimal(pos["positions_market_value_rub"]) == Decimal("1009")
            assert Decimal(pos["positions_unrealized_pnl_est_rub"]) == Decimal("8")
            assert pos["all_positions_marked"] is True

            nav = p["nav"]
            assert Decimal(nav["nav_rub"]) == Decimal("100154") and nav["nav_complete"] is True
            assert nav["unit_nav_is_exact"] is True
            assert Decimal(nav["unit_nav"]) == Decimal("1.00154")
            assert nav["maxdd_unit_nav"] is None and nav["sharpe_unit_nav"] is None

            pc = p["paper_criterion"]
            assert (
                pc["status"] == "CODE_READY_WAITING_LIVE_TIME" and pc["window_configured"] is False
            )
            assert pc["closed_logical_trades_total_observed"] == 1
            closed_crit = next(c for c in pc["criteria"] if c["code"] == "CLOSED_LOGICAL_TRADES_30")
            assert closed_crit["observed"] is None and closed_crit["met"] is False

            # 4. External withdrawal changes cash/NAV but NEVER non-external trading PnL.
            ledger = PostgresLedgerStore(engine)
            asyncio.run(
                ledger.record_cash_entry(
                    CashLedgerEntry(
                        entry_id=uuid4(),
                        trace_id="cash-wd-ov-00001",
                        account_id=account_id,
                        entry_type="CASH_WITHDRAWAL",
                        amount_rub=Decimal("-20000"),
                        settlement_date=date.today() + timedelta(days=1),
                        effective_ts=datetime.now(UTC),
                        note="external withdrawal must not change trading pnl",
                    )
                )
            )
            p2 = client.get(
                f"/internal/v1/analytics/portfolio?account_id={account_id}", headers=headers
            ).json()
            assert Decimal(p2["cash"]["external_withdrawals_abs_rub"]) == Decimal("20000")
            assert Decimal(p2["cash"]["external_flows_net_rub"]) == Decimal("80000")
            assert Decimal(p2["cash"]["non_external_cash_rub"]) == Decimal("-855")
            assert Decimal(p2["cash"]["cash_ledger_total_rub"]) == Decimal("79145")
            assert Decimal(p2["nav"]["nav_rub"]) == Decimal("80154")
            assert p2["nav"]["unit_nav"] is None and p2["nav"]["unit_nav_is_exact"] is False
            assert (
                p2["nav"]["unit_nav_basis"] == "MULTIPLE_EXTERNAL_FLOWS_REQUIRE_FLOW_TIME_NAV_MARKS"
            )

            # Empty account -> zero NAV with explicit zero open positions, unit_nav None without flows.
            p_empty = client.get(
                "/internal/v1/analytics/portfolio?account_id=ACC-EMPTY", headers=headers
            ).json()
            assert Decimal(p_empty["cash"]["cash_ledger_total_rub"]) == Decimal("0")
            assert Decimal(p_empty["nav"]["nav_rub"]) == Decimal("0")
            assert p_empty["nav"]["unit_nav"] is None

            # 5. Cross-endpoint chain for browser flow.
            sigs = client.get("/internal/v1/analytics/signals?limit=10", headers=headers).json()
            assert sigs["trading_env"] == "paper" and sigs["total"] == 4
            with_fills = next(x for x in sigs["items"] if x["fills_count"] > 0)
            chain = client.get(
                f"/internal/v1/analytics/signals/{with_fills['signal_id']}", headers=headers
            ).json()
            assert len(chain["fills"]) == with_fills["fills_count"]
            trades = client.get(
                f"/internal/v1/analytics/trades?account_id={account_id}", headers=headers
            ).json()
            assert trades["total"] == 2
            for item in trades["items"]:
                det = client.get(
                    f"/internal/v1/analytics/trades/{item['cycle_id']}?account_id={account_id}",
                    headers=headers,
                )
                assert det.status_code == 200 and det.json()["reconciliation"]["reconciles"] is True
                body_det = det.json()
                assert len(body_det["fills"]) == item["fills_count"]
                assert {f["signal_id"] for f in body_det["fills"]} == set(item["signal_ids"])
                assert all(f["signal_id"] for f in body_det["fills"])

            # 6. Reconcile incident flips health and paper criterion.
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO reconcile_incidents ("
                        "incident_id, account_id, kind, severity, expected, observed,"
                        " status, detected_at, trace_id"
                        ") VALUES (:iid, :acc, 'POSITION_MISMATCH', 'CRITICAL', '{}'::jsonb,"
                        " '{}'::jsonb, 'OPEN', :det, 'rec-it-trace-123456')"
                    ),
                    {
                        "iid": uuid4(),
                        "acc": account_id,
                        "det": datetime.now(UTC) - timedelta(minutes=1),
                    },
                )
            ctx2 = client.get("/internal/v1/analytics/context", headers=headers).json()
            assert ctx2["reconcile"]["unresolved_count"] == 1
            assert ctx2["reconcile"]["unresolved_critical_count"] == 1
            assert ctx2["reconcile"]["oldest_unresolved_age_seconds"] is not None
            assert ctx2["health"]["status"] == "RECONCILE_INCIDENTS"
            assert ctx2["health"]["healthy_confirmed"] is False
            p3 = client.get(
                f"/internal/v1/analytics/portfolio?account_id={account_id}", headers=headers
            ).json()
            rec_crit = next(
                c
                for c in p3["paper_criterion"]["criteria"]
                if c["code"] == "ZERO_UNRESOLVED_RECONCILE"
            )
            assert rec_crit["met"] is False and rec_crit["observed"] == 1
    finally:
        engine.dispose()


def test_paper_window_and_main_calendar_metrics_when_window_configured(pg_databases) -> None:
    engine = create_engine(pg_databases["app_sa_url"])
    account_id = "ACC-WIN"
    _d1, d2, _recent = _seed_bars_with_adjustment(engine)
    try:
        _insert_params(
            engine,
            "uid-sber",
            "SBER",
            lot_size=10,
            valid_from=datetime.now(UTC) - timedelta(days=40),
            available_ts=datetime.now(UTC) - timedelta(days=40),
        )
        window_start = datetime.now(UTC) - timedelta(days=32)
        asyncio.run(_seed_account_trades(engine, account_id, d2))

        # 21 distinct dates inside the 32-day window; one has fact_traded = NULL.
        cal_dates = [date.today() - timedelta(days=offset) for offset in range(2, 23)]
        assert len(cal_dates) == 21
        with engine.begin() as conn:
            for idx, d in enumerate(cal_dates):
                av = datetime(d.year, d.month, d.day, 6, 0, tzinfo=UTC)
                conn.execute(
                    text(
                        "INSERT INTO session_calendar ("
                        "exchange, calendar_date, trade_session_date, session_profile,"
                        " venue_kind, is_trading_day, fact_traded, source, available_ts"
                        ") VALUES ('MOEX', :cd, :td, 'main', 'EXCHANGE', TRUE, :ft,"
                        " 'itest-cal', :av)"
                    ),
                    {"cd": d, "td": d, "ft": None if idx == 0 else True, "av": av},
                )

        app = create_app(_settings(pg_databases["app_sa_url"], window_start=window_start))
        with TestClient(app) as client:
            r = client.get(
                f"/internal/v1/analytics/portfolio?account_id={account_id}",
                headers={"X-API-Key": TOKEN},
            )
            assert r.status_code == 200, r.text
            pc = r.json()["paper_criterion"]
            assert (
                pc["window_configured"] is True and pc["status"] == "CODE_READY_WAITING_LIVE_TIME"
            )
            assert pc["real_days_elapsed"] is not None and Decimal(
                pc["real_days_elapsed"]
            ) > Decimal("31")
            by_code = {c["code"]: c for c in pc["criteria"]}
            assert by_code["MODE_PAPER"]["met"] is True
            assert by_code["WINDOW_STARTED"]["met"] is True
            assert by_code["REAL_TIME_4_WEEKS"]["met"] is True
            assert by_code["MAIN_TRADING_DAYS_20"]["met"] is True
            assert by_code["MAIN_TRADING_DAYS_20"]["observed"] == 21
            assert pc["main_days_fact_unverified"] == 1
            # Closed cycle opened and closed on d2 (3 days ago), which IS inside window.
            assert by_code["CLOSED_LOGICAL_TRADES_30"]["observed"] == 1
            assert by_code["CLOSED_LOGICAL_TRADES_30"]["met"] is False
            assert by_code["ZERO_UNRESOLVED_RECONCILE"]["met"] is True
            assert by_code["TCA_WITHIN_THRESHOLD"]["met"] is False
    finally:
        engine.dispose()
