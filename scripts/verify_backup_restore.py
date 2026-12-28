"""Verify PostgreSQL backup/restore with real pg_dump -Fc and pg_restore into a scratch DB.

Flow:
1. ``pg_dump --format=custom --no-owner`` of source DB into a temporary directory.
2. ``CREATE DATABASE moex_restore_verify_<hex>`` on the same cluster (admin DSN from env).
3. ``pg_restore --no-owner --exit-on-error`` into that fresh database (schema comes purely from backup).
4. Verify on the restored DB:
   - ``alembic_version.version_num == expected_revision`` (0001_phase0_schema);
   - exact row counts of ALL public tables match source;
   - exact SUM(amount_rub) of cash_ledger and SUM(qty_lots_delta) of position_ledger match;
   - full append-only audit hash chain ``verify_audit_chain`` passes on restored rows and
     head entry_hash matches source; append-only triggers exist in restored DB.
5. Always (``finally``) drop scratch DB ``WITH (FORCE)`` and verify via ``pg_database`` that it is gone;
   temporary dump file removed with TemporaryDirectory (verified absent).

Password is NEVER passed in argv or printed: it is passed to pg_dump/pg_restore only via PGPASSWORD
env and masked out of any stderr text on errors. TLS settings of DSN are respected (no verify=False).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import psycopg
from psycopg import sql
from pydantic import BaseModel, ConfigDict

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.core.audit import verify_audit_chain  # noqa: E402

EXPECTED_ALEMBIC_REVISION = "0001_phase0_schema"
_SAFE_DB_IDENT = re.compile(r"^[a-z0-9_]{1,63}$")


class BackupVerifyError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class BackupRestoreVerificationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_dbname: str
    target_dbname: str
    alembic_version: str
    public_tables_compared: int
    all_table_row_counts_match: bool
    cash_ledger_count: int
    cash_ledger_sum_amount_rub: str
    position_ledger_count: int
    position_ledger_sum_qty_lots: str
    audit_log_rows: int
    audit_head_hash: str | None
    audit_chain_verified_on_restored: bool
    append_only_triggers_present_on_restored: int
    dump_seconds: float
    create_db_seconds: float
    restore_seconds: float
    verify_seconds: float
    total_seconds: float
    temp_db_dropped: bool
    temp_db_absent_in_pg_database: bool
    dump_file_deleted: bool
    binary_paths: dict[str, str]


def _to_psycopg_dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def _mask(text_value: str, password: str) -> str:
    return text_value.replace(password, "***") if password else text_value


def _is_script_shim(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(2) == b"#!"
    except OSError:
        return False


def _find_binary(name: str, pg_bin_dir: Path | None) -> Path:
    candidates: list[Path] = []
    if pg_bin_dir is not None:
        candidates.extend([pg_bin_dir / f"{name}.exe", pg_bin_dir / name])
    for c in candidates:
        if c.is_file():
            return c.resolve()
    found = shutil.which(name)
    if found:
        first = Path(found).resolve()
        if first.is_file() and not _is_script_shim(first):
            return first
        # Debian/Ubuntu /usr/bin/pg_dump can be a perl pg_wrapper shim with no matching client
        # package installed. Prefer a real binary elsewhere in PATH before using a shim.
        for d in os.get_exec_path():
            for fname in (f"{name}.exe", name):
                cand = Path(d) / fname
                if cand.is_file() and not _is_script_shim(cand):
                    return cand.resolve()
        if first.is_file():
            return first
    raise BackupVerifyError(
        "PG_BINARY_NOT_FOUND",
        f"{name} not found in PG_BIN_DIR ({pg_bin_dir}) or PATH; pass --pg-bin-dir",
    )


def _run_client(
    argv: list[str], *, env: dict[str, str], password: str, timeout_s: float, label: str
) -> None:
    try:
        proc = subprocess.run(  # noqa: S603 - argv[0] is resolved absolute binary path, shell=False, no secrets in argv
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise BackupVerifyError(f"{label}_TIMEOUT", f"exceeded {timeout_s}s") from None
    if proc.returncode != 0:
        tail = _mask((proc.stderr or proc.stdout or "").strip()[-1500:], password)
        raise BackupVerifyError(f"{label}_FAILED", f"exit={proc.returncode}: {tail}")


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
        out[tbl] = int(row[0]) if row is not None else -1
    return out


def _ledger_sums(conn: psycopg.Connection[Any]) -> tuple[int, Decimal, int, Decimal]:
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*)::bigint, COALESCE(SUM(amount_rub), 0)::text FROM cash_ledger")
        cash_row = cur.fetchone()
        cur.execute(
            "SELECT COUNT(*)::bigint, COALESCE(SUM(qty_lots_delta), 0)::text FROM position_ledger"
        )
        pos_row = cur.fetchone()
    assert_rows = cash_row is not None and pos_row is not None
    if not assert_rows or cash_row is None or pos_row is None:
        raise BackupVerifyError("LEDGER_SUM_QUERY_EMPTY", "aggregate query returned no row")
    return (
        int(cash_row[0]),
        Decimal(str(cash_row[1])),
        int(pos_row[0]),
        Decimal(str(pos_row[1])),
    )


def _audit_rows(conn: psycopg.Connection[Any]) -> tuple[int, str | None, list[dict[str, Any]]]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash"
            " FROM audit_log ORDER BY audit_seq"
        )
        raw_rows = cur.fetchall()
    dict_rows: list[dict[str, Any]] = [
        {
            "occurred_at_iso": r[0].isoformat(),
            "actor": r[1],
            "event_type": r[2],
            "trace_id": r[3],
            "payload": r[4],
            "prev_hash": r[5],
            "entry_hash": r[6],
        }
        for r in raw_rows
    ]
    head = str(dict_rows[-1]["entry_hash"]) if dict_rows else None
    return len(dict_rows), head, dict_rows


def run_backup_restore_verification(
    admin_database_url: str,
    *,
    pg_bin_dir: Path | None = None,
    expected_revision: str = EXPECTED_ALEMBIC_REVISION,
    dump_timeout_s: float = 300.0,
    restore_timeout_s: float = 600.0,
) -> BackupRestoreVerificationResult:
    if not admin_database_url.strip():
        raise BackupVerifyError("ADMIN_DSN_EMPTY", "database URL must be non-empty")
    pg_bin = (
        pg_bin_dir
        if pg_bin_dir is not None
        else (Path(os.environ["PG_BIN_DIR"]) if os.environ.get("PG_BIN_DIR") else None)
    )
    server_bin_dir: Path | None = None
    try:
        with psycopg.connect(
            _to_psycopg_dsn(admin_database_url), autocommit=True, connect_timeout=8
        ) as bin_conn:
            brow = bin_conn.execute(
                "SELECT setting FROM pg_config WHERE name = 'BINDIR'"
            ).fetchone()
        if brow is not None:
            server_bin_dir = Path(str(brow[0]))
    except Exception:
        server_bin_dir = None

    preferred = pg_bin if pg_bin is not None else server_bin_dir
    try:
        pg_dump_bin = str(_find_binary("pg_dump", preferred))
        pg_restore_bin = str(_find_binary("pg_restore", preferred))
    except BackupVerifyError:
        if server_bin_dir is None or server_bin_dir == preferred:
            raise
        pg_dump_bin = str(_find_binary("pg_dump", server_bin_dir))
        pg_restore_bin = str(_find_binary("pg_restore", server_bin_dir))

    dsn = _to_psycopg_dsn(admin_database_url)
    parts = urlsplit(dsn)
    if parts.scheme not in ("postgresql", "postgres"):
        raise BackupVerifyError("ADMIN_DSN_SCHEME_INVALID", parts.scheme)
    host = parts.hostname or "127.0.0.1"
    port = str(parts.port or 5432)
    user = unquote(parts.username or "")
    password = unquote(parts.password or "") if parts.password else ""
    source_dbname = unquote((parts.path or "").lstrip("/"))
    if not user or not source_dbname or "/" in source_dbname:
        raise BackupVerifyError("ADMIN_DSN_PARSE_INVALID", "user or source dbname missing/invalid")

    child_env = dict(os.environ)
    child_env["PGCLIENTENCODING"] = "UTF8"
    if password:
        child_env["PGPASSWORD"] = password
    else:
        child_env.pop("PGPASSWORD", None)

    target_db = f"moex_restore_verify_{secrets.token_hex(5)}"
    if not _SAFE_DB_IDENT.fullmatch(target_db):
        raise BackupVerifyError("INTERNAL_TARGET_DB_IDENT_INVALID")

    admin_conn: psycopg.Connection[Any] | None = None
    src_conn: psycopg.Connection[Any] | None = None
    tgt_conn: psycopg.Connection[Any] | None = None
    created_db = False
    temp_db_dropped = False
    temp_db_absent = False
    dump_file_deleted = False

    t_total_start = time.perf_counter()
    dump_seconds = 0.0
    create_db_seconds = 0.0
    restore_seconds = 0.0
    verify_seconds = 0.0
    result_fields: dict[str, Any] = {}

    try:
        import tempfile

        with tempfile.TemporaryDirectory(prefix="moex_pg_backup_") as tmp_dir:
            dump_path = Path(tmp_dir) / "backup.dump"
            t0 = time.perf_counter()
            _run_client(
                [
                    pg_dump_bin,
                    "--format=custom",
                    "--no-owner",
                    f"--file={dump_path}",
                    f"--host={host}",
                    f"--port={port}",
                    f"--username={user}",
                    "--dbname",
                    source_dbname,
                ],
                env=child_env,
                password=password,
                timeout_s=dump_timeout_s,
                label="PG_DUMP",
            )
            dump_seconds = round(time.perf_counter() - t0, 4)

            admin_conn = psycopg.connect(dsn, autocommit=True, connect_timeout=10)
            t0 = time.perf_counter()
            with admin_conn.cursor() as cur:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target_db)))
            created_db = True
            create_db_seconds = round(time.perf_counter() - t0, 4)

            t0 = time.perf_counter()
            _run_client(
                [
                    pg_restore_bin,
                    "--no-owner",
                    "--exit-on-error",
                    f"--host={host}",
                    f"--port={port}",
                    f"--username={user}",
                    "--dbname",
                    target_db,
                    str(dump_path),
                ],
                env=child_env,
                password=password,
                timeout_s=restore_timeout_s,
                label="PG_RESTORE",
            )
            restore_seconds = round(time.perf_counter() - t0, 4)

            t0 = time.perf_counter()
            src_conn = psycopg.connect(dsn, autocommit=True, connect_timeout=10)
            tgt_dsn = _replace_dbname_in_dsn(dsn, target_db)
            tgt_conn = psycopg.connect(tgt_dsn, autocommit=True, connect_timeout=10)

            with src_conn.cursor() as cur:
                cur.execute("SELECT version_num FROM alembic_version")
                src_ver_row = cur.fetchone()
            with tgt_conn.cursor() as cur:
                cur.execute("SELECT version_num FROM alembic_version")
                tgt_ver_row = cur.fetchone()
            src_ver = str(src_ver_row[0]) if src_ver_row else ""
            tgt_ver = str(tgt_ver_row[0]) if tgt_ver_row else ""
            if tgt_ver != expected_revision or src_ver != expected_revision:
                raise BackupVerifyError(
                    "ALEMBIC_REVISION_MISMATCH",
                    f"source={src_ver!r} target={tgt_ver!r} expected={expected_revision!r}",
                )

            src_counts = _public_table_counts(src_conn)
            tgt_counts = _public_table_counts(tgt_conn)
            if src_counts != tgt_counts:
                diff_keys = [
                    k
                    for k in sorted(set(src_counts) | set(tgt_counts))
                    if src_counts.get(k) != tgt_counts.get(k)
                ][:20]
                raise BackupVerifyError(
                    "TABLE_ROW_COUNT_MISMATCH",
                    f"mismatching tables sample: {diff_keys}",
                )

            src_cash_n, src_cash_sum, src_pos_n, src_pos_sum = _ledger_sums(src_conn)
            tgt_cash_n, tgt_cash_sum, tgt_pos_n, tgt_pos_sum = _ledger_sums(tgt_conn)
            if (src_cash_n, src_cash_sum, src_pos_n, src_pos_sum) != (
                tgt_cash_n,
                tgt_cash_sum,
                tgt_pos_n,
                tgt_pos_sum,
            ):
                raise BackupVerifyError(
                    "LEDGER_SUMS_MISMATCH", "cash/position sums differ after restore"
                )

            src_a_n, src_a_head, _src_a_rows = _audit_rows(src_conn)
            tgt_a_n, tgt_a_head, tgt_a_dicts = _audit_rows(tgt_conn)
            if (src_a_n, src_a_head) != (tgt_a_n, tgt_a_head):
                raise BackupVerifyError(
                    "AUDIT_HEAD_MISMATCH", "audit row count or head hash differs"
                )
            try:
                verify_audit_chain(tgt_a_dicts)
            except Exception as exc:
                raise BackupVerifyError(
                    "RESTORED_AUDIT_CHAIN_INVALID", f"{type(exc).__name__}: {exc}"
                ) from exc

            with tgt_conn.cursor() as cur:
                cur.execute(
                    "SELECT count(*)::bigint FROM pg_trigger"
                    " WHERE tgname LIKE 'trg_append_only_%' AND NOT tgisinternal"
                )
                trg_row = cur.fetchone()
            trg_count = int(trg_row[0]) if trg_row else 0
            if trg_count == 0:
                raise BackupVerifyError("RESTORED_TRIGGERS_MISSING", "append-only triggers absent")

            verify_seconds = round(time.perf_counter() - t0, 4)
            result_fields = {
                "source_dbname": source_dbname,
                "target_dbname": target_db,
                "alembic_version": tgt_ver,
                "public_tables_compared": len(src_counts),
                "all_table_row_counts_match": True,
                "cash_ledger_count": tgt_cash_n,
                "cash_ledger_sum_amount_rub": format(tgt_cash_sum, "f"),
                "position_ledger_count": tgt_pos_n,
                "position_ledger_sum_qty_lots": format(tgt_pos_sum, "f"),
                "audit_log_rows": tgt_a_n,
                "audit_head_hash": tgt_a_head,
                "audit_chain_verified_on_restored": True,
                "append_only_triggers_present_on_restored": trg_count,
            }

            tgt_conn.close()
            tgt_conn = None
            src_conn.close()
            src_conn = None

        dump_file_deleted = not Path(tmp_dir).exists()
    finally:
        for conn in (tgt_conn, src_conn):
            if conn is not None and not conn.closed:
                conn.close()
        try:
            if admin_conn is None or admin_conn.closed:
                admin_conn = psycopg.connect(dsn, autocommit=True, connect_timeout=10)
            if created_db:
                with admin_conn.cursor() as cur:
                    cur.execute(
                        sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                            sql.Identifier(target_db)
                        )
                    )
                temp_db_dropped = True
            with admin_conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (target_db,))
                temp_db_absent = cur.fetchone() is None
            if created_db and (not temp_db_dropped or not temp_db_absent):
                raise BackupVerifyError("TEMP_DB_STILL_PRESENT", target_db)
        finally:
            if admin_conn is not None and not admin_conn.closed:
                admin_conn.close()

    total_seconds = round(time.perf_counter() - t_total_start, 4)
    return BackupRestoreVerificationResult(
        **result_fields,
        dump_seconds=dump_seconds,
        create_db_seconds=create_db_seconds,
        restore_seconds=restore_seconds,
        verify_seconds=verify_seconds,
        total_seconds=total_seconds,
        temp_db_dropped=temp_db_dropped,
        temp_db_absent_in_pg_database=temp_db_absent,
        dump_file_deleted=dump_file_deleted,
        binary_paths={"pg_dump": pg_dump_bin, "pg_restore": pg_restore_bin},
    )


def _replace_dbname_in_dsn(dsn: str, new_dbname: str) -> str:
    parts = urlsplit(dsn)
    netloc = parts.netloc
    new_url = parts._replace(path=f"/{new_dbname}", netloc=netloc).geturl()
    return new_url


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Verify pg_dump/pg_restore backup integrity")
    p.add_argument("--database-url-env", default="DATABASE_URL")
    p.add_argument("--pg-bin-dir", type=Path, default=None)
    p.add_argument("--json-out", type=Path, default=None)
    p.add_argument("--expected-revision", default=EXPECTED_ALEMBIC_REVISION)
    return p


def main() -> int:
    args = build_parser().parse_args()
    dsn = os.environ.get(args.database_url_env, "").strip()
    if not dsn:
        print(f"DSN не задан в переменной окружения {args.database_url_env}.", file=sys.stderr)
        return 2
    try:
        result = run_backup_restore_verification(
            dsn, pg_bin_dir=args.pg_bin_dir, expected_revision=args.expected_revision
        )
    except (BackupVerifyError, psycopg.Error) as exc:
        print(f"BACKUP VERIFY FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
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
