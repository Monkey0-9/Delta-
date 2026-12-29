"""Tests and empirical falsification for GP Alpha Discovery (research/gp_alpha.py)."""
from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd

from core.domain.canonical import ResearchGrade
from research.alpha_contract import AlphaRegistry
from research.gp_alpha import (
    AlphaPanel,
    GPAlphaConfig,
    GPNode,
    discover_and_audit_gp_alpha,
    evaluate_ast,
    to_alpha_contract,
)
from research.real_loop import market_data as M


def _make_random_panel(n_days: int = 360, n_syms: int = 8) -> AlphaPanel:
    end = datetime(2025, 12, 31, tzinfo=timezone.utc)
    bars = {
        f"SYM{i}": M.synthetic_bars(f"GP_NOISE_{i}", days=n_days, seed_salt=f"gp{i}", end=end)
        for i in range(n_syms)
    }
    return AlphaPanel.from_bars(bars, horizon=5)


def _ar1_panel(rng: np.random.Generator, T: int, S: int, rho: float = 0.85) -> np.ndarray:
    x = np.zeros((T, S), dtype=np.float64)
    scale = float(np.sqrt(1.0 - rho * rho))
    x[0] = rng.normal(0.0, 1.0, size=S)
    for t in range(1, T):
        x[t] = rho * x[t - 1] + scale * rng.normal(0.0, 1.0, size=S)
    return x


def _make_nonlinear_alpha_panel(T: int = 420, S: int = 12, seed: int = 123) -> AlphaPanel:
    """Multi-asset panel with a true non-linear interaction signal:
    y_{t,i} = 0.014 * tanh(f_a * f_b) + noise, where marginal linear correlations of f_a, f_b with y are ~0.
    """
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2023-01-02", periods=T, freq="B", tz="UTC")
    syms = tuple(f"AST{i}" for i in range(S))

    f_a = _ar1_panel(rng, T, S, rho=0.85)
    f_b = _ar1_panel(rng, T, S, rho=0.85)
    f_c = _ar1_panel(rng, T, S, rho=0.85)
    f_d = _ar1_panel(rng, T, S, rho=0.85)

    # True non-linear cross-term alpha: f_a * f_b (zero linear correlation with f_a or f_b alone)
    eps = rng.normal(0.0, 0.015, size=(T, S))
    fwd = 0.014 * np.tanh(f_a * f_b) + eps

    return AlphaPanel(
        features={"mom_20d": f_a, "mr_z_10d": f_b, "vol_20d": f_c, "rsi_14d": f_d},
        forward_returns=fwd,
        symbols=syms,
        dates=dates,
        horizon=5,
        dataset_hash="nonlinear-planted-v1",
        warmup=20,
    )


def test_gp_ast_causality_no_future_leakage() -> None:
    panel = _make_nonlinear_alpha_panel(T=120, S=4, seed=9)
    tree = GPNode(
        op="ts_z_20",
        left=GPNode(op="mul", left=GPNode(op="feat", feature="mom_20d"), right=GPNode(op="feat", feature="mr_z_10d")),
    )
    sig_orig = evaluate_ast(tree, panel.features)

    # Corrupt future rows t >= 80 dramatically
    mod_feats = {k: v.copy() for k, v in panel.features.items()}
    for k in mod_feats:
        mod_feats[k][80:, :] = 999.0
    sig_mod = evaluate_ast(tree, mod_feats)

    np.testing.assert_allclose(sig_orig[:80], sig_mod[:80], atol=1e-12)


def test_gp_is_deterministic() -> None:
    panel = _make_nonlinear_alpha_panel(T=280, S=8, seed=7)
    cfg = GPAlphaConfig(population_size=24, generations=5, seed=17)
    r1 = discover_and_audit_gp_alpha(panel, cfg)
    r2 = discover_and_audit_gp_alpha(panel, cfg)
    assert r1.best_formula == r2.best_formula
    assert r1.total_trials_evaluated == r2.total_trials_evaluated
    assert r1.dsr == r2.dsr
    assert r1.oos_net_sharpe == r2.oos_net_sharpe
    assert r1.accepted == r2.accepted


def test_gp_rejects_pure_noise_synthetic_bars() -> None:
    """Anti-blindness gate: GP MUST NOT promote noise/GBM bars."""
    panel = _make_random_panel(n_days=360, n_syms=8)
    cfg = GPAlphaConfig(population_size=30, generations=6, seed=42)
    report = discover_and_audit_gp_alpha(panel, cfg)

    assert report.total_trials_evaluated >= 30
    assert report.accepted is False
    assert len(report.rejection_reasons) >= 1


