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

## Governed medication change review

Appointment outcome proposals and hospital-discharge document candidates are compared
with the person's currently caregiver-reviewed medication records. A match is exact
on the medication name after conservative normalization; name similarity is not
used to choose between multiple prescriptions. Document candidates retain their
page, verbatim quote, extraction warnings, and source evidence ID.

When a source reports a medication stop, discontinuation, or changed instruction,
SolenOS creates a person-scoped professional confirmation question. The source
report does not change the current medication assertion or authorize administration.
The caregiver review form shows the reported change and requires explicit
confirmation details from the prescriber or pharmacist.

The governed endpoint is
`POST /api/v1/care-continuity/medications/{medication_id}/change-questions/{question_id}/review`.
It accepts the explicitly confirmed status, who confirmed it, the caregiver's
account of that conversation, and any required instruction values (dose, strength,
formulation, route, frequency, schedule, prescriber, effective dates, or pharmacy).
A source-reported field conflict cannot be closed until its required value is
provided. The operation appends an audit event, answer event, review event, and new
reported assertions in one transaction. Previously caregiver-reviewed assertions
for the fields being replaced are marked superseded; their history and source
lineage remain available. Unreviewed reports are not silently erased.

The result is always labelled as a caregiver-reported account of professional
confirmation. The API does not independently verify the professional, the
conversation, the prescription, or the instruction. It does not recommend,
prescribe, discontinue, restart, or authorize a medication. An absent or failed
review leaves the previous accepted care record unchanged.

Appointment changes and hospital-discharge document changes use the same
clarification lifecycle. Appointment notes are immutable revision-linked
caregiver reports. Discharge candidates remain review-only and must be quoted
from the persisted document; incomplete page extraction blocks interpretation.
A source conflict may open a question before the caregiver accepts the document
candidate, but it does not write a new medication instruction into the LCR.

## Discharge-document reconciliation when a medication cannot be matched

A discharge-document medication candidate is compared with person-scoped medication
records using a strict normalized-name match. The comparison includes caregiver-reviewed
active and historical medication statuses. A candidate is not attached to a record when
there is no exact match or more than one exact match.

When the document explicitly reports a medication change but no unique record can be
matched, SolenOS creates a source-linked professional clarification question rather than
dropping the report or creating a medication assertion. The caregiver can later choose a
same-name medication record explicitly. The backend verifies the person scope, exact
normalized name, and continued availability of every linked source-evidence record before
linking the question. The question remains open until the caregiver records what the
prescriber or pharmacist confirmed.

Document comparison checks only explicit single-quantity strength/dose mismatches and
explicitly stated frequency or route differences. It does not convert units, infer a
missing schedule or route, or choose between duplicate medication records. Distinct
passages for the same medicine remain distinct questions; duplicate uploads of the same
passage retain their additional evidence lineage.

When multiple open medication questions share a status assertion, answering one
question does not strand the others. The backend preserves each question and its own
source evidence, then rebases the remaining open questions to the newly accepted
caregiver-reported assertion when their shared source assertion is superseded. Each
question still requires its own confirmation and answer event.

## Scope boundaries

This implementation does not calculate drug interactions, recommend doses, prescribe, discontinue, pause, substitute, or schedule medication. It does not claim a prescription is current based only on caregiver review. Medication availability and administration status are reported only when recorded in source events.

## Validation

The pure assessment suite covers conflicting doses, incomplete instructions, explicit missed-dose reports, side-effect causality boundaries, terminal assertion exclusion, and the prohibition on promoting historical events.
