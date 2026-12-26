"""Comprehensive tests for Master Plan models, canonical pipeline calibration, serving, and 6-stage harness."""
from __future__ import annotations

from datetime import datetime, timezone
import math
import numpy as np
import pytest

from core.canonical_pipeline import CanonicalInstitutionalPipeline, MarketRegime, TechnicalIndicators
from finance_model.evaluation.institutional_harness import run_institutional_6stage_harness
from finance_model.serving import InferenceRequest, ResearchServingAdapter
from quant.forecasting.delta_qf import DeltaQFConfig, DeltaQFForecaster
from quant.forecasting.specialists import (
    DeepLOBForecaster,
    NHiTSForecaster,
    QuantileNeuralForecaster,
)
from quant.regime.econometric import (
    DCCCorrelationModel,
    HawkesEventProcess,
    HiddenSemiMarkovModel,
    MarkovSwitchingARGARCH,
)


def test_econometric_models_hsmm_ms_garch_dcc_and_hawkes():
    rng = np.random.default_rng(17)
    r_calm = rng.normal(0.0005, 0.006, size=60)
    r_vol = rng.normal(-0.001, 0.025, size=60)
    rets = np.concatenate([r_calm, r_vol])

    hsmm = HiddenSemiMarkovModel(n_states=2, max_duration=15).fit(rets, iters=5)
    states = hsmm.decode_viterbi(rets)
    assert len(states) == len(rets)
    assert len(set(states)) == 2

    ms_garch = MarkovSwitchingARGARCH(n_states=2).fit(rets)
    vols = ms_garch.filter_volatility(rets)
    assert len(vols) == len(rets) and np.isfinite(vols).all()
    assert float(np.mean(vols[70:])) > float(np.mean(vols[:50]))

    # DCC PSD covariance across 3 assets
    mat = np.column_stack([
        rets,
        0.7 * rets + rng.normal(0.0, 0.005, size=len(rets)),
        -0.4 * rets + rng.normal(0.0, 0.008, size=len(rets)),
    ])
    covs = DCCCorrelationModel().fit_filter(mat)
    assert len(covs) == len(rets)
    for cov in covs[-5:]:
        np.testing.assert_allclose(cov, cov.T, atol=1e-12)
        eigs = np.linalg.eigvalsh(cov)
        assert float(np.min(eigs)) >= -1e-10

    # Hawkes self-exciting event intensity
    ev_times = [1.0, 1.1, 1.2, 1.25, 5.0, 10.0, 10.05, 10.1]
    hawkes = HawkesEventProcess().fit(ev_times, horizon=12.0, iters=15)
    lam = hawkes.intensity(ev_times, [1.3, 4.5, 10.15])
    assert lam[0] > lam[1] and lam[2] > lam[1]


def test_specialist_neural_networks_deeplob_nhits_and_quantile():
    rng = np.random.default_rng(23)
    # DeepLOB over (32, 12, 20) = 5 levels * 4 features
    x_lob = rng.normal(size=(32, 12, 20)).astype(np.float32)
    y_lob = rng.integers(0, 3, size=32)
    dlob = DeepLOBForecaster(levels=5, lookback=12, epochs=3, seed=7).fit(x_lob, y_lob)
    probs = dlob.predict_proba(x_lob[:4])
    assert probs.shape == (4, 3)
    np.testing.assert_allclose(probs.sum(axis=1), 1.0, atol=1e-5)

    # N-HiTS and Quantile NN
    px = 100.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.01, size=90)))
    nhits = NHiTSForecaster(lookback=16, epochs=4, seed=7).fit(px)
    p_next = nhits.predict_next(px[-16:])
    assert math.isfinite(p_next) and p_next > 0.0

    qnn = QuantileNeuralForecaster(lookback=16, epochs=6, seed=7).fit(px)
    qs = qnn.predict_quantiles(px[-16:])
    assert qs[0.05] <= qs[0.50] <= qs[0.95]


