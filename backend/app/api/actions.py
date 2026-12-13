from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from datetime import datetime, timezone
import hashlib
from typing import List, Optional
from app.core.database import get_db
from app.models.action import Action as ActionModel, ActionStatus
from app.models.anonymous_session import AnonymousSession
from app.models.temporal import TemporalReferenceFrame
from app.models.care import CareEvent
from app.models.care import Evidence as EvidenceModel, Caregiver as CaregiverModel
from app.schemas.action import (
    ActionCreate,
    Action as ActionSchema,
    ActionCandidate,
    ActionUpdate,
    ActionCompletionEvidence,
    ActionDeduplicationResult,
    ActionSafetyCheck,
)
from app.services.action_extraction import ActionExtractionEngine
from app.services.action_normalization import ActionNormalizationService
from app.services.action_lifecycle import ActionLifecycleService, ActionIdentityService
from app.services.caregiver_permissions import require_caregiver_permission


router = APIRouter()

extraction_engine = ActionExtractionEngine()
normalization_service = ActionNormalizationService()
lifecycle_service = ActionLifecycleService()
identity_service = ActionIdentityService()


def _require_action_scope(request: Request, db: Session, *, permission: str, person_id: Optional[str] = None) -> tuple[str, str]:
    """Resolve identity only from a live bearer capability, never request payload attribution."""
    scheme, _, raw_token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not raw_token.strip():
        raise HTTPException(status_code=401, detail="A valid SolenOS caregiver session is required")
    token_hash = hashlib.sha256(raw_token.strip().encode("utf-8")).hexdigest()
    session = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == token_hash,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).first()
    if session is None:
        raise HTTPException(status_code=401, detail="Caregiver session is invalid or expired")
    bound_person_id, caregiver_id = str(session.person_id), str(session.caregiver_id)
    if person_id is not None and str(person_id) != bound_person_id:
        raise HTTPException(status_code=403, detail="This session is not authorised for that care record")
    require_caregiver_permission(
        db, bound_person_id, caregiver_id, permission,
        request_id=getattr(request.state, "request_id", None),
    )
    request.state.scoped_person_id = bound_person_id
    request.state.scoped_caregiver_id = caregiver_id
    return bound_person_id, caregiver_id


def _get_action_or_404(db: Session, action_id: str, person_id: str) -> ActionModel:
    action = db.query(ActionModel).filter(
        ActionModel.id == action_id, ActionModel.person_id == str(person_id)
    ).first()
    if not action:
        raise HTTPException(status_code=404, detail="Action not found")
    return action


def _require_same_person_references(db: Session, person_id: str, action: ActionCreate) -> EvidenceModel:
    source = db.query(EvidenceModel).filter(
        EvidenceModel.id == action.source_evidence_id,
        EvidenceModel.person_id == person_id,
        EvidenceModel.evidence_status.is_(None) | (EvidenceModel.evidence_status != "deleted_by_caregiver"),
    ).first()
    if source is None:
        raise HTTPException(status_code=422, detail="Source evidence must belong to this care record")
    if action.reference_frame_id and db.query(TemporalReferenceFrame.id).filter(
        TemporalReferenceFrame.id == action.reference_frame_id, TemporalReferenceFrame.person_id == person_id
    ).first() is None:
        raise HTTPException(status_code=422, detail="Reference frame must belong to this care record")
    if action.depends_on_event_id and db.query(CareEvent.id).filter(
        CareEvent.id == action.depends_on_event_id, CareEvent.person_id == person_id
    ).first() is None:
        raise HTTPException(status_code=422, detail="Related care event must belong to this care record")
    if action.prerequisite_action_ids:
        found = db.query(ActionModel.id).filter(
            ActionModel.person_id == person_id, ActionModel.id.in_(action.prerequisite_action_ids)
        ).all()
        if {row[0] for row in found} != set(action.prerequisite_action_ids):
            raise HTTPException(status_code=422, detail="Prerequisite actions must belong to this care record")
    if action.completion_evidence_ids:
        found = db.query(EvidenceModel.id).filter(
            EvidenceModel.person_id == person_id,
            EvidenceModel.id.in_(action.completion_evidence_ids),
            EvidenceModel.evidence_status.is_(None) | (EvidenceModel.evidence_status != "deleted_by_caregiver"),
        ).all()
        if {row[0] for row in found} != set(action.completion_evidence_ids):
            raise HTTPException(status_code=422, detail="Completion evidence must belong to this care record")
    if action.superseded_by_action_id and db.query(ActionModel.id).filter(
        ActionModel.id == action.superseded_by_action_id, ActionModel.person_id == person_id
    ).first() is None:
        raise HTTPException(status_code=422, detail="Replacement action must belong to this care record")
    source_text = " ".join((source.source_text or "").split())
    source_passage = " ".join((action.source_passage or "").split())
    if not source_text or not source_passage or source_passage not in source_text:
        raise HTTPException(status_code=422, detail="Action source passage must be present in the saved evidence")
    return source


