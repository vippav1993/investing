from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from moex_agent.analytics.market import MarketBarInput, _to_bar_event
from moex_agent.analytics.serialization import api_dict
from moex_agent.analytics.service import _total_return_factors_for_dates
from moex_agent.analytics.ta_library import (
    ENSEMBLE_INDICES,
    BenchmarkContext,
    ConfluenceInputs,
    DividendWindowInput,
    _score_label,
    analyze_stock_bars,
    build_benchmark_context,
    build_indicator_cards,
    build_indicator_series,
    build_trade_plan,
    compute_market_breadth,
    score_confluence,
    structural_levels,
)
from moex_agent.strategies.features import TotalReturnAdjustment, total_return_price_factors


def dec(x: str | int) -> Decimal:
    return Decimal(str(x))


def mk_series(closes: list[Decimal], vol_start: Decimal = Decimal("1000")) -> list[Decimal]:
    return [vol_start] * len(closes)


def make_bars_arrays(
    n: int, base: str = "100", step: str = "0.5", spread: str = "1"
) -> tuple[list[Decimal], list[Decimal], list[Decimal], list[Decimal]]:
    o: list[Decimal] = []
    h: list[Decimal] = []
    lo: list[Decimal] = []
    c: list[Decimal] = []
    for i in range(n):
        cl = dec(base) + dec(step) * dec(i)
        c.append(cl)
        o.append(cl - dec("0.1"))
        h.append(cl + dec(spread))
        lo.append(cl - dec(spread))
    return o, h, lo, c


def test_rsi_atr_adx_on_steady_up_down_and_flat() -> None:
    # Constant range 2.0 and +1 close step: TR is always 2.0 -> Wilder ATR(14) is exactly 2.0.
    o, h, lo, c = [], [], [], []
    for i in range(60):
        cl = dec("100") + dec(i)
        c.append(cl)
        o.append(cl - dec("0.5"))
        h.append(cl + dec("1"))
        lo.append(cl - dec("1"))
    s = build_indicator_series(o, h, lo, c, mk_series(c))
    assert s.rsi14[-1] == dec("100")
    assert s.atr14[-1] is not None and abs(s.atr14[-1] - dec("2")) < dec("1e-20")
    # +DM[0]=0 then 1s, TR=2: s_pdm after 60 bars = 1 - (13/14)^59 -> +DI = 100*s_pdm/2 = 49.36893559...
    assert s.plus_di[-1] is not None and abs(s.plus_di[-1] - dec("49.36893559")) < dec("0.000001")
    # On long 320-bar series converges to theoretical 50
    o3, h3, lo3, c3 = [], [], [], []
    for i in range(320):
        cl3 = dec("100") + dec(i)
        c3.append(cl3)
        o3.append(cl3 - dec("0.5"))
        h3.append(cl3 + dec("1"))
        lo3.append(cl3 - dec("1"))
    s3 = build_indicator_series(o3, h3, lo3, c3, mk_series(c3))
    assert s3.plus_di[-1] is not None and abs(s3.plus_di[-1] - dec("50")) < dec("0.000001")
    assert s.minus_di[-1] == dec("0")
    assert s.adx14[-1] is not None and s.adx14[-1] > dec("95")

    # Down series
    od, hd, ld, cd = [], [], [], []
    for i in range(60):
        cl = dec("200") - dec(i)
        cd.append(cl)
        od.append(cl + dec("0.5"))
        hd.append(cl + dec("1"))
        ld.append(cl - dec("1"))
    sd = build_indicator_series(od, hd, ld, cd, mk_series(cd))
    assert sd.rsi14[-1] == dec("0")
    assert sd.minus_di[-1] is not None and abs(sd.minus_di[-1] - dec("49.36893559")) < dec(
        "0.000001"
    )
    assert sd.adx14[-1] is not None and sd.adx14[-1] > dec("95")

    # Flat closes -> RSI 50
    cf = [dec("100")] * 40
    sf = build_indicator_series(cf, cf, cf, cf, mk_series(cf))
    assert sf.rsi14[-1] == dec("50")
    assert sf.cmf20[-1] == dec("0")
    assert sf.atr14[-1] == dec("0")


