from __future__ import annotations

import asyncio
import json
import os
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql as pgsql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from tests.backtest.test_engine import sample_events, settlement_for

from moex_agent.analytics.outcomes import PostgresOutcomeStore
from moex_agent.analytics.service import PostgresAnalyticsService
from moex_agent.backtest.engine import SimulationInstrument, StrategyBacktestEngine
from moex_agent.core.audit import verify_audit_chain
from moex_agent.core.enums import AutonomyLevel
from moex_agent.core.messages import BarEvent
from moex_agent.execution.paper_session import (
    PaperSessionInstrument,
    PostgresPaperSession,
)
from moex_agent.risk.approvals import compute_order_approval_hash
from moex_agent.risk.limits import default_risk_limits

pytestmark = pytest.mark.integration


@pytest.fixture()
def pg_databases(admin_db_params: dict[str, Any]) -> Iterator[dict[str, str]]:
    """Fresh migrated DB and restricted app role per test."""
    root = Path(__file__).resolve().parents[2]

    def dsn(dbname: str, user: str, password: str) -> str:
        return (
            f"host={admin_db_params['host']} port={admin_db_params['port']} "
            f"user={user} password={password} dbname={dbname} connect_timeout=5"
        )

    suffix = uuid4().hex[:10]
    test_db = f"moex_psess_{suffix}"
    app_role = f"moex_psapp_{suffix}"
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


