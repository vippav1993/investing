from __future__ import annotations

import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql as pgsql
from psycopg.rows import dict_row
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.exc import DBAPIError

from moex_agent.core.audit import GENESIS_PREV_HASH, compute_entry_hash, verify_audit_chain
from moex_agent.risk.approvals import consume_approval_once
from moex_agent.risk.quant_gate import fetch_n_trials

REPO_ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
REQUIRED_TABLES = {
    "instruments",
    "instrument_params_history",
    "session_calendar",
    "session_intervals",
    "index_constituents_history",
    "bars",
    "price_adjustments",
    "corporate_actions",
    "macro_observations",
    "documents",
    "response_cassettes",
    "signals",
    "llm_usage_ledger",
    "risk_decisions",
    "order_intents",
    "orders",
    "order_id_history",
    "order_events",
    "fills",
    "position_ledger",
    "cash_ledger",
    "reconcile_incidents",
    "risk_limits_versions",
    "kill_switch_state",
    "autonomy_approvals",
    "audit_log",
    "experiment_trials",
    "outbox_events",
    "signal_outcomes",
}


def _hex64() -> str:
    return uuid4().hex + uuid4().hex


def _intent_sql() -> str:
    return (
        "INSERT INTO order_intents (intent_id, root_intent_id, parent_intent_id, retry_seq, idempotency_key, "
        "signal_id, risk_decision_id, limits_sha256, account_id, instrument_uid, side, qty_lots, limit_price, "
        "created_at, expires_at, trace_id) VALUES (:iid, :root_id, :parent_id, :retry, :key, :sid, :rdid, :lsha, "
        "'ACC-1', :iu, 'BUY', 10, 100.5, :created_at, :expires_at, 'trace-intent-123456')"
    )


def _expect_pg_error(
    conn: Connection,
    stmt: str,
    params: dict[str, object] | None = None,
    *,
    pgcode: str | None = None,
    contains: str | None = None,
) -> None:
    with pytest.raises(DBAPIError) as ei, conn.begin_nested():
        conn.execute(text(stmt), params or {})
    orig = ei.value.orig
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    msg = str(getattr(getattr(orig, "diag", None), "message_primary", "") or str(orig))
    if pgcode is not None:
        assert sqlstate == pgcode, f"Expected SQLSTATE {pgcode}, got {sqlstate}: {msg}"
    if contains is not None:
        assert contains.lower() in msg.lower(), f"Expected {contains!r} in {msg!r}"


def _seed_base(conn: Connection) -> dict[str, object]:
    tag = uuid4().hex[:8].upper()
    instrument_uid = f"inst-{uuid4().hex}"
    ticker = f"T{tag[:8]}"
    limits_sha = _hex64()
    sig_id = uuid4()
    rd_id = uuid4()

    conn.execute(
        text(
            "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type) VALUES (:iu, :tk, 'TQBR', 'EQUITY')"
        ),
        {"iu": instrument_uid, "tk": ticker},
    )
    conn.execute(
        text(
            "INSERT INTO risk_limits_versions (id, kind, version, sha256, limits_json, yaml_text, approved_by, is_active) "
            "VALUES (:id, 'RISK_LIMITS', :v, :sha, '{}'::jsonb, 'v: 1', 'test', FALSE)"
        ),
        {"id": uuid4(), "v": secrets.randbelow(1_000_000_000) + 10, "sha": limits_sha},
    )
    conn.execute(
        text(
            "INSERT INTO signals (signal_id, strategy_id, code_version, source, instrument_uid, ticker, class_code, "
            "direction, horizon_seconds, generated_at, data_asof, valid_until, ref_price, max_entry_price, "
            "risk_budget_rub, signal_hash, trace_id) VALUES (:sid, 'test_strat', 'abc1234', 'QUANT_RULE', :iu, :tk, "
            "'TQBR', 'LONG', 3600, :gen, :asof, :valid, 100, 101, 1000, :shash, 'trace-seed-123456')"
        ),
        {
            "sid": sig_id,
            "iu": instrument_uid,
            "tk": ticker,
            "gen": T0,
            "asof": T0 - timedelta(seconds=5),
            "valid": T0 + timedelta(hours=1),
            "shash": _hex64(),
        },
    )
    conn.execute(
        text(
            "INSERT INTO risk_decisions (decision_id, signal_id, approved, rule_codes, qty_lots, limit_price, "
            "limits_sha256, state_hash, kill_switch, autonomy, decided_at, trace_id) VALUES (:did, :sid, TRUE, "
            "'[\"OK\"]'::jsonb, 10, 100.5, :lsha, :sthash, 'NORMAL', 'L2', :dec, 'trace-seed-123456')"
        ),
        {
            "did": rd_id,
            "sid": sig_id,
            "lsha": limits_sha,
            "sthash": _hex64(),
            "dec": T0 + timedelta(seconds=1),
        },
    )
    return {
        "instrument_uid": instrument_uid,
        "ticker": ticker,
        "limits_sha256": limits_sha,
        "signal_id": sig_id,
        "risk_decision_id": rd_id,
    }


def _insert_intent_params(seed: dict[str, object], **kw: object) -> dict[str, object]:
    p: dict[str, object] = {
        "iid": uuid4(),
        "root_id": None,
        "parent_id": None,
        "retry": 0,
        "key": uuid4(),
        "sid": seed["signal_id"],
        "rdid": seed["risk_decision_id"],
        "lsha": seed["limits_sha256"],
        "iu": seed["instrument_uid"],
        "created_at": T0 + timedelta(seconds=5),
        "expires_at": T0 + timedelta(minutes=5),
    }
    p.update(kw)
    if p["root_id"] is None:
        p["root_id"] = p["iid"]
    return p


def _insert_intent(conn: Connection, params: dict[str, object]) -> None:
    conn.execute(text(_intent_sql()), params)


