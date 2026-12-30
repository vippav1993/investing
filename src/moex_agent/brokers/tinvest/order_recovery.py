"""Broker-truth recovery of non-terminal orders after process restart / SUBMISSION_UNKNOWN.

Verified against pinned proto contracts AND live T-Invest Sandbox RPC responses (2026-12-26):
- Unary `GetOrderState` / `GetSandboxOrderState` returns `OrderState` WITHOUT `account_id` and WITHOUT
  stream `trades`. On T-Invest Sandbox `stages` is EMPTY even for FILLED orders (measured live:
  `stages_count=0` with `lots_executed=1`), while `executed_commission` is populated.
- Where `stages` IS populated (e.g. standard GetOrderState stage payload), `OrderStage.quantity` is in
  **LOTS** («Количество лотов», orders.proto line 219 — NOT shares!), so shares = `quantity * lot_size(PIT)`.
- For real trade rows with stream-identical `trade_id` (when `stages` is empty and `lots_executed > 0`),
  recovery resolves trades via the broker's exact operation keys (verified live on 11/11 cursor items):
    1. `GetSandboxOperationsByCursor` (`OperationsService/GetOperationsByCursor` for non-sandbox):
       item with `type` BUY(15)/SELL(22) has `item.id` == exchange `order_id` of the order (verified via
       `GetSandboxOrderState(order_id=item.id)` returning that order and its `order_request_id`), and
       `item.cursor` == `id` of the corresponding `Operation` in classic `GetSandboxOperations` (11/11 match).
    2. Classic `GetSandboxOperations` (`GetSandboxOperations` on sandbox, `GetOperations` on prod):
       `Operation` matched by `Operation.id == item.cursor` carries `Operation.trades` whose
       `OperationTrade.trade_id` is IDENTICAL to `OrderTrade.trade_id` delivered on `OrderStateStream`
       (verified live: stream `trade_id` == `op.trades[0].trade_id` on multiple independent fills).
  Therefore recovered fills use the exact same `trade_id` key as live streams, and the existing
  `PostgresLedgerStore.record_fill` dedup (`UNIQUE(account_id, trade_id)` + atomic DB lock) prevents
  double-counting even if a live stream delivers the same trade concurrently. Never uses `num` from
  `trades_info` as `trade_id` (measured on sandbox: `num` there equals `order_id`, not `trade_id`).
  Recovery checks post-ingest `SUM(fills.qty_lots) == broker lots_executed` for each order; any shortfall
  marks the order `unresolved` (`ready_for_new_orders=False`, fail closed).
- Client `idempotency_key` is sent at PostOrder as `order_id`; lookup with `ORDER_ID_TYPE_REQUEST` finds
  the order at the broker even when its exchange `order_id` never reached us after a timeout.
- Missing order on T-Invest Sandbox answers gRPC `NOT_FOUND` with business code `50005` (measured live
  for both `ORDER_ID_TYPE_REQUEST` and `ORDER_ID_TYPE_EXCHANGE`). Only that exact signal counts as proven
  absence; other RPC/network errors never terminate or alter local orders.
- Recently updated `FILLED` orders (default last 60 min — the restart/shutdown race window) whose local
  `fills` quantity is below `orders.qty_lots` (e.g. synchronous PostOrder FILLED outcome before stream fills
  arrived, or shutdown race) are ALSO included in the candidate set and healed from verified broker
  state/trades without altering their terminal status. Older historical FILLED rows are out of scope.
- Ingest is delegated to `PostgresOrderStreamIngestor` with `source_seq=None` (never disturbs live stream
  `StreamSeqGate` watermarks), `authoritative_exchange_id=True` (exchange `order_id` from verified unary
  `GetOrderState` is a confirmed exchange ID, not a stream provisional first-frame ID) and verified
  cumulative `executed_commission`: fills dedup in ledger, FSM transitions go via `PostgresWalStore`
  (`can_transition` guarded), and `cash_reservations` are released on CANCELED/REJECTED/EXPIRED.
- Anti-catch-up: never resends PostOrder, never transitions SUBMISSION_UNKNOWN -> SENT. Local unsent orders
  (`CREATED`/`RISK_APPROVED`/`WAL_WRITTEN`) whose signal expired are marked `EXPIRED` only after broker
  proves absence; `SENT`/`SUBMISSION_UNKNOWN` past grace are marked `EXPIRED` (if signal/intent expired)
  or `REJECTED` only via allowed FSM edges. Unresolved orders block `ready_for_new_orders`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

import grpc
from google.protobuf.timestamp_pb2 import Timestamp
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine

from moex_agent.brokers.tinvest.gen import common_pb2, operations_pb2, orders_pb2
from moex_agent.brokers.tinvest.operations import iter_operations_by_cursor
from moex_agent.brokers.tinvest.streams import PostgresOrderStreamIngestor
from moex_agent.brokers.tinvest.transport import UnaryTransport, money_value_to_decimal
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import (
    AssetType,
    OrderSide,
    OrderStatus,
    OrderTypeKind,
    PositionEffect,
    PriceKind,
    TimeInForceKind,
)
from moex_agent.core.messages import OrderEvent, OrderIntent
from moex_agent.core.time import ClockPort, SystemClock, ensure_utc
from moex_agent.execution.ems import EmsController
from moex_agent.execution.wal_store import PostgresWalStore, WalStoreError
from moex_agent.oms.recovery import classify_startup_recovery
from moex_agent.oms.state_machine import can_transition, is_terminal

SANDBOX_SERVICE = "tinkoff.public.invest.api.contract.v1.SandboxService"
SANDBOX_GET_ORDER_STATE_METHOD = "GetSandboxOrderState"
ORDER_NOT_FOUND_BUSINESS_CODE = "50005"
_LOCAL_UNSENT_STATUSES = frozenset(
    {OrderStatus.CREATED, OrderStatus.RISK_APPROVED, OrderStatus.WAL_WRITTEN}
)


class OrderRecoveryError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class _ContextRestorable(Protocol):
    def restore_order_context(
        self,
        *,
        order_uuid: UUID,
        intent: OrderIntent,
        exchange_order_id: str | None = None,
    ) -> None: ...


class RecoveredOrderItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    order_uuid: UUID
    intent_id: UUID
    prior_status: OrderStatus
    final_status: OrderStatus
    action: str
    exchange_order_id: str | None = None
    fills_recorded: int = Field(default=0, ge=0)
    fills_duplicate_skipped: int = Field(default=0, ge=0)
    status_transitioned: bool = False
    commission_delta_posted_rub: Decimal = Decimal("0")
    filled_lots_db_after: int = Field(default=0, ge=0)
    broker_lots_executed: int = Field(default=0, ge=0)
    cancel_note: str | None = None


class OrderRecoveryReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    account_id: str
    scanned_non_terminal: int = Field(ge=0)
    items: list[RecoveredOrderItem]
    unresolved_order_uuids: list[str]
    errors: list[dict[str, str]]
    not_found_50005_count: int = Field(ge=0)
    grace_pending_count: int = Field(ge=0)
    duration_ms: int = Field(ge=0)
    reconcile_attempted: bool = False
    reconcile_clean: bool | None = None
    reconcile_error_type: str | None = None

    @property
    def all_resolved(self) -> bool:
        return len(self.unresolved_order_uuids) == 0 and len(self.errors) == 0

    @property
    def ready_for_new_orders(self) -> bool:
        return self.all_resolved and not (
            self.reconcile_attempted and self.reconcile_clean is not True
        )


def _order_trades_from_stages(
    st: orders_pb2.OrderState,
    *,
    lot_size_for_ts: Callable[[datetime], int | None],
    fallback_ts: datetime,
) -> list[orders_pb2.OrderTrade]:
    trades: list[orders_pb2.OrderTrade] = []
    for stage in st.stages:
        if not str(stage.trade_id):
            raise OrderRecoveryError(
                "RECOVERY_STAGE_TRADE_ID_EMPTY", "Broker stage has empty trade_id — refusing guess"
            )
        qty_lots = int(stage.quantity)
        if qty_lots <= 0:
            raise OrderRecoveryError(
                "RECOVERY_STAGE_QTY_INVALID", f"stage quantity_lots={qty_lots} must be > 0"
            )
        stage_ts = _stage_ts(stage, st, fallback_ts)
        lot_size = lot_size_for_ts(stage_ts)
        if lot_size is None or lot_size < 1:
            raise OrderRecoveryError("LOT_SIZE_HISTORY_MISSING", st.instrument_uid)
        trades.append(
            orders_pb2.OrderTrade(
                trade_id=str(stage.trade_id),
                price=common_pb2.Quotation(units=stage.price.units, nano=stage.price.nano),
                quantity=qty_lots * lot_size,
                date_time=_ts_pb(stage_ts),
            )
        )
    return trades


def order_state_to_stream_frame(
    st: orders_pb2.OrderState,
    *,
    account_id: str,
    lot_size_for_ts: Callable[[datetime], int | None],
    fallback_request_id: str,
    received_at: datetime,
    trades_override: list[orders_pb2.OrderTrade] | None = None,
) -> orders_pb2.OrderStateStreamResponse:
    """Convert verified unary OrderState to ingestor stream frame (shares in OrderTrade.quantity)."""
    if not account_id:
        raise OrderRecoveryError("RECOVERY_ACCOUNT_EMPTY")
    fallback_ts = _order_ts_or_now(st, received_at)
    if trades_override is not None:
        trades = list(trades_override)
        for tr in trades:
            if not str(tr.trade_id) or int(tr.quantity) <= 0:
                raise OrderRecoveryError(
                    "RECOVERY_TRADE_INVALID",
                    "Override trade has empty trade_id or non-positive qty",
                )
    else:
        trades = _order_trades_from_stages(
            st, lot_size_for_ts=lot_size_for_ts, fallback_ts=fallback_ts
        )

    created_pb = Timestamp()
    created_dt = _order_ts_or_now(st, fallback_ts)
    created_pb.FromDatetime(ensure_utc(created_dt))
    inner = orders_pb2.OrderStateStreamResponse.OrderState(
        order_id=str(st.order_id),
        order_request_id=str(st.order_request_id or fallback_request_id),
        execution_report_status=st.execution_report_status,
        ticker=str(st.ticker or ""),
        class_code=str(st.class_code or ""),
        lot_size=0,
        direction=st.direction,
        account_id=account_id,
        currency=str(st.currency or "rub"),
        lots_requested=int(st.lots_requested),
        lots_executed=int(st.lots_executed),
        created_at=created_pb,
        trades=trades,
    )
    if int(st.execution_report_status) in (
        orders_pb2.EXECUTION_REPORT_STATUS_FILL,
        orders_pb2.EXECUTION_REPORT_STATUS_CANCELLED,
        orders_pb2.EXECUTION_REPORT_STATUS_REJECTED,
    ):
        inner.completion_time.CopyFrom(created_pb)
    return orders_pb2.OrderStateStreamResponse(order_state=inner)


def _ts_pb(dt: datetime) -> Timestamp:
    ts = Timestamp()
    ts.FromDatetime(ensure_utc(dt))
    return ts


def _order_ts_or_now(st: orders_pb2.OrderState, now: datetime) -> datetime:
    if st.HasField("order_date"):
        dt = st.order_date.ToDatetime(tzinfo=UTC)
        if dt.year > 1971:
            return ensure_utc(dt)
    return ensure_utc(now)


def _stage_ts(
    stage: orders_pb2.OrderStage, st: orders_pb2.OrderState, fallback: datetime
) -> datetime:
    if stage.HasField("execution_time"):
        dt = stage.execution_time.ToDatetime(tzinfo=UTC)
        if dt.year > 1971:
            return ensure_utc(dt)
    return _order_ts_or_now(st, fallback)


class TInvestOrderRecovery:
    def __init__(
        self,
        engine: Engine,
        transport: UnaryTransport,
        ingestor: PostgresOrderStreamIngestor,
        wal_store: PostgresWalStore,
        *,
        clock: ClockPort | None = None,
        service: str = SANDBOX_SERVICE,
        method: str = SANDBOX_GET_ORDER_STATE_METHOD,
        timeout_s: float = 10.0,
        not_found_grace_seconds: float = 30.0,
        grace_poll_interval_seconds: float = 5.0,
        max_grace_polls: int = 12,
        max_orders_per_run: int = 100,
        executor: _ContextRestorable | None = None,
        ems: EmsController | None = None,
        operations_service: str | None = None,
        operations_cursor_method: str = "GetSandboxOperationsByCursor",
        operations_method: str = "GetSandboxOperations",
        operations_lookback_hours: float = 24.0,
        filled_missing_lookback_minutes: float = 60.0,
        canonical_id_for: Mapping[str, str] | None = None,
    ) -> None:
        if timeout_s <= 0 or not_found_grace_seconds < 0 or grace_poll_interval_seconds < 0:
            raise ValueError(
                "Recovery timeout/grace/interval values must be non-negative and timeout > 0"
            )
        if (
            max_grace_polls < 0
            or max_orders_per_run < 1
            or operations_lookback_hours <= 0
            or filled_missing_lookback_minutes <= 0
        ):
            raise ValueError(
                "max_grace_polls >= 0, max_orders_per_run >= 1, operations_lookback_hours > 0 required"
            )
        self.engine = engine
        self.transport = transport
        self.ingestor = ingestor
        self.wal_store = wal_store
        self.clock = clock if clock is not None else SystemClock()
        self.service = service
        self.method = method
        self.timeout_s = float(timeout_s)
        self.not_found_grace_seconds = float(not_found_grace_seconds)
        self.grace_poll_interval_seconds = float(grace_poll_interval_seconds)
        self.max_grace_polls = int(max_grace_polls)
        self.max_orders_per_run = int(max_orders_per_run)
        self.executor = executor
        self.ems = ems
        self.operations_service = operations_service or service
        self.operations_cursor_method = operations_cursor_method
        self.operations_method = operations_method
        self.operations_lookback_hours = float(operations_lookback_hours)
        self.filled_missing_lookback_minutes = float(filled_missing_lookback_minutes)
        self._canon_id = dict(canonical_id_for) if canonical_id_for is not None else {}

    async def recover_non_terminal(
        self,
        account_id: str,
        *,
        cancel_open_orders: bool = False,
        reconcile_fn: Callable[[], Awaitable[bool]] | None = None,
        stop_event: asyncio.Event | None = None,
    ) -> OrderRecoveryReport:
        if not account_id.strip():
            raise ValueError("account_id must be non-empty")
        if cancel_open_orders and (self.ems is None or self.executor is None):
            raise ValueError("ems and executor are both required when cancel_open_orders=True")

        started_at = ensure_utc(self.clock.now())
        filled_since = started_at - timedelta(minutes=self.filled_missing_lookback_minutes)
        rows = await asyncio.to_thread(self._load_open_rows_sync, account_id, filled_since)
        ops_cache: dict[str, list[orders_pb2.OrderTrade]] | None = None

        async def trades_lookup() -> dict[str, list[orders_pb2.OrderTrade]]:
            nonlocal ops_cache
            if ops_cache is None:
                window_start = started_at - timedelta(hours=self.operations_lookback_hours)
                if rows:
                    earliest_created = min(ensure_utc(r["intent_created_at"]) for r in rows)
                    window_start = min(window_start, earliest_created - timedelta(minutes=5))
                ops_cache = await self._fetch_trades_by_order_id(
                    account_id=account_id,
                    window_start=window_start,
                    window_end=started_at + timedelta(minutes=5),
                )
            return ops_cache

        items_by_uuid: dict[UUID, RecoveredOrderItem] = {}
        errors: list[dict[str, str]] = []
        error_uuids: set[UUID] = set()
        not_found_50005_count = 0
        grace_pending_uuids: list[UUID] = []

        for row in rows:
            ou = row["order_uuid"]
            try:
                item, is_nf = await self._process_row(
                    row,
                    account_id=account_id,
                    cancel_open_orders=cancel_open_orders,
                    now=ensure_utc(self.clock.now()),
                    trades_lookup=trades_lookup,
                )
            except Exception as exc:
                code = getattr(exc, "code", "")
                errors.append(
                    {
                        "order_uuid": str(ou),
                        "error_type": type(exc).__name__,
                        "code": str(code)[:64] if code else "",
                    }
                )
                error_uuids.add(ou)
                continue
            items_by_uuid[ou] = item
            if is_nf:
                not_found_50005_count += 1
            if item.action == "NOT_FOUND_GRACE_PENDING":
                grace_pending_uuids.append(ou)

        polls = 0
        while grace_pending_uuids and polls < self.max_grace_polls:
            if stop_event is not None and stop_event.is_set():
                break
            if self.grace_poll_interval_seconds > 0:
                await _sleep_or_stop(stop_event, self.grace_poll_interval_seconds)
                if stop_event is not None and stop_event.is_set():
                    break
            polls += 1
            still_pending: list[UUID] = []
            for ou in grace_pending_uuids:
                fresh_row = await asyncio.to_thread(self._load_row_by_uuid_sync, ou)
                if fresh_row is None:
                    error_uuids.add(ou)
                    continue
                try:
                    item, is_nf = await self._process_row(
                        fresh_row,
                        account_id=account_id,
                        cancel_open_orders=cancel_open_orders,
                        now=ensure_utc(self.clock.now()),
                        trades_lookup=trades_lookup,
                    )
                except Exception as exc:
                    code = getattr(exc, "code", "")
                    errors.append(
                        {
                            "order_uuid": str(ou),
                            "error_type": type(exc).__name__,
                            "code": str(code)[:64] if code else "",
                        }
                    )
                    error_uuids.add(ou)
                    continue
                items_by_uuid[ou] = item
                if is_nf:
                    not_found_50005_count += 1
                if item.action == "NOT_FOUND_GRACE_PENDING":
                    still_pending.append(ou)
            grace_pending_uuids = still_pending

        items = [items_by_uuid[r["order_uuid"]] for r in rows if r["order_uuid"] in items_by_uuid]
        db_statuses = await asyncio.to_thread(
            self._statuses_by_uuids_sync, [r["order_uuid"] for r in rows]
        )
        unresolved: list[str] = []
        for r in rows:
            ou = r["order_uuid"]
            st = db_statuses.get(ou)
            last_item = items_by_uuid.get(ou)
            if (
                ou in error_uuids
                or st in (OrderStatus.SENT, OrderStatus.SUBMISSION_UNKNOWN)
                or (
                    last_item is not None
                    and last_item.action
                    in (
                        "NOT_FOUND_GRACE_PENDING",
                        "FILLS_LOTS_MISMATCH_WITH_BROKER",
                    )
                )
            ):
                unresolved.append(str(ou))

        reconcile_attempted = False
        reconcile_clean: bool | None = None
        reconcile_error_type: str | None = None
        if reconcile_fn is not None and not unresolved and not errors:
            reconcile_attempted = True
            try:
                reconcile_clean = bool(await reconcile_fn())
            except Exception as exc:
                reconcile_clean = False
                reconcile_error_type = type(exc).__name__

        ended_at = ensure_utc(self.clock.now())
        duration_ms = max(0, int((ended_at - started_at).total_seconds() * 1000))
        return OrderRecoveryReport(
            account_id=account_id,
            scanned_non_terminal=len(rows),
            items=items,
            unresolved_order_uuids=unresolved,
            errors=errors,
            not_found_50005_count=not_found_50005_count,
            grace_pending_count=len(grace_pending_uuids),
            duration_ms=duration_ms,
            reconcile_attempted=reconcile_attempted,
            reconcile_clean=reconcile_clean,
            reconcile_error_type=reconcile_error_type,
        )

    async def _process_row(
        self,
        row: Mapping[str, Any],
        *,
        account_id: str,
        cancel_open_orders: bool,
        now: datetime,
        trades_lookup: Callable[[], Awaitable[dict[str, list[orders_pb2.OrderTrade]]]],
    ) -> tuple[RecoveredOrderItem, bool]:
        ou = row["order_uuid"]
        current = OrderStatus(str(row["o_status"]))
        if is_terminal(current):
            if current == OrderStatus.FILLED:
                local_filled = await asyncio.to_thread(self._filled_lots_for_order_sync, ou)
                if local_filled < int(row["qty_lots"]):
                    st_missing = await self._lookup_broker_state(
                        account_id=account_id,
                        exchange_order_id=row["current_exchange_order_id"],
                        idem_key=row["idempotency_key"],
                    )
                    if st_missing is not None:
                        item_m = await self._sync_found_order(
                            row,
                            st_missing,
                            account_id=account_id,
                            cancel_open_orders=False,
                            now=now,
                            trades_lookup=trades_lookup,
                        )
                        if (
                            item_m.action == "SYNCED_FROM_BROKER"
                            and item_m.filled_lots_db_after == item_m.broker_lots_executed
                        ):
                            item_m = item_m.model_copy(
                                update={"action": "SYNCED_MISSING_FILLS_ON_FILLED_ORDER"}
                            )
                        return item_m, False
            return (
                RecoveredOrderItem(
                    order_uuid=ou,
                    intent_id=row["intent_id"],
                    prior_status=current,
                    final_status=current,
                    action="ALREADY_TERMINAL_NOOP",
                    exchange_order_id=row["current_exchange_order_id"],
                ),
                False,
            )

        startup_action = classify_startup_recovery(
            current, signal_valid_until=ensure_utc(row["signal_valid_until"]), now=now
        )
        exchange_id = row["current_exchange_order_id"]
        idem_key: UUID = row["idempotency_key"]

        st = await self._lookup_broker_state(
            account_id=account_id, exchange_order_id=exchange_id, idem_key=idem_key
        )
        if st is not None:
            item = await self._sync_found_order(
                row,
                st,
                account_id=account_id,
                cancel_open_orders=cancel_open_orders,
                now=now,
                trades_lookup=trades_lookup,
            )
            return item, False

        if current in _LOCAL_UNSENT_STATUSES and startup_action == "EXPIRE_NO_CATCHUP":
            final_st = await self._terminate_absent_order(
                row,
                now=now,
                prefer_expired=True,
                reason_code="RECOVERY_ANTI_CATCHUP_EXPIRED",
            )
            return (
                RecoveredOrderItem(
                    order_uuid=ou,
                    intent_id=row["intent_id"],
                    prior_status=current,
                    final_status=final_st,
                    action="EXPIRE_NO_CATCHUP_CONFIRMED_ABSENT",
                    exchange_order_id=exchange_id,
                    status_transitioned=final_st != current,
                ),
                True,
            )

        anchor_ts = max(
            ensure_utc(row["updated_at"]),
            ensure_utc(row["o_created_at"]),
            ensure_utc(row["wal_committed_at"])
            if row["wal_committed_at"] is not None
            else row["updated_at"],
        )
        age_s = max(0.0, (now - ensure_utc(anchor_ts)).total_seconds())
        if age_s < self.not_found_grace_seconds:
            return (
                RecoveredOrderItem(
                    order_uuid=ou,
                    intent_id=row["intent_id"],
                    prior_status=current,
                    final_status=current,
                    action="NOT_FOUND_GRACE_PENDING",
                    exchange_order_id=exchange_id,
                ),
                True,
            )

        prefer_expired = bool(row["signal_valid_until"] <= now or row["intent_expires_at"] <= now)
        final_st = await self._terminate_absent_order(
            row,
            now=now,
            prefer_expired=prefer_expired,
            reason_code=(
                "RECOVERY_NOT_FOUND_50005_EXPIRED"
                if prefer_expired
                else "RECOVERY_NOT_FOUND_50005_REJECTED"
            ),
        )
        return (
            RecoveredOrderItem(
                order_uuid=ou,
                intent_id=row["intent_id"],
                prior_status=current,
                final_status=final_st,
                action=f"NOT_FOUND_50005_{final_st.value}",
                exchange_order_id=exchange_id,
                status_transitioned=final_st != current,
            ),
            True,
        )

    async def _sync_found_order(
        self,
        row: Mapping[str, Any],
        st: orders_pb2.OrderState,
        *,
        account_id: str,
        cancel_open_orders: bool,
        now: datetime,
        trades_lookup: Callable[[], Awaitable[dict[str, list[orders_pb2.OrderTrade]]]],
    ) -> RecoveredOrderItem:
        current = OrderStatus(str(row["o_status"]))
        ou = row["order_uuid"]
        idem_str = str(row["idempotency_key"])
        if st.order_request_id and str(st.order_request_id) != idem_str:
            raise OrderRecoveryError("ORDER_REQUEST_ID_MISMATCH", str(ou))
        if st.instrument_uid and self._canon_id.get(
            str(st.instrument_uid), str(st.instrument_uid)
        ) != str(row["instrument_uid"]):
            raise OrderRecoveryError("ORDER_INSTRUMENT_MISMATCH", str(ou))
        if int(st.direction) not in (
            orders_pb2.ORDER_DIRECTION_BUY,
            orders_pb2.ORDER_DIRECTION_SELL,
        ):
            raise OrderRecoveryError("ORDER_DIRECTION_INVALID", str(ou))
        expected_dir = (
            orders_pb2.ORDER_DIRECTION_BUY
            if str(row["side"]) == OrderSide.BUY.value
            else orders_pb2.ORDER_DIRECTION_SELL
        )
        if int(st.direction) != expected_dir:
            raise OrderRecoveryError("ORDER_SIDE_MISMATCH", str(ou))

        uid = str(row["instrument_uid"])

        def _lot_size_for(ts: datetime) -> int | None:
            return self._lot_size_at_sync(uid, ts)

        trades_override: list[orders_pb2.OrderTrade] | None = None
        if len(st.stages) == 0 and int(st.lots_executed) > 0:
            broker_ex_id = str(st.order_id)
            ops_map = await trades_lookup()
            trades_override = list(ops_map.get(broker_ex_id, []))

        frame = order_state_to_stream_frame(
            st,
            account_id=account_id,
            lot_size_for_ts=_lot_size_for,
            fallback_request_id=idem_str,
            received_at=now,
            trades_override=trades_override,
        )
        comm_total = (
            money_value_to_decimal(st.executed_commission)
            if st.HasField("executed_commission")
            else None
        )
        res = await self.ingestor.ingest_order_state(
            frame,
            received_at=now,
            source_seq=None,
            reported_cumulative_commission_rub=comm_total,
            authoritative_exchange_id=True,
        )
        exchange_after = str(st.order_id) if st.order_id else row["current_exchange_order_id"]
        final_status = await asyncio.to_thread(self._current_status_sync, ou)
        filled_lots_db = await asyncio.to_thread(self._filled_lots_for_order_sync, ou)
        broker_lots_exec = int(st.lots_executed)

        cancel_note: str | None = None
        fills_mismatch = filled_lots_db != broker_lots_exec
        action_name = "FILLS_LOTS_MISMATCH_WITH_BROKER" if fills_mismatch else "SYNCED_FROM_BROKER"

        if self.executor is not None:
            intent = self._intent_from_row(row)
            self.executor.restore_order_context(
                order_uuid=ou, intent=intent, exchange_order_id=exchange_after
            )

        if (
            cancel_open_orders
            and self.ems is not None
            and not fills_mismatch
            and final_status
            in (OrderStatus.ACKED, OrderStatus.PARTIALLY_FILLED, OrderStatus.REPLACING)
            and exchange_after
        ):
            try:
                ev = await self.ems.cancel(
                    account_id=account_id,
                    order_uuid=ou,
                    exchange_order_id=str(exchange_after),
                    current_status=final_status,
                )
                cancel_note = f"CANCELED_OK:{ev.to_status.value}"
            except Exception as exc:
                cancel_note = f"CANCEL_FAILED:{type(exc).__name__}"
            final_status = await asyncio.to_thread(self._current_status_sync, ou)

        return RecoveredOrderItem(
            order_uuid=ou,
            intent_id=row["intent_id"],
            prior_status=current,
            final_status=final_status,
            action=action_name,
            exchange_order_id=str(exchange_after) if exchange_after else None,
            fills_recorded=res.fills_recorded if res is not None else 0,
            fills_duplicate_skipped=res.fills_duplicate_skipped if res is not None else 0,
            status_transitioned=res.status_transitioned if res is not None else False,
            commission_delta_posted_rub=(
                res.commission_delta_posted_rub if res is not None else Decimal("0")
            ),
            filled_lots_db_after=filled_lots_db,
            broker_lots_executed=broker_lots_exec,
            cancel_note=cancel_note,
        )

    async def _fetch_trades_by_order_id(
        self,
        *,
        account_id: str,
        window_start: datetime,
        window_end: datetime,
    ) -> dict[str, list[orders_pb2.OrderTrade]]:
        """Resolve order_id -> real OrderTrade rows via cursor order link + operations trade_ids."""
        items = [
            it
            async for it in iter_operations_by_cursor(
                self.transport,
                account_id=account_id,
                timeout_s=self.timeout_s,
                limit=200,
                max_pages=100,
                from_time=window_start,
                to_time=window_end,
                service=self.operations_service,
                method=self.operations_cursor_method,
            )
        ]
        cursor_refs: dict[str, set[str]] = {}
        item_meta: dict[str, tuple[int, str]] = {}
        buy_t = int(operations_pb2.OPERATION_TYPE_BUY)
        sell_t = int(operations_pb2.OPERATION_TYPE_SELL)
        for it in items:
            it_type = int(it.type)
            if it_type not in (buy_t, sell_t):
                continue
            oid = str(it.id)
            cref = str(it.cursor)
            if not oid or not cref:
                continue
            cursor_refs.setdefault(oid, set()).add(cref)
            item_meta[f"{oid}|{cref}"] = (it_type, str(it.instrument_uid or ""))

        try:
            ops_resp = await self.transport.unary(
                service=self.operations_service,
                method=self.operations_method,
                request=operations_pb2.OperationsRequest(
                    account_id=account_id,
                    **{"from": _ts_pb(window_start), "to": _ts_pb(window_end)},
                ),
                response_type=operations_pb2.OperationsResponse,
                timeout_s=self.timeout_s,
            )
        except grpc.aio.AioRpcError as exc:
            raise OrderRecoveryError(
                "BROKER_OPERATIONS_READ_FAILED", f"grpc={exc.code().name}"
            ) from None
        except (TimeoutError, OSError) as exc:
            raise OrderRecoveryError("BROKER_OPERATIONS_READ_FAILED", type(exc).__name__) from None

        ops_by_id: dict[str, operations_pb2.Operation] = {}
        for op in ops_resp.operations:
            oid = str(op.id)
            if oid:
                ops_by_id[oid] = op

        out: dict[str, list[orders_pb2.OrderTrade]] = {}
        for order_id, crefs in cursor_refs.items():
            trades: list[orders_pb2.OrderTrade] = []
            seen_tids: set[str] = set()
            for cref in sorted(crefs):
                op = ops_by_id.get(cref)
                if op is None:
                    continue
                if int(op.operation_type) not in (buy_t, sell_t):
                    continue
                it_type, it_uid = item_meta.get(f"{order_id}|{cref}", (0, ""))
                if it_type and int(op.operation_type) != it_type:
                    continue
                if it_uid and str(op.instrument_uid) and str(op.instrument_uid) != it_uid:
                    continue
                for tr in op.trades:
                    tid = str(tr.trade_id)
                    qty = int(tr.quantity)
                    if not tid or qty <= 0 or tid in seen_tids:
                        continue
                    seen_tids.add(tid)
                    trades.append(
                        orders_pb2.OrderTrade(
                            trade_id=tid,
                            price=common_pb2.Quotation(units=tr.price.units, nano=tr.price.nano),
                            quantity=qty,
                            date_time=_ts_pb(
                                tr.date_time.ToDatetime(tzinfo=UTC)
                                if tr.HasField("date_time")
                                else window_start
                            ),
                        )
                    )
            if trades:
                out[order_id] = trades
        return out

    async def _terminate_absent_order(
        self,
        row: Mapping[str, Any],
        *,
        now: datetime,
        prefer_expired: bool,
        reason_code: str,
    ) -> OrderStatus:
        current_db = await asyncio.to_thread(self._current_status_sync, row["order_uuid"])
        if is_terminal(current_db):
            return current_db
        candidates = (
            (OrderStatus.EXPIRED, OrderStatus.REJECTED, OrderStatus.CANCELED)
            if prefer_expired
            else (OrderStatus.REJECTED, OrderStatus.EXPIRED, OrderStatus.CANCELED)
        )
        target: OrderStatus | None = next(
            (t for t in candidates if can_transition(current_db, t)), None
        )
        if target is None:
            raise OrderRecoveryError(
                "RECOVERY_NO_ALLOWED_TERMINAL_EDGE", f"{current_db.value} has no terminal edge"
            )
        ev = OrderEvent(
            event_id=deterministic_uuid(
                "oms",
                f"recovery-ev:{row['order_uuid']}:{current_db.value}:{target.value}:{now.isoformat()}",
            ),
            event_ts=now,
            recv_ts=now,
            mono_ns=max(0, self.clock.monotonic_ns()),
            stream_id="broker-order-recovery",
            trace_id=str(row["trace_id"]),
            order_uuid=row["order_uuid"],
            intent_id=row["intent_id"],
            idempotency_key=row["idempotency_key"],
            from_status=current_db,
            to_status=target,
            account_id=str(row["o_account_id"]),
            exchange_order_id=row["current_exchange_order_id"],
            order_request_id=str(row["idempotency_key"]),
            reason_code=reason_code,
        )
        try:
            await self.wal_store.record_event(ev)
        except WalStoreError as exc:
            if exc.code == "ORDER_TRANSITION_CONFLICT":
                return await asyncio.to_thread(self._current_status_sync, row["order_uuid"])
            raise
        return await asyncio.to_thread(self._current_status_sync, row["order_uuid"])

    async def _lookup_broker_state(
        self,
        *,
        account_id: str,
        exchange_order_id: str | None,
        idem_key: UUID,
    ) -> orders_pb2.OrderState | None:
        candidates: list[tuple[str, Any]] = []
        if exchange_order_id:
            candidates.append((str(exchange_order_id), orders_pb2.ORDER_ID_TYPE_EXCHANGE))
        candidates.append((str(idem_key), orders_pb2.ORDER_ID_TYPE_REQUEST))

        for oid, otype in candidates:
            try:
                st = await self.transport.unary(
                    service=self.service,
                    method=self.method,
                    request=orders_pb2.GetOrderStateRequest(
                        account_id=account_id, order_id=oid, order_id_type=otype
                    ),
                    response_type=orders_pb2.OrderState,
                    timeout_s=self.timeout_s,
                )
            except grpc.aio.AioRpcError as exc:
                details = exc.details() or ""
                if (
                    exc.code() == grpc.StatusCode.NOT_FOUND
                    and ORDER_NOT_FOUND_BUSINESS_CODE in details
                ):
                    continue
                raise OrderRecoveryError(
                    "BROKER_ORDER_STATE_READ_FAILED", f"grpc={exc.code().name}"
                ) from None
            except (TimeoutError, OSError) as exc:
                raise OrderRecoveryError(
                    "BROKER_ORDER_STATE_READ_FAILED", type(exc).__name__
                ) from None
            if st.order_request_id and str(st.order_request_id) != str(idem_key):
                if otype == orders_pb2.ORDER_ID_TYPE_EXCHANGE:
                    continue
                raise OrderRecoveryError("ORDER_REQUEST_ID_MISMATCH", "request id mismatch")
            return st
        return None

    @staticmethod
    def _intent_from_row(row: Mapping[str, Any]) -> OrderIntent:
        return OrderIntent(
            intent_id=row["intent_id"],
            idempotency_key=row["idempotency_key"],
            signal_id=row["signal_id"],
            trace_id=str(row["trace_id"]),
            account_id=str(row["o_account_id"]),
            instrument_uid=str(row["instrument_uid"]),
            ticker=str(row["ticker"]),
            class_code=str(row["class_code"]),
            asset_type=AssetType(str(row["asset_type"])),
            side=OrderSide(str(row["side"])),
            position_effect=PositionEffect(str(row["position_effect"])),
            qty_lots=int(row["qty_lots"]),
            limit_price=Decimal(str(row["limit_price"])),
            order_type=OrderTypeKind(str(row["order_type"])),
            time_in_force=TimeInForceKind(str(row["time_in_force"])),
            price_kind=PriceKind(str(row["price_kind"])),
            confirm_margin_trade=bool(row["confirm_margin_trade"]),
            margin_trading_verified=bool(row["margin_trading_verified"]),
            created_at=ensure_utc(row["intent_created_at"]),
            expires_at=ensure_utc(row["intent_expires_at"]),
        )

    def _select_sql(self) -> str:
        return (
            "SELECT o.order_uuid, o.status AS o_status, o.account_id AS o_account_id,"
            " o.instrument_uid, o.side, o.position_effect, o.qty_lots, o.limit_price,"
            " o.current_exchange_order_id, o.updated_at, o.created_at AS o_created_at,"
            " oi.intent_id, oi.idempotency_key, oi.signal_id, oi.trace_id,"
            " oi.order_type, oi.time_in_force, oi.price_kind, oi.confirm_margin_trade,"
            " oi.margin_trading_verified, oi.created_at AS intent_created_at,"
            " oi.expires_at AS intent_expires_at, oi.wal_committed_at,"
            " s.valid_until AS signal_valid_until, s.ticker, s.class_code, ins.asset_type"
            " FROM orders o JOIN order_intents oi ON oi.intent_id = o.intent_id"
            " JOIN signals s ON s.signal_id = oi.signal_id"
            " JOIN instruments ins ON ins.instrument_uid = o.instrument_uid"
        )

    def _load_open_rows_sync(
        self, account_id: str, filled_since: datetime | None = None
    ) -> list[dict[str, Any]]:
        if filled_since is None:
            sql = (
                self._select_sql()
                + " WHERE o.account_id = :acc AND o.status NOT IN ('FILLED','CANCELED','REJECTED','EXPIRED')"
                " ORDER BY o.updated_at ASC, o.order_uuid ASC LIMIT :lim"
            )
            params: dict[str, Any] = {"acc": account_id, "lim": self.max_orders_per_run}
        else:
            sql = (
                self._select_sql() + " WHERE o.account_id = :acc AND ("  # noqa: S608 - static SQL, bound params
                " o.status NOT IN ('FILLED','CANCELED','REJECTED','EXPIRED')"
                " OR (o.status = 'FILLED' AND o.updated_at >= :filled_since"
                " AND COALESCE((SELECT SUM(f.qty_lots) FROM fills f WHERE f.order_uuid = o.order_uuid), 0)"
                " < o.qty_lots))"
                " ORDER BY CASE WHEN o.status = 'FILLED' THEN 1 ELSE 0 END ASC,"
                " o.updated_at ASC, o.order_uuid ASC LIMIT :lim"
            )
            params = {
                "acc": account_id,
                "filled_since": filled_since,
                "lim": self.max_orders_per_run,
            }
        with self.engine.connect() as conn:
            rows = conn.execute(text(sql), params).mappings().all()
        return [dict(r) for r in rows]

    def _load_row_by_uuid_sync(self, order_uuid: UUID) -> dict[str, Any] | None:
        with self.engine.connect() as conn:
            row = (
                conn.execute(
                    text(self._select_sql() + " WHERE o.order_uuid = :ou LIMIT 1"),
                    {"ou": order_uuid},
                )
                .mappings()
                .first()
            )
        return dict(row) if row is not None else None

    def _current_status_sync(self, order_uuid: UUID) -> OrderStatus:
        with self.engine.connect() as conn:
            val: Any = conn.execute(
                text("SELECT status FROM orders WHERE order_uuid = :ou"), {"ou": order_uuid}
            ).scalar_one()
        return OrderStatus(str(val))

    def _filled_lots_for_order_sync(self, order_uuid: UUID) -> int:
        with self.engine.connect() as conn:
            val: Any = conn.execute(
                text("SELECT COALESCE(SUM(qty_lots), 0)::bigint FROM fills WHERE order_uuid = :ou"),
                {"ou": order_uuid},
            ).scalar_one()
        return int(val)

    def _statuses_by_uuids_sync(self, uuids: list[UUID]) -> dict[UUID, OrderStatus]:
        if not uuids:
            return {}
        stmt = text("SELECT order_uuid, status FROM orders WHERE order_uuid IN :ids").bindparams(
            bindparam("ids", expanding=True)
        )
        with self.engine.connect() as conn:
            rows = conn.execute(stmt, {"ids": uuids}).all()
        return {r[0]: OrderStatus(str(r[1])) for r in rows}

    def _lot_size_at_sync(self, instrument_uid: str, ts: datetime) -> int | None:
        ts_utc = ensure_utc(ts)
        pit_sql = (
            "SELECT lot_size FROM instrument_params_history"
            " WHERE instrument_uid = :uid AND valid_from <= :ts"
            " AND (valid_to IS NULL OR :ts < valid_to) AND available_ts <= :ts"
            " ORDER BY valid_from DESC LIMIT 1"
        )
        with self.engine.connect() as conn:
            row = conn.execute(text(pit_sql), {"uid": instrument_uid, "ts": ts_utc}).first()
            if row is not None and int(row[0]) > 0:
                return int(row[0])
            fallback_sql = (
                "SELECT lot_size FROM instrument_params_history"
                " WHERE instrument_uid = :uid AND valid_from <= :ts"
                " AND (valid_to IS NULL OR :ts < valid_to)"
                " ORDER BY valid_from DESC LIMIT 1"
            )
            fb = conn.execute(text(fallback_sql), {"uid": instrument_uid, "ts": ts_utc}).first()
        return int(fb[0]) if fb is not None and int(fb[0]) > 0 else None


async def _sleep_or_stop(stop_event: asyncio.Event | None, seconds: float) -> None:
    if seconds <= 0:
        await asyncio.sleep(0)
        return
    if stop_event is None:
        await asyncio.sleep(seconds)
        return
    with suppress(TimeoutError):
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
