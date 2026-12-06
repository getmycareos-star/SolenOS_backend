# SolenOS Evidence-Grounded Intelligence — Implementation Ledger

**Scope:** canonical `main` only. Pull requests are not modified.  
**Purpose:** a verification ledger, not a declaration that the entire capability map is complete.  
**Last audited:** 2026-10-29. Latest evidence-grounding slice is verified on backend code commit [`51fc366`](https://github.com/getmycareos-star/SolenOS_backend/commit/51fc366fd578bfa9b82d233cffd84de83e3c01f5): 842 backend tests passed, the 15-case uncertainty benchmark passed, PostgreSQL migration validation passed, and backend validation/container smoke passed. Frontend historical-reconstruction UI and contract checks passed on [`a9fa62e`](https://github.com/getmycareos-star/SolenOS-landing/commit/a9fa62e8001a82ff5b0b7880a64b94f0b5709261). This ledger remains deliberately conservative: the complete 18-group capability map is not complete. This ledger deliberately does not mark the entire capability map complete.  
**Rule:** a capability is not marked complete merely because a model, helper, endpoint, UI panel, or unit test exists. Completion requires persistence, authorization, migrations, real workflow integration, and relevant automated verification.

## Status definitions

- **PARTIAL** — concrete implementation exists, but at least one required behavior or end-to-end proof is missing.
- **UNVERIFIED** — code or tests exist, but current-main execution evidence is not yet available.
- **MISSING** — no adequate implementation was found during this audit.
- **BLOCKED** — requires a real dependency, policy, source, or authorization decision that is not available.

No group is marked fully complete in this ledger. Source-lineage persistence and PostgreSQL migration checks have passed on the cited implementation commit, but automated source-family discovery and corroboration assessment remain partial.

## Capability groups A–R

### A. Evidence identity and provenance — PARTIAL
- [x] Existing evidence identity, uploader identity, source type, original source text, upload time, source spans, and care-record ownership fields exist in the backend model.
- [x] Distinguish uploader from author/reporter/collector in the data model: `original_author`, `reported_by_label`, `reported_by_caregiver_id`, `collected_by_caregiver_id`.
- [x] Add collection time, event time, original timezone, origin channel, source reference, parent evidence link, ingestion time, and SHA-256 of the exact stored UTF-8 source text.
- [x] Add separately typed `evidence_kind` and `epistemic_status` fields; unsupported classifications are rejected, and omitted values remain unclassified rather than inferred.
- [x] Bind evidence creation to the server-issued bearer session and reject cross-record identities.
- [x] Add an append-only ORM guard and database trigger preventing mutation of original evidence source text and its stored fingerprint; expose a person-scoped integrity endpoint that recomputes the exact UTF-8 text hash.
- [ ] Verify migration upgrade against fresh and pre-existing PostgreSQL schemas, direct-SQL mutation rejection, and create/retrieve/hash/classification behavior on the exact current `main` commit in CI.
- [x] Original uploaded-file bytes, SHA-256, size, filename, and MIME type are persisted in `evidence_uploads`; download verifies byte count and recomputed SHA-256 before returning content.
- [ ] Complete device identity, import/transfer lineage, and explicit evidence links to every event, claim, observation, decision, outcome, and review type; the source-text hash and uploaded-binary hash remain distinct integrity domains.
- [x] Extend evidence acquisition provenance with reported-at time, collection method, privacy-minimizing opaque device label, transfer source/reference, and an optional client idempotency key backed by a per-person unique constraint and server-computed canonical request fingerprint. These are persisted fields; end-to-end verification remains pending.

### B. Evidence and knowledge classification — PARTIAL
- [x] Existing source type, event/assertion kind, evidence status, and epistemic-state structures distinguish several source and knowledge types.
- [x] Add a schema-constrained evidence-kind vocabulary for direct observation, caregiver report, professional observation, person's own report, documented record, instrument measurement, photo/video, audio/transcript, imported information, historical recollection, derived observation, inference, and hypothesis.
- [x] Keep epistemic status separate from evidence kind, with explicit unverified, uncertain, unknown, missing, disputed, superseded, and withdrawn values.
- [ ] Extend and validate the vocabulary against every historical source type and all ingest adapters; status values remain optional and are not auto-inferred.
- [ ] Verify every ingestion and presentation path preserves these distinctions without collapsing them into a generic verified label.

### C. Source reliability and evidence quality — PARTIAL
- [x] Persisted evidence review records retain review type, outcome, rationale, criteria, policy version, source-attribution snapshot, reviewer identity, and timestamp.
- [x] Review history is append-only in the ORM and has a PostgreSQL migration trigger.
- [x] Unsupported numeric confidence is rejected in uncertainty assessments; frontend provenance no longer maps extraction scores through the arbitrary 0.85/0.65 thresholds.
- [ ] Add evidence-backed authenticity/tampering checks, extraction-quality evidence, measurement method/units/calibration, and reviewer-authority policy.
- [x] Safety evaluation now discards caller-provided authority, quality, currentness, confidence, support, and contradiction flags and uses the persisted source text for each same-person evidence ID; submitted source spans survive only if they match the stored text.
- [ ] No confidence calibration is available until a task-specific method has validation evidence.

### D. Claim-level evidence grounding — PARTIAL
- [x] Existing care facts, care assertions, evidence links, source spans, and persisted assertion statuses provide claim-related primitives.
- [x] Evidence integrity endpoint returns linked evidence and duplicate-content candidates.
- [x] Add an append-only, versioned claim assessment API for all ten explicit statuses; each assessment records the reviewer from the server-authorized session, rationale, policy version, linked evidence relationships, and superseded assessment ID.
- [x] Validate source passages as exact substrings of linked evidence and require explicit supporting/contradicting relationships for supported, partially supported, contradicted, and conflicting statuses.
- [x] Add an append-only, same-person claim dependency API with explicit dependency types, rationale, server-derived reviewer, duplicate rejection, claim existence validation, and cycle prevention.
- [x] Expose dependency/dependent graph reads with a limitation statement that declared links do not prove semantic entailment or truth.
- [x] Connect dependency creation and graph inspection to the LCR claim-assessment panel with authenticated session scope and failure-safe UI messaging.
- [x] Add backend persistence/isolation/cycle regression coverage and a frontend contract assertion for the connected workflow.
- [ ] Full dependency-aware invalidation/re-review triggers, cross-claim supersession lifecycle, correction/withdrawal workflows, and exact-main CI verification remain outstanding.

### E. Corroboration and source independence — PARTIAL
- [x] Evidence integrity endpoint detects identical normalized source text and explicitly warns against counting duplicates as independent corroboration.
- [x] Evidence review captures an explicit independence-review criterion and preserves the reviewer/policy record.
- [x] Add person-scoped persisted source relationship records for same-origin, copied-from, forwarded-from, derived-from, corroborates, contradicts, duplicate-candidate, and related-to links.
- [x] Record explicit independence states (independent/shared-origin/unknown/not-assessed), rationale, reviewer identity from the authorized session, optional origin group, and append-only timestamps.
- [x] Reject cross-record relationships, self-links, duplicate links, false independent labels on lineage edges, and source-lineage cycles; list relationships from either endpoint.
- [x] Add migration, unique constraints, PostgreSQL/SQLite append-only guards, API persistence/isolation tests, and migration-workflow checks.
- [x] Add API regression coverage for persisted source lineage, server-derived reviewer identity, false-independence rejection, cross-record relationship denial, and reverse endpoint listing. (Test added to `backend/tests/test_uncertainty.py`; current-main CI result pending.)
- [ ] Current-main CI and deployed PostgreSQL execution must pass before this capability is considered verified.
- [ ] Add automated source-family clustering for copied/forwarded content and claim/event/observation-level corroboration assessments; human-declared lineage is not automatic source discovery.
- [x] Add a shared bounded provenance-closure loader that follows parent links, normalized original-source references, and persisted relationship edges across selected records and unselected ancestors; traversal is person-scoped and exposes depth/node/relationship truncation.
- [x] Wire the shared loader into uncertainty analysis, shared LCR context, appointment preparation briefs, and handoff drafts; add API/route regression assertions for shared-origin evidence and person isolation.
- [x] Add exact-content duplicate candidate detection from persisted SHA-256 fingerprints and require source-independence review before emitting a numeric independent-evidence count.
- [x] Exact latest code-main tests and PostgreSQL migration workflow passed at backend commit `51fc366fd578bfa9b82d233cffd84de83e3c01f5`.
- [ ] Automated source-family discovery from source metadata and full claim/event/observation-level corroboration remain incomplete.
- [x] Surface exact source-text hash matches as duplicate-content candidates without asserting common origin; withhold independent-evidence count pending review.
- [ ] Distinguish no corroboration from attempted-but-failed corroboration in a canonical state model.

### F. Conflict detection, comparison, and resolution — PARTIAL
- [x] Persisted contradictions include context, event, effective interval, matching candidate IDs, evidence IDs, and resolution status.
- [x] Conflict resolution/reopening transitions have append-only audit records.
- [x] Matching considers context and explicit time overlap; invalid intervals and creation of already-resolved conflicts are rejected.
- [x] Full and partial conflict resolution require linked same-record evidence and a non-empty rationale; partial resolution additionally requires an explicit detail-level scope. Scope and evidence are retained in immutable transition history.
- [x] Add caregiver-facing LCR conflict review, evidence selection, scoped partial resolution, and history inspection with explicit failed-read/write messaging.
- [ ] Complete attribute/value/unit comparison, automated partial-contradiction matching, resolution authority matrix, explicit unresolved remainder model, recurrence detection, and conflict notifications across all related workflows.
- [ ] No automatic resolution by timestamp or majority vote.

### G. Structured observation extraction — PARTIAL
- [x] Existing ingestion/extraction and care-assertion paths preserve source text, evidence IDs, source spans, and separate event/recording times in supported workflows.
- [x] Add append-only typed observations linked to an exact passage and offsets in original evidence, with source kind, epistemic status, subject, attribute/value/units/context, negation, hedging, ambiguity, observer/method, extraction method/version, and separate occurrence/observation/report/recording times.
- [x] Validate exact source passages, ambiguous repeated passage offsets, observed-status requirements, unknown/missing value semantics, time-zone-bearing timestamps, and same-record observer identity.
- [x] Preserve observation corrections as new append-only versions with a same-evidence supersession link and mandatory correction rationale.
- [ ] Universal automated extraction across document/audio/transcript/image/text adapters and pronoun/entity resolution remain incomplete.
- [x] Add API regression coverage for exact source-passage enforcement, source offsets, report-versus-observed status preservation, append-only correction linkage, and ORM mutation rejection. (Test added to `backend/tests/test_uncertainty.py`; current-main CI result pending.)
- [ ] Verify document, audio, transcript, image, and text paths preserve originals and report unsupported formats/failures.

### H. Fact, inference, interpretation, and reported-versus-observed separation — PARTIAL
- [x] Uncertainty analysis distinguishes unknown, conflicting, ambiguous, partially known, insufficient, and uncalibrated states in supported tasks.
- [x] Unsupported assessment tasks now fail closed to unknown.
- [x] Structured observation API refuses to label an observation as observed without a direct-observation kind, named observer, and method; reported/inferred/hypothesis/unknown/missing remain explicit statuses.
- [ ] Verify end-to-end separation of behavior vs interpretation, prediction vs outcome, correlation vs causation, and question vs assertion across Companion, summaries, appointments, and handoffs.
- [ ] Add dependency-aware inference invalidation and grounded alternative explanations; no diagnosis or causal claim from narratives or temporal sequence alone.

### I. Temporal evidence and historical continuity — PARTIAL
- [x] Care events preserve occurrence time, recorded time, timezone, and time provenance; evidence now has separate occurred, collected, uploaded, and ingested time fields.
- [x] Conflict matching checks explicit intervals and rejects reversed intervals.
- [x] Structured observations retain distinct occurred, observed, reported, and recorded times; submitted timestamps must be timezone-aware.
- [ ] Complete review/correction/effective interval dimensions, approximate time precision, late/backdated evidence policy, domain-specific freshness, temporal claim validity, and historical snapshot reconstruction.

### J. Duplicate detection, entity resolution, and identity integrity — PARTIAL
- [x] Existing evidence integrity logic identifies exact normalized-text duplicate candidates without deleting records.
- [x] Evidence source text now has a deterministic SHA-256 fingerprint field for exact stored text.
- [x] Add bounded normalized-text near-duplicate candidates (minimum text length, explicit algorithm version, comparison cap, and no confidence score); candidate output explicitly does not establish copying, common origin, truth, or independence. Frontend LCR now displays candidate groups and analysis limitations. Current-main CI verification is pending.
- [ ] Document-version/semantic candidates, event identity resolution, authorized person/entity merge proposals, and false-match review remain missing.
- [x] Add an optional per-person evidence ingestion key. An exact retry returns the existing record; reuse with a different canonical request payload returns HTTP 409; concurrent duplicate keys are handled through the database uniqueness constraint. Current-main API and PostgreSQL migration verification is pending.
- [ ] Do not destructively merge people or evidence solely on similarity.

### K. Evidence completeness, freshness, and gaps — PARTIAL
- [x] Persisted review criteria include completeness and freshness; information gaps and open questions are modeled and exposed through APIs.
- [x] Unknown, missing, and unassessed are represented in existing epistemic workflows.
- [x] Add person-scoped, immutable domain-specific freshness policy versions with explicit max-age and/or historical boundaries; no universal default threshold is supplied.
- [x] Add authenticated policy creation/list APIs and append-only freshness assessments with policy version, event/collection/upload source time, assessment time, age, rationale, and explicit unknown/future timestamp outcomes.
- [x] Add assessment-history retrieval and UI controls in the LCR evidence review panel; failed history reads are not presented as an empty history.
- [x] Pass explicit freshness assessment status, policy version, timestamp kind, and rationale into relevant Qwen support workflows; include freshness assessments and policies in family current-status and professional handoff provenance sections.
- [x] Add Companion and professional-handoff API tests that assert freshness policy/assessment records appear as inspectable source references.
- [x] Add a PostgreSQL migration with append-only database triggers and schema/trigger assertions; migration is idempotent when ORM metadata has pre-created the new tables.
- [x] Add backend API tests for explicit-policy requirement, duplicate version rejection, stale/unknown time outcomes, persisted history, cross-person isolation, and ORM append-only behavior.
- [ ] Current-main backend, PostgreSQL migration, and frontend checks must pass on the exact latest SHAs before this slice is verified.
- [ ] Evidence dependency sufficiency per decision, stale/unknown/unassessed separation across every consumer, and automatic change-triggered reassessment remain incomplete.

### L. Evidence-grounded change detection — PARTIAL
- [x] Persisted change assessments and patterns exist; evidence references, comparison windows, confirmation history, and reversal/supersession concepts exist.
- [ ] Verify all requested dimensions: value, frequency, duration, context, function, routine, care/support need, reporting-rate change, persistence, reversal, and sparse-evidence uncertainty.
- [ ] Prove no change is claimed without comparable baseline and current observation, and distinguish recording-frequency changes from event-frequency changes.

### M. Evidence-grounded care decisions and outcomes — PARTIAL
- [x] Decision, action-outcome, follow-up, and handoff data structures exist.
- [ ] Link each decision to the evidence available at decision time, alternatives, unresolved questions, authorization, action completion evidence, outcome assessment method, expected/observed outcome, and follow-up/reversal history.
- [ ] Keep temporal association separate from causal attribution.

### N. Evidence-grounded questions and next steps — PARTIAL
- [x] Open questions and information gaps have persisted records and lifecycle fields.
- [x] Add a caregiver-facing LCR workflow that creates a clarification question tied to a selected source-attributed claim and its subject context, with optional same-record evidence links and explicit priority.
- [x] Add a normalized `open_questions.claim_id` foreign key to `care_assertions`; creation validates both same-person ownership and matching subject scope, and the UI submits/displays the normalized link instead of relying on context JSON alone.
- [x] Capture intended answerer role/optional label and an explicit necessary/optional/not-assessed state; necessary/optional judgments require a rationale, and answerer roles are validated rather than inferred from wording.
- [x] Attribute each recorded answer to the session caregiver and preserve every answer version, provenance text, and timestamp in append-only history; expose a person-scoped answer-history API and reject cross-record history reads.
- [x] Add SQLite ORM guards and a PostgreSQL append-only trigger for answer-history rows; migration workflow verifies the table and trigger.
- [ ] Generate questions automatically only from traceable evidence gaps, track intended answerer/necessity, and avoid repeating questions already answered by sufficient current evidence.
- [ ] An answer must not automatically resolve the underlying claim without assessment.

### O. Integrity, security, and governance — PARTIAL
- [x] Evidence creation now requires a server-issued bearer session matching person and uploader caregiver.
- [x] Reporter/collector caregiver references and parent evidence are validated against the same care record.
- [x] Evidence reviews, claim assessments, source relationships, structured observations, claim dependencies, conflict-resolution events, and clarification-answer events are append-only in ORM; PostgreSQL/SQLite migrations add database-level mutation guards for these audit records.
- [x] Claim-assessment writes derive person and reviewer identity from the server-validated bearer session, validate every linked evidence ID against that same person, and preserve assessment history with ORM/database append-only guards.
- [x] Safety response validation rejects duplicate, missing, and cross-record evidence IDs; safety audit history is scoped to the authenticated record and bounded to 200 rows.
- [ ] Audit every remaining evidence/claim/conflict/gap/question endpoint for scope authorization, every foreign ID, transactional rollback, idempotency, secure media handling, retention/deletion, backup/restore, and production failure behavior.
- [ ] Verify immutable source handling against all writers, direct SQL, and deployed PostgreSQL behavior.

### P. Grounded AI reasoning and explanations — PARTIAL
- [x] Existing uncertainty and trust-provenance layers represent retrieval scope, missing evidence, limitations, and non-calibrated confidence in supported flows.
- [x] Safety evaluation references are rebound to persisted source text in the authorized care record; invalid/foreign evidence IDs fail closed, and client-submitted source spans are discarded when they do not match persisted text.
- [ ] Validate every factual output claim against persisted claim/evidence links, freshness, conflicts, and source independence across all consumers.
- [ ] Ensure citation integrity, no fabricated quotations, dependency-aware invalidation, and safe abstention across companion, summaries, appointments, LCR, and handoffs.
- [x] Propagate explicit source-lineage metadata into the shared LCR prompt projection and bounded appointment/handoff evidence summaries; lineage is explicitly not proof of factual truth.
- [ ] Validate every generated factual claim and quotation against persisted evidence spans and claim scope at runtime across every AI consumer; this is not complete.
- [x] Add runtime rejection of generated UUID-shaped or explicitly labelled record identifiers that do not occur in the caregiver request or authorized source context; apply this guard to the shared Qwen support flow and Companion's primary/revision attempts.
- [x] Include appointment, handoff, and notification record IDs in Qwen support results and persist them in immutable-per-output provenance metadata for background jobs.
- [x] Add tests for fabricated versus authorized record identifiers and durable appointment/handoff/notification source metadata.
- [x] Persist typed source-record references on Companion conversation messages, return them in the message response/history API, and render an inspectable source-reference list in the Companion UI.
- [ ] This guard catches unsupported record identifiers only; it does not semantically prove that every natural-language claim is entailed by the cited source, nor does it validate arbitrary quotations. The full claim-by-claim grounding requirement remains incomplete.

### Q. Frontend evidence workflows — PARTIAL
- [x] The persisted EvidenceReviewPanel is connected to current-care understanding and displays the backend-computed source-text hash status (match/mismatch/unavailable), exact hash scope, and explicit limitation that the hash does not authenticate the original binary.
- [x] Connect source lineage and corroboration review to the UI with explicit independence state and failure-not-success messaging.
- [x] Connect structured observation capture/history to the UI, including exact source passage, epistemic status, negation, hedging, ambiguity, and justified correction history.
- [x] Add a caregiver-facing claim assessment panel in the LCR with all ten explicit statuses, source-link relationship controls, exact-passage input, rationale, and persisted assessment history.
- [x] Current-care UI already exposes evidence-integrity inspection, duplicate candidates, interpretation limits, and review coverage.
- [x] Frontend verification asserts the LCR connection and guards against reintroducing arbitrary confidence thresholds.
- [x] Add a caregiver-facing conflict-resolution panel with scoped partial resolution, selected evidence references, and append-only transition history; failures are not displayed as successful saves.
- [ ] Complete broader source/claim detail navigation, full provenance identities/times across all surfaces, correction/retraction UI, clarification workflow, and accessible error/retry/rollback states across every consuming workflow.

### R. Testing, verification, and operations — PARTIAL; exact-current-main checks pending
- [x] Existing backend tests cover evidence-review persistence, cross-record denial, append-only history, contradiction scope, and uncertainty behavior.
- [x] PostgreSQL migration workflow validates a fresh schema, migration head, core table/column contracts, and several identity/persistence workflows.
- [x] Fix the circular import between database bootstrap and open-loop API models by moving Open Loop ORM records into a dedicated model module; migration validation now imports the database/model layer without importing an API router.
- [x] PostgreSQL migration workflow path filters now include the database bootstrap, open-loop/collaboration routes, background worker, and relevant tests so these changes retrigger the database verification gate.
- [ ] Latest exact-main PostgreSQL migration validation and backend/frontend checks must pass after these fixes before verification is complete.
- [x] Added tests for evidence provenance fields, source-text hashing, and evidence-create authorization.
- [x] Add source-lineage API tests for create/list persistence, cross-record denial, duplicate prevention, and cycle prevention.
- [ ] Current-main test and PostgreSQL migration runs must pass before these latest additions are considered verified.
- [x] Add tests for source relationship persistence/isolation/cycle rejection/duplicate rejection and exact-source-span observation persistence, classification boundaries, invalid source passages, and cross-record denial.
- [ ] Current-main backend tests and PostgreSQL migration validation must pass before these additions are considered verified; broader E2E/property/concurrency/failure tests remain incomplete.
- [x] Add route regressions for rejecting unpersisted safety evidence IDs and cross-record audit reads, plus a sanitizer regression proving caller-supplied source text is replaced by persisted source text. The exact latest-main run remains pending.
- [x] Add unit tests for bounded near-duplicate candidate semantics, short-text exclusion, explicit non-independence interpretation, and fail-closed behavior above the comparison cap; these are unit-level tests, not proof of the full HTTP/PostgreSQL workflow.

## Latest direct-main increment — 2026-10-29

- Backend [fix SQLAlchemy 2 evidence-scope query](https://github.com/getmycareos-star/SolenOS_backend/commit/4ee32cdb3a30759085aad5a44176482bb1c5d4cd) addresses the observed `Query.scalars()` failure in the situation assessment. Rerun proof was pending at the time of this update.
- Backend [persist acquisition provenance](https://github.com/getmycareos-star/SolenOS_backend/commit/326919315219b32ae49d396436051a911e8a0bb2), [add acquisition migration](https://github.com/getmycareos-star/SolenOS_backend/commit/b2b11612c698d4327768cdad98b5d63d5a1471af), [expose the idempotency key](https://github.com/getmycareos-star/SolenOS_backend/commit/a738f015fe0bde52d1dc7e7db4c8b55747104cc1), [add the idempotency migration](https://github.com/getmycareos-star/SolenOS_backend/commit/b0e868383caff421ff4e0ef34ebb87d0527fd03f), and [bind ingestion retries to a canonical request fingerprint](https://github.com/getmycareos-star/SolenOS_backend/commit/bd512e5cee7624d38f833f1af74e5919ca860cad).
- Backend [add idempotency regression tests](https://github.com/getmycareos-star/SolenOS_backend/commit/3b07785082c8db1a41709cc1ac7e910fb7ff335c) and [verify migration schema](https://github.com/getmycareos-star/SolenOS_backend/commit/4fbe6f8d2f22728e9ff60382fa652efcdad675a3).
- Frontend [show acquisition provenance in LCR](https://github.com/getmycareos-star/SolenOS-landing/commit/66c8243f7e957dd640a4581d330db5f6f3b1e5e8) and [guard it with a frontend contract assertion](https://github.com/getmycareos-star/SolenOS-landing/commit/f4d7af1038fb2761886c2181ac628e1e0b49d5fd).
- Migration revisions `20261029_18_acq_provenance` and `20261029_19_evidence_idem` extend the canonical chain, followed by open-loop revisions `20261029_20_open_loops` and `20261029_21_open_loop_occurrences`. PostgreSQL run [40878315698](https://github.com/getmycareos-star/SolenOS_backend/actions/runs/40878315698) exposed that the historical metadata-reconciliation migration can pre-create the open-loop tables; migration 20 was updated to guard existing tables and indexes without SQLite table rebuilds that could remove immutability triggers. The corrected latest-main PostgreSQL run is still pending.

## Current implementation commits

### Frontend
- [LCR evidence review integration](https://github.com/getmycareos-star/SolenOS-landing/commit/499232feaa22adfbe77fbcd292d44b8492235844)
- [Show evidence provenance and temporal dimensions in review UI](https://github.com/getmycareos-star/SolenOS-landing/commit/0707079fc666ed34ff03bec666e38c3575c498bb)
- [Verify evidence classification presentation](https://github.com/getmycareos-star/SolenOS-landing/commit/c550b29afef1966dd4c5f1d9a1ae401f264c51f6)
- [Nullable provenance confidence](https://github.com/getmycareos-star/SolenOS-landing/commit/e3f54c895adcbce13e3d53fa84439d5215d82c4f)
- [Remove arbitrary confidence thresholds](https://github.com/getmycareos-star/SolenOS-landing/commit/b95dfe82045b7c8b547b06230d54c9d976f635f4)
- [Add regression assertions](https://github.com/getmycareos-star/SolenOS-landing/commit/716d5ce4330a6234ebbec61459204a250d3efb15)

### Backend
- [Persist distinct provenance fields and source hash](https://github.com/getmycareos-star/SolenOS_backend/commit/d5e5aa40ca512c0fae152b892d625a6f53d5d896)
- [Expose provenance fields in schemas](https://github.com/getmycareos-star/SolenOS_backend/commit/eaa2f6d31b602bd8a8b7b5d8feb98a4872870a67)
- [Validate provenance references](https://github.com/getmycareos-star/SolenOS_backend/commit/f450b169466e94d9659e6561b6319f4baad8a957)
- [Add provenance migration](https://github.com/getmycareos-star/SolenOS_backend/commit/a5a2764141ba8a8a41020f3eae6bcaa14e2d5ddf)
- [Add explicit evidence-kind and epistemic-status migration](https://github.com/getmycareos-star/SolenOS_backend/commit/c104ee04033738d13776f8850d98d7f97f6eefb6)
- [Add migration and schema validation](https://github.com/getmycareos-star/SolenOS_backend/commit/4e65f66677caec65ed03ea377d4ebbfd635e3faa)
- [Require authenticated evidence creation](https://github.com/getmycareos-star/SolenOS_backend/commit/9e92221a7c08098eb98a883d5d77ca11446ad0cf)
- [Add provenance and authorization tests](https://github.com/getmycareos-star/SolenOS_backend/commit/95eb8bdff2143ed300cc9d1d7e89a5ad7e8bbd61)
- [Test explicit evidence kind and epistemic status](https://github.com/getmycareos-star/SolenOS_backend/commit/c52cfad9815d2bf909bd2988080718b4cd46b6dc)

## Verification links

- [Latest backend tests](https://github.com/getmycareos-star/SolenOS_backend/actions/workflows/backend-tests.yml?query=branch%3Amain)
- [Backend validation](https://github.com/getmycareos-star/SolenOS_backend/actions/workflows/backend-validation.yml?query=branch%3Amain)
- [PostgreSQL migration validation](https://github.com/getmycareos-star/SolenOS_backend/actions/workflows/postgres-migration-validation.yml?query=branch%3Amain)
- [Frontend validation](https://github.com/getmycareos-star/SolenOS-landing/actions/workflows/frontend-validation.yml?query=branch%3Amain)
- [Frontend checks](https://github.com/getmycareos-star/SolenOS-landing/actions/workflows/frontend-checks.yml?query=branch%3Amain)

**Important:** This ledger is intentionally not a completion certificate. Items above marked partial or unverified still require implementation and/or evidence from current-main runs.

### S. Whole-situation assessment and longitudinal projection — PARTIAL
- [x] Build a person-scoped assessment from bounded persisted LCR sources; the projection is explicitly read-only and does not promote claims into verified facts.
- [x] Expose source coverage, unavailable/missing sources, linked evidence counts, explicit non-calibrated confidence, and limitations.
- [x] Project persisted unresolved conflicts, reconciliations, uncertainties, information gaps, unanswered questions, follow-up links, and flagged care events into open loops without inventing owners, deadlines, or outcomes.
- [x] Persist immutable, person-scoped assessment snapshots; deduplicate semantically unchanged reassessments; retain history and return a projection diff when persisted records change.
- [x] Add a bounded source-linked situation trajectory from persisted timeline, events, facts, observations, caregiver contexts, decisions, and outcomes. Event time and record time are kept distinct; entries with no recorded time remain unanchored.
- [x] Explicitly label the trajectory as chronology only; temporal ordering does not establish causation.
- [ ] Current-main CI must pass for the trajectory test and current assessment code before this change is verified.
- [ ] Formal person-specific baseline model, robust comparable-observation change metrics, persistence/reversal classification, trajectory gap detection, and historical state-at-time reconstruction remain incomplete.
- [ ] Capability metadata is coverage reporting, not proof that every listed domain has a complete reasoning engine.

### T. Caregiver-facing situation orientation — PARTIAL
- [x] Workspace orientation requests a fresh backend reassessment on entry; the backend is responsible for semantic deduplication.
- [x] The UI displays persisted record coverage, open-loop count, a bounded recent trajectory, epistemic status, recorded temporal basis, and a no-causation warning.
- [x] Situation-assessment retrieval failure does not suppress the existing saved-care view; the assessment panel is omitted when unavailable rather than fabricated.
- [ ] Current-main frontend build and test evidence is pending for the latest UI change.
- [ ] Add source-detail navigation from each trajectory item, explicit current-versus-baseline comparison, assessment history/diff UI, accessible open-loop lifecycle actions, and end-to-end browser/API verification.

### U. Current implementation evidence added in this work — UNVERIFIED until current-main CI completes
- [x] Backend implementation commit: [evidence-linked situation trajectory projection](https://github.com/getmycareos-star/SolenOS_backend/commit/734ea571d94a9eb54c897206555c83b13717c31c).
- [x] Backend regression-test commit: [verify persisted trajectory and causal boundary](https://github.com/getmycareos-star/SolenOS_backend/commit/92a79e54ae8612db2aaa6f6a17b0e4c1fa846c4b).
- [x] Frontend UI commit: [show persisted trajectory and open loops](https://github.com/getmycareos-star/SolenOS-landing/commit/a3a9eccfa9e31837d4eae69d230d9ea3c706c9f2).
- [x] Frontend freshness commit: [reassess persisted evidence on workspace entry](https://github.com/getmycareos-star/SolenOS-landing/commit/69d13cac9e54a8614b99234d254be7acff1c27d5).
- [ ] Passing CI for the exact latest backend and frontend commits is required before marking these additions verified.


### V. Claim-level evidence assessment and source-text immutability — PARTIAL pending exact-current-main CI
- [x] Backend migration: [versioned evidence claim assessments](https://github.com/getmycareos-star/SolenOS_backend/commit/046bdd446873493f237b6304c3dad9bbcf1025cf).
- [x] Backend API: [scoped claim assessment lifecycle](https://github.com/getmycareos-star/SolenOS_backend/commit/58fbe80cf06b4bbaad7d08d1425c386548afa15d).
- [x] Backend tests: [source passage, assessment versioning, and person isolation](https://github.com/getmycareos-star/SolenOS_backend/commit/8c4bf774f6c35ab8290575569df67aa8bd1109b6).
- [x] Frontend: [claim assessment panel](https://github.com/getmycareos-star/SolenOS-landing/commit/a97c9036d0eb223366bb0e0ce7b48cd69a4ae934), [LCR integration](https://github.com/getmycareos-star/SolenOS-landing/commit/a593937cdcc31275004474fbfd1a91a35d18d138), and [regression contract](https://github.com/getmycareos-star/SolenOS-landing/commit/70bfae5b19b70ac1afffa2f100e6bbebf22a867e).
- [x] Frontend checks passed on the panel commit and LCR integration commit; frontend validation passed on the contract commit.
- [ ] Earlier backend CI exposed two real issues: the migration graph test expected the previous head, and legacy migration setup pre-created the assessment table. The head assertion and migration were corrected; re-run and inspect current-main backend test plus PostgreSQL migration jobs before treating this subsystem as verified.
- [ ] Claim lifecycle still lacks a complete cross-claim dependency graph, a target claim link for supersession, full conflict-scope resolution, and full end-to-end browser/API test evidence.


## Latest main-only hardening pass — 2026-10-29

This pass made targeted fixes after inspecting the actual repository tree and workflow definitions. These are implemented on `main`; no pull request was changed.

- Corrected `backend/tests/test_migration_graph.py` to require the latest connected Alembic head, `20261029_11_cov_prov`, instead of the stale `20261029_09_obs` head. The test also asserts the coverage immutability and change-coverage provenance revisions are reachable from the graph.
- Updated `.github/workflows/postgres-migration-validation.yml` to assert the same current head in both fresh-schema and legacy-backfill upgrade paths.
- Corrected the frontend type-check blocker in `src/components/mvp-workspace/ChangeIntelligencePanel.tsx`: a duplicate block-scoped `detail` declaration prevented TypeScript validation before any evidence-specific checks could run.
- Hardened `src/components/EvidenceReviewPanel.tsx` to reject an LCR-provided person scope that differs from the authenticated anonymous session scope. Added a regression assertion to `scripts/verify-evidence-grounding-contract.mts`.

### Verification state for this pass

- Backend migration-head correction commit: [449f427](https://github.com/getmycareos-star/SolenOS_backend/commit/449f4272074f72fb9a0db5b17c620c6a835337ea)
- PostgreSQL workflow head correction commit: [07b3afd](https://github.com/getmycareos-star/SolenOS_backend/commit/07b3afd449ffabb9f1702f2602bda48f8e4ca078)
- Frontend LCR scope guard commit: [a316c6a](https://github.com/getmycareos-star/SolenOS-landing/commit/a316c6aa4de090e80f6130d065d0de3976dae57e)
- Frontend scope regression assertion commit: [d950003](https://github.com/getmycareos-star/SolenOS-landing/commit/d950003f2d97b6807f37afae5a01486a38a6841f)
- Frontend TypeScript duplicate-declaration fix: [d3862b9](https://github.com/getmycareos-star/SolenOS-landing/commit/d3862b9e5f581892b66a69246e39920c8255378d)
- The prior frontend run at commit `3a05118` failed at TypeScript checking because of the duplicate declaration above. The fix is committed, but its new workflow run has not yet completed.
- At the time of this update, backend test/validation and PostgreSQL migration workflows are queued; no successful current-head result is claimed.
- The source-integrity hash covers the stored UTF-8 source text only. It does not authenticate the original document, photo, audio, or binary file.
- The 18 capability groups remain **PARTIAL or UNVERIFIED** until their individual gaps and end-to-end proof listed above are closed. This ledger intentionally does not claim complete implementation.



### Additional CI-driven migration corrections

The PostgreSQL workflow exposed two concrete migration defects, which were corrected on `main`:

- The change-coverage migration attempted to add columns that already existed in some schema paths. It now checks for the `changes` table and adds only missing columns, preserving existing data.
- The first revision identifier exceeded Alembic's default PostgreSQL `alembic_version.version_num VARCHAR(32)` limit. The canonical revision ID is now `20261029_11_cov_prov` (20 characters), and the migration graph test and PostgreSQL workflow use that exact ID.

Commits:
- [Idempotent coverage-provenance migration](https://github.com/getmycareos-star/SolenOS_backend/commit/c42b1b308d958a5aaf8d30fa81454f9c15a4dfff)
- [Compact Alembic revision ID](https://github.com/getmycareos-star/SolenOS_backend/commit/dbded0b7e9c32162c59f03861c20dbba2a20bbd5)
- [Migration graph assertion update](https://github.com/getmycareos-star/SolenOS_backend/commit/cc87967032709362456e05defdcad41cb7f68c0a)
- [PostgreSQL workflow revision update](https://github.com/getmycareos-star/SolenOS_backend/commit/dd66a1a5fb906e1010f123f545bc794125f3450a)

The failing run that revealed these defects is [PostgreSQL migration validation run 40859766335](https://github.com/getmycareos-star/SolenOS_backend/actions/runs/40859766335). A corrected PostgreSQL migration validation run succeeded at [run 40859971827](https://github.com/getmycareos-star/SolenOS_backend/actions/runs/40859971827), commit [dd66a1a](https://github.com/getmycareos-star/SolenOS_backend/commit/dd66a1a5fb906e1010f123f545bc794125f3450a). This verifies that workflow's fresh PostgreSQL upgrade and subsequent migration checks for that commit; backend test-suite success remains separate and pending.


### Frontend verification and deployment boundary

- Frontend checks succeeded on current frontend `main` commit [d3862b9](https://github.com/getmycareos-star/SolenOS-landing/commit/d3862b9e5f581892b66a69246e39920c8255378d): [run 40859533079](https://github.com/getmycareos-star/SolenOS-landing/actions/runs/40859533079).
- Frontend validation (TypeScript, production Next.js build, and configured continuity/safety checks) succeeded on the same commit: [run 40859533053](https://github.com/getmycareos-star/SolenOS-landing/actions/runs/40859533053).
- Netlify deployment did **not** happen: [run 40859533059](https://github.com/getmycareos-star/SolenOS-landing/actions/runs/40859533059) stopped because the required Netlify credentials are not configured. This is a deployment blocker, not a successful deployment.
- The latest backend test suite and validation runs for the documentation-updated current backend `main` are still queued at this point; do not infer they passed from the PostgreSQL migration workflow.



## Exact-main verification update — 2026-10-29 14:20 UTC

**Verified backend main SHA:** `511f16a62155a04ff04783b385493d7a49135afb`  
**Latest commit:** `Match evidence-reference tests to non-enumerating 404 validation`

Evidence:
- [Backend tests — PASS](https://github.com/getmycareos-star/SolenOS_backend/actions/runs/40880944452) on the exact SHA above. The full backend test job and measured uncertainty benchmark completed successfully.
- [Backend validation — PASS](https://github.com/getmycareos-star/SolenOS_backend/actions/runs/40880944505) on the exact SHA above. Backend tests, compile and ASGI startup/health steps passed; the container-build smoke job also completed successfully.
- The PostgreSQL migration job in [Backend tests run 40880944452](https://github.com/getmycareos-star/SolenOS_backend/actions/runs/40880944452) passed on that exact SHA. It upgraded a fresh PostgreSQL database and the legacy caregivers schema to Alembic head, verified expected schema/constraints, and passed the real HTTP + PostgreSQL identity/persistence E2E step.
- Earlier intermediate commits `61ac5178e0f53e20cfd987d274dbc0434fc2abd4` and `5d653c570ec0000b62df0f6c75790ca39ffb48c6` had failing runs; the later SHA above passed. Do not cite the earlier failures as current status or erase them from history.

**Scope of this proof:** these runs prove the configured automated checks passed for backend main at the stated SHA. They do not prove every capability in the 18-group inventory is complete, that the live Railway deployment is running this SHA, that all media are authentic, or that every user-facing flow has been browser-tested against production.

### Remaining implementation gaps that must stay visible

- Source-family discovery is not yet automatic: copied/forwarded/shared-origin relationships are persistable and near-duplicate candidates are generated, but candidate similarity does not establish common origin.
- Task-specific confidence calibration has not been supplied; unsupported numeric confidence remains unavailable.
- Full claim-dependency invalidation and automatic re-review when source evidence changes are incomplete.
- A universal typed link across every event, claim, observation, decision, outcome, handoff and review target is not yet proven complete; current modules use several existing relationship fields and specialized link tables.
- Automated document/media authenticity and tamper detection cannot be claimed from source-text hashes. Original upload byte hashes are checked for stored-upload integrity, not authenticity of the originating author or capture.
- Formal baseline/comparable-window change measurement, persistence/reversal classification, and state-at-time reconstruction remain partial.
- Reviewer authority and professional verification need policy-backed authorization, not a caller-provided label.
- Current frontend main is newer than the previously passing frontend checks. Its in-progress runs must finish before exact-head frontend verification is claimed. The Netlify deploy workflow has previously failed because deployment credentials were unavailable; a green frontend build is not a live deployment.

No item above is promoted to COMPLETE based only on this verification run. The 18 groups remain PARTIAL/UNVERIFIED where their individual acceptance criteria and end-to-end proof are still open.
## Exact-main verification — 2026-10-29

Backend SHA: `afcf9e7e08f1c052eb7ce737f29a404d223ae43c`
Frontend SHA: `f0fb5da7fe38f6b63771ea8141bf1644a33244de`

- Backend test and PostgreSQL migration checks passed: https://github.com/getmycareos-star/SolenOS_backend/actions/runs/40882581771
- Backend test and container-build checks passed: https://github.com/getmycareos-star/SolenOS_backend/actions/runs/40882581643
- Frontend checks passed: https://github.com/getmycareos-star/SolenOS-landing/actions/runs/40882659788
- Frontend build and tests passed: https://github.com/getmycareos-star/SolenOS-landing/actions/runs/40882659595
- Netlify deployment did not complete because deployment credentials are not configured: https://github.com/getmycareos-star/SolenOS-landing/actions/runs/40882659487

The 15-case uncertainty benchmark reported 15 passed, 0 failed (100.00% for that benchmark only). The situation assessment now fingerprints its bounded person-scoped source view and reports when the source view changed since assessment; high-impact conclusions require human review. These checks do not prove that the live Railway service is serving the tested backend SHA or that Netlify deployed the frontend.

Automatic source-family discovery, full dependency invalidation/re-review, universal typed cross-module links, task-specific confidence calibration, professional-authority policy, formal comparable-window trajectory analysis, and authentic-origin verification remain partial, unverified, or blocked. No capability group is marked complete solely because these workflows passed.



### Latest evidence-grounded claim impact increment — 2026-10-29

- Backend commit [claim assessment impact endpoint](https://github.com/getmycareos-star/SolenOS_backend/commit/f28562fb9cc46c9bc89a5b019f7dba11ca8b7835) adds a person-scoped, read-only endpoint that checks for missing assessments, claim evidence added after the latest assessment, unavailable previously assessed evidence, newer declared prerequisite assessments, and unresolved matching conflicts. It does not auto-resolve conflicts or claim clinical truth.
- Backend commit [impact scope/review regression test](https://github.com/getmycareos-star/SolenOS_backend/commit/1988ba1afbd856186a80fc888e9866e66ca289c1) adds a test for the unassessed review gate and cross-record claim denial. The test result must be confirmed in Actions before this is marked verified.
- Frontend commit [connect impact review to the LCR claim panel](https://github.com/getmycareos-star/SolenOS-landing/commit/637d5f1e96995ace0ae8ff520c5295f14e335e21) retrieves and displays persisted impact results, reasons, missing/unassessed evidence IDs, changed prerequisite claims, and unresolved conflicts. Failed reads explicitly do not imply the assessment is current.
- Frontend commit [assert impact workflow contract](https://github.com/getmycareos-star/SolenOS-landing/commit/147eeaae6a8d9720ad5fedee8b166b77a18324bf) checks the UI connection and interpretation limits.
- [ ] Current-main CI for the backend test commit and both frontend commits must pass. This endpoint is a deterministic review trigger, not a full semantic claim validator; policy-driven expiry, complete source freshness checks, and dependency-wide automatic invalidation remain incomplete.
## Latest shared-provenance implementation increment — 2026-10-29

- [x] Added bounded same-person lineage closure: [loader](https://github.com/getmycareos-star/SolenOS_backend/commit/f2a2a8e5f704975ac75f26bebeb99b1c5022a752) and [depth-bound reporting](https://github.com/getmycareos-star/SolenOS_backend/commit/40272176135f15ce8a1c7d08f3f1514aa4d99c27), refined to use reflected schema columns for legacy/partial-schema compatibility in [the compatibility fix](https://github.com/getmycareos-star/SolenOS_backend/commit/f2a2a8e5f704975ac75f26bebeb99b1c5022a752).
- [x] Wired the closure into [LCR context](https://github.com/getmycareos-star/SolenOS_backend/commit/ae454a5f9ffff4e0795903147f375ceadd3a4b04), [uncertainty analysis](https://github.com/getmycareos-star/SolenOS_backend/commit/87cead2ce300b0218d8a2ba912912f1c774e3f65), [appointment preparation](https://github.com/getmycareos-star/SolenOS_backend/commit/7a24dba7d5d6b3974c6b8f1c625f2b170b663c6d), and [handoff drafts](https://github.com/getmycareos-star/SolenOS_backend/commit/aaea2eea5ae95786f739a718e846dcff34d164df).
- [x] Added regression coverage for [unselected ancestor lineage and person isolation](https://github.com/getmycareos-star/SolenOS_backend/commit/f33153a9396f1d4243a99132a6fae08f40f70c27), [the authenticated uncertainty API's corroboration count](https://github.com/getmycareos-star/SolenOS_backend/commit/a9981f06022c4d489655ccec3ef74766da9bfb24), and [handoff shared-source lineage](https://github.com/getmycareos-star/SolenOS_backend/commit/1aa7541485b470b69ad95384f706399afb367313).
- [ ] **Verification pending:** the current-main backend test and PostgreSQL migration workflows must pass on the exact latest SHA. Older workflow failures from before the reflected-schema compatibility fix are not counted as passes.
- [ ] Still missing: automatic source-family discovery from external provenance, a canonical attempted/failed/no-corroboration state model, semantic claim entailment validation, and exhaustive concurrency/DB-failure/rollback tests across all four workflows.
- This increment does not change the overall A–R classification: no capability group is declared fully complete.
## Latest temporal reconstruction and conflict audit increment — 2026-10-29

- [x] Added a person-scoped as-of reconstruction endpoint for one target's persisted `care_state_revisions`: [route](https://github.com/getmycareos-star/SolenOS_backend/commit/46a46b1199b17a9ecabc6eb6053e5ffca5a3e359), [UTC normalization](https://github.com/getmycareos-star/SolenOS_backend/commit/711327eeb21c526874ad4b12fe9d025dc43de376), and [historical-state/person-isolation regression test](https://github.com/getmycareos-star/SolenOS_backend/commit/915bd1337f4390ae4941cfbbc1a0fbca6f15e0c3).
- [x] Added a PostgreSQL and SQLite append-only guard for conflict-resolution history in migration `20261029_22_conflict_hist`: [migration](https://github.com/getmycareos-star/SolenOS_backend/commit/5b6823e667cc85331053b065bca74d94af5a527b).
- [x] Added PostgreSQL direct-SQL mutation rejection and canonical-head checks: [workflow](https://github.com/getmycareos-star/SolenOS_backend/commit/0dbf31170c6534fe6cde1cff0ce219fe0ceed0b3), [revision-ID correction](https://github.com/getmycareos-star/SolenOS_backend/commit/2b3f254067f9e9dc68a15d8a11d12a42a028a1ce), and [migration graph assertion](https://github.com/getmycareos-star/SolenOS_backend/commit/32f5849be63a834892342a4ec17a4c98911161a9).
- [x] PostgreSQL migration workflow passed at commit [`2b3f254`](https://github.com/getmycareos-star/SolenOS_backend/actions/runs/40894632632), including the `trg_conflict_resolution_events_immutable` direct-SQL mutation rejection step.
- [ ] The historical reconstruction route and Companion lineage-propagation regression are still waiting for backend tests/validation on the exact latest `main` SHA. This migration workflow result is not being represented as a pass for those later code changes.
- [ ] The new endpoint reconstructs one target from recorded revisions; it does not yet rebuild every domain's complete cross-record state at arbitrary historical instants. Full multi-domain historical reconstruction remains partial.


## Direct-main implementation slice — domain-specific evidence freshness (2026-10-29)

**Scope:** backend and frontend `main` only. No PR branch was modified.

- Backend model: [persist versioned freshness policies and assessment history](https://github.com/getmycareos-star/SolenOS_backend/commit/9fc323d70dad342313e4932289a5943b5c7241c3).
- Backend API: [add scoped policy and assessment workflows](https://github.com/getmycareos-star/SolenOS_backend/commit/9ab844f5517871083ccf3843b3805abaf261631e).
- Migration: [add freshness policy schema and immutability](https://github.com/getmycareos-star/SolenOS_backend/commit/95e409cc9cf12d1741e6aa390638bd639a22f1c0); [make upgrade idempotent for pre-created schema](https://github.com/getmycareos-star/SolenOS_backend/commit/788d6f43b5f35a2bc698289d5a69289b7ad276a2).
- Backend tests: [policy lifecycle, unknown timestamps, isolation, and append-only behavior](https://github.com/getmycareos-star/SolenOS_backend/commit/506e6b7fccdb81ec636b233a2dd0466c3d4f3ee9).
- Frontend: [connect domain policies and assessment history to LCR evidence review](https://github.com/getmycareos-star/SolenOS-landing/commit/bd0fd93d78580daa3b98e4c90a7ec1860719603d); [verify the workflow contract](https://github.com/getmycareos-star/SolenOS-landing/commit/2b18a300a3d13c1c7b1e3e6d04cea3e04af23903); [fix type declarations after CI exposed escaped newline characters](https://github.com/getmycareos-star/SolenOS-landing/commit/f6ae714623e1489147877328e13bad4ea9389f3b).
- Verification rule: the failed first PostgreSQL run identified duplicate-table creation when legacy schema paths pre-create current ORM metadata. The migration was changed to validate/reconcile existing tables and create missing indexes/triggers only. The corrected run and all exact-current-main workflows must pass before this work is marked verified.

This slice does **not** close the full evidence capability map. Groups A–J and L–R retain their existing partial/missing/verification states unless separately proven by current-main integration evidence.

## Direct-main security increment — safety escalation evidence scope (2026-10-29)

- [x] Require a valid server-issued bearer session for safety escalation creation, listing, and update.
- [x] Reject caller-selected person_id / affected_person_id values that differ from the authenticated care record.
- [x] Validate each linked evidence ID against the same authorized person; reject duplicate IDs and bounded-list overflow.
- [x] Scope escalation updates by both escalation ID and authenticated person; do not reveal another care record's escalation.
- [x] Derive reviewer attribution from the authenticated caregiver instead of trusting a caller-supplied reviewer label.
- [x] Add an integration regression test for authenticated creation, cross-person read/update denial, foreign evidence rejection, forged person scope, and missing bearer credentials.
- [ ] Verification pending: run the new regression test and full backend validation on the exact latest main SHA. This hardens the escalation endpoints only; it does not establish that every safety-related endpoint is authorization-complete.

## Direct-main claim-grounding verification increment — 2026-10-29

- [x] Add API-level coverage for all ten explicit claim statuses: supported, partially supported, contradicted, unverified, uncertain, conflicting, missing evidence, stale, superseded, and withdrawn.
- [x] Verify claim assessments are versioned and historical versions remain retrievable rather than overwritten.
- [x] Verify substantive support/contradiction relationships require source passages that are exact substrings of persisted same-person evidence; paraphrases and missing passages are rejected.
- [x] Verify supported/contradicted/conflicting statuses require their explicit matching relationship types and conflicting status records both supporting and contradicting relationships.
- [ ] Verification pending: run the new API regression test and full backend suite on the exact latest main SHA. This is test coverage committed to main, not a claim that semantic entailment or every claim lifecycle is complete.

## Direct-main clarification workflow increment — 2026-10-29

- [x] Suppress only exact normalized duplicate questions that remain open for the same authorized person, subject, and claim.
- [x] Do not use broad semantic similarity as proof that two questions are equivalent.
- [x] Permit a new question after the previous question has been answered; suppression is not permanent and does not erase answer history.
- [x] Add an API regression test for duplicate suppression and re-asking after an attributed answer.
- [ ] Verification pending on the exact latest main SHA. This is narrow duplicate suppression, not a completed automatic evidence-sufficiency or stale-answer engine.

### W. Companion claim-by-claim source references — PARTIAL

- [x] Add a versioned claim-provenance contract to Companion responses. Each displayed statement receives only the saved source records whose stored wording contains that statement; unmatched statements have no source references and are explicitly marked as not matched.
- [x] Resolve matched care entries to their original linked notes/documents and expose event time, record time, reporter, and caregiver who entered the record when those details are available.
- [x] Persist the claim/source snapshot with the assistant conversation message and return it through idempotent replay and conversation history.
- [x] Connect the Companion UI to the backend response. The caregiver sees the source beside the particular statement, supporting notes/documents, event and recording times, and a plain-English warning for unmatched statements. Internal record IDs and generic source-ID lists are not displayed.
- [x] Do not count duplicate source references as independent corroboration. Exact repeated source wording is identified, and caregiver-reviewed source relationships are shown as same-origin, separately reported, or not checked. No relationship is invented when no review exists.
- [x] Keep corrected observation history visible. A replaced observation is shown as earlier history, not current support; the current observation can show the earlier wording and correction reason.
- [x] Reuse the existing append-only Companion decision history for caregiver accept/correct/reject actions. It retains the reviewer, decision, reason or correction context, and resulting care-record revision when accepted.
- [x] Add focused tests for exact wording matches, unrelated-source exclusion, paraphrase abstention, duplicate-source handling, and preservation of linked original document details; add frontend contract assertions for the connected display.
- [ ] Exact-current-main backend tests and frontend validation must pass before this slice is considered verified.
- [ ] Exact wording matching is intentionally conservative. It does not prove semantic entailment for paraphrases or aggregate statements (for example, a count across multiple incidents); those statements remain unsupported until a stronger validated claim-to-source assessment is available.
- [ ] Extend the same claim-level contract to appointment, handoff, professional summary, document Q&A, and other Qwen outputs; verify correction-triggered re-review and caregiver approval audit records across every workflow.

## Workstream 2 extension — claim validation and correction propagation (2026-11-12)

- [x] Validate monthly unsteadiness counts against person-scoped, dated care events. Only explicitly recorded event statuses are counted.
- [x] Deduplicate repeated event references that share evidence, have identical wording at the same time, or have a caregiver-reviewed shared-origin relationship.
- [x] Withhold totals when same-day reports may be duplicates, when linked source observations were corrected, or when the source window is incomplete.
- [x] Do not turn an empty search into a zero-incident claim. No matching records means no confirmed total.
- [x] Give Companion the validated count before generation and check the generated numerical statement against the same count afterward.
- [x] Carry claim-specific source references through background Qwen jobs, LCR interpretation, Companion messages, handoff drafts, and Delta Engine findings and summaries.
- [x] Enrich references with source labels, event and recording times, reporter/recorder attribution, original notes/documents, and structured observations where available.
- [x] Keep unsupported Delta findings and summary statements explicitly unsupported; a source quote alone does not prove clinical truth, causation, or independent corroboration.
- [x] Add source-observation history to handoff fingerprints so a correction makes a prepared handoff stale.
- [x] Reconcile care intelligence when a new or corrected source observation is saved; return a correction receipt and persist an audit event listing directly affected and downstream dependent claims.
- [x] Recompute claim-assessment impact through the complete dependency chain when a source observation is added or corrected.
- [ ] General semantic entailment across arbitrary paraphrases, topics, and date windows remains out of scope for this bounded implementation. Unsupported statements must stay visibly unsupported until a separately validated rule is added.
- [ ] Full execution of the backend and frontend test suites remains required before declaring the workstream verified.
## Direct-main implementation work — 2026-11-24: Companion claim grounding

**State: Implemented, not yet verified.**

- [x] Add a conservative material-care-claim classifier over existing claim provenance; reject unmatched material claims in the Companion response acceptance path.
- [x] Resolve candidate source records against persisted, same-person event/evidence/document/appointment/handoff rows before they can support claims.
- [x] Normalize shared LCR source-type names and LCR event/evidence context prefixes before source enrichment.
- [x] Preserve source attribution, epistemic status, event time, and recording time where available; reject matches that strip explicit attribution, negation, or uncertainty.
- [x] Support short exact source quotations only when the surrounding response explicitly attributes the quote; distinguish this validation basis in claim provenance.
- [x] Strengthen Companion and repair instructions to preserve exact source wording and qualifiers for material care facts.
- [x] Add regression tests for paraphrase rejection, attribution preservation, exact attributed quotes, source-type parsing, and cross-person/unresolved source IDs.
- [ ] Run test_claim_provenance.py and test_companion_response_contract.py on the exact current backend main SHA and inspect their actual CI results.
- [ ] Run the complete backend suite and PostgreSQL validation on the exact current backend main SHA.
- [ ] Run real Qwen inference acceptance and inspect caregiver-visible outputs. The new exact-quote contract is not a semantic entailment engine; unsupported paraphrases fail closed until a deterministic source-bound representation can support them.

This increment does not complete claim-level semantic entailment, full historical reconstruction, evidence freshness, longitudinal change analysis, source-family discovery, authorization/failure coverage, or live-model acceptance. Those remain open under capability groups A–R.
## Direct-main historical projection increment — 2026-11-24

**Status: Implemented, verification pending; overall historical LCR coverage remains partial.**

- The bounded as-of projection now includes append-only evidence-review and claim-assessment events in addition to CareStateRevision snapshots.
- Both streams are filtered by the requested historical instant and joined to same-person persisted evidence or care assertions.
- Claim-assessment evidence links are revalidated against the requested person's persisted evidence; foreign links are withheld.
- Reviewer identifiers are returned only when the caregiver belongs to the same care record. Unverified reviewer attribution is explicitly marked.
- Missing or incomplete review-history schemas are reported as unavailable rather than silently treated as empty.
- Regression coverage was added for historical cutoffs, cross-person review/assessment isolation, reviewer-scope redaction, and evidence-link filtering.
- Exact-current-main backend and PostgreSQL execution evidence remains pending. The endpoint continues to report partial revision-history coverage and is not a complete historical Living Care Record reconstruction.

### Additional Phase 2/3 increment — append-only freshness and completeness history

- The bounded as-of projection now also includes person-scoped freshness and completeness assessments, their policy versions, assessment times, rationale, and semantic-sufficiency status.
- Freshness assessments are joined to same-person evidence and freshness policies.
- Completeness assessments are joined to same-person completeness policies; evidence links and supported subject IDs are revalidated against same-person persisted rows. Unknown subject types and foreign subjects are withheld.
- Reviewer IDs are checked against caregivers belonging to the requested care record.
- Missing/incomplete schemas remain explicitly unavailable; the overall reconstruction status remains partial.
- Regression coverage was extended for historical cutoffs, foreign evidence links, foreign subjects, and freshness/completeness assessment retrieval.
- Exact-current-main backend and PostgreSQL test results remain unobserved; these changes are implemented but not yet verified.

### Phase 5 increment — explicit source-family lineage for trend counts

- The existing distinct-event aggregation now receives additional same-origin pairs derived from explicit evidence parent-child lineage and exact matching original-source references.
- Identical source-text hashes alone are deliberately not treated as proof of shared origin; independently authored records can contain identical wording.
- Existing human-reviewed EvidenceSourceRelationship pairs are retained only when both evidence IDs resolve to persisted evidence belonging to the same person.
- Regression tests cover parent-child lineage, exact original-source references, identical text hashes without lineage, and duplicate incident-count suppression.
- This improves one existing trend aggregation path; automated source-family discovery across every source type and all trend consumers remains incomplete. Exact-main test execution remains pending.

- **Implementation refinement:** the monthly unsteadiness aggregate now reuses the existing bounded, person-scoped evidence-lineage loader and lineage builder rather than maintaining a separate source-family implementation. It fails closed when the lineage closure is truncated or any referenced evidence ID cannot be resolved to the same person's record. The shared lineage service now also honors the explicit copied_or_same_origin status.

- Additional historical projection coverage now preserves source-attribution snapshots, policy domain/purpose and policy rationale, and same-person claim supersession links. A regression scenario covers Monday observation, Wednesday correction, and a Friday-arriving document about an earlier Sunday event; it asserts what was knowable at Tuesday, Thursday, and Saturday cutoffs. These tests are added but have not been executed on the exact current main SHA.

- Database integration coverage has been moved into the PostgreSQL-only test suite (test_messy_care_1000_api_postgres.py); temporary SQLite-only integration tests were removed. The PostgreSQL test now covers historical review/freshness/completeness streams, supersession links, same-person source enrichment, and Monday/Wednesday/Friday as-of cutoffs. Execution is still pending.

- The two PostgreSQL historical-reconstruction acceptance tests are now explicitly invoked by the backend-tests workflow's PostgreSQL job. They are not left as unselected or SQLite-only test files. The workflow run outcome for the exact current main commit is not available through the connector used in this session.
- PostgreSQL acceptance coverage now exercises the deterministic Companion claim validator against a persisted same-person event: an exact attributed source quote is accepted and an unsupported mobility-worsening paraphrase is rejected. Real Qwen generation remains a separate live-inference gate.

- Companion now returns the existing deterministic low-capacity support response mode when a Qwen answer remains unsupported after the bounded repair attempt. The rejected model text is not returned as the caregiver answer; the response is marked ai_generated=false, grounding_status=insufficient_evidence, and no LCR write occurs. A separate direct safety fallback is used for critical messages. The frontend already recognizes this response mode, so no frontend change was needed. Regression assertions were updated; execution remains pending.


## Intelligence Engine direct-main increment — 2026-12-06

**State: implemented in source; exact-main verification pending. Do not mark the broader Intelligence Engine complete.**

- [x] Add bounded reverse claim-dependency impact traversal with deterministic paths, cycle detection, and explicit edge/node/depth truncation status.
- [x] Expose an authenticated same-person claim impact projection with latest known assessments and no automatic invalidation.
- [x] Add a person-scoped relationship projection over versioned care-record relationship rows.
- [x] Validate both relationship endpoints against canonical same-person records before classifying a link as active.
- [x] Preserve endpoint descriptions and event/record times for the model and caregiver current-care projection.
- [x] Preserve relationship version history and retractions; do not interpret association as causation.
- [x] Add historical decision/outcome understanding that keeps decisions, intended outcomes and reported outcomes separate.
- [x] Validate decision parent, evidence and event references against the same care recipient.
- [x] Only create missing-outcome follow-up candidates when bounded decision and outcome history is complete; keep truncated history explicitly partial.
- [x] Add a separate bounded (maximum 200 rows per source) full-history decision/outcome read for current-care follow-up evaluation.
- [x] Add plain-English caregiver UI for complete relationship links and decisions that need an outcome check.
- [x] Preserve structured observation source passage, source spans, negation, hedging, ambiguity and observation frame in claim provenance.
- [x] Validate optional source-span coordinates against exact persisted evidence text during claim assessment.
- [x] Reject supporting claim assessments that drop structured observation negation, hedging or ambiguity, or refer only to superseded observation passages.
- [ ] Run focused claim-provenance and historical-understanding tests on the exact final main SHA.
- [ ] Run PostgreSQL relationship endpoint isolation, decision/outcome continuity, and claim-assessment qualifier/span integration tests on the exact final main SHA.
- [ ] Run complete backend CI, PostgreSQL migration validation, backup/restore, and frontend browser/type checks on exact final SHAs.
- [ ] Validate real Qwen outputs and caregiver-visible summaries against messy multi-caregiver dementia scenarios.
- [ ] General semantic entailment across arbitrary paraphrases, complete causal inference, full historical reconstruction and automated dependency-wide invalidation remain incomplete.
