# SolenOS Full-System Release Certification Trigger

This file is an explicit, non-production trigger for the complete release-readiness verification programme.

Certification candidate refresh: preserve and complete validation independently for each exact Git commit; do not cancel an in-progress candidate when main advances.

Final candidate trigger: run the full backend, PostgreSQL, document, recovery, messy-care, Companion and Delta Engine verification matrix for this revision.

Certification refresh after request-bound PostgreSQL session and SCAL identity-isolation regression changes: execute the full verification matrix against this commit.

Benchmark gate enabled: the messy-care longitudinal PostgreSQL benchmark is included in the exact-commit release certification.

Exact-commit refresh: include SCAL authorization, request-bound PostgreSQL tenant context, caregiver identity isolation, and all dependent persistence regressions.

Quality Engine refresh: rerun the complete seven-workflow backend certification whenever quality contracts, exact test mappings, per-contract outcome capture, accuracy-evaluation policy/dataset governance, or the certification aggregator changes. The refresh also applies to quality-evidence validator logic and its regression tests, product telemetry privacy/retention contracts, caregiver adaptation quality contracts, four-state quality decisions, the held-out per-domain evaluator, the integrated scenario matrix, and privacy-preserving runtime quality monitoring.

A commit that changes this file causes the following main-branch verification workflows to run against the same backend commit:

- Backend validation and full backend regression suite
- PostgreSQL migration, provenance, significance, identity, and care-continuity integration
- PostgreSQL document lifecycle and isolated object-storage integration
- Backup and recovery verification
- PostgreSQL change-pattern integration
- Backend main validation, followed by live Companion and Delta Engine Qwen acceptance
- Quality Engine backend certification, which aggregates the exact-SHA results from all seven required backend workflows and publishes a separate commit status

The frontend release-certification workflow records the exact backend and frontend SHAs and requires the corresponding workflow runs to finish successfully before publishing its evidence artifact.

All databases and object storage used by these workflows must be isolated CI resources. Live Qwen acceptance uses an isolated CI Ollama runtime. This trigger does not authorize or perform production deployment, production migration, production database access, or production data mutation.

The Quality Engine publishes a separate exact-SHA commit status, `solenos-quality-engine-contract-decision`. `PASS` maps to success; `PARTIAL` remains pending until known coverage gaps are closed; `BLOCKED` and `FAIL` prevent certification. The seven-workflow aggregator requires both all seven workflow runs and this separate Quality Engine decision status before it can publish success. The backup/recovery workflow is also explicitly triggered by the Quality Engine evidence builder, contract validators and runtime/accuracy/scenario evaluators. Runtime quality evidence also records whether SQLAlchemy pool gauges were actually present; missing instrumentation is disclosed as zero coverage rather than interpreted as zero usage. The current registry inventory is 21 contracts, 276 unique mapped test node IDs (321 contract-to-test mappings), and 26 uncovered failure modes; those uncovered modes intentionally prevent a full PASS.

The marker itself is not evidence of a successful run. Only the workflow results and generated evidence artifacts for the exact commit are evidence. The Quality Engine backend certification remains pending until every required workflow for that exact SHA has completed successfully; a skipped or missing workflow is not a pass.
