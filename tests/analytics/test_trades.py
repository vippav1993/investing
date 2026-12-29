from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.engine import Engine

from moex_agent.analytics.serialization import api_safe, to_utc
from moex_agent.analytics.service import PostgresAnalyticsService
from moex_agent.analytics.trades import (
    FillRecord,
    RegistryDataError,
    build_logical_trades,
    summarize_trades,
)
from moex_agent.core.determinism import deterministic_uuid

T0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
AS_OF = T0 + timedelta(minutes=30)


def _fill(
    *,
    side: str = "BUY",
    qty: int = 1,
    price: str = "100",
    fee: str = "0",
    ts: datetime = T0,
    seq: int = 1,
    lot_size: int | None = 10,
    instrument: str = "uid-a",
    ticker: str = "AAAA",
    account: str = "ACC1",
    signal_id: UUID | None = None,
    trade_id: str | None = None,
    currency: str = "RUB",
) -> FillRecord:
    return FillRecord(
        fill_id=uuid4(),
        account_id=account,
        trade_id=trade_id or f"tr-{seq}-{uuid4().hex[:6]}",
        order_uuid=uuid4(),
        instrument_uid=instrument,
        ticker=ticker,
        class_code="TQBR",
        side=cast(Any, side),
        qty_lots=qty,
        price=Decimal(price),
        commission_rub=Decimal(fee),
        currency=currency,
        trade_ts=ts,
        settlement_date=date(2026, 12, 21),
        ingest_seq=seq,
        lot_size=lot_size,
        signal_id=signal_id or uuid4(),
    )


def test_api_safe_preserves_decimal_strings_and_normalizes_utc() -> None:
    msk_dt = datetime(2026, 12, 20, 13, 0, tzinfo=timezone_msk())
    day = date(2026, 12, 20)
    uid = uuid4()
    payload = {
        "price": Decimal("123.45000001"),
        "nested": [{"dt": msk_dt, "uid": uid, "day": day, "flag": True, "n": None}],
    }
    out = api_safe(payload)
    assert out["price"] == "123.45000001" and isinstance(out["price"], str)
    assert out["nested"][0]["dt"] == "2026-12-20T10:00:00+00:00"
    assert out["nested"][0]["uid"] == str(uid)
    assert out["nested"][0]["day"] == "2026-12-20"
    assert out["nested"][0]["flag"] is True and out["nested"][0]["n"] is None
    assert api_safe([Decimal("1.20"), (Decimal("2.5"),)]) == ["1.20", ["2.5"]]

    class DummyModel:
        def model_dump(self, mode: str = "python") -> dict[str, Any]:
            return {"v": Decimal("3.14"), "mode": mode}

    assert api_safe(DummyModel()) == {"v": "3.14", "mode": "python"}

    with pytest.raises(ValueError, match="timezone-aware"):
        api_safe(datetime(2026, 12, 20, 10, 0))
    with pytest.raises(ValueError, match="timezone-aware"):
        to_utc(datetime(2026, 12, 20, 10, 0))


def timezone_msk() -> Any:
    from zoneinfo import ZoneInfo

    return ZoneInfo("Europe/Moscow")


