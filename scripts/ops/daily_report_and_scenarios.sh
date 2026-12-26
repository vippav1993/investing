#!/usr/bin/env bash
# Scheduled analytics job on VPS (cron runs in UTC; main schedule 15:50 UTC = 18:50 MSK after main session):
#   1) sync completed MOEX ISS daily bars (equities + MCFTR + RUSFAR) into PostgreSQL (PIT available_ts <= now)
#   2) build daily paper report (JSON + Markdown) for report day in Europe/Moscow + Telegram digest
#      REPORT_DATE_MODE=today (default, post-close main-session digest) | yesterday (full closed calendar day)
#      REPORT_DATE=YYYY-MM-DD overrides both when explicitly set
#   3) deterministic rubric v2 — DISABLED BY DEFAULT (user decision: scenarios/decisions by Kimi only).
#      Set RUN_DETERMINISTIC_RUBRIC=1 explicitly to opt back in.
#   4) weekly scenario review «Что работает сейчас» in Markdown on Fridays (Europe/Moscow) or when FORCE_WEEKLY_REPORT=1
set -uo pipefail

PROJECT_DIR="${PROJECT_DIR:-/opt/investing}"
REPORTS_DIR="${REPORTS_DIR:-/opt/reports/daily}"
WEEKLY_REPORTS_DIR="${WEEKLY_REPORTS_DIR:-/opt/reports/weekly}"
PAPER_REPORT_ACCOUNT_IDS="${PAPER_REPORT_ACCOUNT_IDS:-50cf639d-5e4a-4fa5-8558-50a57f4f82b5}"
RUBRIC_TICKERS="${RUBRIC_TICKERS:-SBER,GAZP,LKOH,ROSN,GMKN,MTSS}"
RUBRIC_LIMIT="${RUBRIC_LIMIT:-3}"

cd "$PROJECT_DIR"
set -a
. ./.env
set +a

SEND_DAILY_TELEGRAM="${SEND_DAILY_TELEGRAM:-1}"
REPORT_DATE_MODE="${REPORT_DATE_MODE:-today}"
FORCE_WEEKLY_REPORT="${FORCE_WEEKLY_REPORT:-0}"
RUN_DETERMINISTIC_RUBRIC="${RUN_DETERMINISTIC_RUBRIC:-0}"

if [ -n "${REPORT_DATE:-}" ]; then
  REPORT_DAY="$REPORT_DATE"
elif [ "$REPORT_DATE_MODE" = "yesterday" ]; then
  REPORT_DAY="$(TZ=Europe/Moscow date -d 'yesterday' +%F)"
else
  REPORT_DAY="$(TZ=Europe/Moscow date +%F)"
fi

RC_ALL=0
TG_ARGS=()
if [ "$SEND_DAILY_TELEGRAM" = "1" ]; then
  TG_ARGS=(--send-telegram)
fi

echo "=== [$(date -u +%FT%TZ)] step 1/4: sync completed ISS daily bars ==="
if ! docker compose run --rm --no-deps -T app python scripts/sync_daily_iss_bars.py --tickers "$RUBRIC_TICKERS" --days-back 60 < /dev/null; then
  echo "STEP 1 FAILED (ISS daily sync)" >&2
  RC_ALL=1
fi

echo "=== [$(date -u +%FT%TZ)] step 2/4: daily paper report ($REPORT_DAY Europe/Moscow, mode=$REPORT_DATE_MODE) ==="
mkdir -p "$REPORTS_DIR"
chown 10001:10001 "$REPORTS_DIR" || RC_ALL=1
chmod 755 "$REPORTS_DIR" || RC_ALL=1
for AID in $PAPER_REPORT_ACCOUNT_IDS; do
  echo "--- report for account $AID date $REPORT_DAY ---"
  if ! docker compose run --rm --no-deps -T -v "$REPORTS_DIR:/out" app python scripts/generate_paper_report.py --account-id "$AID" --date "$REPORT_DAY" --timezone Europe/Moscow --out-dir /out "${TG_ARGS[@]}" < /dev/null; then
    echo "STEP 2 FAILED for account $AID" >&2
    RC_ALL=1
  fi
done

echo "=== [$(date -u +%FT%TZ)] step 3/4: scenario rubric check (RUN_DETERMINISTIC_RUBRIC=$RUN_DETERMINISTIC_RUBRIC) ==="
if [ "$RUN_DETERMINISTIC_RUBRIC" = "1" ]; then
  if ! docker compose run --rm --no-deps -T app python scripts/run_scenario_journal.py --mode rubric --tickers "$RUBRIC_TICKERS" --limit "$RUBRIC_LIMIT" < /dev/null; then
    echo "STEP 3 FAILED (scenario rubric)" >&2
    RC_ALL=1
  fi
else
  echo "step 3/4 skipped: automatic rubric decisions are disabled — Decision Track uses Kimi decisions only (set RUN_DETERMINISTIC_RUBRIC=1 to override)"
fi

DAY_MSK_ISO="$(TZ=Europe/Moscow date +%F)"
DOW_MSK="$(TZ=Europe/Moscow date +%u)"
if [ "$DOW_MSK" = "5" ] || [ "$FORCE_WEEKLY_REPORT" = "1" ]; then
  echo "=== [$(date -u +%FT%TZ)] step 4/4: weekly scenario review markdown ($DAY_MSK_ISO) ==="
  mkdir -p "$WEEKLY_REPORTS_DIR"
  chown 10001:10001 "$WEEKLY_REPORTS_DIR" || RC_ALL=1
  chmod 755 "$WEEKLY_REPORTS_DIR" || RC_ALL=1
  if ! docker compose run --rm --no-deps -T -v "$WEEKLY_REPORTS_DIR:/weekly_out" app python scripts/run_scenario_journal.py --mode weekly --out "/weekly_out/scenario_week_${DAY_MSK_ISO}.md" < /dev/null; then
    echo "STEP 4 FAILED (weekly scenario review)" >&2
    RC_ALL=1
  fi
else
  echo "=== step 4/4 skipped (DOW_MSK=$DOW_MSK, not Friday and FORCE_WEEKLY_REPORT=0) ==="
fi

echo "=== finished with RC_ALL=$RC_ALL at $(date -u +%FT%TZ) ==="
exit "$RC_ALL"
