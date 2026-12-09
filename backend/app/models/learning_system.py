"""Product-learning records. These tables are deliberately separate from the Living Care Record."""
import uuid
from sqlalchemy import Column, String, DateTime, Text, Integer, Float, ForeignKey, JSON, UniqueConstraint, Index, CheckConstraint
from sqlalchemy.sql import func
from app.core.database import Base

class ProductUsageEvent(Base):
    __tablename__ = "product_usage_events"
    __table_args__ = (
        UniqueConstraint("person_id", "caregiver_id", "idempotency_key", name="uq_product_usage_person_caregiver_idem"),
        Index("ix_product_usage_person_caregiver_time", "person_id", "caregiver_id", "occurred_at"),
        Index("ix_product_usage_person_caregiver_workflow_time", "person_id", "caregiver_id", "workflow", "occurred_at"),
        Index("ix_product_usage_person_caregiver_received", "person_id", "caregiver_id", "received_at"),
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
    __table_args__ = (Index("ix_product_feedback_person_caregiver_created", "person_id", "caregiver_id", "created_at"),)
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
    resolution_note = Column(Text, nullable=True)
    reviewer_id = Column(String(120), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)

class LearningSignal(Base):
    __tablename__ = "learning_signals"
    __table_args__ = (
        UniqueConstraint("person_id", "caregiver_id", "fingerprint", name="uq_learning_signal_person_caregiver_fingerprint"),
        Index("ix_learning_signals_person_caregiver_status", "person_id", "caregiver_id", "status"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String(36), ForeignKey("persons.id", ondelete="CASCADE"), nullable=False)
    caregiver_id = Column(String(36), ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False)
    signal_type = Column(String(48), nullable=False)
    workflow = Column(String(48), nullable=False)
    fingerprint = Column(String(64), nullable=False)
    evidence_count = Column(Integer, nullable=False, default=0)
    confidence = Column(Float, nullable=False, default=0.0)
    evidence_event_ids = Column(JSON, nullable=False, default=list)
    status = Column(String(24), nullable=False, default="needs_review", server_default="needs_review")
    reviewer_id = Column(String(120), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    resolution_note = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class LearningAggregate(Base):
    """K-anonymous cross-caregiver usage patterns; contains no subject identifiers."""
    __tablename__ = "learning_aggregates"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="uq_learning_aggregate_fingerprint"),
        Index("ix_learning_aggregates_window", "window_end"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workflow = Column(String(48), nullable=False)
    event_name = Column(String(64), nullable=False)
    event_count = Column(Integer, nullable=False, default=0)
    distinct_people = Column(Integer, nullable=False, default=0)
    minimum_subject_threshold = Column(Integer, nullable=False, default=5)
    fingerprint = Column(String(64), nullable=False)
    # Scoped keyed HMAC digest of the contributing subject set. Raw subject IDs are never stored.
    subject_population_digest = Column(String(64), nullable=True)
    window_start = Column(DateTime(timezone=True), nullable=False)
    window_end = Column(DateTime(timezone=True), nullable=False)
    status = Column(String(24), nullable=False, default="needs_review", server_default="needs_review")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class LearningImprovement(Base):
    """Human-governed product improvement with measurable before/after evidence."""
    __tablename__ = "learning_improvements"
    __table_args__ = (
        Index("ix_learning_improvements_status", "status"),
        Index("ix_learning_improvements_aggregate", "aggregate_id"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    aggregate_id = Column(String(36), ForeignKey("learning_aggregates.id", ondelete="RESTRICT"), nullable=False)
    title = Column(String(180), nullable=False)
    hypothesis = Column(Text, nullable=False)
    status = Column(String(24), nullable=False, default="proposed", server_default="proposed")
    success_criteria = Column(JSON, nullable=False, default=dict)
    baseline_metrics = Column(JSON, nullable=False, default=dict)
    result_metrics = Column(JSON, nullable=False, default=dict)
    reviewer_id = Column(String(120), nullable=False)
    verification_note = Column(Text, nullable=True)
    verification_artifact_ref = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    verified_at = Column(DateTime(timezone=True), nullable=True)
    # Controlled-experiment fields (migration 20261208_01). The baseline is
    # hashed at creation and protected from later mutation by a database trigger.
    owner = Column(String(120), nullable=True)
    test_window_start = Column(DateTime(timezone=True), nullable=True)
    test_window_end = Column(DateTime(timezone=True), nullable=True)
    cohort = Column(JSON, nullable=False, default=dict)
    guardrails = Column(JSON, nullable=False, default=dict)
    stop_conditions = Column(JSON, nullable=False, default=dict)
    evaluation_plan = Column(JSON, nullable=False, default=dict)
    baseline_sha256 = Column(String(64), nullable=True)
    approved_by = Column(String(120), nullable=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)
    verification_evidence = Column(JSON, nullable=False, default=dict)
    evidence_binding_sha256 = Column(String(64), nullable=True)
    source_decision_id = Column(String(36), ForeignKey("learning_decisions.id", ondelete="SET NULL"), nullable=True, unique=True)


class LearningMaintenanceRun(Base):
    """Audit record for each unattended or one-shot retention/aggregation run. Counts only."""
    __tablename__ = "learning_maintenance_runs"
    __table_args__ = (
        Index("ix_learning_maintenance_runs_job_started", "job", "started_at"),
        CheckConstraint("status IN ('running','succeeded','failed','abandoned')", name="ck_learning_maintenance_run_status"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    job = Column(String(24), nullable=False)
    trigger = Column(String(24), nullable=False, default="scheduler")
    status = Column(String(16), nullable=False, default="running")
    started_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    finished_at = Column(DateTime(timezone=True), nullable=True)
    counts = Column(JSON, nullable=False, default=dict)
    error_type = Column(String(120), nullable=True)



class LearningReviewerCredential(Base):
    """Individually revocable, hashed credential for internal product-learning reviewers."""
    __tablename__ = "learning_reviewer_credentials"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_learning_reviewer_token_hash"),
        Index("ix_learning_reviewer_active", "reviewer_id", "revoked_at"),
        CheckConstraint("role IN ('admin','reviewer','read_only')", name="ck_learning_reviewer_role"),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    reviewer_id = Column(String(120), nullable=False)
    token_hash = Column(String(64), nullable=False)
    role = Column(String(24), nullable=False, default="reviewer", server_default="reviewer")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    last_used_at = Column(DateTime(timezone=True), nullable=True)


class LearningChangeExecution(Base):
    """Separately governed implementation and release authorization for a verified improvement."""
    __tablename__ = "learning_change_executions"
    __table_args__ = (
        UniqueConstraint("improvement_id", name="uq_learning_change_execution_improvement"),
        Index("ix_learning_change_execution_release_status", "release_status", "created_at"),
        CheckConstraint(
            "change_class IN ('retrieval','workflow','software','governance','observability')",
            name="ck_learning_change_execution_class",
        ),
        CheckConstraint(
            "release_status IN ('not_authorized','authorized','rollback_required','rolled_back')",
            name="ck_learning_change_execution_release_status",
        ),
        CheckConstraint(
            "rollback_status IN ('not_started','required','in_progress','verified')",
            name="ck_learning_change_execution_rollback_status",
        ),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    improvement_id = Column(String(36), ForeignKey("learning_improvements.id", ondelete="RESTRICT"), nullable=False)
    change_class = Column(String(32), nullable=False)
    root_cause_summary = Column(Text, nullable=False)
    affected_components = Column(JSON, nullable=False, default=list)
    implementation_spec = Column(Text, nullable=False)
    affected_quality_contracts = Column(JSON, nullable=False, default=list)
    required_test_nodes = Column(JSON, nullable=False, default=list)
    rollback_plan = Column(Text, nullable=False)
    implementation_commit_sha = Column(String(40), nullable=True)
    implementation_recorded_by = Column(String(120), nullable=True)
    implementation_recorded_at = Column(DateTime(timezone=True), nullable=True)
    release_status = Column(String(24), nullable=False, default="not_authorized", server_default="not_authorized")
    release_approved_by = Column(String(120), nullable=True)
    release_approved_at = Column(DateTime(timezone=True), nullable=True)
    rollback_status = Column(String(24), nullable=False, default="not_started", server_default="not_started")
    rollback_note = Column(Text, nullable=True)
    rollback_commit_sha = Column(String(40), nullable=True)
    rollback_evidence = Column(JSON, nullable=True)
    rollback_recorded_by = Column(String(120), nullable=True)
    rollback_recorded_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class LearningDecision(Base):
    """Prioritized, evidence-qualified product weakness; never a care-record assertion."""
    __tablename__ = "learning_decisions"
    __table_args__ = (
        UniqueConstraint("aggregate_id", name="uq_learning_decision_aggregate"),
        Index("ix_learning_decisions_priority", "status", "priority_score"),
        CheckConstraint(
            "status IN ('needs_review','accepted','deferred','rejected','proposal_created')",
            name="ck_learning_decision_status",
        ),
        CheckConstraint(
            "priority_band IN ('low','medium','high','critical')",
            name="ck_learning_decision_priority_band",
        ),
    )
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    aggregate_id = Column(String(36), ForeignKey("learning_aggregates.id", ondelete="RESTRICT"), nullable=False)
    workflow = Column(String(48), nullable=False)
    event_name = Column(String(64), nullable=False)
    weakness_type = Column(String(48), nullable=False)
    evidence_quality = Column(String(24), nullable=False)
    evidence_gaps = Column(JSON, nullable=False, default=list)
    priority_score = Column(Float, nullable=False)
    priority_band = Column(String(16), nullable=False)
    status = Column(String(24), nullable=False, default="needs_review", server_default="needs_review")
    decision_note = Column(Text, nullable=True)
    reviewer_id = Column(String(120), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    improvement_id = Column(String(36), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
