from __future__ import annotations

import base64
import json
from datetime import date
from pathlib import Path

import pytest
from scripts.ops import run_scheduled_kimi_job as kimi_runner
from scripts.ops import vm_power_schedule as vps_power
from scripts.ops.exchange_day_guard import (
    OFFICIAL_NON_TRADING_MAIN_WEEKDAYS,
    is_exchange_trading_day,
)
from scripts.ops.exchange_day_guard import main as guard_main

from moex_agent.data.corporate_calendar import (
    build_session_settlement_map,
    is_moex_main_trading_day,
    official_moex_holiday_overrides_2026_2027,
)

# Synthetic RSA-2048 test keypair generated with openssl for unit tests ONLY (never used outside tests).
TEST_PKCS1_PEM = """-----BEGIN RSA PRIVATE KEY-----
MIIEpAIBAAKCAQEAt9eESrSIvxnJVSWcfYmlhemxVFKlCl5Ih5+oo3qrJicp2q9E
dfE2jANaQpY9cwjTpEgpOQC9yKeK/L+dUxETUTIGyIDt7GEq4mKF7t6XoITsu8Pp
lGN7592yv/RsqCIWL/GJ9Igo0XdFRsHxS6gqNMGdT6Fw3+ccqbgIHlqrd7LwFZqI
fDJxKgljuUl5La9CJXEJg/IJXishQtaqEEVLs7WORUWCxnoUwuYSDF9ZmoBEMM7b
Ve+ljIEPLeGAIMo5Y8/MgjhL2c3m9fqfkzhtvW55kJAiW8DzbwwfksbwPg5DKSxM
Na8yiYSzybjQsNY31Bo/XiipFBEqYmJjbQczcQIDAQABAoIBADgRFzx9UJMPdzJr
lQ1INF3hxn4T8ld2J6KNE64/1AB/wyj5eOSLWvpab2WNUlJJ59nbVA8ZZcfTKPUq
Lv3NYFnL6vutLmJ/w8dlCrmt0wpWX6hn+E2UBY7SMxiNn7GrK58Vh+A2wlQXjt4k
ecV8FNsgDSzi7HysjDZKdNdlCZQoTf7gl6oDa+kpXnjt3s8IqYf4vtnZoS9nc2JD
2+fD7+DKyax7Y8uZyLzHz32E/8USk8sPLLKTq9NyT+nrYITu+hoyTWBcxvuV6udw
CzLqc6Y/IT88CStysvVIcPZUnUNcJRCjaDRXRTqOm+84acrC7ag46m4zMLZQ+g5X
+NIBKC0CgYEAwGkNhwh+vxpJS647pNto4G9TW+vAq9KkgrXVq4cwLyRyYuIrJnG2
aqWaO8xraupDaflVJtKn/pya3BErXwBrboPofJdMU60v4nIHzrTEOzmmzkoeEZ4h
+jmOQTvCtJb7jGWEWturkBQy2eBsiEpI9RKaoDOHjMEO9/O/JhmDTWcCgYEA9JmF
3U/Zr57XZZ6QKE6Kqx7fJm706N+hRrO+9xX533EXGlX19/peWKi4fIk8X2AKU0XY
xYnLa0L45SunsFUVPyIxu+iw7nK373d/3ab1u8XMATbhPIn6wLLn2rFE+LQvAIe7
jek3zvTkieZfi99jnZPoBt/BuMV+Tg496Sm8GWcCgYBzdpdHkTF+PKf/Ym8oXwJw
rF25q5/TfHR8e+HdLSMdJyH9dPuv9k0hcn87o1BSuIH79kPDKGbnw9KqfSMpv3a4
uy+olKKZFDTIDuXghVm8sLwIzzF8IQkCv8c+Hj6ZYIFTnxft7iTmMTjSxnpazzk4
2BEyUbnmHXR+Fyd+FZFVwQKBgQCTZL/p8Og4j/s0XSx5XXrqSxwlSM+EVN4WgNIe
irucDcXiNNKXr+OSgXlKclhTEMioDXrm7nYKGL1rO7c85sh61twpY7ratX5paxU+
OBH0KOkaAjwQAwV7gVN90TzCsbFxHFnE1jivGZtuDcidvOuGVU6IdeWCtl+6IZLl
IiUbGQKBgQCYvqBkT9ZaSuuIUqgcylyU5NxvGSubXyQc3jSSWXvpJ91yTfIv9Ohp
2m4VGxhJY4LjWs1FmPwCDDS+3ThaDrNSWjm5RuhElIaLMjumz85jypKp2Qvh/K8/
cui4dEePJPBfKyB0r7W05/9so8aU7ETCqAujxRI7r27Sh8qT/ND7dg==
-----END RSA PRIVATE KEY-----
"""
TEST_PKCS8_PEM = """-----BEGIN PRIVATE KEY-----
MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQC314RKtIi/GclV
JZx9iaWF6bFUUqUKXkiHn6ijeqsmJynar0R18TaMA1pClj1zCNOkSCk5AL3Ip4r8
v51TERNRMgbIgO3sYSriYoXu3peghOy7w+mUY3vn3bK/9GyoIhYv8Yn0iCjRd0VG
wfFLqCo0wZ1PoXDf5xypuAgeWqt3svAVmoh8MnEqCWO5SXktr0IlcQmD8gleKyFC
1qoQRUuztY5FRYLGehTC5hIMX1magEQwzttV76WMgQ8t4YAgyjljz8yCOEvZzeb1
+p+TOG29bnmQkCJbwPNvDB+SxvA+DkMpLEw1rzKJhLPJuNCw1jfUGj9eKKkUESpi
YmNtBzNxAgMBAAECggEAOBEXPH1Qkw93MmuVDUg0XeHGfhPyV3Ynoo0Trj/UAH/D
KPl45Ita+lpvZY1SUknn2dtUDxllx9Mo9Sou/c1gWcvq+60uYn/Dx2UKua3TClZf
qGf4TZQFjtIzGI2fsasrnxWH4DbCVBeO3iR5xXwU2yANLOLsfKyMNkp012UJlChN
/uCXqgNr6SleeO3ezwiph/i+2dmhL2dzYkPb58Pv4MrJrHtjy5nIvMfPfYT/xRKT
yw8sspOr03JP6etghO76GjJNYFzG+5Xq53ALMupzpj8hPzwJK3Ky9Uhw9lSdQ1wl
EKNoNFdFOo6b7zhpysLtqDjqbjMwtlD6Dlf40gEoLQKBgQDAaQ2HCH6/GklLrjuk
22jgb1Nb68Cr0qSCtdWrhzAvJHJi4ismcbZqpZo7zGtq6kNp+VUm0qf+nJrcEStf
AGtug+h8l0xTrS/icgfOtMQ7OabOSh4RniH6OY5BO8K0lvuMZYRa26uQFDLZ4GyI
Skj1EpqgM4eMwQ73878mGYNNZwKBgQD0mYXdT9mvntdlnpAoToqrHt8mbvTo36FG
s773FfnfcRcaVfX3+l5YqLh8iTxfYApTRdjFictrQvjlK6ewVRU/IjG76LDucrfv
d3/dpvW7xcwBNuE8ifrAsufasUT4tC8Ah7uN6TfO9OSJ5l+L32Odk+gG38G4xX5O
Dj3pKbwZZwKBgHN2l0eRMX48p/9ibyhfAnCsXbmrn9N8dHx74d0tIx0nIf10+6/2
TSFyfzujUFK4gfv2Q8MoZufD0qp9Iym/dri7L6iUopkUNMgO5eCFWbywvAjPMXwh
CQK/xz4ePplggVOfF+3uJOYxONLGelrPOTjYETJRueYddH4XJ34VkVXBAoGBAJNk
v+nw6DiP+zRdLHldeupLHCVIz4RU3haA0h6Ku5wNxeI00pev45KBeUpyWFMQyKgN
eubudgoYvWs7tzzmyHrW3Cljutq1fmlrFT44EfQo6RoCPBADBXuBU33RPMKxsXEc
WcTWOK8Zm24NyJ2864ZVToh15YK2X7ohkuUiJRsZAoGBAJi+oGRP1lpK64hSqBzK
XJTk3G8ZK5tfJBzeNJJZe+kn3XJN8i/06GnabhUbGEljguNazUWY/AIMNL7dOFoO
s1JaOblG6ESUhosyO6bPzmPKkqnZC+H8rz9y6Lh0R48k8F8rIHSvtbTn/2yjxpTs
RMKoC6PFEjuvbtKHypP80Pt2
-----END PRIVATE KEY-----
"""


