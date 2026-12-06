# Caregiver Adaptation Engine

## Purpose

The Adaptation Engine changes how SolenOS supports an authenticated caregiver. It does not change the Living Care Record, clinical facts, evidence status, care urgency, or another caregiver's private preferences.

## Data ownership

All adaptation state is scoped by both `person_id` and `caregiver_id`. Preference writes, Care Profile inference writes and the append-only revision stream use separate concurrency counters, so ordinary inference updates do not invalidate a caregiver editing presentation preferences.

- `caregiver_adaptation_profiles`: current caregiver-selected presentation preferences, current self-reported capacity selection, and the existing Care Profile Layer state (validated JSON, versioned with the adaptation profile).
- `caregiver_adaptation_events`: append-only, structured reports with separate event and recorded timestamps.
- `caregiver_adaptation_revisions`: append-only snapshots of preference changes and restores.

The three tables use PostgreSQL row-level security with both `app.current_person_id` and `app.current_caregiver_id`. Migration `20261206_09_caregiver_adaptation_profile_state` adds the durable Care Profile state and independent concurrency counters as a forward-only extension, including backfill of the global revision counter. API routes also resolve the authenticated grant and require `view_lcr`. RLS is defense in depth, not a replacement for authorization. Runtime-role bypass/RLS posture still requires the separate database-role verification.

## API

- `GET /api/v1/caregiver/adaptation`: current private profile.
- `GET /api/v1/caregiver/adaptation/care-profile` and `PUT /api/v1/caregiver/adaptation/care-profile`: restore/save the existing inference-based Care Profile Layer state under the authenticated caregiver scope. Client-supplied user IDs are discarded and replaced with a server-owned scoped marker.
- `PUT /api/v1/caregiver/adaptation`: optimistic-version update; validates every preference and capacity value; writes a new immutable revision in the same transaction.
- `POST /api/v1/caregiver/adaptation/events`: append a bounded, allow-listed caregiver report. Raw conversation text is not accepted.
- `GET /api/v1/caregiver/adaptation/events`: bounded event history for the authenticated caregiver.
- `GET /api/v1/caregiver/adaptation/revisions`: bounded preference revision history.
- `POST /api/v1/caregiver/adaptation/revisions/{version}/restore`: restore an earlier presentation preference snapshot as a new version. It deliberately preserves the current capacity report so an old snapshot cannot resurrect stale burden.
- `POST /api/v1/caregiver/adaptation/family-availability`: the authenticated caregiver records their own availability, willingness and support scope with an expiry no more than 90 days away. The report is visible to authorized members of the same care record; it is not a responsibility acceptance.
- `POST /api/v1/caregiver/adaptation/family-availability/withdraw`: appends a withdrawal event; it never rewrites the earlier confirmation.
- `GET /api/v1/caregiver/adaptation/family-availability`: returns the latest report per caregiver and support scope, marking expired or withdrawn reports as not current.
- `GET /api/v1/caregiver/adaptation/family-capacity`: aggregates explicit general-scope availability separately from accepted responsibilities. Missing, expired or withdrawn reports remain unknown; membership does not imply availability.
- `POST /api/v1/caregiver/adaptation/duration-baselines` and `GET /api/v1/caregiver/adaptation/duration-baselines`: consent-gated, append-only, caregiver-scoped task-duration baselines, with an explicit distinction between a caregiver estimate and timed observation.
- `GET /api/v1/caregiver/adaptation/outcomes`: consent-gated interaction-friction counts, matched task start/completion duration comparisons where a baseline and at least three completed observations exist, and 90-day repeated caregiver effort-change reports. Differences are descriptive, not causal estimates of time saved or work avoided.

All writes use caregiver/person scope from the authenticated request. The client cannot supply a target caregiver or person ID.

## Event contract

