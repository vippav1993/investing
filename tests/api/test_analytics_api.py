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
        "/internal/v1/analytics/market/scanner-item",
        "/internal/v1/analytics/market/fund-card",
        "/internal/v1/analytics/portfolio",
        "/internal/v1/analytics/daily-report",
        "/internal/v1/analytics/scenarios",
        "/internal/v1/analytics/strategy-trio",
        "/internal/v1/analytics/quant/overview",
        "/internal/v1/analytics/quant/strategy-deep",
        "/internal/v1/analytics/quant/risk-exposure",
        "/internal/v1/analytics/quant/l2-execution",
        "/internal/v1/analytics/quant/pipeline",
    }
    post_allowed = {
        "/internal/v1/signals/validate",
        "/internal/v1/quant-governance/proposals",
        "/internal/v1/quant-governance/proposals/decision",
        "/internal/v1/quant-governance/candidates",
        "/internal/v1/quant-governance/proposals/mark-deployed",
    }
    gov_routes = {
        r.path: r
        for r in app.routes
        if isinstance(r, APIRoute) and r.path.startswith("/internal/v1/quant-governance/")
    }
    assert set(gov_routes) == post_allowed - {"/internal/v1/signals/validate"}
    for gr in gov_routes.values():
        assert gr.methods == {"POST"}
    for route in routes.values():
        assert route.methods == {"GET"}

    for r in app.routes:
        if isinstance(r, APIRoute):
            methods = r.methods or set()
            assert not (methods & {"PUT", "PATCH", "DELETE"})
            if methods & {"POST"}:
                assert r.path in post_allowed

    before = _unauth_counter()
    with TestClient(app) as client:
        urls = [
            "/internal/v1/analytics/signals",
            f"/internal/v1/analytics/signals/{uuid4()}",
            "/internal/v1/analytics/trades?account_id=ACC1",
            f"/internal/v1/analytics/trades/{uuid4()}?account_id=ACC1",
            "/internal/v1/analytics/market/bars?instrument_uid=uid-a",
            "/internal/v1/analytics/context",
            "/internal/v1/analytics/market/scanner-item?ticker=LKOH",
            "/internal/v1/analytics/market/fund-card?ticker=LKOH",
            "/internal/v1/analytics/portfolio?account_id=ACC1",
            "/internal/v1/analytics/daily-report?account_id=ACC1",
            "/internal/v1/analytics/scenarios",
            "/internal/v1/analytics/strategy-trio",
            "/internal/v1/analytics/quant/overview",
            "/internal/v1/analytics/quant/strategy-deep",
            "/internal/v1/analytics/quant/risk-exposure",
            "/internal/v1/analytics/quant/l2-execution",
            "/internal/v1/analytics/quant/pipeline",
        ]
        for url in urls:
            assert client.get(url).status_code == 401
            assert client.get(url, headers={"X-API-Key": "wrong-key-123456"}).status_code == 401
        after = _unauth_counter()
        assert after == pytest.approx(before + 2 * len(urls))
        before_gov = _unauth_counter()
        for gurl in sorted(gov_routes):
            assert client.post(gurl, json={}).status_code == 401
            assert (
                client.post(gurl, json={}, headers={"X-API-Key": "wrong-key-123456"}).status_code
                == 401
            )
        after_gov = _unauth_counter()
        assert after_gov == pytest.approx(before_gov + 2 * len(gov_routes))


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
                "/internal/v1/analytics/market/fund-card?ticker=LKOH",
                headers=headers,
            ),
            client.get(
                "/internal/v1/analytics/portfolio?account_id=ACC1",
                headers=headers,
            ),
            client.get(
                "/internal/v1/analytics/daily-report?account_id=ACC1&date=2026-12-25",
                headers=headers,
            ),
            client.get("/internal/v1/analytics/scenarios", headers=headers),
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
            "/internal/v1/analytics/daily-report",
            "/internal/v1/analytics/daily-report?account_id=",
            "/internal/v1/analytics/daily-report?account_id=%20%20",
            "/internal/v1/analytics/daily-report?account_id=ACC1&date=not-a-date",
            "/internal/v1/analytics/daily-report?account_id=ACC1&timezone=NoSuch/Timezone",
            "/internal/v1/analytics/scenarios?limit=0",
            "/internal/v1/analytics/scenarios?limit=201",
            "/internal/v1/analytics/market/fund-card",
            "/internal/v1/analytics/market/fund-card?ticker=",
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
            "/dashboard/boot.js",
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
        assert 'src="/dashboard/boot.js"' in html
        assert html.index('src="/dashboard/boot.js"') < html.index('src="/dashboard/dashboard.js"')
        assert "defer" not in html.split('src="/dashboard/boot.js"')[1].split(">")[0]
        assert 'href="/dashboard/dashboard.css"' in html
        assert 'style="' not in html and "<script>" not in html
        assert "Визуальные сигналы" in html and "Реестр с аналитикой сделок" in html

        js = client.get("/dashboard/dashboard.js").text
        qjs_r = client.get("/dashboard/quant_dashboard.js")
        qcss_r = client.get("/dashboard/quant_dashboard.css")
        assert qjs_r.status_code == 200 and qcss_r.status_code == 200
        for qr in (qjs_r, qcss_r):
            assert "no-store" in qr.headers.get("cache-control", "")
            assert qr.headers.get("x-content-type-options") == "nosniff"
            assert TOKEN not in qr.text and SECRET_PW not in qr.text
        qjs = qjs_r.text
        for forbidden in ("innerHTML", "localStorage", "eval(", "insertAdjacentHTML", ".style."):
            assert forbidden not in qjs
        assert 'src="/dashboard/quant_dashboard.js"' in html
        assert 'href="/dashboard/quant_dashboard.css"' in html
        assert "Квант-терминал" in html
        for forbidden in ("innerHTML", "localStorage", "eval(", "insertAdjacentHTML", ".style."):
            assert forbidden not in js
        for must_text in ("Журнал решений агента", "Ежедневный отчёт по торговому дню"):
            assert must_text in html
        assert "sessionStorage" in js and '"X-API-Key"' in js
        assert "credentials" in js and '"omit"' in js
        for new_id in (
            "limit-economics-box",
            "btn-weekly-md-download",
            "weekly-report-md",
            "account-select",
            "market-scanner-panel",
            "market-scanner-note",
            "scanner-filter-mode",
            "scanner-breadth-cards",
            "scanner-ticker-select",
            "scanner-rs-atr-map",
            "scanner-detail-box",
        ):
            assert f'id="{new_id}"' in html
        assert "weekly_report_markdown" in js and "renderLimitEconomics" in js
        assert "renderAccountOptions" in js and "available_accounts" in js
        assert "renderMarketScanner" in js and "market_scanner" in js and "ta_overview" in js
        assert "renderScannerDetail" in js and "renderScannerRsAtrMap" in js
        assert "long_score" in js and "short_score" in js and "role_in_ensemble" in js
        for opt_val in (
            "fund_confluence",
            "no_exchange_stress",
            "no_fund_trap",
            "fund_score",
            "mood_ba",
            "noise_low",
        ):
            assert f'value="{opt_val}"' in html
        assert "/internal/v1/analytics/market/fund-card" in js
        assert "renderFundCardBlock" in js and "fund_summary_by_ticker" in js
        assert (
            "Дивиденды: проверенный статус ВОСА" in js and "Настроение брокеров (не ДОХОДЪ)" in js
        )
        css = client.get("/dashboard/dashboard.css").text
        for fn_name in (
            "buildScannerSortTh",
            "toggleScannerSort",
            "compareScannerSortItems",
            "scannerSortKey",
        ):
            assert f"function {fn_name}(" in js
        assert '"aria-sort"' in js and "th-sort-btn" in js and "scannerSortCol" in js
        assert ".th-sort-btn" in css and ".th-sort-arrow" in css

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
        return {
            "trading_env": "paper",
            "live_trading_enabled": False,
            "available_accounts": [
                {
                    "account_id": "50cf639d-test",
                    "label_ru": "Paper-окно Sandbox (основное, сделок: 0)",
                    "fills_count": 0,
                }
            ],
        }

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
        assert r_ctx.json()["available_accounts"][0]["account_id"] == "50cf639d-test"
        assert r_ctx.json()["available_accounts"][0]["fills_count"] == 0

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
    boot_p = root / "src" / "moex_agent" / "api" / "static" / "boot.js"
    assert boot_p.is_file() and boot_p.stat().st_size > 500


