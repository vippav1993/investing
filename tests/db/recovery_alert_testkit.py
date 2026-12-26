from __future__ import annotations

import os
import secrets
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

ROOT = Path(__file__).resolve().parents[2]


class MigratedTemplate:
    """One Alembic-migrated base DB per module + fast TEMPLATE clones with a NOSUPERUSER app role."""

    def __init__(self, admin_db_params: dict[str, object]) -> None:
        self.params = admin_db_params
        self.suffix = uuid4().hex[:10]
        self.base_db = f"moex_base_{self.suffix}"
        self.app_role = f"moex_tapp_{self.suffix}"
        self.app_password = secrets.token_urlsafe(24)
        self.owner_password = str(admin_db_params["password"])
        self.owner_user = str(admin_db_params["user"])

    def _admin_dsn(self) -> str:
        return (
            f"host={self.params['host']} port={self.params['port']} "
            f"user={self.owner_user} password={self.owner_password} "
            f"dbname={self.params['dbname']} connect_timeout=5"
        )

    def __enter__(self) -> MigratedTemplate:
        with (
            psycopg.connect(self._admin_dsn(), autocommit=True) as admin,
            admin.cursor() as cur,
        ):
            cur.execute(
                sql.SQL(
                    "CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD {}"
                ).format(sql.Identifier(self.app_role), sql.Literal(self.app_password))
            )
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(self.base_db)))

        env = dict(os.environ)
        env["APP_DB_USER"] = self.app_role
        env["DATABASE_URL"] = self.owner_url(self.base_db)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Alembic upgrade failed on base DB: {proc.stderr[-1500:]}")
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        with (
            psycopg.connect(self._admin_dsn(), autocommit=True) as admin,
            admin.cursor() as cur,
        ):
            cur.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    sql.Identifier(self.base_db)
                )
            )
            cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(self.app_role)))

    def owner_url(self, dbname: str) -> str:
        return (
            f"postgresql+psycopg://{self.owner_user}:{self.owner_password}"
            f"@{self.params['host']}:{self.params['port']}/{dbname}"
        )

    def app_url(self, dbname: str) -> str:
        return (
            f"postgresql+psycopg://{self.app_role}:{self.app_password}"
            f"@{self.params['host']}:{self.params['port']}/{dbname}"
        )

    @contextmanager
    def clone(self) -> Iterator[tuple[Engine, Engine]]:
        dbname = f"moex_cl_{uuid4().hex[:10]}"
        with (
            psycopg.connect(self._admin_dsn(), autocommit=True) as admin,
            admin.cursor() as cur,
        ):
            cur.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(dbname), sql.Identifier(self.base_db)
                )
            )

        app_e = create_engine(self.app_url(dbname), pool_pre_ping=True)
        own_e = create_engine(self.owner_url(dbname), pool_pre_ping=True)
        try:
            yield app_e, own_e
        finally:
            app_e.dispose()
            own_e.dispose()
            with (
                psycopg.connect(self._admin_dsn(), autocommit=True) as admin,
                admin.cursor() as cur,
            ):
                cur.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        sql.Identifier(dbname)
                    )
                )


def set_instrument_params_sync(engine: Engine, instrument_uid: str, lot_size: int) -> None:
    now = datetime.now(UTC)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instrument_params_history ("
                " instrument_uid, valid_from, lot_size, min_price_increment, currency,"
                " source, available_ts)"
                " VALUES (:uid, :vf, :ls, 0.01, 'RUB', 'TEST_SEED', :av)"
            ),
            {
                "uid": instrument_uid,
                "vf": now - timedelta(days=2),
                "ls": lot_size,
                "av": now - timedelta(days=2),
            },
        )


async def seed_initial_cash(engine: Engine, account_id: str, cash_rub: Decimal) -> None:
    from moex_agent.core.enums import CashEntryType
    from moex_agent.core.messages import CashLedgerEntry
    from moex_agent.execution.ledger_store import (
        PostgresLedgerStore,
        deterministic_cash_entry_id,
    )

    now = datetime.now(UTC)
    entry = CashLedgerEntry(
        entry_id=deterministic_cash_entry_id(f"seed-deposit:{account_id}"),
        trace_id=f"seed-tr-{uuid4().hex}",
        account_id=account_id,
        entry_type=CashEntryType.CASH_DEPOSIT,
        amount_rub=cash_rub,
        settlement_date=now.date(),
        effective_ts=now - timedelta(minutes=10),
        note="TEST_INITIAL_DEPOSIT",
    )
    await PostgresLedgerStore(engine).record_cash_entry(entry)
