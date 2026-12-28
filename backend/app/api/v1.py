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
from app.models.anonymous_session import Anonymous
…[1 chars truncated — re-run with head/grep/tail for full output]…
and_linked_caregiver(db, session_person_id, session_caregiver_id)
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
