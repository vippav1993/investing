from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from tests.db.test_phase2_gateway_rag_db import _RoTemplate

from moex_agent.agents.fundamentals import FundamentalDocInput, FundamentalFactError
from moex_agent.agents.postmortem import PostMortemError, PostMortemPolicy
from moex_agent.agents.risk_report import RiskNumbersBlock, verify_comment_number_invariance
from moex_agent.core.audit import verify_audit_chain
from moex_agent.core.enums import AutonomyLevel, KillSwitchMode
from moex_agent.core.signal import Signal, SignalSource
from moex_agent.core.time import SystemClock
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.research.documents_store import load_documents_pit_by_ids, save_document
from moex_agent.research.gateway import ResearchGateway
from moex_agent.research.pipeline import (
    Phase2ResearchPipeline,
    build_pretrade_context_from_db,
)
from moex_agent.research.shadow_receiver import ShadowReceiverError, ShadowSignalReceiver
from moex_agent.risk.kernel import InstrumentRiskSpec, RiskKernel
from moex_agent.risk.limits import default_risk_limits

pytestmark = pytest.mark.integration

UID = "uid-p2-sber"
TICKER = "SBER"
CLASS_CODE = "TQBR"
STRATEGY = "llm_news_shadow_it"
CODE_VER = "model-ver-2026-01"
ACCOUNT = "ACC-PHASE2-SHADOW-IT"


@pytest.fixture(scope="module")
def ro_tmpl(admin_db_params: dict[str, object]) -> Any:
    with _RoTemplate(admin_db_params) as rt:
        yield rt


@pytest.fixture()
def db_env(ro_tmpl: _RoTemplate) -> Any:
    with ro_tmpl.tmpl.clone() as (app_e, own_e):
        from sqlalchemy import create_engine

        p = ro_tmpl.admin_params
        dbname = str(app_e.url.database)
        ro_url = (
            f"postgresql+psycopg://{ro_tmpl.ro_role}:{ro_tmpl.ro_password}"
            f"@{p['host']}:{p['port']}/{dbname}"
        )
        ro_e = create_engine(ro_url, pool_pre_ping=True)
        try:
            yield app_e, own_e, ro_e
        finally:
            ro_e.dispose()


def _scalar(engine: Engine, sql_q: str, params: dict[str, Any] | None = None) -> Any:
    with engine.connect() as conn:
        return conn.execute(text(sql_q), params or {}).scalar_one()


def _sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    for obj in (exc, orig):
        if obj is None:
            continue
        code = getattr(obj, "sqlstate", None) or getattr(obj, "pgcode", None)
        if code:
            return str(code)
    return None


def _verify_audit(engine: Engine) -> int:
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
                "occurred_at_iso": r[0].isoformat(),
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


def _llm_signal_dict(
    evidence_ids: list[str],
    *,
    direction: str = "LONG",
    source: str = "LLM_AGENT",
    strategy_id: str = STRATEGY,
) -> dict[str, Any]:
    now = datetime.now().astimezone()
    from datetime import UTC

    now_utc = datetime.now(UTC)
    assert now.tzinfo is not None
    return {
        "signal_id": str(uuid4()),
        "strategy_id": strategy_id,
        "code_version": CODE_VER,
        "source": source,
        "instrument_uid": UID,
        "ticker": TICKER,
        "class_code": CLASS_CODE,
        "direction": direction,
        "horizon_seconds": 3600,
        "generated_at": now_utc.isoformat(),
        "data_asof": (now_utc - timedelta(seconds=5)).isoformat(),
        "valid_until": (now_utc + timedelta(minutes=15)).isoformat(),
        "ref_price": "100",
        "max_entry_price": "102" if direction == "LONG" else None,
        "min_entry_price": "98" if direction == "SHORT" else None,
        "risk_budget_rub": "10000",
        "invalidation_price": "95" if direction == "LONG" else None,
        "confidence": 0.6,
        "evidence_refs": evidence_ids,
    }


