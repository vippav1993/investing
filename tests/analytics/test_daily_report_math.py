from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from moex_agent.analytics.daily_report import (
    KillSwitchIntervalEvent,
    compute_halt_intervals,
    compute_non_normal_minutes,
    day_bounds_utc,
    render_daily_report_markdown,
)

T0 = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)
T1 = T0 + timedelta(days=1)


def _ev(
    hour_offset_minutes: float, mode: str, rec_offset_s: float = 0.0
) -> KillSwitchIntervalEvent:
    return KillSwitchIntervalEvent(
        triggered_at=T0 + timedelta(minutes=hour_offset_minutes),
        mode=mode,  # type: ignore[arg-type]
        recorded_at=T0 + timedelta(minutes=hour_offset_minutes, seconds=rec_offset_s),
    )


def test_empty_and_normal_day_have_zero_halt_minutes() -> None:
    assert compute_non_normal_minutes([], window_start=T0, window_end=T1) == Decimal("0.000000")
    events = [_ev(0, "NORMAL"), _ev(60, "NORMAL"), _ev(1500, "HALT_NEW")]
    assert compute_non_normal_minutes(events, window_start=T0, window_end=T1) == Decimal("0.000000")


def test_open_interval_before_window_and_clipping_at_end() -> None:
    events = [
        KillSwitchIntervalEvent(triggered_at=T0 - timedelta(hours=2), mode="HALT_NEW"),
        KillSwitchIntervalEvent(triggered_at=T0 + timedelta(minutes=30), mode="NORMAL"),
        KillSwitchIntervalEvent(triggered_at=T0 + timedelta(minutes=90), mode="REDUCE_ONLY"),
        KillSwitchIntervalEvent(triggered_at=T1 + timedelta(hours=1), mode="NORMAL"),
    ]
    iv = compute_halt_intervals(events, window_start=T0, window_end=T1)
    assert len(iv) == 2
    assert iv[0] == (T0, T0 + timedelta(minutes=30))
    assert iv[1] == (T0 + timedelta(minutes=90), T1)
    assert compute_non_normal_minutes(events, window_start=T0, window_end=T1) == Decimal(
        "1380.000000"
    )


def test_consecutive_non_normal_modes_are_one_continuous_interval() -> None:
    events = [
        _ev(600, "HALT_NEW"),
        _ev(615, "CANCEL_ONLY"),
        _ev(620, "HALT_NEW"),
        _ev(675, "NORMAL"),
    ]
    iv = compute_halt_intervals(events, window_start=T0, window_end=T1)
    assert iv == [(T0 + timedelta(minutes=600), T0 + timedelta(minutes=675))]
    assert compute_non_normal_minutes(events, window_start=T0, window_end=T1) == Decimal(
        "75.000000"
    )


def test_exact_window_boundaries_half_open_semantics_and_midnight_split() -> None:
    events = [
        _ev(0, "HALT_NEW"),  # exactly window_start -> counted from start
        _ev(30, "NORMAL"),
        _ev(1440, "HALT_NEW"),  # exactly window_end -> NOT in this day, starts next day
        KillSwitchIntervalEvent(triggered_at=T1 + timedelta(minutes=45), mode="NORMAL"),
    ]
    assert compute_non_normal_minutes(events, window_start=T0, window_end=T1) == Decimal(
        "30.000000"
    )
    next_end = T1 + timedelta(days=1)
    assert compute_non_normal_minutes(events, window_start=T1, window_end=next_end) == Decimal(
        "45.000000"
    )


def test_multiple_halts_and_sorting_by_recorded_at_for_equal_ts() -> None:
    events = [
        _ev(300, "HALT_NEW", rec_offset_s=2.0),
        _ev(300, "NORMAL", rec_offset_s=1.0),
        _ev(100, "HALT_NEW"),
        _ev(110, "NORMAL"),
    ]
    iv = compute_halt_intervals(events, window_start=T0, window_end=T1)
    assert len(iv) == 2
    assert iv[0] == (T0 + timedelta(minutes=100), T0 + timedelta(minutes=110))
    assert iv[1][0] == T0 + timedelta(minutes=300)
    assert compute_non_normal_minutes(events, window_start=T0, window_end=T1) == Decimal(
        "1150.000000"
    )


