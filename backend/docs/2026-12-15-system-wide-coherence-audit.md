# SolenOS System-Wide Coherence Audit — 2026-12-15

Status: **Stage 1 — source reconstruction and evidence inventory; not a completed end-to-end certification.**

## Scope and evidence boundary

Repositories inspected on their `main` branches:

- Backend `getmycareos-star/SolenOS_backend`: initial full source baseline `3a606aafd8daf811a614d7ca09bc18a048d7ee44`; subsequent targeted source checks through reviewed backend `main` commit `dbc81d6680946adfce34dadb4b2894598db78f60` (the branch has continued advancing after that reviewed source snapshot).
- Frontend `getmycareos-star/SolenOS-landing`, inspected through frontend `main` commit `518ac9cfc017c6e08e0a6a3190029e15d5f68d8e`.

This stage used GitHub source inspection, current tree/commit metadata, and historical/current GitHub Actions run metadata/logs. It did **not** connect to the production PostgreSQL database, execute the application locally, restart a backend process, exercise a deployed browser session, or invoke live model providers. Therefore, code-path reconstruction is not represented as runtime proof.

The older `docs/UNIFIED_MVP_MAIN_BASELINE.md` is explicitly a 2026-11-09 snapshot and must not be treated as a current certification.

## 0.1 Follow-on implementation — request-to-reconciliation correlation

Backend `main` now exposes the middleware-generated opaque request ID through a `ContextVar` scoped to the active ASGI request. The context is reset in the middleware's `finally` path, so it cannot leak between requests handled by a reused worker.

The shared care-continuity coordinator persists the originating request ID in the append-only execution receipt's existing JSON `source_refs.trace.request_id` field and returns it in the execution result. The trace field is added only after request/idempotency fingerprints are computed. Therefore a retry with a different HTTP request ID still resolves to the original idempotent receipt; trace metadata does not accidentally create a second care execution or change the content fingerprint.

Daily Care's durable background job now carries `originating_request_id` in its existing job context. The worker passes that identifier to the coordinator after model/extraction work completes, preserving the link across the HTTP-to-queue boundary. No care text, identity token, or other sensitive payload is added to request telemetry.

Implementation commits:
- `427a641f` — request correlation context in HTTP middleware.
- `c3f813b6`, `9720abde` — durable receipt trace and explicit async request-ID handoff.
- `2d005e4f`, `f0183d0d` — Daily Care job enqueue/worker propagation.
- `4202923c`, `f5541470`, `1f0b000a` — receipt replay, PostgreSQL persistence, and middleware context tests.

Verification boundary: test code is committed, but the associated GitHub Actions runs were queued at the last inspection. This is not yet a passing test result. The PostgreSQL test is guarded to run only against a disposable PostgreSQL test/benchmark database.
## 1. Actual application entry points and request path

### Frontend

The frontend package is a Next.js application (`next dev`, `next build`, `next start` in `package.json`). The caregiver workspace's active home route is `src/app/workspace/page.tsx`; it renders `LCRCurrentUnderstanding`, `UpcomingAppointmentSummary`, and first-use orientation. It does not mount the older `CareCapture` component.

The current Daily Care route `src/app/workspace/daily-care/page.tsx` selects among:

- `QuickDailyCheckIn`
- `NaturalLanguageDailyUpdate`
- `DailyCarePhotoCapture`
- `StructuredDailyCapture`

The Documents route is `src/app/workspace/documents/page.tsx`, with document intelligence/review handled by `DocumentIntelligenceReview`. Companion is mounted by `src/app/workspace/companion/page.tsx` through `src/components/workflows/AICompanion.tsx`.

Protected browser requests normally pass through `src/api/client.ts`, which obtains a server-issued bearer session, scopes requests to the selected care identity, applies request deadlines, retries eligible reads, and does not automatically replay arbitrary writes. `recordApiWriteOutcome` sends coarse best-effort telemetry without care request bodies.

