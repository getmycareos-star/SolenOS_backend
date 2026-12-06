# Healthcare interaction continuity contract

## Scope

This is an MVP caregiver-recording workflow, not a clinical record system or provider integration. The caregiver records what happened and what they were told. SolenOS preserves the report, source, timing, uncertainty and next-step state. It does not diagnose, interpret test results, recommend treatment, or claim that a provider verified a report.

The existing appointment workspace, LCR retrieval and Open Loop lifecycle remain the only persistence and coordination paths. This contract does not introduce a second encounter database or task store.

## Recorded interaction

A healthcare interaction may describe a consultation, specialist visit, emergency visit, hospital admission, hospital discharge, referral or other visit. Its optional context includes provider, facility, event time, admission reason, admission/discharge times and discharge destination.

Structured child records may include:

- Investigations: recommended, ordered, scheduled, collected, pending, result available, reported reviewed, next action documented, cancelled or unknown.
- Referrals: recommended, issued, sent, receipt confirmed, scheduled, reported completed, declined, cancelled or unknown.
- Recommendations: the reported recommendation, caregiver response (reported, accepted, declined, unclear or unknown), explicit follow-up requirement, next action, owner and target date.
- Discharge instructions: the recorded instruction, explicit follow-up requirement, next action, owner and target date.
- Consultation questions: question, open/waiting/answered/unable-to-confirm/withdrawn/unknown state, follow-up owner, intended answerer, next action and target date.

All fields are optional unless a child record is created; each child record requires its identifying text. The interaction remains caregiver-reported unless separately supported and reviewed through the existing evidence governance workflow.

## Time and chronology

All event timestamps must be ISO-8601 with an explicit timezone. Investigation event times must be chronologically ordered when present: ordered, collected, result received, reviewed. Referral event times must be ordered: issued, sent, completed. Hospital discharge cannot precede admission. A due date is a target, not proof that an event occurred.

## Follow-through semantics

The existing Open Loop synchronizer creates source-linked follow-ups from investigations, referrals, explicitly required recommendation/instruction follow-through and unresolved questions. It does not assign an owner by default. The next-step owner is distinct from the professional expected to answer a question.

A reported result, review, referral completion or answer is not independently verified completion. Where a follow-through action remains, the Open Loop stays open and records the reported outcome. A recommendation or discharge instruction marked as requiring follow-up but missing a concrete action produces a clarification follow-up instead of being silently discarded. A withdrawn question cancels its follow-up as not resolved; it does not become a completed action.

Each derived follow-up retains the appointment workspace ID, exact immutable workspace revision ID and number, interaction context, source category/status, ownership, target date and person-scoped evidence references. Changes to those fields change the source fingerprint and produce an auditable reconciliation event. Removing a source cancels the follow-up as not resolved.

## Retrieval and safety

Companion retrieval can find investigations, referrals, instructions, hospital transitions and unresolved consultation questions from person-scoped appointment workspace records. Unresolved-question retrieval excludes questions marked answered or withdrawn. Retrieved content retains caregiver-reported status, provider/facility context, owner, intended answerer, target date, workspace version and freshness state.

Nested evidence references and source-document references must belong to the same care recipient. A source document being linked does not itself make the caregiver's summary clinically verified. Historical or stale workspaces remain historical context and must not be represented as current without qualification.

## Explicit non-goals for this MVP

- EHR, laboratory, pharmacy, hospital or insurer integrations.
- Automated clinical interpretation of test results or recommendations.
- Autonomous assignment of clinical responsibility.
- Predictive diagnosis, risk scoring or treatment advice.
- Treating an appointment date as proof that a visit occurred.