def test_bollinger_population_std_and_squeeze_series() -> None:
    closes = [dec(100 + i) for i in range(30)]
    highs = [x + dec("1") for x in closes]
    lows = [x - dec("1") for x in closes]
    s = build_indicator_series(closes, highs, lows, closes, mk_series(closes))
    seg = closes[-20:]
    mean = sum(seg) / dec(20)
    var = sum(((x - mean) * (x - mean) for x in seg), dec(0)) / dec(20)
    sd = var.sqrt()
    assert s.bb_mid[-1] == mean
    assert s.bb_up[-1] is not None and abs(s.bb_up[-1] - (mean + dec(2) * sd)) < dec("1e-20")
    assert s.bb_low[-1] is not None and abs(s.bb_low[-1] - (mean - dec(2) * sd)) < dec("1e-20")
    # Steady +1 linear ramp with tiny H/L spread produces constant BB width -> percentile is defined 0..100
    assert s.bb_width_percentile[-1] is not None
    assert dec(0) <= s.bb_width_percentile[-1] <= dec(100)


def test_volume_cmf_rvol_obv_mfi_formulas() -> None:
    n = 40
    h = [dec("110")] * n
    lo = [dec("100")] * n
    c = [dec("110")] * n  # close at high -> mfm = +1
    v = [dec("100")] * n
    s = build_indicator_series(c, h, lo, c, v)
    assert s.cmf20[-1] == dec("1")

    c_low = [dec("100")] * n
    s_low = build_indicator_series(c_low, h, lo, c_low, v)
    assert s_low.cmf20[-1] == dec("-1")

    # RVOL20 uses previous 20 bars only (shift(1)): last vol 300, prior 20 vols 100 -> 3.0 exact
    v2 = [dec("100")] * 39 + [dec("300")]
    c2 = [dec("100") + dec(i) for i in range(40)]
    s2 = build_indicator_series(c2, [x + dec("1") for x in c2], [x - dec("1") for x in c2], c2, v2)
    assert s2.rvol20[-1] == dec("3")

    # OBV normalized change 10 bars: all 10 last bars up with vol=200, prior 20 mean vol = 100
    v3 = [dec("100")] * 30 + [dec("200")] * 10
    # need n >= 20 and n >= 30 for consistent v window: use 50 bars
    v3 = [dec("100")] * 40 + [dec("200")] * 10
    c3 = [dec("100") + dec(i) for i in range(50)]
    s3 = build_indicator_series(c3, [x + dec("1") for x in c3], [x - dec("1") for x in c3], c3, v3)
    obv_now = s3.obv[-1]
    obv_prev10 = s3.obv[-11]
    mean_v20 = sum(v3[-20:], dec(0)) / dec(20)
    assert obv_now is not None and obv_prev10 is not None
    expected_obv_norm = (obv_now - obv_prev10) / (dec(10) * mean_v20)
    # Last 10 bars up at vol 200 -> obv diff = 10 * 200 = 2000; mean_v20 = (10*100+10*200)/20 = 150
    assert expected_obv_norm == dec(2000) / (dec(10) * dec(150))

    # MFI with strictly increasing typical price -> MFI = 100
    tp_up = [dec(100 + i) for i in range(30)]
    sm = build_indicator_series(tp_up, tp_up, tp_up, tp_up, mk_series(tp_up, dec("500")))
    assert sm.mfi14[-1] == dec("100")


def test_stoch_roc_cci_ranges_and_values() -> None:
    n = 80
    o, h, lo, c = make_bars_arrays(n, "100", "0.5", "1")
    s = build_indicator_series(o, h, lo, c, mk_series(c))
    assert s.stoch_k[-1] is not None and s.stoch_d[-1] is not None
    # Monotonically rising closes near top of 14-bar range -> slow %K high
    assert s.stoch_k[-1] > dec("70")
    assert s.roc20[-1] is not None
    expected_roc20 = (c[-1] / c[-21] - dec(1)) * dec(100)
    assert abs(s.roc20[-1] - expected_roc20) < dec("1e-20")
    assert s.cci20[-1] is not None and s.cci20[-1] > dec("0")


