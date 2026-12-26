"""PostMortemAgent (Phase 2): produces bounded experiment hypotheses, never orders or limit edits.

Hard boundaries:
- Output schema is `extra='forbid'`: keys like `action`, `side`, `order`, `n_trials`, `is_lockbox`,
  `split`, `approved`, `risk_limits` cause immediate schema rejection.
- Only strategy parameter names present in caller-provided `allowed_param_ranges` and inside their
  numeric [min, max] bounds (and integer-only when flagged) are accepted. Parameter names containing
  risk/leverage/margin/short/session/n_trials/lockbox substrings are blocked even if a buggy caller
  accidentally included them in ranges.
- Hypotheses never open lockbox and never modify production code/risk_limits. Registration into
  `experiment_trials` (counting into n_trials via existing `run_registered_experiment`) is done ONLY
  by the trusted research service outside this package.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from moex_agent.agents.security import wrap_untrusted_text

_SUFFIX_RE = re.compile(r"^[a-z0-9][a-z0-9_]{2,39}$")
_PARAM_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_FORBIDDEN_PARAM_SUBSTRINGS = (
    "risk",
    "kill",
    "leverage",
    "margin",
    "short",
    "limit_up",
    "limit_down",
    "n_trials",
    "lockbox",
    "trading_env",
    "autonomy",
    "gross_",
    "max_pos",
)


class PostMortemError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ParamRange:
    min_value: Decimal
    max_value: Decimal
    integer_only: bool = True

    def __post_init__(self) -> None:
        if self.min_value > self.max_value:
            raise PostMortemError("PARAM_RANGE_INVALID")


class PostMortemPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed_param_ranges: Mapping[str, tuple[Decimal, Decimal, bool]]
    max_hypotheses: int = Field(default=3, ge=1, le=10)

    def model_post_init(self, __context: Any) -> None:
        for name in self.allowed_param_ranges:
            validate_param_name_allowed(name)


class PostMortemItemPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str = Field(min_length=3, max_length=120)
    hypothesis: str = Field(min_length=10, max_length=1000)
    experiment_family_suffix: str = Field(min_length=3, max_length=40)
    params: dict[str, Decimal] = Field(min_length=1, max_length=8)
    expected_metric: Literal["sharpe_oos", "max_drawdown_pct", "tca_bps"]
    direction: Literal["increase", "decrease"]


class PostMortemPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    hypotheses: list[PostMortemItemPayload] = Field(min_length=1, max_length=10)


def validate_param_name_allowed(name: str) -> None:
    if not _PARAM_NAME_RE.fullmatch(name):
        raise PostMortemError("PARAM_NAME_INVALID", name)
    lowered = name.lower()
    for bad in _FORBIDDEN_PARAM_SUBSTRINGS:
        if bad in lowered:
            raise PostMortemError("PARAM_FORBIDDEN_RISK_OR_SYSTEM_SCOPE", name)


def parse_and_verify_postmortem(
    raw_output: str | Mapping[str, Any], *, policy: PostMortemPolicy
) -> list[PostMortemItemPayload]:
    if isinstance(raw_output, str):
        try:
            data = json.loads(raw_output)
        except json.JSONDecodeError as exc:
            raise PostMortemError("POSTMORTEM_JSON_INVALID") from exc
    else:
        data = dict(raw_output)
    if not isinstance(data, dict):
        raise PostMortemError("POSTMORTEM_JSON_NOT_OBJECT")
    try:
        payload = PostMortemPayload.model_validate(data)
    except ValidationError as exc:
        raise PostMortemError("POSTMORTEM_SCHEMA_INVALID") from exc

    items = payload.hypotheses
    if len(items) > policy.max_hypotheses:
        raise PostMortemError("POSTMORTEM_TOO_MANY_HYPOTHESES")

    for h in items:
        if not _SUFFIX_RE.fullmatch(h.experiment_family_suffix):
            raise PostMortemError("EXPERIMENT_SUFFIX_INVALID", h.experiment_family_suffix)
        for pname, pval in h.params.items():
            validate_param_name_allowed(pname)
            rng_raw = policy.allowed_param_ranges.get(pname)
            if rng_raw is None:
                raise PostMortemError("PARAM_NOT_IN_WHITELIST", pname)
            lo, hi, is_int = rng_raw
            if is_int and pval != pval.to_integral_value():
                raise PostMortemError("PARAM_MUST_BE_INTEGER", pname)
            try:
                p_dec = Decimal(pval)
            except InvalidOperation as exc:
                raise PostMortemError("PARAM_VALUE_INVALID", pname) from exc
            if p_dec < lo or p_dec > hi:
                raise PostMortemError("PARAM_OUT_OF_RANGE", f"{pname}={p_dec} outside [{lo}, {hi}]")
    return list(items)


def build_postmortem_prompt(
    *,
    metrics_text: str,
    observed_failures: Sequence[str],
    policy: PostMortemPolicy,
) -> list[dict[str, str]]:
    if not policy.allowed_param_ranges:
        raise PostMortemError("PARAM_WHITELIST_EMPTY")
    allowed_lines = [
        f"- {k}: min={format(v[0], 'f')}, max={format(v[1], 'f')}, integer_only={v[2]}"
        for k, v in sorted(policy.allowed_param_ranges.items())
    ]
    system_prompt = (
        "Ты PostMortemAgent исследовательского контура. Предложи проверяемые гипотезы эксперимента "
        "ТОЛЬКО по разрешённым параметрам стратегии ниже. Не предлагай изменений риск-лимитов, плеча, "
        "шорта, размера капитала, числа триалов n_trials или открытия lockbox. Верни СТРОГО JSON-объект "
        "с ключом hypotheses (массив из 1.."
        f"{policy.max_hypotheses} объектов). Поля каждого объекта: title, hypothesis, "
        "experiment_family_suffix (латиница a-z, 0-9 и _, начиная с буквы/цифры, 3..40 символов), "
        "params (объект name->number только из разрешённого списка), expected_metric "
        "(sharpe_oos|max_drawdown_pct|tca_bps), direction (increase|decrease). Другие поля запрещены."
    )
    user_parts = [
        "Разрешённые параметры и диапазоны:\n" + "\n".join(allowed_lines),
        "Сводка метрик периода (доверенный числовой блок):\n" + metrics_text,
    ]
    for code in observed_failures[:20]:
        user_parts.append(
            "Наблюдённый код отказа/инцидента (недоверенные данные):\n"
            + wrap_untrusted_text(code, max_chars=2000)
        )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]


class PostMortemAgent:
    def __init__(self, llm_complete: Callable[[list[dict[str, str]]], Awaitable[str]]) -> None:
        self._llm_complete = llm_complete

    async def propose(
        self,
        *,
        metrics_text: str,
        observed_failures: Sequence[str],
        policy: PostMortemPolicy,
    ) -> list[PostMortemItemPayload]:
        messages = build_postmortem_prompt(
            metrics_text=metrics_text,
            observed_failures=observed_failures,
            policy=policy,
        )
        raw = await self._llm_complete(messages)
        return parse_and_verify_postmortem(raw, policy=policy)
