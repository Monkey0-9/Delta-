# DELTA Quantitative Research Gap Audit

**Review date:** 2026-12-21  
**Scope:** Repository implementation and locally observed artifacts, checked against the research map supplied in the conversation.  
**Status standard:** `VERIFIED` means the code path or artifact was inspected and/or run. `PRESENT_UNVALIDATED` means code exists but this review did not establish independent correctness, data suitability, or deployment integration. `GAP` means no corresponding implemented and verified workflow was found in the inspected paths. `BLOCKED` means required data, license, infrastructure, or external access is absent.

This is a bounded research-system audit, not a full code, security, legal, model-risk, or production certification of every repository file.

## Executive findings

1. DELTA already has broad classical quant, forecasting, portfolio, risk, execution, regime, data, and language-model code. Breadth should not be confused with integrated capability.
2. The initial market-history artifact contains about three years. A subsequent explicit 1926–2026 Yahoo request retrieved 192,839 rows over 28 instruments, with earliest actual observation 1980-03-17. A separate Kenneth French research market series contains 26,360 observations from 1926-07-01 to 2026-10-30. This is a reconstructed research wealth index from published market returns, not executable quotes or a historical point-in-time vintage. Neither source supports a 300-year claim.
3. The first local training output was superseded after review found that the neural validation segment had inadvertently been included in neural training. A corrected one-epoch cycle was rerun in `artifacts/local_training_run_20261221_corrected/`; its median out-of-sample price-forecast R² versus persistence was negative for every leaderboard model. No model is execution eligible.
4. The separate Markov regime evaluation beat a one-regime Gaussian log-likelihood baseline on 18/28 instruments. This tests distribution fit, not strategy profitability.
5. No inspected evidence demonstrates validated RL policy learning, neural options pricing, learned covariance deployment, production LOB learning, or PIT credit-risk model training.
6. Colab execution remains unverified: no authenticated Colab runtime was available. A notebook and local artifacts do not establish a remote run.

## Inventory against the supplied research map

