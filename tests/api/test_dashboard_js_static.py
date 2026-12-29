from __future__ import annotations

import re
from pathlib import Path

import pytest

STATIC_DIR = Path(__file__).resolve().parents[2] / "src" / "moex_agent" / "api" / "static"


def _strip_js_literals_and_comments(src: str) -> str:
    out: list[str] = []
    i, n = 0, len(src)
    prev_sig = ""
    while i < n:
        ch = src[i]
        if ch in ('"', "'", "`"):
            q = ch
            out.append('""')
            i += 1
            while i < n:
                if src[i] == "\\":
                    i += 2
                    continue
                if src[i] == q:
                    i += 1
                    break
                i += 1
            prev_sig = '"'
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            while i < n and src[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if ch == "/" and (prev_sig == "" or prev_sig in "(=[:,!&|?{;+"):
            out.append(" ")
            i += 1
            in_class = False
            while i < n:
                c = src[i]
                if c == "\\":
                    i += 2
                    continue
                if c == "[":
                    in_class = True
                elif c == "]":
                    in_class = False
                elif c == "/" and not in_class:
                    i += 1
                    break
                i += 1
            while i < n and src[i].isalpha():
                i += 1
            out.append(" ")
            prev_sig = "/"
            continue
        out.append(ch)
        if not ch.isspace():
            prev_sig = ch
        i += 1
    return "".join(out)


@pytest.mark.parametrize("js_name", ["dashboard.js", "boot.js", "quant_dashboard.js"])
def test_dashboard_js_has_no_forbidden_dom_or_storage_apis(js_name: str) -> None:
    js = (STATIC_DIR / js_name).read_text(encoding="utf-8")
    html = (STATIC_DIR / "dashboard.html").read_text(encoding="utf-8")
    for bad in ("innerHTML", "localStorage", "eval(", "insertAdjacentHTML", ".style."):
        assert bad not in js
    assert 'style="' not in html and "<script>" not in html


@pytest.mark.parametrize("js_name", ["dashboard.js", "boot.js", "quant_dashboard.js"])
def test_dashboard_js_called_helpers_and_dom_ids_exist(js_name: str) -> None:
    js = (STATIC_DIR / js_name).read_text(encoding="utf-8")
    html = (STATIC_DIR / "dashboard.html").read_text(encoding="utf-8")

    html_ids = set(re.findall(r'id="([^"]+)"', html))
    js_dynamic_ids = set(re.findall(r'\.id\s*=\s*"([^"]+)"', js))
    used_ids = set(re.findall(r'\$\("([^"]+)"\)', js))
    assert not (used_ids - html_ids - js_dynamic_ids), (
        f"missing DOM IDs: {sorted(used_ids - html_ids - js_dynamic_ids)}"
    )

    stripped = _strip_js_literals_and_comments(js)
    called = {m.group(1) for m in re.finditer(r"(?<![\.\w$])([A-Za-z_$][\w$]*)\s*\(", stripped)}
    declared_fn = {
        m.group(1) for m in re.finditer(r"\bfunction\s+([A-Za-z_$][\w$]*)\s*\(", stripped)
    }
    declared_var = {
        m.group(1) for m in re.finditer(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)", stripped)
    }
    params: set[str] = set()
    for m in re.finditer(
        r"(?:function\s*[A-Za-z_$][\w$]*\s*\(([^)]*)\)|\(([^)]*)\)\s*=>|([A-Za-z_$][\w$]*)\s*=>)",
        stripped,
    ):
        for grp in m.groups():
            if grp:
                params.update(re.findall(r"[A-Za-z_$][\w$]*", grp))

    known = {
        "if",
        "for",
        "while",
        "switch",
        "catch",
        "function",
        "return",
        "typeof",
        "new",
        "await",
        "do",
        "else",
        "void",
        "delete",
        "in",
        "of",
        "String",
        "Number",
        "Boolean",
        "BigInt",
        "Object",
        "Array",
        "Promise",
        "JSON",
        "Date",
        "Math",
        "Set",
        "Map",
        "Intl",
        "Error",
        "TypeError",
        "RegExp",
        "URL",
        "URLSearchParams",
        "Blob",
        "fetch",
        "parseInt",
        "parseFloat",
        "isNaN",
        "isFinite",
        "encodeURIComponent",
        "decodeURIComponent",
        "setTimeout",
        "clearTimeout",
        "setInterval",
        "clearInterval",
    }
    unknown = called - declared_fn - declared_var - params - known
    assert not unknown, f"undefined JS function calls: {sorted(unknown)}"
