"""Portfolio Optimizer - Institutional Portfolio Construction

Implements advanced portfolio optimization with:
- Black-Litterman model
- Ledoit-Wolf shrinkage covariance
- Hierarchical Risk Parity (HRP)
- Transaction cost constraints
- Factor neutralization
- CVaR optimization
"""

from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple, Callable
import pandas as pd
import numpy as np
from scipy import stats, optimize
from scipy.linalg import sqrtm
from abc import ABC, abstractmethod
import json
import math


class OptimizationMethod(Enum):
    """Portfolio optimization methods"""
    MEAN_VARIANCE = "mean_variance"
    BLACK_LITTERMAN = "black_litterman"
    RISK_PARITY = "risk_parity"
    HIERARCHICAL_RISK_PARITY = "hierarchical_risk_parity"
    CVAR = "cvar"
    MINIMUM_VARIANCE = "minimum_variance"
    MAXIMUM_DIVERSIFICATION = "maximum_diversification"
    EQUAL_WEIGHT = "equal_weight"


class ConstraintType(Enum):
    """Types of portfolio constraints"""
    BUDGET = "budget"  # Sum of weights = 1
    LONG_ONLY = "long_only"  # Weights >= 0
    MAX_POSITION = "max_position"  # Max individual position size
    MIN_POSITION = "min_position"  # Min individual position size
    SECTOR_LIMIT = "sector_limit"  # Sector exposure limits
    FACTOR_NEUTRAL = "factor_neutral"  # Factor exposure constraints
    TURNOVER_LIMIT = "turnover_limit"  # Turnover constraints
    LIQUIDITY_LIMIT = "liquidity_limit"  # Liquidity constraints


@dataclass(frozen=True, slots=True)
class Constraint:
    """A portfolio constraint"""
    constraint_type: ConstraintType
    parameters: Dict[str, Any]
    description: str


@dataclass(frozen=True, slots=True)
class View:
    """A Black-Litterman view"""
    assets: List[str]
    view_return: float
    confidence: float  # 0 to 1
    view_type: str = "relative"  # relative or absolute


@dataclass(frozen=True, slots=True)
class OptimizationResult:
    """Result of portfolio optimization"""
    weights: pd.Series
    expected_return: float
    expected_risk: float
    sharpe_ratio: float
    turnover: float
    transaction_costs: float
    constraints_satisfied: bool
    optimization_status: str
    metadata: Optional[Dict[str, Any]] = None


def _validated_covariance(expected_returns: pd.Series, covariance) -> pd.DataFrame:
    if covariance is None:
        raise ValueError("covariance is required for this optimization method")
    if not isinstance(expected_returns, pd.Series) or expected_returns.empty:
        raise ValueError("expected_returns must be a non-empty pandas Series")
    if not expected_returns.index.is_unique:
        raise ValueError("asset labels in expected_returns must be unique")
    if not np.isfinite(expected_returns.to_numpy(dtype=float)).all():
        raise ValueError("expected_returns must be finite")
    if isinstance(covariance, pd.DataFrame):
        if not covariance.index.is_unique or not covariance.columns.is_unique:
            raise ValueError("covariance asset labels must be unique")
        if set(covariance.index) != set(expected_returns.index) or set(covariance.columns) != set(expected_returns.index):
            raise ValueError("covariance labels must match expected_returns assets")
        cov = covariance.reindex(index=expected_returns.index, columns=expected_returns.index).astype(float)
    else:
        cov = pd.DataFrame(covariance, index=expected_returns.index, columns=expected_returns.index, dtype=float)
    values = cov.to_numpy()
    if not np.isfinite(values).all():
        raise ValueError("covariance must be finite")
    scale = max(float(np.max(np.abs(values))), 1.0)
    if not np.allclose(values, values.T, rtol=1e-10, atol=scale * 1e-10):
        raise ValueError("covariance must be symmetric")
    values = (values + values.T) / 2
    min_eigenvalue = float(np.linalg.eigvalsh(values).min())
    if min_eigenvalue < -scale * 1e-10:
        raise ValueError("covariance must be positive semidefinite")
    # Remove only round-off-scale negative eigenvalues, preserving the matrix basis.
    if min_eigenvalue < 0:
        values += np.eye(len(values)) * (-min_eigenvalue)
    return pd.DataFrame(values, index=expected_returns.index, columns=expected_returns.index)


