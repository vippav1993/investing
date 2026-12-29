from __future__ import annotations

from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from time import perf_counter_ns
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from moex_agent.core.audit import canonical_sha256
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import (
    AssetType,
    AutonomyLevel,
    KillSwitchMode,
    OrderSide,
    OrderTypeKind,
    PositionEffect,
    SessionProfileName,
)
from moex_agent.core.messages import OrderIntent, QuoteEvent, RiskDecision
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.core.time import UtcDatetime
from moex_agent.risk.kill_switch import (
    KillSwitchSnapshot,
    allows_new_order_in_mode,
    apply_kill_switch_trigger,
    compute_max_closing_lots,
)
from moex_agent.risk.limits import RiskLimits, compute_limits_sha256

NORMAL_TRADING_STATUSES = frozenset({"NORMAL_TRADING", "SECURITY_TRADING_STATUS_NORMAL_TRADING"})
INVESTOR_COMMISSION_BUFFER = Decimal("1.003")


class InstrumentRiskSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_uid: str = Field(min_length=1)
    sector: str = Field(min_length=1)
    asset_type: AssetType = AssetType.EQUITY
    lot_size: int = Field(gt=0)
    tick: Decimal = Field(gt=0)
    limit_up: Decimal | None = Field(default=None, gt=0)
    limit_down: Decimal | None = Field(default=None, gt=0)
    requires_qualification: bool = False
    short_allowed: bool = False
    short_list_valid_until: UtcDatetime | None = None


class PortfolioRiskState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    nav_rub: Decimal = Field(gt=0)
    unit_nav: Decimal = Field(gt=0)
    high_watermark_unit_nav: Decimal = Field(gt=0)
    day_start_unit_nav: Decimal = Field(gt=0)
    settled_cash_rub: Decimal = Field(ge=0)
    active_reservation_rub: Decimal = Field(ge=0)
    gross_exposure_rub: Decimal = Field(ge=0)
    ticker_exposure_rub: dict[str, Decimal] = Field(default_factory=dict)
    sector_exposure_rub: dict[str, Decimal] = Field(default_factory=dict)
    positions_lots: dict[str, int] = Field(default_factory=dict)
    pending_close_lots: dict[str, int] = Field(default_factory=dict)
    last_signal_at: dict[str, UtcDatetime] = Field(default_factory=dict)
    beta_to_index: Decimal = Decimal("0")
    kill_switch: KillSwitchSnapshot
    reconcile_clean: bool = False
    ntp_offset_ms: int = 0


class PreTradeContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    portfolio: PortfolioRiskState
    instrument: InstrumentRiskSpec
    quote: QuoteEvent | None
    now: UtcDatetime
    monotonic_ns: int = Field(ge=0)
    session_volume_lots_available: Decimal = Field(ge=0)
    autonomy: AutonomyLevel = AutonomyLevel.L2
    investor_qualified: bool = False


class OrderIntentLineage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    root_intent_id: UUID
    parent_intent_id: UUID | None = None
    retry_seq: int = Field(default=0, ge=0)


class OrderIntentSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    intent: OrderIntent
    lineage: OrderIntentLineage


class LatencySummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    samples: int = Field(gt=0)
    p50_ms: Decimal
    p95_ms: Decimal
    p99_ms: Decimal


def side_and_effect(signal: Signal, position_lots: int) -> tuple[OrderSide, PositionEffect]:
    if signal.direction == Direction.LONG:
        if position_lots < 0:
            return OrderSide.BUY, PositionEffect.CLOSE
        return OrderSide.BUY, PositionEffect.OPEN
    if signal.direction == Direction.SHORT:
        if position_lots > 0:
            return OrderSide.SELL, PositionEffect.CLOSE
        return OrderSide.SELL, PositionEffect.OPEN
    if position_lots > 0:
        return OrderSide.SELL, PositionEffect.CLOSE
    if position_lots < 0:
        return OrderSide.BUY, PositionEffect.CLOSE
    return OrderSide.SELL, PositionEffect.CLOSE


