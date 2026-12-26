"""PostgreSQL persistence and PIT retrieval for `documents` (existing schema, no migrations).

Uses ONLY `SELECT` and `INSERT` on `documents` (role `moex_app` has SELECT/INSERT; append/INSERT-only
semantics respected — `ON CONFLICT (content_hash) DO NOTHING`, never UPDATE/DELETE).
PIT invariants:
- `content_hash` = SHA-256 of whitespace-normalized text (exact dedup of re-published texts).
- `document_id` is deterministic from `content_hash` (idempotent re-ingest).
- `available_ts` = `ingested_ts` (our actual fetch/persist UTC time): a wrong publisher date in the future
  never hides the document, and a claimed old `published_ts` never pulls it into the past.
- `trust_level` is always `'EXTERNAL_UNTRUSTED'` (DB CHECK enforces it as well).
- PIT search applies `WHERE ingested_ts <= :as_of AND available_ts <= :as_of` IN SQL BEFORE any ranking
  or LIMIT, so future documents can never crowd out the top-K candidate set (ADR-0007 §4).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Connection, Engine

from moex_agent.agents.rag import (
    HashingBoWEmbedder,
    combine_relevance_score,
    cosine_similarity,
    lexical_overlap_score,
    tokenize_for_search,
)
from moex_agent.agents.security import normalize_whitespace
from moex_agent.core.audit_store import json_safe
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.time import ensure_utc


@dataclass(frozen=True, slots=True)
class StoredDocument:
    document_id: UUID
    content_hash: str
    ingested_ts: datetime
    available_ts: datetime
    inserted_new: bool


@dataclass(frozen=True, slots=True)
class DocumentRecordFull:
    document_id: str
    text: str
    ingested_ts: datetime
    available_ts: datetime
    published_ts: datetime | None
    title: str | None
    source_url: str
    tickers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DocumentSearchHit:
    document: DocumentRecordFull
    score: float


def compute_content_hash(text_value: str) -> str:
    norm = normalize_whitespace(text_value)
    if not norm:
        raise ValueError("Document text must not be empty after normalization")
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def insert_document_on_conn(
    conn: Connection,
    *,
    source: str,
    source_url: str,
    content_text: str,
    ingested_ts: datetime,
    publisher: str | None = None,
    title: str | None = None,
    published_ts: datetime | None = None,
    tickers: Sequence[str] = (),
    related_instrument_uids: Sequence[str] = (),
    language: str = "ru",
    metadata: Mapping[str, Any] | None = None,
) -> StoredDocument:
    chash = compute_content_hash(content_text)
    doc_id = deterministic_uuid("ledger", f"document:{chash}")
    ts_ing = ensure_utc(ingested_ts)
    available_ts = ts_ing
    norm_text = normalize_whitespace(content_text)
    clean_tickers = sorted({t.strip().upper() for t in tickers if t and t.strip()})

    ins = conn.execute(
        text(
            "INSERT INTO documents ("
            " document_id, source, source_url, publisher, title, content_text, content_hash,"
            " published_ts, ingested_ts, available_ts, tickers, related_instrument_uids,"
            " language, trust_level, metadata)"
            " VALUES ("
            " :did, :src, :surl, :pub, :title, :txt, :ch, :pts, :its, :ats,"
            " :tickers, :iuids, :lang, 'EXTERNAL_UNTRUSTED', CAST(:meta AS jsonb))"
            " ON CONFLICT (content_hash) DO NOTHING"
        ),
        {
            "did": doc_id,
            "src": source,
            "surl": source_url,
            "pub": publisher,
            "title": title,
            "txt": norm_text,
            "ch": chash,
            "pts": ensure_utc(published_ts) if published_ts is not None else None,
            "its": ts_ing,
            "ats": available_ts,
            "tickers": clean_tickers,
            "iuids": list(related_instrument_uids),
            "lang": language,
            "meta": json.dumps(json_safe(dict(metadata or {})), ensure_ascii=False, sort_keys=True),
        },
    )
    inserted = ins.rowcount == 1
    row = conn.execute(
        text(
            "SELECT document_id, ingested_ts, available_ts FROM documents WHERE content_hash = :ch"
        ),
        {"ch": chash},
    ).one()
    return StoredDocument(
        document_id=UUID(str(row[0])),
        content_hash=chash,
        ingested_ts=ensure_utc(row[1]),
        available_ts=ensure_utc(row[2]),
        inserted_new=inserted,
    )


def save_document(
    engine: Engine,
    *,
    source: str,
    source_url: str,
    content_text: str,
    ingested_ts: datetime,
    publisher: str | None = None,
    title: str | None = None,
    published_ts: datetime | None = None,
    tickers: Sequence[str] = (),
    related_instrument_uids: Sequence[str] = (),
    language: str = "ru",
    metadata: Mapping[str, Any] | None = None,
) -> StoredDocument:
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL synchronous_commit = on"))
        return insert_document_on_conn(
            conn,
            source=source,
            source_url=source_url,
            content_text=content_text,
            ingested_ts=ingested_ts,
            publisher=publisher,
            title=title,
            published_ts=published_ts,
            tickers=tickers,
            related_instrument_uids=related_instrument_uids,
            language=language,
            metadata=metadata,
        )


def _row_to_record(row: Any) -> DocumentRecordFull:
    return DocumentRecordFull(
        document_id=str(row["document_id"]),
        text=str(row["content_text"]),
        ingested_ts=ensure_utc(row["ingested_ts"]),
        available_ts=ensure_utc(row["available_ts"]),
        published_ts=ensure_utc(row["published_ts"]) if row["published_ts"] is not None else None,
        title=str(row["title"]) if row["title"] is not None else None,
        source_url=str(row["source_url"]),
        tickers=tuple(str(t) for t in (row["tickers"] or ())),
    )


def load_documents_pit_by_ids(
    engine: Engine, *, document_ids: Sequence[str], as_of: datetime
) -> list[DocumentRecordFull]:
    """Strict SQL PIT filter by document_id list and `ingested_ts <= as_of AND available_ts <= as_of`."""
    if not document_ids:
        return []
    uuids: list[UUID] = []
    for d in document_ids:
        try:
            uuids.append(UUID(str(d)))
        except ValueError as exc:
            raise ValueError(f"Invalid document UUID: {d}") from exc
    stmt = text(
        "SELECT document_id::text AS document_id, content_text, ingested_ts, available_ts,"
        " published_ts, title, source_url, tickers FROM documents"
        " WHERE document_id IN :ids AND ingested_ts <= :as_of AND available_ts <= :as_of"
        " ORDER BY ingested_ts ASC, document_id ASC"
    ).bindparams(bindparam("ids", expanding=True))
    with engine.connect() as conn:
        rows = conn.execute(stmt, {"ids": uuids, "as_of": ensure_utc(as_of)}).mappings().all()
    return [_row_to_record(r) for r in rows]


def load_documents_ingested_at_pit(
    engine: Engine, *, document_ids: Sequence[str], as_of: datetime
) -> dict[str, datetime]:
    if not document_ids:
        return {}
    uuids = [UUID(str(d)) for d in document_ids]
    stmt = text(
        "SELECT document_id::text AS document_id, ingested_ts FROM documents"
        " WHERE document_id IN :ids AND ingested_ts <= :as_of"
    ).bindparams(bindparam("ids", expanding=True))
    with engine.connect() as conn:
        rows = conn.execute(stmt, {"ids": uuids, "as_of": ensure_utc(as_of)}).mappings().all()
    return {str(r["document_id"]): ensure_utc(r["ingested_ts"]) for r in rows}


def search_documents_pit(
    engine: Engine,
    *,
    query_text: str,
    as_of: datetime,
    limit: int = 5,
    tickers: Sequence[str] = (),
    embedder: HashingBoWEmbedder | None = None,
    candidate_multiplier: int = 20,
) -> list[DocumentSearchHit]:
    if limit < 1 or limit > 50 or candidate_multiplier < 1:
        raise ValueError("limit must be in 1..50 and candidate_multiplier >= 1")
    ts_asof = ensure_utc(as_of)
    clean_tickers = sorted({t.strip().upper() for t in tickers if t and t.strip()})
    cand_limit = min(1000, max(limit, limit * candidate_multiplier))

    sql = (
        "SELECT document_id::text AS document_id, content_text, ingested_ts, available_ts,"
        " published_ts, title, source_url, tickers FROM documents"
        " WHERE ingested_ts <= :as_of AND available_ts <= :as_of"
    )
    params: dict[str, Any] = {"as_of": ts_asof, "lim": cand_limit}
    if clean_tickers:
        sql += " AND tickers && CAST(:tickers AS text[])"
        params["tickers"] = clean_tickers
    sql += " ORDER BY available_ts DESC, document_id ASC LIMIT :lim"

    with engine.connect() as conn:
        rows = conn.execute(text(sql), params).mappings().all()
    records = [_row_to_record(r) for r in rows]

    q_tokens = tokenize_for_search(query_text)
    emb = embedder if embedder is not None else HashingBoWEmbedder()
    q_vec = emb.embed_one(query_text) if query_text.strip() else None

    scored: list[DocumentSearchHit] = []
    for rec in records:
        lex = lexical_overlap_score(q_tokens, rec.text)
        vscore: float | None = None
        if q_vec is not None:
            vscore = max(0.0, cosine_similarity(q_vec, emb.embed_one(rec.text)))
        score = combine_relevance_score(lexical_score=lex, vector_score=vscore)
        scored.append(DocumentSearchHit(document=rec, score=score))

    scored.sort(key=lambda h: (-h.score, h.document.ingested_ts, h.document.document_id))
    return scored[:limit]
