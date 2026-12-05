# SolenOS Continuous Product Learning

## Purpose

This subsystem learns where the product is failing caregivers and which product changes measurably improve those workflows. It is product-quality telemetry, not a clinical monitoring system.

It must never convert interaction telemetry or feedback into a fact about the person receiving care. It must never write to the Living Care Record (LCR), change a care baseline, or autonomously alter Companion, CIDE, prompts, policies, or model weights.

## Data flow

1. The workspace records coarse workflow-entry events for Daily Care, Documents, Companion, Appointments, and Handoffs.
2. The API client records coarse success/failure outcomes for write requests. It does not send request bodies, care text, record IDs, or URL query strings.
3. The backend checks the current caregiver's improvement-consent record before persisting usage events.
4. A caregiver can submit explicit feedback. The backend checks both the improvement opt-in and the required privacy/safety acknowledgements.
5. Repeated failures can produce a caregiver-scoped recurrence signal. These signals are descriptive counts, not calibrated probabilities.
6. A reviewer can triage feedback and recurrence signals. Cross-caregiver aggregates are only created when at least five distinct people contribute.
7. A product improvement must have a baseline, measurable success criteria, a controlled test, measured results, a verification note, and a durable test/CI artifact reference before it can be marked verified.

## Event contract

Allowed workflows are: `daily_care`, `documents`, `companion`, `lcr`, `appointments`, `handoffs`, `onboarding`, and `settings`.

Events are allowlisted. The current browser capture emits:

- `workflow_started` when a core workspace route is entered.
- `api_write_succeeded` or `api_write_failed` after a write request returns.

The API also accepts more specific events such as validation failures, AI suggestion corrections/rejections, document extraction failures, and workflow completion/abandonment. Those event types must only be wired where the UI can establish the outcome accurately; do not infer completion from a generic successful API write.

Event properties are a strict allowlist of short, bounded metadata such as workflow stage, failure code, surface, and latency bucket. Free text, names, emails, URLs, care-record IDs, and arbitrary property keys are rejected. Each event has an idempotency key. The backend enforces a 30-day accepted event-time window and a per-person daily ingestion cap.

## Consent and privacy

- Usage events are not persisted without explicit improvement consent.
- Feedback additionally requires the required privacy/safety acknowledgements.
- Feedback text passes through basic direct-identifier redaction. This is not guaranteed anonymisation; the UI asks caregivers not to submit names, contact details, or detailed medical information.
- Caregiver feedback retrieval and withdrawal are scoped to the authenticated person/caregiver pair.
- Reviewer access requires a separately configured `SOLENOS_LEARNING_REVIEWER_TOKEN` of at least 32 characters and a `SOLENOS_LEARNING_REVIEWER_ID`.
- Reviewer list responses omit person IDs, caregiver IDs, and raw event IDs for recurrence signals. Reviewer reads and decisions are audited.
- Revoking improvement consent or switching it off deletes that caregiver's product feedback, usage events, staged improvement examples, legacy product-usage learning events, and derived recurrence signals. It then recomputes aggregates and removes any aggregate/proposal that falls below the five-person threshold.
- Care-record content is not deleted by improvement-consent withdrawal.

Raw product events currently have no independent time-based purge job. They remain until consent withdrawal or the associated record/caregiver is deleted. The 30-day aggregation window is not a raw-event retention policy. Define and implement a retention schedule before broad production rollout.

## Learning layers

### Caregiver-scoped recurrence

A repeated failure pattern is created after at least three matching events in the previous 30 days for the same person, caregiver, workflow, and event type. The signal stores event IDs and counts, not event text. Confidence remains zero because no calibrated probability model exists. New evidence reopens a previously reviewed signal so it can be reassessed.

### Cross-caregiver product patterns

A reviewer-triggered aggregation groups by workflow and event type over the previous 30 days. It requires at least five distinct people. Aggregate rows contain counts and time windows, not person or caregiver identifiers. Consent withdrawal recomputes these snapshots and deletes aggregates and proposals that no longer meet the threshold.

### Feedback review

Feedback progresses from `received` to `triaged`, then to `resolved` or `rejected`. Closing a feedback item requires a resolution note. Feedback is not automatically used as model-training data.

### Improvement verification

Improvement proposals progress from `proposed` to `approved`, then `testing`, and finally `verified` or `rejected`. Verification requires measured result metrics, a written evidence note, and a durable test/CI artifact reference. A proposal is not evidence that the product improved; the before/after result is.

## Operational limits still to close

1. Aggregate computation and reviewer triage are currently explicit reviewer operations; no scheduled aggregation job or reviewer console is included here.
2. Raw-event retention needs a documented time limit and a purge process.
3. Workflow-start capture is implemented on the five core workspace routes. Explicit task-completion and abandonment capture should only be added at verified UI success/failure boundaries.
4. Basic PII redaction does not identify every name, address, or medical detail. Do not treat it as anonymisation.
5. Product-wide aggregate patterns require five distinct people. A small pilot may not meet this threshold for many workflows; individual feedback remains available for consented human review.
6. No automatic model fine-tuning, prompt mutation, CIDE policy mutation, or LCR mutation is permitted.

## Verification

The PostgreSQL integration suite covers event idempotency, consent gating, caregiver isolation, feedback redaction and withdrawal, consent-withdrawal erasure, k-anonymous aggregation, reviewer lifecycle, and evidence-backed improvement verification.

The frontend regression script `verify:product-learning-capture` checks workflow-entry capture, consent checks, feedback routing, and exclusion of care-record identifiers/raw input from Companion feedback.
