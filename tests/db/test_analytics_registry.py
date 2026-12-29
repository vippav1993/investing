from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from psycopg import sql as pgsql
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from moex_agent.api.main import create_app
from moex_agent.core.config import Settings
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import (
    AssetType,
    AutonomyLevel,
    KillSwitchMode,
    OrderStatus,
    PositionEffect,
)
from moex_agent.core.messages import FillEvent, OrderEvent, OrderIntent, RiskDecision
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.execution.ledger_store import PostgresLedgerStore
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.risk.kernel import build_order_intent_submission
from moex_agent.risk.limits import compute_limits_sha256, default_risk_limits

pytestmark = pytest.mark.integration

TOKEN = "analytics-integration-token-abcdef123456"


@pytest.fixture()
def pg_databases(admin_db_params: dict[str, Any]) -> Iterator[dict[str, str]]:
    """Fresh migrated DB and restricted app role per test (committed rows are append-only)."""
    root = Path(__file__).resolve().parents[2]

    def dsn(dbname: str, user: str, password: str) -> str:
        return (
            f"host={admin_db_params['host']} port={admin_db_params['port']} "
            f"user={user} password={password} dbname={dbname} connect_timeout=5"
        )

    suffix = uuid4().hex[:10]
    test_db = f"moex_anatest_{suffix}"
    app_role = f"moex_anapp_{suffix}"
    app_password = secrets.token_urlsafe(24)
    admin_user = str(admin_db_params["user"])
    admin_password = str(admin_db_params["password"])
    admin = psycopg.connect(
        dsn(str(admin_db_params["dbname"]), admin_user, admin_password), autocommit=True
    )
    with admin.cursor() as cur:
        cur.execute(
            pgsql.SQL(
                "CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}"
            ).format(pgsql.Identifier(app_role), pgsql.Literal(app_password))
        )
        cur.execute(pgsql.SQL("CREATE DATABASE {}").format(pgsql.Identifier(test_db)))
    admin.close()

    prev_app_user = os.environ.get("APP_DB_USER")
    prev_db_url = os.environ.get("DATABASE_URL")
    os.environ["APP_DB_USER"] = app_role
    owner_url = (
        f"postgresql+psycopg://{admin_user}:{admin_password}@"
        f"{admin_db_params['host']}:{admin_db_params['port']}/{test_db}"
    )
    app_url = (
        f"postgresql+psycopg://{app_role}:{app_password}@"
        f"{admin_db_params['host']}:{admin_db_params['port']}/{test_db}"
    )
    os.environ["DATABASE_URL"] = owner_url
    try:
        cfg = Config(str(root / "alembic.ini"))
        cfg.set_main_option("script_location", str(root / "migrations"))
        command.upgrade(cfg, "head")
        yield {
            "test_db": test_db,
            "app_role": app_role,
            "app_password": app_password,
            "owner_sa_url": owner_url,
            "app_sa_url": app_url,
        }
    finally:
        if prev_app_user is None:
            os.environ.pop("APP_DB_USER", None)
        else:
            os.environ["APP_DB_USER"] = prev_app_user
        if prev_db_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_db_url
        cleanup_admin = psycopg.connect(
            dsn(str(admin_db_params["dbname"]), admin_user, admin_password), autocommit=True
        )
        with cleanup_admin.cursor() as cur:
            cur.execute(
                pgsql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    pgsql.Identifier(test_db)
                )
            )
            cur.execute(pgsql.SQL("DROP ROLE IF EXISTS {}").format(pgsql.Identifier(app_role)))
        cleanup_admin.close()


def _settings(db_url: str) -> Settings:
    return Settings(
        _env_file=None,
        database_url=SecretStr(db_url),
        api_token=SecretStr(TOKEN),
    )


def _insert_params(
    engine: Engine,
    uid: str,
    ticker: str,
    *,
    lot_size: int,
    valid_from: datetime,
    available_ts: datetime,
) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type)"
                " VALUES (:uid, :ticker, 'TQBR', 'EQUITY')"
                " ON CONFLICT (instrument_uid) DO NOTHING"
            ),
            {"uid": uid, "ticker": ticker},
        )
        conn.execute(
            text(
                "INSERT INTO instrument_params_history ("
                "instrument_uid, valid_from, valid_to, lot_size, min_price_increment,"
                " currency, source, available_ts"
                ") VALUES (:uid, :vf, NULL, :lot, 0.01, 'RUB', 'analytics-it', :avail)"
            ),
            {"uid": uid, "vf": valid_from, "lot": lot_size, "avail": available_ts},
        )


