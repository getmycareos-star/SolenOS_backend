from sqlalchemy import Column, String, DateTime, Text, Boolean, Float, ForeignKey, Enum as SQLEnum, Integer, Index, text
from sqlalchemy.sql import func
import uuid
from app.core.database import Base
from app.core.types import JSONList
from app.core.change_enums import (
    ChangeType,
    ChangeDirection,
    PatternType,
    PatternStrength,
    SituationState,
    SituationType,
    BaselineType,
    BaselineConfidence,
    SignificanceVerdict,
)


class Baseline(Base):
    __tablename__ = "baselines"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    subject_type = Column(String, nullable=False)
    subject_id = Column(String, nullable=False)
    baseline_type = Column(SQLEnum(BaselineType), nullable=False, default=BaselineType.PERSONAL_HISTORICAL)
    window_start = Column(DateTime(timezone=True), nullable=False)
    window_end = Column(DateTime(timezone=True), nullable=False)
    event_count = Column(Integer, nullable=False, default=0)
    frequency_per_period = Column(Float, nullable=True)
    state_value = Column(Text, nullable=True)
    confidence = Column(SQLEnum(BaselineConfidence), nullable=False, default=BaselineConfidence.MODERATE)
    is_stable = Column(Boolean, nullable=False, default=True)
    observation_density = Column(Float, nullable=True)
    # Baseline provenance is explicit: legacy rows are not assigned a guessed
    # algorithm version or a coverage status based on event counts alone.
    coverage_status = Column(String(16), nullable=False, default="unknown", server_default="unknown")
    history_completeness = Column(String(16), nullable=False, default="unknown", server_default="unknown")
    analysis_version = Column(String(64), nullable=False, default="legacy-unversioned", server_default="legacy-unversioned")
    documentation_bias_flag = Column(Boolean, nullable=False, default=False)
    evidence_ids = Column(JSONList, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    superseded_by_baseline_id = Column(String, ForeignKey("baselines.id"), nullable=True)
    is_active = Column(Boolean, default=True)


class Change(Base):
    __tablename__ = "changes"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    subject_type = Column(String, nullable=False)
    subject_id = Column(String, nullable=False)
    change_type = Column(SQLEnum(ChangeType), nullable=False)
    change_direction = Column(SQLEnum(ChangeDirection), nullable=False, default=ChangeDirection.UNKNOWN)
    previous_state = Column(Text, nullable=True)
    current_state = Column(Text, nullable=True)
    magnitude = Column(Float, nullable=True)
    previous_count = Column(Integer, nullable=True)
    current_count = Column(Integer, nullable=True)
    baseline_id = Column(String, ForeignKey("baselines.id"), nullable=True)
    comparison_window_start = Column(DateTime(timezone=True), nullable=True)
    comparison_window_end = Column(DateTime(timezone=True), nullable=True)
    persistence_days = Column(Integer, nullable=True)
    is_persistent = Column(Boolean, nullable=True)
    # Temporal facts are persisted separately from prose. These dates describe
    # eligible source observations, not the unobserved onset or continuous duration.
    related_observation_count = Column(Integer, nullable=True)
    first_observed_at = Column(DateTime(timezone=True), nullable=True)
    last_observed_at = Column(DateTime(timezone=True), nullable=True)
    # Only populated when a source explicitly reports timing; never inferred from
    # sparse report spacing or a single recorded event.
    reported_timing = Column(String(24), nullable=True)
    confidence = Column(Float, nullable=True, default=None)
    # Explicit coverage provenance is persisted independently of explanatory prose.
    baseline_coverage_status = Column(String(16), nullable=True)
    current_coverage_status = Column(String(16), nullable=True)
    baseline_coverage_fraction = Column(Float, nullable=True)
    current_coverage_fraction = Column(Float, nullable=True)
    evidence_ids = Column(JSONList, nullable=False)
    source_snapshot_fingerprint = Column(String(64), nullable=True)
    explanation = Column(Text, nullable=True)
    time_provenance = Column(String, nullable=True)
    significance_assessment_id = Column(String, ForeignKey("significance_assessments.id"), nullable=True, index=True)
    significance_verdict = Column(SQLEnum(SignificanceVerdict), nullable=True)
    attention_candidate = Column(Boolean, nullable=True, default=False)
    follow_up_candidate = Column(Boolean, nullable=True, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    superseded_by_change_id = Column(String, ForeignKey("changes.id"), nullable=True)
    confirmation_status = Column(String(32), nullable=False, default="detected", server_default="detected", index=True)
    is_active = Column(Boolean, default=True)


class Pattern(Base):
    __tablename__ = "patterns"
    __table_args__ = (
        Index(
            "uq_patterns_one_active_per_subject",
            "person_id",
            "subject_type",
            "subject_id",
            "pattern_type",
            unique=True,
            postgresql_where=text("is_active IS TRUE"),
            sqlite_where=text("is_active IS TRUE"),
        ),
    )
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    subject_type = Column(String, nullable=False)
    subject_id = Column(String, nullable=False)
    pattern_type = Column(SQLEnum(PatternType), nullable=False)
    pattern_strength = Column(SQLEnum(PatternStrength), nullable=False, default=PatternStrength.EMERGING)
    event_ids = Column(JSONList, nullable=False)
    change_ids = Column(JSONList, nullable=True)
    temporal_start = Column(DateTime(timezone=True), nullable=False)
    temporal_end = Column(DateTime(timezone=True), nullable=False)
    frequency = Column(Float, nullable=True)
    rate_per_period = Column(Float, nullable=True)
    direction = Column(SQLEnum(ChangeDirection), nullable=True)
    confidence = Column(Float, nullable=True, default=None)
    evidence_count = Column(Integer, nullable=False, default=0)
    alternative_interpretations = Column(JSONList, nullable=True)
    # Descriptive, reproducible metrics derived from distinct source-event timestamps.
    pattern_metrics = Column(JSONList, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    superseded_by_pattern_id = Column(String, ForeignKey("patterns.id"), nullable=True)
    is_active = Column(Boolean, default=True)


class Situation(Base):
    __tablename__ = "situations"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    person_id = Column(String, ForeignKey("persons.id"), nullable=False, index=True)
    situation_type = Column(SQLEnum(SituationType), nullable=False, default=SituationType.UNKNOWN)
    state = Column(SQLEnum(SituationState), nullable=False, default=SituationState.ACTIVE)
    title = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    signal_ids = Column(JSONList, nullable=False)
    signal_types = Column(JSONList, nullable=False)
    temporal_start = Column(DateTime(timezone=True), nullable=False)
    temporal_end = Column(DateTime(timezone=True), nullable=False)
    pattern_ids = Column(JSONList, nullable=True)
    change_ids = Column(JSONList, nullable=True)
    significance_assessment_id = Column(String, ForeignKey("significance_assessments.id"), nullable=True, index=True)
    confidence = Column(Float, nullable=True, default=None)
    alternative_interpretations = Column(JSONList, nullable=True)
    context = Column(JSONList, nullable=True)
    attention_candidate = Column(Boolean, nullable=True, default=False)
    follow_up_candidate = Column(Boolean, nullable=True, default=False)
    explanation = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    superseded_by_situation_id = Column(String, ForeignKey("situations.id"), nullable=True)
    is_active = Column(Boolean, default=True)

class ChangeConfirmationEvent(Base):
    __tablename__ = "change_confirmation_events"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    change_id = Column(String, ForeignKey("changes.id", ondelete="CASCADE"), nullable=False, index=True)
    person_id = Column(String, ForeignKey("persons.id", ondelete="CASCADE"), nullable=False, index=True)
    actor_caregiver_id = Column(String, ForeignKey("caregivers.id"), nullable=False, index=True)
    previous_status = Column(String, nullable=False)
    new_status = Column(String, nullable=False)
    reason = Column(Text, nullable=True)
    corrected_interpretation = Column(Text, nullable=True)
    evidence_ids = Column(JSONList, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

