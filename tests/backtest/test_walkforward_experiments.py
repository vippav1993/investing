from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from moex_agent.backtest.experiments import (
    complete_trial,
    fail_trial,
    register_trial,
    run_registered_experiment,
)
from moex_agent.backtest.walkforward import (
    LabelInterval,
    WalkForwardError,
    purged_walk_forward_splits,
    run_walk_forward,
)

T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)


class FakeCursor:
    def __init__(self, owner: FakeConnection) -> None:
        self.owner = owner

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, object]) -> None:
        self.owner.calls.append(("sql", sql, params))


class FakeConnection:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.commits: list[str] = []

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def commit(self) -> None:
        self.commits.append("COMMIT")


def test_purge_embargo_and_fit_only_on_train() -> None:
    labels = [
        LabelInterval(label_start=T0 + timedelta(days=i), label_end=T0 + timedelta(days=i, hours=8))
        for i in range(30)
    ]
    windows = purged_walk_forward_splits(
        labels,
        train_size=5,
        validation_size=3,
        horizon=timedelta(hours=8),
        embargo=timedelta(days=1),
    )
    assert windows
    for window in windows:
        assert len(window.train_indices) == 5
        val_start = window.validation_start
        for idx in window.train_indices:
            assert labels[idx].label_end + timedelta(days=1) <= val_start
        assert set(window.train_indices).isdisjoint(window.validation_indices)
    with pytest.raises(WalkForwardError):
        purged_walk_forward_splits(
            labels,
            train_size=5,
            validation_size=3,
            horizon=timedelta(days=2),
            embargo=timedelta(days=1),
        )

    seen_train: list[tuple[int, ...]] = []

    def fit(indices: tuple[int, ...]) -> tuple[int, ...]:
        seen_train.append(indices)
        return indices

    predictions = run_walk_forward(
        list(range(30)),
        labels,
        train_size=5,
        validation_size=3,
        horizon=timedelta(hours=8),
        fit=fit,
        predict=lambda model, val: [Decimal(len(model)) for _ in val],
    )
    assert len(predictions) == len(seen_train) and predictions


def test_trial_is_committed_before_compute_and_failed_on_exception() -> None:
    conn = FakeConnection()

    def compute() -> dict[str, str]:
        assert len(conn.commits) == 1, "RUNNING trial must be committed before compute"
        return {"sharpe_periodic": "0.1"}

    _trial_id, result = run_registered_experiment(
        conn,  # type: ignore[arg-type]
        experiment_family="family",
        strategy_id="strategy",
        code_version="0123456",
        params={"window": 10},
        dataset_hash="a" * 64,
        split="IS",
        created_by="CI",
        started_at=T0,
        compute=compute,
        finished_at=lambda: T0 + timedelta(minutes=1),
    )
    assert result == {"sharpe_periodic": "0.1"} and len(conn.commits) == 2

    failing = FakeConnection()

    def boom() -> dict[str, str]:
        raise RuntimeError("worker crashed")

    with pytest.raises(RuntimeError, match="worker crashed"):
        run_registered_experiment(
            failing,  # type: ignore[arg-type]
            experiment_family="family",
            strategy_id="strategy",
            code_version="0123456",
            params={"window": 20},
            dataset_hash="b" * 64,
            split="OOS",
            created_by="HUMAN",
            started_at=T0,
            compute=boom,
            finished_at=lambda: T0 + timedelta(minutes=2),
        )
    assert len(failing.commits) == 2
    update_sql = [
        call[1]
        for call in failing.calls
        if isinstance(call[1], str) and call[1].lstrip().startswith("UPDATE")
    ]
    assert update_sql and "status = 'FAILED'" in update_sql[-1]


def test_manual_n_trials_not_in_registry_signatures() -> None:
    import inspect

    for fn in (register_trial, complete_trial, fail_trial, run_registered_experiment):
        assert "n_trials" not in inspect.signature(fn).parameters
