from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from moex_agent.core.audit import canonical_sha256
from moex_agent.core.enums import SessionProfileName
from moex_agent.core.time import UtcDatetime


class LimitsConfigError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class LimitsWeakeningForbiddenError(LimitsConfigError):
    def __init__(self, changed_paths: list[str]) -> None:
        super().__init__(
            "LIMIT_WEAKENING_REQUIRES_HUMAN_ADR",
            f"Weakening/unclassified risk parameter changes require human ADR approval: {changed_paths}",
        )
        self.changed_paths = changed_paths


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VersionedLimitsModel(_StrictModel):
    version: int = Field(ge=1)
    notes: str | None = None


class SessionProfileLimits(_StrictModel):
    max_quote_age_ms: int = Field(gt=0)
    max_session_volume_participation: Decimal = Field(gt=0, le=1)
    max_spread_bps: Decimal = Field(gt=0)
    max_slippage_bps: Decimal = Field(ge=0)


class StressLimits(_StrictModel):
    equity_gap_1: Decimal = Field(default=Decimal("-0.10"), lt=0, gt=-1)
    equity_gap_2: Decimal = Field(default=Decimal("-0.20"), lt=0, gt=-1)
    ofz_rate_shock_bp: Decimal = Field(default=Decimal("300"), gt=0)
    liquidity_participation_factor: Decimal = Field(default=Decimal("0.3"), gt=0, le=1)
    go_stress_mult_min: Decimal = Field(default=Decimal("1.5"), ge=1)
    go_stress_mult_max: Decimal = Field(default=Decimal("2.0"), ge=1)

    @model_validator(mode="after")
    def check_ordering(self) -> Self:
        if self.go_stress_mult_min > self.go_stress_mult_max:
            raise ValueError("go_stress_mult_min must be <= go_stress_mult_max")
        if self.equity_gap_2 > self.equity_gap_1:
            raise ValueError("equity_gap_2 (severe shock) must be <= equity_gap_1")
        return self


class VarLimits(_StrictModel):
    ewma_lambda: Decimal = Field(default=Decimal("0.94"), gt=0, lt=1)
    confidence_levels: list[Decimal] = Field(
        default_factory=lambda: [Decimal("0.95"), Decimal("0.99")]
    )
    horizon_days: int = Field(default=1, gt=0)
    min_window_days: int = Field(default=250, ge=250)


class LlmLimits(_StrictModel):
    monthly_budget_rub: Decimal = Field(default=Decimal("3000"), gt=0)
    max_signals_per_hour: int = Field(default=6, gt=0)
    max_portfolio_risk_share: Decimal = Field(default=Decimal("0.25"), gt=0, le=1)
    llm_short_allowed: Literal[False] = False


class RpcDeadlines(_StrictModel):
    """ms deadlines; ref: investAPI src/docs/deadlines.md (verified 2026-12-24).

    ReplaceOrder and GetOperationsByCursor are absent from deadlines.md -> conservative 1500 ms
    placeholders marked TODO(VERIFY_API) for live measurement in Phase 1.
    """

    post_order_ms: int = Field(default=1500, ge=100)
    cancel_order_ms: int = Field(default=1500, ge=100)
    replace_order_ms: int = Field(default=1500, ge=100)
    get_order_state_ms: int = Field(default=300, ge=50)
    get_orders_ms: int = Field(default=500, ge=50)
    get_accounts_ms: int = Field(default=300, ge=50)
    get_margin_attributes_ms: int = Field(default=300, ge=50)
    get_positions_ms: int = Field(default=1000, ge=100)
    get_operations_by_cursor_ms: int = Field(default=1500, ge=100)
    trading_schedules_ms: int = Field(default=300, ge=50)


