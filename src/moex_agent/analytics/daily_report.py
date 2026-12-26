"""Daily paper report builder (read-only SQL + pure math, Russian Markdown rendering).

Respects analytics isolation: NEVER imports execution/risk/oms/brokers/api/backtest.
Cash-based fees/dividends/taxes come from ``cash_ledger``; external flows
(``CASH_DEPOSIT``/``CASH_WITHDRAWAL``) are reported separately from trading results.
``risk_halt_minutes`` is computed from ``kill_switch_events`` over the exact half-open
local day ``[day_start, day_end)`` converted to UTC, merging consecutive non-NORMAL modes
(HALT_NEW -> CANCEL_ONLY is one continuous halt interval without double counting).
Missing telemetry yields ``None`` (rendered as «н/д»), never fabricated zeros.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import text

from moex_agent.analytics.serialization import api_dict, to_utc
from moex_agent.analytics.service import PostgresAnalyticsService

NonNormalMode = Literal["NORMAL", "HALT_NEW", "CANCEL_ONLY", "REDUCE_ONLY"]


class KillSwitchIntervalEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    triggered_at: datetime
    mode: NonNormalMode
    recorded_at: datetime | None = None

    @field_validator("triggered_at", "recorded_at")
    @classmethod
    def check_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("kill switch timestamps must be timezone-aware")
        return value


def _seconds_between(start: datetime, end: datetime) -> Decimal:
    delta = end - start
    return Decimal(delta.days * 86_400 + delta.seconds) + (
        Decimal(delta.microseconds) / Decimal(1_000_000)
    )


def compute_halt_intervals(
    events: Sequence[KillSwitchIntervalEvent],
    *,
    window_start: datetime,
    window_end: datetime,
) -> list[tuple[datetime, datetime]]:
    """Half-open non-NORMAL intervals intersected with [window_start, window_end)."""
    ws = to_utc(window_start)
    we = to_utc(window_end)
    if ws >= we:
        raise ValueError("window_start must be strictly before window_end")

    def sort_key(ev: KillSwitchIntervalEvent) -> tuple[datetime, datetime]:
        ts = to_utc(ev.triggered_at)
        rec = to_utc(ev.recorded_at) if ev.recorded_at is not None else ts
        return (ts, rec)

    ordered = sorted(events, key=sort_key)
    mode_at_start: NonNormalMode = "NORMAL"
    for ev in ordered:
        ts = to_utc(ev.triggered_at)
        if ts <= ws:
            mode_at_start = ev.mode
        else:
            break

    intervals: list[tuple[datetime, datetime]] = []
    open_since: datetime | None = ws if mode_at_start != "NORMAL" else None
    for ev in ordered:
        ts = to_utc(ev.triggered_at)
        if ts <= ws:
            continue
        if ts >= we:
            break
        if ev.mode == "NORMAL":
            if open_since is not None and ts > open_since:
                intervals.append((open_since, ts))
            open_since = None
        elif open_since is None:
            open_since = ts

    if open_since is not None and we > open_since:
        intervals.append((open_since, we))
    return intervals


def compute_non_normal_minutes(
    events: Sequence[KillSwitchIntervalEvent],
    *,
    window_start: datetime,
    window_end: datetime,
) -> Decimal:
    intervals = compute_halt_intervals(events, window_start=window_start, window_end=window_end)
    total_seconds = sum((_seconds_between(start, end) for start, end in intervals), Decimal("0"))
    return (total_seconds / Decimal("60")).quantize(Decimal("0.000001"))


def day_bounds_utc(report_date: date, timezone_name: str) -> tuple[datetime, datetime]:
    tz = ZoneInfo(timezone_name)
    start_local = datetime.combine(report_date, time.min, tzinfo=tz)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


UNAUTHORIZED_ORDERS_DEFINITION_RU = (
    "Число ордеров в orders (по orders.created_at внутри окна суток), у которых order_intents."
    "risk_decision_id не ссылается на одобренное risk_decisions (approved IS TRUE) либо для OPEN-ордера"
    " решение принималось при kill_switch != 'NORMAL'. В штатном контуре всегда 0."
)


async def build_daily_paper_report(
    service: PostgresAnalyticsService,
    *,
    account_id: str,
    report_date: date,
    timezone_name: str = "Europe/Moscow",
    bars_stale_after_seconds: int = 3600,
    report_telemetry_stale_after_seconds: int = 30,
) -> dict[str, Any]:
    if not account_id.strip():
        raise ValueError("account_id must be non-empty")
    if bars_stale_after_seconds <= 0 or report_telemetry_stale_after_seconds <= 0:
        raise ValueError("staleness thresholds must be > 0")

    day_start, day_end = day_bounds_utc(report_date, timezone_name)
    portfolio = await service.get_portfolio(account_id=account_id)

    day_sql = await asyncio.to_thread(
        _collect_day_sql,
        service,
        account_id,
        day_start,
        day_end,
        timezone_name,
        bars_stale_after_seconds,
        report_telemetry_stale_after_seconds,
    )
    raw = {
        **day_sql,
        "report_kind": "phase1_daily_paper_report",
        "report_version": 1,
        "account_id": account_id,
        "report_date": report_date.isoformat(),
        "timezone": timezone_name,
        "day_window_utc": {"start": day_start, "end": day_end},
        "live_trading_enabled": False,
        "nav_and_portfolio": portfolio,
        "unauthorized_orders_definition": UNAUTHORIZED_ORDERS_DEFINITION_RU,
    }
    return api_dict(raw)


def _collect_day_sql(
    service: PostgresAnalyticsService,
    account_id: str,
    day_start: datetime,
    day_end: datetime,
    timezone_name: str,
    bars_stale_after_seconds: int,
    report_telemetry_stale_after_seconds: int,
) -> dict[str, Any]:
    with service._snapshot() as (conn, snap_as_of):
        ks_row = (
            conn.execute(
                text(
                    "SELECT mode, trigger_class, trigger_code, triggered_at, cooldown_until,"
                    " last_reconcile_clean_at, state_version FROM kill_switch_state WHERE id = 1"
                )
            )
            .mappings()
            .first()
        )

        cash_rows = conn.execute(
            text(
                "SELECT entry_type, COUNT(*)::bigint AS n, COALESCE(SUM(amount_rub), 0) AS total"
                " FROM cash_ledger WHERE account_id = :a AND effective_ts >= :ws AND effective_ts < :we"
                " GROUP BY entry_type"
            ),
            {"a": account_id, "ws": day_start, "we": day_end},
        ).all()
        cash_by_type = {str(r[0]): Decimal(str(r[2])) for r in cash_rows}
        cash_counts = {str(r[0]): int(r[1]) for r in cash_rows}

        def cash_sum(entry_type: str) -> Decimal:
            return cash_by_type.get(entry_type, Decimal("0"))

        deposits = cash_sum("CASH_DEPOSIT")
        withdrawals = cash_sum("CASH_WITHDRAWAL")
        commissions_ledger = -cash_sum("COMMISSION")
        exchange_fees_ledger = -cash_sum("EXCHANGE_FEE")
        dividends_ledger = cash_sum("DIVIDEND")
        tax_ledger = -cash_sum("TAX")
        net_cash_change = sum(cash_by_type.values(), Decimal("0"))
        turnover_rub = Decimal(
            str(
                conn.execute(
                    text(
                        "SELECT COALESCE(SUM(ABS(amount_rub)), 0) FROM cash_ledger"
                        " WHERE account_id = :a AND entry_type = 'TRADE_PRINCIPAL'"
                        " AND effective_ts >= :ws AND effective_ts < :we"
                    ),
                    {"a": account_id, "ws": day_start, "we": day_end},
                ).scalar_one()
            )
        )

        fills_row = conn.execute(
            text(
                "SELECT COUNT(*)::bigint, COALESCE(SUM(commission_rub), 0)"
                " FROM fills WHERE account_id = :a AND trade_ts >= :ws AND trade_ts < :we"
            ),
            {"a": account_id, "ws": day_start, "we": day_end},
        ).one()
        non_trade_pos_rows = int(
            conn.execute(
                text(
                    "SELECT COUNT(*)::bigint FROM position_ledger"
                    " WHERE account_id = :a AND entry_type <> 'TRADE'"
                    " AND trade_ts >= :ws AND trade_ts < :we"
                ),
                {"a": account_id, "ws": day_start, "we": day_end},
            ).scalar_one()
        )

        orders_row = conn.execute(
            text(
                "SELECT COUNT(*)::bigint AS total_orders,"
                " COUNT(*) FILTER (WHERE"
                "   rd.decision_id IS NULL OR rd.approved IS DISTINCT FROM TRUE"
                "   OR (o.position_effect = 'OPEN' AND rd.kill_switch IS DISTINCT FROM 'NORMAL')"
                " )::bigint AS unauthorized_orders"
                " FROM orders o"
                " JOIN order_intents oi ON oi.intent_id = o.intent_id"
                " LEFT JOIN risk_decisions rd ON rd.decision_id = oi.risk_decision_id"
                " WHERE o.account_id = :a AND o.created_at >= :ws AND o.created_at < :we"
            ),
            {"a": account_id, "ws": day_start, "we": day_end},
        ).one()

        ks_events_rows = conn.execute(
            text(
                "SELECT triggered_at, mode, recorded_at FROM kill_switch_events"
                " WHERE triggered_at < :we ORDER BY triggered_at ASC, recorded_at ASC"
            ),
            {"we": day_end},
        ).all()
        ks_events = [
            KillSwitchIntervalEvent(triggered_at=r[0], mode=r[1], recorded_at=r[2])
            for r in ks_events_rows
        ]
        halt_intervals = compute_halt_intervals(
            ks_events, window_start=day_start, window_end=day_end
        )
        risk_halt_minutes = compute_non_normal_minutes(
            ks_events, window_start=day_start, window_end=day_end
        )
        events_in_day = [ev for ev in ks_events if day_start <= to_utc(ev.triggered_at) < day_end]

        rec_rows = conn.execute(
            text(
                "SELECT status, severity, COUNT(*)::bigint FROM reconcile_incidents"
                " WHERE account_id = :a AND detected_at >= :ws AND detected_at < :we"
                " GROUP BY status, severity"
            ),
            {"a": account_id, "ws": day_start, "we": day_end},
        ).all()
        rec_unresolved_now = int(
            conn.execute(
                text(
                    "SELECT COUNT(*)::bigint FROM reconcile_incidents"
                    " WHERE account_id = :a AND status <> 'RESOLVED'"
                ),
                {"a": account_id},
            ).scalar_one()
        )

        bars_account_last: datetime | None = conn.execute(
            text(
                "SELECT MAX(end_ts) FROM bars WHERE instrument_uid IN ("
                " SELECT DISTINCT instrument_uid FROM order_intents WHERE account_id = :a"
                " )"
            ),
            {"a": account_id},
        ).scalar_one()
        bars_all_last: datetime | None = conn.execute(
            text("SELECT MAX(end_ts) FROM bars")
        ).scalar_one()

        tel_row = conn.execute(
            text(
                "SELECT occurred_at, payload FROM audit_log"
                " WHERE event_type = 'runtime_health_snapshot' ORDER BY audit_seq DESC LIMIT 1"
            )
        ).first()

        latency_block: dict[str, Any] = {
            "order_path_latency_ms_p50": None,
            "order_path_latency_ms_p95": None,
            "order_path_latency_ms_p99": None,
            "duplicate_orders_total_from_telemetry": None,
            "telemetry_unauthorized_orders_total": None,
            "last_snapshot_occurred_at": None,
            "snapshot_age_seconds_at_eval": None,
            "telemetry_present": False,
            "telemetry_fresh_at_eval": None,
            "note": (
                "Телеметрия runtime_health_snapshot отсутствует в audit_log — значения null (не 0)."
            ),
        }
        if tel_row is not None:
            tel_ts = to_utc(tel_row[0]) if isinstance(tel_row[0], datetime) else None
            payload = tel_row[1] if isinstance(tel_row[1], Mapping) else {}
            age_dec = _seconds_between(tel_ts, snap_as_of) if tel_ts is not None else None
            latency_block = {
                "order_path_latency_ms_p50": payload.get("order_path_latency_ms_p50"),
                "order_path_latency_ms_p95": payload.get("order_path_latency_ms_p95"),
                "order_path_latency_ms_p99": payload.get("order_path_latency_ms_p99"),
                "duplicate_orders_total_from_telemetry": payload.get("duplicate_orders_total"),
                "telemetry_unauthorized_orders_total": payload.get("unauthorized_orders_total"),
                "last_snapshot_occurred_at": tel_ts,
                "snapshot_age_seconds_at_eval": age_dec,
                "telemetry_present": True,
                "telemetry_fresh_at_eval": (
                    age_dec >= Decimal("-5")
                    and age_dec <= Decimal(report_telemetry_stale_after_seconds)
                    if age_dec is not None
                    else None
                ),
                "note": "Значения взяты из последнего снапшота runtime_health_snapshot в audit_log.",
            }

        bars_age_sec = (
            _seconds_between(to_utc(bars_account_last), snap_as_of)
            if isinstance(bars_account_last, datetime)
            else None
        )
        bars_all_age_sec = (
            _seconds_between(to_utc(bars_all_last), snap_as_of)
            if isinstance(bars_all_last, datetime)
            else None
        )
        all_bars_fresh = (
            (bars_all_age_sec is not None and bars_all_age_sec <= Decimal(bars_stale_after_seconds))
            if isinstance(bars_all_last, datetime)
            else None
        )

    return {
        "generated_at": snap_as_of,
        "kill_switch_now": dict(ks_row) if ks_row is not None else None,
        "day_cash_flows_rub": {
            "basis": "cash_ledger.effective_ts внутри [day_start, day_end); суммы со знаком леджера",
            "commission_paid_positive_rub": commissions_ledger,
            "exchange_fee_paid_positive_rub": exchange_fees_ledger,
            "dividends_net_received_rub": dividends_ledger,
            "tax_posted_paid_positive_rub": tax_ledger,
            "external_deposits_rub": deposits,
            "external_withdrawals_signed_rub": withdrawals,
            "external_net_flow_rub": deposits + withdrawals,
            "turnover_principal_abs_rub": turnover_rub,
            "net_cash_change_all_entries_rub": net_cash_change,
            "entries_by_type_count": cash_counts,
            "entries_by_type_sum_signed": cash_by_type,
        },
        "day_execution": {
            "fills_count": int(fills_row[0]),
            "fills_commission_field_sum_rub": Decimal(str(fills_row[1])),
            "fills_commission_note": (
                "fills.commission_rub может быть 0 при стриме без per-trade комиссии; "
                "авторитетный расход комиссии — commission_paid_positive_rub из cash_ledger."
            ),
            "non_trade_position_ledger_entries": non_trade_pos_rows,
            "orders_created_in_day": int(orders_row[0]),
        },
        "risk": {
            "risk_halt_minutes": risk_halt_minutes,
            "risk_halt_intervals_utc": [
                {
                    "start": start,
                    "end": end,
                    "minutes": (_seconds_between(start, end) / Decimal(60)),
                }
                for start, end in halt_intervals
            ],
            "risk_halt_window_basis": f"Полуинтервал суток [{day_start.isoformat()}, {day_end.isoformat()}) ({timezone_name}); не-NORMAL режимы (HALT_NEW/CANCEL_ONLY/REDUCE_ONLY)",
            "kill_switch_events_in_day_count": len(events_in_day),
            "kill_switch_modes_in_day": sorted({ev.mode for ev in events_in_day}),
            "reconcile_incidents_detected_in_day_by_status_severity": [
                {"status": str(r[0]), "severity": str(r[1]), "count": int(r[2])} for r in rec_rows
            ],
            "reconcile_unresolved_now_for_account": rec_unresolved_now,
        },
        "unauthorized_orders_total": int(orders_row[1]),
        "bars_freshness": {
            "bars_stale_after_seconds": bars_stale_after_seconds,
            "account_instruments_last_bar_end_ts": bars_account_last,
            "account_instruments_bar_age_seconds_at_eval": bars_age_sec,
            "all_bars_last_end_ts": bars_all_last,
            "all_bars_age_seconds_at_eval": bars_all_age_sec,
            "all_bars_fresh_at_eval": all_bars_fresh,
        },
        "telemetry": latency_block,
    }


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _fmt(value: Any, suffix: str = "") -> str:
    if value is None or value == "":
        return "н/д"
    if isinstance(value, bool):
        return "да" if value else "нет"
    text_value = str(value).replace("|", "\\|").replace("\n", " ")
    return f"{text_value}{suffix}"


def _window_still_open_note(report: Mapping[str, Any]) -> str:
    win = _as_map(report.get("day_window_utc"))
    gen_raw = report.get("generated_at")
    start_raw = win.get("start")
    end_raw = win.get("end")
    if not (gen_raw and start_raw and end_raw):
        return ""
    try:
        gen = datetime.fromisoformat(str(gen_raw).replace("Z", "+00:00"))
        ws = datetime.fromisoformat(str(start_raw).replace("Z", "+00:00"))
        we = datetime.fromisoformat(str(end_raw).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if gen >= we or gen < ws:
        return ""
    return (
        "Окно суток ещё не закрыто по полуночи: сводка включает все проводки дня, которые уже прошли на момент отправки "
        "(основная сессия завершена); сделки вечерней сессии или поздние проводки до 24:00 МСК могут дополнить итог."
    )


def build_telegram_digest_ru(report: Mapping[str, Any]) -> str:
    """Plain-text Telegram digest of the daily report (no parse_mode, no buttons, no pipes)."""
    nav_and_p = _as_map(report.get("nav_and_portfolio"))
    nav = _as_map(nav_and_p.get("nav"))
    pos = _as_map(nav_and_p.get("positions"))
    cash = _as_map(report.get("day_cash_flows_rub"))
    exe = _as_map(report.get("day_execution"))
    risk = _as_map(report.get("risk"))
    ks = _as_map(report.get("kill_switch_now"))
    tca = _as_map(nav.get("tca"))

    lines = [
        f"ЕЖЕДНЕВНЫЙ PAPER-ОТЧЁТ ЗА {_fmt(report.get('report_date'))} (часовой пояс {_fmt(report.get('timezone'))})",
        f"Счёт: {_fmt(report.get('account_id'))}",
    ]
    partial_note = _window_still_open_note(report)
    if partial_note:
        lines.append(partial_note)
    lines.extend(
        [
            "",
            f"• NAV на срезе: {_fmt(nav.get('nav_rub'))} ₽ (полон: {_fmt(nav.get('nav_complete'))})",
            f"• Открыто позиций / закрыто циклов всего: {_fmt(pos.get('open_positions_count'))} / {_fmt(pos.get('closed_cycles_observed_count'))}",
            f"• Изменение кассы за день: {_fmt(cash.get('net_cash_change_all_entries_rub'))} ₽ (внешний ввод-вывод отдельно: {_fmt(cash.get('external_net_flow_rub'))} ₽)",
            f"• Комиссии брокера за день: {_fmt(cash.get('commission_paid_positive_rub'))} ₽ · оборот: {_fmt(cash.get('turnover_principal_abs_rub'))} ₽",
            f"• Исполнений (fills) за день: {_fmt(exe.get('fills_count'))} · ордеров создано: {_fmt(exe.get('orders_created_in_day'))}",
            f"• TCA среднее отклонение: {_fmt(tca.get('mean_abs_deviation_bps'))} б.п. (в пределах порога: {_fmt(tca.get('tca_within_threshold'))})",
            f"• Остановка новых входов / защиты за сутки: {_fmt(risk.get('risk_halt_minutes'))} мин · событий kill-switch: {_fmt(risk.get('kill_switch_events_in_day_count'))}",
            f"• Нерешённых инцидентов сверки сейчас: {_fmt(risk.get('reconcile_unresolved_now_for_account'))}",
            f"• Неавторизованных ордеров за день: {_fmt(report.get('unauthorized_orders_total'))} (норма — 0)",
            f"• Kill-switch сейчас: {_fmt(ks.get('mode'))} ({_fmt(ks.get('trigger_code'))})",
            "",
            "Полный отчёт сохранён на сервере в JSON и Markdown и доступен на странице /dashboard в разделе «Ежедневный отчёт по торговому дню» (с кнопками скачивания).",
        ]
    )
    return "\n".join(lines)[:3800]


def render_daily_report_markdown(report: Mapping[str, Any]) -> str:
    nav_and_p = _as_map(report.get("nav_and_portfolio"))
    nav = _as_map(nav_and_p.get("nav"))
    cash = _as_map(report.get("day_cash_flows_rub"))
    exe = _as_map(report.get("day_execution"))
    risk = _as_map(report.get("risk"))
    bars = _as_map(report.get("bars_freshness"))
    tel = _as_map(report.get("telemetry"))
    ks_now = _as_map(report.get("kill_switch_now"))
    win = _as_map(report.get("day_window_utc"))
    tca = _as_map(nav.get("tca"))

    lines = [
        f"# Ежедневный paper-отчёт — {_fmt(report.get('report_date'))} (счёт {_fmt(report.get('account_id'))})",
        "",
        f"- Часовой пояс окна: `{report.get('timezone')}`",
        f"- Окно суток UTC: `{win.get('start')}` — `{win.get('end')}` (полуинтервал `[start, end)`)",
        f"- Сформирован: `{report.get('generated_at')}`",
        f"- `live_trading_enabled`: `{report.get('live_trading_enabled')}` (боевой торговый контур выключен)",
        "",
        "## 1. Портфель, NAV и бенчмарки (на момент среза портфеля)",
        "",
        "| Показатель | Значение |",
        "|---|---|",
        f"| NAV, RUB | {_fmt(nav.get('nav_rub'))} |",
        f"| NAV полон (все марки свежие) | {_fmt(nav.get('nav_complete'))} |",
        f"| Дневной unitized NAV | {_fmt(nav.get('series_unit_nav'))} |",
        f"| MaxDD по unitized NAV | {_fmt(nav.get('maxdd_unit_nav'))} |",
        f"| Sharpe по unitized NAV | {_fmt(nav.get('sharpe_unit_nav'))} |",
        f"| Доход кэша по RUSFAR (расчёт, RUB) | {_fmt(nav.get('cash_yield_rusfar_rub'))} |",
        f"| Бенчмарк MCFTR, б.п. | {_fmt(nav.get('benchmark_mcftr_return_bps'))} |",
        f"| Открытых позиций / закрытых циклов | {_fmt(_as_map(nav_and_p.get('positions')).get('open_positions_count'))} / {_fmt(_as_map(nav_and_p.get('positions')).get('closed_cycles_observed_count'))} |",
        "",
        "## 2. Денежные потоки, комиссии, дивиденды и налоги дня (по cash_ledger)",
        "",
        "| Статья | Значение (RUB) |",
        "|---|---|",
        f"| Комиссии брокера (уплачено, положит.) | {_fmt(cash.get('commission_paid_positive_rub'))} |",
        f"| Биржевой сбор (уплачено, положит.) | {_fmt(cash.get('exchange_fee_paid_positive_rub'))} |",
        f"| Дивиденды полученные (net, по леджеру) | {_fmt(cash.get('dividends_net_received_rub'))} |",
        f"| Налоги проведённые по леджеру | {_fmt(cash.get('tax_posted_paid_positive_rub'))} |",
        f"| Внешние взносы (отдельно от PnL) | {_fmt(cash.get('external_deposits_rub'))} |",
        f"| Внешние выводы (со знаком, отдельно от PnL) | {_fmt(cash.get('external_withdrawals_signed_rub'))} |",
        f"| Чистый внешний поток | {_fmt(cash.get('external_net_flow_rub'))} |",
        f"| Оборот сделок (по principal) | {_fmt(cash.get('turnover_principal_abs_rub'))} |",
        f"| Изменение кассы за день (все проводки) | {_fmt(cash.get('net_cash_change_all_entries_rub'))} |",
        "",
        "## 3. Исполнение, TCA и налоговая оговорка",
        "",
        f"- Исполнений (fills) за день: **{_fmt(exe.get('fills_count'))}**; сумма поля `fills.commission_rub`: {_fmt(exe.get('fills_commission_field_sum_rub'))} RUB.",
        f"- Не-торговых записей в `position_ledger` за день: {_fmt(exe.get('non_trade_position_ledger_entries'))}.",
        f"- TCA complete: {_fmt(tca.get('tca_complete'))}; mean abs deviation (б.п.): {_fmt(tca.get('mean_abs_deviation_bps'))}; в пределах порога: {_fmt(tca.get('tca_within_threshold'))}.",
        "- Налоговая база по НК РФ (ФИФО, перенос убытков, ИИС, ЛДВ) считается отдельным контуром `execution/taxes.py` по налоговому периоду; в `analytics` модуль налогов не импортируется (изоляция read-only аналитики), выше приведены только фактические проводки `TAX` в леджере.",
        "",
        "## 4. Риск, kill-switch и сверка",
        "",
        "| Показатель | Значение |",
        "|---|---|",
        f"| Kill-switch сейчас | {_fmt(ks_now.get('mode'))} ({_fmt(ks_now.get('trigger_code'))}) |",
        f"| **risk_halt_minutes за сутки** | **{_fmt(risk.get('risk_halt_minutes'))}** |",
        f"| Событий kill-switch внутри суток | {_fmt(risk.get('kill_switch_events_in_day_count'))} |",
        f"| Нерешённых инцидентов сверки сейчас по счёту | {_fmt(risk.get('reconcile_unresolved_now_for_account'))} |",
        "",
        "Интервалы остановки торговли (UTC):",
    ]
    intervals_raw = risk.get("risk_halt_intervals_utc")
    if isinstance(intervals_raw, list) and intervals_raw:
        for item in intervals_raw:
            m = _as_map(item)
            lines.append(f"- `{m.get('start')}` — `{m.get('end')}` ({_fmt(m.get('minutes'))} мин)")
    else:
        lines.append("- Не-NORMAL интервалов в сутках нет (`0` минут остановки).")

    lines.extend(
        [
            "",
            "## 5. Телеметрия, свежесть баров и контроль неавторизованных ордеров",
            "",
            "| Показатель | Значение |",
            "|---|---|",
            f"| unauthorized_orders_total (SQL, точный) | **{_fmt(report.get('unauthorized_orders_total'))}** |",
            f"| Свежесть всех баров удовлетворительна | {_fmt(bars.get('all_bars_fresh_at_eval'))} (последний end_ts `{_fmt(bars.get('all_bars_last_end_ts'))}`, возраст {_fmt(bars.get('all_bars_age_seconds_at_eval'), ' с')}) |",
            f"| Телеметрия присутствует / свежа | {_fmt(tel.get('telemetry_present'))} / {_fmt(tel.get('telemetry_fresh_at_eval'))} |",
            f"| Latency ордерного пути p50/p95/p99, мс | {_fmt(tel.get('order_path_latency_ms_p50'))} / {_fmt(tel.get('order_path_latency_ms_p95'))} / {_fmt(tel.get('order_path_latency_ms_p99'))} |",
            f"| Дубли ордеров по телеметрии (duplicate_orders_total) | {_fmt(tel.get('duplicate_orders_total_from_telemetry'))} |",
            "",
            f"_{_fmt(report.get('unauthorized_orders_definition'))}_",
            "",
            f"_{_fmt(tel.get('note'))}_",
            "",
        ]
    )
    return "\n".join(lines)
