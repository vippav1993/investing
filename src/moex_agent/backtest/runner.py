from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from psycopg import Connection
from pydantic import BaseModel, ConfigDict

from moex_agent.backtest.engine import PipelineResult, StrategyBacktestEngine
from moex_agent.backtest.experiments import (
    CreatedBy,
    ExperimentSplit,
    run_registered_experiment,
)
from moex_agent.backtest.metrics import MetricsInputError, max_drawdown, sharpe_ratio
from moex_agent.core.messages import BarEvent, QuoteEvent
from moex_agent.strategies.features import TotalReturnAdjustment


class BacktestRunResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    trial_id: Any
    result: PipelineResult


def run_replay(
    engine_factory: Callable[[], StrategyBacktestEngine],
    events: list[BarEvent | QuoteEvent],
    adjustments: dict[str, list[TotalReturnAdjustment]] | None = None,
) -> PipelineResult:
    return engine_factory().run(events, adjustments=adjustments)


def run_backtest(
    conn: Connection[Any],
    *,
    engine_factory: Callable[[], StrategyBacktestEngine],
    events: list[BarEvent | QuoteEvent],
    adjustments: dict[str, list[TotalReturnAdjustment]] | None = None,
    experiment_family: str,
    strategy_id: str,
    code_version: str,
    params: Mapping[str, Any],
    dataset_hash: str,
    split: ExperimentSplit,
    created_by: CreatedBy,
    started_at: datetime,
    finished_at: Callable[[], datetime],
) -> BacktestRunResult:
    trial_id, result = run_registered_experiment(
        conn,
        experiment_family=experiment_family,
        strategy_id=strategy_id,
        code_version=code_version,
        params=params,
        dataset_hash=dataset_hash,
        split=split,
        created_by=created_by,
        started_at=started_at,
        finished_at=finished_at,
        compute=lambda: engine_factory().run(events, adjustments=adjustments),
        metrics_from=_experiment_metrics,
    )
    return BacktestRunResult(trial_id=trial_id, result=result)


def _experiment_metrics(result: PipelineResult) -> Mapping[str, Any]:
    nav = [value for _, value in result.nav_points]
    returns = [(nav[i] / nav[i - 1]) - Decimal("1") for i in range(1, len(nav))]
    try:
        sr = sharpe_ratio(returns) if len(returns) >= 2 else Decimal("0")
    except MetricsInputError:
        sr = Decimal("0")
    dd = max_drawdown(nav) if nav else Decimal("0")
    return {
        "sharpe_periodic": str(sr),
        "max_drawdown": str(dd),
        "cash_drag_bps": str(result.cash_drag_bps),
        "fills_count": len(result.fills),
        "closed_trades_count": len(result.closed_trades),
        "decisions_sha256": result.decisions_sha256(),
        "intents_sha256": result.intents_sha256(),
        "veto_counts": result.veto_counts,
    }
