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
    person_id, caregiver_id = _scope(request, db, required_permission=required_permission)
    if db.get_bind().dialect.name == "postgresql":
        # Transaction-local identity is required by the forced PostgreSQL RLS
        # policies on adaptation profiles, events, and immutable revisions.
        db.execute(text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true)"
        ), {"person_id": str(person_id), "caregiver_id": str(caregiver_id)})
    return person_id, caregiver_id


def _adaptation_preference_version_at(db: Session, person_id: str, caregiver_id: str, instant: datetime) -> int:
    """Resolve the preference version active at an event/baseline timestamp."""
    history = db.query(CaregiverAdaptationRevision).filter(
        CaregiverAdaptationRevision.person_id == person_id,
        CaregiverAdaptationRevision.caregiver_id == caregiver_id,
        CaregiverAdaptationRevision.created_at <= instant,
    ).order_by(
        CaregiverAdaptationRevision.version.asc(),
        CaregiverAdaptationRevision.created_at.asc(),
        CaregiverAdaptationRevision.id.asc(),
    ).all()
    if history:
        latest = history[-1]
        if int(latest.preference_version or 0) > 0:
            return int(latest.preference_version)
        # Old append-only revisions predate separate version dimensions.
        # Reconstruct the preference counter without rewriting those rows.
        version = 1 if history[0].change_source in {"explicit_preference", "restore"} else 0
        for revision in history[1:]:
            if revision.change_source in {"explicit_preference", "restore"}:
                version += 1
        return version
    profile = db.query(CaregiverAdaptationProfile).filter_by(
        person_id=person_id, caregiver_id=caregiver_id,
    ).first()
    if profile is None:
        return 0
    created_at = profile.created_at
    if created_at is not None:
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        if instant < created_at:
            return 0
    if int(profile.version or 0) == 1:
        return 1
    raise HTTPException(
        status_code=422,
        detail="The adaptation version at this timestamp cannot be verified from saved revision history.",
    )


ALLOWED_PREFERENCE_KEYS = {
    "communication_style", "response_length", "interaction_density",
    "reminder_tolerance", "preferred_check_in", "accessibility_needs",
}
ALLOWED_EVENT_TYPES = {
    "capacity_check_in", "burden_source_reported", "support_changed",
    "responsibility_changed", "adaptation_feedback",
    "recovery_reported", "profile_corrected", "capacity_check_in_dismissed",
}
ALLOWED_SOURCES = {"caregiver_report"}


class BurdenReportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal[
        "night_supervision", "medication", "appointments", "administration",
        "family_coordination", "employment", "physical_care", "emotional_strain", "other",
    ]
    intensity: Literal["low", "moderate", "high"]


class AdaptationProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0)
    preferences: dict[str, Any] = Field(default_factory=dict, max_length=12)
    capacity_state: dict[str, Any] | None = None
    burden_report: BurdenReportInput | None = None


class AdaptationEventCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_type: str
    source: Literal["caregiver_report"] = "caregiver_report"
    event_data: dict[str, Any] = Field(default_factory=dict, max_length=12)
    occurred_at: datetime | None = None


class RespiteNonDeliveryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=3, max_length=2000)


class WorkflowDurationBaselineInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workflow: Literal["daily_care", "documents", "companion", "lcr", "appointments", "handoffs", "onboarding", "settings"]
    task_key: str = Field(min_length=2, max_length=64, pattern=r"^[a-z][a-z0-9_]{1,63}$")
    baseline_seconds: int = Field(ge=5, le=14400)
    baseline_method: Literal["caregiver_estimate", "timed_observation"]
    sample_count: int = Field(default=1, ge=1, le=10)


class ResponsibilityTimeEstimateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    estimated_minutes_per_occurrence: int | None = Field(default=None, ge=1, le=1440)
    estimated_occurrences_per_week: float | None = Field(default=None, ge=0, le=168)
    allocation_percent: float | None = Field(default=None, ge=0, le=100)
    supervision_hours_per_week: float | None = Field(default=None, ge=0, le=168)
    intensity_level: Literal["low", "moderate", "high", "very_high"] | None = None
    timezone: str = Field(min_length=1, max_length=64)
    effective_from: datetime | None = None

    @model_validator(mode="after")
    def validate_pair(self):
        if (self.estimated_minutes_per_occurrence is None) != (self.estimated_occurrences_per_week is None):
            raise ValueError("Duration and weekly frequency must be supplied together.")
        return self


class RespiteSupportRequestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    caregiver_profile_id: str = Field(min_length=1, max_length=128)
    support_scope: Literal[
        "night_supervision", "daily_care", "personal_care",
        "medication_support", "transport", "appointment_support", "other",
    ]
    planned_duration_hours: int = Field(ge=1, le=168)
    effective_time: datetime


class AppointmentCoverageProposalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    caregiver_profile_id: str = Field(min_length=1, max_length=128)
    coverage_role: Literal["attend", "transport", "preparation", "follow_up", "supervision"]
    timezone: str = Field(min_length=1, max_length=64)
    effective_from: datetime | None = None


class AppointmentCoverageResponseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["accepted", "declined"]
    timezone: str = Field(min_length=1, max_length=64)


class FamilyAvailabilityReportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    availability_status: Literal["available", "limited", "unavailable"]
    willingness_status: Literal["willing", "not_willing"]
    support_scope: Literal["general", "daily_care", "medication", "appointments", "documents", "supervision", "transport", "other"] = "general"
    expires_at: datetime


class RestoreAdaptationRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0)


class CareProfileStateUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0)
    care_profile_state: dict[str, Any]


def _validate_small_json(value: Any, *, depth: int = 0) -> None:
    if depth > 3:
        raise HTTPException(status_code=422, detail="Please keep this update short and simple.")
    if isinstance(value, dict):
        if len(value) > 12:
            raise HTTPException(status_code=422, detail="Too many details in one update.")
        for key, child in value.items():
            if not isinstance(key, str) or len(key) > 64:
                raise HTTPException(status_code=422, detail="An update field is not valid.")
            _validate_small_json(child, depth=depth + 1)
    elif isinstance(value, list):
        if len(value) > 12:
            raise HTTPException(status_code=422, detail="Too many details in one update.")
        for child in value:
            _validate_small_json(child, depth=depth + 1)
    elif isinstance(value, str) and len(value) > 240:
        raise HTTPException(status_code=422, detail="Please keep each detail under 240 characters.")
    elif value is not None and not isinstance(value, (str, int, float, bool)):
        raise HTTPException(status_code=422, detail="An update value is not supported.")


def _validate_care_profile_value(value: Any, *, depth: int = 0) -> None:
    if depth > 3:
        raise HTTPException(status_code=422, detail="The caregiver profile contains too many nested details.")
    if isinstance(value, dict):
        if len(value) > 12:
            raise HTTPException(status_code=422, detail="The caregiver profile contains too many details.")
        for key, child in value.items():
            if not isinstance(key, str) or len(key) > 64:
                raise HTTPException(status_code=422, detail="A caregiver profile field is not valid.")
            _validate_care_profile_value(child, depth=depth + 1)
    elif isinstance(value, list):
        if len(value) > 20:
            raise HTTPException(status_code=422, detail="A caregiver profile list is too long.")
        for child in value:
            _validate_care_profile_value(child, depth=depth + 1)
    elif isinstance(value, str) and len(value) > 240:
        raise HTTPException(status_code=422, detail="A caregiver profile detail is too long.")
    elif value is not None and not isinstance(value, (str, int, float, bool)):
        raise HTTPException(status_code=422, detail="A caregiver profile value is not supported.")


def _validate_preferences(value: dict[str, Any]) -> None:
    unknown = set(value) - ALLOWED_PREFERENCE_KEYS
    if unknown:
        raise HTTPException(status_code=422, detail="One or more preferences are not supported.")
    _validate_small_json(value)
    preference_values = {
        "communication_style": {"concise", "balanced", "detailed"},
        "response_length": {"short", "standard", "expanded"},
        "interaction_density": {"reduced", "standard", "expanded"},
        "reminder_tolerance": {"low", "standard"},
        "preferred_check_in": {"never", "weekly", "when_needed"},
        "accessibility_needs": {"large_text", "reduced_motion", "high_contrast", "screen_reader"},
    }
    for key, selected in value.items():
        if key == "accessibility_needs":
            if not isinstance(selected, list) or len(selected) > 4 or any(
                not isinstance(item, str) or item not in preference_values[key] for item in selected
            ):
                raise HTTPException(status_code=422, detail="One or more preferences are not supported.")
        elif key not in preference_values or isinstance(selected, (dict, list)) or selected not in preference_values[key]:
            raise HTTPException(status_code=422, detail="One or more preferences are not supported.")


def _validate_care_profile_state(value: dict[str, Any]) -> dict[str, Any]:
    required = {"userId", "currentVersion", "profile", "history", "pendingConflicts", "inferenceSignalCounts"}
    if set(value) != required:
        raise HTTPException(status_code=422, detail="The caregiver profile is not in a supported format.")
    if not isinstance(value["userId"], str) or len(value["userId"]) > 128:
        raise HTTPException(status_code=422, detail="The caregiver profile identity is not valid.")
    current_version = value["currentVersion"]
    if isinstance(current_version, bool) or not isinstance(current_version, int) or current_version < 1:
        raise HTTPException(status_code=422, detail="The caregiver profile version is not valid.")

    def validate_profile(profile: Any) -> None:
        if not isinstance(profile, dict) or set(profile) != {
            "roleInCareGraph", "careRelationships", "conditionSignals", "workloadIntensity", "timeSensitivity"
        }:
            raise HTTPException(status_code=422, detail="The caregiver profile details are not valid.")
        if not isinstance(profile["roleInCareGraph"], str) or profile["roleInCareGraph"] not in {"primary_caregiver", "secondary_caregiver", "shared_caregiver", "observer"}:
            raise HTTPException(status_code=422, detail="The caregiver role is not supported.")
        if not isinstance(profile["workloadIntensity"], str) or profile["workloadIntensity"] not in {"LOW", "MEDIUM", "HIGH"}:
            raise HTTPException(status_code=422, detail="The workload selection is not supported.")
        if not isinstance(profile["timeSensitivity"], str) or profile["timeSensitivity"] not in {"morning", "night", "unpredictable"}:
            raise HTTPException(status_code=422, detail="The time preference is not supported.")
        relationships = profile["careRelationships"]
        if not isinstance(relationships, dict) or set(relationships) != {"dependents", "sharedCareWith", "externalCaregivers"}:
            raise HTTPException(status_code=422, detail="The caregiver relationships are not valid.")
        for key, items in relationships.items():
            if not isinstance(items, list) or len(items) > 20 or any(
                not isinstance(item, str) or not item.strip() or len(item) > 120 for item in items
            ):
                raise HTTPException(status_code=422, detail="A caregiver relationship entry is not valid.")
        conditions = profile["conditionSignals"]
        if not isinstance(conditions, dict) or set(conditions) != {"medicationReminders", "mobilityAssistance"}:
            raise HTTPException(status_code=422, detail="The care support details are not valid.")
        if any(not isinstance(item, bool) for item in conditions.values()):
            raise HTTPException(status_code=422, detail="The care support details are not valid.")

    validate_profile(value["profile"])
    history = value["history"]
    if not isinstance(history, list) or not history or len(history) > 100:
        raise HTTPException(status_code=422, detail="The caregiver profile history is not valid.")
    for entry in history:
        if not isinstance(entry, dict) or set(entry) != {"version", "profile", "updatedAt", "updateMode", "confidence", "reason"}:
            raise HTTPException(status_code=422, detail="A caregiver profile history entry is not valid.")
        if isinstance(entry["version"], bool) or not isinstance(entry["version"], int) or entry["version"] < 1 or entry["version"] > current_version:
            raise HTTPException(status_code=422, detail="A caregiver profile history version is not valid.")
        validate_profile(entry["profile"])
        if not isinstance(entry["updatedAt"], str) or len(entry["updatedAt"]) > 64:
            raise HTTPException(status_code=422, detail="A caregiver profile history date is not valid.")
        if not isinstance(entry["updateMode"], str) or entry["updateMode"] not in {"USER_CONFIRMED", "INFERRED", "CONFLICT_RESOLUTION"}:
            raise HTTPException(status_code=422, detail="A caregiver profile update type is not supported.")
        confidence = entry["confidence"]
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
            raise HTTPException(status_code=422, detail="A caregiver profile confidence value is not valid.")
        if not isinstance(entry["reason"], str) or len(entry["reason"]) > 1000:
            raise HTTPException(status_code=422, detail="A caregiver profile history reason is not valid.")

    conflicts = value["pendingConflicts"]
    conflict_fields = {"roleInCareGraph", "careRelationships", "conditionSignals", "workloadIntensity", "timeSensitivity", "careRelationships.dependents"}
    if not isinstance(conflicts, list) or len(conflicts) > 100:
        raise HTTPException(status_code=422, detail="The caregiver profile conflicts are not valid.")
    for conflict in conflicts:
        if not isinstance(conflict, dict) or set(conflict) != {"field", "storedValue", "inferredValue", "detectedAt", "resolved"}:
            raise HTTPException(status_code=422, detail="A caregiver profile conflict is not valid.")
        if not isinstance(conflict["field"], str) or conflict["field"] not in conflict_fields or not isinstance(conflict["detectedAt"], str) or len(conflict["detectedAt"]) > 64 or not isinstance(conflict["resolved"], bool):
            raise HTTPException(status_code=422, detail="A caregiver profile conflict is not valid.")
        _validate_care_profile_value(conflict["storedValue"])
        _validate_care_profile_value(conflict["inferredValue"])

    counts = value["inferenceSignalCounts"]
    if not isinstance(counts, dict) or len(counts) > 100:
        raise HTTPException(status_code=422, detail="The caregiver profile signal history is not valid.")
    for key, count in counts.items():
        if not isinstance(key, str) or len(key) > 180 or isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= 1000:
            raise HTTPException(status_code=422, detail="A caregiver profile signal count is not valid.")

    normalized = dict(value)
    # Never persist a client-supplied user identifier. The authenticated
    # person/caregiver scope is the identity boundary for this state.
    normalized["userId"] = "__caregiver_scoped__"
    return normalized


