# DELTA Institutional Quantitative AI — Master Engineering Plan

Date: 2026-12-26 | Status: proposed research and implementation program
Baseline: main d115e6039988c296ae64aa27ea063cda55b00ccc; draft PR #2 head d57b81341ea9c346bf3ccb3a403ead1ca6560364. This is a simulated 900-person organization design, not a claim that 900 engineers participated. No performance promises, live trading permission or claim of proprietary firm designs. The plan is to improve the existing DELTA, not rewrite it as a pile of disconnected demos.

## 1. Evidence and non-negotiables

- quant/forecasting/deep.py implements five real neural forecasters, but each accepts a single scalar price sequence, derives five causal window features, and fits MSE/Huber price prediction. It is not a multivariate, cross-sectional, multi-task probabilistic model.
- core/canonical_pipeline.py generate_alpha and forecast_return use hand-weighted momentum/RSI, fixed beta=1, annualized alpha scaling and fixed tail probability 0.0228. detect_regime is threshold based. These are heuristics, not learned/confidence-calibrated models.
- docs/model_training_and_global_evaluation.md reports 11,895 daily bars, 16 instruments and a best mean neural R² against persistence of -0.0070 (6/16 instruments positive); validation-selected winners beat persistence on 4/16. This is repository-reported, not independently reproduced. Modelled availability timestamps are not verified historical point-in-time provenance.
- Existing LoRA workflow is genuinely distinct from return prediction. Its documented 658/47/46 example split is too narrow for a universal financial reasoner claim.
- PR #2 provides causal HMM filtering, statistical jump model, common log-return evaluation and a prequential ensemble; eight narrow local tests passed at that stage. It is draft, not a certified live model. Review CI, re-run and reconcile existing research controls before integrating.
- Keep deterministic risk, OMS, limit enforcement, kill, credential handling and reconciliation independent of models. Humans approve activation; fallback for unavailable or unapproved inputs is no new risk. No LLM or adaptive model can bypass this.
- Before broad model work close prior audit issues: CI/security green, precise temporal and label semantics, actual fill/queue/cost simulator, non-overlapping PnL accounting, handling of pending/reconciled orders and explicit synthetic data provenance.

## 2. Domain architecture: one platform, multiple specialist models

The proposed umbrella name is DELTA-Q. It consists of causally joined numerical models and a separate finance reasoning model. All share versioned evidence, not indiscriminate end-to-end coupling.

| Service | Responsibilities | Existing anchor |
|---|---|---|
| Data plane | Immutable events, normalizer, security master, corporate actions, vintage lineage | data/{tick_pit,quality,market,security_master,providers} |
| Feature/label plane | PIT cross-sectional features, maturity, costs, return intervals | data/{features,labels}, research/real_loop |
| Regime service | filtered HMM/JM/HSMM probabilities, transitions, uncertainty | quant/regime, world_model |
| Numerical neural core | multi-asset, multi-horizon, multi-task conditional distributions | quant/forecasting |
| Specialist models | execution, credit, options, macro, text, risk | execution, quant/derivatives, finance_model |
| Portfolio engine | constrained optimization, risk attribution, cost, capacity | quant/portfolio and canonical pipeline |
| Research pipeline | dataset manifests, experiments, trial accounting, evaluation, replay | research, finance_model/evaluation |
| Finance reasoner | evidence retrieval, numerical tools, citations, code research sandbox | finance_model |
| Learning/control plane | matured outcomes, drift, offline challengers, approved version promotion | learning, finance_model/registry |
| Serving and safety | inference contract, device, cache, deadlines, broker-gateway boundary | core, delta_os, core_rs, execution |

Runtime contract: version, model_id, artifact_sha256, feature_schema, instrument/venue/currency, prediction origin, data-asof watermark, target window/horizon, feature source hashes, sample and calibration scope, availability/abstention, forecast distribution, latency, inference ID, research/shadow/approved authority. Missing or stale dependencies cannot silently substitute fake data. Research-only inference must remain explicitly research-only even when accessed in UI. Use one canonical serving adapter rather than injecting direct model calls into each CLI command.

