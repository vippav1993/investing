from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st

from moex_agent.core.enums import (
    AssetType,
    OrderSide,
    OrderStatus,
    OrderTypeKind,
    PriceKind,
    SessionProfileName,
    TimeInForceKind,
)
from moex_agent.core.messages import FillEvent, OrderIntent, QuoteEvent
from moex_agent.execution.paper import PaperExecutionAdapter, PaperOrderNotFoundError
from moex_agent.execution.policy import (
    TINVEST_ORDER_TYPE_NAME,
    TINVEST_PRICE_TYPE_NAME,
    TINVEST_TIME_IN_FORCE_NAME,
    ExecutionPolicyError,
    build_compliant_limit_price,
    check_order_execution_constraints,
    quantize_price_to_tick,
)
from moex_agent.execution.retry_policy import (
    TRADING_POST_METHODS,
    classify_retry,
    post_result_requires_submission_unknown,
)
from moex_agent.oms.state_machine import InvalidOrderTransitionError, OverfillError

T0 = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)


def make_intent(**kw: object) -> OrderIntent:
    d: dict[str, object] = {
        "intent_id": "11111111-1111-1111-1111-111111111111",
        "idempotency_key": "22222222-2222-2222-2222-222222222222",
        "signal_id": "33333333-3333-3333-3333-333333333333",
        "trace_id": "abcdef1234567890",
        "account_id": "ACC-PAPER",
        "instrument_uid": "uid-paper-1",
        "ticker": "SBER",
        "class_code": "TQBR",
        "asset_type": AssetType.EQUITY,
        "side": OrderSide.BUY,
        "qty_lots": 10,
        "limit_price": Decimal("300.00"),
        "created_at": T0,
        "expires_at": T0 + timedelta(seconds=60),
    }
    d.update(kw)
    return OrderIntent.model_validate(d)


def _expect_policy(fn, code: str) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ExecutionPolicyError) as ei:
        fn()
    assert ei.value.code == code


def test_proto_mapping_tables_exact_and_complete() -> None:
    assert set(TINVEST_TIME_IN_FORCE_NAME) == set(TimeInForceKind)
    assert TINVEST_TIME_IN_FORCE_NAME[TimeInForceKind.IOC] == "TIME_IN_FORCE_FILL_AND_KILL"
    assert TINVEST_TIME_IN_FORCE_NAME[TimeInForceKind.FOK] == "TIME_IN_FORCE_FILL_OR_KILL"
    assert TINVEST_ORDER_TYPE_NAME == {
        OrderTypeKind.LIMIT: "ORDER_TYPE_LIMIT",
        OrderTypeKind.MARKET: "ORDER_TYPE_MARKET",
        OrderTypeKind.BESTPRICE: "ORDER_TYPE_BESTPRICE",
    }
    assert TINVEST_PRICE_TYPE_NAME == {
        PriceKind.CURRENCY: "PRICE_TYPE_CURRENCY",
        PriceKind.POINT: "PRICE_TYPE_POINT",
    }


def test_price_rounding_examples_and_bounds() -> None:
    with pytest.raises(ExecutionPolicyError) as e1:
        quantize_price_to_tick(Decimal("0"), Decimal("0.01"), "ROUND_FLOOR")
    assert e1.value.code == "PRICE_TICK_NON_POSITIVE"

    assert build_compliant_limit_price(
        desired_price=Decimal("100.08"),
        tick=Decimal("0.01"),
        side=OrderSide.BUY,
        max_entry_price=Decimal("100.055"),
    ) == Decimal("100.05")
    assert build_compliant_limit_price(
        desired_price=Decimal("99.991"),
        tick=Decimal("0.01"),
        side=OrderSide.SELL,
        min_entry_price=Decimal("99.995"),
    ) == Decimal("100.00")
    _expect_policy(
        lambda: build_compliant_limit_price(
            desired_price=Decimal("0.005"), tick=Decimal("0.01"), side=OrderSide.BUY
        ),
        "PRICE_BELOW_TICK",
    )
    assert build_compliant_limit_price(
        desired_price=Decimal("500"),
        tick=Decimal("0.5"),
        side=OrderSide.BUY,
        max_entry_price=Decimal("101.2"),
    ) == Decimal("101.0")
    assert build_compliant_limit_price(
        desired_price=Decimal("100"),
        tick=Decimal("0.5"),
        side=OrderSide.SELL,
        min_entry_price=Decimal("101.2"),
    ) == Decimal("101.5")