def test_daily_report_and_scenarios_routes_passthrough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, date, datetime

    import moex_agent.api.main as api_main

    app = create_app(_cfg())
    captured: dict[str, Any] = {}

    async def fake_build(
        service: Any, *, account_id: str, report_date: date, timezone_name: str
    ) -> dict[str, Any]:
        captured["account_id"] = account_id
        captured["report_date"] = report_date
        captured["timezone_name"] = timezone_name
        return {
            "account_id": account_id,
            "report_date": report_date.isoformat(),
            "timezone": timezone_name,
        }

    def fake_md(report: Any) -> str:
        return f"# Отчёт {report['account_id']} {report['report_date']}"

    async def fake_scen(service: Any, *, limit: int) -> dict[str, Any]:
        captured["scen_limit"] = limit
        if limit == 77:
            raise RegistryDataError("TEST_REASON", "hidden-detail")
        return {"scorecard": {"decisions_total": limit}, "live_trading_enabled": False}

    monkeypatch.setattr(api_main, "build_daily_paper_report", fake_build)
    monkeypatch.setattr(api_main, "render_daily_report_markdown", fake_md)
    monkeypatch.setattr(api_main, "build_scenarios_analytics", fake_scen)

    with TestClient(app) as client:
        headers = {"X-API-Key": TOKEN}
        r = client.get(
            "/internal/v1/analytics/daily-report?account_id=ACC/1&date=2026-12-25&timezone=Europe/Moscow",
            headers=headers,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["report"]["report_date"] == "2026-12-25"
        assert "Отчёт ACC/1 2026-12-25" in body["markdown"]
        assert body["markdown_filename"] == "daily_report_ACC_1_2026-12-25.md"
        assert body["json_filename"] == "daily_report_ACC_1_2026-12-25.json"
        assert captured["account_id"] == "ACC/1"
        assert captured["timezone_name"] == "Europe/Moscow"

        r_default = client.get(
            "/internal/v1/analytics/daily-report?account_id=ACC1&timezone=UTC", headers=headers
        )
        assert r_default.status_code == 200
        assert captured["report_date"] == datetime.now(UTC).date()

        rs = client.get("/internal/v1/analytics/scenarios?limit=25", headers=headers)
        assert rs.status_code == 200
        assert rs.json()["scorecard"]["decisions_total"] == 25
        assert captured["scen_limit"] == 25

        r_err = client.get("/internal/v1/analytics/scenarios?limit=77", headers=headers)
        assert r_err.status_code == 503
        assert r_err.json()["detail"] == {
            "code": "analytics_data_incomplete",
            "reason_code": "TEST_REASON",
        }
        assert "hidden-detail" not in r_err.text


def test_dashboard_supports_one_time_fragment_key_and_strips_hash() -> None:
    app = create_app(_cfg())
    with TestClient(app) as client:
        js = client.get("/dashboard/dashboard.js").text
        assert "window.location.hash" in js
        assert "window.history.replaceState" in js
        assert "consumeFragmentKey" in js
        boot_js = client.get("/dashboard/boot.js").text
        assert "window.location.hash" in boot_js
        assert "window.history.replaceState" in boot_js
        for forbidden in ("innerHTML", "localStorage", "eval(", "insertAdjacentHTML", ".style."):
            assert forbidden not in js and forbidden not in boot_js


def test_context_lightweight_mode_scanner_item_and_gzip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from moex_agent.analytics.service import (
        build_scanner_item_payload,
        lightweight_context_payload,
    )

    app = create_app(_cfg())
    service: Any = app.state.analytics_service

    def _row(ticker: str) -> dict[str, Any]:
        return {
            "ticker": ticker,
            "price": "123.45",
            "long_score": 61,
            "short_score": 22,
            "indicators": [
                {
                    "index": i,
                    "role_in_ensemble": f"роль {i} — пояснение на русском языке для теста сжатия",
                }
                for i in range(1, 21)
            ],
            "plan_long": {"entry_ru": "вход по триггеру " * 20},
            "plan_short": {"entry_ru": "план снижения " * 20},
            "confluence": {"groups": ["тренд", "объём"] * 30},
            "summary_ru": "Краткое пояснение по бумаге с метриками и вето. " * 60,
        }

    sample_ctx: dict[str, Any] = {
        "as_of": "2026-12-27T10:00:00Z",
        "trading_env": "paper",
        "market_scanner": {
            "tracked_count": 2,
            "breadth": {"pct_above_ma200": "28.3"},
            "items": [_row("LKOH"), _row("SBER")],
        },
    }

    async def fake_context() -> dict[str, Any]:
        return sample_ctx

    monkeypatch.setattr(service, "get_context", fake_context)

    with TestClient(app) as client:
        headers = {"X-API-Key": TOKEN}
        r_full = client.get(
            "/internal/v1/analytics/context", headers={**headers, "Accept-Encoding": "gzip"}
        )
        assert r_full.status_code == 200
        assert r_full.headers.get("content-encoding") == "gzip"
        assert len(r_full.json()["market_scanner"]["items"][0]["indicators"]) == 20

        r_light = client.get(
            "/internal/v1/analytics/context?include_scanner_details=false",
            headers={**headers, "Accept-Encoding": "gzip"},
        )
        assert r_light.status_code == 200
        assert r_light.headers.get("content-encoding") == "gzip"
        ms_light = r_light.json()["market_scanner"]
        assert ms_light["breadth"] == {"pct_above_ma200": "28.3"}
        assert ms_light["details_included"] is False
        for it in ms_light["items"]:
            assert "indicators" not in it
            assert "plan_long" not in it
            assert "plan_short" not in it
            assert "confluence" not in it
            assert it["ticker"] in ("LKOH", "SBER") and it["long_score"] == 61

        assert "indicators" in sample_ctx["market_scanner"]["items"][0]
        assert "details_included" not in sample_ctx["market_scanner"]

        r_item = client.get(
            "/internal/v1/analytics/market/scanner-item?ticker=lkoh", headers=headers
        )
        assert r_item.status_code == 200
        body = r_item.json()
        assert body["found"] is True and body["ticker"] == "LKOH"
        assert body["item"]["ticker"] == "LKOH" and len(body["item"]["indicators"]) == 20

        r_missing = client.get(
            "/internal/v1/analytics/market/scanner-item?ticker=UNKNOWN", headers=headers
        )
        assert r_missing.status_code == 200
        assert r_missing.json() == {
            "as_of": "2026-12-27T10:00:00Z",
            "ticker": "UNKNOWN",
            "found": False,
            "item": None,
            "mcftr_change_5d_pct": None,
            "mcftr_change_20d_pct": None,
        }

        r_bad_param = client.get(
            "/internal/v1/analytics/market/scanner-item?ticker=", headers=headers
        )
        assert r_bad_param.status_code == 422

    assert lightweight_context_payload({"trading_env": "paper"}) == {"trading_env": "paper"}
    weird = {"market_scanner": {"items": ["x", {"ticker": "GAZP", "indicators": [1]}]}}
    lw = lightweight_context_payload(weird)
    assert lw["market_scanner"]["items"] == ["x", {"ticker": "GAZP"}]
    assert weird["market_scanner"]["items"][1] == {"ticker": "GAZP", "indicators": [1]}
    assert build_scanner_item_payload({}, "SBER")["found"] is False


def test_fund_card_endpoint_and_lightweight_fund_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from sqlalchemy import create_engine

    from moex_agent.analytics.service import PostgresAnalyticsService, lightweight_context_payload

    app = create_app(_cfg())
    service: Any = app.state.analytics_service

    async def fake_fund_card(ticker: str) -> dict[str, Any]:
        return {
            "ticker": ticker.strip().upper(),
            "found": True,
            "fund_regime": {"code": "MIXED_FUND"},
        }

    monkeypatch.setattr(service, "get_fund_card", fake_fund_card)

    with TestClient(app) as client:
        headers = {"X-API-Key": TOKEN}
        assert client.get("/internal/v1/analytics/market/fund-card?ticker=LKOH").status_code == 401
        r_ok = client.get("/internal/v1/analytics/market/fund-card?ticker=LKOH", headers=headers)
        assert r_ok.status_code == 200
        assert r_ok.json()["ticker"] == "LKOH" and r_ok.json()["found"] is True
        r_422 = client.get("/internal/v1/analytics/market/fund-card?ticker=", headers=headers)
        assert r_422.status_code == 422

    eng = create_engine("postgresql+psycopg://u:p@127.0.0.1:1/unused?connect_timeout=1")
    try:
        svc = PostgresAnalyticsService(eng, load_default_paper_acceptance=False)

        for bad in ("", "   "):
            with pytest.raises(ValueError):
                asyncio.run(svc.get_fund_card(bad))
    finally:
        eng.dispose()

    ctx_fund = {
        "market_scanner": {
            "items": [{"ticker": "LKOH", "indicators": [1]}],
            "fund_summary_by_ticker": {"LKOH": {"available": True, "fund_score": "61.0"}},
            "fund_overview": {"confluence_count": 3},
        }
    }
    lw_f = lightweight_context_payload(ctx_fund)
    assert lw_f["market_scanner"]["fund_overview"] == {"confluence_count": 3}
    assert lw_f["market_scanner"]["fund_summary_by_ticker"]["LKOH"]["fund_score"] == "61.0"


def test_dashboard_variant_b_terminal_tabs_and_workspace_present() -> None:
    app = create_app(_cfg())
    with TestClient(app) as client:
        html = client.get("/dashboard").text
        js = client.get("/dashboard/dashboard.js").text
        for el_id in (
            "tab-btn-scenarios",
            "tab-btn-outcomes",
            "tab-btn-signals",
            "tab-btn-trades",
            "tab-panel-scenarios",
            "tab-panel-outcomes",
            "tab-panel-signals",
            "tab-panel-trades",
            "today-hero-cards",
            "scenario-cards-list",
            "scenario-filter-author",
            "scenario-filter-status",
            "scenario-filter-ticker",
            "scenario-tag-chips",
            "btn-scenario-clear-filters",
            "btn-scenarios-view-mode",
            "tag-outcomes-chart",
            "chk-auto-refresh",
        ):
            assert f'id="{el_id}"' in html, el_id
        assert 'role="tablist"' in html
        for js_sym in (
            "function switchTab(",
            "scenario-chart-host",
            "sc-target-zone",
            "sc-stop-zone",
            "sc-decision-line",
            "r_multiple",
            "mean_r_multiple",
            "startAutoRefreshTimer",
        ):
            assert js_sym in js, js_sym
