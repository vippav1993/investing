from __future__ import annotations

import pytest
from pydantic import BaseModel

from moex_agent.core.determinism import canonical_model_hash, deterministic_uuid


class Payload(BaseModel):
    value: int


def test_deterministic_uuid_and_model_hash() -> None:
    first = deterministic_uuid("strategy", "same-key")
    assert first == deterministic_uuid("strategy", "same-key")
    assert first != deterministic_uuid("risk", "same-key")
    assert canonical_model_hash(Payload(value=1)) == canonical_model_hash(Payload(value=1))
    with pytest.raises(ValueError):
        deterministic_uuid("strategy", "")