@pytest.mark.integration
def test_all_required_tables_views_and_singleton_exist(sa_tx_conn: Connection) -> None:
    rows = (
        sa_tx_conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))
        .scalars()
        .all()
    )
    missing = REQUIRED_TABLES - set(rows)
    assert not missing, f"Missing tables: {missing}"

    views = set(
        sa_tx_conn.execute(
            text("SELECT table_name FROM information_schema.views WHERE table_schema = 'public'")
        )
        .scalars()
        .all()
    )
    assert {"v_signal_execution_funnel", "v_signal_pnl_report"} <= views

    mode = sa_tx_conn.execute(text("SELECT mode FROM kill_switch_state WHERE id = 1")).scalar_one()
    assert mode == "NORMAL"
    rev = sa_tx_conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    assert rev == "0001_phase0_schema"


@pytest.mark.integration
def test_only_one_active_limits_version_per_kind(sa_tx_conn: Connection) -> None:
    ins_sql = (
        "INSERT INTO risk_limits_versions (id, kind, version, sha256, limits_json, yaml_text, approved_by, is_active) "
        "VALUES (:id, 'QUANT_GATE', :v, :s, '{}'::jsonb, 'x', 'test', TRUE)"
    )
    sa_tx_conn.execute(
        text(ins_sql), {"id": uuid4(), "v": secrets.randbelow(1_000_000) + 10, "s": _hex64()}
    )
    with pytest.raises(DBAPIError), sa_tx_conn.begin_nested():
        sa_tx_conn.execute(
            text(ins_sql), {"id": uuid4(), "v": secrets.randbelow(1_000_000) + 10, "s": _hex64()}
        )


@pytest.mark.integration
def test_app_role_exact_privileges_and_append_only_layers(
    sa_tx_conn: Connection, pg_databases: dict[str, str]
) -> None:
    role = pg_databases["app_role"]
    for tbl in ("audit_log", "order_events", "cash_ledger"):
        row = sa_tx_conn.execute(
            text(
                "SELECT has_table_privilege(:r, :t, 'SELECT') AS s, "
                "has_table_privilege(:r, :t, 'INSERT') AS i, "
                "has_table_privilege(:r, :t, 'UPDATE') AS u, "
                "has_table_privilege(:r, :t, 'DELETE') AS d, "
                "has_table_privilege(:r, :t, 'TRUNCATE') AS tr, "
                "has_table_privilege(:r, :t, 'REFERENCES') AS rf, "
                "has_table_privilege(:r, :t, 'TRIGGER') AS tg"
            ),
            {"r": role, "t": f"public.{tbl}"},
        ).one()
        assert (row.s, row.i, row.u, row.d, row.tr, row.rf, row.tg) == (
            True,
            True,
            False,
            False,
            False,
            False,
            False,
        )

    all_tables = (
        sa_tx_conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))
        .scalars()
        .all()
    )
    for tbl in all_tables:
        assert (
            sa_tx_conn.execute(
                text(
                    "SELECT has_table_privilege(:r, :t, 'DELETE') OR has_table_privilege(:r, :t, 'TRUNCATE')"
                ),
                {"r": role, "t": f"public.{tbl}"},
            ).scalar_one()
            is False
        ), f"App role has DELETE/TRUNCATE on {tbl}"

    # Statement-level append-only triggers block even on empty tables and for owner role:
    _expect_pg_error(
        sa_tx_conn, "UPDATE audit_log SET actor = 'hacker'", pgcode="55000", contains="append-only"
    )
    _expect_pg_error(sa_tx_conn, "DELETE FROM cash_ledger", pgcode="55000", contains="append-only")
    _expect_pg_error(sa_tx_conn, "TRUNCATE order_events", pgcode="55000", contains="append-only")

    app_conn = psycopg.connect(pg_databases["app_psycopg_dsn"])
    try:
        app_conn.execute(
            "INSERT INTO cash_ledger (entry_id, account_id, entry_type, amount_rub, settlement_date, effective_ts, trace_id) "
            "VALUES (%s, 'APP-T1', 'CASH_DEPOSIT', 1000, %s, %s, 'trace-app-cash')",
            (str(uuid4()), date(2026, 12, 24), T0),
        )
        app_conn.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            app_conn.execute("UPDATE audit_log SET actor = 'x'")
        app_conn.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            app_conn.execute("DELETE FROM order_events")
        app_conn.rollback()
    finally:
        app_conn.close()


