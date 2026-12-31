"""Shared transaction-aware coordinator for persisted care-continuity workflows.

Workflow adapters retain their own source and review semantics. This coordinator
owns the common person/source validation and reconciliation boundary. It never
commits or rolls back: the API caller owns the surrounding transaction.
"""
from __future__ import annotations

import hashlib
import logging
import json
import uuid
from datetime import datetime, timezone
from typing import Any
from types import SimpleNamespace

from sqlalchemy import MetaData, Table, func, inspect, select, text, or_
from sqlalchemy.orm import Session

from app.models.care import CareEvent, Correction, Evidence, Person
from app.request_metrics import current_request_id
from app.models.action import Action
from app.models.change import Baseline, Change, Pattern, Situation
from app.models.capture_analysis import CaptureAnalysis
from app.models.time_location import CareTransition, DailyIntelligence
from app.models.significance import SignificanceAssessment
from app.models.open_loop import OpenLoopRecord, OpenLoopDependency, OpenLoopEvent
from app.models.open_loop_intelligence import OpenLoopIntelligence
from app.models.collaboration import ConversationMessage, ConversationSession
from app.models.care_continuity import (CareAssertion, CareContinuityExecutionReceipt, CareRecordRelationship, CareStateRevision, CareDependencyReassessment, EvidenceClaimAssessment, EvidenceClaimDependency, CareActionOutcome, EvidenceObservation, CareDeltaRun, EvidenceFreshnessAssessment, EvidenceCompletenessAssessment, EvidenceReviewRecord, EvidenceSourceRelationship)
from app.models.uncertainty import Contradiction, InformationGap, OpenQuestion, UncertaintyAssessment
from app.services.care_dependency_reassessment_lifecycle import reviewed_reassessment_ancestor_ids
from app.models.appointment_workspace import AppointmentWorkspaceRecord, AppointmentWorkspaceRevision
from app.models.privacy_delivery import HandoffDraft, HandoffDraftRevision, HandoffRecord
from app.services.care_record_dependency_impact import build_typed_record_dependency_impact
from app.services.semantic_relationship_evaluation import evaluate_semantic_relationship_candidates
logger = logging.getLogger(__name__)
MAX_CARE_DEPENDENCY_REASSESSMENTS_FOR_FRESHNESS = 50000


from app.services.change_intelligence_reconciliation import (
    reconcile_person_change_intelligence,
)


_DEPENDENCY_TARGET_TABLES = {
    "care_event": "care_events",
    "baseline": "baselines",
    "evidence_observation": "evidence_observations",
    "care_delta_run": "care_delta_runs",
    "document_extraction": "capture_analyses",
    "evidence_source_relationship": "evidence_source_relationships",
    "evidence_freshness_assessment": "evidence_freshness_assessments",
    "evidence_completeness_assessment": "evidence_completeness_assessments",
    "care_assertion": "care_assertions",
    "claim": "care_assertions",
    "appointment": "appointments",
    "registered_action": "actions",
    "claim_assessment": "evidence_claim_assessments",
    "evidence_claim_assessment": "evidence_claim_assessments",
    "care_transition": "care_transitions",
    "daily_intelligence": "daily_intelligence",
    "significance_assessment": "significance_assessments",
    "open_loop_record": "open_loop_records",
    "open_loop_intelligence": "open_loop_intelligence",
    "actions": "actions",
    "change": "changes",
    "pattern": "patterns",
    "situation": "situations",
    "contradiction": "contradictions",
    "uncertainty_assessment": "uncertainty_assessments",
    "information_gap": "information_gaps",
    "open_question": "open_questions",
    "action": "actions",
    "appointment_workspace_record": "appointment_workspace_records",
    "appointment_workspace_revision": "appointment_workspace_revisions",
    "handoff_draft": "handoff_drafts",
    "handoff_draft_revision": "handoff_draft_revisions",
    "handoff_record": "handoff_records",
    "care_decision": "care_decisions",
    "decision_outcome": "decision_outcomes",
    "care_action": "actions",
    "care_action_outcome": "care_action_outcomes",
    "caregiver_handoff": "caregiver_handoffs",
    "care_summary": "daily_intelligence",
    "care_fact": "care_facts",
    "care_decision_outcome": "decision_outcomes",
    "care_timeline_entry": "care_timeline_entries",
    "care_uncertainty": "care_uncertainties",
    "care_uncertainty_assessment": "uncertainty_assessments",
    "insight": "insights",
    "assessment": "evidence_claim_assessments",
    "evidence": "evidence",
    "contradiction_resolution_event": "contradiction_resolution_events",
    "caregiver_profile": "caregiver_profiles",
    "caregiver_role": "caregiver_roles",
    "caregiver_responsibility": "caregiver_responsibilities",
    "caregiver_context": "caregiver_contexts",
    "caregiver_activity": "caregiver_activities",
    "caregiver_observation": "caregiver_observations",
    "caregiver_perspective": "caregiver_perspectives",
    "care_network_relationship": "care_network_relationships",
    "responsibility_gap": "responsibility_gaps",
    "perspective_conflict": "perspective_conflicts",
    "duplicate_action": "duplicate_actions",
    "evidence_review_record": "evidence_review_records",
    "evidence_completeness_policy": "evidence_completeness_policies",
    "evidence_freshness_policy": "evidence_freshness_policies",
}


_HANDOFF_SOURCE_TABLE_TYPES = {
    "care_events": "care_event",
    "baselines": "baseline",
    "care_assertions": "care_assertion",
    "evidence": "evidence",
    "capture_analyses": "document_extraction",
    "appointments": "appointment",
    "appointment_workspace_records": "appointment_workspace_record",
    "caregiver_handoffs": "caregiver_handoff",
    "actions": "action",
    "changes": "change",
    "patterns": "pattern",
    "situations": "situation",
    "contradictions": "contradiction",
    "information_gaps": "information_gap",
    "open_questions": "open_question",
    "significance_assessments": "significance_assessment",
    "daily_intelligence": "daily_intelligence",
    "care_facts": "care_fact",
    "care_timeline_entries": "care_timeline_entry",
    "care_uncertainties": "care_uncertainty",
    "insights": "insight",
    "care_decisions": "care_decision",
    "decision_outcomes": "decision_outcome",
    "open_loop_records": "open_loop_record",
    "open_loop_intelligence": "open_loop_intelligence",
    "care_action_outcomes": "care_action_outcome",
    "evidence_claim_assessments": "evidence_claim_assessment",
    "contradiction_resolution_events": "contradiction_resolution_event",
    "uncertainty_assessments": "uncertainty_assessment",
    "care_transitions": "care_transition",
    "caregiver_profiles": "caregiver_profile",
    "caregiver_roles": "caregiver_role",
    "caregiver_responsibilities": "caregiver_responsibility",
    "caregiver_contexts": "caregiver_context",
    "caregiver_activities": "caregiver_activity",
    "caregiver_observations": "caregiver_observation",
    "caregiver_perspectives": "caregiver_perspective",
    "care_network_relationships": "care_network_relationship",
    "responsibility_gaps": "responsibility_gap",
    "perspective_conflicts": "perspective_conflict",
    "duplicate_actions": "duplicate_action",
    "evidence_freshness_assessments": "evidence_freshness_assessment",
    "evidence_review_records": "evidence_review_record",
    "evidence_completeness_policies": "evidence_completeness_policy",
    "evidence_completeness_assessments": "evidence_completeness_assessment",
    "evidence_freshness_policies": "evidence_freshness_policy",
}


def _decision_outcome_dependency_edges(outcome_rows: list[Any]) -> list[Any]:
    """Build decision-outcome lineage without requiring newer optional columns."""
    edges: list[Any] = []
    for outcome in outcome_rows:
        outcome_id = str(outcome.get("id") or "").strip()
        decision_id = str(outcome.get("decision_id") or "").strip()
        if not outcome_id or not decision_id:
            continue
        edges.append(SimpleNamespace(
            id=f"decision-outcome:{outcome_id}",
            source_type="decision_outcome", source_id=outcome_id,
            relationship_type="informed_by",
            target_type="care_decision", target_id=decision_id,
        ))
        for event_id in (outcome.get("source_event_ids") or []):
            if isinstance(event_id, str) and event_id.strip():
                edges.append(SimpleNamespace(
                    id=f"decision-outcome-event:{outcome_id}:{event_id}",
                    source_type="decision_outcome", source_id=outcome_id,
                    relationship_type="informed_by",
                    target_type="care_event", target_id=event_id.strip(),
                ))
        for evidence_id in (outcome.get("evidence_ids") or []):
            if isinstance(evidence_id, str) and evidence_id.strip():
                edges.append(SimpleNamespace(
                    id=f"decision-outcome-evidence:{outcome_id}:{evidence_id}",
                    source_type="decision_outcome", source_id=outcome_id,
                    relationship_type="uses_as_evidence",
                    target_type="evidence", target_id=evidence_id.strip(),
                ))
    return edges


def _handoff_snapshot_dependency_edges(
    snapshot: Any,
    *,
    dependent_type: str,
    dependent_id: str,
    edge_prefix: str,
) -> tuple[list[Any], bool]:
    """Translate immutable handoff source snapshots into explicit dependency edges.

    A missing or unknown source reference makes the scan incomplete. Silently
    ignoring an unrecognized source table would let a corrected source leave a
    saved handoff looking current.
    """
    if not isinstance(snapshot, dict):
        return [], True
    records = snapshot.get("source_records")
    if not isinstance(records, list):
        # Legacy or malformed snapshots without an explicit source list cannot
        # establish that no sources were used. Treat them as incomplete.
        return [], True
    edges: list[Any] = []
    incomplete = False
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            incomplete = True
            continue
        source_table = str(record.get("source_table") or "").strip()
        source_id = str(record.get("source_id") or "").strip()
        source_type = _HANDOFF_SOURCE_TABLE_TYPES.get(source_table)
        if not source_table or not source_id or not source_type:
            incomplete = True
            continue
        edges.append(SimpleNamespace(
            id=f"{edge_prefix}:{dependent_id}:{index}:{source_table}:{source_id}",
            source_type=dependent_type,
            source_id=str(dependent_id),
            relationship_type="prepared_from",
            target_type=source_type,
            target_id=source_id,
        ))
    omitted = snapshot.get("omitted_source_references")
    omitted_count = snapshot.get(
        "omitted_source_count",
        snapshot.get("source_records_omitted_count", snapshot.get("model_context_omitted_source_count", 0)),
    )
    if (isinstance(omitted, list) and omitted) or (
        isinstance(omitted_count, int) and not isinstance(omitted_count, bool) and omitted_count > 0
    ):
        incomplete = True
    if snapshot.get("retrieval_complete") is False:
        incomplete = True
    partial_sources = snapshot.get("partial_sources")
    if isinstance(partial_sources, list) and partial_sources:
        incomplete = True
    return edges, incomplete


