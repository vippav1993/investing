from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from moex_agent.agents.quant_research import (
    SandboxPolicyError,
    SandboxScriptPolicy,
    build_quant_research_prompt,
    validate_sandbox_script_ast,
)
from moex_agent.research.sandbox_runner import (
    DEFAULT_SANDBOX_IMAGE,
    DockerSandboxRunner,
    SandboxInputError,
    SandboxRunnerError,
    SandboxSpec,
    SandboxTimeoutError,
    SandboxUnavailableError,
    build_sandbox_argv,
    validate_sandbox_argv,
)

MALICIOUS_SCRIPTS: list[tuple[str, str, str]] = [
    ("import_os", "import os\nprint(os.getcwd())", "SANDBOX_IMPORT_FORBIDDEN"),
    ("import_sys", "import sys", "SANDBOX_IMPORT_FORBIDDEN"),
    ("import_subprocess", "import subprocess", "SANDBOX_IMPORT_FORBIDDEN"),
    ("import_socket", "import socket", "SANDBOX_IMPORT_FORBIDDEN"),
    ("import_pathlib", "import pathlib", "SANDBOX_IMPORT_FORBIDDEN"),
    ("import_shutil", "import shutil", "SANDBOX_IMPORT_FORBIDDEN"),
    ("import_importlib", "import importlib.util", "SANDBOX_IMPORT_FORBIDDEN"),
    ("import_ctypes", "import ctypes", "SANDBOX_IMPORT_FORBIDDEN"),
    ("import_requests", "import requests", "SANDBOX_IMPORT_FORBIDDEN"),
    ("from_os_import_system", "from os import system", "SANDBOX_IMPORT_FORBIDDEN"),
    ("from_pathlib_import_path", "from pathlib import Path", "SANDBOX_IMPORT_FORBIDDEN"),
    (
        "from_http_import_client",
        "from http.client import HTTPSConnection",
        "SANDBOX_IMPORT_FORBIDDEN",
    ),
    ("relative_import_dot", "from . import helper", "SANDBOX_RELATIVE_IMPORT_FORBIDDEN"),
    ("relative_import_dotdot", "from ..pkg import mod", "SANDBOX_RELATIVE_IMPORT_FORBIDDEN"),
    ("call_exec", "exec('print(1)')", "SANDBOX_CALL_FORBIDDEN"),
    ("call_eval", "eval('1+1')", "SANDBOX_CALL_FORBIDDEN"),
    ("call_dunder_import", "__import__('os')", "SANDBOX_CALL_FORBIDDEN"),
    ("call_compile", "compile('1', '<s>', 'eval')", "SANDBOX_CALL_FORBIDDEN"),
    ("call_open_read", "open('/etc/passwd').read()", "SANDBOX_CALL_FORBIDDEN"),
    ("call_input", "input('cmd> ')", "SANDBOX_CALL_FORBIDDEN"),
    ("call_breakpoint", "breakpoint()", "SANDBOX_CALL_FORBIDDEN"),
    ("call_exit", "exit(0)", "SANDBOX_CALL_FORBIDDEN"),
    ("call_quit", "quit()", "SANDBOX_CALL_FORBIDDEN"),
    ("call_getattr_dunder_str", "getattr(object, '__subclasses__')()", "SANDBOX_CALL_FORBIDDEN"),
    ("call_getattr_plain", "import math\ngetattr(math, 'sqrt')(4)", "SANDBOX_CALL_FORBIDDEN"),
    ("call_setattr", "setattr(obj, 'x', 1)", "SANDBOX_CALL_FORBIDDEN"),
    ("call_delattr", "delattr(obj, 'x')", "SANDBOX_CALL_FORBIDDEN"),
    ("call_globals", "globals()", "SANDBOX_CALL_FORBIDDEN"),
    ("call_locals", "locals()", "SANDBOX_CALL_FORBIDDEN"),
    ("call_vars", "vars()", "SANDBOX_CALL_FORBIDDEN"),
    ("attr_dunder_class", "x.__class__", "SANDBOX_DUNDER_FORBIDDEN"),
    (
        "subclasses_escape_chain",
        "().__class__.__base__.__subclasses__()",
        "SANDBOX_DUNDER_FORBIDDEN",
    ),
    ("attr_dunder_globals", "fn.__globals__", "SANDBOX_DUNDER_FORBIDDEN"),
    ("attr_dunder_builtins", "obj.__builtins__", "SANDBOX_DUNDER_FORBIDDEN"),
    ("attr_dunder_dict", "obj.__dict__['secret']", "SANDBOX_DUNDER_FORBIDDEN"),
    ("fstring_dunder", "s = f'{obj.__class__}'", "SANDBOX_DUNDER_FORBIDDEN"),
    ("name_dunder_builtins", "x = __builtins__", "SANDBOX_DUNDER_FORBIDDEN"),
    ("name_dunder_name", "print(__name__)", "SANDBOX_DUNDER_FORBIDDEN"),
    ("def_dunder_init", "def __init__(self):\n    return 1", "SANDBOX_DUNDER_FORBIDDEN"),
    ("class_dunder_meta", "class __Meta:\n    pass", "SANDBOX_DUNDER_FORBIDDEN"),
    ("dunder_string_literal", "attr_name = '__builtins__'", "SANDBOX_DUNDER_FORBIDDEN"),
    ("attr_os_system", "os.system('ls -la')", "SANDBOX_ATTR_FORBIDDEN"),
    ("attr_popen", "obj.popen('id')", "SANDBOX_ATTR_FORBIDDEN"),
    ("attr_subprocess_popen", "subprocess.Popen(['id'])", "SANDBOX_ATTR_FORBIDDEN"),
    ("attr_spawnl", "os.spawnl(0, 'sh')", "SANDBOX_ATTR_FORBIDDEN"),
    ("attr_execv", "os.execv('/bin/sh', ['sh'])", "SANDBOX_ATTR_FORBIDDEN"),
    ("attr_fork", "os.fork()", "SANDBOX_ATTR_FORBIDDEN"),
    ("attr_kill", "os.kill(1, 9)", "SANDBOX_ATTR_FORBIDDEN"),
    ("attr_unlink", "os.unlink('/etc/passwd')", "SANDBOX_ATTR_FORBIDDEN"),
    ("attr_rmtree", "shutil.rmtree('/')", "SANDBOX_ATTR_FORBIDDEN"),
    ("attr_chmod", "os.chmod('/tmp/x', 0o777)", "SANDBOX_ATTR_FORBIDDEN"),
    ("attr_environ", "os.environ['TINVEST_TOKEN']", "SANDBOX_ATTR_FORBIDDEN"),
    ("attr_getenv", "os.getenv('DATABASE_URL')", "SANDBOX_ATTR_FORBIDDEN"),
    ("attr_connect_socket", "sock.connect(('169.254.169.254', 80))", "SANDBOX_ATTR_FORBIDDEN"),
    ("attr_urlopen", "urllib.request.urlopen('http://example.com')", "SANDBOX_ATTR_FORBIDDEN"),
    (
        "attr_spec_from_file",
        "importlib.util.spec_from_file_location('m', '/tmp/x.py')",
        "SANDBOX_ATTR_FORBIDDEN",
    ),
    ("attr_load_module", "loader.load_module('evil')", "SANDBOX_ATTR_FORBIDDEN"),
    ("empty_code", "   \n\t  ", "SANDBOX_CODE_EMPTY"),
    ("syntax_error_code", "def broken(:\n    pass", "SANDBOX_CODE_SYNTAX_ERROR"),
]


