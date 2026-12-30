from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

from moex_agent.core.enums import AssetType
from moex_agent.core.messages import BarEvent, RiskDecision
from moex_agent.core.signal import Signal
from moex_agent.risk.kernel import InstrumentRiskSpec
from moex_agent.risk.kill_switch import KillSwitchSnapshot
from moex_agent.risk.limits import load_risk_limits
from moex_agent.runtime.strategy_service import StrategyEngineService, _PortfolioSnapshotData
from moex_agent.strategies.baseline import PositionContext
from moex_agent.strategies.features import TotalReturnAdjustment
from moex_agent.strategies.protocol import BarStrategy
from moex_agent.strategies.top100_trio import (
    BollingerRsiReversionStrategy,
    DonchianRvolBreakoutStrategy,
)

UID = "uid-bars-held-test"
BASE = datetime(2026, 12, 30, 8, 0, 0, tzinfo=UTC)


def _bar(start: datetime, close: str, *, seq: int, av: datetime | None = None) -> BarEvent:
    end = start + timedelta(minutes=5)
    c = Decimal(close)
    return BarEvent(
        instrument_uid=UID,
        ticker="TST",
        class_code="TQBR",
        timeframe="5m",
        start_ts=start,
        end_ts=end,
        open=c,
        high=c + Decimal("0.2"),
        low=c - Decimal("0.2"),
        close=c,
        volume_lots=1000,
        available_ts=av if av is not None else end + timedelta(seconds=7),
        trace_id=f"trace-{seq:08d}",
        recv_ts=av if av is not None else end + timedelta(seconds=7),
        mono_ns=seq * 1_000_000,
        stream_id="test-bars",
        ingest_seq=seq,
    )


class _RecordingStrategy:
    def __init__(self, inner: BarStrategy | None = None) -> None:
        self.positions: list[PositionContext] = []
        self.signals: list[Signal] = []
        self._inner = inner

    def evaluate(
        self,
        *,
        instrument_uid: str,
        ticker: str,
        class_code: str,
        bars: Sequence[BarEvent],
        adjustments: Sequence[TotalReturnAdjustment],
        position: PositionContext,
        now: datetime,
        risk_budget_rub: Decimal,
        code_version: str,
        evidence_refs: Sequence[str] = (),
    ) -> Signal | None:
        self.positions.append(position)
        if self._inner is not None:
            sig = self._inner.evaluate(
                instrument_uid=instrument_uid,
                ticker=ticker,
                class_code=class_code,
                bars=bars,
                adjustments=adjustments,
                position=position,
                now=now,
                risk_budget_rub=risk_budget_rub,
                code_version=code_version,
                evidence_refs=evidence_refs,
            )
            if sig is not None:
                self.signals.append(sig)
            return sig
        return None


