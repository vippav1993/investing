"""Human-readable trade rationales, action labels and basis summaries (pure functions).

Analytics isolation: stdlib only. Never invents facts — every label and text is derived
from persisted signal fields (``source``, ``strategy_id``, ``direction``,
``invalidation_note``, ``invalidation_price``) and cycle fields from ``trades.py``.
Win-rate is ``None`` (rendered as «—», never ``0%``) when there are zero closed trades.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

LEGACY_EXIT_CODES_RU: dict[str, str] = {
    "HORIZON": "достигнут горизонт удержания позиции",
    "TREND_EXIT": "цена опустилась ниже средней скользящей выхода (сломан краткосрочный тренд)",
    "STOP_INVALIDATION": "пробит защитный стоп (инвалидация идеи по ATR)",
}

_DIRECTION_LABEL_RU: dict[str, str] = {
    "LONG": "Покупка (длинная позиция, LONG)",
    "SHORT": "Продажа в шорт (SHORT)",
    "FLAT": "Выход из позиции (FLAT — для длинной позиции это продажа)",
}

_BASIS_LABELS_RU: dict[str, str] = {
    "TREND_PULLBACK": "Отскок в восходящем тренде (baseline)",
    "ATR_STOP_EXIT": "Выход по защитному стопу ATR",
    "TREND_EXIT": "Выход по слому краткосрочного тренда",
    "HORIZON_EXIT": "Выход по истечении горизонта удержания",
    "EXIT_OTHER": "Прочий сигнал на выход из позиции",
    "LLM_NEWS": "Сигнал LLM-агента по текстам/новостям (shadow)",
    "CONTOUR_TEST": "Технический прогон / тест контура исполнения",
    "SHORT_RULE": "Сигнал на продажу / шорт по правилу стратегии",
    "OTHER_STRATEGY": "Прочая стратегия / правило",
    "NO_SIGNAL_REF": "Сделка без связанного сигнала (внешняя/ручная заявка или сигнал не найден)",
}


def short_action_label(
    direction: str,
    position_effect: str | None = None,
    side: str | None = None,
) -> str:
    if side == "BUY":
        return "ПОКУПКА"
    if side == "SELL":
        return "ПРОДАЖА"
    if position_effect == "CLOSE":
        return "ПОКУПКА" if direction == "SHORT" else "ПРОДАЖА"
    if direction == "LONG":
        return "ПОКУПКА"
    if direction == "SHORT":
        return "ПРОДАЖА"
    return "ПРОДАЖА (выход)"


def order_operation_ru(direction: str, position_effect: str | None) -> tuple[str, str]:
    """Return (short_operation, detailed_operation_ru) for an L2 order card."""
    if position_effect == "CLOSE":
        if direction == "SHORT":
            return "ПОКУПКА", "ПОКУПКА — закрытие шортовой позиции (buy to cover)"
        return "ПРОДАЖА", "ПРОДАЖА — закрытие / сокращение открытой позиции"
    if direction == "LONG":
        return "ПОКУПКА", "ПОКУПКА — открытие или увеличение длинной позиции"
    if direction == "SHORT":
        return "ПРОДАЖА", "ПРОДАЖА — открытие короткой позиции (шорт, только если разрешён риском)"
    return "ПРОДАЖА", "ПРОДАЖА — выход из позиции по сигналу стратегии"


def _humanize_legacy_note(note: str) -> str:
    stripped = note.strip()
    if stripped.startswith("OPERATOR_L2_DRILL_"):
        return (
            "Операторский тестовый прогон контура L2 (drill): техническая проверка доставки карточки "
            "и одноразового подтверждения человеком, а не торговая рекомендация стратегии."
        )
    if "LIVE_SANDBOX_RECOVERY" in stripped or stripped.startswith("SB_RECOVERY"):
        return (
            "Технический прогон восстановления и сверки контура песочницы: сигнал создан сценарием "
            "проверки ордерного контура, а не торговой моделью."
        )
    if stripped.startswith("Выход baseline:"):
        tail = stripped.split(":", 1)[1]
        parts = [p.strip() for p in tail.split(",") if p.strip()]
        translated: list[str] = []
        for p in parts:
            translated.append(LEGACY_EXIT_CODES_RU.get(p, f"код причины {p}"))
        if translated:
            return "Основание выхода из позиции: " + "; ".join(translated) + "."
    if stripped.startswith("Отскок в восходящем тренде:"):
        body = stripped.split(":", 1)[1].strip()
        body = body.replace("инвалидация ", "защитный стоп (инвалидация) ")
        body = body.replace("*ATR", "×ATR")
        return f"Основание покупки — отскок в восходящем тренде: {body}"
    return stripped


def basis_tag_for_signal(
    *,
    source: str | None,
    strategy_id: str | None,
    invalidation_note: str | None,
    direction: str | None,
) -> tuple[str, str]:
    note = (invalidation_note or "").strip()
    note_l = note.lower()
    strat = (strategy_id or "").strip()
    strat_l = strat.lower()
    src = (source or "").strip()

    if (
        strat_l.startswith("sb_recovery")
        or "drill" in strat_l
        or "contour_test" in strat_l
        or "sb_recovery" in note_l
    ):
        tag = "CONTOUR_TEST"
    elif src == "LLM_AGENT":
        tag = "LLM_NEWS"
    elif direction == "FLAT":
        if (
            "stop_invalidation" in note_l
            or "защитный стоп" in note_l
            or "защитного стопа" in note_l
            or "пробит защитный стоп" in note_l
        ):
            tag = "ATR_STOP_EXIT"
        elif (
            "trend_exit" in note_l
            or "ниже средней" in note_l
            or "ниже exit" in note_l
            or "краткосрочный тренд" in note_l
        ):
            tag = "TREND_EXIT"
        elif "horizon" in note_l or "горизонт удержания" in note_l:
            tag = "HORIZON_EXIT"
        else:
            tag = "EXIT_OTHER"
    elif direction == "LONG" and ("отскок" in note_l or "baseline" in strat_l):
        tag = "TREND_PULLBACK"
    elif direction == "SHORT":
        tag = "SHORT_RULE"
    else:
        tag = "OTHER_STRATEGY"
    return tag, _BASIS_LABELS_RU[tag]


def build_signal_rationale_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    source = str(row.get("source") or "")
    strategy_id = str(row.get("strategy_id") or "")
    direction = str(row.get("direction") or "")
    note_raw = row.get("invalidation_note")
    note = str(note_raw).strip() if note_raw is not None and str(note_raw).strip() else ""
    tag, label = basis_tag_for_signal(
        source=source,
        strategy_id=strategy_id,
        invalidation_note=note or None,
        direction=direction,
    )
    text_ru = (
        _humanize_legacy_note(note)
        if note
        else (
            f"Текстовое пояснение основания в сигнале не записано (стратегия «{strategy_id or '—'}», "
            f"источник {source or '—'}). Известны только направление, цены уровня и риск-параметры сигнала."
        )
    )
    return {
        "action_short_ru": short_action_label(direction),
        "direction_label_ru": _DIRECTION_LABEL_RU.get(direction, direction or "—"),
        "basis_tag": tag,
        "basis_label": label,
        "text_ru": text_ru,
        "stop_price": row.get("invalidation_price"),
        "horizon_seconds": row.get("horizon_seconds"),
        "strategy_id": strategy_id,
        "source": source,
    }


def summarize_signal_basis(
    rows: Sequence[Mapping[str, Any]],
    *,
    total: int,
    truncated: bool,
) -> dict[str, Any]:
    groups: dict[str, dict[str, Any]] = {}
    for row in rows:
        info = build_signal_rationale_fields(row)
        tag = str(info["basis_tag"])
        g = groups.setdefault(
            tag,
            {
                "basis_tag": tag,
                "basis_label": str(info["basis_label"]),
                "signals_count": 0,
                "risk_approved_count": 0,
                "executed_count": 0,
                "sample_text_ru": str(info["text_ru"])[:240],
            },
        )
        g["signals_count"] += 1
        if row.get("risk_approved") is True:
            g["risk_approved_count"] += 1
        if row.get("was_executed") is True:
            g["executed_count"] += 1

    scope_count = len(rows)
    out_rows: list[dict[str, Any]] = []
    for g in sorted(groups.values(), key=lambda x: (-int(x["signals_count"]), str(x["basis_tag"]))):
        cnt = int(g["signals_count"])
        g["share_of_signals_pct"] = (
            (Decimal(cnt) * Decimal("100") / Decimal(scope_count)).quantize(Decimal("0.01"))
            if scope_count > 0
            else None
        )
        out_rows.append(g)

    return {
        "by_basis": out_rows,
        "signals_in_scope": scope_count,
        "signals_total_in_scope": int(total),
        "summary_truncated": bool(truncated),
        "scope_ru": (
            "Сводка по всем сигналам под выбранные фильтры (не только текущая страница таблицы). "
            "Источник — поля стратегии и пояснение инвалидации из сигнала."
        ),
    }


def no_signal_trade_rationale() -> dict[str, Any]:
    return {
        "action_ru": "ПОКУПКА (вход в длинную позицию)",
        "basis_tag": "NO_SIGNAL_REF",
        "basis_label": _BASIS_LABELS_RU["NO_SIGNAL_REF"],
        "text_ru": (
            "К первой покупке цикла не привязан сигнал в таблице signals (заявка вне контура сигналов, "
            "ручная или внешняя сделка на счёте, либо сигнал удалён из выборки). Основание входа "
            "по тексту стратегии недоступно — причина не выдумывается."
        ),
        "strategy_id": None,
        "source": None,
        "signal_id": None,
        "stop_price": None,
    }


def summarize_trade_basis(
    cycles: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Aggregate logical trade cycles by their entry basis tag.

    Input items carry ``basis_tag``, ``basis_label``, ``status`` (``OPEN``/``CLOSED``),
    ``net_pnl_rub`` (Decimal) and ``return_bps`` (Decimal | None). Only CLOSED cycles
    contribute to win-rate, PnL and average return; ``win_rate_pct`` is None when
    ``closed_count == 0``.
    """
    groups: dict[str, dict[str, Any]] = {}
    for c in cycles:
        tag = str(c["basis_tag"])
        g = groups.setdefault(
            tag,
            {
                "basis_tag": tag,
                "basis_label": str(c["basis_label"]),
                "cycles_total": 0,
                "closed_count": 0,
                "open_count": 0,
                "winning_closed_count": 0,
                "closed_net_pnl_rub": Decimal("0"),
                "_return_bps_values": [],
            },
        )
        g["cycles_total"] += 1
        if c["status"] == "CLOSED":
            g["closed_count"] += 1
            pnl = (
                c["net_pnl_rub"]
                if isinstance(c["net_pnl_rub"], Decimal)
                else Decimal(str(c["net_pnl_rub"]))
            )
            g["closed_net_pnl_rub"] += pnl
            if pnl > 0:
                g["winning_closed_count"] += 1
            rb = c.get("return_bps")
            if rb is not None:
                g["_return_bps_values"].append(rb if isinstance(rb, Decimal) else Decimal(str(rb)))
        else:
            g["open_count"] += 1

    out_rows: list[dict[str, Any]] = []
    for g in sorted(groups.values(), key=lambda x: (-int(x["cycles_total"]), str(x["basis_tag"]))):
        closed_count = int(g["closed_count"])
        rb_values: list[Decimal] = list(g.pop("_return_bps_values"))
        g["win_rate_pct"] = (
            (
                Decimal(int(g["winning_closed_count"])) * Decimal("100") / Decimal(closed_count)
            ).quantize(Decimal("0.01"))
            if closed_count > 0
            else None
        )
        g["avg_net_return_bps"] = (
            sum(rb_values, Decimal("0")) / Decimal(len(rb_values)) if rb_values else None
        )
        g["win_rate"] = (
            Decimal(int(g["winning_closed_count"])) / Decimal(closed_count)
            if closed_count > 0
            else None
        )
        out_rows.append(g)

    return {
        "by_entry_basis": out_rows,
        "cycles_total": len(cycles),
        "scope_ru": (
            "Каждый логический цикл учтён ровно один раз по сигналу первой покупки (входа в позицию). "
            "Все циклы открываются покупкой (ПОКУПКА) и закрываются продажей (ПРОДАЖА) по FIFO. "
            "Win-rate, средний результат и PnL считаются только по закрытым циклам после комиссий, "
            "до налогов и дивидендов; при нуле закрытых сделок win-rate = «—» (не 0%)."
        ),
    }