def _insert_bar(engine: Engine, uid: str, *, close: str, end_ts: datetime) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO bars ("
                "instrument_uid, timeframe, start_ts, end_ts, open, high, low, close,"
                " volume_lots, value_rub, is_stale, source, available_ts"
                ") VALUES (:uid, '1m', :st, :et, :c, :c2, :c3, :c, 10, 1000, FALSE,"
                " 'analytics-it', :et)"
            ),
            {
                "uid": uid,
                "st": end_ts - timedelta(minutes=1),
                "et": end_ts,
                "c": Decimal(close),
                "c2": Decimal(close) + Decimal("1"),
                "c3": Decimal(close) - Decimal("1"),
            },
        )


def _insert_outcome(
    engine: Engine,
    signal_id: UUID,
    *,
    was_executed: bool,
    realized_pnl: str = "0",
    costs: str = "0",
    hypothetical_bps: str | None = None,
    horizon_end: datetime,
) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO signal_outcomes ("
                "outcome_id, signal_id, was_executed, horizon_end_ts, entry_vwap, exit_vwap,"
                " realized_pnl_rub, costs_rub, hypothetical_return_bps, computed_at, trace_id"
                ") VALUES (:oid, :sid, :exec, :he, 100, 101, :pnl, :costs, :hyp, :ca, :tr)"
            ),
            {
                "oid": uuid4(),
                "sid": signal_id,
                "exec": was_executed,
                "he": horizon_end,
                "pnl": Decimal(realized_pnl),
                "costs": Decimal(costs),
                "hyp": Decimal(hypothetical_bps) if hypothetical_bps is not None else None,
                "ca": datetime.now(UTC),
                "tr": f"out-{uuid4().hex}",
            },
        )


def _order_event(
    intent: OrderIntent, order_uuid: UUID, src: OrderStatus, dst: OrderStatus, at: datetime
) -> OrderEvent:
    return OrderEvent(
        event_id=uuid4(),
        event_ts=at,
        recv_ts=at,
        mono_ns=1000,
        stream_id="analytics-it",
        trace_id=intent.trace_id,
        order_uuid=order_uuid,
        intent_id=intent.intent_id,
        idempotency_key=intent.idempotency_key,
        from_status=src,
        to_status=dst,
        account_id=intent.account_id,
        reason_code="ANALYTICS_IT",
    )


def _build_signal(
    *,
    ticker: str,
    uid: str,
    direction: Direction,
    generated_at: datetime,
    strategy_id: str = "strat_alpha",
) -> Signal:
    return Signal(
        signal_id=uuid4(),
        strategy_id=strategy_id,
        code_version="0123456789abcdef",
        source=SignalSource.QUANT_RULE,
        instrument_uid=uid,
        ticker=ticker,
        class_code="TQBR",
        direction=direction,
        horizon_seconds=3600,
        generated_at=generated_at,
        data_asof=generated_at - timedelta(seconds=5),
        valid_until=generated_at + timedelta(minutes=30),
        ref_price=Decimal("100"),
        max_entry_price=Decimal("150") if direction == Direction.LONG else None,
        min_entry_price=None,
        risk_budget_rub=Decimal("100000"),
        invalidation_price=Decimal("80") if direction == Direction.LONG else None,
        evidence_refs=["doc-it-1"],
    )


def _build_decision(
    signal: Signal,
    limits_sha: str,
    *,
    approved: bool = True,
    qty_lots: int = 1,
    limit_price: str = "120",
    effect: PositionEffect = PositionEffect.OPEN,
    rule_codes: list[str] | None = None,
) -> RiskDecision:
    decided_at = signal.generated_at + timedelta(seconds=10)
    return RiskDecision(
        decision_id=uuid4(),
        trace_id=f"dec-{uuid4().hex}",
        signal_id=signal.signal_id,
        approved=approved,
        rule_codes=rule_codes or ([] if approved else ["MAX_TICKER_CAP"]),
        qty_lots=qty_lots if approved else 0,
        limit_price=Decimal(limit_price) if approved else None,
        position_effect=effect,
        limits_sha256=limits_sha,
        state_hash="a" * 64,
        kill_switch=KillSwitchMode.NORMAL,
        autonomy=AutonomyLevel.L2,
        decided_at=decided_at,
    )


async def _place_order(
    wal: PostgresWalStore,
    signal: Signal,
    decision: RiskDecision,
    *,
    account_id: str,
    position_lots: int,
    send_to: OrderStatus = OrderStatus.ACKED,
) -> OrderIntent:
    submission = build_order_intent_submission(
        signal,
        decision,
        account_id=account_id,
        asset_type=AssetType.EQUITY,
        position_lots=position_lots,
    )
    intent = submission.intent
    await wal.save_signal_and_decision(signal, decision)
    await wal.commit_intent(intent, decision, submission.lineage)
    order_uuid = deterministic_uuid("paper", f"order:{intent.intent_id}")
    events: list[tuple[OrderStatus, OrderStatus]] = [(OrderStatus.WAL_WRITTEN, OrderStatus.SENT)]
    if send_to == OrderStatus.ACKED:
        events.append((OrderStatus.SENT, OrderStatus.ACKED))
    elif send_to != OrderStatus.SENT:
        raise ValueError("send_to must be SENT or ACKED in helper")
    for src, dst in events:
        await wal.record_event(_order_event(intent, order_uuid, src, dst, datetime.now(UTC)))
    return intent


