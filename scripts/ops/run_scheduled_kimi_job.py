"""Run scheduled headless Kimi market analysis on Windows (Task Scheduler -> `kimi -p`).

Safety and hygiene:
- Pure stdlib runner. Uses local `.venv` Python via Task Scheduler command line.
- Refuses to run on non-trading days of MOEX main session (exchange_day_guard) unless --force.
- Writes prompts/logs/status ONLY outside repo (in %LOCALAPPDATA%\\moex-kimi-jobs) so git stays clean.
- Hard timeout on `kimi -p` (kills process tree on timeout) so evening run always ends before VM off.
- Never prints or logs bot tokens / API tokens; sends compact Telegram status to configured chat.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from moex_agent.data.corporate_calendar import is_moex_main_trading_day

ROOT = Path(__file__).resolve().parents[2]

MSK = ZoneInfo("Europe/Moscow")
LOCAL_APPDATA = Path(os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local"))
JOB_DIR = LOCAL_APPDATA / "moex-kimi-jobs"
TELEGRAM_API_BASE = "https://api.telegram.org"


def build_logger(log_path: Path) -> logging.Logger:
    logger = logging.getLogger(f"scheduled_kimi_{time.time_ns()}")
    logger.setLevel(logging.INFO)
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger


def read_dotenv_simple(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for ln in path.read_text(encoding="utf-8").splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def parse_chat_ids_simple(raw: str) -> list[int]:
    return [int(x) for x in re.findall(r"-?\d+", raw or "")]


def mask_secrets(text: str, secrets: list[str]) -> str:
    out = text
    for s in secrets:
        if s and len(s) >= 8:
            out = out.replace(s, "***SECRET***")
    return out


def find_kimi_exe() -> Path | None:
    candidates = [
        Path(os.environ.get("LOCALAPPDATA") or "") / "Programs" / "kimi-code" / "kimi.exe",
        Path.home() / "AppData" / "Local" / "Programs" / "kimi-code" / "kimi.exe",
    ]
    for p in candidates:
        if p.is_file():
            return p
    which = shutil.which("kimi")
    return Path(which) if which else None


def ssh_command_prefix(vps_ip: str, *, direct: bool = True) -> list[str]:
    ssh_win = Path(r"C:\Windows\System32\OpenSSH\ssh.exe")
    ssh_exe = str(ssh_win) if ssh_win.is_file() else (shutil.which("ssh") or "ssh")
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


def read_vps_ip() -> str:
    ip_file = Path.home() / "Desktop" / "MOEX_VPS_IP.txt"
    if ip_file.is_file():
        for ln in ip_file.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip().lstrip("\ufeff")
            if s and not s.startswith("#"):
                return s
    return "153.51.182.81"


def _git_bash_path(path: Path) -> str:
    raw = str(path).replace("\\", "/")
    if len(raw) >= 3 and raw[1] == ":" and raw[2] == "/":
        return f"/{raw[0].lower()}/{raw[3:]}"
    return path.resolve().as_posix()


def check_vps_ready(vps_ip: str, max_wait_seconds: int, logger: logging.Logger) -> tuple[bool, str]:
    deadline = time.monotonic() + max(0, max_wait_seconds)
    attempt = 0
    last_info = ""
    while True:
        attempt += 1
        cmd = [
            *ssh_command_prefix(vps_ip, direct=(attempt % 3 != 0)),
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
                logger.info("VPS ready on attempt %s: %s", attempt, last_info[:120])
                return True, last_info
        except subprocess.TimeoutExpired:
            last_info = "ssh readyz timeout"
        logger.info("VPS not ready yet (attempt %s): %s", attempt, last_info[:120])
        if time.monotonic() >= deadline:
            return False, last_info
        time.sleep(min(10.0, max(1.0, deadline - time.monotonic())))


def notify_telegram(text: str, dotenv: dict[str, str], vps_ip: str, logger: logging.Logger) -> bool:
    clean = mask_secrets(text, [dotenv.get("TELEGRAM_BOT_TOKEN", "")])[:3900]
    token = dotenv.get("TELEGRAM_BOT_TOKEN", "").strip()
    raw_chats = (
        dotenv.get("TELEGRAM_ALERT_CHAT_IDS", "").strip()
        or dotenv.get("TELEGRAM_L2_ALLOWED_CHAT_IDS", "").strip()
    )
    chats = parse_chat_ids_simple(raw_chats)
    if token and chats:
        for cid in chats[:2]:
            payload = json.dumps(
                {
                    "chat_id": cid,
                    "text": clean[:3900],
                    "disable_web_page_preview": True,
                },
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
                with urllib.request.urlopen(req, timeout=6) as resp:  # noqa: S310 - https only
                    body = json.loads(resp.read().decode("utf-8"))
                    if body.get("ok"):
                        return True
                    logger.warning("Telegram send not ok: %s", str(body)[:200])
            except Exception as exc:
                logger.warning("Telegram send failed (%s): %s", type(exc).__name__, str(exc)[:160])
    # Fallback via VPS container: one JSON {token, text} in a single base64 stdin line (no separators or offsets).
    # Token travels only inside encrypted SSH stdin (never in argv, never in logs); message text keeps every UTF-8 byte.
    import base64

    wrapper = (
        "import sys,os,re,base64,json,httpx\n"
        "d=json.loads(base64.b64decode(sys.stdin.buffer.read()).decode('utf-8'))\n"
        "msg=d['text']; tok=(d.get('token') or os.environ.get('TELEGRAM_BOT_TOKEN','')).strip()\n"
        "ids=[int(x) for x in re.findall(r'-?\\d+', (os.environ.get('TELEGRAM_ALERT_CHAT_IDS') or os.environ.get('TELEGRAM_L2_ALLOWED_CHAT_IDS') or ''))]\n"
        "ok=False\n"
        "if tok and ids:\n"
        "    with httpx.Client(timeout=20.0) as c:\n"
        "        for cid in ids[:2]:\n"
        "            try:\n"
        "                r=c.post('https://api.telegram.org/bot'+tok+'/sendMessage', json={'chat_id':cid,'text':msg[:3900],'disable_web_page_preview':True})\n"
        "                if r.status_code==200 and r.json().get('ok') is True:\n"
        "                    ok=True\n"
        "                else:\n"
        "                    sys.stderr.write('TG_HTTP_'+str(r.status_code)+'\\n')\n"
        "            except Exception as e:\n"
        "                sys.stderr.write('TG_EXC_'+type(e).__name__+'\\n')\n"
        "else:\n"
        "    sys.stderr.write('TG_MISSING_TOKEN_OR_CHAT\\n')\n"
        "sys.exit(0 if ok else 3)\n"
    )
    b64_code = base64.b64encode(wrapper.encode("utf-8")).decode("ascii")
    payload_bytes = json.dumps({"token": token or "", "text": clean}, ensure_ascii=False).encode(
        "utf-8"
    )
    stdin_bytes = base64.b64encode(payload_bytes)
    remote_py_cmd = f"import base64;exec(base64.b64decode('{b64_code}').decode('utf-8'))"
    base = [
        *ssh_command_prefix(vps_ip),
        "sudo -n docker exec -i investing-app-1 python -c " + _shquote_sq(remote_py_cmd),
    ]
    try:
        p = subprocess.run(  # noqa: S603 - fixed docker exec argv via OpenSSH
            base, input=stdin_bytes, capture_output=True, timeout=45, check=False
        )
        if p.returncode == 0:
            return True
        err_raw = (p.stderr or b"").decode("utf-8", "replace")
        logger.warning(
            "Fallback Telegram via VPS returned rc=%s: %s",
            p.returncode,
            mask_secrets(err_raw, [token])[:200],
        )
        return False
    except Exception as exc:
        logger.warning("Fallback Telegram via VPS failed (%s)", type(exc).__name__)
        return False


def _shquote_sq(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Scheduled headless Kimi analysis runner")
    p.add_argument("--kind", choices=["morning", "evening"], required=True)
    p.add_argument("--force", action="store_true", help="Ignore exchange working day guard")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Only check guard/paths/SSH readiness and write status JSON without running model",
    )
    p.add_argument(
        "--timeout-seconds", type=int, default=0, help="Override hard timeout of kimi -p"
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    now_utc = datetime.now(ZoneInfo("UTC"))
    now_msk = now_utc.astimezone(MSK)
    stamp = now_msk.strftime("%Y%m%d_%H%M%S")
    log_dir = JOB_DIR / "logs"
    prompt_dir = JOB_DIR / "prompts"
    log_dir.mkdir(parents=True, exist_ok=True)
    prompt_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{stamp}_{args.kind}.log"
    logger = build_logger(log_path)

    today = now_msk.date()
    is_td = is_moex_main_trading_day(today)

    status_file = JOB_DIR / f"last_{args.kind}_status.json"
    result: dict[str, object] = {
        "kind": args.kind,
        "date_msk": today.isoformat(),
        "started_msk": now_msk.isoformat(),
        "is_exchange_trading_day": is_td,
        "dry_run": args.dry_run,
        "log_file": str(log_path),
    }

    def save_status(extra: dict[str, object]) -> None:
        result.update(extra)
        status_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    if not is_td and not args.force:
        logger.info("Skipped: %s is not MOEX trading day", today)
        save_status({"status": "SKIPPED_NOT_TRADING_DAY", "exit_code": 0})
        print(json.dumps(result, ensure_ascii=False))
        return 0

    dotenv = read_dotenv_simple(ROOT / ".env")
    vps_ip = read_vps_ip()
    kimi_exe = find_kimi_exe()
    template_path = ROOT / "config" / "kimi_jobs" / f"{args.kind}_prompt_ru.md"

    if kimi_exe is None:
        save_status({"status": "KIMI_EXE_NOT_FOUND", "exit_code": 3})
        logger.error("kimi.exe not found")
        return 3
    if not template_path.is_file():
        save_status({"status": "PROMPT_FILE_MISSING", "exit_code": 3})
        return 3

    max_wait = 180 if args.kind == "morning" else 60
    ready_ok, ready_info = check_vps_ready(vps_ip, max_wait, logger)
    if args.dry_run:
        save_status(
            {
                "status": "DRY_RUN_OK"
                if ready_ok and kimi_exe.is_file()
                else "DRY_RUN_VPS_UNREACHABLE",
                "exit_code": 0 if ready_ok else 4,
                "kimi_exe": str(kimi_exe),
                "vps_ip": vps_ip,
                "vps_ready_info": ready_info,
            }
        )
        logger.info("Dry-run result: %s", result)
        return 0 if ready_ok else 4

    if not ready_ok:
        msg = (
            f"KIMI-АВТОРАЗБОР ({'утро' if args.kind == 'morning' else 'вечер'}) {today.isoformat()}\n"
            f"Не удалось достучаться до VPS ({vps_ip}) за {max_wait} с — разбор не выполнялся.\n"
            f"Последний ответ readyz: {ready_info[:300]}"
        )
        notify_telegram(msg, dotenv, vps_ip, logger)
        save_status({"status": "VPS_UNREACHABLE", "exit_code": 4, "vps_ready_info": ready_info})
        return 4

    budget_min = 6 if args.kind == "morning" else 7
    default_timeout = 480 if args.kind == "morning" else 540
    timeout_s = args.timeout_seconds if args.timeout_seconds > 0 else default_timeout

    raw_template = template_path.read_text(encoding="utf-8")
    vps_ip_file = Path.home() / "Desktop" / "MOEX_VPS_IP.txt"
    filled_prompt = (
        raw_template.replace("{{TODAY_MSK}}", today.isoformat())
        .replace("{{RUN_STARTED_MSK}}", now_msk.strftime("%Y-%m-%d %H:%M:%S МСК"))
        .replace("{{TIME_BUDGET_MINUTES}}", str(budget_min))
        .replace("{{REPO_ROOT}}", str(ROOT))
        .replace("{{VPS_IP_FILE_BASH}}", _git_bash_path(vps_ip_file))
    )
    filled_prompt_path = prompt_dir / f"{today.isoformat()}_{args.kind}_{stamp}.md"
    filled_prompt_path.write_text(filled_prompt, encoding="utf-8")

    out_path = log_dir / f"{stamp}_{args.kind}.stdout.txt"
    err_path = log_dir / f"{stamp}_{args.kind}.stderr.txt"
    t0 = time.monotonic()
    timed_out = False
    rc: int | None = None

    prompt_arg = filled_prompt[:28000]
    logger.info(
        "Starting headless Kimi (%s), prompt_chars=%s, timeout=%ss",
        kimi_exe,
        len(prompt_arg),
        timeout_s,
    )
    with out_path.open("wb") as out_f, err_path.open("wb") as err_f:
        proc = subprocess.Popen(  # noqa: S603 - fixed local kimi CLI argv
            [str(kimi_exe), "-p", prompt_arg],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=out_f,
            stderr=err_f,
        )
        try:
            rc = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            logger.error(
                "kimi timed out after %ss — killing process tree pid=%s", timeout_s, proc.pid
            )
            subprocess.run(  # noqa: S603 - taskkill fixed args for timed-out child process
                [
                    str(
                        Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
                        / "System32"
                        / "taskkill.exe"
                    ),
                    "/PID",
                    str(proc.pid),
                    "/T",
                    "/F",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=20)

    dt = time.monotonic() - t0
    stdout_text = (
        out_path.read_text(encoding="utf-8", errors="replace") if out_path.exists() else ""
    )
    stderr_text = (
        err_path.read_text(encoding="utf-8", errors="replace") if err_path.exists() else ""
    )

    if timed_out:
        status = "TIMED_OUT"
        exit_code = 5
    elif rc == 0:
        status = "OK"
        exit_code = 0
    else:
        status = f"KIMI_EXIT_{rc}"
        exit_code = 1

    clean_stdout = re.sub(r"^•\s*", "", stdout_text, flags=re.MULTILINE).strip()
    tail_for_tg = (
        clean_stdout[-3200:]
        if clean_stdout
        else mask_secrets(stderr_text[-1500:], [dotenv.get("TELEGRAM_BOT_TOKEN", "")])
    ).strip()
    header_ru = "утро" if args.kind == "morning" else "вечер"
    tg_text = (
        f"KIMI-АВТОРАЗБОР ({header_ru}) — {today.isoformat()}\n"
        f"Статус: {status} · время {dt:.0f} с (лимит {timeout_s} с)\n\n{tail_for_tg}"
    )
    tg_ok = notify_telegram(tg_text, dotenv, vps_ip, logger)

    save_status(
        {
            "status": status,
            "exit_code": exit_code,
            "duration_seconds": round(dt, 2),
            "kimi_return_code": rc,
            "telegram_notified": tg_ok,
            "stdout_file": str(out_path),
            "stderr_file": str(err_path),
            "prompt_file": str(filled_prompt_path),
        }
    )
    logger.info("Finished: status=%s dt=%.1fs tg=%s", status, dt, tg_ok)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
