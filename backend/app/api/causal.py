from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from typing import List, Optional
from datetime import datetime, timedelta
from app.core.database import get_db
from app.api.care_delta import _scoped_identity
from app.models.causal import CausalHypothesis as CausalHypothesisModel, AlternativeExplanation as AlternativeExplanationModel
from app.core.causal_enums import (
    CausalRelationshipStatus,
    EvidenceStrength,
    EvidenceRole,
)
from app.schemas.causal import (
    CausalHypothesis,
    CausalHypothesisCreate,
    CausalHypothesisUpdate,
    CausalEvidence,
    CausalEvidenceCreate,
    AlternativeExplanation,
    AlternativeExplanationCreate,
    AlternativeExplanationUpdate,
    Confounder,
    ConfounderCreate,
    CausalAnalysisResult,
    TemporalAssociation,
)
from app.services.causal_reasoning import CausalReasoningEngine
from app.services.caregiver_permissions import require_caregiver_permission

router = APIRouter(prefix="/causal", tags=["causal"])


def get_engine(request: Request, db: Session = Depends(get_db)) -> CausalReasoningEngine:
    # Causal records contain sensitive longitudinal care information. Resolve
    # scope exclusively from the server-issued bearer session, never request IDs.
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(
        db, person_id, caregiver_id, "view_lcr",
        request_id=getattr(request.state, "request_id", None),
    )
    engine = CausalReasoningEngine(db)
    engine._scoped_person_id = str(person_id)
    engine._scoped_caregiver_id = str(caregiver_id)
    engine._scal_request_id = getattr(request.state, "request_id", None)
    return engine


def _require_causal_permission(engine: CausalReasoningEngine, permission: str) -> None:
    require_caregiver_permission(
        engine.db,
        str(engine._scoped_person_id),
        str(engine._scoped_caregiver_id),
        permission,
        request_id=getattr(engine, "_scal_request_id", None),
    )


def _require_person_scope(engine: CausalReasoningEngine, person_id: str) -> str:
    scoped_person_id = getattr(engine, "_scoped_person_id", None)
    if not scoped_person_id:
        raise HTTPException(status_code=401, detail="A valid care-record session is required")
    if str(person_id) != str(scoped_person_id):
        raise HTTPException(status_code=403, detail="This session is not authorised for that care record")
    return str(scoped_person_id)


def _require_hypothesis(engine: CausalReasoningEngine, hypothesis_id: str):
    person_id = _require_person_scope(engine, getattr(engine, "_scoped_person_id", ""))
    item = engine.db.query(CausalHypothesisModel).filter(
        CausalHypothesisModel.id == str(hypothesis_id),
        CausalHypothesisModel.person_id == person_id,
    ).first()
    if item is None:
        raise HTTPException(status_code=404, detail="Causal hypothesis not found")
    return item


def _require_explanation(engine: CausalReasoningEngine, explanation_id: str):
    person_id = _require_person_scope(engine, getattr(engine, "_scoped_person_id", ""))
    item = engine.db.query(AlternativeExplanationModel).filter(
        AlternativeExplanationModel.id == str(explanation_id),
        AlternativeExplanationModel.person_id == person_id,
    ).first()
    if item is None:
        raise HTTPException(status_code=404, detail="Alternative explanation not found")
    return item


@router.post("/hypotheses", response_model=CausalHypothesis)
def create_hypothesis(
    hypothesis: CausalHypothesisCreate, engine: CausalReasoningEngine = Depends(get_engine)
):
    _require_causal_permission(engine, "add_evidence")
    person_id = _require_person_scope(engine, hypothesis.person_id)
    payload = hypothesis.model_copy(update={"person_id": person_id, "created_by_caregiver_id": engine._scoped_caregiver_id})
    return engine.create_hypothesis(payload)


@router.get("/hypotheses/{person_id}", response_model=List[CausalHypothesis])
def list_hypotheses(
    person_id: str,
    status: Optional[CausalRelationshipStatus] = None,
    is_active: bool = True,
    engine: CausalReasoningEngine = Depends(get_engine),
):
    _require_person_scope(engine, person_id)
    return engine.list_hypotheses(person_id, status, is_active)


