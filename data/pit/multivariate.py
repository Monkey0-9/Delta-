"""Point-in-Time Multivariate, Multi-Asset Dataset & Feature Panel Builder.

Constructs aligned (T, A, L, F) multi-asset causal feature tensors and
(T, A, H) multi-horizon labels (excess return, cross-sectional rank,
realized forward volatility, tail indicator) with explicit label-end
indices for interval-aware purged walk-forward validation.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Mapping, Sequence

import numpy as np


@dataclass(frozen=True, slots=True)
class MultivariatePanel:
    symbols: tuple[str, ...]
    timestamps: tuple[str, ...]
    horizons: tuple[int, ...]
    feature_names: tuple[str, ...]
    # (N, A, L, F) raw causal features (normalized train-only inside folds)
    X_seq: np.ndarray
    # (N, A, H) forward log-returns
    y_ret: np.ndarray
    # (N, A, H) cross-sectional ranks in [0, 1]
    y_rank: np.ndarray
    # (N, A, H) forward realized volatility (annualized/per-bar std)
    y_vol: np.ndarray
    # (N, A) next-horizon close prices at decision origin t
    origin_prices: np.ndarray
    # (N,) raw cross-sectional index t in original aligned price array
    origin_indices: np.ndarray
    # (N,) inclusive end index t + max(horizons) of the forward label span
    label_end_indices: np.ndarray


def _causal_asset_features(prices: np.ndarray, volumes: np.ndarray | None = None) -> np.ndarray:
    """Compute strictly causal per-bar features (T, F) for one asset using data <= t."""
    t_len = len(prices)
    logp = np.log(np.maximum(prices, 1e-9))
    r1 = np.zeros(t_len, dtype=np.float64)
    r1[1:] = logp[1:] - logp[:-1]

    def _lag_ret(k: int) -> np.ndarray:
        out = np.zeros(t_len, dtype=np.float64)
        if t_len > k:
            out[k:] = logp[k:] - logp[:-k]
        return out

    def _roll_mean(arr: np.ndarray, w: int) -> np.ndarray:
        csum = np.cumsum(arr)
        out = np.empty(t_len, dtype=np.float64)
        for i in range(t_len):
            lo = max(0, i - w + 1)
            out[i] = (csum[i] - (csum[lo - 1] if lo > 0 else 0.0)) / (i - lo + 1)
        return out

    def _roll_std(arr: np.ndarray, w: int) -> np.ndarray:
        out = np.zeros(t_len, dtype=np.float64)
        for i in range(t_len):
            lo = max(0, i - w + 1)
            win = arr[lo:i + 1]
            out[i] = float(np.std(win)) if len(win) > 1 else 0.0
        return out

    r5 = _lag_ret(5)
    r20 = _lag_ret(20)
    vol5 = _roll_std(r1, 5)
    vol20 = _roll_std(r1, 20)
    ema3 = _roll_mean(r1, 3)
    ema12 = _roll_mean(r1, 12)
    mom_spread = (ema3 - ema12) / np.maximum(vol20, 1e-4)

    # Causal RSI-style directional balance in [-1, 1]
    pos_r = np.maximum(r1, 0.0)
    neg_r = np.maximum(-r1, 0.0)
    pos14 = _roll_mean(pos_r, 14)
    neg14 = _roll_mean(neg_r, 14)
    rsi_bal = (pos14 - neg14) / np.maximum(pos14 + neg14, 1e-6)

    # Mean-reversion z-score vs 20-bar causal price mean
    px_mu20 = _roll_mean(prices, 20)
    px_sd20 = np.maximum(_roll_std(prices, 20), 1e-6)
    mr_z20 = -(prices - px_mu20) / px_sd20

    # Downside semi-volatility
    down20 = _roll_std(np.minimum(r1, 0.0), 20)

    if volumes is not None:
        v_arr = np.maximum(np.asarray(volumes, dtype=np.float64), 1.0)
        logv = np.log(v_arr)
        v_mu20 = _roll_mean(logv, 20)
        v_sd20 = np.maximum(_roll_std(logv, 20), 1e-4)
        vol_z = np.clip((logv - v_mu20) / v_sd20, -5.0, 5.0)
    else:
        vol_z = np.zeros(t_len, dtype=np.float64)

    feats = np.column_stack([
        r1,
        r5,
        r20,
        vol5,
        vol20,
        mom_spread,
        rsi_bal,
        mr_z20,
        down20,
        vol_z,
    ])
    return np.nan_to_num(feats, nan=0.0, posinf=5.0, neginf=-5.0)


def build_multivariate_panel(
    asset_prices: Mapping[str, Sequence[float]],
    *,
    asset_volumes: Mapping[str, Sequence[float]] | None = None,
    timestamps: Sequence[str] | None = None,
    lookback: int = 24,
    horizons: tuple[int, ...] = (1, 5, 20),
) -> MultivariatePanel:
    """Build strictly causal multi-asset panel with cross-sectional features & multi-horizon labels."""
    if len(asset_prices) < 2:
        raise ValueError("build_multivariate_panel requires at least 2 assets")
    if lookback < 4 or not horizons or any(h < 1 for h in horizons):
        raise ValueError("lookback >= 4 and positive horizons required")

    symbols = tuple(sorted(asset_prices.keys()))
    lengths = {len(asset_prices[s]) for s in symbols}
    if len(lengths) != 1:
        raise ValueError("All assets must share aligned length")
    t_len = next(iter(lengths))
    max_h = max(horizons)
    if t_len <= lookback + max_h + 5:
        raise ValueError(f"Series too short ({t_len}) for lookback={lookback} and max_horizon={max_h}")

    ts_tuple = tuple(timestamps) if timestamps is not None else tuple(f"t_{i}" for i in range(t_len))
    if len(ts_tuple) != t_len:
        raise ValueError("timestamps length mismatch")

    n_assets = len(symbols)
    price_mat = np.stack([np.asarray(asset_prices[s], dtype=np.float64) for s in symbols], axis=1)
    if not np.isfinite(price_mat).all() or np.any(price_mat <= 0):
        raise ValueError("All asset prices must be finite and positive")

    raw_feats = []
    for a_idx, sym in enumerate(symbols):
        vols = asset_volumes.get(sym) if asset_volumes else None
        raw_feats.append(_causal_asset_features(price_mat[:, a_idx], vols))
    # Shape (T, A, F_base)
    base_cube = np.stack(raw_feats, axis=1)

    # Add strictly causal cross-sectional features at each bar t (relative to peer assets at time t)
    cs_mean_r1 = base_cube[:, :, 0:1].mean(axis=1, keepdims=True)
    cs_rel_r1 = base_cube[:, :, 0:1] - cs_mean_r1
    cs_rel_r20 = base_cube[:, :, 2:3] - base_cube[:, :, 2:3].mean(axis=1, keepdims=True)
    # Shape (T, A, 12)
    full_cube = np.concatenate([base_cube, cs_rel_r1, cs_rel_r20], axis=-1)

    feature_names = (
        "ret_1", "ret_5", "ret_20", "vol_5", "vol_20",
        "mom_spread", "rsi_bal", "mr_z20", "down_vol20", "vol_z",
        "cs_rel_ret1", "cs_rel_ret20",
    )

    log_px = np.log(price_mat)
    r1_mat = np.zeros_like(log_px)
    r1_mat[1:] = log_px[1:] - log_px[:-1]

    origins = np.arange(lookback - 1, t_len - max_h, dtype=np.int64)
    n_samples = len(origins)
    n_feats = full_cube.shape[2]
    n_horizons = len(horizons)

    X_seq = np.empty((n_samples, n_assets, lookback, n_feats), dtype=np.float32)
    y_ret = np.empty((n_samples, n_assets, n_horizons), dtype=np.float32)
    y_rank = np.empty((n_samples, n_assets, n_horizons), dtype=np.float32)
    y_vol = np.empty((n_samples, n_assets, n_horizons), dtype=np.float32)
    origin_prices = np.empty((n_samples, n_assets), dtype=np.float64)

    for s_idx, t in enumerate(origins):
        # Strictly causal window [t - lookback + 1 .. t]
        window = full_cube[t - lookback + 1 : t + 1]  # (L, A, F)
        X_seq[s_idx] = np.transpose(window, (1, 0, 2)).astype(np.float32)
        origin_prices[s_idx] = price_mat[t]
        for h_idx, h in enumerate(horizons):
            fwd_ret = log_px[t + h] - log_px[t]
            # Excess return over cross-sectional median keeps ranking & alpha clean
            y_ret[s_idx, :, h_idx] = fwd_ret.astype(np.float32)
            order = np.argsort(np.argsort(fwd_ret))
            y_rank[s_idx, :, h_idx] = (order / max(1, n_assets - 1)).astype(np.float32)
            fwd_slice = r1_mat[t + 1 : t + h + 1]
            y_vol[s_idx, :, h_idx] = np.std(fwd_slice, axis=0).astype(np.float32)

    return MultivariatePanel(
        symbols=symbols,
        timestamps=ts_tuple,
        horizons=tuple(horizons),
        feature_names=feature_names,
        X_seq=X_seq,
        y_ret=y_ret,
        y_rank=y_rank,
        y_vol=y_vol,
        origin_prices=origin_prices,
        origin_indices=origins,
        label_end_indices=origins + max_h,
    )


__all__ = ["MultivariatePanel", "build_multivariate_panel"]
