#!/usr/bin/env bash
# Scheduled analytics job on VPS (cron runs in UTC; main schedule 16:25 UTC = 19:25 MSK after MOEX clearing 18:50-19:05
# and conservative bar availability 19:15 MSK so append-only bars carry final main-session close):
#   1) sync completed MOEX ISS daily bars (equities top-100 by official ADV20 session=3 + MCFTR + RUSFAR)
#   1b) sync corporate actions (ISS splits + T-Invest dividends, PIT factors)
#   1c) sync MOEX sector index compositions (ISS analytics -> index_constituents_history append-only)
#   1d) sync MOEX official exchange notices 35d backfill (ISS /sitenews -> documents append-only)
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
TRIO_CFG_HOST="$PROJECT_DIR/config/sandbox_three_accounts.json"
TRIO_REPORT_ENABLED=0
if [ -f "$TRIO_CFG_HOST" ]; then
  TRIO_REPORT_ENABLED=1
  if [ -z "${PAPER_REPORT_ACCOUNT_IDS:-}" ]; then
    AUTO_TRIO_IDS="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1], encoding="utf-8")); print(" ".join(str(b["account_id"]) for b in d.get("bindings", [])))' "$TRIO_CFG_HOST" 2>/dev/null || true)"
    if [ -n "$AUTO_TRIO_IDS" ]; then
      PAPER_REPORT_ACCOUNT_IDS="$AUTO_TRIO_IDS"
    fi
  fi
fi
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
# Wide market monitoring universe: top-100 pure MOEX company shares (INSTRID='EQIN', SECTYPE in 1/2, dedup by ISIN)
# by official day turnover VALUE (session=3) ADV20 over fixed last 20 completed official trading dates (>=15 active days).
# Explicit list is added by union for continuity; --top-eqin 100 selects exact top-100 and records MOEX_EQIN_TOP100 snapshot.
# 420 calendar days (~285 trading bars) provide warmup for SMA200, mom_126 and Ichimoku(9,26,52) (% stocks above MA200).
MONITOR_TICKERS="${MONITOR_TICKERS:-GAZP,SBER,LKOH,YDEX,T,VKCO,PLZL,NVTK,OZON,VTBR,SMLT,ROSN,GMKN,X5,TATN,CNRU,MGNT,ALRS,SNGSP,MAGN,AFLT,CHMF,POSI,TRNFP,RUAL,AFKS,NLMK,SVCB,MOEX,PHOR,SBERP,MTSS,IRAO,SPBE,HYDR,SNGS,TATNP,HEAD,DOMRF,FIXR,SIBN,RAGR,MTLR,TRMK,FLOT,RTKM,LSRG,FEES,FESH,WUSH,SOFL,SGZH,ASTR,RNFT,LENT,VSEH,IVAT,DELI,BSPB,ENPG,SELG,CBOM,UPRO,BELU,RENI,MDMG,PRMD,UGLD,BANEP,SFIN,OZPH,MBNK,AQUA,UWGN,RASP,MTLRP,DATA,BAZA,MVID,GLRX,NMTP,LSNGP,MSNG,RTKMP,BTBR,ETLN,UNAC,MRKC,IRKT,MRKV,MSRS,MRKP,MGKL,DIAS,MRKU,TGKA,LEAS,GEMC,KMAZ,BANE}"
TOP_EQIN_N="${TOP_EQIN_N:-100}"
MONITOR_DAYS_BACK="${MONITOR_DAYS_BACK:-420}"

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

echo "=== [$(date -u +%FT%TZ)] step 1/4: sync completed ISS daily bars (top-${TOP_EQIN_N} EQIN universe, ${MONITOR_DAYS_BACK}d) ==="
if ! docker compose run --rm --no-deps -T app python scripts/sync_daily_iss_bars.py --tickers "$MONITOR_TICKERS" --top-eqin "$TOP_EQIN_N" --days-back "$MONITOR_DAYS_BACK" < /dev/null; then
  echo "STEP 1 FAILED (ISS daily sync)" >&2
  RC_ALL=1
fi

echo "=== [$(date -u +%FT%TZ)] step 1b/4: sync corporate actions (splits ISS + dividends T-Invest read-only, PIT price factors) ==="
if ! docker compose run --rm --no-deps -T app python scripts/sync_corporate_actions.py < /dev/null; then
  echo "STEP 1b FAILED (corporate actions sync)" >&2
  RC_ALL=1
fi

echo "=== [$(date -u +%FT%TZ)] step 1c/4: sync MOEX sector index members (ISS analytics) ==="
if ! docker compose run --rm --no-deps -T app python scripts/sync_moex_sectors.py < /dev/null; then
  echo "STEP 1c FAILED (MOEX sectors sync)" >&2
  RC_ALL=1
fi

echo "=== [$(date -u +%FT%TZ)] step 1d/4: sync MOEX official exchange notices (ISS /sitenews) ==="
if ! docker compose run --rm --no-deps -T app python scripts/sync_moex_exchange_measures.py --list-days-back 35 --max-bodies 600 < /dev/null; then
  echo "STEP 1d FAILED (MOEX exchange notices sync)" >&2
  RC_ALL=1
fi

echo "=== [$(date -u +%FT%TZ)] step 2/4: daily paper report ($REPORT_DAY Europe/Moscow, mode=$REPORT_DATE_MODE, TRIO_REPORT_ENABLED=$TRIO_REPORT_ENABLED) ==="
mkdir -p "$REPORTS_DIR"
chown 10001:10001 "$REPORTS_DIR" || RC_ALL=1
chmod 755 "$REPORTS_DIR" || RC_ALL=1
PER_ACCOUNT_TG=()
if [ "$TRIO_REPORT_ENABLED" = "1" ]; then
  # Individual per-account JSON/MD files are saved for audit, Telegram receives ONE consolidated trio digest.
  PER_ACCOUNT_TG=()
  echo "Trio mode: per-account Telegram digests suppressed; consolidated trio digest will be sent once."
else
  PER_ACCOUNT_TG=("${TG_ARGS[@]}")
fi
for AID in $PAPER_REPORT_ACCOUNT_IDS; do
  echo "--- report for account $AID date $REPORT_DAY ---"
  if ! docker compose run --rm --no-deps -T -v "$REPORTS_DIR:/out" app python scripts/generate_paper_report.py --account-id "$AID" --date "$REPORT_DAY" --timezone Europe/Moscow --out-dir /out "${PER_ACCOUNT_TG[@]}" < /dev/null; then
    echo "STEP 2 individual report failed for account $AID" >&2
    if [ "$TRIO_REPORT_ENABLED" != "1" ]; then
      RC_ALL=1
    fi
  fi
done

if [ "$TRIO_REPORT_ENABLED" = "1" ]; then
  echo "=== step 2b/4: consolidated 3-strategy trio report (JSON+MD+Telegram) ==="
  TRIO_TG_ARGS=()
  if [ "$SEND_DAILY_TELEGRAM" = "1" ]; then
    TRIO_TG_ARGS=(--send-telegram)
  fi
  if ! docker compose run --rm --no-deps -T -v "$REPORTS_DIR:/out" -v "$TRIO_CFG_HOST:/app/config/sandbox_three_accounts.json:ro" app python scripts/build_strategy_trio_report.py --accounts-config /app/config/sandbox_three_accounts.json --date "$REPORT_DAY" --timezone Europe/Moscow --out-dir /out "${TRIO_TG_ARGS[@]}" < /dev/null; then
    echo "STEP 2b FAILED (trio consolidated report / Telegram digest)" >&2
    RC_ALL=1
  fi
fi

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