Supported event types are capacity check-in, burden source reported, support changed, responsibility changed, adaptation feedback, recovery reported, and profile corrected. Event payload keys and values are allow-listed. Future-dated reports are rejected. Database constraints restrict event type/source. PostgreSQL triggers prevent mutation of event and revision rows; privacy deletion remains possible through parent-record cascade.

## Adaptation policy

The frontend policy uses:
- Explicit preference values.
- Recent caregiver-reported capacity and burden events.
- A 21-day freshness window.
- A later explicit capacity/recovery report to supersede an earlier burden report.

The policy has standard, simplified, and minimal levels. It limits optional choices and can request shorter Companion responses. It never suppresses urgent or safety-critical information. Missing profile/history or a failed fetch fails open to the standard experience; it does not invent a high-burden state.

## Current integrations

- The existing Care Profile Layer now bootstraps from and persists to the caregiver-scoped PostgreSQL record; the analysis pipeline bypasses the process-global Map and uses the authenticated PostgreSQL scope. The legacy Map remains available only to explicit non-pipeline callers; anonymous pipeline requests do not use a shared process-global profile key.
- Workspace Settings: optional support preferences, caregiver capacity check-in, burden source report, family capacity summary, usefulness feedback, and revision restore.
- Daily Care: reduces optional capture choices and hides optional structured-entry prompts when the caregiver has reported limited capacity.
- Needs attention: when capacity is limited, the first one or two non-urgent important matters are shown first; all additional important matters remain expandable. Every item marked for attention now and every unclear/conflicting matter remains visible. Monitored items can be expanded rather than discarded.
- Companion: the production request loads a bounded, person- and caregiver-scoped history of capacity, recovery and burden events, then reconciles it through the same backend context builder used by the regression tests. Prompt constraints receive current capacity separately from whether an earlier burden signal remains active, and request shorter, lower-demand responses while preserving safety, uncertainty, and source attribution.

## Evidence and limitations

- Capacity and burden inputs are caregiver reports, not clinical measurements or burnout diagnoses.
- Product usage or silence is not treated as evidence of caregiver capacity.
- Family membership and unproven profile availability fields are not treated as availability or willingness. Explicit reports are time-bounded and append-only; willingness is not acceptance of a specific task.
- Usefulness and repeated effort-change feedback are subjective self-reports. They can show a reported direction over time, but cannot establish causal burden reduction without stronger longitudinal study design and real caregiver evidence.
- The frontend policy currently has its own 21-day expiry rule; the backend Companion context applies the same 21-day lookback to explicit capacity reports.
- Legacy heuristic load scores remain descriptive only for adaptation decisions. Action reduction, education suppression, interaction-survivability shaping, acute burnout classification, and containment require an explicit first-person caregiver impact report or an explicit protection request. Recipient complexity, repeated symptoms, missing information, or family membership alone do not establish caregiver overload.
- Workflow friction counts (starts, completions, abandonment, repeated navigation, save/validation failures, empty retrievals and write failures) are exposed only while the caregiver's improvement-consent record remains active. They are scoped to the authenticated caregiver. They are indicators, not proof of intent or causal burden reduction. Reliable task-duration baselines are not yet recorded, so time saved and work avoided are explicitly unavailable.
- Broader adaptation across Documents, Appointments, Handoffs, and notification dispatch remains incomplete. Their current workflows must not be described as fully adaptive.
- No explicit deployment action was invoked. Because these changes were committed directly to `main`, repository-configured automatic deployment may still run; verify Railway's deployment state before assuming the runtime is unchanged. No production migration should be intentionally applied until PostgreSQL migration and test workflows pass and deployment is explicitly approved.

## Verification added

- PostgreSQL integration coverage for persistence across sessions, same-person caregiver isolation, cross-person isolation, optimistic concurrency, event and revision immutability, revision restoration, future timestamp rejection, family capacity semantics, and feedback aggregation.
- Companion context unit coverage for allow-listed preference/capacity propagation and omission from greeting-only identity context.
- Frontend deterministic policy verification via `npm run verify:adaptation-engine`.
