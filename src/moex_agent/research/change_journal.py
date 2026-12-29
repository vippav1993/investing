"""Append-only human-in-the-loop journal for quant proposals, candidates and deployments.

Storage: existing append-only table `audit_log` via `append_audit_sqlalchemy` (hash chain +
advisory xact lock, NO schema migration). Live trading config and risk_limits.yaml are NEVER
modified by these functions. Approval records a human decision in the journal only; actual
deployment is a separate explicitly logged event (`quant_change_deployed`) with Version ID and
config hash.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Connection, Engine

from moex_agent.core.audit import canonical_sha256
from moex_agent.core.audit_store import AUDIT_ADVISORY_LOCK_ID, append_audit_sqlalchemy
from moex_agent.research.evolution_policy import (
    ACTIVE_DEV_STAGES,
    ALLOWED_STAGE_TRANSITIONS,
    PROPOSAL_KINDS,
    STAGE_LABELS_RU,
    EvolutionPolicyError,
    evaluate_stage_gate,
    proposal_fingerprint,
    spec_fingerprint,
    validate_change_budget,
    validate_mechanical_spec,
)

EVENT_PROPOSAL_CREATED = "quant_change_proposal_created"
EVENT_PROPOSAL_DECIDED = "quant_change_proposal_decided"
EVENT_CANDIDATE_REGISTERED = "quant_candidate_registered"
EVENT_CANDIDATE_STAGE = "quant_candidate_stage_event"
EVENT_DEPLOYED = "quant_change_deployed"

MSK = ZoneInfo("Europe/Moscow")

ALL_QUANT_JOURNAL_EVENTS: tuple[str, ...] = (
    EVENT_PROPOSAL_CREATED,
    EVENT_PROPOSAL_DECIDED,
    EVENT_CANDIDATE_REGISTERED,
    EVENT_CANDIDATE_STAGE,
    EVENT_DEPLOYED,
)

ProposalAction = Literal["approve_sandbox", "send_to_shadow", "reject", "request_recalc"]

DECISION_LABELS_RU: dict[str, str] = {
    "APPROVED_SANDBOX": "Одобрено к внедрению в песочницу (записано в журнал)",
    "SENT_TO_SHADOW": "Отправлено в Shadow (теневой режим)",
    "REJECTED": "Отклонено оператором",
    "RECALC_REQUESTED": "Запрошен пересчёт на свежих данных",
    "EXPIRED_RECALC_REQUESTED": "Просрочена — запрошен пересчёт (создана новая заявка)",
}


class ProposalJournalError(ValueError):
    def __init__(self, code: str, message_ru: str, http_status: int = 409) -> None:
        super().__init__(f"{code}: {message_ru}")
        self.code = code
        self.message_ru = message_ru
        self.http_status = http_status


def _dt_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _parse_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(UTC)
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _iso_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(x) for x in value]


def base_active_stage_for_strategy(strategy_id: str, candidate: Mapping[str, Any] | None) -> str:
    if candidate is not None:
        return str(candidate.get("stage") or "IDEA")
    return "PROMOTION"


def build_proposal_payload(
    *,
    kind: str,
    target_strategy_id: str,
    title: str,
    diff: Mapping[str, Any],
    rationale: str,
    risk_note: str,
    proposed_version_id: str,
    base_version_id: str | None,
    ttl_hours: int,
    now: datetime,
    context: Mapping[str, Any] | None = None,
    supersedes_proposal_id: str | None = None,
    metrics_stale: bool = False,
    proposal_id: str | None = None,
    source: str = "OPERATOR_UI",
) -> dict[str, Any]:
    if kind not in PROPOSAL_KINDS:
        raise ProposalJournalError("UNKNOWN_PROPOSAL_KIND", f"Неизвестный тип заявки {kind}", 422)
    if not 12 <= int(ttl_hours) <= 24:
        raise ProposalJournalError(
            "PROPOSAL_TTL_OUT_OF_RANGE", "TTL заявки должен быть в диапазоне 12–24 часа", 422
        )
    pid = proposal_id or str(uuid4())
    expires_at = now + timedelta(hours=int(ttl_hours))
    fp = proposal_fingerprint(kind, target_strategy_id, diff)
    cfg_hash = canonical_sha256(
        {"kind": kind, "target_strategy_id": target_strategy_id, "diff": dict(diff)}
    )
    return {
        "proposal_id": pid,
        "kind": kind,
        "target_strategy_id": target_strategy_id,
        "title": title.strip()[:240] or f"Заявка {kind}",
        "diff": dict(diff),
        "rationale": rationale.strip()[:4000],
        "risk_note": risk_note.strip()[:4000],
        "base_version_id": base_version_id,
        "proposed_version_id": proposed_version_id,
        "fingerprint": fp,
        "config_sha256": cfg_hash,
        "created_at": _dt_iso(now),
        "expires_at": _dt_iso(expires_at),
        "ttl_hours": int(ttl_hours),
        "context": dict(context or {}),
        "supersedes_proposal_id": supersedes_proposal_id,
        "metrics_stale": bool(metrics_stale),
        "source": source,
        "applied_to_live_trading": False,
    }


def reduce_journal_events(events: Sequence[Mapping[str, Any]], now: datetime) -> dict[str, Any]:
    now_utc = now.astimezone(UTC)
    proposals: dict[str, dict[str, Any]] = {}
    candidates: dict[str, dict[str, Any]] = {}
    cemetery: list[dict[str, Any]] = []

    ordered = sorted(
        events,
        key=lambda e: (
            int(e.get("audit_seq") or 0),
            _parse_dt(e["occurred_at"]),
        ),
    )

    for ev in ordered:
        et = str(ev.get("event_type"))
        payload = ev.get("payload")
        if not isinstance(payload, Mapping):
            continue
        p = dict(payload)
        occ = _parse_dt(ev["occurred_at"])

        if et == EVENT_CANDIDATE_REGISTERED:
            cid = str(p.get("candidate_id"))
            init_stage = str(p.get("initial_stage") or "IDEA")
            if init_stage not in STAGE_LABELS_RU:
                init_stage = "IDEA"
            candidates[cid] = {
                "candidate_id": cid,
                "name_ru": str(p.get("name_ru") or cid),
                "strategy_id": str(p.get("strategy_id") or cid),
                "stage": init_stage,
                "stage_label_ru": STAGE_LABELS_RU[init_stage],
                "spec": p.get("spec") if isinstance(p.get("spec"), Mapping) else {},
                "spec_fingerprint": str(p.get("spec_fingerprint") or ""),
                "version_id": p.get("version_id"),
                "registered_at": _dt_iso(occ),
                "registered_by": str(ev.get("actor") or ""),
                "history": [
                    {
                        "ts": _dt_iso(occ),
                        "to_stage": init_stage,
                        "from_stage": None,
                        "reason": "Регистрация в конвейере",
                    }
                ],
                "new_evidence": p.get("new_evidence"),
            }
        elif et == EVENT_CANDIDATE_STAGE:
            cid = str(p.get("candidate_id"))
            to_stage = str(p.get("to_stage"))
            if cid in candidates and to_stage in STAGE_LABELS_RU:
                c = candidates[cid]
                from_stage = str(c["stage"])
                c["stage"] = to_stage
                c["stage_label_ru"] = STAGE_LABELS_RU[to_stage]
                c["updated_at"] = _dt_iso(occ)
                c["history"].append(
                    {
                        "ts": _dt_iso(occ),
                        "from_stage": from_stage,
                        "to_stage": to_stage,
                        "reason": str(p.get("reason") or ""),
                        "proposal_id": p.get("proposal_id"),
                    }
                )
                if to_stage == "RETIREMENT":
                    cemetery.append(
                        {
                            "candidate_id": cid,
                            "name_ru": c["name_ru"],
                            "strategy_id": c["strategy_id"],
                            "spec_fingerprint": c["spec_fingerprint"],
                            "spec": c["spec"],
                            "params": p.get("params") or {},
                            "retired_at": _dt_iso(occ),
                            "reason_ru": str(p.get("reason") or "Вывод по стадии Retirement"),
                            "tags": _iso_list(p.get("tags")),
                            "failed_gate_labels": _iso_list(p.get("failed_gate_labels")),
                        }
                    )
        elif et == EVENT_PROPOSAL_CREATED:
            pid = str(p.get("proposal_id"))
            proposals[pid] = {
                "proposal_id": pid,
                "kind": p.get("kind"),
                "target_strategy_id": p.get("target_strategy_id"),
                "title": p.get("title"),
                "diff": p.get("diff") or {},
                "rationale": p.get("rationale") or "",
                "risk_note": p.get("risk_note") or "",
                "base_version_id": p.get("base_version_id"),
                "proposed_version_id": p.get("proposed_version_id"),
                "fingerprint": p.get("fingerprint"),
                "config_sha256": p.get("config_sha256"),
                "created_at": str(p.get("created_at") or _dt_iso(occ)),
                "expires_at": str(p.get("expires_at")),
                "ttl_hours": p.get("ttl_hours", 18),
                "context": p.get("context") if isinstance(p.get("context"), Mapping) else {},
                "supersedes_proposal_id": p.get("supersedes_proposal_id"),
                "metrics_stale": bool(p.get("metrics_stale")),
                "source": p.get("source") or "UNKNOWN",
                "created_by_actor": str(ev.get("actor") or ""),
                "base_status": "PENDING",
                "decisions": [],
                "deployment": None,
            }
        elif et == EVENT_PROPOSAL_DECIDED:
            pid = str(p.get("proposal_id"))
            if pid in proposals:
                pr = proposals[pid]
                decision_code = str(p.get("decision"))
                pr["decisions"].append(
                    {
                        "decision": decision_code,
                        "label_ru": DECISION_LABELS_RU.get(decision_code, decision_code),
                        "action": p.get("action"),
                        "comment": p.get("comment") or "",
                        "decided_by": str(p.get("decided_by") or ev.get("actor") or ""),
                        "decided_at": _dt_iso(occ),
                    }
                )
                if decision_code == "APPROVED_SANDBOX":
                    pr["base_status"] = "APPROVED_SANDBOX"
                elif decision_code == "SENT_TO_SHADOW":
                    pr["base_status"] = "SENT_TO_SHADOW"
                    if p.get("shadow_version_id"):
                        pr["proposed_version_id"] = p.get("shadow_version_id")
                elif decision_code == "REJECTED":
                    pr["base_status"] = "REJECTED"
                elif decision_code in ("RECALC_REQUESTED", "EXPIRED_RECALC_REQUESTED"):
                    pr["base_status"] = "SUPERSEDED_BY_RECALC"
                if p.get("new_proposal_id"):
                    pr["superseded_by_proposal_id"] = str(p["new_proposal_id"])
        elif et == EVENT_DEPLOYED:
            pid = str(p.get("proposal_id"))
            if pid in proposals:
                proposals[pid]["deployment"] = {
                    "deployed_version_id": p.get("deployed_version_id"),
                    "config_sha256": p.get("config_sha256"),
                    "deployment_mode": p.get("deployment_mode"),
                    "deployed_at": str(p.get("deployed_at") or _dt_iso(occ)),
                    "deployed_by": str(p.get("deployed_by") or ev.get("actor") or ""),
                }

    out_proposals: list[dict[str, Any]] = []
    for pr in proposals.values():
        exp_ts = _parse_dt(pr["expires_at"])
        created_ts = _parse_dt(pr["created_at"])
        ttl_s = max(0, int((exp_ts - created_ts).total_seconds()))
        base_status = str(pr["base_status"])
        eff_status = base_status
        if base_status == "PENDING" and now_utc >= exp_ts:
            eff_status = "EXPIRED"
        remaining_s = int((exp_ts - now_utc).total_seconds())
        pr["status"] = eff_status
        pr["status_label_ru"] = _proposal_status_label_ru(eff_status)
        pr["ttl_total_seconds"] = ttl_s
        pr["ttl_remaining_seconds"] = max(0, remaining_s) if eff_status == "PENDING" else 0
        pr["is_expired"] = now_utc >= exp_ts
        pr["can_approve_now"] = (
            eff_status == "PENDING"
            and now_utc < exp_ts
            and pr["kind"] != "risk_limit_change"
            and not pr["metrics_stale"]
        )
        pr["can_send_to_shadow_now"] = (
            eff_status == "PENDING"
            and now_utc < exp_ts
            and pr["kind"] != "risk_limit_change"
            and not pr["metrics_stale"]
        )
        pr["can_reject_now"] = eff_status in ("PENDING", "EXPIRED")
        pr["can_request_recalc_now"] = eff_status in ("PENDING", "EXPIRED")
        pr["is_deployed"] = pr["deployment"] is not None
        out_proposals.append(pr)

    out_proposals.sort(key=lambda x: str(x["created_at"]), reverse=True)

    # Attach stage gate for current candidate stage dynamically for UI board rendering.
    out_candidates = list(candidates.values())
    active_new_ideas = sum(1 for c in out_candidates if c["stage"] in ACTIVE_DEV_STAGES)
    pending_count = sum(1 for p in out_proposals if p["status"] == "PENDING")
    applied_changes = [p for p in out_proposals if p["is_deployed"]]

    return {
        "proposals": out_proposals,
        "candidates": out_candidates,
        "cemetery": cemetery,
        "stats": {
            "total_proposals": len(out_proposals),
            "pending_now": pending_count,
            "expired_now": sum(1 for p in out_proposals if p["status"] == "EXPIRED"),
            "approved_sandbox": sum(1 for p in out_proposals if p["status"] == "APPROVED_SANDBOX"),
            "sent_to_shadow": sum(1 for p in out_proposals if p["status"] == "SENT_TO_SHADOW"),
            "rejected": sum(1 for p in out_proposals if p["status"] == "REJECTED"),
            "deployed_count": len(applied_changes),
            "candidates_total": len(out_candidates),
            "active_new_ideas": active_new_ideas,
            "max_active_new_ideas": 3,
            "cemetery_count": len(cemetery),
        },
        "as_of": _dt_iso(now_utc),
    }


def _proposal_status_label_ru(status: str) -> str:
    labels = {
        "PENDING": "Ожидает решения",
        "EXPIRED": "Просрочена (только пересчёт)",
        "APPROVED_SANDBOX": "Одобрена к песочнице (в журнале, не автодеплой)",
        "SENT_TO_SHADOW": "Направлена в Shadow",
        "REJECTED": "Отклонена",
        "SUPERSEDED_BY_RECALC": "Закрыта запросом пересчёта",
    }
    return labels.get(status, status)


def _build_decision_events(
    state: Mapping[str, Any],
    *,
    proposal_id: str,
    action: ProposalAction,
    comment: str,
    now: datetime,
    decided_by: str,
    trace_id: str,
    new_proposal_id: str,
) -> list[tuple[str, str, Mapping[str, Any]]]:
    proposals_by_id = {str(p["proposal_id"]): p for p in state["proposals"]}
    pr = proposals_by_id.get(str(proposal_id))
    if pr is None:
        raise ProposalJournalError("PROPOSAL_NOT_FOUND", "Заявка не найдена в журнале", 404)
    status = str(pr["status"])
    kind = str(pr["kind"])
    c_text = comment.strip()
    now_iso = _dt_iso(now)

    base_event: dict[str, Any] = {
        "proposal_id": pr["proposal_id"],
        "action": action,
        "comment": c_text,
        "decided_by": decided_by,
        "decided_at": now_iso,
        "applied_to_live_trading": False,
    }

    if action in ("approve_sandbox", "send_to_shadow"):
        if status == "EXPIRED" or now.astimezone(UTC) >= _parse_dt(pr["expires_at"]):
            raise ProposalJournalError(
                "PROPOSAL_TTL_EXPIRED",
                "Срок действия заявки истёк. Применить просроченную заявку одним кликом нельзя — доступен только «Попросить пересчёт».",
                409,
            )
        if status != "PENDING":
            raise ProposalJournalError(
                "PROPOSAL_NOT_PENDING",
                f"Заявка уже обработана или закрыта (текущий статус: {pr['status_label_ru']}) — повторное решение запрещено.",
                409,
            )
        if bool(pr.get("metrics_stale")):
            raise ProposalJournalError(
                "PROPOSAL_NEEDS_FRESH_METRICS",
                "Заявка создана через «Попросить пересчёт» и не содержит свежих метрик: агент/скрипт бэктеста должен пересчитать её на свежих данных и создать новую заявку с актуальными цифрами.",
                409,
            )
        if kind == "risk_limit_change":
            raise ProposalJournalError(
                "RISK_LIMIT_REQUIRES_ADR_PROCEDURE",
                "Изменение риск-лимитов никогда не применяется кнопкой дашборда. Только ручная правка config/risk_limits.yaml с проверкой assert_config_change_permitted и HumanAdrApproval (ADR-XXXX) + увеличением version, либо отклонение заявки здесь.",
                409,
            )

        result: list[tuple[str, str, Mapping[str, Any]]] = []
        decision_code = "APPROVED_SANDBOX" if action == "approve_sandbox" else "SENT_TO_SHADOW"
        extra_decision: dict[str, Any] = {}
        if action == "approve_sandbox":
            if kind == "weight_change":
                _verify_weight_proposal(pr, now)
            if kind == "stage_change":
                _append_stage_approval_events(pr, state, decided_by, now_iso, result)
        if action == "send_to_shadow":
            extra_decision["shadow_version_id"] = pr.get("proposed_version_id")
        decision_payload = {**base_event, **extra_decision, "decision": decision_code}
        result.insert(0, (EVENT_PROPOSAL_DECIDED, trace_id, decision_payload))
        return result

    if action == "reject":
        if status not in ("PENDING", "EXPIRED"):
            raise ProposalJournalError(
                "PROPOSAL_NOT_PENDING",
                f"Заявка уже обработана (статус: {pr['status_label_ru']}) — отклонять повторно не нужно.",
                409,
            )
        if len(c_text) < 3:
            raise ProposalJournalError(
                "REJECT_COMMENT_REQUIRED",
                "Укажите комментарий при отклонении (минимум 3 символа) — он сохраняется в журнале для агента.",
                422,
            )
        return [(EVENT_PROPOSAL_DECIDED, trace_id, {**base_event, "decision": "REJECTED"})]

    if action == "request_recalc":
        if status not in ("PENDING", "EXPIRED"):
            raise ProposalJournalError(
                "PROPOSAL_ALREADY_DECIDED",
                f"Пересчёт можно запросить только по открытой или просроченной заявке (сейчас: {pr['status_label_ru']}).",
                409,
            )
        ttl_h = int(pr.get("ttl_hours") or 18)
        ctx = dict(pr.get("context") or {})
        ctx["recalc_note_ru"] = (
            "Заявка создана по запросу пересчёта: прежние метрики не перенесены как свежие. "
            "До одобрения необходим пересчёт агентом/скриптом на актуальных данных (metrics_stale=true)."
        )
        new_payload = build_proposal_payload(
            kind=kind,
            target_strategy_id=str(pr["target_strategy_id"]),
            title=str(pr["title"]),
            diff=dict(pr["diff"] or {}),
            rationale=str(pr["rationale"]),
            risk_note=str(pr["risk_note"]),
            proposed_version_id=str(pr.get("proposed_version_id") or "recalc-pending"),
            base_version_id=pr.get("base_version_id"),
            ttl_hours=ttl_h,
            now=now,
            context=ctx,
            supersedes_proposal_id=str(pr["proposal_id"]),
            metrics_stale=True,
            proposal_id=new_proposal_id,
            source="OPERATOR_RECALC_REQUEST",
        )
        dec = "EXPIRED_RECALC_REQUESTED" if status == "EXPIRED" else "RECALC_REQUESTED"
        return [
            (
                EVENT_PROPOSAL_DECIDED,
                trace_id,
                {**base_event, "decision": dec, "new_proposal_id": new_proposal_id},
            ),
            (EVENT_PROPOSAL_CREATED, trace_id, new_payload),
        ]

    raise ProposalJournalError("UNKNOWN_PROPOSAL_ACTION", f"Неизвестное действие {action}", 422)


def _verify_weight_proposal(pr: Mapping[str, Any], now: datetime) -> None:
    diff = pr.get("diff") or {}
    ctx = pr.get("context") or {}
    w_new = diff.get("weights") if isinstance(diff, Mapping) else None
    w_cur = ctx.get("current_weights") if isinstance(ctx, Mapping) else None
    if (
        not isinstance(w_new, list)
        or not isinstance(w_cur, list)
        or len(w_new) != len(w_cur)
        or not w_new
    ):
        raise ProposalJournalError(
            "WEIGHT_DIFF_INVALID",
            "В заявке весов отсутствуют массивы weights / current_weights",
            422,
        )
    try:
        nums_new = [Decimal(str(x)) for x in w_new]
        nums_cur = [Decimal(str(x)) for x in w_cur]
    except Exception as exc:
        raise ProposalJournalError("WEIGHT_DIFF_INVALID", "Веса должны быть числами", 422) from exc
    tol = Decimal("0.0005")
    if abs(sum(nums_new) - Decimal("1")) > tol:
        raise ProposalJournalError(
            "WEIGHT_SUM_NOT_ONE", "Сумма новых весов должна быть равна 1", 409
        )
    if any(x < Decimal("0") or x > Decimal("0.60") + tol for x in nums_new):
        raise ProposalJournalError(
            "WEIGHT_CAP_VIOLATED", "Каждый вес W_i должен быть в диапазоне [0.00 … 0.60]", 409
        )
    proj = ctx.get("weight_projection") if isinstance(ctx, Mapping) else None
    relaxed = isinstance(proj, Mapping) and bool(proj.get("step_relaxed_for_cap_feasibility"))
    if not relaxed and any(
        abs(a - b) > Decimal("0.10") + tol for a, b in zip(nums_new, nums_cur, strict=True)
    ):
        raise ProposalJournalError(
            "WEIGHT_HYSTERESIS_VIOLATION",
            "Изменение веса за пересмотр превышает 10 п.п. (гистерезис §2.2)",
            409,
        )

    last_ts: datetime | None = None
    raw_recent = ctx.get("recent_weight_approvals_ts") if isinstance(ctx, Mapping) else None
    if isinstance(raw_recent, list):
        for other in raw_recent:
            ts = _parse_dt(other)
            if last_ts is None or ts > last_ts:
                last_ts = ts
    if last_ts is not None and timedelta(0) <= now.astimezone(UTC) - last_ts < timedelta(days=7):
        emergency = ctx.get("emergency_override_reason") if isinstance(ctx, Mapping) else None
        if not (isinstance(emergency, str) and len(emergency.strip()) >= 12):
            raise ProposalJournalError(
                "WEIGHT_REVIEW_TOO_FREQUENT",
                "Веса пересматриваются не чаще 1 раза в неделю (§2.2). Внеплановый пересмотр требует подтверждённого автостопа или смены режима рынка (2–3 дня подтверждения) с явной причиной.",
                409,
            )


def _append_stage_approval_events(
    pr: Mapping[str, Any],
    state: Mapping[str, Any],
    decided_by: str,
    now_iso: str,
    result: list[tuple[str, str, Mapping[str, Any]]],
) -> None:
    diff = pr.get("diff") or {}
    ctx = pr.get("context") or {}
    to_stage = str(diff.get("to_stage") if isinstance(diff, Mapping) else "")
    from_stage_req = diff.get("from_stage") if isinstance(diff, Mapping) else None
    candidate_id = ctx.get("candidate_id") if isinstance(ctx, Mapping) else None
    target_sid = str(pr.get("target_strategy_id"))

    candidates_by_id = {str(c["candidate_id"]): c for c in state["candidates"]}
    cand = candidates_by_id.get(str(candidate_id)) if candidate_id else None
    current_stage = base_active_stage_for_strategy(target_sid, cand)
    if from_stage_req is not None and str(from_stage_req) != current_stage:
        raise ProposalJournalError(
            "STAGE_CHANGED_SINCE_PROPOSAL",
            f"Стадия кандидата уже изменилась ({from_stage_req} → {current_stage}) — требуется новая заявка на переход.",
            409,
        )
    if to_stage not in ALLOWED_STAGE_TRANSITIONS.get(current_stage, set()):
        raise ProposalJournalError(
            "STAGE_TRANSITION_NOT_ALLOWED",
            f"Переход {current_stage} → {to_stage} запрещён конечным автоматом стадий (подмена статуса без критериев недопустима).",
            409,
        )

    gate = ctx.get("stage_gate") if isinstance(ctx, Mapping) else None
    if not isinstance(gate, Mapping):
        raise ProposalJournalError(
            "STAGE_GATE_MISSING", "В заявке отсутствует расчёт критериев перехода", 409
        )
    if gate.get("all_passed") is not True:
        failed_labels = [
            str(c.get("label_ru"))
            for c in gate.get("checks", [])
            if isinstance(c, Mapping) and not c.get("passed")
        ]
        raise ProposalJournalError(
            "STAGE_GATE_CRITERIA_NOT_MET",
            "Критерии перехода стадии не выполнены: " + "; ".join(failed_labels[:6]),
            409,
        )

    eff_cid = str(candidate_id) if candidate_id and cand is not None else f"base-{target_sid}"
    if cand is None:
        result.append(
            (
                EVENT_CANDIDATE_REGISTERED,
                f"regbase-{str(pr['proposal_id'])[:24]}",
                {
                    "candidate_id": eff_cid,
                    "name_ru": ctx.get("strategy_label_ru") or target_sid,
                    "strategy_id": target_sid,
                    "initial_stage": current_stage,
                    "spec": {"base_strategy": True, "strategy_id": target_sid},
                    "spec_fingerprint": canonical_sha256({"base_strategy": target_sid}),
                    "version_id": pr.get("base_version_id") or "sandbox-trio-v1",
                },
            )
        )

    stage_payload: dict[str, Any] = {
        "candidate_id": eff_cid,
        "target_strategy_id": target_sid,
        "from_stage": current_stage,
        "to_stage": to_stage,
        "reason": str(pr.get("rationale") or pr.get("title") or "Переход по одобренной заявке")[
            :1000
        ],
        "proposal_id": pr["proposal_id"],
        "approved_by": decided_by,
        "approved_at": now_iso,
        "params": ctx.get("params") if isinstance(ctx.get("params"), Mapping) else {},
        "tags": diff.get("cemetery_tags") if isinstance(diff.get("cemetery_tags"), list) else [],
        "failed_gate_labels": (
            [
                str(c.get("label_ru"))
                for c in gate.get("checks", [])
                if isinstance(c, Mapping) and not c.get("passed")
            ][:6]
            if to_stage == "RETIREMENT"
            else []
        ),
    }
    result.append(
        (
            EVENT_CANDIDATE_STAGE,
            f"stage-{str(pr['proposal_id'])[:24]}",
            stage_payload,
        )
    )


def plan_decision(
    events: Sequence[Mapping[str, Any]],
    *,
    proposal_id: str,
    action: ProposalAction,
    comment: str,
    now: datetime,
    decided_by: str,
    trace_id: str,
    new_proposal_id: str | None = None,
) -> list[tuple[str, str, Mapping[str, Any]]]:
    state = reduce_journal_events(events, now)
    return _build_decision_events(
        state,
        proposal_id=proposal_id,
        action=action,
        comment=comment,
        now=now,
        decided_by=decided_by,
        trace_id=trace_id,
        new_proposal_id=new_proposal_id or str(uuid4()),
    )


def load_journal_events_sync(conn: Connection) -> list[dict[str, Any]]:
    stmt = text(
        "SELECT audit_seq, event_type, occurred_at, actor, payload FROM audit_log"
        " WHERE event_type IN :ets ORDER BY audit_seq ASC"
    ).bindparams(bindparam("ets", expanding=True))
    rows = conn.execute(stmt, {"ets": list(ALL_QUANT_JOURNAL_EVENTS)}).mappings().all()
    out: list[dict[str, Any]] = []
    for r in rows:
        pl = r["payload"]
        out.append(
            {
                "audit_seq": int(r["audit_seq"]),
                "event_type": str(r["event_type"]),
                "occurred_at": r["occurred_at"],
                "actor": str(r["actor"]),
                "payload": dict(pl) if isinstance(pl, Mapping) else {},
            }
        )
    return out


def _append_events_tx(
    conn: Connection,
    planned: Sequence[tuple[str, str, Mapping[str, Any]]],
    *,
    actor: str,
    now: datetime,
    trace_id: str,
) -> None:
    for event_type, ev_trace, payload in planned:
        append_audit_sqlalchemy(
            conn,
            event_type=event_type,
            actor=actor,
            trace_id=f"{trace_id[:18]}-{ev_trace[-12:]}"[:64],
            payload=dict(payload),
            occurred_at=now,
        )


def create_proposal_db(
    engine: Engine,
    *,
    kind: str,
    target_strategy_id: str,
    title: str,
    diff: Mapping[str, Any],
    rationale: str,
    risk_note: str,
    ttl_hours: int = 18,
    base_version_id: str | None = None,
    proposed_version_id: str | None = None,
    context: Mapping[str, Any] | None = None,
    source: str = "AGENT_OR_API",
    actor: str = "quant-journal",
    trace_id: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    ctx = dict(context or {})

    if kind == "param_change":
        keys_new = {str(k) for k in diff}
        if len(keys_new) > 3:
            raise ProposalJournalError(
                "CHANGE_BUDGET_TOO_MANY_PARAMS",
                "Не более 3 параметров в одной заявке (§5 шаг 4)",
                422,
            )

    if kind == "weight_change":
        w = diff.get("weights")
        if not isinstance(w, list) or len(w) < 2:
            raise ProposalJournalError(
                "WEIGHT_DIFF_INVALID", "Для weight_change укажите diff.weights (список весов)", 422
            )

    if kind == "stage_change":
        target_stage = str(diff.get("to_stage") or "")
        if target_stage not in ALLOWED_STAGE_TRANSITIONS:
            raise ProposalJournalError(
                "UNKNOWN_STAGE", f"Неизвестная целевая стадия {target_stage}", 422
            )
        raw_sm: Any = ctx.get("stage_metrics")
        stage_metrics: Mapping[str, Any] = raw_sm if isinstance(raw_sm, Mapping) else {}
        ctx["stage_metrics"] = dict(stage_metrics)
        gate = evaluate_stage_gate(target_stage, stage_metrics)
        ctx["stage_gate"] = gate
        cand_id = ctx.get("candidate_id")
        with engine.connect() as c_ro:
            st_ro = reduce_journal_events(load_journal_events_sync(c_ro), now_utc)
        candidates_by_id = {str(c["candidate_id"]): c for c in st_ro["candidates"]}
        cand = candidates_by_id.get(str(cand_id)) if cand_id else None
        cur_stage = base_active_stage_for_strategy(target_strategy_id, cand)
        diff = {**dict(diff), "from_stage": cur_stage}
        if target_stage not in ALLOWED_STAGE_TRANSITIONS.get(cur_stage, set()):
            raise ProposalJournalError(
                "STAGE_TRANSITION_NOT_ALLOWED",
                f"Переход {cur_stage} → {target_stage} не разрешён конечным автоматом стадий (доступны: {sorted(ALLOWED_STAGE_TRANSITIONS.get(cur_stage, set())) or 'нет — выведена'})",
                409,
            )

    base_ver = base_version_id or "sandbox-trio-v1"
    prov_ver = proposed_version_id or f"{base_ver[:28]}-c{canonical_sha256({'d': dict(diff)})[:8]}"

    with engine.begin() as conn:
        conn.execute(text("SET LOCAL synchronous_commit = on"))
        conn.execute(text("SELECT pg_advisory_xact_lock(:l)"), {"l": AUDIT_ADVISORY_LOCK_ID})
        events = load_journal_events_sync(conn)
        state = reduce_journal_events(events, now_utc)

        # Enrich weight context with last approved weight-change timestamps for weekly frequency gate.
        if kind == "weight_change":
            recent_w_ts = [
                d["decided_at"]
                for p in state["proposals"]
                if p["kind"] == "weight_change"
                for d in p["decisions"]
                if d["decision"] == "APPROVED_SANDBOX"
            ]
            ctx["recent_weight_approvals_ts"] = recent_w_ts

        day_start_msk = now_utc.astimezone(MSK).replace(hour=0, minute=0, second=0, microsecond=0)
        day_start_utc = day_start_msk.astimezone(UTC)
        changed_keys_today: list[str] = []
        active_pending_cnt = 0
        for p in state["proposals"]:
            if str(p["target_strategy_id"]) != target_strategy_id:
                continue
            if p["status"] == "PENDING":
                active_pending_cnt += 1
            if _parse_dt(p["created_at"]) >= day_start_utc and p["kind"] == "param_change":
                for k in p["diff"] or {}:
                    ks = str(k)
                    if ks not in changed_keys_today:
                        changed_keys_today.append(ks)

        try:
            validate_change_budget(
                kind=kind,
                target_strategy_id=target_strategy_id,
                diff=diff,
                changed_param_keys_today=changed_keys_today,
                active_pending_count_for_strategy=active_pending_cnt,
            )
        except EvolutionPolicyError as exc:
            raise ProposalJournalError(exc.code, exc.message_ru, 409) from exc

        payload = build_proposal_payload(
            kind=kind,
            target_strategy_id=target_strategy_id,
            title=title,
            diff=diff,
            rationale=rationale,
            risk_note=risk_note,
            proposed_version_id=prov_ver,
            base_version_id=base_ver,
            ttl_hours=ttl_hours,
            now=now_utc,
            context=ctx,
            source=source,
        )
        append_audit_sqlalchemy(
            conn,
            event_type=EVENT_PROPOSAL_CREATED,
            actor=actor,
            trace_id=trace_id,
            payload=payload,
            occurred_at=now_utc,
        )
        events.append(
            {
                "audit_seq": 10**12,
                "event_type": EVENT_PROPOSAL_CREATED,
                "occurred_at": now_utc,
                "actor": actor,
                "payload": payload,
            }
        )
        state_after = reduce_journal_events(events, now_utc)
        for pr in state_after["proposals"]:
            if pr["proposal_id"] == payload["proposal_id"]:
                return cast(dict[str, Any], pr)
    raise RuntimeError("proposal missing right after insert")


def decide_proposal_db(
    engine: Engine,
    *,
    proposal_id: str,
    action: ProposalAction,
    comment: str = "",
    decided_by: str = "operator:api-key",
    trace_id: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    new_pid = str(uuid4())
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL synchronous_commit = on"))
        conn.execute(text("SELECT pg_advisory_xact_lock(:l)"), {"l": AUDIT_ADVISORY_LOCK_ID})
        events = load_journal_events_sync(conn)
        try:
            planned = plan_decision(
                events,
                proposal_id=proposal_id,
                action=action,
                comment=comment,
                now=now_utc,
                decided_by=decided_by,
                trace_id=trace_id,
                new_proposal_id=new_pid,
            )
        except EvolutionPolicyError as exc:
            raise ProposalJournalError(exc.code, exc.message_ru, 409) from exc
        _append_events_tx(conn, planned, actor=decided_by, now=now_utc, trace_id=trace_id)
        for et, _tr_id, pl in planned:
            events.append(
                {
                    "audit_seq": 10**12 + len(events),
                    "event_type": et,
                    "occurred_at": now_utc,
                    "actor": decided_by,
                    "payload": dict(pl),
                }
            )
        state = reduce_journal_events(events, now_utc)
    target_pid = new_pid if action == "request_recalc" else str(proposal_id)
    for pr in state["proposals"]:
        if pr["proposal_id"] == target_pid:
            return cast(dict[str, Any], pr)
    raise RuntimeError("decision target missing after commit")


def register_candidate_db(
    engine: Engine,
    *,
    candidate_id: str,
    name_ru: str,
    strategy_id: str,
    spec: Mapping[str, Any],
    version_id: str | None = None,
    new_evidence: str = "",
    actor: str = "quant-agent",
    trace_id: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    spec_errors = validate_mechanical_spec(spec)
    if spec_errors:
        raise ProposalJournalError(
            "INVALID_MECHANICAL_SPEC",
            "Спецификация не механическая: " + " | ".join(spec_errors),
            422,
        )
    if not name_ru.strip() or not candidate_id.strip() or not strategy_id.strip():
        raise ProposalJournalError(
            "CANDIDATE_IDENTITY_REQUIRED", "Укажите candidate_id, name_ru и strategy_id", 422
        )
    fp = spec_fingerprint(spec)

    with engine.begin() as conn:
        conn.execute(text("SET LOCAL synchronous_commit = on"))
        conn.execute(text("SELECT pg_advisory_xact_lock(:l)"), {"l": AUDIT_ADVISORY_LOCK_ID})
        events = load_journal_events_sync(conn)
        state = reduce_journal_events(events, now_utc)
        for c in state["candidates"]:
            if c["candidate_id"] == candidate_id or c["strategy_id"] == strategy_id:
                raise ProposalJournalError(
                    "CANDIDATE_ALREADY_EXISTS",
                    "Кандидат с таким candidate_id или strategy_id уже зарегистрирован",
                    409,
                )
        for tomb in state["cemetery"]:
            if tomb["spec_fingerprint"] == fp and len(new_evidence.strip()) < 20:
                raise ProposalJournalError(
                    "HYPOTHESIS_CEMETERY_DUPLICATE",
                    f"Идея с идентичной механической спецификацией уже в «Кладбище гипотез» ({tomb['retired_at'][:10]}, причина: {tomb['reason_ru']}). Повторная подача без новых аргументов запрещена (§3).",
                    409,
                )

        try:
            validate_change_budget(
                kind="stage_change",
                target_strategy_id=strategy_id,
                diff={"stage": "IDEA"},
                changed_param_keys_today=[],
                active_pending_count_for_strategy=0,
                active_new_ideas_count=int(state["stats"]["active_new_ideas"]),
                is_new_candidate=True,
                candidate_stage="IDEA",
            )
        except EvolutionPolicyError as exc:
            raise ProposalJournalError(exc.code, exc.message_ru, 409) from exc

        ver = version_id or f"cand-{fp[:12]}"
        payload = {
            "candidate_id": candidate_id,
            "name_ru": name_ru.strip()[:200],
            "strategy_id": strategy_id.strip()[:64],
            "spec": dict(spec),
            "spec_fingerprint": fp,
            "version_id": ver,
            "new_evidence": new_evidence.strip()[:2000] or None,
            "registered_at": _dt_iso(now_utc),
        }
        append_audit_sqlalchemy(
            conn,
            event_type=EVENT_CANDIDATE_REGISTERED,
            actor=actor,
            trace_id=trace_id,
            payload=payload,
            occurred_at=now_utc,
        )
        events.append(
            {
                "audit_seq": 10**12,
                "event_type": EVENT_CANDIDATE_REGISTERED,
                "occurred_at": now_utc,
                "actor": actor,
                "payload": payload,
            }
        )
        st_after = reduce_journal_events(events, now_utc)
        for c in st_after["candidates"]:
            if c["candidate_id"] == candidate_id:
                return cast(dict[str, Any], c)
    raise RuntimeError("candidate missing after insert")


def mark_deployed_db(
    engine: Engine,
    *,
    proposal_id: str,
    deployed_version_id: str,
    config_sha256: str,
    deployment_mode: str,
    actor: str = "operator:deploy-confirm",
    trace_id: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    import re

    if len(deployed_version_id.strip()) < 7 or len(deployed_version_id) > 128:
        raise ProposalJournalError(
            "DEPLOYED_VERSION_INVALID",
            "deployed_version_id должен содержать от 7 до 128 символов",
            422,
        )
    if not re.fullmatch(r"[0-9a-f]{64}", config_sha256.strip().lower()):
        raise ProposalJournalError(
            "CONFIG_SHA256_INVALID", "config_sha256 должен быть SHA-256 hex (64 символа)", 422
        )
    if deployment_mode not in ("SANDBOX", "SHADOW"):
        raise ProposalJournalError(
            "DEPLOYMENT_MODE_INVALID", "deployment_mode должен быть SANDBOX или SHADOW", 422
        )

    with engine.begin() as conn:
        conn.execute(text("SET LOCAL synchronous_commit = on"))
        conn.execute(text("SELECT pg_advisory_xact_lock(:l)"), {"l": AUDIT_ADVISORY_LOCK_ID})
        events = load_journal_events_sync(conn)
        state = reduce_journal_events(events, now_utc)
        found = next((p for p in state["proposals"] if p["proposal_id"] == proposal_id), None)
        if found is None:
            raise ProposalJournalError("PROPOSAL_NOT_FOUND", "Заявка не найдена", 404)
        if deployment_mode == "SANDBOX" and found["status"] != "APPROVED_SANDBOX":
            raise ProposalJournalError(
                "PROPOSAL_NOT_APPROVED_FOR_DEPLOY",
                f"Подтвердить внедрение в песочницу можно только для заявки со статусом «Одобрена к песочнице» (сейчас: {found['status_label_ru']}) — сначала решение оператора, потом факт деплоя (антипаттерн оптимистичного UI).",
                409,
            )
        if deployment_mode == "SHADOW" and found["status"] not in (
            "SENT_TO_SHADOW",
            "APPROVED_SANDBOX",
        ):
            raise ProposalJournalError(
                "PROPOSAL_NOT_APPROVED_FOR_DEPLOY",
                "Подтвердить запуск в Shadow можно только для заявки, направленной в Shadow или одобренной оператором.",
                409,
            )
        payload = {
            "proposal_id": proposal_id,
            "deployed_version_id": deployed_version_id.strip(),
            "config_sha256": config_sha256.strip().lower(),
            "deployment_mode": deployment_mode,
            "deployed_at": _dt_iso(now_utc),
            "deployed_by": actor,
        }
        append_audit_sqlalchemy(
            conn,
            event_type=EVENT_DEPLOYED,
            actor=actor,
            trace_id=trace_id,
            payload=payload,
            occurred_at=now_utc,
        )
        events.append(
            {
                "audit_seq": 10**12,
                "event_type": EVENT_DEPLOYED,
                "occurred_at": now_utc,
                "actor": actor,
                "payload": payload,
            }
        )
        st_after = reduce_journal_events(events, now_utc)
        for pr in st_after["proposals"]:
            if pr["proposal_id"] == proposal_id:
                return cast(dict[str, Any], pr)
    raise RuntimeError("deployment missing after insert")
