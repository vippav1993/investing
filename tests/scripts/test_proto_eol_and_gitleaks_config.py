from __future__ import annotations

import tomllib
from pathlib import Path

from scripts.generate_tinvest_proto import _lf, _rewrite_imports


def test_lf_normalization_ignores_crlf_but_catches_content_diff() -> None:
    assert _lf(b"a\r\nb\r\n") == _lf(b"a\nb\n")
    assert _lf(b"a\r\nb\r\n") != _lf(b"a\nc\n")


ROOT = Path(__file__).resolve().parents[2]


def test_rewrite_imports_preserves_lf_on_lf_input(tmp_path: Path) -> None:
    p = tmp_path / "sample_pb2.py"
    p.write_bytes(
        b"import common_pb2 as common_pb2\nfrom google.api import field_behavior_pb2 as fb\n"
    )
    _rewrite_imports(p)
    raw = p.read_bytes()
    assert b"\r" not in raw
    assert (
        raw == b"from . import common_pb2 as common_pb2\nfrom . import field_behavior_pb2 as fb\n"
    )


def test_rewrite_imports_normalizes_crlf_to_lf(tmp_path: Path) -> None:
    p = tmp_path / "crlf_pb2_grpc.py"
    p.write_bytes(b"import orders_pb2 as orders__pb2\r\nimport marketdata_pb2 as md\r\n")
    _rewrite_imports(p)
    raw = p.read_bytes()
    assert b"\r" not in raw
    assert raw == b"from . import orders_pb2 as orders__pb2\nfrom . import marketdata_pb2 as md\n"


def test_gitleaks_config_extends_default_and_scopes_allowlists_narrowly() -> None:
    cfg = tomllib.loads((ROOT / ".gitleaks.toml").read_text(encoding="utf-8"))
    assert cfg["extend"]["useDefault"] is True
    allowlists = cfg["allowlists"]
    assert isinstance(allowlists, list) and len(allowlists) >= 3
    for entry in allowlists:
        assert entry["condition"] == "AND"
        assert entry["regexTarget"] == "line"
        assert len(entry["paths"]) == 1 and entry["paths"][0].startswith("^tests/")
        assert len(entry["regexes"]) == 1 and len(entry["regexes"][0]) >= 10
