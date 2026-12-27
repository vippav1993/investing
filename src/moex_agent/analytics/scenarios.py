"""Agent decision journal (week 1): pure outcome evaluation and scorecard.

Isolation: read-only analytics; never imports execution/risk/oms/brokers/backtest/agents/api
and never imports research. Decisions live in ``audit_log`` with
``event_type='agent_scenario_decision'`` written only through the canonical hash-chain writer.
This module NEVER places orders and NEVER touches ``experiment_trials``.

Append-only / no retroactive rule rewriting:
- ``rules_version`` comes from ``decision['schema_version']`` (absent or 1 -> legacy v1 rules).
- v1 (immutable): BUY fills on ``low <= limit`` at ``min(limit, open)``; SELL (decline view)
  fills on ``high >= limit`` at ``max(limit, open)``; no TTL, no queue buffer.
- v2: limit TTL ``limit_ttl_bars`` (default ``min(3, horizon_bars)``), queue/penetration buffer
  ``queue_buffer_bps`` (default 2 b.p.) applied only when the bar opens beyond the limit
  (a gap through the limit still fills at the open), and ``cancel_before_entry_price``
  invalidation on bar close before any fill. Terminal non-fill statuses (``ENTRY_TTL_EXPIRED``,
  ``CANCELLED_INVALIDATED``, ``ENTRY_NOT_REACHED``) never dilute win-rate, and are paired with a
  counterfactual immediate market entry at the first window bar open (same stop/target distance
  in b.p.) for limit-order economics.

Small-sample protection (§5.6 / §10.2 / §12.6 of the analyst methodology):
- Raw win-rate is always accompanied by empirical-Bayes shrinkage toward the global win-rate
  with a fixed prior ``m0 = 20`` pseudo-observations and a Wilson 95% interval.
- Slices with ``n < 30`` are flagged ``small_sample`` and listed in the weekly report under
  «Не принимаем за сигнал». Cost x2 stress and breakeven win-rate are reported alongside.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import bindparam, text

from moex_agent.analytics.serialization import api_dict, to_utc

if TYPE_CHECKING:
    from moex_agent.analytics.service import PostgresAnalyticsService

SCENARIO_AUDIT_EVENT_TYPE = "agent_scenario_decision"
DEFAULT_ROUND_TRIP_COST_BPS = Decimal("10")
MAX_SCORECARD_DECISIONS = 1000
SHRINK_PRIOR_M0 = Decimal("20")
SMALL_SAMPLE_MIN_N = 30
WILSON_Z = Decimal("1.96")
FALSE_ALARM_DIVERGENCE_PP = Decimal("15")

_COMPLETED_STATUSES = frozenset({"COMPLETED_TARGET", "COMPLETED_STOP", "COMPLETED_HORIZON"})
_TERMINAL_NO_FILL_STATUSES = frozenset(
    {"ENTRY_NOT_REACHED", "ENTRY_TTL_EXPIRED", "CANCELLED_INVALIDATED"}
)

_ACTION_SHORT_RU: dict[str, str] = {
    "BUY": "ПОКУПКА",
    "SELL": "ПРОДАЖА (прогноз снижения)",
    "WATCH": "ВОЗДЕРЖАТЬСЯ (наблюдение)",
}

_STATUS_RU: dict[str, str] = {
    "COMPLETED_TARGET": "Закрыто по цели",
    "COMPLETED_STOP": "Закрыто по защитному стопу",
    "COMPLETED_HORIZON": "Закрыто по истечении горизонта баров",
    "ENTRY_NOT_REACHED": "Цена не дошла до лимита входа — сделки не было",
    "ENTRY_TTL_EXPIRED": "Лимит снят по TTL (устаревшая лимитка, входа не было)",
    "CANCELLED_INVALIDATED": "Лимит снят до входа: тезис сломан закрытием бара",
    "PENDING_ENTRY": "Ожидание лимита входа (TTL ещё не исчерпан)",
    "PENDING_HORIZON": "Позиция в сценарии ещё открыта (горизонт баров не набран)",
    "INSUFFICIENT_BARS": "Недостаточно доступных баров для оценки окна (пауза торгов/данных)",
    "WATCH_COMPLETED": "Период наблюдения завершён (без сделки)",
    "WATCH_OBSERVING": "Идёт период наблюдения (без сделки)",
}

RULES_V1_RU = (
    "Правила v1 (зафиксированы в момент записи, задним числом НЕ меняются): вход BUY по касанию "
    "low <= лимита (SELL — high >= лимита), без срока жизни лимитки (TTL) и без буфера пробоя."
)
RULES_V2_RU = (
    "Правила v2: срок жизни лимитки limit_ttl_bars баров (после TTL лимитка снимается как устаревшая); "
    "буфер пробоя queue_buffer_bps против филла «на последней копейке очереди» (при гэпе открытия через "
    "лимит вход всё равно исполняется по цене открытия); снятие лимитки до входа при закрытии бара за "
    "уровнем отмены cancel_before_entry_price, если на этом баре лимит ещё не был исполнен."
)

RULES_RU: list[str] = [
    "Журнал решений — аналитический трек недели 1: записи фиксируются в неизменяемом hash-chain audit_log с серверным временем БД; ордера не выставляются (live_trading_enabled=false, L2 подтверждает человек). Append-only: прошлые решения не переписываются и не удаляются.",
    "Версия правил оценки хранится внутри самой записи (schema_version): решения v1 навсегда оцениваются по правилам v1 (без TTL и буфера), новые решения — по правилам v2. Ретроактивной смены правил нет.",
    RULES_V1_RU,
    RULES_V2_RU,
    "Опорная цена (ref_price), ATR(14), RSI(14), SMA(20/50), лотность и объёмы рассчитываются сервером из уже доступных в БД дневных баров ISS на момент записи — их нельзя подставить вручную.",
    "В окно попадают только полные дневные бары, которые начались не раньше момента записи решения и уже имеют available_ts <= текущего серверного времени (без заглядывания в незакрытый бар).",
    "Стоп и цель проверяются со СЛЕДУЮЩЕГО бара после бара входа по лимиту (внутри бара входа порядок хода цены неизвестен). Если стоп и цель задеты одним баром — консервативно засчитывается стоп.",
    "При гэпе через стоп цена выхода берётся по открытию бара (худшее для позиции), а не по идеальному стопу. Источник котировок для оценки — дневные OHLC ISS, не тиковый стакан.",
    "net_bps = gross_bps минус модельные круговые издержки (по умолчанию 10 б.п. на круг при тарифе ~5 б.п.). Для WATCH, отменённых до входа и не вошедших лимиток win-rate НЕ считается; при нуле завершённых сделок win-rate равен «—», а не 0%.",
    "R-множитель = результат нетто в цене на 1 акцию / стартовый риск на 1 акцию (|фактическая цена входа − уровень стопа|). +1,5R — прибыль в 1,5 раза больше риска до стопа; значения хуже -1R отражают издержки и проскальзывание гэпа через стоп.",
    "Защита от малой выборки: сырой win-rate сопровождается стянутой к общему среднему оценкой (эмпирический Байес, фиксированный приор m0=20 псевдо-наблюдений, не подобранный по результатам) и 95% интервалом Уилсона. Срезы с n<30 помечаются small_sample и выносятся в недельном отчёте в «Не принимаем за сигнал».",
    "Стресс-тест издержек ×2 и точка безубыточности: win_rate_cost2x_pct считает победы при удвоенных круговых издержках, breakeven_win_rate_pct показывает минимальный win-rate, при котором средний выигрыш покрывает средний убыток.",
    "Экономика лимитного входа сравнивает на одних и тех же терминальных идеях стратегию лимитной заявки с немедленным входом по рынку на открытии первого бара окна (тот же риск и R:R в б.п.): сколько прибыльных ходов упущено из-за неисполнения лимитки и сколько убыточных ходов сбережено.",
]


def _dec(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _opt_dec(value: Any) -> Decimal | None:
    if value is None:
        return None
    return _dec(value)


def _q2(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"))


def _fmt_md(value: Any, places: str = "0.01", suffix: str = "") -> str:
    if value is None:
        return "н/д"
    try:
        d = _dec(value).quantize(Decimal(places))
    except (ValueError, ArithmeticError):
        return str(value)
    return format(d, "f") + suffix


def _fmt_md_signed(value: Any, places: str = "0.01", suffix: str = "") -> str:
    if value is None:
        return "н/д"
    try:
        d = _dec(value).quantize(Decimal(places))
    except (ValueError, ArithmeticError):
        return str(value)
    sign = "+" if d > 0 else ""
    return f"{sign}{format(d, 'f')}{suffix}"


def _parse_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return to_utc(value)
    return to_utc(datetime.fromisoformat(str(value).replace("Z", "+00:00")))


def _r_from_net_bps(
    net_bps: Decimal, entry_fill: Decimal, stop_price: Decimal | None
) -> Decimal | None:
    if stop_price is None or entry_fill <= 0:
        return None
    risk_per_unit = abs(entry_fill - stop_price)
    if risk_per_unit <= 0:
        return None
    r_value = (net_bps / Decimal("10000") * entry_fill) / risk_per_unit
    return r_value.quantize(Decimal("0.01"))


def _mean(values: Sequence[Decimal]) -> Decimal | None:
    if not values:
        return None
    return sum(values, Decimal("0")) / Decimal(len(values))


def _median(values: Sequence[Decimal]) -> Decimal | None:
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    mid = n // 2
    return s[mid] if n % 2 == 1 else (s[mid - 1] + s[mid]) / Decimal("2")


def _wilson_95_pct(wins: int, n: int) -> tuple[Decimal | None, Decimal | None]:
    if n <= 0:
        return None, None
    dn = Decimal(n)
    phat = Decimal(wins) / dn
    z2 = WILSON_Z * WILSON_Z
    denom = Decimal("1") + z2 / dn
    center = (phat + z2 / (Decimal("2") * dn)) / denom
    inner = phat * (Decimal("1") - phat) / dn + z2 / (Decimal("4") * dn * dn)
    half = WILSON_Z * inner.sqrt() / denom
    low = max(Decimal("0"), center - half) * Decimal("100")
    high = min(Decimal("1"), center + half) * Decimal("100")
    return _q2(low), _q2(high)


def _normalize_bars(
    bars: Sequence[Mapping[str, Any]],
    *,
    recorded_at: datetime,
    now: datetime,
) -> list[dict[str, Any]]:
    by_start: dict[datetime, tuple[tuple[int, str, str], dict[str, Any]]] = {}
    for b in bars:
        if bool(b.get("is_stale", False)):
            continue
        st = _parse_dt(b["start_ts"])
        en = _parse_dt(b["end_ts"])
        av = _parse_dt(b["available_ts"]) if b.get("available_ts") is not None else en
        if st < recorded_at or en <= st:
            continue
        if en > now or av > now:
            continue
        src = str(b.get("source") or "")
        rank = (0 if src == "ISS" else 1, str(av), str(b.get("close")))
        item = {
            "start_ts": st,
            "end_ts": en,
            "available_ts": av,
            "open": _dec(b["open"]),
            "high": _dec(b["high"]),
            "low": _dec(b["low"]),
            "close": _dec(b["close"]),
            "source": src,
        }
        prev = by_start.get(st)
        if prev is None or rank < prev[0]:
            by_start[st] = (rank, item)
    ordered = [by_start[k][1] for k in sorted(by_start)]
    return ordered


def _mfe_mae_bps(
    path: Sequence[Mapping[str, Any]],
    *,
    entry_price: Decimal,
    is_buy: bool,
) -> tuple[Decimal | None, Decimal | None]:
    if not path or entry_price <= 0:
        return None, None
    k = Decimal("10000")
    if is_buy:
        mfe = max((b["high"] - entry_price) / entry_price * k for b in path)
        mae = min((b["low"] - entry_price) / entry_price * k for b in path)
    else:
        mfe = max((entry_price - b["low"]) / entry_price * k for b in path)
        mae = min((entry_price - b["high"]) / entry_price * k for b in path)
    return _q2(mfe), _q2(mae)


def _simulate_immediate_entry(
    *,
    is_buy: bool,
    window_avail: Sequence[Mapping[str, Any]],
    horizon_bars: int,
    window_complete: bool,
    insufficient: bool,
    limit_price: Decimal,
    stop_price: Decimal | None,
    target_price: Decimal | None,
    cost_bps: Decimal,
) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "counterfactual_now_entry_status": "PENDING",
        "counterfactual_now_entry_fill_price": None,
        "counterfactual_now_entry_stop_price": None,
        "counterfactual_now_entry_target_price": None,
        "counterfactual_now_entry_net_bps": None,
        "counterfactual_now_entry_r": None,
        "counterfactual_now_entry_mtm_net_bps": None,
        "counterfactual_now_entry_note_ru": (
            "Немедленный рыночный вход ещё не имеет терминального исхода (окно баров не закрыто)."
        ),
    }
    if not window_avail or limit_price <= 0:
        return empty

    sd_bps = (
        abs(limit_price - stop_price) / limit_price * Decimal("10000")
        if stop_price is not None
        else None
    )
    td_bps = (
        abs(target_price - limit_price) / limit_price * Decimal("10000")
        if target_price is not None
        else None
    )
    entry = window_avail[0]["open"]
    if entry <= 0:
        return empty

    cf_stop: Decimal | None = None
    cf_target: Decimal | None = None
    if sd_bps is not None:
        cf_stop = (
            entry * (Decimal("1") - sd_bps / Decimal("10000"))
            if is_buy
            else entry * (Decimal("1") + sd_bps / Decimal("10000"))
        )
    if td_bps is not None:
        cf_target = (
            entry * (Decimal("1") + td_bps / Decimal("10000"))
            if is_buy
            else entry * (Decimal("1") - td_bps / Decimal("10000"))
        )

    base = dict(empty)
    base["counterfactual_now_entry_fill_price"] = entry
    base["counterfactual_now_entry_stop_price"] = cf_stop
    base["counterfactual_now_entry_target_price"] = cf_target

    exit_price: Decimal | None = None
    exit_status: str | None = None
    for j, bar in enumerate(window_avail):
        hit_stop = (
            (bar["low"] <= cf_stop if is_buy else bar["high"] >= cf_stop)
            if cf_stop is not None
            else False
        )
        hit_target = (
            (bar["high"] >= cf_target if is_buy else bar["low"] <= cf_target)
            if cf_target is not None
            else False
        )
        if hit_stop and hit_target:
            hit_target = False
        if hit_stop and cf_stop is not None:
            if is_buy:
                exit_price = min(cf_stop, bar["open"]) if bar["open"] <= cf_stop else cf_stop
            else:
                exit_price = max(cf_stop, bar["open"]) if bar["open"] >= cf_stop else cf_stop
            exit_status = "COMPLETED_STOP"
            break
        if hit_target and cf_target is not None:
            exit_price = cf_target
            exit_status = "COMPLETED_TARGET"
            break
        if j == horizon_bars - 1:
            break

    if exit_price is None and window_complete and window_avail:
        exit_price = window_avail[-1]["close"]
        exit_status = "COMPLETED_HORIZON"

    last_close = window_avail[-1]["close"]
    mtm_gross = (
        (last_close - entry) / entry * Decimal("10000")
        if is_buy
        else (entry - last_close) / entry * Decimal("10000")
    )
    base["counterfactual_now_entry_mtm_net_bps"] = _q2(mtm_gross - cost_bps)

    if exit_price is not None and exit_status is not None:
        gross = (
            (exit_price - entry) / entry * Decimal("10000")
            if is_buy
            else (entry - exit_price) / entry * Decimal("10000")
        )
        net = gross - cost_bps
        base["counterfactual_now_entry_status"] = exit_status
        base["counterfactual_now_entry_net_bps"] = _q2(net)
        base["counterfactual_now_entry_r"] = _r_from_net_bps(net, entry, cf_stop)
        base["counterfactual_now_entry_note_ru"] = (
            f"Контрфактический немедленный вход по открытию первого бара окна ({_fmt_md(entry)} ₽) "
            f"завершён ({_STATUS_RU[exit_status].lower()}): нетто {_fmt_md_signed(_q2(net), '0.01', ' б.п.')}, "
            f"R = {_fmt_md_signed(base['counterfactual_now_entry_r'], '0.01', ' R')}."
        )
    elif insufficient:
        base["counterfactual_now_entry_status"] = "INSUFFICIENT_BARS"
        base["counterfactual_now_entry_note_ru"] = (
            "Контрфактический немедленный вход не удалось завершить из-за нехватки баров окна "
            "(пауза торгов / пропуск данных) — из парного сравнения исключён."
        )
    else:
        base["counterfactual_now_entry_note_ru"] = (
            f"Немедленный вход на открытии первого бара ({_fmt_md(entry)} ₽) пока не закрыт: "
            f"переоценка сейчас {_fmt_md_signed(base['counterfactual_now_entry_mtm_net_bps'], '0.01', ' б.п.')}. "
            "В терминальное сравнение лимит vs рынок попадёт только после окончательного исхода."
        )
    return base


def _build_ta_overview(
    decision: Mapping[str, Any],
    action: str,
    ref_price: Decimal,
    limit_price: Decimal,
    stop_price: Decimal | None,
    target_price: Decimal | None,
) -> dict[str, Any]:
    raw_m = decision.get("metrics")
    m: Mapping[str, Any] = raw_m if isinstance(raw_m, Mapping) else {}
    sma20 = _opt_dec(m.get("sma20"))
    sma50 = _opt_dec(m.get("sma50"))
    rsi14 = _opt_dec(m.get("rsi14"))
    atr14 = _opt_dec(m.get("atr14"))
    atr_bps = _opt_dec(m.get("atr14_bps"))
    vr = _opt_dec(m.get("volume_ratio_20d"))
    chg1_bps = _opt_dec(m.get("change_1d_bps"))
    chg5_bps = _opt_dec(m.get("change_5d_bps"))
    chg20_bps = _opt_dec(m.get("change_20d_bps"))
    mcftr5_bps = _opt_dec(m.get("mcftr_change_5d_bps"))

    planned_rr_calc: Decimal | None = None
    if stop_price is not None and target_price is not None and limit_price > 0:
        risk_per_share = abs(limit_price - stop_price)
        if risk_per_share > 0:
            planned_rr_calc = (abs(target_price - limit_price) / risk_per_share).quantize(
                Decimal("0.01")
            )

    stop_atr_mult_calc: Decimal | None = None
    if stop_price is not None and atr14 is not None and atr14 > 0:
        stop_atr_mult_calc = (abs(limit_price - stop_price) / atr14).quantize(Decimal("0.01"))

    offset_pct_calc: Decimal | None = None
    if ref_price > 0:
        offset_pct_calc = (abs(limit_price - ref_price) / ref_price * Decimal("100")).quantize(
            Decimal("0.01")
        )

    bullets: list[str] = []

    t_parts: list[str] = []
    if sma20 is not None and sma20 > 0:
        d20 = ((ref_price / sma20) - Decimal("1")) * Decimal("100")
        t_parts.append(
            f"опорная цена {_fmt_md(ref_price)} ₽ против SMA20 {_fmt_md(sma20)} ₽ "
            f"({_fmt_md_signed(d20, '0.01', '%')})"
        )
    if sma50 is not None and sma50 > 0:
        d50 = ((ref_price / sma50) - Decimal("1")) * Decimal("100")
        t_parts.append(
            f"относительно SMA50 {_fmt_md(sma50)} ₽ ({_fmt_md_signed(d50, '0.01', '%')})"
        )
    if t_parts:
        pos_note = ""
        if sma20 is not None and sma50 is not None:
            order_txt = (
                "SMA20 выше SMA50 (бычье выстраивание средних)"
                if sma20 >= sma50
                else "SMA20 ниже SMA50 (медвежье выстраивание средних)"
            )
            if ref_price > sma20 and (sma20 >= sma50 if sma50 is not None else True):
                pos_note = " — цена выше краткосрочной средней, поддержка тренда есть"
            elif ref_price > sma20 and sma20 < sma50:
                pos_note = " — цена выше SMA20, но под давлением более длинной SMA50 (это пока отскок, а не подтверждённый разворот вверх)"
            elif ref_price < sma20 and sma50 is not None and sma20 < sma50:
                pos_note = " — цена ниже обеих средних: преобладает нисходящий тренд"
            else:
                pos_note = " — средние вперемешку, режим переходный/флэтовый"
            t_parts.append(order_txt + pos_note)
        bullets.append("Тренд и средние: " + "; ".join(t_parts) + ".")
    else:
        bullets.append(
            "Тренд и средние: в сохранённых метриках этой записи нет SMA20/SMA50 — средние задним числом не подставляются."
        )

    if rsi14 is not None:
        rsi_zone = (
            "перекупленность (>70): высокий риск фиксации и возврата к средней"
            if rsi14 > Decimal("70")
            else "тёплая зона сильного импульса (60–70), но близко к перегреву"
            if rsi14 >= Decimal("60")
            else "нейтральный импульс без перекупленности (40–60)"
            if rsi14 >= Decimal("40")
            else "слабая зона (30–40): продавцы сильнее, близко к перепроданности"
            if rsi14 >= Decimal("30")
            else "перепроданность (<30): возможен технический отскок, но против тренда он рискован"
        )
        bullets.append(f"Импульс по RSI(14): значение {_fmt_md(rsi14, '0.01')} — {rsi_zone}.")
    else:
        bullets.append("Импульс по RSI(14): в метриках этой записи RSI не сохранён.")

    if vr is not None:
        vol_verdict = (
            "сильный всплеск активности — ход цены подтверждён капиталом"
            if vr >= Decimal("1.5")
            else "объём выше средней нормы — движение получает поддержку"
            if vr >= Decimal("1.15")
            else "объём в пределах обычной нормы — драйвера всплеска нет"
            if vr >= Decimal("0.8")
            else "слабый объём — движение слабо подтверждено ликвидностью, выше риск ложного пробоя"
        )
        vol_lots_txt = ""
        v_last = _opt_dec(m.get("volume_lots_last"))
        v_avg = _opt_dec(m.get("volume_avg20_lots"))
        if v_last is not None and v_avg is not None:
            vol_lots_txt = f" (последняя сессия ~{_fmt_d_compact(v_last)} лотов против средних {_fmt_d_compact(v_avg)} за 20 дней)"
        chg1_txt = (
            f", изменение дня {_fmt_md_signed(chg1_bps, '0.1', ' б.п.')}"
            if chg1_bps is not None
            else ""
        )
        bullets.append(
            f"Объёмы: отношение к среднему 20 дней {_fmt_md(vr, '0.00')}×{vol_lots_txt}{chg1_txt} — {vol_verdict}."
        )
    else:
        bullets.append("Объёмы: отношение объёма к среднему 20 дней не сохранено в этой записи.")

    if atr_bps is not None or atr14 is not None:
        atr_pct_txt = (
            f"{_fmt_md(atr_bps / Decimal('100'), '0.01')}% от цены за день"
            if atr_bps is not None
            else "н/д"
        )
        atr_abs_txt = f"{_fmt_md(atr14, '0.01')} ₽" if atr14 is not None else "н/д"
        st_txt = ""
        if stop_atr_mult_calc is not None:
            st_txt = f"; защитный стоп вынесен на {_fmt_md(stop_atr_mult_calc)}× дневного ATR"
            if stop_atr_mult_calc < Decimal("0.8"):
                st_txt += " (близко к шуму — есть риск выноса случайным колебанием)"
            elif stop_atr_mult_calc >= Decimal("1.5"):
                st_txt += " (стоп за пределами обычного дневного шума)"
        bullets.append(
            f"Волатильность (шум): ATR(14) = {atr_abs_txt} (~{atr_pct_txt}) — это средний дневной диапазон, "
            f"который цена проходит просто от рыночного шума{st_txt}."
        )

    dyn_parts: list[str] = []
    if chg5_bps is not None:
        dyn_parts.append(f"за 5 баров {_fmt_md_signed(chg5_bps / Decimal('100'), '0.01', '%')}")
    if chg20_bps is not None:
        dyn_parts.append(f"за 20 баров {_fmt_md_signed(chg20_bps / Decimal('100'), '0.01', '%')}")
    if mcftr5_bps is not None and chg5_bps is not None:
        rs_pp = (chg5_bps - mcftr5_bps) / Decimal("100")
        rs_verdict = (
            "сильнее рынка"
            if rs_pp > 0
            else ("слабее рынка" if rs_pp < 0 else "идёт вровень с рынком")
        )
        dyn_parts.append(
            f"индекс MCFTR за 5 баров {_fmt_md_signed(mcftr5_bps / Decimal('100'), '0.01', '%')} → относительная сила "
            f"{_fmt_md_signed(rs_pp, '0.01', ' п.п.')} ({rs_verdict})"
        )
    if dyn_parts:
        bullets.append("Динамика и сравнение с рынком: " + "; ".join(dyn_parts) + ".")
    else:
        bullets.append("Динамика за 5/20 баров в метриках этой записи не сохранена.")

    if action in ("BUY", "SELL"):
        side_word = "ниже опоры" if action == "BUY" else "выше опоры (на отскок вверх)"
        lim_txt = (
            f"лимит входа на {_fmt_md(offset_pct_calc, '0.01')}% {side_word}"
            if offset_pct_calc is not None
            else "лимит на уровне опоры"
        )
        sd_pct = (
            (abs(limit_price - stop_price) / limit_price * Decimal("100"))
            if (stop_price is not None and limit_price > 0)
            else None
        )
        td_pct = (
            (abs(target_price - limit_price) / limit_price * Decimal("100"))
            if (target_price is not None and limit_price > 0)
            else None
        )
        rr_txt = "—"
        if planned_rr_calc is not None:
            rr_verdict = (
                "выгодная геометрия (≥2)"
                if planned_rr_calc >= Decimal("2")
                else "хорошая геометрия (1,5–2)"
                if planned_rr_calc >= Decimal("1.5")
                else "умеренная (1,2–1,5) — цель заметно сближается со стопом"
                if planned_rr_calc >= Decimal("1.2")
                else "слабая (<1,2) — потенциал цели слабо перекрывает риск"
            )
            rr_txt = f"{_fmt_md(planned_rr_calc)} ({rr_verdict})"
        sd_txt = f"стоп {_fmt_md(sd_pct)}% от лимита" if sd_pct is not None else "стоп не задан"
        td_txt = f"цель {_fmt_md(td_pct)}% от лимита" if td_pct is not None else "цель не задана"
        rt_cost = _opt_dec(decision.get("round_trip_cost_bps")) or DEFAULT_ROUND_TRIP_COST_BPS
        bullets.append(
            f"Геометрия плана: {lim_txt}; {sd_txt}, {td_txt}; плановый R:R = {rr_txt}. "
            f"Модельные издержки на круг ~{_fmt_md(rt_cost, '0.1')} б.п. вычитаются из результата."
        )
    else:
        bullets.append(
            "Условие воздержания (WATCH): стоп и цель сделки не ставятся — оценивается фактическое движение цены от опоры "
            "и то, уберегло ли воздержание от снижения или упустило рост (см. плашку «Цена от опоры» по мере закрытия баров)."
        )

    er10 = _opt_dec(m.get("er_10"))
    if er10 is not None:
        er_verdict = (
            "направленный трендовый ход без сильной пилы (ER ≥ 0,45)"
            if er10 >= Decimal("0.45")
            else "ход умеренно направленный"
            if er10 >= Decimal("0.25")
            else "шумовая пила / флэт (ER < 0,25) — трендовые входы чаще выбивает"
        )
        bullets.append(f"Качество хода (Kaufman ER-10): {_fmt_md(er10, '0.00')} — {er_verdict}.")

    clv = _opt_dec(m.get("close_location_in_bar_pct"))
    if clv is not None:
        clv_txt = (
            "покупатели удержали цену близко к максимуму дня (сильный спрос на закрытии)"
            if clv >= Decimal("70")
            else "продавцы прижали закрытие к минимуму дня (давление предложения в конце сессии)"
            if clv <= Decimal("30")
            else "закрытие в середине дневного диапазона — баланс сил к концу дня не решён"
        )
        bullets.append(
            f"Характер последней свечи: закрытие на {_fmt_md(clv, '0.1')}% диапазона от минимума к максимуму — {clv_txt}."
        )

    return {
        "bullets_ru": bullets,
        "planned_rr_calc": planned_rr_calc,
        "stop_atr_mult_calc": stop_atr_mult_calc,
        "entry_offset_pct_calc": offset_pct_calc,
        "note_ru": (
            "Выводы рассчитаны при чтении журнала из зафиксированных при записи уровней и PIT-метрик. Само решение в audit_log "
            "не переписывается, правила оценки исходов v1/v2 не меняются. Это интерпретация показателей теханализа, а не вероятность исхода."
        ),
    }


def _fmt_d_compact(value: Decimal) -> str:
    return f"{int(value.to_integral_value()):,}".replace(",", " ")


def evaluate_decision(
    decision: Mapping[str, Any],
    bars: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
    round_trip_cost_bps: Decimal = DEFAULT_ROUND_TRIP_COST_BPS,
) -> dict[str, Any]:
    now_utc = to_utc(now)
    recorded_at = _parse_dt(decision["recorded_at_utc"])
    horizon_bars = int(decision["horizon_bars"])
    if horizon_bars < 1:
        raise ValueError("horizon_bars must be >= 1")
    action = str(decision["action_code"])
    if action not in ("BUY", "SELL", "WATCH"):
        raise ValueError(f"unsupported action_code {action}")

    rules_version = int(decision.get("schema_version") or 1)
    ref_price = _dec(decision["ref_price"])
    limit_price = _dec(decision["entry_limit_price"])
    stop_price = _opt_dec(decision.get("invalidation_price"))
    target_price = _opt_dec(decision.get("target_price"))
    is_buy = action == "BUY"

    cost_bps = _dec(decision.get("round_trip_cost_bps", round_trip_cost_bps))
    all_avail = _normalize_bars(bars, recorded_at=recorded_at, now=now_utc)
    window_avail = all_avail[:horizon_bars]
    window_complete = len(window_avail) >= horizon_bars
    stall_deadline = recorded_at + timedelta(days=horizon_bars * 3 + 10)
    insufficient = (not window_complete) and now_utc > stall_deadline

    ttl_raw = decision.get("limit_ttl_bars")
    limit_ttl_bars = max(1, int(ttl_raw)) if ttl_raw is not None else max(1, min(3, horizon_bars))
    qbuf_raw = decision.get("queue_buffer_bps")
    queue_buffer_bps = _dec("2" if qbuf_raw is None else qbuf_raw)
    cancel_price = (
        _opt_dec(decision.get("cancel_before_entry_price"))
        if decision.get("cancel_before_entry_price") is not None
        else stop_price
    )

    cf = _simulate_immediate_entry(
        is_buy=is_buy,
        window_avail=window_avail,
        horizon_bars=horizon_bars,
        window_complete=window_complete,
        insufficient=insufficient,
        limit_price=limit_price,
        stop_price=stop_price,
        target_price=target_price,
        cost_bps=cost_bps,
    )

    base: dict[str, Any] = {
        "decision_id": str(decision.get("decision_id") or ""),
        "schema_version": rules_version,
        "rules_version": rules_version,
        "rules_version_ru": RULES_V2_RU if rules_version >= 2 else RULES_V1_RU,
        "author_kind": str(decision.get("author_kind") or "KIMI_ANALYST"),
        "ticker": str(decision.get("ticker") or ""),
        "class_code": str(decision.get("class_code") or ""),
        "instrument_uid": str(decision.get("instrument_uid") or ""),
        "action_code": action,
        "action_short_ru": _ACTION_SHORT_RU[action],
        "horizon_bars": horizon_bars,
        "recorded_at_utc": recorded_at,
        "ref_price": ref_price,
        "entry_limit_price": limit_price,
        "entry_zone_low": _opt_dec(decision.get("entry_zone_low")),
        "entry_zone_high": _opt_dec(decision.get("entry_zone_high")),
        "invalidation_price": stop_price,
        "target_price": target_price,
        "round_trip_cost_bps": cost_bps,
        "stop_rule_ru": str(decision.get("stop_rule_ru") or ""),
        "target_rule_ru": str(decision.get("target_rule_ru") or ""),
        "client_request_id": decision.get("client_request_id"),
        "thesis_ru": str(decision.get("thesis_ru") or ""),
        "for_reasons": [str(x) for x in (decision.get("for_reasons") or [])],
        "against_reasons": [str(x) for x in (decision.get("against_reasons") or [])],
        "noise_notes": [str(x) for x in (decision.get("noise_notes") or [])],
        "tags": [str(x) for x in (decision.get("tags") or [])],
        "metrics": dict(decision.get("metrics") or {}),
        "bars_observed_in_window": len(window_avail),
        "window_complete": window_complete,
        "last_window_bar_end_ts": window_avail[-1]["end_ts"] if window_avail else None,
        "entry_reached": False,
        "entry_fill_price": None,
        "exit_price": None,
        "exit_reason": None,
        "exit_bar_end_ts": None,
        "gross_bps": None,
        "net_bps": None,
        "mfe_bps": None,
        "mae_bps": None,
        "mark_price": None,
        "mark_to_market_net_bps": None,
        "r_multiple": None,
        "mark_to_market_r": None,
        "both_touched_same_bar": False,
        "is_win": None,
        "counts_in_win_rate": False,
        "price_move_from_ref_bps": None,
        "ta_overview": _build_ta_overview(
            decision, action, ref_price, limit_price, stop_price, target_price
        ),
        "setup_kind": str(decision.get("setup_kind") or "LEGACY_V1"),
        "limit_ttl_bars": limit_ttl_bars if rules_version >= 2 else None,
        "queue_buffer_bps": queue_buffer_bps if rules_version >= 2 else None,
        "cancel_before_entry_price": cancel_price if rules_version >= 2 else None,
        "invalidation_rule_ru": (
            str(decision["invalidation_rule_ru"])
            if decision.get("invalidation_rule_ru") is not None
            else None
        ),
        "planned_rr": _opt_dec(decision.get("planned_rr")),
        "stop_atr_mult": _opt_dec(decision.get("stop_atr_mult")),
        "process_violation": bool(decision.get("process_violation", False)),
        "process_violation_codes": [
            str(c) for c in (decision.get("process_violation_codes") or [])
        ],
        "process_violation_ru": [str(x) for x in (decision.get("process_violation_ru") or [])],
        "reference_position_sizing": dict(decision.get("reference_position_sizing") or {}),
        "risk_flags": [str(x) for x in (decision.get("risk_flags") or [])],
        "risk_flags_ru": [str(x) for x in (decision.get("risk_flags_ru") or [])],
        "context_layers": (
            dict(decision["context_layers"])
            if isinstance(decision.get("context_layers"), Mapping)
            else None
        ),
        "regime_bucket": str(decision.get("regime_bucket") or "REGIME_UNKNOWN_V1"),
        **cf,
    }

    if window_avail and ref_price > 0:
        last_close = window_avail[-1]["close"]
        base["price_move_from_ref_bps"] = _q2(
            (last_close - ref_price) / ref_price * Decimal("10000")
        )

    if action == "WATCH":
        status = (
            "WATCH_COMPLETED"
            if window_complete
            else ("INSUFFICIENT_BARS" if insufficient else "WATCH_OBSERVING")
        )
        base["status"] = status
        base["status_label_ru"] = _STATUS_RU[status]
        base["mark_price"] = window_avail[-1]["close"] if window_avail else None
        base["outcome_note_ru"] = (
            "Сделка не открывалась (решение воздержаться). Показано фактическое изменение цены "
            "инструмента от опорной цены решения — отрицательное значение означает, что воздержание "
            "избежало снижения на величину модуля изменения; положительное — упущенный рост. "
            "В win-rate торговых сделок не учитывается."
        )
        return base

    entry_idx: int | None = None
    entry_fill: Decimal | None = None
    invalidated_cancel = False

    if rules_version < 2:
        for idx, bar in enumerate(window_avail):
            if is_buy and bar["low"] <= limit_price:
                entry_idx = idx
                entry_fill = min(limit_price, bar["open"])
                break
            if not is_buy and bar["high"] >= limit_price:
                entry_idx = idx
                entry_fill = max(limit_price, bar["open"])
                break
    else:
        qbuf_frac = queue_buffer_bps / Decimal("10000")
        buy_trigger = limit_price - limit_price * qbuf_frac
        sell_trigger = limit_price + limit_price * qbuf_frac
        for idx, bar in enumerate(window_avail):
            if idx >= limit_ttl_bars:
                break
            if is_buy:
                filled = bar["open"] <= limit_price or bar["low"] <= buy_trigger
                fill_px = min(limit_price, bar["open"])
                invalidated = cancel_price is not None and bar["close"] < cancel_price
            else:
                filled = bar["open"] >= limit_price or bar["high"] >= sell_trigger
                fill_px = max(limit_price, bar["open"])
                invalidated = cancel_price is not None and bar["close"] > cancel_price
            if filled:
                entry_idx = idx
                entry_fill = fill_px
                break
            if invalidated:
                invalidated_cancel = True
                break

    if entry_idx is None or entry_fill is None:
        mark_px = window_avail[-1]["close"] if window_avail else None
        base["mark_price"] = mark_px
        if rules_version >= 2 and invalidated_cancel:
            status = "CANCELLED_INVALIDATED"
            base["outcome_note_ru"] = (
                f"Лимитная заявка снята ДО входа: дневное закрытие бара прошло за уровень отмены тезиса "
                f"{_fmt_md(cancel_price) if cancel_price is not None else '—'} ₽ без исполнения лимита. "
                "Сделки не было, убыток не понесён, в win-rate не учитывается. Проверьте, какая цена была "
                "дальше — это учитывается в справочном сравнении с немедленным входом."
            )
        elif rules_version >= 2 and len(window_avail) >= limit_ttl_bars:
            status = "ENTRY_TTL_EXPIRED"
            base["outcome_note_ru"] = (
                f"Лимит не исполнился за отведённые {limit_ttl_bars} торговых бара (TTL) и был снят как "
                "устаревшая заявка: более поздние касания уровня в расчёт не берутся (защита от токсичного "
                "входа в момент, когда идея уже изменилась). Сделки не было, в win-rate не учитывается."
            )
        elif rules_version >= 2 and insufficient:
            status = "INSUFFICIENT_BARS"
            base["outcome_note_ru"] = (
                f"До истечения TTL ({limit_ttl_bars} б.) доступно только {len(window_avail)} баров, а "
                "календарный дедлайн окна уже прошёл (каникулы/пропуск данных ISS). В win-rate не учитывается."
            )
        else:
            status = "ENTRY_NOT_REACHED" if (window_complete or insufficient) else "PENDING_ENTRY"
            if status == "ENTRY_NOT_REACHED":
                base["outcome_note_ru"] = (
                    "За окно горизонта цена не коснулась лимит-цены входа: лимитная заявка не исполнилась бы, "
                    "реальной сделки нет, в win-rate и средний результат не включается."
                )
            elif rules_version >= 2:
                base["outcome_note_ru"] = (
                    "Лимит-цена входа ещё не достигнута по доступным барам (TTL ещё действует). "
                    "Исход не определён, в win-rate не учитывается."
                )
            else:
                base["outcome_note_ru"] = (
                    "Лимит-цена входа ещё не достигнута по доступным барам (правила v1 без TTL — "
                    "лимит действует всё окно горизонта). Исход не определён, в win-rate не учитывается."
                )
        base["status"] = status
        base["status_label_ru"] = _STATUS_RU[status]
        return base

    base["entry_reached"] = True
    base["entry_fill_price"] = entry_fill

    exit_price: Decimal | None = None
    exit_reason: str | None = None
    exit_bar_ts: datetime | None = None
    exit_idx: int | None = None
    both_touched = False
    path_after_entry: list[Mapping[str, Any]] = []

    for j in range(entry_idx + 1, len(window_avail)):
        bar = window_avail[j]
        path_after_entry.append(bar)
        if stop_price is not None:
            hit_stop = bar["low"] <= stop_price if is_buy else bar["high"] >= stop_price
        else:
            hit_stop = False
        if target_price is not None:
            hit_target = bar["high"] >= target_price if is_buy else bar["low"] <= target_price
        else:
            hit_target = False

        if hit_stop and hit_target:
            both_touched = True
            hit_target = False

        if hit_stop and stop_price is not None:
            if is_buy:
                exit_price = (
                    min(stop_price, bar["open"]) if bar["open"] <= stop_price else stop_price
                )
            else:
                exit_price = (
                    max(stop_price, bar["open"]) if bar["open"] >= stop_price else stop_price
                )
            exit_reason = "STOP"
            exit_bar_ts = bar["end_ts"]
            exit_idx = j
            break
        if hit_target and target_price is not None:
            exit_price = target_price
            exit_reason = "TARGET"
            exit_bar_ts = bar["end_ts"]
            exit_idx = j
            break

    if exit_price is None and window_complete:
        exit_price = window_avail[-1]["close"]
        exit_reason = "HORIZON_CLOSE"
        exit_bar_ts = window_avail[-1]["end_ts"]
        exit_idx = len(window_avail) - 1

    if exit_price is not None and exit_reason is not None and exit_idx is not None:
        gross_exact = (
            (exit_price - entry_fill) / entry_fill * Decimal("10000")
            if is_buy
            else (entry_fill - exit_price) / entry_fill * Decimal("10000")
        )
        net_exact = gross_exact - cost_bps
        path_for_extremes = window_avail[entry_idx + 1 : exit_idx + 1]
        mfe, mae = _mfe_mae_bps(path_for_extremes, entry_price=entry_fill, is_buy=is_buy)
        status = {
            "TARGET": "COMPLETED_TARGET",
            "STOP": "COMPLETED_STOP",
            "HORIZON_CLOSE": "COMPLETED_HORIZON",
        }[exit_reason]
        base.update(
            {
                "status": status,
                "status_label_ru": _STATUS_RU[status],
                "exit_price": exit_price,
                "exit_reason": exit_reason,
                "exit_bar_end_ts": exit_bar_ts,
                "gross_bps": _q2(gross_exact),
                "net_bps": _q2(net_exact),
                "r_multiple": _r_from_net_bps(net_exact, entry_fill, stop_price),
                "mfe_bps": mfe,
                "mae_bps": mae,
                "both_touched_same_bar": both_touched,
                "is_win": net_exact > 0,
                "counts_in_win_rate": True,
            }
        )
        note = f"Сценарий завершён ({_STATUS_RU[status].lower()}). Результат нетто после вычета {format(cost_bps, 'f')} б.п. модельных издержек учтён в win-rate."
        if both_touched:
            note += " В баре выхода были задеты и цель, и стоп — по консервативному правилу засчитан стоп."
        base["outcome_note_ru"] = note
        return base

    if insufficient:
        base["status"] = "INSUFFICIENT_BARS"
        base["status_label_ru"] = _STATUS_RU["INSUFFICIENT_BARS"]
        base["mark_price"] = window_avail[-1]["close"]
        mtm = (
            (base["mark_price"] - entry_fill) / entry_fill * Decimal("10000")
            if is_buy
            else (entry_fill - base["mark_price"]) / entry_fill * Decimal("10000")
        ) - cost_bps
        base["mark_to_market_net_bps"] = _q2(mtm)
        base["mark_to_market_r"] = _r_from_net_bps(mtm, entry_fill, stop_price)
        base["outcome_note_ru"] = (
            "Прошло более чем достаточное календарное время, но баров для завершения горизонта нет "
            "(длинные биржевые каникулы или пропуск загрузки данных ISS). Решение не учитывается в win-rate."
        )
        return base

    mtm_price = window_avail[-1]["close"]
    mtm_gross = (
        (mtm_price - entry_fill) / entry_fill * Decimal("10000")
        if is_buy
        else (entry_fill - mtm_price) / entry_fill * Decimal("10000")
    )
    mfe, mae = _mfe_mae_bps(path_after_entry, entry_price=entry_fill, is_buy=is_buy)
    base.update(
        {
            "status": "PENDING_HORIZON",
            "status_label_ru": _STATUS_RU["PENDING_HORIZON"],
            "mark_price": mtm_price,
            "mark_to_market_net_bps": _q2(mtm_gross - cost_bps),
            "mark_to_market_r": _r_from_net_bps(mtm_gross - cost_bps, entry_fill, stop_price),
            "mfe_bps": mfe,
            "mae_bps": mae,
        }
    )
    base["outcome_note_ru"] = (
        f"Лимит входа достигнут, но из {horizon_bars} торговых баров окна доступно пока только "
        f"{len(window_avail)}. Промежуточная переоценка по последнему закрытию (после модельных "
        "издержек) показана справочно и НЕ входит в win-rate до закрытия окна или срабатывания стопа/цели."
    )
    return base


def _mini_trade_stats(
    rows: Sequence[Mapping[str, Any]],
    *,
    prior_win_rate: Decimal = Decimal("0.5"),
    prior_mean_r: Decimal = Decimal("0"),
) -> dict[str, Any]:
    completed = [r for r in rows if bool(r.get("counts_in_win_rate"))]
    n = len(completed)
    wins = sum(1 for r in completed if r.get("is_win") is True)
    nets = [_dec(r["net_bps"]) for r in completed if r.get("net_bps") is not None]
    win_nets = [
        _dec(r["net_bps"])
        for r in completed
        if r.get("net_bps") is not None and _dec(r["net_bps"]) > 0
    ]
    loss_nets = [
        _dec(r["net_bps"])
        for r in completed
        if r.get("net_bps") is not None and _dec(r["net_bps"]) < 0
    ]
    maes = [_dec(r["mae_bps"]) for r in completed if r.get("mae_bps") is not None]
    mfes = [_dec(r["mfe_bps"]) for r in completed if r.get("mfe_bps") is not None]
    rs = [_dec(r["r_multiple"]) for r in completed if r.get("r_multiple") is not None]
    mean_net = _mean(nets)
    med_net = _median(nets)
    mean_mae = _mean(maes)
    mean_mfe = _mean(mfes)
    mean_r = _mean(rs)
    med_r = _median(rs)

    net2x_list: list[Decimal] = []
    r2x_list: list[Decimal] = []
    wins2x = 0
    for r in completed:
        if r.get("gross_bps") is None:
            continue
        rt = _dec(r.get("round_trip_cost_bps", DEFAULT_ROUND_TRIP_COST_BPS))
        net2 = _dec(r["gross_bps"]) - Decimal("2") * rt
        net2x_list.append(net2)
        if net2 > 0:
            wins2x += 1
        ef = _opt_dec(r.get("entry_fill_price"))
        if ef is not None:
            r2 = _r_from_net_bps(net2, ef, _opt_dec(r.get("invalidation_price")))
            if r2 is not None:
                r2x_list.append(r2)
    mean_net2x = _mean(net2x_list)
    mean_r2x = _mean(r2x_list)

    wilson_low, wilson_high = _wilson_95_pct(wins, n)
    m0 = SHRINK_PRIOR_M0
    if n > 0:
        shrunk_p = (Decimal(wins) + m0 * prior_win_rate) / (Decimal(n) + m0) * Decimal("100")
        win_rate_shrunk_pct: Decimal | None = _q2(shrunk_p)
    else:
        win_rate_shrunk_pct = None
    mean_r_shrunk = (
        _q2((Decimal(len(rs)) * _dec(mean_r) + m0 * prior_mean_r) / (Decimal(len(rs)) + m0))
        if rs
        else None
    )

    avg_win = _mean(win_nets)
    avg_loss_abs = _mean([-x for x in loss_nets])
    if (
        win_nets
        and loss_nets
        and avg_win is not None
        and avg_loss_abs is not None
        and (avg_win + avg_loss_abs) > 0
    ):
        be_wr = (avg_loss_abs / (avg_win + avg_loss_abs) * Decimal("100")).quantize(Decimal("0.01"))
        be_note = (
            f"Точка безубыточности {_fmt_md(be_wr)}%: средний выигрыш {_fmt_md(_q2(avg_win), '0.01', ' б.п.')} "
            f"при среднем убытке {_fmt_md(_q2(avg_loss_abs), '0.01', ' б.п.')} (только завершённые сделки)."
        )
    elif n == 0:
        be_wr = None
        be_note = "Точка безубыточности не считается: завершённых сделок пока нет (н/д, а не 0%)."
    elif not loss_nets:
        be_wr = None
        be_note = (
            "Убыточных сделок в выборке пока нет — точка безубыточности по выборке не определена "
            "(отсутствие убытков на малом n не означает нулевой риск потерь)."
        )
    else:
        be_wr = None
        be_note = (
            "Прибыльных сделок (net > 0) в выборке пока нет — точка безубыточности не определена."
        )

    return {
        "evaluated_trades_count": n,
        "wins_count": wins,
        "non_wins_count": n - wins,
        "win_rate_pct": (Decimal(wins) * Decimal("100") / Decimal(n)).quantize(Decimal("0.01"))
        if n
        else None,
        "win_rate": (Decimal(wins) / Decimal(n)) if n else None,
        "mean_net_bps": _q2(mean_net) if mean_net is not None else None,
        "median_net_bps": _q2(med_net) if med_net is not None else None,
        "mean_r_multiple": _q2(mean_r) if mean_r is not None else None,
        "median_r_multiple": _q2(med_r) if med_r is not None else None,
        "mean_mae_bps": _q2(mean_mae) if mean_mae is not None else None,
        "mean_mfe_bps": _q2(mean_mfe) if mean_mfe is not None else None,
        "shrink_prior_m0": m0,
        "shrink_prior_win_rate_pct": _q2(prior_win_rate * Decimal("100")),
        "prior_mean_r": _q2(prior_mean_r),
        "small_sample_min_n": SMALL_SAMPLE_MIN_N,
        "small_sample": n < SMALL_SAMPLE_MIN_N,
        "win_rate_shrunk_pct": win_rate_shrunk_pct,
        "win_rate_wilson95_low_pct": wilson_low,
        "win_rate_wilson95_high_pct": wilson_high,
        "mean_r_shrunk": mean_r_shrunk,
        "win_rate_cost2x_pct": (
            Decimal(wins2x) * Decimal("100") / Decimal(len(net2x_list))
        ).quantize(Decimal("0.01"))
        if net2x_list
        else None,
        "mean_net_bps_cost2x": _q2(mean_net2x) if mean_net2x is not None else None,
        "mean_r_cost2x": _q2(mean_r2x) if mean_r2x is not None else None,
        "breakeven_win_rate_pct": be_wr,
        "breakeven_note_ru": be_note,
    }


def _slice_rows(
    label_key: str,
    groups: Mapping[str, list[Mapping[str, Any]]],
    *,
    prior_win_rate: Decimal,
    prior_mean_r: Decimal,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for name, rows in groups.items():
        out.append(
            {
                label_key: name,
                "tag": name,
                "decisions_count": len(rows),
                "watch_count": sum(1 for r in rows if r.get("action_code") == "WATCH"),
                "pending_or_not_reached_count": sum(
                    1
                    for r in rows
                    if not r.get("counts_in_win_rate") and r.get("action_code") != "WATCH"
                ),
                **_mini_trade_stats(rows, prior_win_rate=prior_win_rate, prior_mean_r=prior_mean_r),
            }
        )
    out.sort(
        key=lambda x: (-int(x["evaluated_trades_count"]), -int(x["decisions_count"]), str(x["tag"]))
    )
    return out


def _build_limit_execution_economics(evaluated: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    directional = [r for r in evaluated if r.get("action_code") in ("BUY", "SELL")]
    terminal_pairs = [
        r
        for r in directional
        if (bool(r.get("counts_in_win_rate")) or r.get("status") in _TERMINAL_NO_FILL_STATUSES)
        and r.get("counterfactual_now_entry_net_bps") is not None
    ]
    lt = len(terminal_pairs)
    filled = sum(1 for r in terminal_pairs if bool(r.get("counts_in_win_rate")))
    unfilled = [r for r in terminal_pairs if not bool(r.get("counts_in_win_rate"))]

    limit_total: Decimal | None = None
    imm_total: Decimal | None = None
    delta: Decimal | None = None
    avg_lim: Decimal | None = None
    avg_imm: Decimal | None = None
    delta_note_ru: str
    scope_ru: str

    if lt == 0:
        missed_prof = 0
        avoided_loss = 0
        fill_rate: Decimal | None = None
        scope_ru = (
            f"Парного сравнения пока нет: направленных решений всего {len(directional)}, но ни одно ещё не "
            "дошло одновременно до окончательного исхода лимитной заявки (филл+выход, TTL, отмена или не-достижение "
            "за окно) И окончательного исхода контрфактического немедленного входа. Все показатели = «—» (н/д, не 0)."
        )
        delta_note_ru = (
            "Вывод об эффективности лимитного входа против немедленного будет сделан только на накопленных "
            "парах терминальных исходов; до этого любые оценки преимущества лимитки преждевременны."
        )
    else:
        missed_prof = sum(1 for r in unfilled if _dec(r["counterfactual_now_entry_net_bps"]) > 0)
        avoided_loss = sum(1 for r in unfilled if _dec(r["counterfactual_now_entry_net_bps"]) <= 0)
        fill_rate = (Decimal(filled) / Decimal(lt) * Decimal("100")).quantize(Decimal("0.01"))
        limit_sum = Decimal("0")
        imm_sum = Decimal("0")
        for r in terminal_pairs:
            if r.get("counts_in_win_rate") and r.get("net_bps") is not None:
                limit_sum += _dec(r["net_bps"])
            imm_sum += _dec(r["counterfactual_now_entry_net_bps"])
        limit_total = limit_sum
        imm_total = imm_sum
        delta = limit_total - imm_total
        avg_lim = limit_total / Decimal(lt)
        avg_imm = imm_total / Decimal(lt)
        scope_ru = (
            f"Сравнение на {lt} терминальных направленных идеях (по 1 условной единице капитала на идею, издержки "
            "уже вычтены в обоих вариантах): лимит исполнился в "
            f"{filled} из {lt} случаев ({_fmt_md(fill_rate)}%). Неисполненных лимиток: {len(unfilled)}. "
            "Решения, чьё окно ещё идёт или где данных не хватило (INSUFFICIENT_BARS), в сравнение не включены — "
            f"таких сейчас {len(directional) - lt}. WATCH в сравнение не входит."
        )
        if lt < SMALL_SAMPLE_MIN_N:
            delta_note_ru = (
                f"Разница суммарного результата «лимит минус немедленный вход» = {_fmt_md_signed(_q2(delta), '0.01', ' б.п.')} "
                f"(на идею в среднем: лимит {_fmt_md_signed(_q2(avg_lim))} б.п. против рынка {_fmt_md_signed(_q2(avg_imm))} б.п.). "
                f"ВНИМАНИЕ: терминальных пар {lt} < {SMALL_SAMPLE_MIN_N} — это только наблюдение механики исполнения, "
                "а не доказательство превосходства одного способа входа над другим."
            )
        else:
            verdict = (
                "лимитный вход пока обыгрывает немедленный вход"
                if delta > 0
                else (
                    "немедленный вход пока обыгрывает лимитный"
                    if delta < 0
                    else "стратегии пока равны по сумме"
                )
            )
            delta_note_ru = (
                f"Разница суммарного результата «лимит минус немедленный вход» = {_fmt_md_signed(_q2(delta), '0.01', ' б.п.')} "
                f"({verdict} на накопленной выборке пар). Учитывайте зависимость однотипных идей в одни и те же даты."
            )

    return {
        "directional_decisions_count": len(directional),
        "limit_terminal_count": lt,
        "limit_filled_in_terminal_count": filled,
        "limit_entry_fill_rate_pct": fill_rate,
        "unfilled_terminal_count": len(unfilled),
        "missed_profitable_moves_count": missed_prof,
        "avoided_losing_moves_count": avoided_loss,
        "limit_strategy_total_net_bps": _q2(limit_total) if limit_total is not None else None,
        "immediate_strategy_total_net_bps": _q2(imm_total) if imm_total is not None else None,
        "limit_vs_immediate_total_delta_bps": _q2(delta) if delta is not None else None,
        "avg_limit_net_bps_per_signal": _q2(avg_lim) if avg_lim is not None else None,
        "avg_immediate_net_bps_per_signal": _q2(avg_imm) if avg_imm is not None else None,
        "pending_or_unresolved_directional_count": len(directional) - lt,
        "scope_ru": scope_ru,
        "delta_note_ru": delta_note_ru,
    }


def build_scorecard(evaluated: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    by_action = {
        a: sum(1 for r in evaluated if r.get("action_code") == a) for a in ("BUY", "SELL", "WATCH")
    }
    by_status: dict[str, int] = {}
    for r in evaluated:
        st = str(r.get("status") or "UNKNOWN")
        by_status[st] = by_status.get(st, 0) + 1

    global_base = _mini_trade_stats(evaluated)
    g_n = int(global_base["evaluated_trades_count"])
    prior_p = Decimal(int(global_base["wins_count"])) / Decimal(g_n) if g_n > 0 else Decimal("0.5")
    prior_r = (
        _dec(global_base["mean_r_multiple"])
        if global_base["mean_r_multiple"] is not None
        else Decimal("0")
    )
    stats_kwargs = {"prior_win_rate": prior_p, "prior_mean_r": prior_r}

    def author_block(kind: str) -> dict[str, Any]:
        sub = [r for r in evaluated if r.get("author_kind") == kind]
        return {
            "decisions_total": len(sub),
            "by_action": {
                a: sum(1 for r in sub if r.get("action_code") == a)
                for a in ("BUY", "SELL", "WATCH")
            },
            **_mini_trade_stats(sub, **stats_kwargs),
        }

    tag_groups: dict[str, list[Mapping[str, Any]]] = {}
    regime_groups: dict[str, list[Mapping[str, Any]]] = {}
    setup_groups: dict[str, list[Mapping[str, Any]]] = {}
    for r in evaluated:
        tags = [str(t) for t in (r.get("tags") or [])]
        for t in dict.fromkeys(tags):
            tag_groups.setdefault(t, []).append(r)
        regime_groups.setdefault(str(r.get("regime_bucket") or "REGIME_UNKNOWN_V1"), []).append(r)
        setup_groups.setdefault(str(r.get("setup_kind") or "LEGACY_V1"), []).append(r)

    tag_rows: list[dict[str, Any]] = []
    for tag, rows in tag_groups.items():
        watch_comp = [
            r
            for r in rows
            if r.get("status") == "WATCH_COMPLETED" and r.get("price_move_from_ref_bps") is not None
        ]
        watch_down = sum(1 for r in watch_comp if _dec(r["price_move_from_ref_bps"]) < 0)
        tag_rows.append(
            {
                "tag": tag,
                "decisions_count": len(rows),
                "watch_count": sum(1 for r in rows if r.get("action_code") == "WATCH"),
                "watch_completed_count": len(watch_comp),
                "watch_completed_down_count": watch_down,
                "pending_or_not_reached_count": sum(
                    1
                    for r in rows
                    if not r.get("counts_in_win_rate") and r.get("action_code") != "WATCH"
                ),
                **_mini_trade_stats(rows, **stats_kwargs),
            }
        )
    tag_rows.sort(
        key=lambda x: (
            -int(x["evaluated_trades_count"]),
            -int(x["decisions_count"]),
            str(x["tag"]),
        )
    )

    watch_completed = [
        r
        for r in evaluated
        if r.get("status") == "WATCH_COMPLETED" and r.get("price_move_from_ref_bps") is not None
    ]
    watch_down_moves = sum(1 for r in watch_completed if _dec(r["price_move_from_ref_bps"]) < 0)
    clean_rows = [r for r in evaluated if not r.get("process_violation")]
    violations = [r for r in evaluated if r.get("process_violation")]

    return {
        "decisions_total": len(evaluated),
        "by_action": by_action,
        "by_status": by_status,
        **_mini_trade_stats(evaluated, **stats_kwargs),
        "entry_not_reached_count": sum(
            1 for r in evaluated if r.get("status") == "ENTRY_NOT_REACHED"
        ),
        "entry_ttl_expired_count": sum(
            1 for r in evaluated if r.get("status") == "ENTRY_TTL_EXPIRED"
        ),
        "cancelled_invalidated_count": sum(
            1 for r in evaluated if r.get("status") == "CANCELLED_INVALIDATED"
        ),
        "pending_count": sum(
            1 for r in evaluated if str(r.get("status", "")).startswith("PENDING_")
        ),
        "insufficient_bars_count": sum(
            1 for r in evaluated if r.get("status") == "INSUFFICIENT_BARS"
        ),
        "both_touched_same_bar_count": sum(
            1 for r in evaluated if r.get("both_touched_same_bar") is True
        ),
        "watch_total_count": by_action["WATCH"],
        "watch_completed_count": len(watch_completed),
        "watch_completed_with_price_down_count": watch_down_moves,
        "process_violation_count": len(violations),
        "process_violation_decisions": [
            {
                "decision_id": r.get("decision_id"),
                "ticker": r.get("ticker"),
                "action_code": r.get("action_code"),
                "codes": list(r.get("process_violation_codes") or []),
                "counts_in_win_rate": bool(r.get("counts_in_win_rate")),
                "r_multiple": r.get("r_multiple"),
            }
            for r in violations[:20]
        ],
        "discipline_clean_scorecard": _mini_trade_stats(clean_rows, **stats_kwargs),
        "limit_execution_economics": _build_limit_execution_economics(evaluated),
        "by_author": {
            "KIMI_ANALYST": author_block("KIMI_ANALYST"),
            "DETERMINISTIC_RUBRIC": author_block("DETERMINISTIC_RUBRIC"),
        },
        "by_tag": tag_rows,
        "by_regime": _slice_rows("regime_bucket", regime_groups, **stats_kwargs),
        "by_setup": _slice_rows("setup_kind", setup_groups, **stats_kwargs),
        "scope_note_ru": (
            "Scorecard считается по всем загруженным решениям журнала (до 1000 последних). "
            "В win-rate и средний net_bps входят только завершённые направленные сценарии "
            "(BUY/SELL-прогноз) с состоявшимся входом, после вычета модельных круговых издержек. "
            "Сырые проценты сопровождаются шринкованными (m0=20 к общему среднему) и 95% интервалами Уилсона: "
            "выводы по срезам с n<30 не делаются. Один сценарий с несколькими тегами учитывается в каждом своём теге."
        ),
    }


def _slice_table_md(
    rows: Sequence[Mapping[str, Any]], first_col: str, label_field: str
) -> list[str]:
    out = [
        f"| {first_col} | Решений | Сделок (n) | Win-rate сырой | Win-rate стянутый | Wilson 95% ДИ | Средний R | Стянутый R̄ |",
        "|---|---:|---:|---:|---:|---|---:|---:|",
    ]
    if not rows:
        out.append("| Пока нет данных | 0 | 0 | н/д | н/д | н/д | н/д | н/д |")
        return out
    for r in rows[:25]:
        wi = (
            f"{_fmt_md(r.get('win_rate_wilson95_low_pct'))}–{_fmt_md(r.get('win_rate_wilson95_high_pct'))}%"
            if r.get("win_rate_wilson95_low_pct") is not None
            else "н/д"
        )
        flag = " ⚠ n<30" if r.get("small_sample") else ""
        out.append(
            f"| {r.get(label_field)} | {r.get('decisions_count', 0)} | {r.get('evaluated_trades_count', 0)}{flag} "
            f"| {_fmt_md(r.get('win_rate_pct'), '0.01', '%')} | {_fmt_md(r.get('win_rate_shrunk_pct'), '0.01', '%')} "
            f"| {wi} | {_fmt_md_signed(r.get('mean_r_multiple'), '0.01', ' R')} "
            f"| {_fmt_md_signed(r.get('mean_r_shrunk'), '0.01', ' R')} |"
        )
    return out


def render_scenarios_weekly_markdown(
    scorecard: Mapping[str, Any],
    *,
    as_of: Any,
) -> str:
    sc = scorecard
    clean = sc.get("discipline_clean_scorecard") or {}
    by_a = sc.get("by_author") or {}
    kimi_a = by_a.get("KIMI_ANALYST") or {}
    rub_a = by_a.get("DETERMINISTIC_RUBRIC") or {}
    le = sc.get("limit_execution_economics") or {}
    tags = list(sc.get("by_tag") or [])

    false_alarms: list[str] = []
    for t in tags:
        n = int(t.get("evaluated_trades_count") or 0)
        raw_wr = t.get("win_rate_pct")
        sh_wr = t.get("win_rate_shrunk_pct")
        reasons: list[str] = []
        if n < SMALL_SAMPLE_MIN_N:
            reasons.append(f"мала выборка: {n} сделок < {SMALL_SAMPLE_MIN_N}")
        if raw_wr is not None and sh_wr is not None:
            diff = abs(_dec(raw_wr) - _dec(sh_wr))
            if diff >= FALSE_ALARM_DIVERGENCE_PP:
                reasons.append(
                    f"сырой win-rate {_fmt_md(raw_wr, '0.01', '%')} расходится со стянутым {_fmt_md(sh_wr, '0.01', '%')} на {_fmt_md(diff)} п.п. (≥ {FALSE_ALARM_DIVERGENCE_PP} п.п.)"
                )
        if reasons:
            false_alarms.append(
                f"- **{t.get('tag')}** ({_fmt_md(t.get('win_rate_pct'), '0.01', '%')}, n={n}): "
                + "; ".join(reasons)
                + ". Не меняем вес сценария и не отключаем его по этим данным."
            )

    viol_items = sc.get("process_violation_decisions") or []
    viol_lines: list[str] = []
    for v in viol_items:
        r_val = v.get("r_multiple")
        r_part = (
            f", фактический итог {_fmt_md_signed(r_val, '0.01', ' R')}" if r_val is not None else ""
        )
        viol_lines.append(
            f"- {v.get('ticker')} ({v.get('action_code')}): коды {', '.join(str(c) for c in (v.get('codes') or []))}"
            f"{' (вошло в сделку)' if v.get('counts_in_win_rate') else ' (без сделки в win-rate)'}{r_part}"
        )

    as_of_s = as_of.isoformat() if hasattr(as_of, "isoformat") else str(as_of)
    lines: list[str] = [
        "# Недельный разбор журнала решений — «Что работает сейчас»",
        "",
        f"Сформировано сервером по состоянию на: `{as_of_s}` (UTC).",
        "",
        "> Decision Track: это аналитический журнал сценариев, а не отчёт о реальных сделках брокера. "
        "Ни один вывод ниже не меняет автоматически риск-лимиты, квант-гейт или ордерный контур. "
        "Прошлые записи не переписываются; решения v1 и v2 оцениваются каждое по своим зафиксированным правилам.",
        "",
        "## 1. Итог против издержек и точки безубыточности",
        "",
        f"- Всего решений в журнале: **{sc.get('decisions_total', 0)}** "
        f"(BUY: {(sc.get('by_action') or {}).get('BUY', 0)}, SELL-прогноз: {(sc.get('by_action') or {}).get('SELL', 0)}, "
        f"WATCH: {(sc.get('by_action') or {}).get('WATCH', 0)}).",
        f"- Завершённых сделок в win-rate: **{sc.get('evaluated_trades_count', 0)}** (побед {sc.get('wins_count', 0)}). "
        + (
            "Побед ещё нет — win-rate честно «—», а не 0%."
            if not sc.get("evaluated_trades_count")
            else f"Сырой win-rate: {_fmt_md(sc.get('win_rate_pct'), '0.01', '%')}."
        ),
        f"- Win-rate стянутый (приор m0={_fmt_md(sc.get('shrink_prior_m0'), '0', '')} к общему среднему): "
        f"**{_fmt_md(sc.get('win_rate_shrunk_pct'), '0.01', '%')}**, Wilson 95% ДИ: "
        + (
            f"{_fmt_md(sc.get('win_rate_wilson95_low_pct'))}%–{_fmt_md(sc.get('win_rate_wilson95_high_pct'))}%."
            if sc.get("win_rate_wilson95_low_pct") is not None
            else "н/д."
        ),
        f"- Средний R (после издержек): **{_fmt_md_signed(sc.get('mean_r_multiple'), '0.01', ' R')}**, медиана R: "
        f"{_fmt_md_signed(sc.get('median_r_multiple'), '0.01', ' R')}, стянутый R̄: {_fmt_md_signed(sc.get('mean_r_shrunk'), '0.01', ' R')}; "
        f"средний net: {_fmt_md_signed(sc.get('mean_net_bps'), '0.01', ' б.п.')}, медиана net: {_fmt_md_signed(sc.get('median_net_bps'), '0.01', ' б.п.')}.",
        f"- **Стресс издержек ×2:** win-rate = {_fmt_md(sc.get('win_rate_cost2x_pct'), '0.01', '%')}, "
        f"средний net = {_fmt_md_signed(sc.get('mean_net_bps_cost2x'), '0.01', ' б.п.')}, "
        f"средний R = {_fmt_md_signed(sc.get('mean_r_cost2x'), '0.01', ' R')}.",
        f"- **Точка безубыточности:** {_fmt_md(sc.get('breakeven_win_rate_pct'), '0.01', '%')}. {sc.get('breakeven_note_ru') or ''}",
        "",
        "### Сравнение подходов",
        "",
        "| Подход | Решений | Сделок n | Win-rate сырой | Стянутый win-rate | Средний R | Издержки ×2 средний R |",
        "|---|---:|---:|---:|---:|---:|---:|",
        f"| Kimi (KIMI_ANALYST) | {kimi_a.get('decisions_total', 0)} | {kimi_a.get('evaluated_trades_count', 0)} | {_fmt_md(kimi_a.get('win_rate_pct'), '0.01', '%')} | {_fmt_md(kimi_a.get('win_rate_shrunk_pct'), '0.01', '%')} | {_fmt_md_signed(kimi_a.get('mean_r_multiple'), '0.01', ' R')} | {_fmt_md_signed(kimi_a.get('mean_r_cost2x'), '0.01', ' R')} |",
        f"| Рубрика (DETERMINISTIC_RUBRIC) | {rub_a.get('decisions_total', 0)} | {rub_a.get('evaluated_trades_count', 0)} | {_fmt_md(rub_a.get('win_rate_pct'), '0.01', '%')} | {_fmt_md(rub_a.get('win_rate_shrunk_pct'), '0.01', '%')} | {_fmt_md_signed(rub_a.get('mean_r_multiple'), '0.01', ' R')} | {_fmt_md_signed(rub_a.get('mean_r_cost2x'), '0.01', ' R')} |",
        "",
        "## 2. Карта сценариев (тегов) и предохранитель выборки",
        "",
        *_slice_table_md(tags, "Тег сценария", "tag"),
        "",
        "### Качество воздержаний WATCH (не смешиваем со сделками)",
        "",
        f"- Завершённых периодов наблюдения WATCH: {sc.get('watch_completed_count', 0)} из {sc.get('watch_total_count', 0)}; "
        f"в них цена от опоры падала в {sc.get('watch_completed_with_price_down_count', 0)} случаях. "
        "Для WATCH по тегам смотрите колонку «Качество WATCH» в дашборде — это проверка того, уберегло ли воздержание от падения, "
        "а не торговый win-rate.",
        "",
        "### Не принимаем за сигнал (не прошли предохранитель выборки)",
        "",
    ]
    if false_alarms:
        lines.extend(false_alarms)
    else:
        lines.append(
            "- Срезов с n<30 или крупным (≥15 п.п.) расхождением сырого и стянутого win-rate сейчас нет. "
            "Это не разрешение подгонять веса: любые изменения сценариев проверяются в тени как Challenger "
            "на заранее заданной выборке и горизонте."
        )

    lines.extend(
        [
            "",
            "## 3. Грубые срезы по режиму рынка и типу сетапа",
            "",
            "Грубые режимные бакеты вместо сотен пустых пересечений. REGIME_UNKNOWN_V1 — старые записи v1, где бакет режима не сохранялся.",
            "",
            *_slice_table_md(
                list(sc.get("by_regime") or []), "Режим (тренд MCFTR × волатильность)", "tag"
            ),
            "",
            *_slice_table_md(list(sc.get("by_setup") or []), "Тип сетапа (setup_kind)", "tag"),
            "",
            "## 4. Экономика лимитного входа (упущенное vs сбережённое)",
            "",
            f"- Направленных решений всего: {le.get('directional_decisions_count', 0)}; в терминальном парном сравнении: {le.get('limit_terminal_count', 0)} "
            f"(ещё не завершены/без достаточных баров: {le.get('pending_or_unresolved_directional_count', 0)}).",
            f"- Доля исполнения лимитки среди терминальных: {_fmt_md(le.get('limit_entry_fill_rate_pct'), '0.01', '%')} "
            f"(исполнено {le.get('limit_filled_in_terminal_count', 0)}, снято без входа по TTL/отмене/окну: {le.get('unfilled_terminal_count', 0)}).",
            f"- Из неисполненных: **упущено прибыльных ходов** (немедленный вход дал бы net > 0): **{le.get('missed_profitable_moves_count', 0)}**; "
            f"**сбережено от убыточных/нулевых ходов**: **{le.get('avoided_losing_moves_count', 0)}**.",
            f"- Сумма net на 1 условную позицию на идею: лимитная стратегия = {_fmt_md_signed(le.get('limit_strategy_total_net_bps'), '0.01', ' б.п.')}, "
            f"немедленный вход = {_fmt_md_signed(le.get('immediate_strategy_total_net_bps'), '0.01', ' б.п.')}, "
            f"разница = **{_fmt_md_signed(le.get('limit_vs_immediate_total_delta_bps'), '0.01', ' б.п.')}**.",
            "",
            f"_{le.get('scope_ru') or ''}_",
            "",
            str(le.get("delta_note_ru") or ""),
            "",
            "## 5. Дисциплина процесса (process_violation) и отмены до входа",
            "",
            f"- Снято лимиток по TTL: {sc.get('entry_ttl_expired_count', 0)}; отменено до входа при сломе тезиса: {sc.get('cancelled_invalidated_count', 0)}; "
            f"не дошло за всё окно (v1 или TTL длиннее окна): {sc.get('entry_not_reached_count', 0)}.",
            f"- Решений с нарушением дисциплины плана (`process_violation=true`): **{sc.get('process_violation_count', 0)}**. "
            "Прибыль по нарушению процесса НЕ поощряется: она исключается из «чистой» статистики ниже.",
            f"- Статистика без нарушений дисциплины: сделок {clean.get('evaluated_trades_count', 0)}, "
            f"win-rate сырой {_fmt_md(clean.get('win_rate_pct'), '0.01', '%')} / стянутый {_fmt_md(clean.get('win_rate_shrunk_pct'), '0.01', '%')}, "
            f"средний R {_fmt_md_signed(clean.get('mean_r_multiple'), '0.01', ' R')}.",
            "",
        ]
    )
    if viol_lines:
        lines.extend(viol_lines)
    else:
        lines.append(
            "- Нарушений дисциплины плана (стоп ближе 0,8×ATR или плановый R:R < 1,2) не зафиксировано."
        )

    lines.extend(
        [
            "",
            "## 6. План проверки гипотез на следующую неделю (Champion–Challenger в тени)",
            "",
            "1. **Champion** — текущая серверная рубрика и правила v2 без изменений. Она остаётся базой сравнения.",
            "2. **Challenger** — одна заранее сформулированная гипотеза (например, «возвращаться к лимиту с TTL 2 бара в режиме TREND_UP» или «не брать отскок при объёме < 0,8×»), записанная в журнал отдельными `tags` и `setup_kind` до появления исходов.",
            "3. **Пре-регистрация:** до старта проверки фиксируем первичную метрику (средний R нетто при заданном горизонте и издержках), минимальный размер выборки (не менее 30 завершённых сделок на срез) и дату пересмотра. Остановка проверки «потому что сейчас красиво выглядит» (optional stopping) запрещена.",
            "4. **Учёт множественных проверок:** если одновременно тестируется k гипотез, одиночный «значимый» результат одного тега сам по себе не считается открытием (поправка на множественные сравнения / квант-гейт с DSR для торговых стратегий остаётся отдельным обязательным контуром).",
            "5. **Решение принимает человек:** изменение весов, фильтров или любых параметров риска возможно только после письменного разбора с человеком. Этот отчёт ничего не переключает автоматически.",
            "",
        ]
    )
    return "\n".join(lines)


def _dedup_db_bars(rows: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    by_uid: dict[str, dict[datetime, tuple[tuple[int, str], dict[str, Any]]]] = {}
    for r in rows:
        uid = str(r["instrument_uid"])
        st = to_utc(r["start_ts"])
        src = str(r["source"] or "")
        rank = (0 if src == "ISS" else 1, str(r.get("available_ts") or ""))
        item = {
            "start_ts": st,
            "end_ts": to_utc(r["end_ts"]),
            "available_ts": to_utc(r["available_ts"]),
            "open": _dec(r["open"]),
            "high": _dec(r["high"]),
            "low": _dec(r["low"]),
            "close": _dec(r["close"]),
            "source": src,
            "is_stale": bool(r["is_stale"]),
        }
        slot = by_uid.setdefault(uid, {})
        prev = slot.get(st)
        if prev is None or rank < prev[0]:
            slot[st] = (rank, item)
    return {uid: [slot[k][1] for k in sorted(slot)] for uid, slot in by_uid.items()}


async def build_scenarios_analytics(
    service: PostgresAnalyticsService,
    *,
    limit: int = 50,
) -> dict[str, Any]:
    if limit < 1 or limit > 200:
        raise ValueError("limit must be in [1, 200]")

    def _load() -> dict[str, Any]:
        with service._snapshot() as (conn, snap_as_of):
            raw_rows = (
                conn.execute(
                    text(
                        "SELECT audit_seq, occurred_at, payload FROM audit_log"
                        " WHERE event_type = :et ORDER BY audit_seq DESC LIMIT :lim"
                    ),
                    {"et": SCENARIO_AUDIT_EVENT_TYPE, "lim": MAX_SCORECARD_DECISIONS + 1},
                )
                .mappings()
                .all()
            )
            truncated = len(raw_rows) > MAX_SCORECARD_DECISIONS
            rows = raw_rows[:MAX_SCORECARD_DECISIONS]

            decisions: list[dict[str, Any]] = []
            skipped_malformed = 0
            for r in rows:
                p = r["payload"]
                if not isinstance(p, Mapping):
                    skipped_malformed += 1
                    continue
                try:
                    d = dict(p)
                    _parse_dt(d["recorded_at_utc"])
                    _dec(d["ref_price"])
                    _dec(d["entry_limit_price"])
                    int(d["horizon_bars"])
                    if str(d["action_code"]) not in ("BUY", "SELL", "WATCH"):
                        skipped_malformed += 1
                        continue
                    decisions.append(d)
                except (KeyError, ValueError, TypeError):
                    skipped_malformed += 1

            bars_by_uid: dict[str, list[dict[str, Any]]] = {}
            if decisions:
                uids = sorted({str(d["instrument_uid"]) for d in decisions})
                min_rec = min(_parse_dt(d["recorded_at_utc"]) for d in decisions)
                bar_rows = (
                    conn.execute(
                        text(
                            "SELECT instrument_uid, start_ts, end_ts, open, high, low, close,"
                            " is_stale, source, available_ts FROM bars"
                            " WHERE instrument_uid IN :uids AND timeframe = '1d'"
                            " AND start_ts >= :min_start AND end_ts <= :now AND available_ts <= :now"
                            " ORDER BY instrument_uid ASC, start_ts ASC"
                        ).bindparams(bindparam("uids", expanding=True)),
                        {"uids": uids, "min_start": min_rec, "now": snap_as_of},
                    )
                    .mappings()
                    .all()
                )
                bars_by_uid = _dedup_db_bars([dict(b) for b in bar_rows])

        evaluated = [
            evaluate_decision(d, bars_by_uid.get(str(d["instrument_uid"]), []), now=snap_as_of)
            for d in decisions
        ]
        raw_scorecard = build_scorecard(evaluated)
        weekly_md = render_scenarios_weekly_markdown(raw_scorecard, as_of=snap_as_of)
        return api_dict(
            {
                "as_of": snap_as_of,
                "live_trading_enabled": False,
                "scorecard": raw_scorecard,
                "decisions": evaluated[:limit],
                "weekly_report_markdown": weekly_md,
                "returned_count": min(len(evaluated), limit),
                "scorecard_decisions_count": len(evaluated),
                "scorecard_truncated": truncated,
                "skipped_malformed_rows": skipped_malformed,
                "rules_ru": RULES_RU,
            }
        )

    return await asyncio.to_thread(_load)
