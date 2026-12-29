# Unified neural, NCM and LLM research

## Timestamped CLI workflow

```powershell
python -m apps.cli.main model-research path/to/research-input.json --epochs 10 --lookback 20
python -m apps.cli.main model-research path/to/research-input.json --ollama-model YOUR_INSTALLED_MODEL
```

The JSON document supplies `symbol`, `source`, `provenance` (`HISTORICAL`, `LIVE`,
`PAPER` or `SYNTHETIC`), `training_cutoff`, `decision_at`, `target_event_at`, and
`prices`. Each price has `close`, `event_at`, `published_at`, and `available_at`.
Optional `metrics` have `name`, `value`, `source`, and the same three timestamps.
All timestamps must contain timezone offsets. Supply enough observations before
the training cutoff for the configured lookback and chronological validation.
Generate the full input schema with:

```powershell
python -c "import json; from finance_model.research_runtime import ResearchInput; print(json.dumps(ResearchInput.model_json_schema(), indent=2))"
```

`ResearchSession` validates timestamp ordering and availability before training
or inference. Training uses only observations available at the training cutoff;
later forecasts must retain the same training history, symbol, source and
provenance. Evidence includes source labels and training/input hashes. This
validates the supplied timestamps, not the truth of external source claims.

For delayed learning, keep the `ResearchSession` instance, call `forecast(data)`,
then `record_outcome(forecast_id, outcome, observed_at=...)` after the target
observation becomes available. Learning uses the stored forecast, not a new
prediction computed after seeing the answer. Exact duplicate outcomes do not
learn twice; conflicting outcomes and backward session times are rejected.
Pending forecasts are in memory; this API does not claim restart persistence.

The optional Ollama adapter probes the explicitly named installed model before
registering its structured-output capability. It sends the JSON schema through
Ollama's `format` parameter and sets generation/context limits. See the
[Ollama structured-output contract](https://docs.ollama.com/capabilities/structured-outputs).
No model is downloaded or substituted. A failed initial probe fails the explicit
LLM-enabled CLI request; later per-role failures stay `UNAVAILABLE`. This probe
verifies transport/schema behavior, not financial quality or model promotion.
Without `--ollama-model`, the neural/NCM workflow runs with unavailable LLM reviews.

## Raw-array library interface

`finance_model.unified_engine.UnifiedFinancialEngine` fits the existing LSTM,
Transformer, TCN, NLinear and GRU-attention forecasters, plus the existing
regime/jump models. Analysis combines their outputs with NCM conditioning and
point-in-time news sentiment. Outputs remain research-only.

Pass an `ai.gateway.CanonicalGateway` as `llm_gateway` to enable reviews for
`quant`, `forecast`, `risk`, `execution_analysis` and `critic`. Use the gateway's
`use_for(role, model_id)` to choose different registered models for each role.
The provider callback receives `(ModelRecord, GenerationRequest)` and must return
`structured_output`. Register only measured capabilities; the gateway requires
verified models with `structured_output` capability for these reviews. Tests use
explicit test providers; they do not establish external model availability.

```python
from finance_model.unified_engine import UnifiedFinancialEngine

# configured_gateway is your canonical registry/provider integration.
# training_closes and recent_closes come from your audited historical data.
engine = UnifiedFinancialEngine(llm_gateway=configured_gateway)
training = engine.fit(training_closes)
report = engine.analyze(symbol, recent_closes, news=articles, as_of=decision_time)
```

Each role selects existing evidence IDs, an assessment (`RESEARCH_ONLY` or
`ABSTAIN`), and outstanding research checks. Arbitrary text, fabricated prices,
order instructions, unknown evidence and extra fields are rejected. Each result
records its model identity and provenance. Missing providers, unverified models,
provider failures and malformed responses produce `UNAVAILABLE` for that role.
An unavailable role does not conceal the remaining results. With no gateway,
all LLM reviews explicitly remain unavailable; deterministic NCM analysis is not
presented as an LLM response.

`model_evidence` contains the same inputs sent to the reviewers. Neural forecasts
are marked `NEURAL_RESEARCH_ONLY`; NCM is `NCM_EXPERIMENTAL`. News must satisfy
`published_at <= retrieved_at <= decision_timestamp` with timezone-aware
timestamps. Quarantined articles cannot enter NCM conditioning. A jump estimate
does not supply a missing VIX observation.

Raw close arrays and caller-supplied macro metrics do not contain timestamp or
source records, so their temporal validation remains explicitly `UNAVAILABLE`.
Callers must establish their provenance and chronological training boundary.
The engine does not certify a model, establish predictive accuracy, or submit
orders. `predict_and_learn(actual_next=...)` is for retrospective learning only,
after an outcome is observed; the raw-array API does not independently establish
that timing. Production promotion still requires untouched future holdouts,
walk-forward/baseline comparisons, transaction costs, capacity evidence and the
existing operational gates. LLM reviews cannot satisfy those gates.

Tests:

```powershell
python -m pytest tests/test_unified_model_reviews.py tests/test_unified_self_learning_engine.py tests/test_pit_news_sentiment_engine.py -q
```