def _session_specs(lot_size: int = 10) -> dict[str, PaperSessionInstrument]:
    from moex_agent.core.determinism import deterministic_uuid  # noqa: F401
    from moex_agent.execution.matching import MatchingInstrumentContext
    from moex_agent.risk.kernel import InstrumentRiskSpec

    uid = "uid-1"
    risk = InstrumentRiskSpec(
        instrument_uid=uid,
        sector="banks",
        lot_size=lot_size,
        tick=Decimal("0.01"),
        limit_up=Decimal("2000"),
        limit_down=Decimal("1"),
    )
    matching = MatchingInstrumentContext(
        instrument_uid=uid,
        lot_size=lot_size,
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


def _backtest_engine_for(account_id: str, lot_size: int = 10) -> StrategyBacktestEngine:
    s = _session_specs(lot_size)["uid-1"]
    sim = SimulationInstrument(
        risk=s.risk,
        matching=s.matching,
        ticker=s.ticker,
        class_code=s.class_code,
        session_volume_lots=s.session_volume_lots,
    )
    eng = StrategyBacktestEngine(
        instruments={"uid-1": sim},
        limits=default_risk_limits(),
        initial_cash_rub=Decimal("1000000"),
        initial_settlement_date=settlement_for(datetime(2025, 1, 6, 7, 0, tzinfo=UTC)),
        start_time=datetime(2025, 1, 6, 7, 0, tzinfo=UTC),
        code_version="0123456789abcdef",
        settlement_date_for=settlement_for,
        autonomy=AutonomyLevel.L2,
        allow_simulated_l2_approvals=True,
    )
    eng.ledger.account_id = account_id
    return eng


def _new_session(
    engine: Engine,
    account_id: str,
    *,
    autonomy: AutonomyLevel = AutonomyLevel.L2,
    allow_simulated_l2: bool = True,
    nonce_provider: Any = None,
    compute_outcomes: bool = True,
) -> PostgresPaperSession:
    return PostgresPaperSession(
        engine=engine,
        account_id=account_id,
        instruments=_session_specs(lot_size=10),
        limits=default_risk_limits(),
        initial_cash_rub=Decimal("1000000"),
        start_time=datetime(2025, 1, 6, 7, 0, tzinfo=UTC),
        initial_settlement_date=settlement_for(datetime(2025, 1, 6, 7, 0, tzinfo=UTC)),
        settlement_date_for=settlement_for,
        code_version="0123456789abcdef",
        autonomy=autonomy,
        allow_simulated_l2_approvals=allow_simulated_l2,
        nonce_provider=nonce_provider,
        compute_outcomes=compute_outcomes,
    )


def _counts(engine: Engine, account_id: str) -> tuple[int, int, int, int]:
    with engine.connect() as conn:
        oi = int(
            conn.execute(
                text("SELECT count(*) FROM order_intents WHERE account_id = :a"),
                {"a": account_id},
            ).scalar_one()
        )
        o = int(
            conn.execute(
                text("SELECT count(*) FROM orders WHERE account_id = :a"),
                {"a": account_id},
            ).scalar_one()
        )
        f = int(
            conn.execute(
                text("SELECT count(*) FROM fills WHERE account_id = :a"),
                {"a": account_id},
            ).scalar_one()
        )
        d = int(conn.execute(text("SELECT count(*) FROM risk_decisions")).scalar_one())
    return oi, o, f, d


def test_session_matches_backtest_persists_outcomes_and_reconciles_ui(pg_databases) -> None:
    engine = create_engine(pg_databases["app_sa_url"])
    account_id = "ACC-PG-SESS-1"
    events = sample_events()
    try:
        bt = _backtest_engine_for(account_id, lot_size=10).run(events)
        assert bt.fills and bt.closed_trades

        session = _new_session(engine, account_id, allow_simulated_l2=True)
        res = asyncio.run(session.run(events))

        assert res.decisions == bt.decisions
        assert res.decisions_sha256() == bt.decisions_sha256()
        assert res.intents == bt.intents
        assert res.intents_sha256() == bt.intents_sha256()
        assert res.fills == bt.fills
        assert res.closed_trades == bt.closed_trades
        assert res.nav_points == bt.nav_points
        assert res.db_position_reconciles is True and res.db_cash_reconciles is True
        assert res.outcome_computed_count > 0

        oi_n, o_n, f_n, d_n = _counts(engine, account_id)
        assert oi_n == o_n == len(res.intents)
        assert f_n == len(res.fills)
        assert d_n == len(res.decisions)

        with engine.connect() as conn:
            s_count = int(conn.execute(text("SELECT count(*) FROM signals")).scalar_one())
            assert s_count == len({d.signal_id for d in res.decisions})
            oc_rows = conn.execute(
                text(
                    "SELECT s.direction, so.was_executed, so.realized_pnl_rub, so.costs_rub,"
                    " so.entry_vwap, so.exit_vwap, so.hypothetical_return_bps, so.mfe_bps, so.mae_bps"
                    " FROM signal_outcomes so JOIN signals s ON s.signal_id = so.signal_id"
                )
            ).fetchall()
        assert len(oc_rows) == res.outcome_computed_count
        for row in oc_rows:
            direction, was_exec, pnl, costs, evwap, xwap, hyp, mfe, mae = row
            if not was_exec:
                assert Decimal(str(pnl)) == Decimal("0") and Decimal(str(costs)) == Decimal("0")
                assert evwap is None and xwap is None
                assert (hyp is not None) == (direction != "FLAT")
            else:
                assert hyp is None
            assert (mfe is not None and mae is not None) == (direction != "FLAT")

        # Append-only DB protection on signal_outcomes (even table owner cannot mutate/delete).
        with psycopg.connect(pg_databases["owner_psycopg_dsn"]) as oconn:
            for stmt in (
                "UPDATE signal_outcomes SET realized_pnl_rub = 1 WHERE FALSE OR TRUE",
                "DELETE FROM signal_outcomes",
            ):
                with pytest.raises(psycopg.Error) as exc_info:
                    with oconn.cursor() as cur:
                        cur.execute(stmt)
                    oconn.commit()
                assert exc_info.value.sqlstate == "55000"
                oconn.rollback()

            rows = oconn.execute(
                "SELECT occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash"
                " FROM audit_log ORDER BY audit_seq"
            ).fetchall()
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
        assert len(rows) > 0

        # Read-only HTTP endpoints used by /dashboard work directly on pipeline output.
        from fastapi.testclient import TestClient
        from pydantic import SecretStr

        from moex_agent.api.main import create_app
        from moex_agent.core.config import Settings

        api_token = "paper-session-it-token-abcdef123456789"
        cfg = Settings(
            _env_file=None,
            database_url=SecretStr(pg_databases["app_sa_url"]),
            api_token=SecretStr(api_token),
        )
        with TestClient(create_app(cfg)) as client:
            headers = {"X-API-Key": api_token}
            rt = client.get(
                f"/internal/v1/analytics/trades?account_id={account_id}", headers=headers
            )
            assert rt.status_code == 200, rt.text
            trades = rt.json()
            assert trades["summary"]["closed_count"] == len(bt.closed_trades)
            assert trades["summary"]["closed_count"] >= 1
            for item in trades["items"]:
                rd = client.get(
                    f"/internal/v1/analytics/trades/{item['cycle_id']}?account_id={account_id}",
                    headers=headers,
                )
                assert rd.status_code == 200, rd.text
                assert rd.json()["reconciliation"]["reconciles"] is True
            rs = client.get("/internal/v1/analytics/signals?limit=500", headers=headers)
            assert rs.status_code == 200, rs.text
            sigs = rs.json()
            with_outcome = [x for x in sigs["items"] if x["outcome_available"]]
            assert len(with_outcome) == res.outcome_computed_count
            for it in with_outcome:
                if it["was_executed"] is False:
                    assert Decimal(it["outcome_realized_pnl_rub"]) == Decimal("0")
                    rc = client.get(
                        f"/internal/v1/analytics/signals/{it['signal_id']}", headers=headers
                    )
                    assert rc.status_code == 200
                    assert Decimal(rc.json()["outcome"]["realized_pnl_rub"]) == Decimal("0")
            rctx = client.get("/internal/v1/analytics/context", headers=headers)
            assert rctx.status_code == 200 and rctx.json()["kill_switch"]["mode"] == "NORMAL"

        # Overlapping rerun on non-empty account is refused BEFORE any writes (fail-closed).
        from moex_agent.execution.paper_session import PaperSessionError

        with pytest.raises(PaperSessionError) as overlap_err:
            asyncio.run(_new_session(engine, account_id, allow_simulated_l2=True).run(events))
        assert overlap_err.value.code == "ACCOUNT_NOT_EMPTY"
        assert _counts(engine, account_id) == (oi_n, o_n, f_n, d_n)

        store = PostgresOutcomeStore(engine)
        again = asyncio.run(store.compute_due_outcomes(as_of=datetime.now(UTC), timeframe="1d"))
        assert again.computed_count == 0
    finally:
        engine.dispose()


def test_l2_without_human_approval_saves_signals_and_computes_counterfactual(pg_databases) -> None:
    engine = create_engine(pg_databases["app_sa_url"])
    account_id = "ACC-NO-L2"
    try:
        session = _new_session(
            engine, account_id, autonomy=AutonomyLevel.L2, allow_simulated_l2=False
        )
        res = asyncio.run(session.run(sample_events()))
        assert res.intents == () and res.fills == ()
        assert res.l2_awaiting_human_approvals > 0

        oi_n, o_n, f_n, _ = _counts(engine, account_id)
        assert (oi_n, o_n, f_n) == (0, 0, 0)
        assert res.outcome_computed_count > 0

        with engine.connect() as conn:
            s_cnt = int(conn.execute(text("SELECT count(*) FROM signals")).scalar_one())
            assert s_cnt >= len(res.decisions) - 0
            non_exec = conn.execute(
                text(
                    "SELECT count(*) FROM signal_outcomes WHERE was_executed = FALSE"
                    " AND realized_pnl_rub = 0 AND hypothetical_return_bps IS NOT NULL"
                )
            ).scalar_one()
            assert int(non_exec) > 0

        async def check() -> None:
            svc = PostgresAnalyticsService(engine)
            page = await svc.list_signals()
            stages = {
                x["funnel_stage"]
                for x in page["items"]
                if x["funnel_stage"] == "APPROVED_NO_INTENT"
            }
            assert stages == {"APPROVED_NO_INTENT"}

        asyncio.run(check())
    finally:
        engine.dispose()


def test_l1_persists_signals_only_with_l1_rule_and_zero_orders(pg_databases) -> None:
    engine = create_engine(pg_databases["app_sa_url"])
    account_id = "ACC-L1-ONLY"
    try:
        session = _new_session(
            engine, account_id, autonomy=AutonomyLevel.L1, allow_simulated_l2=False
        )
        res = asyncio.run(session.run(sample_events()))
        assert res.decisions and all(not d.approved for d in res.decisions)
        assert all("L1_SIGNALS_ONLY" in d.rule_codes for d in res.decisions)
        assert res.intents == () and res.fills == ()

        with engine.connect() as conn:
            assert int(conn.execute(text("SELECT count(*) FROM signals")).scalar_one()) > 0
            assert int(conn.execute(text("SELECT count(*) FROM order_intents")).scalar_one()) == 0
            assert int(conn.execute(text("SELECT count(*) FROM orders")).scalar_one()) == 0
            approved_true = int(
                conn.execute(
                    text("SELECT count(*) FROM risk_decisions WHERE approved = TRUE")
                ).scalar_one()
            )
            assert approved_true == 0
    finally:
        engine.dispose()


def test_external_human_l2_nonce_consume_wrong_hash_and_expired_safety(pg_databases) -> None:
    engine = create_engine(pg_databases["app_sa_url"])
    account_id = "ACC-HUMAN-L2"
    good_nonces: set[UUID] = set()
    bad_nonce: UUID | None = None
    state = {"good_issued": 0}

    def nonce_provider(signal: Any, intent: Any) -> UUID | None:
        nonlocal bad_nonce
        order_hash = compute_order_approval_hash(
            instrument_uid=intent.instrument_uid,
            direction=signal.direction,
            qty_lots=intent.qty_lots,
            limit_price=intent.limit_price,
            account_id=intent.account_id,
            signal_id=signal.signal_id,
        )
        if state["good_issued"] < 1:
            nonce = uuid4()
            state["good_issued"] += 1
            good_nonces.add(nonce)
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO autonomy_approvals ("
                        "nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at"
                        ") VALUES (:nonce, 1001, -2002, :oh, :sid,"
                        " statement_timestamp(), statement_timestamp() + interval '60 seconds')"
                    ),
                    {
                        "nonce": nonce,
                        "oh": order_hash,
                        "sid": signal.signal_id,
                    },
                )
            return nonce
        if state["good_issued"] == 1:
            # Exactly one malicious/mismatched nonce with different order_hash than EMS will present.
            bad_nonce = uuid4()
            state["good_issued"] += 1
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO autonomy_approvals ("
                        "nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at"
                        ") VALUES (:nonce, 1001, -2002, :oh, :sid,"
                        " statement_timestamp(), statement_timestamp() + interval '60 seconds')"
                    ),
                    {
                        "nonce": bad_nonce,
                        "oh": "f" * 64 if order_hash != "f" * 64 else "e" * 64,
                        "sid": signal.signal_id,
                    },
                )
            return bad_nonce
        return None

    try:
        session = _new_session(
            engine,
            account_id,
            autonomy=AutonomyLevel.L2,
            allow_simulated_l2=False,
            nonce_provider=nonce_provider,
        )
        res = asyncio.run(session.run(sample_events()))
        assert res.l2_rejected_by_consumer >= 1
        assert res.l2_awaiting_human_approvals >= 1
        assert len(res.intents) == len(good_nonces) == 1

        with engine.connect() as conn:
            used_good = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM autonomy_approvals WHERE used_at IS NOT NULL AND nonce IN :ns"
                    ).bindparams(__import__("sqlalchemy").bindparam("ns", expanding=True)),
                    {"ns": list(good_nonces)},
                ).scalar_one()
            )
            # Bad hash nonce must NOT be consumed/burned.
            assert bad_nonce is not None
            bad_used = conn.execute(
                text("SELECT used_at FROM autonomy_approvals WHERE nonce = :n"),
                {"n": bad_nonce},
            ).scalar_one()
        assert used_good == 1 and bad_used is None
        oi_n, o_n, f_n, _ = _counts(engine, account_id)
        assert oi_n == o_n == 1 and f_n >= 1
    finally:
        engine.dispose()


