from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from moex_agent.core.time import ensure_utc
from moex_agent.execution.corporate_actions import (
    CorporateActionError,
    DividendActionInput,
    lot_sizes_on_date,
    plan_dividend,
    settled_lots_for_record_date,
)

D = Decimal


def _action(**kw: object) -> DividendActionInput:
    base: dict[str, object] = {
        "instrument_uid": "uid-sber",
        "status": "ACTIVE",
        "record_date": date(2026, 7, 10),
        "last_buy_date": date(2026, 7, 9),
        "payment_date": date(2026, 7, 20),
        "amount_per_share": D("10"),
        "tax_rate": D("0.13"),
        "source": "test",
        "available_ts": ensure_utc(datetime(2026, 5, 1, 9, 0, tzinfo=UTC)),
    }
    base.update(kw)
    return DividendActionInput(**base)  # type: ignore[arg-type]


AS_OF = ensure_utc(datetime(2026, 7, 21, 12, 0, tzinfo=UTC))


def test_settled_lots_uses_settlement_date_not_minus_one() -> None:
    postings = [
        (date(2026, 7, 9), 10),
        (date(2026, 7, 10), 5),
        (date(2026, 7, 13), 7),
    ]
    assert settled_lots_for_record_date(postings, date(2026, 7, 10)) == 15
    assert settled_lots_for_record_date(postings, date(2026, 7, 9)) == 10


def test_lot_sizes_on_date_filters_valid_from() -> None:
    rows = [
        (ensure_utc(datetime(2026, 1, 1, tzinfo=UTC)), 10),
        (ensure_utc(datetime(2026, 7, 10, tzinfo=UTC)), 100),
    ]
    assert lot_sizes_on_date(rows, date(2026, 7, 9)) == [10]
    assert lot_sizes_on_date(rows, date(2026, 7, 10)) == [10, 100]
    assert lot_sizes_on_date(rows, date(2025, 12, 31)) == []


def test_plan_dividend_posts_net_and_is_idempotent() -> None:
    plan = plan_dividend(
        action_id=7,
        account_id="ACC1",
        action=_action(),
        settled_lots_at_record=10,
        lot_size_candidates=[10],
        existing_posting_amount_rub=None,
        as_of=AS_OF,
    )
    assert plan.disposition == "POST"
    assert plan.shares_eligible == 100 and plan.lot_size == 10
    assert plan.gross_amount_rub == D("1000.00")
    assert plan.net_amount_rub == D("870.00")
    assert plan.implied_withheld_tax_rub == D("130.00")
    assert plan.entry_id is not None

    again = plan_dividend(
        action_id=7,
        account_id="ACC1",
        action=_action(),
        settled_lots_at_record=10,
        lot_size_candidates=[10],
        existing_posting_amount_rub=plan.net_amount_rub,
        as_of=AS_OF,
    )
    assert again.disposition == "ALREADY_POSTED"
    assert again.entry_id == plan.entry_id

    with pytest.raises(CorporateActionError) as exc:
        plan_dividend(
            action_id=7,
            account_id="ACC1",
            action=_action(),
            settled_lots_at_record=10,
            lot_size_candidates=[10],
            existing_posting_amount_rub=D("800"),
            as_of=AS_OF,
        )
    assert exc.value.code == "DIVIDEND_ALREADY_POSTED_DIFFERENT_AMOUNT"


def test_plan_dividend_uses_explicit_net_per_share_and_rounds_once() -> None:
    plan = plan_dividend(
        action_id=8,
        account_id="ACC1",
        action=_action(amount_per_share=D("0.333"), amount_net_per_share=None, tax_rate=D("0.13")),
        settled_lots_at_record=1,
        lot_size_candidates=[3],
        existing_posting_amount_rub=None,
        as_of=AS_OF,
    )
    assert plan.gross_amount_rub == D("1.00")
    assert plan.net_amount_rub == D("0.87")

    explicit_net = plan_dividend(
        action_id=9,
        account_id="ACC1",
        action=_action(amount_per_share=D("10"), amount_net_per_share=D("8.7"), tax_rate=None),
        settled_lots_at_record=10,
        lot_size_candidates=[10],
        existing_posting_amount_rub=None,
        as_of=AS_OF,
    )
    assert explicit_net.net_amount_rub == D("870.00")
    assert explicit_net.implied_withheld_tax_rub == D("130.00")