def _validate_capacity_state(value: dict[str, Any]) -> None:
    allowed = {
        "available_time": {"very_limited", "limited", "some", "available", "unknown"},
        "physical_capacity": {"strained", "manageable", "unknown"},
        "sleep": {"severely_disrupted", "disrupted", "adequate", "unknown"},
    "emotional_exhaustion": {"none", "mild", "moderate", "high", "severe", "unknown"},
    "stress_overwhelm": {"manageable", "somewhat_overwhelmed", "overwhelmed", "unable_to_manage", "unknown"},
    "care_confidence": {"confident", "mostly_confident", "uncertain", "low", "unknown"},
    "condition_understanding": {"understands", "some_questions", "uncertain", "needs_explanation", "unknown"},
    "responsibility_difficulty": {"manageable", "difficult", "very_difficult", "unmanageable", "unknown"},
    "respite_need": {"not_needed", "would_help", "needed", "urgent", "unknown"},
        "support_available": {"none", "limited", "reliable", "unknown"},
        "work_conflict": {"yes", "no", "unknown"},
        "self_reported": {True},
    }
    unknown = set(value) - set(allowed)
    if unknown:
        raise HTTPException(status_code=422, detail="One or more capacity details are not supported.")
    for key, item in value.items():
        if isinstance(item, (dict, list)) or item not in allowed[key]:
            raise HTTPException(status_code=422, detail="Please choose one of the supported capacity options.")


EVENT_DATA_ALLOWED = {
    "capacity_check_in": {"capacity", "available_time", "sleep", "support_available", "emotional_exhaustion", "stress_overwhelm", "care_confidence", "condition_understanding", "responsibility_difficulty", "respite_need", "report_action", "target_event_id"},
    "burden_source_reported": {"source", "intensity"},
    "support_changed": {"change", "support_available"},
    "responsibility_changed": {"responsibility", "change"},
    "adaptation_feedback": {"usefulness", "reason_code", "effort_change", "workflow", "adaptation_version"},
    "recovery_reported": {"capacity", "reason_code"},
    "profile_corrected": {"field", "reason_code"},
    "capacity_check_in_dismissed": {"cooldown_days"},
}
EVENT_DATA_REQUIRED = {
    "capacity_check_in": {"capacity"},
    "burden_source_reported": {"source", "intensity"},
    "support_changed": {"change"},
    "responsibility_changed": {"responsibility", "change"},
    "adaptation_feedback": {"usefulness"},
    "recovery_reported": {"capacity"},
    "profile_corrected": {"field"},
    "capacity_check_in_dismissed": {"cooldown_days"},
}
EVENT_VALUE_ALLOWLIST = {
    "capacity": {"very_limited", "limited", "normal", "unknown"},
    "available_time": {"very_limited", "limited", "some", "available", "unknown"},
    "sleep": {"severely_disrupted", "disrupted", "adequate", "unknown"},
    "emotional_exhaustion": {"none", "mild", "moderate", "high", "severe", "unknown"},
    "stress_overwhelm": {"manageable", "somewhat_overwhelmed", "overwhelmed", "unable_to_manage", "unknown"},
    "care_confidence": {"confident", "mostly_confident", "uncertain", "low", "unknown"},
    "condition_understanding": {"understands", "some_questions", "uncertain", "needs_explanation", "unknown"},
    "responsibility_difficulty": {"manageable", "difficult", "very_difficult", "unmanageable", "unknown"},
    "respite_need": {"not_needed", "would_help", "needed", "urgent", "unknown"},
    "support_available": {"none", "limited", "reliable", "unknown"},
    "intensity": {"low", "moderate", "high", "unknown"},
    "report_action": {"correct", "withdraw"},
    "source": {"night_supervision", "medication", "appointments", "administration", "family_coordination", "employment", "physical_care", "emotional_strain", "other"},
    "change": {"increased", "decreased", "started", "stopped", "unchanged"},
    "responsibility": {"daily_care", "medication", "appointments", "documents", "supervision", "transport", "other"},
    "usefulness": {"helpful", "not_helpful", "uncertain"},
    "reason_code": {"too_many_steps", "too_many_questions", "wrong_priority", "less_relevant", "more_support_needed", "circumstances_improved", "other"},
    "field": {"capacity", "support", "responsibilities", "preferences"},
    "effort_change": {"much_less", "a_little_less", "about_the_same", "a_little_more", "much_more", "not_sure"},
    "workflow": {"daily_care", "documents", "companion", "lcr", "appointments", "handoffs", "onboarding", "settings"},
    "adaptation_version": set(range(0, 10001)),
    "cooldown_days": {7, 30},
}


def _validate_event_data(event_type: str, value: dict[str, Any]) -> None:
    allowed_keys = EVENT_DATA_ALLOWED[event_type]
    if not value or set(value) - allowed_keys or not EVENT_DATA_REQUIRED[event_type].issubset(value):
        raise HTTPException(status_code=422, detail="Please use the available choices for this update.")
    for key, item in value.items():
        if key == "target_event_id":
            try:
                uuid.UUID(str(item))
            except (TypeError, ValueError, AttributeError):
                raise HTTPException(status_code=422, detail="Please use the available choices for this update.")
            continue
        if (
            key not in EVENT_VALUE_ALLOWLIST
            or isinstance(item, (dict, list))
            or (key == "adaptation_version" and (isinstance(item, bool) or not isinstance(item, int)))
            or item not in EVENT_VALUE_ALLOWLIST[key]
        ):
            raise HTTPException(status_code=422, detail="Please use the available choices for this update.")


def _latest_appointment_coverage_events(
    db: Session, *, person_id: str, appointment_ids: list[str],
    now: datetime, caregiver_id: str | None = None, limit: int = 1000,
) -> tuple[list[CaregiverAppointmentCoverageEvent], bool]:
    """Return one latest effective coverage state per appointment/person/role."""
    if not appointment_ids:
        return [], False
    filters = [
        CaregiverAppointmentCoverageEvent.person_id == person_id,
        CaregiverAppointmentCoverageEvent.appointment_id.in_(appointment_ids),
        CaregiverAppointmentCoverageEvent.effective_from <= now,
    ]
    if caregiver_id is not None:
        filters.append(CaregiverAppointmentCoverageEvent.assigned_caregiver_id == caregiver_id)
    ranked = db.query(
        CaregiverAppointmentCoverageEvent.id.label("coverage_event_id"),
        func.row_number().over(
            partition_by=(
                CaregiverAppointmentCoverageEvent.appointment_id,
                CaregiverAppointmentCoverageEvent.assigned_caregiver_id,
                CaregiverAppointmentCoverageEvent.coverage_role,
            ),
            order_by=(
                CaregiverAppointmentCoverageEvent.effective_from.desc(),
                CaregiverAppointmentCoverageEvent.recorded_at.desc(),
                CaregiverAppointmentCoverageEvent.id.desc(),
            ),
        ).label("position"),
    ).filter(*filters).subquery()
    rows = db.query(CaregiverAppointmentCoverageEvent).join(
        ranked, CaregiverAppointmentCoverageEvent.id == ranked.c.coverage_event_id,
    ).filter(ranked.c.position == 1).order_by(
        CaregiverAppointmentCoverageEvent.effective_from.desc(),
        CaregiverAppointmentCoverageEvent.recorded_at.desc(),
        CaregiverAppointmentCoverageEvent.id.desc(),
    ).limit(limit + 1).all()
    return rows[:limit], len(rows) > limit


def _latest_responsibility_time_estimates(
    db: Session, *, person_id: str, caregiver_id: str,
    responsibility_ids: list[str], now: datetime,
) -> tuple[dict[str, CaregiverResponsibilityTimeEstimate], bool]:
    """Fetch one latest-effective estimate per responsibility without one noisy
    history consuming the bounded sample for every other responsibility.
    """
    if not responsibility_ids:
        return {}, False
    filters = (
        CaregiverResponsibilityTimeEstimate.person_id == person_id,
        CaregiverResponsibilityTimeEstimate.caregiver_id == caregiver_id,
        CaregiverResponsibilityTimeEstimate.responsibility_id.in_(responsibility_ids),
        CaregiverResponsibilityTimeEstimate.effective_from <= now,
    )
    total = db.query(func.count(CaregiverResponsibilityTimeEstimate.id)).filter(*filters).scalar() or 0
    ranked = db.query(
        CaregiverResponsibilityTimeEstimate.id.label("estimate_id"),
        func.row_number().over(
            partition_by=CaregiverResponsibilityTimeEstimate.responsibility_id,
            order_by=(
                CaregiverResponsibilityTimeEstimate.effective_from.desc(),
                CaregiverResponsibilityTimeEstimate.recorded_at.desc(),
                CaregiverResponsibilityTimeEstimate.id.desc(),
            ),
        ).label("position"),
    ).filter(*filters).subquery()
    latest_rows = db.query(CaregiverResponsibilityTimeEstimate).join(
        ranked, CaregiverResponsibilityTimeEstimate.id == ranked.c.estimate_id,
    ).filter(ranked.c.position == 1).limit(101).all()
    return {row.responsibility_id: row for row in latest_rows}, total > 500


