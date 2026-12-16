"""Integrated, deterministic self-assessment over evidence supplied by existing systems.

This module is deliberately an orchestrator, not a second care-intelligence engine.
Providers return references and measured facts from their owning subsystem. Missing
providers or missing evidence remain explicit; no synthetic evidence is generated.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

ENGINE_VERSION = "solenos-self-assessment.v2"
REGISTRY_VERSION = "1.0.0"
STATUSES = {"unknown", "insufficient_evidence", "partial", "operational", "degraded", "blocked"}

CAPABILITY_REGISTRY = (
    ("continuous_care_understanding", "Person Understanding Engine and LCR context", ("dimensions", "freshness", "retrieval")),
    ("personal_baseline_refinement", "Personal baseline taxonomy and baseline history", ("coverage", "stability", "uncertainty")),
    ("information_quality", "LCR provenance, contradictions and information gaps", ("provenance", "conflicts", "missing_information")),
    ("care_coordination", "Coordination Engine, appointments and handoffs", ("responsibilities", "questions", "outcomes")),
    ("intelligence_quality", "Quality Engine and retrieval evaluation", ("grounding", "detection", "unsupported_conclusions")),
    ("caregiver_adaptation", "Caregiver Adaptation Engine", ("authorization", "integration", "usefulness")),
    ("early_identification", "Behavioural intelligence and longitudinal observations", ("longitudinal_evidence", "reviewed_changes")),
    ("caregiver_burden_reduction", "Product learning, caregiver feedback and workflow telemetry", ("effort", "duplication", "repeated_entry", "clarification_burden", "context_reuse", "workflow_friction")),
    ("information_integration", "LCR context and source ingestion", ("source_coverage", "reconciliation", "lineage")),
    ("relationship_discovery", "Behavioural intelligence and temporal associations", ("evidence_links", "uncertainty", "review")),
    ("trust_and_reliability", "Persistence, authorization, provenance and dependencies", ("integrity", "isolation", "correction_propagation")),
    ("capability_gap_detection", "Self-Assessment registry and evidence coverage", ("registry_coverage", "unsupported_capabilities")),
    ("care_continuity", "Handoff lifecycle and coordination records", ("transfer_completeness", "unresolved_matters")),
    ("autonomous_quality_assurance", "Quality Engine and PostgreSQL-backed test evidence", ("contract_coverage", "latest_test_run")),
    ("strategic_capability_evolution", "Product learning and controlled experiment workflows", ("recurring_weaknesses", "verified_experiments")),
)

def _baseline_preference_version(db, person_id: str, caregiver_id: str, recorded_at: datetime) -> int | None:
    """Resolve the preference cohort for a baseline without trusting legacy profile counters."""
    from app.models.caregiver_adaptation import CaregiverAdaptationProfile, CaregiverAdaptationRevision

    revisions = db.query(CaregiverAdaptationRevision).filter(
        CaregiverAdaptationRevision.person_id == str(person_id),
        CaregiverAdaptationRevision.caregiver_id == str(caregiver_id),
        CaregiverAdaptationRevision.created_at <= recorded_at,
    ).order_by(
        CaregiverAdaptationRevision.version.asc(),
        CaregiverAdaptationRevision.created_at.asc(),
        CaregiverAdaptationRevision.id.asc(),
    ).all()
    if revisions:
        latest = revisions[-1]
        if int(latest.preference_version or 0) > 0:
            return int(latest.preference_version)
        version = 1 if revisions[0].change_source in {"explicit_preference", "restore"} else 0
        for revision in revisions[1:]:
            if revision.change_source in {"explicit_preference", "restore"}:
                version += 1
        return version

    profile = db.query(CaregiverAdaptationProfile).filter_by(
        person_id=str(person_id), caregiver_id=str(caregiver_id),
    ).first()
    if profile is None:
        return 0
    created_at = profile.created_at
    if created_at is not None:
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        if recorded_at < created_at:
            return 0
    return 1 if int(profile.version or 0) == 1 else None


def _digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

def assess_capability_registry(
    evidence_by_capability: dict[str, dict[str, Any]],
    *,
    source_revision: str | None = None,
    as_of: datetime | None = None,
    quality_metrics: dict[str, dict[str, Any]] | None = None,
    evidence_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assess all registered capabilities from provider evidence only.

    Provider payload contract:
      status: one of STATUSES (provider's evidence judgment)
      evidence: list of {source, ref, observed_at, revision}
      reasons: list[str]
      dimensions: optional mapping of named checks to explicit statuses
    """
    assessed_at = (as_of or datetime.now(timezone.utc)).astimezone(timezone.utc)
    capabilities: dict[str, dict[str, Any]] = {}
    for key, owner, dimensions in CAPABILITY_REGISTRY:
        supplied = evidence_by_capability.get(key)
        if not isinstance(supplied, dict):
            supplied = {}
        raw_status = supplied.get("status", "unknown")
        status = raw_status if raw_status in STATUSES else "blocked"
        evidence = supplied.get("evidence") if isinstance(supplied.get("evidence"), list) else []
        valid_evidence = [
            item for item in evidence
            if isinstance(item, dict) and item.get("source") and item.get("ref") and item.get("observed_at")
        ]
        reasons = [str(x) for x in supplied.get("reasons", []) if x]
        if status == "operational" and not valid_evidence:
            status = "insufficient_evidence"
            reasons.append("operational_status_requires_traceable_evidence")
        if status == "operational" and supplied.get("reliability_verified") is not True:
            status = "partial" if valid_evidence else "insufficient_evidence"
            reasons.append("operational_status_requires_independent_reliability_verification")
        improvement_evidence = supplied.get("improvement_evidence")
        valid_improvement_evidence = (
            isinstance(improvement_evidence, list)
            and any(
                isinstance(item, dict) and item.get("source") and item.get("ref") and item.get("observed_at")
                for item in improvement_evidence
            )
        )
        if not supplied:
            reasons.append("evidence_provider_not_connected")
        capabilities[key] = {
            "status": status,
            "existing_system": owner,
            "required_dimensions": list(dimensions),
            "dimensions": supplied.get("dimensions") if isinstance(supplied.get("dimensions"), dict) else {},
            "evidence": sorted(valid_evidence, key=lambda item: (str(item.get("source")), str(item.get("ref")))),
            "evidence_count": len(valid_evidence),
            "source_revision": supplied.get("source_revision") or source_revision,
            "assessed_at": assessed_at.isoformat(),
            "reasons": sorted(set(reasons)),
            "exists": bool(supplied.get("exists", False)),
            "integrated": bool(supplied.get("integrated", False)),
            "adequate_evidence": bool(valid_evidence) and status not in {"unknown", "insufficient_evidence", "blocked"},
            "reliably_operational": status == "operational",
            "demonstrated_improvement": bool(
                supplied.get("demonstrated_improvement") is True and valid_improvement_evidence
            ),
            "improvement_evidence": (
                [item for item in improvement_evidence if isinstance(item, dict)
                 and item.get("source") and item.get("ref") and item.get("observed_at")]
                if valid_improvement_evidence else []
            ),
        }
    fingerprint_evidence_context = dict(evidence_context or {})
    # Execution path metadata is retained for audit, but cannot change the
    # deterministic care-assessment result for the same evidence snapshot.
    fingerprint_evidence_context.pop("refresh_scope", None)
    fingerprint_payload = {
        "engine_version": ENGINE_VERSION,
        "registry_version": REGISTRY_VERSION,
        "source_revision": source_revision,
        "capabilities": capabilities,
        "quality_metrics": quality_metrics or {},
        "evidence_context": fingerprint_evidence_context,
        "as_of": assessed_at.isoformat(),
    }
    statuses = [item["status"] for item in capabilities.values()]
    overall = "blocked" if "blocked" in statuses else (
        "degraded" if "degraded" in statuses else (
            "operational" if all(x == "operational" for x in statuses) else (
                "partial" if any(x in {"partial", "operational", "degraded"} for x in statuses)
                else "insufficient_evidence" if any(x == "insufficient_evidence" for x in statuses)
                else "unknown"
            )
        )
    )
    return {
        "engine_version": ENGINE_VERSION,
        "registry_version": REGISTRY_VERSION,
        "assessed_at": assessed_at.isoformat(),
        "source_revision": source_revision,
        "status": overall,
        "capabilities": capabilities,
        "capability_count": len(CAPABILITY_REGISTRY),
        "evidence_count": sum(item["evidence_count"] for item in capabilities.values()),
        "quality_metrics": quality_metrics or {},
        "evidence_context": evidence_context or {},
        "fingerprint": _digest(fingerprint_payload),
        "safety": {
            "derived_projection_only": True,
            "lcr_is_sole_source_of_truth": True,
            "ai_may_auto_accept_care_facts": False,
            "clinical_diagnosis_or_prediction": False,
            "aggregate_health_score": False,
            "missing_is_not_negative": True,
        },
    }


def merge_incremental_capability_evidence(
    previous_assessment: dict[str, Any],
    current_evidence: dict[str, dict[str, Any]],
    affected_capabilities: list[str] | tuple[str, ...],
) -> dict[str, dict[str, Any]]:
    """Reuse prior evidence only for capabilities outside the invalidated dependency set.

    Source collection may still be full while the LCR projection remains the
    authoritative shared dependency. This function makes capability-state
    recomposition incremental and deterministic; unknown dependencies must
    select all capabilities rather than calling this with an incomplete set.
    """
    previous = previous_assessment.get("capabilities")
    if not isinstance(previous, dict):
        return current_evidence
    affected = set(affected_capabilities)
    merged: dict[str, dict[str, Any]] = {}
    for capability, current in current_evidence.items():
        prior = previous.get(capability)
        if capability in affected or not isinstance(prior, dict):
            merged[capability] = current
            continue
        merged[capability] = {
            "status": prior.get("status", "unknown"),
            "exists": bool(prior.get("exists")),
            "integrated": bool(prior.get("integrated")),
            "evidence": list(prior.get("evidence") or []),
            "source_revision": prior.get("source_revision"),
            "reasons": list(prior.get("reasons") or []),
            "dimensions": dict(prior.get("dimensions") or {}),
            "demonstrated_improvement": bool(prior.get("demonstrated_improvement")),
            "improvement_evidence": list(prior.get("improvement_evidence") or []),
            "reliability_verified": bool(prior.get("reliably_operational")),
        }
    return merged


