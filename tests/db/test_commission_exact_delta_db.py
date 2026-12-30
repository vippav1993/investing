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

from moex_agent.brokers.tinvest.streams import PostgresOrderStreamIngestor
from moex_agent.core.audit import verify_audit_chain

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
    test_db = f"moex_cdex_{suffix}"
    app_role = f"moex_cdapp_{suffix}"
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
            "owner_url": owner_url,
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


def test_exact_commission_delta_heals_rounding_drift_and_is_idempotent(
    pg_databases: dict[str, str],
) -> None:
    engine = create_engine(pg_databases["app_url"], future=True)
    ing = PostgresOrderStreamIngestor.__new__(PostgresOrderStreamIngestor)
    ing.engine = engine
    ing.settlement_date_for = lambda dt: dt.astimezone(UTC).date()  # type: ignore[method-assign]

    acc = "acc-comm-exact"
    ou = uuid4()
    note = f"order_stream_exec_comm:{ou}"
    now = datetime.now(UTC) - timedelta(minutes=1)

    try:
        with engine.begin() as c:
            c.execute(
                text(
                    "INSERT INTO cash_ledger (entry_id, account_id, entry_type, amount_rub, currency,"
                    " settlement_date, effective_ts, trace_id, note) VALUES"
                    " (:e, :a, 'COMMISSION', -24.60, 'RUB', :sd, :ts, :tr, :n)"
                ),
                {
                    "e": uuid4(),
                    "a": acc,
                    "sd": now.date(),
                    "ts": now,
                    "tr": "seed-rounded-comm",
                    "n": note,
                },
            )

        async def run() -> None:
            # Legacy row -24.60 vs exact broker cumulative 24.596 -> correction delta -0.004 (credit +0.004 to cash_ledger)
            d1 = await ing.post_commission_delta_for_order(
                order_account=acc, order_uuid=ou, reported_total=Decimal("24.596"), effective_ts=now
            )
            assert d1 == Decimal("-0.004"), d1

            # Repeat exact same cumulative -> zero delta, nothing inserted
            d2 = await ing.post_commission_delta_for_order(
                order_account=acc, order_uuid=ou, reported_total=Decimal("24.596"), effective_ts=now
            )
            assert d2 == Decimal("0"), d2

            # Increase cumulative to fractional nano-ruble value -> exact delta
            target = Decimal("50.123456789")
            d3 = await ing.post_commission_delta_for_order(
                order_account=acc, order_uuid=ou, reported_total=target, effective_ts=now
            )
            assert d3 == Decimal("25.527456789"), d3

        asyncio.run(run())

        with engine.connect() as c:
            total = c.execute(
                text(
                    "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger WHERE account_id=:a AND note=:n"
                ),
                {"a": acc, "n": note},
            ).scalar_one()
            assert Decimal(str(total)) == Decimal("-50.123456789")

            # Also test pure first-time posting on fresh order (fractional kopeck never rounded)
            ou2 = uuid4()
            n2 = f"order_stream_exec_comm:{ou2}"

            async def run2():
                return await ing.post_commission_delta_for_order(
                    order_account=acc,
                    order_uuid=ou2,
                    reported_total=Decimal("12.345"),
                    effective_ts=now,
                )

            d4 = asyncio.run(run2())
            assert d4 == Decimal("12.345")
            total2 = c.execute(
                text(
                    "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger WHERE account_id=:a AND note=:n"
                ),
                {"a": acc, "n": n2},
            ).scalar_one()
            assert Decimal(str(total2)) == Decimal("-12.345")

        # Verify append-only hash chain is intact (as app role SELECT allowed)
        with psycopg.connect(
            pg_databases["owner_url"].replace("postgresql+psycopg://", "postgresql://")
        ) as own:
            rows = [
                {
                    "prev_hash": r[0],
                    "entry_hash": r[1],
                    "occurred_at_iso": r[2].isoformat(),
                    "event_type": r[3],
                    "actor": r[4],
                    "trace_id": r[5],
                    "payload": r[6],
                }
                for r in own.execute(
                    "SELECT prev_hash, entry_hash, occurred_at, event_type, actor, trace_id, payload FROM audit_log ORDER BY audit_seq ASC"
                ).fetchall()
            ]
        verify_audit_chain(rows)
    finally:
        engine.dispose()
