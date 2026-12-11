"""Encrypted, caregiver-scoped external calendar ingestion and history."""
import uuid
from sqlalchemy import (
    Column, DateTime, ForeignKey, Index, Integer, JSON, String, Text,
    UniqueConstraint, Boolean,
)
from sqlalchemy.sql import func
from app.core.database import Base


def _id():
    return str(uuid.uuid4())


class CalendarSyncState(Base):
    __tablename__ = "calendar_sync_states"
    __table_args__ = (
        UniqueConstraint("person_id", "caregiver_id", "integration", "calendar_id",
                         name="uq_calendar_sync_owner_calendar"),
        Index("ix_calendar_sync_owner_status", "person_id", "caregiver_id", "sync_status"),
    )
    id = Column(String(36), primary_key=True, default=_id)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    integration = Column(String(80), nullable=False)
    calendar_id = Column(String(240), nullable=False)
    sync_token_ciphertext = Column(Text, nullable=True)
    sync_status = Column(String(24), nullable=False, default="never_synced")
    last_attempt_at = Column(DateTime(timezone=True), nullable=True)
    last_success_at = Column(DateTime(timezone=True), nullable=True)
    last_error_code = Column(String(80), nullable=True)
    last_event_count = Column(Integer, nullable=False, default=0)
    consecutive_failures = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class ExternalCalendarEvent(Base):
    __tablename__ = "external_calendar_events"
    __table_args__ = (
        UniqueConstraint("person_id", "caregiver_id", "integration", "calendar_id",
                         "external_event_id", name="uq_external_calendar_event_identity"),
        Index("ix_external_calendar_events_schedule", "person_id", "caregiver_id", "start_at"),
        Index("ix_external_calendar_events_status", "person_id", "caregiver_id", "event_status"),
    )
    id = Column(String(36), primary_key=True, default=_id)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    integration = Column(String(80), nullable=False)
    calendar_id = Column(String(240), nullable=False)
    external_event_id = Column(String(512), nullable=False)
    recurring_event_id = Column(String(512), nullable=True)
    start_at = Column(DateTime(timezone=True), nullable=True)
    end_at = Column(DateTime(timezone=True), nullable=True)
    event_timezone = Column(String(120), nullable=True)
    all_day = Column(Boolean, nullable=False, default=False)
    event_status = Column(String(24), nullable=False, default="confirmed")
    provider_updated_at = Column(DateTime(timezone=True), nullable=True)
    provider_etag = Column(String(256), nullable=True)
    source_hash = Column(String(64), nullable=False)
    source_payload_ciphertext = Column(Text, nullable=False)
    normalized_ciphertext = Column(Text, nullable=False)
    classification = Column(String(48), nullable=False, default="unknown")
    classification_confidence = Column(String(16), nullable=False, default="low")
    classification_evidence = Column(JSON, nullable=False, default=list)
    understanding_status = Column(String(32), nullable=False, default="awaiting_caregiver")
    caregiver_confirmed_category = Column(String(48), nullable=True)
    caregiver_note_ciphertext = Column(Text, nullable=True)
    understood_at = Column(DateTime(timezone=True), nullable=True)
    understood_by_caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="SET NULL"), nullable=True)
    appointment_id = Column(String, ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True)
    first_seen_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_seen_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class ExternalCalendarEventVersion(Base):
    __tablename__ = "external_calendar_event_versions"
    __table_args__ = (
        UniqueConstraint("event_id", "version_number", name="uq_external_calendar_event_version"),
        Index("ix_external_calendar_event_versions_owner", "person_id", "caregiver_id", "event_id"),
    )
    id = Column(String(36), primary_key=True, default=_id)
    event_id = Column(String(36), ForeignKey("external_calendar_events.id", ondelete="CASCADE"), nullable=False)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    version_number = Column(Integer, nullable=False)
    source_hash = Column(String(64), nullable=False)
    source_payload_ciphertext = Column(Text, nullable=False)
    recorded_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
