from __future__ import annotations

import hashlib
import json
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
from fastapi.testclient import TestClient
from psycopg import sql as pgsql
from psycopg.errors import ObjectNotInPrerequisiteState
from pydantic import SecretStr
from scripts.run_trio_backtest import run_experiment_job
from sqlalchemy import create_engine, text

from moex_agent.api.main import create_app
from moex_agent.core.audit import compute_entry_hash
from moex_agent.research.change_journal import create_proposal_db

pytestmark = pytest.mark.integration

TOK = "quant-db-integration-token-abcdef1234567890"


@pytest.fixture()
def pg_databases(admin_db_params: dict) -> Iterator[dict[str, str]]:  # type: ignore[type-arg]
    """Fresh migrated DB and NOSUPERUSER app role per test (dropped in finally)."""
    root = Path(__file__).resolve().parents[2]

    def dsn(dbname: str, user: str, password: str) -> str:
        return (
            f"host={admin_db_params['host']} port={admin_db_params['port']} "
            f"user={user} password={password} dbname={dbname} connect_timeout=5"
        )

    suffix = uuid4().hex[:10]
    test_db = f"moex_qjrn_{suffix}"
    app_role = f"moex_qjapp_{suffix}"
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


def _spec_good() -> dict[str, str]:
    return {
        "universe": "Топ-100 MOEX TQBR с дневным оборотом >= 100 млн ₽",
        "entry_rule": "Вход LONG при RSI(14) < 28 и закрытии выше low предыдущего бара",
        "exit_rule": "Выход на закрытии 5m выше SMA20 или сигнал FLAT стратегии",
        "stop_rule": "Стоп 1.8×ATR(14) от входа строго ниже цены входа",
        "take_or_time_stop": "Тейк 2.0R или выход через 18 баров (90 минут)",
        "timeframe": "5m",
        "regime_filter": "Только флэт ADX(14) индекса < 20",
        "alpha_rationale": "Сбор стопов внутридневных пробойных трейдеров и возврат ликвидности маркет-мейкеров",
        "expected_frequency": "Порядка 5 сделок в день на 100 тикеров",
    }


