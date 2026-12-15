# DELTA audit: initial evidence, 2026-12-15
Baseline HEAD and fetched origin/main: 68c6df35e0ec12b55eb11a2e5cdf7832b081e1bb.
This is an initial tranche, NOT a completed institutional certification.
Existing gateway, corporate-action and bridge edits were preserved. The adversarial test file also changed independently during this session. Evidence describes a dirty working tree.

## Reproduced defects corrected
- AUD-001 (P0 candidate), core/oms/gateway.py:228: stale gateway instances could overwrite durable FILLED state. Cause: only in-memory version checks before INSERT OR REPLACE. Reproduce with test_stale_gateway_cannot_overwrite_durable_fill. Fix: BEGIN IMMEDIATE and durable version comparison in one transaction. Regression failed before and passes after. This does not establish shared capital-budget atomicity or comprehensive submission idempotency.
- AUD-002 (P1), core/oms/gateway.py:195,294,729: cumulative fill metadata and reservations diverged from Order.filled_quantity on settlement/restart. Reproduce with test_partial_fill_quantity_survives_return_and_restart. Fix: hydrate/update domain quantities; immediate fill uses record_fill. Regression failed before and passes after. Full ledger accounting remains unverified.

## Open register
- D-056 (P1 source confirmed), core/oms/gateway.py:402: ThreadPoolExecutor context exit waits for hung workers despite result(timeout). Reproduce using a blocked callback; runtime reproduction pending. Close only after adapter deadlines, bounded outstanding work and hang tests.
- D-052 (P1 source confirmed), delta_os/bridge.py:427: up to one second of future data can reach REALTIME. Reproduce with frozen clock and observation 0.5s ahead. Close with explicit causal timestamp policy and regression.
- AUD-003 (P1 source confirmed), delta_os/bridge.py:366: five depth levels and sizes are manufactured from last close. Close by returning unavailable depth unless backed by real feed, with bridge/UI regressions.
- AUD-004 (P0 candidate), core/oms/gateway.py:586: reservations are per-instance. Test two processes submitting different keys against one budget; shared transactional authority required. NOT VERIFIED.
- AUD-005 (P1 suspected), core/domain/order.py:75: SUBMITTED cannot reconcile directly to FILLED; ACKNOWLEDGED cannot directly become CANCELLED. Test restart/external-cancel flows and define authoritative reconciliation transitions.
D-048 through D-057 and all historical findings are not certified closed.

## Evidence and commands
Raw logs at repository root: audit_state_before.txt (2 failures), audit_state_after.txt (54 passed, one warning), audit_rust_tests.txt (workspace exit 0), audit_python_full.txt (full-discovery attempt; see final output).
Commands:
- python -m pytest tests/test_audit_state_integrity.py tests/test_post_hardening_adversarial.py tests/test_institutional_hardening.py tests/test_p0_gateway_truth.py tests/test_canonical_end_to_end.py -q
- cargo test --workspace
- python -m pytest -q --maxfail=10
No assertions removed or tests skipped by this work. C++ suite, coverage, mutation score and performance measurements NOT VERIFIED.

## Deliverables and next gates
tracked-inventory.json contains 1305 tracked file sizes/hashes; python-import-map.json maps 1056 Python files. Neither includes all ignored runtime/data artifacts or dynamic/native call graphs.
Feature traceability, complete architecture, market-data reference reconciliation, quantitative research, mathematical reference validation, security/threat model, performance, coverage/mutation, exhaustive crash injection, documentation truthfulness and reproducible clean installations remain incomplete.
Priorities: isolated immutable checkout; cross-process capital/idempotency and ledger proof; bounded broker I/O; genuine market depth and PIT; complete suites; research/security/performance validation; independent paper soak.

## Acceptance
Research: NOT VERIFIED.
Simulation: NOT VERIFIED.
Private paper beta: NOT VERIFIED.
Live execution: NO-GO.
Institutional low latency: NOT VERIFIED.
No live configuration was enabled. Universal live-disable enforcement has not been independently verified. Top-1-percent status is not established.

Full Python attempt was interrupted after several minutes without a collection/test summary (exit 1). Full suite NOT VERIFIED; audit_python_full.txt may be empty. Targeted tests and Rust results above completed independently.

Concurrent workspace activity committed the audit files as 0de01518 during this session. This audit did not issue that commit. Its message claims D-048 through D-057 resolved; the open findings above remain and that claim is not certified by this review.
