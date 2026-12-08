"""Deterministic, caregiver-reported capacity assessment.

This module deliberately does not diagnose, infer psychological states from product
telemetry, or write to the Living Care Record. It consumes only explicit caregiver
adaptation events supplied by the authenticated caller's scope.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

DIMENSIONS = {
    "emotional_exhaustion": {"none", "mild", "moderate", "high", "severe", "unknown"},
    "stress_overwhelm": {"manageable", "somewhat_overwhelmed", "overwhelmed", "unable_to_manage", "unknown"},
    "sleep": {"adequate", "disrupted", "severely_disrupted", "unknown"},
    "available_time": {"available", "some", "limited", "very_limited", "unknown"},
    "support_available": {"none", "limited", "reliable", "unknown"},
    "care_confidence": {"confident", "mostly_confident", "uncertain", "low", "unknown"},
    "condition_understanding": {"understands", "some_questions", "uncertain", "needs_explanation", "unknown"},
    "responsibility_difficulty": {"manageable", "difficult", "very_difficult", "unmanageable", "unknown"},
    "respite_need": {"not_needed", "would_help", "needed", "urgent", "unknown"},
}
PRESSURE_VALUES = {
    "emotional_exhaustion": {"moderate", "high", "severe"},
    "stress_overwhelm": {"somewhat_overwhelmed", "overwhelmed", "unable_to_manage"},
    "sleep": {"disrupted", "severely_disrupted"},
    "available_time": {"limited", "very_limited"},
    "support_available": {"none", "limited"},
    "care_confidence": {"uncertain", "low"},
    "condition_understanding": {"some_questions", "uncertain", "needs_explanation"},
    "responsibility_difficulty": {"difficult", "very_difficult", "unmanageable"},
    "respite_need": {"would_help", "needed", "urgent"},
}
SEVERE_VALUES = {
    "emotional_exhaustion": {"severe"},
    "stress_overwhelm": {"unable_to_manage"},
    "sleep": {"severely_disrupted"},
    "available_time": {"very_limited"},
    "care_confidence": {"low"},
    "condition_understanding": {"needs_explanation"},
    "responsibility_difficulty": {"unmanageable"},
    "respite_need": {"urgent"},
}
MAX_EVENTS = 250
MAX_AGE_DAYS = 45


def _utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return None
    return value.astimezone(timezone.utc)


def _event_value(event: Any, key: str) -> Any:
    data = getattr(event, "event_data", None)
    if not isinstance(data, dict):
        return None
    value = data.get(key)
    if value not in DIMENSIONS.get(key, set()):
        return None
    return value


def build_caregiver_capacity_assessment(
    events: Iterable[Any],
    *,
    now: datetime | None = None,
    sample_truncated: bool = False,
) -> dict[str, Any]:
    """Build a bounded, explainable assessment from explicit reports only."""
    instant = _utc(now or datetime.now(timezone.utc))
    if instant is None:
        raise ValueError("now must be timezone-aware")
    rows = list(events)[:MAX_EVENTS]
    grouped: dict[str, list[tuple[datetime, datetime, str]]] = defaultdict(list)
    stale_count = 0
    rejected_count = 0
    withdrawn_ids: set[str] = set()
    correction_markers: list[tuple[str, str, dict[str, Any]]] = []
    for marker in rows:
        marker_data = getattr(marker, "event_data", None)
        marker_id = str(getattr(marker, "id", ""))
        if (
            getattr(marker, "source", None) == "caregiver_report"
            and getattr(marker, "event_type", None) == "capacity_check_in"
            and isinstance(marker_data, dict)
            and isinstance(marker_data.get("target_event_id"), str)
        ):
            if marker_data.get("report_action") == "withdraw":
                withdrawn_ids.add(marker_data["target_event_id"])
            elif marker_data.get("report_action") == "correct":
                correction_markers.append((marker_data["target_event_id"], marker_id, marker_data))
    # A correction that is itself withdrawn must not continue superseding its
    # source. A later correction of a correction remains a layered override.
    correction_data_by_target = {
        target_id: marker_data
        for target_id, marker_id, marker_data in correction_markers
        if marker_id not in withdrawn_ids
    }

    for event in rows:
        event_id = str(getattr(event, "id", ""))
        if event_id in withdrawn_ids:
            continue
        if getattr(event, "source", None) != "caregiver_report":
            rejected_count += 1
            continue
        if getattr(event, "event_type", None) != "capacity_check_in":
            continue
        occurred = _utc(getattr(event, "occurred_at", None))
        recorded = _utc(getattr(event, "recorded_at", None))
        if occurred is None or recorded is None or occurred > instant + timedelta(minutes=5):
            rejected_count += 1
            continue
        data = getattr(event, "event_data", None)
        if isinstance(data, dict) and data.get("report_action") == "withdraw":
            continue
        if occurred < instant - timedelta(days=MAX_AGE_DAYS):
            stale_count += 1
            continue
        # A correction supersedes only the dimensions it explicitly includes.
        # Unmentioned dimensions retain their original source/time; an explicit
        # "unknown" correction clears that dimension instead of reviving old data.
        overridden_dimensions = set()
        correction = correction_data_by_target.get(event_id)
        if correction is not None:
            overridden_dimensions = set(correction) & set(DIMENSIONS)
        for dimension in DIMENSIONS:
            if dimension in overridden_dimensions:
                continue
            value = _event_value(event, dimension)
            if value is not None and value != "unknown":
                grouped[dimension].append((occurred, recorded, value))

    dimensions: dict[str, Any] = {}
    pressured_dimensions: list[str] = []
    severe_dimensions: list[str] = []
    persistent_dimensions: list[str] = []
    for name in DIMENSIONS:
        observations = sorted(grouped.get(name, []), key=lambda item: (item[0], item[1]))
        latest = observations[-1] if observations else None
        is_pressure = bool(latest and latest[2] in PRESSURE_VALUES[name])
        is_severe = bool(latest and latest[2] in SEVERE_VALUES[name])
        distinct_days = {item[0].date() for item in observations if item[2] in PRESSURE_VALUES[name]}
        persistent = len(distinct_days) >= 2 and (
            max(item[0] for item in observations if item[2] in PRESSURE_VALUES[name])
            - min(item[0] for item in observations if item[2] in PRESSURE_VALUES[name])
        ) >= timedelta(days=3)
        if is_pressure:
            pressured_dimensions.append(name)
        if is_severe:
            severe_dimensions.append(name)
        if persistent:
            persistent_dimensions.append(name)
        dimensions[name] = {
            "status": "reported" if latest else "not_reported",
            "latest_value": latest[2] if latest else None,
            "occurred_at": latest[0].isoformat() if latest else None,
            "recorded_at": latest[1].isoformat() if latest else None,
            "report_count": len(observations),
            "pressure_reported": is_pressure,
            "persistent_pressure_reported": persistent,
        }

    # This is an operational support signal, not a clinical or psychological score.
    count = len(pressured_dimensions)
    if not grouped:
        state = "insufficient_information"
    elif count == 0:
        state = "no_current_pressure_reported"
    elif len(severe_dimensions) >= 2 or (count >= 3 and len(persistent_dimensions) >= 2):
        state = "sustainability_concern"
    elif count >= 2 or persistent_dimensions:
        state = "increasing_strain"
    else:
        state = "emerging_pressure"

    reasons = [
        f"caregiver_reported_{name}"
        for name in pressured_dimensions
    ]
    if severe_dimensions:
        reasons.extend(f"caregiver_reported_severe_{name}" for name in severe_dimensions)
    if persistent_dimensions:
        reasons.extend(f"repeated_pressure_reported_{name}" for name in persistent_dimensions)

    return {
        "contract_version": "1.0",
        "assessment_type": "caregiver_capacity_support",
        "state": state,
        "state_is_diagnostic": False,
        "source_policy": "explicit_caregiver_reports_only",
        "as_of": instant.isoformat(),
        "lookback_days": MAX_AGE_DAYS,
        "dimensions": dimensions,
        "pressure_dimensions": pressured_dimensions,
        "persistent_pressure_dimensions": persistent_dimensions,
        "severe_pressure_dimensions": severe_dimensions,
        "reason_codes": sorted(set(reasons)),
        "evidence": {
            "examined_events": len(rows),
            "stale_events_excluded": stale_count,
            "non_caregiver_or_invalid_events_excluded": rejected_count,
            "sample_truncated": bool(sample_truncated or len(rows) >= MAX_EVENTS),
            "partial": bool(sample_truncated or len(rows) >= MAX_EVENTS),
        },
        "limitations": [
            "This assessment is not a diagnosis or a measure of mental health.",
            "No response is not evidence of wellbeing, recovery, or capacity.",
            "Product usage, response timing, missed tasks, and inferred behaviour are not used.",
            "Care-demand coverage is not assessed by this report-only evaluator.",
            "Only the authenticated caregiver's own voluntarily shared reports should be supplied.",
        ],
        "suggested_next_step": (
            "Ask whether practical support would help, without assuming the caregiver wants to discuss more."
            if state in {"emerging_pressure", "increasing_strain", "sustainability_concern"}
            else None
        ),
    }
