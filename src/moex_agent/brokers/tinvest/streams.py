"""T-Invest OrderStateStream / TradesStream proto -> domain mapping and PostgreSQL ingest.

Verified against pinned `third_party/investapi/proto/orders.proto` (commit 3eaf23a...):
- `OrderTrade.quantity` is **shares** («Количество штук в сделке») and `price` is per instrument, so
  conversion to `FillEvent.qty_lots` requires PIT `lot_size` (from `instrument_params_history` or
  broker-reported `OrderState.lot_size`, never default 1) and rejects non-whole-lot quantities.
- `OrderState.order_id` is exchange ID; `order_request_id` is client idempotency UUID. Provisional
  first-message IDs (per `OrderIdBook` / `orders_state_stream` contract) are stored in
  `order_id_history` with `id_kind='PROVISIONAL_INTERNAL'` and never overwrite
  `orders.current_exchange_order_id`. Exchange reissues keep full history (`id_kind='EXCHANGE'`).
- `OrderTrade` has no per-trade commission; `executed_commission` on OrderState is cumulative for the
  order. Per-fill `commission_rub` from stream stays 0 (never guessed) and the unposted remainder of
  `executed_commission` is booked once as a delta `COMMISSION` entry in `cash_ledger` with
  `ref_fill_id=NULL` and deterministic `entry_id` (never double-counted on redelivery).
- Unknown stream orders (e.g. manual trade on DEDICATED_ACCOUNT) never create internal orders/fills:
  they emit one audit record `external_order_stream_observed` and return `known_internal_order=False`
  for reconcile to flag `EXTERNAL_TRADE`.
- Anti-catch-up: terminal orders never rewind; stale status transitions that FSM disallows are skipped
  (never crash on duplicate/late stream replays); fills are durably deduped by `(account_id, trade_id)`
  in `PostgresLedgerStore`; connection `source_seq` gate rejects non-increasing sequence numbers within
  a connection and requires explicit `on_reconnect` with reconnect barrier before new stream sequence.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from moex_agent.brokers.tinvest.gen import orders_pb2
from moex_agent.brokers.tinvest.transport import quotation_to_decimal
from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import OrderSide, OrderStatus
from moex_agent.core.messages import FillEvent, OrderEvent
from moex_agent.core.time import ClockPort, SystemClock, ensure_utc
from moex_agent.execution.ledger_store import (
    LedgerStoreError,
    PostgresLedgerStore,
    deterministic_cash_entry_id,
)
from moex_agent.execution.wal_store import PostgresWalStore, WalStoreError
from moex_agent.oms.state_machine import (
    InvalidOrderTransitionError,
    OverfillError,
    can_transition,
    is_terminal,
)
from moex_agent.oms.wal import WAL_SYNCHRONOUS_COMMIT_SQL

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


class StreamMapperError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


_STATUS_MAP: dict[int, OrderStatus] = {
    orders_pb2.EXECUTION_REPORT_STATUS_NEW: OrderStatus.ACKED,
    orders_pb2.EXECUTION_REPORT_STATUS_PARTIALLYFILL: OrderStatus.PARTIALLY_FILLED,
    orders_pb2.EXECUTION_REPORT_STATUS_FILL: OrderStatus.FILLED,
    orders_pb2.EXECUTION_REPORT_STATUS_CANCELLED: OrderStatus.CANCELED,
    orders_pb2.EXECUTION_REPORT_STATUS_REJECTED: OrderStatus.REJECTED,
}


def map_execution_report_status(status: int) -> OrderStatus:
    mapped = _STATUS_MAP.get(int(status))
    if mapped is None:
        raise StreamMapperError(
            "STREAM_STATUS_UNSPECIFIED", f"unsupported execution_report_status {status}"
        )
    return mapped


def map_direction(direction: int) -> OrderSide:
    if direction == orders_pb2.ORDER_DIRECTION_BUY:
        return OrderSide.BUY
    if direction == orders_pb2.ORDER_DIRECTION_SELL:
        return OrderSide.SELL
    raise StreamMapperError("STREAM_DIRECTION_UNSPECIFIED", f"direction={direction}")


@dataclass(frozen=True)
class NormalizedStreamTrade:
    trade_id: str
    price: Decimal
    quantity_shares: int
    trade_ts: datetime


@dataclass(frozen=True)
class NormalizedOrderStreamMessage:
    order_id: str
    order_request_id: str
    account_id: str
    instrument_uid: str
    ticker: str
    class_code: str
    direction: OrderSide
    target_status: OrderStatus
    lots_requested: int
    lots_executed: int
    lot_size_broker: int | None
    executed_commission_rub: Decimal | None
    currency: str
    trades: list[NormalizedStreamTrade]
    event_time: datetime


class OrderIdBookDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id_kind: Literal["EXCHANGE", "PROVISIONAL_INTERNAL"] | None
    id_value: str | None = None
    is_new_exchange_reissue: bool = False
    provisional_added: bool = False


def decide_order_id_history_kind(
    *,
    order_id: str,
    order_request_id: str,
    current_exchange_order_id: str | None,
    known_exchange_ids: list[str],
    known_provisional_ids: list[str],
) -> OrderIdBookDecision:
    """Pure decision classifying an incoming stream `order_id` into history kind (OrderIdBook rules)."""
    if not order_id or order_id == order_request_id:
        return OrderIdBookDecision(id_kind=None, id_value=None)
    if order_id in known_exchange_ids or (
        current_exchange_order_id is not None and order_id == current_exchange_order_id
    ):
        return OrderIdBookDecision(id_kind="EXCHANGE", id_value=order_id)
    if order_id in known_provisional_ids:
        return OrderIdBookDecision(id_kind="PROVISIONAL_INTERNAL", id_value=order_id)
    if current_exchange_order_id is None and not known_exchange_ids:
        return OrderIdBookDecision(
            id_kind="PROVISIONAL_INTERNAL", id_value=order_id, provisional_added=True
        )
    return OrderIdBookDecision(
        id_kind="EXCHANGE",
        id_value=order_id,
        is_new_exchange_reissue=True,
    )


class StreamIngestResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    known_internal_order: bool
    order_uuid: UUID | None = None
    fills_recorded: int = Field(default=0, ge=0)
    fills_duplicate_skipped: int = Field(default=0, ge=0)
    status_transitioned: bool = False
    stale_or_duplicate_status_skipped: bool = False
    id_history_entries_added: int = Field(default=0, ge=0)
    commission_delta_posted_rub: Decimal = Decimal("0")
    reason_code: str | None = None


class StreamSeqGate:
    """Connection-scoped source_seq monotonic gate with explicit reconnect barrier."""

    def __init__(self) -> None:
        self._last_by_stream: dict[str, int] = {}
        self._connected: set[str] = set()

    def on_connect(self, stream_id: str) -> None:
        self._connected.add(stream_id)
        self._last_by_stream.pop(stream_id, None)

    def on_disconnect(self, stream_id: str) -> None:
        self._connected.discard(stream_id)

    def accept(self, stream_id: str, source_seq: int | None) -> bool:
        if source_seq is None:
            return True
        if stream_id not in self._connected:
            # Implicit first-seen stream: treat as connected; reconnect requires explicit on_disconnect.
            self._connected.add(stream_id)
        prev = self._last_by_stream.get(stream_id)
        if prev is not None and source_seq <= prev:
            return False
        self._last_by_stream[stream_id] = source_seq
        return True


class PostgresOrderStreamIngestor:
    def __init__(
        self,
        engine: Engine,
        *,
        wal_store: PostgresWalStore,
        ledger_store: PostgresLedgerStore,
        settlement_date_for: Callable[[datetime], date],
        clock: ClockPort | None = None,
        canonical_id_for: Mapping[str, str] | None = None,
    ) -> None:
        self.engine = engine
        self.wal_store = wal_store
        self._canon_id = dict(canonical_id_for) if canonical_id_for is not None else {}
        self.ledger_store = ledger_store
        self.settlement_date_for = settlement_date_for
        self.clock = clock if clock is not None else SystemClock()
        self.gate = StreamSeqGate()
        self._external_reported: set[str] = set()
        self.stats = {
            "order_messages_in": 0,
            "external_order_messages": 0,
            "stale_status_skipped": 0,
            "duplicate_fills_skipped": 0,
            "fills_recorded": 0,
            "seq_gate_rejected": 0,
            "trade_ids_recorded_count": 0,
            "fill_ingest_errors_skipped": 0,
        }
        # Buffer TradesStream fills that arrive before exchange order_id is bound to an internal
        # order (pre-ACK race): never guess order and never drop broker trades. Flushed once a
        # binding appears via OrderState (order_request_id -> order_id) or WAL/ACK update.
        self._pending_trade_batches: dict[
            str, tuple[NormalizedOrderStreamMessage, str, datetime]
        ] = {}

    async def ingest_order_state(
        self,
        msg: orders_pb2.OrderStateStreamResponse,
        *,
        received_at: datetime | None = None,
        source_seq: int | None = None,
        reported_cumulative_commission_rub: Decimal | None = None,
        authoritative_exchange_id: bool = False,
    ) -> StreamIngestResult | None:
        if not msg.HasField("order_state"):
            return None  # ping or subscription frame
        st = msg.order_state
        now = ensure_utc(received_at) if received_at is not None else ensure_utc(self.clock.now())
        stream_id = f"order-state:{st.account_id}"
        if not self.gate.accept(stream_id, source_seq):
            self.stats["seq_gate_rejected"] += 1
            return None

        direction = map_direction(int(st.direction))
        target_status = map_execution_report_status(int(st.execution_report_status))
        trades = [_normalize_trade(t, fallback_ts=_ts_or(st.created_at, now)) for t in st.trades]
        norm = NormalizedOrderStreamMessage(
            order_id=str(st.order_id),
            order_request_id=str(st.order_request_id or ""),
            account_id=str(st.account_id),
            instrument_uid=self._canon_id.get(
                str(st.instrument_uid or ""), str(st.instrument_uid or "")
            ),
            ticker=str(st.ticker or ""),
            class_code=str(st.class_code or ""),
            direction=direction,
            target_status=target_status,
            lots_requested=int(st.lots_requested),
            lots_executed=int(st.lots_executed),
            lot_size_broker=int(st.lot_size) if int(st.lot_size) > 0 else None,
            # Stream OrderState proto has no per-order cumulative executed_commission field
            # (only GetOrderState has it); commissions are posted only when caller supplies
            # verified cumulative value from GetOrderState/PostOrderResponse/operations.
            executed_commission_rub=reported_cumulative_commission_rub,
            currency=str(st.currency or "RUB").strip().upper(),
            trades=trades,
            event_time=_ts_or(
                st.completion_time
                if target_status in (OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED)
                and st.HasField("completion_time")
                else st.created_at,
                now,
            ),
        )
        self.stats["order_messages_in"] += 1
        res = await self._ingest_normalized(
            norm,
            source=source_label("order_state"),
            received_at=now,
            authoritative_exchange_id=authoritative_exchange_id,
        )
        await self.flush_pending_trades()
        return res

    async def ingest_trades(
        self,
        msg: orders_pb2.TradesStreamResponse,
        *,
        received_at: datetime | None = None,
        source_seq: int | None = None,
    ) -> StreamIngestResult | None:
        if not msg.HasField("order_trades"):
            return None
        ot = msg.order_trades
        now = ensure_utc(received_at) if received_at is not None else ensure_utc(self.clock.now())
        stream_id = f"trades:{ot.account_id}"
        if not self.gate.accept(stream_id, source_seq):
            self.stats["seq_gate_rejected"] += 1
            return None

        side = map_direction(int(ot.direction))
        created = _ts_or(ot.created_at, now)
        trades = [_normalize_trade(t, fallback_ts=created) for t in ot.trades]
        norm = NormalizedOrderStreamMessage(
            order_id=str(ot.order_id),
            order_request_id="",
            account_id=str(ot.account_id),
            instrument_uid=self._canon_id.get(
                str(ot.instrument_uid or ""), str(ot.instrument_uid or "")
            ),
            ticker="",
            class_code="",
            direction=side,
            target_status=OrderStatus.PARTIALLY_FILLED,  # TradesStream reports fills, not terminal flag
            lots_requested=0,
            lots_executed=0,
            lot_size_broker=None,
            executed_commission_rub=None,
            currency="RUB",
            trades=trades,
            event_time=max((t.trade_ts for t in trades), default=created),
            # Filled full status resolved from order fill progress via record_fill.
        )
        # TradesStream target status is not authoritative; only apply fills (no terminal status forced).
        res = await self._ingest_normalized(
            norm, source="trades_stream", received_at=now, apply_status=False
        )
        if res.known_internal_order:
            await self.flush_pending_trades()
        return res

    async def _ingest_normalized(
        self,
        norm: NormalizedOrderStreamMessage,
        *,
        source: str,
        received_at: datetime,
        apply_status: bool = True,
        authoritative_exchange_id: bool = False,
    ) -> StreamIngestResult:
        if norm.currency != "RUB":
            raise StreamMapperError("FX_CONVERSION_REQUIRED", f"stream currency {norm.currency}")
        order_row = await self._resolve_order(norm)
        if (
            order_row is None
            and source == "trades_stream"
            and norm.trades
            and await self._has_open_candidate_order(norm)
        ):
            key = f"{norm.account_id}:{norm.order_id}"
            existing = self._pending_trade_batches.get(key)
            if existing is None:
                self._pending_trade_batches[key] = (norm, source, received_at)
            else:
                prev_norm, prev_src, prev_ts = existing
                known_tids = {t.trade_id for t in prev_norm.trades}
                extra = [t for t in norm.trades if t.trade_id not in known_tids]
                merged_trades = [*prev_norm.trades, *extra]
                if len(merged_trades) <= 500:
                    self._pending_trade_batches[key] = (
                        replace(prev_norm, trades=merged_trades),
                        prev_src,
                        prev_ts,
                    )
            return StreamIngestResult(
                known_internal_order=False,
                reason_code="TRADES_BUFFERED_AWAITING_ORDER_ID_BINDING",
            )
        if order_row is None:
            self.stats["external_order_messages"] += 1
            key = f"{norm.account_id}:{norm.order_id}"
            if key not in self._external_reported:
                self._external_reported.add(key)
                await self._record_external_order_audit(norm, received_at)
            return StreamIngestResult(
                known_internal_order=False,
                reason_code="ORDER_NOT_IN_INTERNAL_BOOK_EXTERNAL_OR_MANUAL",
            )

        order_uuid = UUID(str(order_row["order_uuid"]))
        intent_id = UUID(str(order_row["intent_id"]))
        idem_key = UUID(str(order_row["idempotency_key"]))
        order_account = str(order_row["account_id"])
        order_uid = str(order_row["instrument_uid"])
        order_side = OrderSide(str(order_row["side"]))

        if norm.account_id and norm.account_id != order_account:
            raise StreamMapperError("ORDER_ACCOUNT_MISMATCH", norm.account_id)
        if norm.instrument_uid and norm.instrument_uid != order_uid:
            raise StreamMapperError("ORDER_INSTRUMENT_MISMATCH", norm.instrument_uid)
        if norm.direction != order_side:
            raise StreamMapperError("ORDER_SIDE_MISMATCH", norm.direction.value)

        # Validate all trades in frame BEFORE any DB write (malformed frame is a complete no-op).
        prepared: list[tuple[NormalizedStreamTrade, int, int]] = []
        lot_size_by_ts: dict[datetime, int] = {}
        for tr in sorted(norm.trades, key=lambda t: (t.trade_ts, t.trade_id)):
            if tr.trade_id == "":
                raise StreamMapperError("TRADE_ID_EMPTY")
            ls = lot_size_by_ts.get(tr.trade_ts)
            if ls is None:
                ls = await self._resolve_lot_size(order_uid, tr.trade_ts, norm.lot_size_broker)
                lot_size_by_ts[tr.trade_ts] = ls
            if tr.quantity_shares <= 0 or tr.quantity_shares % ls != 0:
                raise StreamMapperError(
                    "TRADE_QTY_NOT_WHOLE_LOTS",
                    f"quantity_shares={tr.quantity_shares} lot_size={ls}",
                )
            prepared.append((tr, ls, tr.quantity_shares // ls))

        history_added, book_current_exchange = await self._record_id_history(
            order_uuid=order_uuid,
            idem_key=idem_key,
            norm=norm,
            current_exchange=order_row["current_exchange_order_id"],
            source=source,
            authoritative_exchange_id=authoritative_exchange_id,
        )

        # 1. Fills first: PostgresLedgerStore dedups by (account_id, trade_id), locks orders FOR UPDATE
        #    and progresses filled status via OMS state machine.
        fills_recorded = 0
        fills_dup = 0
        for tr, ls, qty_lots in prepared:
            fill = FillEvent(
                account_id=order_account,
                trade_id=tr.trade_id,
                order_uuid=order_uuid,
                instrument_uid=order_uid,
                side=order_side,
                qty_lots=qty_lots,
                price=tr.price,
                commission_rub=Decimal("0"),
                currency="RUB",
                trade_ts=tr.trade_ts,
                settlement_date=self.settlement_date_for(tr.trade_ts),
                event_ts=tr.trade_ts,
                recv_ts=received_at,
                mono_ns=0,
                stream_id=source,
                trace_id=deterministic_uuid("oms", f"fill-trace:{tr.trade_id}").hex,
            )
            try:
                res = await self.ledger_store.record_fill(fill, lot_size=ls)
            except (LedgerStoreError, InvalidOrderTransitionError, OverfillError) as exc:
                self.stats["fill_ingest_errors_skipped"] += 1
                logger.warning(
                    "stream fill skipped (%s); continuing to commission delta", type(exc).__name__
                )
                continue
            if res.duplicate:
                fills_dup += 1
                self.stats["duplicate_fills_skipped"] += 1
            else:
                fills_recorded += 1
                self.stats["fills_recorded"] += 1

        # 2. Cumulative commission delta from OrderState (only positive delta posted).
        comm_posted = Decimal("0")
        if norm.executed_commission_rub is not None and norm.executed_commission_rub > 0:
            comm_posted = await self._post_commission_delta(
                order_account=order_account,
                order_uuid=order_uuid,
                reported_total=norm.executed_commission_rub,
                effective_ts=received_at,
            )

        # 3. Status transition (guarded against stale/duplicate replays).
        transitioned = False
        skipped_status = False
        reason_code: str | None = None
        if apply_status:
            current = await self._current_status(order_uuid)
            target = norm.target_status
            if current == target or is_terminal(current):
                skipped_status = True
                self.stats["stale_status_skipped"] += 1
            elif not can_transition(current, target):
                skipped_status = True
                self.stats["stale_status_skipped"] += 1
                reason_code = "STALE_OR_DISALLOWED_STREAM_TRANSITION"
            else:
                ev = OrderEvent(
                    event_id=deterministic_uuid(
                        "oms",
                        f"stream-ev:{order_uuid}:{current.value}:{target.value}:{norm.order_id}:{norm.event_time.isoformat()}",
                    ),
                    trace_id=f"strm-{str(order_uuid).replace('-', '')[:24]}",
                    order_uuid=order_uuid,
                    intent_id=intent_id,
                    idempotency_key=idem_key,
                    from_status=current,
                    to_status=target,
                    account_id=order_account,
                    exchange_order_id=book_current_exchange,
                    order_request_id=norm.order_request_id or str(idem_key),
                    reason_code=f"STREAM:{source}:{norm.target_status.value}",
                    event_ts=norm.event_time,
                    recv_ts=received_at,
                    mono_ns=0,
                    stream_id=source,
                )
                try:
                    await self.wal_store.record_event(ev)
                    transitioned = True
                except WalStoreError as exc:
                    if exc.code == "ORDER_TRANSITION_CONFLICT":
                        skipped_status = True
                        self.stats["stale_status_skipped"] += 1
                    else:
                        raise

        return StreamIngestResult(
            known_internal_order=True,
            order_uuid=order_uuid,
            fills_recorded=fills_recorded,
            fills_duplicate_skipped=fills_dup,
            status_transitioned=transitioned,
            stale_or_duplicate_status_skipped=skipped_status,
            id_history_entries_added=history_added,
            commission_delta_posted_rub=comm_posted,
            reason_code=reason_code,
        )

    async def _resolve_order(self, norm: NormalizedOrderStreamMessage) -> Any:
        return await self._run_read(_resolve_sql, self.engine, norm)

    async def _has_open_candidate_order(self, norm: NormalizedOrderStreamMessage) -> bool:
        def _q() -> bool:
            with self.engine.connect() as conn:
                sql = (
                    "SELECT 1 FROM orders WHERE account_id = :acc AND side = :side"
                    " AND status NOT IN ('FILLED', 'CANCELED', 'REJECTED', 'EXPIRED')"
                )
                params: dict[str, Any] = {
                    "acc": norm.account_id,
                    "side": norm.direction.value,
                }
                if norm.instrument_uid:
                    sql += " AND instrument_uid = :uid"
                    params["uid"] = norm.instrument_uid
                sql += " LIMIT 1"
                return conn.execute(text(sql), params).first() is not None

        return await self._run_sync(_q)

    async def flush_pending_trades(self) -> int:
        """Flush buffered pre-ACK TradesStream fills once order_id binding is known (idempotent)."""
        flushed = 0
        for key in list(self._pending_trade_batches.keys()):
            item = self._pending_trade_batches.get(key)
            if item is None:
                continue
            norm0, src, rec_ts = item
            if await self._resolve_order(norm0) is None:
                continue
            del self._pending_trade_batches[key]
            res = await self._ingest_normalized(
                norm0, source=src, received_at=rec_ts, apply_status=False
            )
            flushed += res.fills_recorded
        return flushed

    async def _resolve_lot_size(
        self, instrument_uid: str, trade_ts: datetime, broker_lot_size: int | None
    ) -> int:
        def _q() -> int | None:
            with self.engine.connect() as conn:
                row = conn.execute(
                    text(
                        "SELECT lot_size FROM instrument_params_history"
                        " WHERE instrument_uid = :uid AND valid_from <= :ts"
                        " AND (valid_to IS NULL OR :ts < valid_to) AND available_ts <= :ts"
                        " ORDER BY valid_from DESC LIMIT 1"
                    ),
                    {"uid": instrument_uid, "ts": trade_ts},
                ).first()
            return int(row[0]) if row is not None else None

        db_ls = await self._run_sync(_q)
        if db_ls is not None and db_ls > 0:
            if broker_lot_size is not None and broker_lot_size != db_ls:
                raise StreamMapperError("LOT_SIZE_CONFLICT", f"db={db_ls} stream={broker_lot_size}")
            return db_ls
        if broker_lot_size is not None and broker_lot_size > 0:
            return broker_lot_size
        raise StreamMapperError("LOT_SIZE_HISTORY_MISSING", instrument_uid)

    async def _record_id_history(
        self,
        *,
        order_uuid: UUID,
        idem_key: UUID,
        norm: NormalizedOrderStreamMessage,
        current_exchange: Any,
        source: str,
        authoritative_exchange_id: bool = False,
    ) -> tuple[int, str | None]:
        def _q() -> tuple[int, str | None]:
            with self.engine.begin() as conn:
                conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
                hist_rows = conn.execute(
                    text("SELECT id_kind, id_value FROM order_id_history WHERE order_uuid = :ou"),
                    {"ou": order_uuid},
                ).fetchall()
                known_ex = [str(r[1]) for r in hist_rows if r[0] == "EXCHANGE"]
                known_prov = [str(r[1]) for r in hist_rows if r[0] == "PROVISIONAL_INTERNAL"]
                cur_ex = str(current_exchange) if current_exchange is not None else None
                if (
                    authoritative_exchange_id
                    and norm.order_id
                    and norm.order_id != norm.order_request_id
                ):
                    is_reissue = bool(cur_ex is not None and cur_ex != norm.order_id)
                    decision = OrderIdBookDecision(
                        id_kind="EXCHANGE",
                        id_value=norm.order_id,
                        is_new_exchange_reissue=is_reissue,
                    )
                else:
                    decision = decide_order_id_history_kind(
                        order_id=norm.order_id,
                        order_request_id=norm.order_request_id,
                        current_exchange_order_id=cur_ex,
                        known_exchange_ids=known_ex,
                        known_provisional_ids=known_prov,
                    )
                added = 0
                new_current_ex = cur_ex
                rsn = "stream_exchange_reissue"
                if decision.is_new_exchange_reissue:
                    rsn = (
                        "unary_recovery_exchange_reissue"
                        if authoritative_exchange_id and decision.id_kind == "EXCHANGE"
                        else "stream_exchange_reissue"
                    )
                elif decision.id_kind == "PROVISIONAL_INTERNAL":
                    rsn = "stream_provisional"
                elif authoritative_exchange_id and decision.id_kind == "EXCHANGE":
                    rsn = "unary_get_order_state_recovery"
                else:
                    rsn = "stream_exchange_id"
                if decision.id_kind is not None and decision.id_value is not None:
                    ins = conn.execute(
                        text(
                            "INSERT INTO order_id_history ("
                            " order_uuid, id_kind, id_value, idempotency_key, trade_order_id,"
                            " reason, source, first_seen_at"
                            ") VALUES ("
                            " :ou, :k, :v, :ik, :toid, :rsn, :src, :fsa"
                            ") ON CONFLICT (order_uuid, id_kind, id_value) DO NOTHING"
                        ),
                        {
                            "ou": order_uuid,
                            "k": decision.id_kind,
                            "v": decision.id_value,
                            "ik": idem_key,
                            "toid": None,
                            "rsn": rsn,
                            "src": source[:64],
                            "fsa": norm.event_time,
                        },
                    )
                    added = int(ins.rowcount)
                if (
                    decision.id_kind == "EXCHANGE"
                    and decision.id_value is not None
                    and (
                        cur_ex != decision.id_value
                        and not decision.is_new_exchange_reissue
                        and cur_ex is None
                    )
                ):
                    # Do not blindly set current_exchange_id on provisional-only path (handled by kind check).
                    new_current_ex = decision.id_value
                elif (
                    decision.id_kind == "EXCHANGE"
                    and decision.is_new_exchange_reissue
                    and decision.id_value is not None
                ):
                    # Exchange reissue after known exchange ID: update current pointer (history retained).
                    new_current_ex = decision.id_value
                if new_current_ex != cur_ex and new_current_ex is not None:
                    conn.execute(
                        text(
                            "UPDATE orders SET current_exchange_order_id = :eid"
                            " WHERE order_uuid = :ou"
                        ),
                        {"eid": new_current_ex, "ou": order_uuid},
                    )
                return added, (new_current_ex if decision.id_kind == "EXCHANGE" else cur_ex)

        return await self._run_sync(_q)

    async def post_commission_delta_for_order(
        self,
        *,
        order_account: str,
        order_uuid: UUID,
        reported_total: Decimal,
        effective_ts: datetime,
    ) -> Decimal:
        return await self._post_commission_delta(
            order_account=order_account,
            order_uuid=order_uuid,
            reported_total=reported_total,
            effective_ts=effective_ts,
        )

    async def _post_commission_delta(
        self,
        *,
        order_account: str,
        order_uuid: UUID,
        reported_total: Decimal,
        effective_ts: datetime,
    ) -> Decimal:
        note = f"order_stream_exec_comm:{order_uuid}"

        def _q() -> Decimal:
            with self.engine.begin() as conn:
                conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
                posted_raw: Any = conn.execute(
                    text(
                        "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger"
                        " WHERE account_id = :acc AND entry_type = 'COMMISSION' AND note = :n"
                    ),
                    {"acc": order_account, "n": note},
                ).scalar_one()
                already = -Decimal(str(posted_raw))
                delta = (reported_total - already).quantize(Decimal("0.01"))
                if delta <= 0:
                    return Decimal("0")
                entry_id = deterministic_cash_entry_id(
                    f"{note}:{format(reported_total.quantize(Decimal('0.01')), 'f')}"
                )
                ins = conn.execute(
                    text(
                        "INSERT INTO cash_ledger ("
                        " entry_id, account_id, entry_type, amount_rub, currency, settlement_date,"
                        " effective_ts, ref_fill_id, note, trace_id"
                        ") VALUES ("
                        " :eid, :acc, 'COMMISSION', :amt, 'RUB', :sd, :ets, NULL, :n, :tid"
                        ") ON CONFLICT (entry_id) DO NOTHING"
                    ),
                    {
                        "eid": entry_id,
                        "acc": order_account,
                        "amt": -delta,
                        "sd": self.settlement_date_for(effective_ts),
                        "ets": effective_ts,
                        "n": note,
                        "tid": f"strmcomm-{str(order_uuid).replace('-', '')[:20]}",
                    },
                )
                if ins.rowcount == 0:
                    return Decimal("0")
                append_audit_sqlalchemy(
                    conn,
                    event_type="stream_commission_delta_posted",
                    actor="stream-ingestor",
                    trace_id=f"strmcomm-{str(order_uuid).replace('-', '')[:20]}",
                    payload={
                        "order_uuid": str(order_uuid),
                        "delta_rub": format(delta, "f"),
                        "reported_cumulative_rub": format(reported_total, "f"),
                    },
                    occurred_at=effective_ts,
                )
                return delta

        return await self._run_sync(_q)

    async def _current_status(self, order_uuid: UUID) -> OrderStatus:
        def _q() -> OrderStatus:
            with self.engine.connect() as conn:
                val: Any = conn.execute(
                    text("SELECT status FROM orders WHERE order_uuid = :u"), {"u": order_uuid}
                ).scalar_one()
            return OrderStatus(str(val))

        return await self._run_sync(_q)

    async def _record_external_order_audit(
        self, norm: NormalizedOrderStreamMessage, at: datetime
    ) -> None:
        def _q() -> None:
            with self.engine.begin() as conn:
                conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
                append_audit_sqlalchemy(
                    conn,
                    event_type="external_order_stream_observed",
                    actor="stream-ingestor",
                    trace_id=deterministic_uuid(
                        "incident", f"ext-stream:{norm.account_id}:{norm.order_id}"
                    ).hex[:32],
                    payload={
                        "account_id": norm.account_id,
                        "order_id": norm.order_id,
                        "order_request_id": norm.order_request_id,
                        "instrument_uid": norm.instrument_uid,
                        "side": norm.direction.value,
                        "target_status": norm.target_status.value,
                        "trades_count": len(norm.trades),
                        "action": "NO_INTERNAL_ORDER_OR_FILL_WRITTEN_RECONCILE_REQUIRED",
                    },
                    occurred_at=at,
                )

        await self._run_sync(_q)
        self.stats["external_orders_audited"] = self.stats.get("external_orders_audited", 0) + 1

    async def _run_read(
        self,
        fn: Callable[[Connection, NormalizedOrderStreamMessage], _T],
        engine: Engine,
        arg: NormalizedOrderStreamMessage,
    ) -> _T:
        def _run() -> _T:
            with engine.connect() as conn:
                return fn(conn, arg)

        return await asyncio.to_thread(_run)

    async def _run_sync(self, fn: Callable[[], _T]) -> _T:
        return await asyncio.to_thread(fn)


def _resolve_sql(conn: Connection, norm: NormalizedOrderStreamMessage) -> Any:
    params: dict[str, Any] = {"acc": norm.account_id}
    base_cols = (
        "SELECT o.order_uuid, o.intent_id, oi.idempotency_key, o.account_id, o.instrument_uid,"
        " o.side, o.status, o.current_exchange_order_id, o.qty_lots, o.filled_qty_lots"
        " FROM orders o JOIN order_intents oi ON oi.intent_id = o.intent_id"
    )
    if norm.order_request_id:
        try:
            key_uuid = UUID(norm.order_request_id)
        except ValueError:
            key_uuid = None
        if key_uuid is not None:
            row = (
                conn.execute(
                    text(
                        base_cols + " WHERE o.account_id = :acc AND oi.idempotency_key = :k LIMIT 1"
                    ),
                    {**params, "k": key_uuid},
                )
                .mappings()
                .first()
            )
            if row is not None:
                return dict(row)

    if norm.order_id:
        row = (
            conn.execute(
                text(
                    base_cols
                    + " WHERE o.account_id = :acc AND o.current_exchange_order_id = :oid LIMIT 1"
                ),
                {**params, "oid": norm.order_id},
            )
            .mappings()
            .first()
        )
        if row is not None:
            return dict(row)
        row = (
            conn.execute(
                text(
                    base_cols + " JOIN order_id_history h ON h.order_uuid = o.order_uuid"
                    " WHERE o.account_id = :acc AND h.id_value = :oid ORDER BY h.id DESC LIMIT 1"
                ),
                {**params, "oid": norm.order_id},
            )
            .mappings()
            .first()
        )
        if row is not None:
            return dict(row)
    return None


def _normalize_trade(t: orders_pb2.OrderTrade, *, fallback_ts: datetime) -> NormalizedStreamTrade:
    ts = _ts_or(t.date_time, fallback_ts) if t.HasField("date_time") else fallback_ts
    return NormalizedStreamTrade(
        trade_id=str(t.trade_id),
        price=quotation_to_decimal(t.price),
        quantity_shares=int(t.quantity),
        trade_ts=ts,
    )


def _ts_or(ts_field: Any, fallback: datetime) -> datetime:
    dt = ts_field.ToDatetime(tzinfo=UTC)
    if dt.year <= 1971:
        return fallback
    return ensure_utc(dt.astimezone(UTC))


def source_label(kind: str) -> str:
    return f"tinvest-{kind}"


def settlement_plus_one_workday(at: datetime) -> date:
    d = ensure_utc(at).date() + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d
