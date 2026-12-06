# Medication and Treatment Continuity Intelligence

## Existing architecture retained

Medication current-state information remains represented by append-only `care_assertions` rows with `subject_type = medication`. Daily Care administration reports remain `care_events`; they are not medication prescriptions. This capability creates no competing medication table and does not promote historical events into current medication assertions.

## Read-only intelligence projection

`GET /api/v1/care-continuity/medications/intelligence` returns:
- medication assertions grouped by stable medication subject ID, including caregiver-reported strength, formulation, route, frequency, schedule, prescriber, effective dates and pharmacy when supplied at initial capture;
- caregiver-entered instruction details remain reported assertions until explicitly reviewed;
- unresolved same-field conflicts without choosing a winner by recency;
- absent instruction fields as information gaps, not clinical deficiencies;
- medication-related events separated from actual administration-status reports, missed/not-taken reports, withheld doses, reported treatment changes, possible side effects, and supply concerns;
- medication review freshness, including expired caregiver review windows that require confirmation, with explicit review timestamps distinguished from observed/recorded-time fallbacks;
- structured Daily Care reports for given, missed, refused, withheld, uncertain, scheduled, running-low, out-of-stock, refill-requested, pharmacy-unavailable, possible-side-effect, and treatment-changed states;
- medication-event linkage only to an exact same-person medication assertion ID or a unique same-person medication-name match;
- caregiver entry-author attribution and separate event-time versus record-time provenance for medication reports;
- source event/assertion identifiers, event time and recorded time;
- explicit safety boundaries and interpretation limitations.

The projection is person-scoped from the authenticated session and requires `view_lcr`. It does not write or mutate the LCR. The existing `POST /api/v1/care-continuity/medications` endpoint accepts an optional `attributes` object containing `strength`, `formulation`, `route`, `frequency`, `schedule`, `prescriber`, `effective_from`, `effective_to`, and `pharmacy`; each value is persisted as its own reported assertion in the same transaction as the medication identity, status and optional dose.

## Interpretation rules

- `accepted` means caregiver-reviewed, not clinician-verified.
- A report of a missed dose is different from no administration record.
- A report of a possible side effect is not evidence of causation.
- A treatment instruction conflict remains unresolved until a qualified human confirms it.
- The newest report never wins automatically.
- Current medication assertions and administration events remain distinct.
- Product strength and prescribed dose remain separate fields; a tablet's strength is not assumed to be the amount prescribed per administration.
- A medication-start, stop, discontinuation, or change event is displayed as a reported treatment change, never silently promoted to a current instruction.
- A scheduled dose is never counted as administered. Refused, missed, withheld, and uncertain administration reports remain distinct.
- Structured supply concerns remain separate from dose administration and do not change the medication's active status.
- An explicitly captured treatment change creates an evidence-linked, idempotent open question for the prescribing professional or pharmacist. The question does not alter medication assertions; its answer must be reviewed and recorded through the governed clarification workflow.
- Conflicting live values for any medication field block the caregiver review endpoint; the conflict must be resolved before the report can be accepted as current.

## Appointment and discharge context

The medication intelligence response now includes a separate, bounded projection of
explicitly labelled medication notes from the latest 100 person-scoped appointment
workspaces. These notes retain the workspace and appointment identifiers, author,
status, revision number, and update time. They remain caregiver-authored context;
they are not promoted into current medication instructions and do not overwrite
medication assertions.

Medication assertions also expose field-level source lineage: source label,
evidence IDs, epistemic state, assertion status, observed time, recorded time, and
caregiver author. This allows a discharge-document-derived assertion to remain
traceable to its source evidence rather than being flattened into an unattributed
current value. The endpoint marks the assessment partial when the appointment
workspace cap is reached.

Explicit Daily Care statuses for a medicine being stopped/discontinued, newly
started, or having its dose/instructions changed create a source-linked question
for the prescribing professional or pharmacist. A stop/discontinuation report
uses a distinct question from a generic instruction change. These reports remain
reported assertions; they do not change the medication's current status. A caregiver
must not treat a report of discontinuation as permission to change administration.

## Scope boundaries

This implementation does not calculate drug interactions, recommend doses, prescribe, discontinue, pause, substitute, or schedule medication. It does not claim a prescription is current based only on caregiver review. Medication availability and administration status are reported only when recorded in source events.

## Validation

The pure assessment suite covers conflicting doses, incomplete instructions, explicit missed-dose reports, side-effect causality boundaries, terminal assertion exclusion, and the prohibition on promoting historical events.