def _fill(
    intent: OrderIntent,
    *,
    qty: int,
    price: str,
    fee: str,
    trade_ts: datetime,
) -> FillEvent:
    order_uuid = deterministic_uuid("paper", f"order:{intent.intent_id}")
    return FillEvent(
        account_id=intent.account_id,
        trade_id=f"trd-{uuid4().hex}",
        order_uuid=order_uuid,
        instrument_uid=intent.instrument_uid,
        side=intent.side,
        qty_lots=qty,
        price=Decimal(price),
        commission_rub=Decimal(fee),
        trade_ts=trade_ts,
        settlement_date=date(2026, 12, 28),
        recv_ts=datetime.now(UTC),
        mono_ns=1,
        stream_id="analytics-it",
        trace_id=intent.trace_id,
    )


async def _seed_sber_closed_and_signals(
    engine: Engine, account_id: str, t_base: datetime
) -> dict[str, Any]:
    limits = default_risk_limits()
    limits_sha = compute_limits_sha256(limits)
    wal = PostgresWalStore(engine, limits=limits)
    ledger = PostgresLedgerStore(engine)

    _insert_params(
        engine,
        "uid-sber",
        "SBER",
        lot_size=10,
        valid_from=t_base - timedelta(days=1),
        available_ts=t_base - timedelta(days=1),
    )

    s_long = _build_signal(
        ticker="SBER", uid="uid-sber", direction=Direction.LONG, generated_at=t_base
    )
    d_long = _build_decision(
        s_long, limits_sha, qty_lots=3, limit_price="105", effect=PositionEffect.OPEN
    )
    i_long = await _place_order(wal, s_long, d_long, account_id=account_id, position_lots=0)
    await ledger.record_fill(
        _fill(i_long, qty=1, price="100", fee="1", trade_ts=t_base + timedelta(seconds=20)),
        lot_size=10,
    )
    await ledger.record_fill(
        _fill(i_long, qty=2, price="102", fee="2", trade_ts=t_base + timedelta(seconds=30)),
        lot_size=10,
    )

    s_close = _build_signal(
        ticker="SBER",
        uid="uid-sber",
        direction=Direction.FLAT,
        generated_at=t_base + timedelta(seconds=40),
        strategy_id="strat_alpha",
    )
    d_close = _build_decision(
        s_close, limits_sha, qty_lots=3, limit_price="90", effect=PositionEffect.CLOSE
    )
    i_close = await _place_order(wal, s_close, d_close, account_id=account_id, position_lots=3)
    await ledger.record_fill(
        _fill(i_close, qty=3, price="110", fee="3", trade_ts=t_base + timedelta(seconds=60)),
        lot_size=10,
    )

    t_old = datetime.now(UTC) - timedelta(hours=3)
    s_veto = _build_signal(
        ticker="SBER",
        uid="uid-sber",
        direction=Direction.LONG,
        generated_at=t_old,
        strategy_id="strat_beta",
    )
    d_veto = _build_decision(s_veto, limits_sha, approved=False)
    await wal.save_signal_and_decision(s_veto, d_veto)

    # Expired signal on GAZP whose order reached EXPIRED without fills.
    s_exp = _build_signal(
        ticker="GAZP",
        uid="uid-gazp",
        direction=Direction.LONG,
        generated_at=t_base,
        strategy_id="strat_alpha",
    )
    d_exp = _build_decision(s_exp, limits_sha, qty_lots=1, limit_price="99")
    i_exp = await _place_order(
        wal, s_exp, d_exp, account_id=account_id, position_lots=0, send_to=OrderStatus.SENT
    )
    await wal.record_event(
        _order_event(
            i_exp,
            deterministic_uuid("paper", f"order:{i_exp.intent_id}"),
            OrderStatus.SENT,
            OrderStatus.EXPIRED,
            datetime.now(UTC),
        )
    )

    _insert_outcome(
        engine,
        s_veto.signal_id,
        was_executed=False,
        realized_pnl="0",
        costs="0",
        hypothetical_bps="125.5",
        horizon_end=t_old + timedelta(minutes=30),
    )
    _insert_outcome(
        engine,
        s_long.signal_id,
        was_executed=True,
        realized_pnl="254",
        costs="6",
        hypothetical_bps=None,
        horizon_end=t_base + timedelta(minutes=30),
    )
    return {
        "s_long": s_long,
        "s_close": s_close,
        "s_veto": s_veto,
        "s_exp": s_exp,
        "wal": wal,
        "ledger": ledger,
        "limits": limits,
        "limits_sha": limits_sha,
    }


