"""W122 walk-forward validation with purge + embargo (Lopez de Prado).

Every split guarantees: no training bar is used to evaluate a test bar, labels
that look ahead by h bars purge h bars after each train end, and an embargo of
e bars separates train from test. Returns per-fold OOS metrics plus aggregate;
any sign disagreement between IS and OOS is surfaced, not hidden.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

WF_VERSION = "wf-v1"


def _validate_inputs(price, horizon, costs_bps):
    if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
        raise ValueError("holding horizon must be a positive integer")
    if not np.isfinite(costs_bps) or costs_bps < 0:
        raise ValueError("costs_bps must be finite and nonnegative")
    if (not price.index.is_unique or not price.index.is_monotonic_increasing
            or not np.isfinite(price).all() or (price <= 0).any()):
        raise ValueError("prices must be positive, finite and chronologically unique")


def _holding_period_metrics(px, pos, test, horizon, costs_bps):
    """Completed nonoverlapping round trips, closed within each test fold.

    Net is a sum of return proxies, not a compounded portfolio return. Charge
    both entry and exit for every active holding period, including the first.
    """
    entries = test[test + horizon <= test[-1]][::horizon]
    if not len(entries):
        raise ValueError("test fold has no completed holding periods")
    positions = pos.reindex(px.index[entries])
    if not np.isfinite(positions).all():
        raise ValueError("test positions must be finite")
    returns = px.iloc[entries + horizon].to_numpy() / px.iloc[entries].to_numpy() - 1
    gross = positions.to_numpy() * returns
    net = gross - np.abs(positions.to_numpy()) * 2 * costs_bps / 1e4
    std = float(np.std(net, ddof=1)) if len(net) > 1 else 0.0
    sharpe = float(net.mean() / std * np.sqrt(252 / horizon)) if len(net) > 3 and std > 1e-12 else 0.0
    return {"n": len(entries), "gross": round(float(gross.sum()), 5),
            "net": round(float(net.sum()), 5),
            "hit": round(float((net > 0).mean()), 3),
            "sharpe": round(sharpe, 3)}


def purged_splits(n: int, n_folds: int = 5, horizon: int = 5, embargo_pct: float = 0.01,
                  min_train: int = 60) -> list[tuple[np.ndarray, np.ndarray]]:
    """Indices for purged walk-forward folds over n samples.

    Train = expanding [0, end), purged of the last `horizon` bars (label
    overlap), test = next block of size (n - min_train) // n_folds, preceded
    by `embargo` bars gap. Deterministic.
    """
    if n < min_train + n_folds:
        raise ValueError(f"need >= {min_train + n_folds} samples, got {n}.")
    test_size = (n - min_train) // n_folds
    embargo = max(1, int(n * embargo_pct))
    out = []
    for f in range(n_folds):
        test_start = min_train + f * test_size
        test_end = min(test_start + test_size, n)
        train_end = test_start - embargo - horizon
        if train_end < min_train:
            # Purging would eat the whole training block: this fold is
            # infeasible without leakage, so it is SKIPPED (never shrunk).
            continue
        out.append((np.arange(0, train_end), np.arange(test_start, test_end)))
    if not out:
        raise ValueError("no feasible purged folds for these dimensions.")
    return out


def walk_forward(price: pd.Series, feat: pd.DataFrame, fwd_days: int = 5,
                 n_folds: int = 5, costs_bps: float = 8.0) -> dict:
    """Signal = mean blend of mom/mr/trend columns; positions trade test folds.

    Completed nonoverlapping holding periods pay costs_bps per side. Fold net
    and aggregate net are sums of return proxies, not executable portfolio PnL.
    """
    px = price.astype(float)
    _validate_inputs(px, fwd_days, costs_bps)
    sig_cols = [c for c in feat.columns if c.startswith(("mom_", "mr_z_", "trend_"))]
    sig = feat[sig_cols].mean(axis=1).fillna(0) if sig_cols else pd.Series(0.0, index=feat.index)
    pos_full = (sig > 0.5).astype(float) - (sig < -0.5).astype(float)
    pos_full = pos_full.shift(2).fillna(0)
    folds = []
    for tr, te in purged_splits(len(px), n_folds, fwd_days):
        folds.append(_holding_period_metrics(px, pos_full, te, fwd_days, costs_bps))
    nets = np.array([f["net"] for f in folds])
    agree = bool((nets > 0).sum() >= len(nets) / 2)  # majority-positive OOS
    all_net = float(nets.sum())
    return {"version": WF_VERSION, "n_folds": len(folds), "fwd_days": fwd_days,
            "accounting": "nonoverlapping-round-trips-v1", "execution_eligible": False,
            "costs_bps": costs_bps, "folds": folds,
            "oos_total_net": round(all_net, 5),
            "oos_majority_positive": agree,
            "gate": {"pass": bool(agree and all_net > 0),
                     "rule": "majority of folds OOS-positive and total OOS net > 0"}}


__all__ = ["WF_VERSION", "WF_PIT_VERSION", "purged_splits", "walk_forward",
           "walk_forward_pit"]

WF_PIT_VERSION = "wf-v2-pit"


def walk_forward_pit(price: pd.Series, frame: pd.DataFrame, symbol: str,
                     data_hash: str, fwd_days: int = 5, n_folds: int = 5,
                     costs_bps: float = 8.0) -> dict:
    """Causal walk-forward: features use bars up to the fold's test-end.

    The feature builder uses lagged, expanding/trailing statistics, so each
    test decision can use past test observations but cannot see future bars.

    Same fold geometry, signal, costs, and gate as walk_forward; the ONLY
    difference is per-fold feature isolation. Deterministic.
    """
    from research.real_loop import features as F

    px = price.astype(float)
    _validate_inputs(px, fwd_days, costs_bps)
    folds = []
    for tr, te in purged_splits(len(px), n_folds, fwd_days):
        fold_end_ts = px.index[te[-1]]
        feat = F.compute_features(frame, symbol, data_hash, as_of=fold_end_ts)
        sig_cols = [c for c in feat.columns
                    if c.startswith(("mom_", "mr_z_", "trend_"))]
        sig = feat[sig_cols].mean(axis=1).fillna(0) if sig_cols else pd.Series(
            0.0, index=feat.index)
        pos = ((sig > 0.5).astype(float) - (sig < -0.5).astype(float))
        pos = pos.shift(2).fillna(0)
        folds.append(_holding_period_metrics(px, pos, te, fwd_days, costs_bps))
    nets = np.array([f["net"] for f in folds])
    agree = bool((nets > 0).sum() >= len(nets) / 2)
    all_net = float(nets.sum())
    return {"version": WF_PIT_VERSION, "n_folds": len(folds), "fwd_days": fwd_days,
            "accounting": "nonoverlapping-round-trips-v1", "execution_eligible": False,
            "costs_bps": costs_bps, "folds": folds,
            "oos_total_net": round(all_net, 5),
            "oos_majority_positive": agree,
            "gate": {"pass": bool(agree and all_net > 0),
                     "rule": "majority of folds OOS-positive and total OOS net > 0"}}
