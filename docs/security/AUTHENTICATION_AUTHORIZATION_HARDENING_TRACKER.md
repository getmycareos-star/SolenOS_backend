# SolenOS Authentication & Authorization Hardening — Execution Tracker

**Repository:** `getmycareos-star/SolenOS_backend`  
**Target branch:** `main` only  
**Initial baseline HEAD:** `df4ba5de1e0abaeffff14ae0f1f1e300d82a0283`  
**Latest tracker HEAD:** `735458665cdfd5b2e374fc84ea9a0788a91ca0ed`  
**Latest inventory/test HEAD:** `1482fc6dc9694499a17a666b5874c768e88fead4`  
**Started:** 2026-12-20  
**Deployment:** Not authorized.  
**Rule:** A checkbox is checked only after the implementation is committed to `main` and its stated verification evidence has been observed. Static source markers, documentation, queued workflows, and unexecuted tests do not count as passing verification.


## Additional implementation log — 2026-12-20

The following work has been committed directly to `main`. These are implementation increments, not phase completion declarations. No phase checkbox has been checked.

### Phase 1 — route/action inventory increment

- `92a3a3933d57d13fed0df96906bee08bde21f4dd`, `b48661feea4462a04571442a11ab6b4eb5aa4059`, `e9666015e920174cd219f394cc4e6e79cd3519c2`, `596046a96169a8dc3801f0b2ae207def15bb4580`: conservative action/resource classification and regression tests.
- `e3cf17c4f8c4de26b7a1d5419439cb3406090848`, `ff69a4cf3755b2393f861fcd360f4807aa965fa9`: explicit authentication perimeter classes and tests for every registered method/path.
- `c9c959cdff74173438214f724cf5779c135439b0`, `d9ada622deaa2b92bace2bbeaf762288a244a054`: candidate discovery for share/export/binary/upload/review/command actions; candidates remain explicitly unverified.
- `8ee641146a3ddab5974e534ec1df27b015b876bc` and subsequent workflow updates: CI now generates the runtime registered-route JSON/Markdown inventory plus security-enforcement and mounted-route authorization reports as retained artifacts.
- **Still incomplete:** handler-by-handler resource ownership/permission reconciliation, exact side-effect maps, complete negative HTTP coverage, and inspection of the generated artifacts.

### Phase 2 — session lifecycle increment

- `b010fead6005dd2d34bbdbbd420b529c46507bd4`: session revocation now locks the session row and re-compares the presented token digest against the current digest. A request authenticated before a concurrent refresh can no longer revoke the newly rotated credential using a stale token.
- `1a07b59d91ff150725df9814587638b735ade265`: regression test simulates the middleware-authenticated stale-token race and confirms the rotated credential remains valid.
- `08905720663356f68a3eb1b8077d04e665fd0e88`: session create/refresh/revoke audit events use the request correlation ID when available.
- **Still incomplete:** browser-readable localStorage bearer migration, coordinated HttpOnly cookie rollout, CSRF/origin validation, browser tests, and complete recovery/session invalidation review. The localStorage risk is not resolved.

### Phase 3 and Phase 5 — SCAL operation and document/retrieval isolation increments

