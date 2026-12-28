from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from moex_agent.core.messages import BarEvent
from moex_agent.core.signal import Direction, Signal
from moex_agent.runtime.trio_contour import (
    TrioAccountsConfig,
    build_universe_from_shares,
    strategy_factory,
)
from moex_agent.strategies.baseline import PositionContext
from moex_agent.strategies.protocol import BarStrategy
from moex_agent.strategies.top100_trio import (
    TRIO_STRATEGY_IDS,
    BollingerRsiParams,
    BollingerRsiReversionStrategy,
    DonchianRvolBreakoutStrategy,
    DonchianRvolParams,
    TrendPullbackParams,
    TrendPullbackStrategy,
    adx_wilder_series,
)

T0 = datetime(2026, 12, 28, 7, 0, tzinfo=UTC)
CV = "sandbox-trio-v1"


def make_bar(
    i: int,
    close: Decimal | str,
    *,
    high: Decimal | str | None = None,
    low: Decimal | str | None = None,
    open_p: Decimal | str | None = None,
    vol: int = 100,
    tf_seconds: int = 300,
) -> BarEvent:
    c = Decimal(str(close))
    h = Decimal(str(high)) if high is not None else c + Decimal("0.5")
    lo = Decimal(str(low)) if low is not None else c - Decimal("0.5")
    o = Decimal(str(open_p)) if open_p is not None else c - Decimal("0.1")
    st = T0 + timedelta(seconds=tf_seconds * i)
    en = st + timedelta(seconds=tf_seconds)
    return BarEvent(
        instrument_uid="uid-x",
        ticker="SBER",
        class_code="TQBR",
        timeframe="5m" if tf_seconds == 300 else "1h",
        start_ts=st,
        end_ts=en,
        feed_delay_ms=0,
        available_ts=en,
        open=o,
        high=max(h, o, c),
        low=min(lo, o, c),
        close=c,
        volume_lots=vol,
        is_stale=False,
        recv_ts=en,
        mono_ns=i * 1_000_000,
        stream_id="test-bars",
        ingest_seq=i + 1,
        trace_id=f"bar-trace-{i:06d}",
    )


def run_eval(
    strategy: BarStrategy, bars: list[BarEvent], position: PositionContext | None = None
) -> Signal | None:
    now = bars[-1].end_ts + timedelta(seconds=2)
    pos = position if position is not None else PositionContext(qty_lots=0)
    return strategy.evaluate(
        instrument_uid="uid-x",
        ticker="SBER",
        class_code="TQBR",
        bars=bars,
        adjustments=[],
        position=pos,
        now=now,
        risk_budget_rub=Decimal("7500"),
        code_version=CV,
        evidence_refs=["test"],
    )


def test_position_context_signed_and_trio_config() -> None:
    with pytest.raises(ValidationError):
        PositionContext(qty_lots=1)
    with pytest.raises(ValidationError):
        PositionContext(qty_lots=-2)
    opened = T0 + timedelta(days=1)
    p = PositionContext(qty_lots=-3, opened_at=opened)
    assert p.qty_lots == -3
    assert PositionContext(qty_lots=0).opened_at is None

    bindings: list[dict[str, str]] = [
        {
            "strategy_id": TRIO_STRATEGY_IDS[i],
            "account_id": f"acc-{i:04d}-xxxx",
            "sandbox_account_name": f"sb-{i}",
            "label_ru": f"С{i}",
        }
        for i in range(3)
    ]
    cfg = TrioAccountsConfig.model_validate({"bindings": bindings})
    assert len(cfg.strategy_to_account()) == 3
    with pytest.raises(ValidationError):
        TrioAccountsConfig.model_validate({"bindings": bindings[:2]})
    bad_dup = [dict(b) for b in bindings]
    bad_dup[1]["account_id"] = bad_dup[0]["account_id"]
    with pytest.raises(ValidationError):
        TrioAccountsConfig.model_validate({"bindings": bad_dup})
    bad_sid = [dict(b) for b in bindings]
    bad_sid[0]["strategy_id"] = "other"
    with pytest.raises(ValidationError):
        TrioAccountsConfig.model_validate({"bindings": bad_sid})


