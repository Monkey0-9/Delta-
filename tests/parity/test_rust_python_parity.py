"""Determinism, causality (no look-ahead), and Rust-vs-Python numerical parity tests."""

from __future__ import annotations

import delta_py
import numpy as np
import pytest
from delta.config import EngineConfig
from delta.data import generate_synthetic_ohlcv
from delta.execution import ClientOrderIdGenerator, OrderIntent, PaperBrokerAdapter
from delta.strategy import SmaCrossoverStrategy


def _python_reference_backtest(
    closes: np.ndarray,
    targets: np.ndarray,
    initial_cash: float,
    fee_bps: int,
    slippage_bps: int,
) -> tuple[list[float], float, float, float, int]:
    """Pure-Python reference loop for parity verification against Rust delta_py."""
    cash = initial_cash
    pos = 0.0
    total_fees = 0.0
    total_slip = 0.0
    fills = 0
    eq_curve: list[float] = []

    for px, tgt in zip(closes.tolist(), targets.tolist()):
        delta = tgt - pos
        if abs(delta) > 1e-9:
            side = 1.0 if delta > 0 else -1.0
            qty = abs(delta)
            slip_px = px * (slippage_bps / 10_000.0)
            fill_px = px + slip_px if side > 0 else max(1e-8, px - slip_px)
            notional = fill_px * qty
            fee = notional * (fee_bps / 10_000.0)
            if side > 0:
                cash -= notional + fee
            else:
                cash += notional - fee
            pos += delta
            total_fees += fee
            total_slip += slip_px * qty
            fills += 1
        eq_curve.append(cash + pos * px)

    return eq_curve, eq_curve[-1], total_fees, total_slip, fills


def test_rust_vs_python_reference_parity():
    mkt = generate_synthetic_ohlcv(n_bars=300, seed=123)
    strat = SmaCrossoverStrategy(fast_window=8, slow_window=21, target_qty=50.0)
    targets = strat.generate_target_positions(mkt.closes)

    py_eq, py_final, py_fees, py_slip, py_fills = _python_reference_backtest(
        mkt.closes, targets, initial_cash=100_000.0, fee_bps=5, slippage_bps=2
    )
    rs_eq, rs_final, rs_fees, rs_slip, rs_fills, _ = delta_py.run_signal_backtest(
        mkt.timestamps_ns.tolist(),
        mkt.closes.tolist(),
        targets.tolist(),
        initial_cash=100_000.0,
        fee_bps=5,
        slippage_bps=2,
    )

    assert rs_fills == py_fills
    assert rs_final == pytest.approx(py_final, rel=1e-7, abs=1e-4)
    assert rs_fees == pytest.approx(py_fees, rel=1e-6, abs=1e-4)
    assert rs_slip == pytest.approx(py_slip, rel=1e-6, abs=1e-4)
    np.testing.assert_allclose(rs_eq, py_eq, rtol=1e-7, atol=1e-4)


def test_batch_vs_streaming_paper_broker_exact_parity():
    mkt = generate_synthetic_ohlcv(n_bars=200, seed=99)
    targets = SmaCrossoverStrategy(fast_window=5, slow_window=15, target_qty=25.0).generate_target_positions(
        mkt.closes
    )

    rs_eq, rs_final, _, _, rs_fills, rs_dd = delta_py.run_signal_backtest(
        mkt.timestamps_ns.tolist(),
        mkt.closes.tolist(),
        targets.tolist(),
        initial_cash=100_000.0,
        fee_bps=5,
        slippage_bps=2,
    )

    broker = PaperBrokerAdapter(EngineConfig(initial_cash=100_000.0, fee_bps=5, slippage_bps=2))
    id_gen = ClientOrderIdGenerator("parity")
    stream_eq: list[float] = []
    stream_fills = 0

    for i in range(len(mkt)):
        ts = int(mkt.timestamps_ns[i])
        px = float(mkt.closes[i])
        broker.on_market_price(0, ts, px)
        delta = float(targets[i]) - broker.position_qty(0)
        if abs(delta) > 1e-8:
            side = "buy" if delta > 0 else "sell"
            oid = id_gen.next_id("SPY", ts, side, abs(delta))
            if broker.submit_market_order(
                oid, OrderIntent(symbol="SPY", symbol_id=0, ts_ns=ts, side=side, qty=abs(delta))
            ):
                stream_fills += 1
        stream_eq.append(broker.equity())

    assert stream_fills == rs_fills
    assert broker.equity() == pytest.approx(rs_final, abs=1e-9)
    assert broker.drawdown_bps() <= rs_dd
    np.testing.assert_array_equal(np.asarray(stream_eq), np.asarray(rs_eq))


def test_strict_causality_no_lookahead_and_determinism():
    mkt = generate_synthetic_ohlcv(n_bars=250, seed=55)
    strat = SmaCrossoverStrategy(fast_window=10, slow_window=25, target_qty=40.0)

    cutoff = 150
    perturbed_closes = mkt.closes.copy()
    perturbed_closes[cutoff + 1 :] *= 2.5

    t1 = strat.generate_target_positions(mkt.closes)
    t2 = strat.generate_target_positions(perturbed_closes)
    np.testing.assert_array_equal(t1[: cutoff + 1], t2[: cutoff + 1])

    res1 = delta_py.run_signal_backtest(mkt.timestamps_ns.tolist(), mkt.closes.tolist(), t1.tolist())
    res2 = delta_py.run_signal_backtest(mkt.timestamps_ns.tolist(), mkt.closes.tolist(), t1.tolist())
    assert res1 == res2
