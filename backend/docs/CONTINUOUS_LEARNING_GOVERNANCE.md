# Continuous product learning: governance and operating contract

## Purpose

SolenOS learns whether its product workflows are understandable, reliable and useful to caregivers. This subsystem is product-quality telemetry, not a clinical inference engine and not a second source of care facts.

The Living Care Record remains the only source of truth for care information. Usage events and product feedback must never create, correct, rank or reinterpret LCR facts.

## Permitted inputs

The learning API accepts a closed event taxonomy and a closed property allowlist. Permitted signals include:

- Workflow entry and completion.
- Coarse API write success/failure outcomes.
- Validation, retrieval and document-extraction failures.
- Caregiver acceptance, correction or rejection of an AI/document suggestion.
- Appointment and handoff workflow outcomes.
- Explicit caregiver-submitted feedback category, workflow, rating and optional detail.

Usage-event properties are restricted to bounded scalar values such as workflow stage, duration bucket, failure code, correction kind and entry point. The API rejects arbitrary keys and free-form event payloads.

Never send care-note text, document contents, Companion prompts or responses, names, person IDs, caregiver IDs, situation IDs, LCR assertion IDs, URLs with identifiers, or correction text as behavioural telemetry. The browser event helper must remain best-effort: telemetry failure must not delay or change a care operation.

## Consent and identity boundaries

Persist usage events and feedback only when all of the following are true for the bearer-token-bound caregiver and care recipient:

1. Improvement consent is explicitly enabled.
2. The consent record is not revoked.
3. Required medical, privacy, multi-caregiver and no-advertising acknowledgements are all true.

The backend is authoritative. Client-side consent checks improve user experience but never replace backend enforcement. Internal learning reviewers use individually issued opaque credentials; only token hashes are stored. Roles are `read_only`, `reviewer` and `admin`; only `reviewer` and `admin` may perform write operations. Credentials expire (default CLI provisioning: 90 days) and can be revoked individually or by reviewer ID.

Event idempotency and recurrence signals are scoped by both care-recipient and caregiver identity. A caregiver must not see another caregiver's learning summary or feedback.

## Interpretation limits

A repeated interaction is not proof of caregiver intent, clinical change, care need, diagnosis, medication adherence or an AI error. It is an operational signal for investigation.

Recurrence signals require at least three matching events within 30 days. Their confidence is deliberately zero because no calibrated probability model exists. Do not convert evidence counts into confidence scores.

Cross-person aggregates use a rolling 30-day window and require at least five distinct care recipients. Reviewer-facing aggregate records omit care-recipient and caregiver identifiers. Do not lower this threshold to make a small pilot appear statistically stronger.

## Human review and improvement lifecycle

1. Caregiver feedback is stored as feedback, not training data.
2. Reviewers triage, resolve or reject feedback with an audit record.
3. The reviewer aggregation operation computes k-anonymous product patterns.
4. A proposed improvement must reference a qualifying aggregate and include a hypothesis, success criteria and baseline metrics.
5. A proposal can move through proposed, approved, testing and verified, or rejected. Approval requires numeric guardrail and stop-condition thresholds; verification fails closed if any declared guardrail or stop-condition metric is missing.
6. Verification requires measured result metrics, a reviewer note and structured commit, workflow and test evidence (see Experiment framework).

No endpoint in this subsystem automatically trains, fine-tunes, deploys or changes a model. A verified product improvement is not permission to change clinical logic. Any model change needs its own evaluation, safety review, release approval and rollback plan.

When consent is withdrawn, delete that caregiver's usage events, feedback, recurrence signals and queued training examples; recompute affected aggregates; remove proposals whose underlying aggregate no longer qualifies or whose evidence metrics changed. Never delete or modify the caregiver's LCR as part of product-learning withdrawal.

## Implementation status (read this first)

