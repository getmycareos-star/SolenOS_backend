# SolenOS Quality Engine

**Status:** foundational governance and evidence plumbing implemented; system-wide quality certification is not complete.

The Quality Engine coordinates verification of SolenOS software behavior. It is not a care-record subsystem and must never write, reinterpret, or repair caregiver evidence.

## Responsibilities

1. Maintain machine-readable contracts for critical invariants.
2. Bind each contract to exact automated test node IDs and its authoritative enforcement boundary.
3. Keep uncovered failure modes explicit instead of silently treating nearby tests as coverage.
4. Record exact-commit workflow outcomes and the required CI layers.
5. Keep deterministic tests, PostgreSQL integration, live-model evaluation, browser E2E, recovery tests and production observations distinct.
6. Prevent workflow success from being described as clinical validity or individual policy certification.

## Implemented foundations

- `backend/quality/quality_contracts.json` contains fifteen contracts spanning identity, LCR promotion, provenance, correction, documents, Companion grounding, handoffs, PostgreSQL, privacy, longitudinal understanding, person understanding, Quality Engine self-verification, accuracy-evaluation governance, privacy-preserving product telemetry and caregiver adaptation.
- Every contract has exact test node IDs, a per-failure-mode mapping to those node IDs, an explicit list of uncovered failure modes and a `known_gaps` list. The validator enforces a complete, non-overlapping partition of required failure modes. The current register contains 21 contracts, 374 unique test node IDs (425 contract-to-test mappings), and 5 explicitly uncovered failure modes; these are traceability counts, not pass rates. The remaining uncovered modes are branch-protection enforcement, cross-repository browser telemetry evidence ingestion, safety-critical visibility across workflows, full workflow adaptation coverage, and objective caregiver-burden reduction measurement. The frontend now has a separate exact-commit telemetry outage test and CI workflow, but that evidence is not yet ingested into backend certification. Post-upload artifact tampering is checked against GitHub's immutable artifact digest before certification.
- `backend/scripts/validate_quality_contracts.py` validates contract structure, repository-contained test paths, discoverable test files, exact test function names and evidence requirements.
- `backend/scripts/validate_constitutional_register.py` invokes the quality-contract validator. The existing backend main validation workflow already runs the constitutional validator before the full test suite.
- `backend/tests/test_quality_contract_registry.py` tests malformed mappings, missing files/functions, path traversal and exact-run evidence requirements.
- `backend/scripts/quality_pytest_plugin.py` captures outcomes for every exact node ID in the contract register without recording test output or care content.
- `backend/scripts/validate_quality_test_results.py` fails CI when a mapped test is missing, skipped, failed, stale or associated with a different contract-register hash; it also rejects duplicate contract-result IDs and non-object contract-result entries.
- `backend/quality/accuracy_evaluation_policy.json` defines task-specific metrics and prohibits aggregate accuracy scores or model self-grading.
- `backend/quality/accuracy_evaluation_dataset.json` is intentionally empty and marked `not_ready`; `backend/scripts/validate_accuracy_evaluation_dataset.py` prevents draft, single-reviewer, LLM-generated, tampered or non-held-out labels from becoming gold evaluation cases.
- Existing `backend/docs/CONTINUOUS_PRODUCT_LEARNING.md` and its PostgreSQL tests are reused for product-quality telemetry. The Quality Engine does not create a second telemetry stream or treat usage events as care facts.
- `backend/tests/test_quality_test_evidence.py` tests exact-node outcome generation and fail-closed validation.
- `backend/scripts/build_quality_run_evidence.py` creates a workflow-level artifact bound to the exact commit SHA, workflow run, contract-register hash, per-contract test outcome report and required job outcomes.
- `backend/tests/test_quality_run_evidence.py` tests the evidence builder's pass/fail rules.
- `.github/workflows/quality-engine-release-certification.yml` aggregates up to seven path-matched exact-SHA backend workflows: backend main tests, backend validation, PostgreSQL migration, document lifecycle, backup/recovery, messy-care benchmark and change-pattern integration. It waits for triggered runs to register, requires every applicable run, and labels intentionally untriggered workflows `not_triggered` rather than treating them as failures. When backend main tests run, the exact-SHA Quality Engine decision status is also required. It publishes `pending` while any applicable run is missing or active, `failure` for any applicable non-success conclusion, and `success` only when all applicable runs and the required decision status succeed. This is backend certification, not frontend or clinical certification.
- The backend main workflow now requires backend tests, PostgreSQL migration validation and every registered quality test node to pass; on main pushes and manual dispatch it also requires the real Qwen image/inference acceptance job before publishing the combined success status. It publishes both per-contract test outcomes and a separate workflow-level evidence artifact. Pull requests do not claim that an unscheduled Qwen job passed.


