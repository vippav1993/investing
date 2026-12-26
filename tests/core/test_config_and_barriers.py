from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from moex_agent.core.barriers import (
    LiveBarrierError,
    StartupBarrierContext,
    check_startup_barriers,
    partial_cash_withdrawal_allowed_after_kill_switch,
)
from moex_agent.core.config import FeatureFlags, Settings
from moex_agent.core.enums import AccountKind, AutonomyLevel, KillSwitchMode, TradingEnv


def _settings_kwargs(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "_env_file": None,
        "database_url": SecretStr("postgresql+psycopg://role:" + "pw12345678" + "@db:5432/moex"),
        "api_token": SecretStr("api" + "-token-secret-value-987654321"),
        "broker_grpc_endpoint": "sandbox-invest-public-api.tbank.ru:443",
        "trading_env": TradingEnv.PAPER,
    }
    base.update(kw)
    return base


def test_settings_defaults_capital_unbound_and_safe() -> None:
    s = Settings(**_settings_kwargs())
    assert s.capital_rub is None  # user directive: no fixed capital binding
    assert s.dedicated_account is True
    assert s.trade_weekends is False
    assert s.evening_session_enabled is False
    assert s.investor_qualification == "NON_QUAL"
    assert s.live_trading_ack is False
    assert str(s.llm_monthly_budget_rub) == "3000"
    assert "pw12345678" not in repr(s)
    assert "api-token-secret-value" not in repr(s)
    assert "**********" in repr(s)


def test_settings_validation_guards() -> None:
    with pytest.raises(ValidationError):
        Settings(**_settings_kwargs(dedicated_account=False))
    with pytest.raises(ValidationError):
        Settings(**_settings_kwargs(evening_session_enabled=True))
    with pytest.raises(ValidationError):
        Settings(**_settings_kwargs(capital_rub=0))
    with pytest.raises(ValidationError):
        Settings(**_settings_kwargs(trading_env=TradingEnv.LIVE))  # sandbox URL with live env
    with pytest.raises(ValidationError):
        Settings(
            **_settings_kwargs(
                trading_env=TradingEnv.SANDBOX,
                broker_grpc_endpoint="invest-public-api.tbank.ru:443",
            )
        )
    with pytest.raises(ValidationError):
        Settings(**_settings_kwargs(unknown_setting="x"))


