# Caregiver Capacity Intelligence

## Purpose and boundary

Caregiver Capacity Intelligence (CCI) is a deterministic support signal built from the authenticated caregiver's voluntarily submitted reports. It is not a clinical assessment, burnout diagnosis, mental-health score, employee-performance signal, or surveillance system.

The capability is deliberately separate from care-recipient clinical facts. It does not create, modify, accept, or retract Living Care Record assertions. Product telemetry, message timing, missed tasks, navigation patterns, device activity, and inferred emotional states are not inputs.

## Current implementation

- Existing caregiver adaptation events remain the append-only evidence ledger.
- Reports are scoped by the authenticated `person_id` and `caregiver_id`; the API sets the transaction-local PostgreSQL RLS identity through the existing adaptation scope helper.
- `capacity_check_in` events accept a strict allowlist of caregiver-reported dimensions:
  - emotional exhaustion
  - stress and overwhelm
  - sleep
  - available caregiving time
  - confidence in care responsibilities
  - understanding of the care recipient's condition
  - difficulty managing responsibilities
  - need for respite or additional support
- Each event preserves event time and server-recorded time.
- The deterministic evaluator uses a bounded 45-day window and at most 250 events.
- Unknown and undisclosed answers are not converted into positive capacity or recovery.
- A report older than the lookback window is excluded from current assessment and counted as stale.
- The result includes dimension-level evidence, reason codes, sample truncation, limitations, and a non-diagnostic operational state.
- The endpoint adds only aggregate care-team responsibility/availability facts already available to the authenticated caregiver. The Companion context separately reconciles this caregiver's own explicit responsibilities and assigned open loops against their self-reported capacity.
- Companion reconciliation reads responsibility-transfer handoffs only, alongside person-level open/partially-covered responsibility gaps. It distinguishes incoming from outgoing handoffs, accepted/executed from unconfirmed and rejected/failed, and completed markers from acceptance. Respite requests are loaded separately: accepted incoming respite counts as additional demand; outgoing acceptance is planned support and does not automatically reduce workload; pending and expired-uncompleted requests remain unresolved. An unconfirmed responsibility handoff never counts as replacement care.
- The reconciliation exposes aggregate counts only. It does not send other caregivers' private wellbeing disclosures, handoff notes, or identity labels into this caregiver's capacity assessment.
- Incoming accepted handoffs count as additional recorded demand. Pending outgoing handoffs and open coverage gaps are unresolved-coverage signals when the caregiver reports pressure. Accepted outgoing handoffs are shown separately and do not prove the transferred care task was completed.
- The production Companion route now retrieves this caregiver's latest effective responsibility time estimates and appointment coverage states under the same PostgreSQL person/caregiver identity. The prompt receives aggregate task minutes, separate supervision hours, missing-estimate counts, and pending/accepted/declined/withdrawn/completed appointment-role counts. It does not receive another caregiver's private time estimates or wellbeing reports.
- Companion appointment coverage counts accepted roles as recorded demand and pending/declined/withdrawn roles as unresolved coverage. A completed role is explicitly caregiver-reported and not independently verified. These counts do not imply that all required appointment roles have been identified.
- Workflow duration baselines are bound to the caregiver adaptation version active when recorded. The server derives each task event's adaptation version from the caregiver's saved revision history at the event timestamp and rejects a conflicting client-supplied version. Outcome comparisons exclude task instances from the baseline version or earlier and require at least three matched start/completion pairs for the same caregiver, workflow and task. These are descriptive within-caregiver comparisons, not causal estimates of time saved or burden reduction.
- Responsibility time estimates are append-only, scoped to the authenticated caregiver, and retain effective time, recorded time, timezone and provenance. Task duration/frequency and supervision hours are separate because they may overlap; unknown values are not zero. Estimates older than 45 days remain visible as stale history but are excluded from current capacity totals and Companion context until refreshed.
- Companion receives only the authenticated caregiver's own aggregate task-time and supervision estimates. Shared responsibilities can be reported by either explicitly linked caregiver, and each caregiver's percentage is applied only to that caregiver's own estimate. The aggregate is not shared with other caregivers as a wellbeing disclosure.
- Joint responsibility task time is counted for an individual only when that caregiver explicitly reports their own allocation percentage. Gross joint task time is not silently attributed or divided. The PostgreSQL schema constrains allocation to 0–100%.
- The itemized responsibility endpoint returns the latest effective report per active responsibility, including not-reported and withdrawn states. A window-function query selects one latest row per responsibility so a high-volume history for one task cannot starve other responsibilities from the bounded result.
- Appointment coverage is an append-only proposal/response/completion ledger. A proposal is not accepted coverage; accepted coverage is not proof of attendance. A completion marker is the assigned caregiver's report and is not independently verified. The coordination endpoint exposes upcoming appointments, current explicit coverage records and only care-team members with active `view_lcr` permission. It distinguishes no recorded coverage, pending, accepted, declined and withdrawn states. Appointment creation never implies attendance ownership.
- Respite support uses a structured handoff type with an authorized recipient, controlled support scope, explicit start time and duration (1–168 hours). It remains unconfirmed until the recipient accepts. Requests past their planned time window cannot be accepted and are reported as expired/uncompleted rather than active support. A completion marker is caregiver-reported, not independently verified. Respite requests are kept separate from responsibility transfers. Accepted incoming respite requests count as additional demand for the assigned caregiver; accepted outgoing requests remain planned support and are not automatically subtracted from workload estimates. New requests now acquire a recipient-scoped PostgreSQL advisory lock and reject overlapping pending or accepted respite commitments. The check fails closed when the candidate history exceeds its bound or contains a timestamp without timezone information. This prevents known double-booking; it does not establish the caregiver's complete real-world availability or account for commitments outside SolenOS. The receiving caregiver can record an explicit non-delivery outcome after the planned start of an accepted request. The outcome is stored separately from completion, records the reporting caregiver, timestamp and reason, and transitions the handoff to `failed`; it is not treated as delivered care. Repeated identical submissions are idempotent, while conflicting repeat outcomes are rejected. This is a caregiver-reported outcome, not independent verification.
- The capacity endpoint now runs a separate caregiver-demand reconciliation against current accepted responsibilities, unconfirmed/inferred assignments, assigned open loops, recent handoffs and open/partially-covered responsibility gaps. It compares these operational records with the caregiver's own current report state; it does not change the report-derived state or create a composite wellbeing score.
- Demand reconciliation states distinguish reported pressure with unresolved coverage, reported pressure with recorded demand, pressure without confirmed demand rows, unresolved coverage without reported pressure, assigned demand without reported pressure, and no current assigned demand rows. A missing record is never interpreted as no caregiving work. The reconciliation is caregiver-scoped and marks bounded history as partial.
- In-app check-in dismissal is persisted as a caregiver-scoped event. The server applies a seven-day cooldown for the first two dismissals in a rolling 90-day period and a 30-day cooldown from the third; concurrent dismissals are serialized. This is not a notification or background monitoring system.

