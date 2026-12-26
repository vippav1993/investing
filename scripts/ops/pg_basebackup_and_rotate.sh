#!/usr/bin/env bash
# Run on VPS as root: plain-format pg_basebackup (-Fp -X stream) via local Unix socket inside db + pg_verifybackup; safe rotation.
set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-/opt/investing}"
BACKUP_ROOT="${BACKUP_ROOT:-/opt/backups/moex}"
KEEP_BASES="${KEEP_BASES:-3}"
KEEP_WAL_DAYS="${KEEP_WAL_DAYS:-7}"

cd "$PROJECT_DIR"
set -a
. ./.env
set +a

BASE_DIR="$BACKUP_ROOT/base"
WAL_DIR="$BACKUP_ROOT/wal"
PG_UID="$(docker compose exec -T db id -u postgres < /dev/null | tr -d '[:space:]')"

mkdir -p "$BASE_DIR" "$WAL_DIR"
chown "$PG_UID:$PG_UID" "$BASE_DIR" "$WAL_DIR"
chmod 755 "$BASE_DIR"
chmod 700 "$WAL_DIR"

ARCH_MODE="$(docker compose exec -T -e PGPASSWORD="$POSTGRES_PASSWORD" db psql -U "$POSTGRES_USER" -d "${POSTGRES_DB:-moex}" -At -c 'SHOW archive_mode' < /dev/null | tr -d '[:space:]')"
if [ "$ARCH_MODE" != "on" ]; then
  echo "archive_mode is '$ARCH_MODE', expected 'on' (enable WAL archiving first)" >&2
  exit 2
fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
REL_NAME="base_$STAMP"
OUT_DIR="$BASE_DIR/$REL_NAME"
case "$OUT_DIR" in
  "$BASE_DIR"/base_2*) ;;
  *) echo "unsafe OUT_DIR" >&2; exit 2 ;;
esac

DONE=0
cleanup_failed() {
  if [ "$DONE" -ne 1 ] && [ -d "$OUT_DIR" ]; then
    rm -rf "$OUT_DIR"
  fi
}
trap cleanup_failed EXIT

T0="$(date +%s.%N)"
timeout 180 docker compose exec -T -u postgres db pg_basebackup \
  -h /var/run/postgresql -U "$POSTGRES_USER" -D "/basebackup/$REL_NAME" \
  -Fp -X stream --checkpoint=fast < /dev/null
T1="$(date +%s.%N)"

test -s "$OUT_DIR/PG_VERSION"
test -s "$OUT_DIR/backup_manifest"
test -d "$OUT_DIR/pg_wal"
timeout 60 docker compose exec -T -u postgres db pg_verifybackup "/basebackup/$REL_NAME" < /dev/null >/dev/null
chmod 700 "$OUT_DIR"
chown -R "$PG_UID:$PG_UID" "$OUT_DIR"
DONE=1

SIZE_BYTES="$(du -sb "$OUT_DIR" | cut -f1)"

ls -1dt "$BASE_DIR"/base_* 2>/dev/null | tail -n "+$((KEEP_BASES + 1))" | while IFS= read -r old_dir; do
  case "$old_dir" in
    "$BASE_DIR"/base_2*) rm -rf "$old_dir" ;;
  esac
done
find "$WAL_DIR" -maxdepth 1 -type f -name '000000*' -mtime "+$KEEP_WAL_DAYS" -delete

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