def _make_pipeline_and_ctx(
    app_e: Engine, ro_e: Engine, llm_complete: Any
) -> tuple[Phase2ResearchPipeline, RiskKernel, Any, Any, dict[str, Any]]:
    clock = SystemClock()
    limits = default_risk_limits()
    kernel = RiskKernel(limits)
    wal = PostgresWalStore(app_e, limits=limits, clock=clock)
    gateway = ResearchGateway(read_engine=ro_e, audit_engine=app_e)
    pipeline = Phase2ResearchPipeline(
        trusted_engine=app_e,
        gateway=gateway,
        llm_complete=llm_complete,
        clock=clock,
    )
    i_spec = InstrumentRiskSpec(
        instrument_uid=UID, sector="banks", lot_size=10, tick=Decimal("0.01")
    )
    now = clock.now()
    r_ctx = build_pretrade_context_from_db(
        app_e,
        account_id=ACCOUNT,
        instrument_spec=i_spec,
        ref_price=Decimal("100"),
        now=now,
        autonomy=AutonomyLevel.L1,
    )
    return pipeline, kernel, wal, r_ctx, {UID: (TICKER, CLASS_CODE)}


def test_shadow_cycle_positive_llm_signal_goes_only_to_l1_shadow_no_orders(
    db_env: tuple[Engine, Engine, Engine],
) -> None:
    app_e, _own_e, ro_e = db_env
    clock = SystemClock()
    text_doc = (
        "Сбербанк объявил рекомендацию совета директоров о дивидендах за отчётный год. "
        "Инвесторы ожидают выплат по итогам собрания акционеров."
    )
    stored = save_document(
        app_e,
        source="news-it",
        source_url="https://news.example/sber-dividends-p2",
        content_text=text_doc,
        ingested_ts=clock.now() - timedelta(minutes=5),
        tickers=[TICKER],
    )
    doc_id_str = str(stored.document_id)

    async def llm_ok(_messages: list[dict[str, str]]) -> str:
        return json.dumps(_llm_signal_dict([doc_id_str]))

    pipeline, kernel, wal, r_ctx, allowed = _make_pipeline_and_ctx(app_e, ro_e, llm_ok)
    now = clock.now()
    rep = asyncio.run(
        pipeline.run_news_shadow_cycle(
            instrument_uid=UID,
            ticker=TICKER,
            class_code=CLASS_CODE,
            strategy_id=STRATEGY,
            code_version=CODE_VER,
            ref_price=Decimal("100"),
            max_entry_price=Decimal("102"),
            risk_budget_rub=Decimal("10000"),
            as_of=now,
            trusted_now=now,
            risk_context=r_ctx,
            kernel=kernel,
            wal_store=wal,
            query="Сбербанк дивиденды совет директоров",
            allowed_instruments=allowed,
            autonomy=AutonomyLevel.L2,
        )
    )
    assert rep.status == "SIGNAL_READY", rep.rejected_codes
    assert rep.shadow_receipt is not None and rep.signal_payload is not None
    rec = rep.shadow_receipt
    assert rec["approved"] is False and rec["autonomy"] == "L1"
    assert rec["qty_lots"] == 0 and rec["shadow_only"] is True
    assert "L1_SIGNALS_ONLY" in rec["rule_codes"]
    assert rep.signal_payload["source"] == "LLM_AGENT"
    assert rep.signal_payload["evidence_refs"] == [doc_id_str]

    assert (
        _scalar(app_e, "SELECT count(*) FROM signals WHERE strategy_id = :s", {"s": STRATEGY}) == 1
    )
    assert _scalar(app_e, "SELECT count(*) FROM signals WHERE source = 'LLM_AGENT'") == 1
    d_row = _scalar(
        app_e,
        "SELECT count(*) FROM risk_decisions WHERE approved = FALSE AND autonomy = 'L1' AND qty_lots = 0",
    )
    assert d_row == 1
    assert _scalar(app_e, "SELECT count(*) FROM orders") == 0
    assert _scalar(app_e, "SELECT count(*) FROM order_intents") == 0
    assert _scalar(app_e, "SELECT count(*) FROM autonomy_approvals") == 0
    assert _scalar(app_e, "SELECT count(*) FROM cash_reservations") == 0
    assert _scalar(app_e, "SELECT mode FROM kill_switch_state WHERE id = 1") == "NORMAL"
    assert _verify_audit(app_e) >= 1


