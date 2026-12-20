from __future__ import annotations
from decimal import Decimal
import math


def validate_binary_inputs(probs, outcomes):
    if len(probs) != len(outcomes) or not probs:
        raise ValueError("need non-empty aligned inputs.")
    if any(not math.isfinite(float(p)) or not 0 <= float(p) <= 1 for p in probs):
        raise ValueError("probabilities must be finite and in [0, 1].")
    if any(o not in (0, 1) for o in outcomes):
        raise ValueError("outcomes must be binary.")


def validate_bins(bins):
    if isinstance(bins, bool) or not isinstance(bins, int) or bins < 1:
        raise ValueError("bins must be a positive integer.")


def brier_score(probs: tuple[Decimal, ...], outcomes: tuple[int, ...]) -> Decimal:
    validate_binary_inputs(probs, outcomes)
    s = sum((float(p) - o) ** 2 for p, o in zip(probs, outcomes)) / len(probs)
    return Decimal(str(s))


def expected_calibration_error(probs: tuple[Decimal, ...], outcomes: tuple[int, ...], bins: int = 10) -> Decimal:
    validate_binary_inputs(probs, outcomes)
    validate_bins(bins)
    buckets: list[list[tuple[float, int]]] = [[] for _ in range(bins)]
    for p, o in zip(probs, outcomes):
        buckets[min(int(float(p) * bins), bins - 1)].append((float(p), o))
    ece, n = 0.0, len(probs)
    for b in buckets:
        if b:
            acc = sum(o for _, o in b) / len(b)
            conf = sum(p for p, _ in b) / len(b)
            ece += abs(acc - conf) * len(b) / n
    return Decimal(str(ece))
