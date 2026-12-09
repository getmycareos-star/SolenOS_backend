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
    "responsibility_difficulty": {"unmanageable"},
    "respite_need": {"urgent"},
}
MAX_EVENTS = 250
MAX_AGE_DAYS = 45
RESPONSIBILITY_TIME_ESTIMATE_MAX_AGE_DAYS = 45
# Confidence and condition-understanding gaps should trigger explanation/support,
# not be interpreted as evidence that the care arrangement is unsustainable.
CAPACITY_STRAIN_DIMENSIONS = {
    "emotional_exhaustion", "stress_overwhelm", "sleep", "available_time",
    "support_available", "responsibility_difficulty", "respite_need",
}
INFORMATION_SUPPORT_DIMENSIONS = {"care_confidence", "condition_understanding"}


def _utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    return value.astimezone(timezone.utc)


def _valid_report_value(data: Any, dimension: str) -> str | None:
    if not isinstance(data, dict):
        return None
    value = data.get(dimension)
    return value if value in DIMENSIONS[dimension] else None


def _assessment_sources(rows: list[Any], instant: datetime) -> tuple[list[tuple[dict, datetime, datetime]], int, int, int]:
    """Resolve immutable report/correction/withdrawal chains into effective snapshots.

    A correction overlays only dimensions it explicitly contains. Unknown explicitly
    clears that dimension. Withdrawing a correction restores the previous active layer.
    A correction whose source is outside the bounded sample is retained as a partial
    standalone report; the response marks the sample partial.
    """
    by_id: dict[str, Any] = {}
    withdrawn_ids: set[str] = set()
    correction_candidates: dict[str, list[Any]] = defaultdict(list)
    invalid = 0

    for index, event in enumerate(rows):
        if getattr(event, "source", None) != "caregiver_report":
            invalid += 1
            continue
        if getattr(event, "event_type", None) != "capacity_check_in":
            continue
        event_id = str(getattr(event, "id", "") or f"row:{index}")
        by_id[event_id] = event
        data = getattr(event, "event_data", None)
        if not isinstance(data, dict):
            invalid += 1
            continue
        action = data.get("report_action")
        if action in {"correct", "withdraw"} and isinstance(data.get("target_event_id"), str):
            if action == "withdraw":
                withdrawn_ids.add(data["target_event_id"])
            else:
                correction_candidates[data["target_event_id"]].append(event)

    correction_conflicts = {
        target_id for target_id, candidates in correction_candidates.items()
        if len(candidates) > 1
    }
    corrections_by_target = {
        target_id: candidates[0]
        for target_id, candidates in correction_candidates.items()
        if len(candidates) == 1
    }
    roots: list[tuple[str, Any]] = []
    unresolved_correction_sources = len(correction_conflicts)
    for event_id, event in by_id.items():
        data = getattr(event, "event_data", None)
        if not isinstance(data, dict):
            continue
        action = data.get("report_action")
        if action not in {"correct", "withdraw"}:
            roots.append((event_id, event))
        elif (
            action == "correct"
            and data.get("target_event_id") not in by_id
            and data.get("target_event_id") not in withdrawn_ids
            and data.get("target_event_id") not in correction_conflicts
        ):
            # The source fell outside the bounded sample. Keep only the explicit
            # replacement fields and mark the assessment partial.
            unresolved_correction_sources += 1
            roots.append((event_id, event))

    effective: list[tuple[dict, datetime, datetime]] = []
    stale = 0

    for root_id, root in roots:
        if root_id in withdrawn_ids:
            continue
        # Resolve the complete correction chain before applying freshness. A
        # caregiver must be able to correct an old report today; rejecting the
        # stale root first would silently discard that current correction.
        merged: dict[str, tuple[str, datetime, datetime]] = {}
        current_id = root_id
        current = root
        seen: set[str] = set()
        while current_id not in seen:
            seen.add(current_id)
            data = getattr(current, "event_data", None)
            occurred = _utc(getattr(current, "occurred_at", None))
            recorded = _utc(getattr(current, "recorded_at", None))
            timestamp_valid = (
                occurred is not None
                and recorded is not None
                and occurred <= instant + timedelta(minutes=5)
            )
            if not timestamp_valid:
                invalid += 1
            elif occurred < instant - timedelta(days=MAX_AGE_DAYS):
                stale += 1
            elif isinstance(data, dict):
                for dimension in DIMENSIONS:
                    value = _valid_report_value(data, dimension)
                    if value is not None:
                        merged[dimension] = (value, occurred, recorded)
            next_event = corrections_by_target.get(current_id)
            if next_event is None:
                break
            next_id = str(getattr(next_event, "id", "") or "")
            if not next_id or next_id in withdrawn_ids or next_id in seen:
                break
            current_id, current = next_id, next_event

        effective_data = {}
        for dimension, (value, occurred, recorded) in merged.items():
            effective_data[dimension] = value
            if value != "unknown":
                effective.append(({"dimension": dimension, "value": value}, occurred, recorded))

    # Correction events whose source was outside the sample are already treated
    # as roots. No correction event is independently counted when its source exists.
    return effective, stale, invalid, unresolved_correction_sources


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
    all_rows = list(events)
    history_truncated = bool(sample_truncated or len(all_rows) > MAX_EVENTS)
    rows = all_rows[:MAX_EVENTS]
    effective, stale_count, rejected_count, unresolved_correction_sources = _assessment_sources(rows, instant)
    grouped: dict[str, list[tuple[datetime, datetime, str]]] = defaultdict(list)
    for item, occurred, recorded in effective:
        grouped[item["dimension"]].append((occurred, recorded, item["value"]))

    dimensions: dict[str, Any] = {}
    pressured_dimensions: list[str] = []
    severe_dimensions: list[str] = []
    persistent_dimensions: list[str] = []
    for name in DIMENSIONS:
        observations = sorted(grouped.get(name, []), key=lambda item: (item[0], item[1]))
        latest = observations[-1] if observations else None
        is_pressure = bool(latest and latest[2] in PRESSURE_VALUES[name])
        is_severe = bool(latest and latest[2] in SEVERE_VALUES.get(name, set()))
        # Repeated historical pressure is not current strain after the caregiver
        # has explicitly reported a non-pressure state. Persistence therefore
        # requires the latest effective report to still indicate pressure.
        pressure_observations = [item for item in observations if item[2] in PRESSURE_VALUES[name]]
        distinct_days = {item[0].date() for item in pressure_observations}
        persistent = bool(is_pressure) and len(distinct_days) >= 2 and (
            max(item[0] for item in pressure_observations)
            - min(item[0] for item in pressure_observations)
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

    strain_pressure_dimensions = [
        name for name in pressured_dimensions if name in CAPACITY_STRAIN_DIMENSIONS
    ]
    strain_severe_dimensions = [
        name for name in severe_dimensions if name in CAPACITY_STRAIN_DIMENSIONS
    ]
    strain_persistent_dimensions = [
        name for name in persistent_dimensions if name in CAPACITY_STRAIN_DIMENSIONS
    ]
    information_support_dimensions = [
        name for name in pressured_dimensions if name in INFORMATION_SUPPORT_DIMENSIONS
    ]
    count = len(strain_pressure_dimensions)
    if not grouped:
        state = "insufficient_information"
    elif count == 0 and information_support_dimensions:
        state = "support_or_information_need_reported"
    elif count == 0:
        state = "no_current_pressure_reported"
    elif len(strain_severe_dimensions) >= 2 or (
        count >= 3 and len(strain_persistent_dimensions) >= 2
    ):
        state = "sustainability_concern"
    elif count >= 2 or strain_persistent_dimensions:
        state = "increasing_strain"
    else:
        state = "emerging_pressure"

    reasons = [f"caregiver_reported_{name}" for name in pressured_dimensions]
    if severe_dimensions:
        reasons.extend(f"caregiver_reported_severe_{name}" for name in severe_dimensions)
    if persistent_dimensions:
        reasons.extend(f"repeated_pressure_reported_{name}" for name in persistent_dimensions)

    return {
        "contract_version": "1.1",
        "assessment_type": "caregiver_capacity_support",
        "state": state,
        "state_is_diagnostic": False,
        "thresholds_validated": False,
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
            "sample_truncated": history_truncated,
            "unresolved_correction_sources": unresolved_correction_sources,
            "partial": bool(history_truncated or unresolved_correction_sources),
        },
        "limitations": [
            "This assessment is not a diagnosis or a measure of mental health.",
            "No response is not evidence of wellbeing, recovery, or capacity.",
            "Product usage, response timing, missed tasks, and inferred behaviour are not used.",
            "Care-demand coverage is not fully assessed by this report-based evaluator.",
            "Only the authenticated caregiver's own voluntarily shared reports should be supplied.",
            "Operational thresholds have not been clinically or prospectively validated.",
            "A recent correction to a stale report is retained; unchanged dimensions remain stale and are not carried forward.",
        ],
        "suggested_next_step": (
            "Ask whether practical support would help, without assuming the caregiver wants to discuss more."
            if state in {"emerging_pressure", "increasing_strain", "sustainability_concern"}
            else "Offer a clear explanation or answer one care question at a time, if wanted."
            if state == "support_or_information_need_reported"
            else None
        ),
    }
