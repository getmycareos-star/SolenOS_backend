from fastapi import APIRouter, Depends, HTTPException, Request, Query
from pydantic import BaseModel, Field
import hashlib
import json
import uuid
from sqlalchemy import inspect, func, select, insert, MetaData, Table, or_, case
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing import Any, List, Optional
from datetime import datetime, timezone
from app.core.database import get_db
from app.api.care_delta import _scoped_identity
from app.services.caregiver_permissions import require_caregiver_permission
from app.core.evidence_status import RETIRED_EVIDENCE_STATUSES
from app.models.care import CareEvent, Evidence, Correction
from app.models.care_continuity import CareAssertion, EvidenceObservation, CareRecordRelationship
from app.models.anonymous_session import AnonymousSession
from app.models.change import Baseline, Change, ChangeConfirmationEvent, Pattern, Situation
from app.models.significance import SignificanceAssessment, SignificanceAssessmentEvidence
from app.models.uncertainty import Contradiction, ContradictionResolutionEvent
from app.core.change_enums import ChangeType, SituationState, EvidenceStatus
from app.schemas.change import (
    BaselineCreate,
    Baseline as BaselineSchema,
    Change as ChangeSchema,
    Pattern as PatternSchema,
    Situation as SituationSchema,
    SituationResponse,
    SituationStateTransitionRequest,
    SituationStateTransitionResponse,
    SituationDetailResponse,
    SituationSourceRecord,
    ChangeDetailResponse,
    ChangeConfirmationRequest,
    ChangeConfirmationTransitionResponse,
)
from app.services.change_detection import detect_event_changes, detect_assertion_changes, detect_numeric_observation_changes
from app.services.situation_formation import detect_situations, update_situations
from app.services.explanation import explain_situation
from app.models.observation_coverage import ObservationCoverage
from app.schemas.observation_coverage import (
    ObservationCoverageCreate, ObservationCoverageRecord, CoverageAssessment,
)
from app.services.observation_coverage import assess_observation_coverage
from app.core.personal_baseline_taxonomy import monitoring_dimensions_for_subject

router = APIRouter(prefix="/change", tags=["change"])


def _require_person_scope(request: Request, db: Session, person_id: str) -> AnonymousSession:
    """Require the active bearer grant and explicit LCR read permission."""
    scoped_person_id, caregiver_id = _scoped_identity(request, db)
    if str(person_id) != str(scoped_person_id):
        raise HTTPException(status_code=403, detail="This session cannot access the requested care record")
    require_caregiver_permission(
        db, scoped_person_id, caregiver_id, "view_lcr",
        request_id=getattr(request.state, "request_id", None),
    )
    authorization = request.headers.get("authorization", "")
    scheme, _, raw_token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not raw_token.strip():
        raise HTTPException(status_code=401, detail="A valid SolenOS care session is required")
    token_hash = hashlib.sha256(raw_token.strip().encode("utf-8")).hexdigest()
    session = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == token_hash,
        AnonymousSession.person_id == str(scoped_person_id),
        AnonymousSession.caregiver_id == str(caregiver_id),
        AnonymousSession.revoked_at.is_(None),
    ).first()
    if session is None:
        raise HTTPException(status_code=401, detail="The SolenOS care session is invalid or expired")
    return session


def _require_change_permission(request: Request, db: Session, person_id: str, permission: str) -> None:
    scoped_person_id, caregiver_id = _scoped_identity(request, db)
    if str(person_id) != str(scoped_person_id):
        raise HTTPException(status_code=403, detail="This session cannot access the requested care record")
    require_caregiver_permission(
        db, scoped_person_id, caregiver_id, permission,
        request_id=getattr(request.state, "request_id", None),
    )



def _parse_reference_time(value: Optional[str]) -> Optional[datetime]:
    """Parse optional ISO-8601 reference time and return a client error if invalid.

    Naive timestamps are interpreted as UTC for backwards compatibility.
    """
    if value is None or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail="reference_time must be a valid ISO-8601 timestamp",
        ) from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


@router.post("/baselines", response_model=BaselineSchema)
def create_baseline(baseline: BaselineCreate, request: Request, db: Session = Depends(get_db)):
    _require_person_scope(request, db, baseline.person_id)
    raise HTTPException(
        status_code=405,
        detail="Baselines are derived from persisted care events and cannot be supplied by clients",
    )


@router.get("/baselines/{person_id}", response_model=List[BaselineSchema])
def list_baselines(person_id: str, request: Request, subject_type: Optional[str] = None, db: Session = Depends(get_db)):
    _require_person_scope(request, db, person_id)
    query = db.query(Baseline).filter(Baseline.person_id == person_id)
    if subject_type:
        query = query.filter(Baseline.subject_type == subject_type)
    return query.order_by(Baseline.created_at.desc()).all()


@router.get("/baselines/{person_id}/comparison")
def get_baseline_comparison(person_id: str, request: Request, db: Session = Depends(get_db)):
    """Return versioned baselines and same-person source evidence for LCR comparison.

    This is a read-only projection. It does not create or rewrite baselines or
    change assessments; clients must treat incomplete history as unknown.
    """
    _require_person_scope(request, db, person_id)
    baselines = (
        db.query(Baseline)
        .filter(Baseline.person_id == person_id)
        .order_by(Baseline.subject_type.asc(), Baseline.subject_id.asc(), Baseline.created_at.desc())
        .all()
    )
    # Include active current-domain assessments even when no baseline exists.
    # Bound the read projection while retaining the full durable history elsewhere.
    relevant_changes = (
        db.query(Change)
        .filter(Change.person_id == person_id)
        .order_by(Change.created_at.desc(), Change.id.asc())
        .limit(201)
        .all()
    )
    changes_truncated = len(relevant_changes) > 200
    relevant_changes = relevant_changes[:200]
    source_ids = {
        evidence_id
        for row in baselines
        for evidence_id in (row.evidence_ids or [])
        if evidence_id
    }
    source_ids.update(
        evidence_id
        for row in relevant_changes
        for evidence_id in (row.evidence_ids or [])
        if evidence_id
    )
    events = (
        db.query(CareEvent)
        .filter(CareEvent.person_id == person_id, CareEvent.id.in_(source_ids))
        .order_by(CareEvent.occurred_at.asc(), CareEvent.recorded_at.asc(), CareEvent.id.asc())
        .all()
        if source_ids else []
    )
    original_evidence_ids = {
        evidence_id for event in events for evidence_id in (event.evidence_ids or []) if evidence_id
    }
    source_evidence = (
        db.query(Evidence)
        .filter(Evidence.person_id == person_id, Evidence.id.in_(original_evidence_ids))
        .order_by(Evidence.uploaded_at.asc(), Evidence.id.asc())
        .all()
        if original_evidence_ids else []
    )
    correction_target_ids = source_ids | original_evidence_ids
    corrections = (
        db.query(Correction)
        .filter(
            Correction.person_id == person_id,
            Correction.target_id.in_(correction_target_ids),
        )
        .order_by(Correction.created_at.asc(), Correction.id.asc())
        .all()
        if correction_target_ids else []
    )
    return {
        "person_id": person_id,
        "as_of": datetime.now(timezone.utc),
        "baselines": [
            {
                "id": row.id,
                "subject_type": row.subject_type,
                "subject_id": row.subject_id,
                "monitoring_dimensions": monitoring_dimensions_for_subject(row.subject_type),
                "baseline_type": row.baseline_type.value if row.baseline_type else None,
                "window_start": row.window_start,
                "window_end": row.window_end,
                "event_count": row.event_count,
                "frequency_per_period": row.frequency_per_period,
                "state_value": row.state_value,
                "confidence": row.confidence.value if row.confidence else None,
                "is_stable": bool(row.is_stable),
                "coverage_status": row.coverage_status,
                "history_completeness": row.history_completeness,
                "analysis_version": row.analysis_version,
                "documentation_bias_flag": bool(row.documentation_bias_flag),
                "evidence_ids": row.evidence_ids or [],
                "created_at": row.created_at,
                "updated_at": row.updated_at,
                "is_active": bool(row.is_active),
                "superseded_by_baseline_id": row.superseded_by_baseline_id,
            }
            for row in baselines
        ],
        "changes_truncated": changes_truncated,
        "changes": [
            {
                "id": row.id,
                "subject_type": row.subject_type,
                "subject_id": row.subject_id,
                "monitoring_dimensions": monitoring_dimensions_for_subject(row.subject_type),
                "baseline_id": row.baseline_id,
                "previous_state": row.previous_state,
                "current_state": row.current_state,
                "previous_count": row.previous_count,
                "current_count": row.current_count,
                "baseline_coverage_status": row.baseline_coverage_status,
                "current_coverage_status": row.current_coverage_status,
                "baseline_coverage_fraction": row.baseline_coverage_fraction,
                "current_coverage_fraction": row.current_coverage_fraction,
                "time_provenance": row.time_provenance,
                "explanation": row.explanation,
                "change_type": row.change_type.value if row.change_type else None,
                "change_direction": row.change_direction.value if row.change_direction else None,
                "confidence": row.confidence,
                "confirmation_status": row.confirmation_status,
                "attention_candidate": bool(row.attention_candidate),
                "follow_up_candidate": bool(row.follow_up_candidate),
                "significance_verdict": row.significance_verdict.value if row.significance_verdict else None,
                "comparison_window_start": row.comparison_window_start,
                "comparison_window_end": row.comparison_window_end,
                "persistence_days": row.persistence_days,
                "is_persistent": row.is_persistent,
                "related_observation_count": row.related_observation_count,
                "first_observed_at": row.first_observed_at,
                "last_observed_at": row.last_observed_at,
                "reported_timing": row.reported_timing,
                "evidence_ids": row.evidence_ids or [],
                "is_active": bool(row.is_active),
                "superseded_by_change_id": row.superseded_by_change_id,
                "created_at": row.created_at,
            }
            for row in relevant_changes
        ],
        "source_evidence": [
            {
                "id": row.id,
                "type": row.type,
                "evidence_kind": row.evidence_kind,
                "epistemic_status": row.epistemic_status,
                "source_text": row.source_text,
                "uploaded_at": row.uploaded_at,
                "uploaded_by_caregiver_id": row.uploaded_by_caregiver_id,
                "original_author": row.original_author,
                "reported_by_label": row.reported_by_label,
                "reported_by_caregiver_id": row.reported_by_caregiver_id,
                "occurred_at": row.occurred_at,
                "reported_at": row.reported_at,
                "source_type": row.source_type,
                "original_source_reference": row.original_source_reference,
                "parent_evidence_id": row.parent_evidence_id,
                "ingested_at": row.ingested_at,
                "evidence_status": row.evidence_status,
            }
            for row in source_evidence
        ],
        "corrections": [
            {
                "id": row.id,
                "target_type": row.target_type,
                "target_id": row.target_id,
                "original_text": row.original_text,
                "corrected_text": row.corrected_text,
                "reason": row.reason,
                "caregiver_id": row.caregiver_id,
                "created_at": row.created_at,
            }
            for row in corrections
        ],
        "events": [
            {
                "id": row.id,
                "event_type": row.event_type,
                "status": row.status,
                "title": row.title,
                "description": row.description,
                "occurred_at": row.occurred_at,
                "recorded_at": row.recorded_at,
                "created_by_caregiver_id": row.created_by_caregiver_id,
                "time_provenance": row.time_provenance,
                "evidence_ids": row.evidence_ids or [],
            }
            for row in events
        ],
        "read_only": True,
        "notice": "Source records are returned only when they belong to this care record. Missing records are not evidence that an event did not occur.",
    }


