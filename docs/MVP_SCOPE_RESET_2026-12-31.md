# SolenOS MVP Scope Reset — 31 December 2026

**Decision:** Freeze net-new feature expansion. SolenOS is an MVP for validating whether family caregivers repeatedly use a trustworthy Living Care Record to understand and communicate care reality.
**Applies to:** backend and frontend `main`. This is a product-scope decision, not a security waiver or production-readiness declaration.

## 1. The one product outcome

A family caregiver can put scattered care information into SolenOS, return later, understand what changed and what remains uncertain, and explain the current situation to another family caregiver without maintaining a second administrative system.

The validation question is repeated use and reduced cognitive burden—not number of modules, records, tasks, AI calls, or architecture components.

## 2. MVP workflows — keep

| Workflow | MVP contract | Explicit boundary |
|---|---|---|
| Capture care information | Caregiver records a care event/observation in plain language; preserve reporter and event time where known | No elaborate multi-step intake or forced completion of unknown fields |
| Living Care Record | Show current understanding, relevant history, source/provenance, corrections and uncertainty | Backend record remains authoritative; no model-written canonical facts |
| Companion | Answer caregiver questions from authorized, relevant LCR context; clearly identify missing/uncertain information | Read/retrieve first; suggestions require caregiver review before record changes |
| Documents | Upload, extract candidate care information, let caregiver review it and preserve the original/source | Extraction is not an accepted fact; no professional document portal or broad OCR orchestration project |
| What matters now | A small, understandable view of upcoming appointments and genuinely unresolved follow-ups | Not a universal task manager, workload optimizer or autonomous prioritization engine |
| Appointments | Record an appointment, its date/status, a reminder/preparation note and caregiver-reported outcome/follow-up when useful | No provider availability, external booking, universal generation protocol, provider confirmation integration or professional scheduling |
| Family summary | Produce a readable, source-linked summary for caregiver review and explicit sharing through the existing safe family access path | No universal handoff engine, professional recipient workflow, analytics or elaborate receipt state machine |

## 3. Non-negotiable foundations — keep, but do not expand into platforms

- Authentication, person scoping, server-side authorization and revocation.
- Evidence/source attribution, correction history and uncertainty preservation.
- Caregiver approval before AI-derived information changes the authoritative record.
- Privacy controls and least-privilege sharing.
- Reliable persistence, backups, migration discipline and basic error recovery.
- Basic auditability for sensitive writes and sharing.

These are minimum trust requirements. They do not authorize building a new identity, policy, audit, orchestration or analytics framework where an existing one can be reused.

## 4. Simplify existing complexity

- Prefer one caregiver-facing path for each workflow; keep legacy routes only while callers/dependencies require them.
- Keep appointment data and simple follow-up status. Do not add more appointment lifecycle states unless a current caregiver workflow demonstrably needs them.
- Use one reviewed family-summary flow. Do not build parallel handoff abstractions.
- Keep open responsibilities understandable and explicitly sourced. Do not expose the internal dependency graph as a caregiver task system.
- Keep document extraction/review traceable, but stop adding specialized extraction pipelines without observed caregiver demand.
- Keep Companion context bounded and useful. Do not add more agents, models, memory layers or autonomous loops to solve unmeasured problems.

Simplification means reducing active paths and maintenance burden, not deleting data, weakening authorization, or performing destructive migrations.

## 5. Deferred — do not implement during MVP validation

- Universal Appointment Generation / Management Protocol expansion.
- External healthcare integrations (EHR/clinical systems, provider APIs, external booking and automated calls).
- Professional accounts, credential verification, professional dashboards and professional-specific access workflows.
- Universal Care Handoff Engine, arbitrary reporting-window orchestration and complex recipient receipt/acknowledgement state machines.
- Advanced delegation, caregiver workload scoring, capacity prediction and workload analytics.
- Autonomous dependency orchestration, broad invalidation graphs and cross-domain event choreography beyond correctness required by current workflows.
- Advanced care coordination, marketplace, community, resource directory, financial assistance or training platform.
- Additional AI agents/providers, autonomous execution and complex long-term memory layers.
- Enterprise sales features, SSO, organization administration and certification programmes.

Deferred does not mean deleted. Existing code remains unless a separate dependency and data-safety audit authorizes removal.

## 6. Remove from active roadmap

- Any phase whose success is defined by number of engines, protocols, tables, endpoints or state transitions delivered.
- Any feature without a named caregiver problem, a current workflow entry point and a measurable validation hypothesis.
- Any speculative infrastructure whose only justification is hypothetical scale, future enterprise buyers or future integrations.

## 7. MVP success evidence

For a small cohort of real target caregivers, observe whether they:
1. successfully capture a real care update;
2. later return and correctly understand what changed;
3. retrieve a relevant fact or uncertainty without searching old messages/documents;
4. use the summary to explain care to another family caregiver;
5. voluntarily return when a new care event occurs.

Track task completion, time-to-retrieval, correction rate, source/uncertainty comprehension, repeat use and qualitative burden. Do not claim retention or reduced burden from sign-ups, positive comments or feature usage alone.

Use a 30–60 day validation window. If caregivers do not return, investigate the core workflow and value proposition before adding features.

## 8. Engineering change gate

Before any new feature implementation, write down:
- caregiver problem and observed evidence;
- exact existing screen/API/data path affected;
- smallest change that tests the hypothesis;
- privacy, authorization and data-integrity impact;
- acceptance test and observable outcome;
- maintenance cost and what will not be built.

If these cannot be stated, do not start implementation.

## 9. Immediate instruction for active work

Stop Phase 2 expansion. Do not add professional identity, universal handoff, appointment automation or new orchestration infrastructure. Preserve existing code and data. Next engineering work is a non-destructive surface-area audit: identify the currently mounted caregiver paths, duplicate/legacy paths, dead or unreachable modules, and the smallest safe reductions. No broad deletion or schema consolidation without exact dependency evidence and regression tests.

**Status:** Scope locked for MVP validation. Existing implementation is not thereby certified as complete, secure, production-ready or validated with caregivers.
