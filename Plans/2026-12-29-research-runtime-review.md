# Timestamped research runtime continuation - 2026-12-29

Status: executable research workflow implemented; live readiness remains NO-GO.

## Implemented

- Added `model-research` to the existing CLI. It loads a validated JSON document,
  fits the five existing neural forecasters and regime models, produces NCM
  analysis, and optionally runs canonical LLM reviews.
- Added immutable timestamped price/metric contracts and single-symbol research
  sessions. Training uses only the available prefix at the training cutoff.
  Input chronology, source/symbol consistency, training-history identity and
  decision/target boundaries are enforced. Reports include hashes and explicitly
  distinguish validated timestamp ordering from unverified source assertions.
- Added delayed outcome recording using saved predictions, exact-duplicate
  handling and conflicting-outcome rejection. Learning state is staged before
  persistence and committed in memory only on success. Pending forecasts are
  session-local; restart durability and cross-process exactly-once are not claimed.
- Added a configured Ollama-to-canonical-gateway adapter with a real schema probe,
  explicit model identity, schema forwarding, token/context limits and bounded
  transport timeout. Probe success verifies transport/schema capability only.
  No model download, fallback, financial-quality approval or promotion occurs.
- Closed pinned-model budget bypass and rejected provider-declared errors and
  responses returned after the request deadline.
- Corrected the firewall benchmark: the old intent omitted authorization and an
  idempotency key, so it timed malformed-request rejection. It now measures
  complete approvals with explicit paper inputs, unique keys, exposure/data-age
  inputs and logically spaced arrivals. Verdict requires every order to be
  approved and retains the unchanged latency target.

Usage and input contract: `docs/unified-model-research.md`.

## Measured evidence

- Targeted new/runtime/provider/benchmark checks: 22 passed. A broader CLI,
  sign-off and integration set passed 67 tests with seven dependency warnings.
- Full Python regression suite: pending when this record was created.
- Actual process-crash drill: PASS. The supervisor terminated a live worker;
  a different process recovered all committed journal data. 25 paper-fixture
  orders reconciled to 20 filled and five positively identified unsent/cancelled;
  zero lost lines, zero remaining open orders, corruption refused. RTO 0.377876s.
  This is paper-fixture recovery, not live-broker, host-power-loss or disk-failure
  certification. Artifact:
  `artifacts/verification-2026-12-29-continuation/dr/process-ea08e0896e7d42f8b5a2fdf05c473c01/drill.json`.
- Corrected benchmark: FAIL. Full approval-path firewall p99 45.4us versus the
  unchanged 7us target. Batched C++ non-crossing resting insert throughput was
  29,450,743.6 ops/s versus 10,000,000. The LOB measurement excludes Python
  preparation and does not certify crossing-order matching throughput. These
  are this-machine measurements, not isolated-hardware certification. Artifact:
  `artifacts/verification-2026-12-29-continuation/bench-complete-path/bench.json`.
- Local Ollama discovery at `127.0.0.1:11434` timed out; no real model availability
  or inference success is claimed. Provider behavior was tested with controlled
  responses.
- Ran all five neural architectures on the existing cached SPY history across
  three expanding chronological folds, five training epochs each, gap five.
  8,531 history rows yielded 3,403 test predictions. Validation-selected forecasts
  had MSE 17.4934205 versus persistence 17.6094386, with direction accuracy
  52.3068%. This is a small forecast-error improvement, not demonstrated trading
  profitability. The dataset manifest says timestamps are modeled, not observed,
  and PIT is not verified. Previously examined history is not an untouched
  holdout; results exclude costs and capacity. Artifact:
  `artifacts/verification-2026-12-29-continuation/neural-spy.json`.

## Remaining completion requirements

- A reachable configured LLM endpoint/model for actual provider activation.
- Genuine source-availability provenance and untouched future evaluation with
  transaction costs, capacity and regime robustness for model promotion.
- Firewall performance target and isolated documented-hardware certification.
- Continuous 14-day live-data shadow evidence and the existing release gates.
- Independent commit-tied CI/security evidence, observability certification,
  and all five departmental signatures. The local computed snapshot remains
  GO-PAPER / NO-GO-LIVE; it reads existing canonical release artifacts, including
  their older benchmark results. Snapshot:
  `artifacts/verification-2026-12-29-continuation/readiness.json`.
- Existing intraday/tick, historical PIT fundamental, derivative execution and
  Java promotion capability gaps remain outside what this research workflow
  establishes. None is marked complete by passing these tests.

No live orders, unlocks, model promotions, deployment, commits or human sign-offs
were performed. Pre-existing user edits and binaries were preserved.