@router.get("/changes/detect", response_model=List[ChangeSchema])
def detect_changes(
    person_id: str,
    event_type: str,
    request: Request,
    subject_id: Optional[str] = None,
    reference_time: Optional[str] = None,
    db: Session = Depends(get_db),
):
    _require_change_permission(request, db, person_id, "add_evidence")
    _require_person_scope(request, db, person_id)
    ref_time = _parse_reference_time(reference_time) or datetime.now(timezone.utc)
    # This legacy endpoint historically wrote only event-derived changes,
    # bypassing assertion, numeric-observation, conflict and situation
    # reconciliation. Require a persisted same-person event reference and run
    # the shared coordinator first; the detector call below preserves the
    # endpoint's event-type-filtered response contract.
    source_event = db.query(CareEvent.id).filter(
        CareEvent.person_id == person_id,
        CareEvent.event_type == event_type,
    ).order_by(CareEvent.recorded_at.desc(), CareEvent.id.asc()).first()
    if source_event is None:
        return []
    try:
        from app.services.care_continuity_execution import execute_care_continuity_reconciliation
        execute_care_continuity_reconciliation(
            db,
            person_id,
            workflow="on_demand_event_change_detection",
            source_event_id=str(source_event[0]),
            reference_time=ref_time,
        )
        changes = detect_event_changes(db, person_id, event_type, subject_id, ref_time)
        db.commit()
        return changes
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Care change detection could not be reconciled with the current care record",
        ) from exc