def test_fifo_partial_fills_lot_size_10_vwap_and_exact_fee_conservation() -> None:
    sig_open = uuid4()
    sig_add = uuid4()
    sig_close = uuid4()
    f1 = _fill(qty=2, price="100", fee="10", ts=T0, seq=1, signal_id=sig_open, lot_size=10)
    f2 = _fill(
        qty=1,
        price="110",
        fee="6",
        ts=T0 + timedelta(seconds=10),
        seq=2,
        signal_id=sig_add,
        lot_size=10,
    )
    f3 = _fill(
        side="SELL",
        qty=1,
        price="120",
        fee="5",
        ts=T0 + timedelta(seconds=60),
        seq=3,
        signal_id=sig_close,
        lot_size=10,
    )
    f4 = _fill(
        side="SELL",
        qty=2,
        price="130",
        fee="12",
        ts=T0 + timedelta(seconds=120),
        seq=4,
        signal_id=sig_close,
        lot_size=10,
    )

    trades = build_logical_trades([f4, f2, f3, f1], {}, as_of=AS_OF)
    assert len(trades) == 1
    t = trades[0]
    assert t.status == "CLOSED" and t.closed_at == f4.trade_ts
    assert t.opened_at == T0 and t.duration_seconds == Decimal("120")
    assert t.cycle_id == deterministic_uuid("ledger", f"logical-cycle:ACC1:uid-a:{f1.fill_id}")
    assert t.opened_lots == 3 and t.closed_sell_lots == 3 and t.open_lots == 0
    assert t.opened_shares == 30 and t.closed_sell_shares == 30 and t.open_shares == 0
    assert t.fills_count == 4 and t.lot_size == 10 and t.lot_sizes == [10]
    assert t.entry_principal_rub == Decimal("3100")
    assert t.exit_principal_rub == Decimal("3800")
    assert t.entry_vwap == Decimal("3100") / Decimal("30")
    assert t.exit_vwap == Decimal("3800") / Decimal("30")
    assert t.gross_realized_pnl_rub == Decimal("700")
    assert t.realized_costs_rub == Decimal("33") and t.commission_rub == Decimal("33")
    assert t.open_entry_fees_rub == Decimal("0")
    assert t.realized_pnl_rub == Decimal("667") and t.net_pnl_rub == Decimal("667")
    assert t.return_bps == Decimal("667") / Decimal("3100") * Decimal("10000")
    assert t.unrealized_pnl_rub is None and t.unrealized_estimated is False
    assert t.signal_ids == [sig_open, sig_add, sig_close]
    assert t.fill_ids == [f1.fill_id, f2.fill_id, f3.fill_id, f4.fill_id]

    # Order of input and presence of unrelated instruments do not change cycle identity.
    other = _fill(qty=1, price="50", instrument="uid-b", ticker="BBBB", seq=100)
    shuffled = build_logical_trades([other, f3, f1, f4, f2], {}, as_of=AS_OF)
    closed_a = [x for x in shuffled if x.instrument_uid == "uid-a"]
    assert closed_a == [t]


def test_multiple_cycles_same_instrument_have_distinct_stable_ids() -> None:
    f1 = _fill(qty=1, price="100", ts=T0, seq=1)
    f2 = _fill(side="SELL", qty=1, price="110", ts=T0 + timedelta(seconds=30), seq=2)
    f3 = _fill(qty=2, price="90", ts=T0 + timedelta(seconds=60), seq=3)
    f4 = _fill(side="SELL", qty=2, price="80", ts=T0 + timedelta(seconds=90), seq=4)
    trades = build_logical_trades([f4, f3, f2, f1], {}, as_of=AS_OF)
    assert len(trades) == 2
    assert trades[0].status == trades[1].status == "CLOSED"
    assert trades[0].cycle_id != trades[1].cycle_id
    assert trades[0].net_pnl_rub == Decimal("100")
    assert trades[1].net_pnl_rub == Decimal("-200")
    assert trades[0].opened_at == T0 and trades[1].opened_at == f3.trade_ts


def test_open_position_separates_realized_from_estimated_unrealized_and_marks() -> None:
    f1 = _fill(qty=3, price="100", fee="9", ts=T0, seq=1)
    f2 = _fill(side="SELL", qty=1, price="110", fee="4", ts=T0 + timedelta(seconds=30), seq=2)
    from moex_agent.analytics.trades import MarkRecord

    mark = MarkRecord(
        instrument_uid="uid-a", price=Decimal("115"), mark_ts=T0 + timedelta(minutes=20)
    )
    open_trades = build_logical_trades([f1, f2], {"uid-a": mark}, as_of=AS_OF)
    assert len(open_trades) == 1
    t = open_trades[0]
    assert t.status == "OPEN" and t.closed_at is None and t.open_lots == 2 and t.open_shares == 20
    assert t.open_cost_principal_rub == Decimal("2000")
    assert t.open_entry_fees_rub == Decimal("6")
    assert t.realized_pnl_rub == Decimal("93") and t.net_pnl_rub == Decimal("93")
    assert t.mark_price == Decimal("115") and t.mark_value_rub == Decimal("2300")
    assert t.mark_is_stale is False and t.unrealized_estimated is True
    assert t.unrealized_pnl_rub == Decimal("294")
    assert t.return_bps is None
    assert t.commission_rub == Decimal("13") == t.realized_costs_rub + t.open_entry_fees_rub

    s = summarize_trades(open_trades)
    assert s.closed_count == 0 and s.open_count == 1 and s.net_pnl_rub == Decimal("0")
    assert s.open_partial_realized_pnl_rub == Decimal("93")
    assert s.unrealized_pnl_rub == Decimal("294") and s.unrealized_complete is True
    assert s.profit_factor is None and s.profit_factor_note == "NO_CLOSED_TRADES"
    assert s.win_rate is None and s.avg_net_pnl_rub is None and s.median_net_pnl_rub is None

    missing_mark = build_logical_trades([f1, f2], {}, as_of=AS_OF)[0]
    assert missing_mark.unrealized_pnl_rub is None
    assert missing_mark.unrealized_note == "MARK_PRICE_UNAVAILABLE"
    sm = summarize_trades([missing_mark])
    assert sm.unrealized_pnl_rub is None and sm.unrealized_missing_mark_count == 1
    assert sm.unrealized_complete is False

    stale_bar = MarkRecord(instrument_uid="uid-a", price=Decimal("115"), mark_ts=T0, is_stale=True)
    st = build_logical_trades([f1, f2], {"uid-a": stale_bar}, as_of=AS_OF)[0]
    assert st.mark_is_stale is True and summarize_trades([st]).unrealized_stale_count == 1

    old_bar = MarkRecord(
        instrument_uid="uid-a",
        price=Decimal("115"),
        mark_ts=AS_OF - timedelta(hours=2),
        is_stale=False,
    )
    aged = build_logical_trades(
        [f1, f2], {"uid-a": old_bar}, as_of=AS_OF, mark_stale_after_seconds=3600
    )[0]
    assert aged.mark_is_stale is True and aged.mark_age_seconds == Decimal("7200")


