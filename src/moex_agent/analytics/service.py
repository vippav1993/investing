from __future__ import annotations

import asyncio
import os
import re
from bisect import bisect_right
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Connection, Engine

from moex_agent.analytics.cross_sectional_factors import (
    FACTOR_METHODOLOGY_RU,
    build_cash_hurdle,
    build_plan_cash_compare,
    compute_cross_sectional_factors,
    summarize_sector_concentration,
)
from moex_agent.analytics.fund_sentiment import (
    build_fund_card_detail,
    compute_fund_indexes,
    compute_live_exchange_metrics,
    compute_live_mood,
    compute_live_valuation,
    compute_peer_pool_summary,
    load_fund_snapshot,
    summarize_card_core,
)
from moex_agent.analytics.market import (
    INDICATOR_WARMUP_BARS,
    MarketBarInput,
    build_market_series,
)
from moex_agent.analytics.nav_series import (
    CashLedgerFlowItem,
    NavSeriesError,
    PositionDeltaItem,
    PriceBarMarkItem,
    build_unitized_nav_series,
)
from moex_agent.analytics.overview import (
    compute_paper_criterion,
    compute_unit_nav_snapshot,
    summarize_cash_ledger,
)
from moex_agent.analytics.paper_config import (
    PaperAcceptanceConfig,
    default_paper_acceptance_path,
    load_paper_acceptance,
)
from moex_agent.analytics.rationale import (
    build_signal_rationale_fields,
    no_signal_trade_rationale,
    summarize_signal_basis,
    summarize_trade_basis,
)
from moex_agent.analytics.serialization import api_dict, to_utc
from moex_agent.analytics.ta_library import (
    BenchmarkContext,
    DividendWindowInput,
    analyze_stock_bars,
    build_benchmark_context,
    build_breadth_card,
    compute_market_breadth,
)
from moex_agent.analytics.tca import TcaFillInput, TcaPriorBar, TcaSummary, compute_tca
from moex_agent.analytics.trades import (
    FillRecord,
    LogicalTrade,
    MarkRecord,
    RegistryDataError,
    allocate_order_commissions_to_fills,
    build_logical_trades,
    order_stream_commission_note,
    seconds_between,
    summarize_trades,
)
from moex_agent.core.time import MSK
from moex_agent.data.benchmarks import (
    RusfarObservation,
    rusfar_cash_yield,
    window_return_bps,
)
from moex_agent.data.corporate_calendar import (
    SessionSettlement,
    build_session_settlement_map,
    dividend_three_dates,
    main_sessions_between,
    official_moex_holiday_overrides_2026_2027,
)
from moex_agent.data.moex_sectors import (
    SECTOR_LABEL_BY_CODE,
    UNIVERSE_INDEX_CODE,
)
from moex_agent.strategies.features import TotalReturnAdjustment

DirectionFilter = Literal["LONG", "SHORT", "FLAT"]
SourceFilter = Literal["QUANT_RULE", "ML_MODEL", "LLM_AGENT"]
TradeStatusFilter = Literal["OPEN", "CLOSED"]
TradeSort = Literal["opened_at", "closed_at"]

MAX_PAGE_LIMIT = 500
_TIMEFRAME_RE = re.compile(r"^\d+[smhd]$")


def _as_uuid(value: Any) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


def _as_decimal(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _opt_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else None
    except Exception:
        return None


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except Exception:
        return None


def _validate_page(limit: int, offset: int) -> None:
    if limit < 1 or limit > MAX_PAGE_LIMIT:
        raise ValueError(f"limit must be in [1, {MAX_PAGE_LIMIT}]")
    if offset < 0:
        raise ValueError("offset must be >= 0")


def _row_to_fill(row: Any) -> FillRecord:
    return FillRecord(
        fill_id=_as_uuid(row["fill_id"]),
        account_id=str(row["account_id"]),
        trade_id=str(row["trade_id"]),
        order_uuid=_as_uuid(row["order_uuid"]),
        instrument_uid=str(row["instrument_uid"]),
        ticker=str(row["ticker"]),
        class_code=str(row["class_code"]),
        side=str(row["side"]),
        qty_lots=int(row["qty_lots"]),
        price=_as_decimal(row["price"]),
        commission_rub=_as_decimal(row["commission_rub"]),
        currency=str(row["currency"]).strip(),
        trade_ts=row["trade_ts"],
        settlement_date=row["settlement_date"],
        ingest_seq=int(row["ingest_seq"]),
        lot_size=int(row["lot_size"]) if row["lot_size"] is not None else None,
        signal_id=_as_uuid(row["signal_id"]) if row["signal_id"] is not None else None,
        strategy_id=str(row["strategy_id"]) if row["strategy_id"] is not None else None,
        source=str(row["source"]) if row["source"] is not None else None,
    )


_FILLS_FOR_ACCOUNT_SQL = """
SELECT
    f.fill_id, f.account_id, f.trade_id, f.order_uuid, f.instrument_uid,
    COALESCE(s.ticker, i.ticker) AS ticker, i.class_code,
    f.side, f.qty_lots, f.price, f.commission_rub, f.currency,
    f.trade_ts, f.settlement_date, f.ingest_seq,
    p.lot_size, oi.signal_id, s.strategy_id, s.source
FROM fills f
JOIN orders o ON o.order_uuid = f.order_uuid
JOIN order_intents oi ON oi.intent_id = o.intent_id
JOIN instruments i ON i.instrument_uid = f.instrument_uid
LEFT JOIN signals s ON s.signal_id = oi.signal_id
LEFT JOIN LATERAL (
    SELECT ph.lot_size
    FROM instrument_params_history ph
    WHERE ph.instrument_uid = f.instrument_uid
      AND ph.valid_from <= f.trade_ts
      AND (ph.valid_to IS NULL OR f.trade_ts < ph.valid_to)
      AND ph.available_ts <= f.trade_ts
    ORDER BY ph.valid_from DESC, ph.available_ts DESC
    LIMIT 1
) p ON TRUE
WHERE f.account_id = :account_id
ORDER BY f.instrument_uid ASC, f.trade_ts ASC, f.ingest_seq ASC
"""

_POSITION_LEDGER_CHECK_SQL = """
SELECT
    instrument_uid,
    COALESCE(SUM(qty_lots_delta) FILTER (WHERE entry_type = 'TRADE'), 0)::bigint AS trade_lots,
    COALESCE(SUM(qty_lots_delta) FILTER (WHERE entry_type = 'INCIDENT_RESOLUTION'), 0)::bigint AS incident_adj_lots,
    COUNT(*) FILTER (WHERE entry_type NOT IN ('TRADE', 'INCIDENT_RESOLUTION'))::bigint AS non_trade_rows
FROM position_ledger
WHERE account_id = :account_id
GROUP BY instrument_uid
"""

_MARKS_SQL = """
SELECT DISTINCT ON (b.instrument_uid)
    b.instrument_uid, b.close AS price, b.end_ts AS mark_ts,
    b.is_stale, b.timeframe, b.source
FROM bars b
WHERE b.instrument_uid IN :uids
  AND b.end_ts <= :as_of
  AND b.available_ts <= :as_of
ORDER BY b.instrument_uid ASC, b.end_ts DESC, b.timeframe ASC
"""

_SIGNALS_BASE_SQL = """
    SELECT
        s.signal_id, s.strategy_id, s.code_version, s.source, s.instrument_uid,
        s.ticker, s.class_code, s.direction, s.horizon_seconds,
        s.generated_at, s.data_asof, s.valid_until, s.ref_price,
        s.max_entry_price, s.min_entry_price, s.risk_budget_rub,
        s.invalidation_price, s.invalidation_note, s.confidence, s.evidence_refs,
        rd.decision_id AS risk_decision_id, rd.approved AS risk_approved,
        rd.rule_codes, rd.decided_at AS risk_decided_at,
        so.outcome_id, so.was_executed,
        so.realized_pnl_rub AS outcome_realized_pnl_rub,
        so.costs_rub AS outcome_costs_rub, so.hypothetical_return_bps,
        so.benchmark_mcftr_return_bps, so.mfe_bps, so.mae_bps,
        so.computed_at AS outcome_computed_at,
        COALESCE(ag.intents_count, 0)::bigint AS intents_count,
        COALESCE(ag.orders_count, 0)::bigint AS orders_count,
        COALESCE(ag.fills_count, 0)::bigint AS fills_count,
        COALESCE(ag.filled_lots_sum, 0)::bigint AS filled_lots_sum,
        ag.vwap_fill_price,
        COALESCE(ag.commission_sum, 0) AS total_commission_rub,
        lo.latest_order_status
    FROM signals s
    LEFT JOIN LATERAL (
        SELECT r.decision_id, r.approved, r.rule_codes, r.decided_at
        FROM risk_decisions r
        WHERE r.signal_id = s.signal_id
        ORDER BY r.decided_at DESC, r.decision_id DESC
        LIMIT 1
    ) rd ON TRUE
    LEFT JOIN signal_outcomes so ON so.signal_id = s.signal_id
    LEFT JOIN LATERAL (
        SELECT
            count(DISTINCT oi.intent_id)::bigint AS intents_count,
            count(DISTINCT o.order_uuid)::bigint AS orders_count,
            count(f.fill_id)::bigint AS fills_count,
            COALESCE(SUM(f.qty_lots), 0)::bigint AS filled_lots_sum,
            CASE WHEN SUM(f.qty_lots) > 0
                 THEN SUM(f.qty_lots * f.price) / SUM(f.qty_lots)
            END AS vwap_fill_price,
            COALESCE(SUM(f.commission_rub), 0) AS commission_sum
        FROM order_intents oi
        LEFT JOIN orders o ON o.intent_id = oi.intent_id
        LEFT JOIN fills f ON f.order_uuid = o.order_uuid
        WHERE oi.signal_id = s.signal_id
    ) ag ON TRUE
    LEFT JOIN LATERAL (
        SELECT o.status AS latest_order_status
        FROM order_intents oi
        JOIN orders o ON o.intent_id = oi.intent_id
        WHERE oi.signal_id = s.signal_id
        ORDER BY o.updated_at DESC, o.order_uuid DESC
        LIMIT 1
    ) lo ON TRUE
"""


def _funnel_stage(row: dict[str, Any]) -> str:
    if int(row["fills_count"]) > 0:
        return "FILLED"
    if row["risk_decision_id"] is None:
        return "NO_RISK_DECISION"
    if not row["risk_approved"]:
        return "RISK_REJECTED"
    if int(row["intents_count"]) == 0:
        return "APPROVED_NO_INTENT"
    return "ORDER_WITHOUT_FILL"


class _PitBarIndex:
    """Pre-sorted bars by (end_ts, available_ts) for O(log N + ties) strict PIT lookups."""

    def __init__(self, items: list[PriceBarMarkItem]) -> None:
        self.items = sorted(items, key=lambda b: (b.end_ts, b.available_ts))
        self.ends = [b.end_ts for b in self.items]

    def close_at(self, t: datetime) -> Decimal | None:
        idx = bisect_right(self.ends, t) - 1
        while idx >= 0:
            b = self.items[idx]
            if b.available_ts <= t:
                return b.close
            idx -= 1
        return None


def _build_available_accounts(
    rows: Sequence[Any],
    main_account_ids: Sequence[str],
) -> list[dict[str, Any]]:
    main_set = set(main_account_ids)
    out: list[dict[str, Any]] = []
    for row in rows:
        aid = str(row["account_id"])
        fills_n = int(row["fills_count"])
        raw_ts = row.get("last_trade_ts")
        last_day_msk = (
            to_utc(raw_ts).astimezone(MSK).date().isoformat()
            if isinstance(raw_ts, datetime)
            else None
        )
        if aid in main_set:
            kind = "WINDOW"
            label_ru = f"Paper-окно Sandbox (основное, сделок: {fills_n})"
        elif aid.startswith("ACC-PAPER-ISS-VPS-"):
            kind = "ISS_REPLAY"
            short = aid[len("ACC-PAPER-ISS-VPS-") :]
            label_ru = f"Тестовый прогон ISS {short} (сделок: {fills_n})"
        else:
            kind = "SANDBOX_OTHER"
            last_txt = (
                f"последний день сделок {last_day_msk}" if last_day_msk else "исполнений пока нет"
            )
            label_ru = f"Счёт прогона {aid[:8]}… (сделок: {fills_n}, {last_txt})"
        out.append(
            {
                "account_id": aid,
                "kind": kind,
                "label_ru": label_ru,
                "fills_count": fills_n,
                "last_trade_day_msk": last_day_msk,
            }
        )
    out.sort(
        key=lambda b: (
            0 if b["kind"] == "WINDOW" else 1,
            -int(b["fills_count"]),
            str(b["account_id"]),
        )
    )
    return out


def _sma_last_d(closes: Sequence[Decimal], window: int) -> Decimal | None:
    if len(closes) < window:
        return None
    return sum(closes[-window:], Decimal("0")) / Decimal(window)


def _rsi14_wilder_d(closes: Sequence[Decimal]) -> Decimal | None:
    if len(closes) < 15:
        return None
    diffs = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    avg_gain = sum((max(d, Decimal("0")) for d in diffs[:14]), Decimal("0")) / Decimal("14")
    avg_loss = sum((max(-d, Decimal("0")) for d in diffs[:14]), Decimal("0")) / Decimal("14")
    for d in diffs[14:]:
        gain = max(d, Decimal("0"))
        loss = max(-d, Decimal("0"))
        avg_gain = (avg_gain * Decimal("13") + gain) / Decimal("14")
        avg_loss = (avg_loss * Decimal("13") + loss) / Decimal("14")
    if avg_loss == 0:
        return Decimal("100") if avg_gain > 0 else Decimal("50")
    rs = avg_gain / avg_loss
    return Decimal("100") - Decimal("100") / (Decimal("1") + rs)


def _atr14_pct_d(
    highs: Sequence[Decimal], lows: Sequence[Decimal], closes: Sequence[Decimal]
) -> Decimal | None:
    if len(closes) < 15 or closes[-1] <= 0:
        return None
    trs: list[Decimal] = []
    for i in range(1, len(closes)):
        trs.append(
            max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            )
        )
    atr = sum(trs[:14], Decimal("0")) / Decimal("14")
    for tr in trs[14:]:
        atr = (atr * Decimal("13") + tr) / Decimal("14")
    return (atr / closes[-1]) * Decimal("100")


def _er10_kaufman_d(closes: Sequence[Decimal]) -> Decimal | None:
    if len(closes) < 11:
        return None
    net = abs(closes[-1] - closes[-11])
    path = sum(
        (abs(closes[i] - closes[i - 1]) for i in range(len(closes) - 10, len(closes))),
        Decimal("0"),
    )
    return (net / path) if path > 0 else Decimal("0")


def _pct_chg_bps_str(value_pct: Decimal | None) -> str:
    if value_pct is None:
        return "н/д"
    q = value_pct.quantize(Decimal("0.01"))
    return ("+" if q > 0 else "") + format(q, "f") + "%"


