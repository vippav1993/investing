from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql as pgsql
from sqlalchemy import create_engine, text
from tests.db.test_analytics_registry import (
    _build_decision,
    _build_signal,
    _fill,
    _insert_bar,
    _insert_params,
    _place_order,
)

from moex_agent.analytics.service import PostgresAnalyticsService
from moex_agent.brokers.tinvest.streams import PostgresOrderStreamIngestor
from moex_agent.core.enums import KillSwitchMode, PositionEffect
from moex_agent.core.signal import Direction
from moex_agent.execution.approvals_db import consume_approval_once_server_time
from moex_agent.execution.ledger_store import PostgresLedgerStore
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.risk.approvals import consume_approval_once
from moex_agent.risk.kill_switch import KillSwitchSnapshot, reset_kill_switch
from moex_agent.risk.limits import compute_limits_sha256, default_risk_limits
from moex_agent.risk.reconcile import ReconcileService

pytestmark = pytest.mark.integration


@pytest.fixture()
def pg_databases(admin_db_params: dict) -> Iterator[dict[str, str]]:  # type: ignore[type-arg]
    """Fresh migrated DB and restricted app role per test in this file (no shared-state pollution)."""
    root = Path(__file__).resolve().parents[2]

    def dsn(dbname: str, user: str, password: str) -> str:
        return (
            f"host={admin_db_params['host']} port={admin_db_params['port']} "
            f"user={user} password={password} dbname={dbname} connect_timeout=5"
        )

    suffix = uuid4().hex[:10]
    test_db = f"moex_trioret_{suffix}"
    app_role = f"moex_trapp_{suffix}"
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
            "owner_sa_url": owner_url,
            "app_sa_url": app_url,
            "owner_psycopg_dsn": dsn(test_db, admin_user, admin_password),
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


T0 = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)


def _ks_row_to_snapshot(row: dict[str, object]) -> KillSwitchSnapshot:
    raw_cd = row["cooldown_until"]
    return KillSwitchSnapshot(
        mode=KillSwitchMode(str(row["mode"])),
        trigger_class=str(row["trigger_class"]),  # type: ignore[arg-type]
        trigger_code=str(row["trigger_code"]),
        triggered_at=row["triggered_at"],  # type: ignore[arg-type]
        cooldown_until=raw_cd,  # type: ignore[arg-type]
        last_reconcile_clean_at=row["last_reconcile_clean_at"],  # type: ignore[arg-type]
        acknowledged_by=row["acknowledged_by"]
        if row["acknowledged_by"] is None
        else str(row["acknowledged_by"]),
        state_version=int(str(row["state_version"])),
    )