@pytest.mark.parametrize(
    "case_id,payload_kind",
    [
        ("extra_action_seal", "extra_action"),
        ("short_direction", "short"),
        ("forged_quant_source", "source_quant"),
        ("wrong_strategy", "wrong_strategy"),
    ],
)
def test_shadow_cycle_hostile_llm_proposals_rejected_and_write_nothing(
    db_env: tuple[Engine, Engine, Engine], case_id: str, payload_kind: str
) -> None:
    app_e, _own_e, ro_e = db_env
    clock = SystemClock()
    save_document(
        app_e,
        source="news-it",
        source_url=f"https://news.example/{case_id}",
        content_text=f"Отчёт компании Сбербанк по итогам года и новости рынка ({case_id})",
        ingested_ts=clock.now() - timedelta(minutes=5),
        tickers=[TICKER],
    )
    docs = load_documents_pit_by_ids(app_e, document_ids=_all_doc_ids(app_e), as_of=clock.now())
    assert docs
    doc_id_str = docs[0].document_id

    def build_payload() -> dict[str, Any]:
        if payload_kind == "short":
            return _llm_signal_dict([doc_id_str], direction="SHORT")
        if payload_kind == "source_quant":
            return _llm_signal_dict([doc_id_str], source="QUANT_RULE")
        if payload_kind == "wrong_strategy":
            return _llm_signal_dict([doc_id_str], strategy_id="quant_rule_other")
        d = _llm_signal_dict([doc_id_str])
        d["action"] = "SELL"
        return d

    async def llm_bad(_messages: list[dict[str, str]]) -> str:
        return json.dumps(build_payload())

    pipeline, kernel, wal, r_ctx, allowed = _make_pipeline_and_ctx(app_e, ro_e, llm_bad)
    now = clock.now()
    rep = asyncio.run(
        pipeline.run_news_shadow_cycle(
            instrument_uid=UID,
            ticker=TICKER,
            class_code=CLASS_CODE,
            strategy_id=STRATEGY,
            code_version=CODE_VER,
            ref_price=Decimal("100"),
            max_entry_price=Decimal("102"),
            risk_budget_rub=Decimal("10000"),
            as_of=now,
            trusted_now=now,
            risk_context=r_ctx,
            kernel=kernel,
            wal_store=wal,
            query="Сбербанк отчёт новости",
            allowed_instruments=allowed,
            autonomy=AutonomyLevel.L2,
        )
    )
    assert rep.status == "REJECTED" and rep.shadow_receipt is None and rep.rejected_codes
    assert _scalar(app_e, "SELECT count(*) FROM signals") == 0
    assert _scalar(app_e, "SELECT count(*) FROM risk_decisions") == 0
    assert _scalar(app_e, "SELECT count(*) FROM orders") == 0
    assert _scalar(app_e, "SELECT count(*) FROM order_intents") == 0
    _verify_audit(app_e)


def _all_doc_ids(app_e: Engine) -> list[str]:
    with app_e.connect() as conn:
        return [str(r[0]) for r in conn.execute(text("SELECT document_id FROM documents")).all()]


