from __future__ import annotations

import hashlib
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from scripts.ops import upload_backups_to_s3 as s3b


class FakeNotFoundError(Exception):
    def __init__(self) -> None:
        super().__init__("404")
        self.response = {"Error": {"Code": "404"}}


class FakeBody:
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)
        self.closed_called = False

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def close(self) -> None:
        self.closed_called = True


class FakeS3Client:
    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, dict[str, str], datetime]] = {}
        self.head_bucket_calls = 0
        self.upload_calls = 0
        self.deleted_keys: list[str] = []

    def head_bucket(self, **kw: Any) -> dict[str, object]:
        self.head_bucket_calls += 1
        return {}

    def head_object(self, **kw: Any) -> dict[str, object]:
        key = kw["Key"]
        if key not in self.objects:
            raise FakeNotFoundError()
        data, meta, _lm = self.objects[key]
        # Yandex Object Storage returns metadata keys capitalized (e.g. "Sha256") on head_object.
        return {
            "ContentLength": len(data),
            "Metadata": {k.capitalize(): v for k, v in meta.items()},
        }

    def get_object(self, **kw: Any) -> dict[str, object]:
        data, _meta, _lm = self.objects[kw["Key"]]
        return {"Body": FakeBody(data)}

    def upload_fileobj(self, fileobj: Any, bucket: str, key: str, **kw: Any) -> None:
        data = fileobj.read()
        self.upload_calls += 1
        extra_args = kw.get("ExtraArgs") or {}
        self.objects[key] = (data, dict(extra_args.get("Metadata") or {}), datetime.now(UTC))

    def delete_object(self, **kw: Any) -> None:
        self.objects.pop(kw["Key"], None)

    def list_objects_v2(self, **params: Any) -> dict[str, object]:
        prefix = params.get("Prefix", "")
        contents = [
            {"Key": k, "LastModified": lm}
            for k, (_d, _m, lm) in sorted(self.objects.items())
            if k.startswith(prefix)
        ]
        return {"Contents": contents, "IsTruncated": False}

    def delete_objects(self, **kw: Any) -> dict[str, object]:
        for item in kw["Delete"]["Objects"]:
            k = item["Key"]
            self.objects.pop(k, None)
            self.deleted_keys.append(k)
        return {}


def _write_env(path: Path, extra: str = "") -> Path:
    path.write_text(
        "AWS_ACCESS_KEY_ID=TESTKEYID123\n"
        "AWS_SECRET_ACCESS_KEY=TESTSECRET456\n"
        "S3_BUCKET=moex-test-backups\n" + extra,
        encoding="utf-8",
    )
    return path


def test_config_validation_missing_and_prefix(tmp_path: Path) -> None:
    cfg_file = tmp_path / "s3.env"
    cfg_file.write_text("AWS_ACCESS_KEY_ID=x\n", encoding="utf-8")
    with pytest.raises(s3b.S3BackupConfigError):
        s3b.load_s3_config(cfg_file)

    _write_env(cfg_file, "S3_PREFIX=custom/prefix\nKEEP_S3_DAYS=20\n")
    cfg = s3b.load_s3_config(cfg_file)
    assert cfg["prefix"] == "custom/prefix/"
    assert cfg["keep_days"] == 20 and cfg["bucket"] == "moex-test-backups"


def test_upload_readback_verifies_and_is_idempotent(tmp_path: Path) -> None:
    dump_dir = tmp_path / "logical"
    dump_dir.mkdir()
    d1 = dump_dir / "moex_20261227T163501Z_aaaa.dump"
    d1.write_bytes(b"postgres custom format dump v1" * 1000)
    d2 = dump_dir / "moex_20261228T163501Z_bbbb.dump"
    d2.write_bytes("данные дампа за 28.12".encode() * 500)

    fake = FakeS3Client()
    r1 = s3b.upload_one_dump(fake, "b", "pfx/", d1)
    assert r1["status"] == "uploaded_verified"
    assert fake.upload_calls == 1

    r1_again = s3b.upload_one_dump(fake, "b", "pfx/", d1)
    assert r1_again["status"] == "already_present_verified"
    assert fake.upload_calls == 1

    r2 = s3b.upload_one_dump(fake, "b", "pfx/", d2)
    assert r2["status"] == "uploaded_verified"
    assert r2["size_bytes"] == d2.stat().st_size
    key = f"pfx/{d2.name}"
    assert hashlib.sha256(fake.objects[key][0]).hexdigest() == s3b.sha256_of_file(d2)