@router.get("/hypotheses/item/{hypothesis_id}", response_model=CausalHypothesis)
def get_hypothesis(
    hypothesis_id: str, engine: CausalReasoningEngine = Depends(get_engine)
):
    _require_hypothesis(engine, hypothesis_id)
    result = engine.get_hypothesis(hypothesis_id)
    if not result:
        raise HTTPException(status_code=404, detail="Causal hypothesis not found")
    return result


@router.patch("/hypotheses/{hypothesis_id}", response_model=CausalHypothesis)
def update_hypothesis(
    hypothesis_id: str,
    update: CausalHypothesisUpdate,
    engine: CausalReasoningEngine = Depends(get_engine),
):
    _require_causal_permission(engine, "correct_records")
    _require_hypothesis(engine, hypothesis_id)
    update = update.model_copy(update={"updated_by_caregiver_id": engine._scoped_caregiver_id})
    result = engine.update_hypothesis(hypothesis_id, update)
    if not result:
        raise HTTPException(status_code=404, detail="Causal hypothesis not found")
    return result


@router.post("/hypotheses/{hypothesis_id}/reassess", response_model=CausalHypothesis)
def reassess_hypothesis(
    hypothesis_id: str,
    caregiver_id: Optional[str] = None,
    engine: CausalReasoningEngine = Depends(get_engine),
):
    _require_causal_permission(engine, "correct_records")
    _require_hypothesis(engine, hypothesis_id)
    result = engine.reassess_hypothesis(hypothesis_id, engine._scoped_caregiver_id)
    if not result:
        raise HTTPException(status_code=404, detail="Causal hypothesis not found")
    return result


@router.post("/evidence", response_model=CausalEvidence)
def add_evidence(
    evidence: CausalEvidenceCreate, engine: CausalReasoningEngine = Depends(get_engine)
):
    _require_causal_permission(engine, "add_evidence")
    try:
        _require_person_scope(engine, evidence.person_id)
        _require_hypothesis(engine, evidence.hypothesis_id)
        evidence = evidence.model_copy(update={"caregiver_id": engine._scoped_caregiver_id})
        return engine.add_evidence(evidence)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="We couldn’t save that care information. Please check the details and try again.")


@router.get("/evidence/{hypothesis_id}", response_model=List[CausalEvidence])
def list_evidence(
    hypothesis_id: str,
    role: Optional[EvidenceRole] = None,
    engine: CausalReasoningEngine = Depends(get_engine),
):
    _require_hypothesis(engine, hypothesis_id)
    return engine.list_evidence(hypothesis_id, role)


@router.post("/alternatives", response_model=AlternativeExplanation)
def add_alternative_explanation(
    explanation: AlternativeExplanationCreate, engine: CausalReasoningEngine = Depends(get_engine)
):
    _require_causal_permission(engine, "add_evidence")
    try:
        _require_person_scope(engine, explanation.person_id)
        _require_hypothesis(engine, explanation.hypothesis_id)
        explanation = explanation.model_copy(update={"created_by_caregiver_id": engine._scoped_caregiver_id})
        return engine.add_alternative_explanation(explanation)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="We couldn’t save that care information. Please check the details and try again.")


@router.patch("/alternatives/{explanation_id}", response_model=AlternativeExplanation)
def update_alternative_explanation(
    explanation_id: str,
    update: AlternativeExplanationUpdate,
    engine: CausalReasoningEngine = Depends(get_engine),
):
    _require_causal_permission(engine, "correct_records")
    _require_explanation(engine, explanation_id)
    result = engine.update_alternative_explanation(explanation_id, update)
    if not result:
        raise HTTPException(status_code=404, detail="Alternative explanation not found")
    return result


