"""Causal strategy interface shared across backtest, paper, and live execution modes."""

from __future__ import annotations

import math
from typing import Protocol

import numpy as np


class Strategy(Protocol):
    """Unified causal strategy protocol: output at index i only uses closes[0..=i]."""

    def generate_target_positions(self, closes: np.ndarray) -> np.ndarray:
        ...


class SmaCrossoverStrategy:
    """Causal dual-SMA crossover strategy backed by delta_py when available."""

    def __init__(self, fast_window: int = 10, slow_window: int = 30, target_qty: float = 100.0) -> None:
        if fast_window < 1 or slow_window <= fast_window:
            raise ValueError("Require 1 <= fast_window < slow_window")
        if target_qty <= 0:
            raise ValueError("target_qty must be positive")
        self.fast_window = fast_window
        self.slow_window = slow_window
        self.target_qty = target_qty

    def generate_target_positions(self, closes: np.ndarray) -> np.ndarray:
        import delta_py

        arr = np.ascontiguousarray(closes, dtype=np.float64)
        fast = np.asarray(delta_py.compute_sma_batch(arr, self.fast_window), dtype=np.float64)
        slow = np.asarray(delta_py.compute_sma_batch(arr, self.slow_window), dtype=np.float64)

        targets = np.zeros(arr.shape[0], dtype=np.float64)
        valid = np.isfinite(fast) & np.isfinite(slow)
        targets[valid & (fast > slow)] = self.target_qty
        targets[valid & (fast < slow)] = -self.target_qty
        return targets


class MomentumRsiStrategy:
    """Causal Wilder RSI mean-reversion/momentum strategy backed by delta_py."""

    def __init__(self, rsi_period: int = 14, target_qty: float = 100.0) -> None:
        if rsi_period < 2:
            raise ValueError("rsi_period must be >= 2")
        if target_qty <= 0:
            raise ValueError("target_qty must be positive")
        self.rsi_period = rsi_period
        self.target_qty = target_qty

    def generate_target_positions(self, closes: np.ndarray) -> np.ndarray:
        import delta_py

        arr = np.ascontiguousarray(closes, dtype=np.float64)
        rsi_vals = delta_py.compute_rsi_batch(arr, self.rsi_period)
        targets = np.zeros(arr.shape[0], dtype=np.float64)
        pos = 0.0
        for i, val in enumerate(rsi_vals):
            if math.isfinite(val):
                if val < 30.0:
                    pos = self.target_qty
                elif val > 70.0:
                    pos = -self.target_qty
            targets[i] = pos
        return targets


__all__ = [
    "MomentumRsiStrategy",
    "SmaCrossoverStrategy",
    "Strategy",
]
