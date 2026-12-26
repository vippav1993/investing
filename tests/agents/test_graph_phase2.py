from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from moex_agent.agents.graph import (
    ALLOWED_EDGES,
    GraphDocumentInput,
    ResearchGraphError,
    ResearchGraphRequest,
    ResearchStateGraph,
)
from moex_agent.core.enums import AutonomyLevel

T0 = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
UID = "uid-graph-sber"
CODE_VER = "model-ver-2026-01"
STRAT = "llm_news_graph_test"


def _req(**kw: object) -> ResearchGraphRequest:
    base: dict[str, object] = {
        "instrument_uid": UID,
        "ticker": "SBER",
        "class_code": "TQBR",
        "strategy_id": STRAT,
        "code_version": CODE_VER,
        "ref_price": Decimal("100"),
        "max_entry_price": Decimal("102"),
        "invalidation_price": Decimal("95"),
        "risk_budget_rub": Decimal("10000"),
        "horizon_seconds": 3600,
        "data_asof": T0,
        "trusted_now": T0,
        "autonomy": AutonomyLevel.L2,
        "allowed_instruments": {UID: ("SBER", "TQBR")},
        "allowed_code_versions": frozenset({CODE_VER}),
    }
    base.update(kw)
    return ResearchGraphRequest(**base)


def _doc(doc_id: str, text: str, ts: datetime) -> GraphDocumentInput:
    return GraphDocumentInput(document_id=doc_id, text=text, ingested_ts=ts)


def _signal_dict(evidence: list[str]) -> dict[str, object]:
    return {
        "signal_id": str(uuid4()),
        "strategy_id": STRAT,
        "code_version": CODE_VER,
        "source": "LLM_AGENT",
        "instrument_uid": UID,
        "ticker": "SBER",
        "class_code": "TQBR",
        "direction": "LONG",
        "horizon_seconds": 3600,
        "generated_at": T0.isoformat(),
        "data_asof": (T0 - timedelta(seconds=2)).isoformat(),
        "valid_until": (T0 + timedelta(minutes=15)).isoformat(),
        "ref_price": "100",
        "max_entry_price": "101.5",
        "risk_budget_rub": "10000",
        "invalidation_price": "95",
        "evidence_refs": evidence,
    }


def test_graph_allowed_edges_form_dag_and_forbid_skipping_validation() -> None:
    assert ALLOWED_EDGES["VALIDATE"] == frozenset({"DONE"})
    assert "PROPOSE" not in ALLOWED_EDGES["INGEST"]
    assert ALLOWED_EDGES["DONE"] == frozenset()
    g = ResearchStateGraph(lambda _m: asyncio.sleep(0, result="{}"))
    with pytest.raises(ResearchGraphError) as e1:
        g._advance("INGEST", "PROPOSE")
    assert e1.value.code == "GRAPH_EDGE_FORBIDDEN"
    with pytest.raises(ResearchGraphError):
        g._advance("VALIDATE", "INGEST")


def test_graph_positive_signal_dedup_and_isolated_prompt() -> None:
    docs = [
        _doc(
            "doc-a",
            "Сбербанк увеличил дивиденды за год согласно решению совета директоров",
            T0 - timedelta(minutes=10),
        ),
        _doc(
            "doc-a-copy",
            "Сбербанк увеличил дивиденды за год согласно решению совета директоров.",
            T0 - timedelta(minutes=9),
        ),
        _doc("doc-future", "Секретные будущие новости о выкупе акций", T0 + timedelta(minutes=5)),
    ]
    seen_msgs: list[list[dict[str, str]]] = []

    async def fake_llm(msgs: list[dict[str, str]]) -> str:
        seen_msgs.append(msgs)
        return json.dumps(_signal_dict(["doc-a"]))

    res = asyncio.run(ResearchStateGraph(fake_llm).run(_req(), docs))
    assert res.status == "SIGNAL_READY" and res.signal is not None
    assert res.signal.source.value == "LLM_AGENT"
    assert res.used_evidence_ids == ["doc-a"]
    assert res.dedup_dropped_count == 1
    assert [s.node for s in res.steps] == ["INGEST", "DEDUP", "PROPOSE", "VALIDATE", "DONE"]
    assert all(s.outcome in ("OK", "SKIPPED") for s in res.steps)
    prompt_user = seen_msgs[0][1]["content"]
    assert "doc-a" in prompt_user and "doc-a-copy" not in prompt_user
    assert "doc-future" not in prompt_user and "Секретные будущие" not in prompt_user
    assert prompt_user.count("UNTRUSTED_CONTENT_BLOCK_7F3A") == 2


def test_graph_no_pit_documents_short_circuits_without_calling_llm() -> None:
    called = {"n": 0}

    async def fake_llm(_msgs: list[dict[str, str]]) -> str:
        called["n"] += 1
        return "{}"

    res = asyncio.run(
        ResearchStateGraph(fake_llm).run(
            _req(), [_doc("fut", "Будущий документ о сделках", T0 + timedelta(minutes=1))]
        )
    )
    assert res.status == "REJECTED"
    assert res.rejected_codes == ["NO_PIT_DOCUMENTS_AVAILABLE"]
    assert called["n"] == 0


