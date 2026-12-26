"""IP-pinned HTTPS fetcher for Phase 2 read-only research (DNS rebinding safe, TLS never weakened).

ADR-0007 / THREAT_MODEL T-23 enforcement:
- `validate_and_resolve_public_ips` validates scheme (`https`), userinfo, dot-boundary domain whitelist
  and EVERY resolved IP against SSRF ranges and returns the exact validated IP list from ONE resolver
  call (no TOCTOU second lookup between validation and socket connect).
- `PinnedIPNetworkBackend.connect_tcp` verifies the origin host requested by httpcore matches the
  expected validated hostname and opens the TCP socket to the pinned IP — never re-resolving DNS.
  `connect_unix_socket` is hard-forbidden.
- TLS uses an explicit `SSLContext` with `verify_mode == CERT_REQUIRED` and `check_hostname=True`
  (a context with `CERT_NONE` or `check_hostname=False` is refused in constructor). SNI and SAN checks
  use the ORIGINAL domain from the request URL (performed by httpcore `AsyncHTTPConnection` from origin).
- Redirects are never followed automatically: manual bounded loop, `urljoin`, and EVERY new hop runs
  full `validate_and_resolve_public_ips` + its own pinned socket connection.
- Size limits: `validate_download_limits` checks upfront `Content-Length <= max_bytes` and timeout bounds,
  and the stream reader counts actual received bytes, aborting immediately when total `> max_bytes`.
- On 2xx with non-empty extracted text, raw body cassette (`HTTP_NEWS`) and `documents` row commit in ONE
  DB transaction. On non-2xx the raw cassette is still recorded for audit, `documents` is NOT polluted.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import ssl
from collections.abc import Iterable
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpcore
from httpcore._backends.auto import AutoBackend
from sqlalchemy import text
from sqlalchemy.engine import Engine

from moex_agent.agents.security import (
    Resolver,
    SecurityGuardError,
    normalize_whitespace,
    validate_and_resolve_public_ips,
    validate_download_limits,
)
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.time import ClockPort, SystemClock, ensure_utc
from moex_agent.research.documents_store import StoredDocument, insert_document_on_conn

_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})


class FetchTransportError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class PinnedIPNetworkBackend(httpcore.AsyncNetworkBackend):
    def __init__(
        self,
        *,
        expected_host: str,
        pinned_ip: str,
        delegate: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self.expected_host = expected_host.lower().rstrip(".")
        self.pinned_ip = pinned_ip
        self.delegate: httpcore.AsyncNetworkBackend = (
            delegate if delegate is not None else AutoBackend()
        )
        self.tcp_connects: list[tuple[str, str, int]] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        clean_host = host.lower().rstrip(".")
        if clean_host != self.expected_host:
            raise SecurityGuardError(
                "PINNED_HOST_MISMATCH",
                f"Transport pinned to {self.expected_host}, got {clean_host}",
            )
        self.tcp_connects.append((clean_host, self.pinned_ip, port))
        return await self.delegate.connect_tcp(
            self.pinned_ip,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise SecurityGuardError("PINNED_UNIX_SOCKET_FORBIDDEN", path)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class _HtmlTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in ("script", "style", "noscript"):
            self._skip_depth += 1
        elif low in ("p", "div", "br", "tr", "li", "h1", "h2", "h3", "section", "article"):
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in ("script", "style", "noscript") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self.parts.append(data)


def extract_html_text(raw_html: str) -> str:
    parser = _HtmlTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return normalize_whitespace("".join(parser.parts))


@dataclass(frozen=True, slots=True)
class _HopResult:
    current_url: str
    status_code: int
    content_type: str | None
    body: bytes
    text_content: str
    pinned_ip: str
    next_url: str | None


@dataclass(frozen=True, slots=True)
class FetchedHttpResource:
    initial_url: str
    final_url: str
    url_chain: list[str]
    status_code: int
    content_type: str | None
    body: bytes
    text_content: str
    pinned_ips_per_hop: list[str]
    duration_ms: int
    cassette_id: str | None
    document: StoredDocument | None


class PinnedHttpFetcher:
    def __init__(
        self,
        *,
        allowed_domains: frozenset[str],
        max_bytes: int = 5_000_000,
        max_redirects: int = 5,
        timeout_seconds: float = 15.0,
        max_timeout_seconds: float = 15.0,
        resolver: Resolver | None = None,
        clock: ClockPort | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        if not allowed_domains:
            raise SecurityGuardError("DOMAIN_WHITELIST_EMPTY", "Fetcher whitelist cannot be empty")
        if max_bytes < 1024 or max_redirects < 0:
            raise ValueError("max_bytes >= 1024 and max_redirects >= 0 required")
        if not (0 < timeout_seconds <= max_timeout_seconds):
            raise ValueError("timeout_seconds must be in (0, max_timeout_seconds]")
        ctx = (
            ssl_context
            if ssl_context is not None
            else ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        )
        if ctx.verify_mode != ssl.CERT_REQUIRED:
            raise ValueError("SSL context must use CERT_REQUIRED (TLS verification mandatory)")
        if not ctx.check_hostname:
            raise ValueError("SSL context must enable check_hostname=True")
        self.allowed_domains = frozenset(allowed_domains)
        self.max_bytes = int(max_bytes)
        self.max_redirects = int(max_redirects)
        self.timeout_seconds = float(timeout_seconds)
        self.max_timeout_seconds = float(max_timeout_seconds)
        self.resolver = resolver
        self.clock = clock if clock is not None else SystemClock()
        self.ssl_context = ctx

    async def fetch_and_persist(
        self,
        engine: Engine,
        *,
        url: str,
        source: str,
        cassette_set: str = "research-http",
        publisher: str | None = None,
        tickers: tuple[str, ...] = (),
        related_instrument_uids: tuple[str, ...] = (),
    ) -> FetchedHttpResource:
        mono_start = self.clock.monotonic_ns()
        current_url = url
        chain: list[str] = []
        pinned_ips: list[str] = []

        for hop_idx in range(self.max_redirects + 1):
            hop = await self._fetch_single_hop(current_url)
            chain.append(hop.current_url)
            pinned_ips.append(hop.pinned_ip)
            if hop.next_url is None:
                duration_ms = max(0, (self.clock.monotonic_ns() - mono_start) // 1_000_000)
                return await self._persist(
                    engine,
                    initial_url=url,
                    final_url=hop.current_url,
                    url_chain=chain,
                    status_code=hop.status_code,
                    content_type=hop.content_type,
                    body=hop.body,
                    text_content=hop.text_content,
                    pinned_ips_per_hop=pinned_ips,
                    duration_ms=duration_ms,
                    source=source,
                    cassette_set=cassette_set,
                    publisher=publisher,
                    tickers=tickers,
                    related_instrument_uids=related_instrument_uids,
                )
            if hop_idx >= self.max_redirects:
                raise SecurityGuardError(
                    "TOO_MANY_REDIRECTS", f"More than {self.max_redirects} redirects"
                )
            current_url = hop.next_url

        raise SecurityGuardError("TOO_MANY_REDIRECTS", f"More than {self.max_redirects} redirects")

    async def fetch_only(self, url: str) -> FetchedHttpResource:
        """Same SSRF/DNS-pin/TLS/redirect/size enforcement as fetch_and_persist, without DB writes."""
        mono_start = self.clock.monotonic_ns()
        current_url = url
        chain: list[str] = []
        pinned_ips: list[str] = []
        for hop_idx in range(self.max_redirects + 1):
            hop = await self._fetch_single_hop(current_url)
            chain.append(hop.current_url)
            pinned_ips.append(hop.pinned_ip)
            if hop.next_url is None:
                duration_ms = max(0, (self.clock.monotonic_ns() - mono_start) // 1_000_000)
                return FetchedHttpResource(
                    initial_url=url,
                    final_url=hop.current_url,
                    url_chain=chain,
                    status_code=hop.status_code,
                    content_type=hop.content_type,
                    body=hop.body,
                    text_content=hop.text_content,
                    pinned_ips_per_hop=pinned_ips,
                    duration_ms=duration_ms,
                    cassette_id=None,
                    document=None,
                )
            if hop_idx >= self.max_redirects:
                raise SecurityGuardError(
                    "TOO_MANY_REDIRECTS", f"More than {self.max_redirects} redirects"
                )
            current_url = hop.next_url
        raise SecurityGuardError("TOO_MANY_REDIRECTS", f"More than {self.max_redirects} redirects")

    async def _fetch_single_hop(self, url: str) -> _HopResult:
        validated_url, ips = validate_and_resolve_public_ips(
            url, self.allowed_domains, resolver=self.resolver
        )
        parsed = urlsplit(validated_url)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port or 443
        pinned_ip = ips[0]

        async def _run() -> _HopResult:
            backend = PinnedIPNetworkBackend(expected_host=host, pinned_ip=pinned_ip)
            pool = httpcore.AsyncConnectionPool(
                ssl_context=self.ssl_context,
                network_backend=backend,
                max_connections=1,
                max_keepalive_connections=0,
                retries=0,
            )
            resp: httpcore.Response | None = None
            try:
                host_header = f"{host}:{port}" if port != 443 else host
                req = httpcore.Request(
                    method=b"GET",
                    url=validated_url,
                    headers=[
                        (b"host", host_header.encode("ascii")),
                        (b"user-agent", b"moex-agent-research-fetcher/1.0"),
                        (b"accept", b"text/html,application/json,text/plain;q=0.9,*/*;q=0.1"),
                        (b"connection", b"close"),
                    ],
                )
                resp = await pool.handle_async_request(req)
                status = int(resp.status)
                hdrs: dict[str, str] = {
                    k.decode("latin-1").lower(): v.decode("latin-1") for k, v in resp.headers
                }

                if status in _REDIRECT_CODES:
                    loc = hdrs.get("location", "").strip()
                    await resp.aclose()
                    resp = None
                    if not loc:
                        raise FetchTransportError("REDIRECT_LOCATION_MISSING")
                    next_url = urljoin(validated_url, loc)
                    return _HopResult(
                        current_url=validated_url,
                        status_code=status,
                        content_type=hdrs.get("content-type"),
                        body=b"",
                        text_content="",
                        pinned_ip=pinned_ip,
                        next_url=next_url,
                    )

                cl_header = hdrs.get("content-length")
                content_length: int | None = None
                if cl_header is not None and cl_header.strip().isdigit():
                    content_length = int(cl_header.strip())
                validate_download_limits(
                    content_length=content_length,
                    timeout_seconds=self.timeout_seconds,
                    max_bytes=self.max_bytes,
                    max_timeout_seconds=self.max_timeout_seconds,
                )

                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_stream():
                    total += len(chunk)
                    if total > self.max_bytes:
                        raise FetchTransportError(
                            "DOWNLOAD_TOO_LARGE_STREAM",
                            f"Streamed bytes {total} exceeded {self.max_bytes}",
                        )
                    chunks.append(chunk)
                body = b"".join(chunks)
                ctype = hdrs.get("content-type")
                return _HopResult(
                    current_url=validated_url,
                    status_code=status,
                    content_type=ctype,
                    body=body,
                    text_content=self._decode_text(body, ctype),
                    pinned_ip=pinned_ip,
                    next_url=None,
                )
            finally:
                if resp is not None:
                    await resp.aclose()
                await pool.aclose()

        return await asyncio.wait_for(_run(), timeout=self.timeout_seconds)

    def _decode_text(self, body: bytes, content_type: str | None) -> str:
        if not body:
            return ""
        ctype_low = content_type.lower() if content_type else ""
        charset = "utf-8"
        if "charset=windows-1251" in ctype_low or "charset=cp1251" in ctype_low:
            charset = "cp1251"
        decoded = body.decode(charset, errors="replace")
        if "text/html" in ctype_low or "application/xhtml" in ctype_low:
            return extract_html_text(decoded)
        if content_type and "text/" not in ctype_low and "json" not in ctype_low:
            return ""
        return normalize_whitespace(decoded)

    async def _persist(
        self,
        engine: Engine,
        *,
        initial_url: str,
        final_url: str,
        url_chain: list[str],
        status_code: int,
        content_type: str | None,
        body: bytes,
        text_content: str,
        pinned_ips_per_hop: list[str],
        duration_ms: int,
        source: str,
        cassette_set: str,
        publisher: str | None,
        tickers: tuple[str, ...],
        related_instrument_uids: tuple[str, ...],
    ) -> FetchedHttpResource:
        req_key = hashlib.sha256(f"GET {initial_url}".encode()).hexdigest()
        cassette_uuid = deterministic_uuid("ledger", f"http-cassette:{cassette_set}:{req_key}")
        ingested_ts = ensure_utc(self.clock.now())

        def _write() -> StoredDocument | None:
            with engine.begin() as conn:
                conn.execute(text("SET LOCAL synchronous_commit = on"))
                conn.execute(
                    text(
                        "INSERT INTO response_cassettes ("
                        " cassette_id, cassette_set, kind, request_key_hash, request_meta,"
                        " response_status, response_content_type, response_body, recorded_at,"
                        " ingested_ts, duration_ms)"
                        " VALUES ("
                        " :cid, :cset, 'HTTP_NEWS', :rkh, CAST(:meta AS jsonb), :st, :ct, :body,"
                        " :rec_at, :ing_at, :dur)"
                        " ON CONFLICT (cassette_set, kind, request_key_hash) DO NOTHING"
                    ),
                    {
                        "cid": cassette_uuid,
                        "cset": cassette_set,
                        "rkh": req_key,
                        "meta": json.dumps(
                            {
                                "method": "GET",
                                "initial_host": urlsplit(initial_url).hostname,
                                "final_host": urlsplit(final_url).hostname,
                                "redirect_count": len(url_chain) - 1,
                                "pinned_ips": list(pinned_ips_per_hop),
                            },
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                        "st": int(status_code),
                        "ct": content_type,
                        "body": body,
                        "rec_at": ingested_ts,
                        "ing_at": ingested_ts,
                        "dur": int(duration_ms),
                    },
                )
                doc: StoredDocument | None = None
                if 200 <= status_code < 300 and text_content.strip():
                    doc = insert_document_on_conn(
                        conn,
                        source=source,
                        source_url=final_url,
                        content_text=text_content,
                        ingested_ts=ingested_ts,
                        publisher=publisher,
                        title=None,
                        published_ts=None,
                        tickers=tickers,
                        related_instrument_uids=related_instrument_uids,
                        metadata={"cassette_id": str(cassette_uuid), "status_code": status_code},
                    )
                return doc

        doc_saved = await asyncio.to_thread(_write)
        return FetchedHttpResource(
            initial_url=initial_url,
            final_url=final_url,
            url_chain=list(url_chain),
            status_code=status_code,
            content_type=content_type,
            body=body,
            text_content=text_content,
            pinned_ips_per_hop=list(pinned_ips_per_hop),
            duration_ms=duration_ms,
            cassette_id=str(cassette_uuid),
            document=doc_saved,
        )
