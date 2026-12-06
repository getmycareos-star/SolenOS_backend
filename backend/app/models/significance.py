from sqlalchemy import Column, String, DateTime, Text, Boolean, Float, ForeignKey, Enum as SQLEnum, Integer, Index, UniqueConstraint, JSON, event, inspect as sa_inspect
from sqlalchemy.sql import func
from sqlalchemy.orm import Session
import uuid
from app.core.database import Base
from app.core.types import JSONList
from app.core.change_enums import SignificanceVerdict, EvidenceStatus


class SignificanceAssessment(Base):
    __tablename__ = "significance_assessments"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    subject_type = Column(String, nullable=False)
    subject_id = Column(String, nullable=False)
    target_type = Column(String, nullable=False, default="change")
    target_id = Column(String, nullable=True, index=True)
    baseline_id = Column(String, ForeignKey("baselines.id"), nullable=True)
    verdict = Column(SQLEnum(SignificanceVerdict), nullable=False, default=SignificanceVerdict.INSUFFICIENT_EVIDENCE)
    evidence_status = Column(SQLEnum(EvidenceStatus), nullable=False, default=EvidenceStatus.UNKNOWN)
    significance_confidence = Column(Float, nullable=False, default=0.0)
    evidence_confidence = Column(Float, nullable=False, default=0.0)
    dimensions = Column(JSONList, nullable=False)
    possible_context = Column(JSONList, nullable=True)
    reporters = Column(JSONList, nullable=True)
    attention_candidate = Column(Boolean, nullable=False, default=False)
    follow_up_candidate = Column(Boolean, nullable=False, default=False)
    explanation = Column(Text, nullable=True)
    evidence_ids = Column(JSONList, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    superseded_by_assessment_id = Column(String, ForeignKey("significance_assessments.id"), nullable=True)
    is_active = Column(Boolean, default=True)
    version = Column(Integer, nullable=False, default=1)
    algorithm_version = Column(String(64), nullable=False, default="legacy-unversioned", server_default="legacy-unversioned")
    evidence_fingerprint = Column(String(64), nullable=True)
    # Complete immutable inputs used to create this assessment. The fingerprint
    # proves identity; this snapshot preserves the values needed to explain and
    # reproduce the historical result after live records change.
    source_snapshot = Column(JSON, nullable=True)
    reassessment_reason = Column(String(80), nullable=True)



class SignificanceAssessmentReviewEvent(Base):
    """Append-only caregiver decisions about one immutable significance assessment."""
    __tablename__ = "significance_assessment_review_events"
    __table_args__ = (
        UniqueConstraint(
            "assessment_id", "sequence_number",
            name="uq_sig_review_assessment_sequence",
        ),
        UniqueConstraint(
            "person_id", "actor_caregiver_id", "request_fingerprint",
            name="uq_sig_review_person_actor_request",
        ),
        Index(
            "ix_sig_review_assessment_person_sequence",
            "assessment_id", "person_id", "sequence_number",
        ),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    assessment_id = Column(
        String, ForeignKey("significance_assessments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    actor_caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="RESTRICT"), nullable=False)
    sequence_number = Column(Integer, nullable=False)
    action = Column(String(32), nullable=False)
    reason = Column(Text, nullable=False)
    corrected_interpretation = Column(Text, nullable=True)
    evidence_ids = Column(JSONList, nullable=False)
    expected_previous_review_id = Column(String, nullable=True)
    request_fingerprint = Column(String(64), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


@event.listens_for(Session, "before_flush")
def _enforce_significance_review_events_append_only(session, flush_context, instances):
    model = SignificanceAssessmentReviewEvent
    if any(isinstance(item, model) for item in session.dirty):
        raise ValueError("Significance assessment review history is append-only")
    if any(isinstance(item, model) for item in session.deleted):
        raise ValueError("Significance assessment review history cannot be deleted")


class AssessmentDimension(Base):
    __tablename__ = "assessment_dimensions"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    assessment_id = Column(String, ForeignKey("significance_assessments.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    score = Column(Float, nullable=True)
    label = Column(String, nullable=True)
    evidence_ids = Column(JSONList, nullable=True)
    explanation = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())



class SignificanceAssessmentEvidence(Base):
    """Person-scoped, indexed lineage from an assessment to its source records.

    Source IDs are polymorphic across canonical care tables, so source_type is
    explicit and source_id is intentionally not a cross-table foreign key.
    Assessment and person ownership remain enforced by relational foreign keys.
    """
    __tablename__ = "significance_assessment_evidence"
    __table_args__ = (
        UniqueConstraint(
            "assessment_id", "source_type", "source_id", "evidence_role",
            name="uq_significance_assessment_source_role",
        ),
        Index(
            "ix_sig_assessment_evidence_person_source",
            "person_id", "source_type", "source_id",
        ),
        Index(
            "ix_sig_assessment_evidence_assessment",
            "assessment_id", "person_id",
        ),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    assessment_id = Column(
        String, ForeignKey("significance_assessments.id", ondelete="CASCADE"),
        nullable=False,
    )
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    source_type = Column(String(64), nullable=False)
    source_id = Column(String(128), nullable=False)
    evidence_role = Column(String(48), nullable=False)
    occurred_at = Column(DateTime(timezone=True), nullable=True)
    recorded_at = Column(DateTime(timezone=True), nullable=True)
    temporal_precision = Column(String(24), nullable=False, default="unknown", server_default="unknown")
    source_status = Column(String(32), nullable=False)
    source_caregiver_id = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


@event.listens_for(SignificanceAssessment, "before_update")
def _protect_significance_assessment_payload(mapper, connection, target):
    """Assessment conclusions are immutable; only lifecycle metadata may change."""
    state = sa_inspect(target)
    immutable_fields = (
        "person_id", "subject_type", "subject_id", "target_type", "target_id",
        "baseline_id", "verdict", "evidence_status", "significance_confidence",
        "evidence_confidence", "dimensions", "possible_context", "reporters",
        "attention_candidate", "follow_up_candidate", "explanation", "evidence_ids",
        "created_at", "version", "algorithm_version", "evidence_fingerprint", "source_snapshot",
    )
    changed = [
        name for name in immutable_fields
        if state.attrs[name].history.has_changes()
    ]
    if changed:
        raise ValueError(
            "Significance assessment conclusions are immutable; create a replacement assessment. "
            "Changed fields: " + ", ".join(changed)
        )


@event.listens_for(Session, "before_flush")
def _enforce_significance_history_append_only(session, flush_context, instances):
    if any(isinstance(item, SignificanceAssessment) for item in session.deleted):
        raise ValueError("Significance assessments are historical records and cannot be deleted")
    dependency_model = SignificanceAssessmentEvidence
    if any(isinstance(item, dependency_model) for item in session.dirty):
        raise ValueError("Significance assessment evidence links are append-only")
    if any(isinstance(item, dependency_model) for item in session.deleted):
        raise ValueError("Significance assessment evidence links cannot be deleted")