## Executable evaluation and four-state decisions

- `backend/scripts/evaluate_accuracy_results.py` evaluates versioned model outputs against held-out cases whose expected checks were independently adjudicated by humans. Each report is bound to raw SHA-256 digests of the dataset, policy and model-output artifact. Each check is bound to a metric declared by that case's policy domain and uses a deterministic operator against a structured output path. Unsupported operators, undeclared metrics, duplicate/unknown output IDs, unversioned model/prompt/runtime outputs, invalid fixture hashes and non-ready datasets fail closed.
- Accuracy reports contain per-domain/per-metric sample sizes, pass/fail counts, critical error counts, abstentions, data-class distribution, model/prompt/runtime versions and dataset/policy digests. A missing model output is listed explicitly and makes its domain incomplete; it is not counted as a pass or included in the measured assertion denominator. The evaluator emits no cross-domain or universal accuracy score.
- Evaluation checks are assertions, not model judgements. The evaluator does not call a model, create gold labels, ingest production care data or promote results into the LCR. The empty held-out corpus remains `not_ready`; therefore this evaluator is implemented and tested, but no production/model accuracy result is currently available.


- `backend/quality/quality_scenario_matrix.json` defines seven integrated PostgreSQL scenarios spanning caregiver revocation/concurrent access, correction retry and recovery, Daily Care correction/time provenance, document upload/retry/rollback, document deletion lineage, Companion review commit rollback and turn-lease ownership.
- `backend/scripts/run_quality_scenario_matrix.py` validates that every scenario node is registered under its declared contracts and evaluates only exact-SHA, exact-run pytest evidence. It distinguishes scenario `PASS`, `FAIL` and `BLOCKED`; the matrix remains `PARTIAL` whenever its underlying contracts retain known gaps. Scenario pass is not full contract or clinical certification.
- The new scenarios are wired into the per-contract pytest evidence register. The backend evidence builder now embeds scenario-level results in `quality-engine-run-evidence.json`; the existing backend test job executes these registered node IDs as part of the full suite.

- `backend/app/request_metrics.py` now timestamps its privacy-minimised HTTP request event in UTC. The event still excludes request/response bodies, query strings, headers, care identifiers and exception messages.
- `backend/scripts/quality_runtime_monitor.py` evaluates exported request logs for one exact deployment SHA and explicit time window. It rejects non-allowlisted fields, sensitive keys, concrete resource-ID routes, duplicate request IDs, timezone-free events and mixed deployment evidence. Its report contains aggregate per-route latency/error, database query/checkout/lease and pool occupancy measures only; pool instrumentation coverage is reported explicitly (missing pool metrics remain null/zero coverage, never fabricated), and raw request IDs are not emitted.
- `backend/quality/runtime_quality_policy.json` is intentionally `draft`. The monitor may produce measured `PARTIAL` output while thresholds are unapproved; it cannot emit `PASS` or threshold-based `FAIL` until an operational reviewer, approval timestamp and change reference are recorded. No production log export, scheduled evaluator, dashboard or alert routing is connected yet.

- `backend/scripts/quality_decision_engine.py` derives `PASS`, `PARTIAL`, `BLOCKED` or `FAIL` per contract and for the system. It verifies the exact commit SHA, raw contract-register digest, workflow run ID, complete node inventory, test outcomes, overall result and contract-level outcome map before making a decision. It separately evaluates required infrastructure-layer evidence against the same commit.
- Decision precedence is `FAIL` for a valid observed failed check, then `BLOCKED` for missing/stale/malformed evidence, then `PARTIAL` when known gaps or uncovered failure modes remain, and `PASS` only when all evidence is complete and no known gaps remain. A failed test report is not mislabeled as missing evidence; a contradictory or stale report is blocked.
- The evidence builder can ingest optional exact-commit runtime-window and held-out accuracy artifacts. Runtime PASS/FAIL is accepted only when the threshold policy is approved; runtime PARTIAL remains PARTIAL. Accuracy measurements remain PARTIAL because measured per-domain rates are not themselves an approved acceptance threshold or clinical-validity claim. A stale artifact SHA or invalid digest blocks the decision.
- `backend/scripts/build_quality_run_evidence.py` embeds this decision in the exact-run evidence artifact. A passing backend workflow does not automatically mean the Quality Engine decision is `PASS`; known contract gaps remain visible as `PARTIAL`.