### Backend

The FastAPI application is assembled in `backend/app/main.py`. It mounts the v1 router and separate router families for identity, access, privacy, learning, uncertainty, changes, caregiver intelligence/adaptation, safety, collaboration/Companion, documents, care delta, care continuity, Person's Voice, reminders/notifications, handoffs, appointments, open loops, capture review, Companion review and CUAF.

The Community router is filtered before inclusion and a middleware boundary rejects `/api/v1/community`; this is a deliberate suspension, not an available product surface.

The ASGI lifespan starts/stops the Qwen background worker (unless disabled by configuration), open-loop maintenance, reminder delivery, correction recovery, privacy-export expiry, and opt-in learning maintenance when its runtime readiness gate passes. The worker definitions exist in code; their production health and queue-drain behavior still require runtime evidence.

## 2. Frontend → API → service → persistence → retrieval map

| Caregiver workflow | Current frontend call | Backend path/owner | Persisted owner | Current assessment |
|---|---|---|---|---|
| Quick check-in | `QuickDailyCheckIn` → durable queue → `POST /api/v1/daily/log` | `api/v1.py:create_structured_daily_log` → `_save_daily_capture_event` | `CareEvent` and linked `Evidence`; quick-check-in payload retained in event detail | Shared canonical Daily Care writer by source inspection; PostgreSQL/restart journey not yet proven here |
| Written Daily Care update | `NaturalLanguageDailyUpdate` → durable queue → `POST /api/v1/daily-care/entries` | `api/v1.py:create_daily_care_entry` → same `_save_daily_capture_event` | `CareEvent` and linked `Evidence`; original note retained as source | Shared canonical Daily Care writer by source inspection; downstream job and retrieval need full E2E proof |
| Structured capture | `StructuredDailyCapture` | `POST /api/v1/daily/log` | Same writer; structured medication/vitals/scales are represented in event detail payload | Connected; typed-record normalization and all consumer use remain partial |
| Photo capture | `DailyCarePhotoCapture` and shared attachment helper | `POST /api/v1/upload` and associated capture workflow | Original `Evidence`/upload; linked event where submitted as a care entry | Upload and event association are separate boundaries; full transaction/partial-failure behavior needs PostgreSQL E2E |
| Documents | Documents page; original upload, durable processing queue, extraction and review | `/api/v1/upload`, document lifecycle/intelligence routers | Original evidence bytes, extraction analyses, processing jobs, review events and governed proposals | Original preservation and review gates exist in source; accepted-claim retrieval/restart journey remains unverified |
| Care Record | `LCRCurrentUnderstanding` | `GET /api/v1/care-continuity/current-care` and related care-continuity reads | Read-only projection over multiple source tables through `build_lcr_context` | Canonical projection boundary exists; it is not one normalized event table |
| Companion | `AICompanion` → `POST /api/v1/conversation/message` | `collaboration.py:companion_message` → `build_unified_lcr_context` → `build_lcr_context` | Conversation session/messages; separately governed AI care proposals | Chat is explicitly not a direct LCR writer; model output and context selection need real provider/E2E evidence |
| Companion-to-record proposal | Companion CUAF interaction and explicit review | `/api/v1/cuaf/*` and Companion review routes | Source-bound pending proposal; reviewed assertion on accepted path | Review boundary exists; rejected/accepted and subsequent retrieval require full persistence tests |
| Person's Voice | Person's Voice workflows | `/api/v1/care-continuity/person-voice/*` | Attributed LCR assertions and revision/execution receipts | Writes invoke CUAF/reconciliation and block direct AI interpretation writes; Companion's effective use of all voice dimensions is not yet proven |
| Corrections | Care Record correction/review routes | `/api/v1/corrections`, evidence observation supersession and reconciliation paths | Original source plus correction/revision lineage | Multiple correction semantics exist; complete dependency invalidation and stale-cache elimination need adversarial tests |
| Open Loops | Follow-up/open-loop workspace | `/api/v1/open-loops/*` plus maintenance | Open-loop records/events/occurrences/dependencies | Dedicated owner and worker exist; completeness against all unresolved sources is not proven |
| Appointments | Appointment workspace | `/api/v1/appointment-workspaces/*` and appointment routes | Appointment workspace records/revisions/proposals | Dedicated persistence exists; source freshness and correction refresh not proven |
| Handoffs | Companion handoff preparation/sharing | `/api/v1/handoff-drafts/*`, handoff delivery routes | Drafts, revisions, source snapshots and delivery records | Dedicated lifecycle exists; delivered-content/source lineage and revocation behavior need E2E |
| Notifications | Reminder and notification workspace | reminders and push-notification routes/workers | Reminder, delivery and preference records | Worker and APIs exist; delivery failure/retry and cross-caregiver semantics need E2E |
| Safety | Safety views and safety routes | `/api/v1/safety/*` and care-attention/currentness services | Existing evidence, assessments and coverage records | Separate authenticated route family exists; actual completeness and stale-source disclosure need scenario tests |