def persist_assessment_snapshot(
    db: Any,
    *,
    person_id: str,
    caregiver_id: str,
    assessment: dict[str, Any],
) -> Any:
    """Persist an immutable, idempotent snapshot in the caller's scoped transaction.

    The caller must already have passed caregiver authorization and must supply
    an assessment built from source-system evidence. This function never commits,
    changes LCR records, or accepts caregiver-supplied facts.
    """
    from app.models.self_assessment import SelfAssessmentSnapshot

    if not person_id or not caregiver_id:
        raise ValueError("person_id_and_caregiver_id_required")
    if not isinstance(assessment, dict) or assessment.get("engine_version") != ENGINE_VERSION:
        raise ValueError("unsupported_assessment_engine_version")
    fingerprint = assessment.get("fingerprint")
    if not isinstance(fingerprint, str) or len(fingerprint) != 64:
        raise ValueError("assessment_fingerprint_required")
    status = assessment.get("status")
    if status not in STATUSES:
        raise ValueError("invalid_assessment_status")

    existing = (
        db.query(SelfAssessmentSnapshot)
        .filter(
            SelfAssessmentSnapshot.person_id == str(person_id),
            SelfAssessmentSnapshot.caregiver_id == str(caregiver_id),
            SelfAssessmentSnapshot.fingerprint == fingerprint,
        )
        .one_or_none()
    )
    if existing is not None:
        return existing

    evidence_manifest = {
        key: {
            "source_revision": value.get("source_revision"),
            "evidence": value.get("evidence", []),
            "status": value.get("status"),
        }
        for key, value in assessment.get("capabilities", {}).items()
        if isinstance(value, dict)
    }
    snapshot = SelfAssessmentSnapshot(
        person_id=str(person_id),
        caregiver_id=str(caregiver_id),
        engine_version=ENGINE_VERSION,
        registry_version=REGISTRY_VERSION,
        fingerprint=fingerprint,
        status=status,
        source_revision=assessment.get("source_revision"),
        evidence_manifest=evidence_manifest,
        assessment=assessment,
        assessed_at=datetime.fromisoformat(assessment["assessed_at"]),
    )
    db.add(snapshot)
    db.flush()
    return snapshot



# The LCR retrieval service is the evidence boundary. This adapter deliberately
# consumes its canonical source envelope and Person Understanding projection;
# it does not issue speculative SQL against guessed table/column names.
LCR_CAPABILITY_SOURCES = {
    "continuous_care_understanding": ("assertions", "evidence_observations", "claim_assessments", "facts"),
    "personal_baseline_refinement": ("baselines",),
    "information_quality": ("assertions", "evidence_reviews", "claim_assessments", "contradictions", "information_gaps", "missing_information"),
    "care_coordination": ("open_loop_records", "open_loop_intelligence", "open_questions", "appointments", "appointment_workspaces", "action_outcomes"),
    "intelligence_quality": ("claim_assessments", "evidence_reviews", "change_analyses"),
    "caregiver_adaptation": (),
    "early_identification": ("evidence_observations", "change_analyses", "events"),
    "caregiver_burden_reduction": (),
    "information_integration": ("evidence", "evidence_reviews", "provenance", "care_state_revisions"),
    "relationship_discovery": ("evidence_observations", "provenance"),
    "trust_and_reliability": ("care_state_revisions", "corrections", "evidence_reviews", "provenance"),
    "capability_gap_detection": (),
    "care_continuity": ("handoffs", "open_loop_records", "open_loop_intelligence", "action_outcomes"),
    "autonomous_quality_assurance": (),
    "strategic_capability_evolution": (),
}

QUALITY_METRIC_NAMES = (
    "information_completeness", "provenance_coverage",
    "contradiction_resolution", "baseline_stability",
    "change_detection_precision", "missed_change_rate",
    "retrieval_accuracy", "handoff_completeness",
    "correction_propagation", "caregiver_effort",
    "persistence_reliability", "unsupported_inference_rate",
)
SOURCE_CAPABILITY_DEPENDENCIES = {
    "evidence_freshness_policies": ("continuous_care_understanding", "information_quality", "capability_gap_detection"),
    "evidence_completeness_policies": ("information_quality", "capability_gap_detection"),
    "baselines": ("personal_baseline_refinement", "continuous_care_understanding", "early_identification", "capability_gap_detection"),
    "living_care_records": ("continuous_care_understanding", "personal_baseline_refinement", "information_quality", "information_integration", "trust_and_reliability", "care_continuity", "capability_gap_detection"),
    "evidence_freshness_assessments": ("continuous_care_understanding", "information_quality", "capability_gap_detection"),
    "evidence_completeness_assessments": ("information_quality", "capability_gap_detection"),
    "care_decisions": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "decision_outcomes": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "open_loop_events": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "open_loop_occurrences": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "open_loop_dependencies": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "contradiction_resolution_events": ("information_quality", "intelligence_quality", "information_integration", "trust_and_reliability", "capability_gap_detection"),
    "care_uncertainties": ("personal_baseline_refinement", "information_quality", "relationship_discovery", "capability_gap_detection"),
    "uncertainty_assessments": ("personal_baseline_refinement", "information_quality", "intelligence_quality", "relationship_discovery", "capability_gap_detection"),
    "care_missing_information": ("information_quality", "capability_gap_detection"),
    "open_question_answer_events": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "open_question_review_events": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "open_loop_intelligence": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "care_follow_up_links": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "caregiver_observations": ("continuous_care_understanding", "personal_baseline_refinement", "early_identification", "relationship_discovery", "capability_gap_detection"),
    "appointment_workspace_revisions": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "care_events": ("continuous_care_understanding", "information_quality", "early_identification", "information_integration", "relationship_discovery", "care_continuity", "capability_gap_detection"),
    "evidence": ("continuous_care_understanding", "information_quality", "intelligence_quality", "information_integration", "relationship_discovery", "trust_and_reliability", "capability_gap_detection"),
    "evidence_observations": ("continuous_care_understanding", "personal_baseline_refinement", "early_identification", "relationship_discovery", "capability_gap_detection"),
    "care_assertions": ("continuous_care_understanding", "personal_baseline_refinement", "information_quality", "information_integration", "trust_and_reliability", "capability_gap_detection"),
    "care_facts": ("continuous_care_understanding", "personal_baseline_refinement", "information_quality", "information_integration", "capability_gap_detection"),
    "baselines": ("personal_baseline_refinement", "continuous_care_understanding", "early_identification", "capability_gap_detection"),
    "contradictions": ("information_quality", "intelligence_quality", "information_integration", "trust_and_reliability", "capability_gap_detection"),
    "corrections": ("information_quality", "intelligence_quality", "information_integration", "trust_and_reliability", "care_continuity", "capability_gap_detection"),
    "care_continuity_execution_receipts": ("care_coordination", "trust_and_reliability", "care_continuity", "capability_gap_detection"),
    "care_state_revisions": ("continuous_care_understanding", "information_quality", "care_coordination", "intelligence_quality", "early_identification", "information_integration", "relationship_discovery", "trust_and_reliability", "care_continuity", "capability_gap_detection"),
    "open_loop_records": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "open_questions": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "care_action_outcomes": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "appointments": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "appointment_workspace_records": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "caregiver_handoffs": ("care_coordination", "care_continuity", "capability_gap_detection"),
    "evidence_claim_assessments": ("continuous_care_understanding", "information_quality", "intelligence_quality", "capability_gap_detection"),
    "evidence_review_records": ("information_quality", "intelligence_quality", "information_integration", "relationship_discovery", "trust_and_reliability", "capability_gap_detection"),
    "caregiver_adaptation_profiles": ("caregiver_adaptation", "capability_gap_detection"),
    "caregiver_adaptation_events": ("caregiver_adaptation", "caregiver_burden_reduction", "capability_gap_detection"),
    "caregiver_workflow_baselines": ("caregiver_burden_reduction", "capability_gap_detection"),
    "product_usage_events": ("caregiver_burden_reduction", "capability_gap_detection"),
    "caregiver_consents": ("caregiver_adaptation", "caregiver_burden_reduction", "capability_gap_detection"),
    "caregiver_access_grants": ("caregiver_adaptation", "trust_and_reliability", "capability_gap_detection"),
    "caregiver_perspectives": ("caregiver_adaptation", "caregiver_burden_reduction", "capability_gap_detection"),
    "caregiver_contexts": ("caregiver_adaptation", "capability_gap_detection"),
    "capture_analyses": ("information_quality", "information_integration", "trust_and_reliability", "capability_gap_detection"),
    "care_delta_runs": ("early_identification", "intelligence_quality", "relationship_discovery", "capability_gap_detection"),
    "record_provenance": ("information_quality", "information_integration", "relationship_discovery", "trust_and_reliability", "capability_gap_detection"),
    "care_reconciliation_records": ("information_quality", "information_integration", "trust_and_reliability", "capability_gap_detection"),
    "care_conflicts": ("information_quality", "intelligence_quality", "trust_and_reliability", "capability_gap_detection"),
    "information_gaps": ("information_quality", "capability_gap_detection"),
    "care_timeline_entries": ("continuous_care_understanding", "early_identification", "care_continuity", "capability_gap_detection"),
}
QUALITY_METRIC_SOURCES = {
    "information_completeness": "lcr.evidence_completeness_assessments",
    "provenance_coverage": "lcr.evidence",
    "contradiction_resolution": "lcr.contradictions",
    "baseline_stability": "lcr.baselines_and_observation_coverage",
    "change_detection_precision": "independently_labelled_change_evaluation_cases",
    "missed_change_rate": "independently_labelled_change_evaluation_cases",
    "retrieval_accuracy": "versioned_retrieval_evaluation_cases",
    "handoff_completeness": "lcr.caregiver_handoffs",
    "correction_propagation": "care_continuity_execution_receipts",
    "caregiver_effort": "consented_caregiver_reported_effort_feedback",
    "persistence_reliability": "postgresql_persistence_and_restore_verification_runs",
    "unsupported_inference_rate": "independently_reviewed_ai_output_evaluations",
}