- `285c31b1d4be90101a7db5d96336495c21a9d22b` and `7e47e9a134fb3ab22ca77b67688347b4cade3748`: LCR and unified retrieval now default to `can_view_documents=False`; document-derived context is opt-in rather than granted by omission.
- `00ad0f3e01b3b3af9459500d07457ec3d6744c0d`, `80d9b5`, `5bb23cc0d6c92349e941a4686d4858bb83157c2d`, `975866f6069dd0ac885f509b4be13009a5fc4e05`: document-capable document-review, appointment, Companion orientation, and focused Companion retrieval call paths explicitly carry the separately authorized document permission.
- `3399449d7e58171b9acd432b0f67a70b3d839b4c`, `4776bdfabec9cf81ae1794e321d712580ce25344`: Daily Care history filters document evidence by type, source type, and evidence kind; regression coverage includes misclassified document rows.
- `e2b06b02a5294e3a6210ace444771928f2e9a81a`, `6963fa1fd0664edf2a5fecf4a469612bcb46b3fa`: appointment preparation no longer returns document-backed evidence source passages when the caregiver lacks `view_documents`; a regression test covers the linked-source disclosure path.
- `c00b55798cf2a519bcc352186281e99cbdc5f3f7`, `d418fc7dd5c09bf543faab07a68829294d6cc79c`: generic care-continuity evidence listing now applies the document permission boundary; tests cover ordinary evidence and document rows, including misclassified documents.
- `79d628d79363b62ad40f46f7c7f61537db070e51`, `4dc5221f4948f00b7b7aa689d74cc5961a668574`, `a393980d96e3fef9a8938d50b44417feb1f92e17`: generic caregiver-context, caregiver-perspective, and caregiver-observation resources now preserve owner-private visibility and explicit shared-promotion rules; missing caregiver-profile mapping fails closed. Tests cover owner-private, peer-private, and explicitly shared rows.
- `04077699e1ac329290e6a002e516f0f6ba50eb0b`, `338ee4d9d49f240d0b633236178fc9d08e0f749d`, `9fe9c2ca6d1e4b07a29bc236796ed35362013a12`, `55a2033827f43e0f8757603b99ee65e4958fdb8a`, `ebe92c8af73ac1cb5c03b9829d4edf3d7675404e`: static call-path assertions and existing retrieval tests updated to require explicit document permission when document content is intentionally in scope.
- **Still incomplete:** exhaustive document storage/signed URL review, all evidence reference routes, all AI/provider/cache/embedding paths, cross-person negative coverage for every derived identifier, and end-to-end browser/provider verification.

### Phase 4 — PostgreSQL tenant/RLS assessment increment

- `9f02936a99f6726cf0994019ab66f543a9251d8c` (runtime test file creation): added a real PostgreSQL RLS behavior test using a disposable table and a non-owner, non-superuser, non-BYPASSRLS role. It exercises cross-person SELECT filtering, UPDATE/DELETE filtering, INSERT WITH CHECK denial, and missing transaction-local identity denial.
- `ed9902a681571396272f4616bc6e74afa43b03e9`, `9b2e1cb0817046b2f2f7b47bc4e525672f8141cf`, `6fc3adba99a20c0b438f10111736e63702d16bc7`, `1482fc6dc9694499a17a666b5874c768e88fead4`: posture inventory now includes caregiver-keyed tables and indirect foreign keys to persons; it requires tenant key/context binding signals and detects broad permissive policies that can OR-bypass a scoped policy.
- `65fdd25a19c2687949637711d245447724482c3f`: updated the RLS coverage gate description to match the expanded conservative candidate set and its static-only limitations.
- PostgreSQL migration CI now runs the restricted-role RLS behavior test and retains the tenant/RLS posture report.
- **Still incomplete:** this synthetic test does not prove every SolenOS production table has RLS, nor does it certify the live production database role. Actual migration coverage, table-by-table classification, role separation, and production configuration evidence remain open.

### Verification status at this tracker update

For exact HEAD `1482fc6dc9694499a17a666b5874c768e88fead4`, GitHub Actions runs observed are still queued:

- Backend tests — main validation: `50615505035`
- Backend validation: `50615505108`
- Document lifecycle PostgreSQL integration: `50615505002`
- Backup and recovery verification: `50615505024`
- PostgreSQL migration validation: `50615504990`

No passing CI result has been observed for this exact HEAD. The runtime inventory artifacts have not yet been inspected. No deployment was authorized or performed. Phases 1–8 remain open.

## Phase 1 — Complete route, resource, and action inventory

- [ ] P1.1 Execute the mounted FastAPI route inventory against this exact checkout and retain the generated report.
- [ ] P1.2 Reconcile every mounted route with the global authentication perimeter and explicit public/bootstrap/reviewer exceptions.
- [ ] P1.3 Expand route rows into handler-level read, create, update, delete, share, export, and binary-content actions.
- [ ] P1.4 Trace nested router prefixes and mounted legacy/non-v1 endpoints; account for every HTTP method.
- [ ] P1.5 Map each action to resource type, resource owner, person scope, actor source, and required permission.
- [ ] P1.6 Map indirect disclosure paths: document bytes/extractions, AI context/retrieval, summaries, appointments, handoffs, exports, and background-job entry points.
- [ ] P1.7 Add explicit classifications for public, bootstrap, reviewer, internal/system, and authenticated caregiver operations; justify every exception.
- [ ] P1.8 Add regression checks that fail when a route or sensitive action is added without a reviewed security classification.
- [ ] P1.9 Add negative HTTP tests for each distinct authorization boundary and positive owner/authorized-caregiver controls.
- [ ] P1.10 Publish the completed method/path/handler/resource/action matrix and record unresolved/blocked rows without treating them as secure.

