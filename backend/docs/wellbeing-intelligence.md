# Nutrition, hydration, sleep and physical wellbeing intelligence

## Purpose

The wellbeing evaluator is a read-only interpretation layer over the Living Care
Record. It does not create or replace source observations, make diagnoses, set
clinical thresholds, or infer causes. Original evidence and caregiver corrections
remain authoritative.

## Current structured domains

- Nutrition and appetite
- Eating, chewing and swallowing difficulties
- Hydration and drinking
- Body-weight measurements
- Sleep and sleep disruption
- Energy and fatigue
- Constipation and bowel discomfort
- Other physical discomfort

Classification uses exact normalized structured attributes. Free-text titles,
descriptions and source passages are not used to guess a domain. Unknown attributes
remain unclassified.

## Daily Care extraction

Daily Care now applies a conservative, source-span-bound mapping to exact caregiver wording for appetite, explicit meal-completion percentages or simple fractions, chewing and swallowing difficulty, eating assistance, drinking, weight measurements, sleep and sleep duration, energy, bowel changes, and physical discomfort. Explicit numeric measurements are retained with recognized units. A small allowlist of plain-language descriptions can be retained as reported states (for example, reduced appetite, disrupted sleep, chewing difficulty, or swallowing difficulty) so later reports can be compared. Negation and hedging remain attached to the observation. The extractor does not convert relative phrases such as “last night” into a calendar timestamp, infer an amount from “drank less,” or label a clinical condition. Every candidate still requires an exact source quote and remains a reported observation, not an accepted clinical fact.

## Current pattern rules

1. A pattern requires a person-scoped structured record, an explicit event or
   observation time, a supported epistemic state (reported, observed or verified),
   and linked source evidence.
2. Negated, hedged, ambiguous, closed, future-dated and out-of-window observations
   are excluded from pattern formation.
3. Source lineage accepts both the LCR projection's evidence ID list and the persisted observation's singular evidence ID. Withdrawn, deleted, archived, blocked, or superseded source evidence is excluded even when the observation row remains present.
4. Rejected, withdrawn, or superseded assertions and explicitly unverified legacy event-time precision are excluded from active pattern calculations.
5. A correction supersedes the prior observation for active pattern calculations;
   the historical source remains persisted.
6. Repeated domain observations are surfaced only when they occur on separate days
   and have distinct source identifiers.
7. Cross-domain co-occurrence requires at least three distinct records, at least
   two wellbeing domains, at least two event dates, distinct source identifiers,
   and a shared 14-day window.
8. Weight measurements are normalized only for recognized kg and lb units. The
   output is arithmetic, not a malnutrition threshold or diagnosis.
9. Explicit qualitative state sequences are compared only for a small allowlist of
   caregiver-reported descriptions. They are not clinical scales or severity grades.
10. Missing observations are not interpreted as normal intake, normal sleep, or
   absence of discomfort.

## Caregiver-facing interpretation

The output is a review prompt. It must retain source record identifiers, evidence
identifiers, event times, reporter attribution where available, and interpretation
limits. It must not claim that co-occurring changes are causally related or that
repeated reports prove deterioration.

## Deliberate limitations still requiring implementation and validation

- No validated malnutrition or dehydration screening instrument is implemented by
  this evaluator.
- No daily fluid-total calculation is made from isolated drink measurements.
- No sleep-duration aggregation is made from separate sleep intervals.
- No appetite, meal-completion, constipation-severity or discomfort-severity
  clinical thresholds are applied.
- No automatic emergency triage is performed.
- Domain-specific extraction recall and precision have not been established against
  a clinically reviewed dementia-care corpus.
- The PostgreSQL benchmark now exercises the Daily Care source-grounded extraction
  persistence path, including the rule that relative time wording does not become
  an invented event timestamp. That integration test still requires a passing CI run.
- PostgreSQL integration tests have been added, but have not yet been executed in
  this working session against the dedicated benchmark database.

## Validation requirements

Run the ordinary backend unit suite and the PostgreSQL-only longitudinal benchmark
against the disposable CI database. Review test results against the exact commit
SHA. Clinical warning-sign protocols and any validated screening instruments
require qualified clinical review before production reliance.


## Document-to-LCR and Daily Care integration

A document candidate is still review-only. After an authorized caregiver accepts a candidate, the backend may append a structured wellbeing observation only when the observation wording is present in one unique, exact source quotation and the persisted character span resolves to that quotation. The observation is linked to the original document evidence, retains page/source context, and is marked as a reported document observation rather than a verified clinical fact. Relative or unresolved dates remain undated. Only an explicit event date that passes the document event-time parser becomes a date-precision event time.

Byte-identical duplicate uploads do not create another structured wellbeing observation. Rejected candidates never create one. A source that is missing or retired cannot support a current pattern. LCR retrieval now carries source evidence lifecycle and the latest quality/reliability review into the observation projection. Retired, missing, uncheckable, or explicitly blocked sources cannot support current patterns. Correction projections also suppress superseded observation versions. Pattern grouping retains the source subject label inside the person-level boundary so reports about differently labelled people are not merged.

Daily Care history now retrieves structured evidence observations as first-class records. The Daily Care API returns a separate wellbeing_assessment with source coverage, pattern results, and explicit interpretation limits. Partial or bounded observation retrieval is marked partial; a failed source is marked unavailable rather than interpreted as no change. The model-facing view receives pattern explanations and limitations but not opaque source IDs. Proposed LCR updates still require their own caregiver review.

This is not a validated nutritional, hydration, sleep, frailty, or clinical deterioration screening tool. It does not infer daily fluid totals from individual drinks, sleep totals from incomplete intervals, meal completion from general appetite language, or causation from co-occurring reports.


Meal-completion percentages are per-meal source statements, not daily calorie or nutrition totals. Simple fractions are normalized only when the source explicitly states a named meal. The system does not infer portion size, calories, nutritional adequacy, or whether the meal was clinically sufficient.


## Unified LCR and Companion projection

Wellbeing assessment is now built from the shared LCR evidence-observation source rather than only inside the Daily Care endpoint. It preserves individual eligible observations even when there is only one report and no recurrence pattern; a lack of repeated reports must not hide a single source-backed detail. The same bounded assessment is exposed in the LCR response, attached to the physical-condition dimension in person understanding, and passed through the bounded Companion person-understanding context. Daily Care uses the same assessment builder. A missing or failed source is unavailable; a partial source remains partial even if its returned rows contain no pattern. Only a complete available/empty source scan can be described as a complete observation-history review.

The Companion projection receives bounded individual observations as well as pattern descriptions, dates, source record references, and evidence IDs. Same-day repeated weight, fluid, or sleep measurements are not arbitrarily selected or summed when the intervals cannot be reconciled. It does not receive unreviewed extraction candidates as accepted facts. The LCR remains authoritative; this projection is read-only and cannot create or change care facts.


An observation whose source row exists but has no recorded lifecycle state is treated as currentness-unknown, not as active evidence. The same fail-closed rule applies when source lookup fails, the source belongs to a different person, or the latest quality/reliability review is ambiguous or adverse.
