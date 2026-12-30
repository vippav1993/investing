#!/usr/bin/env bash
# Start moex-paper-window only on MOEX main-session working days (invoked by moex-paper-window-start.timer at 09:45 MSK).
set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-/opt/investing}"
cd "$PROJECT_DIR"

if ! python3 scripts/ops/exchange_day_guard.py; then
  echo "[$(date -u +%FT%TZ)] не торговый день биржи MOEX — старт paper-окна пропущен."
  exit 0
fi

if ! sudo -n docker inspect moex-paper-window >/dev/null 2>&1; then
  echo "ОШИБКА: контейнер moex-paper-window не найден." >&2
  exit 2
fi

IS_RUNNING="$(sudo -n docker inspect -f '{{.State.Running}}' moex-paper-window < /dev/null)"
if [ "$IS_RUNNING" = "true" ]; then
  echo "[$(date -u +%FT%TZ)] moex-paper-window уже работает — повторный старт не требуется."
  exit 0
fi

sudo -n docker start moex-paper-window < /dev/null
echo "[$(date -u +%FT%TZ)] moex-paper-window запущен: $(sudo -n docker inspect -f '{{.State.Status}} running={{.State.Running}} image={{.Image}}' moex-paper-window < /dev/null)"
