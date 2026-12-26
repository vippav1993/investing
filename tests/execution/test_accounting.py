from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from moex_agent.core.enums import OrderSide
from moex_agent.core.messages import FillEvent
from moex_agent.execution.accounting import AccountLedger, LedgerError
from moex_agent.execution.costs import trader_tariff

T0 = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
D0 = date(2026, 12, 25)


def fill(
    trade_id: str,
    side: OrderSide,
    lots: int,
    price: str,
    *,
    commission: str = "1",
    days: int = 0,
    account: str = "ACC",
) -> FillEvent:
    ts = T0 + timedelta(days=days)
    return FillEvent(
        account_id=account,
        trade_id=trade_id,
        order_uuid=UUID(int=1),
        instrument_uid="uid-1",
        side=side,
        qty_lots=lots,
        price=Decimal(price),
        commission_rub=Decimal(commission),
        trade_ts=ts,
        settlement_date=D0 + timedelta(days=days),
        recv_ts=ts,
        mono_ns=1,
        stream_id="fills",
        trace_id="trace-accounting",
    )


def ledger(cash: str = "10000") -> AccountLedger:
    return AccountLedger(
        account_id="ACC",
        initial_cash_rub=Decimal(cash),
        initial_settlement_date=D0,
        initial_effective_ts=T0,
    )


def test_fills_fifo_commissions_dedup_and_logical_trade() -> None:
    book = ledger()
    b1 = book.apply_fill(
        fill("b1", OrderSide.BUY, 10, "100", commission="3"), lot_size=1, ticker="SBER"
    )
    b2 = book.apply_fill(
        fill("b2", OrderSide.BUY, 10, "110", commission="3"), lot_size=1, ticker="SBER"
    )
    assert b1.position_lots_after == 10 and b2.position_lots_after == 20
    duplicate = book.apply_fill(
        fill("b1", OrderSide.BUY, 10, "100", commission="3"), lot_size=1, ticker="SBER"
    )
    assert duplicate.duplicate and book.position_lots("uid-1") == 20
    book.apply_dividend(
        instrument_uid="uid-1",
        net_amount_rub=Decimal("20"),
        payment_date=date(2026, 12, 30),
        effective_ts=T0 + timedelta(days=2),
    )
    partial = book.apply_fill(
        fill("s1", OrderSide.SELL, 5, "120", commission="2", days=3), lot_size=1, ticker="SBER"
    )
    assert partial.realized_pnl_delta_rub == Decimal("98.00")
    last = book.apply_fill(
        fill("s2", OrderSide.SELL, 15, "120", commission="5", days=4), lot_size=1, ticker="SBER"
    )
    assert last.cycle_closed and book.position_lots("uid-1") == 0
    assert len(book.closed_trades) == 1
    trade = book.closed_trades[0]
    assert trade.qty_lots == 20
    assert trade.entry_vwap == Decimal(105)
    assert trade.exit_vwap == Decimal(120)
    assert trade.trading_costs_rub == Decimal(13)
    assert trade.dividends_rub == Decimal(20)
    assert trade.net_pnl_rub == Decimal(307)
    assert (
        book.apply_dividend(
            instrument_uid="uid-1",
            net_amount_rub=Decimal(100),
            payment_date=D0,
            effective_ts=T0,
            cancelled=True,
        )
        is False
    )
    assert sum(
        p.amount_rub for p in book.cash_postings if p.entry_type.value == "DIVIDEND"
    ) == Decimal(20)