@router.post("/documents/{document_id}/extract-actions", response_model=List[ActionSchema])
def extract_actions_from_document(
    document_id: str,
    request: Request,
    document_text: str,
    source_document_type: Optional[str] = None,
    source_authority: str = "unknown",
    reference_date: Optional[str] = None,
    caregiver_id: str = None,
    db: Session = Depends(get_db),
):
    person_id, session_caregiver_id = _require_action_scope(request, db, permission="view_documents")
    _require_action_scope(request, db, permission="add_evidence", person_id=person_id)
    if caregiver_id and str(caregiver_id) != session_caregiver_id:
        raise HTTPException(status_code=403, detail="Caregiver attribution must match the authenticated session")
    source_evidence = db.query(EvidenceModel).filter(
        EvidenceModel.id == document_id,
        EvidenceModel.person_id == person_id,
        EvidenceModel.type == "document",
        EvidenceModel.evidence_status.is_(None) | (EvidenceModel.evidence_status != "deleted_by_caregiver"),
    ).first()
    if not source_evidence:
        raise HTTPException(status_code=404, detail="Source evidence not found")

    caregiver_id = session_caregiver_id
    caregiver = db.query(CaregiverModel).filter(
        CaregiverModel.id == caregiver_id, CaregiverModel.person_id == person_id
    ).first()
    if not caregiver:
        raise HTTPException(status_code=403, detail="Caregiver is not linked to the source care record")
    if not source_evidence.source_text or not source_evidence.source_text.strip():
        raise HTTPException(status_code=422, detail="The saved document has no extractable source text")
    # The persisted source is authoritative; caller-supplied text cannot be
    # attached to another evidence identifier.
    document_text = source_evidence.source_text

    ref_dt = datetime.fromisoformat(reference_date) if reference_date else datetime.utcnow()

    candidates = extraction_engine.extract(
        document_text=document_text,
        source_evidence_id=document_id,
        source_document_type=source_document_type,
        source_authority=source_authority,
        reference_date=ref_dt,
    )

    created_actions = []
    for candidate in candidates:
        candidate = normalization_service.validate_and_normalize(candidate)

        safety = normalization_service.safety_check(candidate)
        if not safety.is_safe_to_create and safety.blocked_reason:
            continue

        action_model = ActionModel(
            person_id=source_evidence.person_id,
            source_evidence_id=candidate.source_evidence_id,
            source_passage=candidate.source_passage,
            source_document_type=source_document_type,
            source_authority=source_authority,
            extraction_confidence=candidate.extraction_confidence,
            provenance_notes=candidate.provenance_notes,
            actor_type=candidate.actor_type,
            actor_label=candidate.actor_label,
            subject_type="patient",
            action_type=candidate.action_type,
            action_object=candidate.action_object,
            normalized_action=candidate.normalized_action,
            original_text=candidate.original_text,
            modality=candidate.modality,
            condition_text=candidate.condition_text,
            trigger_text=candidate.trigger_text,
            deadline=candidate.deadline,
            has_condition=candidate.has_condition,
            is_explicit=candidate.is_explicit,
            is_medication_action=candidate.is_medication_action,
            risk_tier=candidate.risk_tier,
            requires_confirmation=candidate.requires_confirmation,
            is_recurring=candidate.is_recurring,
            status=ActionStatus.PENDING_CONFIRMATION if candidate.requires_confirmation else ActionStatus.ACTIVE,
            created_by_caregiver_id=caregiver_id,
        )
        db.add(action_model)
        db.commit()
        db.refresh(action_model)
        created_actions.append(action_model)

    return created_actions


