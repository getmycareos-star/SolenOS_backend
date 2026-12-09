# Controlled improvement execution

## Boundary

Product-learning and care-record governance are separate systems.

- Product-learning telemetry is consent-gated and contains bounded operational metadata, not care notes or LCR facts.
- The Living Care Record remains the only source of care information.
- A correction to an accepted care record follows the care correction/reconciliation lifecycle. It is not a product-improvement proposal and cannot be authorized by a learning reviewer.
- A verified product experiment does not authorize a software release. A release authorization does not deploy code or alter the LCR.

## Existing evidence and decision pipeline

1. Caregiver-scoped, consent-gated usage events and screened product feedback are collected.
2. Recurrence signals and k-anonymous aggregates are generated with explicit minimum population thresholds.
3. `app/services/learning_decision_engine.py` assesses eligible aggregates with a deterministic, versioned ordinal rubric.
4. The decision API exposes the evidence snapshot, missing denominators, evidence gaps, severity rubric and recommendation. The score is not a probability, failure rate, clinical risk score or causal claim.
5. A reviewer may accept, defer or reject a current decision. The source population digest and aggregate counts are rechecked before disposition or proposal conversion.
6. Only an accepted decision can create a normal improvement proposal.
7. Proposals have immutable baseline hashes, bounded test windows, owner, cohort, evaluation plan, numeric guardrails and stop conditions.
8. Approval is separated from proposal authorship. Verification requires measured results and GitHub verification of the canonical main-branch workflow, exact commit, trusted workflow/reporting components, artifact and named test outcomes.

## Separate software execution and release gate

Migration `20261209_01_learning_execution` adds `learning_change_executions`, one execution plan per verified improvement.

The execution plan records:

- Change class: retrieval, workflow, software, governance or observability.
- Screened root-cause summary.
- Affected repository components.
- Implementation specification.
- Affected quality-contract identifiers.
- Mandatory regression test node IDs, each required to exist in the verified experiment evidence.
- Repository component paths and quality-contract IDs are resolved against the checked-out backend tree and registered quality-contract catalogue; unknown references fail closed.
- A written rollback plan.

The implementation endpoint requires structured evidence for the exact canonical repository and main-branch GitHub Actions workflow. It verifies the submitted required tests before recording the implementation commit SHA and actor.

Release approval is a separate reviewer action. The approver must differ from both the original proposal author and the implementation evidence recorder. Authorization is recorded and audited; it does not deploy, migrate a production database, change a model, or mutate a care record.

A separate production release-record endpoint accepts an operator attestation only after authorization. The reported commit must match the authorized implementation commit, and the reporter must differ from both the approver and implementer. This is an operator-reported deployment reference, not independent proof that Railway or another production environment is serving that commit.

Rollback has its own state machine: `not_started -> required -> in_progress -> verified`. Requiring rollback is only permitted after a production deployment has been reported. Marking rollback verified requires exact-commit GitHub Actions evidence containing all mandatory regression tests. The API records evidence; it does not execute a Git revert or independently prove that a hosting platform reverted the deployment.

## Care correction and retrieval safety

Care correction, claim dependency impact, temporal currentness and source lineage remain governed by the care-continuity services. Their output is used to identify affected downstream claims and require reassessment. Product-learning reviewers cannot promote, rewrite or withdraw LCR assertions.

Retrieval and workflow proposals must identify the relevant source components and quality contracts, and their required tests must be included in exact-commit evidence. The execution record is a governance and traceability layer; it is not an automatic code generator, retrieval ranker, workflow optimizer or deployment orchestrator.

## Operational gates and limitations

- Learning maintenance and retention remain disabled unless their explicit environment approval, database identity and current Alembic-head gates pass.
- The current decision rubric has missing attempt denominators across workflows. It therefore reports limited evidence and does not calculate failure rates.
- Caregiver burden and downstream continuity outcomes are not yet established by matched-cohort measurement. No causal improvement claim is permitted.
- A successful test artifact does not prove a production deployment or a live production outcome.
- The release authorization endpoint is intentionally not a deployment endpoint.
- A rollback evidence record is not itself proof that an external platform deployment was reverted; the external rollback action and environment state must be independently confirmed.
- Exact-main CI and PostgreSQL migration results must be checked for the final commit before this subsystem is described as verified.

## Verification expectations

PostgreSQL tests must cover:

- One execution plan per verified proposal.
- No execution plan for an unverified proposal.
- Required tests are a subset of verified experiment tests.
- Implementation cannot be recorded without canonical exact-commit CI verification.
- Release cannot be authorized before implementation evidence.
- Proposal author and implementation recorder cannot approve release.
- Rollback cannot be required before release authorization.
- Rollback cannot be marked verified without exact-commit test evidence.
- All lifecycle transitions produce audit records.
- Product-learning withdrawal and maintenance never mutate care-record tables.

## Retrieval-quality measurement

The retrieval evaluator in `app.services.retrieval_quality_evaluation` scores an already executed `build_lcr_context` projection against synthetic, source-scoped golden judgments. Because LCR retrieval ranks records within source families rather than defining one global cross-source rank, precision@k, recall@k, reciprocal rank and graded nDCG are computed within each expected source family and macro-averaged. Per-source scores remain available for diagnosis.

