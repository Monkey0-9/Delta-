"""DELTA-QF First Implementation Sprint Runner:
  - PIT multi-asset multivariate panel
  - Interval-aware purged walk-forward validation
  - Causal HMM + Statistical Jump Model + Student-t HMM + BOCPD regime conditioning
  - DELTA-QF multi-horizon probabilistic training & versioned checkpoints
  - Baseline comparison (Ridge, GradientBoosting, NLinear, Zero-Return)
  - Shadow portfolio & execution simulation (1x and 2x transaction costs + DSR + Bootstrap CI)

Strictly research-only (`execution_eligible = False`, `promotion_eligible = False`).
"""
from __future__ import annotations

from dataclasses import asdict
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
from sklearn.ensemble import GradientBoostingRegressor
from sklearn.linear_model import Ridge

from data.pit.multivariate import MultivariatePanel, build_multivariate_panel
from execution.cost_engine import TransactionCostEngine
from finance_model.evaluation.purged_cv import (
    block_bootstrap_sharpe_ci,
    deflated_sharpe_ratio,
    probability_of_backtest_overfitting,
    purged_interval_walk_forward,
)
from quant.forecasting.deep import NLinearForecaster
from quant.forecasting.delta_qf import DeltaQFConfig, DeltaQFForecaster
from quant.regime.changepoint import BayesianOnlineChangePointDetector
from quant.regime.hmm_enhanced import EnhancedHMM, EnhancedHMMParameters
from quant.regime.jump_model import StatisticalJumpModel
from research.real_loop.portfolio_risk import _cap
from world_model.probabilistic_world import StudentTHMM


def _build_causal_regime_matrix(
    asset_prices: Mapping[str, Sequence[float]],
    origin_indices: np.ndarray,
    train_end_origin: int,
    *,
    seed: int = 7,
) -> np.ndarray:
    """Compute causal (N, 8) regime state vectors fit strictly up to train_end_origin."""
    symbols = sorted(asset_prices.keys())
    px_mat = np.stack([np.asarray(asset_prices[s], dtype=np.float64) for s in symbols], axis=1)
    ew_log_ret = np.diff(np.log(px_mat), axis=0).mean(axis=1)  # equal-weight market return (T-1,)

    # Fit strictly on returns observable at or before train_end_origin
    tr_slice = ew_log_ret[:train_end_origin]
    mu = float(np.mean(tr_slice))
    sd = max(float(np.std(tr_slice)), 1e-6)
    z = (ew_log_ret - mu) / sd
    z_tr = z[:train_end_origin]

    hmm = EnhancedHMM(EnhancedHMMParameters(n_states=3, random_state=seed)).fit(z_tr)
    hmm_probs = hmm.predict_proba(z)  # (T-1, 3)

    jm = StatisticalJumpModel(n_states=3, penalty=2.0, seed=seed).fit(z_tr)
    jm_states = np.eye(3, dtype=np.float64)[jm.predict(z)]  # (T-1, 3)

    thmm = StudentTHMM(n_states=3, df=5.0, seed=seed).fit(z_tr.tolist(), iters=15)
    t_probs = np.asarray(thmm.filter(z.tolist()), dtype=np.float64)  # (T-1, 3)
    high_vol_idx = int(np.argmax(thmm.scales))

    bocpd = BayesianOnlineChangePointDetector(hazard_rate=1.0 / 40.0).detect(z)

    # Align return index r[t-1] (observable at origin t)
    n_samples = len(origin_indices)
    reg = np.zeros((n_samples, 8), dtype=np.float32)
    for i, t in enumerate(origin_indices):
        r_idx = max(0, int(t) - 1)
        reg[i, 0:3] = hmm_probs[r_idx]
        reg[i, 3:6] = jm_states[r_idx]
        reg[i, 6] = float(t_probs[r_idx, high_vol_idx])
        reg[i, 7] = float(bocpd.changepoint_probs[r_idx])
    return reg


