from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql as pgsql
from sqlalchemy import create_engine, text

from moex_agent.core.ports import BrokerCashView
from moex_agent.risk.limits import default_risk_limits
from moex_agent.runtime.reconcile_loop import PeriodicReconcileRunner

pytestmark = pytest.mark.integration


@pytest.fixture()
def pg_databases(admin_db_params: dict) -> Iterator[dict[str, str]]:  # type: ignore[type-arg]
    root = Path(__file__).resolve().parents[2]

    def dsn(dbname: str, user: str, password: str) -> str:
        return (
            f"host={admin_db_params['host']} port={admin_db_params['port']} "
            f"user={user} password={password} dbname={dbname} connect_timeout=5"
        )

    suffix = uuid4().hex[:10]
    test_db = f"moex_rcdef_{suffix}"
    app_role = f"moex_rcapp_{suffix}"
    app_password = secrets.token_urlsafe(24)
    admin_user = str(admin_db_params["user"])
    admin_password = str(admin_db_params["password"])
    try:
        admin = psycopg.connect(
            dsn(str(admin_db_params["dbname"]), admin_user, admin_password), autocommit=True
        )
    except Exception as exc:
        if os.environ.get("MOEX_REQUIRE_DB") == "1":
            raise
        pytest.skip(f"PostgreSQL unavailable: {exc}")
        return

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
            "app_url": app_url,
            "app_password": app_password,
            "app_role": app_role,
            "test_db": test_db,
        }
    finally:
        os.environ["APP_DB_USER"] = prev_app_user or ""
        if prev_db_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_db_url
        cleanup = psycopg.connect(
            dsn(str(admin_db_params["dbname"]), admin_user, admin_password), autocommit=True
        )
        with cleanup.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (test_db,),
            )
            cur.execute(pgsql.SQL("DROP DATABASE IF EXISTS {}").format(pgsql.Identifier(test_db)))
            cur.execute(pgsql.SQL("DROP ROLE IF EXISTS {}").format(pgsql.Identifier(app_role)))
        cleanup.close()


class _B:
    def __init__(self, cash: Decimal) -> None:
        self.cash = cash

    async def fetch_positions(self, account_id: str) -> list:
        return []

    async def fetch_cash(self, account_id: str) -> BrokerCashView:
        return BrokerCashView(
            account_id=account_id,
            total_cash_rub=self.cash,
            free_cash_rub=self.cash,
            reserved_for_orders_rub=Decimal("0"),
            liquid_portfolio_rub=self.cash,
        )

    async def fetch_open_orders(self, account_id: str) -> list:
        return []


def test_inflight_deferral_real_pg_then_window_expiry_halts(pg_databases: dict[str, str]) -> None:
    engine = create_engine(pg_databases["app_url"], future=True)
    acc = "acc-inflight-db-test"
    try:
        now = datetime.now(UTC)

        def internal_state(age_s: float | None) -> dict:
            uc = {
                "unposted_order_uuids": [],
                "unposted_fills_count": 0,
                "oldest_unposted_trade_ts": None,
            }
            if age_s is not None:
                uc = {
                    "unposted_order_uuids": ["11111111-1111-1111-1111-111111111111"],
                    "unposted_fills_count": 1,
                    "oldest_unposted_trade_ts": now - timedelta(seconds=age_s),
                }
            return {
                "positions": {},
                "cash_total": Decimal("100000"),
                "cash_free": Decimal("100000"),
                "orders": [],
                "unposted_comm": uc,
            }

        # Override only internal-state loader; run REAL compare against broker + REAL persist into PG
        holder: dict[str, float | None] = {"age": 30.0}

        async def run_steps() -> None:
            runner = PeriodicReconcileRunner(
                engine,
                broker=_B(Decimal("99975.31")),  # type: ignore[arg-type]
                account_id=acc,
                limits=default_risk_limits(),
                interval_seconds=45.0,
            )
            runner._load_internal_state = lambda: internal_state(holder["age"])  # type: ignore[method-assign]

            # 1) Fresh unposted commission -> deferred (no HALT_NEW, no CRITICAL incident)
            r1 = await runner.reconcile_once()
            assert r1.is_clean and runner.stats.inflight_deferred_runs == 1

            # 2) Another deferred cycle
            r2 = await runner.reconcile_once()
            assert r2.is_clean and runner.stats.inflight_deferred_runs == 2

            # 3) Now simulate unposted fill older than window -> real CRITICAL persist + HALT_NEW
            holder["age"] = 200.0
            r3 = await runner.reconcile_once()
            assert not r3.is_clean and r3.halt_new_required

        asyncio.run(run_steps())

        with engine.connect() as c:
            ks = c.execute(text("SELECT mode FROM kill_switch_state WHERE id=1")).scalar_one()
            assert ks == "HALT_NEW"
            inc = c.execute(
                text("SELECT kind, severity, status FROM reconcile_incidents WHERE account_id=:a"),
                {"a": acc},
            ).fetchall()
            assert inc == [("CASH_MISMATCH", "CRITICAL", "OPEN")]
            n_def = c.execute(
                text(
                    "SELECT count(*) FROM audit_log WHERE event_type='reconcile_cash_inflight_commission_deferred'"
                )
            ).scalar_one()
            assert int(n_def) == 2
    finally:
        engine.dispose()
