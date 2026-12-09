"""Persisted product-improvement decisions, separate from care records."""
import uuid

from sqlalchemy import (
    Column, String, DateTime, Integer, Text, JSON, ForeignKey,
    UniqueConstraint, Index, CheckConstraint,
)
from sqlalchemy.sql import func

from app.core.database import Base


class LearningDecision(Base):
    __tablename__ = "learning_decisions"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="uq_learning_decisions_fingerprint"),
        Index("ix_learning_decisions_priority", "status", "priority_score"),
        Index("ix_learning_decisions_aggregate", "aggregate_id"),
        Index("ix_learning_decisions_improvement", "improvement_id"),
        Index("ix_learning_decisions_weakness", "weakness_type"),
        CheckConstraint("priority_score BETWEEN 0 AND 100", name="ck_learning_decision_score"),
        CheckConstraint("priority_band IN ('low','medium','high','critical')", name="ck_learning_decision_priority_band"),
        CheckConstraint(
            "status IN ('candidate','accepted','deferred','rejected','proposal_created','stale')",
            name="ck_learning_decision_status",
        ),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    aggregate_id = Column(
        String(36), ForeignKey("learning_aggregates.id", ondelete="CASCADE"), nullable=False
    )
    fingerprint = Column(String(160), nullable=False)
    algorithm_version = Column(String(48), nullable=False)
    priority_score = Column(Integer, nullable=False)
    priority_band = Column(String(16), nullable=False)
    weakness_type = Column(String(48), nullable=False)
    evidence_quality = Column(String(24), nullable=False)
    impact_assessment = Column(JSON, nullable=False, default=dict)
    strategy_options = Column(JSON, nullable=False, default=list)
    population_digest = Column(String(64), nullable=True)
    dimensions = Column(JSON, nullable=False, default=dict)
    evidence_snapshot = Column(JSON, nullable=False, default=dict)
    evidence_gaps = Column(JSON, nullable=False, default=list)
    recommendation = Column(Text, nullable=False)
    status = Column(String(24), nullable=False, default="candidate", server_default="candidate")
    decision_note = Column(Text, nullable=True)
    reviewer_id = Column(String(120), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    improvement_id = Column(
        String(36), ForeignKey("learning_improvements.id", ondelete="SET NULL"), nullable=True
    )
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
