"""Expanding-window neural evaluation with separate chronological validation.

Results measure rolling one-step forecasts using observed historical context.
They do not measure executable returns or establish point-in-time source quality.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np


@dataclass(frozen=True)
class NeuralFold:
    train_end: int
    validation_start: int
    validation_end: int
    test_start: int
    test_end: int


def expanding_folds(n: int, *, folds: int = 3, lookback: int = 20,
                    gap: int = 1) -> list[NeuralFold]:
    """Use the first half for initial training, 10% for rolling validation.

    Intervals are half-open. Gap rows are excluded as fitting/validation
    targets; past observations remain valid context for one-step forecasts.
    Later folds may train on earlier test periods after those periods pass.
    """
    for name, value, minimum in (("n", n, 1), ("folds", folds, 1),
                                  ("lookback", lookback, 2), ("gap", gap, 0)):
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise ValueError(f"{name} must be an integer >= {minimum}")
    initial_train, validation_size = n // 2, max(1, n // 10)
    first_test = initial_train + 2 * gap + validation_size
    if initial_train <= lookback or validation_size < 2 or n - first_test < folds * 2:
        raise ValueError("Insufficient history for requested chronological folds")
    edges = np.linspace(first_test, n, folds + 1, dtype=int)
    result = []
    for start, end in zip(edges[:-1], edges[1:]):
        validation_end = int(start) - gap
        validation_start = validation_end - validation_size
        result.append(NeuralFold(validation_start - gap, validation_start,
                                 validation_end, int(start), int(end)))
    return result


def forecast_metrics(prediction, actual, previous) -> dict:
    arrays = [np.asarray(x, dtype=np.float64) for x in (prediction, actual, previous)]
    p, y, prev = arrays
    if (y.ndim != 1 or not len(y)
            or any(x.shape != y.shape or not np.isfinite(x).all() for x in arrays)):
        raise ValueError("Forecast metrics require aligned finite nonempty vectors")
    with np.errstate(over="raise", invalid="raise"):
        errors, baseline = (p - y) ** 2, (prev - y) ** 2
        mse, persistence_mse = float(errors.mean()), float(baseline.mean())
    return {"samples": len(y), "mse": mse, "mae": float(np.abs(p-y).mean()),
            "persistence_mse": persistence_mse,
            "r2_vs_persistence": 1.0 - mse / persistence_mse if persistence_mse > 0 else None,
            "direction_accuracy": float((np.sign(p-prev) == np.sign(y-prev)).mean())}


def evaluate_series(values, *, folds: int = 3, lookback: int = 20, gap: int = 1,
                    epochs: int = 12, seed: int = 7, device: str = "cpu",
                    factories=None) -> dict:
    """Refit fresh networks per fold; select a candidate on validation only.

    The returned selected_strategy is a forecast selection rule, not an order
    strategy. Persistence participates in selection and wins exact ties.
    """
    from quant.forecasting.deep import (
        GRUAttentionForecaster,
        LSTMForecaster,
        NLinearForecaster,
        TCNForecaster,
        TransformerForecaster,
    )

    series = np.asarray(values, dtype=np.float64)
    if series.ndim != 1 or not np.isfinite(series).all() or np.any(series <= 0):
        raise ValueError("Expected a finite positive price series")
    for name, value, minimum in (("epochs", epochs, 1), ("seed", seed, 0)):
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise ValueError(f"{name} must be an integer >= {minimum}")
    plan = expanding_folds(len(series), folds=folds, lookback=lookback, gap=gap)
    if factories is None:
        factories = {cls.name: cls for cls in (LSTMForecaster, TransformerForecaster,
                    TCNForecaster, NLinearForecaster, GRUAttentionForecaster)}
    if not factories or {"persistence", "selected_strategy"} & factories.keys():
        raise ValueError("Need neural factories with non-reserved names")
    collected = {name: [] for name in ["persistence", *factories, "selected_strategy"]}
    actuals, previous_values, results = [], [], []
    for index, fold in enumerate(plan):
        print(f"Fold {index+1}/{folds}: train [0,{fold.train_end}), "
              f"test [{fold.test_start},{fold.test_end})", flush=True)
        actual = series[fold.test_start:fold.test_end]
        previous = series[fold.test_start-1:fold.test_end-1]
        val_actual = series[fold.validation_start:fold.validation_end]
        val_previous = series[fold.validation_start-1:fold.validation_end-1]
        scores = {"persistence": {"validation": forecast_metrics(val_previous, val_actual, val_previous),
                                   "test": forecast_metrics(previous, actual, previous)}}
        predictions = {"persistence": previous}
        for name, factory in factories.items():
            model = factory(lookback=lookback, epochs=epochs, seed=seed+index,
                            loss_type="huber", device=device)
            # Gap observations are historical context, never validation targets.
            model.fit(series[:fold.train_end],
                      validation_series=series[fold.validation_start:fold.validation_end],
                      validation_context=series[fold.validation_start-lookback:fold.validation_start])
            val_prediction = model.predict_history(series[:fold.validation_end], start=fold.validation_start)
            predictions[name] = model.predict_history(series[:fold.test_end], start=fold.test_start)
            scores[name] = {"validation": forecast_metrics(val_prediction, val_actual, val_previous),
                            "test": forecast_metrics(predictions[name], actual, previous),
                            "best_epoch": model.best_epoch_, "epochs_run": len(model.history_)}
        selected = min(scores, key=lambda name: scores[name]["validation"]["mse"])
        predictions["selected_strategy"] = predictions[selected]
        for name, prediction in predictions.items():
            collected[name].append(prediction)
        actuals.append(actual)
        previous_values.append(previous)
        results.append({"fold": index+1, "bounds": asdict(fold), "seed": seed+index,
                        "selected_on_validation": selected, "scores": scores})
    truth, previous = np.concatenate(actuals), np.concatenate(previous_values)
    return {"configuration": {"folds": folds, "lookback": lookback, "gap": gap,
                               "epochs": epochs, "seed": seed, "device": device,
                               "loss": "huber", "architecture": "constructor_defaults"},
            "folds": results,
            "aggregate": {name: forecast_metrics(np.concatenate(pred), truth, previous)
                          for name, pred in collected.items()},
            "execution_eligible": False,
            "limitations": ["Rolling one-step forecasts use observed past, not recursive projections",
                            "Forecast errors exclude transaction costs and do not measure profit",
                            "Historical source revisions and survivorship bias are not corrected",
                            "Previously examined history is not an independent untouched holdout"]}


def harsh_evaluate_series(
    values,
    *,
    folds: int = 3,
    lookback: int = 20,
    gap: int = 5,
    epochs: int = 16,
    lr_grid: tuple[float, ...] = (1e-3, 3e-3, 5e-3),
    seed: int = 7,
    device: str = "cpu",
    factories=None,
) -> dict:
    """Harsh purged/embargoed walk-forward evaluation with validation-only LR tuning & neural ensemble.

    - Enforces purge/embargo gap (default 5 bars) between train/validation/test.
    - Tunes learning rate strictly on validation MSE per fold and per architecture.
    - Warm-starts/fine-tunes each architecture across folds with lr_scale=0.25.
    - Evaluates a validation-weighted Neural Ensemble alongside individual architectures.
    - Breaks down OOS accuracy across high-volatility vs normal regimes via StudentTHMM.
    """
    from quant.forecasting.deep import (
        GRUAttentionForecaster,
        LSTMForecaster,
        NLinearForecaster,
        TCNForecaster,
        TransformerForecaster,
        ensemble_validation_weights,
    )
    from world_model.probabilistic_world import StudentTHMM

    series = np.asarray(values, dtype=np.float64)
    if series.ndim != 1 or not np.isfinite(series).all() or np.any(series <= 0):
        raise ValueError("Expected a finite positive price series")
    plan = expanding_folds(len(series), folds=folds, lookback=lookback, gap=gap)
    if factories is None:
        factories = {
            cls.name: cls
            for cls in (
                LSTMForecaster,
                TransformerForecaster,
                TCNForecaster,
                NLinearForecaster,
                GRUAttentionForecaster,
            )
        }
    collected = {name: [] for name in ["persistence", *factories, "neural_ensemble", "selected_strategy"]}
    actuals, previous_values, results = [], [], []
    high_vol_flags: list[np.ndarray] = []
    prev_models: dict[str, object] = {}

    for index, fold in enumerate(plan):
        actual = series[fold.test_start:fold.test_end]
        previous = series[fold.test_start - 1:fold.test_end - 1]
        val_actual = series[fold.validation_start:fold.validation_end]
        val_previous = series[fold.validation_start - 1:fold.validation_end - 1]
        scores = {
            "persistence": {
                "validation": forecast_metrics(val_previous, val_actual, val_previous),
                "test": forecast_metrics(previous, actual, previous),
            }
        }
        predictions = {"persistence": previous}
        val_mses: dict[str, float] = {}
        val_preds: dict[str, np.ndarray] = {}

        # Fit StudentTHMM causally on train+val returns to tag high-vol vs normal test bars
        train_val_rets = np.diff(np.log(series[:fold.validation_end])).tolist()
        test_rets = np.diff(np.log(series[fold.test_start - 1:fold.test_end])).tolist()
        try:
            hmm = StudentTHMM(n_states=2, df=5.0, seed=seed + index).fit(train_val_rets, iters=15)
            high_state = int(np.argmax(hmm.scales))
            probs = hmm.filter(train_val_rets + test_rets)[-len(test_rets):]
            high_vol_flags.append(np.array([p[high_state] >= 0.5 for p in probs], dtype=bool))
        except Exception:
            high_vol_flags.append(np.zeros(len(actual), dtype=bool))

        for name, factory in factories.items():
            best_model = None
            best_val_mse = float("inf")
            best_lr = lr_grid[0]
            best_val_pred = None
            for lr in lr_grid:
                cand = factory(
                    lookback=lookback,
                    epochs=epochs,
                    lr=lr,
                    seed=seed + index,
                    loss_type="huber",
                    device=device,
                )
                cand.fit(
                    series[:fold.train_end],
                    validation_series=series[fold.validation_start:fold.validation_end],
                    validation_context=series[fold.validation_start - lookback:fold.validation_start],
                )
                vp = cand.predict_history(series[:fold.validation_end], start=fold.validation_start)
                vmse = forecast_metrics(vp, val_actual, val_previous)["mse"]
                if vmse < best_val_mse:
                    best_val_mse = vmse
                    best_model = cand
                    best_lr = lr
                    best_val_pred = vp

            # Optional fine-tune transfer from previous fold if it improves validation MSE
            if name in prev_models:
                ft_cand = prev_models[name]
                ft_cand.fine_tune(
                    series[:fold.train_end],
                    epochs=max(4, epochs // 3),
                    lr_scale=0.25,
                    validation_series=series[fold.validation_start:fold.validation_end],
                    validation_context=series[fold.validation_start - lookback:fold.validation_start],
                )
                ft_vp = ft_cand.predict_history(series[:fold.validation_end], start=fold.validation_start)
                ft_vmse = forecast_metrics(ft_vp, val_actual, val_previous)["mse"]
                if ft_vmse < best_val_mse:
                    best_val_mse = ft_vmse
                    best_model = ft_cand
                    best_val_pred = ft_vp

            prev_models[name] = best_model
            val_mses[name] = best_val_mse
            val_preds[name] = best_val_pred
            predictions[name] = best_model.predict_history(series[:fold.test_end], start=fold.test_start)
            scores[name] = {
                "tuned_lr": best_lr,
                "validation": forecast_metrics(best_val_pred, val_actual, val_previous),
                "test": forecast_metrics(predictions[name], actual, previous),
                "best_epoch": best_model.best_epoch_,
                "epochs_run": len(best_model.history_),
            }

        ens_weights = ensemble_validation_weights(val_mses)
        ens_val = sum(ens_weights[n] * val_preds[n] for n in factories)
        ens_test = sum(ens_weights[n] * predictions[n] for n in factories)
        predictions["neural_ensemble"] = ens_test
        scores["neural_ensemble"] = {
            "weights": ens_weights,
            "validation": forecast_metrics(ens_val, val_actual, val_previous),
            "test": forecast_metrics(ens_test, actual, previous),
        }

        selected = min(scores, key=lambda n: scores[n]["validation"]["mse"])
        predictions["selected_strategy"] = predictions[selected]
        for n, pred in predictions.items():
            collected[n].append(pred)
        actuals.append(actual)
        previous_values.append(previous)
        results.append({
            "fold": index + 1,
            "bounds": asdict(fold),
            "seed": seed + index,
            "selected_on_validation": selected,
            "scores": scores,
        })

    truth, previous = np.concatenate(actuals), np.concatenate(previous_values)
    hv_mask = np.concatenate(high_vol_flags)
    regime_breakdown = {}
    if hv_mask.any():
        regime_breakdown["high_vol"] = {
            name: forecast_metrics(np.concatenate(pred)[hv_mask], truth[hv_mask], previous[hv_mask])
            for name, pred in collected.items()
        }
    if (~hv_mask).any():
        regime_breakdown["normal_vol"] = {
            name: forecast_metrics(np.concatenate(pred)[~hv_mask], truth[~hv_mask], previous[~hv_mask])
            for name, pred in collected.items()
        }

    return {
        "configuration": {
            "mode": "harsh_purged_walk_forward",
            "folds": folds,
            "lookback": lookback,
            "gap": gap,
            "epochs": epochs,
            "lr_grid": list(lr_grid),
            "seed": seed,
            "device": device,
            "loss": "huber",
        },
        "folds": results,
        "aggregate": {
            name: forecast_metrics(np.concatenate(pred), truth, previous)
            for name, pred in collected.items()
        },
        "regime_breakdown": regime_breakdown,
        "execution_eligible": False,
    }
