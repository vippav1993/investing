from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql as pgsql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from tests.backtest.test_engine import sample_events, settlement_for

from moex_agent.analytics.service import PostgresAnalyticsService
from moex_agent.core.audit import verify_audit_chain
from moex_agent.core.enums import AutonomyLevel
from moex_agent.execution.corporate_actions import (
    CorporateActionError,
    DividendActionInput,
    PostgresCorporateActionStore,
)
from moex_agent.execution.matching import MatchingInstrumentContext
from moex_agent.execution.paper_session import PaperSessionInstrument, PostgresPaperSession
from moex_agent.risk.kernel import InstrumentRiskSpec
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
    test_db = f"moex_corp_{suffix}"
    app_role = f"moex_caapp_{suffix}"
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
            "owner_psycopg_dsn": dsn(test_db, admin_user, admin_password),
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


def _instrument_specs() -> dict[str, PaperSessionInstrument]:
    uid = "uid-1"
    risk = InstrumentRiskSpec(
        instrument_uid=uid,
        sector="banks",
        lot_size=10,
        tick=Decimal("0.01"),
        limit_up=Decimal("2000"),
        limit_down=Decimal("1"),
    )
    matching = MatchingInstrumentContext(
        instrument_uid=uid,
        lot_size=10,
        tick=Decimal("0.01"),
        limit_up=Decimal("2000"),
        limit_down=Decimal("1"),
        adv_shares=Decimal("100000000"),
        sigma_day_bps=Decimal("100"),
    )
    return {
        uid: PaperSessionInstrument(
            risk=risk,
            matching=matching,
            ticker="SBER",
            class_code="TQBR",
            session_volume_lots=Decimal("1000000"),
        )
    }


def _verify_all_audit_rows(engine: Engine) -> int:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash"
                " FROM audit_log ORDER BY audit_seq"
            )
        ).all()
    verify_audit_chain(
        [
            {
                "occurred_at_iso": r[0].isoformat(),
                "actor": r[1],
                "event_type": r[2],
                "trace_id": r[3],
                "payload": r[4],
                "prev_hash": r[5],
                "entry_hash": r[6],
            }
            for r in rows
        ]
    )
    return len(rows)


