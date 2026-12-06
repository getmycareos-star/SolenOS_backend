"""Explicit, caregiver-authored availability and willingness for family coordination.

These reports are coordination signals, not proof of task acceptance or completed care.
"""
import uuid
from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, String
from sqlalchemy.sql import func
from app.core.database import Base


class CaregiverAvailabilityReport(Base):
    __tablename__ = "caregiver_availability_reports"
    __table_args__ = (
        Index("ix_caregiver_availability_person_actor_time", "person_id", "caregiver_id", "reported_at"),
        Index("ix_caregiver_availability_person_expiry", "person_id", "expires_at"),
        CheckConstraint("availability_status IN ('available', 'limited', 'unavailable', 'unknown')", name="ck_caregiver_availability_status"),
        CheckConstraint("willingness_status IN ('willing', 'not_willing', 'unknown')", name="ck_caregiver_willingness_status"),
        CheckConstraint("report_status IN ('confirmed', 'withdrawn')", name="ck_caregiver_availability_report_status"),
        CheckConstraint("support_scope IN ('general', 'daily_care', 'medication', 'appointments', 'documents', 'supervision', 'transport', 'other')", name="ck_caregiver_availability_scope"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    availability_status = Column(String(16), nullable=False)
    willingness_status = Column(String(16), nullable=False)
    support_scope = Column(String(24), nullable=False, default="general")
    report_status = Column(String(16), nullable=False, default="confirmed")
    effective_from = Column(DateTime(timezone=True), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    reported_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
