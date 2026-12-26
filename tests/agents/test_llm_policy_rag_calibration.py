from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from moex_agent.agents.calibration import (
    brier_score,
    population_stability_index,
    reliability_curve,
)
from moex_agent.agents.llm_policy import LlmCircuitBreaker, LlmModelSpec
from moex_agent.agents.proposal_guard import LlmProposalRejectedError
from moex_agent.agents.rag import (
    HashingBoWEmbedder,
    RagDocument,
    combine_relevance_score,
    cosine_similarity,
    lexical_overlap_score,
    semantic_dedup_documents,
    tokenize_for_search,
)


def _spec_kwargs() -> dict[str, object]:
    return {
        "provider": "openai_compatible",
        "model_id": "research-model",
        "model_version": "ver-2026-12",
        "api_base_url": "https://api.example.com/v1",
        "input_rub_per_mtok": Decimal("100"),
        "output_rub_per_mtok": Decimal("300"),
    }


def test_llm_model_spec_positive_and_temperature_literal_zero() -> None:
    spec = LlmModelSpec(**_spec_kwargs())
    assert spec.temperature == 0
    with pytest.raises(ValidationError):
        LlmModelSpec(**{**_spec_kwargs(), "temperature": 1})
    with pytest.raises(ValidationError):
        LlmModelSpec(**{**_spec_kwargs(), "temperature": "0.2"})


