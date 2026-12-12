# SolenOS Self-Assessment and Improvement Intelligence

## Current implementation contract

This is one orchestration subsystem. It consumes evidence from existing LCR, Person Understanding, caregiver adaptation, and product-learning systems. It does not create parallel care facts, a second LCR, or autonomous production-change agents.

### Runtime entry points

| Endpoint | Scope | Behaviour |
|---|---|---|
| `GET /api/v1/self-assessment/registry` | Audited learning reviewer | Returns the versioned 15-capability registry; access is reviewer-authenticated and audit-logged. |
| `GET /api/v1/self-assessment/latest` | Authenticated caregiver + person, `view_lcr` | Returns the latest immutable snapshot and current invalidation/freshness state. |
| `GET /api/v1/self-assessment/history` | Authenticated caregiver + person, `view_lcr` | Returns only that caregiver's snapshots. |
| `POST /api/v1/self-assessment/run` | Authenticated caregiver + person, `view_lcr` | Reuses an unchanged snapshot; rebuilds when a dependency event or engine/registry version changes. |
| `POST /api/v1/self-assessment/run?force_full=true` | Authenticated caregiver + person, `view_lcr` | Forces a full rebuild; requires a stable `Idempotency-Key` header. |
| `GET /api/v1/self-assessment/runs` | Authenticated caregiver + person, `view_lcr` | Returns scoped run attempts, completion/failure status and retry count. |
| `GET /api/v1/self-assessment/strategic-evolution` | Individually authenticated learning reviewer | Reads the existing k-anonymous product-learning and governed-experiment pipeline. It never joins person-level care records. |
| `POST /api/v1/self-assessment/quality-evidence` | GitHub Actions OIDC from the exact-main certification workflow | Verifies the signed workflow identity, exact source artifact digest and all seven exact-SHA workflow outcomes before append-only PostgreSQL ingestion. |
| `GET /api/v1/self-assessment/quality-evidence/latest` | Audited learning reviewer | Reads the latest system-level CI evidence without joining it to a person's care record. |

### Core implementation

- `backend/app/services/self_assessment.py`: single capability registry, assessment evaluator, deterministic fingerprinting, evidence adapter, metric contracts, source-to-capability dependency map.
- `backend/app/api/self_assessment.py`: authorization-bound API, snapshot reuse/full rebuild, freshness reporting, and reviewer-only strategic evolution evidence.
- `backend/app/models/self_assessment.py`: immutable caregiver-scoped assessment snapshots, invalidation records and system-level Quality Engine evidence.
- `backend/app/services/quality_engine_evidence.py`: GitHub OIDC verification, exact-SHA seven-workflow validation and artifact digest checking.
- `backend/alembic/versions/20261212_11_quality_engine_evidence.py`: append-only system-level evidence table, forced RLS and least-privilege runtime grants.
- `.github/workflows/quality-engine-release-certification.yml`: exact-SHA workflow aggregation, source artifact download, certification-envelope retention and optional OIDC-authenticated PostgreSQL ingestion.
- `backend/alembic/versions/20261212_04_self_assessment_snapshots.py`: snapshot persistence.
- `backend/alembic/versions/20261212_06_self_assessment_invalidation.py`: snapshot invalidation columns, event table, RLS policies, least-privilege runtime grants, and source mutation triggers.
- `backend/alembic/versions/20261212_07_self_assessment_runs.py`: durable run state, scoped RLS, retry idempotency and a single-active-run constraint.
- `backend/app/services/lcr_context.py`: canonical person-scoped source envelope and retrieval coverage.
- Existing `CareContinuityExecutionReceipt`: append-only, idempotent proof that correction reconciliation completed in the caller-owned transaction.
- Existing Person Understanding projection invoked by LCR context: dimensions, baseline candidates, behavioural/change evidence, relationship evidence, and its existing improvement-intelligence projection.
- Existing caregiver adaptation models and capacity service: private caregiver profile/events and adaptation state.
- Existing `CaregiverWorkflowBaseline` and `ProductUsageEvent`: paired, version-aware task-duration evidence, only when improvement consent is active.
- Existing `LearningDecision`, `LearningImprovement`, and `LearningChangeExecution`: reviewer-controlled prioritization, proposal, experiment, verification, release and rollback workflow.

## Evidence and capability state rules

The assessment reads the canonical LCR context rather than querying guessed table names. Evidence references contain source, source record ID, source timestamp and revision metadata. Rows without a usable source timestamp are not counted as time-bound evidence. Rows after the assessment's database timestamp are excluded from evidence references.

