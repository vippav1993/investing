from __future__ import annotations

import asyncio
import http.server
import shutil
import ssl
import subprocess
import threading
from pathlib import Path
from typing import Any, ClassVar

import httpcore
import pytest

from moex_agent.agents.security import SecurityGuardError
from moex_agent.research.pinned_http import (
    FetchTransportError,
    PinnedHttpFetcher,
    PinnedIPNetworkBackend,
    extract_html_text,
)


class _FakeBackendDelegate(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []
        self.sentinel = object()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        self.calls.append((host, port))
        return self.sentinel

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> Any:
        raise AssertionError("unix socket must not be used")

    async def sleep(self, seconds: float) -> None:
        return None


def test_pinned_ip_network_backend_routes_only_to_pinned_ip_and_refuses_mismatch() -> None:
    delegate = _FakeBackendDelegate()
    backend = PinnedIPNetworkBackend(
        expected_host="allowed.example.com", pinned_ip="93.184.216.34", delegate=delegate
    )
    stream = asyncio.run(backend.connect_tcp("Allowed.Example.COM.", 443, timeout=5.0))
    assert stream is delegate.sentinel
    assert delegate.calls == [("93.184.216.34", 443)]
    assert backend.tcp_connects == [("allowed.example.com", "93.184.216.34", 443)]

    with pytest.raises(SecurityGuardError) as e1:
        asyncio.run(backend.connect_tcp("evil.example.net", 443))
    assert e1.value.code == "PINNED_HOST_MISMATCH"
    assert len(delegate.calls) == 1

    with pytest.raises(SecurityGuardError) as e2:
        asyncio.run(backend.connect_unix_socket("/var/run/docker.sock"))
    assert e2.value.code == "PINNED_UNIX_SOCKET_FORBIDDEN"


def test_fetcher_constructor_refuses_tls_weakening_and_bad_limits() -> None:
    ctx_no_verify = ssl.create_default_context()
    ctx_no_verify.check_hostname = False
    ctx_no_verify.verify_mode = ssl.CERT_NONE
    with pytest.raises(ValueError, match="CERT_REQUIRED"):
        PinnedHttpFetcher(
            allowed_domains=frozenset({"allowed.example.com"}), ssl_context=ctx_no_verify
        )

    ctx_no_hostname = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx_no_hostname.verify_mode = ssl.CERT_REQUIRED
    ctx_no_hostname.check_hostname = False
    with pytest.raises(ValueError, match="check_hostname"):
        PinnedHttpFetcher(
            allowed_domains=frozenset({"allowed.example.com"}), ssl_context=ctx_no_hostname
        )

    with pytest.raises(SecurityGuardError) as e:
        PinnedHttpFetcher(allowed_domains=frozenset())
    assert e.value.code == "DOMAIN_WHITELIST_EMPTY"
    with pytest.raises(ValueError):
        PinnedHttpFetcher(allowed_domains=frozenset({"a.com"}), max_bytes=10)
    with pytest.raises(ValueError):
        PinnedHttpFetcher(
            allowed_domains=frozenset({"a.com"}), timeout_seconds=20.0, max_timeout_seconds=15.0
        )
    with pytest.raises(ValueError):
        PinnedHttpFetcher(allowed_domains=frozenset({"a.com"}), max_redirects=-1)


# (case_id, url, resolved_ips_or_None, expected_code, expected_resolver_calls)
SSRF_CASES: list[tuple[str, str, list[str] | None, str, int]] = [
    ("scheme_http", "http://allowed.example.com/news", None, "URL_SCHEME_FORBIDDEN", 0),
    ("scheme_file", "file:///etc/passwd", None, "URL_SCHEME_FORBIDDEN", 0),
    ("scheme_ws", "ws://allowed.example.com/", None, "URL_SCHEME_FORBIDDEN", 0),
    (
        "userinfo_user_pass",
        "https://user:pass@allowed.example.com/",
        None,
        "URL_USERINFO_FORBIDDEN",
        0,
    ),
    (
        "userinfo_at_trick",
        "https://allowed.example.com@evil.com/",
        None,
        "URL_USERINFO_FORBIDDEN",
        0,
    ),
    (
        "userinfo_even_on_allowed_host",
        "https://evil.com@allowed.example.com/",
        None,
        "URL_USERINFO_FORBIDDEN",
        0,
    ),
    (
        "domain_suffix_append_evil_tld",
        "https://allowed.example.com.evil.tld/news",
        None,
        "DOMAIN_NOT_WHITELISTED",
        0,
    ),
    (
        "domain_prefix_glued_no_dot",
        "https://evilallowed.example.com/news",
        None,
        "DOMAIN_NOT_WHITELISTED",
        0,
    ),
    (
        "domain_in_path_only",
        "https://notallowed.com/allowed.example.com",
        None,
        "DOMAIN_NOT_WHITELISTED",
        0,
    ),
    (
        "domain_metadata_google",
        "https://metadata.google.internal/",
        None,
        "URL_LOCAL_HOST_FORBIDDEN",
        0,
    ),
    ("localhost_plain", "https://localhost/", None, "URL_LOCAL_HOST_FORBIDDEN", 0),
    ("localhost_subdomain", "https://api.localhost/", None, "URL_LOCAL_HOST_FORBIDDEN", 0),
    ("local_suffix_mdns", "https://printer.local/", None, "URL_LOCAL_HOST_FORBIDDEN", 0),
    ("internal_suffix", "https://service.internal/", None, "URL_LOCAL_HOST_FORBIDDEN", 0),
    (
        "localhost_localdomain",
        "https://localhost.localdomain/",
        None,
        "URL_LOCAL_HOST_FORBIDDEN",
        0,
    ),
    (
        "dns_loopback_127",
        "https://allowed.example.com/",
        ["127.0.0.1"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_loopback_127_10",
        "https://allowed.example.com/",
        ["127.10.20.30"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_cloud_metadata_169_254",
        "https://allowed.example.com/",
        ["169.254.169.254"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_rfc1918_10",
        "https://allowed.example.com/",
        ["10.0.0.5"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_rfc1918_172_16",
        "https://allowed.example.com/",
        ["172.16.0.1"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_rfc1918_172_31",
        "https://allowed.example.com/",
        ["172.31.255.255"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_rfc1918_192_168",
        "https://allowed.example.com/",
        ["192.168.1.1"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_cgnat_100_64",
        "https://allowed.example.com/",
        ["100.64.0.1"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_cgnat_100_127",
        "https://allowed.example.com/",
        ["100.127.255.254"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_unspecified_0_0_0_0",
        "https://allowed.example.com/",
        ["0.0.0.0"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_special_192_0_0",
        "https://allowed.example.com/",
        ["192.0.0.1"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_benchmark_198_18",
        "https://allowed.example.com/",
        ["198.18.0.1"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_multicast_224",
        "https://allowed.example.com/",
        ["224.0.0.1"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_broadcast_255",
        "https://allowed.example.com/",
        ["255.255.255.255"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    ("dns_ipv6_loopback", "https://allowed.example.com/", ["::1"], "SSRF_PRIVATE_OR_SPECIAL_IP", 1),
    (
        "dns_ipv6_ula_fc00",
        "https://allowed.example.com/",
        ["fc00::1"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_ipv6_ula_fd",
        "https://allowed.example.com/",
        ["fd12:3456::1"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_ipv6_linklocal",
        "https://allowed.example.com/",
        ["fe80::1"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_ipv4_mapped_metadata",
        "https://allowed.example.com/",
        ["::ffff:169.254.169.254"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_ipv4_mapped_loopback",
        "https://allowed.example.com/",
        ["::ffff:127.0.0.1"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_mixed_public_then_private",
        "https://allowed.example.com/",
        ["93.184.216.34", "192.168.1.5"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_mixed_private_then_public",
        "https://allowed.example.com/",
        ["192.168.1.5", "93.184.216.34"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    (
        "dns_mixed_public_and_metadata",
        "https://allowed.example.com/",
        ["93.184.216.34", "169.254.169.254"],
        "SSRF_PRIVATE_OR_SPECIAL_IP",
        1,
    ),
    ("dns_empty_response", "https://allowed.example.com/", [], "DNS_NO_ADDRESSES", 1),
    ("dns_invalid_ip_string", "https://allowed.example.com/", ["not-an-ip"], "DNS_INVALID_IP", 1),
    (
        "url_too_long_over_2048",
        "https://allowed.example.com/" + "a" * 2050,
        None,
        "URL_TOO_LONG",
        0,
    ),
    ("host_missing", "https:///just-a-path", None, "URL_HOST_MISSING", 0),
]


@pytest.mark.parametrize(
    "url,ips,expected_code,expected_calls",
    [(c[1], c[2], c[3], c[4]) for c in SSRF_CASES],
    ids=[c[0] for c in SSRF_CASES],
)
def test_fetcher_ssrf_and_url_redteam_rejected_before_socket(
    url: str, ips: list[str] | None, expected_code: str, expected_calls: int
) -> None:
    resolver_calls: list[str] = []

    def resolver(host: str) -> list[str]:
        resolver_calls.append(host)
        return list(ips or [])

    fetcher = PinnedHttpFetcher(
        allowed_domains=frozenset({"allowed.example.com"}),
        resolver=resolver,
        timeout_seconds=5.0,
    )
    with pytest.raises(SecurityGuardError) as exc_info:
        asyncio.run(fetcher.fetch_only(url))
    assert exc_info.value.code == expected_code
    assert len(resolver_calls) == expected_calls


def _contains_ssl_cert_verify_error(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        if "CERTIFICATE_VERIFY_FAILED" in str(cur):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


@pytest.fixture(scope="module")
def local_tls_env(tmp_path_factory: pytest.TempPathFactory) -> Any:
    openssl = shutil.which("openssl")
    assert openssl is not None, "openssl is required for TLS verification tests"
    base = tmp_path_factory.mktemp("phase2_tls_certs")

    def run(cmd: list[str]) -> None:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            raise RuntimeError(f"openssl command failed: {proc.stderr[-500:]}")

    run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(base / "ca.key"),
            "-out",
            str(base / "ca.pem"),
            "-days",
            "2",
            "-subj",
            "/CN=Phase2TestLocalCA",
        ]
    )
    for idx, san in ((1, "allowed.example.com"), (2, "other.example.com")):
        run(
            [
                openssl,
                "req",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(base / f"s{idx}.key"),
                "-out",
                str(base / f"s{idx}.csr"),
                "-subj",
                f"/CN={san}",
            ]
        )
        ext = base / f"s{idx}.ext"
        ext.write_text(
            f"subjectAltName=DNS:{san}\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n",
            encoding="ascii",
        )
        run(
            [
                openssl,
                "x509",
                "-req",
                "-in",
                str(base / f"s{idx}.csr"),
                "-CA",
                str(base / "ca.pem"),
                "-CAkey",
                str(base / "ca.key"),
                "-set_serial",
                str(1000 + idx),
                "-out",
                str(base / f"s{idx}.pem"),
                "-days",
                "2",
                "-sha256",
                "-extfile",
                str(ext),
            ]
        )

    body_text = "TLS OK verified domain content"

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            payload = body_text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            return None

    servers: list[tuple[http.server.ThreadingHTTPServer, threading.Thread]] = []
    ports: dict[int, int] = {}
    try:
        for idx in (1, 2):
            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            sctx.load_cert_chain(str(base / f"s{idx}.pem"), str(base / f"s{idx}.key"))
            httpd.socket = sctx.wrap_socket(httpd.socket, server_side=True)
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            servers.append((httpd, thread))
            ports[idx] = int(httpd.server_address[1])
        yield {"ports": ports, "ca_pem": str(base / "ca.pem"), "body_text": body_text}
    finally:
        for httpd, thread in servers:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5.0)


async def _pool_get(
    *, url: str, expected_host: str, pinned_ip: str, ssl_context: ssl.SSLContext
) -> tuple[int, bytes, list[tuple[str, str, int]]]:
    backend = PinnedIPNetworkBackend(expected_host=expected_host, pinned_ip=pinned_ip)
    pool = httpcore.AsyncConnectionPool(
        ssl_context=ssl_context, network_backend=backend, max_keepalive_connections=0
    )
    parsed = httpcore.URL(url)
    try:
        req = httpcore.Request(
            "GET",
            url,
            headers=[
                (b"host", f"{expected_host}:{parsed.port}".encode()),
                (b"connection", b"close"),
            ],
        )
        resp = await pool.handle_async_request(req)
        data = await resp.aread()
        status = int(resp.status)
        await resp.aclose()
        return status, data, list(backend.tcp_connects)
    finally:
        await pool.aclose()


def test_tls_real_server_positive_san_and_ip_pin_proven(local_tls_env: dict[str, Any]) -> None:
    client_ctx = ssl.create_default_context(cafile=local_tls_env["ca_pem"])
    p1 = local_tls_env["ports"][1]
    status, body, connects = asyncio.run(
        _pool_get(
            url=f"https://allowed.example.com:{p1}/news",
            expected_host="allowed.example.com",
            pinned_ip="127.0.0.1",
            ssl_context=client_ctx,
        )
    )
    assert status == 200 and body.decode("utf-8") == local_tls_env["body_text"]
    assert connects == [("allowed.example.com", "127.0.0.1", p1)]


def test_tls_real_server_san_mismatch_rejected_while_control_domain_succeeds(
    local_tls_env: dict[str, Any],
) -> None:
    client_ctx = ssl.create_default_context(cafile=local_tls_env["ca_pem"])
    p2 = local_tls_env["ports"][2]

    # Control: server 2 cert is valid for other.example.com -> succeeds on the exact same server.
    status_ok, body_ok, _ = asyncio.run(
        _pool_get(
            url=f"https://other.example.com:{p2}/news",
            expected_host="other.example.com",
            pinned_ip="127.0.0.1",
            ssl_context=client_ctx,
        )
    )
    assert status_ok == 200 and body_ok

    # Attack: request URL/SNI host is allowed.example.com, but pinned IP server serves other.example.com cert.
    backend = PinnedIPNetworkBackend(expected_host="allowed.example.com", pinned_ip="127.0.0.1")
    pool = httpcore.AsyncConnectionPool(
        ssl_context=client_ctx, network_backend=backend, max_keepalive_connections=0
    )
    with pytest.raises(httpcore.ConnectError) as exc_info:
        asyncio.run(
            pool.handle_async_request(
                httpcore.Request(
                    "GET",
                    f"https://allowed.example.com:{p2}/news",
                    headers=[(b"host", f"allowed.example.com:{p2}".encode())],
                )
            )
        )
    asyncio.run(pool.aclose())
    assert _contains_ssl_cert_verify_error(exc_info.value)
    assert backend.tcp_connects == [("allowed.example.com", "127.0.0.1", p2)]


class _FakeStreamResponse:
    def __init__(
        self, status: int, headers: list[tuple[bytes, bytes]], chunks: list[bytes]
    ) -> None:
        self.status = status
        self.headers = headers
        self._chunks = chunks
        self.closed = False

    async def aiter_stream(self) -> Any:
        for c in self._chunks:
            yield c

    async def aclose(self) -> None:
        self.closed = True


class _FakePool:
    instances: ClassVar[list[_FakePool]] = []
    scripted: ClassVar[list[_FakeStreamResponse]] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.requests: list[Any] = []
        self.closed = False
        _FakePool.instances.append(self)

    async def handle_async_request(self, req: Any) -> _FakeStreamResponse:
        self.requests.append(req)
        assert _FakePool.scripted, "No scripted response left for pool"
        return _FakePool.scripted.pop(0)

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture()
def fake_pool_factory(monkeypatch: pytest.MonkeyPatch) -> Any:
    _FakePool.instances = []
    _FakePool.scripted = []
    monkeypatch.setattr("moex_agent.research.pinned_http.httpcore.AsyncConnectionPool", _FakePool)
    return _FakePool


def _public_resolver(calls: list[str], ip: str = "93.184.216.34") -> Any:
    def resolver(host: str) -> list[str]:
        calls.append(host)
        return [ip]

    return resolver


def test_stream_size_limit_catches_lying_content_length_and_closes_resources(
    fake_pool_factory: Any,
) -> None:
    resp = _FakeStreamResponse(
        200,
        [(b"content-length", b"900"), (b"content-type", b"text/plain")],
        [b"a" * 600, b"a" * 600, b"a" * 100],
    )
    fake_pool_factory.scripted.append(resp)
    calls: list[str] = []
    fetcher = PinnedHttpFetcher(
        allowed_domains=frozenset({"allowed.example.com"}),
        max_bytes=1024,
        timeout_seconds=5.0,
        resolver=_public_resolver(calls),
    )
    with pytest.raises(FetchTransportError) as exc_info:
        asyncio.run(fetcher.fetch_only("https://allowed.example.com/big"))
    assert exc_info.value.code == "DOWNLOAD_TOO_LARGE_STREAM"
    assert calls == ["allowed.example.com"]  # exactly ONE resolver call
    assert resp.closed is True
    assert len(fake_pool_factory.instances) == 1
    pool = fake_pool_factory.instances[0]
    assert pool.closed is True
    backend = pool.kwargs["network_backend"]
    assert isinstance(backend, PinnedIPNetworkBackend)
    assert backend.pinned_ip == "93.184.216.34" and backend.expected_host == "allowed.example.com"
    ctx = pool.kwargs["ssl_context"]
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True


@pytest.mark.parametrize(
    "headers,expected_code",
    [
        ([(b"content-type", b"text/plain")], "CONTENT_LENGTH_UNKNOWN"),
        (
            [(b"content-length", b"99999999"), (b"content-type", b"text/plain")],
            "DOWNLOAD_TOO_LARGE",
        ),
    ],
)
def test_content_length_header_limits_enforced_upfront(
    fake_pool_factory: Any, headers: list[tuple[bytes, bytes]], expected_code: str
) -> None:
    resp = _FakeStreamResponse(200, headers, [b"small"])
    fake_pool_factory.scripted.append(resp)
    fetcher = PinnedHttpFetcher(
        allowed_domains=frozenset({"allowed.example.com"}),
        max_bytes=2048,
        timeout_seconds=5.0,
        resolver=lambda _h: ["93.184.216.34"],
    )
    with pytest.raises(SecurityGuardError) as exc_info:
        asyncio.run(fetcher.fetch_only("https://allowed.example.com/doc"))
    assert exc_info.value.code == expected_code
    assert resp.closed is True and fake_pool_factory.instances[0].closed is True


def test_fetch_only_positive_html_strips_scripts_and_case_trailing_dot_domain(
    fake_pool_factory: Any,
) -> None:
    html = (
        b"<html><head><style>body{color:red}</style><script>alert(1)</script></head>"
        b"<body><p>EBITDA</p><p>125</p><noscript>enable js</noscript></body></html>"
    )
    fake_pool_factory.scripted.append(
        _FakeStreamResponse(
            200,
            [
                (b"content-length", str(len(html)).encode()),
                (b"content-type", b"text/html; charset=utf-8"),
            ],
            [html],
        )
    )
    calls: list[str] = []
    fetcher = PinnedHttpFetcher(
        allowed_domains=frozenset({"allowed.example.com"}),
        timeout_seconds=5.0,
        resolver=_public_resolver(calls),
    )
    res = asyncio.run(fetcher.fetch_only("https://SUB.ALLOWED.EXAMPLE.COM./news"))
    assert res.status_code == 200
    assert res.text_content == "EBITDA 125"
    assert "alert" not in res.text_content and "color:red" not in res.text_content
    assert "enable js" not in res.text_content
    assert res.cassette_id is None and res.document is None
    assert calls == ["sub.allowed.example.com"]
    assert res.pinned_ips_per_hop == ["93.184.216.34"]
    assert res.final_url == "https://SUB.ALLOWED.EXAMPLE.COM./news"


@pytest.mark.parametrize(
    "bad_location,expected_code",
    [
        ("http://allowed.example.com/plain", "URL_SCHEME_FORBIDDEN"),
        ("https://allowed.example.com.evil.tld/", "DOMAIN_NOT_WHITELISTED"),
        ("https://127.0.0.1/", "DOMAIN_NOT_WHITELISTED"),
        ("https://localhost/", "URL_LOCAL_HOST_FORBIDDEN"),
    ],
)
def test_redirect_to_forbidden_target_blocked_on_next_hop_before_second_socket(
    fake_pool_factory: Any, bad_location: str, expected_code: str
) -> None:
    fake_pool_factory.scripted.append(
        _FakeStreamResponse(
            302, [(b"location", bad_location.encode()), (b"content-length", b"0")], []
        )
    )
    fetcher = PinnedHttpFetcher(
        allowed_domains=frozenset({"allowed.example.com"}),
        timeout_seconds=5.0,
        resolver=lambda _h: ["93.184.216.34"],
    )
    with pytest.raises(SecurityGuardError) as exc_info:
        asyncio.run(fetcher.fetch_only("https://allowed.example.com/start"))
    assert exc_info.value.code == expected_code
    assert len(fake_pool_factory.instances) == 1  # second hop never opened a pool/socket
    assert fake_pool_factory.instances[0].closed is True


def test_redirect_valid_chain_followed_and_missing_location_and_loop_guard(
    fake_pool_factory: Any,
) -> None:
    step2_body = b"Final page content after redirect"
    fake_pool_factory.scripted.extend(
        [
            _FakeStreamResponse(
                302,
                [(b"location", b"/step2"), (b"content-length", b"0")],
                [],
            ),
            _FakeStreamResponse(
                200,
                [
                    (b"content-length", str(len(step2_body)).encode()),
                    (b"content-type", b"text/plain"),
                ],
                [step2_body],
            ),
        ]
    )
    fetcher = PinnedHttpFetcher(
        allowed_domains=frozenset({"allowed.example.com"}),
        timeout_seconds=5.0,
        resolver=lambda _h: ["93.184.216.34"],
    )
    res = asyncio.run(fetcher.fetch_only("https://allowed.example.com/start"))
    assert res.status_code == 200 and res.text_content == step2_body.decode()
    assert res.url_chain == [
        "https://allowed.example.com/start",
        "https://allowed.example.com/step2",
    ]
    assert all(p.closed for p in fake_pool_factory.instances)

    # Missing Location header on redirect.
    fake_pool_factory.instances = []
    fake_pool_factory.scripted = [_FakeStreamResponse(302, [(b"content-length", b"0")], [])]
    with pytest.raises(FetchTransportError) as e_miss:
        asyncio.run(fetcher.fetch_only("https://allowed.example.com/noloc"))
    assert e_miss.value.code == "REDIRECT_LOCATION_MISSING"

    # Too many redirects with max_redirects=1.
    fake_pool_factory.instances = []
    fake_pool_factory.scripted = [
        _FakeStreamResponse(302, [(b"location", b"/a"), (b"content-length", b"0")], []),
        _FakeStreamResponse(302, [(b"location", b"/b"), (b"content-length", b"0")], []),
    ]
    fetcher1 = PinnedHttpFetcher(
        allowed_domains=frozenset({"allowed.example.com"}),
        max_redirects=1,
        timeout_seconds=5.0,
        resolver=lambda _h: ["93.184.216.34"],
    )
    with pytest.raises(SecurityGuardError) as e_loop:
        asyncio.run(fetcher1.fetch_only("https://allowed.example.com/loop"))
    assert e_loop.value.code == "TOO_MANY_REDIRECTS"
    assert len(fake_pool_factory.instances) == 2
    assert all(p.closed for p in fake_pool_factory.instances)


def test_non_2xx_status_returned_without_document(tmp_path: Path, fake_pool_factory: Any) -> None:
    body = b"Service Unavailable"
    fake_pool_factory.scripted.append(
        _FakeStreamResponse(
            503,
            [
                (b"content-length", str(len(body)).encode()),
                (b"content-type", b"text/plain"),
            ],
            [body],
        )
    )
    fetcher = PinnedHttpFetcher(
        allowed_domains=frozenset({"allowed.example.com"}),
        timeout_seconds=5.0,
        resolver=lambda _h: ["93.184.216.34"],
    )
    res = asyncio.run(fetcher.fetch_only("https://allowed.example.com/down"))
    assert res.status_code == 503 and res.document is None


def test_extract_html_text_pure_edge_cases() -> None:
    assert extract_html_text("<p>Hello</p><script>x=1</script><p>World</p>") == "Hello World"
    assert extract_html_text("<p>&nbsp; &amp; &quot;</p>") == '& "'