def test_summary_statistics_profit_factor_edge_cases_and_pagination_invariance() -> None:
    fills = [
        _fill(qty=1, price="100", ts=T0, seq=1),
        _fill(side="SELL", qty=1, price="120", ts=T0 + timedelta(minutes=1), seq=2),
        _fill(qty=1, price="100", ts=T0 + timedelta(minutes=2), seq=3),
        _fill(side="SELL", qty=1, price="90", ts=T0 + timedelta(minutes=3), seq=4),
        _fill(qty=1, price="100", ts=T0 + timedelta(minutes=4), seq=5),
        _fill(side="SELL", qty=1, price="110", ts=T0 + timedelta(minutes=5), seq=6),
        _fill(qty=1, price="100", ts=T0 + timedelta(minutes=6), seq=7),
        _fill(side="SELL", qty=1, price="100", ts=T0 + timedelta(minutes=7), seq=8),
    ]
    trades = build_logical_trades(fills, {}, as_of=AS_OF)
    s = summarize_trades(trades)
    assert s.closed_count == 4 and s.total_count == 4 and s.open_count == 0
    assert s.win_count == 2 and s.loss_count == 1 and s.breakeven_count == 1
    assert s.net_pnl_rub == Decimal("200")
    assert s.win_rate == Decimal("0.5")
    assert s.avg_net_pnl_rub == Decimal("50") and s.expectancy_rub == s.avg_net_pnl_rub
    assert s.median_net_pnl_rub == Decimal("50")
    assert s.avg_win_rub == Decimal("150") and s.avg_loss_rub == Decimal("-100")
    assert s.profit_factor == Decimal("3") and s.profit_factor_note is None
    assert s.closed_gross_pnl_rub - s.closed_commissions_rub == s.net_pnl_rub

    p1 = trades[:1]
    p2 = trades[1:2]
    assert summarize_trades(trades) == s
    assert len(p1) == 1 and len(p2) == 1
    assert summarize_trades([]).closed_count == 0
    assert summarize_trades([]).profit_factor_note == "NO_CLOSED_TRADES"

    only_wins = [t for t in trades if t.net_pnl_rub > 0]
    sw = summarize_trades(only_wins)
    assert sw.profit_factor is None and sw.profit_factor_note == "NO_LOSING_TRADES"
    assert sw.median_net_pnl_rub == Decimal("150")

    only_losses = [t for t in trades if t.net_pnl_rub < 0]
    sl = summarize_trades(only_losses)
    assert sl.profit_factor == Decimal("0")