@pytest.mark.integration
def test_order_intent_db_trigger_blocks_unapproved_l1_wrong_signal_expired(
    sa_tx_conn: Connection,
) -> None:
    seed = _seed_base(sa_tx_conn)
    good_params = _insert_intent_params(seed)
    _insert_intent(sa_tx_conn, good_params)
    assert (
        sa_tx_conn.execute(
            text("SELECT count(*) FROM order_intents WHERE intent_id = :i"),
            {"i": good_params["iid"]},
        ).scalar_one()
        == 1
    )

    dup = _insert_intent_params(seed, key=good_params["key"])
    _expect_pg_error(sa_tx_conn, _intent_sql(), dup, pgcode="23505")

    rej_rd = uuid4()
    sa_tx_conn.execute(
        text(
            "INSERT INTO risk_decisions (decision_id, signal_id, approved, rule_codes, qty_lots, limits_sha256, "
            "state_hash, kill_switch, autonomy, decided_at, trace_id) VALUES (:d, :s, FALSE, '[\"VETO\"]'::jsonb, 0, "
            ":lsha, :sh, 'NORMAL', 'L2', :t, 'trace-rd-rejected')"
        ),
        {
            "d": rej_rd,
            "s": seed["signal_id"],
            "lsha": seed["limits_sha256"],
            "sh": _hex64(),
            "t": T0,
        },
    )
    _expect_pg_error(
        sa_tx_conn,
        _intent_sql(),
        _insert_intent_params(seed, rdid=rej_rd),
        pgcode="23514",
        contains="APPROVED",
    )

    l1_rd = uuid4()
    sa_tx_conn.execute(
        text(
            "INSERT INTO risk_decisions (decision_id, signal_id, approved, rule_codes, qty_lots, limit_price, limits_sha256, "
            "state_hash, kill_switch, autonomy, decided_at, trace_id) VALUES (:d, :s, TRUE, '[\"OK\"]'::jsonb, 5, 101, "
            ":lsha, :sh, 'NORMAL', 'L1', :t, 'trace-rd-l1')"
        ),
        {
            "d": l1_rd,
            "s": seed["signal_id"],
            "lsha": seed["limits_sha256"],
            "sh": _hex64(),
            "t": T0,
        },
    )
    _expect_pg_error(
        sa_tx_conn,
        _intent_sql(),
        _insert_intent_params(seed, rdid=l1_rd),
        pgcode="23514",
        contains="L1",
    )

    ks_rd = uuid4()
    sa_tx_conn.execute(
        text(
            "INSERT INTO risk_decisions (decision_id, signal_id, approved, rule_codes, qty_lots, limit_price, limits_sha256, "
            "state_hash, kill_switch, autonomy, decided_at, trace_id) VALUES (:d, :s, TRUE, '[\"OK\"]'::jsonb, 5, 101, "
            ":lsha, :sh, 'HALT_NEW', 'L2', :t, 'trace-rd-ks')"
        ),
        {
            "d": ks_rd,
            "s": seed["signal_id"],
            "lsha": seed["limits_sha256"],
            "sh": _hex64(),
            "t": T0,
        },
    )
    _expect_pg_error(
        sa_tx_conn,
        _intent_sql(),
        _insert_intent_params(seed, rdid=ks_rd),
        pgcode="23514",
        contains="kill_switch",
    )

    lsha2 = _hex64()
    sa_tx_conn.execute(
        text(
            "INSERT INTO risk_limits_versions (id, kind, version, sha256, limits_json, yaml_text, approved_by) "
            "VALUES (:id, 'RISK_LIMITS', :v, :s, '{}'::jsonb, 'x', 'test')"
        ),
        {"id": uuid4(), "v": secrets.randbelow(1_000_000) + 20_000_000, "s": lsha2},
    )
    _expect_pg_error(
        sa_tx_conn,
        _intent_sql(),
        _insert_intent_params(seed, lsha=lsha2),
        pgcode="23514",
        contains="limits_sha256",
    )

    other_seed = _seed_base(sa_tx_conn)
    _expect_pg_error(
        sa_tx_conn,
        _intent_sql(),
        _insert_intent_params(seed, sid=other_seed["signal_id"]),
        pgcode="23514",
        contains="signal_id",
    )

    _expect_pg_error(
        sa_tx_conn,
        _intent_sql(),
        _insert_intent_params(seed, created_at=T0 + timedelta(hours=1)),
        pgcode="23514",
        contains="stale",
    )


@pytest.mark.integration
def test_wal_and_atomic_consume_approval_with_concurrency_race(
    pg_databases: dict[str, str],
) -> None:
    engine = create_engine(pg_databases["owner_sa_url"])
    nonce = uuid4()
    order_hash = _hex64()
    user_id, chat_id = 424242, -999888
    try:
        with engine.begin() as conn:
            conn.execute(text("SET LOCAL synchronous_commit = on"))
            seed = _seed_base(conn)
            ip = _insert_intent_params(seed)
            _insert_intent(conn, ip)
            conn.execute(
                text(
                    "INSERT INTO autonomy_approvals (nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at) "
                    "VALUES (:n, :u, :c, :oh, :s, :ca, :ea)"
                ),
                {
                    "n": nonce,
                    "u": user_id,
                    "c": chat_id,
                    "oh": order_hash,
                    "s": seed["signal_id"],
                    "ca": T0,
                    "ea": T0 + timedelta(seconds=60),
                },
            )

        # WAL order_intent committed and visible from brand-new connection (RPO=0 check):
        check = psycopg.connect(pg_databases["owner_psycopg_dsn"])
        try:
            cnt = check.execute(
                "SELECT count(*) FROM order_intents WHERE idempotency_key = %s", (str(ip["key"]),)
            ).fetchone()[0]
            assert cnt == 1
        finally:
            check.close()

        def attempt(_idx: int) -> bool:
            with psycopg.connect(pg_databases["app_psycopg_dsn"]) as c:
                return consume_approval_once(
                    c,
                    nonce=nonce,
                    expected_user_id=user_id,
                    expected_chat_id=chat_id,
                    expected_order_hash=order_hash,
                    now=T0 + timedelta(seconds=30),
                )

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(attempt, range(6)))
        assert results.count(True) == 1 and results.count(False) == 5

        with engine.begin() as conn:
            sid2 = _seed_base(conn)["signal_id"]
            _expect_pg_error(
                conn,
                "INSERT INTO autonomy_approvals (nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at) "
                "VALUES (:n, 1, 1, :oh, :s, :ca, :ea)",
                {
                    "n": uuid4(),
                    "oh": _hex64(),
                    "s": sid2,
                    "ca": T0,
                    "ea": T0 + timedelta(seconds=61),
                },
                pgcode="23514",
            )
    finally:
        engine.dispose()


