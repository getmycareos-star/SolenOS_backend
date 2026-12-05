"""Product-learning records. These tables are deliberately separate from the Living Care Record."""
import uuid
from sqlalchemy import Column, String, DateTime, Text, Integer, Float, ForeignKey, JSON, UniqueConstraint, Index
from sqlalchemy.sql import func
from app.core.database import Base

class ProductUsageEvent(Base):
    __tablename__ = "product_usage_events"
    __table_args__ = (
        UniqueConstraint("person_id", "idempotency_key", name="uq_product_usage_person_idem"),
        Index("ix_product_usage_person_time", "person_id", "occurred_at"),
        Index("ix_product_usage_person_workflow_time", "person_id", "workflow", "occurred_at"),
        Index("ix_product_usage_event_time", "event_name", "occurred_at"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String(36), ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String(36), ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    idempotency_key = Column(String(96), nullable=False)
    event_name = Column(String(64), nullable=False)
    workflow = Column(String(48), nullable=False)
    outcome = Column(String(24), nullable=False)
    properties = Column(JSON, nullable=False, default=dict)
    occurred_at = Column(DateTime(timezone=True), nullable=False)
    received_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

class ProductFeedback(Base):
    __tablename__ = "product_feedback"
    __table_args__ = (Index("ix_product_feedback_person_created", "person_id", "created_at"),)
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String(36), ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String(36), ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    category = Column(String(48), nullable=False)
    workflow = Column(String(48), nullable=True)
    rating = Column(Integer, nullable=True)
    detail = Column(Text, nullable=True)
    status = Column(String(24), nullable=False, default="received", server_default="received")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    withdrawn_at = Column(DateTime(timezone=True), nullable=True)

class LearningSignal(Base):
    __tablename__ = "learning_signals"
    __table_args__ = (
        UniqueConstraint("person_id", "fingerprint", name="uq_learning_signal_person_fingerprint"),
        Index("ix_learning_signals_person_status", "person_id", "status"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String(36), ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    signal_type = Column(String(48), nullable=False)
    workflow = Column(String(48), nullable=False)
    fingerprint = Column(String(64), nullable=False)
    evidence_count = Column(Integer, nullable=False, default=0)
    confidence = Column(Float, nullable=False, default=0.0)
    evidence_event_ids = Column(JSON, nullable=False, default=list)
    status = Column(String(24), nullable=False, default="needs_review", server_default="needs_review")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