def _build_scanner_row(
    instrument_uid: str,
    ticker: str,
    bars: Sequence[Mapping[str, Any]],
    mcftr_5d_pct: Decimal | None,
    *,
    lot_size: int = 1,
    benchmark: BenchmarkContext | None = None,
    dividend: DividendWindowInput | None = None,
    vol_multipliers: Sequence[Decimal] | None = None,
    price_basis_ru: str = "Ряд цен из дневных баров БД (PIT-фильтр end_ts и available_ts)",
    n_price_adjustment_events: int = 0,
) -> dict[str, Any]:
    closes = [Decimal(str(b["close"])) for b in bars]
    highs = [Decimal(str(b["high"])) for b in bars]
    lows = [Decimal(str(b["low"])) for b in bars]
    vols = [Decimal(int(b["volume_lots"])) for b in bars]
    price = closes[-1]
    sma20 = _sma_last_d(closes, 20)
    sma50 = _sma_last_d(closes, 50)
    rsi = _rsi14_wilder_d(closes)
    atr_pct = _atr14_pct_d(highs, lows, closes)
    er10 = _er10_kaufman_d(closes)
    chg1_pct = (closes[-1] / closes[-2] - 1) * Decimal("100") if len(closes) >= 2 else None
    chg5_pct = (closes[-1] / closes[-6] - 1) * Decimal("100") if len(closes) >= 6 else None
    chg20_pct = (closes[-1] / closes[-21] - 1) * Decimal("100") if len(closes) >= 21 else None
    vs_sma20_pct = (
        ((price / sma20) - Decimal("1")) * Decimal("100") if sma20 and sma20 > 0 else None
    )
    vs_sma50_pct = (
        ((price / sma50) - Decimal("1")) * Decimal("100") if sma50 and sma50 > 0 else None
    )
    vol_avg20 = sum(vols[-21:-1], Decimal("0")) / Decimal("20") if len(vols) >= 21 else None
    vr = (vols[-1] / vol_avg20) if (vol_avg20 is not None and vol_avg20 > 0) else None
    rs_pp = (
        (chg5_pct - mcftr_5d_pct) if (chg5_pct is not None and mcftr_5d_pct is not None) else None
    )

    if sma20 is not None and sma50 is not None:
        if price > sma20 and sma20 >= sma50:
            trend_label = "Тренд вверх"
        elif price > sma20 and sma20 < sma50:
            trend_label = "Отскок над SMA20"
        elif price < sma20 and sma20 < sma50:
            trend_label = "Тренд вниз"
        else:
            trend_label = "Смешанный тренд"
    else:
        trend_label = "Недостаточно истории SMA"

    volume_label = (
        "н/д"
        if vr is None
        else "Всплеск объёма"
        if vr >= Decimal("1.5")
        else "Выше нормы"
        if vr >= Decimal("1.15")
        else "Норма"
        if vr >= Decimal("0.8")
        else "Слабый объём"
    )
    rsi_label = (
        "н/д"
        if rsi is None
        else "Перекуплен"
        if rsi >= Decimal("70")
        else "Тёплый"
        if rsi >= Decimal("60")
        else "Нейтральный"
        if rsi >= Decimal("40")
        else "Слабый"
        if rsi >= Decimal("30")
        else "Перепродан"
    )
    er_label = (
        "н/д"
        if er10 is None
        else "Чистый ход"
        if er10 >= Decimal("0.45")
        else "Умеренный"
        if er10 >= Decimal("0.25")
        else "Пила/шум"
    )

    c_trend = Decimal("0")
    if sma20 is not None and price > 0:
        c_trend += (
            Decimal("0.6")
            if price > sma20
            else (Decimal("-0.6") if price < sma20 else Decimal("0"))
        )
        if sma50 is not None:
            c_trend += Decimal("0.4") if sma20 >= sma50 else Decimal("-0.4")
    vol_mult = max(
        Decimal("0"), min(vr if vr is not None else Decimal("1"), Decimal("3"))
    ) / Decimal("2")
    c_vol = Decimal("0")
    if chg1_pct is not None and chg1_pct != 0:
        c_vol = (
            (Decimal("1") if chg1_pct > 0 else Decimal("-1"))
            * min(vol_mult, Decimal("1.2"))
            / Decimal("1.2")
        )
    c_rs = (
        max(Decimal("-1"), min(Decimal("1"), rs_pp / Decimal("5")))
        if rs_pp is not None
        else Decimal("0")
    )
    c_er = Decimal("0")
    if er10 is not None and chg20_pct is not None:
        c_er = er10 * (Decimal("1") if chg20_pct >= 0 else Decimal("-1"))
    score = (
        Decimal("0.35") * c_trend
        + Decimal("0.20") * c_vol
        + Decimal("0.25") * c_rs
        + Decimal("0.20") * c_er
    )
    score = max(Decimal("-1"), min(Decimal("1"), score)).quantize(Decimal("0.001"))

    rsi_txt = "н/д" if rsi is None else format(rsi.quantize(Decimal("0.1")), "f")
    vr_txt = "н/д" if vr is None else format(vr.quantize(Decimal("0.00")), "f")
    rs_txt = ""
    if rs_pp is not None:
        q_rs = rs_pp.quantize(Decimal("0.01"))
        rs_txt = " · к MCFTR " + ("+" if q_rs > 0 else "") + format(q_rs, "f") + " п.п."
    summary_ru = (
        f"{trend_label} · объём {vr_txt}× ({volume_label.lower()}) · RSI {rsi_txt} ({rsi_label.lower()})"
        + rs_txt
    )

    raw_price = _as_decimal(bars[-1].get("raw_close", bars[-1]["close"]))
    mults = list(vol_multipliers) if vol_multipliers is not None else [Decimal("1")] * len(bars)
    vols_adj = [
        Decimal(int(b["volume_lots"])) * (mults[i] if i < len(mults) else Decimal("1"))
        for i, b in enumerate(bars)
    ]
    turnovers_rub: list[Decimal] = []
    exact_turnover_bars = 0
    for b in bars:
        v_dec = _opt_decimal(b.get("value_rub"))
        if v_dec is not None and v_dec > 0:
            turnovers_rub.append(v_dec)
            exact_turnover_bars += 1
        else:
            raw_c = _as_decimal(b.get("raw_close", b["close"]))
            turnovers_rub.append(Decimal(int(b["volume_lots"])) * Decimal(max(1, lot_size)) * raw_c)
    opens_adj = [Decimal(str(b.get("open", b["close"]))) for b in bars]

    ta_res = analyze_stock_bars(
        opens=opens_adj,
        highs=highs,
        lows=lows,
        closes=closes,
        vols_adj=vols_adj,
        turnovers_rub=turnovers_rub,
        lot_size=max(1, lot_size),
        benchmark=benchmark,
        dividend=dividend,
    )
    base_row: dict[str, Any] = {
        "ticker": ticker,
        "instrument_uid": instrument_uid,
        "price": raw_price.quantize(Decimal("0.0001")),
        "last_session_date": bars[-1]["d"],
        "change_1d_pct": chg1_pct.quantize(Decimal("0.01")) if chg1_pct is not None else None,
        "change_5d_pct": chg5_pct.quantize(Decimal("0.01")) if chg5_pct is not None else None,
        "change_20d_pct": chg20_pct.quantize(Decimal("0.01")) if chg20_pct is not None else None,
        "rsi14": ta_res["indicators"][6]["metrics"].get(
            "rsi14", rsi.quantize(Decimal("0.1")) if rsi is not None else None
        ),
        "volume_ratio_20d": vr.quantize(Decimal("0.00")) if vr is not None else None,
        "vs_sma20_pct": vs_sma20_pct.quantize(Decimal("0.01"))
        if vs_sma20_pct is not None
        else None,
        "vs_sma50_pct": vs_sma50_pct.quantize(Decimal("0.01"))
        if vs_sma50_pct is not None
        else None,
        "atr14_pct": ta_res["atr14_pct_calc"]
        or (atr_pct.quantize(Decimal("0.01")) if atr_pct is not None else None),
        "er_10": er10.quantize(Decimal("0.00")) if er10 is not None else None,
        "rs_vs_mcftr_5d_pct": rs_pp.quantize(Decimal("0.01")) if rs_pp is not None else None,
        "trend_label_ru": trend_label,
        "volume_label_ru": volume_label,
        "rsi_label_ru": rsi_label,
        "er_label_ru": er_label,
        "ta_score": score,
        "summary_ru": summary_ru,
        "price_basis_ru": price_basis_ru,
        "price_adjustment_events_known": n_price_adjustment_events,
        "turnover_basis_ru": (
            f"Денежный оборот: точное поле ISS value_rub на {exact_turnover_bars} из {len(bars)} баров; "
            "для старых строк без value_rub — оценка volume_lots × lot_size × close"
        ),
        "lot_size_ref": max(1, lot_size),
        "dividend_info_ru": (
            dividend.info_ru
            if dividend is not None and dividend.info_ru
            else "Дата предстоящей отсечки в БД не зафиксирована"
        ),
        "dividend_already_ex": dividend.already_ex if dividend is not None else False,
    }
    base_row.update(ta_res)
    base_row["long_veto_flags"] = ta_res["confluence"]["long_veto_flags"]
    base_row["short_veto_flags"] = ta_res["confluence"]["short_veto_flags"]
    return base_row


def _dividend_window_for_instrument(
    ca_rows: Sequence[Mapping[str, Any]],
    sessions_map: Sequence[SessionSettlement],
    today_msk: date,
    *,
    total_known_events: int | None = None,
) -> DividendWindowInput:
    """Pick nearest upcoming dividend for veto windows (or report already-ex status)."""
    dedup: dict[Any, Mapping[str, Any]] = {}
    for r in ca_rows:
        key_c = r.get("record_date") or ("lb", r.get("last_buy_date"), r.get("payment_date"))
        prev = dedup.get(key_c)
        rank = (to_utc(r["available_ts"]), int(r["id"]))
        if prev is None or rank >= (to_utc(prev["available_ts"]), int(prev["id"])):
            dedup[key_c] = r

    dated: list[tuple[date, Mapping[str, Any]]] = []
    for r in dedup.values():
        if str(r.get("status")) == "CANCELLED":
            continue
        dtype = str(r.get("dividend_type") or "")
        if dtype in ("Cancelled", "Daily Accrual", "Return of Capital"):
            continue
        reg_d = r.get("record_date")
        lb_d = r.get("last_buy_date")
        if not isinstance(reg_d, date) or not isinstance(lb_d, date):
            continue
        ex_d_stored = r.get("ex_date")
        if isinstance(ex_d_stored, date):
            dated.append((ex_d_stored, r))
            continue
        dd = dividend_three_dates(reg_d, sessions_map, last_buy_hint=lb_d)
        if dd.ex_cal is not None:
            dated.append((dd.ex_cal, r))
    dated.sort(key=lambda x: x[0])

    source_ok = (
        "Календарь дивидендов T-Invest (last_buy_date) + расчёт ex_cal по сессиям MOEX и праздничным "
        "переопределениям официального календаря; статус утверждения и ДСВД перепроверять перед сделкой."
    )
    upcoming = [item for item in dated if item[0] > today_msk]
    if upcoming:
        ex_cal, r = upcoming[0]
        days_ex = (ex_cal - today_msk).days
        ms_ex = main_sessions_between(sessions_map, today_msk, ex_cal)
        amt = _opt_decimal(r.get("amount_per_share"))
        amt_txt = format(amt.quantize(Decimal("0.0001")), "f") if amt is not None else "н/д"
        lb = r["last_buy_date"]
        rd = r["record_date"]
        info = (
            f"ближайшая предстоящая отсечка: дивиденд ~{amt_txt} ₽/акцию, реестр {rd.isoformat()}, "
            f"последний день покупки с дивидендом {lb.isoformat() if isinstance(lb, date) else 'н/д'}, "
            f"первая ex-сессия (ex_cal) {ex_cal.isoformat()} — через {days_ex} календ. дней"
        )
        return DividendWindowInput(
            days_to_ex_cal=days_ex,
            main_sessions_to_ex=ms_ex,
            already_ex=False,
            info_ru=info,
            source_status_ru=source_ok,
        )

    passed = [item for item in dated if item[0] <= today_msk]
    if passed:
        ex_cal, r = passed[-1]
        info = (
            f"ближайшая известная отсечка уже прошла (ex_cal {ex_cal.isoformat()}, реестр {r['record_date'].isoformat()}) — "
            "по правилу already_ex = True нового дивидендного вето от неё не ставится"
        )
        return DividendWindowInput(
            days_to_ex_cal=None,
            main_sessions_to_ex=None,
            already_ex=True,
            info_ru=info,
            source_status_ru=source_ok,
        )
    return DividendWindowInput(
        days_to_ex_cal=None,
        main_sessions_to_ex=None,
        already_ex=False,
        info_ru=None,
        source_status_ru=(
            "В corporate_actions нет записей о ближайших отсечках этой бумаги (выплат нет в окне либо синхронизация "
            "дивидендов ещё не запускалась) — вето по дивидендам не ставилось, перед сделкой сверьте календарь эмитента"
            + (
                "; по эмитенту в БД нет ни одной записи дивидендов за всю историю — риск непокрытого дивидендного фида повышен"
                if total_known_events == 0
                else ""
            )
        ),
    )


def _total_return_factors_for_dates(
    bar_dates: Sequence[date],
    adjustments: Sequence[TotalReturnAdjustment],
    as_of_utc: datetime,
    asof_msk_date: date,
) -> list[Decimal]:
    """Suffix-product factors equal to total_return_price_factors for ascending bar_dates."""
    known = [
        a
        for a in adjustments
        if a.available_ts <= as_of_utc and a.ex_date <= asof_msk_date and a.factor > 0
    ]
    known.sort(key=lambda a: a.ex_date)
    ex_dates = [a.ex_date for a in known]
    suffix: list[Decimal] = [Decimal("1")] * (len(known) + 1)
    for i in range(len(known) - 1, -1, -1):
        suffix[i] = suffix[i + 1] * known[i].factor
    out: list[Decimal] = []
    for bd in bar_dates:
        idx = bisect_right(ex_dates, bd)
        out.append(suffix[idx] if idx < len(suffix) else Decimal("1"))
    return out


_FUND_SOURCE_TAG = "MOEX_ISS_SITENEWS"


def _load_fund_snapshot_safe() -> tuple[dict[str, Any], bool]:
    try:
        return load_fund_snapshot(), True
    except (OSError, ValueError):
        return {"as_of_date": None, "price_ref_date": None, "cards": {}}, False


def _snap_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value:
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _query_exchange_doc_rows(
    conn: Connection, as_of_utc: datetime, today_msk: date
) -> list[dict[str, Any]]:
    from_ts = datetime.combine(today_msk - timedelta(days=30), time.min, tzinfo=MSK).astimezone(UTC)
    rows = (
        conn.execute(
            text(
                "SELECT title, source_url, published_ts, tickers, metadata FROM documents"
                " WHERE source = :src AND available_ts <= :now"
                " AND published_ts >= :from_ts AND published_ts <= :now"
                " ORDER BY published_ts DESC"
            ),
            {"src": _FUND_SOURCE_TAG, "now": as_of_utc, "from_ts": from_ts},
        )
        .mappings()
        .all()
    )
    return [dict(r) for r in rows]


def _query_cash_hurdle(conn: Connection, as_of_utc: datetime, today_msk: date) -> dict[str, Any]:
    rusfar_row = (
        conn.execute(
            text(
                "SELECT observation_date, value FROM macro_observations"
                " WHERE series_code = 'RUSFAR' AND available_ts <= :now AND observation_date <= :today"
                " ORDER BY observation_date DESC, available_ts DESC LIMIT 1"
            ),
            {"now": as_of_utc, "today": today_msk},
        )
        .mappings()
        .first()
    )
    return build_cash_hurdle(
        _opt_decimal(rusfar_row["value"]) if rusfar_row is not None else None,
        rusfar_row["observation_date"] if rusfar_row is not None else None,
    )


