"""Caregiver Understanding & Authorization Framework persistence.

CUAF is a governance ledger around existing care workflows. It is not a second
care record and never promotes model output into authoritative care facts.
"""
from __future__ import annotations

import uuid
from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer,
    JSON, String, Text, UniqueConstraint, event,
)
from sqlalchemy.orm import Session
from sqlalchemy.sql import func
from app.core.database import Base


def _id() -> str:
    return str(uuid.uuid4())


class CuafInteraction(Base):
    __tablename__ = "cuaf_interactions"
    __table_args__ = (
        Index("ix_cuaf_interactions_person_created", "person_id", "created_at"),
        Index("ix_cuaf_interactions_caregiver_state", "caregiver_id", "state"),
        CheckConstraint("version >= 1", name="ck_cuaf_interactions_version"),
    )

    id = Column(String(36), primary_key=True, default=_id)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    channel = Column(String(40), nullable=False)
    source_text = Column(Text, nullable=False)
    intent = Column(String(80), nullable=False)
    subject_id = Column(String, nullable=True)
    understanding_status = Column(String(40), nullable=False, default="awaiting_confirmation")
    context_status = Column(String(32), nullable=False, default="not_checked", server_default="not_checked")
    state = Column(String(48), nullable=False, default="awaiting_understanding_confirmation")
    current_interpretation_id = Column(String(36), nullable=True)
    version = Column(Integer, nullable=False, default=1, server_default="1")
    confirmed_at = Column(DateTime(timezone=True), nullable=True)
    rejected_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class CuafInterpretation(Base):
    __tablename__ = "cuaf_interpretations"
    __table_args__ = (
        UniqueConstraint("interaction_id", "revision", name="uq_cuaf_interpretation_revision"),
        Index("ix_cuaf_interpretations_interaction", "interaction_id", "created_at"),
    )

    id = Column(String(36), primary_key=True, default=_id)
    interaction_id = Column(String(36), ForeignKey("cuaf_interactions.id", ondelete="CASCADE"), nullable=False)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    revision = Column(Integer, nullable=False)
    interpretation = Column(JSON, nullable=False)
    understanding_status = Column(String(40), nullable=False)
    ambiguity_items = Column(JSON, nullable=False, default=list)
    missing_context = Column(JSON, nullable=False, default=list)
    conflicts = Column(JSON, nullable=False, default=list)
    origin = Column(String(32), nullable=False, default="system_proposed")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())



class CuafContextVerification(Base):
    """Immutable, versioned evidence of the LCR context snapshot checked for an interaction."""
    __tablename__ = "cuaf_context_verifications"
    __table_args__ = (
        UniqueConstraint("interaction_id", "verification_revision", name="uq_cuaf_context_verification_revision"),
        Index("ix_cuaf_context_verifications_interaction_created", "interaction_id", "created_at"),
        Index("ix_cuaf_context_verifications_person_created", "person_id", "created_at"),
    )

    id = Column(String(36), primary_key=True, default=_id)
    interaction_id = Column(String(36), ForeignKey("cuaf_interactions.id", ondelete="CASCADE"), nullable=False)
    interpretation_id = Column(String(36), ForeignKey("cuaf_interpretations.id", ondelete="CASCADE"), nullable=False)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    verification_revision = Column(Integer, nullable=False)
    status = Column(String(32), nullable=False)
    verification = Column(JSON, nullable=False)
    source_snapshot_sha256 = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CuafClarification(Base):
    __tablename__ = "cuaf_clarifications"
    __table_args__ = (Index("ix_cuaf_clarifications_interaction", "interaction_id", "created_at"),)

    id = Column(String(36), primary_key=True, default=_id)
    interaction_id = Column(String(36), ForeignKey("cuaf_interactions.id", ondelete="CASCADE"), nullable=False)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    question = Column(Text, nullable=False)
    response = Column(Text, nullable=True)
    response_kind = Column(String(32), nullable=False, default="awaiting_response")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    responded_at = Column(DateTime(timezone=True), nullable=True)


class CuafActionProposal(Base):
    __tablename__ = "cuaf_action_proposals"
    __table_args__ = (
        Index("ix_cuaf_action_proposals_person_status", "person_id", "status", "created_at"),
        UniqueConstraint("person_id", "idempotency_key", name="uq_cuaf_action_proposal_idempotency"),
    )

    id = Column(String(36), primary_key=True, default=_id)
    interaction_id = Column(String(36), ForeignKey("cuaf_interactions.id", ondelete="RESTRICT"), nullable=False)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    operation = Column(String(120), nullable=False)
    risk_level = Column(String(24), nullable=False)
    payload = Column(JSON, nullable=False)
    payload_sha256 = Column(String(64), nullable=False)
    policy_version = Column(String(80), nullable=False)
    status = Column(String(40), nullable=False, default="awaiting_approval")
    idempotency_key = Column(String(128), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class CuafAuthorization(Base):
    __tablename__ = "cuaf_authorizations"
    __table_args__ = (
        Index("ix_cuaf_authorizations_person_decided", "person_id", "decided_at"),
        UniqueConstraint("proposal_id", "decision_version", name="uq_cuaf_authorization_proposal_version"),
    )

    id = Column(String(36), primary_key=True, default=_id)
    proposal_id = Column(String(36), ForeignKey("cuaf_action_proposals.id", ondelete="RESTRICT"), nullable=False)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    decision = Column(String(16), nullable=False)
    approved_payload_sha256 = Column(String(64), nullable=False)
    decision_version = Column(Integer, nullable=False)
    authorization_source = Column(String(32), nullable=False, default="explicit")
    reason = Column(Text, nullable=True)
    decided_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=True)


