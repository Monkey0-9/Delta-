from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Sequence


@dataclass(frozen=True, slots=True)
class TemporalSplit:
    train: tuple[int, ...]
    validation: tuple[int, ...]
    test: tuple[int, ...]


def chronological_split(
    timestamps: Sequence[datetime],
    *,
    train_fraction: float = 0.70,
    validation_fraction: float = 0.15,
    purge: int = 0,
    embargo: int = 0,
) -> TemporalSplit:
    if len(timestamps) == 0:
        raise ValueError("timestamps cannot be empty")
    for name, value in (("purge", purge), ("embargo", embargo)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a nonnegative integer")
    if any(not isinstance(t, datetime) or t.tzinfo is None or t.utcoffset() is None for t in timestamps):
        raise ValueError("timestamps must be timezone-aware datetimes")

    if not 0.0 < train_fraction < 1.0:
        raise ValueError("invalid train_fraction")

    if not 0.0 < validation_fraction < 1.0:
        raise ValueError("invalid validation_fraction")

    if train_fraction + validation_fraction >= 1.0:
        raise ValueError("train + validation must be < 1")

    ordered = sorted(
        enumerate(timestamps),
        key=lambda x: x[1],
    )

    n = len(ordered)

    train_end = int(n * train_fraction)
    validation_end = int(
        n * (train_fraction + validation_fraction)
    )
    # The same instant can occur across many venues/assets. Keep all rows at
    # a boundary timestamp in the later partition, preventing contemporaneous
    # information from entering both model fitting and held-out evaluation.
    while train_end > 0 and ordered[train_end - 1][1] == ordered[train_end][1]:
        train_end -= 1
    while validation_end > 0 and ordered[validation_end - 1][1] == ordered[validation_end][1]:
        validation_end -= 1

    train = tuple(
        index for index, _ in ordered[:train_end]
    )

    validation = tuple(
        index
        for index, _ in ordered[train_end + embargo:validation_end]
    )

    test = tuple(
        index
        for index, _ in ordered[validation_end + embargo:]
    )

    if purge:
        train = train[: max(0, len(train) - purge)]
        validation = validation[: max(0, len(validation) - purge)]
    if not train or not validation or not test:
        raise ValueError("Not enough distinct timestamps after split, purge, and embargo")

    if set(train) & set(validation) or set(train) & set(test) or set(validation) & set(test):
        raise ValueError("purge/embargo insufficient: splits overlap.")

    return TemporalSplit(
        train=train,
        validation=validation,
        test=test,
    )