## 3. Canonical information ownership

The implementation contract in `backend/docs/care-information-lifecycle-contract.md` correctly distinguishes three logical layers:

1. **Information history:** original Evidence, CareEvent, source observations, documents, conversations, actor attribution, event/recorded timestamps and corrections.
2. **Current supported understanding:** caregiver-reviewed/source-grounded assertions and read-only projections that preserve uncertainty, disagreement and coverage.
3. **Caregiver workflows:** capture, review, correction, follow-up, retrieval and sharing surfaces. These should not own parallel care facts.

Important actual ownership boundaries:

- `Evidence` preserves source material; `CareEvent` represents a recorded care event/report.
- `CareAssertion` is an attributed claim, not automatically a verified clinical fact.
- `EvidenceObservation` is a source-span-bound structured observation with supersession semantics.
- `Correction` is a correction receipt against supported target types; it is not interchangeable with an observation supersession.
- `CareStateRevision` records before/after history for tracked care-state writes, but coverage is not universal for every source table.
- `build_lcr_context` composes multiple person-scoped sources and reports source coverage. The LCR is therefore a logical authoritative current-understanding layer, not a single canonical physical table.
- Read projections must remain read-only. A projection is not permission to silently promote extracted/model-generated material.

## 4. Engine dependency and execution-order observations

### Confirmed source-level connections

- Daily capture routes use `_save_daily_capture_event`, which performs scope/permission checks, idempotency handling, creates the primary event/evidence records, records the governed caregiver-authored operation, commits the primary write, and then attempts secondary learning/extraction/reconciliation work. The source explicitly distinguishes primary save success from secondary processing status.
- Companion imports and calls `build_unified_lcr_context`; that retrieval imports and composes `build_lcr_context`. It has explicit error translation for context preparation and database retrieval failures.
- The Care Record current-care endpoint uses `build_lcr_context` and describes itself as a read-only projection that preserves competing claims rather than selecting the newest report as truth.
- `care_continuity_execution.py` is a shared transaction-aware reconciliation coordinator. Its contract says the caller owns commit/rollback.
- Person's Voice decision writes reject `source_kind="ai_interpretation"`, create attributed assertions, call CUAF and care-continuity execution, and commit only after the governed execution is verified.
- Person's Voice writes use attributed `persons_voice.*` assertion fields. `historical_understanding.py` recognizes Person's Voice source attribution/currentness and retains superseded versions as correction history; `lcr_context.py` compacts person-voice attribution and personhood dimensions; `build_unified_lcr_context` attaches historical understanding for Companion. This is a real source-level retrieval connection, not just a standalone Person's Voice API. Whether each category is selected and changes a live Companion answer appropriately remains unverified.
- The backend lifespan owns durable queue/maintenance loops and the correction-recovery loop.

