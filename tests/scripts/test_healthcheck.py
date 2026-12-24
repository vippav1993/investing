from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from scripts.http_healthcheck import probe


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        status = 200 if self.path == "/healthz" else 503
        body = b'{"status":"ok"}' if status == 200 else b"bad"
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def test_probe_against_local_http_server_and_closed_port() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert probe("127.0.0.1", port, "/healthz", timeout_s=3.0) is True
        assert probe("127.0.0.1", port, "/unhealthy", timeout_s=3.0) is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)
    assert probe("127.0.0.1", port, "/healthz", timeout_s=0.5) is False
