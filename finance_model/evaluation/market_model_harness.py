"""Research-only walk-forward comparison on a common next-log-return target.

HMM and statistical jump models condition return estimates on causal state
information. Neural candidates use existing DELTA price forecasters, converted
to the same log-return target. Selection is repeated only on elapsed validation
data. This is not a trading simulation, promotion mechanism, or PIT certificate.
"""
from __future__ import annotations

from dataclasses import asdict

import numpy as np

from finance_model.evaluation.neural_walk_forward import expanding_folds
from learning.adaptation.online_ensemble import OnlineForecastEnsemble
from quant.regime.hmm_enhanced import EnhancedHMM, EnhancedHMMParameters
from quant.regime.jump_model import StatisticalJumpModel
from world_model.probabilistic_world import StudentTHMM


def _metrics(pred, target):
    pred, target = np.asarray(pred), np.asarray(target)
    if (pred.shape != target.shape or not len(target) or not np.isfinite(pred).all()
            or not np.isfinite(target).all()):
        raise ValueError("Invalid model predictions")
    mse = float(np.mean((pred - target) ** 2))
    base = float(np.mean(target ** 2))
    return {"samples": len(target), "mse": mse,
            "r2_vs_zero_return": 1 - mse / base if base > 0 else None,
            "direction_accuracy": float(np.mean(np.sign(pred) == np.sign(target)))}


def _conditional_prediction(states, returns, train_end):
    # State at return r[i] predicts r[i+1]. Shrink sparse regimes toward
    # the overall training mean; no targets after train_end enter the fit.
    train_states = states[:train_end - 2]
    target = returns[1:train_end - 1]
    prior = float(target.mean())
    means = (train_states.T @ target + 10 * prior) / (train_states.sum(axis=0) + 10)
    return states @ means


def _causal_ridge_baseline(returns: np.ndarray, train_end: int, *, alpha: float = 10.0) -> np.ndarray:
    """Strictly causal AR(5)+vol Ridge baseline predicting returns[i+1] from returns[:i+1]."""
    m = len(returns)
    feats = np.zeros((m, 7), dtype=np.float64)
    for t in range(m):
        r0 = returns[t]
        r1 = returns[t - 1] if t >= 1 else r0
        r2 = returns[t - 2] if t >= 2 else r1
        win5 = returns[max(0, t - 4):t + 1]
        win20 = returns[max(0, t - 19):t + 1]
        feats[t] = [
            r0,
            r1,
            r2,
            float(np.mean(win5)),
            float(np.std(win5)),
            float(np.std(win20)),
            float(np.mean(win20)),
        ]
    X_tr = feats[:train_end - 2]
    y_tr = returns[1:train_end - 1]
    mu_x = X_tr.mean(axis=0)
    sd_x = np.maximum(X_tr.std(axis=0), 1e-8)
    Z_tr = (X_tr - mu_x) / sd_x
    Z_all = (feats - mu_x) / sd_x
    y_mean = float(y_tr.mean())
    d = Z_tr.shape[1]
    w = np.linalg.solve(Z_tr.T @ Z_tr + alpha * np.eye(d), Z_tr.T @ (y_tr - y_mean))
    return y_mean + Z_all @ w


