"""Lightweight HTTP healthcheck probe using only `socket` (no urllib/ssl cold-start overhead)."""

from __future__ import annotations

import socket
import sys


def probe(
    host: str = "127.0.0.1", port: int = 8000, path: str = "/healthz", timeout_s: float = 4.0
) -> bool:
    """Return True iff HTTP status is 200 within timeout_s; never raises on connection failure."""
    request = f"GET {path} HTTP/1.0\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode("ascii")
    try:
        with socket.create_connection((host, port), timeout=timeout_s) as sock:
            sock.settimeout(timeout_s)
            sock.sendall(request)
            head = b""
            while b"\r\n" not in head and len(head) < 512:
                chunk = sock.recv(128)
                if not chunk:
                    break
                head += chunk
    except OSError:
        return False
    status_line = head.split(b"\r\n", 1)[0]
    parts = status_line.split(b" ")
    return len(parts) >= 2 and parts[0].startswith(b"HTTP/") and parts[1] == b"200"


def main() -> int:
    return 0 if probe() else 1


if __name__ == "__main__":
    sys.exit(main())