@pytest.mark.integration
def test_approval_attacker_wrong_hash_cannot_burn_nonce(pg_databases: dict[str, str]) -> None:
    engine = create_engine(pg_databases["owner_sa_url"])
    nonce = uuid4()
    real_hash = _hex64()
    try:
        with engine.begin() as conn:
            seed = _seed_base(conn)
            conn.execute(
                text(
                    "INSERT INTO autonomy_approvals (nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at) "
                    "VALUES (:n, 7, 8, :oh, :s, :ca, :ea)"
                ),
                {
                    "n": nonce,
                    "oh": real_hash,
                    "s": seed["signal_id"],
                    "ca": T0,
                    "ea": T0 + timedelta(seconds=60),
                },
            )
        with psycopg.connect(pg_databases["app_psycopg_dsn"]) as app_c:
            assert (
                consume_approval_once(
                    app_c,
                    nonce=nonce,
                    expected_user_id=7,
                    expected_chat_id=8,
                    expected_order_hash="0" * 64,
                    now=T0 + timedelta(seconds=10),
                )
                is False
            )
            assert (
                consume_approval_once(
                    app_c,
                    nonce=nonce,
                    expected_user_id=666,
                    expected_chat_id=8,
                    expected_order_hash=real_hash,
                    now=T0 + timedelta(seconds=10),
                )
                is False
            )
            assert (
                consume_approval_once(
                    app_c,
                    nonce=nonce,
                    expected_user_id=7,
                    expected_chat_id=8,
                    expected_order_hash=real_hash,
                    now=T0 + timedelta(seconds=10),
                )
                is True
            )
    finally:
        engine.dispose()


@pytest.mark.integration
def test_fills_dedup_position_cash_and_signal_funnel_views(sa_tx_conn: Connection) -> None:
    seed = _seed_base(sa_tx_conn)
    ip = _insert_intent_params(seed)
    _insert_intent(sa_tx_conn, ip)
    ou = uuid4()
    sa_tx_conn.execute(
        text(
            "INSERT INTO orders (order_uuid, intent_id, account_id, instrument_uid, side, status, qty_lots, limit_price, trace_id) "
            "VALUES (:o, :i, 'ACC-1', :iu, 'BUY', 'SENT', 20, 100.5, 'trace-ord-123456')"
        ),
        {"o": ou, "i": ip["iid"], "iu": seed["instrument_uid"]},
    )

    f1, f2 = uuid4(), uuid4()
    for fid, tid, lots, price in ((f1, "TRD-A", 10, "100.0"), (f2, "TRD-B", 10, "110.0")):
        sa_tx_conn.execute(
            text(
                "INSERT INTO fills (fill_id, account_id, trade_id, order_uuid, instrument_uid, side, qty_lots, price, "
                "commission_rub, trade_ts, settlement_date, recv_ts, trace_id) VALUES (:f, 'ACC-1', :t, :o, :iu, 'BUY', "
                ":q, :p, 1.0, :ts, '2026-12-25', :ts, 'trace-fill-123456')"
            ),
            {
                "f": fid,
                "t": tid,
                "o": ou,
                "iu": seed["instrument_uid"],
                "q": lots,
                "p": price,
                "ts": T0 + timedelta(minutes=1),
            },
        )
    assert (
        sa_tx_conn.execute(
            text("SELECT filled_qty_lots FROM orders WHERE order_uuid=:o"), {"o": ou}
        ).scalar_one()
        == 20
    )

    _expect_pg_error(
        sa_tx_conn,
        "INSERT INTO fills (fill_id, account_id, trade_id, order_uuid, instrument_uid, side, qty_lots, price, trade_ts, settlement_date, recv_ts, trace_id) "
        "VALUES (:f, 'ACC-1', 'TRD-A', :o, :iu, 'BUY', 1, 100, :ts, '2026-12-25', :ts, 'tr')",
        {"f": uuid4(), "o": ou, "iu": seed["instrument_uid"], "ts": T0},
        pgcode="23505",
    )
    _expect_pg_error(
        sa_tx_conn,
        "INSERT INTO fills (fill_id, account_id, trade_id, order_uuid, instrument_uid, side, qty_lots, price, trade_ts, settlement_date, recv_ts, trace_id) "
        "VALUES (:f, 'ACC-1', 'TRD-C', :o, :iu, 'BUY', 1, 100, :ts, '2026-12-25', :ts, 'tr')",
        {"f": uuid4(), "o": ou, "iu": seed["instrument_uid"], "ts": T0},
        pgcode="23514",
    )

    sa_tx_conn.execute(
        text(
            "INSERT INTO position_ledger (entry_id, account_id, instrument_uid, fill_id, qty_lots_delta, trade_ts, settlement_date, entry_type, trace_id) "
            "VALUES (:e, 'ACC-1', :iu, :f, 10, :ts, '2026-12-25', 'TRADE', 'tr-pos')"
        ),
        {"e": uuid4(), "iu": seed["instrument_uid"], "f": f1, "ts": T0},
    )
    _expect_pg_error(
        sa_tx_conn,
        "INSERT INTO position_ledger (entry_id, account_id, instrument_uid, fill_id, qty_lots_delta, trade_ts, settlement_date, entry_type, trace_id) "
        "VALUES (:e, 'ACC-1', :iu, :f, 10, :ts, '2026-12-25', 'TRADE', 'tr-pos2')",
        {"e": uuid4(), "iu": seed["instrument_uid"], "f": f1, "ts": T0},
        pgcode="23505",
    )

    sa_tx_conn.execute(
        text(
            "INSERT INTO cash_ledger (entry_id, account_id, entry_type, amount_rub, settlement_date, effective_ts, trace_id) "
            "VALUES (:e, 'ACC-1', 'CASH_DEPOSIT', 10000, '2026-12-24', :ts, 'tr-cash')"
        ),
        {"e": uuid4(), "ts": T0},
    )
    sa_tx_conn.execute(
        text(
            "INSERT INTO cash_ledger (entry_id, account_id, entry_type, amount_rub, settlement_date, effective_ts, ref_fill_id, trace_id) "
            "VALUES (:e, 'ACC-1', 'COMMISSION', -2.00, '2026-12-25', :ts, :f, 'tr-comm')"
        ),
        {"e": uuid4(), "ts": T0, "f": f1},
    )
    assert sa_tx_conn.execute(
        text("SELECT total_cash_rub FROM v_cash_ledger_totals WHERE account_id='ACC-1'")
    ).scalar_one() == Decimal("9998")

    sa_tx_conn.execute(
        text(
            "INSERT INTO cash_reservations (reservation_id, account_id, order_uuid, amount_rub) VALUES (:r, 'ACC-1', :o, 2000)"
        ),
        {"r": uuid4(), "o": ou},
    )
    _expect_pg_error(
        sa_tx_conn,
        "INSERT INTO cash_reservations (reservation_id, account_id, order_uuid, amount_rub) VALUES (:r, 'ACC-1', :o, 3000)",
        {"r": uuid4(), "o": ou},
        pgcode="23505",
    )

    funnel = sa_tx_conn.execute(
        text(
            "SELECT fills_count, fills_lots_sum, vwap_fill_price, total_commission_rub FROM v_signal_execution_funnel WHERE signal_id=:s AND order_uuid=:o"
        ),
        {"s": seed["signal_id"], "o": ou},
    ).one()
    assert (
        funnel.fills_count,
        funnel.fills_lots_sum,
        funnel.vwap_fill_price,
        funnel.total_commission_rub,
    ) == (
        2,
        20,
        Decimal("105"),
        Decimal("2.0"),
    )

    sa_tx_conn.execute(
        text(
            "INSERT INTO signal_outcomes (outcome_id, signal_id, was_executed, horizon_end_ts, entry_vwap, exit_vwap, realized_pnl_rub, costs_rub, computed_at, trace_id) "
            "VALUES (:o, :s, TRUE, :h, 105, 112, 138.0, 2.0, :c, 'tr-outcome')"
        ),
        {
            "o": uuid4(),
            "s": seed["signal_id"],
            "h": T0 + timedelta(days=3),
            "c": T0 + timedelta(days=3),
        },
    )
    pnl_row = sa_tx_conn.execute(
        text("SELECT realized_pnl_rub, costs_rub FROM v_signal_pnl_report WHERE signal_id=:s"),
        {"s": seed["signal_id"]},
    ).one()
    assert (pnl_row.realized_pnl_rub, pnl_row.costs_rub) == (Decimal("138"), Decimal("2.0"))


