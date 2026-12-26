from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from tests.db.recovery_alert_testkit import MigratedTemplate

from moex_agent.analytics.scenarios import SCENARIO_AUDIT_EVENT_TYPE, build_scenarios_analytics
from moex_agent.analytics.serialization import to_utc
from moex_agent.analytics.service import PostgresAnalyticsService
from moex_agent.core.audit import verify_audit_chain
from moex_agent.research.scenario_journal import (
    ScenarioDecisionInput,
    ScenarioJournalError,
    build_context_snapshot,
    generate_rubric_decisions,
    record_scenario_decision,
)

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def tmpl(admin_db_params: dict[str, object]) -> Any:
    with MigratedTemplate(admin_db_params) as t:
        yield t


def _seed_instrument_and_daily_bars(
    engine: Engine, *, ticker: str = "SBER", bars_count: int = 40
) -> tuple[str, Decimal]:
    uid = f"test-uid-{ticker}-{uuid4().hex[:8]}"
    now = datetime.now(UTC)
    last_day = (now - timedelta(days=2)).date()
    params: list[dict[str, Any]] = []
    last_close = Decimal("0")
    for i in range(bars_count):
        d = last_day - timedelta(days=(bars_count - 1 - i))
        st = datetime(d.year, d.month, d.day, 7, 0, tzinfo=UTC)
        en = datetime(d.year, d.month, d.day, 15, 40, tzinfo=UTC)
        close = Decimal("295") + Decimal(i)
        last_close = close
        params.append(
            {
                "uid": uid,
                "st": st,
                "en": en,
                "o": close - Decimal("1"),
                "h": close + Decimal("3"),
                "l": close - Decimal("4"),
                "c": close,
                "v": 100_000 + i * 100,
                "tsd": d,
                "av": en + timedelta(minutes=5),
            }
        )
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_uid, ticker, class_code, exchange,"
                " currency, asset_type, sector) VALUES (:u, :t, 'TQBR', 'MOEX', 'RUB', 'EQUITY', 'test')"
            ),
            {"u": uid, "t": ticker},
        )
        conn.execute(
            text(
                "INSERT INTO bars (instrument_uid, timeframe, start_ts, end_ts, open, high,"
                " low, close, volume_lots, is_stale, source, trade_session_date, available_ts)"
                " VALUES (:uid, '1d', :st, :en, :o, :h, :l, :c, :v, FALSE, 'ISS', :tsd, :av)"
            ),
            params,
        )
        for k in range(2):
            ch = uuid4().hex + uuid4().hex
            conn.execute(
                text(
                    "INSERT INTO documents (document_id, source, source_url, publisher, title,"
                    " content_text, content_hash, published_ts, ingested_ts, available_ts, tickers)"
                    " VALUES (:id, 'ISS_NEWS', 'https://example.invalid/doc', 'Тест', :title,"
                    " 'Тестовый новостной текст про Сбербанк', :ch, :ts, :ts, :ts,"
                    " ARRAY['SBER']::text[])"
                ),
                {
                    "id": uuid4(),
                    "title": f"Новость теста {k}",
                    "ch": ch,
                    "ts": now - timedelta(hours=5 + k),
                },
            )
    return uid, last_close


def _verify_full_audit_chain(engine: Engine) -> int:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT occurred_at, actor, event_type, trace_id, payload, prev_hash, entry_hash"
                " FROM audit_log ORDER BY audit_seq"
            )
        ).all()
    verify_audit_chain(
        [
            {
                "occurred_at_iso": to_utc(r[0]).isoformat(),
                "actor": r[1],
                "event_type": r[2],
                "trace_id": r[3],
                "payload": r[4],
                "prev_hash": r[5],
                "entry_hash": r[6],
            }
            for r in rows
        ]
    )
    return len(rows)


