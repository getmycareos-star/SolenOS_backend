# Constitutional Test Coverage

**Baseline date:** 2026-12-03  
**Baseline backend SHA:** `e5e9ead6bec149184197e6241cc04165e7308ddf`  
**Baseline frontend SHA:** `a6df34c79dbf805560732a76c3bd7ea489f34bdd`  
**Status:** Inventory and required test contract; not a passing test report.


## 1. Test evidence rules

- Tests must assert the prohibited outcome cannot occur, not merely that a happy-path response is returned.
- Persistence invariants require PostgreSQL tests where production uses PostgreSQL.
- Authorization invariants require negative tests for foreign person/resource identifiers.
- Browser-critical caregiver workflows require browser E2E coverage.
- AI grounding requires deterministic tests plus separately identified live-model tests; synthetic output is not live-model proof.
- A skipped, cancelled, queued, or historical test is not a pass.
- Every result must identify repository, exact SHA, workflow/run, job, conclusion, and relevant test names.
- Test names and file existence are inventory, not evidence that the test passed.

## 2. Existing test anchors found in source

| Risk area | Existing test anchor | What it appears to cover | What remains required |
|---|---|---|---|
| Legacy document extraction authorization | `backend/app/api/document_extract.py::extract_document`; `backend/tests/test_document_extract_authorization.py` | Extraction now revalidates `view_documents` against the active caregiver grant; tests cover an active grant, a revoked grant while the bearer session remains live, and a missing bearer | Exact-current-main execution required; PostgreSQL concurrency/revocation parity and full `/api` route inventory remain outstanding |
| Mounted API authentication perimeter | `backend/tests/test_api_authentication_perimeter.py` | Fails when a newly mounted `/api/*` route falls outside `/api/v1` or an explicitly enumerated legacy boundary; legacy routes are classified by exact HTTP method and path | Exact-current-main execution required; this is a route-drift alarm, not a per-route operation-permission certification; resource/action matrix still required |
| Legacy situation and orientation permissions | `backend/app/main.py::get_situation`; `update_situation_display_name`; `generate_lcr_orientation`; `post_situation`; `backend/tests/test_caregiver_access_transitions.py::test_legacy_situation_and_orientation_routes_enforce_operation_permissions` | Enforces `view_lcr` for situation hydration/orientation, `correct_records` for display-name mutation, and `add_evidence` for situation capture (`view_lcr` for pause-only action); HTTP regression covers a full-record grant restricted to `view_documents` | Exact-current-main execution required; extend route/action matrix to every mounted operation and verify PostgreSQL revocation serialization |
| Revoked-session resource access | `backend/tests/test_caregiver_access_transitions.py::test_revoking_member_revokes_existing_sessions_and_blocks_future_requests` | Extends the actual HTTP revocation journey: after a caregiver has had document access, revocation must deny evidence listing, original-document download, and Companion messaging using the old bearer token | Exact-current-main test execution required; this test module currently uses its configured lightweight test database, so PostgreSQL revocation/concurrency parity remains separately required |
| Unified LCR retrieval | `backend/tests/test_unified_lcr_retrieval.py` | Historical assertions, corrections and superseded/rejected state handling | Exact-current-main run; source-family completeness; partial retrieval and as-of reconstruction |
| Central assertion provenance | `backend/tests/test_assertion_evidence_scope.py`; `backend/tests/test_unified_care_spine_capture.py::test_postgres_assertion_creation_rejects_cross_person_companion_source_lineage` | Rejects foreign Companion message/session/proposal lineage, misbound proposal creator/source lineage, deleted evidence, and event evidence omission/mismatch; includes valid same-person and appointment-proposal evidence cases | Exact-current-main PostgreSQL workflow must execute and pass; broaden to every direct ORM/Core assertion writer and full HTTP review journeys |
| Messy care/PostgreSQL | `backend/tests/test_messy_care_1000_api_postgres.py` | PostgreSQL-backed care lifecycle, withdrawal/correction and scoped assertions | Exact-current-main run; concurrency, retry and broad source adapter coverage |
| Document lifecycle and deleted-source retrieval | `backend/tests/test_document_lifecycle.py`; `backend/tests/test_unified_lcr_retrieval.py::test_postgres_lcr_keeps_failed_and_pending_document_extractions_visible` | LCR retrieval now requires a live, person-scoped source-evidence row before exposing a derived document extraction; regression fixture includes an extraction retained under a different caregiver after source deletion, while preserving visible failed/pending extraction states | Exact-current-main PostgreSQL integration execution required; original binary/object-provider recovery and concurrent delete/review race remain outstanding |
| Handoff draft | `backend/tests/test_handoff_drafts.py` | Source status and preparation contract | Current PostgreSQL run; approval freshness and share-time recipient authorization |
| Handoff PostgreSQL integration | `backend/tests/test_handoff_postgres_integration.py` | Persisted source references and person-scoped preparation | Exact current SHA; source correction after approval; recipient revocation at share |
| Companion response contract | `backend/tests/test_companion_response_contract.py` | Typed source references and freshness metadata | Claim-level semantic validation and live Qwen scenarios |
| Privacy delivery | `backend/tests/test_privacy_delivery.py` | Privacy and handoff-related validation paths | Full route/resource/action negative matrix and complete deletion lifecycle |
| Frontend critical care journeys | `e2e/critical-care-journeys.mjs` | Browser workflows including denied-camera recovery and document capture | Fix camera denial simulation and rerun exact frontend SHA |
| Frontend integration contract | GitHub workflow: integration contract audit | Frontend/backend contract compatibility | Exact run result plus actual backend/browser workflows |
| PostgreSQL migrations | `.github/workflows/postgres-migration-validation.yml` | Migration validation on PostgreSQL | Exact current-main run; production schema parity and restore evidence |