### Observed Daily Care asynchronous execution order

The current natural-language and structured Daily Care routes converge on `_save_daily_capture_event`. When the durable Qwen queue is available, that request commits the caregiver-authored event/evidence and a queued analysis/job receipt, then returns with extraction queued, reconciliation pending, and longitudinal retrieval not yet verified. It does not claim that all downstream work is already complete.

The worker's `_process_daily_capture_extraction` path then:

1. Revalidates the caregiver's `add_evidence` permission and verifies that the persisted event and evidence belong to the same person/caregiver and are linked.
2. Runs the configured extraction path (or an explicit no-model test path), preserving extracted observations as pending review rather than accepted assertions.
3. Persists the capture analysis and source-linked clarification questions.
4. Calls `execute_care_continuity_reconciliation` with the persisted event/evidence references and stage statuses. That coordinator runs `reconcile_person_change_intelligence` in the caller-owned transaction and records a durable execution receipt.
5. Runs `_reconcile_daily_capture_delta` in a separate session. The Delta Engine revalidates the persisted source snapshot before storing its result.
6. Rebuilds `build_lcr_context` and verifies that the exact event, evidence, caregiver attribution and (for natural-language reports) persisted observation IDs are retrievable. The worker records the retrieval status and final job outcome.

The change-intelligence reconciliation sequence currently includes source-assertion preservation checks, emergency-safety screening, event-change detection, within-domain and cross-domain pattern detection, assertion-change detection, numeric-observation change detection, information-gap reconciliation, next-best-question generation, open-question lifecycle reassessment, CIDE decision evaluation and proactive care notifications. Notification failure is explicitly treated as non-critical relative to completed care reconciliation.

This is a strong source-level dependency chain for the Daily Care path. It is still not proof that the production worker is enabled, healthy, draining its queue, or that the corresponding PostgreSQL CI test passed on the inspected commit.

### Not yet proven as a complete cooperating graph

Source imports and call sites do not prove every engine is invoked in the intended order for each source type. This stage does not yet certify that Care Understanding, Care Significance, Quality Engine, Delta Engine, Open Loops, Person's Voice and Companion consume one common fresh state after every correction. In particular:

- Person's Voice data appears in the unified Companion context allow-list as `person_voice_context`, but the complete source-to-prompt relevance path and influence on actual responses has not been exercised with real provider calls.
- Quality Engine's `quality_engine_evidence` is system-level evidence for exact-commit GitHub workflow certification (OIDC-authenticated artifacts). It is not, by itself, proof that every individual care assertion has passed a live runtime quality assessment.
- The current `backend/docs/QUALITY_ENGINE.md` explicitly says system-wide certification is incomplete. Its contract register reports 21 contracts, 290 unique test node IDs, 357 contract-to-test mappings and 5 uncovered failure modes (traceability counts, not pass rates). The held-out accuracy dataset is intentionally `not_ready`; no production/model accuracy score exists. The runtime-quality policy is still draft and no production log export, scheduled evaluator, dashboard or alert routing is connected. Therefore Quality Engine is a software-governance/certification system, not a care-fact quality assessor and not evidence of clinical validity.
- Current-care projection uses bounded per-source reads by default. Full-history, query-specific and source pagination behavior must be checked against large and adversarial records; a bounded response must not be treated as exhaustive.
- Engine outputs that are stored but not read by a caregiver workflow remain a possible functional dead end until consumer traces are captured.

## 5. Demonstrated fragmentation and duplicate-path inventory

