# Institutional model research and controlled learning

This is a research foundation, not a production model certification. The
canonical order path remains unchanged. No benchmark establishes universal
99–100% market prediction accuracy or a proprietary firm's model stack.

## Implemented

- Enhanced HMM prediction and uncertainty now use forward filtering; explicit
  `posterior()` remains retrospective smoothing for research diagnostics.
- Statistical jump model with a fixed switching penalty, training-only
  normalization, deterministic restarts and prefix-terminal state decoding.
  State IDs are not probabilities and must not be interpreted as calibrated risk.
- Expanding walk-forward research harness: zero-return and historical-mean
  baselines, HMM conditional return estimates, jump penalties 0.5/2/8, optional
  LSTM, Transformer, TCN, NLinear and GRU-attention candidates. All are scored on
  next-observation log return. Neural losses still optimize price forecasts,
  not economic utility; that needs a separate target-aligned training upgrade.
- Each fold selects on elapsed validation only. Subsequent folds retrain with
  expanded histories; feedback flags test underperformance for new-data review.
  Reports never authorize promotion. No unattended live retraining is wired.
- A separate prequential adaptive expert ensemble learns weights only after
  each matching one-step outcome matures. It reports its adaptive test score
  independently from the frozen validation-selected strategy. The ordinal
  replay contract is not a live timestamped label adapter; fixed learning
  rate and clipped loss need independent economic validation.

Run with a provenance manifest matching the JSONL dataset:

```powershell
python -m scripts.evaluate_market_models --dataset artifacts/datasets/history.jsonl --output artifacts/reports/joint_market_models.json --include-neural --folds 3 --epochs 20 --device cuda
```

Remove `--include-neural` for statistical-only evaluation. Choose a new output
path for each run. The manifest is a hash/coverage check, not authentication of
the original vendor or proof of observed availability timestamps.

## Research candidates and prerequisites

| Domain | Candidate models | Mandatory independent evidence |
| --- | --- | --- |
| Daily regime | sticky HMM, Student-t HMM, HSMM, statistical jump model, Bayesian change point | filtered probabilities, stability by era, calibrated risk |
| Return and ranking | Ridge, boosted trees, TCN, PatchTST, TFT, probabilistic mixture of experts | PIT cross-section, purged forward returns, IC and costs |
| Order-book microstructure | logistic baseline, DeepLOB, causal TCN | licensed event/queue data, latency replay, adverse selection |
| Volatility and tails | HAR-RV, GARCH, Student-t, quantile networks | realized-volatility targets, pinball loss, tail coverage |
| Portfolio | constrained minimum variance/factor optimizer, risk parity, distributional forecasts | net turnover, capacity, realized risk and drawdown |
| News and filings | retrieval-grounded financial encoder and language model with LoRA | licensed timestamped text, citations, numerical verification, abstention |
| Derivatives and credit | classical analytical models, calibrated volatility surfaces, survival models | option chains/curves, ratings, defaults, settlement conventions |

No model may enter production simply because it fits a historical sample.

## Learning lifecycle (remaining integration)

1. Collect immutable features and predictions with model, schema, data vintage,
   decision time, and horizon. Resolve labels only after the horizon matures.
2. Reconcile execution outcomes with broker and ledger. Manual notes are not
   trusted training labels. Attribute signal, regime, feed, costs and fills.
3. Trigger offline candidate retraining when sufficiently sampled drift or
   calibration degradation is observed; rate-limit jobs. Freeze protected
   failures and holdouts; never train on an active test holdout.
4. Pre-register trials. Use timestamp-based nested purged walk-forward and
   embargo, train-only transformations, cost/impact/capacity simulations,
   block-bootstrap uncertainty and multiple-testing correction.
5. Evaluate champion versus challenger on new unseen data. Require risk,
   security, calibration, parity and latency gates plus signed human approval.
6. Shadow first; pin model/data artifact hashes, retain rollback, and retire
   on deterioration. Keep kill switch and all risk limits outside learning.

For a laptop with 6 GB VRAM, train bounded LSTM/TCN/GRU/small Transformers and
small LoRA adapters with gradient accumulation and early stopping; scale up
only after data and independent results justify the extra compute. Full
large-model pretraining and broad market microstructure training require
separate resources and licensed datasets.

## Acceptance targets (not measured outcomes)

- Prefix invariance, label maturity, no overlapping train/test target
  intervals, no stale/synthetic execution input, fail-closed risk in every test.
- Compare candidate net performance with simple baselines and current
  champion, across regimes and cost stress. Report confidence intervals,
  calibration, tail loss, turnover and latency (p50/p95/p99), not accuracy alone.
- Ground financial text in sources available at the query time; test retrieval,
  arithmetic, citations, abstention, and all untrusted-input boundaries.
