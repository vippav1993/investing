#!/usr/bin/env bash
# Run on VPS as root from repo root: pg_dump -Fc -> pg_restore into isolated temp DB -> verify counts/sums/audit chain -> drop temp DB -> rotate dumps.
set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-/opt/investing}"
BACKUP_ROOT="${BACKUP_ROOT:-/opt/backups/moex}"
KEEP_DUMPS="${KEEP_DUMPS:-30}"

cd "$PROJECT_DIR"
set -a
. ./.env
set +a

export PGPASSWORD="$POSTGRES_PASSWORD"
DB_USER="$POSTGRES_USER"
DB_NAME="${POSTGRES_DB:-moex}"
LOG_DIR="$BACKUP_ROOT/logical"
mkdir -p "$LOG_DIR"
chmod 700 "$BACKUP_ROOT" "$LOG_DIR"

SUFFIX="$(date -u +%Y%m%dT%H%M%SZ)_$(od -An -N3 -tx1 /dev/urandom | tr -d ' \n')"
DUMP_FILE="$LOG_DIR/moex_${SUFFIX}.dump"
TMP_DB="moex_restore_verify_$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"
case "$TMP_DB" in
  moex_restore_verify_[0-9a-f]*) ;;
  *) echo "unsafe TMP_DB name" >&2; exit 2 ;;
esac

TMP_PY="$(mktemp /tmp/moex_verify_audit_XXXX.py)"
trap 'rm -f "$TMP_PY"; if [ -n "${TMP_DB:-}" ]; then docker compose exec -T -e PGPASSWORD="$POSTGRES_PASSWORD" db psql -U "$DB_USER" -d postgres -q -c "DROP DATABASE IF EXISTS $TMP_DB WITH (FORCE)" < /dev/null >/dev/null 2>&1 || true; fi' EXIT

psql_scalar() {
  local db="$1"
  local query="$2"
  printf '%s\n' "$query" | docker compose exec -T -e PGPASSWORD="$POSTGRES_PASSWORD" db psql -U "$DB_USER" -d "$db" -At -q -v ON_ERROR_STOP=1 -f - | grep -v '^$'
}

BASELINE_SQL="SELECT version_num FROM alembic_version;
SELECT 'audit_log=' || count(*) FROM audit_log;
SELECT 'orders=' || count(*) FROM orders;
SELECT 'fills=' || count(*) FROM fills;
SELECT 'signals=' || count(*) FROM signals;
SELECT 'cash_n=' || count(*) || ',cash_sum=' || COALESCE(SUM(amount_rub), 0)::text FROM cash_ledger;
SELECT 'pos_n=' || count(*) || ',pos_sum=' || COALESCE(SUM(qty_lots_delta), 0)::text FROM position_ledger;"

SRC_BEFORE="$(psql_scalar "$DB_NAME" "$BASELINE_SQL")"
T_D0="$(date +%s.%N)"
docker compose exec -T -e PGPASSWORD="$POSTGRES_PASSWORD" db pg_dump -U "$DB_USER" -d "$DB_NAME" -Fc --no-owner < /dev/null > "$DUMP_FILE"
T_D1="$(date +%s.%N)"
DUMP_BYTES="$(stat -c %s "$DUMP_FILE")"
if [ "$DUMP_BYTES" -lt 1024 ]; then
  echo "dump too small: $DUMP_BYTES bytes" >&2
  exit 3
fi

docker compose exec -T -e PGPASSWORD="$POSTGRES_PASSWORD" db psql -U "$DB_USER" -d postgres -q -v ON_ERROR_STOP=1 \
  -c "CREATE DATABASE \"$TMP_DB\"" < /dev/null

T_R0="$(date +%s.%N)"
docker compose exec -T -e PGPASSWORD="$POSTGRES_PASSWORD" db pg_restore --exit-on-error --no-owner -U "$DB_USER" -d "$TMP_DB" < "$DUMP_FILE"
T_R1="$(date +%s.%N)"

RESTORED="$(psql_scalar "$TMP_DB" "$BASELINE_SQL")"
SRC_AFTER="$(psql_scalar "$DB_NAME" "$BASELINE_SQL")"

cat > "$TMP_PY" <<'EOF'
import json
import os
import psycopg
from moex_agent.core.audit import verify_audit_chain

dsn = os.environ["VERIFY_DSN"]
with psycopg.connect(dsn, connect_timeout=10) as conn:
    cur = conn.cursor()
    cur.execute(
        "SELECT occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash"
        " FROM audit_log ORDER BY audit_seq"
    )
    rows = [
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
    cur.execute("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")
    n_tables = int(cur.fetchone()[0])
verify_audit_chain(rows)
print(json.dumps({"audit_rows_verified": len(rows), "public_tables": n_tables}))
EOF
chmod 644 "$TMP_PY"

VERIFY_DSN="postgresql://$DB_USER:$POSTGRES_PASSWORD@db:5432/$TMP_DB"
AUDIT_JSON="$(docker compose exec -T -e VERIFY_DSN="$VERIFY_DSN" app python - < "$TMP_PY")"
rm -f "$TMP_PY"

SRC_EQUAL="false"
if [ "$SRC_BEFORE" = "$RESTORED" ]; then
  SRC_EQUAL="true"
fi
QUIESCENT_MATCH="false"
if [ "$SRC_BEFORE" = "$SRC_AFTER" ]; then
  QUIESCENT_MATCH="true"
fi

docker compose exec -T -e PGPASSWORD="$POSTGRES_PASSWORD" db psql -U "$DB_USER" -d postgres -q -v ON_ERROR_STOP=1 \
  -c "DROP DATABASE \"$TMP_DB\" WITH (FORCE)" < /dev/null
ABSENT_COUNT="$(psql_scalar postgres "SELECT count(*) FROM pg_database WHERE datname = '$TMP_DB'")"
TMP_DB=""

ls -1t "$LOG_DIR"/moex_*.dump 2>/dev/null | tail -n "+$((KEEP_DUMPS + 1))" | while IFS= read -r old; do
  case "$old" in
    "$LOG_DIR"/moex_*.dump) rm -f "$old" ;;
  esac
done

python3 - "$DUMP_FILE" "$DUMP_BYTES" "$T_D0" "$T_D1" "$T_R0" "$T_R1" "$SRC_EQUAL" "$QUIESCENT_MATCH" "$ABSENT_COUNT" "$AUDIT_JSON" <<'EOF'
import json, sys
dump_file, size, d0, d1, r0, r1, eq, qm, absent, audit = sys.argv[1:11]
print(json.dumps({
    "ok": bool(eq == "true" and qm == "true" and absent == "0"),
    "mode": "pg_dump_fc_restore_verify_on_isolated_temp_db",
    "dump_file": dump_file,
    "dump_bytes": int(size),
    "dump_seconds": round(float(d1) - float(d0), 3),
    "restore_seconds": round(float(r1) - float(r0), 3),
    "counts_and_sums_match_dump_time_source": eq == "true",
    "source_unchanged_during_window": qm == "true",
    "temp_db_verified_absent": absent == "0",
    "audit_check": json.loads(audit),
}, ensure_ascii=False))
EOF
