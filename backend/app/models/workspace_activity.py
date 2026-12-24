"""Minimal, durable Today visit state scoped to one caregiver and care record."""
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
            "ix_workspace_visit_actor_confirmed",
            "person_id", "caregiver_id", "last_confirmed_visit_at",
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
    # The first visit establishes a baseline without claiming older records
    # are new. A later visit becomes the boundary only after client acknowledgement.
    first_visit_at = Column(DateTime(timezone=True), nullable=False)
    last_confirmed_visit_id = Column(String(36), nullable=True)
    last_confirmed_visit_at = Column(DateTime(timezone=True), nullable=True)
    pending_visit_id = Column(String(36), nullable=True)
    pending_visit_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(
        DateTime(timezone=True), nullable=False,
        server_default=func.now(), onupdate=func.now(),
    )