def _capacity_event_data(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(value, dict) or value.get("self_reported") is not True:
        return None
    available_time = value.get("available_time")
    if available_time not in {"very_limited", "limited", "some", "available", "unknown"}:
        return None
    capacity = (
        "very_limited" if available_time == "very_limited"
        else "limited" if available_time == "limited"
        else "unknown" if available_time == "unknown"
        else "normal"
    )
    event_data: dict[str, Any] = {
        "capacity": capacity,
        "available_time": available_time,
    }
    sleep = value.get("sleep")
    support = value.get("support_available")
    if sleep in EVENT_VALUE_ALLOWLIST["sleep"]:
        event_data["sleep"] = sleep
    if support in EVENT_VALUE_ALLOWLIST["support_available"]:
        event_data["support_available"] = support
    return event_data


def _profile_json(row: CaregiverAdaptationProfile) -> dict:
    return {
        "version": row.version,
        "care_profile_version": row.care_profile_version,
        "revision_version": row.revision_version,
        "preferences": row.preferences or {},
        "capacity_state": row.capacity_state or {},
        "adaptation_state": row.adaptation_state or {},
        "care_profile_state": row.care_profile_state,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@router.get("/caregiver/adaptation")
def get_caregiver_adaptation(request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    row = db.query(CaregiverAdaptationProfile).filter_by(
        person_id=person_id, caregiver_id=caregiver_id
    ).first()
    if row is None:
        return {"version": 0, "care_profile_version": 0, "revision_version": 0, "preferences": {}, "capacity_state": {}, "adaptation_state": {}, "care_profile_state": None, "updated_at": None}
    return _profile_json(row)


@router.put("/caregiver/adaptation")
def update_caregiver_adaptation(payload: AdaptationProfileUpdate, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    _validate_preferences(payload.preferences)
    if payload.capacity_state is not None:
        _validate_small_json(payload.capacity_state)
        _validate_capacity_state(payload.capacity_state)
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope_key, 0))"), {"scope_key": f"{person_id}:{caregiver_id}"})
    row = db.query(CaregiverAdaptationProfile).filter_by(
        person_id=person_id, caregiver_id=caregiver_id
    ).with_for_update().first()
    previous_capacity_state = (
        dict(row.capacity_state or {}) if row is not None else {}
    )
    if row is None:
        if payload.expected_version != 0:
            raise HTTPException(status_code=409, detail="Your settings changed. Refresh and try again.")
        row = CaregiverAdaptationProfile(
            id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
            version=1, care_profile_version=0, revision_version=1,
            preferences=payload.preferences,
            capacity_state=payload.capacity_state or {}, adaptation_state={},
            care_profile_state=None,
        )
        db.add(row)
        db.flush()
        db.add(CaregiverAdaptationRevision(
            id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
            version=row.revision_version,
            preference_version=row.version,
            care_profile_version=row.care_profile_version,
            snapshot={"preferences": payload.preferences, "capacity_state": payload.capacity_state or {}, "care_profile_state": None},
            change_source="explicit_preference",
        ))
    else:
        if row.version != payload.expected_version:
            raise HTTPException(status_code=409, detail="Your settings changed. Refresh and try again.")
        row.preferences = payload.preferences
        if payload.capacity_state is not None:
            # Capacity values are caregiver-reported or explicitly reviewed; no
            # model-generated estimate is accepted through this settings endpoint.
            row.capacity_state = payload.capacity_state
        row.version += 1
        row.revision_version += 1
        db.add(CaregiverAdaptationRevision(
            id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
            version=row.revision_version,
            preference_version=row.version,
            care_profile_version=row.care_profile_version,
            snapshot={"preferences": row.preferences or {}, "capacity_state": row.capacity_state or {}, "care_profile_state": row.care_profile_state},
            change_source="explicit_preference",
        ))
    if payload.capacity_state is not None and payload.capacity_state != previous_capacity_state:
        capacity_event_data = _capacity_event_data(payload.capacity_state)
        if capacity_event_data is not None:
            previous_available_time = previous_capacity_state.get("available_time")
            previous_capacity = (
                "very_limited" if previous_available_time == "very_limited"
                else "limited" if previous_available_time == "limited"
                else "normal" if previous_available_time in {"some", "available"}
                else "unknown"
            )
            is_reported_recovery = (
                previous_capacity in {"very_limited", "limited"}
                and capacity_event_data.get("capacity") == "normal"
            )
            db.add(CaregiverAdaptationEvent(
                id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
                event_type="recovery_reported" if is_reported_recovery else "capacity_check_in",
                source="caregiver_report",
                event_data={"capacity": "normal"} if is_reported_recovery else capacity_event_data,
                occurred_at=datetime.now(timezone.utc),
            ))
    if payload.burden_report is not None:
        db.add(CaregiverAdaptationEvent(
            id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
            event_type="burden_source_reported", source="caregiver_report",
            event_data={
                "source": payload.burden_report.source,
                "intensity": payload.burden_report.intensity,
            },
            occurred_at=datetime.now(timezone.utc),
        ))
    db.commit()
    db.refresh(row)
    return _profile_json(row)


@router.post("/caregiver/adaptation/events", status_code=201)
def record_caregiver_adaptation_event(payload: AdaptationEventCreate, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    if payload.event_type not in ALLOWED_EVENT_TYPES or payload.source not in ALLOWED_SOURCES:
        raise HTTPException(status_code=422, detail="This update type is not supported.")
    _validate_small_json(payload.event_data)
    _validate_event_data(payload.event_type, payload.event_data)
    event_data = dict(payload.event_data)
    if payload.event_type == "capacity_check_in_dismissed":
        if db.get_bind().dialect.name == "postgresql":
            db.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:lock_key)::bigint)"),
                {"lock_key": f"capacity-check-in-dismissal:{person_id}:{caregiver_id}"},
            )
        now_for_dismissal = datetime.now(timezone.utc)
        recent_dismissals = db.query(CaregiverAdaptationEvent).filter(
            CaregiverAdaptationEvent.person_id == person_id,
            CaregiverAdaptationEvent.caregiver_id == caregiver_id,
            CaregiverAdaptationEvent.event_type == "capacity_check_in_dismissed",
            CaregiverAdaptationEvent.recorded_at >= now_for_dismissal - timedelta(days=90),
        ).count()
        # The server, not the browser, determines suppression duration.
        cooldown_days = 30 if recent_dismissals >= 2 else 7
        event_data = {
            "cooldown_until": (now_for_dismissal + timedelta(days=cooldown_days)).isoformat(),
            "dismissal_count_90d": recent_dismissals + 1,
        }
    action = payload.event_data.get("report_action")
    target_event_id = payload.event_data.get("target_event_id")
    if action is not None or target_event_id is not None:
        if payload.event_type != "capacity_check_in" or payload.source != "caregiver_report" or action not in {"correct", "withdraw"} or not target_event_id:
            raise HTTPException(status_code=422, detail="This report correction is not supported.")
        target = db.query(CaregiverAdaptationEvent).filter_by(
            id=str(target_event_id), person_id=person_id, caregiver_id=caregiver_id,
            event_type="capacity_check_in", source="caregiver_report",
        ).first()
        if target is None or (isinstance(target.event_data, dict) and target.event_data.get("report_action") == "withdraw"):
            raise HTTPException(status_code=404, detail="The report could not be found.")

        def _capacity_report_root(report):
            current = report
            seen_ids = set()
            for _ in range(250):
                if not isinstance(getattr(current, "event_data", None), dict):
                    break
                data = current.event_data
                if data.get("report_action") != "correct":
                    break
                parent_id = data.get("target_event_id")
                if not isinstance(parent_id, str) or parent_id in seen_ids:
                    break
                seen_ids.add(parent_id)
                parent = db.query(CaregiverAdaptationEvent).filter_by(
                    id=parent_id, person_id=person_id, caregiver_id=caregiver_id,
                    event_type="capacity_check_in", source="caregiver_report",
                ).first()
                if parent is None:
                    break
                current = parent
            else:
                raise HTTPException(status_code=409, detail="This report history is too deep to change safely.")
            return current

        root_target = _capacity_report_root(target)
        lifecycle_lock_key = f"caregiver-capacity-report:{person_id}:{caregiver_id}:{root_target.id}"
        if db.get_bind().dialect.name == "postgresql":
            # Serialize lifecycle writes across the entire correction chain.
            db.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:lock_key)::bigint)"),
                {"lock_key": lifecycle_lock_key},
            )
        # Re-read after taking the root lock so concurrent correction and
        # withdrawal requests observe the committed chain before proceeding.
        target = db.query(CaregiverAdaptationEvent).filter_by(
            id=str(target_event_id), person_id=person_id, caregiver_id=caregiver_id,
            event_type="capacity_check_in", source="caregiver_report",
        ).first()
        if target is None or (isinstance(target.event_data, dict) and target.event_data.get("report_action") == "withdraw"):
            raise HTTPException(status_code=404, detail="The report could not be found.")
        root_target = _capacity_report_root(target)
        root_withdrawal = db.query(CaregiverAdaptationEvent).filter(
            CaregiverAdaptationEvent.person_id == person_id,
            CaregiverAdaptationEvent.caregiver_id == caregiver_id,
            CaregiverAdaptationEvent.event_data["target_event_id"].as_string() == str(root_target.id),
        ).all()
        if any(
            isinstance(item.event_data, dict) and item.event_data.get("report_action") == "withdraw"
            for item in root_withdrawal
        ):
            raise HTTPException(status_code=409, detail="That report has already been withdrawn.")

        lifecycle_target_id = str(root_target.id) if action == "withdraw" else str(target.id)
        existing_marker = db.query(CaregiverAdaptationEvent).filter(
            CaregiverAdaptationEvent.person_id == person_id,
            CaregiverAdaptationEvent.caregiver_id == caregiver_id,
            CaregiverAdaptationEvent.event_data["target_event_id"].as_string() == lifecycle_target_id,
        ).first()
        if existing_marker is not None:
            marker_data = existing_marker.event_data if isinstance(existing_marker.event_data, dict) else {}
            if action == "correct" or marker_data.get("report_action") == "withdraw":
                raise HTTPException(status_code=409, detail="That report has already been corrected or withdrawn. Review the latest report instead.")
        if action == "withdraw" and set(payload.event_data) != {"capacity", "report_action", "target_event_id"}:
            raise HTTPException(status_code=422, detail="A withdrawal cannot include replacement answers.")
        if action == "correct" and not (set(payload.event_data) - {"capacity", "report_action", "target_event_id"}):
            raise HTTPException(status_code=422, detail="Add at least one corrected answer.")
    occurred_at = payload.occurred_at or datetime.now(timezone.utc)
    if occurred_at.tzinfo is None:
        raise HTTPException(status_code=422, detail="Please include the time zone for this date.")
    if occurred_at > datetime.now(timezone.utc) + timedelta(minutes=5):
        raise HTTPException(status_code=422, detail="An update cannot be dated in the future.")
    if action is not None:
        event_data["target_event_id"] = lifecycle_target_id
    event = CaregiverAdaptationEvent(
        id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
        event_type=payload.event_type, source=payload.source,
        event_data=event_data, occurred_at=occurred_at,
    )
    db.add(event)
    db.commit()
    return {"id": event.id, "event_type": event.event_type, "recorded_at": event.recorded_at.isoformat()}


@router.post("/caregiver/adaptation/appointments/{appointment_id}/coverage", status_code=201)
def propose_appointment_coverage(
    appointment_id: str, payload: AppointmentCoverageProposalInput,
    request: Request, db: Session = Depends(get_db),
):
    person_id, actor_id = _adaptation_scope(request, db, required_permission="manage_responsibilities")
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key)::bigint)"),
            {"lock_key": f"appointment-coverage:{person_id}:{appointment_id}:{payload.caregiver_profile_id}:{payload.coverage_role}"},
        )
    appointment = db.query(Appointment).filter(
        Appointment.id == appointment_id, Appointment.person_id == person_id,
    ).first()
    if appointment is None:
        raise HTTPException(status_code=404, detail="Appointment not found.")
    target = db.query(CaregiverProfile).filter(
        CaregiverProfile.id == payload.caregiver_profile_id,
        CaregiverProfile.person_id == person_id,
    ).first()
    if target is None or not target.session_caregiver_id:
        raise HTTPException(status_code=404, detail="The assigned caregiver identity was not found.")
    grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == target.session_caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).first()
    if grant is None:
        raise HTTPException(status_code=403, detail="The assigned caregiver is not authorized for this care record.")
    require_caregiver_permission(db, person_id, target.session_caregiver_id, "view_lcr")
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(payload.timezone)
    except Exception:
        raise HTTPException(status_code=422, detail="The time zone is not recognised.")
    if payload.effective_from is not None and payload.effective_from.tzinfo is None:
        raise HTTPException(status_code=422, detail="Include a time zone for the effective date.")
    now = datetime.now(timezone.utc)
    if payload.effective_from is not None and payload.effective_from > now + timedelta(minutes=5):
        raise HTTPException(status_code=422, detail="Record the coverage commitment when it is made; use the appointment date for the planned visit.")
    effective = payload.effective_from.astimezone(timezone.utc) if payload.effective_from else now
    latest = db.query(CaregiverAppointmentCoverageEvent).filter(
        CaregiverAppointmentCoverageEvent.person_id == person_id,
        CaregiverAppointmentCoverageEvent.appointment_id == appointment_id,
        CaregiverAppointmentCoverageEvent.assigned_caregiver_id == target.session_caregiver_id,
        CaregiverAppointmentCoverageEvent.coverage_role == payload.coverage_role,
    ).order_by(
        CaregiverAppointmentCoverageEvent.effective_from.desc(),
        CaregiverAppointmentCoverageEvent.recorded_at.desc(),
        CaregiverAppointmentCoverageEvent.id.desc(),
    ).first()
    if latest is not None and latest.event_action in {"proposed", "accepted"}:
        raise HTTPException(status_code=409, detail="This caregiver already has an active appointment coverage record for this role.")
    row = CaregiverAppointmentCoverageEvent(
        id=str(uuid.uuid4()), person_id=person_id, appointment_id=appointment_id,
        assigned_caregiver_id=target.session_caregiver_id, actor_caregiver_id=actor_id,
        event_action="proposed", coverage_role=payload.coverage_role,
        effective_from=effective, timezone=payload.timezone,
        provenance="explicit_care_team_assignment",
    )
    db.add(row)
    db.commit()
    return {"id": row.id, "appointment_id": appointment_id, "assigned_caregiver_id": target.session_caregiver_id, "coverage_role": row.coverage_role, "status": row.event_action}


@router.post("/caregiver/adaptation/appointments/{appointment_id}/coverage/{coverage_event_id}/respond", status_code=201)
def respond_to_appointment_coverage(
    appointment_id: str, coverage_event_id: str, payload: AppointmentCoverageResponseInput,
    request: Request, db: Session = Depends(get_db),
):
    person_id, actor_id = _adaptation_scope(request, db, required_permission="view_lcr")
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key)::bigint)"),
            {"lock_key": f"appointment-coverage:{person_id}:{appointment_id}:{actor_id}:{coverage_event_id}"},
        )
    source = db.query(CaregiverAppointmentCoverageEvent).filter(
        CaregiverAppointmentCoverageEvent.id == coverage_event_id,
        CaregiverAppointmentCoverageEvent.person_id == person_id,
        CaregiverAppointmentCoverageEvent.appointment_id == appointment_id,
        CaregiverAppointmentCoverageEvent.assigned_caregiver_id == actor_id,
    ).first()
    if source is None:
        raise HTTPException(status_code=404, detail="The appointment coverage request was not found for this caregiver.")
    latest = db.query(CaregiverAppointmentCoverageEvent).filter(
        CaregiverAppointmentCoverageEvent.person_id == person_id,
        CaregiverAppointmentCoverageEvent.appointment_id == appointment_id,
        CaregiverAppointmentCoverageEvent.assigned_caregiver_id == actor_id,
        CaregiverAppointmentCoverageEvent.coverage_role == source.coverage_role,
    ).order_by(
        CaregiverAppointmentCoverageEvent.effective_from.desc(),
        CaregiverAppointmentCoverageEvent.recorded_at.desc(),
        CaregiverAppointmentCoverageEvent.id.desc(),
    ).first()
    if latest is None or latest.id != source.id or source.event_action != "proposed":
        raise HTTPException(status_code=409, detail="This appointment coverage request is no longer awaiting your response.")
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(payload.timezone)
    except Exception:
        raise HTTPException(status_code=422, detail="The time zone is not recognised.")
    row = CaregiverAppointmentCoverageEvent(
        id=str(uuid.uuid4()), person_id=person_id, appointment_id=appointment_id,
        assigned_caregiver_id=actor_id, actor_caregiver_id=actor_id,
        event_action=payload.decision, coverage_role=source.coverage_role,
        effective_from=source.effective_from, timezone=payload.timezone,
        provenance="explicit_assigned_caregiver_response",
    )
    db.add(row)
    db.commit()
    return {"id": row.id, "appointment_id": appointment_id, "coverage_role": row.coverage_role, "status": row.event_action}


@router.post("/caregiver/adaptation/appointments/{appointment_id}/coverage/{coverage_event_id}/complete", status_code=201)
def complete_appointment_coverage(
    appointment_id: str, coverage_event_id: str, request: Request, db: Session = Depends(get_db),
):
    person_id, actor_id = _adaptation_scope(request, db, required_permission="view_lcr")
    appointment = db.query(Appointment).filter(
        Appointment.id == appointment_id,
        Appointment.person_id == person_id,
    ).first()
    if appointment is None:
        raise HTTPException(status_code=404, detail="The appointment was not found for this care recipient.")
    if str(appointment.status).lower() in {"cancelled", "canceled", "deleted"}:
        raise HTTPException(status_code=409, detail="Cancelled appointments cannot be marked as covered.")
    now = datetime.now(timezone.utc)
    if appointment.scheduled_at is not None and appointment.scheduled_at > now + timedelta(minutes=15):
        raise HTTPException(status_code=409, detail="This appointment has not reached its scheduled time. You cannot mark coverage complete early.")
    source = db.query(CaregiverAppointmentCoverageEvent).filter(
        CaregiverAppointmentCoverageEvent.id == coverage_event_id,
        CaregiverAppointmentCoverageEvent.person_id == person_id,
        CaregiverAppointmentCoverageEvent.appointment_id == appointment_id,
        CaregiverAppointmentCoverageEvent.assigned_caregiver_id == actor_id,
    ).first()
    if source is None:
        raise HTTPException(status_code=404, detail="The appointment coverage record was not found for this caregiver.")
    lock_key = f"appointment-coverage:{person_id}:{appointment_id}:{actor_id}:{source.coverage_role}"
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key)::bigint)"),
            {"lock_key": lock_key},
        )
    latest = db.query(CaregiverAppointmentCoverageEvent).filter(
        CaregiverAppointmentCoverageEvent.person_id == person_id,
        CaregiverAppointmentCoverageEvent.appointment_id == appointment_id,
        CaregiverAppointmentCoverageEvent.assigned_caregiver_id == actor_id,
        CaregiverAppointmentCoverageEvent.coverage_role == source.coverage_role,
    ).order_by(
        CaregiverAppointmentCoverageEvent.effective_from.desc(),
        CaregiverAppointmentCoverageEvent.recorded_at.desc(),
        CaregiverAppointmentCoverageEvent.id.desc(),
    ).first()
    if latest is None or latest.id != source.id or source.event_action != "accepted":
        raise HTTPException(status_code=409, detail="Only the current accepted coverage role can be marked complete.")
    row = CaregiverAppointmentCoverageEvent(
        id=str(uuid.uuid4()), person_id=person_id, appointment_id=appointment_id,
        assigned_caregiver_id=actor_id, actor_caregiver_id=actor_id,
        event_action="completed", coverage_role=source.coverage_role,
        effective_from=source.effective_from, timezone=source.timezone,
        provenance="explicit_assigned_caregiver_reported_completion",
    )
    db.add(row)
    db.commit()
    return {
        "id": row.id, "appointment_id": appointment_id,
        "coverage_role": row.coverage_role, "status": row.event_action,
        "completion_evidence_status": "caregiver_reported_not_independently_verified",
    }