def test_supertrend_psar_and_ichimoku_shift_rules() -> None:
    n = 150
    o, h, lo, c = make_bars_arrays(n, "100", "1", "1.5")
    # Add crash on last 8 bars well beyond 3*ATR band
    for k in range(8):
        idx = n - 8 + k
        c[idx] = c[idx] - dec(8) * dec(k + 1)
        o[idx] = c[idx] + dec(1)
        h[idx] = c[idx] + dec(1.5)
        lo[idx] = c[idx] - dec(1.5)
    s = build_indicator_series(o, h, lo, c, mk_series(c))
    assert s.supertrend_dir[-1] == -1
    stl = s.supertrend_line[-1]
    assert stl is not None and stl > c[-1]
    assert s.psar_dir[-1] == -1

    # Pure rising series stays supertrend +1 and psar_dir +1 with line below price
    s_up = build_indicator_series(o[:100], h[:100], lo[:100], c[:100], mk_series(c[:100]))
    assert s_up.supertrend_dir[-1] == 1
    assert s_up.psar_dir[-1] == 1
    assert s_up.supertrend_line[-1] is not None and s_up.supertrend_line[-1] < c[99]

    # Ichimoku displaced cloud at bar t uses values from t-26
    s_ic = build_indicator_series(o[:100], h[:100], lo[:100], c[:100], mk_series(c[:100]))
    t = 90
    sa = s_ic.span_a[t]
    sb = s_ic.span_b[t]
    assert sa is not None and s_ic.tenkan[t - 26] is not None and s_ic.kijun[t - 26] is not None
    tk26, kj26 = s_ic.tenkan[t - 26], s_ic.kijun[t - 26]
    assert tk26 is not None and kj26 is not None
    expected_a = (tk26 + kj26) / dec(2)
    assert abs(sa - expected_a) < dec("1e-20")
    raw_b_seg_h = s_ic.highs[t - 77 : t - 25]
    raw_b_seg_l = s_ic.lows[t - 77 : t - 25]
    assert len(raw_b_seg_h) == 52
    expected_b = (max(raw_b_seg_h) + min(raw_b_seg_l)) / dec(2)
    assert sb is not None and abs(sb - expected_b) < dec("1e-20")
    # Card 6 available exactly at >= 78 bars (52 + 26)
    s77 = build_indicator_series(o[:77], h[:77], lo[:77], c[:77], mk_series(c[:77]))
    s78 = build_indicator_series(o[:78], h[:78], lo[:78], c[:78], mk_series(c[:78]))
    assert s77.span_b[-1] is None
    assert s78.span_b[-1] is not None


def test_donchian_excludes_current_bar_in_cards() -> None:
    n = 60
    o = [dec("99")] * n
    h = [dec("100")] * n
    lo = [dec("90")] * n
    c = [dec("99")] * n
    # Prior 20 bars highs = 100, current bar breaks above with high 150, close 145
    h[-1] = dec("150")
    o[-1] = dec("101")
    lo[-1] = dec("101")
    c[-1] = dec("145")
    s = build_indicator_series(o, h, lo, c, mk_series(c))
    lv = structural_levels(h, lo, s.atr14[-1], c[-1])
    bm = BenchmarkContext(available=False)
    cards = build_indicator_cards(
        s,
        levels=lv,
        benchmark=bm,
        breadth=None,
        rs20_pp=None,
        rs60_pp=None,
        obv_chg10_norm=None,
        vwap20=None,
        avwap=None,
        avwap_bars_ago=None,
        turnovers_rub=[dec("500000000")] * n,
    )
    d_card = cards[17]
    assert d_card["index"] == 18
    assert d_card["metrics"]["donchian20_high"] == dec("100.0000")
    assert "Пробой верхней" in d_card["signal_ru"]


def test_sma_card_label_and_interpretation_match_price_between_ma50_and_ma200() -> None:
    # Rise 80 -> 160 over 210 bars, then pull back to ~142 over 15 bars: SMA200 ~129, price 142, SMA50 ~152.
    closes = [dec(80) + dec("0.38") * dec(i) for i in range(210)]
    closes += [dec("160") - dec("1.2") * dec(k + 1) for k in range(15)]
    highs = [x + dec("1") for x in closes]
    lows = [x - dec("1") for x in closes]
    s = build_indicator_series(closes, highs, lows, closes, mk_series(closes))
    sma50_v, sma200_v = s.sma50[-1], s.sma200[-1]
    assert sma50_v is not None and sma200_v is not None
    assert closes[-1] < sma50_v
    assert sma200_v < closes[-1]
    lv = structural_levels(highs, lows, s.atr14[-1], closes[-1])
    cards = build_indicator_cards(
        s,
        levels=lv,
        benchmark=BenchmarkContext(available=False),
        breadth=None,
        rs20_pp=None,
        rs60_pp=None,
        obv_chg10_norm=None,
        vwap20=None,
        avwap=None,
        avwap_bars_ago=None,
        turnovers_rub=[dec("500000000")] * len(closes),
    )
    c1 = cards[0]
    assert "под SMA50" in c1["signal_ru"]
    assert "ниже SMA50" in c1["interpretation_ru"]
    assert "выше SMA200" in c1["interpretation_ru"]