class BrokerApiQuotas(_StrictModel):
    """20-30% safety headroom below verified limits.md quotas (verified_at stored below)."""

    api_docs_verified_at: date = date(2026, 12, 24)
    max_ip_requests_per_second: Decimal = Field(default=Decimal("35"), gt=0)
    max_orders_service_unary_per_minute: int = Field(default=70, gt=0)
    max_marketdata_unary_per_minute: int = Field(default=420, gt=0)
    max_instruments_unary_per_minute: int = Field(default=140, gt=0)
    max_users_unary_per_minute: int = Field(default=70, gt=0)
    max_operations_unary_per_minute: int = Field(default=140, gt=0)
    max_operations_reports_per_minute: int = Field(default=4, gt=0)
    max_stoporders_unary_per_minute: int = Field(default=35, gt=0)
    max_marketdata_subscriptions_per_stream: int = Field(default=210, gt=0)
    max_marketdata_streams: int = Field(default=11, gt=0)
    max_orders_streams_per_method: int = Field(default=7, gt=0)
    max_operations_streams_per_method: int = Field(default=1, gt=0)


class RiskLimits(VersionedLimitsModel):
    """Risk limits in versioned YAML. Absolute capital is optional and None by default."""

    capital_rub: Decimal | None = Field(default=None, gt=0)
    max_dd_kill: Decimal = Field(default=Decimal("0.10"), gt=0, lt=1)
    max_dd_warn: Decimal = Field(default=Decimal("0.07"), gt=0, lt=1)
    max_daily_loss: Decimal = Field(default=Decimal("0.02"), gt=0, lt=1)
    risk_per_trade_max: Decimal = Field(default=Decimal("0.0075"), gt=0, lt=1)
    gross_leverage_max: Decimal = Field(default=Decimal("1.0"), gt=0, le=Decimal("1.0"))
    max_ticker: Decimal = Field(default=Decimal("0.10"), gt=0, le=1)
    max_sector: Decimal = Field(default=Decimal("0.25"), gt=0, le=1)
    min_free_cash: Decimal = Field(default=Decimal("0.20"), gt=0, lt=1)
    max_go_usage: Decimal = Field(default=Decimal("0.30"), gt=0, le=1)
    max_order_notional: Decimal = Field(default=Decimal("0.05"), gt=0, le=1)
    max_session_volume_participation: Decimal = Field(default=Decimal("0.05"), gt=0, le=1)
    risk_rate_stress_mult: Decimal = Field(default=Decimal("1.5"), ge=1)
    min_margin_buffer_mult: Decimal = Field(default=Decimal("1.5"), gt=1)
    margin_warn_extra_buffer_ratio: Decimal = Field(default=Decimal("0.5"), ge=0)
    # Deliberately None until verified against broker margin help docs (never guessed):
    # https://www.tbank.ru/invest/help/brokerage/account/margin/about/
    broker_force_close_sufficiency_ratio: Decimal | None = Field(default=None, gt=0)
    short_enabled: bool = False
    max_abs_net_exposure: Decimal = Field(default=Decimal("1.0"), gt=0, le=Decimal("1.0"))
    max_abs_beta_to_index: Decimal = Field(default=Decimal("1.2"), gt=0)
    signal_cooldown_seconds: int = Field(default=300, ge=0)
    max_price_deviation_bps: Decimal = Field(default=Decimal("50"), gt=0)
    max_reject_streak: int = Field(default=5, ge=1)
    ntp_max_offset_ms: int = Field(default=100, ge=1)
    order_path_latency_budget_ms: int = Field(default=1000, ge=1)
    risk_check_p99_budget_ms: int = Field(default=5, gt=0)
    reconcile_cash_tolerance_rub: Decimal = Field(default=Decimal("0.01"), ge=0)
    reconcile_position_tolerance_lots: int = Field(default=0, ge=0)
    reconcile_interval_minutes: int = Field(default=5, ge=1)
    kill_switch_tech_reset_cooldown_minutes: int = Field(default=15, ge=15)
    stress: StressLimits = Field(default_factory=StressLimits)
    var: VarLimits = Field(default_factory=VarLimits)
    llm: LlmLimits = Field(default_factory=LlmLimits)
    rpc_deadlines: RpcDeadlines = Field(default_factory=RpcDeadlines)
    quotas: BrokerApiQuotas = Field(default_factory=BrokerApiQuotas)
    session_profiles: dict[SessionProfileName, SessionProfileLimits]

    @model_validator(mode="after")
    def check_cross_limits(self) -> Self:
        if self.max_dd_warn >= self.max_dd_kill:
            raise ValueError("max_dd_warn must be strictly less than max_dd_kill")
        if self.max_daily_loss >= self.max_dd_kill:
            raise ValueError("max_daily_loss must be < max_dd_kill")
        required_profiles = set(SessionProfileName)
        if set(self.session_profiles) != required_profiles:
            raise ValueError("session_profiles must define morning, main, evening, weekend")
        return self