def _build_fund_scanner_enrichment(
    conn: Connection,
    as_of_utc: datetime,
    today_msk: date,
    bars_for_factors: Mapping[str, Sequence[Mapping[str, Any]]],
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    snap, snap_ok = _load_fund_snapshot_safe()
    raw_cards = snap.get("cards")
    snap_cards: Mapping[str, Mapping[str, Any]] = (
        raw_cards if isinstance(raw_cards, Mapping) else {}
    )
    snap_as_of = _snap_date(snap.get("as_of_date"))

    price_by_ticker: dict[str, Decimal | None] = {}
    for t, rows in bars_for_factors.items():
        if rows:
            raw_c = rows[-1].get("raw_close", rows[-1].get("close"))
            price_by_ticker[str(t)] = _opt_decimal(raw_c)
    price_by_ticker = dict(sorted(price_by_ticker.items()))
    tickers = list(price_by_ticker.keys())

    doc_rows = _query_exchange_doc_rows(conn, as_of_utc, today_msk)
    live_res = compute_live_exchange_metrics(doc_rows, tickers, today_msk, as_of_utc)
    live_by_t = live_res["by_ticker"]
    live_meta = live_res["meta"]
    live_present = bool(live_meta.get("live_docs_present"))

    indexes = compute_fund_indexes(snap_cards, price_by_ticker, today_msk)
    median_f = indexes["median_f_score"]
    summary_by_t: dict[str, Any] = {}
    peer_rows: list[dict[str, Any]] = []
    for t in tickers:
        card = snap_cards.get(t)
        summary_by_t[t] = summarize_card_core(
            card,
            price_by_ticker[t],
            today_msk,
            snap_as_of,
            indexes["mood_pct_by_ticker"].get(t),
            median_f,
            live_by_t.get(t),
            live_present,
        )
        if card is not None:
            val = compute_live_valuation(card, price_by_ticker[t], today_msk)
            m_l = compute_live_mood(card, price_by_ticker[t])
            nsec = card.get("noise") or {}
            peer_rows.append(
                {
                    "peer_pool_label": card.get("peer_pool_label") or "прочее",
                    "pe_now": val["pe_now"],
                    "pe_usable_now": val["pe_usable_now"],
                    "pb_now": val["pb_now"],
                    "pb_usable_now": val["pb_usable_now"],
                    "ev_now": val["ev_ebitda_now"],
                    "ev_usable_now": val["ev_usable_now"],
                    "roe_ltm_pct": val["roe_ltm_pct"],
                    "mood_ba_now": m_l["mood_ba_now"],
                    "noise_score_snap": nsec.get("score"),
                }
            )

    vals = [s for s in summary_by_t.values() if s.get("available")]
    overview = {
        "available": snap_ok and bool(snap_cards),
        "as_of_date": snap.get("as_of_date"),
        "price_ref_date": snap.get("price_ref_date"),
        "snapshot_age_days": (today_msk - snap_as_of).days if snap_as_of is not None else None,
        "cards_matched": len(vals),
        "median_f_score": median_f,
        "f_valid_count": indexes["f_valid_count"],
        "mood_valid_count": indexes["mood_valid_count"],
        "confluence_count": sum(
            1 for s in vals if s.get("fund_regime", {}).get("code") == "FUND_MOOD_CONFLUENCE"
        ),
        "trap_flag_count": sum(1 for s in vals if s.get("has_trap_flag")),
        "exchange_stress_count": sum(
            1 for s in vals if s.get("fund_regime", {}).get("code") == "EXCHANGE_STRESS"
        ),
        "stale_now_count": sum(1 for s in vals if s.get("stale_now")),
        "no_mood_count": sum(1 for s in vals if s.get("mood_coverage") == "none"),
        "live_exchange_meta": live_meta,
        "note_ru": (
            "Фундамент МСФО LTM, настроение брокеров (breadth-adjusted, пересчитан потенциал к закрытию ОС из БД) и инфошум — "
            "из проверенного снимка с явной датой as_of; null не заменяется на 0, мультипликаторы только при *_usable. "
            "Меры биржи (дискретные аукционы, остановки, уведомления) — живые официальные уведомления MOEX ISS /sitenews из БД. "
            "Совпадение фундамента и брокеров — очередь на разбор, а не автоматический ордер."
        ),
    }
    return summary_by_t, overview, compute_peer_pool_summary(peer_rows)


def _query_market_scanner(conn: Connection, as_of: datetime) -> dict[str, Any]:
    as_of_utc = to_utc(as_of)
    today_msk = as_of_utc.astimezone(MSK).date()

    m_rows = (
        conn.execute(
            text(
                "SELECT start_ts, end_ts, available_ts, open, high, low, close, volume_lots, source"
                " FROM bars WHERE instrument_uid IN (SELECT instrument_uid FROM instruments WHERE ticker = 'MCFTR')"
                " AND timeframe = '1d' AND is_stale = FALSE AND end_ts <= :now AND available_ts <= :now"
                " ORDER BY start_ts DESC, CASE WHEN source = 'ISS' THEN 0 ELSE 1 END ASC LIMIT 600"
            ),
            {"now": as_of_utc},
        )
        .mappings()
        .all()
    )
    m_by_st: dict[datetime, Mapping[str, Any]] = {}
    for r in m_rows:
        st = to_utc(r["start_ts"])
        if st not in m_by_st:
            m_by_st[st] = dict(r)
    m_st_sorted = sorted(m_by_st)[-330:]
    m_closes = [_as_decimal(m_by_st[st]["close"]) for st in m_st_sorted]
    m_highs = [_as_decimal(m_by_st[st]["high"]) for st in m_st_sorted]
    m_lows = [_as_decimal(m_by_st[st]["low"]) for st in m_st_sorted]
    bm = build_benchmark_context(m_closes, m_highs, m_lows)
    mcftr_5d_pct = bm.ret5_pct

    observed_main_dates: set[date] = {st.astimezone(MSK).date() for st in m_st_sorted}

    u_snap_rows = (
        conn.execute(
            text(
                "SELECT instrument_uid, ticker, available_ts FROM index_constituents_history"
                " WHERE index_code = :uc AND available_ts <= :now AND available_ts = ("
                "   SELECT max(available_ts) FROM index_constituents_history"
                "   WHERE index_code = :uc AND available_ts <= :now"
                " ) AND ticker <> 'MCFTR' ORDER BY ticker ASC"
            ),
            {"uc": UNIVERSE_INDEX_CODE, "now": as_of_utc},
        )
        .mappings()
        .all()
    )
    inst_rows: list[Mapping[str, Any]]
    if u_snap_rows:
        inst_rows = [dict(r) for r in u_snap_rows]
        universe_source_ru = (
            "Состав вселенной — последний снимок MOEX_EQIN_TOP100 из index_constituents_history "
            f"(момент синхронизации {max(to_utc(r['available_ts']) for r in u_snap_rows).isoformat()}, "
            "по официальному ADV20 session=3 за 20 завершённых торговых дней с минимумом 15 активных дней)."
        )
    else:
        inst_rows = [
            dict(r)
            for r in conn.execute(
                text(
                    "SELECT instrument_uid, ticker FROM instruments"
                    " WHERE class_code = 'TQBR' AND ticker <> 'MCFTR' ORDER BY ticker ASC LIMIT 160"
                )
            )
            .mappings()
            .all()
        ]
        universe_source_ru = (
            "Снимок MOEX_EQIN_TOP100 в БД ещё не записан — используется резервный перечень TQBR из instruments "
            "(до первого запуска новой синхронизации --top-eqin)."
        )
    uids = [str(r["instrument_uid"]) for r in inst_rows]

    lot_by_uid: dict[str, int] = {}
    adj_by_uid: dict[str, list[TotalReturnAdjustment]] = {u: [] for u in uids}
    split_factors_by_uid: dict[str, list[tuple[date, Decimal]]] = {u: [] for u in uids}
    ca_by_uid: dict[str, list[Mapping[str, Any]]] = {u: [] for u in uids}
    div_total_by_uid: dict[str, int] = {}

    sector_rows = (
        conn.execute(
            text(
                "SELECT h.index_code, h.ticker, h.effective_from FROM index_constituents_history h"
                " JOIN (SELECT index_code, MAX(available_ts) AS max_av"
                "       FROM index_constituents_history WHERE available_ts <= :now GROUP BY index_code) latest"
                " ON latest.index_code = h.index_code AND latest.max_av = h.available_ts"
                " WHERE h.index_code IN :codes"
            ).bindparams(bindparam("codes", expanding=True)),
            {"codes": list(SECTOR_LABEL_BY_CODE.keys()), "now": as_of_utc},
        )
        .mappings()
        .all()
    )
    sector_by_ticker: dict[str, dict[str, Any]] = {}
    sector_rows_by_code: dict[str, list[Mapping[str, Any]]] = {}
    for sr0 in sector_rows:
        sector_rows_by_code.setdefault(str(sr0["index_code"]), []).append(dict(sr0))
    for code, label in SECTOR_LABEL_BY_CODE.items():
        for srow in sector_rows_by_code.get(code, []):
            t = str(srow["ticker"])
            if code == "MOEXTL":
                # MOEXTL applied last so its explicit telecom label wins over broader IT index (study convention).
                sector_by_ticker[t] = {
                    "sector_ru": label,
                    "sector_index_code": code,
                    "sector_snapshot_date": srow["effective_from"],
                }
            elif t not in sector_by_ticker:
                sector_by_ticker[t] = {
                    "sector_ru": label,
                    "sector_index_code": code,
                    "sector_snapshot_date": srow["effective_from"],
                }

    rusfar_row = (
        conn.execute(
            text(
                "SELECT observation_date, value FROM macro_observations"
                " WHERE series_code = 'RUSFAR' AND available_ts <= :now AND observation_date <= :today"
                " ORDER BY observation_date DESC, available_ts DESC LIMIT 1"
            ),
            {"now": as_of_utc, "today": today_msk},
        )
        .mappings()
        .first()
    )
    cash_hurdle = build_cash_hurdle(
        _opt_decimal(rusfar_row["value"]) if rusfar_row is not None else None,
        rusfar_row["observation_date"] if rusfar_row is not None else None,
    )

    if uids:
        param_rows = (
            conn.execute(
                text(
                    "SELECT instrument_uid, lot_size, valid_from FROM instrument_params_history"
                    " WHERE instrument_uid IN :uids AND valid_from <= :now"
                    " ORDER BY instrument_uid ASC, valid_from DESC"
                ).bindparams(bindparam("uids", expanding=True)),
                {"uids": uids, "now": as_of_utc},
            )
            .mappings()
            .all()
        )
        for pr in param_rows:
            u = str(pr["instrument_uid"])
            if u not in lot_by_uid:
                lot_by_uid[u] = max(1, int(pr["lot_size"]))

        adj_rows = (
            conn.execute(
                text(
                    "SELECT id, instrument_uid, ex_date, action_type, adjustment_factor, available_ts"
                    " FROM price_adjustments WHERE instrument_uid IN :uids AND available_ts <= :now"
                    " ORDER BY instrument_uid ASC, ex_date ASC, action_type ASC, available_ts ASC, id ASC"
                ).bindparams(bindparam("uids", expanding=True)),
                {"uids": uids, "now": as_of_utc},
            )
            .mappings()
            .all()
        )
        adj_latest: dict[tuple[str, date, str], Mapping[str, Any]] = {}
        for ar in adj_rows:
            adj_latest[(str(ar["instrument_uid"]), ar["ex_date"], str(ar["action_type"]))] = dict(
                ar
            )
        for (u, ex_d, act_t), adj_rec in sorted(
            adj_latest.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2])
        ):
            if u not in adj_by_uid:
                continue
            fac = _as_decimal(adj_rec["adjustment_factor"])
            if fac <= 0:
                continue
            adj_by_uid[u].append(
                TotalReturnAdjustment(
                    ex_date=ex_d,
                    factor=fac,
                    available_ts=to_utc(adj_rec["available_ts"]),
                )
            )
            if act_t == "SPLIT" and fac > 0:
                split_factors_by_uid[u].append((ex_d, fac))

    if uids:
        dc_rows = (
            conn.execute(
                text(
                    "SELECT instrument_uid, count(*) AS n FROM corporate_actions"
                    " WHERE instrument_uid IN :uids AND action_type = 'DIVIDEND'"
                    " AND available_ts <= :now GROUP BY instrument_uid"
                ).bindparams(bindparam("uids", expanding=True)),
                {"uids": uids, "now": as_of_utc},
            )
            .mappings()
            .all()
        )
        for dcr in dc_rows:
            div_total_by_uid[str(dcr["instrument_uid"])] = int(dcr["n"])

    if uids:
        min_d = today_msk - timedelta(days=45)
        ca_rows = (
            conn.execute(
                text(
                    "SELECT id, instrument_uid, action_type, dividend_type, status, record_date,"
                    " last_buy_date, ex_date, payment_date, amount_per_share, source, available_ts"
                    " FROM corporate_actions WHERE instrument_uid IN :uids AND action_type = 'DIVIDEND'"
                    " AND available_ts <= :now AND (last_buy_date >= :min_d OR record_date >= :min_d)"
                ).bindparams(bindparam("uids", expanding=True)),
                {"uids": uids, "now": as_of_utc, "min_d": min_d},
            )
            .mappings()
            .all()
        )
        for cr in ca_rows:
            u = str(cr["instrument_uid"])
            if u in ca_by_uid:
                ca_by_uid[u].append(dict(cr))

    extra_ns, extra_hds, no_ds = official_moex_holiday_overrides_2026_2027()
    sessions_map = build_session_settlement_map(
        main_session_dates=observed_main_dates,
        weekend_sessions={},
        non_settle_dates=set(),
        horizon_after=today_msk,
        horizon_days=90,
        extra_non_settle=extra_ns,
        extra_holiday_ds=extra_hds,
        no_ds_dates=no_ds,
    )

    bars_by_uid: dict[str, dict[datetime, Mapping[str, Any]]] = {u: {} for u in uids}
    if uids:
        all_b_rows = (
            conn.execute(
                text(
                    "SELECT instrument_uid, start_ts, end_ts, available_ts, open, high, low, close,"
                    " volume_lots, trade_session_date, source, value_rub FROM ("
                    " SELECT b.*, ROW_NUMBER() OVER (PARTITION BY b.instrument_uid"
                    " ORDER BY b.start_ts DESC, CASE WHEN b.source = 'ISS' THEN 0 ELSE 1 END ASC) AS rn"
                    " FROM bars b WHERE b.instrument_uid IN :uids AND b.timeframe = '1d'"
                    " AND b.is_stale = FALSE AND b.end_ts <= :now AND b.available_ts <= :now"
                    " ) b WHERE b.rn <= 480"
                    " ORDER BY b.instrument_uid ASC, b.start_ts ASC,"
                    " CASE WHEN b.source = 'ISS' THEN 0 ELSE 1 END ASC"
                ).bindparams(bindparam("uids", expanding=True)),
                {"uids": uids, "now": as_of_utc},
            )
            .mappings()
            .all()
        )
        for br in all_b_rows:
            u = str(br["instrument_uid"])
            if u not in bars_by_uid:
                continue
            st = to_utc(br["start_ts"])
            if st not in bars_by_uid[u]:
                bars_by_uid[u][st] = dict(br)

    items: list[dict[str, Any]] = []
    bars_for_factors: dict[str, list[dict[str, Any]]] = {}
    div_source_by_ticker: dict[str, str] = {}
    skipped_warmup = 0
    skipped_data_errors = 0
    for inst in inst_rows:
        uid = str(inst["instrument_uid"])
        ticker = str(inst["ticker"])
        by_st = bars_by_uid.get(uid, {})
        st_keys = sorted(by_st)[-320:]
        raw_bars = [by_st[k] for k in st_keys]
        if len(raw_bars) < 25:
            skipped_warmup += 1
            continue

        lot = lot_by_uid.get(uid, 1)
        sp_list = split_factors_by_uid.get(uid, [])
        clean_rows: list[Mapping[str, Any]] = []
        vol_mults: list[Decimal] = []
        bar_dates: list[date] = []
        for rb in raw_bars:
            st = to_utc(rb["start_ts"])
            tsd = rb.get("trade_session_date")
            b_date = tsd if isinstance(tsd, date) else st.astimezone(MSK).date()
            o_v = _as_decimal(rb["open"])
            h_v = _as_decimal(rb["high"])
            l_v = _as_decimal(rb["low"])
            c_v = _as_decimal(rb["close"])
            if min(o_v, h_v, l_v, c_v) <= 0 or h_v < max(o_v, c_v, l_v) or l_v > min(o_v, c_v, h_v):
                continue
            vm = Decimal("1")
            for sp_date, sp_fac in sp_list:
                if sp_date > b_date and sp_fac > 0:
                    vm *= Decimal("1") / sp_fac
            clean_rows.append(rb)
            bar_dates.append(b_date)
            vol_mults.append(vm)

        if len(clean_rows) < 25:
            skipped_warmup += 1
            continue

        try:
            adjs = adj_by_uid.get(uid, [])
            factors = _total_return_factors_for_dates(bar_dates, adjs, as_of_utc, today_msk)
            bars_for_row: list[dict[str, Any]] = []
            changed_bars = 0
            for idx, rb in enumerate(clean_rows):
                fac = factors[idx]
                if fac != Decimal("1"):
                    changed_bars += 1
                raw_c = _as_decimal(rb["close"])
                bars_for_row.append(
                    {
                        "open": _as_decimal(rb["open"]) * fac,
                        "high": _as_decimal(rb["high"]) * fac,
                        "low": _as_decimal(rb["low"]) * fac,
                        "close": _as_decimal(rb["close"]) * fac,
                        "raw_close": raw_c,
                        "volume_lots": int(rb["volume_lots"]),
                        "value_rub": rb.get("value_rub"),
                        "d": bar_dates[idx].isoformat(),
                    }
                )
            if changed_bars > 0:
                price_basis_ru = (
                    "TOTAL_RETURN: применены PIT-поправки из price_adjustments "
                    f"(изменено {changed_bars} баров окна, {len(adjs)} факторов известны на срез); "
                    "последняя цена равна фактическому закрытию ОС"
                )
            else:
                price_basis_ru = (
                    "В price_adjustments нет применимых PIT-факторов за окно — ряд фактически RAW ISS "
                    "(дивиденды не выдумываются; скорректируются после загрузки факторов корпоративных действий)"
                )
            div_win = _dividend_window_for_instrument(
                ca_by_uid.get(uid, []),
                sessions_map,
                today_msk,
                total_known_events=int(div_total_by_uid.get(uid, 0)),
            )
            row = _build_scanner_row(
                uid,
                ticker,
                bars_for_row,
                mcftr_5d_pct,
                lot_size=lot,
                benchmark=bm,
                dividend=div_win,
                vol_multipliers=vol_mults,
                price_basis_ru=price_basis_ru,
                n_price_adjustment_events=len(adjs),
            )
            sec_info = sector_by_ticker.get(ticker)
            row["sector_ru"] = sec_info["sector_ru"] if sec_info else "прочее"
            row["sector_index_code"] = sec_info["sector_index_code"] if sec_info else None
            row["sector_snapshot_date"] = sec_info["sector_snapshot_date"] if sec_info else None
            row["dividend_events_known_total"] = int(div_total_by_uid.get(uid, 0))
            div_source_by_ticker[ticker] = div_win.source_status_ru
            bars_for_factors[ticker] = bars_for_row
            items.append(row)
        except (RegistryDataError, ValueError, ArithmeticError):
            skipped_data_errors += 1
            continue

    items.sort(
        key=lambda it: (
            1 if it.get("long_veto_flags") else 0,
            -max(int(it.get("long_score") or 0), int(it.get("short_score") or 0)),
            -int(it.get("long_score") or 0),
            str(it["ticker"]),
        )
    )
    breadth = compute_market_breadth(items, benchmark=bm)
    breadth_card = build_breadth_card(breadth)
    for it in items:
        if isinstance(it.get("indicators"), list) and it["indicators"]:
            it["indicators"][-1] = breadth_card

    factors_map = compute_cross_sectional_factors(bars_for_factors)
    factor_details_by_ticker: dict[str, dict[str, Any]] = {}
    for it in items:
        t = str(it["ticker"])
        pl = it.get("plan_long")
        note_close: str | None = None
        note_pull: str | None = None
        if isinstance(pl, dict):
            if isinstance(pl.get("at_close"), dict):
                note_close = build_plan_cash_compare(pl["at_close"], cash_hurdle)
            if isinstance(pl.get("on_pullback"), dict):
                note_pull = build_plan_cash_compare(pl["on_pullback"], cash_hurdle)
        factor_details_by_ticker[t] = {
            "factor_moex": factors_map.get(t),
            "dividend_source_status_ru": div_source_by_ticker.get(t),
            "plan_cash_note_at_close": note_close,
            "plan_cash_note_pullback": note_pull,
        }
    sector_conc = summarize_sector_concentration(
        [
            (
                str(it.get("sector_ru") or "прочее"),
                (factors_map.get(str(it["ticker"])) or {}).get("factor_rank"),
            )
            for it in items
        ],
        top_n=20,
    )

    (
        fund_summary_by_ticker,
        fund_overview,
        fund_peer_pool_summary,
    ) = _build_fund_scanner_enrichment(conn, as_of_utc, today_msk, bars_for_factors)

    return {
        "tracked_count": len(items),
        "candidates_in_db": len(inst_rows),
        "skipped_warmup_count": skipped_warmup,
        "skipped_data_error_count": skipped_data_errors,
        "target_universe_size": 100,
        "mcftr_change_5d_pct": mcftr_5d_pct.quantize(Decimal("0.01"))
        if mcftr_5d_pct is not None
        else None,
        "mcftr_change_20d_pct": bm.ret20_pct.quantize(Decimal("0.01"))
        if bm.ret20_pct is not None
        else None,
        "mcftr_last_close": bm.close.quantize(Decimal("0.01")) if bm.close is not None else None,
        "breadth": breadth,
        "cash_hurdle": cash_hurdle,
        "sector_concentration_top20": sector_conc,
        "factor_methodology_ru": FACTOR_METHODOLOGY_RU,
        "universe_source_ru": universe_source_ru,
        "calibrated": False,
        "universe_note_ru": (
            "Охват — топ-100 акций компаний MOEX по официальному ADV20 дневного итога session=3 за 20 завершённых торговых дней "
            "(INSTRID = EQIN, SECTYPE 1/2, без фондов денежного рынка и БПИФ; плюс индекс полной доходности MCFTR и ставка RUSFAR). "
            "Строки сканера показывают баллы TA и факторный ранг MOEX внутри этого сечения. "
            "long_score и short_score — независимые баллы согласия признаков 0–100 по модели §5.3 (не сумма 100 и НЕ вероятность прибыли). "
            "Порог ликвидности 100 млн ₽/день даёт вето LOW_LIQUIDITY (балл ≤ 45, метка NO_TRADE (вето)) — часть бумаг хвоста топ-100 "
            "по этому порогу честно отсеивается и показывается внизу списка, а не скрывается. "
            "Метка A/B не превращается в сделку без R:R ≥ 1,5 и триггера входа. Шорт в нашем контуре запрещён: метка и план SHORT — "
            "только аналитический эталон снижения, не ордер. Решения в Decision Track принимает Kimi."
        ),
        "items": items,
        "factor_details_by_ticker": factor_details_by_ticker,
        "fund_summary_by_ticker": fund_summary_by_ticker,
        "fund_overview": fund_overview,
        "fund_peer_pool_summary": fund_peer_pool_summary,
    }


