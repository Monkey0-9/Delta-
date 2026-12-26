"""Causal HMM regime forecaster; alternatives require separate validation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional
import numpy as np

from .hmm_enhanced import EnhancedHMM, EnhancedHMMParameters


@dataclass(frozen=True, slots=True)
class RegimeForecasterParameters:
    """Parameters for RegimeForecaster."""
    n_states: int = 3
    n_lags: int = 1
    smoothing: float = 1.0
    random_state: Optional[int] = None


class RegimeForecaster:
    """HMM regime forecaster using filtered (not smoothed) states."""

    def __init__(self, params: Optional[RegimeForecasterParameters] = None) -> None:
        self._params = params or RegimeForecasterParameters()
        self._hmm = EnhancedHMM(EnhancedHMMParameters(
            n_states=self._params.n_states,
            smoothing=self._params.smoothing,
            random_state=self._params.random_state,
        ))
        self._fitted = False

    def fit(self, X: np.ndarray) -> "RegimeForecaster":
        """Fit model on the supplied training history only."""
        X = np.asarray(X, dtype=float)
        self._fitted = False
        self._hmm = EnhancedHMM(EnhancedHMMParameters(
            n_states=self._params.n_states,
            n_features=X.shape[1] if X.ndim == 2 else 1,
            smoothing=self._params.smoothing,
            random_state=self._params.random_state,
        )).fit(X)
        self._fitted = True
        return self

    def probability(self, X: np.ndarray) -> np.ndarray:
        """Causal filtered regime probabilities, shape (T, K)."""
        if not self._fitted:
            raise RuntimeError("RegimeForecaster must be fitted first.")
        return self._hmm.predict_proba(np.asarray(X, dtype=float))

    def forecast(self, X: np.ndarray, n_steps: int = 1) -> np.ndarray:
        """Forecast regime distribution n steps ahead from trailing data."""
        proba = self.probability(X)
        current = proba[-1]
        return self._hmm.forecast_transition(current, n_steps=n_steps)


__all__ = ["RegimeForecasterParameters", "RegimeForecaster"]
