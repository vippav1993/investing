from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from moex_agent.core.enums import AccountKind, AutonomyLevel, KillSwitchMode, TradingEnv

# ref: https://github.com/RussianInvestments/investAPI/blob/3eaf23a25f598fe483c913184acdbd9132bc68d2/src/docs/grpc.md (verified 2026-12-24)
# tbank.ru endpoints verified via DNS/TCP on 2026-12-24 (same IP 178.130.128.33).
PROD_GRPC_ENDPOINTS = frozenset(
    {"invest-public-api.tbank.ru:443", "invest-public-api.tinkoff.ru:443"}
)
SANDBOX_GRPC_ENDPOINTS = frozenset(
    {"sandbox-invest-public-api.tbank.ru:443", "sandbox-invest-public-api.tinkoff.ru:443"}
)


class LiveBarrierError(ValueError):
    def __init__(self, rule_code: str, message: str) -> None:
        super().__init__(f"{rule_code}: {message}")
        self.rule_code = rule_code


class StartupBarrierContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trading_env: TradingEnv
    broker_grpc_endpoint: str
    execution_adapter_kind: str = Field(min_length=1)
    token_kind: str = Field(min_length=1)
    dedicated_account: bool
    dedicated_account_id_matches: bool
    live_trading_ack: bool
    initial_reconcile_ok: bool
    kill_switch_mode: KillSwitchMode
    autonomy: AutonomyLevel
    prod_trading_token_present: bool
    prod_token_in_agent_env: bool


def check_startup_barriers(ctx: StartupBarrierContext) -> None:
    """Enforce §8's 4 barriers before allowing any live or sandbox execution startup."""
    if ctx.prod_token_in_agent_env:
        raise LiveBarrierError(
            "B2_PROD_TOKEN_IN_AGENT_ENV", "Prod token must never exist in agent env/FS"
        )

    if ctx.trading_env in (TradingEnv.BACKTEST, TradingEnv.REPLAY, TradingEnv.PAPER):
        if ctx.prod_trading_token_present:
            raise LiveBarrierError(
                "B2_PROD_TRADING_TOKEN_OUTSIDE_LIVE",
                "Prod trading token must be physically absent in backtest/replay/paper",
            )
        if ctx.execution_adapter_kind != "PAPER":
            raise LiveBarrierError(
                "B1_PAPER_ADAPTER_REQUIRED",
                "backtest/replay/paper must use PaperExecutionAdapter or in-process engine",
            )
        return

    if ctx.trading_env == TradingEnv.SANDBOX:
        if ctx.broker_grpc_endpoint not in SANDBOX_GRPC_ENDPOINTS:
            raise LiveBarrierError(
                "B3_SANDBOX_ENDPOINT_MISMATCH", "Sandbox requires sandbox gRPC URL"
            )
        if ctx.token_kind != "SANDBOX":  # noqa: S105 - permission class label, not a secret
            raise LiveBarrierError("B2_SANDBOX_TOKEN_REQUIRED", "Sandbox requires a Sandbox token")
        return

    # Remaining branch is TradingEnv.LIVE.
    if ctx.execution_adapter_kind != "TINVEST_LIVE":
        raise LiveBarrierError(
            "B1_LIVE_ADAPTER_MISMATCH", "live requires TINVEST_LIVE adapter, not paper"
        )
    if ctx.broker_grpc_endpoint not in PROD_GRPC_ENDPOINTS:
        raise LiveBarrierError("B3_LIVE_URL_NOT_PROD", "live requires production gRPC endpoint")
    if ctx.token_kind != "FULL_ACCESS_ACCOUNT_SCOPED":  # noqa: S105 - class label, not a secret
        raise LiveBarrierError(
            "B2_PROD_TOKEN_NOT_ACCOUNT_SCOPED_FULL",
            "live prod token must be full-access scoped to the dedicated account (token.md)",
        )
    if not ctx.prod_trading_token_present:
        raise LiveBarrierError(
            "B2_PROD_TOKEN_MISSING", "live requires prod trading token mounted by human"
        )
    if not ctx.dedicated_account or not ctx.dedicated_account_id_matches:
        raise LiveBarrierError(
            "B3_DEDICATED_ACCOUNT_VIOLATED", "DEDICATED_ACCOUNT=true and exact ID match required"
        )
    if ctx.kill_switch_mode != KillSwitchMode.NORMAL:
        raise LiveBarrierError(
            "B4_KILL_SWITCH_NOT_NORMAL", "kill_switch must be NORMAL to enter live"
        )
    if not ctx.initial_reconcile_ok:
        raise LiveBarrierError(
            "B4_INITIAL_RECONCILE_MISSING", "Full reconcile required before live READY"
        )
    if not ctx.live_trading_ack:
        raise LiveBarrierError("B4_LIVE_TRADING_ACK_MISSING", "Human LIVE_TRADING_ACK is required")
    if ctx.autonomy not in (AutonomyLevel.L1, AutonomyLevel.L2):
        raise LiveBarrierError(
            "B4_AUTONOMY_L3_NOT_AT_LIVE_START", "Live starts in L1 or L2 only (canary L2)"
        )


def partial_cash_withdrawal_allowed_after_kill_switch(account_kind: AccountKind) -> bool:
    """IIS-3: partial cash withdrawal after kill-switch is forbidden (cash stays on IIS, §1)."""
    return account_kind is not AccountKind.IIS3
