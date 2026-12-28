from __future__ import annotations

import os
from pathlib import Path

import pytest
from scripts.verify_backup_restore import BackupVerifyError, _find_binary


def _write_fake_exe(path: Path, content: bytes) -> Path:
    path.write_bytes(content)
    if os.name != "nt":
        path.chmod(0o755)
    return path


def test_find_binary_prefers_explicit_pg_bin_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d1 = tmp_path / "explicit"
    d2 = tmp_path / "path_dir"
    d1.mkdir()
    d2.mkdir()
    real1 = _write_fake_exe(d1 / "pg_dump", b"MZ-real-dump")
    _write_fake_exe(d2 / "pg_dump", b"MZ-other-dump")
    monkeypatch.setenv("PATH", str(d2))
    monkeypatch.setattr("shutil.which", lambda _n: str(d2 / "pg_dump"))
    assert _find_binary("pg_dump", d1) == real1.resolve()


def test_find_binary_skips_pg_wrapper_shim_for_real_binary_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shim_dir = tmp_path / "usr_bin"
    real_dir = tmp_path / "pg16_bin"
    shim_dir.mkdir()
    real_dir.mkdir()
    shim = _write_fake_exe(shim_dir / "pg_dump", b"#!/usr/bin/perl\n# pg_wrapper\n")
    real = _write_fake_exe(real_dir / "pg_dump", b"\x7fELF-real-pg-dump")
    monkeypatch.setattr("shutil.which", lambda _n: str(shim))
    monkeypatch.setattr("os.get_exec_path", lambda: [str(shim_dir), str(real_dir)])
    assert _find_binary("pg_dump", None) == real.resolve()


def test_find_binary_raises_clear_error_when_only_shim_missing_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shim_dir = tmp_path / "shim_only"
    shim_dir.mkdir()
    shim = _write_fake_exe(shim_dir / "pg_restore", b"#!/usr/bin/perl\n")
    monkeypatch.setattr("shutil.which", lambda _n: str(shim))
    monkeypatch.setattr("os.get_exec_path", lambda: [str(shim_dir)])
    assert _find_binary("pg_restore", None) == shim.resolve()
    monkeypatch.setattr("shutil.which", lambda _n: None)
    monkeypatch.setattr("os.get_exec_path", lambda: [])
    with pytest.raises(BackupVerifyError):
        _find_binary("pg_restore", tmp_path / "nonexistent")