def test_t_plus_one_and_external_flows_do_not_distort_unit_nav() -> None:
    book = ledger("1000")
    buy = book.apply_fill(
        fill("b", OrderSide.BUY, 5, "100", commission="0"), lot_size=1, ticker="SBER"
    )
    assert buy.position_lots_after == 5
    assert book.settled_position_lots("uid-1", settlement_cutoff=D0, at=T0) == 5
    assert book.settled_position_lots("uid-1", settlement_cutoff=D0 - timedelta(days=1), at=T0) == 0
    assert book.free_cash_rub(
        settlement_cutoff=D0, at=T0, active_reserved_rub=Decimal(100)
    ) == Decimal(400)
    before_dd = book.max_drawdown()
    flow_ts = T0 + timedelta(days=1)
    unit_before_flow = book.nav(at=flow_ts, marks={"uid-1": Decimal("120")}) / book.units
    book.apply_external_cash_flow(
        amount_rub=Decimal("500"),
        settlement_date=D0 + timedelta(days=1),
        effective_ts=flow_ts,
        marks={"uid-1": Decimal("120")},
    )
    assert book.unit_price(at=flow_ts) == pytest.approx(unit_before_flow)
    book.mark_to_market(at=flow_ts + timedelta(hours=1), marks={"uid-1": Decimal("120")})
    price_after_flow = book.unit_price(at=flow_ts + timedelta(hours=1))
    book.apply_external_cash_flow(
        amount_rub=Decimal("-200"),
        settlement_date=D0 + timedelta(days=1),
        effective_ts=flow_ts + timedelta(hours=2),
        marks={"uid-1": Decimal("120")},
    )
    price_after_withdrawal = book.unit_price(at=flow_ts + timedelta(hours=2))
    assert price_after_withdrawal == pytest.approx(price_after_flow)
    assert before_dd == book.max_drawdown()


@given(
    initial=st.integers(min_value=1000, max_value=1_000_000),
    flows=st.lists(
        st.tuples(
            st.booleans(),
            st.integers(min_value=1, max_value=1_000_000),
        ),
        max_size=12,
    ),
)
@settings(derandomize=True, deadline=None)
def test_unit_price_and_drawdown_invariant_to_external_flows(
    initial: int, flows: list[tuple[bool, int]]
) -> None:
    book = ledger(str(initial))
    for idx, (is_deposit, magnitude) in enumerate(flows, start=1):
        before = book.nav(at=T0 + timedelta(hours=idx - 1), marks={})
        unit_before = before / book.units if book.units else book.initial_unit_price
        amount = (
            Decimal(magnitude) if is_deposit else -min(Decimal(magnitude), before * Decimal("0.2"))
        )
        if amount == 0:
            continue
        book.apply_external_cash_flow(
            amount_rub=amount,
            settlement_date=D0,
            effective_ts=T0 + timedelta(hours=idx),
            marks={},
        )
        after = book.nav(at=T0 + timedelta(hours=idx), marks={})
        unit_after = after / book.units
        assert unit_after == pytest.approx(unit_before)
        assert book.units > 0
    assert book.max_drawdown() == 0


def test_monthly_fee_once_tax_separation_and_validation() -> None:
    book = ledger()
    profile = trader_tariff()
    assert book.apply_monthly_fee(
        profile,
        month="2026-12",
        account_balance_rub=Decimal(100000),
        had_operations=True,
        settlement_date=D0,
        effective_ts=T0,
    )
    assert not book.apply_monthly_fee(
        profile,
        month="2026-12",
        account_balance_rub=Decimal(100000),
        had_operations=True,
        settlement_date=D0,
        effective_ts=T0,
    )
    book.apply_tax(
        instrument_uid=None,
        tax_amount_rub=Decimal("13"),
        settlement_date=D0,
        effective_ts=T0,
    )
    assert book.unallocated_taxes_rub == Decimal(13)
    with pytest.raises(LedgerError):
        book.apply_fill(fill("x", OrderSide.SELL, 1, "100"), lot_size=1, ticker="SBER")
    with pytest.raises(LedgerError):
        book.apply_external_cash_flow(
            amount_rub=Decimal(0),
            settlement_date=D0,
            effective_ts=T0,
        )
    with pytest.raises(LedgerError):
        book.apply_tax(
            instrument_uid=None, tax_amount_rub=Decimal(0), settlement_date=D0, effective_ts=T0
        )
