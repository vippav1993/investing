#!/usr/bin/env bash
# Gracefully stop moex-paper-window via SIGINT (KeyboardInterrupt -> clean summary JSON) at 19:10 MSK on MOEX working days.
set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-/opt/investing}"
cd "$PROJECT_DIR"

if ! python3 scripts/ops/exchange_day_guard.py; then
  echo "[$(date -u +%FT%TZ)] не торговый день биржи MOEX — таймер остановки пропускает."
  exit 0
fi

if ! sudo -n docker inspect moex-paper-window >/dev/null 2>&1; then
  echo "moex-paper-window не найден — останавливать нечего."
  exit 0
fi

IS_RUNNING="$(sudo -n docker inspect -f '{{.State.Running}}' moex-paper-window < /dev/null)"
if [ "$IS_RUNNING" != "true" ]; then
  echo "[$(date -u +%FT%TZ)] moex-paper-window уже остановлен — ничего не делаем."
  exit 0
fi

sudo -n docker stop --signal=INT --timeout=30 moex-paper-window < /dev/null
echo "[$(date -u +%FT%TZ)] мягкая остановка выполнена: $(sudo -n docker inspect -f '{{.State.Status}} running={{.State.Running}} exitCode={{.State.ExitCode}}' moex-paper-window < /dev/null)"
