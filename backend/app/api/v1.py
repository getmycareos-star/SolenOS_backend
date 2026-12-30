from fastapi import APIRouter, Depends, HTTPException, Request, Query
from sqlalchemy import func, inspect, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing import Any, List, Optional, Literal
from pydantic import BaseModel, Field, field_validator
from datetime import datetime, date, timezone, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import json
import logging
import re
import hashlib
import uuid
from app.core.database import get_db
from app.core.session_cookies import require_request_session_token
from app.core.uncertainty_enums import Priority
from app.core.care_taxonomy import QUICK_CHECK_IN_CARE_AREAS, QUICK_CHECK_IN_COMPLETED_CARE_AREAS
from app.services.caregiver_permissions import require_caregiver_permission
from app.services.daily_capture_status import daily_capture_extraction_status
from app.api.registered_actions import router as registered_actions_router
from app.api.plugins import router as plugins_router
from app.api.calendar_intelligence import router as calendar_intelligence_router
from app.services.qwen_gateway import extract_review_candidates
from app.services.capture_review import (
    persist_capture_analysis,
    persist_source_grounded_daily_observations,
    persist_structured_daily_capture_observations,
    structured_daily_capture_validation_error,
)
from app.services.uncertainty import persist_source_clarification_questions
from app.services.care_continuity_execution import execute_care_continuity_reconciliation, has_unresolved_care_dependency_reassessment, record_care_dependency_reassessment_review
from app.services.cuaf import record_caregiver_authored_operation
from app.services.document_access import document_evidence_predicate
from app.services.lcr_context import build_lcr_context
from app.services.temporal import parse_occurred_at
from app.services.caregiver_permissions import require_request_caregiver_permission
from app.models.anonymous_session import AnonymousSession
from app.models.open_loop import OpenLoopRecord, OpenLoopEvent
from app.models.uncertainty import OpenQuestion
from app.models.capture_analysis import CaptureAnalysis as CaptureAnalysisModel
from app.models.qwen_background_job import QwenBackgroundJob, QwenJobEvent
from app.models.collaboration import ConsentRecord, EvidenceUpload
from app.models.care_continuity import (
    EvidenceFreshnessAssessment,
    EvidenceCompletenessAssessment,
    CareAssertion,
    CareStateRevision,
)
from app.models.care import (
    Person as PersonModel,
    Caregiver as CaregiverModel,
    Evidence as EvidenceModel,
    CareEvent as CareEventModel,
    Insight as InsightModel,
    Correction as CorrectionModel,
)
from app.models.learning_system import ProductFeedback
from app.models.memory import (
    ReasoningMemory as ReasoningMemoryModel,
    Observation as ObservationModel,
    LearningEvent as LearningEventModel,
)
from app.models.time_location import (
    CareWindow as CareWindowModel,
    Appointment as AppointmentModel,
    AppointmentRevision as AppointmentRevisionModel,
    CareTransition as CareTransitionModel,
    Location as LocationModel,
    DailyIntelligence as DailyIntelligenceModel,
    TimezoneContext as TimezoneContextModel,
    TemporalRelationship as TemporalRelationshipModel,
)
from app.models.temporal import (
    TemporalFact as TemporalFactModel,
    TemporalRelation as TemporalRelationModel,
    TemporalReferenceFrame as TemporalReferenceFrameModel,
    TemporalContradiction as TemporalContradictionModel,
)
from app.schemas.care import (
    PersonCreate,
    Person,
    CaregiverCreate,
    Caregiver as CaregiverSchema,
    EvidenceCreate,
    Evidence as EvidenceSchema,
    CareEventCreate,
    CareEvent as CareEventSchema,
    InsightCreate,
    Insight as InsightSchema,
    CorrectionCreate,
    Correction as CorrectionSchema,
)
from app.schemas.memory import (
    ReasoningMemoryCreate,
    ReasoningMemory as ReasoningMemorySchema,
    ObservationCreate,
    Observation as ObservationSchema,
    LearningEvent as LearningEventSchema,
    CaregiverFeedbackCreate,
    ReasoningSummary,
    ObservationTrend,
)
from app.schemas.time_location import (
    CareWindow as CareWindowSchema,
    AppointmentCreate,
    AppointmentLifecycleUpdate,
    AppointmentBookingStatusUpdate,
    Appointment as AppointmentSchema,
    CareTransitionCreate,
    CareTransition as CareTransitionSchema,
    LocationCreate,
    Location as LocationSchema,
    DailyIntelligence as DailyIntelligenceSchema,
    TimezoneContext as TimezoneContextSchema,
    TemporalRelationship as TemporalRelationshipSchema,
    NaturalLanguageTimeParse,
)
from app.schemas.temporal import (
    TemporalFactCreate,
    TemporalFactUpdate,
    TemporalFact as TemporalFactSchema,
    TemporalRelationCreate,
    TemporalRelation as TemporalRelationSchema,
    TemporalReferenceFrameCreate,
    TemporalReferenceFrame as TemporalReferenceFrameSchema,
    TemporalContradictionCreate,
    TemporalContradictionUpdate,
    TemporalContradiction as TemporalContradictionSchema,
    RelativeTimeResolution,
    TemporalViewAtPoint,
    SubjectTemporalView,
)
from app.services.learning import LearningEngine, SavePipelineEvent
from app.services.improvement_learning import stage_consented_feedback
from app.services.time_intelligence import (
    parse_natural_language_time,
    calculate_care_windows,
    generate_daily_intelligence,
    update_appointment_lifecycle,
    infer_temporal_relationship,
    detect_time_patterns,
    natural_language_time_ago,
    natural_language_time_until,
    format_local,
    format_date_local,
    format_time_local,
    utc_now,
)
from app.services.location_intelligence import (
    validate_timezone,
    infer_transition_type,
    enrich_location_with_geographic_intelligence,
    format_location_for_display,
)
from app.services.temporal_intelligence import (
    create_temporal_fact,
    update_temporal_fact,
    supersede_temporal_fact,
    create_temporal_relation,
    create_temporal_reference_frame,
    resolve_relative_time,
    infer_temporal_relation,
    detect_temporal_conflicts,
    create_temporal_contradiction,
    update_temporal_contradiction,
    get_temporal_view_at_point,
    get_subject_temporal_view,
    calculate_duration,
    classify_temporal_status,
    check_temporal_conflict,
)

logger = logging.getLogger(__name__)

router = APIRouter()
router.include_router(plugins_router)
router.include_router(calendar_intelligence_router)


def _require_session_scope(request: Request, db: Session, person_id: Optional[str], caregiver_id: Optional[str] = None) -> AnonymousSession:
    raw_token = require_request_session_token(request)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    session = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == token_hash,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).first()
    if session is None:
        raise HTTPException(status_code=401, detail="Anonymous session is invalid or expired")
    if person_id is not None and str(session.person_id) != str(person_id):
        raise HTTPException(status_code=403, detail="This session is not authorised for that care record")
    if caregiver_id and str(session.caregiver_id) != str(caregiver_id):
        raise HTTPException(status_code=403, detail="Caregiver attribution does not match this session")
    required_permission = (
        "view_documents"
        if getattr(request.state, "caregiver_access_scope", "full_record") == "documents_only"
        else "view_lcr"
    )
    grant = require_caregiver_permission(db, str(session.person_id), str(session.caregiver_id), required_permission)
    # Bind the request identity from the bearer session after this helper has
    # independently validated its token and requested record scope. Endpoints
    # that use this helper must not depend on middleware-only request state when
    # enforcing their second, operation-specific permission.
    request.state.anonymous_session_id = session.id
    request.state.scoped_person_id = str(session.person_id)
    request.state.scoped_caregiver_id = str(session.caregiver_id)
    request.state.caregiver_access_grant_id = grant.id
    request.state.caregiver_access_role = grant.role
    request.state.caregiver_access_scope = grant.access_scope or "full_record"
    request.state.caregiver_can_manage_members = bool(grant.can_manage_members)
    db.info["scal_person_id"] = str(session.person_id)
    db.info["scal_caregiver_id"] = str(session.caregiver_id)
    db.info["scal_request_bound"] = True
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("""
                SELECT
                    set_config('app.current_person_id', :person_id, true),
                    set_config('app.current_caregiver_id', :caregiver_id, true),
                    set_config('app.current_session_id', :session_id, true)
            """),
            {
                "person_id": str(session.person_id),
                "caregiver_id": str(session.caregiver_id),
                "session_id": str(session.id),
            },
        )
    return session


def _resolve_local_appointment_datetime(local_value: datetime, timezone_name: str) -> datetime:
    """Resolve a local wall time only when its IANA zone maps to one instant."""
    if local_value.tzinfo is not None and local_value.utcoffset() is not None:
        raise HTTPException(status_code=422, detail="Local appointment time must not contain a UTC offset")
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(status_code=422, detail="A valid IANA appointment time zone is required") from None
    candidates = []
    for fold in (0, 1):
        candidate = local_value.replace(tzinfo=zone, fold=fold)
        round_trip = candidate.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)
        if round_trip == local_value and all(
            candidate.utcoffset() != existing.utcoffset() for existing in candidates
        ):
            candidates.append(candidate)
    if not candidates:
        raise HTTPException(
            status_code=422,
            detail="That local time does not exist in the selected time zone because of a clock change. Choose another time.",
        )
    if len(candidates) > 1:
        raise HTTPException(
            status_code=422,
            detail="That local time occurs twice in the selected time zone. Choose an unambiguous time.",
        )
    return candidates[0].astimezone(timezone.utc)


def _set_appointment_audit_context(
    db: Session, *, caregiver_id: Optional[str], session_id: Optional[str],
    reason: str, actor_type: str = "caregiver",
    source_type: str = "caregiver_api", source_id: Optional[str] = None,
) -> None:
    """Bind database-captured appointment audit attribution to verified request identity."""
    if db.get_bind().dialect.name != "postgresql":
        return
    db.execute(
        text("""
            SELECT
                set_config('app.current_caregiver_id', :caregiver_id, true),
                set_config('app.current_session_id', :session_id, true),
                set_config('app.current_actor_type', :actor_type, true),
                set_config('app.audit_source_type', :source_type, true),
                set_config('app.audit_source_id', :source_id, true),
                set_config('app.audit_reason', :reason, true)
        """),
        {
            "caregiver_id": str(caregiver_id or ""),
            "session_id": str(session_id or ""),
            "actor_type": str(actor_type),
            "source_type": str(source_type),
            "source_id": str(source_id or ""),
            "reason": str(reason),
        },
    )


def _require_full_record_access(request: Request) -> None:
    """Block document-only collaborators from non-document care data."""
    if getattr(request.state, "caregiver_access_scope", "full_record") == "documents_only":
        raise HTTPException(
            status_code=403,
            detail="This caregiver's access is limited to documents.",
        )


def _require_bound_session_scope(request: Request, db: Session) -> AnonymousSession:
    """Revalidate the bearer token against its own bound person before ID lookup."""
    person_id = getattr(request.state, "scoped_person_id", None)
    if not isinstance(person_id, str) or not person_id:
        raise HTTPException(status_code=401, detail="A verified care-record session is required")
    return _require_session_scope(request, db, person_id)


def _require_person_scoped_temporal_references(
    db: Session,
    person_id: str,
    *,
    evidence_ids: Optional[List[str]] = None,
    fact_ids: Optional[List[str]] = None,
    event_ids: Optional[List[str]] = None,
) -> None:
    """Reject temporal links that cross the authenticated person's boundary."""
    normalized_evidence = {str(value) for value in (evidence_ids or []) if value}
    normalized_facts = {str(value) for value in (fact_ids or []) if value}
    normalized_events = {str(value) for value in (event_ids or []) if value}

    if normalized_evidence:
        found = {
            str(value) for (value,) in db.query(EvidenceModel.id).filter(
                EvidenceModel.person_id == str(person_id),
                EvidenceModel.id.in_(normalized_evidence),
                or_(
                    EvidenceModel.evidence_status.is_(None),
                    func.lower(EvidenceModel.evidence_status) != "deleted_by_caregiver",
                ),
            ).all()
        }
        if found != normalized_evidence:
            raise HTTPException(
                status_code=422,
                detail="One or more evidence references are unavailable for this care record.",
            )

    if normalized_facts:
        found = {
            str(value) for (value,) in db.query(TemporalFactModel.id).filter(
                TemporalFactModel.person_id == str(person_id),
                TemporalFactModel.id.in_(normalized_facts),
            ).all()
        }
        if found != normalized_facts:
            raise HTTPException(
                status_code=422,
                detail="One or more temporal fact references are unavailable for this care record.",
            )

    if normalized_events:
        found = {
            str(value) for (value,) in db.query(CareEventModel.id).filter(
                CareEventModel.person_id == str(person_id),
                CareEventModel.id.in_(normalized_events),
            ).all()
        }
        if found != normalized_events:
            raise HTTPException(
                status_code=422,
                detail="One or more care-event references are unavailable for this care record.",
            )


def _require_person_and_linked_caregiver(
    db: Session, person_id: str, caregiver_id: Optional[str], *, caregiver_required: bool = True
) -> None:
    """Validate record references before persisting caregiver-attributed data.

    This is an integrity check, not authentication: API session/auth enforcement
    remains a separate production requirement.
    """
    if not person_id:
        raise HTTPException(status_code=422, detail="person_id is required")
    person = db.query(PersonModel).filter(PersonModel.id == person_id).first()
    if not person:
        raise HTTPException(status_code=404, detail="Person not found")
    if not caregiver_id:
        if caregiver_required:
            raise HTTPException(status_code=422, detail="caregiver_id is required")
        return
    caregiver = (
        db.query(CaregiverModel)
        .filter(CaregiverModel.id == caregiver_id, CaregiverModel.person_id == person_id)
        .first()
    )
    if not caregiver:
        raise HTTPException(status_code=403, detail="Caregiver is not linked to this care record")


def _log_and_learn(
    db: Session,
    person_id: str,
    event_type: str,
    detail: str,
    source_type: str,
    source_id: str = None,
    caregiver_id: str = None,
):
    engine = LearningEngine(db)
    engine.log_pipeline_event(
        SavePipelineEvent(step=f"{event_type}_saved", person_id=person_id, caregiver_id=caregiver_id, detail=detail)
    )
    engine.record_learning_event(
        person_id, event_type, detail, source_type, source_id, caregiver_id
    )
    engine.after_save(person_id)


@router.post("/persons", response_model=Person)
def create_person(person: PersonCreate, db: Session = Depends(get_db)):
    # Creating an unlinked person here bypasses the server-issued anonymous
    # session and leaves an ownerless care record. New records must be created
    # through /sessions/anonymous, which atomically creates the person,
    # caregiver and bearer session together.
    raise HTTPException(
        status_code=410,
        detail="This legacy endpoint is disabled. Create a care record through the anonymous-session flow.",
    )


@router.get("/persons/{person_id}", response_model=Person)
def get_person(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)
    _require_full_record_access(request)
    person = db.query(PersonModel).filter(PersonModel.id == person_id).first()
    if not person:
        raise HTTPException(status_code=404, detail="Person not found")
    return person


@router.post("/caregivers", response_model=CaregiverSchema)
def create_caregiver(caregiver: CaregiverCreate, db: Session = Depends(get_db)):
    # This legacy endpoint creates an unverified caregiver row without an
    # invitation, acceptance or CaregiverAccessGrant. The canonical family
    # membership workflow lives in /caregiver-access and is the only supported
    # path for adding another caregiver.
    raise HTTPException(
        status_code=410,
        detail="This legacy endpoint is disabled. Add family caregivers through the caregiver-access invitation flow.",
    )

@router.get("/caregivers/{person_id}", response_model=List[CaregiverSchema])
def list_caregivers(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)
    _require_full_record_access(request)
    person = db.query(PersonModel).filter(PersonModel.id == person_id).first()
    if not person:
        raise HTTPException(status_code=404, detail="Person not found")
    return (
        db.query(CaregiverModel)
        .filter(CaregiverModel.person_id == person_id)
        .order_by(CaregiverModel.created_at.asc())
        .all()
    )


