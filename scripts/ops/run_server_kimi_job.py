#!/usr/bin/env python3
"""Run scheduled Kimi market analysis DIRECTLY on the VPS host (no PC, no SSH required).

Pure stdlib runner executed by host python3 (Ubuntu 24.04) from cron as user `prolex8y`
(same user that completed `kimi login` device-code flow).
- MOEX main-session working day guard (weekdays excluding official non-OS holidays): holidays exit 0 quietly.
- Local readiness check via http://127.0.0.1:8000/readyz (no SSH).
- Runs `kimi -p --file <prompt.md>` in fresh session per run with hard timeout killing the whole process group.
- Masks secrets read from /opt/investing/.env before sending the final summary to Telegram from the VPS host
  (direct HTTPS from host with fallback via container `investing-app-1` over local `sudo -n docker exec -i`).
- Writes status/logs outside repo in /var/log/moex-kimi-jobs (never pollutes git).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")
UTC = ZoneInfo("UTC")
TELEGRAM_API_BASE = "https://api.telegram.org"
SUDO_BIN = "/usr/bin/sudo"

# Official MOEX main-session non-trading weekdays (release 25.12.2026 https://www.moex.com/n107479).
# Verified equal to corporate_calendar.official_moex_holiday_overrides_2026_2027 in tests.
NON_TRADING_MAIN_WEEKDAYS: frozenset[str] = frozenset({"2026-12-31", "2027-01-01", "2027-01-07"})


def is_moex_main_day_iso(iso_day: str) -> bool:
    d = datetime.fromisoformat(iso_day).date()
    return d.weekday() < 5 and iso_day not in NON_TRADING_MAIN_WEEKDAYS


def find_kimi_bin() -> str | None:
    env_bin = os.environ.get("MOEX_SERVER_KIMI_BIN", "").strip()
    candidates = [
        env_bin,
        "/home/prolex8y/.kimi-code/bin/kimi",
        str(Path.home() / ".kimi-code" / "bin" / "kimi"),
        shutil.which("kimi") or "",
    ]
    for c in candidates:
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return c
    return None


def read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    raw_text = ""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except PermissionError:
        p = subprocess.run(  # noqa: S603 - fixed absolute sudo binary and fixed dotenv path
            [SUDO_BIN, "-n", "cat", str(path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
            check=False,
        )
        if p.returncode == 0:
            raw_text = (p.stdout or b"").decode("utf-8", "replace")
    except OSError:
        return out

    for ln in raw_text.splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def mask_secrets(text: str, dotenv: dict[str, str]) -> str:
    out = text or ""
    for key in (
        "TELEGRAM_BOT_TOKEN",
        "API_TOKEN",
        "POSTGRES_PASSWORD",
        "APP_DB_PASSWORD",
        "TINVEST_SANDBOX_TOKEN",
        "TINVEST_TOKEN",
    ):
        val = dotenv.get(key, "")
        if val and len(val) >= 8:
            out = out.replace(val, "***SECRET***")
    return out


def parse_chat_ids(raw: str) -> list[int]:
    return [int(x) for x in re.findall(r"-?\d+", raw or "")]


def notify_telegram_server(text: str, dotenv: dict[str, str], logger: logging.Logger) -> bool:
    """Send message from VPS host directly; fallback via app container exec. Secrets masked, never in argv."""
    clean = mask_secrets(text, dotenv)[:3900]
    token = dotenv.get("TELEGRAM_BOT_TOKEN", "").strip()
    raw_chats = (
        dotenv.get("TELEGRAM_ALERT_CHAT_IDS", "").strip()
        or dotenv.get("TELEGRAM_L2_ALLOWED_CHAT_IDS", "").strip()
    )
    chats = parse_chat_ids(raw_chats)
    if not token or not chats:
        logger.warning("Telegram bot token or chat ids missing")
        return False

    for cid in chats[:2]:
        payload = json.dumps(
            {"chat_id": cid, "text": clean, "disable_web_page_preview": True},
            ensure_ascii=False,
        ).encode("utf-8")
        url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
        req = urllib.request.Request(  # noqa: S310 - fixed official https Telegram Bot API base
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 - https only
                body = json.loads(resp.read().decode("utf-8"))
                if body.get("ok"):
                    return True
        except Exception as exc:
            logger.warning(
                "Direct Telegram from host failed (%s); trying container fallback",
                type(exc).__name__,
            )
            break

    wrapper = (
        "import sys,os,re,base64,json,httpx\n"
        "d=json.loads(base64.b64decode(sys.stdin.buffer.read()).decode('utf-8'))\n"
        "msg=d['text']; tok=d['token']\n"
        "ids=[int(x) for x in re.findall(r'-?\\d+', (os.environ.get('TELEGRAM_ALERT_CHAT_IDS') or os.environ.get('TELEGRAM_L2_ALLOWED_CHAT_IDS') or ''))]\n"
        "ok=False\n"
        "if tok and ids:\n"
        "    with httpx.Client(timeout=15.0) as c:\n"
        "        for cid in ids[:2]:\n"
        "            try:\n"
        "                r=c.post('https://api.telegram.org/bot'+tok+'/sendMessage', json={'chat_id':cid,'text':msg[:3900],'disable_web_page_preview':True})\n"
        "                ok = ok or (r.status_code==200 and r.json().get('ok') is True)\n"
        "            except Exception as e:\n"
        "                sys.stderr.write('TG_EXC_'+type(e).__name__+'\\n')\n"
        "sys.exit(0 if ok else 3)\n"
    )
    b64_code = base64.b64encode(wrapper.encode("utf-8")).decode("ascii")
    payload_b64 = base64.b64encode(
        json.dumps({"token": token, "text": clean}, ensure_ascii=False).encode("utf-8")
    )
    remote_py = f"import base64;exec(base64.b64decode('{b64_code}').decode('utf-8'))"
    cmd = [
        SUDO_BIN,
        "-n",
        "docker",
        "exec",
        "-i",
        "investing-app-1",
        "python",
        "-c",
        remote_py,
    ]
    try:
        p = subprocess.run(  # noqa: S603 - fixed sudo/docker argv, script only in base64, token only inside SSH-less stdin bytes
            cmd, input=payload_b64, capture_output=True, timeout=45, check=False
        )
        if p.returncode == 0:
            return True
        err = (p.stderr or b"").decode("utf-8", "replace")
        logger.warning(
            "Container Telegram fallback rc=%s: %s", p.returncode, mask_secrets(err, dotenv)[:160]
        )
        return False
    except Exception as exc:
        logger.warning("Container Telegram fallback exception (%s)", type(exc).__name__)
        return False


def check_local_ready(max_wait_seconds: int, logger: logging.Logger) -> tuple[bool, str]:
    deadline = time.monotonic() + max(0, max_wait_seconds)
    last_info = ""
    while True:
        try:
            with urllib.request.urlopen("http://127.0.0.1:8000/readyz", timeout=8) as resp:
                txt = resp.read().decode("utf-8", "replace")
            last_info = txt.strip()[:300]
            if "ready" in last_info:
                logger.info("Local API ready: %s", last_info[:120])
                return True, last_info
        except Exception as exc:
            last_info = f"{type(exc).__name__}: {str(exc)[:120]}"
        logger.info("Local API not ready yet: %s", last_info)
        if time.monotonic() >= deadline:
            return False, last_info
        time.sleep(min(5.0, max(0.5, deadline - time.monotonic())))


def build_filled_prompt(
    template_text: str, today_iso: str, started_msk: str, budget_min: int, repo_root: str
) -> str:
    filled = (
        template_text.replace("{{TODAY_MSK}}", today_iso)
        .replace("{{RUN_STARTED_MSK}}", started_msk)
        .replace("{{TIME_BUDGET_MINUTES}}", str(budget_min))
        .replace("{{REPO_ROOT}}", repo_root)
    )
    for leftover in (
        "{{TODAY_MSK}}",
        "{{RUN_STARTED_MSK}}",
        "{{TIME_BUDGET_MINUTES}}",
        "{{REPO_ROOT}}",
    ):
        if leftover in filled:
            raise ValueError(f"Unreplaced prompt placeholder {leftover}")
    return filled


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Run scheduled Kimi analysis directly on VPS host")
    p.add_argument("--kind", choices=["morning", "evening"], required=True)
    p.add_argument("--repo-root", type=Path, default=Path("/opt/investing"))
    p.add_argument("--log-root", type=Path, default=Path("/var/log/moex-kimi-jobs"))
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Check guard/paths/API without launching Kimi or Telegram",
    )
    p.add_argument(
        "--force", action="store_true", help="Bypass exchange working-day guard (manual use only)"
    )
    p.add_argument(
        "--date-override", default=None, help="YYYY-MM-DD override for guard/status testing"
    )
    p.add_argument("--timeout-seconds", type=int, default=0)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    os.umask(0o077)

    now_utc = datetime.now(UTC)
    now_msk = now_utc.astimezone(MSK)
    today = (
        datetime.fromisoformat(args.date_override).date() if args.date_override else now_msk.date()
    )
    stamp = now_msk.strftime("%Y%m%d_%H%M%S")

    log_dir: Path = args.log_root
    log_dir.mkdir(parents=True, exist_ok=True)
    run_log_path = log_dir / "logs" / f"{stamp}_{args.kind}.log"
    run_log_path.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(f"server_kimi_{time.time_ns()}")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fh = logging.FileHandler(run_log_path, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(fh)

    today_iso = today.isoformat()
    is_td = is_moex_main_day_iso(today_iso)
    status_file = log_dir / f"last_{args.kind}_status.json"
    result: dict[str, Any] = {
        "kind": args.kind,
        "date_msk": today_iso,
        "started_msk": now_msk.isoformat(),
        "is_exchange_trading_day": is_td,
        "dry_run": args.dry_run,
        "log_file": str(run_log_path),
        "runner": "vps-local",
    }

    def save_status(extra: dict[str, Any]) -> None:
        result.update(extra)
        tmp_status = status_file.with_suffix(".tmp")
        tmp_status.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_status.replace(status_file)

    if not is_td and not args.force:
        logger.info("Skipped non-trading day %s", today_iso)
        save_status({"status": "SKIPPED_NOT_TRADING_DAY", "exit_code": 0})
        print(json.dumps(result, ensure_ascii=False))
        return 0

    dotenv = read_env_file(args.repo_root / ".env")
    kimi_bin = find_kimi_bin()
    template_path = args.repo_root / "config" / "kimi_jobs" / f"server_{args.kind}_prompt_ru.md"

    if kimi_bin is None or not template_path.is_file():
        save_status(
            {
                "status": "SERVER_SETUP_MISSING",
                "exit_code": 3,
                "kimi_bin_found": kimi_bin is not None,
                "template_found": template_path.is_file(),
            }
        )
        return 3

    max_wait = 120 if args.kind == "morning" else 45
    ready_ok, ready_info = check_local_ready(max_wait, logger)
    if args.dry_run:
        ok = bool(ready_ok)
        save_status(
            {
                "status": "DRY_RUN_OK" if ok else "DRY_RUN_API_UNREADY",
                "exit_code": 0 if ok else 4,
                "kimi_bin": kimi_bin,
                "api_ready_info": ready_info,
            }
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0 if ok else 4

    if not ready_ok:
        notify_telegram_server(
            f"KIMI-АВТОРАЗБОР НА VPS ({today_iso})\nЛокальный API сервера не отвечает ready в /readyz ({ready_info[:200]}) — разбор не запускался.",
            dotenv,
            logger,
        )
        save_status({"status": "LOCAL_API_UNREADY", "exit_code": 4, "api_ready_info": ready_info})
        return 4

    budget_min = 6 if args.kind == "morning" else 7
    default_timeout = 540
    timeout_s = args.timeout_seconds if args.timeout_seconds > 0 else default_timeout
    filled_prompt = build_filled_prompt(
        template_path.read_text(encoding="utf-8"),
        today_iso,
        now_msk.strftime("%Y-%m-%d %H:%M:%S МСК"),
        budget_min,
        str(args.repo_root),
    )
    prompt_file = log_dir / "prompts" / f"{today_iso}_{args.kind}_{stamp}.md"
    prompt_file.parent.mkdir(parents=True, exist_ok=True)
    prompt_file.write_text(filled_prompt, encoding="utf-8")

    out_path = log_dir / "logs" / f"{stamp}_{args.kind}.stdout.txt"
    err_path = log_dir / "logs" / f"{stamp}_{args.kind}.stderr.txt"
    t0 = time.monotonic()
    timed_out = False
    rc: int | None = None

    logger.info("Starting server-local Kimi (%s), timeout=%ss", kimi_bin, timeout_s)
    with out_path.open("wb") as of, err_path.open("wb") as ef:
        proc = subprocess.Popen(  # noqa: S603 - fixed absolute kimi binary path with controlled args
            [kimi_bin, "-p", "--file", str(prompt_file)],
            cwd=str(args.repo_root),
            stdin=subprocess.DEVNULL,
            stdout=of,
            stderr=ef,
            start_new_session=True,
        )
        try:
            rc = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            logger.error(
                "Kimi timed out after %ss — killing process group pid=%s", timeout_s, proc.pid
            )
            killpg_fn = getattr(os, "killpg", None)
            if callable(killpg_fn):
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    killpg_fn(proc.pid, int(getattr(signal, "SIGKILL", 9)))
            else:
                with contextlib.suppress(Exception):
                    proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=20)

    dt = time.monotonic() - t0
    stdout_text = (
        out_path.read_text(encoding="utf-8", errors="replace") if out_path.is_file() else ""
    )
    stderr_text = (
        err_path.read_text(encoding="utf-8", errors="replace") if err_path.is_file() else ""
    )

    if timed_out:
        status, exit_code = "TIMED_OUT", 5
    elif rc == 0:
        status, exit_code = "OK", 0
    else:
        status, exit_code = f"KIMI_EXIT_{rc}", 1

    clean_stdout = mask_secrets(
        re.sub(r"^•\s*", "", stdout_text, flags=re.MULTILINE).strip(), dotenv
    )
    tail = (
        clean_stdout[-3200:] if clean_stdout else mask_secrets(stderr_text[-1200:], dotenv)
    ).strip()
    kind_ru = "утро" if args.kind == "morning" else "вечер"
    tg_text = f"KIMI-РАЗБОР НА VPS ({kind_ru}) — {today_iso}\nСтатус: {status} · {dt:.0f} с\n\n{tail}".strip()
    tg_ok = notify_telegram_server(tg_text, dotenv, logger)

    save_status(
        {
            "status": status,
            "exit_code": exit_code,
            "duration_seconds": round(dt, 2),
            "kimi_return_code": rc,
            "telegram_notified": tg_ok,
            "stdout_file": str(out_path),
            "stderr_file": str(err_path),
            "prompt_file": str(prompt_file),
        }
    )
    logger.info("Finished status=%s dt=%.1fs tg=%s", status, dt, tg_ok)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