MILLI_DEC = st.integers(min_value=1, max_value=10_000_000).map(lambda v: Decimal(v).scaleb(-3))
CENT_TICK = st.integers(min_value=1, max_value=100).map(lambda v: Decimal(v).scaleb(-2))


@given(
    desired=MILLI_DEC,
    tick=CENT_TICK,
    cap=MILLI_DEC,
    side=st.sampled_from([OrderSide.BUY, OrderSide.SELL]),
)
def test_hypothesis_price_never_violates_signal_bounds(
    desired: Decimal, tick: Decimal, cap: Decimal, side: OrderSide
) -> None:
    if side == OrderSide.BUY:
        if min(desired, cap) < tick:
            _expect_policy(
                lambda: build_compliant_limit_price(
                    desired_price=desired, tick=tick, side=side, max_entry_price=cap
                ),
                "PRICE_BELOW_TICK",
            )
            return
        p = build_compliant_limit_price(
            desired_price=desired, tick=tick, side=side, max_entry_price=cap
        )
        assert p > 0 and p <= cap and p <= desired and p % tick == 0
    else:
        p = build_compliant_limit_price(
            desired_price=desired, tick=tick, side=side, min_entry_price=cap
        )
        assert p > 0 and p >= cap and p >= desired and p % tick == 0


def test_order_execution_constraints_matrix() -> None:
    ok_intent = make_intent()
    check_order_execution_constraints(
        ok_intent,
        session_profile=SessionProfileName.MAIN,
        min_price_increment=Decimal("0.01"),
        limit_up=Decimal("310"),
        limit_down=Decimal("290"),
    )
    _expect_policy(
        lambda: check_order_execution_constraints(
            ok_intent, session_profile=SessionProfileName.MAIN, min_price_increment=Decimal("0")
        ),
        "TICK_INVALID",
    )
    _expect_policy(
        lambda: check_order_execution_constraints(
            make_intent(limit_price=Decimal("300.005")),
            session_profile=SessionProfileName.MAIN,
            min_price_increment=Decimal("0.01"),
        ),
        "PRICE_NOT_ON_TICK",
    )
    _expect_policy(
        lambda: check_order_execution_constraints(
            ok_intent,
            session_profile=SessionProfileName.MAIN,
            min_price_increment=Decimal("0.01"),
            limit_up=Decimal("295"),
            limit_down=Decimal("305"),
        ),
        "PRICE_BAND_INVERTED",
    )
    _expect_policy(
        lambda: check_order_execution_constraints(
            ok_intent,
            session_profile=SessionProfileName.MAIN,
            min_price_increment=Decimal("0.01"),
            limit_up=Decimal("299"),
        ),
        "PRICE_ABOVE_LIMIT_UP",
    )
    _expect_policy(
        lambda: check_order_execution_constraints(
            ok_intent,
            session_profile=SessionProfileName.MAIN,
            min_price_increment=Decimal("0.01"),
            limit_down=Decimal("301"),
        ),
        "PRICE_BELOW_LIMIT_DOWN",
    )
    _expect_policy(
        lambda: check_order_execution_constraints(
            make_intent(asset_type=AssetType.FUTURE, time_in_force=TimeInForceKind.FOK),
            session_profile=SessionProfileName.MAIN,
            min_price_increment=Decimal("0.01"),
        ),
        "FOK_FORBIDDEN_FORTS",
    )
    _expect_policy(
        lambda: check_order_execution_constraints(
            make_intent(time_in_force=TimeInForceKind.FOK),
            session_profile=SessionProfileName.WEEKEND,
            min_price_increment=Decimal("0.01"),
        ),
        "FOK_FORBIDDEN_WEEKEND",
    )
    dealer_mkt = make_intent(order_type=OrderTypeKind.MARKET)
    _expect_policy(
        lambda: check_order_execution_constraints(
            dealer_mkt,
            session_profile=SessionProfileName.WEEKEND,
            venue="DEALER",
            min_price_increment=Decimal("0.01"),
        ),
        "DEALER_VENUE_DISABLED",
    )
    _expect_policy(
        lambda: check_order_execution_constraints(
            dealer_mkt,
            session_profile=SessionProfileName.WEEKEND,
            venue="DEALER",
            allow_dealer_venue=True,
            min_price_increment=Decimal("0.01"),
        ),
        "MARKET_ORDER_FORBIDDEN_DEALER_WEEKEND",
    )
    check_order_execution_constraints(
        make_intent(order_type=OrderTypeKind.LIMIT),
        session_profile=SessionProfileName.WEEKEND,
        venue="DEALER",
        allow_dealer_venue=True,
        min_price_increment=Decimal("0.01"),
    )
    _expect_policy(
        lambda: check_order_execution_constraints(
            make_intent(order_type=OrderTypeKind.BESTPRICE),
            session_profile=SessionProfileName.MAIN,
            min_price_increment=Decimal("0.01"),
        ),
        "BESTPRICE_DISABLED",
    )
    _expect_policy(
        lambda: check_order_execution_constraints(
            make_intent(order_type=OrderTypeKind.MARKET),
            session_profile=SessionProfileName.MAIN,
            min_price_increment=Decimal("0.01"),
        ),
        "MARKET_ORDER_DISABLED",
    )
    check_order_execution_constraints(
        make_intent(order_type=OrderTypeKind.MARKET),
        session_profile=SessionProfileName.MAIN,
        min_price_increment=Decimal("0.01"),
        allow_market_orders=True,
    )