## Event lifecycle

Correction and withdrawal are append-only events. The original row is never updated or deleted.

A correction is another `capacity_check_in` event containing:
- `report_action: "correct"`
- `target_event_id` pointing to an earlier event in the same authenticated caregiver/person scope
- at least one replacement dimension

A withdrawal is another `capacity_check_in` event containing:
- `report_action: "withdraw"`
- `target_event_id` pointing to an earlier event in the same authenticated caregiver/person scope
- no replacement dimensions

The API rejects cross-caregiver targets, non-capacity targets, malformed IDs, and attempts to supersede the same report more than once. The evaluator resolves correction chains dimension by dimension. Only explicitly corrected dimensions are overlaid; unmentioned dimensions retain their original source and timestamps. An explicit `unknown` correction clears that dimension. Withdrawing a correction removes that layer and restores the preceding active evidence. A withdrawal marker is retained for audit/history but contributes no capacity assertion.

This is an application-level append-only lifecycle over the existing event table. Database immutability and RLS protections remain the underlying storage boundary.

## Operational states

- `insufficient_information`: no usable recent dimension reports.
- `no_current_pressure_reported`: recent reports exist but the latest values do not indicate pressure.
- `support_or_information_need_reported`: confidence or condition-understanding gaps are reported without a separate capacity-strain signal. These are reasons to offer explanation, not sustainability warnings.
- `emerging_pressure`: one current capacity-strain dimension is reported.
- `increasing_strain`: multiple current pressure dimensions or a persistent pressure report.
- `sustainability_concern`: multiple severe dimensions, or several dimensions with repeated pressure reports.

These are deterministic routing states, not validated clinical thresholds. The response explicitly sets `thresholds_validated: false`. They must never be presented as a probability, diagnosis, or objective statement about the caregiver. The threshold policy requires validation with caregivers and domain experts before any claim of predictive accuracy or clinical utility.

## API

