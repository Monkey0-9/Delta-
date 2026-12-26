"""Tests for DELTA-QF First Implementation Sprint (all 8 deliverables)."""
from __future__ import annotations

import math
import numpy as np
import pytest
import torch

from data.pit.multivariate import build_multivariate_panel
from finance_model.evaluation.delta_qf_runner import run_delta_qf_benchmark
from finance_model.evaluation.purged_cv import purged_interval_walk_forward
from quant.forecasting.delta_qf import DeltaQFConfig, DeltaQFForecaster


def _multi_asset_prices(n: int = 160, seed: int = 11) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    factor = rng.normal(0.0004, 0.009, size=n)
    return {
        "AAPL": 150.0 * np.exp(np.cumsum(factor + rng.normal(0.0002, 0.006, size=n))),
        "MSFT": 320.0 * np.exp(np.cumsum(factor * 0.9 + rng.normal(0.0002, 0.005, size=n))),
        "NVDA": 110.0 * np.exp(np.cumsum(factor * 1.4 + rng.normal(0.0003, 0.011, size=n))),
        "SPY": 450.0 * np.exp(np.cumsum(factor * 0.8 + rng.normal(0.0001, 0.003, size=n))),
    }


def test_multivariate_panel_is_strictly_causal_and_purged_cv_has_zero_overlap():
    prices = _multi_asset_prices(140, seed=5)
    panel_a = build_multivariate_panel(prices, lookback=16, horizons=(1, 5, 10))

    # Mutate tail prices after index 90; features at origin <= 90 must stay identical
    mutated = {k: v.copy() for k, v in prices.items()}
    for k in mutated:
        mutated[k][91:] *= 2.5
    panel_b = build_multivariate_panel(mutated, lookback=16, horizons=(1, 5, 10))

    mask = panel_a.origin_indices <= 90
    np.testing.assert_allclose(panel_a.X_seq[mask], panel_b.X_seq[mask], atol=1e-6)

    folds = purged_interval_walk_forward(
        panel_a.origin_indices,
        panel_a.label_end_indices,
        folds=2,
        embargo=3,
    )
    for f in folds:
        val_t_min = int(panel_a.origin_indices[f.val_indices[0]])
        test_t_min = int(panel_a.origin_indices[f.test_indices[0]])
        assert int(panel_a.label_end_indices[f.train_indices[-1]]) < val_t_min - 3
        assert int(panel_a.label_end_indices[f.val_indices[-1]]) < test_t_min - 3


def test_delta_qf_checkpoint_roundtrip_and_tamper_detection(tmp_path):
    rng = np.random.default_rng(7)
    x_tr = rng.normal(size=(16, 3, 12, 12)).astype(np.float32)
    r_tr = rng.uniform(size=(16, 8)).astype(np.float32)
    yr_tr = rng.normal(0.0, 0.01, size=(16, 3, 2)).astype(np.float32)
    yk_tr = rng.uniform(0.0, 1.0, size=(16, 3, 2)).astype(np.float32)
    yv_tr = rng.uniform(0.005, 0.02, size=(16, 3, 2)).astype(np.float32)

    cfg = DeltaQFConfig(n_features=12, n_horizons=2, regime_dim=8, lookback=12, d_model=16, epochs=2, seed=7)
    model = DeltaQFForecaster(cfg).fit(
        x_tr[:12], r_tr[:12], yr_tr[:12], yk_tr[:12], yv_tr[:12],
        x_tr[12:], r_tr[12:], yr_tr[12:], yk_tr[12:], yv_tr[12:],
    )
    pred1 = model.predict(x_tr[:4], r_tr[:4])

    ckpt = tmp_path / "qf.pt"
    model.save_checkpoint(ckpt)
    loaded = DeltaQFForecaster.load_checkpoint(ckpt)
    pred2 = loaded.predict(x_tr[:4], r_tr[:4])
    for key in ("return_mean", "rank_score", "vol_pred", "direction_prob", "tail_prob", "uncertainty"):
        np.testing.assert_allclose(pred1[key], pred2[key], atol=1e-6)

    # Tampering with saved weight must fail SHA-256 verification
    blob = torch.load(ckpt, map_location="cpu", weights_only=True)
    blob["state_dict"]["head_ret.bias"] += 1.0
    torch.save(blob, ckpt)
    with pytest.raises(ValueError, match="SHA-256"):
        DeltaQFForecaster.load_checkpoint(ckpt)


def test_full_delta_qf_sprint_benchmark_with_shadow_sim(tmp_path):
    prices = _multi_asset_prices(140, seed=42)
    rep = run_delta_qf_benchmark(
        prices,
        lookback=16,
        horizons=(1, 5, 10),
        folds=2,
        embargo=3,
        epochs=3,
        seed=7,
        checkpoint_dir=tmp_path / "ckpts",
    )
    assert rep["status"] == "COMPLETED_RESEARCH_ONLY"
    assert rep["execution_eligible"] is False
    assert rep["promotion_eligible"] is False
    assert len(rep["folds"]) == 2
    assert len(rep["checkpoints"]) == 2

    scores = rep["folds"][0]["scores"]
    for name in ("delta_qf", "ridge", "gbdt", "nlinear_single", "zero_return"):
        assert name in scores
        assert math.isfinite(scores[name]["test"]["mse"])

    s1 = rep["shadow_simulation_1x_cost"]
    s2 = rep["shadow_simulation_2x_cost"]
    assert s1["execution_eligible"] is False
    assert s2["execution_eligible"] is False
    # Doubled transaction costs must reduce or equal cumulative net return
    assert s2["cumulative_net_return"] <= s1["cumulative_net_return"] + 1e-9
