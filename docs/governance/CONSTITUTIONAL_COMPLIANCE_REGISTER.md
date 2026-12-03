# Constitutional Compliance Register

**Status:** Baseline established; compliance certification not granted  
**Baseline captured:** 2026-12-03 UTC  
**Branch policy:** Backend and frontend changes target their existing `main` branches only.  
**Backend baseline:** `e5e9ead6bec149184197e6241cc04165e7308ddf`  
**Frontend baseline:** `a6df34c79dbf805560732a76c3bd7ea489f34bdd`  
**Authority:** `docs/SOLENOS_MASTER_VALUES.md`, Companion behavioral constitution, approved domain contracts, and applicable law/security obligations.

## 1. Purpose and evidence standard

This register maps constitutional obligations to the existing SolenOS implementation and the evidence required to claim compliance. It is deliberately conservative.

A rule is **Verified** only when:
1. The responsible enforcement boundary is identified in current source.
2. A negative or adversarial test demonstrates prohibited behavior is rejected or safely handled.
3. Relevant persistence/integration tests pass against PostgreSQL where persistence is involved.
4. Relevant workflow tests pass at the actual user-facing boundary.
5. The evidence is tied to the exact commit under assessment.

A named service, prompt instruction, schema field, unit test, historical CI run, successful Railway status, or green unrelated workflow is not sufficient on its own.

### Status vocabulary

| Status | Meaning |
|---|---|
| Verified | Current implementation and appropriate enforcement tests pass at the required boundaries on the exact assessed SHA. |
| Implemented | Concrete enforcement code exists, but required current-main proof is incomplete. |
| Partial | Some paths or behaviors are enforced; material paths or semantics remain uncovered. |
| Documentation-only | A policy is specified but no adequate enforceable implementation was established. |
| Missing | No meaningful implementation was found in the inspected source. |
| Not applicable | The rule does not apply to the named component; rationale is recorded. |
| Blocked | A real policy, legal, provider, operational, or authority decision prevents completion. |

**Do not convert historical test evidence into current-main verification.** Historical evidence is useful context only.

## 2. Exact baseline and CI evidence

### Backend

