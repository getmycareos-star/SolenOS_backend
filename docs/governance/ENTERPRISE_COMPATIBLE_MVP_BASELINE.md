# Enterprise-Compatible MVP Foundation — Phase 0 Baseline

**Captured:** 2026-12-03  
**Backend repository:** `getmycareos-star/SolenOS_backend`  
**Backend main revision inspected:** `b1604f6484e4d44c718946a95018c1355a5671e3`  
**Frontend repository:** `getmycareos-star/SolenOS-landing`  
**Frontend main revision inspected:** `9e1d076ce8fc3fde45935369e483bc30a939a23e`  
**Deployment:** Not authorized; no deployment performed.  
**Purpose:** Engineering baseline only. This is not a security certification, privacy/legal opinion, clinical validation, or production-readiness claim.

## 1. Baseline conclusion

SolenOS already has meaningful enterprise-compatible infrastructure. The programme must extend and verify those controls rather than introduce parallel identity, audit, privacy, or care-record systems.

Phase 0 is **partially complete**. Existing architecture and known gaps have been identified, but the exit gate is not met: the complete sensitive route/resource/action matrix has not yet been proven against every handler and data access path.

## 2. Existing implementation to reuse

| Domain | Existing implementation evidence | What this establishes | Remaining proof |
|---|---|---|---|
| Authentication perimeter | `backend/app/main.py`; `backend/tests/test_api_authentication_perimeter.py`; `PUBLIC_V1_ENDPOINTS` | Mounted API routes are checked against the global session perimeter or explicit bootstrap/reviewer/legacy boundaries | Route-by-route operation authorization and referenced-resource checks |
| Caregiver access | `backend/app/services/caregiver_permissions.py`; `backend/app/api/caregiver_access.py`; `backend/tests/test_caregiver_access_transitions.py` | Server-side grants, permission keys, invitations, member access and revocation exist | Complete endpoint/action coverage, concurrency and PostgreSQL negative-path evidence |
| LCR provenance | `backend/app/services/care_continuity.py`; `backend/app/models/care_continuity.py`; shared assertion creation | Assertions, evidence references, revision history and correction paths exist | All direct ORM/Core writers, downstream dependency invalidation and historical reconstruction |
| AI governance | `backend/app/models/ai_output_governance.py`; Qwen background-job models and Companion review paths | AI proposals, decisions and durable job state exist | Per-claim source entailment, stale-source invalidation and end-to-end correction-aware acceptance |
| Audit | `AuditLogEvent`, identity audit events and append-only database guards | Several sensitive workflows emit attributable audit records | Complete event coverage, direct database mutation protections and audit-read authorization |
| Privacy workflow | `backend/app/api/privacy_requests.py`; privacy request/export models and expiry worker | Authenticated request intake, reviewer workflow, encrypted export artifacts and guarded deletion paths exist | Full export completeness, authority verification, end-to-end erasure and retention enforcement |
| Documents | `EvidenceUpload`, document lifecycle/extraction APIs and workers | Original bytes, extraction candidates, review history and document access paths exist | Every download path, binary-provider durability, OCR recovery and exact-main PostgreSQL proof |
| Operational controls | `/health`, `/ready`, structured logging, Alembic and backup/recovery workflow | Runtime health, schema readiness and recovery mechanisms exist | Exact-main CI, actual restoration evidence and deployed provider parity |

## 3. Confirmed high-priority gaps

### P0 — Browser credential exposure

The frontend API client stores the anonymous bearer token in browser `localStorage` under the anonymous-session token key. This exposes the bearer credential to same-origin JavaScript execution, including successful script injection.

This must not be described as XSS-resistant. The intended remediation is a staged migration to a same-origin, HttpOnly, Secure session cookie with explicit CSRF/origin protections, safe refresh/revocation behavior, and compatibility tests. Do not simply remove localStorage reads before the backend and all frontend callers support the new contract.

### P0 — Operation-level authorization coverage

`test_api_authentication_perimeter.py` is a useful route-drift alarm. Its own contract correctly says it does not prove operation-level permission checks.

