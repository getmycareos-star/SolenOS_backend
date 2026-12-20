"""Build trusted, request-scoped caregiver context for Companion.

Identity and access come only from server-resolved database rows. The model
receives this context as data; it never chooses the actor, recipient, or scope.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.services.caregiver_permissions import CAREGIVER_PERMISSION_KEYS, caregiver_has_permission
from app.services.caregiver_capacity_intelligence import build_caregiver_capacity_assessment
from app.services.caregiver_understanding import build_caregiver_understanding


def _clean(value, *, limit: int = 120) -> str | None:
    if value is None:
        return None
    result = " ".join(str(value).split()).strip()
    return result[:limit] or None


def _greeting_period(local_now: datetime) -> str:
    hour = local_now.hour
    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 17:
        return "afternoon"
    if 17 <= hour < 21:
        return "evening"
    return "neutral"


def _enum_value(value):
    return getattr(value, "value", value)


def _recorded_relationship(value) -> str | None:
    relationship = _clean(value, limit=80)
    if relationship and relationship.casefold() in {
        "family", "unknown", "unspecified", "not specified",
    }:
        return None
    return relationship


def _iso_value(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def _clean_list(values, *, limit: int = 8, item_limit: int = 240) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    return [clean for value in values[:limit] if (clean := _clean(value, limit=item_limit))]


def _responsibility_context(row) -> dict:
    return {
        "responsibility_type": _clean(getattr(row, "responsibility_type", None), limit=100),
        "scope": _clean(getattr(row, "scope", None), limit=400),
        "status": _enum_value(getattr(row, "status", None)),
        "acceptance_status": _enum_value(getattr(row, "acceptance_status", None)),
        "effective_start": _iso_value(getattr(row, "effective_start", None)),
        "effective_end": _iso_value(getattr(row, "effective_end", None)),
        "assignment_source": _clean(getattr(row, "assignment_source", None), limit=80),
        "is_joint": bool(getattr(row, "is_joint", False)),
        "schedule_pattern": _clean(getattr(row, "schedule_pattern", None), limit=160),
        "provenance": _clean(getattr(row, "provenance", None), limit=320),
    }


def _role_context(row) -> dict:
    return {
        "role_type": _enum_value(getattr(row, "role_type", None)),
        "custom_role_name": _clean(getattr(row, "custom_role_name", None), limit=100),
        "scope": _clean(getattr(row, "scope", None), limit=400),
        "effective_start": _iso_value(getattr(row, "effective_start", None)),
        "effective_end": _iso_value(getattr(row, "effective_end", None)),
        "assignment_source": _clean(getattr(row, "assignment_source", None), limit=80),
        "is_current": bool(getattr(row, "is_current", False)),
    }


def _open_loop_context(row) -> dict:
    return {
        "id": _clean(getattr(row, "id", None), limit=80),
        "loop_type": _clean(getattr(row, "loop_type", None), limit=40),
        "title": _clean(getattr(row, "title", None), limit=180),
        "description": _clean(getattr(row, "description", None), limit=800),
        "status": _clean(getattr(row, "status", None), limit=40),
        "outcome_status": _clean(getattr(row, "outcome_status", None), limit=32),
        "owner_role": _clean(getattr(row, "owner_role", None), limit=80),
        "owner_label": _clean(getattr(row, "owner_label", None), limit=120),
        "uncertainty": _clean(getattr(row, "uncertainty", None), limit=40),
        "missing_information": _clean_list(getattr(row, "missing_information", None), limit=8),
        "request_text": _clean(getattr(row, "request_text", None), limit=600),
        "recipient_label": _clean(getattr(row, "recipient_label", None), limit=120),
        "deadline_at": _iso_value(getattr(row, "deadline_at", None)),
        "deadline_timezone": _clean(getattr(row, "deadline_timezone", None), limit=80),
        "deadline_source": _clean(getattr(row, "deadline_source", None), limit=40),
        "priority": _clean(getattr(row, "priority", None), limit=16),
        "priority_reasons": _clean_list(getattr(row, "priority_reasons", None), limit=5),
        "deferred_reason": _clean(getattr(row, "deferred_reason", None), limit=400),
        "review_at": _iso_value(getattr(row, "review_at", None)),
        "consequence_of_delay": _clean(getattr(row, "consequence_of_delay", None), limit=40),
        "verification_rule": _clean(getattr(row, "verification_rule", None), limit=400),
    }


def _safe_adaptation_capacity(event, *, now: datetime | None = None) -> dict | None:
    """Resolve current capacity separately from an unresolved burden signal.

    This mirrors the frontend policy: only a recovery report or explicit
    normal-capacity check-in clears an earlier burden report. An unknown
    check-in updates current capacity to unknown but neither creates nor clears
    the burden signal.
    """
    prior_burden = None
    burden_signal_active = False
    history_supplied = isinstance(event, (list, tuple))
    if history_supplied:
        instant = now or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=timezone.utc)
        cutoff = instant - timedelta(days=21)
        eligible = []
        withdrawn_ids = set()
        correction_markers = []
        for marker in event:
            marker_data = getattr(marker, "event_data", None)
            marker_id = str(getattr(marker, "id", ""))
            if (
                _enum_value(getattr(marker, "source", None)) == "caregiver_report"
                and _enum_value(getattr(marker, "event_type", None)) == "capacity_check_in"
                and isinstance(marker_data, dict)
                and isinstance(marker_data.get("target_event_id"), str)
            ):
                if marker_data.get("report_action") == "withdraw":
                    withdrawn_ids.add(marker_data["target_event_id"])
                elif marker_data.get("report_action") == "correct":
                    correction_markers.append((marker_data["target_event_id"], marker_id, marker_data))
        correction_groups = {}
        for target_id, marker_id, marker_data in correction_markers:
            if marker_id not in withdrawn_ids:
                correction_groups.setdefault(target_id, []).append(marker_data)
        correction_data_by_target = {
            target_id: candidates[0]
            for target_id, candidates in correction_groups.items()
            if len(candidates) == 1
        }
        for item in event:
            item_id = str(getattr(item, "id", ""))
            if item_id in withdrawn_ids:
                continue
            item_data = getattr(item, "event_data", None)
            if isinstance(item_data, dict) and item_data.get("report_action") == "withdraw":
                continue
            correction = correction_data_by_target.get(item_id)
            if correction is not None and (
                "available_time" in correction or correction.get("capacity") not in {None, "unknown"}
            ):
                continue
            # Correction events with no capacity/time replacement are not a
            # new capacity assertion; preserve the target's unmodified capacity.
            if (
                isinstance(item_data, dict)
                and item_data.get("report_action") == "correct"
                and item_data.get("capacity") == "unknown"
                and "available_time" not in item_data
            ):
                continue
            if _enum_value(getattr(item, "source", None)) != "caregiver_report":
                continue
            occurred = getattr(item, "occurred_at", None)
            if not isinstance(occurred, datetime):
                continue
            if occurred.tzinfo is None:
                occurred = occurred.replace(tzinfo=timezone.utc)
            if occurred < cutoff or occurred > instant + timedelta(days=1):
                continue
            event_type = _enum_value(getattr(item, "event_type", None))
            data = getattr(item, "event_data", None)
            if event_type == "burden_source_reported":
                if not isinstance(data, dict) or data.get("intensity") not in {"moderate", "high"}:
                    continue
            elif event_type in {"capacity_check_in", "recovery_reported"}:
                if not isinstance(data, dict) or data.get("capacity") not in {"very_limited", "limited", "normal", "unknown"}:
                    continue
            else:
                continue
            recorded = getattr(item, "recorded_at", None)
            if not isinstance(recorded, datetime):
                recorded = occurred
            elif recorded.tzinfo is None:
                recorded = recorded.replace(tzinfo=timezone.utc)
            eligible.append((occurred, recorded, item))
        if not eligible:
            return None
        eligible.sort(key=lambda item: (item[0], item[1], str(getattr(item[2], "id", ""))))
        capacity_events = [
            item for item in eligible
            if _enum_value(getattr(item[2], "event_type", None)) in {"capacity_check_in", "recovery_reported"}
        ]
        burden_events = [
            item for item in eligible
            if _enum_value(getattr(item[2], "event_type", None)) == "burden_source_reported"
        ]
        clearing_events = [
            item for item in eligible
            if (
                _enum_value(getattr(item[2], "event_type", None)) == "recovery_reported"
                and isinstance(getattr(item[2], "event_data", None), dict)
                and item[2].event_data.get("capacity") == "normal"
            ) or (
                _enum_value(getattr(item[2], "event_type", None)) == "capacity_check_in"
                and isinstance(getattr(item[2], "event_data", None), dict)
                and item[2].event_data.get("capacity") == "normal"
            )
        ]
        latest_burden = burden_events[-1] if burden_events else None
        latest_clearer = clearing_events[-1] if clearing_events else None
        burden_signal_active = bool(
            latest_burden and (
                latest_clearer is None or latest_burden[0] > latest_clearer[0]
            )
        )
        if latest_burden is not None:
            burden = latest_burden[2]
            prior_burden = {
                "intensity": burden.event_data.get("intensity"),
                "burden_source": burden.event_data.get("source"),
                "reported_at": _iso_value(burden.occurred_at),
                "status": (
                    "active" if burden_signal_active
                    else "recovery_reported"
                    if latest_clearer is not None
                    and _enum_value(getattr(latest_clearer[2], "event_type", None)) == "recovery_reported"
                    else "cleared_by_normal_capacity" if latest_clearer is not None
                    else "historical"
                ),
            }
        if capacity_events:
            event = capacity_events[-1][2]
        elif latest_burden is not None:
            event = latest_burden[2]
        else:
            return None
    if event is None or _enum_value(getattr(event, "source", None)) != "caregiver_report":
        return None
    data = getattr(event, "event_data", None)
    if not isinstance(data, dict):
        return None
    event_type = _enum_value(getattr(event, "event_type", None))
    occurred_at = _iso_value(getattr(event, "occurred_at", None))
    if event_type == "burden_source_reported":
        intensity = data.get("intensity")
        burden_source = data.get("source")
        if intensity not in {"moderate", "high"} or not isinstance(burden_source, str):
            return None
        return {
            "kind": "burden_report",
            "intensity": intensity,
            "burden_source": burden_source,
            "reported_at": occurred_at,
            "source": "caregiver_report",
        }
    capacity = data.get("capacity")
    available_time = data.get("available_time")
    if capacity not in {"very_limited", "limited", "normal", "unknown"}:
        return None
    if available_time is not None and available_time not in {"very_limited", "limited", "some", "available", "unknown"}:
        return None
    result = {
        "kind": "capacity_report",
        "capacity": capacity,
        "available_time": available_time,
        "reported_at": occurred_at,
        "source": "caregiver_report",
    }
    if history_supplied:
        result["burden_signal_active"] = burden_signal_active
    if prior_burden is not None:
        result["prior_burden"] = prior_burden
    return result


def _caregiver_demand_reconciliation(
    capacity_assessment: dict | None,
    active_responsibilities,
    assigned_open_loops,
    *,
    responsibilities_truncated: bool = False,
    open_loops_truncated: bool = False,
    handoff_records=None,
    responsibility_gaps=None,
    handoffs_truncated: bool = False,
    gaps_truncated: bool = False,
    caregiver_profile_id: str | None = None,
    appointment_coverage_summary: dict | None = None,
    respite_support_summary: dict | None = None,
    now: datetime | None = None,
) -> dict:
    """Compare explicit caregiver reports with records assigned to that caregiver.

    This is a bounded operational cross-check, not a workload score or proof that
    a responsibility is being performed.
    """
    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    responsibilities = list(active_responsibilities or [])
    open_loops = list(assigned_open_loops or [])

    accepted = [
        row for row in responsibilities
        if _enum_value(getattr(row, "status", None)) in {"active", "joint", "temporary"}
        and _enum_value(getattr(row, "acceptance_status", None)) == "explicit"
    ]
    unconfirmed = [
        row for row in responsibilities
        if _enum_value(getattr(row, "acceptance_status", None)) in {"inferred", "unconfirmed", "unknown"}
    ]
    gaps = [
        row for row in responsibilities
        if _enum_value(getattr(row, "status", None)) in {"unassigned", "gap", "ambiguous", "conflicting"}
        or _enum_value(getattr(row, "acceptance_status", None)) == "rejected"
    ]
    unresolved_loops = [
        row for row in open_loops
        if _clean(_enum_value(getattr(row, "status", None)), limit=40) not in {"resolved", "completed", "cancelled", "closed"}
    ]
    high_priority = [
        row for row in unresolved_loops
        if _clean(_enum_value(getattr(row, "priority", None)), limit=16) in {"critical", "high", "urgent"}
    ]
    due_loops = []
    for row in unresolved_loops:
        deadline = getattr(row, "deadline_at", None)
        if isinstance(deadline, datetime):
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            if deadline <= instant:
                due_loops.append(row)

    handoffs = list(handoff_records or [])
    gaps_records = list(responsibility_gaps or [])
    handoff_status = [_enum_value(getattr(row, "acceptance_status", None)) for row in handoffs]
    accepted_handoffs = sum(status in {"accepted", "executed"} for status in handoff_status)
    pending_handoffs = sum(status == "unconfirmed" for status in handoff_status)
    rejected_handoffs = sum(status in {"rejected", "failed"} for status in handoff_status)
    completed_handoffs = sum(bool(getattr(row, "is_completed", False)) for row in handoffs)
    outgoing_handoffs = [
        row for row in handoffs
        if caregiver_profile_id and str(getattr(row, "from_caregiver_id", "")) == caregiver_profile_id
    ]
    incoming_handoffs = [
        row for row in handoffs
        if caregiver_profile_id and str(getattr(row, "to_caregiver_id", "")) == caregiver_profile_id
    ]
    accepted_outgoing = sum(
        _enum_value(getattr(row, "acceptance_status", None)) in {"accepted", "executed"}
        for row in outgoing_handoffs
    )
    accepted_incoming = sum(
        _enum_value(getattr(row, "acceptance_status", None)) in {"accepted", "executed"}
        for row in incoming_handoffs
    )
    pending_outgoing = sum(
        _enum_value(getattr(row, "acceptance_status", None)) == "unconfirmed"
        for row in outgoing_handoffs
    )
    pending_incoming = sum(
        _enum_value(getattr(row, "acceptance_status", None)) == "unconfirmed"
        for row in incoming_handoffs
    )
    open_gaps = [
        row for row in gaps_records
        if _enum_value(getattr(row, "status", None)) in {"open", "partially_covered"}
    ]
    capacity_state = (
        capacity_assessment.get("state")
        if isinstance(capacity_assessment, dict) else "insufficient_information"
    )
    pressure = capacity_state in {"emerging_pressure", "increasing_strain", "sustainability_concern"}
    appointment_summary = appointment_coverage_summary if isinstance(appointment_coverage_summary, dict) else {}
    pending_appointment_coverage = int(appointment_summary.get("pending") or 0)
    accepted_appointment_coverage = int(appointment_summary.get("accepted") or 0)
    completed_appointment_coverage = int(appointment_summary.get("completed") or 0)
    declined_appointment_coverage = int(appointment_summary.get("declined") or 0)
    withdrawn_appointment_coverage = int(appointment_summary.get("withdrawn") or 0)
    unknown_time_appointments = int(appointment_summary.get("appointments_with_unknown_time") or 0)
    respite_summary = respite_support_summary if isinstance(respite_support_summary, dict) else {}
    pending_respite_requests = int(respite_summary.get("outgoing_pending") or 0) + int(respite_summary.get("incoming_pending") or 0)
    accepted_incoming_respite = int(respite_summary.get("incoming_accepted") or 0)
    expired_respite_requests = int(respite_summary.get("expired_uncompleted") or 0)
    demand_count = (
        len(accepted) + len(unconfirmed) + len(gaps) + len(unresolved_loops)
        + accepted_incoming + accepted_appointment_coverage + accepted_incoming_respite
    )
    unresolved_coverage = bool(
        open_gaps or pending_outgoing or pending_appointment_coverage
        or declined_appointment_coverage or withdrawn_appointment_coverage
        or pending_respite_requests or expired_respite_requests
    )
    if capacity_state == "insufficient_information":
        state = "insufficient_capacity_information"
    elif pressure and unresolved_coverage:
        state = "reported_pressure_with_unresolved_coverage"
    elif pressure and demand_count:
        state = "reported_pressure_with_assigned_care_demands"
    elif pressure:
        state = "reported_pressure_without_confirmed_demand_rows"
    elif unresolved_coverage:
        state = "unresolved_coverage_without_current_pressure_report"
    elif demand_count:
        state = "assigned_demands_without_current_pressure_report"
    else:
        state = "no_current_assigned_demand_rows"

    partial = bool(
        responsibilities_truncated
        or open_loops_truncated
        or (isinstance(capacity_assessment, dict) and capacity_assessment.get("evidence", {}).get("partial"))
        or bool(appointment_summary.get("history_truncated"))
        or bool(respite_summary.get("history_truncated"))
    )
    return {
        "state": state,
        "potential_mismatch": bool(pressure and (demand_count or unresolved_coverage)),
        "unresolved_coverage_signal": unresolved_coverage,
        "accepted_incoming_handoffs_count_as_demand": accepted_incoming,
        "accepted_appointment_coverage_count_as_demand": accepted_appointment_coverage,
        "accepted_incoming_respite_requests_count_as_demand": accepted_incoming_respite,
        "pending_respite_requests": pending_respite_requests,
        "expired_uncompleted_respite_requests": expired_respite_requests,
        "completed_appointment_coverage_reported": completed_appointment_coverage,
        "pending_appointment_coverage": pending_appointment_coverage,
        "respite_support": (
            respite_support_summary if isinstance(respite_support_summary, dict) else {
                "status": "not_available", "outgoing_pending": 0,
                "outgoing_accepted": 0, "outgoing_completed_reported": 0,
                "incoming_pending": 0, "incoming_accepted": 0,
                "incoming_completed_reported": 0, "declined": 0,
                "expired_uncompleted": 0, "history_truncated": True,
            }
        ),
        "declined_appointment_coverage": declined_appointment_coverage,
        "withdrawn_appointment_coverage": withdrawn_appointment_coverage,
        "appointments_with_unknown_time": unknown_time_appointments,
        "capacity_state": capacity_state,
        "explicitly_accepted_responsibilities": len(accepted),
        "unconfirmed_or_inferred_responsibilities": len(unconfirmed),
        "responsibility_gaps_or_rejections": len(gaps),
        "assigned_unresolved_open_loops": len(unresolved_loops),
        "high_or_urgent_open_loops": len(high_priority),
        "past_deadline_open_loops": len(due_loops),
        "handoffs_in_scope": len(handoffs),
        "accepted_or_executed_handoffs": accepted_handoffs,
        "accepted_outgoing_handoffs": accepted_outgoing,
        "accepted_incoming_handoffs": accepted_incoming,
        "pending_handoffs": pending_handoffs,
        "pending_outgoing_handoffs": pending_outgoing,
        "pending_incoming_handoffs": pending_incoming,
        "rejected_or_failed_handoffs": rejected_handoffs,
        "completed_handoffs": completed_handoffs,
        "open_or_partially_covered_responsibility_gaps": len(open_gaps),
        "handoff_history_truncated": bool(handoffs_truncated),
        "responsibility_gap_history_truncated": bool(gaps_truncated),
        "responsibility_history_truncated": bool(responsibilities_truncated),
        "open_loop_history_truncated": bool(open_loops_truncated),
        "partial": partial or bool(handoffs_truncated) or bool(gaps_truncated),
        "scope": "caregiver_scoped_reports_plus_person_level_coordination",
        "limitations": [
            "Assignment records do not prove that a task was performed or measure its time or complexity.",
            "No rows returned does not prove that no caregiving work exists.",
            "This is not a diagnosis, workload score, or automatic responsibility reassignment.",
            "Only accepted or executed handoffs count as accepted coverage; unconfirmed handoffs are not coverage.",
            "A completed handoff is not independent proof that the underlying care task was performed.",
            "Open responsibility gaps are record-level signals and may not describe the full care arrangement.",
        ],
    }


def _safe_adaptation_preferences(value) -> dict:
    """Return only caregiver-selected presentation preferences, never inferred burden."""
    if not isinstance(value, dict):
        return {}
    allowed = {
        "response_length": {"short", "standard", "expanded"},
        "interaction_density": {"reduced", "standard", "expanded"},
        "reminder_tolerance": {"low", "standard"},
        "preferred_check_in": {"never", "weekly", "when_needed"},
        "accessibility_needs": {"large_text", "reduced_motion", "high_contrast", "screen_reader"},
    }
    result = {}
    for key, choices in allowed.items():
        selected = value.get(key)
        if key == "accessibility_needs" and isinstance(selected, list):
            cleaned = [item for item in selected[:4] if isinstance(item, str) and item in choices]
            if cleaned:
                result[key] = cleaned
        elif isinstance(selected, str) and selected in choices:
            result[key] = selected
    return result


def build_companion_caregiver_context(
    caregiver,
    access_grant,
    *,
    now: datetime | None = None,
    caregiver_profile=None,
    authenticated_account_id: str | None = None,
    notification_preferences=None,
    adaptation_profile=None,
    adaptation_capacity=None,
    adaptation_capacity_truncated: bool = False,
    active_roles=None,
    active_roles_truncated: bool = False,
    active_responsibilities=None,
    assigned_open_loops=None,
    responsibilities_truncated: bool = False,
    open_loops_truncated: bool = False,
    handoff_records=None,
    responsibility_gaps=None,
    handoffs_truncated: bool = False,
    gaps_truncated: bool = False,
    caregiver_profile_id: str | None = None,
    responsibility_time_summary: dict | None = None,
    appointment_coverage_summary: dict | None = None,
    respite_support_summary: dict | None = None,
    has_prior_conversation: bool | None = None,
) -> dict:
    """Return a JSON-safe context for one authenticated caregiver/person pair.

    A database default of UTC is not treated as a caregiver-confirmed local
    timezone. The caregiver must have explicitly configured it. Notification
    delivery timezone settings are independent and never establish or override
    the Companion timezone.
    """
    caregiver_id = str(getattr(caregiver, "id", "") or "")
    person_id = str(getattr(caregiver, "person_id", "") or "")
    if not caregiver_id or not person_id:
        raise ValueError("Authenticated caregiver identity is incomplete")
    if (
        access_grant is None
        or str(getattr(access_grant, "caregiver_id", "")) != caregiver_id
        or str(getattr(access_grant, "person_id", "")) != person_id
        or getattr(access_grant, "status", None) != "active"
        or getattr(access_grant, "revoked_at", None) is not None
    ):
        raise ValueError("An active caregiver grant for this care record is required")

    permissions = getattr(access_grant, "permissions", None)
    permissions = sorted({
        str(value) for value in permissions
        if isinstance(value, str) and value.strip()
    }) if isinstance(permissions, (list, tuple, set)) else []
    access_scope = _clean(getattr(access_grant, "access_scope", None), limit=40) or "unknown"
    # Keep Companion context construction aligned with the canonical permission
    # evaluator. In particular, a member manager's explicit grant is valid even
    # when its permission list is intentionally narrower; documents-only grants
    # must never receive care-record context.
    if not caregiver_has_permission(access_grant, "view_lcr"):
        raise ValueError("The authenticated caregiver is not permitted to view this care record")
    # The model receives effective capabilities, not merely the stored list:
    # can_manage_members grants every supported full-record permission through
    # the canonical evaluator, while documents-only remains explicitly bounded.
    if access_scope == "documents_only":
        permissions = [
            permission for permission in sorted(CAREGIVER_PERMISSION_KEYS)
            if caregiver_has_permission(access_grant, permission)
        ]
    elif bool(getattr(access_grant, "can_manage_members", False)):
        permissions = sorted(CAREGIVER_PERMISSION_KEYS)
    else:
        permissions = [
            permission for permission in permissions
            if caregiver_has_permission(access_grant, permission)
        ]

    full_name = _clean(getattr(caregiver, "name", None), limit=160)
    preferred_name = _clean(getattr(caregiver, "preferred_name", None), limit=80)
    first_name = full_name.split()[0] if full_name else None
    if first_name and first_name.casefold() in {"family", "caregiver", "primary", "unknown"}:
        first_name = None
    display_name = preferred_name or first_name
    timezone_name = _clean(getattr(caregiver, "timezone", None), limit=64)
    timezone_configured = bool(getattr(caregiver, "timezone_configured", False))
    timezone_status = "not_configured"
    local_now = None
    if timezone_configured and timezone_name:
        try:
            zone = ZoneInfo(timezone_name)
            instant = now or datetime.now(timezone.utc)
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=timezone.utc)
            local_now = instant.astimezone(zone)
            timezone_status = "configured"
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            timezone_status = "invalid"

    caregiver_capacity = _safe_adaptation_capacity(adaptation_capacity, now=now)
    caregiver_capacity_assessment = (
        build_caregiver_capacity_assessment(
            adaptation_capacity, now=now, sample_truncated=adaptation_capacity_truncated,
        )
        if isinstance(adaptation_capacity, (list, tuple)) else None
    )
    if caregiver_capacity_assessment is not None and any(
        item["status"] == "reported"
        for item in caregiver_capacity_assessment["dimensions"].values()
    ):
        reported_dimensions = caregiver_capacity_assessment["dimensions"]
        latest_values = {
            key: item["latest_value"] if item["status"] == "reported" else "unknown"
            for key, item in reported_dimensions.items()
        }
        available_time = latest_values.get("available_time", "unknown")
        capacity_value = (
            "very_limited" if available_time == "very_limited"
            else "limited" if available_time == "limited"
            else "normal" if available_time in {"some", "available"}
            else "unknown"
        )
        reported_times = [
            item["occurred_at"] for item in reported_dimensions.values()
            if item["status"] == "reported" and item.get("occurred_at")
        ]
        caregiver_capacity = dict(caregiver_capacity or {})
        caregiver_capacity.update({
            "kind": "capacity_report",
            "capacity": capacity_value,
            "available_time": available_time,
            "sleep": latest_values.get("sleep", "unknown"),
            "support_available": latest_values.get("support_available", "unknown"),
            "wellbeing_dimensions": {
                key: value for key, value in latest_values.items() if value != "unknown"
            },
            "reported_at": max(reported_times) if reported_times else None,
            "source": "caregiver_report",
        })
    caregiver_demand_reconciliation = _caregiver_demand_reconciliation(
        caregiver_capacity_assessment,
        active_responsibilities,
        assigned_open_loops,
        responsibilities_truncated=responsibilities_truncated,
        open_loops_truncated=open_loops_truncated,
        handoff_records=handoff_records,
        responsibility_gaps=responsibility_gaps,
        handoffs_truncated=handoffs_truncated,
        gaps_truncated=gaps_truncated,
        caregiver_profile_id=caregiver_profile_id,
        appointment_coverage_summary=appointment_coverage_summary,
        respite_support_summary=respite_support_summary,
        now=now,
    )
    return {
        "caregiver_id": caregiver_id,
        "conversation_stage": (
            "returning" if has_prior_conversation is True
            else "first_time" if has_prior_conversation is False
            else "unknown"
        ),
        # Internal audit identity only. The prompt identity envelope deliberately
        # excludes account/session identifiers and never asks Qwen to authorize.
        "authenticated_account_id": _clean(authenticated_account_id, limit=80),
        "care_recipient_id": person_id,
        "full_name": full_name,
        "preferred_name": preferred_name,
        "display_name": display_name,
        "relationship": _recorded_relationship(getattr(caregiver, "relationship", None)),
        "caregiver_role": _clean(getattr(access_grant, "role", None), limit=32),
        "access_scope": access_scope,
        "permissions": permissions,
        "timezone_name": timezone_name if timezone_status == "configured" else None,
        "timezone_status": timezone_status,
        "local_datetime": local_now.isoformat() if local_now else None,
        "local_date": local_now.date().isoformat() if local_now else None,
        "local_day_of_week": local_now.strftime("%A") if local_now else None,
        "local_time": local_now.strftime("%I:%M %p").lstrip("0") if local_now else None,
        "local_utc_offset": local_now.strftime("%z") if local_now else None,
        "greeting_period": _greeting_period(local_now) if local_now else "neutral",
        "locale": _clean(getattr(caregiver, "locale", None), limit=16),
        "date_format": _clean(getattr(caregiver, "date_format", None), limit=24),
        "measurement_system": _clean(getattr(caregiver, "measurement_system", None), limit=24),
        "communication_style": _clean(getattr(caregiver, "communication_style", None), limit=24),
        "adaptation_preferences": _safe_adaptation_preferences(getattr(adaptation_profile, "preferences", None)),
        "caregiver_capacity": caregiver_capacity,
        "caregiver_capacity_assessment": caregiver_capacity_assessment,
        "caregiver_demand_reconciliation": caregiver_demand_reconciliation,
        "caregiver_appointment_coverage_summary": (
            appointment_coverage_summary if isinstance(appointment_coverage_summary, dict) else {
                "status": "not_available", "pending": 0, "accepted": 0,
                "declined": 0, "withdrawn": 0, "completed": 0,
                "appointments_with_unknown_time": 0, "history_truncated": True,
            }
        ),
        "caregiver_respite_support_summary": (
            respite_support_summary if isinstance(respite_support_summary, dict) else {
                "status": "not_available", "outgoing_pending": 0,
                "outgoing_accepted": 0, "outgoing_completed_reported": 0,
                "incoming_pending": 0, "incoming_accepted": 0,
                "incoming_completed_reported": 0, "declined": 0,
                "expired_uncompleted": 0, "history_truncated": True,
            }
        ),
        "caregiver_responsibility_time_summary": (
            responsibility_time_summary if isinstance(responsibility_time_summary, dict) else {
                "status": "not_available",
                "known_task_weekly_minutes": None,
                "known_supervision_hours_weekly": None,
                "reported_intensity_responsibilities": 0,
                "reported_intensity_by_level": {"low": 0, "moderate": 0, "high": 0, "very_high": 0},
                "reported_intensity_weekly_task_minutes_by_level": {"low": 0, "moderate": 0, "high": 0, "very_high": 0},
                "task_time_estimated_responsibilities": 0,
                "supervision_estimated_responsibilities": 0,
                "partial": True,
                "interpretation": "No caregiver time estimate was available. Missing estimates are not zero workload.",
            }
        ),
        "notification_preferences": ({
            "quiet_hours_enabled": bool(getattr(notification_preferences, "quiet_hours_enabled", False)),
            "quiet_hours_start": _clean(getattr(notification_preferences, "quiet_hours_start", None), limit=5),
            "quiet_hours_end": _clean(getattr(notification_preferences, "quiet_hours_end", None), limit=5),
            "delivery_timezone_name": _clean(getattr(notification_preferences, "timezone_name", None), limit=64),
            "reminders_enabled": bool(getattr(notification_preferences, "reminders_enabled", True)),
            "configured": True,
        } if notification_preferences is not None else {
            "configured": False,
            "quiet_hours_enabled": False,
            "quiet_hours_start": None,
            "quiet_hours_end": None,
            "delivery_timezone_name": None,
            "reminders_enabled": True,
        }),
        "caregiver_profile": {
            "participation_category": _enum_value(getattr(caregiver_profile, "participation_category", None)),
            "involvement_status": _enum_value(getattr(caregiver_profile, "involvement_status", None)),
            "availability_status": _enum_value(getattr(caregiver_profile, "availability_status", None)),
            "is_primary_designated": bool(getattr(caregiver_profile, "is_primary_designated", False)),
        "primary_designation_source": _clean(getattr(caregiver_profile, "primary_designation_source", None), limit=80),
        "proximity_category": _enum_value(getattr(caregiver_profile, "proximity_category", None)),
        } if caregiver_profile is not None else None,
        "active_roles": [_role_context(row) for row in (active_roles or [])[:10]],
        "active_roles_status": "available" if active_roles else "no_rows_returned",
        "active_roles_truncated": bool(active_roles_truncated),
        "active_responsibilities": [
            _responsibility_context(row) for row in (active_responsibilities or [])[:10]
        ],
        "active_responsibilities_status": (
            "profile_not_linked" if caregiver_profile is None
            else "available" if active_responsibilities
            else "no_rows_returned"
        ),
        "active_responsibilities_truncated": bool(responsibilities_truncated),
        "assigned_open_loops": [_open_loop_context(row) for row in (assigned_open_loops or [])[:8]],
        "assigned_open_loops_status": "available" if assigned_open_loops else "no_rows_returned",
        "assigned_open_loops_truncated": bool(open_loops_truncated),
    }


def build_companion_prompt_identity_context(
    caregiver_context: dict,
    care_recipient_name: str | None,
    *,
    greeting_only: bool = False,
    identity_question: bool = False,
) -> dict:
    """Build the minimal, server-authenticated identity envelope sent to Companion.

    Product-identity questions receive no caregiver or care-recipient identity.
    Greetings may use the authenticated caregiver's preferred name, but never
    disclose the care recipient's name, relationship-to-recipient, or care roles.
    Care questions receive the verified caregiver/recipient pairing and the
    caregiver's actual access scope; the model is informed, not authorised.
    """
    if identity_question:
        return {"identity_context_status": "omitted_for_product_identity_question"}

    context = caregiver_context if isinstance(caregiver_context, dict) else {}
    result = {
        "identity_context_status": "authenticated",
        "conversation_stage": context.get("conversation_stage", "unknown"),
        "caregiver_display_name": context.get("display_name"),
        "caregiver_relationship": context.get("relationship"),
        "caregiver_role": context.get("caregiver_role"),
        "access_scope": context.get("access_scope"),
        "permitted_capabilities": list(context.get("permissions") or []),
        "timezone_status": context.get("timezone_status", "not_configured"),
        "timezone_name": context.get("timezone_name"),
        "local_datetime": context.get("local_datetime"),
        "local_date": context.get("local_date"),
        "local_day_of_week": context.get("local_day_of_week"),
        "local_time": context.get("local_time"),
        "local_utc_offset": context.get("local_utc_offset"),
        "greeting_period": context.get("greeting_period", "neutral"),
        "locale": context.get("locale"),
        "date_format": context.get("date_format"),
        "measurement_system": context.get("measurement_system"),
        "communication_style": context.get("communication_style"),
        "adaptation_preferences": context.get("adaptation_preferences", {}),
    }
    if greeting_only:
        result["identity_context_status"] = "authenticated_caregiver_only"
        result["care_recipient_name"] = None
        result["caregiver_relationship"] = None
        result["caregiver_role"] = None
        result["access_scope"] = None
        result["permitted_capabilities"] = []
        return result

    result["care_recipient_name"] = _clean(care_recipient_name, limit=160)
    result["caregiver_understanding"] = build_caregiver_understanding(context)
    result["caregiver_capacity"] = context.get("caregiver_capacity")
    result["caregiver_capacity_assessment"] = context.get("caregiver_capacity_assessment")
    result["caregiver_demand_reconciliation"] = context.get("caregiver_demand_reconciliation")
    result["caregiver_appointment_coverage_summary"] = context.get("caregiver_appointment_coverage_summary")
    result["caregiver_respite_support_summary"] = context.get("caregiver_respite_support_summary")
    result["caregiver_responsibility_time_summary"] = context.get("caregiver_responsibility_time_summary")
    result["notification_preferences"] = context.get("notification_preferences")
    result["caregiver_profile"] = context.get("caregiver_profile")
    result["active_roles"] = context.get("active_roles", [])
    result["active_roles_status"] = context.get("active_roles_status")
    result["active_roles_truncated"] = bool(context.get("active_roles_truncated", False))
    result["active_responsibilities"] = context.get("active_responsibilities", [])
    result["active_responsibilities_status"] = context.get("active_responsibilities_status")
    result["active_responsibilities_truncated"] = bool(context.get("active_responsibilities_truncated", False))
    result["assigned_open_loops"] = context.get("assigned_open_loops", [])
    result["assigned_open_loops_status"] = context.get("assigned_open_loops_status")
    result["assigned_open_loops_truncated"] = bool(context.get("assigned_open_loops_truncated", False))
    return result