@router.post("/confounders", response_model=Confounder)
def add_confounder(
    confounder: ConfounderCreate, engine: CausalReasoningEngine = Depends(get_engine)
):
    _require_causal_permission(engine, "add_evidence")
    try:
        _require_person_scope(engine, confounder.person_id)
        _require_hypothesis(engine, confounder.hypothesis_id)
        confounder = confounder.model_copy(update={"created_by_caregiver_id": engine._scoped_caregiver_id})
        return engine.add_confounder(confounder)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="We couldn’t save that care information. Please check the details and try again.")


@router.get("/trace/{hypothesis_id}")
def get_evidence_trace(
    hypothesis_id: str, engine: CausalReasoningEngine = Depends(get_engine)
):
    _require_hypothesis(engine, hypothesis_id)
    result = engine.get_evidence_trace(hypothesis_id)
    if not result:
        raise HTTPException(status_code=404, detail="Causal hypothesis not found")
    return result


@router.post("/temporal-associations/{person_id}", response_model=List[TemporalAssociation])
def identify_temporal_associations(
    person_id: str,
    reference_event_id: Optional[str] = None,
    window_days: int = 14,
    cause_types: Optional[List[str]] = None,
    outcome_types: Optional[List[str]] = None,
    engine: CausalReasoningEngine = Depends(get_engine),
):
    _require_causal_permission(engine, "add_evidence")
    _require_person_scope(engine, person_id)
    window = timedelta(days=window_days)
    return engine.identify_temporal_associations(
        person_id, reference_event_id, window, cause_types, outcome_types
    )


@router.post("/assess", response_model=CausalAnalysisResult)
def assess_relationship(
    person_id: str,
    potential_cause_type: str,
    potential_cause_description: str,
    outcome_type: str,
    outcome_description: str,
    cause_time: Optional[datetime] = None,
    outcome_time: Optional[datetime] = None,
    evidence_ids: Optional[List[str]] = None,
    evidence_strength: EvidenceStrength = EvidenceStrength.WEAK,
    caregiver_id: Optional[str] = None,
    window_days: int = 14,
    engine: CausalReasoningEngine = Depends(get_engine),
):
    _require_causal_permission(engine, "add_evidence")
    _require_person_scope(engine, person_id)
    caregiver_id = engine._scoped_caregiver_id
    window = timedelta(days=window_days)
    return engine.assess_relationship(
        person_id=person_id,
        potential_cause_type=potential_cause_type,
        potential_cause_id=None,
        potential_cause_description=potential_cause_description,
        outcome_type=outcome_type,
        outcome_id=None,
        outcome_description=outcome_description,
        cause_time=cause_time,
        outcome_time=outcome_time,
        evidence_ids=evidence_ids,
        evidence_strength=evidence_strength,
        caregiver_id=caregiver_id,
        window=window,
    )


@router.post("/assess-and-persist", response_model=CausalHypothesis)
def assess_and_persist(
    person_id: str,
    potential_cause_type: str,
    potential_cause_description: str,
    outcome_type: str,
    outcome_description: str,
    cause_time: Optional[datetime] = None,
    outcome_time: Optional[datetime] = None,
    evidence_ids: Optional[List[str]] = None,
    evidence_strength: EvidenceStrength = EvidenceStrength.WEAK,
    caregiver_id: Optional[str] = None,
    window_days: int = 14,
    engine: CausalReasoningEngine = Depends(get_engine),
):
    _require_causal_permission(engine, "add_evidence")
    _require_person_scope(engine, person_id)
    caregiver_id = engine._scoped_caregiver_id
    window = timedelta(days=window_days)
    analysis = engine.assess_relationship(
        person_id=person_id,
        potential_cause_type=potential_cause_type,
        potential_cause_id=None,
        potential_cause_description=potential_cause_description,
        outcome_type=outcome_type,
        outcome_id=None,
        outcome_description=outcome_description,
        cause_time=cause_time,
        outcome_time=outcome_time,
        evidence_ids=evidence_ids,
        evidence_strength=evidence_strength,
        caregiver_id=caregiver_id,
        window=window,
    )
    return engine.create_hypothesis_from_analysis(person_id, analysis, caregiver_id)