- Repository: [SolenOS_backend](https://github.com/getmycareos-star/SolenOS_backend)
- Branch: `main`
- SHA: `e5e9ead6bec149184197e6241cc04165e7308ddf`
- Commit: [Prevent significance engine from inferring change from unknown baselines](https://github.com/getmycareos-star/SolenOS_backend/commit/e5e9ead6bec149184197e6241cc04165e7308ddf)
- GitHub push workflows observed at capture time:
  - Backend tests — main validation: queued.
  - Backend validation: pending.
  - PostgreSQL migration validation: in progress.
  - Document lifecycle PostgreSQL integration: in progress.
  - Backup and recovery verification: in progress.
  - On-demand messy-care benchmark: pending.
- Combined commit status included the pending backend main-validation check. Railway deployment statuses were green but are not evidence of constitutional compliance or permission to deploy.

### Frontend

- Repository: [SolenOS-landing](https://github.com/getmycareos-star/SolenOS-landing)
- Branch: `main`
- SHA: `a6df34c79dbf805560732a76c3bd7ea489f34bdd`
- Frontend main validation, frontend checks, Netlify preview verification with publishing disabled, integration contract audit, and Open Loop UI E2E passed for this SHA.
- Critical care journeys failed. The browser test timed out waiting for the expected camera/permission alert in `e2e/critical-care-journeys.mjs`.
- Frontend runtime main validation failed.
- Two Vercel status contexts failed due to an upgrade/build-rate-limit response. These are not used as a deployment gate; Netlify preview verification is the relevant configured preview workflow.

The baseline is therefore **not release-certified**. Backend workflows were still running at capture time, and the frontend critical journey/runtime failures remain open until a corrected exact-main run passes.

## 3. Canonical source documents inspected

- `docs/SOLENOS_MASTER_VALUES.md` — 40 canonical values and authority order.
- `backend/docs/solenos-companion-identity-constitution.md` — Companion role, LCR authority, truth, temporal integrity, behavioral acceptance contracts.
- `backend/docs/evidence-grounded-intelligence-ledger.md` — capability ledger A–W; explicitly partial in multiple areas.
- `backend/docs/evidence-grounded-capability-matrix.md` — implementation boundaries and release gates.
- `backend/docs/care-information-lifecycle-contract.md` — LCR ownership, screen ownership, source and correction lifecycle.
- `docs/SHARED_CARE_CONTINUITY_EXECUTION_CONTRACT.md` — shared source-to-LCR lifecycle and failure contracts.
- `backend/docs/DATABASE_PERSISTENCE_INVENTORY.md` — persistence evidence and production limitations.
- `docs/DATA_RETENTION_AND_DELETION_POLICY.md` — retention/deletion decisions and blocked data classes.
- `docs/privacy/PRODUCTION_PRIVACY_AUDIT_2026-11-11.md` — privacy implementation boundaries and known risks.

These documents remain authoritative where consistent with the Master Values Registry. This register does not silently supersede them.

## 4. Rule-family mapping

The 100-rule working catalogue is grouped below by the actual enforcement domain. The canonical Master Values Registry V01–V40 remains the policy authority; the 100-item catalogue is a traceability index, not a competing constitution. Individual rule numbers must be split into separate register rows as their concrete code/test mapping is confirmed.

| Working rule range | Domain | Canonical values / contract | Baseline classification | Primary implementation boundary | Required proof / known gap |
|---|---|---|---|---|---|
| 01–10 | Truth, evidence, attribution, uncertainty | V03–V10; Companion §4–5 | Partial | Evidence models, claim provenance, epistemic status, source validation, LCR projection | Full source-family coverage, claim entailment and current-main adversarial tests |
| 11–20 | LCR authority, acceptance, correction, history | V02, V05–V07, V16–V17; Care Information Lifecycle Contract | Implemented / Partial | `care_continuity.py:create_assertion` centralizes source-person checks for events, evidence, Companion messages/sessions/proposals, proposal creators and proposal source lists; `CareAssertion`, `CareStateRevision`, correction and reconciliation services | Direct ORM/Core assertion writers outside this service still require inventory; exact-current-main PostgreSQL and HTTP review-flow proof pending; dependency invalidation and complete historical reconstruction remain partial |
| 21–32 | Companion boundaries and historical reasoning | V03–V12, V18, V28–V29; Companion constitution | Partial | Authorized LCR context, Qwen gateway, claim provenance, deterministic unsupported-answer fallback | Semantic entailment for arbitrary claims remains incomplete; live Qwen acceptance is separate |
| 33–40 | Temporal and longitudinal understanding | V02, V07–V10, V28–V29 | Partial | Unified retrieval, revisions, Delta/situation engines, freshness assessments | Full source-type revision coverage, formal baselines, state-at-time reconstruction and comparable-window proof |
| 41–50 | Caregiver experience and agency | V01, V12, V23–V27 | Implemented / Partial | Frontend workflows, necessity/question selection, persisted preferences and consent | Browser journey failures and caregiver usability evidence; avoid interpreting synthetic tests as usability proof |
| 51–60 | Documents and extraction | V04–V07, V16–V18, V31–V33 | Implemented / Partial | EvidenceUpload, document lifecycle, extraction jobs, page provenance, review/promotion | Exact-current-main PostgreSQL document workflow result pending at baseline; original binary provider parity remains separate |
| 61–70 | Appointments and handoffs | V02, V05–V12, V14, V31–V32 | Implemented / Partial | Appointment preparation, handoff drafts, source allowlists, review and delivery | Semantic grounding is not automatically verified; recipient authorization and all delivery failure cases need proof |
| 71–80 | Privacy, security and ownership | V13–V15, V19–V21, V30 | Partial / Blocked | Bearer-session scope, access grants, privacy request intake/fulfilment handlers, audit records | Complete endpoint negative authorization matrix; localStorage bearer-token XSS risk; retention schedule and deletion completeness blocked |
| 81–90 | Reliability and operational integrity | V16–V18, V32–V37 | Implemented / Partial | PostgreSQL transactions, idempotency, migrations, worker lifecycle, failure-state handling | Current exact-main PostgreSQL, backup/restore, concurrency, worker and production parity evidence |
| 91–100 | Accountability, governance and non-regression | V18, V29, V35–V40 | Partial | Append-only audit records, workflow checks, CI, engineering ledgers | No comprehensive rule-to-test gate yet; exact-SHA report and policy regression gate must be automated |

## 5. Confirmed implementation anchors

These are concrete existing implementation locations found during baseline inspection; they are not blanket verification claims.

| Capability | Existing anchor | Baseline interpretation |
|---|---|---|
| Shared care lifecycle | `backend/docs/SHARED_CARE_CONTINUITY_EXECUTION_CONTRACT.md` | Contract exists; per-adapter completeness still requires tests |
| LCR source and history | `backend/app/services/unified_lcr_retrieval.py`, `backend/app/services/lcr_context.py` | Typed source references and retrieval exist; source-family completeness remains partial |
| Claim provenance | `backend/app/services/claim_provenance.py` | Deterministic bounded validation exists; general semantic entailment is not established |
| Evidence and corrections | `backend/app/models/care_continuity.py`, correction and care-continuity APIs | Versioning, append-only history and corrections exist; dependency-wide invalidation remains incomplete |
| AI audit context | Qwen gateway and inference-path inventory | Bounded source-reference audit context exists; does not prove generated claims are true |
| Documents | `backend/app/api/document_intelligence.py`, document lifecycle services/workers | Review-gated extraction and page provenance exist; storage/provider and end-to-end proof remain scoped |
| Handoffs | `backend/app/api/handoff_drafts.py`, `backend/app/api/handoffs.py` | Source allowlist, approval revision and exact quote/reference validation exist; semantic grounding remains explicitly unverified |
| Persistence | `backend/docs/DATABASE_PERSISTENCE_INVENTORY.md` | Historical PostgreSQL proofs exist for selected workflows; each must be refreshed against current SHA |
| Privacy | `docs/privacy/PRODUCTION_PRIVACY_AUDIT_2026-11-11.md` | Request intake and bounded fulfilment code exist; legal authority, complete erasure and secure browser credential storage remain incomplete |

## 6. P0 blockers and high-risk gaps

1. **Exact-SHA backend CI:** the backend test, validation, PostgreSQL migration, document lifecycle and backup/recovery workflows must finish successfully for the current backend SHA.
2. **Frontend critical journeys:** fix the camera/permission expectation at the actual UI/API boundary and rerun the critical journey suite. Do not merely weaken or delete the assertion.
3. **Authorization coverage:** build a maintained person-scoped endpoint inventory and automated negative tests for every sensitive resource/action, including document and AI retrieval paths.
4. **Browser credential risk:** bearer credentials in localStorage remain exposed to same-origin script execution. Do not claim the session model is XSS-resistant.
5. **Retention/deletion:** the retention policy explicitly leaves core care, source documents, conversations and backups blocked/not approved. Do not promise complete deletion or a universal retention period.
6. **Evidence grounding:** exact source linkage and bounded quote matching are not semantic proof of every generated sentence. Unsupported output must remain withheld or explicitly qualified.
7. **Historical reconstruction:** the system explicitly reports partial revision history; do not claim complete LCR reconstruction at arbitrary historical instants.
8. **Production parity:** CI PostgreSQL and workflow evidence does not establish deployed storage, backups, external processor, worker or secret configuration.

## 7. Change and verification rules

- Update this register only with exact source paths, test names, and exact commit/run evidence.
- Keep implementation status separate from verification status.
- Record failing, cancelled, skipped and not-run tests; never omit them from the report.
- No CI test may be weakened, deleted, skipped, or reclassified merely to make the run green.
- No new policy microservice or parallel LCR is permitted without an explicit architecture decision.
- No production deployment is authorized by this programme.
- Backend and frontend remain separate repositories; record both SHAs for every integrated verification report.
- A passing unit test is insufficient for a rule whose risk requires PostgreSQL, API authorization, browser workflow, live-model, or production evidence.

## 8. Next execution order

1. Complete the current exact-SHA backend workflows and inspect failed job logs.
2. Repair the frontend critical-care journey failure without reducing its safety assertion.
3. Build the person-scoped route/resource inventory and negative authorization matrix.
4. Close the highest-risk P0 evidence/LCR and PostgreSQL gaps.
5. Add automated constitutional register validation and regression gates.
6. Proceed through Companion, document, appointment/handoff and caregiver failure-mode workstreams.
7. Re-run exact-SHA certification; deployment remains a separately approved activity.

**Current conclusion:** SolenOS has substantial constitutional implementation. It is not constitutionally certified. The major remaining issues are incomplete enforcement coverage, incomplete semantic grounding, privacy/retention gaps, and exact-current-main verification.

## 8. Authorization enforcement increment — 2026-12-03

- `require_caregiver_permission` now refreshes the grant from the database and requests a PostgreSQL shared row lock (`FOR SHARE`) while evaluating the operation permission. This prevents a stale SQLAlchemy identity-map copy from being treated as current authorization and serializes the check against a concurrent grant update/revocation for the duration of the request transaction.
- `backend/tests/test_caregiver_access_transitions.py` now covers the documents-only boundary (documents permission does not imply LCR, conversation, or evidence access) and confirms a revoked grant cannot authorize operations, including for a membership administrator.
- Commit sequence: `d39c345fa98281eb172898a47ca0683f79e13ab1` (enforcement), then `6fd8d6a3742fb1fe96fd9018769171864ea7e725` (tests).
- This is a narrow authorization hardening increment, not a complete route/resource/action audit. The exact-SHA PostgreSQL, HTTP negative-path, document-download, and AI-retrieval matrices remain required. Do not certify the programme from this change.
