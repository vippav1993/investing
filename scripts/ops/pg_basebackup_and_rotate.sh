#!/usr/bin/env bash
# Run on VPS as root: plain-format pg_basebackup (-Fp -X stream) via local Unix socket inside db + pg_verifybackup; safe rotation.
# Rotation and free-space checks run before pg_basebackup with explicit stderr logging so failures never pass silently.
set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-/opt/investing}"
BACKUP_ROOT="${BACKUP_ROOT:-/opt/backups/moex}"
KEEP_BASES="${KEEP_BASES:-3}"
KEEP_WAL_DAYS="${KEEP_WAL_DAYS:-2}"
MIN_FREE_MB="${MIN_FREE_MB:-600}"

log_ts() {
  echo "[$(date -u +%FT%TZ)] $*"
}

cd "$PROJECT_DIR"
set -a
. ./.env
set +a

log_ts "pg_basebackup job starting (KEEP_BASES=$KEEP_BASES, KEEP_WAL_DAYS=$KEEP_WAL_DAYS, MIN_FREE_MB=$MIN_FREE_MB)"

BASE_DIR="$BACKUP_ROOT/base"
WAL_DIR="$BACKUP_ROOT/wal"
PG_UID="$(docker compose exec -T db id -u postgres < /dev/null | tr -d '[:space:]')"

mkdir -p "$BASE_DIR" "$WAL_DIR"
chown "$PG_UID:$PG_UID" "$BASE_DIR" "$WAL_DIR"
chmod 755 "$BASE_DIR"
chmod 700 "$WAL_DIR"

# Rotate old WAL and stale atomic-copy temp files BEFORE backup (never rely on a successful backup to free space).
WAL_MINUTES="$((KEEP_WAL_DAYS * 1440))"
find "$WAL_DIR" -maxdepth 1 -type f -name '000000*' -mmin "+$WAL_MINUTES" -delete
find "$WAL_DIR" -maxdepth 1 -type f -name '.*.tmp' -mmin +60 -delete
log_ts "WAL archive rotation done (older than ${KEEP_WAL_DAYS}d / ${WAL_MINUTES}m removed)"

FREE_MB="$(df -Pm "$BASE_DIR" | tail -n 1 | awk '{print $4}')"
if ! [[ "$FREE_MB" =~ ^[0-9]+$ ]] || [ "$FREE_MB" -lt "$MIN_FREE_MB" ]; then
  log_ts "ERROR: insufficient free space on $BASE_DIR filesystem: free=${FREE_MB}MB, required>=${MIN_FREE_MB}MB" >&2
  exit 2
fi

ARCH_MODE="$(docker compose exec -T -e PGPASSWORD="$POSTGRES_PASSWORD" db psql -U "$POSTGRES_USER" -d "${POSTGRES_DB:-moex}" -At -c 'SHOW archive_mode' < /dev/null | tr -d '[:space:]')"
if [ "$ARCH_MODE" != "on" ]; then
  log_ts "ERROR: archive_mode is '$ARCH_MODE', expected 'on' (enable WAL archiving first)" >&2
  exit 2
fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
REL_NAME="base_$STAMP"
OUT_DIR="$BASE_DIR/$REL_NAME"
case "$OUT_DIR" in
  "$BASE_DIR"/base_2*) ;;
  *) log_ts "ERROR: unsafe OUT_DIR $OUT_DIR" >&2; exit 2 ;;
esac

DONE=0
cleanup_failed() {
  if [ "$DONE" -ne 1 ] && [ -d "$OUT_DIR" ]; then
    log_ts "ERROR: removing incomplete base backup dir $OUT_DIR" >&2
    rm -rf "$OUT_DIR"
  fi
}
trap cleanup_failed EXIT

log_ts "starting pg_basebackup -> $OUT_DIR (free=${FREE_MB}MB)"
T0="$(date +%s.%N)"
if ! timeout 180 docker compose exec -T -u postgres db pg_basebackup \
  -h /var/run/postgresql -U "$POSTGRES_USER" -D "/basebackup/$REL_NAME" \
  -Fp -X stream --checkpoint=fast < /dev/null; then
  log_ts "ERROR: pg_basebackup exited non-zero" >&2
  exit 1
fi
T1="$(date +%s.%N)"
log_ts "pg_basebackup finished in $(python3 -c "print(round($T1 - $T0, 2))")s; verifying files and manifest"

if [ ! -s "$OUT_DIR/PG_VERSION" ]; then
  log_ts "ERROR: missing or empty $OUT_DIR/PG_VERSION on host" >&2
  exit 1
fi
if [ ! -s "$OUT_DIR/backup_manifest" ]; then
  log_ts "ERROR: missing or empty $OUT_DIR/backup_manifest on host" >&2
  exit 1
fi
if [ ! -d "$OUT_DIR/pg_wal" ]; then
  log_ts "ERROR: missing $OUT_DIR/pg_wal directory on host" >&2
  exit 1
fi

if ! timeout 60 docker compose exec -T -u postgres db pg_verifybackup "/basebackup/$REL_NAME" < /dev/null >/dev/null; then
  log_ts "ERROR: pg_verifybackup failed for $REL_NAME" >&2
  exit 1
fi
chmod 700 "$OUT_DIR"
chown -R "$PG_UID:$PG_UID" "$OUT_DIR"
DONE=1

SIZE_BYTES="$(du -sb "$OUT_DIR" | cut -f1)"

ls -1dt "$BASE_DIR"/base_* 2>/dev/null | tail -n "+$((KEEP_BASES + 1))" | while IFS= read -r old_dir; do
  case "$old_dir" in
    "$BASE_DIR"/base_2*) log_ts "rotating out old base backup $old_dir"; rm -rf "$old_dir" ;;
  esac
done

log_ts "pg_basebackup job succeeded"
python3 - "$OUT_DIR" "$T0" "$T1" "$SIZE_BYTES" <<'EOF'
import json, sys
print(json.dumps({
    "ok": True,
    "mode": "pg_basebackup_Fp_X_stream_plus_pg_verifybackup",
    "base_dir": sys.argv[1],
    "size_bytes": int(sys.argv[4]),
    "duration_seconds": round(float(sys.argv[3]) - float(sys.argv[2]), 3),
    "pg_verifybackup_passed": True,
}, ensure_ascii=False))
EOF