@router.post("/evidence", response_model=EvidenceSchema)
def create_evidence(evidence: EvidenceCreate, request: Request, db: Session = Depends(get_db)):
    if (
        getattr(request.state, "caregiver_access_scope", "full_record") == "documents_only"
        and str(evidence.type).lower() != "document"
    ):
        raise HTTPException(status_code=403, detail="This caregiver can add documents, not other care updates.")
    # Evidence confidence must not be supplied by a client until a task-specific
    # calibration method has validation evidence. Preserve the field for wire
    # compatibility, but reject numeric values rather than silently trusting them.
    if evidence.confidence is not None:
        raise HTTPException(
            status_code=422,
            detail="Numeric evidence confidence is unavailable until a calibrated assessment method is configured.",
        )
    # Reference validation is not authentication: bind both client-supplied IDs
    # to the server-issued bearer session before writing any evidence.
    _require_session_scope(
        request, db, evidence.person_id, evidence.uploaded_by_caregiver_id
    )
    require_request_caregiver_permission(
        request, db, "view_documents" if str(evidence.type).lower() == "document" else "add_evidence"
    )
    _require_person_and_linked_caregiver(
        db, evidence.person_id, evidence.uploaded_by_caregiver_id
    )
    for field_name, caregiver_id in (
        ("reported_by_caregiver_id", evidence.reported_by_caregiver_id),
        ("collected_by_caregiver_id", evidence.collected_by_caregiver_id),
    ):
        if caregiver_id and not db.query(CaregiverModel.id).filter(
            CaregiverModel.id == caregiver_id,
            CaregiverModel.person_id == evidence.person_id,
        ).first():
            raise HTTPException(
                status_code=422,
                detail=f"{field_name} must identify a caregiver linked to this care record",
            )
    if evidence.parent_evidence_id:
        if evidence.parent_evidence_id == getattr(evidence, "id", None):
            raise HTTPException(status_code=422, detail="Evidence cannot be its own parent")
        parent = db.query(EvidenceModel.id).filter(
            EvidenceModel.id == evidence.parent_evidence_id,
            EvidenceModel.person_id == evidence.person_id,
        ).first()
        if parent is None:
            raise HTTPException(status_code=422, detail="Parent evidence must exist in the same care record")
    evidence_payload = evidence.model_dump()
    ingestion_key = evidence_payload.get("ingestion_key")
    request_fingerprint = None
    if ingestion_key:
        canonical_request = evidence.model_dump(mode="json", exclude={"ingestion_key"})
        request_fingerprint = hashlib.sha256(
            json.dumps(canonical_request, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        existing = db.query(EvidenceModel).filter(
            EvidenceModel.person_id == evidence.person_id,
            EvidenceModel.ingestion_key == ingestion_key,
        ).first()
        if existing is not None:
            if existing.ingestion_request_sha256 == request_fingerprint:
                return existing
            raise HTTPException(
                status_code=409,
                detail="This ingestion key was already used for a different evidence payload",
            )
    evidence_payload["ingestion_request_sha256"] = request_fingerprint
    db_evidence = EvidenceModel(**evidence_payload)
    db_evidence.id = db_evidence.id or str(uuid.uuid4())
    evidence_operation = "document.upload" if str(db_evidence.type).lower() == "document" else "evidence.create"
    evidence_action_payload = {
        "evidence_id": str(db_evidence.id),
        "evidence_type": str(db_evidence.type),
        "source_text_sha256": db_evidence.source_text_sha256,
        "uploaded_by_caregiver_id": str(db_evidence.uploaded_by_caregiver_id),
        "parent_evidence_id": str(db_evidence.parent_evidence_id) if db_evidence.parent_evidence_id else None,
    }
    evidence_action_source = (
        "Caregiver explicitly uploaded a document to the care record."
        if evidence_operation == "document.upload"
        else "Caregiver explicitly added source evidence to the care record."
    )
    evidence_action_key = "evidence-upload:" + str(ingestion_key or db_evidence.id)
    try:
        # Create the exact authorization before the evidence row is flushed.
        record_caregiver_authored_operation(
            db, person_id=str(db_evidence.person_id),
            caregiver_id=str(db_evidence.uploaded_by_caregiver_id),
            channel="documents" if evidence_operation == "document.upload" else "daily_care",
            intent="upload_care_document" if evidence_operation == "document.upload" else "add_care_evidence",
            operation=evidence_operation, source_text=evidence_action_source,
            payload=evidence_action_payload, idempotency_key=evidence_action_key,
            context_status="not_required", execute_now=False,
        )
        db.add(db_evidence)
        db.flush()
        governed_evidence = record_caregiver_authored_operation(
            db, person_id=str(db_evidence.person_id),
            caregiver_id=str(db_evidence.uploaded_by_caregiver_id),
            channel="documents" if evidence_operation == "document.upload" else "daily_care",
            intent="upload_care_document" if evidence_operation == "document.upload" else "add_care_evidence",
            operation=evidence_operation, source_text=evidence_action_source,
            payload=evidence_action_payload, idempotency_key=evidence_action_key,
            result={"evidence_id": str(db_evidence.id)},
            context_status="not_required", execute_now=True,
        )
        if not governed_evidence.get("execution") or governed_evidence["execution"].status != "verified":
            raise HTTPException(status_code=503, detail="CUAF could not verify the saved evidence.")
        db.commit()
    except IntegrityError as exc:
        # A concurrent request may have won the unique-key race. Resolve it as
        # a replay only when the persisted canonical payload fingerprint matches.
        db.rollback()
        if ingestion_key:
            existing = db.query(EvidenceModel).filter(
                EvidenceModel.person_id == evidence.person_id,
                EvidenceModel.ingestion_key == ingestion_key,
            ).first()
            if existing is not None and existing.ingestion_request_sha256 == request_fingerprint:
                return existing
            if existing is not None:
                raise HTTPException(
                    status_code=409,
                    detail="This ingestion key was already used for a different evidence payload",
                ) from exc
        raise
    db.refresh(db_evidence)
    _log_and_learn(
        db,
        db_evidence.person_id,
        "evidence_added",
        f"Added {evidence.type} evidence",
        "evidence",
        source_id=db_evidence.id,
        caregiver_id=evidence.uploaded_by_caregiver_id,
    )
    execution = None
    try:
        execution = execute_care_continuity_reconciliation(
            db,
            db_evidence.person_id,
            workflow="add_record_evidence",
            source_caregiver_id=evidence.uploaded_by_caregiver_id,
            source_evidence_id=db_evidence.id,
        )
        db.commit()
        execution["stages"]["transaction"] = "committed"
        if execution.get("lifecycle_status") == "completed_in_caller_transaction":
            execution["stages"]["reconciliation"] = "committed"
    except Exception:
        db.rollback()
        db.refresh(db_evidence)
        execution = {
            "contract_version": "1.0",
            "workflow": "add_record_evidence",
            "person_id": db_evidence.person_id,
            "source_evidence_id": db_evidence.id,
            "stages": {
                "source_preservation": "verified",
                "evidence": "verified",
                "reconciliation": "unavailable",
            },
            "transaction_owner": "caller",
        }
        logger.exception(
            "Shared care-continuity execution failed after durable Add Record evidence %s",
            db_evidence.id,
        )
    db_evidence.care_continuity_execution = execution
    return db_evidence


@router.get("/evidence/{person_id}", response_model=List[EvidenceSchema])
def list_evidence(
    person_id: str,
    request: Request,
    ids: Optional[List[str]] = Query(default=None),
    db: Session = Depends(get_db),
):
    _require_session_scope(request, db, person_id)
    access_scope = getattr(request.state, "caregiver_access_scope", "full_record")
    can_view_documents = access_scope == "documents_only"
    if access_scope == "documents_only":
        require_request_caregiver_permission(request, db, "view_documents")
    else:
        require_request_caregiver_permission(request, db, "view_lcr")
        can_view_documents = True
        try:
            require_request_caregiver_permission(request, db, "view_documents")
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            can_view_documents = False

    query = db.query(EvidenceModel).filter(
        EvidenceModel.person_id == person_id,
        (EvidenceModel.evidence_status.is_(None)) | (EvidenceModel.evidence_status != "deleted_by_caregiver"),
    )
    if access_scope == "documents_only":
        query = query.filter(EvidenceModel.type == "document")
    elif not can_view_documents:
        query = query.filter(~document_evidence_predicate(EvidenceModel))
    if ids is not None:
        # An explicit filter is always bounded and never falls back to the
        # full evidence collection. Empty/blank filters mean no rows.
        requested_ids = list(dict.fromkeys(value.strip() for value in ids if value and value.strip()))
        if len(requested_ids) > 100:
            raise HTTPException(status_code=422, detail="At most 100 evidence IDs may be requested at once")
        if not requested_ids:
            return []
        query = query.filter(EvidenceModel.id.in_(requested_ids))

    rows = query.order_by(EvidenceModel.uploaded_at.asc(), EvidenceModel.id.asc()).all()
    if ids is not None:
        returned_ids = {row.id for row in rows}
        if returned_ids != set(requested_ids):
            # Do not reveal whether an unknown ID exists under another person.
            raise HTTPException(status_code=404, detail="One or more evidence items were not found in this care record")
    # Evidence.extra_metadata is stored as TEXT for migration compatibility,
    # while the public schema exposes a structured object. Decode it at the
    # boundary instead of leaking a JSON string that fails response validation.
    evidence_ids = [row.id for row in rows]
    freshness_by_evidence = {}
    if evidence_ids:
        freshness_rows = (
            db.query(EvidenceFreshnessAssessment)
            .filter(
                EvidenceFreshnessAssessment.person_id == person_id,
                EvidenceFreshnessAssessment.evidence_id.in_(evidence_ids),
            )
            .order_by(EvidenceFreshnessAssessment.assessed_at.asc(), EvidenceFreshnessAssessment.id.asc())
            .all()
        )
        for assessment in freshness_rows:
            freshness_by_evidence[assessment.evidence_id] = assessment

    completeness_by_evidence = {}
    if evidence_ids:
        completeness_rows = (
            db.query(EvidenceCompletenessAssessment)
            .filter(
                EvidenceCompletenessAssessment.person_id == person_id,
                EvidenceCompletenessAssessment.subject_type == "evidence",
                EvidenceCompletenessAssessment.subject_id.in_(evidence_ids),
            )
            .order_by(EvidenceCompletenessAssessment.assessed_at.asc(), EvidenceCompletenessAssessment.id.asc())
            .all()
        )
        for assessment in completeness_rows:
            completeness_by_evidence[assessment.subject_id] = assessment

    response = []
    for row in rows:
        item = {
            column.name: getattr(row, column.name)
            for column in EvidenceModel.__table__.columns
        }
        metadata = item.get("extra_metadata")
        if isinstance(metadata, str):
            try:
                parsed = json.loads(metadata)
            except (TypeError, json.JSONDecodeError):
                parsed = {"metadata_integrity": "invalid_json"}
            item["extra_metadata"] = parsed if isinstance(parsed, dict) else {
                "metadata_integrity": "unexpected_json_type"
            }
        elif not isinstance(metadata, dict):
            item["extra_metadata"] = {}

        # A document/photo row without its original binary is an inaccessible
        # source, not a complete document record. Report the state explicitly;
        # byte-level integrity is checked by the download endpoint.
        integrity = dict(item["extra_metadata"].get("source_integrity") or {})
        if item.get("type") in {"document", "medication_photo", "care_photo"}:
            blob_exists = (
                db.query(EvidenceUpload.evidence_id)
                .filter(EvidenceUpload.evidence_id == row.id)
                .first()
                is not None
            )
            integrity["original_binary_available"] = blob_exists
            integrity["original_binary_status"] = (
                "available_unverified_until_download" if blob_exists else "missing"
            )

        freshness = freshness_by_evidence.get(row.id)
        integrity["freshness_status"] = freshness.freshness_status if freshness else "not_assessed"
        if freshness:
            integrity["freshness_assessment"] = {
                "assessment_id": freshness.id,
                "policy_id": freshness.policy_id,
                "policy_version": freshness.policy_version,
                "assessed_at": freshness.assessed_at.isoformat(),
                "source_time": freshness.source_time.isoformat() if freshness.source_time else None,
                "source_time_kind": freshness.source_time_kind,
                "age_days": freshness.age_days,
                "rationale": freshness.rationale,
            }

        completeness = completeness_by_evidence.get(row.id)
        integrity["completeness_status"] = completeness.assessment_status if completeness else "not_assessed"
        if completeness:
            integrity["completeness_assessment"] = {
                "assessment_id": completeness.id,
                "policy_id": completeness.policy_id,
                "policy_version": completeness.policy_version,
                "assessed_at": completeness.assessed_at.isoformat(),
                "required_fields": list(completeness.required_fields or []),
                "satisfied_fields": list(completeness.satisfied_fields or []),
                "missing_fields": list(completeness.missing_fields or []),
                "assessment_basis": completeness.assessment_basis,
                "semantic_sufficiency": completeness.semantic_sufficiency,
                "rationale": completeness.rationale,
            }
        item["extra_metadata"]["source_integrity"] = integrity
        response.append(item)
    return response


def _persist_structured_medication_treatment_questions(
    db: Session,
    *,
    person_id: str,
    caregiver_id: str,
    event: CareEventModel,
    detail: dict,
) -> int:
    """Persist an evidence-linked professional clarification for explicit treatment-change reports."""
    medications = detail.get("medications")
    if not isinstance(medications, list) or not event.evidence_ids:
        return 0
    evidence_ids = list(dict.fromkeys(str(value) for value in event.evidence_ids if value))
    owned_evidence_ids = {
        str(row[0]) for row in db.query(EvidenceModel.id).filter(
            EvidenceModel.person_id == person_id,
            EvidenceModel.id.in_(evidence_ids),
        ).all()
    }
    if owned_evidence_ids != set(evidence_ids):
        return 0

    from app.services.care_continuity import _open_question_state, _record_open_question_revision

    created_or_updated = 0
    live_assertion_states = ("reported", "review_required", "accepted", "caregiver_reviewed")

    def normalize(value: Any) -> str:
        return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())

    for index, raw in enumerate(medications[:12]):
        if not isinstance(raw, dict):
            continue
        treatment_status = str(raw.get("status") or "").strip().casefold()
        if treatment_status not in {
            "treatment_changed", "discontinued", "stopped", "started",
            "dose_changed", "instructions_changed",
        }:
            continue
        medication_name = str(raw.get("medication_name") or raw.get("name") or "").strip()
        selected_id = str(raw.get("medication_id") or "").strip()
        medication_claims = []
        if selected_id:
            medication_claims = db.query(CareAssertion).filter(
                CareAssertion.person_id == person_id,
                CareAssertion.subject_type.in_(("medication", "medications")),
                CareAssertion.subject_id == selected_id,
                CareAssertion.assertion_kind == "current_state",
                CareAssertion.assertion_status.in_(live_assertion_states),
            ).all()
            if not medication_claims:
                selected_id = ""
        if not selected_id and medication_name:
            name_rows = db.query(CareAssertion).filter(
                CareAssertion.person_id == person_id,
                CareAssertion.subject_type.in_(("medication", "medications")),
                CareAssertion.field.in_(("medication_name", "name")),
                CareAssertion.assertion_kind == "current_state",
                CareAssertion.assertion_status.in_(live_assertion_states),
            ).all()
            matching_ids = {
                str(row.subject_id) for row in name_rows
                if normalize(row.asserted_value) == normalize(medication_name)
            }
            if len(matching_ids) == 1:
                selected_id = next(iter(matching_ids))
                medication_claims = [row for row in name_rows if str(row.subject_id) == selected_id]
        if selected_id:
            name_claim = next(
                (row for row in medication_claims if str(row.field).casefold() in {"medication_name", "name"}),
                None,
            )
            if name_claim and medication_name and normalize(name_claim.asserted_value) != normalize(medication_name):
                selected_id = ""
            elif not medication_name and name_claim:
                medication_name = str(name_claim.asserted_value or "").strip()
        subject_type = "medication" if selected_id else "medication_report"
        subject_id = selected_id or f"{event.id}:{index}"
        label = medication_name or "this medicine"
        if treatment_status in {"discontinued", "stopped"}:
            question_text = f"Was {label} stopped or discontinued, and what instructions should the care team follow now?"
        elif treatment_status == "started":
            question_text = f"What instructions were prescribed for {label}, and when should they take effect?"
        else:
            question_text = f"What are the current instructions for {label} after the reported treatment change?"
        rationale = (
            "A caregiver explicitly reported that medication treatment instructions changed. "
            "The current instruction must be confirmed before relying on the medication record."
        )
        dependency = (
            "Medication administration decisions depend on confirming the current instructions "
            "with the prescribing healthcare professional or pharmacist. This caregiver report "
            "does not itself establish a new prescription."
        )
        context_item = {
            "source_kind": "daily_capture_extraction",
            "source_id": str(event.id),
            "source_field": "medication_discontinuation" if treatment_status in {"discontinued", "stopped"} else "medication_start" if treatment_status == "started" else "treatment_change",
            "reported_change_kind": treatment_status,
            "reported_medication_name": medication_name or None,
            "medication_entry_index": index,
            "source_record_refs": [
                {"record_type": "care_event", "record_id": str(event.id)},
                *({"record_type": "evidence", "record_id": value} for value in evidence_ids),
            ],
            "necessity_assessment": {
                "necessity": "necessary",
                "necessity_rationale": rationale,
                "decision_dependency": dependency,
                "evidence_ids": evidence_ids,
            },
        }
        all_question_rows = db.query(OpenQuestion).filter(
            OpenQuestion.person_id == person_id,
            OpenQuestion.subject_type == subject_type,
            OpenQuestion.subject_id == subject_id,
            OpenQuestion.question == question_text,
        ).order_by(OpenQuestion.asked_at.desc()).all()
        already_recorded_for_source = any(
            isinstance(item, dict)
            and item.get("source_id") == str(event.id)
            and item.get("medication_entry_index") == index
            for row in all_question_rows
            for item in (row.context or [])
        )
        if already_recorded_for_source:
            continue
        existing_rows = [
            row for row in all_question_rows
            if row.status in {"open", "unresolved"}
        ]

        claim_id = None
        if selected_id:
            status_claims = [
                row for row in medication_claims
                if str(row.field).casefold() in {"medication_status", "status"}
            ]
            # A medication may already be held, paused, or discontinued. A new
            # report still needs to attach to its actual latest status assertion;
            # requiring "active" here silently orphaned later change reviews.
            status_claim = max(
                status_claims,
                key=lambda row: (
                    str(getattr(row, "recorded_at", None) or ""),
                    str(getattr(row, "id", "")),
                ),
                default=None,
            )
            claim_id = str(status_claim.id) if status_claim else None

        if existing_rows:
            existing = existing_rows[0]
            before_state = _open_question_state(existing)
            manual = db.info.setdefault("manual_care_state_revision_objects", set())
            manual.add(id(existing))
            try:
                existing.evidence_ids = list(dict.fromkeys(list(existing.evidence_ids or []) + evidence_ids))
                existing.context = list(existing.context or []) + [context_item]
                existing.intended_answerer_role = "professional"
                existing.intended_answerer_label = "Prescribing healthcare professional or pharmacist"
                existing.claim_id = existing.claim_id or claim_id
                existing.necessity = "necessary"
                existing.necessity_rationale = rationale
                existing.priority = Priority.HIGH
                _record_open_question_revision(
                    db, existing, before_state=before_state, change_kind="source_added",
                    actor="structured_daily_capture", changed_by_caregiver_id=caregiver_id,
                )
            finally:
                manual.discard(id(existing))
            created_or_updated += 1
            continue

        question = OpenQuestion(
            person_id=person_id,
            question=question_text,
            subject_type=subject_type,
            subject_id=subject_id,
            claim_id=claim_id,
            intended_answerer_role="professional",
            intended_answerer_label="Prescribing healthcare professional or pharmacist",
            necessity="necessary",
            necessity_rationale=rationale,
            status="open",
            priority=Priority.HIGH,
            evidence_ids=evidence_ids,
            context=[context_item],
            created_by_caregiver_id=caregiver_id,
        )
        manual = db.info.setdefault("manual_care_state_revision_objects", set())
        manual.add(id(question))
        try:
            db.add(question)
            db.flush()
            _record_open_question_revision(
                db, question, before_state=None, change_kind="created",
                actor="structured_daily_capture", changed_by_caregiver_id=caregiver_id,
            )
        finally:
            manual.discard(id(question))
        created_or_updated += 1
    return created_or_updated


def _daily_capture_reporter_attribution(payload: dict, caregiver: CaregiverModel):
    """Keep the original reporter distinct from the authenticated recorder."""
    kind = payload.get("reporter_kind", "unsure")
    allowed = {"self", "family_member", "healthcare_professional", "other", "unsure"}
    if not isinstance(kind, str) or kind not in allowed:
        raise HTTPException(status_code=422, detail="reporter_kind is invalid")
    label = payload.get("reporter_label")
    if label is not None and (not isinstance(label, str) or len(label) > 120):
        raise HTTPException(status_code=422, detail="reporter_label must be at most 120 characters")
    label = label.strip() if isinstance(label, str) else ""
    if kind == "self":
        return str(caregiver.id), caregiver.name or "Caregiver"
    defaults = {
        "family_member": "Another family member",
        "healthcare_professional": "A healthcare professional",
        "other": "Someone else",
        "unsure": "Not sure",
    }
    return None, label or defaults[kind]


def _normalize_legacy_daily_capture_payload(payload: dict) -> dict:
    """Normalize pre-notes Daily Care queue entries without trusting client source labels."""
    normalized = dict(payload)
    legacy_observation = normalized.get("observation")
    if legacy_observation is not None:
        if not isinstance(legacy_observation, str):
            raise HTTPException(status_code=422, detail="The saved note must be text.")
        current_notes = normalized.get("notes")
        if current_notes not in (None, "") and not isinstance(current_notes, str):
            raise HTTPException(status_code=422, detail="The saved note must be text.")
        if isinstance(current_notes, str) and current_notes.strip():
            if current_notes != legacy_observation:
                raise HTTPException(
                    status_code=422,
                    detail="The saved note changed while syncing. Keep one version and try again.",
                )
        else:
            normalized["notes"] = legacy_observation
        normalized.pop("observation", None)
    # Legacy clients supplied this label. Reporter and recorder identity are
    # derived from the authenticated session and server-side caregiver record.
    normalized.pop("source", None)
    return normalized


def _save_daily_capture_event(payload: dict, event_type: str, title: str, request: Request, db: Session):
    raw_payload = dict(payload)
    raw_detail = {
        key: value for key, value in raw_payload.items()
        if key not in {"person_id", "caregiver_id", "created_by_caregiver_id"}
    }
    payload = _normalize_legacy_daily_capture_payload(raw_payload)
    person_id = payload.get("person_id")
    caregiver_id = payload.get("caregiver_id") or payload.get("created_by_caregiver_id")
    if not isinstance(person_id, str) or not person_id.strip():
        raise HTTPException(status_code=422, detail="person_id is required")
    if not isinstance(caregiver_id, str) or not caregiver_id.strip():
        raise HTTPException(status_code=422, detail="caregiver_id is required")

    _require_session_scope(request, db, person_id, caregiver_id)
    _require_full_record_access(request)
    require_request_caregiver_permission(request, db, "add_evidence")
    capture_idempotency_key = payload.get("capture_idempotency_key")
    if capture_idempotency_key is not None and (
        not isinstance(capture_idempotency_key, str)
        or not 8 <= len(capture_idempotency_key) <= 128
    ):
        raise HTTPException(status_code=422, detail="capture_idempotency_key must contain 8 to 128 characters")
    # Serialize only retries carrying the same idempotency key. A row lock
    # on the care-recipient record blocks unrelated reads/writes while background
    # extraction or reconciliation touches that row, which can stall a caregiver
    # retry for minutes. PostgreSQL transaction-scoped advisory locks isolate the
    # retry key without locking the care record itself.
    quick_check_in = payload.get("quick_check_in")
    idempotency_lock_value = capture_idempotency_key
    if event_type == "quick_daily_checkin" and isinstance(quick_check_in, dict):
        idempotency_lock_value = quick_check_in.get("idempotency_key")
    if idempotency_lock_value and db.get_bind().dialect.name == "postgresql":
        lock_identity = (
            f"solenos-daily-capture:{person_id}:{caregiver_id}:{event_type}:{idempotency_lock_value}"
        )
        advisory_lock_key = int.from_bytes(
            hashlib.sha256(lock_identity.encode("utf-8")).digest()[:8],
            byteorder="big",
            signed=True,
        )
        db.execute(
            text("SELECT pg_advisory_xact_lock(:lock_key)"),
            {"lock_key": advisory_lock_key},
        )

    person = db.query(PersonModel).filter(PersonModel.id == person_id).first()
    if not person:
        raise HTTPException(status_code=404, detail="Person not found")
    caregiver = (
        db.query(CaregiverModel)
        .filter(CaregiverModel.id == caregiver_id, CaregiverModel.person_id == person_id)
        .first()
    )
    if not caregiver:
        raise HTTPException(status_code=403, detail="Caregiver is not linked to this care record")
    reported_by_caregiver_id, reported_by_label = _daily_capture_reporter_attribution(payload, caregiver)

    event_timezone = payload.get("occurred_at_timezone") or caregiver.timezone or "UTC"
    if not isinstance(event_timezone, str) or not event_timezone.strip() or len(event_timezone) > 80:
        raise HTTPException(status_code=422, detail="occurred_at_timezone must be a valid IANA time zone")
    try:
        ZoneInfo(event_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(status_code=422, detail="occurred_at_timezone must be a valid IANA time zone")

    supplied_event_time = payload.get("occurred_at")
    occurred_at_precision = payload.get("occurred_at_precision") or ("exact" if supplied_event_time not in (None, "") else "unknown")
    try:
        occurred_at = parse_occurred_at(supplied_event_time, occurred_at_precision, event_timezone)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    event_time_provenance = (
        "unknown" if occurred_at is None
        else "caregiver_reported_date" if occurred_at_precision == "date"
        else "caregiver_reported_approximate" if occurred_at_precision == "approximate"
        else "caregiver_reported_event_time"
    )

    # Keep the submitted structured fields intact in the event record. The
    # existing schema has no separate medication/vitals/scales tables yet.
    detail = {key: value for key, value in payload.items() if key not in {"person_id", "caregiver_id", "created_by_caregiver_id"}}
    if event_type in {"structured_daily_capture", "daily_care_entry"}:
        validation_error = structured_daily_capture_validation_error(detail)
        if validation_error:
            raise HTTPException(status_code=422, detail=validation_error)
    quick_check_in = detail.get("quick_check_in")
    capture_request_fingerprint = None
    if event_type in {"structured_daily_capture", "daily_care_entry"} and capture_idempotency_key:
        # Fingerprint the exact queued request shape before legacy field
        # normalization so retries from older installed clients remain idempotent.
        fingerprint_payload = {
            key: value for key, value in raw_detail.items()
            if key not in {"capture_idempotency_key", "capture_request_fingerprint"}
        }
        capture_request_fingerprint = hashlib.sha256(
            json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()
        # Use the indexed immutable evidence-ingestion key to reject changed
        # content before scanning event JSON or touching the extraction worker.
        # A reused key can never silently create a second care event.
        capture_ingestion_key = f"daily-capture:{caregiver_id}:{capture_idempotency_key}"[:128]
        existing_capture_evidence = db.query(EvidenceModel).filter(
            EvidenceModel.person_id == person_id,
            EvidenceModel.ingestion_key == capture_ingestion_key,
        ).first()
        if (
            existing_capture_evidence is not None
            and existing_capture_evidence.ingestion_request_sha256
            and existing_capture_evidence.ingestion_request_sha256 != capture_request_fingerprint
        ):
            raise HTTPException(status_code=409, detail="This Daily Care request key was already used for different content")
        existing_events = db.query(CareEventModel).filter(
            CareEventModel.person_id == person_id,
            CareEventModel.created_by_caregiver_id == caregiver_id,
            CareEventModel.event_type == event_type,
            CareEventModel.description.like(f'%"{capture_idempotency_key}"%'),
        ).all()
        for existing_event in existing_events:
            try:
                existing_detail = json.loads(existing_event.description or "{}")
            except (TypeError, ValueError):
                continue
            if existing_detail.get("capture_idempotency_key") != capture_idempotency_key:
                continue
            if existing_detail.get("capture_request_fingerprint") != capture_request_fingerprint:
                raise HTTPException(status_code=409, detail="This Daily Care request key was already used for different content")
            normalized_existing_detail = _normalize_legacy_daily_capture_payload(existing_detail)
            linked_evidence_ids = list(existing_event.evidence_ids or [])
            if not linked_evidence_ids:
                ingestion_key = f"daily-capture:{caregiver_id}:{capture_idempotency_key}"[:128]
                evidence = db.query(EvidenceModel).filter(
                    EvidenceModel.person_id == person_id,
                    EvidenceModel.ingestion_key == ingestion_key,
                ).first()
                if evidence is None:
                    source_payload = {
                        "original_capture": {
                            key: value for key, value in normalized_existing_detail.items()
                            if key not in {"capture_idempotency_key", "capture_request_fingerprint"}
                        }
                    }
                    evidence = EvidenceModel(
                        person_id=person_id,
                        type="note",
                        evidence_kind="caregiver_report",
                        epistemic_status="caregiver_reported",
                        source_text=json.dumps(source_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str),
                        uploaded_by_caregiver_id=caregiver_id,
                        reported_by_caregiver_id=reported_by_caregiver_id,
                        collected_by_caregiver_id=caregiver_id,
                        reported_by_label=reported_by_label,
                        source_type="caregiver_report",
                        origin_channel=event_type,
                        collection_method="caregiver_form",
                        time_provenance=existing_event.time_provenance or ("unknown" if existing_event.occurred_at is None else "legacy_unverified"),
                        occurred_at=existing_event.occurred_at,
                        occurred_at_precision=existing_event.occurred_at_precision or ("unknown" if existing_event.occurred_at is None else "legacy_unverified"),
                        occurred_at_timezone=existing_event.occurred_at_timezone,
                        ingestion_key=ingestion_key,
                        ingestion_request_sha256=capture_request_fingerprint,
                    )
                    db.add(evidence)
                    db.flush()
                linked_evidence_ids = [evidence.id]
                existing_event.evidence_ids = linked_evidence_ids
                db.commit()
                db.refresh(existing_event)
            structured_detail_count = 0
            structured_details_status = "not_applicable"
            if event_type in {"structured_daily_capture", "daily_care_entry"} and linked_evidence_ids and detail.get("capture_kind") != "natural_language_update":
                existing_source_evidence = db.query(EvidenceModel).filter(
                    EvidenceModel.person_id == person_id,
                    EvidenceModel.id == linked_evidence_ids[0],
                    EvidenceModel.uploaded_by_caregiver_id == caregiver_id,
                ).first()
                if existing_source_evidence is not None:
                    try:
                        clean_detail = {
                            key: value for key, value in normalized_existing_detail.items()
                            if key not in {"capture_idempotency_key", "capture_request_fingerprint"}
                        }
                        structured_detail_count = persist_structured_daily_capture_observations(
                            db,
                            person_id=person_id,
                            caregiver_id=caregiver_id,
                            evidence_id=existing_source_evidence.id,
                            source_event_id=existing_event.id,
                            source_text=existing_source_evidence.source_text or "",
                            detail=clean_detail,
                            reported_at=getattr(existing_event, "reported_at", None) or existing_event.recorded_at,
                            recorded_at=existing_source_evidence.ingested_at or existing_event.recorded_at,
                            occurred_at=existing_event.occurred_at,
                            occurred_at_precision=existing_event.occurred_at_precision,
                        )
                        db.commit()
                        structured_details_status = "verified" if structured_detail_count else "not_applicable"
                    except Exception:
                        db.rollback()
                        structured_details_status = "unavailable"
                        logger.exception("Could not backfill structured Daily Care details for event %s", existing_event.id)

            try:
                treatment_questions = _persist_structured_medication_treatment_questions(
                    db,
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    event=existing_event,
                    detail=normalized_existing_detail,
                )
                if treatment_questions:
                    db.commit()
            except Exception:
                db.rollback()
                logger.exception("Could not restore medication treatment questions for event %s", existing_event.id)
            db.refresh(existing_event)

            existing_analysis = (
                db.query(CaptureAnalysisModel)
                .filter(
                    CaptureAnalysisModel.person_id == person_id,
                    CaptureAnalysisModel.caregiver_id == caregiver_id,
                    CaptureAnalysisModel.source_event_id == existing_event.id,
                )
                .order_by(CaptureAnalysisModel.created_at.desc())
                .first()
            )
            existing_job = db.query(QwenBackgroundJob).filter(
                QwenBackgroundJob.person_id == person_id,
                QwenBackgroundJob.caregiver_id == caregiver_id,
                QwenBackgroundJob.workflow == "daily_capture_extraction",
                QwenBackgroundJob.source_event_ids_json == json.dumps([existing_event.id]),
            ).order_by(QwenBackgroundJob.created_at.desc()).first()
            existing_observations = (
                existing_analysis.candidates.get("observations", [])
                if existing_analysis and isinstance(existing_analysis.candidates, dict)
                else []
            )
            reviewable_candidates = [
                item for item in existing_observations
                if isinstance(item, dict)
                and item.get("review_status", "pending_review") in {
                    "pending_review", "corrected_pending_approval", "corrected_by_caregiver",
                }
            ]
            if (
                existing_analysis
                and existing_analysis.extraction_status == "available"
                and isinstance(existing_analysis.candidates, dict)
                and detail.get("capture_kind") != "natural_language_update"
            ):
                try:
                    persist_source_clarification_questions(
                        db,
                        person_id=person_id,
                        caregiver_id=caregiver_id,
                        source_kind="daily_capture_extraction",
                        source_record_type="care_event",
                        source_record_id=existing_event.id,
                        evidence_ids=linked_evidence_ids,
                        questions=existing_analysis.candidates.get("open_questions") or [],
                    )
                    db.commit()
                except Exception:
                    db.rollback()
                    logger.exception("Could not backfill saved Daily Care clarification questions for event %s", existing_event.id)
            replay_execution_status = (
                dict(existing_analysis.execution_status or {})
                if existing_analysis and isinstance(existing_analysis.execution_status, dict)
                else {
                    "source_preservation": "verified",
                    "evidence": "verified" if linked_evidence_ids else "not_applicable",
                    "extraction": (
                        "available" if existing_analysis and existing_analysis.extraction_status == "available"
                        else "failed"
                    ),
                    "assessment": "pending",
                    "review": "required" if reviewable_candidates else "not_required",
                    "reconciliation": "pending",
                    "longitudinal_retrieval": "not_verified",
                }
            )
            replay_execution_status["structured_details"] = structured_details_status
            return {
                "success": True,
                "id": existing_event.id,
                "event_type": existing_event.event_type,
                "recorded_at": existing_event.recorded_at,
                "evidence_ids": linked_evidence_ids,
                "structured_detail_count": structured_detail_count,
                "idempotent_replay": True,
                "qwen_extraction_status": daily_capture_extraction_status(existing_analysis, existing_job),
                "qwen_candidates": existing_analysis.candidates if existing_analysis else None,
                "qwen_analysis_id": existing_analysis.id if existing_analysis else None,
                "qwen_job_id": existing_job.id if existing_job else None,
                "qwen_processing_status": existing_job.status if existing_job else "unavailable",
                "qwen_review_required": bool(
                    existing_analysis
                    and existing_analysis.extraction_status == "available"
                    and reviewable_candidates
                ),
                "execution_status": replay_execution_status,
                "qwen_written_to_lcr": False,
            }
        detail["capture_request_fingerprint"] = capture_request_fingerprint
    if event_type == "quick_daily_checkin" and isinstance(quick_check_in, dict):
        idempotency_key = quick_check_in["idempotency_key"]
        fingerprint_payload = {
            "kind": quick_check_in.get("kind"),
            "selected_areas": quick_check_in.get("selected_areas"),
            "note": quick_check_in.get("note"),
            "notes": payload.get("notes"),
        }
        request_fingerprint = hashlib.sha256(
            json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        existing_events = db.query(CareEventModel).filter(
            CareEventModel.person_id == person_id,
            CareEventModel.created_by_caregiver_id == caregiver_id,
            CareEventModel.event_type == "quick_daily_checkin",
            CareEventModel.description.like(f'%"{idempotency_key}"%'),
        ).all()
        for existing_event in existing_events:
            try:
                existing_detail = json.loads(existing_event.description or "{}")
                existing_quick = existing_detail.get("quick_check_in", {})
            except (TypeError, ValueError):
                continue
            if existing_quick.get("idempotency_key") == idempotency_key:
                if existing_quick.get("request_fingerprint") != request_fingerprint:
                    raise HTTPException(status_code=409, detail="This check-in key was already used for different content")
                linked_evidence_ids = list(existing_event.evidence_ids or [])
                if not linked_evidence_ids:
                    ingestion_key = f"daily-checkin:{caregiver_id}:{idempotency_key}"[:128]
                    evidence = db.query(EvidenceModel).filter(
                        EvidenceModel.person_id == person_id,
                        EvidenceModel.ingestion_key == ingestion_key,
                    ).first()
                    if evidence is None:
                        source_payload = {
                            "original_notes": existing_detail.get("notes") or "",
                            "quick_check_in": {
                                key: value for key, value in existing_quick.items()
                                if key != "request_fingerprint"
                            },
                        }
                        evidence = EvidenceModel(
                            person_id=person_id,
                            type="note",
                            evidence_kind="caregiver_report",
                            epistemic_status="caregiver_reported",
                            source_text=json.dumps(source_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                            uploaded_by_caregiver_id=caregiver_id,
                            reported_by_caregiver_id=caregiver_id,
                            collected_by_caregiver_id=caregiver_id,
                            reported_by_label="Caregiver",
                            source_type="caregiver_report",
                            origin_channel="daily_care_quick_checkin",
                            collection_method="caregiver_check_in",
                            time_provenance=existing_event.time_provenance or event_time_provenance,
                            reported_at=datetime.fromisoformat(existing_quick["caregiver_reported_at"].replace("Z", "+00:00")),
                            occurred_at=existing_event.occurred_at,
                            occurred_at_precision=existing_event.occurred_at_precision or occurred_at_precision,
                            occurred_at_timezone=existing_event.occurred_at_timezone or event_timezone,
                            ingestion_key=ingestion_key,
                        )
                        db.add(evidence)
                        db.flush()
                    linked_evidence_ids = [evidence.id]
                    existing_event.evidence_ids = linked_evidence_ids
                    db.commit()
                    db.refresh(existing_event)
                return {
                    "success": True,
                    "id": existing_event.id,
                    "event_type": existing_event.event_type,
                    "recorded_at": existing_event.recorded_at,
                    "evidence_ids": linked_evidence_ids,
                    "idempotent_replay": True,
                }
        quick_check_in["request_fingerprint"] = request_fingerprint
    attached_medication_evidence_ids: list[str] = []
    if event_type in {"structured_daily_capture", "daily_care_entry"}:
        medications = detail.get("medications")
        if isinstance(medications, list):
            for medication in medications:
                if not isinstance(medication, dict):
                    continue
                raw_photo_id = medication.get("photo_evidence_id")
                raw_ingestion_key = medication.get("photo_ingestion_key")
                if raw_photo_id in (None, "") and raw_ingestion_key in (None, ""):
                    continue
                photo_filters = [
                    EvidenceModel.person_id == person_id,
                    EvidenceModel.type == "medication_photo",
                    (EvidenceModel.evidence_status.is_(None))
                    | (EvidenceModel.evidence_status != "deleted_by_caregiver"),
                ]
                if raw_photo_id not in (None, ""):
                    try:
                        photo_evidence_id = str(uuid.UUID(str(raw_photo_id)))
                    except (TypeError, ValueError, AttributeError) as exc:
                        raise HTTPException(
                            status_code=422,
                            detail="A medicine photo reference is invalid. Upload the photo again before saving this entry.",
                        ) from exc
                    photo_filters.append(EvidenceModel.id == photo_evidence_id)
                if raw_ingestion_key not in (None, ""):
                    if not isinstance(raw_ingestion_key, str) or len(raw_ingestion_key) > 128:
                        raise HTTPException(
                            status_code=422,
                            detail="A medicine photo reference is invalid. Upload the photo again before saving this entry.",
                        )
                    photo_filters.append(EvidenceModel.ingestion_key == raw_ingestion_key)
                photo_evidence = db.query(EvidenceModel).filter(*photo_filters).with_for_update().first()
                if photo_evidence is None:
                    raise HTTPException(
                        status_code=422,
                        detail="A medicine photo must reach SolenOS before adding the medication entry.",
                    )
                photo_blob = db.query(EvidenceUpload.evidence_id).filter(
                    EvidenceUpload.evidence_id == photo_evidence.id,
                    EvidenceUpload.person_id == person_id,
                ).with_for_update().first()
                if photo_blob is None:
                    raise HTTPException(
                        status_code=422,
                        detail="A medicine photo must be fully saved before adding the medication entry.",
                    )
                medication["photo_evidence_id"] = photo_evidence.id
                medication.pop("photo_ingestion_key", None)
                attached_medication_evidence_ids.append(photo_evidence.id)

    evidence = None
    if event_type == "quick_daily_checkin" and isinstance(quick_check_in, dict):
        # Keep the original caregiver report as append-only source evidence.
        # This records provenance; it does not verify the reported care state.
        source_payload = {
            "original_notes": payload.get("notes") or "",
            "quick_check_in": {
                key: value for key, value in quick_check_in.items()
                if key != "request_fingerprint"
            },
        }
        evidence = EvidenceModel(
            person_id=person_id,
            type="note",
            evidence_kind="caregiver_report",
            epistemic_status="caregiver_reported",
            source_text=json.dumps(source_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_caregiver_id=reported_by_caregiver_id,
            collected_by_caregiver_id=caregiver_id,
            reported_by_label=reported_by_label,
            source_type="caregiver_report",
            origin_channel="daily_care_quick_checkin",
            collection_method="caregiver_check_in",
            time_provenance=event_time_provenance,
            reported_at=datetime.fromisoformat(quick_check_in["caregiver_reported_at"].replace("Z", "+00:00")),
            occurred_at=occurred_at,
            occurred_at_precision=occurred_at_precision,
            occurred_at_timezone=event_timezone,
            ingestion_key=f"daily-checkin:{caregiver_id}:{quick_check_in['idempotency_key']}"[:128],
        )
        db.add(evidence)
        db.flush()
    elif event_type in {"structured_daily_capture", "daily_care_entry"}:
        # Ordinary Daily Care captures need the same durable source lineage as
        # quick check-ins. Preserve the submitted fields verbatim as caregiver
        # report evidence; this does not verify the reported care state.
        evidence = EvidenceModel(
            person_id=person_id,
            type="note",
            evidence_kind="caregiver_report",
            epistemic_status="caregiver_reported",
            source_text=json.dumps(
                {
                    "original_capture": {
                        key: value for key, value in detail.items()
                        if key not in {"capture_idempotency_key", "capture_request_fingerprint"}
                    }
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ),
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_caregiver_id=reported_by_caregiver_id,
            collected_by_caregiver_id=caregiver_id,
            reported_by_label=reported_by_label,
            source_type="caregiver_report",
            origin_channel=event_type,
            collection_method="caregiver_form",
            time_provenance=event_time_provenance,
            occurred_at=occurred_at,
            occurred_at_precision=occurred_at_precision,
            occurred_at_timezone=event_timezone,
            ingestion_key=(
                f"daily-capture:{caregiver_id}:{capture_idempotency_key}"[:128]
                if capture_idempotency_key else None
            ),
            ingestion_request_sha256=capture_request_fingerprint,
        )
        db.add(evidence)
        db.flush()
    linked_evidence_ids = [evidence.id] if evidence is not None else []
    linked_evidence_ids.extend(attached_medication_evidence_ids)
    linked_evidence_ids = list(dict.fromkeys(linked_evidence_ids))

    event = CareEventModel(
        person_id=person_id,
        event_type=event_type,
        status="recorded",
        occurred_at=occurred_at,
        occurred_at_precision=occurred_at_precision,
        occurred_at_timezone=event_timezone,
        title=title,
        description=json.dumps(detail, ensure_ascii=False, default=str),
        evidence_ids=linked_evidence_ids,
        created_by_caregiver_id=caregiver_id,
        time_provenance=event_time_provenance,
        tags=["daily_capture"],
    )
    db.add(event)
    db.flush()
    if evidence is not None:
        event.evidence_ids = linked_evidence_ids
    # Verify the source event exists in this transaction, then record the
    # caregiver-authored save through the shared CUAF execution gateway.
    db.flush()
    persisted_event = db.query(event.__class__.id).filter(
        event.__class__.id == event.id,
        event.__class__.person_id == person_id,
    ).first()
    if persisted_event is None:
        logger.error("Daily Care source event verification failed after flush.")
        raise HTTPException(status_code=503, detail="The Daily Care capture could not be verified.")
    governed_capture = record_caregiver_authored_operation(
        db, person_id=person_id, caregiver_id=caregiver_id,
        channel="daily_care", intent="save_caregiver_report",
        operation="daily.capture",
        source_text=f"Caregiver explicitly submitted a Daily Care capture ({event_type}).",
        payload={"event_id": event.id, "event_type": event_type, "evidence_ids": linked_evidence_ids},
        idempotency_key="daily-care-capture:" + str(event.id),
        result={"care_event_id": event.id},
        context_status="not_required", execute_now=True,
    )
    if not governed_capture.get("execution") or governed_capture["execution"].status != "verified":
        execution = governed_capture.get("execution")
        logger.error(
            "CUAF did not verify Daily Care capture: status=%s failure_code=%s",
            getattr(execution, "status", None),
            getattr(execution, "failure_code", None),
        )
        raise HTTPException(status_code=503, detail="CUAF could not verify the Daily Care save.")
    # A submitted Daily Care form is the caregiver's explicit instruction to
    # preserve their original report. This audit does not promote AI extraction
    # or a derived assertion into the LCR.
    db.add(CuafAuditEvent(
        person_id=person_id, caregiver_id=caregiver_id,
        event_type="daily_care.capture", outcome="saved_as_caregiver_report",
        policy_version=CUAF_POLICY_VERSION,
        details={
            "source_record_type": "care_event",
            "source_record_id": event.id,
            "event_type": event_type,
            "evidence_ids": linked_evidence_ids,
            "authorization_basis": "caregiver_submitted_save_action",
        },
    ))
    db.commit()
    db.refresh(event)
    try:
        treatment_questions = _persist_structured_medication_treatment_questions(
            db,
            person_id=person_id,
            caregiver_id=caregiver_id,
            event=event,
            detail=detail,
        )
        if treatment_questions:
            db.commit()
    except Exception:
        db.rollback()
        logger.exception("Could not persist medication treatment questions for event %s", event.id)
    db.refresh(event)
    # The event is the primary user-requested write. Learning telemetry is
    # secondary and must not make a committed capture look unsaved, which could
    # prompt a caregiver to retry and create duplicate entries.
    learning_pipeline_status = "available"
    try:
        _log_and_learn(
            db,
            person_id,
            event_type,
            title,
            "care_event",
            source_id=event.id,
            caregiver_id=caregiver_id,
        )
    except Exception:
        db.rollback()
        learning_pipeline_status = "unavailable"

    # Extraction reads the saved evidence row, not the browser request body.
    natural_language_update = (
        event_type in {"daily_care_entry", "structured_daily_capture"}
        and detail.get("capture_kind") == "natural_language_update"
        and isinstance(detail.get("notes"), str)
    )
    # The extractor must read the caregiver's actual sentence, not the JSON
    # envelope used to persist the complete original capture and its metadata.
    source_text = (
        detail["notes"]
        if natural_language_update
        else evidence.source_text if evidence is not None
        else (event.description or "")
    )[:12_000]
    # Some legacy capture paths populate the event's evidence_ids but leave the
    # local Evidence object unset. Resolve the persisted source before deciding
    # whether background processing can be queued; never fall through to
    # synchronous model inference after the caregiver's save has committed.
    if evidence is None and event.evidence_ids:
        evidence = db.query(EvidenceModel).filter(
            EvidenceModel.person_id == person_id,
            EvidenceModel.id == str(event.evidence_ids[0]),
        ).first()

    structured_detail_count = 0
    structured_details_status = "not_applicable"
    if event_type in {"structured_daily_capture", "daily_care_entry"} and evidence is not None and not natural_language_update:
        try:
            structured_detail_count = persist_structured_daily_capture_observations(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                evidence_id=evidence.id,
                source_event_id=event.id,
                source_text=evidence.source_text or "",
                detail=detail,
                reported_at=getattr(event, "reported_at", None) or event.recorded_at,
                recorded_at=evidence.ingested_at or event.recorded_at,
                occurred_at=event.occurred_at,
                occurred_at_precision=event.occurred_at_precision,
                occurred_at_timezone=event.occurred_at_timezone,
            )
            db.commit()
            structured_details_status = "verified" if structured_detail_count else "not_applicable"
        except Exception:
            db.rollback()
            structured_details_status = "unavailable"
            logger.exception("Could not persist structured Daily Care details for event %s", event.id)

    if evidence is not None:
        # The caregiver-facing save ends after the event, evidence, analysis
        # placeholder and durable work item commit. Extraction, clarification,
        # Delta reconciliation and projection verification run in the worker.
        execution_status = {
            "source_preservation": "verified",
            "evidence": "verified",
            "structured_details": structured_details_status,
            "extraction": "queued",
            "assessment": "pending",
            "review": "pending" if natural_language_update else "required",
            "reconciliation": "pending",
            "longitudinal_retrieval": "not_verified",
        }
        try:
            queue_available = (
                inspect(db.get_bind()).has_table("qwen_background_jobs")
                and inspect(db.get_bind()).has_table("qwen_job_events")
            )
        except Exception:
            logger.exception("Could not verify the Daily Care background queue for saved event %s", event.id)
            queue_available = False
        if queue_available:
            try:
                analysis = persist_capture_analysis(
                    db,
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    source_event_id=event.id,
                    source_evidence_id=evidence.id,
                    source_text=source_text,
                    extraction_status="queued",
                    candidates={"observations": [], "open_questions": []},
                    execution_status=execution_status,
                    commit=False,
                )
                job = QwenBackgroundJob(
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    task_text="Extract source-grounded observations from the saved Daily Care report.",
                    context_text=json.dumps({
                        "capture_mode": "natural_language_update" if natural_language_update else "structured_capture",
                        "event_type": event_type,
                        "originating_request_id": getattr(request.state, "request_id", None),
                    }),
                    evidence_ids_json=json.dumps([evidence.id]),
                    workflow="daily_capture_extraction",
                    status="queued",
                    source_event_ids_json=json.dumps([event.id]),
                    source_evidence_ids_json=json.dumps([evidence.id]),
                )
                db.add(job)
                db.flush()
                db.add(QwenJobEvent(
                    job_id=job.id,
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    event_type="job_queued",
                    from_status=None,
                    to_status="queued",
                    metadata_json={
                        "workflow": "daily_capture_extraction",
                        "source_event_id": event.id,
                        "source_evidence_id": evidence.id,
                        "source_preserved": True,
                        "capture_mode": "natural_language_update" if natural_language_update else "structured_capture",
                        "written_to_lcr": False,
                        "request_id": getattr(request.state, "request_id", None),
                    },
                ))
                db.commit()
                db.refresh(analysis)
                db.refresh(job)
                return {
                    "success": True,
                    "id": event.id,
                    "change_intelligence_status": "pending",
                    "care_continuity_execution": None,
                    "execution_status": execution_status,
                    "event_type": event.event_type,
                    "recorded_at": event.recorded_at,
                    "evidence_ids": list(event.evidence_ids or []),
                    "structured_detail_count": structured_detail_count,
                    "idempotent_replay": False if capture_idempotency_key else None,
                    "learning_pipeline_status": learning_pipeline_status,
                    "qwen_extraction_status": "queued",
                    "qwen_candidates": None,
                    "qwen_analysis_id": analysis.id,
                    "qwen_job_id": job.id,
                    "qwen_processing_status": "queued",
                    "qwen_review_required": not natural_language_update,
                    "qwen_written_to_lcr": False,
                }
            except Exception:
                db.rollback()
                logger.exception("Could not queue Daily Care processing for saved event %s", event.id)
        # Never fall back to synchronous model work after a queue failure. The
        # source event/evidence are already committed and must remain usable.
        execution_status.update({
            "extraction": "unavailable",
            "assessment": "not_applicable",
            "reconciliation": "not_run",
        })
        try:
            analysis = persist_capture_analysis(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                source_event_id=event.id,
                source_evidence_id=evidence.id,
                source_text=source_text,
                extraction_status="unavailable",
                candidates={"observations": [], "open_questions": []},
                execution_status=execution_status,
                commit=True,
            )
            analysis_id = analysis.id
        except Exception:
            db.rollback()
            logger.exception("Could not persist unavailable Daily Care processing state for event %s", event.id)
            analysis_id = None
        return {
            "success": True,
            "id": event.id,
            "change_intelligence_status": "unavailable",
            "care_continuity_execution": None,
            "execution_status": execution_status,
            "event_type": event.event_type,
            "recorded_at": event.recorded_at,
            "evidence_ids": list(event.evidence_ids or []),
            "structured_detail_count": structured_detail_count,
            "idempotent_replay": False if capture_idempotency_key else None,
            "learning_pipeline_status": learning_pipeline_status,
            "qwen_extraction_status": "unavailable",
            "qwen_candidates": None,
            "qwen_analysis_id": analysis_id,
            "qwen_job_id": None,
            "qwen_processing_status": "unavailable",
            "qwen_review_required": False,
            "qwen_written_to_lcr": False,
        }

    qwen_status = "unavailable"
    qwen_candidates = None
    try:
        qwen_candidates = extract_review_candidates(
            source_text,
            source_event_id=event.id,
            source_evidence_id=evidence.id if evidence is not None else None,
            workflow_id="daily_capture",
            audit_context={
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "request_id": getattr(getattr(request, "state", None), "request_id", None),
            },
        )
        qwen_status = "available"
    except Exception:
        logger.exception("Daily Care extraction failed after durable source save %s", event.id)

    observations = (
        qwen_candidates.get("observations", [])
        if isinstance(qwen_candidates, dict)
        else []
    )
    if natural_language_update and qwen_status == "available" and evidence is not None:
        try:
            persisted_observation_count = persist_source_grounded_daily_observations(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                evidence_id=evidence.id,
                source_event_id=event.id,
                source_text=source_text,
                candidates=qwen_candidates,
                reported_at=event.recorded_at,
                occurred_at=event.occurred_at,
                occurred_at_precision=event.occurred_at_precision,
                occurred_at_timezone=event.occurred_at_timezone,
            )
            db.commit()
            for candidate in observations:
                if isinstance(candidate, dict):
                    candidate["review_status"] = "pending_review"
            assessment_status = "available" if persisted_observation_count else "not_applicable"
        except Exception:
            db.rollback()
            assessment_status = "failed"
            logger.exception(
                "Could not preserve source-grounded Daily Care observations for event %s",
                event.id,
            )
    else:
        assessment_status = "pending" if qwen_status == "available" else "failed"

    stage_statuses = {
        "extraction": "available" if qwen_status == "available" else "failed",
        "assessment": assessment_status,
        "review": "required" if observations else "not_required",
    }
    execution_status = {
        "source_preservation": "verified",
        "evidence": "verified" if evidence is not None else "not_applicable",
        **stage_statuses,
        "reconciliation": "pending",
        "longitudinal_retrieval": "not_verified",
    }

    analysis_id = None
    analysis_persisted = False
    try:
        analysis = persist_capture_analysis(
            db,
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_event_id=event.id,
            source_evidence_id=evidence.id if evidence is not None else None,
            source_text=source_text,
            extraction_status=qwen_status,
            candidates=qwen_candidates if qwen_status == "available" else None,
            execution_status=execution_status,
            commit=True,
        )
        analysis_id = analysis.id
        analysis_persisted = True
    except Exception:
        db.rollback()
        logger.exception("Could not persist Daily Care extraction review for event %s", event.id)

    execution = None
    change_intelligence_status = "unavailable"
    try:
        if qwen_status == "available" and isinstance(qwen_candidates, dict):
            persist_source_clarification_questions(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                source_kind="daily_capture_extraction",
                source_record_type="care_event",
                source_record_id=event.id,
                evidence_ids=[evidence.id] if evidence is not None else [],
                questions=(
                    []
                    if natural_language_update
                    else qwen_candidates.get("open_questions") or []
                ),
            )
            # Persist source-linked questions independently of later Delta/
            # change-intelligence work; a reconciliation failure must not erase them.
            db.commit()
        execution = execute_care_continuity_reconciliation(
            db,
            person_id,
            workflow=event_type,
            source_caregiver_id=caregiver_id,
            source_event_id=event.id,
            source_evidence_id=evidence.id if evidence is not None else None,
            stage_statuses=stage_statuses,
        )
        execution_status = dict(execution["stages"])
        if analysis_persisted and analysis_id:
            persisted_analysis = db.query(CaptureAnalysisModel).filter(
                CaptureAnalysisModel.id == analysis_id,
                CaptureAnalysisModel.person_id == person_id,
                CaptureAnalysisModel.caregiver_id == caregiver_id,
            ).first()
            if persisted_analysis is not None:
                persisted_analysis.execution_status = dict(execution_status)
                db.add(persisted_analysis)
        db.commit()
        execution["stages"]["transaction"] = "committed"
        if execution.get("lifecycle_status") == "completed_in_caller_transaction":
            execution["stages"]["reconciliation"] = "committed"
            execution["lifecycle_status"] = "committed"
        change_intelligence_status = (
            "degraded" if execution.get("lifecycle_status") == "degraded_in_caller_transaction"
            else "available"
        )
        try:
            projection = build_lcr_context(
                db,
                person_id,
                caregiver_id=caregiver_id,
                limit_per_source=1,
            )
            retrieval_status = (
                "available"
                if not projection.get("missing_required_sources")
                else "unavailable"
            )
        except Exception:
            retrieval_status = "unavailable"
        execution["stages"]["longitudinal_retrieval"] = retrieval_status
        execution_status["longitudinal_retrieval"] = retrieval_status
        if analysis_persisted and analysis_id:
            try:
                persisted_analysis = db.query(CaptureAnalysisModel).filter(
                    CaptureAnalysisModel.id == analysis_id,
                    CaptureAnalysisModel.person_id == person_id,
                    CaptureAnalysisModel.caregiver_id == caregiver_id,
                ).first()
                if persisted_analysis is not None:
                    persisted_analysis.execution_status = dict(execution_status)
                    db.add(persisted_analysis)
                    db.commit()
            except Exception:
                db.rollback()
                logger.exception("Could not persist retrieval status for event %s", event.id)
    except Exception:
        db.rollback()
        execution_status = {
            "source_preservation": "verified",
            "evidence": "verified" if evidence is not None else "not_applicable",
            **stage_statuses,
            "reconciliation": "failed",
            "longitudinal_retrieval": "unavailable",
        }
        change_intelligence_status = "unavailable"
        logger.exception(
            "Shared care-continuity execution failed after durable capture event %s",
            event.id,
        )
        try:
            failed_analysis = (
                db.query(CaptureAnalysisModel)
                .filter(
                    CaptureAnalysisModel.id == analysis_id,
                    CaptureAnalysisModel.person_id == person_id,
                    CaptureAnalysisModel.caregiver_id == caregiver_id,
                )
                .first()
                if analysis_id else None
            )
            if failed_analysis is not None:
                failed_analysis.execution_status = dict(execution_status)
                db.add(failed_analysis)
                db.commit()
        except Exception:
            db.rollback()
            logger.exception("Could not persist failed execution status for event %s", event.id)

    return {
        "success": True,
        "id": event.id,
        "change_intelligence_status": change_intelligence_status,
        "care_continuity_execution": execution,
        "execution_status": execution_status,
        "event_type": event.event_type,
        "recorded_at": event.recorded_at,
        "evidence_ids": list(event.evidence_ids or []),
        "idempotent_replay": False if capture_idempotency_key else None,
        "learning_pipeline_status": learning_pipeline_status,
        "qwen_extraction_status": qwen_status,
        "qwen_candidates": qwen_candidates,
        "qwen_analysis_id": analysis_id,
        "qwen_review_required": execution_status["review"] == "required",
        "qwen_written_to_lcr": False,
    }


def _validate_quick_check_in(payload: dict) -> None:
    quick = payload.get("quick_check_in")
    if not isinstance(quick, dict) or quick.get("schema_version") != 1:
        raise HTTPException(status_code=422, detail="quick_check_in must use schema version 1")

    kind = quick.get("kind")
    if not isinstance(kind, str) or kind not in {"same_as_usual", "change", "concern", "care_completed", "uncertain"}:
        raise HTTPException(status_code=422, detail="quick_check_in kind is invalid")

    allowed_areas = (
        QUICK_CHECK_IN_COMPLETED_CARE_AREAS
        if kind == "care_completed"
        else QUICK_CHECK_IN_CARE_AREAS
    )
    selected_areas = quick.get("selected_areas")
    # A check-in is an overall caregiver impression, not a domain-by-domain
    # assessment. All three supported impressions may be recorded without
    # selecting care areas; an empty selection must never imply those areas
    # were assessed or unchanged.
    overall_impression_only = (
        kind in {"same_as_usual", "change", "uncertain"}
        and selected_areas == []
        and quick.get("scope") == "overall_impression_only"
    )
    if not overall_impression_only and (
        not isinstance(selected_areas, list)
        or not selected_areas
        or len(selected_areas) > 7
        or any(not isinstance(area, str) or area not in allowed_areas for area in selected_areas)
        or len(set(selected_areas)) != len(selected_areas)
    ):
        raise HTTPException(status_code=422, detail="quick_check_in must contain valid, unique selected areas")

    if not overall_impression_only and quick.get("scope") != "selected_areas_only":
        raise HTTPException(status_code=422, detail="quick_check_in scope must be selected_areas_only")
    if quick.get("epistemic_status") != "caregiver_reported":
        raise HTTPException(status_code=422, detail="quick_check_in must be marked caregiver_reported")

    note = quick.get("note")
    if note is not None and (not isinstance(note, str) or len(note) > 2000):
        raise HTTPException(status_code=422, detail="quick_check_in note must be at most 2000 characters")
    idempotency_key = quick.get("idempotency_key")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 128:
        raise HTTPException(status_code=422, detail="quick_check_in idempotency_key is required and must be at most 128 characters")

    reported_at = quick.get("caregiver_reported_at")
    if not isinstance(reported_at, str) or not reported_at.strip():
        raise HTTPException(status_code=422, detail="quick_check_in caregiver_reported_at is required")
    try:
        parsed_reported_at = datetime.fromisoformat(reported_at.replace("Z", "+00:00"))
        if parsed_reported_at.tzinfo is None or parsed_reported_at.utcoffset() is None:
            raise ValueError("Timezone offset is required")
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="quick_check_in caregiver_reported_at must include a timezone offset")


@router.post("/daily/log")
def create_structured_daily_log(payload: dict, request: Request, db: Session = Depends(get_db)):
    if "quick_check_in" in payload:
        _validate_quick_check_in(payload)
        return _save_daily_capture_event(payload, "quick_daily_checkin", "Quick daily check-in", request, db)
    return _save_daily_capture_event(payload, "structured_daily_capture", "Structured daily capture", request, db)


@router.post("/daily-care/entries")
def create_daily_care_entry(payload: dict, request: Request, db: Session = Depends(get_db)):
    return _save_daily_capture_event(payload, "daily_care_entry", "Daily care entry", request, db)


@router.post("/events", response_model=CareEventSchema)
def create_event(event: CareEventCreate, request: Request, db: Session = Depends(get_db)):
    # This legacy event-ingestion route is still reachable by clients. Bind it
    # to the same server-issued person+caregiver capability as Daily Care.
    _require_session_scope(request, db, event.person_id, event.created_by_caregiver_id)
    _require_full_record_access(request)
    require_request_caregiver_permission(request, db, "add_evidence")
    _require_person_and_linked_caregiver(
        db, event.person_id, event.created_by_caregiver_id
    )

    precision = event.occurred_at_precision or ("exact" if event.occurred_at is not None else "unknown")
    if precision == "legacy_unverified":
        raise HTTPException(status_code=422, detail="legacy_unverified is reserved for historical records.")
    timezone_name = event.occurred_at_timezone or "UTC"
    try:
        if precision == "date":
            if event.occurred_at is None:
                raise ValueError("occurred_at is required when precision is date")
            if any((event.occurred_at.hour, event.occurred_at.minute, event.occurred_at.second, event.occurred_at.microsecond)):
                raise ValueError("Date precision must not include a time of day")
            event_time_value = event.occurred_at.date().isoformat()
        elif precision in {"exact", "approximate"}:
            if event.occurred_at is None:
                raise ValueError("occurred_at is required when precision is exact or approximate")
            parsed = event.occurred_at
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                parsed = parsed.replace(tzinfo=ZoneInfo(timezone_name))
            event_time_value = parsed.isoformat()
        elif precision == "unknown":
            if event.occurred_at is not None:
                raise ValueError("An unknown event time cannot include occurred_at")
            event_time_value = None
        else:
            raise ValueError("Unsupported occurred_at_precision")
        normalized_event_time = parse_occurred_at(event_time_value, precision, timezone_name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    ingestion_key = event.ingestion_key
    request_fingerprint = None
    if ingestion_key:
        canonical_payload = event.model_dump(exclude={"ingestion_key"})
        request_fingerprint = hashlib.sha256(
            json.dumps(
                canonical_payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        existing = db.query(CareEventModel).filter(
            CareEventModel.person_id == event.person_id,
            CareEventModel.ingestion_key == ingestion_key,
        ).first()
        if existing is not None:
            if (
                existing.created_by_caregiver_id == event.created_by_caregiver_id
                and existing.ingestion_request_sha256 == request_fingerprint
            ):
                return existing
            raise HTTPException(
                status_code=409,
                detail="This event retry key was already used for different content or ownership.",
            )

    evidence_ids = list(dict.fromkeys(event.evidence_ids or []))
    if len(evidence_ids) > 100:
        raise HTTPException(status_code=422, detail="An event may reference at most 100 evidence items.")
    if evidence_ids:
        owned_evidence_ids = {
            row[0]
            for row in db.query(EvidenceModel.id).filter(
                EvidenceModel.person_id == event.person_id,
                EvidenceModel.id.in_(evidence_ids),
                (EvidenceModel.evidence_status.is_(None))
                | (EvidenceModel.evidence_status != "deleted_by_caregiver"),
            ).all()
        }
        if owned_evidence_ids != set(evidence_ids):
            raise HTTPException(
                status_code=422,
                detail="Every referenced evidence item must be available in this care record.",
            )

    event_payload = event.model_dump(exclude={"ingestion_key"})
    event_payload["occurred_at"] = normalized_event_time
    event_payload["occurred_at_precision"] = precision
    event_payload["occurred_at_timezone"] = timezone_name
    event_payload["time_provenance"] = (
        "caregiver_reported_event_time" if precision == "exact"
        else "caregiver_reported_approximate" if precision == "approximate"
        else "caregiver_reported_date" if precision == "date"
        else "unknown"
    )
    event_payload["ingestion_key"] = ingestion_key
    event_payload["ingestion_request_sha256"] = request_fingerprint
    db_event = CareEventModel(**event_payload)
    db.add(db_event)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if ingestion_key:
            existing = db.query(CareEventModel).filter(
                CareEventModel.person_id == event.person_id,
                CareEventModel.ingestion_key == ingestion_key,
            ).first()
            if existing is not None and (
                existing.created_by_caregiver_id == event.created_by_caregiver_id
                and existing.ingestion_request_sha256 == request_fingerprint
            ):
                return existing
            if existing is not None:
                raise HTTPException(
                    status_code=409,
                    detail="This event retry key was already used for different content or ownership.",
                ) from exc
        raise
    db.refresh(db_event)

    # The care event is the user-requested write. Learning and reconciliation
    # are secondary work and must not turn a committed event into an HTTP error.
    try:
        _log_and_learn(
            db,
            db_event.person_id,
            "event_recorded",
            f"Recorded {event.event_type}: {event.title}",
            "event",
            source_id=db_event.id,
            caregiver_id=event.created_by_caregiver_id,
        )
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Learning pipeline failed after durable care event %s", db_event.id)

    try:
        # Reuse the source-lineage coordinator for ordinary event writes too.
        # This persists a workflow receipt and applies the same person/event/
        # evidence ownership checks used by corrections and reviewed documents.
        execute_care_continuity_reconciliation(
            db,
            db_event.person_id,
            workflow="care_event_recorded",
            # The event author and evidence uploader may legitimately differ
            # across collaborating caregivers. Let the coordinator infer one
            # author only when all persisted sources agree.
            source_event_id=db_event.id,
            source_evidence_ids=evidence_ids,
            reference_time=normalized_event_time,
        )
        db.commit()
    except Exception:
        db.rollback()
        logger.exception(
            "Change intelligence reconciliation failed after durable care event %s",
            db_event.id,
        )

    # Refresh after any secondary rollback so response serialization reads the
    # already-committed event, not an expired ORM instance.
    db.refresh(db_event)
    return db_event


@router.get("/events/{person_id}", response_model=List[CareEventSchema])
def list_events(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)
    _require_full_record_access(request)
    require_request_caregiver_permission(request, db, "view_lcr")
    return (
        db.query(CareEventModel)
        .filter(CareEventModel.person_id == person_id)
        .order_by(CareEventModel.occurred_at.desc().nullslast(), CareEventModel.recorded_at.desc().nullslast())
        .all()
    )


@router.post("/insights", response_model=InsightSchema)
def create_insight(insight: InsightCreate, request: Request, db: Session = Depends(get_db)):
    session = _require_session_scope(request, db, insight.person_id)
    _require_full_record_access(request)
    require_caregiver_permission(db, session.person_id, session.caregiver_id, "add_evidence")
    person = db.query(PersonModel).filter(PersonModel.id == insight.person_id).first()
    if not person:
        raise HTTPException(status_code=404, detail="Person not found")
    if not insight.evidence_ids:
        raise HTTPException(
            status_code=400, detail="Insight must link to at least one evidence item"
        )
    evidence = (
        db.query(EvidenceModel)
        .filter(
            EvidenceModel.id.in_(insight.evidence_ids),
            EvidenceModel.person_id == insight.person_id,
        )
        .all()
    )
    found_ids = {item.id for item in evidence}
    missing_or_foreign_ids = sorted(set(insight.evidence_ids) - found_ids)
    if missing_or_foreign_ids:
        raise HTTPException(
            status_code=422,
            detail="Every evidence item must exist and belong to the same care record",
        )
    db_insight = InsightModel(**insight.model_dump())
    db.add(db_insight)
    db.commit()
    db.refresh(db_insight)
    try:
        _log_and_learn(
            db,
            db_insight.person_id,
            "insight_created",
            f"Created insight: {insight.title}",
            "insight",
            source_id=db_insight.id,
        )
    except Exception:
        # The insight is already committed. Secondary learning must not make
        # the caller believe the write failed and retry it as a duplicate.
        db.rollback()
        logger.exception("Learning pipeline failed after durable insight %s", db_insight.id)
    db.refresh(db_insight)
    return db_insight


@router.get("/insights/{person_id}", response_model=List[InsightSchema])
def list_insights(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)
    _require_full_record_access(request)
    return (
        db.query(InsightModel)
        .filter(InsightModel.person_id == person_id, InsightModel.is_active)
        .order_by(InsightModel.created_at.desc())
        .all()
    )


def _reassess_correction_follow_ups(db: Session, correction_row: CorrectionModel) -> int:
    """Flag directly linked open follow-ups for review without closing them."""
    open_states = {
        "open", "waiting", "deferred", "blocked",
        "review_abandoned", "pending_closure_verification",
    }
    rows = (
        db.query(OpenLoopRecord)
        .filter(
            OpenLoopRecord.person_id == correction_row.person_id,
            OpenLoopRecord.status.in_(open_states),
        )
        .with_for_update()
        .all()
    )
    now = datetime.now(timezone.utc)
    changed = 0
    event_key_prefix = f"correction:{correction_row.id}:open-loop:"
    for loop in rows:
        linked = (
            str(loop.source_type or "") == str(correction_row.target_type)
            and str(loop.source_id or "") == str(correction_row.target_id)
        )
        if not linked:
            for item in (loop.evidence or []):
                if not isinstance(item, dict):
                    continue
                source_type = item.get("source_type") or item.get("target_type")
                source_id = item.get("source_id") or item.get("target_id") or item.get("event_id") or item.get("assertion_id")
                if str(source_type or "") == str(correction_row.target_type) and str(source_id or "") == str(correction_row.target_id):
                    linked = True
                    break
        if not linked:
            continue

        idempotency_key = f"{event_key_prefix}{loop.id}"
        existing_event = db.query(OpenLoopEvent.id).filter(
            OpenLoopEvent.person_id == correction_row.person_id,
            OpenLoopEvent.idempotency_key == idempotency_key,
        ).first()
        if existing_event:
            continue

        before = {
            "status": loop.status,
            "review_at": loop.review_at.isoformat() if loop.review_at else None,
            "dependency_review_required": bool(loop.dependency_review_required),
            "version": loop.version,
        }
        loop.review_at = now
        loop.dependency_review_required = True
        loop.updated_at = now
        loop.version = int(loop.version or 0) + 1
        after = {
            "status": loop.status,
            "review_at": now.isoformat(),
            "dependency_review_required": True,
            "version": loop.version,
            "review_required": True,
            "reason": "linked_care_information_was_corrected",
            "correction_id": correction_row.id,
        }
        db.add(OpenLoopEvent(
            loop_id=loop.id,
            person_id=loop.person_id,
            caregiver_id=correction_row.caregiver_id,
            event_type="source_corrected_requires_review",
            before_state=before,
            after_state=after,
            evidence=[{
                "kind": "care_record_correction",
                "correction_id": correction_row.id,
                "target_type": correction_row.target_type,
                "target_id": correction_row.target_id,
            }],
            idempotency_key=idempotency_key,
            actor="session_caregiver",
        ))
        changed += 1
    return changed


def _correction_request_fingerprint(correction: CorrectionCreate) -> str:
    payload = correction.model_dump(exclude={"idempotency_key"})
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _process_persisted_correction(
    db: Session,
    person_id: str,
    correction_id: str,
    *,
    force: bool = False,
) -> CorrectionModel:
    correction_row = (
        db.query(CorrectionModel)
        .filter(
            CorrectionModel.id == correction_id,
            CorrectionModel.person_id == person_id,
        )
        .with_for_update()
        .first()
    )
    if correction_row is None:
        raise HTTPException(status_code=404, detail="Correction not found")
    if correction_row.processing_status == "completed":
        return correction_row

    now = datetime.now(timezone.utc)
    lease_started = correction_row.processing_started_at
    if lease_started is not None and lease_started.tzinfo is None:
        lease_started = lease_started.replace(tzinfo=timezone.utc)
    # A live processing lease prevents duplicate reconciliation across requests
    # and worker replicas. A crashed worker becomes recoverable after 10 minutes.
    if (
        correction_row.processing_status == "processing"
        and lease_started is not None
        and lease_started > now - timedelta(minutes=10)
    ):
        return correction_row
    retry_after = correction_row.next_retry_at
    if retry_after is not None and retry_after.tzinfo is None:
        retry_after = retry_after.replace(tzinfo=timezone.utc)
    if (
        correction_row.processing_status == "pending"
        and retry_after is not None
        and retry_after > now
        and not force
    ):
        return correction_row

    correction_row.processing_status = "processing"
    correction_row.processing_started_at = now
    correction_row.next_retry_at = None
    correction_row.processing_attempts = int(correction_row.processing_attempts or 0) + 1
    correction_row.processing_error = None
    correction_row.care_continuity_execution = {
        "workflow": "care_record_correction",
        "status": "processing",
        "stages": {"correction": "committed", "reconciliation": "processing"},
        "retry_required": True,
    }
    db.commit()

    try:
        engine = LearningEngine(db)
        engine.apply_correction(correction_row, commit=False)
        _reassess_correction_follow_ups(db, correction_row)
        engine.record_learning_event(
            correction_row.person_id,
            "correction_applied",
            (
                f"Corrected {correction_row.target_type}: "
                f"{correction_row.original_text} -> {correction_row.corrected_text}"
            ),
            "correction",
            source_id=correction_row.id,
            caregiver_id=correction_row.caregiver_id,
            commit=False,
        )
        engine.after_save(correction_row.person_id)
        execution = execute_care_continuity_reconciliation(
            db,
            correction_row.person_id,
            workflow="care_record_correction",
            source_caregiver_id=correction_row.caregiver_id,
            correction_id=correction_row.id,
        )
        execution = dict(execution or {})
        stages = dict(execution.get("stages") or {})
        if (
            execution.get("transaction_owner") != "caller"
            or execution.get("lifecycle_status") not in {
                "completed_in_caller_transaction",
                "completed_with_dependent_review_required",
            }
            or stages.get("reconciliation") != "completed_in_caller_transaction"
            or stages.get("typed_dependency_impact") in {
                "incomplete", "incomplete_fail_closed", "failed", "pending",
            }
        ):
            raise RuntimeError("care_continuity_reconciliation_not_durably_staged")
        if any(value in {"pending", "failed", "not_completed"} for value in stages.values()):
            raise RuntimeError("care_continuity_reconciliation_incomplete")

        correction_row.processing_status = "completed"
        correction_row.processing_error = None
        correction_row.processed_at = datetime.now(timezone.utc)
        correction_row.processing_started_at = None
        execution.update({
            "workflow": "care_record_correction",
            "status": execution.get("lifecycle_status") or "completed",
            "stages": {**stages, "correction": "committed", "reconciliation": "committed"},
            "retry_required": False,
        })
        correction_row.care_continuity_execution = execution
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception("Correction %s remains pending after reconciliation failure", correction_id)
        correction_row = (
            db.query(CorrectionModel)
            .filter(
                CorrectionModel.id == correction_id,
                CorrectionModel.person_id == person_id,
            )
            .with_for_update()
            .first()
        )
        if correction_row is None:
            raise HTTPException(status_code=404, detail="Correction not found") from exc
        correction_row.processing_status = "pending"
        correction_row.processing_started_at = None
        correction_row.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=min(15 * (2 ** min(int(correction_row.processing_attempts or 1) - 1, 8)), 3600))
        correction_row.processing_error = "reconciliation_failed"
        correction_row.care_continuity_execution = {
            "workflow": "care_record_correction",
            "status": "pending",
            "stages": {"correction": "committed", "reconciliation": "pending"},
            "retry_required": True,
            "failure_code": "reassessment_pending",
        }
        db.commit()

    db.refresh(correction_row)
    return correction_row


@router.post("/corrections", response_model=CorrectionSchema)
def create_correction(correction: CorrectionCreate, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, correction.person_id, correction.caregiver_id)
    _require_full_record_access(request)
    require_request_caregiver_permission(request, db, "correct_records")
    require_caregiver_permission(db, correction.person_id, correction.caregiver_id, "correct_records")
    if getattr(request.state, "caregiver_access_scope", "full_record") == "documents_only":
        raise HTTPException(status_code=403, detail="This caregiver can review documents, not correct other care information.")
    _require_person_and_linked_caregiver(db, correction.person_id, correction.caregiver_id)

    target_models = {
        "care_event": CareEventModel,
        "care_assertion": CareAssertion,
        "insight": InsightModel,
    }
    target_model = target_models.get(correction.target_type)
    if target_model is None:
        raise HTTPException(status_code=422, detail="This care record type cannot be corrected through this endpoint")
    target = db.query(target_model).filter(
        target_model.id == correction.target_id,
        target_model.person_id == correction.person_id,
    ).first()
    if target is None:
        raise HTTPException(status_code=404, detail="The correction target was not found in this care record")

    request_sha256 = _correction_request_fingerprint(correction)
    idempotency_key = correction.idempotency_key or f"legacy-{request_sha256}"
    existing = db.query(CorrectionModel).filter(
        CorrectionModel.person_id == correction.person_id,
        (CorrectionModel.idempotency_key == idempotency_key)
        | (CorrectionModel.request_sha256 == request_sha256),
    ).first()
    if existing is not None:
        if existing.request_sha256 != request_sha256:
            raise HTTPException(status_code=409, detail="This correction idempotency key was already used for different content")
        if existing.processing_status != "completed":
            existing = _process_persisted_correction(db, correction.person_id, existing.id)
        return existing

    db_correction = CorrectionModel(
        **correction.model_dump(exclude={"idempotency_key"}),
        idempotency_key=idempotency_key,
        request_sha256=request_sha256,
        processing_status="pending",
        processing_attempts=0,
        care_continuity_execution={
            "workflow": "care_record_correction",
            "status": "pending",
            "stages": {"correction": "pending", "reconciliation": "pending"},
            "retry_required": True,
        },
    )
    db.add(db_correction)
    try:
        db.commit()
        db.refresh(db_correction)
    except IntegrityError:
        db.rollback()
        existing = db.query(CorrectionModel).filter(
            CorrectionModel.person_id == correction.person_id,
            (CorrectionModel.idempotency_key == idempotency_key)
            | (CorrectionModel.request_sha256 == request_sha256),
        ).first()
        if existing is None:
            raise HTTPException(status_code=503, detail="The correction could not be saved. Retry safely.")
        if existing.request_sha256 != request_sha256:
            raise HTTPException(status_code=409, detail="This correction idempotency key was already used for different content")
        return existing
    except Exception as exc:
        db.rollback()
        logger.exception("Correction receipt could not be persisted")
        raise HTTPException(
            status_code=503,
            detail="The correction receipt could not be saved. Retry safely.",
        ) from exc

    return _process_persisted_correction(db, correction.person_id, db_correction.id)


@router.post("/corrections/{person_id}/{correction_id}/retry", response_model=CorrectionSchema)
def retry_correction(
    person_id: str,
    correction_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    _require_session_scope(request, db, person_id)
    _require_full_record_access(request)
    if getattr(request.state, "caregiver_access_scope", "full_record") == "documents_only":
        raise HTTPException(status_code=403, detail="This caregiver can review documents, not process care corrections.")
    correction_row = db.query(CorrectionModel).filter(
        CorrectionModel.id == correction_id,
        CorrectionModel.person_id == person_id,
    ).first()
    if correction_row is None:
        raise HTTPException(status_code=404, detail="Correction not found")
    session = _require_session_scope(request, db, person_id, correction_row.caregiver_id)
    require_caregiver_permission(db, person_id, session.caregiver_id, "correct_records")
    return _process_persisted_correction(db, person_id, correction_id, force=True)


@router.get("/corrections/{person_id}", response_model=List[CorrectionSchema])
def list_corrections(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)
    _require_full_record_access(request)
    require_request_caregiver_permission(request, db, "view_lcr")
    return (
        db.query(CorrectionModel)
        .filter(CorrectionModel.person_id == person_id)
        .order_by(CorrectionModel.created_at.desc())
        .all()
    )


@router.post("/observations", response_model=ObservationSchema)
def create_observation(observation: ObservationCreate, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, observation.person_id, observation.caregiver_id)
    _require_full_record_access(request)
    require_caregiver_permission(db, observation.person_id, observation.caregiver_id, "add_evidence")
    # Validate referential integrity before persisting an observation.
    person = db.query(PersonModel).filter(PersonModel.id == observation.person_id).first()
    if not person:
        raise HTTPException(status_code=404, detail="Care recipient not found")

    caregiver = (
        db.query(CaregiverModel)
        .filter(
            CaregiverModel.id == observation.caregiver_id,
            CaregiverModel.person_id == observation.person_id,
        )
        .first()
    )
    if not caregiver:
        raise HTTPException(status_code=403, detail="Caregiver is not linked to this care record")

    evidence_ids = set(observation.evidence_ids or [])
    if evidence_ids:
        evidence = (
            db.query(EvidenceModel)
            .filter(
                EvidenceModel.id.in_(evidence_ids),
                EvidenceModel.person_id == observation.person_id,
            )
            .all()
        )
        if {item.id for item in evidence} != evidence_ids:
            raise HTTPException(
                status_code=422,
                detail="Evidence is missing or does not belong to this care record",
            )

    db_obs = ObservationModel(**observation.model_dump())
    db.add(db_obs)
    db.commit()
    db.refresh(db_obs)
    _log_and_learn(
        db,
        db_obs.person_id,
        "observation_recorded",
        "Recorded observation",
        "observation",
        source_id=db_obs.id,
        caregiver_id=observation.caregiver_id,
    )
    return db_obs


@router.get("/observations/{person_id}", response_model=List[ObservationSchema])
def list_observations(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)
    _require_full_record_access(request)
    return (
        db.query(ObservationModel)
        .filter(ObservationModel.person_id == person_id)
        .order_by(ObservationModel.observed_at.desc())
        .all()
    )


@router.get("/observations/{person_id}/trends", response_model=List[ObservationTrend])
def get_observation_trends(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)
    _require_full_record_access(request)
    engine = LearningEngine(db)
    return engine.get_observation_trends(person_id)


@router.post("/reasoning-memory", response_model=ReasoningMemorySchema)
def create_reasoning_memory(memory: ReasoningMemoryCreate, request: Request, db: Session = Depends(get_db)):
    session = _require_session_scope(request, db, memory.person_id)
    _require_full_record_access(request)
    require_caregiver_permission(db, memory.person_id, session.caregiver_id, "correct_records")
    db_memory = ReasoningMemoryModel(**memory.model_dump())
    db.add(db_memory)
    db.commit()
    db.refresh(db_memory)
    return db_memory


@router.get("/reasoning-memory/{person_id}", response_model=List[ReasoningMemorySchema])
def list_reasoning_memory(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)
    _require_full_record_access(request)
    return (
        db.query(ReasoningMemoryModel)
        .filter(
            ReasoningMemoryModel.person_id == person_id,
            ReasoningMemoryModel.superseded_by_memory_id.is_(None),
        )
        .order_by(ReasoningMemoryModel.created_at.desc())
        .all()
    )


@router.get("/reasoning/{person_id}/summary", response_model=ReasoningSummary)
def get_reasoning_summary(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)
    _require_full_record_access(request)
    engine = LearningEngine(db)
    return engine.get_reasoning_summary(person_id)


@router.get("/learning-events/{person_id}", response_model=List[LearningEventSchema])
def list_learning_events(person_id: str, request: Request, limit: int = 50, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)
    _require_full_record_access(request)
    return (
        db.query(LearningEventModel)
        .filter(LearningEventModel.person_id == person_id)
        .order_by(LearningEventModel.created_at.desc())
        .limit(limit)
        .all()
    )


@router.post("/feedback", response_model=LearningEventSchema)
def record_feedback(
    payload: CaregiverFeedbackCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id = payload.person_id
    caregiver_id = payload.caregiver_id
    category = payload.category
    detail = payload.detail
    # Feedback is an optional improvement route, not a general unauthenticated
    # write endpoint. Resolve identity from the bearer session and require the
    # caregiver's persisted opt-in before recording or learning from any detail.
    session = _require_session_scope(request, db, person_id, caregiver_id)
    _require_full_record_access(request)
    consent = (
        db.query(ConsentRecord)
        .filter_by(person_id=session.person_id, caregiver_id=session.caregiver_id)
        .first()
    )
    consent_verified = bool(
        consent
        and consent.revoked_at is None
        and consent.medical_disclaimer_acknowledged
        and consent.privacy_model_acknowledged
        and consent.multi_caregiver_acknowledged
        and consent.no_advertising_acknowledged
    )
    if not consent_verified or consent.data_improvement_consent is not True:
        raise HTTPException(
            status_code=403,
            detail="Optional improvement feedback requires a verified privacy acknowledgement and an explicit opt-in.",
        )

    engine = LearningEngine(db)
    try:
        # Keep scoped learning memory, optional redacted improvement sample,
        # and durable receipt in one transaction. A failed write must not leave
        # a partial record that makes a caregiver retry create duplicate state.
        engine.record_feedback(
            session.person_id,
            category,
            detail,
            session.caregiver_id,
            commit=False,
        )
        engine.after_save(session.person_id)
        # Only explicitly submitted feedback is staged for product-improvement review.
        # Personal learning memory remains user-scoped and is never auto-exported.
        stage_consented_feedback(
            db,
            person_id=session.person_id,
            caregiver_id=session.caregiver_id,
            category=category,
            detail=detail,
            consent=consent,
        )
        # Route a metadata-only receipt into the product feedback review queue.
        # Free-text and care excerpts remain in the separately consented, redacted
        # improvement-training staging path; they are not copied into this queue.
        feedback_metadata = {"source": "consented_feedback"}
        parsed_detail = {}
        try:
            candidate = json.loads(detail) if isinstance(detail, str) else {}
            if isinstance(candidate, dict):
                parsed_detail = candidate
        except (TypeError, ValueError):
            parsed_detail = {}
        for key in ("feedback_category", "source", "app_version", "missed"):
            value = parsed_detail.get(key)
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", value):
                feedback_metadata[key] = value
        helped = parsed_detail.get("helped_understand")
        rating = 5 if helped is True else 2 if helped is False else None
        feedback_workflow = "companion" if category == "human_validation" else "settings" if category == "help_improve" else None
        db.add(ProductFeedback(
            person_id=session.person_id,
            caregiver_id=session.caregiver_id,
            category=(category or "other")[:48],
            workflow=feedback_workflow,
            rating=rating,
            detail=json.dumps(feedback_metadata, separators=(",", ":")),
            status="received",
        ))
        event = LearningEventModel(
            person_id=person_id,
            event_type="feedback",
            detail=f"{category}: {detail}",
            source_type="feedback",
            caregiver_id=session.caregiver_id,
        )
        db.add(event)
        db.flush()
        db.refresh(event)
        db.commit()
        return event
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Your feedback could not be saved completely. Please retry.",
        ) from exc


@router.post("/parse-time", response_model=NaturalLanguageTimeParse)
def parse_time(text: str, timezone: Optional[str] = None):
    result = parse_natural_language_time(text, source_tz=timezone)
    if timezone and validate_timezone(timezone):
        result["timezone_id"] = timezone
    return result


@router.get("/time/display")
def display_time(iso_datetime: str, timezone: Optional[str] = None, format_type: str = "full"):
    dt = datetime.fromisoformat(iso_datetime)
    if format_type == "date":
        result = format_date_local(dt, timezone)
    elif format_type == "time":
        result = format_time_local(dt, timezone)
    else:
        result = format_local(dt, timezone)
    return {"formatted": result, "timezone": timezone}


@router.get("/time/now")
def get_now(timezone: Optional[str] = None):
    now = utc_now()
    return {
        "utc": now.isoformat(),
        "local": format_local(now, timezone),
        "timezone": timezone,
    }


@router.post("/time/ago")
def time_ago(reference_datetime: str, target_datetime: str):
    ref = datetime.fromisoformat(reference_datetime)
    target = datetime.fromisoformat(target_datetime)
    return {"natural": natural_language_time_ago(ref, target)}


@router.post("/time/until")
def time_until(reference_datetime: str, target_datetime: str):
    ref = datetime.fromisoformat(reference_datetime)
    target = datetime.fromisoformat(target_datetime)
    return {"natural": natural_language_time_until(ref, target)}


@router.post("/care-windows", response_model=List[CareWindowSchema])
def create_care_windows_from_event(
    person_id: str, event_type: str, occurred_at: str, request: Request, db: Session = Depends(get_db)
):
    session = _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    require_caregiver_permission(db, person_id, session.caregiver_id, "add_evidence")
    event_dt = datetime.fromisoformat(occurred_at)
    windows = calculate_care_windows(event_type, event_dt)
    db_windows = []
    for w in windows:
        db_window = CareWindowModel(
            person_id=person_id,
            window_type=w["window_type"],
            started_at=datetime.fromisoformat(w["started_at"]),
            ends_at=datetime.fromisoformat(w["ends_at"]),
            status=w["status"],
            time_provenance=w.get("provenance"),
        )
        db.add(db_window)
        db_windows.append(db_window)
    db.commit()
    for w in db_windows:
        db.refresh(w)
    return db_windows


@router.get("/care-windows/{person_id}", response_model=List[CareWindowSchema])
def list_care_windows(person_id: str, request: Request, status: Optional[str] = None, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    query = db.query(CareWindowModel).filter(CareWindowModel.person_id == person_id)
    if status:
        query = query.filter(CareWindowModel.status == status)
    return query.order_by(CareWindowModel.started_at.desc()).all()


@router.post("/appointments", response_model=AppointmentSchema)
def create_appointment(appointment: AppointmentCreate, request: Request, db: Session = Depends(get_db)):
    session = _require_session_scope(request, db, appointment.person_id, appointment.created_by_caregiver_id)
    require_request_caregiver_permission(request, db, "correct_records")
    _require_person_and_linked_caregiver(
        db, appointment.person_id, appointment.created_by_caregiver_id
    )

    appointment_values = appointment.model_dump()
    local_wall_time = appointment_values.pop("scheduled_at_local", None)
    idempotency_key = appointment_values.pop("idempotency_key", None)
    if local_wall_time is not None:
        appointment_values["scheduled_at"] = _resolve_local_appointment_datetime(
            local_wall_time,
            appointment_values.get("scheduled_at_timezone") or "",
        )
    if appointment_values.get("scheduled_at") is None and appointment_values.get("scheduled_date") is None:
        if appointment_values.get("status") not in {"completed", "cancelled", "resolved", "historical"}:
            appointment_values["status"] = "date_unknown"
        appointment_values["time_provenance"] = appointment_values.get("time_provenance") or "not_recorded"

    request_fingerprint = hashlib.sha256(
        json.dumps(appointment_values, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    if idempotency_key:
        existing = db.query(AppointmentModel).filter(
            AppointmentModel.person_id == appointment.person_id,
            AppointmentModel.creation_idempotency_key == idempotency_key,
        ).first()
        if existing is not None:
            if existing.creation_request_sha256 != request_fingerprint:
                raise HTTPException(
                    status_code=409,
                    detail="This appointment creation key was already used with different details.",
                )
            return existing

    db_appt = AppointmentModel(**appointment_values)
    if idempotency_key:
        db_appt.creation_idempotency_key = idempotency_key
        db_appt.creation_request_sha256 = request_fingerprint
        db_appt.id = str(uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"solenos:appointment-create:{appointment.person_id}:{idempotency_key}",
        ))
    else:
        db_appt.id = db_appt.id or str(uuid.uuid4())

    appointment_action_payload = {
        key: (value.isoformat() if isinstance(value, (datetime, date)) else value)
        for key, value in appointment_values.items()
    }
    appointment_action_payload["appointment_id"] = str(db_appt.id)
    appointment_action_payload["creation_idempotency_key"] = idempotency_key
    appointment_action_payload["creation_request_sha256"] = request_fingerprint if idempotency_key else None
    appointment_action_key = "appointment-create:" + str(db_appt.id)
    record_caregiver_authored_operation(
        db,
        person_id=str(db_appt.person_id),
        caregiver_id=str(db_appt.created_by_caregiver_id),
        channel="appointments",
        intent="create_appointment_record",
        operation="appointment.create",
        source_text="Caregiver explicitly submitted this appointment record.",
        payload=appointment_action_payload,
        idempotency_key=appointment_action_key,
        context_status="not_required",
        execute_now=False,
    )
    _set_appointment_audit_context(
        db,
        caregiver_id=str(session.caregiver_id),
        session_id=str(session.id),
        reason="caregiver_created_appointment",
        source_type="caregiver_api",
        source_id=getattr(request.state, "request_id", None),
    )
    db.add(db_appt)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        if idempotency_key:
            existing = db.query(AppointmentModel).filter(
                AppointmentModel.person_id == appointment.person_id,
                AppointmentModel.creation_idempotency_key == idempotency_key,
            ).first()
            if existing is not None:
                if existing.creation_request_sha256 != request_fingerprint:
                    raise HTTPException(
                        status_code=409,
                        detail="This appointment creation key was already used with different details.",
                    )
                return existing
        raise

    governed_appointment = record_caregiver_authored_operation(
        db,
        person_id=str(db_appt.person_id),
        caregiver_id=str(db_appt.created_by_caregiver_id),
        channel="appointments",
        intent="create_appointment_record",
        operation="appointment.create",
        source_text="Caregiver explicitly submitted this appointment record.",
        payload=appointment_action_payload,
        idempotency_key=appointment_action_key,
        result={"appointment_id": str(db_appt.id)},
        context_status="not_required",
        execute_now=True,
    )
    if not governed_appointment.get("execution") or governed_appointment["execution"].status != "verified":
        raise HTTPException(status_code=503, detail="CUAF could not verify the saved appointment.")
    db.commit()
    db.refresh(db_appt)
    try:
        _log_and_learn(
            db,
            db_appt.person_id,
            "appointment_recorded" if db_appt.time_precision == "unknown" else "appointment_scheduled",
            (
                f"Appointment recorded; date not yet known: {appointment.title}"
                if db_appt.time_precision == "unknown"
                else f"Scheduled for {db_appt.scheduled_date.isoformat()} (time not recorded): {appointment.title}"
                if db_appt.time_precision == "date_only" and db_appt.scheduled_date
                else f"Scheduled: {appointment.title}"
            ),
            "appointment",
            source_id=db_appt.id,
            caregiver_id=appointment.created_by_caregiver_id,
        )
    except Exception:
        db.rollback()
        logger.exception("Learning pipeline failed after durable appointment %s", db_appt.id)

    try:
        from app.api.appointment_workspace import ensure_upcoming_appointment_workspace
        ensure_upcoming_appointment_workspace(request, db)
    except Exception:
        db.rollback()
        logger.exception(
            "Automatic appointment preparation failed after durable appointment %s",
            db_appt.id,
        )

    db.refresh(db_appt)
    return db_appt


@router.get("/appointments/{person_id}", response_model=List[AppointmentSchema])
def list_appointments(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)
    require_request_caregiver_permission(request, db, "view_lcr")

    appointments = (
        db.query(AppointmentModel)
        .filter(AppointmentModel.person_id == person_id)
        .order_by(AppointmentModel.scheduled_at.asc().nullslast())
        .all()
    )
    # Appointment rows remain in history, but a corrected prerequisite means
    # their previous scheduling context is not safe to present as current.
    return [
        AppointmentSchema.model_validate(appointment).model_copy(update={
            "dependency_review_status": (
                "review_required" if has_unresolved_care_dependency_reassessment(
                    db,
                    person_id=person_id,
                    dependent_type="appointment",
                    dependent_id=str(appointment.id),
                ) else "clear"
            )
        })
        for appointment in appointments
    ]


@router.get("/appointments/{appointment_id}/revisions")
def list_appointment_revisions(
    appointment_id: str,
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    before_revision: Optional[int] = Query(default=None, ge=1),
    db: Session = Depends(get_db),
):
    session = _require_session_scope(request, db, None)
    appointment = db.query(AppointmentModel).filter(
        AppointmentModel.id == appointment_id,
        AppointmentModel.person_id == session.person_id,
    ).first()
    if appointment is None:
        raise HTTPException(status_code=404, detail="Appointment not found")
    require_request_caregiver_permission(request, db, "view_lcr")
    query = db.query(AppointmentRevisionModel).filter(
        AppointmentRevisionModel.appointment_id == appointment_id,
        AppointmentRevisionModel.person_id == appointment.person_id,
    )
    if before_revision is not None:
        query = query.filter(AppointmentRevisionModel.revision_number < before_revision)
    rows = query.order_by(AppointmentRevisionModel.revision_number.desc()).limit(limit).all()
    return {
        "appointment_id": appointment_id,
        "current_revision": int(appointment.revision or 1),
        "revisions": [
            {
                "id": row.id,
                "revision_number": row.revision_number,
                "event_type": row.event_type,
                "actor_type": row.actor_type,
                "actor_id": row.actor_id,
                "source_type": row.source_type,
                "source_id": row.source_id,
                "session_id": row.session_id,
                "transaction_id": row.transaction_id,
                "reason": row.reason,
                "changed_fields": row.changed_fields,
                "before": row.before_snapshot,
                "after": row.after_snapshot,
                "recorded_at": row.recorded_at.isoformat() if row.recorded_at else None,
            }
            for row in rows
        ],
        "next_before_revision": rows[-1].revision_number if len(rows) == limit else None,
    }


class AppointmentDependencyReview(BaseModel):
    expected_revision: int = Field(ge=1)
    outcome: Literal["still_valid", "reschedule", "cancel"]
    reason: str = Field(min_length=3, max_length=2000)
    expected_created_at: datetime
    expected_updated_at: Optional[datetime] = None
    scheduled_at: Optional[datetime] = None
    scheduled_date: Optional[date] = None
    scheduled_at_timezone: Optional[str] = Field(default=None, max_length=80)

    @field_validator("scheduled_at_timezone")
    @classmethod
    def validate_review_timezone(cls, value):
        if value is None:
            return value
        if "/" not in value and value not in {"UTC", "Etc/UTC", "Etc/GMT"}:
            raise ValueError("scheduled_at_timezone must be an IANA region identifier")
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("scheduled_at_timezone must be a valid IANA timezone") from None
        return value


@router.post("/appointments/{appointment_id}/review-dependency", response_model=AppointmentSchema)
def review_appointment_dependency(
    appointment_id: str,
    payload: AppointmentDependencyReview,
    request: Request,
    db: Session = Depends(get_db),
):
    session = _require_session_scope(request, db, None)
    appointment = db.query(AppointmentModel).filter(
        AppointmentModel.id == appointment_id,
        AppointmentModel.person_id == session.person_id,
    ).with_for_update().first()
    if appointment is None:
        raise HTTPException(status_code=404, detail="Appointment not found")
    caregiver_id = str(session.caregiver_id)
    require_request_caregiver_permission(request, db, "correct_records")
    if int(appointment.revision or 1) != payload.expected_revision:
        raise HTTPException(status_code=409, detail="Appointment changed after it was loaded; refresh before reviewing")
    if payload.expected_created_at.tzinfo is None or payload.expected_created_at.utcoffset() is None:
        raise HTTPException(status_code=422, detail="Expected appointment creation time must include a timezone offset")
    if appointment.created_at is None:
        raise HTTPException(status_code=409, detail="Appointment creation time cannot be verified")
    created_at = appointment.created_at
    if created_at.tzinfo is None or created_at.utcoffset() is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    if created_at.astimezone(timezone.utc) != payload.expected_created_at.astimezone(timezone.utc):
        raise HTTPException(status_code=409, detail="Appointment changed after it was loaded; refresh before reviewing")
    current_updated_at = appointment.updated_at
    expected_updated_at = payload.expected_updated_at
    if current_updated_at is not None:
        if expected_updated_at is None:
            raise HTTPException(status_code=409, detail="Appointment changed after it was loaded; refresh before reviewing")
        if current_updated_at.tzinfo is None or current_updated_at.utcoffset() is None:
            current_updated_at = current_updated_at.replace(tzinfo=timezone.utc)
        if expected_updated_at.tzinfo is None or expected_updated_at.utcoffset() is None:
            raise HTTPException(status_code=422, detail="Expected appointment update time must include a timezone offset")
        if current_updated_at.astimezone(timezone.utc) != expected_updated_at.astimezone(timezone.utc):
            raise HTTPException(status_code=409, detail="Appointment changed after it was loaded; refresh before reviewing")
    elif expected_updated_at is not None:
        raise HTTPException(status_code=409, detail="Appointment changed after it was loaded; refresh before reviewing")
    if not has_unresolved_care_dependency_reassessment(
        db,
        person_id=appointment.person_id,
        dependent_type="appointment",
        dependent_id=appointment.id,
    ):
        raise HTTPException(status_code=409, detail="This appointment has no pending correction-dependent review")
    now = datetime.now(timezone.utc)
    if payload.outcome == "reschedule":
        if (payload.scheduled_at is None) == (payload.scheduled_date is None):
            raise HTTPException(status_code=422, detail="Provide exactly one of an exact replacement time or a date-only value")
        if payload.scheduled_at is not None:
            scheduled_at = payload.scheduled_at
            if scheduled_at.tzinfo is None or scheduled_at.utcoffset() is None:
                raise HTTPException(status_code=422, detail="A replacement appointment time must include a timezone offset")
            if not (payload.scheduled_at_timezone or appointment.scheduled_at_timezone):
                raise HTTPException(status_code=422, detail="An exact replacement time requires an explicit IANA time zone")
            if scheduled_at.astimezone(timezone.utc) <= now:
                raise HTTPException(status_code=422, detail="A replacement appointment time must be in the future")
        else:
            date_zone_name = payload.scheduled_at_timezone or appointment.scheduled_at_timezone
            if date_zone_name:
                try:
                    date_zone = ZoneInfo(date_zone_name)
                except (ZoneInfoNotFoundError, ValueError):
                    raise HTTPException(status_code=422, detail="The replacement appointment time zone is invalid") from None
                if payload.scheduled_date <= now.astimezone(date_zone).date():
                    raise HTTPException(status_code=422, detail="A replacement appointment date must be in the future")
    elif payload.scheduled_at is not None or payload.scheduled_date is not None or payload.scheduled_at_timezone is not None:
        raise HTTPException(status_code=422, detail="A replacement date is only accepted for a reschedule review")
    try:
        record_care_dependency_reassessment_review(
            db,
            person_id=appointment.person_id,
            dependent_type="appointment",
            dependent_id=appointment.id,
            caregiver_id=caregiver_id,
            review_outcome={
                "still_valid": "reviewed_current",
                "reschedule": "reviewed_corrected",
                "cancel": "reviewed_rejected",
            }[payload.outcome],
            review_rationale=payload.reason,
            refresh_prerequisite_revision_vector=True,
        )
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="The care information this appointment depends on changed again. Refresh and review the latest record.",
        ) from exc
    _set_appointment_audit_context(
        db,
        caregiver_id=caregiver_id,
        session_id=str(session.id),
        reason=payload.reason,
        source_type="care_dependency_review",
        source_id=getattr(request.state, "request_id", None),
    )
    before = {
        "status": appointment.status,
        "booking_status": appointment.booking_status,
        "booking_confirmation_method": appointment.booking_confirmation_method,
        "booking_confirmation_note": appointment.booking_confirmation_note,
        "booking_confirmed_at": appointment.booking_confirmed_at.isoformat() if appointment.booking_confirmed_at else None,
        "booking_confirmed_by_caregiver_id": appointment.booking_confirmed_by_caregiver_id,
        "scheduled_at": appointment.scheduled_at.isoformat() if appointment.scheduled_at else None,
        "scheduled_date": appointment.scheduled_date.isoformat() if appointment.scheduled_date else None,
        "time_precision": appointment.time_precision,
        "scheduled_at_timezone": appointment.scheduled_at_timezone,
    }
    if payload.outcome == "reschedule":
        if str(appointment.booking_status or "not_booked") == "confirmed":
            # A corrected/rescheduled slot cannot inherit confirmation of the old slot.
            appointment.booking_status = "rescheduled"
        appointment.status = "rescheduled"
        appointment.scheduled_at = payload.scheduled_at
        appointment.scheduled_date = payload.scheduled_date
        appointment.time_precision = "exact" if payload.scheduled_at is not None else "date_only"
        appointment.scheduled_at_timezone = payload.scheduled_at_timezone or appointment.scheduled_at_timezone
        appointment.time_provenance = "caregiver_reviewed"
    elif payload.outcome == "cancel":
        appointment.booking_status = "cancelled"
        appointment.status = "cancelled"
        appointment.resolved_at = now
    appointment.updated_at = now
    review_operation = "appointment.cancel" if payload.outcome == "cancel" else "appointment.update"
    review_payload = {
        "appointment_id": appointment.id,
        "outcome": payload.outcome,
        "reason": payload.reason,
        "before": before,
        "new_status": appointment.status,
        "new_booking_status": appointment.booking_status,
        "new_scheduled_at": appointment.scheduled_at.isoformat() if appointment.scheduled_at else None,
        "new_scheduled_date": appointment.scheduled_date.isoformat() if appointment.scheduled_date else None,
        "new_time_precision": appointment.time_precision,
        "new_scheduled_at_timezone": appointment.scheduled_at_timezone,
        "after": {
            "status": appointment.status,
            "booking_status": appointment.booking_status,
            "scheduled_at": appointment.scheduled_at.isoformat() if appointment.scheduled_at else None,
            "scheduled_date": appointment.scheduled_date.isoformat() if appointment.scheduled_date else None,
            "time_precision": appointment.time_precision,
            "scheduled_at_timezone": appointment.scheduled_at_timezone,
        },
    }
    record_caregiver_authored_operation(
        db,
        person_id=appointment.person_id,
        caregiver_id=caregiver_id,
        channel="appointments",
        intent="review_correction_dependent_appointment",
        operation=review_operation,
        source_text=payload.reason,
        payload=review_payload,
        idempotency_key=f"appointment-dependency-review:{appointment.id}:{appointment.updated_at.isoformat()}",
        result={"appointment_id": appointment.id, "outcome": payload.outcome},
        context_status="retrieved_complete",
        execute_now=False,
    )
    db.flush()
    governed_review = record_caregiver_authored_operation(
        db,
        person_id=appointment.person_id,
        caregiver_id=caregiver_id,
        channel="appointments",
        intent="review_correction_dependent_appointment",
        operation=review_operation,
        source_text=payload.reason,
        payload=review_payload,
        idempotency_key=f"appointment-dependency-review:{appointment.id}:{appointment.updated_at.isoformat()}",
        result={"appointment_id": appointment.id, "outcome": payload.outcome},
        context_status="retrieved_complete",
        execute_now=True,
    )
    if not governed_review.get("execution") or governed_review["execution"].status != "verified":
        db.rollback()
        raise HTTPException(status_code=503, detail="CUAF could not verify the appointment dependency review.")
    db.commit()
    db.refresh(appointment)
    return appointment


@router.patch("/appointments/{appointment_id}/lifecycle")
def update_appointment_lifecycle_endpoint(
    appointment_id: str,
    request: Request,
    payload: Optional[AppointmentLifecycleUpdate] = None,
    db: Session = Depends(get_db),
):
    session = _require_session_scope(request, db, None)
    appointment = (
        db.query(AppointmentModel)
        .filter(
            AppointmentModel.id == appointment_id,
            AppointmentModel.person_id == session.person_id,
        )
        .with_for_update()
        .first()
    )
    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")
    require_request_caregiver_permission(request, db, "correct_records")
    if has_unresolved_care_dependency_reassessment(
        db,
        person_id=appointment.person_id,
        dependent_type="appointment",
        dependent_id=appointment.id,
    ):
        raise HTTPException(
            status_code=409,
            detail="This appointment depends on care information that changed. Review the corrected source before changing its status or date.",
        )

    if payload is not None:
        previous_status = appointment.status
        previous_booking_status = str(appointment.booking_status or "not_booked")
        previous_scheduled_at = appointment.scheduled_at
        previous_scheduled_date = appointment.scheduled_date
        previous_time_precision = appointment.time_precision
        previous_scheduled_timezone = appointment.scheduled_at_timezone
        previous_completed_at = appointment.completed_at
        previous_resolved_at = appointment.resolved_at
        supplied = payload.model_fields_set
        proposed_status = previous_status
        proposed_scheduled_at = previous_scheduled_at
        proposed_scheduled_date = previous_scheduled_date
        proposed_scheduled_timezone = previous_scheduled_timezone
        if "scheduled_at_timezone" in supplied:
            proposed_scheduled_timezone = payload.scheduled_at_timezone
        time_fields = {"scheduled_at", "scheduled_at_local"}
        if time_fields.issubset(supplied) or ("scheduled_date" in supplied and supplied.intersection(time_fields)):
            raise HTTPException(status_code=422, detail="Provide either an exact appointment time or a date-only value, not both")
        rescheduled_at = payload.scheduled_at
        if "scheduled_at_local" in supplied:
            if payload.scheduled_at_local is None:
                rescheduled_at = None
            else:
                if not proposed_scheduled_timezone:
                    raise HTTPException(status_code=422, detail="Select the clinic or appointment's IANA time zone before saving a local time")
                rescheduled_at = _resolve_local_appointment_datetime(
                    payload.scheduled_at_local, proposed_scheduled_timezone
                )
        if rescheduled_at is not None and not proposed_scheduled_timezone:
            raise HTTPException(status_code=422, detail="An exact appointment time requires an explicit IANA time zone")
        if "scheduled_date" in supplied:
            proposed_scheduled_date = payload.scheduled_date
            proposed_scheduled_at = None
        elif "scheduled_at" in supplied or "scheduled_at_local" in supplied:
            proposed_scheduled_date = None
        if payload.status == "date_unknown" and (
            rescheduled_at is not None
            or ("scheduled_date" in supplied and payload.scheduled_date is not None)
        ):
            raise HTTPException(
                status_code=422,
                detail="An appointment marked date unknown cannot also carry a scheduled date or time.",
            )
        if (
            payload.status == "rescheduled"
            and rescheduled_at is not None
            and rescheduled_at <= utc_now()
        ):
            raise HTTPException(
                status_code=422,
                detail="A rescheduled date must be in the future or remain unknown. Past dates require attendance confirmation.",
            )
        if "scheduled_at" in supplied or "scheduled_at_local" in supplied:
            proposed_scheduled_at = rescheduled_at
            if rescheduled_at is None and "status" not in supplied and proposed_status not in {"completed", "cancelled", "resolved", "historical"}:
                proposed_status = "date_unknown"
        if "scheduled_date" in supplied:
            if payload.scheduled_date is not None and "status" not in supplied and proposed_status in {"date_unknown", "overdue", "today"}:
                proposed_status = "rescheduled"
            elif payload.scheduled_date is None and "status" not in supplied and proposed_status not in {"completed", "cancelled", "resolved", "historical"}:
                proposed_status = "date_unknown"
        if "status" in supplied and payload.status is not None:
            proposed_status = payload.status
            if payload.status == "date_unknown":
                proposed_scheduled_at = None
                proposed_scheduled_date = None
            elif payload.status == "rescheduled" and not (time_fields & supplied) and "scheduled_date" not in supplied:
                proposed_scheduled_at = None
                proposed_scheduled_date = None

        proposed_time_precision = (
            "exact" if proposed_scheduled_at is not None
            else "date_only" if proposed_scheduled_date is not None
            else "unknown"
        )
        proposed_booking_status = previous_booking_status
        schedule_changed = (
            proposed_scheduled_at != previous_scheduled_at
            or proposed_scheduled_date != previous_scheduled_date
            or proposed_time_precision != previous_time_precision
            or proposed_scheduled_timezone != previous_scheduled_timezone
        )
        if proposed_status == "cancelled":
            proposed_booking_status = "cancelled"
        elif (schedule_changed or proposed_status == "rescheduled") and previous_booking_status == "confirmed":
            # A confirmation belongs to the old slot. Changing that slot must
            # revoke its current-confirmed meaning until the replacement is
            # explicitly confirmed by the provider and recorded by the caregiver.
            proposed_booking_status = (
                "rescheduled"
                if proposed_scheduled_at is not None or proposed_scheduled_date is not None
                else "booking_requested"
            )
        status_or_date_changed = (
            proposed_status != previous_status
            or schedule_changed
            or proposed_booking_status != previous_booking_status
        )
        completed_at_will_change = proposed_status == "completed" and previous_completed_at is None
        resolved_at_will_change = proposed_status == "resolved" and previous_resolved_at is None
        changed = status_or_date_changed or completed_at_will_change or resolved_at_will_change
        if changed:
            if payload.expected_revision is None:
                raise HTTPException(status_code=428, detail="expected_revision is required; reload the appointment before changing it")
            if int(appointment.revision or 1) != payload.expected_revision:
                raise HTTPException(status_code=409, detail="Appointment changed after it was loaded; refresh before retrying")
        status_change_event_id = str(uuid.uuid4()) if status_or_date_changed else None
        appointment_action_payload = {
            "appointment_id": str(appointment.id),
            "previous_status": str(previous_status),
            "previous_scheduled_at": previous_scheduled_at.isoformat() if previous_scheduled_at else None,
            "previous_scheduled_date": previous_scheduled_date.isoformat() if previous_scheduled_date else None,
            "previous_time_precision": previous_time_precision,
            "previous_scheduled_at_timezone": previous_scheduled_timezone,
            "new_status": str(proposed_status),
            "previous_booking_status": previous_booking_status,
            "new_booking_status": proposed_booking_status,
            "new_scheduled_at": proposed_scheduled_at.isoformat() if proposed_scheduled_at else None,
            "new_scheduled_date": proposed_scheduled_date.isoformat() if proposed_scheduled_date else None,
            "new_time_precision": proposed_time_precision,
            "new_scheduled_at_timezone": proposed_scheduled_timezone,
            "status_change_event_id": status_change_event_id,
        }
        operation = "appointment.cancel" if proposed_status == "cancelled" else "appointment.update"
        action_fingerprint = hashlib.sha256(
            json.dumps(appointment_action_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        if changed:
            caregiver_id = str(getattr(request.state, "scoped_caregiver_id", "") or "")
            if not caregiver_id:
                raise HTTPException(status_code=401, detail="A verified caregiver session is required.")
            # Bind approval to the proposed before/after state before mutating
            # the appointment row or creating its status event.
            record_caregiver_authored_operation(
                db, person_id=str(appointment.person_id), caregiver_id=caregiver_id,
                channel="appointments", intent="update_appointment_lifecycle",
                operation=operation,
                source_text=(
                    "Caregiver explicitly recorded that this appointment was cancelled in SolenOS."
                    if operation == "appointment.cancel"
                    else "Caregiver explicitly updated the appointment details in SolenOS."
                ),
                payload=appointment_action_payload,
                idempotency_key="appointment-lifecycle:" + str(appointment.id) + ":" + action_fingerprint[:20],
                context_status="retrieved_complete",
                execute_now=False,
            )

        _set_appointment_audit_context(
            db,
            caregiver_id=str(session.caregiver_id),
            session_id=str(session.id),
            reason=payload.change_reason or "caregiver_lifecycle_update",
            source_type="caregiver_api",
            source_id=getattr(request.state, "request_id", None),
        )
        appointment.status = proposed_status
        appointment.booking_status = proposed_booking_status
        appointment.scheduled_at = proposed_scheduled_at
        appointment.scheduled_date = proposed_scheduled_date
        appointment.time_precision = proposed_time_precision
        appointment.scheduled_at_timezone = proposed_scheduled_timezone
        if appointment.status == "completed" and appointment.completed_at is None:
            appointment.completed_at = utc_now()
        elif appointment.status == "resolved" and appointment.resolved_at is None:
            appointment.resolved_at = utc_now()

        if status_change_event_id:
            previous_date = (
                previous_scheduled_at.isoformat() if previous_scheduled_at
                else previous_scheduled_date.isoformat() if previous_scheduled_date
                else "not recorded"
            )
            current_date = (
                appointment.scheduled_at.isoformat() if appointment.scheduled_at
                else appointment.scheduled_date.isoformat() if appointment.scheduled_date
                else "not recorded"
            )
            db.add(CareEventModel(
                id=status_change_event_id,
                person_id=appointment.person_id,
                event_type="appointment_status_change",
                status="recorded",
                occurred_at=utc_now(),
                title=f"Appointment status recorded: {appointment.title}"[:240],
                description=(
                    f"Caregiver recorded appointment status as {appointment.status}; "
                    f"previous status was {previous_status}. Current appointment date: {current_date}; "
                    f"previously recorded date: {previous_date}. This status report does not confirm "
                    "an external booking or provider communication."
                ),
                evidence_ids=list(appointment.evidence_ids or []),
                time_provenance="caregiver_recorded_status_change",
                tags=["appointment", "status_change", str(appointment.status)],
                created_by_caregiver_id=caregiver_id,
            ))

        if changed:
            governed_lifecycle = record_caregiver_authored_operation(
                db, person_id=str(appointment.person_id), caregiver_id=caregiver_id,
                channel="appointments", intent="update_appointment_lifecycle",
                operation=operation,
                source_text=(
                    "Caregiver explicitly recorded that this appointment was cancelled in SolenOS."
                    if operation == "appointment.cancel"
                    else "Caregiver explicitly updated the appointment details in SolenOS."
                ),
                payload=appointment_action_payload,
                idempotency_key="appointment-lifecycle:" + str(appointment.id) + ":" + action_fingerprint[:20],
                result={"appointment_id": str(appointment.id)},
                context_status="retrieved_complete",
                execute_now=True,
            )
            if not governed_lifecycle.get("execution") or governed_lifecycle["execution"].status != "verified":
                raise HTTPException(status_code=503, detail="CUAF could not verify the appointment lifecycle change.")
        db.commit()
        db.refresh(appointment)
    else:
        # Preserve the existing automatic time-based lifecycle transition.
        # Cancelled and rescheduled records are never overwritten by inference.
        appt_dict = {
            "id": appointment.id,
            "scheduled_at": appointment.scheduled_at,
            "scheduled_date": appointment.scheduled_date,
            "scheduled_at_timezone": appointment.scheduled_at_timezone,
            "status": appointment.status,
        }
        new_status = update_appointment_lifecycle(appt_dict)
        if new_status != appointment.status:
            _set_appointment_audit_context(
                db,
                caregiver_id=None,
                session_id=str(session.id),
                reason="automatic_time_based_display_lifecycle_transition",
                actor_type="system_lifecycle",
                source_type="system_lifecycle",
                source_id=str(appointment.id),
            )
            appointment.status = new_status
            if new_status == "completed":
                appointment.completed_at = utc_now()
            elif new_status == "resolved":
                appointment.resolved_at = utc_now()
            db.commit()
            db.refresh(appointment)

    return {
        "id": appointment.id,
        "status": appointment.status,
        "booking_status": appointment.booking_status,
        "booking_confirmation_method": appointment.booking_confirmation_method,
        "booking_confirmation_note": appointment.booking_confirmation_note,
        "booking_confirmed_at": appointment.booking_confirmed_at.isoformat() if appointment.booking_confirmed_at else None,
        "booking_confirmed_by_caregiver_id": appointment.booking_confirmed_by_caregiver_id,
        "scheduled_at": appointment.scheduled_at.isoformat() if appointment.scheduled_at else None,
        "scheduled_date": appointment.scheduled_date.isoformat() if appointment.scheduled_date else None,
        "time_precision": appointment.time_precision,
        "scheduled_at_timezone": appointment.scheduled_at_timezone,
        "revision": int(appointment.revision or 1),
        "external_booking_confirmed": False,
        "interpretation_limit": "This is a caregiver-recorded lifecycle state. It does not confirm an external booking.",
    }



@router.patch("/appointments/{appointment_id}/booking-status")
def update_appointment_booking_status(
    appointment_id: str,
    payload: AppointmentBookingStatusUpdate,
    request: Request,
    db: Session = Depends(get_db),
):
    """Record caregiver-reported booking progress; never book with a provider."""
    session = _require_session_scope(request, db, None)
    appointment = (
        db.query(AppointmentModel)
        .filter(
            AppointmentModel.id == appointment_id,
            AppointmentModel.person_id == session.person_id,
        )
        .with_for_update()
        .first()
    )
    if appointment is None:
        raise HTTPException(status_code=404, detail="Appointment not found")
    require_request_caregiver_permission(request, db, "correct_records")
    if has_unresolved_care_dependency_reassessment(
        db,
        person_id=appointment.person_id,
        dependent_type="appointment",
        dependent_id=appointment.id,
    ):
        raise HTTPException(
            status_code=409,
            detail="This appointment depends on corrected care information. Review that information before changing its booking status.",
        )

    current_status = str(appointment.booking_status or "not_booked")
    allowed_transitions = {
        "not_booked": {"booking_requested", "confirmed", "cancelled"},
        "booking_requested": {"not_booked", "confirmed", "cancelled"},
        "confirmed": {"cancelled", "rescheduled"},
        "rescheduled": {"booking_requested", "confirmed", "cancelled"},
        "cancelled": {"booking_requested"},
    }
    if payload.status == current_status:
        if payload.status == "confirmed" and (
            payload.confirmation_method != appointment.booking_confirmation_method
            or payload.confirmation_note != appointment.booking_confirmation_note
        ):
            raise HTTPException(status_code=409, detail="This appointment already has a different recorded provider confirmation.")
        if payload.scheduled_at is not None or payload.scheduled_at_local is not None or payload.scheduled_date is not None:
            if payload.scheduled_at is not None:
                requested_at = payload.scheduled_at.astimezone(timezone.utc)
            elif payload.scheduled_at_local is not None:
                requested_at = _resolve_local_appointment_datetime(
                    payload.scheduled_at_local, payload.scheduled_at_timezone or ""
                )
            else:
                requested_at = None
            same_schedule = (
                (requested_at is not None and appointment.scheduled_at is not None
                 and requested_at == appointment.scheduled_at.astimezone(timezone.utc))
                or (payload.scheduled_date is not None and payload.scheduled_date == appointment.scheduled_date)
            )
            if not same_schedule:
                raise HTTPException(status_code=409, detail="This appointment already has a different recorded date or time.")
        return {
            "id": appointment.id,
            "already_applied": True,
            "booking_status": current_status,
            "booking_confirmation_method": appointment.booking_confirmation_method,
            "booking_confirmation_note": appointment.booking_confirmation_note,
            "booking_confirmed_at": appointment.booking_confirmed_at.isoformat() if appointment.booking_confirmed_at else None,
            "booking_confirmed_by_caregiver_id": appointment.booking_confirmed_by_caregiver_id,
            "revision": int(appointment.revision or 1),
            "confirmation_interpretation": "caregiver_recorded_provider_confirmation" if current_status == "confirmed" else None,
            "external_booking_verified_by_solenos": False,
        }
    if payload.status not in allowed_transitions.get(current_status, set()):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "invalid_appointment_booking_transition",
                "message": f"Booking status cannot move from {current_status} to {payload.status}.",
            },
        )
    if int(appointment.revision or 1) != payload.expected_revision:
        raise HTTPException(status_code=409, detail="Appointment changed after it was loaded; refresh before retrying")

    now = utc_now()
    caregiver_id = str(session.caregiver_id)
    previous_schedule = {
        "scheduled_at": appointment.scheduled_at.isoformat() if appointment.scheduled_at else None,
        "scheduled_date": appointment.scheduled_date.isoformat() if appointment.scheduled_date else None,
        "scheduled_at_timezone": appointment.scheduled_at_timezone,
    }
    proposed_schedule = dict(previous_schedule)
    proposed_legacy_status = str(appointment.status)
    proposed_confirmation_method = appointment.booking_confirmation_method
    proposed_confirmation_note = appointment.booking_confirmation_note
    proposed_confirmed_at = appointment.booking_confirmed_at
    proposed_confirmed_by = appointment.booking_confirmed_by_caregiver_id

    if payload.status in {"confirmed", "rescheduled"} and (
        payload.scheduled_at is not None
        or payload.scheduled_at_local is not None
        or payload.scheduled_date is not None
    ):
        if payload.scheduled_at is not None:
            proposed_at = payload.scheduled_at.astimezone(timezone.utc)
        elif payload.scheduled_at_local is not None:
            proposed_at = _resolve_local_appointment_datetime(
                payload.scheduled_at_local, payload.scheduled_at_timezone or ""
            )
        else:
            proposed_at = None
        schedule_timezone = payload.scheduled_at_timezone or appointment.scheduled_at_timezone
        local_today = now.astimezone(ZoneInfo(schedule_timezone or "UTC")).date()
        if proposed_at is not None:
            if proposed_at <= now:
                raise HTTPException(status_code=422, detail="The appointment date and time must be in the future.")
            proposed_schedule = {
                "scheduled_at": proposed_at.isoformat(),
                "scheduled_date": None,
                "scheduled_at_timezone": schedule_timezone,
            }
        else:
            if payload.scheduled_date <= local_today:
                raise HTTPException(status_code=422, detail="The appointment date must be in the future.")
            proposed_schedule = {
                "scheduled_at": None,
                "scheduled_date": payload.scheduled_date.isoformat(),
                "scheduled_at_timezone": schedule_timezone,
            }

    if payload.status == "confirmed":
        if proposed_schedule["scheduled_at"] is None and proposed_schedule["scheduled_date"] is None:
            raise HTTPException(
                status_code=422,
                detail="A provider-confirmed booking must include the date received from the provider.",
            )
        proposed_confirmation_method = payload.confirmation_method
        proposed_confirmation_note = payload.confirmation_note
        proposed_confirmed_at = now
        proposed_confirmed_by = caregiver_id
        if proposed_schedule != previous_schedule or appointment.status in {"date_unknown", "cancelled", "rescheduled"}:
            proposed_legacy_status = "scheduled"

    if payload.status == "rescheduled":
        if proposed_schedule == previous_schedule:
            raise HTTPException(status_code=422, detail="A rescheduled appointment requires a different new date or time.")
        proposed_legacy_status = "rescheduled"
    elif payload.status == "cancelled":
        proposed_legacy_status = "cancelled"
    elif payload.status == "booking_requested" and appointment.status == "cancelled":
        proposed_legacy_status = "date_unknown" if appointment.time_precision == "unknown" else "scheduled"

    action_payload = {
        "appointment_id": str(appointment.id),
        "previous_booking_status": current_status,
        "new_booking_status": payload.status,
        "previous_status": str(appointment.status),
        "new_status": proposed_legacy_status,
        "previous_schedule": previous_schedule,
        "new_schedule": proposed_schedule,
        "confirmation_method": payload.confirmation_method,
        "confirmation_note": payload.confirmation_note,
        "booking_confirmed_at": proposed_confirmed_at.isoformat() if proposed_confirmed_at else None,
        "booking_confirmed_by_caregiver_id": proposed_confirmed_by,
        "change_reason": payload.change_reason,
        "expected_revision": payload.expected_revision,
    }
    action_fingerprint = hashlib.sha256(
        json.dumps(action_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    idempotency_key = "appointment-booking-status:" + str(appointment.id) + ":" + action_fingerprint[:20]
    source_text = (
        "Caregiver recorded that the healthcare provider confirmed this appointment."
        if payload.status == "confirmed"
        else f"Caregiver recorded appointment booking status as {payload.status}."
    )

    # Obtain the central authorization decision before mutating the appointment.
    governed = record_caregiver_authored_operation(
        db,
        person_id=str(appointment.person_id),
        caregiver_id=caregiver_id,
        channel="appointments",
        intent="record_appointment_booking_status",
        operation="appointment.booking_status.update",
        source_text=source_text,
        payload=action_payload,
        idempotency_key=idempotency_key,
        context_status="retrieved_complete",
        execute_now=False,
    )
    if not governed.get("proposal"):
        raise HTTPException(status_code=503, detail="The booking status change could not be authorized.")

    _set_appointment_audit_context(
        db,
        caregiver_id=caregiver_id,
        session_id=str(session.id),
        reason=payload.change_reason,
        source_type="caregiver_booking_status",
        source_id=getattr(request.state, "request_id", None),
    )
    appointment.booking_status = payload.status
    appointment.status = proposed_legacy_status
    appointment.scheduled_at = (
        datetime.fromisoformat(proposed_schedule["scheduled_at"])
        if proposed_schedule["scheduled_at"] else None
    )
    appointment.scheduled_date = (
        date.fromisoformat(proposed_schedule["scheduled_date"])
        if proposed_schedule["scheduled_date"] else None
    )
    appointment.time_precision = (
        "exact" if appointment.scheduled_at is not None
        else "date_only" if appointment.scheduled_date is not None
        else "unknown"
    )
    appointment.scheduled_at_timezone = proposed_schedule["scheduled_at_timezone"]
    appointment.booking_confirmation_method = proposed_confirmation_method
    appointment.booking_confirmation_note = proposed_confirmation_note
    appointment.booking_confirmed_at = proposed_confirmed_at
    appointment.booking_confirmed_by_caregiver_id = proposed_confirmed_by
    db.flush()

    governed = record_caregiver_authored_operation(
        db,
        person_id=str(appointment.person_id),
        caregiver_id=caregiver_id,
        channel="appointments",
        intent="record_appointment_booking_status",
        operation="appointment.booking_status.update",
        source_text=source_text,
        payload=action_payload,
        idempotency_key=idempotency_key,
        result={"appointment_id": str(appointment.id), "booking_status": payload.status},
        context_status="retrieved_complete",
        execute_now=True,
    )
    if not governed.get("execution") or governed["execution"].status != "verified":
        raise HTTPException(status_code=503, detail="The booking status change could not be verified.")
    db.commit()
    db.refresh(appointment)
    return {
        "id": appointment.id,
        "booking_status": appointment.booking_status,
        "booking_confirmation_method": appointment.booking_confirmation_method,
        "booking_confirmation_note": appointment.booking_confirmation_note,
        "booking_confirmed_at": appointment.booking_confirmed_at.isoformat() if appointment.booking_confirmed_at else None,
        "booking_confirmed_by_caregiver_id": appointment.booking_confirmed_by_caregiver_id,
        "scheduled_at": appointment.scheduled_at.isoformat() if appointment.scheduled_at else None,
        "scheduled_date": appointment.scheduled_date.isoformat() if appointment.scheduled_date else None,
        "time_precision": appointment.time_precision,
        "scheduled_at_timezone": appointment.scheduled_at_timezone,
        "revision": int(appointment.revision or 1),
        "confirmation_interpretation": "caregiver_recorded_provider_confirmation" if payload.status == "confirmed" else None,
        "external_booking_verified_by_solenos": False,
    }


@router.post("/transitions", response_model=CareTransitionSchema)
def create_care_transition(transition: CareTransitionCreate, request: Request, db: Session = Depends(get_db)):
    session = _require_session_scope(
        request, db, transition.person_id, transition.created_by_caregiver_id
    )
    session_person_id = session.person_id
    session_caregiver_id = session.caregiver_id
    _require_full_record_access(request)
    require_caregiver_permission(db, session_person_id, session_caregiver_id, "add_evidence")
    if transition.created_by_caregiver_id and str(transition.created_by_caregiver_id) != str(session_caregiver_id):
        raise HTTPException(status_code=403, detail="Caregiver attribution does not match this session")
    _require_person_and_linked_caregiver(
        db, session_person_id, session_caregiver_id, caregiver_required=True
    )
    transition.created_by_caregiver_id = session_caregiver_id
    if not transition.transition_type or transition.transition_type == "unknown":
        inferred = infer_transition_type(transition.from_location, transition.to_location)
        transition.transition_type = inferred

    db_transition = CareTransitionModel(**transition.model_dump())
    db.add(db_transition)
    db.commit()
    db.refresh(db_transition)
    # Keep the committed transition visible even if optional learning fails.
    try:
        _log_and_learn(
            db,
            db_transition.person_id,
            "transition_recorded",
            f"{transition.from_location or 'Unknown'} -> {transition.to_location}",
            "transition",
            source_id=db_transition.id,
            caregiver_id=transition.created_by_caregiver_id,
        )
    except Exception:
        db.rollback()
        logger.exception("Learning pipeline failed after durable care transition %s", db_transition.id)
    db.refresh(db_transition)
    return db_transition


@router.get("/transitions/{person_id}", response_model=List[CareTransitionSchema])
def list_care_transitions(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    return (
        db.query(CareTransitionModel)
        .filter(CareTransitionModel.person_id == person_id)
        .order_by(CareTransitionModel.occurred_at.desc())
        .all()
    )


@router.get("/transitions/{person_id}/sequence/{transition_type}")
def get_care_transition_sequence(person_id: str, transition_type: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    from app.services.location_intelligence import CARE_TRANSITION_SEQUENCES

    sequence = CARE_TRANSITION_SEQUENCES.get(transition_type, [])
    transitions = (
        db.query(CareTransitionModel)
        .filter(CareTransitionModel.person_id == person_id)
        .order_by(CareTransitionModel.occurred_at.asc())
        .all()
    )

    return {
        "sequence_name": transition_type,
        "known_sequence": sequence,
        "actual_transitions": [
            {
                "from": t.from_location,
                "to": t.to_location,
                "type": t.transition_type,
                "occurred_at": t.occurred_at.isoformat(),
            }
            for t in transitions
        ],
    }


@router.post("/locations", response_model=LocationSchema)
def create_location(location: LocationCreate, request: Request, db: Session = Depends(get_db)):
    session = _require_session_scope(request, db, location.person_id)
    session_person_id = session.person_id
    session_caregiver_id = session.caregiver_id
    _require_full_record_access(request)
    require_caregiver_permission(db, session_person_id, session_caregiver_id, "add_evidence")
    _require_person_and_linked_caregiver(db, session_person_id, session_caregiver_id)
    location_payload = location.model_dump()
    # The API schema intentionally does not accept a caller-selected actor.
    # Persist attribution from the validated server session instead.
    location_payload["created_by_caregiver_id"] = session_caregiver_id
    db_location = LocationModel(**location_payload)
    db.add(db_location)
    db.commit()
    db.refresh(db_location)
    return db_location


@router.get("/locations/{person_id}", response_model=List[LocationSchema])
def list_locations(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    return (
        db.query(LocationModel)
        .filter(LocationModel.person_id == person_id)
        .order_by(LocationModel.is_primary.desc())
        .all()
    )


@router.get("/locations/{person_id}/enriched")
def get_enriched_locations(person_id: str, request: Request, timezone: Optional[str] = None, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    locations = (
        db.query(LocationModel)
        .filter(LocationModel.person_id == person_id)
        .order_by(LocationModel.is_primary.desc())
        .all()
    )
    result = []
    for loc in locations:
        loc_dict = {
            "id": loc.id,
            "name": loc.name,
            "location_type": loc.location_type,
            "city": loc.city,
            "state": loc.state,
            "timezone": loc.timezone,
        }
        enriched = enrich_location_with_geographic_intelligence(loc_dict)
        enriched["display"] = format_location_for_display(loc_dict, timezone)
        result.append(enriched)
    return result


def _daily_intelligence_source_revision_vector(
    db: Session,
    *,
    person_id: str,
    event_ids: list[str],
    appointment_ids: list[str],
    care_window_ids: list[str],
) -> list[dict[str, Any]]:
    """Capture the exact canonical source revisions represented by a daily projection."""
    source_groups = (
        ("care_event", "care_events", event_ids),
        ("appointment", "appointments", appointment_ids),
        ("care_window", "care_windows", care_window_ids),
    )
    pairs = {
        (table_name, str(record_id))
        for _record_type, table_name, record_ids in source_groups
        for record_id in record_ids
        if record_id
    }
    if not pairs:
        return []
    table_names = sorted({table for table, _record_id in pairs})
    record_ids = sorted({record_id for _table, record_id in pairs})
    rows = db.query(CareStateRevision).filter(
        CareStateRevision.person_id == person_id,
        CareStateRevision.target_type.in_(table_names),
        CareStateRevision.target_id.in_(record_ids),
    ).order_by(
        CareStateRevision.target_type.asc(),
        CareStateRevision.target_id.asc(),
        CareStateRevision.revision_number.desc(),
    ).all()
    latest: dict[tuple[str, str], int] = {}
    for row in rows:
        key = (str(row.target_type), str(row.target_id))
        if key in pairs and key not in latest:
            latest[key] = int(row.revision_number)
    vector = []
    for record_type, table_name, record_ids_for_type in source_groups:
        for record_id in sorted({str(value) for value in record_ids_for_type if value}):
            revision = latest.get((table_name, record_id))
            vector.append({
                "record_type": record_type,
                "record_id": record_id,
                "revision_table": table_name,
                "revision_number": revision,
                "revision_status": "known" if revision is not None else "no_revision_record",
            })
    return vector


@router.get("/daily-intelligence/{person_id}", response_model=DailyIntelligenceSchema)
def get_daily_intelligence(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    events = (
        db.query(CareEventModel)
        .filter(
            CareEventModel.person_id == person_id,
            CareEventModel.status != "superseded",
        )
        .order_by(CareEventModel.occurred_at.desc())
        .limit(50)
        .all()
    )
    appointments = (
        db.query(AppointmentModel)
        .filter(AppointmentModel.person_id == person_id)
        .order_by(AppointmentModel.scheduled_at.asc())
        .all()
    )
    windows = (
        db.query(CareWindowModel)
        .filter(CareWindowModel.person_id == person_id, CareWindowModel.status == "active")
        .all()
    )
    event_dicts = [
        {
            "id": e.id,
            "title": e.title,
            "occurred_at": e.occurred_at.isoformat() if e.occurred_at else None,
            "occurred_at_precision": e.occurred_at_precision,
            "recorded_at": e.recorded_at.isoformat() if e.recorded_at else None,
            "status": e.status,
            "event_type": e.event_type,
        }
        for e in events
    ]
    appointment_dicts = [
        {
            "id": a.id,
            "title": a.title,
            "scheduled_at": a.scheduled_at.isoformat(),
            "location": a.location,
            "status": a.status,
        }
        for a in appointments
    ]
    window_dicts = [
        {
            "id": w.id,
            "window_type": w.window_type,
            "started_at": w.started_at.isoformat(),
            "ends_at": w.ends_at.isoformat(),
            "status": w.status,
        }
        for w in windows
    ]
    result = generate_daily_intelligence(person_id, event_dicts, appointment_dicts, window_dicts)
    intelligence_at = datetime.fromisoformat(result["intelligence_date"].replace("Z", "+00:00"))
    if intelligence_at.tzinfo is None or intelligence_at.utcoffset() is None:
        intelligence_at = intelligence_at.replace(tzinfo=timezone.utc)

    # A GET refreshes the existing daily projection instead of appending a new
    # row on every page load. Serialize same-person/same-day refreshes in
    # PostgreSQL so concurrent readers cannot create duplicate snapshots.
    if db.get_bind().dialect.name == "postgresql":
        lock_material = f"solenos-daily-intelligence:{person_id}:{intelligence_at.date().isoformat()}"
        lock_key = int.from_bytes(hashlib.sha256(lock_material.encode("utf-8")).digest()[:8], "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": lock_key})

    db_intel = (
        db.query(DailyIntelligenceModel)
        .filter(
            DailyIntelligenceModel.person_id == person_id,
            DailyIntelligenceModel.intelligence_date == intelligence_at,
        )
        .order_by(DailyIntelligenceModel.generated_at.desc(), DailyIntelligenceModel.id.asc())
        .first()
    )
    if db_intel is None:
        db_intel = DailyIntelligenceModel(person_id=person_id, intelligence_date=intelligence_at)
        db.add(db_intel)

    db_intel.overdue_items = result["overdue_items"]
    db_intel.upcoming_items = result["upcoming_items"]
    db_intel.active_windows = result["active_windows"]
    db_intel.expired_windows = result["expired_windows"]
    db_intel.daily_summary = result["daily_summary"]
    db_intel.source_event_ids = [item["id"] for item in event_dicts]
    db_intel.source_appointment_ids = [item["id"] for item in appointment_dicts]
    db_intel.source_care_window_ids = [item["id"] for item in window_dicts]
    db_intel.source_revision_vector = _daily_intelligence_source_revision_vector(
        db,
        person_id=person_id,
        event_ids=db_intel.source_event_ids or [],
        appointment_ids=db_intel.source_appointment_ids or [],
        care_window_ids=db_intel.source_care_window_ids or [],
    )
    db_intel.generated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(db_intel)
    db_intel.dependency_reassessment_status = (
        "review_required" if has_unresolved_care_dependency_reassessment(
            db,
            person_id=person_id,
            dependent_type="daily_intelligence",
            dependent_id=db_intel.id,
        ) else "no_pending_reassessment"
    )
    return db_intel


class DailyIntelligenceDependencyReview(BaseModel):
    summary_id: str = Field(min_length=1, max_length=160)
    expected_generated_at: datetime
    reason: str = Field(min_length=3, max_length=2000)


@router.post("/daily-intelligence/{person_id}/review-dependency", response_model=DailyIntelligenceSchema)
def review_daily_intelligence_dependency(
    person_id: str,
    payload: DailyIntelligenceDependencyReview,
    request: Request,
    db: Session = Depends(get_db),
):
    session = _require_session_scope(request, db, person_id)
    _require_full_record_access(request)
    require_caregiver_permission(db, person_id, session.caregiver_id, "correct_records")
    summary = db.query(DailyIntelligenceModel).filter(
        DailyIntelligenceModel.person_id == person_id,
        DailyIntelligenceModel.id == payload.summary_id,
    ).with_for_update().first()
    if summary is None:
        raise HTTPException(status_code=404, detail="Daily care summary not found")
    generated_at = summary.generated_at
    expected_at = payload.expected_generated_at
    if generated_at is None:
        raise HTTPException(status_code=409, detail="This daily summary has no verifiable generation time")
    if generated_at.tzinfo is None or generated_at.utcoffset() is None:
        generated_at = generated_at.replace(tzinfo=timezone.utc)
    if expected_at.tzinfo is None or expected_at.utcoffset() is None:
        raise HTTPException(status_code=422, detail="Expected generation time must include a timezone offset")
    if generated_at.astimezone(timezone.utc) != expected_at.astimezone(timezone.utc):
        raise HTTPException(status_code=409, detail="The daily summary changed after it was loaded; refresh before reviewing")

    event_ids = [str(value) for value in (summary.source_event_ids or []) if value]
    appointment_ids = [str(value) for value in (summary.source_appointment_ids or []) if value]
    care_window_ids = [str(value) for value in (summary.source_care_window_ids or []) if value]
    current_event_ids = {
        str(row[0]) for row in db.query(CareEventModel.id).filter(
            CareEventModel.person_id == person_id,
            CareEventModel.id.in_(event_ids or ["__none__"]),
            CareEventModel.status != "superseded",
        ).all()
    }
    current_appointment_ids = {
        str(row[0]) for row in db.query(AppointmentModel.id).filter(
            AppointmentModel.person_id == person_id,
            AppointmentModel.id.in_(appointment_ids or ["__none__"]),
        ).all()
    }
    current_care_window_ids = {
        str(row[0]) for row in db.query(CareWindowModel.id).filter(
            CareWindowModel.person_id == person_id,
            CareWindowModel.status == "active",
            CareWindowModel.id.in_(care_window_ids or ["__none__"]),
        ).all()
    }
    if (
        current_event_ids != set(event_ids)
        or current_appointment_ids != set(appointment_ids)
        or current_care_window_ids != set(care_window_ids)
    ):
        raise HTTPException(
            status_code=409,
            detail="The daily summary's source set is no longer current. Regenerate it before reviewing.",
        )
    captured_vector = summary.source_revision_vector or []
    current_vector = _daily_intelligence_source_revision_vector(
        db,
        person_id=person_id,
        event_ids=event_ids,
        appointment_ids=appointment_ids,
        care_window_ids=care_window_ids,
    )
    if (
        not captured_vector
        or any(
            not isinstance(item, dict) or item.get("revision_status") != "known"
            for item in captured_vector
        )
        or captured_vector != current_vector
    ):
        raise HTTPException(
            status_code=409,
            detail="A care source changed after this summary was generated, or its source revision could not be verified. Regenerate the summary before reviewing.",
        )
    try:
        review = record_care_dependency_reassessment_review(
            db,
            person_id=person_id,
            dependent_type="daily_intelligence",
            dependent_id=summary.id,
            caregiver_id=session.caregiver_id,
            review_outcome="reviewed_current",
            review_rationale=payload.reason,
            refresh_prerequisite_revision_vector=True,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=409,
            detail="The daily summary could not be revalidated against the latest care record. Regenerate it and review again.",
        ) from exc
    if review.get("status") == "no_pending_reassessment":
        raise HTTPException(status_code=409, detail="This daily summary has no pending correction-dependent review")
    db.commit()
    db.refresh(summary)
    summary.dependency_reassessment_status = "no_pending_reassessment"
    return summary


@router.post("/timezones", response_model=TimezoneContextSchema)
def create_timezone_context(
    request: Request, person_id: str, caregiver_id: Optional[str] = None, timezone_id: str = "UTC", is_primary: bool = False, db: Session = Depends(get_db)
):
    if request is None:
        raise HTTPException(status_code=401, detail="A valid care session is required")
    session = _require_session_scope(request, db, person_id)
    session_person_id = session.person_id
    session_caregiver_id = session.caregiver_id
    _require_full_record_access(request)
    require_caregiver_permission(db, session_person_id, session_caregiver_id, "add_evidence")
    if caregiver_id and str(caregiver_id) != str(session_caregiver_id):
        raise HTTPException(status_code=403, detail="Caregiver attribution does not match this session")
    caregiver_id = session_caregiver_id
    _require_person_and_linked_caregiver(db, session_person_id, session_caregiver_id)
    if not validate_timezone(timezone_id):
        raise HTTPException(status_code=400, detail="Invalid or unsupported timezone")

    tz_context = TimezoneContextModel(
        person_id=person_id,
        caregiver_id=caregiver_id,
        timezone_id=timezone_id,
        is_primary=is_primary,
    )
    db.add(tz_context)
    db.commit()
    db.refresh(tz_context)
    return tz_context


@router.get("/timezones/{person_id}", response_model=List[TimezoneContextSchema])
def list_timezone_contexts(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    return (
        db.query(TimezoneContextModel)
        .filter(TimezoneContextModel.person_id == person_id)
        .all()
    )


@router.post("/temporal-relationships", response_model=TemporalRelationshipSchema)
def create_temporal_relationship(
    person_id: str, event_a_id: str, event_b_id: str, request: Request, db: Session = Depends(get_db)
):
    session = _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    require_caregiver_permission(db, person_id, session.caregiver_id, "add_evidence")
    event_a = (
        db.query(CareEventModel)
        .filter(CareEventModel.id == event_a_id, CareEventModel.person_id == person_id)
        .first()
    )
    event_b = (
        db.query(CareEventModel)
        .filter(CareEventModel.id == event_b_id, CareEventModel.person_id == person_id)
        .first()
    )
    if not event_a or not event_b:
        raise HTTPException(status_code=404, detail="One or both events not found")
    if event_a.occurred_at is None or event_b.occurred_at is None:
        raise HTTPException(status_code=422, detail="A temporal relationship cannot be established because one or both event times are unknown or unverified.")
    if event_a.occurred_at_precision not in {"exact", "approximate", "date"} or event_b.occurred_at_precision not in {"exact", "approximate", "date"}:
        raise HTTPException(status_code=422, detail="A temporal relationship cannot be established from unverified event times.")

    event_a_dict = {
        "id": event_a.id,
        "occurred_at": event_a.occurred_at.isoformat(),
    }
    event_b_dict = {
        "id": event_b.id,
        "occurred_at": event_b.occurred_at.isoformat(),
    }
    relationship = infer_temporal_relationship(event_a_dict, event_b_dict)

    db_rel = TemporalRelationshipModel(
        person_id=person_id,
        event_a_id=event_a_id,
        event_b_id=event_b_id,
        relationship_type=relationship["relationship"],
        time_difference_seconds=str(relationship["time_difference_seconds"]),
        confidence=None,
    )
    db.add(db_rel)
    db.commit()
    db.refresh(db_rel)
    return db_rel


@router.get("/temporal-relationships/{person_id}", response_model=List[TemporalRelationshipSchema])
def list_temporal_relationships(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    return (
        db.query(TemporalRelationshipModel)
        .filter(TemporalRelationshipModel.person_id == person_id)
        .order_by(TemporalRelationshipModel.created_at.desc())
        .all()
    )


@router.get("/time-patterns/{person_id}")
def get_time_patterns(person_id: str, request: Request, window_days: int = 30, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    events = (
        db.query(CareEventModel)
        .filter(
            CareEventModel.person_id == person_id,
            CareEventModel.occurred_at.is_not(None),
            CareEventModel.occurred_at_precision.in_(("exact", "approximate", "date")),
        )
        .order_by(CareEventModel.occurred_at.desc())
        .all()
    )
    event_dicts = [
        {
            "id": e.id,
            "title": e.title,
            "occurred_at": e.occurred_at.isoformat(),
            "status": e.status,
            "event_type": e.event_type,
        }
        for e in events
    ]
    patterns = detect_time_patterns(event_dicts, window_days=window_days)
    return {"person_id": person_id, "window_days": window_days, "patterns": patterns}


@router.post("/temporal/facts", response_model=TemporalFactSchema)
def create_temporal_fact_endpoint(fact: TemporalFactCreate, request: Request, db: Session = Depends(get_db)):
    session = _require_session_scope(request, db, fact.person_id)

    _require_full_record_access(request)
    require_caregiver_permission(db, fact.person_id, session.caregiver_id, "add_evidence")
    _require_person_scoped_temporal_references(
        db, fact.person_id, evidence_ids=fact.evidence_ids,
    )
    if fact.created_by_caregiver_id and str(fact.created_by_caregiver_id) != str(session.caregiver_id):
        raise HTTPException(status_code=403, detail="Temporal fact attribution must match the authenticated caregiver.")
    authenticated_fact = fact.model_copy(update={"created_by_caregiver_id": session.caregiver_id})
    return create_temporal_fact(db, authenticated_fact)


@router.patch("/temporal/facts/{fact_id}", response_model=TemporalFactSchema)
def update_temporal_fact_endpoint(fact_id: str, update: TemporalFactUpdate, request: Request, db: Session = Depends(get_db)):
    session = _require_bound_session_scope(request, db)
    existing = db.query(TemporalFactModel).filter(
        TemporalFactModel.id == fact_id,
        TemporalFactModel.person_id == str(session.person_id),
    ).first()
    if existing is None:
        raise HTTPException(status_code=404, detail="Temporal fact not found")

    _require_full_record_access(request)
    require_caregiver_permission(db, existing.person_id, session.caregiver_id, "correct_records")
    if "evidence_ids" in update.model_fields_set:
        _require_person_scoped_temporal_references(
            db, existing.person_id, evidence_ids=update.evidence_ids,
        )
    result = update_temporal_fact(db, fact_id, update)
    if not result:
        raise HTTPException(status_code=404, detail="Temporal fact not found")
    return result


@router.post("/temporal/facts/{fact_id}/supersede")
def supersede_temporal_fact_endpoint(fact_id: str, new_fact_id: str, request: Request, db: Session = Depends(get_db)):
    session = _require_bound_session_scope(request, db)
    existing = db.query(TemporalFactModel).filter(
        TemporalFactModel.id == fact_id,
        TemporalFactModel.person_id == str(session.person_id),
    ).first()
    replacement = db.query(TemporalFactModel).filter(
        TemporalFactModel.id == new_fact_id,
        TemporalFactModel.person_id == str(session.person_id),
    ).first()
    if existing is None or replacement is None:
        raise HTTPException(status_code=404, detail="Temporal fact not found")

    _require_full_record_access(request)
    require_caregiver_permission(db, existing.person_id, session.caregiver_id, "correct_records")
    result = supersede_temporal_fact(db, fact_id, new_fact_id)
    if not result:
        raise HTTPException(status_code=404, detail="Temporal fact not found")
    return {"id": result.id, "status": result.status.value, "superseded_by_fact_id": result.superseded_by_fact_id}


@router.get("/temporal/facts/{person_id}", response_model=List[TemporalFactSchema])
def list_temporal_facts(person_id: str, request: Request, subject_type: Optional[str] = None, subject_id: Optional[str] = None, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    query = db.query(TemporalFactModel).filter(TemporalFactModel.person_id == person_id)
    if subject_type:
        query = query.filter(TemporalFactModel.subject_type == subject_type)
    if subject_id:
        query = query.filter(TemporalFactModel.subject_id == subject_id)
    return query.order_by(TemporalFactModel.created_at.desc()).all()


@router.post("/temporal/relations", response_model=TemporalRelationSchema)
def create_temporal_relation_endpoint(relation: TemporalRelationCreate, request: Request, db: Session = Depends(get_db)):
    session = _require_session_scope(request, db, relation.person_id)

    _require_full_record_access(request)
    require_caregiver_permission(db, relation.person_id, session.caregiver_id, "add_evidence")
    _require_person_scoped_temporal_references(
        db, relation.person_id,
        fact_ids=[relation.fact_a_id, relation.fact_b_id],
        evidence_ids=relation.evidence_ids,
    )
    return create_temporal_relation(db, relation)


@router.get("/temporal/relations/{person_id}", response_model=List[TemporalRelationSchema])
def list_temporal_relations(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    return db.query(TemporalRelationModel).filter(TemporalRelationModel.person_id == person_id).order_by(TemporalRelationModel.created_at.desc()).all()


@router.post("/temporal/reference-frames", response_model=TemporalReferenceFrameSchema)
def create_reference_frame_endpoint(frame: TemporalReferenceFrameCreate, request: Request, db: Session = Depends(get_db)):
    session = _require_session_scope(request, db, frame.person_id)

    _require_full_record_access(request)
    require_caregiver_permission(db, frame.person_id, session.caregiver_id, "add_evidence")
    _require_person_scoped_temporal_references(
        db, frame.person_id,
        fact_ids=[frame.source_fact_id] if frame.source_fact_id else [],
        event_ids=[frame.source_event_id] if frame.source_event_id else [],
    )
    return create_temporal_reference_frame(db, frame.person_id, frame.name, frame.reference_time, frame.source_event_id, frame.source_fact_id)


@router.get("/temporal/reference-frames/{person_id}", response_model=List[TemporalReferenceFrameSchema])
def list_reference_frames(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    return db.query(TemporalReferenceFrameModel).filter(TemporalReferenceFrameModel.person_id == person_id).order_by(TemporalReferenceFrameModel.created_at.desc()).all()


@router.post("/temporal/relative-time", response_model=RelativeTimeResolution)
def resolve_relative_time_endpoint(person_id: str, expression: str, request: Request, reference_frame_id: Optional[str] = None, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    return resolve_relative_time(db, person_id, expression, reference_frame_id)


@router.post("/temporal/infer-relation")
def infer_relation_endpoint(fact_a_id: str, fact_b_id: str, request: Request, db: Session = Depends(get_db)):
    session = _require_bound_session_scope(request, db)
    fact_a = db.query(TemporalFactModel).filter(
        TemporalFactModel.id == fact_a_id,
        TemporalFactModel.person_id == str(session.person_id),
    ).first()
    fact_b = db.query(TemporalFactModel).filter(
        TemporalFactModel.id == fact_b_id,
        TemporalFactModel.person_id == str(session.person_id),
    ).first()
    if fact_a is None or fact_b is None:
        raise HTTPException(status_code=404, detail="Temporal facts not found")

    _require_full_record_access(request)
    result = infer_temporal_relation(db, fact_a_id, fact_b_id)
    if not result:
        raise HTTPException(status_code=404, detail="Unable to infer relation")
    return result


@router.get("/temporal/conflicts/{person_id}")
def list_temporal_conflicts(person_id: str, request: Request, subject_type: Optional[str] = None, subject_id: Optional[str] = None, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    return detect_temporal_conflicts(db, person_id, subject_type, subject_id)


@router.post("/temporal/contradictions", response_model=TemporalContradictionSchema)
def create_temporal_contradiction_endpoint(contradiction: TemporalContradictionCreate, request: Request, db: Session = Depends(get_db)):
    session = _require_session_scope(request, db, contradiction.person_id)

    _require_full_record_access(request)
    require_caregiver_permission(db, contradiction.person_id, session.caregiver_id, "add_evidence")
    _require_person_scoped_temporal_references(
        db, contradiction.person_id,
        fact_ids=[contradiction.fact_a_id, contradiction.fact_b_id],
        evidence_ids=contradiction.evidence_ids,
    )
    if contradiction.resolved_by_caregiver_id and str(contradiction.resolved_by_caregiver_id) != str(session.caregiver_id):
        raise HTTPException(status_code=403, detail="Temporal contradiction attribution must match the authenticated caregiver.")
    return create_temporal_contradiction(
        db,
        contradiction.model_copy(update={
            "resolved_by_caregiver_id": session.caregiver_id
            if contradiction.resolved_by_caregiver_id else None
        }),
    )


@router.patch("/temporal/contradictions/{contradiction_id}", response_model=TemporalContradictionSchema)
def update_temporal_contradiction_endpoint(contradiction_id: str, update: TemporalContradictionUpdate, request: Request, db: Session = Depends(get_db)):
    existing = db.query(TemporalContradictionModel).filter(TemporalContradictionModel.id == contradiction_id).first()
    if existing is None:
        raise HTTPException(status_code=404, detail="Temporal contradiction not found")
    session = _require_session_scope(request, db, existing.person_id)

    _require_full_record_access(request)
    require_caregiver_permission(db, existing.person_id, session.caregiver_id, "correct_records")
    if "evidence_ids" in update.model_fields_set:
        _require_person_scoped_temporal_references(
            db, existing.person_id, evidence_ids=update.evidence_ids,
        )
    if update.resolved_by_caregiver_id and str(update.resolved_by_caregiver_id) != str(session.caregiver_id):
        raise HTTPException(status_code=403, detail="Temporal contradiction attribution must match the authenticated caregiver.")
    # Preserve the existing resolver attribution when this patch only
    # changes notes/status. The update schema intentionally supports partial
    # updates, so omitted fields must not be rewritten to null.
    result = update_temporal_contradiction(db, contradiction_id, update)
    if not result:
        raise HTTPException(status_code=404, detail="Temporal contradiction not found")
    return result


@router.get("/temporal/check-conflict")
def check_temporal_conflict_endpoint(fact_a_id: str, fact_b_id: str, request: Request, db: Session = Depends(get_db)):
    fact_a = db.query(TemporalFactModel).filter(TemporalFactModel.id == fact_a_id).first()
    fact_b = db.query(TemporalFactModel).filter(TemporalFactModel.id == fact_b_id).first()
    if fact_a is None or fact_b is None or fact_a.person_id != fact_b.person_id:
        raise HTTPException(status_code=404, detail="Temporal facts not found")
    _require_session_scope(request, db, fact_a.person_id)

    _require_full_record_access(request)
    result = check_temporal_conflict(db, fact_a_id, fact_b_id)
    if not result:
        return {"has_conflict": False}
    return {"has_conflict": True, **result}


@router.get("/temporal/view/{person_id}", response_model=TemporalViewAtPoint)
def get_temporal_view_endpoint(person_id: str, point_in_time: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    point = datetime.fromisoformat(point_in_time.replace("Z", "+00:00"))
    return get_temporal_view_at_point(db, person_id, point)


@router.get("/temporal/subject/{person_id}/{subject_type}/{subject_id}", response_model=SubjectTemporalView)
def get_subject_temporal_view_endpoint(person_id: str, subject_type: str, subject_id: str, request: Request, db: Session = Depends(get_db)):
    _require_session_scope(request, db, person_id)

    _require_full_record_access(request)
    return get_subject_temporal_view(db, person_id, subject_type, subject_id)


@router.get("/temporal/duration/{fact_id}")
def get_duration_endpoint(fact_id: str, request: Request, db: Session = Depends(get_db)):
    session = _require_bound_session_scope(request, db)
    fact_scope = db.query(TemporalFactModel).filter(
        TemporalFactModel.id == fact_id,
        TemporalFactModel.person_id == str(session.person_id),
    ).first()
    if fact_scope is None:
        raise HTTPException(status_code=404, detail="Temporal fact not found")

    _require_full_record_access(request)
    result = calculate_duration(db, fact_id)
    if not result:
        raise HTTPException(status_code=404, detail="Temporal fact not found")
    return result


@router.get("/temporal/status/{fact_id}")
def get_temporal_status_endpoint(fact_id: str, request: Request, reference_time: Optional[str] = None, db: Session = Depends(get_db)):
    session = _require_bound_session_scope(request, db)
    fact = db.query(TemporalFactModel).filter(
        TemporalFactModel.id == fact_id,
        TemporalFactModel.person_id == str(session.person_id),
    ).first()
    if not fact:
        raise HTTPException(status_code=404, detail="Temporal fact not found")

    _require_full_record_access(request)
    ref = datetime.fromisoformat(reference_time.replace("Z", "+00:00")) if reference_time else None
    status = classify_temporal_status(fact, ref)
    return {"fact_id": fact_id, "temporal_status": status}




# Only the session-scoped, explicit-approval API is exposed. The legacy
# unscoped action router remains intentionally unmounted.
router.include_router(registered_actions_router)
