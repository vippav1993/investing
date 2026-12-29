from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import scripts.run_trio_backtest as bt
import scripts.update_s0_shadow as s0

ROOT = Path(__file__).resolve().parents[2]


def test_update_s0_definitions_precede_main_guard() -> None:
    tree = ast.parse((ROOT / "scripts" / "update_s0_shadow.py").read_text(encoding="utf-8"))
    fn_ends = [n.end_lineno or n.lineno for n in tree.body if isinstance(n, ast.FunctionDef)]
    guards = [
        n.lineno
        for n in tree.body
        if isinstance(n, ast.If)
        and isinstance(n.test, ast.Compare)
        and isinstance(n.test.left, ast.Name)
        and n.test.left.id == "__name__"
    ]
    assert len(guards) == 1
    assert fn_ends and min(guards) > max(fn_ends)
    assert callable(s0._compact_state_for_storage)


def test_compact_s0_state_preserves_resume_fields_and_trims_history() -> None:
    st = {
        "last_start_ts": "2026-12-29T15:35:00+00:00",
        "cash": "999000.5",
        "positions": {"u1": {"qty_lots": 3}},
        "pending": {"u2": {"direction": "BUY"}},
        "last_prices": {"u1": "333.3"},
        "cycles": [{"cycle_id": f"c{i}"} for i in range(350)],
        "daily_nav": [[f"2026-10-{i:02d}", "1000000"] for i in range(1, 32)] * 4,
        "stats": {"entries_executed": 42},
        "params_echo": {"risk_per_trade_rub": "7500"},
    }
    out = s0._compact_state_for_storage(st)
    assert len(out["cycles"]) == 300
    assert out["cycles"][-1]["cycle_id"] == "c349"
    assert len(out["daily_nav"]) == 90
    for key in (
        "last_start_ts",
        "cash",
        "positions",
        "pending",
        "last_prices",
        "stats",
        "params_echo",
    ):
        assert out[key] == st[key]


def test_update_s0_real_main_entrypoint_no_nameerror(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    p = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "update_s0_shadow.py")],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    combined = (p.stdout or "") + (p.stderr or "")
    assert "DATABASE_URL is required" in combined
    assert "NameError" not in combined
    assert "Traceback" not in combined


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows

    def fetchall(self):
        return self._rows


class _FakeConn:
    def __init__(self, selected, start_date: datetime, end_date):
        self._selected = selected
        self._d0 = start_date.date()
        self._d1 = end_date

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def execute(self, stmt, params=None):
        sql = str(stmt)
        if "FROM instruments i" in sql:
            return _FakeResult(
                [{"ticker": tkr, "instrument_uid": f"uid-{tkr}"} for tkr, _uid in self._selected]
            )
        if "FROM instrument_params_history" in sql:
            return _FakeResult([(datetime(2025, 1, 1, tzinfo=UTC), 10)])
        if "FROM session_intervals" in sql:
            rows = []
            cur = self._d0
            while cur <= self._d1:
                if cur.weekday() < 5:
                    rows.append(
                        (
                            cur,
                            datetime(cur.year, cur.month, cur.day, 7, 0, tzinfo=UTC),
                            datetime(cur.year, cur.month, cur.day, 7, 30, tzinfo=UTC),
                        )
                    )
                cur += timedelta(days=1)
            return _FakeResult(rows)
        raise AssertionError(f"Unexpected SQL: {sql[:120]}")


class _FakeEngine:
    def __init__(self, selected, now_msk_date, date_to):
        self._selected = selected
        self._now_msk_date = now_msk_date
        self._date_to = date_to

    def connect(self):
        return _FakeConn(self._selected, datetime(2025, 1, 1, tzinfo=UTC), self._date_to)