def test_plan_dividend_fail_closed_and_skip_branches() -> None:
    with pytest.raises(CorporateActionError) as e1:
        plan_dividend(
            action_id=1,
            account_id="A",
            action=_action(tax_rate=None, amount_net_per_share=None),
            settled_lots_at_record=10,
            lot_size_candidates=[10],
            existing_posting_amount_rub=None,
            as_of=AS_OF,
        )
    assert e1.value.code == "DIVIDEND_NET_OR_TAX_RATE_MISSING"

    with pytest.raises(CorporateActionError) as e2:
        plan_dividend(
            action_id=1,
            account_id="A",
            action=_action(last_buy_date=date(2026, 7, 10)),
            settled_lots_at_record=10,
            lot_size_candidates=[10],
            existing_posting_amount_rub=None,
            as_of=AS_OF,
        )
    assert e2.value.code == "DIVIDEND_DATES_INCONSISTENT"

    with pytest.raises(CorporateActionError) as e3:
        plan_dividend(
            action_id=1,
            account_id="A",
            action=_action(record_date=None),
            settled_lots_at_record=10,
            lot_size_candidates=[10],
            existing_posting_amount_rub=None,
            as_of=AS_OF,
        )
    assert e3.value.code == "DIVIDEND_RECORD_DATE_MISSING"

    with pytest.raises(CorporateActionError) as e4:
        plan_dividend(
            action_id=1,
            account_id="A",
            action=_action(),
            settled_lots_at_record=10,
            lot_size_candidates=[],
            existing_posting_amount_rub=None,
            as_of=AS_OF,
        )
    assert e4.value.code == "LOT_SIZE_HISTORY_MISSING"

    est = plan_dividend(
        action_id=1,
        account_id="A",
        action=_action(status="ESTIMATED"),
        settled_lots_at_record=10,
        lot_size_candidates=[10],
        existing_posting_amount_rub=None,
        as_of=AS_OF,
    )
    assert est.disposition == "SKIP" and est.reason_code == "ESTIMATED_NOT_PAID"

    future_pay = plan_dividend(
        action_id=1,
        account_id="A",
        action=_action(payment_date=date(2026, 8, 1)),
        settled_lots_at_record=10,
        lot_size_candidates=[10],
        existing_posting_amount_rub=None,
        as_of=AS_OF,
    )
    assert future_pay.disposition == "SKIP" and future_pay.reason_code == "PAYMENT_DATE_IN_FUTURE"

    not_avail = plan_dividend(
        action_id=1,
        account_id="A",
        action=_action(available_ts=ensure_utc(datetime(2026, 8, 1, tzinfo=UTC))),
        settled_lots_at_record=10,
        lot_size_candidates=[10],
        existing_posting_amount_rub=None,
        as_of=AS_OF,
    )
    assert not_avail.disposition == "SKIP" and not_avail.reason_code == "NOT_AVAILABLE_YET_PIT"

    zero_pos = plan_dividend(
        action_id=1,
        account_id="A",
        action=_action(),
        settled_lots_at_record=0,
        lot_size_candidates=[10],
        existing_posting_amount_rub=None,
        as_of=AS_OF,
    )
    assert zero_pos.disposition == "SKIP" and zero_pos.reason_code == "NO_POSITION_ON_RECORD_DATE"


def test_plan_dividend_reversal_appends_offset() -> None:
    rev = plan_dividend(
        action_id=5,
        account_id="ACC1",
        action=_action(status="CANCELLED"),
        settled_lots_at_record=10,
        lot_size_candidates=[10],
        existing_posting_amount_rub=D("870.00"),
        as_of=AS_OF,
    )
    assert rev.disposition == "REVERSE"
    assert rev.net_amount_rub == D("-870.00")
    assert rev.entry_id is not None

    noop = plan_dividend(
        action_id=5,
        account_id="ACC1",
        action=_action(status="CANCELLED"),
        settled_lots_at_record=10,
        lot_size_candidates=[],
        existing_posting_amount_rub=None,
        as_of=AS_OF,
    )
    assert noop.disposition == "SKIP" and noop.reason_code == "CANCELLED_NO_PRIOR_POSTING"
