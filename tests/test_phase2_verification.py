"""Phase II regression tests for AlphaNeutralizer, RealisticBacktester, and CLI parity."""
from __future__ import annotations

import json
import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from apps.cli.main import app
from quant.alpha.neutralization import (
    AlphaNeutralizer,
    NeutralizationConfig,
    NeutralizationType,
)
from quant.backtest.realistic import RealisticBacktester, StatisticalValidator


def test_alpha_neutralizer_preserves_nan_and_handles_zero_norm_factor():
    neutralizer = AlphaNeutralizer(
        NeutralizationConfig(
            neutralization_types=[
                NeutralizationType.BETA,
                NeutralizationType.VOLATILITY,
                NeutralizationType.SIZE,
                NeutralizationType.FACTOR,
            ],
            min_observations=3,
            standardize=False,
        )
    )
    idx = ["A", "B", "C", "D", "E"]
    alpha = pd.Series([0.2, 0.5, -0.1, 0.8, 0.4], index=idx)
    factors = pd.DataFrame(
        {
            "beta": [1.0, np.nan, 1.2, 0.8, 1.1],
            "volatility": [0.2, 0.3, np.nan, 0.25, 0.22],
            "size": [10.0, 11.0, 12.0, np.nan, 13.0],
            "zero_factor": [0.0, 0.0, 0.0, 0.0, 0.0],
        },
        index=idx,
    )

    out_beta = neutralizer._neutralize_beta(alpha, factors)
    assert np.isnan(out_beta.loc["B"])
    assert np.isfinite(out_beta.drop("B")).all()

    out_factors = neutralizer._neutralize_factors(alpha, factors[["beta", "volatility"]])
    assert out_factors.isna().sum() == 2
    assert np.isfinite(out_factors.drop(["B", "C"])).all()

    out_resid = neutralizer._residualize(alpha, factors[["beta", "volatility"]])
    assert out_resid.isna().sum() == 2

    out_orth = neutralizer._orthogonalize(alpha, factors[["zero_factor"]])
    assert np.allclose(out_orth.values, alpha.values)


def test_white_reality_check_and_backtest_ic_alignment():
    dates = pd.date_range("2025-01-01", periods=30, freq="D")
    rng = np.random.default_rng(42)
    bench = pd.Series(rng.normal(0.001, 0.01, len(dates)), index=dates)
    same = bench.copy()
    dominant = bench + 0.02

    p_same = StatisticalValidator.white_reality_check(same, bench, n_permutations=200)
    p_dom = StatisticalValidator.white_reality_check(dominant, bench, n_permutations=200)
    assert p_same > 0.25
    assert p_dom < 0.05

    prices = pd.DataFrame({"AAPL": np.linspace(100.0, 115.0, len(dates))}, index=dates)
    volumes = pd.DataFrame({"AAPL": np.full(len(dates), 1_000_000.0)}, index=dates)
    signals = pd.DataFrame({"AAPL": np.full(len(dates), 0.5), "signal": np.linspace(-1.0, 1.0, len(dates))}, index=dates)
    bt = RealisticBacktester(initial_capital=100_000.0)
    res = bt.run_backtest(
        signals=signals,
        price_data=prices,
        volume_data=volumes,
        start_date=dates[0].to_pydatetime(),
        end_date=dates[-1].to_pydatetime(),
    )
    assert np.isfinite(res.information_coefficient)


def test_cli_plugin_persistence_and_acp_jsonrpc(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_HOME", str(tmp_path))
    runner = CliRunner()

    plugin_file = tmp_path / "my_alpha.py"
    plugin_file.write_text("ALPHA_ID = 'test'\n", encoding="utf-8")

    res_missing = runner.invoke(app, ["plugin", "add", "nonexistent_delta_plugin_xyz"])
    assert res_missing.exit_code == 1

    res_add = runner.invoke(app, ["plugin", "add", str(plugin_file)])
    assert res_add.exit_code == 0
    reg = json.loads((tmp_path / "plugins" / "registry.json").read_text(encoding="utf-8"))
    assert "my_alpha.py" in reg

    res_list = runner.invoke(app, ["plugin", "list"])
    assert res_list.exit_code == 0
    assert "my_alpha.py" in res_list.stdout

    res_check = runner.invoke(app, ["plugin", "check"])
    assert res_check.exit_code == 0

    res_rm = runner.invoke(app, ["plugin", "remove", "my_alpha.py"])
    assert res_rm.exit_code == 0
    reg_after = json.loads((tmp_path / "plugins" / "registry.json").read_text(encoding="utf-8"))
    assert "my_alpha.py" not in reg_after

    res_tcp = runner.invoke(app, ["acp", "--no-stdio"])
    assert res_tcp.exit_code == 1

    rpc_in = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "get_state", "params": {}}) + "\n"
    res_stdio = runner.invoke(app, ["acp", "--stdio"], input=rpc_in)
    assert res_stdio.exit_code == 0
    assert '"id": 7' in res_stdio.stdout


def test_order_gateway_concurrent_idempotency_and_native_matcher_integrity():
    import threading
    from decimal import Decimal
    from uuid import uuid4
    from core.domain.order import Order, OrderSide
    from core.oms.gateway import OrderGateway
    from native.lob import NativeMatcher, available
    from risk.firewall.firewall import RiskFirewall
    from risk.kill_switch.kill_switch import KillSwitchBoard

    # 1. Duplicate idempotency storm under 8 concurrent threads must approve once
    board = KillSwitchBoard()
    fw = RiskFirewall(kill_switch=board)
    gw = OrderGateway(firewall=fw)
    inst_id = uuid4()
    shared_key = f"PHASE2-SHARED-{uuid4().hex[:8]}"
    approvals = []
    errors = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def storm():
        barrier.wait()
        o = Order(
            instrument_id=inst_id,
            side=OrderSide.BUY,
            quantity=Decimal("1"),
            idempotency_key=shared_key,
        )
        try:
            dec = gw.submit(
                o,
                ref_price=Decimal("100"),
                current_position=Decimal("0"),
                data_age_s=0.5,
                authorized=True,
                price_source="real",
                actor="phase2-test",
                role="risk_officer",
            )
            with lock:
                approvals.append(dec.approved)
        except Exception as exc:
            with lock:
                errors.append(str(exc))

    threads = [threading.Thread(target=storm) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert sum(approvals) == 1

    # 2. NativeMatcher price-time matching & top-of-book conservation
    if available():
        m = NativeMatcher()
        m.add("B1", "buy", 100.0, 10.0)
        m.add("B2", "buy", 99.5, 10.0)
        fills = m.add("S1", "sell", 100.0, 7.0)
        assert len(fills) == 1
        assert fills[0].quantity == Decimal("7")
        bid, ask = m.top()
        assert bid == (Decimal("100"), Decimal("3"))
        assert ask is None


def test_alpaca_adapter_normalizes_v2_base_url():
    from delta_os.brokers import AlpacaAdapter

    ad = AlpacaAdapter("key", "sec", "https://paper-api.alpaca.markets/v2")
    assert ad.base_url == "https://paper-api.alpaca.markets"


