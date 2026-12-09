"""Durable caregiver-specific adaptation state; separate from the Living Care Record."""
import uuid
from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Integer, JSON, String, UniqueConstraint, Index
from sqlalchemy.sql import func
from app.core.database import Base


class CaregiverAdaptationProfile(Base):
    __tablename__ = "caregiver_adaptation_profiles"
    __table_args__ = (
        UniqueConstraint("person_id", "caregiver_id", name="uq_caregiver_adaptation_actor"),
        Index("ix_caregiver_adaptation_person_updated", "person_id", "updated_at"),
        CheckConstraint("version >= 1", name="ck_caregiver_adaptation_profile_version"),
        CheckConstraint("care_profile_version >= 0", name="ck_caregiver_adaptation_care_profile_version"),
        CheckConstraint("revision_version >= 0", name="ck_caregiver_adaptation_revision_counter"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    version = Column(Integer, nullable=False, default=1, server_default="1")
    care_profile_version = Column(Integer, nullable=False, default=0, server_default="0")
    revision_version = Column(Integer, nullable=False, default=0, server_default="0")
    # Explicit preferences only. Inferred capacity and burden are stored as observations/events.
    preferences = Column(JSON, nullable=False, default=dict, server_default="{}")
    capacity_state = Column(JSON, nullable=False, default=dict, server_default="{}")
    adaptation_state = Column(JSON, nullable=False, default=dict, server_default="{}")
    care_profile_state = Column(JSON, nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CaregiverAdaptationEvent(Base):
    __tablename__ = "caregiver_adaptation_events"
    __table_args__ = (
        Index("ix_caregiver_adaptation_events_scope_time", "person_id", "caregiver_id", "occurred_at"),
        Index("ix_caregiver_adaptation_events_type_time", "person_id", "event_type", "occurred_at"),
        CheckConstraint("event_type IN ('capacity_check_in', 'burden_source_reported', 'support_changed', 'responsibility_changed', 'adaptation_feedback', 'recovery_reported', 'profile_corrected', 'capacity_check_in_dismissed')", name="ck_caregiver_adaptation_event_type"),
        CheckConstraint("source = 'caregiver_report'", name="ck_caregiver_adaptation_event_source"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    event_type = Column(String(48), nullable=False)
    source = Column(String(32), nullable=False, default="caregiver_report")
    # Structured, allow-listed metadata only; never store raw conversation text here.
    event_data = Column(JSON, nullable=False, default=dict)
    occurred_at = Column(DateTime(timezone=True), nullable=False)
    recorded_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CaregiverAdaptationRevision(Base):
    __tablename__ = "caregiver_adaptation_revisions"
    __table_args__ = (
        UniqueConstraint("person_id", "caregiver_id", "version", name="uq_caregiver_adaptation_revision_version"),
        Index("ix_caregiver_adaptation_revisions_scope_time", "person_id", "caregiver_id", "created_at"),
        CheckConstraint("version >= 1", name="ck_caregiver_adaptation_revision_version"),
        CheckConstraint("preference_version >= 0", name="ck_caregiver_adaptation_revision_preference_version"),
        CheckConstraint("care_profile_version >= 0", name="ck_caregiver_adaptation_revision_care_profile_version"),
        CheckConstraint("change_source IN ('explicit_preference', 'care_profile_update', 'restore')", name="ck_caregiver_adaptation_revision_source"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    version = Column(Integer, nullable=False)
    preference_version = Column(Integer, nullable=False, default=0, server_default="0")
    care_profile_version = Column(Integer, nullable=False, default=0, server_default="0")
    snapshot = Column(JSON, nullable=False)
    change_source = Column(String(32), nullable=False, default="explicit_preference")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
