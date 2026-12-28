"""Structural protocol for bar-close strategies used by StrategyEngineService."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from moex_agent.core.messages import BarEvent
from moex_agent.core.signal import Signal
from moex_agent.strategies.baseline import PositionContext
from moex_agent.strategies.features import TotalReturnAdjustment


class BarStrategy(Protocol):
    def evaluate(
        self,
        *,
        instrument_uid: str,
        ticker: str,
        class_code: str,
        bars: Sequence[BarEvent],
        adjustments: Sequence[TotalReturnAdjustment],
        position: PositionContext,
        now: datetime,
        risk_budget_rub: Decimal,
        code_version: str,
        evidence_refs: Sequence[str] = (),
    ) -> Signal | None: ...
