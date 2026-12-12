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


# Evidence adapters intentionally read only canonical, person-scoped PostgreSQL rows.
# They expose identifiers and timestamps, never care content. A present table with
# no eligible rows is insufficient evidence; a missing table is an unconnected provider.
CAPABILITY_SOURCE_TABLES = {
    "continuous_care_understanding": ("care_assertions", "evidence_claim_assessments", "evidence_observations", "evidence"),
    "personal_baseline_refinement": ("baselines", "observation_coverage"),
    "information_quality": ("care_assertions", "evidence_claim_assessments", "evidence_freshness_assessments", "evidence_completeness_assessments"),
    "care_coordination": ("open_loop_records", "appointment_workspace_records", "caregiver_handoffs", "care_action_outcomes"),
    "intelligence_quality": ("evidence_claim_assessments", "evidence_review_records"),
    "caregiver_adaptation": ("caregiver_adaptation_profiles", "caregiver_adaptation_events"),
    "early_identification": ("changes", "patterns", "change_confirmation_events"),
    "caregiver_burden_reduction": ("product_usage_events", "product_feedback", "caregiver_workflow_baselines"),
    "information_integration": ("evidence", "evidence_source_relationships", "care_state_revisions"),
    "relationship_discovery": ("care_record_relationships", "evidence_source_relationships"),
    "trust_and_reliability": ("care_state_revisions", "corrections", "cuaf_audit_events", "access_policy_decisions"),
    "capability_gap_detection": (),
    "care_continuity": ("caregiver_handoffs", "open_loop_records", "care_action_outcomes"),
    # CI test execution is not represented by a caregiver's care-record rows.
    "autonomous_quality_assurance": (),
    "strategic_capability_evolution": ("learning_improvements", "learning_aggregates", "learning_change_executions"),
}

_TIMESTAMP_COLUMNS = ("assessed_at", "observed_at", "updated_at", "created_at", "recorded_at", "occurred_at")


def collect_persisted_capability_evidence(
    db: Any, *, person_id: str, caregiver_id: str, limit_per_source: int = 25,
) -> dict[str, dict[str, Any]]:
    """Read actual source-row references from existing PostgreSQL tables.

    This is deliberately conservative: no row content is selected, no timestamp
    is invented, and no table is treated as proof of operational reliability.
    Tables without a person_id boundary or a stable id/timestamp are not evidence.
    """
    from sqlalchemy import inspect, text

    if not person_id or not caregiver_id:
        raise ValueError("person_and_caregiver_scope_required")
    bind = db.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("self_assessment_requires_postgresql")
    inspector = inspect(bind)
    available = set(inspector.get_table_names())
    evidence_by_capability: dict[str, dict[str, Any]] = {}
    bounded_limit = max(1, min(int(limit_per_source), 100))

    for capability, tables in CAPABILITY_SOURCE_TABLES.items():
        references: list[dict[str, Any]] = []
        connected_tables: list[str] = []
        skipped_tables: list[str] = []
        for table in tables:
            if table not in available:
                continue
            columns = {column["name"] for column in inspector.get_columns(table)}
            if not {"id", "person_id"}.issubset(columns):
                skipped_tables.append(table)
                continue
            timestamp_column = next((name for name in _TIMESTAMP_COLUMNS if name in columns), None)
            if timestamp_column is None:
                skipped_tables.append(table)
                continue
            connected_tables.append(table)
            caregiver_filter = " AND caregiver_id = :caregiver_id" if "caregiver_id" in columns else ""
            statement = text(
                f'SELECT id, "{timestamp_column}" AS observed_at FROM "{table}" '
                f'WHERE person_id = :person_id{caregiver_filter} '
                f'AND "{timestamp_column}" IS NOT NULL '
                f'ORDER BY "{timestamp_column}" DESC, id DESC LIMIT :row_limit'
            )
            params = {"person_id": str(person_id), "row_limit": bounded_limit}
            if caregiver_filter:
                params["caregiver_id"] = str(caregiver_id)
            for row in db.execute(statement, params).mappings().all():
                observed_at = row["observed_at"]
                references.append({
                    "source": table,
                    "ref": str(row["id"]),
                    "observed_at": observed_at.isoformat() if hasattr(observed_at, "isoformat") else str(observed_at),
                    "revision": str(observed_at.isoformat() if hasattr(observed_at, "isoformat") else observed_at),
                })

        references.sort(key=lambda item: (item["source"], item["ref"]))
        if references:
            status = "partial"
            reasons = [
                "persisted_source_rows_found_but_reliability_not_demonstrated",
                "database_evidence_adapter_does_not_prove_service_contract_integration",
            ]
        elif connected_tables:
            status = "insufficient_evidence"
            reasons = ["no_timestamped_person_scoped_source_rows"]
        else:
            status = "unknown"
            reasons = ["evidence_provider_not_connected"]
        evidence_by_capability[capability] = {
            "status": status,
            "exists": bool(connected_tables),
            # Direct table reads are evidence collection only. They do not prove
            # that the owning application service contract is integrated.
            "integrated": False,
            "evidence": references,
            "source_revision": _digest({
                table: sorted(column["name"] for column in inspector.get_columns(table))
                for table in connected_tables
            }) if connected_tables else None,
            "reasons": reasons + ([f"source_tables_without_safe_scope_or_timestamp:{','.join(skipped_tables)}"] if skipped_tables else []),
            "dimensions": {
                name: {
                    "status": "partial" if references else "insufficient_evidence",
                    "evidence_count": len(references),
                }
                for name in next(item[2] for item in CAPABILITY_REGISTRY if item[0] == capability)
            },
        }
    # These two capabilities are assessed by their own evidence contract, not
    # by counting care rows. Keep them explicitly insufficient until real
    # execution/verification records are connected.
    evidence_by_capability["capability_gap_detection"] = {
        "status": "insufficient_evidence", "exists": True, "integrated": False,
        "evidence": [], "reasons": ["registry_exists_but_gap_detection_run_evidence_not_connected"],
    }
    evidence_by_capability["autonomous_quality_assurance"] = {
        "status": "insufficient_evidence", "exists": True, "integrated": False,
        "evidence": [], "reasons": ["postgresql_ci_execution_artifacts_not_connected_to_runtime"],
    }
    return evidence_by_capability
