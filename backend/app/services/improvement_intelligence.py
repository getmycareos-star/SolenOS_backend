"""Evidence-bounded self-assessment for SolenOS improvement capabilities.

This module is a deterministic, read-only projection. It never writes LCR facts,
creates tasks, infers clinical states, or treats absent reporting as stability.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

ENGINE_VERSION = "solenos-improvement-intelligence.v1"
CAPABILITIES = (
    "continuous_care_understanding",
    "personal_baseline_refinement",
    "information_quality",
    "care_coordination",
    "intelligence_quality",
    "caregiver_adaptation",
    "early_identification",
    "caregiver_burden_reduction",
    "information_integration",
    "relationship_discovery",
    "trust_and_reliability",
    "capability_gap_detection",
    "care_continuity",
    "autonomous_quality_assurance",
    "strategic_capability_evolution",
)


def _sha256(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def evaluate_quality_metric(
    *,
    metric: str,
    numerator: int | None,
    denominator: int | None,
    observation_window_days: int | None,
    minimum_denominator: int,
) -> dict[str, Any]:
    """Return a rate only when its evidence contract is satisfied."""
    reasons: list[str] = []
    if numerator is None or denominator is None:
        reasons.append("numerator_or_denominator_missing")
    if observation_window_days is None or observation_window_days <= 0:
        reasons.append("observation_window_missing_or_invalid")
    if minimum_denominator <= 0:
        reasons.append("minimum_evidence_threshold_invalid")
    if denominator is not None and denominator < 0:
        reasons.append("denominator_negative")
    if numerator is not None and numerator < 0:
        reasons.append("numerator_negative")
    if numerator is not None and denominator is not None:
        if numerator > denominator:
            reasons.append("numerator_exceeds_denominator")
    if denominator is not None and denominator < minimum_denominator:
        reasons.append("insufficient_sample_size")
    valid = not reasons
    return {
        "metric": metric,
        "status": "measurable" if valid else "insufficient_evidence",
        "numerator": numerator if valid else None,
        "denominator": denominator if valid else None,
        "rate": (numerator / denominator) if valid and denominator else None,
        "observation_window_days": observation_window_days if valid else None,
        "minimum_denominator": minimum_denominator,
        "evidence_reasons": reasons,
        "interpretation_limit": (
            "Descriptive rate only; it does not establish causation or clinical outcome."
            if valid else
            "No rate is calculated until numerator, denominator, observation window and minimum evidence threshold are valid."
        ),
    }


def build_improvement_intelligence(
    *,
    person_understanding: dict[str, Any],
    coordination_snapshot: dict[str, Any] | None = None,
    caregiver_experience_snapshot: dict[str, Any] | None = None,
    quality_measurements: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build independent readiness dimensions and evidence-backed capability gaps.

    Optional operational snapshots must be explicitly supplied by their owning
    subsystems. Missing snapshots remain unknown; they are never synthesized.
    """
    projection = person_understanding if isinstance(person_understanding, dict) else {}
    dimensions = projection.get("dimensions") if isinstance(projection.get("dimensions"), dict) else {}
    gaps: list[dict[str, Any]] = []
    capability_states: dict[str, dict[str, Any]] = {}

    def add_gap(code: str, capability: str, reason: str, evidence: list[str] | None = None) -> None:
        gaps.append({
            "gap_code": code,
            "capability": capability,
            "reason": reason,
            "evidence_record_ids": sorted({str(x) for x in (evidence or []) if x}),
            "action": "review_required",
            "creates_care_fact": False,
            "creates_task": False,
        })

    for capability in CAPABILITIES:
        capability_states[capability] = {
            "status": "unknown",
            "evidence_count": 0,
            "evidence_record_ids": [],
            "interpretation_limit": "No capability-specific operational evidence was supplied.",
        }

    dimension_states: list[str] = []
    for name, item in dimensions.items():
        if not isinstance(item, dict):
            continue
        evidence_ids = item.get("evidence_record_ids") or []
        evidence_ids = [str(x) for x in evidence_ids if x]
        evidence_count = int(item.get("evidence_record_count") or len(evidence_ids))
        state = "supported" if item.get("status") == "available" and evidence_count > 0 else (
            "partial" if item.get("status") == "partial" or evidence_count > 0 else "unknown"
        )
        dimension_states.append(state)
        current = capability_states["continuous_care_understanding"]
        current["evidence_count"] += evidence_count
        current["evidence_record_ids"] = sorted(set(current["evidence_record_ids"]) | set(evidence_ids))
        if state != "supported":
            add_gap(
                "person_dimension_not_fully_supported",
                "continuous_care_understanding",
                f"{name}:{item.get('status', 'unknown')}",
                evidence_ids,
            )
        if item.get("baseline_status", "unknown") == "unknown":
            add_gap("personal_baseline_not_established", "personal_baseline_refinement", name, evidence_ids)
        if item.get("conflicts"):
            add_gap("unresolved_information_conflict", "information_quality", name, evidence_ids)
        if item.get("missing_information"):
            add_gap("missing_information_reported", "information_quality", name, evidence_ids)

    # Capability readiness is derived only from explicit source evidence.
    baseline_evidence = [
        row for item in dimensions.values() if isinstance(item, dict)
        for row in (item.get("personal_baselines") or []) + (item.get("caregiver_designated_baselines") or [])
        if isinstance(row, dict)
    ]
    established_baselines = [
        row for row in baseline_evidence if row.get("baseline_state") == "established"
    ]
    pending_baselines = [
        row for item in dimensions.values() if isinstance(item, dict)
        for row in (item.get("baseline_candidates_pending_review") or [])
        if isinstance(row, dict)
    ]
    capability_states["personal_baseline_refinement"].update({
        "status": "supported" if established_baselines else "partial" if pending_baselines or baseline_evidence else "unknown",
        "evidence_count": len(baseline_evidence) + len(pending_baselines),
        "evidence_record_ids": sorted({
            str(row.get("record_id")) for row in baseline_evidence + pending_baselines
            if row.get("record_id")
        }),
        "interpretation_limit": "Baseline presence is not proof of stability; qualification and subject-specific observation coverage remain authoritative.",
    })
    conflict_rows = [
        row for item in dimensions.values() if isinstance(item, dict)
        for row in item.get("conflicts", []) if isinstance(row, dict)
    ]
    missing_rows = [
        row for item in dimensions.values() if isinstance(item, dict)
        for row in item.get("missing_information", []) if isinstance(row, dict)
    ]
    capability_states["information_quality"].update({
        "status": "partial" if conflict_rows or missing_rows else "unknown",
        "evidence_count": len(conflict_rows) + len(missing_rows),
        "evidence_record_ids": sorted({
            str(row.get("record_id")) for row in conflict_rows + missing_rows
            if row.get("record_id")
        }),
        "interpretation_limit": "Detected gaps are surfaced; absence of a detected gap is not proof that all information is complete or correct.",
    })
    if dimension_states:
        if all(state == "supported" for state in dimension_states):
            understanding_readiness = "supported"
        elif any(state != "unknown" for state in dimension_states):
            understanding_readiness = "partial"
        else:
            understanding_readiness = "unknown"
        capability_states["continuous_care_understanding"]["status"] = understanding_readiness

    manifest = projection.get("dependency_manifest") if isinstance(projection.get("dependency_manifest"), dict) else {}
    manifest_complete = manifest.get("status") == "complete"
    capability_states["trust_and_reliability"].update({
        "status": "partial",
        "evidence_count": len(manifest.get("historical_sources") or {}),
        "evidence_record_ids": [],
        "interpretation_limit": "Projection dependency completeness is not proof of persistence, authorization or correction-propagation reliability.",
    })
    if not manifest_complete:
        add_gap("person_understanding_dependency_manifest_incomplete", "trust_and_reliability", "The person-understanding projection does not provide a complete dependency manifest.")

    if isinstance(coordination_snapshot, dict):
        coordination_status = coordination_snapshot.get("status")
        capability_states["care_coordination"].update({
            "status": coordination_status if coordination_status in {"supported", "partial", "unknown"} else "unknown",
            "evidence_count": int(coordination_snapshot.get("evidence_count") or 0),
            "evidence_record_ids": sorted({str(x) for x in coordination_snapshot.get("evidence_record_ids", []) if x}),
        })
    else:
        add_gap("coordination_evidence_not_supplied", "care_coordination", "No coordination evidence snapshot was supplied to the improvement assessment.")

    if isinstance(caregiver_experience_snapshot, dict):
        experience_status = caregiver_experience_snapshot.get("status")
        capability_states["caregiver_burden_reduction"].update({
            "status": experience_status if experience_status in {"supported", "partial", "unknown"} else "unknown",
            "evidence_count": int(caregiver_experience_snapshot.get("evidence_count") or 0),
            "evidence_record_ids": [],
            "interpretation_limit": "Caregiver burden requires measured caregiver-reported or matched workflow evidence.",
        })
    else:
        add_gap("caregiver_experience_evidence_not_supplied", "caregiver_burden_reduction", "No measured caregiver-experience evidence was supplied.")

    # No supplied operational evidence means these capabilities remain unknown.
    # A sophisticated projection is not evidence that a workflow was executed.
    for capability in (
        "intelligence_quality", "caregiver_adaptation", "early_identification",
        "information_integration", "relationship_discovery", "capability_gap_detection",
        "care_continuity", "autonomous_quality_assurance", "strategic_capability_evolution",
    ):
        if capability_states[capability]["status"] == "unknown":
            add_gap("capability_specific_evidence_not_supplied", capability, "No operational evidence was supplied for this capability.")

    metric_names = (
        "information_completeness", "provenance_coverage",
        "contradiction_resolution", "baseline_stability",
        "change_detection_precision", "missed_change_rate",
        "retrieval_accuracy", "handoff_completeness",
        "correction_propagation", "caregiver_effort",
        "persistence_reliability", "unsupported_inference_rate",
    )
    metrics: dict[str, dict[str, Any]] = {
        name: {
            "metric": name,
            "status": "insufficient_evidence",
            "numerator": None,
            "denominator": None,
            "rate": None,
            "observation_window_days": None,
            "minimum_denominator": None,
            "evidence_reasons": ["no_validated_measurement_supplied"],
            "interpretation_limit": "No rate is calculated without a validated numerator, denominator, observation window and minimum evidence threshold.",
        }
        for name in metric_names
    }
    for raw in quality_measurements or []:
        if not isinstance(raw, dict) or not raw.get("metric"):
            continue
        name = str(raw["metric"])
        metrics[name] = evaluate_quality_metric(
            metric=name,
            numerator=raw.get("numerator"),
            denominator=raw.get("denominator"),
            observation_window_days=raw.get("observation_window_days"),
            minimum_denominator=int(raw.get("minimum_denominator") or 1),
        )

    understanding_status = projection.get("status", "unknown")
    intelligence_status = (
        "partial" if any(
            isinstance(item, dict) and (
                item.get("changes") or item.get("patterns") or item.get("behavioural_findings")
            )
            for item in dimensions.values()
        ) else "unknown"
    )
    execution_status = capability_states["care_coordination"]["status"]
    experience_status = capability_states["caregiver_burden_reduction"]["status"]
    independent_dimensions = {
        "understanding": {"status": understanding_status, "source": "person_understanding_projection"},
        "intelligence": {"status": intelligence_status, "source": "explicit_change_pattern_and_finding_evidence"},
        "execution": {"status": execution_status, "source": "coordination_snapshot" if coordination_snapshot is not None else "not_supplied"},
        "experience": {"status": experience_status, "source": "caregiver_experience_snapshot" if caregiver_experience_snapshot is not None else "not_supplied"},
    }
    fingerprint_payload = {
        "engine_version": ENGINE_VERSION,
        "person_understanding_dependency_sha256": manifest.get("dependency_snapshot_sha256"),
        "capability_states": capability_states,
        "gaps": gaps,
        "metrics": metrics,
        "independent_dimensions": independent_dimensions,
    }
    return {
        "engine_version": ENGINE_VERSION,
        "status": "available" if any(v["status"] != "unknown" for v in independent_dimensions.values()) else "unknown",
        "read_only": True,
        "lcr_is_sole_source_of_truth": True,
        "ai_may_auto_accept_care_facts": False,
        "clinical_diagnosis_or_prediction": False,
        "independent_dimensions": independent_dimensions,
        "capabilities": capability_states,
        "capability_gaps": gaps,
        "quality_metrics": metrics,
        "quality_metric_policy": {
            "requires_numerator_denominator_window_and_minimum_evidence": True,
            "insufficient_evidence_is_not_zero": True,
            "aggregate_health_score": False,
        },
        "reproducibility": {
            "input_dependency_sha256": manifest.get("dependency_snapshot_sha256"),
            "projection_sha256": _sha256(fingerprint_payload),
            "deterministic_for_same_inputs_and_engine_version": True,
        },
        "safety_invariants": {
            "derived_projection_only": True,
            "no_lcr_mutation": True,
            "no_task_creation": True,
            "missing_observation_is_not_stability": True,
            "relationships_are_not_causation": True,
            "caregiver_private_data_requires_existing_authorization": True,
        },
    }
