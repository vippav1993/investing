from __future__ import annotations

import argparse
import importlib.metadata
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROTO_DIR = ROOT / "third_party" / "investapi" / "proto"
GOOGLEAPIS_DIR = ROOT / "third_party" / "googleapis"
OUT_DIR = ROOT / "src" / "moex_agent" / "brokers" / "tinvest" / "gen"
WORK_DIR = ROOT / ".tools" / "proto-generator"


def _grpc_tools_include() -> Path:
    import grpc_tools

    return Path(grpc_tools.__file__).resolve().parent / "_proto"


def _rewrite_imports(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    text = re.sub(
        r"^from google\.api import field_behavior_pb2 as (\w+)$",
        r"from . import field_behavior_pb2 as \1",
        text,
        flags=re.MULTILINE,
    )
    text = re.sub(
        r"^import google\.api\.field_behavior_pb2 as (\w+)$",
        r"from . import field_behavior_pb2 as \1",
        text,
        flags=re.MULTILINE,
    )
    text = re.sub(
        r"^import ([a-z_]+)_pb2 as (\w+)$",
        r"from . import \1_pb2 as \2",
        text,
        flags=re.MULTILINE,
    )
    path.write_text(text, encoding="utf-8", newline="\n")


def generate() -> dict[str, bytes]:
    import grpc_tools

    del grpc_tools
    if WORK_DIR.exists():
        shutil.rmtree(WORK_DIR)
    (WORK_DIR / "local").mkdir(parents=True)
    (WORK_DIR / "google").mkdir(parents=True)
    proto_files = sorted(PROTO_DIR.glob("*.proto"))
    google_proto = GOOGLEAPIS_DIR / "google" / "api" / "field_behavior.proto"
    command = [
        sys.executable,
        "-m",
        "grpc_tools.protoc",
        f"-I{PROTO_DIR}",
        f"-I{GOOGLEAPIS_DIR}",
        f"-I{_grpc_tools_include()}",
        f"--python_out={WORK_DIR / 'local'}",
        f"--pyi_out={WORK_DIR / 'local'}",
        f"--grpc_python_out={WORK_DIR / 'local'}",
        *(str(p) for p in proto_files),
    ]
    subprocess.run(command, cwd=ROOT, check=True)  # noqa: S603
    google_command = [
        sys.executable,
        "-m",
        "grpc_tools.protoc",
        f"-I{GOOGLEAPIS_DIR}",
        f"-I{_grpc_tools_include()}",
        f"--python_out={WORK_DIR / 'google'}",
        f"--pyi_out={WORK_DIR / 'google'}",
        str(google_proto),
    ]
    subprocess.run(google_command, cwd=ROOT, check=True)  # noqa: S603

    generated: dict[str, bytes] = {}
    for source in sorted((WORK_DIR / "local").glob("*")):
        if source.suffix not in (".py", ".pyi"):
            continue
        _rewrite_imports(source)
        generated[source.name] = source.read_bytes()
    for name in ("field_behavior_pb2.py", "field_behavior_pb2.pyi"):
        field_source = WORK_DIR / "google" / "google" / "api" / name
        _rewrite_imports(field_source)
        generated[name] = field_source.read_bytes()
    shutil.rmtree(WORK_DIR)

    provenance = {
        "investapi": json.loads(
            (ROOT / "third_party" / "investapi" / "PROVENANCE.json").read_text(encoding="utf-8")
        ),
        "googleapis_field_behavior_commit": _google_commit(),
        "grpcio_tools_version": importlib.metadata.version("grpcio-tools"),
        "files": sorted(generated),
    }
    generated["provenance.json"] = (
        json.dumps(provenance, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    generated["__init__.py"] = b'"""Generated T-Invest protobuf modules. Do not edit by hand."""\n'
    generated["py.typed"] = b""
    return generated


def _lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _google_commit() -> str:
    text = (GOOGLEAPIS_DIR / "PROVENANCE.txt").read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.startswith("Commit: "):
            return line.removeprefix("Commit: ").strip()
    raise RuntimeError("Googleapis commit missing from PROVENANCE.txt")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    generated = generate()
    expected_names = set(generated)
    existing_names = {p.name for p in OUT_DIR.iterdir()} if OUT_DIR.exists() else set()
    stale = {
        name
        for name in existing_names
        if name.endswith((".py", ".pyi", ".json")) and name not in expected_names
    }
    if args.check:
        same = all(
            (OUT_DIR / name).exists() and _lf((OUT_DIR / name).read_bytes()) == _lf(content)
            for name, content in generated.items()
        )
        if not same or stale:
            print(
                "Generated T-Invest stubs differ; run python scripts/generate_tinvest_proto.py",
                file=sys.stderr,
            )
            return 1
        print("Generated T-Invest stubs match pinned sources")
        return 0

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name in stale:
        (OUT_DIR / name).unlink()
    for name, content in generated.items():
        (OUT_DIR / name).write_bytes(content)
    print(f"Wrote {len(generated)} generated files to {OUT_DIR.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