def test_journal_records_as_nosuperuser_app_role_dedup_and_chain_intact(
    tmpl: MigratedTemplate,
) -> None:
    with tmpl.clone() as (app_e, _own_e):
        _uid, last_close = _seed_instrument_and_daily_bars(app_e)
        item = ScenarioDecisionInput(
            ticker="SBER",
            action_code="BUY",
            horizon_bars=5,
            thesis_ru="Отскок в тренде при нормальном объёме — тестовое решение аналитика.",
            for_reasons=["Цена выше SMA20", "Объём в пределах нормы"],
            against_reasons=["Рынок у границы диапазона"],
            noise_notes=["Новостной фон умеренный"],
            tags=["Трендовый отскок"],
            entry_offset_bps=Decimal("20"),
            author_kind="KIMI_ANALYST",
            client_request_id=f"test-kimi-{uuid4().hex}",
        )
        res1 = record_scenario_decision(app_e, item)
        assert res1["status"] == "RECORDED"
        assert Decimal(str(res1["ref_price"])) == last_close
        limit_p = Decimal(str(res1["entry_limit_price"]))
        stop_p = Decimal(str(res1["invalidation_price"]))
        tgt_p = Decimal(str(res1["target_price"]))
        assert stop_p < limit_p < tgt_p

        res_dup = record_scenario_decision(app_e, item)
        assert res_dup["status"] == "DUPLICATE_IGNORED"
        assert res_dup["decision_id"] == res1["decision_id"]
        assert res_dup["entry_hash"] == res1["entry_hash"]

        w_item = ScenarioDecisionInput(
            ticker="SBER",
            action_code="WATCH",
            thesis_ru="Воздержание из-за шумового новостного фона без подтверждения объёмом.",
            for_reasons=["Риск перекупленности"],
            against_reasons=["Может продолжить рост без нас"],
            noise_notes=["Много вторичных перепечаток одного информационного повода"],
            tags=["Информационный шум — воздержание"],
            author_kind="KIMI_ANALYST",
            client_request_id=f"test-watch-{uuid4().hex}",
        )
        res_w = record_scenario_decision(app_e, w_item)
        assert res_w["status"] == "RECORDED"
        assert res_w["invalidation_price"] is None and res_w["target_price"] is None

        with app_e.connect() as conn:
            n_scen_audit = int(
                conn.execute(
                    text("SELECT count(*) FROM audit_log WHERE event_type = :et"),
                    {"et": SCENARIO_AUDIT_EVENT_TYPE},
                ).scalar_one()
            )
            assert n_scen_audit == 2
            for tbl in ("orders", "order_intents", "signals", "experiment_trials"):
                cnt = int(conn.execute(text(f"SELECT count(*) FROM {tbl}")).scalar_one())  # noqa: S608
                assert cnt == 0, f"{tbl} must remain untouched by decision journal"

        service = PostgresAnalyticsService(app_e)
        out = asyncio.run(build_scenarios_analytics(service, limit=10))
        assert out["live_trading_enabled"] is False
        assert out["scorecard"]["decisions_total"] == 2
        assert out["scorecard"]["evaluated_trades_count"] == 0
        assert out["scorecard"]["win_rate_pct"] is None
        assert out["scorecard"]["by_author"]["KIMI_ANALYST"]["decisions_total"] == 2
        ids = {d["decision_id"] for d in out["decisions"]}
        assert {res1["decision_id"], res_w["decision_id"]} == ids
        statuses = {d["status"] for d in out["decisions"]}
        assert statuses <= {
            "PENDING_ENTRY",
            "ENTRY_NOT_REACHED",
            "PENDING_HORIZON",
            "WATCH_OBSERVING",
            "WATCH_COMPLETED",
        }

        ctx = build_context_snapshot(app_e, tickers=["SBER", "NO_SUCH_TICKER"])
        assert ctx["tickers"][0]["ok"] is True
        assert Decimal(str(ctx["tickers"][0]["ref_price"])) == last_close
        assert ctx["tickers"][0]["metrics"]["docs_ticker_72h_count"] >= 2
        assert len(ctx["tickers"][0]["recent_docs_sample"]) == 2
        assert ctx["tickers"][1]["ok"] is False
        assert ctx["tickers"][1]["error_code"] == "SCENARIO_INSTRUMENT_NOT_FOUND"

        bad_lookup = ScenarioDecisionInput(
            ticker="NO_SUCH_TICKER",
            action_code="BUY",
            thesis_ru="Проверка отказа при отсутствии инструмента в справочнике.",
            for_reasons=["причина"],
            against_reasons=["контр"],
            tags=["тест"],
        )
        with pytest.raises(ScenarioJournalError) as ei2:
            record_scenario_decision(app_e, bad_lookup)
        assert ei2.value.code == "SCENARIO_INSTRUMENT_NOT_FOUND"

        n_audit_verified = _verify_full_audit_chain(app_e)
        assert n_audit_verified >= 2