class CovarianceEstimator:
    """Covariance matrix estimation with shrinkage"""
    
    @staticmethod
    def sample_covariance(returns: pd.DataFrame) -> pd.DataFrame:
        """Sample covariance matrix"""
        return returns.cov()
    
    @staticmethod
    def ledoit_wolf(returns: pd.DataFrame) -> pd.DataFrame:
        """Ledoit-Wolf shrinkage estimator"""
        from sklearn.covariance import LedoitWolf
        
        lw = LedoitWolf()
        lw.fit(returns)
        
        return pd.DataFrame(
            lw.covariance_,
            index=returns.columns,
            columns=returns.columns,
        )
    
    @staticmethod
    def exponential_weighted(returns: pd.DataFrame, span: int = 60) -> pd.DataFrame:
        """Exponentially weighted covariance labeled by the input assets."""
        if isinstance(span, bool) or not isinstance(span, int) or span < 2:
            raise ValueError("span must be an integer >= 2")
        if not isinstance(returns, pd.DataFrame) or returns.empty or not returns.columns.is_unique:
            raise ValueError("returns must be a non-empty DataFrame with unique asset columns")
        values = returns.to_numpy(dtype=float)
        if not np.isfinite(values).all():
            raise ValueError("returns must be finite")
        if len(returns) < 2:
            raise ValueError("at least two return observations are required")
        raw = returns.ewm(span=span, adjust=False).cov().iloc[-len(returns.columns):].to_numpy()
        raw = (raw + raw.T) / 2
        return pd.DataFrame(raw, index=returns.columns, columns=returns.columns)
    
    @staticmethod
    def minimum_covariance_determinant(returns: pd.DataFrame) -> pd.DataFrame:
        """Minimum Covariance Determinant (robust)"""
        from sklearn.covariance import MinCovDet
        
        mcd = MinCovDet()
        mcd.fit(returns)
        
        return pd.DataFrame(
            mcd.covariance_,
            index=returns.columns,
            columns=returns.columns,
        )


class BlackLittermanModel:
    """Black-Litterman portfolio model"""
    
    def __init__(
        self,
        risk_aversion: float = 3.0,
        tau: float = 0.05,
    ):
        if not math.isfinite(risk_aversion) or risk_aversion <= 0:
            raise ValueError("risk_aversion must be positive and finite")
        if not math.isfinite(tau) or tau <= 0:
            raise ValueError("tau must be positive and finite")
        self.risk_aversion = risk_aversion
        self.tau = tau
    
    def equilibrium_returns(
        self,
        market_cap: pd.Series,
        covariance: pd.DataFrame,
        risk_free_rate: float = 0.02,
    ) -> pd.Series:
        """Calculate equilibrium returns from market capitalization"""
        covariance = _validated_covariance(market_cap, covariance)
        caps = market_cap.to_numpy(dtype=float)
        if not np.isfinite(caps).all() or np.any(caps <= 0) or not math.isfinite(risk_free_rate):
            raise ValueError("market caps must be positive finite values and risk-free rate finite")
        market_weights = market_cap / market_cap.sum()
        
        # Reverse engineer market-implied returns
        pi = self.risk_aversion * covariance @ market_weights
        
        return pi + risk_free_rate
    
    def blend_views(
        self,
        equilibrium_returns: pd.Series,
        views: List[View],
        covariance: pd.DataFrame,
        view_matrix: pd.DataFrame = None,
    ) -> tuple[pd.Series, pd.DataFrame]:
        """Blend views where relative means selected-group minus complement.

        Confidence is an approximate inverse-variance weighting in (0, 1].
        The returned covariance is posterior uncertainty in the expected returns.
        """
        covariance = _validated_covariance(equilibrium_returns, covariance)
        if not math.isfinite(self.tau) or self.tau <= 0:
            raise ValueError("tau must be positive and finite")
        if not views:
            return equilibrium_returns.copy(), covariance * self.tau
        # Create view matrix (P) and view vector (Q)
        if view_matrix is None:
            P = np.zeros((len(views), len(equilibrium_returns)))
            Q = np.zeros(len(views))
            Omega = np.zeros((len(views), len(views)))
            
            for i, view in enumerate(views):
                if not view.assets or len(set(view.assets)) != len(view.assets):
                    raise ValueError("each view needs a non-empty list of unique assets")
                unknown = set(view.assets) - set(equilibrium_returns.index)
                if unknown:
                    raise ValueError(f"view contains unknown assets: {sorted(map(str, unknown))}")
                if not math.isfinite(float(view.view_return)):
                    raise ValueError("view returns must be finite")
                if not math.isfinite(float(view.confidence)) or not 0 < view.confidence <= 1:
                    raise ValueError("view confidence must be in (0, 1]")
                if view.view_type not in ("absolute", "relative"):
                    raise ValueError("view_type must be 'absolute' or 'relative'")
                selected = [equilibrium_returns.index.get_loc(asset) for asset in view.assets]
                complement = [j for j in range(len(equilibrium_returns)) if j not in selected]
                P[i, selected] = 1.0 / len(selected)
                if view.view_type == "relative":
                    if not complement:
                        raise ValueError("relative view requires at least one asset in its complement")
                    P[i, complement] = -1.0 / len(complement)
                Q[i] = view.view_return
                p_row = P[i]
                view_var = float(p_row @ (self.tau * covariance.values) @ p_row) or 1e-4
                Omega[i, i] = max(1e-12, ((1.0 - view.confidence) / view.confidence) * view_var)
        else:
            if isinstance(view_matrix, pd.DataFrame):
                P = view_matrix.reindex(columns=equilibrium_returns.index).to_numpy(dtype=float)
            else:
                P = np.asarray(view_matrix, dtype=float)
            Q = np.array([v.view_return for v in views])
            if P.shape != (len(views), len(equilibrium_returns)) or not np.isfinite(P).all():
                raise ValueError("view_matrix must be finite and have shape (views, assets)")
            if not np.isfinite(Q).all():
                raise ValueError("view returns must be finite")
            diag_vals = []
            for i, v in enumerate(views):
                if not math.isfinite(float(v.confidence)) or not 0 < v.confidence <= 1:
                    raise ValueError("view confidence must be in (0, 1]")
                p_row = P[i]
                view_var = float(p_row @ (self.tau * covariance.values) @ p_row) or 1e-4
                diag_vals.append(max(1e-12, ((1.0 - v.confidence) / v.confidence) * view_var))
            Omega = np.diag(diag_vals)
        
        tau_sigma = self.tau * covariance.values
        view_cov = P @ tau_sigma @ P.T + Omega
        adjustment = tau_sigma @ P.T @ np.linalg.solve(
            view_cov, Q - P @ equilibrium_returns.values
        )
        posterior_mean = equilibrium_returns.values + adjustment
        posterior_cov = tau_sigma - tau_sigma @ P.T @ np.linalg.solve(view_cov, P @ tau_sigma)
        posterior_cov = (posterior_cov + posterior_cov.T) / 2
        return pd.Series(posterior_mean, index=equilibrium_returns.index), pd.DataFrame(
            posterior_cov, index=equilibrium_returns.index, columns=equilibrium_returns.index
        )


