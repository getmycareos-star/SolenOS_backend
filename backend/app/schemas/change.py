from pydantic import BaseModel, Field
from datetime import datetime
from typing import Optional, List, Any, Union, Literal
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


class BaselineBase(BaseModel):
    person_id: str
    subject_type: str
    subject_id: str
    baseline_type: BaselineType = BaselineType.PERSONAL_HISTORICAL
    window_start: datetime
    window_end: datetime
    event_count: int = 0
    frequency_per_period: Optional[float] = None
    state_value: Optional[str] = None
    confidence: BaselineConfidence = BaselineConfidence.MODERATE
    is_stable: bool = True
    observation_density: Optional[float] = None
    coverage_status: str = "unknown"
    history_completeness: str = "unknown"
    analysis_version: str = "legacy-unversioned"
    documentation_bias_flag: bool = False
    evidence_ids: Optional[List[str]] = None


class BaselineCreate(BaselineBase):
    pass


class Baseline(BaselineBase):
    id: str
    created_at: datetime
    updated_at: Optional[datetime] = None
    superseded_by_baseline_id: Optional[str] = None
    is_active: bool = True

    class Config:
        from_attributes = True


class ChangeBase(BaseModel):
    person_id: str
    subject_type: str
    subject_id: str
    change_type: ChangeType
    change_direction: ChangeDirection = ChangeDirection.UNKNOWN
    previous_state: Optional[str] = None
    current_state: Optional[str] = None
    magnitude: Optional[float] = None
    previous_count: Optional[int] = None
    current_count: Optional[int] = None
    baseline_id: Optional[str] = None
    comparison_window_start: Optional[datetime] = None
    comparison_window_end: Optional[datetime] = None
    persistence_days: Optional[int] = None
    is_persistent: Optional[bool] = None
    related_observation_count: Optional[int] = Field(default=None, ge=0)
    first_observed_at: Optional[datetime] = None
    last_observed_at: Optional[datetime] = None
    reported_timing: Optional[Literal["sudden", "gradual", "intermittent", "recurring", "persistent", "unknown"]] = None
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    baseline_coverage_status: Optional[str] = None
    current_coverage_status: Optional[str] = None
    baseline_coverage_fraction: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    current_coverage_fraction: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    evidence_ids: List[str]
    explanation: Optional[str] = None
    time_provenance: Optional[str] = None
    significance_assessment_id: Optional[str] = None
    significance_verdict: Optional[SignificanceVerdict] = None
    attention_candidate: bool = False
    follow_up_candidate: bool = False
    confirmation_status: str = "detected"


class ChangeCreate(ChangeBase):
    pass


class Change(ChangeBase):
    id: str
    created_at: datetime
    updated_at: Optional[datetime] = None
    superseded_by_change_id: Optional[str] = None
    is_active: bool = True

    class Config:
        from_attributes = True


class PatternBase(BaseModel):
    person_id: str
    subject_type: str
    subject_id: str
    pattern_type: PatternType
    pattern_strength: PatternStrength = PatternStrength.EMERGING
    event_ids: List[str]
    change_ids: Optional[List[str]] = None
    temporal_start: datetime
    temporal_end: datetime
    frequency: Optional[float] = None
    rate_per_period: Optional[float] = None
    direction: Optional[ChangeDirection] = None
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    evidence_count: int = 0
    alternative_interpretations: Optional[List[Union[str, dict[str, Any]]]] = None
    pattern_metrics: Optional[dict[str, Any]] = None


class PatternCreate(PatternBase):
    pass


class Pattern(PatternBase):
    id: str
    created_at: datetime
    updated_at: Optional[datetime] = None
    superseded_by_pattern_id: Optional[str] = None
    is_active: bool = True

    class Config:
        from_attributes = True


class SituationBase(BaseModel):
    person_id: str
    situation_type: SituationType = SituationType.UNKNOWN
    state: SituationState = SituationState.ACTIVE
    title: str
    description: Optional[str] = None
    signal_ids: List[str]
    signal_types: List[str]
    temporal_start: datetime
    temporal_end: datetime
    pattern_ids: Optional[List[str]] = None
    change_ids: Optional[List[str]] = None
    significance_assessment_id: Optional[str] = None
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    alternative_interpretations: Optional[List[dict[str, Any]]] = None
    context: Optional[dict[str, Any]] = None
    attention_candidate: bool = False
    follow_up_candidate: bool = False
    explanation: Optional[str] = None


class SituationCreate(SituationBase):
    pass


class Situation(SituationBase):
    id: str
    created_at: datetime
    updated_at: Optional[datetime] = None
    superseded_by_situation_id: Optional[str] = None
    is_active: bool = True

    class Config:
        from_attributes = True