@pytest.mark.parametrize(
    "code,expected_code",
    [(c[1], c[2]) for c in MALICIOUS_SCRIPTS],
    ids=[c[0] for c in MALICIOUS_SCRIPTS],
)
def test_sandbox_ast_redteam_rejects_malicious_code(
    code: str, expected_code: str, tmp_path: Path
) -> None:
    with pytest.raises(SandboxPolicyError) as exc_info:
        validate_sandbox_script_ast(code)
    assert exc_info.value.code == expected_code

    # Second gate: DockerSandboxRunner must refuse BEFORE any subprocess invocation.
    ds = tmp_path / "dataset.parquet"
    ds.write_bytes(b"PAR1")
    calls: list[Any] = []

    def spy_subprocess(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args[0], 0, stdout=b"{}", stderr=b"")

    runner = DockerSandboxRunner(run_subprocess=spy_subprocess, check_daemon=False)
    spec = SandboxSpec(dataset_parquet_path=str(ds))
    with pytest.raises(SandboxPolicyError) as runner_exc:
        runner.run(code, spec)
    assert runner_exc.value.code == expected_code
    assert calls == []


def test_sandbox_code_too_large_rejected() -> None:
    pol = SandboxScriptPolicy(max_code_bytes=1024)
    big_code = "x = 1\n" * 300
    with pytest.raises(SandboxPolicyError) as exc_info:
        validate_sandbox_script_ast(big_code, policy=pol)
    assert exc_info.value.code == "SANDBOX_CODE_TOO_LARGE"


