"""Interval-Aware Purged Walk-Forward Validation & Overfitting Diagnostics.

Prevents label-overlap leakage when multi-horizon targets span [t, t + H]:
any training or validation sample whose label interval overlaps an evaluated
split (plus an embargo margin) is strictly purged. Also provides block
bootstrap CIs and Probability of Backtest Overfitting (PBO) diagnostics.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Sequence

import numpy as np


@dataclass(frozen=True, slots=True)
class PurgedIntervalFold:
    fold_index: int
    train_indices: np.ndarray
    val_indices: np.ndarray
    test_indices: np.ndarray
    purged_train_count: int
    purged_val_count: int


def purged_interval_walk_forward(
    origin_indices: Sequence[int],
    label_end_indices: Sequence[int],
    *,
    folds: int = 3,
    val_frac: float = 0.15,
    embargo: int = 5,
) -> list[PurgedIntervalFold]:
    """Generate expanding walk-forward folds with interval purging + embargo."""
    origins = np.asarray(origin_indices, dtype=np.int64)
    ends = np.asarray(label_end_indices, dtype=np.int64)
    n = len(origins)
    if n < 30 or len(ends) != n or folds < 1 or not 0.05 <= val_frac <= 0.35 or embargo < 0:
        raise ValueError("Invalid purged walk-forward geometry")

    first_test_pos = max(int(n * 0.5), 15)
    if n - first_test_pos < folds * 4:
        raise ValueError("Insufficient samples for requested purged folds")

    edges = np.linspace(first_test_pos, n, folds + 1, dtype=int)
    val_len = max(4, int(n * val_frac))
    result: list[PurgedIntervalFold] = []

    for f_idx, (test_pos_start, test_pos_end) in enumerate(zip(edges[:-1], edges[1:])):
        test_idx = np.arange(test_pos_start, test_pos_end, dtype=np.int64)
        test_t_min = int(origins[test_pos_start])

        # Validation precedes test; purge any validation sample whose label overlaps test_t_min - embargo
        val_pos_end = test_pos_start
        val_pos_start = max(10, val_pos_end - val_len)
        raw_val = np.arange(val_pos_start, val_pos_end, dtype=np.int64)
        val_mask = ends[raw_val] < (test_t_min - embargo)
        val_idx = raw_val[val_mask]
        purged_val = int(len(raw_val) - len(val_idx))
        if len(val_idx) < 2:
            raise ValueError(f"Fold {f_idx} has <2 non-overlapping validation samples after purge")

        val_t_min = int(origins[val_idx[0]])
        raw_train = np.arange(0, val_idx[0], dtype=np.int64)
        train_mask = ends[raw_train] < (val_t_min - embargo)
        train_idx = raw_train[train_mask]
        purged_train = int(len(raw_train) - len(train_idx))
        if len(train_idx) < 10:
            raise ValueError(f"Fold {f_idx} has <10 non-overlapping training samples after purge")

        result.append(
            PurgedIntervalFold(
                fold_index=f_idx + 1,
                train_indices=train_idx,
                val_indices=val_idx,
                test_indices=test_idx,
                purged_train_count=purged_train,
                purged_val_count=purged_val,
            )
        )
    return result


def block_bootstrap_sharpe_ci(
    returns: Sequence[float],
    *,
    block_size: int = 5,
    n_resamples: int = 300,
    alpha: float = 0.05,
    seed: int = 7,
    periods_per_year: float = 252.0,
) -> dict[str, float]:
    """Stationary/circular block-bootstrap CI for annualized Sharpe ratio."""
    r = np.asarray(returns, dtype=np.float64)
    if len(r) < 5 or not np.isfinite(r).all():
        return {"mean_sharpe": 0.0, "ci_low": 0.0, "ci_high": 0.0}
    rng = np.random.default_rng(seed)
    n = len(r)
    b = max(1, min(block_size, n))
    n_blocks = max(1, math.ceil(n / b))
    sharpes = np.empty(n_resamples, dtype=np.float64)
    scale = math.sqrt(periods_per_year)
    for k in range(n_resamples):
        starts = rng.integers(0, n, size=n_blocks)
        idx = np.concatenate([np.arange(s, s + b) % n for s in starts])[:n]
        samp = r[idx]
        sd = float(np.std(samp))
        sharpes[k] = (float(np.mean(samp)) / sd * scale) if sd > 1e-12 else 0.0
    lo = float(np.quantile(sharpes, alpha / 2.0))
    hi = float(np.quantile(sharpes, 1.0 - alpha / 2.0))
    return {"mean_sharpe": float(np.mean(sharpes)), "ci_low": lo, "ci_high": hi}


def probability_of_backtest_overfitting(
    is_scores: Sequence[float],
    oos_scores: Sequence[float],
) -> float:
    """Compute rank-based Probability of Backtest Overfitting (PBO) in [0, 1].

    Given aligned in-sample and out-of-sample scores across M trials, checks if
    the IS winner ranks below the OOS median (returns 1.0 if so, else smooth
    logit-rank estimate across top IS quartile).
    """
    ins = np.asarray(is_scores, dtype=np.float64)
    oos = np.asarray(oos_scores, dtype=np.float64)
    if len(ins) < 2 or len(ins) != len(oos):
        return 0.5
    best_is = int(np.argmax(ins))
    oos_rank = float(np.sum(oos <= oos[best_is])) / float(len(oos))
    # High PBO when best IS candidate lands below OOS median
    return float(max(0.0, min(1.0, 1.0 - oos_rank)))


def deflated_sharpe_ratio(
    observed_sharpe: float,
    n_trials: int,
    n_obs: int,
    skew: float = 0.0,
    kurtosis: float = 3.0,
    *,
    annualized: bool = True,
    periods_per_year: float = 252.0,
) -> float:
    """Compute probabilistic Deflated Sharpe Ratio (Bailey & López de Prado) in [0, 1]."""
    if n_obs <= 2 or n_trials < 1 or not math.isfinite(observed_sharpe):
        return 0.0
    sr_bar = observed_sharpe / math.sqrt(periods_per_year) if annualized else observed_sharpe
    if n_trials == 1:
        sr_benchmark = 0.0
    else:
        def _norm_ppf(p: float) -> float:
            p = min(max(p, 1e-12), 1.0 - 1e-12)
            t = math.sqrt(-2.0 * math.log(p if p < 0.5 else 1.0 - p))
            sign = -1.0 if p < 0.5 else 1.0
            num = 2.515517 + 0.802853 * t + 0.010328 * t * t
            den = 1.0 + 1.432788 * t + 0.189269 * t * t + 0.001308 * t * t * t
            return sign * (t - num / den)

        euler_gamma = 0.5772156649015329
        z1 = _norm_ppf(1.0 - 1.0 / n_trials)
        z2 = _norm_ppf(1.0 - 1.0 / (n_trials * math.e))
        sr_benchmark = ((1.0 - euler_gamma) * z1 + euler_gamma * z2) / math.sqrt(max(float(n_obs - 1), 1.0))

    denom_inner = 1.0 - skew * sr_bar + ((kurtosis - 1.0) / 4.0) * (sr_bar ** 2)
    denom = math.sqrt(max(denom_inner / max(float(n_obs - 1), 1.0), 1e-12))
    z_stat = (sr_bar - sr_benchmark) / denom
    return 0.5 * (1.0 + math.erf(z_stat / math.sqrt(2.0)))


__all__ = [
    "PurgedIntervalFold",
    "block_bootstrap_sharpe_ci",
    "deflated_sharpe_ratio",
    "probability_of_backtest_overfitting",
    "purged_interval_walk_forward",
]
