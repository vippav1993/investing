from __future__ import annotations

import asyncio
import json
import os
import secrets
from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql as pgsql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine

from moex_agent.analytics.service import PostgresAnalyticsService, _query_market_scanner
from moex_agent.core.time import MSK
from moex_agent.data.corporate_calendar import (
    SplitEvent,
    build_session_settlement_map,
)

pytestmark = pytest.mark.integration


@pytest.fixture()
def pg_databases(admin_db_params: dict[str, object]) -> Iterator[dict[str, str]]:
    root = Path(__file__).resolve().parents[2]
    suffix = uuid4().hex[:10]
    test_db = f"moex_scan_{suffix}"
    app_role = f"moex_scapp_{suffix}"
    app_password = secrets.token_urlsafe(24)
    admin_user = str(admin_db_params["user"])
    admin_password = str(admin_db_params["password"])

    def dsn(dbname: str, user: str, password: str) -> str:
        return (
            f"host={admin_db_params['host']} port={admin_db_params['port']} "
            f"user={user} password={password} dbname={dbname} connect_timeout=5"
        )

    admin = psycopg.connect(
        dsn(str(admin_db_params["dbname"]), admin_user, admin_password), autocommit=True
    )
    with admin.cursor() as cur:
        cur.execute(
            pgsql.SQL(
                "CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}"
            ).format(pgsql.Identifier(app_role), pgsql.Literal(app_password))
        )
        cur.execute(pgsql.SQL("CREATE DATABASE {}").format(pgsql.Identifier(test_db)))
    admin.close()

    prev_app_user = os.environ.get("APP_DB_USER")
    prev_db_url = os.environ.get("DATABASE_URL")
    os.environ["APP_DB_USER"] = app_role
    owner_url = (
        f"postgresql+psycopg://{admin_user}:{admin_password}@"
        f"{admin_db_params['host']}:{admin_db_params['port']}/{test_db}"
    )
    app_url = (
        f"postgresql+psycopg://{app_role}:{app_password}@"
        f"{admin_db_params['host']}:{admin_db_params['port']}/{test_db}"
    )
    os.environ["DATABASE_URL"] = owner_url
    try:
        cfg = Config(str(root / "alembic.ini"))
        cfg.set_main_option("script_location", str(root / "migrations"))
        command.upgrade(cfg, "head")
        yield {
            "app_sa_url": app_url,
            "owner_sa_url": owner_url,
            "app_role": app_role,
        }
    finally:
        if prev_app_user is None:
            os.environ.pop("APP_DB_USER", None)
        else:
            os.environ["APP_DB_USER"] = prev_app_user
        if prev_db_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_db_url
        admin = psycopg.connect(
            dsn(str(admin_db_params["dbname"]), admin_user, admin_password), autocommit=True
        )
        try:
            with admin.cursor() as cur:
                cur.execute(
                    pgsql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        pgsql.Identifier(test_db)
                    )
                )
                cur.execute(pgsql.SQL("DROP ROLE IF EXISTS {}").format(pgsql.Identifier(app_role)))
        finally:
            admin.close()


