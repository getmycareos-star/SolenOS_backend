"""Durable, minimal caregiver-specific Today workspace visit state."""
import uuid

from sqlalchemy import Column, DateTime, ForeignKey, Index, String, UniqueConstraint, func

from app.core.database import Base


class CaregiverWorkspaceVisit(Base):
    __tablename__ = "caregiver_workspace_visits"
    __table_args__ = (
        UniqueConstraint(
            "person_id", "caregiver_id",
            name="uq_workspace_visit_person_caregiver",
        ),
        Index(
            "ix_workspace_visit_actor_last_seen",
            "person_id", "caregiver_id", "last_visit_at",
        ),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(
        String, ForeignKey("persons.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    caregiver_id = Column(
        String, ForeignKey("caregivers.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    # Only the latest request key is retained. It makes a retry idempotent
    # without collecting an unbounded history of caregiver page visits.
    last_visit_id = Column(String(36), nullable=True)
    previous_visit_at = Column(DateTime(timezone=True), nullable=True)
    last_visit_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