def _source_rows(context: dict[str, Any], source_name: str) -> list[dict[str, Any]]:
    source = (context.get("sources") or {}).get(source_name)
    if not isinstance(source, dict):
        return []
    rows = source.get("items")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _source_state(context: dict[str, Any], source_name: str) -> str:
    source = (context.get("sources") or {}).get(source_name)
    if not isinstance(source, dict):
        return "unknown"
    status = str(source.get("status") or "").casefold()
    if status in {"unavailable", "error", "blocked", "missing", "unknown"}:
        return "unknown"
    if status in {"partial", "degraded", "incomplete"}:
        return "partial"
    if source.get("has_more") is True or source.get("candidate_scan_complete") is False:
        return "partial"
    if status in {"available", "empty", "ready"}:
        return "available"
    return "unknown"


def _row_timestamp(row: dict[str, Any]) -> str | None:
    for field in ("recorded_at", "observed_at", "assessed_at", "processed_at", "created_at", "updated_at", "occurred_at", "event_time", "first_observed_at", "uploaded_at", "changed_at", "window_end"):
        value = row.get(field)
        if value is not None:
            return value.isoformat() if hasattr(value, "isoformat") else str(value)
    return None


def _evidence_refs(
    rows: list[dict[str, Any]], source_name: str, as_of: datetime | None = None,
) -> list[dict[str, Any]]:
    refs = []
    for row in rows:
        record_id = row.get("id") or row.get("record_id") or row.get("record_ref")
        observed_at = _row_timestamp(row)
        # No timestamp or evidence recorded after the requested snapshot time
        # can support this time-bounded assessment.
        if record_id is None or observed_at is None:
            continue
        try:
            parsed_time = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
            if parsed_time.tzinfo is None:
                parsed_time = parsed_time.replace(tzinfo=timezone.utc)
            if as_of is not None and parsed_time.astimezone(timezone.utc) > as_of.astimezone(timezone.utc):
                continue
        except (TypeError, ValueError):
            continue
        refs.append({
            "source": source_name,
            "ref": str(record_id),
            "observed_at": observed_at,
            "revision": str(row.get("revision_number") or row.get("version") or observed_at),
        })
    return refs


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _within_observation_window(row: dict[str, Any], as_of: datetime, days: int = 30) -> bool:
    value = _parse_timestamp(_row_timestamp(row))
    if value is None:
        return False
    return as_of - timedelta(days=days) <= value <= as_of