def test_library_20_cards_anti_double_count_and_json_safety() -> None:
    o, h, lo, c = make_bars_arrays(280, "100", "0.4", "1.2")
    v = [dec(10000 + (i % 7) * 300) for i in range(280)]
    tov = [dec("400000000")] * 280
    bm = build_benchmark_context(
        [dec(2000 + i) for i in range(280)],
        [dec(2000 + i + 10) for i in range(280)],
        [dec(2000 + i - 10) for i in range(280)],
    )
    r = analyze_stock_bars(
        opens=o,
        highs=h,
        lows=lo,
        closes=c,
        vols_adj=v,
        turnovers_rub=tov,
        lot_size=10,
        benchmark=bm,
        dividend=DividendWindowInput(
            info_ru="тестовая заметка по дивидендам", source_status_ru="тест-источник"
        ),
    )
    inds = r["indicators"]
    assert len(inds) == 20
    assert [x["index"] for x in inds] == list(range(1, 21))
    ens = [x["index"] for x in inds if x["role_in_ensemble"] == "ensemble"]
    assert len(ens) == 8
    assert set(ens) == set(ENSEMBLE_INDICES)
    for card in inds:
        assert card["group_ru"] and card["role_label_ru"] and card["role_reason_ru"]
        assert card["interpretation_ru"] and card["value_text_ru"]
    payload = api_dict({"row": r, "breadth": compute_market_breadth([r], benchmark=bm)})
    txt = json.dumps(payload, ensure_ascii=False)
    assert "E+" not in txt and "E-" not in txt
    assert payload["row"]["confluence"]["score_is_probability"] is False
    assert payload["row"]["plan_short"]["at_close"]["short_trading_enabled_in_contour"] is False
    assert payload["row"]["plan_long"]["at_close"]["is_conditional_not_market_order"] is True


def base_score_inputs(**overrides: object) -> ConfluenceInputs:
    vals: dict[str, object] = {
        "close": dec("105"),
        "prev_close": dec("104"),
        "sma20": dec("104"),
        "sma50": dec("102"),
        "sma200": dec("100"),
        "sma50_10d_ago": dec("101"),
        "supertrend_dir": 1,
        "macd_hist": dec("0.5"),
        "macd_hist_prev": dec("0.4"),
        "rsi14": dec("55"),
        "stoch_k": dec("60"),
        "stoch_d": dec("50"),
        "plus_di": dec("25"),
        "minus_di": dec("15"),
        "adx14": dec("28"),
        "atr14": dec("2"),
        "ret20_pct": dec("5"),
        "supports": (dec("102"),),
        "resistances": (dec("115"),),
        "cmf20": dec("0.1"),
        "obv_chg10_norm": dec("0.1"),
        "rvol20": dec("1.5"),
        "adv_turnover_20d_mln": dec("500"),
        "market_close": dec("2100"),
        "market_sma50": dec("2050"),
        "market_plus_di": dec("25"),
        "market_minus_di": dec("15"),
        "rs20_pp": dec("3"),
    }
    vals.update(overrides)
    return ConfluenceInputs(**vals)  # type: ignore[arg-type]


def test_score_block1_trend_max30_and_symmetry() -> None:
    r = score_confluence(base_score_inputs())
    assert r["blocks_long"]["trend"] == 30
    assert r["blocks_short"]["trend"] == 0

    r2 = score_confluence(
        base_score_inputs(
            close=dec("90"),
            sma20=dec("95"),
            sma50=dec("100"),
            sma200=dec("105"),
            sma50_10d_ago=dec("101"),
            supertrend_dir=-1,
        )
    )
    assert r2["blocks_short"]["trend"] == 30
    assert r2["blocks_long"]["trend"] == 0


def test_score_block2_momentum_exact_branches() -> None:
    # Strong bull: MACD hist>0 rising (+5), RSI 55 (+5), Stoch K>D & K<85 (+5), +DI>-DI & ADX>=20 (+5) = 20
    r = score_confluence(base_score_inputs())
    assert r["blocks_long"]["momentum"] == 20

    # MACD > 0 but falling -> +3; RSI 45 -> +3; Stoch K=90 >D -> 0; +DI > -DI with ADX=15 -> +2
    r2 = score_confluence(
        base_score_inputs(
            macd_hist=dec("0.2"),
            macd_hist_prev=dec("0.5"),
            rsi14=dec("45"),
            stoch_k=dec("90"),
            stoch_d=dec("80"),
            adx14=dec("15"),
        )
    )
    assert r2["blocks_long"]["momentum"] == 3 + 3 + 0 + 2

    # RSI boundaries long: 48 -> +5, 47.9 -> +3, 68 -> +5, 68.1 -> +3, 74 -> +3, 74.1 -> 0
    for rv, expected in [
        (48, 5),
        (47.9, 3),
        (40, 3),
        (39.9, 0),
        (68, 5),
        (68.1, 3),
        (74, 3),
        (74.1, 0),
    ]:
        r_sub = score_confluence(
            base_score_inputs(
                macd_hist=dec("-0.5"),
                macd_hist_prev=dec("-0.2"),
                rsi14=dec(str(rv)),
                stoch_k=dec("90"),
                stoch_d=dec("95"),
                plus_di=dec("10"),
                minus_di=dec("30"),
                adx14=dec("10"),
            )
        )
        assert r_sub["blocks_long"]["momentum"] == expected, f"RSI {rv}"