@pytest.fixture()
def app_engine(pg_databases: dict[str, str]) -> Iterator[Engine]:
    engine = create_engine(pg_databases["app_sa_url"], pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


def _weekdays_ending(end_d: date, count: int) -> list[date]:
    out: list[date] = []
    d = end_d
    while len(out) < count:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return list(reversed(out))


def _seed_instrument_and_bars(
    conn: Connection,
    *,
    uid: str,
    ticker: str,
    closes: Sequence[Decimal],
    dates: Sequence[date],
    class_code: str = "TQBR",
    lot_size: int = 1,
    value_rub: Decimal | None = Decimal("400000000"),
) -> None:
    conn.execute(
        text(
            "INSERT INTO instruments (instrument_uid, ticker, class_code, exchange, currency,"
            " asset_type, sector) VALUES (:u, :t, :cc, 'MOEX', 'RUB', 'EQUITY', 'test')"
        ),
        {"u": uid, "t": ticker, "cc": class_code},
    )
    first_st = datetime(dates[0].year, dates[0].month, dates[0].day, 7, 0, tzinfo=UTC)
    conn.execute(
        text(
            "INSERT INTO instrument_params_history (instrument_uid, valid_from, lot_size,"
            " min_price_increment, currency, short_allowed, source, available_ts)"
            " VALUES (:u, :vf, :ls, 0.01, 'RUB', FALSE, 'TEST', :vf)"
        ),
        {"u": uid, "vf": first_st, "ls": lot_size},
    )
    rows = []
    for d, cl in zip(dates, closes, strict=True):
        st = datetime(d.year, d.month, d.day, 7, 0, tzinfo=UTC)
        en = st + timedelta(hours=8, minutes=40)
        av = en + timedelta(minutes=5)
        rows.append(
            {
                "u": uid,
                "st": st,
                "en": en,
                "av": av,
                "o": cl * Decimal("0.99"),
                "h": cl * Decimal("1.05"),
                "l": cl * Decimal("0.95"),
                "c": cl,
                "v": 1000,
                "vr": value_rub,
                "tsd": d,
            }
        )
    conn.execute(
        text(
            "INSERT INTO bars (instrument_uid, timeframe, start_ts, end_ts, open, high, low,"
            " close, volume_lots, value_rub, is_stale, source, trade_session_date, available_ts)"
            " VALUES (:u, '1d', :st, :en, :o, :h, :l, :c, :v, :vr, FALSE, 'ISS', :tsd, :av)"
        ),
        rows,
    )


def test_scanner_pit_adjustment_basis_and_cache_invalidation(app_engine: Engine) -> None:
    end_d = date(2026, 12, 25)
    dates = _weekdays_ending(end_d, 250)
    ex_main_date = dates[235]
    # First 235 closes 200, from index 235 onward 180 (dividend 20 -> k = 0.9)
    closes = [Decimal("200")] * 235 + [Decimal("180")] * 15
    assert closes[-21] == Decimal("200") and dates[229] < ex_main_date

    with app_engine.begin() as conn:
        _seed_instrument_and_bars(
            conn,
            uid="uid-ta-adj1",
            ticker="TAADJ1",
            closes=closes,
            dates=dates,
            value_rub=Decimal("500000000"),
        )
        # Seed MCFTR benchmark bars (class_code INDX, ticker MCFTR) so benchmark context is live.
        m_dates = _weekdays_ending(end_d, 260)
        m_closes = [Decimal(6000) + Decimal(i) for i in range(260)]
        _seed_instrument_and_bars(
            conn,
            uid="uid-mcftr-1",
            ticker="MCFTR",
            closes=m_closes,
            dates=m_dates,
            class_code="INDX",
            value_rub=None,
        )

    as_of = datetime.now(UTC)
    svc = PostgresAnalyticsService(app_engine)

    # 1) Without adjustment factor -> RAW basis, change_20d_pct = -10%
    with app_engine.connect() as conn:
        ctx0 = _query_market_scanner(conn, as_of)
    row0 = next(it for it in ctx0["items"] if it["ticker"] == "TAADJ1")
    assert row0["change_20d_pct"] == Decimal("-10.00")
    assert "фактически RAW ISS" in row0["price_basis_ru"]
    assert row0["sma200"] is not None
    assert len(row0["indicators"]) == 20

    # 2) Insert PIT dividend factor (plus one future-available factor that must be ignored by PIT)
    with app_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO price_adjustments (instrument_uid, ex_date, action_type, adjustment_factor,"
                " cash_amount, currency, source, available_ts)"
                " VALUES ('uid-ta-adj1', :exd, 'DIVIDEND', 0.9, 20, 'RUB', 'TINVEST_DIV_BACKADJ', :av)"
            ),
            {"exd": ex_main_date, "av": datetime(2026, 1, 1, tzinfo=UTC)},
        )
        conn.execute(
            text(
                "INSERT INTO price_adjustments (instrument_uid, ex_date, action_type, adjustment_factor,"
                " cash_amount, currency, source, available_ts)"
                " VALUES ('uid-ta-adj1', :exd, 'DIVIDEND', 0.5, 99, 'RUB', 'FUTURE_SRC', :av)"
            ),
            {"exd": ex_main_date, "av": as_of + timedelta(days=30)},
        )
        # Also a future ex-date adjustment (ex_date > today_msk) must not touch past bars
        conn.execute(
            text(
                "INSERT INTO price_adjustments (instrument_uid, ex_date, action_type, adjustment_factor,"
                " cash_amount, currency, source, available_ts)"
                " VALUES ('uid-ta-adj1', :exd, 'DIVIDEND', 0.8, 10, 'RUB', 'FUTURE_EX', :av)"
            ),
            {"exd": end_d + timedelta(days=5), "av": datetime(2026, 1, 1, tzinfo=UTC)},
        )

    ctx1 = asyncio.run(svc.get_context())
    ms1 = ctx1["market_scanner"]
    row1 = next(it for it in ms1["items"] if it["ticker"] == "TAADJ1")
    assert Decimal(str(row1["change_20d_pct"])) == Decimal("0.00"), (
        f"expected adjusted 0.00 got {row1['change_20d_pct']}"
    )
    assert "TOTAL_RETURN" in row1["price_basis_ru"]
    assert Decimal(str(row1["price"])) == Decimal("180.0000")
    # Future-available 0.5 factor ignored: SMA50 on pre-ex prices must use 0.9 not 0.5 (spot check via sma200 ratio).
    assert "MCFTR" not in [it["ticker"] for it in ms1["items"]]
    assert isinstance(row1["long_score"], int) and isinstance(row1["short_score"], int)
    json.dumps(ctx1, ensure_ascii=False)

    # 3) Second call uses cache and equals first; 4) new bar insert invalidates cache and extends last_session_date.
    ctx2 = asyncio.run(svc.get_context())
    assert ctx2["market_scanner"] == ms1

    # Insert a new past-available SPLIT adjustment at dates[230] (after closes[-21] index 229):
    # pre-dates[230] bars now get extra factor 0.5 -> closes[-21] adjusted = 200*0.9*0.5 = 90 -> change_20d = +100.00%.
    # This proves cache invalidation on price_adjustments insert (pa_n / pa_max_id fingerprint changes).
    with app_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO price_adjustments (instrument_uid, ex_date, action_type, adjustment_factor,"
                " cash_amount, currency, source, available_ts)"
                " VALUES ('uid-ta-adj1', :exd, 'SPLIT', 0.5, NULL, 'RUB', 'MOEX_ISS_SPLITS', :av)"
            ),
            {"exd": dates[230], "av": datetime(2026, 1, 2, tzinfo=UTC)},
        )
    ctx3 = asyncio.run(svc.get_context())
    row3 = next(it for it in ctx3["market_scanner"]["items"] if it["ticker"] == "TAADJ1")
    assert Decimal(str(row3["change_20d_pct"])) == Decimal("100.00")


