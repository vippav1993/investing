"""Dead man's switch / heartbeat watchdog transitioning kill-switch to HALT_NEW.

Pure decision function ``evaluate_watchdog`` + PostgreSQL applier ``PostgresWatchdog``
using ``risk.kill_switch.apply_kill_switch_trigger`` (technical HALT_NEW with cooldown >= 15 m),
optimistic ``state_version`` locking, ``kill_switch_events`` and hash-chained ``audit_log``.
Never auto-resets kill-switch back to NORMAL (reset stays human/reconcile gated).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Literal, Self, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import KillSwitchMode
from moex_agent.core.time import MSK
from moex_agent.risk.kill_switch import (
    TECH_HALT_TRIGGERS,
    KillSwitchSnapshot,
    TriggerClass,
    apply_kill_switch_trigger,
)
from moex_agent.runtime.telemetry import HEALTH_SNAPSHOT_EVENT_TYPE


class WatchdogError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class WatchdogConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    threshold_seconds: Decimal = Field(gt=0)
    tech_cooldown_minutes: int = Field(default=15, ge=15)
    trigger_code: str = "TECH_STREAM_STALE"
    heartbeat_event_type: str = HEALTH_SNAPSHOT_EVENT_TYPE
    future_tolerance_seconds: Decimal = Field(default=Decimal("5"), ge=0)

    @model_validator(mode="after")
    def check_trigger_in_tech_set(self) -> Self:
        if self.trigger_code not in TECH_HALT_TRIGGERS:
            raise ValueError("watchdog trigger_code must be a known technical HALT_NEW trigger")
        return self


class WatchdogDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    should_trigger: bool
    reason_code: str
    mode_action: Literal["NONE", "HALT_NEW"]
    heartbeat_age_seconds: Decimal | None
    threshold_seconds: Decimal
    main_session_active: bool
    previous_mode: KillSwitchMode


class WatchdogRunResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    triggered: bool
    reason_code: str
    kill_switch_mode_before: str
    kill_switch_mode_after: str
    state_version_after: int
    heartbeat_age_seconds: Decimal | None
    main_session_active: bool
    evaluated_at: datetime
    alert_delivered: bool | None = None
    alert_error: str | None = None


def evaluate_watchdog(
    *,
    main_session_active: bool,
    heartbeat_age_seconds: float | Decimal | None,
    current_mode: KillSwitchMode,
    config: WatchdogConfig,
    service_started_age_seconds: float | Decimal | None = None,
) -> WatchdogDecision:
    age: Decimal | None = (
        Decimal(str(heartbeat_age_seconds)) if heartbeat_age_seconds is not None else None
    )
    threshold = config.threshold_seconds

    def decide(should: bool, reason: str) -> WatchdogDecision:
        return WatchdogDecision(
            should_trigger=should,
            reason_code=reason,
            mode_action="HALT_NEW" if should else "NONE",
            heartbeat_age_seconds=age,
            threshold_seconds=threshold,
            main_session_active=main_session_active,
            previous_mode=current_mode,
        )

    if current_mode != KillSwitchMode.NORMAL:
        return decide(False, "WATCHDOG_ALREADY_NON_NORMAL")
    if not main_session_active:
        return decide(False, "WATCHDOG_OUTSIDE_MAIN_SESSION")
    if age is None:
        if service_started_age_seconds is not None:
            started_age = Decimal(str(service_started_age_seconds))
            if started_age <= threshold:
                return decide(False, "WATCHDOG_BOOT_GRACE")
        return decide(True, "WATCHDOG_HEARTBEAT_MISSING")
    if age < -config.future_tolerance_seconds:
        return decide(True, "WATCHDOG_HEARTBEAT_FUTURE_TIMESTAMP")
    if age > threshold:
        return decide(True, "WATCHDOG_HEARTBEAT_STALE")
    return decide(False, "WATCHDOG_HEARTBEAT_FRESH")


class PostgresWatchdog:
    def __init__(
        self,
        engine: Engine,
        config: WatchdogConfig,
        *,
        alert_fn: Callable[[str], None] | None = None,
    ) -> None:
        self._engine = engine
        self._config = config
        self._alert_fn = alert_fn

    async def run_once(
        self,
        *,
        main_session_active: bool | None = None,
        service_started_age_seconds: float | Decimal | None = None,
    ) -> WatchdogRunResult:
        return await asyncio.to_thread(
            self._run_once_sync, main_session_active, service_started_age_seconds
        )

    def _run_once_sync(
        self,
        main_session_active: bool | None,
        service_started_age_seconds: float | Decimal | None,
    ) -> WatchdogRunResult:
        alert_text: str | None = None
        with self._engine.begin() as conn:
            conn.execute(text("SET LOCAL synchronous_commit = on"))
            row = conn.execute(
                text(
                    "SELECT mode, trigger_class, trigger_code, triggered_at, cooldown_until,"
                    " last_reconcile_clean_at, acknowledged_by, state_version"
                    " FROM kill_switch_state WHERE id = 1 FOR UPDATE"
                )
            ).fetchone()
            if row is None:
                raise WatchdogError("KS_SINGLETON_MISSING", "kill_switch_state id=1 missing")
            current = KillSwitchSnapshot(
                mode=KillSwitchMode(str(row[0])),
                trigger_class=cast(TriggerClass, str(row[1])),
                trigger_code=str(row[2]),
                triggered_at=row[3],
                cooldown_until=row[4],
                last_reconcile_clean_at=row[5],
                acknowledged_by=str(row[6]) if row[6] is not None else None,
                state_version=int(row[7]),
            )
            db_now, age_raw = conn.execute(
                text(
                    "SELECT clock_timestamp(), ("
                    "  SELECT EXTRACT(EPOCH FROM (clock_timestamp() - MAX(occurred_at)))"
                    "  FROM audit_log WHERE event_type = :et"
                    " )"
                ),
                {"et": self._config.heartbeat_event_type},
            ).one()
            if not isinstance(db_now, datetime):
                raise WatchdogError("WATCHDOG_CLOCK_INVALID", "clock_timestamp() not datetime")
            age_seconds: Decimal | None = Decimal(str(age_raw)) if age_raw is not None else None
            main_active = (
                main_session_active
                if main_session_active is not None
                else self._session_active_from_db(conn, db_now)
            )
            decision = evaluate_watchdog(
                main_session_active=main_active,
                heartbeat_age_seconds=age_seconds,
                current_mode=current.mode,
                config=self._config,
                service_started_age_seconds=service_started_age_seconds,
            )
            if not decision.should_trigger:
                return WatchdogRunResult(
                    triggered=False,
                    reason_code=decision.reason_code,
                    kill_switch_mode_before=current.mode.value,
                    kill_switch_mode_after=current.mode.value,
                    state_version_after=current.state_version,
                    heartbeat_age_seconds=decision.heartbeat_age_seconds,
                    main_session_active=main_active,
                    evaluated_at=db_now,
                )

            updated = apply_kill_switch_trigger(
                current,
                trigger_code=self._config.trigger_code,
                occurred_at=db_now,
                tech_cooldown_minutes=self._config.tech_cooldown_minutes,
            )
            if updated.state_version == current.state_version:
                return WatchdogRunResult(
                    triggered=False,
                    reason_code="WATCHDOG_POLICY_NOOP_NON_NORMAL",
                    kill_switch_mode_before=current.mode.value,
                    kill_switch_mode_after=current.mode.value,
                    state_version_after=current.state_version,
                    heartbeat_age_seconds=decision.heartbeat_age_seconds,
                    main_session_active=main_active,
                    evaluated_at=db_now,
                )

            limits_row = conn.execute(
                text("SELECT limits_sha256 FROM kill_switch_state WHERE id = 1")
            )
            limits_sha = limits_row.scalar_one_or_none()

            upd = conn.execute(
                text(
                    "UPDATE kill_switch_state SET mode = :mode, trigger_class = :tclass,"
                    " trigger_code = :tcode, triggered_at = :tat, cooldown_until = :cool,"
                    " acknowledged_by = :ack, state_version = :new_v, updated_at = :now"
                    " WHERE id = 1 AND state_version = :old_v"
                ),
                {
                    "mode": updated.mode.value,
                    "tclass": updated.trigger_class,
                    "tcode": updated.trigger_code,
                    "tat": updated.triggered_at,
                    "cool": updated.cooldown_until,
                    "ack": updated.acknowledged_by,
                    "new_v": updated.state_version,
                    "now": db_now,
                    "old_v": current.state_version,
                },
            )
            if upd.rowcount != 1:
                raise WatchdogError("KS_OPTIMISTIC_LOCK_CONFLICT", "concurrent kill-switch update")

            trace_id = f"watchdog-ks-{updated.state_version}"
            conn.execute(
                text(
                    "INSERT INTO kill_switch_events ("
                    " kill_event_id, mode, previous_mode, reason_code, trigger_class,"
                    " triggered_at, cooldown_until, acknowledged_by, limits_sha256, trace_id"
                    ") VALUES ("
                    " :eid, :mode, :pmode, :reason, :tclass,"
                    " :tat, :cool, :ack, :lsha, :tid"
                    ")"
                ),
                {
                    "eid": deterministic_uuid(
                        "incident", f"ks:{updated.state_version}:{updated.trigger_code}"
                    ),
                    "mode": updated.mode.value,
                    "pmode": current.mode.value,
                    "reason": updated.trigger_code,
                    "tclass": updated.trigger_class,
                    "tat": updated.triggered_at,
                    "cool": updated.cooldown_until,
                    "ack": updated.acknowledged_by,
                    "lsha": str(limits_sha) if limits_sha is not None else None,
                    "tid": trace_id,
                },
            )
            append_audit_sqlalchemy(
                conn,
                event_type="watchdog_halt_new",
                actor="watchdog",
                trace_id=trace_id,
                payload={
                    "reason_code": decision.reason_code,
                    "trigger_code": updated.trigger_code,
                    "previous_mode": current.mode.value,
                    "new_mode": updated.mode.value,
                    "state_version": updated.state_version,
                    "heartbeat_age_seconds": (
                        format(decision.heartbeat_age_seconds, "f")
                        if decision.heartbeat_age_seconds is not None
                        else None
                    ),
                    "threshold_seconds": format(self._config.threshold_seconds, "f"),
                },
                occurred_at=db_now,
            )
            alert_text = (
                f"WATCHDOG: перевод kill-switch в HALT_NEW. Причина: {decision.reason_code}. "
                f"Возраст heartbeat: {decision.heartbeat_age_seconds} сек "
                f"(порог {self._config.threshold_seconds} сек). "
                "Требуется чистая сверка и cooldown перед сбросом."
            )

        result = WatchdogRunResult(
            triggered=True,
            reason_code=decision.reason_code,
            kill_switch_mode_before=current.mode.value,
            kill_switch_mode_after=updated.mode.value,
            state_version_after=updated.state_version,
            heartbeat_age_seconds=decision.heartbeat_age_seconds,
            main_session_active=main_active,
            evaluated_at=db_now,
        )
        if alert_text is not None and self._alert_fn is not None:
            try:
                self._alert_fn(alert_text)
                return result.model_copy(update={"alert_delivered": True})
            except Exception as exc:
                return result.model_copy(
                    update={"alert_delivered": False, "alert_error": type(exc).__name__}
                )
        return result

    @staticmethod
    def _session_active_from_db(conn: Connection, db_now: datetime) -> bool:
        row = conn.execute(
            text(
                "SELECT COUNT(*)::bigint AS total,"
                " COUNT(*) FILTER (WHERE start_ts <= :now AND end_ts > :now)::bigint AS active"
                " FROM session_intervals"
                " WHERE session_profile = 'main' AND available_ts <= :now"
            ),
            {"now": db_now},
        ).first()
        if row is not None and int(row[0]) > 0:
            return int(row[1]) > 0
        msk = db_now.astimezone(MSK)
        if msk.weekday() >= 5:
            return False
        minutes = msk.hour * 60 + msk.minute
        return (10 * 60) <= minutes < (18 * 60 + 40)
