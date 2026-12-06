"""Institutional throughput, multi-asset, and latency percentile benchmarks for delta_py."""

from __future__ import annotations

import time

import delta_py
import numpy as np
from delta.data import generate_synthetic_ohlcv
from delta.strategy import SmaCrossoverStrategy


def test_rust_engine_throughput_and_latency_percentiles():
    n_bars = 100_000
    mkt = generate_synthetic_ohlcv(n_bars=n_bars, seed=314)
    targets = SmaCrossoverStrategy(fast_window=10, slow_window=30, target_qty=50.0).generate_target_positions(
        mkt.closes
    )

    # 1. Single-symbol zero-copy batch throughput (100k bars)
    t0 = time.perf_counter()
    rs_res = delta_py.run_signal_backtest(mkt.timestamps_ns, mkt.closes, targets)
    single_dt = time.perf_counter() - t0
    assert len(rs_res[0]) == n_bars
    assert single_dt < 1.0

    # 2. 10-symbol multi-asset batch throughput (100k events)
    sym_ids = np.ascontiguousarray(np.arange(n_bars, dtype=np.uint32) % 10, dtype=np.uint32)
    t1 = time.perf_counter()
    multi_res = delta_py.run_multi_asset_backtest(mkt.timestamps_ns, sym_ids, mkt.closes, targets)
    multi_dt = time.perf_counter() - t1
    assert len(multi_res[0]) == n_bars
    assert multi_dt < 1.0

    # 3. Streaming tick-to-order latency percentiles (2,000 samples)
    eng = delta_py.Engine(1_000_000.0)
    lat_ns: list[int] = []
    for i in range(2_000):
        ts = int(mkt.timestamps_ns[i])
        px = float(mkt.closes[i])
        s_t0 = time.perf_counter_ns()
        eng.on_market_price(0, ts, px)
        if i % 10 == 0:
            eng.submit_market_order(i + 1, 0, ts, "buy" if (i // 10) % 2 == 0 else "sell", 1.0)
        lat_ns.append(time.perf_counter_ns() - s_t0)

    arr_ns = np.asarray(lat_ns, dtype=np.float64)
    p50, p95, p99, p999 = np.percentile(arr_ns, [50, 95, 99, 99.9])
    print(
        f"\n[PERF 100k] single={single_dt*1000:.2f}ms ({n_bars/single_dt:,.0f} ev/s) | "
        f"10-sym={multi_dt*1000:.2f}ms ({n_bars/multi_dt:,.0f} ev/s) | "
        f"lat(ns) p50={p50:.0f} p95={p95:.0f} p99={p99:.0f} p99.9={p999:.0f}"
    )