def test_trend_pullback_long_short_and_exits() -> None:
    strat = TrendPullbackStrategy()
    # Rising staircase baseline: 80 bars from 100 to 110 so SMA50 rises and price > SMA50.
    up_bars = [make_bar(i, Decimal("100") + Decimal(i) * Decimal("0.15")) for i in range(80)]
    base = up_bars[-1].close
    # Pullback of ~0.7 over 3 bars to push RSI into 22..45 while staying above SMA50 (~108).
    # Construct tail bars with explicit closes to land RSI in band.
    pullback_closes = [base - Decimal("0.6"), base - Decimal("1.1"), base - Decimal("1.3")]
    tail = []
    for j, c in enumerate(pullback_closes):
        o = c + Decimal("0.4") if j < 2 else c - Decimal("0.2")  # last bar bullish (close >= open)
        tail.append(make_bar(80 + j, c, open_p=o, high=c + Decimal("0.6"), low=c - Decimal("0.4")))
    best_bars = up_bars + tail
    sig_l = run_eval(strat, best_bars)
    # If synthetic RSI missed exact band, search systematically a deterministic tail size.
    if sig_l is None:
        found = None
        for drop1 in range(1, 40):
            for drop2 in range(1, 40):
                d1 = Decimal(drop1) * Decimal("0.05")
                d2 = Decimal(drop2) * Decimal("0.05")
                c1 = base - d1
                c2 = c1 - d2
                c3 = c2 - Decimal("0.05")
                t = [
                    make_bar(
                        80,
                        c1,
                        open_p=c1 + Decimal("0.3"),
                        high=c1 + Decimal("0.4"),
                        low=c1 - Decimal("0.3"),
                    ),
                    make_bar(
                        81,
                        c2,
                        open_p=c2 + Decimal("0.2"),
                        high=c2 + Decimal("0.3"),
                        low=c2 - Decimal("0.3"),
                    ),
                    make_bar(
                        82,
                        c3,
                        open_p=c3 - Decimal("0.2"),
                        high=c3 + Decimal("0.3"),
                        low=c3 - Decimal("0.3"),
                    ),
                ]
                s = run_eval(strat, up_bars + t)
                if s is not None and s.direction == Direction.LONG:
                    found = s
                    best_bars = up_bars + t
                    break
            if found is not None:
                break
        sig_l = found
    assert sig_l is not None and sig_l.direction == Direction.LONG
    assert sig_l.max_entry_price is not None and sig_l.invalidation_price is not None
    assert 0 < sig_l.invalidation_price < sig_l.ref_price
    assert sig_l.strategy_id == TRIO_STRATEGY_IDS[0]
    assert sig_l.invalidation_note and "FLAT" not in sig_l.invalidation_note
    assert (sig_l.valid_until - sig_l.generated_at) == timedelta(seconds=300)

    # Determinism per bar end_ts regardless of ingest_seq
    b2 = [b.model_copy(update={"ingest_seq": 9999 + i}) for i, b in enumerate(best_bars)]
    sig_l2 = run_eval(strat, b2)
    assert sig_l2 is not None and sig_l2.signal_id == sig_l.signal_id

    # Long exit by horizon bars_held
    long_exit = run_eval(strat, up_bars, PositionContext(qty_lots=2, opened_at=T0, bars_held=25))
    assert long_exit is not None and long_exit.direction == Direction.FLAT

    # Build falling trend for SHORT: mirror prices down from 120 to ~105
    dn_bars = [make_bar(i, Decimal("120") - Decimal(i) * Decimal("0.12")) for i in range(80)]
    dbase = dn_bars[-1].close
    sig_s = None
    for up1 in range(1, 40):
        for up2 in range(1, 40):
            u1 = Decimal(up1) * Decimal("0.04")
            u2 = Decimal(up2) * Decimal("0.04")
            c1 = dbase + u1
            c2 = c1 + u2
            c3 = c2 + Decimal("0.05")
            t = [
                make_bar(
                    80,
                    c1,
                    open_p=c1 - Decimal("0.2"),
                    high=c1 + Decimal("0.3"),
                    low=c1 - Decimal("0.3"),
                ),
                make_bar(
                    81,
                    c2,
                    open_p=c2 - Decimal("0.2"),
                    high=c2 + Decimal("0.3"),
                    low=c2 - Decimal("0.3"),
                ),
                make_bar(
                    82,
                    c3,
                    open_p=c3 + Decimal("0.25"),
                    high=c3 + Decimal("0.3"),
                    low=c3 - Decimal("0.3"),
                ),
            ]
            s = run_eval(strat, dn_bars + t)
            if s is not None and s.direction == Direction.SHORT:
                sig_s = s
                break
        if sig_s is not None:
            break
    assert sig_s is not None and sig_s.direction == Direction.SHORT
    assert (
        sig_s.min_entry_price is not None
        and sig_s.invalidation_price is not None
        and sig_s.invalidation_price > sig_s.ref_price
    )

    short_exit = run_eval(strat, dn_bars, PositionContext(qty_lots=-2, opened_at=T0, bars_held=24))
    assert short_exit is not None and short_exit.direction == Direction.FLAT

    assert run_eval(strat, up_bars[:10]) is None
    naive = up_bars[-1].end_ts.replace(tzinfo=None)
    with pytest.raises(ValueError):
        strat.evaluate(
            instrument_uid="uid-x",
            ticker="SBER",
            class_code="TQBR",
            bars=up_bars,
            adjustments=[],
            position=PositionContext(qty_lots=0),
            now=naive,
            risk_budget_rub=Decimal("1000"),
            code_version=CV,
        )
    with pytest.raises(ValueError):
        strat.evaluate(
            instrument_uid="uid-x",
            ticker="SBER",
            class_code="TQBR",
            bars=up_bars,
            adjustments=[],
            position=PositionContext(qty_lots=0),
            now=up_bars[-1].end_ts + timedelta(seconds=1),
            risk_budget_rub=Decimal("0"),
            code_version=CV,
        )
    with pytest.raises(ValidationError):
        TrendPullbackParams(exit_sma_window=50, trend_sma_window=50)