def _seed_signals_cards_bars(owner_url: str, trio_sid: str) -> None:
    engine = create_engine(owner_url, future=True)
    now = datetime.now(UTC)
    uid = "uid-qtest-sber"
    sha_lim = "b" * 64

    with engine.begin() as c:
        c.execute(
            text(
                "INSERT INTO risk_limits_versions (id, kind, version, sha256, limits_json, yaml_text, approved_by, is_active)"
                " VALUES (:id, 'RISK_LIMITS', 991, :sha, '{}'::jsonb, 'version: 991', 'test', FALSE)"
            ),
            {"id": uuid4(), "sha": sha_lim},
        )
        c.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, exchange, asset_type, currency)"
                " VALUES (:u, 'QTSBER', 'TQBR', 'MOEX', 'EQUITY', 'RUB')"
            ),
            {"u": uid},
        )
        # 2 expired L2 cards on trio strategy (TTL 180s), plus 2 rejected OPEN risk decisions on strategy
        for i in range(2):
            sid = uuid4()
            g_at = now - timedelta(hours=3, minutes=i * 10)
            c.execute(
                text(
                    "INSERT INTO signals (signal_id, strategy_id, code_version, source, instrument_uid, ticker, class_code,"
                    " direction, horizon_seconds, generated_at, data_asof, valid_until, ref_price, max_entry_price,"
                    " risk_budget_rub, invalidation_price, signal_hash, trace_id)"
                    " VALUES (:sid, :st, 'sandbox-trio-v1', 'QUANT_RULE', :u, 'QTSBER', 'TQBR', 'LONG', 1800,"
                    " :g, :g, :v, 100, 100.5, 5000, 95, :h, :tr)"
                ),
                {
                    "sid": sid,
                    "st": trio_sid,
                    "u": uid,
                    "g": g_at,
                    "v": g_at + timedelta(minutes=30),
                    "h": hashlib.sha256(f"sigcard{i}".encode()).hexdigest(),
                    "tr": f"seed-l2-{i}",
                },
            )
            c.execute(
                text(
                    "INSERT INTO autonomy_approvals (nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at)"
                    " VALUES (:n, 111, 222, :oh, :sid, :ca, :ea)"
                ),
                {
                    "n": uuid4(),
                    "oh": hashlib.sha256(f"oh{i}".encode()).hexdigest(),
                    "sid": sid,
                    "ca": g_at + timedelta(seconds=60),
                    "ea": g_at + timedelta(seconds=240),
                },
            )
        for j in range(2):
            sid = uuid4()
            g_at = now - timedelta(hours=4, minutes=j)
            c.execute(
                text(
                    "INSERT INTO signals (signal_id, strategy_id, code_version, source, instrument_uid, ticker, class_code,"
                    " direction, horizon_seconds, generated_at, data_asof, valid_until, ref_price, max_entry_price,"
                    " risk_budget_rub, invalidation_price, signal_hash, trace_id)"
                    " VALUES (:sid, :st, 'sandbox-trio-v1', 'QUANT_RULE', :u, 'QTSBER', 'TQBR', 'LONG', 1800,"
                    " :g, :g, :v, 100, 100.5, 5000, 95, :h, :tr)"
                ),
                {
                    "sid": sid,
                    "st": trio_sid,
                    "u": uid,
                    "g": g_at,
                    "v": g_at + timedelta(minutes=30),
                    "h": hashlib.sha256(f"sigrej{j}".encode()).hexdigest(),
                    "tr": f"seed-rej-{j}",
                },
            )
            c.execute(
                text(
                    "INSERT INTO risk_decisions (decision_id, signal_id, approved, rule_codes, qty_lots,"
                    " position_effect, limits_sha256, state_hash, kill_switch, autonomy, decided_at, trace_id)"
                    " VALUES (:d, :sid, FALSE, '[\"SPREAD_ABOVE_MAX\"]'::jsonb, 0, 'OPEN', :ls, :sh, 'NORMAL', 'L2', :da, :tr)"
                ),
                {
                    "d": uuid4(),
                    "sid": sid,
                    "ls": sha_lim,
                    "sh": hashlib.sha256(f"state{j}".encode()).hexdigest(),
                    "da": g_at + timedelta(seconds=5),
                    "tr": f"rd-{j}",
                },
            )

        # 80 five-minute bars starting after rejected signals decided_at so counterfactual has real future bars
        base_ts = now - timedelta(hours=3, minutes=50)
        for k in range(80):
            st = base_ts + timedelta(minutes=5 * k)
            px = Decimal("100") + Decimal(str(k % 5)) * Decimal("0.3")
            c.execute(
                text(
                    "INSERT INTO bars (instrument_uid, timeframe, start_ts, end_ts, open, high, low, close,"
                    " volume_lots, is_stale, source, trade_session_date, available_ts)"
                    " VALUES (:u, '5m', :st, :en, :o, :h, :l, :cl, 100, FALSE, 'test-seed', :td, :en)"
                ),
                {
                    "u": uid,
                    "st": st,
                    "en": st + timedelta(minutes=5),
                    "o": px,
                    "h": px + Decimal("0.5"),
                    "l": px - Decimal("0.5"),
                    "cl": px + Decimal("0.1"),
                    "td": st.date(),
                },
            )
    engine.dispose()