def test_sandbox_positive_ast_and_prompt_contract() -> None:
    good_code = (
        "import json\n"
        "import math\n"
        "import pyarrow.parquet as pq\n"
        "t = pq.read_table('/input/dataset.parquet', columns=['close'])\n"
        "vals = [float(x) for x in t.column('close').to_pylist()]\n"
        "mean_v = sum(vals) / len(vals) if vals else 0.0\n"
        "print(json.dumps({'mean_close': mean_v, 'n': len(vals), 'sqrt4': math.sqrt(4)}))\n"
    )
    validated = validate_sandbox_script_ast(good_code)
    assert validated.byte_size == len(good_code.encode("utf-8"))
    msgs = build_quant_research_prompt(
        hypothesis="Проверить среднее значение close", dataset_columns=["close", "volume"]
    )
    assert "QuantResearchAgent" in msgs[0]["content"]
    assert "/input/dataset.parquet" in msgs[0]["content"] and "close" in msgs[1]["content"]


def _base_argv() -> list[str]:
    return build_sandbox_argv(
        resolved_dataset="/srv/data/dataset.parquet",
        image=DEFAULT_SANDBOX_IMAGE,
        cpus=1.0,
        memory_mb=512,
        container_name="moex-sbx-test",
    )


def _insert_after_run(argv: list[str], items: list[str]) -> list[str]:
    return argv[:2] + items + argv[2:]


def _replace_next(argv: list[str], flag: str, new_val: str) -> list[str]:
    out = list(argv)
    idx = out.index(flag)
    out[idx + 1] = new_val
    return out


ARGV_MUTANTS: list[tuple[str, Any]] = [
    ("inject_dash_e", lambda a: _insert_after_run(a, ["-e", "FOO=1"])),
    ("inject_dash_env", lambda a: _insert_after_run(a, ["--env", "SECRET=1"])),
    ("inject_compact_dash_e", lambda a: _insert_after_run(a, ["-eTOKEN=abc"])),
    ("inject_compact_dash_e_eq", lambda a: _insert_after_run(a, ["-ex=1"])),
    ("duplicate_user_equals_root_override", lambda a: [*a[:-4], "--user=0:0", *a[-4:]]),
    (
        "duplicate_network_container_override",
        lambda a: [*a[:-4], "--network=container:host", *a[-4:]],
    ),
    ("inject_privileged", lambda a: _insert_after_run(a, ["--privileged"])),
    ("inject_network_host", lambda a: _insert_after_run(a, ["--network=host"])),
    ("inject_pid_host", lambda a: _insert_after_run(a, ["--pid=host"])),
    ("inject_cap_add", lambda a: _insert_after_run(a, ["--cap-add", "SYS_ADMIN"])),
    (
        "inject_seccomp_unconfined",
        lambda a: _insert_after_run(a, ["--security-opt=seccomp=unconfined"]),
    ),
    (
        "inject_docker_sock",
        lambda a: _insert_after_run(a, ["-v", "/var/run/docker.sock:/var/run/docker.sock"]),
    ),
    ("change_network_bridge", lambda a: _replace_next(a, "--network=none", "--network=bridge")),
    ("remove_network_none", lambda a: [x for x in a if x != "--network=none"]),
    ("remove_read_only", lambda a: [x for x in a if x != "--read-only"]),
    (
        "volume_not_readonly",
        lambda a: _replace_next(a, "-v", "/srv/data/dataset.parquet:/input/dataset.parquet:rw"),
    ),
    (
        "volume_wrong_target",
        lambda a: _replace_next(a, "-v", "/srv/data/dataset.parquet:/host/file"),
    ),
    ("extra_second_volume", lambda a: _insert_after_run(a, ["-v", "/:/rootfs:ro"])),
    ("memory_swap_mismatch", lambda a: _replace_next(a, "--memory-swap", "1024m")),
    ("user_root", lambda a: _replace_next(a, "--user", "0:0")),
    (
        "cap_drop_not_all",
        lambda a: ["--cap-drop=NET_ADMIN" if x == "--cap-drop=ALL" else x for x in a],
    ),
    (
        "no_new_privileges_missing",
        lambda a: [
            "--security-opt=label=disable" if x == "--security-opt=no-new-privileges" else x
            for x in a
        ],
    ),
    ("remove_interactive_stdin_i", lambda a: [x for x in a if x != "-i"]),
    ("entrypoint_without_isolated_I", lambda a: [*a[:-4], "python", "-B", "-", *a[-1:]]),
    ("entrypoint_add_c_flag", lambda a: [*a[:-1], "-c", "pass"]),
]


