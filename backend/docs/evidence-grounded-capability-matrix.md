# Evidence-grounded intelligence capability matrix

**Scope:** SolenOS backend and frontend `main` only. No pull request branch is part of this work.

**Status rule:** A code path or test file alone does not qualify a capability as complete. "Implemented, verification pending" means the implementation is present but the exact current `main` commit has not yet produced a completed passing workflow. "Partial" means a material part of the contract is not established end-to-end. This matrix must be updated as evidence changes; it is not a claim that all rows are complete.

## Current critical implementation slice

- A shared bounded provenance-closure loader follows explicit parent links, normalized original-source references, and persisted reviewed relationship edges without using text similarity as proof of common origin. It is person-scoped, has node/depth/relationship caps, and reports truncated retrieval as unknown rather than absent: `backend/app/services/evidence_lineage.py`.
- Exact matching stored source-text SHA-256 fingerprints now surface as `exact_content_duplicate_candidate` groups in authenticated uncertainty analysis. This does not assert common origin; it withholds the numeric independent-evidence count and requires source-independence review until resolved. Tests cover helper and API behavior.
- The shared loader is wired into uncertainty analysis, LCR context retrieval, appointment preparation briefs, and handoff drafts. The LCR projection also seeds lineage from evidence IDs referenced by bounded source records, not only the most recent evidence list.
- Regression coverage includes multi-hop lineage through an unselected ancestor, person-boundary isolation, the authenticated uncertainty API's independent-evidence count, and handoff shared-source projection: `backend/tests/test_evidence_lineage.py`, `backend/tests/test_uncertainty.py`, `backend/tests/test_handoff_drafts.py`, and `backend/tests/test_lcr_context_schema_cache.py`.
- These changes are committed directly to `main`. The exact current-main test and PostgreSQL migration runs must finish successfully before this slice is called verified; passing code-level tests does not establish all 18 capability groups are complete.
- Handoff summary attachment now validates each submitted source ID against a bounded allowlist of persisted care-record tables and the authenticated person's scope, rejects unknown/cross-person and ambiguous cross-table IDs, and stores the matching table names. This is existence/scope validation only: the snapshot explicitly records `semantic_grounding_status: not_automatically_verified`; caregiver review remains a client-declared attestation. Regression coverage was added in `backend/tests/test_privacy_delivery.py`.
- Appointment preparation includes person-scoped freshness assessments and policy version/rationale where available. Freshness schema failures must be disclosed as unavailable rather than silently treated as no assessments. Exact-current-main tests remain pending.

> **Freshness implementation update (2026-10-29):** New person-scoped immutable domain policy versions and append-only freshness assessments are wired to the LCR evidence review panel. The first PostgreSQL run exposed a duplicate-table path from pre-created ORM metadata; the migration has been made idempotent and the corrected exact-main run is pending. Do not mark group K complete until the latest backend, PostgreSQL migration, and frontend workflows pass. The complete A–R map remains partial.

## Capability groups A–R