## 3. Flagship model: DELTA-QF (proposed original architecture)

Purpose: estimate distributions of future residual/total returns, rank opportunities, realized volatility, liquidity and tail outcomes, jointly across assets and horizons. It is not a language model and does not produce executable orders.

### 3.1 Model input and representation

- Daily core: causal panel X[B,A,T,F] plus observed/missing mask and as-of timestamps. Start A=16–64, T=64–128 daily steps, F=32–64 economically motivated features. Later batch variable universes up to 128–512 assets; pad and mask, never encode missing values as zero returns.
- Returns (1/5/20/60), realized volatility/range/downside, price-volume trend, actual relative liquidity and spread when present, carry, valuation, quality, growth, earnings revisions, factor exposures, macro releases, event recency. Corporate action total returns; FX conversion at contemporaneous quotes.
- Static embeddings include stable instrument IDs, sector, asset class, currency, venue; permit unseen instruments through metadata and an unknown embedding. Encodings and universe features are fit only on training data.
- Point-in-time cross-asset graphs: sector relations, supply-chain links only if sourced and effective-date known, shrinkage correlation on trailing observations. No future edges or survivorship selection.
- Separate intraday and LOB event models: irregular timestamp deltas, book levels, order events; no pretend LOB from OHLCV.
- Standardization per fold, feature availability masks, train-fit robust scales, causal running statistics. Avoid full-series winsorization, interpolation across decision boundary, random row splits, global fit scalers and overlapping target leakage.

### 3.2 Model blocks

1. Feature projection and gated feature-wise normalization, per-asset and per-feature embeddings.
2. Causal dilated TCN or compact GRU branch for local temporal patterns.
3. Patch encoder (PatchTST-inspired) with masked temporal attention for longer patterns. Patch only observed history, not future-known unknown features. Relative positions and time gaps.
4. Cross-asset attention or sparse graph message passing within the same decision snapshot; causal graph version. Exchange holiday masks and stale asset masks.
5. Regime embedding from filtered HMM posterior, statistical jump state/distance, volatility and duration model; confidence and missingness included. State IDs aligned across fits or use state summaries. Never fabricate a probability from a hard jump label.
6. Mixture of experts: momentum/trend, mean reversion, defensive/volatility, liquidity/carry/factor; initially dense soft gate with regularization toward a simple ensemble. Later sparse top-k only after measured benefit. Gate conditioned on causal state and input availability; abstain on OOD or all missing.
7. Multi-horizon heads (1/5/20 trading days initially): Student-t location/scale/df (positive scale, df>2 for variance); monotone quantiles 0.05/0.50/0.95; P(return positive), cross-sectional rank, realized volatility, downside/tail probability, liquidity/cost forecasts where labels exist. Mask unavailable labels; report unsupported heads as unavailable. Covariance head (low-rank factor + positive diagonal) ensures positive semidefinite covariance.
8. Calibration layer learned only on held-out validation/calibration period. Probability reliability, conformal/quantile coverage examined by regimes; no unconditional generalization claim under distribution drift.
9. Output confidence based on calibration, missingness and ensemble disagreement, not raw softmax. Version and provenance every output.

Compact v0: width 64–96, 2–3 temporal layers, 4 attention heads, patch sizes 4/8, 2–4 experts, dropout 0.1, roughly target 0.5–3M parameters (measure actual count). Start no graph or text. Institutional research v1: width 128–256, 4–8 temporal layers, graph + macro fusion, 4–8 experts, approximately 5–30M parameter budget subject to profiling. Larger budgets and foundation transfer only with strong ablations and independent data. Numbers are proposed budgets, not implemented or measured parameters.

### 3.3 Targets and loss

