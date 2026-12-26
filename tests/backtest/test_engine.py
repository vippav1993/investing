from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from psycopg.types.json import Jsonb

from moex_agent.backtest.engine import SimulationInstrument, StrategyBacktestEngine
from moex_agent.backtest.runner import run_backtest, run_replay
from moex_agent.core.enums import SessionProfileName
from moex_agent.core.messages import BarEvent, QuoteEvent
from moex_agent.execution.matching import MatchingInstrumentContext
from moex_agent.risk.kernel import InstrumentRiskSpec
from moex_agent.risk.limits import default_risk_limits

T0 = datetime(2025, 1, 6, 7, 0, tzinfo=UTC)


class FakeCursor:
    def __init__(self, conn: FakeConnection) -> None:
        self.conn = conn

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: dict) -> None:
        self.conn.executed.append((sql, params))


class FakeConnection:
    def __init__(self) -> None:
        self.executed: list[tuple[str, dict]] = []
        self.commits = 0

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1


def settlement_for(at: datetime) -> date:
    day = at.date() + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def sample_events() -> list[BarEvent | QuoteEvent]:
    events: list[BarEvent | QuoteEvent] = []
    price = 100
    seq = 1
    for i in range(75):
        if i < 52:
            price += 2
        elif i < 60:
            price -= 4
        elif i < 66:
            price -= 3
        else:
            price += 2
        start = T0 + timedelta(days=i)
        available = start + timedelta(hours=11)
        close = Decimal(price)
        bar = BarEvent(
            instrument_uid="uid-1",
            ticker="SBER",
            class_code="TQBR",
            timeframe="1d",
            start_ts=start,
            end_ts=start + timedelta(hours=10),
            available_ts=available,
            open=close - Decimal("1"),
            high=close + Decimal("2"),
            low=close - Decimal("3"),
            close=close,
            volume_lots=100_000,
            trace_id=f"bar-{i:08d}",
            recv_ts=available,
            mono_ns=int((available - T0).total_seconds() * 1_000_000_000),
            stream_id="bars",
            ingest_seq=seq,
        )
        events.append(bar)
        seq += 1
        qtime = available + timedelta(seconds=1)
        quote = QuoteEvent(
            instrument_uid="uid-1",
            ticker="SBER",
            class_code="TQBR",
            bid_price=close * Decimal("0.999"),
            ask_price=close * Decimal("1.001"),
            bid_lots=10000,
            ask_lots=10000,
            last_price=close,
            trading_status="SECURITY_TRADING_STATUS_NORMAL_TRADING",
            session_profile=SessionProfileName.MAIN,
            orderbook_consistent=True,
            recv_ts=qtime,
            mono_ns=bar.mono_ns + 1_000_000_000,
            stream_id="quotes",
            trace_id=f"quote-{i:08d}",
            ingest_seq=seq,
        )
        events.append(quote)
        seq += 1
    return events


def factory() -> StrategyBacktestEngine:
    return StrategyBacktestEngine(
        instruments={
            "uid-1": SimulationInstrument(
                risk=InstrumentRiskSpec(
                    instrument_uid="uid-1",
                    sector="banks",
                    lot_size=1,
                    tick=Decimal("0.01"),
                    limit_up=Decimal("1000"),
                    limit_down=Decimal("1"),
                ),
                matching=MatchingInstrumentContext(
                    instrument_uid="uid-1",
                    lot_size=1,
                    tick=Decimal("0.01"),
                    limit_up=Decimal("1000"),
                    limit_down=Decimal("1"),
                    adv_shares=Decimal("100000000"),
                    sigma_day_bps=Decimal("100"),
                ),
                ticker="SBER",
                class_code="TQBR",
                session_volume_lots=Decimal("1000000"),
            )
        },
        limits=default_risk_limits(),
        initial_cash_rub=Decimal("1000000"),
        initial_settlement_date=settlement_for(T0),
        start_time=T0,
        code_version="0123456789abcdef",
        settlement_date_for=settlement_for,
    )


def test_backtest_and_replay_are_identical_and_registered_first() -> None:
    events = sample_events()
    replay1 = run_replay(factory, events)
    replay2 = run_replay(factory, events)
    assert replay1 == replay2
    assert replay1.decisions_sha256() == replay2.decisions_sha256()
    assert replay1.intents_sha256() == replay2.intents_sha256()
    assert replay1.intents and replay1.fills and replay1.closed_trades

    conn = FakeConnection()
    run = run_backtest(
        conn,  # type: ignore[arg-type]
        engine_factory=factory,
        events=events,
        experiment_family="baseline-family",
        strategy_id="baseline_pullback_trend_v1",
        code_version="0123456789abcdef",
        params={"version": 1},
        dataset_hash="c" * 64,
        split="IS",
        created_by="CI",
        started_at=T0,
        finished_at=lambda: T0 + timedelta(days=80),
    )
    assert run.result == replay1
    insert_index = next(
        i for i, (sql, _) in enumerate(conn.executed) if "INSERT INTO experiment_trials" in sql
    )
    assert conn.commits == 2 and insert_index == 0
    metrics_params = next(p for sql, p in conn.executed if "status = 'COMPLETED'" in sql)
    assert isinstance(metrics_params["metrics"], Jsonb)


def test_replay_rejects_non_ingest_order_and_l2_without_approval() -> None:
    events = sample_events()
    with pytest.raises(Exception, match="ingest_seq"):
        run_replay(factory, [events[1], events[0]])

    def no_approval_factory() -> StrategyBacktestEngine:
        engine = factory()
        engine.allow_simulated_l2_approvals = False
        return engine

    result = run_replay(no_approval_factory, events)
    assert result.intents == ()
    assert result.veto_counts.get("L2_AWAITING_HUMAN_APPROVAL", 0) > 0
