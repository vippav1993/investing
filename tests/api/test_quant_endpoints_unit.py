from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient
from pydantic import SecretStr

from moex_agent.analytics.portfolio_quant import compute_account_reconciliation
from moex_agent.analytics.quant_cycles import enrich_cycle
from moex_agent.api.main import create_app
from moex_agent.core.config import Settings

TOKEN = "quant-unit-token-abcdef1234567890"
NOW = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)


def _cfg() -> Settings:
    return Settings(
        _env_file=None,
        database_url=SecretStr("postgresql+psycopg://u:p@127.0.0.1:1/unused_db"),
        api_token=SecretStr(TOKEN),
    )


def _fake_bundle() -> dict:
    cycles = []
    for i, net in enumerate((Decimal("100"), Decimal("-50"), Decimal("200"))):
        base = {
            "cycle_id": f"c-{i}",
            "account_id": "acc-1",
            "instrument_uid": "uid-1",
            "ticker": "SBER",
            "sector": "финансы",
            "strategy_id": "trio_trend_pullback_5m_v1",
            "direction": "LONG" if i != 1 else "SHORT",
            "status": "CLOSED",
            "opened_at": NOW + timedelta(minutes=i * 20),
            "closed_at": NOW + timedelta(minutes=i * 20 + 10),
            "entry_vwap": Decimal("100"),
            "exit_vwap": Decimal("101"),
            "lot_size": 1,
            "opened_lots": 10,
            "open_lots": 0,
            "peak_lots": 10,
            "peak_shares": 10,
            "entry_principal_rub": Decimal("1000"),
            "exit_principal_rub": Decimal("1010"),
            "gross_realized_pnl_rub": net,
            "net_pnl_rub": net,
            "realized_costs_rub": Decimal("0"),
            "commission_rub": Decimal("0"),
            "fill_details": [],
        }
        cycles.append(
            enrich_cycle(
                base,
                initial_stop_price=Decimal("90"),
                entry_atr=Decimal("1.5"),
                version_id="sandbox-trio-v1",
                entry_source="L2_HUMAN",
                exit_reason="SIGNAL_FLAT",
                regime_code="RANGE",
                bars_during=[],
            )
        )

    strategies = []
    for idx, sid in enumerate(
        ("trio_trend_pullback_5m_v1", "trio_donchian_rvol_5m_v1", "trio_bb_rsi_reversion_5m_v1")
    ):
        sc = {
            "strategy_id": sid,
            "account_id": f"acc-{idx + 1}",
            "label_ru": f"S{idx + 1} — стратегия",
            "equity_rub": Decimal("1000000") + (Decimal("50") if idx == 0 else Decimal("0")),
            "cash_rub": Decimal("1000000"),
            "mark_value_signed_rub": Decimal("50") if idx == 0 else Decimal("0"),
            "day_pnl_rub": Decimal("50") if idx == 0 else Decimal("0"),
            "external_flow_total_rub": Decimal("1000000"),
            "day_start_equity_rub": Decimal("1000000"),
            "initial_cash_rub": Decimal("1000000"),
            "enriched_cycles": cycles if idx == 0 else [],
            "open_positions": [],
            "trio_summary": {
                "l2_cards_day": {"issued": 1, "used": 1, "expired": 0},
                "signals_day": {"LONG": 1},
                "top_risk_reject_codes_day": [],
                "auto_stops_day": 0,
            },
            "current_code_version": "sandbox-trio-v1",
        }
        sc["reconciliation"] = compute_account_reconciliation(sc)
        strategies.append(sc)

    health = {
        "stale": False,
        "agent_state": "SCHEDULED_STOPPED",
        "agent_label_ru": "Окно песочницы остановлено штатно",
        "kill_switch_mode": "NORMAL",
        "kill_switch_normal": True,
        "unresolved_reconcile_incidents": 0,
        "stale_banner_ru": None,
        "outside_window_note_ru": "Ночь",
    }
    return {
        "as_of": NOW.isoformat(),
        "as_of_dt": NOW,
        "initial_cash_rub": Decimal("1000000"),
        "strategies": strategies,
        "bars_map": {},
        "daily_bars": [],
        "mcftr_for_beta": [],
        "sector_map": {},
        "session_close_by_date": {},
        "lot_size_by_uid": {"uid-1": 1},
        "trials": {
            "total_n_trials": 0,
            "family_counts": {},
            "family_completed_counts": {},
            "recent_trials": [],
            "latest_is_oos_by_strategy": {},
            "backtest_summaries": [],
        },
        "trading_dates": [],
        "daily_mtm": {"by_strategy": {}, "portfolio": []},
        "kernel_limits": {
            "gross_leverage_max": "1",
            "max_ticker": "0.1",
            "max_sector": "0.25",
            "max_daily_loss": "0.02",
        },
        "s0_snapshot": None,
        "health": health,
        "l2_source": {
            "cards": [],
            "revoked_nonces": set(),
            "audit_events": [],
            "orders": [],
            "fills": [],
            "reason_by_order_uuid": {},
            "lot_size_by_uid": {},
            "risk_reject_top": [],
            "total_rejected_open_count": 0,
            "rejected_open_signals": [],
            "excluded_non_trio_approvals_count": 0,
            "excluded_drill_trio_approvals_count": 0,
        },
        "asset_daily_bars": {},
        "avg_comm_bps_per_side": Decimal("4"),
        "cycles_by_nonce": {},
        "chart_autostop_markers": [],
        "universe_summary": {},
    }


