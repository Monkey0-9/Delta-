"""Research-only prequential expert weighting; not an execution or promotion gate."""
from __future__ import annotations

import numpy as np


class OnlineForecastEnsemble:
    """Exponentially reweight fixed experts after each observed target.

    Index i identifies the target observation. The ensemble forecasts it before
    receiving its label and cannot advance until the pending label is resolved.
    This ordinal contract is for single-step chronological replay, not a
    substitute for real event/availability timestamps or a live label store.
    """

    def __init__(self, names, *, loss_scale: float, learning_rate: float = 0.2):
        self.names = tuple(names)
        if (not self.names or len(set(self.names)) != len(self.names)
                or not np.isfinite(loss_scale) or loss_scale <= 0
                or not np.isfinite(learning_rate) or not 0 < learning_rate <= 1):
            raise ValueError("Invalid ensemble configuration")
        self._log_weights = np.zeros(len(self.names))
        self.loss_scale = loss_scale
        self.learning_rate = learning_rate
        self._pending = None
        self._last = -1

    @property
    def weights(self):
        w = np.exp(self._log_weights - self._log_weights.max())
        return dict(zip(self.names, (w / w.sum()).tolist()))

    def forecast(self, target_index: int, forecasts):
        if (type(target_index) is not int or target_index <= self._last
                or self._pending is not None):
            raise ValueError("Targets must advance and pending outcome must mature")
        if set(forecasts) != set(self.names):
            raise ValueError("Expert roster must stay fixed")
        values = np.array([forecasts[name] for name in self.names], dtype=float)
        if values.ndim != 1 or not np.isfinite(values).all():
            raise ValueError("Invalid expert predictions")
        self._pending = (target_index, values)
        return float(np.dot(values, list(self.weights.values())))

    def observe(self, target_index: int, actual: float, *, available_index: int):
        if (self._pending is None or self._pending[0] != target_index
                or type(available_index) is not int or available_index != target_index
                or not np.isfinite(actual)):
            raise ValueError("Only the matching matured outcome may update weights")
        _, values = self._pending
        # Saturating normalized loss prevents an outlier from permanently
        # disabling all experts. Rate and cap are fixed before evaluation.
        with np.errstate(over="ignore"):
            loss = np.minimum((values - actual) ** 2 / self.loss_scale, 25.0)
        self._log_weights -= self.learning_rate * loss
        self._log_weights -= self._log_weights.max()
        self._last, self._pending = target_index, None
        return self.weights
