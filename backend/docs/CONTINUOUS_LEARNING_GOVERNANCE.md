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

The backend is authoritative. Client-side consent checks improve user experience but never replace backend enforcement.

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
5. A proposal can move through proposed, approved, testing and verified, or rejected.
6. Verification requires measured result metrics, a reviewer note and a durable test/CI artifact reference.

No endpoint in this subsystem automatically trains, fine-tunes, deploys or changes a model. A verified product improvement is not permission to change clinical logic. Any model change needs its own evaluation, safety review, release approval and rollback plan.

When consent is withdrawn, delete that caregiver's usage events, feedback, recurrence signals and queued training examples; recompute affected aggregates; remove proposals whose underlying aggregate no longer qualifies or whose evidence metrics changed. Never delete or modify the caregiver's LCR as part of product-learning withdrawal.

## Operational requirements and known limits

- Run the PostgreSQL migration chain before enabling the subsystem.
- Run `tests/test_continuous_learning_postgres.py` against migrated PostgreSQL.
- Keep `SOLENOS_LEARNING_REVIEWER_TOKEN` at least 32 characters and configure a non-empty `SOLENOS_LEARNING_REVIEWER_ID`. Do not put either value in source control.
- Reviewer operations are audit logged.
- Aggregation is currently an explicit reviewer operation; no unattended schedule or production model-training job is implemented.
- The current feedback redactor removes common direct identifiers but does not guarantee de-identification of medical narratives. Caregiver UI therefore asks users not to submit detailed medical information. Do not describe redaction as anonymization.
- A formal time-based retention/expiry worker is not yet implemented. Define and test retention periods before expanding telemetry collection or pilot scale.
- A successful Git commit is not evidence of a successful PostgreSQL migration, passing CI, or production deployment.

