"""Schedule Yandex Compute VM start/stop via Service Account JSON key (pure stdlib PS256 JWT).

No third-party packages required: PKCS#8 / PKCS#1 DER parsing and EMSA-PSS (SHA-256, sLen=32,
RSA-PSS signing) are implemented in pure Python and self-verified against public key on every JWT.

Secrets/config live OUTSIDE the git repository in ~/.moex_yc/:
  - sa_key.json   — Service Account authorized key JSON downloaded from Yandex Cloud console
                    (fields: id, service_account_id, private_key). Role: compute.editor on folder.
  - vm_config.json — {"instance_id": "...", "instance_name": "...", "active_from_date": "2026-12-29"}

Guarantees:
- Power actions run ONLY on MOEX main-session trading days and on/after active_from_date (unless --force).
- --dry-run exchanges JWT->IAM and performs read-only GET instance only; NEVER calls :start/:stop,
  never stops containers and never touches local files.
- In --action stop, pre-stop steps (graceful paper window stop, backup pull to PC) are non-fatal and
  strictly time-bounded: failures never prevent stopping the VM.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from moex_agent.data.corporate_calendar import is_moex_main_trading_day

ROOT = Path(__file__).resolve().parents[2]


def _ssh_command_prefix(vps_ip: str, *, direct: bool = True) -> list[str]:
    import shutil as _shutil

    ssh_win = Path(r"C:\Windows\System32\OpenSSH\ssh.exe")
    ssh_exe = str(ssh_win) if ssh_win.is_file() else (_shutil.which("ssh") or "ssh")
    cfg = Path.home() / ".moex_ssh_relay" / "ssh_config"
    ssh_user = os.environ.get("MOEX_VPS_SSH_USER", "prolex8y").strip() or "prolex8y"
    args = [
        ssh_exe,
        "-i",
        str(Path.home() / ".ssh" / "yandex_key"),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ConnectTimeout=15" if direct else "25",
    ]
    if direct:
        args += ["-o", "ProxyCommand=none"]
    elif cfg.is_file():
        args += ["-F", str(cfg)]
    args.append(f"{ssh_user}@{vps_ip}")
    return args


def _read_vps_ip_fallback() -> str:
    ip_file = Path.home() / "Desktop" / "MOEX_VPS_IP.txt"
    if ip_file.is_file():
        for ln in ip_file.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip().lstrip("\ufeff")
            if s and not s.startswith("#"):
                return s
    return "153.51.182.81"


def _wait_vps_ready(vps_ip: str, max_wait_seconds: int, logger: logging.Logger) -> tuple[bool, str]:
    deadline = time.monotonic() + max(0, max_wait_seconds)
    last_info = ""
    attempt = 0
    while True:
        attempt += 1
        cmd = [
            *_ssh_command_prefix(vps_ip, direct=(attempt % 3 != 0)),
            "sudo -n bash -c 'curl -fsS http://127.0.0.1:8000/readyz' < /dev/null",
        ]
        try:
            p = subprocess.run(  # noqa: S603 - fixed OpenSSH argv
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
            last_info = (p.stdout or p.stderr or "").strip()[:400]
            if p.returncode == 0 and "ready" in p.stdout:
                return True, last_info
        except subprocess.TimeoutExpired:
            last_info = "ssh readyz timeout"
        if time.monotonic() >= deadline:
            return False, last_info
        time.sleep(min(10.0, max(1.0, deadline - time.monotonic())))


MSK = ZoneInfo("Europe/Moscow")
IAM_ENDPOINT_URL = "https://iam.api.cloud.yandex.net/iam/v1/tokens"
COMPUTE_INSTANCES_URL = "https://compute.api.cloud.yandex.net/compute/v1/instances"
SA_CONFIG_DIR = Path.home() / ".moex_yc"
SA_KEY_PATH = SA_CONFIG_DIR / "sa_key.json"
VM_CONFIG_PATH = SA_CONFIG_DIR / "vm_config.json"

JWT_ALG = "PS256"
JWT_TYP = "JWT"


class PowerScheduleError(RuntimeError):
    pass


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _der_read_tlv(data: bytes, pos: int) -> tuple[int, bytes, int]:
    if pos >= len(data):
        raise PowerScheduleError("DER truncated header")
    tag = data[pos]
    pos += 1
    if pos >= len(data):
        raise PowerScheduleError("DER truncated length")
    first = data[pos]
    pos += 1
    if first < 0x80:
        length = first
    else:
        n_bytes = first & 0x7F
        if n_bytes == 0 or n_bytes > 4 or pos + n_bytes > len(data):
            raise PowerScheduleError("DER invalid length bytes")
        length = int.from_bytes(data[pos : pos + n_bytes], "big")
        pos += n_bytes
    if pos + length > len(data):
        raise PowerScheduleError("DER content exceeds buffer")
    return tag, data[pos : pos + length], pos + length


def parse_rsa_private_numbers(pem_text: str) -> tuple[int, int, int]:
    """Parse PKCS#8 (`BEGIN PRIVATE KEY`) or PKCS#1 (`BEGIN RSA PRIVATE KEY`) PEM -> (n, e, d)."""
    lines = pem_text.strip().splitlines()
    label = ""
    b64_parts: list[str] = []
    in_pem = False
    for ln in lines:
        s = ln.strip()
        if s.startswith("-----BEGIN ") and s.endswith("-----"):
            label = s[len("-----BEGIN ") : -len("-----")].strip()
            in_pem = True
            continue
        if s.startswith("-----END "):
            break
        if in_pem and re.fullmatch(r"[A-Za-z0-9+/=]+", s):
            b64_parts.append(s)
    if not label or not b64_parts:
        raise PowerScheduleError("Private key PEM block not found")
    der = base64.b64decode("".join(b64_parts), validate=True)

    tag, seq_body, _ = _der_read_tlv(der, 0)
    if tag != 0x30:
        raise PowerScheduleError("Private key DER root must be SEQUENCE")

    pkcs1_body: bytes
    if label == "PRIVATE KEY":
        pos = 0
        t_ver, _v, pos = _der_read_tlv(seq_body, pos)
        t_alg, _alg, pos = _der_read_tlv(seq_body, pos)
        t_oct, oct_bytes, pos = _der_read_tlv(seq_body, pos)
        if t_ver != 0x02 or t_alg != 0x30 or t_oct != 0x04:
            raise PowerScheduleError("Invalid PKCS#8 structure")
        t_seq, pkcs1_body, _ = _der_read_tlv(oct_bytes, 0)
        if t_seq != 0x30:
            raise PowerScheduleError("PKCS#8 inner key must be SEQUENCE")
    elif label == "RSA PRIVATE KEY":
        pkcs1_body = seq_body
    else:
        raise PowerScheduleError(f"Unsupported PEM label: {label}")
    pos = 0
    t0, _ver, pos = _der_read_tlv(pkcs1_body, pos)
    tn, bn, pos = _der_read_tlv(pkcs1_body, pos)
    te, be, pos = _der_read_tlv(pkcs1_body, pos)
    td, bd, pos = _der_read_tlv(pkcs1_body, pos)
    if (t0, tn, te, td) != (0x02, 0x02, 0x02, 0x02):
        raise PowerScheduleError("PKCS#1 integer fields invalid")
    n = int.from_bytes(bn, "big")
    e = int.from_bytes(be, "big")
    d = int.from_bytes(bd, "big")
    if n.bit_length() < 1024 or d <= 1 or e < 3:
        raise PowerScheduleError("RSA numbers look invalid")
    return n, e, d


