"""Caregiver adaptation API.

This state changes how SolenOS presents support. It is not care evidence and must
never write to or alter the Living Care Record.
"""
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session
from sqlalchemy import text, func, or_, and_

from app.api.collaboration import _scope
from app.core.database import get_db
from app.models.caregiver_adaptation import CaregiverAdaptationProfile, CaregiverAdaptationEvent, CaregiverAdaptationRevision
from app.models.collaboration import ConsentRecord
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.learning_system import ProductUsageEvent
from app.models.caregiver_intelligence import CaregiverProfile, CaregiverResponsibility, CaregiverHandoff, ResponsibilityGap, CaregiverResponsibilityTimeEstimate, CaregiverAppointmentCoverageEvent
from app.core.caregiver_enums import (
    HandoffAcceptanceStatus, CoverageGapStatus, ResponsibilityStatus,
    ResponsibilityAcceptanceStatus,
)
from app.models.care import Caregiver
from app.models.time_location import Appointment
from app.models.open_loop import OpenLoopRecord
from app.api.open_loops import OPEN_STATES
from app.models.caregiver_availability import CaregiverAvailabilityReport
from app.models.caregiver_workflow_baseline import CaregiverWorkflowBaseline
from app.services.caregiver_capacity_intelligence import build_caregiver_capacity_assessment, RESPONSIBILITY_TIME_ESTIMATE_MAX_AGE_DAYS
from app.services.caregiver_permissions import require_caregiver_permission, caregiver_has_permission
from app.services.companion_caregiver_context import _caregiver_demand_reconciliation

router = APIRouter(tags=["caregiver adaptation"])

def _adaptation_scope(request: Request, db: Session, *, required_permission: str):
    person_id, caregiver