def test_settings_string_env_booleans_from_docker_compose(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEDICATED_ACCOUNT", "true")
    monkeypatch.setenv("EVENING_SESSION_ENABLED", "false")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://role:pw12345678@db:5432/moex")
    monkeypatch.setenv("API_TOKEN", "api-token-from-env-123456")
    s = Settings(_env_file=None)
    assert s.dedicated_account is True and s.evening_session_enabled is False
    monkeypatch.setenv("DEDICATED_ACCOUNT", "false")
    with pytest.raises(ValidationError, match="DEDICATED_ACCOUNT"):
        Settings(_env_file=None)
    monkeypatch.setenv("DEDICATED_ACCOUNT", "true")
    monkeypatch.setenv("EVENING_SESSION_ENABLED", "true")
    with pytest.raises(ValidationError, match="Evening session"):
        Settings(_env_file=None)


def test_feature_flags_algapack_gate() -> None:
    f = FeatureFlags()
    assert f.tick_ofi_permitted() is False
    with pytest.raises(ValidationError, match="AlgoPack"):
        FeatureFlags(tick_ofi_enabled=True, algopack_subscription_confirmed=False)
    with pytest.raises(ValidationError, match="AlgoPack"):
        FeatureFlags(l2_queue_features_enabled=True)
    ok = FeatureFlags(tick_ofi_enabled=True, algopack_subscription_confirmed=True)
    assert ok.tick_ofi_permitted() is True
    assert ok.l2_queue_features_enabled is False
    assert FeatureFlags().paper_quote_matching_enabled is False
    assert FeatureFlags(paper_quote_matching_enabled=True).paper_quote_matching_enabled is True
    with pytest.raises(ValidationError):
        FeatureFlags(ml_models_enabled=True)


def _barrier_ctx(**kw: Any) -> StartupBarrierContext:
    d: dict[str, Any] = {
        "trading_env": TradingEnv.PAPER,
        "broker_grpc_endpoint": "invest-public-api.tbank.ru:443",
        "execution_adapter_kind": "PAPER",
        "token_kind": "READ_ONLY",
        "dedicated_account": True,
        "dedicated_account_id_matches": True,
        "live_trading_ack": False,
        "initial_reconcile_ok": False,
        "kill_switch_mode": KillSwitchMode.NORMAL,
        "autonomy": AutonomyLevel.L2,
        "prod_trading_token_present": False,
        "prod_token_in_agent_env": False,
    }
    d.update(kw)
    return StartupBarrierContext(**d)


def _expect_barrier(ctx: StartupBarrierContext, code: str) -> None:
    with pytest.raises(LiveBarrierError) as ei:
        check_startup_barriers(ctx)
    assert ei.value.rule_code == code


def _live_ok(**kw: Any) -> StartupBarrierContext:
    d: dict[str, Any] = {
        "trading_env": TradingEnv.LIVE,
        "broker_grpc_endpoint": "invest-public-api.tbank.ru:443",
        "execution_adapter_kind": "TINVEST_LIVE",
        "token_kind": "FULL_ACCESS_ACCOUNT_SCOPED",
        "dedicated_account": True,
        "dedicated_account_id_matches": True,
        "live_trading_ack": True,
        "initial_reconcile_ok": True,
        "kill_switch_mode": KillSwitchMode.NORMAL,
        "autonomy": AutonomyLevel.L2,
        "prod_trading_token_present": True,
        "prod_token_in_agent_env": False,
    }
    d.update(kw)
    return StartupBarrierContext(**d)


def test_barrier_cases_paper_and_sandbox() -> None:
    check_startup_barriers(_barrier_ctx())
    _expect_barrier(
        _barrier_ctx(prod_trading_token_present=True), "B2_PROD_TRADING_TOKEN_OUTSIDE_LIVE"
    )
    _expect_barrier(
        _barrier_ctx(execution_adapter_kind="TINVEST_LIVE"), "B1_PAPER_ADAPTER_REQUIRED"
    )
    _expect_barrier(_barrier_ctx(prod_token_in_agent_env=True), "B2_PROD_TOKEN_IN_AGENT_ENV")
    _expect_barrier(
        _barrier_ctx(trading_env=TradingEnv.BACKTEST, prod_token_in_agent_env=True),
        "B2_PROD_TOKEN_IN_AGENT_ENV",
    )
    check_startup_barriers(_barrier_ctx(trading_env=TradingEnv.BACKTEST, broker_grpc_endpoint=""))
    check_startup_barriers(
        _barrier_ctx(
            trading_env=TradingEnv.SANDBOX,
            broker_grpc_endpoint="sandbox-invest-public-api.tbank.ru:443",
            token_kind="SANDBOX",
            execution_adapter_kind="TINVEST_SANDBOX",
        )
    )
    _expect_barrier(
        _barrier_ctx(trading_env=TradingEnv.SANDBOX, token_kind="SANDBOX"),
        "B3_SANDBOX_ENDPOINT_MISMATCH",
    )
    _expect_barrier(
        _barrier_ctx(
            trading_env=TradingEnv.SANDBOX,
            broker_grpc_endpoint="sandbox-invest-public-api.tbank.ru:443",
            token_kind="READ_ONLY",
        ),
        "B2_SANDBOX_TOKEN_REQUIRED",
    )


def test_barrier_cases_live() -> None:
    check_startup_barriers(_live_ok())
    check_startup_barriers(
        _live_ok(autonomy=AutonomyLevel.L1, broker_grpc_endpoint="invest-public-api.tinkoff.ru:443")
    )
    _expect_barrier(_live_ok(execution_adapter_kind="PAPER"), "B1_LIVE_ADAPTER_MISMATCH")
    _expect_barrier(
        _live_ok(broker_grpc_endpoint="sandbox-invest-public-api.tbank.ru:443"),
        "B3_LIVE_URL_NOT_PROD",
    )
    _expect_barrier(_live_ok(token_kind="READ_ONLY"), "B2_PROD_TOKEN_NOT_ACCOUNT_SCOPED_FULL")
    _expect_barrier(_live_ok(token_kind="SANDBOX"), "B2_PROD_TOKEN_NOT_ACCOUNT_SCOPED_FULL")
    _expect_barrier(_live_ok(prod_trading_token_present=False), "B2_PROD_TOKEN_MISSING")
    _expect_barrier(_live_ok(dedicated_account=False), "B3_DEDICATED_ACCOUNT_VIOLATED")
    _expect_barrier(_live_ok(dedicated_account_id_matches=False), "B3_DEDICATED_ACCOUNT_VIOLATED")
    _expect_barrier(_live_ok(kill_switch_mode=KillSwitchMode.HALT_NEW), "B4_KILL_SWITCH_NOT_NORMAL")
    _expect_barrier(_live_ok(initial_reconcile_ok=False), "B4_INITIAL_RECONCILE_MISSING")
    _expect_barrier(_live_ok(live_trading_ack=False), "B4_LIVE_TRADING_ACK_MISSING")
    _expect_barrier(_live_ok(autonomy=AutonomyLevel.L3), "B4_AUTONOMY_L3_NOT_AT_LIVE_START")
    _expect_barrier(_live_ok(prod_token_in_agent_env=True), "B2_PROD_TOKEN_IN_AGENT_ENV")


def test_iis3_partial_withdrawal_blocked_after_kill_switch() -> None:
    assert partial_cash_withdrawal_allowed_after_kill_switch(AccountKind.BROKERAGE) is True
    assert partial_cash_withdrawal_allowed_after_kill_switch(AccountKind.IIS3) is False


def test_dotenv_compose_keys_ignored_but_validation_and_forbid_preserved(
    tmp_path: Any,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "POSTGRES_DB=moex",
                "POSTGRES_USER=moex_owner",
                "POSTGRES_PASSWORD=compose-pg-secret",
                "APP_DB_PASSWORD=compose-app-secret",
                "DB_PORT=5432",
                "API_PORT=8000",
                "APP_DB_USER=moex_app",
                "DATABASE_URL=postgresql+psycopg://moex_owner:pw12345678@127.0.0.1:5432/moex",
                "API_TOKEN=token-from-dotenv-123456789",
                "TRADING_ENV=paper",
                "EVENING_SESSION_ENABLED=false",
                "",
            ]
        ),
        encoding="utf-8",
    )
    s = Settings(_env_file=str(env_file))
    assert s.trading_env == TradingEnv.PAPER and s.database_url is not None
    assert s.api_token.get_secret_value() == "token-from-dotenv-123456789"

    with pytest.raises(ValidationError):
        Settings(_env_file=str(env_file), unknown_setting="x")

    env_bad = tmp_path / ".env.bad"
    env_bad.write_text(
        env_file.read_text(encoding="utf-8").replace(
            "EVENING_SESSION_ENABLED=false", "EVENING_SESSION_ENABLED=true"
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        Settings(_env_file=str(env_bad))
