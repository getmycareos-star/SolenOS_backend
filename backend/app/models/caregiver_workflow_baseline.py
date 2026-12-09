"""Caregiver-reported task duration baselines for within-caregiver comparison.

These are optional product-measurement records, not care evidence.
"""
import uuid
from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.sql import func
from app.core.database import Base


class CaregiverWorkflowBaseline(Base):
    __tablename__ = "caregiver_workflow_baselines"
    __table_args__ = (
        Index("ix_caregiver_workflow_baseline_scope", "person_id", "caregiver_id", "workflow", "task_key", "recorded_at"),
        CheckConstraint("baseline_seconds BETWEEN 5 AND 14400", name="ck_caregiver_workflow_baseline_seconds"),
        CheckConstraint("baseline_method IN ('caregiver_estimate', 'timed_observation')", name="ck_caregiver_workflow_baseline_method"),
        CheckConstraint("sample_count BETWEEN 1 AND 10", name="ck_caregiver_workflow_baseline_samples"),
        CheckConstraint("adaptation_version >= 0", name="ck_caregiver_workflow_baseline_adaptation_version"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    workflow = Column(String(48), nullable=False)
    task_key = Column(String(64), nullable=False)
    baseline_seconds = Column(Integer, nullable=False)
    baseline_method = Column(String(24), nullable=False)
    sample_count = Column(Integer, nullable=False, default=1)
    adaptation_version = Column(Integer, nullable=False, default=0, server_default="0")
    recorded_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