…[1 chars truncated — re-run with head/grep/tail for full output]…
aregiverAdaptationEvent).filter(
        CaregiverAdaptationEvent.person_id == person_id,
        CaregiverAdaptationEvent.caregiver_id == caregiver_id,
        CaregiverAdaptationEvent.recorded_at >= since,
    ).order_by(CaregiverAdaptationEvent.recorded_at.desc()).limit(501).all()
    sample_truncated = len(rows) > 500
    rows = rows[:500]
    feedback = [
        row for row in rows
        if row.event_type == "adaptation_feedback"
        and isinstance(row.event_data, dict)
        and row.event_data.get("usefulness") in {"helpful", "not_helpful", "uncertain"}
    ]
    helpful = sum(1 for row in feedback if row.event_data.get("usefulness") == "helpful")
    not_helpful = sum(1 for row in feedback if row.event_data.get("usefulness") == "not_helpful")
    consent = db.query(ConsentRecord).filter_by(
        person_id=person_id, caregiver_id=caregiver_id,
    ).first()
    learning_consent_active = bool(
        consent is not None
        and consent.revoked_at is None
        and consent.data_improvement_consent is True
        and consent.medical_disclaimer_acknowledged is True
        and consent.privacy_model_acknowledged is True
        and consent.multi_caregiver_acknowledged is True
        and consent.no_advertising_acknowledged is True
    )
    # Workflow counts are friction indicators. Task durations are only
    # compared when the caregiver has supplied an explicit baseline and the
    # consented event stream contains matched start/completion pairs.
    workflow_activity: dict[str, dict[str, int]] = {}
    duration_comparisons: list[dict[str, Any]] = []
    if learning_consent_active:
        usage_rows = db.query(
            ProductUsageEvent.workflow,
            ProductUsageEvent.event_name,
            func.count(ProductUsageEvent.id),
        ).filter(
            ProductUsageEvent.person_id == person_id,
            ProductUsageEvent.caregiver_id == caregiver_id,
            ProductUsageEvent.occurred_at >= since,
        ).group_by(
            ProductUsageEvent.workflow, ProductUsageEvent.event_name,
        ).all()
        event_keys = {
            "workflow_started": "started",
            "workflow_completed": "completed",
            "workflow_abandoned": "abandoned",
            "navigation_repeated": "repeated_navigation",
            "save_failed": "save_failures",
            "validation_failed": "validation_failures",
            "retrieval_empty": "empty_retrievals",
            "api_write_failed": "write_failures",
            "api_write_succeeded": "successful_writes",
            "document_extraction_failed": "document_extraction_failures",
            "document_review_corrected": "document_review_corrections",
            "ai_suggestion_accepted": "accepted_suggestions",
            "ai_suggestion_corrected": "corrected_suggestions",
            "ai_suggestion_rejected": "rejected_suggestions",
            "appointment_created": "appointments_created",
            "handoff_shared": "handoffs_shared",
        }
        for workflow, event_name, count in usage_rows:
            metric = event_keys.get(event_name)
            if metric:
                workflow_activity.setdefault(workflow, {})[metric] = int(count)

        usage_events = db.query(ProductUsageEvent).filter(
            ProductUsageEvent.person_id == person_id,
            ProductUsageEvent.caregiver_id == caregiver_id,
            ProductUsageEvent.occurred_at >= since,
            ProductUsageEvent.event_name.in_(["workflow_started", "workflow_completed"]),
        ).order_by(
            ProductUsageEvent.occurred_at.asc(),
            ProductUsageEvent.id.asc(),
        ).limit(2001).all()
        from app.services.workflow_duration_measurement import pair_workflow_duration_events
        durations, duration_sample_truncated = pair_workflow_duration_events(
            usage_events, max_events=2000,
        )

        baselines = db.query(CaregiverWorkflowBaseline).filter(
            CaregiverWorkflowBaseline.person_id == person_id,
            CaregiverWorkflowBaseline.caregiver_id == caregiver_id,
        ).order_by(CaregiverWorkflowBaseline.recorded_at.desc(), CaregiverWorkflowBaseline.id.desc()).limit(100).all()
        latest_baselines = {}
        for baseline in baselines:
            latest_baselines.setdefault((baseline.workflow, baseline.task_key), baseline)
        for key, baseline in latest_baselines.items():
            # A capped event stream is not a representative cohort. Suppress
            # duration comparisons rather than calculating a median from the
            # oldest 2,000 rows while silently excluding later observations.
            if duration_sample_truncated:
                continue
            versioned_samples = [
                (version, sorted(
                    sample[0] for sample in samples
                    if sample[1] >= baseline.recorded_at
                ))
                for (workflow, task_key, version), samples in durations.items()
                if (workflow, task_key) == key
            ]
            try:
                # Reconstruct the preference cohort from immutable revision
                # history for every baseline. Older rows stored the aggregate
                # profile version, which also advanced for care-profile edits.
                baseline_version = _adaptation_preference_version_at(
                    db, person_id, caregiver_id, baseline.recorded_at,
                )
            except HTTPException:
                # An ambiguous legacy baseline must not be used to claim a
                # before/after result.
                continue
            for adaptation_version, samples in versioned_samples:
                # A baseline only measures later adaptation versions. Comparing
                # events from the same/older version would be a pre/post claim
                # without an actual post-change observation window.
                if adaptation_version <= baseline_version:
                    continue
                if len(samples) < 3 or (baseline.baseline_method == "timed_observation" and baseline.sample_count < 3):
                    continue
                median = samples[len(samples) // 2] if len(samples) % 2 else int((samples[len(samples) // 2 - 1] + samples[len(samples) // 2]) / 2)
                duration_comparisons.append({
                    "workflow": baseline.workflow,
                    "task_key": baseline.task_key,
                    "adaptation_version": adaptation_version,
                    "baseline_seconds": baseline.baseline_seconds,
                    "baseline_method": baseline.baseline_method,
                    "baseline_sample_count": baseline.sample_count,
                    "baseline_adaptation_version": baseline_version,
                    "observed_median_seconds": median,
                    "observed_sample_count": len(samples),
                    "difference_seconds": baseline.baseline_seconds - median,
                    "interpretation": "descriptive_comparison_not_causal_time_saved",
                })

    effort_since = datetime.now(timezone.utc) - timedelta(days=90)
    effort_rows = db.query(CaregiverAdaptationEvent).filter(
        CaregiverAdaptationEvent.person_id == person_id,
        CaregiverAdaptationEvent.caregiver_id == caregiver_id,
        CaregiverAdaptationEvent.event_type == "adaptation_feedback",
        CaregiverAdaptationEvent.recorded_at >= effort_since,
    ).order_by(CaregiverAdaptationEvent.recorded_at.desc(), CaregiverAdaptationEvent.id.desc()).limit(101).all()
    effort_truncated = len(effort_rows) > 100
    effort_rows = effort_rows[:100]
    effort_distribution: dict[str, int] = {}
    effort_by_adaptation_version: dict[str, dict[str, int]] = {}
    effort_observations = []
    for row in effort_rows:
        data = row.event_data if isinstance(row.event_data, dict) else {}
        change = data.get("effort_change")
        if change not in {"much_less", "a_little_less", "about_the_same", "a_little_more", "much_more", "not_sure"}:
            continue
        effort_distribution[change] = effort_distribution.get(change, 0) + 1
        version = data.get("adaptation_version")
        if isinstance(version, int) and not isinstance(version, bool):
            version_key = str(version)
            version_counts = effort_by_adaptation_version.setdefault(version_key, {})
            version_counts[change] = version_counts.get(change, 0) + 1
        if len(effort_observations) < 20:
            effort_observations.append({
                "workflow": data.get("workflow"),
                "effort_change": change,
                "reported_at": row.recorded_at.isoformat(),
                "adaptation_version": data.get("adaptation_version") if isinstance(data.get("adaptation_version"), int) and not isinstance(data.get("adaptation_version"), bool) else None,
            })

    return {
        "window_days": 30,
        "sample_truncated": sample_truncated,
        "caregiver_reported_feedback_count": len(feedback),
        "caregiver_reported_helpful": helpful,
        "caregiver_reported_not_helpful": not_helpful,
        "latest_feedback_at": max((row.recorded_at for row in feedback), default=None).isoformat()
            if feedback else None,
        "capacity_check_ins": sum(1 for row in rows if row.event_type == "capacity_check_in"),
        "burden_reports": sum(1 for row in rows if row.event_type == "burden_source_reported"),
        "recovery_reports": sum(1 for row in rows if row.event_type == "recovery_reported"),
        "workflow_activity": workflow_activity,
        "duration_comparisons": duration_comparisons,
        "duration_sample_truncated": duration_sample_truncated if learning_consent_active else False,
        "effort_observations_90d": len(effort_distribution) and sum(effort_distribution.values()) or 0,
        "effort_change_distribution_90d": effort_distribution,
        "effort_change_by_adaptation_version_90d": effort_by_adaptation_version,
        "effort_observations": effort_observations,
        "effort_observations_truncated": effort_truncated,
        "workflow_activity_consent": "active" if learning_consent_active else "not_enabled",
        "time_saved_measurement": "not_established",
        "workflow_elapsed_measurement": (
            "matched_task_start_to_completion_wall_clock"
            if duration_comparisons and not duration_sample_truncated
            else "not_available"
        ),
        "duration_interpretation_limit": (
            "Elapsed time includes caregiver interaction, pauses, device activity and network or server waiting. "
            "It is not active caregiver effort and cannot be reported as time saved."
        ),
        "interpretation": "These are caregiver-reported signals and consented interaction counts. They do not prove that SolenOS caused a change in caregiver burden. Workflow elapsed-time comparisons are shown only when a baseline and at least three unambiguous, matched, consented start/completion observations exist and the event sample is not truncated. Elapsed time includes interaction, pauses and network/server waiting; it is not active caregiver effort. Repeated effort reports are self-assessments, not proof of causation; differences are descriptive and do not establish time saved or work avoided.",
    }


@router.post("/caregiver/adaptation/revisions/{version}/restore")
def restore_caregiver_adaptation_revision(
    version: int, payload: RestoreAdaptationRevision,
    request: Request, db: Session = Depends(get_db),
):
    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    if version < 1:
        raise HTTPException(status_code=422, detail="That saved version is not valid.")
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text(
            "SELECT pg_advisory_xact_lock(hashtextextended(:scope_key, 0))"
        ), {"scope_key": f"{person_id}:{caregiver_id}"})
    source = db.query(CaregiverAdaptationRevision).filter_by(
        person_id=person_id, caregiver_id=caregiver_id, version=version,
    ).first()
    if source is None:
        raise HTTPException(status_code=404, detail="That saved version could not be found.")
    row = db.query(CaregiverAdaptationProfile).filter_by(
        person_id=person_id, caregiver_id=caregiver_id,
    ).with_for_update().first()
    current_version = row.version if row is not None else 0
    if current_version != payload.expected_version:
        raise HTTPException(status_code=409, detail="Your settings changed. Refresh and try again.")
    snapshot = source.snapshot if isinstance(source.snapshot, dict) else {}
    preferences = snapshot.get("preferences", {})
    # Restoring presentation preferences must not roll back a newer
    # caregiver capacity report. Capacity history is event-based and remains
    # governed by its own timestamps and explicit recovery check-ins.
    capacity_state = (row.capacity_state or {}) if row is not None else {}
    if not isinstance(preferences, dict) or not isinstance(capacity_state, dict):
        raise HTTPException(status_code=409, detail="That saved version cannot be restored safely.")
    try:
        _validate_preferences(preferences)
    except HTTPException as exc:
        raise HTTPException(status_code=409, detail="That saved version contains unsupported preferences.") from exc
    if capacity_state:
        _validate_capacity_state(capacity_state)
    if row is None:
        row = CaregiverAdaptationProfile(
            id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
            version=1, care_profile_version=0, revision_version=1,
            preferences=preferences, capacity_state=capacity_state,
            adaptation_state={},
        )
        db.add(row)
        next_version = 1
    else:
        row.preferences = preferences
        row.capacity_state = capacity_state
        row.version += 1
        row.revision_version += 1
        next_version = row.version
    db.flush()
    db.add(CaregiverAdaptationRevision(
        id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
        version=row.revision_version,
        preference_version=row.version,
        care_profile_version=row.care_profile_version,
        snapshot={"preferences": preferences, "capacity_state": capacity_state, "care_profile_state": row.care_profile_state if row is not None else None},
        change_source="restore",
    ))
    db.commit()
    db.refresh(row)
    return _profile_json(row)


