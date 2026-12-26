from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from pydantic import SecretStr

from moex_agent.analytics.trades import RegistryDataError
from moex_agent.api.main import create_app
from moex_agent.core.config import Settings

TOKEN = "analytics-unit-token-abcdef1234567890"
SECRET_PW = "supersecretpw-analytics"


def _cfg(db_url: str | None = None) -> Settings:
    url = db_url or f"postgresql+psycopg://app_user:{SECRET_PW}@127.0.0.1:1/unused_db"
    return Settings(
        _env_file=None,
        database_url=SecretStr(url),
        api_token=SecretStr(TOKEN),
    )


def _unauth_counter() -> float:
    return REGISTRY.get_sample_value("moex_agent_unauthorized_requests_total") or 0.0


def test_analytics_routes_are_get_only_and_require_token() -> None:
    app = create_app(_cfg())
    routes = {
        r.path: r
        for r in app.routes
        if isinstance(r, APIRoute) and r.path.startswith("/internal/v1/analytics/")
    }
    assert set(routes) == {
        "/internal/v1/analytics/signals",
        "/internal/v1/analytics/signals/{signal_id}",
        "/internal/v1/analytics/trades",
        "/internal/v1/analytics/trades/{cycle_id}",
        "/internal/v1/analytics/market/bars",
        "/internal/v1/analytics/context",
        "/internal/v1/analytics/portfolio",
    }
    for route in routes.values():
        assert route.methods == {"GET"}

    for r in app.routes:
        if isinstance(r, APIRoute):
            methods = r.methods or set()
            assert not (methods & {"PUT", "PATCH", "DELETE"})
            if methods & {"POST"}:
                assert r.path == "/internal/v1/signals/validate"

    before = _unauth_counter()
    with TestClient(app) as client:
        urls = [
            "/internal/v1/analytics/signals",
            f"/internal/v1/analytics/signals/{uuid4()}",
            "/internal/v1/analytics/trades?account_id=ACC1",
            f"/internal/v1/analytics/trades/{uuid4()}?account_id=ACC1",
            "/internal/v1/analytics/market/bars?instrument_uid=uid-a",
            "/internal/v1/analytics/context",
            "/internal/v1/analytics/portfolio?account_id=ACC1",
        ]
        for url in urls:
            assert client.get(url).status_code == 401
            assert client.get(url, headers={"X-API-Key": "wrong-key-123456"}).status_code == 401
        after = _unauth_counter()
        assert after == pytest.approx(before + 2 * len(urls))


def test_analytics_db_unavailable_returns_503_without_secret_leak() -> None:
    app = create_app(_cfg())
    with TestClient(app) as client:
        headers = {"X-API-Key": TOKEN}
        cases = [
            client.get("/internal/v1/analytics/signals", headers=headers),
            client.get(f"/internal/v1/analytics/signals/{uuid4()}", headers=headers),
            client.get("/internal/v1/analytics/trades?account_id=ACC1", headers=headers),
            client.get(
                f"/internal/v1/analytics/trades/{uuid4()}?account_id=ACC1",
                headers=headers,
            ),
            client.get(
                "/internal/v1/analytics/market/bars?instrument_uid=uid-a",
                headers=headers,
            ),
            client.get("/internal/v1/analytics/context", headers=headers),
            client.get(
                "/internal/v1/analytics/portfolio?account_id=ACC1",
                headers=headers,
            ),
        ]
        for r in cases:
            assert r.status_code == 503, r.text
            assert r.json()["detail"] == {"code": "analytics_unavailable"}
            assert SECRET_PW not in r.text
            assert "app_user" not in r.text
            assert "postgresql" not in r.text