def test_graph_reference_to_dedup_dropped_copy_is_rejected() -> None:
    docs = [
        _doc(
            "canon",
            "Дивиденды Сбербанка составят тридцать пять рублей на одну акцию в этом году",
            T0 - timedelta(minutes=20),
        ),
        _doc(
            "dropped-copy",
            "Дивиденды Сбербанка составят тридцать пять рублей на одну акцию в этом году!",
            T0 - timedelta(minutes=15),
        ),
    ]

    async def fake_llm(_msgs: list[dict[str, str]]) -> str:
        return json.dumps(_signal_dict(["dropped-copy"]))

    res = asyncio.run(ResearchStateGraph(fake_llm).run(_req(), docs))
    assert res.status == "REJECTED"
    assert res.dedup_dropped_count == 1
    assert "EVIDENCE_REF_UNKNOWN" in res.rejected_codes


@pytest.mark.parametrize(
    "raw_out,expected_fragment",
    [
        ('{"action": "BUY"}', "SCHEMA_INVALID"),
        ("not json at all", "SCHEMA_INVALID"),
        ("", "LLM_EMPTY_RESPONSE"),
        ("   ", "LLM_EMPTY_RESPONSE"),
        ("x" * 25_000, "LLM_RESPONSE_TOO_LARGE"),
        ('{"strategy_id": "other"}', "SCHEMA_INVALID"),
    ],
)
def test_graph_invalid_or_untrusted_llm_outputs_rejected(
    raw_out: str, expected_fragment: str
) -> None:
    async def fake_llm(_msgs: list[dict[str, str]]) -> str:
        return raw_out

    res = asyncio.run(
        ResearchStateGraph(fake_llm).run(
            _req(),
            [_doc("d1", "Обычная деловая новость о банковском секторе", T0 - timedelta(minutes=1))],
        )
    )
    assert res.status == "REJECTED" and res.signal is None
    assert any(expected_fragment in c for c in res.rejected_codes)


def test_graph_llm_exception_code_recorded_without_exception_text_leak() -> None:
    class CustomLlmError(RuntimeError):
        code = "HTTP_429_RATE_LIMIT"

    async def failing_llm(_msgs: list[dict[str, str]]) -> str:
        raise CustomLlmError("https://api.example/v1?api_key=SECRET_VALUE")

    res = asyncio.run(
        ResearchStateGraph(failing_llm).run(
            _req(), [_doc("d1", "Деловая новость компании", T0 - timedelta(minutes=1))]
        )
    )
    assert res.status == "REJECTED"
    assert res.rejected_codes == ["LLM_UNAVAILABLE:HTTP_429_RATE_LIMIT"]
    assert "SECRET_VALUE" not in json.dumps(res.model_dump(mode="json"), ensure_ascii=False)


@pytest.mark.parametrize(
    "req_kw,sig_mutate,expected_code",
    [
        ({"autonomy": AutonomyLevel.L3}, {}, "LLM_L3_FORBIDDEN"),
        (
            {"allowed_code_versions": frozenset({"other-version-1"})},
            {},
            "MODEL_VERSION_NOT_ALLOWED",
        ),
        ({"allowed_instruments": {}}, {}, "INSTRUMENT_NOT_IN_WHITELIST"),
        ({}, {"source": "QUANT_RULE"}, "SOURCE_NOT_LLM_AGENT"),
        (
            {},
            {"direction": "SHORT", "min_entry_price": "90", "max_entry_price": None},
            "LLM_SHORT_FORBIDDEN",
        ),
        ({}, {"strategy_id": "not_llm_strategy"}, "STRATEGY_ID_MISMATCH"),
        ({}, {"evidence_refs": ["not-shown-doc"]}, "EVIDENCE_REF_UNKNOWN"),
    ],
)
def test_graph_proposal_guard_codes_propagate(
    req_kw: dict[str, object], sig_mutate: dict[str, object], expected_code: str
) -> None:
    sig = _signal_dict(["d1"])
    sig.update(sig_mutate)

    async def fake_llm(_msgs: list[dict[str, str]]) -> str:
        return json.dumps(sig)

    res = asyncio.run(
        ResearchStateGraph(fake_llm).run(
            _req(**req_kw),
            [_doc("d1", "Подтверждённая новость о дивидендах банка", T0 - timedelta(minutes=5))],
        )
    )
    assert res.status == "REJECTED"
    assert expected_code in res.rejected_codes
    assert res.signal is None


def test_graph_constructor_bounds() -> None:
    with pytest.raises(ValueError):
        ResearchStateGraph(lambda _m: asyncio.sleep(0, result="{}"), max_response_chars=100)
    with pytest.raises(ValueError):
        ResearchStateGraph(lambda _m: asyncio.sleep(0, result="{}"), max_response_chars=999_999)