| Area | Status |
| --- | --- |
| Time-based retention purge (`app/services/learning_maintenance.py`) | Implemented with PostgreSQL integration coverage; current exact-commit CI execution remains pending. Runs only when enabled. |
| Unattended aggregation | Implemented with a separate `SOLENOS_LEARNING_AGGREGATION_ENABLED` gate and `scripts/run_learning_aggregation.py`. It requires PostgreSQL at the exact Alembic heads, rechecks activation/schema readiness after acquiring the advisory lock, and does not run retention deletion. A Railway cron service may invoke `python scripts/run_learning_aggregation.py` at a bounded cadence (for example, daily); source code does not create or enable that service. Not enabled by this code. |
| Feedback de-identification (`app/services/learning_deidentification.py`) | Implemented as fail-closed heuristic screening. Not anonymisation. |
| Experiment lifecycle (`app/services/learning_experiments.py`) | Implemented: immutable baseline, design gates, structured GitHub-verified evidence, and independent approval by a reviewer other than the proposer. Current exact-commit CI execution remains pending. |
| Reviewer identity/API credentials | **Implemented on main.** Individually issued high-entropy credentials are stored as SHA-256 hashes, have reviewer IDs, roles, expiry and individual revocation. Read-only credentials cannot mutate review state. Legacy shared env-token authentication is accepted only under `APP_ENV=test`. |
| Reviewer console (frontend) | **Implemented on frontend main.** `/ops/learning-review` uses a same-origin login route, server-only proxy, HttpOnly/Secure/SameSite=Strict cookie, Origin/Sec-Fetch-Site checks, endpoint allowlist and no-store responses. The login/proxy APIs are disabled unless the Netlify production context explicitly sets `SOLENOS_LEARNING_REVIEW_CONSOLE_ENABLED=true`; deploy previews remain blocked. The raw credential is transiently held in the login component only long enough to POST it to the same-origin session route, then cleared; the browser session uses an HttpOnly cookie and the token is not persisted in localStorage or sessionStorage. This is individual credential login, not SSO/MFA. |
| Enabling the worker, setting env vars, applying migrations through `20261208_04_learning_reviewers` | **Configured outside code.** No migration or deployment has been performed by this change. |
| CI wiring of `tests/test_learning_maintenance_postgres.py` into `.github/workflows/postgres-migration-validation.yml` | **Implemented on main.** The PostgreSQL migration workflow runs the maintenance suite after the continuous-learning PostgreSQL suite. The test module also refuses to run destructive cleanup unless `APP_ENV=test`, the target is PostgreSQL, the database name contains `test`, and the host is local. CI result must still be checked for each exact commit. |
| GitHub verification of evidence commit/run/tests | **Implemented for the canonical `Backend tests — main validation` workflow.** Verification queries GitHub for the exact main-branch run, checks the pinned workflow, test runner, test image, result validator, reporter and registry revisions, checks the successful test job, downloads the exact-SHA quality report artifact, compares its registry SHA-256 to the pinned registry content, and checks each submitted test node ID is recorded as passed. Other workflows are rejected until they publish equivalent exact-run evidence. |

Nothing in this document claims a production deployment, a passing production migration or a running worker.

## Retention policy

Retention windows are validated settings (`RetentionPolicy`), deliberately separate from the 30-day aggregation window. Defaults are conservative and set by product judgement, not legal advice; confirm them with legal/privacy review before pilot scale.

| Data | Default | Env override | Rationale |
| --- | --- | --- | --- |
| Usage events (by `received_at`) | 90 days | `SOLENOS_LEARNING_RETAIN_USAGE_DAYS` | Must be at least signal retention plus the 30-day recurrence evidence window (enforced; default 60 + 30 days) so live signals never retain dangling event IDs. |
| Learning signals | 60 days | `SOLENOS_LEARNING_RETAIN_SIGNALS_DAYS` | Recurrence signals use a 30-day window; source usage events are retained for at least 30 days longer. |
| Feedback free text and reviewer resolution note | 90 days, then set to NULL | `SOLENOS_LEARNING_RETAIN_FEEDBACK_DETAIL_DAYS` | Raw detail is the riskiest field; it is removed even where the row survives. |
| Feedback rows | 180 days, then deleted | `SOLENOS_LEARNING_RETAIN_FEEDBACK_DAYS` (>= detail days) | Category, workflow and rating remain linked to a person id; no reason to keep that linkage longer than a triage cycle. |
| Queued training examples | 90 days | `SOLENOS_LEARNING_RETAIN_TRAINING_EXAMPLE_DAYS` | Examples are never trained on automatically; unreviewed examples must not accumulate. |
| Aggregates (by `window_end`) | 120 days | `SOLENOS_LEARNING_RETAIN_AGGREGATE_DAYS` | Count snapshots require k >= 5. The scoped HMAC population digest is pseudonymous integrity metadata, not anonymous data; it is not exposed by reviewer APIs. Aggregates referenced by a proposal are kept because the proposal baseline must stay auditable. |

