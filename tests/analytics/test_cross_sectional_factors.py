from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal

from moex_agent.analytics.cross_sectional_factors import (
    build_cash_hurdle,
    build_plan_cash_compare,
    compute_cross_sectional_factors,
    percentile_scores_0_100,
    stock_factor_metrics,
    summarize_sector_concentration,
)
from moex_agent.analytics.serialization import api_dict
from moex_agent.analytics.service import (
    _dividend_window_for_instrument,
    lightweight_context_payload,
)


def _bars(closes: list[str], values: list[str] | None = None) -> list[dict[str, object]]:
    d0 = date(2025, 1, 1)
    out: list[dict[str, object]] = []
    for i, c in enumerate(closes):
        out.append(
            {
                "d": (d0 + timedelta(days=i)).isoformat(),
                "close": Decimal(c),
                "value_rub": Decimal(values[i]) if values is not None else None,
            }
        )
    return out


def test_percentile_scores_ties_none_and_order_invariance() -> None:
    vals = [Decimal("10"), Decimal("20"), Decimal("20"), Decimal("30")]
    got = percentile_scores_0_100(vals)
    assert got == [Decimal("25"), Decimal("62.5"), Decimal("62.5"), Decimal("100")]

    with_none = percentile_scores_0_100([None, Decimal("10"), Decimal("30")])
    assert with_none == [None, Decimal("50"), Decimal("100")]

    rev = percentile_scores_0_100(list(reversed(vals)))
    assert list(reversed(rev)) == got
    assert percentile_scores_0_100([Decimal("5"), Decimal("5")]) == [
        Decimal("75"),
        Decimal("75"),
    ]
    assert percentile_scores_0_100([None, None]) == [None, None]


def test_stock_factor_metrics_windows_and_no_future_leakage() -> None:
    closes = [f"{Decimal('100') * (Decimal('1.01') ** i):.6f}" for i in range(300)]
    values = ["100000000"] * 300
    full = _bars(closes, values)
    m = stock_factor_metrics(full)
    assert m["mom_21"] is not None and m["mom_126"] is not None and m["mom_252"] is not None
    assert m["vol_20_ann"] is not None and m["vol_20_ann"] < Decimal("0.001")
    assert abs(m["min_ret_20"] - Decimal("0.01")) < Decimal("0.000001")
    assert m["amihud_bps_per_mln"] is not None and m["amihud_exact_days"] == 20

    m_short = stock_factor_metrics(full[:100])
    assert m_short["mom_126"] is None and m_short["mom_252"] is None
    assert m_short["high_252_dist"] is not None

    # Mutating bars AFTER cutoff must not change metrics computed on bars up to cutoff.
    cut = 250
    future_mutated = [dict(b) for b in full]
    for i in range(cut, len(future_mutated)):
        future_mutated[i]["close"] = Decimal(str(future_mutated[i]["close"])) * Decimal("3.7")
        future_mutated[i]["value_rub"] = Decimal("99999999999")
    assert stock_factor_metrics(future_mutated[:cut]) == stock_factor_metrics(full[:cut])

    no_val = _bars(closes, None)
    m_nv = stock_factor_metrics(no_val)
    assert m_nv["amihud_bps_per_mln"] is None and m_nv["amihud_exact_days"] == 0


def test_compute_cross_sectional_factors_ranking_and_eligibility() -> None:
    # Steady riser with low volatility vs flat volatile vs weak downtrend.
    steady = [f"{Decimal('100') + Decimal('0.5') * i:.4f}" for i in range(300)]
    volatile_flat = [
        f"{Decimal('100') + (Decimal('8') if i % 2 == 0 else Decimal('-8')):.4f}"
        for i in range(300)
    ]
    weak = [f"{Decimal('200') - Decimal('0.6') * i:.4f}" for i in range(300)]
    # Give volatile_flat exact value_rub as well.
    by_t = {
        "STEADY": _bars(steady, ["500000000"] * 300),
        "VOLAT": _bars(volatile_flat, ["500000000"] * 300),
        "WEAK": _bars(weak, ["500000000"] * 300),
        "TOO_SHORT": _bars(steady[:15], ["500000000"] * 15),
    }
    # Reverse insertion order: result must be keyed by ticker and not depend on input order.
    rev_by_t = dict(reversed(list(by_t.items())))
    res = compute_cross_sectional_factors(by_t)
    res_rev = compute_cross_sectional_factors(rev_by_t)
    assert res == res_rev

    assert res["STEADY"]["factor_rank"] == 1
    assert res["WEAK"]["factor_rank"] is not None
    assert res["TOO_SHORT"]["eligible"] is False
    assert res["TOO_SHORT"]["factor_rank"] is None and res["TOO_SHORT"]["factor_score"] is None
    assert Decimal("0") <= res["STEADY"]["factor_score"] <= Decimal("100")
    assert res["STEADY"]["rev_5d_pct"] is not None  # reference metric present

    js = api_dict({"factors": res})
    s = json.dumps(js, ensure_ascii=False)
    assert "STEADY" in s


