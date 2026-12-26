"""6-Stage Institutional Training, Ablation & Adversarial Falsification Harness.

Implements master-plan Section 7 & Section 8:
  Stage 1-4: Multi-asset PIT panel, purged interval CV, DELTA-QF vs Ridge/GBDT/NLinear
  Stage 5:   Adversarial & falsification checks:
               - future-data mutation invariance
               - label-permutation negative control
               - regime-gating ablation (with vs without causal HMM/JM/BOCPD)
               - extreme 3x volatility shock stress test
  Stage 6:   Reproducible run manifest (hashes, wall-clock, DSR, PBO, Bootstrap CI)
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import time
from typing import Any, Mapping, Sequence

import numpy as np

from data.pit.multivariate import build_multivariate_panel
from finance_model.evaluation.delta_qf_runner import _build_causal_regime_matrix, run_delta_qf_benchmark
from finance_model.evaluation.purged_cv import purged_interval_walk_forward
from quant.forecasting.delta_qf import DeltaQFConfig, DeltaQFForecaster


def run_institutional_6stage_harness(
    asset_prices: Mapping[str, Sequence[float]],
    *,
    lookback: int = 16,
    horizons: tuple[int, ...] = (1, 5, 10),
    folds: int = 2,
    embargo: int = 3,
    epochs: int = 6,
    seed: int = 7,
    device: str = "cpu",
    checkpoint_dir: str | None = None,
) -> dict[str, Any]:
    """Run all 6 stages including ablations, negative controls, and shock stress tests."""
    t_start = time.perf_counter()

    # Stages 1-4 & shadow portfolio simulation
    benchmark = run_delta_qf_benchmark(
        asset_prices,
        lookback=lookback,
        horizons=horizons,
        folds=folds,
        embargo=embargo,
        epochs=epochs,
        seed=seed,
        device=device,
        checkpoint_dir=checkpoint_dir,
    )

    # Stage 5a: Future-data mutation falsification
    symbols = sorted(asset_prices.keys())
    panel_orig = build_multivariate_panel(asset_prices, lookback=lookback, horizons=horizons)
    cutoff_origin = int(panel_orig.origin_indices[len(panel_orig.origin_indices) // 2])
    mutated_prices = {s: np.asarray(asset_prices[s], dtype=np.float64).copy() for s in symbols}
    for s in symbols:
        mutated_prices[s][cutoff_origin + 1 :] *= 3.0
    panel_mut = build_multivariate_panel(mutated_prices, lookback=lookback, horizons=horizons)
    mask_prefix = panel_orig.origin_indices <= cutoff_origin
    future_mutation_passed = bool(
        np.allclose(panel_orig.X_seq[mask_prefix], panel_mut.X_seq[mask_prefix], atol=1e-6)
    )

    # Stage 5b & 5c: Regime ablation + label permutation negative control + extreme shock stress
    cv_folds = purged_interval_walk_forward(
        panel_orig.origin_indices, panel_orig.label_end_indices, folds=folds, embargo=embargo
    )
    f0 = cv_folds[0]
    tr, va, te = f0.train_indices, f0.val_indices, f0.test_indices
    train_end_origin = int(panel_orig.origin_indices[tr[-1]])
    reg_real = _build_causal_regime_matrix(asset_prices, panel_orig.origin_indices, train_end_origin, seed=seed)
    reg_zero = np.zeros_like(reg_real)

    cfg = DeltaQFConfig(
        n_features=len(panel_orig.feature_names),
        n_horizons=len(horizons),
        regime_dim=reg_real.shape[1],
        lookback=lookback,
        d_model=32,
        epochs=max(3, epochs // 2),
        seed=seed,
        device=device,
    )

    qf_full = DeltaQFForecaster(cfg).fit(
        panel_orig.X_seq[tr], reg_real[tr], panel_orig.y_ret[tr], panel_orig.y_rank[tr], panel_orig.y_vol[tr],
        panel_orig.X_seq[va], reg_real[va], panel_orig.y_ret[va], panel_orig.y_rank[va], panel_orig.y_vol[va],
    )
    qf_no_reg = DeltaQFForecaster(cfg).fit(
        panel_orig.X_seq[tr], reg_zero[tr], panel_orig.y_ret[tr], panel_orig.y_rank[tr], panel_orig.y_vol[tr],
        panel_orig.X_seq[va], reg_zero[va], panel_orig.y_ret[va], panel_orig.y_rank[va], panel_orig.y_vol[va],
    )

    pred_full = qf_full.predict(panel_orig.X_seq[te], reg_real[te])
    pred_no_reg = qf_no_reg.predict(panel_orig.X_seq[te], reg_zero[te])
    y_te = panel_orig.y_ret[te, :, 0]
    mse_full = float(np.mean((pred_full["return_mean"][:, :, 0] - y_te) ** 2))
    mse_no_reg = float(np.mean((pred_no_reg["return_mean"][:, :, 0] - y_te) ** 2))

    # Label permutation negative control
    rng = np.random.default_rng(seed + 999)
    perm_idx = rng.permutation(len(tr))
    qf_perm = DeltaQFForecaster(cfg).fit(
        panel_orig.X_seq[tr], reg_real[tr],
        panel_orig.y_ret[tr][perm_idx], panel_orig.y_rank[tr][perm_idx], panel_orig.y_vol[tr][perm_idx],
        panel_orig.X_seq[va], reg_real[va], panel_orig.y_ret[va], panel_orig.y_rank[va], panel_orig.y_vol[va],
    )
    pred_perm = qf_perm.predict(panel_orig.X_seq[te], reg_real[te])
    mse_perm = float(np.mean((pred_perm["return_mean"][:, :, 0] - y_te) ** 2))

    # Extreme 3x volatility shock stress test
    x_shock = panel_orig.X_seq[te] * 3.0
    reg_shock = reg_real[te].copy()
    reg_shock[:, 6] = 1.0  # high vol state
    reg_shock[:, 7] = 0.9  # changepoint alert
    shock_out = qf_full.predict(x_shock, reg_shock)
    shock_finite = all(bool(np.isfinite(v).all()) for v in shock_out.values())
    mean_unc_base = float(np.mean(pred_full["uncertainty"]))
    mean_unc_shock = float(np.mean(shock_out["uncertainty"]))

    wall_s = round(time.perf_counter() - t_start, 3)
    manifest_bytes = json.dumps(
        {"symbols": symbols, "horizons": list(horizons), "folds": folds, "seed": seed},
        sort_keys=True,
    ).encode()

    return {
        "status": "COMPLETED_RESEARCH_ONLY",
        "execution_eligible": False,
        "promotion_eligible": False,
        "manifest": {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "config_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
            "wall_clock_seconds": wall_s,
            "seed": seed,
            "symbols": symbols,
        },
        "benchmark": benchmark,
        "stage5_falsification_and_ablations": {
            "future_mutation_invariance_passed": future_mutation_passed,
            "regime_ablation": {
                "full_delta_qf_test_mse": round(mse_full, 8),
                "no_regime_test_mse": round(mse_no_reg, 8),
            },
            "label_permutation_control": {
                "permuted_label_test_mse": round(mse_perm, 8),
            },
            "volatility_shock_3x_stress": {
                "all_outputs_finite": shock_finite,
                "baseline_uncertainty": round(mean_unc_base, 6),
                "shock_uncertainty": round(mean_unc_shock, 6),
            },
        },
    }


__all__ = ["run_institutional_6stage_harness"]
