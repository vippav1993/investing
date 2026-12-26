#!/usr/bin/env bash
# Isolated PITR proof on VPS: fresh plain base backup verified by pg_verifybackup -> markers before/after T -> WAL archive replay to T in network=none container -> cleanup.
set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-/opt/investing}"
BACKUP_ROOT="${BACKUP_ROOT:-/opt/backups/moex}"

cd "$PROJECT_DIR"
set -a
. ./.env
set +a

PG_UID="$(docker compose exec -T db id -u postgres < /dev/null | tr -d '[:space:]')"
PG_IMAGE="$(docker inspect investing-db-1 --format '{{.Config.Image}}')"
ARCH_MODE="$(docker compose exec -T -e PGPASSWORD="$POSTGRES_PASSWORD" db psql -U "$POSTGRES_USER" -d "${POSTGRES_DB:-moex}" -At -c 'SHOW archive_mode' < /dev/null | tr -d '[:space:]')"
if [ "$ARCH_MODE" != "on" ]; then
  echo "archive_mode must be on for PITR drill" >&2
  exit 2
fi

TAG="$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"
PROBE_DB="moex_pitr_probe_${TAG}"
case "$PROBE_DB" in
  moex_pitr_probe_[0-9a-f]*) ;;
  *) echo "unsafe PROBE_DB" >&2; exit 2 ;;
esac

REL_BASE=".pitr_drill_${TAG}"
BASE_IN_CTR="/basebackup/${REL_BASE}"
BASE_ON_HOST="$BACKUP_ROOT/base/${REL_BASE}"
PGDATA_TMP="$(mktemp -d /tmp/moex_pitr_pgdata_XXXXXX)"
SOCK_TMP="$(mktemp -d /tmp/moex_pitr_sock_XXXXXX)"
TMP_MARK_PY="$(mktemp /tmp/moex_pitr_mark_XXXXX.py)"
CNAME="moex-pitr-drill-${TAG}"
DROP_SCRATCH="1"

psql_db() {
  local db="$1"
  shift
  docker compose exec -T -e PGPASSWORD="$POSTGRES_PASSWORD" db psql -U "$POSTGRES_USER" -d "$db" -v ON_ERROR_STOP=1 "$@" < /dev/null
}