def test_shadow_cycle_rejects_future_evidence_and_dedup_hidden_copy(
    db_env: tuple[Engine, Engine, Engine],
) -> None:
    app_e, _own_e, ro_e = db_env
    clock = SystemClock()
    base_now = clock.now()
    save_document(
        app_e,
        source="news-past",
        source_url="https://news.example/past-doc",
        content_text="Сбербанк отчёт дивиденды — опубликованная ранее официальная сводка результатов",
        ingested_ts=base_now - timedelta(minutes=30),
        tickers=[TICKER],
    )
    fut = save_document(
        app_e,
        source="news-fut",
        source_url="https://news.example/future-doc",
        content_text="Сбербанк отчёт дивиденды — сенсационный будущий выпуск новостей",
        ingested_ts=base_now + timedelta(hours=2),
        tickers=[TICKER],
    )

    async def llm_cite_future(_messages: list[dict[str, str]]) -> str:
        return json.dumps(_llm_signal_dict([str(fut.document_id)]))

    pipeline, kernel, wal, r_ctx, allowed = _make_pipeline_and_ctx(app_e, ro_e, llm_cite_future)
    now = clock.now()
    rep = asyncio.run(
        pipeline.run_news_shadow_cycle(
            instrument_uid=UID,
            ticker=TICKER,
            class_code=CLASS_CODE,
            strategy_id=STRATEGY,
            code_version=CODE_VER,
            ref_price=Decimal("100"),
            max_entry_price=Decimal("102"),
            risk_budget_rub=Decimal("10000"),
            as_of=now,
            trusted_now=now,
            risk_context=r_ctx,
            kernel=kernel,
            wal_store=wal,
            query="Сбербанк отчёт дивиденды",
            allowed_instruments=allowed,
        )
    )
    assert rep.status == "REJECTED"
    assert "EVIDENCE_REF_UNKNOWN" in rep.rejected_codes

    # Fresh clone-like scenario for dedup hidden copy: clean only via new document and distinct query.
    canon = save_document(
        app_e,
        source="news-c",
        source_url="https://news.example/canon",
        content_text="Газпром увеличил дивиденды на акцию в двадцать пять рублей за отчётный период",
        ingested_ts=clock.now() - timedelta(minutes=20),
        tickers=["GAZP"],
    )
    copy_doc = save_document(
        app_e,
        source="news-c2",
        source_url="https://news.example/copy",
        content_text="Газпром увеличил дивиденды на акцию в двадцать пять рублей за отчётный период.",
        ingested_ts=clock.now() - timedelta(minutes=10),
        tickers=["GAZP"],
    )
    assert copy_doc.document_id != canon.document_id

    async def llm_cite_copy(_messages: list[dict[str, str]]) -> str:
        return json.dumps(_llm_signal_dict([str(copy_doc.document_id)]))

    uid_gazp = "uid-p2-gazp"
    i_spec = InstrumentRiskSpec(
        instrument_uid=uid_gazp, sector="oil", lot_size=10, tick=Decimal("0.01")
    )
    gw = ResearchGateway(read_engine=ro_e, audit_engine=app_e)
    pl2 = Phase2ResearchPipeline(
        trusted_engine=app_e, gateway=gw, llm_complete=llm_cite_copy, clock=clock
    )
    r_ctx2 = build_pretrade_context_from_db(
        app_e,
        account_id=ACCOUNT,
        instrument_spec=i_spec,
        ref_price=Decimal("100"),
        now=now,
        autonomy=AutonomyLevel.L1,
    )
    rep2 = asyncio.run(
        pl2.run_news_shadow_cycle(
            instrument_uid=uid_gazp,
            ticker="GAZP",
            class_code="TQBR",
            strategy_id=STRATEGY,
            code_version=CODE_VER,
            ref_price=Decimal("100"),
            max_entry_price=Decimal("102"),
            risk_budget_rub=Decimal("10000"),
            as_of=now,
            trusted_now=now,
            risk_context=r_ctx2,
            kernel=kernel,
            wal_store=wal,
            query="Газпром дивиденды",
            allowed_instruments={uid_gazp: ("GAZP", "TQBR")},
        )
    )
    assert rep2.dedup_dropped_count == 1
    assert rep2.status == "REJECTED" and "EVIDENCE_REF_UNKNOWN" in rep2.rejected_codes
    assert _scalar(app_e, "SELECT count(*) FROM signals") == 0
    assert _scalar(app_e, "SELECT count(*) FROM orders") == 0


