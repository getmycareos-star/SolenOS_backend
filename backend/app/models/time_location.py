from sqlalchemy import Column, String, DateTime, Text, Boolean, ForeignKey, Float, Integer, JSON, UniqueConstraint, Index, CheckConstraint, text, FetchedValue, Date
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import func
import uuid
from app.core.database import Base
from app.core.types import JSONList


class CareWindow(Base):
    __tablename__ = "care_windows"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    window_type = Column(String, nullable=False)
    source_event_id = Column(String, ForeignKey("care_events.id"), nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=False)
    ended_at = Column(DateTime(timezone=True), nullable=True)
    ends_at = Column(DateTime(timezone=True), nullable=False)
    status = Column(String, nullable=False, default="active")
    time_provenance = Column(String, nullable=True)
    extra_metadata = Column(JSONList, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class Appointment(Base):
    __tablename__ = "appointments"
    __table_args__ = (
        CheckConstraint(
            "booking_status IN ('not_booked', 'booking_requested', 'confirmed', 'cancelled', 'rescheduled')",
            name="ck_appointments_booking_status",
        ),
        CheckConstraint(
            "booking_confirmation_method IS NULL OR booking_confirmation_method IN "
            "('phone', 'provider_portal', 'provider_email', 'in_person', 'other')",
            name="ck_appointments_booking_confirmation_method",
        ),
        CheckConstraint(
            "booking_status <> 'confirmed' OR "
            "(booking_confirmation_method IS NOT NULL AND "
            "booking_confirmation_note IS NOT NULL AND length(trim(booking_confirmation_note)) >= 5 AND "
            "booking_confirmed_at IS NOT NULL AND booking_confirmed_by_caregiver_id IS NOT NULL AND "
            "(scheduled_at IS NOT NULL OR scheduled_date IS NOT NULL))",
            name="ck_appointments_confirmed_has_attribution",
        ),
        CheckConstraint(
            "(creation_idempotency_key IS NULL AND creation_request_sha256 IS NULL) OR "
            "(creation_idempotency_key IS NOT NULL AND length(creation_idempotency_key) >= 16 "
            "AND creation_request_sha256 IS NOT NULL AND length(creation_request_sha256) = 64)",
            name="ck_appointments_creation_idempotency_pair",
        ),
        UniqueConstraint("person_id", "creation_idempotency_key", name="uq_appointments_person_creation_idempotency"),
    )
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    title = Column(String, nullable=False)
    scheduled_at = Column(DateTime(timezone=True), nullable=True)
    scheduled_date = Column(Date, nullable=True)
    time_precision = Column(String(16), nullable=False, default="unknown", server_default="unknown")
    scheduled_at_timezone = Column(String, nullable=True)
    location = Column(String, nullable=True)
    location_type = Column(String, nullable=True)
    provider = Column(String, nullable=True)
    healthcare_org = Column(String, nullable=True)
    preparation_notes = Column(Text, nullable=True)
    documents_to_bring = Column(JSONList, nullable=True)
    medication_questions = Column(JSONList, nullable=True)
    travel_notes = Column(Text, nullable=True)
    status = Column(String, nullable=False, default="scheduled")
    # Booking confirmation is separate from the legacy time/display lifecycle.
    # Only an explicit caregiver action after provider confirmation may set confirmed.
    booking_status = Column(String(32), nullable=False, default="not_booked", server_default="not_booked")
    booking_confirmation_method = Column(String(32), nullable=True)
    booking_confirmation_note = Column(Text, nullable=True)
    booking_confirmed_at = Column(DateTime(timezone=True), nullable=True)
    booking_confirmed_by_caregiver_id = Column(String(36), nullable=True)
    # Caregiver-supplied provider contact and booking instructions; not externally verified.
    booking_contact = Column(Text, nullable=True)
    booking_instructions = Column(Text, nullable=True)
    creation_idempotency_key = Column(String(128), nullable=True)
    creation_request_sha256 = Column(String(64), nullable=True)
    time_provenance = Column(String, nullable=True)
    location_provenance = Column(String, nullable=True)
    evidence_ids = Column(JSONList, nullable=True)
    created_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    # PostgreSQL trigger owns this monotonic concurrency token.
    revision = Column(Integer, nullable=False, default=1, server_default=text("1"), server_onupdate=FetchedValue())


_REVISION_JSON = JSON().with_variant(JSONB(), "postgresql")


class AppointmentRevision(Base):
    """Immutable, database-captured appointment history; no cascading FK by design."""

    __tablename__ = "appointment_revisions"
    __table_args__ = (
        UniqueConstraint("appointment_id", "revision_number", name="uq_appointment_revision_number"),
        Index("ix_appointment_revisions_person_recorded", "person_id", "recorded_at"),
        Index("ix_appointment_revisions_appointment_recorded", "appointment_id", "recorded_at"),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    appointment_id = Column(String(36), nullable=False)
    person_id = Column(String(36), nullable=False)
    revision_number = Column(Integer, nullable=False)
    event_type = Column(String(40), nullable=False)
    actor_type = Column(String(40), nullable=False, server_default="system_unattributed")
    actor_id = Column(String(36), nullable=True)
    source_type = Column(String(40), nullable=True)
    source_id = Column(String(160), nullable=True)
    session_id = Column(String(36), nullable=True)
    transaction_id = Column(String(40), nullable=True)
    reason = Column(Text, nullable=True)
    changed_fields = Column(_REVISION_JSON, nullable=False, default=list, server_default=text("'[]'"))
    before_snapshot = Column(_REVISION_JSON, nullable=True)
    after_snapshot = Column(_REVISION_JSON, nullable=False)
    recorded_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CareTransition(Base):
    __tablename__ = "care_transitions"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    from_location = Column(String, nullable=True)
    to_location = Column(String, nullable=False)
    transition_type = Column(String, nullable=False)
    triggered_by_event_id = Column(String, ForeignKey("care_events.id"), nullable=True)
    occurred_at = Column(DateTime(timezone=True), nullable=False)
    time_provenance = Column(String, nullable=True)
    location_provenance = Column(String, nullable=True)
    evidence_ids = Column(JSONList, nullable=True)
    notes = Column(Text, nullable=True)
    created_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class Location(Base):
    __tablename__ = "locations"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    location_type = Column(String, nullable=False)
    address = Column(Text, nullable=True)
    city = Column(String, nullable=True)
    state = Column(String, nullable=True)
    country = Column(String, nullable=False, default="US")
    timezone = Column(String, nullable=True)
    is_primary = Column(Boolean, default=False)
    healthcare_org = Column(String, nullable=True)
    provider = Column(String, nullable=True)
    preferred_pharmacy = Column(String, nullable=True)
    laboratory = Column(String, nullable=True)
    specialists = Column(JSONList, nullable=True)
    nearby_hospitals = Column(JSONList, nullable=True)
    location_provenance = Column(String, nullable=True)
    evidence_ids = Column(JSONList, nullable=True)
    extra_metadata = Column(JSONList, nullable=True)
    created_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


class DailyIntelligence(Base):
    __tablename__ = "daily_intelligence"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    intelligence_date = Column(DateTime(timezone=True), nullable=False)
    overdue_items = Column(JSONList, nullable=True)
    upcoming_items = Column(JSONList, nullable=True)
    active_windows = Column(JSONList, nullable=True)
    expired_windows = Column(JSONList, nullable=True)
    daily_summary = Column(Text, nullable=True)
    source_event_ids = Column(JSONList, nullable=True)
    source_appointment_ids = Column(JSONList, nullable=True)
    source_care_window_ids = Column(JSONList, nullable=True)
    # Immutable revision watermark for every source row used to build this projection.
    source_revision_vector = Column(JSONList, nullable=False, default=list)
    generated_at = Column(DateTime(timezone=True), server_default=func.now())


class TimezoneContext(Base):
    __tablename__ = "timezone_contexts"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=True)
    timezone_id = Column(String, nullable=False)
    is_primary = Column(Boolean, default=False)
    source = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class TemporalRelationship(Base):
    __tablename__ = "temporal_relationships"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    event_a_id = Column(String, ForeignKey("care_events.id"), nullable=True)
    event_b_id = Column(String, ForeignKey("care_events.id"), nullable=True)
    relationship_type = Column(String, nullable=False)
    time_difference_seconds = Column(String, nullable=True)
    confidence = Column(Float, nullable=True)
    evidence_ids = Column(JSONList, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