@router.post("/caregiver/adaptation/appointments/{appointment_id}/coverage/{coverage_event_id}/withdraw", status_code=201)
def withdraw_appointment_coverage(
    appointment_id: str, coverage_event_id: str, request: Request, db: Session = Depends(get_db),
):
    person_id, actor_id = _adaptation_scope(request, db, required_permission="view_lcr")
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key)::bigint)"),
            {"lock_key": f"appointment-coverage:{person_id}:{appointment_id}:{actor_id}:{coverage_event_id}"},
        )
    source = db.query(CaregiverAppointmentCoverageEvent).filter(
        CaregiverAppointmentCoverageEvent.id == coverage_event_id,
        CaregiverAppointmentCoverageEvent.person_id == person_id,
        CaregiverAppointmentCoverageEvent.appointment_id == appointment_id,
        CaregiverAppointmentCoverageEvent.assigned_caregiver_id == actor_id,
    ).first()
    if source is None:
        raise HTTPException(status_code=404, detail="The appointment coverage record was not found for this caregiver.")
    latest = db.query(CaregiverAppointmentCoverageEvent).filter(
        CaregiverAppointmentCoverageEvent.person_id == person_id,
        CaregiverAppointmentCoverageEvent.appointment_id == appointment_id,
        CaregiverAppointmentCoverageEvent.assigned_caregiver_id == actor_id,
        CaregiverAppointmentCoverageEvent.coverage_role == source.coverage_role,
    ).order_by(
        CaregiverAppointmentCoverageEvent.effective_from.desc(),
        CaregiverAppointmentCoverageEvent.recorded_at.desc(),
        CaregiverAppointmentCoverageEvent.id.desc(),
    ).first()
    if latest is None or latest.id != source.id or source.event_action not in {"proposed", "accepted"}:
        raise HTTPException(status_code=409, detail="This appointment coverage record is no longer active.")
    row = CaregiverAppointmentCoverageEvent(
        id=str(uuid.uuid4()), person_id=person_id, appointment_id=appointment_id,
        assigned_caregiver_id=actor_id, actor_caregiver_id=actor_id,
        event_action="withdrawn", coverage_role=source.coverage_role,
        effective_from=source.effective_from, timezone=source.timezone,
        provenance="explicit_assigned_caregiver_withdrawal",
    )
    db.add(row)
    db.commit()
    return {"id": row.id, "appointment_id": appointment_id, "coverage_role": row.coverage_role, "status": row.event_action}


@router.post("/caregiver/adaptation/respite-requests", status_code=201)
def create_respite_support_request(
    payload: RespiteSupportRequestInput,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, actor_id = _adaptation_scope(request, db, required_permission="manage_handoffs")
    current_profile = db.query(CaregiverProfile).filter(
        CaregiverProfile.person_id == person_id,
        CaregiverProfile.session_caregiver_id == actor_id,
    ).first()
    if current_profile is None:
        raise HTTPException(status_code=403, detail="A caregiver profile is required to request respite support.")
    target = db.query(CaregiverProfile).filter(
        CaregiverProfile.id == payload.caregiver_profile_id,
        CaregiverProfile.person_id == person_id,
    ).first()
    if target is None or target.session_caregiver_id is None:
        raise HTTPException(status_code=404, detail="The selected caregiver is not available in this care team.")
    if target.id == current_profile.id or str(target.session_caregiver_id) == str(actor_id):
        raise HTTPException(status_code=422, detail="Respite support must be requested from another authorized caregiver.")
    target_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == target.session_caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).first()
    if (
        target_grant is None
        or not caregiver_has_permission(target_grant, "view_lcr")
        or not caregiver_has_permission(target_grant, "manage_handoffs")
    ):
        raise HTTPException(status_code=404, detail="The selected caregiver is not currently authorized to receive respite requests.")
    if payload.effective_time.tzinfo is None:
        raise HTTPException(status_code=422, detail="Include a time zone for the planned respite start.")
    now = datetime.now(timezone.utc)
    if payload.effective_time < now - timedelta(minutes=5):
        raise HTTPException(status_code=422, detail="A respite request cannot start in the past.")

    # Reserve the recipient's respite calendar while checking and inserting.
    # Pending requests are treated as tentative conflicts: accepting two overlapping
    # requests would overstate the recipient's actual availability.
    requested_start = payload.effective_time.astimezone(timezone.utc)
    requested_end = requested_start + timedelta(hours=payload.planned_duration_hours)
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key)::bigint)"),
            {"lock_key": f"caregiver-respite-calendar:{person_id}:{target.id}"},
        )
    candidate_rows = db.query(CaregiverHandoff).filter(
        CaregiverHandoff.person_id == person_id,
        CaregiverHandoff.handoff_kind == "respite",
        or_(
            CaregiverHandoff.from_caregiver_id == target.id,
            CaregiverHandoff.to_caregiver_id == target.id,
        ),
        CaregiverHandoff.effective_time.is_not(None),
        # Respite duration is capped at 168 hours, so older starts cannot
        # overlap this request and need not consume the bounded query window.
        CaregiverHandoff.effective_time > requested_start - timedelta(hours=168),
        CaregiverHandoff.effective_time < requested_end,
        CaregiverHandoff.acceptance_status.in_([
            HandoffAcceptanceStatus.UNCONFIRMED,
            HandoffAcceptanceStatus.ACCEPTED,
            HandoffAcceptanceStatus.EXECUTED,
        ]),
        CaregiverHandoff.is_completed.is_(False),
    ).order_by(CaregiverHandoff.effective_time.asc(), CaregiverHandoff.id.asc()).limit(251).all()
    if len(candidate_rows) > 250:
        raise HTTPException(
            status_code=409,
            detail="The selected caregiver's respite calendar has too much unresolved history to verify availability safely. Review existing requests before creating another.",
        )
    overlapping = []
    for existing in candidate_rows:
        existing_start = existing.effective_time
        if existing_start.tzinfo is None:
            # A naive persisted timestamp cannot be safely compared with an
            # offset-aware request; fail closed rather than assume UTC.
            raise HTTPException(
                status_code=409,
                detail="An existing respite request has an unresolved time zone. Resolve that record before scheduling overlapping support.",
            )
        existing_end = existing_start.astimezone(timezone.utc) + timedelta(
            hours=int(existing.planned_duration_hours or 0)
        )
        if existing_end > requested_start and existing_start.astimezone(timezone.utc) < requested_end:
            overlapping.append(existing)
    if overlapping:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "respite_availability_conflict",
                "message": "The selected caregiver already has a pending or accepted respite commitment during part of this time window.",
                "conflicting_request_ids": [item.id for item in overlapping[:10]],
                "conflicts_truncated": len(overlapping) > 10,
                "availability_verified": False,
            },
        )

    row = CaregiverHandoff(
        id=str(uuid.uuid4()),
        person_id=person_id,
        from_caregiver_id=current_profile.id,
        to_caregiver_id=target.id,
        responsibility_type="respite_support",
        handoff_kind="respite",
        support_scope=payload.support_scope,
        planned_duration_hours=payload.planned_duration_hours,
        scope=payload.support_scope,
        effective_time=payload.effective_time.astimezone(timezone.utc),
        context="Caregiver-requested temporary respite support. Acceptance is required before treating this as planned coverage.",
        provenance="caregiver_capacity_respite_request",
        acceptance_status=HandoffAcceptanceStatus.UNCONFIRMED,
        is_completed=False,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {
        "id": row.id,
        "handoff_kind": row.handoff_kind,
        "support_scope": row.support_scope,
        "planned_duration_hours": row.planned_duration_hours,
        "effective_time": row.effective_time.isoformat() if row.effective_time else None,
        "acceptance_status": row.acceptance_status.value,
        "is_completed": row.is_completed,
    }


@router.post("/caregiver/adaptation/respite-requests/{handoff_id}/not-delivered", status_code=201)
def report_respite_not_delivered(
    handoff_id: str,
    payload: RespiteNonDeliveryInput,
    request: Request,
    db: Session = Depends(get_db),
):
    """Record recipient-reported non-delivery; never convert it into completed care."""
    person_id, session_caregiver_id = _adaptation_scope(
        request, db, required_permission="manage_handoffs"
    )
    current_profile = db.query(CaregiverProfile).filter(
        CaregiverProfile.person_id == person_id,
        CaregiverProfile.session_caregiver_id == session_caregiver_id,
    ).first()
    if current_profile is None:
        raise HTTPException(status_code=404, detail="Caregiver profile not found")
    handoff = db.query(CaregiverHandoff).filter(
        CaregiverHandoff.id == handoff_id,
        CaregiverHandoff.person_id == person_id,
        CaregiverHandoff.handoff_kind == "respite",
        CaregiverHandoff.to_caregiver_id == current_profile.id,
    ).with_for_update().first()
    if handoff is None:
        raise HTTPException(status_code=404, detail="Respite request not found")
    if handoff.acceptance_status == HandoffAcceptanceStatus.FAILED:
        if handoff.failed_by_caregiver_id == current_profile.id and handoff.failure_reason == payload.reason.strip():
            return {
                "id": handoff.id,
                "acceptance_status": "failed",
                "outcome": "recipient_reported_not_delivered",
                "failed_at": handoff.failed_at.isoformat() if handoff.failed_at else None,
                "is_completed": False,
                "idempotent_replay": True,
            }
        raise HTTPException(status_code=409, detail="A non-delivery outcome has already been recorded.")
    if handoff.acceptance_status != HandoffAcceptanceStatus.ACCEPTED:
        raise HTTPException(status_code=409, detail="Only accepted respite support can be reported as not delivered.")
    if handoff.is_completed or handoff.acceptance_status == HandoffAcceptanceStatus.EXECUTED:
        raise HTTPException(status_code=409, detail="Completed respite support cannot be changed to non-delivery; submit a correction through the care record review process.")
    if handoff.effective_time is None or handoff.effective_time > datetime.now(timezone.utc):
        raise HTTPException(status_code=409, detail="Non-delivery can only be recorded after the planned support start.")
    now = datetime.now(timezone.utc)
    handoff.acceptance_status = HandoffAcceptanceStatus.FAILED
    handoff.failure_reason = payload.reason.strip()
    handoff.failed_by_caregiver_id = current_profile.id
    handoff.failed_at = now
    handoff.updated_by_caregiver_id = current_profile.id
    db.commit()
    return {
        "id": handoff.id,
        "acceptance_status": "failed",
        "outcome": "recipient_reported_not_delivered",
        "failure_reason": handoff.failure_reason,
        "failed_at": now.isoformat(),
        "is_completed": False,
        "epistemic_status": "recipient_reported",
        "idempotent_replay": False,
    }


@router.get("/caregiver/adaptation/appointment-coverage/coordination")
def get_appointment_coverage_coordination(request: Request, db: Session = Depends(get_db)):
    """Return upcoming appointments, explicit team coverage and authorized caregiver choices.

    Missing coverage remains an absence of a recorded assignment, not proof that
    nobody will attend. Pending requests never count as accepted coverage.
    """
    person_id, actor_id = _adaptation_scope(request, db, required_permission="view_lcr")
    now = datetime.now(timezone.utc)
    appointments = db.query(Appointment).filter(
        Appointment.person_id == person_id,
        Appointment.status.in_(["scheduled", "upcoming", "today", "rescheduled", "date_unknown"]),
        or_(
            Appointment.scheduled_at.is_(None),
            Appointment.scheduled_at.between(now, now + timedelta(days=90)),
        ),
    ).order_by(Appointment.scheduled_at.asc().nullslast(), Appointment.id.asc()).limit(101).all()
    appointments_truncated = len(appointments) > 100
    appointments = appointments[:100]
    appointment_ids = [row.id for row in appointments]

    grants = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).limit(101).all()
    grants_truncated = len(grants) > 100
    actor_grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == person_id,
        CaregiverAccessGrant.caregiver_id == actor_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).first()
    authorized_session_ids = {
        str(grant.caregiver_id)
        for grant in grants[:100]
        if caregiver_has_permission(grant, "view_lcr")
    }
    if actor_grant is not None and caregiver_has_permission(actor_grant, "view_lcr"):
        authorized_session_ids.add(str(actor_id))
    profiles = db.query(CaregiverProfile).filter(
        CaregiverProfile.person_id == person_id,
        CaregiverProfile.session_caregiver_id.in_(authorized_session_ids or ["__none__"]),
    ).order_by(CaregiverProfile.id.asc()).limit(51).all()
    profiles_truncated = len(profiles) > 50
    profiles = profiles[:50]
    profile_by_session = {str(row.session_caregiver_id): row for row in profiles}
    grant_by_session = {str(grant.caregiver_id): grant for grant in grants[:100]}
    if actor_grant is not None:
        grant_by_session[str(actor_id)] = actor_grant
    caregiver_options = []
    for row in profiles:
        member_grant = grant_by_session.get(str(row.session_caregiver_id))
        caregiver_options.append({
            "caregiver_profile_id": row.id,
            "label": (row.name or "Care team member")[:80],
            "relationship": (row.relationship or "not_recorded")[:60],
            "is_me": str(row.session_caregiver_id) == str(actor_id),
            "can_manage_responsibilities": bool(
                member_grant is not None and caregiver_has_permission(member_grant, "manage_responsibilities")
            ),
            "can_manage_handoffs": bool(
                member_grant is not None and caregiver_has_permission(member_grant, "manage_handoffs")
            ),
        })
    actor_can_manage_responsibilities = bool(
        actor_grant is not None
        and caregiver_has_permission(actor_grant, "manage_responsibilities")
    )

    coverage_rows, coverage_truncated = _latest_appointment_coverage_events(
        db, person_id=person_id, appointment_ids=appointment_ids,
        now=now, limit=2000,
    )
    latest = {
        (row.appointment_id, row.assigned_caregiver_id, row.coverage_role): row
        for row in coverage_rows
    }
    by_appointment = {}
    for row in latest.values():
        profile = profile_by_session.get(str(row.assigned_caregiver_id))
        if profile is None:
            # A revoked or no-longer-authorized caregiver is not offered as a
            # current replacement. Preserve the fact that a record exists.
            label = "Former or unavailable care-team member"
            profile_id = None
        else:
            label = (profile.name or "Care team member")[:80]
            profile_id = profile.id
        by_appointment.setdefault(row.appointment_id, []).append({
            "coverage_event_id": row.id,
            "caregiver_profile_id": profile_id,
            "caregiver_label": label,
            "is_mine": str(row.assigned_caregiver_id) == str(actor_id),
            "coverage_role": row.coverage_role,
            "status": row.event_action,
            "effective_from": row.effective_from.isoformat(),
            "timezone": row.timezone,
            "recorded_at": row.recorded_at.isoformat() if row.recorded_at else None,
        })

    current_profile = profile_by_session.get(str(actor_id))
    respite_rows = []
    if current_profile is not None:
        respite_rows = db.query(CaregiverHandoff).filter(
            CaregiverHandoff.person_id == person_id,
            CaregiverHandoff.handoff_kind == "respite",
            or_(
                CaregiverHandoff.from_caregiver_id == current_profile.id,
                CaregiverHandoff.to_caregiver_id == current_profile.id,
            ),
        ).order_by(CaregiverHandoff.timestamp.desc(), CaregiverHandoff.id.desc()).limit(51).all()
    respite_truncated = len(respite_rows) > 50
    respite_rows = respite_rows[:50]
    profile_by_id = {row.id: row for row in profiles}
    respite_requests = []
    for handoff in respite_rows:
        sender = profile_by_id.get(handoff.from_caregiver_id)
        recipient = profile_by_id.get(handoff.to_caregiver_id)
        status = getattr(handoff.acceptance_status, "value", handoff.acceptance_status)
        is_expired = bool(
            not handoff.is_completed
            and status in {"unconfirmed", "accepted"}
            and handoff.effective_time is not None
            and handoff.planned_duration_hours is not None
            and handoff.effective_time + timedelta(hours=handoff.planned_duration_hours) < now
        )
        respite_requests.append({
            "id": handoff.id,
            "direction": "incoming" if handoff.to_caregiver_id == current_profile.id else "outgoing",
            "from_label": (sender.name if sender and sender.name else "Care-team member")[:80],
            "to_label": (recipient.name if recipient and recipient.name else "Care-team member")[:80],
            "support_scope": handoff.support_scope,
            "planned_duration_hours": handoff.planned_duration_hours,
            "effective_time": handoff.effective_time.isoformat() if handoff.effective_time else None,
            "status": status,
            "is_completed": bool(handoff.is_completed),
            "is_expired": is_expired,
            "outcome": (
                "recipient_reported_not_delivered"
                if status == "failed" and handoff.failed_at is not None
                else "caregiver_reported_completed"
                if handoff.is_completed
                else "not_yet_reported"
            ),
            "failure_reason": handoff.failure_reason if handoff.failed_at is not None else None,
            "failed_at": handoff.failed_at.isoformat() if handoff.failed_at else None,
            "failed_by_current_caregiver": bool(
                handoff.failed_by_caregiver_id == current_profile.id
            ),
            "can_respond": handoff.to_caregiver_id == current_profile.id and status == "unconfirmed" and not is_expired,
            "can_complete": (
                handoff.to_caregiver_id == current_profile.id
                and status == "accepted"
                and not handoff.is_completed
                and (handoff.effective_time is None or handoff.effective_time <= now + timedelta(minutes=5))
            ),
        })
    items = []
    for appointment in appointments:
        records = by_appointment.get(appointment.id, [])
        statuses = {row["status"] for row in records}
        if not records:
            coverage_status = "no_explicit_coverage_record"
        elif "completed" in statuses:
            coverage_status = "some_coverage_completed"
        elif "accepted" in statuses:
            coverage_status = "some_coverage_accepted"
        elif "proposed" in statuses:
            coverage_status = "awaiting_confirmation"
        elif "declined" in statuses:
            coverage_status = "coverage_declined"
        elif "withdrawn" in statuses:
            coverage_status = "coverage_withdrawn"
        else:
            coverage_status = "coverage_status_unknown"
        items.append({
            "appointment_id": appointment.id,
            "title": (appointment.title or "Appointment")[:160],
            "scheduled_at": appointment.scheduled_at.isoformat() if appointment.scheduled_at else None,
            "scheduled_at_timezone": appointment.scheduled_at_timezone,
            "status": appointment.status,
            "date_unknown": appointment.scheduled_at is None,
            "coverage_status": coverage_status,
            "coverage_records": records,
        })
    return {
        "items": items,
        "caregiver_options": caregiver_options,
        "can_manage_responsibilities": actor_can_manage_responsibilities,
        "can_manage_handoffs": bool(actor_grant is not None and caregiver_has_permission(actor_grant, "manage_handoffs")),
        "respite_requests": respite_requests,
        "partial": bool(appointments_truncated or grants_truncated or profiles_truncated or coverage_truncated or respite_truncated),
        "as_of": now.isoformat(),
        "window_days": 90,
        "interpretation": (
            "No explicit coverage record means coverage has not been recorded here; it does not prove no one will attend. "
            "Accepted coverage means a caregiver accepted a specific role, not that the appointment was attended or the task completed. "
            "Pending, declined, withdrawn and unknown-time records remain distinct. Caregiver availability alone is not appointment coverage."
        ),
    }