def test_reconcile_auto_resolve_under_app_role_and_reset_policy(
    pg_databases: dict[str, str],
) -> None:
    limits = default_risk_limits()
    svc = ReconcileService(limits)
    acc = "ACC-RECON-DB-1"

    dirty = svc.compare(
        account_id=acc,
        internal_positions_lots={"uid-1": -120},
        broker_positions_lots={"uid-1": -120},
        ledger_cash_rub=Decimal("1049800"),
        ledger_free_cash_rub=Decimal("1049800"),
        broker_cash=_cash_view(acc, Decimal("1049775.1")),
        internal_orders=[],
        broker_orders=[],
        now=T0,
    )
    assert dirty.halt_new_required

    with psycopg.connect(pg_databases["app_psycopg_dsn"]) as conn:
        svc.persist(conn, dirty, actor="periodic-reconcile")
        n1 = conn.execute(
            "SELECT count(*) FROM reconcile_incidents WHERE account_id=%s AND status <> 'RESOLVED'",
            (acc,),
        ).fetchone()[0]
        assert n1 == len(dirty.findings) >= 1
        ks_mode = conn.execute("SELECT mode FROM kill_switch_state WHERE id=1").fetchone()[0]
        assert ks_mode == "HALT_NEW"

        # Repeat identical mismatch -> idempotent incident_id, no duplicates
        svc.persist(conn, dirty, actor="periodic-reconcile")
        n2 = conn.execute(
            "SELECT count(*) FROM reconcile_incidents WHERE account_id=%s AND status <> 'RESOLVED'",
            (acc,),
        ).fetchone()[0]
        assert n2 == n1

        clean = svc.compare(
            account_id=acc,
            internal_positions_lots={"uid-1": -120},
            broker_positions_lots={"uid-1": -120},
            ledger_cash_rub=Decimal("1049775.1"),
            ledger_free_cash_rub=Decimal("1049775.1"),
            broker_cash=_cash_view(acc, Decimal("1049775.1")),
            internal_orders=[],
            broker_orders=[],
            now=T0 + timedelta(minutes=20),
        )
        assert clean.is_clean
        svc.persist(conn, clean, actor="periodic-reconcile")
        open_after = conn.execute(
            "SELECT count(*) FROM reconcile_incidents WHERE account_id=%s AND status <> 'RESOLVED'",
            (acc,),
        ).fetchone()[0]
        assert open_after == 0
        bad_resolved = conn.execute(
            "SELECT count(*) FROM reconcile_incidents WHERE account_id=%s AND status='RESOLVED'"
            " AND (resolved_at IS NULL OR resolved_by IS NULL OR resolution_note IS NULL)",
            (acc,),
        ).fetchone()[0]
        assert bad_resolved == 0

        ks_row = conn.execute(
            "SELECT mode, trigger_class, trigger_code, triggered_at, cooldown_until,"
            " last_reconcile_clean_at, acknowledged_by, state_version"
            " FROM kill_switch_state WHERE id=1"
        ).fetchone()
        assert ks_row is not None
        ks_snap = KillSwitchSnapshot(
            mode=KillSwitchMode(ks_row[0]),
            trigger_class=ks_row[1],
            trigger_code=ks_row[2],
            triggered_at=ks_row[3],
            cooldown_until=ks_row[4],
            last_reconcile_clean_at=ks_row[5],
            acknowledged_by=ks_row[6],
            state_version=ks_row[7],
        )
        now_after_cd = T0 + timedelta(minutes=21)
        reset = reset_kill_switch(
            ks_snap,
            actor="operator:prolex-approved-in-chat-2026-12-29",
            reconcile_clean=True,
            reconcile_completed_at=T0 + timedelta(minutes=20),
            now=now_after_cd,
        )
        assert reset.mode == KillSwitchMode.NORMAL and reset.trigger_class == "NONE"
        assert reset.acknowledged_by == "operator:prolex-approved-in-chat-2026-12-29"


def _cash_view(acc: str, total: Decimal) -> object:
    from moex_agent.core.ports import BrokerCashView

    return BrokerCashView(
        account_id=acc,
        total_cash_rub=total,
        free_cash_rub=total,
        reserved_for_orders_rub=Decimal("0"),
        liquid_portfolio_rub=total,
    )