cleanup() {
  docker rm -f "$CNAME" >/dev/null 2>&1 || true
  rm -rf "$PGDATA_TMP" "$SOCK_TMP" "$BASE_ON_HOST"
  rm -f "$TMP_MARK_PY"
  if [ "${DROP_SCRATCH:-1}" = "1" ]; then
    psql_db postgres -q -c "DROP DATABASE IF EXISTS \"$PROBE_DB\" WITH (FORCE)" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

psql_db postgres -q -c "CREATE DATABASE \"$PROBE_DB\""
psql_db "$PROBE_DB" -q -c "CREATE TABLE probe (id integer PRIMARY KEY, label text NOT NULL)" -c "INSERT INTO probe (id, label) VALUES (1, 'IN_BASE')" >/dev/null

mkdir -p "$BASE_ON_HOST"
chown "$PG_UID:$PG_UID" "$BASE_ON_HOST"
timeout 180 docker compose exec -T -u postgres db pg_basebackup \
  -h /var/run/postgresql -U "$POSTGRES_USER" -D "$BASE_IN_CTR" \
  -Fp -X stream --checkpoint=fast < /dev/null >/dev/null

timeout 60 docker compose exec -T -u postgres db pg_verifybackup "$BASE_IN_CTR" < /dev/null >/dev/null
test -s "$BASE_ON_HOST/PG_VERSION"
test -s "$BASE_ON_HOST/backup_manifest"
test -d "$BASE_ON_HOST/pg_wal"

cat > "$TMP_MARK_PY" <<'EOF'
import json
import os
import time
import psycopg

u = os.environ["POSTGRES_USER"]
p = os.environ["POSTGRES_PASSWORD"]
probe = os.environ["PROBE_DB_NAME"]
conn_kw = dict(host="db", port=5432, user=u, password=p, dbname="postgres", autocommit=True, connect_timeout=10)

with psycopg.connect(**conn_kw) as admin:
    with admin.cursor() as cur:
        cur.execute("SELECT archived_count, failed_count FROM pg_stat_archiver")
        a0, f0 = cur.fetchone()

with psycopg.connect(host="db", port=5432, user=u, password=p, dbname=probe, autocommit=True, connect_timeout=10) as conn:
    with conn.cursor() as cur:
        cur.execute("INSERT INTO probe (id, label) VALUES (10, 'BEFORE_TARGET')")
        cur.execute("SELECT clock_timestamp()::text")
        t_target = cur.fetchone()[0]
        cur.execute("SELECT pg_sleep(2)")
        cur.execute("INSERT INTO probe (id, label) VALUES (20, 'AFTER_TARGET')")
        cur.execute("SELECT clock_timestamp()::text")
        t_after = cur.fetchone()[0]
        cur.execute("SELECT pg_switch_wal()")

deadline = time.monotonic() + 25.0
while True:
    with psycopg.connect(**conn_kw) as admin:
        with admin.cursor() as cur:
            cur.execute("SELECT archived_count, failed_count FROM pg_stat_archiver")
            a1, f1 = cur.fetchone()
    if f1 != f0:
        raise RuntimeError(f"archive failures increased: {f0} -> {f1}")
    if a1 >= a0 + 1:
        break
    if time.monotonic() >= deadline:
        raise RuntimeError(f"WAL archive timeout: archived_count still {a1} (expected >= {a0 + 1})")
    time.sleep(0.5)

print(json.dumps({"t_target": t_target, "t_after": t_after, "archived_before": a0, "archived_after": a1}))
EOF
chmod 644 "$TMP_MARK_PY"
chmod 755 "$PGDATA_TMP" "$SOCK_TMP"

MARK_JSON="$(docker compose exec -T -e POSTGRES_USER="$POSTGRES_USER" -e POSTGRES_PASSWORD="$POSTGRES_PASSWORD" -e PROBE_DB_NAME="$PROBE_DB" app python - < "$TMP_MARK_PY")"
T_TARGET="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["t_target"])' "$MARK_JSON")"
T_AFTER="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["t_after"])' "$MARK_JSON")"

cp -a "$BASE_ON_HOST/." "$PGDATA_TMP/"

python3 - "$PGDATA_TMP/postgresql.auto.conf" "$T_TARGET" <<'EOF'
import sys
from pathlib import Path
path = Path(sys.argv[1])
t_target = sys.argv[2]
extra = (
    f"restore_command = 'if [ -f /wal_archive/%f.gz ]; then gunzip -c /wal_archive/%f.gz > %p; else cp /wal_archive/%f %p; fi'\n"
    f"recovery_target_time = '{t_target}'\n"
    "recovery_target_action = 'promote'\n"
    "port = 5433\n"
    "listen_addresses = ''\n"
    "unix_socket_directories = '/run/pitr_sock'\n"
)
with path.open("a", encoding="utf-8") as fh:
    fh.write("\n" + extra)
EOF

touch "$PGDATA_TMP/recovery.signal"
chown -R "$PG_UID:$PG_UID" "$PGDATA_TMP"
chown "$PG_UID:$PG_UID" "$SOCK_TMP"
chmod 700 "$PGDATA_TMP" "$SOCK_TMP"
chmod 644 "$PGDATA_TMP/postgresql.auto.conf" "$PGDATA_TMP/recovery.signal"

P_START="$(date +%s.%N)"
docker run -d --name "$CNAME" --network=none --restart=no --user "$PG_UID:$PG_UID" \
  -v "$PGDATA_TMP:/var/lib/postgresql/data" \
  -v "$BACKUP_ROOT/wal:/wal_archive:ro" \
  -v "$SOCK_TMP:/run/pitr_sock" \
  --entrypoint postgres "$PG_IMAGE" \
  -D /var/lib/postgresql/data >/dev/null

PROMOTED="false"
DEADLINE=$((SECONDS + 120))
while [ "$SECONDS" -lt "$DEADLINE" ]; do
  RUNNING="$(docker inspect -f '{{.State.Running}}' "$CNAME" 2>/dev/null || echo false)"
  if [ "$RUNNING" != "true" ]; then
    echo "drill container exited prematurely; logs:" >&2
    docker logs --tail=60 "$CNAME" >&2 || true
    exit 4
  fi
  ST="$(docker exec "$CNAME" psql -h /run/pitr_sock -p 5433 -U "$POSTGRES_USER" -d postgres -At -q -c 'SELECT pg_is_in_recovery()' 2>/dev/null || true)"
  if [ "$ST" = "f" ]; then
    PROMOTED="true"
    break
  fi
  sleep 1
done

if [ "$PROMOTED" != "true" ]; then
  echo "PITR did not reach promote within 120s; logs:" >&2
  docker logs --tail=60 "$CNAME" >&2 || true
  exit 4
fi

P_END="$(date +%s.%N)"
LABELS="$(docker exec "$CNAME" psql -h /run/pitr_sock -p 5433 -U "$POSTGRES_USER" -d "$PROBE_DB" -At -q -c 'SELECT string_agg(label, chr(44) ORDER BY id) FROM probe' | tr -d '[:space:]')"

docker rm -f "$CNAME" >/dev/null 2>&1
psql_db postgres -q -c "DROP DATABASE \"$PROBE_DB\" WITH (FORCE)"
ABSENT="$(psql_db postgres -At -q -c "SELECT count(*) FROM pg_database WHERE datname = '$PROBE_DB'" | tr -d '[:space:]')"
DROP_SCRATCH="0"
rm -rf "$PGDATA_TMP" "$SOCK_TMP" "$BASE_ON_HOST"
rm -f "$TMP_MARK_PY"

python3 - "$MARK_JSON" "$P_START" "$P_END" "$LABELS" "$ABSENT" <<'EOF'
import json, sys
m = json.loads(sys.argv[1])
p0, p1, labels, absent = sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
ok = labels == "IN_BASE,BEFORE_TARGET" and absent == "0"
print(json.dumps({
    "ok": ok,
    "mode": "pitr_pg_basebackup_plain_plus_wal_archive_recovery_target_time",
    "pitr_seconds_to_promote": round(float(p1) - float(p0), 3),
    "recovery_target_time": m["t_target"],
    "after_row_timestamp": m["t_after"],
    "archived_segments_during_marker_step": [m["archived_before"], m["archived_after"]],
    "pg_verifybackup_passed": True,
    "labels_after_pitr": labels,
    "before_target_present_after_absent": labels == "IN_BASE,BEFORE_TARGET",
    "pg_is_in_recovery_after_promote": False,
    "scratch_db_verified_absent_on_live_cluster": absent == "0",
    "drill_network": "none (unix socket only)",
    "wal_archive_mount": "read-only",
}, ensure_ascii=False))
EOF
