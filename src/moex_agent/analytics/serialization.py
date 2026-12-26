from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID


def to_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(UTC)


def api_dict(value: Mapping[str, Any]) -> dict[str, Any]:
    return {str(k): api_safe(v) for k, v in value.items()}


def api_safe(value: Any) -> Any:
    """Convert analytics values to JSON-native types without float precision loss.

    Unlike FastAPI's default jsonable_encoder, Decimal values stay exact strings and
    timestamps are normalized to UTC ISO-8601 strings. Naive datetimes are rejected.
    """
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return to_utc(value).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if hasattr(value, "model_dump"):
        return api_safe(value.model_dump(mode="python"))
    if isinstance(value, Mapping):
        return {str(k): api_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [api_safe(v) for v in value]
    return value