@pytest.mark.integration
def test_temporal_exclusion_and_bars_stale_and_raw_immutable(sa_tx_conn: Connection) -> None:
    seed = _seed_base(sa_tx_conn)
    iu = seed["instrument_uid"]
    sa_tx_conn.execute(
        text(
            "INSERT INTO instrument_params_history (instrument_uid, valid_from, valid_to, lot_size, min_price_increment, source, available_ts) "
            "VALUES (:iu, :vf, :vt, 10, 0.01, 'TEST', :vf)"
        ),
        {"iu": iu, "vf": T0, "vt": T0 + timedelta(days=10)},
    )
    _expect_pg_error(
        sa_tx_conn,
        "INSERT INTO instrument_params_history (instrument_uid, valid_from, valid_to, lot_size, min_price_increment, source, available_ts) "
        "VALUES (:iu, :vf, :vt, 10, 0.01, 'TEST', :vf)",
        {"iu": iu, "vf": T0 + timedelta(days=5), "vt": T0 + timedelta(days=20)},
        pgcode="23P01",
    )
    sa_tx_conn.execute(
        text(
            "INSERT INTO instrument_params_history (instrument_uid, valid_from, valid_to, lot_size, min_price_increment, source, available_ts) "
            "VALUES (:iu, :vf, :vt, 10, 0.01, 'TEST', :vf)"
        ),
        {"iu": iu, "vf": T0 + timedelta(days=10), "vt": T0 + timedelta(days=20)},
    )

    # Index constituents non-overlap exclusion:
    sa_tx_conn.execute(
        text(
            "INSERT INTO index_constituents_history (index_code, instrument_uid, ticker, effective_from, effective_to, source, available_ts) "
            "VALUES ('IMOEX', :iu, :tk, '2020-01-01', '2021-01-01', 'ISS', :t)"
        ),
        {"iu": iu, "tk": seed["ticker"], "t": T0},
    )
    _expect_pg_error(
        sa_tx_conn,
        "INSERT INTO index_constituents_history (index_code, instrument_uid, ticker, effective_from, effective_to, source, available_ts) "
        "VALUES ('IMOEX', :iu, :tk, '2020-06-01', '2021-06-01', 'ISS', :t)",
        {"iu": iu, "tk": seed["ticker"], "t": T0},
        pgcode="23P01",
    )

    sa_tx_conn.execute(
        text(
            "INSERT INTO bars (instrument_uid, timeframe, start_ts, end_ts, open, high, low, close, volume_lots, is_stale, source, available_ts) "
            "VALUES (:iu, '5m', :s, :e, 100, 101, 99, 100, 0, TRUE, 'TEST', :e)"
        ),
        {"iu": iu, "s": T0, "e": T0 + timedelta(minutes=5)},
    )
    _expect_pg_error(
        sa_tx_conn,
        "INSERT INTO bars (instrument_uid, timeframe, start_ts, end_ts, open, high, low, close, volume_lots, is_stale, source, available_ts) "
        "VALUES (:iu, '5m', :s, :e, 100, 101, 99, 100, 0, FALSE, 'TEST2', :e)",
        {"iu": iu, "s": T0 + timedelta(minutes=5), "e": T0 + timedelta(minutes=10)},
        pgcode="23514",
    )
    _expect_pg_error(sa_tx_conn, "UPDATE bars SET close = 999", pgcode="55000")