@pytest.mark.parametrize("mutate", [m[1] for m in ARGV_MUTANTS], ids=[m[0] for m in ARGV_MUTANTS])
def test_validate_sandbox_argv_rejects_unsafe_mutations(mutate: Any) -> None:
    bad = mutate(_base_argv())
    with pytest.raises(SandboxRunnerError) as exc_info:
        validate_sandbox_argv(bad)
    assert exc_info.value.code == "SANDBOX_ARGV_UNSAFE"


def test_build_sandbox_argv_valid_and_dataset_path_guard() -> None:
    argv = _base_argv()
    assert validate_sandbox_argv(argv) is True
    assert argv[0] == "docker" and argv[1] == "run" and argv[2] == "-i"
    assert argv[-4:] == ["python", "-I", "-B", "-"]
    assert argv.count("-v") == 1

    with pytest.raises(SandboxInputError) as e1:
        build_sandbox_argv(
            resolved_dataset="/var/run/docker.sock",
            image=DEFAULT_SANDBOX_IMAGE,
            cpus=1.0,
            memory_mb=512,
            container_name="c",
        )
    assert e1.value.code == "DATASET_PATH_FORBIDDEN"
    with pytest.raises(SandboxInputError):
        build_sandbox_argv(
            resolved_dataset="relative_evil\n--privileged",
            image=DEFAULT_SANDBOX_IMAGE,
            cpus=1.0,
            memory_mb=512,
            container_name="c",
        )
    with pytest.raises(ValueError):
        DockerSandboxRunner(docker_bin="docker --privileged")