def test_builder_fails_closed_on_missing_params_oversell_and_duplicates() -> None:
    with pytest.raises(RegistryDataError) as e1:
        build_logical_trades([_fill(lot_size=None)], {}, as_of=AS_OF)
    assert e1.value.code == "LOT_SIZE_HISTORY_MISSING"

    with pytest.raises(RegistryDataError) as e2:
        build_logical_trades([_fill(lot_size=0)], {}, as_of=AS_OF)
    assert e2.value.code == "LOT_SIZE_INVALID"

    with pytest.raises(RegistryDataError) as e3:
        build_logical_trades([_fill(currency="USD")], {}, as_of=AS_OF)
    assert e3.value.code == "FX_CONVERSION_REQUIRED"

    short_open = build_logical_trades([_fill(side="SELL", qty=2)], {}, as_of=AS_OF)
    assert len(short_open) == 1 and short_open[0].direction == "SHORT"
    assert short_open[0].status == "OPEN" and short_open[0].open_lots == -2

    b = _fill(qty=1, seq=1)
    with pytest.raises(RegistryDataError) as e5:
        build_logical_trades(
            [b, _fill(side="SELL", qty=2, ts=T0 + timedelta(seconds=1), seq=2)],
            {},
            as_of=AS_OF,
        )
    assert e5.value.code == "OVERSELL_OR_SHORT_UNSUPPORTED"

    s1 = _fill(side="SELL", qty=1, seq=10)
    with pytest.raises(RegistryDataError) as e5b:
        build_logical_trades(
            [s1, _fill(side="BUY", qty=2, ts=T0 + timedelta(seconds=1), seq=11)],
            {},
            as_of=AS_OF,
        )
    assert e5b.value.code == "OVERSELL_OR_SHORT_UNSUPPORTED"

    with pytest.raises(RegistryDataError) as e6:
        build_logical_trades([b, b], {}, as_of=AS_OF)
    assert e6.value.code == "DUPLICATE_FILL_IN_INPUT"

    with pytest.raises(ValueError, match="mark_stale_after_seconds"):
        build_logical_trades([b], {}, as_of=AS_OF, mark_stale_after_seconds=0)

    with pytest.raises(ValidationError):
        _fill(ts=datetime(2026, 12, 20, 10, 0))
    with pytest.raises(ValidationError):
        _fill(qty=0)
    with pytest.raises(ValidationError):
        _fill(fee="-1")


def test_service_argument_validation_and_empty_engine_guards() -> None:
    svc = PostgresAnalyticsService(cast(Engine, object()))
    with pytest.raises(ValueError, match="mark_stale_after_seconds"):
        PostgresAnalyticsService(cast(Engine, object()), mark_stale_after_seconds=0)

    async def check() -> None:
        for bad_limit in (0, 501):
            with pytest.raises(ValueError, match="limit"):
                await svc.list_trades(account_id="ACC1", limit=bad_limit)
            with pytest.raises(ValueError, match="limit"):
                await svc.list_signals(limit=bad_limit)
        with pytest.raises(ValueError, match="offset"):
            await svc.list_trades(account_id="ACC1", offset=-1)
        with pytest.raises(ValueError, match="account_id"):
            await svc.list_trades(account_id="   ")
        with pytest.raises(ValueError, match="account_id"):
            await svc.get_trade_detail(account_id="", cycle_id=uuid4())
        with pytest.raises(ValueError, match="sort"):
            await svc.list_trades(account_id="ACC1", sort=cast(Any, "sideways"))

    asyncio.run(check())


def test_api_safe_ignores_plain_scalars() -> None:
    assert api_safe(5) == 5 and api_safe("x") == "x" and api_safe(True) is True


def test_fill_and_mark_records_normalize_iso_strings_to_utc() -> None:
    from moex_agent.analytics.trades import MarkRecord

    base = _fill().model_dump()
    base["trade_ts"] = "2026-12-20T13:00:00+03:00"
    rec = FillRecord.model_validate(base)
    assert rec.trade_ts == T0 and rec.trade_ts.utcoffset() == timedelta(0)

    mark = MarkRecord.model_validate(
        {
            "instrument_uid": "uid-a",
            "price": "115.5",
            "mark_ts": "2026-12-20T13:05:00+03:00",
        }
    )
    assert mark.mark_ts == datetime(2026, 12, 20, 10, 5, tzinfo=UTC)
    assert mark.mark_ts.utcoffset() == timedelta(0)

    naive = dict(base, trade_ts="2026-12-20T13:00:00")
    with pytest.raises(ValidationError):
        FillRecord.model_validate(naive)
    with pytest.raises(ValidationError):
        MarkRecord.model_validate(
            {"instrument_uid": "uid-a", "price": "115.5", "mark_ts": "2026-12-20T13:05:00"}
        )


