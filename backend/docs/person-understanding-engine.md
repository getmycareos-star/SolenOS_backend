# Person Understanding Engine

**Status:** Implemented read-only projection on backend `main`; end-to-end verification and persistence work remain outstanding.

## Architectural contract

The Person Understanding Engine (PUE) is a deterministic, read-only composition over the Living Care Record (LCR). It is not a second source of truth. The LCR remains authoritative for accepted care information, source provenance, corrections, and uncertainty.

Current flow:

1. Person-scoped LCR retrieval loads bounded source records, including active and historical personal baselines.
2. Historical Understanding preserves evidence, preferences, changes, patterns, conflicts, corrections, missing information, source relationships, and decision/outcome traceability.
3. Personal baseline understanding separates caregiver-designated claims from model-extracted candidates and from coverage-qualified historical baselines.
4. Behavioural Intelligence identifies reported behaviour patterns and suspected contextual associations.
5. Subject-specific observation coverage qualifies behavioural comparison baselines.
6. The existing `functional_independence.py` engine is reused through `functional_independence_retrieval.py`, which loads up to 2,000 active, same-person, non-superseded structured observations independently of the smaller recent LCR prompt slice. When the cap is exceeded, retrieval preserves both the earliest and latest observations, samples out the middle, and marks the result history-truncated.
7. Functional retrieval reports bounded-history truncation separately from the assertion-currentness/lineage check. If the currentness dependency cannot be read, the projection is explicitly partial rather than mislabeled as a row-cap truncation or complete history. Persisted and derived functional baselines are withheld, and CIDE does not persist functional decisions from that incomplete assertion set.
8. `build_person_understanding_projection` composes the retrieved material into seven monitoring dimensions and explicit personhood, functional-ability profiles, health/treatment, behavioural, relationship, care-support, and quality views.

The projection is rebuilt from the scoped LCR retrieval. It does not independently write or accept care facts. Functional ability comparisons keep demonstrated ability, help required, and help received as separate measures; the engine refuses to compare unlike measures. It examines the comparable observation sequence so fluctuating support is not flattened into a false monotonic trend. Its earliest available structured observation is provisional, not a verified historical baseline. Superseded observations and retired evidence are excluded by the shared retrieval helper.

## Seven monitoring dimensions

- `physical_condition`
- `cognitive_memory`
- `mood_behaviour`
- `mobility`
- `daily_function_independence`
- `treatment_health`
- `lived_experience`

A record is assigned to a dimension only through the canonical personal-baseline taxonomy. Records that cannot be mapped remain in `unclassified_records`; the engine does not guess a domain from an LLM output.

Each dimension reports its own status, evidence references, baselines, changes, patterns, conflicts, missing information, and reporting activity. No single health or confidence score is produced.

## Baseline rules

There are two distinct baseline sources:

- **Caregiver-designated baseline claims:** Explicit, source-attributed statements about what is usual. A caregiver-authored or caregiver-reviewed assertion may be represented as established as a caregiver account, but this is not independent clinical verification. Unreviewed model-extracted observations remain pending review.
- **Historical frequency baselines:** Derived from dated care events. A baseline is established only when the exact person/domain/subject observation-coverage window is complete, the source history is complete, the baseline is active and stable, and documentation-bias flags do not invalidate it.

Domain-wide coverage (`subject_id = NULL`) cannot establish a subject-specific baseline. Coverage for one subject cannot establish a sibling subject's baseline. Missing observation coverage remains unknown; it is never interpreted as stability.

Baseline algorithm version: `longitudinal-baseline-v6-subject-scope-temporal-confidence`.

## Functional activity baseline rules

Functional activity baselines use an exact activity-and-measure scope:

- `subject_type = "functional_activity"`
- `subject_id = "<activity>:<measure>"`
- Measures are `assistance_required` or `demonstrated_ability`; help received is never used as a baseline for either.

