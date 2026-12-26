from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql as pgsql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from moex_agent.data.dataset import (
    export_pit_dataset,
    read_partition_table,
    verify_dataset_manifest,
)
from moex_agent.risk.quant_gate import fetch_n_trials

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]

DEV_START = date(2025, 1, 6)
DEV_END = date(2026, 6, 1)
LB_START = date(2026, 6, 1)
LB_END = date(2026, 12, 2)  # last inclusive 2026-12-01 = 6 months after 2026-06-01
AS_OF = datetime(2027, 1, 5, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def pf_databases(admin_db_params: dict[str, object]) -> Iterator[dict[str, str]]:
    def dsn(dbname: str, user: str, password: str) -> str:
        return (
            f"host={admin_db_params['host']} port={admin_db_params['port']} "
            f"user={user} password={password} dbname={dbname} connect_timeout=5"
        )

    suffix = uuid4().hex[:10]
    test_db = f"moex_pf_{suffix}"
    app_role = f"moex_pfapp_{suffix}"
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
        cfg = Config(str(ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(ROOT / "migrations"))
        command.upgrade(cfg, "head")
        yield {
            "app_sa_url": app_url,
            "owner_sa_url": owner_url,
            "app_psycopg_dsn": dsn(test_db, app_role, app_password),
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


@pytest.fixture(scope="module")
def app_engine(pf_databases: dict[str, str]) -> Iterator[Engine]:
    engine = create_engine(pf_databases["app_sa_url"])
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def owner_engine(pf_databases: dict[str, str]) -> Iterator[Engine]:
    engine = create_engine(pf_databases["owner_sa_url"])
    try:
        yield engine
    finally:
        engine.dispose()


def _weekdays(start_d: date, end_excl: date) -> list[date]:
    out: list[date] = []
    d = start_d
    while d < end_excl:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


@pytest.fixture(scope="module")
def seeded_market(app_engine: Engine) -> dict[str, int]:
    instruments = [
        ("uid-pf-s1", "PF1", "TQBR", "EQUITY", "finance"),
        ("uid-pf-s2", "PF2", "TQBR", "EQUITY", "tech"),
        ("uid-pf-old", "OLD1", "TQBR", "EQUITY", "retail"),
        ("uid-pf-mcftr", "MCFTR", "INDX", "EQUITY", "index"),
        ("uid-pf-fp", "FP1", "TQBR", "EQUITY", "other"),
    ]
    with app_engine.begin() as conn:
        for uid, t, cc, at, sec in instruments:
            conn.execute(
                text(
                    "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector)"
                    " VALUES (:uid, :t, :cc, :at, :sec) ON CONFLICT (instrument_uid) DO NOTHING"
                ),
                {"uid": uid, "t": t, "cc": cc, "at": at, "sec": sec},
            )

        # Non-overlapping PIT instrument params.
        for uid, lot in (
            ("uid-pf-s1", 10),
            ("uid-pf-s2", 10),
            ("uid-pf-old", 5),
            ("uid-pf-mcftr", 1),
        ):
            conn.execute(
                text(
                    "INSERT INTO instrument_params_history ("
                    " instrument_uid, valid_from, valid_to, lot_size, min_price_increment, currency,"
                    " short_allowed, source, available_ts"
                    ") VALUES (:uid, TIMESTAMPTZ '2025-01-01 00:00:00+00', NULL, :lot, 0.01, 'RUB',"
                    " FALSE, 'TEST_FIXTURE', TIMESTAMPTZ '2025-01-01 00:00:00+00')"
                    " ON CONFLICT DO NOTHING"
                ),
                {"uid": uid, "lot": lot},
            )
        # Param row with future available_ts -> excluded by PIT export.
        conn.execute(
            text(
                "INSERT INTO instrument_params_history ("
                " instrument_uid, valid_from, valid_to, lot_size, min_price_increment, currency,"
                " short_allowed, source, available_ts"
                ") VALUES ('uid-pf-fp', TIMESTAMPTZ '2025-01-01 00:00:00+00', NULL, 10, 0.01, 'RUB',"
                " FALSE, 'TEST_FIXTURE', :fut_av) ON CONFLICT DO NOTHING"
            ),
            {"fut_av": AS_OF + timedelta(days=5)},
        )

        dev_days = _weekdays(DEV_START, DEV_END)
        lb_days = _weekdays(LB_START, LB_END)
        all_days = dev_days + lb_days

        bar_dicts: list[dict[str, object]] = []
        for idx, d in enumerate(all_days):
            # Deterministic trend-pullback wave (BaselineStrategy hypothesis pattern).
            phase = idx % 76
            if phase < 50:
                delta = Decimal("2.0") + Decimal(idx % 5) * Decimal("0.1")
            elif phase < 58:
                delta = Decimal("-4.2") - Decimal(idx % 3) * Decimal("0.2")
            elif phase < 64:
                delta = Decimal("-3.1") - Decimal(idx % 2) * Decimal("0.3")
            else:
                delta = Decimal("2.3")
            # Maintain continuous price per instrument via running close below.
            bar_dicts.append({"day": d, "delta": delta})  # placeholder replaced below

        bars_params: list[dict[str, object]] = []
        for uid in ("uid-pf-s1", "uid-pf-s2", "uid-pf-old"):
            close = Decimal("120.00") if uid != "uid-pf-s2" else Decimal("95.00")
            for idx, d in enumerate(all_days):
                phase = idx % 76
                mult = Decimal("1.0") if uid != "uid-pf-s2" else Decimal("1.2")
                if phase < 50:
                    delta = Decimal("2.0") + Decimal((idx + len(uid)) % 5) * Decimal("0.12")
                elif phase < 58:
                    delta = Decimal("-4.4") - Decimal(idx % 3) * Decimal("0.2")
                elif phase < 64:
                    delta = Decimal("-3.3") - Decimal(idx % 2) * Decimal("0.25")
                else:
                    delta = Decimal("2.1")
                delta = delta * mult
                open_p = close
                close = max(Decimal("20.00"), (close + delta).quantize(Decimal("0.01")))
                start_ts = datetime(d.year, d.month, d.day, 7, 0, tzinfo=UTC)
                end_ts = datetime(d.year, d.month, d.day, 16, 0, tzinfo=UTC)
                high = max(open_p, close) + Decimal("0.5")
                low = min(open_p, close) - Decimal("0.5")
                bars_params.append(
                    {
                        "uid": uid,
                        "tf": "1d",
                        "st": start_ts,
                        "en": end_ts,
                        "sd": d,
                        "o": open_p,
                        "h": high,
                        "l": low,
                        "c": close,
                        "v": 250000,
                        "val": close * Decimal("2500000"),
                        "src": "TEST_FIXTURE",
                        "av": end_ts,
                    }
                )
        m_close = Decimal("3000.00")
        for d in all_days:
            open_p = m_close
            m_close = (m_close + Decimal("4.5") - Decimal(d.day % 7)).quantize(Decimal("0.01"))
            start_ts = datetime(d.year, d.month, d.day, 7, 0, tzinfo=UTC)
            end_ts = datetime(d.year, d.month, d.day, 16, 0, tzinfo=UTC)
            bars_params.append(
                {
                    "uid": "uid-pf-mcftr",
                    "tf": "1d",
                    "st": start_ts,
                    "en": end_ts,
                    "sd": d,
                    "o": open_p,
                    "h": max(open_p, m_close) + Decimal("1"),
                    "l": min(open_p, m_close) - Decimal("1"),
                    "c": m_close,
                    "v": 100000,
                    "val": m_close * Decimal("100000"),
                    "src": "TEST_FIXTURE",
                    "av": end_ts,
                }
            )
        # Future-available bar inside dev dates -> must NOT be exported at AS_OF.
        bars_params.append(
            {
                "uid": "uid-pf-s1",
                "tf": "1h",
                "st": datetime(2025, 1, 7, 10, 0, tzinfo=UTC),
                "en": datetime(2025, 1, 7, 11, 0, tzinfo=UTC),
                "sd": date(2025, 1, 7),
                "o": Decimal("120"),
                "h": Decimal("122"),
                "l": Decimal("119"),
                "c": Decimal("121"),
                "v": 1000,
                "val": Decimal("121000"),
                "src": "TEST_FIXTURE_FUTURE",
                "av": AS_OF + timedelta(days=30),
            }
        )
        conn.execute(
            text(
                "INSERT INTO bars ("
                " instrument_uid, timeframe, start_ts, end_ts, open, high, low, close,"
                " volume_lots, value_rub, is_stale, source, trade_session_date, available_ts"
                ") VALUES (:uid, :tf, :st, :en, :o, :h, :l, :c, :v, :val, FALSE, :src, :sd, :av)"
                " ON CONFLICT DO NOTHING"
            ),
            bars_params,
        )

        # RUSFAR macro rows for every calendar day in dev+lockbox (unit PERCENT_ANNUAL).
        macro_params: list[dict[str, object]] = []
        d = DEV_START
        while d < LB_END:
            av = datetime(d.year, d.month, d.day, 18, 0, tzinfo=UTC)
            macro_params.append(
                {
                    "od": d,
                    "av": av,
                    "val": Decimal("15.50") + Decimal(d.day % 5) * Decimal("0.25"),
                    "src": "TEST_FIXTURE",
                }
            )
            d += timedelta(days=1)
        conn.execute(
            text(
                "INSERT INTO macro_observations ("
                " series_code, observation_date, available_ts, value, unit, source"
                ") VALUES ('RUSFAR', :od, :av, :val, 'PERCENT_ANNUAL', :src) ON CONFLICT DO NOTHING"
            ),
            macro_params,
        )
        conn.execute(
            text(
                "INSERT INTO macro_observations ("
                " series_code, observation_date, available_ts, value, unit, source"
                ") VALUES ('RUSFAR', :od, :av, 99.0, 'PERCENT_ANNUAL', 'TEST_FIXTURE_FUT')"
                " ON CONFLICT DO NOTHING"
            ),
            {"od": DEV_START, "av": AS_OF + timedelta(days=10)},
        )

        # Index constituents incl. delisted constituent history.
        conn.execute(
            text(
                "INSERT INTO index_constituents_history ("
                " index_code, instrument_uid, ticker, effective_from, effective_to, weight,"
                " source, available_ts"
                ") VALUES ('IMOEXF', 'uid-pf-s1', 'PF1', DATE '2025-06-03', NULL, 0.5,"
                " 'TEST_FIXTURE', TIMESTAMPTZ '2025-06-01 00:00:00+00') ON CONFLICT DO NOTHING"
            )
        )
        conn.execute(
            text(
                "INSERT INTO index_constituents_history ("
                " index_code, instrument_uid, ticker, effective_from, effective_to, weight,"
                " source, available_ts"
                ") VALUES ('IMOEXF', 'uid-pf-old', 'OLD1', DATE '2025-06-03', DATE '2025-09-01', 0.01,"
                " 'TEST_FIXTURE', TIMESTAMPTZ '2025-06-01 00:00:00+00') ON CONFLICT DO NOTHING"
            )
        )
        # Price adjustment + corporate action inside dev.
        conn.execute(
            text(
                "INSERT INTO price_adjustments ("
                " instrument_uid, ex_date, action_type, adjustment_factor, cash_amount, currency,"
                " source, available_ts"
                ") VALUES ('uid-pf-s1', DATE '2025-12-16', 'DIVIDEND', 0.97, 3.5, 'RUB',"
                " 'TEST_FIXTURE', TIMESTAMPTZ '2025-12-10 12:00:00+00') ON CONFLICT DO NOTHING"
            )
        )
        conn.execute(
            text(
                "INSERT INTO corporate_actions ("
                " instrument_uid, action_type, status, record_date, ex_date, payment_date,"
                " amount_per_share, tax_rate, source, available_ts"
                ") VALUES ('uid-pf-s1', 'DIVIDEND', 'ACTIVE', DATE '2025-12-16', DATE '2025-12-16',"
                " DATE '2025-12-20', 3.5, 0.13, 'TEST_FIXTURE',"
                " TIMESTAMPTZ '2025-12-10 12:00:00+00') ON CONFLICT DO NOTHING"
            )
        )
        del bar_dicts
    return {
        "dev_weekdays": len(_weekdays(DEV_START, DEV_END)),
        "lb_weekdays": len(_weekdays(LB_START, LB_END)),
    }


def test_dataset_export_pit_separation_duckdb_and_app_role(
    seeded_market: dict[str, int], app_engine: Engine, tmp_path: Path
) -> None:
    root = tmp_path / "pit_ds"
    manifest = export_pit_dataset(
        app_engine,
        root,
        source="TEST_FIXTURE",
        as_of=AS_OF,
        dev_start=DEV_START,
        dev_end=DEV_END,
        lockbox_start=LB_START,
        lockbox_end=LB_END,
        macro_series_codes=["RUSFAR"],
    )
    assert manifest.dataset_hash == verify_dataset_manifest(root).dataset_hash
    assert (root / "dev" / "bars.parquet").is_file()
    assert (root / "lockbox" / "bars.parquet").is_file()

    dev_bars = read_partition_table(root, manifest, "dev", "bars")
    lb_bars = read_partition_table(root, manifest, "lockbox", "bars")
    assert len(dev_bars) > 500 and len(lb_bars) > 100
    assert all(DEV_START <= r["business_date"] < DEV_END for r in dev_bars)
    assert all(LB_START <= r["business_date"] < LB_END for r in lb_bars)
    assert all(r["available_ts"] <= AS_OF for r in dev_bars + lb_bars)
    assert all(r["timeframe"] != "1h" for r in dev_bars)  # future-availability 1h bar excluded

    dev_macro = read_partition_table(root, manifest, "dev", "macro_observations")
    assert all(r["available_ts"] <= AS_OF for r in dev_macro)
    assert all(r["source"] != "TEST_FIXTURE_FUT" for r in dev_macro)

    dev_ic = read_partition_table(root, manifest, "dev", "index_constituents_history")
    uids_ic = {r["instrument_uid"] for r in dev_ic}
    assert "uid-pf-old" in uids_ic  # delisted member included

    dev_params = read_partition_table(root, manifest, "dev", "instrument_params_history")
    assert all(r["instrument_uid"] != "uid-pf-fp" for r in dev_params)  # future PIT params excluded

    # Export refuses overlapping windows.
    with pytest.raises(ValueError):
        export_pit_dataset(
            app_engine,
            tmp_path / "bad",
            source="TEST_FIXTURE",
            as_of=AS_OF,
            dev_start=DEV_START,
            dev_end=LB_START + timedelta(days=1),
            lockbox_start=LB_START,
            lockbox_end=LB_END,
        )

    import duckdb

    from moex_agent.data.dataset import open_dataset_duckdb

    con = open_dataset_duckdb(root)
    try:
        assert con.execute("SELECT count(*) FROM bars").fetchone()[0] == len(dev_bars)
        with pytest.raises(duckdb.CatalogException):
            con.execute("SELECT count(*) FROM lockbox__bars").fetchone()
    finally:
        con.close()


def test_validation_runner_refuses_non_iss_and_writes_nothing(
    seeded_market: dict[str, int],
    app_engine: Engine,
    owner_engine: Engine,
    pf_databases: dict[str, str],
    tmp_path: Path,
) -> None:
    sys.path.insert(0, str(ROOT))
    from scripts.run_phase1_validation import ValidationRunError, run_phase1_validation

    root = tmp_path / "non_iss_ds"
    export_pit_dataset(
        app_engine,
        root,
        source="TEST_FIXTURE",
        as_of=AS_OF,
        dev_start=DEV_START,
        dev_end=DEV_END,
        lockbox_start=LB_START,
        lockbox_end=LB_END,
        macro_series_codes=["RUSFAR"],
    )
    fam = f"non_iss_fam_{uuid4().hex[:8]}"
    out_dir = tmp_path / "out_non_iss"
    with pytest.raises(ValidationRunError) as err:
        run_phase1_validation(
            dataset_dir=root,
            database_url=pf_databases["app_sa_url"],
            out_dir=out_dir,
            experiment_family=fam,
        )
    assert err.value.code == "DATASET_SOURCE_NOT_ISS"
    assert not (out_dir / "phase1_validation.md").exists()
    assert not (out_dir / "phase1_validation.json").exists()
    with psycopg.connect(pf_databases["app_psycopg_dsn"]) as conn:
        assert fetch_n_trials(conn, fam) == 0

    # CLI subprocess refusal with exit code 3.
    env = {**os.environ, "DATABASE_URL": pf_databases["app_sa_url"], "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "run_phase1_validation.py"),
            "--dataset-dir",
            str(root),
            "--out-dir",
            str(out_dir),
            "--experiment-family",
            fam,
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 3, proc.stderr
    assert "DATASET_SOURCE_NOT_ISS" in proc.stderr
    assert not (out_dir / "phase1_validation.md").exists()


def test_validation_runner_is_oos_lockbox_trials_tax_and_benchmarks_on_tmp_path(
    seeded_market: dict[str, int],
    app_engine: Engine,
    owner_engine: Engine,
    pf_databases: dict[str, str],
    tmp_path: Path,
) -> None:
    sys.path.insert(0, str(ROOT))
    from scripts.run_phase1_validation import ValidationRunError, run_phase1_validation

    # Test exercises the validator's `source == "ISS"` branch on a controlled temporary dataset.
    # All outputs stay inside tmp_path; repo `reports/` is never written by tests.
    root = tmp_path / "iss_branch_ds"
    export_pit_dataset(
        app_engine,
        root,
        source="ISS",
        as_of=AS_OF,
        dev_start=DEV_START,
        dev_end=DEV_END,
        lockbox_start=LB_START,
        lockbox_end=LB_END,
        macro_series_codes=["RUSFAR"],
    )
    fam = f"val_fam_{uuid4().hex[:8]}"
    out_dir = tmp_path / "val_out"

    res1 = run_phase1_validation(
        dataset_dir=root,
        database_url=pf_databases["app_sa_url"],
        out_dir=out_dir,
        experiment_family=fam,
        wf_train_size=40,
        wf_validation_size=15,
        horizon_days=5,
        embargo_days=5,
        include_lockbox=False,
    )
    assert Path(res1.report_md_path).is_relative_to(out_dir)
    md1 = Path(res1.report_md_path).read_text(encoding="utf-8")
    js1_text = Path(res1.report_json_path).read_text(encoding="utf-8")
    js1 = json.loads(js1_text)
    assert "NaN" not in js1_text and "Infinity" not in js1_text
    assert res1.verdict in ("ADMITTED", "REJECTED")
    assert "CODE_READY_WAITING_LIVE_TIME" in md1
    assert "Налоги НК РФ" in md1

    with psycopg.connect(pf_databases["app_psycopg_dsn"]) as conn:
        n_sql = fetch_n_trials(conn, fam)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, count(*) FROM experiment_trials WHERE experiment_family = %s GROUP BY status",
                (fam,),
            )
            statuses = {str(r[0]): int(r[1]) for r in cur.fetchall()}
            cur.execute(
                "SELECT count(*) FROM lockbox_openings WHERE experiment_family = %s", (fam,)
            )
            lb_open_cnt = int(cur.fetchone()[0])
            cur.execute(
                "SELECT count(*) FROM experiment_trials WHERE experiment_family = %s AND is_lockbox = TRUE",
                (fam,),
            )
            lb_trial_cnt = int(cur.fetchone()[0])

    assert res1.n_trials == n_sql
    assert statuses.get("COMPLETED") == n_sql and "RUNNING" not in statuses
    assert n_sql == len(res1.is_trial_ids) + len(res1.oos_trial_ids)
    assert lb_open_cnt == 0 and lb_trial_cnt == 0 and res1.lockbox_evaluated is False

    # Benchmarks & tax fields real and separated.
    assert js1["benchmarks"]["is_window"]["mcftr_return_bps"] is not None
    assert js1["benchmarks"]["is_window"]["rusfar_cash_yield"]["available"] is True
    assert js1["tax"]["is_primary"]["total_taxpayer_tax_after_loss_carryforward_rub"] is not None
    assert Decimal(js1["tax"]["is_primary"]["total_contribution_tax_benefit_rub"]) == Decimal("0")
    assert js1["psr_dsr_computed"] is True, (
        f"psr_dsr_note={js1['psr_dsr_note']} report={js1['report']} "
        f"tax_events={js1['tax']['is_primary']['events_processed']} "
        f"tax_closes={js1['tax']['is_primary']['closed_lots_count']}"
    )
    assert 0 < Decimal(js1["psr"]) < 1 and 0 < Decimal(js1["dsr"]) < 1

    # Lockbox single opening on first explicit include_lockbox=True.
    res2 = run_phase1_validation(
        dataset_dir=root,
        database_url=pf_databases["app_sa_url"],
        out_dir=out_dir,
        experiment_family=fam,
        wf_train_size=40,
        wf_validation_size=15,
        horizon_days=5,
        embargo_days=5,
        include_lockbox=True,
    )
    assert res2.lockbox_evaluated is True and res2.lockbox_trial_id is not None

    # Repeat lockbox run on same dataset: lockbox_openings remains exactly 1 (no re-opening).
    run_phase1_validation(
        dataset_dir=root,
        database_url=pf_databases["app_sa_url"],
        out_dir=out_dir,
        experiment_family=fam,
        wf_train_size=40,
        wf_validation_size=15,
        horizon_days=5,
        embargo_days=5,
        include_lockbox=True,
    )
    with psycopg.connect(pf_databases["app_psycopg_dsn"]) as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM lockbox_openings WHERE experiment_family = %s", (fam,))
        assert int(cur.fetchone()[0]) == 1
        cur.execute(
            "SELECT opened_at IS NOT NULL FROM lockbox_windows WHERE experiment_family = %s",
            (fam,),
        )
        assert bool(cur.fetchone()[0]) is True

    # Changed dataset_hash on already-opened lockbox -> refused.
    root2 = tmp_path / "iss_branch_ds_changed"
    export_pit_dataset(
        app_engine,
        root2,
        source="ISS",
        as_of=AS_OF + timedelta(hours=1),
        dev_start=DEV_START,
        dev_end=DEV_END,
        lockbox_start=LB_START,
        lockbox_end=LB_END,
        macro_series_codes=["RUSFAR"],
    )
    with pytest.raises(ValidationRunError) as lb_err:
        run_phase1_validation(
            dataset_dir=root2,
            database_url=pf_databases["app_sa_url"],
            out_dir=tmp_path / "val_out_changed",
            experiment_family=fam,
            wf_train_size=40,
            wf_validation_size=15,
            horizon_days=5,
            embargo_days=5,
            include_lockbox=True,
        )
    assert lb_err.value.code == "LOCKBOX_DATASET_HASH_CHANGED"

    # n_trials counts FAILED real launches too (never filters on status).
    from datetime import UTC as _UTC

    import psycopg as _psycopg

    from moex_agent.backtest.experiments import run_registered_experiment

    with _psycopg.connect(pf_databases["app_psycopg_dsn"]) as raw_conn:
        before_n = fetch_n_trials(raw_conn, fam)
        try:

            def boom() -> None:
                raise RuntimeError("simulated quant trial crash")

            run_registered_experiment(
                raw_conn,
                experiment_family=fam,
                strategy_id="baseline_pullback_trend_v1",
                code_version="0123456789abcdef",
                params={"role": "FAIL_TEST"},
                dataset_hash=manifest_hash_for_test(root),
                split="IS",
                created_by="HUMAN",
                started_at=datetime.now(_UTC),
                finished_at=lambda: datetime.now(_UTC),
                compute=boom,
            )
        except RuntimeError:
            pass
        after_n = fetch_n_trials(raw_conn, fam)
    assert after_n == before_n + 1


def manifest_hash_for_test(root: Path) -> str:
    import json as _json

    return str(_json.loads((root / "manifest.json").read_text(encoding="utf-8"))["dataset_hash"])


def test_backup_restore_real_pg_dump_pg_restore_and_cleanup_on_failure(
    app_engine: Engine,
    owner_engine: Engine,
    pf_databases: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sys.path.insert(0, str(ROOT))
    from scripts.verify_backup_restore import (
        BackupVerifyError,
        run_backup_restore_verification,
    )

    # Ensure source DB has non-trivial cash/audit/fills data (from other tests or insert own).
    from moex_agent.core.audit_store import append_audit_sqlalchemy

    with owner_engine.begin() as conn:
        append_audit_sqlalchemy(
            conn,
            event_type="backup_verify_probe",
            actor="backup-test",
            trace_id=f"bkp-{uuid4().hex[:24]}",
            payload={"probe": uuid4().hex},
            occurred_at=datetime.now(UTC),
        )

    # Pop PG_BIN_DIR to prove pg_config.BINDIR auto-discovery works on live server.
    monkeypatch.delenv("PG_BIN_DIR", raising=False)
    res = run_backup_restore_verification(pf_databases["owner_sa_url"], pg_bin_dir=None)
    assert res.alembic_version == "0001_phase0_schema"
    assert res.all_table_row_counts_match and res.public_tables_compared >= 30
    assert res.audit_chain_verified_on_restored and res.audit_log_rows > 0
    assert res.append_only_triggers_present_on_restored > 0
    assert res.temp_db_dropped and res.temp_db_absent_in_pg_database and res.dump_file_deleted
    assert res.restore_seconds > 0 and res.total_seconds > 0

    # Failure path (wrong expected revision) still drops scratch DB in finally.
    with pytest.raises(BackupVerifyError) as ferr:
        run_backup_restore_verification(
            pf_databases["owner_sa_url"], expected_revision="bogus_revision_000"
        )
    assert ferr.value.code == "ALEMBIC_REVISION_MISMATCH"

    with (
        psycopg.connect(pf_databases["owner_psycopg_dsn"], autocommit=True) as conn,
        conn.cursor() as cur,
    ):
        cur.execute("SELECT count(*) FROM pg_database WHERE datname LIKE 'moex_restore_verify_%'")
        assert int(cur.fetchone()[0]) == 0

    # Real CLI subprocess writes JSON report to tmp_path.
    cli_out = tmp_path / "backup_report.json"
    env = {
        **os.environ,
        "DATABASE_URL": pf_databases["owner_sa_url"],
        "PYTHONIOENCODING": "utf-8",
    }
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "verify_backup_restore.py"),
            "--json-out",
            str(cli_out),
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    cli_json = json.loads(cli_out.read_text(encoding="utf-8"))
    assert (
        cli_json["temp_db_dropped"] is True and cli_json["audit_chain_verified_on_restored"] is True
    )


def test_rto_measurement_real_cold_restart_process_and_cli(
    admin_db_params: dict[str, object], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sys.path.insert(0, str(ROOT))
    from scripts.measure_rto import main as rto_main
    from scripts.measure_rto import run_rto_measurement

    host = str(admin_db_params["host"])
    port = int(admin_db_params["port"])
    user = str(admin_db_params["user"])
    password = str(admin_db_params["password"])
    dbname = str(admin_db_params["dbname"])
    netloc = (
        f"{quote(user)}:{quote(password)}@{host}:{port}"
        if password
        else f"{quote(user)}@{host}:{port}"
    )
    admin_url = f"postgresql+psycopg://{netloc}/{dbname}"

    res = run_rto_measurement(
        mode="local-process", admin_database_url=admin_url, rto_limit_seconds=300.0
    )
    print(
        f"\nRTO_MEASURED mode={res.mode} rto_seconds={res.rto_seconds} "
        f"initial_cold_start_seconds={res.initial_cold_start_seconds} "
        f"rpo_lost_rows={res.rpo_lost_rows} duplicates_created={res.duplicates_created}"
    )
    assert res.mode == "local_process_not_container"
    assert res.within_rto_target and res.rto_seconds < 300.0
    assert (
        res.rpo_lost_rows == 0 and res.duplicates_created == 0 and res.duplicate_trade_id_rows == 0
    )
    assert res.audit_chain_valid_after_restart and res.audit_prefix_intact
    assert res.kill_switch_before == "HALT_NEW" and res.kill_switch_after_restart == "HALT_NEW"
    assert res.kill_switch_preserved_across_restart
    assert res.post_restart_read_endpoints_ok and res.live_trading_enabled_after_restart is False
    assert res.temp_db_dropped and res.temp_db_absent_after_cleanup
    assert res.child_processes_all_stopped

    # CLI main() writes JSON report to tmp_path and exits 0.
    out_json = tmp_path / "rto_report.json"
    monkeypatch.setenv("DATABASE_URL", admin_url)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "measure_rto.py",
            "--mode",
            "local-process",
            "--json-out",
            str(out_json),
        ],
    )
    rc = rto_main()
    assert rc == 0
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["mode"] == "local_process_not_container"
    assert payload["rpo_lost_rows"] == 0 and payload["duplicates_created"] == 0
    print(f"RTO_CLI_MEASURED rto_seconds={payload['rto_seconds']}")

    # Cluster has no leftover RTO scratch databases or roles.
    import psycopg as _psycopg

    with (
        _psycopg.connect(
            admin_url.replace("postgresql+psycopg://", "postgresql://"), autocommit=True
        ) as conn,
        conn.cursor() as cur,
    ):
        cur.execute("SELECT count(*) FROM pg_database WHERE datname LIKE 'moex_rto_%'")
        assert int(cur.fetchone()[0]) == 0
        cur.execute("SELECT count(*) FROM pg_roles WHERE rolname LIKE 'moex_rtoapp_%'")
        assert int(cur.fetchone()[0]) == 0