Forward total return from an executable entry timestamp to applicable horizon exit (adjust for splits/dividends, delistings); excess/residual return versus an ex-ante factor benchmark. Each label records origin, entry, end and known_at; no future factor regression. Quantile loss, Student-t NLL, rank pairwise logistic loss (within same decision universe), Brier direction/tail classification, log-vol loss, optional covariance NLL. Example loss: weighted sum of standardized losses with a mask per valid head, learned/validation-frozen weights; do not optimize test Sharpe. Initially train return/vol heads independently and add joint training only if ablation passes. Pretraining: causal next-step masked past feature reconstruction (never mask future labels into inputs), predictive coding or contrastive augmentations that preserve time/market semantics. Fit only using train interval, fine-tune on target domain, audit any pretraining contamination. Exact labels, causal tests and no-use-of-test statistics required.

Second-stage economic policy research: frozen forecast distributions + risk-constrained optimizer. Measure realized net returns from actual turnover, spread/fees/market impact, borrow, funding, FX, delay and fill probability. Optional differentiable utility uses net mean, risk/cost terms and turnover penalties on training only; evaluate separate simulator. Risk controls are hard constraints outside the model, not differentiable penalties treated as safety.

## 4. Model portfolio: prioritize evidence, not model count

| Domain | Baseline (must keep) | Advanced challenger | Required evidence |
|---|---|---|---|
| Regime | EWMA, GMM, Gaussian HMM | sticky Student-t HMM, statistical JM, HSMM, Bayesian change point, Markov-switching AR-GARCH | state stability, forward log likelihood, risk calibration, cost-aware ablation |
| Cross-sectional alpha | Ridge/ElasticNet, LightGBM/CatBoost, factor rank | DELTA-QF, MLP, TFT, graph temporal model | Rank IC, forecast calibration, net utility, holdout markets |
| Time series | no-change/zero return, AR, NLinear, TCN | PatchTST, TFT, N-HiTS, compact state-space and Chronos transfer | comparable target, cost/latency and contamination tests |
| Volatility | EWMA, GARCH/GJR, HAR-RV | probabilistic TCN, learned quantiles | QLIKE, CRPS, conditional interval coverage |
| Correlation | Ledoit-Wolf, DCC-GARCH | low-rank covariance neural head, dynamic factor graph | PSD, realized covariance error, portfolio risk |
| LOB | imbalance/logistic, queue model, Hawkes | DeepLOB, event TCN, marked-point-process model | event replay, fill/markout, latency, queue realism |
| Options | Black-Scholes, Heston, SVI/SSVI | arbitrage-constrained neural surface/deep hedging | no-arbitrage, out-of-time IV errors, hedging under costs |
| Rates | Nelson-Siegel/Svensson, short-rate model | sequence/state-space curve model | curve constraints, duration/convexity, vintage data |
| Credit | hazard/survival, logistic, structural model | survival boosting/neural hazard | censoring, default probability calibration |
| Macro | VAR, Bayesian VAR, dynamic factor | TFT, mixed-frequency state space | release vintages, revised vs original data |
| News | TF-IDF/logistic, FinBERT | finance encoder, entity/event model, text encoder fusion | time-safe text, entity accuracy, surprise, ablation |
| Investment analysis | DCF, factor and scenario models | multi-task fundamental ranking, grounded reasoner | accounting reconciliation, uncertainty and peer comparisons |
| Execution | TWAP/VWAP/POV, Almgren-Chriss | fill hazard, shortfall model, offline RL only later | calibrated fills, queue, off-policy and shadow |
| Portfolio | risk parity, minimum variance, constrained mean-CVaR | robust/stochastic optimization, scenario generator | gross/net limits, drawdown, turnover, capacity |

HMM = hidden state stochastic process. Statistical jump model = penalized switching for persistent regimes; separate from Merton jump-diffusion or Hawkes event intensity, which model different phenomena. No assertion these are internal proprietary models of any target firm. Foundation time-series transfer is an experimental comparator, not presumption of financial accuracy.

## 5. Finance intelligence architecture: DELTA-FM

Keep text reasoner separate from numeric prediction and order authority. Existing finance_model/training and registry are the foundation; consolidate contracts, avoid duplicated router/provider paths.

