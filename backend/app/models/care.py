from sqlalchemy import Column, String, DateTime, Date, Boolean, Text, ForeignKey, Float, Integer, JSON, UniqueConstraint, event, inspect as sa_inspect
from sqlalchemy.sql import func
from sqlalchemy.orm import Session
import hashlib
import uuid
from app.core.database import Base
from app.core.types import JSONList


class Person(Base):
    __tablename__ = "persons"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    name = Column(String, nullable=False)
    date_of_birth = Column(Date, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


class Caregiver(Base):
    __tablename__ = "caregivers"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    name = Column(String, nullable=False)
    email = Column(String, unique=True, nullable=True)
    relationship = Column(String, nullable=False)
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    timezone = Column(String, nullable=False, default="UTC")
    timezone_configured = Column(Boolean, nullable=False, default=False, server_default="false")
    preferred_name = Column(String(80), nullable=True)
    locale = Column(String(16), nullable=True)
    date_format = Column(String(24), nullable=True)
    measurement_system = Column(String(24), nullable=True)
    communication_style = Column(String(24), nullable=True)
    first_use_orientation_completed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class Evidence(Base):
    __tablename__ = "evidence"
    __table_args__ = (UniqueConstraint("person_id", "ingestion_key", name="uq_evidence_person_ingestion_key"),)
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    type = Column(String, nullable=False)
    evidence_kind = Column(String(40), nullable=True)
    epistemic_status = Column(String(32), nullable=True)
    source_text = Column(Text, nullable=False)
    original_file_path = Column(String, nullable=True)
    uploaded_at = Column(DateTime(timezone=True), server_default=func.now())
    uploaded_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=False)
    extra_metadata = Column(Text, nullable=True)
    time_provenance = Column(String, nullable=True)
    location = Column(String, nullable=True)
    confidence = Column(Float, nullable=True)
    evidence_status = Column(String, nullable=True)
    source_type = Column(String, nullable=True)
    source_span_start = Column(Integer, nullable=True)
    source_span_end = Column(Integer, nullable=True)
    # Reporter/author/collector are separate from the uploader identity.
    original_author = Column(Text, nullable=True)
    reported_by_label = Column(Text, nullable=True)
    reported_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=True)
    collected_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=True)
    collected_at = Column(DateTime(timezone=True), nullable=True)
    occurred_at = Column(DateTime(timezone=True), nullable=True)
    occurred_at_precision = Column(String(24), nullable=False, default=None, server_default="legacy_unverified")
    occurred_at_timezone = Column(String, nullable=True)
    origin_channel = Column(String(80), nullable=True)
    original_source_reference = Column(Text, nullable=True)
    parent_evidence_id = Column(String, ForeignKey("evidence.id", ondelete="SET NULL"), nullable=True)
    source_text_sha256 = Column(String(64), nullable=True)
    ingested_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    # Acquisition context is separate from upload identity and source event time.
    # origin_device_ref is an optional opaque label; never store raw hardware identifiers.
    reported_at = Column(DateTime(timezone=True), nullable=True)
    collection_method = Column(String(80), nullable=True)
    origin_device_ref = Column(String(160), nullable=True)
    transfer_source = Column(String(160), nullable=True)
    transfer_reference = Column(Text, nullable=True)
    # Optional client-generated idempotency key; its request fingerprint is server-generated.
    ingestion_key = Column(String(128), nullable=True)
    ingestion_request_sha256 = Column(String(64), nullable=True)


@event.listens_for(Evidence, "before_insert")
def _hash_evidence_source_text(mapper, connection, target):
    # Hash the exact stored text representation; this does not authenticate the
    # upstream author or prove that an uploaded binary matches the text.
    if target.occurred_at_precision is None:
        if target.occurred_at is None:
            target.occurred_at_precision = "unknown"
        elif target.time_provenance == "server_recorded_at":
            target.occurred_at_precision = "legacy_unverified"
        else:
            target.occurred_at_precision = "exact"
    if target.source_text is not None:
        target.source_text_sha256 = hashlib.sha256(target.source_text.encode("utf-8")).hexdigest()


@event.listens_for(Evidence, "before_update")
def _prevent_evidence_source_mutation(mapper, connection, target):
    """The original source is append-only; corrections require a new record."""
    state = sa_inspect(target)
    if (
        state.attrs.source_text.history.has_changes()
        or state.attrs.source_text_sha256.history.has_changes()
    ):
        raise ValueError(
            "Original evidence source text and fingerprint are immutable; "
            "record a correction or derived evidence instead."
        )


