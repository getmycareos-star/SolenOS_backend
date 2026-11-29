from fastapi import APIRouter, Depends, HTTPException, Request, Query
import hashlib
import json
from sqlalchemy import inspect
from sqlalchemy.orm import Session
from typing import Any, List, Optional
from datetime import datetime, timezone
from app.core.database import get_db
from app.models.care import CareEvent, Evidence, Correction
from app.models.care_continuity import CareAssertion, EvidenceObservation
from app.models.anonymous_session import AnonymousSession
from app.models.change import Baseline, Change, ChangeConfirmationEvent, Pattern, Situation
from app.core.change_enums import ChangeType, SituationState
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
from app.models.open_loop import OpenLoopRecord
from app.models.uncertainty import InformationGap, OpenQuestion, Contradiction, UncertaintyAssessment
from app.models.caregiver_intelligence import CaregiverObservation
from app.models.significance import SignificanceAssessment
from app.api.care_delta import _scoped_identity
from app.services.care_attention_intelligence import build_care_attention_assessment
from app.services.individual_care_understanding import classify_baseline_candidate

router = APIRouter(prefix="/change", tags=["change"])


def _require_person_scope(request: Request, db: Session, person_id: str) -> AnonymousSession:
    """Require a live server-issued bearer session scoped to the requested care record."""
    authorization = request.headers.get("authorization", "")
    scheme, _, raw_token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not raw_token.strip():
        raise HTTPException(status_code=401, detail="A valid SolenOS care session is required")
    token_hash = hashlib.sha256(raw_token.strip().encode("utf-8")).hexdigest()
    session = (
        db.query(AnonymousSession)
        .filter(
            AnonymousSession.token_hash == token_hash,
            AnonymousSession.revoked_at.is_(None),
        )
        .first()
    )
    if session is None:
        raise HTTPException(status_code=401, detail="The SolenOS care session is invalid or expired")
    # SQLite returns timezone-naive datetimes for DateTime(timezone=True). Normalize
    # the loaded value before expiry comparison so the API and tests use the same
    # absolute-time semantics as PostgreSQL rather than relying on dialect-specific
    # SQL string comparison for timestamps.
    expires_at = session.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= datetime.now(timezone.utc):
        raise HTTPException(status_code=401, detail="The SolenOS care session is invalid or expired")
    if session.person_id != person_id:
        raise HTTPException(status_code=403, detail="This session cannot access the requested care record")
    return session



def _attention_enum(value):
    return getattr(value, "value", value)


def _bounded_rows(query, limit: int = 500):
    rows = query.limit(limit + 1).all()
    return rows[:limit], len(rows) > limit


