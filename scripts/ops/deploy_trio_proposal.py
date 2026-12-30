#!/usr/bin/env python3
"""Explicit deployment procedure for an APPROVED_SANDBOX `param_change` proposal on VPS (trio sandbox).

Approval in the dashboard Inbox never changes trading by itself (by ADR-0024 design). This script is
the explicit deployment procedure that applies a human-approved parameter diff to live trio runtime:

  # Dry-run (no writes, no restarts, no journal writes):
  sudo -n python3 scripts/ops/deploy_trio_proposal.py --proposal-id <UUID>
  # Apply on VPS host:
  # - validates params against strict Pydantic params schema and computes exact config_sha256;
  # - validates full 3-strategy config inside app container;
  # - writes config/trio_runtime_params.json atomically (backup in data/runtime/trio_params_backups/);
  # - ensures moex-paper-window has read-only bind mount of this file;
  # - NEVER starts a stopped trading container on its own:
  #     * stopped container -> config staged for next start (docker start / timer 09:45 MSK), use
  #       --record-only after actual start to mark deployment in journal;
  #     * running container -> requires explicit --allow-running-restart, restarts, waits for clean
  #       pre-start reconcile (fresh trio_universe_prepared with deployed code_version), and ONLY THEN
  #       calls mark_deployed_db with the real config hash. On failure restores backup config/container.
  # Rollback to previous config file (same safety gates, appends trio_runtime_params_rollback audit):
  sudo -n python3 scripts/ops/deploy_trio_proposal.py --rollback --apply --allow-running-restart
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "config" / "trio_runtime_params.json"
BACKUP_DIR = ROOT / "data" / "runtime" / "trio_params_backups"
PW_CONTAINER = "moex-paper-window"
APP_CONTAINER = "investing-app-1"
DB_CONTAINER = "investing-db-1"
CONTAINER_CONFIG_TARGET = "/app/config/trio_runtime_params.json"

TRIO_IDS = (
    "trio_trend_pullback_5m_v1",
    "trio_donchian_rvol_5m_v1",
    "trio_bb_rsi_reversion_5m_v1",
)


class DeployToolError(RuntimeError):
    def __init__(self, code: str, message_ru: str) -> None:
        super().__init__(f"{code}: {message_ru}")
        self.code = code
        self.message_ru = message_ru


def _run(
    args: list[str],
    *,
    timeout: float = 90.0,
    stdin_bytes: bytes | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    p = subprocess.run(  # noqa: S603 - fixed argv list (docker CLI), no shell=True, args validated internally
        args, input=stdin_bytes, capture_output=True, timeout=timeout
    )
    if check and p.returncode != 0:
        raise DeployToolError(
            "SUBPROCESS_FAILED",
            f"{args[:4]} failed rc={p.returncode}: {p.stderr.decode('utf-8', 'replace')[-600:]}",
        )
    return p


def _worker(req: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
    p = _run(
        [
            "docker",
            "exec",
            "-i",
            APP_CONTAINER,
            "python",
            f"/app/scripts/ops/{Path(__file__).name}",
            "--worker",
        ],
        timeout=timeout,
        stdin_bytes=json.dumps(req).encode("utf-8"),
        check=True,
    )
    lines = [ln for ln in p.stdout.decode("utf-8", "replace").splitlines() if ln.strip()]
    if not lines:
        raise DeployToolError("WORKER_EMPTY_OUTPUT", "Worker вернул пустой stdout")
    res = json.loads(lines[-1])
    if not isinstance(res, dict):
        raise DeployToolError("WORKER_BAD_OUTPUT", "Worker вернул не-объект JSON")
    return res


def _psql_scalar(sql_text: str, extra_args: list[str] | None = None) -> str:
    env_names = (
        _run(
            [
                "docker",
                "exec",
                DB_CONTAINER,
                "sh",
                "-c",
                'printf "%s %s" "$POSTGRES_USER" "$POSTGRES_DB"',
            ]
        )
        .stdout.decode()
        .split()
    )
    p = _run(
        [
            "docker",
            "exec",
            "-i",
            DB_CONTAINER,
            "psql",
            "-U",
            env_names[0],
            "-d",
            env_names[1],
            "-At",
            *(extra_args or []),
            "-f",
            "-",
        ],
        timeout=30.0,
        stdin_bytes=sql_text.encode("utf-8"),
    )
    return p.stdout.decode("utf-8", "replace").strip()


def _inspect_pw() -> dict[str, Any]:
    raw = _run(["docker", "inspect", PW_CONTAINER]).stdout.decode("utf-8")
    data = json.loads(raw)
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise DeployToolError("INSPECT_BAD_JSON", "Неожиданный формат docker inspect")
    out: dict[str, Any] = data[0]
    return out


def _has_config_bind(ins: dict[str, Any]) -> bool:
    target_src = str(CONFIG_PATH.resolve())
    for m in ins.get("Mounts") or []:
        if m.get("Destination") == CONTAINER_CONFIG_TARGET and m.get("Type") == "bind":
            return Path(str(m.get("Source"))).resolve() == Path(target_src) and not bool(
                m.get("RW", True)
            )
    return False


def _build_pw_create_args(ins: dict[str, Any], name: str) -> list[str]:
    cfg = ins["Config"]
    hc = ins["HostConfig"]
    args = ["docker", "create", "--name", name]
    if cfg.get("User"):
        args += ["--user", cfg["User"]]
    if cfg.get("WorkingDir"):
        args += ["--workdir", cfg["WorkingDir"]]
    if cfg.get("Entrypoint"):
        args += ["--entrypoint", cfg["Entrypoint"][0]]
    for e in cfg.get("Env") or []:
        args += ["--env", e]
    for k, v in (cfg.get("Labels") or {}).items():
        if not str(k).startswith("com.docker.compose."):
            args += ["--label", f"{k}={v}"]
    for cap in hc.get("CapDrop") or []:
        args += ["--cap-drop", cap]
    for cap in hc.get("CapAdd") or []:
        args += ["--cap-add", cap]
    for so in hc.get("SecurityOpt") or []:
        args += ["--security-opt", so]
    if hc.get("ReadonlyRootfs"):
        args += ["--read-only"]
    if hc.get("Tmpfs"):
        for k, v in hc["Tmpfs"].items():
            args += ["--tmpfs", f"{k}:{v}" if v else k]
    seen_target: set[str] = set()
    for m in ins.get("Mounts") or []:
        dst = m.get("Destination")
        if not dst or dst == CONTAINER_CONFIG_TARGET or dst in seen_target:
            continue
        seen_target.add(dst)
        if m.get("Type") == "bind":
            ro = "" if m.get("RW", True) else ",readonly"
            args += ["--mount", f"type=bind,source={m['Source']},target={dst}{ro}"]
        elif m.get("Type") == "volume":
            args += ["--mount", f"type=volume,source={m['Name']},target={dst}"]
    args += [
        "--mount",
        f"type=bind,source={CONFIG_PATH.resolve()},target={CONTAINER_CONFIG_TARGET},readonly",
    ]
    rp = (hc.get("RestartPolicy") or {}).get("Name") or ""
    if rp and rp != "no":
        args += ["--restart", rp]
    nets = list((ins.get("NetworkSettings", {}).get("Networks") or {}).keys())
    if nets:
        args += ["--network", nets[0]]
    old_id = str(ins.get("Id") or "")
    for _nname, nd in (ins.get("NetworkSettings", {}).get("Networks") or {}).items():
        for al in nd.get("Aliases") or []:
            if al and al != old_id[:12]:
                args += ["--network-alias", al]
    hcp = cfg.get("Healthcheck") or {}
    t = hcp.get("Test") or []
    if t:
        if t[0] == "CMD-SHELL":
            args += ["--health-cmd", t[1]]
        elif t[0] == "CMD":
            args += ["--health-cmd", " ".join(t[1:])]
        if hcp.get("Interval"):
            args += ["--health-interval", f"{hcp['Interval'] // 1000000}ms"]
        if hcp.get("Timeout"):
            args += ["--health-timeout", f"{hcp['Timeout'] // 1000000}ms"]
        if hcp.get("StartPeriod"):
            args += ["--health-start-period", f"{hcp['StartPeriod'] // 1000000}ms"]
        if hcp.get("Retries"):
            args += ["--health-retries", str(hcp["Retries"])]
    args += [str(cfg["Image"])]
    args += list(cfg.get("Cmd") or [])
    return args


def _write_config_atomic(new_cfg: dict[str, Any]) -> Path | None:
    backup_file: Path | None = None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    if CONFIG_PATH.is_file():
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup_file = BACKUP_DIR / f"trio_runtime_params_{ts}.json"
        shutil.copy2(CONFIG_PATH, backup_file)
        backup_file.chmod(0o644)
    tmp_path = CONFIG_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(new_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.chmod(0o644)
    tmp_path.replace(CONFIG_PATH)
    return backup_file


def _wait_prepared_code_version(
    strategy_id: str, code_version: str, after_iso: str, timeout_s: float = 120.0
) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        st = (
            _run(
                [
                    "docker",
                    "inspect",
                    PW_CONTAINER,
                    "--format",
                    "{{.State.Status}} {{.State.Running}}",
                ],
                check=False,
            )
            .stdout.decode()
            .strip()
        )
        if st != "running true":
            return False
        sql = (
            "SELECT count(*) FROM audit_log WHERE event_type = 'trio_universe_prepared'"
            " AND occurred_at > :'ts'::timestamptz"
            " AND payload->'runtime_strategies'->:'sid'->>'code_version' = :'cv';"
        )
        cnt = _psql_scalar(
            sql, ["-v", f"ts={after_iso}", "-v", f"sid={strategy_id}", "-v", f"cv={code_version}"]
        )
        if cnt == "1":
            return True
        time.sleep(3.0)
    return False


def _latest_prepared_cv(strategy_id: str) -> str:
    sql = (
        "SELECT payload->'runtime_strategies'->:'sid'->>'code_version' FROM audit_log"
        " WHERE event_type = 'trio_universe_prepared' ORDER BY occurred_at DESC LIMIT 1;"
    )
    return _psql_scalar(sql, ["-v", f"sid={strategy_id}"])


def _recreate_pw_with_mount(ins: dict[str, Any], was_running: bool) -> str:
    ts = datetime.now(UTC).strftime("%H%M%S")
    bname = f"moex-paper-window-pre-paramdeploy-backup-{ts}"
    if was_running:
        _run(["docker", "stop", "--timeout", "20", PW_CONTAINER], timeout=40)
    _run(["docker", "rename", PW_CONTAINER, bname])
    p_c = _run(_build_pw_create_args(ins, PW_CONTAINER), check=False)
    if p_c.returncode != 0:
        _run(["docker", "rename", bname, PW_CONTAINER])
        if was_running:
            _run(["docker", "start", PW_CONTAINER], check=False)
        raise DeployToolError("PW_CREATE_FAILED", p_c.stderr.decode("utf-8", "replace")[-500:])
    if was_running:
        p_s = _run(["docker", "start", PW_CONTAINER], check=False, timeout=30)
        if p_s.returncode != 0:
            _run(["docker", "rm", "-f", PW_CONTAINER], check=False)
            _run(["docker", "rename", bname, PW_CONTAINER], check=False)
            _run(["docker", "start", PW_CONTAINER], check=False)
            raise DeployToolError("PW_START_FAILED", p_s.stderr.decode("utf-8", "replace")[-500:])
    return bname


def _apply_config_flow(
    new_cfg: dict[str, Any],
    sid: str,
    target_cv: str,
    allow_restart: bool,
    meta_on_success: dict[str, Any] | None,
) -> dict[str, Any]:
    ins = _inspect_pw()
    was_running = bool(ins["State"]["Running"])
    need_mount_fix = not _has_config_bind(ins)

    if was_running and not allow_restart:
        return {
            "ok": True,
            "status": "validated_pending_restart_flag",
            "written": False,
            "message_ru": (
                "Параметры и весь конфиг проверены. Торговый контейнер сейчас РАБОТАЕТ — он не остановлен и конфиг не изменён. "
                "Для применения с перезапуском повторите с --apply --allow-running-restart (вне сессии или по явному решению). "
                "Чтобы записать только на диск для следующего штатного старта, сначала мягко остановите окно штатно."
            ),
        }

    started_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")
    backup_file = _write_config_atomic(new_cfg)
    recreated_from_backup: str | None = None

    try:
        if need_mount_fix:
            recreated_from_backup = _recreate_pw_with_mount(ins, was_running=was_running)
        if was_running:
            if not need_mount_fix:
                _run(["docker", "restart", "--time", "20", PW_CONTAINER], timeout=50)
            ok = _wait_prepared_code_version(sid, target_cv, started_iso, timeout_s=130.0)
            if not ok:
                raise DeployToolError(
                    "POST_RESTART_VERIFY_FAILED",
                    "Контейнер после перезапуска не подтвердил чистый pre-start reconcile с новым code_version в отведённое время — выполняю откат.",
                )
            if meta_on_success is not None:
                w = _worker({"op": "mark_deployed", **meta_on_success})
                if not w.get("ok"):
                    raise DeployToolError(
                        str(w.get("code") or "MARK_DEPLOYED_FAILED"), str(w.get("message_ru") or w)
                    )
            return {
                "ok": True,
                "status": "deployed_and_recorded"
                if meta_on_success is not None
                else "restored_and_running",
                "backup_file": str(backup_file) if backup_file else None,
            }
        return {
            "ok": True,
            "status": "staged_for_next_start",
            "written": True,
            "container_running": False,
            "deployed_marked": False,
            "backup_file": str(backup_file) if backup_file else None,
            "message_ru": (
                "Конфиг проверен, записан на диск и подготовлен в контейнере moex-paper-window. "
                "Контейнер был остановлен и НЕ запускался принудительно. Конфиг применится при следующем старте "
                "(таймер 09:45 МСК или ручной docker start). После фактического старта вызовите этот скрипт с --record-only, "
                "чтобы подтвердить факт внедрения в журнале."
            ),
        }
    except Exception:
        if backup_file is not None and backup_file.is_file():
            shutil.copy2(backup_file, CONFIG_PATH)
        else:
            CONFIG_PATH.unlink(missing_ok=True)
        if was_running and recreated_from_backup is not None:
            _run(["docker", "rm", "-f", PW_CONTAINER], check=False)
            _run(["docker", "rename", recreated_from_backup, PW_CONTAINER], check=False)
            _run(["docker", "start", PW_CONTAINER], check=False)
        elif was_running:
            _run(["docker", "restart", "--time", "20", PW_CONTAINER], check=False)
        raise


def _worker_main() -> int:
    from sqlalchemy import create_engine

    from moex_agent.core.audit_store import append_audit_sqlalchemy
    from moex_agent.research.change_journal import (
        load_journal_events_sync,
        mark_deployed_db,
        reduce_journal_events,
    )
    from moex_agent.runtime.trio_config import (
        TrioRuntimeConfigError,
        build_trio_strategy_with_runtime,
        parse_trio_runtime_config,
        plan_param_change_from_proposal,
    )

    req = json.loads(sys.stdin.read())
    op = str(req.get("op") or "")
    try:
        if op == "validate_config":
            cfg = parse_trio_runtime_config(req["config"])
            preview = {sid: build_trio_strategy_with_runtime(sid, cfg)[1] for sid in cfg.strategies}
            print(json.dumps({"ok": True, "preview": preview}, ensure_ascii=True))
            return 0

        engine = create_engine(os.environ["DATABASE_URL"])
        if op == "plan":
            now = datetime.now(UTC)
            with engine.connect() as conn:
                events = load_journal_events_sync(conn)
            state = reduce_journal_events(events, now)
            pr = next(
                (p for p in state["proposals"] if p["proposal_id"] == req["proposal_id"]), None
            )
            if pr is None:
                raise TrioRuntimeConfigError(
                    "PROPOSAL_NOT_FOUND", "Заявка с таким proposal_id не найдена"
                )
            plan = plan_param_change_from_proposal(pr)
            print(json.dumps({"ok": True, "plan": plan}, ensure_ascii=True, default=str))
            return 0

        if op == "mark_deployed":
            pr = mark_deployed_db(
                engine,
                proposal_id=str(req["proposal_id"]),
                deployed_version_id=str(req["deployed_version_id"]),
                config_sha256=str(req["config_sha256"]),
                deployment_mode="SANDBOX",
                actor="operator:deploy-procedure-script",
                trace_id=f"deploy-script-{int(datetime.now(UTC).timestamp())}",
            )
            print(json.dumps({"ok": True, "is_deployed": pr.get("is_deployed")}, ensure_ascii=True))
            return 0

        if op == "record_rollback":
            now = datetime.now(UTC)
            with engine.begin() as conn:
                append_audit_sqlalchemy(
                    conn,
                    event_type="trio_runtime_params_rollback",
                    actor="operator:deploy-procedure-script",
                    trace_id=f"trio-rollback-{int(now.timestamp())}",
                    payload={
                        "restored_backup_file": req["backup_file"],
                        "restored_code_versions": req["restored_code_versions"],
                        "reason": req.get("reason")
                        or "operator explicit rollback via deploy_trio_proposal.py",
                    },
                    occurred_at=now,
                )
            print(json.dumps({"ok": True}, ensure_ascii=True))
            return 0

        raise TrioRuntimeConfigError("WORKER_UNKNOWN_OP", f"Неизвестная операция worker: {op}")
    except Exception as exc:
        code = getattr(exc, "code", type(exc).__name__)
        msg = getattr(exc, "message_ru", str(exc))[:600]
        print(
            json.dumps({"ok": False, "code": str(code), "message_ru": str(msg)}, ensure_ascii=True)
        )
        return 0


def _baseline_cfg() -> dict[str, Any]:
    return {
        "schema": "trio_runtime_params_v1",
        "strategies": {sid: {"code_version": "sandbox-trio-v2", "params": {}} for sid in TRIO_IDS},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--worker", action="store_true", help="internal container worker mode (reads JSON stdin)"
    )
    parser.add_argument("--proposal-id", default=None)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--record-only", action="store_true")
    parser.add_argument("--rollback", action="store_true")
    parser.add_argument("--backup-file", default=None)
    parser.add_argument("--allow-running-restart", action="store_true")
    parser.add_argument("--reason", default="operator approved rollback")
    args = parser.parse_args(argv)

    if args.worker:
        return _worker_main()

    try:
        if args.rollback:
            if args.backup_file:
                bfile = Path(args.backup_file)
            else:
                BACKUP_DIR.mkdir(parents=True, exist_ok=True)
                candidates = sorted(BACKUP_DIR.glob("trio_runtime_params_*.json"))
                if not candidates:
                    raise DeployToolError(
                        "NO_BACKUP_FOUND", "Нет файлов бэкапа в " + str(BACKUP_DIR)
                    )
                bfile = candidates[-1]
            if not bfile.is_file():
                raise DeployToolError("BACKUP_FILE_MISSING", f"Файл бэкапа не найден: {bfile}")
            cfg = json.loads(bfile.read_text(encoding="utf-8"))
            wv = _worker({"op": "validate_config", "config": cfg})
            if not wv.get("ok"):
                raise DeployToolError("BACKUP_INVALID", str(wv.get("message_ru")))
            preview = wv["preview"]
            if not args.apply:
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "dry_run": True,
                            "action": "rollback",
                            "backup_file": str(bfile),
                            "preview": preview,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0
            if not args.allow_running_restart:
                ins = _inspect_pw()
                if ins["State"]["Running"]:
                    raise DeployToolError(
                        "ROLLBACK_NEEDS_RESTART_FLAG",
                        "Контейнер работает — для отката с перезапуском добавьте --allow-running-restart.",
                    )
            sid_probe = TRIO_IDS[0]
            res = _apply_config_flow(
                cfg,
                sid=sid_probe,
                target_cv=str(preview[sid_probe]["code_version"]),
                allow_restart=True,
                meta_on_success=None,
            )
            if res["status"] == "restored_and_running":
                wr = _worker(
                    {
                        "op": "record_rollback",
                        "backup_file": str(bfile),
                        "restored_code_versions": {s: preview[s]["code_version"] for s in TRIO_IDS},
                        "reason": args.reason,
                    }
                )
                res["rollback_audit_written"] = bool(wr.get("ok"))
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if not args.proposal_id:
            raise DeployToolError("PROPOSAL_ID_REQUIRED", "Укажите --proposal-id или --rollback")
        wp = _worker({"op": "plan", "proposal_id": args.proposal_id})
        if not wp.get("ok"):
            raise DeployToolError(
                str(wp.get("code") or "PLAN_FAILED"), str(wp.get("message_ru") or "")
            )
        plan = wp["plan"]
        cfg = (
            json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if CONFIG_PATH.is_file()
            else _baseline_cfg()
        )
        cfg.setdefault("strategies", {})
        cfg["strategies"][plan["strategy_id"]] = {
            "code_version": plan["code_version"],
            "params": plan["diff"],
        }
        wv = _worker({"op": "validate_config", "config": cfg})
        if not wv.get("ok"):
            raise DeployToolError("NEW_CONFIG_INVALID", str(wv.get("message_ru")))

        if args.record_only:
            running = (
                _run(["docker", "inspect", PW_CONTAINER, "--format", "{{.State.Running}}"])
                .stdout.decode()
                .strip()
                == "true"
            )
            live_cv = _latest_prepared_cv(plan["strategy_id"])
            if not running or live_cv != plan["code_version"]:
                raise DeployToolError(
                    "LIVE_VERSION_MISMATCH",
                    f"Контейнер работает={running}, live code_version={live_cv!r}, ожидается {plan['code_version']!r} — запись факта внедрения отклонена",
                )
            wm = _worker(
                {
                    "op": "mark_deployed",
                    "proposal_id": plan["proposal_id"],
                    "deployed_version_id": plan["code_version"],
                    "config_sha256": plan["config_sha256"],
                }
            )
            if not wm.get("ok"):
                raise DeployToolError(str(wm.get("code")), str(wm.get("message_ru")))
            print(
                json.dumps(
                    {
                        "ok": True,
                        "status": "marked_deployed_after_verified_start",
                        "proposal_id": plan["proposal_id"],
                        "code_version": plan["code_version"],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if not args.apply:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dry_run": True,
                        "plan": plan,
                        "validated_config_preview": wv["preview"],
                        "hint_ru": "Применение: добавьте --apply (для работающего окна также --allow-running-restart).",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        res = _apply_config_flow(
            cfg,
            sid=plan["strategy_id"],
            target_cv=plan["code_version"],
            allow_restart=bool(args.allow_running_restart),
            meta_on_success={
                "proposal_id": plan["proposal_id"],
                "deployed_version_id": plan["code_version"],
                "config_sha256": plan["config_sha256"],
            },
        )
        print(json.dumps({"plan": plan, **res}, ensure_ascii=False, indent=2, default=str))
        return 0
    except DeployToolError as exc:
        print(
            json.dumps(
                {"ok": False, "code": exc.code, "message_ru": exc.message_ru}, ensure_ascii=False
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
