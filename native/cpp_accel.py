"""Lightweight C++20 native hot-path loader (`cpp/delta_cpp.{dll,so,dylib}`).

Provides sub-microsecond Welford statistics, rolling z-scores, L2 order-book
impact simulation, and fail-closed pre-trade risk checks via ctypes.
"""
from __future__ import annotations

import ctypes
import sys
from pathlib import Path
import numpy as np

_ROOT = Path(__file__).resolve().parent.parent
_LIB_NAMES = (
    ("delta_cpp.dll",)
    if sys.platform == "win32"
    else ("libdelta_cpp.dylib", "delta_cpp.dylib")
    if sys.platform == "darwin"
    else ("libdelta_cpp.so", "delta_cpp.so")
)


def _load_cpp() -> ctypes.CDLL | None:
    search_dirs = [_ROOT / "cpp", _ROOT / "cpp" / "build"]
    for d in search_dirs:
        for name in _LIB_NAMES:
            p = d / name
            if p.exists():
                try:
                    return ctypes.CDLL(str(p))
                except OSError:
                    continue
    return None


_cpp = _load_cpp()

if _cpp is not None:
    _cpp.delta_cpp_welford_stats.restype = ctypes.c_int32
    _cpp.delta_cpp_welford_stats.argtypes = [
        ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p,
    ]
    _cpp.delta_cpp_rolling_zscore.restype = ctypes.c_int32
    _cpp.delta_cpp_rolling_zscore.argtypes = [
        ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_void_p,
    ]
    _cpp.delta_cpp_l2_impact.restype = ctypes.c_int32
    _cpp.delta_cpp_l2_impact.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_double,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    _cpp.delta_cpp_risk_check.restype = ctypes.c_int32
    _cpp.delta_cpp_risk_check.argtypes = [
        ctypes.c_int32, ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
    ]


def available() -> bool:
    return _cpp is not None


def welford_stats(x: np.ndarray) -> tuple[float, float]:
    """Return (population_mean, population_std); raises ValueError on non-finite."""
    arr = np.ascontiguousarray(x, dtype=np.float64)
    if arr.size == 0:
        raise ValueError("empty input")
    if _cpp is not None:
        out_m = ctypes.c_double()
        out_s = ctypes.c_double()
        rc = int(_cpp.delta_cpp_welford_stats(
            arr.ctypes.data, arr.size, ctypes.byref(out_m), ctypes.byref(out_s)
        ))
        if rc == -2:
            raise ValueError("non-finite value in input")
        if rc != 0:
            raise ValueError(f"delta_cpp_welford_stats failed (rc={rc})")
        return float(out_m.value), float(out_s.value)
    if not np.all(np.isfinite(arr)):
        raise ValueError("non-finite value in input")
    return float(np.mean(arr)), float(np.std(arr, ddof=0))


def rolling_zscore(x: np.ndarray, window: int) -> np.ndarray:
    """Numerically stable rolling z-score using C++20 kernel (with NumPy fallback)."""
    arr = np.ascontiguousarray(x, dtype=np.float64)
    out = np.full(arr.size, np.nan, dtype=np.float64)
    if window <= 0 or arr.size == 0:
        return out
    if _cpp is not None:
        rc = int(_cpp.delta_cpp_rolling_zscore(arr.ctypes.data, arr.size, int(window), out.ctypes.data))
        if rc == 0:
            return out
    for i in range(window - 1, arr.size):
        win = arr[i + 1 - window : i + 1]
        if not np.all(np.isfinite(win)):
            continue
        mu = float(np.mean(win))
        sd = float(np.std(win, ddof=0))
        if sd > 0.0 and np.isfinite(sd):
            out[i] = (arr[i] - mu) / sd
    return out


def l2_impact(
    level_prices: np.ndarray,
    level_sizes: np.ndarray,
    order_qty: float,
) -> tuple[float, float, float, bool]:
    """Simulate L2 order-book sweep. Returns (vwap, filled_qty, slippage_bps, fully_filled)."""
    px = np.ascontiguousarray(level_prices, dtype=np.float64)
    sz = np.ascontiguousarray(level_sizes, dtype=np.float64)
    if px.size == 0 or px.size != sz.size or order_qty <= 0 or not np.isfinite(order_qty):
        raise ValueError("invalid L2 book or order_qty")
    if _cpp is not None:
        vwap = ctypes.c_double()
        filled = ctypes.c_double()
        slip = ctypes.c_double()
        rc = int(_cpp.delta_cpp_l2_impact(
            px.ctypes.data, sz.ctypes.data, px.size, float(order_qty),
            ctypes.byref(vwap), ctypes.byref(filled), ctypes.byref(slip),
        ))
        if rc < 0:
            raise ValueError("invalid non-finite or non-positive L2 level")
        return float(vwap.value), float(filled.value), float(slip.value), (rc == 0)
    remaining = float(order_qty)
    filled = 0.0
    notional = 0.0
    top_px = float(px[0])
    if not np.isfinite(top_px) or top_px <= 0:
        raise ValueError("invalid top-of-book price")
    for p, s in zip(px, sz):
        if not (np.isfinite(p) and np.isfinite(s)) or p <= 0 or s < 0:
            raise ValueError("invalid L2 level")
        take = min(remaining, float(s))
        filled += take
        notional += take * float(p)
        remaining -= take
        if remaining <= 0:
            break
    vwap = notional / filled if filled > 0 else float("nan")
    slip = abs(vwap - top_px) / top_px * 10000.0 if filled > 0 else float("nan")
    return vwap, filled, slip, (remaining <= 1e-12)


def risk_check(
    *,
    kill_active: bool,
    qty: float,
    ref_price: float,
    current_position: float,
    data_age_s: float,
    max_order_notional: float,
    max_abs_position: float,
    stale_ttl_s: float,
) -> int:
    """Sub-microsecond C++ pre-trade risk gate; returns 0 if approved, else bitmask."""
    if _cpp is not None:
        return int(_cpp.delta_cpp_risk_check(
            1 if kill_active else 0,
            float(qty), float(ref_price), float(current_position), float(data_age_s),
            float(max_order_notional), float(max_abs_position), float(stale_ttl_s),
        ))
    mask = 1 if kill_active else 0
    vals = (qty, ref_price, current_position, data_age_s, max_order_notional, max_abs_position, stale_ttl_s)
    if not all(np.isfinite(vals)) or qty == 0 or ref_price <= 0 or data_age_s < 0:
        return mask | 2
    if data_age_s > stale_ttl_s:
        mask |= 4
    if abs(qty) * ref_price > max_order_notional:
        mask |= 8
    if abs(current_position + qty) > max_abs_position:
        mask |= 16
    return mask


__all__ = [
    "available",
    "welford_stats",
    "rolling_zscore",
    "l2_impact",
    "risk_check",
]