The source-event retention invariant is enforced in code: `usage_events_days` must be at least `signals_days + 30` days, and expired recurrence signals are deleted before their source usage events. This prevents a live signal from retaining dangling evidence-event IDs. Mechanics: each batch deletes (or scrubs) up to `SOLENOS_LEARNING_RETENTION_BATCH_SIZE` rows (default 500) ordered by timestamp then id with `FOR UPDATE SKIP LOCKED`, in its own transaction, for at most `SOLENOS_LEARNING_RETENTION_MAX_BATCHES` batches (default 20) per run. A row locked by a concurrent consent withdrawal is skipped and handled next run; reruns are idempotent. Strictly older than the cutoff is purged; a row exactly at the cutoff is kept. Retention never touches the Living Care Record or any care table, and does not replace consent-withdrawal erasure, which stays immediate and unchanged. Audit rows and run records hold counts only, never content or identifiers. Proposals, verification evidence and audit events are governance records and are not purged by this job.

## Unattended maintenance contract

There was no general scheduler in the backend; existing background work is a set of asyncio loops started from `lifespan` in `app/main.py`. The learning loop follows that pattern and is **off unless `SOLENOS_LEARNING_MAINTENANCE_ENABLED=true`, explicit retention-policy sign-off metadata is present, and PostgreSQL is at every current Alembic head**. The lifespan gate checks all three before starting the worker; the worker and one-shot runner recheck them before each maintenance cycle. This prevents deployment from silently beginning data deletion and blocks activation until the retention windows have been reviewed and the migration is applied.

- Each cycle runs retention, then aggregation. Interval: `SOLENOS_LEARNING_MAINTENANCE_INTERVAL_SECONDS` (default 21600, clamped to 300-86400).
- Singleton across replicas: each job takes a PostgreSQL session advisory lock on a dedicated connection; a replica that cannot take it records nothing and skips. The lock is released on crash because the connection ends.
- Every run writes a `learning_maintenance_runs` row (job, trigger, status, counts, error type) and an audit event `learning.maintenance.succeeded|failed`. Runs still `running` after one hour are marked `abandoned` at the next start.
- Fail closed: an aggregation error rolls back the whole transaction, so no partial aggregate set is committed; the failure is recorded and the lock released.
- Aggregation is idempotent: the fingerprint is workflow, event name and window-end date, so re-running the same day updates rows in place. Each aggregate also stores a scope-specific HMAC-SHA-256 digest of the contributing subject set, keyed from the server secret (never raw subject IDs); a membership change invalidates proposals even when event count and distinct-subject count remain unchanged. Rotating the server secret changes these digests and deliberately forces aggregate review again. Treat the digest as pseudonymous metadata: restrict database access and do not expose or export it. Rows below k=5 are never written, and existing sub-k aggregates are removed with their proposals. If retention fails or is locked by another replica, aggregation is skipped for that cycle.
- Heartbeat: worker name `learning_maintenance` in `operational_worker_heartbeats`.
- One-shot alternative for an external scheduler: `python scripts/run_learning_maintenance.py` (exit 1 if a job failed). It uses whatever `DATABASE_URL` is set.

Configured outside code (not done by this change): apply the Alembic migration through the normal release process, set `SOLENOS_LEARNING_MAINTENANCE_DATABASE_NAME` to the exact `current_database()` value expected for that environment, and run `python scripts/preflight_learning_maintenance.py` against the exact target. Both scheduled job paths recheck this database-name confirmation and the migration head after taking their advisory lock. **Aggregation-only activation** is separately available through `SOLENOS_LEARNING_AGGREGATION_ENABLED=true` and `python scripts/run_learning_aggregation.py`; it requires PostgreSQL at the exact repository migration heads but does not perform retention deletion or feedback-detail scrubbing. **Retention activation remains blocked** until privacy/legal approval of the retention windows is obtained and recorded with `SOLENOS_LEARNING_RETENTION_POLICY_APPROVED=true`, `SOLENOS_LEARNING_RETENTION_POLICY_APPROVED_BY`, timezone-aware `SOLENOS_LEARNING_RETENTION_POLICY_APPROVED_AT`, and `SOLENOS_LEARNING_RETENTION_POLICY_VERSION`; only then set `SOLENOS_LEARNING_MAINTENANCE_ENABLED=true` and use `python scripts/run_learning_maintenance.py` or a scheduled worker. Configure heartbeat/failure alerting. No production settings are changed by source commits.

