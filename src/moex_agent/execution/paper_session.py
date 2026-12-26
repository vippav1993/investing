"""Event-driven paper session persisting through EMS, PostgreSQL WAL, L2 DB and ledger.

Domain sequence mirrors StrategyBacktestEngine (same BaselineStrategy, RiskKernel and
match_limit_order execution model), but every signal/decision/intent/order event/fill is
persisted via EmsController + PostgresWalStore + PostgresLedgerStore and outcomes are
appended by PostgresOutcomeStore. Simulated L2 nonces are allowed only when explicitly
enabled via allow_simulated_l2_approvals=True and are marked in audit_log.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.engine import Engine

from moex_agent.core.audit import canonical_sha256
from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import (
    AutonomyLevel,
    CashEntryType,
    OrderSide,
    PositionEffect,
)
from moex_agent.core.messages import (
    BarEvent,
    CashLedgerEntry,
    FillEvent,
    OrderIntent,
    QuoteEvent,
    RiskDecision,
)
from moex_agent.core.signal import Direction, Signal
from moex_agent.core.time import MSK, VirtualClock, ensure_utc
from moex_agent.execution.accounting import AccountLedger, ClosedTrade
from moex_agent.execution.approvals_db import EngineL2ApprovalConsumer
from moex_agent.execution.ems import EmsController
from moex_agent.execution.ledger_store import PostgresLedgerStore, deterministic_cash_entry_id
from moex_agent.execution.matching import MatchingInstrumentContext
from moex_agent.execution.paper_db import DbPaperExecutor, db_paper_order_uuid
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.risk.approvals import compute_order_approval_hash
from moex_agent.risk.kernel import (
    InstrumentRiskSpec,
    OrderIntentSubmission,
    PortfolioRiskState,
    PreTradeContext,
    RiskKernel,
    build_order_intent_submission,
    evaluate_nav_kill_switch,
)
from moex_agent.risk.kill_switch import KillSwitchSnapshot
from moex_agent.risk.limits import RiskLimits
from moex_agent.strategies.baseline import BaselineStrategy, PositionContext
from moex_agent.strategies.features import TotalReturnAdjustment

ApprovalConsumer = Callable[[UUID, int, int, str, datetime], Awaitable[bool]]
NonceProvider = Callable[[Signal, OrderIntent], UUID | None]


class PaperSessionError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class PaperSessionInstrument(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    risk: InstrumentRiskSpec
    matching: MatchingInstrumentContext
    ticker: str = Field(min_length=1)
    class_code: str = Field(min_length=1)
    session_volume_lots: Decimal = Field(gt=0)


@dataclass
class _RuntimeInstrument:
    bars: list[BarEvent]
    opened_at: datetime | None = None
    stop_price: Decimal | None = None
    bars_held: int = 0


class PaperSessionResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    account_id: str
    started_at: datetime
    finished_at: datetime
    autonomy: AutonomyLevel
    allow_simulated_l2_approvals: bool
    decisions: tuple[RiskDecision, ...]
    intents: tuple[OrderIntent, ...]
    fills: tuple[FillEvent, ...]
    closed_trades: tuple[ClosedTrade, ...]
    nav_points: tuple[tuple[date, Decimal], ...]
    veto_counts: dict[str, int]
    cash_drag_bps: Decimal = Field(ge=0)
    l2_awaiting_human_approvals: int = Field(ge=0)
    l2_rejected_by_consumer: int = Field(ge=0)
    expired_orders_count: int = Field(ge=0)
    outcome_computed_count: int = Field(ge=0)
    outcome_insufficient_bars_count: int = Field(ge=0)
    db_position_reconciles: bool
    db_cash_reconciles: bool
    db_cash_total_rub: Decimal
    mirror_cash_total_rub: Decimal

    def decisions_sha256(self) -> str:
        return canonical_sha256({"items": [d.model_dump(mode="json") for d in self.decisions]})

    def intents_sha256(self) -> str:
        return canonical_sha256({"items": [i.model_dump(mode="json") for i in self.intents]})


class PostgresPaperSession:
    """Single-run event-driven paper session over PostgreSQL repositories."""

    def __init__(
        self,
        *,
        engine: Engine,
        account_id: str,
        instruments: dict[str, PaperSessionInstrument],
        limits: RiskLimits,
        initial_cash_rub: Decimal,
        start_time: datetime,
        initial_settlement_date: date,
        settlement_date_for: Callable[[datetime], date],
        code_version: str,
        autonomy: AutonomyLevel = AutonomyLevel.L2,
        approval_consumer: ApprovalConsumer | None = None,
        allow_simulated_l2_approvals: bool = False,
        nonce_provider: NonceProvider | None = None,
        l2_identity: tuple[int, int] | None = None,
        strategy: BaselineStrategy | None = None,
        store_bars_to_db: bool = True,
        compute_outcomes: bool = True,
        outcome_timeframe: str | None = None,
    ) -> None:
        if not account_id.strip() or len(account_id) > 64:
            raise PaperSessionError("ACCOUNT_ID_INVALID", "account_id must be non-blank <=64 chars")
        if not instruments:
            raise PaperSessionError("INSTRUMENTS_EMPTY", "at least one instrument required")
        if initial_cash_rub <= 0:
            raise PaperSessionError("INITIAL_CASH_INVALID", "initial_cash_rub must be > 0")
        if len(code_version) < 7:
            raise PaperSessionError("CODE_VERSION_INVALID", "code_version min length is 7")
        if autonomy not in (AutonomyLevel.L1, AutonomyLevel.L2):
            raise PaperSessionError("AUTONOMY_FORBIDDEN", "paper session supports only L1 or L2")
        if allow_simulated_l2_approvals and autonomy != AutonomyLevel.L2:
            raise PaperSessionError(
                "SIMULATED_L2_ONLY_FOR_L2",
                "allow_simulated_l2_approvals is only valid for AutonomyLevel.L2",
            )
        self.engine = engine
        self.account_id = account_id
        self.instruments = instruments
        self.limits = limits
        self.initial_cash_rub = initial_cash_rub
        self.start_time = ensure_utc(start_time)
        self.initial_settlement_date = initial_settlement_date
        self.settlement_date_for = settlement_date_for
        self.code_version = code_version
        self.autonomy = autonomy
        self._approval_consumer = approval_consumer
        self.allow_simulated_l2_approvals = allow_simulated_l2_approvals
        self.nonce_provider = nonce_provider
        self.l2_identity = l2_identity or (1001, -2002)
        self.strategy = strategy if strategy is not None else BaselineStrategy()
        self.store_bars_to_db = store_bars_to_db
        self.compute_outcomes = compute_outcomes
        self.outcome_timeframe = outcome_timeframe
        self._ran = False

    async def run(
        self,
        events: Sequence[BarEvent | QuoteEvent],
        *,
        adjustments: dict[str, list[TotalReturnAdjustment]] | None = None,
    ) -> PaperSessionResult:
        if self._ran:
            raise PaperSessionError("SESSION_ALREADY_RUN", "create a new session instance per run")
        self._ran = True
        if not events:
            raise PaperSessionError("EVENTS_EMPTY", "at least one event required")
        seqs: list[int] = []
        for ev in events:
            if ev.ingest_seq is None:
                raise PaperSessionError("INGEST_SEQ_MISSING", "every event needs ingest_seq")
            seqs.append(ev.ingest_seq)
        for prev, cur in pairwise(seqs):
            if cur <= prev:
                raise PaperSessionError(
                    "INGEST_SEQ_NOT_MONOTONIC", "events must be ordered by ingest_seq"
                )

        first = events[0]
        first_time = first.available_ts if isinstance(first, BarEvent) else first.recv_ts
        self.clock = VirtualClock(ensure_utc(first_time), initial_mono_ns=first.mono_ns)
        self.kernel = RiskKernel(self.limits)
        self.kill_switch = KillSwitchSnapshot.initial_normal(self.start_time)
        self.ledger = AccountLedger(
            account_id=self.account_id,
            initial_cash_rub=self.initial_cash_rub,
            initial_settlement_date=self.initial_settlement_date,
            initial_effective_ts=self.start_time,
        )
        self.executor = DbPaperExecutor(clock=self.clock)
        self.wal = PostgresWalStore(self.engine, limits=self.limits, clock=self.clock)
        self.ledger_store = PostgresLedgerStore(self.engine)
        consumer: ApprovalConsumer | None
        if self.autonomy == AutonomyLevel.L2:
            consumer = self._approval_consumer or EngineL2ApprovalConsumer(self.engine)
            self._approval_consumer = consumer
        else:
            consumer = None
        self.ems = EmsController(
            executor=self.executor,
            wal_store=self.wal,
            approval_consumer=consumer,
            clock=self.clock,
            l2_identity=self.l2_identity,
        )

        self._runtime: dict[str, _RuntimeInstrument] = {
            uid: _RuntimeInstrument(bars=[]) for uid in self.instruments
        }
        self._pending: list[Signal] = []
        self._working_uuids: list[UUID] = []
        self._decisions: list[RiskDecision] = []
        self._intents: list[OrderIntent] = []
        self._fills: list[FillEvent] = []
        self._veto_counts: dict[str, int] = {}
        self._last_signals: dict[str, datetime] = {}
        self._high_watermark_unit = Decimal("1")
        self._day_start_unit = Decimal("1")
        self._day: date = self.start_time.astimezone(MSK).date()
        self._nav_by_day: dict[date, Decimal] = {}
        self._marks: dict[str, Decimal] = {}
        self._cash_drag_unused = Decimal("0")
        self._cash_drag_target = Decimal("0")
        self._reconcile_clean = True
        self._l2_awaiting = 0
        self._l2_rejected = 0
        self._expired_count = 0

        await self._assert_dedicated_empty_account()
        await self._prepare_database(first_time)

        adjustment_map = adjustments if adjustments is not None else {}
        for ev in events:
            if isinstance(ev, BarEvent):
                await self._on_bar(ev, adjustment_map)
            else:
                await self._on_quote(ev)
        await self._finalize_expired(at=self.clock.now())

        outcome_count = 0
        outcome_insufficient = 0
        if self.compute_outcomes:
            from moex_agent.analytics.outcomes import PostgresOutcomeStore

            tf = self.outcome_timeframe or next(
                (e.timeframe for e in events if isinstance(e, BarEvent)), "1d"
            )
            store = PostgresOutcomeStore(self.engine)
            out_res = await store.compute_due_outcomes(
                as_of=self.clock.now(), timeframe=tf, limit=2000
            )
            outcome_count = out_res.computed_count
            outcome_insufficient = out_res.insufficient_bars_count

        db_positions, db_cash = await asyncio.to_thread(self._read_db_ledger_totals)
        mirror_positions = {
            uid: self.ledger.position_lots(uid)
            for uid in self.instruments
            if self.ledger.position_lots(uid) != 0
        }
        db_pos_clean = {k: v for k, v in db_positions.items() if v != 0} == mirror_positions
        mirror_cash = sum((p.amount_rub for p in self.ledger.cash_postings), Decimal("0"))
        db_cash_clean = db_cash == mirror_cash
        if not db_pos_clean or not db_cash_clean:
            raise PaperSessionError(
                "LEDGER_DB_MISMATCH",
                f"positions_match={db_pos_clean} cash_match={db_cash_clean}",
            )

        return PaperSessionResult(
            account_id=self.account_id,
            started_at=self.start_time,
            finished_at=self.clock.now(),
            autonomy=self.autonomy,
            allow_simulated_l2_approvals=self.allow_simulated_l2_approvals,
            decisions=tuple(self._decisions),
            intents=tuple(self._intents),
            fills=tuple(self._fills),
            closed_trades=tuple(self.ledger.closed_trades),
            nav_points=tuple(sorted(self._nav_by_day.items())),
            veto_counts=dict(sorted(self._veto_counts.items())),
            cash_drag_bps=self._cash_drag_bps(),
            l2_awaiting_human_approvals=self._l2_awaiting,
            l2_rejected_by_consumer=self._l2_rejected,
            expired_orders_count=self._expired_count,
            outcome_computed_count=outcome_count,
            outcome_insufficient_bars_count=outcome_insufficient,
            db_position_reconciles=True,
            db_cash_reconciles=True,
            db_cash_total_rub=db_cash,
            mirror_cash_total_rub=mirror_cash,
        )

    async def _assert_dedicated_empty_account(self) -> None:
        def _counts() -> tuple[int, int]:
            with self.engine.connect() as conn:
                f_cnt = int(
                    conn.execute(
                        text("SELECT count(*) FROM fills WHERE account_id = :acc"),
                        {"acc": self.account_id},
                    ).scalar_one()
                )
                p_cnt = int(
                    conn.execute(
                        text("SELECT count(*) FROM position_ledger WHERE account_id = :acc"),
                        {"acc": self.account_id},
                    ).scalar_one()
                )
            return f_cnt, p_cnt

        f_cnt, p_cnt = await asyncio.to_thread(_counts)
        if f_cnt > 0 or p_cnt > 0:
            raise PaperSessionError(
                "ACCOUNT_NOT_EMPTY",
                "paper session requires a dedicated account_id without prior fills/positions",
            )

    async def _prepare_database(self, first_time: datetime) -> None:
        def _sync_meta() -> None:
            with self.engine.begin() as conn:
                conn.execute(text("SET LOCAL synchronous_commit = on"))
                for uid, spec in self.instruments.items():
                    conn.execute(
                        text(
                            "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector)"
                            " VALUES (:uid, :t, :cc, :at, :sec)"
                            " ON CONFLICT (instrument_uid) DO NOTHING"
                        ),
                        {
                            "uid": uid,
                            "t": spec.ticker,
                            "cc": spec.class_code,
                            "at": spec.risk.asset_type.value,
                            "sec": spec.risk.sector,
                        },
                    )
                    valid_from = min(self.start_time, first_time) - timedelta(days=1)
                    existing = conn.execute(
                        text(
                            "SELECT lot_size FROM instrument_params_history"
                            " WHERE instrument_uid = :uid AND valid_from <= :rf"
                            " AND (valid_to IS NULL OR valid_to > :rf)"
                            " ORDER BY valid_from DESC LIMIT 1"
                        ),
                        {"uid": uid, "rf": first_time},
                    ).first()
                    if existing is not None and int(existing[0]) != spec.risk.lot_size:
                        raise PaperSessionError(
                            "LOT_SIZE_CONFLICT",
                            f"instrument {uid} PIT lot_size differs from session spec",
                        )
                    total_rows = int(
                        conn.execute(
                            text(
                                "SELECT count(*) FROM instrument_params_history WHERE instrument_uid = :uid"
                            ),
                            {"uid": uid},
                        ).scalar_one()
                    )
                    if existing is None and total_rows > 0:
                        raise PaperSessionError(
                            "LOT_SIZE_WINDOW_GAP",
                            f"instrument {uid} params rows exist but none covers session start",
                        )
                    if existing is None and total_rows == 0:
                        conn.execute(
                            text(
                                "INSERT INTO instrument_params_history ("
                                "instrument_uid, valid_from, valid_to, lot_size, min_price_increment,"
                                " currency, short_allowed, source, available_ts"
                                ") VALUES (:uid, :vf, NULL, :lot, :tick, 'RUB', FALSE, 'paper-session', :av)"
                            ),
                            {
                                "uid": uid,
                                "vf": valid_from,
                                "lot": spec.risk.lot_size,
                                "tick": spec.risk.tick,
                                "av": valid_from,
                            },
                        )
                append_audit_sqlalchemy(
                    conn,
                    event_type="paper_session_started",
                    actor="paper-session",
                    trace_id=deterministic_uuid(
                        "paper", f"session-trace:{self.account_id}:{self.start_time.isoformat()}"
                    ).hex,
                    payload={
                        "account_id": self.account_id,
                        "autonomy": self.autonomy.value,
                        "allow_simulated_l2_approvals": self.allow_simulated_l2_approvals,
                        "code_version": self.code_version,
                        "provenance": (
                            "HISTORICAL_SIMULATED_L2_REPLAY"
                            if self.allow_simulated_l2_approvals
                            else "L2_OR_L1_NO_SIMULATED_APPROVAL"
                        ),
                    },
                    occurred_at=self.clock.now(),
                )

        await asyncio.to_thread(_sync_meta)
        entry = CashLedgerEntry(
            entry_id=deterministic_cash_entry_id(
                f"session-initial-deposit:{self.account_id}:{self.initial_cash_rub}:{self.start_time.isoformat()}"
            ),
            trace_id=deterministic_uuid("ledger", f"session-cash-trace:{self.account_id}").hex,
            account_id=self.account_id,
            entry_type=CashEntryType.CASH_DEPOSIT,
            amount_rub=self.initial_cash_rub,
            settlement_date=self.initial_settlement_date,
            effective_ts=self.start_time,
            note="paper session initial deposit",
        )
        await self.ledger_store.record_cash_entry(entry)

    async def _persist_bar(self, bar: BarEvent) -> None:
        if not self.store_bars_to_db:
            return

        def _ins() -> None:
            with self.engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO bars ("
                        "instrument_uid, timeframe, start_ts, end_ts, open, high, low, close,"
                        " volume_lots, is_stale, source, trade_session_date, available_ts"
                        ") VALUES (:uid, :tf, :st, :et, :o, :h, :l, :c, :vol, :stale, :src, :tsd, :av)"
                        " ON CONFLICT DO NOTHING"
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

        await asyncio.to_thread(_ins)

    async def _on_bar(
        self, bar: BarEvent, adjustments: dict[str, list[TotalReturnAdjustment]]
    ) -> None:
        self._advance_clock(bar.available_ts, bar.mono_ns)
        now = self.clock.now()
        if bar.instrument_uid not in self.instruments:
            return
        runtime = self._runtime[bar.instrument_uid]
        runtime.bars.append(bar)
        if self.ledger.position_lots(bar.instrument_uid) > 0:
            runtime.bars_held += 1
        self._marks[bar.instrument_uid] = bar.close
        self._record_nav(now)
        await self._persist_bar(bar)
        await self._refresh_db_reconcile_flag()

        position = self.ledger.position_lots(bar.instrument_uid)
        signal = self.strategy.evaluate(
            instrument_uid=bar.instrument_uid,
            ticker=bar.ticker,
            class_code=bar.class_code,
            bars=runtime.bars,
            adjustments=adjustments.get(bar.instrument_uid, []),
            position=PositionContext(
                qty_lots=max(0, position),
                opened_at=runtime.opened_at,
                stop_price=runtime.stop_price,
                bars_held=runtime.bars_held,
            ),
            now=now,
            risk_budget_rub=self._current_nav(now) * self.limits.risk_per_trade_max,
            code_version=self.code_version,
            evidence_refs=[f"bar:{bar.ingest_seq}"],
        )
        if signal is not None:
            self._pending.append(signal)

    async def _on_quote(self, quote: QuoteEvent) -> None:
        self._advance_clock(quote.recv_ts, quote.mono_ns)
        now = self.clock.now()
        if quote.instrument_uid not in self.instruments:
            return
        mark = quote.bid_price if quote.bid_price is not None else quote.last_price
        if mark is None:
            mark = quote.ask_price
        if mark is not None:
            self._marks[quote.instrument_uid] = mark
        await self._process_working_on_quote(quote, now)
        self._update_kill_switch(now)
        matching_pending = [s for s in self._pending if s.instrument_uid == quote.instrument_uid]
        self._pending = [s for s in self._pending if s.instrument_uid != quote.instrument_uid]

        for signal in matching_pending:
            decision = self.kernel.check_pre_trade(signal, self._risk_context(quote, now))
            self._decisions.append(decision)
            for code in decision.rule_codes:
                self._veto_counts[code] = self._veto_counts.get(code, 0) + 1
            self._record_lot_cash_drag(signal, decision)
            if not decision.approved:
                await self.wal.save_signal_and_decision(signal, decision)
                continue

            key = f"{signal.strategy_id}:{signal.instrument_uid}"
            self._last_signals[key] = now
            # Persist signal and decision BEFORE any L2 approval issuance or consume (ADR-0010).
            await self.wal.save_signal_and_decision(signal, decision)

            if self.autonomy == AutonomyLevel.L2 and not self.allow_simulated_l2_approvals:
                nonce = (
                    self.nonce_provider(signal, self._build_intent(signal, decision))
                    if self.nonce_provider is not None
                    else None
                )
                if nonce is None or self._approval_consumer is None:
                    self._veto_counts["L2_AWAITING_HUMAN_APPROVAL"] = (
                        self._veto_counts.get("L2_AWAITING_HUMAN_APPROVAL", 0) + 1
                    )
                    self._l2_awaiting += 1
                    continue
                submission = build_order_intent_submission(
                    signal,
                    decision,
                    account_id=self.account_id,
                    asset_type=self.instruments[signal.instrument_uid].risk.asset_type,
                    position_lots=self.ledger.position_lots(signal.instrument_uid),
                )
                res = await self.ems.submit(
                    signal=signal,
                    decision=decision,
                    intent=submission.intent,
                    approval_nonce=nonce,
                    lineage=submission.lineage,
                )
                if res.outcome != "EXECUTED_PATH":
                    self._l2_rejected += 1
                    continue
                await self._after_order_submitted(signal, decision, submission.intent, quote, now)
                continue

            submission = self._build_submission(signal, decision)
            approval_nonce: UUID | None = None
            if self.autonomy == AutonomyLevel.L2:
                approval_nonce = deterministic_uuid(
                    "paper", f"sim-l2-nonce:{submission.intent.intent_id}"
                )
                await asyncio.to_thread(
                    self._insert_simulated_approval, approval_nonce, signal, submission.intent
                )
            res = await self.ems.submit(
                signal=signal,
                decision=decision,
                intent=submission.intent,
                approval_nonce=approval_nonce,
                lineage=submission.lineage,
            )
            if res.outcome != "EXECUTED_PATH":
                if res.outcome == "L2_REJECTED":
                    self._l2_rejected += 1
                continue
            await self._after_order_submitted(signal, decision, submission.intent, quote, now)

        self._record_nav(now)

    def _build_submission(self, signal: Signal, decision: RiskDecision) -> OrderIntentSubmission:
        return build_order_intent_submission(
            signal,
            decision,
            account_id=self.account_id,
            asset_type=self.instruments[signal.instrument_uid].risk.asset_type,
            position_lots=self.ledger.position_lots(signal.instrument_uid),
        )

    def _build_intent(self, signal: Signal, decision: RiskDecision) -> OrderIntent:
        return self._build_submission(signal, decision).intent

    def _insert_simulated_approval(self, nonce: UUID, signal: Signal, intent: OrderIntent) -> None:
        order_hash = compute_order_approval_hash(
            instrument_uid=intent.instrument_uid,
            direction=signal.direction,
            qty_lots=intent.qty_lots,
            limit_price=intent.limit_price,
            account_id=intent.account_id,
            signal_id=signal.signal_id,
        )
        with self.engine.begin() as conn:
            conn.execute(text("SET LOCAL synchronous_commit = on"))
            conn.execute(
                text(
                    "INSERT INTO autonomy_approvals ("
                    "nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at"
                    ") VALUES (:nonce, :uid, :cid, :oh, :sid,"
                    " statement_timestamp(), statement_timestamp() + interval '60 seconds')"
                    " ON CONFLICT (nonce) DO NOTHING"
                ),
                {
                    "nonce": nonce,
                    "uid": self.l2_identity[0],
                    "cid": self.l2_identity[1],
                    "oh": order_hash,
                    "sid": signal.signal_id,
                },
            )

    async def _after_order_submitted(
        self,
        signal: Signal,
        decision: RiskDecision,
        intent: OrderIntent,
        quote: QuoteEvent,
        now: datetime,
    ) -> None:
        self._intents.append(intent)
        self._working_uuids.append(db_paper_order_uuid(intent.intent_id))
        await self._match_on_quote(
            quote,
            now,
            only_order_uuids={db_paper_order_uuid(intent.intent_id)},
            stop_price_map={db_paper_order_uuid(intent.intent_id): signal.invalidation_price},
        )

    async def _process_working_on_quote(self, quote: QuoteEvent, now: datetime) -> None:
        await self._match_on_quote(quote, now, only_order_uuids=None, stop_price_map=None)
        await self._finalize_expired(at=now)

    async def _match_on_quote(
        self,
        quote: QuoteEvent,
        now: datetime,
        *,
        only_order_uuids: set[UUID] | None,
        stop_price_map: dict[UUID, Decimal | None] | None,
    ) -> None:
        spec = self.instruments[quote.instrument_uid]
        pairs = self.executor.match_quote(
            quote,
            context=spec.matching,
            settlement_date=self.settlement_date_for(now),
            occurred_at=now,
            mono_ns=self.clock.monotonic_ns(),
            remaining_window_volume_shares=Decimal(spec.session_volume_lots * spec.risk.lot_size),
            max_quote_age_ms=self.limits.session_profiles[quote.session_profile].max_quote_age_ms,
            quote_age_ms=self._quote_age_ms(quote),
            participation_limit=self.limits.session_profiles[
                quote.session_profile
            ].max_session_volume_participation,
            only_order_uuids=only_order_uuids,
        )
        for fill, event in pairs:
            await self.wal.record_event(event)
            await self.ledger_store.record_fill(fill, lot_size=spec.risk.lot_size)
            self.ledger.apply_fill(fill, lot_size=spec.risk.lot_size, ticker=spec.ticker)
            self._fills.append(fill)
            self._apply_fill_to_runtime(
                fill, spec, stop_price_map.get(fill.order_uuid) if stop_price_map else None
            )
        self._prune_working_uuids()

    def _apply_fill_to_runtime(
        self,
        fill: FillEvent,
        spec: PaperSessionInstrument,
        stop_price: Decimal | None,
    ) -> None:
        runtime = self._runtime[fill.instrument_uid]
        position = self.ledger.position_lots(fill.instrument_uid)
        if position == 0:
            runtime.opened_at = None
            runtime.stop_price = None
            runtime.bars_held = 0
        else:
            if runtime.opened_at is None:
                runtime.opened_at = fill.trade_ts
                runtime.bars_held = 0
            runtime.stop_price = stop_price if stop_price is not None else runtime.stop_price

    async def _finalize_expired(self, *, at: datetime) -> None:
        events = self.executor.expire_due(at=at)
        for ev in events:
            await self.wal.record_event(ev)
        if events:
            self._expired_count += len(events)
        self._prune_working_uuids()

    def _prune_working_uuids(self) -> None:
        active = {v.order_uuid for v in self.executor.active_orders()}
        self._working_uuids = [u for u in self._working_uuids if u in active]

    async def _refresh_db_reconcile_flag(self) -> None:
        expected = {
            uid: self.ledger.position_lots(uid)
            for uid in self.instruments
            if self.ledger.position_lots(uid) != 0
        }

        def _q() -> dict[str, int]:
            with self.engine.connect() as conn:
                rows = conn.execute(
                    text(
                        "SELECT instrument_uid, COALESCE(SUM(qty_lots_delta), 0)::bigint"
                        " FROM position_ledger WHERE account_id = :acc"
                        " GROUP BY instrument_uid"
                    ),
                    {"acc": self.account_id},
                ).fetchall()
            return {str(r[0]): int(r[1]) for r in rows if int(r[1]) != 0}

        observed = await asyncio.to_thread(_q)
        self._reconcile_clean = observed == expected
        if not self._reconcile_clean:
            raise PaperSessionError(
                "RECONCILE_BROKEN", "position_ledger differs from mirror ledger"
            )

    def _read_db_ledger_totals(self) -> tuple[dict[str, int], Decimal]:
        with self.engine.connect() as conn:
            pos_rows = conn.execute(
                text(
                    "SELECT instrument_uid, COALESCE(SUM(qty_lots_delta), 0)::bigint"
                    " FROM position_ledger WHERE account_id = :acc GROUP BY instrument_uid"
                ),
                {"acc": self.account_id},
            ).fetchall()
            cash_row: Any = conn.execute(
                text(
                    "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger WHERE account_id = :acc"
                ),
                {"acc": self.account_id},
            ).scalar_one()
        positions = {str(r[0]): int(r[1]) for r in pos_rows}
        cash = Decimal(str(cash_row))
        return positions, cash

    def _risk_context(self, quote: QuoteEvent, now: datetime) -> PreTradeContext:
        positions: dict[str, int] = {}
        ticker_exposure: dict[str, Decimal] = {}
        sector_exposure: dict[str, Decimal] = {}
        gross = Decimal("0")
        active_views = {v.order_uuid: v for v in self.executor.active_orders()}
        ordered_active = [active_views[u] for u in self._working_uuids if u in active_views]
        for uid, spec in self.instruments.items():
            qty = self.ledger.position_lots(uid)
            if qty:
                positions[uid] = qty
                mark = self._marks.get(uid)
                if mark is not None:
                    notional = abs(Decimal(qty * spec.risk.lot_size)) * mark
                    ticker_exposure[uid] = ticker_exposure.get(uid, Decimal("0")) + notional
                    sector_exposure[spec.risk.sector] = (
                        sector_exposure.get(spec.risk.sector, Decimal("0")) + notional
                    )
                    gross += notional
        pending_close: dict[str, int] = {}
        for v in ordered_active:
            if v.intent.position_effect == PositionEffect.CLOSE:
                uid = v.intent.instrument_uid
                pending_close[uid] = pending_close.get(uid, 0) + v.remaining_lots
        reserved = sum(
            (
                Decimal(v.remaining_lots)
                * v.intent.limit_price
                * Decimal(self.instruments[v.intent.instrument_uid].risk.lot_size)
                for v in ordered_active
                if v.intent.side == OrderSide.BUY
            ),
            Decimal("0"),
        )
        settled_cash = self.ledger.free_cash_rub(
            settlement_cutoff=now.astimezone(MSK).date(), at=now, active_reserved_rub=Decimal("0")
        )
        nav = self._current_nav(now)
        unit_nav = nav / self.ledger.units
        portfolio = PortfolioRiskState(
            nav_rub=nav,
            unit_nav=unit_nav,
            high_watermark_unit_nav=max(self._high_watermark_unit, unit_nav),
            day_start_unit_nav=self._day_start_unit,
            settled_cash_rub=max(Decimal("0"), settled_cash),
            active_reservation_rub=reserved,
            gross_exposure_rub=gross,
            ticker_exposure_rub=ticker_exposure,
            sector_exposure_rub=sector_exposure,
            positions_lots=positions,
            pending_close_lots=pending_close,
            last_signal_at=self._last_signals,
            kill_switch=self.kill_switch,
            reconcile_clean=self._reconcile_clean,
        )
        uid = quote.instrument_uid
        return PreTradeContext(
            portfolio=portfolio,
            instrument=self.instruments[uid].risk,
            quote=quote,
            now=now,
            monotonic_ns=self.clock.monotonic_ns(),
            session_volume_lots_available=self.instruments[uid].session_volume_lots,
            autonomy=self.autonomy,
        )

    def _update_kill_switch(self, now: datetime) -> None:
        nav = self._current_nav(now)
        unit = nav / self.ledger.units
        self._high_watermark_unit = max(self._high_watermark_unit, unit)
        local_day = now.astimezone(MSK).date()
        if local_day != self._day:
            self._day = local_day
            self._day_start_unit = unit
        state = PortfolioRiskState(
            nav_rub=nav,
            unit_nav=unit,
            high_watermark_unit_nav=self._high_watermark_unit,
            day_start_unit_nav=self._day_start_unit,
            settled_cash_rub=Decimal("1"),
            active_reservation_rub=Decimal("0"),
            gross_exposure_rub=Decimal("0"),
            kill_switch=self.kill_switch,
            reconcile_clean=True,
        )
        self.kill_switch = evaluate_nav_kill_switch(
            self.kill_switch, state, self.limits, occurred_at=now
        )

    def _record_nav(self, now: datetime) -> None:
        local_day = now.astimezone(MSK).date()
        self._nav_by_day[local_day] = self._current_nav(now)

    def _current_nav(self, now: datetime) -> Decimal:
        return self.ledger.nav(at=now, marks=self._marks)

    def _advance_clock(self, desired: datetime, event_mono_ns: int) -> None:
        now = self.clock.now()
        desired_utc = ensure_utc(desired)
        if desired_utc > now:
            self.clock.advance(desired_utc - now)
        if event_mono_ns > self.clock.monotonic_ns():
            delta_ns = event_mono_ns - self.clock.monotonic_ns()
            self.clock.advance_monotonic(timedelta(microseconds=delta_ns // 1000))

    def _quote_age_ms(self, quote: QuoteEvent) -> int:
        return max(0, self.clock.monotonic_ns() - quote.mono_ns) // 1_000_000

    def _record_lot_cash_drag(self, signal: Signal, decision: RiskDecision) -> None:
        if (
            not decision.approved
            or decision.limit_price is None
            or signal.invalidation_price is None
        ):
            return
        if decision.position_effect != PositionEffect.OPEN or signal.direction != Direction.LONG:
            return
        lot_size = Decimal(self.instruments[signal.instrument_uid].risk.lot_size)
        distance = decision.limit_price - signal.invalidation_price
        if distance <= 0:
            return
        ideal_lots = signal.risk_budget_rub / (distance * lot_size)
        if int(ideal_lots) != decision.qty_lots:
            return
        target_notional = ideal_lots * decision.limit_price * lot_size
        actual_notional = Decimal(decision.qty_lots) * decision.limit_price * lot_size
        self._cash_drag_target += target_notional
        self._cash_drag_unused += max(Decimal("0"), target_notional - actual_notional)

    def _cash_drag_bps(self) -> Decimal:
        if self._cash_drag_target <= 0:
            return Decimal("0")
        return self._cash_drag_unused / self._cash_drag_target * Decimal("10000")


__all__ = [
    "PaperSessionError",
    "PaperSessionInstrument",
    "PaperSessionResult",
    "PostgresPaperSession",
]