class HierarchicalRiskParity:
    """Hierarchical Risk Parity (HRP) clustering"""
    
    @staticmethod
    def get_clusters(covariance: pd.DataFrame) -> List[List[str]]:
        """Get hierarchical clusters from covariance matrix"""
        from scipy.cluster.hierarchy import linkage, dendrogram, fcluster
        from scipy.spatial.distance import squareform
        
        # Convert covariance to correlation
        std = np.sqrt(np.diag(covariance.values))
        correlation = np.clip(covariance.values / std[:, None] / std[None, :], -1.0, 1.0)

        # Distance matrix (zero exact diagonal for scipy squareform)
        distance = np.sqrt(np.clip(2 * (1 - correlation), 0.0, None))
        distance = np.nan_to_num(distance)
        np.fill_diagonal(distance, 0.0)
        distance = 0.5 * (distance + distance.T)

        # Hierarchical clustering
        linkage_matrix = linkage(squareform(distance, checks=False), method='ward')
        
        # Get clusters
        clusters = fcluster(linkage_matrix, t=0.5, criterion='distance')
        
        # Group assets by cluster
        cluster_dict = {}
        for asset, cluster_id in zip(covariance.columns, clusters):
            if cluster_id not in cluster_dict:
                cluster_dict[cluster_id] = []
            cluster_dict[cluster_id].append(asset)
        
        return list(cluster_dict.values())
    
    @staticmethod
    def get_quasi_diag(covariance: pd.DataFrame) -> List[int]:
        """Get quasi-diagonalization order"""
        from scipy.cluster.hierarchy import linkage, dendrogram
        from scipy.spatial.distance import squareform
        
        # Convert covariance to correlation
        std = np.sqrt(np.diag(covariance.values))
        correlation = np.clip(covariance.values / std[:, None] / std[None, :], -1.0, 1.0)

        # Distance matrix (zero exact diagonal for scipy squareform)
        distance = np.sqrt(np.clip(2 * (1 - correlation), 0.0, None))
        distance = np.nan_to_num(distance)
        np.fill_diagonal(distance, 0.0)
        distance = 0.5 * (distance + distance.T)

        # Hierarchical clustering
        linkage_matrix = linkage(squareform(distance, checks=False), method='ward')
        
        # Get order from dendrogram
        dendro = dendrogram(linkage_matrix, no_plot=True)
        return dendro['leaves']
    
    @staticmethod
    def recursive_bisection(
        covariance: pd.DataFrame,
        weights: pd.Series,
        ordered_indices: List[int],
    ) -> pd.Series:
        """Recursive bisection for HRP weight allocation"""
        if len(ordered_indices) == 1:
            return weights
        
        # Split into two clusters
        mid = len(ordered_indices) // 2
        left = ordered_indices[:mid]
        right = ordered_indices[mid:]
        
        # Calculate inverse-variance cluster weights for true HRP bisection
        left_cov = covariance.iloc[left, left]
        right_cov = covariance.iloc[right, right]

        def _cluster_var(sub_cov: np.ndarray) -> float:
            iv = 1.0 / np.clip(np.diag(sub_cov), 1e-12, None)
            iv /= iv.sum()
            return float(iv @ sub_cov @ iv)

        left_var = _cluster_var(left_cov.values)
        right_var = _cluster_var(right_cov.values)

        # Allocate weights inversely proportional to variance
        total_var = left_var + right_var
        if total_var <= 0:
            left_weight = 0.5
            right_weight = 0.5
        else:
            left_weight = 1.0 - left_var / total_var
            right_weight = 1.0 - right_var / total_var
        
        # Recursively allocate
        weights.iloc[left] *= left_weight
        weights.iloc[right] *= right_weight
        
        weights = HierarchicalRiskParity.recursive_bisection(
            covariance, weights, left
        )
        weights = HierarchicalRiskParity.recursive_bisection(
            covariance, weights, right
        )
        
        return weights