## De-identification

Feedback `detail` is screened before storage. Text that looks like a clinical narrative, medication name or dose, diagnosis, vital sign, age, name, address or postcode, identifier number, written date, pasted clinical note, multi-line paste, or is over 500 characters is rejected with HTTP 422 and nothing is stored or logged; the response names reason categories only. Reviewer resolution notes on feedback and recurrence signals pass through the same fail-closed screen and 500-character cap; sensitive reviewer notes are rejected before status or note changes are committed. Experiment proposal titles, hypotheses, verification notes and string-valued metrics are also screened before persistence; hypotheses and verification notes are capped at 500 characters. Structured numeric metrics remain preferred. Unicode is normalised (NFKC), zero-width characters are removed, and spaced-out or digit-substituted spellings are checked. Accepted text still has emails, links, numeric dates and phone-like digits redacted. Staging of improvement examples uses the same screen and drops rejected text.

Limits: this is a heuristic and will miss indirect identifiers, rare narratives and non-English medical terms, and it will reject some harmless text. It is risk reduction, not anonymisation. Raw text is never read by aggregation, never listed in aggregates, and must never be sent to a model API. Prefer structured categories and ratings; the caregiver UI should keep discouraging free text.

## Experiment framework

A proposal (`learning_improvements`) records an immutable baseline: `baseline_metrics` plus its source aggregate counts, hashed into `baseline_sha256` and protected by a database trigger that rejects later changes to the baseline, its hash or the aggregate. Lifecycle: proposed, approved, testing, verified, or rejected from any non-terminal state; verified and rejected are terminal.

- Approval requires owner, a test window (end after start, at most 90 days), cohort/eligibility, guardrails (`{metric: max_allowed}`), stop conditions (`{metric: threshold}`) and an evaluation plan. Design is editable only while proposed (`PATCH /reviewer/improvements/{id}/design`).
- Testing can start only inside the approved window.
- Verified requires measured results, a note, every guardrail metric present and within limit, no stop condition reached, and a structured `verification_evidence` record: repository, 40-hex commit SHA, workflow name and run id, conclusion `success`, completion time at or after the window start, and one or more `backend/tests/...::test` ids with outcome `passed`. The evidence, results and baseline hash are bound into `evidence_binding_sha256`. A free-form `verification_artifact_ref` is no longer evidence.
- If the aggregate population changes (withdrawal, recomputation) or falls below k, proposals derived from it are deleted and an audit event `learning.improvements_invalidated` records the count. This includes verified proposals; their audit trail remains.
- Every transition is audited. The backend independently calls the GitHub REST API for the canonical backend validation workflow, checks the run SHA/branch/conclusion, requires the successful `test` job, downloads the exact-SHA quality-contract artifact, and verifies every submitted test node ID is marked passed. The verifier fails closed on API errors, missing/expired artifacts, mismatched SHAs, unpinned workflow/reporter/registry files or incomplete test reports. Configure a read-only `GITHUB_TOKEN` (or `GH_TOKEN`) with repository Contents and Actions read access on the backend runtime to avoid unauthenticated API rate limits; never expose it to the frontend. This currently supports only the canonical backend validation workflow; do not submit evidence from a different workflow. `approved_by` records the independent approver. The proposer cannot approve their own proposal; this is enforced by the backend. The approving reviewer may also verify the experiment.
- A verified experiment is not permission to change clinical logic or models; those need their own evaluation and release approval.

## Reviewer console and reviewer controls

