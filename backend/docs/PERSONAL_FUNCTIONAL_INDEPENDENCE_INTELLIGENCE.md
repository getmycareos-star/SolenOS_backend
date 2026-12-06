# Personal Functional Independence Intelligence

## Purpose

The functional-independence projection describes what the person has been reported or recorded as able to do, what assistance was recorded as needed, and what assistance was actually provided. It is a longitudinal, source-linked view of everyday functioning. It is not a clinical assessment, a diagnosis, or proof of what happens when nobody reports an activity.

The projection is read-only. The Living Care Record remains the source of truth.

## Evidence admission rules

The projection admits only evidence with a valid person, source evidence, and event-time provenance.

### Daily Care

- Deterministic fields entered directly by a caregiver in Structured Daily Care are eligible from `EvidenceObservation` when the extraction method is `structured_daily_capture`.
- Qwen source-grounded extraction is a suggestion, not an accepted care fact. Its provisional `EvidenceObservation` rows are excluded from this projection.
- A Qwen-derived Daily Care statement becomes eligible only after the caregiver accepts it through the capture-review workflow and it is promoted to a `CareAssertion` with the explicit review label, source event, and source evidence links.
- Corrected wording is retained as a caregiver-reviewed statement. The projection records whether that accepted wording appears verbatim in the original source. A correction is not represented as an original quotation.

### Documents

- Document assertions must be accepted by the caregiver.
- Only observation candidates are eligible; medication, diagnosis, recommendations, pending candidates, and rejected candidates are not functional observations.
- The source quotation must explicitly describe an activity and ability or assistance.
- Negated, tentative, conditional, and recommendation statements are excluded.
- A source-quoted event date is required for longitudinal comparison. Document upload time and assertion recording time are never substituted for the event time.

### Shared safeguards

- Evidence must belong to the requested person and be linked to active evidence for that same person.
- Withdrawn, deleted, superseded, rejected, uncertain, inferred, and ambiguous observations do not establish a functional trajectory.
- Future-dated observations are excluded from the current projection.
- The retrieval cap preserves both ends of the timeline and marks the result as truncated. A truncated scan cannot be used to conclude that an older functional decision has lost its supporting evidence.

## Separate measures

Three measures must remain distinct:

1. **Demonstrated ability** — what the source explicitly says the person completed independently or independently with difficulty.
2. **Assistance required** — what the source explicitly says the person needed to complete the activity.
3. **Assistance received** — what the source says another person actually did.

The fact that a caregiver helped does not prove that the person required that level of help. A safety-conscious caregiver may help even when the person can still perform the activity. Assistance received is retained for context, but it is never used as a substitute for demonstrated ability or assistance required.

A potential support gap is only calculated when the same source observation explicitly records both assistance required and assistance received using comparable levels. Otherwise, the gap is unknown.

## Activity model

The current deterministic activity dimensions are:

- Personal hygiene and bathing
- Dressing
- Eating
- Mobility and transfers
- Communication
- Toileting
- Familiar activities
- Daily routines
- Medication management
- Safety awareness

Clinical ADL language such as minimal assistance, contact-guard assistance, standby assistance, verbal cueing, maximum assistance, and total assistance is mapped conservatively into the operational assistance scale. Unspecified help remains unspecified; it is not assigned a fabricated severity.

## Longitudinal comparison

- A personal reference is the earliest eligible, explicit observation for that activity and measure.
- This reference is provisional. It is not assumed to represent premorbid ability, usual ability, or a clinically assessed baseline.
- Comparisons are made only between the same measure and activity.
- Assistance-required observations are not compared with assistance-received observations or demonstrated-ability observations.
- Different source spans on the same date are retained as separate occasions.
- Missing observations never imply lost independence, stability, or recovery.
- A single observation can describe what happened, but cannot establish a trajectory.
- Fluctuating assistance is reported as variation, not forced into a decline/improvement label.

## CIDE integration

CIDE receives source-linked functional profiles and may create an auditable advisory decision when the evidence supports:

- Increased assistance
- Reduced assistance
- Variable assistance
- Repeated no-change observations
- A potential support gap

The decision includes the activity, provisional comparison, supporting evidence IDs, observation span, known information, missing information, limitations, and a bounded next step.

A substantial recorded increase can prompt human review. It is not a diagnosis and does not establish clinical urgency. Sudden or severe changes require appropriate medical assessment; emergency warning signs are handled by the separate emergency-safety pathway.

If a complete evidence scan shows that a previously used functional source is no longer eligible, CIDE supersedes the old decision with an explicit unknown-state review decision. It does not relabel missing evidence as improvement or decline. If the scan is truncated, stale-decision retirement is skipped.

No CIDE candidate changes an accepted care record, changes medication instructions, or performs a care action.

## Caregiver presentation

The caregiver view uses plain language and shows:

- The earlier and latest recorded measure
- Whether the measures are comparable
- The latest help recorded as received, separately from help needed
- The source reporters and related evidence count
- Whether the baseline is provisional
- Whether the record suggests a possible support gap

The UI must not imply that help received equals help required, or that a non-comparable pair establishes a change.

## Verification contract

The test suite covers:

- Person and evidence isolation
- Retired and superseded evidence exclusion
- Full-history retrieval independent of the ordinary LCR recent slice
- Source-span distinction for separate same-day observations
- ADL terminology normalization
- Negated independence and non-performance safeguards
- Caregiver review gating for Qwen-derived Daily Care observations
- Accepted document observations with explicit event dates
- Exclusion of undated document assertions from longitudinal comparison
- Separate assistance-required and assistance-received measures
- CIDE advisory decisions, stale-decision lineage, and truncation safeguards

PostgreSQL integration and frontend validation must pass on the exact main-branch commit before this capability is considered launch-verified.
