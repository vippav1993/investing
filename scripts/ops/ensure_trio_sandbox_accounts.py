#!/usr/bin/env python3
"""Ensure 3 dedicated T-Invest Sandbox accounts (one per strategy) with 1,000,000 RUB each.

Idempotent: finds accounts by exact name, deposits initial virtual cash only when the account is
brand-new/empty (zero positions and zero cash) unless --top-up is explicitly passed. Never closes or
modifies any other sandbox account. Prints ONLY the non-secret TrioAccountsConfig JSON to stdout.

Run inside VPS app container (or host with moex_agent on PYTHONPATH):
  sudo -n docker exec -i -w /app investing-app-1 python - < scripts/ops/ensure_trio_sandbox_accounts.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

ENV_ROOT = Path(os.environ.get("PROJECT_DIR", "/opt/investing"))
if not (ENV_ROOT / "src" / "moex_agent").is_dir():
    ENV_ROOT = (
        Path("/app")
        if (Path("/app") / "src" / "moex_agent").is_dir()
        else Path(__file__).resolve().parents[2]
    )
if str(ENV_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ENV_ROOT / "src"))

from moex_agent.brokers.tinvest.broker_contour import ensure_opening_cash_from_broker  # noqa: E402
from moex_agent.brokers.tinvest.gen import common_pb2, instruments_pb2, sandbox_pb2, users_pb2  # noqa: E402
from moex_agent.brokers.tinvest.read_client import TInvestSandboxBrokerClient  # noqa: E402
from moex_agent.brokers.tinvest.transport import (  # noqa: E402
    GrpcAioTransport,
    default_grpc_root_certificates,
    pinned_root_certificate_pem,
)
from moex_agent.core.time import SystemClock  # noqa: E402
from moex_agent.runtime.telegram_l2 import read_env_or_dotenv  # noqa: E402

SB = "tinkoff.public.invest.api.contract.v1.SandboxService"
INS = "tinkoff.public.invest.api.contract.v1.InstrumentsService"
ENDPOINT = "sandbox-invest-public-api.tbank.ru:443"

DESIRED: tuple[tuple[str, str, str], ...] = (
    ("moex-s1-trend-pullback", "trio_trend_pullback_5m_v1", "Стратегия 1 — Отскок в тренде (5m)"),
    (
        "moex-s2-donchian-rvol",
        "trio_donchian_rvol_5m_v1",
        "Стратегия 2 — Пробой Дончиана с объёмом (5m)",
    ),
    (
        "moex-s3-bb-rsi-reversion",
        "trio_bb_rsi_reversion_5m_v1",
        "Стратегия 3 — Возврат к среднему (5m)",
    ),
)


async def _run() -> dict[str, object]:
    dotenv = ENV_ROOT / ".env"
    token = os.environ.get("TINVEST_SANDBOX_TOKEN", "").strip() or read_env_or_dotenv(
        "TINVEST_SANDBOX_TOKEN", dotenv_path=dotenv
    )
    if not token:
        raise RuntimeError("TINVEST_SANDBOX_TOKEN is missing")
    dsn = os.environ.get("DATABASE_URL", "").strip() or read_env_or_dotenv(
        "DATABASE_URL", dotenv_path=dotenv
    )
    if not dsn:
        raise RuntimeError("DATABASE_URL is missing")

    nuc = ENV_ROOT / "infra" / "certs" / "russian-trusted-root-ca.crt"
    extra = [pinned_root_certificate_pem(nuc.read_bytes())] if nuc.is_file() else []
    tr = GrpcAioTransport(
        ENDPOINT,
        SecretStr(token),
        root_certificates=default_grpc_root_certificates(extra_pinned_root_pem=extra),
    )
    engine: Engine = create_engine(dsn, pool_pre_ping=True)
    clock = SystemClock()
    initial = Decimal("1000000")
    top_up = os.environ.get("TRIO_FORCE_TOP_UP", "0") == "1"
    accounts_report: list[dict[str, Any]] = []

    try:
        sh = await tr.unary(
            service=INS,
            method="Shares",
            request=instruments_pb2.InstrumentsRequest(
                instrument_status=common_pb2.INSTRUMENT_STATUS_BASE
            ),
            response_type=instruments_pb2.SharesResponse,
            timeout_s=20.0,
        )
        lot_map = {str(s.uid): int(s.lot) for s in sh.instruments if s.uid and int(s.lot) >= 1}
        broker = TInvestSandboxBrokerClient(
            tr, lot_sizes=lot_map, positions_timeout_s=10.0, orders_timeout_s=10.0
        )

        accs = await tr.unary(
            service=SB,
            method="GetSandboxAccounts",
            request=users_pb2.GetAccountsRequest(),
            response_type=users_pb2.GetAccountsResponse,
            timeout_s=15.0,
        )
        by_name: dict[str, str] = {
            str(a.name): str(a.id) for a in accs.accounts if int(a.status) == 2
        }

        bindings: list[dict[str, str]] = []
        for name, sid, label in DESIRED:
            aid = by_name.get(name)
            created = False
            if not aid:
                r = await tr.unary(
                    service=SB,
                    method="OpenSandboxAccount",
                    request=sandbox_pb2.OpenSandboxAccountRequest(name=name),
                    response_type=sandbox_pb2.OpenSandboxAccountResponse,
                    timeout_s=15.0,
                )
                aid = str(r.account_id)
                created = True
                by_name[name] = aid

            b_pos, b_cash = await asyncio.gather(
                broker.fetch_positions(aid), broker.fetch_cash(aid)
            )
            nonzero_pos = [p for p in b_pos if int(p.qty_lots) != 0]
            cash_now = b_cash.total_cash_rub
            paid_in = False
            pay_reason = "existing balance kept (no auto top-up)"

            if not nonzero_pos and (cash_now <= 0 or (top_up and cash_now < initial)):
                deposit = initial - cash_now if cash_now > 0 else initial
                pay_req = sandbox_pb2.SandboxPayInRequest(
                    account_id=aid,
                    amount=common_pb2.MoneyValue(
                        currency="rub",
                        units=int(deposit.to_integral_value()),
                        nano=0,
                    ),
                )
                pay_resp = await tr.unary(
                    service=SB,
                    method="SandboxPayIn",
                    request=pay_req,
                    response_type=sandbox_pb2.SandboxPayInResponse,
                    timeout_s=15.0,
                )
                paid_in = True
                cash_now = Decimal(pay_resp.balance.units) + Decimal(
                    pay_resp.balance.nano
                ) / Decimal(10**9)
                pay_reason = "initial virtual deposit made"

            local_cash_sync: dict[str, object] = {"skipped": True}
            if not nonzero_pos:
                with engine.connect() as conn:
                    cnt = int(
                        conn.execute(
                            text("SELECT count(*) FROM cash_ledger WHERE account_id = :a"),
                            {"a": aid},
                        ).scalar_one()
                    )
                if cnt == 0:
                    local_cash_sync = await ensure_opening_cash_from_broker(
                        engine, broker, account_id=aid, clock=clock
                    )

            bindings.append(
                {
                    "strategy_id": sid,
                    "account_id": aid,
                    "sandbox_account_name": name,
                    "label_ru": label,
                }
            )
            accounts_report.append(
                {
                    "name": name,
                    "account_id": aid,
                    "created_now": created,
                    "paid_in": paid_in,
                    "pay_reason": pay_reason,
                    "broker_cash_after_rub": str(cash_now),
                    "local_cash_sync": local_cash_sync,
                }
            )

        cfg = {
            "version": 1,
            "initial_cash_rub": "1000000",
            "bindings": bindings,
        }
        return {"config": cfg, "report": {"accounts": accounts_report}}
    finally:
        await tr.close()
        engine.dispose()


def main() -> int:
    res = asyncio.run(_run())
    print(json.dumps(res, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
