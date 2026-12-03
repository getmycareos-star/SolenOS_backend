from sqlalchemy import Column, String, DateTime, Text, Boolean, Float, ForeignKey, Enum as SQLEnum, Integer, Index, UniqueConstraint
from sqlalchemy.sql import func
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
    reassessment_reason = Column(String(80), nullable=True)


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
