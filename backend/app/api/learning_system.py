"""Caregiver-scoped product learning APIs; never mutate the Living Care Record."""
import hashlib
import os
import math
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field, ConfigDict, field_validator
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.models.anonymous_session import AnonymousSession
from app.models.collaboration import ConsentRecord
from app.models.privacy_delivery import AuditLogEvent
from app.models.learning_system import ProductUsageEvent, ProductFeedback, LearningSignal, LearningAggregate, LearningImprovement
from app.services.caregiver_permissions import require_caregiver_permission
from app.services.improvement_learning import redact_improvement_text
from app.services.continuous_learning import refresh_learning_aggregates

router = APIRouter(prefix="/learning", tags=["continuous-learning"])
WORKFLOWS = {"daily_care", "documents", "companion", "lcr", "appointments", "handoffs", "onboarding", "settings"}
EVENTS = {
    "workflow_started", "workflow_completed", "workflow_abandoned", "validation_failed",
    "save_failed", "ai_suggestion_accepted", "ai_suggestion_corrected", "ai_suggestion_rejected",
    "retrieval_empty", "document_extraction_failed", "document_review_corrected",
    "appointment_created", "handoff_shared", "navigation_repeated", "api_write_succeeded", "api_write_failed",
}
FAILURES = {"validation_failed", "save_failed", "retrieval_empty", "document_extraction_failed", "document_review_corrected", "ai_suggestion_corrected", "ai_suggestion_rejected", "api_write_failed"}
PROPERTIES = {"stage", "attempt_count", "duration_bucket", "task_key", "task_instance_id", "adaptation_version", "failure_code", "source_kind", "surface", "result_count_bucket", "correction_kind", "latency_bucket", "entry_point"}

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
        allowed = {"confusing", "difficult", "missing_feature", "incorrect_ai", "missing_context", "too_many_questions", "document_problem", "positive", "other", "help_improve", "human_validation"}
        value = value.strip().lower()
        if value not in allowed: raise ValueError("Unsupported feedback category")
        return value

    @field_validator("workflow")
    @classmethod
    def check_feedback_workflow(cls, value):
        if value is not None and value not in WORKFLOWS: raise ValueError("Unsupported workflow")
        return value

def _has_learning_consent(consent: Optional[ConsentRecord]) -> bool:
    return bool(
        consent and consent.revoked_at is None
        and consent.data_improvement_consent is True
        and consent.medical_disclaimer_acknowledged is True
        and consent.privacy_model_acknowledged is True
        and consent.multi_caregiver_acknowledged is True
        and consent.no_advertising_acknowledged is True
    )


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

def _update_signal(db, person_id, caregiver_id, workflow, event_name):
    if event_name not in FAILURES:
        return
    since = datetime.now(timezone.utc) - timedelta(days=30)
    rows = db.query(ProductUsageEvent).filter(
        ProductUsageEvent.person_id == person_id,
        ProductUsageEvent.caregiver_id == caregiver_id,
        ProductUsageEvent.workflow == workflow,
        ProductUsageEvent.event_name == event_name,
        ProductUsageEvent.occurred_at >= since,
    ).order_by(ProductUsageEvent.occurred_at.desc()).limit(20).all()
    if len(rows) < 3:
        return
    fingerprint = hashlib.sha256(f"{person_id}:{caregiver_id}:{workflow}:{event_name}".encode()).hexdigest()
    evidence = [row.id for row in rows]
    # No calibrated probability model exists; keep confidence at zero and use the observed count only.
    confidence = 0.0
    statement = pg_insert(LearningSignal.__table__).values(
        id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id, signal_type=event_name,
        workflow=workflow, fingerprint=fingerprint, evidence_count=len(rows),
        confidence=confidence, evidence_event_ids=evidence, status="needs_review",
    ).on_conflict_do_update(
        constraint="uq_learning_signal_person_caregiver_fingerprint",
        set_={
            "evidence_count": len(rows),
            "confidence": confidence,
            "evidence_event_ids": evidence,
            "status": "needs_review",
            "reviewer_id": None,
            "reviewed_at": None,
            "resolution_note": None,
        },
    )
    db.execute(statement)



class LearningSignalReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str
    resolution_note: Optional[str] = Field(default=None, max_length=2000)

    @field_validator("status")
    @classmethod
    def valid_signal_review_status(cls, value):
        if value not in {"triaged", "resolved", "rejected"}:
            raise ValueError("Unsupported learning signal review status")
        return value


class FeedbackReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str
    resolution_note: Optional[str] = Field(default=None, max_length=2000)

    @field_validator("status")
    @classmethod
    def valid_review_status(cls, value):
        if value not in {"triaged", "resolved", "rejected"}:
            raise ValueError("Unsupported feedback review status")
        return value


class ImprovementCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    aggregate_id: str = Field(min_length=1, max_length=36)
    title: str = Field(min_length=5, max_length=180)
    hypothesis: str = Field(min_length=10, max_length=3000)
    success_criteria: dict[str, Any] = Field(default_factory=dict)
    baseline_metrics: dict[str, Any] = Field(default_factory=dict)


class ImprovementUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str
    result_metrics: dict[str, Any] = Field(default_factory=dict)
    verification_note: Optional[str] = Field(default=None, max_length=3000)
    verification_artifact_ref: Optional[str] = Field(default=None, max_length=255)

    @field_validator("status")
    @classmethod
    def valid_improvement_status(cls, value):
        if value not in {"approved", "testing", "verified", "rejected"}:
            raise ValueError("Unsupported improvement status")
        return value


def _safe_metrics(value: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(value, dict) or len(value) > 20:
        raise HTTPException(status_code=422, detail="Metric payload is invalid.")
    safe = {}
    for key, item in value.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", key):
            raise HTTPException(status_code=422, detail="Metric key is invalid.")
        if isinstance(item, bool):
            safe[key] = item
        elif isinstance(item, int) and abs(item) <= 10**12:
            safe[key] = item
        elif isinstance(item, float) and math.isfinite(item) and abs(item) <= 10**12:
            safe[key] = item
        elif isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9_.:% -]{1,80}", item):
            safe[key] = item
        else:
            raise HTTPException(status_code=422, detail="Metrics must be bounded scalar values, not free text.")
    return safe


def _learning_reviewer(
    token: Optional[str] = Header(default=None, alias="X-SolenOS-Learning-Reviewer-Token"),
) -> str:
    expected = os.getenv("SOLENOS_LEARNING_REVIEWER_TOKEN", "").strip()
    reviewer_id = os.getenv("SOLENOS_LEARNING_REVIEWER_ID", "").strip()
    if len(expected) < 32 or not reviewer_id or len(reviewer_id) > 120:
        raise HTTPException(status_code=503, detail="Learning review access is not configured.")
    import hmac
    if not token or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="Invalid learning reviewer credentials.")
    return reviewer_id


def _audit_learning_review(db: Session, reviewer_id: str, action: str, target_type: str, target_id: str, metadata: dict):
    db.add(AuditLogEvent(
        actor_id=reviewer_id,
        subject_id=None,
        person_id=None,
        caregiver_id=None,
        action=action,
        target_type=target_type,
        target_id=target_id,
        occurred_at=datetime.now(timezone.utc),
        outcome="success",
        policy_version="continuous-learning-review-v1",
        record_metadata=metadata,
    ))

