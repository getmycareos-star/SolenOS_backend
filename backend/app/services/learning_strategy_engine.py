"""Deterministic intervention alternatives for reviewed product weaknesses.

Options are hypotheses for human review, not instructions to mutate production.
Each includes trade-offs and a measurable validation direction.
"""

_STRATEGIES = {
    "write_reliability": [
        ("failure_instrumentation", "Instrument the failed write boundary", "Better failure classification identifies the dominant failure stage.", "Add bounded failure codes and attempt/success denominators before selecting a code fix.", "Adds telemetry complexity; must remain consent-gated and content-free.", "Compare failure counts to total attempts by workflow and stage."),
        ("targeted_write_repair", "Repair the narrowest failing write path", "A targeted transaction or validation repair reduces repeat write failures.", "Reproduce the exact failure, add a PostgreSQL regression test, and change only the failing boundary.", "May leave upstream causes untouched if the observed failure is downstream.", "Compare matched write failure rates and verify no duplicate or partial writes."),
        ("caregiver_recovery", "Improve safe recovery after a failed save", "Clear retry and draft recovery reduce repeated work when a write fails.", "Preserve entered content, expose save state, and make retries idempotent.", "Recovery UX cannot compensate for a persistent backend defect.", "Measure successful recovery after failure and duplicate-write regressions."),
    ],
    "document_intelligence": [
        ("extraction_fallback", "Improve extraction fallback and partial-result handling", "A robust fallback reduces unusable document-processing outcomes.", "Classify OCR, parsing, page-limit and provider failures separately; preserve original documents.", "Additional processing paths increase operational complexity.", "Measure extraction completion by document type and page count."),
        ("review_burden", "Reduce document correction and review effort", "Clearer extraction review reduces repeated corrections without weakening human approval.", "Show source-linked candidates, uncertainty and missing pages before acceptance.", "More UI detail may increase screen complexity.", "Measure correction frequency and review time using consented matched sessions."),
    ],
    "information_retrieval": [
        ("retrieval_coverage", "Audit retrieval coverage and freshness", "Identifying missing source families and stale indexes improves retrieval completeness.", "Trace retrieval requests to bounded source families and record empty/partial outcomes.", "More observability must not leak record identifiers into product telemetry.", "Measure non-empty retrieval against eligible retrieval attempts."),
        ("context_fallback", "Add a safe partial-context fallback", "Explicitly showing incomplete context prevents false completeness when retrieval is partial.", "Preserve uncertainty and show what source families were unavailable.", "May increase clarification or visible uncertainty.", "Test partial retrieval and stale-source scenarios end to end."),
    ],
    "workflow_completion": [
        ("stage_instrumentation", "Measure the last successful workflow stage", "Stage-level evidence distinguishes abandonment from a completed workflow.", "Capture allowlisted stage transitions and task-instance identifiers where consent and UX permit.", "Instrumentation must avoid tracking care content or inferring caregiver intent.", "Compare started, completed and abandoned task instances."),
        ("friction_reduction", "Remove one verified source of workflow friction", "Removing an unnecessary step improves completion without removing required review.", "Use observed abandonment stage and caregiver feedback to target one reversible step.", "Simplification can remove a necessary safeguard if not tested.", "Measure completion and safety guardrails together."),
    ],
    "caregiver_burden": [
        ("step_reduction", "Reduce repeated caregiver entry", "Removing redundant entry reduces interaction burden.", "Reuse approved existing context and ask only for missing information.", "Must not silently promote uncertain information into the care record.", "Measure duplicate entry and caregiver-reported effort."),
        ("progressive_capture", "Use progressive capture for optional details", "Deferring nonessential fields reduces interruption during high-burden workflows.", "Separate required from optional information and preserve incomplete drafts.", "May reduce completeness if optional details are never revisited.", "Measure completion, later recovery and unresolved information."),
    ],
    "interaction_burden": [
        ("question_budget", "Reduce unnecessary clarification questions", "Using available, current evidence before asking reduces avoidable question loops.", "Classify required, answerable-from-record and genuinely unknown questions.", "Must not guess when evidence is missing or conflicting.", "Measure questions per completed workflow and correction rate."),
        ("question_ordering", "Prioritize the highest-value question first", "Better question ordering reduces cognitive switching.", "Order by decision relevance and urgency, not model confidence alone.", "Question ordering may change caregiver perception of urgency.", "Measure abandonment and answer completion by question position."),
    ],
    "human_ai_review": [
        ("correction_analysis", "Classify correction reasons before changing model behavior", "Separating missing context, wording and factual errors avoids overfitting to raw rejection counts.", "Use structured reason categories and preserve the original suggestion and caregiver correction.", "Reason labels can be incomplete or inconsistent.", "Compare reason distribution and independently reviewed error samples."),
        ("grounding_repair", "Repair the evidence-grounding boundary", "Better source binding reduces unsupported suggestions while preserving caregiver approval.", "Test retrieval, provenance, conflict and stale-evidence cases before changing prompts.", "May increase abstentions or clarification requests.", "Measure supported-claim precision and false-abstention guardrails."),
    ],
    "context_continuity": [
        ("source_coverage", "Identify the missing context source family", "A source coverage audit identifies why context is absent.", "Compare expected and retrieved source families without exporting care content to telemetry.", "Source availability may be caregiver-controlled or consent-limited.", "Measure retrieval coverage and stale/blocked evidence handling."),
        ("continuity_recovery", "Make missing context explicit and recoverable", "A clear missing-context state helps caregivers fill gaps without fabricated continuity.", "Expose missing, conflicting and unavailable evidence separately.", "More visible gaps may feel like additional work.", "Measure successful gap resolution and repeated questions."),
    ],
    "usability": [
        ("language_clarity", "Clarify the confusing interaction", "Caregiver-language changes improve comprehension.", "Test one label or explanation with caregivers before broader redesign.", "Language preferences vary; avoid assuming one wording works for everyone.", "Measure comprehension and task completion, not clicks alone."),
        ("navigation_simplification", "Simplify the affected navigation path", "Reducing navigation ambiguity lowers time and backtracking.", "Remove or rename only the observed confusing step.", "Navigation changes can disrupt learned behavior.", "Measure successful task completion and backtracking."),
    ],
    "input_quality": [
        ("validation_clarity", "Clarify the failing validation boundary", "Specific, actionable validation reduces repeated correction.", "Align field rules, error copy and preserved input state.", "Looser validation can admit invalid or ambiguous data.", "Measure correction loops and invalid-write prevention together."),
    ],
    "document_review": [
        ("source_linked_review", "Make document corrections source-linked", "Showing the exact source passage reduces review ambiguity.", "Keep original document text authoritative and require caregiver approval.", "More source detail can increase review time.", "Measure correction accuracy and review time."),
    ],
    "human_validation": [
        ("review_step_audit", "Audit whether the human review step is necessary and usable", "A clearer review boundary improves oversight without assuming review is a defect.", "Map what the reviewer sees, what they decide and what remains uncertain.", "Removing review can reduce safety; preserve approval authority.", "Validate review comprehension and error interception."),
    ],
    "capability_gap": [
        ("workflow_validation", "Validate the unmet workflow before building a feature", "A small workflow study prevents building a feature for an incorrectly framed need.", "Interview or observe consented caregivers and map the current workaround.", "Research takes time and may not generalize beyond the pilot.", "Require repeated, specific evidence before feature commitment."),
    ],
}

def propose_strategy_options(weakness_type: str) -> list[dict]:
    options = _STRATEGIES.get(weakness_type, [
        ("evidence_first", "Improve evidence before selecting an intervention", "Better evidence reduces the risk of solving the wrong problem.", "Instrument the missing denominator and validate the weakness with a small, consented review.", "Delays implementation until evidence improves.", "Measure the missing evidence and reassess the priority."),
    ])
    return [
        {
            "strategy_id": strategy_id,
            "title": title,
            "hypothesis": hypothesis,
            "intervention": intervention,
            "tradeoffs": tradeoffs,
            "validation": validation,
            "requires_human_approval": True,
            "reversible": True,
            "production_change_authorized": False,
        }
        for strategy_id, title, hypothesis, intervention, tradeoffs, validation in options
    ]