class CuafPermissionGrant(Base):
    __tablename__ = "cuaf_permission_grants"
    __table_args__ = (
        Index("ix_cuaf_permission_grants_scope", "person_id", "caregiver_id", "integration", "capability"),
    )

    id = Column(String(36), primary_key=True, default=_id)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    integration = Column(String(100), nullable=False)
    capability = Column(String(120), nullable=False)
    resource_scope = Column(JSON, nullable=False, default=dict)
    granted_by_caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="SET NULL"), nullable=True)
    granted_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    revocation_reason = Column(Text, nullable=True)


class CuafExecutionRecord(Base):
    __tablename__ = "cuaf_execution_records"
    __table_args__ = (
        UniqueConstraint("person_id", "idempotency_key", name="uq_cuaf_execution_idempotency"),
        Index("ix_cuaf_execution_proposal_created", "proposal_id", "created_at"),
    )

    id = Column(String(36), primary_key=True, default=_id)
    proposal_id = Column(String(36), ForeignKey("cuaf_action_proposals.id", ondelete="RESTRICT"), nullable=False)
    authorization_id = Column(String(36), ForeignKey("cuaf_authorizations.id", ondelete="RESTRICT"), nullable=False)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    idempotency_key = Column(String(128), nullable=False)
    payload_sha256 = Column(String(64), nullable=False)
    status = Column(String(32), nullable=False)
    result = Column(JSON, nullable=False, default=dict)
    failure_code = Column(String(100), nullable=True)
    executed_at = Column(DateTime(timezone=True), nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CuafAuditEvent(Base):
    __tablename__ = "cuaf_audit_events"
    __table_args__ = (
        Index("ix_cuaf_audit_person_created", "person_id", "created_at"),
        Index("ix_cuaf_audit_interaction_created", "interaction_id", "created_at"),
    )

    id = Column(String(36), primary_key=True, default=_id)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="SET NULL"), nullable=True)
    interaction_id = Column(String(36), ForeignKey("cuaf_interactions.id", ondelete="SET NULL"), nullable=True)
    proposal_id = Column(String(36), ForeignKey("cuaf_action_proposals.id", ondelete="SET NULL"), nullable=True)
    event_type = Column(String(80), nullable=False)
    outcome = Column(String(32), nullable=False)
    policy_version = Column(String(80), nullable=False)
    details = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CuafAssertionWriteReceipt(Base):
    """Append-only, database-verified receipt for each authorized LCR assertion mutation."""
    __tablename__ = "cuaf_assertion_write_receipts"
    __table_args__ = (
        UniqueConstraint("authorization_id", "assertion_id", "mutation_kind", name="uq_cuaf_assertion_write_authorization_target"),
        Index("ix_cuaf_assertion_write_person_created", "person_id", "created_at"),
    )

    id = Column(String(36), primary_key=True, default=_id)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String, ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    authorization_id = Column(String(36), ForeignKey("cuaf_authorizations.id", ondelete="RESTRICT"), nullable=False)
    proposal_id = Column(String(36), ForeignKey("cuaf_action_proposals.id", ondelete="RESTRICT"), nullable=False)
    assertion_id = Column(String, nullable=False)
    mutation_kind = Column(String(16), nullable=False)
    operation = Column(String(120), nullable=False)
    payload_sha256 = Column(String(64), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


@event.listens_for(Session, "before_flush")
def _cuaf_audit_is_append_only(session, flush_context, instances):
    if any(isinstance(row, CuafAuditEvent) for row in session.dirty):
        raise ValueError("CUAF audit events are append-only")
    if any(isinstance(row, (CuafAuditEvent, CuafPermissionGrant)) for row in session.deleted):
        raise ValueError("CUAF audit events and standing permission grants cannot be deleted")


_CUAF_GOVERNED_INSERT_TYPES = (
    CuafActionProposal, CuafAuthorization, CuafExecutionRecord,
    CuafContextVerification, CuafPermissionGrant,
)


def permit_cuaf_governed_insert(session: Session, row) -> None:
    """Issue a one-use in-process permit to a shared CUAF service operation."""
    session.info.setdefault("cuaf_governed_insert_permits", set()).add(id(row))


def permit_cuaf_governed_update(session: Session, row) -> None:
    """Issue a one-use permit for a scoped standing-permission lifecycle change."""
    session.info.setdefault("cuaf_governed_update_permits", set()).add(id(row))


@event.listens_for(Session, "before_flush")
def _cuaf_governed_rows_require_service_permits(session, flush_context, instances):
    insert_permits = session.info.get("cuaf_governed_insert_permits", set())
    governed = [
        row for row in session.new
        if isinstance(row, _CUAF_GOVERNED_INSERT_TYPES)
    ]
    unauthorized = [row for row in governed if id(row) not in insert_permits]
    if unauthorized:
        raise ValueError(
            "CUAF proposals, authorizations, execution receipts, permission grants and context snapshots "
            "must be created through the shared CUAF service."
        )
    for row in governed:
        insert_permits.remove(id(row))

    update_permits = session.info.get("cuaf_governed_update_permits", set())
    changed_grants = [
        row for row in session.dirty
        if isinstance(row, CuafPermissionGrant) and session.is_modified(row, include_collections=False)
    ]
    unauthorized_updates = [row for row in changed_grants if id(row) not in update_permits]
    if unauthorized_updates:
        raise ValueError("CUAF standing permissions must be renewed or revoked through the shared CUAF service.")
    for row in changed_grants:
        update_permits.remove(id(row))