def test_analytics_query_validation_happens_before_database() -> None:
    app = create_app(_cfg())
    with TestClient(app) as client:
        headers = {"X-API-Key": TOKEN}
        bad_urls = [
            "/internal/v1/analytics/signals?limit=0",
            "/internal/v1/analytics/signals?limit=501",
            "/internal/v1/analytics/signals?offset=-1",
            "/internal/v1/analytics/signals?direction=UP",
            "/internal/v1/analytics/signals?signal_id=not-a-uuid",
            "/internal/v1/analytics/trades",
            "/internal/v1/analytics/trades?account_id=",
            "/internal/v1/analytics/trades?account_id=ACC1&status=PENDING",
            "/internal/v1/analytics/trades?account_id=ACC1&sort=bad",
            f"/internal/v1/analytics/trades/{uuid4()}",
            "/internal/v1/analytics/market/bars",
            "/internal/v1/analytics/market/bars?instrument_uid=x&limit=0",
            "/internal/v1/analytics/market/bars?instrument_uid=x&limit=2001",
            "/internal/v1/analytics/market/bars?instrument_uid=x&timeframe=abc",
            "/internal/v1/analytics/portfolio",
            "/internal/v1/analytics/portfolio?account_id=",
        ]
        for url in bad_urls:
            r = client.get(url, headers=headers)
            assert r.status_code == 422, (url, r.status_code, r.text)


def test_analytics_error_mapping_hides_messages_and_handles_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(_cfg())
    service: Any = app.state.analytics_service

    async def raise_incomplete(**kwargs: Any) -> dict[str, Any]:
        raise RegistryDataError(
            "LOT_SIZE_HISTORY_MISSING", "internal-message-uid-secret-must-not-leak"
        )

    async def raise_unexpected(signal_id: Any) -> dict[str, Any] | None:
        raise RuntimeError(f"driver error with DSN password {SECRET_PW}")

    async def return_none(**kwargs: Any) -> None:
        return None

    async def chain_not_found(signal_id: Any) -> None:
        return None

    monkeypatch.setattr(service, "list_trades", raise_incomplete)
    monkeypatch.setattr(service, "get_signal_chain", raise_unexpected)
    monkeypatch.setattr(service, "get_trade_detail", return_none)

    with TestClient(app) as client:
        headers = {"X-API-Key": TOKEN}
        r_inc = client.get("/internal/v1/analytics/trades?account_id=ACC1", headers=headers)
        assert r_inc.status_code == 503
        assert r_inc.json()["detail"] == {
            "code": "analytics_data_incomplete",
            "reason_code": "LOT_SIZE_HISTORY_MISSING",
        }
        assert "must-not-leak" not in r_inc.text

        r_chain = client.get(f"/internal/v1/analytics/signals/{uuid4()}", headers=headers)
        assert r_chain.status_code == 503
        assert SECRET_PW not in r_chain.text and "driver error" not in r_chain.text

        r_404_trade = client.get(
            f"/internal/v1/analytics/trades/{uuid4()}?account_id=ACC1",
            headers=headers,
        )
        assert r_404_trade.status_code == 404
        assert r_404_trade.json()["detail"] == "trade_not_found"

        monkeypatch.setattr(service, "get_signal_chain", chain_not_found)
        r_404_sig = client.get(f"/internal/v1/analytics/signals/{uuid4()}", headers=headers)
        assert r_404_sig.status_code == 404
        assert r_404_sig.json()["detail"] == "signal_not_found"