_SCANNER_DETAIL_FIELDS = ("indicators", "plan_long", "plan_short", "confluence")


def lightweight_context_payload(context: Mapping[str, Any]) -> dict[str, Any]:
    ms = context.get("market_scanner")
    if not isinstance(ms, Mapping):
        return dict(context)
    raw_items = ms.get("items")
    light_items: list[Any] = []
    if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes)):
        for it in raw_items:
            if isinstance(it, Mapping):
                light_items.append({k: v for k, v in it.items() if k not in _SCANNER_DETAIL_FIELDS})
            else:
                light_items.append(it)
    light_ms = dict(ms)
    light_ms["items"] = light_items
    light_ms["details_included"] = False
    out = dict(context)
    out["market_scanner"] = light_ms
    return out


def build_scanner_item_payload(context: Mapping[str, Any], ticker: str) -> dict[str, Any]:
    wanted = ticker.strip().upper()
    ms = context.get("market_scanner")
    ms_map = ms if isinstance(ms, Mapping) else {}
    raw_items = ms_map.get("items")
    found: Mapping[str, Any] | None = None
    if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes)):
        for it in raw_items:
            if isinstance(it, Mapping) and str(it.get("ticker", "")).upper() == wanted:
                found = it
                break
    item_out: dict[str, Any] | None = dict(found) if found is not None else None
    f_sum = ms_map.get("fund_summary_by_ticker")
    if item_out is not None and isinstance(f_sum, Mapping) and f_sum.get(wanted) is not None:
        item_out["fund_sent"] = f_sum[wanted]
    fd = ms_map.get("factor_details_by_ticker")
    ex = fd.get(wanted) if isinstance(fd, Mapping) else None
    if item_out is not None and isinstance(ex, Mapping):
        if ex.get("factor_moex") is not None:
            item_out["factor_moex"] = ex["factor_moex"]
        if ex.get("dividend_source_status_ru") is not None:
            item_out["dividend_source_status_ru"] = ex["dividend_source_status_ru"]
        pl_raw = item_out.get("plan_long")
        if isinstance(pl_raw, dict):
            pl_new = dict(pl_raw)
            at_c = pl_new.get("at_close")
            if isinstance(at_c, dict) and ex.get("plan_cash_note_at_close"):
                at_new = dict(at_c)
                at_new["cash_hurdle_compare_ru"] = ex["plan_cash_note_at_close"]
                pl_new["at_close"] = at_new
            on_p = pl_new.get("on_pullback")
            if isinstance(on_p, dict) and ex.get("plan_cash_note_pullback"):
                on_new = dict(on_p)
                on_new["cash_hurdle_compare_ru"] = ex["plan_cash_note_pullback"]
                pl_new["on_pullback"] = on_new
            item_out["plan_long"] = pl_new
    return {
        "as_of": context.get("as_of"),
        "ticker": wanted,
        "found": found is not None,
        "item": item_out,
        "mcftr_change_5d_pct": ms_map.get("mcftr_change_5d_pct"),
        "mcftr_change_20d_pct": ms_map.get("mcftr_change_20d_pct"),
    }