def _measurement(
    metric: str, numerator: int | None, denominator: int | None, *,
    source: str | None, window_days: int = 30, minimum: int = 5,
    evaluation_version: str = "solenos-self-assessment-metrics.v1",
    limitations: list[str] | None = None,
    measured_at: datetime | None = None,
) -> dict[str, Any]:
    result = {
        "metric": metric,
        "status": "insufficient_evidence",
        "numerator": None,
        "denominator": None,
        "rate": None,
        "observation_window_days": window_days,
        "minimum_evidence_threshold": minimum,
        "measurement_source": source,
        "evaluation_version": evaluation_version,
        "measured_at": (measured_at or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(),
        "observation_window": {
            "start": ((measured_at or datetime.now(timezone.utc)).astimezone(timezone.utc) - timedelta(days=window_days)).isoformat(),
            "end": (measured_at or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(),
        },
        "confidence": "not_established",
        "limitations": limitations or [],
    }
    valid_counts = (
        isinstance(numerator, int) and not isinstance(numerator, bool)
        and isinstance(denominator, int) and not isinstance(denominator, bool)
        and numerator >= 0 and denominator >= 0 and numerator <= denominator
    )
    if valid_counts:
        result["numerator"] = numerator
        result["denominator"] = denominator
    if not valid_counts or denominator < minimum or denominator <= 0:
        result["limitations"].append("valid_independent_numerator_denominator_and_minimum_sample_not_available")
        return result
    result.update({
        "status": "measurable",
        "rate": numerator / denominator,
        "confidence": "descriptive_only",
    })
    return result


def _correction_downstream_converged(receipt: Any, reassessments: list[Any]) -> bool:
    """Require complete dependency enumeration and review of every downstream consumer.

    The execution receipt proves that source reconciliation committed in the
    caller-owned transaction. It does not prove that dependent outputs were
    re-reviewed. This predicate requires both proofs and fails closed whenever
    the dependency graph or its endpoint validation is incomplete.
    """
    if receipt is None:
        return False
    if getattr(receipt, "transaction_owner", None) != "caller":
        return False
    if getattr(receipt, "reconciliation_requested", None) is not True:
        return False
    if getattr(receipt, "completed_in_caller_transaction_at", None) is None:
        return False
    if getattr(receipt, "status", None) not in {
        "completed_in_caller_transaction",
        "completed_with_dependent_review_required",
    }:
        return False

    stages = getattr(receipt, "stage_statuses", None)
    refs = getattr(receipt, "source_refs", None)
    if not isinstance(stages, dict) or not isinstance(refs, dict):
        return False
    if stages.get("reconciliation") != "completed_in_caller_transaction":
        return False
    if stages.get("typed_dependency_impact") != "complete":
        return False

    impact = refs.get("correction_dependency_impact")
    if not isinstance(impact, dict):
        return False
    if impact.get("impact_complete") is not True:
        return False
    if impact.get("endpoint_integrity_complete") is not True:
        return False
    if impact.get("invalid_endpoint_count", 0) != 0:
        return False
    if impact.get("invalid_impacted_records") not in (None, []):
        return False
    impacted_records = impact.get("impacted_records")
    if not isinstance(impacted_records, list):
        return False
    if impact.get("discovered_impacted_record_count") != len(impacted_records):
        return False
    if impact.get("impacted_record_count") != len(impacted_records):
        return False

    correction_id = str((refs.get("correction_id") or "")).strip()
    if not correction_id:
        return False
    expected_dependents = {
        (str(item.get("record_type") or ""), str(item.get("record_id") or ""))
        for item in impacted_records
        if isinstance(item, dict) and item.get("record_type") and item.get("record_id")
    }
    if len(expected_dependents) != len(impacted_records):
        return False

    correction_rows = [
        row for row in reassessments
        if str(getattr(row, "correction_id", "")) == correction_id
    ]
    review_required = [
        row for row in correction_rows
        if getattr(row, "outcome_status", None) == "review_required"
    ]
    recorded_dependents = {
        (
            str(getattr(row, "dependent_type", "") or ""),
            str(getattr(row, "dependent_id", "") or ""),
        )
        for row in review_required
    }
    if recorded_dependents != expected_dependents:
        return False

    if not expected_dependents:
        return stages.get("dependent_reassessment") == "no_declared_dependents"
    if stages.get("dependent_reassessment") != "review_required":
        return False

    reviewed_ids = {
        str(getattr(row, "supersedes_id", ""))
        for row in correction_rows
        if getattr(row, "outcome_status", None) in {
            "reviewed_current", "reviewed_rejected", "reviewed_corrected",
        }
        and getattr(row, "supersedes_id", None)
    }
    return all(str(row.id) in reviewed_ids for row in review_required)


def collect_lcr_capability_evidence(
    db: Any, *, person_id: str, caregiver_id: str,
    as_of: datetime | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any]]:
    """Build capability evidence from the canonical, authorized LCR retrieval.

    The caller's SCAL-bound session is revalidated by build_lcr_context. Only
    source references, timestamps, coverage metadata and derived counts leave
    this function; care text and private caregiver perspectives are not copied.
    """
    from app.services.lcr_context import build_lcr_context
    from app.models.caregiver_adaptation import CaregiverAdaptationProfile, CaregiverAdaptationEvent, CaregiverAdaptationRevision
    from app.models.caregiver_access import CaregiverAccessGrant
    from app.models.caregiver_workflow_baseline import CaregiverWorkflowBaseline
    from app.models.collaboration import ConsentRecord
    from app.models.learning_system import ProductUsageEvent
    from app.models.care import Correction
    from app.models.care_continuity import CareContinuityExecutionReceipt
    from app.models.care_continuity import CareDependencyReassessment
    from app.services.caregiver_capacity_intelligence import build_caregiver_capacity_assessment

    if db.get_bind().dialect.name != "postgresql":
        raise RuntimeError("self_assessment_requires_postgresql")
    assessment_time = (as_of or datetime.now(timezone.utc)).astimezone(timezone.utc)
    context = build_lcr_context(
        db, str(person_id), caregiver_id=str(caregiver_id),
        limit_per_source=200, include_all_history=True,
    )
    if str(context.get("person_id")) != str(person_id):
        raise PermissionError("self_assessment_lcr_person_scope_mismatch")
    if context.get("caregiver_id") is not None and str(context.get("caregiver_id")) != str(caregiver_id):
        raise PermissionError("self_assessment_lcr_caregiver_scope_mismatch")

    person_understanding = context.get("person_understanding")
    person_understanding = person_understanding if isinstance(person_understanding, dict) else {}
    improvement = person_understanding.get("improvement_intelligence")
    improvement = improvement if isinstance(improvement, dict) else {}
    dimensions = person_understanding.get("dimensions") if isinstance(person_understanding.get("dimensions"), dict) else {}
    sources = context.get("sources") if isinstance(context.get("sources"), dict) else {}
    manifest = person_understanding.get("dependency_manifest") if isinstance(person_understanding.get("dependency_manifest"), dict) else {}
    source_revision = manifest.get("dependency_snapshot_sha256") or person_understanding.get("source_snapshot_sha256")

    evidence_by_capability: dict[str, dict[str, Any]] = {}
    for capability, source_names in LCR_CAPABILITY_SOURCES.items():
        refs: list[dict[str, Any]] = []
        connected = []
        unavailable = []
        for source_name in source_names:
            state = _source_state(context, source_name)
            if state == "unknown":
                unavailable.append(source_name)
                continue
            connected.append(source_name)
            refs.extend(_evidence_refs(_source_rows(context, source_name), source_name, assessment_time))

        # PUE supplies subject-specific baseline/change/relationship evidence
        # that is already derived from the same authorized LCR source snapshot.
        if capability in {"continuous_care_understanding", "personal_baseline_refinement", "early_identification", "relationship_discovery"}:
            for dimension_name, dimension in dimensions.items():
                if not isinstance(dimension, dict):
                    continue
                if capability == "personal_baseline_refinement":
                    rows = (dimension.get("personal_baselines") or []) + (dimension.get("caregiver_designated_baselines") or []) + (dimension.get("baseline_candidates_pending_review") or [])
                elif capability == "early_identification":
                    rows = (dimension.get("changes") or []) + (dimension.get("patterns") or []) + (dimension.get("behavioural_findings") or [])
                elif capability == "relationship_discovery":
                    rows = (dimension.get("relationships") or [])
                else:
                    rows = dimension.get("evidence") or []
                if isinstance(rows, list):
                    refs.extend(_evidence_refs([row for row in rows if isinstance(row, dict)], f"person_understanding:{dimension_name}", assessment_time))

        refs = sorted(
            { (item["source"], item["ref"]): item for item in refs }.values(),
            key=lambda item: (item["source"], item["ref"]),
        )
        integrated = False
        reasons = []
        if capability == "continuous_care_understanding":
            integrated = bool(person_understanding.get("engine_version"))
            if not integrated: reasons.append("person_understanding_projection_not_returned_by_lcr")
        elif capability == "personal_baseline_refinement":
            integrated = "baselines" in sources and bool(person_understanding.get("engine_version"))
        elif capability in {"information_quality", "information_integration", "trust_and_reliability", "care_coordination", "early_identification", "care_continuity", "intelligence_quality"}:
            integrated = bool(source_names) and bool(connected)
        elif capability == "relationship_discovery":
            integrated = isinstance(person_understanding.get("relationships"), dict)
        elif capability == "capability_gap_detection":
            integrated = isinstance(improvement.get("capability_gaps"), list)
        if refs:
            status = "partial"
            reasons.append("real_person_scoped_lcr_evidence_found_reliability_not_proven")
        elif connected:
            status = "insufficient_evidence"
            reasons.append("connected_sources_have_no_timestamped_evidence_rows")
        else:
            status = "unknown"
            reasons.append("required_evidence_sources_unavailable_or_not_connected")
        if unavailable:
            reasons.append("unavailable_sources:" + ",".join(sorted(unavailable)))
        if not integrated:
            reasons.append("owning_service_integration_not_demonstrated")
        dimension_sources = {
            "continuous_care_understanding": {
                "dimensions": ("assertions", "evidence_observations"),
                "freshness": ("evidence_freshness_assessments",),
                "retrieval": ("assertions", "evidence_observations", "claim_assessments"),
            },
            "personal_baseline_refinement": {
                "coverage": ("baselines",),
                "stability": ("baselines",),
                "uncertainty": ("baselines", "uncertainty_assessments"),
            },
            "information_quality": {
                "provenance": ("evidence", "provenance"),
                "conflicts": ("contradictions", "conflicts"),
                "missing_information": ("missing_information", "information_gaps"),
            },
            "care_coordination": {
                "responsibilities": ("open_loop_records", "open_loop_intelligence"),
                "questions": ("open_questions",),
                "outcomes": ("action_outcomes", "decision_outcomes"),
            },
            "intelligence_quality": {
                "grounding": ("claim_assessments", "evidence_reviews"),
                "detection": ("change_analyses", "evidence_observations"),
                "unsupported_conclusions": (),
            },
            "caregiver_adaptation": {
                "authorization": (),
                "integration": ("caregiver_adaptation_profiles", "caregiver_adaptation_events"),
                "usefulness": (),
            },
            "early_identification": {
                "longitudinal_evidence": ("evidence_observations", "events"),
                "reviewed_changes": ("change_analyses", "evidence_reviews"),
            },
            "caregiver_burden_reduction": {
                "effort": (),
                "duplication": (),
                "repeated_entry": (),
                "clarification_burden": (),
                "context_reuse": (),
                "workflow_friction": (),
            },
            "information_integration": {
                "source_coverage": ("evidence", "assertions", "evidence_observations"),
                "reconciliation": ("reconciliations", "care_state_revisions"),
                "lineage": ("provenance", "evidence_reviews"),
            },
            "relationship_discovery": {
                "evidence_links": ("provenance", "evidence_observations"),
                "uncertainty": ("uncertainty_assessments",),
                "review": ("evidence_reviews",),
            },
            "trust_and_reliability": {
                "integrity": ("care_state_revisions",),
                "isolation": (),
                "correction_propagation": ("corrections", "care_state_revisions"),
            },
            "capability_gap_detection": {
                "registry_coverage": (),
                "unsupported_capabilities": (),
            },
            "care_continuity": {
                "transfer_completeness": ("handoffs",),
                "unresolved_matters": ("open_loop_records", "open_questions"),
            },
            "autonomous_quality_assurance": {
                "contract_coverage": (),
                "latest_test_run": (),
            },
            "strategic_capability_evolution": {
                "recurring_weaknesses": (),
                "verified_experiments": (),
            },
        }
        dimension_assessments = {}
        required = next(item[2] for item in CAPABILITY_REGISTRY if item[0] == capability)
        for dimension_name in required:
            names = dimension_sources.get(capability, {}).get(dimension_name, ())
            dimension_refs = []
            available_names = []
            missing_names = []
            for name in names:
                if name in {"caregiver_adaptation_profiles", "caregiver_adaptation_events"}:
                    available_names.append(name)
                    continue
                state = _source_state(context, name)
                if state == "unknown":
                    missing_names.append(name)
                else:
                    available_names.append(name)
                    dimension_refs.extend(_evidence_refs(_source_rows(context, name), name, assessment_time))
            if not names:
                dimension_status = "insufficient_evidence"
            elif dimension_refs:
                dimension_status = "partial"
            elif available_names:
                dimension_status = "insufficient_evidence"
            else:
                dimension_status = "unknown"
            dimension_assessments[dimension_name] = {
                "status": dimension_status,
                "evidence_count": len({(item["source"], item["ref"]) for item in dimension_refs}),
                "sources": list(names),
                "reasons": (
                    ["independent_evaluation_contract_not_connected"] if not names else
                    ["source_rows_found_reliability_not_proven"] if dimension_refs else
                    ["connected_source_has_no_eligible_rows"] if available_names else
                    ["required_source_unavailable"]
                ) + (["unavailable_sources:" + ",".join(sorted(missing_names))] if missing_names else []),
            }
        evidence_by_capability[capability] = {
            "status": status,
            "exists": bool(connected),
            "integrated": integrated,
            "evidence": refs,
            "source_revision": source_revision,
            "reasons": reasons,
            "dimensions": dimension_assessments,
        }

    # Caregiver adaptation is deliberately caregiver-private and is queried
    # through its canonical ORM models, not exposed through another caregiver's
    # projection or a shared person-level baseline.
    profile = db.query(CaregiverAdaptationProfile).filter(
        CaregiverAdaptationProfile.person_id == str(person_id),
        CaregiverAdaptationProfile.caregiver_id == str(caregiver_id),
        CaregiverAdaptationProfile.updated_at <= assessment_time,
    ).one_or_none()
    access_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == str(person_id),
        CaregiverAccessGrant.caregiver_id == str(caregiver_id),
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).one_or_none()
    adaptation_event_rows = db.query(CaregiverAdaptationEvent).filter(
        CaregiverAdaptationEvent.person_id == str(person_id),
        CaregiverAdaptationEvent.caregiver_id == str(caregiver_id),
        CaregiverAdaptationEvent.recorded_at <= assessment_time,
    ).order_by(CaregiverAdaptationEvent.recorded_at.desc(), CaregiverAdaptationEvent.id.desc()).limit(201).all()
    adaptation_events_truncated = len(adaptation_event_rows) > 200
    adaptation_events = adaptation_event_rows[:200]
    adaptation_refs = []
    if access_grant is not None:
        adaptation_refs.append({
            "source": "caregiver_access_grants",
            "ref": str(access_grant.id),
            "observed_at": (access_grant.updated_at or access_grant.granted_at).isoformat(),
            "revision": str(access_grant.status),
        })
    if profile is not None and profile.updated_at is not None:
        adaptation_refs.append({"source": "caregiver_adaptation_profiles", "ref": str(profile.id), "observed_at": profile.updated_at.isoformat(), "revision": str(profile.revision_version)})
    adaptation_refs.extend({
        "source": "caregiver_adaptation_events", "ref": str(row.id),
        "observed_at": row.recorded_at.isoformat(), "revision": row.occurred_at.isoformat(),
    } for row in adaptation_events if row.recorded_at is not None)

    consent = db.query(ConsentRecord).filter(
        ConsentRecord.person_id == str(person_id),
        ConsentRecord.caregiver_id == str(caregiver_id),
        func.coalesce(ConsentRecord.updated_at, ConsentRecord.accepted_at) <= assessment_time,
    ).order_by(ConsentRecord.updated_at.desc()).first()
    learning_consent_active = bool(
        consent is not None and consent.revoked_at is None
        and consent.data_improvement_consent is True
        and consent.medical_disclaimer_acknowledged is True
        and consent.privacy_model_acknowledged is True
        and consent.multi_caregiver_acknowledged is True
        and consent.no_advertising_acknowledged is True
    )
    workflow_baseline_rows = db.query(CaregiverWorkflowBaseline).filter(
        CaregiverWorkflowBaseline.person_id == str(person_id),
        CaregiverWorkflowBaseline.caregiver_id == str(caregiver_id),
        CaregiverWorkflowBaseline.recorded_at <= assessment_time,
    ).order_by(
        CaregiverWorkflowBaseline.recorded_at.desc(),
        CaregiverWorkflowBaseline.id.desc(),
    ).limit(101).all()
    workflow_baselines_truncated = len(workflow_baseline_rows) > 100
    workflow_baselines = workflow_baseline_rows[:100]
    duration_comparisons = []
    duration_evidence_refs = []
    usage_event_count = 0
    usage_events_truncated = False
    if learning_consent_active:
        usage_events = db.query(ProductUsageEvent).filter(
            ProductUsageEvent.person_id == str(person_id),
            ProductUsageEvent.caregiver_id == str(caregiver_id),
            ProductUsageEvent.occurred_at >= assessment_time - timedelta(days=30),
            ProductUsageEvent.occurred_at <= assessment_time,
            ProductUsageEvent.event_name.in_([
                "workflow_started", "workflow_completed", "workflow_abandoned",
                "validation_failed", "save_failed", "retrieval_empty",
                "document_extraction_failed", "document_review_corrected",
                "ai_suggestion_corrected", "ai_suggestion_rejected",
                "navigation_repeated", "duplicate_entry_detected", "duplicate_entry_candidate",
                "repeated_information_requested", "history_reexplained",
                "unnecessary_clarification", "manual_reconciliation_required",
                "context_reuse_succeeded", "context_reuse_failed",
                "api_write_failed",
            ]),
        ).order_by(ProductUsageEvent.occurred_at.asc(), ProductUsageEvent.id.asc()).limit(2001).all()
        usage_events_truncated = len(usage_events) > 2000
        usage_event_count = min(len(usage_events), 2000)
        from app.services.workflow_duration_measurement import pair_workflow_duration_events
        durations, pairing_truncated = pair_workflow_duration_events(
            usage_events, max_events=2000,
        )
        usage_events_truncated = usage_events_truncated or pairing_truncated
        latest_baselines = {}
        for baseline in workflow_baselines:
            latest_baselines.setdefault((baseline.workflow, baseline.task_key), baseline)
        for (workflow, task_key, version), samples in durations.items():
            baseline = latest_baselines.get((workflow, task_key))
            # Version zero is the valid initial preference cohort. A
            # baseline captured before the caregiver changes preferences must
            # be eligible for comparison against later versioned task samples.
            if baseline is None:
                continue
            baseline_version = _baseline_preference_version(
                db, str(person_id), str(caregiver_id), baseline.recorded_at,
            )
            post_baseline_samples = [
                sample for sample in samples if sample[1] >= baseline.recorded_at
            ]
            if (
                usage_events_truncated
                or baseline_version is None
                or version <= baseline_version
                or len(post_baseline_samples) < 3
            ):
                continue
            if baseline.baseline_method == "timed_observation" and baseline.sample_count < 3:
                continue
            sample_seconds = sorted(item[0] for item in post_baseline_samples)
            midpoint = len(sample_seconds) // 2
            median_seconds = (
                sample_seconds[midpoint] if len(sample_seconds) % 2
                else int((sample_seconds[midpoint - 1] + sample_seconds[midpoint]) / 2)
            )
            comparison = {
                "workflow": workflow,
                "task_key": task_key,
                "baseline_seconds": int(baseline.baseline_seconds),
                "baseline_method": baseline.baseline_method,
                "baseline_sample_count": int(baseline.sample_count),
                "baseline_adaptation_version": int(baseline_version),
                "observed_median_seconds": median_seconds,
                "observed_sample_count": len(post_baseline_samples),
                "adaptation_version": version,
                "lower_than_baseline": median_seconds < int(baseline.baseline_seconds),
                "interpretation": "descriptive_comparison_not_causal_time_saved",
            }
            duration_comparisons.append(comparison)
            duration_evidence_refs.append({
                "source": "caregiver_workflow_baselines",
                "ref": str(baseline.id),
                "observed_at": baseline.recorded_at.isoformat(),
                "revision": str(baseline_version),
            })
            for _, started_at, completed_at, start_id, complete_id in post_baseline_samples:
                for event_id, occurred_at in ((start_id, started_at), (complete_id, completed_at)):
                    duration_evidence_refs.append({
                        "source": "product_usage_events",
                        "ref": str(event_id),
                        "observed_at": occurred_at.isoformat(),
                        "revision": str(version),
                    })
    effort_feedback_window_start = assessment_time - timedelta(days=30)
    effort_feedback = [
        row for row in adaptation_events
        if row.recorded_at is not None
        and effort_feedback_window_start <= row.recorded_at <= assessment_time
        and row.event_type == "adaptation_feedback"
        and isinstance(row.event_data, dict)
        and row.event_data.get("effort_change") in {
            "much_less", "a_little_less", "about_the_same",
            "a_little_more", "much_more", "not_sure",
        }
    ]
    effort_feedback_refs = [{
        "source": "caregiver_adaptation_events",
        "ref": str(row.id),
        "observed_at": row.recorded_at.isoformat(),
        "revision": row.occurred_at.isoformat(),
    } for row in effort_feedback if row.recorded_at is not None]

    # These are direct interaction-friction observations, not inferred burden
    # scores. They are collected only under the explicit improvement consent
    # gate above and remain caregiver/person scoped.
    burden_event_names = {
        "workflow_abandoned", "validation_failed", "save_failed",
        "retrieval_empty", "document_extraction_failed",
        "document_review_corrected", "ai_suggestion_corrected",
        "ai_suggestion_rejected", "navigation_repeated",
        "duplicate_entry_detected", "duplicate_entry_candidate", "repeated_information_requested",
        "history_reexplained", "unnecessary_clarification",
        "manual_reconciliation_required", "context_reuse_succeeded",
        "context_reuse_failed", "api_write_failed",
    }
    burden_usage_events = [
        row for row in usage_events
        if row.event_name in burden_event_names
    ] if learning_consent_active and not usage_events_truncated else []
    burden_usage_counts = {
        name: sum(1 for row in burden_usage_events if row.event_name == name)
        for name in sorted(burden_event_names)
    }
    def _burden_refs_for(event_names: set[str]) -> list[dict[str, Any]]:
        return [{
            "source": "product_usage_events",
            "ref": str(row.id),
            "observed_at": row.occurred_at.isoformat(),
            "revision": row.event_name,
        } for row in burden_usage_events
          if row.event_name in event_names and row.occurred_at is not None]
    duplication_refs = _burden_refs_for({"duplicate_entry_detected", "duplicate_entry_candidate"})
    repeated_entry_refs = _burden_refs_for({"repeated_information_requested", "history_reexplained"})
    clarification_refs = _burden_refs_for({"unnecessary_clarification", "manual_reconciliation_required"})
    context_reuse_refs = _burden_refs_for({"context_reuse_succeeded", "context_reuse_failed"})
    context_reuse_success_count = burden_usage_counts.get("context_reuse_succeeded", 0)
    context_reuse_failure_count = burden_usage_counts.get("context_reuse_failed", 0)
    context_reuse_latency_samples = sorted(
        int(row.properties["response_latency_ms"])
        for row in burden_usage_events
        if row.event_name in {"context_reuse_succeeded", "context_reuse_failed"}
        and isinstance(row.properties, dict)
        and isinstance(row.properties.get("response_latency_ms"), int)
        and not isinstance(row.properties.get("response_latency_ms"), bool)
        and 0 <= row.properties["response_latency_ms"] <= 1_800_000
    )
    context_reuse_latency_median_ms = (
        context_reuse_latency_samples[len(context_reuse_latency_samples) // 2]
        if len(context_reuse_latency_samples) % 2
        else int((
            context_reuse_latency_samples[len(context_reuse_latency_samples) // 2 - 1]
            + context_reuse_latency_samples[len(context_reuse_latency_samples) // 2]
        ) / 2)
        if context_reuse_latency_samples else None
    )
    workflow_friction_event_names = burden_event_names - {"context_reuse_succeeded"}
    workflow_friction_refs = _burden_refs_for(workflow_friction_event_names)
    workflow_friction_counts = {
        name: burden_usage_counts.get(name, 0)
        for name in sorted(workflow_friction_event_names)
    }
    burden_usage_refs = [{
        "source": "product_usage_events",
        "ref": str(row.id),
        "observed_at": row.occurred_at.isoformat(),
        "revision": row.event_name,
    } for row in burden_usage_events if row.occurred_at is not None]
    capacity_assessment = build_caregiver_capacity_assessment(
        adaptation_events, now=assessment_time, sample_truncated=adaptation_events_truncated,
    )
    evidence_by_capability["caregiver_adaptation"] = {
        "status": "partial" if profile is not None or adaptation_events else "insufficient_evidence",
        "exists": profile is not None or bool(adaptation_events),
        "integrated": profile is not None and bool(adaptation_events) and access_grant is not None,
        "evidence": adaptation_refs,
        "source_revision": str(profile.revision_version) if profile is not None else None,
        "reasons": (
            ["caregiver_scoped_adaptation_records_and_active_access_grant_found_usefulness_not_independently_measured"]
            if profile is not None and adaptation_events and access_grant is not None
            else ["adaptation_profile_events_or_active_authorization_evidence_incomplete"]
        ),
    }
    evidence_by_capability["caregiver_adaptation"]["dimensions"] = {
        "authorization": {
            "status": "partial" if access_grant is not None and "view_lcr" in (access_grant.permissions or []) else "insufficient_evidence",
            "evidence_count": 1 if access_grant is not None and "view_lcr" in (access_grant.permissions or []) else 0,
            "sources": ["caregiver_access_grants"],
            "reasons": ["active_person_scoped_caregiver_grant_verified"] if access_grant is not None and "view_lcr" in (access_grant.permissions or []) else ["active_view_lcr_grant_not_verified"],
        },
        "integration": {
            "status": "partial" if adaptation_refs else "insufficient_evidence",
            "evidence_count": len(adaptation_refs),
            "sources": ["caregiver_adaptation_profiles", "caregiver_adaptation_events"],
            "reasons": ["caregiver_scoped_adaptation_state_found"] if adaptation_refs else ["no_caregiver_scoped_adaptation_state"],
        },
        "usefulness": {
            "status": "partial" if effort_feedback_refs else "insufficient_evidence",
            "evidence_count": len(effort_feedback_refs),
            "sources": ["caregiver_adaptation_events"],
            "reasons": ["caregiver_self_reported_effort_feedback_is_not_causal_proof"] if effort_feedback_refs else ["caregiver_effort_feedback_not_recorded"],
        },
    }

    # Burden is never inferred from event volume or profile capacity. Only
    # caregiver-reported burden events count as a signal, not a measured effort
    # reduction outcome.
    burden_events = [row for row in adaptation_events if row.event_type == "burden_source_reported"]
    burden_evidence = effort_feedback_refs + duration_evidence_refs + burden_usage_refs + [{
        "source": "caregiver_adaptation_events", "ref": str(row.id),
        "observed_at": row.recorded_at.isoformat(), "revision": row.occurred_at.isoformat(),
    } for row in burden_events if row.recorded_at is not None]
    evidence_by_capability["caregiver_burden_reduction"] = {
        "status": "partial" if burden_evidence else "insufficient_evidence",
        "exists": bool(burden_evidence),
        "integrated": bool(learning_consent_active and ((workflow_baselines and duration_comparisons) or burden_usage_events)),
        "evidence": burden_evidence,
        "reasons": (
            ["consented_duration_feedback_or_interaction_friction_evidence_found_but_not_causal"]
            if burden_evidence else
            ["product_usage_measurement_requires_explicit_improvement_consent_and_matched_task_evidence"]
        ),
        "dimensions": {
            "effort": {
                "status": "partial" if duration_comparisons or effort_feedback_refs else "insufficient_evidence",
                "evidence_count": len(duration_evidence_refs) + len(effort_feedback_refs),
                "sources": ["caregiver_workflow_baselines", "product_usage_events", "caregiver_adaptation_events"],
                "reasons": ["matched_task_comparisons_are_descriptive_not_causal"] if duration_comparisons else ["no_valid_matched_task_comparison"],
            },
            "workflow_friction": {
                "status": (
                    "partial" if learning_consent_active and not usage_events_truncated and workflow_friction_refs
                    else "insufficient_evidence"
                ),
                "evidence_count": len(workflow_friction_refs),
                "sources": ["product_usage_events"],
                "counts": workflow_friction_counts if learning_consent_active and not usage_events_truncated else {},
                "window_days": 30,
                "reasons": (
                    ["observed_interaction_events_are_counts_not_proof_of_cognitive_or_emotional_burden"]
                    if workflow_friction_refs else
                    ["explicit_improvement_consent_inactive"] if not learning_consent_active else
                    ["product_usage_event_sample_truncated"] if usage_events_truncated else
                    ["no_eligible_interaction_friction_events_recorded"]
                ),
            },
            "duplication": {
                "status": "partial" if duplication_refs else "insufficient_evidence",
                "evidence_count": len(duplication_refs),
                "sources": ["product_usage_events"],
                "counts": {
                    "duplicate_entry_detected": burden_usage_counts.get("duplicate_entry_detected", 0),
                    "duplicate_entry_candidate": burden_usage_counts.get("duplicate_entry_candidate", 0),
                } if learning_consent_active and not usage_events_truncated else {},
                "evidence": duplication_refs,
                "reasons": ["counts distinguish confirmed duplicate events from same-session repeated-text candidates; candidates are not proof of duplicate saved records"] if duplication_refs else ["no_duplicate_entry_events_recorded_or_eligible"],
            },
            "repeated_entry": {
                "status": "partial" if repeated_entry_refs else "insufficient_evidence",
                "evidence_count": len(repeated_entry_refs),
                "sources": ["product_usage_events"],
                "counts": {
                    "repeated_information_requested": burden_usage_counts.get("repeated_information_requested", 0),
                    "history_reexplained": burden_usage_counts.get("history_reexplained", 0),
                } if learning_consent_active and not usage_events_truncated else {},
                "evidence": repeated_entry_refs,
                "reasons": ["repetition telemetry is observed interaction evidence, not proof of all repeated explanations"] if repeated_entry_refs else ["no_repeated_information_events_recorded_or_eligible"],
            },
            "clarification_burden": {
                "status": "partial" if clarification_refs else "insufficient_evidence",
                "evidence_count": len(clarification_refs),
                "sources": ["product_usage_events"],
                "evidence": clarification_refs,
                "reasons": ["recorded unnecessary clarification and manual reconciliation events"] if clarification_refs else ["no_clarification_burden_events_recorded_or_eligible"],
            },
            "context_reuse": {
                "status": "partial" if context_reuse_refs else "insufficient_evidence",
                "evidence_count": len(context_reuse_refs),
                "sources": ["product_usage_events"],
                "success_count": context_reuse_success_count if learning_consent_active and not usage_events_truncated else None,
                "failure_count": context_reuse_failure_count if learning_consent_active and not usage_events_truncated else None,
                "success_rate": (
                    round(context_reuse_success_count / (context_reuse_success_count + context_reuse_failure_count), 4)
                    if context_reuse_success_count + context_reuse_failure_count > 0
                    and learning_consent_active and not usage_events_truncated else None
                ),
                "response_latency_sample_count": (
                    len(context_reuse_latency_samples)
                    if learning_consent_active and not usage_events_truncated else None
                ),
                "response_latency_median_ms": (
                    context_reuse_latency_median_ms
                    if learning_consent_active and not usage_events_truncated else None
                ),
                "response_latency_interpretation": "browser_request_to_response_elapsed_time_not_total_caregiver_retrieval_effort",
                "evidence": context_reuse_refs,
                "reasons": ["reuse success rate is descriptive and depends on complete event instrumentation"] if context_reuse_refs else ["no_context_reuse_events_recorded_or_eligible"],
            },
        },
    }

    # Gap detection uses the already-computed improvement projection, not a
    # second agent or a fabricated assessment feed.
    gap_provider_connected = isinstance(improvement.get("capability_gaps"), list)
    gap_rows = improvement.get("capability_gaps") if gap_provider_connected else []
    gap_refs = []
    for index, gap in enumerate(gap_rows):
        if isinstance(gap, dict) and gap.get("gap_code"):
            # A deterministic projection reference, not a persisted care fact.
            gap_refs.append({
                "source": "person_understanding.improvement_intelligence",
                "ref": _digest({"index": index, "gap": gap}),
                "observed_at": assessment_time.isoformat(),
                "revision": str(improvement.get("engine_version") or "unknown"),
            })
    evidence_by_capability["capability_gap_detection"] = {
        "status": "partial" if gap_provider_connected else "unknown",
        "exists": True,
        "integrated": gap_provider_connected,
        "evidence": gap_refs,
        "source_revision": improvement.get("engine_version"),
        "reasons": ["existing_improvement_intelligence_gap_projection_connected"] if gap_provider_connected else ["improvement_intelligence_gap_projection_not_connected"],
    }
    registry_ref = {
        "source": "self_assessment.capability_registry",
        "ref": _digest({"registry_version": REGISTRY_VERSION, "capabilities": [item[0] for item in CAPABILITY_REGISTRY]}),
        "observed_at": assessment_time.isoformat(),
        "revision": REGISTRY_VERSION,
    }
    evidence_by_capability["capability_gap_detection"]["evidence"] = [registry_ref] + gap_refs
    evidence_by_capability["capability_gap_detection"]["dimensions"] = {
        "registry_coverage": {
            "status": "partial",
            "evidence_count": len(CAPABILITY_REGISTRY),
            "sources": ["self_assessment.capability_registry"],
            "reasons": ["all_registered_capabilities_are_enumerated_but_operational_coverage_is_assessed_separately"],
        },
        "unsupported_capabilities": {
            "status": "partial" if gap_rows else "insufficient_evidence",
            "evidence_count": len(gap_refs),
            "sources": ["person_understanding.improvement_intelligence"],
            "reasons": ["existing_gap_projection_returned_evidence"] if gap_rows else ["no_gap_projection_evidence_returned"],
        },
    }

    # Runtime caregiver scope cannot prove global CI or population-level
    # product evolution. Those are explicitly kept unavailable here.
    evidence_by_capability["autonomous_quality_assurance"] = {
        "status": "unknown", "exists": False, "integrated": False, "evidence": [],
        "reasons": ["ci_postgresql_test_artifacts_are_not_a_caregiver_scoped_lcr_source"],
    }
    evidence_by_capability["strategic_capability_evolution"] = {
        "status": "unknown", "exists": False, "integrated": False, "evidence": [],
        "reasons": ["population_level_learning_is_governed_separately_and_not_exposed_in_person_scope"],
    }

    # Metric denominators are derived from actual eligible records. Metrics
    # requiring independent labelled truth remain insufficient rather than
    # treating model output as its own ground truth.
    source_rows = {name: _source_rows(context, name) for name in sources}
    metrics: dict[str, dict[str, Any]] = {
        name: _measurement(name, None, None, source=QUALITY_METRIC_SOURCES[name], limitations=["independent_measurement_dataset_not_connected"], measured_at=assessment_time)
        for name in QUALITY_METRIC_NAMES
    }

    completeness = source_rows.get("evidence_completeness_assessments", [])
    if _source_state(context, "evidence_completeness_assessments") == "available":
        latest_by_requirement: dict[tuple[Any, ...], dict[str, Any]] = {}
        for row in completeness:
            requirement_key = (
                row.get("policy_id"), row.get("policy_version"),
                row.get("subject_type"), row.get("subject_id"),
            )
            prior = latest_by_requirement.get(requirement_key)
            row_time = _parse_timestamp(row.get("assessed_at"))
            prior_time = _parse_timestamp(prior.get("assessed_at")) if prior else None
            if prior is None or (row_time is not None and (prior_time is None or row_time > prior_time)):
                latest_by_requirement[requirement_key] = row
        eligible = [
            row for row in latest_by_requirement.values()
            if row.get("assessment_status") and _within_observation_window(row, assessment_time)
        ]
        metrics["information_completeness"] = _measurement(
            "information_completeness",
            sum(1 for row in eligible if str(row.get("assessment_status")).casefold() in {"complete", "sufficient", "satisfied"}),
            len(eligible), source="lcr.evidence_completeness_assessments",
            limitations=[
                "latest_assessment_per_policy_version_and_subject_only",
                "assessment_status_is_policy_scoped_not_a_universal_completeness_claim",
            ],
            measured_at=assessment_time,
        )
    else:
        metrics["information_completeness"] = _measurement(
            "information_completeness", None, None,
            source="lcr.evidence_completeness_assessments",
            limitations=["completeness_source_missing_or_partial"],
            measured_at=assessment_time,
        )

    evidence_rows = source_rows.get("evidence", [])
    if _source_state(context, "evidence") == "available":
        evidence_rows = [r for r in evidence_rows if _within_observation_window(r, assessment_time)]
        attributed = [r for r in evidence_rows if r.get("source_type") or r.get("original_source_reference") or r.get("reported_by_caregiver_id") or r.get("reported_by_label")]
        metrics["provenance_coverage"] = _measurement(
            "provenance_coverage", len(attributed), len(evidence_rows),
            source="lcr.evidence", limitations=["source_attribution_presence_is_not_independent_source_authenticity_verification"],
            measured_at=assessment_time,
        )
    else:
        metrics["provenance_coverage"] = _measurement(
            "provenance_coverage", None, None, source="lcr.evidence",
            limitations=["evidence_source_missing_or_partial"],
            measured_at=assessment_time,
        )

    contradictions = source_rows.get("contradictions", [])
    if _source_state(context, "contradictions") == "available":
        eligible = [r for r in contradictions if r.get("resolution_status") and _within_observation_window(r, assessment_time)]
        resolved = [r for r in eligible if str(r.get("resolution_status")).casefold() not in {"unresolved", "open", "pending"} and not r.get("unresolved_remainder")]
        metrics["contradiction_resolution"] = _measurement(
            "contradiction_resolution", len(resolved), len(eligible),
            source="lcr.contradictions", limitations=["explicitly_unresolved_remainders_remain_unresolved"],
            measured_at=assessment_time,
        )
    else:
        metrics["contradiction_resolution"] = _measurement(
            "contradiction_resolution", None, None, source="lcr.contradictions",
            limitations=["contradiction_source_missing_or_partial"],
            measured_at=assessment_time,
        )

    baselines = source_rows.get("baselines", [])
    if _source_state(context, "baselines") == "available":
        window_start = assessment_time - timedelta(days=30)
        eligible = []
        for baseline in baselines:
            baseline_start = _parse_timestamp(baseline.get("window_start"))
            baseline_end = _parse_timestamp(baseline.get("window_end"))
            if (
                baseline.get("is_active") is True
                and baseline.get("history_completeness") == "complete"
                and baseline.get("coverage_status") == "covered"
                and baseline_start is not None
                and baseline_end is not None
                and baseline_start <= assessment_time
                and baseline_end >= window_start
            ):
                eligible.append(baseline)
        stable = [r for r in eligible if r.get("is_stable") is True]
        metrics["baseline_stability"] = _measurement(
            "baseline_stability", len(stable), len(eligible), source="lcr.baselines",
            limitations=["stability_flag_is_source_assessment_not_external_validation"],
            measured_at=assessment_time,
        )
    else:
        metrics["baseline_stability"] = _measurement(
            "baseline_stability", None, None, source="lcr.baselines",
            limitations=["baseline_source_missing_or_partial"],
            measured_at=assessment_time,
        )

    handoffs = source_rows.get("handoffs", [])
    if _source_state(context, "handoffs") == "available":
        handoffs = [r for r in handoffs if _within_observation_window(r, assessment_time)]
        complete = [r for r in handoffs if r.get("is_completed") is True and r.get("completion_evidence")]
        metrics["handoff_completeness"] = _measurement(
            "handoff_completeness", len(complete), len(handoffs), source="lcr.caregiver_handoffs",
            limitations=["completion_evidence_presence_does_not_validate_transfer_quality"],
            measured_at=assessment_time,
        )
    else:
        metrics["handoff_completeness"] = _measurement(
            "handoff_completeness", None, None, source="lcr.caregiver_handoffs",
            limitations=["handoff_source_missing_or_partial"],
            measured_at=assessment_time,
        )

    correction_window_start = assessment_time - timedelta(days=30)
    correction_rows = db.query(Correction).filter(
        Correction.person_id == str(person_id),
        Correction.created_at >= correction_window_start,
        Correction.created_at <= assessment_time,
    ).order_by(Correction.created_at.desc(), Correction.id.desc()).limit(501).all()
    corrections_truncated = len(correction_rows) > 500
    correction_rows = correction_rows[:500]
    execution_receipt_rows = db.query(CareContinuityExecutionReceipt).filter(
        CareContinuityExecutionReceipt.person_id == str(person_id),
        CareContinuityExecutionReceipt.workflow == "caregiver_correction_applied",
        CareContinuityExecutionReceipt.created_at >= correction_window_start,
        CareContinuityExecutionReceipt.created_at <= assessment_time,
    ).order_by(
        CareContinuityExecutionReceipt.created_at.desc(),
        CareContinuityExecutionReceipt.id.desc(),
    ).limit(1001).all()
    execution_receipts_truncated = len(execution_receipt_rows) > 1000
    execution_receipt_rows = execution_receipt_rows[:1000]
    correction_ids = [str(row.id) for row in correction_rows]
    dependency_rows = []
    dependency_rows_truncated = False
    if correction_ids:
        dependency_rows = db.query(CareDependencyReassessment).filter(
            CareDependencyReassessment.person_id == str(person_id),
            CareDependencyReassessment.correction_id.in_(correction_ids),
            CareDependencyReassessment.created_at <= assessment_time,
        ).order_by(
            CareDependencyReassessment.created_at.asc(),
            CareDependencyReassessment.id.asc(),
        ).limit(5001).all()
        dependency_rows_truncated = len(dependency_rows) > 5000
        dependency_rows = dependency_rows[:5000]

    receipts_by_correction: dict[str, list[Any]] = {}
    for receipt in execution_receipt_rows:
        refs = receipt.source_refs if isinstance(receipt.source_refs, dict) else {}
        correction_id = str(refs.get("correction_id") or "").strip()
        if correction_id:
            receipts_by_correction.setdefault(correction_id, []).append(receipt)
    dependencies_by_correction: dict[str, list[Any]] = {}
    for dependency in dependency_rows:
        dependencies_by_correction.setdefault(str(dependency.correction_id), []).append(dependency)

    converged_correction_ids: set[str] = set()
    converged_receipt_ids: set[str] = set()
    for correction_id in correction_ids:
        candidates = receipts_by_correction.get(correction_id, [])
        candidates.sort(
            key=lambda item: (
                item.created_at or datetime.min.replace(tzinfo=timezone.utc),
                str(item.id),
            ),
            reverse=True,
        )
        receipt = candidates[0] if candidates else None
        if _correction_downstream_converged(
            receipt, dependencies_by_correction.get(correction_id, []),
        ):
            converged_correction_ids.add(correction_id)
            converged_receipt_ids.add(str(receipt.id))

    correction_refs = _evidence_refs([
        {"id": row.id, "created_at": row.created_at}
        for row in correction_rows
    ], "corrections", assessment_time)
    correction_receipt_refs = _evidence_refs([
        {"id": row.id, "created_at": row.created_at}
        for row in execution_receipt_rows
        if str(row.id) in converged_receipt_ids
    ], "care_continuity_execution_receipts", assessment_time)
    correction_dependency_refs = _evidence_refs([
        {"id": row.id, "created_at": row.created_at}
        for row in dependency_rows
        if str(row.correction_id) in converged_correction_ids
        and row.outcome_status in {"reviewed_current", "reviewed_rejected", "reviewed_corrected"}
    ], "care_dependency_reassessments", assessment_time)
    correction_metric_eligible = (
        _source_state(context, "corrections") == "available"
        and not corrections_truncated
        and not execution_receipts_truncated
        and not dependency_rows_truncated
    )
    if correction_metric_eligible:
        metrics["correction_propagation"] = _measurement(
            "correction_propagation",
            len(converged_correction_ids),
            len(correction_rows),
            source="care_continuity_execution_receipts+care_dependency_reassessments",
            limitations=[
                "completion_requires_caller_transaction_reconciliation_and_complete_typed_dependency_enumeration",
                "every_declared_downstream_consumer_must_have_a_revision_checked_caregiver_review",
                "no_declared_dependents_counts_only_when_dependency_enumeration_and_endpoint_validation_are_complete",
                "convergence_proves_review_lifecycle_completion_not_clinical_correctness",
            ],
            measured_at=assessment_time,
        )
    else:
        metrics["correction_propagation"] = _measurement(
            "correction_propagation", None, None,
            source="care_continuity_execution_receipts+care_dependency_reassessments",
            limitations=["correction_or_downstream_reassessment_source_incomplete_or_truncated"],
            measured_at=assessment_time,
        )
    metrics["correction_propagation"]["evidence"] = (
        correction_refs + correction_receipt_refs + correction_dependency_refs
    )

    from sqlalchemy import or_
    from app.models.self_assessment import SelfAssessmentInvalidationEvent
    from app.models.care_continuity import CareStateRevision
    latest_invalidation_event = (
        db.query(SelfAssessmentInvalidationEvent)
        .filter(
            SelfAssessmentInvalidationEvent.person_id == str(person_id),
            or_(
                SelfAssessmentInvalidationEvent.caregiver_id.is_(None),
                SelfAssessmentInvalidationEvent.caregiver_id == str(caregiver_id),
            ),
            SelfAssessmentInvalidationEvent.occurred_at <= assessment_time,
        )
        .order_by(
            SelfAssessmentInvalidationEvent.occurred_at.desc(),
            SelfAssessmentInvalidationEvent.id.desc(),
        )
        .first()
    )
    invalidation_event_cursor = None if latest_invalidation_event is None else {
        "id": str(latest_invalidation_event.id),
        "source_table": latest_invalidation_event.source_table,
        "source_record_id": latest_invalidation_event.source_record_id,
        "change_kind": latest_invalidation_event.change_kind,
        "caregiver_scope": str(latest_invalidation_event.caregiver_id) if latest_invalidation_event.caregiver_id else "shared",
        "occurred_at": latest_invalidation_event.occurred_at.isoformat(),
    }
    latest_revision = (
        db.query(CareStateRevision)
        .filter(
            CareStateRevision.person_id == str(person_id),
            CareStateRevision.changed_at <= assessment_time,
        )
        .order_by(CareStateRevision.changed_at.desc(), CareStateRevision.id.desc())
        .first()
    )
    revision_cursor = None if latest_revision is None else {
        "id": str(latest_revision.id),
        "target_type": str(latest_revision.target_type),
        "target_id": str(latest_revision.target_id),
        "revision_number": int(latest_revision.revision_number),
        "change_kind": str(latest_revision.change_kind),
        "changed_at": latest_revision.changed_at.isoformat(),
    }
    adaptation_cursor = None
    if adaptation_events:
        latest_adaptation = max(adaptation_events, key=lambda row: row.recorded_at or row.occurred_at)
        adaptation_cursor = {
            "id": str(latest_adaptation.id),
            "event_type": latest_adaptation.event_type,
            "recorded_at": latest_adaptation.recorded_at.isoformat() if latest_adaptation.recorded_at else None,
        }
    baseline_cursor = None
    if workflow_baselines:
        latest_baseline = workflow_baselines[0]
        baseline_cursor = {
            "id": str(latest_baseline.id),
            "recorded_at": latest_baseline.recorded_at.isoformat(),
            "adaptation_version": int(latest_baseline.adaptation_version),
        }
    usage_cursor = None
    if learning_consent_active:
        latest_usage = db.query(ProductUsageEvent).filter(
            ProductUsageEvent.person_id == str(person_id),
            ProductUsageEvent.caregiver_id == str(caregiver_id),
            ProductUsageEvent.received_at <= assessment_time,
        ).order_by(ProductUsageEvent.received_at.desc(), ProductUsageEvent.id.desc()).first()
        if latest_usage is not None:
            usage_cursor = {
                "id": str(latest_usage.id),
                "received_at": latest_usage.received_at.isoformat(),
                "event_name": latest_usage.event_name,
            }
    consent_cursor = None if consent is None else {
        "id": str(consent.id),
        "data_improvement_consent": bool(consent.data_improvement_consent),
        "revoked_at": consent.revoked_at.isoformat() if consent.revoked_at else None,
        "updated_at": consent.updated_at.isoformat() if consent.updated_at else None,
    }
    dependency_revision = _digest({
        "person_understanding": manifest.get("dependency_snapshot_sha256"),
        "care_state_revision_cursor": revision_cursor,
        "invalidation_event_cursor": invalidation_event_cursor,
        "caregiver_adaptation_cursor": adaptation_cursor,
        "caregiver_adaptation_profile_revision": profile.revision_version if profile is not None else None,
        "caregiver_workflow_baseline_cursor": baseline_cursor,
        "consented_product_usage_cursor": usage_cursor,
        "consent_state": consent_cursor,
    })
    effort_source = "consented_caregiver_reported_effort_feedback"
    if not learning_consent_active:
        metrics["caregiver_effort"] = _measurement(
            "caregiver_effort", None, None, source=effort_source,
            limitations=["explicit_data_improvement_consent_not_active"],
            measured_at=assessment_time,
        )
    elif adaptation_events_truncated:
        metrics["caregiver_effort"] = _measurement(
            "caregiver_effort", None, None, source=effort_source,
            limitations=["caregiver_effort_feedback_sample_truncated"],
            measured_at=assessment_time,
        )
    elif effort_feedback:
        reduced_effort_reports = sum(
            1 for row in effort_feedback
            if row.event_data.get("effort_change") in {"much_less", "a_little_less"}
        )
        metrics["caregiver_effort"] = _measurement(
            "caregiver_effort", reduced_effort_reports, len(effort_feedback),
            source=effort_source,
            limitations=[
                "self_reported_effort_change_not_objective_task_time",
                "within_caregiver_feedback_is_descriptive_not_causal",
                "responses_are_not_a_representative_caregiver_cohort",
            ],
            measured_at=assessment_time,
        )
    else:
        metrics["caregiver_effort"] = _measurement(
            "caregiver_effort", None, None, source=effort_source,
            limitations=["no_eligible_caregiver_reported_effort_feedback"],
            measured_at=assessment_time,
        )

    return evidence_by_capability, metrics, {
        "person_understanding_engine": person_understanding.get("engine_version"),
        "improvement_intelligence_engine": improvement.get("engine_version"),
        "dependency_snapshot_sha256": manifest.get("dependency_snapshot_sha256"),
        "dependency_manifest_status": manifest.get("status"),
        "source_revision": dependency_revision,
        "invalidation_cursor": {
            "care_state_revision": revision_cursor,
            "invalidation_event": invalidation_event_cursor,
            "caregiver_adaptation_event": adaptation_cursor,
            "caregiver_workflow_baseline": baseline_cursor,
            "consented_product_usage_event": usage_cursor,
            "caregiver_consent": consent_cursor,
            "scope": {"person_id": str(person_id), "caregiver_id": str(caregiver_id)},
        },
        "correction_propagation_measurement": {
            "correction_count": len(correction_rows),
            "correction_sample_truncated": corrections_truncated,
            "execution_receipt_sample_count": len(execution_receipt_rows),
            "execution_receipt_sample_truncated": execution_receipts_truncated,
            "completed_receipt_evidence_count": len(correction_receipt_refs),
        },
        "caregiver_experience_measurement": {
            "learning_consent_active": learning_consent_active,
            "adaptation_event_sample_truncated": adaptation_events_truncated,
            "workflow_baseline_count": len(workflow_baselines),
            "workflow_baseline_sample_truncated": workflow_baselines_truncated,
            "workflow_interaction_event_count": usage_event_count,
            "usage_event_sample_truncated": usage_events_truncated,
            "duration_comparison_count": len(duration_comparisons),
            "duration_comparisons_truncated": usage_events_truncated or workflow_baselines_truncated,
            "workflow_elapsed_measurement": (
                "matched_task_start_to_completion_wall_clock"
                if duration_comparisons and not usage_events_truncated and not workflow_baselines_truncated
                else "not_available"
            ),
            "duration_interpretation_limit": (
                "Elapsed time includes caregiver interaction, pauses, device activity and network or server waiting. "
                "It is not active caregiver effort and cannot be reported as time saved."
            ),
            "caregiver_effort_measurement": "caregiver_self_reported_effort_change_only",
            "workflow_friction_event_counts": workflow_friction_counts if learning_consent_active and not usage_events_truncated else {},
            "workflow_friction_evidence_count": len(workflow_friction_refs),
            "duplicate_entry_event_count": len(duplication_refs),
            "repeated_information_event_count": len(repeated_entry_refs),
            "clarification_burden_event_count": len(clarification_refs),
            "context_reuse_success_count": context_reuse_success_count if learning_consent_active and not usage_events_truncated else None,
            "context_reuse_failure_count": context_reuse_failure_count if learning_consent_active and not usage_events_truncated else None,
            "duration_comparisons": duration_comparisons,
            "caregiver_reported_effort_feedback_count": len(effort_feedback_refs),
            "capacity_assessment": {
                "state": capacity_assessment.get("state"),
                "evidence": capacity_assessment.get("evidence"),
                "limitations": capacity_assessment.get("limitations"),
            },
            "causal_effect_established": False,
        },
        "lcr_source_coverage": {
            name: {
                "status": source.get("status"),
                "candidate_count": source.get("candidate_count"),
                "returned_count": source.get("returned_count"),
                "has_more": source.get("has_more"),
                "candidate_scan_complete": source.get("candidate_scan_complete"),
            }
            for name, source in sources.items() if isinstance(source, dict)
        },
    }