@pytest.mark.integration
def test_point_in_time_sql_filter_available_ts_and_ingested_ts(sa_tx_conn: Connection) -> None:
    t_before = datetime(2026, 10, 1, 10, 0, tzinfo=UTC)
    t_after = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
    for avail in (
        datetime(2026, 10, 28, 8, 0, tzinfo=UTC),
        datetime(2026, 9, 30, 18, 0, tzinfo=UTC),
    ):
        sa_tx_conn.execute(
            text(
                "INSERT INTO macro_observations (series_code, observation_date, available_ts, value, source) "
                "VALUES ('CPI_MOM', '2026-09-30', :a, 0.5, :src)"
            ),
            {"a": avail, "src": f"CBR_{avail.day}"},
        )
    sa_tx_conn.execute(
        text(
            "INSERT INTO documents (document_id, source, source_url, content_text, content_hash, published_ts, ingested_ts, available_ts) "
            "VALUES (:d, 'issuer-ir-pit-test', 'https://example.com/report.pdf', 'IFRS report text', :h, :p, :i, :i)"
        ),
        {
            "d": uuid4(),
            "h": _hex64(),
            "p": datetime(2026, 10, 28, 7, 0, tzinfo=UTC),
            "i": datetime(2026, 10, 28, 7, 5, tzinfo=UTC),
        },
    )
    assert (
        sa_tx_conn.execute(
            text(
                "SELECT count(*) FROM macro_observations WHERE series_code='CPI_MOM' AND observation_date='2026-09-30' AND available_ts <= :t"
            ),
            {"t": t_before},
        ).scalar_one()
        == 1
    )
    assert (
        sa_tx_conn.execute(
            text(
                "SELECT count(*) FROM macro_observations WHERE series_code='CPI_MOM' AND observation_date='2026-09-30' AND available_ts <= :t"
            ),
            {"t": t_after},
        ).scalar_one()
        == 2
    )
    assert (
        sa_tx_conn.execute(
            text(
                "SELECT count(*) FROM documents WHERE ingested_ts <= :t AND source = 'issuer-ir-pit-test'"
            ),
            {"t": t_before},
        ).scalar_one()
        == 0
    )
    assert (
        sa_tx_conn.execute(
            text(
                "SELECT count(*) FROM documents WHERE ingested_ts <= :t AND source = 'issuer-ir-pit-test'"
            ),
            {"t": t_after},
        ).scalar_one()
        == 1
    )


@pytest.mark.integration
def test_lockbox_and_experiment_trials_n_trials_integrity(
    sa_tx_conn: Connection, pg_databases: dict[str, str]
) -> None:
    for sd, ed in ((date(2026, 1, 1), date(2026, 3, 1)), (date(2026, 1, 1), date(2027, 2, 1))):
        _expect_pg_error(
            sa_tx_conn,
            "INSERT INTO lockbox_windows (experiment_family, start_date, end_date, frozen_by, frozen_at) VALUES (:f, :s, :e, 'human', :t)",
            {"f": f"lb-fam-{uuid4().hex[:8]}", "s": sd, "e": ed, "t": T0},
            pgcode="23514",
        )

    fam = f"momentum-family-{uuid4().hex[:8]}"
    sa_tx_conn.execute(
        text(
            "INSERT INTO lockbox_windows (experiment_family, start_date, end_date, frozen_by, frozen_at) "
            "VALUES (:f, '2026-01-01', '2026-09-30', 'human:risk', :t)"
        ),
        {"f": fam, "t": T0 - timedelta(days=200)},
    )

    def insert_trial(is_lb: bool, split: str, status: str, family: str = fam) -> None:
        sa_tx_conn.execute(
            text(
                "INSERT INTO experiment_trials (trial_id, experiment_family, strategy_id, code_version, params, params_sha256, "
                "dataset_hash, split, is_lockbox, status, created_by, started_at) VALUES (:id, :f, 's1', 'abcdef1', "
                "'{\"x\": 1}'::jsonb, :ps, :ds, :sp, :lb, :st, 'CI', :t)"
            ),
            {
                "id": uuid4(),
                "f": family,
                "ps": _hex64(),
                "ds": _hex64(),
                "sp": split,
                "lb": is_lb,
                "st": status,
                "t": T0,
            },
        )

    _expect_pg_error(
        sa_tx_conn,
        "INSERT INTO experiment_trials (trial_id, experiment_family, strategy_id, code_version, params, params_sha256, dataset_hash, split, is_lockbox, status, created_by, started_at) "
        "VALUES (:id, :f, 's1', 'abcdef1', '{}'::jsonb, :ps, :ds, 'LOCKBOX', TRUE, 'COMPLETED', 'CI', :t)",
        {"id": uuid4(), "f": fam, "ps": _hex64(), "ds": _hex64(), "t": T0},
        pgcode="23514",
        contains="before single lockbox opening",
    )

    insert_trial(False, "IS", "COMPLETED")
    insert_trial(False, "IS", "FAILED")
    insert_trial(False, "OOS", "FAILED")
    insert_trial(False, "OOS", "CANCELLED")

    # Direct call of production fetch_n_trials on a psycopg Connection (sees own uncommitted inserts):
    pconn = psycopg.connect(pg_databases["owner_psycopg_dsn"])
    try:
        pg_fam = fam + "-pg"
        for st in ("COMPLETED", "FAILED", "CANCELLED", "COMPLETED", "FAILED"):
            pconn.execute(
                "INSERT INTO experiment_trials (trial_id, experiment_family, strategy_id, code_version, params, params_sha256, dataset_hash, split, is_lockbox, status, created_by, started_at) "
                "VALUES (%s, %s, 's1', 'abcdef1', '{}'::jsonb, %s, %s, 'IS', FALSE, %s, 'CI', %s)",
                (str(uuid4()), pg_fam, _hex64(), _hex64(), st, T0),
            )
        assert fetch_n_trials(pconn, pg_fam) == 5  # 3 of 5 are not COMPLETED -> all counted!
        with pytest.raises(TypeError):
            fetch_n_trials(pconn, pg_fam, 0)  # type: ignore[call-arg]
        with pytest.raises(ValueError):
            fetch_n_trials(pconn, "  ")
    finally:
        pconn.rollback()
        pconn.close()

    tid = sa_tx_conn.execute(
        text("SELECT trial_id FROM experiment_trials WHERE experiment_family=:f LIMIT 1"),
        {"f": fam},
    ).scalar_one()
    _expect_pg_error(
        sa_tx_conn,
        "UPDATE experiment_trials SET params = '{\"x\": 999}'::jsonb WHERE trial_id=:t",
        {"t": tid},
        pgcode="55000",
    )
    sa_tx_conn.execute(
        text(
            "UPDATE experiment_trials SET status = 'COMPLETED', metrics = '{\"sharpe\": 1.2}'::jsonb, finished_at = :t WHERE trial_id = :id"
        ),
        {"t": T0 + timedelta(hours=1), "id": tid},
    )

    sa_tx_conn.execute(
        text(
            "INSERT INTO lockbox_openings (opening_id, experiment_family, opened_at, opened_by, dataset_hash, trace_id) VALUES (:id, :f, :t, 'human', :ds, 'tr-lb')"
        ),
        {"id": uuid4(), "f": fam, "t": T0 + timedelta(days=1), "ds": _hex64()},
    )
    assert (
        sa_tx_conn.execute(
            text("SELECT opened_at IS NOT NULL FROM lockbox_windows WHERE experiment_family=:f"),
            {"f": fam},
        ).scalar_one()
        is True
    )
    _expect_pg_error(
        sa_tx_conn,
        "INSERT INTO lockbox_openings (opening_id, experiment_family, opened_at, opened_by, dataset_hash, trace_id) VALUES (:id, :f, :t, 'human', :ds, 'tr-lb2')",
        {"id": uuid4(), "f": fam, "t": T0 + timedelta(days=2), "ds": _hex64()},
        pgcode="23505",
    )
    _expect_pg_error(
        sa_tx_conn, "UPDATE lockbox_windows SET start_date='2025-01-01'", pgcode="55000"
    )
    _expect_pg_error(sa_tx_conn, "UPDATE lockbox_windows SET opened_at=NULL", pgcode="55000")
    insert_trial(True, "LOCKBOX", "COMPLETED")


