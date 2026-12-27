from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from scripts.sync_daily_iss_bars import (
    _bar_times,
    official_completed_dates,
    rank_eqin_by_official_adv20,
    select_eqin_candidates,
)
from scripts.sync_moex_sectors import (
    SOURCE_TAG,
    build_sector_snapshot_rows,
)

from moex_agent.data.moex_sectors import (
    SECTOR_CODES,
    SECTOR_INDICES,
    parse_sector_analytics_rows,
)


def test_select_eqin_candidates_sector_type_status_and_isin() -> None:
    securities = [
        {"SECID": "COMMON1", "INSTRID": "EQIN", "SECTYPE": "1", "STATUS": "A", "ISIN": "RU1"},
        {"SECID": "PREF2", "INSTRID": "EQIN", "SECTYPE": "2", "STATUS": "A", "ISIN": "RU2"},
        {"SECID": "FUNDJ", "INSTRID": "EQIN", "SECTYPE": "J", "STATUS": "A", "ISIN": "RU3"},
        {"SECID": "PAUSE", "INSTRID": "EQIN", "SECTYPE": "1", "STATUS": "S", "ISIN": "RU4"},
        {"SECID": "ETF", "INSTRID": "IFTF", "SECTYPE": "J", "STATUS": "A", "ISIN": "RU5"},
        {"SECID": "AAA", "INSTRID": "EQIN", "SECTYPE": "1", "STATUS": "A", "ISIN": "DUP_ISIN"},
        {"SECID": "AAB", "INSTRID": "EQIN", "SECTYPE": "1", "STATUS": "A", "ISIN": "DUP_ISIN"},
    ]
    md = [
        {"SECID": "COMMON1", "VALTODAY": 500},
        {"SECID": "PREF2", "VALTODAY": 300},
        {"SECID": "FUNDJ", "VALTODAY": 99999},
        {"SECID": "ETF", "VALTODAY": 99999},
        {"SECID": "AAA", "VALTODAY": 100},
        {"SECID": "AAB", "VALTODAY": 888},
    ]
    chosen = select_eqin_candidates(securities, md, prefilter_n=10, include_preferred=True)
    # DUP_ISIN keeps smaller SECID AAA deterministically (like bundle sort by ISIN, SECID).
    assert chosen == ["COMMON1", "PREF2", "AAA"]
    only_common = select_eqin_candidates(securities, md, prefilter_n=10, include_preferred=False)
    assert "PREF2" not in only_common and "FUNDJ" not in only_common


def test_bar_times_available_after_clearing() -> None:
    _st, en, av = _bar_times(date(2026, 12, 25))
    assert av == datetime(2026, 12, 25, 16, 15, tzinfo=UTC)
    assert av > en
    assert av.astimezone(UTC).hour == 16 and av.astimezone(UTC).minute == 15


def test_official_completed_dates_respects_19_15_msk_availability() -> None:
    rows = [
        {"TRADEDATE": "2026-12-24", "CLOSE": 6400.0},
        {"TRADEDATE": "2026-12-25", "CLOSE": 6490.26},
        {"TRADEDATE": "2026-12-26", "CLOSE": None},
        {"TRADEDATE": "bad-date", "CLOSE": 100.0},
    ]
    before_avail = official_completed_dates(rows, datetime(2026, 12, 25, 15, 0, tzinfo=UTC))
    after_avail = official_completed_dates(rows, datetime(2026, 12, 25, 16, 20, tzinfo=UTC))
    assert before_avail == [date(2026, 12, 24)]
    assert after_avail == [date(2026, 12, 24), date(2026, 12, 25)]