@router.get("/caregiver/adaptation/appointment-coverage")
def list_appointment_coverage(request: Request, db: Session = Depends(get_db)):
    person_id, actor_id = _adaptation_scope(request, db, required_permission="view_lcr")
    now = datetime.now(timezone.utc)
    appointments = db.query(Appointment).filter(
        Appointment.person_id == person_id,
        Appointment.status.in_(["scheduled", "upcoming", "today", "rescheduled", "date_unknown"]),
        or_(
            Appointment.scheduled_at.is_(None),
            Appointment.scheduled_at.between(now, now + timedelta(days=90)),
        ),
    ).order_by(Appointment.scheduled_at.asc().nullslast(), Appointment.id.asc()).limit(101).all()
    partial = len(appointments) > 100
    appointments = appointments[:100]
    appointment_ids = [item.id for item in appointments]
    rows, coverage_truncated = _latest_appointment_coverage_events(
        db, person_id=person_id, appointment_ids=appointment_ids,
        now=now, caregiver_id=actor_id, limit=500,
    )
    partial = partial or coverage_truncated
    latest = {(row.appointment_id, row.coverage_role): row for row in rows}
    appointment_map = {item.id: item for item in appointments}
    items = []
    for row in latest.values():
        appointment = appointment_map.get(row.appointment_id)
        if appointment is None:
            continue
        items.append({
            "id": row.id, "appointment_id": row.appointment_id,
            "appointment_title": appointment.title,
            "scheduled_at": appointment.scheduled_at.isoformat() if appointment.scheduled_at else None,
            "coverage_role": row.coverage_role, "status": row.event_action,
            "effective_from": row.effective_from.isoformat(),
            "recorded_at": row.recorded_at.isoformat() if row.recorded_at else None,
            "timezone": row.timezone,
        })
    return {
        "items": items, "partial": partial, "as_of": now.isoformat(),
        "interpretation": "Only explicit appointment coverage assignments and caregiver responses are shown. Appointment creators are not treated as attendees or owners. A pending or declined request is not confirmed coverage.",
    }


@router.get("/caregiver/adaptation/responsibility-time-estimates")
def list_responsibility_time_estimates(request: Request, db: Session = Depends(get_db)):
    """Return this caregiver's active responsibilities with latest effective time reports."""
    person_id, session_caregiver_id = _adaptation_scope(
        request, db, required_permission="view_lcr",
    )
    profile = db.query(CaregiverProfile).filter_by(
        person_id=person_id, session_caregiver_id=session_caregiver_id,
    ).first()
    if profile is None:
        return {"items": [], "partial": False, "as_of": datetime.now(timezone.utc).isoformat()}
    now = datetime.now(timezone.utc)
    responsibilities = db.query(CaregiverResponsibility).filter(
        CaregiverResponsibility.person_id == person_id,
        or_(
            CaregiverResponsibility.caregiver_id == profile.id,
            and_(
                CaregiverResponsibility.is_joint.is_(True),
                CaregiverResponsibility.joint_with_caregiver_id == profile.id,
            ),
        ),
        CaregiverResponsibility.status.in_([
            ResponsibilityStatus.ACTIVE, ResponsibilityStatus.JOINT,
            ResponsibilityStatus.TEMPORARY,
        ]),
        CaregiverResponsibility.effective_start <= now,
        or_(CaregiverResponsibility.effective_end.is_(None), CaregiverResponsibility.effective_end > now),
    ).order_by(CaregiverResponsibility.effective_start.desc(), CaregiverResponsibility.id.desc()).limit(101).all()
    partial = len(responsibilities) > 100
    responsibilities = responsibilities[:100]
    ids = [row.id for row in responsibilities]
    latest, estimate_history_truncated = _latest_responsibility_time_estimates(
        db, person_id=person_id, caregiver_id=session_caregiver_id,
        responsibility_ids=ids, now=now,
    )
    partial = partial or estimate_history_truncated
    items = []
    for responsibility in responsibilities:
        estimate = latest.get(responsibility.id)
        acceptance = getattr(responsibility.acceptance_status, "value", responsibility.acceptance_status)
        estimate_is_stale = bool(
            estimate is not None
            and estimate.report_action != "withdraw"
            and estimate.effective_from < now - timedelta(days=RESPONSIBILITY_TIME_ESTIMATE_MAX_AGE_DAYS)
        )
        allocation_percent = (
            float(estimate.allocation_percent)
            if estimate is not None and estimate.report_action != "withdraw" and estimate.allocation_percent is not None
            else None if responsibility.is_joint else 100.0
        )
        items.append({
            "responsibility_id": responsibility.id,
            "responsibility_type": responsibility.responsibility_type,
            "scope": responsibility.scope,
            "acceptance_status": acceptance,
            "is_joint": bool(responsibility.is_joint),
            "joint_allocation": "not_applicable" if not responsibility.is_joint else "stale" if estimate_is_stale else "reported" if allocation_percent is not None and estimate is not None and estimate.report_action != "withdraw" else "not_reported",
            "schedule_pattern": responsibility.schedule_pattern,
            "estimate": None if estimate is None or estimate.report_action == "withdraw" else {
                "id": estimate.id,
                "estimated_minutes_per_occurrence": estimate.estimated_minutes_per_occurrence,
                "estimated_occurrences_per_week": float(estimate.estimated_occurrences_per_week) if estimate.estimated_occurrences_per_week is not None else None,
                "estimated_weekly_minutes": (
                    estimate.estimated_minutes_per_occurrence * float(estimate.estimated_occurrences_per_week)
                    if estimate.estimated_minutes_per_occurrence is not None and estimate.estimated_occurrences_per_week is not None else None
                ),
                "allocation_percent": allocation_percent,
                "allocated_weekly_minutes": (
                    estimate.estimated_minutes_per_occurrence * float(estimate.estimated_occurrences_per_week) * allocation_percent / 100
                    if estimate.estimated_minutes_per_occurrence is not None and estimate.estimated_occurrences_per_week is not None and allocation_percent is not None else None
                ),
                "supervision_hours_per_week": float(estimate.supervision_hours_per_week) if estimate.supervision_hours_per_week is not None else None,
                "intensity_level": estimate.intensity_level,
                "timezone": estimate.timezone,
                "effective_from": estimate.effective_from.isoformat(),
                "recorded_at": estimate.recorded_at.isoformat() if estimate.recorded_at else None,
                "provenance": estimate.provenance,
            },
            "estimate_status": "withdrawn" if estimate is not None and estimate.report_action == "withdraw" else "stale" if estimate_is_stale else "reported" if estimate is not None else "not_reported",
        })
    return {
        "items": items,
        "partial": partial,
        "as_of": now.isoformat(),
        "interpretation": (
            "All durations are voluntary caregiver estimates. Task minutes and supervision hours are separate "
            "because overlap is unknown. Joint responsibility time is not divided unless an explicit allocation "
            "is reported. Estimates older than the 45-day freshness window are marked stale and excluded from current totals. "
            "Unconfirmed and inferred assignments are shown but are not represented as accepted."
        ),
    }


