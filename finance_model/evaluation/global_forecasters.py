"""Chronological, per-instrument model comparison for supplied market histories.

Requires explicit timezone-aware PIT metadata. Never pools raw prices across
currencies or exchanges. Scores describe one-step price forecasts, not PnL.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

import numpy as np

REQUESTED_VENUES = ("NYSE", "NASDAQ", "HKEX", "CME", "LSE", "TSE", "SSE", "SZSE")


def load_market_histories(path: str | Path) -> tuple[dict, str]:
    content = Path(path).read_bytes()
    groups = {}
    fields = ("event_time", "published_time", "available_time", "decision_time")
    for line in content.decode("utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        for field in ("venue", "instrument_id", "currency", "source_id", "source_version", "source_hash"):
            if not isinstance(row.get(field), str) or not row[field].strip():
                raise ValueError(f"Missing provenance/identity field: {field}")
        times = []
        for field in fields:
            raw = row.get(field)
            if not isinstance(raw, str):
                raise ValueError(f"Missing timestamp: {field}")
            ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if ts.tzinfo is None or ts.utcoffset() is None:
                raise ValueError(f"Timezone required: {field}")
            times.append(ts)
        if times != sorted(times):
            raise ValueError("PIT order must be event <= published <= available <= decision")
        value = row.get("close")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not np.isfinite(value) or value <= 0:
            raise ValueError("close must be a finite positive number")
        key = (row["venue"], row["instrument_id"])
        groups.setdefault(key, []).append({**row, "_times": times})
    if not groups:
        raise ValueError("No market histories supplied")
    for rows in groups.values():
        rows.sort(key=lambda r: r["_times"][0])
        if len({r["currency"] for r in rows}) != 1:
            raise ValueError("Currency changes require a separate instrument series")
        for previous, current in zip(rows, rows[1:]):
            # Next-period target must not exist at the preceding decision.
            if current["_times"][0] <= previous["_times"][3]:
                raise ValueError("Overlapping/duplicate observations or future target known at decision time")
    return groups, hashlib.sha256(content).hexdigest()


def benchmark_series(
    values,
    *,
    lookback: int = 20,
    epochs: int = 20,
    include_extended: bool = False,
) -> dict:
    from quant.forecasting.deep import (
        GRUAttentionForecaster,
        LSTMForecaster,
        NLinearForecaster,
        TCNForecaster,
        TransformerForecaster,
    )
    from quant.forecasting.models import (
        ARModel,
        ConformalIntervalCalibrator,
        EnsembleModel,
        GradientBoostingModel,
        HuberModel,
        LassoModel,
        OLSModel,
        QuantileModel,
        RandomForestModel,
        ResidualLagModel,
        RidgeModel,
        validation_simplex_weights,
    )

    s = np.asarray(values, dtype=np.float64)
    if s.ndim != 1 or not np.isfinite(s).all() or np.any(s <= 0):
        raise ValueError("Expected finite positive price series")
    if isinstance(lookback, bool) or not isinstance(lookback, int) or lookback < 2:
        raise ValueError("lookback must be an integer >= 2")
    train_end, val_end = int(len(s) * .6), int(len(s) * .8)
    if train_end < lookback + 10 or val_end - train_end < 5 or len(s) - val_end < 5:
        raise ValueError("Insufficient history for training, validation, and test partitions")
    mu, sd = float(s[:train_end].mean()), float(s[:train_end].std())
    if sd <= 0:
        raise ValueError("Constant training series has no forecasting signal")
    z = (s - mu) / sd
    X = np.stack([z[i - lookback:i] for i in range(lookback, len(s))])
    y = z[lookback:]
    fit_end = train_end - lookback
    predictions = {"persistence": s[train_end - 1:-1],
                   "train_mean": np.full(len(s) - train_end, mu)}

    factories = {
        "ols": lambda: ResidualLagModel(OLSModel),
        "ridge": lambda: ResidualLagModel(RidgeModel),
        "lasso": lambda: ResidualLagModel(LassoModel),
        "random_forest": lambda: ResidualLagModel(RandomForestModel),
        "gradient_boosting": lambda: ResidualLagModel(GradientBoostingModel),
        "ensemble": lambda: EnsembleModel([ResidualLagModel(RidgeModel), ResidualLagModel(GradientBoostingModel)]),
    }
    if include_extended:
        factories["huber"] = lambda: ResidualLagModel(HuberModel)

    for name, factory in factories.items():
        model = factory().fit(X[:fit_end], y[:fit_end])
        predictions[name] = model.predict(X[fit_end:]) * sd + mu

    quantile = ResidualLagModel(QuantileModel).fit(X[:fit_end], y[:fit_end])
    predictions["quantile_median"] = quantile.predict(X[fit_end:])[.5] * sd + mu

    ar = ARModel(lags=lookback).fit(z[:train_end])
    predictions["ar"] = np.array([ar.predict_next(z[:i]) * sd + mu for i in range(train_end, len(s))])

    neural_factories = [LSTMForecaster, TransformerForecaster]
    if include_extended:
        neural_factories.extend([TCNForecaster, NLinearForecaster, GRUAttentionForecaster])

    neural_training = {}
    for factory in neural_factories:
        model = factory(lookback=lookback, epochs=epochs).fit(
            s[:train_end], validation_series=s[train_end:val_end])
        predictions[model.name] = np.array([model.predict_next(s[:i]) for i in range(train_end, len(s))])
        neural_training[model.name] = {"best_epoch": model.best_epoch_, "epochs_run": len(model.history_)}

    truth, previous = s[train_end:], s[train_end - 1:-1]
    cut = val_end - train_end

    if include_extended:
        # Build validation-only simplex meta-ensemble (never peeks at test)
        val_preds = {k: v[:cut] for k, v in predictions.items() if k != "train_mean"}
        weights = validation_simplex_weights(val_preds, truth[:cut], temperature=0.5)
        stacked = np.zeros_like(truth)
        for name, weight in weights.items():
            stacked += weight * np.asarray(predictions[name], dtype=np.float64)
        predictions["val_stacked_ensemble"] = stacked
    else:
        weights = {}

    scores = {}
    for name, pred in predictions.items():
        pred = np.asarray(pred)
        if pred.shape != truth.shape or not np.isfinite(pred).all():
            raise ValueError(f"Invalid predictions: {name}")
        scores[name] = {}
        for split, section in (("validation", slice(None, cut)), ("test", slice(cut, None))):
            error = pred[section] - truth[section]
            mse = float(np.mean(error ** 2))
            pers_mse = float(np.mean((previous[section] - truth[section]) ** 2))
            r2_oos = 1.0 - (mse / pers_mse) if pers_mse > 0 else 0.0
            scores[name][split] = {
                "mse": mse,
                "rmse": float(np.sqrt(mse)),
                "mae": float(np.mean(np.abs(error))),
                "r2_oos_vs_persistence": float(r2_oos),
                "direction_accuracy": float(np.mean(np.sign(pred[section] - previous[section])
                                                  == np.sign(truth[section] - previous[section]))),
                "samples": len(error),
            }
    # Selection is made on validation only; test cannot change the winner.
    selected = min(scores, key=lambda name: scores[name]["validation"]["mse"])

    out = {
        "selected_on_validation": selected,
        "scores": scores,
        "neural_training": neural_training,
        "split_rows": {"train": train_end, "validation": cut, "test": len(s) - val_end},
        "selected_beats_persistence_test": scores[selected]["test"]["mse"] < scores["persistence"]["test"]["mse"],
        "execution_eligible": False,
        "limitations": ["Single chronological holdout; no statistical superiority claim",
                        "Price forecast errors are not net returns; costs and execution are unevaluated",
                        "PIT metadata is checked, but source authenticity and licensing require independent verification"],
    }
    if include_extended:
        cal = ConformalIntervalCalibrator(alpha=0.10).fit(predictions[selected][:cut], truth[:cut])
        lo, hi = cal.interval(predictions[selected][cut:])
        coverage = float(np.mean((truth[cut:] >= lo) & (truth[cut:] <= hi)))
        out["ensemble_weights"] = weights
        out["conformal_90"] = {"radius": cal.radius_, "test_empirical_coverage": coverage}
    return out


def benchmark_market_file(path, *, lookback=20, epochs=20, include_extended: bool = False):
    groups, digest = load_market_histories(path)
    report = {"dataset_sha256": digest, "execution_eligible": False,
              "venue_coverage": {v: "UNAVAILABLE" for v in REQUESTED_VENUES}, "instruments": {}}
    for (venue, instrument), rows in groups.items():
        result = benchmark_series(
            [row["close"] for row in rows],
            lookback=lookback,
            epochs=epochs,
            include_extended=include_extended,
        )
        result.update({"venue": venue, "instrument_id": instrument, "currency": rows[0]["currency"],
                       "provenance_badge": "SUPPLIED_DATA_PIT_METADATA_CHECKED"})
        report["instruments"][f"{venue}:{instrument}"] = result
        report["venue_coverage"][venue] = "EVALUATED_SUPPLIED_HISTORY"
    return report