The system distinguishes:
- implementation exists;
- evidence provider is integrated;
- traceable evidence is present;
- evidence meets the minimum measurement threshold;
- reliability is independently verified;
- improvement is demonstrated by separate outcome evidence.

A database row is not proof of service integration. A traceable row is not proof of reliable operation. No capability is promoted to `operational` without independent reliability verification. Missing evidence is not treated as a negative care observation.

### Capability provider mapping

| # | Capability | Runtime evidence provider | Current boundary |
|---:|---|---|---|
| 1 | Continuous Care Understanding | LCR context + Person Understanding dimensions, assertions, observations and claim assessments | Partial evidence; freshness/retrieval reliability still requires independent evaluation. |
| 2 | Personal Baseline Refinement | LCR baselines and Person Understanding baseline dimensions | Baseline evidence is scoped to the person; stability remains subject to source coverage and review. |
| 3 | Information Quality Improvement | LCR assertions, provenance, contradictions, reviews, gaps and missing-information sources | Evidence presence is measured; completeness and conflict resolution remain thresholded. |
| 4 | Care Coordination Improvement | Open-loop records/intelligence, questions, appointments, workspaces and action outcomes | Unresolved responsibilities and outcomes are represented as source evidence. |
| 5 | Intelligence Quality Improvement | Claim assessments, evidence reviews and change-analysis runs | Unsupported conclusions and retrieval accuracy remain insufficient without independent labels. |
| 6 | Caregiver Adaptation | Caregiver-private adaptation profile/events and capacity assessment | Authorization and usefulness are not inferred from profile existence. |
| 7 | Early Identification Improvement | Longitudinal observations, care events and Person Understanding change/pattern evidence | No diagnosis or prediction; detection precision needs independent labels. |
| 8 | Caregiver Burden Reduction | Consent-gated workflow baselines, paired start/completion events and caregiver feedback | Descriptive before/after timing only; no causal time-saved or burden-reduction claim. |
| 9 | Information Integration Improvement | LCR source envelope, provenance and reconciliation records | Source coverage and lineage are explicit; reconciliation quality needs validation. |
| 10 | Relationship Discovery | Person Understanding relationship evidence, observations and provenance | Relationship hypotheses retain uncertainty; no causal claim. |
| 11 | Trust and Reliability Improvement | Care-state revisions, corrections, provenance and evidence reviews | Database integrity evidence does not by itself prove cross-person isolation or recovery reliability. |
| 12 | Capability Gap Detection | Existing improvement-intelligence projection plus versioned registry | The registry and returned gaps are evidence; empty gap output is not proof of no gaps. |
| 13 | Care Continuity Improvement | Handoffs, open loops, questions and action outcomes | Transfer completeness and unresolved matters remain distinct. |
| 14 | Autonomous Quality Assurance | Exact-main Quality Engine artifact, seven-workflow certification envelope, GitHub OIDC ingestion and reviewer-only system evidence endpoint | System-level software evidence is `partial` after successful ingestion; it is not clinical validation. The caregiver-scoped snapshot remains unknown because CI evidence is not a care-recipient source. |
| 15 | Strategic Capability Evolution | Existing k-anonymous aggregates, LearningDecision, LearningImprovement and LearningChangeExecution | Exposed only through the reviewer-authenticated system-level endpoint; individual caregiver records are never joined. |

## Measurement contracts

All 12 metric names are registered with an explicit source contract, evaluation version, timestamp, 30-day observation window, minimum denominator, numerator, denominator, confidence and limitations.

Metrics currently calculated when source coverage is complete and the minimum sample is met:
- information completeness;
- provenance coverage;
- contradiction resolution;
- baseline stability (source-assessed stability, not external validation);
- handoff completeness;
- correction propagation (completed caller-transaction reconciliation, complete typed dependency/endpoint enumeration, and revision-checked review of every declared downstream consumer; not clinical correctness);
- caregiver effort (matched, consented workflow comparisons; descriptive only).

These remain `insufficient_evidence` until independent datasets or receipts are connected:
- change detection precision;
- missed-change rate;
- retrieval accuracy;
- persistence reliability;
- unsupported inference rate.

The minimum sample threshold is five. Truncated or partial source scans do not produce a metric rate. Zero denominator is not reported as zero performance.

## Invalidation and rebuild behaviour