class QuantGateThresholds(VersionedLimitsModel):
    """Spec §4 quant gate. IS<=0 is structurally REJECTED; n_trials only from experiment_trials."""

    is_sharpe_strictly_positive: Literal[True] = True
    oos_sharpe_min: Decimal = Field(default=Decimal("1.0"), gt=0)
    oos_is_ratio_min: Decimal = Field(default=Decimal("0.5"), gt=0, le=1)
    psr_min: Decimal = Field(default=Decimal("0.95"), gt=0, lt=1)
    dsr_min: Decimal = Field(default=Decimal("0.95"), gt=0, lt=1)
    lockbox_months_min: int = Field(default=6, ge=6)
    lockbox_months_max: int = Field(default=12, ge=6, le=12)
    embargo_at_least_horizon: Literal[True] = True
    n_trials_source: Literal["experiment_trials"] = "experiment_trials"

    @model_validator(mode="after")
    def check_lockbox(self) -> Self:
        if self.lockbox_months_min > self.lockbox_months_max:
            raise ValueError("lockbox_months_min must be <= lockbox_months_max")
        return self


class HumanAdrApproval(_StrictModel):
    adr_id: str = Field(pattern=r"^ADR-[0-9]{4}$")
    approved_by: str = Field(min_length=1)
    approved_at: UtcDatetime
    reason: str = Field(min_length=1)


def _default_session_profiles() -> dict[SessionProfileName, SessionProfileLimits]:
    return {
        SessionProfileName.MORNING: SessionProfileLimits(
            max_quote_age_ms=2000,
            max_session_volume_participation=Decimal("0.02"),
            max_spread_bps=Decimal("80"),
            max_slippage_bps=Decimal("40"),
        ),
        SessionProfileName.MAIN: SessionProfileLimits(
            max_quote_age_ms=1000,
            max_session_volume_participation=Decimal("0.05"),
            max_spread_bps=Decimal("50"),
            max_slippage_bps=Decimal("25"),
        ),
        SessionProfileName.EVENING: SessionProfileLimits(
            max_quote_age_ms=2000,
            max_session_volume_participation=Decimal("0.02"),
            max_spread_bps=Decimal("80"),
            max_slippage_bps=Decimal("40"),
        ),
        SessionProfileName.WEEKEND: SessionProfileLimits(
            max_quote_age_ms=3000,
            max_session_volume_participation=Decimal("0.01"),
            max_spread_bps=Decimal("150"),
            max_slippage_bps=Decimal("60"),
        ),
    }


def default_risk_limits() -> RiskLimits:
    return RiskLimits(version=1, session_profiles=_default_session_profiles())


def load_risk_limits(path: Path) -> RiskLimits:
    raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise LimitsConfigError("LIMITS_YAML_INVALID", "YAML root must be a mapping")
    return RiskLimits.model_validate(raw)


def load_quant_gate_thresholds(path: Path) -> QuantGateThresholds:
    raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise LimitsConfigError("QUANT_GATE_YAML_INVALID", "YAML root must be a mapping")
    return QuantGateThresholds.model_validate(raw)