def _eval_horizon0(pred: np.ndarray, target: np.ndarray) -> dict[str, float]:
    p = pred.ravel()
    y = target.ravel()
    mse = float(np.mean((p - y) ** 2))
    base = float(np.mean(y ** 2))
    da = float(np.mean(np.sign(p) == np.sign(y)))
    return {
        "mse": mse,
        "r2_vs_zero": float(1.0 - mse / base) if base > 0 else 0.0,
        "direction_accuracy": da,
    }


def _shadow_portfolio_sim(
    pred_ret: np.ndarray,
    realized_ret: np.ndarray,
    uncertainty: np.ndarray,
    *,
    cost_multiplier: float = 1.0,
    max_weight: float = 0.5,
) -> dict[str, Any]:
    """Cost-aware long-only bounded-simplex shadow portfolio simulation."""
    n_bars, n_assets = pred_ret.shape
    eff_max = max(max_weight, 1.0 / max(n_assets, 1))
    cost_engine = TransactionCostEngine()
    prev_w = np.full(n_assets, 1.0 / n_assets, dtype=np.float64)
    net_rets = np.empty(n_bars, dtype=np.float64)
    gross_rets = np.empty(n_bars, dtype=np.float64)
    turnovers = np.empty(n_bars, dtype=np.float64)

    for t in range(n_bars):
        # Risk-adjusted conviction score; abstain toward equal weight when uncertainty is high
        scores = np.maximum(pred_ret[t], 0.0) / np.maximum(uncertainty[t], 1e-4)
        if np.sum(scores) <= 1e-12:
            raw_w = np.full(n_assets, 1.0 / n_assets, dtype=np.float64)
        else:
            raw_w = scores / np.sum(scores)
        target_w = _cap(raw_w, eff_max)
        turnover = float(np.sum(np.abs(target_w - prev_w)))
        turnovers[t] = turnover

        # Per-bar transaction cost via TransactionCostEngine (sqrt impact + spread + fees)
        cb = cost_engine.quote_participation(participation=min(0.05, 0.01 * turnover + 1e-4), sigma=0.015)
        cost_frac = (cb.total_bps / 10_000.0) * turnover * cost_multiplier

        g_ret = float(np.dot(target_w, realized_ret[t]))
        gross_rets[t] = g_ret
        net_rets[t] = g_ret - cost_frac
        prev_w = target_w

    sd = float(np.std(net_rets))
    ann_sharpe = (float(np.mean(net_rets)) / sd * math.sqrt(252.0)) if sd > 1e-12 else 0.0
    cum_ret = float(np.prod(1.0 + net_rets) - 1.0)
    dsr = deflated_sharpe_ratio(ann_sharpe, n_trials=4, n_obs=len(net_rets))
    boot = block_bootstrap_sharpe_ci(net_rets, block_size=min(5, len(net_rets)), n_resamples=200)
    return {
        "cost_multiplier": cost_multiplier,
        "bars": n_bars,
        "cumulative_net_return": round(cum_ret, 6),
        "annualized_sharpe": round(ann_sharpe, 4),
        "deflated_sharpe_ratio": round(dsr, 4),
        "bootstrap_sharpe_ci_95": [round(boot["ci_low"], 4), round(boot["ci_high"], 4)],
        "mean_turnover": round(float(np.mean(turnovers)), 4),
        "execution_eligible": False,
    }