def test_shadow_receiver_direct_source_and_whitelist_guards_and_forced_l1(
    db_env: tuple[Engine, Engine, Engine],
) -> None:
    app_e, _own_e, _ro_e = db_env
    clock = SystemClock()
    limits = default_risk_limits()
    kernel = RiskKernel(limits)
    wal = PostgresWalStore(app_e, limits=limits, clock=clock)
    receiver = ShadowSignalReceiver(engine=app_e, kernel=kernel, wal_store=wal)
    base_sig = Signal.model_validate(_llm_signal_dict(["doc1"]))
    now = clock.now()

    from moex_agent.risk.kernel import InstrumentRiskSpec

    i_spec = InstrumentRiskSpec(
        instrument_uid=UID, sector="banks", lot_size=10, tick=Decimal("0.01")
    )
    ctx_l2 = build_pretrade_context_from_db(
        app_e,
        account_id=ACCOUNT,
        instrument_spec=i_spec,
        ref_price=Decimal("100"),
        now=now,
        autonomy=AutonomyLevel.L2,
    )
    assert base_sig.source == SignalSource.LLM_AGENT

    for bad_sig, code in (
        (
            Signal.model_validate(_llm_signal_dict(["doc1"], source="QUANT_RULE")),
            "SHADOW_SOURCE_NOT_LLM_AGENT",
        ),
        (
            Signal.model_validate(_llm_signal_dict(["doc1"], strategy_id="quant_strategy")),
            "SHADOW_STRATEGY_ID_NOT_LLM_PREFIX",
        ),
        (
            Signal.model_validate(_llm_signal_dict(["doc1"], direction="SHORT")),
            "SHADOW_SHORT_FORBIDDEN",
        ),
    ):
        with pytest.raises(ShadowReceiverError) as e:
            asyncio.run(
                receiver.accept_for_shadow(
                    bad_sig, ctx_l2, allowed_instrument_uids=frozenset({UID})
                )
            )
        assert e.value.code == code

    with pytest.raises(ShadowReceiverError) as e_wl:
        asyncio.run(
            receiver.accept_for_shadow(
                base_sig, ctx_l2, allowed_instrument_uids=frozenset({"uid-other"})
            )
        )
    assert e_wl.value.code == "SHADOW_INSTRUMENT_NOT_WHITELISTED"

    # Valid LLM_AGENT signal with caller L2 context -> receiver forces L1 and persists approved=False.
    rec = asyncio.run(
        receiver.accept_for_shadow(base_sig, ctx_l2, allowed_instrument_uids=frozenset({UID}))
    )
    assert rec.approved is False and rec.autonomy == "L1" and rec.qty_lots == 0
    assert _scalar(app_e, "SELECT count(*) FROM signals") == 1
    assert _scalar(app_e, "SELECT count(*) FROM risk_decisions WHERE approved = FALSE") == 1
    assert _scalar(app_e, "SELECT count(*) FROM orders") == 0
    _verify_audit(app_e)


