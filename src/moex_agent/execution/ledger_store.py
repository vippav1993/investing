from __future__ import annotations

import asyncio
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import CashEntryType, OrderSide, OrderStatus
from moex_agent.core.messages import CashLedgerEntry, FillEvent
from moex_agent.oms.state_machine import (
    apply_fill_lots,
    is_terminal,
    status_for_fill_progression,
    transition,
)
from moex_agent.oms.wal import WAL_SYNCHRONOUS_COMMIT_SQL


class LedgerStoreError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class FillStoreResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fill_id: UUID
    duplicate: bool
    order_status: OrderStatus
    position_lots_after: int
    order_filled_lots_after: int


class CashStoreResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    entry_id: UUID
    duplicate: bool


def deterministic_cash_entry_id(dedup_key: str) -> UUID:
    if not dedup_key.strip():
        raise ValueError("dedup_key must be non-empty")
    return deterministic_uuid("ledger", f"cash-entry:{dedup_key}")


class PostgresLedgerStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    async def record_fill(self, fill: FillEvent, *, lot_size: int) -> FillStoreResult:
        return await asyncio.to_thread(self._record_fill, fill, lot_size)

    async def record_cash_entry(self, entry: CashLedgerEntry) -> CashStoreResult:
        return await asyncio.to_thread(self._record_cash_entry, entry)

    async def reserve_cash(
        self,
        *,
        account_id: str,
        order_uuid: UUID,
        amount_rub: Decimal,
        at: datetime,
    ) -> UUID:
        return await asyncio.to_thread(self._reserve_cash, account_id, order_uuid, amount_rub, at)

    async def position_lots(
        self, account_id: str, instrument_uid: str, *, settlement_cutoff: date | None = None
    ) -> int:
        return await asyncio.to_thread(
            self._position_lots, account_id, instrument_uid, settlement_cutoff
        )

    def _record_fill(self, fill: FillEvent, lot_size: int) -> FillStoreResult:
        if lot_size < 1:
            raise LedgerStoreError("LOT_SIZE_INVALID", "lot_size must be >= 1")
        if fill.currency != "RUB":
            raise LedgerStoreError(
                "FX_CONVERSION_REQUIRED", "Only RUB fills can post amount_rub directly"
            )
        fill_id = deterministic_uuid("ledger", f"fill:{fill.account_id}:{fill.trade_id}")
        position_entry_id = deterministic_uuid("ledger", f"position-entry:{fill_id}")
        principal_entry_id = deterministic_cash_entry_id(
            f"trade-principal:{fill.account_id}:{fill.trade_id}"
        )
        commission_entry_id = deterministic_cash_entry_id(
            f"trade-commission:{fill.account_id}:{fill.trade_id}"
        )
        principal = Decimal(fill.qty_lots * lot_size) * fill.price

        with self.engine.begin() as conn:
            conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
            order = conn.execute(
                text(
                    """
SELECT account_id, instrument_uid, side, status, qty_lots, filled_qty_lots
FROM orders WHERE order_uuid = :uuid FOR UPDATE
"""
                ),
                {"uuid": fill.order_uuid},
            ).fetchone()
            if order is None:
                raise LedgerStoreError(
                    "ORDER_MISSING_FOR_FILL", "Fill order_uuid not found in orders"
                )
            if (
                str(order[0]) != fill.account_id
                or str(order[1]) != fill.instrument_uid
                or str(order[2]) != fill.side.value
            ):
                raise LedgerStoreError("FILL_ORDER_MISMATCH", "Fill identity differs from order")
            pre_existing = conn.execute(
                text("SELECT 1 FROM fills WHERE account_id = :account_id AND trade_id = :trade_id"),
                {"account_id": fill.account_id, "trade_id": fill.trade_id},
            ).first()
            if pre_existing is not None:
                return self._existing_fill_result(conn, fill, fill_id)
            current_status = OrderStatus(str(order[3]))
            new_filled = apply_fill_lots(int(order[4]), int(order[5]), fill.qty_lots)
            target_status = status_for_fill_progression(int(order[4]), new_filled)
            new_status = (
                current_status
                if (is_terminal(current_status) or current_status == target_status)
                else transition(current_status, target_status)
            )

            inserted = conn.execute(
                text(
                    """
INSERT INTO fills (
    fill_id, account_id, trade_id, order_uuid, instrument_uid, side,
    qty_lots, price, commission_rub, currency, trade_ts, settlement_date,
    recv_ts, broker_operation_id, trace_id
) VALUES (
    :fill_id, :account_id, :trade_id, :order_uuid, :instrument_uid, :side,
    :qty_lots, :price, :commission_rub, :currency, :trade_ts, :settlement_date,
    :recv_ts, :broker_operation_id, :trace_id
)
ON CONFLICT DO NOTHING
"""
                ),
                {
                    "fill_id": fill_id,
                    "account_id": fill.account_id,
                    "trade_id": fill.trade_id,
                    "order_uuid": fill.order_uuid,
                    "instrument_uid": fill.instrument_uid,
                    "side": fill.side.value,
                    "qty_lots": fill.qty_lots,
                    "price": fill.price,
                    "commission_rub": fill.commission_rub,
                    "currency": fill.currency,
                    "trade_ts": fill.trade_ts,
                    "settlement_date": fill.settlement_date,
                    "recv_ts": fill.recv_ts,
                    "broker_operation_id": fill.broker_operation_id,
                    "trace_id": fill.trace_id,
                },
            )
            if inserted.rowcount == 0:
                return self._existing_fill_result(conn, fill, fill_id)

            delta_lots = fill.qty_lots if fill.side == OrderSide.BUY else -fill.qty_lots
            conn.execute(
                text(
                    """
INSERT INTO position_ledger (
    entry_id, account_id, instrument_uid, fill_id, qty_lots_delta,
    trade_ts, settlement_date, entry_type, trace_id
) VALUES (
    :entry_id, :account_id, :instrument_uid, :fill_id, :delta,
    :trade_ts, :settlement_date, 'TRADE', :trace_id
)
"""
                ),
                {
                    "entry_id": position_entry_id,
                    "account_id": fill.account_id,
                    "instrument_uid": fill.instrument_uid,
                    "fill_id": fill_id,
                    "delta": delta_lots,
                    "trade_ts": fill.trade_ts,
                    "settlement_date": fill.settlement_date,
                    "trace_id": fill.trace_id,
                },
            )
            self._insert_cash_posting(
                conn,
                entry_id=principal_entry_id,
                entry_type=CashEntryType.TRADE_PRINCIPAL,
                amount_rub=-principal if fill.side == OrderSide.BUY else principal,
                settlement_date=fill.settlement_date,
                effective_ts=fill.trade_ts,
                ref_fill_id=fill_id,
                note=None,
                account_id=fill.account_id,
                trace_id=fill.trace_id,
            )
            if fill.commission_rub > 0:
                self._insert_cash_posting(
                    conn,
                    entry_id=commission_entry_id,
                    entry_type=CashEntryType.COMMISSION,
                    amount_rub=-fill.commission_rub,
                    settlement_date=fill.settlement_date,
                    effective_ts=fill.trade_ts,
                    ref_fill_id=fill_id,
                    note=None,
                    account_id=fill.account_id,
                    trace_id=fill.trace_id,
                )

            if fill.side == OrderSide.BUY:
                reservation = conn.execute(
                    text(
                        """
SELECT reservation_id, amount_rub FROM cash_reservations
WHERE order_uuid = :uuid AND status = 'ACTIVE' FOR UPDATE
"""
                    ),
                    {"uuid": fill.order_uuid},
                ).fetchone()
                if reservation is not None:
                    remaining_amount = max(Decimal("0"), Decimal(str(reservation[1])) - principal)
                    if new_status == OrderStatus.FILLED or remaining_amount <= 0:
                        conn.execute(
                            text(
                                """
UPDATE cash_reservations
SET status = 'CONSUMED', closed_at = :at
WHERE reservation_id = :rid
"""
                            ),
                            {"at": fill.trade_ts, "rid": reservation[0]},
                        )
                    else:
                        conn.execute(
                            text(
                                "UPDATE cash_reservations SET amount_rub = :amount WHERE reservation_id = :rid"
                            ),
                            {"amount": remaining_amount, "rid": reservation[0]},
                        )

            conn.execute(
                text(
                    "UPDATE orders SET status = :status, updated_at = :at WHERE order_uuid = :uuid"
                ),
                {"status": new_status.value, "at": fill.trade_ts, "uuid": fill.order_uuid},
            )
            if new_status == OrderStatus.FILLED:
                conn.execute(
                    text(
                        "UPDATE cash_reservations SET status = 'CONSUMED', closed_at = :at"
                        " WHERE order_uuid = :uuid AND status = 'ACTIVE'"
                    ),
                    {"at": fill.trade_ts, "uuid": fill.order_uuid},
                )
            append_audit_sqlalchemy(
                conn,
                event_type="fill_recorded",
                actor="ledger-service",
                trace_id=fill.trace_id,
                payload={
                    "fill_id": str(fill_id),
                    "account_id": fill.account_id,
                    "trade_id": fill.trade_id,
                    "order_uuid": str(fill.order_uuid),
                    "qty_lots": fill.qty_lots,
                    "side": fill.side.value,
                },
                occurred_at=fill.recv_ts,
            )
            position_after = self._position_lots_conn(
                conn, fill.account_id, fill.instrument_uid, None
            )
            return FillStoreResult(
                fill_id=fill_id,
                duplicate=False,
                order_status=new_status,
                position_lots_after=position_after,
                order_filled_lots_after=new_filled,
            )

    def _existing_fill_result(
        self, conn: Connection, fill: FillEvent, expected_fill_id: UUID
    ) -> FillStoreResult:
        row = conn.execute(
            text(
                """
SELECT fill_id, order_uuid, instrument_uid, side, qty_lots, price, commission_rub
FROM fills WHERE account_id = :account_id AND trade_id = :trade_id
"""
            ),
            {"account_id": fill.account_id, "trade_id": fill.trade_id},
        ).fetchone()
        if row is None:
            raise LedgerStoreError(
                "FILL_UNIQUE_CONFLICT", "Fill conflict without account/trade row"
            )
        expected = (
            fill.order_uuid,
            fill.instrument_uid,
            fill.side.value,
            fill.qty_lots,
            fill.price,
            fill.commission_rub,
        )
        if UUID(str(row[0])) != expected_fill_id or tuple(row[1:]) != expected:
            raise LedgerStoreError(
                "DUPLICATE_TRADE_ID_CONFLICT", "trade_id reused with different fill"
            )
        order = conn.execute(
            text("SELECT status, filled_qty_lots FROM orders WHERE order_uuid = :uuid"),
            {"uuid": fill.order_uuid},
        ).fetchone()
        if order is None:
            raise LedgerStoreError("ORDER_MISSING_FOR_FILL", "Order missing on duplicate fill")
        return FillStoreResult(
            fill_id=expected_fill_id,
            duplicate=True,
            order_status=OrderStatus(str(order[0])),
            position_lots_after=self._position_lots_conn(
                conn, fill.account_id, fill.instrument_uid, None
            ),
            order_filled_lots_after=int(order[1]),
        )

    def _record_cash_entry(self, entry: CashLedgerEntry) -> CashStoreResult:
        if entry.currency != "RUB":
            raise LedgerStoreError(
                "FX_CONVERSION_REQUIRED", "Cash ledger entry must already be in RUB"
            )
        with self.engine.begin() as conn:
            conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
            inserted = self._insert_cash_posting(
                conn,
                entry_id=entry.entry_id,
                entry_type=entry.entry_type,
                amount_rub=entry.amount_rub,
                settlement_date=entry.settlement_date,
                effective_ts=entry.effective_ts,
                ref_fill_id=entry.ref_fill_id,
                note=entry.note,
                account_id=entry.account_id,
                trace_id=entry.trace_id,
            )
            if not inserted:
                row = conn.execute(
                    text(
                        """
SELECT entry_type, amount_rub, settlement_date, ref_fill_id
FROM cash_ledger WHERE entry_id = :entry_id
"""
                    ),
                    {"entry_id": entry.entry_id},
                ).fetchone()
                expected = (
                    entry.entry_type.value,
                    entry.amount_rub,
                    entry.settlement_date,
                    entry.ref_fill_id,
                )
                if row is None or tuple(row) != expected:
                    raise LedgerStoreError(
                        "CASH_ENTRY_CONFLICT", "Cash entry id reused with different posting"
                    )
                return CashStoreResult(entry_id=entry.entry_id, duplicate=True)
            append_audit_sqlalchemy(
                conn,
                event_type="cash_ledger_recorded",
                actor="ledger-service",
                trace_id=entry.trace_id,
                payload={
                    "entry_id": str(entry.entry_id),
                    "entry_type": entry.entry_type.value,
                    "amount_rub": format(entry.amount_rub, "f"),
                },
                occurred_at=entry.effective_ts,
            )
            return CashStoreResult(entry_id=entry.entry_id, duplicate=False)

    def _reserve_cash(
        self, account_id: str, order_uuid: UUID, amount_rub: Decimal, at: datetime
    ) -> UUID:
        if amount_rub <= 0:
            raise LedgerStoreError(
                "RESERVATION_AMOUNT_INVALID", "Reservation amount must be positive"
            )
        reservation_id = deterministic_uuid("ledger", f"reservation:{order_uuid}")
        with self.engine.begin() as conn:
            order = conn.execute(
                text("SELECT account_id, status FROM orders WHERE order_uuid = :uuid FOR UPDATE"),
                {"uuid": order_uuid},
            ).fetchone()
            if order is None or str(order[0]) != account_id:
                raise LedgerStoreError(
                    "RESERVATION_ORDER_INVALID", "Reservation order/account mismatch"
                )
            if OrderStatus(str(order[1])) in (
                OrderStatus.FILLED,
                OrderStatus.CANCELED,
                OrderStatus.REJECTED,
                OrderStatus.EXPIRED,
            ):
                raise LedgerStoreError(
                    "RESERVATION_ORDER_TERMINAL", "Cannot reserve for terminal order"
                )
            existing = conn.execute(
                text(
                    "SELECT reservation_id, amount_rub FROM cash_reservations WHERE order_uuid = :uuid AND status = 'ACTIVE'"
                ),
                {"uuid": order_uuid},
            ).fetchone()
            if existing is not None:
                if Decimal(str(existing[1])) != amount_rub:
                    raise LedgerStoreError(
                        "RESERVATION_CONFLICT", "Active reservation already has another amount"
                    )
                return UUID(str(existing[0]))
            conn.execute(
                text(
                    """
INSERT INTO cash_reservations (
    reservation_id, account_id, order_uuid, amount_rub, status, created_at
) VALUES (
    :rid, :account_id, :order_uuid, :amount_rub, 'ACTIVE', :created_at
)
"""
                ),
                {
                    "rid": reservation_id,
                    "account_id": account_id,
                    "order_uuid": order_uuid,
                    "amount_rub": amount_rub,
                    "created_at": at,
                },
            )
        return reservation_id

    def _position_lots(
        self, account_id: str, instrument_uid: str, settlement_cutoff: date | None
    ) -> int:
        with self.engine.connect() as conn:
            return self._position_lots_conn(conn, account_id, instrument_uid, settlement_cutoff)

    @staticmethod
    def _position_lots_conn(
        conn: Connection, account_id: str, instrument_uid: str, settlement_cutoff: date | None
    ) -> int:
        if settlement_cutoff is None:
            row = conn.execute(
                text(
                    """
SELECT COALESCE(SUM(qty_lots_delta), 0)::bigint
FROM position_ledger WHERE account_id = :account_id AND instrument_uid = :instrument_uid
"""
                ),
                {"account_id": account_id, "instrument_uid": instrument_uid},
            ).fetchone()
        else:
            row = conn.execute(
                text(
                    """
SELECT COALESCE(SUM(qty_lots_delta), 0)::bigint
FROM position_ledger
WHERE account_id = :account_id AND instrument_uid = :instrument_uid
  AND settlement_date <= :settlement_cutoff
"""
                ),
                {
                    "account_id": account_id,
                    "instrument_uid": instrument_uid,
                    "settlement_cutoff": settlement_cutoff,
                },
            ).fetchone()
        return int(row[0]) if row is not None else 0

    @staticmethod
    def _insert_cash_posting(
        conn: Connection,
        *,
        entry_id: UUID,
        entry_type: CashEntryType,
        amount_rub: Decimal,
        settlement_date: date,
        effective_ts: datetime,
        ref_fill_id: UUID | None,
        note: str | None,
        account_id: str,
        trace_id: str,
    ) -> bool:
        result = conn.execute(
            text(
                """
INSERT INTO cash_ledger (
    entry_id, account_id, entry_type, amount_rub, currency,
    settlement_date, effective_ts, ref_fill_id, note, trace_id
) VALUES (
    :entry_id, :account_id, :entry_type, :amount_rub, 'RUB',
    :settlement_date, :effective_ts, :ref_fill_id, :note, :trace_id
)
ON CONFLICT (entry_id) DO NOTHING
"""
            ),
            {
                "entry_id": entry_id,
                "account_id": account_id,
                "entry_type": entry_type.value,
                "amount_rub": amount_rub,
                "settlement_date": settlement_date,
                "effective_ts": effective_ts,
                "ref_fill_id": ref_fill_id,
                "note": note,
                "trace_id": trace_id,
            },
        )
        return result.rowcount == 1