def test_exchange_day_guard_matches_official_overrides_and_calendar_map() -> None:
    extra_ns, extra_ds, no_ds = official_moex_holiday_overrides_2026_2027()
    assert frozenset(d for d in extra_ns if d.weekday() < 5) == OFFICIAL_NON_TRADING_MAIN_WEEKDAYS
    assert (
        frozenset({date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 7)})
        == OFFICIAL_NON_TRADING_MAIN_WEEKDAYS
    )

    expected_true = [
        date(2026, 12, 28),
        date(2026, 12, 29),
        date(2026, 12, 30),
        date(2027, 1, 4),
        date(2027, 1, 5),
        date(2027, 1, 6),
        date(2027, 1, 8),
    ]
    expected_false = [
        date(2026, 12, 26),
        date(2026, 12, 27),
        date(2026, 12, 31),
        date(2027, 1, 1),
        date(2027, 1, 2),
        date(2027, 1, 7),
        date(2027, 1, 9),
    ]
    for d in expected_true:
        assert is_exchange_trading_day(d) is True, d
        assert is_moex_main_trading_day(d) is True, d
    for d in expected_false:
        assert is_exchange_trading_day(d) is False, d
        assert is_moex_main_trading_day(d) is False, d

    smap = build_session_settlement_map(
        main_session_dates=[],
        weekend_sessions={},
        non_settle_dates=set(),
        horizon_after=date(2026, 12, 26),
        horizon_days=30,
        extra_non_settle=extra_ns,
        extra_holiday_ds=extra_ds,
        no_ds_dates=no_ds,
    )
    start, end = date(2026, 12, 26), date(2027, 1, 16)
    map_main = sorted({s.cal_date for s in smap if s.is_main_session and start <= s.cal_date < end})
    pred_main = sorted(d for d in map_main if is_exchange_trading_day(d))
    assert map_main == pred_main


