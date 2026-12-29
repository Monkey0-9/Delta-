# Model integration continuation - 2026-12-29

Status: research integration implemented; live readiness remains NO-GO.

## Changes

- Connected the existing unified neural/NCM/regime/news engine to the canonical
  LLM gateway with independent quant, forecast, risk, execution-analysis and
  critic reviews. Role selection is configurable and per-role model pinning is
  available through the gateway.
- Exposed the evidence passed to reviewers, model identity and response
  provenance. Reviews select existing evidence and outstanding research checks;
  extra fields, fabricated evidence and execution approvals are rejected.
- Kept missing providers, unverified models and invalid responses explicitly
  unavailable. No external provider was configured or verified in this work.
- Removed the fabricated VIX observation previously inserted for elevated jump
  risk. NCM now receives only supplied metrics.
- Prevented quarantined headlines from entering NCM after sentiment filtering.
- Enforced timezone-aware news publication/retrieval/decision ordering.
  Historical test fixtures now explicitly supply historical retrieval times.
- Rejected nonfinite/nonpositive prediction inputs, model price predictions and
  observed outcomes, plus nonfinite macro metrics and naive analysis timestamps.
- Added regression coverage and documented usage in
  `docs/unified-model-research.md`.

## Verification

- Initial canonical/NCM/neural/quant-brain checks: 52 passed, two existing
  yfinance deprecation warnings.
- Final focused integration tests: 24 passed. Includes actual local training of
  all five neural architectures, NCM/news evidence reaching all five review
  roles via a controlled provider, malformed-output rejection, provider failure,
  news quarantine, retrieval-time lookahead and invalid forecast inputs.
- Rust workspace: 72 tests passed, doc tests passed, exit status 0.
- Full Python suite: 1,937 passed, 12 warnings, 324.36 seconds, exit status 0.
  Warnings concern dependency deprecations, legacy unlock calls and the existing
  Windows vault ACL notice. This run began before the final integration-test
  enhancements; the separate final focused run verifies those enhancements.
- `git diff --check`: passed (existing CRLF conversion notices only).
- Logs: `artifacts/verification-2026-12-29-model-wiring-{python,targeted,rust}.log`.

## Still open

This does not close all project issues or prove trading accuracy. External LLM
providers require real capability verification and configuration. Raw close
arrays and macro metrics still require caller-established source and temporal
provenance; that validation is explicitly unavailable in model evidence.
Retrospective online-learning calls require the caller to establish outcome
availability. No live orders, model promotions or certification were performed.

The December 25 completion review's outstanding requirements remain open:
continuous 14-day shadow evidence; hardware/performance and operational recovery
certification; independent security and departmental sign-offs; Java lane
promotion; intraday/derivatives/fundamentals capabilities; and untouched future
holdouts, walk-forward, transaction-cost and capacity evidence.

Pre-existing user edits and binaries were preserved.