class _UnitStrategyService(StrategyEngineService):
    def __init__(self, *args: Any, snap: _PortfolioSnapshotData, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._snap = snap
        self.committed: list[tuple[int, Signal | None, RiskDecision | None]] = []

    async def start(self) -> None:
        self._started = True

    def _read_portfolio_snapshot_sync(self) -> _PortfolioSnapshotData:
        return self._snap

    def _commit_bar_tx(
        self,
        bar: BarEvent,
        seq: int,
        signal: Signal | None,
        decision: RiskDecision | None,
    ) -> None:
        self.committed.append((seq, signal, decision))


def _make_service(
    strategy: BarStrategy, *, opened_at: datetime | None, qty_lots: int, start_time: datetime
) -> tuple[_UnitStrategyService, Engine]:
    engine = create_engine("sqlite://")
    limits = load_risk_limits(Path(__file__).resolve().parents[2] / "config" / "risk_limits.yaml")
    spec = InstrumentRiskSpec(
        instrument_uid=UID,
        sector="test",
        asset_type=AssetType.EQUITY,
        lot_size=1,
        tick=Decimal("0.01"),
        short_allowed=True,
    )
    snap = _PortfolioSnapshotData(
        positions_lots={UID: qty_lots} if qty_lots != 0 else {},
        cash_total=Decimal("1000000"),
        settled_cash=Decimal("1000000"),
        reserved=Decimal("0"),
        open_incidents=0,
        kill_switch=KillSwitchSnapshot.initial_normal(start_time),
        episode_starts={UID: opened_at},
    )
    svc = _UnitStrategyService(
        engine,
        account_id="acc-bars-held-unit",
        instruments={UID: spec},
        limits=limits,
        start_time=start_time,
        initial_nav_rub=Decimal("1000000"),
        code_version="bars-held-test-v1",
        service_id="svc-bars-held-unit",
        timeframe="5m",
        strategy=strategy,
        snap=snap,
    )
    return svc, engine


def _warmup_bars_ending_at(last_end: datetime, count: int, av_override: datetime) -> list[BarEvent]:
    out: list[BarEvent] = []
    first_start = last_end - timedelta(minutes=5 * count)
    for i in range(count):
        st = first_start + timedelta(minutes=5 * i)
        px = Decimal("100") + Decimal((i % 9) - 4) * Decimal("0.15")
        out.append(_bar(st, str(px), seq=i + 1, av=av_override))
    return out


def test_bars_held_counts_bar_end_ts_not_restart_available_ts() -> None:
    async def scenario() -> None:
        opened_at = datetime(2026, 12, 30, 14, 6, 13, tzinfo=UTC)
        restart_ts = BASE + timedelta(hours=7, minutes=1, seconds=30)  # 15:01:30 UTC restart
        strat = _RecordingStrategy()
        svc, eng = _make_service(strat, opened_at=opened_at, qty_lots=10, start_time=restart_ts)
        try:
            # Mirror trio_contour startup order: seed -> start -> seed with fresh received_at available_ts.
            seeds = _warmup_bars_ending_at(
                restart_ts - timedelta(seconds=90), 120, av_override=restart_ts
            )
            svc.seed_bars({UID: seeds})
            await svc.start()
            svc.seed_bars({UID: seeds})

            # Bar 15:00-15:05 closes at 15:05:00, ingested at 15:05:07.
            b1_start = datetime(2026, 12, 30, 15, 0, 0, tzinfo=UTC)
            await svc.ingest(_bar(b1_start, "101", seq=1))
            assert await svc.process_one() is True

            # Bars with end_ts > 14:06:13 in seeds end 14:10..15:00 (11 bars) + new bar end 15:05 = 12.
            # Old buggy code counted all 120 seed bars with available_ts == restart_ts plus new bar (~121).
            assert len(strat.positions) == 1
            pos1 = strat.positions[0]
            assert pos1.qty_lots == 10
            assert pos1.opened_at == opened_at
            assert pos1.bars_held == 12, pos1.bars_held

            # Next closed bar 15:05-15:10 -> +1 bar, never a jump by 120.
            await svc.ingest(_bar(datetime(2026, 12, 30, 15, 5, 0, tzinfo=UTC), "101.2", seq=2))
            assert await svc.process_one() is True
            assert strat.positions[-1].bars_held == 13
        finally:
            eng.dispose()

    asyncio.run(scenario())


def test_bars_held_unknown_episode_start_does_not_jump_to_history_size() -> None:
    async def scenario() -> None:
        restart_ts = datetime(2026, 12, 30, 15, 1, 30, tzinfo=UTC)
        strat = _RecordingStrategy()
        svc, eng = _make_service(strat, opened_at=None, qty_lots=-5, start_time=restart_ts)
        try:
            seeds = _warmup_bars_ending_at(restart_ts, 120, av_override=restart_ts)
            svc.seed_bars({UID: seeds})
            await svc.start()
            svc.seed_bars({UID: seeds})

            b1_start = datetime(2026, 12, 30, 15, 5, 0, tzinfo=UTC)
            await svc.ingest(_bar(b1_start, "100", seq=1))
            await svc.process_one()
            assert strat.positions[0].opened_at == restart_ts
            assert strat.positions[0].bars_held == 1

            await svc.ingest(_bar(datetime(2026, 12, 30, 15, 10, 0, tzinfo=UTC), "99", seq=2))
            await svc.process_one()
            assert strat.positions[1].bars_held == 2
        finally:
            eng.dispose()

    asyncio.run(scenario())


def test_real_trio_strategies_no_false_time_stop_right_after_restart() -> None:
    async def scenario() -> None:
        for inner, qty in (
            (DonchianRvolBreakoutStrategy(), 50),
            (BollingerRsiReversionStrategy(), -40),
        ):
            # Position opened only 15 minutes before restart (3 bars ago) — far below S2=36 and S3=16.
            restart_ts = datetime(2026, 12, 30, 15, 30, 40, tzinfo=UTC)
            opened_at = restart_ts - timedelta(minutes=15)
            strat = _RecordingStrategy(inner)
            svc, eng = _make_service(
                strat, opened_at=opened_at, qty_lots=qty, start_time=restart_ts
            )
            try:
                seeds = _warmup_bars_ending_at(
                    datetime(2026, 12, 30, 15, 30, 0, tzinfo=UTC), 120, av_override=restart_ts
                )
                svc.seed_bars({UID: seeds})
                await svc.start()
                svc.seed_bars({UID: seeds})

                b1_start = datetime(2026, 12, 30, 15, 30, 0, tzinfo=UTC)
                await svc.ingest(_bar(b1_start, "100.5", seq=1))
                assert await svc.process_one() is True

                # Bars closing after opened_at (15:15:40): ends 15:20, 15:25, 15:30 (seeds) + 15:35 (new bar) = 4.
                assert strat.positions[0].bars_held == 4, strat.positions[0].bars_held
                for sig in strat.signals:
                    assert "удержания" not in sig.invalidation_note, sig.invalidation_note
            finally:
                eng.dispose()

    asyncio.run(scenario())