@router.post("/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates", status_code=201)
def report_responsibility_time_estimate(
    responsibility_id: str, payload: ResponsibilityTimeEstimateInput,
    request: Request, db: Session = Depends(get_db),
):
    person_id, session_caregiver_id = _adaptation_scope(
        request, db, required_permission="manage_responsibilities",
    )
    profile = db.query(CaregiverProfile).filter_by(
        person_id=person_id, session_caregiver_id=session_caregiver_id,
    ).first()
    if profile is None:
        raise HTTPException(status_code=404, detail="Caregiver profile not found.")
    responsibility = db.query(CaregiverResponsibility).filter(
        CaregiverResponsibility.id == responsibility_id,
        CaregiverResponsibility.person_id == person_id,
        or_(
            CaregiverResponsibility.caregiver_id == profile.id,
            and_(
                CaregiverResponsibility.is_joint.is_(True),
                CaregiverResponsibility.joint_with_caregiver_id == profile.id,
            ),
        ),
    ).first()
    if responsibility is None:
        raise HTTPException(status_code=404, detail="The responsibility was not found for this caregiver.")
    now = datetime.now(timezone.utc)
    responsibility_status = getattr(responsibility.status, "value", responsibility.status)
    if responsibility_status not in {
        ResponsibilityStatus.ACTIVE.value,
        ResponsibilityStatus.JOINT.value,
        ResponsibilityStatus.TEMPORARY.value,
    }:
        raise HTTPException(status_code=409, detail="Only a current responsibility can receive a time estimate.")
    if responsibility.effective_start > now or (
        responsibility.effective_end is not None and responsibility.effective_end <= now
    ):
        raise HTTPException(status_code=409, detail="This responsibility is not currently effective.")
    if payload.effective_from is not None and payload.effective_from.tzinfo is None:
        raise HTTPException(status_code=422, detail="Include a time zone for the effective date.")
    if payload.effective_from is not None and payload.effective_from.astimezone(timezone.utc) < responsibility.effective_start:
        raise HTTPException(status_code=422, detail="The estimate cannot start before this responsibility began.")
    if payload.effective_from is not None and payload.effective_from > datetime.now(timezone.utc) + timedelta(minutes=5):
        raise HTTPException(status_code=422, detail="A workload estimate cannot be dated in the future.")
    if (
        payload.estimated_minutes_per_occurrence is None
        and payload.supervision_hours_per_week is None
        and payload.intensity_level is None
    ):
        raise HTTPException(
            status_code=422,
            detail="Provide task duration and frequency, supervision hours, or a reported intensity level.",
        )
    if responsibility.is_joint and payload.estimated_minutes_per_occurrence is not None and payload.allocation_percent is None:
        raise HTTPException(
            status_code=422,
            detail="For a joint responsibility, report the share of task time you personally cover.",
        )
    if not responsibility.is_joint and payload.allocation_percent is not None:
        raise HTTPException(status_code=422, detail="A time split is only needed for a shared responsibility.")
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(payload.timezone)
    except Exception:
        raise HTTPException(status_code=422, detail="The time zone is not recognised.")
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key)::bigint)"),
            {"lock_key": f"caregiver-time-estimate:{person_id}:{session_caregiver_id}:{responsibility.id}"},
        )
    row = CaregiverResponsibilityTimeEstimate(
        id=str(uuid.uuid4()), person_id=person_id, caregiver_id=session_caregiver_id,
        responsibility_id=responsibility.id, report_action="report",
        estimated_minutes_per_occurrence=payload.estimated_minutes_per_occurrence,
        estimated_occurrences_per_week=payload.estimated_occurrences_per_week,
        allocation_percent=(payload.allocation_percent if responsibility.is_joint else 100.0)
            if payload.estimated_minutes_per_occurrence is not None else None,
        supervision_hours_per_week=payload.supervision_hours_per_week,
        intensity_level=payload.intensity_level,
        timezone=payload.timezone,
        effective_from=(payload.effective_from.astimezone(timezone.utc) if payload.effective_from else datetime.now(timezone.utc)),
        provenance="explicit_caregiver_report",
    )
    db.add(row)
    db.commit()
    return {
        "id": row.id, "responsibility_id": row.responsibility_id,
        "estimated_minutes_per_occurrence": row.estimated_minutes_per_occurrence,
        "estimated_occurrences_per_week": float(row.estimated_occurrences_per_week) if row.estimated_occurrences_per_week is not None else None,
        "estimated_weekly_minutes": (
            row.estimated_minutes_per_occurrence * float(row.estimated_occurrences_per_week)
            if row.estimated_minutes_per_occurrence is not None and row.estimated_occurrences_per_week is not None else None
        ),
        "allocation_percent": float(row.allocation_percent) if row.allocation_percent is not None else None,
        "allocated_weekly_minutes": (
            row.estimated_minutes_per_occurrence * float(row.estimated_occurrences_per_week) * float(row.allocation_percent) / 100
            if row.estimated_minutes_per_occurrence is not None and row.estimated_occurrences_per_week is not None and row.allocation_percent is not None else None
        ),
        "supervision_hours_per_week": float(row.supervision_hours_per_week) if row.supervision_hours_per_week is not None else None,
        "intensity_level": row.intensity_level,
        "timezone": row.timezone, "effective_from": row.effective_from.isoformat(),
        "recorded_at": row.recorded_at.isoformat() if row.recorded_at else None,
        "provenance": row.provenance,
        "interpretation": "Caregiver-reported estimates, not observed duration. Intensity is a qualitative self-report, not a clinical severity rating or numeric multiplier. Supervision hours are reported separately and are not added to task minutes because overlap is unknown.",
    }


@router.post("/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates/withdraw", status_code=201)
def withdraw_responsibility_time_estimate(
    responsibility_id: str, request: Request, db: Session = Depends(get_db),
):
    person_id, session_caregiver_id = _adaptation_scope(
        request, db, required_permission="manage_responsibilities",
    )
    profile = db.query(CaregiverProfile).filter_by(
        person_id=person_id, session_caregiver_id=session_caregiver_id,
    ).first()
    if profile is None:
        raise HTTPException(status_code=404, detail="Caregiver profile not found.")
    responsibility = db.query(CaregiverResponsibility).filter(
        CaregiverResponsibility.id == responsibility_id,
        CaregiverResponsibility.person_id == person_id,
        or_(
            CaregiverResponsibility.caregiver_id == profile.id,
            and_(
                CaregiverResponsibility.is_joint.is_(True),
                CaregiverResponsibility.joint_with_caregiver_id == profile.id,
            ),
        ),
    ).first()
    if responsibility is None:
        raise HTTPException(status_code=404, detail="The responsibility was not found for this caregiver.")
    now = datetime.now(timezone.utc)
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key)::bigint)"),
            {"lock_key": f"caregiver-time-estimate:{person_id}:{session_caregiver_id}:{responsibility.id}"},
        )
    latest = db.query(CaregiverResponsibilityTimeEstimate).filter(
        CaregiverResponsibilityTimeEstimate.person_id == person_id,
        CaregiverResponsibilityTimeEstimate.caregiver_id == session_caregiver_id,
        CaregiverResponsibilityTimeEstimate.responsibility_id == responsibility.id,
        CaregiverResponsibilityTimeEstimate.effective_from <= now,
    ).order_by(
        CaregiverResponsibilityTimeEstimate.effective_from.desc(),
        CaregiverResponsibilityTimeEstimate.recorded_at.desc(),
        CaregiverResponsibilityTimeEstimate.id.desc(),
    ).first()
    if latest is None or latest.report_action == "withdraw":
        raise HTTPException(status_code=409, detail="There is no active time estimate to withdraw.")
    row = CaregiverResponsibilityTimeEstimate(
        id=str(uuid.uuid4()), person_id=person_id, caregiver_id=session_caregiver_id,
        responsibility_id=responsibility.id, report_action="withdraw",
        timezone=profile.timezone or "UTC", effective_from=now,
        provenance="explicit_caregiver_withdrawal",
    )
    db.add(row)
    db.commit()
    return {"id": row.id, "responsibility_id": responsibility.id, "report_action": "withdraw"}