def test_score_block3_location_rr_and_extension() -> None:
    # close=105, atr=2, sma20=104, s1=102 (dist 3 <= 1.2*2=2.4? 105-102=3 > 2.4 -> not S1 proximity; use s1=103.5 dist 1.5 <=2.4)
    r_s1 = score_confluence(
        base_score_inputs(supports=(dec("103.5"),), resistances=(dec("115"),), sma20=dec("100"))
    )
    # S1 proximity +7, R:R to R1: rr = (115-105)/stop_dist. s1_fb=103.5 -> (105-103.5)+0.3*2=1.5+0.6=2.1 -> stop=max(3, min(6,2.1))=3
    # rr = 10/3 = 3.33 >= 2 -> +7; ext_l = (105-100)/2 = 2.5 > 2.2 -> 0 => loc = 14
    assert r_s1["blocks_long"]["location"] == 14

    # Close above SMA20 within 1.5 ATR, far from S1 -> +3 fallback, R:R 1.4 -> +4, ext <=2.2 -> +6 => 13
    # s1_fb=95 -> (105-95)+0.6 = 10.6 -> min(6, 10.6)=6 -> stop=6; rr=(108-105)/6=0.5 -> 0 for R:R! Use R=112 -> (112-105)/6 = 1.166 < 1.3.
    # Construct resistance giving rr = 1.4 with stop=6: r = 105 + 8.4 = 113.4
    r_mid2 = score_confluence(
        base_score_inputs(
            close=dec("105"), sma20=dec("104"), supports=(dec("95"),), resistances=(dec("113.4"),)
        )
    )
    # proximity: c-s1 (105-95=10) > 2.4; (c-sma20)=1 <= 3 and >=0 -> +3. R:R = 8.4/6 = 1.4 in [1.3,2) -> +4. ext_l=1/2=0.5 <=2.2 -> +6 => 13
    assert r_mid2["blocks_long"]["location"] == 13

    # Open space above all 120d resistances -> +7 for R:R branch
    r_open = score_confluence(
        base_score_inputs(resistances=(), supports=(dec("95"),), sma20=dec("104"))
    )
    assert r_open["blocks_long"]["location"] == 3 + 7 + 6


def test_score_block4_volume_and_block5_market_rs_h1() -> None:
    r = score_confluence(base_score_inputs())
    # CMF 0.1 > 0.05 (+5), OBV norm 0.1 > 0.05 (+5), RVol 1.5 >= 1.3 & close 105 > prev 104 (+5) = 15
    assert r["blocks_long"]["volume"] == 15
    # Market bull +6, RS 3 > 0 +5, H1 missing fixed +2 -> 13
    assert r["blocks_long"]["market_sector_h1"] == 13

    # RVol 1.4 but price down -> short +5 on RVol branch, long falls to +3 (RVol >= 0.9)
    r_dn = score_confluence(base_score_inputs(close=dec("103"), prev_close=dec("104")))
    assert r_dn["blocks_long"]["volume"] >= 3  # +3 from RVol>=0.9 branch even on down day

    # RS boundaries exact: long RS=0 -> +1, RS=-2 -> 0; short RS=0 -> +1, RS=2 -> 0, RS=-0.1 -> +5
    def market_pts(rs: str | None, short: bool = False) -> int:
        rr = score_confluence(
            base_score_inputs(
                close=dec("100"),
                sma20=dec("100"),
                sma50=dec("100"),
                sma200=dec("100"),
                supertrend_dir=1,
                macd_hist=dec("0.1"),
                macd_hist_prev=dec("0.1"),
                rsi14=dec("30") if short else dec("20"),
                stoch_k=dec("10"),
                stoch_d=dec("10"),
                plus_di=dec("10"),
                minus_di=dec("10"),
                cmf20=dec("0"),
                obv_chg10_norm=dec("0"),
                rvol20=dec("0.5"),
                rs20_pp=dec(rs) if rs is not None else None,
                supports=(dec("90"),),
                resistances=(dec("110"),),
            )
        )
        # isolate market block contribution beyond neutral fill by comparing against rs20_pp=None baseline
        return int(rr["blocks_short" if short else "blocks_long"]["market_sector_h1"])

    base_l = market_pts(None)
    base_s = market_pts(None, short=True)
    assert market_pts("0.1") - base_l == 5
    assert market_pts("0") - base_l == 1
    assert market_pts("-2") - base_l == 0
    assert market_pts("-0.1", short=True) - base_s == 5
    assert market_pts("0", short=True) - base_s == 1
    assert market_pts("2", short=True) - base_s == 0

    # H1 provided -> +4 bull H1 for Long, +4 bear H1 for Short (max 6+5+4=15)
    r_h1 = score_confluence(
        base_score_inputs(h1_rsi14=dec("60"), h1_close=dec("105"), h1_ema20=dec("100"))
    )
    assert r_h1["blocks_long"]["market_sector_h1"] == 15
    assert r_h1["h1_points_long"] == 4 and r_h1["h1_points_short"] == 1