**Phase 1 exit gate:** No unclassified mounted operation or sensitive data path; each protected operation has a documented boundary and a meaningful negative test.

## Phase 2 — Authentication and session hardening

- [ ] P2.1 Trace all backend and frontend anonymous/session token creation, persistence, transport, refresh, rotation, and revocation paths.
- [ ] P2.2 Design the coordinated migration from browser-readable localStorage bearer credentials to same-origin HttpOnly, Secure, appropriately scoped cookies.
- [ ] P2.3 Implement cookie issuance, expiry, refresh, rotation, logout, and revocation without breaking existing supported clients.
- [ ] P2.4 Implement CSRF protection and strict Origin/Referer validation for cookie-authenticated state-changing requests.
- [ ] P2.5 Prevent refresh replay and concurrent refresh reuse; verify database locking/atomicity under PostgreSQL.
- [ ] P2.6 Review password recovery, recovery-code rotation, password changes, and session invalidation.
- [ ] P2.7 Normalize authentication errors to avoid account/session enumeration.
- [ ] P2.8 Add regression tests for missing, malformed, expired, revoked, replayed, and concurrently refreshed credentials.
- [ ] P2.9 Add browser-level tests proving JavaScript cannot read the session credential and that CSRF/origin controls work.
- [ ] P2.10 Remove legacy browser-token handling only after all supported callers have migrated and compatibility tests pass.

**Phase 2 exit gate:** No unnecessary browser-readable long-lived credential; session lifecycle and CSRF/origin tests pass on supported clients.

## Phase 3 — Operation-level SCAL authorization

- [ ] P3.1 Reconcile the Phase 1 matrix with the existing central SCAL permission catalogue; do not create a parallel policy engine.
- [ ] P3.2 Define the required permission and resource ownership check for every protected action.
- [ ] P3.3 Ensure actor identity and person scope are derived from authenticated server-side state, not trusted request IDs.
- [ ] P3.4 Enforce authorization before reads, writes, side effects, serialization, and response streaming.
- [ ] P3.5 Verify nested/child resource ownership for every caller-supplied identifier.
- [ ] P3.6 Verify document-only grants cannot reach unrelated care, conversation, sharing, or administrative resources.
- [ ] P3.7 Verify primary/member-management authority cannot be obtained through stale or malformed grant flags.
- [ ] P3.8 Verify revocation and permission changes take effect on subsequent requests and concurrent operations.
- [ ] P3.9 Add per-operation negative and positive tests, including cross-person and cross-care-circle identifiers.
- [ ] P3.10 Add static/runtime drift checks so new handlers cannot silently omit SCAL enforcement.

**Phase 3 exit gate:** Every protected action has correct server-derived identity, scope, permission, and resource ownership enforcement with negative tests.

## Phase 4 — PostgreSQL tenant isolation and RLS

- [ ] P4.1 Inventory all person-, caregiver-, conversation-, document-, and care-circle-scoped tables and their foreign-key relationships.
- [ ] P4.2 Identify tables that require RLS and document any intentionally global/system-owned tables.
- [ ] P4.3 Inspect actual migration ownership, runtime DB role grants, table ownership, superuser/BYPASSRLS exposure, and connection configuration.
- [ ] P4.4 Design fail-closed RLS policies for scoped tables using transaction-local trusted identity.
- [ ] P4.5 Implement policies and safe migration/rollback sequencing without applying migrations to production.
- [ ] P4.6 Ensure the ordinary runtime role is not table owner and cannot bypass RLS.
- [ ] P4.7 Ensure connection-pool reuse cannot leak transaction identity across requests or jobs.
- [ ] P4.8 Test ORM and direct SQL reads/writes for cross-person denial and authorized access.
- [ ] P4.9 Test insert/update/delete policy behavior, missing identity, malformed identity, and transaction rollback.
- [ ] P4.10 Verify migration/administrative credentials are separate from ordinary application credentials.