The reviewer console is implemented on frontend `main` at `/ops/learning-review`. It authenticates individually issued backend reviewer credentials through a same-origin session route and server-side API proxy. The browser session uses an HttpOnly, Secure-in-production, SameSite=Strict cookie; the raw credential is not persisted in localStorage or sessionStorage. Mutations are same-origin checked, proxy routes are allowlisted, and production access is disabled unless `SOLENOS_LEARNING_REVIEW_CONSOLE_ENABLED=true` is explicitly configured. This is not SSO or MFA, and there is no production telemetry dashboard.

Backend credentials are individually issued, stored only as SHA-256 token hashes, expiring and individually revocable. The provisioning CLI serializes issuance and rejects a second unexpired credential for the same normalized reviewer ID; revoke before reissuing. `read_only` cannot mutate review state. `reviewer` and `admin` are both write-capable; `admin` currently has no separate elevated policy surface. The legacy shared environment token is accepted only in explicit test mode. Credential provisioning and revocation remain operator CLI operations, not console administration. Reviewer IDs are operator-assigned labels, not independently identity-proofed human identities. Two-person approval therefore depends on assigning exactly one reviewer ID per person and keeping credential issuance controlled; this is not a substitute for SSO/MFA.

Experiment approval now enforces dual control: the reviewer who created a proposal cannot approve it. The check compares the authenticated reviewer identity with the persisted proposal author on the backend; client-supplied identities cannot bypass it. The same reviewer who independently approved may advance the experiment through testing and verification. This is a two-person proposal/approval control, not a three-person separation-of-duties system. SSO/MFA, reviewer credential administration UI, and independent verification by a third reviewer remain unimplemented.

## Operator runbook

1. Before enabling: apply the migration to the target database through your normal release process, confirm `learning_maintenance_runs` exists, then set the env vars above.
2. Healthy signs: a recent `learning_maintenance` heartbeat; recent `succeeded` rows in `learning_maintenance_runs`; counts that decline to near zero on repeat runs.
3. Metrics to watch: rows purged per run by type; `feedback_detail_scrubbed`; `aggregates_removed_below_k`; `proposals_invalidated`; failed or abandoned runs; heartbeat age.
4. Failure modes: lock held by a stuck session (jobs skip until it ends; terminate the backend session holding advisory lock 7201001 or 7201002); repeated `failed` runs (read `error_type`, rerun the one-shot script); runs that never reach batch limits (raise `MAX_BATCHES`); invalid retention env values (the run fails with `ValueError` and deletes nothing).
5. Manual recovery: rerun `python scripts/run_learning_maintenance.py` against the intended database. It is idempotent. Purged data cannot be restored from this subsystem; restore from backups only with privacy review, because restored rows may include withdrawn data.
6. Withdrawal after a purge or aggregate run: consent withdrawal still deletes immediately and invalidates proposals; no operator step is needed.

## Operational requirements and known limits

- Run the PostgreSQL migration chain before enabling the subsystem.
- Run `tests/test_continuous_learning_postgres.py` against migrated PostgreSQL.
- Provision individual reviewer credentials with `python scripts/manage_learning_reviewers.py`; never use the legacy shared environment token outside explicit test mode. Keep raw reviewer credentials out of source control, browser bundles, local storage and chat.
- Reviewer operations are audit logged.
- Aggregation can still be triggered by a reviewer (`POST /reviewer/aggregate`); the unattended loop is opt-in. No production model-training job exists.
- The feedback screen is heuristic and does not guarantee de-identification. Do not describe redaction as anonymization.
- Run `tests/test_learning_maintenance_postgres.py`, `tests/test_github_experiment_verification.py` and `tests/test_learning_maintenance_policy_gate.py` against the intended CI test environment, in addition to the continuous-learning tests. Before activation, configure the required env values and run `python scripts/preflight_learning_maintenance.py`; it is read-only and fails unless PostgreSQL is at the repository migration head, retention settings validate, attributable sign-off is present and maintenance is explicitly enabled. The worker and one-shot runner independently enforce the migration-head and sign-off gates, so bypassing the preflight script does not bypass runtime protection.
- A successful Git commit is not evidence of a successful PostgreSQL migration, passing CI, or production deployment.



## Improvement Decision Layer (implemented on main)

