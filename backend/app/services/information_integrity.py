"""Read-only, person-scoped integrity assessment over the canonical LCR records.

This module deliberately does not assign a trust score, infer clinical truth, or
repair records. It reports observable integrity conditions and explicit limits
so callers can qualify every downstream interpretation.
"""
from __future__ import annotations

from collections import Counter
import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func

from app.models.care import Caregiver, Evidence, CareEvent, Correction
from app.models.collaboration import ConversationMessage, ConversationSession
from app.models.ai_output_governance import AIOutputLCRProposal
from app.models.care_continuity import (
    CareAssertion, CareContinuityExecutionReceipt, CareStateRevision,
    EvidenceClaimAssessment, EvidenceClaimDependency, EvidenceFreshnessAssessment, EvidenceReviewRecord,
    EvidenceCompletenessAssessment, EvidenceObservation,
    EvidenceSourceRelationship, TRACKED_TABLES,
)
from app.models.uncertainty import Contradiction, InformationGap, OpenQuestion


POLICY_VERSION = "information-integrity-overview.v2"
MAX_ROWS = 5000
_TERMINAL_ASSERTION_STATES = {"rejected", "superseded", "retracted", "withdrawn"}
_INCOMPLETE_EXECUTION_STATUSES = {
    "pending", "failed", "awaiting_reconciliation", "reconciliation_failed",
    "blocked_by_failed_source_stage", "awaiting_source_processing", "awaiting_review",
    "reconciliation_staged", "degraded_in_caller_transaction",
}
_ACTIVE_CONFLICT_STATES = {"unresolved", "reopened", "partially_resolved", "qualified"}
_UNKNOWN_TIME_STATES = {"unknown", "legacy_unverified", "approximate", "date", "week", "month", "year"}
_REVISION_TARGET_ALIASES = {
    "care_assertion": "care_assertions",
    "care_event": "care_events",
    "evidence_observation": "evidence_observations",
    "person": "persons",
    "caregiver": "caregivers",
}


