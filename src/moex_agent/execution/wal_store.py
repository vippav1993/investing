from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

import yaml
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.determinism import canonical_model_hash, deterministic_uuid
from moex_agent.core.enums import AssetType, OrderStatus
from moex_agent.core.messages import OrderEvent, OrderIntent, RiskDecision
from moex_agent.core.signal import Signal
from moex_agent.core.time import ClockPort, SystemClock
from moex_agent.oms.state_machine import can_transition, is_terminal
from moex_agent.oms.wal import WAL_SYNCHRONOUS_COMMIT_SQL
from moex_agent.risk.kernel import OrderIntentLineage
from moex_agent.risk.limits import RiskLimits, compute_limits_sha256

AuditAppendFn = Callable[..., str]


class WalStoreError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class PostgresWalStore:
    def __init__(
        self,
        engine: Engine,
        *,
        limits: RiskLimits,
        limits_yaml_text: str | None = None,
        clock: ClockPort | None = None,
        audit_append: AuditAppendFn = append_audit_sqlalchemy,
        default_asset_type: AssetType = AssetType.EQUITY,
    ) -> None:
        self.engine = engine
        self.limits = limits
        self.limits_sha256 = compute_limits_sha256(limits)
        self.limits_yaml_text = limits_yaml_text or yaml.safe_dump(
            limits.model_dump(mode="json"), sort_keys=False, allow_unicode=True
        )
        self.clock = clock if clock is not None else SystemClock()
        self.audit_append = audit_append
        self.default_asset_type = default_asset_type

    async def save_signal_and_decision(self, signal: Signal, decision: RiskDecision) -> None:
        await asyncio.to_thread(self._save_signal_and_decision, signal, decision)

    async def commit_intent(
        self,
        intent: OrderIntent,
        decision: RiskDecision,
        lineage: OrderIntentLineage | None = None,
    ) -> None:
        await asyncio.to_thread(self._commit_intent, intent, decision, lineage)

    async def is_committed(self, intent: OrderIntent) -> bool:
        return await asyncio.to_thread(self._is_committed, intent)

    async def record_event(self, event: OrderEvent) -> None:
        await asyncio.to_thread(self._record_event, event)

    async def record_broker_rpc_outcome(self, event: OrderEvent) -> OrderStatus:
        """Atomically record a unary RPC outcome against authoritative DB order status.

        Resolves unary-vs-stream races under ``SELECT ... FOR UPDATE OF o``:
        - terminal DB status is never overwritten by a late RPC response;
        - already-reached target status is an idempotent no-op;
        - late ``ACKED`` after stream ``PARTIALLY_FILLED`` is treated as superseded;
        - otherwise a valid FSM transition from current DB status is recorded.
        """
        return await asyncio.to_thread(self._record_broker_rpc_outcome, event)

    def _save_signal_and_decision(self, signal: Signal, decision: RiskDecision) -> None:
        if decision.signal_id != signal.signal_id:
            raise WalStoreError("DECISION_SIGNAL_MISMATCH", "Decision belongs to another signal")
        if decision.limits_sha256 != self.limits_sha256:
            raise WalStoreError(
                "LIMITS_HASH_MISMATCH", "Decision limits hash differs from configured limits"
            )
        signal_hash = canonical_model_hash(signal)
        signal_trace = deterministic_uuid("strategy", f"trace:{signal.signal_id}").hex
        signal_payload = signal.model_dump(mode="json")
        limits_payload = self.limits.model_dump(mode="json")
        with self.engine.begin() as conn:
            conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
            self._ensure_instrument(conn, signal, self.default_asset_type)
            conn.execute(
                text(
                    """
INSERT INTO risk_limits_versions (
    id, kind, version, sha256, limits_json, yaml_text, approved_by, is_active
) VALUES (
    :id, 'RISK_LIMITS', :version, :sha, CAST(:limits_json AS jsonb), :yaml_text, 'system:phase1-wal', FALSE
)
ON CONFLICT (sha256) DO NOTHING
"""
                ),
                {
                    "id": deterministic_uuid("experiment", f"risk-limits:{self.limits_sha256}"),
                    "version": self.limits.version,
                    "sha": self.limits_sha256,
                    "limits_json": json.dumps(limits_payload, ensure_ascii=False, sort_keys=True),
                    "yaml_text": self.limits_yaml_text,
                },
            )
            version_row = conn.execute(
                text("SELECT version FROM risk_limits_versions WHERE sha256 = :sha"),
                {"sha": self.limits_sha256},
            ).fetchone()
            if version_row is None or int(version_row[0]) != self.limits.version:
                raise WalStoreError("LIMITS_VERSION_CONFLICT", "Limits hash/version conflict")

            conn.execute(
                text(
                    """
INSERT INTO signals (
    signal_id, strategy_id, code_version, source, instrument_uid, ticker, class_code,
    direction, horizon_seconds, generated_at, data_asof, valid_until, ref_price,
    max_entry_price, min_entry_price, risk_budget_rub, invalidation_price, invalidation_note,
    confidence, evidence_refs, schema_version, signal_hash, trace_id
) VALUES (
    :signal_id, :strategy_id, :code_version, :source, :instrument_uid, :ticker, :class_code,
    :direction, :horizon_seconds, :generated_at, :data_asof, :valid_until, :ref_price,
    :max_entry_price, :min_entry_price, :risk_budget_rub, :invalidation_price, :invalidation_note,
    :confidence, CAST(:evidence_refs AS jsonb), :schema_version, :signal_hash, :trace_id
)
ON CONFLICT (signal_id) DO NOTHING
"""
                ),
                {
                    "signal_id": signal.signal_id,
                    "strategy_id": signal.strategy_id,
                    "code_version": signal.code_version,
                    "source": signal.source.value,
                    "instrument_uid": signal.instrument_uid,
                    "ticker": signal.ticker,
                    "class_code": signal.class_code,
                    "direction": signal.direction.value,
                    "horizon_seconds": signal.horizon_seconds,
                    "generated_at": signal.generated_at,
                    "data_asof": signal.data_asof,
                    "valid_until": signal.valid_until,
                    "ref_price": signal.ref_price,
                    "max_entry_price": signal.max_entry_price,
                    "min_entry_price": signal.min_entry_price,
                    "risk_budget_rub": signal.risk_budget_rub,
                    "invalidation_price": signal.invalidation_price,
                    "invalidation_note": signal.invalidation_note,
                    "confidence": signal.confidence,
                    "evidence_refs": json.dumps(signal_payload["evidence_refs"]),
                    "schema_version": signal.schema_version,
                    "signal_hash": signal_hash,
                    "trace_id": signal_trace,
                },
            )
            stored_signal = conn.execute(
                text("SELECT signal_hash FROM signals WHERE signal_id = :sid"),
                {"sid": signal.signal_id},
            ).fetchone()
            if stored_signal is None or str(stored_signal[0]) != signal_hash:
                raise WalStoreError(
                    "SIGNAL_IMMUTABLE_CONFLICT", "signal_id reused with different Signal"
                )

            decision_payload = decision.model_dump(mode="json")
            conn.execute(
                text(
                    """
INSERT INTO risk_decisions (
    decision_id, signal_id, approved, rule_codes, qty_lots, limit_price, position_effect,
    limits_sha256, state_hash, kill_switch, autonomy, decided_at, trace_id
) VALUES (
    :decision_id, :signal_id, :approved, CAST(:rule_codes AS jsonb), :qty_lots, :limit_price, :position_effect,
    :limits_sha256, :state_hash, :kill_switch, :autonomy, :decided_at, :trace_id
)
ON CONFLICT (decision_id) DO NOTHING
"""
                ),
                {
                    "decision_id": decision.decision_id,
                    "signal_id": decision.signal_id,
                    "approved": decision.approved,
                    "rule_codes": json.dumps(decision_payload["rule_codes"]),
                    "qty_lots": decision.qty_lots,
                    "limit_price": decision.limit_price,
                    "position_effect": decision.position_effect.value,
                    "limits_sha256": decision.limits_sha256,
                    "state_hash": decision.state_hash,
                    "kill_switch": decision.kill_switch.value,
                    "autonomy": decision.autonomy.value,
                    "decided_at": decision.decided_at,
                    "trace_id": decision.trace_id,
                },
            )
            stored_decision = conn.execute(
                text(
                    """
SELECT signal_id, approved, qty_lots, limit_price, limits_sha256, state_hash
FROM risk_decisions WHERE decision_id = :did
"""
                ),
                {"did": decision.decision_id},
            ).fetchone()
            expected = (
                decision.signal_id,
                decision.approved,
                decision.qty_lots,
                decision.limit_price,
                decision.limits_sha256,
                decision.state_hash,
            )
            if stored_decision is None or tuple(stored_decision) != expected:
                raise WalStoreError(
                    "DECISION_IMMUTABLE_CONFLICT", "decision_id reused with different RiskDecision"
                )

    def _commit_intent(
        self,
        intent: OrderIntent,
        decision: RiskDecision,
        lineage: OrderIntentLineage | None,
    ) -> None:
        self._validate_intent_for_decision(intent, decision)
        resolved_lineage = self._validate_lineage(intent, lineage)
        now = self.clock.now()
        order_uuid = _order_uuid(intent)

        with self.engine.begin() as conn:
            conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
            if resolved_lineage.retry_seq > 0:
                parent = conn.execute(
                    text(
                        "SELECT root_intent_id, retry_seq FROM order_intents WHERE intent_id = :pid"
                    ),
                    {"pid": resolved_lineage.parent_intent_id},
                ).fetchone()
                if parent is None:
                    raise WalStoreError("PARENT_INTENT_MISSING", "Parent intent is not in WAL")
                parent_root = UUID(str(parent[0]))
                if (
                    parent_root != resolved_lineage.root_intent_id
                    or int(parent[1]) >= resolved_lineage.retry_seq
                ):
                    raise WalStoreError(
                        "RETRY_LINEAGE_INVALID", "Retry root/retry_seq does not follow parent"
                    )

            result = conn.execute(
                text(
                    """
INSERT INTO order_intents (
    intent_id, root_intent_id, parent_intent_id, retry_seq, idempotency_key,
    signal_id, risk_decision_id, limits_sha256, account_id, instrument_uid,
    side, position_effect, qty_lots, limit_price, order_type, time_in_force, price_kind,
    confirm_margin_trade, margin_trading_verified, created_at, expires_at, wal_committed_at, trace_id
) VALUES (
    :intent_id, :root_intent_id, :parent_intent_id, :retry_seq, :idempotency_key,
    :signal_id, :risk_decision_id, :limits_sha256, :account_id, :instrument_uid,
    :side, :position_effect, :qty_lots, :limit_price, :order_type, :time_in_force, :price_kind,
    :confirm_margin_trade, :margin_trading_verified, :created_at, :expires_at, :wal_committed_at, :trace_id
)
ON CONFLICT (idempotency_key) DO NOTHING
"""
                ),
                {
                    "intent_id": intent.intent_id,
                    "root_intent_id": resolved_lineage.root_intent_id,
                    "parent_intent_id": resolved_lineage.parent_intent_id,
                    "retry_seq": resolved_lineage.retry_seq,
                    "idempotency_key": intent.idempotency_key,
                    "signal_id": intent.signal_id,
                    "risk_decision_id": decision.decision_id,
                    "limits_sha256": decision.limits_sha256,
                    "account_id": intent.account_id,
                    "instrument_uid": intent.instrument_uid,
                    "side": intent.side.value,
                    "position_effect": intent.position_effect.value,
                    "qty_lots": intent.qty_lots,
                    "limit_price": intent.limit_price,
                    "order_type": intent.order_type.value,
                    "time_in_force": intent.time_in_force.value,
                    "price_kind": intent.price_kind.value,
                    "confirm_margin_trade": intent.confirm_margin_trade,
                    "margin_trading_verified": intent.margin_trading_verified,
                    "created_at": intent.created_at,
                    "expires_at": intent.expires_at,
                    "wal_committed_at": now,
                    "trace_id": intent.trace_id,
                },
            )
            if result.rowcount == 0:
                self._verify_existing_intent(conn, intent, decision, resolved_lineage)
                return

            inserted_order = conn.execute(
                text(
                    """
INSERT INTO orders (
    order_uuid, intent_id, account_id, instrument_uid, side, position_effect,
    status, qty_lots, filled_qty_lots, limit_price, created_at, updated_at, trace_id
) VALUES (
    :order_uuid, :intent_id, :account_id, :instrument_uid, :side, :position_effect,
    'WAL_WRITTEN', :qty_lots, 0, :limit_price, :created_at, :updated_at, :trace_id
)
ON CONFLICT (order_uuid) DO NOTHING
"""
                ),
                {
                    "order_uuid": order_uuid,
                    "intent_id": intent.intent_id,
                    "account_id": intent.account_id,
                    "instrument_uid": intent.instrument_uid,
                    "side": intent.side.value,
                    "position_effect": intent.position_effect.value,
                    "qty_lots": intent.qty_lots,
                    "limit_price": intent.limit_price,
                    "created_at": intent.created_at,
                    "updated_at": now,
                    "trace_id": intent.trace_id,
                },
            )
            if inserted_order.rowcount == 0:
                raise WalStoreError(
                    "ORDER_UUID_CONFLICT", "order_uuid already exists for another intent"
                )

            initial_events = [
                _make_order_event(
                    intent=intent,
                    order_uuid=order_uuid,
                    from_status=OrderStatus.CREATED,
                    to_status=OrderStatus.RISK_APPROVED,
                    at=decision.decided_at,
                    mono_ns=self.clock.monotonic_ns(),
                    reason="RISK_APPROVED",
                ),
                _make_order_event(
                    intent=intent,
                    order_uuid=order_uuid,
                    from_status=OrderStatus.RISK_APPROVED,
                    to_status=OrderStatus.WAL_WRITTEN,
                    at=now,
                    mono_ns=self.clock.monotonic_ns(),
                    reason="WAL_COMMITTED",
                ),
            ]
            for event in initial_events:
                self._insert_event_and_outbox(conn, event)

            payload_hash = canonical_model_hash(intent)
            self._insert_outbox(
                conn,
                topic="oms.order_intent.wal",
                dedup_key=f"wal:{intent.idempotency_key}",
                payload={
                    "intent": intent.model_dump(mode="json"),
                    "decision_id": str(decision.decision_id),
                    "lineage": resolved_lineage.model_dump(mode="json"),
                    "payload_sha256": payload_hash,
                },
            )
            self.audit_append(
                conn,
                event_type="order_intent_wal_committed",
                actor="ems-wal",
                trace_id=intent.trace_id,
                payload={
                    "intent_id": str(intent.intent_id),
                    "order_uuid": str(order_uuid),
                    "decision_id": str(decision.decision_id),
                    "idempotency_key": str(intent.idempotency_key),
                    "payload_sha256": payload_hash,
                },
                occurred_at=now,
            )

    def _is_committed(self, intent: OrderIntent) -> bool:
        with self.engine.connect() as conn:
            row = conn.execute(
                text(
                    """
SELECT oi.wal_committed_at, o.order_uuid
FROM order_intents oi
LEFT JOIN orders o ON o.intent_id = oi.intent_id
WHERE oi.intent_id = :iid
"""
                ),
                {"iid": intent.intent_id},
            ).fetchone()
        return row is not None and row[0] is not None and row[1] is not None

    def _record_event(self, event: OrderEvent) -> None:
        with self.engine.begin() as conn:
            conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
            order = conn.execute(
                text(
                    """
SELECT o.intent_id, oi.idempotency_key, o.account_id, o.status
FROM orders o
JOIN order_intents oi ON oi.intent_id = o.intent_id
WHERE o.order_uuid = :uuid
FOR UPDATE OF o
"""
                ),
                {"uuid": event.order_uuid},
            ).fetchone()
            if order is None:
                raise WalStoreError("ORDER_NOT_FOUND", "Cannot record event for missing order")
            if (
                UUID(str(order[0])) != event.intent_id
                or UUID(str(order[1])) != event.idempotency_key
                or str(order[2]) != event.account_id
            ):
                raise WalStoreError(
                    "EVENT_ORDER_MISMATCH", "OrderEvent identity does not match order"
                )

            existing = conn.execute(
                text("SELECT from_status, to_status FROM order_events WHERE order_event_id = :eid"),
                {"eid": event.event_id},
            ).fetchone()
            if existing is not None:
                if (str(existing[0]), str(existing[1])) != (
                    event.from_status.value,
                    event.to_status.value,
                ):
                    raise WalStoreError(
                        "EVENT_ID_CONFLICT", "order_event_id reused with different event"
                    )
                return

            current_status = OrderStatus(str(order[3]))
            if current_status != event.from_status or not can_transition(
                current_status, event.to_status
            ):
                raise WalStoreError(
                    "ORDER_TRANSITION_CONFLICT",
                    f"Event {event.from_status.value}->{event.to_status.value} incompatible with {current_status.value}",
                )

            self._insert_event_and_outbox(conn, event)
            conn.execute(
                text(
                    """
UPDATE orders
SET status = :status, current_exchange_order_id = COALESCE(:exchange_id, current_exchange_order_id),
    trade_order_id = COALESCE(:trade_order_id, trade_order_id), updated_at = :updated_at
WHERE order_uuid = :order_uuid
"""
                ),
                {
                    "status": event.to_status.value,
                    "exchange_id": event.exchange_order_id,
                    "trade_order_id": event.trade_order_id,
                    "updated_at": event.recv_ts,
                    "order_uuid": event.order_uuid,
                },
            )
            if event.to_status in (
                OrderStatus.CANCELED,
                OrderStatus.REJECTED,
                OrderStatus.EXPIRED,
            ):
                conn.execute(
                    text(
                        """
UPDATE cash_reservations
SET status = 'RELEASED', closed_at = :closed_at
WHERE order_uuid = :order_uuid AND status = 'ACTIVE'
"""
                    ),
                    {"closed_at": event.recv_ts, "order_uuid": event.order_uuid},
                )
            elif event.to_status == OrderStatus.FILLED:
                conn.execute(
                    text(
                        """
UPDATE cash_reservations
SET status = 'CONSUMED', closed_at = :closed_at
WHERE order_uuid = :order_uuid AND status = 'ACTIVE'
"""
                    ),
                    {"closed_at": event.recv_ts, "order_uuid": event.order_uuid},
                )
            self.audit_append(
                conn,
                event_type="order_event_recorded",
                actor="oms-wal",
                trace_id=event.trace_id,
                payload={
                    "order_event_id": str(event.event_id),
                    "order_uuid": str(event.order_uuid),
                    "from_status": event.from_status.value,
                    "to_status": event.to_status.value,
                },
                occurred_at=event.recv_ts,
            )

    def _record_broker_rpc_outcome(self, event: OrderEvent) -> OrderStatus:
        with self.engine.begin() as conn:
            conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
            order = conn.execute(
                text(
                    "SELECT o.intent_id, oi.idempotency_key, o.account_id, o.status"
                    " FROM orders o JOIN order_intents oi ON oi.intent_id = o.intent_id"
                    " WHERE o.order_uuid = :uuid FOR UPDATE OF o"
                ),
                {"uuid": event.order_uuid},
            ).fetchone()
            if order is None:
                raise WalStoreError(
                    "ORDER_NOT_FOUND", "Cannot record RPC outcome for missing order"
                )
            if (
                UUID(str(order[0])) != event.intent_id
                or UUID(str(order[1])) != event.idempotency_key
                or str(order[2]) != event.account_id
            ):
                raise WalStoreError("EVENT_ORDER_MISMATCH", "RPC event identity mismatch")

            current = OrderStatus(str(order[3]))
            target = event.to_status
            skip_reason: str | None = None
            if is_terminal(current):
                skip_reason = "TERMINAL_STATUS_PRESERVED"
            elif current == target:
                skip_reason = "ALREADY_AT_TARGET"
            elif target == OrderStatus.ACKED and current == OrderStatus.PARTIALLY_FILLED:
                skip_reason = "LATE_ACK_SUPERSEDED_BY_STREAM_FILL"
            elif not can_transition(current, target):
                raise WalStoreError(
                    "ORDER_TRANSITION_CONFLICT",
                    f"RPC outcome {target.value} incompatible with DB {current.value}",
                )

            if skip_reason is not None:
                self.audit_append(
                    conn,
                    event_type="broker_rpc_outcome_superseded",
                    actor="oms-wal-rpc-reconcile",
                    trace_id=event.trace_id,
                    payload={
                        "order_uuid": str(event.order_uuid),
                        "current_status": current.value,
                        "rpc_target_status": target.value,
                        "reason": skip_reason,
                    },
                    occurred_at=event.recv_ts,
                )
                return current

            resolved = event.model_copy(
                update={
                    "from_status": current,
                    "event_id": deterministic_uuid(
                        "paper",
                        f"rpc-outcome:{event.order_uuid}:{current.value}:{target.value}:{event.event_id}",
                    ),
                }
            )
            self._insert_event_and_outbox(conn, resolved)
            conn.execute(
                text(
                    "UPDATE orders SET status = :status,"
                    " current_exchange_order_id = COALESCE(:exchange_id, current_exchange_order_id),"
                    " trade_order_id = COALESCE(:trade_order_id, trade_order_id),"
                    " updated_at = :updated_at WHERE order_uuid = :order_uuid"
                ),
                {
                    "status": target.value,
                    "exchange_id": resolved.exchange_order_id,
                    "trade_order_id": resolved.trade_order_id,
                    "updated_at": resolved.recv_ts,
                    "order_uuid": resolved.order_uuid,
                },
            )
            if target in (OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED):
                conn.execute(
                    text(
                        "UPDATE cash_reservations SET status = 'RELEASED', closed_at = :closed_at"
                        " WHERE order_uuid = :order_uuid AND status = 'ACTIVE'"
                    ),
                    {"closed_at": resolved.recv_ts, "order_uuid": resolved.order_uuid},
                )
            elif target == OrderStatus.FILLED:
                conn.execute(
                    text(
                        "UPDATE cash_reservations SET status = 'CONSUMED', closed_at = :closed_at"
                        " WHERE order_uuid = :order_uuid AND status = 'ACTIVE'"
                    ),
                    {"closed_at": resolved.recv_ts, "order_uuid": resolved.order_uuid},
                )
            self.audit_append(
                conn,
                event_type="order_rpc_outcome_recorded",
                actor="oms-wal-rpc-reconcile",
                trace_id=resolved.trace_id,
                payload={
                    "order_event_id": str(resolved.event_id),
                    "order_uuid": str(resolved.order_uuid),
                    "from_status": current.value,
                    "to_status": target.value,
                },
                occurred_at=resolved.recv_ts,
            )
            return target

    def _ensure_instrument(self, conn: Connection, signal: Signal, asset_type: AssetType) -> None:
        conn.execute(
            text(
                """
INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type)
VALUES (:uid, :ticker, :class_code, :asset_type)
ON CONFLICT (instrument_uid) DO NOTHING
"""
            ),
            {
                "uid": signal.instrument_uid,
                "ticker": signal.ticker,
                "class_code": signal.class_code,
                "asset_type": asset_type.value,
            },
        )
        row = conn.execute(
            text(
                "SELECT ticker, class_code, asset_type FROM instruments WHERE instrument_uid = :uid"
            ),
            {"uid": signal.instrument_uid},
        ).fetchone()
        if row is None or (str(row[0]), str(row[1]), str(row[2])) != (
            signal.ticker,
            signal.class_code,
            asset_type.value,
        ):
            raise WalStoreError("INSTRUMENT_IDENTITY_CONFLICT", "Instrument UID identity mismatch")

    def _verify_existing_intent(
        self,
        conn: Connection,
        intent: OrderIntent,
        decision: RiskDecision,
        lineage: OrderIntentLineage,
    ) -> None:
        row = conn.execute(
            text(
                """
SELECT intent_id, signal_id, risk_decision_id, limits_sha256, account_id, instrument_uid,
       side, position_effect, qty_lots, limit_price, order_type, time_in_force, price_kind,
       confirm_margin_trade, margin_trading_verified, created_at, expires_at,
       root_intent_id, parent_intent_id, retry_seq
FROM order_intents WHERE idempotency_key = :key
"""
            ),
            {"key": intent.idempotency_key},
        ).fetchone()
        expected = (
            intent.intent_id,
            intent.signal_id,
            decision.decision_id,
            decision.limits_sha256,
            intent.account_id,
            intent.instrument_uid,
            intent.side.value,
            intent.position_effect.value,
            intent.qty_lots,
            intent.limit_price,
            intent.order_type.value,
            intent.time_in_force.value,
            intent.price_kind.value,
            intent.confirm_margin_trade,
            intent.margin_trading_verified,
            intent.created_at,
            intent.expires_at,
            lineage.root_intent_id,
            lineage.parent_intent_id,
            lineage.retry_seq,
        )
        if row is None or tuple(row) != expected:
            raise WalStoreError(
                "IDEMPOTENCY_PAYLOAD_CONFLICT", "Idempotency key reused with different payload"
            )

    @staticmethod
    def _validate_intent_for_decision(intent: OrderIntent, decision: RiskDecision) -> None:
        if (
            not decision.approved
            or intent.signal_id != decision.signal_id
            or intent.qty_lots != decision.qty_lots
            or intent.limit_price != decision.limit_price
            or intent.position_effect != decision.position_effect
        ):
            raise WalStoreError("INTENT_DECISION_MISMATCH", "Intent differs from approved decision")

    @staticmethod
    def _validate_lineage(
        intent: OrderIntent, lineage: OrderIntentLineage | None
    ) -> OrderIntentLineage:
        resolved = lineage or OrderIntentLineage(root_intent_id=intent.intent_id)
        if resolved.retry_seq == 0:
            if resolved.root_intent_id != intent.intent_id or resolved.parent_intent_id is not None:
                raise WalStoreError("ROOT_LINEAGE_INVALID", "Initial intent must be its own root")
        elif resolved.root_intent_id == intent.intent_id or resolved.parent_intent_id is None:
            raise WalStoreError(
                "RETRY_LINEAGE_INVALID", "Retry lineage requires distinct root and parent"
            )
        return resolved

    @staticmethod
    def _insert_event_and_outbox(conn: Connection, event: OrderEvent) -> None:
        conn.execute(
            text(
                """
INSERT INTO order_events (
    order_event_id, order_uuid, intent_id, idempotency_key, from_status, to_status,
    account_id, exchange_order_id, order_request_id, trade_order_id, event_ts,
    recv_ts, mono_ns, stream_id, source_seq, reason_code, trace_id
) VALUES (
    :event_id, :order_uuid, :intent_id, :idempotency_key, :from_status, :to_status,
    :account_id, :exchange_order_id, :order_request_id, :trade_order_id, :event_ts,
    :recv_ts, :mono_ns, :stream_id, :source_seq, :reason_code, :trace_id
)
ON CONFLICT (order_event_id) DO NOTHING
"""
            ),
            {
                "event_id": event.event_id,
                "order_uuid": event.order_uuid,
                "intent_id": event.intent_id,
                "idempotency_key": event.idempotency_key,
                "from_status": event.from_status.value,
                "to_status": event.to_status.value,
                "account_id": event.account_id,
                "exchange_order_id": event.exchange_order_id,
                "order_request_id": event.order_request_id,
                "trade_order_id": event.trade_order_id,
                "event_ts": event.event_ts,
                "recv_ts": event.recv_ts,
                "mono_ns": event.mono_ns,
                "stream_id": event.stream_id,
                "source_seq": event.source_seq,
                "reason_code": event.reason_code,
                "trace_id": event.trace_id,
            },
        )
        PostgresWalStore._insert_outbox(
            conn,
            topic="oms.order_event",
            dedup_key=f"order-event:{event.event_id}",
            payload=event.model_dump(mode="json"),
        )

    @staticmethod
    def _insert_outbox(
        conn: Connection, *, topic: str, dedup_key: str, payload: Mapping[str, Any]
    ) -> None:
        conn.execute(
            text(
                """
INSERT INTO outbox_events (topic, message_key, payload, headers, dedup_key)
VALUES (:topic, :message_key, CAST(:payload AS jsonb), '{}'::jsonb, :dedup_key)
ON CONFLICT (dedup_key) DO NOTHING
"""
            ),
            {
                "topic": topic,
                "message_key": dedup_key,
                "payload": json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
                "dedup_key": dedup_key,
            },
        )


def _make_order_event(
    *,
    intent: OrderIntent,
    order_uuid: UUID,
    from_status: OrderStatus,
    to_status: OrderStatus,
    at: datetime,
    mono_ns: int,
    reason: str,
) -> OrderEvent:
    return OrderEvent(
        event_id=deterministic_uuid(
            "paper", f"order-event:{order_uuid}:{from_status.value}:{to_status.value}"
        ),
        trace_id=intent.trace_id,
        order_uuid=order_uuid,
        intent_id=intent.intent_id,
        idempotency_key=intent.idempotency_key,
        from_status=from_status,
        to_status=to_status,
        account_id=intent.account_id,
        order_request_id=str(intent.idempotency_key),
        event_ts=at,
        reason_code=reason,
        recv_ts=at,
        mono_ns=mono_ns,
        stream_id="postgres-wal",
    )


def _order_uuid(intent: OrderIntent) -> UUID:
    return deterministic_uuid("paper", f"order:{intent.intent_id}")
