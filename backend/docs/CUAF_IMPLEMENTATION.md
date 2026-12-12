# Caregiver Understanding & Authorization Framework (CUAF)

**Policy version:** `cuaf.v1`  
**Persistence:** PostgreSQL only  
**Migrations:** `20261210_01_cuaf_foundation`, `20261212_01_cuaf_assertion_database_guard`, `20261212_02_cuaf_context_verification`  
**Runtime API:** `/api/v1/cuaf`

## Non-negotiable invariants

1. Understanding is not authorization.
2. Authorization is not execution.
3. Execution is not verified completion.
4. Model output is a proposal, never an authorization decision.
5. The Living Care Record remains the sole authoritative care record. CUAF stores governance state and audit evidence, not a competing care record.
6. The original caregiver statement and source references are preserved; model-generated language cannot silently become a reported or verified fact.
7. Emergency safety guidance is not delayed by conversational confirmation. External side effects still require their own authorization.

## Runtime architecture

The backend implementation is divided into:

- `app.services.cuaf`: deterministic operation registry, canonical payload fingerprints, understanding transitions, scoped `build_lcr_context` retrieval, potential-conflict surfacing, authorization checks, standing-permission checks, and the internal execution primitive.
- `app.models.cuaf`: durable interactions, immutable interpretation revisions, append-only context-verification snapshots, clarifications, action proposals, authorizations, permission grants, execution records, and append-only audit events.
- `app.api.cuaf`: session-scoped API for interaction confirmation, proposals, decisions, and standing-permission management.
- Existing module routes: module-specific source validation and review remain authoritative for the underlying care operation. CUAF is integrated at the applicable boundary; it does not replace existing LCR lifecycle services.

## Persisted state

| Table | Responsibility |
|---|---|
| `cuaf_interactions` | Original input, actor, channel, intent, subject, state and confirmation |
| `cuaf_interpretations` | Immutable versioned proposed/caregiver-corrected interpretations |\n| `cuaf_context_verifications` | Append-only, versioned LCR source-coverage and potential-conflict snapshots tied to an exact interpretation revision |
| `cuaf_clarifications` | Clarification prompts and caregiver responses |
| `cuaf_action_proposals` | Exact proposed operation, JSON payload, risk and SHA-256 fingerprint |
| `cuaf_authorizations` | Explicit or standing-permission decision bound to the approved fingerprint |
| `cuaf_permission_grants` | Narrow, revocable integration capability grants |
| `cuaf_execution_records` | Idempotent execution outcome and verified-completion timestamp |
| `cuaf_audit_events` | Append-only governance events |

The migrations apply FORCE ROW LEVEL SECURITY using the existing transaction-local `app.current_person_id` and `app.current_caregiver_id` scope. They also prevent mutation of original interaction sources, interpretation revisions, context-verification snapshots, authorization decisions, execution receipts, audit events, approved action payloads and granted permission scopes. Statement-level PostgreSQL triggers also reject `TRUNCATE` on CUAF governance tables, assertion write receipts and the care-assertion table; row-level privacy erasure remains a separate governed deletion path. The migration intentionally refuses a destructive downgrade because it would erase authorization and audit history.

A SQLAlchemy `before_flush` guard also requires one-use permits from the shared CUAF service before ORM insertion of action proposals, authorizations, execution receipts, standing permission grants and context-verification snapshots. Standing permission renewals and revocations likewise require a service-issued update permit. This prevents a module from manufacturing an approved authorization or silently extending/revoking a grant through a direct ORM write. A SQLAlchemy `before_flush` guard and PostgreSQL row trigger enforce the assertion boundary. Direct ORM inserts and substantive updates require a one-use CUAF authorization permit; raw SQL inserts/updates also require a scoped person/caregiver identity and a valid approved authorization bound to the exact payload. Unscoped direct writes fail closed. The trigger rejects direct deletes and `TRUNCATE`; referential cascades are permitted only for privacy-erasure flows. The repository currently has no production bulk-update path for `CareAssertion`; any future Core/raw-SQL writer must be routed through CUAF and receive equivalent authorization evidence.

## State transitions

An interaction can be awaiting understanding confirmation, clarification-required, confirmed, or rejected. Correcting an interpretation creates a new revision and requires reconfirmation.

An action proposal is separate from an interaction. It cannot be created unless the interaction is confirmed. The operation registry supplies the risk level; the caller cannot lower it. Approval is bound to the SHA-256 fingerprint of the exact JSON payload. A changed payload cannot reuse an earlier authorization.