def test_score_labels_thresholds_and_independence() -> None:
    assert _score_label(78, 68, []) == "A: сильный сетап"
    assert _score_label(78, 69, []) == "B: рабочий сетап / условный вход"  # diff=9 <10, >=8
    assert _score_label(77, 67, []) == "B: рабочий сетап / условный вход"
    assert _score_label(65, 57, []) == "B: рабочий сетап / условный вход"
    assert _score_label(65, 58, []) == "WATCH: наблюдение, ждать триггер"
    assert _score_label(50, 10, []) == "WATCH: наблюдение, ждать триггер"
    assert _score_label(49, 0, []) == "Нет преимущества"
    assert _score_label(95, 10, ["LOW_LIQUIDITY"]) == "NO_TRADE (вето)"

    # Independence: mixed inputs can produce both scores high such that L + S != 100.
    r = score_confluence(
        base_score_inputs(
            close=dec("105"),
            sma20=dec("103"),
            sma50=dec("104"),
            sma200=dec("100"),
            supertrend_dir=1,
            rsi14=dec("55"),
            plus_di=dec("20"),
            minus_di=dec("18"),
            adx14=dec("22"),
            supports=(dec("104"),),
            resistances=(dec("107"),),
            rvol20=dec("1.4"),
            prev_close=dec("103"),
        )
    )
    assert 0 <= r["long_score"] <= 100 and 0 <= r["short_score"] <= 100
    assert r["long_score"] + r["short_score"] != 100


def test_score_penalties_exact_thresholds_and_amounts() -> None:
    # Overextended long via ret20 > 20 -> -7
    r1 = score_confluence(base_score_inputs(ret20_pct=dec("20.1")))
    codes_l = {p["code"]: p["points"] for p in r1["penalties_long"]}
    assert codes_l.get("OVEREXTENDED_LONG") == -7
    r1b = score_confluence(base_score_inputs(ret20_pct=dec("20")))
    assert "OVEREXTENDED_LONG" not in {p["code"] for p in r1b["penalties_long"]}

    # Overextended short via ret20 < -16 -> -9
    r2 = score_confluence(base_score_inputs(ret20_pct=dec("-16.5")))
    assert {p["code"]: p["points"] for p in r2["penalties_short"]}.get("OVEREXTENDED_SHORT") == -9
    r2b = score_confluence(base_score_inputs(ret20_pct=dec("-16")))
    assert "OVEREXTENDED_SHORT" not in {p["code"] for p in r2b["penalties_short"]}

    # Extreme RSI + stretch both required
    # ext_l = (c - sma20)/atr = (105 - 99.4)/2 = 2.8 > 2.5, rsi 79 -> -8
    r3 = score_confluence(base_score_inputs(sma20=dec("99.4"), rsi14=dec("79"), atr14=dec("2")))
    assert {p["code"] for p in r3["penalties_long"]} >= {"EXTREME_RSI_STRETCH_LONG"}
    r3b = score_confluence(base_score_inputs(sma20=dec("99.4"), rsi14=dec("78"), atr14=dec("2")))
    assert "EXTREME_RSI_STRETCH_LONG" not in {p["code"] for p in r3b["penalties_long"]}

    # Turnover 100-200 -> -10 both, no LOW_LIQUIDITY; <100 -> veto LOW_LIQUIDITY and no 100-200 penalty
    r100 = score_confluence(base_score_inputs(adv_turnover_20d_mln=dec("100")))
    assert r100["penalty_long_points"] >= 10
    assert "LOW_LIQUIDITY" not in r100["veto_flags"]
    r200 = score_confluence(base_score_inputs(adv_turnover_20d_mln=dec("200")))
    assert {p["code"] for p in r200["penalties_long"]} >= {"THIN_TURNOVER_100_200M"}
    r2001 = score_confluence(base_score_inputs(adv_turnover_20d_mln=dec("200.1")))
    assert "THIN_TURNOVER_100_200M" not in {p["code"] for p in r2001["penalties_long"]}

    # Spread > 60 -> -8 when provided, never invented when None
    r_sp = score_confluence(base_score_inputs(spread_bps=dec("61")))
    assert (
        r_sp["penalty_long_points"] - score_confluence(base_score_inputs())["penalty_long_points"]
        == 8
    )