def mgf1_sha256(seed: bytes, out_len: int) -> bytes:
    h_len = 32
    if out_len < 0 or out_len > h_len * (2**32):
        raise PowerScheduleError("MGF1 out_len out of range")
    out = bytearray()
    counter = 0
    while len(out) < out_len:
        out.extend(hashlib.sha256(seed + counter.to_bytes(4, "big")).digest())
        counter += 1
    return bytes(out[:out_len])


def sign_ps256_sha256(message: bytes, n: int, d: int, salt: bytes | None = None) -> bytes:
    """RSA-PSS signature (SHA-256 hash, SHA-256 MGF1, salt length 32) -> big-endian k-byte signature."""
    salt_b = os.urandom(32) if salt is None else salt
    if len(salt_b) != 32:
        raise PowerScheduleError("PS256 salt must be 32 bytes")
    em_bits = n.bit_length() - 1
    em_len = (em_bits + 7) // 8
    h_len = 32
    s_len = len(salt_b)
    if em_len < h_len + s_len + 2:
        raise PowerScheduleError("RSA modulus too small for PS256 with 32-byte salt")
    m_hash = hashlib.sha256(message).digest()
    m_prime = b"\x00" * 8 + m_hash + salt_b
    h = hashlib.sha256(m_prime).digest()
    ps = b"\x00" * (em_len - s_len - h_len - 2)
    db = ps + b"\x01" + salt_b
    db_mask = mgf1_sha256(h, em_len - h_len - 1)
    masked_db = bytearray(a ^ b for a, b in zip(db, db_mask, strict=True))
    top_clear_bits = 8 * em_len - em_bits
    if top_clear_bits > 0:
        masked_db[0] &= 0xFF >> top_clear_bits
    em = bytes(masked_db) + h + b"\xbc"
    m_int = int.from_bytes(em, "big")
    if m_int >= n:
        raise PowerScheduleError("EM representative >= modulus")
    s_int = pow(m_int, d, n)
    k = (n.bit_length() + 7) // 8
    return s_int.to_bytes(k, "big")