def test_invalid_inputs_rejected() -> None:
    with pytest.raises(ValueError):
        compute_non_normal_minutes([], window_start=T1, window_end=T0)
    with pytest.raises(ValueError):
        KillSwitchIntervalEvent(triggered_at=datetime(2026, 11, 20, 1, 0), mode="HALT_NEW")
    with pytest.raises(ValueError):
        KillSwitchIntervalEvent(triggered_at=T0, mode="BAD_MODE")  # type: ignore[arg-type]


def test_day_bounds_utc_moscow_offset() -> None:
    ws, we = day_bounds_utc(date(2026, 12, 25), "Europe/Moscow")
    assert ws == datetime(2026, 12, 24, 21, 0, tzinfo=UTC)
    assert we == datetime(2026, 12, 25, 21, 0, tzinfo=UTC)


def test_markdown_renderer_handles_none_as_na_and_escapes_pipes() -> None:
    report = {
        "report_date": "2026-11-20",
        "account_id": "ACC|1",
        "timezone": "UTC",
        "day_window_utc": {
            "start": "2026-11-20T00:00:00+00:00",
            "end": "2026-11-21T00:00:00+00:00",
        },
        "generated_at": "2026-11-21T01:00:00+00:00",
        "live_trading_enabled": False,
        "unauthorized_orders_total": 0,
        "unauthorized_orders_definition": None,
        "nav_and_portfolio": {"nav": {"nav_rub": None, "maxdd_unit_nav": None}},
        "risk": {"risk_halt_minutes": "0.000000", "risk_halt_intervals_utc": []},
        "kill_switch_now": {"mode": "NORMAL", "trigger_code": "BOOT|OK"},
    }
    md = render_daily_report_markdown(report)
    assert "н/д" in md
    assert "risk_halt_minutes" in md
    assert "BOOT\\|OK" in md
    assert "None" not in md and "undefined" not in md


def test_telegram_digest_is_plain_text_and_handles_none() -> None:
    from moex_agent.analytics.daily_report import build_telegram_digest_ru

    report = {
        "report_date": "2026-12-25",
        "timezone": "Europe/Moscow",
        "account_id": "ACC-1",
        "unauthorized_orders_total": 0,
        "nav_and_portfolio": {
            "nav": {"nav_rub": "1000000.50", "nav_complete": True},
            "positions": {"open_positions_count": 1, "closed_cycles_observed_count": 2},
        },
        "day_cash_flows_rub": {"net_cash_change_all_entries_rub": "150.25"},
        "risk": {"risk_halt_minutes": "0"},
        "kill_switch_now": {"mode": "NORMAL", "trigger_code": "OK"},
    }
    txt = build_telegram_digest_ru(report)
    assert "ЕЖЕДНЕВНЫЙ PAPER-ОТЧЁТ ЗА 2026-12-25" in txt
    assert "н/д" in txt
    assert "None" not in txt
    assert "<b>" not in txt and "inline_keyboard" not in txt
    assert "Неавторизованных ордеров" in txt
    assert len(txt) < 3800


def test_telegram_digest_marks_partial_day_window_when_sent_after_main_session() -> None:
    from moex_agent.analytics.daily_report import build_telegram_digest_ru

    base = {
        "report_date": "2026-12-28",
        "timezone": "Europe/Moscow",
        "account_id": "ACC-1",
        "unauthorized_orders_total": 0,
        "day_window_utc": {
            "start": "2026-12-27T21:00:00+00:00",
            "end": "2026-12-28T21:00:00+00:00",
        },
        "nav_and_portfolio": {"nav": {"nav_rub": "1000000"}},
    }
    partial = dict(base, generated_at="2026-12-28T15:50:00+00:00")
    txt = build_telegram_digest_ru(partial)
    assert "Окно суток ещё не закрыто по полуночи" in txt

    closed = dict(base, generated_at="2026-12-28T21:15:00+00:00")
    txt2 = build_telegram_digest_ru(closed)
    assert "Окно суток ещё не закрыто по полуночи" not in txt2
