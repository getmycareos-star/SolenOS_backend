"""Integrated, deterministic self-assessment over evidence supplied by existing systems.

This module is deliberately an orchestrator, not a second care-intelligence engine.
Providers return references and measured facts from their owning subsystem. Missing
providers or missing evidence remain explicit; no synthetic evidence is generated.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Callable

ENGINE_VERSION = "solenos-self-assessment.v1"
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
    ("caregiver_burden_reduction", "Product learning, caregiver feedback and workflow telemetry", ("effort", "duplication", "repeated_entry")),
    ("information_integration", "LCR context and source ingestion", ("source_coverage", "reconciliation", "lineage")),
    ("relationship_discovery", "Behavioural intelligence and temporal associations", ("evidence_links", "uncertainty", "review")),
    ("trust_and_reliability", "Persistence, authorization, provenance and dependencies", ("integrity", "isolation", "correction_propagation")),
    ("capability_gap_detection", "Self-Assessment registry and evidence coverage", ("registry_coverage", "unsupported_capabilities")),
    ("care_continuity", "Handoff lifecycle and coordination records", ("transfer_completeness", "unresolved_matters")),
    ("autonomous_quality_assurance", "Quality Engine and PostgreSQL-backed test evidence", ("contract_coverage", "latest_test_run")),
    ("strategic_capability_evolution", "Product learning and controlled experiment workflows", ("recurring_weaknesses", "verified_experiments")),
)

def _digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

def assess_capability_registry(
    evidence_by_capability: dict[str, dict[str, Any]],
    *,
    source_revision: str | None = None,
    as_of: datetime | None = None,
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
            "demonstrated_improvement": bool(supplied.get("demonstrated_improvement", False)),
        }
    fingerprint_payload = {
        "engine_version": ENGINE_VERSION,
        "registry_version": REGISTRY_VERSION,
        "source_revision": source_revision,
        "capabilities": capabilities,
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