def run_delta_qf_benchmark(
    asset_prices: Mapping[str, Sequence[float]],
    *,
    asset_volumes: Mapping[str, Sequence[float]] | None = None,
    lookback: int = 20,
    horizons: tuple[int, ...] = (1, 5, 10),
    folds: int = 2,
    embargo: int = 3,
    epochs: int = 10,
    d_model: int = 32,
    temporal_layers: int = 3,
    n_heads: int = 4,
    lr: float = 3e-4,
    weight_decay: float = 1e-3,
    batch_size: int = 8,
    patience: int = 5,
    use_amp: bool = True,
    seed: int = 7,
    device: str = "cpu",
    checkpoint_dir: str | Path | None = None,
    resume: bool = False,
    dataset_sha256: str = "",
) -> dict[str, Any]:
    """Execute the full First Implementation Sprint end-to-end."""
    panel: MultivariatePanel = build_multivariate_panel(
        asset_prices,
        asset_volumes=asset_volumes,
        lookback=lookback,
        horizons=horizons,
    )
    cv_folds = purged_interval_walk_forward(
        panel.origin_indices,
        panel.label_end_indices,
        folds=folds,
        embargo=embargo,
    )

    n_assets = len(panel.symbols)
    n_feats = len(panel.feature_names)
    n_horizons = len(panel.horizons)

    fold_reports: list[dict[str, Any]] = []
    oos_qf_pred: list[np.ndarray] = []
    oos_qf_unc: list[np.ndarray] = []
    oos_target: list[np.ndarray] = []
    is_scores: list[float] = []
    oos_scores: list[float] = []
    saved_checkpoints: list[str] = []

    for fold in cv_folds:
        tr, va, te = fold.train_indices, fold.val_indices, fold.test_indices
        train_end_origin = int(panel.origin_indices[tr[-1]])
        reg_all = _build_causal_regime_matrix(
            asset_prices, panel.origin_indices, train_end_origin, seed=seed + fold.fold_index
        )

        # 1. DELTA-QF multi-asset, multi-horizon, regime-conditioned neural network
        qf_cfg = DeltaQFConfig(
            n_features=n_feats,
            n_horizons=n_horizons,
            regime_dim=reg_all.shape[1],
            lookback=lookback,
            d_model=d_model,
            temporal_layers=temporal_layers,
            n_heads=n_heads,
            lr=lr,
            weight_decay=weight_decay,
            epochs=epochs,
            batch_size=batch_size,
            patience=patience,
            use_amp=use_amp,
            seed=seed + fold.fold_index,
            device=device,
        )
        fold_resume = (
            Path(checkpoint_dir) / f"resume_fold_{fold.fold_index}"
            if (checkpoint_dir is not None and resume)
            else None
        )
        qf = DeltaQFForecaster(qf_cfg).fit(
            panel.X_seq[tr], reg_all[tr], panel.y_ret[tr], panel.y_rank[tr], panel.y_vol[tr],
            panel.X_seq[va], reg_all[va], panel.y_ret[va], panel.y_rank[va], panel.y_vol[va],
            resume_dir=fold_resume,
            dataset_sha256=dataset_sha256,
        )
        if checkpoint_dir is not None:
            ckpt_path = Path(checkpoint_dir) / f"delta_qf_fold_{fold.fold_index}.pt"
            qf.save_checkpoint(ckpt_path)
            qf = DeltaQFForecaster.load_checkpoint(ckpt_path)
            saved_checkpoints.append(str(ckpt_path))

        qf_val_out = qf.predict(panel.X_seq[va], reg_all[va])
        qf_te_out = qf.predict(panel.X_seq[te], reg_all[te])

        # 2. Classical baselines (Ridge + GBDT) on exact same horizon-0 target
        # Use last-step causal features (N, A, F) flattened across (N*A, F)
        x_tr_tab = panel.X_seq[tr, :, -1, :].reshape(-1, n_feats)
        y_tr_tab = panel.y_ret[tr, :, 0].reshape(-1)
        x_va_tab = panel.X_seq[va, :, -1, :].reshape(-1, n_feats)
        x_te_tab = panel.X_seq[te, :, -1, :].reshape(-1, n_feats)

        ridge = Ridge(alpha=10.0).fit(x_tr_tab, y_tr_tab)
        ridge_val = ridge.predict(x_va_tab).reshape(len(va), n_assets)
        ridge_te = ridge.predict(x_te_tab).reshape(len(te), n_assets)

        gbdt = GradientBoostingRegressor(n_estimators=40, max_depth=3, random_state=seed + fold.fold_index)
        gbdt.fit(x_tr_tab, y_tr_tab)
        gbdt_val = gbdt.predict(x_va_tab).reshape(len(va), n_assets)
        gbdt_te = gbdt.predict(x_te_tab).reshape(len(te), n_assets)

        # 3. Single-series NLinear neural baseline per asset
        symbols = panel.symbols
        px_arrays = {s: np.asarray(asset_prices[s], dtype=np.float64) for s in symbols}
        nlin_val = np.zeros((len(va), n_assets), dtype=np.float64)
        nlin_te = np.zeros((len(te), n_assets), dtype=np.float64)
        tr_px_end = int(panel.origin_indices[tr[-1]]) + 1
        va_start_px = int(panel.origin_indices[va[0]]) + 1
        va_end_px = int(panel.origin_indices[va[-1]]) + 2
        for a_idx, sym in enumerate(symbols):
            arr = px_arrays[sym]
            m_nlin = NLinearForecaster(lookback=lookback, epochs=max(4, epochs // 2), seed=seed + fold.fold_index, loss_type="huber")
            m_nlin.fit(
                arr[:tr_px_end],
                validation_series=arr[va_start_px:va_end_px],
                validation_context=arr[va_start_px - lookback:va_start_px],
            )
            for j, orig in enumerate(panel.origin_indices[va]):
                pred_px = m_nlin.predict_next(arr[orig - lookback + 1 : orig + 1])
                nlin_val[j, a_idx] = math.log(max(pred_px, 1e-9) / arr[orig])
            for j, orig in enumerate(panel.origin_indices[te]):
                pred_px = m_nlin.predict_next(arr[orig - lookback + 1 : orig + 1])
                nlin_te[j, a_idx] = math.log(max(pred_px, 1e-9) / arr[orig])

        y_va_h0 = panel.y_ret[va, :, 0]
        y_te_h0 = panel.y_ret[te, :, 0]
        model_scores = {
            "delta_qf": {
                "validation": _eval_horizon0(qf_val_out["return_mean"][:, :, 0], y_va_h0),
                "test": _eval_horizon0(qf_te_out["return_mean"][:, :, 0], y_te_h0),
            },
            "ridge": {
                "validation": _eval_horizon0(ridge_val, y_va_h0),
                "test": _eval_horizon0(ridge_te, y_te_h0),
            },
            "gbdt": {
                "validation": _eval_horizon0(gbdt_val, y_va_h0),
                "test": _eval_horizon0(gbdt_te, y_te_h0),
            },
            "nlinear_single": {
                "validation": _eval_horizon0(nlin_val, y_va_h0),
                "test": _eval_horizon0(nlin_te, y_te_h0),
            },
            "zero_return": {
                "validation": _eval_horizon0(np.zeros_like(y_va_h0), y_va_h0),
                "test": _eval_horizon0(np.zeros_like(y_te_h0), y_te_h0),
            },
        }
        for m_blob in model_scores.values():
            is_scores.append(m_blob["validation"]["r2_vs_zero"])
            oos_scores.append(m_blob["test"]["r2_vs_zero"])

        oos_qf_pred.append(qf_te_out["return_mean"][:, :, 0])
        oos_qf_unc.append(qf_te_out["uncertainty"][:, :, 0])
        oos_target.append(y_te_h0)

        fold_reports.append({
            "fold": fold.fold_index,
            "purged_train_samples": fold.purged_train_count,
            "purged_val_samples": fold.purged_val_count,
            "scores": model_scores,
        })

    # Shadow portfolio & execution simulation at 1x and 2x transaction costs
    all_pred = np.concatenate(oos_qf_pred, axis=0)
    all_unc = np.concatenate(oos_qf_unc, axis=0)
    all_real = np.concatenate(oos_target, axis=0)

    shadow_1x = _shadow_portfolio_sim(all_pred, all_real, all_unc, cost_multiplier=1.0)
    shadow_2x = _shadow_portfolio_sim(all_pred, all_real, all_unc, cost_multiplier=2.0)

    return {
        "status": "COMPLETED_RESEARCH_ONLY",
        "execution_eligible": False,
        "promotion_eligible": False,
        "symbols": list(panel.symbols),
        "horizons": list(panel.horizons),
        "folds": fold_reports,
        "pbo": round(probability_of_backtest_overfitting(is_scores, oos_scores), 4),
        "checkpoints": saved_checkpoints,
        "shadow_simulation_1x_cost": shadow_1x,
        "shadow_simulation_2x_cost": shadow_2x,
    }


__all__ = ["run_delta_qf_benchmark"]
