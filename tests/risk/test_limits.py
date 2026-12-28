from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from moex_agent.core.enums import SessionProfileName
from moex_agent.risk.limits import (
    HumanAdrApproval,
    LimitsConfigError,
    LimitsWeakeningForbiddenError,
    QuantGateThresholds,
    RiskLimits,
    assert_config_change_permitted,
    compute_limits_sha256,
    load_quant_gate_thresholds,
    load_risk_limits,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
LIMITS_YAML = REPO_ROOT / "config" / "risk_limits.yaml"
QG_YAML = REPO_ROOT / "config" / "quant_gate.yaml"


def load_limits() -> RiskLimits:
    return load_risk_limits(LIMITS_YAML)


def bump(limits: RiskLimits, **kw: object) -> RiskLimits:
    data = limits.model_dump(mode="python")
    data.update(kw)
    data["version"] = limits.version + 1
    return RiskLimits.model_validate(data)


def human_adr() -> HumanAdrApproval:
    return HumanAdrApproval(
        adr_id="ADR-0099",
        approved_by="risk-owner",
        approved_at=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
        reason="Explicit review of risk limit change",
    )


def test_defaults_match_spec_and_capital_unbound() -> None:
    rl = load_limits()
    assert rl.capital_rub is None
    assert rl.max_dd_kill == Decimal("0.10")
    assert rl.max_dd_warn == Decimal("0.07")
    assert rl.max_daily_loss == Decimal("0.02")
    assert rl.risk_per_trade_max == Decimal("0.0075")
    assert rl.gross_leverage_max == Decimal("1.0")
    assert rl.max_ticker == Decimal("0.10")
    assert rl.max_sector == Decimal("0.25")
    assert rl.min_free_cash == Decimal("0.20")
    assert rl.max_go_usage == Decimal("0.30")
    assert rl.max_order_notional == Decimal("0.05")
    assert rl.max_session_volume_participation == Decimal("0.05")
    assert rl.risk_rate_stress_mult == Decimal("1.5")
    # ADR-0023 (operator instruction 2026-12-29): shorts enabled for QUANT_RULE sandbox trio only.
    assert rl.short_enabled is True
    assert rl.llm.llm_short_allowed is False
    assert rl.session_profiles[SessionProfileName.MAIN].max_quote_age_ms == 5000
    assert rl.broker_force_close_sufficiency_ratio is None
    assert rl.llm.monthly_budget_rub == Decimal("3000")
    assert rl.llm.max_signals_per_hour == 6
    assert rl.llm.max_portfolio_risk_share == Decimal("0.25")
    assert rl.llm.llm_short_allowed is False
    assert rl.var.min_window_days == 250
    assert rl.kill_switch_tech_reset_cooldown_minutes == 15
    assert rl.risk_check_p99_budget_ms == 5
    sha = compute_limits_sha256(rl)
    assert len(sha) == 64 and sha == compute_limits_sha256(rl)


def test_quant_gate_yaml_loads_and_literals_protected() -> None:
    qg = load_quant_gate_thresholds(QG_YAML)
    assert qg.oos_sharpe_min == Decimal("1.0")
    assert qg.oos_is_ratio_min == Decimal("0.5")
    assert qg.psr_min == Decimal("0.95")
    assert qg.dsr_min == Decimal("0.95")
    assert qg.n_trials_source == "experiment_trials"
    assert qg.lockbox_months_min == 6 and qg.lockbox_months_max == 12
    for field in ("is_sharpe_strictly_positive", "embargo_at_least_horizon"):
        with pytest.raises(ValidationError):
            QuantGateThresholds.model_validate({**qg.model_dump(), field: False})
    with pytest.raises(ValidationError):
        QuantGateThresholds.model_validate({**qg.model_dump(), "n_trials_source": "manual"})
    with pytest.raises(ValidationError):
        QuantGateThresholds.model_validate({**qg.model_dump(), "psr_min": 1.0})
    with pytest.raises(ValidationError):
        QuantGateThresholds.model_validate({**qg.model_dump(), "lockbox_months_max": 20})
    with pytest.raises(ValidationError):
        QuantGateThresholds.model_validate(
            {**qg.model_dump(), "lockbox_months_min": 13, "lockbox_months_max": 12}
        )


def test_schema_rejects_extra_and_invalid_relations() -> None:
    base = yaml.safe_load(LIMITS_YAML.read_text(encoding="utf-8"))
    with pytest.raises(ValidationError):
        RiskLimits.model_validate({**base, "unknown_limit": 1})
    with pytest.raises(ValidationError):
        RiskLimits.model_validate({**base, "stress": {**base["stress"], "extra": 1}})
    with pytest.raises(ValidationError):
        RiskLimits.model_validate({**base, "max_dd_warn": "0.12", "max_dd_kill": "0.10"})
    with pytest.raises(ValidationError):
        RiskLimits.model_validate({**base, "max_daily_loss": "0.10", "max_dd_kill": "0.10"})
    with pytest.raises(ValidationError):
        RiskLimits.model_validate({**base, "gross_leverage_max": "1.5"})
    with pytest.raises(ValidationError):
        RiskLimits.model_validate({**base, "kill_switch_tech_reset_cooldown_minutes": 10})
    missing_prof = {k: v for k, v in base["session_profiles"].items() if k != "weekend"}
    with pytest.raises(ValidationError, match="session_profiles"):
        RiskLimits.model_validate({**base, "session_profiles": missing_prof})
    with pytest.raises(LimitsConfigError):
        load_risk_limits_from_text("[1, 2, 3]")
    with pytest.raises(ValidationError):
        RiskLimits.model_validate(
            {
                **base,
                "stress": {
                    **base["stress"],
                    "go_stress_mult_min": "3.0",
                    "go_stress_mult_max": "2.0",
                },
            }
        )
    with pytest.raises(ValidationError):
        RiskLimits.model_validate(
            {**base, "stress": {**base["stress"], "equity_gap_1": "-0.10", "equity_gap_2": "-0.05"}}
        )


def load_risk_limits_from_text(text: str) -> RiskLimits:
    tmp = Path("tmp_limits.yaml")
    tmp.write_text(text, encoding="utf-8")
    return load_risk_limits(tmp)


def test_auto_tightening_allowed_without_human_adr() -> None:
    old = load_limits()
    new = bump(old, max_ticker=Decimal("0.08"))
    actor = assert_config_change_permitted(old, new)
    assert actor.startswith("system:auto-tightening")

    assert assert_config_change_permitted(old, bump(old, min_free_cash=Decimal("0.25")))
    assert assert_config_change_permitted(old, bump(old, max_price_deviation_bps=Decimal("40")))
    assert assert_config_change_permitted(old, bump(old, signal_cooldown_seconds=600))
    assert assert_config_change_permitted(old, bump(old, reconcile_interval_minutes=2))

    st_old = old.model_dump(mode="python")
    st_old["stress"] = old.stress.model_copy(update={"equity_gap_1": Decimal("-0.15")})
    assert assert_config_change_permitted(
        old, RiskLimits.model_validate({**st_old, "version": old.version + 1})
    )
    assert assert_config_change_permitted(old, bump(old, short_enabled=False))


def test_short_enabled_tightening_direction() -> None:
    old_off = load_limits()
    data = old_off.model_dump(mode="python")
    data["short_enabled"] = True
    data["version"] = old_off.version + 1
    old_on = RiskLimits.model_validate(data)
    new_off = bump(old_on, short_enabled=False)
    assert assert_config_change_permitted(old_on, new_off).startswith("system:auto-tightening")


def test_loosening_rejected_without_human_adr_and_metadata_and_version_rules() -> None:
    old = load_limits()
    with pytest.raises(LimitsWeakeningForbiddenError) as ei:
        assert_config_change_permitted(old, bump(old, max_ticker=Decimal("0.12")))
    assert "max_ticker" in ei.value.changed_paths

    with pytest.raises(LimitsWeakeningForbiddenError):
        assert_config_change_permitted(old, bump(old, max_dd_kill=Decimal("0.12")))
    with pytest.raises(LimitsWeakeningForbiddenError):
        assert_config_change_permitted(old, bump(old, min_free_cash=Decimal("0.15")))
    off_base = old.model_copy(update={"short_enabled": False})
    with pytest.raises(LimitsWeakeningForbiddenError):
        assert_config_change_permitted(off_base, bump(off_base, short_enabled=True))
    with pytest.raises(LimitsWeakeningForbiddenError):
        assert_config_change_permitted(
            old, bump(old, llm={**old.llm.model_dump(), "monthly_budget_rub": Decimal("5000")})
        )

    st_data = old.model_dump(mode="python")
    st_data["stress"] = old.stress.model_copy(update={"equity_gap_1": Decimal("-0.05")})
    with pytest.raises(LimitsWeakeningForbiddenError):
        assert_config_change_permitted(
            old, RiskLimits.model_validate({**st_data, "version": old.version + 1})
        )

    # Unclassified parameter (var.ewma_lambda) requires human ADR.
    var_changed = old.model_dump(mode="python")
    var_changed["var"] = old.var.model_copy(update={"ewma_lambda": Decimal("0.96")})
    new_var = RiskLimits.model_validate({**var_changed, "version": old.version + 1})
    with pytest.raises(LimitsWeakeningForbiddenError):
        assert_config_change_permitted(old, new_var)
    assert assert_config_change_permitted(old, new_var, human_approval=human_adr()).startswith(
        "human:risk-owner(ADR-0099)"
    )

    # Human ADR also permits loosening via config-layer guard (hard Pydantic floors still apply).
    loosened = bump(old, max_dd_kill=Decimal("0.11"))
    assert assert_config_change_permitted(old, loosened, human_approval=human_adr()).startswith(
        "human:"
    )

    # Version must strictly increase on every change.
    same_version = old.model_copy(update={"max_ticker": Decimal("0.08")})
    with pytest.raises(LimitsConfigError) as ev:
        assert_config_change_permitted(old, same_version)
    assert ev.value.code == "LIMIT_VERSION_NOT_INCREASED"

    # Metadata-only change allowed without human ADR.
    assert assert_config_change_permitted(old, bump(old, notes="updated runbook reference"))


def test_quant_gate_numeric_threshold_weakening_guard() -> None:
    q_old = load_quant_gate_thresholds(QG_YAML)
    d = q_old.model_dump(mode="python")
    d["version"] = 2
    d["psr_min"] = Decimal("0.90")
    q_new = QuantGateThresholds.model_validate(d)
    with pytest.raises(LimitsWeakeningForbiddenError):
        assert_config_change_permitted(q_old, q_new)

    d2 = q_old.model_dump(mode="python")
    d2["version"] = 2
    d2["psr_min"] = Decimal("0.97")
    q_tighter = QuantGateThresholds.model_validate(d2)
    assert assert_config_change_permitted(q_old, q_tighter).startswith("system:auto-tightening")


def test_run_paper_replay_limits_match_canonical_yaml_version_and_hash() -> None:
    from scripts.run_paper_replay import load_replay_limits

    canonical = load_risk_limits(LIMITS_YAML)
    replay_limits = load_replay_limits()
    assert replay_limits.version == canonical.version
    assert compute_limits_sha256(replay_limits) == compute_limits_sha256(canonical)
    assert replay_limits.model_dump(mode="json") == canonical.model_dump(mode="json")