class CareEvent(Base):
    __tablename__ = "care_events"
    __table_args__ = (
        UniqueConstraint("person_id", "ingestion_key", name="uq_care_events_person_ingestion_key"),
    )
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    event_type = Column(String, nullable=False)
    status = Column(String, nullable=False, default="recorded")
    occurred_at = Column(DateTime(timezone=True), nullable=True)
    occurred_at_precision = Column(String(24), nullable=False, default="legacy_unverified", server_default="legacy_unverified")
    occurred_at_timezone = Column(String, nullable=True)
    recorded_at = Column(DateTime(timezone=True), server_default=func.now())
    title = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    evidence_ids = Column(JSONList, nullable=True)
    location = Column(String, nullable=True)
    location_provenance = Column(String, nullable=True)
    time_provenance = Column(String, nullable=True)
    tags = Column(JSONList, nullable=True)
    created_by_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=False)
    # A server-verified retry key belongs to the canonical event, not just a
    # newly-created text Evidence row. This also covers captures that reference
    # already-uploaded documents and therefore create no new Evidence row.
    ingestion_key = Column(String(128), nullable=True)
    ingestion_request_sha256 = Column(String(64), nullable=True)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    significance_verdict = Column(String, nullable=True)
    attention_candidate = Column(Boolean, nullable=True, default=False)
    follow_up_candidate = Column(Boolean, nullable=True, default=False)
    confidence = Column(Float, nullable=True)
    situation_id = Column(String, ForeignKey("situations.id"), nullable=True)


@event.listens_for(CareEvent, "before_insert")
def _set_care_event_time_precision(mapper, connection, target):
    if target.occurred_at_precision is None:
        if target.occurred_at is None:
            target.occurred_at_precision = "unknown"
        elif target.time_provenance == "server_recorded_at":
            target.occurred_at_precision = "legacy_unverified"
        else:
            target.occurred_at_precision = "exact"


class Insight(Base):
    __tablename__ = "insights"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    title = Column(String, nullable=False)
    description = Column(Text, nullable=False)
    insight_type = Column(String, nullable=False)
    confidence = Column(Float, nullable=False)
    evidence_ids = Column(JSONList, nullable=False)
    possible_context = Column(Text, nullable=True)
    time_provenance = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    superseded_by_insight_id = Column(String, nullable=True)
    is_active = Column(Boolean, default=True)


class Correction(Base):
    __tablename__ = "corrections"
    __table_args__ = (
        UniqueConstraint("person_id", "idempotency_key", name="uq_corrections_person_idempotency_key"),
        UniqueConstraint("person_id", "request_sha256", name="uq_corrections_person_request_sha256"),
    )
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    target_type = Column(String, nullable=False)
    target_id = Column(String, nullable=False)
    original_text = Column(Text, nullable=False)
    corrected_text = Column(Text, nullable=False)
    reason = Column(Text, nullable=True)
    caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=False)
    idempotency_key = Column(String(128), nullable=True)
    request_sha256 = Column(String(64), nullable=True)
    processing_status = Column(String(24), nullable=False, default="legacy_unverified", server_default="legacy_unverified")
    processing_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    processing_error = Column(Text, nullable=True)
    care_continuity_execution = Column(JSON, nullable=True)
    processed_at = Column(DateTime(timezone=True), nullable=True)
    processing_started_at = Column(DateTime(timezone=True), nullable=True, index=True)
    next_retry_at = Column(DateTime(timezone=True), nullable=True, index=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())


@event.listens_for(Session, "before_flush")
def _protect_correction_source_payload(session, flush_context, instances):
    """Keep the submitted correction and its attribution immutable during retries."""
    immutable_fields = (
        "id", "person_id", "target_type", "target_id", "original_text",
        "corrected_text", "reason", "caregiver_id", "idempotency_key",
        "request_sha256", "created_at",
    )
    for correction in session.deleted:
        if isinstance(correction, Correction):
            raise ValueError(
                "Correction history is immutable; append a new correction instead of deleting an original record."
            )
    for correction in session.dirty:
        if not isinstance(correction, Correction):
            continue
        state = sa_inspect(correction)
        changed = [
            field for field in immutable_fields
            if state.attrs[field].history.has_changes()
        ]
        if changed:
            raise ValueError(
                "Correction source payload and attribution are immutable; "
                "append a new correction instead. Changed fields: "
                + ", ".join(changed)
            )
