from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Protocol

from moex_agent.core.messages import BarEvent


class _HasIngestSeq(Protocol):
    ingest_seq: int | None


class ReplayOrderError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def replay_order_key(event: _HasIngestSeq) -> int:
    """Replay order is strictly `ingest_seq` (actual arrival order). Sorting by event_ts is forbidden."""
    if event.ingest_seq is None:
        raise ReplayOrderError("INGEST_SEQ_MISSING", "Replay event lacks DB ingest_seq")
    return event.ingest_seq


def validate_ingest_seq_strictly_increasing(seqs: Iterable[int]) -> None:
    previous: int | None = None
    for seq in seqs:
        if seq <= 0:
            raise ReplayOrderError("INGEST_SEQ_NOT_POSITIVE", "ingest_seq must be > 0")
        if previous is not None and seq <= previous:
            raise ReplayOrderError(
                "INGEST_SEQ_NOT_MONOTONIC",
                f"Replay stream is not in ingest_seq arrival order ({previous} then {seq}) — "
                "sorting by event_ts is forbidden",
            )
        previous = seq


def bar_available_for_decision(bar: BarEvent, now: datetime) -> bool:
    """Bar [start_ts, end_ts) usable only at >= available_ts (>= end_ts + feed_delay) and not stale."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now >= bar.available_ts and not bar.is_stale