def evaluate_market_models(prices, *, folds=3, lookback=20, gap=1,
                           epochs=12, seed=7, device="cpu", include_neural=False):
    prices = np.asarray(prices, dtype=float)
    if prices.ndim != 1 or not np.isfinite(prices).all() or np.any(prices <= 0):
        raise ValueError("Expected finite positive prices")
    returns = np.diff(np.log(prices))
    reports = []
    for i, fold in enumerate(expanding_folds(len(prices), folds=folds,
                                             lookback=lookback, gap=gap)):
        n = fold.train_end
        train = returns[:n-1]
        if len(train) < 5 or train.std() <= 1e-12:
            raise ValueError("Insufficient nonconstant training returns")
        z = (returns[:fold.test_end-1] - train.mean()) / train.std()
        # Predictions indexed by target price index. No state sees that target.
        indices = np.arange(fold.validation_start, fold.test_end)
        target = returns[indices - 1]
        scores = {"zero_return": np.zeros(len(indices)),
                  "historical_mean": np.full(len(indices), train.mean())}
        model_seed = seed + i
        hmm = EnhancedHMM(EnhancedHMMParameters(n_states=3, random_state=model_seed)).fit(z[:n-1])
        scores["hmm"] = _conditional_prediction(hmm.predict_proba(z), returns, n)[indices-2]
        excluded = {}
        try:
            thmm = StudentTHMM(n_states=3, df=5.0, seed=model_seed).fit(z[:n-1].tolist(), iters=20)
            t_probs = np.asarray(thmm.filter(z.tolist()), dtype=float)
            scores["student_t_hmm"] = _conditional_prediction(t_probs, returns, n)[indices-2]
        except ValueError as exc:
            excluded["student_t_hmm"] = str(exc)
        try:
            scores["ridge_ar5_har"] = _causal_ridge_baseline(returns[:fold.test_end-1], n)[indices-2]
        except Exception as exc:
            excluded["ridge_ar5_har"] = str(exc)
        for penalty in (0.5, 2.0, 8.0):
            name = f"jump_{penalty:g}"
            try:
                jm = StatisticalJumpModel(penalty=penalty, seed=model_seed).fit(z[:n-1])
            except ValueError as exc:
                excluded[name] = str(exc)
                continue
            states = np.eye(jm.n_states)[jm.predict(z)]
            scores[name] = _conditional_prediction(states, returns, n)[indices-2]

        if include_neural:
            from quant.forecasting.deep import (
                GRUAttentionForecaster, LSTMForecaster, NLinearForecaster,
                TCNForecaster, TransformerForecaster,
            )
            for factory in (LSTMForecaster, TransformerForecaster, TCNForecaster,
                            NLinearForecaster, GRUAttentionForecaster):
                model = factory(lookback=lookback, epochs=epochs, seed=model_seed,
                                loss_type="huber", device=device)
                model.fit(prices[:n], validation_series=prices[fold.validation_start:fold.validation_end],
                          validation_context=prices[fold.validation_start-lookback:fold.validation_start])
                predicted = model.predict_history(prices[:fold.test_end], start=fold.validation_start)
                if np.any(predicted <= 0):
                    raise ValueError(f"{model.name}: nonpositive price prediction")
                scores[model.name] = np.log(predicted / prices[indices-1])

        validation = slice(0, fold.validation_end-fold.validation_start)
        test = slice(fold.test_start-fold.validation_start, None)
        metrics = {name: {"validation": _metrics(pred[validation], target[validation]),
                          "test": _metrics(pred[test], target[test])}
                   for name, pred in scores.items()}
        selected = min(metrics, key=lambda k: metrics[k]["validation"]["mse"])
        # Separate prequential experiment: weights update only after each
        # target matures. Never use these scores for static candidate selection.
        adaptive = OnlineForecastEnsemble(scores, loss_scale=max(float(train.var()), 1e-12))
        adaptive_predictions = []
        for j in list(range(validation.stop)) + list(range(test.start, len(indices))):
            origin = int(indices[j])
            prediction = adaptive.forecast(origin, {name: p[j] for name, p in scores.items()})
            if j >= test.start:
                adaptive_predictions.append(prediction)
            adaptive.observe(origin, float(target[j]), available_index=origin)
        adaptive_report = {"test_prequential": _metrics(adaptive_predictions, target[test]),
                           "final_weights": adaptive.weights,
                           "promotion_eligible": False}
        # Diagnostic feedback only: future research may investigate a failed
        # held-out comparison, but this cannot authorize changes or trading.
        feedback = {"action": "REVIEW_ON_NEW_DATA",
                    "selected_beats_zero_test": metrics[selected]["test"]["mse"] < metrics["zero_return"]["test"]["mse"],
                    "promotion_eligible": False}
        reports.append({"bounds": asdict(fold), "seed": model_seed,
                        "selected_on_validation": selected,
                        "scores": metrics, "excluded": excluded, "feedback": feedback,
                        "adaptive_ensemble": adaptive_report})
    return {"status": "RESEARCH_ONLY", "execution_eligible": False,
            "promotion_eligible": False, "target": "next_observation_log_return",
            "neural_requested": include_neural, "folds": reports,
            "limitations": ["No verified PIT or transaction-cost evidence",
                            "Model selection on rolling validation is not live learning",
                            "Test results must not be used to retune this holdout"]}
