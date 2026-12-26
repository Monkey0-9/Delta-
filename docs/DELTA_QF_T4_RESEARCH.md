# DELTA-QF v0: actual neural implementation and T4 research runbook

This implements the first executable slice of the master plan; it does not
finish all institutional AI capabilities. Research-only, no live trading.

- Real PyTorch model: causal dilated convolutions, temporal patch Transformer
  with causal attention, cross-asset attention, regime-conditioned soft
  experts, median and monotone 5%/95% quantiles, direction, realized
  volatility. Loss: pinball, Huber, direction BCE, pairwise rank and volatility.
- Data: exact common decision-time grid for USD NYSE/NASDAQ instruments,
  nine causal features; no imputation. Choose retrospective adjusted close
  (default) or close; neither establishes execution prices. Fixed universe,
  survivorship bias, adjustments and modeled timestamps remain limitations.
  Multiple horizons are in common observations, not certified trading sessions.
- Fold-only normalization, fit HMM + statistical jump model on the training
  origin history, causal filtering. Hard jump state uses one-hot features
  not probabilities; degenerate fit marked unavailable. Purge origin labels
  by largest horizon at train/validation/test boundaries. No test selection.
- Compare same targets with zero-return and Ridge baselines; report absolute
  MSE/R² relative to zero, direction score/Brier, interval coverage, vol MAE.
  Quantiles not calibrated yet. Median is not necessarily expected return.
- Train with AdamW, FP16 autocast on CUDA and gradient scaling, early stopping,
  gradient clipping, epoch checkpoints, manifest-checked resume. CPU smoke
  tests validate actual gradient updates and checkpoint reload. GPU numerical
  parity and genuine out-of-sample evidence require a real T4 run.
- Each fold outputs latest.pt (resume), best.pt (research weights, scales,
  regime params), result.json and run report/manifest. These are not signed
  production artifacts and there is no live inference adapter.

## Colab

Open notebooks/delta_qf_t4.ipynb using Google Colab, select T4 GPU, mount
Drive and supply market JSONL with matching manifest. Existing previous
Colab dataset can be reused if both files exist. A retrospective public
research download is explicitly opt-in subject to data usage permission.
Use the same run directory and settings to resume; if code, data, device or
configuration changes, use a new run. The optional US research download uses 36 fixed historical-request tickers (not a survivorship-free universe). Default T4 network: width 128, three layers, 963,091 parameters, batch size 8, 20 epochs max per fold. The GPU model and numerical training
do not require an HF token. Optional separate language-model training uses
an existing Colab secret HF_TOKEN; no credentials in source or outputs.
Do not use a broker unlock token as model/data authentication.

## Local verification

```sh
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 python -m unittest tests.unit.test_delta_qf tests.unit.test_causal_market_models -v
```

12 focused tests passed on CPU, including actual two-epoch training on a
clearly synthetic fixture. Synthetic loss does not establish real financial
accuracy. No market training completed in the planning environment; run the
notebook for genuine dataset-specific research metrics. Full Python/Rust/C++
tests were not re-run in this change.

## Subsequent priorities

1. Certified PIT equity panel, constituent/delisting universe, corporate-action
   validation, real release timestamps, macro/fundamental/news feature masks.
2. Add independent calibration, return/rank/vol ablations, cross-market tests,
   learned covariance, Student-t HMM/HSMM, and wider model comparison.
3. Train realistic portfolio simulator on net costs; no overlapping PnL.
4. Artifact loader/serving contract, reconciled self-learning store,
   protected holdout, promotion/rollback and shadow-only integration.
5. Domain-specific LOB, derivatives, credit and financial language models using
   appropriate real licensed data. No training every model on OHLCV alone.
