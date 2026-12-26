"""Measure real RTO (recovery time objective) and RPO (recovery point objective).

Modes:
- ``local-process`` (default, works on Windows without Docker):
  Creates a scratch PostgreSQL DB + non-superuser app role, runs Alembic migrations, seeds real
  orders/WAL/fills/ledger via ``PostgresWalStore`` and ``PostgresLedgerStore``, starts a real
  ``uvicorn`` child process (``moex_agent.api.main:create_app --factory``, same target as Dockerfile)
  with isolated temp cwd (no ``.env``) and ``PYTHONPATH=<repo>/src``. Waits for ``/readyz`` ready,
  writes more committed state right before failure, sets ``kill_switch='HALT_NEW'``, hard-kills
  the process (``proc.kill()``) and cold-starts a new process. RTO is wall time from kill start to
  ``/readyz`` ``ready`` on the replacement process. Verifies ``rpo_lost_rows == 0``,
  ``duplicates_created == 0``, audit hash chain valid & prefix intact, ``HALT_NEW`` NOT auto-reset,
  schema revision preserved and authenticated read endpoints working. Labels
  ``mode = "local_process_not_container"`` explicitly (NOT a container restart). Cleans up all
  child processes, file handles and scratch DB/role in ``finally``.

- ``docker-compose`` (for machines with Docker): runs ``docker compose restart <service>``
  non-destructively against an external DB (does not modify kill-switch or insert rows) and measures
  restart-to-``readyz`` time and RPO/deltas. Labels ``mode = "docker_compose_container_restart"``.
  Requires ``--existing-database-url-env`` (default env ``DATABASE_URL`` or explicit env name) and real
  ``API_TOKEN`` of the compose service in process env (used for authenticated ``/context`` check after
  restart). ``docker compose`` runs with ``cwd`` = directory of ``--compose-file`` so its ``.env`` loads.
  Never run on hosts without Docker.

Secrets are passed only via env, never in process argv or printed JSON output.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from uuid import uuid4

import httpx
import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql
from pydantic import BaseModel, ConfigDict
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.core.audit import verify_audit_chain  # noqa: E402
from moex_agent.core.determinism import deterministic_uuid  # noqa: E402
from moex_agent.core.enums import (  # noqa: E402
    AssetType,
    AutonomyLevel,
    KillSwitchMode,
    OrderSide,
    OrderStatus,
    PositionEffect,
)
from moex_agent.core.messages import (  # noqa: E402
    FillEvent,
    OrderEvent,
    OrderIntent,
    RiskDecision,
)
from moex_agent.core.signal import Direction, Signal, SignalSource  # noqa: E402
from moex_agent.core.time import SystemClock  # noqa: E402
from moex_agent.execution.ledger_store import PostgresLedgerStore  # noqa: E402
from moex_agent.execution.wal_store import PostgresWalStore  # noqa: E402
from moex_agent.risk.kernel import build_order_intent_submission  # noqa: E402
from moex_agent.risk.limits import compute_limits_sha256, default_risk_limits  # noqa: E402

EXPECTED_ALEMBIC_REVISION = "0001_phase0_schema"


class RtoMeasurementError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class DbBaseline(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    counts: dict[str, int]
    cash_sum_rub: str
    position_sum_lots: str
    audit_max_seq: int
    audit_head_hash: str | None
    kill_switch_mode: str
    alembic_version: str


class RtoMeasurementResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["local_process_not_container", "docker_compose_container_restart"]
    requested_mode: str
    rto_seconds: float
    rto_limit_seconds: float
    within_rto_target: bool
    initial_cold_start_seconds: float | None
    rpo_lost_rows: int
    duplicates_created: int
    orders_delta_after_restart: int
    fills_delta_after_restart: int
    cash_sum_delta_rub: str
    position_sum_delta_lots: str
    audit_prefix_intact: bool
    audit_chain_valid_after_restart: bool
    kill_switch_before: str
    kill_switch_after_restart: str
    kill_switch_preserved_across_restart: bool
    schema_revision_after_restart: str
    post_restart_read_endpoints_ok: bool
    live_trading_enabled_after_restart: bool
    duplicate_trade_id_rows: int
    child_processes_all_stopped: bool
    temp_db_created: bool
    temp_db_dropped: bool
    temp_db_absent_after_cleanup: bool | None
    notes: list[str]


def _to_psycopg_dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def _mask(text_value: str, secrets_values: Sequence[str]) -> str:
    out = text_value
    for s in secrets_values:
        if s:
            out = out.replace(s, "***")
    return out


def _replace_dbname_in_url(url: str, new_dbname: str) -> str:
    parts = urlsplit(_to_psycopg_dsn(url))
    return urlunsplit((parts.scheme, parts.netloc, f"/{new_dbname}", parts.query, parts.fragment))


def _public_table_counts(conn: psycopg.Connection[Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
        )
        names = [str(r[0]) for r in cur.fetchall()]
    for tbl in names:
        q = sql.SQL("SELECT count(*)::bigint FROM {}.{}").format(
            sql.Identifier("public"), sql.Identifier(tbl)
        )
        with conn.cursor() as cur:
            cur.execute(q)
            row = cur.fetchone()
        out[tbl] = int(row[0]) if row is not None else 0
    return out


def _capture_baseline(dsn: str) -> DbBaseline:
    with psycopg.connect(_to_psycopg_dsn(dsn), autocommit=True, connect_timeout=8) as conn:
        counts = _public_table_counts(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT COALESCE(SUM(amount_rub), 0)::text FROM cash_ledger")
            crow = cur.fetchone()
            cur.execute("SELECT COALESCE(SUM(qty_lots_delta), 0)::text FROM position_ledger")
            prow = cur.fetchone()
            cur.execute(
                "SELECT audit_seq, entry_hash FROM audit_log ORDER BY audit_seq DESC LIMIT 1"
            )
            arow = cur.fetchone()
            cur.execute("SELECT mode FROM kill_switch_state WHERE id = 1")
            ks_row = cur.fetchone()
            cur.execute("SELECT version_num FROM alembic_version")
            vrow = cur.fetchone()
    if crow is None or prow is None:
        raise RtoMeasurementError("LEDGER_SUM_QUERY_EMPTY", "aggregate returned no row")
    return DbBaseline(
        counts=counts,
        cash_sum_rub=format(Decimal(str(crow[0])), "f"),
        position_sum_lots=format(Decimal(str(prow[0])), "f"),
        audit_max_seq=int(arow[0]) if arow else 0,
        audit_head_hash=str(arow[1]) if arow else None,
        kill_switch_mode=str(ks_row[0]) if ks_row else "UNKNOWN",
        alembic_version=str(vrow[0]) if vrow else "",
    )


async def _seed_one_order(engine: Engine, *, tag: str, force_halt_ks: bool) -> str:
    lot_size = 10
    clock = SystemClock()
    limits = default_risk_limits()
    now = clock.now()
    account_id = f"ACC-RTO-{tag}-{uuid4().hex[:6]}"
    uid = f"uid-rto-{uuid4().hex[:16]}"
    ticker = f"R{uuid4().hex[:7].upper()}"
    signal = Signal(
        signal_id=uuid4(),
        strategy_id="rto_seed",
        code_version="0123456789abcdef",
        source=SignalSource.QUANT_RULE,
        instrument_uid=uid,
        ticker=ticker,
        class_code="TQBR",
        direction=Direction.LONG,
        horizon_seconds=3600,
        generated_at=now - timedelta(seconds=2),
        data_asof=now - timedelta(seconds=3),
        valid_until=now + timedelta(minutes=10),
        ref_price=Decimal("100"),
        max_entry_price=Decimal("101"),
        risk_budget_rub=Decimal("10000"),
        invalidation_price=Decimal("95"),
    )
    decision = RiskDecision(
        decision_id=uuid4(),
        trace_id=f"dec-{uuid4().hex}",
        signal_id=signal.signal_id,
        approved=True,
        rule_codes=[],
        qty_lots=2,
        limit_price=Decimal("100.50"),
        position_effect=PositionEffect.OPEN,
        limits_sha256=compute_limits_sha256(limits),
        state_hash="b" * 64,
        kill_switch=KillSwitchMode.NORMAL,
        autonomy=AutonomyLevel.L2,
        decided_at=now,
    )
    sub = build_order_intent_submission(
        signal, decision, account_id=account_id, asset_type=AssetType.EQUITY, position_lots=0
    )
    intent: OrderIntent = sub.intent
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type)"
                " VALUES (:uid, :t, 'TQBR', 'EQUITY') ON CONFLICT (instrument_uid) DO NOTHING"
            ),
            {"uid": uid, "t": ticker},
        )
        conn.execute(
            text(
                "INSERT INTO instrument_params_history ("
                " instrument_uid, valid_from, valid_to, lot_size, min_price_increment, currency,"
                " short_allowed, source, available_ts"
                ") VALUES (:uid, :vf, NULL, :ls, 0.01, 'RUB', FALSE, 'rto-seed', :av)"
                " ON CONFLICT DO NOTHING"
            ),
            {
                "uid": uid,
                "vf": now - timedelta(days=5),
                "av": now - timedelta(days=5),
                "ls": lot_size,
            },
        )
    wal = PostgresWalStore(engine, limits=limits, clock=clock)
    await wal.save_signal_and_decision(signal, decision)
    await wal.commit_intent(intent, decision, sub.lineage)
    order_uuid = deterministic_uuid("paper", f"order:{intent.intent_id}")
    for src, dst in (
        (OrderStatus.WAL_WRITTEN, OrderStatus.SENT),
        (OrderStatus.SENT, OrderStatus.ACKED),
    ):
        await wal.record_event(
            OrderEvent(
                event_id=uuid4(),
                trace_id=intent.trace_id,
                order_uuid=order_uuid,
                intent_id=intent.intent_id,
                idempotency_key=intent.idempotency_key,
                from_status=src,
                to_status=dst,
                account_id=account_id,
                exchange_order_id=f"RTO-{uuid4().hex[:10]}",
                event_ts=now,
                recv_ts=now,
                mono_ns=clock.monotonic_ns(),
                stream_id="rto-seed",
            )
        )
    ledger = PostgresLedgerStore(engine)
    fill = FillEvent(
        account_id=account_id,
        trade_id=f"RTOF-{uuid4().hex[:12]}",
        order_uuid=order_uuid,
        instrument_uid=uid,
        side=OrderSide.BUY,
        qty_lots=1,
        price=Decimal("100.50"),
        commission_rub=Decimal("1.25"),
        currency="RUB",
        trade_ts=now,
        settlement_date=now.date() + timedelta(days=1),
        event_ts=now,
        recv_ts=now,
        mono_ns=clock.monotonic_ns(),
        stream_id="rto-seed",
        trace_id=deterministic_uuid("oms", f"rto-fill:{intent.intent_id}").hex,
    )
    await ledger.record_fill(fill, lot_size=lot_size)
    if force_halt_ks:
        with engine.begin() as conn:
            conn.execute(text("SET LOCAL synchronous_commit = on"))
            conn.execute(
                text(
                    "UPDATE kill_switch_state SET mode='HALT_NEW', trigger_class='TECHNICAL',"
                    " trigger_code='TECH_STREAM_STALE',"
                    " cooldown_until=clock_timestamp() + interval '15 minutes',"
                    " state_version=state_version+1, updated_at=clock_timestamp() WHERE id=1"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO kill_switch_events ("
                    " kill_event_id, mode, previous_mode, reason_code, trigger_class,"
                    " triggered_at, trace_id"
                    ") VALUES (:id, 'HALT_NEW', 'NORMAL', 'TECH_STREAM_STALE', 'TECHNICAL',"
                    " clock_timestamp(), :tr)"
                ),
                {"id": uuid4(), "tr": f"rto-halt-{uuid4().hex[:12]}"},
            )
    return account_id


def _insert_cash_probe(app_sa_url: str, account_id: str) -> None:
    engine = create_engine(app_sa_url, pool_pre_ping=True)
    try:
        with engine.begin() as conn:
            conn.execute(text("SET LOCAL synchronous_commit = on"))
            conn.execute(
                text(
                    "INSERT INTO cash_ledger ("
                    " entry_id, account_id, entry_type, amount_rub, currency, settlement_date,"
                    " effective_ts, note, trace_id"
                    ") VALUES (:eid, :acc, 'CASH_DEPOSIT', 12345.67, 'RUB', :sd, :ets,"
                    " 'rto-durability-probe', :tr)"
                ),
                {
                    "eid": uuid4(),
                    "acc": account_id,
                    "sd": datetime.now(UTC).date() + timedelta(days=1),
                    "ets": datetime.now(UTC),
                    "tr": f"rto-cash-{uuid4().hex[:16]}",
                },
            )
    finally:
        engine.dispose()


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _tail_of_log(path: Path, mask_values: Sequence[str]) -> str:
    if not path.is_file():
        return "<no log file>"
    content = path.read_text(encoding="utf-8", errors="replace")
    return _mask(content[-3000:], mask_values)


def _wait_ready(
    base_url: str,
    *,
    timeout_s: float,
    t_origin: float,
    proc: subprocess.Popen[bytes] | None,
    log_path: Path,
    mask_values: Sequence[str],
) -> tuple[float, dict[str, Any]]:
    deadline = t_origin + timeout_s
    last_err = ""
    with httpx.Client(timeout=2.0, trust_env=False) as client:
        while True:
            if proc is not None and proc.poll() is not None:
                raise RtoMeasurementError(
                    "APP_PROCESS_EXITED_BEFORE_READY",
                    f"exit={proc.returncode}; log={_tail_of_log(log_path, mask_values)}",
                )
            try:
                resp = client.get(f"{base_url}/readyz")
                if resp.status_code == 200:
                    body = resp.json()
                    if isinstance(body, dict) and body.get("status") == "ready":
                        return round(time.perf_counter() - t_origin, 4), body
            except (httpx.HTTPError, ValueError) as exc:
                last_err = type(exc).__name__
            now = time.perf_counter()
            if now >= deadline:
                break
            time.sleep(min(0.05, max(0.001, deadline - now)))
    raise RtoMeasurementError(
        "READYZ_TIMEOUT",
        f"no readyz within {timeout_s}s ({last_err}); log={_tail_of_log(log_path, mask_values)}",
    )


def _check_read_endpoints(base_url: str, api_token: str) -> tuple[bool, bool]:
    with httpx.Client(timeout=5.0, trust_env=False) as client:
        try:
            h = client.get(f"{base_url}/healthz")
            ok_h = h.status_code == 200 and h.json().get("status") == "ok"
            live_flag = bool(h.json().get("live_trading_enabled", False))
            ctx = client.get(
                f"{base_url}/internal/v1/analytics/context", headers={"X-API-Key": api_token}
            )
            return (ok_h and ctx.status_code == 200, live_flag)
        except (httpx.HTTPError, ValueError):
            return (False, True)


def _spawn_uvicorn(
    *,
    port: int,
    child_env: dict[str, str],
    cwd: Path,
    log_path: Path,
    log_handles: list[Any],
) -> subprocess.Popen[bytes]:
    handle = log_path.open("wb")
    log_handles.append(handle)
    argv = [
        sys.executable,
        "-m",
        "uvicorn",
        "moex_agent.api.main:create_app",
        "--factory",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--workers",
        "1",
        "--log-level",
        "warning",
    ]
    creationflags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc = subprocess.Popen(  # noqa: S603 - fixed python -m uvicorn argv, shell=False, secrets only in env
        argv,
        cwd=str(cwd),
        env=child_env,
        stdout=handle,
        stderr=subprocess.STDOUT,
        creationflags=creationflags,
    )
    return proc


def _stop_proc(proc: subprocess.Popen[bytes] | None, timeout_s: float = 10.0) -> bool:
    if proc is None:
        return True
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                return False
    return proc.poll() is not None


def _run_alembic_on_temp_db(owner_sa_url: str, app_role: str) -> None:
    prev_db_url = os.environ.get("DATABASE_URL")
    prev_app_user = os.environ.get("APP_DB_USER")
    os.environ["DATABASE_URL"] = owner_sa_url
    os.environ["APP_DB_USER"] = app_role
    try:
        cfg = Config(str(ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(ROOT / "migrations"))
        command.upgrade(cfg, "head")
    finally:
        if prev_db_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_db_url
        if prev_app_user is None:
            os.environ.pop("APP_DB_USER", None)
        else:
            os.environ["APP_DB_USER"] = prev_app_user


def _create_scratch_db(
    admin_psycopg: str, target_db: str, app_role: str, app_password: str
) -> None:
    with (
        psycopg.connect(admin_psycopg, autocommit=True, connect_timeout=10) as admin_conn,
        admin_conn.cursor() as cur,
    ):
        cur.execute(
            sql.SQL(
                "CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}"
            ).format(sql.Identifier(app_role), sql.Literal(app_password))
        )
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target_db)))


def _drop_scratch_db_and_role(
    admin_psycopg: str, target_db: str, app_role: str
) -> tuple[bool, bool]:
    with (
        psycopg.connect(admin_psycopg, autocommit=True, connect_timeout=10) as admin_conn,
        admin_conn.cursor() as cur,
    ):
        cur.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(target_db))
        )
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (target_db,))
        absent = cur.fetchone() is None
        cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(app_role)))
    return True, absent


def _post_restart_audit_checks(app_psycopg_dsn: str, before: DbBaseline) -> tuple[bool, bool, int]:
    with (
        psycopg.connect(app_psycopg_dsn, autocommit=True, connect_timeout=8) as v_conn,
        v_conn.cursor() as cur,
    ):
        cur.execute(
            "SELECT occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash"
            " FROM audit_log ORDER BY audit_seq"
        )
        chain_rows = [
            {
                "occurred_at_iso": r[0].isoformat(),
                "actor": r[1],
                "event_type": r[2],
                "trace_id": r[3],
                "payload": r[4],
                "prev_hash": r[5],
                "entry_hash": r[6],
            }
            for r in cur.fetchall()
        ]
        cur.execute(
            "SELECT COUNT(*)::bigint FROM ("
            " SELECT account_id, trade_id FROM fills"
            " GROUP BY account_id, trade_id HAVING count(*) > 1) d"
        )
        dup_row = cur.fetchone()
        dup_trade_rows = int(dup_row[0]) if dup_row else -1
        cur.execute(
            "SELECT entry_hash FROM audit_log WHERE audit_seq = %s", (before.audit_max_seq,)
        )
        hash_at_max_row = cur.fetchone()
    try:
        verify_audit_chain(chain_rows)
        chain_valid = True
    except Exception:
        chain_valid = False
    prefix_intact = (
        hash_at_max_row is not None and str(hash_at_max_row[0]) == before.audit_head_hash
    )
    return chain_valid, prefix_intact, dup_trade_rows


def _compose_post_checks(
    before: DbBaseline, after: DbBaseline, dup_trade_ids: int
) -> dict[str, Any]:
    lost = sum(max(0, before.counts[k] - after.counts.get(k, 0)) for k in before.counts)
    orders_delta = after.counts.get("orders", 0) - before.counts.get("orders", 0)
    fills_delta = after.counts.get("fills", 0) - before.counts.get("fills", 0)
    intents_delta = after.counts.get("order_intents", 0) - before.counts.get("order_intents", 0)
    dups_created = (
        max(0, orders_delta) + max(0, fills_delta) + max(0, intents_delta) + dup_trade_ids
    )
    return {
        "rpo_lost_rows": lost,
        "duplicates_created": dups_created,
        "orders_delta": orders_delta,
        "fills_delta": fills_delta,
        "cash_delta": format(Decimal(after.cash_sum_rub) - Decimal(before.cash_sum_rub), "f"),
        "pos_delta": format(
            Decimal(after.position_sum_lots) - Decimal(before.position_sum_lots), "f"
        ),
        "ks_preserved": before.kill_switch_mode == after.kill_switch_mode,
    }


def _assert_rto_result_passes(r: RtoMeasurementResult) -> None:
    problems: list[str] = []
    if not r.within_rto_target:
        problems.append(f"rto_seconds {r.rto_seconds} >= limit {r.rto_limit_seconds}")
    if r.rpo_lost_rows != 0:
        problems.append(f"rpo_lost_rows={r.rpo_lost_rows}")
    if r.duplicates_created != 0 or r.duplicate_trade_id_rows != 0:
        problems.append(
            f"duplicates_created={r.duplicates_created} dup_trade_ids={r.duplicate_trade_id_rows}"
        )
    if Decimal(r.cash_sum_delta_rub) != 0 or Decimal(r.position_sum_delta_lots) != 0:
        problems.append("ledger sums changed across restart")
    if not r.audit_prefix_intact or not r.audit_chain_valid_after_restart:
        problems.append("audit chain/prefix broken")
    if not r.kill_switch_preserved_across_restart:
        problems.append("kill_switch changed across restart (auto-reset or lost)")
    if r.schema_revision_after_restart != EXPECTED_ALEMBIC_REVISION:
        problems.append(f"schema revision {r.schema_revision_after_restart}")
    if not r.post_restart_read_endpoints_ok or r.live_trading_enabled_after_restart:
        problems.append("post-restart read endpoints/live flag failed")
    if not r.child_processes_all_stopped:
        problems.append("child processes still running")
    if r.temp_db_created and (not r.temp_db_dropped or r.temp_db_absent_after_cleanup is not True):
        problems.append("temp DB not cleaned up")
    if problems:
        raise RtoMeasurementError("RTO_ACCEPTANCE_CHECKS_FAILED", "; ".join(problems))


def _run_docker_compose_mode(
    *,
    existing_database_url: str | None,
    compose_service: str,
    compose_file: Path | None,
    base_url: str,
    rto_limit_seconds: float,
    api_token: str,
) -> RtoMeasurementResult:
    if not existing_database_url or not existing_database_url.strip():
        raise RtoMeasurementError(
            "EXISTING_DATABASE_URL_REQUIRED",
            "docker-compose mode requires existing_database_url for RPO baseline queries",
        )
    compose_path = (compose_file or (ROOT / "docker-compose.yml")).resolve()
    d_before = _capture_baseline(existing_database_url)
    t0 = time.perf_counter()
    argv = ["docker", "compose", "-f", str(compose_path), "restart", compose_service]
    d_proc = subprocess.run(  # noqa: S603 - fixed docker compose argv, shell=False
        argv,
        cwd=str(compose_path.parent),
        capture_output=True,
        text=True,
        timeout=max(120.0, rto_limit_seconds),
        check=False,
    )
    if d_proc.returncode != 0:
        raise RtoMeasurementError(
            "DOCKER_COMPOSE_RESTART_FAILED", _mask(d_proc.stderr[-1000:], [api_token])
        )
    d_rto_seconds, _ = _wait_ready(
        base_url,
        timeout_s=rto_limit_seconds,
        t_origin=t0,
        proc=None,
        log_path=compose_path,
        mask_values=[api_token],
    )
    d_after = _capture_baseline(existing_database_url)
    read_ok, live_flag = _check_read_endpoints(base_url, api_token)
    chain_valid, prefix_intact, _dup = _post_restart_audit_checks(
        _to_psycopg_dsn(existing_database_url), d_before
    )
    d_checks = _compose_post_checks(d_before, d_after, 0)
    res = RtoMeasurementResult(
        mode="docker_compose_container_restart",
        requested_mode="docker-compose",
        rto_seconds=d_rto_seconds,
        rto_limit_seconds=rto_limit_seconds,
        within_rto_target=d_rto_seconds < rto_limit_seconds,
        initial_cold_start_seconds=None,
        rpo_lost_rows=int(d_checks["rpo_lost_rows"]),
        duplicates_created=int(d_checks["duplicates_created"]),
        orders_delta_after_restart=int(d_checks["orders_delta"]),
        fills_delta_after_restart=int(d_checks["fills_delta"]),
        cash_sum_delta_rub=str(d_checks["cash_delta"]),
        position_sum_delta_lots=str(d_checks["pos_delta"]),
        audit_prefix_intact=prefix_intact,
        audit_chain_valid_after_restart=chain_valid,
        kill_switch_before=d_before.kill_switch_mode,
        kill_switch_after_restart=d_after.kill_switch_mode,
        kill_switch_preserved_across_restart=bool(d_checks["ks_preserved"]),
        schema_revision_after_restart=d_after.alembic_version,
        post_restart_read_endpoints_ok=read_ok,
        live_trading_enabled_after_restart=live_flag,
        duplicate_trade_id_rows=0,
        child_processes_all_stopped=True,
        temp_db_created=False,
        temp_db_dropped=True,
        temp_db_absent_after_cleanup=None,
        notes=[
            "Контейнерный рестарт через docker compose restart. Запуск не менял внешний kill-switch и не вставлял строки.",
            "Целостность audit_log после рестарта проверена полной verify_audit_chain и сверкой префикса по audit_seq.",
        ],
    )
    _assert_rto_result_passes(res)
    return res


def run_rto_measurement(
    *,
    mode: Literal["local-process", "docker-compose"] = "local-process",
    admin_database_url: str | None = None,
    existing_database_url: str | None = None,
    compose_service: str = "app",
    compose_file: Path | None = None,
    base_url: str = "http://127.0.0.1:8000",
    rto_limit_seconds: float = 300.0,
) -> RtoMeasurementResult:
    if rto_limit_seconds <= 0:
        raise RtoMeasurementError("RTO_LIMIT_INVALID", "rto_limit_seconds must be > 0")

    if mode == "docker-compose":
        api_token = os.environ.get("API_TOKEN", "").strip()
        if not api_token:
            raise RtoMeasurementError(
                "API_TOKEN_REQUIRED_FOR_DOCKER_COMPOSE",
                "docker-compose mode requires real API_TOKEN of the compose service in env",
            )
        return _run_docker_compose_mode(
            existing_database_url=existing_database_url,
            compose_service=compose_service,
            compose_file=compose_file,
            base_url=base_url,
            rto_limit_seconds=rto_limit_seconds,
            api_token=api_token,
        )

    api_token = secrets.token_urlsafe(32)

    admin_url = (admin_database_url or existing_database_url or "").strip()
    if not admin_url:
        raise RtoMeasurementError(
            "ADMIN_DATABASE_URL_REQUIRED", "local-process mode requires admin_database_url"
        )
    admin_psycopg = _to_psycopg_dsn(admin_url)
    admin_parts = urlsplit(admin_psycopg)
    pg_host = admin_parts.hostname or "127.0.0.1"
    pg_port = str(admin_parts.port or 5432)
    admin_user = unquote(admin_parts.username or "")
    admin_pass = unquote(admin_parts.password or "") if admin_parts.password else ""

    suffix = secrets.token_hex(5)
    target_db = f"moex_rto_{suffix}"
    app_role = f"moex_rtoapp_{suffix}"
    app_password = secrets.token_urlsafe(24)
    for ident in (target_db, app_role):
        if not re.fullmatch(r"[a-z0-9_]{1,63}", ident):
            raise RtoMeasurementError("INTERNAL_IDENT_INVALID", ident)

    temp_created = False
    temp_dropped = False
    temp_absent: bool | None = None
    all_procs: list[subprocess.Popen[bytes]] = []
    all_handles: list[Any] = []
    seed_engine: Engine | None = None
    work_dir = Path(tempfile.mkdtemp(prefix="moex_rto_work_"))

    result_values: dict[str, Any] | None = None
    try:
        _create_scratch_db(admin_psycopg, target_db, app_role, app_password)
        temp_created = True

        target_owner_url = _replace_dbname_in_url(admin_url, target_db)
        owner_parts = urlsplit(_to_psycopg_dsn(target_owner_url))
        host_port = f"{owner_parts.hostname}:{owner_parts.port or pg_port}"
        auth_netloc = f"{quote(admin_user)}:{quote(admin_pass)}@{host_port}"
        target_owner_sa_url = urlunsplit(
            ("postgresql+psycopg", auth_netloc, owner_parts.path, "", "")
        )
        app_sa_url = (
            f"postgresql+psycopg://{app_role}:{app_password}@{pg_host}:{pg_port}/{target_db}"
        )
        app_psycopg_dsn = f"host={pg_host} port={pg_port} user={app_role} password={app_password} dbname={target_db} connect_timeout=8"

        _run_alembic_on_temp_db(target_owner_sa_url, app_role)

        seed_engine = create_engine(app_sa_url, pool_pre_ping=True)
        first_acc = asyncio.run(_seed_one_order(seed_engine, tag="pre", force_halt_ks=False))

        child_env = dict(os.environ)
        for k in ("EVENING_SESSION_ENABLED", "CAPITAL_RUB"):
            child_env.pop(k, None)
        child_env["DATABASE_URL"] = app_sa_url
        child_env["API_TOKEN"] = api_token
        child_env["APP_DB_USER"] = app_role
        child_env["TRADING_ENV"] = "paper"
        child_env["LIVE_TRADING_ACK"] = "false"
        child_env["NO_PROXY"] = "127.0.0.1,localhost"
        child_env["PYTHONIOENCODING"] = "utf-8"
        child_env["PYTHONPATH"] = str(ROOT / "src") + (
            os.pathsep + child_env["PYTHONPATH"] if child_env.get("PYTHONPATH") else ""
        )

        port = _free_loopback_port()
        loop_base_url = f"http://127.0.0.1:{port}"
        mask_values = [api_token, app_password, admin_pass]

        t_start1 = time.perf_counter()
        p1 = _spawn_uvicorn(
            port=port,
            child_env=child_env,
            cwd=work_dir,
            log_path=work_dir / "app_first.log",
            log_handles=all_handles,
        )
        all_procs.append(p1)
        initial_cold_start_s, _ = _wait_ready(
            loop_base_url,
            timeout_s=rto_limit_seconds,
            t_origin=t_start1,
            proc=p1,
            log_path=work_dir / "app_first.log",
            mask_values=mask_values,
        )
        read_ok_initial, live_flag_initial = _check_read_endpoints(loop_base_url, api_token)
        if not read_ok_initial or live_flag_initial:
            raise RtoMeasurementError(
                "PRE_RESTART_READ_CHECK_FAILED",
                f"read_ok={read_ok_initial} live={live_flag_initial}",
            )

        # Committed writes right before crash + HALT_NEW kill-switch to prove persistence.
        asyncio.run(_seed_one_order(seed_engine, tag="just_before_crash", force_halt_ks=True))
        _insert_cash_probe(app_sa_url, first_acc)
        before = _capture_baseline(app_psycopg_dsn)

        # HARD CRASH (TerminateProcess on Windows / SIGKILL on POSIX).
        t_crash_begin = time.perf_counter()
        p1.kill()
        p1.wait(timeout=15.0)
        if not _stop_proc(p1, timeout_s=1.0):
            raise RtoMeasurementError("FIRST_PROCESS_NOT_DEAD", "kill failed")

        # COLD RESTART of a brand-new process on the SAME port and DB.
        p2 = _spawn_uvicorn(
            port=port,
            child_env=child_env,
            cwd=work_dir,
            log_path=work_dir / "app_second.log",
            log_handles=all_handles,
        )
        all_procs.append(p2)
        rto_seconds, ready_body = _wait_ready(
            loop_base_url,
            timeout_s=rto_limit_seconds,
            t_origin=t_crash_begin,
            proc=p2,
            log_path=work_dir / "app_second.log",
            mask_values=mask_values,
        )
        read_ok_post, live_flag_post = _check_read_endpoints(loop_base_url, api_token)
        after = _capture_baseline(app_psycopg_dsn)
        chain_valid, prefix_intact, dup_trade_ids = _post_restart_audit_checks(
            app_psycopg_dsn, before
        )
        notes_local = [
            "Режим local_process_not_container: жёсткое убийство процесса uvicorn и холодный старт нового процесса на хосте без Docker — это НЕ перезапуск контейнера.",
            "Перед падением записан и закоммичен с synchronous_commit=on реальный ордер/fill/леджер и выставлен kill_switch=HALT_NEW; рестарт НЕ должен сбрасывать HALT_NEW.",
            "Процесс приложения работал под NOSUPERUSER ролью приложения (GRANT только Phase 0 schema).",
        ]
        if str(ready_body.get("kill_switch_mode")) != "HALT_NEW":
            notes_local.append(
                f"Внимание: readyz kill_switch_mode={ready_body.get('kill_switch_mode')} (ожидался HALT_NEW)."
            )
        result_values = {
            "rto_seconds": rto_seconds,
            "initial_cold_start_seconds": initial_cold_start_s,
            "read_ok_post": read_ok_post,
            "live_flag_post": live_flag_post,
            "before": before,
            "after": after,
            "chain_valid": chain_valid,
            "prefix_intact": prefix_intact,
            "dup_trade_ids": dup_trade_ids,
            "checks": _compose_post_checks(before, after, dup_trade_ids),
            "notes": notes_local,
        }
    finally:
        for p in all_procs:
            _stop_proc(p, timeout_s=8.0)
        for h in all_handles:
            try:
                h.close()
            except OSError:
                continue
        if seed_engine is not None:
            seed_engine.dispose()
        if temp_created:
            temp_dropped, temp_absent = _drop_scratch_db_and_role(
                admin_psycopg, target_db, app_role
            )
        shutil.rmtree(work_dir, ignore_errors=True)

    if result_values is None:
        raise RtoMeasurementError("RTO_BASELINE_MISSING", "run did not produce measurements")
    b: DbBaseline = result_values["before"]
    a: DbBaseline = result_values["after"]
    checks: dict[str, Any] = result_values["checks"]
    all_children_stopped = all(p.poll() is not None for p in all_procs)
    res = RtoMeasurementResult(
        mode="local_process_not_container",
        requested_mode=mode,
        rto_seconds=float(result_values["rto_seconds"]),
        rto_limit_seconds=rto_limit_seconds,
        within_rto_target=float(result_values["rto_seconds"]) < rto_limit_seconds,
        initial_cold_start_seconds=float(result_values["initial_cold_start_seconds"]),
        rpo_lost_rows=int(checks["rpo_lost_rows"]),
        duplicates_created=int(checks["duplicates_created"]),
        orders_delta_after_restart=int(checks["orders_delta"]),
        fills_delta_after_restart=int(checks["fills_delta"]),
        cash_sum_delta_rub=str(checks["cash_delta"]),
        position_sum_delta_lots=str(checks["pos_delta"]),
        audit_prefix_intact=bool(result_values["prefix_intact"]),
        audit_chain_valid_after_restart=bool(result_values["chain_valid"]),
        kill_switch_before=b.kill_switch_mode,
        kill_switch_after_restart=a.kill_switch_mode,
        kill_switch_preserved_across_restart=bool(checks["ks_preserved"]),
        schema_revision_after_restart=a.alembic_version,
        post_restart_read_endpoints_ok=bool(result_values["read_ok_post"]),
        live_trading_enabled_after_restart=bool(result_values["live_flag_post"]),
        duplicate_trade_id_rows=int(result_values["dup_trade_ids"]),
        child_processes_all_stopped=all_children_stopped,
        temp_db_created=True,
        temp_db_dropped=temp_dropped,
        temp_db_absent_after_cleanup=temp_absent,
        notes=list(result_values["notes"]),
    )
    _assert_rto_result_passes(res)
    return res


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Measure RTO/RPO of application cold restart")
    p.add_argument("--mode", choices=["local-process", "docker-compose"], default="local-process")
    p.add_argument("--admin-database-url-env", default="DATABASE_URL")
    p.add_argument("--existing-database-url-env", default="DATABASE_URL")
    p.add_argument("--compose-service", default="app")
    p.add_argument("--compose-file", type=Path, default=None)
    p.add_argument("--base-url", default="http://127.0.0.1:8000")
    p.add_argument("--rto-limit-seconds", type=float, default=300.0)
    p.add_argument("--json-out", type=Path, default=None)
    return p


def main() -> int:
    args = build_parser().parse_args()
    admin_url = os.environ.get(args.admin_database_url_env, "").strip() or None
    existing_url = os.environ.get(args.existing_database_url_env, "").strip() or None
    try:
        result = run_rto_measurement(
            mode=args.mode,
            admin_database_url=admin_url,
            existing_database_url=existing_url,
            compose_service=args.compose_service,
            compose_file=args.compose_file,
            base_url=args.base_url,
            rto_limit_seconds=args.rto_limit_seconds,
        )
    except (RtoMeasurementError, psycopg.Error) as exc:
        print(f"RTO MEASUREMENT FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    payload = result.model_dump(mode="json")
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