def evaluate_nav_kill_switch(
    current: KillSwitchSnapshot,
    state: PortfolioRiskState,
    limits: RiskLimits,
    *,
    occurred_at: datetime,
) -> KillSwitchSnapshot:
    peak_dd = (state.high_watermark_unit_nav - state.unit_nav) / state.high_watermark_unit_nav
    daily_loss = (state.day_start_unit_nav - state.unit_nav) / state.day_start_unit_nav
    if peak_dd >= limits.max_dd_kill:
        return apply_kill_switch_trigger(
            current,
            trigger_code="RISK_DD_KILL",
            occurred_at=occurred_at,
            tech_cooldown_minutes=limits.kill_switch_tech_reset_cooldown_minutes,
        )
    result = current
    if daily_loss >= limits.max_daily_loss:
        result = apply_kill_switch_trigger(
            result,
            trigger_code="RISK_DAILY_LOSS",
            occurred_at=occurred_at,
            tech_cooldown_minutes=limits.kill_switch_tech_reset_cooldown_minutes,
        )
    if peak_dd >= limits.max_dd_warn and result.mode == KillSwitchMode.NORMAL:
        result = apply_kill_switch_trigger(
            result,
            trigger_code="RISK_DD_WARN",
            occurred_at=occurred_at,
            tech_cooldown_minutes=limits.kill_switch_tech_reset_cooldown_minutes,
        )
    return result


