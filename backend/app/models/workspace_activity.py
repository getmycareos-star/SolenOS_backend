"""Durable, caregiver-specific visits to the Today workspace."""
import uuid

from sqlalchemy import Column, DateTime, ForeignKey, Index, String, UniqueConstraint, func

from app.core.database import Base


class CaregiverWorkspaceVisit(Base):
    __tablename__ = "caregiver_workspace_visits"
    __table_args__ = (
        UniqueConstraint(
            "person_id", "caregiver_id", "visit_id",
            name="uq_workspace_visit_actor_request",
        ),
        Index(
            "ix_workspace_visit_actor_opened",
            "person_id", "caregiver_id", "opened_at",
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
    # Client-generated UUID is only an idempotency key. Identity always comes
    # from the authenticated server-side session.
    visit_id = Column(String(36), nullable=False)
    previous_visit_at = Column(DateTime(timezone=True), nullable=True)
    opened_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


