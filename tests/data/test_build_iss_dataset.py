from __future__ import annotations

import ssl
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from scripts.build_iss_dataset import (
    build_verified_ssl_context,
    prove_lot_size_from_volumes,
    prove_lot_size_with_trailing_regime,
    verify_prices_on_tick,
)

from moex_agent.brokers.tinvest.transport import pinned_root_certificate_pem
from moex_agent.core.enums import SessionProfileName
from moex_agent.data.iss_phase1 import RawDailyBar

ROOT = Path(__file__).resolve().parents[2]
NUC_CRT = ROOT / "infra" / "certs" / "russian-trusted-root-ca.crt"


def _bar(d: date, vol: int, close: str = "100.00") -> RawDailyBar:
    c = Decimal(close)
    return RawDailyBar(
        secid="TEST",
        boardid="TQBR",
        trade_session_date=d,
        open=c,
        high=c,
        low=c,
        close=c,
        volume_shares=vol,
        session_profile=SessionProfileName.MAIN,
    )


def test_prove_lot_size_from_volumes_exact_and_refusals() -> None:
    d0 = date(2025, 1, 6)
    bars = [
        _bar(date(2025, 1, 7), 2010),
        _bar(d0, 1000),
        _bar(date(2025, 1, 8), 3050),
        _bar(date(2025, 1, 9), 4020),
    ]
    proof_day, proof_ts = prove_lot_size_from_volumes(bars, lot_size=10, ticker="TEST")
    assert proof_day == date(2025, 1, 7)
    assert proof_ts == datetime(2025, 1, 7, 15, 45, tzinfo=UTC)

    with pytest.raises(ValueError, match="not divisible"):
        prove_lot_size_from_volumes([_bar(d0, 1000), _bar(date(2025, 1, 7), 1005)], lot_size=10)
    with pytest.raises(ValueError, match="never converged"):
        prove_lot_size_from_volumes([_bar(d0, 2000), _bar(date(2025, 1, 7), 4040)], lot_size=10)
    with pytest.raises(ValueError, match="fewer than 2"):
        prove_lot_size_from_volumes([_bar(d0, 0), _bar(date(2025, 1, 7), 1000)], lot_size=10)
    with pytest.raises(ValueError, match="lot_size must be >= 1"):
        prove_lot_size_from_volumes(bars, lot_size=0)


def test_verify_prices_on_tick() -> None:
    bars = [_bar(date(2025, 1, 6), 100, "270.88")]
    verify_prices_on_tick(bars, Decimal("0.01"), "SBER")
    with pytest.raises(ValueError, match="not a multiple of tick"):
        verify_prices_on_tick(bars, Decimal("0.05"), "SBER")
    with pytest.raises(ValueError, match="non-positive tick"):
        verify_prices_on_tick(bars, Decimal("0"), "SBER")


def test_build_verified_ssl_context_strict_and_pin_enforced(tmp_path: Path) -> None:
    ctx = build_verified_ssl_context(NUC_CRT)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True

    good_pem = pinned_root_certificate_pem(NUC_CRT.read_bytes())
    assert good_pem.startswith(b"-----BEGIN CERTIFICATE-----")

    bad_pem = tmp_path / "bad.crt"
    bad_pem.write_bytes(good_pem.replace(b"MIIF", b"MIIF", 1) + b"\n" + b"A" * 8 + b"\n")
    with pytest.raises(ValueError):
        build_verified_ssl_context(bad_pem)


def test_prove_lot_size_with_trailing_regime_skips_old_incompatible_lot() -> None:
    bars = [
        _bar(date(2025, 1, 6), 1000),
        _bar(date(2025, 1, 7), 1055),  # old lot regime volume not divisible by 10
        _bar(date(2025, 1, 8), 2030),
        _bar(date(2025, 1, 9), 4070),  # normalized 203 and 407 -> gcd == 1
    ]
    day, ts = prove_lot_size_with_trailing_regime(bars, lot_size=10, ticker="TEST")
    assert day == date(2025, 1, 9)
    assert ts == datetime(2025, 1, 9, 15, 45, tzinfo=UTC)
    with pytest.raises(ValueError, match="lot_size must be >= 1"):
        prove_lot_size_with_trailing_regime(bars, lot_size=0, ticker="TEST")