The decision layer is a separate product-quality prioritization system over the existing continuous-learning evidence. It does not infer clinical needs, change the Living Care Record, mutate prompts/models/policies, or deploy code.

### Data flow and authority

1. The existing consent-gated event and feedback APIs persist bounded product telemetry.
2. The existing aggregation service computes rolling 30-day patterns and writes only when at least five distinct care recipients contribute.
3. `app/services/learning_decision_engine.py` evaluates eligible aggregates against a versioned, deterministic event/feedback taxonomy.
4. `learning_decisions` persists the evidence snapshot, ordinal priority score, severity rubric, recurrence and breadth dimensions, evidence limitations, recommendation, reviewer disposition and linked proposal.
5. A reviewer accepts, defers or rejects a candidate. Only an accepted decision can be converted into a normal controlled improvement proposal.
6. The proposal then uses the existing independent approval, immutable baseline, controlled test window, guardrails, stop conditions and exact-commit GitHub Actions verification lifecycle.

### Decision score interpretation

The current `improvement-decision-v2` score is an ordinal review-priority aid:

- Severity rubric: event/category-specific value multiplied by 12.
- Recurrence: `min(20, log2(event_count + 1) × 4)`.
- Breadth: `min(20, log2(distinct_people + 1) × 4)`.
- Total is bounded to 0–100 and mapped to low, medium, high or critical review bands.
- Bands are conservative: low <45, medium 45–69, high 70–89, critical ≥90. A sparse high-severity signal is not automatically called critical.

This is not a statistical probability, calibrated risk score, estimate of caregiver harm or proof of product causation. The score remains count/severity/breadth based; matched task failure rates are evidence context only and do not change ranking. Matched task-level denominators are currently available for five explicit workflow task families: Daily Care natural-language updates (`record_daily_update`), document uploads (`document_upload`), appointment actions (`appointment_action`), handoff actions (`handoff_action`) and Companion actions (`companion_action`): a task is counted only when `workflow_started` and a terminal `workflow_completed` or `save_failed` event share the same person, caregiver and task-instance key. A rate is disclosed only when at least five distinct people contribute terminal task instances. It measures the share of terminal task instances with at least one failed save, not the number of individual save retries, caregiver harm or causality. Where at least five distinct people also have bounded task timing, the reviewer may see the median browser wall-clock elapsed time (capped at 30 minutes per task); this is not active caregiver effort, time-on-task or a measured benefit. The client excludes ambiguous network failures and pending offline writes from the failure numerator; only definitive API rejections count as `save_failed` in the new shared task helper. Open tasks, orphan failures and still-pending offline writes are excluded. Other event families and workflows continue to report missing denominators. Appointment, handoff and Companion action families deliberately combine their measured write actions under one workflow-scoped task key; their rates must not be interpreted as action-specific rates. Every assessment records `evidence_quality=limited`, unmeasured caregiver outcomes and unavailable causal attribution. Human corrections/rejections are explicitly flagged as potentially appropriate oversight rather than automatically treated as AI defects.

Only allowlisted weakness event types and structured feedback categories become candidates. Successful workflow/API events and unclassified event types are not scored as weaknesses. Cross-caregiver decisions use only qualifying k-anonymous aggregates; raw person/caregiver IDs and the HMAC population digest are not returned by the reviewer API.

### Decision lifecycle and API

- `POST /api/v1/learning/decisions/assess`: recompute candidates from current eligible aggregates.
- `GET /api/v1/learning/decisions`: list decisions, ordered by priority score.
- `PATCH /api/v1/learning/decisions/{id}`: accept, defer or reject a current candidate with a screened reviewer rationale.
- `POST /api/v1/learning/decisions/{id}/proposal`: convert an accepted decision into a governed proposal, only if its aggregate counts, population digest and 30-day freshness still match.

Decision states are `candidate`, `accepted`, `deferred`, `rejected`, `proposal_created` and `stale`. Reviewer dispositions are preserved when evidence is unchanged. Changed evidence resets an unconverted decision for reassessment; expired evidence becomes stale. The exact contributing population digest is stored internally and compared before reviewer disposition and proposal conversion. It is never exposed in API responses.

The reviewer console proxy explicitly allowlists these routes. The console supports decision assessment, reviewer disposition and proposal conversion; it remains subject to the existing production enablement gate and individual reviewer credentials.

