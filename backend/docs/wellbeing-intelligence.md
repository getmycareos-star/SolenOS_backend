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

Daily Care now applies a conservative, source-span-bound mapping to exact caregiver wording for appetite and eating difficulty, drinking, weight measurements, sleep and sleep duration, energy, bowel changes, and physical discomfort. Explicit numeric measurements are retained with recognized units. A small allowlist of plain-language descriptions can be retained as reported states (for example, reduced appetite or disrupted sleep) so later reports can be compared. Negation and hedging remain attached to the observation. The extractor does not convert relative phrases such as “last night” into a calendar timestamp, infer an amount from “drank less,” or label a clinical condition. Every candidate still requires an exact source quote and remains a reported observation, not an accepted clinical fact.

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