def _count(query: Any) -> int:
    return int(query.scalar() or 0)


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def build_information_integrity_overview(
    db: Any,
    person_id: str,
    *,
    limit: int = 1000,
) -> dict[str, Any]:
    """Assess integrity signals without promoting reports or hiding missing data.

    The result is a bounded operational view, not a clinical assessment. All
    queries are constrained by the authenticated person's ID supplied by the
    API boundary. Counts are labelled as sampled where the bound is reached.
    """
    reference = datetime.now(timezone.utc)
    bounded_limit = max(1, min(int(limit), MAX_ROWS))

    evidence_inventory = (
        db.query(Evidence)
        .filter(Evidence.person_id == person_id)
        .order_by(Evidence.uploaded_at.desc(), Evidence.id.asc())
        .limit(bounded_limit + 1)
        .all()
    )
    evidence_inventory_truncated = len(evidence_inventory) > bounded_limit
    evidence_inventory = evidence_inventory[:bounded_limit]

    # Exact-content matches are review candidates only. They must never be
    # interpreted as proof of common origin or independent corroboration.
    evidence_ids_by_source_digest: dict[str, list[str]] = {}
    for evidence_row in evidence_inventory:
        digest = str(getattr(evidence_row, "source_text_sha256", "") or "").strip().lower()
        if len(digest) == 64 and all(char in "0123456789abcdef" for char in digest):
            evidence_ids_by_source_digest.setdefault(digest, []).append(str(evidence_row.id))
    exact_content_duplicate_candidates = [
        {
            "status": "exact_content_duplicate_candidate",
            "evidence_ids": sorted(set(evidence_ids)),
            "source_text_sha256": digest,
            "common_origin_established": False,
            "independent_corroboration_established": False,
            "review_required": True,
        }
        for digest, evidence_ids in sorted(evidence_ids_by_source_digest.items())
        if len(set(evidence_ids)) > 1
    ]

    care_event_inventory = (
        db.query(CareEvent)
        .filter(CareEvent.person_id == person_id)
        .order_by(CareEvent.recorded_at.desc(), CareEvent.id.asc())
        .limit(bounded_limit + 1)
        .all()
    )
    care_event_inventory_truncated = len(care_event_inventory) > bounded_limit
    care_event_inventory = care_event_inventory[:bounded_limit]
    evidence_without_explicit_reporter = sum(
        1 for row in evidence_inventory
        if not (getattr(row, "reported_by_label", None)
                or getattr(row, "reported_by_caregiver_id", None))
    )
    late_recorded_evidence = sum(
        1 for row in evidence_inventory
        if row.occurred_at is not None
        and (getattr(row, "reported_at", None) or getattr(row, "created_at", None) or row.uploaded_at) is not None
        and row.occurred_at < (getattr(row, "reported_at", None) or getattr(row, "created_at", None) or row.uploaded_at)
    )

    assertions = (
        db.query(CareAssertion)
        .filter(CareAssertion.person_id == person_id)
        .order_by(CareAssertion.recorded_at.desc(), CareAssertion.id.asc())
        .limit(bounded_limit + 1)
        .all()
    )
    truncated = len(assertions) > bounded_limit
    assertions = assertions[:bounded_limit]
    epistemic = Counter(str(row.epistemic_state or "unclassified") for row in assertions)
    lifecycle = Counter(str(row.assertion_status or "unclassified") for row in assertions)
    active_assertions = [
        row for row in assertions
        if str(row.assertion_status or "").casefold() not in _TERMINAL_ASSERTION_STATES
    ]

    claim_assessments = (
        db.query(EvidenceClaimAssessment)
        .filter(EvidenceClaimAssessment.person_id == person_id)
        .order_by(EvidenceClaimAssessment.created_at.desc(), EvidenceClaimAssessment.id.desc())
        .limit(bounded_limit + 1)
        .all()
    )
    claim_assessments_truncated = len(claim_assessments) > bounded_limit
    claim_assessments = claim_assessments[:bounded_limit]
    claim_assessment_evidence_ids = {
        str(link.get("evidence_id"))
        for row in claim_assessments
        for link in (row.evidence_links or [])
        if isinstance(link, dict) and link.get("evidence_id")
    }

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

    assertion_source_event_ids = {
        str(row.source_event_id) for row in assertions if row.source_event_id
    }
    valid_assertion_source_event_ids = {
        str(row[0]) for row in db.query(CareEvent.id).filter(
            CareEvent.person_id == person_id,
            CareEvent.id.in_(list(assertion_source_event_ids or {"__none__"})),
        ).all()
    }
    invalid_assertion_source_event_ids = assertion_source_event_ids - valid_assertion_source_event_ids

    assertion_source_conversation_ids = {
        str(row.source_conversation_id) for row in assertions if row.source_conversation_id
    }
    valid_assertion_source_conversation_ids = {
        str(row[0]) for row in db.query(ConversationSession.id).filter(
            ConversationSession.person_id == person_id,
            ConversationSession.id.in_(list(assertion_source_conversation_ids or {"__none__"})),
        ).all()
    }
    invalid_assertion_source_conversation_ids = (
        assertion_source_conversation_ids - valid_assertion_source_conversation_ids
    )

    assertion_source_message_ids = {
        str(row.source_message_id) for row in assertions if row.source_message_id
    }
    valid_assertion_source_message_ids = {
        str(row[0]) for row in db.query(ConversationMessage.id)
        .join(ConversationSession, ConversationMessage.session_id == ConversationSession.id)
        .filter(
            ConversationSession.person_id == person_id,
            ConversationMessage.id.in_(list(assertion_source_message_ids or {"__none__"})),
        ).all()
    }
    invalid_assertion_source_message_ids = (
        assertion_source_message_ids - valid_assertion_source_message_ids
    )

    assertion_source_proposal_ids = {
        str(row.source_proposal_id) for row in assertions if row.source_proposal_id
    }
    valid_assertion_source_proposal_ids = {
        str(row[0]) for row in db.query(AIOutputLCRProposal.id).filter(
            AIOutputLCRProposal.person_id == person_id,
            AIOutputLCRProposal.id.in_(list(assertion_source_proposal_ids or {"__none__"})),
        ).all()
    }
    invalid_assertion_source_proposal_ids = (
        assertion_source_proposal_ids - valid_assertion_source_proposal_ids
    )

    assertion_creator_ids = {
        str(row.created_by_caregiver_id) for row in assertions if row.created_by_caregiver_id
    }
    valid_assertion_creator_ids = {
        str(row[0]) for row in db.query(Caregiver.id).filter(
            Caregiver.person_id == person_id,
            Caregiver.id.in_(list(assertion_creator_ids or {"__none__"})),
        ).all()
    }
    invalid_assertion_creator_ids = assertion_creator_ids - valid_assertion_creator_ids

    assertions_without_source_anchor = sum(
        1 for row in active_assertions
        if not (set(str(value) for value in (row.evidence_ids or []) if value) & valid_evidence_ids)
        and str(row.source_event_id or "") not in valid_assertion_source_event_ids
        and str(row.source_conversation_id or "") not in valid_assertion_source_conversation_ids
        and str(row.source_message_id or "") not in valid_assertion_source_message_ids
        and str(row.source_proposal_id or "") not in valid_assertion_source_proposal_ids
        and not (
            str(row.assertion_status or "").casefold() in {"accepted", "caregiver_reviewed"}
            and str(row.epistemic_state or "reported").casefold() == "reported"
            and str(row.created_by_caregiver_id or "") in valid_assertion_creator_ids
            and bool(str(row.source_label or "").strip())
            and bool(str(row.source_text or "").strip())
        )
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

    open_questions = (
        db.query(OpenQuestion)
        .filter(OpenQuestion.person_id == person_id)
        .order_by(OpenQuestion.asked_at.desc(), OpenQuestion.id.asc())
        .limit(bounded_limit + 1)
        .all()
    )
    open_questions_truncated = len(open_questions) > bounded_limit
    open_questions = open_questions[:bounded_limit]
    question_status_counts = Counter(str(row.status or "unclassified").casefold() for row in open_questions)
    terminal_question_statuses = {"answered", "closed", "dismissed", "withdrawn", "cancelled", "not_applicable"}
    unresolved_questions = [
        row for row in open_questions
        if str(row.status or "unclassified").casefold() not in terminal_question_statuses
    ]

    completeness = (
        db.query(EvidenceCompletenessAssessment)
        .filter(EvidenceCompletenessAssessment.person_id == person_id)
        .order_by(EvidenceCompletenessAssessment.assessed_at.desc(), EvidenceCompletenessAssessment.id.desc())
        .limit(bounded_limit + 1)
        .all()
    )
    completeness_truncated = len(completeness) > bounded_limit
    completeness = completeness[:bounded_limit]
    latest_completeness: dict[tuple[str, str, str], Any] = {}
    for row in completeness:
        latest_completeness.setdefault(
            (str(row.subject_type), str(row.subject_id), str(row.policy_id)), row
        )
    completeness_status_counts = Counter(
        str(row.assessment_status or "unclassified").casefold()
        for row in latest_completeness.values()
    )
    semantic_sufficiency_counts = Counter(
        str(row.semantic_sufficiency or "unclassified").casefold()
        for row in latest_completeness.values()
    )
    incomplete_completeness_assessments = sum(
        count for status, count in completeness_status_counts.items()
        if status in {"partial", "missing", "undetermined", "unclassified"}
    )

    observations = (
        db.query(EvidenceObservation)
        .filter(EvidenceObservation.person_id == person_id)
        .order_by(EvidenceObservation.recorded_at.desc(), EvidenceObservation.id.asc())
        .limit(bounded_limit + 1)
        .all()
    )
    observations_truncated = len(observations) > bounded_limit
    observations = observations[:bounded_limit]
    observed_without_observer_or_method = sum(
        1 for row in observations
        if str(row.epistemic_status or "").casefold() == "observed"
        and not (row.observer_label or row.observer_caregiver_id)
    )
    observed_without_method = sum(
        1 for row in observations
        if str(row.epistemic_status or "").casefold() == "observed"
        and not row.observation_method
    )
    late_recorded_observations = sum(
        1 for row in observations
        if row.occurred_at is not None and row.recorded_at is not None
        and row.occurred_at < row.recorded_at
    )
    late_recorded_assertions = sum(
        1 for row in assertions
        if row.observed_at is not None and row.recorded_at is not None
        and row.observed_at < row.recorded_at
    )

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
        db.query(CareAssertion)
        .filter(CareAssertion.id.in_(list(dependency_claim_ids or {"__none__"})))
        .all()
    )
    dependency_claim_by_id = {str(row.id): row for row in dependency_claim_rows}
    dependency_owner = {str(row.id): str(row.person_id) for row in dependency_claim_rows}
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
    independence_statuses = Counter()
    unassessed_independence = 0

    evidence_reviews = (
        db.query(EvidenceReviewRecord)
        .filter(EvidenceReviewRecord.person_id == person_id)
        .order_by(EvidenceReviewRecord.created_at.desc(), EvidenceReviewRecord.id.desc())
        .limit(bounded_limit + 1)
        .all()
    )
    reviews_truncated = len(evidence_reviews) > bounded_limit
    evidence_reviews = evidence_reviews[:bounded_limit]
    latest_reviews: dict[tuple[str, str], Any] = {}
    for row in evidence_reviews:
        latest_reviews.setdefault((str(row.evidence_id), str(row.review_type)), row)
    review_outcomes_by_type: dict[str, dict[str, int]] = {}
    for row in latest_reviews.values():
        review_outcomes_by_type.setdefault(str(row.review_type), {})
        outcome = str(row.outcome or "unclassified").casefold()
        review_outcomes_by_type[str(row.review_type)][outcome] = (
            review_outcomes_by_type[str(row.review_type)].get(outcome, 0) + 1
        )
    reviewed_evidence_ids = {key[0] for key in latest_reviews}
    evidence_inventory_ids = {str(row.id) for row in evidence_inventory}
    evidence_without_any_review = len(evidence_inventory_ids - reviewed_evidence_ids)
    attention_review_outcomes = {
        "quality": {"insufficient", "undetermined", "unclassified"},
        "reliability": {"contested", "unverified", "undetermined", "unclassified"},
        "source_confidence": {"partially_verified", "unverified", "unknown", "unclassified"},
    }
    latest_reviews_needing_attention = sum(
        1 for row in latest_reviews.values()
        if str(row.outcome or "unclassified").casefold()
        in attention_review_outcomes.get(str(row.review_type), set())
    )

    freshness = (
        db.query(EvidenceFreshnessAssessment)
        .filter(EvidenceFreshnessAssessment.person_id == person_id)
        .order_by(EvidenceFreshnessAssessment.assessed_at.desc(), EvidenceFreshnessAssessment.id.desc())
        .limit(bounded_limit + 1)
        .all()
    )
    freshness_truncated = len(freshness) > bounded_limit
    freshness = freshness[:bounded_limit]
    latest_freshness: dict[tuple[str, str], Any] = {}
    for row in freshness:
        latest_freshness.setdefault((str(row.evidence_id), str(row.policy_id)), row)
    freshness_counts = Counter(str(row.freshness_status or "unclassified") for row in latest_freshness.values())

    corrections = (
        db.query(Correction)
        .filter(Correction.person_id == person_id)
        .order_by(Correction.created_at.desc(), Correction.id.asc())
        .limit(bounded_limit + 1)
        .all()
    )
    corrections_truncated = len(corrections) > bounded_limit
    corrections = corrections[:bounded_limit]
    correction_status_counts = Counter(
        str(row.processing_status or "legacy_unverified").casefold()
        for row in corrections
    )
    correction_attention_statuses = {"queued", "processing", "retry_scheduled", "failed", "legacy_unverified"}
    corrections_needing_attention = sum(
        count for status, count in correction_status_counts.items()
        if status in correction_attention_statuses
    )

    revisions = (
        db.query(CareStateRevision)
        .filter(CareStateRevision.person_id == person_id)
        .order_by(CareStateRevision.changed_at.desc(), CareStateRevision.id.asc())
        .limit(bounded_limit + 1)
        .all()
    )
    revision_truncated = len(revisions) > bounded_limit
    revisions = revisions[:bounded_limit]
    latest_revision_by_target: dict[str, Any] = {}
    for revision in revisions:
        if str(revision.target_type).casefold() in {"care_assertions", "care_assertion"}:
            latest_revision_by_target.setdefault(str(revision.target_id), revision)
    assertion_revision_ids = {
        str(row.target_id) for row in revisions
        if str(row.target_type).casefold() in {"care_assertions", "care_assertion"}
    }
    active_assertion_ids = {str(row.id) for row in active_assertions}
    assertions_without_revision = sorted(active_assertion_ids - assertion_revision_ids)

    same_person_dependency_claims = {
        str(row.id): row for row in dependency_claim_rows
        if str(row.person_id) == person_id
    }
    dependency_statuses = {
        claim_id: str(row.assertion_status or "")
        for claim_id, row in same_person_dependency_claims.items()
    }
    # Invalid cross-person edges are counted as integrity failures but are
    # excluded from dependency reasoning. Foreign claims must never influence
    # this person's currentness assessment.
    dependency_edge_data = [{
        "claim_id": str(edge.claim_id),
        "depends_on_claim_id": str(edge.depends_on_claim_id),
        "dependency_type": str(edge.dependency_type or ""),
    } for edge in dependencies
      if dependency_owner.get(str(edge.claim_id)) == person_id
      and dependency_owner.get(str(edge.depends_on_claim_id)) == person_id]
    # Reuse canonical LCR semantics for lifecycle blockers. This catches
    # transitive invalidation from rejected/withdrawn/replaced source claims.
    from app.services.lcr_context import _claim_dependency_blockers
    dependency_blockers = _claim_dependency_blockers(
        dependency_statuses, dependency_edge_data
    )

    required_dependency_edges: list[tuple[str, str]] = []
    support_sources_by_dependent: dict[str, set[str]] = {}
    temporally_stale_support_sources_by_dependent: dict[str, set[str]] = {}
    temporally_stale_claim_ids: set[str] = set()
    terminal_claim_ids = {
        claim_id for claim_id, status in dependency_statuses.items()
        if status.casefold() in _TERMINAL_ASSERTION_STATES
    }
    for edge in dependencies:
        dependent_id = str(edge.claim_id)
        upstream_id = str(edge.depends_on_claim_id)
        if dependency_owner.get(dependent_id) != person_id or dependency_owner.get(upstream_id) != person_id:
            continue
        relationship = str(edge.dependency_type or "").casefold()
        if relationship in {"derived_from", "requires"}:
            required_dependency_edges.append((dependent_id, upstream_id))
            dependent = dependency_claim_by_id.get(dependent_id)
            upstream = dependency_claim_by_id.get(upstream_id)
            if dependent is None or upstream is None:
                continue
            upstream_revision = latest_revision_by_target.get(upstream_id)
            dependent_revision = latest_revision_by_target.get(dependent_id)
            upstream_changed = _utc(
                upstream_revision.changed_at if upstream_revision else upstream.recorded_at
            )
            dependent_changed = _utc(
                dependent_revision.changed_at if dependent_revision else dependent.recorded_at
            )
            if (
                upstream_changed is not None
                and dependent_changed is not None
                and upstream_changed > dependent_changed
            ):
                temporally_stale_claim_ids.add(dependent_id)
        elif relationship == "supports":
            support_sources_by_dependent.setdefault(dependent_id, set()).add(upstream_id)
            dependent = dependency_claim_by_id.get(dependent_id)
            upstream = dependency_claim_by_id.get(upstream_id)
            if dependent is None or upstream is None:
                continue
            upstream_revision = latest_revision_by_target.get(upstream_id)
            dependent_revision = latest_revision_by_target.get(dependent_id)
            upstream_changed = _utc(
                upstream_revision.changed_at if upstream_revision else upstream.recorded_at
            )
            dependent_changed = _utc(
                dependent_revision.changed_at if dependent_revision else dependent.recorded_at
            )
            if (
                upstream_changed is not None
                and dependent_changed is not None
                and upstream_changed > dependent_changed
            ):
                temporally_stale_support_sources_by_dependent.setdefault(
                    dependent_id, set()
                ).add(upstream_id)

    # Propagate temporal staleness through the dependency graph to a fixed
    # point. A downstream conclusion depending on a stale intermediate claim
    # is stale too, even when that intermediate claim's row was not rewritten.
    # "supports" remains alternative support: one current source is sufficient.
    stale_dependency_sources = set(terminal_claim_ids) | set(dependency_blockers) | set(temporally_stale_claim_ids)
    changed = True
    while changed:
        changed = False
        for dependent_id, upstream_id in required_dependency_edges:
            if upstream_id in stale_dependency_sources and dependent_id not in stale_dependency_sources:
                stale_dependency_sources.add(dependent_id)
                temporally_stale_claim_ids.add(dependent_id)
                changed = True
        for dependent_id, source_ids in support_sources_by_dependent.items():
            stale_for_this_dependent = (
                stale_dependency_sources
                | temporally_stale_support_sources_by_dependent.get(dependent_id, set())
            )
            if (
                source_ids
                and source_ids.issubset(stale_for_this_dependent)
                and dependent_id not in stale_dependency_sources
            ):
                stale_dependency_sources.add(dependent_id)
                temporally_stale_claim_ids.add(dependent_id)
                changed = True

    dependency_reassessment_ids = {
        claim_id for claim_id in (set(dependency_blockers) | temporally_stale_claim_ids)
        if dependency_statuses.get(claim_id, "").casefold() not in _TERMINAL_ASSERTION_STATES
    }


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
    late_recorded_events = _count(
        db.query(func.count(CareEvent.id)).filter(
            CareEvent.person_id == person_id,
            CareEvent.occurred_at.is_not(None),
            CareEvent.recorded_at.is_not(None),
            CareEvent.occurred_at < CareEvent.recorded_at,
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
            CareContinuityExecutionReceipt.status.in_(sorted(_INCOMPLETE_EXECUTION_STATUSES)),
        )
    )

    evidence_references_by_family = {
        "assertions": referenced_evidence_ids,
        "claim_assessments": claim_assessment_evidence_ids,
        "care_event_evidence": {
            str(value) for row in care_event_inventory
            for value in (row.evidence_ids or []) if value
        },
        "source_relationships": {
            str(value)
            for row in source_relationships
            for value in (row.source_evidence_id, row.related_evidence_id)
            if value
        },
        "conflicts": {
            str(value) for row in conflicts for value in (row.evidence_ids or []) if value
        },
        "information_gaps": {
            str(value) for row in gaps for value in (row.evidence_ids or []) if value
        },
        "open_questions": {
            str(value) for row in open_questions for value in (row.evidence_ids or []) if value
        },
        "observations": {
            str(row.evidence_id) for row in observations if row.evidence_id
        },
        "freshness_assessments": {
            str(row.evidence_id) for row in freshness if row.evidence_id
        },
        "completeness_assessments": {
            str(value) for row in completeness for value in (row.evidence_ids or []) if value
        },
        "evidence_reviews": {
            str(row.evidence_id) for row in evidence_reviews if row.evidence_id
        },
        "care_state_revisions": {
            str(value) for row in revisions for value in (row.evidence_ids or []) if value
        },
    }
    all_evidence_references = set().union(*evidence_references_by_family.values())
    all_valid_person_evidence = set()
    if all_evidence_references:
        all_valid_person_evidence = {
            str(row[0]) for row in db.query(Evidence.id).filter(
                Evidence.person_id == person_id,
                Evidence.id.in_(list(all_evidence_references)),
            ).all()
        }
    invalid_evidence_references_by_family = {
        family: len(references - all_valid_person_evidence)
        for family, references in evidence_references_by_family.items()
    }
    invalid_evidence_reference_total = sum(invalid_evidence_references_by_family.values())

    # A source relationship is usable only when both evidence endpoints and
    # the reviewer resolve inside this same person's care record. A row's
    # person_id alone is not sufficient to trust its declared independence.
    relationship_reviewer_ids = {
        str(row.reviewed_by_caregiver_id)
        for row in source_relationships if row.reviewed_by_caregiver_id
    }
    valid_relationship_reviewer_ids = {
        str(row[0]) for row in db.query(Caregiver.id).filter(
            Caregiver.person_id == person_id,
            Caregiver.id.in_(list(relationship_reviewer_ids or {"__none__"})),
        ).all()
    }
    claim_assessment_claim_ids = {
        str(row.claim_id) for row in claim_assessments if row.claim_id
    }
    valid_claim_assessment_claim_ids = {
        str(row[0]) for row in db.query(CareAssertion.id).filter(
            CareAssertion.person_id == person_id,
            CareAssertion.id.in_(list(claim_assessment_claim_ids or {"__none__"})),
        ).all()
    }
    claim_assessment_reviewer_ids = {
        str(row.reviewed_by_caregiver_id)
        for row in claim_assessments if row.reviewed_by_caregiver_id
    }
    valid_claim_assessment_reviewer_ids = {
        str(row[0]) for row in db.query(Caregiver.id).filter(
            Caregiver.person_id == person_id,
            Caregiver.id.in_(list(claim_assessment_reviewer_ids or {"__none__"})),
        ).all()
    }
    invalid_claim_assessment_claims = sum(
        1 for row in claim_assessments
        if str(row.claim_id) not in valid_claim_assessment_claim_ids
    )
    invalid_claim_assessment_reviewers = sum(
        1 for row in claim_assessments
        if not row.reviewed_by_caregiver_id
        or str(row.reviewed_by_caregiver_id) not in valid_claim_assessment_reviewer_ids
    )
    invalid_source_relationship_ids = [
        str(row.id) for row in source_relationships
        if str(row.source_evidence_id) not in all_valid_person_evidence
        or str(row.related_evidence_id) not in all_valid_person_evidence
        or not row.reviewed_by_caregiver_id
        or str(row.reviewed_by_caregiver_id) not in valid_relationship_reviewer_ids
    ]
    valid_source_relationships = [
        row for row in source_relationships
        if str(row.source_evidence_id) in all_valid_person_evidence
        and str(row.related_evidence_id) in all_valid_person_evidence
        and row.reviewed_by_caregiver_id
        and str(row.reviewed_by_caregiver_id) in valid_relationship_reviewer_ids
    ]
    independence_statuses = Counter(
        str(row.source_independence_status or "unclassified").casefold()
        for row in valid_source_relationships
    )
    unassessed_independence = sum(
        count for state, count in independence_statuses.items()
        if state not in {"independent", "dependent", "not_independent", "same_origin", "unknown"}
    ) + independence_statuses.get("unknown", 0)

    # Do not let a review or freshness/completeness assessment attached to
    # another person's evidence contribute to this person's integrity picture.
    for key in list(latest_reviews):
        if key[0] not in all_valid_person_evidence:
            del latest_reviews[key]
    review_outcomes_by_type = {}
    for row in latest_reviews.values():
        review_outcomes_by_type.setdefault(str(row.review_type), {})
        outcome = str(row.outcome or "unclassified").casefold()
        review_outcomes_by_type[str(row.review_type)][outcome] = (
            review_outcomes_by_type[str(row.review_type)].get(outcome, 0) + 1
        )
    reviewed_evidence_ids = {key[0] for key in latest_reviews}
    evidence_without_any_review = len(evidence_inventory_ids - reviewed_evidence_ids)
    latest_reviews_needing_attention = sum(
        1 for row in latest_reviews.values()
        if str(row.outcome or "unclassified").casefold()
        in attention_review_outcomes.get(str(row.review_type), set())
    )

    for key in list(latest_freshness):
        if key[0] not in all_valid_person_evidence:
            del latest_freshness[key]
    freshness_counts = Counter(
        str(row.freshness_status or "unclassified") for row in latest_freshness.values()
    )

    for key, row in list(latest_completeness.items()):
        if any(str(value) not in all_valid_person_evidence for value in (row.evidence_ids or [])):
            del latest_completeness[key]
    completeness_status_counts = Counter(
        str(row.assessment_status or "unclassified").casefold()
        for row in latest_completeness.values()
    )
    semantic_sufficiency_counts = Counter(
        str(row.semantic_sufficiency or "unclassified").casefold()
        for row in latest_completeness.values()
    )
    incomplete_completeness_assessments = sum(
        count for status, count in completeness_status_counts.items()
        if status in {"partial", "missing", "undetermined", "unclassified"}
    )

    warnings = []
    if assertions_without_source_anchor or missing_evidence_references:
        warnings.append("Some active assertions lack a declared source anchor or contain an unresolved evidence reference.")
    if evidence_without_reporter:
        warnings.append("Some evidence has no explicit reporter/author attribution; uploader identity is not treated as reporter identity.")
    if latest_reviews_needing_attention:
        warnings.append("Latest evidence reviews contain contested, unverified, insufficient, or undetermined outcomes.")
    if observed_without_observer_or_method or observed_without_method:
        warnings.append("Some observations marked direct-observed lack an explicit observer or observation method.")
    if dependency_reassessment_ids:
        warnings.append("Some dependent claims may require reassessment after an upstream correction, withdrawal, or later revision.")
    if active_conflicts:
        warnings.append("Conflicting information remains unresolved or only partly resolved.")
    if open_gaps:
        warnings.append("The record contains open or partly resolved information gaps.")
    if unresolved_questions:
        warnings.append("The record contains open or unclassified questions that may represent unresolved information needs.")
    if incomplete_completeness_assessments:
        warnings.append("One or more purpose-specific evidence completeness assessments are partial, missing, or undetermined.")
    if invalid_dependency_edges:
        warnings.append("One or more claim dependency edges do not resolve inside this person's record.")
    if invalid_source_relationship_ids:
        warnings.append("One or more source relationships have an evidence endpoint or reviewer outside this person's care record; those relationships are excluded from independence assessment.")
    if invalid_claim_assessment_claims or invalid_claim_assessment_reviewers:
        warnings.append("One or more claim assessments have an unresolved or cross-person claim/reviewer reference.")
    if (
        invalid_evidence_reference_total
        or invalid_assertion_source_event_ids
        or invalid_assertion_source_conversation_ids
        or invalid_assertion_source_message_ids
        or invalid_assertion_source_proposal_ids
        or invalid_assertion_creator_ids
    ):
        warnings.append("One or more assertion source or actor references are missing or belong to another care record.")
    if unassessed_independence:
        warnings.append("Some recorded source relationships have unknown or unclassified independence; they must not be counted as independent corroboration.")
    if exact_content_duplicate_candidates:
        warnings.append("Exact source-text duplicates were found; identical wording does not establish common origin or independent corroboration.")
    if pending_receipts:
        warnings.append("One or more care-continuity executions are pending, failed, blocked, or awaiting review.")
    if assertions_without_revision:
        warnings.append("Some active assertions have no matching care-state revision in the available revision history.")
    if corrections_needing_attention:
        warnings.append("Some corrections are queued, processing, failed, or have legacy-unverified application status.")
    if any((
        truncated, claim_assessments_truncated, conflict_truncated, gap_truncated,
        dependency_truncated, relationship_truncated, revision_truncated,
        evidence_inventory_truncated, care_event_inventory_truncated,
        observations_truncated, freshness_truncated, open_questions_truncated,
        completeness_truncated, corrections_truncated, reviews_truncated,
    )):
        warnings.append("One or more integrity collections reached the requested bound; counts are incomplete.")

    return {
        "policy_version": POLICY_VERSION,
        "person_id": person_id,
        "assessed_at": reference.isoformat(),
        "assessment_kind": "read_only_integrity_overview",
        "status": "attention_required" if warnings else "no_detected_blocker_with_partial_coverage",
        "is_clinical_assessment": False,
        "trust_score": None,
        "coverage": {
            "bounded_limit": bounded_limit,
            "truncated": any((
                truncated, claim_assessments_truncated, conflict_truncated,
                gap_truncated, dependency_truncated, relationship_truncated,
                revision_truncated, evidence_inventory_truncated,
                care_event_inventory_truncated, observations_truncated,
                freshness_truncated, open_questions_truncated,
                completeness_truncated, corrections_truncated, reviews_truncated,
            )),
            "revision_tables_declared_tracked": len(TRACKED_TABLES),
            "revision_rows_examined": len(revisions),
            "active_assertions_without_revision": len(assertions_without_revision),
            "historical_reconstruction": "partial_revision_history_only",
        },
        "source_attribution": {
            "evidence_examined": len(evidence_inventory),
            "evidence_without_explicit_reporter": evidence_without_explicit_reporter,
            "interpretation_limit": "Uploader identity is not substituted for the person who reported, authored, observed, or collected the information.",
        },
        "evidence_reviews": {
            "latest_reviews_by_evidence_and_type": len(latest_reviews),
            "latest_outcomes_by_review_type": review_outcomes_by_type,
            "latest_reviews_needing_attention": latest_reviews_needing_attention,
            "evidence_without_any_review_in_bounded_inventory": evidence_without_any_review,
            "reviews_truncated": reviews_truncated,
            "interpretation_limit": "A review outcome is purpose-specific and does not automatically verify the underlying medical assertion.",
        },
        "evidence_reference_integrity": {
            "references_by_source_family": {
                family: len(values) for family, values in evidence_references_by_family.items()
            },
            "unresolvable_references_by_source_family": invalid_evidence_references_by_family,
            "unresolvable_reference_total_across_families": invalid_evidence_reference_total,
            "assertion_source_references": {
                "event": {
                    "examined": len(assertion_source_event_ids),
                    "unresolvable": len(invalid_assertion_source_event_ids),
                },
                "conversation": {
                    "examined": len(assertion_source_conversation_ids),
                    "unresolvable": len(invalid_assertion_source_conversation_ids),
                },
                "message": {
                    "examined": len(assertion_source_message_ids),
                    "unresolvable": len(invalid_assertion_source_message_ids),
                },
                "proposal": {
                    "examined": len(assertion_source_proposal_ids),
                    "unresolvable": len(invalid_assertion_source_proposal_ids),
                },
                "creator_caregiver": {
                    "examined": len(assertion_creator_ids),
                    "unresolvable": len(invalid_assertion_creator_ids),
                },
            },
            "interpretation_limit": "Unresolvable means the source or actor ID does not resolve inside this person's record; the overview does not disclose whether a foreign record exists.",
        },
        "claim_assessments": {
            "examined": len(claim_assessments),
            "truncated": claim_assessments_truncated,
            "unresolvable_or_cross_person_claim_references": invalid_claim_assessment_claims,
            "unresolvable_or_cross_person_reviewer_references": invalid_claim_assessment_reviewers,
            "evidence_references": len(claim_assessment_evidence_ids),
            "interpretation_limit": "A claim assessment is not treated as proof of claim truth; every linked evidence item and reviewer must resolve inside this person's care record.",
        },
        "assertions": {
            "examined": len(assertions),
            "active_examined": len(active_assertions),
            "epistemic_state_counts": dict(epistemic),
            "lifecycle_status_counts": dict(lifecycle),
            "active_unverified_or_nonfactual_states": active_unverified_reports,
            "active_without_source_anchor": assertions_without_source_anchor,
            "missing_or_cross_person_evidence_references": len(missing_evidence_references),
            "unresolvable_evidence_reference_count": len(missing_evidence_references),
        },
        "conflicts": {
            "examined": len(conflicts),
            "active_unresolved_or_partial": len(active_conflicts),
            "details_truncated": len(active_conflicts) > 100,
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
        "open_questions": {
            "examined": len(open_questions),
            "status_counts": dict(question_status_counts),
            "unresolved_or_unclassified": len(unresolved_questions),
            "truncated": open_questions_truncated,
        },
        "completeness": {
            "latest_assessments_by_subject_policy": len(latest_completeness),
            "latest_status_counts": dict(completeness_status_counts),
            "semantic_sufficiency_counts": dict(semantic_sufficiency_counts),
            "partial_missing_or_undetermined": incomplete_completeness_assessments,
            "assessments_truncated": completeness_truncated,
            "interpretation_limit": "Completeness assessments measure the declared purpose-specific linked-field checklist only; semantic sufficiency remains separately classified and is not inferred.",
        },
        "observations": {
            "examined": len(observations),
            "direct_observations_without_observer": observed_without_observer_or_method,
            "direct_observations_without_method": observed_without_method,
            "late_recorded_after_event": late_recorded_observations,
        },
        "dependencies": {
            "examined": len(dependencies),
            "invalid_or_cross_person_edges": len(invalid_dependency_edges),
            "invalid_edge_ids": invalid_dependency_edges[:100],
            "dependent_claims_potentially_requiring_reassessment": len(dependency_reassessment_ids),
            "potentially_stale_dependent_claim_ids": sorted(dependency_reassessment_ids)[:100],
            "interpretation_limit": "A dependency edge identifies a relationship, not proof that downstream recomputation occurred. Potentially affected claims are surfaced conservatively.",
        },
        "exact_content_duplicate_candidates": {
            "candidate_groups": len(exact_content_duplicate_candidates),
            "evidence_inventory_truncated": evidence_inventory_truncated,
            "items": exact_content_duplicate_candidates[:100],
            "details_truncated": len(exact_content_duplicate_candidates) > 100,
            "interpretation_limit": "Exact source-text equality is a duplicate-content signal only. It does not prove shared origin, copying, independent witnessing, or claim truth. A truncated inventory cannot establish that no additional duplicate candidates exist.",
        },
        "source_independence": {
            "relationships_examined": len(source_relationships),
            "valid_same_person_relationships": len(valid_source_relationships),
            "invalid_or_cross_person_relationships": len(invalid_source_relationship_ids),
            "invalid_relationship_ids": invalid_source_relationship_ids[:100],
            "status_counts": dict(independence_statuses),
            "unassessed_or_unclassified": unassessed_independence,
            "interpretation_limit": "A recorded relationship is not proof of independent corroboration; unlinked sources have not been evaluated by this count.",
        },
        "freshness": {
            "latest_assessments_by_evidence_policy": len(latest_freshness),
            "assessments_truncated": freshness_truncated,
            "latest_status_counts": dict(freshness_counts),
            "policy_limit": "Freshness is reported only where an explicit policy assessment exists. No global age threshold is inferred.",
        },
        "temporal_integrity": {
            "evidence_with_nonexact_or_legacy_precision": evidence_time_unknown,
            "care_events_with_nonexact_or_legacy_precision": event_time_unknown,
            "observations_with_nonexact_or_legacy_precision": observation_time_unknown,
            "late_recorded_evidence_after_event": late_recorded_evidence,
            "late_recorded_care_events_after_event": late_recorded_events,
            "late_recorded_assertions_after_observation": late_recorded_assertions,
            "late_recorded_observations_after_event": late_recorded_observations,
            "interpretation_limit": "Counts identify non-exact, approximate, date-only, unknown, or legacy precision; they do not prove that exact timestamps are accurate. Recording delay compares the event clock with the best available report/record clock and does not infer when a caregiver first knew the information.",
        },
        "corrections": {
            "examined": len(corrections),
            "processing_status_counts": dict(correction_status_counts),
            "queued_processing_failed_or_legacy_unverified": corrections_needing_attention,
            "truncated": corrections_truncated,
            "interpretation_limit": "A saved correction is not assumed to have completed downstream reassessment; inspect its processing state and linked revision history.",
        },
        "care_events": {
            "examined": len(care_event_inventory),
            "evidence_references": sum(len(row.evidence_ids or []) for row in care_event_inventory),
            "truncated": care_event_inventory_truncated,
        },
        "reconciliation": {
            "incomplete_execution_receipts": pending_receipts,
        },
        "warnings": warnings,
        "limitations": [
            "This overview is bounded and read-only; it does not repair, resolve, verify, or promote any claim.",
            "Absence of a detected conflict or gap is not evidence that the record is complete.",
            "Semantic entailment and clinical truth cannot be established by foreign keys or source linkage.",
            "Historical reconstruction remains partial where source types or write paths do not emit revisions.",
            "Source independence is not inferred from duplicate text, repeated reports, or record count.",
            "A potentially stale dependent claim is flagged for review; this read-only endpoint does not invalidate or rewrite downstream artifacts.",
        ],
    }


def reconstruct_revision_backed_history_as_of(
    db: Any,
    person_id: str,
    as_of: datetime,
    *,
    limit: int = 1000,
) -> dict[str, Any]:
    """Reconstruct revision-backed target states on both sides of an as-of time.

    A target changed after the cutoff uses the first post-cutoff revision's
    before-state. A target with no later revision uses its latest pre-cutoff
    revision's after-state. Targets without revision history remain outside the
    result, so this is a broader historical projection, not a certified complete
    LCR snapshot.
    """
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must include a timezone offset")
    reference = as_of.astimezone(timezone.utc)
    bounded_limit = max(1, min(int(limit), MAX_ROWS))

    def latest_revision_per_target(*, before_cutoff: bool) -> list[Any]:
        timestamp_filter = (
            CareStateRevision.changed_at <= reference
            if before_cutoff else CareStateRevision.changed_at > reference
        )
        ordering = (
            (
                CareStateRevision.changed_at.desc(),
                CareStateRevision.revision_number.desc(),
                CareStateRevision.id.desc(),
            )
            if before_cutoff else (
                CareStateRevision.changed_at.asc(),
                CareStateRevision.revision_number.asc(),
                CareStateRevision.id.asc(),
            )
        )
        ranked = db.query(
            CareStateRevision.id.label("revision_id"),
            func.row_number().over(
                partition_by=(CareStateRevision.target_type, CareStateRevision.target_id),
                order_by=ordering,
            ).label("target_revision_rank"),
        ).filter(
            CareStateRevision.person_id == person_id,
            timestamp_filter,
        ).subquery()
        return (
            db.query(CareStateRevision)
            .join(ranked, CareStateRevision.id == ranked.c.revision_id)
            .filter(ranked.c.target_revision_rank == 1)
            .order_by(CareStateRevision.target_type.asc(), CareStateRevision.target_id.asc())
            .limit(bounded_limit + 1)
            .all()
        )

    prior_revisions = latest_revision_per_target(before_cutoff=True)
    post_revisions = latest_revision_per_target(before_cutoff=False)
    truncated = len(prior_revisions) > bounded_limit or len(post_revisions) > bounded_limit
    prior_revisions = prior_revisions[:bounded_limit]
    post_revisions = post_revisions[:bounded_limit]

    prior_by_target: dict[tuple[str, str], Any] = {}
    for row in prior_revisions:
        canonical_type = _REVISION_TARGET_ALIASES.get(str(row.target_type), str(row.target_type))
        key = (canonical_type, str(row.target_id))
        existing = prior_by_target.get(key)
        if existing is None or (
            row.changed_at, int(row.revision_number or 0), str(row.id)
        ) > (
            existing.changed_at, int(existing.revision_number or 0), str(existing.id)
        ):
            prior_by_target[key] = row

    first_post_by_target: dict[tuple[str, str], Any] = {}
    for row in post_revisions:
        canonical_type = _REVISION_TARGET_ALIASES.get(str(row.target_type), str(row.target_type))
        key = (canonical_type, str(row.target_id))
        existing = first_post_by_target.get(key)
        if existing is None or (
            row.changed_at, int(row.revision_number or 0), str(row.id)
        ) < (
            existing.changed_at, int(existing.revision_number or 0), str(existing.id)
        ):
            first_post_by_target[key] = row

    def revision_metadata(revision: Any) -> dict[str, Any]:
        return {
            "revision_id": str(revision.id),
            "revision_number": revision.revision_number,
            "change_kind": revision.change_kind,
            "changed_at": revision.changed_at.isoformat() if revision.changed_at else None,
            "changed_by_caregiver_id": revision.changed_by_caregiver_id,
        }

    def decode_state(raw_state: Any) -> dict[str, Any] | None:
        if isinstance(raw_state, str):
            try:
                raw_state = json.loads(raw_state)
            except (TypeError, ValueError):
                return None
        return raw_state if isinstance(raw_state, dict) else None

    reconstructed = []
    unavailable = []
    unsupported = []
    all_targets = sorted(set(prior_by_target) | set(first_post_by_target))
    for target_type, target_id in all_targets:
        canonical_target_type = target_type
        if canonical_target_type not in TRACKED_TABLES:
            unsupported.append({"target_type": canonical_target_type, "target_id": target_id})
            continue

        prior_revision = prior_by_target.get((canonical_target_type, target_id))
        first_post_revision = first_post_by_target.get((canonical_target_type, target_id))
        recorded_target_type = str(
            first_post_revision.target_type if first_post_revision is not None
            else prior_revision.target_type if prior_revision is not None
            else canonical_target_type
        )
        if first_post_revision is not None:
            if str(first_post_revision.change_kind).casefold() == "created":
                reconstructed.append({
                    "target_type": canonical_target_type,
                    "recorded_target_type": recorded_target_type,
                    "target_id": target_id,
                    "state_at_as_of": None,
                    "existence_at_as_of": "did_not_exist",
                    "evidence_ids": [],
                    "last_change_at_or_before_as_of": (
                        revision_metadata(prior_revision) if prior_revision is not None else None
                    ),
                    "first_change_after_as_of": revision_metadata(first_post_revision),
                })
                continue
            raw_state = decode_state(first_post_revision.before_state)
            if raw_state is None:
                unavailable.append({
                    "target_type": canonical_target_type,
                    "recorded_target_type": recorded_target_type,
                    "target_id": target_id,
                    "reason": "before_state_missing_or_unreadable",
                    "revision_id": str(first_post_revision.id),
                })
                continue
            reconstructed.append({
                "target_type": canonical_target_type,
                "recorded_target_type": recorded_target_type,
                "target_id": target_id,
                "state_at_as_of": raw_state,
                "existence_at_as_of": "existed",
                "evidence_ids": list(prior_revision.evidence_ids or []) if prior_revision is not None else [],
                "last_change_at_or_before_as_of": (
                    revision_metadata(prior_revision) if prior_revision is not None else None
                ),
                "first_change_after_as_of": revision_metadata(first_post_revision),
            })
            continue

        if prior_revision is None:
            continue
        if str(prior_revision.change_kind).casefold() == "deleted":
            reconstructed.append({
                "target_type": canonical_target_type,
                "recorded_target_type": recorded_target_type,
                "target_id": target_id,
                "state_at_as_of": None,
                "existence_at_as_of": "did_not_exist",
                "evidence_ids": [],
                "last_change_at_or_before_as_of": revision_metadata(prior_revision),
                "first_change_after_as_of": None,
            })
            continue
        raw_state = decode_state(prior_revision.after_state)
        if raw_state is None:
            unavailable.append({
                "target_type": canonical_target_type,
                "recorded_target_type": recorded_target_type,
                "target_id": target_id,
                "reason": "after_state_missing_or_unreadable",
                "revision_id": str(prior_revision.id),
            })
            continue
        reconstructed.append({
            "target_type": canonical_target_type,
            "recorded_target_type": recorded_target_type,
            "target_id": target_id,
            "state_at_as_of": raw_state,
            "existence_at_as_of": "existed",
            "evidence_ids": list(prior_revision.evidence_ids or []),
            "last_change_at_or_before_as_of": revision_metadata(prior_revision),
            "first_change_after_as_of": None,
        })

    candidate_evidence_ids = sorted({
        str(evidence_id)
        for item in reconstructed
        for evidence_id in (item.get("evidence_ids") or [])
        if isinstance(evidence_id, str) and evidence_id.strip()
    })
    authorized_evidence_ids: set[str] = set()
    if candidate_evidence_ids:
        authorized_evidence_ids = {
            str(row[0])
            for row in db.query(Evidence.id).filter(
                Evidence.person_id == person_id,
                Evidence.id.in_(candidate_evidence_ids),
            ).all()
        }
    for item in reconstructed:
        candidate_ids = [
            str(evidence_id)
            for evidence_id in (item.get("evidence_ids") or [])
            if isinstance(evidence_id, str) and evidence_id.strip()
        ]
        item["evidence_ids"] = [
            evidence_id for evidence_id in candidate_ids
            if evidence_id in authorized_evidence_ids
        ]
        item["evidence_link_validation"] = (
            "same_care_record_evidence_reference_verified"
            if candidate_ids and len(item["evidence_ids"]) == len(candidate_ids)
            else "some_source_references_unavailable_or_wrong_person"
            if candidate_ids else "no_evidence_reference_recorded"
        )

    return {
        "policy_version": "revision-backed-history-as-of.v2",
        "person_id": person_id,
        "as_of": reference.isoformat(),
        "as_of_basis": "recorded_change_time",
        "event_occurrence_time_is_not_used_as_knowledge_time": True,
        "status": "partial",
        "complete_historical_lcr_snapshot": False,
        "reconstruction_method": "latest_pre_as_of_revision_or_first_post_as_of_before_state_per_target",
        "coverage": {
            "prior_revision_targets_examined": len(prior_revisions),
            "post_as_of_revision_targets_examined": len(post_revisions),
            "revision_targets_examined": len(all_targets),
            "targets_reconstructed": len(reconstructed),
            "targets_unavailable": len(unavailable),
            "unsupported_target_types": len(unsupported),
            "targets_without_post_as_of_change": sum(
                1 for key in prior_by_target if key not in first_post_by_target
            ),
            "truncated": truncated,
            "tracked_table_types": len(TRACKED_TABLES),
            "unchanged_targets_included": True,
        },
        "reconstructed_targets": reconstructed,
        "unavailable_targets": unavailable,
        "unsupported_target_types": unsupported,
        "limitations": [
            "Targets with revision history at or before or after the requested time are represented; targets with no revision history are omitted.",
            "Targets without a post-as-of change use their latest prior after-state; targets changed later use the first later before-state.",
            "The cutoff is recorded change time, not event occurrence time. An event that happened earlier but was first recorded later was not yet available to the system at the cutoff.",
            "This remains a revision-backed projection, not a complete historical LCR snapshot, until every source type and write path has proven revision coverage.",
            "A missing or unreadable state is reported as unavailable and is never inferred from the current live row.",
            "The revision log preserves application-recorded state, not proof of what happened in the real world.",
        ],
    }