| Group | Current classification | Existing implementation evidence | Material work still required before "complete" |
|---|---|---|---|
| A. Evidence identity and provenance | Partial; expanded in current slice | `backend/app/models/care.py`; migration `20261029_03_evidence_provenance.py`; evidence integrity endpoint in `backend/app/api/care_continuity.py`; shared projection in `backend/app/services/lcr_context.py` | Verify all ingestion/import/upload channels preserve author, reporter, collector, event time, collection time, original source and parent links; production persistence and source-document integrity remain distinct. |
| B. Evidence and knowledge classification | Partial | `Evidence.evidence_kind`, `Evidence.epistemic_status`; structured observation model and schema | Enforce a complete controlled vocabulary at every ingestion endpoint and verify reported/direct-observation distinctions end to end. |
| C. Source reliability and evidence quality | Partial | Persisted evidence review records and review API; policy-versioned criteria | No calibrated general confidence percentage; verify reviewer authority, criteria validation and immutable audit behavior across every review type. |
| D. Claim-level evidence grounding | Partial; added an API regression test covering all ten explicit statuses, append-only version history, and rejection of paraphrased/missing source passages | `EvidenceClaimAssessment`, claim assessment API, claim dependencies, assessment impact and history; `backend/tests/test_uncertainty.py` | Exact-current-main CI is pending; semantic entailment is not automatically verified by reference linkage, and dependency-wide invalidation/correction/withdrawal lifecycle remains incomplete. |
| E. Corroboration and source independence | Partial; explicit lineage and exact-content duplicate candidates implemented | `EvidenceSourceRelationship`; `load_evidence_lineage_scope`; exact hash candidate groups; uncertainty analysis; LCR context; appointment preparation; handoff drafts | Automated discovery from external source metadata and full claim/event/observation-level corroboration review remain incomplete; exact text does not prove common origin or independent witnessing. |
| F. Conflict comparison and resolution | Partial; audit history now has database-enforced append-only guard | `Contradiction`, `ContradictionResolutionEvent`, scope/time matching, `ConflictResolutionPanel`, Alembic revision `20261029_22_conflict_hist` | PostgreSQL migration and direct-SQL mutation rejection passed at commit `2b3f254`; full concurrent writer, failure rollback, and conflict-recurrence workflows remain unverified. |
| G. Structured observation extraction | Partial | `EvidenceObservation`, source spans, epistemic status, hedge/negation/ambiguity fields and append-only corrections | Validate extraction quality against real supported document formats and adversarial ambiguous/negated/temporal passages; do not infer unsupported values. |
| H. Fact/inference/report separation | Partial | uncertainty analysis, epistemic fields, Companion unsupported-claim guards, frontend grounding utilities | The runtime guards are not a proof of semantic correctness. Add workflow-level evidence-ID/source-span grounding tests for Companion and generated summaries. |
| I. Temporal reasoning and history | Partial; target-level and bounded aggregate as-of reconstruction endpoints now exist and the evidence UI can request the aggregate view | `CareStateRevision`; `GET /care-continuity/state-revisions/{target_type}/{target_id}/as-of`; `GET /care-continuity/state-reconstruction/as-of`; `EvidenceReviewPanel` | Aggregate reconstruction explicitly reports `partial_revision_history`; full historical LCR reconstruction still requires every source type/write path to emit durable revisions, plus late-arrival, approximate-time and correction-versus-new-event verification. |
| J. Duplicate and entity resolution | Partial | idempotent evidence ingestion; exact/near-duplicate candidates; source lineage | Add ingestion retry and concurrency tests against the real unique constraint; semantic matches must remain candidates and must not auto-merge people or records. |
| K. Completeness and freshness | Partial; domain policy, append-only history, LCR controls, and handoff/Qwen context integration implemented; exact-current-main verification pending | Scoped policy/assessment APIs, timestamp-kind provenance, freshness assessments in Companion context, Qwen output metadata, professional/family handoff source register | Decision-specific sufficiency, automatic change-triggered reassessment, all-consumer stale/unknown/unassessed propagation, and exact-current-main PostgreSQL/frontend pass evidence remain outstanding. |
- **K integration update (2026-11-19):** Appointment preparation now attaches the latest person-scoped linked evidence review, claim assessment, completeness assessment, and freshness assessment to source records; it exposes bounded retrieval coverage and explicit interpretation limits. Companion source citations now include the latest person-scoped evidence review per review type, with caregiver-facing outcome/rationale and the limitation that a source review is not independent confirmation. Regression tests cover person isolation, latest completeness state, and Companion citation metadata. These paths remain **PARTIAL / verification pending** until exact-current-main backend and browser/PostgreSQL workflows pass.
| L. Longitudinal change detection | Partial; exact subject-scoped observation coverage now feeds personal baselines and behavioural category comparisons; verification pending | `observation_coverage.py`, `baseline.py`, `behavioral_intelligence.py`, `change_detection.py`, `pattern_detection.py`; immutable coverage correction lineage; subject/domain exact-scope regression tests | Run matched-window, missing-observation, changing-report-frequency, correction-lineage, baseline-selection, reversal and sparse-history scenarios against PostgreSQL APIs. Do not treat report frequency as observation coverage. |
| M. Decision/outcome traceability | Partial; Open Loop outcome verification and contradiction reconciliation now require persisted same-person evidence IDs; exact-current-main workflows pending | shared LCR context includes decisions and outcomes; `backend/app/api/open_loops.py` validates cited evidence IDs at the API boundary; frontend Open Loop UI now requires explicit source selection for verify/reconcile; regression coverage in `backend/tests/test_open_loops.py`, `backend/tests/test_open_loop_benchmark.py`, and `scripts/verify-open-loops-ui.mts` | Verify each decision captures evidence available at decision time and each outcome links to actual completion/observation evidence; run the backend suite, Open Loop benchmark, PostgreSQL migration validation and browser E2E on the exact latest commits; avoid causal claims from timing alone. |
| N. Clarification and evidence acquisition | Partial implementation on main: caregiver projections require `necessity=necessary`, matching rationale and decision dependency in one source context, same-person persisted evidence, and a live source record matching the question subject. Resolved information gaps and reviewed/current stale assertions are suppressed. Exact duplicates are deduplicated per care subject and source claim. Critical questions bypass the limit; at most two ordinary questions are initially surfaced. Professional-directed questions are labelled as care-team confirmation, not caregiver answers. | `GET /api/v1/uncertainty/questions/recommended/{person_id}`; shared `has_valid_caregiver_necessity` gate; standard question list, situation context, appointment preparation, Companion prompt context and proactive notifications use the same ordering/deduplication/critical-plus-two selector; Companion is instructed to ask at most one focused question, respect the intended answerer, and not invent tasks when the queue is empty; notifications are re-ranked and obsolete queue notifications are closed; frontend consumes the server projection; 100-case synthetic API benchmark is a backend CI gate with 95% minimum precision/recall and explicit critical-preservation, two-ordinary-question, duplicate-suppression and cross-person-isolation assertions; cases cover unsupported evidence, missing dependencies, unassessed candidates and source lifecycle. | Not 9/10 verified. Tests have been added but not executed on the exact current main SHA; PostgreSQL production parity, real-model candidate quality, broad messy-care recall/precision, answer-event re-evaluation and caregiver usability remain unproven. |
| O. Integrity/security/governance | Partial; safety escalation create/list/update routes now enforce bearer-session person scope, validate linked evidence against that scope, and derive reviewer attribution from the authenticated caregiver | bearer-session scope, per-person filters, append-only records, source-text hash, migrations; backend/app/api/safety.py; test_safety_escalation_workflows_are_authenticated_and_person_scoped | Exact-current-main CI remains pending; continue adversarial authorization coverage across every safety endpoint, plus PostgreSQL concurrency, DB outage, rollback, backup/restore and migration tests. |
| P. AI grounding and explanations | Partial; runtime record-ID guard and durable typed Companion source references added; exact-current-main checks pending | Companion source references returned and persisted, visible in UI and history API; freshness policy context in Companion/Qwen/handoff workflows; appointment/handoff/notification IDs retained in Qwen output metadata | Runtime semantic validation of every factual output claim, citation, quote, freshness dependency, and claim scope remains incomplete; no claim of universal grounding verification. |
- **P integration update (2026-11-19):** Companion citation enrichment now carries the latest person-scoped source-review state for linked notes/documents into the claim provenance payload, and the caregiver UI renders that outcome and rationale beside the cited source. This improves review-state communication; it does not establish semantic entailment for every generated sentence or independent truth of the source report.
| Q. Frontend evidence workflows | Partial | `EvidenceReviewPanel`, `ClaimAssessmentPanel`, `ConflictResolutionPanel`, `ClarificationWorkflowPanel` connected through `src/components/mvp-workspace/LCRCurrentUnderstanding.tsx` | Exercise all workflows against real backend persistence and API errors; verify accessible source comparison, corrections, reopen history, retries and no false-success UI. |
| R. Verification and operations | In progress; not complete | backend tests, PostgreSQL migration workflow, frontend validation workflow, benchmark workflows | The prior PostgreSQL migration workflow failures exposed a too-long Alembic revision ID and a database/API circular import; both were addressed, but the exact latest-main migration, backend, and frontend runs are pending. Browser/API failure, concurrency, and full production workflow gates remain. Netlify deployment remains a separate gate. |
| S. Person Understanding Engine | Partial; deterministic seven-dimension LCR projection is integrated into backend retrieval, authenticated current-care API, Companion-safe context and caregiver Care Record UI; full-history functional independence and explicit person voice/choice attribution are composed; exact-main verification pending | `person_understanding.py` composes historical evidence, qualified baselines, identity/routines/priorities/preferences, communication and supported choice, functional ability profiles, wellbeing and behavioural findings, source relationships, decision/outcome traceability, missing information and conflicts; rechecks explicit person scope across nested projections; classifies semantic namespaced fields without opaque-ID guesses; preserves historical person words and suppresses AI interpretations as person expression; tracks independent engine/policy/taxonomy versions plus caregiver-scoped source fingerprints; stable same-day retrieval digests; bounded API and Companion serializers preserve epistemic limits under prompt pressure; plain-language progressive-disclosure UI; 30 mapped failure-mode contracts | Durable versioned PUE snapshots and complete historical source reconstruction are not implemented; verify private/shared caregiver visibility end-to-end, classification recall/false assignment on a labelled messy-care corpus, concurrent source changes and one exact-SHA LCR → PUE → Companion/API PostgreSQL/browser run. Validate caregiver usability/accessibility and the 2,000-observation cap. No production-readiness claim until exact-main tests, migrations, backup/restore, frontend typecheck and browser journeys pass. |

