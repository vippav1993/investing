"""Trusted external Docker sandbox runner for `QuantResearchAgent` code (outside `agents`).

Containment contract (ADR-0007 §5, THREAT_MODEL T-07):
- Candidate Python code is NEVER executed in the host/trading process and NEVER via `exec`/`eval`.
- Two pre-execution gates run BEFORE calling Docker:
  1. Static AST whitelist check (`validate_sandbox_script_ast`).
  2. Independent `validate_sandbox_argv` audit of the exact Docker argv built by `build_sandbox_argv`.
- Container flags: `--network=none --read-only --tmpfs <container-tmpfs>` with `noexec,nosuid`,
  `--cap-drop=ALL --security-opt=no-new-privileges --user 10001:10001`, bounded `--cpus`, equal
  `--memory` and `--memory-swap`, `--pids-limit=128`, and ONE read-only bind mount of the validated
  `.parquet` dataset at `/input/dataset.parquet:ro`. NO env vars are passed into the container (no
  `-e`/`--env` at all), NO `docker.sock` mount, NO `--privileged`/`--network=host`/`--pid=host`.
- Code is fed via stdin (`docker run -i` keeps container stdin open) to `python -I -B -` (isolated mode:
  ignores PYTHONPATH/env Python settings).
- Docker CLI subprocess runs with `shell=False` (fixed argv list, no shell interpolation), minimal
  host env (`PATH` + `HOME` only — needed solely to locate Docker CLI; NOT passed into container) and
  wall-clock timeout. On timeout container is explicitly `docker kill` + `docker rm -f` cleaned and
  `SandboxTimeoutError` raised. Unavailable Docker raises `SandboxUnavailableError` — NEVER fallback.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from moex_agent.agents.quant_research import (
    SandboxScriptPolicy,
    validate_sandbox_script_ast,
)

logger = logging.getLogger(__name__)

DEFAULT_SANDBOX_IMAGE = "moex-research-sandbox:phase2"
_CONTAINER_TMPFS_SPEC = "/tmp:rw,noexec,nosuid,size=64m"  # noqa: S108 - Linux container-internal tmpfs mount spec (noexec,nosuid,64m cap)
_CONTAINER_WORKDIR = "/tmp"  # noqa: S108 - Linux container-internal working directory inside tmpfs
_DOCKER_CLI_HOME = "/tmp"  # noqa: S108 - HOME env value for short-lived host docker CLI process, creates no files
_CONTAINER_DATASET_MOUNT = "/input/dataset.parquet:ro"

FORBIDDEN_ARGV_TOKENS = (
    "--privileged",
    "--network=host",
    "--pid=host",
    "--ipc=host",
    "--uts=host",
    "docker.sock",
    "cap-add",
    "seccomp=unconfined",
    "--device",
    "--group-add",
)


class SandboxRunnerError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class SandboxUnavailableError(SandboxRunnerError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(code, message)


class SandboxTimeoutError(SandboxRunnerError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(code, message)


class SandboxInputError(SandboxRunnerError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(code, message)


class SandboxSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dataset_parquet_path: str = Field(min_length=1, max_length=1024)
    timeout_seconds: float = Field(default=30.0, ge=2.0, le=120.0)
    cpus: float = Field(default=1.0, gt=0.0, le=2.0)
    memory_mb: int = Field(default=512, ge=128, le=1024)
    max_output_bytes: int = Field(default=65_536, ge=1024, le=1_048_576)
    image: str = Field(default=DEFAULT_SANDBOX_IMAGE, min_length=3, max_length=256)


@dataclass(frozen=True, slots=True)
class SandboxRunResult:
    ok: bool
    exit_code: int
    output_json: dict[str, Any] | None
    error_code: str | None
    stderr_tail: str
    stdout_bytes: int
    duration_ms: float
    argv_safety_verified: bool


def build_sandbox_argv(
    *,
    resolved_dataset: str,
    image: str,
    cpus: float,
    memory_mb: int,
    container_name: str,
    docker_bin: str = "docker",
) -> list[str]:
    if "\n" in resolved_dataset or "\r" in resolved_dataset or "docker.sock" in resolved_dataset:
        raise SandboxInputError("DATASET_PATH_FORBIDDEN")
    volume_spec = f"{resolved_dataset}:{_CONTAINER_DATASET_MOUNT}"
    mem = f"{int(memory_mb)}m"
    return [
        docker_bin,
        "run",
        "-i",
        "--rm",
        "--name",
        container_name,
        "--network=none",
        "--read-only",
        "--tmpfs",
        _CONTAINER_TMPFS_SPEC,
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user",
        "10001:10001",
        "--cpus",
        format(float(cpus), ".2f"),
        "--memory",
        mem,
        "--memory-swap",
        mem,
        "--pids-limit",
        "128",
        "--workdir",
        _CONTAINER_WORKDIR,
        "-v",
        volume_spec,
        image,
        "python",
        "-I",
        "-B",
        "-",
    ]


def _single_option_value(argv: list[str], flag: str) -> str | None:
    values: list[str] = []
    for i, token in enumerate(argv):
        if token == flag:
            if i + 1 >= len(argv):
                return None
            values.append(argv[i + 1])
        elif token.startswith(f"{flag}="):
            values.append(token.split("=", 1)[1])
    return values[0] if len(values) == 1 else None


def validate_sandbox_argv(argv: list[str]) -> bool:
    if not argv or len(argv) < 20:
        raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "argv too short or empty")
    for arg_item in argv:
        if any(bad in arg_item for bad in FORBIDDEN_ARGV_TOKENS):
            raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "Forbidden token in argv")
        if arg_item.startswith("-e"):
            raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "No -e environment flags allowed")
        if arg_item.startswith("--env"):
            raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "No --env flags allowed")
        if arg_item.startswith("--network") and arg_item != "--network=none":
            raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "Only --network=none is permitted")
        if arg_item.startswith("--read-only") and arg_item != "--read-only":
            raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "Only boolean --read-only is permitted")
        if arg_item.startswith("--volume") and arg_item != "--volume":
            raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "No compact --volume= form permitted")
        if arg_item.startswith("-v") and arg_item != "-v":
            raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "No compact -vPATH form permitted")
    if "--network=none" not in argv or "--read-only" not in argv:
        raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "Missing network=none or read-only")
    if "-i" not in argv or argv.index("-i") > len(argv) - 6:
        raise SandboxRunnerError(
            "SANDBOX_ARGV_UNSAFE", "Interactive -i required so code reaches container stdin"
        )
    if argv.count("-v") != 1 or "--volume" in argv:
        raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "Exactly one -v mount required")

    vol = _single_option_value(argv, "-v")
    if vol is None or not vol.endswith(f":{_CONTAINER_DATASET_MOUNT}"):
        raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "Volume must be read-only dataset.parquet")

    mem = _single_option_value(argv, "--memory")
    mem_swap = _single_option_value(argv, "--memory-swap")
    if not mem or mem != mem_swap:
        raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "--memory and --memory-swap must match")

    if _single_option_value(argv, "--user") != "10001:10001":
        raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "Non-root --user 10001:10001 required")
    if _single_option_value(argv, "--cap-drop") != "ALL":
        raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "--cap-drop ALL required")
    if _single_option_value(argv, "--security-opt") != "no-new-privileges":
        raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "no-new-privileges required")
    if _single_option_value(argv, "--tmpfs") != _CONTAINER_TMPFS_SPEC:
        raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "Expected bounded noexec tmpfs")
    if _single_option_value(argv, "--pids-limit") != "128":
        raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "Expected pids-limit 128")
    if argv[-4:] != ["python", "-I", "-B", "-"]:
        raise SandboxRunnerError("SANDBOX_ARGV_UNSAFE", "Entry command must be python -I -B -")
    return True


def _clean_docker_cli_env() -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", os.defpath), "HOME": _DOCKER_CLI_HOME}


class DockerSandboxRunner:
    def __init__(
        self,
        *,
        policy: SandboxScriptPolicy | None = None,
        docker_bin: str = "docker",
        image: str = DEFAULT_SANDBOX_IMAGE,
        run_subprocess: Callable[..., subprocess.CompletedProcess[bytes]] | None = None,
        check_daemon: bool = True,
    ) -> None:
        if " " in docker_bin or "\n" in docker_bin:
            raise ValueError("docker_bin must be a single binary path/name")
        self.policy = policy if policy is not None else SandboxScriptPolicy()
        self.docker_bin = docker_bin
        self.image = image
        self._run_subprocess = run_subprocess
        self.check_daemon = bool(check_daemon)

    def _exec(
        self, argv: list[str], *, code_bytes: bytes | None, timeout_s: float
    ) -> subprocess.CompletedProcess[bytes]:
        if self._run_subprocess is not None:
            return self._run_subprocess(
                argv,
                input=code_bytes,
                capture_output=True,
                timeout=timeout_s,
                env=_clean_docker_cli_env(),
                check=False,
            )
        return subprocess.run(  # noqa: S603 - fixed argv list built internally, shell=False, no user shell input
            argv,
            input=code_bytes,
            capture_output=True,
            timeout=timeout_s,
            env=_clean_docker_cli_env(),
            check=False,
        )

    def _assert_daemon_available(self) -> None:
        if not self.check_daemon:
            return
        try:
            proc = self._exec(
                [self.docker_bin, "version", "--format", "{{.Server.Version}}"],
                code_bytes=None,
                timeout_s=10.0,
            )
        except Exception as exc:
            raise SandboxUnavailableError("DOCKER_DAEMON_UNAVAILABLE", type(exc).__name__) from None
        if proc.returncode != 0:
            raise SandboxUnavailableError("DOCKER_DAEMON_UNAVAILABLE", f"rc={proc.returncode}")

    def run(self, code: str, spec: SandboxSpec) -> SandboxRunResult:
        mono_start = time.monotonic()
        validated = validate_sandbox_script_ast(code, policy=self.policy)
        ds_path = Path(spec.dataset_parquet_path).resolve()
        if not ds_path.is_file() or ds_path.suffix.lower() != ".parquet":
            raise SandboxInputError(
                "DATASET_PARQUET_INVALID", "Dataset file must be an existing .parquet file"
            )

        self._assert_daemon_available()
        container_name = f"moex-sbx-{uuid.uuid4().hex[:12]}"
        argv = build_sandbox_argv(
            resolved_dataset=str(ds_path),
            image=spec.image or self.image,
            cpus=spec.cpus,
            memory_mb=spec.memory_mb,
            container_name=container_name,
            docker_bin=self.docker_bin,
        )
        validate_sandbox_argv(argv)

        try:
            proc = self._exec(
                argv,
                code_bytes=validated.code.encode("utf-8"),
                timeout_s=spec.timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            for c_argv in (
                [self.docker_bin, "kill", container_name],
                [self.docker_bin, "rm", "-f", container_name],
            ):
                try:
                    self._exec(c_argv, code_bytes=None, timeout_s=10.0)
                except Exception as exc:
                    logger.warning(
                        "Sandbox container cleanup command failed (%s)", type(exc).__name__
                    )
            raise SandboxTimeoutError("SANDBOX_TIMEOUT_CONTAINER_KILLED", container_name) from None

        dur_ms = max(0.0, (time.monotonic() - mono_start) * 1000.0)
        stdout_b = bytes(proc.stdout or b"")
        stderr_b = bytes(proc.stderr or b"")
        stderr_tail = stderr_b.decode("utf-8", errors="replace")[-500:]

        if len(stdout_b) > spec.max_output_bytes:
            return SandboxRunResult(
                ok=False,
                exit_code=int(proc.returncode),
                output_json=None,
                error_code="SANDBOX_OUTPUT_TOO_LARGE",
                stderr_tail="",
                stdout_bytes=len(stdout_b),
                duration_ms=dur_ms,
                argv_safety_verified=True,
            )
        if int(proc.returncode) != 0:
            return SandboxRunResult(
                ok=False,
                exit_code=int(proc.returncode),
                output_json=None,
                error_code=f"SANDBOX_SCRIPT_EXIT_{int(proc.returncode)}",
                stderr_tail=stderr_tail,
                stdout_bytes=len(stdout_b),
                duration_ms=dur_ms,
                argv_safety_verified=True,
            )
        try:
            parsed = json.loads(stdout_b.decode("utf-8").strip())
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = None
        if not isinstance(parsed, dict):
            return SandboxRunResult(
                ok=False,
                exit_code=int(proc.returncode),
                output_json=None,
                error_code="SANDBOX_OUTPUT_NOT_JSON_OBJECT",
                stderr_tail=stderr_tail,
                stdout_bytes=len(stdout_b),
                duration_ms=dur_ms,
                argv_safety_verified=True,
            )
        return SandboxRunResult(
            ok=True,
            exit_code=0,
            output_json=parsed,
            error_code=None,
            stderr_tail="",
            stdout_bytes=len(stdout_b),
            duration_ms=dur_ms,
            argv_safety_verified=True,
        )