Execution is an internal operation. The public API does not accept arbitrary executable handlers or arbitrary external URLs. A module must supply a server-registered handler to `execute_approved_action`. The handler's result is not considered verified unless it returns `verified: true`, and the module must verify its own persisted outcome before doing so. Execution reloads and locks the proposal and authorization rows before checking the idempotency receipt; this serializes concurrent first attempts on the same proposal so a retry cannot invoke the handler twice merely because no receipt existed when both requests began. Approval and rejection use the same proposal-row lock and recheck the persisted state after acquiring it, preventing two stale reviewers from recording conflicting decisions against the same awaiting proposal.

## Operation policy

The current registry requires explicit approval for LCR assertion creation/correction/withdrawal, record deletion, medication changes, handoff sending, document sharing, provider messages, appointment updates/cancellation, and plugin execution.

Standing permission is restricted to narrowly scoped calendar read/import operations. Grants are tied to a caregiver, care recipient, integration, capability, explicit calendar identifier(s), and optional expiry. Grant creation/revocation requires the primary membership administrator permission. A grant is rechecked under lock at execution; a revoked or expired grant cannot authorize a later execution.

Low-risk user-initiated operations such as saving a caregiver-authored Daily Care entry are distinct from model-generated LCR assertions. Their module routes record the explicit save decision and source reference in the CUAF audit ledger.

## Module integration ledger

| Module | Implemented governance boundary |
|---|---|
| Companion | The existing care-understanding Qwen workflow proposes a structured interpretation. The caregiver reviews it, corrects uncertain interpretations, and confirms the current care-recipient subject. Exact original wording and the confirmed interaction are bound to the proposal. Scoped `build_lcr_context` retrieval records source coverage, exact text matches and potentially different values without resolving them. Each context check is stored as a separate immutable `cuaf_context_verifications` revision; interpretation rows are never updated to attach later retrieval results. Accept/reject/withdraw/correct decisions are recorded. Acceptance creates a payload-bound CUAF authorization and a verified execution receipt after the LCR assertion is found in the caller transaction. |
| Daily Care | Explicit form submission is routed through the shared CUAF action proposal, user-initiated authorization and verified execution receipt. The source event remains a caregiver-authored report, not independent clinical verification. |
| Documents | A separate caregiver acknowledgement confirms the extracted wording and source quotation before acceptance or correction is enabled. The backend requires that acknowledgement independently from the accept/correct decision. Accepted candidates receive a payload-bound CUAF authorization before the LCR write and a verified execution receipt after the assertion is found in the caller transaction. |
| Appointments | Explicit workspace saves use a user-initiated CUAF authorization and verified execution receipt. Appointment outcome proposals require a separate understanding acknowledgement; acceptance receives a payload-bound CUAF authorization before LCR assertion creation and a verified execution receipt after reconciliation. |
| Handoffs | Exact draft content hash, revision, recipient IDs, expiry, reviewed source references and approved scope are bound to a CUAF action proposal and explicit authorization. Approval is not reported as delivery or receipt; no external send adapter was present in the inspected backend. |
| LCR | Companion acceptance is fingerprint-bound and verified against the persisted CareAssertion. Document review remains source-grounded and is recorded in CUAF. CUAF does not create a second care-record store. |
| Plugins | Google Calendar v1 is a read-only OAuth connector. Tokens are encrypted at rest; connection, per-calendar grant/revoke, and event reads are caregiver-scoped. Event reads use the central CUAF standing-permission evaluator, and returned events remain `external_unreviewed`. No automatic calendar-to-LCR import or write-side plugin execution is enabled. Outlook grants are policy/schema-ready but no Outlook connector is active. |

## API

- `GET /api/v1/cuaf/policy`
- `POST /api/v1/cuaf/interactions`
- `GET /api/v1/cuaf/interactions/{interaction_id}`
- `POST /api/v1/cuaf/interactions/{interaction_id}/confirm`
- `POST /api/v1/cuaf/interactions/{interaction_id}/verify-context`
- `POST /api/v1/cuaf/actions`
- `POST /api/v1/cuaf/actions/{proposal_id}/decision`
- `GET /api/v1/cuaf/permissions`
- `POST /api/v1/cuaf/permissions`
- `POST /api/v1/cuaf/permissions/{permission_id}/revoke`

All endpoints require a server-issued, person-and-caregiver-scoped session. Client-supplied identity values are not authorization. Caregiver permissions are checked through the existing SCAL permission evaluator.

## Verification

Backend policy tests: `pytest backend/tests/test_cuaf_policy.py`

Frontend Companion gate contract: `npm run verify:cuaf-understanding`

The tests are necessary but not sufficient for production acceptance. PostgreSQL migration execution, full API tests, module-level end-to-end tests, concurrency tests and direct-write-path audit must pass before CUAF can be considered fully enforced across every external integration.
