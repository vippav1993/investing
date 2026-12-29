"""Cloud Shell installer/operator for the MOEX VM power Cloud Function.

Usage inside Yandex Cloud Shell (authenticated as folder owner):
  curl -fsSL https://raw.githubusercontent.com/vippav1993/investing/main/scripts/ops/cloudshell_vm_power.py | python3 - phase1-dry-run 2026-12-30
  curl -fsSL https://raw.githubusercontent.com/vippav1993/investing/main/scripts/ops/cloudshell_vm_power.py | python3 - phase2-activate 2026-12-30
  curl -fsSL https://raw.githubusercontent.com/vippav1993/investing/main/scripts/ops/cloudshell_vm_power.py | python3 - pause
  curl -fsSL https://raw.githubusercontent.com/vippav1993/investing/main/scripts/ops/cloudshell_vm_power.py | python3 - resume
  curl -fsSL https://raw.githubusercontent.com/vippav1993/investing/main/scripts/ops/cloudshell_vm_power.py | python3 - status

Phase 1 creates the function + version + invoker role binding and runs only dry-run
invocations (never POSTs :start/:stop, never creates triggers).
Phase 2 creates the two MON-FRI timer triggers after a dry-run-verified phase 1.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

FOLDER_ID = "b1g9eh632e8brd8ad951"
INSTANCE_ID = "fv4q9g4ljm5qalopdcml"
SA_ID = "aje00ci37560k5jhna7k"
FN_NAME = "moex-vm-power-scheduler"
TRIG_START = "moex-vm-power-start-0940"
TRIG_STOP = "moex-vm-power-stop-2000"
CRON_START = "40 6 ? * MON-FRI"  # 09:40 MSK (UTC+0 in Yandex timer triggers)
CRON_STOP = "0 17 ? * MON-FRI"  # 20:00 MSK (UTC+0)

RAW_FN_URL = (
    "https://raw.githubusercontent.com/vippav1993/investing/main/infra/serverless/vm_power/index.py"
)
EXPECTED_FN_SHA256 = "f5e88b98bd9941a2838630c7663c68e302bfdad33319b4b39e1000dded1c98b3"
DEFAULT_ACTIVE_FROM = "2026-12-30"


class InstallerError(RuntimeError):
    pass


def _yc_bin() -> str:
    found = shutil.which("yc")
    if found:
        return found
    for cand in ("/usr/local/bin/yc", str(Path.home() / "yandex-cloud" / "bin" / "yc")):
        if Path(cand).is_file():
            return cand
    raise InstallerError("yc CLI not found in PATH; open Yandex Cloud Shell in browser")


def _run_yc(
    args: list[str], *, timeout: int = 180, check: bool = True
) -> subprocess.CompletedProcess[str]:
    cmd = [_yc_bin(), *args]
    proc = subprocess.run(  # noqa: S603 - fixed argument lists, shell=False
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if check and proc.returncode != 0:
        tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-1200:]
        raise InstallerError(f"yc {' '.join(args[:4])} failed rc={proc.returncode}: {tail}")
    return proc


def _fetch_url_bytes(url: str, timeout: float = 25.0) -> bytes:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname != "raw.githubusercontent.com":
        raise InstallerError(f"refused unexpected download host: {parts.hostname}")
    req = urllib.request.Request(  # noqa: S310 - https + raw.githubusercontent.com only
        url, headers={"User-Agent": "moex-vm-power-installer"}, method="GET"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - host allowlisted
        data: bytes = resp.read()
    return data


def _normalize_lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def download_verified_index(max_attempts: int = 30, sleep_s: float = 3.0) -> bytes:
    last_sha = ""
    for attempt in range(1, max_attempts + 1):
        raw = _fetch_url_bytes(RAW_FN_URL)
        norm = _normalize_lf(raw)
        last_sha = hashlib.sha256(norm).hexdigest()
        if last_sha == EXPECTED_FN_SHA256:
            return norm
        print(
            f"[download] attempt {attempt}/{max_attempts}: raw sha256={last_sha[:12]}... "
            f"expected {EXPECTED_FN_SHA256[:12]}... (waiting for CDN cache)",
            flush=True,
        )
        if attempt < max_attempts:
            time.sleep(sleep_s)
    raise InstallerError(f"downloaded index.py sha256 {last_sha} != expected {EXPECTED_FN_SHA256}")


def build_source_zip(index_bytes: bytes) -> Path:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        info = zipfile.ZipInfo("index.py", date_time=(2026, 1, 1, 0, 0, 0))
        info.external_attr = 0o644 << 16
        zf.writestr(info, index_bytes)
    out = Path(tempfile.gettempdir()) / "moex-vm-power-index.zip"
    out.write_bytes(buf.getvalue())
    with zipfile.ZipFile(out, "r") as check_zf:
        names = check_zf.namelist()
        if names != ["index.py"]:
            raise InstallerError(f"bad zip layout: {names}")
        packed = check_zf.read("index.py")
        if hashlib.sha256(packed).hexdigest() != EXPECTED_FN_SHA256:
            raise InstallerError("zip payload sha256 mismatch")
    return out


def _parse_json_list(raw: str) -> list[dict[str, Any]]:
    txt = (raw or "").strip()
    if not txt:
        return []
    parsed = json.loads(txt)
    if isinstance(parsed, list):
        return [x for x in parsed if isinstance(x, dict)]
    if isinstance(parsed, dict):
        for v in parsed.values():
            if isinstance(v, list):
                return [x for x in v if isinstance(x, dict)]
        return [parsed]
    return []


_PREFERRED_RUNTIMES = ("python312", "python311", "python310", "python314")


def _candidate_runtimes() -> list[str]:
    found: set[str] = set()
    proc = _run_yc(
        [
            "serverless",
            "function",
            "runtime",
            "list",
            "--folder-id",
            FOLDER_ID,
            "--format",
            "json",
        ],
        check=False,
        timeout=60,
    )
    blob = (proc.stdout or "") + "\n" + (proc.stderr or "")
    found.update(re.findall(r"\bpython3\d+\b", blob))
    ordered: list[str] = [r for r in _PREFERRED_RUNTIMES if r in found]
    ordered += sorted(found - set(ordered), reverse=True)
    for r in _PREFERRED_RUNTIMES:
        if r not in ordered:
            ordered.append(r)
    return ordered


def _clean_yc_error(proc: subprocess.CompletedProcess[str]) -> str:
    raw = (proc.stderr or "") + "\n" + (proc.stdout or "")
    kept: list[str] = []
    for line in raw.splitlines():
        low = line.lower()
        if (
            "trace file" in low
            or "config/yandex-cloud/logs" in low
            or "if you are going to ask" in low
            or line.strip() in ("", "|", "ERROR:")
        ):
            continue
        kept.append(line.strip())
    text = "\n".join(kept).strip()
    return text[:1800] if text else f"yc exited with rc={proc.returncode}"


def create_version_with_fallback(active_from: str, zip_path: Path) -> str:
    errors: list[str] = []
    for rt in _candidate_runtimes():
        try:
            create_version(active_from, zip_path, rt)
            return rt
        except InstallerError as exc:
            msg = str(exc)
            errors.append(f"{rt}: {msg[:1200]}")
            first_line = next(
                (ln for ln in msg.splitlines() if "Field" in ln or "pattern" in ln), msg[:200]
            )
            print(f"[version] runtime {rt} failed: {first_line[:240]}", flush=True)
    raise InstallerError("all runtime candidates failed:\n" + "\n".join(errors[-4:]))


def ensure_function_exists() -> bool:
    proc = _run_yc(["serverless", "function", "list", "--folder-id", FOLDER_ID, "--format", "json"])
    items = _parse_json_list(proc.stdout)
    for it in items:
        if it.get("name") == FN_NAME:
            return False
    _run_yc(["serverless", "function", "create", FN_NAME, "--folder-id", FOLDER_ID], timeout=180)
    return True


def ensure_invoker_binding() -> bool:
    proc = _run_yc(
        [
            "resource-manager",
            "folder",
            "add-access-binding",
            FOLDER_ID,
            "--role",
            "functions.functionInvoker",
            "--service-account-id",
            SA_ID,
        ],
        check=False,
        timeout=120,
    )
    if proc.returncode != 0:
        blob = ((proc.stderr or "") + (proc.stdout or "")).lower()
        if not ("already" in blob or "exists" in blob):
            raise InstallerError(f"add-access-binding failed: {blob[-600:]}")
    check = _run_yc(
        [
            "resource-manager",
            "folder",
            "list-access-bindings",
            FOLDER_ID,
            "--format",
            "json",
        ],
        timeout=120,
    )
    txt = check.stdout or ""
    if SA_ID not in txt or "functions.functionInvoker" not in txt:
        raise InstallerError("invoker role binding not visible in list-access-bindings")
    return True


def create_version(active_from: str, zip_path: Path, runtime: str) -> None:
    base = [
        "serverless",
        "function",
        "version",
        "create",
        "--function-name",
        FN_NAME,
        "--runtime",
        runtime,
        "--entrypoint",
        "index.main",
        "--memory",
        "128MB",
        "--execution-timeout",
        "150s",
        "--service-account-id",
        SA_ID,
        "--source-path",
        str(zip_path),
        "--folder-id",
        FOLDER_ID,
    ]
    env_pair = [
        "--environment",
        f"VM_INSTANCE_ID={INSTANCE_ID}",
        "--environment",
        f"ACTIVE_FROM={active_from}",
    ]
    proc = _run_yc([*base, *env_pair], check=False, timeout=300)
    if proc.returncode == 0:
        return
    err_blob = ((proc.stderr or "") + (proc.stdout or "")).lower()
    if "unknown flag" in err_blob:
        proc2 = _run_yc(
            [
                *base,
                "--environment",
                f"VM_INSTANCE_ID={INSTANCE_ID},ACTIVE_FROM={active_from}",
            ],
            check=False,
            timeout=300,
        )
        if proc2.returncode == 0:
            return
        raise InstallerError(
            "version create failed (comma-env fallback too): " + _clean_yc_error(proc2)
        )
    raise InstallerError("version create failed: " + _clean_yc_error(proc))


def _get_vm_status() -> str:
    proc = _run_yc(
        ["compute", "instance", "get", INSTANCE_ID, "--folder-id", FOLDER_ID, "--format", "json"]
    )
    data = json.loads(proc.stdout)
    return str(data.get("status") or "UNKNOWN")


def _parse_invoke_body(stdout: str) -> dict[str, Any]:
    txt = (stdout or "").strip()

    def _from_obj(obj: Any) -> dict[str, Any] | None:
        if isinstance(obj, dict):
            if "broker_power_rpc_sent" in obj or ("ok" in obj and "mode" in obj):
                return obj
            if "body" in obj:
                body = obj["body"]
                if isinstance(body, dict):
                    return _from_obj(body) or body
                if isinstance(body, str):
                    return _parse_invoke_body(body)
            if "output" in obj and isinstance(obj["output"], (dict, str)):
                val = obj["output"]
                return _from_obj(val) if isinstance(val, dict) else _parse_invoke_body(val)
        return None

    if txt.startswith("{"):
        try:
            obj = json.loads(txt)
        except ValueError:
            obj = None
        found = _from_obj(obj)
        if found is not None:
            return found

    start = txt.find("{")
    end = txt.rfind("}")
    if 0 <= start < end:
        chunk = txt[start : end + 1]
        try:
            obj = json.loads(chunk)
            found = _from_obj(obj)
            if found is not None:
                return found
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    raise InstallerError(f"could not parse invoke JSON from output: {txt[:500]}")


def invoke_fn(payload: dict[str, Any]) -> dict[str, Any]:
    proc = _run_yc(
        [
            "serverless",
            "function",
            "invoke",
            FN_NAME,
            "--folder-id",
            FOLDER_ID,
            "--data",
            json.dumps(payload, separators=(",", ":")),
        ],
        timeout=150,
    )
    return _parse_invoke_body(proc.stdout)


def _list_triggers() -> list[dict[str, Any]]:
    proc = _run_yc(["serverless", "trigger", "list", "--folder-id", FOLDER_ID, "--format", "json"])
    return _parse_json_list(proc.stdout)


def _trigger_names(items: list[dict[str, Any]]) -> list[str]:
    return [str(it.get("name") or "") for it in items]


def phase1_dry_run(active_from: str = DEFAULT_ACTIVE_FROM) -> dict[str, Any]:
    print("[phase1] downloading and verifying function source...", flush=True)
    index_bytes = download_verified_index()
    zip_path = build_source_zip(index_bytes)

    status_before = _get_vm_status()
    print(f"[phase1] VM status before: {status_before}", flush=True)

    _run_yc(["resource-manager", "folder", "get", FOLDER_ID, "--format", "json"], timeout=60)
    created = ensure_function_exists()
    print(f"[phase1] function ensured (newly_created={created})", flush=True)

    invoker_ok = ensure_invoker_binding()
    print("[phase1] invoker role binding verified", flush=True)

    print(f"[phase1] creating version ACTIVE_FROM={active_from} ...", flush=True)
    runtime = create_version_with_fallback(active_from, zip_path)
    print(f"[phase1] version created ({runtime}) and activated as $latest", flush=True)

    checks: list[dict[str, Any]] = [
        {
            "name": "start_2026_12_30_allowed_calendar",
            "payload": {"action": "start", "dry_run": True, "date_override": "2026-12-30"},
            "expect_calendar_ok": True,
            "expect_ok": True,
        },
        {
            "name": "stop_2026_12_30_allowed_calendar",
            "payload": {"action": "stop", "dry_run": True, "date_override": "2026-12-30"},
            "expect_calendar_ok": True,
            "expect_ok": True,
        },
        {
            "name": "start_2026_12_31_blocked_holiday",
            "payload": {"action": "start", "dry_run": True, "date_override": "2026-12-31"},
            "expect_calendar_ok": False,
            "expect_ok": True,
        },
        {
            "name": "start_2027_01_01_blocked_holiday",
            "payload": {"action": "start", "dry_run": True, "date_override": "2027-01-01"},
            "expect_calendar_ok": False,
            "expect_ok": True,
        },
        {
            "name": "start_2027_01_07_blocked_holiday",
            "payload": {"action": "start", "dry_run": True, "date_override": "2027-01-07"},
            "expect_calendar_ok": False,
            "expect_ok": True,
        },
        {
            "name": "manual_default_is_dry_run",
            "payload": {"action": "stop", "date_override": "2026-12-30"},
            "expect_calendar_ok": True,
            "expect_ok": True,
        },
    ]

    dry_results: list[dict[str, Any]] = []
    all_ok = True
    for case in checks:
        resp = invoke_fn(case["payload"])
        safe = {
            "name": case["name"],
            "ok": resp.get("ok"),
            "mode": resp.get("mode"),
            "dry_run": resp.get("dry_run"),
            "calendar_and_active_from_ok": resp.get("calendar_and_active_from_ok"),
            "is_exchange_trading_day": resp.get("is_exchange_trading_day"),
            "status_before": resp.get("status_before"),
            "public_ip": resp.get("public_ip"),
            "broker_power_rpc_sent": resp.get("broker_power_rpc_sent"),
            "error": resp.get("error"),
        }
        case_pass = (
            resp.get("ok") is case["expect_ok"]
            and resp.get("dry_run") is True
            and resp.get("broker_power_rpc_sent") is False
            and resp.get("calendar_and_active_from_ok") is case["expect_calendar_ok"]
        )
        safe["passed"] = case_pass
        all_ok = all_ok and case_pass
        dry_results.append(safe)
        print(f"[dry-run] {case['name']}: passed={case_pass}", flush=True)

    # Fail-closed check for malformed timer payload (must never touch VM)
    bad_timer = invoke_fn({"messages": [{"details": {"payload": "not-json"}}]})
    bad_ok = bad_timer.get("ok") is False and bad_timer.get("broker_power_rpc_sent") is False
    all_ok = all_ok and bad_ok
    print(f"[dry-run] malformed_timer_fail_closed: passed={bad_ok}", flush=True)

    status_after = _get_vm_status()
    triggers_now = _trigger_names(_list_triggers())
    our_triggers_absent = TRIG_START not in triggers_now and TRIG_STOP not in triggers_now
    status_unchanged = status_before == status_after
    all_ok = all_ok and status_unchanged and our_triggers_absent

    result = {
        "phase1_ok": all_ok,
        "function": FN_NAME,
        "function_newly_created": created,
        "runtime": runtime,
        "active_from": active_from,
        "version_created": True,
        "invoker_role_verified": invoker_ok,
        "vm_status_before": status_before,
        "vm_status_after": status_after,
        "vm_status_unchanged": status_unchanged,
        "triggers_created": not our_triggers_absent,
        "existing_triggers_total": len(triggers_now),
        "dry_runs": dry_results,
        "malformed_timer_fail_closed": bad_ok,
    }
    print("PHASE1_RESULT=" + json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    if not all_ok:
        raise InstallerError("phase1 verification failed — do NOT run phase2 yet")
    return result


def _create_timer(name: str, cron: str, action: str) -> None:
    payload = json.dumps({"action": action, "source": "timer"}, separators=(",", ":"))
    _run_yc(
        [
            "serverless",
            "trigger",
            "create",
            "timer",
            name,
            "--cron-expression",
            cron,
            "--payload",
            payload,
            "--invoke-function-name",
            FN_NAME,
            "--invoke-function-tag",
            "$latest",
            "--invoke-function-service-account-id",
            SA_ID,
            "--folder-id",
            FOLDER_ID,
        ],
        timeout=180,
    )


def phase2_activate(active_from: str = DEFAULT_ACTIVE_FROM) -> dict[str, Any]:
    print("[phase2] building verified source zip and creating version...", flush=True)
    index_bytes = download_verified_index(max_attempts=10, sleep_s=3.0)
    zip_path = build_source_zip(index_bytes)
    ensure_function_exists()
    ensure_invoker_binding()
    runtime = create_version_with_fallback(active_from, zip_path)
    print(f"[phase2] version created and activated as $latest (runtime={runtime})", flush=True)

    probe = invoke_fn({"action": "stop", "dry_run": True, "date_override": active_from})
    if not (
        probe.get("ok") is True
        and probe.get("dry_run") is True
        and probe.get("broker_power_rpc_sent") is False
    ):
        raise InstallerError(f"phase2 pre-activation dry-run probe failed: {probe}")

    existing = _trigger_names(_list_triggers())
    created_now: list[str] = []
    if TRIG_START not in existing:
        _create_timer(TRIG_START, CRON_START, "start")
        created_now.append(TRIG_START)
    if TRIG_STOP not in existing:
        _create_timer(TRIG_STOP, CRON_STOP, "stop")
        created_now.append(TRIG_STOP)

    trig_details: list[dict[str, Any]] = []
    for name in (TRIG_START, TRIG_STOP):
        p = _run_yc(
            ["serverless", "trigger", "get", name, "--folder-id", FOLDER_ID, "--format", "json"],
            check=False,
            timeout=60,
        )
        if p.returncode == 0 and (p.stdout or "").strip():
            obj = json.loads(p.stdout)
            trig_details.append(_trigger_summary(obj, name))
        else:
            trig_details.append({"name": name, "get_rc": p.returncode})

    by_name = {str(d.get("name")): d for d in trig_details}
    s_trig = by_name.get(TRIG_START, {})
    t_trig = by_name.get(TRIG_STOP, {})
    phase2_ok = (
        s_trig.get("cron") == CRON_START
        and s_trig.get("action") == "start"
        and s_trig.get("status") == "ACTIVE"
        and t_trig.get("cron") == CRON_STOP
        and t_trig.get("action") == "stop"
        and t_trig.get("status") == "ACTIVE"
    )

    result = {
        "phase2_ok": phase2_ok,
        "active_from": active_from,
        "newly_created_triggers": created_now,
        "triggers": trig_details,
        "schedule_msk": {"start": "09:40 MON-FRI (trading days only)", "stop": "20:00 MON-FRI"},
    }
    print("PHASE2_RESULT=" + json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    if not phase2_ok:
        raise InstallerError(f"phase2 timer verification failed: {trig_details}")
    return result


def _trigger_summary(obj: dict[str, Any], default_name: str) -> dict[str, Any]:
    rule = obj.get("rule") or obj.get("triggerSpec") or obj.get("trigger_spec") or {}
    timer = (rule.get("timer") or {}) if isinstance(rule, dict) else {}
    if not isinstance(timer, dict):
        timer = {}
    cron = timer.get("cronExpression") or timer.get("cron_expression")
    raw_payload = timer.get("payload")
    action = None
    if isinstance(raw_payload, str) and raw_payload.strip():
        try:
            p_obj = json.loads(raw_payload)
            if isinstance(p_obj, dict):
                action = p_obj.get("action")
        except ValueError:
            action = None
    inv = (
        timer.get("invokeFunctionWithRetry")
        or timer.get("invoke_function_with_retry")
        or timer.get("invokeFunction")
        or timer.get("invoke_function")
        or {}
    )
    if not isinstance(inv, dict):
        inv = {}
    return {
        "name": obj.get("name", default_name),
        "id": obj.get("id"),
        "status": obj.get("status"),
        "cron": cron,
        "action": action,
        "function_tag": inv.get("functionTag") or inv.get("function_tag"),
        "service_account_id": inv.get("serviceAccountId") or inv.get("service_account_id"),
    }


def _pause_resume(action: str) -> dict[str, Any]:
    outcomes: dict[str, Any] = {}
    for name in (TRIG_START, TRIG_STOP):
        p = _run_yc(
            ["serverless", "trigger", action, name, "--folder-id", FOLDER_ID],
            check=False,
            timeout=60,
        )
        outcomes[name] = {
            "rc": p.returncode,
            "err": (p.stderr or "")[-200:] if p.returncode else "",
        }
    result = {f"trigger_{action}_result": outcomes}
    print("TRIGGER_CONTROL=" + json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    return result


def status_report() -> dict[str, Any]:
    fn_proc = _run_yc(
        ["serverless", "function", "get", FN_NAME, "--folder-id", FOLDER_ID, "--format", "json"],
        check=False,
        timeout=60,
    )
    trigs = _list_triggers()
    ours = [t for t in trigs if t.get("name") in (TRIG_START, TRIG_STOP)]
    details: list[dict[str, Any]] = []
    for name in (TRIG_START, TRIG_STOP):
        p = _run_yc(
            ["serverless", "trigger", "get", name, "--folder-id", FOLDER_ID, "--format", "json"],
            check=False,
            timeout=60,
        )
        if p.returncode == 0 and (p.stdout or "").strip():
            try:
                obj = json.loads(p.stdout)
                if isinstance(obj, dict):
                    details.append(_trigger_summary(obj, name))
                    continue
            except ValueError:
                pass
        details.append({"name": name, "present_in_list": any(t.get("name") == name for t in ours)})
    report = {
        "vm_status": _get_vm_status(),
        "function_present": fn_proc.returncode == 0,
        "triggers": details,
    }
    print("STATUS_RESULT=" + json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    return report


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    mode = args[0] if args else "status"
    active_from = args[1] if len(args) > 1 else DEFAULT_ACTIVE_FROM

    if mode == "phase1-dry-run":
        phase1_dry_run(active_from)
    elif mode == "phase2-activate":
        phase2_activate(active_from)
    elif mode == "pause":
        _pause_resume("pause")
    elif mode == "resume":
        _pause_resume("resume")
    elif mode == "status":
        status_report()
    else:
        print(
            f"Unknown mode {mode!r}. Use: phase1-dry-run | phase2-activate | pause | resume | status"
        )
        return 2
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except InstallerError as exc:
        print(f"INSTALLER_ERROR: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
