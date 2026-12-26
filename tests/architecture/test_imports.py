from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from moex_agent.execution.paper import PaperExecutionAdapter

SRC = Path(__file__).resolve().parents[2] / "src" / "moex_agent"


def _imports_of_file(path: Path) -> tuple[set[str], set[str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            modules.add(mod)
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    return modules, names


@pytest.mark.parametrize("pkg", ["strategies", "risk", "oms"])
def test_domain_packages_do_not_import_backtest_or_broker_or_adapters(pkg: str) -> None:
    pkg_dir = SRC / pkg
    for py_file in pkg_dir.rglob("*.py"):
        modules, _ = _imports_of_file(py_file)
        for m in modules:
            assert not m.startswith("moex_agent.backtest"), f"{py_file} imports {m}"
            assert not m.startswith("moex_agent.brokers"), f"{py_file} imports {m}"
            assert not m.startswith("moex_agent.execution"), f"{py_file} imports {m}"


def test_agents_cannot_reach_order_intent_or_trading_or_risk() -> None:
    forbidden_mods = (
        "moex_agent.oms",
        "moex_agent.execution",
        "moex_agent.brokers",
        "moex_agent.risk",
        "moex_agent.core.messages",
        "moex_agent.backtest",
    )
    for py_file in (SRC / "agents").rglob("*.py"):
        modules, names = _imports_of_file(py_file)
        for m in modules:
            for fm in forbidden_mods:
                assert not m.startswith(fm), f"{py_file} forbidden import {m}"
        assert "OrderIntent" not in names
        assert "PostOrder" not in names
        assert "submit_order" not in names


def test_paper_adapter_has_no_broker_client_import_and_no_token() -> None:
    modules, names = _imports_of_file(SRC / "execution" / "paper.py")
    for m in modules:
        assert not m.startswith("moex_agent.brokers"), m
        assert not m.startswith("grpc"), m
        assert not m.startswith("tinkoff"), m
    assert "token" not in names
    assert "api_token" not in names

    sig = inspect.signature(PaperExecutionAdapter.__init__)
    params = set(sig.parameters)
    assert params == {"self", "quote_matching_enabled"}
    for py_file in (SRC / "execution").glob("paper*.py"):
        _, names = _imports_of_file(py_file)
        assert "token" not in names and "password" not in names


def test_no_empty_pass_stubs_in_domain_modules() -> None:
    for sub in ("risk", "oms", "core", "execution", "agents"):
        for py_file in (SRC / sub).rglob("*.py"):
            text = py_file.read_text(encoding="utf-8")
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                assert stripped != "pass", f"Empty pass statement in {py_file}: {line}"


def test_no_exec_or_eval_in_src() -> None:
    """Spec §5: exec/eval in main process are forbidden (code sandbox is separate Docker)."""
    for py_file in SRC.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in ("exec", "eval"), (
                    f"Forbidden {node.func.id} in {py_file}"
                )


@pytest.mark.parametrize("pkg", ["strategies", "risk", "oms"])
def test_domain_packages_have_no_uuid4_random_or_wall_clock(pkg: str) -> None:
    pkg_dir = SRC / pkg
    for py_file in pkg_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("uuid4", "now", "today")
            ):
                raise AssertionError(f"{py_file}: forbidden nondeterministic call {node.func.attr}")
            if isinstance(node, ast.Name) and node.id in ("uuid4", "random"):
                raise AssertionError(f"{py_file}: forbidden identifier {node.id}")


def test_backtest_entrypoint_registers_trial_and_has_no_manual_n_trials() -> None:
    runner_path = SRC / "backtest" / "runner.py"
    text = runner_path.read_text(encoding="utf-8")
    assert "run_registered_experiment" in text
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith(
            "_"
        ):
            names = [
                arg.arg for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
            ]
            assert "n_trials" not in names


def test_risk_decision_and_signal_public_api() -> None:
    from moex_agent.core.signal import Signal

    assert Signal.model_config.get("extra") == "forbid"