@router.get("/caregiver/adaptation/capacity-intelligence")
def get_caregiver_capacity_intelligence(request: Request, db: Session = Depends(get_db)):
    """Assess only this authenticated caregiver's voluntary, recent capacity reports."""
    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=45)
    rows = db.query(CaregiverAdaptationEvent).filter(
        CaregiverAdaptationEvent.person_id == person_id,
        CaregiverAdaptationEvent.caregiver_id == caregiver_id,
        CaregiverAdaptationEvent.event_type == "capacity_check_in",
        CaregiverAdaptationEvent.recorded_at >= since,
    ).order_by(
        CaregiverAdaptationEvent.occurred_at.desc(),
        CaregiverAdaptationEvent.recorded_at.desc(),
    ).limit(251).all()
    truncated = len(rows) > 250
    # Keep the newest bounded window, then restore chronological order for
    # deterministic correction chains and longitudinal persistence checks.
    selected_rows = list(reversed(rows[:250]))
    assessment = build_caregiver_capacity_assessment(
        selected_rows, now=now, sample_truncated=truncated,
    )
    # Keep private wellbeing evidence caregiver-scoped. Only attach the same
    # aggregate coordination facts already available through the care-team
    # endpoint; never expose another caregiver's private wellbeing reports.
    family = get_family_capacity_summary(request, db)
    caregiver_profile = db.query(CaregiverProfile).filter_by(
        person_id=person_id, session_caregiver_id=caregiver_id,
    ).first()
    handoff_counts = {
        "in_scope": 0, "accepted_outgoing": 0, "accepted_incoming": 0,
        "pending_outgoing": 0, "pending_incoming": 0,
        "rejected_or_failed": 0, "history_truncated": False,
    }
    respite_support = {
        "in_scope": 0, "outgoing_pending": 0, "outgoing_accepted": 0,
        "outgoing_completed_reported": 0, "incoming_pending": 0,
        "incoming_accepted": 0, "incoming_completed_reported": 0,
        "declined": 0, "expired_uncompleted": 0, "history_truncated": False,
        "interpretation": "Respite requests are separate from responsibility transfers. Acceptance is planned support, not delivered care; completion is caregiver-reported and not independently verified. These counts do not automatically reduce workload totals.",
    }
    # Count this caregiver's current responsibility assignments separately
    # from family-wide totals. Assignment counts are not time estimates.
    responsibility_load = {
        "in_scope": 0, "explicitly_accepted": 0, "unconfirmed": 0,
        "inferred_not_accepted": 0, "unknown_acceptance": 0,
        "joint_assignments": 0, "history_truncated": False,
        "estimated_responsibilities": 0, "unquantified_responsibilities": 0,
        "task_time_unquantified_responsibilities": 0,
        "supervision_unquantified_responsibilities": 0,
        "known_task_weekly_minutes": 0.0, "known_supervision_hours_weekly": 0.0,
        "estimate_history_truncated": False,
        "time_demand": "not_quantified",
        "time_demand_reason": (
            "Only explicit, current caregiver duration/frequency and supervision reports are aggregated. "
            "Free-text schedule patterns are not parsed into hours; missing time and intensity remain unknown."
        ),
    }
    open_coverage_gap_count = 0
    responsibility_rows = []
    handoff_rows = []
    responsibility_gap_rows = []
    assigned_open_loops = []
    responsibility_rows_truncated = False
    handoffs_truncated = False
    gaps_truncated = False
    open_loops_truncated = False
    appointment_coverage = {
        "in_scope": 0, "accepted": 0, "pending": 0, "declined": 0,
        "completed": 0, "withdrawn": 0, "appointments_with_unknown_time": 0,
        "history_truncated": False,
        "interpretation": (
            "Only explicit appointment coverage assignments and caregiver responses count. "
            "Appointment creators are not treated as attendees or owners. Pending requests are not accepted coverage."
        ),
    }
    if caregiver_profile is not None:
        responsibility_rows = db.query(CaregiverResponsibility).filter(
            CaregiverResponsibility.person_id == person_id,
            or_(
                CaregiverResponsibility.caregiver_id == caregiver_profile.id,
                and_(
                    CaregiverResponsibility.is_joint.is_(True),
                    CaregiverResponsibility.joint_with_caregiver_id == caregiver_profile.id,
                ),
            ),
            CaregiverResponsibility.status.in_([
                ResponsibilityStatus.ACTIVE,
                ResponsibilityStatus.JOINT,
                ResponsibilityStatus.TEMPORARY,
            ]),
            CaregiverResponsibility.effective_start <= now,
            or_(
                CaregiverResponsibility.effective_end.is_(None),
                CaregiverResponsibility.effective_end > now,
            ),
        ).order_by(
            CaregiverResponsibility.effective_start.desc(),
            CaregiverResponsibility.id.desc(),
        ).limit(101).all()
        responsibility_rows_truncated = len(responsibility_rows) > 100
        responsibility_load["history_truncated"] = responsibility_rows_truncated
        for responsibility in responsibility_rows[:100]:
            responsibility_load["in_scope"] += 1
            acceptance = getattr(
                responsibility.acceptance_status, "value",
                responsibility.acceptance_status,
            )
            if acceptance == ResponsibilityAcceptanceStatus.EXPLICIT.value:
                responsibility_load["explicitly_accepted"] += 1
            elif acceptance == ResponsibilityAcceptanceStatus.INFERRED.value:
                responsibility_load["inferred_not_accepted"] += 1
            elif acceptance == ResponsibilityAcceptanceStatus.UNCONFIRMED.value:
                responsibility_load["unconfirmed"] += 1
            else:
                responsibility_load["unknown_acceptance"] += 1
            if responsibility.is_joint:
                responsibility_load["joint_assignments"] += 1
        active_responsibility_ids = {row.id for row in responsibility_rows[:100]}
        latest_estimates, estimate_history_truncated = _latest_responsibility_time_estimates(
            db, person_id=person_id, caregiver_id=caregiver_id,
            responsibility_ids=list(active_responsibility_ids), now=now,
        )
        responsibility_load["estimate_history_truncated"] = estimate_history_truncated
        known_task_minutes = 0.0
        known_supervision_hours = 0.0
        estimated_count = 0
        task_time_estimated = 0
        supervision_estimated = 0
        task_time_unquantified = 0
        supervision_unquantified = 0
        stale_time_estimates = 0
        intensity_responsibility_counts = {level: 0 for level in ("low", "moderate", "high", "very_high")}
        intensity_weekly_minutes = {level: 0.0 for level in ("low", "moderate", "high", "very_high")}
        for responsibility_id in active_responsibility_ids:
            estimate = latest_estimates.get(responsibility_id)
            if estimate is None or estimate.report_action == "withdraw":
                task_time_unquantified += 1
                supervision_unquantified += 1
                continue
            if estimate.effective_from < now - timedelta(days=RESPONSIBILITY_TIME_ESTIMATE_MAX_AGE_DAYS):
                stale_time_estimates += 1
                task_time_unquantified += 1
                supervision_unquantified += 1
                continue
            estimated_count += 1
            if estimate.estimated_minutes_per_occurrence is not None and estimate.estimated_occurrences_per_week is not None:
                responsibility = next((row for row in responsibility_rows[:100] if row.id == responsibility_id), None)
                if responsibility is not None and responsibility.is_joint and estimate.allocation_percent is None:
                    task_time_unquantified += 1
                else:
                    allocation = float(estimate.allocation_percent) if estimate.allocation_percent is not None else 100.0
                    known_task_minutes += (
                        estimate.estimated_minutes_per_occurrence
                        * float(estimate.estimated_occurrences_per_week)
                        * allocation / 100
                    )
                    task_time_estimated += 1
            else:
                task_time_unquantified += 1
            if estimate.supervision_hours_per_week is not None:
                known_supervision_hours += float(estimate.supervision_hours_per_week)
                supervision_estimated += 1
            else:
                supervision_unquantified += 1
            if estimate.intensity_level in intensity_responsibility_counts:
                level = estimate.intensity_level
                intensity_responsibility_counts[level] += 1
                if estimate.estimated_minutes_per_occurrence is not None and estimate.estimated_occurrences_per_week is not None:
                    responsibility = next((row for row in responsibility_rows[:100] if row.id == responsibility_id), None)
                    if responsibility is not None and responsibility.is_joint and estimate.allocation_percent is None:
                        pass
                    else:
                        allocation = float(estimate.allocation_percent) if estimate.allocation_percent is not None else 100.0
                        intensity_weekly_minutes[level] += (
                            estimate.estimated_minutes_per_occurrence
                            * float(estimate.estimated_occurrences_per_week)
                            * allocation / 100
                        )
        responsibility_load.update({
            "estimated_responsibilities": estimated_count,
            "task_time_estimated_responsibilities": task_time_estimated,
            "supervision_estimated_responsibilities": supervision_estimated,
            "unquantified_responsibilities": task_time_unquantified,
            "task_time_unquantified_responsibilities": task_time_unquantified,
            "supervision_unquantified_responsibilities": supervision_unquantified,
            "stale_time_estimates": stale_time_estimates,
            "known_task_weekly_minutes": round(known_task_minutes, 2) if task_time_estimated else None,
            "known_supervision_hours_weekly": round(known_supervision_hours, 2) if supervision_estimated else None,
            "reported_intensity_responsibilities": sum(intensity_responsibility_counts.values()),
            "reported_intensity_by_level": intensity_responsibility_counts,
            "reported_intensity_weekly_task_minutes_by_level": {
                level: round(minutes, 2) for level, minutes in intensity_weekly_minutes.items()
            },
            "intensity_interpretation": "Qualitative caregiver self-report only. Levels are not clinical ratings or numeric weights; task minutes remain unweighted and are grouped by reported level.",
            "estimate_history_truncated": responsibility_load["estimate_history_truncated"],
            "time_demand": "caregiver_reported_partial_estimate" if estimated_count else "not_quantified",
            "time_demand_reason": (
                "These are caregiver-entered estimates, not observed durations. "
                "Supervision hours are reported separately and are not added to task minutes. "
                "Overlapping tasks and joint-care allocation are not inferred. Estimates older than the 45-day freshness window are excluded."
            ),
        })
        handoff_rows = db.query(CaregiverHandoff).filter(
            CaregiverHandoff.person_id == person_id,
            CaregiverHandoff.handoff_kind == "responsibility",
            or_(
                CaregiverHandoff.from_caregiver_id == caregiver_profile.id,
                CaregiverHandoff.to_caregiver_id == caregiver_profile.id,
            ),
            CaregiverHandoff.timestamp >= now - timedelta(days=90),
        ).order_by(CaregiverHandoff.timestamp.desc(), CaregiverHandoff.id.desc()).limit(51).all()
        handoff_counts["history_truncated"] = len(handoff_rows) > 50
        handoff_rows = handoff_rows[:50]
        handoff_counts["in_scope"] = len(handoff_rows)
        for handoff in handoff_rows:
            status = getattr(handoff.acceptance_status, "value", handoff.acceptance_status)
            outgoing = str(handoff.from_caregiver_id) == str(caregiver_profile.id)
            incoming = str(handoff.to_caregiver_id) == str(caregiver_profile.id)
            if status in {"accepted", "executed"} and outgoing:
                handoff_counts["accepted_outgoing"] += 1
            if status in {"accepted", "executed"} and incoming:
                handoff_counts["accepted_incoming"] += 1
            if status == "unconfirmed" and outgoing:
                handoff_counts["pending_outgoing"] += 1
            if status == "unconfirmed" and incoming:
                handoff_counts["pending_incoming"] += 1
            if status in {"rejected", "failed"}:
                handoff_counts["rejected_or_failed"] += 1
        respite_rows = db.query(CaregiverHandoff).filter(
            CaregiverHandoff.person_id == person_id,
            CaregiverHandoff.handoff_kind == "respite",
            or_(
                CaregiverHandoff.from_caregiver_id == caregiver_profile.id,
                CaregiverHandoff.to_caregiver_id == caregiver_profile.id,
            ),
            CaregiverHandoff.timestamp >= now - timedelta(days=90),
        ).order_by(CaregiverHandoff.timestamp.desc(), CaregiverHandoff.id.desc()).limit(51).all()
        respite_support["history_truncated"] = len(respite_rows) > 50
        respite_rows = respite_rows[:50]
        respite_support["in_scope"] = len(respite_rows)
        for respite in respite_rows:
            status = getattr(respite.acceptance_status, "value", respite.acceptance_status)
            outgoing = str(respite.from_caregiver_id) == str(caregiver_profile.id)
            incoming = str(respite.to_caregiver_id) == str(caregiver_profile.id)
            expired = bool(
                not respite.is_completed
                and status in {"unconfirmed", "accepted"}
                and respite.effective_time is not None
                and respite.planned_duration_hours is not None
                and respite.effective_time + timedelta(hours=respite.planned_duration_hours) < now
            )
            if expired:
                respite_support["expired_uncompleted"] += 1
            elif status == "unconfirmed" and outgoing:
                respite_support["outgoing_pending"] += 1
            elif status == "unconfirmed" and incoming:
                respite_support["incoming_pending"] += 1
            elif status == "accepted" and outgoing:
                respite_support["outgoing_accepted"] += 1
            elif status == "accepted" and incoming:
                respite_support["incoming_accepted"] += 1
            if status in {"rejected", "failed"}:
                respite_support["declined"] += 1
            if respite.is_completed and outgoing:
                respite_support["outgoing_completed_reported"] += 1
            if respite.is_completed and incoming:
                respite_support["incoming_completed_reported"] += 1
        gap_query = db.query(ResponsibilityGap).filter(
            ResponsibilityGap.person_id == person_id,
            ResponsibilityGap.status.in_([CoverageGapStatus.OPEN, CoverageGapStatus.PARTIALLY_COVERED]),
        )
        open_coverage_gap_count = gap_query.count()
        responsibility_gap_rows = gap_query.order_by(
            ResponsibilityGap.detected_at.desc(), ResponsibilityGap.id.desc(),
        ).limit(101).all()
        gaps_truncated = len(responsibility_gap_rows) > 100
        responsibility_gap_rows = responsibility_gap_rows[:100]
        assigned_loop_rows = db.query(OpenLoopRecord).filter(
            OpenLoopRecord.person_id == person_id,
            OpenLoopRecord.status.in_(OPEN_STATES),
            or_(
                OpenLoopRecord.assigned_caregiver_id == caregiver_id,
                and_(
                    OpenLoopRecord.assigned_caregiver_id.is_(None),
                    OpenLoopRecord.caregiver_id == caregiver_id,
                ),
            ),
        ).order_by(
            OpenLoopRecord.deadline_at.is_(None).asc(),
            OpenLoopRecord.deadline_at.asc(),
            OpenLoopRecord.updated_at.desc(),
        ).limit(101).all()
        open_loops_truncated = len(assigned_loop_rows) > 100
        assigned_open_loops = assigned_loop_rows[:100]
        upcoming_appointments = db.query(Appointment).filter(
            Appointment.person_id == person_id,
            Appointment.status.in_(["scheduled", "upcoming", "today", "rescheduled", "date_unknown"]),
            or_(
                Appointment.scheduled_at.is_(None),
                Appointment.scheduled_at.between(now, now + timedelta(days=90)),
            ),
        ).order_by(Appointment.scheduled_at.asc().nullslast(), Appointment.id.asc()).limit(101).all()
        appointment_coverage["history_truncated"] = len(upcoming_appointments) > 100
        upcoming_appointments = upcoming_appointments[:100]
        appointment_ids = [item.id for item in upcoming_appointments]
        appointment_coverage_rows, coverage_history_truncated = _latest_appointment_coverage_events(
            db, person_id=person_id, appointment_ids=appointment_ids,
            now=now, caregiver_id=caregiver_id, limit=500,
        )
        appointment_coverage["history_truncated"] = (
            appointment_coverage["history_truncated"] or coverage_history_truncated
        )
        latest_appointment_coverage = {
            (coverage.appointment_id, coverage.coverage_role): coverage
            for coverage in appointment_coverage_rows
        }
        unknown_time_appointment_ids = set()
        for coverage in latest_appointment_coverage.values():
            appointment_coverage["in_scope"] += 1
            action = coverage.event_action
            if action == "proposed":
                appointment_coverage["pending"] += 1
            elif action in {"accepted", "declined", "completed", "withdrawn"}:
                appointment_coverage[action] += 1
            appointment = next((item for item in upcoming_appointments if item.id == coverage.appointment_id), None)
            if appointment is not None and appointment.scheduled_at is None:
                unknown_time_appointment_ids.add(appointment.id)
        appointment_coverage["appointments_with_unknown_time"] = len(unknown_time_appointment_ids)
    assessment["care_demand_reconciliation"] = _caregiver_demand_reconciliation(
        assessment,
        responsibility_rows[:100],
        assigned_open_loops,
        responsibilities_truncated=responsibility_rows_truncated,
        open_loops_truncated=open_loops_truncated,
        handoff_records=handoff_rows[:50],
        responsibility_gaps=responsibility_gap_rows,
        handoffs_truncated=handoffs_truncated,
        gaps_truncated=gaps_truncated,
        caregiver_profile_id=str(caregiver_profile.id) if caregiver_profile is not None else None,
        appointment_coverage_summary=appointment_coverage,
        respite_support_summary=respite_support,
        now=now,
    )
    assessment["care_coordination"] = {
        "responsibilities": dict(family.get("responsibilities") or {}),
        "authenticated_caregiver_responsibilities": responsibility_load,
        "availability": dict(family.get("availability") or {}),
        "willingness": dict(family.get("willingness") or {}),
        "handoffs": handoff_counts,
        "respite_support": respite_support,
        "open_or_partially_covered_responsibility_gaps": open_coverage_gap_count,
        "appointment_coverage": appointment_coverage,
        "responsibility_data_truncated": bool(family.get("responsibilities_truncated")),
        "availability_data_truncated": bool(family.get("availability_reports_truncated")),
        "interpretation": (
            "Only explicitly accepted responsibilities count as accepted. "
            "Only accepted or executed handoffs count as accepted handoff coverage; pending handoffs are not coverage. "
            "A handoff completion marker is not proof that the underlying care task was performed. "
            "Unassigned, pending, ambiguous, or conflicting responsibilities remain unresolved. "
            "A family member's availability report is not proof that respite or replacement coverage is arranged."
        ),
    }
    return assessment