The runtime route exporter maps route consumers and persistence domains, but explicitly states that these are domain-level mappings, not proof of handler write sets, transaction boundaries, authorization, or end-to-end behavior.

Required next artifact: a complete method/path/handler/resource/action matrix, including nested router prefixes, document binary reads, AI retrieval, appointment/handoff sources, exports, and reviewer-only operations. Every row must identify the server-derived actor, person scope, required permission or explicit public/reviewer boundary, and negative test.

### P0 — Privacy lifecycle is not complete

The retention framework explicitly has no approved comprehensive retention schedule. Core care records, evidence/documents, AI conversations/derived context, logs and backups still require data-class decisions and verified deletion/expiry behavior.

A submitted or approved privacy request is not proof of fulfilment. Do not claim complete care-record erasure or a universal retention period. Legal authority and retention decisions that require qualified counsel or provider-contract review remain blocked rather than being guessed in code.

### P1 — AI evidence grounding

Typed source references, bounded quote matching and review gates exist. They do not prove semantic entailment of every generated claim. The Companion must continue to distinguish a source reference from proof that the source supports the exact claim.

Required proof includes corrected/withdrawn-source invalidation, cross-person denial, unsupported paraphrase rejection, and claim-level source traceability.

### P1 — Document and persistence recovery

Document original-byte storage, extraction, review and PostgreSQL integration tests exist. Recovery across OCR failure, worker restart, binary retrieval, retry and post-restart retrieval still requires current-main proof.

### P1 — Exact-SHA verification

The backend exact-SHA workflow query for the inspected revision returned no matching push workflow runs. Therefore backend CI status for this revision is **not verified** from the available run evidence.

The frontend revision had these observed workflow results:
- Frontend validation: failed.
- Critical care journeys against the real backend/browser: failed.
- Live-Qwen critical-care browser acceptance: failed.

Observed failure evidence includes:
- Daily Care browser acceptance did not observe deterministic reconciliation completion.
- The live-Qwen document-to-LCR acceptance step timed out.
- A prior frontend runtime run also showed an AI runtime connection-refused path; this is not evidence that source capture should fail when optional inference is unavailable.

These failures must be diagnosed and fixed at the responsible application/test boundary. Tests must not be weakened, skipped, or reclassified to obtain a green result.

## 4. Phase 0 route and data-flow inventory status

| Workflow | Known ownership/authentication boundary | Status |
|---|---|---|
| Daily Care capture | Bearer-scoped caregiver/person; evidence and event ownership | Partial — every mutation and linked source needs route-level proof |
| Documents upload/review/download | Bearer-scoped caregiver/person; evidence ownership and document permission | Partial — binary download path and all IDs need negative tests |
| LCR reads/revisions/corrections | Bearer-scoped caregiver/person; LCR permission and source-person validation | Partial — direct writers and historical dependency invalidation remain |
| AI Companion/context/history | Bearer-scoped caregiver/person; authorized LCR context and review boundaries | Partial — every retrieved reference must be re-authorized and claim grounding tested |
| Appointments | Care-recipient scope and linked evidence/source validation | Partial — all source references and write paths need coverage |
| Handoffs/sharing | Care-recipient scope, approved revision and recipient authorization | Partial — stale source/approval and recipient access need complete negative tests |
| Privacy export/deletion | Authenticated requester plus separate reviewer/independent deletion reviewer boundaries | Partial/blocked — authority, completeness, retention and backup expiry |
| Caregiver access management | Active grant and member-management permission | Implemented in part — exhaustive route/action and concurrency proof pending |

This table is deliberately conservative. It is not a substitute for the generated runtime route inventory. The next implementation increment must turn each partial row into concrete method/path/handler entries and tests.

## 5. Immediate implementation sequence