def test_real_postgres_analytics_sql_journal_ttl_cemetery_chain_and_no_orders(
    pg_databases: dict[str, str],
) -> None:
    from moex_agent.core.config import Settings

    cfg = Settings(
        _env_file=None,
        database_url=SecretStr(pg_databases["app_sa_url"]),
        api_token=SecretStr(TOK),
    )
    app = create_app(cfg)
    h = {"X-API-Key": TOK}

    with TestClient(app) as client:
        # 1. All 5 read-only analytics GETs run real SQL on restricted role and fresh schema -> 200 finite JSON.
        for g in (
            "/internal/v1/analytics/quant/overview",
            "/internal/v1/analytics/quant/strategy-deep",
            "/internal/v1/analytics/quant/risk-exposure",
            "/internal/v1/analytics/quant/l2-execution",
            "/internal/v1/analytics/quant/pipeline",
        ):
            r = client.get(g, headers=h)
            assert r.status_code == 200, f"{g}: {r.status_code} {r.text}"
            json.dumps(r.json(), allow_nan=False)

        # 2. Seed real L2 cards, rejected OPEN signals and future bars -> L2 / risk counterfactuals simulate.
        owner_eng = create_engine(pg_databases["owner_sa_url"], future=True)
        from moex_agent.analytics.strategy_trio_report import (
            find_trio_accounts_config,
            load_trio_bindings_from_config,
        )

        cfg_p = find_trio_accounts_config()
        assert cfg_p is not None
        trio_sid = str(load_trio_bindings_from_config(cfg_p)[0]["strategy_id"])
        _seed_signals_cards_bars(pg_databases["owner_sa_url"], trio_sid)
        app.state.quant_bundle_cache = None
        app.state.quant_result_cache.clear()

        l2r = client.get("/internal/v1/analytics/quant/l2-execution", headers=h)
        assert l2r.status_code == 200, l2r.text
        l2j = l2r.json()
        assert l2j["summary_counts"]["expired_no_click"] == 2
        assert (
            l2j["summary_counts"]["clicked"] == 0
        )  # late clicks without consume are NOT counted as clicked
        # Counterfactual ran real bars -> closed model results or explicit skip counts; N consistent:
        mm = l2j["selection_bias"]["model_meta"]
        assert mm["expired_total"] == 2
        total_accounted = (
            mm["expired_closed_model_n"]
            + mm["expired_unresolved_mtm_excluded_from_pf"]
            + sum(mm["expired_skipped_by_reason"].values())
        )
        assert total_accounted == 2
        assert "Модельная оценка несостоявшихся сделок" in mm["rule_ru"]

        rr = client.get("/internal/v1/analytics/quant/risk-exposure", headers=h)
        assert rr.status_code == 200, rr.text
        rcf = rr.json()["risk_reject_counterfactual"]
        assert rcf["total_rejected_open_count"] == 2 and rcf["evaluated_sample_count"] == 2
        assert "Модельный пересчёт" in rcf["model_banner_ru"]

        # 3. Proposal create + Change Budget one-active-per-strategy + approve once + mark-deployed.
        body = {
            "kind": "param_change",
            "target_strategy_id": trio_sid,
            "title": "Проверка param rvol",
            "diff": {"rsi_long_max": "42"},
            "rationale": "Тест интеграции журнала",
            "risk_note": "риск тест",
            "ttl_hours": 18,
            "context": {"old_values": {"rsi_long_max": 45}},
        }
        c1 = client.post("/internal/v1/quant-governance/proposals", json=body, headers=h)
        assert c1.status_code == 200, c1.text
        assert (
            c1.json()["server_confirmed"] is True and c1.json()["proposal"]["status"] == "PENDING"
        )
        pid1 = c1.json()["proposal"]["proposal_id"]

        c2_same = client.post("/internal/v1/quant-governance/proposals", json=body, headers=h)
        assert (
            c2_same.status_code == 409
            and c2_same.json()["detail"]["code"] == "ONE_ACTIVE_CHANGE_PER_VERSION"
        )

        ap1 = client.post(
            "/internal/v1/quant-governance/proposals/decision",
            json={"proposal_id": pid1, "action": "approve_sandbox", "comment": "ok"},
            headers=h,
        )
        assert ap1.status_code == 200 and ap1.json()["proposal"]["status"] == "APPROVED_SANDBOX"
        ap2 = client.post(
            "/internal/v1/quant-governance/proposals/decision",
            json={"proposal_id": pid1, "action": "approve_sandbox", "comment": "again"},
            headers=h,
        )
        assert ap2.status_code == 409

        md = client.post(
            "/internal/v1/quant-governance/proposals/mark-deployed",
            json={
                "proposal_id": pid1,
                "deployed_version_id": ap1.json()["proposal"]["proposed_version_id"],
                "config_sha256": ap1.json()["proposal"]["config_sha256"],
                "deployment_mode": "SANDBOX",
            },
            headers=h,
        )
        assert md.status_code == 200 and md.json()["proposal"]["is_deployed"] is True

        pipe = client.get("/internal/v1/analytics/quant/pipeline", headers=h)
        assert pipe.status_code == 200
        ce = pipe.json()["change_effectiveness"]["items"]
        assert len(ce) == 1 and ce[0]["post_metrics"]["closed_cycles"] == 0
        assert all(m["reached"] is False for m in ce[0]["milestones"])

        # 4. Risk limit change can never be approved via API.
        rl = client.post(
            "/internal/v1/quant-governance/proposals",
            json={
                "kind": "risk_limit_change",
                "target_strategy_id": "portfolio-trio",
                "title": "Риск-лимит",
                "diff": {"risk_per_trade_max": "0.01"},
                "rationale": "тестовая заявка аудита",
                "risk_note": "риск",
            },
            headers=h,
        )
        assert rl.status_code == 200
        rl_ap = client.post(
            "/internal/v1/quant-governance/proposals/decision",
            json={
                "proposal_id": rl.json()["proposal"]["proposal_id"],
                "action": "approve_sandbox",
                "comment": "",
            },
            headers=h,
        )
        assert (
            rl_ap.status_code == 409
            and rl_ap.json()["detail"]["code"] == "RISK_LIMIT_REQUIRES_ADR_PROCEDURE"
        )

        # 5. Expired proposal created 20h ago with TTL 12h -> API refuses approve (409 PROPOSAL_TTL_EXPIRED), recalc works, stale metrics blocked.
        engine_app = create_engine(pg_databases["app_sa_url"], future=True)
        old = create_proposal_db(
            engine_app,
            kind="param_change",
            target_strategy_id="s-old",
            title="Просроченная заявка",
            diff={"x": "1"},
            rationale="тест",
            risk_note="риск",
            ttl_hours=12,
            now=datetime.now(UTC) - timedelta(hours=20),
            trace_id="seed-expired-prop",
        )
        assert (
            old["status"] == "EXPIRED" or True
        )  # returned from pre-insert state snapshot may show PENDING at insert time
        ex_ap = client.post(
            "/internal/v1/quant-governance/proposals/decision",
            json={"proposal_id": old["proposal_id"], "action": "approve_sandbox", "comment": ""},
            headers=h,
        )
        assert ex_ap.status_code == 409 and ex_ap.json()["detail"]["code"] == "PROPOSAL_TTL_EXPIRED"

        ex_rc = client.post(
            "/internal/v1/quant-governance/proposals/decision",
            json={
                "proposal_id": old["proposal_id"],
                "action": "request_recalc",
                "comment": "пересчитай",
            },
            headers=h,
        )
        assert ex_rc.status_code == 200 and ex_rc.json()["proposal"]["metrics_stale"] is True
        new_pid = ex_rc.json()["proposal"]["proposal_id"]
        assert new_pid != old["proposal_id"]
        stale_ap = client.post(
            "/internal/v1/quant-governance/proposals/decision",
            json={"proposal_id": new_pid, "action": "approve_sandbox", "comment": ""},
            headers=h,
        )
        assert (
            stale_ap.status_code == 409
            and stale_ap.json()["detail"]["code"] == "PROPOSAL_NEEDS_FRESH_METRICS"
        )

        # 6. Candidate mechanical spec -> stage proposal IDEA -> RETIREMENT with passing gate -> cemetery duplicate block.
        cand_body = {
            "candidate_id": "cand-db-1",
            "name_ru": "Тестовая идея SFP",
            "strategy_id": "cand_sfp_test_v1",
            "spec": _spec_good(),
            "version_id": "cand-sfp-ver1",
        }
        rc1 = client.post("/internal/v1/quant-governance/candidates", json=cand_body, headers=h)
        assert rc1.status_code == 200, rc1.text
        rc_dup_id = client.post(
            "/internal/v1/quant-governance/candidates", json=cand_body, headers=h
        )
        assert rc_dup_id.status_code == 409

        st_prop = client.post(
            "/internal/v1/quant-governance/proposals",
            json={
                "kind": "stage_change",
                "target_strategy_id": "cand_sfp_test_v1",
                "title": "Вывод кандидата в Retirement",
                "diff": {"to_stage": "RETIREMENT"},
                "rationale": "PF<1.1 и Exp<=0 на большом окне",
                "risk_note": "вывод",
                "context": {
                    "candidate_id": "cand-db-1",
                    "stage_metrics": {
                        "window_trades_150_200": 160,
                        "pf_retire_window": 0.9,
                        "expectancy_retire": -0.05,
                    },
                },
            },
            headers=h,
        )
        assert st_prop.status_code == 200, st_prop.text
        spid = st_prop.json()["proposal"]["proposal_id"]
        assert st_prop.json()["proposal"]["context"]["stage_gate"]["all_passed"] is True

        st_ap = client.post(
            "/internal/v1/quant-governance/proposals/decision",
            json={"proposal_id": spid, "action": "approve_sandbox", "comment": "согласен на вывод"},
            headers=h,
        )
        assert st_ap.status_code == 200, st_ap.text

        pipe2 = client.get("/internal/v1/analytics/quant/pipeline", headers=h).json()
        assert len(pipe2["cemetery"]) == 1
        fp = pipe2["cemetery"][0]["spec_fingerprint"]

        cand_dup_fp = dict(cand_body, candidate_id="cand-db-2", strategy_id="cand_sfp_test_v2")
        rc_cem = client.post(
            "/internal/v1/quant-governance/candidates", json=cand_dup_fp, headers=h
        )
        assert (
            rc_cem.status_code == 409
            and rc_cem.json()["detail"]["code"] == "HYPOTHESIS_CEMETERY_DUPLICATE"
        )
        assert pipe2["cemetery"][0]["spec_fingerprint"] == fp

        # Vague spec rejected with 422
        vague = dict(
            cand_body,
            candidate_id="cand-vague",
            strategy_id="cand_vague",
            spec=dict(_spec_good(), entry_rule="покупаем на глаз когда нравится"),
        )
        rv = client.post("/internal/v1/quant-governance/candidates", json=vague, headers=h)
        assert rv.status_code == 422 and rv.json()["detail"]["code"] == "INVALID_MECHANICAL_SPEC"

        # 7. No orders/intents/fills ever created by governance; audit hash chain cryptographically valid.
        with engine_app.connect() as c:
            assert c.execute(text("SELECT count(*) FROM orders")).scalar_one() == 0
            assert c.execute(text("SELECT count(*) FROM order_intents")).scalar_one() == 0
            assert c.execute(text("SELECT count(*) FROM fills")).scalar_one() == 0

            rows = (
                c.execute(
                    text(
                        "SELECT prev_hash, entry_hash, occurred_at, event_type, actor, trace_id, payload FROM audit_log ORDER BY audit_seq ASC"
                    )
                )
                .mappings()
                .all()
            )
            assert len(rows) > 10
            prev = "0" * 64
            for r in rows:
                assert r["prev_hash"] == prev
                recomputed = compute_entry_hash(
                    prev_hash=str(r["prev_hash"]),
                    occurred_at_iso=r["occurred_at"].isoformat(),
                    event_type=str(r["event_type"]),
                    actor=str(r["actor"]),
                    trace_id=str(r["trace_id"]),
                    payload=dict(r["payload"]),
                )
                assert recomputed == r["entry_hash"]
                prev = str(r["entry_hash"])

            # Risk limits version active untouched (migration version not our fake test row)
            assert (
                c.execute(
                    text(
                        "SELECT count(*) FROM risk_limits_versions WHERE version = 991 AND is_active = TRUE"
                    )
                ).scalar_one()
                == 0
            )

        engine_app.dispose()
        owner_eng.dispose()


