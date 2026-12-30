from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from moex_agent.runtime.trio_config import (
    DEFAULT_BASELINE_CODE_VERSION,
    TrioRuntimeConfigError,
    build_trio_strategy_with_runtime,
    load_trio_runtime_config,
    parse_trio_runtime_config,
    plan_param_change_from_proposal,
)
from moex_agent.strategies.top100_trio import (
    TRIO_STRATEGY_IDS,
    BollingerRsiReversionStrategy,
    DonchianRvolBreakoutStrategy,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_missing_file_gives_baseline_and_repo_file_is_pure_defaults(tmp_path: Path) -> None:
    cfg_missing = load_trio_runtime_config(tmp_path / "does_not_exist.json")
    repo_cfg = load_trio_runtime_config(REPO_ROOT / "config" / "trio_runtime_params.json")
    for sid in TRIO_STRATEGY_IDS:
        s1, i1 = build_trio_strategy_with_runtime(sid, cfg_missing)
        s2, i2 = build_trio_strategy_with_runtime(sid, repo_cfg)
        assert i1["code_version"] == DEFAULT_BASELINE_CODE_VERSION == "sandbox-trio-v2"
        assert i1 == i2
        assert i1["override_keys"] == []
        assert type(s1) is type(s2)
        assert s1.params.model_dump(mode="json") == s2.params.model_dump(mode="json")  # type: ignore[attr-defined]


def test_valid_override_applies_and_builds_real_strategy() -> None:
    cfg = parse_trio_runtime_config(
        {
            "schema": "trio_runtime_params_v1",
            "strategies": {
                TRIO_STRATEGY_IDS[0]: {"code_version": "sandbox-trio-v2", "params": {}},
                TRIO_STRATEGY_IDS[1]: {
                    "code_version": "sandbox-trio-v2-c12345678",
                    "params": {"rvol_min": "1.45"},
                },
                TRIO_STRATEGY_IDS[2]: {"code_version": "sandbox-trio-v2", "params": {}},
            },
        }
    )
    strat, info = build_trio_strategy_with_runtime(TRIO_STRATEGY_IDS[1], cfg)
    assert isinstance(strat, DonchianRvolBreakoutStrategy)
    assert strat.params.rvol_min == Decimal("1.45")
    assert info["code_version"] == "sandbox-trio-v2-c12345678"
    assert info["override_keys"] == ["rvol_min"]

    s3, _ = build_trio_strategy_with_runtime(TRIO_STRATEGY_IDS[2], cfg)
    assert isinstance(s3, BollingerRsiReversionStrategy)


@pytest.mark.parametrize(
    "sid,override",
    [
        (TRIO_STRATEGY_IDS[2], {"rsi_long_max": "85"}),
        (TRIO_STRATEGY_IDS[1], {"exit_lookback": "30", "entry_lookback": "20"}),
        (TRIO_STRATEGY_IDS[2], {"not_a_real_param": "1"}),
        (TRIO_STRATEGY_IDS[0], {"max_hold_bars": "0"}),
    ],
)
def test_invalid_overrides_fail_closed(sid: str, override: dict[str, object]) -> None:
    cfg = parse_trio_runtime_config(
        {
            "schema": "trio_runtime_params_v1",
            "strategies": {
                s: {
                    "code_version": "sandbox-trio-v2",
                    "params": override if s == sid else {},
                }
                for s in TRIO_STRATEGY_IDS
            },
        }
    )
    with pytest.raises(TrioRuntimeConfigError) as ei:
        build_trio_strategy_with_runtime(sid, cfg)
    assert ei.value.code == "TRIO_PARAMS_INVALID"


@pytest.mark.parametrize(
    "raw",
    [
        {"schema": "trio_runtime_params_v1", "strategies": {}},
        {"schema": "wrong", "strategies": {}},
    ],
)
def test_schema_structure_invalid(raw: dict[str, object]) -> None:
    with pytest.raises(TrioRuntimeConfigError) as ei:
        parse_trio_runtime_config(raw)
    assert ei.value.code == "TRIO_RUNTIME_CONFIG_INVALID"


def test_plan_param_change_requires_approved_and_matches_hash() -> None:
    prop = {
        "proposal_id": "11111111-2222-3333-4444-555555555555",
        "kind": "param_change",
        "target_strategy_id": TRIO_STRATEGY_IDS[1],
        "status": "APPROVED_SANDBOX",
        "proposed_version_id": "sandbox-trio-v2-cabc12345",
        "diff": {"rvol_min": "1.4"},
    }
    plan = plan_param_change_from_proposal(prop)
    assert plan["code_version"] == "sandbox-trio-v2-cabc12345"
    assert plan["changed_keys"] == ["rvol_min"]
    assert len(plan["config_sha256"]) == 64
    assert plan["already_deployed_same"] is False

    prop2 = dict(prop)
    prop2["deployment"] = {
        "deployment_mode": "SANDBOX",
        "deployed_version_id": plan["code_version"],
        "config_sha256": plan["config_sha256"],
    }
    assert plan_param_change_from_proposal(prop2)["already_deployed_same"] is True

    for bad_status in ("PENDING", "REJECTED", "SENT_TO_SHADOW"):
        with pytest.raises(TrioRuntimeConfigError) as ei:
            plan_param_change_from_proposal({**prop, "status": bad_status})
        assert ei.value.code == "PROPOSAL_NOT_APPROVED_SANDBOX"

    with pytest.raises(TrioRuntimeConfigError) as ek:
        plan_param_change_from_proposal({**prop, "kind": "risk_limit_change"})
    assert ek.value.code == "PROPOSAL_KIND_NOT_PARAM_CHANGE"

    with pytest.raises(TrioRuntimeConfigError) as ev:
        plan_param_change_from_proposal({**prop, "proposed_version_id": "bad ver"})
    assert ev.value.code == "PROPOSAL_VERSION_INVALID"