def test_rubric_generation_is_idempotent_per_day_and_ticker(tmpl: MigratedTemplate) -> None:
    with tmpl.clone() as (app_e, _own_e):
        _seed_instrument_and_daily_bars(app_e, ticker="SBER", bars_count=60)
        cands1 = generate_rubric_decisions(app_e, tickers=["SBER"], limit=1)
        assert len(cands1) == 1
        assert cands1[0].author_kind == "DETERMINISTIC_RUBRIC"
        first_run = [record_scenario_decision(app_e, cands1[0])]
        second_run = [record_scenario_decision(app_e, cands1[0])]
        assert first_run[0]["status"] == "RECORDED"
        assert second_run[0]["status"] == "DUPLICATE_IGNORED"
        assert _verify_full_audit_chain(app_e) >= 1


def test_completed_outcome_computed_from_post_decision_bars(tmpl: MigratedTemplate) -> None:
    with tmpl.clone() as (app_e, _own_e):
        uid, _last_close = _seed_instrument_and_daily_bars(app_e)
        item = ScenarioDecisionInput(
            ticker="SBER",
            action_code="BUY",
            horizon_bars=2,
            thesis_ru="Проверка полного цикла оценки исхода по свежим барам после решения.",
            for_reasons=["Тест лимита"],
            against_reasons=["Тест стопа"],
            tags=["Интеграционная проверка исхода"],
            entry_offset_bps=Decimal("0"),
            stop_distance_bps=Decimal("500"),
            target_distance_bps=Decimal("100"),
            author_kind="KIMI_ANALYST",
            client_request_id=f"test-outcome-{uuid4().hex}",
        )
        res = record_scenario_decision(app_e, item)
        rec_at = datetime.fromisoformat(str(res["recorded_at_utc"]))
        limit_p = Decimal(str(res["entry_limit_price"]))
        tgt_p = Decimal(str(res["target_price"]))

        st1 = rec_at + timedelta(seconds=1)
        en1 = rec_at + timedelta(seconds=3)
        st2 = rec_at + timedelta(seconds=4)
        en2 = rec_at + timedelta(seconds=6)
        bar_params = [
            {
                "uid": uid,
                "st": st1,
                "en": en1,
                "o": limit_p,
                "h": limit_p + Decimal("0.50"),
                "l": limit_p - Decimal("0.50"),
                "c": limit_p + Decimal("0.20"),
                "tsd": rec_at.date(),
                "av": en1,
            },
            {
                "uid": uid,
                "st": st2,
                "en": en2,
                "o": limit_p + Decimal("1"),
                "h": tgt_p + Decimal("3"),
                "l": limit_p + Decimal("0.5"),
                "c": tgt_p + Decimal("1"),
                "tsd": rec_at.date(),
                "av": en2,
            },
        ]
        with app_e.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO bars (instrument_uid, timeframe, start_ts, end_ts, open, high,"
                    " low, close, volume_lots, is_stale, source, trade_session_date, available_ts)"
                    " VALUES (:uid, '1d', :st, :en, :o, :h, :l, :c, 50000, FALSE, 'SYNTH_TEST', :tsd, :av)"
                ),
                bar_params,
            )

        service = PostgresAnalyticsService(app_e)
        pre = asyncio.run(build_scenarios_analytics(service, limit=10))
        pre_item = next(d for d in pre["decisions"] if d["decision_id"] == res["decision_id"])
        assert pre_item["counts_in_win_rate"] is False

        wake_ts = (en2 + timedelta(milliseconds=400)).timestamp()
        delay = wake_ts - time.time()
        if delay > 0:
            time.sleep(delay)

        out = asyncio.run(build_scenarios_analytics(service, limit=10))
        d = next(x for x in out["decisions"] if x["decision_id"] == res["decision_id"])
        assert d["status"] == "COMPLETED_TARGET", d
        assert (
            d["entry_reached"] is True and d["counts_in_win_rate"] is True and d["is_win"] is True
        )
        assert Decimal(d["entry_fill_price"]) == limit_p
        assert Decimal(d["exit_price"]) == tgt_p
        expected_net = ((tgt_p - limit_p) / limit_p * Decimal("10000") - Decimal("10")).quantize(
            Decimal("0.01")
        )
        assert Decimal(d["net_bps"]) == expected_net
        assert out["scorecard"]["win_rate_pct"] == "100.00"
        assert out["scorecard"]["evaluated_trades_count"] == 1
        assert out["scorecard"]["wins_count"] == 1


