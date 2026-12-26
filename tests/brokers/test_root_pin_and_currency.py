from __future__ import annotations

import asyncio
import base64
import hashlib
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from moex_agent.brokers.tinvest.gen import common_pb2, operations_pb2
from moex_agent.brokers.tinvest.read_client import (
    TInvestBrokerClient,
    TInvestSandboxBrokerClient,
)
from moex_agent.brokers.tinvest.transport import (
    RUSSIAN_TRUSTED_ROOT_SHA256,
    GrpcAioTransport,
    default_grpc_root_certificates,
    pinned_root_certificate_pem,
)

ROOT = Path(__file__).resolve().parents[2]
NUC_PEM_PATH = ROOT / "infra" / "certs" / "russian-trusted-root-ca.crt"


def test_pinned_nuc_root_verification_and_tamper_rejection() -> None:
    raw = NUC_PEM_PATH.read_bytes()
    canonical = pinned_root_certificate_pem(raw)
    assert canonical.startswith(b"-----BEGIN CERTIFICATE-----")
    body = b"".join(line for line in canonical.splitlines() if line and not line.startswith(b"---"))
    der = base64.b64decode(body, validate=True)
    assert hashlib.sha256(der).hexdigest().upper() == RUSSIAN_TRUSTED_ROOT_SHA256

    with pytest.raises(ValueError, match="ASCII PEM"):
        pinned_root_certificate_pem(b"\xff\xfe\x80")
    with pytest.raises(ValueError, match="base64 invalid"):
        pinned_root_certificate_pem(
            b"-----BEGIN CERTIFICATE-----\n!!!invalid!!!\n-----END CERTIFICATE-----\n"
        )

    text = raw.decode("ascii")
    lines = text.splitlines()
    target = lines[3]
    idx = 30
    orig_char = target[idx]
    new_char = "A" if orig_char != "A" else "B"
    lines[3] = target[:idx] + new_char + target[idx + 1 :]
    tampered = ("\n".join(lines) + "\n").encode("ascii")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        pinned_root_certificate_pem(tampered)

    bundle = default_grpc_root_certificates(extra_pinned_root_pem=[raw])
    assert canonical.strip() in bundle
    base_only = default_grpc_root_certificates()
    assert base_only.startswith(b"-----BEGIN CERTIFICATE-----")

    async def check_channel() -> None:
        token_val = "unit-test-token-never-real"
        tr = GrpcAioTransport(
            "sandbox-invest-public-api.tbank.ru:443",
            SecretStr(token_val),
            root_certificates=bundle,
        )
        try:
            assert token_val not in repr(tr)
            assert token_val not in str(tr._metadata() if False else repr(tr))
        finally:
            await tr.close()
        with pytest.raises(ValueError):
            GrpcAioTransport("sandbox-invest-public-api.tbank.ru:443", SecretStr(""))

    asyncio.run(check_channel())


class _FakeUnary:
    def __init__(
        self,
        positions: operations_pb2.PositionsResponse,
        portfolio: operations_pb2.PortfolioResponse,
    ) -> None:
        self.positions = positions
        self.portfolio = portfolio

    async def unary(
        self,
        *,
        service: str,
        method: str,
        request: Any,
        response_type: type[Any],
        timeout_s: float,
    ) -> Any:
        if method in ("GetSandboxPositions", "GetPositions"):
            return self.positions
        if method in ("GetSandboxPortfolio", "GetPortfolio"):
            return self.portfolio
        raise AssertionError(f"unexpected method {method}")


def test_sandbox_and_live_broker_client_currency_case_regression() -> None:
    positions = operations_pb2.PositionsResponse(
        money=[
            common_pb2.MoneyValue(currency="rub", units=1_000_000),
            common_pb2.MoneyValue(currency="USD", units=50),
        ],
        blocked=[common_pb2.MoneyValue(currency="rUb", units=250, nano=500_000_000)],
    )
    portfolio = operations_pb2.PortfolioResponse(
        total_amount_portfolio=common_pb2.MoneyValue(currency="rub", units=1_000_250)
    )
    tr = _FakeUnary(positions, portfolio)

    sb_client = TInvestSandboxBrokerClient(tr, lot_sizes={})
    cash = asyncio.run(sb_client.fetch_cash("SB-ACC-1"))
    assert cash.free_cash_rub == Decimal("1000000")
    assert cash.reserved_for_orders_rub == Decimal("250.5")
    assert cash.total_cash_rub == Decimal("1000250.5")
    assert cash.liquid_portfolio_rub == Decimal("1000250")

    up_pos = operations_pb2.PositionsResponse(
        money=[common_pb2.MoneyValue(currency="RUB", units=500)],
        blocked=[],
    )
    up_pf = operations_pb2.PortfolioResponse(
        total_amount_portfolio=common_pb2.MoneyValue(currency="RUB", units=500)
    )
    live_client = TInvestBrokerClient(_FakeUnary(up_pos, up_pf), lot_sizes={})
    cash2 = asyncio.run(live_client.fetch_cash("LIVE-ACC-1"))
    assert cash2.free_cash_rub == Decimal("500")
    assert cash2.total_cash_rub == Decimal("500")
