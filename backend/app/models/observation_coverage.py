"""Auditable observation coverage for longitudinal care comparisons."""
import uuid
from sqlalchemy import Column, DateTime, ForeignKey, Index, String, Text, UniqueConstraint, event
from sqlalchemy.sql import func
from app.core.database import Base
from app.core.types import JSONList


class ObservationCoverage(Base):
    __tablename__ = "observation_coverage"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    subject_type = Column(String(120), nullable=False, index=True)
    # NULL means domain-wide coverage; a non-NULL value is specific to one care subject.
    subject_id = Column(String(128), nullable=True)
    supersedes_coverage_id = Column(String, ForeignKey("observation_coverage.id", ondelete="RESTRICT", name="fk_observation_coverage_supersedes"), nullable=True)
    window_start = Column(DateTime(timezone=True), nullable=False, index=True)
    window_end = Column(DateTime(timezone=True), nullable=False, index=True)
    coverage_status = Column(String(16), nullable=False, index=True)
    source_evidence_ids = Column(JSONList, nullable=False, default=list)
    rationale = Column(Text, nullable=False)
    recorded_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_observation_coverage_subject_scope", "person_id", "subject_type", "subject_id", "window_start", "window_end"),
        UniqueConstraint("supersedes_coverage_id", name="uq_observation_coverage_supersedes"),
    )



@event.listens_for(ObservationCoverage, "before_update")
def _prevent_coverage_update(mapper, connection, target):
    raise ValueError(
        "Observation coverage is append-only; record a correction as a new coverage record."
    )


@event.listens_for(ObservationCoverage, "before_delete")
def _prevent_coverage_delete(mapper, connection, target):
    raise ValueError(
        "Observation coverage is append-only; preserve the original record and audit history."
    )