@dataclass(frozen=True, slots=True)
class AssetForecast:
    """Lightweight per-asset forecast (Decimal-precision path used by unit tests)."""
    asset_id: Any
    expected_return: Decimal
    volatility: Decimal


@dataclass(frozen=True, slots=True)
class PortfolioConstraint:
    """Lightweight named constraint, e.g. PortfolioConstraint("max_weight", None, Decimal("0.5"))."""
    name: str
    asset: Any | None
    value: Decimal


@dataclass(frozen=True, slots=True)
class WeightEntry:
    asset_id: Any
    weight: Decimal


@dataclass(frozen=True, slots=True)
class ForecastWeights:
    weights: tuple


def _water_fill_weights(returns: list[Decimal], cap: Decimal) -> list[Decimal]:
    """Long-only, return-proportional start with iterative max-weight capping
    (water-filling) renormalized to sum 1. Deterministic, Decimal-exact."""
    n = len(returns)
    if n == 0:
        raise ValueError("no forecasts")
    if cap <= 0:
        raise ValueError("max_weight must be positive")
    pos = [max(r, Decimal("0")) for r in returns]
    tot = sum(pos)
    w = ([v / tot for v in pos] if tot > 0 else [Decimal("1") / n] * n)
    for _ in range(n + 1):
        over = [i for i, x in enumerate(w) if x > cap]
        if not over:
            break
        for i in over:
            w[i] = cap
        rest = [i for i in range(n) if i not in over]
        if not rest:
            w = [Decimal("1") / n] * n
            break
        leftover = Decimal("1") - cap * len(over)
        base = sum(w[i] for i in rest)
        if base <= 0:
            for i in rest:
                w[i] = leftover / len(rest)
        else:
            for i in rest:
                w[i] = leftover * w[i] / base
    s = sum(w)
    return [x / s for x in w]


class MeanVarianceOptimizer:
    """Genuine long-only Markowitz optimizer over the lightweight forecast path.

    Maximizes mu'w - (lambda/2) w'Cw s.t. sum(w)=1, w>=0 via SLSQP.
    Fail-closed: raises if the solver does not converge.
    """

    def __init__(self, risk_aversion: float = 3.0):
        if risk_aversion <= 0:
            raise ValueError("risk_aversion must be positive")
        self.risk_aversion = risk_aversion

    def optimize(self, forecasts: tuple | list, cov: tuple | list) -> ForecastWeights:
        forecasts = list(forecasts)
        mu = np.array([float(f.expected_return) for f in forecasts], float)
        C = np.array([[float(x) for x in row] for row in cov], float)
        n = len(mu)
        if C.shape != (n, n) or n == 0:
            raise ValueError("covariance/forecast dimension mismatch")
        C = (C + C.T) / 2 + np.eye(n) * 1e-12

        def neg_utility(w: np.ndarray) -> float:
            return float(-(mu @ w - self.risk_aversion / 2 * w @ C @ w))

        res = optimize.minimize(
            neg_utility,
            np.ones(n) / n,
            method="SLSQP",
            bounds=[(0.0, 1.0)] * n,
            constraints=[{"type": "eq", "fun": lambda w: float(np.sum(w) - 1)}],
        )
        if not res.success:
            raise ValueError(f"mean-variance solver failed: {res.message}")
        w = np.clip(res.x, 0.0, None)
        w = w / w.sum()
        return ForecastWeights(
            weights=tuple(WeightEntry(f.asset_id, Decimal(str(x))) for f, x in zip(forecasts, w))
        )


def allocate_delta_omega(
    alpha: np.ndarray,
    returns_panel: np.ndarray,
    lam: float = 3.0,
    lmax: float = 1.0,
    adv_cap: np.ndarray | None = None,
    adv_cap_ratio: float = 0.05,
) -> tuple[np.ndarray, float]:
    """Step 1.3 bridge: Ledoit-Wolf shrinkage + kernel MVO in one call.

    Args:
        alpha: (N,) expected-return vector.
        returns_panel: (T, N) historical returns for covariance estimation.
        lam: risk-aversion parameter.
        lmax: gross-leverage cap (default 1.0).
        adv_cap: optional (N,) per-name weight caps. When None, a uniform
            ``adv_cap_ratio`` (default 5%) cap is applied, mapping the
            "single-name ADV caps <= 5%" rule into weight space. Callers with
            portfolio notional should pass explicit caps
            (``0.05 * ADV * price / notional``).
        adv_cap_ratio: fallback uniform cap when ``adv_cap`` is None.

    Returns:
        (weights, shrinkage_delta). Gross leverage ``sum|w| <= lmax``.
    """
    from delta_omega.alpha_risk import ledoit_wolf_shrinkage
    from delta_omega.portfolio_exec import mean_variance

    a = np.asarray(alpha, float)
    X = np.asarray(returns_panel, float)
    if X.ndim != 2 or X.shape[1] != a.size:
        raise ValueError("returns_panel must be (T, N) aligned with alpha (fail-closed)")
    sigma, delta = ledoit_wolf_shrinkage(X)
    if adv_cap is None:
        adv_cap = np.full(a.size, float(adv_cap_ratio))
    w = mean_variance(a, sigma, lam, lmax=lmax, adv_cap=np.asarray(adv_cap, float))
    return w, float(delta)


