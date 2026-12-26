"""Research-only statistical jump model with a causal online state decoder.

The training objective is squared distance to a state centroid plus a fixed
penalty per state change. Full-path decoding is used ONLY inside fit.
Online decoding emits the optimal terminal state of each observed prefix,
not retrospectively revised historical labels or calibrated probabilities.
"""
from __future__ import annotations

import numpy as np


class StatisticalJumpModel:
    def __init__(self, n_states: int = 3, penalty: float = 4.0,
                 seed: int = 7, max_iter: int = 30, restarts: int = 3):
        if (type(n_states) is not int or n_states < 2
                or not np.isfinite(penalty) or penalty < 0
                or type(max_iter) is not int or max_iter < 1
                or type(restarts) is not int or restarts < 1):
            raise ValueError("Invalid jump model configuration")
        self.n_states, self.penalty = n_states, float(penalty)
        self.seed, self.max_iter, self.restarts = seed, max_iter, restarts
        self.centroids_ = None

    @staticmethod
    def _matrix(x):
        x = np.asarray(x, dtype=float)
        if x.ndim == 1:
            x = x[:, None]
        if x.ndim != 2 or not x.size or not np.isfinite(x).all():
            raise ValueError("Expected nonempty finite observations")
        return x

    def _decode(self, z, centers, *, traceback=False):
        distances = ((z[:, None, :] - centers[None, :, :]) ** 2).sum(axis=2)
        k = self.n_states
        transitions = self.penalty * (1 - np.eye(k))
        costs = distances[0].copy()
        labels = np.empty(len(z), dtype=int)
        labels[0] = costs.argmin()
        predecessors = np.empty((len(z), k), dtype=int) if traceback else None
        offset = 0.0
        for t in range(1, len(z)):
            choices = costs[:, None] + transitions
            if traceback:
                predecessors[t] = choices.argmin(axis=0)
            costs = distances[t] + choices.min(axis=0)
            shift = costs.min()
            costs -= shift
            offset += shift
            labels[t] = costs.argmin()
        if not np.isfinite(costs).all() or not np.isfinite(offset):
            raise ValueError("Jump decoder numerical overflow")
        if traceback:
            for t in range(len(z) - 1, 0, -1):
                labels[t - 1] = predecessors[t, labels[t]]
        return labels, float(offset + costs.min())

    def fit(self, x):
        x = self._matrix(x)
        self.centroids_ = None
        if len(x) < self.n_states or len(np.unique(x, axis=0)) < self.n_states:
            raise ValueError("Insufficient distinct observations")
        mu, sd = x.mean(axis=0), x.std(axis=0)
        sd = np.where(sd > 0, sd, 1.0)
        z = (x - mu) / sd
        rng = np.random.default_rng(self.seed)
        best = None
        for _ in range(self.restarts):
            centers = z[rng.choice(len(z), self.n_states, replace=False)].copy()
            for _ in range(self.max_iter):
                labels, _ = self._decode(z, centers, traceback=True)
                new = centers.copy()
                for k in range(self.n_states):
                    mask = labels == k
                    if mask.any():
                        new[k] = z[mask].mean(axis=0)
                if np.allclose(centers, new, atol=1e-9, rtol=0):
                    centers = new
                    break
                centers = new
            labels, objective = self._decode(z, centers, traceback=True)
            if len(np.unique(labels)) == self.n_states and (best is None or objective < best[0]):
                best = (objective, centers.copy())
        if best is None:
            raise ValueError("No non-degenerate jump-model fit; reduce penalty or states")
        self.mean_, self.scale_ = mu, sd
        self.objective_, self.centroids_ = best
        return self

    def predict(self, x):
        """Causal prefix-terminal state IDs; no probabilistic claims."""
        if self.centroids_ is None:
            raise RuntimeError("Fit the jump model before predicting")
        x = self._matrix(x)
        if x.shape[1] != len(self.mean_):
            raise ValueError("Feature dimension mismatch")
        return self._decode((x - self.mean_) / self.scale_, self.centroids_)[0]