def test_gp_discovers_and_accepts_genuine_nonlinear_alpha() -> None:
    """When genuine non-linear structure exists that linear baseline misses,
    GP should recover it, beat the linear baseline OOS, and pass DSR + PBO + SVD orthogonalization.
    """
    panel = _make_nonlinear_alpha_panel(T=480, S=14, seed=2025)
    cfg = GPAlphaConfig(
        population_size=40,
        generations=8,
        max_depth=3,
        max_nodes=10,
        min_dsr=0.75,
        max_pbo=0.50,
        seed=11,
    )
    report = discover_and_audit_gp_alpha(panel, cfg)

    assert report.accepted is True, f"rejected unexpectedly: {report.rejection_reasons}"
    assert report.beats_baseline is True
    assert report.oos_ic > 0.05
    assert report.oos_net_sharpe > report.baseline_oos_net_sharpe
    assert report.dsr >= 0.75
    assert report.pbo is not None and report.pbo <= 0.50
    assert report.orth_residual_ratio >= 0.25
    assert report.orth_residual_oos_ic > 0.02

    # Verify AlphaRegistry accepts promotion cleanly
    contract = to_alpha_contract(report, "ALPHA-GP-00001", panel.symbols)
    reg = AlphaRegistry()
    reg.register(contract)
    promoted = reg.promote("ALPHA-GP-00001", ResearchGrade.OOS_VALIDATED)
    assert promoted.grade == ResearchGrade.OOS_VALIDATED
    assert contract.metadata.n_trials == report.total_trials_evaluated


def test_gp_rejects_redundant_linear_clone() -> None:
    """When forward returns are purely driven by an existing linear feature,
    GP adds no orthogonal/incremental value over the linear baseline and must reject.
    """
    rng = np.random.default_rng(77)
    T, S = 360, 10
    dates = pd.date_range("2023-01-02", periods=T, freq="B", tz="UTC")
    syms = tuple(f"LIN{i}" for i in range(S))
    f_a = _ar1_panel(rng, T, S, rho=0.85)
    f_b = _ar1_panel(rng, T, S, rho=0.85)
    fwd = 0.015 * f_a + rng.normal(0.0, 0.015, size=(T, S))
    panel = AlphaPanel(
        features={"mom_20d": f_a, "vol_20d": f_b},
        forward_returns=fwd,
        symbols=syms,
        dates=dates,
        horizon=5,
        dataset_hash="linear-only-v1",
        warmup=20,
    )
    report = discover_and_audit_gp_alpha(
        panel,
        GPAlphaConfig(population_size=24, generations=5, seed=3),
    )
    assert report.accepted is False
    assert any(
        "redundant" in r or "does_not_beat_linear_baseline" in r
        for r in report.rejection_reasons
    ), f"expected redundancy/baseline rejection, got {report.rejection_reasons}"


def test_run_gp_discovery_and_research_agent_integration(monkeypatch) -> None:
    import uuid
    import pytest
    from research.gp_alpha import GPAlphaConfig, run_gp_discovery
    from research.real_loop.market_data import MarketDataUnavailable
    from research.real_loop.research_agent import ResearchAgent

    # 1. Fail-closed in LIVE mode when market data fetch fails
    monkeypatch.setenv("DATA_MODE", "LIVE")
    monkeypatch.setattr("research.real_loop.market_data._try_yahoo", lambda *a, **kw: None)
    with pytest.raises(MarketDataUnavailable):
        run_gp_discovery(["AAPL", "MSFT", "NVDA", "AMZN"], days=200)

    # 2. Explicit simulation mode works through both run_gp_discovery & ResearchAgent
    monkeypatch.setenv("DATA_MODE", "SIMULATION")
    res = run_gp_discovery(
        ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL"],
        days=220,
        config=GPAlphaConfig(population_size=16, generations=3, seed=5),
    )
    assert res["simulation"] is True
    assert res["accepted"] is False  # noise bars must fail gate
    assert res["total_trials_evaluated"] >= 16

    agent = ResearchAgent("gp-test-agent")
    tool_res = agent.call(
        "gp_alpha_search",
        uuid.uuid4(),
        symbols=["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL"],
        days=220,
        generations=3,
        population_size=16,
        seed=5,
    )
    assert tool_res.success is True
    assert tool_res.output["accepted"] is False
    assert tool_res.output["best_formula"] == res["best_formula"]