**Phase 4 exit gate:** PostgreSQL integration tests prove cross-tenant isolation under the actual non-owner runtime role; configuration assumptions alone do not count.

## Phase 5 — Documents and AI retrieval isolation

- [ ] P5.1 Inventory document metadata, original bytes, previews, extraction text, analysis IDs, derived files, and storage URL paths.
- [ ] P5.2 Enforce owner/person scope and required document permission on every document read, download, preview, extraction, and analysis operation.
- [ ] P5.3 Verify storage object keys and signed URL issuance cannot bypass application authorization.
- [ ] P5.4 Re-authorize all document and evidence references when building Companion/AI context.
- [ ] P5.5 Ensure conversation history, LCR context, summaries, embeddings, caches, and retrieved references remain person-scoped.
- [ ] P5.6 Ensure model/provider output cannot expand identity scope or grant access.
- [ ] P5.7 Add cross-person tests for document bytes, extraction text, analysis IDs, conversation IDs, and AI retrieval references.
- [ ] P5.8 Add correction, withdrawal, revocation, and stale-source tests for previously indexed/retrieved content.
- [ ] P5.9 Verify prompts, logs, traces, and provider payloads do not contain unauthorized care data.
- [ ] P5.10 Verify authorized owner/caregiver workflows still work after isolation controls.

**Phase 5 exit gate:** No unauthorized document or AI-context disclosure across person, caregiver, conversation, or derived-resource boundaries.

## Phase 6 — Background jobs and internal service boundaries

- [ ] P6.1 Inventory every worker, scheduler, retry queue, maintenance loop, and internal service entry point.
- [ ] P6.2 Classify each job as actor-initiated or system-initiated and define its narrowly scoped authority.
- [ ] P6.3 Persist and validate initiating actor, person scope, and permitted operation for actor-initiated jobs.
- [ ] P6.4 Prevent job payloads from selecting arbitrary person/resource scope without trusted validation.
- [ ] P6.5 Revalidate membership, permission, and resource state at execution time where required.
- [ ] P6.6 Ensure retries and dead-letter recovery preserve scope and cannot widen authority.
- [ ] P6.7 Add cross-person, revoked-membership, forged-payload, and stale-job tests.
- [ ] P6.8 Verify internal endpoints and service credentials cannot be reached or forged by ordinary clients.

**Phase 6 exit gate:** Every asynchronous path has an explicit, validated authority model and negative tests.

## Phase 7 — Audit integrity and security observability

- [ ] P7.1 Define required audit events for authentication, session lifecycle, denials, membership changes, document access, exports, and AI retrieval.
- [ ] P7.2 Ensure audit events identify actor, person scope, action, resource, decision, timestamp, and correlation ID.
- [ ] P7.3 Ensure audit records exclude passwords, bearer credentials, recovery codes, and unnecessary care content.
- [ ] P7.4 Verify audit writes are transactionally aligned with protected operations where required.
- [ ] P7.5 Verify mandatory audit failure fails closed for sensitive operations.
- [ ] P7.6 Verify append-only protections and restrict audit reads to authorized roles.
- [ ] P7.7 Add tests for audit completeness, tamper resistance, redaction, and unauthorized audit access.

**Phase 7 exit gate:** Sensitive access decisions are attributable, durable, appropriately redacted, and access-controlled.

## Phase 8 — Adversarial verification and release evidence

- [ ] P8.1 Build a consolidated adversarial test matrix from Phases 1–7.
- [ ] P8.2 Test IDOR/BOLA, cross-person access, privilege escalation, revoked sessions, refresh replay, CSRF, and origin bypass.
- [ ] P8.3 Test RLS bypass attempts, pooled-connection identity leakage, direct SQL, and worker identity confusion.
- [ ] P8.4 Test document, AI retrieval, export, appointment, handoff, and reviewer isolation.
- [ ] P8.5 Run focused unit and integration tests, then the relevant full backend suite.
- [ ] P8.6 Run PostgreSQL-backed tests against an isolated test database and the intended non-owner role.
- [ ] P8.7 Review exact-commit CI results; queued, cancelled, skipped, or absent runs are not passes.
- [ ] P8.8 Record residual risks, blocked controls, test evidence, and exact commit SHAs.
- [ ] P8.9 Confirm no production deployment or production data mutation occurred.

