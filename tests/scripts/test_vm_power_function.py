from __future__ import annotations

import importlib.util
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
FN_PATH = ROOT / "infra" / "serverless" / "vm_power" / "index.py"


def _load_fn() -> ModuleType:
    spec = importlib.util.spec_from_file_location("vm_power_serverless_fn", FN_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


fn = _load_fn()


def _load_exchange_day_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "exchange_day_guard", ROOT / "scripts" / "ops" / "exchange_day_guard.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


exchange_day_guard = _load_exchange_day_guard()


def test_calendar_matches_project_exchange_day_guard_for_400_days() -> None:
    d = date(2026, 12, 20)
    for _ in range(400):
        assert fn.is_exchange_trading_day(d) == exchange_day_guard.is_exchange_trading_day(d)
        d += timedelta(days=1)
    assert fn.is_exchange_trading_day(date(2026, 12, 31)) is False
    assert fn.is_exchange_trading_day(date(2027, 1, 1)) is False
    assert fn.is_exchange_trading_day(date(2027, 1, 7)) is False
    assert fn.is_exchange_trading_day(date(2027, 1, 4)) is True


class FakeClockDatetime(datetime):
    FIXED: datetime = datetime(2026, 12, 30, 6, 40, tzinfo=UTC)  # 09:40 MSK

    @classmethod
    def now(cls, tz: Any = None) -> Any:
        if tz is None:
            return cls.FIXED.replace(tzinfo=None)
        return cls.FIXED.astimezone(tz)


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(fn, "datetime", FakeClockDatetime)
    return FakeClockDatetime


def _ctx() -> Any:
    return SimpleNamespace(token="t1.fakeIamTokenForTestsOnly1234567890", service_account_id="sa-1")


def _env(**kw: str) -> dict[str, str]:
    out = {"VM_INSTANCE_ID": "inst-test-1", "ACTIVE_FROM": "2026-12-30", "POWER_ACTION": ""}
    out.update(kw)
    return out


def _mock_http(monkeypatch: pytest.MonkeyPatch, statuses: list[str]) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    queue = list(statuses)

    def fake_http(
        method: str, url: str, *, token: str, json_body: Any = None, timeout_s: float = 15.0
    ) -> dict[str, Any]:
        assert token.startswith("t1.")
        calls.append((method, url))
        if method == "GET":
            st = queue.pop(0) if len(queue) > 1 else (queue[0] if queue else "RUNNING")
            return {
                "status": st,
                "networkInterfaces": [
                    {"primaryV4Address": {"oneToOneNat": {"address": "153.51.182.81"}}}
                ],
            }
        return {"id": "op-1", "done": False}

    monkeypatch.setattr(fn, "_http_json", fake_http)
    monkeypatch.setattr(fn.time, "sleep", lambda _s: None)
    return calls


def test_calendar_dry_run_matrix_and_zero_power_rpc(
    clock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _mock_http(monkeypatch, ["RUNNING"])
    cases = [
        ("start", "2026-12-30", True),
        ("stop", "2026-12-30", True),
        ("start", "2026-12-29", False),  # before active_from
        ("start", "2026-12-31", False),
        ("start", "2027-01-01", False),
        ("start", "2027-01-07", False),
        ("start", "2027-01-04", True),
    ]
    for action, dstr, expected_ok in cases:
        r = fn.main({"action": action, "dry_run": True, "date_override": dstr}, _ctx(), _env=_env())
        assert r["ok"] is True
        assert r["dry_run"] is True
        assert r["calendar_and_active_from_ok"] is expected_ok
        assert r["broker_power_rpc_sent"] is False
        assert "POST" not in [m for m, _ in calls]
        assert "t1.fakeIamToken" not in json.dumps(r)


def test_manual_defaults_to_dry_run_even_without_dry_run_key(
    clock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _mock_http(monkeypatch, ["RUNNING"])
    r = fn.main({"action": "stop"}, _ctx(), _env=_env())
    assert r["dry_run"] is True and r["broker_power_rpc_sent"] is False
    assert all(m == "GET" for m, _ in calls)


def test_timer_action_extraction_from_payload_and_fail_closed(
    clock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _mock_http(monkeypatch, ["RUNNING", "RUNNING", "RUNNING"])
    # Holiday start via timer -> skipped, never POST
    ev_hol = {
        "messages": [{"details": {"payload": json.dumps({"action": "start", "source": "timer"})}}]
    }
    clock.FIXED = datetime(2026, 12, 31, 6, 40, tzinfo=UTC)  # 31.12 09:40 MSK
    r_hol = fn.main(ev_hol, _ctx(), _env=_env())
    assert r_hol["mode"] == "timer" and r_hol["dry_run"] is False
    assert (
        r_hol["ok"] is True
        and r_hol.get("skipped") is True
        and r_hol["reason"] == "NOT_EXCHANGE_TRADING_DAY"
    )
    assert all(m == "GET" for m, _ in calls)

    # Invalid timer payload -> refuses cleanly, no POST
    ev_bad = {"messages": [{"details": {"payload": "garbage"}}]}
    r_bad = fn.main(ev_bad, _ctx(), _env=_env())
    assert r_bad["ok"] is False and r_bad["broker_power_rpc_sent"] is False
    assert all(m == "GET" for m, _ in calls)


def test_live_start_and_stop_execute_once_with_status_poll(
    clock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.FIXED = datetime(2026, 12, 30, 6, 40, tzinfo=UTC)  # 09:40 MSK
    calls = _mock_http(monkeypatch, ["STOPPED", "STARTING", "RUNNING"])
    ev = {"messages": [{"details": {"payload": '{"action":"start"}'}}]}
    r = fn.main(ev, _ctx(), _env=_env())
    assert r["ok"] is True and r["status_after"] == "RUNNING" and r["broker_power_rpc_sent"] is True
    posts = [u for m, u in calls if m == "POST"]
    assert posts == ["https://compute.api.cloud.yandex.net/compute/v1/instances/inst-test-1:start"]

    # Idempotent: already RUNNING -> no second POST
    calls2 = _mock_http(monkeypatch, ["RUNNING"])
    r2 = fn.main(ev, _ctx(), _env=_env())
    assert r2["ok"] is True and r2["skipped"] is True and r2["reason"] == "already_running"
    assert all(m == "GET" for m, _ in calls2)

    # Live stop outside evening window (09:40 MSK) -> skipped, no POST
    r_out = fn.main(
        {"messages": [{"details": {"payload": '{"action":"stop"}'}}]}, _ctx(), _env=_env()
    )
    assert (
        r_out["ok"] is True
        and r_out.get("skipped") is True
        and "OUTSIDE_STOP_WINDOW" in r_out["reason"]
    )
    assert all(m == "GET" for m, _ in calls2)

    # Live stop inside evening window (20:05 MSK) -> executes stop
    clock.FIXED = datetime(2026, 12, 30, 17, 5, tzinfo=UTC)
    calls3 = _mock_http(monkeypatch, ["RUNNING", "STOPPING", "STOPPED"])
    r_stop = fn.main(
        {"messages": [{"details": {"payload": '{"action":"stop"}'}}]}, _ctx(), _env=_env()
    )
    assert r_stop["ok"] is True and r_stop["status_after"] == "STOPPED"
    assert any(u.endswith(":stop") for m, u in calls3 if m == "POST")


def test_token_never_leaks_on_http_error(clock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_kw: Any) -> Any:
        raise fn.PowerFnError("HTTP 403 from Compute API: bad token t1.secretTokenValue12345")

    monkeypatch.setattr(fn, "_http_json", boom)
    r = fn.main({"action": "stop", "dry_run": True}, _ctx(), _env=_env())
    blob = json.dumps(r)
    assert r["ok"] is False and "secretTokenValue12345" not in blob and "t1.secret" not in blob
