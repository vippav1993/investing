"""QuantResearchAgent static AST policy for code proposed by LLM (pure, never executes code).

Defense-in-depth FIRST layer (before the trusted external Docker sandbox runner):
- Whitelist of root module imports (no os/sys/socket/subprocess/ctypes/pathlib/shutil/importlib/etc.).
- No relative imports (`from . import ...`).
- No calls to exec/eval/__import__/compile/open/input/breakpoint by bare name.
- No dunder names or attributes at all (`__class__`, `__subclasses__`, `__globals__` blocked wholesale).
- No dangerous attribute names (system/popen/spawn/exec*/fork/kill etc.).

The PRIMARY containment layer is the external single-use Docker container runner in
`moex_agent.research.sandbox_runner` (`--network=none --read-only --cap-drop=ALL` etc.), which never
falls back to executing candidate code in the trading process.
"""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

_DEFAULT_ALLOWED_IMPORTS = frozenset(
    {
        "math",
        "statistics",
        "decimal",
        "fractions",
        "json",
        "csv",
        "collections",
        "itertools",
        "functools",
        "datetime",
        "hashlib",
        "pyarrow",
        "duckdb",
    }
)

_FORBIDDEN_BARE_CALLS = frozenset(
    {
        "exec",
        "eval",
        "__import__",
        "compile",
        "open",
        "input",
        "breakpoint",
        "exit",
        "quit",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
    }
)

_FORBIDDEN_ATTRS = frozenset(
    {
        "system",
        "popen",
        "popen2",
        "popen3",
        "Popen",
        "check_call",
        "check_output",
        "getoutput",
        "getstatusoutput",
        "spawnl",
        "spawnv",
        "spawnve",
        "execv",
        "execve",
        "execvp",
        "fork",
        "kill",
        "unlink",
        "remove",
        "rmtree",
        "mkdir",
        "makedirs",
        "chmod",
        "chown",
        "environ",
        "getenv",
        "putenv",
        "connect",
        "socket",
        "urlopen",
        "request",
        "subprocess",
        "load_module",
        "spec_from_file_location",
    }
)


class SandboxPolicyError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class SandboxScriptPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed_import_roots: frozenset[str] = _DEFAULT_ALLOWED_IMPORTS
    max_code_bytes: int = Field(default=131_072, ge=1024, le=2_000_000)


@dataclass(frozen=True, slots=True)
class ValidatedSandboxCode:
    code: str
    byte_size: int


def validate_sandbox_script_ast(
    code: str, *, policy: SandboxScriptPolicy | None = None
) -> ValidatedSandboxCode:
    pol = policy if policy is not None else SandboxScriptPolicy()
    if not isinstance(code, str) or not code.strip():
        raise SandboxPolicyError("SANDBOX_CODE_EMPTY")
    raw_bytes = code.encode("utf-8")
    if len(raw_bytes) > pol.max_code_bytes:
        raise SandboxPolicyError("SANDBOX_CODE_TOO_LARGE", f"{len(raw_bytes)} bytes")

    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        raise SandboxPolicyError("SANDBOX_CODE_SYNTAX_ERROR") from exc

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in pol.allowed_import_roots:
                    raise SandboxPolicyError("SANDBOX_IMPORT_FORBIDDEN", root)
        elif isinstance(node, ast.ImportFrom):
            if int(node.level or 0) > 0:
                raise SandboxPolicyError("SANDBOX_RELATIVE_IMPORT_FORBIDDEN")
            mod = node.module or ""
            root = mod.split(".")[0] if mod else ""
            if root not in pol.allowed_import_roots:
                raise SandboxPolicyError("SANDBOX_IMPORT_FORBIDDEN", root or "<empty>")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in _FORBIDDEN_BARE_CALLS:
                raise SandboxPolicyError("SANDBOX_CALL_FORBIDDEN", node.func.id)
        elif isinstance(node, ast.Name):
            if node.id.startswith("__"):
                raise SandboxPolicyError("SANDBOX_DUNDER_FORBIDDEN", node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name.startswith("__"):
                raise SandboxPolicyError("SANDBOX_DUNDER_FORBIDDEN", node.name)
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__"):
                raise SandboxPolicyError("SANDBOX_DUNDER_FORBIDDEN", node.attr)
            if node.attr in _FORBIDDEN_ATTRS:
                raise SandboxPolicyError("SANDBOX_ATTR_FORBIDDEN", node.attr)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.startswith("__")
        ):
            raise SandboxPolicyError("SANDBOX_DUNDER_FORBIDDEN", node.value)

    return ValidatedSandboxCode(code=code, byte_size=len(raw_bytes))


def build_quant_research_prompt(
    *,
    hypothesis: str,
    dataset_columns: Sequence[str],
    max_rows_hint: int = 200_000,
) -> list[dict[str, str]]:
    system_prompt = (
        "Ты QuantResearchAgent. Напиши один самодостаточный Python-скрипт для проверки гипотезы на "
        "уже смонтированном файле /input/dataset.parquet (доступен только на чтение). Скрипт НЕ должен "
        "использовать сеть, подпроцессы, чтение переменных окружения, файлы вне /input/dataset.parquet, "
        "exec/eval/__import__ или dunder-атрибуты. Разрешённые импорты: math, statistics, decimal, "
        "fractions, json, csv, collections, itertools, functools, datetime, hashlib, pyarrow, duckdb. "
        "Используй pyarrow.parquet.read_table('/input/dataset.parquet') для чтения данных. "
        "В конце скрипт ОБЯЗАН вывести в stdout РОВНО ОДИН JSON-объект (одной строкой через print(json.dumps(...))) "
        "с числовыми метриками результата и без отладочного текста до/после него. Верни ТОЛЬКО код скрипта "
        "без markdown-ограждений."
    )
    user_text = (
        f"Гипотеза:\n{hypothesis}\n\n"
        f"Колонки Parquet: {list(dataset_columns)}\n"
        f"Ориентировочный верхний размер строк: {max_rows_hint}. "
        f"Полный объём чтения не превышай разумного для памяти 512 МБ (читай только нужные колонки)."
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_text},
    ]
