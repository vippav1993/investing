from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from scripts.measure_rto import (
    RtoMeasurementError,
    _run_docker_compose_mode,
    run_rto_measurement,
)


def _baseline() -> Any:
    return SimpleNamespace(
        counts={"orders": 10, "fills": 5, "order_intents": 10},
        cash_sum_rub="100000.00",
        position_sum_lots="0",
        kill_switch_mode="NORMAL",
        alembic_version="0001_phase0_schema",
    )


def test_docker_compose_mode_uses_real_env_api_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    compose_file = tmp_path / "docker-compose.yml"
    compose_file.write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setenv("API_TOKEN", "REAL_COMPOSE_API_TOKEN_123456")

    captured: dict[str, Any] = {}

    def fake_compose(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return SimpleNamespace(mode="docker_compose_container_restart")

    monkeypatch.setattr("scripts.measure_rto._run_docker_compose_mode", fake_compose)
    run_rto_measurement(
        mode="docker-compose",
        existing_database_url="postgresql+psycopg://u:p@db:5432/moex",
        compose_file=compose_file,
    )
    assert captured["api_token"] == "REAL_COMPOSE_API_TOKEN_123456"
    assert captured["compose_file"] == compose_file


def test_docker_compose_mode_requires_api_token_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("API_TOKEN", raising=False)
    with pytest.raises(RtoMeasurementError) as exc:
        run_rto_measurement(
            mode="docker-compose",
            existing_database_url="postgresql+psycopg://u:p@db:5432/moex",
        )
    assert exc.value.code == "API_TOKEN_REQUIRED_FOR_DOCKER_COMPOSE"


def test_docker_compose_mode_runs_compose_in_project_dir_and_checks_real_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    compose_file = tmp_path / "docker-compose.yml"
    compose_file.write_text("services: {}\n", encoding="utf-8")
    seen: dict[str, Any] = {}

    def fake_subprocess_run(argv: list[str], **kwargs: Any) -> Any:
        seen["argv"] = argv
        seen["cwd"] = kwargs.get("cwd")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("scripts.measure_rto.subprocess.run", fake_subprocess_run)
    monkeypatch.setattr("scripts.measure_rto._capture_baseline", lambda _u: _baseline())
    monkeypatch.setattr(
        "scripts.measure_rto._wait_ready", lambda *a, **kw: (2.5, {"status": "ready"})
    )

    def fake_check(base_url: str, api_token: str) -> tuple[bool, bool]:
        seen["checked_base_url"] = base_url
        seen["checked_token"] = api_token
        return True, False

    monkeypatch.setattr("scripts.measure_rto._check_read_endpoints", fake_check)
    monkeypatch.setattr(
        "scripts.measure_rto._post_restart_audit_checks", lambda *a, **kw: (True, True, 0)
    )
    monkeypatch.setattr(
        "scripts.measure_rto._compose_post_checks",
        lambda b, a, d: {
            "rpo_lost_rows": 0,
            "duplicates_created": 0,
            "orders_delta": 0,
            "fills_delta": 0,
            "cash_delta": "0",
            "pos_delta": "0",
            "ks_preserved": True,
        },
    )

    res = _run_docker_compose_mode(
        existing_database_url="postgresql+psycopg://u:p@db:5432/moex",
        compose_service="app",
        compose_file=compose_file,
        base_url="http://app:8000",
        rto_limit_seconds=300.0,
        api_token="REAL_COMPOSE_API_TOKEN_123456",
    )
    assert seen["cwd"] == str(compose_file.parent.resolve())
    assert seen["argv"][:3] == ["docker", "compose", "-f"]
    assert "restart" in seen["argv"] and "app" in seen["argv"]
    assert seen["checked_token"] == "REAL_COMPOSE_API_TOKEN_123456"
    assert seen["checked_base_url"] == "http://app:8000"
    assert res.mode == "docker_compose_container_restart"
    assert res.within_rto_target is True
    assert res.post_restart_read_endpoints_ok is True
    assert res.rpo_lost_rows == 0 and res.duplicates_created == 0
    assert Decimal(res.cash_sum_delta_rub) == 0
