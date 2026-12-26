from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from moex_agent.core.time import UtcDatetime


class WalkForwardError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class LabelInterval(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    label_start: UtcDatetime
    label_end: UtcDatetime

    def model_post_init(self, __context: object) -> None:
        if self.label_start >= self.label_end:
            raise ValueError("label_start must be < label_end")


class WalkForwardWindow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    train_indices: tuple[int, ...]
    validation_indices: tuple[int, ...]
    validation_start: UtcDatetime
    validation_end: UtcDatetime
    embargo: timedelta


class WalkForwardPrediction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    train_indices: tuple[int, ...]
    validation_indices: tuple[int, ...]
    predictions: tuple[Decimal, ...]


def purged_walk_forward_splits(
    labels: Sequence[LabelInterval],
    *,
    train_size: int,
    validation_size: int,
    horizon: timedelta,
    embargo: timedelta | None = None,
    step_size: int | None = None,
    expanding: bool = False,
) -> list[WalkForwardWindow]:
    effective_embargo = embargo if embargo is not None else horizon
    step = step_size if step_size is not None else validation_size
    if train_size < 1 or validation_size < 1 or step < 1:
        raise WalkForwardError("WALKFORWARD_SIZE_INVALID", "Sizes and step must be >= 1")
    if horizon < timedelta(0) or effective_embargo < horizon:
        raise WalkForwardError("EMBARGO_BELOW_HORIZON", "Embargo must be >= strategy horizon")
    if any(labels[idx].label_start > labels[idx + 1].label_start for idx in range(len(labels) - 1)):
        raise WalkForwardError("LABELS_NOT_CHRONOLOGICAL", "Labels must be sorted by label_start")
    if not labels:
        return []

    windows: list[WalkForwardWindow] = []
    val_start_idx = 0
    while val_start_idx + validation_size <= len(labels):
        val_slice = labels[val_start_idx : val_start_idx + validation_size]
        val_start = val_slice[0].label_start
        val_end = max(label.label_end for label in val_slice)
        train_pool: list[int] = []
        for idx, label in enumerate(labels[:val_start_idx]):
            if label.label_end > val_start:
                continue
            if label.label_end + effective_embargo > val_start:
                continue
            train_pool.append(idx)
        train_indices = tuple(train_pool if expanding else train_pool[-train_size:])
        if len(train_indices) >= (1 if expanding else train_size):
            windows.append(
                WalkForwardWindow(
                    train_indices=train_indices,
                    validation_indices=tuple(range(val_start_idx, val_start_idx + validation_size)),
                    validation_start=val_start,
                    validation_end=val_end,
                    embargo=effective_embargo,
                )
            )
        val_start_idx += step
    return windows


def run_walk_forward(
    items: Sequence[object],
    labels: Sequence[LabelInterval],
    *,
    train_size: int,
    validation_size: int,
    horizon: timedelta,
    fit: Callable[[tuple[int, ...]], object],
    predict: Callable[[object, tuple[int, ...]], Sequence[Decimal]],
    embargo: timedelta | None = None,
    step_size: int | None = None,
    expanding: bool = False,
) -> list[WalkForwardPrediction]:
    if len(items) != len(labels):
        raise WalkForwardError("ITEM_LABEL_LENGTH_MISMATCH", "items and labels lengths differ")
    windows = purged_walk_forward_splits(
        labels,
        train_size=train_size,
        validation_size=validation_size,
        horizon=horizon,
        embargo=embargo,
        step_size=step_size,
        expanding=expanding,
    )
    output: list[WalkForwardPrediction] = []
    for window in windows:
        model = fit(window.train_indices)
        predictions = tuple(predict(model, window.validation_indices))
        if len(predictions) != len(window.validation_indices):
            raise WalkForwardError(
                "PREDICTION_LENGTH_MISMATCH", "Prediction count differs from validation size"
            )
        output.append(
            WalkForwardPrediction(
                train_indices=window.train_indices,
                validation_indices=window.validation_indices,
                predictions=predictions,
            )
        )
    return output


def filter_dev_intervals(
    labels: Sequence[LabelInterval],
    *,
    lockbox_start: date,
    available_timestamps: Sequence[datetime],
    horizon: timedelta,
) -> tuple[int, ...]:
    if len(labels) != len(available_timestamps):
        raise WalkForwardError(
            "ITEM_LABEL_LENGTH_MISMATCH", "Availability and label lengths differ"
        )
    if horizon < timedelta(0):
        raise WalkForwardError("HORIZON_NEGATIVE", "Horizon must be non-negative")
    lockbox_start_utc = datetime.combine(lockbox_start, datetime.min.time(), tzinfo=UTC)
    return tuple(
        idx
        for idx, label in enumerate(labels)
        if available_timestamps[idx] < lockbox_start_utc
        and label.label_end + horizon <= lockbox_start_utc
    )