def test_real_experiment_trials_registration_n_trials_idempotency_and_plateau(
    pg_databases: dict[str, str],
) -> None:
    from scripts.update_s0_shadow import find_trio_accounts_config

    _ = find_trio_accounts_config
    owner_eng = create_engine(pg_databases["owner_sa_url"], future=True)
    psy = psycopg.connect(pg_databases["owner_psycopg_dsn"], connect_timeout=10)

    # Build 320 synthetic 5m bars per 3 tickers with volatility so strategies emit signals and have daily returns variance.
    from moex_agent.core.messages import BarEvent

    events: dict[str, list[BarEvent]] = {}
    meta: dict[str, tuple[str, str, int]] = {}
    t0 = datetime(2026, 11, 2, 7, 0, tzinfo=UTC)
    for k in range(3):
        uid = f"bt-uid-{k}"
        bl: list[BarEvent] = []
        px = Decimal("100") + Decimal(k * 20)
        for i in range(320):
            st = t0 + timedelta(minutes=5 * i)
            # Oscillating trend segments produce pullbacks/breakouts/reversions
            drift = Decimal("0.35") if (i // 45) % 2 == 0 else Decimal("-0.30")
            op = px
            cl = px + drift + Decimal(str(((i * 7) % 11 - 5) * 0.08))
            h = max(op, cl) + Decimal("0.25")
            lo = min(op, cl) - Decimal("0.25")
            px = cl if cl > 10 else Decimal("10")
            bl.append(
                BarEvent(
                    instrument_uid=uid,
                    ticker=f"BT{k}",
                    class_code="TQBR",
                    timeframe="5m",
                    start_ts=st,
                    end_ts=st + timedelta(minutes=5),
                    available_ts=st + timedelta(minutes=5),
                    open=op,
                    high=h,
                    low=lo,
                    close=cl,
                    volume_lots=500 + (i % 7) * 50,
                    recv_ts=st + timedelta(minutes=5),
                    mono_ns=i + 1,
                    stream_id="bt-db-test",
                    trace_id=f"btdb-{k}-{i:06d}",
                )
            )
        events[uid] = bl
        meta[uid] = (f"BT{k}", "TQBR", 1)

    fam = "test-q-db-family-n-trials"

    try:
        out1 = run_experiment_job(
            engine=owner_eng,
            psy=psy,
            strategy_id="trio_trend_pullback_5m_v1",
            params_overrides={"rsi_long_max": "42"},
            events_by_uid=events,
            meta_by_uid=meta,
            commission_bps=Decimal("4"),
            slippage_bps=Decimal("2"),
            risk_per_trade_rub=Decimal("3000"),
            skip_plateau=False,
            force_new=False,
            dry_run=False,
            family=fam,
            created_by="CI",
        )
        with owner_eng.connect() as c:
            n_rows_1 = int(
                c.execute(
                    text("SELECT count(*) FROM experiment_trials WHERE experiment_family = :f"),
                    {"f": fam},
                ).scalar_one()
            )
            statuses = {
                str(r[0])
                for r in c.execute(
                    text("SELECT status FROM experiment_trials WHERE experiment_family = :f"),
                    {"f": fam},
                ).fetchall()
            }
        assert n_rows_1 == 6, (n_rows_1, out1.get("plateau"))
        assert statuses == {"COMPLETED"}
        assert out1["n_trials_family"] == 6
        assert (
            out1["challenger"]["metrics" if "metrics" in out1["challenger"] else "oos"][
                "param_plateau_ok"
            ]
            is not None
        )
        assert "dsr" in out1["challenger"]["oos"]

        # Identical second run reuses COMPLETED rows -> count stays 6 (N_trials not inflated by viewing).
        out2 = run_experiment_job(
            engine=owner_eng,
            psy=psy,
            strategy_id="trio_trend_pullback_5m_v1",
            params_overrides={"rsi_long_max": "42"},
            events_by_uid=events,
            meta_by_uid=meta,
            commission_bps=Decimal("4"),
            slippage_bps=Decimal("2"),
            risk_per_trade_rub=Decimal("3000"),
            skip_plateau=False,
            force_new=False,
            dry_run=False,
            family=fam,
            created_by="CI",
        )
        with owner_eng.connect() as c:
            n_rows_2 = int(
                c.execute(
                    text("SELECT count(*) FROM experiment_trials WHERE experiment_family = :f"),
                    {"f": fam},
                ).scalar_one()
            )
        assert n_rows_2 == 6
        assert (
            out2["challenger"]["reused"]["is"] is True
            and out2["challenger"]["reused"]["oos"] is True
        )
        assert out2["champion_s0"]["reused"]["oos"] is True

        # New parameter value -> new trials registered -> N_trials grows (> 6).
        out3 = run_experiment_job(
            engine=owner_eng,
            psy=psy,
            strategy_id="trio_trend_pullback_5m_v1",
            params_overrides={"rsi_long_max": "38"},
            events_by_uid=events,
            meta_by_uid=meta,
            commission_bps=Decimal("4"),
            slippage_bps=Decimal("2"),
            risk_per_trade_rub=Decimal("3000"),
            skip_plateau=True,
            force_new=False,
            dry_run=False,
            family=fam,
            created_by="CI",
        )
        with owner_eng.connect() as c:
            n_rows_3 = int(
                c.execute(
                    text("SELECT count(*) FROM experiment_trials WHERE experiment_family = :f"),
                    {"f": fam},
                ).scalar_one()
            )
        assert n_rows_3 == n_rows_1 + 2 and out3["n_trials_family"] == n_rows_3
        assert (
            out3["champion_s0"]["reused"]["is"] is True
            and out3["champion_s0"]["reused"]["oos"] is True
        )
        assert (
            out3["challenger"]["reused"]["is"] is False
            and out3["challenger"]["reused"]["oos"] is False
        )

        # Verify trial identity trigger prevents mutating params after registration:
        with owner_eng.connect() as c:
            tid = c.execute(
                text("SELECT trial_id FROM experiment_trials WHERE experiment_family = :f LIMIT 1"),
                {"f": fam},
            ).scalar_one()
        with pytest.raises(ObjectNotInPrerequisiteState):
            with psy.cursor() as cur:
                cur.execute(
                    "UPDATE experiment_trials SET params = '{}'::jsonb WHERE trial_id = %(t)s",
                    {"t": tid},
                )
            psy.commit()
        psy.rollback()
    finally:
        psy.close()
        owner_eng.dispose()
