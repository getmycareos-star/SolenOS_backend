# SolenOS Authentication & Authorization Hardening — Execution Tracker

**Repository:** `getmycareos-star/SolenOS_backend`  
**Target branch:** `main` only  
**Initial baseline HEAD:** `df4ba5de1e0abaeffff14ae0f1f1e300d82a0283`  
**Latest tracker HEAD:** `8ee641146a3ddab5974e534ec1df27b015b876bc`  
**Latest inventory/test HEAD:** `596046a96169a8dc3801f0b2ae207def15bb4580`  
**Started:** 2026-12-20  
**Deployment:** Not authorized.  
**Rule:** A checkbox is checked only after the implementation is committed to `main` and its stated verification evidence has been observed. Static source markers, documentation, queued workflows, and unexecuted tests do not count as passing verification.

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