@router.get("/attention/{person_id}")
def get_care_attention(person_id: str, request: Request, db: Session = Depends(get_db)):
    """Read-only, person-scoped attention assessment over persisted care evidence."""
    scoped_person_id, _ = _scoped_identity(request, db)
    if scoped_person_id != person_id:
        raise HTTPException(status_code=403, detail="This session cannot access the requested care record")

    available_tables = set(inspect(db.get_bind()).get_table_names())
    records: list[dict[str, Any]] = []
    baseline_items: list[dict[str, Any]] = []
    pending_baselines: list[dict[str, Any]] = []
    open_loops: list[dict[str, Any]] = []
    uncertainties: list[dict[str, Any]] = []
    missing_information: list[dict[str, Any]] = []
    source_limits: dict[str, bool] = {}

    if "evidence_observations" in available_tables:
        rows, bounded = _bounded_rows(
            db.query(EvidenceObservation)
            .filter(EvidenceObservation.person_id == person_id)
            .order_by(EvidenceObservation.occurred_at.desc().nullslast(), EvidenceObservation.recorded_at.desc()),
        )
        source_limits["evidence_observations"] = bounded
        for row in rows:
            records.append({
                "source": "evidence_observations",
                "id": row.id,
                "person_id": row.person_id,
                "subject_id": person_id,
                "subject_label": row.subject_label,
                "attribute": row.attribute,
                "value_text": row.value_text,
                "normalized_value": row.normalized_value,
                "units": row.units,
                "occurred_at": row.occurred_at,
                "observed_at": row.observed_at,
                "reported_at": row.reported_at,
                "recorded_at": row.recorded_at,
                "epistemic_status": row.epistemic_status,
                "evidence_ids": [row.evidence_id] if row.evidence_id else [],
                "negated": row.negated,
                "hedge_marker": row.hedge_marker,
                "ambiguity_note": row.ambiguity_note,
                "supersedes_observation_id": row.supersedes_observation_id,
                "status": "recorded",
            })
    else:
        source_limits["evidence_observations"] = True

    if "caregiver_observations" in available_tables:
        rows, bounded = _bounded_rows(
            db.query(CaregiverObservation)
            .filter(
                CaregiverObservation.person_id == person_id,
                CaregiverObservation.is_promoted_to_shared.is_(True),
            )
            .order_by(CaregiverObservation.event_time.desc().nullslast(), CaregiverObservation.created_at.desc()),
        )
        source_limits["caregiver_observations"] = bounded
        for row in rows:
            observation_type = _attention_enum(row.observation_type)
            records.append({
                "source": "caregiver_observations",
                "id": row.id,
                "person_id": row.person_id,
                "subject_id": person_id,
                "subject_label": "Care recipient",
                "observation_category": str(observation_type or "caregiver_observation").casefold(),
                "observation_content": row.observation_content,
                "occurred_at": row.event_time,
                "recorded_at": row.created_at,
                "epistemic_status": "reported",
                "evidence_ids": [],
                "status": "recorded",
            })
    else:
        source_limits["caregiver_observations"] = True

    if "care_assertions" in available_tables:
        rows, bounded = _bounded_rows(
            db.query(CareAssertion)
            .filter(CareAssertion.person_id == person_id, CareAssertion.is_baseline.is_(True))
            .order_by(CareAssertion.recorded_at.desc()),
        )
        source_limits["baseline_assertions"] = bounded
        for row in rows:
            status = str(row.assertion_status or "").casefold()
            candidate = {
                "id": row.id,
                "person_id": row.person_id,
                "subject_id": row.subject_id,
                "subject_type": row.subject_type,
                "field": row.field,
                "attribute": str(row.field or "").rsplit(".", 1)[-1],
                "asserted_value": row.asserted_value,
                "value_text": row.asserted_value,
                "assertion_status": status,
                "epistemic_state": row.epistemic_state,
                "epistemic_status": row.epistemic_state,
                "is_baseline": bool(row.is_baseline),
                "updated_by_caregiver_id": row.updated_by_caregiver_id,
                "created_by_caregiver_id": row.created_by_caregiver_id,
                "evidence_ids": row.evidence_ids or [],
                "recorded_at": row.recorded_at,
                "source": "assertions",
            }
            classification = classify_baseline_candidate("assertions", candidate, status)
            if classification == "established":
                candidate["baseline_basis"] = "caregiver_accepted_assertion"
                baseline_items.append(candidate)
            elif classification == "pending_review":
                pending_baselines.append(candidate)
    else:
        source_limits["baseline_assertions"] = True

    if "open_loop_records" in available_tables:
        rows, bounded = _bounded_rows(
            db.query(OpenLoopRecord)
            .filter(OpenLoopRecord.person_id == person_id)
            .order_by(OpenLoopRecord.deadline_at.asc().nullslast(), OpenLoopRecord.created_at.desc()),
        )
        source_limits["open_loop_records"] = bounded
        for row in rows:
            linked_ids = []
            for item in row.evidence or []:
                if isinstance(item, str):
                    linked_ids.append(item)
                elif isinstance(item, dict):
                    value = item.get("evidence_id") or item.get("record_id") or item.get("id")
                    if value:
                        linked_ids.append(str(value))
            open_loops.append({
                "source": "open_loop_records",
                "id": row.id,
                "title": row.title,
                "description": row.description,
                "status": row.status,
                "recorded_status": row.status,
                "loop_type": row.loop_type,
                "source_type": row.source_type,
                "source_id": row.source_id,
                "owner": row.owner_label or row.owner_role,
                "due_at": row.deadline_at,
                "deadline_at": row.deadline_at,
                "deadline_source": row.deadline_source,
                "priority": row.priority,
                "priority_reasons": row.priority_reasons or [],
                "consequence_of_delay": row.consequence_of_delay,
                "uncertainty": row.uncertainty,
                "review_at": row.review_at,
                "deferred_reason": row.deferred_reason,
                "evidence_ids": sorted(set(linked_ids)),
                "created_at": row.created_at,
            })
    else:
        source_limits["open_loop_records"] = True

    if "information_gaps" in available_tables:
        rows, bounded = _bounded_rows(
            db.query(InformationGap)
            .filter(InformationGap.person_id == person_id)
            .order_by(InformationGap.updated_at.desc().nullslast(), InformationGap.created_at.desc()),
        )
        source_limits["information_gaps"] = bounded
        for row in rows:
            missing_information.append({
                "source": "information_gaps",
                "id": row.id,
                "title": row.field,
                "description": row.description,
                "status": _attention_enum(row.lifecycle_status),
                "lifecycle_status": _attention_enum(row.lifecycle_status),
                "priority": _attention_enum(row.priority),
                "evidence_ids": row.evidence_ids or [],
                "expected_by": row.expected_by,
                "created_at": row.created_at,
            })
    else:
        source_limits["information_gaps"] = True

    if "open_questions" in available_tables:
        rows, bounded = _bounded_rows(
            db.query(OpenQuestion)
            .filter(OpenQuestion.person_id == person_id)
            .order_by(OpenQuestion.asked_at.desc()),
        )
        source_limits["open_questions"] = bounded
        for row in rows:
            uncertainties.append({
                "source": "open_questions",
                "id": row.id,
                "title": row.question,
                "status": row.status,
                "evidence_ids": row.evidence_ids or [],
                "created_at": row.asked_at,
            })
    else:
        source_limits["open_questions"] = True

    if "contradictions" in available_tables:
        rows, bounded = _bounded_rows(
            db.query(Contradiction)
            .filter(Contradiction.person_id == person_id)
            .order_by(Contradiction.created_at.desc()),
        )
        source_limits["contradictions"] = bounded
        for row in rows:
            uncertainties.append({
                "source": "contradictions",
                "id": row.id,
                "title": row.field,
                "description": row.description,
                "status": row.resolution_status,
                "evidence_ids": row.evidence_ids or [],
                "created_at": row.created_at,
            })
    else:
        source_limits["contradictions"] = True

    if "uncertainty_assessments" in available_tables:
        rows, bounded = _bounded_rows(
            db.query(UncertaintyAssessment)
            .filter(UncertaintyAssessment.person_id == person_id, UncertaintyAssessment.is_active.is_(True))
            .order_by(UncertaintyAssessment.assessed_at.desc()),
        )
        source_limits["uncertainty_assessments"] = bounded
        for row in rows:
            uncertainties.append({
                "source": "uncertainty_assessments",
                "id": row.id,
                "title": row.field,
                "status": "open" if row.is_active else "closed",
                "epistemic_state": _attention_enum(row.epistemic_state),
                "evidence_ids": row.evidence_ids or [],
                "created_at": row.assessed_at,
            })
    else:
        source_limits["uncertainty_assessments"] = True

    persisted_changes = []
    if "changes" in available_tables:
        change_rows, changes_bounded = _bounded_rows(
            db.query(Change)
            .filter(Change.person_id == person_id, Change.is_active.is_(True))
            .order_by(Change.created_at.desc()),
            limit=200,
        )
        source_limits["changes"] = changes_bounded
        event_ids = sorted({
            str(event_id)
            for change in change_rows
            for event_id in (change.evidence_ids or [])
            if event_id
        })
        event_rows = (
            db.query(CareEvent)
            .filter(CareEvent.person_id == person_id, CareEvent.id.in_(event_ids))
            .all()
            if event_ids and "care_events" in available_tables else []
        )
        events_by_id = {str(event.id): event for event in event_rows}
        for change in change_rows:
            baseline = db.get(Baseline, change.baseline_id) if change.baseline_id and "baselines" in available_tables else None
            if baseline is not None and baseline.person_id != person_id:
                baseline = None
            assessment = db.get(SignificanceAssessment, change.significance_assessment_id) if change.significance_assessment_id and "significance_assessments" in available_tables else None
            if assessment is not None and assessment.person_id != person_id:
                assessment = None
            source_records = []
            for event_id in (change.evidence_ids or []):
                event = events_by_id.get(str(event_id))
                if event is None:
                    continue
                source_records.append({
                    "source": "care_events",
                    "record_id": event.id,
                    "title": event.title or event.description or "Care observation",
                    "occurred_at": event.occurred_at,
                    "recorded_at": event.recorded_at,
                    "evidence_ids": event.evidence_ids or [],
                })
            persisted_changes.append({
                "id": change.id,
                "title": f"Recorded change in {change.subject_type}",
                "change_type": _attention_enum(change.change_type),
                "change_direction": _attention_enum(change.change_direction),
                "previous_state": change.previous_state,
                "current_state": change.current_state,
                "explanation": change.explanation,
                "significance_verdict": _attention_enum(
                    assessment.verdict if assessment is not None else change.significance_verdict
                ),
                "significance_assessment_id": assessment.id if assessment is not None else change.significance_assessment_id,
                "significance_assessment_status": "available" if assessment is not None else "not_recorded",
                "evidence_status": _attention_enum(assessment.evidence_status) if assessment is not None else "unknown",
                "evidence_confidence": assessment.evidence_confidence if assessment is not None else change.confidence,
                "significance_confidence": assessment.significance_confidence if assessment is not None else None,
                "assessment_dimensions": assessment.dimensions if assessment is not None else [],
                "attention_candidate": bool(assessment.attention_candidate if assessment is not None else change.attention_candidate),
                "follow_up_candidate": bool(assessment.follow_up_candidate if assessment is not None else change.follow_up_candidate),
                "action_status": "not_recorded",
                "linked_follow_up_outcome_status": "not_recorded",
                "linked_follow_up_id": None,
                "baseline_coverage_status": change.baseline_coverage_status,
                "current_coverage_status": change.current_coverage_status,
                "baseline_is_stable": bool(baseline.is_stable) if baseline is not None else False,
                "baseline_history_completeness": baseline.history_completeness if baseline is not None else "unknown",
                "expected_source_record_count": len(change.evidence_ids or []),
                "records": source_records,
            })
    else:
        source_limits["changes"] = True

    for item in pending_baselines:
        missing_information.append({
            "source": "baseline_review",
            "id": item["id"],
            "title": f"Baseline needs caregiver review: {item['field']}",
            "status": "pending_review",
            "evidence_ids": item["evidence_ids"],
            "created_at": item["recorded_at"],
        })

    source_coverage = {
        "persisted_change_source_available": "changes" in available_tables,
        "persisted_change_history_bounded": source_limits.get("changes", False),
        "source_limits": source_limits,
        "source_tables_checked": sorted(source_limits),
    }
    return build_care_attention_assessment(
        records=records,
        open_loops=open_loops,
        uncertainties=uncertainties,
        missing_information=missing_information,
        baseline_items=baseline_items,
        persisted_changes=persisted_changes,
        as_of=datetime.now(timezone.utc),
        source_coverage=source_coverage,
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
                "baseline_id": row.baseline_id,
                "previous_state": row.previous_state,
                "current_state": row.current_state,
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
    _require_person_scope(request, db, person_id)
    ref_time = _parse_reference_time(reference_time)
    changes = detect_event_changes(db, person_id, event_type, subject_id, ref_time)
    db.commit()
    return changes


@router.post("/changes/reassess", response_model=List[ChangeSchema])
def reassess_changes(person_id: str, request: Request, db: Session = Depends(get_db)):
    """Reconcile change assessments from this person's persisted care events only."""
    _require_person_scope(request, db, person_id)
    try:
        from app.services.capture_review import backfill_structured_daily_capture_observations
        from app.services.change_intelligence_reconciliation import reconcile_person_change_intelligence

        # Backfill deterministic details from older structured Daily Care
        # submissions before reassessing the longitudinal record. This is
        # idempotent and runs only on this authenticated, explicit write path.
        backfill_structured_daily_capture_observations(db, person_id=person_id, limit=200)
        # Shared by this explicit endpoint and source-write paths so the same
        # reconciliation semantics apply to new/late evidence and corrections.
        reconcile_person_change_intelligence(db, person_id)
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
    """Record an audited caregiver confirmation decision without rewriting source evidence."""
    session = _require_person_scope(request, db, person_id)
    allowed_statuses = {"awaiting_confirmation", "confirmed", "rejected", "inconclusive", "resolved"}
    if payload.status not in allowed_statuses:
        raise HTTPException(status_code=422, detail="Unsupported confirmation status")
    if payload.status in {"confirmed", "rejected", "inconclusive", "resolved"} and not (payload.reason or "").strip():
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
    if payload.status == "confirmed" and not supplied_evidence_ids:
        raise HTTPException(
            status_code=422,
            detail="At least one saved source record is required to confirm a change",
        )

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
        "detected": {"awaiting_confirmation", "confirmed", "rejected", "inconclusive", "resolved"},
        "awaiting_confirmation": {"confirmed", "rejected", "inconclusive", "resolved"},
        "confirmed": {"awaiting_confirmation", "resolved"},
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
    return ChangeDetailResponse(
        change=change,
        evidence=evidence,
        assertions=assertion_evidence,
        observations=observation_evidence,
        source_evidence=source_evidence,
        confirmation_history=history,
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
    _require_person_scope(request, db, person_id)
    from app.services.pattern_detection import detect_patterns as _detect_patterns
    ref_time = _parse_reference_time(reference_time)
    patterns = _detect_patterns(db, person_id, event_type, subject_id, ref_time)
    db.commit()
    return patterns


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
    _require_person_scope(request, db, person_id)
    ref_time = _parse_reference_time(reference_time)
    situations = detect_situations(db, person_id, ref_time)
    db.commit()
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
    _require_person_scope(request, db, person_id)
    event = db.query(CareEvent).filter(CareEvent.id == event_id, CareEvent.person_id == person_id).first()
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    ref_time = _parse_reference_time(reference_time)
    updated = update_situations(db, person_id, event, ref_time)
    db.commit()
    return updated


# Coverage is recorded independently of event occurrence. It describes observation,
# not whether an event did or did not happen.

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
    session = _require_person_scope(request, db, payload.person_id)
    if payload.window_end > datetime.now(timezone.utc):
        raise HTTPException(status_code=422, detail="Coverage windows cannot end in the future")
    source_ids = list(dict.fromkeys(payload.source_evidence_ids))
    if source_ids:
        valid_ids = {
            row[0] for row in db.query(Evidence.id).filter(
                Evidence.person_id == payload.person_id, Evidence.id.in_(source_ids)
            ).all()
        }
        if valid_ids != set(source_ids):
            raise HTTPException(status_code=422, detail="Coverage evidence must belong to this care record")
    row = ObservationCoverage(
        person_id=payload.person_id,
        subject_type=payload.subject_type.strip(),
        # Normalize offset-bearing API timestamps before persistence. SQLite
        # drops timezone metadata for DateTime columns, so stored naive values
        # must already represent UTC to make round-trip serialization defensible.
        window_start=payload.window_start.astimezone(timezone.utc),
        window_end=payload.window_end.astimezone(timezone.utc),
        coverage_status=payload.coverage_status,
        source_evidence_ids=source_ids,
        rationale=payload.rationale.strip(),
        recorded_by_caregiver_id=session.caregiver_id,
    )
    db.add(row)
    try:
        db.commit()
        db.refresh(row)
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Observation coverage could not be persisted") from exc
    return _coverage_record_out(row)


@router.get("/coverage/{person_id}", response_model=CoverageAssessment)
def get_observation_coverage(
    person_id: str,
    request: Request,
    subject_type: str = Query(..., min_length=1, max_length=120),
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
    return assess_observation_coverage(db, person_id, subject_type.strip(), window_start, window_end)