**Phase 8 exit gate:** All required security tests pass on the exact reviewed commit, all residual risks are explicit, and no unverified control is represented as complete.


## Phase 1 execution update — 2026-12-20

Implementation committed directly to `main`:

- `92a3a3933d57d13fed0df96906bee08bde21f4dd` — extended the existing runtime route exporter with conservative HTTP operation classes and explicit resource-family labels.
- `b48661feea4462a04571442a11ab6b4eb5aa4059` — added regression tests requiring each exported route to carry operation classification and an authorization-review record that remains explicitly unverified.
- `e9666015e920174cd219f394cc4e6e79cd3519c2` — expanded resource-family classification for security operations, person identity, learning/feedback, audit/transparency, and sharing.
- `596046a96169a8dc3801f0b2ae207def15bb4580` — added tests for sensitive resource-family classification.

**What this increment now emits:** each runtime route-method entry carries an HTTP operation class (`read`, `create_or_command`, `replace_or_command`, `update_or_command`, or `delete`), a conservative resource-family label, and an authorization-review object containing detected permission helper names, literal permissions, dynamic permission arguments, and an unconditional `manual_review_required=true` / `verified_authorized=false` boundary.

**Important limitation:** HTTP verbs do not establish the handler's real business action. A POST may be a command, upload, review, or share operation. Resource-family labels do not prove row ownership or required permission. These fields are discovery aids only; every route remains unverified until handler/resource review and negative tests establish the boundary.

**Verification:** Source and test additions were re-fetched from `main`. Exact-HEAD GitHub Actions runs were subsequently found for `596046a96169a8dc3801f0b2ae207def15bb4580`: Backend validation run `50613742879`, PostgreSQL migration validation `50613742863`, Backend tests — main validation `50613742873`, Document lifecycle PostgreSQL integration `50613742932`, and Backup and recovery verification `50613742906`. All were **queued** at the last observation, not passing. Therefore no Phase 1 checkbox has been marked complete. The next gate is execution of `test_registered_route_inventory.py` and the existing authorization-perimeter/security-inventory suites, followed by review of the generated runtime JSON/Markdown artifact.


### Phase 1 implementation increment — 2026-12-20 (continued)

Additional direct-to-main commits:

- `e3cf17c4f8c4de26b7a1d5419439cb3406090848` — added a machine-readable authentication perimeter class to every exported route-method row. Classes distinguish public health probes, legacy handler bearer checks, CI workflow credentials, privacy reviewer credentials, explicit public allowlist entries, anonymous-session bootstrap, share-token bootstrap/read, global bearer middleware, and unresolved legacy/non-API boundaries. Narrow exception reasons are recorded separately. Every row still requires operation-level authorization review.
- `ff69a4cf3755b2393f861fcd360f4807aa965fa9` — added regression tests requiring an explicit perimeter class for every registered operation and requiring documented reasons for all exceptional boundaries.
- `c9c959cdff74173438214f724cf5779c135439b0` — added action-candidate extraction for read/create/update/delete plus share, export, binary-content, upload, review/approval, and command/transition indicators from HTTP method, route path, and OpenAPI operation metadata. Every candidate is explicitly unverified and requires handler review.
- `d9ada622deaa2b92bace2bbeaf762288a244a054` — added focused tests for share, export, and binary-content candidate detection and the unverified boundary.
- `8ee641146a3ddab5974e534ec1df27b015b876bc` — changed the backend main-validation workflow to generate and retain JSON and Markdown runtime route inventory artifacts for 90 days, including on failed test runs.

**Verification status:** The exact-HEAD push runs observed for `8ee641146a3ddab5974e534ec1df27b015b876bc` are queued: Backend tests — main validation `50613966336`, PostgreSQL migration validation `50613966398`, Document lifecycle PostgreSQL integration `50613966316`, and Backend validation `50613966319`. No passing result or generated artifact has been observed yet. The earlier five runs on `596046a96169a8dc3801f0b2ae207def15bb4580` also remained queued at last poll. No Phase 1 checkbox is checked.

**Known gap remains:** Action candidates are not yet handler-level action truth. They do not prove every object read/write, streaming response, indirect disclosure, person ownership, SCAL permission, or negative HTTP behavior. The runtime inventory artifact and CI result must be inspected before Phase 1 can exit.

