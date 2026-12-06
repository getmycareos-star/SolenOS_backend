"""Read-only, person-scoped integrity assessment over the canonical LCR records.

This module deliberately does not assign a trust score, infer clinical truth, or
repair records. It reports observable integrity conditions and explicit limits
so callers can qualify every downstream interpretation.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func

from app.models.care import Evidence, CareEvent
from app.models.care_continuity import (
    CareAssertion, CareContinuityExecutionReceipt, CareStateRevision,
    EvidenceClaimDependency, EvidenceFreshnessAssessment,
    EvidenceObservation, EvidenceSourceRelationship, TRACKED_TABLES,
)
from app.models.uncertainty import Contradiction, InformationGap


POLICY_VERSION = "information-integrity-overview.v1"
MAX_ROWS = 5000
_TERMINAL_ASSERTION_STATES = {"rejected", "superseded", "retracted", "withdrawn"}
_ACTIVE_CONFLICT_STATES = {"unresolved", "reopened", "partially_resolved", "qualified"}
_UNKNOWN_TIME_STATES = {"unknown", "legacy_unverified", "approximate", "date", "week", "month", "year"}


def _count(query: Any) -> int:
    return int(query.scalar() or 0)


def _grouped_counts(db: Any, model: Any, person_id: str, field: Any) -> dict[str, int]:
    rows = (
        db.query(field, func.count(model.id))
        .filter(model.person_id == person_id)
        .group_by(field)
        .all()
    )
    return {str(key or "unclassified"): int(value) for key, value in rows}


def build_information_integrity_overview(
    db: Any,
    person_id: str,
    *,
    as_of: datetime | None = None,
    limit: int = 1000,
) -> dict[str, Any]:
    """Assess integrity signals without promoting reports or hiding missing data.

    The result is a bounded operational view, not a clinical assessment. All
    queries are constrained by the authenticated person's ID supplied by the
    API boundary. Counts are labelled as sampled where the bound is reached.
    """
    reference = as_of or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    else:
        reference = reference.astimezone(timezone.utc)
    bounded_limit = max(1, min(int(limit), MAX_ROWS))

    assertions = (
        db.query(CareAssertion)
        .filter(CareAssertion.person_id == person_id)
        .order_by(CareAssertion.recorded_at.desc(), CareAssertion.id.asc())
        .limit(bounded_limit + 1)
        .all()
    )
    truncated = len(assertions) > bounded_limit
    assertions = assertions[:bounded_limit]
    assertion_ids = {str(row.id) for row in assertions}
    epistemic = Counter(str(row.epistemic_state or "unclassified") for row in assertions)
    lifecycle = Counter(str(row.assertion_status or "unclassified") for row in assertions)
    active_assertions = [
        row for row in assertions
        if str(row.assertion_status or "").casefold() not in _TERMINAL_ASSERTION_STATES
    ]

    referenced_evidence_ids = {
        str(value)
        for row in assertions
        for value in (row.evidence_ids or [])
        if value
    }
    evidence_rows = []
    if referenced_evidence_ids:
        evidence_rows = (
            db.query(Evidence.id)
            .filter(
                Evidence.person_id == person_id,
                Evidence.id.in_(list(referenced_evidence_ids)),
            )
            .all()
        )
    valid_evidence_ids = {str(row[0]) for row in evidence_rows}
    missing_evidence_references = sorted(referenced_evidence_ids - valid_evidence_ids)
    assertions_without_source_anchor = sum(
        1 for row in active_assertions
        if not (row.evidence_ids or [])
        and not row.source_event_id
        and not row.source_conversation_id
        and not row.source_message_id
        and not row.source_proposal_id
    )
    active_unverified_reports = sum(
        1 for row in active_assertions
        if str(row.epistemic_state or "").casefold() in {"reported", "uncertain", "unknown", "missing", "inferred"}
    )

    conflicts = (
        db.query(Contradiction)
        .filter(Contradiction.person_id == person_id)
        .order_by(Contradiction.created_at.desc(), Contradiction.id.asc())
        .limit(bounded_limit + 1)
        .all()
    )
    conflict_truncated = len(conflicts) > bounded_limit
    conflicts = conflicts[:bounded_limit]
    active_conflicts = [
        row for row in conflicts
        if str(row.resolution_status or "unresolved").casefold() in _ACTIVE_CONFLICT_STATES
    ]

    gaps = (
        db.query(InformationGap)
        .filter(InformationGap.person_id == person_id)
        .order_by(InformationGap.created_at.desc(), InformationGap.id.asc())
        .limit(bounded_limit + 1)
        .all()
    )
    gap_truncated = len(gaps) > bounded_limit
    gaps = gaps[:bounded_limit]
    open_gaps = [
        row for row in gaps
        if str(getattr(row.lifecycle_status, "value", row.lifecycle_status) or "").casefold()
        in {"open", "reopened", "partially_resolved"}
    ]

    dependencies = (
        db.query(EvidenceClaimDependency)
        .filter(EvidenceClaimDependency.person_id == person_id)
        .limit(bounded_limit + 1)
        .all()
    )
    dependency_truncated = len(dependencies) > bounded_limit
    dependencies = dependencies[:bounded_limit]
    dependency_claim_ids = {
        str(value)
        for edge in dependencies
        for value in (edge.claim_id, edge.depends_on_claim_id)
    }
    dependency_claim_rows = (
        db.query(CareAssertion.id, CareAssertion.person_id)
        .filter(CareAssertion.id.in_(list(dependency_claim_ids or {"__none__"})))
        .all()
    )
    dependency_owner = {str(row[0]): str(row[1]) for row in dependency_claim_rows}
    invalid_dependency_edges = [
        str(edge.id) for edge in dependencies
        if dependency_owner.get(str(edge.claim_id)) != person_id
        or dependency_owner.get(str(edge.depends_on_claim_id)) != person_id
    ]

    source_relationships = (
        db.query(EvidenceSourceRelationship)
        .filter(EvidenceSourceRelationship.person_id == person_id)
        .limit(bounded_limit + 1)
        .all()
    )
    relationship_truncated = len(source_relationships) > bounded_limit
    source_relationships = source_relationships[:bounded_limit]
    independence_statuses = Counter(
        str(row.source_independence_status or "unclassified").casefold()
        for row in source_relationships
    )
    unassessed_independence = sum(
        count for state, count in independence_statuses.items()
        if state not in {"independent", "dependent", "not_independent", "same_origin", "unknown"}
    ) + independence_statuses.get("unknown", 0)

    freshness = (
        db.query(EvidenceFreshnessAssessment)
        .filter(EvidenceFreshnessAssessment.person_id == person_id)
        .order_by(EvidenceFreshnessAssessment.assessed_at.desc(), EvidenceFreshnessAssessment.id.desc())
        .limit(bounded_limit)
        .all()
    )
    latest_freshness: dict[str, Any] = {}
    for row in freshness:
        latest_freshness.setdefault(str(row.evidence_id), row)
    freshness_counts = Counter(str(row.freshness_status or "unclassified") for row in latest_freshness.values())

    revisions = (
        db.query(CareStateRevision)
        .filter(CareStateRevision.person_id == person_id)
        .order_by(CareStateRevision.changed_at.desc(), CareStateRevision.id.asc())
        .limit(bounded_limit + 1)
        .all()
    )
    revision_truncated = len(revisions) > bounded_limit
    revisions = revisions[:bounded_limit]
    assertion_revision_ids = {
        str(row.target_id) for row in revisions
        if str(row.target_type).casefold() in {"care_assertions", "care_assertion"}
    }
    active_assertion_ids = {str(row.id) for row in active_assertions}
    assertions_without_revision = sorted(active_assertion_ids - assertion_revision_ids)

    evidence_time_unknown = _count(
        db.query(func.count(Evidence.id)).filter(
            Evidence.person_id == person_id,
            Evidence.occurred_at_precision.in_(list(_UNKNOWN_TIME_STATES)),
        )
    )
    event_time_unknown = _count(
        db.query(func.count(CareEvent.id)).filter(
            CareEvent.person_id == person_id,
            CareEvent.occurred_at_precision.in_(list(_UNKNOWN_TIME_STATES)),
        )
    )
    observation_time_unknown = _count(
        db.query(func.count(EvidenceObservation.id)).filter(
            EvidenceObservation.person_id == person_id,
            EvidenceObservation.occurred_at_precision.in_(list(_UNKNOWN_TIME_STATES)),
        )
    )
    pending_receipts = _count(
        db.query(func.count(CareContinuityExecutionReceipt.id)).filter(
            CareContinuityExecutionReceipt.person_id == person_id,
            CareContinuityExecutionReceipt.status.in_(["pending", "failed", "reconciliation_pending", "reconciliation_failed"]),
        )
    )

    warnings = []
    if assertions_without_source_anchor or missing_evidence_references:
        warnings.append("Some active assertions lack a resolvable source anchor.")
    if active_conflicts:
        warnings.append("Conflicting information remains unresolved or only partly resolved.")
    if open_gaps:
        warnings.append("The record contains open or partly resolved information gaps.")
    if invalid_dependency_edges:
        warnings.append("One or more claim dependency edges do not resolve inside this person's record.")
    if pending_receipts:
        warnings.append("One or more care-continuity executions have pending or failed stages.")
    if assertions_without_revision:
        warnings.append("Some active assertions have no matching care-state revision in the available revision history.")
    if any((truncated, conflict_truncated, gap_truncated, dependency_truncated, relationship_truncated, revision_truncated)):
        warnings.append("One or more integrity collections reached the requested bound; counts are incomplete.")

    return {
        "policy_version": POLICY_VERSION,
        "person_id": person_id,
        "as_of": reference.isoformat(),
        "assessment_kind": "read_only_integrity_overview",
        "status": "attention_required" if warnings else "no_detected_blocker_with_partial_coverage",
        "is_clinical_assessment": False,
        "trust_score": None,
        "coverage": {
            "bounded_limit": bounded_limit,
            "truncated": any((truncated, conflict_truncated, gap_truncated, dependency_truncated, relationship_truncated, revision_truncated)),
            "revision_tables_declared_tracked": len(TRACKED_TABLES),
            "revision_rows_examined": len(revisions),
            "active_assertions_without_revision": len(assertions_without_revision),
            "historical_reconstruction": "partial_revision_history_only",
        },
        "assertions": {
            "examined": len(assertions),
            "active_examined": len(active_assertions),
            "epistemic_state_counts": dict(epistemic),
            "lifecycle_status_counts": dict(lifecycle),
            "active_unverified_or_nonfactual_states": active_unverified_reports,
            "active_without_source_anchor": assertions_without_source_anchor,
            "missing_or_cross_person_evidence_references": len(missing_evidence_references),
            "unresolvable_evidence_ids": missing_evidence_references[:100],
        },
        "conflicts": {
            "examined": len(conflicts),
            "active_unresolved_or_partial": len(active_conflicts),
            "status_counts": dict(Counter(str(row.resolution_status or "unresolved") for row in conflicts)),
            "items": [{
                "id": str(row.id), "subject_type": row.subject_type,
                "subject_id": row.subject_id, "field": row.field,
                "status": str(row.resolution_status or "unresolved"),
                "has_unresolved_remainder": bool(row.unresolved_remainder),
            } for row in active_conflicts[:100]],
        },
        "information_gaps": {
            "examined": len(gaps),
            "open_or_partial": len(open_gaps),
        },
        "dependencies": {
            "examined": len(dependencies),
            "invalid_or_cross_person_edges": len(invalid_dependency_edges),
            "invalid_edge_ids": invalid_dependency_edges[:100],
        },
        "source_independence": {
            "relationships_examined": len(source_relationships),
            "status_counts": dict(independence_statuses),
            "unassessed_or_unclassified": unassessed_independence,
            "interpretation_limit": "A recorded relationship is not proof of independent corroboration; unlinked sources have not been evaluated by this count.",
        },
        "freshness": {
            "latest_assessments_by_evidence": len(latest_freshness),
            "latest_status_counts": dict(freshness_counts),
            "policy_limit": "Freshness is reported only where an explicit policy assessment exists. No global age threshold is inferred.",
        },
        "temporal_integrity": {
            "evidence_with_unknown_or_legacy_precision": evidence_time_unknown,
            "care_events_with_unknown_or_legacy_precision": event_time_unknown,
            "observations_with_unknown_or_legacy_precision": observation_time_unknown,
            "interpretation_limit": "Counts identify declared unknown/approximate/legacy precision; they do not prove that exact timestamps are accurate.",
        },
        "reconciliation": {
            "pending_or_failed_execution_receipts": pending_receipts,
        },
        "warnings": warnings,
        "limitations": [
            "This overview is bounded and read-only; it does not repair, resolve, verify, or promote any claim.",
            "Absence of a detected conflict or gap is not evidence that the record is complete.",
            "Semantic entailment and clinical truth cannot be established by foreign keys or source linkage.",
            "Historical reconstruction remains partial where source types or write paths do not emit revisions.",
            "Source independence is not inferred from duplicate text, repeated reports, or record count.",
        ],
    }