| Path/component | Evidence | Classification | Risk |
|---|---|---|---|
| `POST /api/v1/daily/log` and `POST /api/v1/daily-care/entries` | Both call `_save_daily_capture_event`; they distinguish event type and payload | Shared canonical service with two workflow contracts | Low/medium: keep schema/validation/idempotency semantics aligned |
| Legacy `POST /api/situation` | Still mounted from `main.py:situation_router`; calls `process_situation_input` and separately queues `QwenBackgroundJob`/analysis work | Duplicated legacy ingestion pipeline; not the current primary Daily Care UI path | High: divergent write/reconciliation behavior and old offline queue compatibility |
| Legacy `CareCapture.tsx` | Calls `postJSON('/situation')`; not imported by current workspace home or Daily Care route | Disconnected/orphaned UI component in current Next route graph; still present in source | Medium: misleading maintenance surface; do not assume it is an active caregiver screen |
| Offline dispatcher `sendQueuedCareWrite` | Still accepts `/situation`, `/daily/log`, and `/daily-care/entries` | Compatibility layer spanning current and legacy contracts | Medium: queue migration and old queued payload replay must be explicitly tested |
| `POST /api/v1/events` | Has its own direct `CareEvent` construction path rather than calling `_save_daily_capture_event` | Second backend event write implementation | High: provenance, idempotency, evidence linking and downstream reconciliation may diverge |
| `build_lcr_context` | Multi-source projection over events, evidence, assertions, corrections, caregiver context and other sources | Intended projection, not a duplicate fact store | Medium: source completeness, freshness and projection parity require explicit contracts |
| `/api/v1/actions` handlers | Historical baseline notes `app/api/actions.py` is not mounted; re-check against runtime route inventory before classifying every handler | Not yet verified in this stage | Unknown |

No removal or rewrite of legacy routes was made in this stage. A compatibility route can still be required for durable offline items created by older frontend versions. It must not be deleted until queue-version and replay behavior is proven.

## 6. Integration and CI evidence

### Frontend failures investigated and repaired on main

The 2026-12-13 frontend validation run `49063658082` failed in `verify-document-scan-processing` because a source assertion expected lowercase `waiting to be read: pages` while the actual caregiver-facing copy began with uppercase `Waiting`. The behavior/copy was present; the assertion was case-sensitive. The test now uses a case-insensitive match.

The same frontend validation cycle's telemetry/reliability job `49063658113` failed because the test expected the literal phrase `temporarily unavailable`, while the actual safe status-based API error was `SolenOS is not available right now. Please try again shortly.` The test now asserts the actual caregiver-safe status wording and retains the assertion that raw API detail is separate structured diagnostic data.

Repairs committed directly to frontend `main`:

- `d75d2b221b3db30f76fe242a172596d5aea7a062` — align API failure assertion with caregiver-safe copy.
- `748cbf03cc1fdf840e6534032767b5eb6bf578a9` — make document status assertion case-insensitive.

These are test-contract repairs, not production behavior changes. New validation runs were queued for those commits when this audit snapshot was written. They must pass before the frontend is marked green.

### Backend CI

The inspected backend HEAD `3a606aafd8daf811a614d7ca09bc18a048d7ee44` had Backend validation, backend tests, PostgreSQL migration validation, document lifecycle PostgreSQL integration, and Quality Engine certification runs queued. A queued run is not a pass. The commit status entries returned by Railway described watched-paths as not requiring deployment; no Railway deployment was initiated or claimed.

### Integration test boundary

Existing source contains PostgreSQL-oriented and browser journey tests, including document continuity, open-loop workflow, anonymous-account continuity and critical-care journeys. This audit has not yet run those tests. The successful frontend-backend route-matrix audit on the pre-repair frontend SHA `4daf9a339a95cb4c22f0f0c4c6499f7d2322c14f` is static contract evidence only, not proof of persisted data propagation.

## 7. Component classification at this stage

