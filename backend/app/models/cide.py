"""ORM mappings for CIDE's use of the canonical care decision/outcome records.

CIDE decisions are derived, immutable operational assessments. They never become
care facts and never write into the Living Care Record.
"""
import uuid

from sqlalchemy import (
    Boolean, Column, DateTime, Float, ForeignKey, Index, JSON, String, Text,
    UniqueConstraint, event,
)
from sqlalchemy.orm import Session
from sqlalchemy.sql import func

from app.core.database import Base


class CareDecision(Base):
    __tablename__ = "care_decisions"
    __table_args__ = (
        UniqueConstraint("person_id", "decision_fingerprint", name="uq_care_decisions_person_fingerprint"),
        Index("ix_care_decisions_person_scope_created", "person_id", "decision_scope_key", "created_at"),
        Index("ix_care_decisions_person_classification_created", "person_id", "classification", "created_at"),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String(36), ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    title = Column(String(240), nullable=False)
    decision_text = Column(Text, nullable=False)
    decision_status = Column(String(32), nullable=False, default="recorded", server_default="recorded")
    decided_at = Column(DateTime(timezone=True), nullable=True)
    recorded_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    context = Column(Text, nullable=True)
    evidence_ids = Column(JSON, nullable=False, default=list, server_default="[]")
    created_by_caregiver_id = Column(String(36), ForeignKey("caregivers.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    # CIDE-owned extension. Nullable values preserve compatibility with legacy
    # caregiver-authored decisions already stored in this canonical table.
    decision_scope_key = Column(String(180), nullable=True)
    decision_fingerprint = Column(String(64), nullable=True)
    decision_engine_version = Column(String(64), nullable=True)
    classification = Column(String(48), nullable=True)
    urgency = Column(String(24), nullable=True)
    severity = Column(String(24), nullable=True)
    confidence = Column(Float, nullable=True)
    baseline_comparison = Column(JSON, nullable=True)
    evidence_assessment = Column(JSON, nullable=True)
    temporal_assessment = Column(JSON, nullable=True)
    contextual_factors = Column(JSON, nullable=True)
    known_information = Column(JSON, nullable=True)
    missing_information = Column(JSON, nullable=True)
    conflicting_information = Column(JSON, nullable=True)
    recommended_action = Column(Text, nullable=True)
    escalation_reason = Column(Text, nullable=True)
    source_snapshot = Column(JSON, nullable=True)
    supersedes_decision_id = Column(String(36), ForeignKey("care_decisions.id"), nullable=True)


class CareDecisionOutcome(Base):
    __tablename__ = "decision_outcomes"
    __table_args__ = (
        UniqueConstraint(
            "person_id", "decision_id", "idempotency_key",
            name="uq_decision_outcomes_person_decision_idem",
        ),
        Index("ix_decision_outcomes_person_decision_created", "person_id", "decision_id", "created_at"),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String(36), ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    decision_id = Column(String(36), ForeignKey("care_decisions.id", ondelete="CASCADE"), nullable=False)
    outcome_status = Column(String(32), nullable=False, default="unknown", server_default="unknown")
    observed_at = Column(DateTime(timezone=True), nullable=True)
    description = Column(Text, nullable=True)
    evidence_ids = Column(JSON, nullable=False, default=list, server_default="[]")
    is_intended_outcome = Column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    created_by_caregiver_id = Column(String(36), ForeignKey("caregivers.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    # CIDE response/verification extension. Legacy outcomes remain valid with
    # null idempotency keys and no event type.
    event_type = Column(String(48), nullable=True)
    idempotency_key = Column(String(96), nullable=True)
    response_payload = Column(JSON, nullable=True)
    source_event_id = Column(String(36), ForeignKey("care_events.id", ondelete="SET NULL"), nullable=True)


@event.listens_for(CareDecision, "before_update")
def _prevent_cide_decision_mutation(mapper, connection, target):
    if target.decision_engine_version:
        raise ValueError("CIDE decisions are immutable; create a superseding decision")


@event.listens_for(CareDecision, "before_delete")
def _prevent_cide_decision_deletion(mapper, connection, target):
    if target.decision_engine_version:
        raise ValueError("CIDE decisions are historical records and cannot be deleted")


@event.listens_for(Session, "before_flush")
def _prevent_cide_outcome_mutation(session, flush_context, instances):
    model = CareDecisionOutcome
    if any(
        isinstance(item, model) and (item.event_type is not None or item.idempotency_key is not None)
        for item in session.dirty
    ):
        raise ValueError("CIDE decision outcomes are append-only")
    if any(
        isinstance(item, model) and (item.event_type is not None or item.idempotency_key is not None)
        for item in session.deleted
    ):
        raise ValueError("CIDE decision outcomes cannot be deleted")
