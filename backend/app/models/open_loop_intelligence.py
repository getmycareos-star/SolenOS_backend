"""Versioned task/context/expectation contracts for Open Loop care matters."""
import uuid
from sqlalchemy import Column, DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.sql import func
from app.core.database import Base


class OpenLoopIntelligence(Base):
    __tablename__ = "open_loop_intelligence"
    __table_args__ = (UniqueConstraint("person_id", "loop_id", name="uq_open_loop_intelligence_person_loop"),)
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False, index=True)
    loop_id = Column(String, ForeignKey("open_loop_records.id", ondelete="CASCADE"), nullable=False, index=True)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    task_statement = Column(Text, nullable=False)
    context_note = Column(Text, nullable=True)
    context_refs = Column(JSON, nullable=False, default=list)
    expectations = Column(JSON, nullable=False, default=list)
    owner_caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="SET NULL"), nullable=True)
    due_at = Column(DateTime(timezone=True), nullable=True)
    revision = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class OpenLoopIntelligenceRevision(Base):
    __tablename__ = "open_loop_intelligence_revisions"
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False, index=True)
    loop_id = Column(String, ForeignKey("open_loop_records.id", ondelete="CASCADE"), nullable=False, index=True)
    intelligence_id = Column(String(36), ForeignKey("open_loop_intelligence.id", ondelete="CASCADE"), nullable=False, index=True)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    revision = Column(Integer, nullable=False)
    change_reason = Column(String(1000), nullable=True)
    snapshot = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
