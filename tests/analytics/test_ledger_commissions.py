from __future__ import annotations

from decimal import Decimal

from moex_agent.analytics.ledger_commissions import (
    allocate_order_commission_to_fills,
    order_uuid_from_note,
)


def test_order_uuid_from_note_formats() -> None:
    assert order_uuid_from_note("order_stream_exec_comm:abc-123") == "abc-123"
    assert order_uuid_from_note(None) is None
    assert order_uuid_from_note("other_note:abc") is None
    assert order_uuid_from_note("order_stream_exec_comm:") is None


def test_allocate_order_commission_pro_rata_and_exact_sum() -> None:
    fills = [
        {
            "order_uuid": "o1",
            "instrument_uid": "u1",
            "price": "10",
            "qty_lots": "10",
            "commission_rub": "0",
        },
        {
            "order_uuid": "o1",
            "instrument_uid": "u1",
            "price": "20",
            "qty_lots": "10",
            "commission_rub": "0",
        },
        {
            "order_uuid": "o2",
            "instrument_uid": "u2",
            "price": "5",
            "qty_lots": "3",
            "commission_rub": "1.5",
        },
    ]
    out = allocate_order_commission_to_fills(fills, {"o1": Decimal("1.2345678")})
    # Inputs not mutated
    assert fills[0]["commission_rub"] == "0"
    c0 = Decimal(str(out[0]["commission_rub"]))
    c1 = Decimal(str(out[1]["commission_rub"]))
    # Notional ratio 100:200 -> 1/3 vs 2/3
    assert c0 < c1
    assert (c0 + c1).quantize(Decimal("0.000001")) == Decimal("1.234568")
    # Untouched order keeps its own commission_rub
    assert Decimal(str(out[2]["commission_rub"])) == Decimal("1.5")


def test_allocate_zero_ledger_commission_sets_zero() -> None:
    fills = [
        {
            "order_uuid": "o1",
            "instrument_uid": "u1",
            "price": "100",
            "qty_lots": "2",
            "commission_rub": "5",
        },
    ]
    out = allocate_order_commission_to_fills(fills, {"o1": Decimal("0")})
    assert Decimal(str(out[0]["commission_rub"])) == Decimal("0")
