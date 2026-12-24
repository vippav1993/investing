"""Assert 100% line AND branch coverage for required Phase 0 DoD modules from coverage JSON."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REQUIRED_MODULES = (
    "src/moex_agent/core/signal.py",
    "src/moex_agent/oms/state_machine.py",
)


def main() -> int:
    cov_json = Path(sys.argv[1] if len(sys.argv) > 1 else "coverage.json")
    data = json.loads(cov_json.read_text(encoding="utf-8"))
    files = {k.replace("\\", "/"): v for k, v in data["files"].items()}
    failed = False
    for req in REQUIRED_MODULES:
        matches = [
            v for k, v in files.items() if k.endswith(req) or k.endswith(req.replace("/", "\\"))
        ]
        if not matches:
            print(f"FAIL: module {req} missing from coverage report")
            failed = True
            continue
        summary = matches[0]["summary"]
        missing_lines = summary["missing_lines"]
        missing_branches = summary["missing_branches"]
        print(
            f"{req}: lines {summary['covered_lines']}/{summary['num_statements']} "
            f"branches {summary['covered_branches']}/{summary['num_branches']} "
            f"missing_lines={summary['missing_lines']} missing_branches={summary['missing_branches']}"
        )
        if missing_lines != 0 or missing_branches != 0:
            print(
                f"FAIL: {req} does not have 100% branch coverage (missing lines list: {matches[0].get('missing_lines')})"
            )
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
