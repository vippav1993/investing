"""Strict TLS context for MOEX ISS with pinned Russian Trusted (NUC) root CA."""

from __future__ import annotations

import ssl
from pathlib import Path

from moex_agent.brokers.tinvest.transport import pinned_root_certificate_pem


def build_strict_iss_ssl_context(nuc_pem_path: Path) -> ssl.SSLContext:
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    ctx.load_default_certs(ssl.Purpose.SERVER_AUTH)
    pem = pinned_root_certificate_pem(nuc_pem_path.read_bytes())
    ctx.load_verify_locations(cadata=pem.decode("ascii"))
    if ctx.verify_mode != ssl.CERT_REQUIRED or not ctx.check_hostname:
        raise RuntimeError("TLS context must keep CERT_REQUIRED and check_hostname=True")
    return ctx