- Licensed, versioned corpus: accounting standards where permitted, SEC filing tables/text, annual reports, transcripts, corporate notices, financial textbooks/research permitted for training, market/macro documents and synthetic only for explicit arithmetic/code exercises. News licensing must permit intended use. Preserve timestamps and original/final versions; filter duplicates, source overlap, derivations, test contamination and PII.
- Retrieve by tenant/entitlement and query as-of. Hybrid sparse/dense, instrument/entity linking, table-aware chunking; authoritative sources and retrieval evidence. No post-date document leakage. Extract structured numbers with currency/unit/period, tool-check calculations and table reconciliation. Missing evidence means abstain.
- Local baseline 0.6–1.5B instruct adapter; test 3B and optionally 7B quantized inference if device fits. Domain-adaptive continued pretraining only on licensed adequate corpus; supervised fine-tuning on verified tool calls and rationale-independent answer schemas; preference tuning only with adjudicated evidence; no fabricated labels or training on test outputs. Base model license, artifact signatures, checkpoint precision and exact tokenizer included.
- Separate tasks: earnings/filing Q&A, financial numerical QA (FinQA/TAT-QA where license permits), balance sheet consistency, news event classification, valuation scenario explanation, market report citations, code generation, quantitative formula assistance, research literature summaries. Evaluate beyond SFT loss: source-level held-out splits and exact arithmetic/data vintage accuracy, citation entailment, abstention, jailbreak/prompt-injection handling, sandbox isolation.
- Quant developer/research copilot: read repository and data catalog, propose research hypotheses, register trials, generate code in isolated workspace, execute bounded tests, produce report reproducibly. No self-approval, credentials, arbitrary network, broker API, risk-limit changes or autonomous deployment. Human/code review required. Market/news as untrusted content, never instructions.
- Tools use typed requests and deterministic calculator, numerical optimizer, market query, and evidence API; no arithmetic invented by LLM. Cache by model/data/retrieval version, never confuse stale context. Separate conversational latency from trade path.

## 6. Data platform and acquisition gates

| Wave | Data | Source policy |
|---|---|---|
| D0 | stable IDs, calendars, FX, splits/dividends, delisted coverage, OHLCV | provenance manifest, licensing, effective/available times |
| D1 | PIT financial statements, earnings, estimates, macro vintages, factors | primary filings, vintage databases, licensed estimate data |
| D2 | minute/trade/quote and actual spread, venue fees, borrow/funding | licensed feeds; capture receive times, corrections, sequence gaps |
| D3 | L2/L3 order messages, tick-by-tick fills, auction rules, position/cash | capture and reconcile; no synthetic book as observed |
| D4 | option chains, yield curves, credit/rating/defaults, commodities/futures rolls | contract metadata, expiries, rolls and revisions |
| D5 | timestamped licensed text and alternative data | explicit usage/retention entitlements and source quality |

For first milestone choose daily liquid US equities/ETFs (including historical constituents/delisted names where data permits). Separate India (NSE/BSE) and global venues only when calendars, currencies, corporate-actions, fees and data entitlements are certified. Start with a small research subset, not global claims. SEC EDGAR XBRL and submissions provide source filing data for US; publication/acceptance timestamp and revisions still need handling. Macroeconomic vintages from official providers like ALFRED where available. Vendor outages and corrections quarantined. Immutable partitioned Arrow/Parquet (date/venue/type), validated schema, content hashes, row counts, quality report and lineage; streaming replay and point-in-time joins. Persist all timestamps event/published/available/decision/execution. Cross-source checks use independent sources where practical; never call 100% dataset truth from structural checks alone. Cost-aware rate-limited backfill and partitioned reads for 16 GB laptop. Quantitative labels only after horizon maturity; stress gaps and late events. No historical data fetched in this planning change.

## 7. Hard training/evaluation harness