def test_cash_hurdle_plan_compare_and_sector_concentration() -> None:
    ch = build_cash_hurdle(Decimal("13.77"), date(2026, 12, 25))
    assert ch["rate_pct"] == Decimal("13.77")
    assert ch["cash_7d_pct"] == Decimal("0.264")
    assert ch["observation_date"] == "2026-12-25"
    assert "RUSFAR" in ch["note_ru"]

    none_ch = build_cash_hurdle(None, None)
    assert none_ch["rate_pct"] is None and none_ch["cash_7d_pct"] is None

    plan = {"entry_ref": Decimal("100"), "tp1": Decimal("103")}
    txt = build_plan_cash_compare(plan, ch)
    assert txt is not None and "+3.00" in txt and "0.264" in txt
    assert build_plan_cash_compare({"entry_ref": Decimal("100"), "tp1": Decimal("99")}, ch) is None
    assert build_plan_cash_compare(plan, none_ch) is None

    pairs = [
        ("банки", 10),
        ("электро", 5),
        ("электро", 1),
        ("секторБ", 2),
        ("электро", 4),
        ("электро", 3),
    ]
    sc = summarize_sector_concentration(pairs, top_n=4)
    # Top-4 ranks are 1,2,3,4 -> 3 электро out of 4, even though электро is not first alphabetically.
    assert sc["n_in_top"] == 4
    assert sc["top_sector_ru"] == "электро" and sc["top_sector_count"] == 3
    assert sc["top_sector_share_pct"] == Decimal("75.0")
    assert summarize_sector_concentration([("а", None)], top_n=20)["n_in_top"] == 0


def test_dividend_window_unverified_and_lightweight_payload_keeps_factors() -> None:
    empty_w = _dividend_window_for_instrument([], [], date(2026, 12, 27), total_known_events=0)
    assert "ни одной записи дивидендов" in str(empty_w.source_status_ru)
    empty_w_none = _dividend_window_for_instrument([], [], date(2026, 12, 27))
    assert "ни одной записи дивидендов" not in str(empty_w_none.source_status_ru)

    ctx = {
        "as_of": "2026-12-27T10:00:00+00:00",
        "market_scanner": {
            "cash_hurdle": {"rate_pct": "13.77", "cash_7d_pct": "0.264"},
            "sector_concentration_top20": {"top_sector_ru": "нефтегаз"},
            "factor_details_by_ticker": {
                "LKOH": {
                    "factor_moex": {"factor_rank": 5, "factor_score": "88.5"},
                    "plan_cash_note_at_close": "проверка",
                }
            },
            "items": [
                {
                    "ticker": "LKOH",
                    "sector_ru": "нефтегаз",
                    "dividend_events_known_total": 2,
                    "indicators": [{"index": 1}],
                    "plan_long": {"at_close": {"tp1": "100"}},
                    "plan_short": {"at_close": {"tp1": "90"}},
                    "confluence": {"blocks_long": {}},
                }
            ],
        },
    }
    lw = lightweight_context_payload(ctx)
    ms = lw["market_scanner"]
    assert ms["cash_hurdle"]["rate_pct"] == "13.77"
    assert ms["sector_concentration_top20"]["top_sector_ru"] == "нефтегаз"
    it = ms["items"][0]
    assert ms["factor_details_by_ticker"]["LKOH"]["factor_moex"]["factor_rank"] == 5
    assert it["sector_ru"] == "нефтегаз"
    assert "indicators" not in it and "plan_long" not in it and "confluence" not in it
    assert "indicators" in ctx["market_scanner"]["items"][0]
