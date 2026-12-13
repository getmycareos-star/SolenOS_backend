# Coordination Engine Implementation Contract

## Purpose

The Coordination Engine keeps care responsibilities, unresolved matters, handoffs, dependencies, and completion claims coherent across caregiver changes and source-record changes.

It is an orchestration layer over existing domain records. It does not create a second care record and does not replace the Living Care Record (LCR).

## Authoritative owners

| Domain | Authoritative record |
|---|---|
| Care facts, observations, decisions and evidence | LCR domain records |
| Unresolved matters and outcomes | OpenLoopRecord and OpenLoopEvent |
| Prerequisite relationships | OpenLoopDependency |
| Individual responsibility | CaregiverResponsibility |
| Responsibility transfer | CaregiverResponsibilityTransfer |
| Shared handoff snapshot and recipient state | HandoffRecord and HandoffRecipient |
| Appointment follow-ups | Appointment workspace plus its linked OpenLoopRecord |

A derived handoff is a historical snapshot, not a new source of truth. A notification, read receipt, or acknowledgement never resolves the underlying care matter.

## Open Loop dependency invariants

1. A mandatory prerequisite is satisfied only when its status is `closed` and it does not have `dependency_review_required=true`.
2. Cancellation, deferral, reported completion, and missing records do not satisfy a mandatory prerequisite.
3. Dependency graph mutations and relevant lifecycle transitions serialize on a person-scoped PostgreSQL transaction advisory lock. The lock is acquired before locking individual loop rows.
4. A dependency cycle is rejected before insertion.
5. A dependency-created block is recorded explicitly in `dependency_blocked`. Reconciliation must not clear a caregiver/source-review block.
6. A dependent can leave blocked status through ordinary status updates only after all mandatory prerequisites are satisfied.
7. When a prerequisite reopens after dependent work was closed, the dependent remains historically closed but receives `dependency_review_required=true`. It cannot satisfy downstream dependencies until a caregiver reviews it.
8. A caregiver can confirm that the completion remains valid through `POST /open-loops/{id}/review-dependency`. The review requires the dependent's own prerequisites to be closed and not awaiting review. If the completion is no longer valid, the caregiver uses the existing reopen transition.
9. Dependency reconciliation traverses downstream edges in the same transaction. It never infers completion.
10. Deferred work is re-evaluated against its mandatory prerequisites when its review time arrives. It cannot wake into an actionable state while a prerequisite remains unresolved.

The explicit block-owner and dependency-review fields are intentionally conservative for legacy rows. Existing blocked or completed records are not retroactively reclassified when their historical reason cannot be established.

## Responsibility transfer invariants

- A transfer proposal captures the source responsibility snapshot and a deterministic SHA-256 fingerprint.
- Acceptance re-reads the source responsibility and compares the fingerprint before creating the replacement responsibility.
- A changed, missing, historical, or legacy-unfingerprinted source makes the proposal stale. The original responsibility remains intact; the receiving caregiver must review and create a new proposal.
- A pending-transfer partial unique index prevents multiple pending proposals for one source responsibility.
- Acceptance, decline, and completion are distinct transitions. Acceptance creates the replacement responsibility; completion is a later, recipient-authored confirmation that the handover has been operationalized.
- Completion requires the receiving caregiver to still own any linked Open Loop. It records evidence on both the transfer and its longitudinal CaregiverHandoff record, but never closes the underlying Open Loop or verifies its care outcome.
- Completion is serialized by locking the transfer, linked Open Loop, and handoff rows. Duplicate completion and completion before acceptance are rejected.
- Decline records the receiving caregiver and timestamp. An explanation is optional to avoid imposing unnecessary work on caregivers.
- A declined or stale transfer does not silently change the existing owner.

## Handoff freshness invariants

