from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from moex_agent.analytics.serialization import to_utc
from moex_agent.core.determinism import deterministic_uuid


class RegistryDataError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


def _normalize_dt(value: datetime) -> datetime:
    return to_utc(value)


def seconds_between(start: datetime, end: datetime) -> Decimal:
    delta = end - start
    whole = Decimal(delta.days * 86400 + delta.seconds)
    frac = Decimal(delta.microseconds) / Decimal(1_000_000)
    result = whole + frac
    return result if result > 0 else Decimal("0")


def _append_unique(items: list[UUID], value: UUID | None) -> None:
    if value is not None and value not in items:
        items.append(value)


class FillRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fill_id: UUID
    account_id: str = Field(min_length=1)
    trade_id: str = Field(min_length=1)
    order_uuid: UUID
    instrument_uid: str = Field(min_length=1)
    ticker: str = Field(min_length=1)
    class_code: str = Field(min_length=1)
    side: Literal["BUY", "SELL"]
    qty_lots: int = Field(gt=0)
    price: Decimal = Field(gt=0)
    commission_rub: Decimal = Field(ge=0)
    currency: str = Field(default="RUB", min_length=3, max_length=3)
    trade_ts: datetime
    settlement_date: date
    ingest_seq: int = Field(gt=0)
    lot_size: int | None = None
    signal_id: UUID | None = None
    strategy_id: str | None = None
    source: str | None = None

    @field_validator("trade_ts")
    @classmethod
    def _validate_ts(cls, value: datetime) -> datetime:
        return _normalize_dt(value)


class MarkRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_uid: str = Field(min_length=1)
    price: Decimal = Field(gt=0)
    mark_ts: datetime
    is_stale: bool = False
    timeframe: str | None = None
    mark_source: str = "bars"

    @field_validator("mark_ts")
    @classmethod
    def _validate_ts(cls, value: datetime) -> datetime:
        return _normalize_dt(value)