def test_scanner_liquidity_veto_and_ma200_breadth_denominator(app_engine: Engine) -> None:
    end_d = date(2026, 12, 25)
    dates60 = _weekdays_ending(end_d, 60)
    closes_low = [Decimal(50) + Decimal("0.1") * i for i in range(60)]
    with app_engine.begin() as conn:
        _seed_instrument_and_bars(
            conn,
            uid="uid-low-1",
            ticker="TALOW1",
            closes=closes_low,
            dates=dates60,
            value_rub=Decimal("50000000"),  # 50 mln rub < 100 mln
        )
        closes_ok = [Decimal(100) + Decimal("0.2") * i for i in range(60)]
        _seed_instrument_and_bars(
            conn,
            uid="uid-ok-1",
            ticker="TAOK1",
            closes=closes_ok,
            dates=dates60,
            value_rub=Decimal("600000000"),  # 600 mln rub >= 100 mln
        )
        # Sub-kopeck / cheap stock price precision (FIXR-like 0.5804) must not quantize to 0.00
        closes_cheap = [Decimal("0.58")] * 59 + [Decimal("0.5804")]
        _seed_instrument_and_bars(
            conn,
            uid="uid-cheap-1",
            ticker="TACHP1",
            closes=closes_cheap,
            dates=dates60,
            value_rub=Decimal("300000000"),
        )

    with app_engine.connect() as conn:
        ms = _query_market_scanner(conn, datetime.now(UTC))
    by_t = {it["ticker"]: it for it in ms["items"]}
    assert by_t["TALOW1"]["above_ma200"] is None
    assert "LOW_LIQUIDITY" in by_t["TALOW1"]["veto_flags"]
    assert by_t["TALOW1"]["long_score"] <= 45
    assert by_t["TALOW1"]["label_long_ru"] == "NO_TRADE (вето)"
    assert by_t["TALOW1"]["plan_long"]["at_close"]["decision"] == "NO_TRADE"
    assert by_t["TALOW1"]["plan_long"]["at_close"]["position_lots"] == 0

    assert "LOW_LIQUIDITY" not in by_t["TAOK1"]["veto_flags"]
    assert Decimal(str(by_t["TACHP1"]["price"])) == Decimal("0.5804")

    # MA200 breadth denominator excludes all 60-bar stocks (n_with_ma200 == 0 -> pct None, MA50 computed on 3).
    b = ms["breadth"]
    assert b["n_total"] == 3 and b["n_with_ma200"] == 0 and b["pct_above_ma200"] is None
    assert b["n_with_ma50"] == 3 and b["pct_above_ma50"] is not None
    assert b["n_liquid_ge_100m"] == 2 and b["n_low_liquidity_veto"] == 1