- `GET /api/caregiver/adaptation/capacity-intelligence`: current caregiver-scoped assessment and aggregate coordination context.
- `POST /api/caregiver/adaptation/events`: append a caregiver capacity report, correction, withdrawal or dismissal event using the strict event contract.
- `GET /api/caregiver/adaptation/events`: review the authenticated caregiver's own event history. It supports bounded `event_type` filtering so capacity reports are not crowded out by unrelated adaptation events.
- `GET /api/caregiver/adaptation/responsibility-time-estimates`: itemized current reports for active responsibilities.
- `POST /api/caregiver/adaptation/responsibilities/{id}/time-estimates` and `/withdraw`: append a time estimate or withdrawal.
- `GET /api/caregiver/adaptation/appointment-coverage/coordination`: upcoming appointments, explicit team coverage, authorized caregiver choices and coverage gaps.
- `POST /api/caregiver/adaptation/appointments/{id}/coverage`, `/respond`, `/complete` and `/withdraw`: propose a role-specific coverage assignment, record the assigned caregiver's acceptance or decline, and retain explicit completion/withdrawal events. Completion is labelled caregiver-reported and not independently verified.
- `POST /api/caregiver/adaptation/respite-requests`: create a server-scoped, time-limited respite request for another currently authorized caregiver with handoff permissions. The generic `POST /api/caregiver-handoffs` route rejects respite requests so callers cannot bypass the scoped validation. Existing handoff accept/decline/complete actions preserve recipient confirmation and caregiver-reported completion.

The endpoint requires the existing `view_lcr` caregiver permission because it is mounted in the adaptation router. It does not grant access to another caregiver's private disclosures.

## Interaction policy

The frontend presents wellbeing questions collapsed and optional. It does not force a questionnaire, require disclosure, or change access when the caregiver skips the check-in. It provides correction and withdrawal actions for the latest active report. The caregiver can choose `never`, `weekly`, or `when_needed`. The frontend may show a quiet in-app offer only after seven days without an active report: weekly requires the explicit weekly preference; when-needed additionally requires a current reported pressure state. Dismissal is persisted with a server-owned cooldown: seven days for the first two dismissals in 90 days and 30 days from the third. The cooldown is caregiver-scoped and concurrent dismissal writes are serialized. No push notification, email, background monitoring, or out-of-app prompt is enabled.

## Companion boundary

The production `/conversation/message` route now queries the authenticated caregiver's adaptation events under the same person/caregiver PostgreSQL RLS identity, retrieves a bounded newest history window, records whether that window was truncated, and passes the history into the Companion context builder. The builder resolves the deterministic assessment and includes it in the care-question identity envelope. Greeting-only context deliberately omits caregiver wellbeing and care-recipient information. Focused tests cover the context contract and truncation signal; the full production route still requires PostgreSQL execution.

## Known remaining work

1. Run and inspect the Companion production-route PostgreSQL tests on the exact current main SHA, including the new route case with accepted incoming/outgoing handoffs, a pending outgoing handoff, and an open coverage gap; helper-level tests alone do not prove runtime database behavior.
2. Validate the new Companion time-estimate and appointment-coverage integration through the exact-commit PostgreSQL route tests. The context now receives aggregate task minutes, supervision hours, individual joint allocation and role-level appointment status counts. It still does not model task complexity, concurrent-task overlap, changing weekly schedules, actual task performance or all care-demand coverage.
3. Extend respite planning with an outgoing-request withdrawal path, explicit non-delivery reporting, and clearer completion evidence. Overlap checks now reject conflicting pending/accepted SolenOS respite commitments for the selected recipient under a recipient-scoped lock; they cannot verify commitments outside SolenOS or prove actual availability or care delivery.
4. Add report-history UI beyond the latest active report, including correction-chain review and export/delete request integration.
5. Verify deletion/export and retention semantics with the existing privacy-request subsystem; no new retention policy is inferred here.
6. Add PostgreSQL integration tests for same-person caregiver isolation, cross-person target rejection, duplicate supersession rejection, RLS under the runtime role, migration/schema compatibility, and transactional failure behavior.
7. Validate thresholds and caregiver-facing wording with real caregiver research. Do not use these states for clinical decisions or automated escalation.
8. Extend intervention coordination to support family discussion, respite planning, replacement-care handoffs, and unresolved knowledge questions while preserving caregiver privacy.
9. Verify all dependent consumers after corrections and withdrawals. The evaluator excludes superseded events, but downstream caches and previously generated summaries need explicit invalidation/refresh coverage.

## Verification status

The repository contains focused unit tests and static frontend assertions for the new behavior. Those tests have not been executed in this implementation session. No PostgreSQL test result, migration result, deployment result, or real-model validation is claimed.


### Workload intensity extension

Responsibility time reports now accept an optional caregiver-selected intensity level (low, moderate, high, or very_high). The value is stored with the immutable report history, constrained in PostgreSQL, returned by the responsibility estimate endpoint, and aggregated in capacity intelligence. Weekly task minutes are grouped by reported level only when the joint allocation is explicit. The system does not convert intensity into a clinical severity rating, multiply minutes by arbitrary weights, or infer intensity from activity. A missing intensity remains unknown.