## Required release gates

1. **Shared-source corroboration:** exact duplicate text is only a duplicate candidate; explicit parent/source references and reviewed relationships define lineage. Similar wording is never proof of common origin or independence.
2. **Conflict lifecycle:** resolution and partial resolution require rationale and same-person evidence; each transition is appended to immutable history. Reopening must preserve previous resolution events.
3. **Temporal state:** event, observation, report, recording, ingestion and review times remain distinct. Historical reconstruction must use persisted versions, not current rows relabelled as history.
4. **Freshness/completeness:** a freshness or completeness result must cite its task/domain policy and assessment history; absent/unavailable is not a negative finding.
5. **Decision/outcome traceability:** decisions, completed actions, and observed/reported outcomes are distinct entities with explicit provenance.
6. **Grounded generation:** Companion, summary, appointment and handoff outputs must only assert what authorized retrieved records support; otherwise they disclose uncertainty or fail closed.
7. **Real verification:** current SHA, successful backend tests, PostgreSQL migration, container build, frontend validation/build and deployment evidence must be captured separately. Unit tests alone do not prove production end-to-end behavior.

## Known external blocker

At the latest observed frontend production workflow, the production build and validation passed but the Netlify deploy job failed at **"Fail clearly if Netlify credentials are not configured"**. This is a credential/configuration blocker, not proof of an application-code failure. It cannot be cleared by inventing or committing secrets; configure the required repository secrets in GitHub/Netlify, then rerun deployment.
## Direct-main Companion claim-grounding increment — 2026-11-24

