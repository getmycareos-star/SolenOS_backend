# Constitutional Enforcement Matrix

**Baseline:** 2026-12-03  
**Backend SHA at baseline:** `e5e9ead6bec149184197e6241cc04165e7308ddf`  
**Frontend SHA at baseline:** `a6df34c79dbf805560732a76c3bd7ea489f34bdd`  
**Status:** Initial source mapping; not a compliance certificate.

This matrix names the enforcement boundary that must own each invariant. Existing services are reused; this document does not authorize a parallel policy engine.

## Enforcement rules

1. Backend authorization and domain validation are authoritative.
2. PostgreSQL constraints and transactions protect persisted invariants that must survive concurrent requests and non-HTTP writers.
3. AI prompts communicate behavioral policy but are not security or data-integrity enforcement.
4. Frontend validation improves usability but never grants authority.
5. Every rejection must be safe, observable, attributable where appropriate, and non-destructive.
6. A rule that spans multiple workflow adapters is not verified until each enabled adapter is covered.

## Matrix

| Policy family | Authoritative boundary | Existing SolenOS implementation to reuse | Required enforcement | Required negative/failure test | Failure behavior | Baseline |
|---|---|---|---|---|---|---|
| Person/caregiver identity | Backend authentication + resource authorization | Bearer session scope, caregiver/person relationship models, route dependencies | Derive actor and person scope from validated session; validate every referenced foreign ID against that scope | Cross-person read/write, spoofed caregiver ID, foreign evidence/document/appointment ID | Deny without leaking existence or content; no partial write | Partial |
| Accepted LCR promotion | Backend review/reconciliation service + DB transaction | CareAssertion, EvidenceReviewRecord, EvidenceClaimAssessment, AIOutputLCRProposal/Decision, shared reconciliation | Only authorized review path may promote; validate source and person scope; atomic review/reconciliation where promised | AI direct write; missing source; rejected candidate; stale review revision; transaction failure | Keep proposal pending/rejected; rollback or expose explicit pending/stale state | Implemented / verification incomplete |
| Provenance | Shared backend assertion-creation service + relational integrity | `care_continuity.py:create_assertion`, `CareAssertion`, `Evidence`, `CareEvent`, `ConversationSession`, `ConversationMessage`, `AIOutputLCRProposal` | Resolve source message/session/proposal/creator within person scope; validate proposal source lists; preserve source-event evidence links; reject deleted evidence; validate appointment proposal-bound evidence | Foreign message/session; misbound proposal; foreign proposal event/evidence; omitted event evidence; deleted evidence; wrong appointment ingestion key | Reject before assertion flush with 422; preserve pending proposal and original source; no partial LCR write | Implemented / exact-SHA PostgreSQL verification pending |
| Epistemic state | Backend schema/domain validation | evidence_kind, epistemic_status, assessment status vocabularies | Validate allowed states and legal transitions; never infer verified from omission | Unsupported enum, missing status, attempted unverified→verified shortcut | Reject invalid transition; retain unknown/unclassified | Partial |
| Correction/withdrawal | Backend correction service + append-only DB history | Correction, superseding EvidenceObservation, CareStateRevision, claim dependencies | Preserve original; append correction; reassess dependencies; idempotent retry | Correct, withdraw, replay, concurrent correction, downstream stale projection | Preserve history; surface incomplete propagation; do not silently erase conflict | Partial |
| Temporal integrity | Backend source adapters + persistence schema | Event/recorded/observed/document times, source timestamps, revisions | Keep time types distinct and timezone/precision honest | Late-arriving event, unknown timezone, conflicting dates, backdated entry | Preserve uncertainty and both relevant times | Partial |
| Duplicate/source independence | Backend ingestion + DB unique constraints | Idempotency keys, request fingerprints, duplicate candidate and lineage logic | Retry is idempotent; similarity is candidate only; no automatic person/evidence merge | Same key/same payload, same key/different payload, concurrent retry, near duplicate | Return prior result or conflict; never inflate independent evidence | Partial |
| Claim grounding | Backend claim validator + output contract | claim_provenance.py, source refs, bounded exact quote matching, unsupported-answer fallback | Validate every material factual claim against its source/claim policy; semantic limitations explicit | Unsupported paraphrase, quote mismatch, aggregate overcount, stale/withdrawn source | Withhold or qualify claim; deterministic fallback; no LCR write | Partial |
| Historical retrieval | Backend unified retrieval + revision persistence | unified_lcr_retrieval.py, lcr_context.py, CareStateRevision | Report coverage, source truncation and missing revision families; reconstruct only supported state | Partial source outage, historical as-of query, late-arriving evidence, corrected source | Return partial/unavailable status, never empty/normal by default | Partial |
| AI runtime failure | Backend workflow orchestration | Qwen gateway, bounded fallback, worker and source-save boundaries | Core capture and persistence independent of optional inference; no generated output without successful validation | Timeout, provider unavailable, malformed response, failed repair, worker crash | Preserve source; show pending/failed; deterministic safe response | Implemented / verification pending |
| Document integrity | Backend document lifecycle + object storage | EvidenceUpload, Evidence, document_intelligence.py, extraction worker | Preserve original bytes; page coverage; extraction provenance; review before promotion | Missing page, OCR failure, retry, binary unavailable, foreign evidence ID | Preserve original; explicit incomplete/failed state; no inferred content | Partial |
| Appointment/handoff grounding | Backend preparation/approval/share APIs | handoff_drafts.py, handoffs.py, source allowlist and approval revision | Person-scope every source; revalidate approval revision and recipient authorization at share time | Foreign source, changed source after approval, stale evidence, unapproved share | Block share or require re-review; preserve draft and explain limitation | Partial |
| Notification privacy | Backend notification service + recipient authorization | Notification preferences, read receipts, in-app delivery | Minimize sensitive content; scope recipient; do not infer action completion from delivery/read | Cross-person notification read, revoked access, duplicate dispatch | Deny; deduplicate; avoid sensitive payload leakage | Partial |
| Export/correction/deletion | Backend privacy workflow + retention policy + storage/provider lifecycle | Privacy request intake/reviewer/fulfilment records and export handlers | Verify authority, scope all data stores, honor holds, independently verify completion | Unauthorized requester, partial deletion, missing store, backup not expired | Keep pending/blocked; never claim complete erasure without proof | Blocked / partial |
| Session credential protection | Frontend/backend session architecture | Existing bearer session and API client | Protect against same-origin script theft; scope, expiry, rotation and revocation | XSS/session replay and revoked token tests | Revoke and deny; avoid exposing credentials | Partial; localStorage risk documented |
| Persistence honesty | Backend API transaction + frontend server-confirmed state | Save endpoints, execution status and UI refresh contracts | Success only after durable commit; distinguish source save from extraction/reconciliation | DB outage, commit failure, timeout after commit, retry | Show failed/pending/unknown accurately; idempotent retry | Implemented / workflow coverage incomplete |
| Migrations/recovery | PostgreSQL + Alembic + backup provider | Alembic revisions, migration and backup/recovery workflows | Upgrade existing DB safely; restore tested backups; preserve append-only records | Fresh upgrade, production-like upgrade, interrupted migration, restore | Stop release; preserve recoverable state; explicit operator action | Verification pending |
| Auditability | Backend audit writers + append-only DB protections | Audit context, audit event models, append-only guards | Record actor, person scope, action, policy outcome, request correlation and source refs; minimize sensitive content | Direct SQL mutation, missing actor, cross-person audit read, failed operation | Deny mutation; restrict audit access; preserve security evidence | Partial |
| Caregiver burden/accessibility | Frontend interaction + backend necessity policy | First-use orientation, question necessity selector, preferences, caregiver language boundary | Optional stays optional; one necessary clarification at a time; clear recovery and no false success | Missing optional field, incomplete entry, repeated question, narrow viewport | Allow incomplete capture; avoid blame and unnecessary blockers | Partial |
| Constitutional non-regression | CI and repository test policy | Existing backend/frontend workflows and regression suites | Map critical policies to mandatory tests; fail CI on missing/disabled tests and exact policy drift | Remove test, skip test, weaken assertion, omit mapping | CI fails; no compliance promotion | Missing as a unified gate |

## Policy violation response contract

For each backend policy violation, the implementation must choose an explicit result:
- **Reject:** request is invalid or unauthorized; do not mutate protected state.
- **Withhold:** generated claim/output cannot be supported; do not present it as fact or promote it.
- **Preserve pending:** source is safely saved but downstream work is incomplete.
- **Mark partial/unavailable:** retrieval or processing coverage is incomplete.
- **Require re-review:** source, evidence, recipient, or approval revision changed.
- **Escalate to operator:** integrity, migration, backup, or security failure requires controlled intervention.

Do not use a generic success response for any of these states.

## Mandatory regression dimensions

- Authenticated actor × care-recipient scope × resource type × operation.
- Source lifecycle state × claim/review state × downstream consumer.
- Failure point before commit / during commit / after commit / during asynchronous processing.
- Retry same payload / retry changed payload / concurrent retry.
- Current source / stale source / corrected source / withdrawn source / missing source.
- Full retrieval / bounded retrieval / partial retrieval / failed retrieval.
- AI available / timeout / unavailable / malformed / unsupported output.
- Browser first-use / returning user / refresh / restart / cross-device.