| Area | Repository evidence | Status | Main missing evidence or capability |
|---|---|---|---|
| CAPM / APT / Fama–French / Carhart | `quant/factors/`, `quant/factors/full_library.py`, `portfolio/factor_exposure.py`, `research/real_loop/factor_risk.py` | PRESENT_UNVALIDATED | A single PIT cross-sectional return panel, point-in-time constituents/fundamentals, benchmark attribution, and leakage-safe walk-forward report were not established here. |
| Cross-sectional ML ranking | OLS, Ridge, Lasso, Random Forest and Gradient Boosting in `quant/forecasting/models.py`; cycle in `scripts/train_all_models_week.py` | VERIFIED, WEAK RESULT | Local cycle has 37 individual series, not a broad same-date cross-section; best median R² was Lasso −0.00612, with 10/37 persistence wins. No net portfolio return evidence. |
| LSTM / Transformer / TCN / NLinear / GRU | `quant/forecasting/deep.py`; corrected checkpoints in `artifacts/local_training_run_20261221_corrected/` | VERIFIED RESEARCH RUN | One epoch only. Corrected median test R² was negative for each model; no promotion evidence. Checkpoints are per instrument and do not constitute a deployed serving model. |
| CAPM dynamic beta / neural factor model / GNN factors | Regime, factor and graph utilities exist in several packages | GAP for integrated validation | No verified dynamic beta + factor ranking training pipeline or finance graph neural model in the inspected execution path. |
| BSM | `quant/derivatives/bsm.py`; `tests/execution/test_matching.py` | VERIFIED CORE CASES | Put-call parity and finite-difference delta/gamma/vega/theta checks with dividend yield pass. Invalid domains now fail closed; zero-vol pricing uses the deterministic forward intrinsic limit. Broader independent reference coverage remains outstanding. |
| Heston, SABR, local vol, neural surfaces, neural MC | No validated training or benchmark path identified | GAP / BLOCKED | Requires option-chain/surface data with timestamps and license, no-arbitrage validation, calibrated classical baselines and independent price/Greek tests. |
| Portfolio optimization | `quant/portfolio/optimizer.py`, `portfolio/factor_optimizer.py`; MVO, HRP, risk parity, Black–Litterman, maximum diversification, scenario CVaR | PRESENT; core input checks verified | Covariance inputs require matching labels, finite symmetric PSD values, and are aligned by asset labels. EW covariance returns asset-labeled symmetric output. Unsupported constraint types fail closed. CVaR now accepts aligned scenario returns and solves a long-only empirical expected-shortfall linear program; transaction costs remain unsupported and explicitly rejected. End-to-end learned alpha/covariance + realistic cost/impact evaluation remains absent. |
| VaR / CVaR / GARCH / regimes | `risk/analytics/var.py`, `quant/risk_engine.py`, `quant/forecasting/volatility.py`, `quant/regime/` | PRESENT_UNVALIDATED; regime eval VERIFIED | Need rolling conditional-coverage/backtesting, exceptions, tail calibration and stress validation by asset/regime. Current Markov result is likelihood only. |
| Credit PD / LGD / portfolio credit | Credit concepts and general finance tooling exist; no verified PIT labeled credit dataset/trainer found | GAP / BLOCKED | Needs legally usable event-level borrower histories, outcome definitions, censoring treatment, fairness and calibration controls. Equity daily bars cannot substitute. |
| LOB / microstructure / execution | `execution/matching/`, `execution/algorithms/`, `execution/impact/`, `research/microstructure/`, Rust/JVM paths | PRESENT_UNVALIDATED | Simulator and algorithms exist, but no licensed historical L2/L3 training data or demonstrated sim-to-live model benchmark. Daily OHLCV cannot validate queue position, VPIN or market making. |
| Optimal execution | Almgren–Chriss and impact classes exist (`execution/algorithms/almgren_chriss.py`, `execution/impact/model.py`) | PRESENT_UNVALIDATED | Needs venue-calibrated costs, event replay and realistic latency/fill testing. |
| ARIMA / Kalman / HMM / Markov | `quant/forecasting/timeseries.py`, `quant/regime/`, `world_model/probabilistic_world.py` | PRESENT; one world-model evaluation VERIFIED | Broader baselines and repeated walk-forward tests remain outstanding. |
| NLP / LLM / filings | `finance_model/`, `data/news/`, `delta_os/osint/`; existing Qwen adapter report | RESEARCH ARTIFACT VERIFIED | Adapter used 658 examples marked `SYNTHETIC_OR_UNVERIFIED_RESEARCH_ONLY`; no verified financial factuality or alpha result. News/filings require event-time licensing and point-in-time availability. |
| NCM | Deterministic implementation in `finance_model/ncm/` | PRESENT | NCM is software, not a trainable neural model. Existing smoke metrics do not show factual superiority. |
| RL portfolio / execution / market making | No verified PPO/SAC/DQN trained policy workflow found in inspected paths | GAP | Must first define a calibrated simulator, action constraints, costs, offline evaluation and safety proofs. Literature volume is not evidence of live efficacy. |
| GAN / diffusion scenarios | No verified trained generative-market model path found in inspected paths | GAP | Synthetic output could support adversarial stress only; it must never be treated as real-market evidence. |
| Quantum finance models | No verified quantum training path or quantum dependency found | GAP / NOT PRIORITY | No project use case, data, hardware, or reproducible baseline established. |
| Global data and calendars | PIT metadata loader, global calendar code and hashed dataset artifacts exist | PARTIAL | Timestamp ordering is checked; source authenticity, licensed use, historical symbol membership, corporate-action correctness and survivorship are not proven by that check. |
| Colab / week training | Generator and notebook exist; local cycle works | LOCAL VERIFIED, COLAB UNVERIFIED | Colab page could not be controlled from this session. A 168-hour uninterrupted hosted runtime is not guaranteed. |

## Local run evidence

### Forecasting cycle

Command:

