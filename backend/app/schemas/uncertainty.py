from pydantic import BaseModel, Field
from datetime import datetime
from typing import Optional, List, Any, Dict, Literal
from app.core.uncertainty_enums import (
    EpistemicState,
    GapReason,
    Priority,
    GapLifecycleStatus,
    ResolutionMechanism,
)


class InformationGapBase(BaseModel):
    person_id: str
    subject_type: str
    subject_id: str
    field: str
    epistemic_state: EpistemicState = EpistemicState.UNKNOWN
    gap_reason: GapReason = GapReason.ABSENT
    priority: Priority = Priority.INFORMATIONAL
    lifecycle_status: GapLifecycleStatus = GapLifecycleStatus.OPEN
    description: Optional[str] = None
    expected_by: Optional[datetime] = None
    resolution_mechanism: Optional[ResolutionMechanism] = None
    resolution_date: Optional[datetime] = None
    resolution_notes: Optional[str] = None
    evidence_ids: Optional[List[str]] = None
    context: Optional[List[Dict[str, Any]]] = None
    created_by_caregiver_id: Optional[str] = None
    updated_by_caregiver_id: Optional[str] = None


class InformationGapCreate(InformationGapBase):
    pass


class InformationGapUpdate(BaseModel):
    lifecycle_status: Optional[GapLifecycleStatus] = None
    priority: Optional[Priority] = None
    resolution_mechanism: Optional[ResolutionMechanism] = None
    resolution_date: Optional[datetime] = None
    resolution_notes: Optional[str] = None
    evidence_ids: Optional[List[str]] = None
    context: Optional[List[Dict[str, Any]]] = None
    updated_by_caregiver_id: Optional[str] = None


class InformationGap(InformationGapBase):
    id: str
    created_at: datetime
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class OpenQuestionBase(BaseModel):
    person_id: str
    question: str
    subject_type: str
    subject_id: str
    claim_id: Optional[str] = None
    intended_answerer_role: Optional[str] = None
    intended_answerer_label: Optional[str] = None
    necessity: str = "not_assessed"
    necessity_rationale: Optional[str] = None
    status: str = "open"
    priority: Priority = Priority.INFORMATIONAL
    evidence_ids: Optional[List[str]] = None
    context: Optional[List[Dict[str, Any]]] = None
    answer: Optional[str] = None
    answer_provenance: Optional[str] = None
    closed_reason: Optional[str] = None
    created_by_caregiver_id: Optional[str] = None


class OpenQuestionCreate(OpenQuestionBase):
    pass


class OpenQuestionUpdate(BaseModel):
    status: Optional[str] = None
    priority: Optional[Priority] = None
    necessity: Optional[Literal["necessary", "optional", "not_assessed"]] = None
    necessity_rationale: Optional[str] = Field(default=None, max_length=4000)
    answer: Optional[str] = None
    answer_provenance: Optional[str] = None
    closed_reason: Optional[str] = None
    evidence_ids: Optional[List[str]] = None
    context: Optional[List[Dict[str, Any]]] = None


class OpenQuestion(OpenQuestionBase):
    id: str
    asked_at: datetime
    answered_at: Optional[datetime] = None
    answered_by_caregiver_id: Optional[str] = None
    closed_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class OpenQuestionReviewCreate(BaseModel):
    decision: Literal["accepted", "rejected", "needs_clarification"]
    understanding_confirmed: bool = False
    rationale: Optional[str] = Field(default=None, max_length=4000)
    review_after_days: Optional[int] = Field(default=None, ge=1, le=3650)


class OpenQuestionReviewResponse(BaseModel):
    id: str
    question_id: str
    person_id: str
    answer_event_id: str
    answer_version: int
    decision: str
    rationale: str
    reviewer_caregiver_id: str
    claim_assessment_id: Optional[str] = None
    resulting_claim_id: Optional[str] = None
    created_at: datetime
    care_continuity_execution: Optional[Dict[str, Any]] = None

    class Config:
        from_attributes = True


class ContradictionBase(BaseModel):
    person_id: str
    subject_type: str
    subject_id: str
    field: str
    description: str
    event_id: Optional[str] = None
    context_key: Optional[str] = Field(None, max_length=160)
    effective_from: Optional[datetime] = None
    effective_to: Optional[datetime] = None
    matching_candidate_ids: Optional[List[str]] = None
    resolution_status: str = "unresolved"
    resolution_notes: Optional[str] = None
    resolution_scope: Optional[str] = None
    unresolved_remainder: Optional[str] = None
    resolved_by_caregiver_id: Optional[str] = None
    evidence_ids: Optional[List[str]] = None


class ContradictionCreate(ContradictionBase):
    pass