### Remaining evidence limitations

- Matched terminal task denominators cover five instrumented task families (Daily Care updates, document uploads, appointment actions, handoff actions and Companion actions); uninstrumented workflows, background queue terminal failures and most event families remain denominator-incomplete.
- Caregiver effort, active time spent, continuity outcomes and downstream consequences are not yet measured in a matched, sufficiently powered cohort. Browser wall-clock task elapsed time is only a bounded workflow proxy.
- Priority scores are deterministic heuristics and have not been calibrated against caregiver research or observed outcomes.
- Automated code changes, commits, releases and rollback execution remain outside this decision layer; a proposal is not production authorization.
- No current source-level claim means the migration has been applied to Railway, the reviewer console is enabled in production, or CI has passed for every subsequent main commit.

### Verification

The decision engine has unit tests for deterministic scoring, severity/breadth ordering, success-event exclusion, k-anonymity and freshness, human-correction caution, workflow-scoped denominator registry, matched task-instance correlation, sub-k denominator suppression and explicit evidence gaps. PostgreSQL integration tests cover assessment, reviewer dispositions, proposal conversion, population-digest invalidation, the k-anonymous Daily Care denominator and all five instrumented workflow task families. Frontend static verification covers correlated Daily Care/document outcomes, appointment/handoff/Companion write actions, offline-pending and ambiguous-network exclusion, definitive rejection classification, bounded elapsed-time capture, best-effort telemetry and reviewer-console denominator disclosure. These tests are registered in `backend/quality/quality_contracts.json`; exact-commit CI evidence remains the authority for pass/fail status.


### Impact assessment and outcome memory

Each decision now stores a separate structured impact assessment from `app/services/learning_impact_assessment.py`. It distinguishes potential consequence class and severity from observed event reach. It separately labels caregiver-reported usability/burden categories, behavior proxies, and evidence that was not observed. It always records that caregiver impact and causal effect have not been established from telemetry alone, together with the missing measurements.

The reviewer endpoint `GET /api/v1/learning/decisions/memory` returns linked prior interventions, their original hypotheses, baselines, measured results, verification notes and outcome classifications. A verified outcome means the declared success criteria and exact-commit CI evidence passed; a rejected or stopped proposal is not automatically classified as a measured product failure. The frontend reviewer console displays this history. No care-recipient or caregiver identifiers are returned.

### Success-criteria enforcement

Before an improvement can become verified, the backend evaluates every declared success criterion against the immutable baseline and submitted result metrics. Supported criteria are relative reduction/improvement percentages and absolute `_at_most` / `_at_least` thresholds. Missing, unsupported, non-numeric, or zero-baseline relative metrics fail closed. Guardrails, stop conditions and exact-commit GitHub Actions verification are still independently required. A passing test run alone cannot satisfy an unmet product outcome.


### Strategy alternatives and scheduled decision refresh

The decision engine now attaches multiple deterministic strategy alternatives for recognised weakness classes. Each alternative contains a hypothesis, intervention, trade-offs and validation direction. Options are reversible, require human approval and explicitly carry `production_change_authorized=false`. They are not model-generated instructions and do not mutate the product.

When the opt-in maintenance worker successfully recomputes rolling aggregates, it now runs the decision assessment in the same PostgreSQL transaction. The candidate queue therefore refreshes with scheduled evidence collection; it does not wait for a reviewer to invoke the assessment endpoint. Reviewers still control acceptance, deferral, rejection and proposal creation.

In production, the legacy direct proposal endpoint is blocked. A new improvement proposal must originate from an accepted decision. The direct endpoint remains available only to isolated test-mode fixtures for legacy lifecycle regression tests.


Caregiver-scoped recurrence signals are aggregated only when at least five distinct care recipients contribute to the same workflow and signal type. When the matching raw usage-event aggregate exists, the decision engine deliberately does not create a second ranked decision from the recurrence aggregate: both are derived from the same events, and ranking both would double-count one weakness. The raw usage aggregate remains the canonical decision source. A recurrence aggregate can be assessed as a fallback only when its matching raw usage aggregate is absent. Individual signal IDs and event IDs are never exposed by the aggregate.