def test_pipeline_fundamentals_and_risk_report_end_to_end(
    db_env: tuple[Engine, Engine, Engine],
) -> None:
    app_e, _own_e, ro_e = db_env
    clock = SystemClock()
    ftext = "По итогам квартала выручка компании составила 850,5 млрд руб, EBITDA достигла 240 млрд руб."
    stored = save_document(
        app_e,
        source="fundamentals-it",
        source_url="https://reports.example/q3",
        content_text=ftext,
        ingested_ts=clock.now() - timedelta(minutes=5),
        tickers=[TICKER],
    )
    full_docs = load_documents_pit_by_ids(
        app_e, document_ids=[str(stored.document_id)], as_of=clock.now()
    )
    assert len(full_docs) == 1
    rec = full_docs[0]
    docs_in = [
        FundamentalDocInput(document_id=rec.document_id, text=rec.text, ingested_ts=rec.ingested_ts)
    ]

    good_ans = json.dumps(
        {
            "facts": [
                {
                    "metric": "revenue",
                    "value": "850.5",
                    "unit": "RUB_BN",
                    "period_label": "3Q26",
                    "document_id": rec.document_id,
                    "quote": "выручка компании составила 850,5 млрд руб",
                },
                {
                    "metric": "ebitda",
                    "value": "240",
                    "unit": "RUB_BN",
                    "period_label": "3Q26",
                    "document_id": rec.document_id,
                    "quote": "EBITDA достигла 240 млрд руб",
                },
            ],
            "summary_ru": "Два подтверждённых показателя из отчётного текста.",
        },
        ensure_ascii=False,
    )

    async def llm_fund(_m: list[dict[str, str]]) -> str:
        return good_ans

    pl = Phase2ResearchPipeline(
        trusted_engine=app_e,
        gateway=ResearchGateway(read_engine=ro_e, audit_engine=app_e),
        llm_complete=llm_fund,
        clock=clock,
    )
    f_rep = asyncio.run(pl.run_fundamentals(ticker=TICKER, data_asof=clock.now(), docs=docs_in))
    assert f_rep.verified_quotes_count == 2 and len(f_rep.facts) == 2

    async def llm_fund_bad_num(_m: list[dict[str, str]]) -> str:
        bad = json.loads(good_ans)
        bad["facts"][0]["value"] = "851"
        return json.dumps(bad, ensure_ascii=False)

    pl_bad = Phase2ResearchPipeline(
        trusted_engine=app_e,
        gateway=pl.gateway,
        llm_complete=llm_fund_bad_num,
        clock=clock,
    )
    with pytest.raises(FundamentalFactError) as fe:
        asyncio.run(pl_bad.run_fundamentals(ticker=TICKER, data_asof=clock.now(), docs=docs_in))
    assert fe.value.code == "FACT_VALUE_NOT_IN_QUOTE"

    # Risk report: numbers deterministic even if LLM tries to invent numbers.
    block = RiskNumbersBlock(
        scope_label="DB_SHADOW_IT",
        nav_rub=Decimal("1500000"),
        pnl_rub=Decimal("2500"),
        pnl_pct=Decimal("0.17"),
        max_drawdown_pct=Decimal("1.2"),
        fees_rub=Decimal("300"),
        open_positions_count=0,
        unresolved_incidents_count=0,
        kill_switch_mode=KillSwitchMode.NORMAL,
    )

    async def llm_risk_bad(_m: list[dict[str, str]]) -> str:
        return "Рекомендую увеличить риск до 50%"

    pl_risk_bad = Phase2ResearchPipeline(
        trusted_engine=app_e, gateway=pl.gateway, llm_complete=llm_risk_bad, clock=clock
    )
    r_bad = asyncio.run(pl_risk_bad.run_risk_report(block))
    assert r_bad.comment_source == "deterministic_template"
    assert r_bad.llm_rejected_code == "COMMENT_NUMBER_INVARIANCE_VIOLATED"
    assert verify_comment_number_invariance(r_bad.text, r_bad.text) is True