class RiskKernel:
    def __init__(self, limits: RiskLimits) -> None:
        self.limits = limits
        self.limits_sha256 = compute_limits_sha256(limits)
        self._decision_sequence = 0

    def check_pre_trade(self, signal: Signal, context: PreTradeContext) -> RiskDecision:
        self._decision_sequence += 1
        portfolio = context.portfolio
        position_lots = portfolio.positions_lots.get(signal.instrument_uid, 0)
        side, effect = side_and_effect(signal, position_lots)
        rules: list[str] = []

        if context.autonomy == AutonomyLevel.L1:
            rules.append("L1_SIGNALS_ONLY")
        if context.autonomy == AutonomyLevel.L3 and signal.source == SignalSource.LLM_AGENT:
            rules.append("LLM_L3_FORBIDDEN")
        if signal.direction == Direction.FLAT and position_lots == 0:
            rules.append("NO_POSITION_TO_CLOSE")
        if (
            effect == PositionEffect.OPEN
            and signal.direction == Direction.LONG
            and position_lots > 0
        ):
            rules.append("POSITION_ALREADY_OPEN")
        if (
            effect == PositionEffect.OPEN
            and signal.direction == Direction.SHORT
            and position_lots < 0
        ):
            rules.append("POSITION_ALREADY_OPEN")
        if signal.generated_at > context.now:
            rules.append("SIGNAL_FROM_FUTURE")
        if context.now >= signal.valid_until:
            rules.append("SIGNAL_EXPIRED")
        if signal.data_asof > context.now:
            rules.append("DATA_FROM_FUTURE")
        if effect == PositionEffect.OPEN and not portfolio.reconcile_clean:
            rules.append("RECONCILE_NOT_READY")
        if abs(portfolio.ntp_offset_ms) > self.limits.ntp_max_offset_ms:
            rules.append("NTP_OFFSET_EXCEEDED")
        if context.instrument.requires_qualification and not context.investor_qualified:
            rules.append("INSTRUMENT_QUALIFICATION_REQUIRED")
        if not allows_new_order_in_mode(portfolio.kill_switch.mode, effect, OrderTypeKind.LIMIT):
            rules.append("KILL_SWITCH_BLOCKS_ORDER")

        last_signal_at = portfolio.last_signal_at.get(
            f"{signal.strategy_id}:{signal.instrument_uid}"
        )
        if effect == PositionEffect.OPEN and last_signal_at is not None:
            elapsed = (context.now - last_signal_at).total_seconds()
            if elapsed < self.limits.signal_cooldown_seconds:
                rules.append("SIGNAL_COOLDOWN")

        market_code, reference_price = self._market_rule(signal, context, side, effect)
        if market_code is not None:
            rules.append(market_code)
        limit_price: Decimal | None = None
        if reference_price is not None and market_code is None:
            limit_price = self._limit_price(signal, context, side)
            if limit_price is None:
                rules.append("LIMIT_PRICE_INVALID")

        qty_lots = 0
        if effect == PositionEffect.CLOSE:
            max_close = compute_max_closing_lots(
                position_lots, portfolio.pending_close_lots.get(signal.instrument_uid, 0)
            )
            if max_close == 0:
                rules.append("POSITION_ALREADY_CLOSING")
            volume_cap = self._volume_cap_lots(context)
            if volume_cap == 0:
                rules.append("VOLUME_PARTICIPATION_LIMIT")
            qty_lots = min(max_close, volume_cap)
        elif limit_price is not None:
            rules.extend(self._open_rule_codes(signal, context, limit_price, side))
            qty_lots = self._sized_lots(signal, context, limit_price, side)

        if signal.direction == Direction.SHORT and effect == PositionEffect.OPEN:
            if signal.source == SignalSource.LLM_AGENT:
                rules.append("LLM_SHORT_FORBIDDEN")
            if not self.limits.short_enabled:
                rules.append("SHORT_DISABLED")
            short_valid_until = context.instrument.short_list_valid_until
            short_ttl_ok = (
                context.instrument.short_allowed
                and short_valid_until is not None
                and context.now < short_valid_until
            )
            if not short_ttl_ok:
                rules.append("SHORT_LIST_UNAVAILABLE")

        ordered_rules = list(dict.fromkeys(rules))
        approved = not ordered_rules and qty_lots >= 1 and limit_price is not None
        if not approved:
            qty_lots = 0
            limit_price = None
            if not ordered_rules:
                ordered_rules = ["RISK_SIZING_NO_LOTS"]
        state_hash = self._state_hash(context)
        decision_id = deterministic_uuid(
            "risk", f"{signal.signal_id}:{state_hash}:{self._decision_sequence}"
        )
        return RiskDecision(
            decision_id=decision_id,
            trace_id=deterministic_uuid("risk", f"trace:{signal.signal_id}").hex,
            signal_id=signal.signal_id,
            approved=approved,
            rule_codes=[] if approved else ordered_rules,
            qty_lots=qty_lots,
            limit_price=limit_price,
            position_effect=effect,
            limits_sha256=self.limits_sha256,
            state_hash=state_hash,
            kill_switch=portfolio.kill_switch.mode,
            autonomy=context.autonomy,
            decided_at=context.now,
        )

    def _market_rule(
        self, signal: Signal, context: PreTradeContext, side: OrderSide, effect: PositionEffect
    ) -> tuple[str | None, Decimal | None]:
        quote = context.quote
        is_close = effect == PositionEffect.CLOSE
        if quote is None:
            return "QUOTE_MISSING", None
        if quote.instrument_uid != context.instrument.instrument_uid:
            return "QUOTE_INSTRUMENT_MISMATCH", None
        if quote.venue != "EXCHANGE":
            return "DEALER_VENUE_DISABLED", None
        if not is_close and quote.session_profile.value != "main":
            return "SESSION_NOT_ENABLED", None
        if quote.session_profile not in self.limits.session_profiles:
            return "SESSION_NOT_ENABLED", None
        if quote.trading_status not in NORMAL_TRADING_STATUSES:
            return "TRADING_STATUS_NOT_NORMAL", None
        if not quote.orderbook_consistent:
            return "ORDERBOOK_INCONSISTENT", None
        if quote.bid_price is None or quote.ask_price is None or quote.bid_price <= 0:
            return "QUOTE_BBO_INCOMPLETE", None
        profile = self.limits.session_profiles[quote.session_profile]
        age_ms = max(0, context.monotonic_ns - quote.mono_ns) // 1_000_000
        max_age_ms = max(profile.max_quote_age_ms, 5000) if is_close else profile.max_quote_age_ms
        if age_ms > max_age_ms:
            return "QUOTE_STALE", None
        mid = (quote.bid_price + quote.ask_price) / Decimal("2")
        spread_bps = (quote.ask_price - quote.bid_price) / mid * Decimal("10000")
        if not is_close and spread_bps > profile.max_spread_bps:
            return "SPREAD_ABOVE_MAX", None
        reference = quote.ask_price if side == OrderSide.BUY else quote.bid_price
        if is_close:
            return None, reference
        deviation = abs(reference - signal.ref_price) / signal.ref_price * Decimal("10000")
        if deviation > self.limits.max_price_deviation_bps:
            return "PRICE_DEVIATION_ABOVE_MAX", reference
        return None, reference

    def _limit_price(
        self, signal: Signal, context: PreTradeContext, side: OrderSide
    ) -> Decimal | None:
        quote = context.quote
        if quote is None or quote.bid_price is None or quote.ask_price is None:
            return None
        profile = self.limits.session_profiles[quote.session_profile]
        tick = context.instrument.tick
        if side == OrderSide.BUY:
            desired = quote.ask_price * (Decimal("1") + profile.max_slippage_bps / Decimal("10000"))
            if signal.max_entry_price is not None:
                desired = min(desired, signal.max_entry_price)
            limit_price = _round_tick(desired, tick, ROUND_FLOOR)
            if signal.max_entry_price is not None and limit_price > signal.max_entry_price:
                return None
        else:
            desired = quote.bid_price * (Decimal("1") - profile.max_slippage_bps / Decimal("10000"))
            if signal.min_entry_price is not None and signal.direction == Direction.SHORT:
                desired = max(desired, signal.min_entry_price)
            limit_price = _round_tick(desired, tick, ROUND_CEILING)
        if limit_price <= 0:
            return None
        if context.instrument.limit_up is not None and limit_price > context.instrument.limit_up:
            return None
        if (
            context.instrument.limit_down is not None
            and limit_price < context.instrument.limit_down
        ):
            return None
        return limit_price

    def _open_rule_codes(
        self,
        signal: Signal,
        context: PreTradeContext,
        limit_price: Decimal,
        side: OrderSide,
    ) -> list[str]:
        rules: list[str] = []
        portfolio = context.portfolio
        nav = portfolio.nav_rub
        lot_size = Decimal(context.instrument.lot_size)
        lot_notional = limit_price * lot_size
        lot_cost_with_fee = lot_notional * INVESTOR_COMMISSION_BUFFER
        stop = signal.invalidation_price
        if stop is None:
            rules.append("STOP_DISTANCE_MISSING")
        else:
            distance = limit_price - stop if side == OrderSide.BUY else stop - limit_price
            if distance <= 0:
                rules.append("STOP_ON_WRONG_SIDE")
            else:
                risk_budget = min(signal.risk_budget_rub, nav * self.limits.risk_per_trade_max)
                if risk_budget / (distance * lot_size) < Decimal("1"):
                    rules.append("RISK_BUDGET_INSUFFICIENT_FOR_LOT")
        if lot_notional > nav * self.limits.max_ticker:
            rules.append("LOT_EXCEEDS_TICKER_CAP")
        if nav * self.limits.max_order_notional < lot_notional:
            rules.append("ORDER_NOTIONAL_CAP_BELOW_LOT")
        ticker_remaining = nav * self.limits.max_ticker - portfolio.ticker_exposure_rub.get(
            signal.instrument_uid, Decimal("0")
        )
        if ticker_remaining < lot_notional:
            rules.append("TICKER_CAP_REACHED")
        sector_remaining = nav * self.limits.max_sector - portfolio.sector_exposure_rub.get(
            context.instrument.sector, Decimal("0")
        )
        if sector_remaining < lot_notional:
            rules.append("SECTOR_CAP_REACHED")
        gross_remaining = nav * self.limits.gross_leverage_max - portfolio.gross_exposure_rub
        if gross_remaining < lot_notional:
            rules.append("GROSS_LEVERAGE_CAP_REACHED")
        cash_above_floor = (
            portfolio.settled_cash_rub
            - portfolio.active_reservation_rub
            - nav * self.limits.min_free_cash
        )
        if cash_above_floor < lot_cost_with_fee:
            rules.append("MIN_FREE_CASH_LIMIT")
        if self._volume_cap_lots(context) < 1:
            rules.append("VOLUME_PARTICIPATION_LIMIT")
        if portfolio.gross_exposure_rub / nav > self.limits.max_abs_net_exposure:
            rules.append("NET_EXPOSURE_LIMIT")
        if abs(portfolio.beta_to_index) > self.limits.max_abs_beta_to_index:
            rules.append("PORTFOLIO_BETA_LIMIT")
        return rules

    def _sized_lots(
        self,
        signal: Signal,
        context: PreTradeContext,
        limit_price: Decimal,
        side: OrderSide,
    ) -> int:
        portfolio = context.portfolio
        nav = portfolio.nav_rub
        lot_size = Decimal(context.instrument.lot_size)
        lot_notional = limit_price * lot_size
        lot_cost_with_fee = lot_notional * INVESTOR_COMMISSION_BUFFER
        caps: list[int] = []
        stop = signal.invalidation_price
        if stop is not None:
            distance = limit_price - stop if side == OrderSide.BUY else stop - limit_price
            if distance > 0:
                risk_budget = min(signal.risk_budget_rub, nav * self.limits.risk_per_trade_max)
                caps.append(int(risk_budget / (distance * lot_size)))
        caps.extend(
            [
                int(nav * self.limits.max_order_notional / lot_notional),
                int(
                    (
                        nav * self.limits.max_ticker
                        - portfolio.ticker_exposure_rub.get(signal.instrument_uid, Decimal("0"))
                    )
                    / lot_notional
                ),
                int(
                    (
                        nav * self.limits.max_sector
                        - portfolio.sector_exposure_rub.get(context.instrument.sector, Decimal("0"))
                    )
                    / lot_notional
                ),
                int(
                    (nav * self.limits.gross_leverage_max - portfolio.gross_exposure_rub)
                    / lot_notional
                ),
                int(
                    (
                        portfolio.settled_cash_rub
                        - portfolio.active_reservation_rub
                        - nav * self.limits.min_free_cash
                    )
                    / lot_cost_with_fee
                ),
                self._volume_cap_lots(context),
            ]
        )
        return max(0, min(caps))

    def _volume_cap_lots(self, context: PreTradeContext) -> int:
        quote = context.quote
        participation = (
            self.limits.session_profiles[quote.session_profile].max_session_volume_participation
            if quote is not None
            else self.limits.session_profiles[
                SessionProfileName.MAIN
            ].max_session_volume_participation
        )
        return int(context.session_volume_lots_available * participation)

    def _state_hash(self, context: PreTradeContext) -> str:
        payload = {
            "portfolio": context.portfolio.model_dump(mode="json"),
            "instrument": context.instrument.model_dump(mode="json"),
            "quote": context.quote.model_dump(mode="json") if context.quote is not None else None,
            "session_volume_lots_available": str(context.session_volume_lots_available),
        }
        return canonical_sha256(payload)


