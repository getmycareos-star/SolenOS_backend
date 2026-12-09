"""Explicit impact assessment for product-quality weaknesses.

Impact is deliberately split into observed reach and potential consequence.
This module never claims clinical harm, caregiver burden reduction, or causality
from event counts alone.
"""
from __future__ import annotations

def assess_product_impact(event_name: str, workflow: str, event_count: int, distinct_people: int) -> dict:
    base_event_name = event_name[len("recurrence_"):] if event_name.startswith("recurrence_") else event_name
    if base_event_name.startswith("feedback_"):
        category = base_event_name[len("feedback_"):]
    else:
        category = None

    profiles = {
        "api_write_failed": ("data_persistence_and_workflow_interruption", "high", "potentially_relevant"),
        "save_failed": ("data_persistence_and_workflow_interruption", "high", "potentially_relevant"),
        "retrieval_empty": ("care_context_retrieval_gap", "high", "potentially_relevant"),
        "document_extraction_failed": ("document_access_and_review_burden", "moderate", "potentially_relevant"),
        "workflow_abandoned": ("workflow_completion_and_interaction_burden", "moderate", "not_established"),
        "validation_failed": ("input_friction_and_rework", "moderate", "not_established"),
        "navigation_repeated": ("navigation_and_backtracking_friction", "low", "not_established"),
        "ai_suggestion_rejected": ("human_ai_review_effort", "low", "not_established"),
        "ai_suggestion_corrected": ("human_ai_review_effort", "low", "not_established"),
        "document_review_corrected": ("document_review_effort", "low", "potentially_relevant"),
    }
    feedback_profiles = {
        "incorrect_ai": ("human_ai_trust_and_review", "high", "not_established"),
        "missing_context": ("care_context_continuity", "high", "potentially_relevant"),
        "difficult": ("caregiver_reported_interaction_burden", "moderate", "not_established"),
        "too_many_questions": ("caregiver_reported_interaction_burden", "moderate", "not_established"),
        "confusing": ("caregiver_reported_usability_friction", "moderate", "not_established"),
        "document_problem": ("document_access_and_review_burden", "moderate", "potentially_relevant"),
        "missing_feature": ("reported_capability_gap", "low", "not_established"),
        "human_validation": ("human_review_requirement", "low", "not_established"),
        "help_improve": ("unspecified_feedback", "low", "not_established"),
        "other": ("unspecified_feedback", "low", "not_established"),
    }
    profile = feedback_profiles.get(category) if category is not None else profiles.get(base_event_name)
    if profile is None:
        return {
            "potential_consequence": "unclassified",
            "potential_severity": "unknown",
            "continuity_relevance": "not_established",
            "observed_reach": {"event_count": int(event_count), "distinct_people": int(distinct_people)},
            "caregiver_burden_evidence": "not_observed",
            "measured_caregiver_impact": False,
            "causal_effect_established": False,
            "assumptions": [],
            "missing_evidence": ["validated_impact_taxonomy"],
        }
    consequence, severity, continuity = profile
    if category in {"difficult", "too_many_questions", "confusing"}:
        burden = "caregiver_reported_feedback_category"
    elif base_event_name == "workflow_abandoned":
        burden = "interaction_behavior_proxy_not_self_report"
    else:
        burden = "not_directly_observed"

    return {
        "potential_consequence": consequence,
        "potential_severity": severity,
        "continuity_relevance": continuity,
        "observed_reach": {
            "event_count": int(event_count),
            "distinct_people": int(distinct_people),
        },
        "caregiver_burden_evidence": burden,
        "measured_caregiver_impact": False,
        "causal_effect_established": False,
        "assumptions": [
            "Potential consequence is an expert review classification, not observed harm.",
            "Event count and distinct people describe reach, not a failure rate.",
            "Care continuity relevance does not establish that a care task was missed.",
        ],
        "missing_evidence": [
            "matched_workflow_attempt_denominator",
            "caregiver_time_or_effort_measurement",
            "downstream_continuity_outcome",
            "matched_before_after_cohort",
        ],
    }
