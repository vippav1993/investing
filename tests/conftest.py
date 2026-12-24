from __future__ import annotations

import os
import secrets
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from hypothesis import settings as hyp_settings
from psycopg import sql
from sqlalchemy import create_engine
from sqlalchemy.engine import Connection, Engine

from moex_agent.core.time import UtcDatetime  # noqa: F401 - ensure package importable early

REPO_ROOT = Path(__file__).resolve().parents[1]

hyp_settings.register_profile("dev", max_examples=100, derandomize=True, deadline=None)
hyp_settings.register_profile("ci", max_examples=10_000, derandomize=True, deadline=None)
hyp_settings.load_profile(
    os.environ.get("HYPOTHESIS_PROFILE", "ci" if os.environ.get("CI") else "dev")
)


def _read_dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            out[k.strip()] = v.strip()
    return out


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    for key in (
        "DATABASE_URL",
        "API_TOKEN",
        "TRADING_ENV",
        "BROKER_GRPC_ENDPOINT",
        "CAPITAL_RUB",
        "DEDICATED_ACCOUNT",
        "AUTONOMY",
        "LIVE_TRADING_ACK",
        "EVENING_SESSION_ENABLED",
        "DEDICATED_ACCOUNT",
    ):
        monkeypatch.delenv(key, raising=False)
    yield


@pytest.fixture(scope="session")
def admin_db_params() -> dict[str, object]:
    env = _read_dotenv(REPO_ROOT / ".env")
    host = os.environ.get("MOEX_TEST_DB_HOST", "127.0.0.1")
    port = int(os.environ.get("MOEX_TEST_DB_PORT", env.get("DB_PORT", "5432")))
    user = env.get("POSTGRES_USER", "moex_owner")
    password = env.get("POSTGRES_PASSWORD", "")
    dbname = env.get("POSTGRES_DB", "moex")
    return {"host": host, "port": port, "user": user, "password": password, "dbname": dbname}


def _connect_dsn(params: dict[str, object], dbname: str | None = None) -> str:
    return (
        f"host={params['host']} port={params['port']} user={params['user']} "
        f"password={params['password']} dbname={dbname or params['dbname']} connect_timeout=5"
    )


def _sa_url(
    params: dict[str, object], dbname: str, user: str | None = None, password: str | None = None
) -> str:
    u = user if user is not None else str(params["user"])
    p = password if password is not None else str(params["password"])
    return f"postgresql+psycopg://{u}:{p}@{params['host']}:{params['port']}/{dbname}"


@pytest.fixture(scope="session")
def pg_databases(admin_db_params: dict[str, object]) -> Iterator[dict[str, str]]:
    """Create a fresh empty database + dedicated app role per test session, migrate via Alembic."""
    require_db = os.environ.get("MOEX_REQUIRE_DB", "0") == "1"
    try:
        admin = psycopg.connect(_connect_dsn(admin_db_params), autocommit=True)
    except Exception as exc:
        if require_db:
            raise RuntimeError("MOEX_REQUIRE_DB=1 but PostgreSQL is unreachable") from exc
        pytest.skip(f"PostgreSQL unavailable for integration tests: {exc}")

    suffix = uuid4().hex[:10]
    test_db = f"moex_test_{suffix}"
    app_role = f"moex_test_app_{suffix}"
    app_password = secrets.token_urlsafe(24)

    with admin.cursor() as cur:
        cur.execute(
            sql.SQL(
                "CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}"
            ).format(sql.Identifier(app_role), sql.Literal(app_password))
        )
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(test_db)))

    os.environ["APP_DB_USER"] = app_role
    prev_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = _sa_url(admin_db_params, test_db)

    try:
        from alembic import command
        from alembic.config import Config

        _cfg = Config(str(REPO_ROOT / "alembic.ini"))
        _cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
        command.upgrade(_cfg, "head")
        yield {
            "test_db": test_db,
            "app_role": app_role,
            "app_password": app_password,
            "owner_sa_url": _sa_url(admin_db_params, test_db),
            "app_sa_url": _sa_url(admin_db_params, test_db, user=app_role, password=app_password),
            "owner_psycopg_dsn": _connect_dsn(admin_db_params, test_db),
            "app_psycopg_dsn": (
                f"host={admin_db_params['host']} port={admin_db_params['port']} "
                f"user={app_role} password={app_password} dbname={test_db} connect_timeout=5"
            ),
        }
    finally:
        if prev_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_url
        os.environ["APP_DB_USER"] = "moex_app"
        try:
            with admin.cursor() as cur:
                cur.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        sql.Identifier(test_db)
                    )
                )
                cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(app_role)))
        finally:
            admin.close()


@pytest.fixture()
def pg_owner_conn(
    pg_databases: dict[str, str],
) -> Iterator[psycopg.Connection[psycopg.rows.DictRow]]:
    from psycopg.rows import dict_row

    conn = psycopg.connect(pg_databases["owner_psycopg_dsn"], row_factory=dict_row)
    try:
        yield conn
        conn.rollback()
    finally:
        conn.close()


@pytest.fixture()
def pg_owner_engine(pg_databases: dict[str, str]) -> Iterator[Engine]:
    engine = create_engine(pg_databases["owner_sa_url"], pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def sa_tx_conn(pg_owner_engine: Engine) -> Iterator[Connection]:
    conn = pg_owner_engine.connect()
    trans = conn.begin()
    try:
        yield conn
    finally:
        trans.rollback()
        conn.close()