def verify_ps256_sha256(message: bytes, signature: bytes, n: int, e: int) -> bool:
    """EMSA-PSS-VERIFY (RFC 8017 9.1.2) for SHA-256 and salt length 32 — self-check helper."""
    try:
        em_bits = n.bit_length() - 1
        em_len = (em_bits + 7) // 8
        k = (n.bit_length() + 7) // 8
        if len(signature) != k:
            return False
        s_int = int.from_bytes(signature, "big")
        if s_int >= n:
            return False
        m_int = pow(s_int, e, n)
        if m_int >= (1 << em_bits):
            return False
        em = m_int.to_bytes(em_len, "big")
        if not em or em[-1] != 0xBC:
            return False
        h_len = 32
        s_len = 32
        if em_len < h_len + s_len + 2:
            return False
        top_clear_bits = 8 * em_len - em_bits
        if top_clear_bits > 0 and (em[0] & (0xFF << (8 - top_clear_bits))):
            return False
        masked_db = em[: em_len - h_len - 1]
        h = em[em_len - h_len - 1 : -1]
        db_mask = mgf1_sha256(h, em_len - h_len - 1)
        db = bytearray(a ^ b for a, b in zip(masked_db, db_mask, strict=True))
        if top_clear_bits > 0:
            db[0] &= 0xFF >> top_clear_bits
        zero_len = em_len - h_len - s_len - 2
        if any(db[:zero_len]) or db[zero_len] != 0x01:
            return False
        salt = bytes(db[-s_len:])
        m_hash = hashlib.sha256(message).digest()
        h_expected = hashlib.sha256(b"\x00" * 8 + m_hash + salt).digest()
        return h == h_expected
    except Exception:
        return False


