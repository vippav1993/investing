from __future__ import annotations

from decimal import Decimal
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from moex_agent.core.barriers import PROD_GRPC_ENDPOINTS, SANDBOX_GRPC_ENDPOINTS
from moex_agent.core.enums import AccountKind, AutonomyLevel, TradingEnv


class FeatureFlags(BaseModel):
    """Phase gates for deferred capabilities; unsafe combinations fail schema validation."""

    model_config = ConfigDict(extra="forbid")

    algopack_subscription_confirmed: bool = False
    tick_ofi_enabled: bool = False
    l2_queue_features_enabled: bool = False
    paper_quote_matching_enabled: Literal[False] = False
    ml_models_enabled: Literal[False] = False
    llm_agents_runtime_enabled: Literal[False] = False

    @model_validator(mode="after")
    def check_microstructure_subscription(self) -> Self:
        if (self.tick_ofi_enabled or self.l2_queue_features_enabled) and not (
            self.algopack_subscription_confirmed
        ):
            raise ValueError("AlgoPack tick-OFI / L2 queue features require confirmed subscription")
        return self

    def tick_ofi_permitted(self) -> bool:
        return self.algopack_subscription_confirmed and self.tick_ofi_enabled


class Settings(BaseSettings):
    """Environment settings. CAPITAL is intentionally unset (capital-agnostic per user directive)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
        case_sensitive=False,
    )

    trading_env: TradingEnv = TradingEnv.PAPER
    broker_grpc_endpoint: str = "sandbox-invest-public-api.tbank.ru:443"
    capital_rub: Decimal | None = Field(default=None, gt=0)
    account_kind: AccountKind = AccountKind.BROKERAGE
    investor_qualification: Literal["NON_QUAL", "QUAL"] = "NON_QUAL"
    dedicated_account: bool = True
    autonomy: AutonomyLevel = AutonomyLevel.L2
    trade_weekends: bool = False
    evening_session_enabled: bool = False
    database_url: SecretStr
    api_token: SecretStr
    app_db_user: str = Field(default="moex_app", min_length=1)
    live_trading_ack: bool = False
    llm_monthly_budget_rub: Decimal = Field(default=Decimal("3000"), gt=0)

    @model_validator(mode="after")
    def check_env_and_endpoint(self) -> Self:
        if not self.dedicated_account:
            raise ValueError("DEDICATED_ACCOUNT must be True")
        if self.evening_session_enabled:
            raise ValueError("Evening session is disabled until Phase 1 completion")
        if (
            self.trading_env == TradingEnv.LIVE
            and self.broker_grpc_endpoint not in PROD_GRPC_ENDPOINTS
        ):
            raise ValueError("TRADING_ENV=live requires production gRPC endpoint")
        if self.trading_env == TradingEnv.SANDBOX and self.broker_grpc_endpoint not in (
            SANDBOX_GRPC_ENDPOINTS
        ):
            raise ValueError("TRADING_ENV=sandbox requires sandbox gRPC endpoint")
        return self
