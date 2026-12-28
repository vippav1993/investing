from __future__ import annotations

import subprocess
from datetime import date, timedelta
from pathlib import Path

import pytest
from scripts.ops import exchange_day_guard
from scripts.ops import run_server_kimi_job as skj

from moex_agent.data.corporate_calendar import is_moex_main_trading_day


def test_non_trading_days_match_canonical_calendar_and_official_list() -> None:
    assert frozenset(skj.NON_TRADING_MAIN_WEEKDAYS) == frozenset(
        d.isoformat() for d in exchange_day_guard.OFFICIAL_NON_TRADING_MAIN_WEEKDAYS
    )
    d = date(2026, 11, 1)
    end = date(2027, 6, 30)
    while d <= end:
        iso = d.isoformat()
        assert skj.is_moex_main_day_iso(iso) == is_moex_main_trading_day(d), iso
        assert skj.is_moex_main_day_iso(iso) == exchange_day_guard.is_exchange_trading_day(d), iso
        d += timedelta(days=1)


def _setup_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    log_root = tmp_path / "logs"
    (repo / "config" / "kimi_jobs").mkdir(parents=True)
    (repo / ".env").write_text(
        "TELEGRAM_BOT_TOKEN=12345:SECRET_TG_TOKEN_VALUE\n"
        "TELEGRAM_L2_ALLOWED_CHAT_IDS=745071787\n"
        "API_TOKEN=SECRET_API_TOKEN_123456\n",
        encoding="utf-8",
    )
    for kind in ("morning", "evening"):
        (repo / "config" / "kimi_jobs" / f"server_{kind}_prompt_ru.md").write_text(
            "Дата {{TODAY_MSK}} старт {{RUN_STARTED_MSK}} бюджет {{TIME_BUDGET_MINUTES}} корень {{REPO_ROOT}} KIMI_ANALYST",
            encoding="utf-8",
        )
    return repo, log_root


def test_holiday_skips_silently_without_kimi_or_telegram(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, log_root = _setup_repo(tmp_path)
    monkeypatch.setattr(
        skj, "check_local_ready", lambda *_a: pytest.fail("API must not be called on holiday")
    )
    monkeypatch.setattr(
        skj, "find_kimi_bin", lambda: pytest.fail("kimi must not be looked up on holiday")
    )
    monkeypatch.setattr(
        skj, "notify_telegram_server", lambda *_a: pytest.fail("TG must not be sent on holiday")
    )

    rc = skj.main(
        [
            "--kind",
            "morning",
            "--repo-root",
            str(repo),
            "--log-root",
            str(log_root),
            "--date-override",
            "2026-12-31",
        ]
    )
    assert rc == 0
    import json

    st = json.loads((log_root / "last_morning_status.json").read_text(encoding="utf-8"))
    assert st["status"] == "SKIPPED_NOT_TRADING_DAY" and st["exit_code"] == 0


def test_dry_run_checks_local_api_and_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, log_root = _setup_repo(tmp_path)
    monkeypatch.setattr(skj, "find_kimi_bin", lambda: "/fake/bin/kimi")
    monkeypatch.setattr(skj, "check_local_ready", lambda *_a: (True, '{"status":"ready"}'))
    rc = skj.main(
        [
            "--kind",
            "evening",
            "--repo-root",
            str(repo),
            "--log-root",
            str(log_root),
            "--dry-run",
            "--date-override",
            "2026-12-29",
        ]
    )
    assert rc == 0
    import json

    st = json.loads((log_root / "last_evening_status.json").read_text(encoding="utf-8"))
    assert st["status"] == "DRY_RUN_OK" and st["runner"] == "vps-local"


def test_real_run_masks_secrets_and_kills_process_group_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, log_root = _setup_repo(tmp_path)
    monkeypatch.setattr(skj, "find_kimi_bin", lambda: "/fake/bin/kimi")
    monkeypatch.setattr(skj, "check_local_ready", lambda *_a: (True, "ready"))

    sent_tg: list[str] = []
    monkeypatch.setattr(
        skj, "notify_telegram_server", lambda txt, _env, _log: sent_tg.append(txt) or True
    )

    captured_cmd: list[list[str]] = []

    class FakeProc:
        def __init__(self, cmd: list[str], **kw: object) -> None:
            captured_cmd.append(cmd)
            out = kw.get("stdout")
            if out is not None and hasattr(out, "write"):
                out.write("• Итог: секрет 12345:SECRET_TG_TOKEN_VALUE не должен утечь\n".encode())  # type: ignore[union-attr]
            self.pid = 777777
            self.returncode = 0

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode

    monkeypatch.setattr(skj.subprocess, "Popen", FakeProc)
    rc = skj.main(
        [
            "--kind",
            "morning",
            "--repo-root",
            str(repo),
            "--log-root",
            str(log_root),
            "--date-override",
            "2026-12-29",
        ]
    )
    assert rc == 0
    assert len(captured_cmd) == 1
    assert captured_cmd[0][1:] == ["-p", "--file", captured_cmd[0][3]]
    assert sent_tg and "SECRET_TG_TOKEN_VALUE" not in sent_tg[0]
    assert "Итог:" in sent_tg[0]

    # Timeout branch kills process group with SIGKILL
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(skj.os, "killpg", lambda pid, sig: killed.append((pid, sig)), raising=False)

    class TimeoutProc:
        def __init__(self, *_a: object, **_kw: object) -> None:
            self.pid = 888888
            self._calls = 0

        def wait(self, timeout: float | None = None) -> int:
            self._calls += 1
            if self._calls == 1:
                raise subprocess.TimeoutExpired(cmd="kimi", timeout=timeout or 0)
            return -9

    monkeypatch.setattr(skj.subprocess, "Popen", TimeoutProc)
    rc2 = skj.main(
        [
            "--kind",
            "evening",
            "--repo-root",
            str(repo),
            "--log-root",
            str(log_root),
            "--date-override",
            "2026-12-29",
            "--timeout-seconds",
            "5",
        ]
    )
    assert rc2 == 5
    assert killed and killed[0][0] == 888888


def test_mask_secrets_replaces_sensitive_values() -> None:
    env = {
        "TELEGRAM_BOT_TOKEN": "tg_secret_12345678",
        "POSTGRES_PASSWORD": "pg_password_secret",
        "TINVEST_SANDBOX_TOKEN": "t.sandbox-secret-value",
    }
    txt = "ошибка tg_secret_12345678 и pg_password_secret и t.sandbox-secret-value"
    masked = skj.mask_secrets(txt, env)
    assert all(v not in masked for v in env.values())
    assert "***SECRET***" in masked


def test_find_kimi_bin_respects_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = tmp_path / "kimi"
    fake.write_bytes(b"#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setenv("MOEX_SERVER_KIMI_BIN", str(fake))
    assert skj.find_kimi_bin() == str(fake)