@router.post("/changes/reassess", response_model=List[ChangeSchema])
def reassess_changes(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_change_permission(request, db, person_id, "add_evidence")
    """Reconcile change assessments from this person's persisted care events only."""
    session = _require_person_scope(request, db, person_id)
    try:
        from app.services.capture_review import backfill_structured_daily_capture_observations
        from app.services.care_continuity_execution import (
            execute_care_continuity_reconciliation,
            recover_pending_situation_captures,
        )

        # Recover captures whose source rows committed but whose derived
        # reconciliation did not. The original event/evidence is reused; the
        # receipt coordinator makes completed retries idempotent.
        recover_pending_situation_captures(db, person_id, limit=100)

        # Backfill every page of older structured Daily Care submissions
        # before reassessing the longitudinal record. A single bounded page
        # silently left older observations out of the baseline; continue until
        # the service explicitly reports that the final page was reached.
        page_size = 200
        offset = 0
        while True:
            backfill_page = backfill_structured_daily_capture_observations(
                db, person_id=person_id, limit=page_size, offset=offset
            )
            scanned = int(backfill_page.get("events_scanned") or 0)
            offset += scanned
            if not backfill_page.get("truncated"):
                break
            if scanned <= 0:
                raise RuntimeError("Daily Care observation backfill made no progress")
        # A fresh reference time gives each explicit reassessment a distinct,
        # replay-safe receipt while keeping every detector on one time boundary.
        reference_time = datetime.now(timezone.utc)
        execute_care_continuity_reconciliation(
            db,
            person_id,
            workflow="explicit_change_reassessment",
            source_caregiver_id=getattr(session, "caregiver_id", None),
            reference_time=reference_time,
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Persisted change reassessment could not be completed",
        ) from exc
    return (
        db.query(Change)
        .filter(Change.person_id == person_id, Change.is_active.is_(True))
        .order_by(Change.created_at.desc())
        .limit(100)
        .all()
    )


@router.post(
    "/changes/{person_id}/{change_id}/confirmation",
    response_model=ChangeConfirmationTransitionResponse,
)
def transition_change_confirmation(
    person_id: str,
    change_id: str,
    payload: ChangeConfirmationRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    _require_change_permission(request, db, person_id, "correct_records")
    """Record an audited caregiver confirmation decision without rewriting source evidence."""
    session = _require_person_scope(request, db, person_id)
    allowed_statuses = {"awaiting_confirmation", "confirmed", "accepted", "corrected", "rejected", "inconclusive", "resolved"}
    if payload.status not in allowed_statuses:
        raise HTTPException(status_code=422, detail="Unsupported confirmation status")
    if payload.status in {"confirmed", "accepted", "corrected", "rejected", "inconclusive", "resolved"} and not (payload.reason or "").strip():
        raise HTTPException(
            status_code=422,
            detail="A decision rationale is required for confirmed, rejected, inconclusive, or resolved decisions",
        )

    change = (
        db.query(Change)
        .filter(Change.id == change_id, Change.person_id == person_id)
        .with_for_update()
        .first()
    )
    if change is None:
        raise HTTPException(status_code=404, detail="Change assessment not found")
    if not change.is_active or change.superseded_by_change_id:
        raise HTTPException(status_code=409, detail="A superseded change cannot be confirmed or rejected")
    if payload.status == "resolved":
        if change.change_type != ChangeType.CESSATION:
            raise HTTPException(
                status_code=422,
                detail="Only a fully covered cessation candidate can be marked resolved",
            )
        if (
            change.baseline_coverage_status != "covered"
            or change.current_coverage_status != "covered"
            or not change.evidence_ids
        ):
            raise HTTPException(
                status_code=422,
                detail="A resolution decision requires complete observation coverage and linked historical source records",
            )
        if not payload.evidence_ids:
            raise HTTPException(
                status_code=422,
                detail="A resolution decision must reference the saved source records being reviewed",
            )
    previous_status = change.confirmation_status or "detected"
    normalized_reason = (payload.reason or "").strip() or None
    supplied_evidence_ids = sorted(set(payload.evidence_ids or []))
    if payload.status in {"confirmed", "accepted", "corrected"} and not supplied_evidence_ids:
        raise HTTPException(
            status_code=422,
            detail="At least one saved source record is required to accept or correct a change assessment",
        )

    corrected_interpretation = (payload.corrected_interpretation or "").strip() or None
    if payload.status == "corrected" and not corrected_interpretation:
        raise HTTPException(status_code=422, detail="A corrected interpretation is required when correcting an assessment")
    if payload.status != "corrected" and corrected_interpretation:
        raise HTTPException(status_code=422, detail="A corrected interpretation is only valid for a corrected assessment")

    if payload.status == "resolved" and not set(supplied_evidence_ids).issubset(
        set(change.evidence_ids or [])
    ):
        raise HTTPException(
            status_code=422,
            detail="Resolution evidence must come from the source records linked to this change assessment",
        )
    if supplied_evidence_ids:
        valid_event_ids = {
            row[0]
            for row in db.query(CareEvent.id).filter(
                CareEvent.person_id == person_id,
                CareEvent.id.in_(supplied_evidence_ids),
            ).all()
        }
        valid_assertion_ids = {
            row[0]
            for row in db.query(CareAssertion.id).filter(
                CareAssertion.person_id == person_id,
                CareAssertion.id.in_(supplied_evidence_ids),
            ).all()
        }
        valid_observation_ids = {
            row[0]
            for row in db.query(EvidenceObservation.id).filter(
                EvidenceObservation.person_id == person_id,
                EvidenceObservation.id.in_(supplied_evidence_ids),
            ).all()
        }
        valid_source_evidence_ids = {
            row[0]
            for row in db.query(Evidence.id).filter(
                Evidence.person_id == person_id,
                Evidence.id.in_(supplied_evidence_ids),
            ).all()
        }
        valid_ids = valid_event_ids | valid_assertion_ids | valid_observation_ids | valid_source_evidence_ids
        if valid_ids != set(supplied_evidence_ids):
            raise HTTPException(
                status_code=422,
                detail="Every confirmation reference must identify a saved source in this care record",
            )

    # An exact retry returns the original transition instead of creating a
    # duplicate event or a misleading conflict. The row lock above serializes
    # concurrent requests for this change before this check.
    existing_transition = (
        db.query(ChangeConfirmationEvent)
        .filter(
            ChangeConfirmationEvent.change_id == change.id,
            ChangeConfirmationEvent.person_id == person_id,
        )
        .order_by(ChangeConfirmationEvent.created_at.desc(), ChangeConfirmationEvent.id.desc())
        .first()
    )
    if (
        change.confirmation_status == payload.status
        and existing_transition is not None
        and existing_transition.actor_caregiver_id == session.caregiver_id
        and existing_transition.new_status == payload.status
        and existing_transition.reason == normalized_reason
        and existing_transition.corrected_interpretation == corrected_interpretation
        and sorted(existing_transition.evidence_ids or []) == supplied_evidence_ids
    ):
        return ChangeConfirmationTransitionResponse(
            change=change,
            transition_id=existing_transition.id,
            previous_status=existing_transition.previous_status,
            new_status=existing_transition.new_status,
            actor_caregiver_id=session.caregiver_id,
            created_at=existing_transition.created_at,
        )

    transitions = {
        "detected": {"awaiting_confirmation", "confirmed", "accepted", "corrected", "rejected", "inconclusive", "resolved"},
        "awaiting_confirmation": {"confirmed", "accepted", "corrected", "rejected", "inconclusive", "resolved"},
        "confirmed": {"awaiting_confirmation", "accepted", "corrected", "resolved"},
        "accepted": {"awaiting_confirmation", "corrected", "rejected", "resolved"},
        "corrected": {"awaiting_confirmation", "accepted", "rejected"},
        "resolved": {"awaiting_confirmation"},
        "rejected": {"awaiting_confirmation"},
        # A caregiver may later dispute an inconclusive interpretation.
        # Preserve the transition history rather than forcing an artificial
        # return to awaiting_confirmation before recording that disagreement.
        "inconclusive": {"awaiting_confirmation", "rejected"},
    }
    if payload.status not in transitions.get(previous_status, set()):
        raise HTTPException(
            status_code=409,
            detail="This update has changed. Refresh and review the latest information before trying again.",
        )

    transition = ChangeConfirmationEvent(
        change_id=change.id,
        person_id=person_id,
        actor_caregiver_id=session.caregiver_id,
        previous_status=previous_status,
        new_status=payload.status,
        reason=normalized_reason,
        corrected_interpretation=corrected_interpretation,
        evidence_ids=supplied_evidence_ids,
        # SQLite's CURRENT_TIMESTAMP default has one-second precision. Set the
        # event time in the application so rapid, valid transitions retain
        # their true chronological order in both SQLite tests and PostgreSQL.
        created_at=datetime.now(timezone.utc),
    )
    change.confirmation_status = payload.status
    db.add(transition)
    try:
        db.commit()
        db.refresh(change)
        db.refresh(transition)
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Confirmation transition could not be persisted") from exc
    return ChangeConfirmationTransitionResponse(
        change=change,
        transition_id=transition.id,
        previous_status=previous_status,
        new_status=payload.status,
        actor_caregiver_id=session.caregiver_id,
        created_at=transition.created_at,
    )


def _significance_clarification_questions(assessment, change, source_rows, unresolved_source_ids):
    """Return bounded, evidence-aware caregiver questions without creating tasks."""
    questions = []
    if assessment.evidence_status == EvidenceStatus.CONTRADICTORY:
        questions.append(
            "The records differ. Which account best matches what happened, and what context explains the difference?"
        )
    if (
        change.baseline_coverage_status != "covered"
        or change.current_coverage_status != "covered"
    ):
        questions.append(
            "Were observations being recorded consistently during both comparison periods, or were there gaps in what was noticed or written down?"
        )
    if any(row.occurred_at is None for row in source_rows):
        questions.append(
            "Do you know when the event happened, even approximately, or should its timing remain unknown?"
        )
    event_type = str(change.subject_type or "").strip().lower()
    if event_type in {"fall", "injury", "mobility_assistance_required", "transfer_assistance_required"}:
        questions.append(
            "What happened immediately before and after this event, and what assistance was needed?"
        )
    if unresolved_source_ids:
        questions.append(
            "Can you identify or restore the missing source record, or should this assessment remain incomplete?"
        )
    if not questions and assessment.follow_up_candidate:
        questions.append(
            "What important detail about this observation, its timing, or its effect on daily care is not yet recorded?"
        )
    if not questions:
        questions.append(
            "Does this description match what you observed, and is any important context or correction missing?"
        )
    # Keep the review interaction focused; this is clarification, not a checklist.
    return list(dict.fromkeys(questions))[:4]


@router.get("/changes/{person_id}/{change_id}", response_model=ChangeDetailResponse)
def get_change_detail(
    person_id: str,
    change_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Return one persisted assessment with only its source evidence for this person."""
    _require_person_scope(request, db, person_id)
    change = (
        db.query(Change)
        .filter(Change.id == change_id, Change.person_id == person_id)
        .first()
    )
    if change is None:
        raise HTTPException(status_code=404, detail="Change assessment not found")

    evidence_ids = list(dict.fromkeys(change.evidence_ids or []))
    evidence = []
    if evidence_ids:
        evidence = (
            db.query(CareEvent)
            .filter(
                CareEvent.person_id == person_id,
                CareEvent.id.in_(evidence_ids),
            )
            .order_by(CareEvent.occurred_at.asc(), CareEvent.id.asc())
            .all()
        )
    assertion_evidence = []
    if evidence_ids:
        assertion_evidence = (
            db.query(CareAssertion)
            .filter(
                CareAssertion.person_id == person_id,
                CareAssertion.id.in_(evidence_ids),
            )
            .order_by(CareAssertion.observed_at.asc(), CareAssertion.recorded_at.asc(), CareAssertion.id.asc())
            .all()
        )
    observation_evidence = (
        db.query(EvidenceObservation)
        .filter(
            EvidenceObservation.person_id == person_id,
            EvidenceObservation.id.in_(evidence_ids),
        )
        .order_by(EvidenceObservation.observed_at.asc(), EvidenceObservation.id.asc())
        .all()
    ) if evidence_ids else []
    source_evidence = (
        db.query(Evidence)
        .filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(evidence_ids),
            Evidence.evidence_status.is_(None) | (Evidence.evidence_status != "deleted_by_caregiver"),
        )
        .order_by(Evidence.occurred_at.asc(), Evidence.ingested_at.asc(), Evidence.id.asc())
        .all()
    ) if evidence_ids else []
    # Do not return arbitrary source records referenced by stale or corrupt IDs.
    history = (
        db.query(ChangeConfirmationEvent)
        .filter(
            ChangeConfirmationEvent.change_id == change.id,
            ChangeConfirmationEvent.person_id == person_id,
        )
        .order_by(ChangeConfirmationEvent.created_at.asc(), ChangeConfirmationEvent.id.asc())
        .all()
    )
    significance_assessment = None
    if change.significance_assessment_id:
        assessment = (
            db.query(SignificanceAssessment)
            .filter(
                SignificanceAssessment.id == change.significance_assessment_id,
                SignificanceAssessment.person_id == person_id,
                SignificanceAssessment.target_type == "change",
                SignificanceAssessment.target_id == change.id,
            )
            .first()
        )
        if assessment is not None:
            dependency_rows = (
                db.query(SignificanceAssessmentEvidence)
                .filter(
                    SignificanceAssessmentEvidence.assessment_id == assessment.id,
                    SignificanceAssessmentEvidence.person_id == person_id,
                )
                .order_by(
                    SignificanceAssessmentEvidence.source_type.asc(),
                    SignificanceAssessmentEvidence.recorded_at.asc(),
                    SignificanceAssessmentEvidence.source_id.asc(),
                )
                .all()
            )
            dependency_ids = {
                kind: list(dict.fromkeys(
                    str(row.source_id) for row in dependency_rows if row.source_type == kind
                ))
                for kind in ("care_event", "evidence", "evidence_observation", "care_assertion")
            }
            # The API returns the actual source records as well as a readable
            # lineage list. Keep every lookup constrained to the requested person.
            if dependency_ids["evidence"]:
                source_evidence = (
                    db.query(Evidence)
                    .filter(
                        Evidence.person_id == person_id,
                        Evidence.id.in_(dependency_ids["evidence"]),
                        Evidence.evidence_status.is_(None) | (Evidence.evidence_status != "deleted_by_caregiver"),
                    )
                    .order_by(Evidence.occurred_at.asc(), Evidence.ingested_at.asc(), Evidence.id.asc())
                    .all()
                )
            if dependency_ids["care_assertion"]:
                assertion_evidence = (
                    db.query(CareAssertion)
                    .filter(
                        CareAssertion.person_id == person_id,
                        CareAssertion.id.in_(dependency_ids["care_assertion"]),
                    )
                    .order_by(CareAssertion.observed_at.asc(), CareAssertion.recorded_at.asc(), CareAssertion.id.asc())
                    .all()
                )
            if dependency_ids["evidence_observation"]:
                observation_evidence = (
                    db.query(EvidenceObservation)
                    .filter(
                        EvidenceObservation.person_id == person_id,
                        EvidenceObservation.id.in_(dependency_ids["evidence_observation"]),
                    )
                    .order_by(EvidenceObservation.observed_at.asc(), EvidenceObservation.id.asc())
                    .all()
                )
            source_type_labels = {
                "care_event": "Care record",
                "evidence": "Original note or document",
                "evidence_observation": "Structured observation",
                "care_assertion": "Caregiver-approved record",
                "document_review_event": "Document review decision",
                "evidence_review": "Evidence review",
                "evidence_source_relationship": "Source relationship",
                "contradiction": "Conflicting reports",
                "baseline": "Earlier comparison period",
            }
            role_labels = {
                "contributing_event": "Used to describe what was recorded",
                "supporting_evidence": "Supports the recorded information",
                "structured_observation": "Structured detail from a source",
                "source_attributed_assertion": "Caregiver-approved account",
                "document_review_decision": "Decision made while reviewing a document",
                "comparison_baseline": "Used for comparison with earlier records",
                "contextual_association": "Recorded near the same time; this does not prove a cause",
                "unresolved_conflict": "A disagreement that remains unresolved",
            }
            status_labels = {
                "accepted": "Accepted into the care record",
                "reported": "Reported by a caregiver",
                "recorded": "Recorded in the care history",
                "confirmed": "Marked as confirmed in the record",
                "rejected": "Not accepted into the care record",
                "withdrawn": "Withdrawn from current use",
                "superseded": "Replaced by newer information",
                "invalidated": "No longer used in current assessments",
                "deleted_by_caregiver": "Removed by a caregiver",
                "source_document": "Original source document",
                "associated_not_causal": "Recorded nearby in time; no cause is established",
                "covered": "Records were kept during this period",
                "unknown": "Not known",
            }
            supporting_information = [
                {
                    "source_name": source_type_labels.get(row.source_type, "Related care information"),
                    "why_it_is_included": role_labels.get(row.evidence_role, "Related information used in this assessment"),
                    "status": status_labels.get(str(row.source_status or "").casefold(), "Included in this assessment"),
                    "recorded_on": row.recorded_at,
                    "happened_on": row.occurred_at,
                }
                for row in dependency_rows
            ]
            related_change_ids = [
                row[0] for row in db.query(Change.id).filter(
                    Change.person_id == person_id,
                    Change.subject_type == change.subject_type,
                    Change.subject_id == change.subject_id,
                    Change.change_type == change.change_type,
                ).all()
            ]
            reassessment_rows = (
                db.query(SignificanceAssessment)
                .filter(
                    SignificanceAssessment.person_id == person_id,
                    SignificanceAssessment.target_type == "change",
                    SignificanceAssessment.target_id.in_(related_change_ids),
                )
                .order_by(SignificanceAssessment.created_at.asc(), SignificanceAssessment.id.asc())
                .all()
                if related_change_ids else [assessment]
            )
            conflict_ids = [
                str(row.source_id) for row in dependency_rows
                if row.source_type == "contradiction"
            ]
            conflict_rows = (
                db.query(Contradiction).filter(
                    Contradiction.person_id == person_id,
                    Contradiction.id.in_(conflict_ids),
                ).order_by(Contradiction.created_at.asc(), Contradiction.id.asc()).all()
                if conflict_ids else []
            )
            conflict_history = []
            if conflict_rows:
                resolution_rows = db.query(ContradictionResolutionEvent).filter(
                    ContradictionResolutionEvent.person_id == person_id,
                    ContradictionResolutionEvent.contradiction_id.in_(
                        [row.id for row in conflict_rows]
                    ),
                ).order_by(
                    ContradictionResolutionEvent.created_at.asc(),
                    ContradictionResolutionEvent.id.asc(),
                ).all()
                resolution_by_conflict = {}
                for row in resolution_rows:
                    resolution_by_conflict.setdefault(str(row.contradiction_id), []).append({
                        "changed_on": row.created_at,
                        "what_changed": (
                            "The disagreement was marked as resolved."
                            if row.new_status in ("resolved", "dismissed")
                            else "The disagreement was reopened or its remaining uncertainty was updated."
                        ),
                        "reason": row.rationale,
                        "remaining_uncertainty": row.unresolved_remainder,
                    })
                for row in conflict_rows:
                    conflict_history.append({
                        "what_disagrees": row.description,
                        "status": {
                            "unresolved": "Still unresolved",
                            "reopened": "Reopened for review",
                            "qualified": "Partly explained; some uncertainty remains",
                            "partially_resolved": "Partly resolved; some uncertainty remains",
                            "resolved": "Marked as resolved",
                            "dismissed": "Closed without choosing an account",
                        }.get(str(row.resolution_status or "").casefold(), "Needs review"),
                        "review_notes": row.resolution_notes,
                        "what_remains_unclear": row.unresolved_remainder,
                        "related_record_ids": sorted(str(value) for value in (row.evidence_ids or [])),
                        "related_assertion_ids": sorted(str(value) for value in (row.source_assertion_ids or [])),
                        "history": resolution_by_conflict.get(str(row.id), []),
                    })

            source_target_ids = list(dict.fromkeys(
                dependency_ids["care_event"]
                + dependency_ids["care_assertion"]
                + [str(value) for value in (assessment.evidence_ids or []) if value]
            ))
            correction_links = (
                db.query(CareRecordRelationship).filter(
                    CareRecordRelationship.person_id == person_id,
                    CareRecordRelationship.source_type == "correction",
                    CareRecordRelationship.relationship_type == "corrects",
                    CareRecordRelationship.target_type.in_(("care_event", "care_assertion")),
                    CareRecordRelationship.target_id.in_(source_target_ids),
                ).order_by(CareRecordRelationship.created_at.asc(), CareRecordRelationship.id.asc()).all()
                if source_target_ids else []
            )
            correction_rows = (
                db.query(Correction).filter(
                    Correction.person_id == person_id,
                    Correction.id.in_(list(dict.fromkeys(str(row.source_id) for row in correction_links))),
                ).order_by(Correction.created_at.asc(), Correction.id.asc()).all()
                if correction_links else []
            )
            correction_history = [
                {
                    "what_was_corrected": row.original_text,
                    "corrected_information": row.corrected_text,
                    "why_it_was_corrected": row.reason,
                    "saved_on": row.created_at,
                    "status": (
                        "Saved; the corrected information is still a caregiver report."
                        if row.processing_status == "completed"
                        else "Saved separately; it has not yet been fully applied."
                        if row.processing_status in ("queued", "processing", "retry_scheduled")
                        else "The correction could not be fully applied and needs another review."
                        if row.processing_status == "failed"
                        else "Correction history is available; its processing status is not confirmed."
                    ),
                }
                for row in correction_rows
            ]

            reassessment_history = [
                {
                    "assessed_on": item.created_at,
                    "summary": item.explanation,
                    "status": "Current assessment" if item.is_active else "Earlier assessment",
                    "why_it_was_revisited": {
                        "initial_assessment": "First assessment",
                        "source_evidence_changed": "New or changed information was recorded",
                        "superseded_by_source_evidence_change": "Replaced after information changed",
                        "source_evidence_no_longer_eligible": "Earlier information was withdrawn or no longer eligible",
                    }.get(item.reassessment_reason, "The record was reviewed again"),
                    "result": {
                        "meaningful_candidate": "Some changes may be worth reviewing",
                        "not_meaningful": "No clear change was found in the available records",
                        "insufficient_evidence": "There was not enough information to draw a conclusion",
                    }.get(item.verdict.value if item.verdict else "", "The result is unclear"),
                }
                for item in reassessment_rows
            ]
            dimension_source_ids = [
                str(source_id)
                for dimension in (assessment.dimensions or [])
                if isinstance(dimension, dict)
                for source_id in (dimension.get("evidence_ids") or [])
                if source_id
            ]
            assessment_source_ids = list(dict.fromkeys(
                [str(value) for value in (assessment.evidence_ids or []) if value]
                + dimension_source_ids
                + dependency_ids["care_event"]
            ))
            eligible_source_rows = (
                db.query(CareEvent)
                .filter(
                    CareEvent.person_id == person_id,
                    CareEvent.id.in_(assessment_source_ids),
                    CareEvent.status.notin_(("invalidated", "superseded", "unparsed_raw")),
                )
                .order_by(CareEvent.occurred_at.asc(), CareEvent.recorded_at.asc(), CareEvent.id.asc())
                .all()
                if assessment_source_ids else []
            )
            eligible_source_ids = [row.id for row in eligible_source_rows]
            # Include every source named by the assessment dimensions in the
            # caregiver-visible evidence list, not only the primary change rows.
            evidence_by_id = {row.id: row for row in evidence}
            evidence_by_id.update({row.id: row for row in eligible_source_rows})
            evidence = sorted(
                evidence_by_id.values(),
                key=lambda row: (
                    row.occurred_at is None,
                    row.occurred_at or row.recorded_at,
                    row.id,
                ),
            )
            traceability_complete = bool(assessment_source_ids) and set(eligible_source_ids) == set(assessment_source_ids)
            if assessment.attention_candidate:
                review_dimensions = {
                    "magnitude", "recurrence", "clustering",
                    "functional_consequence", "corroboration",
                }
                reasons = [
                    str(dimension.get("label"))
                    for dimension in (assessment.dimensions or [])
                    if isinstance(dimension, dict)
                    and dimension.get("name") in review_dimensions
                    and isinstance(dimension.get("score"), (int, float))
                    and dimension.get("score") > 0
                    and dimension.get("label")
                ]
                reason_text = "; ".join(list(dict.fromkeys(reasons))[:3])
                why_attention = (
                    (
                        "This was flagged for caregiver review because the available records show: "
                        + reason_text + ". "
                    ) if reason_text else
                    "The recorded comparison met the engine's criteria for caregiver review. "
                ) + (
                    "These are evidence-review reasons, not a diagnosis or a clinical urgency rating."
                )
            elif assessment.follow_up_candidate:
                why_attention = (
                    "The available evidence leaves questions that may benefit from clarification. "
                    "This is not a diagnosis or a clinical urgency rating."
                )
            else:
                why_attention = (
                    "The available evidence does not currently establish a meaningful change "
                    "that warrants heightened attention."
                )
            snapshot_coverage = (
                assessment.source_snapshot.get("source_coverage")
                if isinstance(assessment.source_snapshot, dict)
                and isinstance(assessment.source_snapshot.get("source_coverage"), dict)
                else {}
            )
            assertion_coverage = (
                snapshot_coverage.get("care_assertions")
                if isinstance(snapshot_coverage.get("care_assertions"), dict)
                else {"status": "unknown", "current_assertions_in_scope": None}
            )
            assertion_coverage_complete = assertion_coverage.get("status") == "available"
            significance_assessment = {
                "id": assessment.id,
                "what_was_identified": assessment.explanation or change.explanation,
                "supporting_lcr_record_ids": eligible_source_ids,
                "evidence_traceability": "complete" if traceability_complete else "incomplete",
                "source_coverage": snapshot_coverage,
                "interpretation_limit": (
                    None if assertion_coverage_complete else
                    "Care assertion currentness could not be verified for this assessment. "
                    "The result uses the separately linked event and evidence records shown; "
                    "it must not be treated as a complete review of all care assertions."
                ),
                "unresolved_source_ids": sorted(set(assessment_source_ids) - set(eligible_source_ids)),
                "what_changed": {
                    "previous_state": change.previous_state,
                    "current_state": change.current_state,
                    "comparison_window_start": change.comparison_window_start,
                    "comparison_window_end": change.comparison_window_end,
                    "earlier_records": status_labels.get(str(change.baseline_coverage_status or "unknown").casefold(), "Record coverage is unclear"),
                    "recent_records": status_labels.get(str(change.current_coverage_status or "unknown").casefold(), "Record coverage is unclear"),
                },
                "what_remains_unknown": list(assessment.possible_context or []),
                "supporting_information": supporting_information,
                "conflicting_reports": conflict_history,
                "correction_history": correction_history,
                "reassessment_history": reassessment_history,
                "why_it_may_deserve_attention": why_attention,
                "what_the_caregiver_could_clarify": _significance_clarification_questions(
                    assessment, change, eligible_source_rows,
                    sorted(set(assessment_source_ids) - set(eligible_source_ids)),
                ),
                "verdict": assessment.verdict.value if assessment.verdict else None,
                "result_for_caregiver": {
                    "meaningful_candidate": "Some changes may be worth reviewing",
                    "not_meaningful": "No clear change was found in the available records",
                    "insufficient_evidence": "There was not enough information to draw a conclusion",
                }.get(assessment.verdict.value if assessment.verdict else "", "The result is unclear"),
                "evidence_status": assessment.evidence_status.value if assessment.evidence_status else None,
                "evidence_summary": {
                    "confirmed": "The record includes information marked as confirmed.",
                    "reported": "This information was reported and has not been independently confirmed.",
                    "inferred": "Part of this summary was worked out from other recorded information.",
                    "contradictory": "Some reports disagree. Both accounts remain visible.",
                    "unknown": "The available record does not establish this.",
                }.get(assessment.evidence_status.value if assessment.evidence_status else "", "The evidence status is unclear."),
                "review_status": change.confirmation_status or "detected",
                "attention_candidate": bool(assessment.attention_candidate),
                "follow_up_candidate": bool(assessment.follow_up_candidate),
                "is_diagnosis": False,
            }

    return ChangeDetailResponse(
        change=change,
        evidence=evidence,
        assertions=assertion_evidence,
        observations=observation_evidence,
        source_evidence=source_evidence,
        confirmation_history=history,
        significance_assessment=significance_assessment,
    )


@router.get("/changes/{person_id}", response_model=List[ChangeSchema])
def list_changes(
    person_id: str,
    request: Request,
    subject_type: Optional[str] = None,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    _require_person_scope(request, db, person_id)
    query = db.query(Change).filter(Change.person_id == person_id)
    if subject_type:
        query = query.filter(Change.subject_type == subject_type)
    return query.order_by(Change.created_at.desc(), Change.id.asc()).offset(offset).limit(limit).all()


@router.get("/patterns/detect", response_model=List[PatternSchema])
def detect_patterns_endpoint(
    person_id: str,
    event_type: str,
    request: Request,
    subject_id: Optional[str] = None,
    reference_time: Optional[str] = None,
    db: Session = Depends(get_db),
):
    _require_change_permission(request, db, person_id, "add_evidence")
    _require_person_scope(request, db, person_id)
    from app.services.pattern_detection import detect_patterns as _detect_patterns
    ref_time = _parse_reference_time(reference_time) or datetime.now(timezone.utc)
    # Pattern detection persists lifecycle changes. Reconcile all dependent
    # source families first so this legacy endpoint cannot create a recurrence
    # or trend from stale event/assertion assessments.
    source_event_query = db.query(CareEvent.id).filter(
        CareEvent.person_id == person_id,
        CareEvent.event_type == event_type,
    )
    if subject_id is not None:
        source_event_query = source_event_query.filter(CareEvent.subject_id == subject_id)
    source_event = source_event_query.order_by(
        CareEvent.recorded_at.desc(), CareEvent.id.asc()
    ).first()
    source_assertion_query = None
    if source_event is None:
        source_assertion_query = db.query(CareAssertion.id).filter(
            CareAssertion.person_id == person_id,
            CareAssertion.assertion_status.in_(("reported", "review_required", "accepted", "caregiver_reviewed")),
        )
        if subject_id is not None:
            source_assertion_query = source_assertion_query.filter(
                CareAssertion.subject_id == subject_id
            )
        source_assertion = source_assertion_query.order_by(
            CareAssertion.recorded_at.desc(), CareAssertion.id.asc()
        ).first()
    else:
        source_assertion = None
    if source_event is None and source_assertion is None:
        return []
    try:
        from app.services.care_continuity_execution import execute_care_continuity_reconciliation
        execution_source = (
            {"source_event_id": str(source_event[0])}
            if source_event is not None
            else {"source_assertion_id": str(source_assertion[0])}
        )
        execute_care_continuity_reconciliation(
            db,
            person_id,
            workflow="on_demand_pattern_detection",
            reference_time=ref_time,
            **execution_source,
        )
        patterns = _detect_patterns(db, person_id, event_type, subject_id, ref_time)
        db.commit()
        return patterns
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Care patterns could not be reconciled with the current care record",
        ) from exc


@router.get("/patterns/{person_id}", response_model=List[PatternSchema])
def list_patterns(
    person_id: str,
    request: Request,
    subject_type: Optional[str] = None,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    _require_person_scope(request, db, person_id)
    query = db.query(Pattern).filter(Pattern.person_id == person_id)
    if subject_type:
        query = query.filter(Pattern.subject_type == subject_type)
    return query.order_by(Pattern.created_at.desc(), Pattern.id.asc()).offset(offset).limit(limit).all()


@router.get("/patterns/{person_id}/{pattern_id}")
def get_pattern_detail(
    person_id: str,
    pattern_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Return one persisted pattern with only same-person source events and changes."""
    _require_person_scope(request, db, person_id)
    pattern = (
        db.query(Pattern)
        .filter(Pattern.id == pattern_id, Pattern.person_id == person_id)
        .first()
    )
    if pattern is None:
        raise HTTPException(status_code=404, detail="Pattern not found")
    event_ids = list(dict.fromkeys(pattern.event_ids or []))
    change_ids = list(dict.fromkeys(pattern.change_ids or []))
    events = (
        db.query(CareEvent)
        .filter(CareEvent.person_id == person_id, CareEvent.id.in_(event_ids))
        .order_by(CareEvent.occurred_at.asc(), CareEvent.id.asc())
        .all()
        if event_ids else []
    )
    changes = (
        db.query(Change)
        .filter(Change.person_id == person_id, Change.id.in_(change_ids))
        .order_by(Change.created_at.asc(), Change.id.asc())
        .all()
        if change_ids else []
    )
    return {
        "pattern": pattern,
        "events": [
            {
                "id": event.id,
                "event_type": event.event_type,
                "status": event.status,
                "occurred_at": event.occurred_at,
                "recorded_at": event.recorded_at,
                "title": event.title,
                "description": event.description,
                "evidence_ids": event.evidence_ids or [],
                "time_provenance": event.time_provenance,
            }
            for event in events
        ],
        "changes": [
            {
                "id": change.id,
                "change_type": change.change_type.value,
                "change_direction": change.change_direction.value,
                "previous_state": change.previous_state,
                "current_state": change.current_state,
                "explanation": change.explanation,
                "evidence_ids": change.evidence_ids or [],
                "confirmation_status": change.confirmation_status,
            }
            for change in changes
        ],
    }


@router.get("/situations/detect", response_model=List[SituationResponse])
def detect_situations_endpoint(
    person_id: str,
    request: Request,
    reference_time: Optional[str] = None,
    db: Session = Depends(get_db),
):
    _require_change_permission(request, db, person_id, "add_evidence")
    _require_person_scope(request, db, person_id)
    ref_time = _parse_reference_time(reference_time) or datetime.now(timezone.utc)
    # Situation detection is a write operation. Run the same full reconciliation
    # used by accepted care writes first, rather than deriving situations from
    # potentially stale event-only changes and patterns.
    source_event = db.query(CareEvent.id).filter(
        CareEvent.person_id == person_id
    ).order_by(CareEvent.recorded_at.desc(), CareEvent.id.asc()).first()
    source_assertion = None
    if source_event is None:
        source_assertion = db.query(CareAssertion.id).filter(
            CareAssertion.person_id == person_id
        ).order_by(CareAssertion.recorded_at.desc(), CareAssertion.id.asc()).first()
    source_observation = None
    if source_event is None and source_assertion is None:
        source_observation = db.query(Evidence.id).join(
            EvidenceObservation,
            EvidenceObservation.evidence_id == Evidence.id,
        ).filter(
            Evidence.person_id == person_id,
            EvidenceObservation.person_id == person_id,
            Evidence.evidence_status.is_(None)
            | (~func.lower(Evidence.evidence_status).in_(RETIRED_EVIDENCE_STATUSES)),
        ).order_by(
            EvidenceObservation.recorded_at.desc(),
            EvidenceObservation.id.asc(),
        ).first()
    if source_event is None and source_assertion is None and source_observation is None:
        return []
    try:
        from app.services.care_continuity_execution import execute_care_continuity_reconciliation
        execution_source = (
            {"source_event_id": str(source_event[0])} if source_event is not None
            else {"source_assertion_id": str(source_assertion[0])} if source_assertion is not None
            else {"source_evidence_ids": [str(source_observation[0])]}
        )
        execute_care_continuity_reconciliation(
            db,
            person_id,
            workflow="on_demand_situation_detection",
            reference_time=ref_time,
            **execution_source,
        )
        situations = detect_situations(db, person_id, ref_time)
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Care situations could not be reconciled with the current care record",
        ) from exc
    result = []
    for s in situations:
        changes = db.query(Change).filter(Change.id.in_(s.change_ids or [])).all() if s.change_ids else []
        patterns = db.query(Pattern).filter(Pattern.id.in_(s.pattern_ids or [])).all() if s.pattern_ids else []
        explanation = explain_situation(s, changes, patterns)
        result.append(SituationResponse(
            ok=True,
            situation_id=s.id,
            person_id=s.person_id,
            title=s.title,
            description=s.description,
            situation_type=s.situation_type,
            state=s.state,
            confidence=s.confidence,
            explanation=explanation,
            signals=[
                {
                    "id": sid,
                    "type": stype,
                }
                for sid, stype in zip(s.signal_ids, s.signal_types)
            ],
            patterns=[
                {
                    "id": p.id,
                    "type": p.pattern_type.value,
                    "strength": p.pattern_strength.value,
                }
                for p in patterns
            ],
            changes=[
                {
                    "id": c.id,
                    "type": c.change_type.value,
                    "direction": c.change_direction.value,
                    "significance_verdict": c.significance_verdict.value if c.significance_verdict else None,
                    "confidence": c.confidence,
                    "evidence_ids": c.evidence_ids or [],
                }
                for c in changes
            ],
            alternative_interpretations=s.alternative_interpretations,
            attention_candidate=s.attention_candidate,
            follow_up_candidate=s.follow_up_candidate,
            context=s.context,
            temporal_start=s.temporal_start,
            temporal_end=s.temporal_end,
        ))
    return result


@router.get("/situations/{person_id}", response_model=List[SituationSchema])
def list_situations(person_id: str, request: Request, db: Session = Depends(get_db)):
    _require_person_scope(request, db, person_id)
    return db.query(Situation).filter(Situation.person_id == person_id).order_by(Situation.created_at.desc()).all()


def _care_source_excerpt(source_text: Any) -> Optional[str]:
    """Return readable source text without exposing serialized ingestion payloads."""
    raw = str(source_text or "").strip()
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return raw[:1000]
    if isinstance(payload, str):
        return payload.strip()[:1000] or None
    if not isinstance(payload, dict):
        return raw[:1000]
    capture = payload.get("original_capture")
    if not isinstance(capture, dict):
        capture = payload
    quick_check_in = capture.get("quick_check_in")
    candidates = [
        quick_check_in.get("note") if isinstance(quick_check_in, dict) else None,
        capture.get("observation"),
        capture.get("note"),
        capture.get("notes"),
        capture.get("text"),
        capture.get("description"),
        payload.get("original_notes"),
    ]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()[:1000]
    return "Caregiver recorded a structured care entry."


def _care_event_excerpt(event: CareEvent) -> Optional[str]:
    return _care_source_excerpt(event.description)
@router.get(
    "/situations/{person_id}/{situation_id}/detail",
    response_model=SituationDetailResponse,
)
def get_situation_detail(
    person_id: str,
    situation_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    _require_person_scope(request, db, person_id)
    situation = db.query(Situation).filter(
        Situation.id == situation_id,
        Situation.person_id == person_id,
    ).first()
    if situation is None:
        raise HTTPException(status_code=404, detail="Care situation not found")

    source_ids = set(situation.signal_ids or [])
    linked_change_ids = set(situation.change_ids or [])
    linked_pattern_ids = set(situation.pattern_ids or [])
    linked_changes = []
    if linked_change_ids:
        linked_changes = db.query(Change).filter(
            Change.person_id == person_id,
            Change.id.in_(linked_change_ids),
        ).all()
    linked_patterns = []
    if linked_pattern_ids:
        linked_patterns = db.query(Pattern).filter(
            Pattern.person_id == person_id,
            Pattern.id.in_(linked_pattern_ids),
        ).all()
    for change in linked_changes:
        source_ids.update(change.evidence_ids or [])
    for pattern in linked_patterns:
        source_ids.update(pattern.event_ids or [])
        linked_change_ids.update(pattern.change_ids or [])
    if linked_change_ids:
        for change in db.query(Change).filter(
            Change.person_id == person_id,
            Change.id.in_(linked_change_ids),
        ).all():
            source_ids.update(change.evidence_ids or [])

    source_records = []
    events = db.query(CareEvent).filter(
        CareEvent.person_id == person_id,
        CareEvent.id.in_(source_ids or {"__none__"}),
    ).all()
    for event in events:
        source_records.append(SituationSourceRecord(
            id=event.id,
            source_type="care_record",
            title=str(event.title or event.event_type or "Care record")[:240],
            excerpt=_care_event_excerpt(event),
            occurred_at=event.occurred_at,
            recorded_at=getattr(event, "recorded_at", None) or getattr(event, "created_at", None),
            source_label="Care record",
            status=str(event.status or ""),
            evidence_ids=list(event.evidence_ids or []),
        ))
        source_ids.update(event.evidence_ids or [])

    assertions = db.query(CareAssertion).filter(
        CareAssertion.person_id == person_id,
        CareAssertion.id.in_(source_ids or {"__none__"}),
    ).all()
    for assertion in assertions:
        source_records.append(SituationSourceRecord(
            id=assertion.id,
            source_type="care_statement",
            title=f"{assertion.field}: {assertion.asserted_value}"[:240],
            excerpt=str(assertion.source_text or "")[:1000] or None,
            occurred_at=assertion.observed_at,
            recorded_at=assertion.recorded_at,
            source_label=str(assertion.source_label or "Care statement"),
            status=str(assertion.assertion_status or ""),
            evidence_ids=list(assertion.evidence_ids or []),
            epistemic_status=str(assertion.epistemic_state or ""),
        ))
        source_ids.update(assertion.evidence_ids or [])
        if assertion.source_event_id:
            source_ids.add(str(assertion.source_event_id))

    # Assertions can point to a care event that was not in the situation's
    # original signal_ids. Resolve those newly discovered links before building
    # observations/documents so the detail response does not silently omit the
    # event that supports the assertion.
    known_event_ids = {str(event.id) for event in events}
    linked_event_ids = {str(value) for value in source_ids} - known_event_ids
    if linked_event_ids:
        linked_events = db.query(CareEvent).filter(
            CareEvent.person_id == person_id,
            CareEvent.id.in_(linked_event_ids),
        ).all()
        for event in linked_events:
            source_records.append(SituationSourceRecord(
                id=event.id,
                source_type="care_record",
                title=str(event.title or event.event_type or "Care record")[:240],
                excerpt=_care_event_excerpt(event),
                occurred_at=event.occurred_at,
                recorded_at=getattr(event, "recorded_at", None) or getattr(event, "created_at", None),
                source_label="Care record",
                status=str(event.status or ""),
                evidence_ids=list(event.evidence_ids or []),
            ))
            source_ids.update(event.evidence_ids or [])

    observations = db.query(EvidenceObservation).filter(
        EvidenceObservation.person_id == person_id,
        EvidenceObservation.id.in_(source_ids or {"__none__"}),
    ).all()
    for observation in observations:
        source_records.append(SituationSourceRecord(
            id=observation.id,
            source_type="observation",
            title=f"{observation.attribute}: {observation.value_text or observation.normalized_value or 'Recorded observation'}"[:240],
            excerpt=str(observation.source_passage or "")[:1000] or None,
            occurred_at=observation.observed_at or observation.occurred_at,
            recorded_at=observation.recorded_at,
            source_label="Saved observation",
            status=str(observation.epistemic_status or ""),
            evidence_ids=[str(observation.evidence_id)] if observation.evidence_id else [],
            epistemic_status=str(observation.epistemic_status or ""),
            negated=observation.negated,
            hedge_marker=observation.hedge_marker,
            ambiguity_note=observation.ambiguity_note,
        ))
        if observation.evidence_id:
            source_ids.add(str(observation.evidence_id))

    # A caregiver report is stored both as a care event and as immutable
    # source evidence. When the event already exposes that exact source excerpt,
    # do not render the same note twice in the situation evidence list.
    event_excerpt_by_evidence_id = {
        str(evidence_id): source_record.excerpt
        for source_record in source_records
        if source_record.source_type == "care_record" and source_record.excerpt
        for evidence_id in source_record.evidence_ids
    }

    evidence_rows = db.query(Evidence).filter(
        Evidence.person_id == person_id,
        Evidence.id.in_(source_ids or {"__none__"}),
    ).all()
    for evidence in evidence_rows:
        evidence_excerpt = _care_source_excerpt(evidence.source_text)
        if evidence_excerpt and event_excerpt_by_evidence_id.get(str(evidence.id)) == evidence_excerpt:
            # Keep the evidence record and its provenance metadata, but do not
            # repeat the exact caregiver sentence already shown on its care event.
            evidence_excerpt = None
        source_records.append(SituationSourceRecord(
            id=evidence.id,
            source_type="document",
            title=str(evidence.type or evidence.source_type or "Care document")[:240],
            excerpt=evidence_excerpt,
            occurred_at=evidence.occurred_at,
            recorded_at=evidence.reported_at or evidence.uploaded_at or evidence.ingested_at,
            source_label=str(evidence.reported_by_label or evidence.original_author or evidence.source_type or "Care document"),
            status=str(evidence.evidence_status or ""),
            evidence_ids=[evidence.id],
        ))

    source_records.sort(
        key=lambda item: (item.occurred_at or item.recorded_at or datetime.min.replace(tzinfo=timezone.utc)).isoformat()
    )
    context = situation.context if isinstance(situation.context, dict) else {}
    state_history = context.get("state_history") if isinstance(context.get("state_history"), list) else []
    return SituationDetailResponse(
        situation=situation,
        source_records=source_records,
        state_history=state_history,
    )


@router.post(
    "/situations/{person_id}/{situation_id}/state",
    response_model=SituationStateTransitionResponse,
)
def transition_situation_state(
    person_id: str,
    situation_id: str,
    payload: SituationStateTransitionRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    _require_change_permission(request, db, person_id, "correct_records")
    session = _require_person_scope(request, db, person_id)
    if not session.caregiver_id:
        raise HTTPException(status_code=403, detail="A caregiver session is required to update a situation")

    situation = db.query(Situation).filter(
        Situation.id == situation_id,
        Situation.person_id == person_id,
    ).with_for_update().first()
    if situation is None:
        raise HTTPException(status_code=404, detail="Care situation not found")
    if not situation.is_active or situation.superseded_by_situation_id:
        raise HTTPException(status_code=409, detail="A past care situation cannot be updated")

    if payload.state == SituationState.EVOLVED:
        raise HTTPException(status_code=422, detail="An evolved status is reserved for system reconciliation")
    previous_state = situation.state
    if payload.state == previous_state:
        raise HTTPException(status_code=409, detail="This care situation already has that status")

    transitions = {
        SituationState.ACTIVE: {
            SituationState.WORSENING, SituationState.IMPROVING,
            SituationState.RESOLVED, SituationState.UNKNOWN,
        },
        SituationState.WORSENING: {
            SituationState.ACTIVE, SituationState.IMPROVING,
            SituationState.RESOLVED, SituationState.UNKNOWN,
        },
        SituationState.IMPROVING: {
            SituationState.ACTIVE, SituationState.WORSENING,
            SituationState.RESOLVED, SituationState.UNKNOWN,
        },
        SituationState.UNKNOWN: {
            SituationState.ACTIVE, SituationState.WORSENING,
            SituationState.IMPROVING, SituationState.RESOLVED,
        },
        SituationState.RESOLVED: {SituationState.ACTIVE},
        SituationState.EVOLVED: set(),
    }
    if payload.state not in transitions.get(previous_state, set()):
        raise HTTPException(status_code=409, detail="This care situation cannot move to that status")

    evidence_ids = list(dict.fromkeys(value.strip() for value in payload.evidence_ids if value and value.strip()))
    if not evidence_ids:
        raise HTTPException(status_code=422, detail="A situation status change must reference saved source records")

    valid_ids = set()
    for model in (CareEvent, Evidence, CareAssertion, EvidenceObservation):
        valid_ids.update(
            row[0] for row in db.query(model.id).filter(
                model.person_id == person_id,
                model.id.in_(evidence_ids),
            ).all()
        )
    if valid_ids != set(evidence_ids):
        raise HTTPException(status_code=422, detail="Every source record must belong to this care record")

    related_source_ids = set(situation.signal_ids or [])
    linked_change_ids = list(situation.change_ids or [])
    if linked_change_ids:
        linked_changes = db.query(Change).filter(
            Change.person_id == person_id,
            Change.id.in_(linked_change_ids),
        ).all()
        for change in linked_changes:
            related_source_ids.update(change.evidence_ids or [])

    linked_pattern_ids = list(situation.pattern_ids or [])
    if linked_pattern_ids:
        linked_patterns = db.query(Pattern).filter(
            Pattern.person_id == person_id,
            Pattern.id.in_(linked_pattern_ids),
        ).all()
        linked_pattern_change_ids = set()
        for pattern in linked_patterns:
            related_source_ids.update(pattern.event_ids or [])
            linked_pattern_change_ids.update(pattern.change_ids or [])
        if linked_pattern_change_ids:
            pattern_changes = db.query(Change).filter(
                Change.person_id == person_id,
                Change.id.in_(linked_pattern_change_ids),
            ).all()
            for change in pattern_changes:
                related_source_ids.update(change.evidence_ids or [])

    # Situation signals may reference either evidence rows or care-event rows.
    # Expand event/assertion/observation links so a caregiver can cite the actual
    # saved evidence record without confusing it with its containing event.
    related_source_ids = set(related_source_ids)
    related_events = db.query(CareEvent).filter(
        CareEvent.person_id == person_id,
        CareEvent.id.in_(related_source_ids),
    ).all() if related_source_ids else []
    for event in related_events:
        related_source_ids.update(event.evidence_ids or [])

    related_assertions = db.query(CareAssertion).filter(
        CareAssertion.person_id == person_id,
        CareAssertion.id.in_(related_source_ids),
    ).all() if related_source_ids else []
    for assertion in related_assertions:
        related_source_ids.update(assertion.evidence_ids or [])
        if assertion.source_event_id:
            related_source_ids.add(assertion.source_event_id)

    # Resolve events discovered through assertion provenance as well; their
    # evidence may be the only valid source attached to the situation.
    linked_events = db.query(CareEvent).filter(
        CareEvent.person_id == person_id,
        CareEvent.id.in_(related_source_ids),
    ).all() if related_source_ids else []
    for event in linked_events:
        related_source_ids.update(event.evidence_ids or [])

    related_observations = db.query(EvidenceObservation).filter(
        EvidenceObservation.person_id == person_id,
        EvidenceObservation.id.in_(related_source_ids),
    ).all() if related_source_ids else []
    for observation in related_observations:
        if observation.evidence_id:
            related_source_ids.add(observation.evidence_id)

    if not set(evidence_ids).issubset(related_source_ids):
        raise HTTPException(
            status_code=422,
            detail="Resolution and trajectory decisions must use records linked to this care situation",
        )

    reason = payload.reason.strip()
    if not reason:
        raise HTTPException(status_code=422, detail="A non-empty reason is required for a situation status change")

    now = datetime.now(timezone.utc)
    context = dict(situation.context) if isinstance(situation.context, dict) else {}
    history = list(context.get("state_history") or [])
    history.append({
        "previous_state": previous_state.value,
        "new_state": payload.state.value,
        "actor_caregiver_id": session.caregiver_id,
        "reason": reason,
        "evidence_ids": evidence_ids,
        "recorded_at": now.isoformat(),
        "source": "caregiver_confirmed",
    })
    context["state_history"] = history[-100:]
    situation.context = context
    situation.state = payload.state

    try:
        db.commit()
        db.refresh(situation)
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="The care situation status could not be saved") from exc

    return SituationStateTransitionResponse(
        situation=situation,
        previous_state=previous_state,
        new_state=payload.state,
        actor_caregiver_id=session.caregiver_id,
        reason=reason,
        evidence_ids=evidence_ids,
        recorded_at=now,
    )


@router.post("/situations/update", response_model=List[SituationSchema])
def update_situations_endpoint(
    person_id: str,
    event_id: str,
    request: Request,
    reference_time: Optional[str] = None,
    db: Session = Depends(get_db),
):
    _require_change_permission(request, db, person_id, "add_evidence")
    _require_person_scope(request, db, person_id)
    event = db.query(CareEvent).filter(CareEvent.id == event_id, CareEvent.person_id == person_id).first()
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    ref_time = _parse_reference_time(reference_time) or datetime.now(timezone.utc)
    try:
        from app.services.care_continuity_execution import execute_care_continuity_reconciliation
        execute_care_continuity_reconciliation(
            db,
            person_id,
            workflow="on_demand_situation_update",
            source_event_id=str(event.id),
            reference_time=ref_time,
        )
        updated = update_situations(db, person_id, event, ref_time)
        db.commit()
        return updated
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="The care situation could not be updated with the current care record",
        ) from exc


# Coverage is recorded independently of event occurrence. It describes observation,
# not whether an event did or did not happen.

def _coverage_utc(value):
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _coverage_record_out(row) -> dict:
    """Serialize UTC-normalized coverage timestamps safely across DB dialects."""
    def utc(value):
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    return {
        "id": row.id,
        "person_id": row.person_id,
        "subject_type": row.subject_type,
        "subject_id": row.subject_id,
        "supersedes_coverage_id": row.supersedes_coverage_id,
        "window_start": utc(row.window_start),
        "window_end": utc(row.window_end),
        "coverage_status": row.coverage_status,
        "source_evidence_ids": row.source_evidence_ids or [],
        "rationale": row.rationale,
        "recorded_by_caregiver_id": row.recorded_by_caregiver_id,
        "created_at": utc(row.created_at),
    }

@router.post("/coverage", response_model=ObservationCoverageRecord, status_code=201)
def record_observation_coverage(
    payload: ObservationCoverageCreate, request: Request, db: Session = Depends(get_db),
):
    _require_change_permission(request, db, payload.person_id, "add_evidence")
    session = _require_person_scope(request, db, payload.person_id)
    caregiver_id = str(session.caregiver_id)
    if payload.window_end > datetime.now(timezone.utc):
        raise HTTPException(status_code=422, detail="Coverage windows cannot end in the future")
    source_ids = sorted(set(payload.source_evidence_ids))
    if source_ids:
        valid_ids = {
            row[0] for row in db.query(Evidence.id).filter(
                Evidence.person_id == payload.person_id, Evidence.id.in_(source_ids)
            ).all()
        }
        if valid_ids != set(source_ids):
            raise HTTPException(status_code=422, detail="Coverage evidence must belong to this care record")
    normalized_subject_id = payload.subject_id.strip() if payload.subject_id else None
    window_start_utc = payload.window_start.astimezone(timezone.utc)
    window_end_utc = payload.window_end.astimezone(timezone.utc)
    prior_coverage = None
    if payload.supersedes_coverage_id:
        prior_coverage = db.query(ObservationCoverage).filter(
            ObservationCoverage.id == payload.supersedes_coverage_id,
            ObservationCoverage.person_id == payload.person_id,
        ).with_for_update().one_or_none()
        if prior_coverage is None:
            raise HTTPException(status_code=404, detail="The coverage record to correct was not found.")
        if (
            prior_coverage.subject_type != payload.subject_type.strip()
            or prior_coverage.subject_id != normalized_subject_id
            or _coverage_utc(prior_coverage.window_start) != window_start_utc
            or _coverage_utc(prior_coverage.window_end) != window_end_utc
        ):
            raise HTTPException(
                status_code=409,
                detail="A coverage correction must keep the same care subject and exact time period.",
            )
        existing_successor = db.query(ObservationCoverage).filter(
            ObservationCoverage.supersedes_coverage_id == prior_coverage.id,
        ).one_or_none()
        if existing_successor is not None:
            same_retry = (
                existing_successor.person_id == payload.person_id
                and existing_successor.recorded_by_caregiver_id == caregiver_id
                and existing_successor.subject_type == payload.subject_type.strip()
                and existing_successor.subject_id == normalized_subject_id
                and _coverage_utc(existing_successor.window_start) == window_start_utc
                and _coverage_utc(existing_successor.window_end) == window_end_utc
                and existing_successor.coverage_status == payload.coverage_status
                and list(existing_successor.source_evidence_ids or []) == source_ids
                and existing_successor.rationale == payload.rationale.strip()
            )
            if same_retry:
                return _coverage_record_out(existing_successor)
            raise HTTPException(status_code=409, detail="This coverage record has already been corrected with different details.")
    row = ObservationCoverage(
        person_id=payload.person_id,
        subject_type=payload.subject_type.strip(),
        subject_id=normalized_subject_id,
        supersedes_coverage_id=payload.supersedes_coverage_id,
        # Normalize offset-bearing API timestamps before persistence. SQLite
        # drops timezone metadata for DateTime columns, so stored naive values
        # must already represent UTC to make round-trip serialization defensible.
        window_start=window_start_utc,
        window_end=window_end_utc,
        coverage_status=payload.coverage_status,
        source_evidence_ids=source_ids,
        rationale=payload.rationale.strip(),
        recorded_by_caregiver_id=caregiver_id,
    )
    db.add(row)
    try:
        db.commit()
        db.refresh(row)
    except IntegrityError as exc:
        db.rollback()
        if payload.supersedes_coverage_id:
            concurrent_successor = db.query(ObservationCoverage).filter(
                ObservationCoverage.supersedes_coverage_id == payload.supersedes_coverage_id,
            ).one_or_none()
            if concurrent_successor is not None:
                same_retry = (
                    concurrent_successor.person_id == payload.person_id
                    and concurrent_successor.recorded_by_caregiver_id == caregiver_id
                    and concurrent_successor.subject_type == payload.subject_type.strip()
                    and concurrent_successor.subject_id == normalized_subject_id
                    and _coverage_utc(concurrent_successor.window_start) == window_start_utc
                    and _coverage_utc(concurrent_successor.window_end) == window_end_utc
                    and concurrent_successor.coverage_status == payload.coverage_status
                    and list(concurrent_successor.source_evidence_ids or []) == source_ids
                    and concurrent_successor.rationale == payload.rationale.strip()
                )
                if same_retry:
                    return _coverage_record_out(concurrent_successor)
        raise HTTPException(status_code=409, detail="This coverage record was corrected by another update. Refresh and try again.") from exc
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Observation coverage could not be persisted") from exc
    return _coverage_record_out(row)


@router.get("/coverage/{person_id}", response_model=CoverageAssessment)
def get_observation_coverage(
    person_id: str,
    request: Request,
    subject_type: str = Query(..., min_length=1, max_length=120),
    subject_id: Optional[str] = Query(default=None, min_length=1, max_length=128),
    window_start: datetime = Query(...),
    window_end: datetime = Query(...),
    db: Session = Depends(get_db),
):
    _require_person_scope(request, db, person_id)
    if (
        window_start.tzinfo is None or window_start.utcoffset() is None
        or window_end.tzinfo is None or window_end.utcoffset() is None
    ):
        raise HTTPException(
            status_code=422,
            detail="window_start and window_end must include explicit timezone offsets",
        )
    if window_end <= window_start:
        raise HTTPException(status_code=422, detail="window_end must be later than window_start")
    return assess_observation_coverage(db, person_id, subject_type.strip(), window_start, window_end, subject_id.strip() if subject_id else None)


@router.get("/behavioral-intelligence/{person_id}")
def get_behavioral_intelligence(
    person_id: str,
    request: Request,
    as_of: Optional[str] = None,
    limit: int = Query(1000, ge=1, le=1000),
    db: Session = Depends(get_db),
):
    """Read-only, person-scoped behavioural intelligence over accepted source observations."""
    session = _require_person_scope(request, db, person_id)
    from app.services.caregiver_permissions import require_caregiver_permission
    require_caregiver_permission(db, person_id, str(session.caregiver_id), "view_lcr")
    from app.services.behavioral_intelligence import build_behavioral_intelligence

    reference_time = _parse_reference_time(as_of) or datetime.now(timezone.utc)
    superseded_ids = db.query(EvidenceObservation.supersedes_observation_id).filter(
        EvidenceObservation.person_id == person_id,
        EvidenceObservation.supersedes_observation_id.is_not(None),
    )
    query = (
        db.query(EvidenceObservation, Evidence)
        .join(Evidence, Evidence.id == EvidenceObservation.evidence_id)
        .filter(
            EvidenceObservation.person_id == person_id,
            Evidence.person_id == person_id,
            EvidenceObservation.epistemic_status.in_(("reported", "observed", "verified")),
            Evidence.evidence_status.is_(None)
            | (~func.lower(Evidence.evidence_status).in_(RETIRED_EVIDENCE_STATUSES)),
            ~EvidenceObservation.id.in_(superseded_ids),
        )
        .order_by(
            EvidenceObservation.occurred_at.desc().nullslast(),
            EvidenceObservation.recorded_at.desc(),
            EvidenceObservation.id.asc(),
        )
    )
    rows = query.limit(limit + 1).all()
    truncated = len(rows) > limit
    rows = rows[:limit]
    source_rows = [
        {
            "id": observation.id,
            "person_id": observation.person_id,
            "evidence_id": observation.evidence_id,
            "epistemic_status": observation.epistemic_status,
            "attribute": observation.attribute,
            "value_text": observation.value_text,
            "normalized_value": observation.normalized_value,
            "context": observation.context,
            "occurred_at": observation.occurred_at,
            "occurred_at_precision": observation.occurred_at_precision,
            "occurred_at_timezone": observation.occurred_at_timezone,
            "observed_at": observation.observed_at,
            "recorded_at": observation.recorded_at,
            "source_passage": observation.source_passage,
            "negated": observation.negated,
            "hedge_marker": observation.hedge_marker,
            "ambiguity_note": observation.ambiguity_note,
            "observer_label": observation.observer_label,
            "observer_caregiver_id": observation.observer_caregiver_id,
            "created_by_caregiver_id": observation.created_by_caregiver_id,
            "evidence_status": evidence.evidence_status,
            "source_text_sha256": evidence.source_text_sha256,
        }
        for observation, evidence in rows
    ]

    # Companion care observations are accepted into the LCR as CareAssertion
    # records, not EvidenceObservation rows. Include only caregiver-reviewed,
    # source-attributed time-bound observations; never include pending AI
    # proposals or AI-generated summary assertions.
    assertion_rows = (
        db.query(CareAssertion)
        .filter(
            CareAssertion.person_id == person_id,
            CareAssertion.field == "care_observation",
            CareAssertion.assertion_kind == "time_bound_observation",
            CareAssertion.assertion_status.in_(("accepted", "caregiver_reviewed")),
            CareAssertion.epistemic_state.in_(("reported", "observed", "verified")),
            CareAssertion.source_text.is_not(None),
        )
        .order_by(
            CareAssertion.observed_at.desc().nullslast(),
            CareAssertion.recorded_at.desc(),
            CareAssertion.id.asc(),
        )
        .limit(limit + 1)
        .all()
    )
    assertions_truncated = len(assertion_rows) > limit
    assertion_source_rows = []
    assertion_evidence_ids = sorted({
        str(evidence_id)
        for assertion in assertion_rows[:limit]
        for evidence_id in (assertion.evidence_ids or [])
        if evidence_id
    })
    active_assertion_evidence = {
        str(row[0])
        for row in db.query(Evidence.id, Evidence.evidence_status).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(assertion_evidence_ids or ["__none__"]),
            Evidence.evidence_status.is_(None)
            | (~func.lower(Evidence.evidence_status).in_(RETIRED_EVIDENCE_STATUSES)),
        ).all()
    }
    for assertion in assertion_rows[:limit]:
        source_context = assertion.source_context if isinstance(assertion.source_context, dict) else {}
        behavioural_context = source_context.get("behavioral_context")
        assertion_evidence_ids = [
            str(value) for value in (assertion.evidence_ids or []) if value
        ]
        valid_assertion_evidence_ids = [
            evidence_id for evidence_id in assertion_evidence_ids
            if evidence_id in active_assertion_evidence
        ]
        if assertion_evidence_ids and not valid_assertion_evidence_ids:
            continue
        assertion_source_rows.append({
            "id": assertion.id,
            "source_record_id": assertion.id,
            "source_record_type": "care_assertion",
            "source_id": assertion.id,
            "person_id": assertion.person_id,
            "evidence_id": valid_assertion_evidence_ids[0] if valid_assertion_evidence_ids else None,
            "epistemic_status": assertion.epistemic_state,
            "attribute": assertion.field,
            "value_text": assertion.asserted_value,
            "normalized_value": None,
            "context": behavioural_context if isinstance(behavioural_context, dict) else {},
            "occurred_at": assertion.observed_at,
            "occurred_at_precision": "exact" if assertion.observed_at is not None else "unknown",
            "occurred_at_timezone": None,
            "observed_at": assertion.observed_at,
            "recorded_at": assertion.recorded_at,
            "source_passage": assertion.source_text or assertion.asserted_value,
            "negated": None,
            "hedge_marker": None,
            "ambiguity_note": None,
            "observer_label": str(assertion.source_label or "Caregiver")[:80],
            "observer_caregiver_id": assertion.created_by_caregiver_id,
            "created_by_caregiver_id": assertion.created_by_caregiver_id,
        })

    source_rows.extend(assertion_source_rows)

    def _behavioural_source_sort_key(item):
        occurred = item.get("occurred_at")
        recorded = item.get("recorded_at")
        occurred_at = _parse_reference_time(occurred.isoformat() if isinstance(occurred, datetime) else str(occurred or "")) or datetime.min.replace(tzinfo=timezone.utc)
        recorded_at = _parse_reference_time(recorded.isoformat() if isinstance(recorded, datetime) else str(recorded or "")) or datetime.min.replace(tzinfo=timezone.utc)
        return occurred_at, recorded_at, str(item.get("id") or "")

    source_rows.sort(key=_behavioural_source_sort_key, reverse=True)
    truncated = bool(truncated or assertions_truncated or len(source_rows) > limit)
    source_rows = source_rows[:limit]
    intelligence = build_behavioral_intelligence(
        source_rows, person_id=person_id, as_of=reference_time, truncated=truncated,
    )
    # CIDE receives a deterministic, non-executing policy projection. It can
    # propose review candidates only; it cannot alter LCR facts or care plans.
    from app.services.behavioral_cide import evaluate_behavioral_intelligence
    intelligence["cide_assessment"] = evaluate_behavioral_intelligence(intelligence)
    return intelligence



@router.get("/functional-independence/{person_id}")
def get_functional_independence_intelligence(
    person_id: str,
    request: Request,
    as_of: Optional[str] = None,
    limit: int = Query(2000, ge=1, le=2000),
    db: Session = Depends(get_db),
):
    """Read-only, person-scoped functional ability projection over accepted LCR evidence."""
    session = _require_person_scope(request, db, person_id)
    from app.services.caregiver_permissions import require_caregiver_permission
    require_caregiver_permission(db, person_id, str(session.caregiver_id), "view_lcr")
    from app.services.functional_independence import build_functional_independence_intelligence

    reference_time = _parse_reference_time(as_of) or datetime.now(timezone.utc)
    from app.services.functional_independence_retrieval import (
        load_functional_independence_observations_with_coverage,
        load_functional_independence_baselines,
    )

    source_rows, history_truncated, currentness_complete = (
        load_functional_independence_observations_with_coverage(
            db, person_id, limit=limit,
        )
    )
    retrieval_incomplete = history_truncated or not currentness_complete
    activity_baselines = load_functional_independence_baselines(
        db, person_id, as_of=reference_time,
        source_rows=source_rows, history_truncated=retrieval_incomplete,
        currentness_complete=currentness_complete,
    )
    result = build_functional_independence_intelligence(
        source_rows, person_id=person_id, as_of=reference_time,
        truncated=history_truncated,
        currentness_complete=currentness_complete,
        activity_baselines=activity_baselines,
    )
    result["retrieval_status"] = (
        "partial_currentness_unavailable" if not currentness_complete
        else "partial_history_truncated" if history_truncated
        else "available" if source_rows
        else "empty"
    )
    result["history_truncated"] = bool(history_truncated)
    result["history_complete"] = not retrieval_incomplete
    result["assertion_currentness_check_complete"] = bool(currentness_complete)
    result["source_coverage"] = {
        "functional_observation_history": (
            "partial_history_truncated" if history_truncated else "available"
        ),
        "accepted_assertions": (
            "available" if currentness_complete else "unavailable_currentness_check"
        ),
    }
    return result

class CideOutcomeInput(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=96)
    event_type: str = Field(min_length=1, max_length=48)
    outcome_status: str = Field(min_length=1, max_length=32)
    description: Optional[str] = Field(default=None, max_length=4000)
    evidence_ids: List[str] = Field(default_factory=list, max_length=50)
    source_event_ids: List[str] = Field(default_factory=list, max_length=50)
    observed_at: Optional[datetime] = None


_CIDE_OUTCOME_EVENTS = {
    "caregiver_response", "action_planned", "action_taken",
    "professional_contacted", "outcome_observed", "decision_corrected",
    "safety_status_checked", "decision_partially_resolved",
    "decision_resolved", "decision_reopened",
}
_CIDE_OUTCOME_STATUSES = {
    "acknowledged", "planned", "completed", "not_followed", "unable_to_act",
    "improved", "worsened", "unchanged", "unknown", "corrected",
    "happening_now", "not_happening_now", "emergency_services_contacted",
}
_CIDE_OUTCOME_STATUS_BY_EVENT = {
    "caregiver_response": {"acknowledged", "unable_to_act"},
    "action_planned": {"planned", "not_followed", "unable_to_act"},
    "action_taken": {"completed", "unable_to_act"},
    "professional_contacted": {"completed", "unable_to_act"},
    "outcome_observed": {"improved", "worsened", "unchanged", "unknown"},
    "decision_corrected": {"corrected"},
    "safety_status_checked": {"happening_now", "not_happening_now", "unknown", "emergency_services_contacted"},
    "decision_partially_resolved": {"partially_resolved"},
    "decision_resolved": {"resolved"},
    "decision_reopened": {"reopened"},
}


def _validate_cide_outcome(classification: str | None, event_type: str, outcome_status: str) -> str | None:
    """Validate the meaning of an append-only decision outcome before persistence."""
    allowed_statuses = _CIDE_OUTCOME_STATUS_BY_EVENT.get(event_type)
    if allowed_statuses is None:
        return "Unsupported decision outcome event"
    if outcome_status not in allowed_statuses:
        return "This outcome does not match the selected update type"
    if event_type == "safety_status_checked" and classification != "immediate_safety_concern":
        return "A safety status can only be recorded for an immediate safety concern"
    return None


def _cide_ineligible_outcome_evidence_ids(
    evidence_ids: list[str], source_lookup: dict[str, dict[str, Any]],
) -> list[str]:
    """Return outcome evidence that is missing, retired, disputed, or inference-blocked."""
    return sorted({
        str(evidence_id)
        for evidence_id in evidence_ids
        if not isinstance(source_lookup.get(str(evidence_id)), dict)
        or source_lookup[str(evidence_id)].get("eligible") is not True
    })


def _cide_lifecycle_transition_error(current_state: str, event_type: str) -> str | None:
    """Reject duplicate or backwards lifecycle transitions without rewriting history."""
    allowed_from = {
        "decision_partially_resolved": {"open", "partially_resolved", "reopened"},
        "decision_resolved": {"open", "partially_resolved", "reopened"},
        "decision_reopened": {"resolved", "partially_resolved"},
    }
    permitted = allowed_from.get(event_type)
    if permitted is None:
        return "Unsupported decision lifecycle update"
    if current_state not in permitted:
        return (
            f"This decision is already {current_state.replace('_', ' ')}. "
            "Record a valid next update instead."
        )
    return None


def _cide_tables(db: Session):
    metadata = MetaData()
    return (
        Table("care_decisions", metadata, autoload_with=db.get_bind()),
        Table("decision_outcomes", metadata, autoload_with=db.get_bind()),
    )


def _cide_decision_dict(row: Any) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def _cide_outcome_dict(row: Any) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


@router.post("/cide/{person_id}/evaluate")
def evaluate_cide(
    person_id: str, request: Request, reference_time: Optional[str] = None,
    db: Session = Depends(get_db),
):
    _require_person_scope(request, db, person_id)
    ref_time = _parse_reference_time(reference_time) or datetime.now(timezone.utc)
    try:
        from app.services.cide_decision_engine import evaluate_cide_for_person
        result = evaluate_cide_for_person(db, person_id, ref_time)
        db.commit()
        decisions, _ = _cide_tables(db)
        rows = db.execute(
            select(decisions).where(
                decisions.c.person_id == person_id,
                decisions.c.decision_engine_version.is_not(None),
            ).order_by(decisions.c.created_at.desc(), decisions.c.id.asc()).limit(100)
        ).mappings().all()
        return {**result, "decisions": [dict(row) for row in rows]}
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Care decisions could not be reconciled with the current care record",
        ) from exc