def build_order_intent_submission(
    signal: Signal,
    decision: RiskDecision,
    *,
    account_id: str,
    asset_type: AssetType,
    position_lots: int,
    retry_seq: int = 0,
    root_intent_id: UUID | None = None,
    parent_intent_id: UUID | None = None,
    intent_ttl_seconds: int = 120,
) -> OrderIntentSubmission:
    if not decision.approved or decision.limit_price is None:
        raise ValueError("Approved RiskDecision with limit_price is required")
    side, effect = side_and_effect(signal, position_lots)
    if effect != decision.position_effect:
        raise ValueError("Position effect changed since risk decision")
    if retry_seq < 0 or intent_ttl_seconds < 1:
        raise ValueError("retry_seq must be >= 0 and intent_ttl_seconds >= 1")
    if retry_seq == 0:
        intent_id = deterministic_uuid("oms", f"{decision.decision_id}:attempt:0")
        root_id = intent_id
        parent_id = None
    else:
        if root_intent_id is None or parent_intent_id is None:
            raise ValueError("Retry requires root_intent_id and parent_intent_id")
        intent_id = deterministic_uuid(
            "oms", f"{root_intent_id}:retry:{retry_seq}:{decision.decision_id}"
        )
        root_id = root_intent_id
        parent_id = parent_intent_id
    expires_at = min(
        signal.valid_until, decision.decided_at + timedelta(seconds=intent_ttl_seconds)
    )
    if expires_at <= decision.decided_at:
        raise ValueError("OrderIntent expiry must be after risk decision time")
    intent = OrderIntent(
        intent_id=intent_id,
        idempotency_key=deterministic_uuid("idempotency", f"{intent_id}:attempt:{retry_seq}"),
        signal_id=signal.signal_id,
        trace_id=decision.trace_id,
        account_id=account_id,
        instrument_uid=signal.instrument_uid,
        ticker=signal.ticker,
        class_code=signal.class_code,
        asset_type=asset_type,
        side=side,
        position_effect=decision.position_effect,
        qty_lots=decision.qty_lots,
        limit_price=decision.limit_price,
        created_at=decision.decided_at,
        expires_at=expires_at,
    )
    return OrderIntentSubmission(
        intent=intent,
        lineage=OrderIntentLineage(
            root_intent_id=root_id,
            parent_intent_id=parent_id,
            retry_seq=retry_seq,
        ),
    )


