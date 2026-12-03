# Constitutional Release Report

**Report type:** Initial baseline / no certification  
**Captured:** 2026-12-03 UTC  
**Backend source SHA:** `e5e9ead6bec149184197e6241cc04165e7308ddf`  
**Frontend source SHA:** `a6df34c79dbf805560732a76c3bd7ea489f34bdd`  
**Deployment:** Not authorized by this work.

## Executive result

**NOT CERTIFIED.** SolenOS contains substantial constitutional specifications and real enforcement mechanisms, but the current evidence does not establish complete constitutional compliance.

### Evidence observed

Backend exact-SHA push workflows at initial capture:
- Backend main test suite: queued.
- Backend validation: pending.
- PostgreSQL migration validation: in progress.
- Document lifecycle PostgreSQL integration: in progress.
- Backup/recovery verification: in progress.
- Messy-care benchmark: pending.

Frontend exact-SHA push workflows:
- Frontend main validation: success.
- Frontend checks: success.
- Netlify preview verification with publishing disabled: success.
- Frontend/backend integration contract audit: success.
- Open Loop UI E2E: success.
- Critical care journeys: failure.
- Frontend runtime validation: failure.

The critical journey failure occurred in the denied-camera recovery scenario. The test configured browser permission through a Chromium DevTools permission descriptor, clicked “Scan pages”, and timed out waiting for a camera/permission alert. The failure may be in the permission simulation or the application behavior; it must be resolved by a deterministic browser API denial test while retaining the user-visible recovery assertion.

## Confirmed high-risk limitations

1. The evidence-grounded capability ledger still classifies its broad capability groups as partial or unverified. In particular, arbitrary semantic entailment, full source-family corroboration, dependency-wide invalidation, and complete historical LCR reconstruction are not established.
2. The privacy audit records browser bearer credentials in localStorage as an XSS/session-theft risk; a server-mediated HttpOnly Secure SameSite session design is not established.
3. The retention/deletion policy leaves core care records, source documents, conversations, provider stores, logs and backups blocked or not approved. Complete erasure and a universal retention promise are not established.
4. Person-scoped endpoint authorization does not yet have a complete maintained route/resource/action negative test matrix.
5. PostgreSQL test success, even when achieved, does not prove production object storage, backup restoration, worker lifecycle, secret configuration or deployed schema parity.
6. Handoff source existence/scope validation is not equivalent to semantic grounding of every generated statement.
7. Historical state reconstruction explicitly reports partial revision coverage.

## Work performed in this programme

- Added `docs/governance/CONSTITUTIONAL_COMPLIANCE_REGISTER.md`.
- Added `docs/governance/CONSTITUTIONAL_ENFORCEMENT_MATRIX.md`.
- Added `docs/governance/CONSTITUTIONAL_TEST_COVERAGE.md`.
- Updated the frontend critical-care E2E camera-denial simulation to reject `getUserMedia` deterministically at the browser API boundary, preserving the expected caregiver-visible error assertion. This is a test correction, not yet a verified pass.
- Strengthened the shared `create_assertion` domain service to resolve Companion source message/session IDs within the assertion's person scope.
- Added validation that a Companion proposal, its creator, original message/session, event references and evidence references all belong to the same care record before an assertion is flushed.
- Required assertions to preserve evidence already linked to a source event and rejected caregiver-deleted evidence as support for a new assertion.
- Added a proposal-bound evidence check for appointment outcome proposals, preserving their existing workflow where reviewed appointment evidence is created during acceptance.
- Added SQLite-focused negative tests and a PostgreSQL integration scenario covering cross-person Companion lineage, misbound proposals, valid same-person provenance, event/evidence linkage, deleted evidence and appointment proposal evidence.
- Updated the enforcement matrix and test inventory to name the actual central enforcement code and its test anchors. These are implementation and coverage changes, not a certification.

## Remaining certification gates

- Complete exact-SHA backend tests, PostgreSQL migration, document lifecycle and backup/recovery workflows; inspect job-level failures.
- Run the updated frontend critical-care browser journey and frontend runtime workflow on the exact new frontend SHA.
- Maintain a route/resource/action authorization inventory and negative test matrix.
- Implement the missing P0 enforcement controls identified in the register and matrix.
- Establish automated constitutional non-regression checks.
- Obtain explicit approval before any production deployment. No deployment is authorized by this report.

## Release decision

Do not describe SolenOS as constitutionally certified or all 100 working rules as implemented. Continue main-only implementation and verification. A release decision must be based on a new report that records exact backend/frontend SHAs and successful, adequate tests for each critical rule.