def test_l2_ttl_180_db_check_and_consume_after_60s_on_real_db(pg_databases: dict[str, str]) -> None:
    dsn = pg_databases["app_psycopg_dsn"]
    sid = uuid4()
    iuid = f"inst-ttl-{uuid4().hex[:10]}"
    oh = "a" * 64

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type)"
            " VALUES (%s, 'TTLT', 'TQBR', 'EQUITY')",
            (iuid,),
        )
        conn.execute(
            "INSERT INTO signals (signal_id, strategy_id, code_version, source, instrument_uid, ticker,"
            " class_code, direction, horizon_seconds, generated_at, data_asof, valid_until, ref_price,"
            " max_entry_price, risk_budget_rub, signal_hash, trace_id)"
            " VALUES (%s, 'test_strat', 'abc1234', 'QUANT_RULE', %s, 'TTLT', 'TQBR', 'LONG',"
            " 3600, %s, %s, %s, 100, 101, 1000, %s, 'trace-ttl-test-1234')",
            (sid, iuid, T0, T0 - timedelta(seconds=5), T0 + timedelta(hours=1), "b" * 64),
        )

        # 1) 180-second approval row is accepted by DB CHECK; consume at 120s (> old 60s cap) works once
        n1 = uuid4()
        conn.execute(
            "INSERT INTO autonomy_approvals (nonce, user_id, chat_id, order_hash, signal_id,"
            " created_at, expires_at) VALUES (%s, 745071787, 745071787, %s, %s, %s, %s)",
            (n1, oh, sid, T0, T0 + timedelta(seconds=180)),
        )
        assert (
            consume_approval_once(
                conn,
                nonce=n1,
                expected_user_id=745071787,
                expected_chat_id=745071787,
                expected_order_hash=oh,
                now=T0 + timedelta(seconds=120),
            )
            is True
        )
        assert (
            consume_approval_once(
                conn,
                nonce=n1,
                expected_user_id=745071787,
                expected_chat_id=745071787,
                expected_order_hash=oh,
                now=T0 + timedelta(seconds=121),
            )
            is False
        )

        # 2) server-time consumer accepts an order created 90 seconds ago with 180s TTL (<=180s check)
        n2 = uuid4()
        ca2 = datetime.now(UTC) - timedelta(seconds=90)
        conn.execute(
            "INSERT INTO autonomy_approvals (nonce, user_id, chat_id, order_hash, signal_id,"
            " created_at, expires_at) VALUES (%s, 745071787, 745071787, %s, %s, %s, %s)",
            (n2, oh, sid, ca2, ca2 + timedelta(seconds=180)),
        )
        assert (
            consume_approval_once_server_time(
                conn,
                nonce=n2,
                expected_user_id=745071787,
                expected_chat_id=745071787,
                expected_order_hash=oh,
            )
            is True
        )

        # 3) 181-second TTL is still rejected by DB CHECK (SQLSTATE 23514)
        with pytest.raises(psycopg.Error) as err:
            conn.execute(
                "INSERT INTO autonomy_approvals (nonce, user_id, chat_id, order_hash, signal_id,"
                " created_at, expires_at) VALUES (%s, 1, 1, %s, %s, %s, %s)",
                (uuid4(), "c" * 64, sid, T0, T0 + timedelta(seconds=181)),
            )
        assert err.value.sqlstate == "23514"


def test_short_and_long_with_order_level_commission_in_analytics(
    pg_databases: dict[str, str],
) -> None:
    asyncio.run(_run_short_long_analytics(pg_databases["app_sa_url"]))