| Component | Classification | Reason |
|---|---|---|
| Frontend workspace / route shell | Partially integrated | Active Next routes and shared API client identified; browser E2E not run here |
| Daily Care capture | Connected through canonical writer; not end-to-end verified | Two current UI workflows call two endpoints that converge on one service |
| Documents | Partially integrated | Upload, processing, extraction and review owners identified; accepted assertion retrieval/restart not exercised |
| LCR projection | Connected, not runtime-certified | Current-care and Companion use shared source projection; multi-source freshness/completeness remains to prove |
| Companion | Partially integrated | Authenticated conversation and unified LCR retrieval call path identified; live provider/retrieval accuracy not tested |
| Care Understanding / CUAF | Partially integrated | Capture and Person's Voice invoke governed operations; full workflow coverage unknown |
| Person's Voice | Partially integrated | Attributed assertions and correction path exist; Companion relevance and downstream propagation not fully tested |
| Care Significance | Not yet verified end-to-end | Models/services/routes exist; current workflow consumption and refresh need trace evidence |
| Delta Engine | Partially integrated | Separate reconciliation route/run persistence exists; every capture/correction path's invocation needs proof |
| Quality Engine | Partially integrated | Exact-main workflow certification evidence pipeline exists; not equivalent to care-fact quality proof |
| Open Loops | Partially integrated | Dedicated persistence/API/maintenance exists; source coverage and lifecycle E2E unverified |
| Appointments | Partially integrated | Dedicated workspace persistence and APIs exist; source freshness and correction propagation unverified |
| Handoffs | Partially integrated | Draft/revision/delivery lifecycle exists; final recipient view and source completeness unverified |
| Identity and permissions | Partially integrated | Bearer scope and permission checks are visible in critical routes; cross-caregiver concurrency/permission matrix not executed |
| Corrections / contradictions | Partially integrated | Multiple versioned correction and reconciliation mechanisms exist; complete dependency refresh not proven |
| Notifications / follow-through | Partially integrated | Delivery worker and API exist; retries, idempotency and delivery receipts not tested here |
| Safety information | Partially integrated | Dedicated safety routes and currentness/coverage concepts exist; real source-gap scenarios and escalation semantics need E2E |
| Legacy situation capture | Duplicated / legacy-supported | Separate `process_situation_input` path remains mounted alongside current Daily Care writer |
| Legacy CareCapture component | Disconnected from current workspace route | Component remains in repository but active route imports do not mount it |
| Community | Suspended | Backend rejects and excludes Community endpoints; must remain disabled |

## 8. Priority implementation and verification sequence

1. **P0 — establish executable baseline:** wait for exact-SHA frontend and backend validation runs; capture failures and fix only demonstrated defects. Do not infer a green result from a queued run.
2. **P0 — route and write ownership:** generate the live registered FastAPI route inventory and compare it with actual frontend call sites. Specifically prove all writers of `CareEvent`, `Evidence`, `CareAssertion`, `EvidenceObservation`, corrections and document proposals. Route inventory must include handler, permission, idempotency, transaction owner and persistence set.
3. **P0 — PostgreSQL journey traces:** run Daily Care, Documents, Companion, correction and multi-caregiver journeys against PostgreSQL, including fresh sessions and process restart. Record persisted row IDs and retrieval responses, not just HTTP status.
4. **P1 — dependency refresh:** prove correction invalidates/recomputes every dependent assessment, significance result, Delta baseline, open loop, handoff/appointment snapshot and Companion retrieval cache. Add a persisted dependency execution receipt where a consumer cannot otherwise prove refresh.
5. **P1 — intelligence consumer audit:** for every engine output, identify the concrete next consumer and verify it reads the newest valid version. Mark outputs with no consumer as orphaned rather than calling them integrated.
6. **P1 — legacy consolidation:** assess migration of `POST /api/situation` and direct `POST /api/v1/events` onto the canonical Daily Care writer. Preserve old durable queue replay until a versioned migration path is proven.
7. **P2 — observability:** propagate request/correlation IDs from frontend mutation through API, background job, evidence, reconciliation receipts and Companion retrieval audit. Log IDs/status/version only; do not log care text or source payloads.
8. **P2 — operational restart/failure matrix:** test queue lease expiry, worker crash recovery, duplicate job submission, model timeout/invalid JSON, database interruption, concurrent caregivers and permission revocation.