def test_score_vetoes_caps_windows_and_already_ex() -> None:
    # LOW_LIQUIDITY cap 45 and NO_TRADE label even on strong bull input
    r_low = score_confluence(base_score_inputs(adv_turnover_20d_mln=dec("50")))
    assert r_low["long_score"] <= 45 and r_low["short_score"] <= 45
    assert (
        r_low["label_long_ru"] == "NO_TRADE (вето)" and r_low["label_short_ru"] == "NO_TRADE (вето)"
    )
    assert (
        "LOW_LIQUIDITY" in r_low["long_veto_flags"] and "LOW_LIQUIDITY" in r_low["short_veto_flags"]
    )

    # Unknown ADV is fail-closed LOW_LIQUIDITY
    r_none = score_confluence(base_score_inputs(adv_turnover_20d_mln=None))
    assert "LOW_LIQUIDITY" in r_none["veto_flags"]

    # Asymmetric window: 5 cal days and 4 main sessions -> Long not div-vetoed, Short div-vetoed (<=7)
    r5 = score_confluence(
        base_score_inputs(div_days_to_ex_cal=5, div_main_sessions_to_ex=4, div_already_ex=False)
    )
    assert "DIV_WINDOW_LONG" not in r5["long_veto_flags"]
    assert "DIV_WINDOW_SHORT" in r5["short_veto_flags"]
    assert r5["label_short_ru"] == "NO_TRADE (вето)"
    assert r5["label_long_ru"] != "NO_TRADE (вето)"  # Long score may differ, but not vetoed
    assert "DIV_WINDOW_PENALTY_LONG" not in {p["code"] for p in r5["penalties_long"]}
    assert "DIV_WINDOW_PENALTY_SHORT" in {p["code"] for p in r5["penalties_short"]}

    # Long main-session rule: 4 cal days (>3) but 2 main sessions (<=2) -> Long div veto
    rms = score_confluence(
        base_score_inputs(div_days_to_ex_cal=4, div_main_sessions_to_ex=2, div_already_ex=False)
    )
    assert "DIV_WINDOW_LONG" in rms["long_veto_flags"]

    # already_ex=True disables dividend veto even with tiny days value
    rex = score_confluence(
        base_score_inputs(div_days_to_ex_cal=1, div_main_sessions_to_ex=1, div_already_ex=True)
    )
    assert "DIV_WINDOW_LONG" not in rex["long_veto_flags"]
    assert "DIV_WINDOW_SHORT" not in rex["short_veto_flags"]
    assert "DIV_WINDOW_PENALTY_LONG" not in {p["code"] for p in rex["penalties_long"]}


def test_structural_levels_clustering_and_right_edge_no_lookahead() -> None:
    n = 100
    highs: list[Decimal] = []
    lows: list[Decimal] = []
    # Oscillating series around 100..110 with clear repeating peaks near 110 and troughs near 100
    for i in range(n):
        phase = i % 10
        base = dec("100") + dec(phase) if phase <= 5 else dec("105") - dec(phase - 5)
        highs.append(base + dec("0.5"))
        lows.append(base - dec("0.5"))
    # Put massive one-off spike in last bar (index 99) — cannot be confirmed pivot (needs 3 bars right)
    highs[-1] = dec("999")
    # Peaks sit at 105.5 and troughs at 99.5; set reference price mid-range (104) away from levels.
    lv = structural_levels(highs, lows, dec("2"), dec("104"), k=3, window=120)
    sups = lv["supports"]
    ress = lv["resistances"]
    assert len(sups) <= 3 and len(ress) <= 3
    assert all(x < dec("104") - dec("0.5") for x in sups)
    assert all(r > dec("104") + dec("0.5") for r in ress)
    assert sups == sorted(sups, reverse=True)
    assert ress == sorted(ress)
    assert all(r < dec("900") for r in ress)
    assert lv["resistances_detail"] and "touches" in lv["resistances_detail"][0]