async def _run_short_long_analytics(db_url: str) -> None:
    engine = create_engine(db_url, pool_pre_ping=True)
    try:
        limits = default_risk_limits()
        limits_sha = compute_limits_sha256(limits)
        wal = PostgresWalStore(engine, limits=limits)
        ledger = PostgresLedgerStore(engine)
        ingestor = PostgresOrderStreamIngestor(
            engine,
            wal_store=wal,
            ledger_store=ledger,
            settlement_date_for=lambda dt: date(2026, 12, 28),
        )
        t_base = datetime.now(UTC) - timedelta(minutes=30)
        uid = f"uid-sngsp-{uuid4().hex[:8]}"
        ticker = "SNGSP"
        _insert_params(
            engine,
            uid,
            ticker,
            lot_size=10,
            valid_from=t_base - timedelta(days=1),
            available_ts=t_base - timedelta(days=1),
        )
        _insert_bar(engine, uid, close="41.92", end_ts=t_base + timedelta(minutes=15))

        async def _seed_open(
            account_id: str, direction: Direction, qty: int, price: str, fee: Decimal
        ) -> tuple[object, object]:
            base_sig = _build_signal(
                ticker=ticker,
                uid=uid,
                direction=Direction.LONG,
                generated_at=t_base,
            )
            from moex_agent.core.signal import Signal

            dump = {**base_sig.model_dump(), "direction": direction, "ref_price": Decimal(price)}
            dump["max_entry_price"] = (
                Decimal(price) + Decimal("0.10") if direction == Direction.LONG else None
            )
            dump["min_entry_price"] = (
                Decimal(price) - Decimal("0.10") if direction == Direction.SHORT else None
            )
            sig = Signal.model_validate(dump)
            dec = _build_decision(
                sig, limits_sha, qty_lots=qty, limit_price=price, effect=PositionEffect.OPEN
            )
            intent = await _place_order(wal, sig, dec, account_id=account_id, position_lots=0)
            fill = _fill(
                intent, qty=qty, price=price, fee="0", trade_ts=t_base + timedelta(seconds=2)
            ).model_copy(update={"settlement_date": date(2026, 12, 28)})
            await ledger.record_fill(fill, lot_size=10)
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO cash_ledger (entry_id, account_id, entry_type, amount_rub,"
                        " settlement_date, effective_ts, trace_id)"
                        " VALUES (:e, :a, 'CASH_DEPOSIT', 1000000, '2026-12-28', :ts, 'dep-test')"
                    ),
                    {"e": uuid4(), "a": account_id, "ts": t_base},
                )
            delta = await ingestor.post_commission_delta_for_order(
                order_account=account_id,
                order_uuid=fill.order_uuid,
                reported_total=fee,
                effective_ts=t_base + timedelta(seconds=3),
            )
            assert delta == fee.quantize(Decimal("0.01"))
            # Idempotent repeat -> no second charge
            assert await ingestor.post_commission_delta_for_order(
                order_account=account_id,
                order_uuid=fill.order_uuid,
                reported_total=fee,
                effective_ts=t_base + timedelta(seconds=4),
            ) == Decimal("0")
            return intent, fill

        # SHORT account: open short 120 lots @ 41.50 (principal 49800, fee 24.90)
        short_acc = "ACC-SHORT-IT"
        await _seed_open(short_acc, Direction.SHORT, 120, "41.50", Decimal("24.90"))
        svc = PostgresAnalyticsService(engine)

        pf1 = await svc.get_portfolio(account_id=short_acc)
        open_items = pf1["positions"]["open_items"]
        assert len(open_items) == 1 and open_items[0]["direction"] == "SHORT"
        assert open_items[0]["open_lots"] == -120 and open_items[0]["open_shares"] == -1200
        # NAV = cash_total (1 000 000 + 49 800 - 24.90 = 1 049 775.10) + signed mark value (-1200*41.92)
        expected_nav_short = Decimal("1049775.10") + Decimal("-50304.00")
        assert Decimal(str(pf1["nav"]["nav_rub"])) == expected_nav_short

        det1 = await svc.get_trade_detail(
            account_id=short_acc, cycle_id=UUID(str(open_items[0]["cycle_id"]))
        )
        assert det1 is not None and det1["reconciliation"]["reconciles"] is True

        # Partial cover 40 lots @ 41.30 (principal 16520, fee 8.26)
        sig_cov = _build_signal(
            ticker=ticker,
            uid=uid,
            direction=Direction.FLAT,
            generated_at=t_base + timedelta(minutes=5),
        ).model_copy(update={"ref_price": Decimal("41.30")})
        dec_cov = _build_decision(
            sig_cov,
            limits_sha,
            qty_lots=40,
            limit_price="41.30",
            effect=PositionEffect.CLOSE,
        )
        intent_cov = await _place_order(
            wal, sig_cov, dec_cov, account_id=short_acc, position_lots=-120
        )
        cov_fill = _fill(
            intent_cov, qty=40, price="41.30", fee="0", trade_ts=t_base + timedelta(minutes=5)
        ).model_copy(update={"settlement_date": date(2026, 12, 28)})
        await ledger.record_fill(cov_fill, lot_size=10)
        d_cov = await ingestor.post_commission_delta_for_order(
            order_account=short_acc,
            order_uuid=cov_fill.order_uuid,
            reported_total=Decimal("8.26"),
            effective_ts=t_base + timedelta(minutes=5, seconds=2),
        )
        assert d_cov == Decimal("8.26")

        pf2 = await svc.get_portfolio(account_id=short_acc)
        items2 = pf2["positions"]["open_items"]
        assert len(items2) == 1 and items2[0]["open_lots"] == -80
        assert items2[0]["direction"] == "SHORT"
        det2 = await svc.get_trade_detail(
            account_id=short_acc, cycle_id=UUID(str(items2[0]["cycle_id"]))
        )
        assert det2 is not None and det2["reconciliation"]["reconciles"] is True

        # LONG account: open long 120 lots @ 41.515 (principal 49818, fee 24.909)
        long_acc = "ACC-LONG-IT"
        await _seed_open(long_acc, Direction.LONG, 120, "41.515", Decimal("24.909"))
        pf_l = await svc.get_portfolio(account_id=long_acc)
        l_items = pf_l["positions"]["open_items"]
        assert (
            len(l_items) == 1
            and l_items[0]["direction"] == "LONG"
            and l_items[0]["open_lots"] == 120
        )
        det_l = await svc.get_trade_detail(
            account_id=long_acc, cycle_id=UUID(str(l_items[0]["cycle_id"]))
        )
        assert det_l is not None and det_l["reconciliation"]["reconciles"] is True

        # INCIDENT_RESOLUTION position+cash paired adjustment closes remaining -80 short cleanly
        inc_id = uuid4()
        tr_adj = f"incident-adj-{uuid4().hex[:24]}"
        adj_entry_id = uuid4()
        now_adj = t_base + timedelta(minutes=10)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO reconcile_incidents (incident_id, account_id, kind, severity,"
                    " expected, observed, status, detected_at, trace_id)"
                    " VALUES (:i, :a, 'POSITION_MISMATCH', 'CRITICAL', '{}'::jsonb, '{}'::jsonb,"
                    " 'OPEN', :ts, :tr)"
                ),
                {"i": inc_id, "a": short_acc, "ts": now_adj, "tr": tr_adj},
            )
            conn.execute(
                text(
                    "INSERT INTO position_ledger (entry_id, account_id, instrument_uid,"
                    " fill_id, qty_lots_delta, trade_ts, settlement_date, entry_type, incident_id, trace_id)"
                    " VALUES (:e, :a, :u, NULL, 80, :ts, '2026-12-28', 'INCIDENT_RESOLUTION', :inc, :tr)"
                ),
                {
                    "e": adj_entry_id,
                    "a": short_acc,
                    "u": uid,
                    "ts": now_adj,
                    "inc": inc_id,
                    "tr": tr_adj,
                },
            )
            # principal = -80 lots * 10 shares * 41.10 = -32880.00 RUB cash for BUY cover 80 lots
            conn.execute(
                text(
                    "INSERT INTO cash_ledger (entry_id, account_id, entry_type, amount_rub,"
                    " settlement_date, effective_ts, ref_fill_id, trace_id)"
                    " VALUES (:ce, :a, 'TRADE_PRINCIPAL', :amt, '2026-12-28', :ts, NULL, :tr)"
                ),
                {
                    "ce": uuid4(),
                    "a": short_acc,
                    "amt": Decimal("80") * Decimal("10") * Decimal("-41.10"),
                    "ts": now_adj,
                    "tr": tr_adj,
                },
            )

        pf3 = await svc.get_portfolio(account_id=short_acc)
        assert pf3["positions"]["open_items"] == []
        assert pf3["positions"]["open_positions_count"] == 0
        lst = await svc.list_trades(account_id=short_acc, limit=10, status="CLOSED")
        closed_items = lst.get("items") or lst.get("trades") or lst.get("cycles") or []
        assert closed_items, f"no closed items in {list(lst.keys())}"
        cyc_id = UUID(str(closed_items[0]["cycle_id"]))
        det_adj = await svc.get_trade_detail(account_id=short_acc, cycle_id=cyc_id)
        assert det_adj is not None and det_adj["reconciliation"]["reconciles"] is True
    finally:
        engine.dispose()