class LogicalTrade(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cycle_id: UUID
    account_id: str
    instrument_uid: str
    ticker: str
    class_code: str
    direction: Literal["LONG", "SHORT"] = "LONG"
    status: Literal["OPEN", "CLOSED"]
    opened_at: datetime
    closed_at: datetime | None = None
    last_fill_at: datetime
    duration_seconds: Decimal = Field(ge=0)
    lot_size: int = Field(gt=0)
    lot_sizes: list[int]
    opened_lots: int = Field(ge=0)
    closed_sell_lots: int = Field(ge=0)
    open_lots: int
    opened_shares: int = Field(ge=0)
    closed_sell_shares: int = Field(ge=0)
    open_shares: int
    fills_count: int = Field(gt=0)
    entry_vwap: Decimal = Field(gt=0)
    exit_vwap: Decimal | None = Field(default=None, gt=0)
    entry_principal_rub: Decimal
    exit_principal_rub: Decimal
    gross_realized_pnl_rub: Decimal
    realized_pnl_rub: Decimal
    commission_rub: Decimal = Field(ge=0)
    realized_costs_rub: Decimal = Field(ge=0)
    open_entry_fees_rub: Decimal = Field(ge=0)
    taxes_rub: Decimal = Field(ge=0)
    dividends_rub: Decimal
    net_pnl_rub: Decimal
    return_bps: Decimal | None = None
    net_pnl_scope: str = "AFTER_FILL_COMMISSIONS_BEFORE_TAX_AND_DIVIDENDS"
    open_cost_principal_rub: Decimal = Field(ge=0)
    mark_price: Decimal | None = None
    mark_ts: datetime | None = None
    mark_source: str | None = None
    mark_is_stale: bool | None = None
    mark_age_seconds: Decimal | None = None
    mark_value_rub: Decimal | None = None
    unrealized_pnl_rub: Decimal | None = None
    unrealized_estimated: bool = False
    unrealized_note: str | None = None
    signal_ids: list[UUID] = Field(default_factory=list)
    order_uuids: list[UUID] = Field(default_factory=list)
    fill_ids: list[UUID] = Field(default_factory=list)


class TradeSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    total_count: int = Field(ge=0)
    closed_count: int = Field(ge=0)
    open_count: int = Field(ge=0)
    win_count: int = Field(ge=0)
    loss_count: int = Field(ge=0)
    breakeven_count: int = Field(ge=0)
    win_rate: Decimal | None = None
    net_pnl_rub: Decimal
    closed_gross_pnl_rub: Decimal
    closed_commissions_rub: Decimal = Field(ge=0)
    closed_taxes_rub: Decimal = Field(ge=0)
    open_partial_realized_pnl_rub: Decimal
    avg_net_pnl_rub: Decimal | None = None
    median_net_pnl_rub: Decimal | None = None
    avg_win_rub: Decimal | None = None
    avg_loss_rub: Decimal | None = None
    expectancy_rub: Decimal | None = None
    profit_factor: Decimal | None = None
    profit_factor_note: str | None = None
    unrealized_pnl_rub: Decimal | None = None
    unrealized_complete: bool = True
    unrealized_missing_mark_count: int = Field(ge=0)
    unrealized_stale_count: int = Field(ge=0)


@dataclass
class _OpenLot:
    qty_lots: int
    lot_size: int
    principal_per_lot: Decimal
    remaining_fee_rub: Decimal


@dataclass
class _CycleState:
    cycle_id: UUID
    account_id: str
    instrument_uid: str
    ticker: str
    class_code: str
    opened_at: datetime
    last_fill_at: datetime
    first_lot_size: int
    direction: Literal["LONG", "SHORT"] = "LONG"
    lot_sizes: list[int] = field(default_factory=list)
    lots: list[_OpenLot] = field(default_factory=list)
    open_lots: int = 0
    open_shares: int = 0
    buy_lots_total: int = 0
    sell_lots_total: int = 0
    buy_shares_total: int = 0
    sell_shares_total: int = 0
    buy_principal_total: Decimal = Decimal("0")
    sell_principal_total: Decimal = Decimal("0")
    closed_cost_principal_rub: Decimal = Decimal("0")
    gross_realized_pnl_rub: Decimal = Decimal("0")
    realized_pnl_rub: Decimal = Decimal("0")
    realized_costs_rub: Decimal = Decimal("0")
    commission_total_rub: Decimal = Decimal("0")
    signal_ids: list[UUID] = field(default_factory=list)
    order_uuids: list[UUID] = field(default_factory=list)
    fill_ids: list[UUID] = field(default_factory=list)

    def register_refs(self, fill: FillRecord) -> None:
        self.last_fill_at = max(self.last_fill_at, fill.trade_ts)
        if fill.lot_size is not None and fill.lot_size not in self.lot_sizes:
            self.lot_sizes.append(fill.lot_size)
        _append_unique(self.signal_ids, fill.signal_id)
        _append_unique(self.order_uuids, fill.order_uuid)
        self.fill_ids.append(fill.fill_id)

    def snapshot(
        self,
        *,
        as_of: datetime,
        mark: MarkRecord | None,
        stale_after: timedelta,
    ) -> LogicalTrade:
        is_short = self.direction == "SHORT"
        closed = self.open_lots == 0
        closed_at = self.last_fill_at if closed else None
        end_ts = closed_at if closed_at is not None else as_of
        open_cost = sum((lot.qty_lots * lot.principal_per_lot for lot in self.lots), Decimal("0"))
        open_fees = sum((lot.remaining_fee_rub for lot in self.lots), Decimal("0"))

        entry_principal = self.sell_principal_total if is_short else self.buy_principal_total
        exit_principal = self.buy_principal_total if is_short else self.sell_principal_total
        entry_shares_total = self.sell_shares_total if is_short else self.buy_shares_total
        exit_shares_total = self.buy_shares_total if is_short else self.sell_shares_total
        opened_lots = self.sell_lots_total if is_short else self.buy_lots_total
        exit_lots = self.buy_lots_total if is_short else self.sell_lots_total
        entry_vwap = entry_principal / Decimal(entry_shares_total)
        exit_vwap = exit_principal / Decimal(exit_shares_total) if exit_shares_total > 0 else None
        open_lots_signed = -self.open_lots if is_short else self.open_lots
        open_shares_signed = -self.open_shares if is_short else self.open_shares

        mark_price: Decimal | None = None
        mark_ts: datetime | None = None
        mark_source: str | None = None
        mark_is_stale: bool | None = None
        mark_age: Decimal | None = None
        mark_value: Decimal | None = None
        unrealized: Decimal | None = None
        estimated = False
        unrealized_note: str | None = None

        if closed:
            unrealized_note = None
        elif mark is None:
            unrealized_note = "MARK_PRICE_UNAVAILABLE"
        else:
            mark_price = mark.price
            mark_ts = mark.mark_ts
            mark_source = mark.mark_source
            mark_age = seconds_between(mark.mark_ts, as_of)
            mark_is_stale = mark.is_stale or mark_age > Decimal(str(stale_after.total_seconds()))
            if is_short:
                mark_value = -Decimal(self.open_shares) * mark.price
                unrealized = open_cost - Decimal(self.open_shares) * mark.price - open_fees
            else:
                mark_value = Decimal(self.open_shares) * mark.price
                unrealized = mark_value - open_cost - open_fees
            estimated = True
            unrealized_note = "ESTIMATE_NET_OF_ENTRY_FEES_BEFORE_EXIT_COSTS"

        return LogicalTrade(
            cycle_id=self.cycle_id,
            account_id=self.account_id,
            instrument_uid=self.instrument_uid,
            ticker=self.ticker,
            class_code=self.class_code,
            direction=self.direction,
            status="CLOSED" if closed else "OPEN",
            opened_at=self.opened_at,
            closed_at=closed_at,
            last_fill_at=self.last_fill_at,
            duration_seconds=seconds_between(self.opened_at, end_ts),
            lot_size=self.first_lot_size,
            lot_sizes=list(self.lot_sizes),
            opened_lots=opened_lots,
            closed_sell_lots=exit_lots,
            open_lots=open_lots_signed,
            opened_shares=entry_shares_total,
            closed_sell_shares=exit_shares_total,
            open_shares=open_shares_signed,
            fills_count=len(self.fill_ids),
            entry_vwap=entry_vwap,
            exit_vwap=exit_vwap,
            entry_principal_rub=entry_principal,
            exit_principal_rub=exit_principal,
            gross_realized_pnl_rub=self.gross_realized_pnl_rub,
            realized_pnl_rub=self.realized_pnl_rub,
            commission_rub=self.commission_total_rub,
            realized_costs_rub=self.realized_costs_rub,
            open_entry_fees_rub=open_fees,
            taxes_rub=Decimal("0"),
            dividends_rub=Decimal("0"),
            net_pnl_rub=self.realized_pnl_rub,
            return_bps=(
                self.realized_pnl_rub / entry_principal * Decimal("10000")
                if closed and entry_principal > 0
                else None
            ),
            open_cost_principal_rub=open_cost,
            mark_price=mark_price,
            mark_ts=mark_ts,
            mark_source=mark_source,
            mark_is_stale=mark_is_stale,
            mark_age_seconds=mark_age,
            mark_value_rub=mark_value,
            unrealized_pnl_rub=unrealized,
            unrealized_estimated=estimated,
            unrealized_note=unrealized_note,
            signal_ids=list(self.signal_ids),
            order_uuids=list(self.order_uuids),
            fill_ids=list(self.fill_ids),
        )


def _validate_fill_for_fifo(fill: FillRecord) -> int:
    if fill.currency != "RUB":
        raise RegistryDataError("FX_CONVERSION_REQUIRED", f"currency={fill.currency}")
    if fill.lot_size is None:
        raise RegistryDataError("LOT_SIZE_HISTORY_MISSING", fill.instrument_uid)
    if fill.lot_size < 1:
        raise RegistryDataError("LOT_SIZE_INVALID", fill.instrument_uid)
    return fill.lot_size


def _record_flow_totals(state: _CycleState, fill: FillRecord, lot_size: int) -> Decimal:
    principal = Decimal(fill.qty_lots * lot_size) * fill.price
    if fill.side == "BUY":
        state.buy_lots_total += fill.qty_lots
        state.buy_shares_total += fill.qty_lots * lot_size
        state.buy_principal_total += principal
    else:
        state.sell_lots_total += fill.qty_lots
        state.sell_shares_total += fill.qty_lots * lot_size
        state.sell_principal_total += principal
    return principal


def _append_open_lot(
    state: _CycleState, fill: FillRecord, lot_size: int, principal: Decimal
) -> None:
    state.lots.append(
        _OpenLot(
            qty_lots=fill.qty_lots,
            lot_size=lot_size,
            principal_per_lot=principal / Decimal(fill.qty_lots),
            remaining_fee_rub=fill.commission_rub,
        )
    )
    state.open_lots += fill.qty_lots
    state.open_shares = sum(lot.qty_lots * lot.lot_size for lot in state.lots)


def _consume_fifo(state: _CycleState, fill: FillRecord, lot_size: int) -> tuple[Decimal, Decimal]:
    qty = fill.qty_lots
    cost_principal = Decimal("0")
    open_fees_used = Decimal("0")
    remaining = qty
    lots = state.lots
    while remaining > 0:
        if not lots:
            raise RegistryDataError("POSITION_CYCLE_MISSING", fill.instrument_uid)
        lot = lots[0]
        consumed = min(lot.qty_lots, remaining)
        cost_principal += Decimal(consumed) * lot.principal_per_lot
        if consumed == lot.qty_lots:
            fee_used = lot.remaining_fee_rub
            lots.pop(0)
        else:
            fee_used = lot.remaining_fee_rub * Decimal(consumed) / Decimal(lot.qty_lots)
            lot.remaining_fee_rub -= fee_used
        open_fees_used += fee_used
        lot.qty_lots -= consumed
        remaining -= consumed

    state.open_lots -= qty
    state.open_shares = sum(lot.qty_lots * lot.lot_size for lot in lots)
    exit_amount = Decimal(qty * lot_size) * fill.price
    state.closed_cost_principal_rub += cost_principal
    gross = (
        exit_amount - cost_principal if state.direction == "LONG" else cost_principal - exit_amount
    )
    net = gross - open_fees_used - fill.commission_rub
    state.gross_realized_pnl_rub += gross
    state.realized_pnl_rub += net
    state.realized_costs_rub += open_fees_used + fill.commission_rub
    return cost_principal, open_fees_used


def build_logical_trades(
    fills: Sequence[FillRecord],
    marks: Mapping[str, MarkRecord] | None = None,
    *,
    as_of: datetime,
    mark_stale_after_seconds: int = 3600,
) -> list[LogicalTrade]:
    """Build two-sided LONG/SHORT position cycles via FIFO without lot_size defaults.

    Fills are sorted by (trade_ts, ingest_seq) per (account_id, instrument_uid) before
    grouping. BUY from flat opens a LONG cycle, SELL from flat opens a SHORT cycle; the
    opposite side closes the open cycle. Over-closing beyond current open lots (position
    flip inside one fill) fails closed with OVERSELL_OR_SHORT_UNSUPPORTED. For an OPEN
    cycle `open_lots`/`open_shares` are signed (negative for SHORT); for CLOSED they are 0.
    `mark_value_rub` is signed position market value so cash_total + sum(mark_value_rub)
    equals liquidation NAV for both LONG (positive) and SHORT (negative liability).
    """
    if mark_stale_after_seconds <= 0:
        raise ValueError("mark_stale_after_seconds must be > 0")
    as_of_utc = to_utc(as_of)
    marks_map = marks or {}
    stale_after = timedelta(seconds=mark_stale_after_seconds)

    by_key: dict[tuple[str, str], list[FillRecord]] = defaultdict(list)
    seen_fill_ids: set[UUID] = set()
    for fill in fills:
        if fill.fill_id in seen_fill_ids:
            raise RegistryDataError("DUPLICATE_FILL_IN_INPUT", str(fill.fill_id))
        seen_fill_ids.add(fill.fill_id)
        by_key[(fill.account_id, fill.instrument_uid)].append(fill)

    result: list[LogicalTrade] = []
    for key in sorted(by_key):
        group = sorted(by_key[key], key=lambda f: (f.trade_ts, f.ingest_seq))
        active: _CycleState | None = None
        for fill in group:
            lot_size = _validate_fill_for_fifo(fill)
            if active is None:
                direction: Literal["LONG", "SHORT"] = "LONG" if fill.side == "BUY" else "SHORT"
                cycle_id = deterministic_uuid(
                    "ledger",
                    f"logical-cycle:{fill.account_id}:{fill.instrument_uid}:{fill.fill_id}",
                )
                active = _CycleState(
                    cycle_id=cycle_id,
                    account_id=fill.account_id,
                    instrument_uid=fill.instrument_uid,
                    ticker=fill.ticker,
                    class_code=fill.class_code,
                    opened_at=fill.trade_ts,
                    last_fill_at=fill.trade_ts,
                    first_lot_size=lot_size,
                    direction=direction,
                )
                _record_flow_totals(active, fill, lot_size)
                active.commission_total_rub += fill.commission_rub
                principal = Decimal(fill.qty_lots * lot_size) * fill.price
                _append_open_lot(active, fill, lot_size, principal)
                active.register_refs(fill)
                continue

            closing_side = "SELL" if active.direction == "LONG" else "BUY"
            if fill.side != closing_side:
                _record_flow_totals(active, fill, lot_size)
                active.commission_total_rub += fill.commission_rub
                principal = Decimal(fill.qty_lots * lot_size) * fill.price
                _append_open_lot(active, fill, lot_size, principal)
                active.register_refs(fill)
                continue

            if fill.qty_lots > active.open_lots:
                raise RegistryDataError("OVERSELL_OR_SHORT_UNSUPPORTED", fill.trade_id)
            _record_flow_totals(active, fill, lot_size)
            active.commission_total_rub += fill.commission_rub
            _consume_fifo(active, fill, lot_size)
            active.register_refs(fill)

            if active.open_lots == 0:
                result.append(active.snapshot(as_of=as_of_utc, mark=None, stale_after=stale_after))
                active = None

        if active is not None and active.open_lots > 0:
            mark = marks_map.get(active.instrument_uid)
            result.append(active.snapshot(as_of=as_of_utc, mark=mark, stale_after=stale_after))

    return result


def order_stream_commission_note(order_uuid: UUID) -> str:
    return f"order_stream_exec_comm:{order_uuid}"


def allocate_order_commissions_to_fills(
    fills: Sequence[FillRecord],
    order_level_fee_by_order: Mapping[UUID, Decimal],
) -> list[FillRecord]:
    """Allocate order-level COMMISSION postings (ref_fill_id NULL) pro-rata to fills.

    Sum of allocated shares per order equals order_level_fee exactly (last fill takes
    the exact residual), so cash_ledger order-fee sums match FillRecord.commission_rub.
    """
    if not order_level_fee_by_order:
        return list(fills)
    by_order: dict[UUID, list[FillRecord]] = defaultdict(list)
    for f in fills:
        by_order[f.order_uuid].append(f)
    replacement: dict[UUID, Decimal] = {}
    for ouuid, group in by_order.items():
        fee_ord = order_level_fee_by_order.get(ouuid)
        if fee_ord is None or fee_ord <= 0 or not group:
            continue
        total_principal = sum(
            (Decimal(g.qty_lots * (g.lot_size or 1)) * g.price for g in group), Decimal("0")
        )
        allocated = Decimal("0")
        for idx, g in enumerate(group):
            own_p = Decimal(g.qty_lots * (g.lot_size or 1)) * g.price
            if idx == len(group) - 1:
                share = fee_ord - allocated
            elif total_principal > 0:
                share = fee_ord * own_p / total_principal
                allocated += share
            else:
                share = fee_ord / Decimal(len(group))
                allocated += share
            replacement[g.fill_id] = g.commission_rub + share
    return [
        f.model_copy(update={"commission_rub": replacement[f.fill_id]})
        if f.fill_id in replacement
        else f
        for f in fills
    ]


def summarize_trades(trades: Sequence[LogicalTrade]) -> TradeSummary:
    closed = [t for t in trades if t.status == "CLOSED"]
    opened = [t for t in trades if t.status == "OPEN"]
    pnls = sorted(t.net_pnl_rub for t in closed)
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    breakeven = len(pnls) - len(wins) - len(losses)
    closed_count = len(closed)

    net_pnl = sum((t.net_pnl_rub for t in closed), Decimal("0"))
    gross_pnl = sum((t.gross_realized_pnl_rub for t in closed), Decimal("0"))
    closed_costs = sum((t.realized_costs_rub for t in closed), Decimal("0"))
    closed_taxes = sum((t.taxes_rub for t in closed), Decimal("0"))

    win_rate = Decimal(len(wins)) / Decimal(closed_count) if closed_count else None
    avg_net = net_pnl / Decimal(closed_count) if closed_count else None
    if closed_count == 0:
        median: Decimal | None = None
    elif closed_count % 2 == 1:
        median = pnls[closed_count // 2]
    else:
        median = (pnls[closed_count // 2 - 1] + pnls[closed_count // 2]) / Decimal("2")
    avg_win = sum(wins, Decimal("0")) / Decimal(len(wins)) if wins else None
    avg_loss = sum(losses, Decimal("0")) / Decimal(len(losses)) if losses else None

    if closed_count == 0:
        profit_factor: Decimal | None = None
        pf_note: str | None = "NO_CLOSED_TRADES"
    elif not losses:
        profit_factor = None
        pf_note = "NO_LOSING_TRADES"
    else:
        profit_factor = sum(wins, Decimal("0")) / abs(sum(losses, Decimal("0")))
        pf_note = None

    missing_marks = sum(1 for t in opened if t.unrealized_pnl_rub is None)
    stale_marks = sum(1 for t in opened if t.mark_is_stale is True)
    unrealized_total = (
        sum(
            (t.unrealized_pnl_rub for t in opened if t.unrealized_pnl_rub is not None), Decimal("0")
        )
        if missing_marks == 0
        else None
    )

    return TradeSummary(
        total_count=len(trades),
        closed_count=closed_count,
        open_count=len(opened),
        win_count=len(wins),
        loss_count=len(losses),
        breakeven_count=breakeven,
        win_rate=win_rate,
        net_pnl_rub=net_pnl,
        closed_gross_pnl_rub=gross_pnl,
        closed_commissions_rub=closed_costs,
        closed_taxes_rub=closed_taxes,
        open_partial_realized_pnl_rub=sum((t.realized_pnl_rub for t in opened), Decimal("0")),
        avg_net_pnl_rub=avg_net,
        median_net_pnl_rub=median,
        avg_win_rub=avg_win,
        avg_loss_rub=avg_loss,
        expectancy_rub=avg_net,
        profit_factor=profit_factor,
        profit_factor_note=pf_note,
        unrealized_pnl_rub=unrealized_total,
        unrealized_complete=(missing_marks == 0 and stale_marks == 0),
        unrealized_missing_mark_count=missing_marks,
        unrealized_stale_count=stale_marks,
    )
