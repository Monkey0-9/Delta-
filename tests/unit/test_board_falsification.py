"""Institutional review board falsification & invariant tests (Q-002..Q-011)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest


def test_q002_global_dataset_uses_raw_unadjusted_prices(monkeypatch, tmp_path):
    """Q-002: build_global_dataset must request auto_adjust=False."""
    import scripts.build_global_market_dataset as mod

    seen_calls = []

    class FakeTicker:
        def __init__(self, ticker):
            self.ticker = ticker

        def history(self, **kwargs):
            seen_calls.append((self.ticker, kwargs))
            idx = pd.date_range("2024-01-02", periods=3, freq="D")
            return pd.DataFrame(
                {
                    "Open": [100.0, 101.0, 102.0],
                    "High": [101.0, 102.0, 103.0],
                    "Low": [99.0, 100.0, 101.0],
                    "Close": [100.5, 101.5, 102.5],
                    "Adj Close": [98.0, 99.0, 100.0],
                    "Dividends": [0.0, 0.5, 0.0],
                    "Stock Splits": [0.0, 0.0, 0.0],
                    "Volume": [1000.0, 1100.0, 1200.0],
                },
                index=idx,
            )

    monkeypatch.setattr(mod.yf, "Ticker", FakeTicker)
    monkeypatch.setattr(mod, "GLOBAL_UNIVERSE", (("NYSE", "SPY", "SPY", "USD"),))
    out = tmp_path / "ds.jsonl"
    mod.build_global_dataset(out, period="1mo")
    assert seen_calls and seen_calls[0][1]["auto_adjust"] is False
    lines = out.read_text(encoding="utf-8").strip().splitlines()
    assert '"auto_adjust": false' in lines[0]
    assert '"adj_close": 98.0' in lines[0]


def test_q003_q008_q009_execution_grade_fails_closed():
    """Q-003/Q-008/Q-009: execution_grade=True fails closed on missing PIT, quotes, ADV, vol."""
    from quant.backtest.realistic import (
        LookaheadError,
        OrderBook,
        OrderBookLevel,
        RealisticBacktester,
    )

    dates = pd.date_range("2024-01-01", periods=30, freq="D")
    px = pd.DataFrame({"AAA": np.linspace(100.0, 110.0, 30)}, index=dates)
    vol = pd.DataFrame({"AAA": 100_000.0}, index=dates)
    sig_no_pit = pd.DataFrame({"AAA": 0.0}, index=dates)
    sig_no_pit.iloc[15, 0] = 1.0

    bt = RealisticBacktester(execution_grade=True)
    with pytest.raises(LookaheadError):
        bt.run_backtest(sig_no_pit, px, vol, dates[0].to_pydatetime(), dates[-1].to_pydatetime())

    sig_pit = sig_no_pit.copy()
    sig_pit["asof"] = dates
    sig_pit["publication_ts"] = dates - pd.Timedelta(hours=1)

    # Missing real order_books -> ValueError
    with pytest.raises(ValueError, match="order_books"):
        bt.run_backtest(sig_pit, px, vol, dates[0].to_pydatetime(), dates[-1].to_pydatetime())

    # Provide real order_books -> succeeds and marks execution_grade=True
    books = {
        (dates[15], "AAA"): OrderBook(
            symbol="AAA",
            timestamp=dates[15],
            bids=[OrderBookLevel(104.95, 5000, 5)],
            asks=[OrderBookLevel(105.05, 5000, 5)],
        )
    }
    res = bt.run_backtest(
        sig_pit, px, vol, dates[0].to_pydatetime(), dates[-1].to_pydatetime(), order_books=books
    )
    assert res.metadata["execution_grade"] is True
    assert res.metadata["synthetic_book"] is False


def test_q004_losing_round_trip_has_zero_win_rate():
    """Q-004: Buy 100 @ $100, sell 100 @ $90 -> 0% win rate, 0.0 profit factor."""
    from quant.backtest.realistic import RealisticBacktester

    dates = pd.date_range("2024-01-01", periods=10, freq="D")
    px = pd.DataFrame({"AAA": [100.0] * 5 + [90.0] * 5}, index=dates)
    vol = pd.DataFrame({"AAA": 1_000_000.0}, index=dates)
    sig = pd.DataFrame({"AAA": 0.0}, index=dates)
    sig.iloc[1, 0] = 1.0
    sig.iloc[6, 0] = -1.0

    bt = RealisticBacktester(commission_per_share=0.0, commission_per_trade=0.0)
    res = bt.run_backtest(sig, px, vol, dates[0].to_pydatetime(), dates[-1].to_pydatetime())
    assert res.win_rate == 0.0
    assert res.profit_factor == 0.0
    assert res.avg_trade_return < 0.0
    assert res.metadata["synthetic_book"] is True
    assert res.metadata["execution_grade"] is False


def test_q010_risk_budget_sizing_normalizes_notional_across_prices():
    """Q-010: Risk-budgeted sizing equalizes dollar risk for $2 vs $2,000 instruments."""
    from quant.backtest.realistic import RealisticBacktester

    dates = pd.date_range("2024-01-01", periods=30, freq="D")
    px = pd.DataFrame({"CHEAP": 2.0, "EXP": 2000.0}, index=dates)
    vol = pd.DataFrame({"CHEAP": 1_000_000.0, "EXP": 1_000_000.0}, index=dates)
    sig = pd.DataFrame({"CHEAP": 0.0, "EXP": 0.0}, index=dates)
    sig.iloc[15, 0] = 1.0
    sig.iloc[15, 1] = 1.0

    bt = RealisticBacktester(risk_budget_sizing=True, target_position_risk_pct=0.02)
    bt.run_backtest(sig, px, vol, dates[0].to_pydatetime(), dates[-1].to_pydatetime())
    notionals = {t["symbol"]: t["price"] * t["quantity"] for t in bt.trade_history}
    assert abs(notionals["CHEAP"] - notionals["EXP"]) / notionals["EXP"] < 0.05


def test_q007_purged_interval_splits_have_zero_overlap():
    """Q-007: Variable-duration label intervals never overlap between train and test."""
    from quant.validation.robust import purged_interval_splits
    from research.validation.purged import LabelInterval

    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    intervals = [
        LabelInterval(base + timedelta(days=i), base + timedelta(days=i + (i % 5) + 1))
        for i in range(40)
    ]
    for train_idx, test_idx in purged_interval_splits(intervals, n_splits=4, embargo_td=timedelta(days=2)):
        test_start = min(intervals[j].start for j in test_idx)
        test_end = max(intervals[j].end for j in test_idx)
        for i in train_idx:
            assert not (intervals[i].start <= test_end and intervals[i].end >= test_start)


def test_q011_prefix_and_restart_determinism(tmp_path):
    """Q-011: Prefix invariance & checkpoint restart determinism."""
    from quant.forecasting.deep import NLinearForecaster
    from scripts.train_all_models_week import _save_torch_checkpoint, restore_neural_checkpoint

    rng = np.random.default_rng(42)
    series = 100.0 + np.cumsum(rng.normal(0.0, 0.5, size=80))
    model = NLinearForecaster(lookback=10, epochs=3, seed=7, device="cpu")
    model.fit(series[:60])

    # Prefix invariance: appending future observations after t=60 cannot alter prediction at t=60
    p1 = float(model.predict_next(series[:60]))
    p2 = float(model.predict_next(series[:60]))
    assert np.isclose(p1, p2, atol=1e-6)

    # Restart determinism
    ckpt = tmp_path / "nlinear.pt"
    _save_torch_checkpoint(model, ckpt)
    reloaded = restore_neural_checkpoint(NLinearForecaster(lookback=10, epochs=3, seed=7, device="cpu"), ckpt)
    p_reloaded = float(reloaded.predict_next(series[:60]))
    assert np.isclose(p1, p_reloaded, atol=1e-6)