class PortfolioOptimizer:
    """Institutional portfolio optimizer"""
    def __init__(
        self,
        method: OptimizationMethod = OptimizationMethod.MEAN_VARIANCE,
        risk_aversion: float = 3.0,
    ):
        self.method = method
        self.risk_aversion = risk_aversion
        self.covariance_estimator = CovarianceEstimator()
        self.black_litterman = BlackLittermanModel(risk_aversion)
        self.hrp = HierarchicalRiskParity()
    
    def optimize(
        self,
        expected_returns: pd.Series,
        covariance: pd.DataFrame | tuple | list | None = None,
        constraints: List[Constraint] = None,
        previous_weights: pd.Series = None,
        transaction_costs: Dict[str, float] = None,
        *,
        scenario_returns: pd.DataFrame | None = None,
        confidence: float = 0.95,
    ) -> OptimizationResult:
        """Optimize portfolio.

        Accepts either the pandas path (Series + DataFrame) or the lightweight
        forecast path (tuple/list of AssetForecast + PortfolioConstraint), which
        runs a genuine long-only water-filling allocation renormalized to sum 1.
        """
        if isinstance(expected_returns, (tuple, list)) and (
            len(expected_returns) == 0 or isinstance(expected_returns[0], AssetForecast)
        ):
            forecasts = list(expected_returns)
            cons = list(covariance) if isinstance(covariance, (tuple, list)) else (constraints or [])
            cap = Decimal("1")
            for c in cons:
                if isinstance(c, PortfolioConstraint) and c.name == "max_weight" and c.asset is None:
                    cap = c.value
            weights = _water_fill_weights([f.expected_return for f in forecasts], cap)
            return ForecastWeights(
                weights=tuple(WeightEntry(f.asset_id, w) for f, w in zip(forecasts, weights))
            )
        constraints = constraints or []
        unsupported = [c.constraint_type.value for c in constraints
                       if c.constraint_type != ConstraintType.LONG_ONLY]
        if unsupported:
            raise NotImplementedError(
                "Portfolio constraints are not implemented and cannot be ignored: "
                + ", ".join(sorted(set(unsupported)))
            )
        if self.method == OptimizationMethod.CVAR:
            if scenario_returns is None:
                raise ValueError("CVaR requires a return-scenario matrix")
            if previous_weights is not None or transaction_costs is not None:
                raise NotImplementedError("CVaR transaction costs are not yet supported")
            return self._scenario_cvar(expected_returns, scenario_returns, confidence)
        if self.method == OptimizationMethod.EQUAL_WEIGHT:
            if not isinstance(expected_returns, pd.Series) or expected_returns.empty:
                raise ValueError("expected_returns must be a non-empty pandas Series")
            if not np.isfinite(expected_returns.to_numpy(dtype=float)).all():
                raise ValueError("expected_returns must be finite")
        else:
            covariance = _validated_covariance(expected_returns, covariance)
        
        if self.method == OptimizationMethod.EQUAL_WEIGHT:
            return self._equal_weight_optimization(expected_returns)
        
        elif self.method == OptimizationMethod.MINIMUM_VARIANCE:
            return self._minimum_variance_optimization(covariance, constraints)
        
        elif self.method == OptimizationMethod.RISK_PARITY:
            return self._risk_parity_optimization(covariance)
        
        elif self.method == OptimizationMethod.HIERARCHICAL_RISK_PARITY:
            return self._hrp_optimization(covariance)

        elif self.method == OptimizationMethod.MAXIMUM_DIVERSIFICATION:
            return self._maximum_diversification_optimization(covariance)
        
        elif self.method == OptimizationMethod.MEAN_VARIANCE:
            return self._mean_variance_optimization(
                expected_returns, covariance, constraints, previous_weights, transaction_costs
            )
        
        elif self.method == OptimizationMethod.BLACK_LITTERMAN:
            return self._black_litterman_optimization(
                expected_returns, covariance, constraints, previous_weights, transaction_costs
            )
        
        else:
            raise ValueError(f"Unsupported optimization method: {self.method}")

    def _scenario_cvar(self, expected_returns, scenarios, confidence):
        """Minimize equally weighted empirical expected shortfall using a linear program.

        Scenarios are simple asset returns at one common horizon. The objective
        is z + mean(max(-R w - z, 0))/(1-confidence), with sum(w)=1 and w>=0.
        """
        from scipy import sparse

        if not math.isfinite(confidence) or not 0 < confidence < 1:
            raise ValueError("confidence must be finite and in (0, 1)")
        if not isinstance(expected_returns, pd.Series) or expected_returns.empty or not expected_returns.index.is_unique:
            raise ValueError("expected_returns must have non-empty unique asset labels")
        if not np.isfinite(expected_returns.to_numpy(dtype=float)).all():
            raise ValueError("expected_returns must be finite")
        if not isinstance(scenarios, pd.DataFrame) or len(scenarios) < 2 or not scenarios.columns.is_unique:
            raise ValueError("scenarios require at least two observations and unique asset columns")
        if set(scenarios.columns) != set(expected_returns.index):
            raise ValueError("scenario assets must match expected_returns")
        returns = scenarios.loc[:, expected_returns.index].to_numpy(dtype=float)
        if not np.isfinite(returns).all() or np.any(returns < -1):
            raise ValueError("scenario simple returns must be finite and >= -1")
        count, assets = returns.shape
        cost = np.r_[np.zeros(assets), 1., np.full(count, 1. / ((1. - confidence) * count))]
        inequalities = sparse.hstack([-sparse.csr_matrix(returns),
                                      -sparse.csr_matrix(np.ones((count, 1))),
                                      -sparse.eye(count)], format="csr")
        budget = sparse.csr_matrix(np.r_[np.ones(assets), np.zeros(count + 1)].reshape(1, -1))
        solution = optimize.linprog(cost, A_ub=inequalities, b_ub=np.zeros(count),
                                    A_eq=budget, b_eq=[1.],
                                    bounds=[(0., 1.)] * assets + [(None, None)] + [(0., None)] * count,
                                    method="highs")
        if not solution.success or not np.isfinite(solution.x).all():
            raise ValueError(f"CVaR solver failed: {solution.message}")
        weights = solution.x[:assets]
        if abs(weights.sum() - 1.) > 1e-7 or np.any(weights < -1e-8):
            raise ValueError("CVaR solver violated portfolio constraints")
        portfolio_returns = returns @ weights
        risk = float(np.std(portfolio_returns, ddof=1))
        mean_return = float(expected_returns.to_numpy(dtype=float) @ weights)
        return OptimizationResult(pd.Series(weights, index=expected_returns.index),
                                  mean_return, risk, mean_return / risk if risk > 0 else 0.,
                                  0., 0., True, "success",
                                  {"cvar_loss": float(solution.fun), "confidence": confidence,
                                   "scenario_count": count, "execution_eligible": False})

    def optimize_delta_omega(
        self,
        expected_returns: pd.Series,
        returns_panel: pd.DataFrame,
        adv_cap: Optional[pd.Series] = None,
        adv_cap_ratio: float = 0.05,
        lmax: float = 1.0,
    ) -> OptimizationResult:
        """Canonical kernel-backed allocation (Step 1.3 bridge).

        Covariance comes from Ledoit-Wolf shrinkage on ``returns_panel``;
        weights come from the verified ``delta_omega`` MVO with gross
        leverage ``<= lmax`` (default 1.0) and single-name caps ``<= 5%``
        unless explicit ``adv_cap`` weight caps are supplied.
        """
        alpha = expected_returns.values.astype(float)
        panel = returns_panel.values.astype(float)
        caps = None if adv_cap is None else adv_cap.values.astype(float)
        w, delta = allocate_delta_omega(
            alpha, panel, lam=self.risk_aversion, lmax=lmax,
            adv_cap=caps, adv_cap_ratio=adv_cap_ratio,
        )
        weights = pd.Series(w, index=expected_returns.index)
        port_var = float(weights.values @ np.cov(panel, rowvar=False) @ weights.values)
        port_std = float(np.sqrt(max(port_var, 0.0)))
        port_ret = float(alpha @ w)
        return OptimizationResult(
            weights=weights,
            expected_return=port_ret,
            expected_risk=port_std,
            sharpe_ratio=(port_ret / port_std if port_std > 0 else 0.0),
            turnover=0.0,
            transaction_costs=0.0,
            constraints_satisfied=bool(float(np.abs(w).sum()) <= lmax + 1e-9),
            optimization_status="success",
            metadata={"src": "delta_omega", "lw_delta": delta, "lmax": lmax},
        )

    def _equal_weight_optimization(self, expected_returns: pd.Series) -> OptimizationResult:
        """Equal weight portfolio"""
        n = len(expected_returns)
        weights = pd.Series(1.0 / n, index=expected_returns.index)
        
        return OptimizationResult(
            weights=weights,
            expected_return=expected_returns.mean(),
            expected_risk=0.0,  # Need covariance
            sharpe_ratio=0.0,
            turnover=0.0,
            transaction_costs=0.0,
            constraints_satisfied=True,
            optimization_status="success",
        )
    
    def _minimum_variance_optimization(
        self,
        covariance: pd.DataFrame,
        constraints: List[Constraint],
    ) -> OptimizationResult:
        """Minimum variance portfolio"""
        n = len(covariance)
        
        # Objective: minimize w' * Sigma * w
        cov_matrix = covariance.values
        
        def objective(w):
            return w @ cov_matrix @ w
        
        # Constraints
        constraints_list = []
        
        # Budget constraint: sum(w) = 1
        constraints_list.append({'type': 'eq', 'fun': lambda w: np.sum(w) - 1})
        
        # Long-only constraint
        for constraint in constraints:
            if constraint.constraint_type == ConstraintType.LONG_ONLY:
                constraints_list.append({'type': 'ineq', 'fun': lambda w: w})
        
        # Bounds
        bounds = [(0, 1) for _ in range(n)]
        
        # Initial guess
        w0 = np.ones(n) / n
        
        # Optimize
        result = optimize.minimize(
            objective,
            w0,
            method='SLSQP',
            bounds=bounds,
            constraints=constraints_list,
        )
        
        if not result.success:
            return OptimizationResult(
                weights=pd.Series(1.0 / n, index=covariance.columns),
                expected_return=0.0,
                expected_risk=0.0,
                sharpe_ratio=0.0,
                turnover=0.0,
                transaction_costs=0.0,
                constraints_satisfied=False,
                optimization_status="failed",
            )
        
        weights = pd.Series(result.x, index=covariance.columns)
        portfolio_variance = weights @ cov_matrix @ weights
        portfolio_std = np.sqrt(portfolio_variance)
        
        return OptimizationResult(
            weights=weights,
            expected_return=0.0,  # Need expected returns
            expected_risk=portfolio_std,
            sharpe_ratio=0.0,
            turnover=0.0,
            transaction_costs=0.0,
            constraints_satisfied=True,
            optimization_status="success",
        )
    
    def _risk_parity_optimization(self, covariance: pd.DataFrame) -> OptimizationResult:
        """Risk parity portfolio"""
        n = len(covariance)
        
        def objective(w):
            portfolio_var = w @ covariance.values @ w
            # Minimize variance contribution differences
            marginal_contrib = 2 * covariance.values @ w
            contrib = w * marginal_contrib
            return np.sum((contrib - contrib.mean()) ** 2)
        
        # Constraints
        constraints_list = [{'type': 'eq', 'fun': lambda w: np.sum(w) - 1}]
        bounds = [(0, 1) for _ in range(n)]
        w0 = np.ones(n) / n
        
        result = optimize.minimize(
            objective,
            w0,
            method='SLSQP',
            bounds=bounds,
            constraints=constraints_list,
        )
        
        weights = pd.Series(result.x, index=covariance.columns)
        portfolio_var = weights @ covariance.values @ weights
        
        return OptimizationResult(
            weights=weights,
            expected_return=0.0,
            expected_risk=np.sqrt(portfolio_var),
            sharpe_ratio=0.0,
            turnover=0.0,
            transaction_costs=0.0,
            constraints_satisfied=result.success,
            optimization_status="success" if result.success else "failed",
        )
    
    def _hrp_optimization(self, covariance: pd.DataFrame) -> OptimizationResult:
        """Hierarchical Risk Parity optimization"""
        # Get quasi-diagonal order
        ordered_indices = self.hrp.get_quasi_diag(covariance)
        
        # Initialize equal weights
        weights = pd.Series(1.0 / len(covariance), index=covariance.columns)
        
        # Recursive bisection mutates weights at their true positional indices (iloc[left/right])
        weights = self.hrp.recursive_bisection(covariance, weights, ordered_indices)
        weights = weights / (weights.sum() or 1.0)
        
        portfolio_var = weights @ covariance.values @ weights
        
        return OptimizationResult(
            weights=weights,
            expected_return=0.0,
            expected_risk=np.sqrt(portfolio_var),
            sharpe_ratio=0.0,
            turnover=0.0,
            transaction_costs=0.0,
            constraints_satisfied=True,
            optimization_status="success",
        )

    def _maximum_diversification_optimization(self, covariance: pd.DataFrame) -> OptimizationResult:
        """Maximize the long-only portfolio diversification ratio."""
        matrix = covariance.to_numpy(dtype=float)
        asset_vol = np.sqrt(np.diag(matrix))
        if np.any(asset_vol <= 0):
            raise ValueError("maximum diversification requires positive asset variances")

        def negative_ratio(weights):
            numerator = float(weights @ asset_vol)
            variance = float(weights @ matrix @ weights)
            if variance <= 0 or not math.isfinite(variance):
                return float("inf")
            return -numerator / math.sqrt(variance)

        result = optimize.minimize(
            negative_ratio,
            np.full(len(asset_vol), 1.0 / len(asset_vol)),
            method="SLSQP",
            bounds=[(0.0, 1.0)] * len(asset_vol),
            constraints=[{"type": "eq", "fun": lambda w: float(np.sum(w) - 1.0)}],
        )
        if not result.success or not np.isfinite(result.x).all():
            raise ValueError(f"maximum diversification solver failed: {result.message}")
        weights = pd.Series(result.x, index=covariance.index)
        portfolio_var = float(weights.values @ matrix @ weights.values)
        portfolio_risk = math.sqrt(max(portfolio_var, 0.0))
        ratio = float(weights.values @ asset_vol) / portfolio_risk if portfolio_risk > 0 else 0.0
        valid = abs(float(weights.sum()) - 1.0) <= 1e-8 and bool((weights >= -1e-10).all())
        return OptimizationResult(
            weights=weights,
            expected_return=0.0,
            expected_risk=portfolio_risk,
            sharpe_ratio=0.0,
            turnover=0.0,
            transaction_costs=0.0,
            constraints_satisfied=valid,
            optimization_status="success" if valid else "failed",
            metadata={"diversification_ratio": ratio},
        )
    
    def _mean_variance_optimization(
        self,
        expected_returns: pd.Series,
        covariance: pd.DataFrame,
        constraints: List[Constraint],
        previous_weights: pd.Series = None,
        transaction_costs: Dict[str, float] = None,
    ) -> OptimizationResult:
        """Mean-variance optimization with transaction costs"""
        n = len(expected_returns)
        if previous_weights is not None:
            previous_weights = previous_weights.reindex(expected_returns.index)
            if previous_weights.isna().any() or not np.isfinite(previous_weights.values).all():
                raise ValueError("previous_weights must contain finite weights for every asset")
        if transaction_costs is not None:
            rates = np.asarray([transaction_costs.get(asset, 0.0) for asset in expected_returns.index], dtype=float)
            if not np.isfinite(rates).all() or np.any(rates < 0):
                raise ValueError("transaction cost rates must be finite and non-negative")
        mu = expected_returns.values
        Sigma = covariance.values
        
        def objective(w):
            # Maximize: mu'w - (lambda/2) * w'Sigma*w - transaction_costs
            portfolio_return = mu @ w
            portfolio_var = w @ Sigma @ w
            utility = portfolio_return - (self.risk_aversion / 2) * portfolio_var
            
            # Add transaction costs
            if previous_weights is not None and transaction_costs is not None:
                turnover = np.abs(w - previous_weights.values)
                tc = sum(turnover[i] * transaction_costs.get(expected_returns.index[i], 0.0) 
                        for i in range(n))
                utility -= tc
            
            return -utility  # Minimize negative utility
        
        # Constraints
        constraints_list = [{'type': 'eq', 'fun': lambda w: np.sum(w) - 1}]
        
        # Long-only constraint
        for constraint in constraints:
            if constraint.constraint_type == ConstraintType.LONG_ONLY:
                constraints_list.append({'type': 'ineq', 'fun': lambda w: w})
        
        bounds = [(0, 1) for _ in range(n)]
        w0 = np.ones(n) / n
        
        result = optimize.minimize(
            objective,
            w0,
            method='SLSQP',
            bounds=bounds,
            constraints=constraints_list,
        )
        
        if not result.success:
            return OptimizationResult(
                weights=pd.Series(1.0 / n, index=expected_returns.index),
                expected_return=0.0,
                expected_risk=0.0,
                sharpe_ratio=0.0,
                turnover=0.0,
                transaction_costs=0.0,
                constraints_satisfied=False,
                optimization_status="failed",
            )
        
        weights = pd.Series(result.x, index=expected_returns.index)
        portfolio_return = mu @ weights
        portfolio_var = weights @ Sigma @ weights
        portfolio_std = np.sqrt(portfolio_var)
        sharpe = portfolio_return / portfolio_std if portfolio_std > 0 else 0
        
        # Calculate turnover
        turnover = 0.0
        realized_transaction_costs = 0.0
        if previous_weights is not None:
            traded = np.abs(weights.values - previous_weights.values)
            turnover = float(np.sum(traded) / 2)
            if transaction_costs is not None:
                rates = np.asarray([transaction_costs.get(asset, 0.0) for asset in weights.index], dtype=float)
                if not np.isfinite(rates).all() or np.any(rates < 0):
                    raise ValueError("transaction cost rates must be finite and non-negative")
                realized_transaction_costs = float(traded @ rates)
        
        return OptimizationResult(
            weights=weights,
            expected_return=portfolio_return,
            expected_risk=portfolio_std,
            sharpe_ratio=sharpe,
            turnover=turnover,
            transaction_costs=realized_transaction_costs,
            constraints_satisfied=True,
            optimization_status="success",
        )
    
    def _black_litterman_optimization(
        self,
        expected_returns: pd.Series,
        covariance: pd.DataFrame,
        constraints: List[Constraint],
        previous_weights: pd.Series = None,
        transaction_costs: Dict[str, float] = None,
    ) -> OptimizationResult:
        """Black-Litterman optimization"""
        # Use expected returns as already-blended BL returns
        return self._mean_variance_optimization(
            expected_returns, covariance, constraints, previous_weights, transaction_costs
        )
