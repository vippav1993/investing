from __future__ import annotations

from pathlib import Path

import pytest
from scripts.init_env import build_env_lines, main


def test_reuse_db_passwords_uses_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTGRES_PASSWORD", "pg-service-pass-123")
    monkeypatch.setenv("APP_DB_PASSWORD", "app-service-pass-456")
    monkeypatch.setenv("POSTGRES_USER", "custom_owner")
    lines = build_env_lines(reuse_db_passwords=True)
    text = "\n".join(lines)
    assert "POSTGRES_PASSWORD=pg-service-pass-123" in text
    assert "APP_DB_PASSWORD=app-service-pass-456" in text
    assert "POSTGRES_USER=custom_owner" in text
    assert "API_TOKEN=" in text


def test_reuse_db_passwords_requires_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    monkeypatch.setenv("APP_DB_PASSWORD", "app-pass")
    with pytest.raises(SystemExit):
        build_env_lines(reuse_db_passwords=True)


def test_main_refuses_overwrite_without_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = tmp_path / ".env"
    p.write_text("KEEP=1\n", encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["init_env.py", "--path", str(p)])
    with pytest.raises(SystemExit):
        main()
    assert p.read_text(encoding="utf-8") == "KEEP=1\n"


def test_default_build_lines_random_passwords() -> None:
    a = build_env_lines()
    b = build_env_lines()
    assert a != b
    assert any(line.startswith("POSTGRES_PASSWORD=") for line in a)


def test_main_writes_lf_only_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / ".env"
    monkeypatch.setattr("sys.argv", ["init_env.py", "--path", str(p)])
    main()
    raw = p.read_bytes()
    assert b"\r" not in raw
    assert raw.endswith(b"\n")