def _install_fake_iss(monkeypatch: pytest.MonkeyPatch, state: dict) -> None:
    import moex_agent.data.iss as iss_mod
    import moex_agent.data.iss_phase1 as phase1_mod
    import moex_agent.data.iss_tls as tls_mod

    class FakeClient:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get_body(self, path, params):
            tkr = path.split("/securities/")[1].split("/")[0]
            day = params["from"]
            state["calls"].append((tkr, day))
            fail_key = state.get("fail_on")
            if (
                fail_key is not None
                and state["calls"].count(fail_key) >= 1
                and (tkr, day) == fail_key
                and not state.get("failed_once")
            ):
                state["failed_once"] = True
                raise RuntimeError("simulated ISS network drop")
            rows = []
            for m in range(0, 30):
                dt = datetime(2026, 1, 1, 7, 0, tzinfo=UTC) + timedelta(minutes=m)
                rows.append(
                    {
                        "begin": f"{day}T07:{m:02d}:00",
                        "open": "100",
                        "high": "101",
                        "low": "99",
                        "close": "100.5",
                        "volume": "100",
                    }
                    | {"_dt": dt.isoformat()}
                )
            return json.dumps({"candles": rows}).encode(), "application/json"

    monkeypatch.setattr(iss_mod, "parse_iss_block", lambda body, ct, block: json.loads(body)[block])
    monkeypatch.setattr(phase1_mod, "IssHttpClient", FakeClient)
    monkeypatch.setattr(tls_mod, "build_strict_iss_ssl_context", lambda *a, **k: None)
    monkeypatch.setattr(bt, "find_config", lambda *a, **k: ROOT / "pyproject.toml")


def test_iss_per_day_cache_resumes_after_drop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now = datetime(2026, 1, 12, 12, 0, tzinfo=UTC)
    selected = [("AAA", "uid-AAA")]

    first_days = []
    cur = datetime(2025, 12, 1).date()
    end_d = now.astimezone(bt.MSK).date() - timedelta(days=1)
    while len(first_days) < 4:
        if cur.weekday() < 5:
            first_days.append(cur.isoformat())
        cur += timedelta(days=1)

    engine = _FakeEngine(selected, None, end_d)
    st1: dict = {"calls": []}
    _install_fake_iss(monkeypatch, st1)
    st1["fail_on"] = ("AAA", first_days[3])

    with pytest.raises(RuntimeError, match="simulated ISS network drop"):
        bt.load_iss_1m_5m_dataset(
            engine,
            tickers=["AAA"],
            top_n=1,
            iss_months=1,
            now=now,
            cache_dir=tmp_path / "c1",
        )
    calls_before = list(st1["calls"])
    # First 4 weekdays each fetched 1 page (30 rows < 500).
    assert calls_before[:4] == [("AAA", d) for d in first_days]
    assert st1["failed_once"] is True

    # Resume with same cache_dir and no failure.
    st2 = {"calls": []}
    _install_fake_iss(monkeypatch, st2)
    b_resume, _m_resume, info_resume = bt.load_iss_1m_5m_dataset(
        engine,
        tickers=["AAA"],
        top_n=1,
        iss_months=1,
        now=now,
        cache_dir=tmp_path / "c1",
    )
    assert st2["calls"][0] == ("AAA", first_days[3])
    assert ("AAA", first_days[0]) not in st2["calls"]
    assert info_resume["cached_day_files"] >= 3
    assert info_resume["downloaded_day_files"] > 0

    # Clean uninterrupted run into fresh cache_dir must give identical bars.
    st3 = {"calls": []}
    _install_fake_iss(monkeypatch, st3)
    b_clean, _m_clean, _info_clean = bt.load_iss_1m_5m_dataset(
        engine,
        tickers=["AAA"],
        top_n=1,
        iss_months=1,
        now=now,
        cache_dir=tmp_path / "c_clean",
    )
    resume_bars = [b for v in b_resume.values() for b in v]
    clean_bars = [b for v in b_clean.values() for b in v]
    assert [b.model_dump() for b in resume_bars] == [b.model_dump() for b in clean_bars]

    # Aggregate cache hit -> zero HTTP calls, valid data.
    st4 = {"calls": []}
    _install_fake_iss(monkeypatch, st4)
    b_cached, _m2, info_cached = bt.load_iss_1m_5m_dataset(
        engine,
        tickers=["AAA"],
        top_n=1,
        iss_months=1,
        now=now,
        cache_dir=tmp_path / "c1",
    )
    assert info_cached["cache_hit"] is True
    assert st4["calls"] == []
    assert len(b_cached["uid-AAA"]) == len(b_resume["uid-AAA"]) == len(b_clean["uid-AAA"])
    # 30 1m rows per day -> 6 five-minute bars (07:00..07:25 UTC) -> each bar volume = 5*100/10 = 50 lots
    assert len(b_cached["uid-AAA"]) % 6 == 0
    assert b_cached["uid-AAA"][0].volume_lots == 50