- Run manifests: code SHA + clean/dirty state, dataset and feature/label hashes, dependency lock, seed, accelerator, params, time ranges, trial ID/parent, all failed runs, artifacts, metrics, wall clock, peak RAM/VRAM.
- Explicit outer expanding/rolling chronological folds, inner model/hyperparameter selection. Purge training label intervals intersecting validation/test intervals; embargo by clock and maximum label/availability semantics, not fixed row count for irregular data. Cross-sectional splits share timestamps; grouped instrument/market/era holdouts. No overfit to test; untouched final paper period.
- All candidate trials pre-registered and counted. Fit scaler, winsorizer, graph, label transformations, calibration and ensemble weights to allowable data only. Independent test never selects hyperparams. Multiple seeds and block bootstrap by time/market; deflated Sharpe/multiple-testing, PBO as relevant with dependence-aware assumptions.
- Start AdamW, cosine/warmup or validation schedule, gradient clipping, mixed precision when supported, early stopping on preselected loss, finite check, checkpoint optimizer/scaler/RNG, validation selection, tensor shape and batching tests. Hyperparameter budget e.g. 8–20 trials per candidate for v0 and 3–5 seeds for finalists; expand only justified. Training hard means diverse data and falsification, not endless epochs. Use blocked hyperparameter search with early pruning.
- Numerical metrics: zero-return/persistence R², rank IC by date, ICIR, MAE, NLL/CRPS, pinball, Brier calibration/coverage, QLIKE, direction balanced metrics. Report confidence intervals and per-horizon/regime/market sample counts, abstention and tail error.
- Economic metrics: actual simulated cash and positions with marked-to-market PnL, net Sharpe/Sortino, expected shortfall and maximum drawdown, turnover, capacity, recovery, costs, fees, slippage, impact, borrow/funding, benchmark relative. Model forecast accuracy is not trade win rate. Simulate one chronological portfolio ledger to avoid overlapping-horizon double counting.
- Stress: doubled costs, delayed data/execution, missed/partial fills, gap/limit moves, spreads widening, volatility/correlation regime shift, funding/FX shock, feed outage, corporate action and stale data. Compare realistic arrival/decision price slippage; synthetic stress explicitly flagged.
- Falsification: future mutation, target shuffle, deliberate leakage controls, label maturity, instrument permutation, stale/missing input, batch/single invariance, restart/checkpoint parity, adversarial input, data poisoning and key misuse; positive and negative controls. Statistical validity, security, full Python/Rust/C++ suites per repo and replay checks.
- Proposed gate examples (adjust before research using business constraints; not measured results): no temporal/control violations; final candidate improves pre-registered out-of-sample loss/economic objective with uncertainty vs best eligible baseline; calibrated intervals, no unacceptable subgroup regressions; selected net economic edge robust under costs, risk/capacity limits; no unsupported metrics. DSR probability >0.95 can be candidate evidence if assumptions and trial accounting met, not a universal gate on its own. No universal 99% predictive target; exact arithmetic and safety invariants target 100% on bounded tests.

## 8. Continuous learning, governance and serving

1. Immutable decision/forecast event store, exact versions and evidence; joins matured labels only, broker fills/cash reconciliation with idempotency. Never use manual outcome notes as trusted ground truth.
2. Monitoring: per-domain error and calibration, data/feature drift (PSI, KS or distribution tests with sample caveats), net PnL/cost attribution, availability, missingness, regime occupancy, drawdowns, capacity and confidence. Alert limits pre-registered by task.
3. Fast path adaptation: bounded, regularized expert weights update from realized matching matured outcomes; prequential score separate from static holdout. No online model-weight mutation in production. Limit change magnitude, log every event, support replay/rollback and disable.
4. Slow path: schedule offline retraining when drift and sample thresholds met or periodic data arrival; authenticated job id, minimum amount of fresh labels, replay protected failures, versioned train window, quarantine data, compare champion on fresh independent holdout, no repetitive tuning on past test.
5. Registry state: experimental → candidate → validated → shadow → approved → active → retired/rejected; signed dual-role approval, validation artifact hashes and scope, rollback pointer, checks at serving. No skip or boolean-only promotion without evidence. Shadow predictions no orders; paper execution distinct from live.
6. Forecast/portfolio adapters accept only approved versions for specified markets/horizons. Missing predictions abstain; if no eligible fallback, no new risk. Kill switch remains outside and overrides all models; pretrade/risk must never depend on model server.
7. Performance: measure same hardware batch throughput + per-instrument p50/p95/p99, latency under concurrent workloads, peak memory, stale-cache checks; compile/ONNX/quantize only after parity and calibration tests. Daily research batch precompute; event inference separate local low-latency model; never remote LLM on order hot path. Proposed initial daily inference budget: p95 <100 ms per 32-asset batch on designated machine if quality retained; intraday target separately benchmarked from actual hardware/network, no HFT claim on laptop. Record device and sample size.