@pytest.mark.parametrize(
    "override",
    [
        {"api_base_url": "http://api.example.com/v1"},
        {"api_base_url": "ftp://api.example.com/v1"},
        {"api_base_url": "https://user:pass@api.example.com/v1"},
        {"api_base_url": "https:///no-host"},
        {"knowledge_cutoff": date(2026, 6, 1)},
        {"cutoff_source_url": "https://docs.example.com/cutoff"},
        {"cutoff_verified_at": date(2026, 12, 1)},
        {
            "knowledge_cutoff": date(2026, 6, 1),
            "cutoff_verified_at": date(2026, 12, 1),
            "cutoff_source_url": "",
        },
        {"model_version": "short"},
        {"provider": "BadProvider"},
        {"input_rub_per_mtok": Decimal("0")},
        {"output_rub_per_mtok": Decimal("-1")},
    ],
)
def test_llm_model_spec_invalid_configs_rejected(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        LlmModelSpec(**{**_spec_kwargs(), **override})


def test_llm_model_spec_backtest_cutoff_guard() -> None:
    no_cutoff = LlmModelSpec(**_spec_kwargs())
    with pytest.raises(LlmProposalRejectedError) as e1:
        no_cutoff.assert_backtest_permitted(date(2026, 7, 1))
    assert e1.value.rule_codes == ["LLM_CUTOFF_UNKNOWN_BACKTEST_FORBIDDEN"]

    spec = LlmModelSpec(
        **_spec_kwargs(),
        knowledge_cutoff=date(2026, 6, 1),
        cutoff_source_url="https://docs.example.com/model-card",
        cutoff_verified_at=date(2026, 12, 1),
    )
    with pytest.raises(LlmProposalRejectedError) as e2:
        spec.assert_backtest_permitted(date(2026, 6, 1))
    assert e2.value.rule_codes == ["LLM_BACKTEST_START_NOT_AFTER_CUTOFF"]
    with pytest.raises(LlmProposalRejectedError):
        spec.assert_backtest_permitted(date(2026, 5, 31))
    spec.assert_backtest_permitted(date(2026, 6, 2))


def test_circuit_breaker_full_lifecycle_and_half_open_single_flight() -> None:
    with pytest.raises(ValueError):
        LlmCircuitBreaker(failure_threshold=0)
    with pytest.raises(ValueError):
        LlmCircuitBreaker(open_cooldown_seconds=0)

    cb = LlmCircuitBreaker(failure_threshold=3, open_cooldown_seconds=60.0)
    assert cb.state == "closed" and cb.allow(0.0)
    cb.record_failure(1.0)
    cb.record_failure(2.0)
    assert cb.state == "closed" and cb.consecutive_failures == 2
    cb.record_success()
    assert cb.consecutive_failures == 0

    for t in (3.0, 4.0, 5.0):
        cb.record_failure(t)
    assert cb.state == "open" and cb.trips_total == 1
    assert cb.allow(64.9) is False
    assert cb.suppressed_calls == 1
    assert cb.allow(65.0) is True
    assert cb.state == "half_open"
    # Second concurrent trial while half-open probe in flight must be suppressed.
    assert cb.allow(65.1) is False
    assert cb.suppressed_calls == 2

    # Failed half-open probe trips OPEN again and increments trips_total (1 -> 2).
    cb.record_failure(66.0)
    assert cb.state == "open"
    assert cb.trips_total == 2

    # Successful half-open probe closes breaker.
    assert cb.allow(126.0) is True
    cb.record_success()
    assert cb.state == "closed" and cb.consecutive_failures == 0
    assert cb.allow(126.5) is True


def test_circuit_breaker_nonconsecutive_failures_do_not_open() -> None:
    cb = LlmCircuitBreaker(failure_threshold=2, open_cooldown_seconds=10.0)
    cb.record_failure(0.0)
    cb.record_success()
    cb.record_failure(1.0)
    assert cb.state == "closed"


def test_rag_embedder_deterministic_and_dedup_keeps_first_source() -> None:
    emb = HashingBoWEmbedder(dim=64)
    with pytest.raises(ValueError):
        HashingBoWEmbedder(dim=8)
    v1 = emb.embed_one("Сбербанк увеличил чистую прибыль в третьем квартале")
    v2 = emb.embed_one("Сбербанк увеличил чистую прибыль в третьем квартале")
    assert v1 == v2
    assert abs(sum(x * x for x in v1) - 1.0) < 1e-9
    assert cosine_similarity(v1, v2) == pytest.approx(1.0)
    assert cosine_similarity([0.0, 0.0], [1.0, 0.0]) == 0.0
    with pytest.raises(ValueError):
        cosine_similarity([1.0], [1.0, 2.0])
    assert emb.embed_many(["текст один", "текст два"]) == [
        emb.embed_one("текст один"),
        emb.embed_one("текст два"),
    ]

    docs = [
        RagDocument(
            document_id="src-first",
            text="Сбербанк увеличил чистую прибыль в третьем квартале на десять процентов год к году",
        ),
        RagDocument(
            document_id="src-copy-rewrite",
            text="Сбербанк увеличил чистую прибыль в третьем квартале на десять процентов год к году!",
        ),
        RagDocument(
            document_id="src-other",
            text="Центральный банк сохранил ключевую ставку без изменений на ближайшее заседание",
        ),
    ]
    dd = semantic_dedup_documents(docs, similarity_threshold=0.85)
    assert dd.dropped_duplicates == 1
    assert dd.duplicate_document_ids == ["src-copy-rewrite"]
    assert [k.document_id for k in dd.kept] == ["src-first", "src-other"]

    with pytest.raises(ValueError):
        semantic_dedup_documents([RagDocument(document_id="", text="abc")])
    with pytest.raises(ValueError):
        semantic_dedup_documents(docs, similarity_threshold=0.0)
    with pytest.raises(ValueError):
        semantic_dedup_documents(docs, similarity_threshold=1.5)


def test_rag_tokenize_overlap_and_combined_score() -> None:
    toks = tokenize_for_search("Прибыль, EBITDA-2026! x a")
    assert "прибыль" in toks and "ebitda" in toks and "2026" in toks
    assert "x" not in toks and "a" not in toks
    assert lexical_overlap_score(["прибыль", "ставка"], "Прибыль банка выросла") == pytest.approx(
        0.5
    )
    assert lexical_overlap_score([], "текст") == 0.0
    assert lexical_overlap_score(["прибыль"], "") == 0.0
    assert combine_relevance_score(lexical_score=0.8, vector_score=None) == pytest.approx(0.8)
    assert combine_relevance_score(lexical_score=0.8, vector_score=0.4) == pytest.approx(0.6)


def test_brier_score_reference_and_validation() -> None:
    assert brier_score([1.0, 0.0], [1, 0]) == pytest.approx(0.0)
    assert brier_score([0.5, 0.5], [1, 0]) == pytest.approx(0.25)
    assert brier_score([0.8, 0.4], [1, 1]) == pytest.approx((0.04 + 0.36) / 2)
    for probs, outs in (
        ([], []),
        ([0.5], [1, 0]),
        ([1.2], [1]),
        ([-0.1], [0]),
        ([float("nan")], [1]),
        ([0.5], [2]),
    ):
        with pytest.raises(ValueError):
            brier_score(probs, outs)


def test_reliability_curve_bins_and_p1_last_bin() -> None:
    probs = [0.0, 0.05, 0.5, 0.95, 1.0]
    outs = [0, 0, 0, 1, 1]
    curve = reliability_curve(probs, outs, bins=2)
    assert len(curve) == 2
    assert sum(b.count for b in curve) == 5
    assert curve[0].count == 2 and curve[1].count == 3
    assert curve[1].lower == pytest.approx(0.5) and curve[1].upper == pytest.approx(1.0)
    assert curve[1].mean_predicted is not None
    assert curve[1].empirical_frequency == pytest.approx(2 / 3)
    with pytest.raises(ValueError):
        reliability_curve(probs, outs, bins=0)


def test_psi_zero_for_identical_positive_for_shift_and_validation() -> None:
    e = [0.2, 0.3, 0.5]
    assert population_stability_index(e, e) == pytest.approx(0.0, abs=1e-12)
    psi_shift = population_stability_index(e, [0.6, 0.3, 0.1])
    assert psi_shift > 0.1
    with pytest.raises(ValueError):
        population_stability_index([0.5], [0.5])
    with pytest.raises(ValueError):
        population_stability_index([0.5, 0.5], [0.2, 0.2, 0.6])
    with pytest.raises(ValueError):
        population_stability_index([-0.1, 1.1], [0.5, 0.5])
    with pytest.raises(ValueError):
        population_stability_index([0.0, 0.0], [0.5, 0.5])
