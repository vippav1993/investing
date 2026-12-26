from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import CashEntryType, OrderSide
from moex_agent.core.messages import FillEvent
from moex_agent.core.time import UtcDatetime
from moex_agent.execution.costs import TariffProfile, monthly_fee_for_profile


class LedgerError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class CashPosting(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    entry_id: UUID
    entry_type: CashEntryType
    amount_rub: Decimal
    settlement_date: date
    effective_ts: UtcDatetime
    ref_fill_id: UUID | None = None
    note: str | None = None


class PositionPosting(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    entry_id: UUID
    instrument_uid: str
    fill_id: UUID | None = None
    qty_lots_delta: int
    trade_ts: UtcDatetime
    settlement_date: date
    entry_type: str

    def model_post_init(self, __context: object) -> None:
        if self.qty_lots_delta == 0:
            raise ValueError("Position posting delta must be non-zero")


class ClosedTrade(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cycle_id: UUID
    instrument_uid: str
    ticker: str
    opened_at: UtcDatetime
    closed_at: UtcDatetime
    duration_seconds: Decimal = Field(ge=0)
    qty_lots: int = Field(gt=0)
    entry_vwap: Decimal = Field(gt=0)
    exit_vwap: Decimal = Field(gt=0)
    entry_principal_rub: Decimal = Field(gt=0)
    exit_principal_rub: Decimal
    trading_costs_rub: Decimal = Field(ge=0)
    taxes_rub: Decimal = Field(ge=0)
    dividends_rub: Decimal
    net_pnl_rub: Decimal
    return_bps: Decimal


class FillAccountingResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fill: FillEvent
    duplicate: bool = False
    position_lots_after: int = Field(ge=0)
    realized_pnl_delta_rub: Decimal
    commission_rub: Decimal = Field(ge=0)
    cycle_closed: bool = False


@dataclass
class _Lot:
    qty_lots: int
    principal_per_lot: Decimal


@dataclass
class _PositionCycle:
    cycle_id: UUID
    instrument_uid: str
    ticker: str
    opened_at: datetime
    current_lots: int = 0
    buy_lots: int = 0
    sell_lots: int = 0
    buy_principal: Decimal = Decimal("0")
    sell_principal: Decimal = Decimal("0")
    commissions: Decimal = Decimal("0")
    taxes: Decimal = Decimal("0")
    dividends: Decimal = Decimal("0")
    last_fill_at: datetime | None = None


class AccountLedger:
    def __init__(
        self,
        *,
        account_id: str,
        initial_cash_rub: Decimal,
        initial_settlement_date: date,
        initial_effective_ts: datetime,
        initial_unit_price: Decimal = Decimal("1"),
    ) -> None:
        if not account_id or initial_cash_rub < 0 or initial_unit_price <= 0:
            raise LedgerError("LEDGER_INIT_INVALID", "Invalid initial ledger parameters")
        self.account_id = account_id
        self.initial_unit_price = initial_unit_price
        self.cash_postings: list[CashPosting] = []
        self.position_postings: list[PositionPosting] = []
        self.closed_trades: list[ClosedTrade] = []
        self.unallocated_taxes_rub = Decimal("0")
        self.unallocated_fees_rub = Decimal("0")
        self.units = Decimal("0")
        self._cycles: dict[str, _PositionCycle] = {}
        self._lots: dict[str, list[_Lot]] = {}
        self._lot_sizes: dict[str, int] = {}
        self._processed_fills: dict[tuple[str, str], tuple[FillEvent, FillAccountingResult]] = {}
        self._posted_monthly_fees: set[str] = set()
        self._unit_prices_by_ts: dict[datetime, Decimal] = {}
        self._sequence = 0
        if initial_cash_rub > 0:
            self._post_cash(
                entry_type=CashEntryType.CASH_DEPOSIT,
                amount_rub=initial_cash_rub,
                settlement_date=initial_settlement_date,
                effective_ts=initial_effective_ts,
                note="initial_cash",
            )
            self.units = initial_cash_rub / initial_unit_price
            self._unit_prices_by_ts[initial_effective_ts] = initial_unit_price

    def apply_fill(self, fill: FillEvent, *, lot_size: int, ticker: str) -> FillAccountingResult:
        dedup_key = (fill.account_id, fill.trade_id)
        previous = self._processed_fills.get(dedup_key)
        if previous is not None:
            old_fill, old_result = previous
            if old_fill != fill:
                raise LedgerError(
                    "DUPLICATE_TRADE_ID_CONFLICT", "trade_id reused with different fill"
                )
            return old_result.model_copy(update={"duplicate": True})
        if fill.account_id != self.account_id:
            raise LedgerError("ACCOUNT_MISMATCH", "Fill belongs to another account")
        if fill.currency != "RUB":
            raise LedgerError(
                "FX_CONVERSION_REQUIRED", "Non-RUB fill requires explicit FX conversion"
            )
        if lot_size < 1 or ticker.strip() == "":
            raise LedgerError("INSTRUMENT_PARAMS_INVALID", "lot_size and ticker must be valid")
        current_lots = self.position_lots(fill.instrument_uid)
        if fill.side == OrderSide.SELL and fill.qty_lots > current_lots:
            raise LedgerError("SHORT_DISABLED_OR_OVERSELL", "Sell exceeds current long position")

        fill_uid = deterministic_uuid("ledger", f"fill:{fill.account_id}:{fill.trade_id}")
        qty_shares = fill.qty_lots * lot_size
        principal = (Decimal(qty_shares) * fill.price).quantize(Decimal("0.01"))
        commission = fill.commission_rub
        self._lot_sizes[fill.instrument_uid] = lot_size
        cycle = self._cycles.get(fill.instrument_uid)
        realized_delta = Decimal("0")

        if fill.side == OrderSide.BUY:
            if current_lots == 0:
                cycle = self._new_cycle(fill.instrument_uid, ticker, fill.trade_ts)
            if cycle is None:
                raise LedgerError("CYCLE_STATE_INVALID", "Open buy cycle missing")
            self._post_position(fill, fill.qty_lots, fill_uid)
            self._post_cash(
                entry_type=CashEntryType.TRADE_PRINCIPAL,
                amount_rub=-principal,
                settlement_date=fill.settlement_date,
                effective_ts=fill.trade_ts,
                ref_fill_id=fill_uid,
            )
            if commission > 0:
                self._post_cash(
                    entry_type=CashEntryType.COMMISSION,
                    amount_rub=-commission,
                    settlement_date=fill.settlement_date,
                    effective_ts=fill.trade_ts,
                    ref_fill_id=fill_uid,
                )
            self._lots.setdefault(fill.instrument_uid, []).append(
                _Lot(qty_lots=fill.qty_lots, principal_per_lot=principal / Decimal(fill.qty_lots))
            )
            cycle.current_lots += fill.qty_lots
            cycle.buy_lots += fill.qty_lots
            cycle.buy_principal += principal
            cycle.commissions += commission
        else:
            if cycle is None or not self._lots.get(fill.instrument_uid):
                raise LedgerError("POSITION_CYCLE_MISSING", "Sell position cycle is missing")
            cost_principal = self._consume_lots(fill.instrument_uid, fill.qty_lots)
            self._post_position(fill, -fill.qty_lots, fill_uid)
            self._post_cash(
                entry_type=CashEntryType.TRADE_PRINCIPAL,
                amount_rub=principal,
                settlement_date=fill.settlement_date,
                effective_ts=fill.trade_ts,
                ref_fill_id=fill_uid,
            )
            if commission > 0:
                self._post_cash(
                    entry_type=CashEntryType.COMMISSION,
                    amount_rub=-commission,
                    settlement_date=fill.settlement_date,
                    effective_ts=fill.trade_ts,
                    ref_fill_id=fill_uid,
                )
            cycle.current_lots -= fill.qty_lots
            cycle.sell_lots += fill.qty_lots
            cycle.sell_principal += principal
            cycle.commissions += commission
            realized_delta = principal - cost_principal - commission

        if cycle is None:
            raise LedgerError("CYCLE_STATE_INVALID", "Position cycle is missing")
        cycle.last_fill_at = fill.trade_ts
        closed_cycle = cycle.current_lots == 0
        position_after = cycle.current_lots
        if closed_cycle:
            self._close_cycle(cycle, lot_size)
            self._cycles.pop(fill.instrument_uid, None)

        result = FillAccountingResult(
            fill=fill,
            position_lots_after=position_after,
            realized_pnl_delta_rub=realized_delta,
            commission_rub=commission,
            cycle_closed=closed_cycle,
        )
        self._processed_fills[dedup_key] = (fill, result)
        return result

    def apply_external_cash_flow(
        self,
        *,
        amount_rub: Decimal,
        settlement_date: date,
        effective_ts: datetime,
        marks: Mapping[str, Decimal] | None = None,
        deposit: bool | None = None,
    ) -> CashPosting:
        if amount_rub == 0:
            raise LedgerError("ZERO_CASH_FLOW", "External cash flow must be non-zero")
        is_deposit = amount_rub > 0 if deposit is None else deposit
        if is_deposit != (amount_rub > 0):
            raise LedgerError("CASH_FLOW_SIGN_MISMATCH", "Flow sign disagrees with deposit flag")
        nav_before = self.nav(at=effective_ts, marks=marks or {})
        price_before = self._unit_price_before_flow(nav_before)
        new_units = self.units + amount_rub / price_before
        if new_units < 0:
            raise LedgerError("WITHDRAWAL_EXCEEDS_NAV", "Withdrawal exceeds portfolio NAV")
        posting = self._post_cash(
            entry_type=CashEntryType.CASH_DEPOSIT
            if amount_rub > 0
            else CashEntryType.CASH_WITHDRAWAL,
            amount_rub=amount_rub,
            settlement_date=settlement_date,
            effective_ts=effective_ts,
            note="external_cash_flow",
        )
        self.units = new_units
        nav_after = self.nav(at=effective_ts, marks=marks or {})
        unit_after = nav_after / self.units if self.units != 0 else price_before
        self._unit_prices_by_ts[effective_ts] = unit_after
        return posting

    def apply_dividend(
        self,
        *,
        instrument_uid: str,
        net_amount_rub: Decimal,
        payment_date: date,
        effective_ts: datetime,
        cancelled: bool = False,
    ) -> bool:
        if cancelled or net_amount_rub == 0:
            return False
        self._post_cash(
            entry_type=CashEntryType.DIVIDEND,
            amount_rub=net_amount_rub,
            settlement_date=payment_date,
            effective_ts=effective_ts,
            note="net_dividend_no_second_tax",
        )
        cycle = self._cycles.get(instrument_uid)
        if cycle is not None:
            cycle.dividends += net_amount_rub
        return True

    def apply_tax(
        self,
        *,
        instrument_uid: str | None,
        tax_amount_rub: Decimal,
        settlement_date: date,
        effective_ts: datetime,
    ) -> None:
        if tax_amount_rub <= 0:
            raise LedgerError("TAX_AMOUNT_INVALID", "Tax amount must be positive before negation")
        self._post_cash(
            entry_type=CashEntryType.TAX,
            amount_rub=-tax_amount_rub,
            settlement_date=settlement_date,
            effective_ts=effective_ts,
            note=f"tax:{instrument_uid or 'portfolio'}",
        )
        cycle = self._cycles.get(instrument_uid) if instrument_uid is not None else None
        if cycle is None:
            self.unallocated_taxes_rub += tax_amount_rub
        else:
            cycle.taxes += tax_amount_rub

    def apply_monthly_fee(
        self,
        profile: TariffProfile,
        *,
        month: str,
        account_balance_rub: Decimal,
        had_operations: bool,
        settlement_date: date,
        effective_ts: datetime,
    ) -> bool:
        note = f"tariff_monthly_fee:{month}"
        if note in self._posted_monthly_fees:
            return False
        fee = monthly_fee_for_profile(
            profile,
            account_balance_rub=account_balance_rub,
            had_operations=had_operations,
        )
        self._posted_monthly_fees.add(note)
        if fee == 0:
            return False
        self._post_cash(
            entry_type=CashEntryType.COMMISSION,
            amount_rub=-fee,
            settlement_date=settlement_date,
            effective_ts=effective_ts,
            note=note,
        )
        self.unallocated_fees_rub += fee
        return True

    def nav(
        self,
        *,
        at: datetime,
        marks: Mapping[str, Decimal],
        settlement_cutoff: date | None = None,
    ) -> Decimal:
        cash = Decimal("0")
        for posting in self.cash_postings:
            if posting.effective_ts <= at and (
                settlement_cutoff is None or posting.settlement_date <= settlement_cutoff
            ):
                cash += posting.amount_rub
        market_value = Decimal("0")
        for instrument_uid, qty_lots in self._positions_at(at, settlement_cutoff).items():
            if qty_lots == 0:
                continue
            if instrument_uid not in marks:
                raise LedgerError("MARK_PRICE_MISSING", f"Missing mark for {instrument_uid}")
            mark = marks[instrument_uid]
            if mark <= 0:
                raise LedgerError("MARK_PRICE_INVALID", "Mark price must be positive")
            lot_size = self._lot_sizes[instrument_uid]
            market_value += Decimal(qty_lots * lot_size) * mark
        return cash + market_value

    def mark_to_market(self, *, at: datetime, marks: Mapping[str, Decimal]) -> Decimal:
        value = self.nav(at=at, marks=marks)
        if self.units > 0:
            self._unit_prices_by_ts[at] = value / self.units
        return value

    def unit_price(self, *, at: datetime) -> Decimal | None:
        return self._unit_prices_by_ts.get(at)

    def max_drawdown(self) -> Decimal:
        peak = Decimal("0")
        max_dd = Decimal("0")
        for at in sorted(self._unit_prices_by_ts):
            price = self._unit_prices_by_ts[at]
            peak = max(peak, price)
            if peak > 0:
                max_dd = max(max_dd, (peak - price) / peak)
        return max_dd

    def position_lots(self, instrument_uid: str, *, at: datetime | None = None) -> int:
        return self._positions_at(at, None).get(instrument_uid, 0)

    def settled_position_lots(
        self, instrument_uid: str, *, settlement_cutoff: date, at: datetime
    ) -> int:
        return self._positions_at(at, settlement_cutoff).get(instrument_uid, 0)

    def free_cash_rub(
        self, *, settlement_cutoff: date, at: datetime, active_reserved_rub: Decimal = Decimal("0")
    ) -> Decimal:
        if active_reserved_rub < 0:
            raise LedgerError("RESERVATION_NEGATIVE", "Reservation cannot be negative")
        cash = sum(
            (
                p.amount_rub
                for p in self.cash_postings
                if p.effective_ts <= at and p.settlement_date <= settlement_cutoff
            ),
            Decimal("0"),
        )
        return cash - active_reserved_rub

    def _positions_at(self, at: datetime | None, settlement_cutoff: date | None) -> dict[str, int]:
        result: dict[str, int] = {}
        for posting in self.position_postings:
            if at is not None and posting.trade_ts > at:
                continue
            if settlement_cutoff is not None and posting.settlement_date > settlement_cutoff:
                continue
            result[posting.instrument_uid] = (
                result.get(posting.instrument_uid, 0) + posting.qty_lots_delta
            )
        return result

    def _unit_price_before_flow(self, nav_before: Decimal) -> Decimal:
        return self.initial_unit_price if self.units == 0 else nav_before / self.units

    def _new_cycle(self, instrument_uid: str, ticker: str, opened_at: datetime) -> _PositionCycle:
        sequence = self._sequence + 1
        cycle = _PositionCycle(
            cycle_id=deterministic_uuid(
                "ledger", f"{self.account_id}:{instrument_uid}:{sequence}:cycle"
            ),
            instrument_uid=instrument_uid,
            ticker=ticker,
            opened_at=opened_at,
        )
        self._cycles[instrument_uid] = cycle
        return cycle

    def _consume_lots(self, instrument_uid: str, qty_lots: int) -> Decimal:
        remaining = qty_lots
        cost = Decimal("0")
        lots = self._lots[instrument_uid]
        while remaining > 0:
            lot = lots[0]
            consumed = min(lot.qty_lots, remaining)
            cost += consumed * lot.principal_per_lot
            lot.qty_lots -= consumed
            remaining -= consumed
            if lot.qty_lots == 0:
                lots.pop(0)
        return cost

    def _close_cycle(self, cycle: _PositionCycle, lot_size: int) -> None:
        if cycle.buy_lots <= 0 or cycle.sell_lots != cycle.buy_lots:
            raise LedgerError("CYCLE_LOTS_UNBALANCED", "Closed cycle buy/sell lots do not match")
        entry_value = cycle.buy_principal / Decimal(cycle.buy_lots * lot_size)
        exit_value = cycle.sell_principal / Decimal(cycle.sell_lots * lot_size)
        costs = cycle.commissions + cycle.taxes
        net = cycle.sell_principal - cycle.buy_principal - costs + cycle.dividends
        closed_at = cycle.last_fill_at if cycle.last_fill_at is not None else cycle.opened_at
        duration = max(Decimal("0"), Decimal(str((closed_at - cycle.opened_at).total_seconds())))
        closed = ClosedTrade(
            cycle_id=cycle.cycle_id,
            instrument_uid=cycle.instrument_uid,
            ticker=cycle.ticker,
            opened_at=cycle.opened_at,
            closed_at=closed_at,
            duration_seconds=duration,
            qty_lots=cycle.buy_lots,
            entry_vwap=entry_value,
            exit_vwap=exit_value,
            entry_principal_rub=cycle.buy_principal,
            exit_principal_rub=cycle.sell_principal,
            trading_costs_rub=cycle.commissions,
            taxes_rub=cycle.taxes,
            dividends_rub=cycle.dividends,
            net_pnl_rub=net,
            return_bps=net / cycle.buy_principal * Decimal("10000"),
        )
        self.closed_trades.append(closed)

    def _post_position(self, fill: FillEvent, delta_lots: int, fill_id: UUID) -> None:
        self.position_postings.append(
            PositionPosting(
                entry_id=self._next_id("position", f"{fill.trade_id}:{delta_lots}"),
                instrument_uid=fill.instrument_uid,
                fill_id=fill_id,
                qty_lots_delta=delta_lots,
                trade_ts=fill.trade_ts,
                settlement_date=fill.settlement_date,
                entry_type="TRADE",
            )
        )

    def _post_cash(
        self,
        *,
        entry_type: CashEntryType,
        amount_rub: Decimal,
        settlement_date: date,
        effective_ts: datetime,
        ref_fill_id: UUID | None = None,
        note: str | None = None,
    ) -> CashPosting:
        posting = CashPosting(
            entry_id=self._next_id("cash", f"{entry_type.value}:{amount_rub}:{settlement_date}"),
            entry_type=entry_type,
            amount_rub=amount_rub,
            settlement_date=settlement_date,
            effective_ts=effective_ts,
            ref_fill_id=ref_fill_id,
            note=note,
        )
        self.cash_postings.append(posting)
        return posting

    def _next_id(self, kind: str, key: str) -> UUID:
        self._sequence += 1
        return deterministic_uuid("ledger", f"{self.account_id}:{self._sequence}:{kind}:{key}")