def test_dividend_and_reversal_on_real_paper_fills_under_app_role(
    owner_engine: Engine, app_engine: Engine
) -> None:
    account_id = "ACC-DIV-REAL"
    start = datetime(2025, 1, 6, 7, 0, tzinfo=UTC)
    session = PostgresPaperSession(
        engine=app_engine,
        account_id=account_id,
        instruments=_instrument_specs(),
        limits=default_risk_limits(),
        initial_cash_rub=Decimal("1000000"),
        start_time=start,
        initial_settlement_date=settlement_for(start),
        settlement_date_for=settlement_for,
        code_version="0123456789abcdef",
        autonomy=AutonomyLevel.L2,
        allow_simulated_l2_approvals=True,
        compute_outcomes=False,
    )
    asyncio.run(session.run(sample_events()))

    with owner_engine.connect() as conn:
        settlement_rows = conn.execute(
            text(
                "SELECT settlement_date, SUM(qty_lots_delta)::bigint FROM position_ledger"
                " WHERE account_id = :a AND instrument_uid = 'uid-1'"
                " GROUP BY settlement_date ORDER BY settlement_date"
            ),
            {"a": account_id},
        ).all()
    assert settlement_rows, "paper session produced real settled positions"
    record_date: date = settlement_rows[0][0]

    with owner_engine.connect() as conn:
        lots_by_record = int(
            conn.execute(
                text(
                    "SELECT COALESCE(SUM(qty_lots_delta), 0)::bigint FROM position_ledger"
                    " WHERE account_id = :a AND instrument_uid = 'uid-1' AND settlement_date <= :rd"
                ),
                {"a": account_id, "rd": record_date},
            ).scalar_one()
        )
        cash_before = Decimal(
            str(
                conn.execute(
                    text(
                        "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger WHERE account_id = :a"
                    ),
                    {"a": account_id},
                ).scalar_one()
            )
        )

    store_app = PostgresCorporateActionStore(app_engine)
    action_id = store_app.insert_action(
        DividendActionInput(
            instrument_uid="uid-1",
            status="ACTIVE",
            record_date=record_date,
            payment_date=record_date,
            amount_per_share=Decimal("1.40"),
            amount_net_per_share=Decimal("1.22"),
            tax_rate=Decimal("0.13"),
            source="test-pit-real",
            available_ts=datetime.combine(record_date, datetime.min.time(), tzinfo=UTC),
        )
    )

    assert lots_by_record > 0
    expected_shares = lots_by_record * 10
    expected_net = (Decimal(expected_shares) * Decimal("1.22")).quantize(Decimal("0.01"))

    pit_before_availability = store_app.apply_dividend(
        corporate_action_id=action_id,
        account_id=account_id,
        as_of=datetime(2024, 12, 1, tzinfo=UTC),
    )
    assert pit_before_availability.disposition == "SKIP"
    assert pit_before_availability.reason_code == "NOT_AVAILABLE_YET_PIT"

    posted = store_app.apply_dividend(
        corporate_action_id=action_id,
        account_id=account_id,
        as_of=datetime.combine(record_date, datetime.min.time(), tzinfo=UTC),
    )
    assert posted.disposition == "POST"
    assert posted.amount_rub == expected_net
    assert posted.duplicate is False

    repeated = store_app.apply_dividend(
        corporate_action_id=action_id,
        account_id=account_id,
        as_of=datetime(2026, 7, 22, tzinfo=UTC),
    )
    assert repeated.disposition == "ALREADY_POSTED" and repeated.duplicate is True

    svc = PostgresAnalyticsService(app_engine, trading_env="paper")

    async def check_analytics(expected_div_net: str) -> None:
        trades = await svc.list_trades(account_id=account_id, limit=50, offset=0)
        assert trades["total"] > 0
        for item in trades["items"]:
            detail = await svc.get_trade_detail(
                account_id=account_id, cycle_id=UUID(str(item["cycle_id"]))
            )
            assert detail is not None
            assert detail["reconciliation"]["reconciles"] is True
        portfolio = await svc.get_portfolio(account_id=account_id)
        actual_div = Decimal(
            str(portfolio["cash"]["non_external_breakdown"]["dividend_coupon_net_rub"])
        )
        assert actual_div == Decimal(expected_div_net)

    asyncio.run(check_analytics(format(expected_net, "f")))

    with owner_engine.connect() as conn:
        tax_rows_for_div = int(
            conn.execute(
                text(
                    "SELECT count(*) FROM cash_ledger WHERE account_id = :a"
                    " AND entry_type = 'TAX' AND corporate_action_id = :c"
                ),
                {"a": account_id, "c": action_id},
            ).scalar_one()
        )
        total_cash_after_div = Decimal(
            str(
                conn.execute(
                    text(
                        "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger WHERE account_id = :a"
                    ),
                    {"a": account_id},
                ).scalar_one()
            )
        )
    assert tax_rows_for_div == 0  # net dividend never taxed twice
    assert total_cash_after_div == cash_before + expected_net

    rev1 = store_app.apply_dividend(
        corporate_action_id=action_id,
        account_id=account_id,
        as_of=datetime.combine(record_date, datetime.min.time(), tzinfo=UTC),
        force_reversal_note="CANCELLED_AFTER_POST",
    )
    assert rev1.disposition == "REVERSE" and rev1.amount_rub == -expected_net
    rev2 = store_app.apply_dividend(
        corporate_action_id=action_id,
        account_id=account_id,
        as_of=datetime.combine(record_date, datetime.min.time(), tzinfo=UTC),
        force_reversal_note="CANCELLED_AFTER_POST",
    )
    assert rev2.disposition == "ALREADY_REVERSED" and rev2.duplicate is True

    asyncio.run(check_analytics("0"))

    with owner_engine.connect() as conn:
        total_cash_after_rev = Decimal(
            str(
                conn.execute(
                    text(
                        "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger WHERE account_id = :a"
                    ),
                    {"a": account_id},
                ).scalar_one()
            )
        )
        ref_links = conn.execute(
            text(
                "SELECT ref_cash_entry_id FROM cash_ledger WHERE account_id = :a"
                " AND corporate_action_id = :c AND amount_rub < 0"
            ),
            {"a": account_id, "c": action_id},
        ).scalar_one()
    assert total_cash_after_rev == cash_before
    assert ref_links == posted.entry_id
    assert _verify_all_audit_rows(owner_engine) >= 3


def test_corporate_actions_insert_dedup_and_missing_lot_size(
    owner_engine: Engine, app_engine: Engine
) -> None:
    store = PostgresCorporateActionStore(app_engine)
    with owner_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type)"
                " VALUES ('uid-nolot-1', 'NLOT', 'TQBR', 'EQUITY') ON CONFLICT DO NOTHING"
            )
        )
    inp = DividendActionInput(
        instrument_uid="uid-nolot-1",
        status="ACTIVE",
        record_date=date(2026, 7, 10),
        payment_date=date(2026, 7, 20),
        amount_net_per_share=Decimal("5"),
        source="test-dedup",
        available_ts=datetime(2026, 5, 1, tzinfo=UTC),
    )
    id1 = store.insert_action(inp)
    id2 = store.insert_action(inp)
    assert id1 == id2

    with pytest.raises(CorporateActionError) as exc:
        store.apply_dividend(
            corporate_action_id=id1,
            account_id="ACC-NO-LOT",
            as_of=datetime(2026, 7, 21, tzinfo=UTC),
        )
    assert exc.value.code == "LOT_SIZE_HISTORY_MISSING"
