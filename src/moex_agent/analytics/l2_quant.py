"""L2 execution & operator analytics: funnel, reaction, slippage, Selection Bias, risk blocks.

Pure computation functions (`compute_l2_from_parts`, `compute_risk_reject_counterfactual`) take
plain dicts and are unit-testable without a DB. Loader `load_l2_source_data` is read-only SQL.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import time
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Connection

from moex_agent.analytics.ledger_commissions import (
    allocate_order_commission_to_fills,
    load_ledger_order_commissions,
)
from moex_agent.analytics.quant_cycles import (
    PHASE_LABELS_RU,
    session_phase_for,
)
from moex_agent.analytics.quant_regime import atr_at_ts_from_bars
from moex_agent.analytics.quant_stats import (
    ZERO,
    finite_float,
    maturity_badge,
    money_str,
    quantile_floats,
    wilson_interval,
)
from moex_agent.analytics.risk_labels import (
    l2_label_ru,
    order_reason_label_ru,
    risk_label_ru,
)
from moex_agent.research.counterfactual_sim import simulate_counterfactual_trade

HUNDRED = Decimal("100")
TEN_K = Decimal("10000")
MSK = ZoneInfo("Europe/Moscow")

ExitEvalFactory = Callable[
    [str, Sequence[Mapping[str, Any]], Mapping[str, Any]],
    Callable[[Any, int], bool] | None,
]


def _d(v: Any) -> Decimal:
    if v is None:
        return ZERO
    return v if isinstance(v, Decimal) else Decimal(str(v))


def _num(v: Any) -> Decimal | None:
    if v is None:
        return None
    return _d(v)


def _compact_group_metrics(cycles: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Cycles rows with status/net_pnl_rub/r_multiple (Decimal or float/str or None)."""
    closed = [c for c in cycles if str(c.get("status")) == "CLOSED"]
    n = len(closed)
    wins = sum(1 for c in closed if _d(c.get("net_pnl_rub")) > 0)
    gains = sum((_d(c.get("net_pnl_rub")) for c in closed if _d(c.get("net_pnl_rub")) > 0), ZERO)
    losses = -sum((_d(c.get("net_pnl_rub")) for c in closed if _d(c.get("net_pnl_rub")) < 0), ZERO)
    pf = gains / losses if losses > 0 else None
    pf_inf = losses == 0 and gains > 0
    r_vals = [_d(c.get("r_multiple")) for c in closed if c.get("r_multiple") is not None]
    exp_r = sum(r_vals, ZERO) / Decimal(len(r_vals)) if r_vals else None
    net_sum = sum((_d(c.get("net_pnl_rub")) for c in closed), ZERO)
    exp_rub = net_sum / Decimal(n) if n else None
    return {
        "n_cycles": n,
        "n_r": len(r_vals),
        "wins": wins,
        "win_rate": finite_float(Decimal(wins) / Decimal(n), 4) if n else None,
        "win_rate_ratio": f"{wins}/{n}" if n else None,
        "profit_factor": finite_float(pf, 4) if pf is not None else None,
        "pf_infinite": pf_inf,
        "expectancy_r": finite_float(exp_r, 4) if exp_r is not None else None,
        "expectancy_rub": finite_float(exp_rub, 2) if exp_rub is not None else None,
        "net_pnl_rub": money_str(net_sum),
        "sample_maturity": maturity_badge(n),
    }