def test_v2_record_layers_lot_size_discipline_and_synthetic_filter(
    tmpl: MigratedTemplate,
) -> None:
    with tmpl.clone() as (app_e, _own_e):
        uid, _last_close = _seed_instrument_and_daily_bars(app_e, bars_count=60)
        now = datetime.now(UTC)
        with app_e.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO instrument_params_history (instrument_uid, valid_from, lot_size,"
                    " min_price_increment, source, available_ts)"
                    " VALUES (:uid, :vf, 10, 0.01, 'TEST_PIT', :av)"
                ),
                {"uid": uid, "vf": now - timedelta(days=30), "av": now - timedelta(days=30)},
            )
            conn.execute(
                text(
                    "INSERT INTO documents (document_id, source, source_url, publisher, title,"
                    " content_text, content_hash, published_ts, ingested_ts, available_ts, tickers)"
                    " VALUES (:id, 'operator_offline_demo', 'https://example.invalid/op', 'operator',"
                    " 'Офлайн тестовый документ SBER для Phase 2 shadow', 'Тестовые дивиденды', :ch,"
                    " :ts, :ts, :ts, ARRAY['SBER']::text[])"
                ),
                {"id": uuid4(), "ch": uuid4().hex + uuid4().hex, "ts": now - timedelta(hours=3)},
            )

        ctx = build_context_snapshot(app_e, tickers=["SBER"], include_doc_snippets=True)
        it = ctx["tickers"][0]
        assert it["ok"] is True
        assert int(it["metrics"]["lot_size"]) == 10
        assert int(it["metrics"]["real_docs_ticker_72h_count"]) == 2
        assert int(it["metrics"]["synthetic_docs_excluded_ticker_count"]) == 1
        by_src = {d["source"]: d for d in it["recent_docs_sample"]}
        assert by_src["operator_offline_demo"]["is_synthetic"] is True
        assert by_src["ISS_NEWS"]["is_synthetic"] is False
        cl = it["context_layers"]
        assert cl["calibrated"] is False and cl["p_up"] is None
        w_eff = {k: Decimal(str(v)) for k, v in cl["weights_effective"].items()}
        assert sum(w_eff.values(), Decimal("0")) == Decimal("1.0000")
        assert w_eff["news_noise_and_calendar"] == Decimal("0")

        good = ScenarioDecisionInput(
            ticker="SBER",
            action_code="BUY",
            horizon_bars=5,
            thesis_ru="Качественный v2 план покупки на откате с серверным стопом и TTL три бара.",
            for_reasons=["цена выше SMA20", "объём стабилен"],
            against_reasons=["риск общего отката рынка"],
            noise_notes=["тестовый офлайн документ исключён"],
            tags=["Трендовый отскок"],
            entry_offset_bps=Decimal("20"),
            limit_ttl_bars=3,
            setup_kind="TREND_PULLBACK",
            client_request_id=f"test-v2-good-{uuid4().hex}",
        )
        good_res = record_scenario_decision(app_e, good)
        assert good_res["status"] == "RECORDED"
        assert good_res["schema_version"] == 2 and good_res["process_violation"] is False

        bad = ScenarioDecisionInput(
            ticker="SBER",
            action_code="BUY",
            horizon_bars=5,
            thesis_ru="Намеренно плохой план со стопом внутри шума и низким R:R для теста флагов.",
            for_reasons=["тестовый сценарий"],
            against_reasons=["узкий стоп"],
            tags=["Всплеск объёма"],
            stop_distance_bps=Decimal("15"),
            target_distance_bps=Decimal("16"),
            setup_kind="VOLUME_BREAKOUT",
            client_request_id=f"test-v2-bad-{uuid4().hex}",
        )
        bad_res = record_scenario_decision(app_e, bad)
        assert bad_res["status"] == "RECORDED"
        assert bad_res["process_violation"] is True
        assert set(bad_res["process_violation_codes"]) == {
            "STOP_INSIDE_NOISE_0_8_ATR",
            "PLANNED_RR_BELOW_1_2",
        }

        with app_e.connect() as conn:
            p_good = conn.execute(
                text(
                    "SELECT payload FROM audit_log WHERE event_type = :et AND payload->>'decision_id' = :did"
                ),
                {"et": SCENARIO_AUDIT_EVENT_TYPE, "did": good_res["decision_id"]},
            ).scalar_one()
            assert p_good["schema_version"] == 2
            assert p_good["limit_ttl_bars"] == 3
            assert Decimal(str(p_good["queue_buffer_bps"])) == Decimal("2")
            assert p_good["reference_position_sizing"]["lot_size"] == 10
            s = p_good["reference_position_sizing"]
            assert s["reference_lots"] == min(s["lots_by_risk_budget"], s["lots_by_notional_cap"])
            assert p_good["process_violation"] is False
            assert p_good["context_layers"]["calibrated"] is False
            assert p_good["context_layers"]["p_up"] is None
            for tbl in ("orders", "order_intents", "signals", "experiment_trials"):
                cnt = int(conn.execute(text(f"SELECT count(*) FROM {tbl}")).scalar_one())  # noqa: S608
                assert cnt == 0

        service = PostgresAnalyticsService(app_e)
        out = asyncio.run(build_scenarios_analytics(service, limit=10))
        assert isinstance(out["weekly_report_markdown"], str)
        assert "Что работает сейчас" in out["weekly_report_markdown"]
        assert "Не принимаем за сигнал" in out["weekly_report_markdown"]
        assert out["scorecard"]["process_violation_count"] == 1
        bad_d = next(d for d in out["decisions"] if d["decision_id"] == bad_res["decision_id"])
        assert bad_d["rules_version"] == 2 and bad_d["process_violation"] is True
        assert bad_d["context_layers"]["calibrated"] is False
        assert out["scorecard"]["discipline_clean_scorecard"]["evaluated_trades_count"] == 0

        assert _verify_full_audit_chain(app_e) >= 2