Migration `20261212_06_self_assessment_invalidation` creates a PostgreSQL event stream with person/shared versus caregiver-private scope. It adds triggers to canonical LCR source tables and caregiver adaptation, consent, workflow-baseline and consented usage tables.

- Shared LCR mutations create shared invalidation events visible to authorized caregivers for the same person.
- Caregiver perspectives, adaptation state, consent and workflow telemetry create caregiver-private invalidation events.
- Product usage invalidation is gated by the explicit data-improvement consent contract.
- Triggered invalidation updates only the current caregiver's snapshot; shared invalidation events let other authorized caregivers detect staleness without exposing private caregiver events.
- Snapshot and invalidation-event tables use forced PostgreSQL RLS.
- Runtime snapshot updates are restricted to `invalidated_at` and `invalidation_reason`.
- Repeated assessment requests with no dependency events reuse the immutable snapshot.
- Each execution has a PostgreSQL run record with idempotency key, attempt count, engine/registry version, dependency cursor, snapshot reference, completion or safe failure code.
- Failed runs can be retried with the same dependency cursor. Runs left in `running` for more than two hours are reclaimed; a partial unique index prevents concurrent runs for the same caregiver/person scope.
- A changed dependency cursor causes incremental capability-state recomposition. The rebuild records the triggering source events and maps them to affected capabilities; unknown dependencies conservatively affect all 15.
- Source events invalidate snapshots immediately, but there is not yet a background consumer that automatically starts reassessment. Reassessment currently runs synchronously when the authenticated caregiver/operator calls `POST /run`; no production scheduler or worker was added.

The current implementation performs incremental capability-state recomposition: it reuses prior evidence for unaffected capabilities, recalculates affected capabilities from the current LCR evidence envelope, and recomputes all quality metrics. Source collection remains a full LCR-context read because Person Understanding shares cross-capability dependencies. A deterministic convergence test proves the incremental composition equals a full assessment for the same evidence snapshot, as-of time and engine version. Selective source-query pruning remains a separate performance optimization, not a correctness shortcut.

## Improvement governance

Person-scoped assessments do not automatically create global product proposals. Individual care information is not fed into population learning.

The system-level strategic endpoint reuses existing k-anonymous product-learning records and the existing reviewer-governed decision/experiment/release workflow. Eligibility retains the existing minimum of five distinct people and the configured subject threshold. Proposal creation, approval, experiment execution, verification, release and rollback remain human-governed through the existing learning APIs.

## PostgreSQL validation

`backend/tests/test_self_assessment.py` covers deterministic assessment fingerprints, metric thresholds, evidence timestamps and dependency mapping.

`backend/tests/test_self_assessment_postgres.py` is skipped unless `DATABASE_URL` points to PostgreSQL. It verifies:
- migration-installed RLS and invalidation triggers;
- real LCR source evidence in the assessment;
- all 15 registered capabilities and all 12 metric contracts;
- shared invalidation event persistence;
- unchanged snapshot reuse;
- stale detection after a new care-state revision;
- full rebuild and affected-capability lineage;
- person-scope isolation;
- reviewer-only strategic-evolution access.
- exact-main Quality Engine artifact validation, global evidence-table RLS and append-only mutation rejection.

SQLite is not accepted as a substitute for these integration tests.

## Remaining acceptance work

1. The verified artifact path and OIDC-authenticated PostgreSQL ingestion endpoint are implemented. Activation remains pending: deploy the migration/API and set the repository variable `SOLENOS_QUALITY_EVIDENCE_INGEST_URL` to the deployed `/api/v1/self-assessment/quality-evidence` endpoint. Until a successful ingestion response and reviewer read-back are observed, the runtime evidence state remains unknown. The caregiver-scoped assessment still does not import global CI results.
2. Add independently labelled change-detection and retrieval evaluation datasets before reporting precision, missed-change or retrieval-accuracy rates.
3. Correction propagation now requires the append-only caller-transaction receipt, complete typed dependency/endpoint enumeration, and a revision-checked review outcome for every declared downstream consumer. It remains a workflow-convergence measure, not clinical correctness.
4. Implement selective LCR source-query pruning only after dependency completeness is proven; current incremental capability recomposition already has a full-versus-incremental convergence test.
5. Add bounded retention/compaction for invalidation events after proving no active snapshot depends on them.
6. Add frontend operator presentation only after backend authorization and evidence contracts are certified. Caregiver UI should expose only actionable missing/conflicting information, not the internal capability registry.

No production deployment, Railway configuration change or production data mutation is part of this implementation.