@router.get("/caregiver/adaptation/care-profile")
def get_persisted_care_profile_state(request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    row = db.query(CaregiverAdaptationProfile).filter_by(
        person_id=person_id, caregiver_id=caregiver_id,
    ).first()
    return {
        "version": row.care_profile_version if row is not None else 0,
        "care_profile_state": row.care_profile_state if row is not None else None,
    }


@router.put("/caregiver/adaptation/care-profile")
def save_persisted_care_profile_state(
    payload: CareProfileStateUpdate, request: Request, db: Session = Depends(get_db),
):
    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    care_profile_state = _validate_care_profile_state(payload.care_profile_state)
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text(
            "SELECT pg_advisory_xact_lock(hashtextextended(:scope_key, 0))"
        ), {"scope_key": f"{person_id}:{caregiver_id}"})
    row = db.query(CaregiverAdaptationProfile).filter_by(
        person_id=person_id, caregiver_id=caregiver_id,
    ).with_for_update().first()
    current_version = row.care_profile_version if row is not None else 0
    if current_version != payload.expected_version:
        raise HTTPException(status_code=409, detail="Your caregiver profile changed. Refresh and try again.")
    if row is None:
        row = CaregiverAdaptationProfile(
            id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
            version=1, care_profile_version=1, revision_version=1,
            preferences={}, capacity_state={}, adaptation_state={},
            care_profile_state=care_profile_state,
        )
        db.add(row)
        next_version = 1
        meaningful_change = True
    else:
        previous_state = row.care_profile_state if isinstance(row.care_profile_state, dict) else {}
        meaningful_change = (
            previous_state.get("profile") != care_profile_state.get("profile")
            or previous_state.get("currentVersion") != care_profile_state.get("currentVersion")
            or previous_state.get("history") != care_profile_state.get("history")
            or previous_state.get("pendingConflicts") != care_profile_state.get("pendingConflicts")
        )
        row.care_profile_state = care_profile_state
        row.care_profile_version += 1
        if meaningful_change:
            row.revision_version += 1
        next_version = row.care_profile_version
    db.flush()
    if meaningful_change:
        db.add(CaregiverAdaptationRevision(
            id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
            version=row.revision_version,
            preference_version=row.version,
            care_profile_version=row.care_profile_version,
            snapshot={
                "preferences": row.preferences or {},
                "capacity_state": row.capacity_state or {},
                "care_profile_state": care_profile_state,
            },
            change_source="care_profile_update",
        ))
    db.commit()
    return {"version": next_version, "care_profile_version": row.care_profile_version, "preference_version": row.version, "revision_version": row.revision_version, "care_profile_state": care_profile_state}