## Execution log

| Date | Main commit | Tasks changed | Verification evidence | Status |
|---|---|---|---|---|
| 2026-12-20 | `4d06bedc0124f5eb75099b1285e334d1c4f45aba` | Created eight-phase execution tracker | Tracker committed to main | Tracking only |\n| 2026-12-20 | `596046a96169a8dc3801f0b2ae207def15bb4580` | Added route operation/resource-family metadata and regression tests | Source/test files re-fetched; exact-SHA workflow run not returned; tests not verified | Phase 1 in progress |

## Current status

**No task in this tracker is marked complete yet.** Existing controls and prior commits are evidence to inspect and reuse, not newly completed work in this execution. Phase 1 is the active phase. All unchecked items remain open until implementation and verification evidence are recorded here.


## Additional implementation log — 2027-01-02

### Browser-session cookie boundary regression coverage

- Commit: `7196c9607dd3ab829478ac6711bf76fa6b26f500` — `test: cover HttpOnly session cookie origin boundary`.
- Added `backend/tests/test_session_cookie_security.py` with focused checks for trusted-origin mutation requests, hostile/missing Origin rejection, cross-site Fetch Metadata rejection, safe-read compatibility, bearer-vs-cookie sentinel handling, and missing-credential challenge behavior.
- This is regression coverage for the existing HttpOnly cookie/CSRF boundary; it does not claim that the broader authentication or authorization programme is complete.
- Verification: the commit status endpoint currently reports successful Railway service contexts, but no pytest/GitHub Actions test result for this new test file has been observed. Treat the tests as committed but unverified until the exact-main backend test workflow reports success.
- No deployment was requested or performed. Work remains on `main` only.


### Login account-enumeration timing mitigation — 2027-01-02

- `916433414aef4811be93b968d3f390efcf1e9e46` — login now runs PBKDF2 verification for unknown email addresses using a process-local, randomly salted dummy hash with the same configured 600,000 iterations. The generic 401 response was already present; the missing work was avoiding the much faster unknown-account branch.
- `afef8295268e95ec2b398b368a416984a860815b` — added a regression test asserting that an unknown-email login invokes the password verifier with the dummy PBKDF2 hash and returns the same generic credential error.
- Follow-up cleanup: `refactor: initialize dummy password hash after hasher definition` removes an unnecessary temporary initialization; the effective runtime behavior is unchanged.
- Security scope: this mitigates the obvious unknown-email versus wrong-password PBKDF2 timing gap. It does not eliminate all timing side channels, distributed brute-force risk, or concurrency weaknesses in the existing database-backed attempt counter.
- Verification: no test result has yet been observed for the exact current `main` head. The regression test is committed but not marked passed. Existing queued quality-engine/Railway status contexts are not substitutes for the backend pytest result.
- No production database writes or deployment were performed.


### Login/recovery throttle serialization increment — 2027-01-02

- `30d5332cfe9f7eedb1ecb0ab97e973f6b54be1db` — login and recovery now initialize throttle buckets through dialect-supported PostgreSQL/SQLite `INSERT ... ON CONFLICT DO NOTHING`, then load the bucket with `SELECT FOR UPDATE`. This closes the existing-row lost-update race for concurrent attempts on PostgreSQL and the unique-key first-creation race. The lock remains held through the decision and counter update in the request transaction.
- `df88087d568d8272d5aca7b68aecf6aa94583b1d` — added a regression test for idempotent bucket initialization and preservation of an existing attempt count.
- Scope limitation: SQLite ignores row-level `FOR UPDATE`; the new test verifies initialization semantics only, not concurrent serialization. A PostgreSQL concurrency test with multiple independent connections is still required. The non-PostgreSQL/non-SQLite fallback does not provide equivalent first-insert race handling and is not the supported production path.
- Verification: implementation and test are committed to `main`; no pytest or exact-HEAD CI pass is claimed until observed.
- No production database writes or deployment were performed.


### PostgreSQL refresh-race regression — 2027-01-02

