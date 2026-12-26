from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, Literal, TypeVar
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb

from moex_agent.core.audit import canonical_sha256

ExperimentSplit = Literal["IS", "OOS", "LOCKBOX", "DEV"]
CreatedBy = Literal["HUMAN", "QUANT_AGENT", "LLM_AGENT", "CI"]
R = TypeVar("R")


class ExperimentRegistryError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def register_trial(
    conn: Connection[Any],
    *,
    experiment_family: str,
    strategy_id: str,
    code_version: str,
    params: Mapping[str, Any],
    dataset_hash: str,
    split: ExperimentSplit,
    created_by: CreatedBy,
    started_at: datetime,
) -> UUID:
    if not experiment_family or not strategy_id or len(code_version) < 7:
        raise ExperimentRegistryError("TRIAL_IDENTITY_INVALID", "Invalid trial identity fields")
    if len(dataset_hash) != 64 or len(dataset_hash) == 0:
        raise ExperimentRegistryError("DATASET_HASH_INVALID", "dataset_hash must be SHA-256 hex")
    params_dict = dict(params)
    params_hash = canonical_sha256(params_dict)
    trial_id = uuid4()
    sql = """
INSERT INTO experiment_trials (
    trial_id, experiment_family, strategy_id, code_version,
    params, params_sha256, dataset_hash, split, is_lockbox,
    status, created_by, started_at
) VALUES (
    %(trial_id)s, %(family)s, %(strategy_id)s, %(code_version)s,
    %(params)s, %(params_hash)s, %(dataset_hash)s, %(split)s, %(is_lockbox)s,
    'RUNNING', %(created_by)s, %(started_at)s
)
"""
    values = {
        "trial_id": trial_id,
        "family": experiment_family,
        "strategy_id": strategy_id,
        "code_version": code_version,
        "params": Jsonb(params_dict),
        "params_hash": params_hash,
        "dataset_hash": dataset_hash,
        "split": split,
        "is_lockbox": split == "LOCKBOX",
        "created_by": created_by,
        "started_at": started_at,
    }
    with conn.cursor() as cur:
        cur.execute(sql, values)
    conn.commit()
    return trial_id


def complete_trial(
    conn: Connection[Any], *, trial_id: UUID, metrics: Mapping[str, Any], finished_at: datetime
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
UPDATE experiment_trials
SET status = 'COMPLETED', metrics = %(metrics)s, finished_at = %(finished_at)s, failure_reason = NULL
WHERE trial_id = %(trial_id)s AND status = 'RUNNING'
""",
            {"trial_id": trial_id, "metrics": Jsonb(dict(metrics)), "finished_at": finished_at},
        )
    conn.commit()


def fail_trial(
    conn: Connection[Any], *, trial_id: UUID, failure_reason: str, finished_at: datetime
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
UPDATE experiment_trials
SET status = 'FAILED', failure_reason = %(reason)s, finished_at = %(finished_at)s
WHERE trial_id = %(trial_id)s AND status = 'RUNNING'
""",
            {"trial_id": trial_id, "reason": failure_reason[:2000], "finished_at": finished_at},
        )
    conn.commit()


def run_registered_experiment[R](
    conn: Connection[Any],
    *,
    experiment_family: str,
    strategy_id: str,
    code_version: str,
    params: Mapping[str, Any],
    dataset_hash: str,
    split: ExperimentSplit,
    created_by: CreatedBy,
    started_at: datetime,
    compute: Callable[[], R],
    finished_at: Callable[[], datetime],
    metrics_from: Callable[[R], Mapping[str, Any]] | None = None,
) -> tuple[UUID, R]:
    trial_id = register_trial(
        conn,
        experiment_family=experiment_family,
        strategy_id=strategy_id,
        code_version=code_version,
        params=params,
        dataset_hash=dataset_hash,
        split=split,
        created_by=created_by,
        started_at=started_at,
    )
    try:
        result = compute()
    except Exception as exc:
        fail_trial(
            conn,
            trial_id=trial_id,
            failure_reason=f"{type(exc).__name__}: {exc}",
            finished_at=finished_at(),
        )
        raise
    payload = metrics_from(result) if metrics_from is not None else _mapping_result(result)
    complete_trial(conn, trial_id=trial_id, metrics=payload, finished_at=finished_at())
    return trial_id, result


def _mapping_result(value: object) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ExperimentRegistryError(
            "METRICS_EXTRACTOR_REQUIRED", "metrics_from is required for non-mapping results"
        )
    return value
