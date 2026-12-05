"""Deterministic CIDE policy adapter for behavioural intelligence.

This module produces non-executing review candidates. It does not diagnose,
establish causation, send alerts, or write to the Living Care Record.
"""
from __future__ import annotations

from typing import Any

POLICY_VERSION = "behavioral-cide-policy.v1"


def evaluate_behavioral_intelligence(intelligence: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(intelligence, dict):
        intelligence = {}
    findings = intelligence.get("behavioural_findings") or []
    associations = intelligence.get("suspected_context_associations") or []
    medical = intelligence.get("possible_physical_or_medical_contributors") or []
    coverage = intelligence.get("coverage_and_uncertainty") or {}
    baseline = intelligence.get("baseline") or {}
    truncated = bool(coverage.get("source_scan_truncated"))

    candidates: list[dict[str, Any]] = []
    medical_reasons: list[str] = []
    medical_evidence: set[str] = set()
    medical_source_records: set[str] = set()
    sudden_change = False
    for item in medical:
        if not isinstance(item, dict):
            continue
        sudden = bool(item.get("sudden_change_language_present"))
        sudden_change = sudden_change or sudden
        contributors = item.get("possible_contributors") or []
        temporal = item.get("temporally_associated_observations") or []
        if sudden:
            medical_reasons.append("Source wording describes a sudden or marked behavioural change.")
        if contributors or temporal:
            medical_reasons.append("Physical or medical observations were recorded near a behavioural episode.")
        medical_evidence.update(str(x) for x in (item.get("evidence_ids") or []) if x)
        medical_source_records.update(str(x) for x in (item.get("source_record_ids") or []) if x)
    if medical_reasons:
        candidates.append({
            "candidate_id": "behavioural_medical_review",
            "candidate_type": "professional_assessment_review",
            "priority": "prompt_review" if sudden_change else "routine_review",
            "status": "advisory_not_actioned",
            "title": "Consider prompt medical assessment" if sudden_change else "Consider physical or medical factors",
            "reason": " ".join(dict.fromkeys(medical_reasons)),
            "evidence_ids": sorted(medical_evidence),
            "source_record_ids": sorted(medical_source_records),
            "required_human_action": (
                "A caregiver should contact an appropriate healthcare professional promptly. Seek urgent help if the person is acutely unwell or in immediate danger."
                if sudden_change else
                "Consider discussing new, persistent or concerning physical changes with an appropriate healthcare professional. Seek urgent help if the person is acutely unwell or in immediate danger."
            ),
            "prohibited_inference": "This finding does not identify a condition or establish that a physical observation caused the behaviour.",
        })


    recurring = [
        item for item in findings
        if isinstance(item, dict) and item.get("pattern_status") == "recurring_observations"
    ]
    if associations or recurring:
        evidence_ids = {
            str(value)
            for item in list(associations) + recurring
            if isinstance(item, dict)
            for value in (item.get("evidence_ids") or [])
            if value
        }
        source_record_ids = {
            str(value)
            for item in list(associations) + recurring
            if isinstance(item, dict)
            for value in (item.get("source_record_ids") or [])
            if value
        }
        candidates.append({
            "candidate_id": "behavioural_pattern_review",
            "candidate_type": "caregiver_context_review",
            "priority": "routine_review",
            "status": "advisory_not_actioned",
            "title": "Review the recurring circumstances",
            "reason": "Repeated behavioural observations or suspected context associations are recorded. Review the original reports and consider whether relevant circumstances are missing.",
            "evidence_ids": sorted(evidence_ids),
            "source_record_ids": sorted(source_record_ids),
            "required_human_action": "Review the source observations and add context only if it is known. Do not assume an associated circumstance is the cause.",
            "prohibited_inference": "Repeated association is not proof of a trigger, and recurrence alone does not establish dementia progression.",
        })

    caregiver_support_dimensions = {
        "caregiver_impact", "supervision_requirement", "care_task_difficulty",
    }
    caregiver_support_associations = [
        item for item in associations
        if isinstance(item, dict)
        and item.get("association_status") == "suspected_association"
        and item.get("context_dimension") in caregiver_support_dimensions
    ]
    if caregiver_support_associations:
        caregiver_evidence = {
            str(value)
            for item in caregiver_support_associations
            for value in (item.get("evidence_ids") or [])
            if value
        }
        caregiver_source_records = {
            str(value)
            for item in caregiver_support_associations
            for value in (item.get("source_record_ids") or [])
            if value
        }
        candidates.append({
            "candidate_id": "behavioural_caregiver_support_review",
            "candidate_type": "caregiver_support_review",
            "priority": "routine_review",
            "status": "advisory_not_actioned",
            "title": "Review caregiver support needs",
            "reason": "Caregiver reports repeatedly describe care difficulty or supervision needs alongside behavioural episodes. Additional practical support may be worth discussing.",
            "evidence_ids": sorted(caregiver_evidence),
            "source_record_ids": sorted(caregiver_source_records),
            "required_human_action": "Consider discussing practical support, shared supervision or respite options with family or an appropriate care professional, based on the caregiver's own assessment.",
            "prohibited_inference": "These reports do not diagnose caregiver stress or burnout, and do not prove that the behaviour caused the added care burden.",
        })

    if not candidates:
        candidates.append({
            "candidate_id": "behavioural_observation_continuity",
            "candidate_type": "observation_continuity",
            "priority": "informational",
            "status": "advisory_not_actioned",
            "title": "Continue recording meaningful changes",
            "reason": "The available accepted observations do not currently support a stronger behavioural review candidate.",
            "evidence_ids": [],
            "source_record_ids": [],
            "required_human_action": "Record a meaningful change when it occurs. Do not interpret missing reports as evidence that the behaviour did not happen.",
            "prohibited_inference": "No detected pattern does not mean no behavioural concern exists.",
        })

    limitations = [
        "This is a deterministic review aid, not a diagnosis, clinical assessment, or emergency triage service.",
        "A suspected association is not an established trigger or cause.",
        "A personal baseline is not established unless the source assessment explicitly says so.",
        "No intervention or care-plan change is executed by this policy.",
    ]
    if coverage.get("observation_coverage") != "covered":
        limitations.append("Observation coverage is not established; recorded counts cannot be interpreted as true frequency or absence.")
    if truncated:
        limitations.append("The source scan was truncated; this assessment may omit relevant observations.")

    return {
        "policy_version": POLICY_VERSION,
        "status": "review_candidates_available",
        "person_id": intelligence.get("person_id"),
        "evaluated_at": intelligence.get("as_of"),
        "decision_authority": "advisory_only",
        "automatic_actions_taken": [],
        "care_record_writes": 0,
        "baseline_status": baseline.get("status", "not_established"),
        "source_scan_truncated": truncated,
        "decision_candidates": candidates,
        "limitations": limitations,
    }
