"""Persisted, person-scoped self-assessment snapshots; never a care-record authority."""
import uuid
from sqlalchemy import Column, String, DateTime, Integer, Boolean, JSON, ForeignKey, Index, UniqueConstraint, CheckConstraint
from sqlalchemy.sql import func, text
from app.core.database import Base


class SelfAssessmentSnapshot(Base):
    __tablename__ = "self_assessment_snapshots"
    __table_args__ = (
        UniqueConstraint("person_id", "caregiver_id", "fingerprint", name="uq_self_assessment_scope_fingerprint"),
        Index("ix_self_assessment_scope_created", "person_id", "caregiver_id", "created_at"),
        Index("ix_self_assessment_engine_created", "engine_version", "created_at"),
        Index("ix_self_assessment_scope_invalidation", "person_id", "caregiver_id", "invalidated_at"),
        CheckConstraint("status IN ('unknown','insufficient_evidence','partial','operational','degraded','blocked')", name="ck_self_assessment_status"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String(36), ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String(36), ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    engine_version = Column(String(80), nullable=False)
    registry_version = Column(String(40), nullable=False)
    fingerprint = Column(String(64), nullable=False)
    status = Column(String(32), nullable=False)
    source_revision = Column(String(80), nullable=True)
    evidence_manifest = Column(JSON, nullable=False, default=dict)
    assessment = Column(JSON, nullable=False)
    assessed_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    invalidated_at = Column(DateTime(timezone=True), nullable=True)
    invalidation_reason = Column(String(120), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class SelfAssessmentInvalidationEvent(Base):
    """Minimal, non-content event cursor for dependency-aware assessment invalidation."""
    __tablename__ = "self_assessment_invalidation_events"
    __table_args__ = (
        Index("ix_self_assessment_invalidation_person_time", "person_id", "occurred_at"),
        Index("ix_self_assessment_invalidation_scope_time", "person_id", "caregiver_id", "occurred_at"),
        CheckConstraint("change_kind IN ('INSERT','UPDATE','DELETE')", name="ck_self_assessment_invalidation_change_kind"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String(36), ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String(36), ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=True)
    source_table = Column(String(80), nullable=False)
    source_record_id = Column(String(128), nullable=True)
    change_kind = Column(String(16), nullable=False)
    occurred_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class SelfAssessmentRun(Base):
    """Durable synchronous-run state for retryable assessment execution."""
    __tablename__ = "self_assessment_runs"
    __table_args__ = (
        UniqueConstraint(
            "person_id", "caregiver_id", "idempotency_key",
            name="uq_self_assessment_run_scope_key",
        ),
        Index("ix_self_assessment_runs_scope_created", "person_id", "caregiver_id", "created_at"),
        Index("ix_self_assessment_runs_status_started", "status", "started_at"),
        Index(
            "uq_self_assessment_single_running_scope",
            "person_id", "caregiver_id",
            unique=True,
            postgresql_where=text("status = 'running'"),
        ),
        CheckConstraint(
            "status IN ('running','completed','failed','abandoned')",
            name="ck_self_assessment_run_status",
        ),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String(36), ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String(36), ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    idempotency_key = Column(String(64), nullable=False)
    status = Column(String(16), nullable=False, default="running", server_default="running")
    attempt_count = Column(Integer, nullable=False, default=1, server_default="1")
    force_full = Column(Boolean, nullable=False, default=False, server_default="false")
    engine_version = Column(String(40), nullable=False)
    registry_version = Column(String(40), nullable=False)
    source_event_cursor = Column(String(36), nullable=True)
    snapshot_id = Column(String(36), ForeignKey("self_assessment_snapshots.id", ondelete="SET NULL"), nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)
    failed_at = Column(DateTime(timezone=True), nullable=True)
    error_code = Column(String(120), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

class QualityEngineEvidence(Base):
    """Exact-commit system-level CI evidence; never a person-level care record."""

    __tablename__ = "quality_engine_evidence"
    __table_args__ = (
        UniqueConstraint(
            "commit_sha", "source_workflow_run_id",
            name="uq_quality_engine_evidence_commit_source_run",
        ),
        Index("ix_quality_engine_evidence_ingested", "ingested_at"),
        Index("ix_quality_engine_evidence_commit", "commit_sha", "ingested_at"),
        CheckConstraint("gate_result = 'passed'", name="ck_quality_engine_evidence_passed_gate"),
        CheckConstraint("quality_test_result = 'passed'", name="ck_quality_engine_evidence_passed_tests"),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    commit_sha = Column(String(40), nullable=False)
    repository = Column(String(160), nullable=False)
    source_workflow_run_id = Column(String(32), nullable=False)
    source_workflow_run_url = Column(String(500), nullable=False)
    certification_workflow_run_id = Column(String(32), nullable=False)
    certification_workflow_run_url = Column(String(500), nullable=False)
    workflow_ref = Column(String(500), nullable=False)
    artifact_sha256 = Column(String(64), nullable=False)
    artifact = Column(JSON, nullable=False)
    certification_manifest = Column(JSON, nullable=False)
    gate_result = Column(String(24), nullable=False)
    quality_test_result = Column(String(24), nullable=False)
    ingested_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