class PostgresAnalyticsService:
    """Read-only analytics queries over a single REPEATABLE READ READ ONLY snapshot."""

    def __init__(
        self,
        engine: Engine,
        *,
        mark_stale_after_seconds: int = 3600,
        trading_env: str = "paper",
        paper_window_started_at: datetime | None = None,
        paper_acceptance: PaperAcceptanceConfig | None = None,
        load_default_paper_acceptance: bool = True,
        paper_acceptance_path: Path | None = None,
        rusfar_haircut_bps: Decimal = Decimal("0"),
        telemetry_stale_after_seconds: int = 30,
        telemetry_max_quote_age_ms: Decimal = Decimal("1000"),
    ) -> None:
        if mark_stale_after_seconds <= 0:
            raise ValueError("mark_stale_after_seconds must be > 0")
        if not trading_env.strip():
            raise ValueError("trading_env must be non-empty")
        if rusfar_haircut_bps < 0:
            raise ValueError("rusfar_haircut_bps must be >= 0")
        if telemetry_stale_after_seconds <= 0 or telemetry_max_quote_age_ms <= 0:
            raise ValueError("telemetry freshness/quote age thresholds must be > 0")
        self.telemetry_stale_after_seconds = telemetry_stale_after_seconds
        self.telemetry_max_quote_age_ms = telemetry_max_quote_age_ms
        self.engine = engine
        self.mark_stale_after_seconds = mark_stale_after_seconds
        self.trading_env = trading_env
        self.paper_window_started_at = (
            to_utc(paper_window_started_at) if paper_window_started_at is not None else None
        )
        self.rusfar_haircut_bps = rusfar_haircut_bps
        resolved_pa = paper_acceptance
        if resolved_pa is None and load_default_paper_acceptance:
            candidate = paper_acceptance_path or default_paper_acceptance_path()
            if candidate.exists():
                resolved_pa = load_paper_acceptance(candidate)
        self.paper_acceptance = resolved_pa
        self._market_scanner_cache_key: str | None = None
        self._market_scanner_cache_value: dict[str, Any] | None = None

    async def list_signals(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        ticker: str | None = None,
        class_code: str | None = None,
        strategy_id: str | None = None,
        source: SourceFilter | None = None,
        direction: DirectionFilter | None = None,
        risk_approved: bool | None = None,
        was_executed: bool | None = None,
        active_only: bool = False,
        signal_id: UUID | None = None,
    ) -> dict[str, Any]:
        _validate_page(limit, offset)
        return await asyncio.to_thread(
            self._list_signals_sync,
            limit=limit,
            offset=offset,
            ticker=ticker,
            class_code=class_code,
            strategy_id=strategy_id,
            source=source,
            direction=direction,
            risk_approved=risk_approved,
            was_executed=was_executed,
            active_only=active_only,
            signal_id=signal_id,
        )

    async def get_signal_chain(self, signal_id: UUID) -> dict[str, Any] | None:
        return await asyncio.to_thread(self._get_signal_chain_sync, signal_id)

    async def list_trades(
        self,
        *,
        account_id: str,
        limit: int = 50,
        offset: int = 0,
        ticker: str | None = None,
        class_code: str | None = None,
        status: TradeStatusFilter | None = None,
        signal_id: UUID | None = None,
        sort: TradeSort = "opened_at",
    ) -> dict[str, Any]:
        _validate_page(limit, offset)
        if not account_id.strip() or len(account_id) > 64:
            raise ValueError("account_id must be non-blank with length <= 64")
        if sort not in ("opened_at", "closed_at"):
            raise ValueError("sort must be opened_at or closed_at")
        return await asyncio.to_thread(
            self._list_trades_sync,
            account_id=account_id,
            limit=limit,
            offset=offset,
            ticker=ticker,
            class_code=class_code,
            status=status,
            signal_id=signal_id,
            sort=sort,
        )

    async def get_trade_detail(self, *, account_id: str, cycle_id: UUID) -> dict[str, Any] | None:
        if not account_id.strip() or len(account_id) > 64:
            raise ValueError("account_id must be non-blank with length <= 64")
        return await asyncio.to_thread(self._get_trade_detail_sync, account_id, cycle_id)

    async def list_bars(
        self,
        *,
        instrument_uid: str,
        timeframe: str = "1m",
        limit: int = 300,
        source: str | None = None,
    ) -> dict[str, Any]:
        if not instrument_uid.strip() or len(instrument_uid) > 128:
            raise ValueError("instrument_uid must be non-blank with length <= 128")
        if limit < 1 or limit > 2000:
            raise ValueError("limit must be in [1, 2000]")
        if not _TIMEFRAME_RE.match(timeframe):
            raise ValueError("timeframe must match ^\\d+[smhd]$")
        return await asyncio.to_thread(
            self._list_bars_sync,
            instrument_uid=instrument_uid,
            timeframe=timeframe,
            limit=limit,
            source=source,
        )

    async def get_context(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._get_context_sync)

    async def get_fund_card(self, ticker: str) -> dict[str, Any]:
        if not ticker.strip() or len(ticker) > 16:
            raise ValueError("ticker must be non-blank with length <= 16")
        return await asyncio.to_thread(self._get_fund_card_sync, ticker.strip().upper())

    async def get_fund_cards_for_tickers(self, tickers: Sequence[str]) -> dict[str, Any]:
        clean = sorted({str(t).strip().upper() for t in tickers if str(t).strip()})[:150]
        return await asyncio.to_thread(self._get_fund_cards_sync, clean)

    def _get_fund_card_sync(self, ticker: str) -> dict[str, Any]:
        by_t, meta, as_of_utc = self._collect_fund_details([ticker])
        detail = dict(by_t.get(ticker) or {"ticker": ticker, "found": False})
        detail["as_of"] = as_of_utc
        detail["meta"] = meta
        return api_dict(detail)

    def _get_fund_cards_sync(self, tickers: list[str]) -> dict[str, Any]:
        by_t, meta, as_of_utc = self._collect_fund_details(tickers)
        return api_dict({"as_of": as_of_utc, "meta": meta, "by_ticker": by_t})

    def _collect_fund_details(
        self, wanted: Sequence[str]
    ) -> tuple[dict[str, Any], dict[str, Any], datetime]:
        with self._snapshot() as (conn, as_of):
            as_of_utc = to_utc(as_of)
            today_msk = as_of_utc.astimezone(MSK).date()
            snap, snap_ok = _load_fund_snapshot_safe()
            raw_cards = snap.get("cards")
            snap_cards: Mapping[str, Mapping[str, Any]] = (
                raw_cards if isinstance(raw_cards, Mapping) else {}
            )
            snap_as_of = _snap_date(snap.get("as_of_date"))
            all_t = sorted(set(snap_cards.keys()) | {t for t in wanted if t})
            if not all_t:
                all_t = ["SBER"]

            price_rows = (
                conn.execute(
                    text(
                        "SELECT DISTINCT ON (b.instrument_uid) i.ticker AS ticker,"
                        " b.close AS close, b.trade_session_date AS trade_date, b.start_ts AS start_ts"
                        " FROM bars b JOIN instruments i ON i.instrument_uid = b.instrument_uid"
                        " WHERE i.ticker IN :tickers AND b.timeframe = '1d' AND b.is_stale = FALSE"
                        " AND b.end_ts <= :now AND b.available_ts <= :now"
                        " ORDER BY b.instrument_uid, b.start_ts DESC,"
                        " CASE WHEN b.source = 'ISS' THEN 0 ELSE 1 END ASC"
                    ).bindparams(bindparam("tickers", expanding=True)),
                    {"tickers": all_t, "now": as_of_utc},
                )
                .mappings()
                .all()
            )
            price_by_ticker: dict[str, Decimal | None] = {}
            last_date_by_t: dict[str, str | None] = {}
            for r in price_rows:
                t = str(r["ticker"]).upper()
                price_by_ticker[t] = _as_decimal(r["close"])
                td = r.get("trade_date")
                if isinstance(td, date):
                    last_date_by_t[t] = td.isoformat()
                else:
                    last_date_by_t[t] = to_utc(r["start_ts"]).astimezone(MSK).date().isoformat()
            for t in all_t:
                price_by_ticker.setdefault(t, None)
                last_date_by_t.setdefault(t, None)

            doc_rows = _query_exchange_doc_rows(conn, as_of_utc, today_msk)
            live_res = compute_live_exchange_metrics(doc_rows, all_t, today_msk, as_of_utc)
            live_by_t = live_res["by_ticker"]
            live_meta = live_res["meta"]
            indexes = compute_fund_indexes(snap_cards, price_by_ticker, today_msk)
            median_f = indexes["median_f_score"]
            cash_hurdle = _query_cash_hurdle(conn, as_of_utc, today_msk)

            peer_rows: list[dict[str, Any]] = []
            for t in all_t:
                card = snap_cards.get(t)
                if card is None:
                    continue
                val = compute_live_valuation(card, price_by_ticker[t], today_msk)
                m_l = compute_live_mood(card, price_by_ticker[t])
                nsec = card.get("noise") or {}
                peer_rows.append(
                    {
                        "peer_pool_label": card.get("peer_pool_label") or "прочее",
                        "pe_now": val["pe_now"],
                        "pe_usable_now": val["pe_usable_now"],
                        "pb_now": val["pb_now"],
                        "pb_usable_now": val["pb_usable_now"],
                        "ev_now": val["ev_ebitda_now"],
                        "ev_usable_now": val["ev_usable_now"],
                        "roe_ltm_pct": val["roe_ltm_pct"],
                        "mood_ba_now": m_l["mood_ba_now"],
                        "noise_score_snap": nsec.get("score"),
                    }
                )
            pool_summary = compute_peer_pool_summary(peer_rows)
            pool_by_label = {str(p["peer_pool"]): p for p in pool_summary}

            by_t: dict[str, Any] = {}
            for t in wanted:
                card = snap_cards.get(t)
                detail = build_fund_card_detail(
                    card,
                    ticker=t,
                    price_now=price_by_ticker.get(t),
                    last_bar_date=last_date_by_t.get(t),
                    today_msk=today_msk,
                    snap_as_of=snap_as_of,
                    snap_meta={
                        "as_of_date": snap.get("as_of_date"),
                        "price_ref_date": snap.get("price_ref_date"),
                        "snapshot_available": snap_ok,
                    },
                    mood_pct=indexes["mood_pct_by_ticker"].get(t),
                    median_f=median_f,
                    live_exch=live_by_t.get(t),
                    live_meta=live_meta,
                    cash_hurdle=cash_hurdle,
                )
                detail["peer_pool_median"] = (
                    pool_by_label.get(str(card.get("peer_pool_label"))) if card else None
                )
                by_t[t] = detail

            meta_out = {
                "snapshot_available": snap_ok,
                "snapshot_as_of_date": snap.get("as_of_date"),
                "price_ref_date": snap.get("price_ref_date"),
                "today_msk": today_msk.isoformat(),
                "median_f_score": median_f,
                "live_exchange_meta": live_meta,
            }
            return by_t, meta_out, as_of_utc

    async def get_portfolio(self, *, account_id: str) -> dict[str, Any]:
        if not account_id.strip() or len(account_id) > 64:
            raise ValueError("account_id must be non-blank with length <= 64")
        return await asyncio.to_thread(self._get_portfolio_sync, account_id)

    def _read_snapshot(self, conn: Connection) -> datetime:
        value: Any = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
        if not isinstance(value, datetime):
            raise RegistryDataError("CLOCK_TIMESTAMP_INVALID")
        return to_utc(value)

    @contextmanager
    def _snapshot(self) -> Iterator[tuple[Connection, datetime]]:
        with self.engine.connect() as raw_conn:
            conn = raw_conn.execution_options(
                isolation_level="REPEATABLE READ", postgresql_readonly=True
            )
            with conn.begin():
                yield conn, self._read_snapshot(conn)

    def _list_signals_sync(
        self,
        *,
        limit: int,
        offset: int,
        ticker: str | None,
        class_code: str | None,
        strategy_id: str | None,
        source: str | None,
        direction: str | None,
        risk_approved: bool | None,
        was_executed: bool | None,
        active_only: bool,
        signal_id: UUID | None,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        filters = {
            "ticker": (ticker, "q.ticker = :ticker"),
            "class_code": (class_code, "q.class_code = :class_code"),
            "strategy_id": (strategy_id, "q.strategy_id = :strategy_id"),
            "source": (source, "q.source = :source"),
            "direction": (direction, "q.direction = :direction"),
            "risk_approved": (risk_approved, "q.risk_approved = :risk_approved"),
            "was_executed": (was_executed, "q.was_executed = :was_executed"),
            "signal_id": (signal_id, "q.signal_id = :signal_id"),
        }
        for key, (value, sql_fragment) in filters.items():
            if value is not None:
                clauses.append(sql_fragment)
                params[key] = value

        with self.engine.connect() as raw_conn:
            conn = raw_conn.execution_options(
                isolation_level="REPEATABLE READ", postgresql_readonly=True
            )
            with conn.begin():
                as_of = self._read_snapshot(conn)
                if active_only:
                    clauses.append("q.valid_until > :as_of")
                params["as_of"] = as_of
                where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
                # where_sql contains only fixed SQL fragments from `filters` above;
                # every filter value is passed as a bound parameter in `params`.
                total = int(
                    conn.execute(
                        text(
                            f"SELECT count(*) FROM ({_SIGNALS_BASE_SQL}) q{where_sql}"  # noqa: S608
                        ),
                        params,
                    ).scalar_one()
                )
                page_rows = (
                    conn.execute(
                        text(
                            f"SELECT * FROM ({_SIGNALS_BASE_SQL}) q{where_sql}"  # noqa: S608
                            " ORDER BY q.generated_at DESC, q.signal_id DESC"
                            " LIMIT :limit OFFSET :offset"
                        ),
                        params,
                    )
                    .mappings()
                    .all()
                )
                filter_params = {k: v for k, v in params.items() if k not in ("limit", "offset")}
                entry_where = (
                    where_sql + " AND q.direction <> 'FLAT'"
                    if where_sql
                    else " WHERE q.direction <> 'FLAT'"
                )
                entry_total = int(
                    conn.execute(
                        text(
                            f"SELECT count(*) FROM ({_SIGNALS_BASE_SQL}) q{entry_where}"  # noqa: S608
                        ),
                        filter_params,
                    ).scalar_one()
                )
                basis_rows_raw = (
                    conn.execute(
                        text(
                            f"SELECT q.direction, q.source, q.strategy_id, q.invalidation_note,"  # noqa: S608
                            " q.invalidation_price, q.horizon_seconds, q.risk_approved, q.was_executed"
                            f" FROM ({_SIGNALS_BASE_SQL}) q{entry_where}"
                            " LIMIT 5001"
                        ),
                        filter_params,
                    )
                    .mappings()
                    .all()
                )

        basis_truncated = len(basis_rows_raw) > 5000
        basis_rows = [dict(r) for r in basis_rows_raw[:5000]]
        items: list[dict[str, Any]] = []
        for raw in page_rows:
            row: dict[str, Any] = dict(raw)
            valid_until = to_utc(row["valid_until"])
            row["funnel_stage"] = _funnel_stage(row)
            row["is_active"] = valid_until > as_of
            row["outcome_available"] = row["outcome_id"] is not None
            row["rationale"] = build_signal_rationale_fields(row)
            items.append(row)

        return api_dict(
            {
                "as_of": as_of,
                "trading_env": self.trading_env,
                "items": items,
                "total": total,
                "limit": limit,
                "offset": offset,
                "has_more": offset + len(items) < total,
                "entry_basis_summary": summarize_signal_basis(
                    basis_rows,
                    total=entry_total,
                    truncated=basis_truncated,
                ),
            }
        )

    def _get_signal_chain_sync(self, signal_id: UUID) -> dict[str, Any] | None:
        with self.engine.connect() as raw_conn:
            conn = raw_conn.execution_options(
                isolation_level="REPEATABLE READ", postgresql_readonly=True
            )
            with conn.begin():
                as_of = self._read_snapshot(conn)
                signal_row = (
                    conn.execute(
                        text("SELECT * FROM signals WHERE signal_id = :sid"),
                        {"sid": signal_id},
                    )
                    .mappings()
                    .first()
                )
                if signal_row is None:
                    return None

                decisions = self._fetch_all(
                    conn,
                    "SELECT * FROM risk_decisions WHERE signal_id = :sid"
                    " ORDER BY decided_at ASC, decision_id ASC",
                    signal_id,
                )
                intents = self._fetch_all(
                    conn,
                    "SELECT * FROM order_intents WHERE signal_id = :sid"
                    " ORDER BY created_at ASC, intent_id ASC",
                    signal_id,
                )
                orders = self._fetch_all_join(
                    conn,
                    "SELECT o.* FROM orders o JOIN order_intents oi ON oi.intent_id = o.intent_id",
                    "ORDER BY o.created_at ASC, o.order_uuid ASC",
                    signal_id,
                )
                events = self._fetch_all_join(
                    conn,
                    "SELECT oe.* FROM order_events oe"
                    " JOIN order_intents oi ON oi.intent_id = oe.intent_id",
                    "ORDER BY oe.ingest_seq ASC",
                    signal_id,
                )
                fills = self._fetch_all_join(
                    conn,
                    "SELECT f.*, oi.signal_id AS signal_id FROM fills f"
                    " JOIN orders o ON o.order_uuid = f.order_uuid"
                    " JOIN order_intents oi ON oi.intent_id = o.intent_id",
                    "ORDER BY f.trade_ts ASC, f.ingest_seq ASC",
                    signal_id,
                )
                position_postings = self._fetch_fill_related(
                    conn,
                    "SELECT pl.* FROM position_ledger pl WHERE pl.fill_id IN (",
                    " ORDER BY pl.trade_ts ASC, pl.entry_id ASC",
                    signal_id,
                )
                cash_postings = self._fetch_fill_related(
                    conn,
                    "SELECT cl.* FROM cash_ledger cl WHERE cl.ref_fill_id IN (",
                    " ORDER BY cl.ingest_seq ASC",
                    signal_id,
                )
                outcome_row = (
                    conn.execute(
                        text("SELECT * FROM signal_outcomes WHERE signal_id = :sid"),
                        {"sid": signal_id},
                    )
                    .mappings()
                    .first()
                )

        signal_dict = dict(signal_row)
        return api_dict(
            {
                "as_of": as_of,
                "is_active": to_utc(signal_dict["valid_until"]) > as_of,
                "signal": signal_dict,
                "signal_rationale": build_signal_rationale_fields(signal_dict),
                "risk_decisions": decisions,
                "order_intents": intents,
                "orders": orders,
                "order_events": events,
                "fills": fills,
                "position_postings": position_postings,
                "cash_postings": cash_postings,
                "outcome": dict(outcome_row) if outcome_row is not None else None,
            }
        )

    @staticmethod
    def _fetch_all(conn: Connection, sql: str, signal_id: UUID) -> list[dict[str, Any]]:
        return [dict(r) for r in conn.execute(text(sql), {"sid": signal_id}).mappings().all()]

    @staticmethod
    def _fetch_all_join(
        conn: Connection, select_sql: str, order_sql: str, signal_id: UUID
    ) -> list[dict[str, Any]]:
        sql = f"{select_sql} WHERE oi.signal_id = :sid {order_sql}"
        return [dict(r) for r in conn.execute(text(sql), {"sid": signal_id}).mappings().all()]

    @staticmethod
    def _fetch_fill_related(
        conn: Connection, prefix_sql: str, order_sql: str, signal_id: UUID
    ) -> list[dict[str, Any]]:
        subquery = (
            "SELECT f.fill_id FROM fills f"
            " JOIN orders o ON o.order_uuid = f.order_uuid"
            " JOIN order_intents oi ON oi.intent_id = o.intent_id"
            " WHERE oi.signal_id = :sid)"
        )
        sql = f"{prefix_sql}{subquery}{order_sql}"
        return [dict(r) for r in conn.execute(text(sql), {"sid": signal_id}).mappings().all()]

    def _load_account_cycles(
        self, conn: Connection, account_id: str, as_of: datetime
    ) -> list[LogicalTrade]:
        raw_real_fills = [
            _row_to_fill(r)
            for r in conn.execute(
                text(_FILLS_FOR_ACCOUNT_SQL), {"account_id": account_id}
            ).mappings()
        ]
        pl_rows = conn.execute(
            text(_POSITION_LEDGER_CHECK_SQL), {"account_id": account_id}
        ).mappings()
        pl_map: dict[str, tuple[int, int, int]] = {}
        for r in pl_rows:
            pl_map[str(r["instrument_uid"])] = (
                int(r["trade_lots"]),
                int(r["incident_adj_lots"]),
                int(r["non_trade_rows"]),
            )

        real_fills_net: dict[str, int] = {}
        for fill in raw_real_fills:
            delta = fill.qty_lots if fill.side == "BUY" else -fill.qty_lots
            real_fills_net[fill.instrument_uid] = real_fills_net.get(fill.instrument_uid, 0) + delta

        total_pl_net: dict[str, int] = {}
        for uid in sorted(set(real_fills_net) | set(pl_map)):
            trade_lots, incident_adj_lots, non_trade_rows = pl_map.get(uid, (0, 0, 0))
            if non_trade_rows > 0:
                raise RegistryDataError("NON_TRADE_POSITION_POSTINGS_UNSUPPORTED", uid)
            if real_fills_net.get(uid, 0) != trade_lots:
                raise RegistryDataError("POSITION_LEDGER_MISMATCH", uid)
            total_pl_net[uid] = trade_lots + incident_adj_lots

        adj_db_rows = [
            dict(r)
            for r in conn.execute(
                text(
                    "SELECT pl.entry_id, pl.instrument_uid, pl.qty_lots_delta, pl.trade_ts,"
                    " pl.settlement_date, pl.trace_id, c.amount_rub AS cash_principal"
                    " FROM position_ledger pl"
                    " JOIN cash_ledger c ON c.account_id = pl.account_id"
                    " AND c.trace_id = pl.trace_id AND c.entry_type = 'TRADE_PRINCIPAL'"
                    " AND c.ref_fill_id IS NULL"
                    " WHERE pl.account_id = :account_id AND pl.entry_type = 'INCIDENT_RESOLUTION'"
                    " ORDER BY pl.trade_ts ASC, pl.entry_id ASC"
                ),
                {"account_id": account_id},
            ).mappings()
        ]
        adj_fills: list[FillRecord] = []
        if adj_db_rows:
            lot_by_uid: dict[str, int] = {}
            meta_by_uid: dict[str, tuple[str, str]] = {}
            last_order_by_uid: dict[str, UUID] = {}
            max_real_seq = 0
            for f in sorted(raw_real_fills, key=lambda x: (x.trade_ts, x.ingest_seq)):
                if f.lot_size is not None:
                    lot_by_uid[f.instrument_uid] = int(f.lot_size)
                meta_by_uid[f.instrument_uid] = (f.ticker, f.class_code)
                last_order_by_uid[f.instrument_uid] = f.order_uuid
                max_real_seq = max(max_real_seq, int(f.ingest_seq))

            seen_traces: set[str] = set()
            for idx, ar in enumerate(adj_db_rows):
                tr_id = str(ar["trace_id"])
                if tr_id in seen_traces:
                    raise RegistryDataError("INCIDENT_RESOLUTION_TRACE_DUPLICATE", tr_id)
                seen_traces.add(tr_id)
                uid = str(ar["instrument_uid"])
                qty_delta = int(ar["qty_lots_delta"])
                if uid not in lot_by_uid or qty_delta == 0 or ar["cash_principal"] is None:
                    raise RegistryDataError("INCIDENT_RESOLUTION_LOT_OR_PRINCIPAL_MISSING", uid)
                ls = lot_by_uid[uid]
                principal_abs = abs(_as_decimal(ar["cash_principal"]))
                qty_lots = abs(qty_delta)
                price = principal_abs / Decimal(qty_lots * ls)
                ticker, cc = meta_by_uid.get(uid, ("ADJ", "TQBR"))
                adj_fills.append(
                    FillRecord(
                        fill_id=_as_uuid(ar["entry_id"]),
                        account_id=account_id,
                        trade_id=f"incident-resolution:{_as_uuid(ar['entry_id'])}",
                        order_uuid=last_order_by_uid.get(uid, _as_uuid(ar["entry_id"])),
                        instrument_uid=uid,
                        ticker=ticker,
                        class_code=cc,
                        side="BUY" if qty_delta > 0 else "SELL",
                        qty_lots=qty_lots,
                        price=price,
                        commission_rub=Decimal("0"),
                        currency="RUB",
                        trade_ts=ar["trade_ts"],
                        settlement_date=ar["settlement_date"],
                        ingest_seq=max_real_seq + idx + 1,
                        lot_size=ls,
                    )
                )
        all_raw_fills = raw_real_fills + adj_fills
        order_uuids = sorted({f.order_uuid for f in all_raw_fills}, key=str)
        order_level_fees: dict[UUID, Decimal] = {}
        if order_uuids:
            note_to_order: dict[str, UUID] = {
                order_stream_commission_note(u): u for u in order_uuids
            }
            fee_rows = conn.execute(
                text(
                    "SELECT note, COALESCE(SUM(-amount_rub), 0) AS fee_total FROM cash_ledger"
                    " WHERE account_id = :account_id AND entry_type = 'COMMISSION'"
                    " AND ref_fill_id IS NULL AND note IN :notes GROUP BY note"
                ).bindparams(bindparam("notes", expanding=True)),
                {"account_id": account_id, "notes": list(note_to_order)},
            ).mappings()
            for fr in fee_rows:
                ou = note_to_order.get(str(fr["note"]))
                if ou is not None:
                    order_level_fees[ou] = _as_decimal(fr["fee_total"])
        fills = allocate_order_commissions_to_fills(all_raw_fills, order_level_fees)

        prelim = build_logical_trades(
            fills,
            {},
            as_of=as_of,
            mark_stale_after_seconds=self.mark_stale_after_seconds,
        )
        open_uids = sorted({t.instrument_uid for t in prelim if t.status == "OPEN"})
        marks = self._load_marks(conn, open_uids, as_of) if open_uids else {}
        trades = build_logical_trades(
            fills,
            marks,
            as_of=as_of,
            mark_stale_after_seconds=self.mark_stale_after_seconds,
        )
        open_sum_by_uid: dict[str, int] = {}
        for trade in trades:
            if trade.status == "CLOSED" and trade.open_lots != 0:
                raise RegistryDataError("POSITION_LEDGER_MISMATCH", trade.instrument_uid)
            if trade.status == "OPEN":
                open_sum_by_uid[trade.instrument_uid] = (
                    open_sum_by_uid.get(trade.instrument_uid, 0) + trade.open_lots
                )
        for uid in set(total_pl_net) | set(open_sum_by_uid):
            if open_sum_by_uid.get(uid, 0) != total_pl_net.get(uid, 0):
                raise RegistryDataError("POSITION_LEDGER_MISMATCH", uid)
        return trades

    def _load_marks(
        self, conn: Connection, uids: list[str], as_of: datetime
    ) -> dict[str, MarkRecord]:
        stmt = text(_MARKS_SQL).bindparams(bindparam("uids", expanding=True))
        rows = conn.execute(stmt, {"uids": uids, "as_of": as_of}).mappings().all()
        return {
            str(r["instrument_uid"]): MarkRecord(
                instrument_uid=str(r["instrument_uid"]),
                price=_as_decimal(r["price"]),
                mark_ts=r["mark_ts"],
                is_stale=bool(r["is_stale"]),
                timeframe=str(r["timeframe"]),
                mark_source="bars",
            )
            for r in rows
        }

    @staticmethod
    def _fetch_signals_map(
        conn: Connection, signal_ids: Sequence[UUID]
    ) -> dict[str, dict[str, Any]]:
        unique_ids = list(dict.fromkeys(signal_ids))
        out: dict[str, dict[str, Any]] = {}
        for start in range(0, len(unique_ids), 5000):
            chunk = unique_ids[start : start + 5000]
            rows = (
                conn.execute(
                    text(
                        "SELECT signal_id, strategy_id, source, direction, invalidation_note,"
                        " invalidation_price, horizon_seconds FROM signals"
                        " WHERE signal_id IN :sids"
                    ).bindparams(bindparam("sids", expanding=True)),
                    {"sids": chunk},
                )
                .mappings()
                .all()
            )
            for r in rows:
                out[str(r["signal_id"])] = dict(r)
        return out

    @staticmethod
    def _trade_entry_rationale(
        trade: LogicalTrade, signals_map: Mapping[str, dict[str, Any]]
    ) -> dict[str, Any]:
        for sid in trade.signal_ids:
            sig = signals_map.get(str(sid))
            if sig is not None:
                info = build_signal_rationale_fields(sig)
                return {
                    "action_ru": "ПОКУПКА (вход в длинную позицию)",
                    "exit_action_ru": (
                        "ПРОДАЖА (закрытие позиции)"
                        if trade.status == "CLOSED"
                        else "ПРОДАЖА (при закрытии позиции)"
                    ),
                    "basis_tag": info["basis_tag"],
                    "basis_label": info["basis_label"],
                    "text_ru": info["text_ru"],
                    "strategy_id": info["strategy_id"],
                    "source": info["source"],
                    "signal_id": str(sid),
                    "stop_price": sig.get("invalidation_price"),
                }
        return no_signal_trade_rationale()

    def _list_trades_sync(
        self,
        *,
        account_id: str,
        limit: int,
        offset: int,
        ticker: str | None,
        class_code: str | None,
        status: str | None,
        signal_id: UUID | None,
        sort: str,
    ) -> dict[str, Any]:
        with self.engine.connect() as raw_conn:
            conn = raw_conn.execution_options(
                isolation_level="REPEATABLE READ", postgresql_readonly=True
            )
            with conn.begin():
                as_of = self._read_snapshot(conn)
                trades = self._load_account_cycles(conn, account_id, as_of)
                all_sids = [sid for t in trades for sid in t.signal_ids]
                signals_map = self._fetch_signals_map(conn, all_sids) if all_sids else {}

        filtered = [
            t
            for t in trades
            if (ticker is None or t.ticker == ticker)
            and (class_code is None or t.class_code == class_code)
            and (status is None or t.status == status)
            and (signal_id is None or signal_id in t.signal_ids)
        ]
        if sort == "opened_at":
            filtered.sort(key=lambda t: (t.opened_at, str(t.cycle_id)), reverse=True)
        else:
            filtered.sort(
                key=lambda t: (
                    t.closed_at is not None,
                    t.closed_at if t.closed_at is not None else t.opened_at,
                    str(t.cycle_id),
                ),
                reverse=True,
            )

        summary_dict = summarize_trades(filtered).model_dump(mode="python")
        basis_inputs: list[dict[str, Any]] = []
        for t in filtered:
            er = self._trade_entry_rationale(t, signals_map)
            basis_inputs.append(
                {
                    "basis_tag": er["basis_tag"],
                    "basis_label": er["basis_label"],
                    "status": t.status,
                    "net_pnl_rub": t.net_pnl_rub,
                    "return_bps": t.return_bps,
                }
            )
        summary_dict["entry_basis_summary"] = summarize_trade_basis(basis_inputs)

        page_items: list[dict[str, Any]] = []
        for t in filtered[offset : offset + limit]:
            d = t.model_dump(mode="python")
            d["entry_rationale"] = self._trade_entry_rationale(t, signals_map)
            page_items.append(d)
        page_len = len(page_items)
        return api_dict(
            {
                "as_of": as_of,
                "trading_env": self.trading_env,
                "summary": summary_dict,
                "items": page_items,
                "total": len(filtered),
                "limit": limit,
                "offset": offset,
                "has_more": offset + page_len < len(filtered),
            }
        )

    def _get_trade_detail_sync(self, account_id: str, cycle_id: UUID) -> dict[str, Any] | None:
        with self.engine.connect() as raw_conn:
            conn = raw_conn.execution_options(
                isolation_level="REPEATABLE READ", postgresql_readonly=True
            )
            with conn.begin():
                as_of = self._read_snapshot(conn)
                trades = self._load_account_cycles(conn, account_id, as_of)
                trade = next((t for t in trades if t.cycle_id == cycle_id), None)
                if trade is None:
                    return None
                detail_signals_map = (
                    self._fetch_signals_map(conn, trade.signal_ids) if trade.signal_ids else {}
                )

                fill_ids = trade.fill_ids
                fills = (
                    conn.execute(
                        text(
                            "SELECT f.*, oi.signal_id AS signal_id FROM fills f"
                            " JOIN orders o ON o.order_uuid = f.order_uuid"
                            " JOIN order_intents oi ON oi.intent_id = o.intent_id"
                            " WHERE f.fill_id IN :fill_ids"
                            " ORDER BY f.trade_ts ASC, f.ingest_seq ASC"
                        ).bindparams(bindparam("fill_ids", expanding=True)),
                        {"fill_ids": fill_ids},
                    )
                    .mappings()
                    .all()
                )
                pl_rows = (
                    conn.execute(
                        text(
                            "SELECT * FROM position_ledger WHERE fill_id IN :fill_ids"
                            " OR entry_id IN :fill_ids"
                            " ORDER BY trade_ts ASC, entry_id ASC"
                        ).bindparams(bindparam("fill_ids", expanding=True)),
                        {"fill_ids": fill_ids},
                    )
                    .mappings()
                    .all()
                )
                comm_notes = [order_stream_commission_note(u) for u in trade.order_uuids]
                cash_rows = (
                    conn.execute(
                        text(
                            "SELECT * FROM cash_ledger WHERE ref_fill_id IN :fill_ids"
                            " OR (entry_type = 'COMMISSION' AND ref_fill_id IS NULL"
                            " AND note IN :comm_notes)"
                            " OR (entry_type = 'TRADE_PRINCIPAL' AND ref_fill_id IS NULL"
                            " AND trace_id IN (SELECT trace_id FROM position_ledger"
                            " WHERE entry_id IN :fill_ids"
                            " AND entry_type = 'INCIDENT_RESOLUTION'))"
                            " ORDER BY ingest_seq ASC"
                        ).bindparams(
                            bindparam("fill_ids", expanding=True),
                            bindparam("comm_notes", expanding=True),
                        ),
                        {"fill_ids": fill_ids, "comm_notes": comm_notes},
                    )
                    .mappings()
                    .all()
                )

        cash_net = Decimal("0")
        other_cash_rows = 0
        for row in cash_rows:
            entry_type = str(row["entry_type"])
            if entry_type in ("TRADE_PRINCIPAL", "COMMISSION"):
                cash_net += _as_decimal(row["amount_rub"])
            else:
                other_cash_rows += 1
        if trade.direction == "SHORT":
            expected_cash = (
                trade.realized_pnl_rub + trade.open_cost_principal_rub - trade.open_entry_fees_rub
            )
        else:
            expected_cash = (
                trade.realized_pnl_rub - trade.open_cost_principal_rub - trade.open_entry_fees_rub
            )
        pl_net_lots = sum(int(r["qty_lots_delta"]) for r in pl_rows)
        expected_open_lots = trade.open_lots if trade.status == "OPEN" else 0
        reconciles = (
            cash_net == expected_cash and other_cash_rows == 0 and pl_net_lots == expected_open_lots
        )
        if not reconciles:
            raise RegistryDataError("CASH_LEDGER_MISMATCH", str(trade.cycle_id))

        return api_dict(
            {
                "as_of": as_of,
                "trading_env": self.trading_env,
                "trade": trade,
                "entry_rationale": self._trade_entry_rationale(trade, detail_signals_map),
                "fills": [dict(r) for r in fills],
                "position_postings": [dict(r) for r in pl_rows],
                "cash_postings": [dict(r) for r in cash_rows],
                "reconciliation": {
                    "cash_net_postings_rub": cash_net,
                    "expected_cash_net_rub": expected_cash,
                    "position_ledger_net_lots": pl_net_lots,
                    "expected_open_lots": expected_open_lots,
                    "other_cash_rows_excluded": other_cash_rows,
                    "reconciles": reconciles,
                },
            }
        )

    def _list_bars_sync(
        self,
        *,
        instrument_uid: str,
        timeframe: str,
        limit: int,
        source: str | None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "uid": instrument_uid,
            "tf": timeframe,
            "fetch_limit": limit + INDICATOR_WARMUP_BARS,
        }
        params["source"] = source

        with self._snapshot() as (conn, as_of):
            params["as_of"] = as_of
            sql = (
                "SELECT DISTINCT ON (b.instrument_uid, b.timeframe, b.start_ts)"
                " b.instrument_uid, b.timeframe, b.start_ts, b.end_ts, b.available_ts,"
                " i.ticker, i.class_code, b.open, b.high, b.low, b.close,"
                " b.volume_lots, b.is_stale, b.source"
                " FROM bars b JOIN instruments i ON i.instrument_uid = b.instrument_uid"
                " WHERE b.instrument_uid = :uid AND b.timeframe = :tf"
                " AND b.end_ts <= :as_of AND b.available_ts <= :as_of"
                " AND (CAST(:source AS text) IS NULL OR b.source = CAST(:source AS text))"
                " ORDER BY b.instrument_uid ASC, b.timeframe ASC, b.start_ts DESC, b.source ASC"
                " LIMIT :fetch_limit"
            )
            rows = conn.execute(text(sql), params).mappings().all()
            tf_rows = conn.execute(
                text(
                    "SELECT DISTINCT b.timeframe FROM bars b"
                    " WHERE b.instrument_uid = :uid AND b.available_ts <= :as_of"
                    " ORDER BY b.timeframe ASC"
                ),
                {"uid": instrument_uid, "as_of": as_of},
            ).fetchall()
            available_timeframes = [str(r[0]) for r in tf_rows]
            adj_rows = (
                conn.execute(
                    text(
                        "SELECT ex_date, adjustment_factor, available_ts FROM price_adjustments"
                        " WHERE instrument_uid = :uid AND available_ts <= :as_of"
                        " ORDER BY ex_date ASC, action_type ASC, source ASC, available_ts ASC"
                    ),
                    {"uid": instrument_uid, "as_of": as_of},
                )
                .mappings()
                .all()
            )

        bar_inputs = [
            MarketBarInput(
                instrument_uid=str(r["instrument_uid"]),
                timeframe=str(r["timeframe"]),
                ticker=str(r["ticker"]),
                class_code=str(r["class_code"]),
                start_ts=r["start_ts"],
                end_ts=r["end_ts"],
                available_ts=r["available_ts"],
                open=_as_decimal(r["open"]),
                high=_as_decimal(r["high"]),
                low=_as_decimal(r["low"]),
                close=_as_decimal(r["close"]),
                volume_lots=int(r["volume_lots"]),
                is_stale=bool(r["is_stale"]),
                source=str(r["source"]),
            )
            for r in rows
        ]
        adjustments = [
            TotalReturnAdjustment(
                ex_date=r["ex_date"],
                factor=_as_decimal(r["adjustment_factor"]),
                available_ts=to_utc(r["available_ts"]),
            )
            for r in adj_rows
        ]
        series = build_market_series(bar_inputs, adjustments, as_of=as_of, series_limit=limit)
        series.update(
            {
                "as_of": as_of,
                "trading_env": self.trading_env,
                "instrument_uid": instrument_uid,
                "ticker": bar_inputs[0].ticker if bar_inputs else None,
                "timeframe": timeframe,
                "available_timeframes": available_timeframes,
            }
        )
        return api_dict(series)

    def _get_context_sync(self) -> dict[str, Any]:
        main_raw = os.environ.get(
            "PAPER_REPORT_ACCOUNT_IDS", "50cf639d-5e4a-4fa5-8558-50a57f4f82b5"
        )
        main_ids = [x.strip() for x in main_raw.split() if x.strip()]
        with self._snapshot() as (conn, as_of):
            ks_row = (
                conn.execute(text("SELECT * FROM kill_switch_state WHERE id = 1"))
                .mappings()
                .first()
            )
            if ks_row is None:
                raise RegistryDataError("KILL_SWITCH_STATE_MISSING")

            acc_rows = (
                conn.execute(
                    text(
                        "SELECT a.account_id AS account_id,"
                        " COALESCE(f.fills_count, 0)::bigint AS fills_count,"
                        " f.last_trade_ts AS last_trade_ts"
                        " FROM (SELECT account_id FROM cash_ledger UNION SELECT account_id FROM fills) a"
                        " LEFT JOIN ("
                        "   SELECT account_id, COUNT(*)::bigint AS fills_count, MAX(trade_ts) AS last_trade_ts"
                        "   FROM fills GROUP BY account_id"
                        " ) f ON f.account_id = a.account_id"
                        " LIMIT 50"
                    )
                )
                .mappings()
                .all()
            )
            available_accounts = _build_available_accounts(acc_rows, main_ids)
            scanner_fp_row = (
                conn.execute(
                    text(
                        "SELECT (SELECT count(*) FROM bars WHERE timeframe = '1d') AS bars_n,"
                        " (SELECT COALESCE(max(ingested_at), 'epoch'::timestamptz) FROM bars WHERE timeframe = '1d') AS bars_max_ing,"
                        " (SELECT count(*) FROM price_adjustments) AS pa_n,"
                        " (SELECT COALESCE(max(id), 0) FROM price_adjustments) AS pa_max_id,"
                        " (SELECT count(*) FROM corporate_actions) AS ca_n,"
                        " (SELECT COALESCE(max(id), 0) FROM corporate_actions) AS ca_max_id,"
                        " (SELECT count(*) FROM instrument_params_history) AS ip_n,"
                        " (SELECT count(*) FROM instruments) AS inst_n,"
                        " (SELECT count(*) FROM index_constituents_history) AS ich_n,"
                        " (SELECT COALESCE(max(id), 0) FROM index_constituents_history) AS ich_max_id,"
                        " (SELECT count(*) FROM macro_observations WHERE series_code = 'RUSFAR') AS r_n,"
                        " (SELECT COALESCE(max(id), 0) FROM macro_observations WHERE series_code = 'RUSFAR') AS r_max_id,"
                        " (SELECT count(*) FROM documents WHERE source = 'MOEX_ISS_SITENEWS') AS doc_n,"
                        " (SELECT COALESCE(max(available_ts), 'epoch'::timestamptz) FROM documents"
                        " WHERE source = 'MOEX_ISS_SITENEWS') AS doc_max_av"
                    )
                )
                .mappings()
                .one()
            )
            scanner_fp = (
                f"{scanner_fp_row['bars_n']}:{scanner_fp_row['bars_max_ing']}:"
                f"{scanner_fp_row['pa_n']}:{scanner_fp_row['pa_max_id']}:"
                f"{scanner_fp_row['ca_n']}:{scanner_fp_row['ca_max_id']}:"
                f"{scanner_fp_row['ich_n']}:{scanner_fp_row['ich_max_id']}:"
                f"{scanner_fp_row['r_n']}:{scanner_fp_row['r_max_id']}:"
                f"{scanner_fp_row['ip_n']}:{scanner_fp_row['inst_n']}:"
                f"{scanner_fp_row['doc_n']}:{scanner_fp_row['doc_max_av']}:"
                f"{to_utc(as_of).astimezone(MSK).date().isoformat()}"
            )
            if (
                self._market_scanner_cache_key == scanner_fp
                and self._market_scanner_cache_value is not None
            ):
                market_scanner = self._market_scanner_cache_value
            else:
                market_scanner = _query_market_scanner(conn, as_of)
                self._market_scanner_cache_key = scanner_fp
                self._market_scanner_cache_value = market_scanner

            rec_row = (
                conn.execute(
                    text(
                        "SELECT"
                        " COUNT(*) FILTER (WHERE status = 'OPEN')::bigint AS open_status_count,"
                        " COUNT(*) FILTER (WHERE status <> 'RESOLVED')::bigint AS unresolved_count,"
                        " COUNT(*) FILTER (WHERE status <> 'RESOLVED' AND severity = 'CRITICAL')::bigint"
                        "   AS unresolved_critical_count,"
                        " MIN(detected_at) FILTER (WHERE status <> 'RESOLVED')"
                        "   AS oldest_unresolved_detected_at"
                        " FROM reconcile_incidents"
                    )
                )
                .mappings()
                .one()
            )
            last_bar_end: Any = conn.execute(
                text("SELECT MAX(end_ts) FROM bars WHERE available_ts <= :as_of"),
                {"as_of": as_of},
            ).scalar_one()
            session_rows = (
                conn.execute(
                    text(
                        "SELECT exchange, session_profile, interval_type, start_ts, end_ts"
                        " FROM session_intervals"
                        " WHERE start_ts <= :as_of AND end_ts > :as_of AND available_ts <= :as_of"
                        " ORDER BY interval_type ASC, start_ts ASC LIMIT 2"
                    ),
                    {"as_of": as_of},
                )
                .mappings()
                .all()
            )
            last_bar_tmp = to_utc(last_bar_end) if isinstance(last_bar_end, datetime) else None
            ks_tmp = dict(ks_row)
            rc_unres_tmp = int(rec_row["unresolved_count"])
            health_block = self._context_health_block(
                conn=conn,
                as_of=as_of,
                ks_mode=str(ks_tmp["mode"]),
                unresolved_count=rc_unres_tmp,
                last_bar_ts=last_bar_tmp,
                reconcile_confirmed_clean=(
                    rc_unres_tmp == 0 and ks_tmp["last_reconcile_clean_at"] is not None
                ),
            )

        kill_switch = dict(ks_row)
        last_bar_ts = to_utc(last_bar_end) if isinstance(last_bar_end, datetime) else None
        oldest_rec_ts = rec_row["oldest_unresolved_detected_at"]
        oldest_rec_utc = to_utc(oldest_rec_ts) if isinstance(oldest_rec_ts, datetime) else None
        unresolved_count = int(rec_row["unresolved_count"])

        return api_dict(
            {
                "as_of": as_of,
                "trading_env": self.trading_env,
                "live_trading_enabled": False,
                "kill_switch": kill_switch,
                "reconcile": {
                    "open_status_count": int(rec_row["open_status_count"]),
                    "unresolved_count": unresolved_count,
                    "unresolved_critical_count": int(rec_row["unresolved_critical_count"]),
                    "oldest_unresolved_detected_at": oldest_rec_utc,
                    "oldest_unresolved_age_seconds": (
                        seconds_between(oldest_rec_utc, as_of)
                        if oldest_rec_utc is not None
                        else None
                    ),
                    "last_reconcile_clean_at": kill_switch["last_reconcile_clean_at"],
                    "reconcile_confirmed_clean": (
                        unresolved_count == 0 and kill_switch["last_reconcile_clean_at"] is not None
                    ),
                },
                "market_data": {
                    "last_bar_end_ts": last_bar_ts,
                    "last_bar_age_seconds": (
                        seconds_between(last_bar_ts, as_of) if last_bar_ts is not None else None
                    ),
                    "active_session": dict(session_rows[0]) if len(session_rows) == 1 else None,
                    "active_session_ambiguous": len(session_rows) > 1,
                },
                "health": health_block,
                "available_accounts": available_accounts,
                "market_scanner": market_scanner,
            }
        )

    def _context_health_block(
        self,
        *,
        conn: Connection,
        as_of: datetime,
        ks_mode: str,
        unresolved_count: int,
        last_bar_ts: datetime | None,
        reconcile_confirmed_clean: bool,
    ) -> dict[str, Any]:
        base_status = (
            "RISK_HALT"
            if ks_mode != "NORMAL"
            else (
                "RECONCILE_INCIDENTS"
                if unresolved_count > 0
                else (
                    "NO_MARKET_DATA" if last_bar_ts is None else "DATA_PRESENT_TELEMETRY_INCOMPLETE"
                )
            )
        )
        tele_row = (
            conn.execute(
                text(
                    "SELECT occurred_at, payload FROM audit_log"
                    " WHERE event_type = 'runtime_health_snapshot'"
                    " AND occurred_at <= :as_of AND recorded_at <= :as_of"
                    " ORDER BY audit_seq DESC LIMIT 1"
                ),
                {"as_of": as_of},
            )
            .mappings()
            .first()
        )
        if tele_row is None:
            return {
                "status": base_status,
                "healthy_confirmed": False,
                "orderbook_consistent": None,
                "monotonic_quote_age_ms": None,
                "recovery_coordinator_state": None,
                "unavailable_telemetry": [
                    "MONOTONIC_QUOTE_AGE_NOT_PERSISTED",
                    "ORDERBOOK_CONSISTENCY_NOT_PERSISTED",
                    "RECOVERY_COORDINATOR_STATE_NOT_PERSISTED",
                ],
                "note": (
                    "Потоковые метрики стакана/монотонного возраста и RecoveryCoordinator ещё не пишутся в БД; "
                    "зелёный статус OK не выставляется только по наличию строк в БД."
                ),
            }

        occ_ts = tele_row["occurred_at"]
        payload = tele_row["payload"] if isinstance(tele_row["payload"], dict) else {}
        age_seconds = (
            seconds_between(to_utc(occ_ts), as_of) if isinstance(occ_ts, datetime) else None
        )
        fresh = age_seconds is not None and Decimal("-1") <= age_seconds <= Decimal(
            self.telemetry_stale_after_seconds
        )
        if not fresh:
            stale_base = (
                base_status
                if base_status != "DATA_PRESENT_TELEMETRY_INCOMPLETE"
                else "DATA_PRESENT_TELEMETRY_STALE"
            )
            return {
                "status": stale_base,
                "healthy_confirmed": False,
                "orderbook_consistent": None,
                "monotonic_quote_age_ms": None,
                "recovery_coordinator_state": None,
                "telemetry_fresh": False,
                "telemetry_last_snapshot_age_seconds": age_seconds,
                "unavailable_telemetry": ["TELEMETRY_SNAPSHOT_STALE"],
                "note": (
                    "Последний снапшот потоковой телеметрии устарел относительно as_of — поля стакана/"
                    "возраста/RecoveryCoordinator скрыты (null), зелёный статус запрещён."
                ),
            }

        ob_consistent = payload.get("orderbook_consistent")
        ob_val = ob_consistent if isinstance(ob_consistent, bool) else None
        qa_raw = payload.get("monotonic_quote_age_ms")
        qa_val: Decimal | None = None
        try:
            if qa_raw is not None:
                parsed_qa = Decimal(str(qa_raw))
                if parsed_qa.is_finite() and parsed_qa >= 0:
                    qa_val = parsed_qa
        except Exception:
            qa_val = None
        rc_raw = payload.get("recovery_coordinator_state")
        rc_val = (
            str(rc_raw)
            if rc_raw in ("BOOT", "RECONCILING", "READY", "SAFE_WAIT", "HALT_NEW")
            else None
        )
        lat_p50 = _opt_decimal(payload.get("order_path_latency_ms_p50"))
        lat_p95 = _opt_decimal(payload.get("order_path_latency_ms_p95"))
        lat_p99 = _opt_decimal(payload.get("order_path_latency_ms_p99"))

        healthy = (
            ks_mode == "NORMAL"
            and unresolved_count == 0
            and reconcile_confirmed_clean
            and last_bar_ts is not None
            and ob_val is True
            and rc_val == "READY"
            and qa_val is not None
            and qa_val <= self.telemetry_max_quote_age_ms
        )
        if healthy:
            status = "OK"
        elif ks_mode != "NORMAL":
            status = "RISK_HALT"
        elif unresolved_count > 0:
            status = "RECONCILE_INCIDENTS"
        elif last_bar_ts is None:
            status = "NO_MARKET_DATA"
        else:
            status = "TELEMETRY_PRESENT_NOT_HEALTHY"

        missing: list[str] = []
        if ob_val is None:
            missing.append("ORDERBOOK_CONSISTENCY_INVALID_IN_SNAPSHOT")
        if qa_val is None:
            missing.append("MONOTONIC_QUOTE_AGE_INVALID_IN_SNAPSHOT")
        if rc_val is None:
            missing.append("RECOVERY_COORDINATOR_STATE_INVALID_IN_SNAPSHOT")

        return {
            "status": status,
            "healthy_confirmed": healthy,
            "orderbook_consistent": ob_val,
            "monotonic_quote_age_ms": qa_val,
            "recovery_coordinator_state": rc_val,
            "order_path_latency_ms_p50": lat_p50,
            "order_path_latency_ms_p95": lat_p95,
            "order_path_latency_ms_p99": lat_p99,
            "duplicate_orders_total": _opt_int(payload.get("duplicate_orders_total")),
            "unauthorized_orders_total": _opt_int(payload.get("unauthorized_orders_total")),
            "risk_halt_ms_total": _opt_decimal(payload.get("risk_halt_ms_total")),
            "telemetry_fresh": True,
            "telemetry_last_snapshot_age_seconds": age_seconds,
            "unavailable_telemetry": missing,
            "note": (
                "Свежий снапшот телеметрии из audit_log + kill-switch + подтверждённая чистая сверка reconcile; "
                "зелёный OK ставится только при одновременном выполнении всех условий."
            ),
        }

    def _get_portfolio_sync(self, account_id: str) -> dict[str, Any]:
        pa = self.paper_acceptance
        tca_fetch_limit = 2001
        with self._snapshot() as (conn, as_of):
            trades = self._load_account_cycles(conn, account_id, as_of)
            by_type_rows = [
                (str(r["entry_type"]), _as_decimal(r["amount_rub"]), int(r["rows_count"]))
                for r in conn.execute(
                    text(
                        "SELECT entry_type, SUM(amount_rub) AS amount_rub, COUNT(*)::bigint AS rows_count"
                        " FROM cash_ledger WHERE account_id = :acc GROUP BY entry_type"
                        " ORDER BY entry_type ASC"
                    ),
                    {"acc": account_id},
                ).mappings()
            ]
            settled_cash = _as_decimal(
                conn.execute(
                    text(
                        "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger"
                        " WHERE account_id = :acc AND settlement_date <= :cutoff"
                    ),
                    {"acc": account_id, "cutoff": as_of.date()},
                ).scalar_one()
            )
            active_reserved = _as_decimal(
                conn.execute(
                    text(
                        "SELECT COALESCE(SUM(cr.amount_rub), 0) FROM cash_reservations cr"
                        " JOIN orders o ON o.order_uuid = cr.order_uuid"
                        " WHERE cr.account_id = :acc AND cr.status = 'ACTIVE'"
                        " AND o.status NOT IN ('FILLED', 'CANCELED', 'REJECTED', 'EXPIRED')"
                    ),
                    {"acc": account_id},
                ).scalar_one()
            )
            external_amounts = [
                _as_decimal(r[0])
                for r in conn.execute(
                    text(
                        "SELECT amount_rub FROM cash_ledger WHERE account_id = :acc"
                        " AND entry_type IN ('CASH_DEPOSIT', 'CASH_WITHDRAWAL')"
                        " ORDER BY effective_ts ASC, ingest_seq ASC"
                    ),
                    {"acc": account_id},
                ).fetchall()
            ]
            unresolved_for_account = int(
                conn.execute(
                    text(
                        "SELECT COUNT(*)::bigint FROM reconcile_incidents"
                        " WHERE account_id = :acc AND status <> 'RESOLVED'"
                    ),
                    {"acc": account_id},
                ).scalar_one()
            )

            window_start = self.paper_window_started_at
            main_days_in_window: int | None = None
            main_days_unverified: int | None = None
            closed_in_window: int | None = None
            if window_start is not None:
                cal_row = (
                    conn.execute(
                        text(
                            "SELECT COUNT(DISTINCT trade_session_date)::bigint AS days_count,"
                            " COUNT(DISTINCT trade_session_date) FILTER (WHERE fact_traded IS NULL)::bigint"
                            " AS unverified_days"
                            " FROM session_calendar"
                            " WHERE session_profile = 'main' AND is_trading_day = TRUE"
                            " AND available_ts <= :as_of"
                            " AND trade_session_date >= :d_from AND trade_session_date <= :d_to"
                        ),
                        {
                            "as_of": as_of,
                            "d_from": window_start.astimezone(MSK).date(),
                            "d_to": as_of.astimezone(MSK).date(),
                        },
                    )
                    .mappings()
                    .one()
                )
                main_days_in_window = int(cal_row["days_count"])
                main_days_unverified = int(cal_row["unverified_days"])
                closed_in_window = sum(
                    1
                    for t in trades
                    if t.status == "CLOSED"
                    and t.closed_at is not None
                    and t.closed_at >= window_start
                )

            cash_items = [
                CashLedgerFlowItem(
                    entry_type=str(r["entry_type"]),
                    amount_rub=_as_decimal(r["amount_rub"]),
                    effective_ts=to_utc(r["effective_ts"]),
                    ingest_seq=int(r["ingest_seq"]),
                )
                for r in conn.execute(
                    text(
                        "SELECT entry_type, amount_rub, effective_ts, ingest_seq"
                        " FROM cash_ledger WHERE account_id = :acc"
                        " ORDER BY effective_ts ASC, ingest_seq ASC"
                    ),
                    {"acc": account_id},
                ).mappings()
            ]
            position_items = [
                PositionDeltaItem(
                    instrument_uid=str(r["instrument_uid"]),
                    qty_lots_delta=int(r["qty_lots_delta"]),
                    lot_size_at_trade=int(r["lot_size"]) if r["lot_size"] is not None else None,
                    trade_ts=to_utc(r["trade_ts"]),
                    entry_type=str(r["entry_type"]),
                )
                for r in conn.execute(
                    text(
                        "SELECT pl.instrument_uid, pl.qty_lots_delta, pl.trade_ts, pl.entry_type,"
                        " p.lot_size FROM position_ledger pl"
                        " LEFT JOIN LATERAL ("
                        "   SELECT ph.lot_size FROM instrument_params_history ph"
                        "   WHERE ph.instrument_uid = pl.instrument_uid"
                        "     AND ph.valid_from <= pl.trade_ts"
                        "     AND (ph.valid_to IS NULL OR pl.trade_ts < ph.valid_to)"
                        "     AND ph.available_ts <= pl.trade_ts"
                        "   ORDER BY ph.valid_from DESC, ph.available_ts DESC LIMIT 1"
                        " ) p ON TRUE WHERE pl.account_id = :acc"
                    ),
                    {"acc": account_id},
                ).mappings()
            ]

            ext_flows = [
                c for c in cash_items if c.entry_type in ("CASH_DEPOSIT", "CASH_WITHDRAWAL")
            ]
            first_flow_ts = ext_flows[0].effective_ts if ext_flows else None
            d_to = as_of.astimezone(MSK).date()
            if window_start is not None:
                d_from = window_start.astimezone(MSK).date()
            elif first_flow_ts is not None:
                d_from = first_flow_ts.astimezone(MSK).date()
            else:
                d_from = d_to
            d_from = max(d_from, d_to - timedelta(days=365))

            cal_dates = [
                r[0]
                for r in conn.execute(
                    text(
                        "SELECT DISTINCT trade_session_date FROM session_calendar"
                        " WHERE session_profile = 'main' AND is_trading_day = TRUE"
                        " AND available_ts <= :as_of"
                        " AND trade_session_date >= :d_from AND trade_session_date <= :d_to"
                        " ORDER BY trade_session_date ASC"
                    ),
                    {"as_of": as_of, "d_from": d_from, "d_to": d_to},
                ).fetchall()
            ]
            if cal_dates:
                valuation_basis = "MAIN_TRADING_DAYS_FROM_SESSION_CALENDAR_PIT"
                val_dates = list(dict.fromkeys([*list(cal_dates), d_to]))
            else:
                valuation_basis = "CALENDAR_DAYS_FALLBACK_NO_SESSION_CALENDAR_PIT"
                val_dates = [d_from + timedelta(days=i) for i in range((d_to - d_from).days + 1)]

            tca_sql = (
                "SELECT f.fill_id, f.instrument_uid, f.side, f.price, f.qty_lots,"
                " f.commission_rub, f.trade_ts, p.lot_size FROM fills f"
                " LEFT JOIN LATERAL ("
                "   SELECT ph.lot_size FROM instrument_params_history ph"
                "   WHERE ph.instrument_uid = f.instrument_uid"
                "     AND ph.valid_from <= f.trade_ts"
                "     AND (ph.valid_to IS NULL OR f.trade_ts < ph.valid_to)"
                "     AND ph.available_ts <= f.trade_ts"
                "   ORDER BY ph.valid_from DESC, ph.available_ts DESC LIMIT 1"
                " ) p ON TRUE WHERE f.account_id = :acc AND f.trade_ts <= :as_of"
            )
            tca_params: dict[str, Any] = {"acc": account_id, "as_of": as_of}
            if window_start is not None:
                tca_sql += " AND f.trade_ts >= :t_from"
                tca_params["t_from"] = window_start
            tca_sql += " ORDER BY f.trade_ts ASC, f.ingest_seq ASC LIMIT :lim"
            tca_params["lim"] = tca_fetch_limit
            tca_fill_rows = list(conn.execute(text(tca_sql), tca_params).mappings())

            mark_uids = sorted(
                {p.instrument_uid for p in position_items}
                | {str(r["instrument_uid"]) for r in tca_fill_rows}
            )
            mark_bars: list[PriceBarMarkItem] = []
            tca_daily_by_uid: dict[str, list[TcaPriorBar]] = {}
            tca_daily_ends: dict[str, list[datetime]] = {}
            if mark_uids:
                mark_bars = [
                    PriceBarMarkItem(
                        instrument_uid=str(r["instrument_uid"]),
                        end_ts=to_utc(r["end_ts"]),
                        available_ts=to_utc(r["available_ts"]),
                        close=_as_decimal(r["close"]),
                    )
                    for r in conn.execute(
                        text(
                            "SELECT instrument_uid, end_ts, available_ts, close FROM bars"
                            " WHERE instrument_uid IN :uids AND end_ts <= :as_of"
                            " AND available_ts <= :as_of AND close > 0"
                            " ORDER BY instrument_uid ASC, end_ts ASC, available_ts ASC"
                        ).bindparams(bindparam("uids", expanding=True)),
                        {"uids": mark_uids, "as_of": as_of},
                    ).mappings()
                ]
                for r in conn.execute(
                    text(
                        "SELECT b.instrument_uid, b.end_ts, b.available_ts, b.close,"
                        " (b.volume_lots::numeric * p.lot_size) AS volume_shares"
                        " FROM bars b LEFT JOIN LATERAL ("
                        "   SELECT ph.lot_size FROM instrument_params_history ph"
                        "   WHERE ph.instrument_uid = b.instrument_uid"
                        "     AND ph.valid_from <= b.end_ts"
                        "     AND (ph.valid_to IS NULL OR b.end_ts < ph.valid_to)"
                        "     AND ph.available_ts <= b.available_ts"
                        "   ORDER BY ph.valid_from DESC, ph.available_ts DESC LIMIT 1"
                        " ) p ON TRUE WHERE b.instrument_uid IN :uids"
                        " AND b.timeframe = '1d' AND b.end_ts <= :as_of"
                        " AND b.available_ts <= :as_of AND b.is_stale = FALSE"
                        " ORDER BY b.instrument_uid ASC, b.end_ts ASC, b.available_ts ASC"
                    ).bindparams(bindparam("uids", expanding=True)),
                    {"uids": mark_uids, "as_of": as_of},
                ).mappings():
                    if r["volume_shares"] is None:
                        continue
                    uid_s = str(r["instrument_uid"])
                    item = TcaPriorBar(
                        end_ts=to_utc(r["end_ts"]),
                        available_ts=to_utc(r["available_ts"]),
                        close=_as_decimal(r["close"]),
                        volume_shares=_as_decimal(r["volume_shares"]),
                    )
                    tca_daily_by_uid.setdefault(uid_s, []).append(item)
                    tca_daily_ends.setdefault(uid_s, []).append(item.end_ts)

            rusfar_obs = [
                RusfarObservation(
                    observation_date=r["observation_date"],
                    rate_percent=_as_decimal(r["value"]),
                    available_ts=to_utc(r["available_ts"]),
                    source=str(r["source"]),
                    unit=str(r["unit"]),
                )
                for r in conn.execute(
                    text(
                        "SELECT observation_date, value, available_ts, source, unit"
                        " FROM macro_observations WHERE series_code = 'RUSFAR'"
                        " AND available_ts <= :as_of ORDER BY available_ts ASC"
                    ),
                    {"as_of": as_of},
                ).mappings()
            ]

            mcftr_uid_row = conn.execute(
                text(
                    "SELECT instrument_uid FROM instruments WHERE ticker = 'MCFTR'"
                    " ORDER BY class_code ASC LIMIT 1"
                )
            ).first()
            mcftr_uid = str(mcftr_uid_row[0]) if mcftr_uid_row is not None else None
            mcftr_p0: Decimal | None = None
            mcftr_p1: Decimal | None = None
            bench_start_ts = window_start if window_start is not None else first_flow_ts
            if mcftr_uid is not None and bench_start_ts is not None:
                p0_raw = conn.execute(
                    text(
                        "SELECT close FROM bars WHERE instrument_uid = :u"
                        " AND end_ts <= :b0 AND available_ts <= :b0 AND close > 0"
                        " ORDER BY end_ts DESC, available_ts DESC LIMIT 1"
                    ),
                    {"u": mcftr_uid, "b0": bench_start_ts},
                ).scalar_one_or_none()
                p1_raw = conn.execute(
                    text(
                        "SELECT close FROM bars WHERE instrument_uid = :u"
                        " AND end_ts > :b0 AND end_ts <= :as_of AND available_ts <= :as_of"
                        " AND close > 0 ORDER BY end_ts DESC, available_ts DESC LIMIT 1"
                    ),
                    {"u": mcftr_uid, "b0": bench_start_ts, "as_of": as_of},
                ).scalar_one_or_none()
                mcftr_p0 = _as_decimal(p0_raw) if p0_raw is not None else None
                mcftr_p1 = _as_decimal(p1_raw) if p1_raw is not None else None

        open_trades = [t for t in trades if t.status == "OPEN"]
        closed_trades = [t for t in trades if t.status == "CLOSED"]
        cash_summary = summarize_cash_ledger(by_type_rows, settled_cash_rub=settled_cash)
        cash_total: Decimal = cash_summary["cash_ledger_total_rub"]

        missing_mark_instruments = [t.ticker for t in open_trades if t.mark_value_rub is None]
        stale_mark_count = sum(1 for t in open_trades if t.mark_is_stale is True)
        positions_market_value = (
            sum(
                (t.mark_value_rub for t in open_trades if t.mark_value_rub is not None),
                Decimal("0"),
            )
            if not missing_mark_instruments
            else None
        )
        positions_cost = sum((t.open_cost_principal_rub for t in open_trades), Decimal("0"))
        nav_rub = (
            cash_total + positions_market_value if positions_market_value is not None else None
        )
        unit_nav_info = compute_unit_nav_snapshot(
            nav_rub=nav_rub, external_flow_amounts=external_amounts
        )

        try:
            unit_series = build_unitized_nav_series(
                valuation_dates=val_dates,
                cash_items=cash_items,
                position_items=position_items,
                bars=mark_bars,
                as_of=as_of,
                initial_unit_price=Decimal("1"),
                risk_free_rate_annual=(
                    pa.risk_free_rate_annual if pa is not None else Decimal("0")
                ),
                min_span_days_for_maxdd=(
                    pa.min_nav_series_span_days_for_maxdd if pa is not None else 7
                ),
                min_returns_for_sharpe=(pa.sharpe_min_daily_returns if pa is not None else 20),
                max_points_returned=(pa.max_series_points_returned if pa is not None else 120),
            )
        except NavSeriesError as exc:
            raise RegistryDataError(exc.code, str(exc)) from exc

        if len(tca_fill_rows) >= tca_fetch_limit:
            tca_summary = TcaSummary(
                fills_total_in_window=tca_fetch_limit,
                fills_evaluated=0,
                tca_complete=False,
                tca_threshold_configured=pa is not None and pa.tca_threshold_configured,
                tca_max_mean_abs_deviation_bps=(
                    pa.tca_max_mean_abs_deviation_bps if pa is not None else None
                ),
                mean_observed_cost_bps=None,
                mean_modeled_cost_bps=None,
                mean_signed_deviation_bps=None,
                mean_abs_deviation_bps=None,
                tca_within_threshold=None,
                note="Окно TCA превышает синхронный лимит обработки — критерий fail-closed (не оценивается частично).",
            )
        else:
            bar_idx_by_uid: dict[str, _PitBarIndex] = {}
            tca_inputs: list[TcaFillInput] = []
            for r in tca_fill_rows:
                uid_s = str(r["instrument_uid"])
                if uid_s not in bar_idx_by_uid:
                    bar_idx_by_uid[uid_s] = _PitBarIndex(
                        [b for b in mark_bars if b.instrument_uid == uid_s]
                    )
                t_ts = to_utc(r["trade_ts"])
                arrival = bar_idx_by_uid[uid_s].close_at(t_ts)
                ends = tca_daily_ends.get(uid_s, [])
                items_d = tca_daily_by_uid.get(uid_s, [])
                right = bisect_right(ends, t_ts)
                prior_slice = items_d[max(0, right - 80) : right]
                tca_inputs.append(
                    TcaFillInput(
                        fill_id=_as_uuid(r["fill_id"]),
                        side=str(r["side"]),
                        price=_as_decimal(r["price"]),
                        qty_lots=int(r["qty_lots"]),
                        lot_size=int(r["lot_size"]) if r["lot_size"] is not None else None,
                        commission_rub=_as_decimal(r["commission_rub"]),
                        trade_ts=t_ts,
                        arrival_price=arrival,
                        prior_bars=prior_slice,
                    )
                )
            tca_summary = compute_tca(tca_inputs, config=pa)

        mcftr_bps = window_return_bps(mcftr_p0, mcftr_p1)
        initial_positive_flow = next((a for a in external_amounts if a > 0), None)
        benchmark_mcftr_rub = (
            (initial_positive_flow * mcftr_bps / Decimal("10000")).quantize(Decimal("0.01"))
            if mcftr_bps is not None and initial_positive_flow is not None
            else None
        )

        daily_cash_for_rusfar: list[tuple[date, Decimal]] = []
        if val_dates and cash_items:
            cash_sorted_for_days = cash_items
            for day_d in val_dates:
                day_start_local = datetime.combine(day_d, datetime.min.time(), tzinfo=MSK)
                cutoff_utc = day_start_local.astimezone(as_of.tzinfo)
                bal = sum(
                    (c.amount_rub for c in cash_sorted_for_days if c.effective_ts < cutoff_utc),
                    Decimal("0"),
                )
                daily_cash_for_rusfar.append((day_d, bal))
        rusfar_yield = rusfar_cash_yield(
            daily_cash_for_rusfar, rusfar_obs, haircut_bps=self.rusfar_haircut_bps
        )

        paper_criterion = compute_paper_criterion(
            now=as_of,
            trading_env=self.trading_env,
            window_started_at=window_start,
            main_trading_days_in_window=main_days_in_window,
            main_days_fact_unverified=main_days_unverified,
            closed_logical_trades_in_window=closed_in_window,
            closed_logical_trades_total_observed=len(closed_trades),
            unresolved_reconcile_incidents=unresolved_for_account,
            tca_threshold_configured=tca_summary.tca_threshold_configured,
            tca_within_threshold=tca_summary.tca_within_threshold,
        )

        series_dict = api_dict(unit_series.model_dump(mode="python"))
        series_dict.pop("points", None)

        return api_dict(
            {
                "as_of": as_of,
                "trading_env": self.trading_env,
                "live_trading_enabled": False,
                "account_id": account_id,
                "cash": cash_summary,
                "settlement_cutoff_date": as_of.date(),
                "active_reserved_rub": active_reserved,
                "positions": {
                    "open_positions_count": len(open_trades),
                    "closed_cycles_observed_count": len(closed_trades),
                    "positions_cost_principal_rub": positions_cost,
                    "positions_market_value_rub": positions_market_value,
                    "all_positions_marked": not missing_mark_instruments,
                    "missing_mark_instruments": missing_mark_instruments,
                    "stale_mark_positions_count": stale_mark_count,
                    "positions_unrealized_pnl_est_rub": (
                        sum(
                            (
                                t.unrealized_pnl_rub
                                for t in open_trades
                                if t.unrealized_pnl_rub is not None
                            ),
                            Decimal("0"),
                        )
                        if not missing_mark_instruments
                        else None
                    ),
                    "open_items": open_trades,
                },
                "nav": {
                    "nav_rub": nav_rub,
                    "nav_all_marked": not missing_mark_instruments,
                    "nav_complete": not missing_mark_instruments and stale_mark_count == 0,
                    "cash_ledger_total_rub": cash_total,
                    "positions_market_value_rub": positions_market_value,
                    "note": (
                        "NAV = сумма проводок cash_ledger + рыночная стоимость открытых позиций по последним PIT-маркам;"
                        " при отсутствии хотя бы одной марки nav_rub = null. maxDD/Sharpe считаются по полному ряду"
                        " дневного unitized NAV (внешние потоки юнитизируются в момент потока); при неполном ряде = null."
                    ),
                    **unit_nav_info,
                    "series_unit_nav": unit_series.final_unit_nav,
                    "unit_nav_series": series_dict,
                    "valuation_dates_basis": valuation_basis,
                    "maxdd_unit_nav": unit_series.maxdd_unit_nav,
                    "sharpe_unit_nav": unit_series.sharpe_unit_nav,
                    "benchmark_mcftr_return_rub": benchmark_mcftr_rub,
                    "benchmark_mcftr_return_bps": mcftr_bps,
                    "benchmark_mcftr_basis_note": (
                        "benchmark_mcftr_return_rub = первый положительный внешний взнос * mcftr_return_bps / 10000"
                        " (гипотетический результат капитала в MCFTR, не фактический PnL счёта)."
                        if mcftr_bps is not None
                        else "PIT бары MCFTR (инструмент с ticker='MCFTR') за окно не найдены — возвращается null."
                    ),
                    "cash_yield_rusfar_rub": rusfar_yield.yield_rub,
                    "cash_yield_rusfar_detail": rusfar_yield,
                    "tca": tca_summary,
                },
                "paper_criterion": paper_criterion,
            }
        )
