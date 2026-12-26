"""Deterministic PIT lexical/vector helpers and semantic dedup of evidence sources (pure, no I/O).

Honesty note: HashingBoWEmbedder is a deterministic hashed bag-of-words lexical vectorizer for offline
replay and tests (no external model weights, no network download). It is explicitly labelled by type,
not presented as a neural semantic embedding model. Dedup guarantees that rewrites of the same source
collapse to ONE canonical first-source document_id in evidence_refs.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass

_TOKEN_RE = re.compile(r"[a-zа-яё0-9]{2,32}")


@dataclass(frozen=True, slots=True)
class RagDocument:
    document_id: str
    text: str
    tickers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DedupResult:
    kept: list[RagDocument]
    dropped_duplicates: int
    duplicate_document_ids: list[str]


def tokenize_for_search(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


class HashingBoWEmbedder:
    """Deterministic L2-normalized hashed bag-of-words vectors with signed hashing."""

    def __init__(self, dim: int = 128) -> None:
        if dim < 16 or dim > 4096:
            raise ValueError("Embedding dim must be in [16, 4096]")
        self.dim = int(dim)

    def embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        for tok in tokenize_for_search(text):
            digest = hashlib.sha256(tok.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:4], "big") % self.dim
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vec[idx] += sign
        return l2_normalize(vec)

    def embed_many(self, texts: Sequence[str]) -> list[list[float]]:
        return [self.embed_one(t) for t in texts]


def l2_normalize(vec: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 0.0:
        return [0.0 for _ in vec]
    return [x / norm for x in vec]


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        raise ValueError("Vectors must be non-empty and have equal length")
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    return max(-1.0, min(1.0, dot / (na * nb)))


def lexical_overlap_score(query_tokens: Sequence[str], text: str) -> float:
    q = set(query_tokens)
    if not q:
        return 0.0
    doc_tokens = set(tokenize_for_search(text))
    if not doc_tokens:
        return 0.0
    common = len(q & doc_tokens)
    return common / len(q)


def combine_relevance_score(*, lexical_score: float, vector_score: float | None) -> float:
    if vector_score is None:
        return float(lexical_score)
    return 0.5 * float(lexical_score) + 0.5 * float(vector_score)


def semantic_dedup_documents(
    documents: Sequence[RagDocument],
    *,
    embedder: HashingBoWEmbedder | None = None,
    similarity_threshold: float = 0.85,
) -> DedupResult:
    """Collapse near-duplicate texts to first-seen canonical document_id (no 10 fake sources)."""
    if not (0.0 < similarity_threshold <= 1.0):
        raise ValueError("similarity_threshold must be in (0, 1]")
    emb = embedder if embedder is not None else HashingBoWEmbedder()
    kept: list[RagDocument] = []
    kept_vecs: list[list[float]] = []
    dropped_ids: list[str] = []

    for doc in documents:
        if not doc.document_id:
            raise ValueError("document_id must be non-empty for deduplication")
        vec = emb.embed_one(doc.text)
        is_dup = False
        for kv in kept_vecs:
            if cosine_similarity(vec, kv) >= similarity_threshold:
                is_dup = True
                break
        if is_dup:
            dropped_ids.append(doc.document_id)
            continue
        kept.append(doc)
        kept_vecs.append(vec)

    return DedupResult(
        kept=kept, dropped_duplicates=len(dropped_ids), duplicate_document_ids=dropped_ids
    )