A baseline is used by functional-independence comparison only when it is a personal-historical baseline, active, stable, high-confidence, coverage-qualified, history-complete, free of a documentation-bias flag, not superseded, dated before the comparison, and backed entirely by active evidence belonging to the same person. The baseline's source evidence is carried into CIDE decision provenance.

A broad `daily_function_independence` baseline is not reused for bathing, dressing, mobility, or another activity. A baseline for help needed is not reused for demonstrated ability. If no exact qualified baseline exists, the earliest eligible observation remains provisional. A qualified baseline is a comparison reference, not a diagnosis or proof of premorbid ability.

The baseline loader is read-only. It does not create, promote, or repair baseline rows. It can use either an exact persisted personal-historical baseline or derive a request-time comparison reference from accepted LCR observations. A derived reference requires exact activity-and-measure coverage marked fully covered, an untruncated history, no conflicting or changing levels inside the historical window, and the same high-confidence gate used by the existing baseline service (at least five distinct occasions across at least three observation days). It is not persisted and carries the source evidence IDs used to derive it. Because the current coverage record does not independently assess documentation bias, this derived reference remains provisional and cannot trigger a repeated-change review flag on its own. These are evidence-quality gates, not clinical thresholds or proof of premorbid ability. If the exact coverage declaration is absent, partial, or only domain-wide, no historical reference is derived.

## Functional activity baseline rules

Functional activity baselines use an exact activity-and-measure scope:

- `subject_type = "functional_activity"`
- `subject_id = "<activity>:<measure>"`
- Measures are `assistance_required` or `demonstrated_ability`; help received is never used as a baseline for either.

A baseline is used by functional-independence comparison only when it is a personal-historical baseline, active, stable, high-confidence, coverage-qualified, history-complete, free of a documentation-bias flag, not superseded, dated before the comparison, and backed entirely by active evidence belonging to the same person. The baseline's source evidence is carried into CIDE decision provenance.

A broad `daily_function_independence` baseline is not reused for bathing, dressing, mobility, or another activity. A baseline for help needed is not reused for demonstrated ability. If no exact qualified baseline exists, the earliest eligible observation remains provisional. A qualified baseline is a comparison reference, not a diagnosis or proof of premorbid ability.

The baseline loader is read-only. It does not create, promote, or repair baseline rows. No baseline is considered qualified merely because a number of observations or elapsed days happens to cross an arbitrary threshold; the existing baseline record must already assert complete coverage and high confidence.

## Behavioural baseline rules

Behaviour categories use the canonical observation-coverage scope:

- `subject_type = "mood_behaviour"`
- `subject_id = <exact behavioural category>`

Examples include `agitation`, `distress`, and `wandering`. A category-specific baseline requires complete coverage for that category and at least five eligible observations across at least fourteen dated days. A covered category cannot establish a baseline for another category. This is a descriptive comparison reference, not a diagnosis.

## Personhood and care support

The projection preserves explicit categories for:

- Identity and individuality.
- Daily routines.
- Personal priorities.
- Decision participation.
- Explicit person voice: communication method, support used, the person's recorded expression, participation, unresolved questions, and whether agreement was inferred rather than directly confirmed.
- Preferences and reported personal context.

Person's Voice attribution is retained through the historical projection: direct expression remains distinguishable from caregiver observation, third-party report and professional documentation. Non-direct sources are never emitted as the person's own words; currentness and verbatim wording remain unverified unless separately established.

It also preserves recorded decisions, linked reported outcomes, follow-up candidates, source relationships, conflicts, missing information, caregiver-impact context, and supervision requirements. A decision is not proof that an action occurred; a reported outcome is not proof of causation or clinical verification.

When the behavioural engine reaches its source-observation cap, the mood/behaviour
dimension and overall projection are explicitly marked partial. The bounded
result must not be presented as complete merely because the upstream LCR scan
completed.

## Safety and interpretation invariants

