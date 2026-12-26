from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from moex_agent.core.audit import canonical_sha256
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import (
    AutonomyLevel,
    OrderSide,
    OrderStatus,
    PositionEffect,
)
from moex_agent.core.messages import BarEvent, FillEvent, OrderIntent, QuoteEvent, RiskDecision
from moex_agent.core.signal import Signal
from moex_agent.core.time import MSK, VirtualClock
from moex_agent.execution.accounting import AccountLedger, ClosedTrade
from moex_agent.execution.matching import MatchingInstrumentContext, match_limit_order
from moex_agent.oms.state_machine import (
    apply_fill_lots,
    status_for_fill_progression,
    transition,
)
from moex_agent.risk.kernel import (
    InstrumentRiskSpec,
    PortfolioRiskState,
    PreTradeContext,
    RiskKernel,
    build_order_intent,
    evaluate_nav_kill_switch,
)
from moex_agent.risk.kill_switch import KillSwitchSnapshot
from moex_agent.risk.limits import RiskLimits
from moex_agent.strategies.baseline import BaselineStrategy, PositionContext
from moex_agent.strategies.features import TotalReturnAdjustment


class BacktestEngineError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class SimulationInstrument(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    risk: InstrumentRiskSpec
    matching: MatchingInstrumentContext
    ticker: str = Field(min_length=1)
    class_code: str = Field(min_length=1)
    session_volume_lots: Decimal = Field(gt=0)


class PipelineResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    decisions: tuple[RiskDecision, ...]
    intents: tuple[OrderIntent, ...]
    fills: tuple[FillEvent, ...]
    closed_trades: tuple[ClosedTrade, ...]
    nav_points: tuple[tuple[date, Decimal], ...]
    veto_counts: dict[str, int]
    cash_drag_bps: Decimal = Field(ge=0)

    def decisions_sha256(self) -> str:
        return canonical_sha256({"items": [d.model_dump(mode="json") for d in self.decisions]})

    def intents_sha256(self) -> str:
        return canonical_sha256({"items": [i.model_dump(mode="json") for i in self.intents]})


@dataclass
class _WorkingOrder:
    intent: OrderIntent
    order_uuid: UUID
    status: OrderStatus
    filled_lots: int = 0


@dataclass
class _InstrumentState:
    bars: list[BarEvent]
    quote: QuoteEvent | None = None
    opened_at: datetime | None = None
    stop_price: Decimal | None = None
    bars_held: int = 0


class StrategyBacktestEngine:
    def __init__(
        self,
        *,
        instruments: dict[str, SimulationInstrument],
        limits: RiskLimits,
        initial_cash_rub: Decimal,
        initial_settlement_date: date,
        start_time: datetime,
        code_version: str,
        settlement_date_for: Callable[[datetime], date],
        autonomy: AutonomyLevel = AutonomyLevel.L2,
        allow_simulated_l2_approvals: bool = True,
        strategy: BaselineStrategy | None = None,
    ) -> None:
        if not instruments:
            raise BacktestEngineError("INSTRUMENTS_EMPTY", "At least one instrument is required")
        if initial_cash_rub <= 0 or start_time.tzinfo is None:
            raise BacktestEngineError("ENGINE_CONFIG_INVALID", "Invalid cash or start time")
        self.instruments = instruments
        self.limits = limits
        self.code_version = code_version
        self.autonomy = autonomy
        self.allow_simulated_l2_approvals = allow_simulated_l2_approvals
        self.settlement_date_for = settlement_date_for
        self.strategy = strategy if strategy is not None else BaselineStrategy()
        self.clock = VirtualClock(start_time)
        self.ledger = AccountLedger(
            account_id="BACKTEST",
            initial_cash_rub=initial_cash_rub,
            initial_settlement_date=initial_settlement_date,
            initial_effective_ts=start_time,
        )
        self.kernel = RiskKernel(limits)
        self.kill_switch = KillSwitchSnapshot.initial_normal(start_time)
        self._runtime = {uid: _InstrumentState(bars=[]) for uid in instruments}
        self._pending: list[Signal] = []
        self._working: list[_WorkingOrder] = []
        self._decisions: list[RiskDecision] = []
        self._intents: list[OrderIntent] = []
        self._fills: list[FillEvent] = []
        self._veto_counts: dict[str, int] = {}
        self._last_signals: dict[str, datetime] = {}
        self._high_watermark_unit = Decimal("1")
        self._day_start_unit = Decimal("1")
        self._day: date = start_time.astimezone(MSK).date()
        self._nav_by_day: dict[date, Decimal] = {}
        self._marks: dict[str, Decimal] = {}
        self._cash_drag_unused = Decimal("0")
        self._cash_drag_target = Decimal("0")

    def run(
        self,
        events: list[BarEvent | QuoteEvent],
        *,
        adjustments: dict[str, list[TotalReturnAdjustment]] | None = None,
    ) -> PipelineResult:
        seqs: list[int] = []
        for event in events:
            if event.ingest_seq is None:
                raise BacktestEngineError(
                    "INGEST_SEQ_MISSING", "Every replay event needs ingest_seq"
                )
            seqs.append(event.ingest_seq)
        for prev, current in pairwise(seqs):
            if current <= prev:
                raise BacktestEngineError(
                    "INGEST_SEQ_NOT_MONOTONIC", "Events must be in ingest_seq order"
                )

        if events:
            first = events[0]
            first_time = first.available_ts if isinstance(first, BarEvent) else first.recv_ts
            self.clock = VirtualClock(first_time, initial_mono_ns=first.mono_ns)
        adjustment_map = adjustments if adjustments is not None else {}
        for event in events:
            if isinstance(event, BarEvent):
                self._on_bar(event, adjustment_map)
            else:
                self._on_quote(event)
        self._finalize_expired(at=self.clock.now())
        return PipelineResult(
            decisions=tuple(self._decisions),
            intents=tuple(self._intents),
            fills=tuple(self._fills),
            closed_trades=tuple(self.ledger.closed_trades),
            nav_points=tuple(sorted(self._nav_by_day.items())),
            veto_counts=dict(sorted(self._veto_counts.items())),
            cash_drag_bps=self._cash_drag_bps(),
        )

    def _on_bar(self, bar: BarEvent, adjustments: dict[str, list[TotalReturnAdjustment]]) -> None:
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

    def _on_quote(self, quote: QuoteEvent) -> None:
        self._advance_clock(quote.recv_ts, quote.mono_ns)
        now = self.clock.now()
        if quote.instrument_uid not in self.instruments:
            return
        self._runtime[quote.instrument_uid].quote = quote
        mark = quote.bid_price if quote.bid_price is not None else quote.last_price
        if mark is None:
            mark = quote.ask_price
        if mark is not None:
            self._marks[quote.instrument_uid] = mark
        self._process_working_on_quote(quote, now)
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
                continue
            key = f"{signal.strategy_id}:{signal.instrument_uid}"
            self._last_signals[key] = now
            if self.autonomy == AutonomyLevel.L2 and not self.allow_simulated_l2_approvals:
                self._veto_counts["L2_AWAITING_HUMAN_APPROVAL"] = (
                    self._veto_counts.get("L2_AWAITING_HUMAN_APPROVAL", 0) + 1
                )
                continue
            position = self.ledger.position_lots(signal.instrument_uid)
            intent = build_order_intent(
                signal,
                decision,
                account_id=self.ledger.account_id,
                asset_type=self.instruments[signal.instrument_uid].risk.asset_type,
                position_lots=position,
            )
            self._intents.append(intent)
            order_uuid = deterministic_uuid("paper", f"order:{intent.intent_id}")
            working = _WorkingOrder(
                intent=intent, order_uuid=order_uuid, status=OrderStatus.CREATED
            )
            for target in (OrderStatus.RISK_APPROVED, OrderStatus.WAL_WRITTEN, OrderStatus.SENT):
                working.status = transition(working.status, target)
            self._working.append(working)
            self._try_working_fill(working, quote, now, signal.invalidation_price)
        self._record_nav(now)

    def _process_working_on_quote(self, quote: QuoteEvent, now: datetime) -> None:
        for working in list(self._working):
            self._try_working_fill(working, quote, now, None)
        self._finalize_expired(at=now)

    def _try_working_fill(
        self,
        working: _WorkingOrder,
        quote: QuoteEvent,
        now: datetime,
        stop_price: Decimal | None,
    ) -> None:
        if working not in self._working or working.intent.expires_at <= now:
            return
        spec = self.instruments[working.intent.instrument_uid]
        remaining_lots = working.intent.qty_lots - working.filled_lots
        partial_intent = working.intent.model_copy(update={"qty_lots": remaining_lots})
        matched = match_limit_order(
            partial_intent,
            order_uuid=working.order_uuid,
            quote=quote,
            context=spec.matching,
            occurred_at=now,
            mono_ns=self.clock.monotonic_ns(),
            settlement_date=self.settlement_date_for(now),
            remaining_window_volume_shares=Decimal(spec.session_volume_lots * spec.risk.lot_size),
            max_quote_age_ms=self.limits.session_profiles[quote.session_profile].max_quote_age_ms,
            quote_age_ms=self._quote_age_ms(quote),
            participation_limit=self.limits.session_profiles[
                quote.session_profile
            ].max_session_volume_participation,
            fill_sequence=len(self._fills) + 1,
        )
        if not matched.matched or matched.fill is None:
            return
        working.filled_lots = apply_fill_lots(
            working.intent.qty_lots, working.filled_lots, matched.fill.qty_lots
        )
        target = status_for_fill_progression(working.intent.qty_lots, working.filled_lots)
        working.status = transition(working.status, target)
        self.ledger.apply_fill(matched.fill, lot_size=spec.risk.lot_size, ticker=spec.ticker)
        self._fills.append(matched.fill)
        position = self.ledger.position_lots(working.intent.instrument_uid)
        runtime = self._runtime[working.intent.instrument_uid]
        if position == 0:
            runtime.opened_at = None
            runtime.stop_price = None
            runtime.bars_held = 0
        else:
            if runtime.opened_at is None:
                runtime.opened_at = matched.fill.trade_ts
                runtime.bars_held = 0
            effective_stop = stop_price if stop_price is not None else runtime.stop_price
            runtime.stop_price = effective_stop
        if working.status == OrderStatus.FILLED and working in self._working:
            self._working.remove(working)

    def _risk_context(self, quote: QuoteEvent, now: datetime) -> PreTradeContext:
        positions: dict[str, int] = {}
        ticker_exposure: dict[str, Decimal] = {}
        sector_exposure: dict[str, Decimal] = {}
        gross = Decimal("0")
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
        for working in self._working:
            if working.intent.position_effect == PositionEffect.CLOSE:
                uid = working.intent.instrument_uid
                pending_close[uid] = pending_close.get(uid, 0) + (
                    working.intent.qty_lots - working.filled_lots
                )
        reserved = sum(
            (
                Decimal(w.intent.qty_lots - w.filled_lots)
                * w.intent.limit_price
                * Decimal(self.instruments[w.intent.instrument_uid].risk.lot_size)
                for w in self._working
                if w.intent.side == OrderSide.BUY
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
            reconcile_clean=True,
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

    def _finalize_expired(self, *, at: datetime) -> None:
        for working in list(self._working):
            if working.intent.expires_at <= at:
                working.status = transition(working.status, OrderStatus.EXPIRED)
                self._working.remove(working)

    def _advance_clock(self, desired: datetime, event_mono_ns: int) -> None:
        now = self.clock.now()
        if desired > now:
            self.clock.advance(desired - now)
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
        if decision.position_effect != PositionEffect.OPEN or signal.direction.value != "LONG":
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