def test_build_trade_plan_stop_corridor_rr_gate_lots_and_veto_zero_size() -> None:
    # Tight support at p-0.5*ATR -> stop distance floored to 1.5 ATR
    p_tight = build_trade_plan(
        side="LONG",
        entry_ref=dec("100"),
        atr14=dec("2"),
        supports=(dec("99"),),
        resistances=(dec("110"),),
        lot_size=1,
    )
    assert p_tight["stop_distance_atr"] == dec("1.50")
    assert p_tight["stop_loss"] == dec("97.0000")

    # Far support at p-10*ATR -> stop distance capped to 3.0 ATR
    p_wide = build_trade_plan(
        side="LONG",
        entry_ref=dec("100"),
        atr14=dec("2"),
        supports=(dec("80"),),
        resistances=(dec("110"),),
        lot_size=1,
    )
    assert p_wide["stop_distance_atr"] == dec("3.00")

    # R:R gate: resistance at 101 (only 0.5R away) -> WATCH and target explicitly marked CALC_2R
    p_rr = build_trade_plan(
        side="LONG",
        entry_ref=dec("100"),
        atr14=dec("2"),
        supports=(dec("99"),),
        resistances=(dec("101"),),
        lot_size=10,
    )
    assert p_rr["decision"] == "WATCH"
    assert p_rr["target_source"] == "CALC_2R"
    assert "расчётная цель 2R" in p_rr["target_source_ru"]
    assert (
        p_rr["position_shares"] % 10 == 0 and p_rr["position_lots"] * 10 == p_rr["position_shares"]
    )
    assert p_rr["is_conditional_not_market_order"] is True

    # Notional cap 15% binds over risk budget on tight stop: equity 1m, price 1000, stop 985 -> dist 15 (<15 notional cap 150k/1000=150 sh)
    p_cap = build_trade_plan(
        side="LONG",
        entry_ref=dec("1000"),
        atr14=dec("2"),
        supports=(dec("985"),),
        resistances=(dec("1060"),),
        lot_size=1,
        equity_rub=dec("1000000"),
        risk_pct=dec("0.5"),
        max_pos_pct=dec("15"),
    )
    # stop_dist = max(3, min(6, (1000-985)+0.6)) -> (15+0.6)=15.6 -> min(6,15.6)=6 -> stop dist 6! shares_by_risk = 5000/6 = 833, max_shares = 150000/1000 = 150 -> 150 shares
    assert p_cap["position_shares"] == 150
    assert p_cap["notional_rub"] == dec("150000.00")

    # Veto -> NO_TRADE and zero position size/notional/risk
    p_veto = build_trade_plan(
        side="LONG",
        entry_ref=dec("100"),
        atr14=dec("2"),
        supports=(dec("95"),),
        resistances=(dec("120"),),
        lot_size=10,
        side_veto_flags=("LOW_LIQUIDITY",),
    )
    assert p_veto["decision"] == "NO_TRADE"
    assert p_veto["position_lots"] == 0 and p_veto["position_shares"] == 0
    assert p_veto["notional_rub"] == dec("0.00")


def test_fast_factor_helper_equals_reference_total_return_price_factors() -> None:
    base_d = date(2026, 1, 10)
    dates = [base_d + timedelta(days=i * 2) for i in range(25)]
    as_of = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)
    adjustments = [
        TotalReturnAdjustment(
            ex_date=date(2026, 2, 1),
            factor=dec("0.9"),
            available_ts=datetime(2026, 1, 20, tzinfo=UTC),
        ),
        TotalReturnAdjustment(
            ex_date=date(2026, 2, 20),
            factor=dec("0.5"),
            available_ts=datetime(2026, 2, 1, tzinfo=UTC),
        ),
        # Future availability -> ignored by both
        TotalReturnAdjustment(
            ex_date=date(2026, 2, 10),
            factor=dec("0.8"),
            available_ts=datetime(2026, 3, 20, tzinfo=UTC),
        ),
        # Future ex_date (> asof local date) -> ignored by both
        TotalReturnAdjustment(
            ex_date=date(2026, 5, 1),
            factor=dec("0.7"),
            available_ts=datetime(2026, 1, 1, tzinfo=UTC),
        ),
    ]
    fast = _total_return_factors_for_dates(dates, adjustments, as_of, date(2026, 4, 1))
    inputs = []
    events = []
    for d in dates:
        st = datetime(d.year, d.month, d.day, 7, 0, tzinfo=UTC)
        mbi = MarketBarInput(
            instrument_uid="u1",
            timeframe="1d",
            ticker="AAA",
            class_code="TQBR",
            start_ts=st,
            end_ts=st + timedelta(hours=8),
            available_ts=st + timedelta(hours=8),
            open=dec("100"),
            high=dec("102"),
            low=dec("99"),
            close=dec("101"),
            volume_lots=100,
            is_stale=False,
            source="ISS",
        )
        inputs.append(mbi)
        events.append(_to_bar_event(mbi))
    ref = total_return_price_factors(events, adjustments, as_of)
    assert fast == ref