- `973f3e3f5e409ec786009bc24508945a07015935` — added a real-PostgreSQL integration test that starts two independent HTTP clients at a barrier and submits the same session bearer to refresh concurrently. It requires exactly one 200 response and one 401, verifies the old bearer is rejected, verifies the winning rotated bearer still reads only its original care record, and checks the persisted token digest.
- `7e0ac49bdef8946a0777bbe4efd2ba92013036cc` — tightened the test to use the established evidence route and explicit SHA-256 verification.
- `54de85beedb09128dca346a1392bc0a4e2b57b4f` — wired this test into the Consent PostgreSQL persistence workflow. The workflow runs against its local disposable PostgreSQL service; it does not target production.
- Verification state: committed to `main`; the workflow result for the exact resulting HEAD must be observed before claiming a pass. This adds concurrency proof to CI but does not yet establish PostgreSQL row-level security or the complete route/resource authorization matrix.


### PostgreSQL concurrency hardening follow-up — 2027-01-02

- `67c1630ea59d422834a73201fc4c39ce66e31ed8` — adds an eight-connection PostgreSQL regression requiring concurrent failed-login increments on one throttle key to persist without lost updates. `b6657cec80779901aae078d6d09b5110306040c8` adds it to the disposable PostgreSQL workflow.
- `48180d0d0b658b680eb822862b0a9beba4b90804` — recovery-code rotation and redemption now lock the caregiver-account row before changing recovery-code state. Both operations share this serialization point, preventing concurrent rotations from leaving multiple unused codes and preventing rotation from racing with redemption.
- `a704d5cd36bae8a781aa7f077e05c9cf79c5e0c9` — adds a PostgreSQL two-client concurrent-rotation regression requiring exactly one unused recovery code after both requests complete.
- `344e7b8803edd32264c6555186fdefc4d208c607` — wires both concurrency regressions into the PostgreSQL workflow.
- Verification: associated GitHub Actions runs were queued at the time of inspection. No pass is claimed until the PostgreSQL job completes successfully. These increments do not close the wider authentication, session, or resource-authorization phases.


### Handoff revocation/read serialization — 2027-01-02

- `817abd5417aa131f754c2969849deadfbc307b3d` — recipient handoff read, summary read, accept, acknowledgement, and sender revocation now acquire a row-level lock on the same `HandoffRecord` before authorizing or changing lifecycle state. This establishes a shared serialization point so acceptance/read operations cannot race past a concurrent revocation check.
- `17cc3893a5be86f381ec7bc94cdbad8075d87fa0` — expanded the PostgreSQL handoff integration flow with two independent HTTP clients racing a recipient summary read against sender revocation. The read must linearize as allowed-before-revocation or denied-after-revocation; revocation must succeed and all subsequent summary reads must be denied.
- The PostgreSQL document lifecycle integration workflow already runs `backend/tests/test_handoff_postgres_integration.py`; the change therefore enters that existing PostgreSQL gate without creating a parallel or SQLite-only substitute.
- Verification: the exact-HEAD PostgreSQL document lifecycle, migration, backend test, backup/recovery, security scan, and backend validation runs were queued at inspection. No passing result is claimed.


### PostgreSQL tenant-identity bootstrap boundary — 2027-01-02

- `a25057a75d5ef42e63cd81b91a16f377c2b25df8` — clears the temporary `app.current_session_token_hash` after an unknown, expired, or revoked bearer fails session lookup.
- `19827231275420300fc978266b504bc7fbfa15a9` — changed PostgreSQL request binding so neither bearer sessions nor upload-capability sessions receive `app.current_person_id` / `app.current_caregiver_id` until both the parent anonymous session and active caregiver membership have been validated. Failed, expired, revoked, mismatched, or membership-less authentication leaves the request marked as bound but with no tenant identity; this prevents a later helper from substituting caller-supplied IDs.
- `30bba5457784b9db3e20414773ceb4590b32d8ba` — added a PostgreSQL regression for rejected bearer context cleanup.
- `3ba7f9d66056be356ee566e39e6f6eac9ef82872` — added PostgreSQL coverage for both bearer and upload-capability authentication when the parent session exists but caregiver membership is revoked; neither path may establish tenant RLS identity.
- Verification: the exact-HEAD PostgreSQL migration workflow must complete before this boundary is considered verified. No production database access was used.