@router.post("/usage-events")
def ingest_usage_events(payload: UsageBatch, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    consent = db.query(ConsentRecord).filter_by(person_id=person_id, caregiver_id=caregiver_id).first()
    if not _has_learning_consent(consent):
        return {"accepted": 0, "duplicates": 0, "skipped": "improvement_consent_not_granted"}
    since = datetime.now(timezone.utc) - timedelta(days=1)
    count = db.query(func.count(ProductUsageEvent.id)).filter(
        ProductUsageEvent.person_id == person_id, ProductUsageEvent.caregiver_id == caregiver_id, ProductUsageEvent.received_at >= since).scalar() or 0
    if count + len(payload.events) > 1000:
        raise HTTPException(status_code=429, detail="Usage event limit reached. Retry later.")
    accepted = duplicates = 0
    try:
        for item in payload.events:
            existing = db.query(ProductUsageEvent.id).filter_by(person_id=person_id, caregiver_id=caregiver_id, idempotency_key=item.idempotency_key).first()
            if existing:
                duplicates += 1
                continue
            occurred = item.occurred_at.astimezone(timezone.utc) if item.occurred_at.tzinfo else item.occurred_at.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            if occurred < now - timedelta(days=30) or occurred > now + timedelta(minutes=5):
                raise HTTPException(status_code=422, detail="Usage event timestamp is outside the accepted window.")
            properties = _properties(item.properties)
            has_task_key = "task_key" in properties
            has_task_instance = "task_instance_id" in properties
            if has_task_key != has_task_instance:
                raise HTTPException(status_code=422, detail="Measured task events need both a task type and task reference.")
            if has_task_instance and item.event_name not in {"workflow_started", "workflow_completed"}:
                raise HTTPException(status_code=422, detail="Task timing references are only valid on workflow start and completion.")
            if has_task_instance and (
                not re.fullmatch(r"[a-z][a-z0-9_]{1,63}", str(properties["task_key"]))
                or not re.fullmatch(r"[A-Za-z0-9_-]{12,64}", str(properties["task_instance_id"]))
                or isinstance(properties.get("adaptation_version"), bool)
                or not isinstance(properties.get("adaptation_version"), int)
                or not 0 <= properties["adaptation_version"] <= 10000
            ):
                raise HTTPException(status_code=422, detail="The measured task reference is not valid.")
            event = ProductUsageEvent(
                person_id=person_id, caregiver_id=caregiver_id, idempotency_key=item.idempotency_key,
                event_name=item.event_name, workflow=item.workflow, outcome=item.outcome,
                properties=properties,
                occurred_at=occurred)
            db.add(event)
            db.flush()
            accepted += 1
            _update_signal(db, person_id, caregiver_id, item.workflow, item.event_name)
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
    consent = db.query(ConsentRecord).filter_by(person_id=person_id, caregiver_id=caregiver_id).first()
    if not _has_learning_consent(consent):
        raise HTTPException(status_code=403, detail="Optional improvement feedback requires verified privacy acknowledgements and explicit opt-in.")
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
    refresh_learning_aggregates(db)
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
        LearningSignal.person_id == person_id, LearningSignal.caregiver_id == caregiver_id, LearningSignal.status == "needs_review").scalar() or 0
    return {"window_days": 30, "usage_events": {name: count for name, count in rows},
        "feedback_submissions": feedback, "unreviewed_signals": signals,
        "interpretation": "Observed interaction counts are not proof of caregiver intent or clinical facts."}


