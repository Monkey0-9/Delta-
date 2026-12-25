# Trading styles and bounded research training

Run date: 2026-12-25. Status: **RESEARCH ONLY — execution ineligible**.

## Implemented controls

The terminal and bridge persist three independent preferences:

- Holding period: scalping, intraday, swing, positional, investment.
- Method: quant, momentum, fundamental, algorithmic.
- Instrument: equity, options, futures.

TUI autocomplete and palette expose these choices. The existing order safety
gates remain in force. Method selection does not arm AUTO. Derivative selection
blocks equity-only order, risk, quant, backtest, algo and training fallthrough.

Daily price research works through `/research`, `/quant`, `/backtest`, `/algo`
and the new `/train`. Fundamental overview routes to company data; fundamental
model fitting refuses price-only substitution. Algorithmic output remains a
template requiring independent validation and deployment.

## Actual training run

Command:

```powershell
python -m scripts.train_trading_styles --dataset artifacts/datasets/yahoo_century_request.jsonl --symbol NYSE:SPY --styles swing positional investment
```

Input: 8,531 local SPY daily observations, 1993-01-29 through 2026-12-18.
The dataset manifest matches its content hash. Its availability timestamps
are modeled, **not observed/PIT-verified**. Price-only labels exclude dividends.

Two standardized ridge candidates were selected using validation MSE. The
60/20/20 chronological partitions purge horizon-spanning labels and add a
one-bar embargo. Test labels do not overlap. Preprocessing is fitted without
test observations. The selected model is refitted only on pre-test labels.

| Profile | Forward bars | Test samples | Direction accuracy | Train-mean baseline accuracy | Beats baseline MSE |
|---|---:|---:|---:|---:|---|
| Swing | 5 | 341 | 53.96% | 58.36% | Yes |
| Positional | 20 | 85 | 63.53% | 68.24% | No |
| Investment | 60 | 28 | 75.00% | 75.00% | No |

None beats the baseline on directional accuracy. The largest accuracy is not
evidence of superior prediction: it matches the baseline and uses only 28
samples. Approximate 95% Wilson intervals are 48.65–59.18%, 52.92–72.97%, and
56.64–87.32% respectively; market dependence can make those intervals optimistic.

The reports also include long/cash return and drawdown **proxies**, charging an
assumed 10 bps per side. They are not executable fill simulations or certified
performance. Estimated latency, impact, dividends, tax and capacity are absent.

Measured fit/evaluation times were 140.76 ms, 9.03 ms and 9.69 ms; prediction
batch times were 0.25 ms, 0.22 ms and 0.25 ms. These are single local measurements,
exclude dataset loading, and make no claim about live order latency or p99.

Evidence and fitted parameters:
`artifacts/style_training/run-5b7fe9febcac465fbda5c721c8040060/`.
Each profile JSON records the dataset hash, split boundaries, model parameters,
baseline metrics, sample counts, assumptions and limitations.

## Remaining capability gaps

- Scalping/intraday: intraday/tick data, session-aware evaluation, enforced
  close-out policy and broker execution support.
- Fundamental training: timestamped historical filings and economic releases,
  release-lag and revision handling, and unseen-data validation.
- Options/futures: actual contracts, chain/expiry data, multipliers, margin,
  assignment/roll handling, risk limits and certified broker routing.
- Production models: untouched future holdouts, walk-forward/regime tests,
  cost/capacity stress, paper/shadow evidence and existing promotion controls.

This run does not train all strategy types, certify live execution, establish
99–100% accuracy, or establish a ranking against trading institutions. Reusing
this holdout to tune models would turn it into development data.
