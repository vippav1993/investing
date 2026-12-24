from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from pydantic import SecretStr

from moex_agent.api.main import create_app
from moex_agent.core.config import Settings
from moex_agent.core.signal import Direction, SignalSource

TOKEN = "test-internal-api-token-abcdef1234567890"
T0 = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


def _cfg(db_url: str) -> Settings:
    return Settings(
        _env_file=None,
        database_url=SecretStr(db_url),
        api_token=SecretStr(TOKEN),
    )


def _valid_signal_payload() -> dict[str, object]:
    return {
        "signal_id": str(uuid4()),
        "strategy_id": "api_test_strategy",
        "code_version": "abc1234",
        "source": SignalSource.QUANT_RULE.value,
        "instrument_uid": "uid-sber",
        "ticker": "SBER",
        "class_code": "TQBR",
        "direction": Direction.LONG.value,
        "horizon_seconds": 86400,
        "generated_at": T0.isoformat(),
        "data_asof": (T0 - timedelta(seconds=3)).isoformat(),
        "valid_until": (T0 + timedelta(hours=2)).isoformat(),
        "ref_price": "300.10",
        "max_entry_price": "301.00",
        "risk_budget_rub": "10000",
        "evidence_refs": ["doc-1"],
    }


def test_healthz_and_signal_validation_auth_and_metrics() -> None:
    app = create_app(_cfg("postgresql+psycopg://u:p@127.0.0.1:5432/unused_db"))
    before = REGISTRY.get_sample_value("moex_agent_unauthorized_requests_total") or 0.0

    with TestClient(app) as client:
        h = client.get("/healthz")
        assert h.status_code == 200
        assert h.json()["status"] == "ok"
        assert h.json()["live_trading_enabled"] is False

        r_no = client.post("/internal/v1/signals/validate", json=_valid_signal_payload())
        assert r_no.status_code == 401
        r_bad = client.post(
            "/internal/v1/signals/validate",
            json=_valid_signal_payload(),
            headers={"X-API-Key": "wrong-token"},
        )
        assert r_bad.status_code == 401
        after = REGISTRY.get_sample_value("moex_agent_unauthorized_requests_total") or 0.0
        assert after == pytest.approx(before + 2.0)

        # Invalid Signal variants -> clean 422 JSON (not 500).
        for bad in (
            {**_valid_signal_payload(), "action": "SELL"},
            {**_valid_signal_payload(), "generated_at": "2026-12-24T12:00:00"},
            {**_valid_signal_payload(), "max_entry_price": None},
        ):
            r_inv = client.post(
                "/internal/v1/signals/validate", json=bad, headers={"X-API-Key": TOKEN}
            )
            assert r_inv.status_code == 422, r_inv.text
            assert isinstance(r_inv.json()["detail"], list)

        ok = client.post(
            "/internal/v1/signals/validate",
            json=_valid_signal_payload(),
            headers={"X-API-Key": TOKEN},
        )
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["valid"] is True and body["executable_directly"] is False
        assert body["ticker"] == "SBER" and body["direction"] == "LONG"

        m = client.get("/metrics")
        assert m.status_code == 200
        assert "moex_agent_unauthorized_orders_total 0.0" in m.text


def test_readyz_against_live_postgres_with_restricted_app_role(
    pg_databases: dict[str, str],
) -> None:
    app = create_app(_cfg(pg_databases["app_sa_url"]))
    with TestClient(app) as client:
        r = client.get("/readyz")
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["status"] == "ready"
        assert data["schema_revision"] == "0001_phase0_schema"
        assert data["kill_switch_mode"] == "NORMAL"


def test_readyz_unavailable_db_returns_503_without_leak() -> None:
    app = create_app(
        _cfg("postgresql+psycopg://u:supersecretpw@127.0.0.1:1/unused?connect_timeout=1")
    )
    # Engine overrides connect_timeout to 3s via connect_args, port 1 fails immediately with ConnectionRefused.
    with TestClient(app) as client:
        r = client.get("/readyz")
        assert r.status_code == 503
        assert r.json()["status"] == "not_ready"
        assert "supersecretpw" not in r.text
