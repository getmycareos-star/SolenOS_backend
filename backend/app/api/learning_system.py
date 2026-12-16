"""Caregiver-scoped product learning APIs; never mutate the Living Care Record."""
import hashlib
import os
import math
import re
import uuid
import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field, ConfigDict, field_validator
from sqlalchemy import func, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.models.anonymous_session import AnonymousSession
from app.models.collaboration import ConsentRecord
from app.models.caregiver_adaptation import CaregiverAdaptationProfile, CaregiverAdaptationRevision
from app.models.privacy_delivery import AuditLogEvent
from app.models.learning_system import ProductUsageEvent, ProductFeedback, LearningSignal, LearningAggregate, LearningImprovement, LearningReviewerCredential, LearningChangeExecution
from app.services.caregiver_permissions import require_caregiver_permission
from app.services.learning_deidentification import screen_feedback_detail
from app.services.continuous_learning import refresh_learning_aggregates
from app.services.learning_experiments import (
    VerificationEvidence, baseline_hash, design_gaps, evidence_binding, as_utc,
    guardrail_breaches, stop_condition_hits, success_criteria_failures,
)
from app.services.github_experiment_verification import (
    GitHubEvidenceError, GitHubEvidenceUnavailable, verify_github_actions_evidence,
)
from app.services.learning_maintenance import recompute_learning_aggregates, AGGREGATION_WINDOW_DAYS, RECURRENCE_WINDOW_DAYS

router = APIRouter(prefix="/learning", tags=["continuous-learning"])
WORKFLOWS = {"daily_care", "documents", "companion", "lcr", "appointments", "handoffs", "onboarding", "settings"}
EVENTS = {
    "workflow_started", "workflow_completed", "workflow_abandoned", "validation_failed",
    "save_failed", "ai_suggestion_accepted", "ai_suggestion_corrected", "ai_suggestion_rejected",
    "retrieval_empty", "document_extraction_failed", "document_review_corrected",
    "appointment_created", "handoff_shared", "navigation_repeated",
    "duplicate_entry_detected", "duplicate_entry_candidate",
    "repeated_information_requested", "history_reexplained",
    "unnecessary_clarification", "manual_reconciliation_required",
    "context_reuse_succeeded", "context_reuse_failed",
    "api_write_succeeded", "api_write_failed",
}
FAILURES = {
    "validation_failed", "save_failed", "retrieval_empty", "document_extraction_failed",
    "document_review_corrected", "ai_suggestion_corrected", "ai_suggestion_rejected",
    "workflow_abandoned", "navigation_repeated", "duplicate_entry_detected",
    "repeated_information_requested", "history_reexplained", "unnecessary_clarification",
    "manual_reconciliation_required", "context_reuse_failed", "api_write_failed",
}
PROPERTIES = {
    "stage", "attempt_count", "duration_bucket", "task_key", "task_instance_id",
    "task_elapsed_ms", "adaptation_version", "failure_code", "source_kind", "surface",
    "result_count_bucket", "correction_kind", "latency_bucket", "entry_point", "action",
    "purpose", "decision", "requested_status", "reuse_result", "clarification_reason", "detection_scope",
    "matched_source_count", "duplicate_kind", "response_latency_ms",
}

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
        if isinstance(item, bool):
            if key in {"task_elapsed_ms", "response_latency_ms"}:
                raise HTTPException(status_code=422, detail="Measured durations must be integer milliseconds.")
            result[key] = item
        elif isinstance(item, int) and (
            (-100000 <= item <= 100000 and key not in {"task_elapsed_ms", "response_latency_ms"})
            or (key in {"task_elapsed_ms", "response_latency_ms"} and 0 <= item <= 1800000)
        ): result[key] = item
        elif isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", item): result[key] = item
        else: raise HTTPException(status_code=422, detail="Usage event property value is invalid.")
    return result

