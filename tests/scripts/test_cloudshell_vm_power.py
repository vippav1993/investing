from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_mod(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


installer = _load_mod("cloudshell_vm_power", ROOT / "scripts" / "ops" / "cloudshell_vm_power.py")
fn = _load_mod(
    "vm_power_fn_for_installer_test", ROOT / "infra" / "serverless" / "vm_power" / "index.py"
)


@pytest.fixture(autouse=True)
def _pin_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    class FixedDT(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            base = datetime(2026, 12, 30, 6, 40, tzinfo=UTC)
            return base.astimezone(tz) if tz is not None else base.replace(tzinfo=None)

    monkeypatch.setattr(fn, "datetime", FixedDT)
    monkeypatch.setattr(
        fn,
        "_get_iam_token",
        lambda _ctx: "t1.fakeTokenForInstallerTests123456",
    )

    def fake_http(
        method: str, url: str, *, token: str, json_body: Any = None, timeout_s: float = 15.0
    ) -> dict[str, Any]:
        assert method == "GET", f"installer tests must never send {method} to Compute API"
        return {"status": "RUNNING", "networkInterfaces": []}

    monkeypatch.setattr(fn, "_http_json", fake_http)


def test_expected_sha256_matches_committed_function_source() -> None:
    raw = (ROOT / "infra" / "serverless" / "vm_power" / "index.py").read_bytes()
    norm = installer._normalize_lf(raw)
    assert hashlib.sha256(norm).hexdigest() == installer.EXPECTED_FN_SHA256


def test_build_source_zip_single_index_with_expected_hash(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(installer.tempfile, "gettempdir", lambda: str(tmp_path))
    norm = installer._normalize_lf(
        (ROOT / "infra" / "serverless" / "vm_power" / "index.py").read_bytes()
    )
    zp = installer.build_source_zip(norm)
    with zipfile.ZipFile(zp) as zf:
        assert zf.namelist() == ["index.py"]
        assert hashlib.sha256(zf.read("index.py")).hexdigest() == installer.EXPECTED_FN_SHA256


class FakeYc:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.functions: set[str] = set()
        self.triggers: dict[str, dict[str, Any]] = {}
        self.env_active_from = "2026-12-30"
        self.vm_status = "RUNNING"

    def __call__(
        self, args: list[str], *, timeout: int = 180, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        out = ""
        err = ""
        rc = 0

        if args[:3] == ["resource-manager", "folder", "get"]:
            out = json.dumps({"id": installer.FOLDER_ID, "name": "default"})
        elif args[:3] == ["resource-manager", "folder", "add-access-binding"]:
            out = "{}"
        elif args[:3] == ["resource-manager", "folder", "list-access-bindings"]:
            out = json.dumps(
                [
                    {
                        "roleId": "functions.functionInvoker",
                        "subject": {"id": installer.SA_ID, "type": "serviceAccount"},
                    }
                ]
            )
        elif args[:3] == ["serverless", "function", "runtime"]:
            out = json.dumps([{"id": "python311"}, {"id": "python312"}])
        elif args[:3] == ["serverless", "function", "list"]:
            out = json.dumps([{"name": n, "id": f"id-{n}"} for n in sorted(self.functions)])
        elif args[:3] == ["serverless", "function", "create"]:
            self.functions.add(args[3])
            out = json.dumps({"name": args[3]})
        elif args[:3] == ["serverless", "function", "version"]:
            if "--tags" in args and "$latest" in args:
                return subprocess.CompletedProcess(
                    args,
                    1,
                    stdout="",
                    stderr="tag: Field does not match the pattern /[a-z][-_0-9a-z]*/",
                )
            idx = args.index("--environment")
            env_vals = [args[i + 1] for i, a in enumerate(args) if a == "--environment"]
            if len(env_vals) == 1 and "," in env_vals[0]:
                for pair in env_vals[0].split(","):
                    if pair.startswith("ACTIVE_FROM="):
                        self.env_active_from = pair.split("=", 1)[1]
            else:
                for v in env_vals:
                    if v.startswith("ACTIVE_FROM="):
                        self.env_active_from = v.split("=", 1)[1]
            assert idx >= 0
            assert "--execution-timeout" in args
            assert "--source-path" in args
            out = json.dumps({"id": "ver-1", "status": "ACTIVE"})
        elif args[:3] == ["serverless", "function", "invoke"]:
            data = json.loads(args[args.index("--data") + 1])
            env = {
                "VM_INSTANCE_ID": installer.INSTANCE_ID,
                "ACTIVE_FROM": self.env_active_from,
            }
            resp = fn.main(
                data, SimpleNamespace(token="t1.fakeTokenForInstallerTests123456"), _env=env
            )
            out = json.dumps(resp)
        elif args[:3] == ["serverless", "trigger", "create"]:
            if "--retry-attempts" in args:
                ra = args[args.index("--retry-attempts") + 1]
                if ra not in ("1", "2", "3", "4", "5"):
                    return subprocess.CompletedProcess(
                        args, 1, stdout="", stderr="retry_attempts: value must be in range [1, 5]"
                    )
            name = args[4]
            cron = args[args.index("--cron-expression") + 1]
            payload = args[args.index("--payload") + 1]
            self.triggers[name] = {
                "name": name,
                "id": f"tr-{name}",
                "status": "ACTIVE",
                "rule": {
                    "timer": {
                        "cronExpression": cron,
                        "payload": payload,
                        "invokeFunctionWithRetry": {
                            "functionId": "fn-id-1",
                            "functionTag": args[args.index("--invoke-function-tag") + 1],
                            "serviceAccountId": args[
                                args.index("--invoke-function-service-account-id") + 1
                            ],
                        },
                    }
                },
            }
            out = json.dumps(self.triggers[name])
        elif args[:3] == ["serverless", "trigger", "list"]:
            out = json.dumps(list(self.triggers.values()))
        elif args[:3] == ["serverless", "trigger", "get"]:
            name = args[3]
            if name in self.triggers:
                out = json.dumps(self.triggers[name])
            else:
                rc = 1
                err = "NOT_FOUND"
        elif args[:3] in (["serverless", "trigger", "pause"], ["serverless", "trigger", "resume"]):
            name = args[3]
            if name in self.triggers:
                self.triggers[name]["status"] = "PAUSED" if args[2] == "pause" else "ACTIVE"
            else:
                rc = 1
                err = "NOT_FOUND"
        elif args[:3] == ["compute", "instance", "get"]:
            out = json.dumps({"id": installer.INSTANCE_ID, "status": self.vm_status})
        else:
            out = "{}"
        return subprocess.CompletedProcess(args, rc, stdout=out, stderr=err)


@pytest.fixture()
def fake_yc(monkeypatch: pytest.MonkeyPatch) -> FakeYc:
    fake = FakeYc()
    monkeypatch.setattr(installer, "_run_yc", fake)
    norm = installer._normalize_lf(
        (ROOT / "infra" / "serverless" / "vm_power" / "index.py").read_bytes()
    )
    monkeypatch.setattr(installer, "download_verified_index", lambda **_kw: norm)
    monkeypatch.setattr(installer.time, "sleep", lambda _s: None)
    return fake


def test_phase1_never_creates_triggers_or_sends_power_rpc(fake_yc: FakeYc) -> None:
    res = installer.phase1_dry_run("2026-12-30")
    assert res["phase1_ok"] is True
    assert res["triggers_created"] is False
    assert res["vm_status_unchanged"] is True
    assert res["invoker_role_verified"] is True
    assert fake_yc.triggers == {}
    assert fake_yc.vm_status == "RUNNING"

    for call in fake_yc.calls:
        assert call[:3] != ["serverless", "trigger", "create"]
        assert not (call[:3] == ["compute", "instance"] and "start" in call)
        if call[:3] == ["serverless", "function", "invoke"]:
            payload = json.loads(call[call.index("--data") + 1])
            assert payload.get("dry_run") is not False

    # manual_default_is_dry_run really exercised function default
    manual_cases = [c for c in res["dry_runs"] if c["name"] == "manual_default_is_dry_run"]
    assert len(manual_cases) == 1 and manual_cases[0]["dry_run"] is True
    assert res["malformed_timer_fail_closed"] is True


def test_phase2_creates_exact_timers_idempotently_and_pause_resume(fake_yc: FakeYc) -> None:
    res = installer.phase2_activate("2026-12-30")
    assert res["phase2_ok"] is True
    assert set(res["newly_created_triggers"]) == {
        installer.TRIG_START,
        installer.TRIG_STOP,
    }
    tm_start = fake_yc.triggers[installer.TRIG_START]["rule"]["timer"]
    tm_stop = fake_yc.triggers[installer.TRIG_STOP]["rule"]["timer"]
    assert tm_start["cronExpression"] == "40 6 ? * MON-FRI"
    assert tm_stop["cronExpression"] == "0 17 ? * MON-FRI"
    assert json.loads(tm_start["payload"]) == {"action": "start", "source": "timer"}
    assert json.loads(tm_stop["payload"]) == {"action": "stop", "source": "timer"}
    assert [d["cron"] for d in res["triggers"]] == ["40 6 ? * MON-FRI", "0 17 ? * MON-FRI"]
    assert [d["action"] for d in res["triggers"]] == ["start", "stop"]
    assert all(d["status"] == "ACTIVE" for d in res["triggers"])
    assert all(d["function_tag"] == "$latest" for d in res["triggers"])
    assert all(d["service_account_id"] == installer.SA_ID for d in res["triggers"])

    creates_1 = [c for c in fake_yc.calls if c[:3] == ["serverless", "trigger", "create"]]
    assert len(creates_1) == 2
    for c in creates_1:
        assert "--invoke-function-service-account-id" in c
        assert c[c.index("--invoke-function-service-account-id") + 1] == installer.SA_ID
        assert c[c.index("--invoke-function-name") + 1] == installer.FN_NAME
        assert "--retry-attempts" not in c
        assert "--retry-interval" not in c
    for c in fake_yc.calls:
        if c[:3] == ["serverless", "function", "version"]:
            assert "--tags" not in c

    installer.phase2_activate("2026-12-30")
    creates_2 = [c for c in fake_yc.calls if c[:3] == ["serverless", "trigger", "create"]]
    assert len(creates_2) == 2  # no duplicates

    installer._pause_resume("pause")
    assert all(t["status"] == "PAUSED" for t in fake_yc.triggers.values())
    installer._pause_resume("resume")
    assert all(t["status"] == "ACTIVE" for t in fake_yc.triggers.values())


def test_parse_invoke_body_variants() -> None:
    inner = {"ok": True, "mode": "manual", "broker_power_rpc_sent": False, "dry_run": True}
    s = json.dumps(inner)
    assert installer._parse_invoke_body(s) == inner
    assert installer._parse_invoke_body(json.dumps({"statusCode": 200, "body": s})) == inner
    noisy = "some log line\n" + json.dumps({"body": s}) + "\ntrailing"
    assert installer._parse_invoke_body(noisy) == inner


def test_runtime_fallback_when_list_empty_and_first_runtime_rejected(
    fake_yc: FakeYc, monkeypatch: pytest.MonkeyPatch
) -> None:
    orig_call = fake_yc.__call__

    def wrapped(
        args: list[str], *, timeout: int = 180, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        if args[:3] == ["serverless", "function", "runtime"]:
            return subprocess.CompletedProcess(args, 0, stdout="[]", stderr="")
        if args[:3] == ["serverless", "function", "version"] and "python312" in args:
            return subprocess.CompletedProcess(
                args, 1, stdout="", stderr="INVALID_ARGUMENT: runtime python312 is not supported"
            )
        return orig_call(args, timeout=timeout, check=check)

    monkeypatch.setattr(installer, "_run_yc", wrapped)
    res = installer.phase1_dry_run("2026-12-30")
    assert res["phase1_ok"] is True
    assert res["runtime"] == "python311"
    assert res["triggers_created"] is False


def test_phase2_fails_closed_if_existing_trigger_has_wrong_cron(fake_yc: FakeYc) -> None:
    installer.phase2_activate("2026-12-30")
    fake_yc.triggers[installer.TRIG_STOP]["rule"]["timer"]["cronExpression"] = "0 19 ? * MON-FRI"
    with pytest.raises(installer.InstallerError):
        installer.phase2_activate("2026-12-30")