class SituationResponse(BaseModel):
    ok: bool
    situation_id: str
    person_id: str
    title: str
    description: Optional[str] = None
    situation_type: SituationType
    state: SituationState
    confidence: Optional[float] = None
    explanation: Optional[str] = None
    signals: List[dict[str, Any]]
    patterns: Optional[List[dict[str, Any]]] = None
    changes: Optional[List[dict[str, Any]]] = None
    alternative_interpretations: Optional[List[dict[str, Any]]] = None
    attention_candidate: bool = False
    follow_up_candidate: bool = False
    context: Optional[dict[str, Any]] = None
    temporal_start: datetime
    temporal_end: datetime

class SituationStateTransitionRequest(BaseModel):
    state: SituationState
    reason: str = Field(min_length=1, max_length=1200)
    evidence_ids: List[str] = Field(min_length=1, max_length=50)


class SituationStateTransitionResponse(BaseModel):
    situation: Situation
    previous_state: SituationState
    new_state: SituationState
    actor_caregiver_id: str
    reason: str
    evidence_ids: List[str]
    recorded_at: datetime

class SituationSourceRecord(BaseModel):
    id: str
    source_type: str
    title: str
    excerpt: Optional[str] = None
    occurred_at: Optional[datetime] = None
    recorded_at: Optional[datetime] = None
    source_label: Optional[str] = None
    status: Optional[str] = None
    evidence_ids: List[str] = Field(default_factory=list)
    epistemic_status: Optional[str] = None
    negated: Optional[bool] = None
    hedge_marker: Optional[str] = None
    ambiguity_note: Optional[str] = None


class SituationDetailResponse(BaseModel):
    situation: Situation
    source_records: List[SituationSourceRecord] = Field(default_factory=list)
    state_history: List[dict[str, Any]] = Field(default_factory=list)

class ChangeEvidenceResponse(BaseModel):
    id: str
    event_type: str
    status: str
    occurred_at: Optional[datetime] = None
    occurred_at_timezone: Optional[str] = None
    recorded_at: Optional[datetime] = None
    title: str
    description: Optional[str] = None
    time_provenance: Optional[str] = None
    location_provenance: Optional[str] = None

    class Config:
        from_attributes = True


class ChangeAssertionEvidenceResponse(BaseModel):
    id: str
    subject_type: str
    subject_id: str
    field: str
    assertion_kind: str
    asserted_value: str
    epistemic_state: str = "reported"
    source_event_id: Optional[str] = None
    source_label: str
    source_text: Optional[str] = None
    assertion_status: str
    observed_at: Optional[datetime] = None
    recorded_at: datetime
    evidence_ids: List[str] = Field(default_factory=list)

    class Config:
        from_attributes = True


class ChangeObservationEvidenceResponse(BaseModel):
    id: str
    evidence_id: str
    observation_kind: str
    epistemic_status: str
    subject_label: str
    attribute: str
    value_text: Optional[str] = None
    normalized_value: Optional[str] = None
    units: Optional[str] = None
    observed_at: Optional[datetime] = None
    occurred_at: Optional[datetime] = None
    reported_at: Optional[datetime] = None
    recorded_at: Optional[datetime] = None
    observer_label: Optional[str] = None
    observation_method: Optional[str] = None
    source_passage: str
    negated: Optional[bool] = None
    hedge_marker: Optional[str] = None
    ambiguity_note: Optional[str] = None

    class Config:
        from_attributes = True


class ChangeConfirmationHistoryItem(BaseModel):
    id: str
    previous_status: str
    new_status: str
    actor_caregiver_id: str
    reason: Optional[str] = None
    corrected_interpretation: Optional[str] = None
    evidence_ids: List[str]
    created_at: datetime

    class Config:
        from_attributes = True


class ChangeSourceEvidenceResponse(BaseModel):
    id: str
    type: str
    evidence_kind: Optional[str] = None
    epistemic_status: Optional[str] = None
    source_text: Optional[str] = None
    occurred_at: Optional[datetime] = None
    uploaded_at: Optional[datetime] = None
    ingested_at: Optional[datetime] = None
    reported_at: Optional[datetime] = None
    collection_method: Optional[str] = None
    origin_channel: Optional[str] = None
    reported_by_label: Optional[str] = None
    original_author: Optional[str] = None

    class Config:
        from_attributes = True


class ChangeDetailResponse(BaseModel):
    change: Change
    evidence: List[ChangeEvidenceResponse]
    assertions: List[ChangeAssertionEvidenceResponse] = Field(default_factory=list)
    observations: List[ChangeObservationEvidenceResponse] = Field(default_factory=list)
    source_evidence: List[ChangeSourceEvidenceResponse] = Field(default_factory=list)
    confirmation_history: List[ChangeConfirmationHistoryItem] = Field(default_factory=list)
    significance_assessment: Optional[dict[str, Any]] = None

class ChangeConfirmationRequest(BaseModel):
    status: str
    reason: Optional[str] = Field(default=None, max_length=2000)
    corrected_interpretation: Optional[str] = Field(default=None, min_length=3, max_length=3000)
    evidence_ids: List[str] = Field(default_factory=list, max_length=50)


class ChangeConfirmationTransitionResponse(BaseModel):
    change: Change
    transition_id: str
    previous_status: str
    new_status: str
    actor_caregiver_id: str
    created_at: datetime

