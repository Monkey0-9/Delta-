# Finance training and global evaluation

The finance adapter and the numerical forecasters solve different problems.
Language-model loss measures prediction of response tokens; it does not measure
trading returns, factual accuracy, or superiority to another financial model.
Both workflows below produce research results with execution eligibility disabled.

## Completed local research runs

### 1. Bounded 32-step baseline (`artifacts/finance_model/research_global_20261220/full_training_report.json`)
Records a 32-optimizer-step run of Qwen3-0.6B-Base on the existing corpus (CUDA, bf16, ordinary LoRA).

### 2. Full 3-epoch GPU run (`artifacts/finance_model/research_global_3ep_20261220/full_training_report.json`)
Records a 3-epoch (495-optimizer-step) run on NVIDIA GeForce RTX 3050 6GB (CUDA, bf16, ordinary LoRA; 4-bit QLoRA unavailable) using the same deduplicated grouped splits (658 train / 47 validation / 46 test from 814 raw rows).

Measured response-token losses:

| Measurement | 32-step Loss | 3-epoch Loss |
| --- | ---: | ---: |
| Base model, validation | 4.089071 | 4.089071 |
| Adapter, validation | 3.196863 | 2.131253 |
| Adapter, test | 1.972233 | 0.871194 |
| Adapter, train | 1.700976 | 0.144268 |

### 3. FINBench v1 & v2 inference evaluation (`artifacts/finance_model/research_global_3ep_20261220/finbench_eval.json`)
Measured greedy decoding (`scripts/eval_finbench_llm.py`) on CUDA:
- **FINBench v1 (12 cases):** Base `8.33%` pass rate (`0.083` evidence coverage) -> 3-epoch Adapter **`50.0%`** pass rate (`0.500` evidence coverage).
- **FINBench v2 (25 institutional cases):** Base `8.0%` (`0.320` evidence coverage) vs 3-epoch Adapter `8.0%` (`0.300` evidence coverage) — confirming the 0.6B synthetic-corpus adapter does not yet cover deep microstructure, crisis replay, or anti-abuse domains.

## Global 8-exchange PIT evaluation & World Model

- **Dataset (`scripts/build_global_market_dataset.py` -> `artifacts/datasets/global_exchanges_pit.jsonl`):** 11,895 PIT-metadata-checked daily bars (3y `yfinance` history with SHA-256 hashes and local exchange-close timestamps via `GlobalExchangeCalendar` covering NYSE, NASDAQ, HKEX, CME, LSE, TSE, SSE, and SZSE).
- **17-model extended forecaster benchmark (`artifacts/global_forecasts_extended.json`):** Compares persistence, train mean, OLS, Ridge, Lasso, Huber, Random Forest, Gradient Boosting, Ensemble, Quantile Median, AR, LSTM, Causal Pre-Norm Transformer, Dilated Causal TCN, NLinear, GRU-Attention, and a validation-weighted Simplex Meta-Ensemble with split-conformal 90% intervals (`--extended`).
  - Causal Pre-Norm `TransformerForecaster` achieved the strongest mean test $R^2_{\text{OOS}}$ vs persistence (`-0.0070`, beating persistence on 6/16 instruments, e.g., `HKEX:9988.HK` at $+1.05\%$ $R^2_{\text{OOS}}$ and `0.568` directional accuracy).
  - Across validation-selected winners, 4/16 instruments (`NYSE:SPY`, `NYSE:JPM`, `NASDAQ:QQQ`, `HKEX:9988.HK`) beat persistence on held-out test MSE.
- **Probabilistic World Model (`scripts/train_world_model_global.py` -> `artifacts/world_model_global_eval.json`):** Log-space `MarkovSwitchingModel` (3 states) beat the single-regime Gaussian OOS log-likelihood baseline on 9/16 global instruments (including `+15.95` nats on `NYSE:SPY`, `+27.15` nats on `NASDAQ:QQQ`, `+41.84` nats on `NASDAQ:NVDA`).

## Repeat finance adapter training

From the repository root:

```powershell
.\.venv-delta-fm\Scripts\python.exe -m scripts.train_full_project --local-files-only --max-steps 32
```

Omit `--max-steps` to train for the requested `--epochs` (default 1). The default
output directory is unique to the run. An existing output directory is rejected.
Use `--prepare-only` to inspect splits, hashes, and coverage without loading weights.
The input files are `data/finance_sft/delta_finance_sft.jsonl` and
`data/finance_grounded/delta_finance_grounded.jsonl`.

Prompt tokens and padded tokens are excluded from response-only loss. EOS tokens
remain supervised. Examples that lose all response labels during truncation are
rejected. Raw `text` datasets instead use full-sequence language-model loss,
and the run manifest records that distinction.

## Evaluate supplied exchange histories

```powershell
python -m scripts.benchmark_global_forecasters --dataset PATH_TO_MARKET_JSONL --output artifacts/global_forecasts.json --epochs 20
```

Each JSONL row must include these fields:

| Fields | Contract |
| --- | --- |
| `venue`, `instrument_id`, `currency` | Nonempty strings; stable instrument identity and currency |
| `source_id`, `source_version`, `source_hash` | Nonempty provenance identifiers supplied with the source data |
| `event_time`, `published_time`, `available_time`, `decision_time` | ISO timestamps with explicit offsets, in this order |
| `close` | Finite positive numeric price, as known at that decision time |

Records are partitioned by venue and instrument. The next observation must occur
after the preceding decision time. Do not supply prices retrospectively adjusted
with information unavailable at that decision. Source authenticity, licensing,
corporate actions, calendar completeness and survivorship require independent
checks; the loader verifies metadata and temporal ordering, not those properties.

The runner compares persistence, training mean, OLS, ridge, lasso, random forest,
gradient boosting, an ensemble, median quantile regression, autoregression, LSTM
and Transformer models. All use the same 60/20/20 chronological partitions and
training-only scaling. Neural checkpoints and the selected model use validation
data only. Test results never determine selection. Results include per-instrument
MSE, MAE and direction accuracy. Raw price errors are not aggregated across
different currencies or price scales.

NYSE, NASDAQ, HKEX, CME, LSE, TSE, SSE and SZSE coverage is reported individually;
missing histories are `UNAVAILABLE`. Other supplied venue identifiers are also
supported as separate series. The numerical runner evaluates one-step price
forecasting, not transaction-cost-adjusted strategies. A single holdout provides
no statistical superiority guarantee and does not authorize deployment.

## Benchmark truthfulness

NCM now reports only measured latency, schema compliance and injection resistance
on its synthetic workload. Unmeasured factuality, hallucination, cost and memory
metrics are null and display as `UNAVAILABLE`. External models are not listed
unless actually evaluated. Historical reports containing the old hardcoded
comparison scores must not be used as evidence of model superiority.

FinBench requires a supplied model callable; it no longer substitutes reference
answers as model predictions. No current result establishes superiority to all
public or private financial models.