def test_replay_cli_script_both_sources_and_live_refusal(
    pg_databases,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    from scripts.run_paper_replay import main, run_replay_job

    from moex_agent.risk.limits import compute_limits_sha256, load_risk_limits

    yaml_limits = load_risk_limits(
        Path(__file__).resolve().parents[2] / "config" / "risk_limits.yaml"
    )
    yaml_sha = compute_limits_sha256(yaml_limits)
    engine = create_engine(pg_databases["app_sa_url"])
    try:
        # Pre-seed canonical YAML risk_limits_versions as PostgresWalStore/daemon does on a shared DB.
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO risk_limits_versions ("
                    " id, kind, version, sha256, limits_json, yaml_text, approved_by, is_active"
                    ") VALUES ("
                    " :id, 'RISK_LIMITS', :version, :sha, CAST(:lj AS jsonb), :yt,"
                    " 'system:phase1-wal', FALSE) ON CONFLICT (sha256) DO NOTHING"
                ),
                {
                    "id": uuid4(),
                    "version": yaml_limits.version,
                    "sha": yaml_sha,
                    "lj": json.dumps(
                        yaml_limits.model_dump(mode="json"), ensure_ascii=False, sort_keys=True
                    ),
                    "yt": yaml_limits.model_dump_json(),
                },
            )

        summary_syn = run_replay_job(
            engine=engine,
            account_id="ACC-SCRIPT-SYN",
            source="synthetic",
            allow_simulated_l2=True,
            trading_env="paper",
            days=90,
            lot_size=10,
        )
        assert summary_syn["fills_count"] > 0 and summary_syn["intents_count"] > 0
        assert summary_syn["outcome_computed_this_run"] > 0
        assert (
            summary_syn["db_position_reconciles"] is True
            and summary_syn["db_cash_reconciles"] is True
        )
        assert summary_syn["simulated_l2"] is True

        with pytest.raises(ValueError, match="live"):
            run_replay_job(
                engine=engine,
                account_id="ACC-SCRIPT-LIVE",
                source="synthetic",
                trading_env="live",
            )

        # postgres-bars source: seed PIT params + bars with the deterministic synthetic OHLCV wave.
        from scripts.run_paper_replay import build_synthetic_stream

        spec, evs = build_synthetic_stream(
            instrument_uid="uid-pgbars-src",
            ticker="PGBAR",
            class_code="TQBR",
            lot_size=10,
            tick=Decimal("0.01"),
            days=90,
        )
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type)"
                    " VALUES ('uid-pgbars-src', 'PGBAR', 'TQBR', 'EQUITY') ON CONFLICT DO NOTHING"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO instrument_params_history ("
                    "instrument_uid, valid_from, lot_size, min_price_increment, currency, source, available_ts"
                    ") VALUES ('uid-pgbars-src', :vf, 10, 0.01, 'RUB', 'itest-src', :vf)"
                ),
                {"vf": datetime(2024, 12, 1, tzinfo=UTC)},
            )
            for ev in evs:
                if not isinstance(ev, BarEvent):
                    continue
                conn.execute(
                    text(
                        "INSERT INTO bars ("
                        "instrument_uid, timeframe, start_ts, end_ts, open, high, low, close,"
                        " volume_lots, is_stale, source, available_ts"
                        ") VALUES ('uid-pgbars-src', '1d', :st, :et, :o, :h, :l, :c, :vol, FALSE,"
                        " 'itest-pgbars', :av) ON CONFLICT DO NOTHING"
                    ),
                    {
                        "st": ev.start_ts,
                        "et": ev.end_ts,
                        "o": ev.open,
                        "h": ev.high,
                        "l": ev.low,
                        "c": ev.close,
                        "vol": ev.volume_lots,
                        "av": ev.available_ts,
                    },
                )
        # Same start_ts under a second source is legal in append-only bars; replay must dedupe and not write back.
        with engine.begin() as conn:
            for ev in [e for e in evs if isinstance(e, BarEvent)][:10]:
                conn.execute(
                    text(
                        "INSERT INTO bars ("
                        "instrument_uid, timeframe, start_ts, end_ts, open, high, low, close,"
                        " volume_lots, is_stale, source, available_ts"
                        ") VALUES ('uid-pgbars-src', '1d', :st, :et, :o, :h, :l, :c, :vol, FALSE,"
                        " 'itest-pgbars-alt', :av) ON CONFLICT DO NOTHING"
                    ),
                    {
                        "st": ev.start_ts,
                        "et": ev.end_ts,
                        "o": ev.open,
                        "h": ev.high + Decimal("1"),
                        "l": ev.low,
                        "c": ev.close + Decimal("0.5"),
                        "vol": ev.volume_lots,
                        "av": ev.available_ts,
                    },
                )
            bars_n_before = int(
                conn.execute(
                    text("SELECT count(*) FROM bars WHERE instrument_uid = 'uid-pgbars-src'")
                ).scalar_one()
            )
        _ = spec
        summary_bars = run_replay_job(
            engine=engine,
            account_id="ACC-SCRIPT-BARS",
            source="postgres-bars",
            allow_simulated_l2=False,
            trading_env="paper",
            ticker="PGBAR",
            instrument_uid="uid-pgbars-src",
            timeframe="1d",
        )
        with engine.connect() as conn:
            bars_n_after = int(
                conn.execute(
                    text("SELECT count(*) FROM bars WHERE instrument_uid = 'uid-pgbars-src'")
                ).scalar_one()
            )
        assert bars_n_before == bars_n_after
        assert (
            summary_bars["intents_count"] == 0 and summary_bars["l2_awaiting_human_approvals"] > 0
        )
        assert summary_bars["outcome_computed_this_run"] >= 1

        # CLI main() end-to-end via env vars (no .env read for credentials).
        monkeypatch.setenv("DATABASE_URL", pg_databases["app_sa_url"])
        monkeypatch.setenv("API_TOKEN", "paper-replay-cli-token-abcdef123456")
        monkeypatch.setenv("TRADING_ENV", "paper")
        rc = main(
            [
                "--account-id",
                "ACC-CLI-MAIN",
                "--source",
                "synthetic",
                "--allow-simulated-l2",
                "--days",
                "90",
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["account_id"] == "ACC-CLI-MAIN" and out["fills_count"] > 0

        monkeypatch.setenv("TRADING_ENV", "live")
        assert main(["--account-id", "ACC-CLI-REFUSED"]) == 2
        capsys.readouterr()

        with engine.connect() as conn:
            lim_rows = conn.execute(
                text(
                    "SELECT version, sha256 FROM risk_limits_versions"
                    " WHERE kind = 'RISK_LIMITS' ORDER BY version"
                )
            ).all()
            dec_shas = {
                r[0]
                for r in conn.execute(
                    text("SELECT DISTINCT limits_sha256 FROM risk_decisions")
                ).all()
            }
        assert lim_rows == [(yaml_limits.version, yaml_sha)]
        assert dec_shas == {yaml_sha}
    finally:
        engine.dispose()