@router.get("/cide/{person_id}/decisions")
def list_cide_decisions(
    person_id: str, request: Request, classification: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    _require_person_scope(request, db, person_id)
    decisions, outcomes = _cide_tables(db)
    query = select(decisions).where(
        decisions.c.person_id == person_id,
        decisions.c.decision_engine_version.is_not(None),
    )
    if classification:
        query = query.where(decisions.c.classification == classification)
    superseded_ids = select(decisions.c.supersedes_decision_id).where(
        decisions.c.person_id == person_id,
        decisions.c.supersedes_decision_id.is_not(None),
    )
    # Only the current decision for each source thread is shown. Earlier
    # decisions remain immutable and their outcome history follows the thread.
    query = query.where(~decisions.c.id.in_(superseded_ids))
    urgency_order = case(
        (decisions.c.urgency == "immediate", 0),
        (decisions.c.urgency == "prompt", 1),
        (decisions.c.urgency == "routine", 2),
        else_=3,
    )
    rows = db.execute(
        query.order_by(urgency_order, decisions.c.created_at.desc(), decisions.c.id.asc())
        .offset(offset).limit(limit)
    ).mappings().all()
    scope_keys = list(dict.fromkeys(
        row["decision_scope_key"] for row in rows if row["decision_scope_key"]
    ))
    history_rows = db.execute(
        select(decisions.c.id, decisions.c.decision_scope_key).where(
            decisions.c.person_id == person_id,
            decisions.c.decision_scope_key.in_(scope_keys),
            decisions.c.decision_engine_version.is_not(None),
        )
    ).all() if scope_keys else []
    decision_scope = {str(row.id): str(row.decision_scope_key) for row in history_rows}
    history_ids = list(decision_scope)
    outcome_rows = db.execute(
        select(outcomes).where(
            outcomes.c.person_id == person_id,
            outcomes.c.decision_id.in_(history_ids),
            outcomes.c.cide_event_type.is_not(None),
        ).order_by(outcomes.c.created_at.asc(), outcomes.c.id.asc())
    ).mappings().all() if history_ids else []
    grouped: dict[str, list[dict[str, Any]]] = {}
    for outcome in outcome_rows:
        scope = decision_scope.get(str(outcome["decision_id"]))
        if scope:
            grouped.setdefault(scope, []).append(dict(outcome))
    from app.services.cide_decision_engine import project_cide_decision_lifecycle
    return {
        "person_id": person_id,
        "count": len(rows),
        "decisions": [
            {
                **dict(row),
                "outcomes": grouped.get(str(row["decision_scope_key"]), []),
                "lifecycle": project_cide_decision_lifecycle(
                    grouped.get(str(row["decision_scope_key"]), []),
                    current_decision_id=str(row["id"]),
                ),
            }
            for row in rows
        ],
    }


@router.post("/cide/{person_id}/decisions/{decision_id}/outcomes", status_code=201)
def record_cide_outcome(
    person_id: str, decision_id: str, payload: CideOutcomeInput,
    request: Request, db: Session = Depends(get_db),
):
    _require_change_permission(request, db, person_id, "add_evidence")
    session = _require_person_scope(request, db, person_id)
    decisions, outcomes = _cide_tables(db)
    superseded_decision_ids = select(decisions.c.supersedes_decision_id).where(
        decisions.c.person_id == person_id,
        decisions.c.decision_engine_version.is_not(None),
        decisions.c.supersedes_decision_id.is_not(None),
    )
    decision_row = db.execute(select(
        decisions.c.id, decisions.c.classification, decisions.c.evidence_ids,
    ).where(
        decisions.c.id == decision_id,
        decisions.c.person_id == person_id,
        decisions.c.decision_engine_version.is_not(None),
        ~decisions.c.id.in_(superseded_decision_ids),
    )).first()
    if decision_row is None:
        raise HTTPException(status_code=404, detail="Care decision not found")
    if payload.event_type not in _CIDE_OUTCOME_EVENTS:
        raise HTTPException(status_code=422, detail="Unsupported decision outcome event")
    if payload.outcome_status not in _CIDE_OUTCOME_STATUSES:
        raise HTTPException(status_code=422, detail="Unsupported decision outcome status")
    outcome_error = _validate_cide_outcome(
        decision_row.classification, payload.event_type, payload.outcome_status,
    )
    if outcome_error:
        raise HTTPException(status_code=422, detail=outcome_error)
    key = payload.idempotency_key.strip()
    if not key:
        raise HTTPException(status_code=422, detail="An idempotency key is required")
    if payload.observed_at is not None and (
        payload.observed_at.tzinfo is None or payload.observed_at.utcoffset() is None
    ):
        raise HTTPException(status_code=422, detail="observed_at must include a timezone offset")

    evidence_ids = list(dict.fromkeys(x.strip() for x in payload.evidence_ids if x and x.strip()))
    event_ids = list(dict.fromkeys(x.strip() for x in payload.source_event_ids if x and x.strip()))
    if evidence_ids:
        valid = {
            str(row[0]) for row in db.query(Evidence.id).filter(
                Evidence.person_id == person_id,
                Evidence.id.in_(evidence_ids),
                or_(
                    Evidence.evidence_status.is_(None),
                    ~func.lower(Evidence.evidence_status).in_(RETIRED_EVIDENCE_STATUSES),
                ),
            ).all()
        }
        if valid != set(evidence_ids):
            raise HTTPException(status_code=422, detail="Outcome evidence must belong to this care record and remain eligible")
        # A source can become unusable after the decision was created (for
        # example, a later reliability review or an epistemic correction).
        # Do not let that source close or update a decision as if it were still
        # trustworthy. Reuse CIDE's canonical same-person eligibility rules.
        from app.services.cide_decision_engine import _load_source_record_lookup
        outcome_source_lookup = _load_source_record_lookup(db, person_id, evidence_ids)
        ineligible_outcome_evidence = _cide_ineligible_outcome_evidence_ids(
            evidence_ids, outcome_source_lookup,
        )
        if ineligible_outcome_evidence:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Some linked notes can no longer support this update. "
                    "Review the latest care record and use currently eligible evidence."
                ),
            )
    if event_ids:
        valid_events = {
            str(row[0]) for row in db.query(CareEvent.id).filter(
                CareEvent.person_id == person_id,
                CareEvent.id.in_(event_ids),
            ).all()
        }
        if valid_events != set(event_ids):
            raise HTTPException(status_code=422, detail="Outcome event references must belong to this care record")

    response = {
        "event_type": payload.event_type,
        "outcome_status": payload.outcome_status,
        "description": payload.description,
        "evidence_ids": evidence_ids,
        "source_event_ids": event_ids,
        "observed_at": payload.observed_at.astimezone(timezone.utc).isoformat() if payload.observed_at else None,
    }
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy import text
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"), {
            "lock_key": f"cide-outcome:{person_id}:{decision_id}:{key}",
        })
    existing = db.execute(select(outcomes).where(
        outcomes.c.person_id == person_id,
        outcomes.c.decision_id == decision_id,
        outcomes.c.cide_idempotency_key == key,
    )).mappings().first()
    if existing:
        if existing["cide_response_payload"] != response:
            raise HTTPException(status_code=409, detail="This idempotency key was already used for a different outcome")
        return dict(existing)

    lifecycle_event_types = {
        "decision_partially_resolved", "decision_resolved", "decision_reopened",
    }
    if payload.event_type in lifecycle_event_types:
        if db.get_bind().dialect.name == "postgresql":
            from sqlalchemy import text
            # Serialize lifecycle transitions per decision, not merely per
            # idempotency key, so two caregivers cannot resolve/reopen from
            # the same stale predecessor state concurrently.
            db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"), {
                "lock_key": f"cide-lifecycle:{person_id}:{decision_id}",
            })
        if not (payload.description or "").strip():
            raise HTTPException(
                status_code=422,
                detail="Add a short explanation for this decision update.",
            )
        if payload.event_type in {"decision_partially_resolved", "decision_resolved"} and not evidence_ids:
            raise HTTPException(
                status_code=422,
                detail="Link at least one saved supporting note or document before marking a decision resolved or partly resolved.",
            )
        decision_evidence_ids = {
            str(value) for value in (decision_row.evidence_ids or []) if value
        }
        if set(evidence_ids) - decision_evidence_ids:
            raise HTTPException(
                status_code=422,
                detail="A decision update can only use evidence already linked to that decision. Reconcile new care information first.",
            )
        lifecycle_rows = db.execute(select(
            outcomes.c.cide_event_type, outcomes.c.outcome_status,
        ).where(
            outcomes.c.person_id == person_id,
            outcomes.c.decision_id == decision_id,
            outcomes.c.cide_event_type.in_(lifecycle_event_types),
        ).order_by(outcomes.c.created_at.desc(), outcomes.c.id.desc()).limit(1)).first()
        current_state = (
            {"decision_partially_resolved": "partially_resolved",
             "decision_resolved": "resolved",
             "decision_reopened": "reopened"}.get(lifecycle_rows.cide_event_type, "open")
            if lifecycle_rows else "open"
        )
        transition_error = _cide_lifecycle_transition_error(
            current_state, payload.event_type,
        )
        if transition_error:
            raise HTTPException(status_code=409, detail=transition_error)

    row = {
        "id": str(uuid.uuid4()),
        "person_id": person_id,
        "decision_id": decision_id,
        "outcome_status": payload.outcome_status,
        "observed_at": payload.observed_at.astimezone(timezone.utc) if payload.observed_at else None,
        "description": payload.description,
        "evidence_ids": evidence_ids,
        "is_intended_outcome": False,
        "created_by_caregiver_id": session.caregiver_id,
        "created_at": datetime.now(timezone.utc),
        "cide_event_type": payload.event_type,
        "cide_idempotency_key": key,
        "cide_response_payload": response,
        "source_event_ids": event_ids,
    }
    try:
        db.execute(insert(outcomes).values(**row))
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="The care decision outcome could not be saved") from exc
    return row