**Status: Implemented in source; exact-current-main test and live-model verification pending. This does not close groups D, H, I, or P.**

- Companion response validation now constructs claim provenance before accepting a generated answer and rejects unmatched material care claims with a fail-closed response.
- Claim source candidates are retained only when their typed record IDs resolve to persisted rows scoped to the authenticated person's care record. Unknown, unresolved, and cross-person IDs are excluded.
- Context parsing maps shared LCR source types and LCR event/evidence prefixes to the source types used by the person-scoped enrichment path; reporter, epistemic status, source attribution, event time, and recording time are retained where supplied.
- Exact source matching now refuses to drop explicit attribution, negation, or uncertainty qualifiers. Short exact quotations are accepted only with explicit attribution framing and are recorded separately from whole-statement exact matches.
- Companion instructions now require exact wording and preserved attribution/time/negation/uncertainty for material care facts; unsupported paraphrases must not be presented as established facts.
- Regression coverage was added for unsupported paraphrases, attribution preservation, attributed exact quotes, source-type mapping, unresolved/cross-person source IDs, and fail-closed Companion responses.
- **Verification limitation:** the GitHub connector available in this session exposed Railway commit statuses but not push-triggered GitHub Actions check runs or logs. The tests were committed and the push workflows are configured, but their results have not been observed here. Live Qwen acceptance remains unverified.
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


### Direct-main Qwen evidence-boundary hardening — 2026-11-26

**Classification: implemented in source; exact-current-main verification pending. Overall groups D, H, P and R remain partial.**