def test_allow_during_window_flag_and_clean_json_stdout(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/db")

    # 1) Without override inside window -> SystemExit guard triggers (before dataset load).
    monkeypatch.setattr(bt, "is_paper_trading_window_msk", lambda now: True)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_trio_backtest.py",
            "--strategy-id",
            "trio_bb_rsi_reversion_5m_v1",
            "--source",
            "iss-1m",
        ],
    )
    with pytest.raises(SystemExit):
        bt.main()

    # 2) With --allow-during-window -> guard bypassed, dataset loader called, stdout is pure JSON.
    called = {"load": 0}

    def fake_load(*a, **k):
        called["load"] += 1
        return {}, {}, {"source": "fake"}

    class _E:
        def dispose(self):
            return None

    monkeypatch.setattr(bt, "create_engine", lambda *a, **k: _E())
    monkeypatch.setattr(bt, "load_iss_1m_5m_dataset", fake_load)
    monkeypatch.setattr(
        bt, "_observed_cost_defaults", lambda e: (bt.Decimal("4"), bt.Decimal("7500"))
    )
    monkeypatch.setattr(
        bt,
        "run_experiment_job",
        lambda **kw: {
            "ok": True,
            "dry_run": kw.get("dry_run"),
            "challenger": {"n_trials_family": 1},
        },
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_trio_backtest.py",
            "--strategy-id",
            "trio_bb_rsi_reversion_5m_v1",
            "--source",
            "iss-1m",
            "--dry-run",
            "--allow-during-window",
        ],
    )
    rc = bt.main()
    assert rc == 0
    assert called["load"] == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["dataset_source_info"]["source"].startswith("MOEX ISS")


def test_lab_command_examples_use_only_real_cli_flags() -> None:
    import ast

    import scripts.run_trio_backtest as bt_mod

    src = (ROOT / "src" / "moex_agent" / "analytics" / "quant_service.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(src)
    examples = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=True):
                if (
                    isinstance(k, ast.Constant)
                    and k.value == "run_command_examples"
                    and isinstance(v, ast.List)
                ):
                    examples = [ast.literal_eval(el) for el in v.elts]
    assert examples and len(examples) >= 1
    real_flags = {
        "--strategy-id",
        "--source",
        "--from",
        "--to",
        "--iss-months",
        "--tickers",
        "--top-n",
        "--params-json",
        "--commission-bps",
        "--slippage-bps",
        "--risk-per-trade-rub",
        "--skip-plateau",
        "--force-new",
        "--dry-run",
        "--proposal-ttl-hours",
        "--output-json",
        "--allow-during-window",
    }
    for cmd in examples:
        toks = cmd.split()
        flags = [x for x in toks if x.startswith("--")]
        assert all(f in real_flags for f in flags), f"Unknown flag in {cmd}: {flags}"
    assert bt_mod.is_paper_trading_window_msk(datetime(2026, 12, 30, 6, 40, tzinfo=UTC)) is True
