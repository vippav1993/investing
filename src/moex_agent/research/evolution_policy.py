"""Pure policy rules of Quant Strategy Evolution v3 (no DB, no side effects).

Nothing here mutates live trading, RiskKernel limits or orders. All outputs are advisory or
validated inputs for the append-only human-in-the-loop journal.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from moex_agent.core.audit import canonical_sha256

ZERO = Decimal("0")
ONE = Decimal("1")

MULT_MIN = Decimal("0.5")
MULT_MAX = Decimal("1.5")
MULT_NEUTRAL = Decimal("1.0")

WEIGHT_CAP_DEFAULT = Decimal("0.60")
WEIGHT_STEP_DEFAULT = Decimal("0.10")

STAGES: tuple[str, ...] = (
    "IDEA",
    "BACKTEST",
    "SHADOW",
    "CANARY",
    "PROMOTION",
    "PROBATION",
    "RETIREMENT",
)
ACTIVE_DEV_STAGES: tuple[str, ...] = ("IDEA", "BACKTEST", "SHADOW", "CANARY")

STAGE_LABELS_RU: dict[str, str] = {
    "IDEA": "Идея",
    "BACKTEST": "Бэктест",
    "SHADOW": "Shadow (теневой)",
    "CANARY": "Canary (песочница)",
    "PROMOTION": "Promotion (готово к портфелю)",
    "PROBATION": "Probation (карантин)",
    "RETIREMENT": "Retirement (вывод / кладбище)",
}

ALLOWED_STAGE_TRANSITIONS: dict[str, set[str]] = {
    "IDEA": {"BACKTEST", "RETIREMENT"},
    "BACKTEST": {"SHADOW", "RETIREMENT"},
    "SHADOW": {"CANARY", "BACKTEST", "RETIREMENT"},
    "CANARY": {"PROMOTION", "SHADOW", "RETIREMENT"},
    "PROMOTION": {"PROBATION", "CANARY", "RETIREMENT"},
    "PROBATION": {"PROMOTION", "RETIREMENT"},
    "RETIREMENT": set(),
}

PROPOSAL_KINDS: tuple[str, ...] = (
    "param_change",
    "multiplier_change",
    "weight_change",
    "stage_change",
    "risk_limit_change",
)

SPEC_REQUIRED_FIELDS: tuple[tuple[str, str, int, bool], ...] = (
    ("universe", "Вселенная и минимальный дневной оборот", 15, False),
    ("entry_rule", "Точное правило входа (с числовыми порогами)", 15, True),
    ("exit_rule", "Точное правило выхода по сигналу", 15, True),
    ("stop_rule", "Точное правило защитного стопа", 10, True),
    ("take_or_time_stop", "Правило тейка или тайм-стопа", 10, True),
    ("timeframe", "Таймфрейм (например 5m)", 2, False),
    ("regime_filter", "Фильтр режима рынка", 10, False),
    ("alpha_rationale", "Ожидаемая экономическая причина альфы", 25, False),
    ("expected_frequency", "Ожидаемая частота сделок", 5, True),
)

_VAGUE_PHRASES: tuple[str, ...] = (
    "по настроению",
    "когда красиво",
    "по ситуации",
    "на глаз",
    "как пойдет",
    "как пойдёт",
)


class EvolutionPolicyError(ValueError):
    def __init__(
        self, code: str, message_ru: str, details: Mapping[str, Any] | None = None
    ) -> None:
        super().__init__(f"{code}: {message_ru}")
        self.code = code
        self.message_ru = message_ru
        self.details = dict(details or {})


def _dec(v: Any) -> Decimal | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return Decimal("1") if v else Decimal("0")
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _num_out(d: Decimal | None, digits: int = 6) -> float | None:
    if d is None or not d.is_finite():
        return None
    return float(round(d, digits))


def _str_or_none(d: Decimal | None) -> str | None:
    return format(d, "f") if d is not None else None


def compute_soft_score_and_size_mult(
    multipliers: Mapping[str, Any],
    *,
    hard_veto_reasons: Sequence[str] = (),
    shadow_mode: bool = False,
) -> dict[str, Any]:
    active: dict[str, Decimal] = {}
    for name, raw in multipliers.items():
        if raw is None:
            continue
        m = _dec(raw)
        if m is None or m < MULT_MIN or m > MULT_MAX:
            raise EvolutionPolicyError(
                "MULTIPLIER_OUT_OF_RANGE",
                f"Мягкий множитель {name}={raw} вне диапазона [0.5 … 1.5]",
                {"multiplier": name, "value": str(raw)},
            )
        active[str(name)] = m

    vetoes = [str(x).strip() for x in hard_veto_reasons if str(x).strip()]
    if vetoes:
        score = ZERO
        size_mult = ZERO
        skipped = True
        interpretation = "Жёсткое вето: вход запрещён (Score=0, SizeMult=0)"
    else:
        n = len(active)
        if n == 0:
            score = MULT_NEUTRAL
        else:
            log_sum = sum((m.ln() for m in active.values()), Decimal("0"))
            score = (log_sum / Decimal(n)).exp()
        skipped = False
        score = score.quantize(Decimal("0.000001"))
        if score >= Decimal("1.10"):
            size_mult = Decimal("1.0")
            interpretation = "Score >= 1.10: полный расчётный риск (SizeMult = 1.0)"
        elif score >= Decimal("1.00"):
            size_mult = Decimal("0.5")
            interpretation = "1.00 <= Score < 1.10: половинный риск (SizeMult = 0.5)"
        else:
            size_mult = Decimal("0.25") if shadow_mode else ZERO
            skipped = not shadow_mode
            interpretation = (
                "Score < 1.00: Shadow-режим с SizeMult = 0.25 для сбора статистики"
                if shadow_mode
                else "Score < 1.00: вход пропускается (SizeMult = 0)"
            )

    return {
        "score": format(score.quantize(Decimal("0.0001")), "f"),
        "score_float": _num_out(score, 4),
        "size_mult": format(size_mult, "f"),
        "size_mult_float": _num_out(size_mult, 4),
        "active_count": len(active),
        "multipliers": {k: format(v, "f") for k, v in sorted(active.items())},
        "hard_veto": bool(vetoes),
        "hard_veto_reasons": vetoes,
        "skipped": skipped,
        "shadow_mode": shadow_mode,
        "interpretation_ru": interpretation,
        "applied_to_live_orders": False,
        "methodology_ru": (
            "Мягкие множители объединяются средним геометрическим (произведение)^(1/N), каждый в "
            "[0.5..1.5]; жёсткие вето отдельно обнуляют Score. Модель v3 — в ядро исполнения без "
            "явного одобрения оператора не применяется."
        ),
    }


def _canon_value(v: Any) -> Any:
    if isinstance(v, Mapping):
        return {str(k): _canon_value(v[k]) for k in sorted(v, key=str)}
    if isinstance(v, (list, tuple)):
        return [_canon_value(x) for x in v]
    if isinstance(v, Decimal):
        return format(v.normalize(), "f")
    if isinstance(v, float):
        return format(Decimal(str(v)).normalize(), "f")
    if isinstance(v, bool) or v is None or isinstance(v, (int, str)):
        return v
    return str(v)


def spec_fingerprint(spec: Mapping[str, Any]) -> str:
    return canonical_sha256({"mechanical_spec": _canon_value(dict(spec))})


def proposal_fingerprint(kind: str, target_id: str, diff: Mapping[str, Any]) -> str:
    return canonical_sha256({"kind": kind, "target": target_id, "diff": _canon_value(dict(diff))})


def project_weights_with_hysteresis(
    current_weights: Sequence[Any],
    target_weights: Sequence[Any],
    *,
    max_cap: Decimal = WEIGHT_CAP_DEFAULT,
    max_step: Decimal = WEIGHT_STEP_DEFAULT,
) -> dict[str, Any]:
    """Exact Euclidean-type projection of target onto {sum w = 1, lo_i <= w_i <= hi_i}.

    lo_i = max(0, cur_i - max_step), hi_i = min(max_cap, cur_i + max_step).
    Guarantees sum(w) == 1 exactly (Decimal quantized to 1e-6), w_i <= 0.60,
    |w_i - cur_i| <= max_step + 1e-6.
    """
    n = len(current_weights)
    if n == 0 or len(target_weights) != n:
        raise EvolutionPolicyError(
            "WEIGHT_VECTOR_LENGTH_MISMATCH",
            "Списки текущих и целевых весов должны совпадать и быть непустыми",
        )
    if max_cap <= 0 or max_cap > 1 or max_step <= 0 or max_step > 1:
        raise EvolutionPolicyError(
            "WEIGHT_LIMITS_INVALID", "max_cap и max_step должны быть в (0, 1]"
        )
    if max_cap * Decimal(n) < ONE:
        raise EvolutionPolicyError(
            "WEIGHT_CAP_INFEASIBLE",
            "Потолок max_cap слишком мал: n * max_cap < 1, сумма 1 недостижима",
        )

    cur_raw = [_dec(v) for v in current_weights]
    tgt_raw = [_dec(v) for v in target_weights]
    if any(v is None or v < 0 for v in cur_raw + tgt_raw):
        raise EvolutionPolicyError(
            "WEIGHT_NEGATIVE_OR_INVALID", "Веса должны быть неотрицательными числами"
        )
    cur_d = [v for v in cur_raw if v is not None]
    tgt_d = [v for v in tgt_raw if v is not None]
    cur_sum = sum(cur_d, ZERO)
    tgt_sum = sum(tgt_d, ZERO)
    if cur_sum <= 0 or tgt_sum <= 0:
        raise EvolutionPolicyError("WEIGHT_SUM_ZERO", "Сумма весов должна быть положительной")
    cur = [v / cur_sum for v in cur_d]
    tgt = [v / tgt_sum for v in tgt_d]

    lo = [max(ZERO, c - max_step) for c in cur]
    hi = [min(max_cap, c + max_step) for c in cur]
    step_relaxed = (
        any(lo[i] > hi[i] for i in range(n)) or sum(lo, ZERO) > ONE or sum(hi, ZERO) < ONE
    )
    if step_relaxed:
        lo = [ZERO] * n
        hi = [max_cap] * n
    q6 = Decimal("0.000001")

    lam_lo = min(t - h for t, h in zip(tgt, hi, strict=True))
    lam_hi = max(t - low for t, low in zip(tgt, lo, strict=True))
    if lam_lo > lam_hi:
        lam_lo, lam_hi = lam_hi, lam_lo
    # Expand bracket to be certain the root is enclosed.
    lam_lo = lam_lo - Decimal("10")
    lam_hi = lam_hi + Decimal("10")

    def w_at(lam: Decimal) -> list[Decimal]:
        return [min(max(t - lam, low), high) for t, low, high in zip(tgt, lo, hi, strict=True)]

    for _ in range(180):
        mid = (lam_lo + lam_hi) / Decimal("2")
        s = sum(w_at(mid), ZERO)
        if s > ONE:
            lam_lo = mid
        else:
            lam_hi = mid

    w = [x.quantize(q6) for x in w_at((lam_lo + lam_hi) / Decimal("2"))]
    resid = ONE - sum(w, ZERO)
    for _pass in range(20):
        if resid == 0:
            break
        order = sorted(
            range(n),
            key=lambda i: (w[i] - lo[i]) if resid < 0 else (hi[i] - w[i]),
            reverse=True,
        )
        moved = False
        for idx in order:
            slack = (w[idx] - lo[idx]) if resid < 0 else (hi[idx] - w[idx])
            if slack <= 0:
                continue
            use = min(slack, abs(resid))
            delta = use if resid > 0 else -use
            w[idx] += delta
            resid = ONE - sum(w, ZERO)
            moved = True
            if resid == 0:
                break
        if not moved:
            break

    sum_ok = sum(w, ZERO) == ONE
    bounds_ok = all(
        low - Decimal("0.000001") <= x <= high + Decimal("0.000001")
        for x, low, high in zip(w, lo, hi, strict=True)
    )
    step_ok = step_relaxed or all(
        abs(x - c) <= max_step + Decimal("0.000001") for x, c in zip(w, cur, strict=True)
    )
    if not (sum_ok and bounds_ok and step_ok):
        raise EvolutionPolicyError(
            "WEIGHT_PROJECTION_INTERNAL_INVARIANT",
            "Внутренняя проверка ограничений весов не прошла — отказ от выдачи рекомендации",
        )

    return {
        "weights": [format(x, "f") for x in w],
        "weights_float": [_num_out(x, 6) for x in w],
        "current_weights": [format(c.quantize(q6), "f") for c in cur],
        "deltas": [format(x - c, "f") for x, c in zip(w, cur, strict=True)],
        "deltas_pp": [_num_out((x - c) * Decimal("100"), 4) for x, c in zip(w, cur, strict=True)],
        "max_cap": format(max_cap, "f"),
        "max_step": format(max_step, "f"),
        "sum_exact": format(sum(w, ZERO), "f"),
        "step_relaxed_for_cap_feasibility": step_relaxed,
        "step_relaxed_note_ru": (
            "Исходные веса уже выходят за пределы [0..0.60] (или шаг ±10 п.п. несовместим с суммой 1 и потолком 60%): "
            "на этом переходе жёсткие границы [0..0.60] и сумма = 1 приоритетнее гистерезиса."
            if step_relaxed
            else None
        ),
        "is_advisory_only": True,
        "applied_to_live_trading": False,
    }


def regime_weight_tilt(regime_code: str, strategy_ids: Sequence[str]) -> dict[str, Any]:
    """Regime-dependent soft tilt factors per strategy (in [0.5..1.5]) and total risk scale."""
    trend_ids = {"trio_trend_pullback_5m_v1", "trio_donchian_rvol_5m_v1"}
    reversion_ids = {"trio_bb_rsi_reversion_5m_v1"}
    factors: dict[str, Decimal] = {}
    if regime_code == "TREND_UP" or regime_code == "TREND_DOWN":
        for sid in strategy_ids:
            if sid in trend_ids:
                factors[sid] = Decimal("1.2")
            elif sid in reversion_ids:
                factors[sid] = Decimal("0.8")
            else:
                factors[sid] = Decimal("1.0")
        risk_scale = Decimal("1.0")
        rationale = "Подтверждённый тренд индекса: мягкий перекос к трендовым S1/S2 (1.2) и возвратной S3 (0.8)"
    elif regime_code == "RANGE":
        for sid in strategy_ids:
            if sid in reversion_ids:
                factors[sid] = Decimal("1.2")
            elif sid in trend_ids:
                factors[sid] = Decimal("0.9")
            else:
                factors[sid] = Decimal("1.0")
        risk_scale = Decimal("1.0")
        rationale = "Флэт (ADX ниже порога тренда): перекос к возвратной стратегии S3 (1.2)"
    elif regime_code == "SHOCK":
        for sid in strategy_ids:
            factors[sid] = Decimal("1.0")
        risk_scale = Decimal("0.5")
        rationale = (
            "Высоковолатильный шок: суммарный рисковый бюджет портфеля снижается до 0.5 от нормы"
        )
    else:
        for sid in strategy_ids:
            factors[sid] = Decimal("1.0")
        risk_scale = Decimal("1.0")
        rationale = "Недостаточно данных о режиме: нейтральные множители 1.0 без перекоса"

    raw_w = {sid: factors[sid] for sid in strategy_ids}
    s = sum(raw_w.values(), ZERO)
    target = (
        [raw_w[sid] / s for sid in strategy_ids]
        if s > 0
        else [ONE / Decimal(len(strategy_ids))] * len(strategy_ids)
    )
    return {
        "factors": {k: format(v, "f") for k, v in factors.items()},
        "target_weights": [format(x, "f") for x in target],
        "target_weights_float": [_num_out(x, 6) for x in target],
        "risk_budget_scale": format(risk_scale, "f"),
        "risk_budget_scale_float": _num_out(risk_scale, 2),
        "rationale_ru": rationale,
    }


def _check(
    code: str,
    label_ru: str,
    passed: bool,
    actual: Any,
    required_ru: str,
) -> dict[str, Any]:
    if isinstance(actual, Decimal):
        actual_out: Any = format(actual, "f")
    else:
        actual_out = actual
    return {
        "code": code,
        "label_ru": label_ru,
        "passed": bool(passed),
        "actual": actual_out,
        "required_ru": required_ru,
    }


def evaluate_stage_gate(
    target_stage: str,
    m: Mapping[str, Any],
    *,
    oos_sharpe_min: Decimal = Decimal("1.0"),
    oos_is_ratio_min: Decimal = Decimal("0.5"),
    psr_min: Decimal = Decimal("0.95"),
    dsr_min: Decimal = Decimal("0.95"),
) -> dict[str, Any]:
    if target_stage not in STAGES:
        raise EvolutionPolicyError("UNKNOWN_STAGE", f"Неизвестная стадия {target_stage}")

    checks: list[dict[str, Any]] = []
    combination = "ALL"
    gate_kind = "promotion"
    requires_human = target_stage in ("CANARY", "PROMOTION", "PROBATION", "RETIREMENT")
    extra: dict[str, Any] = {}

    def num(key: str) -> Decimal | None:
        return _dec(m.get(key))

    if target_stage == "IDEA":
        checks.append(
            _check(
                "mechanical_spec",
                "Полная механическая спецификация",
                m.get("spec_complete") is True,
                m.get("spec_complete"),
                "все 9 обязательных полей заполнены с числовыми правилами",
            )
        )
        checks.append(
            _check(
                "cemetery_unique",
                "Не дублирует «Кладбище гипотез»",
                m.get("cemetery_clear") is not False,
                m.get("cemetery_clear"),
                "нет совпадения fingerprint с закрытой неудачей без новых аргументов",
            )
        )
    elif target_stage == "BACKTEST":
        checks.append(
            _check(
                "spec_complete",
                "Механическая спецификация зафиксирована до перебора параметров",
                m.get("spec_complete") is True,
                m.get("spec_complete"),
                "зафиксирована до прогона",
            )
        )
        checks.append(
            _check(
                "hypothesis_registered",
                "Гипотеза зарегистрирована (без подгонки задним числом)",
                m.get("hypothesis_registered") is not False,
                m.get("hypothesis_registered"),
                "гипотеза зарегистрирована",
            )
        )
    elif target_stage == "SHADOW":
        hm = num("history_months")
        it = num("is_trades")
        ot = num("oos_trades")
        is_sr = num("is_sharpe")
        oos_sr = num("oos_sharpe")
        psr = num("psr")
        dsr = num("dsr")
        ratio = num("oos_is_ratio")
        if ratio is None and is_sr is not None and oos_sr is not None and is_sr > 0:
            ratio = oos_sr / is_sr
        checks.extend(
            [
                _check(
                    "history_6m",
                    "Глубина истории 5m",
                    hm is not None and hm >= Decimal("6"),
                    hm,
                    ">= 6 мес. истории (6–12 мес.)",
                ),
                _check(
                    "is_n_50",
                    "Выборка In-Sample",
                    it is not None and it >= 50,
                    it,
                    ">= 50 закрытых циклов IS",
                ),
                _check(
                    "oos_n_50",
                    "Выборка Out-of-Sample",
                    ot is not None and ot >= 50,
                    ot,
                    ">= 50 закрытых циклов OOS (мягкие выводы >= 50)",
                ),
                _check(
                    "is_sharpe_pos",
                    "IS Sharpe строго положителен",
                    is_sr is not None and is_sr > 0,
                    is_sr,
                    "> 0",
                ),
                _check(
                    "oos_sharpe_min",
                    "OOS Sharpe (Quant Gate)",
                    oos_sr is not None and oos_sr >= oos_sharpe_min,
                    oos_sr,
                    f">= {oos_sharpe_min}",
                ),
                _check(
                    "oos_is_ratio",
                    "Отношение OOS/IS Sharpe",
                    ratio is not None and ratio >= oos_is_ratio_min,
                    ratio,
                    f">= {oos_is_ratio_min}",
                ),
                _check(
                    "psr_min",
                    "PSR (вероятность реального SR > 0)",
                    psr is not None and psr >= psr_min,
                    psr,
                    f">= {psr_min}",
                ),
                _check(
                    "dsr_min",
                    "DSR с учётом N_trials",
                    dsr is not None and dsr >= dsr_min,
                    dsr,
                    f">= {dsr_min} с учётом N_trials из experiment_trials",
                ),
                _check(
                    "plateau",
                    "Плато устойчивости параметров",
                    m.get("param_plateau_ok") is True,
                    m.get("param_plateau_ok"),
                    "соседние значения параметров дают близкий результат (проверено скриптом)",
                ),
            ]
        )
    elif target_stage == "CANARY":
        sd = num("shadow_days")
        st = num("shadow_trades")
        dur_or_trades = (sd is not None and sd >= 21) or (st is not None and st >= 60)
        sm = num("planned_size_mult")
        if sm is None:
            sm = Decimal("0.25")
        checks.extend(
            [
                _check(
                    "shadow_duration_or_n",
                    "Срок или число сделок Shadow",
                    dur_or_trades,
                    f"дней={sd if sd is not None else '—'}, сделок={st if st is not None else '—'}",
                    ">= 3 недель (21 дн.) ИЛИ >= 60 сделок (ориентир 3–4 нед. / 60–100 сделок)",
                ),
                _check(
                    "shadow_consistency",
                    "Согласованность Shadow и бэктеста",
                    m.get("shadow_vs_backtest_consistent") is True,
                    m.get("shadow_vs_backtest_consistent"),
                    "логика/исполнение проверены на тех же датах без системного расхождения",
                ),
                _check(
                    "canary_size_mult",
                    "Плановый SizeMult для Canary",
                    Decimal("0.25") <= sm <= Decimal("0.5"),
                    sm,
                    "0.25–0.50 от стандартного риска",
                ),
                _check(
                    "version_tagged",
                    "Разметка сделок Version ID",
                    m.get("version_tagged") is not False,
                    m.get("version_tagged") if m.get("version_tagged") is not None else True,
                    "каждая сделка размечена новым Version ID",
                ),
            ]
        )
        extra["planned_size_mult"] = format(sm, "f")
    elif target_stage == "PROMOTION":
        ct = num("canary_trades")
        cd = num("canary_days")
        cpf = num("canary_pf")
        checks.extend(
            [
                _check(
                    "canary_trades",
                    "Сделок в Canary",
                    ct is not None and ct >= 40,
                    ct,
                    ">= 40 закрытых циклов (окно 40–50)",
                ),
                _check(
                    "canary_days",
                    "Срок Canary",
                    cd is not None and cd >= 14,
                    cd,
                    ">= 14 дней (окно 2–4 недели)",
                ),
                _check(
                    "canary_pf",
                    "PF после комиссий в Canary",
                    cpf is not None and cpf >= Decimal("1.0"),
                    cpf,
                    ">= 1.0 после комиссий",
                ),
            ]
        )
        extra["suggested_initial_weight_range"] = [0.10, 0.15]
        extra["human_decision_required_note_ru"] = (
            "Перевод в активный портфель и начальный вес W = 0.10–0.15 утверждает только оператор."
        )
    elif target_stage == "PROBATION":
        gate_kind = "trigger"
        combination = "ANY"
        wt = num("window_trades")
        exp_r = num("expectancy_r_window")
        pf_w = num("pf_window")
        dd_mult = num("dd_vs_avg_hist_maxdd")
        cond_a = (
            wt is not None
            and wt >= 60
            and ((exp_r is not None and exp_r < 0) or (pf_w is not None and pf_w < 1))
        )
        cond_b = dd_mult is not None and dd_mult >= Decimal("2.5")
        checks.extend(
            [
                _check(
                    "probation_quality_window",
                    "Деградация качества на скользящем окне 60–100 сделок",
                    cond_a,
                    f"окно N={wt if wt is not None else '—'}, ExpR={exp_r if exp_r is not None else '—'}, PF={pf_w if pf_w is not None else '—'}",
                    "N >= 60 И (Expectancy R < 0 ИЛИ PF < 1.0)",
                ),
                _check(
                    "probation_dd_trigger",
                    "Просадка превысила 2.5× исторический средний MaxDD",
                    cond_b,
                    dd_mult,
                    ">= 2.5 × среднего исторического MaxDD из бэктеста",
                ),
            ]
        )
        extra["recommended_weight_mult"] = "0.25"
        extra["probation_note_ru"] = (
            "Стратегия НЕ удаляется мгновенно: рекомендуется снизить вес до 0.25 от нормы и провести аудит режима/шума."
        )
    elif target_stage == "RETIREMENT":
        gate_kind = "trigger"
        wt = num("window_trades_150_200")
        wm = num("window_months")
        pf_r = num("pf_retire_window")
        exp_r = num("expectancy_retire")
        sample_ok = (wt is not None and wt >= 150) or (wm is not None and wm >= 3)
        checks.extend(
            [
                _check(
                    "retire_sample_window",
                    "Окно выборки для вывода",
                    sample_ok,
                    f"сделок={wt if wt is not None else '—'}, мес.={wm if wm is not None else '—'}",
                    ">= 150 сделок (окно 150–200) ИЛИ >= 3 месяцев",
                ),
                _check(
                    "retire_pf",
                    "PF на окне вывода",
                    pf_r is not None and pf_r < Decimal("1.1"),
                    pf_r,
                    "< 1.1 после всех попыток адаптации",
                ),
                _check(
                    "retire_exp",
                    "Expectancy на окне вывода",
                    exp_r is not None and exp_r <= 0,
                    exp_r,
                    "<= 0",
                ),
            ]
        )

    if combination == "ALL":
        all_passed = all(c["passed"] for c in checks)
    else:
        all_passed = any(c["passed"] for c in checks)

    failing = [c for c in checks if not c["passed"]]
    return {
        "target_stage": target_stage,
        "target_stage_label_ru": STAGE_LABELS_RU[target_stage],
        "gate_kind": gate_kind,
        "combination": combination,
        "combination_ru": "все условия обязательны"
        if combination == "ALL"
        else "достаточно одного из условий-триггеров",
        "all_passed": all_passed,
        "requires_human": requires_human,
        "checks": checks,
        "failed_checks_count": len(failing),
        **extra,
    }


def evaluate_hard_kill_switch(
    *,
    day_drawdown_pct: Decimal | None = None,
    dd_vs_hist_maxdd: Decimal | None = None,
    program_error: bool = False,
    risk_limit_breach: bool = False,
    abnormal_slippage_costs: bool = False,
) -> dict[str, Any]:
    reasons: list[str] = []
    if program_error:
        reasons.append("Программный сбой контура")
    if risk_limit_breach:
        reasons.append("Нарушение риск-лимитов")
    if abnormal_slippage_costs:
        reasons.append("Нетипичное проскальзывание или издержки")
    if day_drawdown_pct is not None and day_drawdown_pct > Decimal("2.5"):
        reasons.append(f"Просадка версии за день {day_drawdown_pct:.2f}% > 2.5% эквити")
    if dd_vs_hist_maxdd is not None and dd_vs_hist_maxdd > Decimal("1.5"):
        reasons.append(f"Превышение исторического MaxDD в {dd_vs_hist_maxdd:.2f} раза (> 1.5×)")
    return {
        "triggered": bool(reasons),
        "reasons": reasons,
        "action": "HARD_KILL_SWITCH_IMMEDIATE" if reasons else "NONE",
        "auto_applied_to_trading": False,
        "note_ru": "Сигнал мгновенного отката по §7.6; применение к торговле выполняется штатным kill-switch/оператором, не этим расчётом.",
    }


def evaluate_quality_rollback(
    *,
    n_trades_new: int,
    n_trades_control: int,
    pf_new: Decimal | None,
    prob_new_worse: float | None,
    min_n: int = 50,
    prob_threshold: float = 0.85,
) -> dict[str, Any]:
    n_eff = min(int(n_trades_new), int(n_trades_control))
    if n_eff < min_n:
        return {
            "verdict": "INSUFFICIENT_DATA",
            "verdict_ru": "Недостаточно данных, продолжаем наблюдение",
            "rollback_recommended": False,
            "n_new": n_trades_new,
            "n_control": n_trades_control,
            "required_n": min_n,
            "pf_new": _num_out(pf_new),
            "prob_new_worse": prob_new_worse,
            "auto_applied_to_trading": False,
        }
    pf_bad = pf_new is not None and pf_new < ONE
    prob_bad = prob_new_worse is not None and prob_new_worse >= prob_threshold
    rec = pf_bad and prob_bad
    return {
        "verdict": "QUALITY_ROLLBACK_RECOMMENDED" if rec else "CONTINUE_OBSERVATION",
        "verdict_ru": (
            "Новая версия статистически устойчиво проигрывает контролю — рекомендован откат (решение человека)"
            if rec
            else "Продолжать наблюдение: условия доказанного проигрыша контролю не выполнены"
        ),
        "rollback_recommended": rec,
        "n_new": n_trades_new,
        "n_control": n_trades_control,
        "required_n": min_n,
        "pf_new": _num_out(pf_new),
        "prob_new_worse": prob_new_worse,
        "prob_threshold": prob_threshold,
        "auto_applied_to_trading": False,
    }


def validate_change_budget(
    *,
    kind: str,
    target_strategy_id: str,
    diff: Mapping[str, Any],
    changed_param_keys_today: Sequence[str],
    active_pending_count_for_strategy: int,
    active_new_ideas_count: int = 0,
    is_new_candidate: bool = False,
    candidate_stage: str | None = None,
) -> None:
    if kind not in PROPOSAL_KINDS:
        raise EvolutionPolicyError("UNKNOWN_PROPOSAL_KIND", f"Неизвестный тип заявки {kind}")
    if not target_strategy_id or not target_strategy_id.strip():
        raise EvolutionPolicyError("TARGET_STRATEGY_REQUIRED", "Не указан ID стратегии/портфеля")

    if kind == "param_change":
        if not diff:
            raise EvolutionPolicyError(
                "CHANGE_DIFF_EMPTY", "Diff параметров пуст — нечего изменять"
            )
        if len(diff) > 3:
            raise EvolutionPolicyError(
                "CHANGE_BUDGET_TOO_MANY_PARAMS",
                f"В одной заявке меняется {len(diff)} параметров — максимум 3 (Change Budget, рекомендуется 1).",
            )
        all_day_keys = set(changed_param_keys_today) | {str(k) for k in diff}
        if len(all_day_keys) > 3:
            raise EvolutionPolicyError(
                "CHANGE_BUDGET_DAILY_LIMIT",
                "Change Budget: максимум 3 различных параметра на стратегию в день (§5 шаг 4).",
                {"keys_today_plus_new": sorted(all_day_keys)},
            )

    if active_pending_count_for_strategy >= 1:
        raise EvolutionPolicyError(
            "ONE_ACTIVE_CHANGE_PER_VERSION",
            "По этой стратегии уже есть активная заявка, ожидающая решения: одновременно допускается не более одного активного изменения на версию (§5 шаг 4).",
        )

    if (
        is_new_candidate
        and (candidate_stage is None or candidate_stage in ACTIVE_DEV_STAGES)
        and active_new_ideas_count >= 3
    ):
        raise EvolutionPolicyError(
            "PIPELINE_ACTIVE_LIMIT_REACHED",
            "Одновременно в активной разработке/испытаниях может быть не более 3 новых стратегий (§3). Сначала доведите или закройте текущих кандидатов.",
            {"active_new_ideas": active_new_ideas_count},
        )


def validate_mechanical_spec(spec: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    for key, label_ru, min_len, need_digit in SPEC_REQUIRED_FIELDS:
        raw = spec.get(key)
        txt = str(raw).strip() if raw is not None else ""
        if len(txt) < min_len:
            errors.append(
                f"{label_ru}: слишком коротко ({len(txt)} симв., нужно >= {min_len}) — требуется механическая спецификация, а не общая фраза"
            )
            continue
        low = txt.lower()
        for bad in _VAGUE_PHRASES:
            if bad in low:
                errors.append(
                    f"{label_ru}: запрещённая умозрительная формулировка «{bad}» — укажите точное механическое правило"
                )
                break
        if need_digit and not any(ch.isdigit() for ch in txt):
            errors.append(
                f"{label_ru}: в механическом правиле должны быть конкретные числовые параметры (пороги/окна/множители)"
            )
    tf = str(spec.get("timeframe") or "").strip()
    if tf and tf not in ("1m", "5m", "10m", "15m", "30m", "1h", "1d"):
        errors.append(
            f"Таймфрейм '{tf}' не поддерживается стандартным контуром (ожидается 5m/15m/1d и т.п.)"
        )
    return errors