def _workspace_payload_evidence_dependency_edges(
    *,
    source_type: str,
    source_id: str,
    payload: Any,
) -> tuple[list[Any], bool]:
    """Extract only evidence references declared by the validated workspace schema."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            return [], True
    if not isinstance(payload, dict):
        return [], True

    evidence_ids: set[str] = set()
    incomplete = False
    raw_attached = payload.get("attachedEvidenceIds", payload.get("attached_evidence_ids", []))
    if raw_attached is not None:
        if not isinstance(raw_attached, list):
            incomplete = True
        else:
            for value in raw_attached:
                if isinstance(value, str) and value.strip():
                    evidence_ids.add(value.strip())
                else:
                    incomplete = True

    interaction = payload.get("healthcareInteraction")
    if interaction is not None and not isinstance(interaction, dict):
        incomplete = True
    if isinstance(interaction, dict):
        source_document_id = interaction.get("source_document_id")
        if source_document_id is not None:
            if isinstance(source_document_id, str) and source_document_id.strip():
                evidence_ids.add(source_document_id.strip())
            else:
                incomplete = True
        for collection in ("recommendations", "investigations", "referrals", "discharge_instructions", "questions"):
            items = interaction.get(collection)
            if items is None:
                continue
            if not isinstance(items, list):
                incomplete = True
                continue
            for item in items:
                if not isinstance(item, dict):
                    incomplete = True
                    continue
                item_source_document_id = item.get("source_document_id")
                if item_source_document_id is not None:
                    if isinstance(item_source_document_id, str) and item_source_document_id.strip():
                        evidence_ids.add(item_source_document_id.strip())
                    else:
                        incomplete = True
                item_evidence_ids = item.get("evidence_ids")
                if item_evidence_ids is None:
                    continue
                if not isinstance(item_evidence_ids, list):
                    incomplete = True
                    continue
                for evidence_id in item_evidence_ids:
                    if isinstance(evidence_id, str) and evidence_id.strip():
                        evidence_ids.add(evidence_id.strip())
                    else:
                        incomplete = True

    edges = [
        SimpleNamespace(
            id=f"{source_type}-evidence:{source_id}:{evidence_id}",
            source_type=source_type,
            source_id=source_id,
            relationship_type="uses_as_evidence",
            target_type="evidence",
            target_id=evidence_id,
        )
        for evidence_id in sorted(evidence_ids)
    ]
    return edges, incomplete


def _appointment_workspace_revision_dependency_edges(
    revision: Any,
) -> tuple[list[Any], bool]:
    """Bind an immutable appointment-workspace revision to its parent and sources."""
    revision_id = str(getattr(revision, "id", "") or "").strip()
    record_id = str(getattr(revision, "record_id", "") or "").strip()
    if not revision_id or not record_id:
        return [], True
    parent_edge = SimpleNamespace(
        id=f"appointment-workspace-revision-parent:{revision_id}",
        source_type="appointment_workspace_revision",
        source_id=revision_id,
        relationship_type="derived_from",
        target_type="appointment_workspace_record",
        target_id=record_id,
    )
    source_edges, incomplete = _workspace_payload_evidence_dependency_edges(
        source_type="appointment_workspace_revision",
        source_id=revision_id,
        payload=getattr(revision, "payload", None),
    )
    return [parent_edge, *source_edges], incomplete


def _dependency_consumer_kind(record_type: str) -> str:
    value = str(record_type or "").casefold()
    if "appointment" in value:
        return "appointment"
    if "handoff" in value:
        return "handoff"
    if "action" in value:
        return "action"
    if "decision" in value:
        return "decision"
    if "assessment" in value or "claim" in value:
        return "assessment"
    if "summary" in value or "draft" in value or "intelligence" in value:
        return "summary"
    return "care_record"



def _evidence_source_relationship_dependency_edges(source_relationship: Any) -> list[Any]:
    """Declare that a reviewed lineage relationship depends on both evidence endpoints."""
    relationship_id = str(getattr(source_relationship, "id", "") or "").strip()
    if not relationship_id:
        return []
    edges = []
    for endpoint_label, evidence_id in (
        ("source", getattr(source_relationship, "source_evidence_id", None)),
        ("related", getattr(source_relationship, "related_evidence_id", None)),
    ):
        evidence_id = str(evidence_id or "").strip()
        if not evidence_id:
            continue
        edges.append(SimpleNamespace(
            id=f"source-lineage-{endpoint_label}:{relationship_id}:{evidence_id}",
            source_type="evidence_source_relationship",
            source_id=relationship_id,
            relationship_type="assesses",
            target_type="evidence",
            target_id=evidence_id,
        ))
    return edges


def _load_correction_dependency_edges(
    db: Session,
    *,
    person_id: str,
    limit: int = 10000,
) -> tuple[list[Any], bool]:
    """Load declared and source-schema dependencies without text-based inference."""
    bounded_limit = max(1, min(int(limit or 10000), 10000))
    relationship_rows = db.query(CareRecordRelationship).filter(
        CareRecordRelationship.person_id == person_id,
    ).order_by(
        CareRecordRelationship.created_at.asc(),
        CareRecordRelationship.id.asc(),
    ).limit(bounded_limit + 1).all()
    assertion_rows = db.query(CareAssertion).filter(
        CareAssertion.person_id == person_id,
    ).order_by(CareAssertion.recorded_at.asc(), CareAssertion.id.asc()).limit(bounded_limit + 1).all()
    claim_dependency_rows = db.query(EvidenceClaimDependency).filter(
        EvidenceClaimDependency.person_id == person_id,
    ).order_by(EvidenceClaimDependency.created_at.asc(), EvidenceClaimDependency.id.asc()).limit(bounded_limit + 1).all()
    claim_assessment_rows = db.query(EvidenceClaimAssessment).filter(
        EvidenceClaimAssessment.person_id == person_id,
    ).order_by(EvidenceClaimAssessment.created_at.asc(), EvidenceClaimAssessment.id.asc()).limit(bounded_limit + 1).all()
    event_rows = db.query(CareEvent).filter(
        CareEvent.person_id == person_id,
    ).order_by(CareEvent.recorded_at.asc(), CareEvent.id.asc()).limit(bounded_limit + 1).all()
    observation_rows = db.query(EvidenceObservation).filter(
        EvidenceObservation.person_id == person_id,
    ).order_by(EvidenceObservation.recorded_at.asc(), EvidenceObservation.id.asc()).limit(bounded_limit + 1).all()
    baseline_rows = db.query(Baseline).filter(
        Baseline.person_id == person_id,
    ).order_by(Baseline.created_at.asc(), Baseline.id.asc()).limit(bounded_limit + 1).all()
    change_rows = db.query(Change).filter(
        Change.person_id == person_id,
    ).order_by(Change.created_at.asc(), Change.id.asc()).limit(bounded_limit + 1).all()
    delta_run_rows = db.query(CareDeltaRun).filter(
        CareDeltaRun.person_id == person_id,
    ).order_by(CareDeltaRun.created_at.asc(), CareDeltaRun.id.asc()).limit(bounded_limit + 1).all()
    capture_analysis_rows = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.person_id == person_id,
    ).order_by(CaptureAnalysis.created_at.asc(), CaptureAnalysis.id.asc()).limit(bounded_limit + 1).all()
    freshness_assessment_rows = db.query(EvidenceFreshnessAssessment).filter(
        EvidenceFreshnessAssessment.person_id == person_id,
    ).order_by(EvidenceFreshnessAssessment.assessed_at.asc(), EvidenceFreshnessAssessment.id.asc()).limit(bounded_limit + 1).all()
    completeness_assessment_rows = db.query(EvidenceCompletenessAssessment).filter(
        EvidenceCompletenessAssessment.person_id == person_id,
    ).order_by(EvidenceCompletenessAssessment.assessed_at.asc(), EvidenceCompletenessAssessment.id.asc()).limit(bounded_limit + 1).all()
    evidence_review_rows = db.query(EvidenceReviewRecord).filter(
        EvidenceReviewRecord.person_id == person_id,
    ).order_by(EvidenceReviewRecord.created_at.asc(), EvidenceReviewRecord.id.asc()).limit(bounded_limit + 1).all()
    source_relationship_rows = db.query(EvidenceSourceRelationship).filter(
        EvidenceSourceRelationship.person_id == person_id,
    ).order_by(EvidenceSourceRelationship.created_at.asc(), EvidenceSourceRelationship.id.asc()).limit(bounded_limit + 1).all()
    pattern_rows = db.query(Pattern).filter(
        Pattern.person_id == person_id,
    ).order_by(Pattern.created_at.asc(), Pattern.id.asc()).limit(bounded_limit + 1).all()
    situation_rows = db.query(Situation).filter(
        Situation.person_id == person_id,
    ).order_by(Situation.created_at.asc(), Situation.id.asc()).limit(bounded_limit + 1).all()
    contradiction_rows = db.query(Contradiction).filter(
        Contradiction.person_id == person_id,
    ).order_by(Contradiction.created_at.asc(), Contradiction.id.asc()).limit(bounded_limit + 1).all()
    gap_rows = db.query(InformationGap).filter(
        InformationGap.person_id == person_id,
    ).order_by(InformationGap.created_at.asc(), InformationGap.id.asc()).limit(bounded_limit + 1).all()
    question_rows = db.query(OpenQuestion).filter(
        OpenQuestion.person_id == person_id,
    ).order_by(OpenQuestion.asked_at.asc(), OpenQuestion.id.asc()).limit(bounded_limit + 1).all()
    uncertainty_rows = db.query(UncertaintyAssessment).filter(
        UncertaintyAssessment.person_id == person_id,
    ).order_by(UncertaintyAssessment.assessed_at.asc(), UncertaintyAssessment.id.asc()).limit(bounded_limit + 1).all()
    action_rows = db.query(Action).filter(
        Action.person_id == person_id,
    ).order_by(Action.created_at.asc(), Action.id.asc()).limit(bounded_limit + 1).all()
    transition_rows = db.query(CareTransition).filter(
        CareTransition.person_id == person_id,
    ).order_by(CareTransition.created_at.asc(), CareTransition.id.asc()).limit(bounded_limit + 1).all()
    daily_intelligence_rows = db.query(DailyIntelligence).filter(
        DailyIntelligence.person_id == person_id,
    ).order_by(DailyIntelligence.generated_at.asc(), DailyIntelligence.id.asc()).limit(bounded_limit + 1).all()
    significance_rows = db.query(SignificanceAssessment).filter(
        SignificanceAssessment.person_id == person_id,
    ).order_by(SignificanceAssessment.created_at.asc(), SignificanceAssessment.id.asc()).limit(bounded_limit + 1).all()
    action_outcome_rows = db.query(CareActionOutcome).filter(
        CareActionOutcome.person_id == person_id,
    ).order_by(CareActionOutcome.created_at.asc(), CareActionOutcome.id.asc()).limit(bounded_limit + 1).all()
    open_loop_rows = db.query(OpenLoopRecord).filter(
        OpenLoopRecord.person_id == person_id,
    ).order_by(OpenLoopRecord.created_at.asc(), OpenLoopRecord.id.asc()).limit(bounded_limit + 1).all()
    open_loop_dependency_rows = db.query(OpenLoopDependency).filter(
        OpenLoopDependency.person_id == person_id,
        OpenLoopDependency.removed_at.is_(None),
    ).order_by(OpenLoopDependency.created_at.asc(), OpenLoopDependency.id.asc()).limit(bounded_limit + 1).all()
    open_loop_intelligence_rows = db.query(OpenLoopIntelligence).filter(
        OpenLoopIntelligence.person_id == person_id,
    ).order_by(OpenLoopIntelligence.created_at.asc(), OpenLoopIntelligence.id.asc()).limit(bounded_limit + 1).all()
    # Shared handoff summaries are immutable snapshots of the source records
    # used to prepare a family-to-provider handoff. Their lineage must participate
    # in correction invalidation even when no separate relationship row exists.
    handoff_record_rows = db.query(HandoffRecord).filter(
        HandoffRecord.person_id == person_id,
    ).order_by(HandoffRecord.created_at.asc(), HandoffRecord.id.asc()).limit(bounded_limit + 1).all()
    handoff_draft_rows = db.query(HandoffDraft).filter(
        HandoffDraft.person_id == person_id,
    ).order_by(HandoffDraft.created_at.asc(), HandoffDraft.id.asc()).limit(bounded_limit + 1).all()
    handoff_revision_rows = db.query(HandoffDraftRevision).filter(
        HandoffDraftRevision.person_id == person_id,
    ).order_by(HandoffDraftRevision.created_at.asc(), HandoffDraftRevision.id.asc()).limit(bounded_limit + 1).all()
    appointment_workspace_record_rows = db.query(AppointmentWorkspaceRecord).filter(
        AppointmentWorkspaceRecord.person_id == person_id,
    ).order_by(AppointmentWorkspaceRecord.updated_at.asc(), AppointmentWorkspaceRecord.id.asc()).limit(bounded_limit + 1).all()
    appointment_workspace_revision_rows = db.query(AppointmentWorkspaceRevision).filter(
        AppointmentWorkspaceRevision.person_id == person_id,
    ).order_by(AppointmentWorkspaceRevision.changed_at.asc(), AppointmentWorkspaceRevision.id.asc()).limit(bounded_limit + 1).all()

    # Canonical care facts are projections over evidence, but they are stored in
    # migration-owned tables rather than ORM models. Reflect their explicit
    # evidence links so evidence corrections/withdrawals invalidate the facts
    # that actually consume that source. Missing lineage schema is not treated
    # as an empty graph: it makes the impact scan incomplete and activates the
    # person-wide fail-closed barrier.
    care_fact_rows: list[Any] = []
    care_fact_evidence_rows: list[Any] = []
    # Preserve failures discovered while reflecting canonical fact lineage.
    truncated = False
    try:
        dependency_bind = db.get_bind()
        dependency_inspector = inspect(dependency_bind)
        if dependency_inspector.has_table("care_facts"):
            fact_metadata = MetaData()
            care_fact_table = Table("care_facts", fact_metadata, autoload_with=dependency_bind)
            if not {"id", "person_id"}.issubset(care_fact_table.c.keys()):
                truncated = True
            else:
                care_fact_rows = db.execute(
                    select(care_fact_table.c.id).where(
                        care_fact_table.c.person_id == person_id,
                    ).order_by(care_fact_table.c.id.asc()).limit(bounded_limit + 1)
                ).mappings().all()
                if len(care_fact_rows) > bounded_limit:
                    truncated = True
                if not dependency_inspector.has_table("care_fact_evidence"):
                    truncated = True
                else:
                    fact_link_table = Table(
                        "care_fact_evidence", fact_metadata, autoload_with=dependency_bind,
                    )
                    required_link_columns = {"person_id", "fact_id", "evidence_id"}
                    if not required_link_columns.issubset(fact_link_table.c.keys()):
                        truncated = True
                    else:
                        care_fact_evidence_rows = db.execute(
                            select(
                                fact_link_table.c.fact_id,
                                fact_link_table.c.evidence_id,
                            ).where(
                                fact_link_table.c.person_id == person_id,
                            ).order_by(
                                fact_link_table.c.fact_id.asc(),
                                fact_link_table.c.evidence_id.asc(),
                            ).limit(bounded_limit + 1)
                        ).mappings().all()
                        if len(care_fact_evidence_rows) > bounded_limit:
                            truncated = True
        elif dependency_inspector.has_table("care_fact_evidence"):
            # An orphaned link registry cannot be reconciled against its owner.
            truncated = True
    except Exception:
        logger.exception("Care-fact evidence dependency scan failed for person %s", person_id)
        truncated = True

    known_fact_ids = {str(row["id"]) for row in care_fact_rows[:bounded_limit]}
    for link in care_fact_evidence_rows[:bounded_limit]:
        fact_id = str(link.get("fact_id") or "").strip()
        evidence_id = str(link.get("evidence_id") or "").strip()
        if fact_id in known_fact_ids and evidence_id:
            edges.append(SimpleNamespace(
                id=f"care-fact-evidence:{fact_id}:{evidence_id}",
                source_type="care_fact",
                source_id=fact_id,
                relationship_type="uses_as_evidence",
                target_type="evidence",
                target_id=evidence_id,
            ))

    truncated = truncated or any(
        len(rows) > bounded_limit
        for rows in (
            relationship_rows, assertion_rows, claim_dependency_rows,
            claim_assessment_rows, event_rows, observation_rows, baseline_rows, change_rows, delta_run_rows, capture_analysis_rows, freshness_assessment_rows, completeness_assessment_rows, evidence_review_rows, source_relationship_rows, pattern_rows,
            situation_rows, contradiction_rows, gap_rows, question_rows,
            uncertainty_rows, action_rows, transition_rows,
            daily_intelligence_rows, significance_rows, action_outcome_rows,
            open_loop_rows, open_loop_dependency_rows, open_loop_intelligence_rows,
            handoff_record_rows, handoff_draft_rows, handoff_revision_rows,
            appointment_workspace_record_rows, appointment_workspace_revision_rows,
        )
    )
    legacy_decision_edges: list[Any] = []
    try:
        bind = db.get_bind()
        dialect_name = getattr(getattr(bind, "dialect", None), "name", None)
        if isinstance(dialect_name, str):
            metadata = MetaData()
            if inspect(bind).has_table("care_decisions"):
                decision_table = Table("care_decisions", metadata, autoload_with=bind)
                required = {"id", "person_id", "source_snapshot", "evidence_ids"}
                if required.issubset(decision_table.c.keys()):
                    decision_rows = db.execute(select(
                        decision_table.c.id,
                        decision_table.c.source_snapshot,
                        decision_table.c.evidence_ids,
                    ).where(
                        decision_table.c.person_id == person_id,
                        decision_table.c.decision_engine_version.is_not(None)
                        if "decision_engine_version" in decision_table.c else text("true"),
                    ).order_by(decision_table.c.id.asc()).limit(bounded_limit + 1)).mappings().all()
                    if len(decision_rows) > bounded_limit:
                        truncated = True
                    for decision in decision_rows[:bounded_limit]:
                        snapshot = decision.get("source_snapshot")
                        if isinstance(snapshot, str):
                            try:
                                snapshot = json.loads(snapshot)
                            except (TypeError, ValueError):
                                snapshot = {}
                        snapshot = snapshot if isinstance(snapshot, dict) else {}
                        source_type = str(snapshot.get("source_type") or "").strip()
                        source_id = str(snapshot.get("source_id") or "").strip()
                        if source_type in {
                            "care_event", "care_assertion", "evidence", "change",
                            "pattern", "situation", "open_question", "contradiction",
                            "information_gap",
                        } and source_id:
                            legacy_decision_edges.append(SimpleNamespace(
                                id=f"decision-source:{decision['id']}",
                                source_type="care_decision", source_id=str(decision["id"]),
                                relationship_type="informed_by",
                                target_type=source_type, target_id=source_id,
                            ))
                        for event_id in (snapshot.get("source_event_ids") or []):
                            if isinstance(event_id, str) and event_id.strip():
                                legacy_decision_edges.append(SimpleNamespace(
                                    id=f"decision-event:{decision['id']}:{event_id}",
                                    source_type="care_decision", source_id=str(decision["id"]),
                                    relationship_type="supports_decision",
                                    target_type="care_event", target_id=event_id.strip(),
                                ))
                        source_evidence_ids = (
                            decision.get("evidence_ids")
                            or snapshot.get("source_evidence_ids")
                            or []
                        )
                        for evidence_id in source_evidence_ids:
                            if isinstance(evidence_id, str) and evidence_id.strip():
                                legacy_decision_edges.append(SimpleNamespace(
                                    id=f"decision-evidence:{decision['id']}:{evidence_id}",
                                    source_type="care_decision", source_id=str(decision["id"]),
                                    relationship_type="uses_as_evidence",
                                    target_type="evidence", target_id=evidence_id.strip(),
                                ))
            else:
                truncated = True
            if inspect(bind).has_table("decision_outcomes"):
                outcome_table = Table("decision_outcomes", metadata, autoload_with=bind)
                outcome_required = {"id", "person_id", "decision_id", "evidence_ids"}
                if outcome_required.issubset(outcome_table.c.keys()):
                    outcome_columns = [
                        outcome_table.c.id,
                        outcome_table.c.decision_id,
                        outcome_table.c.evidence_ids,
                    ]
                    # source_event_ids was added after the original decision
                    # outcome schema. Its absence must not suppress the
                    # decision/evidence dependency edges that older supported
                    # schemas can still prove.
                    if "source_event_ids" in outcome_table.c:
                        outcome_columns.append(outcome_table.c.source_event_ids)
                    outcome_rows = db.execute(select(
                        *outcome_columns,
                    ).where(
                        outcome_table.c.person_id == person_id,
                    ).order_by(outcome_table.c.id.asc()).limit(bounded_limit + 1)).mappings().all()
                    if len(outcome_rows) > bounded_limit:
                        truncated = True
                    legacy_decision_edges.extend(
                        _decision_outcome_dependency_edges(outcome_rows[:bounded_limit])
                    )
    except Exception:
        # An unreadable prerequisite family means the graph cannot be certified
        # complete. The correction remains review-required rather than guessing.
        truncated = True

    # Appointment-workspace relationship rows are append-only lineage
    # history. Their old evidence links must not be treated as dependencies
    # of the mutable current workspace after a caregiver removes a source.
    # Rebuild only its current appointment/evidence edges from the current
    # payload below; immutable revision edges retain historical lineage.
    edges: list[Any] = [
        edge for edge in relationship_rows[:bounded_limit]
        if not (
            str(edge.source_type) == "appointment_workspace_record"
            and (
                (str(edge.relationship_type) == "uses_as_evidence" and str(edge.target_type) == "evidence")
                or (str(edge.relationship_type) == "depends_on" and str(edge.target_type) == "appointment")
            )
        )
    ] + legacy_decision_edges
    existing_edge_keys = {
        (
            str(edge.source_type), str(edge.source_id), str(edge.relationship_type),
            str(edge.target_type), str(edge.target_id),
        )
        for edge in edges
    }
    # The mutable workspace record is the caregiver-visible current view.
    # Derive its current evidence edges from its current payload as well as
    # retaining immutable revision edges. This repairs lineage for older
    # records created before nested evidence relationships were persisted.
    for workspace in appointment_workspace_record_rows[:bounded_limit]:
        workspace_edges, workspace_incomplete = _workspace_payload_evidence_dependency_edges(
            source_type="appointment_workspace_record",
            source_id=str(workspace.id),
            payload=workspace.payload,
        )
        if workspace.appointment_id:
            workspace_edges.append(SimpleNamespace(
                id=f"appointment-workspace-record-appointment:{workspace.id}:{workspace.appointment_id}",
                source_type="appointment_workspace_record",
                source_id=str(workspace.id),
                relationship_type="depends_on",
                target_type="appointment",
                target_id=str(workspace.appointment_id),
            ))
        for edge in workspace_edges:
            edge_key = (
                str(edge.source_type), str(edge.source_id), str(edge.relationship_type),
                str(edge.target_type), str(edge.target_id),
            )
            if edge_key not in existing_edge_keys:
                edges.append(edge)
                existing_edge_keys.add(edge_key)
        truncated = truncated or workspace_incomplete

    for revision in appointment_workspace_revision_rows[:bounded_limit]:
        revision_edges, revision_incomplete = _appointment_workspace_revision_dependency_edges(revision)
        edges.extend(revision_edges)
        truncated = truncated or revision_incomplete
    for handoff in handoff_record_rows[:bounded_limit]:
        snapshot = handoff.summary_snapshot
        if snapshot is None:
            continue
        if not isinstance(snapshot, dict):
            truncated = True
            continue
        source_ids = snapshot.get("source_record_ids")
        source_tables = snapshot.get("source_record_tables")
        source_fingerprints = snapshot.get("source_record_fingerprints")
        if not isinstance(source_ids, list) or not isinstance(source_tables, dict) or not isinstance(source_fingerprints, dict):
            truncated = True
            continue
        normalized_ids = [str(value).strip() for value in source_ids if isinstance(value, str) and value.strip()]
        if len(normalized_ids) != len(source_ids) or len(normalized_ids) != len(set(normalized_ids)):
            truncated = True
        if set(normalized_ids) != set(source_tables) or set(normalized_ids) != set(source_fingerprints):
            truncated = True
        for source_id in normalized_ids:
            table_names = source_tables.get(source_id)
            if not isinstance(table_names, list) or len(table_names) != 1:
                truncated = True
                continue
            table_name = str(table_names[0] or "").strip()
            source_type = _HANDOFF_SOURCE_TABLE_TYPES.get(table_name)
            if not source_type:
                truncated = True
                continue
            edges.append(SimpleNamespace(
                id=f"shared-handoff-source:{handoff.id}:{table_name}:{source_id}",
                source_type="handoff_record", source_id=str(handoff.id),
                relationship_type="prepared_from",
                target_type=source_type, target_id=source_id,
            ))

    for draft in handoff_draft_rows[:bounded_limit]:
        draft_edges, draft_incomplete = _handoff_snapshot_dependency_edges(
            draft.source_snapshot,
            dependent_type="handoff_draft",
            dependent_id=str(draft.id),
            edge_prefix="handoff-draft-source",
        )
        edges.extend(draft_edges)
        truncated = truncated or draft_incomplete
    for revision in handoff_revision_rows[:bounded_limit]:
        edges.append(SimpleNamespace(
            id=f"handoff-draft-revision:{revision.id}",
            source_type="handoff_draft_revision",
            source_id=str(revision.id),
            relationship_type="derived_from",
            target_type="handoff_draft",
            target_id=str(revision.draft_id),
        ))
        revision_edges, revision_incomplete = _handoff_snapshot_dependency_edges(
            revision.source_snapshot,
            dependent_type="handoff_draft_revision",
            dependent_id=str(revision.id),
            edge_prefix="handoff-draft-revision-source",
        )
        edges.extend(revision_edges)
        truncated = truncated or revision_incomplete
    for assertion in assertion_rows[:bounded_limit]:
        if assertion.source_event_id:
            edges.append(SimpleNamespace(
                id=f"assertion-event:{assertion.id}",
                source_type="care_assertion", source_id=str(assertion.id),
                relationship_type="derived_from",
                target_type="care_event", target_id=str(assertion.source_event_id),
            ))
        for evidence_id in (assertion.evidence_ids or []):
            if isinstance(evidence_id, str) and evidence_id.strip():
                edges.append(SimpleNamespace(
                    id=f"assertion-evidence:{assertion.id}:{evidence_id}",
                    source_type="care_assertion", source_id=str(assertion.id),
                    relationship_type="uses_as_evidence",
                    target_type="evidence", target_id=evidence_id.strip(),
                ))
    for event in event_rows[:bounded_limit]:
        situation_id = getattr(event, "situation_id", None)
        if situation_id:
            edges.append(SimpleNamespace(
                id=f"situation-event:{situation_id}:{event.id}",
                source_type="situation", source_id=str(situation_id),
                relationship_type="summarizes",
                target_type="care_event", target_id=str(event.id),
            ))
        for evidence_id in (event.evidence_ids or []):
            if isinstance(evidence_id, str) and evidence_id.strip():
                edges.append(SimpleNamespace(
                    id=f"event-evidence:{event.id}:{evidence_id}",
                    source_type="care_event", source_id=str(event.id),
                    relationship_type="uses_as_evidence",
                    target_type="evidence", target_id=evidence_id.strip(),
                ))
    supported_subject_types = {
        "care_event", "care_assertion", "evidence", "evidence_observation", "evidence_review_record", "baseline", "change", "care_delta_run", "document_extraction", "evidence_freshness_assessment", "evidence_completeness_assessment", "evidence_source_relationship", "pattern",
        "situation", "open_question", "contradiction", "information_gap",
    }
    event_ids_by_evidence: dict[str, set[str]] = {}
    for event in event_rows[:bounded_limit]:
        for value in (event.evidence_ids or []):
            if isinstance(value, str) and value.strip():
                event_ids_by_evidence.setdefault(value.strip(), set()).add(str(event.id))
    observations_by_evidence: dict[str, list[Any]] = {}
    for observation in observation_rows[:bounded_limit]:
        evidence_id = str(observation.evidence_id or "").strip()
        if evidence_id:
            observations_by_evidence.setdefault(evidence_id, []).append(observation)
            # An observation and a care event may be two projections of the
            # same source evidence. A correction to the event must therefore
            # re-review the observation rather than leave a derived assertion
            # appearing current. This edge is declared only for an exact shared
            # evidence ID; text similarity is never used to create it.
            for event_id in sorted(event_ids_by_evidence.get(evidence_id, set())):
                edges.append(SimpleNamespace(
                    id=f"observation-event:{observation.id}:{event_id}",
                    source_type="evidence_observation", source_id=str(observation.id),
                    relationship_type="shares_source_evidence_with_event",
                    target_type="care_event", target_id=event_id,
                ))
        if observation.supersedes_observation_id:
            edges.append(SimpleNamespace(
                id=f"observation-supersedes:{observation.id}:{observation.supersedes_observation_id}",
                source_type="evidence_observation", source_id=str(observation.id),
                relationship_type="supersedes",
                target_type="evidence_observation", target_id=str(observation.supersedes_observation_id),
            ))
        if evidence_id:
            edges.append(SimpleNamespace(
                id=f"observation-evidence:{observation.id}:{evidence_id}",
                source_type="evidence_observation", source_id=str(observation.id),
                relationship_type="uses_as_evidence",
                target_type="evidence", target_id=evidence_id,
            ))

    for baseline in baseline_rows[:bounded_limit]:
        baseline_evidence_ids = {
            str(value).strip() for value in (baseline.evidence_ids or [])
            if isinstance(value, str) and value.strip()
        }
        for evidence_id in sorted(baseline_evidence_ids):
            edges.append(SimpleNamespace(
                id=f"baseline-evidence:{baseline.id}:{evidence_id}",
                source_type="baseline", source_id=str(baseline.id),
                relationship_type="uses_as_evidence",
                target_type="evidence", target_id=evidence_id,
            ))
        for evidence_id in sorted(baseline_evidence_ids):
            baseline_subject = str(getattr(baseline, "subject_id", None) or "").strip().casefold()
            for observation in observations_by_evidence.get(evidence_id, []):
                observation_attribute = str(observation.attribute or "").strip().casefold()
                # Evidence can contain several unrelated observations. Only
                # connect a baseline to an observation when the structured
                # attribute explicitly matches the baseline subject key.
                if not baseline_subject or not (
                    observation_attribute == baseline_subject
                    or observation_attribute.startswith(baseline_subject + ".")
                    or observation_attribute.startswith(baseline_subject + "_")
                ):
                    continue
                edges.append(SimpleNamespace(
                    id=f"baseline-observation:{baseline.id}:{observation.id}",
                    source_type="baseline", source_id=str(baseline.id),
                    relationship_type="derived_from",
                    target_type="evidence_observation", target_id=str(observation.id),
                ))
        # Baselines persist evidence IDs rather than event IDs. Resolve only
        # explicit shared evidence references, using an inverted index so graph
        # construction remains linear in the number of source references.
        linked_event_ids = {
            event_id
            for evidence_id in baseline_evidence_ids
            for event_id in event_ids_by_evidence.get(evidence_id, set())
        }
        for event_id in sorted(linked_event_ids):
            edges.append(SimpleNamespace(
                id=f"baseline-event:{baseline.id}:{event_id}",
                source_type="baseline", source_id=str(baseline.id),
                relationship_type="derived_from",
                target_type="care_event", target_id=event_id,
            ))

    # Link each freshness assessment to the evidence it evaluates.
    for assessment in freshness_assessment_rows[:bounded_limit]:
        if assessment.evidence_id:
            edges.append(SimpleNamespace(
                id=f"freshness-assessment-evidence:{assessment.id}:{assessment.evidence_id}",
                source_type="evidence_freshness_assessment", source_id=str(assessment.id),
                relationship_type="assesses",
                target_type="evidence", target_id=str(assessment.evidence_id),
            ))

    for source_relationship in source_relationship_rows[:bounded_limit]:
        edges.extend(_evidence_source_relationship_dependency_edges(source_relationship))

    for review in evidence_review_rows[:bounded_limit]:
        if review.evidence_id:
            edges.append(SimpleNamespace(
                id=f"evidence-review-source:{review.id}:{review.evidence_id}",
                source_type="evidence_review_record", source_id=str(review.id),
                relationship_type="assesses",
                target_type="evidence", target_id=str(review.evidence_id),
            ))

    for assessment in completeness_assessment_rows[:bounded_limit]:
        for evidence_id in (assessment.evidence_ids or []):
            if isinstance(evidence_id, str) and evidence_id.strip():
                edges.append(SimpleNamespace(
                    id=f"completeness-assessment-evidence:{assessment.id}:{evidence_id}",
                    source_type="evidence_completeness_assessment", source_id=str(assessment.id),
                    relationship_type="uses_as_evidence",
                    target_type="evidence", target_id=evidence_id.strip(),
                ))
        subject_type = str(assessment.subject_type or "").strip()
        subject_id = str(assessment.subject_id or "").strip()
        if subject_type in supported_subject_types and subject_id:
            edges.append(SimpleNamespace(
                id=f"completeness-assessment-subject:{assessment.id}:{subject_type}:{subject_id}",
                source_type="evidence_completeness_assessment", source_id=str(assessment.id),
                relationship_type="assesses",
                target_type=subject_type, target_id=subject_id,
            ))

    for capture_analysis in capture_analysis_rows[:bounded_limit]:
        if capture_analysis.source_event_id:
            edges.append(SimpleNamespace(
                id=f"document-extraction-event:{capture_analysis.id}:{capture_analysis.source_event_id}",
                source_type="document_extraction", source_id=str(capture_analysis.id),
                relationship_type="derived_from",
                target_type="care_event", target_id=str(capture_analysis.source_event_id),
            ))
        if capture_analysis.source_evidence_id:
            edges.append(SimpleNamespace(
                id=f"document-extraction-evidence:{capture_analysis.id}:{capture_analysis.source_evidence_id}",
                source_type="document_extraction", source_id=str(capture_analysis.id),
                relationship_type="uses_as_evidence",
                target_type="evidence", target_id=str(capture_analysis.source_evidence_id),
            ))

    for delta_run in delta_run_rows[:bounded_limit]:
        if delta_run.source_event_id:
            edges.append(SimpleNamespace(
                id=f"delta-run-event:{delta_run.id}:{delta_run.source_event_id}",
                source_type="care_delta_run", source_id=str(delta_run.id),
                relationship_type="derived_from",
                target_type="care_event", target_id=str(delta_run.source_event_id),
            ))
        for evidence_id in (delta_run.evidence_ids or []):
            if isinstance(evidence_id, str) and evidence_id.strip():
                edges.append(SimpleNamespace(
                    id=f"delta-run-evidence:{delta_run.id}:{evidence_id}",
                    source_type="care_delta_run", source_id=str(delta_run.id),
                    relationship_type="uses_as_evidence",
                    target_type="evidence", target_id=evidence_id.strip(),
                ))

    for change in change_rows[:bounded_limit]:
        baseline_id = str(getattr(change, "baseline_id", "") or "").strip()
        if baseline_id:
            edges.append(SimpleNamespace(
                id=f"change-baseline:{change.id}:{baseline_id}",
                source_type="change", source_id=str(change.id),
                relationship_type="derived_from",
                target_type="baseline", target_id=baseline_id,
            ))
        subject_type = str(change.subject_type or "").strip()
        subject_id = str(change.subject_id or "").strip()
        if subject_type in supported_subject_types and subject_id:
            edges.append(SimpleNamespace(
                id=f"change-subject:{change.id}",
                source_type="change", source_id=str(change.id),
                relationship_type="derived_from",
                target_type=subject_type, target_id=subject_id,
            ))
        for evidence_id in (change.evidence_ids or []):
            if isinstance(evidence_id, str) and evidence_id.strip():
                edges.append(SimpleNamespace(
                    id=f"change-evidence:{change.id}:{evidence_id}",
                    source_type="change", source_id=str(change.id),
                    relationship_type="uses_as_evidence",
                    target_type="evidence", target_id=evidence_id.strip(),
                ))
    for pattern in pattern_rows[:bounded_limit]:
        for change_id in (pattern.change_ids or []):
            if isinstance(change_id, str) and change_id.strip():
                edges.append(SimpleNamespace(
                    id=f"pattern-change:{pattern.id}:{change_id}",
                    source_type="pattern", source_id=str(pattern.id),
                    relationship_type="derived_from",
                    target_type="change", target_id=change_id.strip(),
                ))
        for event_id in (pattern.event_ids or []):
            if isinstance(event_id, str) and event_id.strip():
                edges.append(SimpleNamespace(
                    id=f"pattern-event:{pattern.id}:{event_id}",
                    source_type="pattern", source_id=str(pattern.id),
                    relationship_type="derived_from",
                    target_type="care_event", target_id=event_id.strip(),
                ))
    for situation in situation_rows[:bounded_limit]:
        for change_id in (situation.change_ids or []):
            if isinstance(change_id, str) and change_id.strip():
                edges.append(SimpleNamespace(
                    id=f"situation-change:{situation.id}:{change_id}",
                    source_type="situation", source_id=str(situation.id),
                    relationship_type="derived_from",
                    target_type="change", target_id=change_id.strip(),
                ))
        for pattern_id in (situation.pattern_ids or []):
            if isinstance(pattern_id, str) and pattern_id.strip():
                edges.append(SimpleNamespace(
                    id=f"situation-pattern:{situation.id}:{pattern_id}",
                    source_type="situation", source_id=str(situation.id),
                    relationship_type="derived_from",
                    target_type="pattern", target_id=pattern_id.strip(),
                ))
    for loop in open_loop_rows[:bounded_limit]:
        source_type = str(loop.source_type or "").strip()
        source_id = str(loop.source_id or "").strip()
        if source_type in supported_subject_types and source_id:
            edges.append(SimpleNamespace(
                id=f"open-loop-source:{loop.id}",
                source_type="open_loop_record", source_id=str(loop.id),
                relationship_type="informed_by",
                target_type=source_type, target_id=source_id,
            ))
        for evidence_item in (loop.evidence or []):
            if not isinstance(evidence_item, dict):
                continue
            evidence_type = str(
                evidence_item.get("source_type") or evidence_item.get("target_type") or ""
            ).strip()
            evidence_id = str(
                evidence_item.get("source_id") or evidence_item.get("target_id")
                or evidence_item.get("event_id") or evidence_item.get("assertion_id") or ""
            ).strip()
            if evidence_type in supported_subject_types and evidence_id:
                edges.append(SimpleNamespace(
                    id=f"open-loop-evidence:{loop.id}:{evidence_type}:{evidence_id}",
                    source_type="open_loop_record", source_id=str(loop.id),
                    relationship_type="informed_by",
                    target_type=evidence_type, target_id=evidence_id,
                ))
            # Appointment follow-up evidence carries a workspace-specific
            # reference shape. Preserve both the parent and exact revision.
            workspace_id = str(evidence_item.get("record_id") or "").strip()
            if evidence_item.get("record_type") == "appointment_workspace" and workspace_id:
                edges.append(SimpleNamespace(
                    id=f"open-loop-workspace:{loop.id}:{workspace_id}",
                    source_type="open_loop_record", source_id=str(loop.id),
                    relationship_type="informed_by",
                    target_type="appointment_workspace_record", target_id=workspace_id,
                ))
            workspace_revision_id = str(evidence_item.get("workspace_revision_id") or "").strip()
            if workspace_revision_id:
                edges.append(SimpleNamespace(
                    id=f"open-loop-workspace-revision:{loop.id}:{workspace_revision_id}",
                    source_type="open_loop_record", source_id=str(loop.id),
                    relationship_type="informed_by",
                    target_type="appointment_workspace_revision", target_id=workspace_revision_id,
                ))
            appointment_id = str(evidence_item.get("appointment_id") or "").strip()
            if appointment_id:
                edges.append(SimpleNamespace(
                    id=f"open-loop-appointment:{loop.id}:{appointment_id}",
                    source_type="open_loop_record", source_id=str(loop.id),
                    relationship_type="informed_by",
                    target_type="appointment", target_id=appointment_id,
                ))
            raw_evidence_ids = evidence_item.get("evidence_ids")
            if isinstance(raw_evidence_ids, list):
                for raw_evidence_id in raw_evidence_ids:
                    if isinstance(raw_evidence_id, str) and raw_evidence_id.strip():
                        normalized_evidence_id = raw_evidence_id.strip()
                        edges.append(SimpleNamespace(
                            id=f"open-loop-attached-evidence:{loop.id}:{normalized_evidence_id}",
                            source_type="open_loop_record", source_id=str(loop.id),
                            relationship_type="uses_as_evidence",
                            target_type="evidence", target_id=normalized_evidence_id,
                        ))
    for dependency in open_loop_dependency_rows[:bounded_limit]:
        edges.append(SimpleNamespace(
            id=f"open-loop-dependency:{dependency.id}",
            source_type="open_loop_record", source_id=str(dependency.dependent_id),
            relationship_type="depends_on",
            target_type="open_loop_record", target_id=str(dependency.prerequisite_id),
        ))
    for intelligence in open_loop_intelligence_rows[:bounded_limit]:
        edges.append(SimpleNamespace(
            id=f"open-loop-intelligence:{intelligence.id}",
            source_type="open_loop_intelligence", source_id=str(intelligence.id),
            relationship_type="derived_from",
            target_type="open_loop_record", target_id=str(intelligence.loop_id),
        ))
        for ref in (intelligence.context_refs or []):
            if not isinstance(ref, dict):
                continue
            ref_type = str(ref.get("source_type") or ref.get("record_type") or "").strip()
            ref_id = str(ref.get("source_id") or ref.get("record_id") or "").strip()
            if ref_type in supported_subject_types and ref_id:
                edges.append(SimpleNamespace(
                    id=f"open-loop-intelligence-context:{intelligence.id}:{ref_type}:{ref_id}",
                    source_type="open_loop_intelligence", source_id=str(intelligence.id),
                    relationship_type="informed_by",
                    target_type=ref_type, target_id=ref_id,
                ))
    for transition in transition_rows[:bounded_limit]:
        if transition.triggered_by_event_id:
            edges.append(SimpleNamespace(
                id=f"transition-event:{transition.id}",
                source_type="care_transition", source_id=str(transition.id),
                relationship_type="informed_by",
                target_type="care_event", target_id=str(transition.triggered_by_event_id),
            ))
    for intelligence in daily_intelligence_rows[:bounded_limit]:
        for event_id in (intelligence.source_event_ids or []):
            if isinstance(event_id, str) and event_id.strip():
                edges.append(SimpleNamespace(
                    id=f"daily-intelligence-event:{intelligence.id}:{event_id}",
                    source_type="daily_intelligence", source_id=str(intelligence.id),
                    relationship_type="summarizes",
                    target_type="care_event", target_id=event_id.strip(),
                ))
    for significance in significance_rows[:bounded_limit]:
        subject_type = str(significance.subject_type or "").strip()
        subject_id = str(significance.subject_id or "").strip()
        if subject_type in supported_subject_types and subject_id:
            edges.append(SimpleNamespace(
                id=f"significance-subject:{significance.id}",
                source_type="significance_assessment", source_id=str(significance.id),
                relationship_type="informed_by",
                target_type=subject_type, target_id=subject_id,
            ))
        for evidence_id in (significance.evidence_ids or []):
            if isinstance(evidence_id, str) and evidence_id.strip():
                edges.append(SimpleNamespace(
                    id=f"significance-evidence:{significance.id}:{evidence_id}",
                    source_type="significance_assessment", source_id=str(significance.id),
                    relationship_type="uses_as_evidence",
                    target_type="evidence", target_id=evidence_id.strip(),
                ))
    for action_outcome in action_outcome_rows[:bounded_limit]:
        edges.append(SimpleNamespace(
            id=f"action-outcome:{action_outcome.id}",
            source_type="care_action_outcome", source_id=str(action_outcome.id),
            relationship_type="informed_by",
            target_type="action", target_id=str(action_outcome.action_id),
        ))
        for evidence_id in (action_outcome.evidence_ids or []):
            if isinstance(evidence_id, str) and evidence_id.strip():
                edges.append(SimpleNamespace(
                    id=f"action-outcome-evidence:{action_outcome.id}:{evidence_id}",
                    source_type="care_action_outcome", source_id=str(action_outcome.id),
                    relationship_type="uses_as_evidence",
                    target_type="evidence", target_id=evidence_id.strip(),
                ))
    for contradiction in contradiction_rows[:bounded_limit]:
        if contradiction.event_id:
            edges.append(SimpleNamespace(
                id=f"contradiction-event:{contradiction.id}",
                source_type="contradiction", source_id=str(contradiction.id),
                relationship_type="informed_by",
                target_type="care_event", target_id=str(contradiction.event_id),
            ))
        for assertion_id in (contradiction.source_assertion_ids or []):
            if isinstance(assertion_id, str) and assertion_id.strip():
                edges.append(SimpleNamespace(
                    id=f"contradiction-assertion:{contradiction.id}:{assertion_id}",
                    source_type="contradiction", source_id=str(contradiction.id),
                    relationship_type="informed_by",
                    target_type="care_assertion", target_id=assertion_id.strip(),
                ))
        for evidence_id in (contradiction.evidence_ids or []):
            if isinstance(evidence_id, str) and evidence_id.strip():
                edges.append(SimpleNamespace(
                    id=f"contradiction-evidence:{contradiction.id}:{evidence_id}",
                    source_type="contradiction", source_id=str(contradiction.id),
                    relationship_type="uses_as_evidence",
                    target_type="evidence", target_id=evidence_id.strip(),
                ))
    for gap in gap_rows[:bounded_limit]:
        subject_type = str(gap.subject_type or "").strip()
        subject_id = str(gap.subject_id or "").strip()
        if subject_type in supported_subject_types and subject_id:
            edges.append(SimpleNamespace(
                id=f"gap-subject:{gap.id}",
                source_type="information_gap", source_id=str(gap.id),
                relationship_type="informed_by",
                target_type=subject_type, target_id=subject_id,
            ))
        for evidence_id in (gap.evidence_ids or []):
            if isinstance(evidence_id, str) and evidence_id.strip():
                edges.append(SimpleNamespace(
                    id=f"gap-evidence:{gap.id}:{evidence_id}",
                    source_type="information_gap", source_id=str(gap.id),
                    relationship_type="uses_as_evidence",
                    target_type="evidence", target_id=evidence_id.strip(),
                ))
    for question in question_rows[:bounded_limit]:
        if question.claim_id:
            edges.append(SimpleNamespace(
                id=f"question-claim:{question.id}",
                source_type="open_question", source_id=str(question.id),
                relationship_type="depends_on",
                target_type="care_assertion", target_id=str(question.claim_id),
            ))
        subject_type = str(question.subject_type or "").strip()
        subject_id = str(question.subject_id or "").strip()
        if subject_type in supported_subject_types and subject_id:
            edges.append(SimpleNamespace(
                id=f"question-subject:{question.id}",
                source_type="open_question", source_id=str(question.id),
                relationship_type="informed_by",
                target_type=subject_type, target_id=subject_id,
            ))
        for evidence_id in (question.evidence_ids or []):
            if isinstance(evidence_id, str) and evidence_id.strip():
                edges.append(SimpleNamespace(
                    id=f"question-evidence:{question.id}:{evidence_id}",
                    source_type="open_question", source_id=str(question.id),
                    relationship_type="uses_as_evidence",
                    target_type="evidence", target_id=evidence_id.strip(),
                ))
    for uncertainty in uncertainty_rows[:bounded_limit]:
        subject_type = str(uncertainty.subject_type or "").strip()
        subject_id = str(uncertainty.subject_id or "").strip()
        if subject_type in supported_subject_types and subject_id:
            edges.append(SimpleNamespace(
                id=f"uncertainty-subject:{uncertainty.id}",
                source_type="uncertainty_assessment", source_id=str(uncertainty.id),
                relationship_type="informed_by",
                target_type=subject_type, target_id=subject_id,
            ))
    for action in action_rows[:bounded_limit]:
        if action.depends_on_event_id:
            edges.append(SimpleNamespace(
                id=f"action-event:{action.id}",
                source_type="action", source_id=str(action.id),
                relationship_type="depends_on",
                target_type="care_event", target_id=str(action.depends_on_event_id),
            ))
        if action.source_evidence_id:
            edges.append(SimpleNamespace(
                id=f"action-evidence:{action.id}",
                source_type="action", source_id=str(action.id),
                relationship_type="uses_as_evidence",
                target_type="evidence", target_id=str(action.source_evidence_id),
            ))
        for evidence_id in (action.source_evidence_ids or []):
            if isinstance(evidence_id, str) and evidence_id.strip():
                edges.append(SimpleNamespace(
                    id=f"action-source-evidence:{action.id}:{evidence_id}",
                    source_type="action", source_id=str(action.id),
                    relationship_type="uses_as_evidence",
                    target_type="evidence", target_id=evidence_id.strip(),
                ))
    for dependency in claim_dependency_rows[:bounded_limit]:
        edges.append(SimpleNamespace(
            id=f"claim-dependency:{dependency.id}",
            source_type="care_assertion", source_id=str(dependency.claim_id),
            relationship_type="depends_on",
            target_type="care_assertion", target_id=str(dependency.depends_on_claim_id),
        ))
    for assessment in claim_assessment_rows[:bounded_limit]:
        edges.append(SimpleNamespace(
            id=f"claim-assessment:{assessment.id}",
            source_type="evidence_claim_assessment", source_id=str(assessment.id),
            relationship_type="supports_assessment",
            target_type="care_assertion", target_id=str(assessment.claim_id),
        ))
        for evidence_link in (assessment.evidence_links or []):
            if isinstance(evidence_link, dict) and evidence_link.get("evidence_id"):
                evidence_id = str(evidence_link["evidence_id"])
                edges.append(SimpleNamespace(
                    id=f"claim-assessment-evidence:{assessment.id}:{evidence_id}",
                    source_type="evidence_claim_assessment", source_id=str(assessment.id),
                    relationship_type="uses_as_evidence",
                    target_type="evidence", target_id=evidence_id,
                ))

    edges.sort(key=lambda edge: (
        str(getattr(edge, "source_type", "")),
        str(getattr(edge, "source_id", "")),
        str(getattr(edge, "relationship_type", "")),
        str(getattr(edge, "target_type", "")),
        str(getattr(edge, "target_id", "")),
        str(getattr(edge, "id", "")),
    ))
    if len(edges) > bounded_limit:
        truncated = True
        edges = edges[:bounded_limit]
    return edges, truncated



def _load_semantic_correction_review_candidates(
    db: Session,
    *,
    person_id: str,
    correction: Correction,
    max_pairs: int = 50000,
    max_assertions: int = 5000,
) -> dict[str, Any]:
    """Find unlinked same-person assertions that may need review after correction.

    These candidates are not dependency edges and never establish truth. A
    bounded/incomplete scan is surfaced as incomplete so the correction cannot
    leave downstream intelligence looking current while related claims remain
    undiscovered.
    """
    if correction.target_type == "care_assertion":
        changed_assertion_ids = {str(correction.target_id)}
    elif correction.target_type == "care_event":
        corrected_event = db.query(CareEvent).filter(
            CareEvent.person_id == person_id,
            CareEvent.id == str(correction.target_id),
        ).first()
        event_evidence_ids = set(
            str(value) for value in (getattr(corrected_event, "evidence_ids", None) or []) if value
        )
        source_assertions = db.query(CareAssertion).filter(
            CareAssertion.person_id == person_id,
        ).limit(max_assertions + 1).all()
        changed_assertion_ids = set()
        for source_assertion in source_assertions:
            source_evidence_ids = set(
                str(value) for value in (getattr(source_assertion, "evidence_ids", None) or []) if value
            )
            if (
                str(getattr(source_assertion, "source_event_id", "") or "") == str(correction.target_id)
                or bool(event_evidence_ids.intersection(source_evidence_ids))
            ):
                changed_assertion_ids.add(str(source_assertion.id))
        if len(source_assertions) > max_assertions:
            return {
                "status": "indeterminate_assertion_limit",
                "complete": False,
                "truncated": True,
                "assertions_considered": len(source_assertions),
                "candidates": [],
            }
    else:
        return {
            "status": "not_applicable",
            "complete": True,
            "truncated": False,
            "assertions_considered": 0,
            "candidates": [],
        }

    if not changed_assertion_ids:
        return {
            "status": "no_source_assertions",
            "complete": True,
            "truncated": False,
            "assertions_considered": 0,
            "candidates": [],
        }

    try:
        rows = db.query(CareAssertion).filter(
            CareAssertion.person_id == person_id,
        ).order_by(CareAssertion.id.asc()).limit(max_assertions + 1).all()
        if len(rows) > max_assertions:
            return {
                "status": "indeterminate_assertion_limit",
                "complete": False,
                "truncated": True,
                "assertions_considered": len(rows),
                "candidates": [],
            }
        evaluation_rows = []
        evaluation_fields = (
            "id", "person_id", "subject_type", "subject_id", "field",
            "assertion_kind", "asserted_value", "source_text", "value_text",
            "attribute", "source_context", "assertion_status", "occurred_at",
            "observed_at", "event_time_text", "recorded_at",
            "created_by_caregiver_id", "source_label", "superseded_by_assertion_id",
        )
        for row in rows:
            if (
                str(getattr(row, "id", "")) in changed_assertion_ids
                and str(getattr(row, "assertion_status", "") or "").casefold() == "superseded"
            ):
                # A corrected source must remain available as historical input
                # to relationship discovery, but only as a review candidate.
                corrected_source = {
                    field: getattr(row, field, None) for field in evaluation_fields
                }
                corrected_source["assertion_status"] = "reported"
                evaluation_rows.append(SimpleNamespace(**corrected_source))
            else:
                evaluation_rows.append(row)
        evaluation = evaluate_semantic_relationship_candidates(
            evaluation_rows,
            person_id=str(person_id),
            max_event_gap_days=14,
            minimum_token_overlap=0.12,
            max_pairs=max_pairs,
        )
        candidates = []
        for candidate in evaluation.get("candidates", []):
            left_id = str(candidate.get("left_assertion_id") or "")
            right_id = str(candidate.get("right_assertion_id") or "")
            if not (left_id in changed_assertion_ids or right_id in changed_assertion_ids):
                continue
            related_id = right_id if left_id in changed_assertion_ids else left_id
            candidates.append({
                **candidate,
                "changed_assertion_ids": sorted(changed_assertion_ids),
                "related_assertion_id": related_id,
                "review_only": True,
                "automatic_relationship_write": False,
            })
        complete = evaluation.get("truncated") is not True
        return {
            "status": evaluation.get("status"),
            "complete": complete,
            "truncated": not complete,
            "assertions_considered": evaluation.get("assertions_considered", 0),
            "pairs_compared": evaluation.get("pairs_compared", 0),
            "candidates": candidates,
        }
    except Exception:
        logger.exception("Semantic correction review scan failed for person %s", person_id)
        return {
            "status": "unavailable",
            "complete": False,
            "truncated": True,
            "assertions_considered": 0,
            "candidates": [],
        }


def _validate_typed_dependency_impact_endpoints(
    db: Session,
    *,
    person_id: str,
    impact: dict[str, Any],
) -> dict[str, Any]:
    """Prove every traversed polymorphic endpoint exists in the same care record."""
    discovered = impact.get("impacted_records") if isinstance(impact, dict) else []
    discovered = discovered if isinstance(discovered, list) else []
    root = impact.get("changed_record") if isinstance(impact, dict) else {}
    nodes: set[tuple[str, str]] = set()
    if isinstance(root, dict) and root.get("record_type") and root.get("record_id"):
        nodes.add((str(root["record_type"]), str(root["record_id"])))
    for item in discovered:
        if not isinstance(item, dict):
            continue
        for node in item.get("dependency_path") or []:
            if isinstance(node, dict) and node.get("record_type") and node.get("record_id"):
                nodes.add((str(node["record_type"]), str(node["record_id"])))
        if item.get("record_type") and item.get("record_id"):
            nodes.add((str(item["record_type"]), str(item["record_id"])))

    try:
        bind = db.get_bind()
        if not isinstance(getattr(getattr(bind, "dialect", None), "name", None), str):
            raise RuntimeError("dependency_endpoint_database_unavailable")
        inspector = inspect(bind)
        metadata = MetaData()
        by_table: dict[str, set[str]] = {}
        invalid: list[dict[str, str]] = []
        for record_type, record_id in sorted(nodes):
            table_name = _DEPENDENCY_TARGET_TABLES.get(record_type)
            if not table_name:
                invalid.append({
                    "record_type": record_type, "record_id": record_id,
                    "reason": "unrecognized_record_type",
                })
                continue
            by_table.setdefault(table_name, set()).add(record_id)

        present: set[tuple[str, str]] = set()
        for table_name, record_ids in sorted(by_table.items()):
            if not inspector.has_table(table_name):
                invalid.extend({
                    "record_type": record_type, "record_id": record_id,
                    "reason": "dependency_table_unavailable",
                } for record_type, record_id in nodes
                    if _DEPENDENCY_TARGET_TABLES.get(record_type) == table_name)
                continue
            table = Table(table_name, metadata, autoload_with=bind)
            if not {"id", "person_id"}.issubset(table.c.keys()):
                invalid.extend({
                    "record_type": record_type, "record_id": record_id,
                    "reason": "dependency_table_scope_unavailable",
                } for record_type, record_id in nodes
                    if _DEPENDENCY_TARGET_TABLES.get(record_type) == table_name)
                continue
            rows = db.execute(select(table.c.id).where(
                table.c.person_id == person_id,
                table.c.id.in_(sorted(record_ids)),
            )).scalars().all()
            found = {str(value) for value in rows}
            for record_type, record_id in nodes:
                if _DEPENDENCY_TARGET_TABLES.get(record_type) == table_name and record_id in found:
                    present.add((record_type, record_id))
                elif _DEPENDENCY_TARGET_TABLES.get(record_type) == table_name and record_id not in found:
                    invalid.append({
                        "record_type": record_type, "record_id": record_id,
                        "reason": "dependency_endpoint_missing_or_out_of_scope",
                    })

        valid_items = []
        invalid_items = []
        for item in discovered:
            path = item.get("dependency_path") if isinstance(item.get("dependency_path"), list) else []
            path_nodes = [
                (str(node.get("record_type") or ""), str(node.get("record_id") or ""))
                for node in path if isinstance(node, dict)
            ]
            dependent = (str(item.get("record_type") or ""), str(item.get("record_id") or ""))
            if dependent not in path_nodes:
                path_nodes.append(dependent)
            if all(node in present for node in path_nodes):
                valid_items.append(item)
            else:
                invalid_items.append(item)

        impact["discovered_impacted_record_count"] = len(discovered)
        impact["impacted_records"] = valid_items
        impact["impacted_record_count"] = len(valid_items)
        impact["invalid_impacted_records"] = invalid_items
        impact["invalid_endpoint_count"] = len(invalid)
        impact["endpoint_integrity_complete"] = not invalid and not invalid_items
        if invalid or invalid_items:
            impact["impact_complete"] = False
            impact["status"] = "incomplete"
            impact["interpretation_limit"] = (
                str(impact.get("interpretation_limit") or "")
                + " Some polymorphic dependency endpoints could not be proven to exist in this person's care record."
            ).strip()
        return {
            "complete": not invalid and not invalid_items,
            "verified_impacted_count": len(valid_items),
            "invalid_endpoint_count": len(invalid),
            "invalid_impacted_count": len(invalid_items),
            "invalid_endpoints": invalid[:100],
        }
    except Exception:
        logger.exception("Typed care dependency endpoint validation failed")
        impact["discovered_impacted_record_count"] = len(discovered)
        impact["impacted_records"] = []
        impact["impacted_record_count"] = 0
        impact["invalid_impacted_records"] = discovered
        impact["invalid_endpoint_count"] = len(nodes)
        impact["endpoint_integrity_complete"] = False
        impact["impact_complete"] = False
        impact["status"] = "incomplete"
        return {
            "complete": False,
            "verified_impacted_count": 0,
            "invalid_endpoint_count": len(nodes),
            "invalid_impacted_count": len(discovered),
            "invalid_endpoints": [{"reason": "dependency_endpoint_validation_unavailable"}],
        }


def _persist_correction_dependency_reassessments(
    db: Session,
    *,
    person_id: str,
    correction: Correction,
    impact: dict[str, Any],
    caregiver_id: str | None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Append one review-required outcome per explicitly linked downstream consumer.

    This does not pretend to reinterpret a decision or summary automatically.
    It creates a durable invalidation record that downstream approval/delivery
    paths can enforce until a caregiver reviews the affected output.
    """
    trace_request_id = str(request_id or current_request_id() or "").strip() or None
    correction_revision_sha256 = hashlib.sha256(json.dumps({
        "correction_id": str(getattr(correction, "id", "") or ""),
        "target_type": str(getattr(correction, "target_type", "") or ""),
        "target_id": str(getattr(correction, "target_id", "") or ""),
        "request_sha256": str(getattr(correction, "request_sha256", "") or ""),
        "created_at": str(getattr(correction, "created_at", "") or ""),
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    impacted = impact.get("impacted_records") if isinstance(impact, dict) else []
    impacted = impacted if isinstance(impacted, list) else []
    path_pairs: set[tuple[str, str]] = {
        (
            str(impact.get("changed_record", {}).get("record_type") or ""),
            str(impact.get("changed_record", {}).get("record_id") or ""),
        )
    }
    for item in impacted:
        if not isinstance(item, dict):
            continue
        for node in item.get("dependency_path") or []:
            if isinstance(node, dict) and node.get("record_type") and node.get("record_id"):
                path_pairs.add((str(node["record_type"]), str(node["record_id"])))
        if item.get("record_type") and item.get("record_id"):
            path_pairs.add((str(item["record_type"]), str(item["record_id"])))

    semantic_candidates = impact.get("semantic_review_candidates") if isinstance(impact, dict) else []
    semantic_candidates = semantic_candidates if isinstance(semantic_candidates, list) else []
    for candidate in semantic_candidates:
        if not isinstance(candidate, dict):
            continue
        for assertion_id in (
            *(candidate.get("changed_assertion_ids") or []),
            candidate.get("related_assertion_id"),
        ):
            if assertion_id:
                path_pairs.add(("care_assertion", str(assertion_id)))

    table_pairs = {
        (_DEPENDENCY_TARGET_TABLES.get(record_type, record_type), record_id)
        for record_type, record_id in path_pairs if record_type and record_id
    }
    target_types = sorted({table for table, _record_id in table_pairs})
    target_ids = sorted({record_id for _table, record_id in table_pairs})
    revision_rows = []
    if target_types and target_ids:
        revision_rows = db.query(CareStateRevision).filter(
            CareStateRevision.person_id == person_id,
            CareStateRevision.target_type.in_(target_types),
            CareStateRevision.target_id.in_(target_ids),
        ).order_by(
            CareStateRevision.target_type.asc(),
            CareStateRevision.target_id.asc(),
            CareStateRevision.revision_number.desc(),
        ).all()
    latest_revisions: dict[tuple[str, str], int] = {}
    for row in revision_rows:
        key = (str(row.target_type), str(row.target_id))
        if key in table_pairs and key not in latest_revisions:
            latest_revisions[key] = int(row.revision_number)

    created = 0
    existing_count = 0
    for item in impacted:
        if not isinstance(item, dict):
            continue
        dependent_type = str(item.get("record_type") or "").strip()
        dependent_id = str(item.get("record_id") or "").strip()
        if not dependent_type or not dependent_id:
            continue
        path = item.get("dependency_path") if isinstance(item.get("dependency_path"), list) else []
        revision_vector = []
        for node in path:
            if not isinstance(node, dict):
                continue
            record_type = str(node.get("record_type") or "")
            record_id = str(node.get("record_id") or "")
            table_name = _DEPENDENCY_TARGET_TABLES.get(record_type, record_type)
            revision_vector.append({
                "record_type": record_type,
                "record_id": record_id,
                "revision_table": table_name,
                "revision_number": latest_revisions.get((table_name, record_id)),
                "revision_status": (
                    "known" if (table_name, record_id) in latest_revisions else "no_revision_record"
                ),
            })
        if dependent_type == "open_loop_record":
            loop = db.query(OpenLoopRecord).filter(
                OpenLoopRecord.person_id == person_id,
                OpenLoopRecord.id == dependent_id,
            ).with_for_update().first()
            if loop is None:
                raise CareContinuityExecutionError(
                    "An impacted open care responsibility could not be revalidated"
                )
            event_key = f"correction:{correction.id}:open-loop:{loop.id}"
            existing_event = db.query(OpenLoopEvent.id).filter(
                OpenLoopEvent.person_id == person_id,
                OpenLoopEvent.idempotency_key == event_key,
            ).first()
            if existing_event is None:
                actor_id = str(caregiver_id or correction.caregiver_id or "").strip()
                if not actor_id:
                    raise CareContinuityExecutionError(
                        "The correction actor is required to record downstream open-loop review"
                    )
                now = datetime.now(timezone.utc)
                before_state = {
                    "status": loop.status,
                    "review_at": loop.review_at.isoformat() if loop.review_at else None,
                    "dependency_review_required": bool(loop.dependency_review_required),
                    "version": int(loop.version or 0),
                }
                if not loop.dependency_review_required:
                    loop.review_at = now
                    loop.dependency_review_required = True
                    loop.updated_at = now
                    loop.version = int(loop.version or 0) + 1
                after_state = {
                    "status": loop.status,
                    "review_at": loop.review_at.isoformat() if loop.review_at else now.isoformat(),
                    "dependency_review_required": True,
                    "version": int(loop.version or 0),
                    "reason": "linked_care_information_was_corrected",
                    "correction_id": str(correction.id),
                }
                if existing_event is None:
                    db.add(OpenLoopEvent(
                        id=str(uuid.uuid4()),
                        loop_id=loop.id,
                        person_id=person_id,
                        caregiver_id=actor_id,
                        event_type="source_dependency_corrected",
                        before_state=before_state,
                        after_state=after_state,
                        evidence=[],
                        idempotency_key=event_key,
                        actor="correction_reassessment",
                    ))

        existing = db.query(CareDependencyReassessment.id).filter(
            CareDependencyReassessment.person_id == person_id,
            CareDependencyReassessment.correction_id == correction.id,
            CareDependencyReassessment.dependent_type == dependent_type,
            CareDependencyReassessment.dependent_id == dependent_id,
        ).first()
        if existing is not None:
            existing_count += 1
            continue

        db.add(CareDependencyReassessment(
            id=str(uuid.uuid4()),
            person_id=person_id,
            correction_id=str(correction.id),
            changed_record_type=str(correction.target_type),
            changed_record_id=str(correction.target_id),
            dependent_type=dependent_type,
            dependent_id=dependent_id,
            consumer_kind=_dependency_consumer_kind(dependent_type),
            dependency_path=_stable_value(path),
            prerequisite_revision_vector=revision_vector,
            outcome_status="review_required",
            reason_code="prerequisite_corrected",
            request_id=trace_request_id,
            correction_revision_sha256=correction_revision_sha256,
            created_by_caregiver_id=caregiver_id,
        ))
        created += 1

    # Persist semantic matches as separate review-only records. They are
    # intentionally not inserted into the typed dependency graph: a candidate
    # relationship is not proof that one claim depends on another.
    semantic_review_created = 0
    semantic_review_existing = 0
    for candidate in semantic_candidates:
        if not isinstance(candidate, dict):
            continue
        candidate_id = str(candidate.get("candidate_id") or "").strip()
        related_id = str(candidate.get("related_assertion_id") or "").strip()
        if not candidate_id or not related_id:
            continue
        existing_candidate = db.query(CareDependencyReassessment.id).filter(
            CareDependencyReassessment.person_id == person_id,
            CareDependencyReassessment.correction_id == correction.id,
            CareDependencyReassessment.dependent_type == "semantic_relationship_candidate",
            CareDependencyReassessment.dependent_id == candidate_id,
        ).first()
        if existing_candidate is not None:
            semantic_review_existing += 1
            continue
        changed_ids = [
            str(value) for value in (candidate.get("changed_assertion_ids") or []) if value
        ]
        semantic_path_nodes = {
            (str(correction.target_type), str(correction.target_id)),
        }
        semantic_path_nodes.update(
            ("care_assertion", value) for value in set(changed_ids + [related_id])
        )
        dependency_path = [
            {"record_type": record_type, "record_id": record_id}
            for record_type, record_id in sorted(semantic_path_nodes)
        ]
        revision_vector = []
        for node in dependency_path:
            record_id = str(node["record_id"])
            revision_number = latest_revisions.get(("care_assertions", record_id))
            revision_vector.append({
                "record_type": "care_assertion",
                "record_id": record_id,
                "revision_table": "care_assertions",
                "revision_number": revision_number,
                "revision_status": "known" if revision_number is not None else "no_revision_record",
            })
        review_summary = {
            "left_assertion_id": candidate.get("left_assertion_id"),
            "right_assertion_id": candidate.get("right_assertion_id"),
            "changed_assertion_ids": sorted(set(changed_ids)),
            "related_assertion_id": related_id,
            "candidate_relation": candidate.get("candidate_relation"),
            "temporal_status": candidate.get("temporal_status"),
            "event_gap_days": candidate.get("event_gap_days"),
            "context_status": candidate.get("context_status"),
            "reporter_relation": candidate.get("reporter_relation"),
            "uncertainty_present": candidate.get("uncertainty_present"),
            "negation_mismatch": candidate.get("negation_mismatch"),
            "review_only": True,
            "automatic_relationship_write": False,
        }
        db.add(CareDependencyReassessment(
            id=str(uuid.uuid4()),
            person_id=person_id,
            correction_id=str(correction.id),
            changed_record_type=str(correction.target_type),
            changed_record_id=str(correction.target_id),
            dependent_type="semantic_relationship_candidate",
            dependent_id=candidate_id,
            consumer_kind="semantic_review",
            dependency_path=_stable_value(dependency_path),
            prerequisite_revision_vector=_stable_value(revision_vector),
            outcome_status="review_required",
            reason_code="semantic_relationship_candidate",
            review_rationale=json.dumps(review_summary, sort_keys=True),
            request_id=trace_request_id,
            correction_revision_sha256=correction_revision_sha256,
            created_by_caregiver_id=caregiver_id,
        ))
        semantic_review_created += 1

    created += semantic_review_created
    existing_count += semantic_review_existing

    # If the dependency graph could not be proven complete, persist a
    # person-wide derived-output barrier. A partial list of known dependents is
    # not permission to keep unenumerated decisions, appointments, handoffs or
    # summaries looking current.
    barrier_rows = db.query(CareDependencyReassessment).filter(
        CareDependencyReassessment.person_id == person_id,
        CareDependencyReassessment.correction_id == correction.id,
        CareDependencyReassessment.dependent_type == "__all_consumers__",
        CareDependencyReassessment.dependent_id == "*",
    ).order_by(CareDependencyReassessment.created_at.asc(), CareDependencyReassessment.id.asc()).all()
    barrier_reviewed_ids = reviewed_reassessment_ancestor_ids(barrier_rows)
    pending_barriers = [
        row for row in barrier_rows
        if row.outcome_status == "review_required" and str(row.id) not in barrier_reviewed_ids
    ]
    impact_complete = impact.get("impact_complete") is True
    if not impact_complete and not pending_barriers:
        db.add(CareDependencyReassessment(
            id=str(uuid.uuid4()),
            person_id=person_id,
            correction_id=str(correction.id),
            changed_record_type=str(correction.target_type),
            changed_record_id=str(correction.target_id),
            dependent_type="__all_consumers__",
            dependent_id="*",
            consumer_kind="global",
            dependency_path=_stable_value(impact.get("changed_record") or {}),
            prerequisite_revision_vector=[],
            outcome_status="review_required",
            reason_code="dependency_graph_incomplete",
            review_rationale="The complete downstream dependency graph could not be proven. All derived outputs remain withheld until dependency enumeration is repaired and the correction is reassessed.",
            request_id=trace_request_id,
            correction_revision_sha256=correction_revision_sha256,
            created_by_caregiver_id=caregiver_id,
        ))
        created += 1
    elif impact_complete and pending_barriers:
        # A later successful full enumeration supersedes the global barrier.
        # Per-consumer review_required records remain independently enforced.
        for barrier in pending_barriers:
            db.add(CareDependencyReassessment(
                id=str(uuid.uuid4()),
                person_id=person_id,
                correction_id=str(barrier.correction_id),
                changed_record_type=str(barrier.changed_record_type),
                changed_record_id=str(barrier.changed_record_id),
                dependent_type="__all_consumers__",
                dependent_id="*",
                consumer_kind=str(barrier.consumer_kind),
                dependency_path=_stable_value(barrier.dependency_path or {}),
                prerequisite_revision_vector=_stable_value(barrier.prerequisite_revision_vector or []),
                outcome_status="reviewed_current",
                supersedes_id=str(barrier.id),
                review_rationale="A complete person-scoped dependency graph was successfully enumerated on reassessment. Known dependent consumers retain their individual review gates.",
                reason_code="dependency_graph_reenumerated_complete",
                request_id=trace_request_id,
                correction_revision_sha256=barrier.correction_revision_sha256,
                created_by_caregiver_id=caregiver_id,
            ))
            created += 1

    if created:
        db.flush()
    return {
        "status": "blocked_incomplete_impact" if not impact_complete else ("review_required" if created or existing_count else "no_declared_dependents"),
        "created_count": created,
        "existing_count": existing_count,
        "impacted_count": len(impacted),
        "impact_complete": impact.get("impact_complete") is True,
        "semantic_review_created_count": semantic_review_created,
        "semantic_review_existing_count": semantic_review_existing,
        "trace": {
            "request_id": trace_request_id,
            "correction_revision_sha256": correction_revision_sha256,
        },
    }


def care_dependency_review_state(
    db: Session,
    *,
    person_id: str,
    dependent_type: str,
    dependent_ids: list[str] | set[str],
) -> dict[str, Any]:
    """Return explicit clear/pending/unavailable state for a bounded dependent set."""
    requested_ids = {str(value).strip() for value in dependent_ids if str(value).strip()}
    if not requested_ids:
        return {"status": "clear", "checked": True, "blocked_ids": set()}
    try:
        with db.begin_nested():
            rows = db.query(CareDependencyReassessment).filter(
                CareDependencyReassessment.person_id == person_id,
                or_(
                    (CareDependencyReassessment.dependent_type == dependent_type)
                    & (CareDependencyReassessment.dependent_id.in_(sorted(requested_ids))),
                    (CareDependencyReassessment.dependent_type == "__all_consumers__")
                    & (CareDependencyReassessment.dependent_id == "*"),
                ),
            ).order_by(
                CareDependencyReassessment.created_at.asc(),
                CareDependencyReassessment.id.asc(),
            ).limit(MAX_CARE_DEPENDENCY_REASSESSMENTS_FOR_FRESHNESS + 1).all()
        if len(rows) > MAX_CARE_DEPENDENCY_REASSESSMENTS_FOR_FRESHNESS:
            return {"status": "unavailable", "checked": False, "blocked_ids": set(requested_ids)}
        reviewed_ids = reviewed_reassessment_ancestor_ids(rows)
        global_barrier = any(
            row.dependent_type == "__all_consumers__"
            and row.dependent_id == "*"
            and row.outcome_status == "review_required"
            and str(row.id) not in reviewed_ids
            for row in rows
        )
        blocked_ids = set(requested_ids) if global_barrier else {
            str(row.dependent_id)
            for row in rows
            if row.dependent_type == dependent_type
            and row.outcome_status == "review_required"
            and str(row.id) not in reviewed_ids
            and str(row.dependent_id) in requested_ids
        }
        return {
            "status": "review_required" if blocked_ids else "clear",
            "checked": True,
            "blocked_ids": blocked_ids,
        }
    except Exception:
        logger.exception("Bulk care dependency reassessment lookup failed")
        return {"status": "unavailable", "checked": False, "blocked_ids": set(requested_ids)}


def unresolved_care_dependency_ids(
    db: Session,
    *,
    person_id: str,
    dependent_type: str,
    dependent_ids: list[str] | set[str],
) -> set[str]:
    """Return pending dependent IDs in one bounded query; fail closed on uncertainty."""
    return care_dependency_review_state(
        db,
        person_id=person_id,
        dependent_type=dependent_type,
        dependent_ids=dependent_ids,
    )["blocked_ids"]


def has_unresolved_care_dependency_reassessment(
    db: Session,
    *,
    person_id: str,
    dependent_type: str,
    dependent_id: str,
) -> bool:
    """Return true when invalidation is pending or the ledger cannot be checked."""
    try:
        with db.begin_nested():
            rows = db.query(CareDependencyReassessment).filter(
                CareDependencyReassessment.person_id == person_id,
                or_(
                    (CareDependencyReassessment.dependent_type == dependent_type)
                    & (CareDependencyReassessment.dependent_id == dependent_id),
                    (CareDependencyReassessment.dependent_type == "__all_consumers__")
                    & (CareDependencyReassessment.dependent_id == "*"),
                ),
            ).order_by(
                CareDependencyReassessment.created_at.asc(),
                CareDependencyReassessment.id.asc(),
            ).limit(MAX_CARE_DEPENDENCY_REASSESSMENTS_FOR_FRESHNESS + 1).all()
        if len(rows) > MAX_CARE_DEPENDENCY_REASSESSMENTS_FOR_FRESHNESS:
            return True
        reviewed_ids = reviewed_reassessment_ancestor_ids(rows)
        return any(
            row.outcome_status == "review_required" and str(row.id) not in reviewed_ids
            for row in rows
        )
    except Exception:
        # The nested transaction owns any failed read state. Never roll back the
        # caller's larger source/review transaction from a freshness helper.
        logger.exception("Care dependency reassessment ledger could not be checked")
        return True


def record_care_dependency_reassessment_review(
    db: Session,
    *,
    person_id: str,
    dependent_type: str,
    dependent_id: str,
    caregiver_id: str,
    review_outcome: str = "reviewed_current",
    review_rationale: str | None = None,
    refresh_prerequisite_revision_vector: bool = False,
) -> dict[str, Any]:
    """Append caregiver review events for current dependent outputs.

    By default, every prerequisite revision (excluding the dependent output)
    must still match the vector captured when the correction was processed.
    Callers may opt into refreshing that vector only after independently
    verifying or rebuilding the dependent output against the latest sources.
    The refreshed vector is persisted with the review event for auditability.
    """
    if review_outcome not in {"reviewed_current", "reviewed_rejected", "reviewed_corrected"}:
        raise CareContinuityExecutionError("Unsupported dependent reassessment review outcome")
    if dependent_type == "__all_consumers__" or dependent_id == "*":
        raise CareContinuityExecutionError(
            "A person-wide dependency barrier can only be cleared by a complete correction dependency re-enumeration"
        )
    rows = db.query(CareDependencyReassessment).filter(
        CareDependencyReassessment.person_id == person_id,
        CareDependencyReassessment.dependent_type == dependent_type,
        CareDependencyReassessment.dependent_id == dependent_id,
    ).order_by(
        CareDependencyReassessment.created_at.asc(),
        CareDependencyReassessment.id.asc(),
    ).limit(MAX_CARE_DEPENDENCY_REASSESSMENTS_FOR_FRESHNESS + 1).all()
    if len(rows) > MAX_CARE_DEPENDENCY_REASSESSMENTS_FOR_FRESHNESS:
        raise CareContinuityExecutionError(
            "Dependency reassessment history exceeded its safe review bound; no outcome was written."
        )
    review_required = [row for row in rows if row.outcome_status == "review_required"]
    reviewed_ancestors = reviewed_reassessment_ancestor_ids(rows)
    pending = [row for row in review_required if str(row.id) not in reviewed_ancestors]
    if not pending:
        return {"status": "no_pending_reassessment", "reviewed_count": 0}
    successor_by_parent = {
        str(row.supersedes_id): row for row in rows if row.supersedes_id
    }

    def current_leaf(root):
        leaf = root
        visited: set[str] = set()
        while str(leaf.id) in successor_by_parent and str(leaf.id) not in visited:
            visited.add(str(leaf.id))
            leaf = successor_by_parent[str(leaf.id)]
        return leaf

    pending_leaves = [(root, current_leaf(root)) for root in pending]
    if any(leaf.outcome_status == "no_longer_applicable" for _root, leaf in pending_leaves):
        raise CareContinuityExecutionError(
            "A dependent marked no longer applicable must be resolved at its owning record before review can clear the dependency."
        )

    pairs = set()
    for row in pending:
        for item in (row.prerequisite_revision_vector or []):
            if not isinstance(item, dict):
                continue
            record_type = str(item.get("record_type") or "")
            record_id = str(item.get("record_id") or "")
            if record_type and record_id and not (
                record_type == dependent_type and record_id == dependent_id
            ):
                pairs.add((str(item.get("revision_table") or _DEPENDENCY_TARGET_TABLES.get(record_type, record_type)), record_id))

    latest_revisions: dict[tuple[str, str], int] = {}
    if pairs:
        table_names = sorted({table for table, _record_id in pairs})
        record_ids = sorted({record_id for _table, record_id in pairs})
        revisions = db.query(CareStateRevision).filter(
            CareStateRevision.person_id == person_id,
            CareStateRevision.target_type.in_(table_names),
            CareStateRevision.target_id.in_(record_ids),
        ).order_by(
            CareStateRevision.target_type.asc(),
            CareStateRevision.target_id.asc(),
            CareStateRevision.revision_number.desc(),
        ).all()
        for revision in revisions:
            key = (str(revision.target_type), str(revision.target_id))
            if key in pairs and key not in latest_revisions:
                latest_revisions[key] = int(revision.revision_number)

    for row in pending:
        for item in (row.prerequisite_revision_vector or []):
            if not isinstance(item, dict):
                continue
            record_type = str(item.get("record_type") or "")
            record_id = str(item.get("record_id") or "")
            if not record_type or not record_id or (
                record_type == dependent_type and record_id == dependent_id
            ):
                continue
            key = (
                str(item.get("revision_table") or _DEPENDENCY_TARGET_TABLES.get(record_type, record_type)),
                record_id,
            )
            captured = item.get("revision_number")
            current = latest_revisions.get(key)
            if current is None:
                raise CareContinuityExecutionError(
                    "A prerequisite revision is unavailable; regenerate the dependent output before review"
                )
            if not refresh_prerequisite_revision_vector:
                if item.get("revision_status") != "known" or captured is None:
                    raise CareContinuityExecutionError(
                        "A prerequisite revision is unavailable; regenerate the dependent output before review"
                    )
                if captured != current:
                    raise CareContinuityExecutionError(
                        "A prerequisite changed after this output was invalidated; regenerate it before review"
                    )

    for row, leaf in pending_leaves:
        reviewed_vector = []
        for item in (row.prerequisite_revision_vector or []):
            if not isinstance(item, dict):
                continue
            reviewed_item = dict(item)
            record_type = str(reviewed_item.get("record_type") or "")
            record_id = str(reviewed_item.get("record_id") or "")
            table_name = str(
                reviewed_item.get("revision_table")
                or _DEPENDENCY_TARGET_TABLES.get(record_type, record_type)
            )
            if refresh_prerequisite_revision_vector and record_type and record_id and not (
                record_type == dependent_type and record_id == dependent_id
            ):
                revision_number = latest_revisions.get((table_name, record_id))
                reviewed_item["revision_number"] = revision_number
                reviewed_item["revision_status"] = (
                    "known" if revision_number is not None else "no_revision_record"
                )
            reviewed_vector.append(reviewed_item)
        db.add(CareDependencyReassessment(
            id=str(uuid.uuid4()),
            person_id=person_id,
            correction_id=row.correction_id,
            changed_record_type=row.changed_record_type,
            changed_record_id=row.changed_record_id,
            dependent_type=row.dependent_type,
            dependent_id=row.dependent_id,
            consumer_kind=row.consumer_kind,
            dependency_path=_stable_value(row.dependency_path or []),
            prerequisite_revision_vector=_stable_value(reviewed_vector),
            outcome_status=review_outcome,
            supersedes_id=leaf.id,
            review_rationale=(str(review_rationale).strip()[:2000] if review_rationale else None),
            reason_code={
                "reviewed_current": "caregiver_reviewed_current_output",
                "reviewed_rejected": "caregiver_rejected_dependent_output",
                "reviewed_corrected": "caregiver_corrected_dependent_output",
            }[review_outcome],
            created_by_caregiver_id=caregiver_id,
        ))
    db.flush()
    return {"status": review_outcome, "reviewed_count": len(pending)}


class CareContinuityExecutionError(ValueError):
    """Raised when a workflow cannot prove its persisted source lineage."""


def _stable_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(key): _stable_value(value[key]) for key in sorted(value)}
    if isinstance(value, set):
        normalized = [_stable_value(item) for item in value]
        return sorted(
            normalized,
            key=lambda item: json.dumps(
                item, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            ),
        )
    if isinstance(value, (list, tuple)):
        return [_stable_value(item) for item in value]
    enum_value = getattr(value, "value", None)
    return enum_value if enum_value is not None else str(value)


def _row_state(row: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    return {field: _stable_value(getattr(row, field, None)) for field in fields}


def _execution_fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

def _snapshot_fingerprint(value: Any) -> str:
    """Fingerprint persisted JSON snapshots without copying them into receipts."""
    return _execution_fingerprint({"snapshot": _stable_value(value)})


def _receipt_result(receipt: CareContinuityExecutionReceipt, *, replay: bool) -> dict[str, Any]:
    refs = receipt.source_refs or {}
    event_ids = list(refs.get("source_event_ids") or [])
    evidence_ids = list(refs.get("source_evidence_ids") or [])
    return {
        "contract_version": "1.1",
        "workflow": receipt.workflow,
        "person_id": receipt.person_id,
        "source_caregiver_id": refs.get("source_caregiver_id"),
        "request_id": (refs.get("trace") or {}).get("request_id") if isinstance(refs.get("trace"), dict) else None,
        "source_event_id": event_ids[0] if len(event_ids) == 1 else None,
        "source_event_ids": event_ids,
        "source_evidence_id": evidence_ids[0] if len(evidence_ids) == 1 else None,
        "source_evidence_ids": evidence_ids,
        "source_related_evidence_ids": refs.get("source_related_evidence_ids") or [],
        "source_message_id": refs.get("source_message_id"),
        "source_conversation_id": refs.get("source_conversation_id"),
        "correction_id": refs.get("correction_id"),
        "source_contradiction_id": refs.get("source_contradiction_id"),
        "source_conflict_evidence_ids": refs.get("source_conflict_evidence_ids") or [],
        "source_action_id": refs.get("source_action_id"),
        "source_assertion_id": refs.get("source_assertion_id"),
        "source_assertion_ids": refs.get("source_assertion_ids") or ([refs["source_assertion_id"]] if refs.get("source_assertion_id") else []),
        "source_appointment_workspace_id": refs.get("source_appointment_workspace_id"),
        "source_appointment_workspace_revision_id": refs.get("source_appointment_workspace_revision_id"),
        "source_handoff_draft_id": refs.get("source_handoff_draft_id"),
        "source_handoff_draft_revision_number": refs.get("source_handoff_draft_revision_number"),
        "stages": receipt.stage_statuses or {},
        "lifecycle_status": receipt.status,
        "completed_in_caller_transaction_at": (
            _stable_value(getattr(receipt, "completed_in_caller_transaction_at", None))
            if getattr(receipt, "completed_in_caller_transaction_at", None) else None
        ),
        "execution_receipt_id": receipt.id,
        "idempotency_key": receipt.idempotency_key,
        "idempotent_replay": replay,
        "transaction_owner": receipt.transaction_owner,
    }


def execute_care_continuity_reconciliation(
    db: Session,
    person_id: str,
    *,
    workflow: str,
    source_caregiver_id: str | None = None,
    source_event_id: str | None = None,
    source_event_ids: list[str] | None = None,
    source_evidence_id: str | None = None,
    source_evidence_ids: list[str] | None = None,
    source_related_evidence_ids: list[str] | None = None,
    source_message_id: str | None = None,
    source_conversation_id: str | None = None,
    correction_id: str | None = None,
    source_contradiction_id: str | None = None,
    source_action_id: str | None = None,
    source_assertion_id: str | None = None,
    source_assertion_ids: list[str] | None = None,
    source_appointment_workspace_id: str | None = None,
    source_appointment_workspace_revision_id: str | None = None,
    source_handoff_draft_id: str | None = None,
    source_handoff_draft_revision_number: int | None = None,
    reconcile_lcr: bool = True,
    reference_time: datetime | None = None,
    stage_statuses: dict[str, str] | None = None,
    idempotency_key: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Validate persisted lineage and stage the shared LCR reconciliation.

    The function deliberately does not commit. Accepted review + resulting
    reconciliation must be committed by the caller as one transaction.
    """
    if not isinstance(person_id, str) or not person_id.strip():
        raise CareContinuityExecutionError("A person scope is required")
    if not isinstance(workflow, str) or not workflow.strip():
        raise CareContinuityExecutionError("A workflow identifier is required")
    event_ids = list(dict.fromkeys(
        [value for value in (source_event_ids or []) if isinstance(value, str) and value.strip()]
        + ([source_event_id] if source_event_id else [])
    ))
    evidence_ids = list(dict.fromkeys(
        [value for value in (source_evidence_ids or []) if isinstance(value, str) and value.strip()]
        + ([source_evidence_id] if source_evidence_id else [])
    ))
    related_evidence_ids = list(dict.fromkeys(
        value for value in (source_related_evidence_ids or [])
        if isinstance(value, str) and value.strip()
    ))
    assertion_ids = list(dict.fromkeys(
        [value for value in (source_assertion_ids or []) if isinstance(value, str) and value.strip()]
        + ([source_assertion_id] if source_assertion_id else [])
    ))
    # A full-person reassessment is intentionally scoped by the authenticated
    # care record, not by one arbitrary event. It is the only workflow allowed
    # to run without an individual source anchor; all mutation/review workflows
    # must still prove at least one persisted source reference.
    full_person_reassessment = workflow == "explicit_change_reassessment"
    if (
        not event_ids and not evidence_ids and not related_evidence_ids
        and not source_message_id and not correction_id
        and not source_contradiction_id and not source_action_id
        and not assertion_ids and not source_appointment_workspace_id
        and not source_handoff_draft_id and not full_person_reassessment
    ):
        raise CareContinuityExecutionError("At least one persisted source reference is required")
    if source_message_id and (not source_conversation_id or not source_caregiver_id):
        raise CareContinuityExecutionError(
            "A Companion source message must include its conversation and caregiver references"
        )

    person = db.query(Person).filter(Person.id == person_id).first()
    if person is None:
        raise CareContinuityExecutionError("The care record could not be verified")

    events = []
    for event_id in event_ids:
        event = db.query(CareEvent).filter(
            CareEvent.id == event_id,
            CareEvent.person_id == person_id,
        ).first()
        if event is None:
            raise CareContinuityExecutionError(
                "A source event is missing or belongs to another care record"
            )
        events.append(event)

    evidence_rows = []
    for evidence_id in evidence_ids:
        evidence = db.query(Evidence).filter(
            Evidence.id == evidence_id,
            Evidence.person_id == person_id,
            Evidence.evidence_status.is_(None)
            | (func.lower(Evidence.evidence_status) != "deleted_by_caregiver"),
        ).first()
        if evidence is None:
            raise CareContinuityExecutionError(
                "The source evidence is missing or belongs to another care record"
            )
        evidence_rows.append(evidence)

    related_evidence_rows = []
    if related_evidence_ids:
        related_evidence_rows = db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(related_evidence_ids),
        ).all()
        if {str(row.id) for row in related_evidence_rows} != set(related_evidence_ids):
            raise CareContinuityExecutionError(
                "Related source evidence is missing or belongs to another care record"
            )

    # Infer source attribution only when all supplied persisted records resolve
    # to one caregiver. Mixed-author records must remain unattributed.
    resolved_source_caregiver_id = source_caregiver_id
    if resolved_source_caregiver_id is None:
        source_authors = {
            str(value)
            for value in (
                [getattr(event, "created_by_caregiver_id", None) for event in events]
                + [getattr(item, "uploaded_by_caregiver_id", None) for item in evidence_rows]
            )
            if value
        }
        if len(source_authors) == 1:
            resolved_source_caregiver_id = next(iter(source_authors))

    if source_caregiver_id and any(
        str(getattr(event, "created_by_caregiver_id", None)) != str(source_caregiver_id)
        for event in events
    ):
        raise CareContinuityExecutionError(
            "A source event was not created by the authenticated caregiver"
        )
    if source_caregiver_id and any(
        str(getattr(item, "uploaded_by_caregiver_id", None)) != str(source_caregiver_id)
        for item in evidence_rows
    ):
        raise CareContinuityExecutionError(
            "The source evidence was not uploaded by the authenticated caregiver"
        )
    if events and evidence_rows:
        linked_ids = {
            str(evidence_id)
            for event in events
            for evidence_id in (event.evidence_ids or [])
        }
        if not set(evidence_ids).issubset(linked_ids):
            raise CareContinuityExecutionError(
                "The source evidence is not linked to the supplied source events"
            )
    if events and related_evidence_rows:
        linked_ids = {
            str(evidence_id)
            for event in events
            for evidence_id in (event.evidence_ids or [])
        }
        if not set(related_evidence_ids).issubset(linked_ids):
            raise CareContinuityExecutionError(
                "Related source evidence is not linked to the supplied source events"
            )

    source_action = None
    action_source_evidence_rows = []
    action_source_event = None
    if source_action_id:
        source_action = db.query(Action).filter(
            Action.id == source_action_id,
            Action.person_id == person_id,
        ).first()
        if source_action is None:
            raise CareContinuityExecutionError(
                "The registered action is missing or belongs to another care record"
            )
        action_evidence_ids = list(dict.fromkeys(
            [str(source_action.source_evidence_id)]
            + [str(value) for value in (source_action.source_evidence_ids or []) if value]
        ))
        for action_evidence_id in action_evidence_ids:
            action_evidence = db.query(Evidence).filter(
                Evidence.id == action_evidence_id,
                Evidence.person_id == person_id,
            ).first()
            if action_evidence is None:
                raise CareContinuityExecutionError(
                    "The registered action references evidence missing from or outside this care record"
                )
            action_source_evidence_rows.append(action_evidence)
        if source_action.depends_on_event_id:
            action_source_event = db.query(CareEvent).filter(
                CareEvent.id == source_action.depends_on_event_id,
                CareEvent.person_id == person_id,
            ).first()
            if action_source_event is None:
                raise CareContinuityExecutionError(
                    "The registered action references an event missing from or outside this care record"
                )

    contradiction = None
    conflict_evidence_rows = []
    if source_contradiction_id:
        contradiction = db.query(Contradiction).filter(
            Contradiction.id == source_contradiction_id,
            Contradiction.person_id == person_id,
        ).first()
        if contradiction is None:
            raise CareContinuityExecutionError(
                "The source conflict is missing or belongs to another care record"
            )
        persisted_assertion_ids = list(dict.fromkeys(
            str(value) for value in (contradiction.source_assertion_ids or []) if value
        ))
        if sorted(persisted_assertion_ids) != sorted(assertion_ids):
            raise CareContinuityExecutionError(
                "The supplied source assertions do not match the conflict's persisted lineage"
            )
        if contradiction.event_id:
            conflict_event = db.query(CareEvent).filter(
                CareEvent.id == contradiction.event_id,
                CareEvent.person_id == person_id,
            ).first()
            if conflict_event is None:
                raise CareContinuityExecutionError(
                    "The source conflict references an event missing from or outside this care record"
                )
        for conflict_evidence_id in (contradiction.evidence_ids or []):
            conflict_evidence = db.query(Evidence).filter(
                Evidence.id == str(conflict_evidence_id),
                Evidence.person_id == person_id,
            ).first()
            if conflict_evidence is None:
                raise CareContinuityExecutionError(
                    "The source conflict references evidence missing from or outside this care record"
                )
            conflict_evidence_rows.append(conflict_evidence)

    assertion_rows = []
    for assertion_id in assertion_ids:
        assertion = db.query(CareAssertion).filter(
            CareAssertion.id == assertion_id,
            CareAssertion.person_id == person_id,
        ).first()
        if assertion is None:
            raise CareContinuityExecutionError(
                "A source assertion is missing or belongs to another care record"
            )

        # An assertion is only as trustworthy as its own persisted lineage.
        # Validate every evidence reference carried by each source assertion,
        # including when the caller did not separately supply evidence IDs.
        assertion_evidence_ids = list(dict.fromkeys(
            value for value in (assertion.evidence_ids or [])
            if isinstance(value, str) and value.strip()
        ))
        for evidence_id in assertion_evidence_ids:
            linked_evidence = db.query(Evidence).filter(
                Evidence.id == evidence_id,
                Evidence.person_id == person_id,
            ).first()
            if linked_evidence is None:
                raise CareContinuityExecutionError(
                    "A source assertion references evidence missing from or outside this care record"
                )

        if assertion.source_event_id:
            assertion_event = db.query(CareEvent).filter(
                CareEvent.id == assertion.source_event_id,
                CareEvent.person_id == person_id,
            ).first()
            if assertion_event is None:
                raise CareContinuityExecutionError(
                    "A source assertion references an event missing from or outside this care record"
                )
            if event_ids and assertion.source_event_id not in event_ids:
                raise CareContinuityExecutionError(
                    "A source assertion does not belong to the supplied source events"
                )

        if assertion.source_message_id:
            assertion_creator_id = getattr(assertion, "created_by_caregiver_id", None)
            if not assertion.source_conversation_id or not assertion_creator_id:
                raise CareContinuityExecutionError(
                    "A Companion message source assertion is missing its conversation or creator lineage"
                )
            assertion_conversation = db.query(ConversationSession).filter(
                ConversationSession.id == assertion.source_conversation_id,
                ConversationSession.person_id == person_id,
                ConversationSession.caregiver_id == assertion_creator_id,
            ).first()
            assertion_message = db.query(ConversationMessage).filter(
                ConversationMessage.id == assertion.source_message_id,
                ConversationMessage.session_id == assertion.source_conversation_id,
                ConversationMessage.role == "user",
            ).first()
            if assertion_conversation is None or assertion_message is None:
                raise CareContinuityExecutionError(
                    "A source assertion references a Companion message missing from or outside this care record"
                )

        if source_message_id and (
            str(assertion.source_message_id or "") != str(source_message_id)
            or str(assertion.source_conversation_id or "") != str(source_conversation_id)
        ):
            raise CareContinuityExecutionError(
                "A source assertion does not belong to the supplied Companion message"
            )
        assertion_rows.append(assertion)

    assertion_evidence_union = {
        str(value)
        for row in assertion_rows
        for value in (row.evidence_ids or [])
        if isinstance(value, str) and value.strip()
    }
    if evidence_ids and assertion_rows and not set(evidence_ids).issubset(assertion_evidence_union):
        raise CareContinuityExecutionError(
            "The supplied evidence is not part of the source assertions' persisted lineage"
        )
    assertion = assertion_rows[0] if len(assertion_rows) == 1 else None

    appointment_workspace = None
    appointment_revision = None
    if bool(source_appointment_workspace_id) != bool(source_appointment_workspace_revision_id):
        raise CareContinuityExecutionError(
            "An appointment workspace and its persisted revision must be supplied together"
        )
    if source_appointment_workspace_id and source_appointment_workspace_revision_id:
        appointment_workspace = db.query(AppointmentWorkspaceRecord).filter(
            AppointmentWorkspaceRecord.id == source_appointment_workspace_id,
            AppointmentWorkspaceRecord.person_id == person_id,
        ).first()
        appointment_revision = db.query(AppointmentWorkspaceRevision).filter(
            AppointmentWorkspaceRevision.id == source_appointment_workspace_revision_id,
            AppointmentWorkspaceRevision.record_id == source_appointment_workspace_id,
            AppointmentWorkspaceRevision.person_id == person_id,
        ).first()
        if appointment_workspace is None or appointment_revision is None:
            raise CareContinuityExecutionError(
                "The appointment workspace revision is missing or belongs to another care record"
            )
        if source_caregiver_id and (
            str(appointment_revision.changed_by_caregiver_id) != str(source_caregiver_id)
        ):
            raise CareContinuityExecutionError(
                "The appointment workspace revision was not created by the authenticated caregiver"
            )
        if (
            getattr(appointment_workspace, "version_number", None) is None
            or getattr(appointment_revision, "revision_number", None) is None
            or int(appointment_revision.revision_number) != int(appointment_workspace.version_number)
        ):
            raise CareContinuityExecutionError(
                "The appointment workspace revision is superseded and cannot be reconciled"
            )

    handoff_draft = None
    handoff_revision = None
    if bool(source_handoff_draft_id) != bool(source_handoff_draft_revision_number):
        raise CareContinuityExecutionError(
            "A handoff draft and its persisted revision must be supplied together"
        )
    if source_handoff_draft_id and source_handoff_draft_revision_number:
        handoff_draft = db.query(HandoffDraft).filter(
            HandoffDraft.id == source_handoff_draft_id,
            HandoffDraft.person_id == person_id,
            HandoffDraft.caregiver_id == source_caregiver_id,
        ).first()
        handoff_revision = db.query(HandoffDraftRevision).filter(
            HandoffDraftRevision.draft_id == source_handoff_draft_id,
            HandoffDraftRevision.person_id == person_id,
            HandoffDraftRevision.caregiver_id == source_caregiver_id,
            HandoffDraftRevision.revision_number == source_handoff_draft_revision_number,
        ).first()
        if handoff_draft is None or handoff_revision is None:
            raise CareContinuityExecutionError(
                "The handoff draft revision is missing or belongs to another care record or caregiver"
            )
        if (
            getattr(handoff_draft, "revision_number", None) is None
            or int(handoff_draft.revision_number) != int(handoff_revision.revision_number)
        ):
            raise CareContinuityExecutionError(
                "The handoff draft revision is superseded and cannot be used for approval or delivery"
            )

    correction = None
    correction_target_event = None
    correction_target_assertion = None
    if correction_id:
        correction = db.query(Correction).filter(
            Correction.id == correction_id,
            Correction.person_id == person_id,
        ).first()
        if correction is None:
            raise CareContinuityExecutionError(
                "The correction is missing or belongs to another care record"
            )
        if source_caregiver_id and str(correction.caregiver_id) != str(source_caregiver_id):
            raise CareContinuityExecutionError(
                "The correction was not created by the authenticated caregiver"
            )
        if correction.target_type == "care_event":
            correction_target_event = db.query(CareEvent).filter(
                CareEvent.id == correction.target_id,
                CareEvent.person_id == person_id,
            ).first()
            if correction_target_event is None:
                raise CareContinuityExecutionError(
                    "The correction target event is missing or belongs to another care record"
                )
            if event_ids and str(correction.target_id) not in set(event_ids):
                raise CareContinuityExecutionError(
                    "The correction target event does not match the supplied source event"
                )
        elif correction.target_type == "care_assertion":
            correction_target_assertion = db.query(CareAssertion).filter(
                CareAssertion.id == correction.target_id,
                CareAssertion.person_id == person_id,
            ).first()
            if correction_target_assertion is None:
                raise CareContinuityExecutionError(
                    "The correction target assertion is missing or belongs to another care record"
                )

    # Corrections must enumerate every explicitly linked downstream consumer
    # before the execution receipt can describe the reconciliation as complete.
    # This is a bounded, person-scoped graph read; it never guesses links.
    correction_dependency_impact = None
    correction_dependency_reassessment = None
    if correction is not None:
        correction_root_type = str(correction.target_type or "").strip()
        correction_root_id = str(correction.target_id or "").strip()
        if correction_root_type not in {"care_event", "care_assertion", "insight"} or not correction_root_id:
            raise CareContinuityExecutionError("The correction target cannot be used for dependency reassessment")
        dependency_rows, relationship_limit_exceeded = _load_correction_dependency_edges(
            db, person_id=person_id, limit=10000,
        )
        correction_dependency_impact = build_typed_record_dependency_impact(
            dependency_rows,
            correction_root_type,
            correction_root_id,
            incomplete=relationship_limit_exceeded,
        )
        endpoint_validation = _validate_typed_dependency_impact_endpoints(
            db,
            person_id=person_id,
            impact=correction_dependency_impact,
        )
        correction_dependency_impact["endpoint_validation"] = endpoint_validation
        semantic_review_scan = _load_semantic_correction_review_candidates(
            db,
            person_id=person_id,
            correction=correction,
        )
        correction_dependency_impact["semantic_review_scan"] = {
            key: value for key, value in semantic_review_scan.items() if key != "candidates"
        }
        correction_dependency_impact["semantic_review_candidates"] = semantic_review_scan.get("candidates", [])
        if semantic_review_scan.get("complete") is not True:
            correction_dependency_impact["impact_complete"] = False
            correction_dependency_impact["status"] = "incomplete"
            correction_dependency_impact["interpretation_limit"] = (
                str(correction_dependency_impact.get("interpretation_limit") or "")
                + " Semantic relationship review was truncated or unavailable; downstream outputs remain blocked until the related-claim scan completes."
            ).strip()
        correction_dependency_reassessment = _persist_correction_dependency_reassessments(
            db,
            person_id=person_id,
            correction=correction,
            impact=correction_dependency_impact,
            caregiver_id=source_caregiver_id,
            request_id=request_id or current_request_id(),
        )

    conversation = None
    message = None
    if source_message_id:
        conversation = db.query(ConversationSession).filter(
            ConversationSession.id == source_conversation_id,
            ConversationSession.person_id == person_id,
            ConversationSession.caregiver_id == source_caregiver_id,
        ).first()
        if conversation is None:
            raise CareContinuityExecutionError(
                "The Companion conversation is missing or belongs to another care record"
            )
        message = db.query(ConversationMessage).filter(
            ConversationMessage.id == source_message_id,
            ConversationMessage.session_id == source_conversation_id,
            ConversationMessage.role == "user",
        ).first()
        if message is None:
            raise CareContinuityExecutionError(
                "The original caregiver-authored Companion message could not be verified"
            )

    stages = {
        "source_preservation": "verified",
        "evidence": "verified" if evidence_rows else "not_applicable",
        "source_message": "verified" if message is not None else "not_applicable",
        "appointment_workspace_source": "verified" if appointment_workspace is not None else "not_applicable",
        "appointment_workspace_revision": "verified" if appointment_revision is not None else "not_applicable",
        "handoff_draft": "verified" if handoff_draft is not None else "not_applicable",
        "handoff_draft_revision": "verified" if handoff_revision is not None else "not_applicable",
        "extraction": "not_applicable",
        "assessment": "not_applicable",
        "review": "not_required",
        "reconciliation": (
            "not_started" if reconcile_lcr else "not_applicable_read_only_output"
        ),
        "longitudinal_retrieval": "not_verified",
        "typed_dependency_impact": (
            "complete" if correction_dependency_impact and correction_dependency_impact.get("impact_complete")
            else "incomplete" if correction_dependency_impact else "not_applicable"
        ),
        "dependent_reassessment": (
            correction_dependency_reassessment.get("status")
            if correction_dependency_reassessment else "not_applicable"
        ),
    }
    if stage_statuses:
        allowed = {
            "extraction": {"available", "pending", "failed", "not_applicable"},
            "assessment": {"available", "pending", "failed", "not_applicable"},
            "review": {"required", "completed", "not_required", "pending"},
            "reconciliation": {"pending", "failed"},
        }
        for name, value in stage_statuses.items():
            if name not in allowed or value not in allowed[name]:
                raise CareContinuityExecutionError(
                    f"Unsupported execution stage status: {name}={value}"
                )
            stages[name] = value

    failed_source_stage = any(stages.get(name) == "failed" for name in ("extraction", "assessment"))
    pending_source_stage = any(stages.get(name) == "pending" for name in ("extraction", "assessment"))
    pending_caregiver_review = stages.get("review") in {"required", "pending"}
    pending_reconciliation = stages.get("reconciliation") == "pending"
    dependency_impact_blocked = bool(
        correction_dependency_impact
        and correction_dependency_impact.get("impact_complete") is not True
    )
    should_reconcile = bool(
        reconcile_lcr
        and not failed_source_stage
        and not pending_source_stage
        and not pending_caregiver_review
        and not pending_reconciliation
        and not dependency_impact_blocked
    )
    if dependency_impact_blocked:
        # Do not run a person-level rebuild while known downstream consumers
        # have not been enumerated. Doing so could refresh the LCR while leaving
        # dependent appointments, decisions, handoffs, or summaries current-looking.
        stages["typed_dependency_impact"] = "incomplete_fail_closed"
        stages["reconciliation"] = "blocked_incomplete_dependency_impact"
        lifecycle_status = "blocked_incomplete_dependency_impact"
    elif pending_reconciliation:
        stages["reconciliation"] = "pending"
        lifecycle_status = "awaiting_reconciliation"
    elif stages.get("reconciliation") == "failed":
        stages["reconciliation"] = "failed"
        lifecycle_status = "reconciliation_failed"
    elif failed_source_stage:
        stages["reconciliation"] = "blocked_by_failed_source_stage"
        lifecycle_status = "blocked_by_failed_source_stage"
    elif pending_source_stage:
        stages["reconciliation"] = "blocked_pending_source_processing"
        lifecycle_status = "awaiting_source_processing"
    elif pending_caregiver_review:
        stages["reconciliation"] = "blocked_pending_caregiver_review"
        lifecycle_status = "awaiting_review"
    elif should_reconcile:
        stages["reconciliation"] = "staged_in_caller_transaction"
        lifecycle_status = "reconciliation_staged"
    else:
        stages["reconciliation"] = "not_applicable_read_only_output"
        lifecycle_status = "read_only_output"

    source_refs = {
        "source_caregiver_id": resolved_source_caregiver_id,
        "source_event_ids": sorted(event_ids),
        "source_evidence_ids": sorted(evidence_ids),
        "source_related_evidence_ids": sorted(related_evidence_ids),
        "source_message_id": source_message_id,
        "source_conversation_id": source_conversation_id,
        "correction_id": correction_id,
        "source_contradiction_id": source_contradiction_id,
        "source_conflict_evidence_ids": sorted({str(row.id) for row in conflict_evidence_rows}),
        "source_action_id": source_action_id,
        "source_assertion_id": source_assertion_id,
        "source_assertion_ids": sorted(assertion_ids),
        "source_appointment_workspace_id": source_appointment_workspace_id,
        "source_appointment_workspace_revision_id": source_appointment_workspace_revision_id,
        "source_handoff_draft_id": source_handoff_draft_id,
        "source_handoff_draft_revision_number": source_handoff_draft_revision_number,
        "correction_dependency_impact": correction_dependency_impact,
        "correction_dependency_reassessment": correction_dependency_reassessment,
    }
    source_state = {
        "events": sorted([
            _row_state(event, ("id", "event_type", "occurred_at", "event_time", "created_at", "updated_at", "evidence_ids", "status"))
            for event in events
        ], key=lambda item: str(item.get("id") or "")),
        "evidence": sorted([
            _row_state(item, ("id", "evidence_status", "uploaded_at", "recorded_at", "original_filename", "source_type", "reported_at", "source_text_sha256", "origin_channel", "original_source_reference", "ingestion_request_sha256"))
            for item in evidence_rows
        ], key=lambda item: str(item.get("id") or "")),
        "related_evidence": sorted([
            _row_state(item, ("id", "evidence_status", "uploaded_at", "recorded_at", "original_filename", "source_type", "reported_at", "source_text_sha256", "origin_channel", "original_source_reference", "ingestion_request_sha256"))
            for item in related_evidence_rows
        ], key=lambda item: str(item.get("id") or "")),
        "assertion": _row_state(assertion, ("id", "assertion_status", "epistemic_state", "asserted_value", "is_baseline", "updated_by_caregiver_id", "recorded_at")) if assertion is not None else None,
        "assertions": sorted([
            _row_state(row, ("id", "assertion_status", "epistemic_state", "asserted_value", "is_baseline", "updated_by_caregiver_id", "recorded_at"))
            for row in assertion_rows
        ], key=lambda item: str(item.get("id") or "")),
        "correction": _row_state(correction, ("id", "created_at", "caregiver_id", "target_type", "target_id", "original_text", "corrected_text", "reason", "processing_status", "processed_at", "request_sha256")) if correction is not None else None,
        "correction_target_event": _row_state(correction_target_event, ("id", "event_type", "occurred_at", "status", "evidence_ids")) if correction_target_event is not None else None,
        "correction_target_assertion": _row_state(correction_target_assertion, ("id", "subject_type", "subject_id", "field", "assertion_status", "epistemic_state", "asserted_value", "evidence_ids", "recorded_at")) if correction_target_assertion is not None else None,
        "contradiction": _row_state(contradiction, ("id", "subject_type", "subject_id", "field", "description", "event_id", "effective_from", "effective_to", "evidence_ids", "source_assertion_ids", "resolution_status", "resolution_notes", "resolution_scope", "unresolved_remainder", "resolved_at", "resolved_by_caregiver_id", "updated_at")) if contradiction is not None else None,
        "contradiction_source_evidence": sorted([
            _row_state(row, ("id", "evidence_status", "source_type", "uploaded_at", "recorded_at", "source_text_sha256"))
            for row in conflict_evidence_rows
        ], key=lambda item: str(item.get("id") or "")),
        "registered_action": _row_state(source_action, ("id", "person_id", "source_evidence_id", "source_evidence_ids", "depends_on_event_id", "status", "version", "approved_at", "completed_at", "deferred_until", "cancelled_at", "expired_at", "updated_at")) if source_action is not None else None,
        "registered_action_source_evidence": sorted([
            _row_state(row, ("id", "evidence_status", "source_type", "uploaded_at", "recorded_at", "source_text_sha256"))
            for row in action_source_evidence_rows
        ], key=lambda item: str(item.get("id") or "")),
        "registered_action_source_event": _row_state(action_source_event, ("id", "event_type", "occurred_at", "status", "evidence_ids")) if action_source_event is not None else None,
        "message": (
            {
                "id": message.id,
                "role": message.role,
                "created_at": _stable_value(getattr(message, "created_at", None)),
                "content_fingerprint": hashlib.sha256(str(getattr(message, "content", "") or "").encode("utf-8")).hexdigest(),
            } if message is not None else None
        ),
        # Receipts identify exact immutable content, not only revision IDs.
        "appointment_revision": {
            **_row_state(appointment_revision, ("id", "revision_number", "changed_at", "created_at")),
            "payload_fingerprint": _snapshot_fingerprint(appointment_revision.payload),
        } if appointment_revision is not None else None,
        "handoff_revision": {
            **_row_state(handoff_revision, ("draft_id", "revision_number", "created_at", "content_sha256", "change_type", "created_by_caregiver_id")),
            "content_fingerprint": _snapshot_fingerprint(handoff_revision.content),
            "source_snapshot_fingerprint": _snapshot_fingerprint(handoff_revision.source_snapshot),
        } if handoff_revision is not None else None,
    }
    if idempotency_key is not None and (
        not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 256
    ):
        raise CareContinuityExecutionError("An idempotency key must contain 1–256 characters")
    request_fingerprint = _execution_fingerprint({
        "person_id": person_id,
        "workflow": workflow,
        "source_refs": source_refs,
        "source_state": source_state,
        "stage_statuses": stages,
        "reconcile_lcr": bool(reconcile_lcr),
        "reference_time": _stable_value(reference_time),
    })
    # Trace metadata is deliberately added after request/idempotency fingerprints are
    # computed: a retry has a new HTTP request ID but must replay the same durable
    # care operation rather than creating a second execution receipt.
    originating_request_id = (
        request_id.strip() if isinstance(request_id, str) and request_id.strip()
        else current_request_id()
    )
    if originating_request_id:
        source_refs["trace"] = {"request_id": originating_request_id}

    idempotency_fingerprint = (
        _execution_fingerprint({
            "person_id": person_id,
            "workflow": workflow,
            "caller_idempotency_key": idempotency_key.strip(),
        })
        if isinstance(idempotency_key, str)
        else request_fingerprint
    )

    # Serialize same-key executions inside PostgreSQL's caller-owned transaction.
    # This prevents two concurrent retries from both passing the receipt lookup.
    try:
        bind = db.get_bind()
        if getattr(getattr(bind, "dialect", None), "name", None) == "postgresql":
            db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                {"lock_key": f"care-continuity-execution:{person_id}:{workflow}:{idempotency_fingerprint}"},
            )
    except AttributeError:
        # Lightweight unit-test sessions may not expose a SQLAlchemy bind.
        pass

    existing_receipt = db.query(CareContinuityExecutionReceipt).filter(
        CareContinuityExecutionReceipt.person_id == person_id,
        CareContinuityExecutionReceipt.workflow == workflow,
        CareContinuityExecutionReceipt.idempotency_key == idempotency_fingerprint,
    ).first()
    if existing_receipt is not None:
        if existing_receipt.request_fingerprint != request_fingerprint:
            raise CareContinuityExecutionError(
                "This idempotency key was already used for a different care operation"
            )
        return _receipt_result(existing_receipt, replay=True)

    # Run reconciliation before constructing the append-only receipt. The
    # receipt is inserted only after every stage has completed in this
    # caller-owned transaction. If reconciliation fails, the caller rolls the
    # transaction back and no success-shaped receipt can survive.
    if should_reconcile:
        reconciliation_result = reconcile_person_change_intelligence(
            db, person_id, reference_time,
            protected_assertion_ids=assertion_ids or None,
        )
        if isinstance(reconciliation_result, dict):
            reported_stages = reconciliation_result.get("stage_statuses")
            if isinstance(reported_stages, dict):
                stages.update({
                    str(name): str(status)
                    for name, status in reported_stages.items()
                    if isinstance(name, str) and isinstance(status, str)
                })
        db.flush()
        reconciliation_status = (
            str(reconciliation_result.get("status") or "completed")
            if isinstance(reconciliation_result, dict) else "completed"
        )
        if reconciliation_status == "degraded":
            # Preserve the source write and an honest durable receipt, but do
            # not stamp a full-reconciliation completion time or success status.
            stages["reconciliation"] = "degraded_in_caller_transaction"
            lifecycle_status = "degraded_in_caller_transaction"
        elif reconciliation_status == "completed_with_noncritical_failure":
            # Notification delivery is downstream and non-critical. Preserve
            # its explicit failed stage, but do not block the saved care update
            # or mislabel completed evidence reconciliation as degraded.
            stages["reconciliation"] = "completed_in_caller_transaction"
            lifecycle_status = "completed_in_caller_transaction"
        else:
            stages["reconciliation"] = "completed_in_caller_transaction"
            lifecycle_status = "completed_in_caller_transaction"

    if (
        should_reconcile
        and lifecycle_status == "completed_in_caller_transaction"
        and correction_dependency_reassessment
        and correction_dependency_reassessment.get("status") == "review_required"
    ):
        # The corrected source and LCR reconciliation are committed, but every
        # explicitly linked downstream output remains invalid until its own
        # caregiver/domain review is appended.
        lifecycle_status = "completed_with_dependent_review_required"
        stages["dependent_reassessment"] = "review_required"

    completion_time = (
        datetime.now(timezone.utc)
        if should_reconcile and lifecycle_status in {
            "completed_in_caller_transaction",
            "completed_with_dependent_review_required",
        }
        else None
    )
    receipt = CareContinuityExecutionReceipt(
        id=str(uuid.uuid4()),
        person_id=person_id,
        workflow=workflow,
        idempotency_key=idempotency_fingerprint,
        request_fingerprint=request_fingerprint,
        source_refs=source_refs,
        stage_statuses=stages,
        status=lifecycle_status,
        reconciliation_requested=bool(reconcile_lcr),
        reconciliation_staged_at=completion_time,
        completed_in_caller_transaction_at=completion_time,
        transaction_owner="caller",
    )
    db.add(receipt)
    db.flush()

    return _receipt_result(receipt, replay=False)
 

def recover_pending_situation_captures(
    db: Session,
    person_id: str,
    *,
    limit: int = 100,
) -> dict[str, Any]:
    """Retry persisted situation captures whose derived reconciliation never committed.

    The source event/evidence and pending marker are committed before the first
    derived pass. Completed execution receipts are the durable replay proof.
    This function never edits/deletes append-only receipts and never commits;
    the caller owns the transaction and therefore the row-lock lifetime.
    """
    bounded_limit = max(1, min(int(limit or 100), 500))
    pending_filters = (
        CareContinuityExecutionReceipt.person_id == person_id,
        CareContinuityExecutionReceipt.workflow == "situation_capture_pending",
        CareContinuityExecutionReceipt.status == "awaiting_reconciliation",
    )
    pending_count = db.query(CareContinuityExecutionReceipt).filter(
        *pending_filters
    ).count()
    if not pending_count:
        return {
            "status": "no_pending_work",
            "pending_count": 0,
            "recovered_count": 0,
            "skipped_count": 0,
        }

    recovered: list[dict[str, Any]] = []
    skipped = 0
    scanned = 0
    visited_marker_ids: set[str] = set()
    batch_size = 100
    # A recovery pass must be bounded even when every queued marker is malformed
    # or points to a source that has since been removed. Otherwise a large
    # unprocessable backlog can monopolize a request indefinitely.
    scan_limit = min(max(100, bounded_limit * 5), 2500)
    while len(recovered) < bounded_limit and scanned < scan_limit:
        # Process bounded pages. Excluding already inspected append-only markers
        # prevents one malformed or permanently missing source from pinning the
        # oldest page and starving later recoverable captures.
        batch_query = db.query(CareContinuityExecutionReceipt).filter(
            *pending_filters
        )
        if visited_marker_ids:
            batch_query = batch_query.filter(
                CareContinuityExecutionReceipt.id.notin_(visited_marker_ids)
            )
        batch = (
            batch_query
            .order_by(
                CareContinuityExecutionReceipt.created_at.asc(),
                CareContinuityExecutionReceipt.id.asc(),
            )
            .limit(min(batch_size, scan_limit - scanned))
            .with_for_update(skip_locked=True)
            .all()
        )
        if not batch:
            break

        new_markers = [
            marker for marker in batch
            if str(getattr(marker, "id", None) or f"object:{id(marker)}") not in visited_marker_ids
        ]
        if not new_markers:
            break
        for marker in new_markers:
            marker_id = str(getattr(marker, "id", None) or f"object:{id(marker)}")
            if marker_id in visited_marker_ids:
                continue
            if len(recovered) >= bounded_limit:
                break
            visited_marker_ids.add(marker_id)
            scanned += 1
            refs = marker.source_refs if isinstance(marker.source_refs, dict) else {}
            event_ids = [
                str(value) for value in (refs.get("source_event_ids") or []) if value
            ]
            evidence_ids = [
                str(value) for value in (refs.get("source_evidence_ids") or []) if value
            ]
            if len(event_ids) != 1:
                skipped += 1
                continue
            event_id = event_ids[0]
            event = db.query(CareEvent).filter(
                CareEvent.id == event_id,
                CareEvent.person_id == person_id,
            ).first()
            if event is None:
                skipped += 1
                continue
            # Evidence may have been physically removed by a privacy lifecycle
            # operation after capture. Preserve original event lineage while
            # passing only still-addressable same-person evidence to detectors.
            existing_related_evidence_ids = [
                str(row[0])
                for row in db.query(Evidence.id).filter(
                    Evidence.person_id == person_id,
                    Evidence.id.in_(evidence_ids or ["__none__"]),
                ).all()
            ] if evidence_ids else []
            result = execute_care_continuity_reconciliation(
                db,
                person_id,
                workflow="situation_capture",
                source_caregiver_id=refs.get("source_caregiver_id"),
                source_event_id=event_id,
                source_related_evidence_ids=existing_related_evidence_ids,
                reference_time=getattr(event, "occurred_at", None),
            )
            recovered.append({
                "source_event_id": event_id,
                "execution_receipt_id": result.get("execution_receipt_id"),
                "idempotent_replay": bool(result.get("idempotent_replay")),
                "lifecycle_status": result.get("lifecycle_status"),
            })

    more_pending = len(visited_marker_ids) < pending_count
    status = (
        "completed" if recovered
        else "scan_limit_reached" if more_pending and scanned >= scan_limit
        else "work_claimed_elsewhere" if more_pending
        else "no_recoverable_work"
    )
    return {
        "status": status,
        "pending_count": pending_count,
        "scanned_count": scanned,
        "scan_limit": scan_limit,
        "recovered_count": len(recovered),
        "skipped_count": skipped,
        "items": recovered,
    }