def test_rank_eqin_fixed_window_denominator_min_active_and_session3() -> None:
    d0 = date(2026, 12, 1)
    win_dates = [d0 + timedelta(days=i) for i in range(20)]
    securities = [
        {"SECID": "SUSP", "INSTRID": "EQIN", "SECTYPE": "1", "STATUS": "A", "ISIN": "I1"},
        {"SECID": "STEADY", "INSTRID": "EQIN", "SECTYPE": "1", "STATUS": "A", "ISIN": "I2"},
        {"SECID": "RARE_BIG", "INSTRID": "EQIN", "SECTYPE": "1", "STATUS": "A", "ISIN": "I3"},
        {"SECID": "FUND", "INSTRID": "IFTF", "SECTYPE": "J", "STATUS": "A", "ISIN": "I4"},
    ]
    board: dict[date, list[dict[str, object]]] = {}
    for idx, d in enumerate(win_dates):
        rows: list[dict[str, object]] = []
        if idx < 14:
            rows.append(
                {"SECID": "RARE_BIG", "VALUE": 100_000_000, "CLOSE": 50, "TRADINGSESSION": 3}
            )
        if idx < 15:
            rows.append({"SECID": "SUSP", "VALUE": 100_000_000, "CLOSE": 50, "TRADINGSESSION": 3})
        else:
            rows.append({"SECID": "SUSP", "VALUE": 0, "CLOSE": None, "TRADINGSESSION": 3})
        rows.append({"SECID": "STEADY", "VALUE": 90_000_000, "CLOSE": 100, "TRADINGSESSION": 3})
        rows.append({"SECID": "FUND", "VALUE": 999_000_000_000, "CLOSE": 1, "TRADINGSESSION": 3})
        # Noise row from session=1 must be ignored even if VALUE is giant:
        rows.append(
            {"SECID": "STEADY", "VALUE": 999_999_999_999, "CLOSE": 100, "TRADINGSESSION": 1}
        )
        board[d] = rows

    res = rank_eqin_by_official_adv20(securities, board, win_dates, min_active_days=15, top_n=10)
    chosen = res["chosen"]
    assert [c["secid"] for c in chosen] == ["STEADY", "SUSP"]
    # SUSP traded 15 days x 100m = 1500m / 20 = 75m mean (fixed denominator 20), not 100m.
    assert chosen[1]["adv20_mean_rub"] == Decimal("75000000")
    assert chosen[0]["adv20_mean_rub"] == Decimal("90000000")
    assert chosen[1]["active_days_20"] == 15
    assert res["excluded_under_min_active_count"] == 1  # RARE_BIG (14 active days)
    assert res["candidates_eqin_count"] == 3

    # Shuffling row order in board dict lists must not change output (deterministic tie-break).
    import random

    rng = random.Random(42)
    shuffled_board = {d: list(rows) for d, rows in board.items()}
    for rows in shuffled_board.values():
        rng.shuffle(rows)
    res2 = rank_eqin_by_official_adv20(
        list(reversed(securities)), shuffled_board, win_dates, min_active_days=15, top_n=10
    )
    assert res2 == res

    try:
        rank_eqin_by_official_adv20(securities, board, [], min_active_days=15, top_n=5)
        raise AssertionError("empty win_dates must raise ValueError")
    except ValueError:
        pass


def test_sync_moex_sectors_cli_entrypoint_rejects_missing_dsn() -> None:
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    r = subprocess.run(
        [
            sys.executable,
            str(root / "scripts" / "sync_moex_sectors.py"),
            "--database-url-env",
            "MOEX_TEST_MISSING_DSN_VAR",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": "C:\\Windows\\System32", "SYSTEMROOT": "C:\\Windows"},
    )
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
    assert "MOEX_TEST_MISSING_DSN_VAR" in r.stderr


def test_parse_sector_analytics_rows_and_snapshot_rows_pure() -> None:
    raw = [
        {"ticker": "GAZP", "weight": 19.19, "tradedate": "2026-12-25"},
        {"ticker": "LKOH", "weight": 15.0, "tradedate": "2026-12-25"},
        {"ticker": "GAZP", "weight": 19.19, "tradedate": "2026-12-25"},  # duplicate ticker
        {"ticker": "", "weight": 1.0, "tradedate": "2026-12-25"},
        {"ticker": "BANEP", "weight": "bad", "tradedate": "2026-12-24"},
    ]
    members = parse_sector_analytics_rows(raw)
    assert [m["ticker"] for m in members] == ["GAZP", "LKOH", "BANEP"]
    assert members[0]["weight"] == Decimal("19.19")
    assert members[2]["weight"] is None

    assert SECTOR_INDICES[-1][0] == "MOEXTL"
    assert SECTOR_CODES[0] == "MOEXOG"
    assert len(SECTOR_CODES) == 10

    members_by_index = {
        "MOEXOG": members,
        "MOEXTL": [{"ticker": "MTSS", "weight": None, "constituent_date": "2026-03-19"}],
    }
    uids = {"GAZP": "uid-g", "MTSS": "uid-m"}  # LKOH and BANEP intentionally not in DB instruments
    now_utc = datetime(2026, 12, 27, 16, 30, tzinfo=UTC)
    snap_date = date(2026, 12, 27)
    rows = build_sector_snapshot_rows(
        members_by_index, uids, snapshot_date=snap_date, now_utc=now_utc
    )
    keys = {(r["index_code"], r["instrument_uid"], r["effective_from"]) for r in rows}
    assert (
        len(keys) == len(rows) == 2
    )  # GAZP (MOEXOG) and MTSS (MOEXTL) only; LKOH/BANEP skipped (no instrument)
    for r in rows:
        assert r["effective_from"] == snap_date
        assert r["effective_to"] == snap_date + timedelta(days=1)
        assert r["available_ts"] == now_utc
        assert r["source"] == SOURCE_TAG
        assert r["effective_to"] > r["effective_from"]
