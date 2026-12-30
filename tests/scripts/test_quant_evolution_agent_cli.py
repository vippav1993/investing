from __future__ import annotations

import io
import json

from moex_agent.research.change_journal import ProposalJournalError
from scripts import quant_evolution_agent_cli as cli


def test_propose_cli_error_is_machine_readable_json_without_traceback(monkeypatch, capsys) -> None:
    class _DummyEngine:
        def dispose(self) -> None:
            return None

    def fake_create_engine(url: str, **kw):
        return _DummyEngine()

    def fake_create_proposal_db(*args, **kw):
        raise ProposalJournalError(
            "CHANGE_BUDGET_DAILY_LIMIT", "Превышен дневной лимит параметров", 409
        )

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@localhost/db")
    monkeypatch.setattr(cli, "create_engine", fake_create_engine)
    monkeypatch.setattr(cli, "create_proposal_db", fake_create_proposal_db)
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(
                {
                    "kind": "param_change",
                    "target_strategy_id": "s1",
                    "title": "t",
                    "diff": {"a": 1},
                    "rationale": "rationale",
                    "risk_note": "risk",
                }
            )
        ),
    )

    rc = cli.main(["propose", "--stdin"])
    assert rc == 2
    err = capsys.readouterr().err
    parsed = json.loads(err.strip())
    assert parsed == {
        "ok": False,
        "code": "CHANGE_BUDGET_DAILY_LIMIT",
        "message_ru": "Превышен дневной лимит параметров",
    }
    assert "Traceback" not in err


def test_propose_cli_success_returns_confirmed_summary(monkeypatch, capsys) -> None:
    class _DummyEngine:
        def dispose(self) -> None:
            return None

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@localhost/db")
    monkeypatch.setattr(cli, "create_engine", lambda *a, **k: _DummyEngine())

    def ok_create(engine, **kw):
        assert kw["source"] == "AGENT_API" and kw["actor"] == "quant-agent:v3"
        assert kw["kind"] == "weight_change"
        return {
            "proposal_id": "11111111-2222-3333-4444-555555555555",
            "status": "PENDING",
            "proposed_version_id": "sandbox-trio-v1-c12345678",
            "expires_at": "2026-12-30T18:00:00+00:00",
        }

    monkeypatch.setattr(cli, "create_proposal_db", ok_create)
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(
                {
                    "kind": "weight_change",
                    "target_strategy_id": "portfolio-trio",
                    "title": "weights",
                    "diff": {"weights": [0.4, 0.3, 0.3]},
                    "rationale": "rationale",
                    "risk_note": "risk",
                }
            )
        ),
    )
    rc = cli.main(["propose", "--stdin"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out.strip())
    assert (
        out["ok"] is True and out["status"] == "PENDING" and out["applied_to_live_trading"] is False
    )


def test_paper_window_guard_boundaries() -> None:
    from datetime import UTC, datetime

    from scripts.run_trio_backtest import is_paper_trading_window_msk

    # 09:39 MSK = 06:39 UTC (not yet); 09:40 MSK = 06:40 UTC (inside); 19:15 MSK = 16:15 UTC (inside); 19:16 MSK (after)
    assert is_paper_trading_window_msk(datetime(2026, 12, 30, 6, 39, tzinfo=UTC)) is False
    assert is_paper_trading_window_msk(datetime(2026, 12, 30, 6, 40, tzinfo=UTC)) is True
    assert is_paper_trading_window_msk(datetime(2026, 12, 30, 16, 15, tzinfo=UTC)) is True
    assert is_paper_trading_window_msk(datetime(2026, 12, 30, 16, 16, tzinfo=UTC)) is False
    # Saturday is weekend -> guard does not block weekend batch runs
    assert is_paper_trading_window_msk(datetime(2027, 1, 2, 10, 0, tzinfo=UTC)) is False


def test_cli_real_subprocess_main_entrypoint_without_db_url() -> None:
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    p = subprocess.run(
        [sys.executable, str(root / "scripts" / "quant_evolution_agent_cli.py"), "context"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert p.returncode == 2
    err = json.loads(p.stderr.strip().splitlines()[-1])
    assert err == {"ok": False, "error": "DATABASE_URL not set"}
    assert "Traceback" not in p.stderr


def test_cli_context_default_out_goes_to_system_tempdir(monkeypatch, tmp_path, capsys) -> None:
    import tempfile
    from pathlib import Path

    class _DummyEngine:
        def dispose(self) -> None:
            return None

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@localhost/db")
    monkeypatch.setattr(cli, "create_engine", lambda *a, **k: _DummyEngine())
    monkeypatch.setattr(cli, "build_agent_context", lambda engine: {"ok": True, "briefing": 1})
    rc = cli.main(["context"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out.strip())
    expected = Path(tempfile.gettempdir()) / "quant_context_latest.json"
    assert Path(out["path"]) == expected
    assert expected.read_text(encoding="utf-8").startswith("{")
    expected.unlink(missing_ok=True)