def _adaptation_version_at(db, person_id: str, caregiver_id: str, occurred_at: datetime) -> int:
    """Resolve the server-recorded adaptation version active at event time."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true)"
        ), {"person_id": str(person_id), "caregiver_id": str(caregiver_id)})
    revision = db.query(CaregiverAdaptationRevision).filter(
        CaregiverAdaptationRevision.person_id == person_id,
        CaregiverAdaptationRevision.caregiver_id == caregiver_id,
        CaregiverAdaptationRevision.created_at <= occurred_at,
    ).order_by(
        CaregiverAdaptationRevision.created_at.desc(),
        CaregiverAdaptationRevision.version.desc(),
    ).first()
    if revision is not None and int(revision.preference_version or 0) > 0:
        return int(revision.preference_version)
    # Legacy immutable revisions predate the independent version columns.
    # Reconstruct the preference counter without rewriting those append-only
    # rows: the first revision establishes version 1; later explicit preference
    # or restore revisions increment it; care-profile-only revisions do not.
    history = db.query(CaregiverAdaptationRevision).filter(
        CaregiverAdaptationRevision.person_id == person_id,
        CaregiverAdaptationRevision.caregiver_id == caregiver_id,
        CaregiverAdaptationRevision.created_at <= occurred_at,
    ).order_by(
        CaregiverAdaptationRevision.version.asc(),
        CaregiverAdaptationRevision.created_at.asc(),
        CaregiverAdaptationRevision.id.asc(),
    ).all()
    if history:
        preference_version = 1 if history[0].change_source in {"explicit_preference", "restore"} else 0
        for historical_revision in history[1:]:
            if historical_revision.change_source in {"explicit_preference", "restore"}:
                preference_version += 1
        return preference_version
    profile = db.query(CaregiverAdaptationProfile).filter_by(
        person_id=person_id, caregiver_id=caregiver_id,
    ).first()
    if profile is None:
        return 0
    created_at = profile.created_at
    if created_at is not None:
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        if occurred_at < created_at:
            return 0
    if int(profile.version or 0) == 1:
        return 1
    raise HTTPException(
        status_code=422,
        detail="The adaptation version at this task time cannot be verified from saved revision history.",
    )


def _task_start_adaptation_version(
    db, person_id: str, caregiver_id: str, workflow: str,
    task_key: str, task_instance_id: str, occurred_at: datetime,
) -> int:
    """Use the version captured when this exact caregiver task began.

    A caregiver may change adaptation preferences while a workflow is open.
    Its terminal event must retain the start version; otherwise a legitimate
    completion is rejected or the same task is incorrectly split across two
    adaptation cohorts.
    """
    start = db.query(ProductUsageEvent).filter(
        ProductUsageEvent.person_id == person_id,
        ProductUsageEvent.caregiver_id == caregiver_id,
        ProductUsageEvent.workflow == workflow,
        ProductUsageEvent.event_name == "workflow_started",
        ProductUsageEvent.properties["task_key"].as_string() == task_key,
        ProductUsageEvent.properties["task_instance_id"].as_string() == task_instance_id,
        ProductUsageEvent.occurred_at <= occurred_at,
    ).order_by(
        ProductUsageEvent.occurred_at.desc(),
        ProductUsageEvent.id.desc(),
    ).first()
    if start is None:
        # Preserve ingestion compatibility for legacy orphan terminal events.
        # They cannot form a matched duration sample without their start row.
        return _adaptation_version_at(db, person_id, caregiver_id, occurred_at)
    properties = start.properties if isinstance(start.properties, dict) else {}
    version = properties.get("adaptation_version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        raise HTTPException(
            status_code=422,
            detail="The matching workflow start has no verified adaptation version.",
        )
    return version


def _update_signal(db, person_id, caregiver_id, workflow, event_name):
    if event_name not in FAILURES:
        return
    since = datetime.now(timezone.utc) - timedelta(days=RECURRENCE_WINDOW_DAYS)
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
    resolution_note: Optional[str] = Field(default=None, max_length=500)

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


class ImprovementDesign(BaseModel):
    """Experiment design fields; all required before approval, bounded scalars only."""
    model_config = ConfigDict(extra="forbid")
    owner: Optional[str] = Field(default=None, min_length=2, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,79}$")
    test_window_start: Optional[datetime] = None
    test_window_end: Optional[datetime] = None
    cohort: dict[str, Any] = Field(default_factory=dict)
    guardrails: dict[str, Any] = Field(default_factory=dict)
    stop_conditions: dict[str, Any] = Field(default_factory=dict)
    evaluation_plan: dict[str, Any] = Field(default_factory=dict)


class ImprovementCreateInput(ImprovementDesign):
    aggregate_id: str = Field(min_length=1, max_length=36)
    title: str = Field(min_length=5, max_length=180)
    hypothesis: str = Field(min_length=10, max_length=500)
    success_criteria: dict[str, Any] = Field(default_factory=dict)
    baseline_metrics: dict[str, Any] = Field(default_factory=dict)


class ImprovementUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str
    result_metrics: dict[str, Any] = Field(default_factory=dict)
    verification_note: Optional[str] = Field(default=None, max_length=500)
    verification_artifact_ref: Optional[str] = Field(
        default=None, max_length=255,
        pattern=r"^(?:https://github\.com/getmycareos-star/SolenOS_backend/actions/runs/[0-9]{1,13}|solenos-quality-contract-tests-[0-9a-f]{40})$",
    )
    verification_evidence: Optional[VerificationEvidence] = None

    @field_validator("status")
    @classmethod
    def valid_improvement_status(cls, value):
        if value not in {"approved", "testing", "verified", "rejected"}:
            raise ValueError("Unsupported improvement status")
        return value


def _safe_learning_text(value: Optional[str], field_name: str) -> Optional[str]:
    """Screen reviewer-authored learning text before it enters durable governance records."""
    result = screen_feedback_detail(value)
    if not result.accepted or (value and not result.text):
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} was not saved. Keep learning records product-focused and exclude personal, identifying or clinical details.",
        )
    return result.text


def _safe_reviewer_note(value: Optional[str]) -> Optional[str]:
    """Keep reviewer-entered learning notes from becoming a second clinical-text store."""
    result = screen_feedback_detail(value)
    if not result.accepted:
        raise HTTPException(
            status_code=422,
            detail="Review note was not saved. Use a short product-process note without personal, identifying or clinical details.",
        )
    return result.text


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
            screened = _safe_learning_text(item, "Metric value")
            if screened is None:
                raise HTTPException(status_code=422, detail="Metric text must not be empty.")
            safe[key] = screened
        else:
            raise HTTPException(status_code=422, detail="Metrics must be bounded scalar values, not free text.")
    return safe


def _learning_reviewer(
    token: Optional[str] = Header(default=None, alias="X-SolenOS-Learning-Reviewer-Token"),
    db: Session = Depends(get_db),
) -> str:
    """Authenticate an individually revocable reviewer credential.

    The legacy shared environment token is accepted only in explicit test mode
    to keep isolated API tests deterministic; it is never an authentication path
    in a hosted or production runtime.
    """
    if not token or len(token) > 512:
        raise HTTPException(status_code=401, detail="Invalid learning reviewer credentials.")
    if os.getenv("APP_ENV", "").strip().lower() == "test":
        expected = os.getenv("SOLENOS_LEARNING_REVIEWER_TOKEN", "").strip()
        reviewer_id = os.getenv("SOLENOS_LEARNING_REVIEWER_ID", "").strip()
        if len(expected) >= 32 and reviewer_id and len(reviewer_id) <= 120:
            import hmac
            if hmac.compare_digest(token, expected):
                return reviewer_id
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    credential = db.query(LearningReviewerCredential).filter(
        LearningReviewerCredential.token_hash == digest,
        LearningReviewerCredential.revoked_at.is_(None),
        (LearningReviewerCredential.expires_at.is_(None)
         | (LearningReviewerCredential.expires_at > datetime.now(timezone.utc))),
    ).with_for_update().first()
    if credential is None:
        raise HTTPException(status_code=401, detail="Invalid learning reviewer credentials.")
    if credential.role not in {"reviewer", "admin", "read_only"}:
        raise HTTPException(status_code=403, detail="Learning reviewer role is not permitted.")
    credential.last_used_at = datetime.now(timezone.utc)
    request_id = None
    db.commit()
    return credential.reviewer_id


def _learning_reviewer_writer(
    token: Optional[str] = Header(default=None, alias="X-SolenOS-Learning-Reviewer-Token"),
    db: Session = Depends(get_db),
) -> str:
    """Require a write-capable individual reviewer credential."""
    if not token or len(token) > 512:
        raise HTTPException(status_code=401, detail="Invalid learning reviewer credentials.")
    if os.getenv("APP_ENV", "").strip().lower() == "test":
        expected = os.getenv("SOLENOS_LEARNING_REVIEWER_TOKEN", "").strip()
        reviewer_id = os.getenv("SOLENOS_LEARNING_REVIEWER_ID", "").strip()
        if len(expected) >= 32 and reviewer_id and len(reviewer_id) <= 120:
            import hmac
            if hmac.compare_digest(token, expected):
                return reviewer_id
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    credential = db.query(LearningReviewerCredential).filter(
        LearningReviewerCredential.token_hash == digest,
        LearningReviewerCredential.revoked_at.is_(None),
        (LearningReviewerCredential.expires_at.is_(None)
         | (LearningReviewerCredential.expires_at > datetime.now(timezone.utc))),
    ).first()
    if credential is None:
        raise HTTPException(status_code=401, detail="Invalid learning reviewer credentials.")
    if credential.role not in {"reviewer", "admin"}:
        raise HTTPException(status_code=403, detail="This reviewer credential is read-only.")
    credential.last_used_at = datetime.now(timezone.utc)
    db.commit()
    return credential.reviewer_id


@router.get("/reviewer/profile")
def learning_reviewer_profile(
    token: Optional[str] = Header(default=None, alias="X-SolenOS-Learning-Reviewer-Token"),
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    """Return the authenticated reviewer's own identity and role only."""
    if os.getenv("APP_ENV", "").strip().lower() == "test":
        expected = os.getenv("SOLENOS_LEARNING_REVIEWER_TOKEN", "").strip()
        if expected and token == expected:
            return {"reviewer_id": reviewer_id, "role": "reviewer", "expires_at": None}
    digest = hashlib.sha256((token or "").encode("utf-8")).hexdigest()
    credential = db.query(LearningReviewerCredential).filter(
        LearningReviewerCredential.token_hash == digest,
        LearningReviewerCredential.revoked_at.is_(None),
        (LearningReviewerCredential.expires_at.is_(None)
         | (LearningReviewerCredential.expires_at > datetime.now(timezone.utc))),
    ).first()
    if credential is None:
        raise HTTPException(status_code=401, detail="Reviewer session is no longer valid.")
    return {
        "reviewer_id": credential.reviewer_id,
        "role": credential.role,
        "expires_at": credential.expires_at,
    }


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
        ordered_events = sorted(
            payload.events,
            key=lambda event: (
                event.occurred_at,
                0 if event.event_name == "workflow_started" else 1,
            ),
        )
        for item in ordered_events:
            existing = db.query(ProductUsageEvent.id).filter_by(person_id=person_id, caregiver_id=caregiver_id, idempotency_key=item.idempotency_key).first()
            if existing:
                duplicates += 1
                continue
            occurred = item.occurred_at.astimezone(timezone.utc) if item.occurred_at.tzinfo else item.occurred_at.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            if occurred < now - timedelta(days=30) or occurred > now + timedelta(minutes=5):
                raise HTTPException(status_code=422, detail="Usage event timestamp is outside the accepted window.")
            properties = _properties(item.properties)
            companion_only_events = {
                "repeated_information_requested", "history_reexplained",
                "unnecessary_clarification", "manual_reconciliation_required",
                "context_reuse_succeeded", "context_reuse_failed",
            }
            if item.event_name in companion_only_events and item.workflow != "companion":
                raise HTTPException(
                    status_code=422,
                    detail="This caregiver-reported continuity event must belong to the Companion workflow.",
                )
            if item.event_name in {"duplicate_entry_detected", "duplicate_entry_candidate"} and item.workflow != "daily_care":
                raise HTTPException(
                    status_code=422,
                    detail="Duplicate-entry interaction events must belong to Daily Care.",
                )
            if "response_latency_ms" in properties and item.event_name not in {
                "context_reuse_succeeded", "context_reuse_failed",
            }:
                raise HTTPException(
                    status_code=422,
                    detail="Response latency is valid only for historical context-reuse events.",
                )
            has_task_key = "task_key" in properties
            has_task_instance = "task_instance_id" in properties
            if has_task_key != has_task_instance:
                raise HTTPException(status_code=422, detail="Measured task events need both a task type and task reference.")
            if has_task_instance and item.event_name not in {"workflow_started", "workflow_completed", "save_failed"}:
                raise HTTPException(status_code=422, detail="Task timing references are only valid on workflow start and terminal outcomes.")
            if "task_elapsed_ms" in properties and (
                not has_task_instance or item.event_name not in {"workflow_completed", "save_failed"}
            ):
                raise HTTPException(status_code=422, detail="Task elapsed time requires a correlated terminal task outcome.")
            if has_task_instance and (
                not re.fullmatch(r"[a-z][a-z0-9_]{1,63}", str(properties["task_key"]))
                or not re.fullmatch(r"[A-Za-z0-9_-]{12,64}", str(properties["task_instance_id"]))
            ):
                raise HTTPException(status_code=422, detail="The measured task reference is not valid.")
            if has_task_instance:
                if item.event_name == "workflow_started":
                    server_adaptation_version = _adaptation_version_at(
                        db, person_id, caregiver_id, occurred,
                    )
                else:
                    server_adaptation_version = _task_start_adaptation_version(
                        db, person_id, caregiver_id, item.workflow,
                        str(properties["task_key"]), str(properties["task_instance_id"]),
                        occurred,
                    )
                submitted_adaptation_version = properties.get("adaptation_version")
                if (
                    submitted_adaptation_version is not None
                    and (
                        isinstance(submitted_adaptation_version, bool)
                        or not isinstance(submitted_adaptation_version, int)
                        or submitted_adaptation_version != server_adaptation_version
                    )
                ):
                    raise HTTPException(
                        status_code=422,
                        detail="The task adaptation version does not match the server-recorded version at that time.",
                    )
                properties["adaptation_version"] = server_adaptation_version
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
    screened = screen_feedback_detail(payload.detail)
    if not screened.accepted:
        # Nothing is stored or logged from the rejected text; only reason codes are returned.
        raise HTTPException(status_code=422, detail=(
            "Feedback details were not saved because they may contain personal or medical information ("
            + ", ".join(screened.reason_codes).replace("_", " ")
            + "). Remove them or send feedback without details."))
    detail = screened.text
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
    reviewer_id: str = Depends(_learning_reviewer_writer),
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
    row.resolution_note = _safe_reviewer_note(payload.resolution_note)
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
    reviewer_id: str = Depends(_learning_reviewer_writer),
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
    reviewer_id: str = Depends(_learning_reviewer_writer),
    db: Session = Depends(get_db),
):
    # Same implementation as the unattended maintenance job.
    window_end = datetime.now(timezone.utc)
    try:
        counts = recompute_learning_aggregates(db, window_end)
        updated = counts["aggregates_written"]
        _audit_learning_review(db, reviewer_id, "learning.aggregates_computed", "learning_aggregate",
            window_end.date().isoformat(), {"window_days": AGGREGATION_WINDOW_DAYS, "minimum_distinct_people": 5, "aggregate_count": updated})
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"aggregates_updated": updated, "minimum_distinct_people": 5, "window_days": AGGREGATION_WINDOW_DAYS}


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
            "owner": row.owner, "test_window_start": row.test_window_start, "test_window_end": row.test_window_end,
            "cohort": row.cohort, "guardrails": row.guardrails, "stop_conditions": row.stop_conditions,
            "evaluation_plan": row.evaluation_plan, "baseline_sha256": row.baseline_sha256,
            "approved_by": row.approved_by, "approved_at": row.approved_at,
            "verification_evidence": row.verification_evidence,
            "evidence_binding_sha256": row.evidence_binding_sha256,
            "design_gaps": design_gaps(row),
            "created_at": row.created_at, "verified_at": row.verified_at,
        } for row in rows],
    }