- A shared summary captures source record IDs, their resolved table identities, and fingerprints of the exact person-scoped PostgreSQL rows at share time.
- The snapshot and its fingerprints are covered by the existing content-integrity hash.
- Inbox, outbox, and summary reads compare the saved fingerprints with current source rows.
- Changed or missing sources produce a stale state. Legacy summaries with source IDs but no complete fingerprints produce an unavailable state.
- A stale or unverifiable summary remains readable as historical information but cannot be newly accepted.
- The recipient is told to ask the sending caregiver to review and share an updated summary. The original snapshot is never silently rewritten.
- A handoff with no source IDs is reported as not assessed; caregiver review remains necessary because there is no machine-verifiable source set.

Freshness is evaluated when the inbox, outbox, or summary is read and when acceptance is attempted. This implementation does not yet provide an independent background watcher that pushes a notification immediately when any source row changes.

## Appointment follow-up integration

Appointment follow-up reconciliation preserves stable source identities and does not infer completion from removal. A follow-up that reappears after source removal is rechecked against its mandatory prerequisites. A source clarification block and a dependency block remain distinct.

## Responsibility coverage assessment

The multi-caregiver summary now evaluates explicitly declared caregiver responsibilities against the persisted caregiver profile and responsibility state.

It distinguishes:
- Covered responsibilities with an active, explicitly accepting caregiver and reported availability.
- Open gaps where the recorded owner is missing, inactive, unavailable, declined, or the responsibility period ended.
- Partially covered responsibilities where availability is limited or joint support is not confirmed.
- Responsibilities needing confirmation where acceptance or availability is unknown.
- Responsibilities needing resolution where the recorded owner or responsibility is ambiguous or conflicting.
- Future responsibilities that are scheduled but not yet active.

The assessment is read-only and does not invent care duties from missing records. It is exposed through the multi-caregiver summary and care-network state, and the caregiver workspace displays the reasons in plain language.

A caregiver-controlled confirmation action is available for the assigned caregiver to explicitly reconfirm a current legacy or imported responsibility. It records the confirmation and provenance without changing assignment or claiming completion. Creating a responsibility for oneself already records explicit acceptance; transfers use the separate proposal, acceptance, and completion lifecycle.

## AI boundary

AI may identify a possible unresolved matter, dependency, handoff omission, or change requiring review. It may not silently assign responsibility, accept a transfer, verify completion, clear a dependency review, or write a care fact directly into the LCR. Consequential transitions remain caregiver-controlled and auditable.

## Regression coverage

The implementation adds or extends coverage for:

- Dependency cycle rejection.
- Reopening a prerequisite and re-blocking dependent work.
- Preservation of non-dependency blocks.
- Appointment source refreshes that must not clear dependency blocks.
- Reappearing appointment follow-ups with unresolved prerequisites.
- Deferred work reaching its review time while a prerequisite is unresolved.
- Previously closed dependent work requiring caregiver review after a prerequisite reopens.
- Responsibility transfer staleness after source mutation.
- Explicit decline provenance.
- Legacy responsibility reconfirmation, including persisted acceptance provenance and duplicate rejection.
- Responsibility-transfer completion as a separate recipient action, including rejection before acceptance, rejection after linked Open Loop reassignment, duplicate rejection, and preservation of the underlying Open Loop status.
- Handoff source mutation and missing-source detection.
- Refusal to accept a stale handoff.

The PostgreSQL migration and integration workflows, backend test workflow, Open Loop benchmark, frontend validation, and real-backend/browser care-journey workflows are the required verification gates.

## Known limitations and release gates

- Existing pending responsibility transfers without fingerprints become stale at acceptance; they need to be proposed again.
- Existing handoffs with source IDs but no fingerprints are not treated as current and cannot be newly accepted.
- Source freshness is checked on inbox/outbox/summary access and acceptance; proactive background notification on source mutation remains future work.
- The exact-main CI runs must complete successfully, including PostgreSQL migration validation and the new integration tests.
- No production deployment is authorized by this implementation contract.