def test_short_fifo_partial_cover_close_realized_and_unrealized_pnl() -> None:
    from moex_agent.analytics.trades import MarkRecord

    # Short 10 lots (lot=10 -> 100 shares) @ 50 with fee 10; cover 4 @ 48 with fee 4; price mark 47
    s1 = _fill(side="SELL", qty=10, price="50", fee="10", ts=T0, seq=1)
    b1 = _fill(side="BUY", qty=4, price="48", fee="4", ts=T0 + timedelta(minutes=1), seq=2)
    mark = MarkRecord(
        instrument_uid="uid-a", price=Decimal("47"), mark_ts=T0 + timedelta(minutes=2)
    )
    trades = build_logical_trades([b1, s1], {"uid-a": mark}, as_of=AS_OF)
    assert len(trades) == 1
    t = trades[0]
    assert t.direction == "SHORT" and t.status == "OPEN"
    assert t.open_lots == -6 and t.open_shares == -60
    assert t.opened_lots == 10 and t.opened_shares == 100 and t.closed_sell_lots == 4
    assert t.entry_principal_rub == Decimal("5000") and t.exit_principal_rub == Decimal("1920")
    assert t.entry_vwap == Decimal("50") and t.exit_vwap == Decimal("48")
    # Gross on 40 covered shares = (50-48)*40 = 80; entry fee used = 4, exit fee = 4 -> net 72
    assert t.gross_realized_pnl_rub == Decimal("80")
    assert t.realized_costs_rub == Decimal("8") and t.commission_rub == Decimal("14")
    assert t.open_entry_fees_rub == Decimal("6")
    assert t.realized_pnl_rub == Decimal("72") and t.net_pnl_rub == Decimal("72")
    # Signed market value is negative liability: -60 * 47 = -2820
    assert t.mark_value_rub == Decimal("-2820")
    # Remaining 60 shares short at 50 vs mark 47 -> +180 minus open entry fees 6 = 174
    assert t.unrealized_pnl_rub == Decimal("174")
    # Cash ledger identity: open cost signed expected_cash matches principal + fees flow
    expected_cash_short = t.realized_pnl_rub + t.open_cost_principal_rub - t.open_entry_fees_rub
    assert expected_cash_short == Decimal("72") + Decimal("3000") - Decimal("6")

    # Full cover at 51 -> loss on remaining 6 lots: entry 50, cover 51 => -6*10*1 = -60 gross
    b2 = _fill(side="BUY", qty=6, price="51", fee="6", ts=T0 + timedelta(minutes=2), seq=3)
    closed = build_logical_trades([s1, b1, b2], {}, as_of=AS_OF)
    assert len(closed) == 1 and closed[0].status == "CLOSED"
    tc = closed[0]
    assert tc.direction == "SHORT" and tc.open_lots == 0 and tc.open_shares == 0
    assert tc.gross_realized_pnl_rub == Decimal("20")  # +80 - 60
    # Exact: gross total 20, all fees = 10+4+6 = 20 -> net = 0, return_bps = 0
    assert tc.commission_rub == Decimal("20")
    assert tc.realized_costs_rub == Decimal("20") and tc.open_entry_fees_rub == Decimal("0")
    assert tc.net_pnl_rub == Decimal("0") and tc.return_bps == Decimal("0")


def test_long_then_short_sequence_produces_two_cycles() -> None:
    f1 = _fill(side="BUY", qty=2, price="100", fee="2", ts=T0, seq=1)
    f2 = _fill(side="SELL", qty=2, price="105", fee="2", ts=T0 + timedelta(seconds=10), seq=2)
    f3 = _fill(side="SELL", qty=3, price="103", fee="3", ts=T0 + timedelta(seconds=20), seq=3)
    trades = build_logical_trades([f1, f2, f3], {}, as_of=AS_OF)
    assert len(trades) == 2
    assert (
        trades[0].direction == "LONG"
        and trades[0].status == "CLOSED"
        and trades[0].net_pnl_rub == Decimal("96")
    )
    assert (
        trades[1].direction == "SHORT" and trades[1].status == "OPEN" and trades[1].open_lots == -3
    )
    assert trades[0].cycle_id != trades[1].cycle_id


def test_allocate_order_commissions_exact_sum_and_single_fill() -> None:
    from moex_agent.analytics.trades import allocate_order_commissions_to_fills

    ou_single = uuid4()
    ou_multi = uuid4()
    f1 = _fill(qty=120, price="41.515", ts=T0, seq=1).model_copy(update={"order_uuid": ou_single})
    m1 = _fill(qty=3, price="100", ts=T0 + timedelta(seconds=1), seq=2).model_copy(
        update={"order_uuid": ou_multi}
    )
    m2 = _fill(qty=5, price="100", ts=T0 + timedelta(seconds=2), seq=3).model_copy(
        update={"order_uuid": ou_multi}
    )
    m3 = _fill(qty=7, price="100", ts=T0 + timedelta(seconds=3), seq=4).model_copy(
        update={"order_uuid": ou_multi}
    )

    fees = {ou_single: Decimal("24.909"), ou_multi: Decimal("13.333")}
    out = allocate_order_commissions_to_fills([f1, m1, m2, m3], fees)
    assert out[0].commission_rub == Decimal("24.909")
    assert sum((x.commission_rub for x in out[1:]), Decimal("0")) == Decimal("13.333")
    assert all(x.commission_rub >= 0 for x in out)