- `e0a444bb00d85899919cb85da3630bed59e7e62f` — request identity binding now locks the validated session and active caregiver grant for the transaction lifetime, preventing membership/session revocation from racing an already-authorized request.
- `554446581d384ee9fe9e942b4e1dde2668b056e5` — aligned the lock acquisition order with the membership revocation path (`CaregiverAccessGrant` before `AnonymousSession`). The first untrusted session lookup is non-locking; after the grant lock is acquired, the session is revalidated under lock. This avoids the grant→session versus session→grant deadlock while preserving fail-closed revalidation.


### Transaction-boundary authorization revalidation — 2027-01-02

- `9ddef9b9dca517dce1c8333dcf094bab6761c1fa` — the PostgreSQL `Session.after_begin` hook no longer blindly restores request tenant IDs after commit/rollback. For request-bound sessions it rechecks the active caregiver grant and the exact parent anonymous session on every new transaction, acquiring locks in grant-then-session order. If either is no longer valid, it removes the in-memory identity and leaves the transaction unscoped. Non-request-bound worker sessions retain their explicit service authorization path.
- `8f2fd681e6e6e1c34c92391330e13475c31c9a88` — adds a PostgreSQL regression: authenticate a request, commit its first transaction, revoke its membership from a second connection, then prove the first SQLAlchemy session cannot restore tenant GUCs when it starts another transaction.
- This closes a transaction-boundary gap in the earlier RLS implementation: transaction-local GUCs correctly reset at commit, but the previous hook could have reinstalled stale identity without revalidating revocation.
- Verification remains pending the exact-main PostgreSQL migration workflow. No test pass is claimed.


- `0d2d18aedfd4bf47eff600877aef081c565dfa58` — the v1 session-scope helper now revalidates and locks the anonymous session after SCAL has locked the caregiver grant, using the same grant → session order as membership revocation. It also records the verified session ID in the SQLAlchemy request scope.
- `a0075b8f8e32fdf346626d31d26ba76a44fb9116` — transaction-local `app.current_session_id` is now restored alongside person/caregiver identity and cleared whenever request identity fails revalidation.
- `7eb08f7bb674956a118c53feb5755e2b05761b74` — expanded the PostgreSQL transaction-boundary regression to assert all three identity GUCs (person, caregiver, session) are restored for a valid request and all cleared after membership revocation.

### Failed-authentication cleanup and worker transaction revalidation — 2027-01-02

- `2911a33254752d63ca55e1f8e5066ec22fedae3a` — failed bearer/upload-capability request binding now clears `app.current_session_id` in addition to person, caregiver, and token-hash context. This closes a stale-session-GUC cleanup omission in the fail-closed bootstrap path.
- `e276045aad8ec2cb50cb8859e6c6415894d040d8` — expanded PostgreSQL regressions so invalid bearer and revoked-membership bearer/upload-capability paths assert that all four transaction-local identity settings are empty.
- `054589d4acdfa5398782c62f438def5f3d18d298` — non-HTTP worker sessions now revalidate their active caregiver grant before the `Session.after_begin` hook restores tenant GUCs after a transaction boundary. A missing/revoked grant clears the in-memory scope and all tenant/session GUCs.
- `507eec81c10067f682606271d204f14e75427c1d` — adds a PostgreSQL regression that establishes worker scope, commits, revokes membership from a second connection, and verifies the worker cannot restore tenant context in its next transaction.
- Verification: exact-main backend, PostgreSQL migration, security, document lifecycle, backup/recovery, and backend validation workflows were queued at the latest inspection. No pass is claimed. Worker identity remains service-authorized rather than bearer-session-bound; each job must continue to revalidate the required permission before sensitive reads/writes.
- No production database writes or deployment were performed.

### SCAL regression alignment — 2027-01-02

- `a2b7cdfb37e018fe847c7ca18fa8c5a797c8c548` — updated the request-binder unit tests for the current locked validation contract: a valid bearer must retain the exact parent anonymous-session ID; a revoked/missing grant must leave no tenant identity; upload-capability tests must supply and validate the parent session ID.
- `7efa660b039c4b23eff082a417b8a2bdd7ba1dfd` — expanded the transaction identity listener unit test to assert grant-first/session-second row locks and the complete four-setting transaction-local context.
- These are test-contract corrections, not evidence of passing tests. Exact-HEAD backend and PostgreSQL workflows remain queued at the latest inspection.
