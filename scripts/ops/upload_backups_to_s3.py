#!/usr/bin/env python3
"""Upload verified logical PostgreSQL dumps to Yandex Object Storage (S3) with readback SHA-256 proof.

Runs on VPS with host python3 + preinstalled boto3 (pure stdlib + boto3 via importlib).
Credentials live outside git in /etc/moex/s3_backup.env (chmod 0600 root:root):
  AWS_ACCESS_KEY_ID=...
  AWS_SECRET_ACCESS_KEY=...
  S3_BUCKET=...
Optional keys: S3_PREFIX (default moex-pg-backups/daily/), S3_ENDPOINT_URL (https://storage.yandexcloud.net),
S3_REGION (ru-central1), KEEP_S3_DAYS (default 14), TELEGRAM_ALERT_ON_ERROR (default 1).

Invoked from cron right after pg_logical_backup_verify.sh succeeds (so only restore-verified dumps go to S3).
--dry-run performs only config validation and head_bucket (no upload, no deletion).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import sys
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path("/etc/moex/s3_backup.env")
DEFAULT_LOCAL_DIR = Path("/opt/backups/moex/logical")
DEFAULT_DOTENV_PATH = Path("/opt/investing/.env")
DEFAULT_ENDPOINT = "https://storage.yandexcloud.net"
DEFAULT_REGION = "ru-central1"
DEFAULT_PREFIX = "moex-pg-backups/daily/"
TELEGRAM_API = "https://api.telegram.org"


class S3BackupConfigError(ValueError):
    pass


def read_key_value_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        out[key.strip()] = value
    return out


def load_s3_config(config_path: Path) -> dict[str, Any]:
    raw = read_key_value_file(config_path)
    required = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "S3_BUCKET")
    missing = [k for k in required if not raw.get(k, "").strip()]
    if missing:
        raise S3BackupConfigError(
            f"Отсутствуют параметры в {config_path}: {', '.join(missing)} (проверьте ключи S3 и имя бакета)"
        )
    for k in required:
        val = raw[k]
        if val.startswith("<") or "ВСТАВЬ" in val or "CHANGE_ME" in val:
            raise S3BackupConfigError(
                f"Параметр {k} в {config_path} содержит незаполненный плейсхолдер"
            )

    prefix = raw.get("S3_PREFIX", DEFAULT_PREFIX).strip()
    if not prefix or prefix.startswith("/") or ".." in prefix:
        raise S3BackupConfigError(f"Некорректный S3_PREFIX: {prefix!r}")
    if not prefix.endswith("/"):
        prefix += "/"

    keep_days = int(raw.get("KEEP_S3_DAYS", "14").strip() or "14")
    if not (1 <= keep_days <= 365):
        raise S3BackupConfigError("KEEP_S3_DAYS должен быть в пределах 1..365")

    alert_raw = raw.get("TELEGRAM_ALERT_ON_ERROR", "1").strip()
    return {
        "aws_access_key_id": raw["AWS_ACCESS_KEY_ID"],
        "aws_secret_access_key": raw["AWS_SECRET_ACCESS_KEY"],
        "bucket": raw["S3_BUCKET"],
        "endpoint_url": raw.get("S3_ENDPOINT_URL", DEFAULT_ENDPOINT).strip() or DEFAULT_ENDPOINT,
        "region_name": raw.get("S3_REGION", DEFAULT_REGION).strip() or DEFAULT_REGION,
        "prefix": prefix,
        "keep_days": keep_days,
        "alert_on_error": alert_raw not in ("0", "false", "False", "no"),
    }


def build_s3_client(cfg: dict[str, Any]) -> Any:
    boto3_mod = importlib.import_module("boto3")
    config_mod = importlib.import_module("botocore.config")
    boto_config = config_mod.Config(
        signature_version="s3v4",
        s3={"addressing_style": "path"},
        retries={"max_attempts": 3, "mode": "standard"},
    )
    return boto3_mod.client(
        "s3",
        endpoint_url=cfg["endpoint_url"],
        region_name=cfg["region_name"],
        aws_access_key_id=cfg["aws_access_key_id"],
        aws_secret_access_key=cfg["aws_secret_access_key"],
        config=boto_config,
    )


def sha256_of_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _is_not_found_error(exc: Exception) -> bool:
    code = ""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        err = response.get("Error") or {}
        if isinstance(err, dict):
            code = str(err.get("Code") or "")
    return code in ("404", "NoSuchKey", "NotFound")


def verify_remote_object(
    client: Any, bucket: str, key: str, expected_size: int, expected_sha: str
) -> None:
    head = client.head_object(Bucket=bucket, Key=key)
    if int(head.get("ContentLength", -1)) != expected_size:
        raise RuntimeError(
            f"S3 ContentLength mismatch for {key}: remote={head.get('ContentLength')} expected={expected_size}"
        )
    meta = {str(k).lower(): str(v) for k, v in (head.get("Metadata") or {}).items()}
    if meta.get("sha256") != expected_sha:
        raise RuntimeError(f"S3 metadata sha256 mismatch for {key}")

    h = hashlib.sha256()
    obj = client.get_object(Bucket=bucket, Key=key)
    body = obj["Body"]
    try:
        while True:
            chunk = body.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    finally:
        close_fn = getattr(body, "close", None)
        if callable(close_fn):
            close_fn()
    actual_sha = h.hexdigest()
    if actual_sha != expected_sha:
        try:
            client.delete_object(Bucket=bucket, Key=key)
        except Exception as del_exc:
            sys.stderr.write(
                f"failed to remove mismatched s3 object {key}: {type(del_exc).__name__}\n"
            )
        raise RuntimeError(
            f"S3 readback sha256 mismatch for {key}: remote_sha={actual_sha} local_sha={expected_sha} (bad object removed)"
        )


def upload_one_dump(client: Any, bucket: str, prefix: str, local_path: Path) -> dict[str, Any]:
    size = local_path.stat().st_size
    if size <= 0:
        raise RuntimeError(f"Local dump is empty: {local_path}")
    sha_hex = sha256_of_file(local_path)
    key = f"{prefix}{local_path.name}"

    already = False
    try:
        verify_remote_object(client, bucket, key, size, sha_hex)
        already = True
    except Exception as exc:
        if not _is_not_found_error(exc):
            sys.stderr.write(
                f"existing S3 object {key} failed pre-check ({type(exc).__name__}); re-uploading from local dump\n"
            )
        already = False

    if already:
        return {
            "file": local_path.name,
            "key": key,
            "status": "already_present_verified",
            "size_bytes": size,
        }

    with local_path.open("rb") as fh:
        client.upload_fileobj(
            fh,
            bucket,
            key,
            ExtraArgs={
                "ContentType": "application/octet-stream",
                "Metadata": {"sha256": sha_hex, "verified_logical_dump": "true"},
            },
        )
    verify_remote_object(client, bucket, key, size, sha_hex)
    return {"file": local_path.name, "key": key, "status": "uploaded_verified", "size_bytes": size}


def rotate_s3_objects(
    client: Any, bucket: str, prefix: str, keep_days: int, now_utc: datetime
) -> list[str]:
    cutoff = now_utc - timedelta(days=keep_days)
    keys_to_delete: list[str] = []
    token: str | None = None
    while True:
        params: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": 1000}
        if token:
            params["ContinuationToken"] = token
        resp = client.list_objects_v2(**params)
        for item in resp.get("Contents", []) or []:
            key = str(item.get("Key") or "")
            if not (key.startswith(f"{prefix}moex_") and key.endswith(".dump")):
                continue
            lm = item.get("LastModified")
            if isinstance(lm, datetime):
                lm_utc = lm.astimezone(UTC) if lm.tzinfo is not None else lm.replace(tzinfo=UTC)
                if lm_utc < cutoff:
                    keys_to_delete.append(key)
        if not resp.get("IsTruncated"):
            break
        token = str(resp.get("NextContinuationToken") or "")
        if not token:
            break

    deleted: list[str] = []
    for i in range(0, len(keys_to_delete), 1000):
        batch = keys_to_delete[i : i + 1000]
        result = client.delete_objects(
            Bucket=bucket,
            Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True},
        )
        errs = result.get("Errors") or []
        if errs:
            raise RuntimeError(f"S3 delete_objects reported errors: {str(errs)[:200]}")
        deleted.extend(batch)
    return deleted


def notify_telegram_error(dotenv_path: Path, text: str) -> bool:
    env = read_key_value_file(dotenv_path)
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    raw_ids = (
        env.get("TELEGRAM_ALERT_CHAT_IDS", "").strip()
        or env.get("TELEGRAM_L2_ALLOWED_CHAT_IDS", "").strip()
    )
    import re

    ids = [int(x) for x in re.findall(r"-?\d+", raw_ids)]
    if not token or not ids:
        return False
    ok = False
    for cid in ids[:2]:
        payload = json.dumps(
            {"chat_id": cid, "text": text[:3800], "disable_web_page_preview": True},
            ensure_ascii=False,
        ).encode("utf-8")
        url = f"{TELEGRAM_API}/bot{token}/sendMessage"
        req = urllib.request.Request(  # noqa: S310 - fixed official https Telegram Bot API host
            url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 - https fixed host only
                body = json.loads(resp.read().decode("utf-8"))
                ok = ok or bool(body.get("ok"))
        except Exception as alert_exc:
            sys.stderr.write(f"telegram alert send attempt failed: {type(alert_exc).__name__}\n")
    return ok


def select_local_dumps(local_dir: Path, latest: int, specific: list[str]) -> list[Path]:
    if specific:
        out: list[Path] = []
        for name in specific:
            p = Path(name)
            if p.parent != Path() or not (p.name.startswith("moex_") and p.name.endswith(".dump")):
                raise S3BackupConfigError(f"Недопустимое имя файла дампа: {name!r}")
            out.append(local_dir / p.name)
        return out
    candidates = sorted(
        p for p in local_dir.glob("moex_*.dump") if p.is_file() and not p.name.endswith(".part")
    )
    return candidates[-max(1, latest) :] if latest > 0 else candidates


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Upload restore-verified MOEX logical dumps to Yandex Object Storage"
    )
    p.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    p.add_argument("--local-dir", type=Path, default=DEFAULT_LOCAL_DIR)
    p.add_argument("--dotenv", type=Path, default=DEFAULT_DOTENV_PATH)
    p.add_argument(
        "--latest",
        type=int,
        default=1,
        help="How many newest local moex_*.dump files to sync (0 = all)",
    )
    p.add_argument(
        "--file",
        action="append",
        default=[],
        help="Explicit dump filename inside --local-dir (repeatable)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Only validate config and head_bucket (no upload/delete)",
    )
    p.add_argument("--no-rotate", action="store_true", help="Skip S3 old-object rotation this run")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = load_s3_config(args.config)
        client = build_s3_client(cfg)
        if args.dry_run:
            client.head_bucket(Bucket=cfg["bucket"])
            out = {
                "ok": True,
                "mode": "dry_run_head_bucket_ok",
                "bucket": cfg["bucket"],
                "prefix": cfg["prefix"],
                "keep_days": cfg["keep_days"],
            }
            print(json.dumps(out, ensure_ascii=False))
            return 0

        dumps = select_local_dumps(args.local_dir, args.latest, args.file)
        results = [upload_one_dump(client, cfg["bucket"], cfg["prefix"], d) for d in dumps]
        now_utc = datetime.now(UTC)
        deleted = (
            []
            if args.no_rotate
            else rotate_s3_objects(client, cfg["bucket"], cfg["prefix"], cfg["keep_days"], now_utc)
        )
        summary = {
            "ok": True,
            "bucket": cfg["bucket"],
            "prefix": cfg["prefix"],
            "uploaded": sum(1 for r in results if r["status"] == "uploaded_verified"),
            "already_present_verified": sum(
                1 for r in results if r["status"] == "already_present_verified"
            ),
            "all_verified_readback_sha256": True,
            "deleted_old_s3_count": len(deleted),
            "keep_s3_days": cfg["keep_days"],
            "results": results,
            "finished_at_utc": now_utc.isoformat(),
        }
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except Exception as exc:
        err_out = {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc)[:300],
            "ts_utc": datetime.now(UTC).isoformat(),
        }
        print(json.dumps(err_out, ensure_ascii=False))
        if not args.dry_run:
            try:
                raw_cfg = read_key_value_file(args.config)
                if raw_cfg.get("TELEGRAM_ALERT_ON_ERROR", "1") not in ("0", "false"):
                    notify_telegram_error(
                        args.dotenv,
                        f"АЛЕРТ S3-БЭКАП MOEX: загрузка дампа в Object Storage не выполнена ({type(exc).__name__}). Проверьте /var/log/moex-s3-backup.log и ключи /etc/moex/s3_backup.env.",
                    )
            except Exception as notify_exc:
                sys.stderr.write(f"s3 error alert notify failed: {type(notify_exc).__name__}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