def test_signal_registry_chain_and_pagination_on_restricted_role(pg_databases) -> None:
    app_engine = create_engine(pg_databases["app_sa_url"])
    account_id = "ACC-SIG"
    t_base = datetime.now(UTC) - timedelta(minutes=20)
    try:
        ctx = asyncio.run(_seed_sber_closed_and_signals(app_engine, account_id, t_base))
        app = create_app(_settings(pg_databases["app_sa_url"]))
        with TestClient(app) as client:
            ready = client.get("/readyz")
            assert ready.status_code == 200 and ready.json()["status"] == "ready"

            base_url = "/internal/v1/analytics/signals"
            assert client.get(base_url).status_code == 401
            assert client.get(base_url, headers={"X-API-Key": "bad-key"}).status_code == 401

            headers = {"X-API-Key": TOKEN}
            p0 = client.get(f"{base_url}?limit=2&offset=0", headers=headers)
            assert p0.status_code == 200, p0.text
            b0 = p0.json()
            assert b0["total"] == 4 and len(b0["items"]) == 2 and b0["has_more"] is True
            assert b0["as_of"].endswith("+00:00")
            assert b0["entry_basis_summary"]["signals_total_in_scope"] == 3
            assert b0["entry_basis_summary"]["signals_in_scope"] == 3
            assert all("rationale" in x and x["rationale"]["text_ru"] for x in b0["items"])
            p1 = client.get(f"{base_url}?limit=2&offset=2", headers=headers).json()
            assert p1["total"] == 4 and len(p1["items"]) == 2
            assert p1["has_more"] is False
            ids_p0 = {x["signal_id"] for x in b0["items"]}
            ids_p1 = {x["signal_id"] for x in p1["items"]}
            assert len(ids_p0 & ids_p1) == 0 and len(ids_p0 | ids_p1) == 4

            all_items = b0["items"] + p1["items"]
            assert all(isinstance(x["ref_price"], str) for x in all_items)
            assert all(x["generated_at"].endswith("+00:00") for x in all_items)

            by_ticker = client.get(f"{base_url}?ticker=SBER", headers=headers).json()
            assert by_ticker["total"] == 3
            by_dir = client.get(f"{base_url}?direction=FLAT", headers=headers).json()
            assert by_dir["total"] == 1
            assert by_dir["items"][0]["signal_id"] == str(ctx["s_close"].signal_id)
            assert by_dir["entry_basis_summary"]["signals_total_in_scope"] == 0
            assert by_dir["entry_basis_summary"]["by_basis"] == []

            veto_rows = client.get(f"{base_url}?risk_approved=false", headers=headers).json()
            assert veto_rows["total"] == 1
            v_item = veto_rows["items"][0]
            assert v_item["signal_id"] == str(ctx["s_veto"].signal_id)
            assert v_item["funnel_stage"] == "RISK_REJECTED"
            assert v_item["is_active"] is False
            assert v_item["was_executed"] is False
            assert Decimal(v_item["outcome_realized_pnl_rub"]) == Decimal("0")
            assert Decimal(v_item["hypothetical_return_bps"]) == Decimal("125.5")

            was_exec_false = client.get(f"{base_url}?was_executed=false", headers=headers).json()
            assert was_exec_false["total"] == 1
            assert was_exec_false["items"][0]["signal_id"] == str(ctx["s_veto"].signal_id)
            was_exec_true = client.get(f"{base_url}?was_executed=true", headers=headers).json()
            assert was_exec_true["total"] == 1
            assert was_exec_true["items"][0]["signal_id"] == str(ctx["s_long"].signal_id)
            assert was_exec_true["items"][0]["funnel_stage"] == "FILLED"

            active = client.get(f"{base_url}?active_only=true", headers=headers).json()
            assert active["total"] == 3
            assert str(ctx["s_veto"].signal_id) not in {x["signal_id"] for x in active["items"]}

            chain_r = client.get(f"{base_url}/{ctx['s_long'].signal_id}", headers=headers)
            assert chain_r.status_code == 200, chain_r.text
            chain = chain_r.json()
            assert chain["signal"]["signal_id"] == str(ctx["s_long"].signal_id)
            assert chain["is_active"] is True
            assert chain["signal_rationale"]["action_short_ru"] == "ПОКУПКА"
            assert len(chain["risk_decisions"]) == 1
            assert len(chain["order_intents"]) == 1 and len(chain["orders"]) == 1
            assert chain["orders"][0]["status"] == "FILLED"
            to_statuses = [e["to_status"] for e in chain["order_events"]]
            assert to_statuses[:4] == [
                "RISK_APPROVED",
                "WAL_WRITTEN",
                "SENT",
                "ACKED",
            ]
            seqs = [e["ingest_seq"] for e in chain["order_events"]]
            assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
            assert len(chain["fills"]) == 2
            assert all(f["signal_id"] == str(ctx["s_long"].signal_id) for f in chain["fills"])
            assert len(chain["position_postings"]) == 2
            assert len(chain["cash_postings"]) == 4
            assert chain["outcome"]["was_executed"] is True
            assert Decimal(chain["outcome"]["realized_pnl_rub"]) == Decimal("254")
            assert "password" not in chain_r.text.lower()

            veto_chain = client.get(f"{base_url}/{ctx['s_veto'].signal_id}", headers=headers).json()
            assert veto_chain["risk_decisions"][0]["approved"] is False
            assert veto_chain["order_intents"] == [] and veto_chain["fills"] == []
            assert veto_chain["outcome"]["was_executed"] is False
            assert Decimal(veto_chain["outcome"]["realized_pnl_rub"]) == Decimal("0")
            assert Decimal(veto_chain["outcome"]["hypothetical_return_bps"]) == Decimal("125.5")

            exp_chain = client.get(f"{base_url}/{ctx['s_exp'].signal_id}", headers=headers).json()
            assert exp_chain["orders"][0]["status"] == "EXPIRED"
            assert exp_chain["fills"] == [] and exp_chain["outcome"] is None

            missing = client.get(f"{base_url}/{uuid4()}", headers=headers)
            assert missing.status_code == 404
    finally:
        app_engine.dispose()