- Ordinary Companion chat now enforces claim-level provenance before a passed response audit or message pair can be committed. Unmatched material care claims fail closed and are recorded as rejected; no rejected answer or false passed audit is persisted.
- Person scope is explicit at the provenance boundary. Source records from person-scoped queries inherit the authenticated person ID only when the record has no explicit scope; a conflicting explicit scope is not overwritten.
- Qwen claim extraction now requires exact source text and an exact validated source span for every returned claim. Unanchored claims are omitted, and Qwen cannot assign the `confirmed` tag.
- Qwen care-understanding output is schema-validated by section and retains only bounded, source-grounded extractive fields. Possible links with causal wording are discarded even if the model labels them noncausal. Clarification questions remain review-only proposals, not accepted assertions.
- Background worker persistence requires live inference plus a passed grounding status, and retains assertion/LCR-context references and retrieval coverage in the immutable output metadata. Outputs remain pending review and never write directly to the LCR.
- The frontend source-pointer verifier now uses Unicode code-point indexing consistent with the Python backend and rejects fractional/out-of-range offsets.
- Added regression coverage includes positive and negative Companion grounding paths, no-false-pass audit behavior, source-span validation, care-understanding schema/causality checks, worker provenance persistence, and Unicode source-pointer parity.

These additions improve the trust boundary but do not prove semantic entailment for every generated statement, independent truth of a source, or end-to-end caregiver usability. Backend, PostgreSQL, frontend and live-Qwen workflows must pass on the exact current commits before these capabilities are called verified.


## Direct-main claim dependency impact projection — 2026-12-06

**Status: implemented in source; exact-current-main execution pending. This is a bounded review-impact capability, not automatic invalidation.**

- Added `app/services/claim_dependency_impact.py`, which traverses persisted claim-dependency edges in the reverse direction from a changed source claim to dependent claims.
- The projection is deterministic, reports shortest dependency paths, and explicitly reports cycles, edge caps, node caps and depth caps as indeterminate rather than presenting a partial graph as complete.
- Added an authenticated `GET /api/v1/uncertainty/claims/{claim_id}/impact` projection. It reads only dependency edges and assessments scoped to the authenticated person's care record and returns the latest known assessment for each impacted claim.
- The endpoint does not mutate claim assessments, infer semantic entailment, or automatically invalidate claims. It marks affected claims for review and exposes explicit interpretation limits.
- Added pure regression tests for transitive propagation, stable ordering, no-dependency cases, cycles, edge/node/depth truncation and immutable input handling.
- Exact-main backend tests, PostgreSQL API integration, concurrent graph mutation, and frontend use remain unverified. The broader dependency-triggered reassessment and correction/withdrawal lifecycle remains incomplete.


## Intelligence Engine implementation increment — 2026-12-06

**Status: code committed directly to backend main; exact-current-main CI and PostgreSQL execution are pending. This increment does not complete the Intelligence Engine.**

### Relationships
- The LCR context now reads the versioned `care_record_relationships` ledger as a distinct, bounded, same-person source.
- Both endpoints are resolved against canonical tables belonging to the authenticated care recipient before a link can be classified as active.
- Endpoint labels, descriptions, event times, recording times and statuses are attached where the canonical table exposes them.
- Latest versions supersede earlier versions; explicit `unrelated_to` / retraction versions do not remain active.
- The historical projection retains unresolved and superseded relationship history, exposes only verified active links, and explicitly prohibits causal interpretation.
- Companion context and the caregiver current-care projection receive bounded relationship summaries. The caregiver UI uses plain English and displays only complete, verified relationship projections.

### Decision and outcome continuity
- Historical understanding now distinguishes recorded decisions, intended outcomes and reported outcomes.
- Decision outcomes are attached only when their parent decision resolves to the same care recipient; evidence and event references are independently checked against same-person records.
- Missing outcomes become follow-up candidates only when both decision and outcome histories are complete within the bounded retrieval. Incomplete or truncated history never becomes a conclusion that no outcome exists.
- Current-care performs a separate bounded full-history read of decisions and outcomes (maximum 200 per source); larger histories remain partial and do not generate absence-based follow-up claims.
- The caregiver UI presents a small, plain-English "Decisions to check back on" section only when the bounded history is complete.

### Claim and evidence grounding
- Structured observation negation, hedge markers, ambiguity notes, source passages and source-span coordinates are preserved in claim provenance.
- Claim assessments accept optional exact source-span coordinates and validate them against the persisted evidence text.
- A supporting/partial-support/scope-limited claim is rejected when it drops negation, uncertainty or ambiguity from a linked current structured observation.
- Superseded observation passages cannot be used as current support when the link refers only to an earlier corrected observation.
- These are deterministic qualifier and source-span safeguards, not a general semantic-entailment engine. Paraphrases remain unsupported unless a separate validated source-bound representation is available.