def _mk_fill(order_uuid: UUID, trade_id: str, lots: int, price: str = "300") -> FillEvent:
    return FillEvent.model_validate(
        {
            "account_id": "ACC-PAPER",
            "trade_id": trade_id,
            "order_uuid": str(order_uuid),
            "instrument_uid": "uid-paper-1",
            "side": OrderSide.BUY,
            "qty_lots": lots,
            "price": price,
            "commission_rub": "0.3",
            "trade_ts": T0 + timedelta(seconds=5),
            "settlement_date": date(2026, 12, 25),
            "recv_ts": T0 + timedelta(seconds=5, milliseconds=50),
            "mono_ns": 1000,
            "stream_id": "paper",
            "trace_id": "abcdef1234567890",
        }
    )


def _quote_for_paper() -> QuoteEvent:
    return QuoteEvent(
        instrument_uid="uid-paper-1",
        ticker="SBER",
        class_code="TQBR",
        bid_price=Decimal("99"),
        ask_price=Decimal("100"),
        trading_status="SECURITY_TRADING_STATUS_NORMAL_TRADING",
        session_profile=SessionProfileName.MAIN,
        recv_ts=T0,
        mono_ns=1,
        stream_id="paper-test",
        trace_id="paper-test-quote",
    )


def test_paper_adapter_isolation_and_order_lifecycle() -> None:
    adapter_with_matching = PaperExecutionAdapter(quote_matching_enabled=True)
    with pytest.raises(ValueError, match="No paper matching context"):
        asyncio.run(
            adapter_with_matching.on_quote(_quote_for_paper(), settlement_date=date(2026, 12, 25))
        )

    adapter = PaperExecutionAdapter()

    async def scenario() -> None:
        intent = make_intent()
        ev1 = await adapter.submit_order(intent)
        assert ev1.from_status is OrderStatus.CREATED
        assert ev1.to_status is OrderStatus.RISK_APPROVED
        ev_dup = await adapter.submit_order(intent)
        assert ev_dup.order_uuid == ev1.order_uuid
        assert ev_dup.event_id == ev1.event_id
        with pytest.raises(ValueError, match="different OrderIntent"):
            await adapter.submit_order(make_intent(qty_lots=20))

        adapter.record_wal_written(intent.intent_id, T0)
        adapter.record_sent(intent.intent_id, T0)

        f1 = _mk_fill(ev1.order_uuid, "T-1", 4)
        ev_pf = adapter.apply_fill(f1)
        assert ev_pf.to_status is OrderStatus.PARTIALLY_FILLED
        assert adapter.filled_lots_of(ev1.order_uuid) == 4

        adapter.apply_fill(f1)
        assert adapter.filled_lots_of(ev1.order_uuid) == 4

        f2 = _mk_fill(ev1.order_uuid, "T-2", 6, price="301")
        ev_f = adapter.apply_fill(f2)
        assert ev_f.to_status is OrderStatus.FILLED
        assert adapter.filled_lots_of(ev1.order_uuid) == 10

        with pytest.raises(InvalidOrderTransitionError):
            await adapter.cancel_order(
                account_id="ACC-PAPER", order_uuid=ev1.order_uuid, exchange_order_id="EX"
            )

        intent2 = make_intent(intent_id=str(uuid4()), idempotency_key=str(uuid4()))
        ev2 = await adapter.submit_order(intent2)
        adapter.record_wal_written(intent2.intent_id, T0)
        adapter.record_sent(intent2.intent_id, T0)
        with pytest.raises(OverfillError):
            adapter.apply_fill(_mk_fill(ev2.order_uuid, "T-OVER", 11))

        with pytest.raises(PaperOrderNotFoundError):
            await adapter.cancel_order(
                account_id="OTHER", order_uuid=ev2.order_uuid, exchange_order_id=""
            )
        ev_c = await adapter.cancel_order(
            account_id="ACC-PAPER", order_uuid=ev2.order_uuid, exchange_order_id=""
        )
        assert ev_c.to_status is OrderStatus.CANCELED
        with pytest.raises(PaperOrderNotFoundError):
            adapter.record_wal_written(uuid4(), T0)

    asyncio.run(scenario())