This inventory is a starting map. It must be expanded from the complete route inventory and all relevant test modules.

## 3. Required negative-test suites

### A. Identity and authorization
- For each person-scoped endpoint: unauthenticated, wrong person, wrong caregiver, revoked grant, foreign child ID, foreign evidence ID, foreign document ID, foreign appointment ID.
- Exercise reads, writes, list/detail, download/preview, export, correction, delete, review, share and AI context retrieval.
- Verify denied responses do not reveal whether another person's resource exists.
- Verify no partial mutation on denial.

### B. Evidence and LCR integrity
- Missing source provenance.
- Foreign or deleted source reference.
- Invalid epistemic status and illegal state transition.
- AI proposal attempting direct promotion.
- Rejected/withdrawn/superseded evidence in current-care projection.
- Correction and withdrawal preserve original history.
- Conflicting reports remain unresolved without authorized resolution.
- Late-arriving event preserves event time and recorded time.
- Idempotent retry and concurrent duplicate ingestion.
- Database failure between source, review, reconciliation and revision writes.

### C. Companion grounding
- Nonexistent medication, diagnosis, event, date, dose and person.
- Exact source quote and mismatched quote.
- Paraphrase that changes severity, certainty, subject or time.
- Aggregate count with duplicate/overlapping source reports.
- Contradictory and stale sources.
- Corrected/withdrawn source.
- Partial historical retrieval.
- Prompt injection in source documents and user-provided text.
- Qwen timeout, unavailable provider, malformed output, failed repair and fallback.
- No LCR write from generated answer.

### D. Documents
- Multi-page complete extraction and missing page.
- OCR low-confidence, unreadable and ambiguous content.
- Source page and quote mismatch.
- Original binary unavailable while extracted text exists.
- Worker restart, duplicate retry and concurrent review.
- Rejected candidate never enters accepted LCR.
- Foreign person document ID denied.

### E. Appointments and handoffs
- Unknown, ambiguous and foreign source IDs.
- Stale/withdrawn/corrected source after draft generation.
- Approval revision mismatch.
- Duplicate/missing source refs.
- Semantic grounding marked unknown where only existence validation occurred.
- Recipient access revoked between draft and share.
- Delivery failure and retry do not report false completion.

### F. Persistence, recovery and caregiver UX
- Database outage before commit.
- Timeout after commit and idempotent retry.
- Worker crash after source save.
- Browser refresh/restart and returning caregiver.
- Failed retrieval is not rendered as an empty/normal LCR.
- Optional details omitted; incomplete observation saved.
- No AI runtime: Daily Care source capture remains available.
- Denied camera permission: explicit recoverable error and alternate upload path.

## 4. Exact-main CI baseline observed

### Backend SHA `e5e9ead6bec149184197e6241cc04165e7308ddf`

At capture, push workflows were not complete:
- Main backend tests: queued.
- Backend validation: pending.
- PostgreSQL migration validation: in progress.
- Document lifecycle PostgreSQL integration: in progress.
- Backup and recovery verification: in progress.
- Messy-care benchmark: pending.

Do not mark these as pass until their exact run and job conclusions are inspected.

### Frontend SHA `a6df34c79dbf805560732a76c3bd7ea489f34bdd`

Observed:
- Frontend main validation: success.
- Frontend checks: success.
- Netlify preview verification (publishing disabled): success.
- Frontend/backend integration contract audit: success.
- Open Loop UI E2E: success.
- Critical care journeys: failure.
- Frontend runtime main validation: failure.

The critical journey failure was at the denied-camera path: the test waited for a camera/permission alert that did not appear within 20 seconds. The failure must be investigated at the browser permission simulation and actual user-facing error path. Do not delete or weaken the assertion.

## 5. Coverage states

A test suite is:
- **Present:** source test exists.
- **Executed:** a run on the exact SHA completed.
- **Passed:** exact run concluded success.
- **Adequate:** tests the relevant enforcement boundary and negative/failure conditions.
- **Certified:** adequate exact-SHA evidence exists across the required test layers.

These states must not be conflated. A green test suite can still be inadequate.

## 6. Required continuous gate

The constitutional gate must fail if:
1. A critical rule has no enforcement owner.
2. A critical rule has no negative/failure test.
3. A required test is skipped, deselected or removed without an approved replacement.
4. The compliance register marks a rule Verified without exact-SHA evidence.
5. A test is mapped to a stale SHA or missing run.
6. A test failure is suppressed or converted into a warning without an approved risk decision.

The first automation should validate the register's structure and evidence references. It must not infer that application behavior is correct from a mapping file.
