from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, model_validator


class CareAssertionCreate(BaseModel):
    person_id: str
    subject_type: str = Field(min_length=1, max_length=80)
    subject_id: str = Field(min_length=1, max_length=160)
    field: str = Field(min_length=1, max_length=120)
    assertion_kind: str = Field(default="current_state", min_length=1, max_length=80)
    epistemic_state: Literal["reported", "observed", "verified", "inferred", "uncertain", "conflicting", "missing"] = "reported"
    asserted_value: str = Field(min_length=1, max_length=4000)
    source_event_id: Optional[str] = None
    source_observation_id: Optional[str] = None
    source_label: str = Field(min_length=1, max_length=160)
    source_text: Optional[str] = Field(default=None, max_length=12000)
    evidence_ids: List[str] = Field(default_factory=list, max_length=100)
    observed_at: Optional[datetime] = None
    review_after_days: Optional[int] = Field(default=None, ge=1, le=3650)
    created_by_caregiver_id: Optional[str] = None
    updated_by_caregiver_id: Optional[str] = None
    source_conversation_id: Optional[str] = None
    source_message_id: Optional[str] = None
    source_proposal_id: Optional[str] = None
    event_time_text: Optional[str] = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_assertion_epistemic_state(self):
        if self.epistemic_state in {"conflicting", "missing"}:
            raise ValueError("conflicting and missing are derived record states, not directly creatable assertions")
        if not (
            self.source_event_id
            or self.source_proposal_id
            or self.source_message_id
            or self.source_observation_id
            or self.evidence_ids
            or (self.source_text or "").strip()
        ):
            raise ValueError(
                "Every care assertion must retain a source event, proposal, message, evidence record, or source text"
            )
        if self.epistemic_state == "observed":
            if self.observed_at is None:
                raise ValueError("observed_at is required for an observed assertion")
            if not (self.source_text or "").strip() and not self.evidence_ids:
                raise ValueError("source_text or evidence_ids is required for an observed assertion")
        return self


class CareAssertionResponse(BaseModel):
    id: str
    person_id: str
    subject_type: str
    subject_id: str
    field: str
    assertion_kind: str = Field(default="current_state", min_length=1, max_length=80)
    epistemic_state: Literal["reported", "observed", "verified", "inferred", "uncertain", "conflicting", "missing"] = "reported"
    asserted_value: str
    source_event_id: Optional[str] = None
    source_label: str
    source_text: Optional[str] = None
    source_context: Dict[str, Any] = Field(default_factory=dict)
    evidence_ids: List[str] = Field(default_factory=list)
    assertion_status: str
    observed_at: Optional[datetime] = None
    review_after_days: Optional[int] = None
    created_by_caregiver_id: Optional[str] = None
    updated_by_caregiver_id: Optional[str] = None
    recorded_at: datetime

    class Config:
        from_attributes = True


class CareStateRevisionResponse(BaseModel):
    id: str
    person_id: str
    target_type: str
    target_id: str
    revision_number: int
    change_kind: str
    before_state: Optional[Dict[str, Any]] = None
    after_state: Optional[Dict[str, Any]] = None
    evidence_ids: List[str] = Field(default_factory=list)
    changed_by_caregiver_id: Optional[str] = None
    changed_at: datetime


class FreshnessResponse(BaseModel):
    assertion_id: str
    field: str
    status: Literal["within_review_window", "needs_confirmation", "historical", "time_bound_observation"]
    age_days: Optional[int]
    review_after_days: Optional[int] = None
    assertion_status: str
    explanation: str


class NextQuestionResponse(BaseModel):
    question: str
    subject_type: str
    subject_id: str
    priority: Literal["critical", "high", "medium", "low", "informational"]
    reason: str
    evidence_ids: List[str] = Field(default_factory=list)
    source_kind: str
    source_id: str
    source_ids: List[str] = Field(default_factory=list)
    persisted_question_id: Optional[str] = None