def _apply_design(row: LearningImprovement, design: ImprovementDesign):
    fields = design.model_fields_set
    if "owner" in fields:
        row.owner = (design.owner or "").strip() or None
    if "test_window_start" in fields:
        row.test_window_start = as_utc(design.test_window_start) if design.test_window_start else None
    if "test_window_end" in fields:
        row.test_window_end = as_utc(design.test_window_end) if design.test_window_end else None
    for name in ("cohort", "guardrails", "stop_conditions", "evaluation_plan"):
        if name in fields:
            setattr(row, name, _safe_metrics(getattr(design, name)))


def _qualifying_aggregate(db: Session, aggregate_id: str):
    return db.query(LearningAggregate).filter(
        LearningAggregate.id == aggregate_id,
        LearningAggregate.distinct_people >= 5,
        LearningAggregate.minimum_subject_threshold >= 5,
    ).first()


@router.post("/reviewer/improvements", status_code=201)
def create_learning_improvement(
    payload: ImprovementCreateInput,
    reviewer_id: str = Depends(_learning_reviewer_writer),
    db: Session = Depends(get_db),
):
    # Preserve the legacy direct path for isolated historical tests only.
    # Production proposals must originate from an accepted, evidence-ranked decision.
    isolated_test_mode = (
        os.getenv("APP_ENV", "").strip().lower() == "test"
        and bool(os.getenv("PYTEST_CURRENT_TEST"))
    )
    if not isolated_test_mode:
        raise HTTPException(
            status_code=409,
            detail="Create improvement proposals from an accepted Improvement Decision.",
        )
    aggregate = _qualifying_aggregate(db, payload.aggregate_id)
    if aggregate is None:
        raise HTTPException(status_code=404, detail="A qualifying aggregate learning signal was not found.")
    if not payload.success_criteria or not payload.baseline_metrics:
        raise HTTPException(status_code=422, detail="An improvement requires explicit success criteria and baseline metrics.")
    baseline = _safe_metrics(payload.baseline_metrics)
    baseline["source_event_count"] = aggregate.event_count
    baseline["source_distinct_people"] = aggregate.distinct_people
    title = _safe_learning_text(payload.title, "Proposal title")
    hypothesis = _safe_learning_text(payload.hypothesis, "Proposal hypothesis")
    if not title or not hypothesis:
        raise HTTPException(status_code=422, detail="Proposal title and hypothesis are required.")
    row = LearningImprovement(
        aggregate_id=aggregate.id, title=title,
        hypothesis=hypothesis, status="proposed",
        success_criteria=_safe_metrics(payload.success_criteria), baseline_metrics=baseline,
        baseline_sha256=baseline_hash(aggregate.fingerprint, baseline),
        result_metrics={}, reviewer_id=reviewer_id,
        cohort={}, guardrails={}, stop_conditions={}, evaluation_plan={}, verification_evidence={},
    )
    _apply_design(row, payload)
    db.add(row)
    db.flush()
    _audit_learning_review(db, reviewer_id, "learning.improvement_proposed", "learning_improvement", row.id,
        {"aggregate_id": aggregate.id, "status": "proposed", "baseline_sha256": row.baseline_sha256})
    db.commit()
    return {"id": row.id, "status": row.status, "aggregate_id": row.aggregate_id,
            "baseline_sha256": row.baseline_sha256, "design_gaps": design_gaps(row)}


