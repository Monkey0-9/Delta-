"""Reload trusted locally generated training artifacts and reproduce ledger metrics.

Joblib files must come from this local training run; do not use untrusted files.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path

import joblib
import numpy as np

from finance_model.evaluation.global_forecasters import load_market_histories
from quant.forecasting.deep import (
    GRUAttentionForecaster,
    LSTMForecaster,
    NLinearForecaster,
    TCNForecaster,
    TransformerForecaster,
)
from scripts.train_all_models_week import _eval_preds, _tabular_windows, restore_neural_checkpoint
from world_model.probabilistic_world import MarkovSwitchingModel


def verify(dataset: Path, run: Path) -> dict:
    ledger = json.loads((run / "ledger.json").read_text())
    groups, digest = load_market_histories(dataset)
    recorded = ledger["datasets"][dataset.name]
    if digest != recorded["dataset_sha256"]:
        raise ValueError("Dataset hash differs from training input")
    factories = {
        "transformer": lambda: TransformerForecaster(lookback=20, d_model=64, nhead=4, layers=2),
        "lstm": lambda: LSTMForecaster(lookback=20, hidden=64),
        "tcn": lambda: TCNForecaster(lookback=20, channels=48, levels=3),
        "nlinear": lambda: NLinearForecaster(lookback=20),
        "gru_attn": lambda: GRUAttentionForecaster(lookback=20, hidden=48, nhead=4),
    }
    verified = {}
    for (venue, instrument), rows in groups.items():
        key = f"{venue}:{instrument}"
        if key not in recorded["instruments"]:
            continue
        values = np.asarray([r["close"] for r in rows])
        tr, va = int(len(values) * .6), int(len(values) * .8)
        actual, previous = values[va:], values[va - 1:-1]
        directory = run / "checkpoints" / dataset.stem / key.replace(":", "_").replace("=", "_")
        entries = {}
        for name, factory in factories.items():
            path = directory / f"{name}.pt"
            model = restore_neural_checkpoint(factory(), path)
            prediction = model.predict_history(values, start=va)
            scores = _eval_preds(prediction, actual, previous)
            if scores != recorded["instruments"][key][name]:
                # Batch kernels can change float32 rounding. Preserve exact
                # legacy ledger comparison by retrying its original inference.
                prediction = np.asarray([model.predict_next(values[i-20:i])
                                         for i in range(va, len(values))])
                scores = _eval_preds(prediction, actual, previous)
                if scores != recorded["instruments"][key][name]:
                    raise ValueError(f"Restored neural metrics differ: {key} {name}")
            entries[name] = hashlib.sha256(path.read_bytes()).hexdigest()
            print(f"Verified {key} {name}", flush=True)
        X, _, prev = _tabular_windows(values)
        for name in ("ridge", "lasso", "random_forest", "gradient_boosting"):
            path = directory / f"{name}.joblib"
            model = joblib.load(path)
            predicted = prev[va-20:] * (1 + model.predict(X[va-20:]))
            scores = _eval_preds(predicted, actual, previous)
            if any(recorded["instruments"][key][name][k] != v for k, v in scores.items()):
                raise ValueError(f"Restored classical metrics differ: {key} {name}")
            entries[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        path = directory / "markov_switching_3state.json"
        model = MarkovSwitchingModel(**json.loads(path.read_text()))
        returns = np.diff(np.log(values)).tolist()
        belief = model.filter(returns[:va-1])[-1]
        train, test = returns[:tr-1], returns[va-1:]
        mu, sigma = float(np.mean(train)), math.sqrt(max(float(np.var(train)), 1e-10))
        gain = model.log_likelihood(test, initial_belief=belief) - sum(model._logN(x, mu, sigma) for x in test)
        if round(gain, 4) != recorded["instruments"][key]["markov_switching_3state"]["oos_log_likelihood_gain"]:
            raise ValueError("Restored regime metrics differ")
        entries["markov_switching_3state"] = hashlib.sha256(path.read_bytes()).hexdigest()
        verified[key] = entries
    if not verified:
        raise ValueError("No model artifacts verified")
    report = {"status": "PASS", "dataset_sha256": digest, "verified_artifact_sha256": verified,
              "scope": "Reproduction of existing holdout metrics from saved artifacts; not new model selection",
              "execution_eligible": False}
    (run / "artifact_verification.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True, type=Path)
    parser.add_argument("--run", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(verify(args.dataset, args.run), indent=2))