### Dependency impact
- A bounded reverse dependency traversal reports downstream claims requiring review after an underlying claim changes.
- Cycles and node/depth/edge caps make the result indeterminate; the endpoint does not automatically rewrite or invalidate claim assessments.

### Verification still required
- Run the focused claim-provenance and historical-understanding unit tests.
- Run the new PostgreSQL relationship endpoint-isolation test and decision/outcome integration test.
- Run the new PostgreSQL claim-assessment span/qualifier regression.
- Run exact-main full backend tests, migration validation, backup/restore, and frontend typecheck/browser journeys against the final exact SHAs.
- Exercise real Qwen responses using messy caregiver records and verify caregiver-visible wording. No general semantic accuracy or clinical safety claim is made by these deterministic checks.


## Information integrity overview — implementation slice (2026-12-06)

A read-only, authenticated overview is now exposed at
`GET /api/v1/care-continuity/information-integrity/overview`.
It derives the person exclusively from the bearer session and requires
`view_lcr`; callers cannot select another person.

The service reuses the existing LCR records and reports bounded counts and
explicit limitations for:

- Assertion epistemic/lifecycle states and unresolved source references.
- Evidence reporter/author attribution without substituting uploader identity.
- Open and partially resolved contradictions and information gaps.
- Direct observations missing observer attribution or observation method.
- Claim dependency edges whose upstream claim was withdrawn/rejected/superseded
  or whose latest recorded upstream revision is newer than the dependent claim.
- Person-scoped source-independence relationship assessments.
- Latest freshness assessments per evidence/policy pair.
- Unknown/approximate/legacy event-time precision and late-recorded evidence.
- Pending/failed care-continuity execution receipts and assertion revision coverage.

This is an operational diagnostic, **not** a clinical assessment or a trust
score. It does not resolve conflicts, promote assertions, mutate the LCR,
invalidate derived artifacts, or certify complete historical reconstruction.
Potentially affected dependent claims are flagged for reassessment; the
endpoint does not claim that downstream recomputation has happened. A clean
result is deliberately labelled `no_detected_blocker_with_partial_coverage`,
not `healthy` or `complete`.

Regression coverage now includes reported-versus-verified separation,
open conflict and information-gap visibility, missing source anchors,
cross-person evidence references without disclosing foreign identifiers,
transitive correction propagation, and preservation of alternative support
when at least one current support source remains.

The v2 overview additionally:
- Validates claim-assessment claim, evidence, and reviewer references against
  the authenticated person's record.
- Excludes source-independence relationships whose evidence endpoints or
  reviewer do not resolve to that same person.
- Surfaces exact source-text duplicate candidates as review signals only;
  identical text never establishes common origin or independent corroboration.
- Exposes bounded candidate counts and explicit truncation limitations.

PostgreSQL regressions now exercise transitive derived-from chains, alternative
support, exact duplicate candidates, foreign reviewer isolation, cross-person
evidence references, and authenticated history/overview retrieval. These tests
are registered under the provenance and correction quality contracts.

**Verification state:** implementation committed to `main`; exact-main
backend/PostgreSQL workflow execution remains pending. This slice must not be
represented as completion of the full information-integrity workstream.


### Follow-on implementation notes

The overview's dependency diagnostic now reuses the canonical LCR dependency semantics:
`derived_from` and `requires` are required lineage, `supports` edges are
alternative support, and `qualifies`/`supersedes` preserve context without
automatically invalidating the replacement. A later upstream revision is only
flagged for reassessment on required lineage edges.

Temporal diagnostics distinguish non-exact/approximate/date-only/unknown
precision from exact precision and count late recording separately for evidence,
care events, structured observations, and assertions. The comparison uses the
best available report/record timestamp; it does not infer when a caregiver first
became aware of an event.

The shared LCR context projection's dependency-currentness overlay was also
restored to fail closed: blocked, unknown, and current claims receive explicit
currentness and interpretation limits; missing dependency schema or SQL
assessment failures mark the source partial and downgrade affected claims to
unknown. Behavioural intelligence is again built from bounded, source-checked
observations and accepted caregiver assertions, excluding retired, blocked, or
unresolvable sources.