@router.patch("/reviewer/improvements/{improvement_id}/design")
def update_improvement_design(
    improvement_id: str,
    payload: ImprovementDesign,
    reviewer_id: str = Depends(_learning_reviewer_writer),
    db: Session = Depends(get_db),
):
    """Edit experiment design; only while proposed. The baseline is never editable."""
    row = db.query(LearningImprovement).filter(LearningImprovement.id == improvement_id).with_for_update().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Improvement proposal was not found.")
    if row.status != "proposed":
        raise HTTPException(status_code=409, detail="Experiment design is frozen once a proposal is approved.")
    _apply_design(row, payload)
    _audit_learning_review(db, reviewer_id, "learning.improvement_design_updated", "learning_improvement", row.id,
        {"fields": sorted(payload.model_fields_set)})
    db.commit()
    return {"id": row.id, "status": row.status, "design_gaps": design_gaps(row)}


@router.patch("/reviewer/improvements/{improvement_id}")
def update_learning_improvement(
    improvement_id: str,
    payload: ImprovementUpdateInput,
    reviewer_id: str = Depends(_learning_reviewer_writer),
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
    now = datetime.now(timezone.utc)
    safe_verification_note = (
        _safe_learning_text(payload.verification_note, "Verification note")
        if payload.verification_note is not None else None
    )
    if payload.status in {"approved", "testing", "verified"}:
        aggregate = _qualifying_aggregate(db, row.aggregate_id)
        if aggregate is None or (
            aggregate.event_count != row.baseline_metrics.get("source_event_count")
            or aggregate.distinct_people != row.baseline_metrics.get("source_distinct_people")
        ):
            raise HTTPException(status_code=409, detail="The evidence population changed since this proposal was created; propose again.")
    if payload.status == "approved":
        # Dual control: the person who proposed an experiment cannot approve
        # their own proposal. This is enforced server-side against the persisted
        # proposer identity, not a client-supplied reviewer field.
        if row.reviewer_id == reviewer_id:
            raise HTTPException(
                status_code=409,
                detail="A different reviewer must approve the proposal; self-approval is not permitted.",
            )
        gaps = design_gaps(row)
        if gaps:
            raise HTTPException(status_code=422, detail="Experiment design is incomplete: " + ", ".join(gaps) + ".")
        row.approved_by = reviewer_id
        row.approved_at = now
    elif payload.status == "testing":
        if not (as_utc(row.test_window_start) <= now < as_utc(row.test_window_end)):
            raise HTTPException(status_code=409, detail="Testing can only start inside the approved test window.")
    elif payload.status == "verified":
        evidence = payload.verification_evidence
        if evidence is None or not payload.result_metrics or not (payload.verification_note or "").strip():
            raise HTTPException(status_code=422, detail="Verification requires measured results, an evidence note and structured commit, workflow and test evidence.")
        completed = as_utc(evidence.completed_at)
        if completed < as_utc(row.test_window_start) or completed > now + timedelta(minutes=5):
            raise HTTPException(status_code=422, detail="Evidence must be completed inside or after the test window and not in the future.")
        results = _safe_metrics(payload.result_metrics)
        unmet_criteria = success_criteria_failures(row.success_criteria or {}, row.baseline_metrics or {}, results)
        if unmet_criteria:
            raise HTTPException(
                status_code=409,
                detail="Success criteria are not met or cannot be measured: " + ", ".join(unmet_criteria) + ".",
            )
        breaches = guardrail_breaches(row, results)
        if breaches:
            raise HTTPException(status_code=409, detail="Guardrail metrics are missing or breached: " + ", ".join(breaches) + ".")
        hits = stop_condition_hits(row, results)
        if hits:
            raise HTTPException(status_code=409, detail="A stop condition was reached; reject the experiment: " + ", ".join(hits) + ".")
        try:
            github_verification = verify_github_actions_evidence(
                evidence, [test.test_id for test in evidence.tests],
            )
        except GitHubEvidenceUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except GitHubEvidenceError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        actual_completed = as_utc(datetime.fromisoformat(
            github_verification["completed_at"].replace("Z", "+00:00"),
        ))
        if actual_completed < as_utc(row.test_window_start) or actual_completed > now + timedelta(minutes=5):
            raise HTTPException(status_code=422, detail="GitHub's verified workflow completion must fall inside or after the experiment test window.")
        evidence_json = evidence.model_dump(mode="json")
        evidence_json["github_verification"] = github_verification
        row.verification_evidence = evidence_json
        row.evidence_binding_sha256 = evidence_binding(row.id, row.baseline_sha256, evidence_json, results)
        row.verified_at = now
    row.status = payload.status
    if payload.status != "approved" and payload.status != "testing":
        row.result_metrics = _safe_metrics(payload.result_metrics)
    if payload.verification_note is not None:
        row.verification_note = safe_verification_note or row.verification_note
    row.verification_artifact_ref = (payload.verification_artifact_ref or "").strip() or row.verification_artifact_ref
    _audit_learning_review(db, reviewer_id, "learning.improvement_updated", "learning_improvement", row.id,
        {"status": row.status, "verified": row.status == "verified",
         "evidence_binding_sha256": row.evidence_binding_sha256,
         "commit_sha": (row.verification_evidence or {}).get("commit_sha")})
    db.commit()
    return {"id": row.id, "status": row.status, "verified_at": row.verified_at,
            "evidence_binding_sha256": row.evidence_binding_sha256}


# --- separately governed implementation and release authorization -----------

class ImprovementExecutionPlanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    change_class: str
    root_cause_summary: str = Field(min_length=20, max_length=1200)
    affected_components: list[str] = Field(min_length=1, max_length=20)
    implementation_spec: str = Field(min_length=30, max_length=5000)
    affected_quality_contracts: list[str] = Field(min_length=1, max_length=30)
    required_test_nodes: list[str] = Field(min_length=1, max_length=50)
    rollback_plan: str = Field(min_length=30, max_length=3000)

    @field_validator("change_class")
    @classmethod
    def valid_change_class(cls, value):
        if value not in {"retrieval", "workflow", "software", "governance", "observability"}:
            raise ValueError("Unsupported change class")
        return value

    @field_validator("affected_components", "affected_quality_contracts")
    @classmethod
    def valid_identifiers(cls, values):
        if len(values) != len(set(values)) or any(
            not isinstance(value, str)
            or not re.fullmatch(r"[A-Za-z0-9_.:/-]{2,180}", value)
            for value in values
        ):
            raise ValueError("Identifiers must be unique bounded repository or contract identifiers")
        return values

    @field_validator("required_test_nodes")
    @classmethod
    def valid_test_nodes(cls, values):
        pattern = re.compile(r"^backend/tests/[A-Za-z0-9_./-]+[.]py::[^ ]{1,200}$")
        if len(values) != len(set(values)) or any(not pattern.fullmatch(value) for value in values):
            raise ValueError("Required test nodes must be unique backend pytest node IDs")
        return values


class ImprovementImplementationEvidenceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence: VerificationEvidence


class ImprovementReleaseRecordInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    commit_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    environment: str
    deployment_ref: str = Field(min_length=4, max_length=180, pattern=r"^[A-Za-z0-9:._/-]+$")

    @field_validator("environment")
    @classmethod
    def valid_environment(cls, value):
        if value != "production":
            raise ValueError("Only production release records are accepted by this gate")
        return value


class ImprovementRollbackInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str
    note: str = Field(min_length=20, max_length=1000)
    evidence: Optional[VerificationEvidence] = None

    @field_validator("status")
    @classmethod
    def valid_rollback_status(cls, value):
        if value not in {"required", "in_progress", "verified"}:
            raise ValueError("Unsupported rollback status")
        return value


def _validate_execution_plan_references(payload: ImprovementExecutionPlanInput) -> None:
    """Fail closed when a proposal references nonexistent source files or quality gates."""
    backend_root = next(
        (candidate for candidate in Path(__file__).resolve().parents
         if (candidate / "quality" / "quality_contracts.json").is_file()),
        None,
    )
    if backend_root is None:
        raise HTTPException(status_code=503, detail="The backend quality-contract registry cannot be located; execution planning is blocked.")
    for component in payload.affected_components:
        relative = Path(component)
        if relative.parts and relative.parts[0] == "backend":
            relative = Path(*relative.parts[1:])
        candidate = (backend_root / relative).resolve()
        if backend_root not in candidate.parents or not candidate.is_file():
            raise HTTPException(status_code=422, detail=f"Unknown affected repository component: {component}.")
    registry_path = backend_root / "quality" / "quality_contracts.json"
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        known_contracts = {
            item.get("id")
            for item in registry.get("contracts", [])
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }
    except (OSError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=503, detail="The quality-contract registry is unavailable; execution planning is blocked.") from exc
    unknown = sorted(set(payload.affected_quality_contracts) - known_contracts)
    if unknown:
        raise HTTPException(status_code=422, detail="Unknown quality-contract identifiers: " + ", ".join(unknown) + ".")


@router.post("/reviewer/improvements/{improvement_id}/execution-plan", status_code=201)
def create_improvement_execution_plan(
    improvement_id: str,
    payload: ImprovementExecutionPlanInput,
    reviewer_id: str = Depends(_learning_reviewer_writer),
    db: Session = Depends(get_db),
):
    """Create a software-change plan only after the underlying product experiment is verified."""
    improvement = db.query(LearningImprovement).filter(
        LearningImprovement.id == improvement_id,
    ).with_for_update().first()
    if improvement is None:
        raise HTTPException(status_code=404, detail="Improvement proposal was not found.")
    if improvement.status != "verified":
        raise HTTPException(status_code=409, detail="An execution plan requires a verified improvement experiment.")
    stored_evidence = improvement.verification_evidence or {}
    if (
        not improvement.verified_at
        or not stored_evidence.get("commit_sha")
        or not (stored_evidence.get("github_verification") or {}).get("verified")
    ):
        raise HTTPException(status_code=409, detail="A verified improvement requires persisted exact-commit GitHub evidence before execution planning.")
    if db.query(LearningChangeExecution.id).filter_by(improvement_id=improvement_id).first():
        raise HTTPException(status_code=409, detail="An execution plan already exists for this improvement.")
    verified_tests = {
        item.get("test_id")
        for item in (improvement.verification_evidence or {}).get("tests", [])
        if isinstance(item, dict) and item.get("outcome") == "passed"
    }
    if not set(payload.required_test_nodes).issubset(verified_tests):
        raise HTTPException(status_code=422, detail="Every required test node must be included in the verified experiment evidence.")
    _validate_execution_plan_references(payload)
    values = payload.model_dump()
    values["root_cause_summary"] = _safe_learning_text(values["root_cause_summary"], "Root-cause summary")
    values["implementation_spec"] = _safe_learning_text(values["implementation_spec"], "Implementation specification")
    values["rollback_plan"] = _safe_learning_text(values["rollback_plan"], "Rollback plan")
    row = LearningChangeExecution(improvement_id=improvement_id, **values)
    db.add(row)
    db.flush()
    _audit_learning_review(db, reviewer_id, "learning.execution_plan_created", "learning_change_execution", row.id, {
        "improvement_id": improvement_id, "change_class": row.change_class,
        "affected_component_count": len(row.affected_components),
        "quality_contract_count": len(row.affected_quality_contracts),
        "required_test_count": len(row.required_test_nodes),
        "release_status": row.release_status,
    })
    db.commit()
    return {"id": row.id, "improvement_id": improvement_id, "release_status": row.release_status,
            "implementation_commit_sha": row.implementation_commit_sha}


@router.get("/reviewer/improvements/{improvement_id}/execution-plan")
def get_improvement_execution_plan(
    improvement_id: str,
    reviewer_id: str = Depends(_learning_reviewer),
    db: Session = Depends(get_db),
):
    row = db.query(LearningChangeExecution).filter_by(improvement_id=improvement_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="No execution plan exists for this improvement.")
    _audit_learning_review(db, reviewer_id, "learning.execution_plan_accessed", "learning_change_execution", row.id, {})
    db.commit()
    return {
        "id": row.id, "improvement_id": row.improvement_id, "change_class": row.change_class,
        "root_cause_summary": row.root_cause_summary, "affected_components": row.affected_components,
        "implementation_spec": row.implementation_spec,
        "affected_quality_contracts": row.affected_quality_contracts,
        "required_test_nodes": row.required_test_nodes, "rollback_plan": row.rollback_plan,
        "implementation_commit_sha": row.implementation_commit_sha,
        "implementation_evidence": row.implementation_evidence,
        "implementation_recorded_by": row.implementation_recorded_by,
        "implementation_recorded_at": row.implementation_recorded_at,
        "release_status": row.release_status, "release_approved_by": row.release_approved_by,
        "release_approved_at": row.release_approved_at, "release_deployment_ref": row.release_deployment_ref,
        "release_environment": row.release_environment, "release_recorded_by": row.release_recorded_by,
        "release_recorded_at": row.release_recorded_at, "rollback_status": row.rollback_status,
        "rollback_note": row.rollback_note, "rollback_commit_sha": row.rollback_commit_sha,
        "rollback_verified": bool((row.rollback_evidence or {}).get("github_verification", {}).get("verified")),
        "rollback_recorded_by": row.rollback_recorded_by,
        "rollback_recorded_at": row.rollback_recorded_at,
    }


@router.post("/reviewer/improvements/{improvement_id}/implementation")
def record_improvement_implementation(
    improvement_id: str,
    payload: ImprovementImplementationEvidenceInput,
    reviewer_id: str = Depends(_learning_reviewer_writer),
    db: Session = Depends(get_db),
):
    """Bind implementation to exact-main CI evidence; this records no deployment."""
    improvement = db.query(LearningImprovement).filter_by(id=improvement_id).with_for_update().first()
    execution = db.query(LearningChangeExecution).filter_by(improvement_id=improvement_id).with_for_update().first()
    if improvement is None or execution is None:
        raise HTTPException(status_code=404, detail="Verified improvement and execution plan are required.")
    if improvement.status != "verified" or execution.release_status != "not_authorized":
        raise HTTPException(status_code=409, detail="Implementation evidence can only be recorded before release authorization.")
    evidence = payload.evidence
    if not set(execution.required_test_nodes).issubset({test.test_id for test in evidence.tests}):
        raise HTTPException(status_code=422, detail="Implementation evidence omits one or more required regression tests.")
    try:
        verified = verify_github_actions_evidence(evidence, [test.test_id for test in evidence.tests])
    except GitHubEvidenceUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except GitHubEvidenceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    evidence_json = evidence.model_dump(mode="json")
    evidence_json["github_verification"] = verified
    execution.implementation_commit_sha = evidence.commit_sha
    execution.implementation_evidence = evidence_json
    execution.implementation_recorded_by = reviewer_id
    execution.implementation_recorded_at = datetime.now(timezone.utc)
    _audit_learning_review(db, reviewer_id, "learning.implementation_evidence_recorded", "learning_change_execution", execution.id, {
        "commit_sha": evidence.commit_sha, "workflow_run_id": evidence.workflow_run_id,
        "verified": bool(verified.get("verified")),
        "required_test_count": len(execution.required_test_nodes),
    })
    db.commit()
    return {"id": execution.id, "implementation_commit_sha": execution.implementation_commit_sha,
            "release_status": execution.release_status, "github_verified": bool(verified.get("verified"))}


@router.post("/reviewer/improvements/{improvement_id}/release-approval")
def authorize_improvement_release(
    improvement_id: str,
    reviewer_id: str = Depends(_learning_reviewer_writer),
    db: Session = Depends(get_db),
):
    """Record independent release authorization. It never deploys or mutates production."""
    improvement = db.query(LearningImprovement).filter_by(id=improvement_id).with_for_update().first()
    execution = db.query(LearningChangeExecution).filter_by(improvement_id=improvement_id).with_for_update().first()
    if improvement is None or execution is None:
        raise HTTPException(status_code=404, detail="Verified improvement and execution plan are required.")
    if improvement.status != "verified" or not execution.implementation_commit_sha or not execution.implementation_recorded_at:
        raise HTTPException(status_code=409, detail="Release authorization requires verified implementation evidence.")
    if execution.release_status != "not_authorized":
        raise HTTPException(status_code=409, detail="Release authorization is not available in the current state.")
    if reviewer_id in {improvement.reviewer_id, execution.implementation_recorded_by}:
        raise HTTPException(status_code=409, detail="Release approval must be independent of proposal and implementation authors.")
    execution.release_status = "authorized"
    execution.release_approved_by = reviewer_id
    execution.release_approved_at = datetime.now(timezone.utc)
    _audit_learning_review(db, reviewer_id, "learning.release_authorized", "learning_change_execution", execution.id, {
        "improvement_id": improvement_id, "implementation_commit_sha": execution.implementation_commit_sha,
        "deployment_performed": False,
    })
    db.commit()
    return {"id": execution.id, "release_status": execution.release_status,
            "implementation_commit_sha": execution.implementation_commit_sha, "deployment_performed": False}


@router.post("/reviewer/improvements/{improvement_id}/release-record")
def record_improvement_release(
    improvement_id: str,
    payload: ImprovementReleaseRecordInput,
    reviewer_id: str = Depends(_learning_reviewer_writer),
    db: Session = Depends(get_db),
):
    """Record an operator attestation after deployment; this endpoint does not deploy."""
    execution = db.query(LearningChangeExecution).filter_by(improvement_id=improvement_id).with_for_update().first()
    if execution is None:
        raise HTTPException(status_code=404, detail="No execution plan exists for this improvement.")
    if execution.release_status != "authorized":
        raise HTTPException(status_code=409, detail="A production release can only be recorded after independent authorization.")
    if payload.commit_sha != execution.implementation_commit_sha:
        raise HTTPException(status_code=409, detail="The reported production commit must match the authorized implementation commit.")
    if reviewer_id in {execution.release_approved_by, execution.implementation_recorded_by}:
        raise HTTPException(status_code=409, detail="The deployment reporter must differ from the approver and implementation recorder.")
    execution.release_status = "deployment_reported"
    execution.release_deployment_ref = payload.deployment_ref
    execution.release_environment = payload.environment
    execution.release_recorded_by = reviewer_id
    execution.release_recorded_at = datetime.now(timezone.utc)
    _audit_learning_review(db, reviewer_id, "learning.production_deployment_reported", "learning_change_execution", execution.id, {
        "commit_sha": payload.commit_sha, "deployment_ref": payload.deployment_ref,
        "environment": payload.environment, "independently_verified": False,
    })
    db.commit()
    return {"id": execution.id, "release_status": execution.release_status,
            "deployment_reported": True, "deployment_independently_verified": False}


@router.patch("/reviewer/improvements/{improvement_id}/rollback")
def update_improvement_rollback(
    improvement_id: str,
    payload: ImprovementRollbackInput,
    reviewer_id: str = Depends(_learning_reviewer_writer),
    db: Session = Depends(get_db),
):
    """Record rollback governance; verified means evidence was reviewed, not that code was changed here."""
    execution = db.query(LearningChangeExecution).filter_by(improvement_id=improvement_id).with_for_update().first()
    if execution is None:
        raise HTTPException(status_code=404, detail="No execution plan exists for this improvement.")
    transitions = {"not_started": {"required"}, "required": {"in_progress"}, "in_progress": {"verified"}}
    if payload.status not in transitions.get(execution.rollback_status, set()):
        raise HTTPException(status_code=409, detail="Invalid rollback state transition.")
    if payload.status == "required" and execution.release_status != "deployment_reported":
        raise HTTPException(status_code=409, detail="Rollback can only be required after a production deployment was reported.")
    if payload.status == "verified":
        if execution.release_status != "rollback_required":
            raise HTTPException(status_code=409, detail="Rollback must have been required before verification.")
        if payload.evidence is None:
            raise HTTPException(status_code=422, detail="Rollback verification requires exact-commit GitHub Actions evidence.")
        if payload.evidence.commit_sha == execution.implementation_commit_sha:
            raise HTTPException(status_code=409, detail="Rollback verification must reference a distinct rollback commit, not the released implementation.")
        if not set(execution.required_test_nodes).issubset({test.test_id for test in payload.evidence.tests}):
            raise HTTPException(status_code=422, detail="Rollback evidence omits one or more required regression tests.")
        if reviewer_id in {
            execution.implementation_recorded_by,
            execution.release_approved_by,
            execution.release_recorded_by,
        }:
            raise HTTPException(status_code=409, detail="Rollback verification must be independent of implementation, release approval and deployment reporting.")
        try:
            rollback_verification = verify_github_actions_evidence(
                payload.evidence, [test.test_id for test in payload.evidence.tests],
            )
        except GitHubEvidenceUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except GitHubEvidenceError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        rollback_json = payload.evidence.model_dump(mode="json")
        rollback_json["github_verification"] = rollback_verification
        execution.rollback_evidence = rollback_json
        execution.rollback_commit_sha = payload.evidence.commit_sha
    elif payload.evidence is not None:
        raise HTTPException(status_code=422, detail="Rollback evidence is accepted only when rollback verification is submitted.")
    note = _safe_learning_text(payload.note, "Rollback note")
    execution.rollback_status = payload.status
    execution.rollback_note = note
    execution.rollback_recorded_by = reviewer_id
    execution.rollback_recorded_at = datetime.now(timezone.utc)
    if payload.status == "required":
        execution.release_status = "rollback_required"
    elif payload.status == "verified":
        execution.release_status = "rolled_back"
    _audit_learning_review(db, reviewer_id, "learning.rollback_state_changed", "learning_change_execution", execution.id, {
        "rollback_status": payload.status, "release_status": execution.release_status,
    })
    db.commit()
    return {"id": execution.id, "rollback_status": execution.rollback_status,
            "release_status": execution.release_status}
