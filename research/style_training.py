"""Bounded daily price-return research; no strategy promotion or execution.

Chronological train/validation/test boundaries are purged by label horizon.
Models are selected on validation only. Evaluation uses nonoverlapping labels.
Historical timestamp ordering alone is NOT proof of point-in-time provenance.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from time import perf_counter

import numpy as np
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from delta_os.trading_styles import get_style, require_daily_compatible
from finance_model.evaluation.global_forecasters import load_market_histories


def _features(prices: np.ndarray) -> np.ndarray:
    returns = prices[1:] / prices[:-1] - 1
    windows = np.lib.stride_tricks.sliding_window_view(returns, 20)
    return np.column_stack((windows[:, -1], windows[:, -5:].mean(axis=1),
                            windows.mean(axis=1), windows.std(axis=1)))


def _metrics(pred, actual, costs_bps):
    prediction = np.asarray(pred)
    n = len(actual)
    correct = int(np.sum(np.sign(prediction) == np.sign(actual)))
    accuracy = correct / n
    # Wilson interval is descriptive; market dependence can make it optimistic.
    z = 1.96
    center = (accuracy + z*z/(2*n)) / (1 + z*z/n)
    radius = z * math.sqrt(accuracy*(1-accuracy)/n + z*z/(4*n*n)) / (1+z*z/n)
    active = prediction > 2 * costs_bps / 10000
    net = np.where(active, actual - 2 * costs_bps / 10000, 0.0)
    equity = np.r_[1.0, np.cumprod(1 + net)]
    peak = np.maximum.accumulate(equity)
    return {"samples": n, "direction_accuracy": accuracy,
            "accuracy_interval_95_iid_approx": [max(0., center-radius), min(1., center+radius)],
            "mse": float(np.mean((prediction-actual)**2)),
            "active_periods": int(active.sum()),
            "net_return_proxy": float(equity[-1]-1),
            "max_drawdown_proxy": float(np.max(1-equity/peak))}


def train_series(prices, *, horizon: int, costs_bps: float = 10.0) -> dict:
    """Fit two scaled ridge models; retain one using validation MSE only.

    Close-to-close labels are research proxies, not fill simulations. Long/cash
    evaluation deducts entry and exit costs each nonoverlapping holding period.
    """
    started = perf_counter()
    px = np.asarray(prices, dtype=float)
    if px.ndim != 1 or not np.isfinite(px).all() or np.any(px <= 0):
        raise ValueError("Prices must be a finite, positive one-dimensional series")
    if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
        raise ValueError("horizon must be a positive integer")
    if not math.isfinite(costs_bps) or not 0 <= costs_bps <= 100:
        raise ValueError("costs_bps must be finite and between 0 and 100 per side")
    n = len(px)
    cut1, cut2 = int(n*.6), int(n*.8)
    train = np.arange(20, cut1-horizon-1)
    valid = np.arange(cut1, cut2-horizon-1, horizon)
    test = np.arange(cut2, n-horizon, horizon)
    if len(train) < 100 or len(valid) < 8 or len(test) < 8:
        raise ValueError("Insufficient history: need 100 train and 8 nonoverlapping validation/test labels")
    X = _features(px)
    y = px[horizon:] / px[:-horizon] - 1
    scores, models = {}, {}
    for alpha in (1.0, 10.0):
        name = f"ridge_{alpha:g}"
        model = make_pipeline(StandardScaler(), Ridge(alpha=alpha))
        model.fit(X[train-20], y[train])
        models[name] = model
        scores[name] = float(np.mean((model.predict(X[valid-20])-y[valid])**2))
    chosen = min(scores, key=scores.get)
    # Refit using only labels that mature strictly before the test boundary.
    fit = np.arange(20, cut2-horizon-1)
    model = models[chosen]
    model.fit(X[fit-20], y[fit])
    predict_started = perf_counter()
    pred = model.predict(X[test-20])
    predict_ms = (perf_counter()-predict_started)*1000
    actual = y[test]
    train_mean = float(y[fit].mean())
    baseline = np.full(len(test), train_mean)
    selected = _metrics(pred, actual, costs_bps)
    baseline_metrics = _metrics(baseline, actual, costs_bps)
    scale, ridge = model.steps[0][1], model.steps[1][1]
    return {
        "version": "style-training-v1", "status": "RESEARCH_ONLY", "execution_eligible": False,
        "target": "price return over holding horizon", "horizon_bars": horizon,
        "cost_bps_per_side_assumption": costs_bps, "selected_model": chosen,
        "selection_metric": "validation MSE", "validation_mse": scores,
        "test": selected, "baseline_train_mean": baseline_metrics,
        "buy_hold_test_price_return": float(px[test[-1]+horizon]/px[test[0]]-1),
        "beats_baseline_mse": selected["mse"] < baseline_metrics["mse"],
        "split": {"train_last_label_end": int(train[-1]+horizon), "validation_start": int(valid[0]),
                  "refit_last_label_end": int(fit[-1]+horizon), "test_start": int(test[0]),
                  "test_indices": test.tolist(), "embargo_bars": 1},
        "model": {"features": ["return_1", "mean_return_5", "mean_return_20", "volatility_20"],
                  "mean": scale.mean_.tolist(), "scale": scale.scale_.tolist(),
                  "coefficients": ridge.coef_.tolist(), "intercept": float(ridge.intercept_)},
        "timing": {"fit_and_evaluate_ms": (perf_counter()-started)*1000,
                   "test_batch_prediction_ms": predict_ms, "batch_size": len(test)},
        "limitations": ["Single chronological holdout, not walk-forward certification",
                        "Repeated use of this holdout invalidates its independence",
                        "Price-only long/cash proxy excludes dividends, taxes, fills and market impact",
                        "95% interval assumes independent observations; regimes may violate this",
                        "No accuracy guarantee; no automatic model promotion"],
    }


def train_dataset(path: str | Path, symbol: str, style: str, costs_bps: float = 10.0) -> dict:
    profile = get_style(style)
    require_daily_compatible(profile)
    path = Path(path)
    groups, digest = load_market_histories(path)
    manifest_path = path.with_suffix(".manifest.json")
    if not manifest_path.is_file():
        raise ValueError("Dataset manifest required for research training")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("dataset_sha256") != digest:
        raise ValueError("Dataset manifest hash mismatch")
    matches = [(key, rows) for key, rows in groups.items()
               if symbol.upper() in (key[1].upper(), f"{key[0]}:{key[1]}".upper())]
    if len(matches) != 1:
        raise ValueError("Symbol missing or ambiguous; specify VENUE:SYMBOL")
    (venue, instrument), rows = matches[0]
    metadata = manifest.get("instruments", {}).get(f"{venue}:{instrument}", {})
    if metadata.get("status") != "FETCHED":
        raise ValueError("Instrument must have FETCHED provenance; quarantined/unverified data refused")
    if any("synth" in r["source_id"].lower() for r in rows):
        raise ValueError("Synthetic data is not market training evidence")
    if any(r.get("stock_splits", 0) for r in rows):
        raise ValueError("Raw history has splits; provide verified split-adjusted research prices")
    if any((b["_times"][0]-a["_times"][0]).total_seconds() < 20*3600
           for a, b in zip(rows, rows[1:])):
        raise ValueError("Daily history required; intraday rows cannot be relabeled as daily")
    report = train_series([r["close"] for r in rows], horizon=profile.forward_days, costs_bps=costs_bps)
    report.update({"instrument": f"{venue}:{instrument}", "style": profile.key,
                   "dataset_sha256": digest, "source_path": str(path),
                   "history_rows": len(rows), "start": rows[0]["event_time"], "end": rows[-1]["event_time"],
                   "timestamp_quality": manifest.get("timestamp_quality", "UNAVAILABLE"),
                   "point_in_time_verified": manifest.get("point_in_time_verified") is True
                       and all(r.get("point_in_time_verified") is True for r in rows)})
    if not report["point_in_time_verified"]:
        report["limitations"].append("Historical availability timestamps are not PIT-verified; execution remains blocked")
    return report
