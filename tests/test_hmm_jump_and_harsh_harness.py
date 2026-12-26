"""Tests for StudentTHMM, StatisticalJumpModel, MertonJumpDiffusion, and harsh neural harness."""
from __future__ import annotations

import math
import numpy as np
import pytest


def _synthetic_regime_returns(seed: int = 42):
    rng = np.random.default_rng(seed)
    # Calm bull, high-vol bear with fat-tail shock, calm recovery
    r1 = rng.normal(0.0008, 0.007, size=120)
    r2 = rng.standard_t(df=4.0, size=100) * 0.022 - 0.002
    r3 = rng.normal(0.0006, 0.008, size=120)
    rets = np.concatenate([r1, r2, r3])
    return rets.tolist()


def test_student_t_hmm_fits_and_beats_gaussian_baseline_on_fat_tails():
    from world_model.probabilistic_world import MarkovSwitchingModel, StudentTHMM

    rets = _synthetic_regime_returns(42)
    train_r, test_r = rets[:220], rets[220:]

    thmm = StudentTHMM(n_states=3, df=5.0, seed=7).fit(train_r, iters=20)
    st = thmm.stationary()
    assert len(st) == 3
    assert math.isclose(sum(st), 1.0, rel_tol=1e-6)

    belief = thmm.filter(train_r)[-1]
    ll_t = thmm.log_likelihood(test_r, initial_belief=belief)
    assert math.isfinite(ll_t)

    m = sum(train_r) / len(train_r)
    v = sum((x - m) ** 2 for x in train_r) / len(train_r)
    s = math.sqrt(v)
    ll_gauss = sum(MarkovSwitchingModel._logN(x, m, s) for x in test_r)
    assert ll_t > ll_gauss


def test_statistical_jump_model_penalizes_churn_and_is_causal():
    from world_model.probabilistic_world import StatisticalJumpModel

    rets = _synthetic_regime_returns(99)
    train_r, test_r = rets[:220], rets[220:]

    sjm_low = StatisticalJumpModel(n_states=3, jump_penalty=0.0).fit(train_r, iters=15)
    sjm_high = StatisticalJumpModel(n_states=3, jump_penalty=40.0).fit(train_r, iters=15)

    labels_low = sjm_low.predict_online(test_r)
    labels_high = sjm_high.predict_online(test_r)
    assert len(labels_low) == len(test_r)
    assert len(labels_high) == len(test_r)

    jumps_low = sum(1 for i in range(1, len(labels_low)) if labels_low[i] != labels_low[i - 1])
    jumps_high = sum(1 for i in range(1, len(labels_high)) if labels_high[i] != labels_high[i - 1])
    assert jumps_high <= jumps_low

    # Causality check: prefix prediction must not change when future observations are altered
    altered = list(test_r)
    altered[-1] = -0.25
    assert sjm_high.predict_online(test_r)[:-1] == sjm_high.predict_online(altered)[:-1]


def test_merton_jump_diffusion_detects_tail_jumps():
    from world_model.probabilistic_world import MertonJumpDiffusion

    rng = np.random.default_rng(7)
    rets = rng.normal(0.0005, 0.008, size=200).tolist()
    # Inject clear jumps
    for idx in (30, 80, 140, 175):
        rets[idx] = -0.09

    mjd = MertonJumpDiffusion().fit(rets, iters=20)
    assert 0.0 < mjd.jump_intensity < 0.5
    assert math.isfinite(mjd.log_likelihood(rets))
    assert mjd.jump_probability(-0.09) > mjd.jump_probability(0.0005)


def test_neural_fine_tune_and_harsh_harness():
    from quant.forecasting.deep import LSTMForecaster, NLinearForecaster
    from delta.harness.research import run_harsh_neural_and_regime_harness

    rng = np.random.default_rng(123)
    rets = rng.normal(0.0005, 0.012, size=180)
    closes = 100.0 * np.exp(np.cumsum(rets))

    # Fine-tune roundtrip on LSTMForecaster
    model = LSTMForecaster(lookback=12, hidden=16, epochs=4, seed=7, loss_type="huber")
    model.fit(closes[:120])
    model.fine_tune(closes[40:150], epochs=3, lr_scale=0.25)
    pred = model.predict_next(closes[140:155])
    assert math.isfinite(pred) and pred > 0.0

    # Full harsh harness (StudentTHMM + SJM + MertonJumpDiffusion + harsh neural WF)
    rep = run_harsh_neural_and_regime_harness(
        closes,
        folds=2,
        lookback=10,
        gap=3,
        epochs=4,
        seed=7,
    )
    assert rep["execution_eligible"] is False
    rj = rep["regime_and_jump_models"]
    assert math.isfinite(rj["student_t_hmm_oos_ll"])
    assert math.isfinite(rj["merton_jump_diffusion_oos_ll"])
    nwf = rep["neural_walk_forward"]
    assert "neural_ensemble" in nwf["aggregate"]
    assert "selected_strategy" in nwf["aggregate"]
    assert nwf["configuration"]["mode"] == "harsh_purged_walk_forward"


def test_bocpd_causal_prefix_and_joint_market_models_with_neural():
    from finance_model.evaluation.market_model_harness import evaluate_market_models
    from quant.regime.changepoint import BayesianOnlineChangePointDetector

    rng = np.random.default_rng(77)
    x1 = rng.normal(0.0, 0.3, size=40)
    x2 = rng.normal(4.0, 0.3, size=40)
    series = np.concatenate([x1, x2])

    bocpd = BayesianOnlineChangePointDetector(hazard_rate=1.0 / 25.0)
    res_full = bocpd.detect(series)
    res_prefix = bocpd.detect(series[:40])
    np.testing.assert_allclose(res_prefix.changepoint_probs, res_full.changepoint_probs[:40], atol=1e-12)
    assert float(np.max(res_full.changepoint_probs[40:46])) > float(np.mean(res_full.changepoint_probs[10:35]))

    prices = 100.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.01, size=100)))
    rep = evaluate_market_models(prices, folds=2, lookback=10, epochs=2, include_neural=True)
    fold_scores = rep["folds"][0]["scores"]
    for req in ("zero_return", "historical_mean", "hmm", "student_t_hmm", "ridge_ar5_har", "lstm", "transformer", "tcn", "nlinear", "gru_attn"):
        assert req in fold_scores
    assert rep["execution_eligible"] is False