- Person scope is inherited from authenticated LCR retrieval; explicit mismatched person IDs are rejected again during composition.
- The projection does not mutate the LCR.
- AI-extracted baseline candidates cannot establish accepted baselines without caregiver review.
- Event time and recorded time remain separate.
- Report frequency is not observation coverage.
- Missing information is not evidence of absence or stability.
- Associations are not causes.
- Reported, observed, verified, inferred, conflicting, and uncertain states are not collapsed.
- Unavailable or incomplete retrieval is reported as partial/unknown rather than silently treated as empty.

## Current verification coverage

The projection now applies a second person-scope check to explicit person IDs across
nested decision, outcome, relationship, functional, wellbeing, and behavioural
collections. Opaque subject IDs are not used to assign a monitoring dimension.
Person's Voice distinguishes direct expression, historical person statements,
and AI-generated interpretation; historical words are retained as historical,
while AI interpretation is never emitted as the person's own expression, counted
as accepted personhood evidence, or used to make a monitoring dimension available.

Each projection also carries a deterministic, content-free dependency version
vector that includes independent engine, interpretation-policy, and taxonomy
versions, the person/caregiver visibility scope, and the historical, functional,
wellbeing, and behavioural inputs. It contains hashed scope identifiers, hashes,
and source status/count metadata, not care text, raw caregiver IDs, or source
record IDs. The digests are integrity/freshness fingerprints only—not encryption,
an authorization boundary, or a guarantee against guessing low-entropy source
data. Retrieval timestamps are normalized to a reference date so repeated reads
on the same date do not invalidate the source fingerprint merely because the
clock advanced; a date boundary remains part of the projection version vector. The vector is ephemeral for the retrieval run: it is not a persisted
immutable snapshot and cannot reconstruct source history.

Relevant implementation and tests:

- `backend/app/services/person_understanding.py`
- `backend/app/services/functional_independence.py`
- `backend/app/services/functional_independence_retrieval.py`
- `backend/app/services/historical_understanding.py`
- `backend/app/services/individual_care_understanding.py`
- `backend/app/services/baseline.py`
- `backend/app/services/observation_coverage.py`
- `backend/app/services/behavioral_intelligence.py`
- `backend/app/services/lcr_context.py`
- `backend/tests/test_person_understanding.py`
- `backend/tests/test_functional_independence.py`
- `backend/tests/test_functional_independence_postgres.py`
- `backend/tests/test_historical_understanding.py`
- `backend/tests/test_behavioral_intelligence.py`
- `backend/tests/test_change_detection.py`
- `backend/tests/test_observation_coverage_service.py`
- `backend/tests/test_observation_coverage_postgres.py`

## Remaining work — do not mark complete yet

1. Persist immutable PUE snapshots with source manifests and engine/policy versions. This requires an explicit privacy-erasure and retention design first; a person-scoped snapshot must not leak caregiver-private context to another caregiver.
2. Complete source revision coverage so a historical PUE snapshot can be reconstructed for every relevant source type, not just fingerprinted.
3. The bounded projection is now included in the authenticated current-care API response and rendered in the existing Care Record as a collapsible, plain-language summary. Validate its accessibility, caregiver comprehension, and progressive disclosure with real caregivers; do not add mandatory reporting.
4. PostgreSQL functional-history integration now verifies that accepted corrections and source withdrawals change the PUE dependency fingerprint and remove superseded/withdrawn observations; a late-arriving event with an older event time also refreshes the fingerprint. Still required: concurrent source changes and one exact-SHA end-to-end run across LCR → PUE → Companion and LCR → PUE → caregiver API, including private/shared perspective isolation.
5. Validate domain classification recall and false assignment rates against a labelled messy-care corpus.
6. Verify all backend tests, migration graph, PostgreSQL migrations, backup/restore, and frontend journeys on the exact final `main` SHA.

Until these gates pass, the PUE is a meaningful implementation foundation, not a production-readiness claim.
