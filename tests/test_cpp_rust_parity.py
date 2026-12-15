"""Cross-language parity and numerical safety tests across Rust, C++20, and Python."""
from __future__ import annotations

import math
import numpy as np
import pytest

from native import accel as rust_accel
from native import cpp_accel


def test_cpp_library_is_loaded():
    assert cpp_accel.available() is True


def test_rust_and_cpp_resist_catastrophic_cancellation():
    base = 1e9
    x = np.array([base + 1.0, base + 2.0, base + 3.0, base + 4.0], dtype=np.float64)
    expected_std = math.sqrt(2.0 / 3.0)

    # Rust sliding window std
    m, s = rust_accel.roll_mean_std(x, 3)
    assert np.isnan(m[0]) and np.isnan(m[1])
    assert abs(s[2] - expected_std) < 1e-10
    assert abs(s[3] - expected_std) < 1e-10

    # C++ Welford population std
    mu, sd = cpp_accel.welford_stats(x)
    assert abs(mu - (base + 2.5)) < 1e-6
    assert abs(sd - math.sqrt(1.25)) < 1e-10

    # C++ rolling z-score matches hand calculation
    z = cpp_accel.rolling_zscore(x, 3)
    assert np.isnan(z[0]) and np.isnan(z[1])
    assert abs(z[2] - (1.0 / expected_std)) < 1e-10


def test_nan_and_inf_never_silently_zeroed():
    with pytest.raises(ValueError):
        cpp_accel.welford_stats(np.array([1.0, np.nan, 3.0]))
    with pytest.raises(ValueError):
        rust_accel.simplex_cap(np.array([0.5, np.nan, 0.5]), 0.6)
    with pytest.raises(ValueError):
        rust_accel.simplex_cap(np.array([0.5, -0.1, 0.6]), 0.6)

    # Rust spearman_ic returns NaN on NaN input
    ic = rust_accel.spearman_ic(
        np.array([1.0, np.nan, 3.0, 4.0]),
        np.array([1.0, 2.0, 3.0, 4.0]),
    )
    assert math.isnan(ic)


def test_cpp_l2_impact_and_risk_gate():
    px = np.array([100.0, 100.5, 101.0], dtype=np.float64)
    sz = np.array([50.0, 50.0, 100.0], dtype=np.float64)
    vwap, filled, slip, full = cpp_accel.l2_impact(px, sz, 100.0)
    assert full is True
    assert abs(filled - 100.0) < 1e-12
    assert abs(vwap - 100.25) < 1e-12
    assert abs(slip - 25.0) < 1e-9

    assert cpp_accel.risk_check(
        kill_active=False, qty=10.0, ref_price=100.0, current_position=0.0,
        data_age_s=0.5, max_order_notional=5000.0, max_abs_position=100.0, stale_ttl_s=5.0,
    ) == 0
    assert (cpp_accel.risk_check(
        kill_active=True, qty=10.0, ref_price=100.0, current_position=0.0,
        data_age_s=0.5, max_order_notional=5000.0, max_abs_position=100.0, stale_ttl_s=5.0,
    ) & 1) != 0
    assert (cpp_accel.risk_check(
        kill_active=False, qty=float("nan"), ref_price=100.0, current_position=0.0,
        data_age_s=0.5, max_order_notional=5000.0, max_abs_position=100.0, stale_ttl_s=5.0,
    ) & 2) != 0