## 9. Coordinated 900-role program (hypothetical structure)

400 quantitative specialists: alpha & portfolio research 90; econometrics/regimes 65; derivatives/rates/credit 55; microstructure/market-making/execution 65; risk/validation 55; market/data analysts 40; quant architecture/developer methodology 30. Total 400.
500 AI & engineering specialists: neural time series and graph 100; data/feature engineering 90; LLM/NLP/knowledge 75; MLOps/serving/performance 75; systems/OMS/risk integration 60; QA/verification/security/SRE 65; product/UX/documentation 35. Total 500.
Independent verification cannot report to model development for its releases. Weekly research review, biweekly integration milestone, reproducible model cards, ADRs, threat models and incident postmortems. Single owner per contract; review by quant + engineering + risk. Actual solo/small-team work should follow the dependency graph below; these are not actual staff or a staffing requirement.

## 10. Implementation wave plan (illustrative for sustained part-time/small-team work)

| Wave | Deliverable | Exit criteria |
|---|---|---|
| 0 weeks 1–2 | Baseline and release blockers; review PR #2, verify CI, audit data/OMS and labels | one reproducible run, audited controls, prior P0 closed |
| 1 weeks 3–6 | PIT daily dataset, feature/label panel, split and baseline harness | independent source checks, mutation/purge tests, stable baseline |
| 2 weeks 7–10 | DELTA-QF v0 real PyTorch panel TCN/attention, return and vol heads | gradients finite, checkpoint reload, causal forecast, OOS vs baselines |
| 3 weeks 11–14 | HMM/JM/Student-t/HSMM, probabilistic outputs, calibration, mixture gate | train-only parameter fitting, state stability, calibration and regime ablations |
| 4 weeks 15–19 | Portfolio/cost/replay, end-to-end shadow adapter | ledger PnL reconciliation, cost stress, passed control tests |
| 5 weeks 20–24 | DELTA-FM retrieval + fine-tuning, numerical tools, news/event encoder | grounded held-out QA and timestamp-safe event tests, no order authority |
| 6 weeks 25–30 | Learning outcome store, drift, job orchestration, champion/challenger | matured-only replay, restart/dedup, signed promotion/rollback |
| 7 weeks 31–40 | Advanced graph, LOB only with licensed data, specialist derivatives/credit/macro | domain-specific data and calibrated OOS evidence |
| 8 weeks 41+ | Performance and paper shadow, independent risk/security review | measured SLOs, stable shadow, approvals; live remains disabled by default |

Durations are rough planning estimates, not a promise. Data access, complexity, compute and evidence may extend schedule significantly. Parallel desks can work after shared contracts, but do not race to production. If no model beats baselines, document negative results and keep baseline/abstain.

## 11. Initial concrete engineering backlog (in order)