def test_donchian_breakout_no_lookahead_rvol_and_exits() -> None:
    strat = DonchianRvolBreakoutStrategy()
    flat_bars = [
        make_bar(i, Decimal("100"), high=Decimal("101"), low=Decimal("99"), vol=100)
        for i in range(70)
    ]
    # Close above prior high 101, but volume normal (100) -> RVOL 1.0 < 1.3 -> None
    no_vol = make_bar(
        70,
        Decimal("101.8"),
        open_p=Decimal("101.1"),
        high=Decimal("102"),
        low=Decimal("100.8"),
        vol=100,
    )
    assert run_eval(strat, [*flat_bars, no_vol]) is None

    vol_bar = make_bar(
        70,
        Decimal("101.8"),
        open_p=Decimal("101.1"),
        high=Decimal("102"),
        low=Decimal("100.8"),
        vol=300,
    )
    s_long = run_eval(strat, [*flat_bars, vol_bar])
    assert s_long is not None and s_long.direction == Direction.LONG
    assert s_long.invalidation_price is not None and s_long.invalidation_price < s_long.ref_price

    # Close inside prior range but high above prior high -> must NOT trigger on high wick alone
    wick_only = make_bar(
        70,
        Decimal("100.5"),
        open_p=Decimal("100"),
        high=Decimal("103"),
        low=Decimal("99.5"),
        vol=500,
    )
    assert run_eval(strat, [*flat_bars, wick_only]) is None

    dn_vol = make_bar(
        70,
        Decimal("98.2"),
        open_p=Decimal("98.9"),
        high=Decimal("99.1"),
        low=Decimal("98"),
        vol=300,
    )
    s_short = run_eval(strat, [*flat_bars, dn_vol])
    assert s_short is not None and s_short.direction == Direction.SHORT
    assert (
        s_short.min_entry_price is not None
        and s_short.invalidation_price is not None
        and s_short.invalidation_price > s_short.ref_price
    )

    lx = run_eval(strat, flat_bars, PositionContext(qty_lots=1, opened_at=T0, bars_held=36))
    assert lx is not None and lx.direction == Direction.FLAT
    sx = run_eval(strat, flat_bars, PositionContext(qty_lots=-1, opened_at=T0, bars_held=36))
    assert sx is not None and sx.direction == Direction.FLAT
    with pytest.raises(ValidationError):
        DonchianRvolParams(entry_lookback=10, exit_lookback=10)