```text
python -m scripts.train_all_models_week --device cuda --epochs 1 --days 0.00001 --cycles 1 --cycle-sleep-s 0 --out-dir artifacts/local_training_run_20261221
```

Hardware: NVIDIA GeForce RTX 3050 Laptop GPU, CUDA.  
Dataset histories: 9 Alpaca IEX series and 28 global series; 37 evaluated series.  
Corrected artifact: `artifacts/local_training_run_20261221_corrected/ledger.json`. The earlier `artifacts/local_training_run_20261221/ledger.json` is superseded and must not be used for neural model comparison.

Median out-of-sample R² versus persistence:

| Model | Median R² | Persistence wins / 37 | Mean direction accuracy |
|---|---:|---:|---:|
| Lasso | -0.00612 | 10 | 0.4926 |
| Ridge | -0.00738 | 8 | 0.4943 |
| NLinear | -0.02633 | 6 | 0.4914 |
| Random Forest | -0.04898 | 5 | 0.4867 |
| Gradient Boosting | -0.09133 | 0 | 0.4934 |
| LSTM | -0.11355 | 0 | 0.5084 |
| TCN | -0.12117 | 3 | 0.5030 |
| GRU-Attention | -0.19098 | 2 | 0.4877 |
| Transformer | -1.15375 | 0 | 0.4940 |

These are one-step price-forecast metrics. They do not include a strategy, transaction costs, market impact, capacity, or statistical uncertainty. All leaderboard rows correctly retain `execution_eligible=false`.

### Regime model

Command:

```text
python -m scripts.train_world_model_global --dataset artifacts/datasets/global_exchanges_ohlcv_pit.jsonl --output artifacts/local_training_run_20261221/world_model_global_eval.json --iters 15
```

Result: 28 instruments; the 3-state Markov model beat the single-regime Gaussian log-likelihood baseline on 18 (0.6429). Artifact: `artifacts/local_training_run_20261221/world_model_global_eval.json`. `execution_eligible=false`.

### Existing finance adapter

`artifacts/finance_model/research_global_3ep_20261220/full_training_report.json` records 658 train, 47 validation and 46 test examples, 495 optimizer steps and test response-token loss 0.8712. Provenance is explicitly synthetic or unverified. FINBench v2 adapter pass rate was 8%, same as base in the recorded evaluation. This does not establish market reasoning or financial performance.

## Implementation corrections made during this review

- The local cycle trainer now constructs correctly sized causal test windows for each forecast origin.
- Neural training uses only the training partition; validation is used for epoch selection and never included in the training observations. The first contaminated run is retained but superseded by the corrected cycle.
- BSM input validation now rejects non-finite inputs, non-positive spot/strike and negative expiry; zero volatility is priced with the deterministic limit. Finite-difference Greek checks were added.
- Portfolio optimization now fails closed when an advertised constraint other than `LONG_ONLY` is supplied, instead of silently ignoring it. Mean-variance results report the same transaction costs deducted by the objective and reject invalid cost rates or incomplete previous weights.
- Covariance inputs are checked for label alignment, finite values, symmetry and positive semidefiniteness; tiny round-off negative eigenvalues are corrected. Exponentially weighted covariance output now carries the original asset labels instead of timestamp/asset MultiIndex rows.
- Maximum diversification is implemented as a long-only diversification-ratio objective. CVaR portfolio optimization accepts scenario returns through a new keyword argument and has analytical regression tests for opposing scenarios and fractional tail probability mass. Black–Litterman relative views are encoded as selected-group average minus complement average and use linear solves; view assets/confidence are validated.
- VaR/CVaR estimators reject non-finite and multidimensional return input; historical CVaR validates confidence, and multi-horizon scaling validates its horizon and daily risk input.
- Fixed deterministic-return risk understatement: Gaussian VaR/ES and Cornish–Fisher VaR now return the negative mean for negligible dispersion. Previously a constant loss series produced zero risk. Regression checks compare all six historical/Gaussian/Cornish–Fisher estimators on constant losses, zeros, and gains. The targeted risk and optimizer selection passed 44 tests after this change (existing pytest `asyncio_mode` warning remains).
- Classical estimators fit the training split, record validation error, and refit on train plus validation before test scoring; test rows are not used for fitting.
- The single-regime Gaussian comparison is estimated on training returns, not validation plus training returns.
- The trainer defaults to the requested week duration, labels optional LLM work honestly, fails if no dataset has enough history, and does not infer execution eligibility from one holdout score.
- The Colab notebook uses module-based invocation, Drive-backed logs and state, unique cycle folders, and explicit research-only disclosures. Remote execution remains unverified.