def test_bad_readback_object_is_removed_and_raises(tmp_path: Path) -> None:
    dump = tmp_path / "moex_20261228T163501Z_cccc.dump"
    dump.write_bytes(b"expected-content" * 50)
    sha = s3b.sha256_of_file(dump)
    fake = FakeS3Client()
    key = "pfx/" + dump.name
    fake.objects[key] = (b"corrupted-other-bytes" * 50, {"sha256": "different"}, datetime.now(UTC))

    with pytest.raises(RuntimeError, match="mismatch"):
        s3b.verify_remote_object(fake, "b", key, dump.stat().st_size, sha)


def test_mismatched_existing_object_is_reuploaded_and_healed(tmp_path: Path) -> None:
    dump = tmp_path / "moex_20261228T163501Z_cccc.dump"
    dump.write_bytes(b"expected-content" * 50)
    fake = FakeS3Client()
    key = "pfx/" + dump.name
    fake.objects[key] = (b"stale-bytes", {"sha256": "stale"}, datetime.now(UTC))

    res = s3b.upload_one_dump(fake, "b", "pfx/", dump)
    assert res["status"] == "uploaded_verified"
    assert fake.upload_calls == 1
    assert fake.objects[key][0] == dump.read_bytes()

    res_again = s3b.upload_one_dump(fake, "b", "pfx/", dump)
    assert res_again["status"] == "already_present_verified"
    assert fake.upload_calls == 1


def test_rotation_deletes_only_own_old_dumps_and_keeps_other_keys() -> None:
    fake = FakeS3Client()
    now = datetime(2026, 12, 28, 16, 40, tzinfo=UTC)
    old_ts = now - timedelta(days=20)
    recent_ts = now - timedelta(days=5)
    fake.objects["pfx/moex_20261208_old.dump"] = (b"a", {}, old_ts)
    fake.objects["pfx/moex_20261223_recent.dump"] = (b"b", {}, recent_ts)
    fake.objects["pfx/user_important_dump.dump"] = (b"c", {}, old_ts)
    fake.objects["pfx/not_a_dump.txt"] = (b"d", {}, old_ts)

    deleted = s3b.rotate_s3_objects(fake, "b", "pfx/", 14, now)
    assert deleted == ["pfx/moex_20261208_old.dump"]
    assert fake.deleted_keys == ["pfx/moex_20261208_old.dump"]
    assert "pfx/moex_20261223_recent.dump" in fake.objects
    assert "pfx/user_important_dump.dump" in fake.objects


def test_dry_run_calls_only_head_bucket_and_real_run_syncs_without_leaking_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_file = _write_env(tmp_path / "s3.env")
    dump_dir = tmp_path / "logical"
    dump_dir.mkdir()
    (dump_dir / "moex_20261228T163501Z_dddd.dump").write_bytes(b"payload-bytes" * 100)

    fake = FakeS3Client()
    monkeypatch.setattr(s3b, "build_s3_client", lambda _cfg: fake)

    rc_dry = s3b.main(["--config", str(cfg_file), "--local-dir", str(dump_dir), "--dry-run"])
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["ok"] is True and dry_out["mode"] == "dry_run_head_bucket_ok"
    assert fake.head_bucket_calls == 1 and fake.upload_calls == 0

    rc_real = s3b.main(["--config", str(cfg_file), "--local-dir", str(dump_dir), "--latest", "1"])
    assert rc_real == 0
    out_real = capsys.readouterr().out
    assert "TESTSECRET456" not in out_real
    real = json.loads(out_real)
    assert (
        real["ok"] is True
        and real["uploaded"] == 1
        and real["all_verified_readback_sha256"] is True
    )


def test_failure_returns_rc1_and_sends_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_file = _write_env(tmp_path / "s3.env")
    dump_dir = tmp_path / "logical"
    dump_dir.mkdir()
    (dump_dir / "moex_20261228T163501Z_eeee.dump").write_bytes(b"payload" * 50)

    class BrokenS3(FakeS3Client):
        def upload_fileobj(self, *_a: Any, **_kw: Any) -> None:
            raise RuntimeError("S3 transport down")

    monkeypatch.setattr(s3b, "build_s3_client", lambda _cfg: BrokenS3())
    alerts: list[str] = []

    def _fake_alert(_d: Path, msg: str) -> bool:
        alerts.append(msg)
        return True

    monkeypatch.setattr(s3b, "notify_telegram_error", _fake_alert)

    rc = s3b.main(["--config", str(cfg_file), "--local-dir", str(dump_dir), "--latest", "1"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["error_type"] == "RuntimeError"
    assert len(alerts) == 1 and "Object Storage" in alerts[0]