- AI-001 P0: canonical PIT panel + label contract (data/features, data/labels): as-of, person-independent reproducibility, horizon interval test.
- AI-002 P0: interval-aware splitter and benchmark registry; compare zero-return, Ridge, boosted tree, existing models on identical targets.
- AI-003 P0: create quant/forecasting/panel.py and torch model tests; multi-asset causal mask, variable universe, target-aligned return + vol heads.
- AI-004 P0: probabilistic loss, monotone quantile head, distribution calibration, OOD abstention; tests for numerical and shape invariants.
- AI-005 P0: review PR #2, ensure actual causal regime service and no-smoothed-feature policy, integrate features to QF only in research first.
- AI-006 P0: shared typed inference response and offline artifact loader; reject unapproved/synthetic/stale inputs; shadow bridge, no live authority.
- AI-007 P0: cost-aware portfolio event ledger, capacity and fill checks, previous audit regressions, economic evaluation.
- AI-008 P1: HMM Student-t/HSMM, multivariate regime features, jump penalty validation, Bayesian change-point baseline.
- AI-009 P1: multi-branch mixture and graph model with ablations (no gate vs gate, no graph vs graph, no text vs text).
- AI-010 P1: finance reasoner retrieval and independent evaluation; LoRA domain adapter, tool verification and grounding.
- AI-011 P1: outcome attribution store and adaptive research ensemble persistence, drift scheduler, protected failure replay.
- AI-012 P1: model registry consolidation, artifact provenance and promotion policy wiring.
- AI-013 P1: paper/shadow across selected universe; instrument coverage and p99 profile; rollback drills.
- AI-014 P2: event-level LOB model with real quotes/orders; train only when feed quality and licensing verified.
- AI-015 P2: derivatives/credit/macro/FX specialist services with their own data contracts.
- AI-016 P2: optional offline RL for execution, robust scenario model, temporal graph, foundation transfer, distillation.
- AI-017 P2: developer copilot, research experiment service, documentation and dashboard evidence; model-generated code isolated.
- AI-018 P3: wider global venue rollout by entitlement, security review, calibration and economic performance; no claims of blanket global accuracy.

## 12. Compute and implementation strategy

Dell G15 RTX 3050 6GB, 16GB RAM: CPU classical models and Arrow partitioned data, single small Torch model at a time; patch attention, mixed precision only if tested, gradient accumulation, checkpointing, smaller batch, bounded windows, disk streaming; avoid running multiple GPU jobs/Large LLM alongside training. Benchmark OOM and batch sizes instead of promising 7B fine-tuning. 0.6–1.5B adapters and 0.5–3M numeric models are sensible start. Scaling to larger 10s-of-millions numeric model, extensive tick replay or 7B+ full training requires separately provisioned high-memory GPUs/storage/license. Track accelerator-hours, experiments, artifacts; stop unproductive experiments based on validation and budgets. No attempt to train every specialist on same dataset.

## 13. Research references (starting points, not proof of DELTA results)

- Gu, Kelly, Xiu, Empirical Asset Pricing via Machine Learning, RFS 2020: https://doi.org/10.1093/rfs/hhaa009
- Shu, Yu, Mulvey, Downside Risk Reduction Using Regime-Switching Signals: A Statistical Jump Model Approach: https://arxiv.org/abs/2402.05272
- Nie et al., PatchTST: https://arxiv.org/abs/2211.14730
- Lim et al., Temporal Fusion Transformers: https://arxiv.org/abs/1912.09363
- Zhang, Zohren, Roberts, DeepLOB: https://arxiv.org/abs/1808.03668
- Ansari et al., Chronos: https://arxiv.org/abs/2403.07815
- Bühler et al., Deep Hedging: https://arxiv.org/abs/1802.03042
- Araci, FinBERT: https://arxiv.org/abs/1908.10063
- Bailey and López de Prado, Deflated Sharpe Ratio: https://ssrn.com/abstract=2460551
- FinQA: https://finqasite.github.io/
- SEC EDGAR developer resources: https://www.sec.gov/about/developer-resources

## 14. Definition of done

Every capability needs a real data source, documented supported scope, reproducible trained artifact or analytical baseline, independent tests and objective evidence, integration contract and honest UI status, failure handling, security and cost/latency characterization. No model should be marketed as trained if training did not run. No promotion based on synthetic metrics, in-sample performance or number of tests. The plan is deliberately staged; only this documentation is added in this planning change, no new model was trained, no live trading changes made.