def test_quant_get_endpoints_http200_auth_and_finite_json_and_static_routes() -> None:
    app = create_app(_cfg())
    app.state.quant_bundle_cache = (time.monotonic(), _fake_bundle())
    app.state.quant_journal_events_cache = (time.monotonic(), [])

    gets = [
        "/internal/v1/analytics/quant/overview",
        "/internal/v1/analytics/quant/strategy-deep",
        "/internal/v1/analytics/quant/risk-exposure",
        "/internal/v1/analytics/quant/l2-execution",
        "/internal/v1/analytics/quant/pipeline",
    ]
    with TestClient(app) as client:
        for g in gets:
            assert client.get(g).status_code == 401
            assert client.get(g, headers={"X-API-Key": "bad"}).status_code == 401
            r = client.get(g, headers={"X-API-Key": TOKEN})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body.get("configured") is True
            raw = json.dumps(body, allow_nan=False, ensure_ascii=False)
            assert "NaN" not in raw and "Infinity" not in raw

        ov = client.get(
            "/internal/v1/analytics/quant/overview", headers={"X-API-Key": TOKEN}
        ).json()
        assert ov["sandbox_badge"] == "ПЕСОЧНИЦА"
        m = ov["portfolio"]["metrics_by_period"]["all"]
        assert m["closed_cycles"] == 3
        # Empty L2 group -> null win_rate and pf (never 0% and never Infinity number).
        l2 = client.get(
            "/internal/v1/analytics/quant/l2-execution", headers={"X-API-Key": TOKEN}
        ).json()
        assert l2["selection_bias"]["group_clicked_actual"]["n_cycles"] == 0
        assert l2["selection_bias"]["group_clicked_actual"]["win_rate"] is None
        assert l2["selection_bias"]["verdict_tone"] == "neutral"

        html = client.get("/dashboard")
        assert (
            html.status_code == 200
            and 'id="tab-btn-quant"' in html.text
            and 'src="/dashboard/quant_dashboard.js"' in html.text
        )
        qjs = client.get("/dashboard/quant_dashboard.js")
        assert (
            qjs.status_code == 200 and "style-src 'self'" in qjs.headers["content-security-policy"]
        )
        assert "no-store" in qjs.headers["cache-control"]


def test_governance_posts_fail_closed_503_when_db_down_never_fake_success() -> None:
    app = create_app(_cfg())
    h = {"X-API-Key": TOKEN}
    with TestClient(app) as client:
        r1 = client.post(
            "/internal/v1/quant-governance/proposals",
            json={
                "kind": "param_change",
                "target_strategy_id": "trio_trend_pullback_5m_v1",
                "title": "Тест недоступности БД",
                "diff": {"rsi_long_max": "42"},
                "rationale": "проверка",
                "risk_note": "риск",
                "context": {},
            },
            headers=h,
        )
        # Connection refused (port 1) -> must return non-2xx error (503/500), never 200 ok.
        assert r1.status_code >= 400 and r1.status_code != 401

        # Invalid kind -> strict Pydantic 422 without touching DB
        r_bad = client.post(
            "/internal/v1/quant-governance/proposals",
            json={
                "kind": "nuke",
                "target_strategy_id": "x",
                "title": "bad",
                "diff": {},
                "rationale": "12345",
            },
            headers=h,
        )
        assert r_bad.status_code == 422

        # governance routes do NOT accept GET (read-only analytics namespace unchanged)
        assert client.get("/internal/v1/quant-governance/proposals", headers=h).status_code == 405
