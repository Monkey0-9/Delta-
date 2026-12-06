"""Unit tests for python/delta layered modules (config, data, strategy, execution, analytics, cli)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from delta.analytics import compute_performance_metrics
from delta.cli import app
from delta.config import BrokerSecrets, EngineConfig, StrategyConfig
from delta.data import generate_synthetic_ohlcv, validate_ohlcv_frame
from delta.execution import (
    ClientOrderIdGenerator,
    OrderIntent,
    PaperBrokerAdapter,
    reconcile_positions,
)
from delta.strategy import MomentumRsiStrategy, SmaCrossoverStrategy
from typer.testing import CliRunner


def test_config_rejects_invalid_windows_and_loads_env(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="fast_window"):
        StrategyConfig(fast_window=20, slow_window=10)

    env_file = tmp_path / ".env"
    env_file.write_text("DELTA_BROKER_API_KEY=test-key-123\n", encoding="utf-8")
    monkeypatch.delenv("DELTA_BROKER_API_KEY", raising=False)
    secrets = BrokerSecrets.from_env(env_file)
    assert secrets.api_key == "test-key-123"
    assert secrets.api_secret is None


def test_data_validation_rejects_nan_and_negative_prices():
    df = pd.DataFrame(
        {
            "timestamp_ns": [100, 200],
            "open": [10.0, float("nan")],
            "high": [11.0, 12.0],
            "low": [9.0, 9.5],
            "close": [10.5, 11.0],
            "volume": [100.0, 200.0],
        }
    )
    with pytest.raises(ValueError, match="NaN or Inf"):
        validate_ohlcv_frame(df)

    df_neg = df.copy()
    df_neg["open"] = [10.0, -1.0]
    with pytest.raises(ValueError, match="non-positive"):
        validate_ohlcv_frame(df_neg)


def test_paper_broker_idempotency_kill_switch_and_reconcile():
    cfg = EngineConfig(initial_cash=100_000.0, fee_bps=5, slippage_bps=2)
    broker = PaperBrokerAdapter(cfg)
    broker.on_market_price(0, 1_000_000_000, 100.0)

    id_gen = ClientOrderIdGenerator("unit")
    oid = id_gen.next_id("SPY", 1_000_000_000, "buy", 10.0)
    fill = broker.submit_market_order(
        oid,
        OrderIntent(symbol="SPY", symbol_id=0, ts_ns=1_000_000_000, side="buy", qty=10.0),
    )
    assert fill is not None
    assert broker.position_qty(0) == pytest.approx(10.0)

    with pytest.raises(ValueError, match="duplicate client_order_id"):
        broker.submit_market_order(
            oid,
            OrderIntent(symbol="SPY", symbol_id=0, ts_ns=1_000_000_001, side="buy", qty=1.0),
        )

    broker.trigger_kill_switch("unit halt")
    assert broker.is_halted()
    oid2 = id_gen.next_id("SPY", 1_000_000_002, "buy", 1.0)
    with pytest.raises(ValueError, match="pre-trade risk rejected"):
        broker.submit_market_order(
            oid2,
            OrderIntent(symbol="SPY", symbol_id=0, ts_ns=1_000_000_002, side="buy", qty=1.0),
        )

    breaks = reconcile_positions({0: 10.0}, {0: 10.0}, {0: 9.0})
    assert breaks == {0: (10.0, 10.0, 9.0)}


def test_strategies_and_analytics_and_cli(tmp_path):
    mkt = generate_synthetic_ohlcv(n_bars=120, seed=7)
    sma_targets = SmaCrossoverStrategy(5, 15, 50.0).generate_target_positions(mkt.closes)
    rsi_targets = MomentumRsiStrategy(14, 50.0).generate_target_positions(mkt.closes)
    assert sma_targets.shape == (120,)
    assert rsi_targets.shape == (120,)

    eq = np.linspace(100_000.0, 110_000.0, 50)
    metrics = compute_performance_metrics(eq, total_fees=10.0, total_slippage=5.0, fill_count=3)
    assert metrics.total_return == pytest.approx(0.10)
    assert metrics.max_drawdown == pytest.approx(0.0)

    csv_path = tmp_path / "sample.csv"
    pd.DataFrame(
        {
            "timestamp_ns": mkt.timestamps_ns,
            "open": mkt.opens,
            "high": mkt.highs,
            "low": mkt.lows,
            "close": mkt.closes,
            "volume": mkt.volumes,
        }
    ).to_csv(csv_path, index=False)

    runner = CliRunner()
    res_val = runner.invoke(app, ["validate", str(csv_path)])
    assert res_val.exit_code == 0, res_val.output
    res_bt = runner.invoke(app, ["backtest", "--data", str(csv_path)])
    assert res_bt.exit_code == 0, res_bt.output
    res_paper = runner.invoke(app, ["paper", "--bars", "80"])
    assert res_paper.exit_code == 0, res_paper.output


def test_replay_runner_atomic_journal_and_live_safety_gate(tmp_path):
    from delta.execution.replay import ExecutionJournal, run_replay, verify_live_safety_gate

    mkt = generate_synthetic_ohlcv(n_bars=100, seed=11)
    cfg = EngineConfig(initial_cash=100_000.0, mode="paper")
    strat = SmaCrossoverStrategy(5, 15, 25.0)
    jpath = tmp_path / "journal.json"

    broker, journal = run_replay(mkt, strat, cfg, journal_path=jpath)
    assert jpath.exists()
    reloaded = ExecutionJournal.load(jpath)
    assert reloaded.last_ts_ns == int(mkt.timestamps_ns[-1])
    assert reloaded.cash == pytest.approx(broker.cash())

    # Live gate refuses paper mode
    with pytest.raises(RuntimeError, match="mode is 'paper'"):
        verify_live_safety_gate(cfg, BrokerSecrets(), broker, {0: broker.position_qty(0)}, reloaded.positions)

    # Live gate refuses missing API secrets
    live_cfg = EngineConfig(initial_cash=100_000.0, mode="live")
    with pytest.raises(PermissionError, match="missing DELTA_BROKER_API_KEY"):
        verify_live_safety_gate(live_cfg, BrokerSecrets(), broker, {0: broker.position_qty(0)}, reloaded.positions)

    # Live gate passes when secrets + reconciliation are clean
    verify_live_safety_gate(
        live_cfg,
        BrokerSecrets(api_key="k", api_secret="s"),
        broker,
        {0: broker.position_qty(0)},
        reloaded.positions,
    )


def test_core_paths_and_new_rust_kernels(monkeypatch, tmp_path):
    import delta_py

    from core.paths import delta_home, delta_path

    monkeypatch.setenv("DELTA_HOME", str(tmp_path / "custom_delta"))
    assert delta_home() == tmp_path / "custom_delta"
    assert delta_path("sessions", "s1.json") == tmp_path / "custom_delta" / "sessions" / "s1.json"

    px = np.array([100.0, 102.0, 101.0, 105.0, 108.0], dtype=np.float64)
    ema = delta_py.compute_ema_batch(px, 3)
    z = delta_py.compute_zscore_batch(px, 3)
    assert len(ema) == 5 and ema[-1] > 103.0
    assert np.isnan(z[0]) and np.isnan(z[1]) and np.isfinite(z[4])

    book = delta_py.OrderBook(0)
    book.apply_update(10, "buy", 100.0, 5.0)
    book.apply_update(11, "buy", 101.0, 3.0)
    assert book.best_bid() == pytest.approx((101.0, 3.0))
    book.apply_update(12, "buy", 101.0, 0.0)
    assert book.best_bid() == pytest.approx((100.0, 5.0))

    eng = delta_py.Engine(100_000.0, fee_bps=0, slippage_bps=0)
    eng.on_market_price(0, 100, 100.0)
    eng.submit_market_order(1, 0, 101, "buy", 10.0)
    eng.on_market_price(0, 200, 110.0)
    assert eng.gross_exposure() == pytest.approx(1_100.0)
    assert eng.net_exposure() == pytest.approx(1_100.0)
    assert eng.unrealized_pnl() == pytest.approx(100.0)