A case can require complete candidate scans for specified source families and declare records that must never be represented as current. A partial, failed or unsearchable required source fails the coverage gate; a declared blocked/superseded record marked current fails the currentness gate. The evaluator returns metrics and failure codes only; callers should not persist raw caregiver queries or care payloads in benchmark reports.

This is an evaluation primitive, not proof of better retrieval. Two PostgreSQL-backed retrieval scenarios now invoke it against actual `build_lcr_context` output; a larger adversarial golden corpus and measured before/after baseline are still required before a retrieval improvement can be claimed.

## Downstream correction impact

The read-only endpoint `GET /care-continuity/claims/{claim_id}/downstream-impact` builds a bounded reverse traversal of declared `EvidenceClaimDependency` edges. It returns the transitive dependent-claim review queue, the latest persisted assessment metadata, and explicit reasons for review. It does not change accepted claims or append an assessment automatically.

The projection is person-scoped at both edge and endpoint level. Any edge whose endpoints do not both resolve inside the authenticated person's claims is excluded, counted as an integrity failure, and makes the impact set incomplete. Cycles, edge limits, node limits, and depth limits likewise prevent a complete-impact claim. When impact is incomplete, every discovered dependent is queued.

A downstream assessment timestamp after the source correction is not treated as proof that the reviewer considered that correction. Until an assessment stores an explicit dependency snapshot/version vector, every discovered dependent remains in the review queue.

Current limitation: this endpoint covers declared claim-to-claim dependencies only. Appointments, handoffs, care decisions, and generated summaries are not considered covered unless explicit typed dependency links are added and validated. No semantic dependency is inferred from proximity or matching text.

## Workflow duration comparison guard

A caregiver-supplied workflow baseline now records the adaptation version active when the baseline was captured. Outcome reporting compares only task instances from a strictly later adaptation version, with the existing minimum of three matched start/completion pairs for the same caregiver, workflow and task key. Events from the baseline version or earlier are not counted as post-change observations. This prevents same-version activity from being presented as a before/after comparison. Results remain descriptive and non-causal; they do not establish time saved or reduced caregiver burden.

Adaptation revision sequence numbers are not treated as preference versions. The immutable revision now stores separate preference and care-profile version counters. Legacy rows are interpreted from their ordered change-source history at read time; the migration does not rewrite append-only caregiver history or bypass forced row-level security.

## Typed downstream workflow impact

The claim correction impact endpoint now also traverses explicit typed relationships stored in `care_record_relationships`. Dependency edges are interpreted from dependent record to prerequisite record. The allowlist is limited to `depends_on`, `derived_from`, `summarizes`, `prepared_from`, `informed_by`, `supports_decision`, `supports_assessment`, and `uses_as_evidence`; descriptive relationships are not treated as dependencies.

The projection currently recognizes care assertions, care events, appointments, appointment workspace records, caregiver handoffs, care decisions, decision outcomes, significance assessments, open-loop records, insights, changes, situations, patterns, and care action outcomes. Every endpoint must resolve to an existing record carrying the same authenticated `person_id`. Unknown types, missing rows, cross-person links, edge truncation, cycles, node limits, or depth limits make the typed impact projection incomplete. The endpoint returns a typed review queue alongside the claim-only review queue.

This is still not proof of complete real-world propagation: existing workflow records have not been retroactively backfilled with dependency edges, and records with no declared edge are invisible to the graph. A timestamp or relationship alone never marks a downstream record as reassessed. No appointment, handoff, decision, assessment, summary, or accepted care assertion is silently rewritten.

### Workflow dependency link capture

Appointment workspace creation and revision now append explicit `depends_on` edges to the selected appointment and `uses_as_evidence` edges to validated attached evidence. Generated handoff drafts append `summarizes` edges to the exact persisted source records referenced by generated sections, after verifying each target belongs to the same care recipient. These links are lineage records only; they do not approve a handoff, validate clinical truth, or promote workspace notes into accepted LCR assertions. Existing historical records are not backfilled.

The generated-handoff source-link capture is exercised by the handoff-draft idempotency/review/share integration test using a persisted canonical care-fact source. The appointment-workspace PostgreSQL regression test verifies its appointment dependency edge. These tests are mapped to `QG-TYPED-DEPENDENCY-IMPACT-001`; their execution status remains pending CI.

## Immutable prerequisite snapshots for downstream reassessment

Every newly persisted `EvidenceClaimAssessment` now stores a `dependency_snapshot` version vector. The vector captures the assessed claim's transitive declared prerequisites, each prerequisite's current assertion status and latest care-state revision number, plus traversal completeness and integrity diagnostics. The snapshot is append-only with the assessment.

The downstream correction review queue no longer relies on assessment timestamps. A dependent claim clears only when its latest assessment contains a complete snapshot that includes the changed source claim and matches that source's current revision number and assertion status. Missing, stale, malformed, cyclic, truncated, or cross-person dependency evidence keeps the dependent claim queued.

Historical assessments receive the migration default empty object and cannot clear a new correction review. They must be reassessed to create a trustworthy version vector. This proves the recorded dependency versions, not clinical truth or semantic correctness.

Decision outcome creation now appends a `depends_on` edge to its parent care decision in the same database transaction. Decision and outcome evidence references also create `uses_as_evidence` lineage edges when present. This preserves downstream decision provenance for later correction review; it does not assert that evidence proves the decision or outcome.