## 9. Explicitly unverified

- Live production Railway backend SHA and live Netlify frontend SHA alignment.
- PostgreSQL data propagation across every requested journey.
- Backend restart durability and queue recovery.
- Live Claude/GPT/Qwen provider behavior and model selection in the current main code.
- Full Person's Voice effect on Companion responses.
- Care Significance and Quality Engine runtime ordering/consumption.
- Every Open Loop's completeness against all unresolved claims and evidence.
- Cross-caregiver visibility and attribution under real concurrent sessions.
- Notifications and handoff delivery receipts.
- Browser-level end-to-end results after the two frontend test repairs.
- Exact database migration head and trigger/RLS state in production.

**Stage 1 conclusion:** SolenOS has several real shared boundaries—especially the Daily Care writer, multi-source LCR projection, unified Companion retrieval, governed AI proposal review and transaction-aware reconciliation. It is not yet justified to call the system fully unified. The active risks are multiple write implementations, a multi-source LCR projection whose downstream freshness must be proven, and missing full PostgreSQL/restart evidence for the end-to-end journeys. No production deployment was performed.

## 10. Stage 2 implementation — request-to-reconciliation correlation

The P2 observability gap is now partially implemented in backend `main`:

- `RequestMetricsMiddleware` establishes an opaque request ID in a `ContextVar`, exposes it through `current_request_id()` to synchronous/asynchronous domain execution, returns it as `X-Request-ID`, and resets the context in `finally`. The ID contains no person, caregiver, or care content.
- Frontend `src/api/client.ts` now retains the backend `X-Request-ID` on `ApiResponseError.requestId` without copying raw backend details into caregiver-facing error text. Its source-level routing verification script asserts this contract.
- Daily Care persists the originating request ID in the durable `QwenBackgroundJob.context_text` and the `job_queued` lifecycle event metadata. The worker explicitly forwards that ID to `execute_care_continuity_reconciliation`; the coordinator records it under `CareContinuityExecutionReceipt.source_refs.trace.request_id`.
- The execution fingerprint is computed before trace metadata is attached. Therefore a transport retry with a new request ID does not alter the care-operation fingerprint or create a second receipt. Replays return the original receipt's request ID, preserving the causal origin.
- Document upload and document-intake retry creation now persist the originating request ID in job context; queue, page-window retry, page-window continuation, retry-exhausted and completion lifecycle events carry the same ID. Legacy queued jobs with empty context are backfilled when reused. Document intake remains extraction/review-only: it does not create LCR assertions until explicit caregiver acceptance.
- Tests were extended for middleware context propagation/reset, Daily Care request → queue event/job → reconciliation receipt continuity, and a PostgreSQL coordinator concurrency test that checks two concurrent retries return the same durable originating request ID. The PostgreSQL document-upload atomicity test also checks request-ID persistence on the job and queue event, and the worker lifecycle test checks the ID survives document processing.

**Important verification boundary:** these tests have been committed, but the current GitHub Actions runs are queued; no green result is claimed here. The PostgreSQL tests require the CI disposable PostgreSQL database. The Daily Care cross-layer request trace test in `test_daily_capture.py` uses that module's existing test fixture and is not a substitute for the separate PostgreSQL concurrency proof. The PostgreSQL unified-care-spine test has now also been extended to assert the Daily Care HTTP request ID survives the durable queue job and queue event, reaches the `daily_care_entry` execution receipt, and is distinct from the later Companion HTTP request ID, which appears in Companion's retrieval receipt. This is test coverage only until the current CI run completes.

**Remaining observability work:** connect correction-triggered dependency refresh receipts to the correction request and source revision; then execute the PostgreSQL request → job → source → receipt → retrieval chain after a real backend process restart.

