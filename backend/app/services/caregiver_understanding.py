"""Evidence-separated caregiver understanding projection for Companion.

This is a deterministic composition of already-authorized caregiver-scoped
records. It does not infer psychological state, calculate a wellbeing score,
or write to the Living Care Record.
"""
from __future__ import annotations

from typing import Any


def _bounded_strings(value: Any, *, limit: int = 8, item_limit: int = 100) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [
        str(item).strip()[:item_limit]
        for item in value[:limit]
        if isinstance(item, str) and item.strip()
    ]


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def build_caregiver_understanding(
    caregiver_context: dict[str, Any] | None,
    *,
    historical_dialogue_themes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose separate caregiver evidence channels without blending their meaning.

    The caller must supply context already scoped to the authenticated caregiver
    and active care-record grant. Historical dialogue is optional and remains
    explicitly separate from structured voluntary capacity reports.
    """
    context = caregiver_context if isinstance(caregiver_context, dict) else {}
    assessment = context.get("caregiver_capacity_assessment")
    assessment = assessment if isinstance(assessment, dict) else {}
    capacity = context.get("caregiver_capacity")
    capacity = capacity if isinstance(capacity, dict) else {}
    preferences = context.get("adaptation_preferences")
    preferences = preferences if isinstance(preferences, dict) else {}
    demand = context.get("caregiver_demand_reconciliation")
    demand = demand if isinstance(demand, dict) else {}

    dimensions = assessment.get("dimensions")
    dimensions = dimensions if isinstance(dimensions, dict) else {}
    normalized_dimensions = {}
    for name, item in list(dimensions.items())[:12]:
        if not isinstance(name, str) or not isinstance(item, dict):
            continue
        normalized_dimensions[name[:80]] = {
            "status": str(item.get("status") or "unknown")[:40],
            "latest_value": (
                str(item.get("latest_value"))[:48]
                if item.get("latest_value") is not None else None
            ),
            "reported_at": (
                str(item.get("occurred_at"))[:64]
                if item.get("occurred_at") else None
            ),
            "persistent_pressure_reported": (
                item.get("persistent_pressure_reported")
                if isinstance(item.get("persistent_pressure_reported"), bool)
                else None
            ),
        }

    evidence = assessment.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    demand_status = str(demand.get("state") or "not_available")[:48]
    demand_partial = bool(demand.get("partial", True))
    dialogue = historical_dialogue_themes if isinstance(historical_dialogue_themes, dict) else {}
    themes = dialogue.get("themes") if isinstance(dialogue.get("themes"), list) else []
    safe_themes = []
    for item in themes[:4]:
        if not isinstance(item, dict):
            continue
        theme = item.get("theme")
        if not isinstance(theme, str) or not theme.strip():
            continue
        safe_themes.append({
            "theme": theme[:64],
            "report_count": _count(item.get("report_count")),
            "distinct_session_count": _count(item.get("distinct_session_count")),
            "reported_span_days": _count(item.get("reported_span_days")),
            "source_type": "historical_companion_dialogue",
            "current_state_established": False,
        })

    capacity_value = str(capacity.get("capacity") or "unknown")
    assessment_state = str(assessment.get("state") or "insufficient_information")
    selected_short = preferences.get("response_length") == "short"
    selected_reduced = preferences.get("interaction_density") == "reduced"
    explicitly_limited = capacity_value in {"limited", "very_limited"}
    reported_pressure = (
        assessment_state in {"emerging_pressure", "increasing_strain", "sustainability_concern"}
        or capacity.get("kind") == "burden_report"
        or capacity.get("burden_signal_active") is True
    )
    information_need = (
        assessment_state == "support_or_information_need_reported"
        or any(
            isinstance(item, dict) and item.get("latest_value") in {"some_questions", "uncertain", "needs_explanation", "low"}
            for name, item in normalized_dimensions.items()
            if name in {"care_confidence", "condition_understanding"}
        )
    )
    reduced_load = selected_reduced or explicitly_limited or reported_pressure
    adaptation_basis = []
    if selected_reduced:
        adaptation_basis.append("caregiver_selected_interaction_preference")
    if selected_short:
        adaptation_basis.append("caregiver_selected_response_length")
    if explicitly_limited or reported_pressure:
        adaptation_basis.append("explicit_caregiver_capacity_report_or_assessment")
    if information_need:
        adaptation_basis.append("explicit_information_or_confidence_need")

    return {
        "schema_version": 1,
        "status": (
            "available"
            if assessment or capacity or preferences or demand or safe_themes
            else "insufficient_information"
        ),
        "structured_capacity_report": {
            "kind": str(capacity.get("kind") or "not_reported")[:40],
            "capacity": (
                str(capacity.get("capacity"))[:40]
                if capacity.get("capacity") is not None else None
            ),
            "available_time": (
                str(capacity.get("available_time"))[:40]
                if capacity.get("available_time") is not None else None
            ),
            "burden_signal_active": (
                capacity.get("burden_signal_active")
                if isinstance(capacity.get("burden_signal_active"), bool) else None
            ),
            "reported_at": (
                str(capacity.get("reported_at"))[:64]
                if capacity.get("reported_at") else None
            ),
            "source": "caregiver_report" if capacity else "not_reported",
        },
        "structured_capacity_assessment": {
            "state": str(assessment.get("state") or "insufficient_information")[:64],
            "state_is_diagnostic": False,
            "thresholds_validated": (
                assessment.get("thresholds_validated")
                if isinstance(assessment.get("thresholds_validated"), bool) else False
            ),
            "reason_codes": _bounded_strings(assessment.get("reason_codes")),
            "pressure_dimensions": _bounded_strings(assessment.get("pressure_dimensions")),
            "persistent_pressure_dimensions": _bounded_strings(
                assessment.get("persistent_pressure_dimensions")
            ),
            "severe_pressure_dimensions": _bounded_strings(
                assessment.get("severe_pressure_dimensions")
            ),
            "dimensions": normalized_dimensions,
            "evidence_partial": bool(evidence.get("partial", True)),
            "sample_truncated": bool(evidence.get("sample_truncated", True)),
            "source_policy": str(assessment.get("source_policy") or "unknown")[:64],
        },
        "caregiving_demand_reconciliation": {
            "status": demand_status,
            "partial": demand_partial,
            "scope": str(demand.get("scope") or "unknown")[:80],
            "explicitly_accepted_responsibilities": _count(demand.get("explicitly_accepted_responsibilities")),
            "unconfirmed_or_inferred_responsibilities": _count(demand.get("unconfirmed_or_inferred_responsibilities")),
            "responsibility_gaps_or_rejections": _count(demand.get("responsibility_gaps_or_rejections")),
            "assigned_unresolved_open_loops": _count(demand.get("assigned_unresolved_open_loops")),
            "high_or_urgent_open_loops": _count(demand.get("high_or_urgent_open_loops")),
            "past_deadline_open_loops": _count(demand.get("past_deadline_open_loops")),
            "accepted_or_executed_handoffs": _count(demand.get("accepted_or_executed_handoffs")),
            "pending_handoffs": _count(demand.get("pending_handoffs")),
            "open_or_partially_covered_responsibility_gaps": _count(demand.get("open_or_partially_covered_responsibility_gaps")),
            "limitations": _bounded_strings(demand.get("limitations"), limit=5, item_limit=220),
        },
        "caregiver_selected_preferences": {
            key: preferences[key]
            for key in (
                "response_length", "interaction_density", "reminder_tolerance",
                "preferred_check_in", "accessibility_needs",
            )
            if key in preferences
        },
        "response_adaptation": {
            "interaction_mode": "reduced_load" if reduced_load else "standard",
            "response_length": "short" if selected_short or explicitly_limited or reported_pressure else "standard",
            "max_follow_up_questions": 1 if reduced_load else None,
            "max_optional_next_steps": 1 if reduced_load else None,
            "offer_explanation_when_information_need_reported": bool(information_need),
            "consider_optional_practical_support": bool(reported_pressure),
            "basis": adaptation_basis,
            "not_a_diagnosis": True,
            "safety_information_must_not_be_omitted": True,
        },
        "historical_dialogue_patterns": {
            "status": str(dialogue.get("status") or "separate_context_channel")[:48],
            "themes": safe_themes,
            "source_type": "historical_companion_dialogue",
            "current_state_established": False,
        },
        "interpretation_rules": [
            "Structured capacity reports are voluntary caregiver self-reports, not clinical findings.",
            "Historical dialogue patterns are not evidence of the caregiver's current state.",
            "Do not combine structured reports and dialogue themes into a score or diagnosis.",
            "Missing, stale, truncated, or unknown information is not evidence of wellbeing or recovery.",
            "Caregiver wellbeing disclosures are private and must not be copied into the care recipient's LCR or shared summaries without explicit authorization.",
            "Use explicit preferences and the current message to adapt interaction; preserve safety-critical information.",
        ],
        "lcr_write": False,
        "composite_wellbeing_score": None,
    }
