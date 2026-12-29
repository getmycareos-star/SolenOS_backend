# Universal Care Handoff Engine and Protocol

Status: deterministic generation core integrated into the existing handoff-draft prepare path. Runtime PostgreSQL and CI verification remains pending.

## Authority and architecture
The Living Care Record remains authoritative. The deterministic Universal Care Handoff Engine owns temporal windowing, recipient categories, source selection, complete source assembly and coverage disclosure. Family and professional are distinct presentation protocols over one canonical source/evidence model. A separate optional Qwen language step receives the complete selected entries and may write only a short plain-English overview with source references. It cannot select or omit evidence, alter the source-linked entries, resolve conflicts, diagnose, infer causality, recommend treatment, or turn a caregiver report into a professional finding. The overview is a presentation aid and remains subject to caregiver review. Its references are validated against the exact generated source set before the draft is persisted. If Qwen is unavailable or the selected set exceeds the bounded one-pass context, the system keeps the original entries and records that no overview was prepared; it never summarizes only a partial subset while implying complete coverage.

## Period contract
Supported standard windows are 7, 30, 60, 90, 120, 240 and 365 days. Custom windows from 1 to 365 days use the same engine. Rolling windows end at generation time. Fixed windows require timezone-aware start and end, positive ordering, no future end and a maximum span of 365 days. Event-time and recorded-time dimensions remain separate. Current unresolved matters and source-adapter-defined active historical context can remain eligible outside the selected event window; the selected period is not a deletion boundary.

Density profiles: 1–7 detailed event level; 8–30 event level with context; 31–90 chronology and recurrence; 91–120 longitudinal milestones; 121–240 major events and open threads; 241–365 annual milestones and open threads. Individual source records remain traceable; recurrence is not diagnosis.

## Family protocol
Organizes current situation, recent observations, daily routine/context, medication records as recorded, pending actions, documented safety contingencies and family coordination. It does not infer caregiver availability or task acceptance.

## Professional protocol
Organizes transition summary, relevant history, provenance, medication-record reconciliation status, documented observations, conflicts/uncertainty, decisions/actions, person/family context, transition details and record integrity. A caregiver report is never upgraded to a professional assessment.

## Canonical item
Every generated section item preserves source table/id/ref, exact source text, quote, attribution, epistemic status, record status, event time, recorded time, due time, evidence IDs, stale warning and interpretation limit. Missing provenance remains missing.

## Safety and lifecycle invariants
Server-side identity and person-scoped source queries precede generation. Preparation remains read-only. Approval, recipient authorization, delivery, receipt, acknowledgement and revocation remain separate operations. Drafts are versioned historical snapshots. Partial/unavailable adapters are disclosed; no records returned is never described as no event/no issue. Contradictions remain separate and attributed. No diagnosis, causality, medication advice or verified-professional assertion is generated.

## Verification still required
Run exact-main unit and integration suites, PostgreSQL migration validation, handoff lifecycle PostgreSQL integration and messy-care benchmark on the final SHA. Validate fixed-window boundaries, rolling windows, late-arriving evidence, 365-day caps/pagination, source freshness, authorization, concurrent idempotency and restart readback. Code commit is not runtime proof.


## Temporal grouping and prior-snapshot comparison

The canonical generation payload now includes event-time timeline buckets. Windows up to 30 days group by event date, 31–90 days by ISO week, and windows above 90 days by calendar month. Records without a parseable event timestamp remain in an explicit unknown-event-time bucket; recorded_at is never substituted for event_at. Every bucket lists source references, source tables and record count, while the flat source-linked items remain intact.

When a prior draft exists for the same person, caregiver, audience and purpose, the engine compares source references and source fingerprints. It reports added, changed, unchanged and not-returned-in-current-selection references. “Not returned” is not deletion, resolution or evidence that an event did not occur. The comparison is not a clinical trend, rate or outcome assessment. Prior snapshots are read only within the caller's authorized person/caregiver scope.

The interface displays the time buckets and prior-snapshot counts for both audiences. It does not treat acknowledgement or comparison as resolution of any care matter.


## Verification record — 2026-12-28

Backend implementation tested at commit `7cadb8fab60af745b88b421f9d11ccce886ec706`:
- Python compilation: passed.
- `backend/tests/test_handoff_drafts.py` and `backend/tests/test_universal_care_handoff_engine.py`: **76 passed**.
- Dedicated PostgreSQL handoff integration tests: **5 skipped** because no test PostgreSQL connection was configured. PostgreSQL migration/runtime behavior is therefore not verified in this environment.
- Broader Qwen execution-path audit: **8 passed, 4 failed**. Those failures identify repository-wide gateway/audit issues outside the deterministic handoff path; they remain open and must not be represented as a clean global model-authority audit.

Frontend implementation tested at commit `ac0a1853e7acc2fdf5661621d94e4c2459ccc999`:
- TypeScript `tsc --noEmit`: passed.
- Next.js production build: passed, including `/workspace/handoffs`.

No production deployment or production database writes were performed.