def test_exchange_day_guard_cli_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    assert guard_main(["--date", "2026-12-28"]) == 0
    assert json.loads(capsys.readouterr().out)["is_exchange_trading_day"] is True
    assert guard_main(["--date", "2026-12-31", "--quiet"]) == 1
    assert capsys.readouterr().out == ""
    assert guard_main(["--date", "bad-date"]) == 2
    assert "Некорректная дата" in capsys.readouterr().err


def test_rsa_parse_and_ps256_jwt_for_pkcs1_and_pkcs8() -> None:
    n1, e1, d1 = vps_power.parse_rsa_private_numbers(TEST_PKCS1_PEM)
    n8, e8, d8 = vps_power.parse_rsa_private_numbers(TEST_PKCS8_PEM)
    assert (n1, e1, d1) == (n8, e8, d8)

    sa = {"id": "key123456", "service_account_id": "sa123456789", "private_key": TEST_PKCS8_PEM}
    now = 1_700_000_000
    jwt = vps_power.create_sa_jwt(sa, now_ts=now, salt=b"s" * 32)
    parts = jwt.split(".")
    assert len(parts) == 3

    def pad(s: str) -> str:
        return s + "=" * (-len(s) % 4)

    header = json.loads(base64.urlsafe_b64decode(pad(parts[0])))
    payload = json.loads(base64.urlsafe_b64decode(pad(parts[1])))
    sig = base64.urlsafe_b64decode(pad(parts[2]))

    assert header == {"alg": "PS256", "kid": "key123456", "typ": "JWT"}
    assert (
        payload["iss"] == "sa123456789"
        and payload["iat"] == now
        and payload["exp"] - payload["iat"] == 1800
    )
    msg = f"{parts[0]}.{parts[1]}".encode("ascii")
    assert vps_power.verify_ps256_sha256(msg, sig, n1, e1)
    assert not vps_power.verify_ps256_sha256(msg + b"x", sig, n1, e1)
    assert not vps_power.verify_ps256_sha256(msg, bytes([sig[0] ^ 1]) + sig[1:], n1, e1)
    with pytest.raises(vps_power.PowerScheduleError):
        vps_power.sign_ps256_sha256(b"m", n1, d1, salt=b"short")