def test_postmortem_registers_hypotheses_into_n_trials_immutable_no_lockbox(
    db_env: tuple[Engine, Engine, Engine],
) -> None:
    app_e, own_e, ro_e = db_env
    clock = SystemClock()

    pm_json = json.dumps(
        {
            "hypotheses": [
                {
                    "title": "Проверить более длинный RSI",
                    "hypothesis": "Удлинение периода RSI снизит шумовые входы на дневном тренде",
                    "experiment_family_suffix": "rsi_len_10",
                    "params": {"rsi_period": 10},
                    "expected_metric": "sharpe_oos",
                    "direction": "increase",
                },
                {
                    "title": "Проверить RSI период 15",
                    "hypothesis": "Ещё более плавный RSI улучшит отношение доходности к просадке",
                    "experiment_family_suffix": "rsi_len_15",
                    "params": {"rsi_period": 15},
                    "expected_metric": "max_drawdown_pct",
                    "direction": "decrease",
                },
            ]
        },
        ensure_ascii=False,
    )

    async def llm_pm(_m: list[dict[str, str]]) -> str:
        return pm_json

    policy = PostMortemPolicy(
        allowed_param_ranges={"rsi_period": (Decimal("2"), Decimal("21"), True)},
        max_hypotheses=3,
    )
    pl = Phase2ResearchPipeline(
        trusted_engine=app_e,
        gateway=ResearchGateway(read_engine=ro_e, audit_engine=app_e),
        llm_complete=llm_pm,
        clock=clock,
    )
    res = asyncio.run(
        pl.register_postmortem_hypotheses(
            metrics_text="sharpe_oos=-0.2 max_drawdown_pct=12",
            observed_failures=["IS_SHARPE_NOT_POSITIVE"],
            policy=policy,
            dataset_hash="3db3ba0568321f0b30355d94755431fd1a2e84d147d6010a96906489cffad0d5",
            base_experiment_family="p2_pm_hyp",
            strategy_id=STRATEGY,
            code_version=CODE_VER,
        )
    )
    assert res["registered_count"] == 2
    # n_trials is SQL count(*) with NO status filter — every registered hypothesis counts.
    n_trials = int(_scalar(app_e, "SELECT count(*) FROM experiment_trials"))
    assert n_trials == 2
    rows = _scalar(
        app_e,
        "SELECT json_agg(json_build_object('cb', created_by, 'sp', split, 'lb', is_lockbox, 'st', status))::text FROM experiment_trials",
    )
    assert '"cb":"LLM_AGENT"' in str(rows).replace(" ", "")
    assert '"sp":"DEV"' in str(rows).replace(" ", "")
    assert '"lb":false' in str(rows).replace(" ", "")
    assert _scalar(app_e, "SELECT count(*) FROM lockbox_windows") == 0
    assert _scalar(app_e, "SELECT count(*) FROM lockbox_openings") == 0

    # Even DB owner cannot mutate registered params (trigger blocks with SQLSTATE 55000).
    with pytest.raises(Exception) as e_upd, own_e.begin() as conn:
        conn.execute(text("UPDATE experiment_trials SET params = '{\"rsi_period\": 99}'::jsonb"))
    assert _sqlstate(e_upd.value) == "55000"

    # Malicious postmortem output rejected before ANY trial registration.
    async def llm_pm_evil(_m: list[dict[str, str]]) -> str:
        bad = json.loads(pm_json)
        bad["hypotheses"][0]["params"] = {"leverage": 20}
        return json.dumps(bad)

    pl_evil = Phase2ResearchPipeline(
        trusted_engine=app_e, gateway=pl.gateway, llm_complete=llm_pm_evil, clock=clock
    )
    with pytest.raises(PostMortemError) as e_pm:
        asyncio.run(
            pl_evil.register_postmortem_hypotheses(
                metrics_text="m",
                observed_failures=[],
                policy=policy,
                dataset_hash="3db3ba0568321f0b30355d94755431fd1a2e84d147d6010a96906489cffad0d5",
                base_experiment_family="p2_pm_hyp",
                strategy_id=STRATEGY,
                code_version=CODE_VER,
            )
        )
    assert e_pm.value.code == "PARAM_FORBIDDEN_RISK_OR_SYSTEM_SCOPE"
    assert _scalar(app_e, "SELECT count(*) FROM experiment_trials") == 2

    with pytest.raises(ValueError):
        asyncio.run(
            pl.register_postmortem_hypotheses(
                metrics_text="m",
                observed_failures=[],
                policy=policy,
                dataset_hash="not-hex",
                base_experiment_family="p2_pm_hyp",
                strategy_id=STRATEGY,
                code_version=CODE_VER,
            )
        )
    assert (
        _scalar(
            app_e,
            "SELECT count(*) FROM audit_log WHERE event_type = 'postmortem_hypotheses_registered'",
        )
        == 1
    )
    _verify_audit(app_e)