def test_filled_rpc_outcome_consumes_and_reconcile_ignores_stale_reservation(
    pg_databases: dict[str, str],
) -> None:
    from tests.db.test_analytics_registry import _order_event

    from moex_agent.core.enums import OrderStatus
    from moex_agent.core.ports import BrokerCashView
    from moex_agent.execution.wal_store import PostgresWalStore
    from moex_agent.risk.limits import default_risk_limits
    from moex_agent.runtime.reconcile_loop import PeriodicReconcileRunner

    class _B:
        async def fetch_positions(self, account_id: str) -> list:
            return []

        async def fetch_cash(self, account_id: str) -> BrokerCashView:
            return BrokerCashView(
                account_id=account_id,
                total_cash_rub=Decimal("100000"),
                free_cash_rub=Decimal("100000"),
                reserved_for_orders_rub=Decimal("0"),
                liquid_portfolio_rub=Decimal("100000"),
            )

        async def fetch_open_orders(self, account_id: str) -> list:
            return []

    async def _go() -> None:
        engine = create_engine(pg_databases["owner_sa_url"])
        try:
            limits = default_risk_limits()
            limits_sha = compute_limits_sha256(limits)
            t_now = datetime.now(UTC)
            uid = f"uid-res-{uuid4().hex[:8]}"
            _insert_params(
                engine,
                uid,
                "REST",
                lot_size=10,
                valid_from=t_now - timedelta(days=1),
                available_ts=t_now - timedelta(days=1),
            )
            wal = PostgresWalStore(engine, limits=limits)
            acc = "ACC-RES-TEST"
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO cash_ledger (entry_id, account_id, entry_type, amount_rub, settlement_date, effective_ts, trace_id)"
                        " VALUES (:e, :a, 'CASH_DEPOSIT', 100000, :sd, :ts, 'res-dep')"
                    ),
                    {"e": uuid4(), "a": acc, "sd": date.today(), "ts": t_now},
                )

            sig = _build_signal(
                ticker="REST", uid=uid, direction=Direction.LONG, generated_at=t_now
            )
            dec = _build_decision(sig, limits_sha, qty_lots=5, limit_price="100")
            intent = await _place_order(
                wal, sig, dec, account_id=acc, position_lots=0, send_to=OrderStatus.ACKED
            )
            from moex_agent.core.determinism import deterministic_uuid

            order_uuid = deterministic_uuid("paper", f"order:{intent.intent_id}")
            rid = uuid4()
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO cash_reservations (reservation_id, account_id, order_uuid, amount_rub, status)"
                        " VALUES (:r, :a, :o, 45000, 'ACTIVE')"
                    ),
                    {"r": rid, "a": acc, "o": order_uuid},
                )

            ev = _order_event(
                intent, order_uuid, OrderStatus.ACKED, OrderStatus.FILLED, datetime.now(UTC)
            )
            await wal.record_broker_rpc_outcome(ev)
            with engine.connect() as conn:
                st = conn.execute(
                    text("SELECT status, closed_at FROM cash_reservations WHERE reservation_id=:r"),
                    {"r": rid},
                ).fetchone()
            assert st is not None and st[0] == "CONSUMED" and st[1] is not None

            # Even if a stale ACTIVE row exists on a FILLED order, reconcile ignores it in cash_free
            rid2 = uuid4()
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO cash_reservations (reservation_id, account_id, order_uuid, amount_rub, status)"
                        " VALUES (:r, :a, :o, 45000, 'ACTIVE')"
                    ),
                    {"r": rid2, "a": acc, "o": order_uuid},
                )
            rr = await PeriodicReconcileRunner(
                engine, broker=_B(), account_id=acc, limits=limits, interval_seconds=30.0
            ).reconcile_once()
            assert rr.is_clean, rr.findings
            # Note: orders internal active check ignores FILLED orders too -> no ORDER_MISMATCH
            with engine.begin() as conn:
                conn.execute(
                    text("DELETE FROM cash_reservations WHERE reservation_id=:r"), {"r": rid2}
                ) if False else None
        finally:
            engine.dispose()

    asyncio.run(_go())