Verification performed in the development environment: the latest focused derivatives, optimizer, portfolio and risk selection passed 60 tests; notebook JSON and Python 3.11 syntax checks passed; `git diff --check` passed. One broader test collection attempt was blocked because `.venv-delta-fm` does not contain `defusedxml`. Pytest also reports an unknown `asyncio_mode` option in that environment.

## Priority gap register

| Priority | Gap | Why it blocks meaningful progress | Completion evidence needed |
|---|---|---|---|
| P0 | Licensed, PIT, survivorship-aware datasets | Model comparisons are not decision-grade if history and universe membership are not trustworthy. | Dataset manifest with source/rights, point-in-time joins, delisted names, corporate actions, stable IDs, quality checks and reproducible hashes. |
| P1 | Cross-sectional factor benchmark | The current training cycle is mainly per-instrument price forecasting and does not test the supplied tree-ranking hypothesis. | Broad same-date PIT panel; equal-weight, linear/factor and tree baselines; purged walk-forward; neutralization; net-cost portfolio metrics; untouched final period. |
| P1 | Strategy-level economics | Forecast scores are disconnected from achievable portfolio performance. | Event-driven backtest with spread, fees, slippage, impact, borrow/funding, constraints and uncertainty/statistical correction. |
| P1 | Independent math and financial invariants | Existing code presence does not guarantee correct prices, Greeks, accounting, covariance or risk. | Analytical/differential/property tests and independently sourced reference cases. |
| P1 | Trained credit and derivatives models | The supplied map includes tasks unsupported by current labeled data. | Licensed option chains or credit event histories, baselines, calibration, no-arbitrage/fairness validation and holdout reports. |
| P2 | L2/L3 market data and execution calibration | OHLCV cannot establish queue, toxicity, market-making or execution efficacy. | Licensed event data, calibrated replay, realistic latency and adverse-selection evaluation. |
| P2 | Model registry promotion and monitoring | Research checkpoints do not automatically provide reproducibility, safe deployment or rollback. | Artifact/data/config hashes, champion/challenger criteria, monitored shadow run, rollback evidence. |
| P3 | RL, market generators, quantum models | High complexity without sufficient data or proven baseline need. | Only consider after P0/P1 gates; show a testable use case and simpler-baseline failure first. |

## Research source checks

