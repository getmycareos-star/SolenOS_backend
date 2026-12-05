"""Caregiver-scoped product learning APIs; never mutate the Living Care Record."""
import hashlib
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ConfigDict, field_validator
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.models.anonymous_session import AnonymousSession
from app.models.learning_system import ProductUsageEvent, ProductFeedback, LearningSignal
from app.services.caregiver_permissions import require_caregiver_permission
from app.services.improvement_learning import redact_improvement_text

router = APIRouter(prefix="/learning", tags=["continuous-learning"])
WORKFLOWS = {"daily_care", "documents", "companion", "lcr", "appointments", "handoffs", "onboarding", "settings"}
EVENTS = {
    "workflow_started", "workflow_completed", "workflow_abandoned", "validation_failed",
    "save_failed", "ai_suggestion_accepted", "ai_suggestion_corrected", "ai_suggestion_rejected",
    "retrieval_empty", "document_extraction_failed", "document_review_corrected",
    "appointment_created", "handoff_shared", "navigation_repeated", "api_write_succeeded", "api_write_failed",
}
FAILURES = {"validation_failed", "save_failed", "retrieval_empty", "document_extraction_failed", "document_review_corrected", "ai_suggestion_corrected", "ai_suggestion_rejected", "api_write_failed"}
PROPERTIES = {"stage", "attempt_count", "duration_bucket", "failure_code", "source_kind", "surface", "result_count_bucket", "correction_kind", "latency_bucket", "entry_point"}

class UsageEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: str = Field(min_length=12, max_length=96, pattern=r"^[A-Za-z0-9:_-]+$")
    event_name: str
    workflow: str
    outcome: str = "neutral"
    occurred_at: datetime
    properties: dict[str, Any] = Field(default_factory=dict)

    @field_validator("event_name")
    @classmethod
    def check_event(cls, value):
        if value not in EVENTS: raise ValueError("Unsupported usage event")
        return value

    @field_validator("workflow")
    @classmethod
    def check_workflow(cls, value):
        if value not in WORKFLOWS: raise ValueError("Unsupported workflow")
        return value

    @field_validator("outcome")
    @classmethod
    def check_outcome(cls, value):
        if value not in {"success", "failure", "partial", "abandoned", "neutral"}: raise ValueError("Unsupported outcome")
        return value

class UsageBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    events: list[UsageEvent] = Field(min_length=1, max_length=50)

class FeedbackInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: str = Field(min_length=1, max_length=48)
    workflow: Optional[str] = None
    rating: Optional[int] = Field(default=None, ge=1, le=5)
    detail: Optional[str] = Field(default=None, max_length=4000)

    @field_validator("category")
    @classmethod
    def check_category(cls, value):
        allowed = {"confusing", "difficult", "missing_feature", "incorrect_ai", "missing_context", "too_many_questions", "document_problem", "positive", "other"}
        value = value.strip().lower()
        if value not in allowed: raise ValueError("Unsupported feedback category")
        return value

    @field_validator("workflow")
    @classmethod
    def check_feedback_workflow(cls, value):
        if value is not None and value not in WORKFLOWS: raise ValueError("Unsupported workflow")
        return value

def _scope(request: Request, db: Session):
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="A valid caregiver session is required.")
    digest = hashlib.sha256(token.strip().encode()).hexdigest()
    session = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == digest,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).first()
    if session is None: raise HTTPException(status_code=401, detail="A valid caregiver session is required.")
    person_id, caregiver_id = str(session.person_id), str(session.caregiver_id)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr", request_id=getattr(request.state, "request_id", None))
    return person_id, caregiver_id

def _properties(value):
    if not isinstance(value, dict) or len(value) > 10:
        raise HTTPException(status_code=422, detail="Usage event properties are invalid.")
    result = {}
    for key, item in value.items():
        if key not in PROPERTIES: raise HTTPException(status_code=422, detail="Unsupported usage event property.")
        if isinstance(item, bool): result[key] = item
        elif isinstance(item, int) and -100000 <= item <= 100000: result[key] = item
        elif isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", item): result[key] = item
        else: raise HTTPException(status_code=422, detail="Usage event property value is invalid.")
    return result

def _update_signal(db, person_id, workflow, event_name):
    if event_name not in FAILURES:
        return
    since = datetime.now(timezone.utc) - timedelta(days=30)
    rows = db.query(ProductUsageEvent).filter(
        ProductUsageEvent.person_id == person_id,
        ProductUsageEvent.workflow == workflow,
        ProductUsageEvent.event_name == event_name,
        ProductUsageEvent.occurred_at >= since,
    ).order_by(ProductUsageEvent.occurred_at.desc()).limit(20).all()
    if len(rows) < 3:
        return
    fingerprint = hashlib.sha256(f"{person_id}:{workflow}:{event_name}".encode()).hexdigest()
    evidence = [row.id for row in rows]
    confidence = min(0.60, 0.25 + len(rows) * 0.01)
    statement = pg_insert(LearningSignal.__table__).values(
        id=str(uuid.uuid4()), person_id=person_id, signal_type=event_name,
        workflow=workflow, fingerprint=fingerprint, evidence_count=len(rows),
        confidence=confidence, evidence_event_ids=evidence, status="needs_review",
    ).on_conflict_do_update(
        constraint="uq_learning_signal_person_fingerprint",
        set_={
            "evidence_count": len(rows),
            "confidence": confidence,
            "evidence_event_ids": evidence,
            "status": "needs_review",
        },
    )
    db.execute(statement)

