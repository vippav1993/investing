"""Exchange main-session working day guard (pure stdlib — runs on VPS host python3 and Windows Python).

Single source of truth for scheduled jobs:
- Mon-Fri and not in OFFICIAL_NON_TRADING_MAIN_WEEKDAYS.
- Test asserts equality with official_moex_holiday_overrides_2026_2027() in
  moex_agent.data.corporate_calendar (official MOEX press release 25.12.2026, https://www.moex.com/n107479)
  and with build_session_settlement_map(...).is_main_session over the holiday horizon.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")

OFFICIAL_NON_TRADING_MAIN_WEEKDAYS: frozenset[date] = frozenset(
    {
        date(2026, 12, 31),  # четверг — торгов вообще нет (официальный релиз MOEX 25.12.2026)
        date(2027, 1, 1),  # пятница — торгов вообще нет
        date(2027, 1, 7),  # четверг — только ДСВД (не основная сессия), нерасчётный праздник
    }
)


def is_exchange_trading_day(day: date) -> bool:
    """True when main session trades on `day` (weekday and not official exchange holiday)."""
    return day.weekday() < 5 and day not in OFFICIAL_NON_TRADING_MAIN_WEEKDAYS


def parse_day(value: str | None) -> date:
    if value is None or not value.strip():
        from datetime import datetime

        return datetime.now(MSK).date()
    return date.fromisoformat(value.strip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check if today is a MOEX main-session trading day"
    )
    parser.add_argument(
        "--date", default=None, help="YYYY-MM-DD (default: current date in Europe/Moscow)"
    )
    parser.add_argument(
        "--quiet", action="store_true", help="Suppress JSON output (exit code only)"
    )
    args = parser.parse_args(argv)
    try:
        day = parse_day(args.date)
    except ValueError as exc:
        print(f"Некорректная дата --date: {exc}", file=sys.stderr)
        return 2
    ok = is_exchange_trading_day(day)
    if not args.quiet:
        payload = {
            "date_msk": day.isoformat(),
            "is_exchange_trading_day": ok,
            "reason_ru": (
                "Торговый день основной сессии MOEX — разрешён запуск."
                if ok
                else "Не рабочий день основной сессии MOEX (выходной или официальный праздничный день без ОС) — пропуск."
            ),
        }
        print(json.dumps(payload, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
