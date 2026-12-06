"""Performance and risk analytics: Sharpe, Sortino, Calmar, Max Drawdown, Turnover, Slippage."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True, slots=True)
class PerformanceMetrics:
    total_return: float
    cagr: float
    sharpe: float
    sortino: float
    calmar: float
    max_drawdown: float
    volatility: float
    total_fees: float
    total_slippage: float
    fill_count: int


def compute_performance_metrics(
    equity_curve: np.ndarray | list[float],
    *,
    periods_per_year: float = 252.0,
    total_fees: float = 0.0,
    total_slippage: float = 0.0,
    fill_count: int = 0,
) -> PerformanceMetrics:
    eq = np.asarray(equity_curve, dtype=np.float64)
    if eq.size < 2:
        raise ValueError("equity_curve must contain at least 2 points")
    if not np.all(np.isfinite(eq)) or np.any(eq <= 0.0):
        raise ValueError("equity_curve must contain finite positive values")

    rets = np.diff(eq) / eq[:-1]
    total_return = float((eq[-1] / eq[0]) - 1.0)
    years = max(float(rets.size) / periods_per_year, 1e-9)
    cagr = float((eq[-1] / eq[0]) ** (1.0 / years) - 1.0)

    mean_r = float(np.mean(rets))
    std_r = float(np.std(rets, ddof=1)) if rets.size > 1 else 0.0
    vol = std_r * math.sqrt(periods_per_year)
    sharpe = (mean_r / std_r) * math.sqrt(periods_per_year) if std_r > 1e-12 else 0.0

    downside = np.minimum(rets, 0.0)
    down_std = float(np.sqrt(np.mean(downside * downside)))
    sortino = (mean_r / down_std) * math.sqrt(periods_per_year) if down_std > 1e-12 else 0.0

    peaks = np.maximum.accumulate(eq)
    drawdowns = (peaks - eq) / peaks
    max_dd = float(np.max(drawdowns))
    calmar = cagr / max_dd if max_dd > 1e-12 else 0.0

    return PerformanceMetrics(
        total_return=total_return,
        cagr=cagr,
        sharpe=sharpe,
        sortino=sortino,
        calmar=calmar,
        max_drawdown=max_dd,
        volatility=vol,
        total_fees=float(total_fees),
        total_slippage=float(total_slippage),
        fill_count=int(fill_count),
    )


__all__ = [
    "PerformanceMetrics",
    "compute_performance_metrics",
]
