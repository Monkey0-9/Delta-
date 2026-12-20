"""Forecasting model zoo: linear, trees, AR, ensemble, multi-horizon, probabilistic.

Deterministic (fixed seeds). sklearn float boundary documented: inputs are
float64 arrays; parity tolerance rel 1e-9. Research-only; promotion requires
the standard validation gates.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np


def _check_xy(X: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    X = np.asarray(X, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    if X.ndim != 2 or y.ndim != 1 or len(X) != len(y) or len(X) < 3:
        raise ValueError("need 2D X and 1D y with >= 3 aligned rows.")
    if not (np.isfinite(X).all() and np.isfinite(y).all()):
        raise ValueError("non-finite values rejected.")
    return X, y


@dataclass(frozen=True, slots=True)
class ModelScore:
    name: str
    mse: float
    mae: float


class OLSModel:
    name = "ols"

    def __init__(self) -> None:
        from sklearn.linear_model import LinearRegression

        self._m = LinearRegression()

    def fit(self, X: np.ndarray, y: np.ndarray) -> OLSModel:
        X, y = _check_xy(X, y)
        self._m.fit(X, y)
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        return np.asarray(self._m.predict(np.asarray(X, dtype=np.float64)))


class RidgeModel:
    name = "ridge"

    def __init__(self, alpha: float = 1.0) -> None:
        from sklearn.linear_model import Ridge

        if alpha <= 0:
            raise ValueError("alpha must be positive.")
        self._m = Ridge(alpha=alpha)

    def fit(self, X: np.ndarray, y: np.ndarray) -> RidgeModel:
        X, y = _check_xy(X, y)
        self._m.fit(X, y)
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        return np.asarray(self._m.predict(np.asarray(X, dtype=np.float64)))


class LassoModel:
    name = "lasso"

    def __init__(self, alpha: float = 0.01, max_iter: int = 5000) -> None:
        from sklearn.linear_model import Lasso

        if alpha <= 0:
            raise ValueError("alpha must be positive.")
        self._m = Lasso(alpha=alpha, max_iter=max_iter)

    def fit(self, X: np.ndarray, y: np.ndarray) -> LassoModel:
        X, y = _check_xy(X, y)
        self._m.fit(X, y)
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        return np.asarray(self._m.predict(np.asarray(X, dtype=np.float64)))


class RandomForestModel:
    name = "random_forest"

    def __init__(self, n_estimators: int = 100) -> None:
        from sklearn.ensemble import RandomForestRegressor

        self._m = RandomForestRegressor(n_estimators=n_estimators, random_state=0, n_jobs=1)

    def fit(self, X: np.ndarray, y: np.ndarray) -> RandomForestModel:
        X, y = _check_xy(X, y)
        self._m.fit(X, y)
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        return np.asarray(self._m.predict(np.asarray(X, dtype=np.float64)))


class GradientBoostingModel:
    name = "gradient_boosting"

    def __init__(self, n_estimators: int = 100) -> None:
        from sklearn.ensemble import GradientBoostingRegressor

        self._m = GradientBoostingRegressor(n_estimators=n_estimators, random_state=0)

    def fit(self, X: np.ndarray, y: np.ndarray) -> GradientBoostingModel:
        X, y = _check_xy(X, y)
        self._m.fit(X, y)
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        return np.asarray(self._m.predict(np.asarray(X, dtype=np.float64)))


class ARModel:
    """Autoregressive AR(p) on a univariate series via Ridge on lag features."""

    name = "ar"

    def __init__(self, lags: int = 5, alpha: float = 1.0) -> None:
        if lags < 1:
            raise ValueError("lags must be >= 1.")
        self._lags = lags
        self._inner = RidgeModel(alpha=alpha)

    @staticmethod
    def lag_matrix(series: np.ndarray, lags: int) -> tuple[np.ndarray, np.ndarray]:
        s = np.asarray(series, dtype=np.float64)
        if s.ndim != 1 or len(s) <= lags:
            raise ValueError("need 1D series longer than lags.")
        X = np.column_stack([s[lags - k - 1 : len(s) - k - 1] for k in range(lags)])
        return X, s[lags:]

    def fit(self, series: np.ndarray) -> ARModel:
        X, y = self.lag_matrix(series, self._lags)
        self._inner.fit(X, y)
        return self

    def predict_next(self, recent: np.ndarray) -> float:
        r = np.asarray(recent, dtype=np.float64)
        if len(r) < self._lags:
            raise ValueError("recent shorter than lags.")
        return float(self._inner.predict(r[-self._lags :][::-1].reshape(1, -1))[0])


class QuantileModel:
    """Probabilistic forecast: conditional quantiles via gradient boosting."""

    name = "quantile"

    def __init__(self, quantiles: tuple[float, ...] = (0.1, 0.5, 0.9)) -> None:
        from sklearn.ensemble import GradientBoostingRegressor

        if not quantiles or any(not 0.0 < q < 1.0 for q in quantiles):
            raise ValueError("quantiles must be in (0,1).")
        self._qs = quantiles
        self._models = {
            q: GradientBoostingRegressor(loss="quantile", alpha=q, n_estimators=100, random_state=0)
            for q in quantiles
        }

    def fit(self, X: np.ndarray, y: np.ndarray) -> QuantileModel:
        X, y = _check_xy(X, y)
        for m in self._models.values():
            m.fit(X, y)
        return self

    def predict(self, X: np.ndarray) -> dict[float, np.ndarray]:
        Xa = np.asarray(X, dtype=np.float64)
        return {q: np.asarray(m.predict(Xa)) for q, m in self._models.items()}


class EnsembleModel:
    """Simple average ensemble over fitted members."""

    name = "ensemble"

    def __init__(self, members: list) -> None:
        if not members:
            raise ValueError("members cannot be empty.")
        self._members = members

    def fit(self, X: np.ndarray, y: np.ndarray) -> EnsembleModel:
        for m in self._members:
            m.fit(X, y)
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        preds = np.column_stack([m.predict(X) for m in self._members])
        return preds.mean(axis=1)


def walk_forward_mse(model_fn, X: np.ndarray, y: np.ndarray, *, train: int, test: int, step: int) -> float:
    """Chronological MSE: fit past, score future. Never shuffles."""
    from validation.walk_forward.splitter import walk_forward_splits

    Xa, ya = _check_xy(X, y)
    splits = walk_forward_splits(len(ya), train=train, test=test, step=step)
    errors: list[float] = []
    for s in splits:
        m = model_fn().fit(Xa[s.train_start : s.train_end], ya[s.train_start : s.train_end])
        pred = np.asarray(m.predict(Xa[s.test_start : s.test_end]), dtype=np.float64)
        actual = ya[s.test_start : s.test_end]
        if pred.shape != actual.shape or not np.isfinite(pred).all():
            raise ValueError("Model predictions must be finite and aligned with test targets")
        errors.extend((float(p) - float(a)) ** 2 for p, a in zip(pred, actual))
    if not errors:
        raise ValueError("no walk-forward errors produced.")
    return sum(errors) / len(errors)


def compare_models(models: list[tuple[str, object]], X: np.ndarray, y: np.ndarray) -> list[ModelScore]:
    """In-sample fit + full-sample MSE/MAE comparison (research screening only)."""
    Xa = np.asarray(X, dtype=np.float64)
    ya = np.asarray(y, dtype=np.float64)
    out: list[ModelScore] = []
    for name, factory in models:
        m = factory().fit(Xa, ya) if callable(factory) else factory
        pred = np.asarray(m.predict(Xa))
        mse = float(np.mean((pred - ya) ** 2))
        mae = float(np.mean(np.abs(pred - ya)))
        out.append(ModelScore(name, mse, mae))
    return sorted(out, key=lambda s: s.mse)


def require_baseline_win(scores_oos: dict[str, float], baseline: str = "ridge",
                         candidate: str = "") -> None:
    """Stage-2 G-rule: advanced model must beat baseline OOS (lower MSE wins).

    Raises ValueError naming the violation — promotion code must call this.
    """
    if any(not np.isfinite(score) or score < 0 for score in scores_oos.values()):
        raise ValueError("OOS MSE scores must be finite and nonnegative")
    if baseline not in scores_oos:
        raise ValueError(f"baseline {baseline!r} missing from OOS scores")
    if candidate and candidate not in scores_oos:
        raise ValueError(f"candidate {candidate!r} missing from OOS scores")
    target = candidate or min(scores_oos, key=scores_oos.get)
    if not scores_oos[target] < scores_oos[baseline]:
        raise ValueError(
            f"baseline rule violated: {target} OOS {scores_oos[target]:.6f} "
            f"not better than {baseline} OOS {scores_oos[baseline]:.6f}")


def feature_oos_gain(base_mse: float, with_feature_mse: float, min_gain: float = 0.0) -> bool:
    """Stage-2 E-rule: a feature earns its place only with OOS improvement."""
    if any(not np.isfinite(value) or value < 0 for value in (base_mse, with_feature_mse, min_gain)):
        raise ValueError("MSE and minimum gain must be finite and nonnegative")
    return (base_mse - with_feature_mse) > min_gain


class MultiHorizonForecaster:
    """One model per horizon: {horizon: fitted model} -> {horizon: prediction}."""

    def __init__(self, model_fn, horizons: tuple[str, ...] = ("1D", "1W", "1M")) -> None:
        if not horizons:
            raise ValueError("horizons cannot be empty.")
        self._fn = model_fn
        self._horizons = horizons
        self._models: dict[str, object] = {}

    def fit(self, X: dict[str, np.ndarray], y: dict[str, np.ndarray]) -> MultiHorizonForecaster:
        for h in self._horizons:
            if h not in X or h not in y:
                raise ValueError(f"missing horizon data: {h}")
            self._models[h] = self._fn().fit(X[h], y[h])
        return self

    def predict(self, X: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
        return {h: np.asarray(self._models[h].predict(np.asarray(X[h], dtype=np.float64))) for h in self._horizons}


class HuberModel:
    """Robust Huber linear regressor for fat-tailed financial distributions."""

    name = "huber"

    def __init__(self, epsilon: float = 1.35, alpha: float = 0.01, max_iter: int = 500) -> None:
        from sklearn.linear_model import HuberRegressor

        if epsilon <= 1.0 or alpha < 0:
            raise ValueError("epsilon > 1.0 and alpha >= 0 required.")
        self._m = HuberRegressor(epsilon=epsilon, alpha=alpha, max_iter=max_iter)

    def fit(self, X: np.ndarray, y: np.ndarray) -> HuberModel:
        X, y = _check_xy(X, y)
        self._m.fit(X, y)
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        return np.asarray(self._m.predict(np.asarray(X, dtype=np.float64)))


class ResidualLagModel:
    """Shift-invariant wrapper: fits inner regressor on (X - X[:, -1]) -> (y - X[:, -1]).

    Prevents tree and linear models from saturating or extrapolating poorly when
    asset prices trend above/below the historical training range.
    """

    def __init__(self, inner_factory) -> None:
        self._inner = inner_factory() if callable(inner_factory) else inner_factory
        self.name = getattr(self._inner, "name", "residual_lag")

    @staticmethod
    def _transform(X: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        Xa = np.asarray(X, dtype=np.float64)
        if Xa.ndim != 2 or Xa.shape[1] < 2:
            raise ValueError("ResidualLagModel requires 2D X with at least 2 lag columns.")
        anchor = Xa[:, -1]
        diffs = np.column_stack([Xa[:, :-1] - anchor[:, None], Xa[:, 1:] - Xa[:, :-1]])
        return diffs, anchor

    def fit(self, X: np.ndarray, y: np.ndarray) -> ResidualLagModel:
        Xa, ya = _check_xy(X, y)
        feats, anchor = self._transform(Xa)
        self._inner.fit(feats, ya - anchor)
        return self

    def predict(self, X: np.ndarray):
        feats, anchor = self._transform(X)
        pred = self._inner.predict(feats)
        if isinstance(pred, dict):
            return {q: anchor + np.asarray(vals, dtype=np.float64) for q, vals in pred.items()}
        return anchor + np.asarray(pred, dtype=np.float64)


def validation_simplex_weights(
    val_predictions: dict[str, np.ndarray],
    val_truth: np.ndarray,
    *,
    temperature: float = 1.0,
) -> dict[str, float]:
    """Compute non-negative simplex weights over models using validation MSE only."""
    truth = np.asarray(val_truth, dtype=np.float64)
    if truth.ndim != 1 or len(truth) == 0 or not np.isfinite(truth).all():
        raise ValueError("val_truth must be a non-empty finite 1D array.")
    if not val_predictions:
        raise ValueError("val_predictions cannot be empty.")
    mses: dict[str, float] = {}
    for name, pred in val_predictions.items():
        p = np.asarray(pred, dtype=np.float64)
        if p.shape != truth.shape or not np.isfinite(p).all():
            continue
        mses[name] = max(float(np.mean((p - truth) ** 2)), 1e-12)
    if not mses:
        raise ValueError("No valid finite model predictions for ensemble weighting.")
    min_mse = min(mses.values())
    scale = max(min_mse * max(temperature, 1e-3), 1e-12)
    logits = {name: math.exp(-((mse - min_mse) / scale)) for name, mse in mses.items()}
    total = sum(logits.values()) or 1.0
    return {name: w / total for name, w in logits.items()}


class ConformalIntervalCalibrator:
    """Distribution-free split-conformal prediction intervals from validation residuals."""

    def __init__(self, alpha: float = 0.10) -> None:
        if not 0.0 < alpha < 1.0:
            raise ValueError("alpha must be in (0, 1).")
        self.alpha = alpha
        self.radius_: float | None = None

    def fit(self, val_pred: np.ndarray, val_truth: np.ndarray) -> ConformalIntervalCalibrator:
        p = np.asarray(val_pred, dtype=np.float64)
        y = np.asarray(val_truth, dtype=np.float64)
        if p.shape != y.shape or len(p) == 0 or not (np.isfinite(p).all() and np.isfinite(y).all()):
            raise ValueError("Aligned finite validation arrays required.")
        resid = np.abs(y - p)
        n = len(resid)
        q_level = min(1.0, math.ceil((n + 1) * (1.0 - self.alpha)) / n)
        self.radius_ = float(np.quantile(resid, q_level, method="higher"))
        return self

    def interval(self, point_pred: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        if self.radius_ is None:
            raise ValueError("ConformalIntervalCalibrator not fitted.")
        p = np.asarray(point_pred, dtype=np.float64)
        return p - self.radius_, p + self.radius_