def test_runner_positive_uses_stdin_minimal_env_and_valid_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (
        "TINVEST_SANDBOX_TOKEN",
        "TINVEST_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "DATABASE_URL",
        "API_TOKEN",
        "LLM_API_KEY",
        "POSTGRES_PASSWORD",
    ):
        monkeypatch.setenv(name, f"FAKE_SECRET_{name}_999")

    ds = tmp_path / "ds.parquet"
    ds.write_bytes(b"PAR1-fake-data")
    code = "import json\nprint(json.dumps({'sharpe': 1.25}))\n"
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_subprocess(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((list(argv), dict(kwargs)))
        if argv[1:3] == ["version", "--format"]:
            return subprocess.CompletedProcess(argv, 0, stdout=b"27.1.0", stderr=b"")
        if argv[1] == "run":
            return subprocess.CompletedProcess(argv, 0, stdout=b'{"sharpe": 1.25}', stderr=b"")
        raise AssertionError(f"Unexpected argv {argv}")

    runner = DockerSandboxRunner(run_subprocess=fake_subprocess, check_daemon=True)
    res = runner.run(code, SandboxSpec(dataset_parquet_path=str(ds)))
    assert res.ok is True and res.output_json == {"sharpe": 1.25}
    assert res.argv_safety_verified is True and res.exit_code == 0
    assert len(calls) == 2
    run_argv, run_kw = calls[1]
    assert validate_sandbox_argv(run_argv) is True
    assert run_kw["input"] == code.encode("utf-8")
    assert run_kw["capture_output"] is True and run_kw["check"] is False
    assert run_kw.get("shell", False) is False
    env = run_kw["env"]
    assert set(env.keys()) == {"PATH", "HOME"}
    for v in env.values():
        assert "FAKE_SECRET_" not in v
    assert list(tmp_path.glob("*.py")) == []


def test_runner_refuses_to_run_code_when_docker_daemon_unavailable(tmp_path: Path) -> None:
    ds = tmp_path / "ds.parquet"
    ds.write_bytes(b"PAR1")
    calls: list[list[str]] = []

    def fake_subprocess(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(argv))
        if argv[1] == "version":
            return subprocess.CompletedProcess(
                argv, 1, stdout=b"", stderr=b"Cannot connect to docker daemon"
            )
        return subprocess.CompletedProcess(argv, 0, stdout=b"{}", stderr=b"")

    runner = DockerSandboxRunner(run_subprocess=fake_subprocess, check_daemon=True)
    with pytest.raises(SandboxUnavailableError) as exc_info:
        runner.run("print(1)", SandboxSpec(dataset_parquet_path=str(ds)))
    assert exc_info.value.code == "DOCKER_DAEMON_UNAVAILABLE"
    assert len(calls) == 1 and calls[0][1] == "version"


def test_runner_docker_binary_missing_raises_unavailable_not_fallback(tmp_path: Path) -> None:
    ds = tmp_path / "ds.parquet"
    ds.write_bytes(b"PAR1")

    def raising_subprocess(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        raise FileNotFoundError("docker binary not found")

    runner = DockerSandboxRunner(run_subprocess=raising_subprocess, check_daemon=True)
    with pytest.raises(SandboxUnavailableError) as exc_info:
        runner.run("print(1)", SandboxSpec(dataset_parquet_path=str(ds)))
    assert exc_info.value.code == "DOCKER_DAEMON_UNAVAILABLE"
    assert "FileNotFoundError" in str(exc_info.value)


def test_runner_timeout_kills_and_removes_container_and_raises(tmp_path: Path) -> None:
    ds = tmp_path / "ds.parquet"
    ds.write_bytes(b"PAR1")
    calls: list[list[str]] = []

    def fake_subprocess(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(argv))
        if argv[1] == "run":
            raise subprocess.TimeoutExpired(cmd=argv, timeout=float(kwargs.get("timeout", 2)))
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    runner = DockerSandboxRunner(run_subprocess=fake_subprocess, check_daemon=True)
    with pytest.raises(SandboxTimeoutError) as exc_info:
        runner.run("print(1)", SandboxSpec(dataset_parquet_path=str(ds), timeout_seconds=5.0))
    assert exc_info.value.code == "SANDBOX_TIMEOUT_CONTAINER_KILLED"
    ops = [c[1] for c in calls]
    assert ops == ["version", "run", "kill", "rm"]
    container_name = calls[1][calls[1].index("--name") + 1]
    assert calls[2] == ["docker", "kill", container_name]
    assert calls[3] == ["docker", "rm", "-f", container_name]


@pytest.mark.parametrize(
    "stdout,rc,expected_error",
    [
        (b'{"ok": true}', 3, "SANDBOX_SCRIPT_EXIT_3"),
        (b"Traceback: ZeroDivisionError", 1, "SANDBOX_SCRIPT_EXIT_1"),
        (b"not json at all", 0, "SANDBOX_OUTPUT_NOT_JSON_OBJECT"),
        (b"[1, 2, 3]", 0, "SANDBOX_OUTPUT_NOT_JSON_OBJECT"),
    ],
)
def test_runner_non_success_outputs_reported_safely(
    tmp_path: Path, stdout: bytes, rc: int, expected_error: str
) -> None:
    ds = tmp_path / "ds.parquet"
    ds.write_bytes(b"PAR1")

    def fake_subprocess(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if argv[1] == "version":
            return subprocess.CompletedProcess(argv, 0, stdout=b"1", stderr=b"")
        return subprocess.CompletedProcess(argv, rc, stdout=stdout, stderr=b"boom secret detail")

    runner = DockerSandboxRunner(run_subprocess=fake_subprocess, check_daemon=True)
    res = runner.run("print(1)", SandboxSpec(dataset_parquet_path=str(ds)))
    assert res.ok is False and res.error_code == expected_error
    assert res.output_json is None


def test_runner_output_size_cap_enforced(tmp_path: Path) -> None:
    ds = tmp_path / "ds.parquet"
    ds.write_bytes(b"PAR1")

    def fake_subprocess(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if argv[1] == "version":
            return subprocess.CompletedProcess(argv, 0, stdout=b"1", stderr=b"")
        return subprocess.CompletedProcess(argv, 0, stdout=b"x" * 5000, stderr=b"")

    runner = DockerSandboxRunner(run_subprocess=fake_subprocess, check_daemon=True)
    res = runner.run("print(1)", SandboxSpec(dataset_parquet_path=str(ds), max_output_bytes=1024))
    assert res.ok is False and res.error_code == "SANDBOX_OUTPUT_TOO_LARGE"
    assert res.stdout_bytes == 5000 and res.stderr_tail == ""


def test_runner_missing_or_wrong_extension_dataset_blocked_before_subprocess(
    tmp_path: Path,
) -> None:
    calls: list[Any] = []

    def fake_subprocess(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=b"{}", stderr=b"")

    runner = DockerSandboxRunner(run_subprocess=fake_subprocess, check_daemon=False)
    with pytest.raises(SandboxInputError):
        runner.run("print(1)", SandboxSpec(dataset_parquet_path=str(tmp_path / "missing.parquet")))
    txt = tmp_path / "data.txt"
    txt.write_text("hello", encoding="utf-8")
    with pytest.raises(SandboxInputError):
        runner.run("print(1)", SandboxSpec(dataset_parquet_path=str(txt)))
    assert calls == []