def test_dashboard_static_routes_csp_and_no_secrets_or_unsafe_dom() -> None:
    app = create_app(_cfg())
    with TestClient(app) as client:
        html_r = client.get("/dashboard")
        assert html_r.status_code == 200 and "text/html" in html_r.headers["content-type"]
        for path in (
            "/dashboard",
            "/dashboard/",
            "/dashboard/dashboard.js",
            "/dashboard/dashboard.css",
        ):
            r = client.get(path)
            assert r.status_code == 200
            csp = r.headers.get("content-security-policy", "")
            assert "default-src 'none'" in csp
            assert "script-src 'self'" in csp and "style-src 'self'" in csp
            assert "connect-src 'self'" in csp and "frame-ancestors 'none'" in csp
            assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
            assert r.headers.get("x-content-type-options") == "nosniff"
            assert r.headers.get("x-frame-options") == "DENY"
            assert "no-store" in r.headers.get("cache-control", "")
            assert TOKEN not in r.text and SECRET_PW not in r.text
            assert "postgresql://" not in r.text

        html = html_r.text
        assert 'src="/dashboard/dashboard.js"' in html
        assert 'href="/dashboard/dashboard.css"' in html
        assert 'style="' not in html and "<script>" not in html
        assert "Визуальные сигналы" in html and "Реестр с аналитикой сделок" in html

        js = client.get("/dashboard/dashboard.js").text
        for forbidden in ("innerHTML", "localStorage", "eval(", "insertAdjacentHTML", ".style."):
            assert forbidden not in js
        assert "sessionStorage" in js and '"X-API-Key"' in js
        assert "credentials" in js and '"omit"' in js

        for bad_path in ("/dashboard/other.js", "/dashboard/static/main.py"):
            assert client.get(bad_path).status_code == 404

        assert client.get("/internal/v1/analytics/context").status_code == 401


def test_new_analytics_endpoints_passthrough_and_error_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(_cfg())
    service: Any = app.state.analytics_service

    async def fake_bars(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["instrument_uid"] == "uid-sber"
        assert kwargs["limit"] == 25
        assert kwargs["timeframe"] == "5m"
        return {"items": [], "count": 0, "trading_env": "paper"}

    async def fake_context() -> dict[str, Any]:
        return {"trading_env": "paper", "live_trading_enabled": False}

    async def fake_portfolio(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["account_id"] == "ACC-P"
        return {
            "account_id": "ACC-P",
            "paper_criterion": {"status": "CODE_READY_WAITING_LIVE_TIME"},
        }

    async def failing_bars(**kwargs: Any) -> dict[str, Any]:
        raise RegistryDataError("BAR_ROW_INVALID", "sensitive-internal-details")

    monkeypatch.setattr(service, "list_bars", fake_bars)
    monkeypatch.setattr(service, "get_context", fake_context)
    monkeypatch.setattr(service, "get_portfolio", fake_portfolio)

    with TestClient(app) as client:
        headers = {"X-API-Key": TOKEN}
        r_bars = client.get(
            "/internal/v1/analytics/market/bars?instrument_uid=uid-sber&limit=25&timeframe=5m",
            headers=headers,
        )
        assert r_bars.status_code == 200 and r_bars.json()["count"] == 0

        r_ctx = client.get("/internal/v1/analytics/context", headers=headers)
        assert r_ctx.status_code == 200 and r_ctx.json()["trading_env"] == "paper"

        r_pf = client.get("/internal/v1/analytics/portfolio?account_id=ACC-P", headers=headers)
        assert r_pf.status_code == 200
        assert r_pf.json()["paper_criterion"]["status"] == "CODE_READY_WAITING_LIVE_TIME"

        monkeypatch.setattr(service, "list_bars", failing_bars)
        r_fail = client.get(
            "/internal/v1/analytics/market/bars?instrument_uid=uid-sber", headers=headers
        )
        assert r_fail.status_code == 503
        assert r_fail.json()["detail"] == {
            "code": "analytics_data_incomplete",
            "reason_code": "BAR_ROW_INVALID",
        }
        assert "sensitive-internal-details" not in r_fail.text


def test_dashboard_static_files_packaged_in_wheel_config() -> None:
    import tomllib
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    wheel_cfg = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert wheel_cfg["force-include"]["src/moex_agent/api/static"] == "moex_agent/api/static"
    for fname in ("dashboard.html", "dashboard.css", "dashboard.js"):
        p = root / "src" / "moex_agent" / "api" / "static" / fname
        assert p.is_file() and p.stat().st_size > 1000