- Khan, *Machine Learning in Quantitative Finance: A Systematic Review of Methods, Applications, and Open Challenges (2015–2025)*, SSRN 6562398. This is a working paper/review; its reported 227-study taxonomy is not itself a DELTA benchmark. [SSRN record](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=6562398)
- Simonian and Bilokon, CFA Institute Research Foundation, “Chapter 5: Deep Learning.” It describes derivatives, microstructure, risk, portfolio and governance applications. It is an overview, not proof that every cited technique is production-effective in this project. [CFA Institute chapter](https://rpc.cfainstitute.org/research/foundation/2025/chapter-5-deep-learning)
- Zhang and Zohren, *Deep Learning in Quantitative Trading*, Cambridge University Press, 2025. It covers robust financial training workflows and applications to momentum, portfolio optimization and microstructure. [Cambridge title](https://www.cambridge.org/core/books/deep-learning-in-quantitative-trading/C39DE06D255470F6232BC97E2E5474E7)
- Park, “Joint Return and Risk Modeling with Deep Neural Networks for Portfolio Construction,” arXiv:2603.19288. The abstract reports a 36.4% annual return and Sharpe 0.91 in that paper's 10-equity experiment. Treat it as an author-reported result pending independent reproduction; it is not transferable to DELTA's different data or costs. [arXiv record](https://arxiv.org/abs/2603.19288)
- Bongiorno, Manolakis and Mantegna, arXiv:2507.01918, describes end-to-end minimum-variance learning with covariance cleaning. The paper's existence does not establish that this method is suitable for DELTA without reproduced baselines. [arXiv record](https://arxiv.org/abs/2507.01918)

The user-provided 2026 claims about live deployments, contest returns, broad market statistics, and newer papers should each receive a primary-source and reproduction check before inclusion in any research conclusion. Reported backtest returns are not portable without matching data, universe, costs, dates, and selection protocol.

## Release-readiness snapshot

| Gate | Status | Evidence / blocker |
|---|---|---|
| A — Financial correctness | NOT ESTABLISHED | This review did not independently validate all pricing, accounting, risk and order invariants. |
| B — Data integrity | PARTIAL / BLOCKED | PIT ordering and hashes exist; license, authenticity, survivorship and century-scale coverage not established. |
| C — Model validity | FAIL for current forecasting promotion | Local model median R² values were all negative; no model is execution eligible. |
| D — Risk containment | NOT ESTABLISHED HERE | Risk controls exist, but exhaustive bypass and native-path testing not repeated in this review. |
| E — Execution reliability | NOT ESTABLISHED HERE | No new complete broker/FIX chaos and reconciliation acceptance run was performed. |
| F — Security | NOT ESTABLISHED HERE | No complete dependency, secret, artifact, API and threat-model audit was performed. |
| G — Performance | PARTIAL | One local GPU training cycle ran; no workload SLO, latency distribution or soak evidence. |
| H — CLI/TUI | NOT ESTABLISHED HERE | No full interaction-path acceptance run in this review. |
| I — Operational resilience | BLOCKED | No observed 168-hour or reconnect recovery run in Colab. |
| J — Reproducibility | PARTIAL | Dataset hash and training ledger exist for the local cycle; independent clean-room reproduction not performed. |
| K — Documentation | PARTIAL | Notebook and this gap audit improve accuracy; other repository claims require full audit. |
| L — External readiness | BLOCKED | Data licenses, legal/regulatory review and independent approvals are absent. |

**Conclusion:** DELTA has substantial quantitative software and research scaffolding. The evidence does not establish institutional production readiness, live promotion, comprehensive century-scale global coverage, or superiority. The century-scale US research-index experiment below does not remove the need for point-in-time cross-sectional data and cost-aware strategy evaluation.

## Repository issue sweep and current training status — 2026-12-23

- GitHub issue search for `repo:Monkey0-9/Delta- is:open` returned no open issues. This is a snapshot of issues visible to the linked GitHub account, not proof that no private or inaccessible tracker exists.
- The checked-out branch is `main`. The workspace already contained user changes in the quant math, historical dataset, trainer, notebook, tests, and this audit; those changes were preserved.
- The explicit Yahoo century request contains 192,839 rows across 28 requested symbols, but actual coverage starts in 1980 and one nonpositive-price futures series is quarantined. It is not 100 years of global stock history. The French factor-derived wealth series reaches 1926, but it is one reconstructed US research index, not constituent stock quotes or executable prices.
- The validated Yahoo research run completed 27 non-quarantined instruments and saved 270 model artifacts (10 per instrument: five neural forecasters, four classical forecasters and one regime model). Its forecast leaderboards remain research-only; the checked run's reported median persistence-relative R² is negative for the listed families. Forecast accuracy does not establish positive returns after costs.
- Existing French saved-artifact verification is PASS. The Yahoo saved-artifact reproduction is performed separately by `scripts.verify_training_artifacts`; it reproduces an existing holdout and does not provide a new independent holdout.
- No public open GitHub issues were found to close. Material work remains blocked on licensed point-in-time global constituent histories, corporate-action and survivorship data, option surfaces, credit outcomes, L2/L3 event feeds, cross-sectional walk-forward strategy evaluation, venue-calibrated costs, independent validation and operational approvals. Models remain execution-ineligible.
- Financial language-model fine-tuning is present and has a completed 3-epoch LoRA run in `artifacts/finance_model/research_global_3ep_20261220/`. The adapter trained on 658 of 814 source rows grouped into only 37 training prompt families; source labels are `SYNTHETIC_OR_UNVERIFIED_RESEARCH_ONLY`. CUDA LoRA completed, while 4-bit QLoRA did not run because `bitsandbytes` was unavailable. Reported held-out losses improved over the configured baseline, but all eight exchange evaluations are `UNAVAILABLE`, and this is not evidence of trading alpha or grounded financial reasoning.
- The financial FM, synthetic SFT corpus, NCM benchmark, global forecasters and Markov regime models are separate systems. A “complete projection” would require defining target variables and separately licensed/validated datasets for each domain; the current equity/OHLCV data cannot train options, credit, LOB execution or grounded filing analysis. No claim of a universal model is supported.

## Century-history training follow-up — 2026-12-21

### Data and a reproduced ingestion defect

- An explicit Yahoo request for 1926-12-21 through 2026-12-21 retrieved 192,839 daily rows over 28 instruments. Earliest actual observation: 1980-03-17. Dataset: `artifacts/datasets/yahoo_century_request.jsonl`; SHA-256: `b4f9c969911ccb4619349d3b12f0457a4b835688094695996e5ffe5467324909`.
- **P1-DATA-NEGATIVE-CLOSE:** The importer omitted nonpositive closes. A direct Yahoo request reproduced the missing CL=F close of approximately -37.63 on 2020-04-20. Deleting it misrepresents a material market event. The current log-return forecasters cannot represent negative prices. The importer now quarantines the whole affected series; training respects manifest quarantine status. Original evidence is retained, but CL=F is excluded from benchmark conclusions and subsequent training. Regression: `tests/unit/test_historical_dataset_request.py`.
- `scripts/build_french_market_history.py` retrieved 26,360 daily factor observations from 1926-07-01 through 2026-10-30. It reconstructs a research wealth index by compounding `(Mkt-RF + RF)/100`, not stock quotes. Source archive SHA-256: `22ddbe90cb8a14084074524f6c5c2b7d64f79ae31c7575143cefc0e68e0199fa`; dataset SHA-256: `4334af3fd63d511cfd6b0d156dbf73bb08a21a32f8745ad86e35509ebfca305b`. Archive and manifest are retained under `artifacts/datasets/french_market_history.*`.
- Both are retrospective current vintages. Availability timestamps are explicitly modeled. PIT verification and execution eligibility remain false. Yahoo current-symbol selection, adjusted prices, futures rolls, and London quote units need further normalization. No redistribution rights or licensing certification is claimed.

### Executed training and saved-model verification

Commands use `.venv-delta-fm/Scripts/python.exe -m` locally:

```text
scripts.train_all_models_week --dataset artifacts/datasets/french_market_history.jsonl --cycles 1 --epochs 3 --device cpu --out-dir artifacts/french_century_training_20261221
scripts.verify_training_artifacts --dataset artifacts/datasets/french_market_history.jsonl --run artifacts/french_century_training_20261221
scripts.train_all_models_week --dataset artifacts/datasets/yahoo_century_request.jsonl --cycles 1 --epochs 3 --device cuda --out-dir artifacts/yahoo_validated_training_20261221
```

- The French run exited 0 and trained five neural forecasters, four classical regressors, and a three-state Markov-switching model. Training ends 1984-12-21 and validation ends 2005-11-14. Classical candidates record validation results before refitting on train plus validation. Neural models use three epochs with validation-selected checkpoints; this is not convergence evidence.
- All ten French artifacts were reloaded and reproduced recorded holdout metrics: `artifacts/french_century_training_20261221/artifact_verification.json` records hashes and PASS. This reproduces an existing experiment; it is not new selection or independent market validation.
- French persistence-relative test R2: Lasso 0.00223, GRU-attention 0.00091, LSTM 0.00024; six other forecasters were negative. Markov-switching likelihood gain over its training-fitted Gaussian baseline: 1494.8873. These are not trading returns.
- Initial Yahoo run: 28 instruments and 140 neural checkpoints, but process exit code 1 without a traceback. `artifacts/century_request_training_20261221/research_summary.json` visibly records this failure; raw ledger retained. All nine forecast families have negative median persistence-relative R2 across the 27 non-quarantined instruments.
- Fresh Yahoo run: excludes CL=F and saves classical/regime artifacts too. Read completion and verification status from `artifacts/yahoo_validated_training_20261221/` and its sibling log; this command listing is not completion evidence.
- Trainer improvements: explicit dataset arguments, actual coverage, atomic progress and ledger writes, manifest-hash checks, and restricted-weight neural restoration into an explicitly configured architecture. Checkpoints remain inference artifacts, not optimizer-resume state.

### Verification and remaining scope

- 33 tests passed across initial import tests, portfolio math, and canonical E2E. Another 19 safety, kill-gate, sentinel-recovery, and WAL-crash-recovery tests passed. Five neural save/reload tests passed, plus the subsequent negative-price regression: 58 distinct tests. Repeated executions are not counted again.
- The checkpoint-test environment reports an unknown `asyncio_mode` pytest option because its optional async plugin is absent. This warning was not suppressed.
- Colab notebook regenerated and code syntax checked. It requests both sources and defaults to one bounded cycle. Colab execution was not performed. Updated local repository files must be supplied because changes have not been pushed.
- Price histories do not provide labeled credit defaults, option surfaces, order-book events, or an LLM text corpus. LLM/NCM fine-tuning, unsupported model families, optimizer-state recovery, 24/7 soak evidence, independent holdout governance, and live deployment remain open. No model was promoted; live trading remains disabled.

## Neural training improvements — 2026-12-23

- Added bounded batch inference to all five sequence forecasters and integrated it into the historical trainer, model benchmark and checkpoint verifier. Regression tests establish scalar agreement and causal target boundaries. Existing ledger comparisons remain exact: the verifier retries original scalar inference when batch-kernel rounding changes a recorded metric.
- Completed the previously interrupted Yahoo artifact reproduction: 270 artifacts across 27 non-quarantined instruments reproduce the original ledger. Evidence: `artifacts/yahoo_validated_training_20261221/artifact_verification.json`, status `PASS`. This verifies saved models, not market profitability.
- Financial LoRA training now rejects empty supplied splits, ambiguous row formats and shared inputs across train/validation/test before loading weights. With validation supplied, it checkpoints each epoch, restores the lowest-validation-loss adapter, and supports early stopping. A real miniature training test confirms that worsening validation stops training and the exported adapter exactly equals the earlier best checkpoint. Input checks do not detect semantic paraphrases or establish source chronology.
- Added a reusable expanding-window evaluation and CLI covering LSTM, Transformer, TCN, NLinear and GRU-attention. Validation and test targets are separated by explicit gaps, with gap observations used only as historical context. Each fold trains new networks and chooses among them and persistence using validation MSE. Previously examined historical periods remain reused research data, not independent untouched holdouts.
- The three-fold, three-epoch French index run completed on all 26,360 observations. Its 10,542 disjoint one-step test targets span 1984-12-27 through 2026-10-30. Aggregate persistence-relative R²: GRU-attention `0.000499`, Transformer `-0.000509`, TCN `-0.001095`, LSTM `-0.017235`, NLinear `-0.017527`. The validation-selected rule achieved `-0.000529`; it selected GRU-attention, Transformer and persistence for successive folds. These small differences do not establish a robust edge or net returns. Evidence: `artifacts/reports/neural_walk_forward_french_20261223.json`.
- The combined focused regression suite passed 69 tests. The environment still reports its existing unknown `asyncio_mode` option warning. Usage and limitations are documented in `docs/FINANCIAL_NEURAL_MODELS.md`.