A static AST regression now rejects new production `CareAssertion` constructor,
Core DML, or raw SQL DML bypasses outside the canonical service, and parses all
production application Python files as part of that guard.

**Verification remains pending:** GitHub Actions runs for the exact main commits
were queued at the last inspection. The new service and the restored LCR
projection must not be called verified until the backend tests and PostgreSQL
integration checks complete successfully.


### Revision-backed historical reconstruction slice

An authenticated, read-only endpoint is now available at
`GET /api/v1/care-continuity/information-integrity/history?as_of=<timezone-aware-ISO-timestamp>`.
It returns the before-state from the first revision after the requested time for
each person-scoped target that has a later revision. It correctly marks entities
created after the requested time as absent at that time, and ignores revisions
belonging to another person.

This is deliberately labelled partial. It does not include unchanged entities,
source families outside the configured revision table set, or targets whose
before-state is missing/unreadable. It must not be presented as a complete
historical LCR snapshot. PostgreSQL integration verification remains pending.


The integrity overview also includes latest purpose-specific completeness
assessments, unresolved open questions, and correction-processing states. It
distinguishes completed corrections from queued, processing, retry-scheduled,
failed, and legacy-unverified correction records without exposing correction
text in the aggregate overview.


The overview now validates evidence references across assertions, conflicts,
information gaps, open questions, observations, freshness assessments,
completeness assessments, evidence reviews, and revision history against the
authenticated person's evidence set. Cross-person or missing references are
reported by source family without disclosing foreign identifiers. Evidence
review outcomes are retained per evidence/review-type pair; a verified
source-confidence review is not treated as a verified medical assertion.
Correction-processing and execution-receipt states are also monitored.


Daily Care's LCR merge now carries the shared information status, dependency
currentness, source lifecycle, and interpretation limit into each retrieved
record and its structured source reference. Missing dependency-currentness
metadata is treated as unknown for assertions, not silently as current. The
Qwen instruction contract explicitly prevents blocked/unknown dependencies or
historical assertions from being presented as current facts.


### Downstream currentness enforcement

The canonical assertion-currentness predicate now requires explicit
`dependency_currentness=current`, rejects terminal lifecycle states, and fails
closed for blocked/unknown/historical information status. Document and capture
review retrieval-verification stages use this predicate rather than treating
mere row presence as current retrieval. Appointment workspace assertion
projections carry the canonical dependency/currentness state and interpretation
limit. Daily Care preserves those fields in its retrieved records and structured
source references, and its Qwen instruction contract prohibits blocked or
unknown dependencies from being presented as current facts.

### 2026-12-08 integrity hardening increment

- Evidence references are aggregated by source family before validation. Missing or cross-person references are counted per family without returning foreign identifiers. The overview never constructs a trust score or treats absence of detected issues as completeness.
- Dependency reassessment now propagates temporally stale required lineage to a fixed point across downstream claims. Alternative `supports` relationships remain disjunctive: a dependent is flagged only when every declared support source is stale or terminal. This is a reassessment signal, not an automatic rewrite or assertion-status mutation.
- The PostgreSQL HTTP regression now exercises both integrity endpoints with separate bearer sessions, verifies cross-person evidence references are reported without disclosing the foreign evidence identifier, and checks revision-backed historical state remains explicitly partial.
- Migration import validation exposed and repaired a malformed trailing duplicate block in `20261206_01_sig_review_events.py`. The Alembic graph parsed and reached later PostgreSQL verification stages after the repair; full migration workflow success is not yet established.
- The exact-main workflow also exposed independent failures in the PostgreSQL security-posture test doubles and a reconciliation unit-test fixture. The latter fixture has been isolated from the emergency-screen persistence behavior; the security-posture failures remain a separate blocker.

**Verification status:** pending exact-SHA full backend and PostgreSQL results. No deployment or production database mutation was performed.

- The integrity overview now also validates same-person ownership for evidence referenced by care events and both endpoints of source-lineage relationships. It separately checks assertion-to-event links, and reports aggregate failures without exposing foreign event/evidence IDs.
- The dependency diagnostic now includes temporal staleness propagation through multi-hop required lineage and disjunctive alternative-support semantics. A later upstream revision can therefore flag every downstream derived claim, while one still-current alternative support prevents an unnecessary block.