def test_residual_correlation_flags_other_buy_cluster(tmpl: MigratedTemplate) -> None:
    import math

    with tmpl.clone() as (app_e, _own_e):
        now = datetime.now(UTC)
        last_day = (now - timedelta(days=2)).date()
        n_days = 60
        dates = [last_day - timedelta(days=(n_days - 1 - i)) for i in range(n_days)]

        m_ret: list[Decimal] = []
        e_ret: list[Decimal] = []
        for i in range(1, n_days):
            m_ret.append(Decimal(str(0.012 * math.sin(i * 0.83))))
            e_ret.append(Decimal(str(0.004 * math.sin(i * 2.17 + 0.4))))

        def build_closes(kind: str) -> list[Decimal]:
            out_c = [Decimal("1000")]
            c = Decimal("1000")
            for i in range(n_days - 1):
                if kind == "MCFTR":
                    r = m_ret[i]
                elif kind == "SBER":
                    r = Decimal("1.3") * m_ret[i] + e_ret[i]
                else:
                    r = Decimal("1.1") * m_ret[i] + e_ret[i]
                c = (c * (Decimal("1") + r)).quantize(Decimal("0.01"))
                out_c.append(c)
            return out_c

        uids: dict[str, str] = {}
        with app_e.begin() as conn:
            for t, asset in (("MCFTR", "ETF"), ("SBER", "EQUITY"), ("GAZP", "EQUITY")):
                uid = f"corr-uid-{t}-{uuid4().hex[:8]}"
                uids[t] = uid
                conn.execute(
                    text(
                        "INSERT INTO instruments (instrument_uid, ticker, class_code, exchange,"
                        " currency, asset_type, sector) VALUES (:u, :t, 'TQBR', 'MOEX', 'RUB', :a, 'test')"
                    ),
                    {"u": uid, "t": t, "a": asset},
                )
                closes = build_closes(t)
                params_b = []
                for i, d in enumerate(dates):
                    st = datetime(d.year, d.month, d.day, 7, 0, tzinfo=UTC)
                    en = datetime(d.year, d.month, d.day, 15, 40, tzinfo=UTC)
                    cl = closes[i]
                    prev_cl = closes[i - 1] if i > 0 else cl
                    params_b.append(
                        {
                            "uid": uid,
                            "st": st,
                            "en": en,
                            "o": (cl + prev_cl) / Decimal("2"),
                            "h": max(cl, prev_cl) + Decimal("1"),
                            "l": min(cl, prev_cl) - Decimal("1"),
                            "c": cl,
                            "v": 50_000,
                            "tsd": d,
                            "av": en + timedelta(minutes=5),
                        }
                    )
                conn.execute(
                    text(
                        "INSERT INTO bars (instrument_uid, timeframe, start_ts, end_ts, open, high,"
                        " low, close, volume_lots, is_stale, source, trade_session_date, available_ts)"
                        " VALUES (:uid, '1d', :st, :en, :o, :h, :l, :c, :v, FALSE, 'ISS', :tsd, :av)"
                    ),
                    params_b,
                )
            for t in ("SBER", "GAZP"):
                conn.execute(
                    text(
                        "INSERT INTO instrument_params_history (instrument_uid, valid_from, lot_size,"
                        " min_price_increment, source, available_ts)"
                        " VALUES (:uid, :vf, 10, 0.01, 'TEST_PIT', :av)"
                    ),
                    {
                        "uid": uids[t],
                        "vf": now - timedelta(days=30),
                        "av": now - timedelta(days=30),
                    },
                )

        def buy_item(ticker: str) -> ScenarioDecisionInput:
            return ScenarioDecisionInput(
                ticker=ticker,
                action_code="BUY",
                thesis_ru=f"Покупка {ticker} в рамках проверки кластерного корреляционного риска журнала.",
                for_reasons=["сильный импульс"],
                against_reasons=["риск рынка"],
                tags=["Трендовый отскок"],
                client_request_id=f"corr-{ticker}-{uuid4().hex}",
            )

        r_gazp = record_scenario_decision(app_e, buy_item("GAZP"))
        assert r_gazp["status"] == "RECORDED"
        r_sber = record_scenario_decision(app_e, buy_item("SBER"))
        assert r_sber["status"] == "RECORDED"
        assert "RESIDUAL_CORR_GT_0_7:GAZP" in r_sber["risk_flags"]

        with app_e.connect() as conn:
            p_sber = conn.execute(
                text(
                    "SELECT payload FROM audit_log WHERE event_type = :et"
                    " AND payload->>'decision_id' = :did"
                ),
                {"et": SCENARIO_AUDIT_EVENT_TYPE, "did": r_sber["decision_id"]},
            ).scalar_one()

        cc = p_sber["correlation_context"]
        assert cc["checked"] is True
        g_row = next(c for c in cc["correlations"] if c["ticker"] == "GAZP")
        assert g_row["flagged"] is True
        assert Decimal(str(g_row["residual_corr"])) > Decimal("0.7")
        assert any("GAZP" in s for s in p_sber["risk_flags_ru"])

        service = PostgresAnalyticsService(app_e)
        out = asyncio.run(build_scenarios_analytics(service, limit=10))
        d_sber = next(d for d in out["decisions"] if d["decision_id"] == r_sber["decision_id"])
        assert "RESIDUAL_CORR_GT_0_7:GAZP" in d_sber["risk_flags"]
        assert d_sber["risk_flags_ru"]

        assert _verify_full_audit_chain(app_e) >= 2
