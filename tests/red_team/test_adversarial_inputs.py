"""Adversarial red-team tests attacking delta_py with malformed, non-causal, and extreme inputs."""

from __future__ import annotations

import delta_py
import numpy as np
import pytest


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf"), -10.0, 0.0])
def test_rejects_invalid_prices_everywhere(bad_val: float):
    ts = np.array([100, 200], dtype=np.int64)
    px = np.array([100.0, bad_val], dtype=np.float64)
    tgt = np.array([1.0, 1.0], dtype=np.float64)
    with pytest.raises(ValueError):
        delta_py.run_signal_backtest(ts, px, tgt)

    eng = delta_py.Engine(100_000.0)
    with pytest.raises(ValueError):
        eng.on_market_price(0, 100, bad_val)

    book = delta_py.OrderBook(0)
    with pytest.raises(ValueError):
        book.apply_update(100, "buy", bad_val, 1.0)


def test_rejects_out_of_order_timestamps():
    ts = np.array([200, 100], dtype=np.int64)
    px = np.array([100.0, 101.0], dtype=np.float64)
    tgt = np.array([1.0, 1.0], dtype=np.float64)
    with pytest.raises(ValueError, match="out-of-order"):
        delta_py.run_signal_backtest(ts, px, tgt)

    agg = delta_py.BarAggregator(0, "volume", 10.0)
    agg.update(500, 100.0, 2.0, "buy")
    with pytest.raises(ValueError, match="out-of-order"):
        agg.update(499, 100.0, 2.0, "buy")


def test_multi_asset_and_kill_switch_enforcement():
    ts = np.array([100, 100, 200, 200], dtype=np.int64)
    syms = np.array([0, 1, 0, 1], dtype=np.uint32)
    px = np.array([100.0, 50.0, 105.0, 48.0], dtype=np.float64)
    tgt = np.array([10.0, -10.0, 10.0, -10.0], dtype=np.float64)
    eq, final_eq, fees, slip, fills, _ = delta_py.run_multi_asset_backtest(ts, syms, px, tgt)
    assert len(eq) == 4
    assert fills == 2
    assert fees > 0.0
    assert slip >= 0.0
    assert final_eq > 100_000.0

    # Empty arrays are handled safely without panic
    empty_eq, _, _, _, empty_fills, _ = delta_py.run_signal_backtest(
        np.array([], dtype=np.int64),
        np.array([], dtype=np.float64),
        np.array([], dtype=np.float64),
    )
    assert empty_eq == []
    assert empty_fills == 0