@router.get("/reviewer/feedback")
def reviewer_feedback(
    status: str = "received",
    limit: int = 50,
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    if status not in {"received", "triaged", "resolved", "rejected", "withdrawn", "all"}:
        raise HTTPException(status_code=422, detail="Unsupported feedback filter.")
    limit = max(1, min(int(limit), 100))
    query = db.query(ProductFeedback).filter(ProductFeedback.withdrawn_at.is_(None))
    if status != "all":
        query = query.filter(ProductFeedback.status == status)
    rows = query.order_by(ProductFeedback.created_at.asc()).limit(limit).all()
    _audit_learning_review(db, reviewer_id, "learning.feedback_list_accessed", "product_feedback", "list", {"returned": len(rows), "status_filter": status})
    db.commit()
    return {
        "reviewer_id": reviewer_id,
        "feedback": [{
            "id": row.id, "category": row.category, "workflow": row.workflow,
            "rating": row.rating, "detail": row.detail, "status": row.status,
            "created_at": row.created_at, "reviewed_at": row.reviewed_at,
            "resolution_note": row.resolution_note,
        } for row in rows],
    }


@router.patch("/reviewer/feedback/{feedback_id}")
def review_product_feedback(
    feedback_id: str,
    payload: FeedbackReviewInput,
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    row = db.query(ProductFeedback).filter(
        ProductFeedback.id == feedback_id,
        ProductFeedback.withdrawn_at.is_(None),
    ).with_for_update().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Feedback was not found.")
    allowed = {
        "received": {"triaged", "resolved", "rejected"},
        "triaged": {"resolved", "rejected"},
    }
    if payload.status not in allowed.get(row.status, set()):
        raise HTTPException(status_code=409, detail="This feedback item cannot move to that status.")
    if payload.status in {"resolved", "rejected"} and not (payload.resolution_note or "").strip():
        raise HTTPException(status_code=422, detail="A resolution note is required.")
    row.status = payload.status
    row.resolution_note = (payload.resolution_note or "").strip() or None
    row.reviewer_id = reviewer_id
    row.reviewed_at = datetime.now(timezone.utc)
    _audit_learning_review(db, reviewer_id, "learning.feedback_reviewed", "product_feedback", row.id,
        {"status": row.status, "category": row.category})
    db.commit()
    return {"id": row.id, "status": row.status, "reviewed_at": row.reviewed_at}



@router.get("/reviewer/signals")
def reviewer_learning_signals(
    status: str = "needs_review",
    limit: int = 50,
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    if status not in {"needs_review", "triaged", "resolved", "rejected", "all"}:
        raise HTTPException(status_code=422, detail="Unsupported learning signal filter.")
    limit = max(1, min(int(limit), 100))
    query = db.query(LearningSignal)
    if status != "all":
        query = query.filter(LearningSignal.status == status)
    rows = query.order_by(LearningSignal.created_at.asc()).limit(limit).all()
    _audit_learning_review(
        db, reviewer_id, "learning.signals_list_accessed", "learning_signal", "list",
        {"returned": len(rows), "status_filter": status},
    )
    db.commit()
    # Deliberately omit person IDs, caregiver IDs and evidence-event IDs.
    return {
        "reviewer_id": reviewer_id,
        "signals": [{
            "id": row.id,
            "signal_type": row.signal_type,
            "workflow": row.workflow,
            "evidence_count": row.evidence_count,
            "status": row.status,
            "created_at": row.created_at,
            "reviewed_at": row.reviewed_at,
            "resolution_note": row.resolution_note,
        } for row in rows],
    }


@router.patch("/reviewer/signals/{signal_id}")
def review_learning_signal(
    signal_id: str,
    payload: LearningSignalReviewInput,
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    row = db.query(LearningSignal).filter(LearningSignal.id == signal_id).with_for_update().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Learning signal was not found.")
    allowed = {
        "needs_review": {"triaged", "resolved", "rejected"},
        "triaged": {"resolved", "rejected"},
    }
    if payload.status not in allowed.get(row.status, set()):
        raise HTTPException(status_code=409, detail="This learning signal cannot move to that status.")
    if payload.status in {"resolved", "rejected"} and not (payload.resolution_note or "").strip():
        raise HTTPException(status_code=422, detail="A resolution note is required.")
    row.status = payload.status
    row.reviewer_id = reviewer_id
    row.reviewed_at = datetime.now(timezone.utc)
    row.resolution_note = (payload.resolution_note or "").strip() or None
    _audit_learning_review(
        db, reviewer_id, "learning.signal_reviewed", "learning_signal", row.id,
        {"status": row.status, "workflow": row.workflow, "signal_type": row.signal_type,
         "evidence_count": row.evidence_count},
    )
    db.commit()
    return {"id": row.id, "status": row.status, "reviewed_at": row.reviewed_at}

@router.post("/reviewer/aggregate")
def compute_learning_aggregates(
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    window_end = datetime.now(timezone.utc)
    window_start = window_end - timedelta(days=30)
    grouped = db.query(
        ProductUsageEvent.workflow,
        ProductUsageEvent.event_name,
        func.count(ProductUsageEvent.id).label("event_count"),
        func.count(func.distinct(ProductUsageEvent.person_id)).label("distinct_people"),
    ).filter(
        ProductUsageEvent.occurred_at >= window_start,
        ProductUsageEvent.occurred_at <= window_end,
    ).group_by(
        ProductUsageEvent.workflow, ProductUsageEvent.event_name,
    ).having(
        func.count(func.distinct(ProductUsageEvent.person_id)) >= 5,
    ).all()
    updated = 0
    for workflow, event_name, event_count, distinct_people in grouped:
        fingerprint = hashlib.sha256(
            f"{workflow}:{event_name}:{window_end.date().isoformat()}".encode()
        ).hexdigest()
        existing = db.query(LearningAggregate).filter_by(fingerprint=fingerprint).with_for_update().first()
        if existing and (
            existing.event_count != int(event_count)
            or existing.distinct_people != int(distinct_people)
        ):
            db.query(LearningImprovement).filter_by(aggregate_id=existing.id).delete(synchronize_session=False)
            existing.status = "needs_review"
        statement = pg_insert(LearningAggregate.__table__).values(
            id=str(uuid.uuid4()), workflow=workflow, event_name=event_name,
            event_count=int(event_count), distinct_people=int(distinct_people),
            minimum_subject_threshold=5, fingerprint=fingerprint,
            window_start=window_start, window_end=window_end, status="needs_review",
        ).on_conflict_do_update(
            constraint="uq_learning_aggregate_fingerprint",
            set_={
                "event_count": int(event_count),
                "distinct_people": int(distinct_people),
                "window_start": window_start,
                "window_end": window_end,
            },
        )
        db.execute(statement)
        updated += 1
    feedback_groups = db.query(
        func.coalesce(ProductFeedback.workflow, "settings").label("workflow"),
        ProductFeedback.category,
        func.count(ProductFeedback.id).label("event_count"),
        func.count(func.distinct(ProductFeedback.person_id)).label("distinct_people"),
    ).filter(
        ProductFeedback.created_at >= window_start,
        ProductFeedback.created_at <= window_end,
        ProductFeedback.withdrawn_at.is_(None),
    ).group_by(
        func.coalesce(ProductFeedback.workflow, "settings"),
        ProductFeedback.category,
    ).having(
        func.count(func.distinct(ProductFeedback.person_id)) >= 5,
    ).all()
    for workflow, category, event_count, distinct_people in feedback_groups:
        event_name = f"feedback_{category}"
        fingerprint = hashlib.sha256(
            f"{workflow}:{event_name}:{window_end.date().isoformat()}".encode()
        ).hexdigest()
        existing = db.query(LearningAggregate).filter_by(fingerprint=fingerprint).with_for_update().first()
        if existing and (
            existing.event_count != int(event_count)
            or existing.distinct_people != int(distinct_people)
        ):
            db.query(LearningImprovement).filter_by(aggregate_id=existing.id).delete(synchronize_session=False)
            existing.status = "needs_review"
        statement = pg_insert(LearningAggregate.__table__).values(
            id=str(uuid.uuid4()), workflow=workflow, event_name=event_name,
            event_count=int(event_count), distinct_people=int(distinct_people),
            minimum_subject_threshold=5, fingerprint=fingerprint,
            window_start=window_start, window_end=window_end, status="needs_review",
        ).on_conflict_do_update(
            constraint="uq_learning_aggregate_fingerprint",
            set_={
                "event_count": int(event_count),
                "distinct_people": int(distinct_people),
                "window_start": window_start,
                "window_end": window_end,
            },
        )
        db.execute(statement)
        updated += 1
    _audit_learning_review(db, reviewer_id, "learning.aggregates_computed", "learning_aggregate",
        window_end.date().isoformat(), {"window_days": 30, "minimum_distinct_people": 5, "aggregate_count": updated})
    db.commit()
    return {"aggregates_updated": updated, "minimum_distinct_people": 5, "window_days": 30}


@router.get("/reviewer/aggregates")
def list_learning_aggregates(
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    recent_since = datetime.now(timezone.utc) - timedelta(days=30)
    rows = db.query(LearningAggregate).filter(
        LearningAggregate.window_end >= recent_since,
        LearningAggregate.distinct_people >= 5,
        LearningAggregate.minimum_subject_threshold >= 5,
    ).order_by(LearningAggregate.window_end.desc()).limit(200).all()
    _audit_learning_review(db, reviewer_id, "learning.aggregates_accessed", "learning_aggregate", "list", {"returned": len(rows), "minimum_distinct_people": 5})
    db.commit()
    return {
        "reviewer_id": reviewer_id,
        "minimum_distinct_people": 5,
        "aggregates": [{
            "id": row.id, "workflow": row.workflow, "event_name": row.event_name,
            "event_count": row.event_count, "distinct_people": row.distinct_people,
            "window_start": row.window_start, "window_end": row.window_end,
            "status": row.status,
        } for row in rows],
    }


@router.get("/reviewer/improvements")
def list_learning_improvements(
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    rows = db.query(LearningImprovement).order_by(LearningImprovement.created_at.desc()).limit(200).all()
    _audit_learning_review(db, reviewer_id, "learning.improvements_accessed", "learning_improvement", "list", {"returned": len(rows)})
    db.commit()
    return {
        "reviewer_id": reviewer_id,
        "improvements": [{
            "id": row.id, "aggregate_id": row.aggregate_id, "title": row.title,
            "hypothesis": row.hypothesis, "status": row.status,
            "success_criteria": row.success_criteria, "baseline_metrics": row.baseline_metrics,
            "result_metrics": row.result_metrics, "verification_note": row.verification_note,
            "verification_artifact_ref": row.verification_artifact_ref,
            "created_at": row.created_at, "verified_at": row.verified_at,
        } for row in rows],
    }


@router.post("/reviewer/improvements", status_code=201)
def create_learning_improvement(
    payload: ImprovementCreateInput,
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    aggregate = db.query(LearningAggregate).filter(
        LearningAggregate.id == payload.aggregate_id,
        LearningAggregate.distinct_people >= 5,
        LearningAggregate.minimum_subject_threshold >= 5,
    ).first()
    if aggregate is None:
        raise HTTPException(status_code=404, detail="A qualifying aggregate learning signal was not found.")
    if not payload.success_criteria or not payload.baseline_metrics:
        raise HTTPException(status_code=422, detail="An improvement requires explicit success criteria and baseline metrics.")
    baseline = _safe_metrics(payload.baseline_metrics)
    baseline["source_event_count"] = aggregate.event_count
    baseline["source_distinct_people"] = aggregate.distinct_people
    row = LearningImprovement(
        aggregate_id=aggregate.id, title=payload.title.strip(),
        hypothesis=payload.hypothesis.strip(), status="proposed",
        success_criteria=_safe_metrics(payload.success_criteria), baseline_metrics=baseline,
        result_metrics={}, reviewer_id=reviewer_id,
    )
    db.add(row)
    db.flush()
    _audit_learning_review(db, reviewer_id, "learning.improvement_proposed", "learning_improvement", row.id,
        {"aggregate_id": aggregate.id, "status": "proposed"})
    db.commit()
    return {"id": row.id, "status": row.status, "aggregate_id": row.aggregate_id}


@router.patch("/reviewer/improvements/{improvement_id}")
def update_learning_improvement(
    improvement_id: str,
    payload: ImprovementUpdateInput,
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    row = db.query(LearningImprovement).filter(
        LearningImprovement.id == improvement_id,
    ).with_for_update().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Improvement proposal was not found.")
    allowed = {
        "proposed": {"approved", "rejected"},
        "approved": {"testing", "rejected"},
        "testing": {"verified", "rejected"},
    }
    if payload.status not in allowed.get(row.status, set()):
        raise HTTPException(status_code=409, detail="This improvement cannot move to that status.")
    if payload.status == "verified":
        if not payload.result_metrics or not (payload.verification_note or "").strip() or not (payload.verification_artifact_ref or "").strip():
            raise HTTPException(status_code=422, detail="Verification requires measured results, an evidence note, and a durable test or CI artifact reference.")
        row.verified_at = datetime.now(timezone.utc)
    row.status = payload.status
    row.result_metrics = _safe_metrics(payload.result_metrics)
    row.verification_note = (payload.verification_note or "").strip() or None
    row.verification_artifact_ref = (payload.verification_artifact_ref or "").strip() or None
    _audit_learning_review(db, reviewer_id, "learning.improvement_updated", "learning_improvement", row.id,
        {"status": row.status, "verified": row.status == "verified", "verification_artifact_present": bool(row.verification_artifact_ref)})
    db.commit()
    return {"id": row.id, "status": row.status, "verified_at": row.verified_at}