@pytest.mark.integration
def test_kill_switch_persisted_across_restart_and_audit_chain_hash_fork_protection(
    pg_databases: dict[str, str],
) -> None:
    conn1 = psycopg.connect(pg_databases["owner_psycopg_dsn"])
    try:
        conn1.execute(
            "UPDATE kill_switch_state SET mode='CANCEL_ONLY', trigger_class='LOSS_OR_DD', trigger_code='RISK_DD_KILL', state_version=state_version+1 WHERE id=1"
        )
        conn1.commit()
        with pytest.raises(psycopg.errors.CheckViolation):
            conn1.execute(
                "UPDATE kill_switch_state SET mode='NORMAL', trigger_class='LOSS_OR_DD' WHERE id=1"
            )
        conn1.rollback()

        eh1 = compute_entry_hash(
            prev_hash=GENESIS_PREV_HASH,
            occurred_at_iso=T0.isoformat(),
            event_type="BOOT",
            actor="sys",
            trace_id="t-audit-1",
            payload={"ok": True},
        )
        conn1.execute(
            "INSERT INTO audit_log (event_id, occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash) "
            "VALUES (%s, %s, 'sys', 'BOOT', 't-audit-1', '{\"ok\": true}'::jsonb, %s, %s)",
            (str(uuid4()), T0, GENESIS_PREV_HASH, eh1),
        )
        conn1.commit()
    finally:
        conn1.close()

    conn2 = psycopg.connect(pg_databases["owner_psycopg_dsn"], row_factory=dict_row)
    try:
        row = conn2.execute(
            "SELECT mode, trigger_class FROM kill_switch_state WHERE id=1"
        ).fetchone()
        assert row is not None and row["mode"] == "CANCEL_ONLY"
        conn2.execute(
            "UPDATE kill_switch_state SET mode='NORMAL', trigger_class='NONE', trigger_code='TEST_CLEANUP', acknowledged_by='test-human' WHERE id=1"
        )
        conn2.commit()

        rows = conn2.execute(
            "SELECT prev_hash, entry_hash, occurred_at, event_type, actor, trace_id, payload FROM audit_log WHERE trace_id='t-audit-1' ORDER BY audit_seq"
        ).fetchall()
        mapped = [
            {
                "prev_hash": r["prev_hash"],
                "entry_hash": r["entry_hash"],
                "occurred_at_iso": r["occurred_at"].isoformat(),
                "event_type": r["event_type"],
                "actor": r["actor"],
                "trace_id": r["trace_id"],
                "payload": r["payload"],
            }
            for r in rows
        ]
        verify_audit_chain(mapped)
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn2.execute(
                "INSERT INTO audit_log (event_id, occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash) VALUES (%s, %s, 'evil', 'FORK', 't-audit-2', '{}'::jsonb, %s, %s)",
                (str(uuid4()), T0, GENESIS_PREV_HASH, _hex64()),
            )
        conn2.rollback()
    finally:
        conn2.close()