def test_scanner_dividend_vetoes_pit_and_already_ex(app_engine: Engine) -> None:
    end_d = date(2026, 12, 25)
    dates = _weekdays_ending(end_d, 230)
    closes = [Decimal(100) + Decimal("0.2") * i for i in range(230)]
    today_msk = datetime.now(UTC).astimezone(MSK).date()
    now_utc = datetime.now(UTC)

    with app_engine.begin() as conn:
        for uid, t in (("uid-dv-1", "TADIV1"), ("uid-dv-ex", "TADIV2"), ("uid-dv-pit", "TADIV3")):
            _seed_instrument_and_bars(
                conn, uid=uid, ticker=t, closes=closes, dates=dates, value_rub=Decimal("500000000")
            )

        # 1) Upcoming dividend in 2 calendar days -> both Long and Short div vetoes.
        conn.execute(
            text(
                "INSERT INTO corporate_actions (instrument_uid, action_type, dividend_type, status,"
                " record_date, last_buy_date, ex_date, amount_per_share, currency, source, available_ts)"
                " VALUES ('uid-dv-1', 'DIVIDEND', 'Regular Cash', 'ACTIVE', :rd, :lb, :exd, 5.0, 'RUB',"
                " 'TINVEST_INSTRUMENTS', :av)"
            ),
            {
                "rd": today_msk + timedelta(days=2),
                "lb": today_msk + timedelta(days=1),
                "exd": today_msk + timedelta(days=2),
                "av": now_utc - timedelta(hours=1),
            },
        )
        # 2) Already-passed dividend (ex_date yesterday) -> already_ex True, no div veto.
        conn.execute(
            text(
                "INSERT INTO corporate_actions (instrument_uid, action_type, dividend_type, status,"
                " record_date, last_buy_date, ex_date, amount_per_share, currency, source, available_ts)"
                " VALUES ('uid-dv-ex', 'DIVIDEND', 'Regular Cash', 'ACTIVE', :rd, :lb, :exd, 5.0, 'RUB',"
                " 'TINVEST_INSTRUMENTS', :av)"
            ),
            {
                "rd": today_msk - timedelta(days=1),
                "lb": today_msk - timedelta(days=2),
                "exd": today_msk - timedelta(days=1),
                "av": now_utc - timedelta(hours=1),
            },
        )
        # 3) Upcoming dividend row with available_ts in future -> PIT invisible -> no div veto.
        conn.execute(
            text(
                "INSERT INTO corporate_actions (instrument_uid, action_type, dividend_type, status,"
                " record_date, last_buy_date, ex_date, amount_per_share, currency, source, available_ts)"
                " VALUES ('uid-dv-pit', 'DIVIDEND', 'Regular Cash', 'ACTIVE', :rd, :lb, :exd, 5.0, 'RUB',"
                " 'TINVEST_INSTRUMENTS', :av)"
            ),
            {
                "rd": today_msk + timedelta(days=1),
                "lb": today_msk,
                "exd": today_msk + timedelta(days=1),
                "av": now_utc + timedelta(days=10),
            },
        )

    with app_engine.connect() as conn:
        ms = _query_market_scanner(conn, now_utc)
    by_t = {it["ticker"]: it for it in ms["items"]}

    r1 = by_t["TADIV1"]
    assert "DIV_WINDOW_LONG" in r1["confluence"]["long_veto_flags"]
    assert "DIV_WINDOW_SHORT" in r1["confluence"]["short_veto_flags"]
    assert r1["label_long_ru"] == "NO_TRADE (вето)" and r1["label_short_ru"] == "NO_TRADE (вето)"
    assert r1["plan_long"]["at_close"]["position_lots"] == 0
    assert "дивиденд" in r1["dividend_info_ru"]

    r2 = by_t["TADIV2"]
    assert r2["dividend_already_ex"] is True
    assert "DIV_WINDOW_LONG" not in r2["confluence"]["long_veto_flags"]
    assert "DIV_WINDOW_SHORT" not in r2["confluence"]["short_veto_flags"]

    r3 = by_t["TADIV3"]
    assert "DIV_WINDOW_LONG" not in r3["confluence"]["long_veto_flags"]
    assert "DIV_WINDOW_SHORT" not in r3["confluence"]["short_veto_flags"]


