"""Yandex Cloud Function for MOEX VM scheduled power management (no JSON key needed).

Runtime: Python 3.12, entrypoint index.main, stdlib only.
Service account attached to function version: moex-backup-s3 (compute.editor).
IAM token comes from handler context or GCE metadata (never logged or returned).

Safety model:
- Manual invokes default to dry_run=True unless caller explicitly sets dry_run=False.
- Timer events read action from details.payload JSON (fail-closed on missing/invalid action).
- Scheduled start runs only on MOEX main-session trading days (Mon-Fri, not 2026-12-31, 2027-01-01,
  2027-01-07), on/after ACTIVE_FROM, inside morning MSK window.
- Scheduled stop runs only on/after ACTIVE_FROM inside evening MSK window.
- Idempotent: never calls :start when already RUNNING, never calls :stop when already STOPPED.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

MSK = timezone(timedelta(hours=3), "MSK")
COMPUTE_BASE = "https://compute.api.cloud.yandex.net/compute/v1/instances"
IMDS_GCE_IAM_URL = (
    "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"
)

OFFICIAL_NON_TRADING_MAIN_WEEKDAYS = frozenset(
    {
        date(2026, 12, 31),
        date(2027, 1, 1),
        date(2027, 1, 7),
    }
)


class PowerFnError(RuntimeError):
    pass


def _mask(text: str, token: str | None = None) -> str:
    out = re.sub(r"t1\.[A-Za-z0-9._~+/=-]+", "t1.***", text or "")
    out = re.sub(r"(Bearer\s+)[^\s\"']+", r"\1***", out, flags=re.IGNORECASE)
    if token and len(token) >= 8:
        out = out.replace(token, "***TOKEN***")
    return out


def is_exchange_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in OFFICIAL_NON_TRADING_MAIN_WEEKDAYS


def _extract_iam_token_from_context(context: Any) -> str | None:
    if context is None:
        return None
    for attr in ("token", "access_token"):
        try:
            val = getattr(context, attr, None)
        except Exception:
            val = None
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict) and isinstance(val.get("access_token"), str):
            return str(val["access_token"]).strip()
    if isinstance(context, dict):
        for key in ("token", "access_token"):
            val = context.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, dict) and isinstance(val.get("access_token"), str):
                return str(val["access_token"]).strip()
    return None


def _get_iam_token(context: Any) -> str:
    tok = _extract_iam_token_from_context(context)
    if tok:
        return tok
    req_headers = {"Metadata-Flavor": "Google"}
    parts = urllib.parse.urlsplit(IMDS_GCE_IAM_URL)
    if parts.scheme != "http" or parts.hostname != "169.254.169.254":
        raise PowerFnError("metadata URL guard failed")
    req = urllib.request.Request(IMDS_GCE_IAM_URL, headers=req_headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:  # noqa: S310 - fixed literal metadata host
            raw: str = resp.read().decode("utf-8", errors="replace").strip()
    except Exception as exc:
        raise PowerFnError(f"metadata IAM token fetch failed: {type(exc).__name__}") from None
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("access_token"), str):
        t = str(parsed["access_token"]).strip()
        if t:
            return t
    if raw.startswith("t1."):
        return raw
    raise PowerFnError("IAM token not found in context or metadata")


def _http_json(
    method: str,
    url: str,
    *,
    token: str,
    json_body: dict[str, Any] | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname != "compute.api.cloud.yandex.net":
        raise PowerFnError("refused non-Compute API url")
    data = json.dumps(json_body).encode("utf-8") if json_body is not None else None
    req = urllib.request.Request(  # noqa: S310 - host and scheme strictly allowlisted above
        url,
        data=data,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - host allowlisted above
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:400] if exc.fp is not None else ""
        raise PowerFnError(
            f"HTTP {exc.code} from Compute API: {_mask(body, token)[:250]}"
        ) from None
    except urllib.error.URLError as exc:
        raise PowerFnError(
            f"network error calling Compute API: {type(exc.reason).__name__}"
        ) from None
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise PowerFnError("Compute API response is not valid JSON") from None
    if not isinstance(parsed, dict):
        raise PowerFnError("Compute API response is not a JSON object")
    return parsed


def _extract_public_ip(instance: dict[str, Any]) -> str | None:
    nics = instance.get("networkInterfaces") or instance.get("network_interfaces") or []
    if not isinstance(nics, list):
        return None
    for nic in nics:
        if not isinstance(nic, dict):
            continue
        p4 = nic.get("primaryV4Address") or nic.get("primary_v4_address") or {}
        if not isinstance(p4, dict):
            continue
        nat = p4.get("oneToOneNat") or p4.get("one_to_one_nat") or {}
        if isinstance(nat, dict):
            addr = str(nat.get("address") or "").strip()
            if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", addr):
                return addr
    return None


def _extract_action_and_mode(event: Any, env_action: str) -> tuple[str | None, str, dict[str, Any]]:
    if isinstance(event, dict) and isinstance(event.get("messages"), list):
        params: dict[str, Any] = {}
        for msg in event["messages"]:
            if isinstance(msg, dict) and isinstance(msg.get("details"), dict):
                payload = str(msg["details"].get("payload") or "").strip()
                if payload:
                    try:
                        parsed = json.loads(payload)
                    except ValueError:
                        parsed = None
                    if isinstance(parsed, dict):
                        params = parsed
                        break
                    if payload.lower() in ("start", "stop"):
                        params = {"action": payload.lower()}
                        break
        action = str(params.get("action") or env_action or "").strip().lower()
        return action if action in ("start", "stop") else None, "timer", params

    params_m = event if isinstance(event, dict) else {}
    action_m = str(params_m.get("action") or env_action or "").strip().lower()
    return action_m if action_m in ("start", "stop") else None, "manual", params_m


def _decide_schedule(
    action: str,
    *,
    now_msk: datetime,
    date_checked: date,
    active_from: date,
    is_timer: bool,
    force: bool,
) -> tuple[bool, str | None]:
    if date_checked < active_from:
        return False, f"BEFORE_ACTIVE_FROM({active_from.isoformat()})"
    secs = now_msk.hour * 3600 + now_msk.minute * 60 + now_msk.second

    if action == "start":
        if not is_exchange_trading_day(date_checked):
            return False, "NOT_EXCHANGE_TRADING_DAY"
        start_win = (9 * 3600) <= secs < (12 * 3600 + 30 * 60)
        if not start_win and not (force and not is_timer):
            return False, "OUTSIDE_START_WINDOW_MSK(09:00-12:30)"
        return True, None

    stop_win = (19 * 3600 + 50 * 60) <= secs <= (22 * 3600 + 30 * 60)
    if not stop_win and not (force and not is_timer):
        return False, "OUTSIDE_STOP_WINDOW_MSK(19:50-22:30)"
    return True, None


def main(event: Any, context: Any, *, _env: dict[str, str] | None = None) -> dict[str, Any]:
    import os

    env = _env if _env is not None else dict(os.environ)
    instance_id = str(env.get("VM_INSTANCE_ID") or "fv4q9g4ljm5qalopdcml").strip()
    active_from_raw = str(env.get("ACTIVE_FROM") or "2026-12-30").strip()
    env_action = str(env.get("POWER_ACTION") or "").strip()

    action, mode, params = _extract_action_and_mode(event, env_action)
    now_utc = datetime.now(UTC)
    now_msk = now_utc.astimezone(MSK)
    today_msk = now_msk.date()

    dry_run = bool(params.get("dry_run", mode == "manual"))

    date_checked = today_msk
    raw_date = params.get("date_override") if isinstance(params, dict) else None
    if raw_date:
        try:
            date_checked = date.fromisoformat(str(raw_date).strip())
        except ValueError:
            return {"ok": False, "error": f"INVALID_DATE_OVERRIDE({str(raw_date)[:30]})"}

    try:
        active_from = date.fromisoformat(active_from_raw)
    except ValueError:
        active_from = date(2026, 12, 30)

    if action is None:
        return {
            "ok": False,
            "error": "MISSING_OR_INVALID_ACTION(use start|stop or JSON payload action)",
            "mode": mode,
            "broker_power_rpc_sent": False,
        }

    force = bool(params.get("force") is True)
    confirm = str(params.get("confirm") or "")
    if not dry_run and force and mode == "manual":
        needed = "STOP_VM_NOW" if action == "stop" else "START_VM_NOW"
        if confirm != needed:
            return {
                "ok": False,
                "error": f"FORCE_REQUIRES_CONFIRM({needed})",
                "mode": mode,
                "action": action,
                "broker_power_rpc_sent": False,
            }

    trading_day = is_exchange_trading_day(date_checked)
    allowed, skip_reason = _decide_schedule(
        action,
        now_msk=now_msk,
        date_checked=date_checked,
        active_from=active_from,
        is_timer=(mode == "timer"),
        force=force,
    )

    base_info: dict[str, Any] = {
        "action": action,
        "mode": mode,
        "dry_run": dry_run,
        "today_msk": today_msk.isoformat(),
        "now_msk": now_msk.strftime("%Y-%m-%d %H:%M:%S MSK"),
        "date_checked": date_checked.isoformat(),
        "is_exchange_trading_day": trading_day,
        "active_from": active_from.isoformat(),
        "calendar_and_active_from_ok": (
            (date_checked >= active_from) and (trading_day if action == "start" else True)
        ),
        "decision_allowed_now_time": allowed,
        "skip_reason_now_time": skip_reason,
        "instance_id": instance_id,
        "broker_power_rpc_sent": False,
    }

    token: str | None = None
    try:
        token = _get_iam_token(context)
        url = f"{COMPUTE_BASE}/{instance_id}"
        inst = _http_json("GET", url, token=token, timeout_s=15.0)
        status_before = str(inst.get("status") or "UNKNOWN").upper()
        ip_before = _extract_public_ip(inst)
        base_info["status_before"] = status_before
        base_info["public_ip"] = ip_before

        if dry_run:
            already = (action == "start" and status_before == "RUNNING") or (
                action == "stop" and status_before == "STOPPED"
            )
            base_info["ok"] = True
            base_info["idempotent_skip_if_executed_now"] = already
            base_info["note_ru"] = (
                "DRY_RUN: сделан только GET статуса ВМ. Команды :start/:stop НЕ отправлялись."
            )
            return base_info

        if not allowed:
            base_info["ok"] = True
            base_info["skipped"] = True
            base_info["reason"] = skip_reason
            return base_info

        if (action == "start" and status_before == "RUNNING") or (
            action == "stop" and status_before == "STOPPED"
        ):
            base_info["ok"] = True
            base_info["skipped"] = True
            base_info["reason"] = "already_running" if action == "start" else "already_stopped"
            return base_info

        _http_json("POST", f"{url}:{action}", token=token, json_body={}, timeout_s=20.0)
        base_info["broker_power_rpc_sent"] = True

        target = "RUNNING" if action == "start" else "STOPPED"
        budget_s = 75.0 if action == "start" else 90.0
        deadline = time.monotonic() + budget_s
        status_after = status_before
        while time.monotonic() < deadline:
            time.sleep(3.0)
            cur = _http_json("GET", url, token=token, timeout_s=10.0)
            status_after = str(cur.get("status") or status_after).upper()
            if status_after == target:
                base_info["ok"] = True
                base_info["status_after"] = status_after
                base_info["public_ip_after"] = _extract_public_ip(cur)
                return base_info

        base_info["ok"] = False
        base_info["status_after"] = status_after
        base_info["error"] = f"timeout waiting status {target} (last={status_after})"
        return base_info
    except Exception as exc:
        return {
            **base_info,
            "ok": False,
            "error": _mask(f"{type(exc).__name__}: {exc}", token)[:350],
            "broker_power_rpc_sent": bool(base_info.get("broker_power_rpc_sent")),
        }