def build_order_intent(
    signal: Signal,
    decision: RiskDecision,
    *,
    account_id: str,
    asset_type: AssetType,
    position_lots: int,
) -> OrderIntent:
    return build_order_intent_submission(
        signal,
        decision,
        account_id=account_id,
        asset_type=asset_type,
        position_lots=position_lots,
    ).intent


def measure_pre_trade_latency(
    kernel: RiskKernel,
    signal: Signal,
    context: PreTradeContext,
    *,
    samples: int = 2000,
    warmup: int = 100,
) -> LatencySummary:
    if samples < 10 or warmup < 0:
        raise ValueError("Invalid benchmark sample counts")
    for _ in range(warmup):
        kernel.check_pre_trade(signal, context)
    values: list[int] = []
    for _ in range(samples):
        start = perf_counter_ns()
        kernel.check_pre_trade(signal, context)
        values.append(perf_counter_ns() - start)
    values.sort()

    def percentile(q: Decimal) -> Decimal:
        rank = int((Decimal(len(values)) * q).to_integral_value(rounding=ROUND_CEILING))
        index = max(0, min(len(values) - 1, rank - 1))
        return (Decimal(values[index]) / Decimal("1000000")).quantize(Decimal("0.001"))

    return LatencySummary(
        samples=samples,
        p50_ms=percentile(Decimal("0.50")),
        p95_ms=percentile(Decimal("0.95")),
        p99_ms=percentile(Decimal("0.99")),
    )


def _round_tick(price: Decimal, tick: Decimal, rounding: str) -> Decimal:
    return (price / tick).to_integral_value(rounding=rounding) * tick
