from __future__ import annotations

from typing import Literal
from uuid import NAMESPACE_OID, UUID, uuid5

from pydantic import BaseModel

from moex_agent.core.audit import canonical_sha256

DeterministicIdKind = Literal[
    "strategy", "risk", "oms", "idempotency", "paper", "incident", "experiment", "ledger"
]

_KINDS: tuple[DeterministicIdKind, ...] = (
    "strategy",
    "risk",
    "oms",
    "idempotency",
    "paper",
    "incident",
    "experiment",
    "ledger",
)
_NAMESPACES: dict[DeterministicIdKind, UUID] = {
    kind: uuid5(NAMESPACE_OID, f"moex-agent:deterministic-v1:{kind}") for kind in _KINDS
}


def deterministic_uuid(kind: DeterministicIdKind, canonical_key: str) -> UUID:
    if not canonical_key:
        raise ValueError("canonical_key must be non-empty")
    return uuid5(_NAMESPACES[kind], canonical_key)


def canonical_model_hash(model: BaseModel) -> str:
    return canonical_sha256(model.model_dump(mode="json"))