@router.post("/actions", response_model=ActionSchema)
def create_action(action: ActionCreate, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _require_action_scope(request, db, permission="add_evidence", person_id=action.person_id)
    if action.created_by_caregiver_id != caregiver_id:
        raise HTTPException(status_code=403, detail="Action attribution must match the authenticated caregiver")
    source_evidence = _require_same_person_references(db, person_id, action)
    if source_evidence.type == "document":
        _require_action_scope(request, db, permission="view_documents", person_id=person_id)

    candidate = ActionCandidate(
        source_evidence_id=action.source_evidence_id,
        source_passage=action.source_passage,
        original_text=action.original_text,
        extraction_confidence=action.extraction_confidence,
        actor_type=action.actor_type,
        actor_label=action.actor_label,
        action_type=action.action_type,
        action_object=action.action_object,
        normalized_action=action.normalized_action,
        modality=action.modality,
        condition_text=action.condition_text,
        trigger_text=action.trigger_text,
        is_explicit=action.is_explicit,
        is_medication_action=action.is_medication_action,
        risk_tier=action.risk_tier,
        requires_confirmation=action.requires_confirmation,
        has_condition=action.has_condition,
        is_recurring=action.is_recurring,
        provenance_notes=action.provenance_notes,
    )

    candidate = normalization_service.validate_and_normalize(candidate)
    safety = normalization_service.safety_check(candidate)

    if not safety.is_safe_to_create:
        raise HTTPException(status_code=400, detail={"blocked_reason": safety.blocked_reason, "warnings": safety.warnings})

    db_action = ActionModel(
        person_id=action.person_id,
        source_evidence_id=candidate.source_evidence_id,
        source_passage=candidate.source_passage,
        source_document_type=action.source_document_type,
        source_authority=action.source_authority,
        extraction_confidence=candidate.extraction_confidence,
        provenance_notes=candidate.provenance_notes,
        actor_type=candidate.actor_type,
        actor_id=action.actor_id,
        actor_label=candidate.actor_label,
        subject_type=action.subject_type,
        subject_id=action.subject_id,
        subject_label=action.subject_label,
        action_type=candidate.action_type,
        action_object=candidate.action_object,
        normalized_action=candidate.normalized_action,
        original_text=candidate.original_text,
        modality=candidate.modality,
        condition_text=candidate.condition_text,
        trigger_text=candidate.trigger_text,
        deadline=action.deadline,
        start_time=action.start_time,
        duration=action.duration,
        recurrence=action.recurrence,
        reference_frame_id=action.reference_frame_id,
        prerequisite_action_ids=action.prerequisite_action_ids,
        depends_on_event_id=action.depends_on_event_id,
        status=ActionStatus.PENDING_CONFIRMATION if candidate.requires_confirmation else ActionStatus.ACTIVE,
        completion_evidence_ids=action.completion_evidence_ids,
        completion_confidence=action.completion_confidence,
        superseded_by_action_id=action.superseded_by_action_id,
        is_explicit=candidate.is_explicit,
        is_medication_action=candidate.is_medication_action,
        risk_tier=candidate.risk_tier,
        requires_confirmation=candidate.requires_confirmation,
        has_condition=candidate.has_condition,
        is_recurring=candidate.is_recurring,
        created_by_caregiver_id=action.created_by_caregiver_id,
    )
    db.add(db_action)
    db.commit()
    db.refresh(db_action)
    return db_action


@router.get("/actions/{person_id}", response_model=List[ActionSchema])
def list_actions(person_id: str, request: Request, status: Optional[str] = None, db: Session = Depends(get_db)):
    scoped_person_id, _ = _require_action_scope(request, db, permission="view_lcr", person_id=person_id)
    query = db.query(ActionModel).filter(ActionModel.person_id == scoped_person_id)
    if status:
        query = query.filter(ActionModel.status == status)
    return query.order_by(ActionModel.created_at.desc()).all()


@router.get("/actions/detail/{action_id}", response_model=ActionSchema)
def get_action(action_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, _ = _require_action_scope(request, db, permission="view_lcr")
    return _get_action_or_404(db, action_id, person_id)


@router.patch("/actions/{action_id}", response_model=ActionSchema)
def update_action(action_id: str, update: ActionUpdate, request: Request, db: Session = Depends(get_db)):
    person_id, _ = _require_action_scope(request, db, permission="correct_records")
    db_action = _get_action_or_404(db, action_id, person_id)
    update_data = update.model_dump(exclude_unset=True)
    mutable_fields = {"normalized_action", "modality", "deadline", "actor_type", "actor_label", "requires_confirmation", "provenance_notes"}
    if set(update_data) - mutable_fields:
        raise HTTPException(status_code=422, detail="Lifecycle and completion fields require dedicated action transition operations")
    for field, value in update_data.items():
        if value is not None:
            setattr(db_action, field, value)

    db.add(db_action)
    db.commit()
    db.refresh(db_action)
    return db_action


@router.post("/actions/{action_id}/complete", response_model=ActionSchema)
def complete_action(action_id: str, evidence: ActionCompletionEvidence, request: Request, db: Session = Depends(get_db)):
    person_id, _ = _require_action_scope(request, db, permission="correct_records")
    db_action = _get_action_or_404(db, action_id, person_id)
    found = db.query(EvidenceModel.id).filter(
        EvidenceModel.person_id == person_id,
        EvidenceModel.id.in_(evidence.evidence_ids),
        EvidenceModel.evidence_status.is_(None) | (EvidenceModel.evidence_status != "deleted_by_caregiver"),
    ).all()
    if not evidence.evidence_ids or {row[0] for row in found} != set(evidence.evidence_ids):
        raise HTTPException(status_code=422, detail="Completion evidence must belong to this care record")
    try:
        return lifecycle_service.record_completion(db_action, evidence, db)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="We couldn’t confirm that this action is complete. Check the saved care information and try again.") from exc


@router.post("/actions/{action_id}/cancel", response_model=ActionSchema)
def cancel_action(action_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, _ = _require_action_scope(request, db, permission="correct_records")
    db_action = _get_action_or_404(db, action_id, person_id)
    return lifecycle_service.cancel_action(db_action, db)


@router.post("/actions/{action_id}/supersede", response_model=ActionSchema)
def supersede_action(action_id: str, new_action_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, _ = _require_action_scope(request, db, permission="correct_records")
    db_action = _get_action_or_404(db, action_id, person_id)
    _get_action_or_404(db, new_action_id, person_id)
    return lifecycle_service.supersede_action(db_action, new_action_id, db)


@router.post("/actions/{action_id}/activate", response_model=ActionSchema)
def activate_action(action_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, _ = _require_action_scope(request, db, permission="correct_records")
    db_action = _get_action_or_404(db, action_id, person_id)
    return lifecycle_service.activate_action(db_action, db)


@router.post("/actions/{action_id}/block", response_model=ActionSchema)
def block_action(action_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, _ = _require_action_scope(request, db, permission="correct_records")
    db_action = _get_action_or_404(db, action_id, person_id)
    return lifecycle_service.block_action(db_action, db)


@router.post("/actions/{action_id}/expire", response_model=ActionSchema)
def expire_action(action_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, _ = _require_action_scope(request, db, permission="correct_records")
    db_action = _get_action_or_404(db, action_id, person_id)
    return lifecycle_service.expire_action(db_action, db)


@router.get("/actions/{action_id}/duplicates", response_model=List[ActionDeduplicationResult])
def find_duplicate_actions(action_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, _ = _require_action_scope(request, db, permission="view_lcr")
    db_action = _get_action_or_404(db, action_id, person_id)
    existing = db.query(ActionModel).filter(ActionModel.person_id == db_action.person_id).all()
    duplicates = identity_service.find_duplicates(db_action, existing)
    return [ActionDeduplicationResult(**d) for d in duplicates]


@router.post("/actions/safety-check", response_model=ActionSafetyCheck)
def check_action_safety(candidate: ActionCandidate):
    return normalization_service.safety_check(candidate)


@router.get("/actions/{person_id}/uncompleted", response_model=List[ActionSchema])
def list_uncompleted_actions(person_id: str, request: Request, db: Session = Depends(get_db)):
    scoped_person_id, _ = _require_action_scope(request, db, permission="view_lcr", person_id=person_id)
    active_statuses = ["active", "conditional", "pending_confirmation", "blocked"]
    return (
        db.query(ActionModel)
        .filter(ActionModel.person_id == scoped_person_id, ActionModel.status.in_(active_statuses))
        .order_by(ActionModel.created_at.desc())
        .all()
    )