class CareActionOutcomeCreate(BaseModel):
    person_id: str
    action_id: str = Field(min_length=1, max_length=200)
    action_type: str = Field(min_length=1, max_length=100)
    outcome_status: Literal["useful", "completed", "corrected", "unresolved", "not_useful", "not_done"]
    notes: Optional[str] = Field(default=None, max_length=8000)
    correction_text: Optional[str] = Field(default=None, max_length=8000)
    evidence_ids: List[str] = Field(default_factory=list, max_length=100)
    created_by_caregiver_id: Optional[str] = None

    @model_validator(mode="after")
    def correction_required_for_corrected(self):
        if self.outcome_status == "corrected" and not (self.correction_text or "").strip():
            raise ValueError("correction_text is required when outcome_status is corrected")
        return self


class CareActionOutcomeResponse(BaseModel):
    id: str
    person_id: str
    action_id: str
    action_type: str
    outcome_status: str
    notes: Optional[str] = None
    correction_text: Optional[str] = None
    evidence_ids: List[str] = Field(default_factory=list)
    created_by_caregiver_id: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


class CareAssertionStatusUpdate(BaseModel):
    person_id: str
    assertion_status: Literal["reported", "review_required", "accepted", "rejected", "superseded", "retracted", "withdrawn"]
    updated_by_caregiver_id: Optional[str] = None
    review_after_days: Optional[int] = Field(default=None, ge=1, le=3650)



class ContradictionResolutionRequest(BaseModel):
    person_id: str
    resolution_status: Literal["resolved", "qualified", "superseded"]
    resolution_notes: str = Field(min_length=3, max_length=4000)
    resolved_by_caregiver_id: Optional[str] = None


class EvidenceClaimLinkInput(BaseModel):
    evidence_id: str = Field(min_length=1, max_length=160)
    relationship: Literal["supports", "partial_support", "scope_limited", "contradicts", "neutral"] 
    source_passage: Optional[str] = Field(default=None, max_length=12000)
    source_span_start: Optional[int] = Field(default=None, ge=0, le=1000000)
    source_span_end: Optional[int] = Field(default=None, ge=1, le=1000000)
    scope_note: Optional[str] = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def passage_required_for_substantive_link(self):
        if self.relationship in {"supports", "partial_support", "scope_limited", "contradicts"}:
            if not (self.source_passage or "").strip():
                raise ValueError("source_passage is required for support, contradiction, and scope-limited links")
        if (self.source_span_start is None) != (self.source_span_end is None):
            raise ValueError("source_span_start and source_span_end must be supplied together")
        if self.source_span_start is not None and not (self.source_passage or "").strip():
            raise ValueError("source_passage is required when source span coordinates are supplied")
        if (
            self.source_span_start is not None
            and self.source_span_end is not None
            and self.source_span_end <= self.source_span_start
        ):
            raise ValueError("source_span_end must be greater than source_span_start")
        return self


class EvidenceClaimAssessmentCreate(BaseModel):
    status: Literal[
        "supported", "partially_supported", "contradicted", "unverified",
        "uncertain", "conflicting", "missing_evidence", "stale",
        "superseded", "withdrawn",
    ]
    rationale: str = Field(min_length=3, max_length=4000)
    policy_version: Literal["claim-assessment-v1"]
    evidence_links: List[EvidenceClaimLinkInput] = Field(default_factory=list, max_length=100)
    superseded_by_claim_id: Optional[str] = Field(default=None, min_length=1, max_length=160)

    @model_validator(mode="after")
    def supersession_target_required(self):
        if self.status == "superseded" and not self.superseded_by_claim_id:
            raise ValueError("superseded_by_claim_id is required when status is superseded")
        if self.status != "superseded" and self.superseded_by_claim_id is not None:
            raise ValueError("superseded_by_claim_id is only valid when status is superseded")
        return self


class EvidenceClaimAssessmentResponse(BaseModel):
    id: str
    person_id: str
    claim_id: str
    claim_version: int
    status: str
    rationale: str
    policy_version: str
    evidence_links: List[Dict[str, Any]]
    dependency_snapshot: Dict[str, Any] = Field(default_factory=dict)
    reviewed_by_caregiver_id: str
    supersedes_assessment_id: Optional[str] = None
    superseded_by_claim_id: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True