def test_bb_rsi_reversion_and_adx() -> None:
    # Strong steady trend -> ADX high; pure noisy alternation -> ADX lower
    th = [Decimal("100") + Decimal(i) for i in range(80)]
    tl = [x - Decimal("0.2") for x in th]
    tc = [x - Decimal("0.1") for x in th]
    adx_up = adx_wilder_series(th, tl, tc, 14)[-1]
    assert adx_up is not None and adx_up > Decimal("40")
    assert adx_wilder_series(th[:10], tl[:10], tc[:10], 14) == [None] * 10
    assert adx_wilder_series([Decimal("1")], [Decimal("1")], [Decimal("1")], 14) == [None]

    # Oscillating around 100 with small amplitude -> low ADX range; create excursions beyond BB for signal branches
    osc: list[BarEvent] = []
    for i in range(80):
        c = Decimal("100") + (Decimal("1.5") if i % 2 == 0 else Decimal("-1.5"))
        osc.append(
            make_bar(
                i,
                c,
                open_p=c - Decimal("0.2"),
                high=c + Decimal("0.5"),
                low=c - Decimal("0.5"),
                vol=100,
            )
        )

    p_relax_adx = BollingerRsiParams(
        adx_max_range=Decimal("35"),
        adx_trend_break=Decimal("45"),
        rsi_long_max=Decimal("38"),
        rsi_short_min=Decimal("62"),
    )
    strat = BollingerRsiReversionStrategy(p_relax_adx)

    dip_bars = [
        *osc[:-1],
        make_bar(
            79,
            Decimal("92.5"),
            open_p=Decimal("98"),
            high=Decimal("98.5"),
            low=Decimal("92"),
            vol=100,
        ),
    ]
    sig_l = None
    for low_px in [Decimal(str(x)) / Decimal("2") for x in range(170, 197)]:
        cand = [
            *osc[:-1],
            make_bar(
                79,
                low_px,
                open_p=low_px + Decimal("3"),
                high=low_px + Decimal("4"),
                low=low_px - Decimal("0.5"),
                vol=100,
            ),
        ]
        s = run_eval(strat, cand)
        if s is not None and s.direction == Direction.LONG:
            sig_l = s
            break
    assert sig_l is not None and sig_l.direction == Direction.LONG
    assert sig_l.invalidation_price is not None and sig_l.invalidation_price < sig_l.ref_price

    sig_s = None
    for high_px in [Decimal(str(x)) / Decimal("2") for x in range(210, 260)]:
        cand = [
            *osc[:-1],
            make_bar(
                79,
                high_px,
                open_p=high_px - Decimal("3"),
                high=high_px + Decimal("0.5"),
                low=high_px - Decimal("4"),
                vol=100,
            ),
        ]
        s = run_eval(strat, cand)
        if s is not None and s.direction == Direction.SHORT:
            sig_s = s
            break
    assert sig_s is not None and sig_s.direction == Direction.SHORT

    # Mean reversion target reached exits
    osc_end_up = [
        *osc,
        make_bar(
            80,
            Decimal("101.8"),
            open_p=Decimal("100"),
            high=Decimal("102.0"),
            low=Decimal("99.8"),
            vol=100,
        ),
    ]
    lx = run_eval(strat, osc_end_up, PositionContext(qty_lots=2, opened_at=T0, bars_held=2))
    # Position long: price near 100 == SMA20 (~100) -> exit FLAT
    assert lx is not None and lx.direction == Direction.FLAT
    sx = run_eval(strat, osc, PositionContext(qty_lots=-2, opened_at=T0, bars_held=2))
    assert sx is not None and sx.direction == Direction.FLAT
    del dip_bars
    with pytest.raises(ValidationError):
        BollingerRsiParams(adx_max_range=Decimal("30"), adx_trend_break=Decimal("30"))


def test_trio_factory_and_universe_mapping() -> None:
    assert isinstance(strategy_factory(TRIO_STRATEGY_IDS[0]), TrendPullbackStrategy)
    assert isinstance(strategy_factory(TRIO_STRATEGY_IDS[1]), DonchianRvolBreakoutStrategy)
    assert isinstance(strategy_factory(TRIO_STRATEGY_IDS[2]), BollingerRsiReversionStrategy)
    with pytest.raises(ValueError):
        strategy_factory("unknown")

    def fake_share(
        t: str,
        cc: str,
        uid: str,
        lot: int = 10,
        sh: bool = True,
        api: bool = True,
        cur: str = "rub",
    ) -> Any:
        return SimpleNamespace(
            uid=uid,
            ticker=t,
            class_code=cc,
            lot=lot,
            min_price_increment=SimpleNamespace(units=0, nano=10000000),
            currency=cur,
            sector="finance",
            short_enabled_flag=sh,
            sell_available_flag=True,
            buy_available_flag=True,
            api_trade_available_flag=api,
            for_qual_investor_flag=False,
        )

    shares = [
        fake_share("SBER", "TQBR", "uid-sber"),
        fake_share("SPBE", "SPBRU", "uid-spbe", sh=False),
        fake_share("GMKN", "TQBR", "uid-gmkn", lot=100, sh=True),
        fake_share("APIOFF", "TQBR", "uid-apioff", api=False),
    ]
    uni, specs, lots, meta, candles = build_universe_from_shares(
        shares, ["SBER", "SPBE", "GMKN", "EUTR", "APIOFF"], timeframe="5m", now=T0
    )
    assert set(uni.tickers_included) == {"SBER", "SPBE", "GMKN"}
    assert {e["ticker"] for e in uni.excluded} == {"EUTR", "APIOFF"}
    # SPBE matched via non-TQBR SPBRU class code
    assert meta["uid-spbe"] == ("SPBE", "SPBRU")
    assert candles[0].interval > 0 and candles[0].bar_seconds == 300
    assert specs["uid-sber"].short_allowed is True
    assert specs["uid-spbe"].short_allowed is False
    assert specs["uid-spbe"].short_list_valid_until is None
    assert lots["uid-gmkn"] == 100