def test_trade_registry_summary_pagination_and_detail_reconcile_on_ledger(
    pg_databases,
) -> None:
    app_engine = create_engine(pg_databases["app_sa_url"])
    account_id = "ACC-TRADES"
    t_base = datetime.now(UTC) - timedelta(minutes=40)
    try:
        ctx = asyncio.run(_seed_sber_closed_and_signals(app_engine, account_id, t_base))
        wal: PostgresWalStore = ctx["wal"]
        ledger: PostgresLedgerStore = ctx["ledger"]
        limits_sha = str(ctx["limits_sha"])

        _insert_params(
            app_engine,
            "uid-gazp",
            "GAZP",
            lot_size=10,
            valid_from=t_base - timedelta(days=1),
            available_ts=t_base - timedelta(days=1),
        )
        s_g_open = _build_signal(
            ticker="GAZP",
            uid="uid-gazp",
            direction=Direction.LONG,
            generated_at=t_base,
            strategy_id="strat_gazp",
        )
        d_g_open = _build_decision(
            s_g_open,
            limits_sha,
            qty_lots=3,
            limit_price="55",
            effect=PositionEffect.OPEN,
        )
        s_g_close = _build_signal(
            ticker="GAZP",
            uid="uid-gazp",
            direction=Direction.FLAT,
            generated_at=t_base + timedelta(seconds=70),
            strategy_id="strat_gazp",
        )
        d_g_close = _build_decision(
            s_g_close,
            limits_sha,
            qty_lots=1,
            limit_price="55",
            effect=PositionEffect.CLOSE,
        )

        async def seed_open() -> None:
            i_g_open = await _place_order(
                wal, s_g_open, d_g_open, account_id=account_id, position_lots=0
            )
            await ledger.record_fill(
                _fill(
                    i_g_open,
                    qty=3,
                    price="50",
                    fee="3",
                    trade_ts=t_base + timedelta(seconds=80),
                ),
                lot_size=10,
            )
            i_g_close = await _place_order(
                wal, s_g_close, d_g_close, account_id=account_id, position_lots=3
            )
            await ledger.record_fill(
                _fill(
                    i_g_close,
                    qty=1,
                    price="60",
                    fee="0.5",
                    trade_ts=t_base + timedelta(seconds=90),
                ),
                lot_size=10,
            )

        asyncio.run(seed_open())
        _insert_bar(
            app_engine,
            "uid-gazp",
            close="55",
            end_ts=datetime.now(UTC) - timedelta(minutes=5),
        )

        _insert_params(
            app_engine,
            "uid-lkoh",
            "LKOH",
            lot_size=1,
            valid_from=t_base - timedelta(days=1),
            available_ts=t_base - timedelta(days=1),
        )
        s_l_open = _build_signal(
            ticker="LKOH",
            uid="uid-lkoh",
            direction=Direction.LONG,
            generated_at=t_base + timedelta(seconds=100),
            strategy_id="strat_lkoh",
        )
        d_l_open = _build_decision(s_l_open, limits_sha, qty_lots=1, limit_price="210")

        async def seed_lkoh() -> None:
            i_l = await _place_order(
                wal, s_l_open, d_l_open, account_id=account_id, position_lots=0
            )
            await ledger.record_fill(
                _fill(
                    i_l,
                    qty=1,
                    price="200",
                    fee="0.5",
                    trade_ts=t_base + timedelta(seconds=110),
                ),
                lot_size=1,
            )

        asyncio.run(seed_lkoh())

        app = create_app(_settings(pg_databases["app_sa_url"]))
        with TestClient(app) as client:
            headers = {"X-API-Key": TOKEN}
            r = client.get(
                f"/internal/v1/analytics/trades?account_id={account_id}&limit=10",
                headers=headers,
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["total"] == 3 and body["has_more"] is False
            assert body["as_of"].endswith("+00:00")

            by_ticker: dict[str, dict[str, Any]] = {x["ticker"]: x for x in body["items"]}
            sber = by_ticker["SBER"]
            assert sber["status"] == "CLOSED"
            assert Decimal(sber["entry_vwap"]) == Decimal("3040") / Decimal("30")
            assert Decimal(sber["exit_vwap"]) == Decimal("110")
            assert Decimal(sber["entry_principal_rub"]) == Decimal("3040")
            assert Decimal(sber["exit_principal_rub"]) == Decimal("3300")
            assert Decimal(sber["gross_realized_pnl_rub"]) == Decimal("260")
            assert Decimal(sber["commission_rub"]) == Decimal("6")
            assert Decimal(sber["realized_costs_rub"]) == Decimal("6")
            assert Decimal(sber["net_pnl_rub"]) == Decimal("254")
            assert Decimal(sber["realized_pnl_rub"]) == Decimal("254")
            assert Decimal(sber["return_bps"]) == (
                Decimal("254") / Decimal("3040") * Decimal("10000")
            )
            assert set(sber["signal_ids"]) == {
                str(ctx["s_long"].signal_id),
                str(ctx["s_close"].signal_id),
            }
            assert sber["open_lots"] == 0 and sber["unrealized_pnl_rub"] is None
            assert sber["entry_rationale"]["signal_id"] == str(ctx["s_long"].signal_id)
            assert sber["entry_rationale"]["action_ru"].startswith("ПОКУПКА")
            assert sber["entry_rationale"]["text_ru"]
            assert isinstance(sber["entry_vwap"], str)
            assert sber["closed_at"].endswith("+00:00")

            gazp = by_ticker["GAZP"]
            assert gazp["status"] == "OPEN" and gazp["open_lots"] == 2 and gazp["open_shares"] == 20
            assert Decimal(gazp["realized_pnl_rub"]) == Decimal("98.5")
            assert Decimal(gazp["open_cost_principal_rub"]) == Decimal("1000")
            assert Decimal(gazp["open_entry_fees_rub"]) == Decimal("2")
            assert Decimal(gazp["mark_value_rub"]) == Decimal("1100")
            assert Decimal(gazp["unrealized_pnl_rub"]) == Decimal("98")
            assert gazp["unrealized_estimated"] is True and gazp["mark_is_stale"] is False
            assert gazp["mark_source"] == "bars"
            assert Decimal(gazp["net_pnl_rub"]) == Decimal("98.5")

            lkoh = by_ticker["LKOH"]
            assert lkoh["status"] == "OPEN"
            assert lkoh["unrealized_pnl_rub"] is None
            assert lkoh["unrealized_note"] == "MARK_PRICE_UNAVAILABLE"
            assert lkoh["mark_is_stale"] is None

            s_all = body["summary"]
            assert s_all["closed_count"] == 1 and s_all["open_count"] == 2
            assert s_all["win_count"] == 1
            assert Decimal(s_all["win_rate"]) == Decimal("1")
            assert Decimal(s_all["net_pnl_rub"]) == Decimal("254")
            assert Decimal(s_all["closed_gross_pnl_rub"]) == Decimal("260")
            assert Decimal(s_all["closed_commissions_rub"]) == Decimal("6")
            assert Decimal(s_all["open_partial_realized_pnl_rub"]) == Decimal("98.5")
            assert s_all["profit_factor"] is None
            assert s_all["profit_factor_note"] == "NO_LOSING_TRADES"
            assert s_all["unrealized_pnl_rub"] is None
            assert s_all["unrealized_missing_mark_count"] == 1
            assert s_all["unrealized_complete"] is False
            ebs = s_all["entry_basis_summary"]
            assert sum(x["cycles_total"] for x in ebs["by_entry_basis"]) == 3
            assert sum(x["closed_count"] for x in ebs["by_entry_basis"]) == 1

            pages = []
            for offset in range(3):
                page = client.get(
                    f"/internal/v1/analytics/trades?account_id={account_id}&limit=1&offset={offset}",
                    headers=headers,
                ).json()
                assert page["summary"] == s_all
                assert page["total"] == 3
                assert page["has_more"] is (offset < 2)
                pages.append(page["items"][0])
            page_ids = [x["cycle_id"] for x in pages]
            assert len(set(page_ids)) == 3
            assert set(page_ids) == {x["cycle_id"] for x in body["items"]}

            closed_only = client.get(
                f"/internal/v1/analytics/trades?account_id={account_id}&status=CLOSED",
                headers=headers,
            ).json()
            assert closed_only["total"] == 1
            assert closed_only["summary"]["closed_count"] == 1
            assert closed_only["summary"]["unrealized_complete"] is True
            assert Decimal(closed_only["summary"]["unrealized_pnl_rub"]) == Decimal("0")

            open_only = client.get(
                f"/internal/v1/analytics/trades?account_id={account_id}&status=OPEN",
                headers=headers,
            ).json()
            assert open_only["total"] == 2
            assert open_only["summary"]["closed_count"] == 0
            assert open_only["summary"]["profit_factor_note"] == "NO_CLOSED_TRADES"
            assert all(
                x["win_rate_pct"] is None
                for x in open_only["summary"]["entry_basis_summary"]["by_entry_basis"]
            )

            by_sig_a = client.get(
                f"/internal/v1/analytics/trades?account_id={account_id}&signal_id={ctx['s_long'].signal_id}",
                headers=headers,
            ).json()
            by_sig_b = client.get(
                f"/internal/v1/analytics/trades?account_id={account_id}&signal_id={ctx['s_close'].signal_id}",
                headers=headers,
            ).json()
            assert by_sig_a["total"] == 1 and by_sig_b["total"] == 1
            assert (
                by_sig_a["items"][0]["cycle_id"]
                == by_sig_b["items"][0]["cycle_id"]
                == sber["cycle_id"]
            )
            assert by_sig_b["items"][0]["entry_rationale"]["signal_id"] == str(
                ctx["s_long"].signal_id
            )

            by_sort = client.get(
                f"/internal/v1/analytics/trades?account_id={account_id}&sort=closed_at",
                headers=headers,
            ).json()
            assert by_sort["items"][0]["cycle_id"] == sber["cycle_id"]

            other_acc = client.get(
                "/internal/v1/analytics/trades?account_id=NO_SUCH_ACCOUNT",
                headers=headers,
            ).json()
            assert other_acc["total"] == 0 and other_acc["items"] == []
            assert other_acc["summary"]["closed_count"] == 0
            assert other_acc["summary"]["profit_factor_note"] == "NO_CLOSED_TRADES"
            assert other_acc["summary"]["entry_basis_summary"]["by_entry_basis"] == []

            det_sber = client.get(
                f"/internal/v1/analytics/trades/{sber['cycle_id']}?account_id={account_id}",
                headers=headers,
            )
            assert det_sber.status_code == 200, det_sber.text
            ds = det_sber.json()
            assert ds["trade"]["cycle_id"] == sber["cycle_id"]
            assert len(ds["fills"]) == 3 and ds["trade"]["fills_count"] == 3
            assert len(ds["position_postings"]) == 3
            assert len(ds["cash_postings"]) == 6
            assert ds["reconciliation"]["reconciles"] is True
            assert Decimal(ds["reconciliation"]["cash_net_postings_rub"]) == Decimal("254")
            assert Decimal(ds["reconciliation"]["expected_cash_net_rub"]) == Decimal("254")
            assert ds["reconciliation"]["position_ledger_net_lots"] == 0

            det_gazp = client.get(
                f"/internal/v1/analytics/trades/{gazp['cycle_id']}?account_id={account_id}",
                headers=headers,
            ).json()
            assert det_gazp["reconciliation"]["reconciles"] is True
            assert Decimal(det_gazp["reconciliation"]["cash_net_postings_rub"]) == Decimal("-903.5")
            assert Decimal(det_gazp["reconciliation"]["expected_cash_net_rub"]) == Decimal("-903.5")
            assert det_gazp["reconciliation"]["position_ledger_net_lots"] == 2

            wrong_acc = client.get(
                f"/internal/v1/analytics/trades/{sber['cycle_id']}?account_id=OTHER_ACC",
                headers=headers,
            )
            assert wrong_acc.status_code == 404
            missing_id = client.get(
                f"/internal/v1/analytics/trades/{uuid4()}?account_id={account_id}",
                headers=headers,
            )
            assert missing_id.status_code == 404
    finally:
        app_engine.dispose()


def test_trade_registry_fails_closed_on_missing_params_nontrade_and_oversell(
    pg_databases,
) -> None:
    app_engine = create_engine(pg_databases["app_sa_url"])
    limits = default_risk_limits()
    limits_sha = compute_limits_sha256(limits)
    t_base = datetime.now(UTC) - timedelta(minutes=30)
    app = create_app(_settings(pg_databases["app_sa_url"]))

    async def seed_order_fill(
        account_id: str,
        ticker: str,
        uid: str,
        direction: Direction,
        effect: PositionEffect,
        position_lots: int,
    ) -> None:
        wal = PostgresWalStore(app_engine, limits=limits)
        ledger = PostgresLedgerStore(app_engine)
        sig = _build_signal(ticker=ticker, uid=uid, direction=direction, generated_at=t_base)
        dec = _build_decision(
            sig,
            limits_sha,
            qty_lots=1,
            limit_price="105" if direction == Direction.LONG else "95",
            effect=effect,
        )
        intent = await _place_order(
            wal, sig, dec, account_id=account_id, position_lots=position_lots
        )
        await ledger.record_fill(
            _fill(
                intent,
                qty=1,
                price="100",
                fee="1",
                trade_ts=t_base + timedelta(seconds=20),
            ),
            lot_size=10,
        )

    try:
        asyncio.run(
            seed_order_fill(
                "ACC-LOT",
                "NOLOT",
                "uid-nolot",
                Direction.LONG,
                PositionEffect.OPEN,
                0,
            )
        )
        asyncio.run(
            seed_order_fill(
                "ACC-NONTRADE",
                "NT",
                "uid-nt",
                Direction.LONG,
                PositionEffect.OPEN,
                0,
            )
        )
        asyncio.run(
            seed_order_fill(
                "ACC-SELL",
                "OVRS",
                "uid-ovrs",
                Direction.FLAT,
                PositionEffect.CLOSE,
                0,
            )
        )
        _insert_params(
            app_engine,
            "uid-ovrs",
            "OVRS",
            lot_size=10,
            valid_from=t_base - timedelta(days=1),
            available_ts=t_base - timedelta(days=1),
        )

        with TestClient(app) as client:
            headers = {"X-API-Key": TOKEN}

            # 1. Missing lot_size in PIT history -> fail closed, then recover after backfill.
            r_missing_lot = client.get(
                "/internal/v1/analytics/trades?account_id=ACC-LOT", headers=headers
            )
            assert r_missing_lot.status_code == 503
            assert r_missing_lot.json()["detail"] == {
                "code": "analytics_data_incomplete",
                "reason_code": "LOT_SIZE_HISTORY_MISSING",
            }
            assert pg_databases["app_password"] not in r_missing_lot.text
            assert "postgresql" not in r_missing_lot.text.lower()

            _insert_params(
                app_engine,
                "uid-nolot",
                "NOLOT",
                lot_size=10,
                valid_from=t_base - timedelta(days=1),
                available_ts=t_base - timedelta(days=1),
            )
            r_after_backfill = client.get(
                "/internal/v1/analytics/trades?account_id=ACC-LOT", headers=headers
            )
            assert r_after_backfill.status_code == 200, r_after_backfill.text
            assert r_after_backfill.json()["total"] == 1

            # 2. SELL on zero position -> SHORT cycle allowed (two-sided analytics, ADR-0023).
            r_short = client.get(
                "/internal/v1/analytics/trades?account_id=ACC-SELL", headers=headers
            )
            assert r_short.status_code == 200 and "SHORT" in r_short.text
            assert pg_databases["app_password"] not in r_short.text

            # 3. Non-trade position_ledger postings are never silently ignored.
            with app_engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO position_ledger ("
                        "entry_id, account_id, instrument_uid, fill_id, qty_lots_delta,"
                        " trade_ts, settlement_date, entry_type, trace_id"
                        ") VALUES (:eid, 'ACC-NONTRADE', 'uid-nt', NULL, 1,"
                        " :ts, :sd, 'CORPORATE_ACTION', 'nt-trace-123456')"
                    ),
                    {
                        "eid": uuid4(),
                        "ts": t_base + timedelta(seconds=40),
                        "sd": t_base.date(),
                    },
                )
            r_nt = client.get(
                "/internal/v1/analytics/trades?account_id=ACC-NONTRADE",
                headers=headers,
            )
            assert r_nt.status_code == 503
            assert r_nt.json()["detail"]["reason_code"] == (
                "NON_TRADE_POSITION_POSTINGS_UNSUPPORTED"
            )
            assert pg_databases["app_password"] not in r_nt.text
    finally:
        app_engine.dispose()