def compute_limits_sha256(limits: VersionedLimitsModel) -> str:
    return canonical_sha256(limits.model_dump(mode="json"))


def _flatten_leaves(data: Mapping[Any, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in data.items():
        key_str = key.value if isinstance(key, Enum) else str(key)
        path = f"{prefix}.{key_str}" if prefix else key_str
        if isinstance(value, Mapping):
            out.update(_flatten_leaves(value, path))
        else:
            out[path] = value
    return out


_METADATA_KEYS = frozenset({"version", "notes", "api_docs_verified_at"})


def _is_tightening(path: str, old: Any, new: Any) -> bool | None:
    """True = provably stricter; False = loosening; None = unclassified (requires human ADR)."""
    if isinstance(old, bool) and isinstance(new, bool):
        if old is True and new is False:
            return True
        if old is False and new is True:
            return False
        return None
    if isinstance(old, Decimal) and isinstance(new, Decimal):
        leaf = path.rsplit(".", 1)[-1]
        if leaf.startswith("max_") or path.endswith("_max") or leaf == "risk_per_trade_max":
            return new < old
        if leaf.startswith("min_") or path.endswith("_min"):
            return new > old
        if path.startswith("stress.equity_gap"):
            return new < old
        if path.startswith("stress.go_stress_mult"):
            return new > old
        if path.startswith("stress.liquidity_participation_factor"):
            return new < old
        if path == "stress.ofz_rate_shock_bp" or path == "risk_rate_stress_mult":
            return new > old
        if path.startswith("rpc_deadlines."):
            return new < old
        if path.startswith("reconcile_cash_tolerance_rub"):
            return new < old
        return None
    if isinstance(old, int) and isinstance(new, int):
        leaf = path.rsplit(".", 1)[-1]
        if path.startswith("rpc_deadlines.") or path.startswith("quotas.max_"):
            return new < old
        if path in ("signal_cooldown_seconds", "kill_switch_tech_reset_cooldown_minutes"):
            return new > old
        if leaf.startswith("max_") or path.endswith("_max"):
            return new < old
        if leaf.startswith("min_") or path.endswith("_min"):
            return new > old
        if path in ("risk_check_p99_budget_ms", "ntp_max_offset_ms", "reconcile_interval_minutes"):
            return new < old
    return None


def assert_config_change_permitted(
    old: VersionedLimitsModel,
    new: VersionedLimitsModel,
    *,
    human_approval: HumanAdrApproval | None = None,
) -> str:
    """Return audit actor string for an allowed change; raise if weakening without human ADR.

    Pydantic hard floors (`extra="forbid"`, Literal guards, `gross_leverage_max <= 1`, `ge=15` cooldown
    etc.) are enforced BEFORE this function and cannot be bypassed by human_approval.
    """
    if new.version <= old.version:
        raise LimitsConfigError(
            "LIMIT_VERSION_NOT_INCREASED", "version must strictly increase on every limits change"
        )
    old_leaves = _flatten_leaves(old.model_dump(mode="python"))
    new_leaves = _flatten_leaves(new.model_dump(mode="python"))
    needs_human: list[str] = []
    all_keys = sorted(set(old_leaves) | set(new_leaves))
    for key in all_keys:
        if key in _METADATA_KEYS:
            continue
        if key not in old_leaves or key not in new_leaves:
            needs_human.append(key)
            continue
        ov, nv = old_leaves[key], new_leaves[key]
        if ov == nv and type(ov) is type(nv):
            continue
        verdict = _is_tightening(key, ov, nv)
        if verdict is not True:
            needs_human.append(key)
    if needs_human:
        if human_approval is None:
            raise LimitsWeakeningForbiddenError(needs_human)
        return f"human:{human_approval.approved_by}({human_approval.adr_id})"
    return f"system:auto-tightening:old_v{old.version}->new_v{new.version}"