def test_extract_public_ip_and_mask_sensitive() -> None:
    camel = {
        "networkInterfaces": [{"primaryV4Address": {"oneToOneNat": {"address": "153.51.182.81"}}}]
    }
    snake = {
        "network_interfaces": [{"primary_v4_address": {"one_to_one_nat": {"address": "10.0.0.1"}}}]
    }
    none_nat = {"networkInterfaces": [{"primaryV4Address": {"address": "10.0.0.2"}}]}
    assert vps_power.extract_public_ip(camel) == "153.51.182.81"
    assert vps_power.extract_public_ip(snake) == "10.0.0.1"
    assert vps_power.extract_public_ip(none_nat) is None
    masked = vps_power.mask_sensitive(
        "token t1.abcdef123456 Bearer t1.secretvalue123", ["custom-secret-999"]
    )
    assert "abcdef123456" not in masked and "secretvalue123" not in masked
    assert "t1.***" in masked
    assert (
        vps_power.mask_sensitive("xx custom-secret-999 yy", ["custom-secret-999"])
        == "xx ***SECRET*** yy"
    )


def test_power_guards_skip_before_key_and_respect_active_from(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(vps_power, "SA_KEY_PATH", tmp_path / "missing_sa.json")
    cfg_file = tmp_path / "vm_config.json"
    cfg_file.write_text(
        json.dumps({"instance_id": "inst123", "active_from_date": "2026-12-29"}), encoding="utf-8"
    )
    monkeypatch.setattr(vps_power, "VM_CONFIG_PATH", cfg_file)

    r_non_td, rc1 = vps_power.run_power_action("start", today_override=date(2026, 12, 31))
    assert rc1 == 0 and r_non_td["status"] == "SKIPPED_NOT_TRADING_DAY"

    r_early, rc2 = vps_power.run_power_action("stop", today_override=date(2026, 12, 28))
    assert rc2 == 0 and r_early["status"] == "SKIPPED_BEFORE_ACTIVE_DATE"

    r_missing_key, rc3 = vps_power.run_power_action(
        "start", today_override=date(2026, 12, 29), dry_run=True
    )
    assert rc3 == 2 and r_missing_key["status"] == "API_OR_AUTH_FAILED"
    assert "missing_sa.json" in str(r_missing_key.get("error"))

    r_force_no_key, rc4 = vps_power.run_power_action(
        "stop", today_override=date(2026, 12, 28), force=True, dry_run=True
    )
    assert rc4 == 2 and r_force_no_key["force"] is True


def test_kimi_runner_skips_non_trading_day_without_calling_kimi(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(kimi_runner, "JOB_DIR", tmp_path)

    def not_trading_day(_d: date) -> bool:
        return False

    monkeypatch.setattr(kimi_runner, "is_moex_main_trading_day", not_trading_day)

    def forbidden_find() -> Path | None:
        raise AssertionError("find_kimi_exe must not be called on skipped day")

    monkeypatch.setattr(kimi_runner, "find_kimi_exe", forbidden_find)
    rc = kimi_runner.main(["--kind", "evening"])
    assert rc == 0
    st = json.loads((tmp_path / "last_evening_status.json").read_text(encoding="utf-8"))
    assert st["status"] == "SKIPPED_NOT_TRADING_DAY"


def test_ssh_prefix_uses_os_login_user_prolex8y_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOEX_VPS_SSH_USER", raising=False)
    args_kimi = kimi_runner.ssh_command_prefix("153.51.182.81")
    assert args_kimi[-1] == "prolex8y@153.51.182.81"
    assert "IdentitiesOnly=yes" in args_kimi
    args_power = vps_power._ssh_command_prefix("153.51.182.81")
    assert args_power[-1] == "prolex8y@153.51.182.81"
    assert "IdentitiesOnly=yes" in args_power
    monkeypatch.setenv("MOEX_VPS_SSH_USER", "custom_user")
    assert kimi_runner.ssh_command_prefix("153.51.182.81")[-1] == "custom_user@153.51.182.81"
    assert vps_power._ssh_command_prefix("153.51.182.81")[-1] == "custom_user@153.51.182.81"
    assert "ProxyCommand=none" in kimi_runner.ssh_command_prefix("153.51.182.81")
    assert "-F" not in kimi_runner.ssh_command_prefix("153.51.182.81")
    assert "ProxyCommand=none" not in kimi_runner.ssh_command_prefix("153.51.182.81", direct=False)
    assert "ProxyCommand=none" in vps_power._ssh_command_prefix("153.51.182.81")
    assert "ProxyCommand=none" not in vps_power._ssh_command_prefix("153.51.182.81", direct=False)


def test_notify_telegram_vps_fallback_preserves_first_cyrillic_char_and_keeps_token_off_wire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64
    import subprocess
    import urllib.error

    def fail_local_urlopen(*_a: object, **_kw: object) -> object:
        raise urllib.error.URLError("timed out")

    monkeypatch.setattr(kimi_runner.urllib.request, "urlopen", fail_local_urlopen)
    token_value = "123456789:SECRET_BOT_TOKEN_XYZ"
    dotenv = {
        "TELEGRAM_BOT_TOKEN": token_value,
        "TELEGRAM_L2_ALLOWED_CHAT_IDS": "745071787",
    }
    text = "Проверка первой буквы — кириллица уходит целиком."
    logger = kimi_runner.logging.getLogger("test_notify_tg_fallback")

    captured: list[dict[str, object]] = []
    rc_to_return = [0]

    def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[bytes]:
        raw_in = kw.get("input")
        assert isinstance(raw_in, bytes)
        raw_in.decode("ascii")
        joined = " ".join(cmd)
        assert token_value not in joined
        captured.append({"input": raw_in, "cmd_tail": cmd[-1]})
        return subprocess.CompletedProcess(cmd, rc_to_return[0], b"", b"")

    monkeypatch.setattr(kimi_runner.subprocess, "run", fake_run)

    ok = kimi_runner.notify_telegram(text, dotenv, "153.51.182.81", logger)
    assert ok is True
    assert len(captured) == 1
    raw_in = captured[0]["input"]
    assert isinstance(raw_in, bytes)
    payload = json.loads(base64.b64decode(raw_in).decode("utf-8"))
    assert payload["text"] == text
    assert payload["text"][0] == "П"
    assert payload["token"] == token_value
    cmd_tail = str(captured[0]["cmd_tail"])
    assert token_value not in cmd_tail
    assert "sep+" not in cmd_tail

    rc_to_return[0] = 3
    ok2 = kimi_runner.notify_telegram(text, dotenv, "153.51.182.81", logger)
    assert ok2 is False


def test_shell_single_quote_helper() -> None:
    expected = "'" + "a" + "'" + "\\" + "'" + "'" + "b" + "'"
    assert kimi_runner._shquote_sq("a'b") == expected


def test_power_dry_run_checks_auth_without_force_on_any_calendar_date(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg_file = tmp_path / "vm_config.json"
    cfg_file.write_text(
        json.dumps({"instance_id": "inst123", "active_from_date": "2026-12-29"}), encoding="utf-8"
    )
    monkeypatch.setattr(vps_power, "VM_CONFIG_PATH", cfg_file)

    calls: list[str] = []

    def fake_load() -> tuple[dict[str, object], dict[str, object]]:
        calls.append("load_key")
        return (
            {"id": "k", "service_account_id": "sa", "private_key": "x"},
            {"instance_id": "inst123"},
        )

    def fake_exchange(_sa: dict[str, object]) -> str:
        calls.append("iam")
        return "iam-token"

    def fake_get(_iam: str, _iid: str) -> dict[str, object]:
        calls.append("get")
        return {"status": "STOPPED", "networkInterfaces": []}

    def forbidden_action(*_args: object, **_kw: object) -> None:
        raise AssertionError("dry-run must never start/stop VM")

    def forbidden_pre_stop(*_args: object, **_kw: object) -> dict[str, object]:
        raise AssertionError("dry-run must never stop containers or pull backups")

    monkeypatch.setattr(vps_power, "load_config_and_key", fake_load)
    monkeypatch.setattr(vps_power, "exchange_iam_token", fake_exchange)
    monkeypatch.setattr(vps_power, "yc_get_instance", fake_get)
    monkeypatch.setattr(vps_power, "yc_instance_action", forbidden_action)
    monkeypatch.setattr(vps_power, "pre_stop_graceful_paper_and_pull", forbidden_pre_stop)

    r_real, rc_real = vps_power.run_power_action("start", today_override=date(2026, 12, 31))
    assert rc_real == 0 and r_real["status"] == "SKIPPED_NOT_TRADING_DAY"
    assert calls == []

    for d in (date(2026, 12, 31), date(2026, 12, 28)):
        r_dry, rc_dry = vps_power.run_power_action("start", dry_run=True, today_override=d)
        assert rc_dry == 0 and r_dry["status"] == "DRY_RUN_AUTH_OK"
        assert r_dry["vm_status_before"] == "STOPPED"

    assert calls == ["load_key", "iam", "get", "load_key", "iam", "get"]


def test_git_bash_path_converts_windows_drive() -> None:
    got = kimi_runner._git_bash_path(Path("C:/Users/ExampleUser/Desktop/MOEX_VPS_IP.txt"))
    assert got == "/c/Users/ExampleUser/Desktop/MOEX_VPS_IP.txt"


def test_kimi_runner_passes_prompt_text_to_p_flag_not_file_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(kimi_runner, "JOB_DIR", tmp_path)
    monkeypatch.setattr(kimi_runner, "is_moex_main_trading_day", lambda _d: True)
    fake_kimi = Path("C:/fake/kimi.exe")
    monkeypatch.setattr(kimi_runner, "find_kimi_exe", lambda: fake_kimi)
    monkeypatch.setattr(kimi_runner, "check_vps_ready", lambda *_a, **_kw: (True, "ready"))
    monkeypatch.setattr(kimi_runner, "notify_telegram", lambda *_a, **_kw: True)

    captured: list[list[str]] = []

    class FakeProc:
        def __init__(self, args: list[str], **kwargs: object) -> None:
            captured.append(list(args))
            out = kwargs.get("stdout")
            if out is not None and hasattr(out, "write"):
                out.write(b"TEST_OK_LINE\n")  # type: ignore[union-attr]
            self.pid = 424242
            self.returncode = 0

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode

    monkeypatch.setattr("subprocess.Popen", FakeProc)

    rc = kimi_runner.main(["--kind", "morning"])
    assert rc == 0
    assert len(captured) == 1
    argv = captured[0]
    assert len(argv) == 3
    assert argv[0] == str(fake_kimi)
    assert argv[1] == "-p"
    assert "--file" not in argv
    assert len(argv[2]) < 30000
    assert "{{TODAY_MSK}}" not in argv[2]
    assert "{{TIME_BUDGET_MINUTES}}" not in argv[2]
    assert "{{REPO_ROOT}}" not in argv[2]
    assert "{{VPS_IP_FILE_BASH}}" not in argv[2]
    raw_tpl = (kimi_runner.ROOT / "config" / "kimi_jobs" / "morning_prompt_ru.md").read_text(
        encoding="utf-8"
    )
    assert "/c/Users/Prolex/" not in raw_tpl
    expected_ip_bash = kimi_runner._git_bash_path(Path.home() / "Desktop" / "MOEX_VPS_IP.txt")
    assert f'VPS_IP_FILE="{expected_ip_bash}"' in argv[2]
    assert str(kimi_runner.ROOT) in argv[2]
    assert "KIMI_ANALYST" in argv[2]

    st = json.loads((tmp_path / "last_morning_status.json").read_text(encoding="utf-8"))
    assert st["status"] == "OK"
    assert st["exit_code"] == 0
    assert st["telegram_notified"] is True
