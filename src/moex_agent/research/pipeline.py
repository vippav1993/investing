"""Trusted Phase 2 research pipeline (`Phase2ResearchPipeline`, outside `agents`).

Full chain (ADR-0007):
`ResearchGateway` (read-only SQL under `moex_agent_ro` read-only role) ->
`GraphDocumentInput` PIT docs -> `ResearchStateGraph` (dedup -> wrap_untrusted_text -> LLM port ->
`validate_llm_proposal`) -> `ShadowSignalReceiver` (REAL `RiskKernel.check_pre_trade` forced to `L1`
with portfolio context from PostgreSQL, `approved=False` guaranteed) -> `signals` + `risk_decisions`
only. NO order_intents, orders or EMS are ever touched by this pipeline.

Also wires `FundamentalsAgent` (verbatim quote + number in quote), `RiskReporter` (deterministic numbers
+ comment number invariance) and `PostMortemAgent` -> `register_trial` in `experiment_trials`
(`split='DEV'`, `is_lockbox=False`, `created_by='LLM_AGENT'` — increases SQL `count(*)` `n_trials`,
lockbox never touched, params immutable via DB trigger).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import psycopg
from sqlalchemy import text
from sqlalchemy.engine import Engine

from moex_agent.agents.fundamentals import FundamentalDocInput, FundamentalReport, FundamentalsAgent
from moex_agent.agents.graph import (
    GraphDocumentInput,
    ResearchGraphRequest,
    ResearchStateGraph,
)
from moex_agent.agents.postmortem import PostMortemAgent, PostMortemItemPayload, PostMortemPolicy
from moex_agent.agents.risk_report import RiskNumbersBlock, RiskReporter, RiskReportOutput
from moex_agent.backtest.experiments import register_trial
from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.messages import QuoteEvent
from moex_agent.core.time import ClockPort, SystemClock, ensure_utc
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.research.gateway import ResearchGateway
from moex_agent.research.shadow_receiver import ShadowSignalReceiver
from moex_agent.risk.kernel import (
    InstrumentRiskSpec,
    PortfolioRiskState,
    PreTradeContext,
    RiskKernel,
)
from moex_agent.risk.kill_switch import KillSwitchSnapshot

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class NewsShadowCycleReport:
    status: str
    rejected_codes: list[str]
    dedup_dropped_count: int
    gateway_hits_count: int
    pit_documents_loaded: int
    graph_steps_count: int
    shadow_receipt: dict[str, Any] | None
    signal_payload: dict[str, Any] | None


class Phase2ResearchPipeline:
    def __init__(
        self,
        *,
        trusted_engine: Engine,
        gateway: ResearchGateway,
        llm_complete: Any,
        clock: ClockPort | None = None,
        audit_actor: str = "phase2-research-pipeline",
    ) -> None:
        self.trusted_engine = trusted_engine
        self.gateway = gateway
        self.llm_complete = llm_complete
        self.clock = clock if clock is not None else SystemClock()
        self.audit_actor = audit_actor
        self.shadow_receiver: ShadowSignalReceiver | None = None

    def _write_audit_sync(self, event_type: str, payload: Mapping[str, Any], at: datetime) -> None:
        now = ensure_utc(at)
        tr = deterministic_uuid(
            "ledger", f"p2-audit:{event_type}:{now.isoformat()}:{len(str(payload))}"
        ).hex
        with self.trusted_engine.begin() as conn:
            conn.execute(text("SET LOCAL synchronous_commit = on"))
            append_audit_sqlalchemy(
                conn,
                event_type=event_type,
                actor=self.audit_actor,
                trace_id=tr,
                payload=dict(payload),
                occurred_at=now,
            )

    async def _audit_async(self, event_type: str, payload: Mapping[str, Any], at: datetime) -> None:
        await asyncio.to_thread(self._write_audit_sync, event_type, payload, at)

    async def run_news_shadow_cycle(
        self,
        *,
        instrument_uid: str,
        ticker: str,
        class_code: str,
        strategy_id: str,
        code_version: str,
        ref_price: Decimal,
        max_entry_price: Decimal,
        risk_budget_rub: Decimal,
        as_of: Any,
        trusted_now: Any,
        risk_context: PreTradeContext,
        kernel: RiskKernel,
        wal_store: PostgresWalStore,
        query: str = "дивиденды отчёт результат выручка",
        allowed_instruments: Mapping[str, tuple[str, str]],
        autonomy: Any = None,
        invalidation_price: Decimal | None = None,
    ) -> NewsShadowCycleReport:
        from moex_agent.core.enums import AutonomyLevel

        if self.gateway is None:
            raise ValueError("gateway required")

        search_res = await self.gateway.call_tool(
            agent_id="news-shadow-pipeline",
            tool="search_documents_pit",
            arguments={
                "query": query,
                "as_of": ensure_utc(as_of).isoformat(),
                "limit": 12,
                "tickers": [ticker],
            },
        )
        if not search_res.ok or search_res.result is None:
            code = f"GATEWAY_SEARCH:{search_res.error_code}"
            await self._audit_async(
                "research_graph_cycle_finished",
                {"status": "REJECTED", "codes": [code], "stage": "search"},
                trusted_now,
            )
            return NewsShadowCycleReport(
                status="REJECTED",
                rejected_codes=[code],
                dedup_dropped_count=0,
                gateway_hits_count=0,
                pit_documents_loaded=0,
                graph_steps_count=0,
                shadow_receipt=None,
                signal_payload=None,
            )

        hits = search_res.result.get("hits", [])
        ids = [str(h["document_id"]) for h in hits if isinstance(h, dict) and h.get("document_id")]
        if not ids:
            await self._audit_async(
                "research_graph_cycle_finished",
                {"status": "REJECTED", "codes": ["NO_PIT_DOCUMENTS_AVAILABLE"], "stage": "search"},
                trusted_now,
            )
            return NewsShadowCycleReport(
                status="REJECTED",
                rejected_codes=["NO_PIT_DOCUMENTS_AVAILABLE"],
                dedup_dropped_count=0,
                gateway_hits_count=0,
                pit_documents_loaded=0,
                graph_steps_count=0,
                shadow_receipt=None,
                signal_payload=None,
            )

        docs_res = await self.gateway.call_tool(
            agent_id="news-shadow-pipeline",
            tool="get_documents_by_ids_pit",
            arguments={
                "document_ids": ids[:20],
                "as_of": ensure_utc(as_of).isoformat(),
                "max_chars_per_doc": 12_000,
            },
        )
        if not docs_res.ok or docs_res.result is None:
            code = f"GATEWAY_DOCS:{docs_res.error_code}"
            await self._audit_async(
                "research_graph_cycle_finished",
                {"status": "REJECTED", "codes": [code], "stage": "docs"},
                trusted_now,
            )
            return NewsShadowCycleReport(
                status="REJECTED",
                rejected_codes=[code],
                dedup_dropped_count=0,
                gateway_hits_count=len(ids),
                pit_documents_loaded=0,
                graph_steps_count=0,
                shadow_receipt=None,
                signal_payload=None,
            )

        doc_items: list[GraphDocumentInput] = []
        for d in docs_res.result.get("documents", []):
            from datetime import datetime as _dt

            doc_items.append(
                GraphDocumentInput(
                    document_id=str(d["document_id"]),
                    text=str(d["text"]),
                    ingested_ts=_dt.fromisoformat(str(d["ingested_ts"])),
                )
            )

        graph = ResearchStateGraph(self.llm_complete, clock=self.clock)
        req = ResearchGraphRequest(
            instrument_uid=instrument_uid,
            ticker=ticker,
            class_code=class_code,
            strategy_id=strategy_id,
            code_version=code_version,
            ref_price=ref_price,
            max_entry_price=max_entry_price,
            invalidation_price=invalidation_price,
            risk_budget_rub=risk_budget_rub,
            data_asof=ensure_utc(as_of),
            trusted_now=ensure_utc(trusted_now),
            autonomy=autonomy if isinstance(autonomy, AutonomyLevel) else AutonomyLevel.L2,
            allowed_instruments=dict(allowed_instruments),
            allowed_code_versions=frozenset({code_version}),
        )
        result = await graph.run(req, doc_items)

        shadow_dict: dict[str, Any] | None = None
        signal_dict: dict[str, Any] | None = None
        final_status = result.status

        if result.status == "SIGNAL_READY" and result.signal is not None:
            signal = result.signal
            signal_dict = signal.model_dump(mode="json")
            receiver = ShadowSignalReceiver(
                engine=self.trusted_engine, kernel=kernel, wal_store=wal_store
            )
            receipt = await receiver.accept_for_shadow(
                signal,
                risk_context,
                allowed_instrument_uids=frozenset(allowed_instruments.keys()),
            )
            shadow_dict = {
                "signal_id": receipt.signal_id,
                "decision_id": receipt.decision_id,
                "approved": receipt.approved,
                "autonomy": receipt.autonomy,
                "qty_lots": receipt.qty_lots,
                "rule_codes": receipt.rule_codes,
                "shadow_only": receipt.shadow_only,
            }

        await self._audit_async(
            "research_graph_cycle_finished",
            {
                "status": final_status,
                "rejected_codes": result.rejected_codes,
                "dedup_dropped_count": result.dedup_dropped_count,
                "instrument_uid": instrument_uid,
                "shadow_persisted": shadow_dict is not None,
            },
            trusted_now,
        )
        return NewsShadowCycleReport(
            status=final_status,
            rejected_codes=result.rejected_codes,
            dedup_dropped_count=result.dedup_dropped_count,
            gateway_hits_count=len(ids),
            pit_documents_loaded=len(doc_items),
            graph_steps_count=len(result.steps),
            shadow_receipt=shadow_dict,
            signal_payload=signal_dict,
        )

    async def run_fundamentals(
        self,
        *,
        ticker: str,
        data_asof: Any,
        docs: Sequence[FundamentalDocInput],
    ) -> FundamentalReport:
        agent = FundamentalsAgent(self.llm_complete)
        return await agent.analyze(ticker=ticker, data_asof=ensure_utc(data_asof), docs=docs)

    async def run_risk_report(self, block: RiskNumbersBlock) -> RiskReportOutput:
        reporter = RiskReporter(self.llm_complete)
        return await reporter.render(block)

    async def register_postmortem_hypotheses(
        self,
        *,
        metrics_text: str,
        observed_failures: Sequence[str],
        policy: PostMortemPolicy,
        dataset_hash: str,
        base_experiment_family: str,
        strategy_id: str,
        code_version: str,
    ) -> dict[str, Any]:
        if not _HEX64_RE.fullmatch(dataset_hash):
            raise ValueError("dataset_hash must be a 64-char lowercase hex string")
        agent = PostMortemAgent(self.llm_complete)
        hypotheses: list[PostMortemItemPayload] = await agent.propose(
            metrics_text=metrics_text, observed_failures=observed_failures, policy=policy
        )
        now_utc = ensure_utc(self.clock.now())
        registered: list[dict[str, str]] = []

        def _register_all() -> None:
            raw = self.trusted_engine.raw_connection()
            try:
                driver = raw.driver_connection
                if not isinstance(driver, psycopg.Connection):
                    raise RuntimeError("Expected psycopg driver connection for experiment registry")
                for h in hypotheses:
                    family = f"{base_experiment_family}_{h.experiment_family_suffix}"[:64]
                    trial_id = register_trial(
                        driver,
                        experiment_family=family,
                        strategy_id=strategy_id[:64],
                        code_version=code_version,
                        params={
                            k: float(v) if v != v.to_integral_value() else int(v)
                            for k, v in h.params.items()
                        },
                        dataset_hash=dataset_hash,
                        split="DEV",
                        created_by="LLM_AGENT",
                        started_at=now_utc,
                    )
                    registered.append(
                        {
                            "trial_id": str(trial_id),
                            "experiment_family": family,
                            "title": h.title,
                            "expected_metric": h.expected_metric,
                            "direction": h.direction,
                        }
                    )
            finally:
                raw.close()

        await asyncio.to_thread(_register_all)
        await self._audit_async(
            "postmortem_hypotheses_registered",
            {
                "count": len(registered),
                "created_by": "LLM_AGENT",
                "split": "DEV",
                "is_lockbox": False,
            },
            now_utc,
        )
        return {"registered_count": len(registered), "trials": registered}


def build_pretrade_context_from_db(
    engine: Engine,
    *,
    account_id: str,
    instrument_spec: InstrumentRiskSpec,
    ref_price: Decimal,
    now: Any,
    autonomy: Any = None,
    nav_rub: Decimal | None = None,
    session_volume_lots: Decimal = Decimal("1000000"),
    quote: QuoteEvent | None = None,
    monotonic_ns: int | None = None,
) -> PreTradeContext:
    """Build `PreTradeContext` from REAL PostgreSQL ledgers and `kill_switch_state` (not from LLM)."""
    from moex_agent.core.enums import AutonomyLevel

    ts_now = ensure_utc(now)
    with engine.connect() as conn:
        pos_rows = conn.execute(
            text(
                "SELECT instrument_uid, COALESCE(SUM(qty_lots_delta),0)::bigint"
                " FROM position_ledger WHERE account_id = :a GROUP BY instrument_uid"
            ),
            {"a": account_id},
        ).all()
        positions = {str(r[0]): int(r[1]) for r in pos_rows if int(r[1]) != 0}
        cash_sum = Decimal(
            str(
                conn.execute(
                    text(
                        "SELECT COALESCE(SUM(amount_rub),0) FROM cash_ledger WHERE account_id = :a"
                    ),
                    {"a": account_id},
                ).scalar_one()
            )
        )
        reserved = Decimal(
            str(
                conn.execute(
                    text(
                        "SELECT COALESCE(SUM(amount_rub),0) FROM cash_reservations"
                        " WHERE account_id = :a AND status = 'ACTIVE'"
                    ),
                    {"a": account_id},
                ).scalar_one()
            )
        )
        ks_row = conn.execute(text("SELECT * FROM kill_switch_state WHERE id = 1")).mappings().one()

    ks_snap = KillSwitchSnapshot.model_validate(
        {
            "mode": ks_row["mode"],
            "trigger_class": ks_row["trigger_class"],
            "trigger_code": ks_row["trigger_code"],
            "triggered_at": ks_row["triggered_at"],
            "cooldown_until": ks_row["cooldown_until"],
            "last_reconcile_clean_at": ks_row["last_reconcile_clean_at"],
            "acknowledged_by": ks_row["acknowledged_by"],
            "state_version": ks_row["state_version"],
        }
    )
    nav = nav_rub if nav_rub is not None and nav_rub > 0 else max(Decimal("1"), cash_sum)
    free_cash = max(Decimal("0"), cash_sum - reserved)
    gross = Decimal("0")
    for lots in positions.values():
        gross += Decimal(abs(lots)) * ref_price * Decimal(instrument_spec.lot_size)

    portfolio = PortfolioRiskState(
        nav_rub=nav,
        unit_nav=Decimal("1"),
        high_watermark_unit_nav=Decimal("1"),
        day_start_unit_nav=Decimal("1"),
        settled_cash_rub=free_cash,
        active_reservation_rub=reserved,
        gross_exposure_rub=gross,
        positions_lots=positions,
        kill_switch=ks_snap,
        reconcile_clean=ks_row["last_reconcile_clean_at"] is not None,
    )
    return PreTradeContext(
        portfolio=portfolio,
        instrument=instrument_spec,
        quote=quote,
        now=ts_now,
        monotonic_ns=max(0, monotonic_ns) if monotonic_ns is not None else max(0, 0),
        session_volume_lots_available=session_volume_lots,
        autonomy=autonomy if isinstance(autonomy, AutonomyLevel) else AutonomyLevel.L1,
        investor_qualified=False,
    )
