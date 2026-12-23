# Financial neural training and evaluation

DELTA has two distinct neural workflows: five numerical sequence forecasters
and a financial language-model adapter. Their evaluation results are research
evidence. Neither workflow grants order execution authority.

## Numerical forecasting

`quant/forecasting/deep.py` implements LSTM, Transformer, TCN, NLinear and
GRU-attention forecasters. Training fits scaling on the training partition,
uses causal features and selects weights by chronological validation error.

`predict_history(series, start=...)` evaluates rolling one-step forecasts in
bounded batches. The prediction for observation `i` uses only
`series[i-lookback:i]`. Earlier test observations become context as time
advances. This is not a recursive projection from a single forecast origin.
`predict_windows(...)` accepts an explicit `(samples, lookback)` matrix.

For validation separated from training by a gap, `fit` accepts an explicit
`validation_context` containing exactly `lookback` historical observations
immediately preceding the validation segment. These observations supply
context; they do not affect fitted scaling or become validation targets.

### Walk-forward evaluation

```powershell
.\.venv-delta-fm\Scripts\python.exe -m scripts.evaluate_neural_walk_forward `
  --dataset artifacts/datasets/french_market_history.jsonl `
  --output artifacts/reports/neural_walk_forward_french_new.json `
  --folds 3 --epochs 3 --device cpu
```

Use a fresh output path for every run. To restrict a global dataset, supply
`--instrument NYSE:SPY`; repeat the option for additional instruments.

The first fold uses half the available observations for training and 10% for
validation, with a configurable gap at each boundary. The remaining history
is divided into consecutive, disjoint test periods. Each later fold expands
the training history and moves validation forward. It can use earlier test
periods once those periods have passed.

Each fold fits all five networks from fresh initialization. Persistence
participates in validation selection and wins exact ties. Reports include
individual forecast errors, selected-candidate errors, direction accuracy,
date boundaries, seeds, dataset and source hashes, and quarantine exclusions.
A zero-error persistence denominator produces an unavailable (`null`) relative
R², rather than an invented finite score. Aggregation stays within each
instrument's currency and units. Nominal-price squared errors can be dominated
by higher-price periods; inspect individual folds as well as aggregate scores.
Direction accuracy uses an exact three-way sign match (down, unchanged, up).
Persistence predicts unchanged, so this statistic is not a trade hit rate or
a standalone comparison of directional trading systems.

The command writes progress atomically and records failures. It never marks a
model execution-eligible. It reports forecast performance without estimating
spread, fees, market impact or profit. Reusing previously examined historical
data does not create an independent untouched holdout.

### Existing checkpoint reproduction

```powershell
.\.venv-delta-fm\Scripts\python.exe -m scripts.verify_training_artifacts `
  --dataset artifacts/datasets/yahoo_century_request.jsonl `
  --run artifacts/yahoo_validated_training_20261221
```

The verifier evaluates saved neural checkpoints in batches and compares
metrics to the original ledger. If float32 batch-kernel rounding changes a
recorded metric, it retries that model with the original scalar evaluation.
The comparison stays exact; no acceptance tolerance is widened. Only use
trusted locally produced artifacts, since classical joblib models contain
executable serialized objects.

### Measured inference throughput (2026-12-23)

Existing SPY checkpoints were evaluated over 512 forecast origins on one CPU
thread. Median times over three repetitions were:

| Model | Scalar seconds | Batched seconds | Speedup |
|---|---:|---:|---:|
| Transformer | 0.5284 | 0.06328 | 8.35x |
| LSTM | 0.4068 | 0.03656 | 11.13x |
| TCN | 0.5373 | 0.04036 | 13.31x |
| NLinear | 0.08378 | 0.0005393 | 155.34x |
| GRU-attention | 0.5838 | 0.01442 | 40.48x |

Maximum absolute forecast difference was approximately 0.0000484 price units
for Transformer/LSTM and zero in this sample for the other networks. These
are local wall-clock measurements during other jobs, not a production SLO.
Evidence and reproduction script are saved as
`artifacts/reports/neural_inference_benchmark_20261223.json` and `.py`.

## Financial language-model fine tuning

`finance_model/training/qlora.py` trains LoRA adapters, using four-bit QLoRA
when the installed runtime supports it. Actual precision and quantization
mode are recorded in the run manifest.

Before loading weights, the trainer rejects empty supplied splits, ambiguous
example formats, and identical inputs across training, validation and test
after whitespace normalization. The input-overlap check also catches a shared
prompt paired with different answers. It does not detect paraphrases, shared
source documents, or time leakage; callers must enforce those split rules.

When validation is supplied, the trainer evaluates and checkpoints each epoch,
restores the checkpoint with the lowest validation loss, and stops after the
configured number of unimproved evaluations (`early_stopping_patience`,
default 3). It retains at most two training checkpoints. The final test loss
is evaluated after checkpoint selection; test data never participates in
selection. Without validation, the final epoch is saved and selection metadata
is unavailable. Response and padding masks are preserved throughout training.

The bundled research command is:

```powershell
.\.venv-delta-fm\Scripts\python.exe -m scripts.train_full_project `
  --epochs 3 --local-files-only `
  --output artifacts/finance_model/validation_selected_new
```

Set `--early-stopping-patience` to change the number of unimproved validation
epochs allowed. Missing training dependencies are recorded as a failed run.

Despite its historical name, this command fine tunes one language-model
adapter. It does not train every quantitative subsystem. Its bundled examples
are marked `SYNTHETIC_OR_UNVERIFIED_RESEARCH_ONLY`; loss reduction on them does
not demonstrate financial factuality or trading skill. Licensed, grounded
financial texts and independent task evaluations remain necessary.

## Data limits

The French dataset is a reconstructed US market wealth index derived from
published factor returns. It covers approximately a century but supplies no
historical constituent quotes. The Yahoo century request contains much shorter
global symbol histories and a quarantined futures series. Both are current
retrospective vintages with modeled availability timestamps. Neither supplies
verified historical point-in-time coverage of all world markets.

Options, credit, order-book execution, and filing analysis each require suitable
data and separate validation. The current daily-price datasets do not establish
these capabilities.