def _compact_from_cf_results(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    closed = [r for r in results if r.get("simulated") and r.get("closed")]
    n = len(closed)
    r_vals = [_d(r["r_multiple"]) for r in closed if r.get("r_multiple") is not None]
    net_sum = sum((_d(r.get("net_pnl_rub_virtual")) for r in closed), ZERO)
    gains = sum(
        (_d(r.get("net_pnl_rub_virtual")) for r in closed if _d(r.get("net_pnl_rub_virtual")) > 0),
        ZERO,
    )
    losses = -sum(
        (_d(r.get("net_pnl_rub_virtual")) for r in closed if _d(r.get("net_pnl_rub_virtual")) < 0),
        ZERO,
    )
    pf = gains / losses if losses > 0 else None
    wins = sum(1 for r in closed if _d(r.get("net_pnl_rub_virtual")) > 0)
    exp_r = sum(r_vals, ZERO) / Decimal(len(r_vals)) if r_vals else None
    exp_rub = net_sum / Decimal(n) if n else None
    return {
        "n_cycles": n,
        "n_r": len(r_vals),
        "wins": wins,
        "win_rate": finite_float(Decimal(wins) / Decimal(n), 4) if n else None,
        "win_rate_ratio": f"{wins}/{n}" if n else None,
        "profit_factor": finite_float(pf, 4) if pf is not None else None,
        "pf_infinite": losses == 0 and gains > 0,
        "expectancy_r": finite_float(exp_r, 4) if exp_r is not None else None,
        "expectancy_rub": finite_float(exp_rub, 2) if exp_rub is not None else None,
        "net_pnl_rub_virtual": money_str(net_sum),
        "sample_maturity": maturity_badge(n),
    }


def _conv_block(k: int, n: int) -> dict[str, Any]:
    lo, hi = wilson_interval(k, n)
    return {
        "k": int(k),
        "n": int(n),
        "pct": finite_float(Decimal(k) / Decimal(n) * HUNDRED, 2) if n > 0 else None,
        "ci95_low_pct": round(lo * 100.0, 2) if lo is not None else None,
        "ci95_high_pct": round(hi * 100.0, 2) if hi is not None else None,
    }


def _last_closed_close_before(bars: Sequence[Mapping[str, Any]], ts: Any) -> Decimal | None:
    best_en: Any = None
    best_c: Decimal | None = None
    for b in bars:
        en = b.get("end_ts")
        if en is None or ts is None or en > ts:
            continue
        av = b.get("available_ts")
        if av is not None and av > ts:
            continue
        if best_en is None or en > best_en:
            best_en = en
            best_c = _d(b["close"])
    return best_c


def compute_l2_from_parts(
    *,
    cards: Sequence[Mapping[str, Any]],
    revoked_nonces: set[str],
    audit_events: Sequence[Mapping[str, Any]],
    orders: Sequence[Mapping[str, Any]],
    fills: Sequence[Mapping[str, Any]],
    reason_by_order_uuid: Mapping[str, str],
    cycles_by_nonce: Mapping[str, Sequence[Mapping[str, Any]]],
    bars_map: Mapping[str, Sequence[Mapping[str, Any]]],
    lot_size_by_uid: Mapping[str, int],
    max_hold_by_strategy: Mapping[str, int],
    risk_reject_top: Sequence[Mapping[str, Any]],
    now: Any,
    excluded_non_trio_approvals_count: int = 0,
    excluded_drill_trio_approvals_count: int = 0,
    virtual_risk_rub: Decimal = Decimal("3000"),
    session_close_by_date: Mapping[str, time] | None = None,
    evaluate_exit_factory: ExitEvalFactory | None = None,
    sandbox_env_label: str = "ПЕСОЧНИЦА",
) -> dict[str, Any]:
    ev_by_nonce: dict[str, list[Mapping[str, Any]]] = {}
    for ev in audit_events:
        nc = ev.get("nonce")
        if nc is not None:
            ev_by_nonce.setdefault(str(nc), []).append(ev)

    orders_by_intent = {str(o["intent_id"]): o for o in orders if o.get("intent_id") is not None}
    orders_by_uuid = {str(o["order_uuid"]): o for o in orders if o.get("order_uuid") is not None}
    fills_by_order: dict[str, list[Mapping[str, Any]]] = {}
    for f in fills:
        fills_by_order.setdefault(str(f["order_uuid"]), []).append(f)

    issued_total = len(cards)
    revoked_cards = [c for c in cards if str(c["nonce"]) in revoked_nonces]
    delivered = [c for c in cards if str(c["nonce"]) not in revoked_nonces]

    pending_active: list[Mapping[str, Any]] = []
    expired_no_click: list[Mapping[str, Any]] = []
    clicked_cards: list[Mapping[str, Any]] = []
    expired_with_late_attempt: list[Mapping[str, Any]] = []
    late_attempt_latencies: list[float] = []

    reaction_s_list: list[float] = []
    ttl_s_list: list[float] = []
    last_20pct_ttl_clicks = 0
    hist_edges: list[tuple[str, float, float]] = [
        ("0–15 с", 0.0, 15.0),
        ("15–30 с", 15.0, 30.0),
        ("30–60 с", 30.0, 60.0),
        ("60–120 с", 60.0, 120.0),
        ("120–180 с", 120.0, 180.0),
        ("180+ с", 180.0, float("1e12")),
    ]
    hist_counts = [0] * len(hist_edges)

    clicked_price_evaluable = 0
    clicked_after_0_3_atr = 0

    submitted_intents: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    clicked_not_submitted_reasons: dict[str, int] = {}

    for c in delivered:
        nonce = str(c["nonce"])
        created = c["created_at"]
        expires = c["expires_at"]
        used = c.get("used_at")
        evs = ev_by_nonce.get(nonce, [])
        late_evs = [
            e
            for e in evs
            if e.get("event_type") == "l2_callback_rejected" and e.get("code") == "APPROVAL_EXPIRED"
        ]

        if used is None:
            if expires > now:
                pending_active.append(c)
            else:
                expired_no_click.append(c)
                if late_evs:
                    expired_with_late_attempt.append(c)
                    first_late = min(e["occurred_at"] for e in late_evs)
                    late_attempt_latencies.append(max(0.0, (first_late - created).total_seconds()))
            continue

        clicked_cards.append(c)
        r_sec = max(0.0, (used - created).total_seconds())
        ttl_sec = max(1.0, (expires - created).total_seconds())
        reaction_s_list.append(r_sec)
        ttl_s_list.append(ttl_sec)
        if r_sec >= 0.8 * ttl_sec:
            last_20pct_ttl_clicks += 1
        placed = False
        for hi, (_lbl, lo_b, hi_b) in enumerate(hist_edges):
            if lo_b <= r_sec < hi_b:
                hist_counts[hi] += 1
                placed = True
                break
        if not placed:
            hist_counts[-1] += 1

        # Price runaway before click (> 0.3 ATR in signal direction)
        uid = str(c["instrument_uid"])
        u_bars = bars_map.get(uid, [])
        atr_card = atr_at_ts_from_bars(u_bars, created)
        px_click = _last_closed_close_before(u_bars, used)
        card_px = _num(c.get("card_price"))
        if (
            atr_card is not None
            and atr_card > 0
            and px_click is not None
            and card_px is not None
            and card_px > 0
        ):
            clicked_price_evaluable += 1
            runaway = (
                (px_click - card_px) if str(c.get("direction")) == "LONG" else (card_px - px_click)
            )
            if runaway > Decimal("0.3") * atr_card:
                clicked_after_0_3_atr += 1

        # Order submitted?
        order: Mapping[str, Any] | None = None
        if c.get("consumed_by_intent_id") is not None:
            order = orders_by_intent.get(str(c["consumed_by_intent_id"]))
        if order is None:
            sub_evs = [
                e for e in evs if e.get("event_type") == "l2_order_submitted" and e.get("intent_id")
            ]
            if sub_evs:
                iid = str(sub_evs[0]["intent_id"])
                order = orders_by_intent.get(iid)
                if order is None:
                    for ou, oo in orders_by_uuid.items():
                        if str(oo.get("intent_id")) == iid:
                            order = orders_by_uuid[ou]
                            break

        if order is not None:
            submitted_intents.append((c, order))
        else:
            reason_codes = [
                str(e["code"])
                for e in evs
                if e.get("code")
                and e.get("event_type")
                in (
                    "l2_consumed_but_risk_blocked",
                    "l2_consumed_not_submitted",
                    "l2_order_rejected_after_callback",
                    "l2_nonce_not_consumed_by_submitter",
                    "l2_order_rejected_after_risk",
                )
            ]
            if reason_codes:
                for rc in sorted(set(reason_codes)):
                    lbl = l2_label_ru(rc)
                    clicked_not_submitted_reasons[lbl] = (
                        clicked_not_submitted_reasons.get(lbl, 0) + 1
                    )
            else:
                lbl = "Нажата и поглощена, но ордер не создан: подробной записи отказа в audit_log нет (старая запись / досрочное снятие)"
                clicked_not_submitted_reasons[lbl] = clicked_not_submitted_reasons.get(lbl, 0) + 1

    submitted_count = len(submitted_intents)
    full_fills = 0
    partial_fills = 0
    unfilled_orders = 0
    unfilled_reasons: dict[str, int] = {}

    slip_rows_by_side: dict[str, list[dict[str, Any]]] = {"BUY": [], "SELL": []}
    slip_rows_by_phase: dict[str, list[dict[str, Any]]] = {}
    all_slip_bps: list[float] = []

    is_slip_total = ZERO
    is_unfilled_total = ZERO
    is_comm_total = ZERO
    is_orders_included = 0
    is_orders_excluded_missing = 0

    recent_orders_rows: list[dict[str, Any]] = []

    for c, order in submitted_intents:
        ouuid = str(order["order_uuid"])
        o_fills = fills_by_order.get(ouuid, [])
        filled_lots = int(order.get("filled_qty_lots") or sum(int(f["qty_lots"]) for f in o_fills))
        qty_lots = int(order.get("qty_lots") or 0)
        uid = str(c["instrument_uid"])
        ls = int(lot_size_by_uid.get(uid, 1))
        card_px = _num(c.get("card_price"))
        limit_px = _d(order.get("limit_price")) if order.get("limit_price") is not None else None
        side = str(order.get("side") or ("BUY" if str(c.get("direction")) == "LONG" else "SELL"))

        fill_vwap: Decimal | None = None
        comm_sum = sum((_d(f["commission_rub"]) for f in o_fills), ZERO)
        if o_fills:
            tot_sh = sum(Decimal(int(f["qty_lots"]) * ls) for f in o_fills)
            if tot_sh > 0:
                fill_vwap = (
                    sum((_d(f["price"]) * Decimal(int(f["qty_lots"]) * ls) for f in o_fills), ZERO)
                    / tot_sh
                )

        created = c["created_at"]
        msk_day = created.strftime("%Y-%m-%d")  # close map lookup fallback by UTC->MSK below
        msk_day = created.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat()
        phase = session_phase_for(
            created, session_close_msk=(session_close_by_date or {}).get(msk_day)
        )

        slip_bps_card: Decimal | None = None
        slip_rub_card: Decimal | None = None
        slip_atr_val: float | None = None
        price_impr_limit_bps: Decimal | None = None
        if fill_vwap is not None and card_px is not None and card_px > 0:
            adv_diff = (fill_vwap - card_px) if side == "BUY" else (card_px - fill_vwap)
            slip_bps_card = adv_diff / card_px * TEN_K
            slip_rub_card = adv_diff * Decimal(filled_lots * ls)
            all_slip_bps.append(float(slip_bps_card))
            atr_card = atr_at_ts_from_bars(bars_map.get(uid, []), created)
            if atr_card is not None and atr_card > 0:
                slip_atr_val = float(round(abs(fill_vwap - card_px) / atr_card, 4))
            row_slip = {
                "ticker": c.get("ticker"),
                "side": side,
                "slip_bps": float(round(slip_bps_card, 4)),
                "slip_rub": money_str(slip_rub_card),
                "slip_atr": slip_atr_val,
            }
            slip_rows_by_side.setdefault(side, []).append(row_slip)
            slip_rows_by_phase.setdefault(phase, []).append(row_slip)
        if fill_vwap is not None and limit_px is not None and limit_px > 0:
            # Positive = better than limit (paid less on BUY / received more on SELL)
            price_impr_limit_bps = (
                ((limit_px - fill_vwap) if side == "BUY" else (fill_vwap - limit_px))
                / limit_px
                * TEN_K
            )

        if filled_lots > 0:
            if filled_lots >= qty_lots and qty_lots > 0:
                full_fills += 1
            else:
                partial_fills += 1
        else:
            unfilled_orders += 1
            lbl = order_reason_label_ru(
                reason_by_order_uuid.get(ouuid), str(order.get("status") or "")
            )
            unfilled_reasons[lbl] = unfilled_reasons.get(lbl, 0) + 1

        # Implementation Shortfall (vs card decision price, positive = cost to trader)
        if card_px is not None and card_px > 0:
            mark_now = _last_closed_close_before(bars_map.get(uid, []), now)
            unf_sh = Decimal(max(0, qty_lots - filled_lots) * ls)
            slip_part = slip_rub_card if slip_rub_card is not None else ZERO
            comm_part = comm_sum
            if unf_sh > 0 and mark_now is not None:
                opp_per_share = (mark_now - card_px) if side == "BUY" else (card_px - mark_now)
                unf_part = max(ZERO, opp_per_share) * unf_sh
                is_complete = True
            elif unf_sh == 0:
                unf_part = ZERO
                is_complete = True
            else:
                unf_part = ZERO
                is_complete = False
            if is_complete:
                is_slip_total += slip_part
                is_unfilled_total += unf_part
                is_comm_total += comm_part
                is_orders_included += 1
            else:
                is_orders_excluded_missing += 1
        else:
            is_orders_excluded_missing += 1

        if len(recent_orders_rows) < 60:
            recent_orders_rows.append(
                {
                    "ticker": c.get("ticker"),
                    "strategy_id": c.get("strategy_id"),
                    "nonce": str(c["nonce"]),
                    "side": side,
                    "qty_lots": qty_lots,
                    "filled_qty_lots": filled_lots,
                    "status": order.get("status"),
                    "limit_price": format(limit_px, "f") if limit_px is not None else None,
                    "fill_vwap": format(fill_vwap.quantize(Decimal("0.0001")), "f")
                    if fill_vwap is not None
                    else None,
                    "card_price": format(card_px, "f") if card_px is not None else None,
                    "slippage_vs_card_bps": float(round(slip_bps_card, 3))
                    if slip_bps_card is not None
                    else None,
                    "price_improvement_vs_limit_bps": float(round(price_impr_limit_bps, 3))
                    if price_impr_limit_bps is not None
                    else None,
                    "reason_ru": order_reason_label_ru(
                        reason_by_order_uuid.get(ouuid), str(order.get("status") or "")
                    ),
                    "created_at": order["created_at"].isoformat()
                    if order.get("created_at") is not None
                    else None,
                    "spread_note": "Спред в момент подачи заявки в таблице orders не сохраняется — показываем проскальзывание к цене карточки и лимиту",
                }
            )

    # Commission bps per side from fills of executed orders (principal-weighted)
    total_comm_rub = ZERO
    total_princ_rub = ZERO
    for c, order in submitted_intents:
        ouuid = str(order["order_uuid"])
        ls = int(lot_size_by_uid.get(str(c["instrument_uid"]), 1))
        for f in fills_by_order.get(ouuid, []):
            pr = _d(f["price"]) * Decimal(int(f["qty_lots"]) * ls)
            total_princ_rub += pr
            total_comm_rub += _d(f["commission_rub"])
    avg_comm_bps_side = (
        total_comm_rub / total_princ_rub * TEN_K if total_princ_rub > 0 else Decimal("4")
    )

    # Closed / open cycles per L2 card (for funnel step "Цикл закрыт" and Group A).
    closed_l2_cycles: list[Mapping[str, Any]] = []
    open_l2_cycles_count = 0
    seen_cyc: set[str] = set()
    for c in delivered:
        nc = str(c["nonce"])
        for cyc in cycles_by_nonce.get(nc, []):
            cid = str(cyc.get("cycle_id") or f"{nc}-{len(seen_cyc)}")
            if cid in seen_cyc:
                continue
            seen_cyc.add(cid)
            if str(cyc.get("status")) == "CLOSED":
                closed_l2_cycles.append(cyc)
            else:
                open_l2_cycles_count += 1

    def mk_step(key: str, label_ru: str, k: int, prev_n: int, deliv_n: int) -> dict[str, Any]:
        return {
            "key": key,
            "label_ru": label_ru,
            "count": k,
            "step_conversion": _conv_block(k, prev_n),
            "of_delivered": _conv_block(k, deliv_n),
        }

    d_count = len(delivered)
    funnel_steps = [
        mk_step("issued", "Выдано карточек (трио)", issued_total, max(issued_total, 0), d_count),
        mk_step(
            "delivered", "Доставлено в Telegram (без сбоя отправки)", d_count, issued_total, d_count
        ),
        mk_step(
            "clicked",
            "Нажато оператором вовремя (код принят)",
            len(clicked_cards),
            d_count,
            d_count,
        ),
        mk_step(
            "submitted",
            "Ордер отправлен в контур исполнения",
            submitted_count,
            len(clicked_cards),
            d_count,
        ),
        mk_step(
            "executed",
            "Исполнено (полностью или частично)",
            full_fills + partial_fills,
            submitted_count,
            d_count,
        ),
        mk_step(
            "closed",
            "Цикл закрыт (реализован результат)",
            len(closed_l2_cycles),
            (full_fills + partial_fills),
            d_count,
        ),
    ]
    # First step ratio should be issued relative to issued (or delivered vs issued): mark step 0 clearly.
    funnel_steps[0]["step_conversion"] = _conv_block(issued_total, issued_total)
    funnel_steps[0]["of_delivered"] = _conv_block(d_count, d_count)

    loss_branches = [
        {
            "label_ru": "Истекло без нажатия до TTL",
            "count": len(expired_no_click),
            "of_delivered_pct": finite_float(
                Decimal(len(expired_no_click)) / Decimal(d_count) * HUNDRED, 2
            )
            if d_count
            else None,
        },
        {
            "label_ru": "Ожидает нажатия прямо сейчас (TTL ещё идёт)",
            "count": len(pending_active),
            "of_delivered_pct": finite_float(
                Decimal(len(pending_active)) / Decimal(d_count) * HUNDRED, 2
            )
            if d_count
            else None,
        },
        {
            "label_ru": "Из истёкших: попытка нажатия ПОСЛЕ истечения TTL",
            "count": len(expired_with_late_attempt),
            "of_delivered_pct": finite_float(
                Decimal(len(expired_with_late_attempt)) / Decimal(d_count) * HUNDRED, 2
            )
            if d_count
            else None,
        },
        {
            "label_ru": "Нажато, но ордер не отправлен (риск/проверка/код)",
            "count": len(clicked_cards) - submitted_count,
            "of_delivered_pct": finite_float(
                Decimal(len(clicked_cards) - submitted_count) / Decimal(d_count) * HUNDRED, 2
            )
            if d_count
            else None,
        },
        {
            "label_ru": "Ордер отправлен, но 0 лотов исполнено (отмена/реджект/истёк)",
            "count": unfilled_orders,
            "of_delivered_pct": finite_float(
                Decimal(unfilled_orders) / Decimal(d_count) * HUNDRED, 2
            )
            if d_count
            else None,
        },
        {
            "label_ru": "Частичное исполнение (часть лотов не набрана)",
            "count": partial_fills,
            "of_delivered_pct": finite_float(Decimal(partial_fills) / Decimal(d_count) * HUNDRED, 2)
            if d_count
            else None,
        },
        {
            "label_ru": "Не доставлено из-за сбоя отправки Telegram (вне воронки оператора)",
            "count": len(revoked_cards),
            "of_delivered_pct": None,
        },
    ]

    slippage_by_side_out = []
    for side_key, side_label in (
        ("BUY", "Покупка (вход в лонг)"),
        ("SELL", "Продажа (вход в шорт)"),
    ):
        rows_s = slip_rows_by_side.get(side_key, [])
        vals = [float(r["slip_bps"]) for r in rows_s]
        atrs_s = [float(r["slip_atr"]) for r in rows_s if r.get("slip_atr") is not None]
        slippage_by_side_out.append(
            {
                "side": side_key,
                "label_ru": side_label,
                "n": len(vals),
                "mean_bps": round(sum(vals) / len(vals), 3) if vals else None,
                "median_bps": quantile_floats(vals, 0.5),
                "p90_bps": quantile_floats(vals, 0.9),
                "mean_atr": round(sum(atrs_s) / len(atrs_s), 4) if atrs_s else None,
                "n_with_atr": len(atrs_s),
                "note": "Положительные bps = заплатили дороже цены карточки / продали дешевле (хуже для трейдера)"
                if vals
                else "Нет исполненных сделок этой стороны для расчёта проскальзывания",
            }
        )

    slippage_by_phase_out = []
    for ph in ("OPEN", "MORNING", "MIDDAY", "US_OPEN", "EVENING", "CLOSE"):
        vals = [float(r["slip_bps"]) for r in slip_rows_by_phase.get(ph, [])]
        slippage_by_phase_out.append(
            {
                "phase": ph,
                "phase_ru": PHASE_LABELS_RU[ph],
                "n": len(vals),
                "min": round(min(vals), 3) if vals else None,
                "p25": quantile_floats(vals, 0.25),
                "median": quantile_floats(vals, 0.5),
                "p75": quantile_floats(vals, 0.75),
                "max": round(max(vals), 3) if vals else None,
            }
        )

    median_slip_bps = Decimal(str(quantile_floats(all_slip_bps, 0.5) or 0.0))

    # Selection Bias Group A: actual clicked & closed L2 cycles.
    group_a_cycles = [
        {
            "status": "CLOSED",
            "net_pnl_rub": c.get("net_pnl_rub"),
            "r_multiple": c.get("r_multiple"),
        }
        for c in closed_l2_cycles
    ]
    group_a = _compact_group_metrics(group_a_cycles)

    # Group B: expired without click (counterfactual model).
    group_b_results: list[dict[str, Any]] = []
    group_b_unresolved = 0
    skip_reasons: dict[str, int] = {}
    for c in expired_no_click:
        sid = str(c.get("strategy_id"))
        uid = str(c["instrument_uid"])
        fut_bars = bars_map.get(uid, [])
        eval_fn = (
            evaluate_exit_factory(sid, fut_bars, c) if evaluate_exit_factory is not None else None
        )
        res = simulate_counterfactual_trade(
            direction=str(c.get("direction") or ""),
            initial_stop_price=_num(c.get("initial_stop_price")),
            after_ts=c["expires_at"],
            future_bars=fut_bars,
            horizon_seconds=int(c.get("horizon_seconds") or 14400),
            max_hold_bars=int(max_hold_by_strategy.get(sid, 24)),
            entry_slippage_bps=median_slip_bps,
            exit_slippage_bps=median_slip_bps,
            commission_bps_per_side=avg_comm_bps_side,
            virtual_initial_risk_rub=virtual_risk_rub,
            evaluate_exit=eval_fn,
        )
        if not res.get("simulated"):
            sr = str(res.get("skip_reason") or "UNKNOWN")
            skip_reasons[sr] = skip_reasons.get(sr, 0) + 1
        elif res.get("closed"):
            group_b_results.append(res)
        else:
            group_b_unresolved += 1

    group_b = _compact_from_cf_results(group_b_results)

    n_a = int(group_a["n_cycles"])
    n_b = int(group_b["n_cycles"])
    if n_a < 30 or n_b < 30:
        verdict = (
            f"Недостаточно данных для вывода о пользе или вреде ручного отбора (нужно хотя бы N ≥ 30 в каждой группе; "
            f"сейчас фактически нажатых и закрытых N={n_a}, истёкших рассчитанных модельно N={n_b}). "
            "Маленькая выборка специально НЕ окрашивается как доказанный эффект."
        )
        verdict_tone = "neutral"
    else:
        ea = group_a["expectancy_r"]
        eb = group_b["expectancy_r"]
        if ea is not None and eb is not None:
            if ea > eb:
                verdict = "На текущей выборке Expectancy нажатых карточек выше модельного исхода пропущенных; проверьте 95% ДИ и бейджи зрелости перед выводами."
                verdict_tone = "warn"
            else:
                verdict = "На текущей выборке модельный исход истёкших карточек не хуже нажатых — проверьте ДИ, тренд и причины пропусков, не делайте вывод по одному числу."
                verdict_tone = "warn"
        else:
            verdict = "Средний R одной из групп не определён (нет циклов с валидным начальным стопом) — вывод отложен."
            verdict_tone = "neutral"

    model_rule_ru = (
        "Модельная оценка несостоявшихся сделок. Правило входа: виртуальный вход по open первого полного 5m-бара, "
        "который ОТКРЫЛСЯ ПОСЛЕ момента истечения карточки (start_ts >= expires_at — никакого входа внутри бара жизни карточки), "
        f"+ наблюдаемое медианное проскальзывание {float(median_slip_bps):.3f} б.п. против трейдера на входе и на выходе"
        + (
            " (по исполненным L2-сделкам слиппедж пока 0 наблюдений — принят 0 б.п. явно)"
            if not all_slip_bps
            else ""
        )
        + f". Стоп: initial stop сигнала (приоритет стопа внутри бара; гэп через стоп — по open бара хуже стопа). "
        "Выход: сигнал стратегии FLAT на закрытии бара / тайм-стоп max_hold_bars стратегии / горизонт сигнала — "
        "исполнение на OPEN следующего бара (не по цене сигнала!). Комиссия "
        f"{float(avg_comm_bps_side):.3f} б.п. на сторону (по проводкам COMMISSION леджера на ордера, распределённым на fills). "
        f"Виртуальный ₽ PnL пересчитан на фиксированный начальный риск {money_str(virtual_risk_rub)} ₽ на сделку (сопоставимо с R). "
        f"Циклы без валидного стопа R не учитывают: факт N_r={group_a['n_r']}, модель N_r={group_b['n_r']}."
    )

    delta_exp_r: float | None = None
    if group_a["expectancy_r"] is not None and group_b["expectancy_r"] is not None:
        delta_exp_r = round(float(group_a["expectancy_r"]) - float(group_b["expectancy_r"]), 4)

    median_reaction = quantile_floats(reaction_s_list, 0.5)
    p90_reaction = quantile_floats(reaction_s_list, 0.9)
    avg_ttl = round(sum(ttl_s_list) / len(ttl_s_list), 2) if ttl_s_list else None

    return {
        "env_label": sandbox_env_label,
        "scope_note_ru": (
            "В воронку включены только L2-карточки трёх торговых стратегий песочницы (signals.strategy_id из config/sandbox_three_accounts.json). "
            f"Исключено технических записей одобрений тестовых скриптов/drill (не карточки оператора трио): {excluded_non_trio_approvals_count + excluded_drill_trio_approvals_count} "
            f"(из них на чужих strategy_id: {excluded_non_trio_approvals_count})."
        ),
        "as_of": now.isoformat(),
        "summary_counts": {
            "issued_total": issued_total,
            "delivered": d_count,
            "revoked_undelivered": len(revoked_cards),
            "clicked": len(clicked_cards),
            "expired_no_click": len(expired_no_click),
            "expired_with_late_attempt": len(expired_with_late_attempt),
            "pending_active": len(pending_active),
            "submitted": submitted_count,
            "executed": full_fills + partial_fills,
            "closed_cycles": len(closed_l2_cycles),
            "open_cycles_still_open": open_l2_cycles_count,
        },
        "funnel": funnel_steps,
        "loss_branches": loss_branches,
        "click_failure_reasons": sorted(
            [{"reason_ru": k, "count": v} for k, v in clicked_not_submitted_reasons.items()],
            key=lambda r: (-int(r["count"]), str(r["reason_ru"])),
        ),
        "unfilled_order_reasons": sorted(
            [{"reason_ru": k, "count": v} for k, v in unfilled_reasons.items()],
            key=lambda r: (-int(r["count"]), str(r["reason_ru"])),
        ),
        "risk_reject_top_open": list(risk_reject_top),
        "operator_reaction": {
            "n_clicked_in_time": len(reaction_s_list),
            "median_seconds": median_reaction,
            "p90_seconds": p90_reaction,
            "min_seconds": round(min(reaction_s_list), 2) if reaction_s_list else None,
            "max_seconds": round(max(reaction_s_list), 2) if reaction_s_list else None,
            "mean_ttl_seconds": avg_ttl,
            "min_ttl_seconds": round(min(ttl_s_list), 2) if ttl_s_list else None,
            "max_ttl_seconds": round(max(ttl_s_list), 2) if ttl_s_list else None,
            "late_attempts_count": len(late_attempt_latencies),
            "late_attempt_median_seconds_after_created": quantile_floats(
                late_attempt_latencies, 0.5
            ),
            "clicked_in_last_20pct_ttl_count": last_20pct_ttl_clicks,
            "clicked_in_last_20pct_ttl_share": round(
                last_20pct_ttl_clicks / len(reaction_s_list), 4
            )
            if reaction_s_list
            else None,
            "clicked_after_price_moved_0_3_atr_count": clicked_after_0_3_atr,
            "clicked_price_evaluable_count": clicked_price_evaluable,
            "clicked_after_price_moved_0_3_atr_share": round(
                clicked_after_0_3_atr / clicked_price_evaluable, 4
            )
            if clicked_price_evaluable
            else None,
            "price_runaway_note_ru": "Цена «ушла» = прошла > 0.3 ATR(14) 5m в направлении сигнала между выпуском карточки (ref_price) и ценой последнего закрытого 5m-бара перед кликом (PIT без lookahead). Для пустой выборки показывается —.",
            "histogram": [
                {
                    "bucket": lbl,
                    "count": cnt,
                    "low_s": lo_b,
                    "high_s": hi_b if hi_b < 1e11 else None,
                }
                for (lbl, lo_b, hi_b), cnt in zip(hist_edges, hist_counts, strict=True)
            ],
            "ttl_note_ru": "TTL менялся: до ночи 30.12 карточки трио имели TTL 60 с, с миграции 0002_l2_ttl_180 действует TTL 180 с. На гистограмме отмечены средний TTL выборки и текущие 180 с.",
        },
        "slippage": {
            "by_side": slippage_by_side_out,
            "by_phase_boxplot": slippage_by_phase_out,
            "observed_median_bps": float(median_slip_bps) if all_slip_bps else None,
            "observed_n": len(all_slip_bps),
            "implementation_shortfall": {
                "total_rub": money_str(is_slip_total + is_unfilled_total + is_comm_total)
                if is_orders_included > 0
                else None,
                "slippage_component_rub": money_str(is_slip_total)
                if is_orders_included > 0
                else None,
                "unfilled_opportunity_component_rub": money_str(is_unfilled_total)
                if is_orders_included > 0
                else None,
                "commission_component_rub": money_str(is_comm_total)
                if is_orders_included > 0
                else None,
                "orders_included": is_orders_included,
                "orders_excluded_missing_mark_or_price": is_orders_excluded_missing,
                "methodology_ru": "IS (Perold) от цены решения карточки: проскальзывание исполненной части + комиссии fills + упущенная выгода невыполненного остатка к последней закрытой 5m цене (только если она известна). Положительное = потеря относительно цены решения.",
            },
            "avg_commission_bps_per_side_observed": float(round(avg_comm_bps_side, 4)),
        },
        "selection_bias": {
            "group_clicked_actual": group_a,
            "group_expired_model": group_b,
            "model_meta": {
                "is_model_estimate": True,
                "rule_ru": model_rule_ru,
                "median_slippage_bps_used": float(median_slip_bps) if all_slip_bps else 0.0,
                "median_slippage_observed": bool(all_slip_bps),
                "commission_bps_per_side_used": float(round(avg_comm_bps_side, 4)),
                "virtual_initial_risk_rub": float(virtual_risk_rub),
                "expired_total": len(expired_no_click),
                "expired_closed_model_n": group_b["n_cycles"],
                "expired_unresolved_mtm_excluded_from_pf": group_b_unresolved,
                "expired_skipped_by_reason": skip_reasons,
            },
            "delta_expectancy_r_clicked_minus_model": delta_exp_r,
            "verdict_ru": verdict,
            "verdict_tone": verdict_tone,
        },
        "recent_orders": recent_orders_rows,
    }


def compute_risk_reject_counterfactual(
    *,
    rejected_open_signals: Sequence[Mapping[str, Any]],
    total_rejected_open_count: int,
    bars_map: Mapping[str, Sequence[Mapping[str, Any]]],
    max_hold_by_strategy: Mapping[str, int],
    virtual_risk_rub: Decimal = Decimal("3000"),
    entry_slippage_bps: Decimal = Decimal("0"),
    commission_bps_per_side: Decimal = Decimal("4"),
    evaluate_exit_factory: ExitEvalFactory | None = None,
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    unresolved = 0
    skips: dict[str, int] = {}
    by_code_groups: dict[str, list[dict[str, Any]]] = {}

    for sig in rejected_open_signals:
        sid = str(sig.get("strategy_id"))
        uid = str(sig.get("instrument_uid"))
        fut_bars = bars_map.get(uid, [])
        eval_fn = (
            evaluate_exit_factory(sid, fut_bars, sig) if evaluate_exit_factory is not None else None
        )
        res = simulate_counterfactual_trade(
            direction=str(sig.get("direction") or ""),
            initial_stop_price=_num(sig.get("invalidation_price")),
            after_ts=sig["decided_at"],
            future_bars=fut_bars,
            horizon_seconds=int(sig.get("horizon_seconds") or 14400),
            max_hold_bars=int(max_hold_by_strategy.get(sid, 24)),
            entry_slippage_bps=entry_slippage_bps,
            exit_slippage_bps=entry_slippage_bps,
            commission_bps_per_side=commission_bps_per_side,
            virtual_initial_risk_rub=virtual_risk_rub,
            evaluate_exit=eval_fn,
        )
        codes = sig.get("rule_codes") or []
        first_code = str(codes[0]) if codes else "UNKNOWN"
        lbl = risk_label_ru(first_code)
        if not res.get("simulated"):
            sr = str(res.get("skip_reason") or "UNKNOWN")
            skips[sr] = skips.get(sr, 0) + 1
            continue
        if res.get("closed"):
            results.append(res)
            by_code_groups.setdefault(lbl, []).append(res)
        else:
            unresolved += 1

    overall = _compact_from_cf_results(results)
    by_primary_code = []
    for lbl, rows in sorted(by_code_groups.items(), key=lambda kv: -len(kv[1])):
        st = _compact_from_cf_results(rows)
        by_primary_code.append(
            {
                "primary_reject_reason_ru": lbl,
                "n_model_closed": st["n_cycles"],
                "expectancy_r": st["expectancy_r"],
                "pf": st["profit_factor"],
                "win_rate": st["win_rate"],
            }
        )

    verdict = (
        f"Модельная оценка последних {len(rejected_open_signals)} отклонённых сигналов из {total_rejected_open_count} "
        "(не реальные сделки!). "
    )
    if int(overall["n_cycles"]) < 30:
        verdict += f"Закрытых модельных циклов N={overall['n_cycles']} < 30 — вывод «риск блокирует прибыль» НЕ делается (шум выборки)."
    elif overall["expectancy_r"] is not None and float(overall["expectancy_r"]) > 0:
        verdict += "У заблокированных сигналов на этом окне положительный модельный Expectancy R — проверьте, какие именно правила отказа дали пропуск прибыльных сигналов (и не связано ли это с режимом дня)."
    else:
        verdict += "У заблокированных сигналов на этом окне модельный Expectancy R не положителен — риск-отказы на этой выборке скорее защитили от убытка, чем заблокировали прибыль."

    return {
        "total_rejected_open_count": total_rejected_open_count,
        "evaluated_sample_count": len(rejected_open_signals),
        "model_metrics": overall,
        "unresolved_mtm_excluded": unresolved,
        "skipped_by_reason": skips,
        "by_primary_reject_reason": by_primary_code,
        "verdict_ru": verdict,
        "model_banner_ru": (
            f"Модельный пересчёт заблокированных сигналов (не факт исполнения). Вход на open первого 5m бара с start_ts >= decided_at "
            f"+ проскальзывание {float(entry_slippage_bps):.2f} б.п.; начальный стоп сигнала (приоритет стопа внутри бара); выход FLAT / max_hold_bars / horizon "
            f"на open следующего бара; комиссия {float(commission_bps_per_side):.2f} б.п./сторона; ₽ приведены к риску {money_str(virtual_risk_rub)} ₽ на сделку. "
            "Повторные десятки сигналов по одному тикеру во время простоя учтены как отдельные карточки сигнала — поэтому группируем также и по первичной причине отказа."
        ),
    }


def load_l2_source_data(
    conn: Connection,
    *,
    trio_strategy_ids: Sequence[str],
    now: Any,
) -> dict[str, Any]:
    sids = list(dict.fromkeys(trio_strategy_ids))
    if not sids:
        return {
            "cards": [],
            "revoked_nonces": set(),
            "audit_events": [],
            "orders": [],
            "fills": [],
            "reason_by_order_uuid": {},
            "lot_size_by_uid": {},
            "risk_reject_top": [],
            "total_rejected_open_count": 0,
            "rejected_open_signals": [],
            "excluded_non_trio_approvals_count": 0,
            "excluded_drill_trio_approvals_count": 0,
        }

    cards_rows = (
        conn.execute(
            text(
                "SELECT a.nonce, a.user_id, a.chat_id, a.signal_id, a.order_hash, a.created_at, a.expires_at,"
                " a.used_at, a.consumed_by_intent_id, s.strategy_id, s.ticker, s.instrument_uid, s.direction,"
                " s.ref_price AS card_price, s.invalidation_price, s.horizon_seconds, s.code_version, s.risk_budget_rub"
                " FROM autonomy_approvals a JOIN signals s ON s.signal_id = a.signal_id"
                " WHERE s.strategy_id IN :sids ORDER BY a.created_at ASC"
            ).bindparams(bindparam("sids", expanding=True)),
            {"sids": sids},
        )
        .mappings()
        .all()
    )
    cards = [dict(r) for r in cards_rows]
    cards = [{**c, "nonce": str(c["nonce"]), "signal_id": str(c["signal_id"])} for c in cards]

    excl_cnt = int(
        conn.execute(
            text(
                "SELECT count(*)::bigint FROM autonomy_approvals a JOIN signals s ON s.signal_id=a.signal_id WHERE s.strategy_id NOT IN :sids"
            ).bindparams(bindparam("sids", expanding=True)),
            {"sids": sids},
        ).scalar_one()
    )

    min_ts = min((c["created_at"] for c in cards), default=None)
    rev_sql = "SELECT DISTINCT payload->>'nonce' AS nonce FROM audit_log WHERE event_type = 'l2_approval_revoked_send_failed' AND payload->>'nonce' IS NOT NULL"
    revoked_nonces = {str(r[0]) for r in conn.execute(text(rev_sql)).fetchall() if r[0] is not None}

    audit_types = [
        "l2_order_submitted",
        "l2_consumed_not_submitted",
        "l2_order_rejected_after_callback",
        "l2_nonce_not_consumed_by_submitter",
        "l2_consumed_but_risk_blocked",
        "l2_callback_rejected",
    ]
    a_sql = (
        "SELECT event_type, occurred_at, payload->>'nonce' AS nonce, payload->>'code' AS code,"
        " payload->>'intent_id' AS intent_id, payload->>'final_order_status' AS final_order_status"
        " FROM audit_log WHERE event_type IN :ets"
    )
    a_params: dict[str, Any] = {"ets": audit_types}
    if min_ts is not None:
        a_sql += " AND occurred_at >= :min_ts"
        a_params["min_ts"] = min_ts
    audit_rows = [
        dict(r)
        for r in conn.execute(
            text(a_sql).bindparams(bindparam("ets", expanding=True)), a_params
        ).mappings()
        if r["nonce"] is not None
    ]

    intent_ids = [
        c["consumed_by_intent_id"] for c in cards if c.get("consumed_by_intent_id") is not None
    ]
    intent_ids.extend(
        a["intent_id"]
        for a in audit_rows
        if a.get("intent_id") and a["event_type"] == "l2_order_submitted"
    )
    uniq_iids = sorted({str(x) for x in intent_ids if x})

    orders: list[dict[str, Any]] = []
    if uniq_iids:
        o_rows = (
            conn.execute(
                text(
                    "SELECT order_uuid, intent_id, account_id, instrument_uid, side, position_effect, status,"
                    " qty_lots, filled_qty_lots, limit_price, created_at, updated_at FROM orders"
                    " WHERE intent_id IN :iids OR order_uuid IN (SELECT order_uuid FROM fills WHERE account_id IN"
                    " (SELECT account_id FROM orders WHERE intent_id IN :iids2) AND position_effect = 'OPEN')"
                ).bindparams(bindparam("iids", expanding=True), bindparam("iids2", expanding=True)),
                {"iids": uniq_iids, "iids2": uniq_iids},
            )
            .mappings()
            .all()
        )
        # Keep only orders actually submitted by L2 or associated with their intents to avoid unrelated manual fills:
        keep_iids = set(uniq_iids)
        orders = [dict(r) for r in o_rows if str(r["intent_id"]) in keep_iids]
        for o in orders:
            o["order_uuid"] = str(o["order_uuid"])
            o["intent_id"] = str(o["intent_id"])

    order_uuids = [o["order_uuid"] for o in orders]
    fills: list[dict[str, Any]] = []
    reason_by_order: dict[str, str] = {}
    lot_size_by_uid: dict[str, int] = {}
    if order_uuids:
        f_rows = (
            conn.execute(
                text(
                    "SELECT order_uuid, instrument_uid, qty_lots, price, commission_rub, trade_ts FROM fills"
                    " WHERE order_uuid IN :ouuids ORDER BY trade_ts ASC"
                ).bindparams(bindparam("ouuids", expanding=True)),
                {"ouuids": order_uuids},
            )
            .mappings()
            .all()
        )
        fills = [dict(r) for r in f_rows]
        for f in fills:
            f["order_uuid"] = str(f["order_uuid"])
        ls_rows = conn.execute(
            text(
                "SELECT DISTINCT f.instrument_uid, p.lot_size FROM fills f"
                " JOIN LATERAL (SELECT lot_size FROM instrument_params_history ph"
                " WHERE ph.instrument_uid = f.instrument_uid AND ph.valid_from <= f.trade_ts"
                " AND (ph.valid_to IS NULL OR f.trade_ts < ph.valid_to) ORDER BY ph.valid_from DESC LIMIT 1) p ON TRUE"
                " WHERE f.order_uuid IN :ouuids"
            ).bindparams(bindparam("ouuids", expanding=True)),
            {"ouuids": order_uuids},
        ).fetchall()
        for lr in ls_rows:
            lot_size_by_uid[str(lr[0])] = int(lr[1])
        l2_order_comm = load_ledger_order_commissions(conn, order_uuids=order_uuids)
        fills = allocate_order_commission_to_fills(
            fills, l2_order_comm, lot_size_by_uid=lot_size_by_uid
        )

        r_rows = conn.execute(
            text(
                "SELECT DISTINCT ON (order_uuid) order_uuid, reason_code FROM order_events"
                " WHERE order_uuid IN :ouuids AND reason_code IS NOT NULL ORDER BY order_uuid, ingest_seq DESC"
            ).bindparams(bindparam("ouuids", expanding=True)),
            {"ouuids": order_uuids},
        ).fetchall()
        reason_by_order = {str(r[0]): str(r[1]) for r in r_rows}

    # Lot sizes for all card instruments (even non-executed)
    card_uids = sorted({str(c["instrument_uid"]) for c in cards})
    if card_uids:
        lu_rows = conn.execute(
            text(
                "SELECT instrument_uid, lot_size FROM instrument_params_history"
                " WHERE instrument_uid IN :uids ORDER BY valid_from DESC"
            ).bindparams(bindparam("uids", expanding=True)),
            {"uids": card_uids},
        ).fetchall()
        for lr in lu_rows:
            lot_size_by_uid.setdefault(str(lr[0]), int(lr[1]))

    # Risk reject stats on trio OPEN signals
    rr_total = int(
        conn.execute(
            text(
                "SELECT count(*)::bigint FROM risk_decisions rd JOIN signals s ON s.signal_id=rd.signal_id"
                " WHERE s.strategy_id IN :sids AND rd.approved = FALSE AND rd.position_effect = 'OPEN'"
            ).bindparams(bindparam("sids", expanding=True)),
            {"sids": sids},
        ).scalar_one()
    )
    rr_top_rows = conn.execute(
        text(
            "SELECT rcode, count(*)::bigint AS n FROM risk_decisions rd"
            " JOIN signals s ON s.signal_id = rd.signal_id"
            " CROSS JOIN LATERAL jsonb_array_elements_text(rd.rule_codes) AS rcode"
            " WHERE s.strategy_id IN :sids AND rd.approved = FALSE AND rd.position_effect = 'OPEN'"
            " GROUP BY rcode ORDER BY n DESC, rcode ASC LIMIT 15"
        ).bindparams(bindparam("sids", expanding=True)),
        {"sids": sids},
    ).fetchall()
    risk_reject_top = [
        {"code": str(r[0]), "label_ru": risk_label_ru(str(r[0])), "count": int(r[1])}
        for r in rr_top_rows
    ]

    rej_sig_rows = (
        conn.execute(
            text(
                "SELECT s.signal_id, s.strategy_id, s.ticker, s.instrument_uid, s.direction, s.ref_price,"
                " s.invalidation_price, s.horizon_seconds, rd.decided_at, rd.rule_codes"
                " FROM risk_decisions rd JOIN signals s ON s.signal_id = rd.signal_id"
                " WHERE s.strategy_id IN :sids AND rd.approved = FALSE AND rd.position_effect = 'OPEN'"
                " AND s.invalidation_price IS NOT NULL AND s.direction IN ('LONG','SHORT')"
                " ORDER BY rd.decided_at DESC LIMIT 120"
            ).bindparams(bindparam("sids", expanding=True)),
            {"sids": sids},
        )
        .mappings()
        .all()
    )
    rejected_open_signals = [dict(r) for r in rej_sig_rows]

    return {
        "cards": cards,
        "revoked_nonces": revoked_nonces,
        "audit_events": audit_rows,
        "orders": orders,
        "fills": fills,
        "reason_by_order_uuid": reason_by_order,
        "lot_size_by_uid": lot_size_by_uid,
        "risk_reject_top": risk_reject_top,
        "total_rejected_open_count": rr_total,
        "rejected_open_signals": rejected_open_signals,
        "excluded_non_trio_approvals_count": excl_cnt,
        "excluded_drill_trio_approvals_count": 0,
    }
