"""Durable care-continuity audit records.

The revision log is generated from ORM changes to the care-state models listed in
TRACKED_TABLES. It preserves before/after snapshots; it never rewrites source evidence.
"""
from __future__ import annotations

import json
import uuid
from datetime import date, datetime
from enum import Enum

from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint, Index
)
from sqlalchemy.sql import func
from sqlalchemy import event, inspect, select, text
from sqlalchemy.orm import Session

from app.core.database import Base
from app.core.types import JSONList


class CareContinuityExecutionReceipt(Base):
    """Append-only idempotency and stage receipt for a care-continuity execution."""
    __tablename__ = "care_continuity_execution_receipts"
    __table_args__ = (
        UniqueConstraint(
            "person_id", "workflow", "idempotency_key",
            name="uq_care_continuity_execution_idempotency",
        ),
        Index("ix_care_continuity_execution_person_created", "person_id", "created_at"),
        Index("ix_care_continuity_execution_status_created", "status", "created_at"),
        Index(
            "ix_care_continuity_pending_recovery",
            "person_id", "workflow", "status", "created_at", "id",
        ),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # Match persons.id exactly: caregiver/person identifiers are opaque strings,
    # not necessarily UUIDs or limited to 36 characters.
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    workflow = Column(String(120), nullable=False)
    idempotency_key = Column(String(64), nullable=False)
    request_fingerprint = Column(String(64), nullable=False)
    source_refs = Column(JSON, nullable=False, default=dict, server_default=text("'{}'"))
    stage_statuses = Column(JSON, nullable=False, default=dict, server_default=text("'{}'"))
    status = Column(String(40), nullable=False)
    reconciliation_requested = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    reconciliation_staged_at = Column(DateTime(timezone=True), nullable=True)
    # Non-null only when the full reconciliation completed before this receipt
    # was inserted into the caller-owned transaction. The row itself becomes
    # durable only if that same transaction commits.
    completed_in_caller_transaction_at = Column(DateTime(timezone=True), nullable=True)
    transaction_owner = Column(String(16), nullable=False, default="caller", server_default="caller")
    receipt_version = Column(String(40), nullable=False, default="care-continuity-execution.v1", server_default="care-continuity-execution.v1")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


@event.listens_for(Session, "before_flush")
def _enforce_execution_receipt_append_only(session, flush_context, instances):
    cls = CareContinuityExecutionReceipt
    if any(isinstance(obj, cls) for obj in session.dirty):
        raise ValueError("Care-continuity execution receipts are append-only")
    if any(isinstance(obj, cls) for obj in session.deleted):
        raise ValueError("Care-continuity execution receipts cannot be deleted")


class CareRecordRelationship(Base):
    """Explicit non-merging relationship between two care-record entities."""

    __tablename__ = "care_record_relationships"
    __table_args__ = (
        Index("ix_care_record_relationships_person_source", "person_id", "source_type", "source_id"),
        Index("ix_care_record_relationships_person_target", "person_id", "target_type", "target_id"),
        Index("ix_care_record_relationships_pair_version", "person_id", "source_type", "source_id", "target_type", "target_id", "relationship_version", unique=True),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String(36), ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    source_type = Column(String(80), nullable=False)
    source_id = Column(String(36), nullable=False)
    relationship_type = Column(String(80), nullable=False)
    relationship_version = Column(Integer, nullable=False, default=1, server_default="1")
    target_type = Column(String(80), nullable=False)
    target_id = Column(String(36), nullable=False)
    provenance = Column(Text, nullable=True)
    created_by_caregiver_id = Column(String(36), ForeignKey("caregivers.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class CareDependencyReassessment(Base):
    """Append-only invalidation/review outcome for one correction-dependent consumer."""

    __tablename__ = "care_dependency_reassessments"
    __table_args__ = (
        CheckConstraint(
            "outcome_status IN ('pending','in_progress','completed','review_required','failed','no_longer_applicable','reviewed_current','reviewed_rejected','reviewed_corrected')",
            name="ck_care_dependency_reassessment_outcome_status",
        ),
        Index(
            "ix_care_dependency_reassessments_person_consumer",
            "person_id", "dependent_type", "dependent_id", "created_at",
        ),
        Index(
            "ix_care_dependency_reassessments_person_correction",
            "person_id", "correction_id", "created_at",
        ),
        Index(
            "uq_care_dependency_reassessments_supersedes",
            "supersedes_id",
            unique=True,
            postgresql_where=text("supersedes_id IS NOT NULL"),
        ),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    correction_id = Column(String, ForeignKey("corrections.id", ondelete="RESTRICT"), nullable=False)
    changed_record_type = Column(String(80), nullable=False)
    changed_record_id = Column(String(160), nullable=False)
    dependent_type = Column(String(80), nullable=False)
    dependent_id = Column(String(160), nullable=False)
    consumer_kind = Column(String(48), nullable=False)
    dependency_path = Column(JSON, nullable=False, default=list, server_default=text("'[]'"))
    prerequisite_revision_vector = Column(JSON, nullable=False, default=list, server_default=text("'[]'"))
    outcome_status = Column(String(32), nullable=False, default="review_required", server_default="review_required")
    supersedes_id = Column(String(36), ForeignKey("care_dependency_reassessments.id", ondelete="RESTRICT"), nullable=True)
    review_rationale = Column(Text, nullable=True)
    reason_code = Column(String(80), nullable=False, default="prerequisite_corrected", server_default="prerequisite_corrected")
    request_id = Column(String(64), nullable=True)
    correction_revision_sha256 = Column(String(64), nullable=True)
    created_by_caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


@event.listens_for(Session, "before_flush")
def _enforce_care_dependency_reassessment_append_only(session, flush_context, instances):
    cls = CareDependencyReassessment
    if any(isinstance(obj, cls) for obj in session.dirty):
        raise ValueError("Care dependency reassessment outcomes are append-only")
    if any(isinstance(obj, cls) for obj in session.deleted):
        raise ValueError("Care dependency reassessment outcomes cannot be deleted")


class CareStateRevision(Base):
    __tablename__ = "care_state_revisions"
    __table_args__ = (
        UniqueConstraint("target_type", "target_id", "revision_number", name="uq_care_state_revision_target_version"),
        Index("ix_care_state_revisions_person_target", "person_id", "target_type", "target_id"),
        Index("ix_care_state_revisions_person_changed", "person_id", "changed_at"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    target_type = Column(String, nullable=False)
    target_id = Column(String, nullable=False)
    revision_number = Column(Integer, nullable=False)
    change_kind = Column(String, nullable=False)  # created | updated | deleted
    before_state = Column(Text, nullable=True)
    after_state = Column(Text, nullable=True)
    evidence_ids = Column(JSONList, nullable=False, default=list)
    changed_by_caregiver_id = Column(String, nullable=True)
    changed_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class CareAssertion(Base):
    """A source-attributed report, deliberately distinct from a confirmed care fact."""
    __tablename__ = "care_assertions"
    __table_args__ = (
        Index("ix_care_assertions_subject_field", "person_id", "subject_type", "subject_id", "field"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    subject_type = Column(String, nullable=False)
    subject_id = Column(String, nullable=False)
    field = Column(String, nullable=False)
    assertion_kind = Column(String, nullable=False, default="current_state")
    asserted_value = Column(Text, nullable=False)
    source_event_id = Column(String, ForeignKey("care_events.id"), nullable=True)
    source_label = Column(String, nullable=False)
    source_text = Column(Text, nullable=True)
    source_context = Column(JSON, nullable=False, default=dict, server_default=text("'{}'"))
    source_conversation_id = Column(String, ForeignKey("conversation_sessions.id", ondelete="SET NULL"), nullable=True, index=True)
    source_message_id = Column(String, ForeignKey("conversation_messages.id", ondelete="SET NULL"), nullable=True, index=True)
    source_proposal_id = Column(String, ForeignKey("ai_output_lcr_proposals.id", ondelete="SET NULL"), nullable=True, unique=True)
    # The exact CUAF authorization that permitted this assertion mutation.
    # Kept as provenance on the assertion; the CUAF ledger remains authoritative.
    cuaf_authorization_id = Column(String(36), ForeignKey("cuaf_authorizations.id", ondelete="RESTRICT"), nullable=True, index=True)
    event_time_text = Column(Text, nullable=True)
    evidence_ids = Column(JSONList, nullable=False, default=list)
    assertion_status = Column(String, nullable=False, default="reported")
    epistemic_state = Column(String(32), nullable=False, default="reported", server_default="reported")
    observed_at = Column(DateTime(timezone=True), nullable=True)
    review_after_days = Column(Integer, nullable=True)
    # Caregiver-designated starting point; this never upgrades a report to verified.
    is_baseline = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_by_caregiver_id = Column(String, nullable=True)
    updated_by_caregiver_id = Column(String, nullable=True)
    recorded_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class CareActionOutcome(Base):
    __tablename__ = "care_action_outcomes"
    __table_args__ = (
        Index("ix_care_action_outcomes_person_action", "person_id", "action_type", "action_id"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    action_id = Column(String, nullable=False)
    action_type = Column(String, nullable=False)
    outcome_status = Column(String, nullable=False)
    notes = Column(Text, nullable=True)
    correction_text = Column(Text, nullable=True)
    evidence_ids = Column(JSONList, nullable=False, default=list)
    created_by_caregiver_id = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class CareDeltaRun(Base):
    __tablename__ = "care_delta_runs"
    __table_args__ = (Index("ix_care_delta_runs_person_created", "person_id", "created_at"),)
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    source = Column(String, nullable=False)
    event_date = Column(DateTime(timezone=True), nullable=False)
    source_event_id = Column(String, ForeignKey("care_events.id"), nullable=True)
    evidence_ids = Column(JSONList, nullable=False, default=list)
    delta_json = Column(Text, nullable=False)
    model_name = Column(String, nullable=False)
    created_by_caregiver_id = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


TRACKED_TABLES = {
    "persons", "caregivers", "evidence", "care_events", "evidence_observations",
    "care_record_relationships", "evidence_source_relationships",
    "temporal_facts", "temporal_reference_frames", "temporal_relations",
    "temporal_contradictions", "observations", "reasoning_memories", "care_windows",
    "appointments", "appointment_workspace_records", "appointment_workspace_revisions",
    "care_transitions", "locations", "daily_intelligence",
    "timezone_contexts", "temporal_relationships", "insights", "information_gaps",
    "care_assertions", "open_questions", "contradictions", "uncertainty_assessments",
    "baselines", "changes", "patterns", "situations", "corrections", "observation_coverage",
    # Canonical current-care sources written through SQLAlchemy Core need the
    # same revision/invalidation coverage as ORM-backed sources.
    "care_facts", "care_decisions", "decision_outcomes", "care_action_outcomes",
    "caregiver_observations", "caregiver_contexts", "caregiver_perspectives",
    # Longitudinal workflow and review state that can change the current
    # interpretation or its unresolved status.
    "open_loop_records", "open_loop_events", "open_loop_occurrences",
    "caregiver_profiles", "caregiver_roles", "caregiver_responsibilities",
    "caregiver_handoffs", "caregiver_activities", "caregiver_communications",
    "care_network_relationships", "responsibility_gaps", "perspective_conflicts",
    "duplicate_actions", "capture_analyses", "document_review_events",
    "significance_assessments", "care_follow_up_links",
}


def _json_value(value):
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_value(v) for v in value]
    return value


def _snapshot(obj, *, before=False):
    state = inspect(obj)
    result = {}
    for column in state.mapper.columns:
        key = column.key
        history = state.attrs[key].history
        if before and history.has_changes():
            if not history.deleted:
                history = state.attrs[key].load_history()
            value = history.deleted[0] if history.deleted else None
        else:
            value = getattr(obj, key, None)
        result[key] = _json_value(value)
    return result


def _ordered_care_state_candidates(candidates):
    """Assign missing IDs and return tracked candidates in global lock order."""
    candidates = list(candidates)
    for candidate in candidates:
        table = getattr(getattr(candidate, "__table__", None), "name", None)
        if table in TRACKED_TABLES and not getattr(candidate, "id", None):
            candidate.id = str(uuid.uuid4())
    return sorted(candidates, key=lambda obj: (
        str(getattr(getattr(obj, "__table__", None), "name", "") or ""),
        str(getattr(obj, "person_id", None) or (
            getattr(obj, "id", "") if getattr(getattr(obj, "__table__", None), "name", None) == "persons" else ""
        )),
        str(getattr(obj, "id", "") or ""),
    ))


@event.listens_for(Session, "before_flush")
def _version_care_state(session, flush_context, instances):
    """Create immutable before/after revisions in the same transaction as each write."""
    if any(isinstance(obj, (CareStateRevision, EvidenceReviewRecord)) for obj in list(session.dirty) + list(session.deleted)):
        raise ValueError("Care-state revisions and evidence review records are append-only and cannot be updated or deleted")
    candidates = _ordered_care_state_candidates(
        list(session.new) + list(session.dirty) + list(session.deleted)
    )
    seen = set()
    for obj in candidates:
        table = getattr(getattr(obj, "__table__", None), "name", None)
        if table not in TRACKED_TABLES or isinstance(obj, CareStateRevision):
            continue
        # The uncertainty service records OpenQuestion transitions with explicit
        # actor provenance. Skip the generic listener for those same objects so
        # one logical transition cannot create two revisions with the same number.
        manual_revision_objects = session.info.get("manual_care_state_revision_objects", set())
        if table == "open_questions" and id(obj) in manual_revision_objects:
            continue
        state = inspect(obj)
        if obj in session.dirty and not session.is_modified(obj, include_collections=True):
            continue
        if not getattr(obj, "id", None):
            obj.id = str(uuid.uuid4())
        person_id = getattr(obj, "person_id", None) or (obj.id if table == "persons" else None)
        if not person_id:
            continue
        target_id = str(obj.id)
        # Avoid creating two revisions for the same object in one flush.
        marker = (table, target_id)
        if marker in seen:
            continue
        seen.add(marker)
        is_new = obj in session.new
        is_deleted = obj in session.deleted
        # Serialize revision allocation and snapshot reads for every tracked
        # target. The lock is scoped to one person/table/record, so unrelated
        # care records remain concurrent.
        if session.get_bind().dialect.name == "postgresql":
            lock_key = f"care-state-revision:{table}:{person_id}:{target_id}"
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                {"lock_key": lock_key},
            )
        # ORM history can be stale when two sessions loaded the same row before
        # either writer committed. Read the persisted row after acquiring the
        # target lock so the audit's before_state reflects the immediately
        # preceding committed revision, not the stale identity-map snapshot.
        if is_new:
            before_state = None
        else:
            persisted = session.execute(
                select(obj.__table__).where(obj.__table__.c.id == target_id)
            ).mappings().first()
            before_state = (
                {key: _json_value(value) for key, value in dict(persisted).items()}
                if persisted is not None else _snapshot(obj, before=True)
            )
        if is_deleted:
            after_state = None
        elif is_new:
            after_state = _snapshot(obj)
        else:
            # Preserve unchanged columns from the latest persisted row. The
            # in-memory object may have been loaded before another writer
            # committed while this transaction waited for the target lock.
            after_state = dict(before_state or {})
            for column in state.mapper.columns:
                key = column.key
                if state.attrs[key].history.has_changes():
                    after_state[key] = _json_value(getattr(obj, key, None))
        evidence_ids = [] if is_deleted else (getattr(obj, "evidence_ids", None) or [])
        caregiver_id = (
            getattr(obj, "updated_by_caregiver_id", None)
            or getattr(obj, "created_by_caregiver_id", None)
            or getattr(obj, "caregiver_id", None)
            or getattr(obj, "from_caregiver_id", None)
        )
        with session.no_autoflush:
            latest = (
                session.query(CareStateRevision.revision_number)
                .filter(
                    CareStateRevision.person_id == str(person_id),
                    CareStateRevision.target_type == table,
                    CareStateRevision.target_id == target_id,
                )
                .order_by(CareStateRevision.revision_number.desc())
                .first()
            )
        revision_number = (latest[0] if latest else 0) + 1
        session.add(CareStateRevision(
            person_id=str(person_id),
            target_type=table,
            target_id=target_id,
            revision_number=revision_number,
            change_kind="created" if is_new else ("deleted" if is_deleted else "updated"),
            before_state=json.dumps(before_state, sort_keys=True, separators=(",", ":"), ensure_ascii=False) if before_state is not None else None,
            after_state=json.dumps(after_state, sort_keys=True, separators=(",", ":"), ensure_ascii=False) if after_state is not None else None,
            evidence_ids=list(evidence_ids),
            changed_by_caregiver_id=str(caregiver_id) if caregiver_id else None,
        ))



class EvidenceReviewRecord(Base):
    """Append-only, versioned assessment of persisted evidence and its attribution."""
    __tablename__ = "evidence_review_records"
    __table_args__ = (
        Index("ix_evidence_review_records_evidence", "evidence_id"),
        Index("ix_evidence_review_records_person", "person_id"),
        Index("ix_evidence_review_records_type", "review_type"),
        Index(
            "uq_evidence_review_person_actor_request",
            "person_id",
            "reviewed_by_caregiver_id",
            "request_key",
            unique=True,
        ),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    evidence_id = Column(String, ForeignKey("evidence.id", ondelete="CASCADE"), nullable=False)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    review_type = Column(String(32), nullable=False)
    outcome = Column(String(32), nullable=False)
    rationale = Column(Text, nullable=False)
    criteria = Column(JSONList, nullable=False)
    policy_version = Column(String(64), nullable=False)
    source_attribution_snapshot = Column(Text, nullable=False)
    reviewed_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=True)
    request_key = Column(String(128), nullable=True)
    request_fingerprint = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class EvidenceClaimAssessment(Base):
    """Append-only assessment version for a source-attributed care claim."""
    __tablename__ = "evidence_claim_assessments"
    __table_args__ = (
        UniqueConstraint("claim_id", "claim_version", name="uq_evidence_claim_assessment_version"),
        Index("ix_evidence_claim_assessments_person_claim", "person_id", "claim_id", "claim_version"),
        Index("ix_evidence_claim_assessments_person_created", "person_id", "created_at"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    claim_id = Column(String, ForeignKey("care_assertions.id"), nullable=False, index=True)
    claim_version = Column(Integer, nullable=False)
    status = Column(String(32), nullable=False)
    rationale = Column(Text, nullable=False)
    policy_version = Column(String(64), nullable=False)
    evidence_links = Column(JSONList, nullable=False)
    dependency_snapshot = Column(JSON, nullable=False, default=dict, server_default=text("'{}'"))
    reviewed_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=False)
    supersedes_assessment_id = Column(String, ForeignKey("evidence_claim_assessments.id"), nullable=True)
    superseded_by_claim_id = Column(String, ForeignKey("care_assertions.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


@event.listens_for(Session, "before_flush")
def _enforce_evidence_review_append_only(session, flush_context, instances):
    """Review history is immutable: append a new review instead of editing an old one."""
    if any(isinstance(obj, EvidenceReviewRecord) for obj in session.dirty):
        raise ValueError("Evidence review records are append-only and cannot be updated")
    if any(isinstance(obj, EvidenceReviewRecord) for obj in session.deleted):
        raise ValueError("Evidence review records are append-only and cannot be deleted")


@event.listens_for(Session, "before_flush")
def _enforce_claim_assessment_append_only(session, flush_context, instances):
    """Claim assessment history is append-only; create a new version to correct it."""
    if any(isinstance(obj, EvidenceClaimAssessment) for obj in session.dirty):
        raise ValueError("Evidence claim assessments are append-only and cannot be updated")
    if any(isinstance(obj, EvidenceClaimAssessment) for obj in session.deleted):
        raise ValueError("Evidence claim assessments are append-only and cannot be deleted")


class EvidenceClaimDependency(Base):
    """Append-only dependency edge between two claims in the same care record."""
    __tablename__ = "evidence_claim_dependencies"
    __table_args__ = (
        UniqueConstraint(
            "person_id", "claim_id", "depends_on_claim_id", "dependency_type",
            name="uq_evidence_claim_dependency",
        ),
        Index("ix_evidence_claim_dependencies_person_claim", "person_id", "claim_id"),
        Index("ix_evidence_claim_dependencies_person_depends", "person_id", "depends_on_claim_id"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False, index=True)
    claim_id = Column(String, ForeignKey("care_assertions.id", ondelete="CASCADE"), nullable=False)
    depends_on_claim_id = Column(String, ForeignKey("care_assertions.id", ondelete="RESTRICT"), nullable=False)
    dependency_type = Column(String(32), nullable=False)
    rationale = Column(Text, nullable=False)
    created_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


@event.listens_for(Session, "before_flush")
def _enforce_evidence_claim_dependency_append_only(session, flush_context, instances):
    cls = EvidenceClaimDependency
    if any(isinstance(obj, cls) for obj in session.dirty):
        raise ValueError("Claim dependencies are append-only; create a new relationship instead")
    if any(isinstance(obj, cls) for obj in session.deleted):
        raise ValueError("Claim dependencies are append-only and cannot be deleted")


class EvidenceSourceRelationship(Base):
    """Append-only, person-scoped source lineage and corroboration review."""
    __tablename__ = "evidence_source_relationships"
    __table_args__ = (
        UniqueConstraint(
            "person_id", "source_evidence_id", "related_evidence_id", "relationship_type",
            "scope_type", "scope_id",
            name="uq_evidence_source_relationship",
        ),
        Index("ix_evidence_source_relationships_person_source", "person_id", "source_evidence_id"),
        Index("ix_evidence_source_relationships_person_related", "person_id", "related_evidence_id"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False, index=True)
    source_evidence_id = Column(String, ForeignKey("evidence.id", ondelete="CASCADE"), nullable=False)
    related_evidence_id = Column(String, ForeignKey("evidence.id", ondelete="CASCADE"), nullable=False)
    relationship_type = Column(String(32), nullable=False)
    # A relationship may be source-pair level or explicitly scoped to one
    # claim, observation, or event. Empty scope_id means source-pair level.
    scope_type = Column(String(24), nullable=False, default="evidence_pair", server_default="evidence_pair")
    scope_id = Column(String(128), nullable=False, default="", server_default="")
    source_independence_status = Column(String(24), nullable=False)
    origin_group_key = Column(String(128), nullable=True)
    rationale = Column(Text, nullable=False)
    reviewed_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


@event.listens_for(Session, "before_flush")
def _enforce_evidence_source_relationship_append_only(session, flush_context, instances):
    """Source lineage and independence assessments are immutable audit facts."""
    cls = EvidenceSourceRelationship
    if any(isinstance(obj, cls) for obj in session.dirty):
        raise ValueError("Evidence source relationships are append-only; create a new assessment instead")
    if any(isinstance(obj, cls) for obj in session.deleted):
        raise ValueError("Evidence source relationships are append-only and cannot be deleted")


class EvidenceObservation(Base):
    """Structured, source-span-bound observation; never replaces its original evidence."""
    __tablename__ = "evidence_observations"
    __table_args__ = (
        Index("ix_evidence_observations_person_subject", "person_id", "subject_label", "attribute"),
        Index("ix_evidence_observations_person_time", "person_id", "occurred_at", "recorded_at"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False, index=True)
    evidence_id = Column(String, ForeignKey("evidence.id", ondelete="RESTRICT"), nullable=False, index=True)
    supersedes_observation_id = Column(String, ForeignKey("evidence_observations.id"), nullable=True)
    correction_rationale = Column(Text, nullable=True)
    observation_kind = Column(String(40), nullable=False)
    epistemic_status = Column(String(24), nullable=False)
    subject_label = Column(String(160), nullable=False)
    attribute = Column(String(160), nullable=False)
    value_text = Column(Text, nullable=True)
    normalized_value = Column(Text, nullable=True)
    units = Column(String(80), nullable=True)
    context = Column(Text, nullable=True)
    occurred_at = Column(DateTime(timezone=True), nullable=True)
    occurred_at_precision = Column(String(24), nullable=False, default=None, server_default="legacy_unverified")
    occurred_at_timezone = Column(String(80), nullable=True)
    observed_at = Column(DateTime(timezone=True), nullable=True)
    reported_at = Column(DateTime(timezone=True), nullable=True)
    observer_label = Column(Text, nullable=True)
    observer_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=True)
    observation_method = Column(String(120), nullable=True)
    source_passage = Column(Text, nullable=False)
    source_span_start = Column(Integer, nullable=False)
    source_span_end = Column(Integer, nullable=False)
    negated = Column(Boolean, nullable=True)
    hedge_marker = Column(String(120), nullable=True)
    ambiguity_note = Column(Text, nullable=True)
    extraction_method = Column(String(80), nullable=False)
    extraction_version = Column(String(80), nullable=False)
    extraction_run_id = Column(String(128), nullable=True)
    created_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=False)
    recorded_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


@event.listens_for(EvidenceObservation, "before_insert")
def _set_evidence_observation_time_precision(mapper, connection, target):
    if target.occurred_at_precision is None:
        target.occurred_at_precision = "exact" if target.occurred_at is not None else "unknown"


@event.listens_for(Session, "before_flush")
def _enforce_evidence_observation_append_only(session, flush_context, instances):
    """Corrections are new observation versions; original extracted records are not rewritten."""
    cls = EvidenceObservation
    if any(isinstance(obj, cls) for obj in session.dirty):
        raise ValueError("Evidence observations are append-only; create a corrected observation instead")
    if any(isinstance(obj, cls) for obj in session.deleted):
        raise ValueError("Evidence observations are append-only and cannot be deleted")


class EvidenceFreshnessPolicy(Base):
    """Append-only, caregiver-defined freshness policy for one care domain.

    No global age threshold is supplied. A policy must explicitly state the
    domain and at least one review boundary before it can be used.
    """
    __tablename__ = "evidence_freshness_policies"
    __table_args__ = (
        UniqueConstraint("person_id", "domain_key", "policy_version", name="uq_evidence_freshness_policy_version"),
        Index("ix_evidence_freshness_policies_person_domain", "person_id", "domain_key"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False, index=True)
    domain_key = Column(String(80), nullable=False)
    policy_version = Column(String(64), nullable=False)
    max_age_days = Column(Integer, nullable=True)
    historical_after_days = Column(Integer, nullable=True)
    rationale = Column(Text, nullable=False)
    created_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class EvidenceFreshnessAssessment(Base):
    """Append-only result of applying an explicit policy to one evidence item."""
    __tablename__ = "evidence_freshness_assessments"
    __table_args__ = (
        Index("ix_evidence_freshness_assessments_person_evidence", "person_id", "evidence_id", "assessed_at"),
        Index("ix_evidence_freshness_assessments_policy", "policy_id"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False, index=True)
    evidence_id = Column(String, ForeignKey("evidence.id", ondelete="CASCADE"), nullable=False)
    policy_id = Column(String, ForeignKey("evidence_freshness_policies.id", ondelete="RESTRICT"), nullable=False)
    policy_version = Column(String(64), nullable=False)
    freshness_status = Column(String(32), nullable=False)
    source_time = Column(DateTime(timezone=True), nullable=True)
    source_time_kind = Column(String(32), nullable=True)
    assessed_at = Column(DateTime(timezone=True), nullable=False)
    age_days = Column(Integer, nullable=True)
    rationale = Column(Text, nullable=False)
    assessed_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=False)


class EvidenceCompletenessPolicy(Base):
    """Immutable, purpose-specific checklist; no universal completeness score."""
    __tablename__ = "evidence_completeness_policies"
    __table_args__ = (
        UniqueConstraint(
            "person_id", "domain_key", "purpose_key", "policy_version",
            name="uq_evidence_completeness_policy_version",
        ),
        Index("ix_evidence_completeness_policies_person_domain", "person_id", "domain_key"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False, index=True)
    domain_key = Column(String(80), nullable=False)
    purpose_key = Column(String(120), nullable=False)
    policy_version = Column(String(64), nullable=False)
    required_fields = Column(JSONList, nullable=False)
    rationale = Column(Text, nullable=False)
    created_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class EvidenceCompletenessAssessment(Base):
    """Append-only assessment of source-link coverage for one explicit purpose."""
    __tablename__ = "evidence_completeness_assessments"
    __table_args__ = (
        Index("ix_evidence_completeness_assessments_person_policy", "person_id", "policy_id", "assessed_at"),
        Index("ix_evidence_completeness_assessments_person_subject", "person_id", "subject_type", "subject_id"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False, index=True)
    policy_id = Column(String, ForeignKey("evidence_completeness_policies.id", ondelete="RESTRICT"), nullable=False)
    policy_version = Column(String(64), nullable=False)
    subject_type = Column(String(80), nullable=False)
    subject_id = Column(String(160), nullable=False)
    assessment_status = Column(String(24), nullable=False)
    required_fields = Column(JSONList, nullable=False)
    satisfied_fields = Column(JSONList, nullable=False)
    missing_fields = Column(JSONList, nullable=False)
    field_evidence_json = Column(Text, nullable=False)
    evidence_ids = Column(JSONList, nullable=False)
    rationale = Column(Text, nullable=False)
    assessment_basis = Column(String(48), nullable=False, default="linked_source_coverage_only")
    semantic_sufficiency = Column(String(40), nullable=False, default="not_automatically_verified")
    assessed_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=False)
    assessed_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


@event.listens_for(Session, "before_flush")
def _enforce_evidence_freshness_append_only(session, flush_context, instances):
    immutable = (EvidenceFreshnessPolicy, EvidenceFreshnessAssessment, EvidenceCompletenessPolicy, EvidenceCompletenessAssessment)
    if any(isinstance(obj, immutable) for obj in session.dirty):
        raise ValueError("Evidence freshness policies and assessments are append-only")
    if any(isinstance(obj, immutable) for obj in session.deleted):
        raise ValueError("Evidence freshness policies and assessments cannot be deleted")