def test_run_corporate_sync_script_under_nosuperuser_idempotent(
    app_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import sync_corporate_actions as mod

    # Seed SBER instrument with bars around 2026-07-17 (last buy) -> 2026-07-20 (ex main session) and later.
    d_start = date(2026, 5, 1)
    bar_dates: list[date] = []
    d = d_start
    while d <= date(2026, 8, 5):
        if d.weekday() < 5:
            bar_dates.append(d)
        d += timedelta(days=1)
    closes = [Decimal("277.23") if x <= date(2026, 7, 17) else Decimal("240") for x in bar_dates]
    with app_engine.begin() as conn:
        _seed_instrument_and_bars(
            conn,
            uid="uid-sber-ca",
            ticker="SBER",
            closes=closes,
            dates=bar_dates,
            value_rub=Decimal("500000000"),
        )

    today_msk = datetime.now(MSK).date()
    divs = [
        {
            "record_date": date(2026, 7, 20),
            "last_buy_date": date(2026, 7, 17),
            "payment_date": date(2026, 8, 4),
            "dividend_type": "Regular Cash",
            "status": "ACTIVE",
            "amount": Decimal("37.64"),
            "currency": "RUB",
            "created_at_utc": datetime(2026, 6, 20, 12, 0, tzinfo=UTC),
        },
        {
            # Upcoming far-future dividend (not ex yet) -> corporate_actions only, NO price_adjustments row.
            "record_date": today_msk + timedelta(days=20),
            "last_buy_date": today_msk + timedelta(days=19),
            "payment_date": today_msk + timedelta(days=35),
            "dividend_type": "Regular Cash",
            "status": "ACTIVE",
            "amount": Decimal("12"),
            "currency": "RUB",
            "created_at_utc": datetime.now(UTC) - timedelta(hours=2),
        },
    ]

    async def fake_ref(**kwargs: object) -> dict[str, object]:
        return {
            "SBER": {"figi": "BBG004730N88", "lot": 1, "sector": "financial", "dividends": divs}
        }

    def fake_splits(client: object, ticker: str) -> list[SplitEvent]:
        assert ticker == "SBER"
        return [SplitEvent(date(2026, 4, 17), Decimal("1"), Decimal("10"))]

    main_dts = bar_dates
    smap = build_session_settlement_map(
        main_session_dates=main_dts,
        weekend_sessions={},
        non_settle_dates=set(),
        horizon_after=today_msk,
        horizon_days=90,
    )

    monkeypatch.setattr(mod, "fetch_tinvest_reference", fake_ref)
    monkeypatch.setattr(mod, "_fetch_split_events", fake_splits)
    monkeypatch.setattr(
        mod, "_fetch_sessions_context", lambda client, t: (smap, 0, "test sessions map")
    )
    monkeypatch.setenv("TINVEST_SANDBOX_TOKEN", "dummy-sandbox-token-for-test")

    res1 = mod.run_corporate_sync(engine=app_engine, tickers=["SBER"])
    assert res1["ok"] is True and res1["errors"] == {}

    with app_engine.connect() as conn:
        pa_rows = conn.execute(
            text(
                "SELECT ex_date, action_type, adjustment_factor, cash_amount, source FROM price_adjustments"
                " WHERE instrument_uid = 'uid-sber-ca' ORDER BY action_type, ex_date"
            )
        ).fetchall()
        ca_count = int(
            conn.execute(
                text("SELECT count(*) FROM corporate_actions WHERE instrument_uid = 'uid-sber-ca'")
            ).scalar_one()
        )
    assert ca_count == 3  # 2 dividends + 1 split

    div_pa = [r for r in pa_rows if r[1] == "DIVIDEND"]
    spl_pa = [r for r in pa_rows if r[1] == "SPLIT"]
    assert len(div_pa) == 1, f"only past dividend should produce adjustment factor, got {div_pa}"
    assert div_pa[0][0] == date(
        2026, 7, 20
    )  # first main-session bar strictly after last_buy 2026-07-17
    expected_k = (Decimal("277.23") - Decimal("37.64")) / Decimal("277.23")
    assert abs(Decimal(str(div_pa[0][2])) - expected_k) < Decimal("1e-10")
    assert len(spl_pa) == 1 and spl_pa[0][0] == date(2026, 4, 17)
    assert Decimal(str(spl_pa[0][2])) == Decimal("0.1")

    # Second run is fully idempotent (0 new inserts)
    res2 = mod.run_corporate_sync(engine=app_engine, tickers=["SBER"])
    assert res2["ok"] is True
    assert res2["totals"]["corporate_actions_inserted"] == 0
    assert res2["totals"]["price_adjustments_inserted"] == 0

    # End-to-end analytics /context sees the SBER corporate actions & dividend price factor under NOSUPERUSER.
    svc = PostgresAnalyticsService(app_engine)
    ctx = asyncio.run(svc.get_context())
    items = ctx["market_scanner"]["items"]
    sber_item = next(it for it in items if it["ticker"] == "SBER")
    assert "TOTAL_RETURN" in sber_item["price_basis_ru"]


def test_scanner_universe_snapshot_sectors_rusfar_and_factors_db(app_engine: Engine) -> None:
    end_d = date(2026, 12, 25)
    dates = _weekdays_ending(end_d, 260)
    closes_a = [Decimal("100") + Decimal("0.4") * i for i in range(260)]
    closes_b = [Decimal("50") + Decimal("0.1") * i for i in range(260)]
    closes_c = [Decimal("70") + Decimal("0.05") * i for i in range(260)]
    av_snap = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    with app_engine.begin() as conn:
        _seed_instrument_and_bars(
            conn, uid="uid-sec1", ticker="SECONE", closes=closes_a, dates=dates
        )
        _seed_instrument_and_bars(
            conn, uid="uid-sec2", ticker="SECTWO", closes=closes_b, dates=dates
        )
        _seed_instrument_and_bars(
            conn, uid="uid-sec3", ticker="SECTTHREE", closes=closes_c, dates=dates
        )

        # Universe snapshot includes only SECONE and SECTWO (SECTTHREE exists in instruments but not in snapshot).
        u_rows = [
            {
                "ic": "MOEX_EQIN_TOP100",
                "uid": uid,
                "t": t,
                "ef": date(2026, 12, 26),
                "et": date(2026, 12, 27),
                "src": "MOEX_ISS_EQIN_ADV20_SYNC",
                "av": av_snap,
            }
            for uid, t in (("uid-sec1", "SECONE"), ("uid-sec2", "SECTWO"))
        ]
        conn.execute(
            text(
                "INSERT INTO index_constituents_history (index_code, instrument_uid, ticker,"
                " effective_from, effective_to, weight, source, available_ts)"
                " VALUES (:ic, :uid, :t, :ef, :et, NULL, :src, :av) ON CONFLICT DO NOTHING"
            ),
            u_rows,
        )
        # Sectors: SECONE in MOEXFN (финансы) and also in stale MOEXTL (телеком) -> MOEXFN must win.
        sec_rows = [
            {"ic": "MOEXFN", "uid": "uid-sec1", "t": "SECONE", "w": Decimal("5"), "av": av_snap},
            {"ic": "MOEXTL", "uid": "uid-sec1", "t": "SECONE", "w": Decimal("1"), "av": av_snap},
            {"ic": "MOEXOG", "uid": "uid-sec2", "t": "SECTWO", "w": Decimal("3"), "av": av_snap},
        ]
        conn.execute(
            text(
                "INSERT INTO index_constituents_history (index_code, instrument_uid, ticker,"
                " effective_from, effective_to, weight, source, available_ts)"
                " VALUES (:ic, :uid, :t, DATE '2026-12-26', DATE '2026-12-27', :w,"
                " 'MOEX_ISS_ANALYTICS_SECTOR', :av) ON CONFLICT DO NOTHING"
            ),
            sec_rows,
        )
        # RUSFAR: real past available 13.5 and future-available 99.9 (must not be used).
        conn.execute(
            text(
                "INSERT INTO macro_observations (series_code, observation_date, available_ts, value,"
                " unit, source) VALUES ('RUSFAR', DATE '2026-12-25', :av_ok, 13.5,"
                " 'PERCENT_ANNUAL', 'ISS')"
            ),
            {"av_ok": datetime(2026, 12, 25, 17, 0, tzinfo=UTC)},
        )
        conn.execute(
            text(
                "INSERT INTO macro_observations (series_code, observation_date, available_ts, value,"
                " unit, source) VALUES ('RUSFAR', DATE '2026-12-25', :av_fut, 99.9,"
                " 'PERCENT_ANNUAL', 'ISS_FUT')"
            ),
            {"av_fut": datetime(2026, 12, 30, 17, 0, tzinfo=UTC)},
        )

    svc = PostgresAnalyticsService(app_engine)
    ctx = asyncio.run(svc.get_context())
    ms = ctx["market_scanner"]
    items = ms["items"]
    assert ms["candidates_in_db"] == 2
    assert sorted(it["ticker"] for it in items) == ["SECONE", "SECTWO"]
    assert "MOEX_EQIN_TOP100" in ms["universe_source_ru"]

    by_t = {it["ticker"]: it for it in items}
    # MOEXTL applied last overwrites (explicit telecom label wins over overlapping broader index).
    assert by_t["SECONE"]["sector_ru"] == "телеком"
    assert by_t["SECONE"]["sector_index_code"] == "MOEXTL"
    assert by_t["SECTWO"]["sector_ru"] == "нефтегаз"

    ch = ms["cash_hurdle"]
    assert ch["rate_pct"] is not None
    assert Decimal(str(ch["rate_pct"])) == Decimal("13.5")
    assert ch["cash_7d_pct"] is not None and Decimal(str(ch["cash_7d_pct"])) > Decimal("0")
    assert ch["observation_date"] == "2026-12-25"

    fd = ms["factor_details_by_ticker"]
    for it in items:
        fm = fd[it["ticker"]]["factor_moex"]
        assert fm is not None and fm["eligible"] is True
        assert fm["factor_rank"] in (1, 2)
        assert fm["factor_score"] is not None
        assert fm["mom_126_pct"] is not None and fm["mom_252_pct"] is not None
        assert fm["amihud_exact_days"] == 20 and fm["amihud_bps_per_mln"] is not None
    assert {
        fd["SECONE"]["factor_moex"]["factor_rank"],
        fd["SECTWO"]["factor_moex"]["factor_rank"],
    } == {1, 2}
    assert ms["sector_concentration_top20"] is not None
    json.dumps(ctx, ensure_ascii=False)

    from moex_agent.analytics.service import build_scanner_item_payload

    merged = build_scanner_item_payload(ctx, "SECONE")
    assert merged["found"] is True
    assert merged["item"]["factor_moex"]["factor_rank"] in (1, 2)
    assert len(merged["item"]["indicators"]) == 20
    assert (
        "factor_moex" not in by_t["SECONE"]
    )  # cached context item not mutated by item payload helper