class ContradictionUpdate(BaseModel):
    resolution_status: Optional[str] = None
    resolution_notes: Optional[str] = None
    resolution_scope: Optional[str] = Field(None, min_length=1, max_length=4000)
    unresolved_remainder: Optional[str] = Field(None, min_length=1, max_length=4000)
    resolved_by_caregiver_id: Optional[str] = None
    evidence_ids: Optional[List[str]] = None


class Contradiction(ContradictionBase):
    id: str
    matching_candidate_ids: List[str] = Field(default_factory=list)
    # Persisted source assertions that explain the disagreement; used only for display.
    source_assertion_ids: Optional[List[str]] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    resolved_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class UncertaintyAssessmentBase(BaseModel):
    person_id: str
    subject_type: str
    subject_id: str
    field: str
    epistemic_state: EpistemicState
    confidence: Optional[float] = Field(None, ge=0.0, le=1.0)
    known_value: Optional[str] = None
    gap_reason: Optional[GapReason] = None
    context: Optional[List[Dict[str, Any]]] = None
    evidence_ids: Optional[List[str]] = None
    temporal_precision: Optional[str] = None
    superseded_by_assessment_id: Optional[str] = None
    is_active: bool = True


class UncertaintyAssessmentCreate(UncertaintyAssessmentBase):
    pass


class UncertaintyAssessmentUpdate(BaseModel):
    epistemic_state: Optional[EpistemicState] = None
    confidence: Optional[float] = Field(None, ge=0.0, le=1.0)
    known_value: Optional[str] = None
    gap_reason: Optional[GapReason] = None
    context: Optional[List[Dict[str, Any]]] = None
    evidence_ids: Optional[List[str]] = None
    temporal_precision: Optional[str] = None
    superseded_by_assessment_id: Optional[str] = None
    is_active: Optional[bool] = None


class UncertaintyAssessment(UncertaintyAssessmentBase):
    id: str
    assessed_at: datetime

    class Config:
        from_attributes = True


class EpistemicView(BaseModel):
    subject_type: str
    subject_id: str
    field: str
    epistemic_state: EpistemicState
    confidence: Optional[float] = None
    known_value: Optional[str] = None
    gap_reason: Optional[GapReason] = None
    context: Optional[List[Dict[str, Any]]] = None
    evidence_ids: Optional[List[str]] = None
    temporal_precision: Optional[str] = None
    contradictions: Optional[List[Dict[str, Any]]] = None
    open_questions: Optional[List[Dict[str, Any]]] = None
    gaps: Optional[List[Dict[str, Any]]] = None


class SubjectUncertaintySummary(BaseModel):
    person_id: str
    subject_type: str
    subject_id: str
    total_fields: int
    known_count: int
    partially_known_count: int
    ambiguous_count: int
    conflicting_count: int
    unknown_count: int
    not_documented_count: int
    not_assessed_count: int
    stale_count: int
    historical_count: int
    open_gaps_count: int
    open_questions_count: int
    contradictions_count: int


class UncertaintyAnalysisRequest(BaseModel):
    """Actual claim and evidence metadata retrieved by the calling workflow."""
    person_id: str
    subject_type: str
    subject_id: str
    field: str
    claim: str = Field(..., min_length=1, max_length=12000)
    task: str = Field(..., min_length=1, max_length=80)
    evidence_ids: List[str] = Field(default_factory=list)
    # Explicit baseline IDs let change assessment distinguish a comparison
    # baseline from a current observation; ordering alone is not a baseline.
    baseline_evidence_ids: List[str] = Field(default_factory=list)
    required_fields: List[str] = Field(default_factory=list)
    conflict_ids: List[str] = Field(default_factory=list)
    # Explicit candidates are persisted with their evidence references and
    # remain unresolved unless the analyzer can validate their supplied links.
    assumptions: List[Dict[str, Any]] = Field(default_factory=list)
    alternatives: List[Dict[str, Any]] = Field(default_factory=list)


class UncertaintyAnalysisResponse(BaseModel):
    assessment_id: str
    person_id: str
    subject_type: str
    subject_id: str
    field: str
    analysis: Dict[str, Any]


class ClaimDependencyCreate(BaseModel):
    """Append-only directed relationship between two source-attributed claims."""
    person_id: str
    claim_id: str = Field(..., min_length=1, max_length=128)
    depends_on_claim_id: str = Field(..., min_length=1, max_length=128)
    dependency_type: str = Field(..., min_length=1, max_length=32)
    rationale: str = Field(..., min_length=1, max_length=4000)


class ClaimDependency(BaseModel):
    id: str
    person_id: str
    claim_id: str
    depends_on_claim_id: str
    dependency_type: str
    rationale: str
    created_by_caregiver_id: str
    created_at: datetime

    class Config:
        from_attributes = True