## Contract states

- `partially_mapped`: one or more known coverage gaps remain.
- `mapped_unverified`: mapping is complete enough to evaluate, but exact-commit execution evidence is not established.
- `verified`: no known gaps remain and exact SHA, successful workflow run, run ID, HTTPS run URL and test node IDs are recorded.

A structural validator passing means only that the register is internally traceable. It does not mean the mapped tests passed. A workflow-level artifact passing means only that its declared jobs passed for that commit. It does not automatically change individual contract states.

## Required verification layers

| Layer | What it can establish | What it cannot establish alone |
|---|---|---|
| Unit and deterministic API tests | Explicit code contracts and regressions | PostgreSQL transaction behavior or model quality |
| PostgreSQL integration | Constraints, migrations, transactions, isolation and persisted readback | Production database parity without production-like evidence |
| Live-model evaluation | Behavior of the tested model/runtime/prompt under the evaluated cases | General clinical accuracy or correctness on unseen cases |
| Browser E2E | Tested caregiver-visible journeys | Every browser, device or network condition |
| Recovery and fault injection | Behavior under the injected failure modes | Uninjected failure modes |
| Production telemetry | Observed runtime reliability for measured periods | Truth of care information or clinical validity |

## Accuracy measurement rules

Do not publish a single universal accuracy percentage. Measure separately by task and error type, with an independently labelled evaluation set and versioned evaluator:

- source attribution and reporter identity;
- extraction completeness and source-span correctness;
- claim support, contradiction and unsupported paraphrase;
- event time versus recorded time;
- correction and withdrawal propagation;
- person identity and authorization;
- change detection against comparable baseline windows;
- summary omission, distortion and certainty inflation;
- question selection and unnecessary caregiver burden.

Report sample size, class distribution, precision/recall where applicable, critical error counts, abstention/unknown behavior, confidence calibration only when validated, and evaluator/model/prompt versions. Do not infer calibration from model self-reported confidence.

The current accuracy dataset is NOT_READY: no independently adjudicated held-out cases exist, so no measured accuracy score is available. Existing consent-gated product telemetry provides useful workflow-failure signals, but raw-event time-based retention, scheduled aggregation/reviewer operations and a production quality dashboard remain outstanding. Clinical validity requires separately governed expert review and prospective evaluation. Software tests do not establish it.

## Operational quality signals

The target monitoring design must measure, without copying sensitive care text into ordinary logs:

- source-save success/failure and commit ambiguity;
- document upload, OCR and page-coverage outcomes;
- inference availability, timeout, malformed output and fallback;
- proposal accept/correct/reject outcomes;
- retrieval completeness and stale projection detection;
- background worker retry, dead-letter and recovery outcomes;
- authorization denials and cross-person probes;
- handoff approval freshness, recipient authorization and delivery outcomes;
- latency distributions and repeated caregiver-facing failures.

Each signal must distinguish a legitimate unknown or incomplete care record from a software processing defect. Do not create caregiver-facing alerts from an unreviewed quality heuristic.

## Remaining implementation work

The current contract register is deliberately partial. Remaining work includes:

1. Expand the policy-to-route/action/resource matrix from the complete runtime route inventory.
2. Map every required failure mode to specific test node IDs; add missing negative, concurrency and rollback tests.
3. Extend scenario tests across source capture, review, correction, withdrawal, LCR projection, Companion, appointments and handoffs.
4. Build independently labelled and versioned evaluation datasets for extraction, grounding, temporal reasoning, change detection and caregiver burden.
5. Add adversarial and live-Qwen evaluation with per-case outputs and regression comparison.
6. Expand failure injection for commit ambiguity, worker termination, object storage loss, retries and concurrent caregiver actions.
7. Verify browser-critical first-time and returning-caregiver journeys on exact frontend/backend SHAs.
8. Implement privacy-minimizing runtime quality telemetry and operational response procedures.
9. Record per-contract evidence only after the exact tests and enforcement boundaries have been reviewed.
10. Keep release certification blocked while any critical invariant lacks adequate evidence.

## Safety boundary

The Quality Engine may identify defects and produce reviewable engineering evidence. It must not silently mutate accepted LCR facts, resolve care contradictions, diagnose a person, or tell a caregiver that a care conclusion is correct merely because software checks passed.
