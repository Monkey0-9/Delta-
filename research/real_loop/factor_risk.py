"""Institutional factor risk, FX hedging, and intraday stress-test module.

Provides:
- Factor exposure decomposition & beta/sector neutralization
- Multi-currency FX hedge notional computation
- Intraday drawdown & shock stress-test circuit breaker
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class StressTestResult:
    portfolio_pnl_pct: float
    breached_circuit_breaker: bool
    max_loss_limit_pct: float
    worst_asset: str
    worst_asset_pnl_pct: float


def compute_factor_exposures(
    weights: Mapping[str, float],
    factor_loadings: pd.DataFrame,
) -> dict[str, float]:
    """Compute portfolio exposure to each risk factor (e.g., Market, Size, Value, Momentum)."""
    if factor_loadings.empty:
        return {}
    w = pd.Series(weights, dtype=float).reindex(factor_loadings.index).fillna(0.0)
    exposures = factor_loadings.T.dot(w)
    return {str(k): float(v) for k, v in exposures.items()}


def neutralize_factor_weights(
    weights: Mapping[str, float],
    factor_loadings: pd.DataFrame,
) -> dict[str, float]:
    """Project portfolio weights onto the nullspace of factor loadings (zero net factor exposure)."""
    if factor_loadings.empty or not weights:
        return dict(weights)
    assets = list(factor_loadings.index)
    w = np.array([float(weights.get(a, 0.0)) for a in assets], dtype=float)
    B = factor_loadings.values.astype(float)
    # w_neut = w - B (B^T B)^+ B^T w
    btb_pinv = np.linalg.pinv(B.T @ B)
    w_neut = w - B @ (btb_pinv @ (B.T @ w))
    return {a: float(val) for a, val in zip(assets, w_neut)}


def compute_fx_hedges(
    positions_local: Mapping[str, float],
    asset_currency: Mapping[str, str],
    base_currency: str = "USD",
    hedge_ratio: float = 1.0,
) -> dict[str, float]:
    """Compute FX forward hedge notionals (in local currency) per non-base currency."""
    if not 0.0 <= hedge_ratio <= 1.0:
        raise ValueError("hedge_ratio must be in [0.0, 1.0]")
    ccy_exposure: dict[str, float] = {}
    for sym, notional in positions_local.items():
        ccy = asset_currency.get(sym, base_currency).upper()
        if ccy == base_currency.upper():
            continue
        ccy_exposure[ccy] = ccy_exposure.get(ccy, 0.0) + float(notional)
    return {ccy: -exp * hedge_ratio for ccy, exp in ccy_exposure.items() if abs(exp) > 1e-12}


def run_intraday_stress_test(
    weights: Mapping[str, float],
    shock_scenarios: Mapping[str, float],
    max_loss_limit_pct: float = -0.05,
) -> StressTestResult:
    """Evaluate portfolio PnL under an intraday shock scenario and check circuit breaker."""
    if not weights:
        return StressTestResult(0.0, False, max_loss_limit_pct, "NONE", 0.0)
    pnl = 0.0
    worst_sym = "NONE"
    worst_pnl = 0.0
    for sym, w in weights.items():
        shock = float(shock_scenarios.get(sym, 0.0))
        contrib = float(w) * shock
        pnl += contrib
        if contrib < worst_pnl:
            worst_pnl = contrib
            worst_sym = sym
    return StressTestResult(
        portfolio_pnl_pct=float(pnl),
        breached_circuit_breaker=bool(pnl <= max_loss_limit_pct),
        max_loss_limit_pct=float(max_loss_limit_pct),
        worst_asset=worst_sym,
        worst_asset_pnl_pct=float(worst_pnl),
    )