@pytest.mark.integration
def test_reconcile_incident_rules(sa_tx_conn: Connection) -> None:
    _expect_pg_error(
        sa_tx_conn,
        "INSERT INTO reconcile_incidents (incident_id, account_id, kind, severity, expected, observed, status, detected_at, trace_id) "
        "VALUES (:i, 'ACC-R', 'CASH_MISMATCH', 'CRITICAL', '{}'::jsonb, '{}'::jsonb, 'RESOLVED', :t, 'tr-rec')",
        {"i": uuid4(), "t": T0},
        pgcode="23514",
    )
    inc_id = uuid4()
    sa_tx_conn.execute(
        text(
            "INSERT INTO reconcile_incidents (incident_id, account_id, kind, severity, expected, observed, status, detected_at, trace_id) "
            "VALUES (:i, 'ACC-R', 'EXTERNAL_TRADE', 'CRITICAL', '{}'::jsonb, '{\"delta\": 5}'::jsonb, 'OPEN', :t, 'tr-rec-ok')"
        ),
        {"i": inc_id, "t": T0},
    )
    seed = _seed_base(sa_tx_conn)
    _expect_pg_error(
        sa_tx_conn,
        "INSERT INTO position_ledger (entry_id, account_id, instrument_uid, qty_lots_delta, trade_ts, settlement_date, entry_type, trace_id) "
        "VALUES (:e, 'ACC-R', :iu, 5, :t, '2026-12-24', 'INCIDENT_RESOLUTION', 'tr')",
        {"e": uuid4(), "iu": seed["instrument_uid"], "t": T0},
        pgcode="23514",
    )
    sa_tx_conn.execute(
        text(
            "INSERT INTO position_ledger (entry_id, account_id, instrument_uid, qty_lots_delta, trade_ts, settlement_date, entry_type, incident_id, trace_id) "
            "VALUES (:e, 'ACC-R', :iu, 5, :t, '2026-12-24', 'INCIDENT_RESOLUTION', :inc, 'tr')"
        ),
        {"e": uuid4(), "iu": seed["instrument_uid"], "t": T0, "inc": inc_id},
    )


@pytest.mark.integration
def test_alembic_upgrade_downgrade_on_brand_new_empty_db(
    monkeypatch: pytest.MonkeyPatch, admin_db_params: dict[str, object]
) -> None:
    test_db = f"moex_empty_rt_{uuid4().hex[:8]}"
    admin_base = (
        f"host={admin_db_params['host']} port={admin_db_params['port']} "
        f"user={admin_db_params['user']} password={admin_db_params['password']}"
    )
    with psycopg.connect(f"{admin_base} dbname=postgres", autocommit=True) as admin:
        admin.execute(pgsql.SQL("CREATE DATABASE {}").format(pgsql.Identifier(test_db)))

    monkeypatch.setenv(
        "DATABASE_URL",
        f"postgresql+psycopg://{admin_db_params['user']}:{admin_db_params['password']}@{admin_db_params['host']}:{admin_db_params['port']}/{test_db}",
    )
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    try:
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")
        with psycopg.connect(f"{admin_base} dbname={test_db}") as c:
            n = c.execute(
                "SELECT count(*) FROM pg_tables WHERE schemaname='public' AND tablename <> 'alembic_version'"
            ).fetchone()
            assert n is not None and n[0] == 33
            v = c.execute("SELECT version_num FROM alembic_version").fetchone()
            assert v is not None and v[0] == "0001_phase0_schema"
        command.downgrade(cfg, "base")
        with psycopg.connect(f"{admin_base} dbname={test_db}") as c:
            n0 = c.execute(
                "SELECT count(*) FROM pg_tables WHERE schemaname='public' AND tablename <> 'alembic_version'"
            ).fetchone()[0]
            assert n0 == 0
            v_left = c.execute("SELECT count(*) FROM alembic_version").fetchone()[0]
            assert v_left == 0
    finally:
        with psycopg.connect(f"{admin_base} dbname=postgres", autocommit=True) as admin:
            admin.execute(
                pgsql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    pgsql.Identifier(test_db)
                )
            )


@pytest.mark.integration
def test_llm_budget_ledger_monthly_sum_and_append_only(sa_tx_conn: Connection) -> None:
    month_start = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    month_end = datetime(2027, 1, 1, 0, 0, tzinfo=UTC)
    sa_tx_conn.execute(
        text(
            "INSERT INTO llm_usage_ledger (usage_id, trace_id, provider, model, model_version, knowledge_cutoff, "
            "prompt_tokens, completion_tokens, cost_rub, is_backtest, called_at) VALUES "
            "(:u1, 'tr-llm-1', 'test', 'm1', 'v1', '2026-01-01', 100, 50, 12.50, FALSE, :t1), "
            "(:u2, 'tr-llm-2', 'test', 'm1', 'v1', NULL, 100, 50, 40.00, FALSE, :t2), "
            "(:u3, 'tr-llm-3', 'test', 'm1', 'v1', '2026-01-01', 100, 50, 999.00, TRUE, :t3)"
        ),
        {
            "u1": uuid4(),
            "u2": uuid4(),
            "u3": uuid4(),
            "t1": datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
            "t2": datetime(2026, 12, 11, 10, 0, tzinfo=UTC),
            "t3": datetime(2026, 12, 11, 11, 0, tzinfo=UTC),
        },
    )
    spent_live = sa_tx_conn.execute(
        text(
            "SELECT COALESCE(SUM(cost_rub), 0) FROM llm_usage_ledger "
            "WHERE is_backtest = FALSE AND called_at >= :s AND called_at < :e AND called_at <= :t"
        ),
        {"s": month_start, "e": month_end, "t": datetime(2026, 12, 11, 0, 0, tzinfo=UTC)},
    ).scalar_one()
    assert spent_live == Decimal("12.50")
    assert spent_live < Decimal("3000")
    _expect_pg_error(sa_tx_conn, "UPDATE llm_usage_ledger SET cost_rub = 0", pgcode="55000")