def test_canonical_pipeline_uses_empirical_beta_student_t_tail_and_hmm_regime():
    pipe = CanonicalInstitutionalPipeline()
    now = datetime(2026, 5, 1, tzinfo=timezone.utc)
    ind = TechnicalIndicators(
        symbol="NVDA", timestamp=now, price=120.0, vwap=119.5, rsi=55.0,
        macd=0.5, macd_signal=0.3, macd_histogram=0.2,
        bb_upper=125.0, bb_middle=120.0, bb_lower=115.0, atr=2.0,
        ma_50=118.0, ma_200=110.0, realized_vol_20d=0.25,
    )
    mkt = TechnicalIndicators(
        symbol="SPY", timestamp=now, price=500.0, vwap=499.0, rsi=52.0,
        macd=0.2, macd_signal=0.1, macd_histogram=0.1,
        bb_upper=510.0, bb_middle=500.0, bb_lower=490.0, atr=4.0,
        ma_50=495.0, ma_200=470.0, realized_vol_20d=0.14,
    )

    rng = np.random.default_rng(31)
    mkt_r = rng.normal(0.0004, 0.008, size=60)
    high_beta_r = 2.0 * mkt_r + rng.normal(0.0, 0.004, size=60)
    a_default = pipe.generate_alpha(ind, mkt)
    a_emp = pipe.generate_alpha(ind, mkt, asset_returns=high_beta_r, market_returns=mkt_r)
    assert abs(a_emp.neutralized_score - a_default.neutralized_score) > 1e-3

    fc = pipe.forecast_return(a_emp, ind, horizon_days=5, asset_returns=high_beta_r)
    assert fc.p_tail_loss != pytest.approx(0.0228, abs=1e-4)
    assert 0.0 < fc.p_tail_loss < 0.5

    crisis_r = np.concatenate([rng.normal(0.0, 0.005, size=40), rng.normal(-0.01, 0.04, size=25)])
    crisis_ind = TechnicalIndicators(
        symbol="SPY", timestamp=now, price=450.0, vwap=452.0, rsi=25.0,
        macd=-2.0, macd_signal=-1.0, macd_histogram=-1.0,
        bb_upper=480.0, bb_middle=460.0, bb_lower=440.0, atr=12.0,
        ma_50=470.0, ma_200=490.0, realized_vol_20d=0.42,
    )
    reg = pipe.detect_regime(crisis_ind, market_returns=crisis_r)
    assert reg in (MarketRegime.CRISIS_STRESS, MarketRegime.HIGH_VOLATILITY)


def test_serving_adapter_and_6stage_institutional_harness(tmp_path):
    rng = np.random.default_rng(55)
    factor = rng.normal(0.0004, 0.009, size=140)
    prices = {
        "AAPL": 150.0 * np.exp(np.cumsum(factor + rng.normal(0.0, 0.005, size=140))),
        "MSFT": 310.0 * np.exp(np.cumsum(factor * 0.9 + rng.normal(0.0, 0.005, size=140))),
        "SPY": 450.0 * np.exp(np.cumsum(factor * 0.8 + rng.normal(0.0, 0.003, size=140))),
    }

    ckpt_dir = tmp_path / "ckpts"
    report = run_institutional_6stage_harness(
        prices,
        lookback=16,
        horizons=(1, 5, 10),
        folds=2,
        embargo=3,
        epochs=4,
        seed=7,
        checkpoint_dir=str(ckpt_dir),
    )
    assert report["status"] == "COMPLETED_RESEARCH_ONLY"
    assert report["execution_eligible"] is False
    assert report["promotion_eligible"] is False

    st5 = report["stage5_falsification_and_ablations"]
    assert st5["future_mutation_invariance_passed"] is True
    assert math.isfinite(st5["regime_ablation"]["full_delta_qf_test_mse"])
    assert math.isfinite(st5["label_permutation_control"]["permuted_label_test_mse"])
    assert st5["volatility_shock_3x_stress"]["all_outputs_finite"] is True

    # Serve via ResearchServingAdapter using persisted fold-1 checkpoint
    ckpt_path = ckpt_dir / "delta_qf_fold_1.pt"
    adapter = ResearchServingAdapter(ckpt_path)
    x_in = rng.normal(size=(1, 3, 16, 12)).astype(np.float32)
    r_in = np.full((1, 8), 0.125, dtype=np.float32)

    ok_resp = adapter.infer(InferenceRequest(
        instruments=("AAPL", "MSFT", "SPY"),
        x_seq=x_in,
        regime_vec=r_in,
        as_of_utc="2026-05-01T14:00:00Z",
    ))
    assert ok_resp.status == "OK"
    assert ok_resp.execution_eligible is False
    assert ok_resp.authority == "RESEARCH_ONLY"
    assert len(ok_resp.artifact_sha256) == 64

    stale_resp = adapter.infer(InferenceRequest(
        instruments=("AAPL", "MSFT", "SPY"),
        x_seq=x_in,
        regime_vec=r_in,
        as_of_utc="2026-05-01T14:00:00Z",
        data_age_s=99999.0,
    ))
    assert stale_resp.status == "ABSTAINED_STALE_DATA"
    assert all(stale_resp.abstention.values())
