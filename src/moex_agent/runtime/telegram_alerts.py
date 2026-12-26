"""Reliable L1/risk push notifications to whitelisted Telegram chats via PostgreSQL outbox.

Design (no schema changes; uses only existing `outbox_events`, `kill_switch_events`, `reconcile_incidents`,
`order_events`, `audit_log` tables and existing `moex_app` privileges SELECT/INSERT/UPDATE):
- `collect_once` reads real DB events (kill-switch mode changes, new reconcile incidents, entries into
  SUBMISSION_UNKNOWN) and inserts into `outbox_events` under topic `telegram_risk_alert` with a UNIQUE
  `dedup_key` derived from the immutable source primary key via `insert_outbox_event_sql`
  (`ON CONFLICT (dedup_key) DO NOTHING`). Scans run on a bounded lookback window; deduplication is
  guaranteed durably by PostgreSQL `UNIQUE(dedup_key)`, so process restarts never duplicate alerts and
  never lose events between reading and persisting a separate cursor.
- Unlike `OutboxRelay` (which marks `published_at` right after in-memory `queue.put`), `dispatch_once`
  marks `published_at` ONLY AFTER HTTP delivery succeeded to every currently whitelisted chat — holding
  NO database transaction open during HTTP. Per-recipient progress is stored in `headers.delivered_chat_ids`
  so a recipient that already got the alert never receives it again on retry, even if another recipient failed.
- `attempts` is incremented durably on failed attempts and bounded by `max_attempts`; when exhausted the row
  keeps `published_at IS NULL` (honestly undelivered in DB), `headers.delivery_status='EXHAUSTED_UNDELIVERED'`
  and gets exactly one `telegram_risk_alert_delivery_exhausted` audit row. No infinite Telegram spam storm.
- Messages are PLAIN TEXT without `parse_mode` and WITHOUT inline keyboards/callback buttons: tapping a
  risk notification can never place or approve an order. Recipients are ONLY `config.chat_ids` (whitelist).
  Only exception type names (never raw exception strings, URLs or tokens) are written to DB/logs.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.engine import Engine

from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.time import ClockPort, SystemClock, ensure_utc
from moex_agent.oms.wal import WAL_SYNCHRONOUS_COMMIT_SQL
from moex_agent.runtime.outbox import insert_outbox_event_sql
from moex_agent.runtime.telegram_l2 import TelegramBotApiClient

logger = logging.getLogger(__name__)

RISK_ALERT_TOPIC = "telegram_risk_alert"


class TelegramRiskAlertConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    chat_ids: frozenset[int]
    scan_window_seconds: float = Field(default=3600.0, gt=0, le=86400)
    batch_size: int = Field(default=20, ge=1, le=200)
    max_attempts: int = Field(default=8, ge=1, le=100)
    poll_interval_seconds: float = Field(default=3.0, gt=0, le=300)
    collect_limit_per_source: int = Field(default=200, ge=1, le=5000)

    @field_validator("chat_ids", mode="before")
    @classmethod
    def _validate_chats(cls, v: Any) -> frozenset[int]:
        if not isinstance(v, (list, tuple, set, frozenset)):
            raise ValueError("chat_ids must be a collection of int chat IDs")
        items = list(v)
        for c in items:
            if not isinstance(c, int) or isinstance(c, bool):
                raise ValueError("chat_ids entries must be integers (bool is not allowed)")
        out = frozenset(items)
        if not out or len(out) > 20:
            raise ValueError("chat_ids whitelist must contain between 1 and 20 unique chat IDs")
        return out


@dataclass
class TelegramRiskAlertStats:
    collect_runs: int = 0
    outbox_inserted: int = 0
    dispatch_runs: int = 0
    delivered_messages: int = 0
    partial_delivery_updates: int = 0
    failed_attempts: int = 0
    exhausted_alerts: int = 0
    last_error_type: str | None = None


def format_risk_alert_message(payload: Mapping[str, Any], *, outbox_id: int) -> str:
    kind = str(payload.get("kind") or "")
    tag = f"\nID уведомления: {outbox_id}"
    if kind == "KILL_SWITCH":
        prev_mode = str(payload.get("previous_mode") or "?")
        mode = str(payload.get("mode") or "?")
        reason = str(payload.get("reason_code") or "?")
        tclass = str(payload.get("trigger_class") or "?")
        at = str(payload.get("triggered_at") or "?")
        return (
            f"[KILL-SWITCH] Изменён режим защиты: {prev_mode} → {mode}\n"
            f"Причина: {reason} (класс {tclass})\n"
            f"Время (UTC): {at}\n"
            "При режиме отличном от NORMAL новые входы ограничены или запрещены. "
            "Самостоятельная разблокировка без сверки не выполняется."
            f"{tag}"
        )
    if kind == "RECONCILE_INCIDENT":
        sev = str(payload.get("severity") or "CRITICAL")
        ikind = str(payload.get("incident_kind") or "?")
        acc = str(payload.get("account_id") or "?")
        at = str(payload.get("detected_at") or "?")
        iid = str(payload.get("incident_id") or "?")
        return (
            f"[СВЕРКА С БРОКЕРОМ] Расхождение учёта ({sev})\n"
            f"Тип расхождения: {ikind}\n"
            f"Счёт: {acc}\n"
            f"Обнаружено (UTC): {at}\n"
            f"Инцидент: {iid}\n"
            "Молчаливая перезапись учёта брокером не выполнялась. Проверьте /dashboard и сверку."
            f"{tag}"
        )
    if kind == "SUBMISSION_UNKNOWN":
        acc = str(payload.get("account_id") or "?")
        ou = str(payload.get("order_uuid") or "?")
        ex = payload.get("exchange_order_id")
        ex_txt = str(ex) if ex else "пока неизвестен"
        at = str(payload.get("occurred_at") or "?")
        rsn = str(payload.get("reason_code") or "?")
        return (
            "[ОРДЕР: ИСХОД НЕИЗВЕСТЕН] Заявка перешла в SUBMISSION_UNKNOWN\n"
            f"Счёт: {acc}\n"
            f"Биржевой ID: {ex_txt}\n"
            f"Время (UTC): {at}\n"
            f"Код причины: {rsn}\n"
            f"Order UUID: {ou}\n"
            "Повторная отправка той же заявки ЗАПРЕЩЕНА. Нужна проверка факта заявки у брокера "
            "через GetOrderState/восстановление при перезапуске."
            f"{tag}"
        )
    return f"[УВЕДОМЛЕНИЕ СИСТЕМЫ] Событие {kind or 'UNKNOWN'}{tag}"


class TelegramRiskAlertLoop:
    def __init__(
        self,
        engine: Engine,
        *,
        config: TelegramRiskAlertConfig,
        bot_client: TelegramBotApiClient | None = None,
        send_fn: Callable[[int, str], Awaitable[None]] | None = None,
        clock: ClockPort | None = None,
    ) -> None:
        if (bot_client is None and send_fn is None) or (
            bot_client is not None and send_fn is not None
        ):
            raise ValueError("Provide exactly one of bot_client or send_fn")
        self.engine = engine
        self.config = config
        self.clock = clock if clock is not None else SystemClock()
        if send_fn is not None:
            self._send_fn = send_fn
        elif bot_client is not None:
            self._send_fn = bot_client.send_message
        else:
            raise ValueError("bot_client or send_fn required")
        self.stats = TelegramRiskAlertStats()
        self._dispatch_lock = asyncio.Lock()

    async def collect_once(self) -> int:
        return await asyncio.to_thread(self._collect_sync)

    async def dispatch_once(self) -> int:
        async with self._dispatch_lock:
            return await self._dispatch_inner()

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await self.collect_once()
                await self.dispatch_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.stats.last_error_type = type(exc).__name__
                logger.warning("Telegram risk alert cycle error (%s)", type(exc).__name__)
            with suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.config.poll_interval_seconds)

    def _collect_sync(self) -> int:
        now = ensure_utc(self.clock.now())
        since = now - timedelta(seconds=self.config.scan_window_seconds)
        lim = self.config.collect_limit_per_source
        inserted = 0
        with self.engine.begin() as conn:
            conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))

            ks_rows = (
                conn.execute(
                    text(
                        "SELECT kill_event_id, mode, previous_mode, reason_code, trigger_class, triggered_at"
                        " FROM kill_switch_events"
                        " WHERE mode <> previous_mode AND triggered_at >= :since"
                        " ORDER BY triggered_at ASC, kill_event_id ASC LIMIT :lim"
                    ),
                    {"since": since, "lim": lim},
                )
                .mappings()
                .all()
            )
            for r in ks_rows:
                kid = str(r["kill_event_id"])
                dk = f"{RISK_ALERT_TOPIC}:ks:{kid}"
                if insert_outbox_event_sql(
                    conn,
                    topic=RISK_ALERT_TOPIC,
                    message_key=dk,
                    dedup_key=dk,
                    payload={
                        "kind": "KILL_SWITCH",
                        "kill_event_id": kid,
                        "mode": str(r["mode"]),
                        "previous_mode": str(r["previous_mode"]),
                        "reason_code": str(r["reason_code"]),
                        "trigger_class": str(r["trigger_class"]),
                        "triggered_at": ensure_utc(r["triggered_at"]).isoformat(),
                    },
                ):
                    inserted += 1

            inc_rows = (
                conn.execute(
                    text(
                        "SELECT incident_id, account_id, kind, severity, detected_at"
                        " FROM reconcile_incidents WHERE detected_at >= :since"
                        " ORDER BY detected_at ASC, incident_id ASC LIMIT :lim"
                    ),
                    {"since": since, "lim": lim},
                )
                .mappings()
                .all()
            )
            for r in inc_rows:
                iid = str(r["incident_id"])
                dk = f"{RISK_ALERT_TOPIC}:inc:{iid}"
                if insert_outbox_event_sql(
                    conn,
                    topic=RISK_ALERT_TOPIC,
                    message_key=dk,
                    dedup_key=dk,
                    payload={
                        "kind": "RECONCILE_INCIDENT",
                        "incident_id": iid,
                        "account_id": str(r["account_id"]),
                        "incident_kind": str(r["kind"]),
                        "severity": str(r["severity"]),
                        "detected_at": ensure_utc(r["detected_at"]).isoformat(),
                    },
                ):
                    inserted += 1

            su_rows = (
                conn.execute(
                    text(
                        "SELECT order_event_id, order_uuid, account_id, exchange_order_id,"
                        " reason_code, recv_ts FROM order_events"
                        " WHERE to_status = 'SUBMISSION_UNKNOWN' AND recv_ts >= :since"
                        " ORDER BY ingest_seq ASC LIMIT :lim"
                    ),
                    {"since": since, "lim": lim},
                )
                .mappings()
                .all()
            )
            for r in su_rows:
                eid = str(r["order_event_id"])
                dk = f"{RISK_ALERT_TOPIC}:subunk:{eid}"
                if insert_outbox_event_sql(
                    conn,
                    topic=RISK_ALERT_TOPIC,
                    message_key=dk,
                    dedup_key=dk,
                    payload={
                        "kind": "SUBMISSION_UNKNOWN",
                        "order_event_id": eid,
                        "order_uuid": str(r["order_uuid"]),
                        "account_id": str(r["account_id"]),
                        "exchange_order_id": str(r["exchange_order_id"])
                        if r["exchange_order_id"]
                        else None,
                        "reason_code": str(r["reason_code"] or ""),
                        "occurred_at": ensure_utc(r["recv_ts"]).isoformat(),
                    },
                ):
                    inserted += 1

        self.stats.collect_runs += 1
        self.stats.outbox_inserted += inserted
        return inserted

    async def _dispatch_inner(self) -> int:
        rows = await asyncio.to_thread(self._claim_dispatch_batch_sync)
        self.stats.dispatch_runs += 1
        delivered_total = 0
        allowed: set[int] = set(self.config.chat_ids)

        for row in rows:
            outbox_id = int(row["outbox_id"])
            headers = dict(row["headers"] or {})
            raw_delivered = headers.get("delivered_chat_ids", [])
            already = {
                int(c)
                for c in (raw_delivered if isinstance(raw_delivered, list) else [])
                if isinstance(c, int) and not isinstance(c, bool)
            }
            done_set = already & allowed
            todo = sorted(allowed - done_set)
            text_value = format_risk_alert_message(dict(row["payload"]), outbox_id=outbox_id)
            last_err_type: str | None = None

            for chat_id in todo:
                try:
                    await self._send_fn(chat_id, text_value)
                    done_set.add(chat_id)
                except Exception as exc:
                    last_err_type = type(exc).__name__
                    self.stats.failed_attempts += 1
                    self.stats.last_error_type = last_err_type
                    logger.warning(
                        "Risk alert delivery failed for outbox_id=%s (%s)",
                        outbox_id,
                        last_err_type,
                    )

            all_delivered = len(allowed - done_set) == 0
            new_attempts = int(row["attempts"]) + 1
            exhausted = (not all_delivered) and (new_attempts >= self.config.max_attempts)
            wrote, newly_marked_published = await asyncio.to_thread(
                self._record_delivery_sync,
                outbox_id=outbox_id,
                expected_attempts=int(row["attempts"]),
                new_attempts=new_attempts,
                delivered_chat_ids=sorted(done_set),
                all_delivered=all_delivered,
                exhausted=exhausted,
                last_err_type=last_err_type,
            )
            if not wrote:
                continue
            if newly_marked_published:
                self.stats.delivered_messages += 1
                delivered_total += 1
            else:
                self.stats.partial_delivery_updates += 1
                if exhausted:
                    self.stats.exhausted_alerts += 1

        return delivered_total

    def _claim_dispatch_batch_sync(self) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = (
                conn.execute(
                    text(
                        "SELECT outbox_id, payload, headers, attempts"
                        " FROM outbox_events"
                        " WHERE topic = :t AND published_at IS NULL AND attempts < :max_a"
                        " ORDER BY outbox_id ASC LIMIT :bs"
                    ),
                    {
                        "t": RISK_ALERT_TOPIC,
                        "max_a": self.config.max_attempts,
                        "bs": self.config.batch_size,
                    },
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def _record_delivery_sync(
        self,
        *,
        outbox_id: int,
        expected_attempts: int,
        new_attempts: int,
        delivered_chat_ids: list[int],
        all_delivered: bool,
        exhausted: bool,
        last_err_type: str | None,
    ) -> tuple[bool, bool]:
        now = ensure_utc(self.clock.now())
        with self.engine.begin() as conn:
            conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
            headers: dict[str, Any] = {
                "delivered_chat_ids": delivered_chat_ids,
                "delivery_status": (
                    "DELIVERED"
                    if all_delivered
                    else ("EXHAUSTED_UNDELIVERED" if exhausted else "RETRYING")
                ),
            }
            if last_err_type is not None:
                headers["last_error_type"] = last_err_type

            stmt = text(
                "UPDATE outbox_events SET"
                " published_at = CASE WHEN :pub THEN statement_timestamp() ELSE NULL END,"
                " attempts = :att, headers = CAST(:h AS jsonb)"
                " WHERE outbox_id = :oid AND published_at IS NULL AND attempts = :exp_att"
            )
            upd = conn.execute(
                stmt,
                {
                    "pub": all_delivered,
                    "att": 0 if all_delivered else new_attempts,
                    "h": json.dumps(headers, ensure_ascii=False, sort_keys=True),
                    "oid": outbox_id,
                    "exp_att": expected_attempts,
                },
            )
            if upd.rowcount != 1:
                return False, False

            if exhausted:
                exists = conn.execute(
                    text(
                        "SELECT 1 FROM audit_log WHERE event_type = :et"
                        " AND payload->>'outbox_id' = :oid LIMIT 1"
                    ),
                    {"et": "telegram_risk_alert_delivery_exhausted", "oid": str(outbox_id)},
                ).first()
                if exists is None:
                    append_audit_sqlalchemy(
                        conn,
                        event_type="telegram_risk_alert_delivery_exhausted",
                        actor="telegram-risk-alerts",
                        trace_id=deterministic_uuid(
                            "ledger", f"risk-alert-exhaust:{outbox_id}"
                        ).hex,
                        payload={
                            "outbox_id": str(outbox_id),
                            "attempts": new_attempts,
                            "delivered_chat_count": len(delivered_chat_ids),
                        },
                        occurred_at=now,
                    )
            return True, all_delivered
