"""Reproducible local verification runner for Phase 0 DoD (runs real tools and prints outputs)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENV_SCRIPTS = ROOT / ".venv" / ("Scripts" if sys.platform == "win32" else "bin")


def tool(name: str) -> str:
    exe = VENV_SCRIPTS / (f"{name}.exe" if sys.platform == "win32" else name)
    return str(exe) if exe.exists() else name


def run(label: str, cmd: list[str], extra_env: dict[str, str] | None = None) -> None:
    print(f"\n=== {label} ===\n$ {' '.join(cmd)}", flush=True)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(cmd, cwd=ROOT, env=env)  # noqa: S603 - fixed local tool list, no user input
    if proc.returncode != 0:
        raise SystemExit(f"FAILED ({proc.returncode}): {label}")


def main() -> None:
    run("ruff check", [tool("ruff"), "check", "src", "scripts", "tests", "migrations/env.py"])
    run(
        "ruff format --check",
        [tool("ruff"), "format", "--check", "src", "scripts", "tests", "migrations/env.py"],
    )
    run(
        "mypy --strict (risk/oms/core)",
        [
            tool("mypy"),
            "--strict",
            "src/moex_agent/risk",
            "src/moex_agent/oms",
            "src/moex_agent/core",
        ],
    )
    run("mypy (full src/scripts)", [tool("mypy"), "src/moex_agent", "scripts"])
    run("import-linter", [tool("lint-imports"), "pyproject.toml"])
    run(
        "pytest (live PostgreSQL integration, Hypothesis ci=10000 examples, coverage)",
        [
            tool("pytest"),
            "-p",
            "no:cacheprovider",
            "--cov=moex_agent",
            "--cov-branch",
            "--cov-report=json",
            "--cov-report=term",
        ],
        extra_env={"MOEX_REQUIRE_DB": "1", "HYPOTHESIS_PROFILE": "ci"},
    )
    run(
        "coverage 100% branch check on Signal & OMS FSM",
        [sys.executable, "scripts/check_module_coverage.py", "coverage.json"],
    )


if __name__ == "__main__":
    main()
