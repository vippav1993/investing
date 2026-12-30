"""Continuous Strategy Engine service with bounded queue, transactional outbox and DB cursor.

Boundary and safety:
- Produces `signals` and `risk_decisions` (pre-trade RiskKernel) and publishes them to
  `outbox_events` in ONE atomic PostgreSQL transaction together with ingested `bars` and the
  `strategy_ingest_checkpoint` audit row (synchronous_commit=on). Crash before commit rolls back
  everything including cursor and in-memory state; restart resumes strictly after committed
  `last_ingest_seq` with PIT bar history restored from `bars`.
- Does NOT create `order_intents` or call brokers: order submission belongs to EMS only after the
  separate L2 approval path. L1 produces non-execution decisions (`L1_SIGNALS_ONLY`).
- Bounded `asyncio.Queue`: refuses `max_queue_size <= 0`; `ingest()` waits up to
  `queue_put_timeout_seconds` and then raises `StrategyServiceError('STRATEGY_QUEUE_BACKPRESSURE_TIMEOUT')`
  — never silently drops events and never grows memory unboundedly.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import yaml
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.determinism import canonical_model_hash, deterministic_uuid
from moex_agent.core.enums import AutonomyLevel, KillSwitchMode
from moex_agent.core.messages import BarEvent, QuoteEvent, RiskDecision
from moex_agent.core.signal import Signal
from moex_agent.core.time import MSK, ClockPort, VirtualClock, ensure_utc
from moex_agent.oms.wal import WAL_SYNCHRONOUS_COMMIT_SQL
from moex_agent.risk.kernel import (
    InstrumentRiskSpec,
    PortfolioRiskState,
    PreTradeContext,
    RiskKernel,
)
from moex_agent.risk.kill_switch import KillSwitchSnapshot
from moex_agent.risk.limits import RiskLimits, compute_limits_sha256
from moex_agent.runtime.outbox import insert_outbox_event_sql
from moex_agent.runtime.telemetry import RuntimeHealthSnapshot, latency_percentiles_ms
from moex_agent.strategies.baseline import BaselineStrategy, PositionContext
from moex_agent.strategies.protocol import BarStrategy

CHECKPOINT_EVENT_TYPE = "strategy_ingest_checkpoint"
DECISION_OUTBOX_TOPIC = "risk.decision"


class StrategyServiceError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


BeforeCommitHook = Callable[[Connection, int], None]


class _PortfolioSnapshotData:
    def __init__(
        self,
        *,
        positions_lots: dict[str, int],
        cash_total: Decimal,
        settled_cash: Decimal,
        reserved: Decimal,
        open_incidents: int,
        kill_switch: KillSwitchSnapshot,
        episode_starts: dict[str, datetime | None],
    ) -> None:
        self.positions_lots = positions_lots
        self.cash_total = cash_total
        self.settled_cash = settled_cash
        self.reserved = reserved
        self.open_incidents = open_incidents
        self.kill_switch = kill_switch
        self.episode_starts = episode_starts


class StrategyEngineService:
    def __init__(
        self,
        engine: Engine,
        *,
        account_id: str,
        instruments: Mapping[str, InstrumentRiskSpec],
        limits: RiskLimits,
        start_time: datetime,
        initial_nav_rub: Decimal,
        code_version: str,
        service_id: str = "strategy-engine",
        autonomy: AutonomyLevel = AutonomyLevel.L2,
        timeframe: str = "1d",
        max_queue_size: int = 256,
        queue_put_timeout_seconds: float = 0.5,
        max_bars_history: int = 600,
        strategy: BarStrategy | None = None,
        before_commit_hook: BeforeCommitHook | None = None,
        clock: ClockPort | None = None,
    ) -> None:
        if max_queue_size <= 0:
            raise StrategyServiceError("STRATEGY_QUEUE_MUST_BE_BOUNDED")
        if not instruments:
            raise StrategyServiceError("STRATEGY_INSTRUMENTS_EMPTY")
        if len(code_version) < 7:
            raise StrategyServiceError("CODE_VERSION_INVALID", "code_version min length is 7")
        if not account_id.strip() or not service_id.strip():
            raise StrategyServiceError("SERVICE_ID_INVALID")
        if initial_nav_rub <= 0:
            raise StrategyServiceError("INITIAL_NAV_INVALID")
        if max_bars_history < 50:
            raise StrategyServiceError(
                "BARS_HISTORY_TOO_SMALL", "need at least 50 bars for baseline"
            )
        self.engine = engine
        self.account_id = account_id
        self.instruments = dict(instruments)
        self.limits = limits
        self.limits_sha256 = compute_limits_sha256(limits)
        self.limits_yaml_text = yaml.safe_dump(
            limits.model_dump(mode="json"), sort_keys=False, allow_unicode=True
        )
        self.start_time = ensure_utc(start_time)
        self.initial_nav_rub = initial_nav_rub
        self.code_version = code_version
        self.service_id = service_id
        self.autonomy = autonomy
        self.timeframe = timeframe
        self.max_queue_size = max_queue_size
        self.queue_put_timeout_seconds = queue_put_timeout_seconds
        self.max_bars_history = max_bars_history
        self.strategy = strategy if strategy is not None else BaselineStrategy()
        self._wall_clock = clock
        self.kernel = RiskKernel(limits)
        self.before_commit_hook = before_commit_hook

        self.queue: asyncio.Queue[BarEvent | QuoteEvent] = asyncio.Queue(maxsize=max_queue_size)
        self.clock = VirtualClock(self.start_time, initial_mono_ns=1_000_000_000)
        self.processed_bars = 0
        self.processed_quotes = 0
        self.signals_emitted = 0
        self.decisions_approved = 0
        self.decisions_rejected = 0
        self.duplicates_skipped = 0
        self.last_ingest_seq = 0
        self.latency_samples_ms: list[float] = []

        self._bars: dict[str, list[BarEvent]] = {uid: [] for uid in self.instruments}
        self._quotes: dict[str, QuoteEvent] = {}
        self._marks: dict[str, Decimal] = {}
        self._high_watermark_unit = Decimal("1")
        self._day_start_unit = Decimal("1")
        self._day: date = self.start_time.astimezone(MSK).date()
        self._last_signals: dict[str, datetime] = {}
        self._started = False
        self._process_lock = asyncio.Lock()

    async def start(self) -> None:
        if not self._started:
            await asyncio.to_thread(self._restore_sync)
            self._started = True

    def update_quote_cache(self, quote: QuoteEvent) -> None:
        self._quotes[quote.instrument_uid] = quote
        mark = quote.bid_price or quote.last_price or quote.ask_price
        if mark is not None:
            self._marks[quote.instrument_uid] = mark

    def seed_bars(self, bars_by_uid: Mapping[str, Sequence[BarEvent]]) -> None:
        for uid, bars in bars_by_uid.items():
            if uid not in self.instruments:
                continue
            merged: dict[datetime, BarEvent] = {b.start_ts: b for b in self._bars.get(uid, [])}
            for b in bars:
                if b.instrument_uid == uid:
                    merged[b.start_ts] = b
            new_bars = [merged[k] for k in sorted(merged)][-self.max_bars_history :]
            self._bars[uid] = new_bars
            if new_bars:
                self._marks[uid] = new_bars[-1].close

    async def ingest(self, event: BarEvent | QuoteEvent) -> None:
        if event.ingest_seq is None:
            raise StrategyServiceError("INGEST_SEQ_MISSING")
        try:
            await asyncio.wait_for(self.queue.put(event), timeout=self.queue_put_timeout_seconds)
        except TimeoutError as exc:
            raise StrategyServiceError(
                "STRATEGY_QUEUE_BACKPRESSURE_TIMEOUT",
                f"queue of size {self.max_queue_size} stayed full for {self.queue_put_timeout_seconds}s",
            ) from exc

    async def process_one(self) -> bool:
        if not self._started:
            await self.start()
        async with self._process_lock:
            try:
                event = await asyncio.wait_for(self.queue.get(), timeout=0.05)
            except TimeoutError:
                return False
            try:
                await self._process_event(event)
            finally:
                self.queue.task_done()
            return True

    async def process_up_to(self, max_events: int) -> int:
        processed = 0
        for _ in range(max_events):
            if not await self.process_one():
                break
            processed += 1
        return processed

    async def run(self, stop_event: asyncio.Event) -> None:
        await self.start()
        while not stop_event.is_set():
            await self.process_one()

    def build_health_snapshot(self) -> RuntimeHealthSnapshot:
        p50, p95, p99 = latency_percentiles_ms(self.latency_samples_ms)
        last_quote = next(reversed(self._quotes.values()), None) if self._quotes else None
        if last_quote is not None:
            ref_mono = (
                self._wall_clock.monotonic_ns()
                if self._wall_clock is not None
                else self.clock.monotonic_ns()
            )
            quote_age_ms = Decimal(max(0, ref_mono - last_quote.mono_ns) // 1_000_000)
            orderbook_ok = bool(last_quote.orderbook_consistent)
        else:
            quote_age_ms = Decimal("0")
            orderbook_ok = False

        snap = self._read_db_flags_sync()
        rc_state: Any = "READY"
        if self.autonomy == AutonomyLevel.L1:
            rc_state = "READY"
        if not snap["reconcile_clean"]:
            rc_state = "SAFE_WAIT"
        if snap["kill_switch"].mode != KillSwitchMode.NORMAL:
            rc_state = "HALT_NEW"
        return RuntimeHealthSnapshot(
            orderbook_consistent=orderbook_ok,
            monotonic_quote_age_ms=quote_age_ms,
            recovery_coordinator_state=rc_state,
            order_path_latency_ms_p50=p50,
            order_path_latency_ms_p95=p95,
            order_path_latency_ms_p99=p99,
            sample_count=self.processed_bars + self.processed_quotes,
            source_service=self.service_id[:64],
        )

    async def _process_event(self, event: BarEvent | QuoteEvent) -> None:
        seq = event.ingest_seq
        if seq is None:
            raise StrategyServiceError("INGEST_SEQ_MISSING")
        if seq <= self.last_ingest_seq:
            self.duplicates_skipped += 1
            return

        t0 = time.perf_counter_ns()
        desired_ts = event.available_ts if isinstance(event, BarEvent) else event.recv_ts
        if self._wall_clock is not None:
            now = self._wall_clock.now()
        else:
            self._advance_clock(desired_ts, event.mono_ns)
            now = self.clock.now()

        if isinstance(event, BarEvent):
            uid = event.instrument_uid
            if uid not in self.instruments:
                await asyncio.to_thread(
                    self._commit_checkpoint_only_sync, seq, event.available_ts, None, None
                )
                self.last_ingest_seq = seq
                return
            merged: dict[datetime, BarEvent] = {
                b.start_ts: b for b in self._bars[uid] if b.start_ts != event.start_ts
            }
            merged[event.start_ts] = event
            new_bars = [merged[k] for k in sorted(merged)][-self.max_bars_history :]
            snap = await asyncio.to_thread(self._read_portfolio_snapshot_sync)
            pos_lots = snap.positions_lots.get(uid, 0)
            opened_at_raw = snap.episode_starts.get(uid) if pos_lots != 0 else None
            opened_at = opened_at_raw.astimezone(UTC) if opened_at_raw is not None else None
            if pos_lots != 0 and opened_at is None:
                opened_at = self.start_time
            bars_held = (
                sum(1 for b in new_bars if opened_at is not None and b.end_ts > opened_at)
                if pos_lots != 0 and opened_at is not None
                else 0
            )
            marks = dict(self._marks)
            marks[uid] = event.close
            nav_est = self._estimate_nav(snap.cash_total, marks, snap.positions_lots)
            reconcile_clean = snap.open_incidents == 0

            signal = self.strategy.evaluate(
                instrument_uid=uid,
                ticker=event.ticker,
                class_code=event.class_code,
                bars=new_bars,
                adjustments=[],
                position=PositionContext(
                    qty_lots=pos_lots,
                    opened_at=opened_at,
                    stop_price=None,
                    bars_held=bars_held if pos_lots != 0 else 0,
                ),
                now=now,
                risk_budget_rub=max(Decimal("1"), nav_est) * self.limits.risk_per_trade_max,
                code_version=self.code_version,
                evidence_refs=[f"bar:{event.ingest_seq}"],
            )
            decision: RiskDecision | None = None
            if signal is not None:
                ctx = self._build_pretrade_context(
                    signal=signal,
                    now=now,
                    snap=snap,
                    marks=marks,
                    nav_est=nav_est,
                    reconcile_clean=reconcile_clean,
                )
                decision = self.kernel.check_pre_trade(signal, ctx)

            await asyncio.to_thread(self._commit_bar_tx, event, seq, signal, decision)
            self._bars[uid] = new_bars
            self._marks[uid] = event.close
            if signal is not None:
                self._last_signals[f"{signal.strategy_id}:{uid}"] = now
            self._record_nav_state(nav_est)
            self.last_ingest_seq = seq
            self.processed_bars += 1
            if signal is not None and decision is not None:
                self.signals_emitted += 1
                if decision.approved:
                    self.decisions_approved += 1
                else:
                    self.decisions_rejected += 1
        else:
            await asyncio.to_thread(
                self._commit_checkpoint_only_sync, seq, event.recv_ts, None, None
            )
            self.last_ingest_seq = seq
            self._quotes[event.instrument_uid] = event
            mark = event.bid_price or event.last_price or event.ask_price
            if mark is not None:
                self._marks[event.instrument_uid] = mark
            self.processed_quotes += 1

        self.latency_samples_ms.append((time.perf_counter_ns() - t0) / 1_000_000.0)
        if len(self.latency_samples_ms) > 2000:
            del self.latency_samples_ms[:1000]

    def _estimate_nav(
        self, cash_total: Decimal, marks: Mapping[str, Decimal], positions: Mapping[str, int]
    ) -> Decimal:
        gross = Decimal("0")
        for uid, qty in positions.items():
            if qty != 0 and uid in marks and uid in self.instruments:
                gross += Decimal(qty * self.instruments[uid].lot_size) * marks[uid]
        return cash_total + gross

    def _record_nav_state(self, nav_est: Decimal) -> None:
        unit = max(Decimal("0.0001"), nav_est / self.initial_nav_rub)
        self._high_watermark_unit = max(self._high_watermark_unit, unit)
        local_day = (
            (self._wall_clock.now() if self._wall_clock is not None else self.clock.now())
            .astimezone(MSK)
            .date()
        )
        if local_day != self._day:
            self._day = local_day
            self._day_start_unit = unit

    def _build_pretrade_context(
        self,
        *,
        signal: Signal,
        now: datetime,
        snap: _PortfolioSnapshotData,
        marks: Mapping[str, Decimal],
        nav_est: Decimal,
        reconcile_clean: bool,
    ) -> PreTradeContext:
        ticker_exp: dict[str, Decimal] = {}
        sector_exp: dict[str, Decimal] = {}
        gross = Decimal("0")
        positions_lots = {k: v for k, v in snap.positions_lots.items() if v != 0}
        for uid, qty in positions_lots.items():
            if uid in self.instruments and uid in marks:
                notional = abs(Decimal(qty * self.instruments[uid].lot_size)) * marks[uid]
                ticker_exp[uid] = ticker_exp.get(uid, Decimal("0")) + notional
                sec = self.instruments[uid].sector
                sector_exp[sec] = sector_exp.get(sec, Decimal("0")) + notional
                gross += notional
        nav_pos = max(Decimal("1"), nav_est)
        unit = max(Decimal("0.0001"), nav_pos / self.initial_nav_rub)
        pf = PortfolioRiskState(
            nav_rub=nav_pos,
            unit_nav=unit,
            high_watermark_unit_nav=max(self._high_watermark_unit, unit),
            day_start_unit_nav=max(Decimal("0.0001"), self._day_start_unit),
            settled_cash_rub=max(Decimal("0"), snap.settled_cash),
            active_reservation_rub=max(Decimal("0"), snap.reserved),
            gross_exposure_rub=gross,
            ticker_exposure_rub=ticker_exp,
            sector_exposure_rub=sector_exp,
            positions_lots=positions_lots,
            pending_close_lots={},
            last_signal_at=self._last_signals,
            kill_switch=snap.kill_switch,
            reconcile_clean=reconcile_clean,
        )
        uid = signal.instrument_uid
        return PreTradeContext(
            portfolio=pf,
            instrument=self.instruments[uid],
            quote=self._quotes.get(uid),
            now=now,
            monotonic_ns=(
                self._wall_clock.monotonic_ns()
                if self._wall_clock is not None
                else self.clock.monotonic_ns()
            ),
            session_volume_lots_available=Decimal("1000000"),
            autonomy=self.autonomy,
        )

    def _advance_clock(self, desired: datetime, mono_ns: int) -> None:
        desired_utc = ensure_utc(desired)
        now = self.clock.now()
        if desired_utc > now:
            self.clock.advance(desired_utc - now)
        if mono_ns > self.clock.monotonic_ns():
            delta_ns = mono_ns - self.clock.monotonic_ns()
            self.clock.advance_monotonic(timedelta(microseconds=delta_ns // 1000))

    def _read_db_flags_sync(self) -> dict[str, Any]:
        with self.engine.connect() as conn:
            ks_row = (
                conn.execute(text("SELECT * FROM kill_switch_state WHERE id = 1")).mappings().one()
            )
            open_inc = int(
                conn.execute(
                    text(
                        "SELECT count(*)::bigint FROM reconcile_incidents"
                        " WHERE account_id = :acc AND status <> 'RESOLVED'"
                    ),
                    {"acc": self.account_id},
                ).scalar_one()
            )
        return {
            "kill_switch": _ks_snapshot_from_row(dict(ks_row)),
            "reconcile_clean": open_inc == 0,
        }

    def _read_portfolio_snapshot_sync(self) -> _PortfolioSnapshotData:
        with self.engine.connect() as conn:
            return self._read_portfolio_snapshot_conn(conn)

    def _read_portfolio_snapshot_conn(self, conn: Connection) -> _PortfolioSnapshotData:
        pos_rows = conn.execute(
            text(
                "SELECT instrument_uid, COALESCE(SUM(qty_lots_delta), 0)::bigint"
                " FROM position_ledger WHERE account_id = :acc GROUP BY instrument_uid"
            ),
            {"acc": self.account_id},
        ).fetchall()
        positions = {str(r[0]): int(r[1]) for r in pos_rows if int(r[1]) != 0}
        cash_total = Decimal(
            str(
                conn.execute(
                    text(
                        "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger WHERE account_id = :acc"
                    ),
                    {"acc": self.account_id},
                ).scalar_one()
            )
        )
        settled_cash = Decimal(
            str(
                conn.execute(
                    text(
                        "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger"
                        " WHERE account_id = :acc AND settlement_date <= :cut"
                    ),
                    {"acc": self.account_id, "cut": self.clock.now().astimezone(MSK).date()},
                ).scalar_one()
            )
        )
        reserved = Decimal(
            str(
                conn.execute(
                    text(
                        "SELECT COALESCE(SUM(cr.amount_rub), 0) FROM cash_reservations cr"
                        " JOIN orders o ON o.order_uuid = cr.order_uuid"
                        " WHERE cr.account_id = :acc AND cr.status = 'ACTIVE'"
                        " AND o.status NOT IN ('FILLED', 'CANCELED', 'REJECTED', 'EXPIRED')"
                    ),
                    {"acc": self.account_id},
                ).scalar_one()
            )
        )
        open_inc = int(
            conn.execute(
                text(
                    "SELECT count(*)::bigint FROM reconcile_incidents"
                    " WHERE account_id = :acc AND status <> 'RESOLVED'"
                ),
                {"acc": self.account_id},
            ).scalar_one()
        )
        ks_row = conn.execute(text("SELECT * FROM kill_switch_state WHERE id = 1")).mappings().one()
        pl_rows = conn.execute(
            text(
                "SELECT instrument_uid, trade_ts, qty_lots_delta FROM position_ledger"
                " WHERE account_id = :acc AND entry_type = 'TRADE' ORDER BY trade_ts ASC"
            ),
            {"acc": self.account_id},
        ).fetchall()
        episode_starts = _episode_starts_from_deltas(pl_rows)
        return _PortfolioSnapshotData(
            positions_lots=positions,
            cash_total=cash_total,
            settled_cash=settled_cash,
            reserved=reserved,
            open_incidents=open_inc,
            kill_switch=_ks_snapshot_from_row(dict(ks_row)),
            episode_starts=episode_starts,
        )

    def _restore_sync(self) -> None:
        with self.engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT payload FROM audit_log"
                    " WHERE event_type = :et AND actor = :actor"
                    " ORDER BY audit_seq DESC LIMIT 1"
                ),
                {"et": CHECKPOINT_EVENT_TYPE, "actor": self.service_id},
            ).first()
            last_seq = 0
            last_ts: datetime | None = None
            if (
                row is not None
                and isinstance(row[0], dict)
                and row[0].get("service_id") == self.service_id
            ):
                last_seq = int(row[0].get("last_ingest_seq", 0))
                raw_ts = row[0].get("last_event_ts")
                if isinstance(raw_ts, str):
                    last_ts = ensure_utc(datetime.fromisoformat(raw_ts))
            dec_count = int(
                conn.execute(text("SELECT count(*)::bigint FROM risk_decisions")).scalar_one()
            )
            self.kernel._decision_sequence = max(self.kernel._decision_sequence, dec_count)
            self.last_ingest_seq = last_seq

            for uid in self.instruments:
                cutoff = last_ts if last_ts is not None else self.clock.now()
                bars_list = self._load_bars_for_uid(conn, uid, cutoff)
                self._bars[uid] = bars_list
                if bars_list:
                    self._marks[uid] = bars_list[-1].close

        if last_ts is not None and last_ts > self.clock.now():
            self._advance_clock(last_ts, self.clock.monotonic_ns())

    def _load_bars_for_uid(self, conn: Connection, uid: str, cutoff: datetime) -> list[BarEvent]:
        rows = (
            conn.execute(
                text(
                    "SELECT b.instrument_uid, i.ticker, i.class_code, b.timeframe, b.start_ts, b.end_ts,"
                    " b.open, b.high, b.low, b.close, b.volume_lots, b.is_stale, b.available_ts, b.source"
                    " FROM bars b JOIN instruments i ON i.instrument_uid = b.instrument_uid"
                    " WHERE b.instrument_uid = :uid AND b.timeframe = :tf AND b.available_ts <= :cutoff"
                    " AND b.is_stale = FALSE"
                    " ORDER BY b.start_ts DESC LIMIT :lim"
                ),
                {"uid": uid, "tf": self.timeframe, "cutoff": cutoff, "lim": self.max_bars_history},
            )
            .mappings()
            .all()
        )
        seen_starts: set[datetime] = set()
        unique_rows: list[Any] = []
        for m in reversed(list(rows)):
            if m["start_ts"] in seen_starts:
                continue
            seen_starts.add(m["start_ts"])
            unique_rows.append(m)
        unique_rows.sort(key=lambda m: m["start_ts"])
        out: list[BarEvent] = []
        for idx, m in enumerate(unique_rows):
            av = ensure_utc(m["available_ts"].astimezone(UTC))
            out.append(
                BarEvent(
                    instrument_uid=str(m["instrument_uid"]),
                    ticker=str(m["ticker"]),
                    class_code=str(m["class_code"]),
                    timeframe=str(m["timeframe"]),
                    start_ts=ensure_utc(m["start_ts"].astimezone(UTC)),
                    end_ts=ensure_utc(m["end_ts"].astimezone(UTC)),
                    open=Decimal(str(m["open"])),
                    high=Decimal(str(m["high"])),
                    low=Decimal(str(m["low"])),
                    close=Decimal(str(m["close"])),
                    volume_lots=int(m["volume_lots"]),
                    is_stale=False,
                    available_ts=av,
                    trace_id=deterministic_uuid("ledger", f"restore-bar:{uid}:{idx}").hex,
                    recv_ts=av,
                    mono_ns=0,
                    stream_id=str(m["source"])[:120] or "db-bars",
                    ingest_seq=max(1, self.last_ingest_seq),
                )
            )
        return out

    def _commit_checkpoint_only_sync(
        self, seq: int, event_ts: datetime, signal_id: UUID | None, decision_id: UUID | None
    ) -> None:
        with self.engine.begin() as conn:
            conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
            self._append_checkpoint(conn, seq, event_ts, signal_id, decision_id)

    def _append_checkpoint(
        self,
        conn: Connection,
        seq: int,
        event_ts: datetime,
        signal_id: UUID | None,
        decision_id: UUID | None,
    ) -> None:
        append_audit_sqlalchemy(
            conn,
            event_type=CHECKPOINT_EVENT_TYPE,
            actor=self.service_id,
            trace_id=deterministic_uuid("ledger", f"ckpt:{self.service_id}:{seq}").hex,
            payload={
                "service_id": self.service_id,
                "account_id": self.account_id,
                "last_ingest_seq": seq,
                "last_event_ts": event_ts.astimezone(UTC).isoformat(),
                "signal_id": str(signal_id) if signal_id is not None else None,
                "decision_id": str(decision_id) if decision_id is not None else None,
            },
            occurred_at=event_ts.astimezone(UTC),
        )

    def _commit_bar_tx(
        self,
        bar: BarEvent,
        seq: int,
        signal: Signal | None,
        decision: RiskDecision | None,
    ) -> None:
        with self.engine.begin() as conn:
            conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
            spec = self.instruments[bar.instrument_uid]
            conn.execute(
                text(
                    "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector)"
                    " VALUES (:uid, :t, :cc, :at, :sec) ON CONFLICT DO NOTHING"
                ),
                {
                    "uid": bar.instrument_uid,
                    "t": bar.ticker,
                    "cc": bar.class_code,
                    "at": spec.asset_type.value,
                    "sec": spec.sector,
                },
            )
            conn.execute(
                text(
                    "INSERT INTO bars ("
                    " instrument_uid, timeframe, start_ts, end_ts, open, high, low, close,"
                    " volume_lots, is_stale, source, trade_session_date, available_ts"
                    ") VALUES ("
                    " :uid, :tf, :st, :et, :o, :h, :l, :c, :vol, :stale, :src, :tsd, :av"
                    ") ON CONFLICT DO NOTHING"
                ),
                {
                    "uid": bar.instrument_uid,
                    "tf": bar.timeframe,
                    "st": bar.start_ts,
                    "et": bar.end_ts,
                    "o": bar.open,
                    "h": bar.high,
                    "l": bar.low,
                    "c": bar.close,
                    "vol": bar.volume_lots,
                    "stale": bar.is_stale,
                    "src": bar.stream_id,
                    "tsd": bar.start_ts.astimezone(MSK).date(),
                    "av": bar.available_ts,
                },
            )
            if signal is not None and decision is not None:
                self._insert_signal_decision_outbox_tx(conn, signal, decision, seq)
            self._append_checkpoint(
                conn,
                seq,
                bar.available_ts,
                signal.signal_id if signal is not None else None,
                decision.decision_id if decision is not None else None,
            )
            if self.before_commit_hook is not None:
                self.before_commit_hook(conn, seq)

    def _insert_signal_decision_outbox_tx(
        self, conn: Connection, signal: Signal, decision: RiskDecision, seq: int
    ) -> None:
        if decision.signal_id != signal.signal_id:
            raise StrategyServiceError("DECISION_SIGNAL_MISMATCH")
        if decision.limits_sha256 != self.limits_sha256:
            raise StrategyServiceError("LIMITS_HASH_MISMATCH")
        spec = self.instruments[signal.instrument_uid]
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector)"
                " VALUES (:uid, :t, :cc, :at, :sec) ON CONFLICT DO NOTHING"
            ),
            {
                "uid": signal.instrument_uid,
                "t": signal.ticker,
                "cc": signal.class_code,
                "at": spec.asset_type.value,
                "sec": spec.sector,
            },
        )
        conn.execute(
            text(
                "INSERT INTO risk_limits_versions ("
                " id, kind, version, sha256, limits_json, yaml_text, approved_by, is_active"
                ") VALUES ("
                " :id, 'RISK_LIMITS', :version, :sha, CAST(:lj AS jsonb), :yt, 'system:phase1-strategy-service', FALSE"
                ") ON CONFLICT (sha256) DO NOTHING"
            ),
            {
                "id": deterministic_uuid("experiment", f"risk-limits:{self.limits_sha256}"),
                "version": self.limits.version,
                "sha": self.limits_sha256,
                "lj": json.dumps(
                    self.limits.model_dump(mode="json"), ensure_ascii=False, sort_keys=True
                ),
                "yt": self.limits_yaml_text,
            },
        )
        version_row = conn.execute(
            text("SELECT version FROM risk_limits_versions WHERE sha256 = :sha"),
            {"sha": self.limits_sha256},
        ).fetchone()
        if version_row is None or int(version_row[0]) != self.limits.version:
            raise StrategyServiceError("LIMITS_VERSION_CONFLICT")

        signal_hash = canonical_model_hash(signal)
        signal_payload = signal.model_dump(mode="json")
        conn.execute(
            text(
                "INSERT INTO signals ("
                " signal_id, strategy_id, code_version, source, instrument_uid, ticker, class_code,"
                " direction, horizon_seconds, generated_at, data_asof, valid_until, ref_price,"
                " max_entry_price, min_entry_price, risk_budget_rub, invalidation_price, invalidation_note,"
                " confidence, evidence_refs, schema_version, signal_hash, trace_id"
                ") VALUES ("
                " :signal_id, :strategy_id, :code_version, :source, :instrument_uid, :ticker, :class_code,"
                " :direction, :horizon_seconds, :generated_at, :data_asof, :valid_until, :ref_price,"
                " :max_entry_price, :min_entry_price, :risk_budget_rub, :invalidation_price, :invalidation_note,"
                " :confidence, CAST(:evidence_refs AS jsonb), :schema_version, :signal_hash, :trace_id"
                ") ON CONFLICT (signal_id) DO NOTHING"
            ),
            {
                "signal_id": signal.signal_id,
                "strategy_id": signal.strategy_id,
                "code_version": signal.code_version,
                "source": signal.source.value,
                "instrument_uid": signal.instrument_uid,
                "ticker": signal.ticker,
                "class_code": signal.class_code,
                "direction": signal.direction.value,
                "horizon_seconds": signal.horizon_seconds,
                "generated_at": signal.generated_at,
                "data_asof": signal.data_asof,
                "valid_until": signal.valid_until,
                "ref_price": signal.ref_price,
                "max_entry_price": signal.max_entry_price,
                "min_entry_price": signal.min_entry_price,
                "risk_budget_rub": signal.risk_budget_rub,
                "invalidation_price": signal.invalidation_price,
                "invalidation_note": signal.invalidation_note,
                "confidence": signal.confidence,
                "evidence_refs": json.dumps(signal_payload["evidence_refs"]),
                "schema_version": signal.schema_version,
                "signal_hash": signal_hash,
                "trace_id": deterministic_uuid("strategy", f"trace:{signal.signal_id}").hex,
            },
        )
        stored_sig = conn.execute(
            text("SELECT signal_hash FROM signals WHERE signal_id = :sid"),
            {"sid": signal.signal_id},
        ).fetchone()
        if stored_sig is None or str(stored_sig[0]) != signal_hash:
            raise StrategyServiceError("SIGNAL_IMMUTABLE_CONFLICT")

        dec_payload = decision.model_dump(mode="json")
        conn.execute(
            text(
                "INSERT INTO risk_decisions ("
                " decision_id, signal_id, approved, rule_codes, qty_lots, limit_price, position_effect,"
                " limits_sha256, state_hash, kill_switch, autonomy, decided_at, trace_id"
                ") VALUES ("
                " :decision_id, :signal_id, :approved, CAST(:rc AS jsonb), :qty_lots, :limit_price, :pe,"
                " :lhs, :sh, :ks, :aut, :da, :tid"
                ") ON CONFLICT (decision_id) DO NOTHING"
            ),
            {
                "decision_id": decision.decision_id,
                "signal_id": decision.signal_id,
                "approved": decision.approved,
                "rc": json.dumps(dec_payload["rule_codes"]),
                "qty_lots": decision.qty_lots,
                "limit_price": decision.limit_price,
                "pe": decision.position_effect.value,
                "lhs": decision.limits_sha256,
                "sh": decision.state_hash,
                "ks": decision.kill_switch.value,
                "aut": decision.autonomy.value,
                "da": decision.decided_at,
                "tid": decision.trace_id,
            },
        )
        stored_dec = conn.execute(
            text(
                "SELECT signal_id, approved, qty_lots, limit_price, limits_sha256, state_hash"
                " FROM risk_decisions WHERE decision_id = :did"
            ),
            {"did": decision.decision_id},
        ).fetchone()
        expected = (
            decision.signal_id,
            decision.approved,
            decision.qty_lots,
            decision.limit_price,
            decision.limits_sha256,
            decision.state_hash,
        )
        if stored_dec is None or tuple(stored_dec) != expected:
            raise StrategyServiceError("DECISION_IMMUTABLE_CONFLICT")

        insert_outbox_event_sql(
            conn,
            topic=DECISION_OUTBOX_TOPIC,
            message_key=str(signal.signal_id),
            payload={
                "signal": signal_payload,
                "decision": dec_payload,
                "ingest_seq": seq,
            },
            headers={"source": self.service_id[:32]},
            dedup_key=f"risk-decision:{decision.decision_id}",
        )


def _ks_snapshot_from_row(row: dict[str, Any]) -> KillSwitchSnapshot:
    return KillSwitchSnapshot.model_validate(
        {
            "mode": row["mode"],
            "trigger_class": row["trigger_class"],
            "trigger_code": row["trigger_code"],
            "triggered_at": row["triggered_at"],
            "cooldown_until": row["cooldown_until"],
            "last_reconcile_clean_at": row["last_reconcile_clean_at"],
            "acknowledged_by": row["acknowledged_by"],
            "state_version": row["state_version"],
        }
    )


def _episode_starts_from_deltas(rows: Sequence[Any]) -> dict[str, datetime | None]:
    by_uid: dict[str, list[tuple[datetime, int]]] = {}
    for r in rows:
        if len(r) == 3:
            uid = str(r[0])
            ts = ensure_utc(r[1].astimezone(UTC))
            delta = int(r[2])
        else:
            continue
        by_uid.setdefault(uid, []).append((ts, delta))
    out: dict[str, datetime | None] = {}
    for uid, items in by_uid.items():
        net = 0
        opened: datetime | None = None
        for ts, delta in sorted(items, key=lambda x: x[0]):
            prev = net
            net += delta
            if net == 0:
                opened = None
            elif prev == 0 or (prev > 0) != (net > 0):
                opened = ts
        out[uid] = opened if net != 0 else None
    return out