@router.get("/caregiver/adaptation/events")
def list_caregiver_adaptation_events(
    request: Request, limit: int = 50, before: datetime | None = None,
    event_type: str | None = None,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    limit = max(1, min(limit, 250))
    query = db.query(CaregiverAdaptationEvent).filter_by(
        person_id=person_id, caregiver_id=caregiver_id
    )
    if event_type is not None:
        if event_type not in ALLOWED_EVENT_TYPES:
            raise HTTPException(status_code=422, detail="This update type is not supported.")
        query = query.filter(CaregiverAdaptationEvent.event_type == event_type)
    if before is not None:
        if before.tzinfo is None:
            raise HTTPException(status_code=422, detail="Please include the time zone for this date.")
        query = query.filter(CaregiverAdaptationEvent.recorded_at < before)
    rows = query.order_by(CaregiverAdaptationEvent.recorded_at.desc()).limit(limit).all()
    return {"items": [{
        "id": item.id, "event_type": item.event_type, "source": item.source,
        "event_data": item.event_data, "occurred_at": item.occurred_at.isoformat(),
        "recorded_at": item.recorded_at.isoformat(),
    } for item in rows]}


@router.post("/caregiver/adaptation/family-availability", status_code=201)
def confirm_family_availability(
    payload: FamilyAvailabilityReportInput, request: Request, db: Session = Depends(get_db),
):
    """Record the authenticated caregiver's own explicit, time-bounded report.

    A report is shared with authorized members of this care record. It is not a
    responsibility assignment and does not mean a task has been accepted.
    """
    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    now = datetime.now(timezone.utc)
    if payload.expires_at.tzinfo is None:
        raise HTTPException(status_code=422, detail="Please include the time zone for the expiry date.")
    expires_at = payload.expires_at.astimezone(timezone.utc)
    if expires_at <= now or expires_at > now + timedelta(days=90):
        raise HTTPException(status_code=422, detail="Availability confirmation must expire within the next 90 days.")
    row = CaregiverAvailabilityReport(
        id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
        availability_status=payload.availability_status,
        willingness_status=payload.willingness_status,
        support_scope=payload.support_scope, report_status="confirmed",
        effective_from=now, expires_at=expires_at, reported_at=now,
    )
    db.add(row)
    db.commit()
    return {
        "id": row.id, "availability_status": row.availability_status,
        "willingness_status": row.willingness_status, "support_scope": row.support_scope,
        "report_status": row.report_status, "effective_from": row.effective_from.isoformat(),
        "expires_at": row.expires_at.isoformat(), "reported_at": row.reported_at.isoformat(),
    }


@router.post("/caregiver/adaptation/family-availability/withdraw", status_code=201)
def withdraw_family_availability(request: Request, db: Session = Depends(get_db)):
    """Append a withdrawal for every currently reported support scope."""
    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    now = datetime.now(timezone.utc)
    supported_scopes = (
        "general", "daily_care", "medication", "appointments",
        "documents", "supervision", "transport", "other",
    )
    scopes = []
    for scope in supported_scopes:
        latest = db.query(CaregiverAvailabilityReport).filter_by(
            person_id=person_id, caregiver_id=caregiver_id, support_scope=scope,
        ).order_by(
            CaregiverAvailabilityReport.reported_at.desc(),
            CaregiverAvailabilityReport.id.desc(),
        ).first()
        if latest is not None and latest.report_status == "confirmed" and latest.effective_from <= now and latest.expires_at > now:
            scopes.append(scope)
    scopes = scopes or ["general"]
    withdrawals = []
    for scope in scopes:
        row = CaregiverAvailabilityReport(
            id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
            availability_status="unknown", willingness_status="unknown",
            support_scope=scope, report_status="withdrawn",
            effective_from=now, expires_at=now, reported_at=now,
        )
        db.add(row)
        withdrawals.append(row)
    db.commit()
    return {
        "withdrawn_count": len(withdrawals),
        "withdrawn_scopes": scopes,
        "withdrawn_at": now.isoformat(),
    }


@router.get("/caregiver/adaptation/family-availability")
def list_family_availability(request: Request, db: Session = Depends(get_db)):
    """Show latest explicit team reports; expired and withdrawn reports are not current."""
    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    now = datetime.now(timezone.utc)
    rows = db.query(CaregiverAvailabilityReport).filter(
        CaregiverAvailabilityReport.person_id == person_id,
    ).order_by(
        CaregiverAvailabilityReport.reported_at.desc(),
        CaregiverAvailabilityReport.id.desc(),
    ).limit(501).all()
    truncated = len(rows) > 500
    latest = {}
    for row in rows[:500]:
        key = (str(row.caregiver_id), row.support_scope)
        latest.setdefault(key, row)
    current = []
    for row in latest.values():
        active = (
            row.report_status == "confirmed"
            and row.effective_from <= now
            and row.expires_at > now
        )
        profile = db.query(CaregiverProfile).filter_by(
            person_id=person_id, session_caregiver_id=row.caregiver_id,
        ).first()
        identity = db.query(Caregiver).filter_by(
            id=row.caregiver_id, person_id=person_id,
        ).first()
        current.append({
            "caregiver_id": row.caregiver_id,
            "is_mine": str(row.caregiver_id) == str(caregiver_id),
            "caregiver_label": profile.name if profile is not None else (identity.name if identity is not None else "Caregiver"),
            "availability_status": row.availability_status if active else "unknown",
            "willingness_status": row.willingness_status if active else "unknown",
            "support_scope": row.support_scope,
            "report_status": row.report_status if active else ("withdrawn" if row.report_status == "withdrawn" else "expired"),
            "confirmed_at": row.reported_at.isoformat(),
            "expires_at": row.expires_at.isoformat(),
            "is_current": active,
        })
    return {"items": current, "sample_truncated": truncated, "as_of": now.isoformat()}


@router.get("/caregiver/adaptation/family-capacity")
def get_family_capacity_summary(request: Request, db: Session = Depends(get_db)):
    """Summarize care-team profiles and explicitly accepted responsibilities.

    Availability remains unknown until it has reliable caregiver-reported
    provenance. Membership in a care team is not evidence of willingness.
    Inferred and unconfirmed assignments stay separate.
    """
    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    now = datetime.now(timezone.utc)
    profiles = db.query(CaregiverProfile).filter(
        CaregiverProfile.person_id == person_id
    ).order_by(CaregiverProfile.id.asc()).limit(51).all()
    profiles_truncated = len(profiles) > 50
    profiles = profiles[:50]
    caregiver_identities = db.query(Caregiver.id).filter(
        Caregiver.person_id == person_id,
    ).order_by(Caregiver.id.asc()).limit(51).all()
    identities_truncated = len(caregiver_identities) > 50
    identity_ids = {str(row[0]) for row in caregiver_identities[:50]}
    identity_ids.add(str(caregiver_id))
    profile_session_ids = {
        str(profile.session_caregiver_id) for profile in profiles
        if profile.session_caregiver_id
    }
    caregiver_count = len(profiles) + len(identity_ids - profile_session_ids)
    responsibilities = db.query(CaregiverResponsibility).filter(
        CaregiverResponsibility.person_id == person_id,
        CaregiverResponsibility.effective_start <= now,
        or_(
            CaregiverResponsibility.effective_end.is_(None),
            CaregiverResponsibility.effective_end > now,
        ),
    ).order_by(CaregiverResponsibility.id.asc()).limit(501).all()
    responsibilities_truncated = len(responsibilities) > 500
    responsibilities = responsibilities[:500]

    reports = db.query(CaregiverAvailabilityReport).filter(
        CaregiverAvailabilityReport.person_id == person_id,
    ).order_by(
        CaregiverAvailabilityReport.reported_at.desc(),
        CaregiverAvailabilityReport.id.desc(),
    ).limit(501).all()
    availability_truncated = len(reports) > 500
    latest_reports = {}
    for report in reports[:500]:
        latest_reports.setdefault((str(report.caregiver_id), report.support_scope), report)
    availability = {"available": 0, "limited": 0, "unavailable": 0, "unknown": caregiver_count}
    willingness = {"willing": 0, "not_willing": 0, "unknown": caregiver_count}
    confirmed_reports = []
    for report in latest_reports.values():
        if report.report_status != "confirmed" or report.effective_from > now or report.expires_at <= now:
            continue
        if report.support_scope == "general" and str(report.caregiver_id) in identity_ids:
            availability[report.availability_status] += 1
            availability["unknown"] = max(0, availability["unknown"] - 1)
            willingness[report.willingness_status] += 1
            willingness["unknown"] = max(0, willingness["unknown"] - 1)
        confirmed_reports.append({
            "caregiver_id": report.caregiver_id,
            "availability_status": report.availability_status,
            "willingness_status": report.willingness_status,
            "support_scope": report.support_scope,
            "confirmed_at": report.reported_at.isoformat(),
            "expires_at": report.expires_at.isoformat(),
        })

    accepted = 0
    pending = 0
    unassigned = 0
    gaps = 0
    rejected = 0
    ambiguous_or_conflicting = 0
    distribution: dict[str, int] = {}
    for item in responsibilities:
        status = getattr(item.status, "value", item.status)
        acceptance = getattr(item.acceptance_status, "value", item.acceptance_status)
        if status == "gap":
            gaps += 1
        elif status in {"ambiguous", "conflicting"}:
            ambiguous_or_conflicting += 1
        elif status == "unassigned":
            unassigned += 1
        elif status in {"active", "joint", "temporary"} and acceptance == "explicit":
            accepted += 1
            distribution[item.responsibility_type] = distribution.get(item.responsibility_type, 0) + 1
        elif status in {"active", "joint", "temporary"} and acceptance in {"inferred", "unconfirmed", "unknown"}:
            pending += 1
        elif status in {"active", "joint", "temporary"} and acceptance == "rejected":
            rejected += 1

    return {
        "caregiver_count": caregiver_count,
        "caregiver_list_truncated": profiles_truncated or identities_truncated,
        "caregiver_identities_truncated": identities_truncated,
        "responsibilities_truncated": responsibilities_truncated,
        "availability_reports_truncated": availability_truncated,
        "availability_reports": confirmed_reports,
        "availability": availability,
        "willingness": willingness,
        "responsibilities": {
            "explicitly_accepted": accepted,
            "pending_confirmation": pending,
            "unassigned": unassigned,
            "identified_gaps": gaps,
            "rejected": rejected,
            "ambiguous_or_conflicting": ambiguous_or_conflicting,
            "by_type": distribution,
        },
        "interpretation": "Availability and willingness come only from each caregiver’s explicit, time-bounded report. Expired, withdrawn, or absent reports remain unknown. A willingness report is not acceptance of a specific responsibility; only explicitly accepted responsibilities count as accepted.",
    }


@router.get("/caregiver/adaptation/revisions")
def list_caregiver_adaptation_revisions(
    request: Request, limit: int = 20, db: Session = Depends(get_db),
):
    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    limit = max(1, min(limit, 50))
    rows = db.query(CaregiverAdaptationRevision).filter_by(
        person_id=person_id, caregiver_id=caregiver_id,
    ).order_by(CaregiverAdaptationRevision.version.desc()).limit(limit).all()
    return {"items": [{
        "version": item.version,
        "preference_version": item.preference_version,
        "care_profile_version": item.care_profile_version,
        "snapshot": item.snapshot,
        "change_source": item.change_source,
        "created_at": item.created_at.isoformat(),
    } for item in rows]}


@router.post("/caregiver/adaptation/duration-baselines", status_code=201)
def record_workflow_duration_baseline(
    payload: WorkflowDurationBaselineInput, request: Request, db: Session = Depends(get_db),
):
    """Append a caregiver's consented pre-adaptation task-duration baseline."""
    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    consent = db.query(ConsentRecord).filter_by(person_id=person_id, caregiver_id=caregiver_id).first()
    if not (
        consent is not None and consent.revoked_at is None
        and consent.data_improvement_consent is True
        and consent.medical_disclaimer_acknowledged is True
        and consent.privacy_model_acknowledged is True
        and consent.multi_caregiver_acknowledged is True
        and consent.no_advertising_acknowledged is True
    ):
        raise HTTPException(status_code=403, detail="Duration measurement requires optional improvement consent.")
    recorded_at = datetime.now(timezone.utc)
    # Duration comparisons are stratified by the explicit preference version
    # captured on workflow events, not the aggregate profile revision counter.
    # Care-profile edits can advance profile.version without changing the
    # caregiver's interaction preferences; using that counter would silently
    # misclassify the baseline cohort.
    baseline_adaptation_version = _adaptation_preference_version_at(
        db, person_id, caregiver_id, recorded_at,
    )
    row = CaregiverWorkflowBaseline(
        id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
        workflow=payload.workflow, task_key=payload.task_key,
        baseline_seconds=payload.baseline_seconds,
        baseline_method=payload.baseline_method, sample_count=payload.sample_count,
        adaptation_version=baseline_adaptation_version,
        recorded_at=recorded_at,
    )
    db.add(row)
    db.commit()
    return {
        "id": row.id, "workflow": row.workflow, "task_key": row.task_key,
        "baseline_seconds": row.baseline_seconds, "baseline_method": row.baseline_method,
        "sample_count": row.sample_count, "adaptation_version": row.adaptation_version,
        "recorded_at": row.recorded_at.isoformat(),
    }


@router.get("/caregiver/adaptation/duration-baselines")
def list_workflow_duration_baselines(request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    rows = db.query(CaregiverWorkflowBaseline).filter_by(
        person_id=person_id, caregiver_id=caregiver_id,
    ).order_by(CaregiverWorkflowBaseline.recorded_at.desc(), CaregiverWorkflowBaseline.id.desc()).limit(100).all()
    return {"items": [{
        "workflow": row.workflow, "task_key": row.task_key,
        "baseline_seconds": row.baseline_seconds, "baseline_method": row.baseline_method,
        "sample_count": row.sample_count, "adaptation_version": row.adaptation_version,
        "recorded_at": row.recorded_at.isoformat(),
    } for row in rows]}


@router.get("/caregiver/adaptation/outcomes")
def get_caregiver_adaptation_outcomes(
    request: Request, db: Session = Depends(get_db),
):
    """Return caregiver-reported usefulness signals, not a causal burden score."""
    from datetime import timedelta

    person_id, caregiver_id = _adaptation_scope(request, db, required_permission="view_lcr")
    since = datetime.now(timezone.utc) - timedelta(days=30)
    rows = db.query(CaregiverAdaptationEvent).filter(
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
        duration_sample_truncated = len(usage_events) > 2000
        # Pair by a stable task-instance identity. Duplicate starts or
        # completions make that instance ambiguous and must not be converted
        # into a duration sample by overwriting whichever event arrived first.
        task_events: dict[
            tuple[str, str, str],
            dict[str, list[tuple[datetime, int]]],
        ] = {}
        for usage in usage_events[:2000]:
            properties = usage.properties if isinstance(usage.properties, dict) else {}
            task_key = properties.get("task_key")
            instance_id = properties.get("task_instance_id")
            adaptation_version = properties.get("adaptation_version")
            if (
                not isinstance(task_key, str) or not task_key.strip()
                or not isinstance(instance_id, str) or not instance_id.strip()
                or isinstance(adaptation_version, bool) or not isinstance(adaptation_version, int)
                or adaptation_version < 0
            ):
                continue
            instance_key = (usage.workflow, task_key, instance_id)
            bucket = task_events.setdefault(instance_key, {"starts": [], "completions": []})
            event = (usage.occurred_at, adaptation_version)
            if usage.event_name == "workflow_started":
                bucket["starts"].append(event)
            elif usage.event_name == "workflow_completed":
                bucket["completions"].append(event)

        durations: dict[tuple[str, str, int], list[tuple[int, datetime]]] = {}
        for (workflow, task_key, _instance_id), events in task_events.items():
            if len(events["starts"]) != 1 or len(events["completions"]) != 1:
                continue
            started_at, started_version = events["starts"][0]
            completed_at, completed_version = events["completions"][0]
            if completed_version != started_version or completed_at <= started_at:
                continue
            seconds = int((completed_at - started_at).total_seconds())
            if 5 <= seconds <= 14400:
                durations.setdefault((workflow, task_key, started_version), []).append(
                    (seconds, started_at)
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
                    seconds for seconds, started_at in samples
                    if started_at >= baseline.recorded_at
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
        "duration_sample_truncated": duration_sample_truncated if learning_consent_active else False,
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
