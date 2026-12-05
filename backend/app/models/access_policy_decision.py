"""Append-only, content-minimal authorization decision records."""
import uuid
from sqlalchemy import Column, DateTime, ForeignKey, Index, String
from sqlalchemy.sql import func
from app.core.database import Base

class AccessPolicyDecision(Base):
    __tablename__ = "access_policy_decisions"
    __table_args__ = (
        Index("ix_access_policy_decisions_person_time", "person_id", "occurred_at"),
        Index("ix_access_policy_decisions_actor_time", "actor_caregiver_id", "occurred_at"),
        Index("ix_access_policy_decisions_request_id", "request_id"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String(36), ForeignKey("persons.id", ondelete="SET NULL"), nullable=True)
    actor_caregiver_id = Column(String(36), ForeignKey("caregivers.id", ondelete="SET NULL"), nullable=True)
    permission_key = Column(String(80), nullable=False)
    resource_type = Column(String(80), nullable=False)
    decision = Column(String(16), nullable=False)
    reason_code = Column(String(80), nullable=False)
    policy_version = Column(String(40), nullable=False)
    request_id = Column(String(128), nullable=True)
    occurred_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