def test_paper_cancel_unknown_uuid() -> None:
    adapter = PaperExecutionAdapter()
    with pytest.raises(PaperOrderNotFoundError):
        asyncio.run(
            adapter.cancel_order(account_id="ACC-PAPER", order_uuid=uuid4(), exchange_order_id="")
        )


@pytest.mark.parametrize("method", sorted(TRADING_POST_METHODS))
@pytest.mark.parametrize(
    "grpc_status,http_status",
    [
        ("UNAVAILABLE", None),
        ("RESOURCE_EXHAUSTED", None),
        ("DEADLINE_EXCEEDED", None),
        ("INTERNAL", 503),
        ("UNKNOWN", 502),
    ],
)
def test_no_auto_retry_on_any_trading_post(method: str, grpc_status: str, http_status: int) -> None:
    d = classify_retry(
        method_name=method,
        grpc_status=grpc_status,
        http_status=http_status,
        attempt=1,
        retry_after_seconds=10.0,
        jitter_unit=0.5,
    )
    assert d.should_retry is False
    assert d.delay_seconds == 0.0
    assert d.reason_code == "TRADING_POST_NO_AUTO_RETRY"


def test_read_retries_backoff_retry_after_and_terminal_rules() -> None:
    d1 = classify_retry(
        method_name="GetCandles",
        grpc_status="UNAVAILABLE",
        http_status=None,
        attempt=1,
        jitter_unit=0.0,
    )
    assert d1.should_retry is True and d1.reason_code == "READ_BACKOFF_RETRY"
    assert d1.delay_seconds == pytest.approx(0.25)
    d_ra = classify_retry(
        method_name="GetOrderBook",
        grpc_status="RESOURCE_EXHAUSTED",
        http_status=None,
        attempt=2,
        retry_after_seconds=7.0,
        jitter_unit=0.5,
    )
    assert d_ra.should_retry is True and d_ra.delay_seconds == pytest.approx(7.0)
    d_http = classify_retry(
        method_name="GetInstruments", grpc_status=None, http_status=503, attempt=1
    )
    assert d_http.should_retry is True
    assert (
        classify_retry(
            method_name="GetCandles", grpc_status="INVALID_ARGUMENT", http_status=400, attempt=1
        ).should_retry
        is False
    )
    assert (
        classify_retry(
            method_name="GetCandles",
            grpc_status="UNAVAILABLE",
            http_status=None,
            attempt=4,
            max_attempts=4,
        ).should_retry
        is False
    )
    assert (
        classify_retry(
            method_name="GetCandles", grpc_status="DEADLINE_EXCEEDED", http_status=None, attempt=1
        ).should_retry
        is False
    )

    with pytest.raises(ValueError):
        classify_retry(
            method_name="GetCandles",
            grpc_status="UNAVAILABLE",
            http_status=None,
            attempt=1,
            jitter_unit=1.0,
        )
    with pytest.raises(ValueError):
        classify_retry(
            method_name="GetCandles", grpc_status="UNAVAILABLE", http_status=None, attempt=0
        )


def test_submission_unknown_classification() -> None:
    assert (
        post_result_requires_submission_unknown(
            timed_out=True, grpc_status=None, business_error_code=None
        )
        is True
    )
    assert (
        post_result_requires_submission_unknown(
            timed_out=False, grpc_status=None, business_error_code=30057
        )
        is True
    )
    for g in ("DEADLINE_EXCEEDED", "UNAVAILABLE", "INTERNAL"):
        assert (
            post_result_requires_submission_unknown(
                timed_out=False, grpc_status=g, business_error_code=None
            )
            is True
        )
    assert (
        post_result_requires_submission_unknown(
            timed_out=False, grpc_status="INVALID_ARGUMENT", business_error_code=30099
        )
        is False
    )