1. Generate and review the runtime route inventory on the inspected backend revision; enumerate every sensitive resource/action and exact handler.
2. Add explicit operation-level authorization coverage and negative HTTP tests without replacing the existing middleware or permission service.
3. Design and implement the HttpOnly cookie migration in coordinated backend/frontend steps; include CSRF/origin checks and session refresh/revocation tests.
4. Complete LCR writer/provenance inventory and correction/withdrawal dependency tests.
5. Complete AI execution/evidence/decision traceability and stale-source rejection tests.
6. Close document binary authorization and recovery tests.
7. Resolve privacy retention decisions with qualified legal/provider input; implement only approved, technically verifiable lifecycle behavior.
8. Re-run exact-SHA backend PostgreSQL, migration, document, backup/recovery, frontend and caregiver-browser workflows.

## 6. Scope boundaries

This MVP workstream does not add SOC 2 or ISO certification, SAML/SSO, hospital integrations, a professional organization dashboard, multi-region infrastructure, Kubernetes, paid monitoring, or a new AI provider.

It does not authorize production deployment. All implementation and verification changes remain on the existing `main` branches. No live care data or production secrets may be used in test fixtures or this register.

## 7. Phase 0 exit decision

**Status: PARTIAL — do not mark Phase 0 complete yet.**

The repositories have existing route inventory tooling, an authentication-perimeter regression test, and substantial domain-specific controls. The missing proof is the exhaustive route/resource/action mapping and handler-level negative authorization coverage. Phase 1 must start by closing that gap, not by creating a second authorization framework.


## 8. Phase 1 authorization-perimeter increment

The following direct-to-main commits extend runtime authorization regression coverage:

- `261054d7ded1cc34963defd9989b30523ef58ab0` — recorded this Phase 0 baseline.
- `19429ed023d1719c6747f534e5ad29dc41ec18ab` — added a dynamic HTTP test that enumerates mounted v1 routes and verifies that a documents-only grant is denied on every non-document route outside the explicit documents/appointment/privacy allowlist.
- `8f9c8863338a37be2dda2b0288756391b7772629` — added a dynamic HTTP test that enumerates mounted v1 routes and verifies that every protected route rejects requests without a bearer session, while preserving explicitly reviewed bootstrap, public, share-token and reviewer boundaries.

The two test additions are present on the current main history. They exercise the actual FastAPI middleware rather than only testing permission helper functions.

**Verification status:** Not yet verified. Workflow runs associated with the earlier test commit were cancelled during subsequent main-branch pushes. The latest inspected backend main revision at this update is `9ea2016c1508a92d5a6279a156ce1d17b0f92bf8`; its exact-SHA backend, PostgreSQL, document and backup/recovery workflows were pending when checked. Do not interpret queued or cancelled runs as passing.

**Coverage limit:** These tests prove the global bearer-session perimeter and the global documents-only path restriction. They do not prove each full-record caregiver operation's specific permission, each referenced foreign resource's ownership, document binary authorization, or AI source re-authorization. The complete route/resource/action matrix remains open.

## 9. Current workstream status

| Workstream | Status after this increment |
|---|---|
| Phase 0 repository discovery | Partial — architecture anchors and major blockers recorded; exhaustive handler/action map remains |
| Phase 1 identity and authorization | In progress — route-wide unauthenticated and documents-only regression tests added; operation-level permission matrix remains |
| Phase 2 LCR provenance and integrity | Existing implementation mapped; direct writers and dependency-wide invalidation remain to verify |
| Phase 3 AI governance | Existing proposal/decision/evidence structures mapped; semantic grounding and stale-source invalidation remain |
| Phase 4 audit and privacy | Existing audit/export/request workflows mapped; retention, authority and complete erasure remain blocked/partial |
| Phase 5 reliability | Existing recovery and readiness mechanisms mapped; exact-SHA restoration and provider parity remain |
| Phase 6 caregiver controls | Existing caregiver access and privacy surfaces mapped; no new UX work started |
| Phase 7 integrated verification | Not started; requires successful exact-SHA workflow evidence |

No production deployment was performed or authorized by these changes.



## 10. Cross-person isolation regression increment

