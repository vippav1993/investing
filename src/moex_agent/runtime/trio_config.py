"""Runtime parameter config for trio strategies and proposal deployment planning (pure, no DB/broker).

Live trio orchestrator reads `config/trio_runtime_params.json` ONLY at startup (prepare()):
- missing file -> default parameters with baseline code_version `sandbox-trio-v2`;
- present file -> strict Pydantic validation; any unknown strategy key, unknown param name,
  invalid value range or bad code_version raises TrioRuntimeConfigError (startup fails closed,
  never silently trades wrong rules).
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from moex_agent.core.audit import canonical_sha256
from moex_agent.strategies.protocol import BarStrategy
from moex_agent.strategies.top100_trio import (
    TRIO_STRATEGY_IDS,
    BollingerRsiParams,
    BollingerRsiReversionStrategy,
    DonchianRvolBreakoutStrategy,
    DonchianRvolParams,
    TrendPullbackParams,
    TrendPullbackStrategy,
)

DEFAULT_BASELINE_CODE_VERSION = "sandbox-trio-v2"


class TrioRuntimeConfigError(ValueError):
    def __init__(self, code: str, message_ru: str) -> None:
        super().__init__(f"{code}: {message_ru}")
        self.code = code
        self.message_ru = message_ru


class TrioStrategyRuntimeEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code_version: str = Field(min_length=7, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)

    @field_validator("code_version")
    @classmethod
    def _code_version_clean(cls, v: str) -> str:
        s = v.strip()
        if len(s) < 7 or len(s) > 64 or any(ch.isspace() for ch in s):
            raise ValueError("code_version must be 7..64 non-space characters")
        return s


class TrioRuntimeParamsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_name: Literal["trio_runtime_params_v1"] = Field(
        default="trio_runtime_params_v1", alias="schema"
    )
    strategies: dict[str, TrioStrategyRuntimeEntry]

    @model_validator(mode="after")
    def _all_three_strategies_required(self) -> Self:
        missing = [sid for sid in TRIO_STRATEGY_IDS if sid not in self.strategies]
        unknown = [k for k in self.strategies if k not in TRIO_STRATEGY_IDS]
        if missing or unknown:
            raise ValueError(f"strategies keys mismatch (missing={missing}, unknown={unknown})")
        return self


def baseline_trio_runtime_config(
    code_version: str = DEFAULT_BASELINE_CODE_VERSION,
) -> TrioRuntimeParamsConfig:
    return TrioRuntimeParamsConfig.model_validate(
        {
            "schema": "trio_runtime_params_v1",
            "strategies": {
                sid: {"code_version": code_version, "params": {}} for sid in TRIO_STRATEGY_IDS
            },
        }
    )


def parse_trio_runtime_config(raw: Any) -> TrioRuntimeParamsConfig:
    try:
        return TrioRuntimeParamsConfig.model_validate(raw)
    except ValidationError as exc:
        raise TrioRuntimeConfigError(
            "TRIO_RUNTIME_CONFIG_INVALID", f"Некорректный trio_runtime_params.json: {exc}"
        ) from exc


def load_trio_runtime_config(path: Path | None) -> TrioRuntimeParamsConfig:
    if path is None or not path.is_file():
        return baseline_trio_runtime_config()
    import json

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise TrioRuntimeConfigError(
            "TRIO_RUNTIME_CONFIG_JSON_INVALID", f"Не удалось прочитать JSON {path}: {exc}"
        ) from exc
    return parse_trio_runtime_config(raw)


def _default_params_and_cls(strategy_id: str) -> tuple[Any, type[Any]]:
    if strategy_id == TRIO_STRATEGY_IDS[0]:
        return TrendPullbackParams(), TrendPullbackParams
    if strategy_id == TRIO_STRATEGY_IDS[1]:
        return DonchianRvolParams(), DonchianRvolParams
    if strategy_id == TRIO_STRATEGY_IDS[2]:
        return BollingerRsiParams(), BollingerRsiParams
    raise TrioRuntimeConfigError(
        "UNKNOWN_TRIO_STRATEGY", f"Неизвестный strategy_id трио: {strategy_id}"
    )


def validate_merged_trio_params(strategy_id: str, overrides: Mapping[str, Any]) -> Any:
    _defaults, cls = _default_params_and_cls(strategy_id)
    merged = {**_defaults.model_dump(mode="python"), **dict(overrides)}
    try:
        return cls.model_validate(merged)
    except ValidationError as exc:
        raise TrioRuntimeConfigError(
            "TRIO_PARAMS_INVALID",
            f"Параметры стратегии {strategy_id} не прошли проверку схемы/диапазонов: {exc}",
        ) from exc


def _strategy_from_params(strategy_id: str, params_model: Any) -> BarStrategy:
    if strategy_id == TRIO_STRATEGY_IDS[0]:
        return TrendPullbackStrategy(params_model)
    if strategy_id == TRIO_STRATEGY_IDS[1]:
        return DonchianRvolBreakoutStrategy(params_model)
    if strategy_id == TRIO_STRATEGY_IDS[2]:
        return BollingerRsiReversionStrategy(params_model)
    raise TrioRuntimeConfigError("UNKNOWN_TRIO_STRATEGY", f"Неизвестный strategy_id: {strategy_id}")


def compute_deployed_config_sha256(strategy_id: str, code_version: str, params_model: Any) -> str:
    params_json = params_model.model_dump(mode="json")
    return canonical_sha256(
        {"strategy_id": strategy_id, "code_version": code_version, "params": params_json}
    )


def build_trio_strategy_with_runtime(
    strategy_id: str, cfg: TrioRuntimeParamsConfig
) -> tuple[BarStrategy, dict[str, Any]]:
    entry = cfg.strategies[strategy_id]
    params_model = validate_merged_trio_params(strategy_id, entry.params)
    strat = _strategy_from_params(strategy_id, params_model)
    info = {
        "code_version": entry.code_version,
        "override_keys": sorted(entry.params.keys()),
        "params_sha256": canonical_sha256(params_model.model_dump(mode="json")),
    }
    return strat, info


def plan_param_change_from_proposal(proposal: Mapping[str, Any]) -> dict[str, Any]:
    """Pure validation & deployment plan for a human-approved `param_change` proposal dict.

    Never mutates proposal, files, DB or running processes. Raises TrioRuntimeConfigError on refusal.
    """
    if str(proposal.get("kind") or "") != "param_change":
        raise TrioRuntimeConfigError(
            "PROPOSAL_KIND_NOT_PARAM_CHANGE",
            "Внедрение параметров поддерживает только заявки kind='param_change'.",
        )
    sid = str(proposal.get("target_strategy_id") or "")
    if sid not in TRIO_STRATEGY_IDS:
        raise TrioRuntimeConfigError(
            "PROPOSAL_UNKNOWN_STRATEGY", f"Стратегия {sid} не входит в трио боевого контура."
        )
    status = str(proposal.get("status") or "")
    if status != "APPROVED_SANDBOX":
        raise TrioRuntimeConfigError(
            "PROPOSAL_NOT_APPROVED_SANDBOX",
            f"Внедрять можно только заявку со статусом APPROVED_SANDBOX (одобрена человеком к песочнице). Сейчас: {status or 'нет'}.",
        )
    raw_diff = proposal.get("diff")
    if not isinstance(raw_diff, Mapping) or not raw_diff:
        raise TrioRuntimeConfigError(
            "PROPOSAL_DIFF_EMPTY", "В заявке пустой diff — нечего внедрять."
        )
    overrides = dict(raw_diff)
    params_model = validate_merged_trio_params(sid, overrides)
    code_version = str(proposal.get("proposed_version_id") or "").strip()
    if len(code_version) < 7 or len(code_version) > 64 or any(ch.isspace() for ch in code_version):
        raise TrioRuntimeConfigError(
            "PROPOSAL_VERSION_INVALID",
            f"proposed_version_id должен быть 7..64 символа без пробелов (сейчас: {code_version!r}).",
        )
    config_sha256 = compute_deployed_config_sha256(sid, code_version, params_model)
    dep = proposal.get("deployment")
    already_deployed_same = bool(
        isinstance(dep, Mapping)
        and dep.get("deployment_mode") == "SANDBOX"
        and str(dep.get("deployed_version_id") or "") == code_version
        and str(dep.get("config_sha256") or "") == config_sha256
    )
    return {
        "proposal_id": str(proposal.get("proposal_id") or ""),
        "strategy_id": sid,
        "code_version": code_version,
        "diff": overrides,
        "changed_keys": sorted(str(k) for k in overrides),
        "config_sha256": config_sha256,
        "params_sha256": canonical_sha256(params_model.model_dump(mode="json")),
        "already_deployed_same": already_deployed_same,
    }