@router.post("/usage-events")
def ingest_usage_events(payload: UsageBatch, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    since = datetime.now(timezone.utc) - timedelta(days=1)
    count = db.query(func.count(ProductUsageEvent.id)).filter(
        ProductUsageEvent.person_id == person_id, ProductUsageEvent.received_at >= since).scalar() or 0
    if count + len(payload.events) > 1000:
        raise HTTPException(status_code=429, detail="Usage event limit reached. Retry later.")
    accepted = duplicates = 0
    try:
        for item in payload.events:
            existing = db.query(ProductUsageEvent.id).filter_by(person_id=person_id, idempotency_key=item.idempotency_key).first()
            if existing:
                duplicates += 1
                continue
            occurred = item.occurred_at.astimezone(timezone.utc) if item.occurred_at.tzinfo else item.occurred_at.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            if occurred < now - timedelta(days=30) or occurred > now + timedelta(minutes=5):
                raise HTTPException(status_code=422, detail="Usage event timestamp is outside the accepted window.")
            event = ProductUsageEvent(
                person_id=person_id, caregiver_id=caregiver_id, idempotency_key=item.idempotency_key,
                event_name=item.event_name, workflow=item.workflow, outcome=item.outcome,
                properties=_properties(item.properties),
                occurred_at=occurred)
            db.add(event)
            db.flush()
            accepted += 1
            _update_signal(db, person_id, item.workflow, item.event_name)
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="A usage event conflicted with an existing event. Retry with stable idempotency keys.") from exc
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Usage learning could not be saved. Care-record operations are unaffected.") from exc
    return {"accepted": accepted, "duplicates": duplicates}

@router.post("/feedback", status_code=201)
def submit_feedback(payload: FeedbackInput, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    detail = redact_improvement_text(payload.detail or "")[:4000] or None
    row = ProductFeedback(person_id=person_id, caregiver_id=caregiver_id, category=payload.category,
        workflow=payload.workflow, rating=payload.rating, detail=detail, status="received")
    try:
        db.add(row); db.commit(); db.refresh(row)
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Feedback could not be saved. Please retry.") from exc
    return {"id": row.id, "category": row.category, "status": row.status, "created_at": row.created_at}

@router.get("/feedback")
def list_feedback(request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    rows = db.query(ProductFeedback).filter(
        ProductFeedback.person_id == person_id, ProductFeedback.caregiver_id == caregiver_id,
        ProductFeedback.withdrawn_at.is_(None)).order_by(ProductFeedback.created_at.desc()).limit(100).all()
    return [{"id": r.id, "category": r.category, "workflow": r.workflow, "rating": r.rating,
        "detail": r.detail, "status": r.status, "created_at": r.created_at} for r in rows]

@router.delete("/feedback/{feedback_id}", status_code=204)
def withdraw_feedback(feedback_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    row = db.query(ProductFeedback).filter(
        ProductFeedback.id == feedback_id, ProductFeedback.person_id == person_id,
        ProductFeedback.caregiver_id == caregiver_id, ProductFeedback.withdrawn_at.is_(None)).with_for_update().first()
    if row is None: raise HTTPException(status_code=404, detail="Feedback was not found.")
    row.detail = None; row.status = "withdrawn"; row.withdrawn_at = datetime.now(timezone.utc)
    db.commit()
    return None

@router.get("/summary")
def learning_summary(request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    since = datetime.now(timezone.utc) - timedelta(days=30)
    rows = db.query(ProductUsageEvent.event_name, func.count(ProductUsageEvent.id)).filter(
        ProductUsageEvent.person_id == person_id, ProductUsageEvent.caregiver_id == caregiver_id,
        ProductUsageEvent.occurred_at >= since).group_by(ProductUsageEvent.event_name).all()
    feedback = db.query(func.count(ProductFeedback.id)).filter(
        ProductFeedback.person_id == person_id, ProductFeedback.caregiver_id == caregiver_id,
        ProductFeedback.withdrawn_at.is_(None)).scalar() or 0
    signals = db.query(func.count(LearningSignal.id)).filter(
        LearningSignal.person_id == person_id, LearningSignal.status == "needs_review").scalar() or 0
    return {"window_days": 30, "usage_events": {name: count for name, count in rows},
        "feedback_submissions": feedback, "unreviewed_signals": signals,
        "interpretation": "Observed interaction counts are not proof of caregiver intent or clinical facts."}