Commit `6012bc7d6e14971ff5b8441ef2ce957e14909105` adds the HTTP-level test
`test_caregiver_session_cannot_cross_person_scope_or_download_foreign_evidence`
to `backend/tests/test_caregiver_access_transitions.py`.

The test creates two independent care-recipient sessions and verifies that the
first caregiver receives HTTP 403 when attempting to:

- read the second person's evidence collection by substituting the person ID;
- download the second person's document by substituting its evidence ID;
- submit a correction whose payload names the second person's person ID.

It also verifies that the second person's own session can still retrieve that
same document (HTTP 200), so the negative checks are not satisfied by a blanket
document-download outage.

**Implementation evidence:** The test is committed to backend `main`. The
test file was re-fetched after the commit and the test function was present.

**Verification:** No GitHub Actions push workflow run was returned for this
exact commit at the time of inspection. The test has not been executed in this
environment. It is therefore implementation evidence, not a passing-test
claim. The previous exact-SHA run queried for
`d3fe0340de1465cb76f185211d1aecc38714244c` showed all five workflows
cancelled; none is treated as a pass.

**Remaining authorization work:** This does not complete the route/resource/
action matrix. It covers three explicit cross-person attack shapes and a
positive owner control. Child-resource ownership checks across all models,
document preview/download variants, AI retrieval references, exports,
appointment/handoff identifiers, reviewer isolation, and operation-specific
permission checks remain to be exhaustively inventoried and tested.


## 11. Document extraction and analysis authorization increment

The following backend `main` changes extend the document authorization tests:

- `4df54ade6dfa97c90cbc4aceefea27249d8d4ef5` — extends the cross-person document lifecycle test to cover both extraction by evidence ID and retrieval of derived extraction text by analysis ID. It includes positive owner retrieval.
- `118744511c11fd001dd478809c07c0f6e2e14cf7` — adds a negative test proving that an invited non-administrator caregiver without `view_documents` cannot extract a saved document or retrieve its analysis, while the owner can still retrieve it.

These tests cover the persisted document lifecycle endpoints:
- `POST /api/v1/documents/{evidence_id}/extract`
- `GET /api/v1/documents/analyses/{analysis_id}`

They do not establish authorization correctness for every document endpoint, every storage backend, or every document-related AI operation.

## 12. Primary authority boundary hardening

Commits `74dc06b8d76099a965b554916d62da33e3c5ae44`, `30a3f77f62a4fc7d7d4aba165c5a467312afee87`, `11e371658b62f446c0eb4b5025ccf519bcaf837c`, and `1ea1774bb5b3f5fe5f54648d3c1845afc67a70a0` harden the meaning of `can_manage_members`.

The permission helper now treats that flag as a permission wildcard only when the grant is also `role == "primary"`. The caregiver access-management route boundary likewise requires both primary role and the management flag. This matches the observed grant lifecycle: invitation acceptance creates a non-primary grant with the flag false; primary transfer explicitly demotes the old primary and promotes the accepting caregiver.

Regression tests cover:
- a non-primary grant with the management flag set does not receive a blanket permission bypass;
- a primary grant retains its explicit administrative override;
- a non-primary grant with a stale or malformed management flag cannot list members or create invitations.

This is fail-closed hardening for the observed data model. It is not a substitute for a production-data audit of historical grants. Before applying any data repair, inspect the actual PostgreSQL grant population and migration history; do not bulk-change grants based only on current code.

## 13. Verification snapshot

The latest `main` head observed during this update was `34e212912fbf7f8385a4ad68d35af8c25c5a9734`, which includes the above implementation commits in its history. The latest exact-head workflow lookup returned these states:

| Workflow | State at inspection |
|---|---|
| Backend tests — main validation | Pending |
| Document lifecycle PostgreSQL integration | Pending |
| PostgreSQL migration validation | Pending |
| Backend validation | Pending |

The PostgreSQL migration workflow had started container initialization; no test or migration step had executed yet. Pending workflows are not passes. The new tests have not been run locally in this session.

**No production deployment was performed or authorized.**