def create_sa_jwt(
    sa_info: dict[str, Any], now_ts: int | None = None, salt: bytes | None = None
) -> str:
    key_id = str(sa_info.get("id") or "").strip()
    sa_id = str(sa_info.get("service_account_id") or "").strip()
    pem = str(sa_info.get("private_key") or "")
    if not key_id or not sa_id or not pem:
        raise PowerScheduleError("sa_key.json must contain id, service_account_id, private_key")
    n, e_pub, d = parse_rsa_private_numbers(pem)
    now = int(time.time()) if now_ts is None else int(now_ts)
    header = {"typ": JWT_TYP, "alg": JWT_ALG, "kid": key_id}
    payload = {
        "iss": sa_id,
        "aud": IAM_ENDPOINT_URL,
        "iat": now,
        "exp": now + 1800,
    }
    h_b64 = b64url_encode(json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    p_b64 = b64url_encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = sign_ps256_sha256(signing_input, n, d, salt=salt)
    if not verify_ps256_sha256(signing_input, sig, n, e_pub):
        raise PowerScheduleError("Local PS256 self-verification failed")
    return f"{h_b64}.{p_b64}.{b64url_encode(sig)}"


def mask_sensitive(text: str, extra_secrets: list[str] | None = None) -> str:
    out = re.sub(r"t1\.[A-Za-z0-9._~+/=-]+", "t1.***", text or "")
    out = re.sub(r"(Bearer\s+)[^\s\"']+", r"\1***", out, flags=re.IGNORECASE)
    for s in extra_secrets or []:
        if s and len(s) >= 8:
            out = out.replace(s, "***SECRET***")
    return out


def http_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    data = json.dumps(json_body).encode("utf-8") if json_body is not None else None
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(  # noqa: S310 - only fixed https://*.yandex.net URLs
        url,
        data=data,
        headers=req_headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - https only
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:400] if exc.fp is not None else ""
        raise PowerScheduleError(
            f"HTTP {exc.code} from API: {mask_sensitive(body)[:250]}"
        ) from None
    except urllib.error.URLError as exc:
        raise PowerScheduleError(
            f"Network error calling YC API: {type(exc.reason).__name__}"
        ) from None
    if not raw.strip():
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise PowerScheduleError("YC API response is not a JSON object")
    return parsed


def exchange_iam_token(sa_info: dict[str, Any]) -> str:
    # Use public exponent extracted alongside private key to self-verify exact key pair:
    jwt = create_sa_jwt(sa_info)
    resp = http_json("POST", IAM_ENDPOINT_URL, json_body={"jwt": jwt}, timeout_s=25.0)
    token = str(resp.get("iamToken") or resp.get("iam_token") or "").strip()
    if not token:
        raise PowerScheduleError("IAM response has empty iamToken")
    return token


def yc_get_instance(iam_token: str, instance_id: str) -> dict[str, Any]:
    return http_json(
        "GET",
        f"{COMPUTE_INSTANCES_URL}/{instance_id}",
        headers={"Authorization": f"Bearer {iam_token}"},
        timeout_s=20.0,
    )


def yc_instance_action(iam_token: str, instance_id: str, action: str) -> None:
    if action not in ("start", "stop"):
        raise PowerScheduleError(f"Unsupported instance action {action}")
    # Per google.api.http body="*" with only instance_id bound to path, body is empty JSON {}.
    http_json(
        "POST",
        f"{COMPUTE_INSTANCES_URL}/{instance_id}:{action}",
        headers={"Authorization": f"Bearer {iam_token}"},
        json_body={},
        timeout_s=25.0,
    )


def extract_public_ip(instance: dict[str, Any]) -> str | None:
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


def update_local_ip_files(ip: str, logger: logging.Logger) -> None:
    ip_file = Path.home() / "Desktop" / "MOEX_VPS_IP.txt"
    content = (
        "# Актуальный публичный IP сервера Yandex Cloud (строка без # ниже).\n"
        "# Обновляется автоматически задачей MOEX-VPS-Start-Morning при включении ВМ; можно править и вручную.\n"
        f"{ip}\n"
    )
    ip_file.write_text(content, encoding="utf-8")
    ssh_cfg = Path.home() / ".moex_ssh_relay" / "ssh_config"
    if ssh_cfg.is_file():
        txt = ssh_cfg.read_text(encoding="utf-8")
        if not re.search(r"(?m)^Host\s+\*\s*$", txt):
            logger.warning(
                "relay ssh_config has no 'Host *' block — check ProxyCommand match for new IP"
            )
    logger.info("Updated MOEX_VPS_IP.txt to %s", ip)


def _powershell_exe() -> str:
    p = (
        Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
        / "System32"
        / "WindowsPowerShell"
        / "v1.0"
        / "powershell.exe"
    )
    return str(p) if p.is_file() else "powershell.exe"


def load_config_and_key() -> tuple[dict[str, Any], dict[str, Any]]:
    if not SA_KEY_PATH.is_file() or not VM_CONFIG_PATH.is_file():
        raise PowerScheduleError(
            f"Не найден ключ сервисного аккаунта {SA_KEY_PATH} или конфиг {VM_CONFIG_PATH}. "
            "Создайте сервисный аккаунт с ролью compute.editor в консоли Yandex Cloud и положите JSON-ключ в указанный путь."
        )
    sa_info = json.loads(SA_KEY_PATH.read_text(encoding="utf-8"))
    vm_cfg = json.loads(VM_CONFIG_PATH.read_text(encoding="utf-8"))
    if not isinstance(sa_info, dict) or not isinstance(vm_cfg, dict):
        raise PowerScheduleError("Config JSON files must be objects")
    instance_id = str(vm_cfg.get("instance_id") or "").strip()
    if not instance_id:
        raise PowerScheduleError("vm_config.json missing instance_id")
    return sa_info, vm_cfg


def pre_stop_graceful_paper_and_pull(vps_ip: str, logger: logging.Logger) -> dict[str, Any]:
    out: dict[str, Any] = {}
    try:
        remote_cmd = (
            'sudo -n bash -c \'if [ "$(docker inspect -f {{.State.Running}} moex-paper-window 2>/dev/null)" = "true" ]; '
            "then docker stop --signal=INT --timeout=20 moex-paper-window </dev/null; else echo not_running; fi'"
        )
        p = subprocess.run(  # noqa: S603 - fixed OpenSSH args for graceful container stop
            [*_ssh_command_prefix(vps_ip), remote_cmd],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=35,
            check=False,
        )
        out["paper_stop_rc"] = p.returncode
    except Exception as exc:
        logger.warning("Pre-stop paper container stop skipped/failed (%s)", type(exc).__name__)
        out["paper_stop_error"] = type(exc).__name__

    try:
        pull_script = ROOT / "scripts" / "ops" / "pull_backups_to_windows.ps1"
        p2 = subprocess.run(  # noqa: S603 - fixed local PowerShell backup pull script
            [
                _powershell_exe(),
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(pull_script),
                "-LocalDir",
                str(Path.home() / "Backups" / "moex"),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        out["backup_pull_rc"] = p2.returncode
    except Exception as exc:
        logger.warning("Pre-stop backup pull skipped/failed (%s)", type(exc).__name__)
        out["backup_pull_error"] = type(exc).__name__
    return out


def run_power_action(
    action: str,
    *,
    force: bool = False,
    dry_run: bool = False,
    today_override: date | None = None,
    logger: logging.Logger | None = None,
) -> tuple[dict[str, Any], int]:
    log = logger or logging.getLogger("vm_power_schedule")
    now_msk = datetime.now(MSK)
    today = today_override or now_msk.date()
    is_td = is_moex_main_trading_day(today)

    base: dict[str, Any] = {
        "action": action,
        "date_msk": today.isoformat(),
        "is_exchange_trading_day": is_td,
        "dry_run": dry_run,
        "force": force,
    }

    if action not in ("start", "stop"):
        return ({**base, "status": "INVALID_ACTION", "error": "action must be start or stop"}, 2)

    active_from_str = "2026-12-29"
    if VM_CONFIG_PATH.is_file():
        with contextlib.suppress(ValueError, OSError, KeyError, TypeError):
            active_from_str = str(
                json.loads(VM_CONFIG_PATH.read_text(encoding="utf-8")).get("active_from_date")
                or "2026-12-29"
            )
    active_from = date.fromisoformat(active_from_str)

    if not dry_run:
        if not is_td and not force:
            return (
                {
                    **base,
                    "status": "SKIPPED_NOT_TRADING_DAY",
                    "reason_ru": "Сегодня нет торгов основной сессии MOEX — питание ВМ не меняется.",
                },
                0,
            )
        if today < active_from and not force:
            return (
                {
                    **base,
                    "status": "SKIPPED_BEFORE_ACTIVE_DATE",
                    "active_from_date": active_from_str,
                },
                0,
            )

    try:
        sa_info, vm_cfg = load_config_and_key()
        instance_id = str(vm_cfg["instance_id"]).strip()
        iam = exchange_iam_token(sa_info)
        inst = yc_get_instance(iam, instance_id)
    except Exception as exc:
        msg = mask_sensitive(str(exc))
        log.error("Auth/GET instance failed: %s", msg)
        return ({**base, "status": "API_OR_AUTH_FAILED", "error": msg[:300]}, 2)

    status_now = str(inst.get("status") or "").upper()
    ip_now = extract_public_ip(inst)
    vps_ip_for_ssh = ip_now or _read_vps_ip_fallback()
    common = {
        **base,
        "instance_id": instance_id,
        "vm_status_before": status_now,
        "public_ip_before": ip_now,
    }

    if dry_run:
        return (
            {
                **common,
                "status": "DRY_RUN_AUTH_OK",
                "would_start": action == "start" and status_now != "RUNNING",
                "would_stop": action == "stop" and status_now != "STOPPED",
            },
            0,
        )

    try:
        if action == "start":
            if status_now == "STOPPING":
                t_end = time.monotonic() + 180
                while time.monotonic() < t_end:
                    inst = yc_get_instance(iam, instance_id)
                    if str(inst.get("status")).upper() == "STOPPED":
                        break
                    time.sleep(4)
                inst = yc_get_instance(iam, instance_id)
                status_now = str(inst.get("status") or "").upper()
            if status_now == "STOPPED":
                yc_instance_action(iam, instance_id, "start")
            elif status_now != "RUNNING" and status_now not in ("STARTING", "PROVISIONING"):
                return ({**common, "status": f"UNEXPECTED_VM_STATUS_{status_now}"}, 4)

            deadline = time.monotonic() + 240
            while time.monotonic() < deadline:
                inst = yc_get_instance(iam, instance_id)
                if str(inst.get("status") or "").upper() == "RUNNING":
                    break
                time.sleep(5)
            inst = yc_get_instance(iam, instance_id)
            status_final = str(inst.get("status") or "").upper()
            ip_new = extract_public_ip(inst) or ip_now
            if status_final != "RUNNING":
                return (
                    {**common, "status": "VM_START_TIMEOUT", "vm_status_after": status_final},
                    4,
                )
            if ip_new:
                update_local_ip_files(ip_new, log)
            vps_ip_for_ssh = ip_new or vps_ip_for_ssh

            # Refresh local SSH tunnel 18080 (replaces stale tunnel via open_dashboard.ps1 logic).
            try:
                open_ps1 = ROOT / "scripts" / "ops" / "open_dashboard.ps1"
                subprocess.run(  # noqa: S603 - fixed local PowerShell open_dashboard script
                    [
                        _powershell_exe(),
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(open_ps1),
                        "-NoBrowser",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=90,
                    check=False,
                )
            except Exception as exc:
                log.warning(
                    "open_dashboard tunnel refresh non-fatal error (%s)", type(exc).__name__
                )

            ready_ok, ready_info = _wait_vps_ready(vps_ip_for_ssh, 180, log)
            paper_running = False
            try:
                cmd_run = [
                    *_ssh_command_prefix(vps_ip_for_ssh),
                    "sudo -n docker inspect -f '{{.State.Running}}' moex-paper-window < /dev/null",
                ]
                p_run = subprocess.run(  # noqa: S603 - fixed ssh docker inspect
                    cmd_run,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=40,
                    check=False,
                )
                paper_running = (p_run.stdout or "").strip() == "true"
            except Exception as exc:
                log.warning("Paper running check non-fatal error (%s)", type(exc).__name__)

            if not paper_running and is_td:
                # Belt-and-braces fallback in case persistent timer already fired during boot before container ready.
                try:
                    cmd_start = [
                        *_ssh_command_prefix(vps_ip_for_ssh),
                        "sudo -n /opt/investing/scripts/ops/start_paper_window_if_exchange_day.sh < /dev/null",
                    ]
                    subprocess.run(  # noqa: S603 - idempotent start script with exchange guard
                        cmd_start,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=60,
                        check=False,
                    )
                    p_run2 = subprocess.run(  # noqa: S603 - fixed ssh docker inspect
                        [
                            *_ssh_command_prefix(vps_ip_for_ssh),
                            "sudo -n docker inspect -f '{{.State.Running}}' moex-paper-window < /dev/null",
                        ],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=40,
                        check=False,
                    )
                    paper_running = (p_run2.stdout or "").strip() == "true"
                except Exception as exc:
                    log.warning(
                        "Fallback paper-window start non-fatal error (%s)", type(exc).__name__
                    )

            out = {
                **common,
                "status": "STARTED_AND_READY"
                if (ready_ok and paper_running)
                else "STARTED_DEGRADED_CHECK",
                "vm_status_after": status_final,
                "public_ip_after": ip_new,
                "api_ready": ready_ok,
                "ready_info": ready_info[:200],
                "paper_window_running": paper_running,
            }
            return out, (0 if (ready_ok and paper_running) else 4)

        # action == "stop"
        pre_info = pre_stop_graceful_paper_and_pull(vps_ip_for_ssh, log)
        inst = yc_get_instance(iam, instance_id)
        status_before_stop = str(inst.get("status") or "").upper()
        if status_before_stop in ("RUNNING", "STARTING", "RESTARTING", "UPDATING", "CRASHED"):
            yc_instance_action(iam, instance_id, "stop")
        elif status_before_stop == "STOPPING":
            pass
        elif status_before_stop == "STOPPED":
            return (
                {**common, **pre_info, "status": "ALREADY_STOPPED", "vm_status_after": "STOPPED"},
                0,
            )
        else:
            return (
                {**common, **pre_info, "status": f"UNEXPECTED_VM_STATUS_{status_before_stop}"},
                4,
            )

        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            inst = yc_get_instance(iam, instance_id)
            if str(inst.get("status") or "").upper() == "STOPPED":
                break
            time.sleep(5)
        inst = yc_get_instance(iam, instance_id)
        status_after = str(inst.get("status") or "").upper()
        out_stop = {
            **common,
            **pre_info,
            "status": "STOPPED_OK" if status_after == "STOPPED" else "STOP_TIMEOUT",
            "vm_status_after": status_after,
        }
        return out_stop, (0 if status_after == "STOPPED" else 4)
    except Exception as exc:
        msg = mask_sensitive(str(exc))
        log.error("Power action failed: %s", msg)
        return ({**common, "status": "ACTION_EXCEPTION", "error": msg[:300]}, 3)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Yandex Compute VM scheduled power control (Service Account JWT)"
    )
    parser.add_argument("--action", choices=["start", "stop"], required=True)
    parser.add_argument(
        "--force", action="store_true", help="Bypass trading-day and active_from_date guards"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Only auth and GET instance status on any date (no start/stop calls, bypasses calendar guard)",
    )
    parser.add_argument(
        "--date-override", default=None, help="Override today YYYY-MM-DD for tests/guards"
    )
    args = parser.parse_args(argv)

    runtime_dir = (
        Path(os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local"))
        / "moex-kimi-jobs"
        / "power_logs"
    )
    runtime_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(MSK).strftime("%Y%m%d_%H%M%S")
    log_path = runtime_dir / f"{stamp}_{args.action}{'_dry' if args.dry_run else ''}.log"
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger = logging.getLogger(f"vm_power_{stamp}")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)

    day_override = date.fromisoformat(args.date_override) if args.date_override else None
    try:
        result, rc = run_power_action(
            args.action,
            force=args.force,
            dry_run=args.dry_run,
            today_override=day_override,
            logger=logger,
        )
    except Exception as exc:
        result, rc = ({"status": "UNEXPECTED_ERROR", "error": mask_sensitive(str(exc))[:300]}, 3)

    result["log_file"] = str(log_path)
    out_file = runtime_dir.parent / f"last_vm_power_{args.action}_result.json"
    out_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    logger.info("Power result rc=%s status=%s", rc, result.get("status"))
    return int(rc)


if __name__ == "__main__":
    sys.exit(main())
