"""Orchestration of quant terminal payloads over a preloaded read-only bundle.

Builders accept `bundle` (plain dict) so unit tests can pass synthetic bundles without a DB.
All heavy SQL loading is centralized in `load_quant_bundle` (cached ~10s in API app.state).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Connection

from moex_agent.analytics.l2_quant import (
    ExitEvalFactory,
    compute_l2_from_parts,
    compute_risk_reject_counterfactual,
)
from moex_agent.analytics.portfolio_quant import (
    compute_account_reconciliation,
    compute_beta_series,
    compute_exposure_and_open_risk,
    compute_strategy_correlations_and_mcr,
    compute_stress_tests,
)
from moex_agent.analytics.quant_cycles import (
    PHASE_LABELS_RU,
    build_phase_heatmap,
    build_slice_rows,
    simulate_trailing_1r_on_cycle,
    summarize_enriched_cycles,
)
from moex_agent.analytics.quant_loaders import (
    compute_daily_mtm_equity_curves,
    load_daily_bars_map,
    load_enriched_all,
    load_kernel_risk_limits_snapshot,
    load_latest_s0_snapshot,
    load_main_trading_dates,
    load_telemetry_health,
    load_trials_summary,
)
from moex_agent.analytics.quant_regime import (
    compute_breadth_from_5m,
    compute_market_regime_from_daily,
)
from moex_agent.analytics.quant_stats import (
    ZERO,
    maturity_badge,
    money_str,
)
from moex_agent.analytics.service import PostgresAnalyticsService
from moex_agent.analytics.strategy_trio_report import (
    build_strategy_trio_report,
    load_universe_summary_from_audit,
)
from moex_agent.research.evolution_policy import (
    STAGE_LABELS_RU,
    STAGES,
    evaluate_hard_kill_switch,
    evaluate_stage_gate,
    project_weights_with_hysteresis,
    regime_weight_tilt,
)

MSK = ZoneInfo("Europe/Moscow")
V3_TICKER_RISK_PCT = Decimal("0.6")
V3_PORTFOLIO_RISK_PCT = Decimal("2.0")


def _d(v: Any) -> Decimal:
    if v is None:
        return ZERO
    return v if isinstance(v, Decimal) else Decimal(str(v))


def _public_cycle(c: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in c.items() if not str(k).startswith("_")}


def _latest_code_version(conn: Connection, sid: str) -> str | None:
    val = conn.execute(
        text(
            "SELECT code_version FROM signals WHERE strategy_id = :s"
            " AND code_version <> 'autostop-trio-v1' ORDER BY generated_at DESC LIMIT 1"
        ),
        {"s": sid},
    ).scalar_one_or_none()
    return str(val) if val is not None else None


def _build_health_block(
    conn: Connection, as_of: datetime, telemetry: Mapping[str, Any]
) -> dict[str, Any]:
    now_msk = as_of.astimezone(MSK)
    ks_mode = str(
        conn.execute(text("SELECT mode FROM kill_switch_state WHERE id = 1")).scalar_one_or_none()
        or "UNKNOWN"
    )
    unresolved_inc = int(
        conn.execute(
            text("SELECT count(*)::bigint FROM reconcile_incidents WHERE status <> 'RESOLVED'")
        ).scalar_one()
    )
    last_bar_end = conn.execute(
        text("SELECT MAX(end_ts) FROM bars WHERE timeframe = '5m'")
    ).scalar_one_or_none()
    last_bar_iso = last_bar_end.isoformat() if isinstance(last_bar_end, datetime) else None
    last_bar_age = (
        round(max(0.0, (as_of - last_bar_end.astimezone(UTC)).total_seconds()), 1)
        if isinstance(last_bar_end, datetime)
        else None
    )

    cal_row = (
        conn.execute(
            text(
                "SELECT is_trading_day FROM session_calendar"
                " WHERE session_profile = 'main' AND trade_session_date = :d"
                " ORDER BY available_ts DESC LIMIT 1"
            ),
            {"d": now_msk.date()},
        )
        .mappings()
        .first()
    )
    is_td = bool(cal_row["is_trading_day"]) if cal_row is not None else (now_msk.weekday() < 5)
    t_now = now_msk.time()
    in_window_hours = is_td and time(9, 45) <= t_now <= time(19, 10)

    trio_services = [
        s
        for s in telemetry.get("services", [])
        if str(s.get("source_service") or "").startswith("trio-svc-")
    ]
    hb_ages = [
        float(s["heartbeat_age_seconds"])
        for s in trio_services
        if s.get("heartbeat_age_seconds") is not None
    ]
    worst_hb_age = max(hb_ages) if hb_ages else None
    last_hb_at = max((str(s["last_heartbeat_at"]) for s in trio_services), default=None)

    stale_banner: str | None = None
    if worst_hb_age is not None and worst_hb_age <= 45.0:
        agent_state = "RUNNING"
        agent_label = f"Контур трио активен (heartbeat {int(worst_hb_age)} с назад)"
        stale = False
    elif in_window_hours:
        agent_state = "STALE_IN_SESSION"
        agent_label = (
            f"Данные не обновляются в торговое окно: последний heartbeat {int(worst_hb_age)} с назад"
            if worst_hb_age is not None
            else "Данные не обновляются в торговое окно: heartbeat трио отсутствует"
        )
        stale = True
        stale_banner = (
            f"Данные не обновляются, время снимка БД: {now_msk.strftime('%H:%M:%S')} МСК. "
            "Сейчас окно торговли песочницы (09:45–19:10 МСК рабочего дня), но heartbeat стратегий старше 45 с — "
            "это отличается от «сигналов просто нет». Проверьте moex-paper-window и kill-switch."
        )
    else:
        agent_state = "SCHEDULED_STOPPED"
        reason_ru = (
            "сегодня неторговый день основной сессии по календарю MOEX"
            if not is_td
            else "вне окна торговли песочницы (09:45–19:10 МСК)"
        )
        agent_label = f"Окно песочницы остановлено штатно ({reason_ru})"
        stale = False

    return {
        "as_of_db": as_of.isoformat(),
        "as_of_msk_label": now_msk.strftime("%Y-%m-%d %H:%M:%S МСК"),
        "kill_switch_mode": ks_mode,
        "kill_switch_normal": ks_mode == "NORMAL",
        "unresolved_reconcile_incidents": unresolved_inc,
        "agent_state": agent_state,
        "agent_label_ru": agent_label,
        "stale": stale,
        "stale_banner_ru": stale_banner,
        "outside_window_note_ru": (
            f"{agent_label}. Последний heartbeat: {last_hb_at or 'не найден в audit_log'}; "
            f"последний 5m бар в БД: {last_bar_iso or 'нет'} — отсутствие новых сделок ночью не выдаётся за «стратегия работает и ищет входы»."
            if agent_state == "SCHEDULED_STOPPED"
            else None
        ),
        "is_trading_day_msk": is_td,
        "in_paper_window_hours": in_window_hours,
        "trio_heartbeat_worst_age_seconds": worst_hb_age,
        "trio_last_heartbeat_at": last_hb_at,
        "last_5m_bar_end": last_bar_iso,
        "last_5m_bar_age_seconds": last_bar_age,
        "telemetry_services": telemetry.get("services", [])[:6],
        "sandbox_badge": "ПЕСОЧНИЦА",
    }


def load_quant_bundle(
    conn: Connection,
    service: PostgresAnalyticsService,
    bindings: Sequence[Mapping[str, Any]],
    *,
    initial_cash_rub: Decimal,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    ctx = load_enriched_all(conn, service, bindings, initial_cash_rub=initial_cash_rub, as_of=as_of)
    as_of_dt = datetime.fromisoformat(str(ctx["as_of"])).astimezone(UTC)
    uni = load_universe_summary_from_audit(conn)
    trio_rep = build_strategy_trio_report(
        conn,
        bindings=bindings,
        report_date=as_of_dt.astimezone(MSK).date(),
        timezone_name="Europe/Moscow",
        universe_summary=uni,
        now_utc=as_of_dt,
    )
    trio_by_sid = {str(s["strategy_id"]): s for s in trio_rep.get("strategies", [])}
    for sc in ctx["strategies"]:
        sid = str(sc["strategy_id"])
        sc["trio_summary"] = trio_by_sid.get(sid, {})
        sc["current_code_version"] = _latest_code_version(conn, sid)
        sc["reconciliation"] = compute_account_reconciliation(sc)

    trials = load_trials_summary(conn)
    trading_dates = load_main_trading_dates(conn, as_of_dt)
    daily_mtm = compute_daily_mtm_equity_curves(
        conn,
        ctx["strategies"],
        ctx["bars_map"],
        ctx["session_close_by_date"],
        as_of_dt,
        trading_dates,
    )
    kernel_limits = load_kernel_risk_limits_snapshot()
    s0_snapshot = load_latest_s0_snapshot(conn)
    telemetry = load_telemetry_health(conn, as_of_dt)
    health = _build_health_block(conn, as_of_dt, telemetry)

    from moex_agent.analytics.l2_quant import load_l2_source_data

    sids = [str(b["strategy_id"]) for b in bindings]
    l2_source = load_l2_source_data(conn, trio_strategy_ids=sids, now=as_of_dt)

    held_uids = sorted(
        {str(p["instrument_uid"]) for sc in ctx["strategies"] for p in sc["open_positions"]}
    )
    asset_daily_bars = load_daily_bars_map(conn, held_uids, as_of_dt, limit_per_uid=90)
    mcftr_for_beta = [
        {**b, "trade_date": b["start_ts"].astimezone(MSK).date().isoformat()}
        for b in ctx["daily_bars"]
        if isinstance(b.get("start_ts"), datetime)
    ]

    comm_rows = (
        conn.execute(
            text(
                "SELECT instrument_uid, qty_lots, price, commission_rub FROM fills"
                " WHERE account_id IN :aids"
            ).bindparams(bindparam("aids", expanding=True)),
            {"aids": [str(b["account_id"]) for b in bindings]},
        )
        .mappings()
        .all()
    )
    lot_map = ctx.get("lot_size_by_uid") or {}
    tot_comm = ZERO
    tot_princ = ZERO
    for cr in comm_rows:
        ls = int(lot_map.get(str(cr["instrument_uid"]), 1))
        tot_comm += _d(cr["commission_rub"])
        tot_princ += _d(cr["price"]) * Decimal(int(cr["qty_lots"]) * ls)
    avg_comm_bps = (tot_comm / tot_princ * Decimal("10000")) if tot_princ > 0 else None

    cycles_by_nonce: dict[str, list[dict[str, Any]]] = {}
    for sc in ctx["strategies"]:
        for c in sc["enriched_cycles"]:
            l2 = c.get("l2")
            if isinstance(l2, Mapping) and l2.get("nonce"):
                nc = str(l2["nonce"])
                cycles_by_nonce.setdefault(nc, []).append(
                    {
                        "cycle_id": c["cycle_id"],
                        "status": c["status"],
                        "net_pnl_rub": c["net_pnl_rub"],
                        "r_multiple": c["r_multiple"],
                        "closed_at": c["closed_at"],
                        "ticker": c["ticker"],
                    }
                )

    astop_rows = conn.execute(
        text(
            "SELECT occurred_at, payload->>'strategy_id' AS sid, payload->>'ticker' AS tkr"
            " FROM audit_log WHERE event_type = 'auto_protective_stop_executed'"
            " ORDER BY occurred_at DESC LIMIT 200"
        )
    ).fetchall()
    autostop_markers = [
        {
            "ts": r[0].isoformat() if isinstance(r[0], datetime) else str(r[0]),
            "kind": "autostop",
            "label_ru": f"Автостоп {r[2] or ''} ({r[1] or ''})",
        }
        for r in astop_rows
    ]

    return {
        "chart_autostop_markers": autostop_markers,
        "as_of": ctx["as_of"],
        "as_of_dt": as_of_dt,
        "initial_cash_rub": initial_cash_rub,
        "strategies": ctx["strategies"],
        "bars_map": ctx["bars_map"],
        "daily_bars": ctx["daily_bars"],
        "mcftr_for_beta": mcftr_for_beta,
        "sector_map": ctx["sector_map"],
        "session_close_by_date": ctx["session_close_by_date"],
        "lot_size_by_uid": lot_map,
        "trials": trials,
        "trading_dates": trading_dates,
        "daily_mtm": daily_mtm,
        "kernel_limits": kernel_limits,
        "s0_snapshot": s0_snapshot,
        "health": health,
        "l2_source": l2_source,
        "asset_daily_bars": asset_daily_bars,
        "avg_comm_bps_per_side": avg_comm_bps,
        "cycles_by_nonce": cycles_by_nonce,
        "universe_summary": uni,
        "trio_combined": trio_rep.get("combined", {}),
    }


def _period_filter(
    cycles: Sequence[Mapping[str, Any]], period: str, today_msk: Any
) -> list[Mapping[str, Any]]:
    if period == "all":
        return list(cycles)
    if period == "day":
        return [c for c in cycles if str(c.get("closed_date_msk") or "") == today_msk.isoformat()]
    days_back = 6 if period == "week" else 29
    start_d = (today_msk - timedelta(days=days_back)).isoformat()
    return [c for c in cycles if str(c.get("closed_date_msk") or "") >= start_d]


def _metrics_by_period(
    cycles: Sequence[Mapping[str, Any]],
    *,
    initial_cash: Decimal,
    n_trials: int,
    as_of: datetime,
) -> dict[str, Any]:
    today_msk = as_of.astimezone(MSK).date()
    out: dict[str, Any] = {}
    for p in ("day", "week", "month", "all"):
        sub = _period_filter(cycles, p, today_msk)
        out[p] = summarize_enriched_cycles(
            sub,
            initial_equity_rub=initial_cash,
            n_trials=max(1, n_trials),
            include_bootstrap=(p == "all"),
            include_curve=(p == "all"),
            as_of=as_of,
        )
    return out


def _s0_block(
    bundle: Mapping[str, Any], selected_sids: Sequence[str] | None = None
) -> dict[str, Any]:
    snap = bundle.get("s0_snapshot")
    strategies = list(bundle["strategies"])
    if selected_sids is not None:
        strategies = [s for s in strategies if str(s["strategy_id"]) in set(selected_sids)]
    if not isinstance(snap, Mapping):
        return {
            "available": False,
            "note_ru": "Снимок S0 Frozen Baseline ещё не рассчитан — снимок обновляется скриптом scripts/update_s0_shadow.py (строка базы не выдумывается).",
            "is_model_estimate": True,
        }

    s0_strats = snap.get("strategies") if isinstance(snap.get("strategies"), Mapping) else {}
    bars_map = bundle.get("bars_map") or {}
    all_starts_msk = [
        b["start_ts"].astimezone(MSK).date().isoformat()
        for v in bars_map.values()
        for b in v
        if isinstance(b.get("start_ts"), datetime)
    ]
    all_ends_msk = [
        b["end_ts"].astimezone(MSK).date().isoformat()
        for v in bars_map.values()
        for b in v
        if isinstance(b.get("end_ts"), datetime)
    ]
    common_start = min(all_starts_msk) if all_starts_msk else None
    common_end = max(all_ends_msk) if all_ends_msk else None

    per_strategy: dict[str, Any] = {}
    s0_all_cycles_win: list[dict[str, Any]] = []
    act_all_cycles_win: list[dict[str, Any]] = []
    combined_s0_daily: dict[str, Decimal] = {}

    for sc in strategies:
        sid = str(sc["strategy_id"])
        entry = s0_strats.get(sid) if isinstance(s0_strats, Mapping) else None
        raw_st_obj: Any = entry.get("state") if isinstance(entry, Mapping) else None
        st_obj: Mapping[str, Any] = raw_st_obj if isinstance(raw_st_obj, Mapping) else {}
        s0_cycles = list(st_obj.get("cycles") or []) if isinstance(st_obj, Mapping) else []
        act_cycles = list(sc.get("enriched_cycles") or [])

        def in_win_c(c: Mapping[str, Any]) -> bool:
            d_key = str(c.get("closed_date_msk") or "")
            if common_start and d_key and d_key < common_start:
                return False
            return not (common_end and d_key and d_key > common_end)

        s0_w = [c for c in s0_cycles if str(c.get("status")) == "CLOSED" and in_win_c(c)]
        act_w = [c for c in act_cycles if str(c.get("status")) == "CLOSED" and in_win_c(c)]
        s0_all_cycles_win.extend(s0_w)
        act_all_cycles_win.extend(act_w)

        s0_nav = st_obj.get("daily_nav") if isinstance(st_obj, Mapping) else []
        for item in s0_nav or []:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                d_iso = str(item[0])
                eq_v = _d(item[1]) - Decimal("1000000")
                combined_s0_daily[d_iso] = combined_s0_daily.get(d_iso, ZERO) + eq_v

        init_c = _d(sc.get("initial_cash_rub")) or Decimal("1000000")
        s0_sum = summarize_enriched_cycles(
            s0_cycles, initial_equity_rub=init_c, include_bootstrap=False
        )
        act_win_sum = summarize_enriched_cycles(
            act_w, initial_equity_rub=init_c, include_bootstrap=False
        )
        s0_win_sum = summarize_enriched_cycles(
            s0_w, initial_equity_rub=init_c, include_bootstrap=False
        )
        a_pnl = _d(act_win_sum["net_pnl_rub"])
        b_pnl = _d(s0_win_sum["net_pnl_rub"])
        per_strategy[sid] = {
            "actual_total_metrics": {
                "net_pnl_rub": summarize_enriched_cycles(
                    act_cycles, initial_equity_rub=init_c, include_bootstrap=False
                )["net_pnl_rub"],
                "closed_cycles": len([c for c in act_cycles if c.get("status") == "CLOSED"]),
            },
            "actual_on_common_window": act_win_sum,
            "s0_on_common_window": s0_win_sum,
            "s0_total_metrics": s0_sum,
            "delta_net_rub_actual_minus_s0": money_str(a_pnl - b_pnl),
            "open_positions_count_s0_shadow": len(st_obj.get("positions") or {}),
            "cursor_last_start_ts": st_obj.get("last_start_ts"),
        }

    days_span = 0
    if common_start and common_end:
        from datetime import date as _date

        days_span = (_date.fromisoformat(common_end) - _date.fromisoformat(common_start)).days + 1
    port_act_net = _d(
        summarize_enriched_cycles(act_all_cycles_win, include_bootstrap=False)["net_pnl_rub"]
    )
    port_s0_net = _d(
        summarize_enriched_cycles(s0_all_cycles_win, include_bootstrap=False)["net_pnl_rub"]
    )

    s0_curve = [
        {
            "date_msk": d_iso,
            "pnl_since_start_rub": money_str(combined_s0_daily[d_iso]),
            "s0_cum_pnl_per_strategy_note": "сумма PnL трёх теневых счетов S0 относительно стартового капитала",
        }
        for d_iso in sorted(combined_s0_daily)
    ]

    return {
        "available": True,
        "is_model_estimate": True,
        "computed_at": snap.get("computed_at"),
        "bars_from": snap.get("bars_from"),
        "bars_to": snap.get("bars_to"),
        "universe_uids_count": snap.get("universe_uids_count"),
        "costs": snap.get("costs"),
        "sizing": snap.get("sizing"),
        "model_assumption_ru": snap.get("model_assumption_ru"),
        "common_window": {
            "date_from_msk": common_start,
            "date_to_msk": common_end,
            "calendar_days_span": days_span,
            "small_sample_warning": days_span < 20,
            "warning_ru": (
                f"Общее окно покрытия баров всего {days_span} календарных дн. (<20): разница с S0 статистически не доказывает превосходство версии — сравнение показано только для прозрачности."
                if days_span < 20
                else "Сравнение на идентичном календарном окне баров; проверьте ДИ и N сделок."
            ),
        },
        "portfolio_actual_net_on_window_rub": money_str(port_act_net),
        "portfolio_s0_net_on_window_rub": money_str(port_s0_net),
        "portfolio_delta_actual_minus_s0_rub": money_str(port_act_net - port_s0_net),
        "s0_combined_daily_pnl_curve": s0_curve,
        "per_strategy": per_strategy,
        "actual_on_window_summary": summarize_enriched_cycles(
            act_all_cycles_win,
            initial_equity_rub=sum(
                ((_d(s.get("initial_cash_rub")) or Decimal("1000000")) for s in strategies), ZERO
            ),
            include_bootstrap=False,
        ),
        "s0_on_window_summary": summarize_enriched_cycles(
            s0_all_cycles_win,
            initial_equity_rub=sum(
                ((_d(s.get("initial_cash_rub")) or Decimal("1000000")) for s in strategies), ZERO
            ),
            include_bootstrap=False,
        ),
    }


def _attention_events(
    *,
    exposure: Mapping[str, Any],
    reconciliations: Sequence[Mapping[str, Any]],
    health: Mapping[str, Any],
    strategies_cards: Sequence[Mapping[str, Any]],
    l2_summary: Mapping[str, Any],
    proposals_pending: int,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []

    def add(sev: str, title: str, detail: str, target: str) -> None:
        events.append(
            {"severity": sev, "title_ru": title, "detail_ru": detail, "target_view": target}
        )

    if health.get("stale"):
        add(
            "danger",
            "Контур не обновляет heartbeat в торговое время",
            str(health.get("stale_banner_ru") or health.get("agent_label_ru")),
            "overview",
        )
    if not health.get("kill_switch_normal", True):
        add(
            "danger",
            f"Kill-switch активен: {health.get('kill_switch_mode')}",
            "Новые входы/ордера ограничены режимом kill-switch — проверьте события и причину активации.",
            "risk",
        )

    bad_rec = [r for r in reconciliations if not r.get("reconciled")]
    for r in bad_rec:
        add("danger", f"Сверка учёта: {r['strategy_id']}", str(r["status_label_ru"]), "risk")

    if exposure.get("has_locks"):
        for t in exposure.get("tickers", []):
            if t.get("in_lock"):
                add(
                    "warn",
                    f"Самозапирание (лок) по {t['ticker']}",
                    str(t.get("lock_note_ru") or ""),
                    "risk",
                )

    or_pct = exposure.get("open_risk_pct_of_equity")
    if or_pct is not None and float(or_pct) > 1.4:
        add(
            "warn" if float(or_pct) <= 2.0 else "danger",
            f"Открытый риск до стопов {or_pct}% эквити",
            "Ориентир Meta-Allocator v3: 1.5–2.0% суммарного риска до стопов.",
            "risk",
        )
    if exposure.get("positions_without_stop_or_mark_count", 0) > 0:
        add(
            "warn",
            "Есть открытые позиции без известного стопа или марки",
            f"Количество: {exposure['positions_without_stop_or_mark_count']} — открытый риск может быть занижен (open_risk_complete=false).",
            "risk",
        )

    d_cnt = int(l2_summary.get("delivered") or 0)
    exp_cnt = int(l2_summary.get("expired_no_click") or 0)
    if d_cnt >= 5:
        exp_share = exp_cnt / d_cnt
        if exp_share > 0.35:
            add(
                "warn",
                f"Рост истечений L2 до {round(exp_share * 100, 1)}%",
                f"Истекло {exp_cnt} из {d_cnt} доставленных карточек (ориентир-норма ≤35%); проверьте вкладку «Исполнение и L2».",
                "l2",
            )
    late_cnt = int(l2_summary.get("expired_with_late_attempt") or 0)
    if late_cnt > 0:
        add(
            "info",
            f"Поздние нажатия L2 после TTL: {late_cnt}",
            "На часть истёкших карточек оператор нажимал уже после истечения TTL — защита кода сработала, ордера не ушли.",
            "l2",
        )

    for s in strategies_cards:
        m_day = s.get("metrics_day") or {}
        m_all = s.get("metrics_all") or {}
        stops_day = int(s.get("auto_stops_day") or 0)
        if stops_day > 0:
            add(
                "warn",
                f"Автостопы {s['short_label']}: {stops_day} за день",
                "Защитный стоп закрывал позиции автоматически сегодня — проверьте сделки и режим рынка.",
                f"strategy:{s['strategy_id']}",
            )
        top_rej = s.get("top_risk_reject_codes_day") or []
        recon_blocks = sum(
            int(r["count"])
            for r in top_rej
            if str(r.get("code")) in ("RECONCILE_NOT_READY", "KILL_SWITCH_BLOCKS_ORDER")
        )
        if recon_blocks > 0:
            add(
                "warn",
                f"Риск-блоки сверки/kill-switch {s['short_label']}: {recon_blocks}",
                "Сегодня риск-ядро блокировало сигналы из-за сверки или kill-switch (см. «Риск и экспозиция» — модель пересчитала пропущенные сигналы).",
                "risk",
            )
        cd = m_all.get("cost_drag_pct")
        if cd is not None and float(cd) > 30 and int(m_all.get("closed_cycles") or 0) >= 10:
            add(
                "warn",
                f"Высокий издержечный груз {s['short_label']}: {cd}%",
                "Комиссии съедают >30% валовой прибыли до издержек на закрытых циклах.",
                f"strategy:{s['strategy_id']}",
            )
        streak = int(m_all.get("max_consecutive_losses") or 0)
        if streak >= 5 and int(m_all.get("closed_cycles") or 0) >= 30:
            add(
                "info",
                f"Серия убытков {s['short_label']}: до {streak} подряд на окне",
                "Проверьте срез по режиму/фазе сессии, прежде чем менять параметры (защита от подгонки под шум).",
                f"strategy:{s['strategy_id']}",
            )
        _ = m_day

    if proposals_pending > 0:
        add(
            "info",
            f"Ожидают решения заявок: {proposals_pending}",
            "Перейдите в «Лаборатория и заявки» → Одобрения. Просроченные заявки можно только отправить на пересчёт.",
            "pipeline",
        )

    sev_rank = {"danger": 0, "warn": 1, "info": 2}
    events.sort(key=lambda e: sev_rank.get(str(e["severity"]), 3))
    return events[:20]


def build_overview_from_bundle(
    bundle: Mapping[str, Any], *, proposals_pending_count: int = 0
) -> dict[str, Any]:
    strategies = list(bundle["strategies"])
    as_of = bundle["as_of_dt"]
    n_trials = max(1, int(bundle["trials"].get("total_n_trials") or 0))
    sids = [str(s["strategy_id"]) for s in strategies]

    init_total = sum(
        ((_d(s.get("initial_cash_rub")) or Decimal("1000000")) for s in strategies), ZERO
    )
    eq_total = sum((_d(s.get("equity_rub")) for s in strategies), ZERO)
    day_pnl_total = sum((_d(s.get("day_pnl_rub")) for s in strategies), ZERO)
    ext_flow_total = sum((_d(s.get("external_flow_total_rub")) for s in strategies), ZERO)

    all_cycles = [c for s in strategies for c in s["enriched_cycles"]]
    port_metrics_by_p = _metrics_by_period(
        all_cycles, initial_cash=init_total, n_trials=n_trials, as_of=as_of
    )

    unreal_open_total = ZERO
    unreal_missing = 0
    long_net_realized = ZERO
    short_net_realized = ZERO
    for c in all_cycles:
        if c["status"] == "CLOSED":
            net_v = _d(c["net_pnl_rub"])
            if c["direction"] == "LONG":
                long_net_realized += net_v
            else:
                short_net_realized += net_v
        else:
            if c.get("unrealized_pnl_rub") is not None:
                unreal_open_total += _d(c.get("unrealized_pnl_rub"))
            else:
                unreal_missing += 1

    all_open_pos = [p for s in strategies for p in s["open_positions"]]
    exposure = compute_exposure_and_open_risk(
        all_open_pos,
        portfolio_equity_rub=eq_total,
        kernel_limits=bundle.get("kernel_limits"),
        day_pnl_rub=day_pnl_total,
        avg_comm_bps_per_side=bundle.get("avg_comm_bps_per_side"),
        v3_ticker_stop_risk_pct=V3_TICKER_RISK_PCT,
        v3_portfolio_stop_risk_pct=V3_PORTFOLIO_RISK_PCT,
    )

    reconciliations = [s["reconciliation"] for s in strategies]
    all_rec_ok = all(bool(r["reconciled"]) for r in reconciliations)
    sum_abs_disc = sum((abs(_d(r["discrepancy_rub"])) for r in reconciliations), ZERO)

    # Current regime & tilt
    reg_now = compute_market_regime_from_daily(bundle["daily_bars"], as_of)
    breadth_now = compute_breadth_from_5m(bundle["bars_map"], as_of)
    tilt = regime_weight_tilt(str(reg_now["regime_code"]), sids)

    l2s = bundle["l2_source"]
    l2_summary_light = {
        "delivered": sum(1 for c in l2s["cards"] if str(c["nonce"]) not in l2s["revoked_nonces"]),
        "expired_no_click": sum(
            1
            for c in l2s["cards"]
            if str(c["nonce"]) not in l2s["revoked_nonces"]
            and c.get("used_at") is None
            and c["expires_at"] <= as_of
        ),
        "expired_with_late_attempt": sum(
            1
            for c in l2s["cards"]
            if str(c["nonce"]) not in l2s["revoked_nonces"]
            and c.get("used_at") is None
            and c["expires_at"] <= as_of
            and any(
                e.get("nonce") is not None
                and str(e.get("nonce")) == str(c["nonce"])
                and e.get("code") == "APPROVAL_EXPIRED"
                for e in l2s["audit_events"]
            )
        ),
    }

    cards_out: list[dict[str, Any]] = []
    for idx, sc in enumerate(strategies):
        sid = str(sc["strategy_id"])
        mbp = _metrics_by_period(
            sc["enriched_cycles"],
            initial_cash=_d(sc.get("initial_cash_rub")) or Decimal("1000000"),
            n_trials=n_trials,
            as_of=as_of,
        )
        trio_s = sc.get("trio_summary") or {}
        ld = trio_s.get("l2_cards_day") or {}
        sd = trio_s.get("signals_day") or {}
        label_full = str(sc.get("label_ru") or sid)
        short_label = f"S{idx + 1}"
        ver = sc.get("current_code_version") or "—"
        # Sparkline from daily MTM of strategy
        d_mtm = (bundle.get("daily_mtm", {}).get("by_strategy") or {}).get(sid, [])
        spark = [{"date_msk": p["date_msk"], "equity_rub": p["equity_rub"]} for p in d_mtm]

        cards_out.append(
            {
                "strategy_id": sid,
                "account_id": sc["account_id"],
                "label_ru": label_full,
                "short_label": short_label,
                "stage_chip": "Базовая",
                "version_id": ver,
                "equity_rub": money_str(_d(sc["equity_rub"])),
                "day_pnl_rub": money_str(_d(sc["day_pnl_rub"])),
                "total_pnl_clean_rub": money_str(
                    _d(sc["equity_rub"]) - _d(sc["external_flow_total_rub"])
                ),
                "external_flow_total_rub": money_str(_d(sc["external_flow_total_rub"])),
                "metrics_by_period": mbp,
                "metrics_all": mbp["all"],
                "metrics_day": mbp["day"],
                "target_weight_equal": round(1.0 / max(1, len(strategies)), 4),
                "open_positions": sc["open_positions"],
                "open_orders_count": trio_s.get("open_orders_count", 0),
                "signals_day": sd,
                "l2_cards_day": ld,
                "auto_stops_day": trio_s.get("auto_stops_day", 0),
                "auto_stops_total": trio_s.get("auto_stops_total", 0),
                "top_risk_reject_codes_day": trio_s.get("top_risk_reject_codes_day", []),
                "risk_day": trio_s.get("risk_day") or trio_s.get("risk") or {},
                "sparkline_daily_mtm": spark,
                "reconciliation": sc["reconciliation"],
                "empty_reason_note_ru": (
                    "Плоская позиция: открытых сделок на счёте нет. Вход появляется только при сигнале стратегии и нажатии кнопки L2 в Telegram (TTL 180 с) либо закрытии автостопом. "
                    "Причины отказов риска за день и сигналы L/S/FLAT показаны выше."
                    if not sc["open_positions"]
                    else None
                ),
            }
        )

    s0_block = _s0_block(bundle)

    mtm_port = (bundle.get("daily_mtm") or {}).get("portfolio", [])
    realized_curve = port_metrics_by_p["all"].get("equity_curve") or []
    underwater_points = [
        {
            "ts": p.get("ts"),
            "date_msk": datetime.fromisoformat(str(p["ts"]).replace("Z", "+00:00"))
            .astimezone(MSK)
            .date()
            .isoformat()
            if p.get("ts")
            else None,
            "drawdown_pct": p.get("drawdown_pct"),
            "drawdown_rub": p.get("drawdown_rub"),
        }
        for p in realized_curve
    ]

    attention = _attention_events(
        exposure=exposure,
        reconciliations=reconciliations,
        health=bundle["health"],
        strategies_cards=cards_out,
        l2_summary=l2_summary_light,
        proposals_pending=proposals_pending_count,
    )

    port_day_realized = sum(
        (
            _d(c["net_pnl_rub"])
            for c in all_cycles
            if c["status"] == "CLOSED"
            and c.get("closed_date_msk") == as_of.astimezone(MSK).date().isoformat()
        ),
        ZERO,
    )

    version_markers: list[dict[str, Any]] = []
    for i, sc in enumerate(strategies):
        seen_v: str | None = None
        for c in sorted(sc["enriched_cycles"], key=lambda x: str(x.get("opened_at") or "")):
            ver = str(c.get("version_id") or "")
            if not ver:
                continue
            if seen_v is None:
                seen_v = ver
            elif ver != seen_v:
                version_markers.append(
                    {
                        "ts": c.get("opened_at"),
                        "kind": "version",
                        "label_ru": f"S{i + 1} версия {seen_v} → {ver}",
                    }
                )
                seen_v = ver
    chart_markers = sorted(
        version_markers + list(bundle.get("chart_autostop_markers") or []),
        key=lambda m: str(m.get("ts") or ""),
    )

    return {
        "chart_markers": chart_markers,
        "as_of": bundle["as_of"],
        "sandbox_badge": "ПЕСОЧНИЦА",
        "health": bundle["health"],
        "portfolio": {
            "equity_rub": money_str(eq_total),
            "initial_cash_total_rub": money_str(init_total),
            "day_pnl_rub": money_str(day_pnl_total),
            "day_pnl_realized_closed_only_rub": money_str(port_day_realized),
            "day_pnl_note_ru": "PnL дня по балансу счетов (очищен от вводов/выводов) = изменение эквити за сегодня. Реализованный PnL закрытых сегодня циклов и нереализованный PnL открытых позиций показаны отдельно.",
            "total_pnl_clean_rub": money_str(eq_total - ext_flow_total),
            "external_flows_total_rub": money_str(ext_flow_total),
            "realized_closed_net_pnl_rub": port_metrics_by_p["all"]["net_pnl_rub"],
            "unrealized_open_pnl_rub": money_str(unreal_open_total)
            if unreal_missing == 0
            else None,
            "unrealized_missing_mark_count": unreal_missing,
            "realized_long_net_rub": money_str(long_net_realized),
            "realized_short_net_rub": money_str(short_net_realized),
            "metrics_by_period": port_metrics_by_p,
            "equity_curve_closed_realized": realized_curve,
            "equity_curve_daily_mtm": mtm_port,
            "underwater_curve": underwater_points,
            "reconciliation": {
                "all_accounts_reconciled": all_rec_ok,
                "sum_abs_discrepancy_rub": money_str(sum_abs_disc),
                "status_label_ru": (
                    "Все счета сверены (сумма |расхождений| " + money_str(sum_abs_disc) + " ₽)"
                    if all_rec_ok
                    else "Есть счета с расхождением учёта или без марки — см. карточки счетов ниже (расхождения НЕ сальдируются!)"
                ),
                "accounts": reconciliations,
            },
            "open_risk_summary": {
                "open_risk_rub": exposure["open_risk_to_stops_rub"],
                "open_risk_pct": exposure["open_risk_pct_of_equity"],
                "limit_pct": float(V3_PORTFOLIO_RISK_PCT),
                "limit_scope_ru": "Ориентир Meta-Allocator v3 (не ядро); лимиты ядра на вкладке «Риск и экспозиция»",
                "complete": exposure["open_risk_complete"],
                "locks_count": exposure["lock_positions_count"],
                "has_locks": exposure["has_locks"],
            },
            "auto_stops_today_total": sum(int(c["auto_stops_day"]) for c in cards_out),
            "l2_today": {
                "issued": sum(
                    int((c.get("l2_cards_day") or {}).get("issued") or 0) for c in cards_out
                ),
                "used": sum(int((c.get("l2_cards_day") or {}).get("used") or 0) for c in cards_out),
                "expired": sum(
                    int((c.get("l2_cards_day") or {}).get("expired") or 0) for c in cards_out
                ),
                "note": "По данным дневного отчёта трио (used_at в autonomy_approvals); точная воронка нажатий и поздних попыток — вкладка «Исполнение и L2»",
            },
        },
        "regime": {
            "market": reg_now,
            "breadth": breadth_now,
            "weight_tilt_suggestion": tilt,
        },
        "s0": s0_block,
        "strategies": cards_out,
        "attention": attention,
        "pending_proposals": proposals_pending_count,
        "methodology_kpi_ru": {
            "win_rate": "Прибыльные закрытые циклы / все закрытые циклы (не ордера и не fills). При N=0 выводится «—», а не 0%.",
            "pf": "Profit Factor = сумма прибыльных циклов / |сумма убыточных циклов| после комиссий. При 0 убытках и прибыли > 0 — «∞ (убытков: 0)» и бейдж малой выборки, без зелёной подсветки.",
            "r": "R_multiple = NetCyclePnLRub / InitialRiskRub, где InitialRiskRub = |EntryVWAP − InitialStop| × пиковые акции + комиссии цикла. Используется ТОЛЬКО первоначальный стоп первого входа (перенос стопа R не меняет).",
            "ci": "95% ДИ Expectancy и PF — блочный бутстрэп по целым торговым дням (2000 итераций, фиксированный seed, на бэкенде). ДИ, захватывающий 0, помечается нейтрально, не зелёным.",
            "maturity": "N=0 «Нет данных» (серый); 1–29 «Шум, не выводы» (серый); 30–99 «Предварительно» (янтарный); 100–199 «Умеренная выборка» (синий); ≥200 «Достаточная выборка» (зелёный).",
            "day_rule": "День считается по дате МСК закрытия цикла; позиция, перенесённая через ночь, попадает в дату закрытия.",
        },
    }


# ---------------------------------------------------------------------------
# Screen 2: Strategy and versions (Deep Dive)
# ---------------------------------------------------------------------------


def _fmt_pf_short(s: Mapping[str, Any]) -> str:
    if s.get("pf_net_infinite") or s.get("pf_infinite"):
        return "∞ (убытков: 0)"
    pf = s.get("profit_factor_net") if "profit_factor_net" in s else s.get("profit_factor")
    return f"{pf:.2f}" if isinstance(pf, (int, float)) else "—"


def _fmt_pct_short(v: Any, digits: int = 2, signed: bool = False) -> str:
    if v is None:
        return "—"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "—"
    sign = "+" if (signed and f > 0) else ""
    return f"{sign}{f:.{digits}f}%"


def _fmt_r_short(v: Any) -> str:
    if v is None:
        return "—"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "—"
    return f"{'+' if f > 0 else ''}{f:.2f}R"


def _comparison_rows(
    actual: Mapping[str, Any], base: Mapping[str, Any], base_label: str
) -> list[dict[str, Any]]:
    exp_a = actual.get("expectancy_r")
    exp_b = base.get("expectancy_r")
    d_exp = (float(exp_a) - float(exp_b)) if (exp_a is not None and exp_b is not None) else None
    pf_a = actual.get("profit_factor_net")
    pf_b = base.get("profit_factor_net")
    d_pf = (
        (float(pf_a) - float(pf_b))
        if (
            pf_a is not None
            and pf_b is not None
            and not actual.get("pf_net_infinite")
            and not base.get("pf_net_infinite")
        )
        else None
    )
    dd_a = actual.get("max_drawdown_pct")
    dd_b = base.get("max_drawdown_pct")
    d_dd = (float(dd_a) - float(dd_b)) if (dd_a is not None and dd_b is not None) else None
    wr_a = actual.get("win_rate")
    wr_b = base.get("win_rate")
    d_wr = (float(wr_a) - float(wr_b)) * 100.0 if (wr_a is not None and wr_b is not None) else None

    def verdict_from_diff(
        val: float | None,
        ci_low: float | None,
        ci_high: float | None,
        higher_is_better: bool = True,
    ) -> str:
        if val is None:
            return "н/д (нет выборки)"
        if ci_low is not None and ci_high is not None and ci_low <= 0 <= ci_high:
            return "Шум / ДИ захватывает 0"
        better = (val > 0) if higher_is_better else (val < 0)
        return (
            "В пользу строки слева (на текущем N — см. бейдж)"
            if better
            else "В пользу базы / без улучшения"
        )

    boot_a = actual.get("bootstrap_expectancy_r") or {}
    return [
        {
            "metric_ru": f"Net PnL, ₽ (A − {base_label})",
            "left_value_ru": f"{money_str(_d(actual.get('net_pnl_rub')))} ₽",
            "right_value_ru": f"{money_str(_d(base.get('net_pnl_rub')))} ₽",
            "delta_ru": f"{money_str(_d(actual.get('net_pnl_rub')) - _d(base.get('net_pnl_rub')))} ₽",
            "ci95_note_ru": "ДИ разницы требует парного бутстрэпа; см. ДИ Expectancy слева",
            "verdict_ru": "Н/д без статистики на N=" + str(actual.get("closed_cycles") or 0),
        },
        {
            "metric_ru": "Expectancy, R",
            "left_value_ru": _fmt_r_short(exp_a),
            "right_value_ru": _fmt_r_short(exp_b),
            "delta_ru": _fmt_r_short(d_exp),
            "ci95_note_ru": (
                f"ДИ факта: {boot_a.get('ci_low') if boot_a.get('ci_low') is not None else '—'} … {boot_a.get('ci_high') if boot_a.get('ci_high') is not None else '—'}"
                if boot_a
                else "—"
            ),
            "verdict_ru": verdict_from_diff(d_exp, boot_a.get("ci_low"), boot_a.get("ci_high")),
        },
        {
            "metric_ru": "Profit Factor (после комиссий)",
            "left_value_ru": _fmt_pf_short(actual),
            "right_value_ru": _fmt_pf_short(base),
            "delta_ru": f"{d_pf:+.2f}" if d_pf is not None else "—",
            "ci95_note_ru": "При 0 убытках PF бесконечен — считайте только вместе с N",
            "verdict_ru": verdict_from_diff(d_pf, None, None),
        },
        {
            "metric_ru": "Win-rate",
            "left_value_ru": _fmt_pct_short((float(wr_a) * 100.0) if wr_a is not None else None),
            "right_value_ru": _fmt_pct_short((float(wr_b) * 100.0) if wr_b is not None else None),
            "delta_ru": f"{d_wr:+.2f} п.п." if d_wr is not None else "—",
            "ci95_note_ru": "—",
            "verdict_ru": "См. N и бейдж выборки",
        },
        {
            "metric_ru": "Max Drawdown, %",
            "left_value_ru": _fmt_pct_short(dd_a),
            "right_value_ru": _fmt_pct_short(dd_b),
            "delta_ru": f"{d_dd:+.2f} п.п." if d_dd is not None else "—",
            "ci95_note_ru": "Меньше просадка — лучше",
            "verdict_ru": verdict_from_diff(d_dd, None, None, higher_is_better=False),
        },
    ]


def build_strategy_deep_from_bundle(
    bundle: Mapping[str, Any],
    *,
    strategy_id: str | None = None,
    limit: int = 500,
    offset: int = 0,
) -> dict[str, Any]:
    strategies = list(bundle["strategies"])
    available_ids = [str(s["strategy_id"]) for s in strategies]
    is_aggregate = strategy_id is None or strategy_id == "all" or strategy_id not in available_ids
    if is_aggregate:
        selected = strategies
        title_ru = "Все три стратегии (консолидированная сводка по циклам)"
        target_sid = "all"
    else:
        selected = [s for s in strategies if str(s["strategy_id"]) == strategy_id]
        target_sid = str(selected[0]["strategy_id"])
        title_ru = str(selected[0].get("label_ru") or target_sid)

    as_of = bundle["as_of_dt"]
    n_trials = max(1, int(bundle["trials"].get("total_n_trials") or 0))
    init_cash = sum(((_d(s.get("initial_cash_rub")) or Decimal("1000000")) for s in selected), ZERO)
    cycles = [c for s in selected for c in s["enriched_cycles"]]
    metrics_all = summarize_enriched_cycles(
        cycles,
        initial_equity_rub=init_cash,
        n_trials=n_trials,
        include_bootstrap=True,
        include_curve=True,
        as_of=as_of,
    )

    current_versions_by_sid = {
        str(s["strategy_id"]): s.get("current_code_version") for s in selected
    }
    short_by_sid = {str(s["strategy_id"]): f"S{i + 1}" for i, s in enumerate(strategies)}

    # Group versions by (strategy_id, version_id) so versions of different strategies never glue.
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for c in cycles:
        vsid = str(c.get("strategy_id") or "")
        ver = str(c.get("version_id") or "unknown-version")
        groups.setdefault((vsid, ver), []).append(c)

    v_rows: list[dict[str, Any]] = []
    v_dates: dict[tuple[str, str], tuple[str, str]] = {}
    for (vsid, ver), gc in sorted(groups.items()):
        closed_gc = [c for c in gc if c.get("status") == "CLOSED"]
        s = summarize_enriched_cycles(
            gc,
            initial_equity_rub=Decimal("1000000"),
            include_bootstrap=True,
            bootstrap_iterations=1000,
        )
        dates_open = sorted(
            str(c.get("opened_date_msk") or "") for c in gc if c.get("opened_date_msk")
        )
        first_d = dates_open[0] if dates_open else ""
        last_d = max(
            [str(c.get("closed_date_msk") or c.get("opened_date_msk") or "") for c in gc],
            default="",
        )
        v_dates[(vsid, ver)] = (first_d, last_d)
        cur_v = current_versions_by_sid.get(vsid)
        v_rows.append(
            {
                "version_id": ver,
                "strategy_id": vsid,
                "strategy_short_label": short_by_sid.get(vsid, ""),
                "display_label": f"{short_by_sid.get(vsid, '')} · {ver}" if is_aggregate else ver,
                "first_opened_date_msk": first_d or None,
                "last_activity_date_msk": last_d or None,
                "period_label_ru": f"{first_d} … {last_d}" if first_d else "Нет циклов",
                "is_current": ver == cur_v,
                "status_ru": "Текущая версия" if ver == cur_v else "Архив / предыдущая",
                "closed_cycles": len(closed_gc),
                "open_cycles": len(gc) - len(closed_gc),
                "version_changed_mid_cycle_count": sum(
                    1
                    for c in gc
                    if (c.get("why_entered") or {}).get("version_changed_during_cycle")
                ),
                "summary": s,
            }
        )

    # Common window across version groups on same strategy only (never across different strategies).
    common_window_block: dict[str, Any] = {
        "available": False,
        "note_ru": "Общее окно считается только между версиями одной стратегии.",
    }
    if not is_aggregate and len(v_dates) >= 2:
        starts = [v[0] for v in v_dates.values() if v[0]]
        ends = [v[1] for v in v_dates.values() if v[1]]
        if starts and ends:
            cs = max(starts)
            ce = min(ends)
            if cs <= ce:
                comp_rows = []
                for (vsid, ver), (_f_d, _l_d) in sorted(v_dates.items()):
                    sub_c = [
                        c
                        for c in groups[(vsid, ver)]
                        if cs <= str(c.get("closed_date_msk") or "") <= ce
                    ]
                    comp_rows.append(
                        {
                            "version_id": ver,
                            "summary": summarize_enriched_cycles(sub_c, include_bootstrap=False),
                        }
                    )
                common_window_block = {
                    "available": True,
                    "date_from_msk": cs,
                    "date_to_msk": ce,
                    "versions": comp_rows,
                    "note_ru": "Метрики версий посчитаны строго на общем пересекающемся окне дат закрытия циклов.",
                }
            else:
                common_window_block = {
                    "available": False,
                    "note_ru": "Версии этой стратегии работали в НЕПЕРЕСЕКАЮЩИХСЯ периодах дат — сравнивать их PnL напрямую методологически неверно. Используйте парный пересчёт Champion vs Challenger в Лаборатории (скрипт scripts/run_trio_backtest.py гоняет все варианты на одних и тех же IS/OOS барах).",
                }
        else:
            common_window_block["note_ru"] = "По версиям нет дат циклов для общего окна."
    elif not is_aggregate:
        common_window_block = {
            "available": False,
            "note_ru": "Пока зарегистрирована только одна Version ID в циклах этой стратегии — таблица версий не склеивает разные эпохи.",
        }
    else:
        common_window_block = {
            "available": False,
            "note_ru": "Выберите одну стратегию в переключателе сверху, чтобы сравнить её версии на общем окне дат.",
        }

    # S0 comparison for selected scope.
    s0_sel = None if is_aggregate else [target_sid]
    s0_full = _s0_block(bundle, selected_sids=s0_sel)
    s0_comparison_table: list[dict[str, Any]] = []
    if s0_full.get("available"):
        if is_aggregate:
            act_s = s0_full["actual_on_window_summary"]
            s0_s = s0_full["s0_on_window_summary"]
            s0_comparison_table = _comparison_rows(act_s, s0_s, "S0 модель")
        else:
            per_s = (s0_full.get("per_strategy") or {}).get(target_sid) or {}
            act_s = per_s.get("actual_on_common_window") or {}
            s0_s = per_s.get("s0_on_common_window") or {}
            s0_comparison_table = _comparison_rows(act_s, s0_s, "S0 модель")

    # MAE/MFE points & give-back histogram & trailing model
    scatter_points: list[dict[str, Any]] = []
    excluded_scatter = 0
    gb_hist_edges: list[tuple[str, Decimal | None, Decimal | None]] = [
        ("< 0R", None, Decimal("0")),
        ("0–0.25R", Decimal("0"), Decimal("0.25")),
        ("0.25–0.5R", Decimal("0.25"), Decimal("0.5")),
        ("0.5–1R", Decimal("0.5"), Decimal("1.0")),
        ("> 1R", Decimal("1.0"), None),
    ]
    gb_hist_counts = [0] * len(gb_hist_edges)

    trail_rows: list[dict[str, Any]] = []
    bars_map = bundle.get("bars_map") or {}
    comm_bps = (
        _d(bundle.get("avg_comm_bps_per_side"))
        if bundle.get("avg_comm_bps_per_side") is not None
        else Decimal("4")
    )

    for c in cycles:
        if c.get("status") != "CLOSED":
            continue
        mm = c.get("mae_mfe") if isinstance(c.get("mae_mfe"), Mapping) else {}
        if mm.get("mae_r") is not None and mm.get("mfe_r") is not None:
            scatter_points.append(
                {
                    "cycle_id": c["cycle_id"],
                    "ticker": c["ticker"],
                    "mae_r": mm["mae_r"],
                    "mfe_r": mm["mfe_r"],
                    "mae_rub": mm.get("mae_rub"),
                    "mfe_rub": mm.get("mfe_rub"),
                    "net_pnl_rub": c["net_pnl_rub"],
                    "r_multiple": c["r_multiple"],
                    "give_back_rub": mm.get("give_back_rub"),
                    "exit_reason_ru": c.get("exit_reason_ru"),
                    "direction": c.get("direction"),
                    "lots": c.get("peak_lots"),
                    "version_id": c.get("version_id"),
                    "strategy_short_label": short_by_sid.get(str(c.get("strategy_id")), ""),
                }
            )
        else:
            excluded_scatter += 1

        risk_d = _d(c.get("initial_risk_rub")) if c.get("initial_risk_rub") is not None else None
        gb_rub = _d(mm.get("give_back_rub")) if mm.get("give_back_rub") is not None else None
        if risk_d is not None and risk_d > 0 and gb_rub is not None:
            gb_r = gb_rub / risk_d
            placed = False
            for i, (_lbl, lo_b, hi_b) in enumerate(gb_hist_edges):
                if (lo_b is None or gb_r >= lo_b) and (hi_b is None or gb_r < hi_b):
                    if lo_b is None and gb_r >= Decimal("0"):
                        continue
                    gb_hist_counts[i] += 1
                    placed = True
                    break
            if not placed:
                gb_hist_counts[-1] += 1

        # Trailing model on bars of this cycle
        o_iso = str(c.get("opened_at") or "")
        cl_iso = str(c.get("closed_at") or "")
        if o_iso and cl_iso:
            o_dt = datetime.fromisoformat(o_iso.replace("Z", "+00:00")).astimezone(UTC)
            c_dt = datetime.fromisoformat(cl_iso.replace("Z", "+00:00")).astimezone(UTC)
            uid = str(c.get("instrument_uid"))
            sub_b = [
                b
                for b in bars_map.get(uid, [])
                if isinstance(b.get("end_ts"), datetime)
                and isinstance(b.get("start_ts"), datetime)
                and b["end_ts"] > o_dt
                and b["start_ts"] < c_dt
            ]
            t_res = simulate_trailing_1r_on_cycle(
                entry_vwap=_d(c.get("entry_vwap")),
                initial_stop_price=_d(c.get("initial_stop_price"))
                if c.get("initial_stop_price") is not None
                else None,
                direction=str(c.get("direction")),
                peak_shares=int(c.get("peak_shares") or 1),
                bars=sub_b,
                actual_exit_price=_d(c.get("exit_vwap"))
                if c.get("exit_vwap") is not None
                else None,
                initial_risk_rub_basis=risk_d,
                comm_bps_per_side=comm_bps,
            )
            if (
                t_res.get("computed")
                and t_res.get("model_r") is not None
                and c.get("r_multiple") is not None
            ):
                act_r = float(c["r_multiple"])
                mod_r = float(t_res["model_r"])
                trail_rows.append(
                    {
                        "ticker": c["ticker"],
                        "cycle_id": c["cycle_id"],
                        "actual_r": round(act_r, 4),
                        "model_trailing_r": round(mod_r, 4),
                        "delta_r": round(mod_r - act_r, 4),
                        "trail_activated": bool(t_res.get("trail_activated")),
                        "trail_exit_triggered": bool(t_res.get("trail_exit_triggered")),
                    }
                )

    trail_mean_act = (
        round(sum(r["actual_r"] for r in trail_rows) / len(trail_rows), 4) if trail_rows else None
    )
    trail_mean_mod = (
        round(sum(r["model_trailing_r"] for r in trail_rows) / len(trail_rows), 4)
        if trail_rows
        else None
    )
    trailing_summary = {
        "is_model_estimate": True,
        "n_pairs_computed": len(trail_rows),
        "mean_actual_r_on_pairs": trail_mean_act,
        "mean_model_trailing_r_on_pairs": trail_mean_mod,
        "mean_delta_r": round(trail_mean_mod - trail_mean_act, 4)
        if (trail_mean_mod is not None and trail_mean_act is not None)
        else None,
        "trail_activated_count": sum(1 for r in trail_rows if r["trail_activated"]),
        "trail_exit_triggered_count": sum(1 for r in trail_rows if r["trail_exit_triggered"]),
        "better_than_actual_count": sum(1 for r in trail_rows if r["delta_r"] > 0),
        "worse_than_actual_count": sum(1 for r in trail_rows if r["delta_r"] < 0),
        "pairs": sorted(trail_rows, key=lambda r: -r["delta_r"])[:100],
        "rule_ru": (
            "МОДЕЛЬНЫЙ ПЕРЕСЧЁТ (не факт сделок). Правило: стоп проверяется ДО обновления максимума внутри 5m-бара "
            "(консервативно — нет подглядывания high/low); как только благоприятный экстремум достиг +1R, трейлинг активируется "
            "не ниже безубытка и идёт за экстремумом на дистанции 1R (стоп никогда не ослабляется). Гэп через стоп — выход по open бара. "
            "Если трейлинг-стоп ни разу не сработал — взят фактический выход цикла. Комиссия на сторону: "
            f"{float(comm_bps):.3f} б.п. Параметры комиссий — как в наблюдении."
        ),
        "small_sample_note_ru": "Сравнение на парах одних и тех же циклов (paired). Выводы о замене стопа — только после >=50–100 циклов и проверки на другом периоде.",
    }

    heatmap_dim = build_phase_heatmap(cycles, "direction")
    heatmap_wd = build_phase_heatmap(cycles, "weekday")

    slices = {
        "regime": build_slice_rows(
            cycles,
            key_fn=lambda c: str(c.get("entry_regime") or "UNKNOWN"),
            label_fn=lambda c: str(c.get("entry_regime_ru") or ""),
        ),
        "session_phase": build_slice_rows(
            cycles,
            key_fn=lambda c: str(c.get("session_phase") or "OUTSIDE_MAIN"),
            label_fn=lambda c: str(c.get("session_phase_ru") or ""),
        ),
        "ticker": build_slice_rows(
            cycles, key_fn=lambda c: str(c.get("ticker")), label_fn=lambda c: str(c.get("ticker"))
        ),
        "direction": build_slice_rows(
            cycles,
            key_fn=lambda c: str(c.get("direction")),
            label_fn=lambda c: "Лонг ▲" if c.get("direction") == "LONG" else "Шорт ▼",
        ),
        "weekday": build_slice_rows(
            cycles,
            key_fn=lambda c: str(c.get("entry_weekday")),
            label_fn=lambda c: str(c.get("entry_weekday_ru") or ""),
        ),
        "entry_source": build_slice_rows(
            cycles,
            key_fn=lambda c: str(c.get("entry_source")),
            label_fn=lambda c: str(c.get("entry_source_ru") or ""),
        ),
        "version": build_slice_rows(
            cycles,
            key_fn=lambda c: str(c.get("version_id") or "unknown"),
            label_fn=lambda c: str(c.get("version_id") or "unknown"),
        ),
    }

    public_sorted = sorted(
        [_public_cycle(c) for c in cycles],
        key=lambda c: str(c.get("opened_at") or ""),
        reverse=True,
    )
    lim = max(1, min(2000, int(limit)))
    off = max(0, int(offset))

    filter_opts = {
        "tickers": sorted({str(c.get("ticker")) for c in cycles}),
        "versions": sorted({str(c.get("version_id") or "") for c in cycles if c.get("version_id")}),
        "phases": [{"key": k, "label_ru": v} for k, v in PHASE_LABELS_RU.items()],
        "regimes": sorted({str(c.get("entry_regime")) for c in cycles if c.get("entry_regime")}),
    }

    return {
        "as_of": bundle["as_of"],
        "strategy_id": target_sid,
        "is_aggregate": is_aggregate,
        "title_ru": title_ru,
        "available_strategy_ids": available_ids,
        "selected_strategies_labels": [
            {
                "strategy_id": str(s["strategy_id"]),
                "label_ru": s.get("label_ru"),
                "short_label": short_by_sid.get(str(s["strategy_id"])),
            }
            for s in strategies
        ],
        "metrics_all": metrics_all,
        "versions": v_rows,
        "common_window_versions": common_window_block,
        "s0": s0_full,
        "champion_vs_s0_table": s0_comparison_table,
        "s0_note_ru": (
            "Факт — реальные циклы песочницы (с учётом ваших кликов L2, срабатывания стопов и реальных комиссий). "
            "S0 — модельный теневой пересчёт неизменённых базовых правил на тех же 5m барах без L2-отбора. "
            "Разница показывает совокупный эффект изменений исполнения и ручного отбора, а не чистую правку одного правила."
        ),
        "mae_mfe": {
            "points": scatter_points,
            "excluded_no_r_or_bars_count": excluded_scatter,
            "stop_line_r": 1.0,
            "avg_exit_mfe_r": round(
                sum(float(p["mfe_r"]) for p in scatter_points if p.get("mfe_r") is not None)
                / len(scatter_points),
                3,
            )
            if scatter_points
            else None,
            "giveback_summary": {
                "avg_all_rub": metrics_all.get("giveback_avg_all_rub"),
                "avg_winners_rub": metrics_all.get("giveback_avg_winners_rub"),
                "avg_signal_exit_rub": metrics_all.get("giveback_avg_signal_exit_rub"),
                "reached_1_5r_closed_negative_count": metrics_all.get(
                    "reached_1_5r_closed_negative_count"
                ),
                "histogram_r": [
                    {"bucket": lbl, "count": cnt}
                    for (lbl, _lo, _hi), cnt in zip(gb_hist_edges, gb_hist_counts, strict=True)
                ],
                "histogram_formula_ru": "Give-back R = (MFE_rub − NetCyclePnLRub) / InitialRiskRub по закрытым циклам с валидным начальным стопом и барами.",
            },
            "trailing_1r_model": trailing_summary,
            "methodology_note_ru": "MAE/MFE считаются по high/low закрытых 5m баров за время жизни цикла (экстремумы бара, не тики; внутрибарный порядок экстремумов неизвестен — при модельных решениях стоп всегда приоритетнее). R-значения MAE/MFE в положительных единицах (стоп = 1.0R); в RUB — от пикового числа акций цикла.",
        },
        "slices": slices,
        "heatmaps": {"phase_direction": heatmap_dim, "phase_weekday": heatmap_wd},
        "journal": {
            "total_count": len(public_sorted),
            "offset": off,
            "limit": lim,
            "returned_count": len(public_sorted[off : off + lim]),
            "items": public_sorted[off : off + lim],
            "filter_options": filter_opts,
            "columns_note_ru": "R — только от первоначального стопа; «—» у R означает отсутствие/невалидность начального стопа (такой цикл НЕ выброшен из PnL, его доля показана в KPI). Раскройте строку, чтобы увидеть «ПОЧЕМУ вошёл», fills и карточку L2.",
        },
    }


# ---------------------------------------------------------------------------
# Screen 3: Risk and exposure
# ---------------------------------------------------------------------------


def build_risk_exposure_from_bundle(
    bundle: Mapping[str, Any],
    *,
    evaluate_exit_factory: ExitEvalFactory | None = None,
    virtual_risk_rub: Decimal = Decimal("3000"),
    max_hold_by_strategy: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    strategies = list(bundle["strategies"])
    sids = [str(s["strategy_id"]) for s in strategies]
    as_of = bundle["as_of_dt"]
    eq_total = sum((_d(s["equity_rub"]) for s in strategies), ZERO)
    day_pnl_total = sum((_d(s["day_pnl_rub"]) for s in strategies), ZERO)
    all_open_pos = [p for s in strategies for p in s["open_positions"]]

    exposure = compute_exposure_and_open_risk(
        all_open_pos,
        portfolio_equity_rub=eq_total,
        kernel_limits=bundle.get("kernel_limits"),
        day_pnl_rub=day_pnl_total,
        avg_comm_bps_per_side=bundle.get("avg_comm_bps_per_side"),
        v3_ticker_stop_risk_pct=V3_TICKER_RISK_PCT,
        v3_portfolio_stop_risk_pct=V3_PORTFOLIO_RISK_PCT,
    )

    betas_by_ticker: dict[str, Decimal | None] = {}
    betas_detail: list[dict[str, Any]] = []
    seen_t: set[str] = set()
    for p in all_open_pos:
        t = str(p["ticker"])
        if t in seen_t:
            continue
        seen_t.add(t)
        b_est, n_obs = compute_beta_series(
            (bundle.get("asset_daily_bars") or {}).get(str(p["instrument_uid"]), []),
            bundle.get("mcftr_for_beta") or [],
            as_of,
        )
        betas_by_ticker[t] = b_est
        betas_detail.append(
            {
                "ticker": t,
                "beta_used": float(round(b_est if b_est is not None else Decimal("1"), 4)),
                "beta_estimated_from_data": b_est is not None,
                "n_daily_return_pairs": n_obs,
            }
        )

    stress = compute_stress_tests(
        all_open_pos, portfolio_equity_rub=eq_total, betas_by_ticker=betas_by_ticker
    )
    stress["betas_detail"] = betas_detail

    daily_pnl_by_strategy: dict[str, dict[str, Decimal]] = {}
    labels_ru: dict[str, str] = {}
    for i, s in enumerate(strategies):
        sid = str(s["strategy_id"])
        labels_ru[sid] = f"S{i + 1} · {str(s.get('label_ru') or sid).split('—')[-1].strip()[:28]}"
        dmap: dict[str, Decimal] = {}
        for c in s["enriched_cycles"]:
            if c.get("status") == "CLOSED" and c.get("closed_date_msk"):
                dk = str(c["closed_date_msk"])
                dmap[dk] = dmap.get(dk, ZERO) + _d(c["net_pnl_rub"])
        daily_pnl_by_strategy[sid] = dmap

    base_w = {sid: Decimal("1") / Decimal(max(1, len(sids))) for sid in sids}
    corr_mcr = compute_strategy_correlations_and_mcr(
        daily_pnl_by_strategy,
        trading_dates=bundle.get("trading_dates"),
        labels_ru=labels_ru,
        target_weights=base_w,
        windows=(20, 60),
    )

    reg_now = compute_market_regime_from_daily(bundle["daily_bars"], as_of)
    tilt = regime_weight_tilt(str(reg_now["regime_code"]), sids)
    cur_w_list = [base_w[sid] for sid in sids]
    tgt_w_dec = [_d(str(x)) for x in tilt["target_weights"]]
    proj = project_weights_with_hysteresis(cur_w_list, tgt_w_dec)

    w_table = [
        {
            "strategy_id": sid,
            "label_ru": labels_ru[sid],
            "current_base_weight": float(round(cur_w_list[i], 6)),
            "regime_target_weight": float(round(tgt_w_dec[i], 6)),
            "proposed_weight_with_hysteresis": float(round(_d(proj["weights"][i]), 6)),
            "delta_pp": proj["deltas_pp"][i],
        }
        for i, sid in enumerate(sids)
    ]
    meta_alloc = {
        "is_advisory_only": True,
        "applied_to_live_trading": False,
        "current_basis_note_ru": "Текущий базовый профиль песочницы: 3 отдельных счёта по 1 млн ₽ (равные 1/3). Ядро считает лимиты на КАЖДОМ счёте отдельно — поэтому риск уровня Meta-Allocator пока рекомендательный.",
        "regime_code": reg_now["regime_code"],
        "regime_ru": reg_now["regime_ru"],
        "tilt_factors": tilt["factors"],
        "tilt_rationale_ru": tilt["rationale_ru"],
        "risk_budget_scale_recommended": tilt["risk_budget_scale_float"],
        "risk_budget_scale_note_ru": "В режиме шока рекомендуемый общий рисковый масштаб портфеля = 0.5 от нормы (при этом сумма весов W_i всегда нормирована к 1 — масштаб применяется к общему риск-бюджету, а не к сумме весов).",
        "projection": proj,
        "weights_table": w_table,
        "weekly_review_rule_ru": "Пересмотр W_i не чаще 1 раза в неделю, гистерезис ≤ 10 п.п., W_i ∈ [0..0.60]; внепланово — только автостоп/подтверждённая 2–3 дня смена режима с указанием причины.",
        "suggested_weight_proposal": {
            "kind": "weight_change",
            "target_strategy_id": "portfolio-trio",
            "title": f"Пересмотр весов Meta-Allocator под режим {reg_now['regime_ru']} (рекомендация расчёта)",
            "diff": {
                "weights": proj["weights_float"],
                "risk_budget_scale": float(tilt["risk_budget_scale_float"] or 1.0),
            },
            "rationale": f"Режим {reg_now['regime_ru']}: {tilt['rationale_ru']}. Проекция с гистерезисом ≤10 п.п. и потолком 60% выполнена скриптом.",
            "risk_note": "Изменение веса перераспределяет риск-бюджет между стратегиями; рекомендация не применяется к ядру автоматически и требует отдельного деплоя после одобрения.",
            "context": {
                "current_weights": [float(round(c, 6)) for c in cur_w_list],
                "weight_projection": proj,
            },
        },
    }

    l2s = bundle["l2_source"]
    comm_bps = (
        _d(bundle.get("avg_comm_bps_per_side"))
        if bundle.get("avg_comm_bps_per_side") is not None
        else Decimal("4")
    )
    risk_cf = compute_risk_reject_counterfactual(
        rejected_open_signals=l2s["rejected_open_signals"],
        total_rejected_open_count=int(l2s["total_rejected_open_count"]),
        bars_map=bundle["bars_map"],
        max_hold_by_strategy=max_hold_by_strategy or {},
        virtual_risk_rub=virtual_risk_rub,
        entry_slippage_bps=Decimal("2.0"),
        commission_bps_per_side=comm_bps,
        evaluate_exit_factory=evaluate_exit_factory,
    )

    return {
        "as_of": bundle["as_of"],
        "health": bundle["health"],
        "exposure": exposure,
        "stress_tests": stress,
        "correlations_and_mcr": corr_mcr,
        "meta_allocator": meta_alloc,
        "risk_reject_counterfactual": risk_cf,
        "top_risk_reject_codes_open": l2s["risk_reject_top"],
        "reconciliations": [s["reconciliation"] for s in strategies],
        "kernel_limits_yaml": bundle.get("kernel_limits"),
    }


# ---------------------------------------------------------------------------
# Screen 4: L2 execution
# ---------------------------------------------------------------------------


def build_l2_from_bundle(
    bundle: Mapping[str, Any],
    *,
    evaluate_exit_factory: ExitEvalFactory | None = None,
    virtual_risk_rub: Decimal = Decimal("3000"),
    max_hold_by_strategy: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    l2s = bundle["l2_source"]
    out = compute_l2_from_parts(
        cards=l2s["cards"],
        revoked_nonces=set(l2s["revoked_nonces"]),
        audit_events=l2s["audit_events"],
        orders=l2s["orders"],
        fills=l2s["fills"],
        reason_by_order_uuid=l2s["reason_by_order_uuid"],
        cycles_by_nonce=bundle["cycles_by_nonce"],
        bars_map=bundle["bars_map"],
        lot_size_by_uid=bundle["lot_size_by_uid"],
        max_hold_by_strategy=max_hold_by_strategy or {},
        risk_reject_top=l2s["risk_reject_top"],
        now=bundle["as_of_dt"],
        excluded_non_trio_approvals_count=int(l2s["excluded_non_trio_approvals_count"]),
        excluded_drill_trio_approvals_count=int(l2s["excluded_drill_trio_approvals_count"]),
        virtual_risk_rub=virtual_risk_rub,
        session_close_by_date=bundle.get("session_close_by_date"),
        evaluate_exit_factory=evaluate_exit_factory,
        sandbox_env_label="ПЕСОЧНИЦА",
    )
    out["health"] = bundle["health"]
    return out


# ---------------------------------------------------------------------------
# Screens 5 & 6: Pipeline / Lab and Approvals / Change log
# ---------------------------------------------------------------------------


def _num_from_metric(m: Mapping[str, Any], key: str) -> Decimal | None:
    raw = m.get(key)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        d = Decimal(str(raw))
        return d if d.is_finite() else None
    except Exception:
        return None


def _candidate_stage_metrics(
    strategy_id: str,
    latest_is_oos: Mapping[str, Any],
) -> dict[str, Any]:
    ent = latest_is_oos.get(strategy_id) or {}
    is_r = ent.get("IS") if isinstance(ent.get("IS"), Mapping) else None
    oos_r = ent.get("OOS") if isinstance(ent.get("OOS"), Mapping) else None
    is_m = is_r.get("metrics") if is_r and isinstance(is_r.get("metrics"), Mapping) else {}
    oos_m = oos_r.get("metrics") if oos_r and isinstance(oos_r.get("metrics"), Mapping) else {}

    def pick(key: str) -> Any:
        return oos_m.get(key) if oos_m.get(key) is not None else is_m.get(key)

    return {
        "history_months": pick("history_months"),
        "is_trades": is_m.get("closed_cycles"),
        "oos_trades": oos_m.get("closed_cycles"),
        "is_sharpe": is_m.get("sharpe_periodic"),
        "oos_sharpe": oos_m.get("sharpe_periodic"),
        "oos_is_ratio": None,
        "psr": oos_m.get("psr"),
        "dsr": oos_m.get("dsr"),
        "param_plateau_ok": oos_m.get("param_plateau_ok"),
        "oos_pf": oos_m.get("pf_net"),
        "max_drawdown_pct": oos_m.get("max_drawdown_pct"),
        "_has_is_trial": is_r is not None,
        "_has_oos_trial": oos_r is not None,
        "_oos_finished_at": oos_r.get("finished_at") if oos_r else None,
    }


def _day_realized_dd_pct(sc: Mapping[str, Any], as_of: datetime) -> float | None:
    today_iso = as_of.astimezone(MSK).date().isoformat()
    day_start_eq = _d(sc.get("day_start_equity_rub"))
    if day_start_eq <= 0:
        return None
    closed_today = sorted(
        [
            c
            for c in sc["enriched_cycles"]
            if c.get("status") == "CLOSED" and str(c.get("closed_date_msk")) == today_iso
        ],
        key=lambda c: str(c.get("closed_at") or ""),
    )
    if not closed_today:
        return 0.0
    eq = day_start_eq
    peak = eq
    max_dd = ZERO
    for c in closed_today:
        eq += _d(c["net_pnl_rub"])
        peak = max(peak, eq)
        if peak > 0:
            max_dd = max(max_dd, (peak - eq) / peak * Decimal("100"))
    return float(round(max_dd, 4))


def _stage_target_gates(stage: str, sm: Mapping[str, Any]) -> dict[str, Any]:
    from moex_agent.research.evolution_policy import ALLOWED_STAGE_TRANSITIONS

    targets = sorted(ALLOWED_STAGE_TRANSITIONS.get(stage, set()))
    out: dict[str, Any] = {}
    for tgt in targets:
        m = dict(sm)
        m["spec_complete"] = True
        m["cemetery_clear"] = True
        m["hypothesis_registered"] = True
        m.setdefault("planned_size_mult", 0.25)
        m.setdefault("version_tagged", True)
        out[tgt] = evaluate_stage_gate(tgt, m)
    return out


def build_pipeline_from_bundle(
    bundle: Mapping[str, Any], *, journal_state: Mapping[str, Any]
) -> dict[str, Any]:
    from moex_agent.research.evolution_policy import ALLOWED_STAGE_TRANSITIONS

    strategies = list(bundle["strategies"])
    as_of = bundle["as_of_dt"]
    latest_is_oos = bundle["trials"].get("latest_is_oos_by_strategy") or {}
    trials = bundle["trials"]

    base_items_by_stage: dict[str, list[dict[str, Any]]] = {st: [] for st in STAGES}
    cand_list = list(journal_state.get("candidates") or [])
    for sc in strategies:
        sid = str(sc["strategy_id"])
        base_cid = f"base-{sid}"
        # Find registered base candidate entry in journal if exists
        bcand = next((c for c in cand_list if str(c.get("candidate_id")) == base_cid), None)
        stage = str(bcand["stage"]) if bcand is not None else "PROMOTION"
        s_all = summarize_enriched_cycles(sc["enriched_cycles"], include_bootstrap=False)
        day_dd_pct = _day_realized_dd_pct(sc, as_of)

        # Recent window up to 100 closed cycles for Probation trigger check
        closed_all = sorted(
            [c for c in sc["enriched_cycles"] if c.get("status") == "CLOSED"],
            key=lambda c: str(c.get("closed_at") or ""),
        )
        recent_win = closed_all[-100:]
        win_n = len(recent_win)
        r_vals = [
            Decimal(str(c["r_multiple"])) for c in recent_win if c.get("r_multiple") is not None
        ]
        exp_win = sum(r_vals, ZERO) / Decimal(len(r_vals)) if r_vals else None
        pf_win = s_all.get("profit_factor_net") if win_n < 100 else None
        if win_n >= 100:
            from moex_agent.analytics.quant_cycles import summarize_enriched_cycles as _sum_c

            pf_win = _sum_c(recent_win, include_bootstrap=False).get("profit_factor_net")

        sm_bt = _candidate_stage_metrics(sid, latest_is_oos)
        # Probation metrics
        dd_mult: Decimal | None = None
        oos_dd_pct = sm_bt.get("max_drawdown_pct")
        if oos_dd_pct is not None and _d(str(oos_dd_pct)) > 0:
            hist_dd_rub = (_d(str(oos_dd_pct)) / Decimal("100")) * Decimal("1000000")
            cur_dd_rub = _d(s_all.get("current_drawdown_rub"))
            dd_mult = cur_dd_rub / hist_dd_rub if hist_dd_rub > 0 else None
        prob_gate = evaluate_stage_gate(
            "PROBATION",
            {
                "window_trades": win_n,
                "expectancy_r_window": exp_win,
                "pf_window": pf_win,
                "dd_vs_avg_hist_maxdd": dd_mult,
            },
        )
        hk = evaluate_hard_kill_switch(
            day_drawdown_pct=_d(str(day_dd_pct)) if day_dd_pct is not None else None
        )
        bt_gate = evaluate_stage_gate("SHADOW", sm_bt) if sm_bt.get("_has_oos_trial") else None

        item = {
            "card_kind": "base_strategy",
            "candidate_id": base_cid,
            "strategy_id": sid,
            "target_strategy_id": sid,
            "name_ru": sc.get("label_ru"),
            "stage": stage,
            "stage_label_ru": STAGE_LABELS_RU.get(stage, stage),
            "is_base": True,
            "version_id": sc.get("current_code_version") or "sandbox-trio-v1",
            "base_version_id": sc.get("current_code_version") or "sandbox-trio-v1",
            "closed_cycles": len(closed_all),
            "net_pnl_rub": s_all["net_pnl_rub"],
            "pf_net": s_all["profit_factor_net"],
            "pf_infinite": s_all["pf_net_infinite"],
            "expectancy_r": s_all["expectancy_r"],
            "max_drawdown_pct": s_all["max_drawdown_pct"],
            "sample_maturity": s_all["sample_maturity"],
            "day_drawdown_pct": day_dd_pct,
            "hard_kill_check": hk,
            "probation_trigger_gate": prob_gate,
            "shadow_backtest_gate_from_trials": bt_gate,
            "allowed_next_stages": sorted(ALLOWED_STAGE_TRANSITIONS.get(stage, set())),
            "stage_metrics": {
                k: v
                for k, v in {
                    **sm_bt,
                    "window_trades": win_n,
                    "expectancy_r_window": str(exp_win) if exp_win is not None else None,
                    "pf_window": str(pf_win) if pf_win is not None else None,
                    "dd_vs_avg_hist_maxdd": str(dd_mult) if dd_mult is not None else None,
                }.items()
                if not str(k).startswith("_")
            },
            "target_gates": _stage_target_gates(
                stage,
                {
                    **sm_bt,
                    "window_trades": win_n,
                    "expectancy_r_window": exp_win,
                    "pf_window": pf_win,
                    "dd_vs_avg_hist_maxdd": dd_mult,
                },
            ),
            "progress_note_ru": "Базовая стратегия S1–S3 в песочнице. Показаны реальные циклы, дневной риск-стоп и проверка триггеров Probation/Hard-Kill (решения по карантину принимает человек).",
        }
        base_items_by_stage.setdefault(stage, []).append(item)
    # Candidate cards from journal (non-base)
    candidate_cards: list[dict[str, Any]] = []
    for c in cand_list:
        if str(c.get("candidate_id") or "").startswith("base-"):
            continue
        stg = str(c.get("stage") or "IDEA")
        if stg not in STAGE_LABELS_RU:
            stg = "IDEA"
        sid = str(c.get("strategy_id") or "")
        sm = _candidate_stage_metrics(sid, latest_is_oos)
        allowed_targets = sorted(ALLOWED_STAGE_TRANSITIONS.get(stg, set()))
        sm_clean = {k: v for k, v in sm.items() if not str(k).startswith("_")}
        target_gates = _stage_target_gates(stg, sm_clean)

        # Progress vs stage thresholds (honest zeros / None from real trial counts)
        if stg in ("IDEA", "BACKTEST"):
            req_n = 50
            cur_n = int(_d(sm.get("oos_trades") or 0))
            prog_label = f"OOS циклов: {cur_n} / {req_n} (для мягких выводов)"
        elif stg == "SHADOW":
            req_n = 60
            cur_n = 0
            prog_label = "Shadow сделок в живом контуре: учёт подключается при развёртывании Shadow (не выдумывается)"
        elif stg == "CANARY":
            req_n = 40
            cur_n = 0
            prog_label = (
                "Canary циклов с Version ID кандидата: учёт по циклам при развёртывании Canary"
            )
        else:
            req_n = 0
            cur_n = 0
            prog_label = STAGE_LABELS_RU[stg]

        m_fin = {
            "oos_pf": sm.get("oos_pf"),
            "oos_trades": sm.get("oos_trades"),
            "oos_sharpe": sm.get("oos_sharpe"),
            "psr": sm.get("psr"),
            "dsr": sm.get("dsr"),
            "history_months": sm.get("history_months"),
        }
        cc = {
            "card_kind": "candidate",
            "candidate_id": c["candidate_id"],
            "strategy_id": sid,
            "target_strategy_id": sid,
            "name_ru": c.get("name_ru") or sid,
            "stage": stg,
            "stage_label_ru": STAGE_LABELS_RU[stg],
            "is_base": False,
            "version_id": c.get("version_id"),
            "base_version_id": c.get("version_id"),
            "spec": c.get("spec") or {},
            "hypothesis_short_ru": str(
                (c.get("spec") or {}).get("alpha_rationale")
                or (c.get("spec") or {}).get("entry_rule")
                or "—"
            )[:220],
            "progress": {"current": cur_n, "target": req_n, "label_ru": prog_label},
            "metrics": m_fin,
            "sample_maturity": maturity_badge(int(_d(sm.get("oos_trades") or 0))),
            "allowed_next_stages": allowed_targets,
            "stage_metrics": sm_clean,
            "target_gates": target_gates,
            "has_trials_data": bool(sm.get("_has_oos_trial")),
            "trials_hint_ru": None
            if sm.get("_has_oos_trial")
            else "Для этого strategy_id пока нет COMPLETED OOS испытаний в experiment_trials — запустите scripts/run_trio_backtest.py с --strategy-id этого кандидата (или зарегистрируйте соответствие). Без прогонов критерии перехода честно красные.",
            "history": c.get("history") or [],
            "registered_at": c.get("registered_at"),
        }
        candidate_cards.append(cc)
        base_items_by_stage.setdefault(stg, []).append(cc)

    kanban_columns = [
        {
            "stage": st,
            "label_ru": STAGE_LABELS_RU[st],
            "items": base_items_by_stage.get(st, []),
            "count": len(base_items_by_stage.get(st, [])),
        }
        for st in STAGES
    ]

    # Human-in-the-loop effectiveness tracker from real deployed proposals and real cycles.
    all_cycles = [c for s in strategies for c in s["enriched_cycles"]]
    eff_items: list[dict[str, Any]] = []
    for pr in journal_state.get("proposals") or []:
        dep = pr.get("deployment")
        if not isinstance(dep, Mapping):
            continue
        ver = str(dep.get("deployed_version_id") or "")
        dep_at_s = str(dep.get("deployed_at") or pr.get("created_at") or "")
        dep_at = datetime.fromisoformat(dep_at_s.replace("Z", "+00:00")).astimezone(UTC)
        post_c = [
            c
            for c in all_cycles
            if str(c.get("version_id") or "") == ver and c.get("status") == "CLOSED"
        ]
        target_sid = str(pr.get("target_strategy_id") or "")
        pre_c = [
            c
            for c in all_cycles
            if (target_sid in ("portfolio-trio", "") or str(c.get("strategy_id")) == target_sid)
            and str(c.get("version_id") or "") != ver
            and c.get("closed_at") is not None
            and datetime.fromisoformat(str(c["closed_at"]).replace("Z", "+00:00")).astimezone(UTC)
            < dep_at
            and c.get("status") == "CLOSED"
        ]
        post_sum = summarize_enriched_cycles(post_c, include_bootstrap=False)
        pre_sum = summarize_enriched_cycles(pre_c[-200:], include_bootstrap=False)
        n_post = int(post_sum["closed_cycles"])
        milestones = []
        for milestone_n in (20, 50, 100):
            reached = n_post >= milestone_n
            milestones.append(
                {
                    "milestone_cycles": milestone_n,
                    "reached": reached,
                    "current_n": n_post,
                    "progress_label": f"{min(n_post, milestone_n)}/{milestone_n}"
                    if not reached
                    else f"{n_post} (порог {milestone_n} достигнут)",
                    "expectancy_r_at_now": post_sum["expectancy_r"],
                    "pf_at_now": post_sum["profit_factor_net"],
                    "pf_infinite": post_sum["pf_net_infinite"],
                    "verdict_ru": (
                        "Выборка порога собрана — сравните Expectancy R и бейдж зрелости (при ДИ, захватывающем 0, эффект считается недоказанным)"
                        if reached
                        else f"Собрано {n_post} из {milestone_n} сделок новой версии — вывод о том, сработала ли правка, преждевременен"
                    ),
                }
            )
        d_exp = None
        if post_sum["expectancy_r"] is not None and pre_sum["expectancy_r"] is not None:
            d_exp = round(float(post_sum["expectancy_r"]) - float(pre_sum["expectancy_r"]), 4)
        eff_items.append(
            {
                "proposal_id": pr["proposal_id"],
                "title": pr["title"],
                "kind": pr["kind"],
                "deployed_version_id": ver,
                "config_sha256": dep.get("config_sha256"),
                "deployment_mode": dep.get("deployment_mode"),
                "deployed_at": dep_at_s,
                "post_metrics": post_sum,
                "pre_control_metrics_summary": {
                    "closed_cycles": pre_sum["closed_cycles"],
                    "expectancy_r": pre_sum["expectancy_r"],
                    "profit_factor_net": pre_sum["profit_factor_net"],
                },
                "delta_expectancy_r_vs_pre": d_exp,
                "sample_maturity": post_sum["sample_maturity"],
                "milestones": milestones,
            }
        )

    evaluated_20plus = [e for e in eff_items if int(e["post_metrics"]["closed_cycles"]) >= 20]
    pos_delta_cnt = sum(
        1
        for e in evaluated_20plus
        if e["delta_expectancy_r_vs_pre"] is not None and e["delta_expectancy_r_vs_pre"] > 0
    )
    eff_summary_ru = (
        f"Подтверждённых внедрений через журнал: {len(eff_items)}. Достигли порога >=20 сделок новой Version ID: {len(evaluated_20plus)}"
        + (
            f" (положительный Δ Expectancy R против периода до внедрения у {pos_delta_cnt} из {len(evaluated_20plus)} — ориентир, не доказательство при малом N)."
            if evaluated_20plus
            else " — процент «сработавших правок» не выводится до достижения минимума 20 сделок (—)."
        )
    )

    family_summary = [
        {
            "experiment_family": fam,
            "n_trials": cnt,
            "n_completed": int((trials.get("family_completed_counts") or {}).get(fam, 0)),
        }
        for fam, cnt in sorted((trials.get("family_counts") or {}).items())
    ]

    recent_trials_public = []
    for tr in trials.get("recent_trials") or []:
        m_d = tr.get("metrics") if isinstance(tr.get("metrics"), Mapping) else {}
        recent_trials_public.append(
            {
                **{k: v for k, v in tr.items() if k not in ("params", "metrics")},
                "params": tr.get("params") or {},
                "metrics_summary": {
                    "closed_cycles": m_d.get("closed_cycles") if isinstance(m_d, Mapping) else None,
                    "pf_net": m_d.get("pf_net") if isinstance(m_d, Mapping) else None,
                    "expectancy_r": m_d.get("expectancy_r") if isinstance(m_d, Mapping) else None,
                    "sharpe_periodic": m_d.get("sharpe_periodic")
                    if isinstance(m_d, Mapping)
                    else None,
                    "max_drawdown_pct": m_d.get("max_drawdown_pct")
                    if isinstance(m_d, Mapping)
                    else None,
                    "psr": m_d.get("psr") if isinstance(m_d, Mapping) else None,
                    "dsr": m_d.get("dsr") if isinstance(m_d, Mapping) else None,
                    "history_months": m_d.get("history_months")
                    if isinstance(m_d, Mapping)
                    else None,
                    "param_plateau_ok": m_d.get("param_plateau_ok")
                    if isinstance(m_d, Mapping)
                    else None,
                },
                "metrics_raw": m_d,
                "counts_in_n_trials": True,
            }
        )

    proposals_all = list(journal_state.get("proposals") or [])
    pending_list = [p for p in proposals_all if p["status"] == "PENDING"]
    expired_list = [p for p in proposals_all if p["status"] == "EXPIRED"]
    history_list = [p for p in proposals_all if p["status"] not in ("PENDING", "EXPIRED")]

    return {
        "as_of": bundle["as_of"],
        "active_dev_limit": {
            "current": journal_state.get("stats", {}).get("active_new_ideas", 0),
            "max": 3,
            "rule_ru": "Не более 3 новых идей одновременно в активных стадиях IDEA/BACKTEST/SHADOW/CANARY.",
        },
        "kanban": kanban_columns,
        "stage_machine_ru": "Идея → Бэктест → Shadow → Canary → Promotion (решение человека) → Probation → Retirement. Мгновенного перетаскивания нет: выбор целевой стадии создаёт заявку с расчётом критериев и TTL, а применение перехода проверяет сервер.",
        "lab_trials": {
            "n_trials_total": int(trials.get("total_n_trials") or 0),
            "source_note_ru": trials.get("source_table") or "experiment_trials",
            "family_summary": family_summary,
            "recent_trials": recent_trials_public,
            "backtest_summaries": list(trials.get("backtest_summaries") or []),
            "history_depth_note_ru": "Локальные 5m бары в БД покрывают короткое окно с 26.12.2026 — критерий «история ≥ 6 мес.» для таких окон НЕ выполняется (красная галочка в гейте, а не скрытая подмена). Полные бэктесты 6–12 мес. запускаются скриптом с --source iss-1m (агрегация официальных 1m свечей MOEX ISS в 5m по основной сессии с дисковым кэшем и PIT lot_size).",
            "run_command_examples": [
                "docker exec investing-app-1 python scripts/run_trio_backtest.py --strategy-id trio_donchian_rvol_5m_v1 --source db",
                'docker exec investing-app-1 python scripts/run_trio_backtest.py --strategy-id trio_bb_rsi_reversion_5m_v1 --source iss-1m --iss-months 6 --top-n 12 --params-json \'{"rsi_long_max":"32"}\' --with-plateau',
            ],
            "n_trials_dsr_note_ru": "Повторный просмотр уже посчитанного варианта (тот же params_sha256 + dataset_hash + split) использует сохранённый COMPLETED результат из experiment_trials и НЕ накручивает N_trials. Каждый новый набор параметров/новые данные регистрируются отдельным испытанием (включая соседей для проверки плато и неуспешные запуски — run_registered_experiment пишет и FAILED).",
        },
        "cemetery": journal_state.get("cemetery") or [],
        "cemetery_rules_ru": "Кладбище пополняется при переводе кандидата в RETIREMENT (с причиной, тегами и fingerprint механической спецификации). Повторная регистрация той же спецификации блокируется сервером (409 HYPOTHESIS_CEMETERY_DUPLICATE), если не указаны новые аргументы >=20 символов.",
        "approvals": {
            "stats": journal_state.get("stats") or {},
            "pending": pending_list,
            "expired": expired_list,
            "history": history_list,
            "ttl_guardrail_ru": "TTL заявки 12–24 ч (по умолчанию 18 ч). Просроченную заявку сервер НЕ позволяет одобрить или отправить в Shadow — только «Попросить пересчёт» (создаёт новую заявку с metrics_stale=true; одобрить её можно будет только после свежего пересчёта метрик агентом/скриптом).",
            "guardrails_list_ru": [
                "Риск-лимиты (risk_limit_change) НИКОГДА не применяются кнопкой дашборда: только ручной YAML + assert_config_change_permitted + HumanAdrApproval(ADR-XXXX).",
                "Отклонение требует комментария — он записывается в audit_log и показывается агенту при следующих заявках.",
                "Change Budget: <=3 параметров в заявке и суммарно <=3 различных параметров на стратегию в день; не более одной активной PENDING-заявки на стратегию одновременно.",
                "Одобрение фиксирует решение человека в журнале и НЕ меняет код/конфиг рисков и НЕ отправляет ордера. Факт внедрения подтверждается отдельно (Version ID + config SHA-256) и только после этого попадает в реестр «Правки, которые реально сработали».",
            ],
        },
        "change_effectiveness": {
            "summary_ru": eff_summary_ru,
            "items": eff_items,
            "milestone_rule_ru": "Автоматическая оценка эффекта внедрённой правки через 20 / 50 / 100 закрытых циклов нового Version ID в сравнении с контрольным окном до внедрения. Процент успешных правок считается только по внедрениям с >=20 сделками.",
        },
    }
