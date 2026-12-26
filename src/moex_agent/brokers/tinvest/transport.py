from __future__ import annotations

import base64
import hashlib
import ssl
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal
from typing import Any, Protocol, TypeVar, cast

import grpc
from pydantic import SecretStr

from moex_agent.brokers.tinvest.gen import common_pb2, marketdata_pb2

R = TypeVar("R")

# Public NUC Minцифры root (CN=Russian Trusted Root CA, valid 2022-03-01..2032-02-27).
# Trust anchor is the pinned SHA-256 below (cross-verified across independent public sources and
# live tbank.ru chain); TLS chain + hostname verification always stay enabled, never insecure.
RUSSIAN_TRUSTED_ROOT_SHA256 = "D26D2D0231B7C39F92CC738512BA54103519E4405D68B5BD703E9788CA8ECF31"


def pinned_root_certificate_pem(pem_bytes: bytes) -> bytes:
    """Validate a candidate NUC root PEM strictly against RUSSIAN_TRUSTED_ROOT_SHA256 pin."""
    try:
        text = pem_bytes.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("Root certificate must be ASCII PEM") from exc
    body = "".join(
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("---")
    )
    try:
        der = base64.b64decode(body, validate=True)
    except ValueError as exc:
        raise ValueError("Root certificate PEM base64 invalid") from exc
    digest = hashlib.sha256(der).hexdigest().upper()
    if digest != RUSSIAN_TRUSTED_ROOT_SHA256:
        raise ValueError(
            f"Root certificate SHA-256 mismatch ({digest[:16]}... != pinned NUC root) - refusing"
        )
    return ssl.DER_cert_to_PEM_cert(der).encode("ascii")


def default_grpc_root_certificates(*, extra_pinned_root_pem: Sequence[bytes] = ()) -> bytes:
    """Build PEM trust anchors from OS trusted CAs plus pinned-verified roots (TLS stays on)."""
    ctx = ssl.create_default_context()
    ctx.load_default_certs(ssl.Purpose.SERVER_AUTH)
    pem_parts = [ssl.DER_cert_to_PEM_cert(der) for der in ctx.get_ca_certs(binary_form=True)]
    for extra in extra_pinned_root_pem:
        pem_parts.append(pinned_root_certificate_pem(extra).decode("ascii"))
    return "".join(pem_parts).encode("ascii")


class BrokerProtocolError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class UnaryTransport(Protocol):
    async def unary(
        self,
        *,
        service: str,
        method: str,
        request: Any,
        response_type: type[R],
        timeout_s: float,
    ) -> R: ...


class MarketStreamTransport(Protocol):
    def open_market_stream(
        self, requests: AsyncIterator[marketdata_pb2.MarketDataRequest], *, timeout_s: float
    ) -> AsyncIterator[marketdata_pb2.MarketDataResponse]: ...


class GrpcAioTransport:
    def __init__(
        self,
        endpoint: str,
        token: SecretStr,
        *,
        channel: grpc.aio.Channel | None = None,
        root_certificates: bytes | None = None,
    ) -> None:
        if not endpoint or token.get_secret_value() == "":
            raise ValueError("Endpoint and non-empty token are required")
        self._endpoint = endpoint
        self._token = token
        self._channel = (
            channel
            if channel is not None
            else grpc.aio.secure_channel(
                endpoint,
                grpc.ssl_channel_credentials(root_certificates=root_certificates),
            )
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}(endpoint={self._endpoint!r})"

    async def close(self) -> None:
        await self._channel.close()

    def _metadata(self) -> tuple[tuple[str, str], ...]:
        return (
            ("authorization", f"Bearer {self._token.get_secret_value()}"),
            ("x-app-name", "moex-agent"),
        )

    async def unary(
        self,
        *,
        service: str,
        method: str,
        request: Any,
        response_type: type[R],
        timeout_s: float,
    ) -> R:
        rpc = self._channel.unary_unary(
            f"/{service}/{method}",
            request_serializer=lambda value: value.SerializeToString(),
            response_deserializer=cast(Any, response_type).FromString,
        )
        return cast(R, await rpc(request, timeout=timeout_s, metadata=self._metadata()))

    async def open_market_stream(
        self, requests: AsyncIterator[marketdata_pb2.MarketDataRequest], *, timeout_s: float
    ) -> AsyncIterator[marketdata_pb2.MarketDataResponse]:
        rpc = self._channel.stream_stream(
            "/tinkoff.public.invest.api.contract.v1.MarketDataStreamService/MarketDataStream",
            request_serializer=lambda value: value.SerializeToString(),
            response_deserializer=marketdata_pb2.MarketDataResponse.FromString,
        )
        call = rpc(requests, timeout=timeout_s, metadata=self._metadata())
        try:
            async for response in call:
                yield cast(marketdata_pb2.MarketDataResponse, response)
        finally:
            call.cancel()

    async def open_unary_stream(
        self,
        *,
        service: str,
        method: str,
        request: Any,
        response_type: type[R],
        timeout_s: float,
    ) -> AsyncIterator[R]:
        """Open a unary-stream RPC over the same TLS-secured channel with Bearer metadata."""
        rpc = self._channel.unary_stream(
            f"/{service}/{method}",
            request_serializer=lambda value: value.SerializeToString(),
            response_deserializer=cast(Any, response_type).FromString,
        )
        call = rpc(request, timeout=timeout_s, metadata=self._metadata())
        try:
            async for response in call:
                yield cast(R, response)
        finally:
            call.cancel()


def quotation_to_decimal(value: common_pb2.Quotation | common_pb2.MoneyValue) -> Decimal:
    if abs(value.nano) >= 1_000_000_000:
        raise BrokerProtocolError("NANO_OUT_OF_RANGE", "Proto nano must have abs < 1e9")
    return Decimal(value.units) + Decimal(value.nano) / Decimal("1000000000")


def decimal_to_quotation(value: Decimal) -> common_pb2.Quotation:
    if not value.is_finite():
        raise BrokerProtocolError("QUOTATION_NON_FINITE", "Decimal price must be finite")
    scaled = value * Decimal("1000000000")
    integral = scaled.to_integral_value()
    if scaled != integral:
        raise BrokerProtocolError("QUOTATION_PRECISION_LOSS", "Price precision exceeds 1e-9")
    whole = int(value)
    nano_total = int(integral)
    nano = nano_total - whole * 1_000_000_000
    return common_pb2.Quotation(units=whole, nano=nano)


def money_value_to_decimal(value: common_pb2.MoneyValue) -> Decimal:
    return quotation_to_decimal(value)
