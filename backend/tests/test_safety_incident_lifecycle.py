import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.core.safety_enums import SafetyEventType
from app.services.safety_incident_lifecycle import (
    JOURNAL_PREFIX,
    _decode,
    list_incidents,
    validate_hazard_mitigation,
    validate_residual_risk_review,
    validate_supervision_review,
    hazard_resolution_block_reason,
    follow_up_source_block_reason,
    incident_follow_up_resolution_block_reason,
    incident_resolution_block_reason,
    build_incident_recurrence,
    validate_follow_up_creation,
    validate_follow_up_status_change,
    validate_follow_up_reassignment,
    validate_incident_assignment,
    validate_incident_creation,
    validate_status_change,
)


def _event(action, *, incident_id="incident-1", payload=None, minute=0):
    data = {"action": action, **(payload or {})}
    event_type = (
        SafetyEventType.ESCALATION_CREATED if action == "created"
        else SafetyEventType.ESCALATION_RESOLVED
        if action == "status_changed" and data.get("status") in {"resolved", "dismissed"}
        else SafetyEventType.HUMAN_REVIEW_REQUESTED
    )
    return SimpleNamespace(
        id=f"event-{minute}", event_type=event_type, person_id="person-1",
        subject_type="safety_incident", subject_id=incident_id,
        description=JOURNAL_PREFIX + json.dumps(data),
        timestamp=datetime(2026, 12, 1, 12, minute, tzinfo=timezone.utc),
        created_by_caregiver_id="caregiver-1",
    )


class _Query:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def all(self):
        return self.rows


class _DB:
    def __init__(self, rows):
        self.rows = rows

    def query(self, model):
        from app.models.safety import SafetyEventModel
        return _Query(self.rows if model is SafetyEventModel else [])


def test_incident_projection_replays_append_only_lifecycle():
    rows = [
        _event("created", payload={
            "category": "environmental_hazard",
            "summary": "Loose rug beside the bathroom",
            "event_occurred_at": None,
            "event_time_precision": "unknown",
            "evidence_ids": ["evidence-1"],
        }, minute=0),
        _event("hazard_mitigation_recorded", payload={
            "mitigation": {"action_taken": "Rug removed", "status": "reported_complete"},
        }, minute=1),
        _event("status_changed", payload={
            "status": "monitoring", "resolution_note": None,
        }, minute=2),
    ]
    result = list_incidents(_DB(rows), "person-1")
    assert len(result) == 1
    incident = result[0]
    assert incident["status"] == "monitoring"
    assert incident["hazard_mitigation"]["status"] == "reported_complete"
    assert incident["resolution_note"] is None
    assert len(incident["history"]) == 3


def test_orphan_update_does_not_create_incident():
    result = list_incidents(
        _DB([_event("status_changed", payload={"status": "resolved"})]),
        "person-1",
    )
    assert result == []


def test_creation_requires_valid_category_and_keeps_unknown_time_unknown():
    value = validate_incident_creation({
        "category": "fall_or_near_fall",
        "summary": "Caregiver reports a fall beside the bed",
    })
    assert value["event_occurred_at"] is None
    assert value["event_time_precision"] == "unknown"
    assert value["reporter_kind"] == "unsure"
    assert value["reporter_label"] is None
    named_reporter = validate_incident_creation({
        "category": "fall_or_near_fall",
        "summary": "A family member reported a fall",
        "reporter_kind": "family_member",
        "reporter_label": "Aunt Mary",
    })
    assert named_reporter["reporter_kind"] == "family_member"
    assert named_reporter["reporter_label"] == "Aunt Mary"
    with pytest.raises(ValueError):
        validate_incident_creation({"category": "fall", "summary": "Invalid category"})


def test_status_transition_requires_explicit_resolution_note():
    with pytest.raises(ValueError):
        validate_status_change("open", {"status": "resolved"})
    value = validate_status_change(
        "open", {"status": "resolved", "resolution_note": "Caregiver reviewed follow-up"},
    )
    assert value["status"] == "resolved"
    with pytest.raises(ValueError):
        validate_status_change("resolved", {"status": "monitoring"})


def test_resolved_incident_can_only_reopen_through_explicit_transition():
    value = validate_status_change("resolved", {"status": "open"})
    assert value["status"] == "open"


def test_hazard_cannot_be_marked_verified_without_note_and_linked_evidence():
    with pytest.raises(ValueError):
        validate_hazard_mitigation({
            "action_taken": "Repaired handrail",
            "status": "verified_complete",
            "verification_note": "Checked",
        })
    value = validate_hazard_mitigation({
        "action_taken": "Repaired handrail",
        "status": "verified_complete",
        "verification_note": "Caregiver checked the repaired handrail",
        "evidence_ids": ["evidence-2"],
    })
    assert value["mitigation"]["verification_evidence_ids"] == ["evidence-2"]


def test_reported_complete_is_not_equivalent_to_verified_complete():
    value = validate_hazard_mitigation({
        "action_taken": "Removed loose rug",
        "status": "reported_complete",
    })
    assert value["mitigation"]["status"] == "reported_complete"
    assert value["mitigation"]["verification_evidence_ids"] == []


def test_incident_journal_payload_decoder_rejects_unrelated_event():
    event = SimpleNamespace(subject_type="ordinary_safety_event", description=JOURNAL_PREFIX + "{}")
    assert _decode(event) is None


def test_active_safety_incidents_emit_review_candidates_without_changing_support_or_creating_handoffs():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals

    result = build_incident_downstream_signals([
        {
            "id": "fall-1", "category": "fall_or_near_fall",
            "status": "open", "evidence_ids": ["evidence-1"],
            "source_review_state": "linked_sources_current",
        },
        {
            "id": "hazard-1", "category": "environmental_hazard",
            "status": "monitoring", "evidence_ids": [],
            "source_review_state": "no_linked_source",
        },
        {
            "id": "closed-1", "category": "wandering_or_getting_lost",
            "status": "resolved", "evidence_ids": ["evidence-2"],
            "source_review_state": "linked_sources_current",
        },
    ])
    assert [item["incident_id"] for item in result["adaptation_review_candidates"]] == ["fall-1"]
    assert {item["incident_id"] for item in result["coordination_follow_up_candidates"]} == {"fall-1", "hazard-1"}
    assert result["automatic_adaptation_changes"] == 0
    assert result["automatic_handoffs_created"] == 0
    assert result["adaptation_review_candidates"][0]["support_requirement_changed"] is False


def test_incident_event_time_must_be_valid_iso8601_and_never_falls_back_to_recorded_time():
    with pytest.raises(ValueError):
        validate_incident_creation({
            "category": "fall_or_near_fall",
            "summary": "Caregiver reports a fall",
            "event_occurred_at": "sometime last week",
            "event_time_precision": "approximate",
        })
    value = validate_incident_creation({
        "category": "fall_or_near_fall",
        "summary": "Caregiver reports a fall",
        "event_occurred_at": "2026-12-02",
        "event_time_precision": "date_only",
    })
    assert value["event_occurred_at"] == "2026-12-02"



def test_supervision_review_preserves_unknowns_and_reporter_provenance():
    review = validate_supervision_review({
        "supervision_need": "unknown",
        "coverage_status": "unknown",
        "left_alone_outcome": "unknown",
    }, "caregiver-7")["review"]
    assert review["supervision_need"] == "unknown"
    assert review["coverage_status"] == "unknown"
    assert review["left_alone_outcome"] == "unknown"
    assert review["reported_by_caregiver_id"] == "caregiver-7"
    assert review["review_status"] == "caregiver_report_not_independently_verified"
    assert review["event_occurred_at"] is None


def test_supervision_review_rejects_unbounded_duration_and_inconsistent_event_time():
    with pytest.raises(ValueError):
        validate_supervision_review({
            "supervision_need": "continuous_presence",
            "coverage_status": "gap",
            "left_alone_outcome": "unsafe_situation_reported",
            "exposure_duration_minutes": 20000,
        }, "caregiver-7")
    with pytest.raises(ValueError):
        validate_supervision_review({
            "supervision_need": "periodic_check_ins",
            "coverage_status": "confirmed",
            "left_alone_outcome": "concern_reported",
            "event_occurred_at": "2026-12-02",
            "event_time_precision": "unknown",
        }, "caregiver-7")


def test_supervision_gap_emits_review_candidates_not_automatic_care_changes():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals

    signals = build_incident_downstream_signals([{
        "id": "supervision-incident",
        "category": "other_unsafe_situation",
        "status": "under_review",
        "evidence_ids": ["evidence-9"],
        "source_review_state": "linked_sources_current",
        "supervision_reviews": [{
            "supervision_need": "continuous_presence",
            "coverage_status": "gap",
            "left_alone_outcome": "unsafe_situation_reported",
            "review_status": "caregiver_report_not_independently_verified",
        }],
    }])
    assert len(signals["adaptation_review_candidates"]) == 1
    assert signals["adaptation_review_candidates"][0]["latest_supervision_review"]["coverage_status"] == "gap"
    assert signals["coordination_follow_up_candidates"][0]["supervision_coverage_review_required"] is True
    assert signals["automatic_adaptation_changes"] == 0
    assert signals["automatic_handoffs_created"] == 0


def test_supervision_review_is_replayed_and_its_sources_remain_linked():
    rows = [
        _event("created", payload={
            "category": "supervision_or_left_alone",
            "summary": "Caregiver reports difficulty covering overnight supervision",
            "event_occurred_at": None,
            "event_time_precision": "unknown",
            "evidence_ids": [],
        }, minute=0),
        _event("supervision_review_recorded", payload={
            "review": {
                "supervision_need": "continuous_presence",
                "coverage_status": "gap",
                "left_alone_outcome": "unsafe_situation_reported",
                "evidence_ids": ["evidence-supervision-1"],
                "reported_by_caregiver_id": "caregiver-1",
                "review_status": "caregiver_report_not_independently_verified",
            },
        }, minute=1),
    ]
    incident = list_incidents(_DB(rows), "person-1")[0]
    assert incident["supervision_reviews"][0]["coverage_status"] == "gap"
    assert incident["evidence_ids"] == ["evidence-supervision-1"]
    assert incident["source_review_state"] == "review_required"


def test_same_window_supervision_disagreement_is_preserved_without_selecting_a_winner():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals

    signals = build_incident_downstream_signals([{
        "id": "supervision-conflict",
        "category": "supervision_or_left_alone",
        "status": "under_review",
        "evidence_ids": [],
        "supervision_reviews": [
            {
                "supervision_need": "continuous_presence",
                "coverage_status": "gap",
                "left_alone_outcome": "unsafe_situation_reported",
                "reported_by_caregiver_id": "caregiver-a",
                "event_occurred_at": "2026-12-01T20:00:00+00:00",
                "event_time_precision": "exact",
            },
            {
                "supervision_need": "periodic_check_ins",
                "coverage_status": "confirmed",
                "left_alone_outcome": "no_concern_reported",
                "reported_by_caregiver_id": "caregiver-b",
                "event_occurred_at": "2026-12-01T21:00:00+01:00",
                "event_time_precision": "exact",
            },
        ],
    }])
    assert len(signals["supervision_report_variances"]) == 1
    variance = signals["supervision_report_variances"][0]
    assert variance["status"] == "caregiver_reports_differ_review_required"
    assert variance["automatic_winner_selected"] is False
    assert variance["care_plan_changed"] is False
    assert set(variance["differences"]) == {
        "supervision_need", "coverage_status", "left_alone_outcome",
    }


def test_supervision_reports_without_comparable_event_time_are_not_declared_conflicting():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals

    signals = build_incident_downstream_signals([{
        "id": "unknown-time",
        "category": "supervision_or_left_alone",
        "status": "open",
        "evidence_ids": [],
        "supervision_reviews": [
            {"supervision_need": "continuous_presence", "coverage_status": "gap",
             "left_alone_outcome": "unsafe_situation_reported", "reported_by_caregiver_id": "a",
             "event_occurred_at": None, "event_time_precision": "unknown"},
            {"supervision_need": "periodic_check_ins", "coverage_status": "confirmed",
             "left_alone_outcome": "no_concern_reported", "reported_by_caregiver_id": "b",
             "event_occurred_at": None, "event_time_precision": "unknown"},
        ],
    }])
    assert signals["supervision_report_variances"] == []



def test_incident_assignment_requires_same_record_validation_at_api_and_explained_unassignment():
    assigned = validate_incident_assignment({
        "caregiver_id": "caregiver-2",
        "assignment_note": "Caregiver agreed to follow up on the reported overnight gap.",
    })
    assert assigned["assigned_to"] == "caregiver-2"
    assert assigned["action"] == "assignment_changed"
    with pytest.raises(ValueError):
        validate_incident_assignment({"caregiver_id": None})
    cleared = validate_incident_assignment({
        "caregiver_id": None,
        "assignment_note": "Previous owner is no longer available.",
    })
    assert cleared["assigned_to"] is None


def test_incident_assignment_is_replayed_as_history_not_erased():
    rows = [
        _event("created", payload={
            "category": "fall_or_near_fall",
            "summary": "Reported near-fall",
            "event_occurred_at": None,
            "event_time_precision": "unknown",
            "evidence_ids": [],
        }, minute=0),
        _event("assignment_changed", payload={
            "assigned_to": "caregiver-2",
            "assignment_note": "Agreed to check the handrail.",
        }, minute=1),
    ]
    incident = list_incidents(_DB(rows), "person-1")[0]
    assert incident["assigned_to"] == "caregiver-2"
    assert incident["assignment_note"] == "Agreed to check the handrail."
    assert incident["history"][-1]["action"] == "assignment_changed"


def test_overlapping_supervision_windows_surface_conflicting_coverage_without_winner():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals

    signals = build_incident_downstream_signals([{
        "id": "window-conflict",
        "category": "supervision_or_left_alone",
        "status": "under_review",
        "evidence_ids": [],
        "supervision_reviews": [
            {
                "supervision_need": "continuous_presence",
                "coverage_status": "gap",
                "left_alone_outcome": "unsafe_situation_reported",
                "reported_by_caregiver_id": "caregiver-a",
                "coverage_window_start": "2026-12-01T18:00:00+00:00",
                "coverage_window_end": "2026-12-01T22:00:00+00:00",
            },
            {
                "supervision_need": "periodic_check_ins",
                "coverage_status": "confirmed",
                "left_alone_outcome": "no_concern_reported",
                "reported_by_caregiver_id": "caregiver-b",
                "coverage_window_start": "2026-12-01T20:00:00+02:00",
                "coverage_window_end": "2026-12-02T01:00:00+02:00",
            },
        ],
    }])
    variances = signals["supervision_report_variances"]
    assert len(variances) == 1
    assert variances[0]["overlap_start"] == "2026-12-01T18:00:00+00:00"
    assert variances[0]["overlap_end"] == "2026-12-01T22:00:00+00:00"
    assert variances[0]["automatic_winner_selected"] is False


def test_non_overlapping_supervision_windows_are_not_conflicts():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals

    signals = build_incident_downstream_signals([{
        "id": "separate-windows",
        "category": "supervision_or_left_alone",
        "status": "under_review",
        "evidence_ids": [],
        "supervision_reviews": [
            {"supervision_need": "continuous_presence", "coverage_status": "gap",
             "left_alone_outcome": "unsafe_situation_reported", "reported_by_caregiver_id": "a",
             "coverage_window_start": "2026-12-01T08:00:00+00:00",
             "coverage_window_end": "2026-12-01T10:00:00+00:00"},
            {"supervision_need": "periodic_check_ins", "coverage_status": "confirmed",
             "left_alone_outcome": "no_concern_reported", "reported_by_caregiver_id": "b",
             "coverage_window_start": "2026-12-01T10:00:00+00:00",
             "coverage_window_end": "2026-12-01T12:00:00+00:00"},
        ],
    }])
    assert signals["supervision_report_variances"] == []


def test_supervision_coverage_window_requires_two_aware_ordered_timestamps():
    with pytest.raises(ValueError):
        validate_supervision_review({
            "coverage_window_start": "2026-12-01T08:00:00",
            "coverage_window_end": "2026-12-01T10:00:00+00:00",
        }, "caregiver-1")
    with pytest.raises(ValueError):
        validate_supervision_review({
            "coverage_window_start": "2026-12-01T11:00:00+00:00",
            "coverage_window_end": "2026-12-01T10:00:00+00:00",
        }, "caregiver-1")


def test_corrected_supervision_report_remains_in_history_but_no_longer_drives_current_signal():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals

    signals = build_incident_downstream_signals([{
        "id": "corrected-supervision",
        "category": "supervision_or_left_alone",
        "status": "under_review",
        "evidence_ids": [],
        "supervision_reviews": [
            {
                "review_id": "review-old",
                "supervision_need": "continuous_presence",
                "coverage_status": "gap",
                "left_alone_outcome": "unsafe_situation_reported",
                "reported_by_caregiver_id": "caregiver-a",
                "event_time_precision": "unknown",
            },
            {
                "review_id": "review-correction",
                "supersedes_review_id": "review-old",
                "supervision_need": "periodic_check_ins",
                "coverage_status": "confirmed",
                "left_alone_outcome": "no_concern_reported",
                "reported_by_caregiver_id": "caregiver-a",
                "event_time_precision": "unknown",
            },
        ],
    }])
    candidate = signals["adaptation_review_candidates"][0]
    assert candidate["latest_supervision_review"]["review_id"] == "review-correction"
    assert candidate["latest_supervision_review"]["coverage_status"] == "confirmed"
    assert candidate["latest_supervision_review"].get("supersedes_review_id") == "review-old"


def test_supervision_review_correction_requires_a_nonempty_prior_review_id():
    with pytest.raises(ValueError):
        validate_supervision_review({
            "supersedes_review_id": "   ",
            "coverage_status": "confirmed",
        }, "caregiver-a")


def test_hazard_resolution_requires_current_verification_evidence():
    verified = {
        "category": "environmental_hazard",
        "source_review_state": "linked_sources_current",
        "hazard_mitigation": {
            "status": "verified_complete",
            "verification_evidence_ids": ["evidence-current"],
        },
    }
    assert hazard_resolution_block_reason(verified) is None

    withdrawn = {
        **verified,
        "source_review_state": "review_required",
    }
    assert "sources need review" in hazard_resolution_block_reason(withdrawn)

    missing_evidence = {
        **verified,
        "hazard_mitigation": {"status": "verified_complete", "verification_evidence_ids": []},
    }
    assert "retain linked evidence" in hazard_resolution_block_reason(missing_evidence)

    reported_only = {
        **verified,
        "hazard_mitigation": {"status": "reported_complete", "verification_evidence_ids": ["evidence-current"]},
    }
    assert "requires verified mitigation" in hazard_resolution_block_reason(reported_only)


def test_incident_effective_evidence_includes_hazard_verification_sources():
    rows = [
        _event("created", payload={
            "category": "environmental_hazard",
            "summary": "Loose rug near bathroom",
            "event_occurred_at": None,
            "event_time_precision": "unknown",
            "evidence_ids": ["initial-report"],
        }, minute=0),
        _event("hazard_mitigation_recorded", payload={
            "mitigation": {
                "action_taken": "Rug removed",
                "status": "verified_complete",
                "verification_note": "Caregiver checked the walkway after removal",
                "verification_evidence_ids": ["verification-photo"],
            },
        }, minute=1),
    ]
    incident = list_incidents(_DB(rows), "person-1")[0]
    assert incident["evidence_ids"] == ["initial-report", "verification-photo"]
    assert incident["source_review_state"] == "review_required"


def test_superseded_supervision_report_evidence_is_not_in_current_effective_evidence_set():
    rows = [
        _event("created", payload={
            "category": "supervision_or_left_alone",
            "summary": "Overnight coverage concern",
            "event_occurred_at": None,
            "event_time_precision": "unknown",
            "evidence_ids": [],
        }, minute=0),
        _event("supervision_review_recorded", payload={
            "review": {
                "review_id": "review-old",
                "supervision_need": "continuous_presence",
                "coverage_status": "gap",
                "left_alone_outcome": "unsafe_situation_reported",
                "evidence_ids": ["old-report"],
            },
        }, minute=1),
        _event("supervision_review_recorded", payload={
            "review": {
                "review_id": "review-new",
                "supersedes_review_id": "review-old",
                "supervision_need": "periodic_check_ins",
                "coverage_status": "confirmed",
                "left_alone_outcome": "no_concern_reported",
                "evidence_ids": ["corrected-report"],
            },
        }, minute=2),
    ]
    incident = list_incidents(_DB(rows), "person-1")[0]
    assert incident["evidence_ids"] == ["corrected-report"]
    assert incident["current_supervision_reviews"][0]["review_id"] == "review-new"


def test_later_confirmed_supervision_window_does_not_erase_earlier_unresolved_gap():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals

    signals = build_incident_downstream_signals([{
        "id": "multiple-periods",
        "category": "other_unsafe_situation",
        "status": "monitoring",
        "evidence_ids": [],
        "current_supervision_reviews": [
            {"review_id": "night", "supervision_need": "continuous_presence",
             "coverage_status": "gap", "left_alone_outcome": "unsafe_situation_reported",
             "coverage_window_start": "2026-12-01T20:00:00+00:00",
             "coverage_window_end": "2026-12-02T06:00:00+00:00"},
            {"review_id": "day", "supervision_need": "periodic_check_ins",
             "coverage_status": "confirmed", "left_alone_outcome": "no_concern_reported",
             "coverage_window_start": "2026-12-02T08:00:00+00:00",
             "coverage_window_end": "2026-12-02T18:00:00+00:00"},
        ],
    }])
    candidate = signals["adaptation_review_candidates"][0]
    assert len(candidate["reported_supervision_gaps"]) == 1
    assert candidate["reported_supervision_gaps"][0]["review_id"] == "night"
    assert signals["coordination_follow_up_candidates"][0]["supervision_coverage_review_required"] is True


def test_safety_follow_up_requires_assignee_acceptance_before_work_starts():
    created = validate_follow_up_creation({
        "next_step": "Confirm the bathroom route is clear and record the check",
        "assigned_to": "caregiver-b",
        "due_at": "2026-12-08T09:00:00+00:00",
        "evidence_ids": ["evidence-1"],
    }, "caregiver-a")
    follow_up = created["follow_up"]
    assert follow_up["status"] == "awaiting_acceptance"
    with pytest.raises(ValueError):
        validate_follow_up_status_change(follow_up, {"status": "in_progress"}, "caregiver-b")
    accepted = validate_follow_up_status_change(
        follow_up, {"status": "accepted"}, "caregiver-b",
    )
    assert accepted["status"] == "accepted"


def test_safety_follow_up_completion_and_blocking_require_notes_and_assigned_owner():
    follow_up = {
        "follow_up_id": "follow-1",
        "status": "accepted",
        "assigned_to": "caregiver-b",
        "created_by_caregiver_id": "caregiver-a",
    }
    with pytest.raises(ValueError):
        validate_follow_up_status_change(follow_up, {"status": "completed"}, "caregiver-b")
    with pytest.raises(ValueError):
        validate_follow_up_status_change(follow_up, {"status": "blocked"}, "caregiver-a")
    completed = validate_follow_up_status_change(
        follow_up, {"status": "completed", "note": "The route was cleared and rechecked."},
        "caregiver-b",
    )
    assert completed["status"] == "completed"
    assert completed["updated_by_caregiver_id"] == "caregiver-b"


def test_unassigned_safety_follow_up_cannot_be_self_accepted_without_owner_assignment():
    follow_up = validate_follow_up_creation({
        "next_step": "Ask the family to agree who checks the entrance",
    }, "caregiver-a")["follow_up"]
    assert follow_up["status"] == "unassigned"
    with pytest.raises(ValueError):
        validate_follow_up_status_change(follow_up, {"status": "accepted"}, "caregiver-a")


def test_incident_journal_replays_follow_up_acceptance_and_completion():
    rows = [
        _event("created", payload={
            "category": "environmental_hazard",
            "summary": "Trip hazard at entrance",
            "event_occurred_at": None,
            "event_time_precision": "unknown",
            "evidence_ids": [],
        }, minute=0),
        _event("follow_up_recorded", payload={
            "follow_up": {
                "follow_up_id": "follow-1",
                "next_step": "Check the entrance after the mat is removed",
                "assigned_to": "caregiver-b",
                "status": "awaiting_acceptance",
                "evidence_ids": [],
                "created_by_caregiver_id": "caregiver-a",
            },
        }, minute=1),
        _event("follow_up_status_changed", payload={
            "follow_up_id": "follow-1", "status": "accepted",
            "updated_by_caregiver_id": "caregiver-b",
        }, minute=2),
        _event("follow_up_status_changed", payload={
            "follow_up_id": "follow-1", "status": "completed",
            "status_note": "Entrance checked and clear.",
            "updated_by_caregiver_id": "caregiver-b",
        }, minute=3),
    ]
    incident = list_incidents(_DB(rows), "person-1")[0]
    assert incident["follow_ups"][0]["status"] == "completed"
    assert incident["follow_ups"][0]["status_note"] == "Entrance checked and clear."


def test_coordination_signals_report_open_and_blocked_follow_ups_without_auto_completion():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals

    signals = build_incident_downstream_signals([{
        "id": "incident-follow-up",
        "category": "fall_or_near_fall",
        "status": "under_review",
        "evidence_ids": ["evidence-1"],
        "source_review_state": "linked_sources_current",
        "follow_ups": [
            {"follow_up_id": "f1", "status": "awaiting_acceptance"},
            {"follow_up_id": "f2", "status": "blocked"},
            {"follow_up_id": "f3", "status": "completed"},
        ],
    }])
    candidate = signals["coordination_follow_up_candidates"][0]
    assert candidate["open_follow_up_count"] == 2
    assert candidate["awaiting_follow_up_acceptance_count"] == 1
    assert candidate["blocked_follow_up_count"] == 1
    assert candidate["handoff_created"] is False


def test_safety_evidence_validators_reject_unhashable_ids_without_server_errors():
    with pytest.raises(ValueError):
        validate_hazard_mitigation({
            "action_taken": "Checked the entrance",
            "status": "verified_complete",
            "verification_note": "The area was checked",
            "evidence_ids": [{}],
        })
    with pytest.raises(ValueError):
        validate_supervision_review({
            "evidence_ids": [{}],
        }, "caregiver-a")
    with pytest.raises(ValueError):
        validate_follow_up_creation({
            "next_step": "Check the entrance",
            "assigned_to": "caregiver-b",
            "evidence_ids": [{}],
        }, "caregiver-a")


def test_incident_journal_decoder_ignores_malformed_follow_up_evidence_ids():
    event = _event("follow_up_recorded", payload={
        "follow_up": {
            "follow_up_id": "bad-follow-up",
            "next_step": "Check the entrance",
            "assigned_to": "caregiver-b",
            "status": "awaiting_acceptance",
            "created_by_caregiver_id": "caregiver-a",
            "evidence_ids": [{}],
        },
    })
    assert _decode(event) is None


def test_safety_follow_up_reassignment_requires_new_owner_and_reason():
    follow_up = {
        "follow_up_id": "follow-reassign",
        "status": "awaiting_acceptance",
        "assigned_to": "caregiver-b",
    }
    with pytest.raises(ValueError):
        validate_follow_up_reassignment(
            follow_up, {"assigned_to": "caregiver-c"}, "caregiver-a",
        )
    with pytest.raises(ValueError):
        validate_follow_up_reassignment(
            follow_up, {"assigned_to": "caregiver-b", "assignment_note": "Same owner"}, "caregiver-a",
        )
    result = validate_follow_up_reassignment(
        follow_up,
        {"assigned_to": "caregiver-c", "assignment_note": "Previous owner no longer has access."},
        "caregiver-a",
    )
    assert result["action"] == "follow_up_reassigned"
    assert result["assigned_to"] == "caregiver-c"


def test_incident_replay_reassignment_resets_follow_up_to_awaiting_acceptance():
    rows = [
        _event("created", payload={
            "category": "fall_or_near_fall", "summary": "Near fall",
            "event_occurred_at": None, "event_time_precision": "unknown", "evidence_ids": [],
        }, minute=0),
        _event("follow_up_recorded", payload={
            "follow_up": {
                "follow_up_id": "follow-reassign",
                "next_step": "Check the hallway",
                "assigned_to": "caregiver-b",
                "status": "awaiting_acceptance",
                "evidence_ids": [],
                "created_by_caregiver_id": "caregiver-a",
            },
        }, minute=1),
        _event("follow_up_status_changed", payload={
            "follow_up_id": "follow-reassign", "status": "accepted",
            "updated_by_caregiver_id": "caregiver-b",
        }, minute=2),
        _event("follow_up_reassigned", payload={
            "follow_up_id": "follow-reassign",
            "assigned_to": "caregiver-c",
            "assignment_note": "Previous owner is no longer available.",
            "updated_by_caregiver_id": "caregiver-a",
        }, minute=3),
    ]
    incident = list_incidents(_DB(rows), "person-1")[0]
    assert incident["follow_ups"][0]["assigned_to"] == "caregiver-c"
    assert incident["follow_ups"][0]["status"] == "awaiting_acceptance"
    assert incident["follow_ups"][0]["assignment_note"] == "Previous owner is no longer available."


def test_coordination_signals_surface_ineligible_follow_up_owner():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals

    signals = build_incident_downstream_signals([{
        "id": "incident-owner-revoked",
        "category": "fall_or_near_fall",
        "status": "under_review",
        "evidence_ids": [],
        "source_review_state": "linked_sources_current",
        "follow_ups": [{
            "follow_up_id": "follow-1",
            "status": "awaiting_acceptance",
            "owner_access_status": "inactive_or_ineligible",
        }],
    }])
    candidate = signals["coordination_follow_up_candidates"][0]
    assert candidate["ineligible_follow_up_owner_count"] == 1
    assert candidate["follow_up_owner_reassignment_required"] is True


def test_invalid_creation_event_surfaces_integrity_placeholder_instead_of_empty_history():
    invalid = _event("created", payload={
        "category": "fall_or_near_fall",
        "summary": "Caregiver reported a fall",
        "event_occurred_at": None,
        "event_time_precision": "unknown",
        "evidence_ids": [],
    }, minute=0)
    invalid.event_type = SafetyEventType.HUMAN_REVIEW_REQUESTED
    incidents = list_incidents(_DB([invalid]), "person-1")
    assert len(incidents) == 1
    assert incidents[0]["category"] == "unknown"
    assert incidents[0]["journal_integrity_status"] == "review_required"
    assert incidents[0]["journal_integrity_warning_count"] == 1
    assert "could not be fully read" in incidents[0]["summary"]


def test_invalid_event_after_valid_creation_marks_incident_history_incomplete():
    created = _event("created", payload={
        "category": "fall_or_near_fall",
        "summary": "Caregiver reported a near-fall",
        "event_occurred_at": None,
        "event_time_precision": "unknown",
        "evidence_ids": [],
    }, minute=0)
    invalid_update = _event("status_changed", payload={
        "status": "monitoring",
        "resolution_note": None,
    }, minute=1)
    invalid_update.event_type = SafetyEventType.ESCALATION_CREATED
    incidents = list_incidents(_DB([created, invalid_update]), "person-1")
    assert incidents[0]["status"] == "open"
    assert incidents[0]["journal_integrity_status"] == "review_required"
    assert incidents[0]["journal_integrity_warning_count"] == 1
    assert any(item["action"] == "journal_integrity_warning" for item in incidents[0]["history"])


def test_orphan_safety_update_is_not_silently_discarded():
    orphan = _event("status_changed", payload={
        "status": "monitoring",
        "resolution_note": None,
    }, minute=0)
    incidents = list_incidents(_DB([orphan]), "person-1")
    assert len(incidents) == 1
    assert incidents[0]["category"] == "unknown"
    assert incidents[0]["journal_integrity_status"] == "review_required"
def incident_follow_ups_closed(incident):
    return incident_follow_up_resolution_block_reason(incident) is None




def test_incident_cannot_be_resolved_or_dismissed_while_follow_ups_are_open():
    incident = {
        "follow_ups": [
            {"follow_up_id": "f1", "status": "completed"},
            {"follow_up_id": "f2", "status": "awaiting_acceptance"},
            {"follow_up_id": "f3", "status": "blocked"},
        ],
    }
    reason = incident_follow_up_resolution_block_reason(incident)
    assert reason is not None
    assert "2 safety follow-up(s) are still open" in reason
    assert incident_follow_ups_closed({
        "follow_ups": [
            {"status": "completed"},
            {"status": "cancelled"},
        ],
    }) is True


def test_incident_recurrence_never_treats_recorder_as_original_reporter():
    patterns = build_incident_recurrence([
        {
            "id": "fall-recorded-by-caregiver",
            "category": "fall_or_near_fall",
            "summary": "Caregiver entered a report on behalf of a family member",
            "event_occurred_at": "2026-12-01",
            "event_time_precision": "date_only",
            "status": "open",
            "source_review_state": "linked_sources_current",
            "journal_integrity_status": "current",
            "created_by_caregiver_id": "recorder-1",
            "created_by_label": "Caregiver who entered the report",
            "reported_by_caregiver_id": None,
            "reported_by_label": None,
        }
    ])
    record = patterns[0]["records"][0]
    assert record["reported_by_caregiver_id"] is None
    assert record["reported_by_label"] is None


def test_incident_recurrence_uses_only_explicit_reporter_metadata():
    patterns = build_incident_recurrence([
        {
            "id": "fall-reported-by-family",
            "category": "fall_or_near_fall",
            "summary": "Family member reported a fall",
            "event_occurred_at": "2026-12-01",
            "event_time_precision": "date_only",
            "status": "open",
            "source_review_state": "linked_sources_current",
            "journal_integrity_status": "current",
            "created_by_caregiver_id": "recorder-1",
            "created_by_label": "Caregiver who entered the report",
            "reported_by_caregiver_id": None,
            "reported_by_label": "Aunt Mary",
        }
    ])
    record = patterns[0]["records"][0]
    assert record["reported_by_caregiver_id"] is None
    assert record["reported_by_label"] == "Aunt Mary"


def test_incident_recurrence_counts_distinct_event_days_not_incident_count():
    patterns = build_incident_recurrence([
        {
            "id": "fall-a", "category": "fall_or_near_fall",
            "summary": "First report", "event_occurred_at": "2026-12-01",
            "event_time_precision": "date_only", "status": "open",
            "source_review_state": "linked_sources_current", "journal_integrity_status": "current",
        },
        {
            "id": "fall-b", "category": "fall_or_near_fall",
            "summary": "Second caregiver report of same day", "event_occurred_at": "2026-12-01",
            "event_time_precision": "date_only", "status": "monitoring",
            "source_review_state": "linked_sources_current", "journal_integrity_status": "current",
        },
        {
            "id": "fall-c", "category": "fall_or_near_fall",
            "summary": "Later report", "event_occurred_at": "2026-12-03T10:00:00+00:00",
            "event_time_precision": "exact", "status": "under_review",
            "source_review_state": "review_required", "journal_integrity_status": "current",
        },
    ])
    fall = patterns[0]
    assert fall["incident_count"] == 3
    assert fall["distinct_event_days"] == 2
    assert fall["recurrence_status"] == "repeated_on_distinct_days"
    assert fall["caregiver_review_required"] is True
    assert fall["recorded_time_used_as_event_time"] is False
    assert fall["records"][0]["incident_id"] == "fall-c"


def test_incident_recurrence_does_not_promote_approximate_or_unknown_dates():
    patterns = build_incident_recurrence([
        {
            "id": "wandering-a", "category": "wandering_or_getting_lost",
            "summary": "Approximate report", "event_occurred_at": "2026-12-01",
            "event_time_precision": "approximate", "status": "open",
            "source_review_state": "no_linked_source", "journal_integrity_status": "current",
        },
        {
            "id": "wandering-b", "category": "wandering_or_getting_lost",
            "summary": "Unknown event time", "event_occurred_at": None,
            "event_time_precision": "unknown", "status": "monitoring",
            "source_review_state": "no_linked_source", "journal_integrity_status": "current",
        },
        {
            "id": "integrity-placeholder", "category": "unknown",
            "summary": "Unreadable", "event_occurred_at": None,
            "event_time_precision": "unknown", "status": "under_review",
        },
    ])
    assert len(patterns) == 1
    assert patterns[0]["incident_count"] == 2
    assert patterns[0]["distinct_event_days"] == 0
    assert patterns[0]["recurrence_status"] == "event_time_unknown"
    assert patterns[0]["event_date_unknown_count"] == 2
    assert patterns[0]["caregiver_review_required"] is False


def test_unresolved_home_hazards_and_injuries_request_support_review_without_changing_support():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals

    signals = build_incident_downstream_signals([
        {"id": "hazard", "category": "environmental_hazard", "status": "open",
         "evidence_ids": [], "source_review_state": "no_linked_source"},
        {"id": "injury", "category": "injury_or_physical_harm", "status": "under_review",
         "evidence_ids": ["evidence-1"], "source_review_state": "linked_sources_current"},
    ])
    assert {item["incident_id"] for item in signals["adaptation_review_candidates"]} == {"hazard", "injury"}
    assert all(item["support_requirement_changed"] is False for item in signals["adaptation_review_candidates"])
    assert signals["automatic_adaptation_changes"] == 0


def test_supervision_gap_requires_a_completed_follow_up_linked_to_that_exact_report():
    review = {
        "review_id": "supervision-review-1",
        "supervision_need": "continuous_presence",
        "coverage_status": "gap",
        "left_alone_outcome": "unsafe_situation_reported",
        "reported_by_caregiver_id": "caregiver-a",
    }
    incident = {
        "id": "incident-supervision",
        "category": "supervision_or_left_alone",
        "status": "monitoring",
        "source_review_state": "linked_sources_current",
        "journal_integrity_status": "current",
        "current_supervision_reviews": [review],
        "follow_ups": [],
    }
    assert "linked to that specific report" in incident_resolution_block_reason(incident)
    incident["follow_ups"] = [{
        "follow_up_id": "follow-up-1",
        "related_supervision_review_id": "another-review",
        "status": "completed",
    }]
    assert "linked to that specific report" in incident_resolution_block_reason(incident)
    incident["follow_ups"][0]["related_supervision_review_id"] = "supervision-review-1"
    assert incident_resolution_block_reason(incident) is None


def test_incident_resolution_blocks_conflicting_supervision_reports_and_stale_sources():
    incident = {
        "id": "incident-conflict",
        "category": "supervision_or_left_alone",
        "status": "under_review",
        "source_review_state": "linked_sources_current",
        "journal_integrity_status": "current",
        "current_supervision_reviews": [
            {
                "review_id": "a", "reported_by_caregiver_id": "caregiver-a",
                "supervision_need": "continuous_presence", "coverage_status": "gap",
                "left_alone_outcome": "unsafe_situation_reported",
                "event_occurred_at": "2026-12-01T20:00:00+00:00",
                "event_time_precision": "exact",
            },
            {
                "review_id": "b", "reported_by_caregiver_id": "caregiver-b",
                "supervision_need": "periodic_check_ins", "coverage_status": "confirmed",
                "left_alone_outcome": "no_concern_reported",
                "event_occurred_at": "2026-12-01T21:00:00+01:00",
                "event_time_precision": "exact",
            },
        ],
        "follow_ups": [],
    }
    assert "differ for an overlapping supervision period" in incident_resolution_block_reason(incident)
    incident["current_supervision_reviews"] = []
    incident["source_review_state"] = "review_required"
    assert "evidence needs review" in incident_resolution_block_reason(incident)


def test_incident_journal_decoder_rejects_unhashable_supervision_supersession_references():
    event = _event("supervision_review_recorded", payload={
        "review": {
            "review_id": "review-2",
            "supersedes_review_id": {"not": "an id"},
            "supervision_need": "continuous_presence",
            "coverage_status": "gap",
            "left_alone_outcome": "unsafe_situation_reported",
            "evidence_ids": [],
        },
    })
    assert _decode(event) is None


def test_superseded_supervision_gap_does_not_block_resolution_when_current_review_set_is_empty():
    incident = {
        "id": "incident-corrected",
        "category": "supervision_or_left_alone",
        "status": "monitoring",
        "source_review_state": "linked_sources_current",
        "journal_integrity_status": "current",
        "supervision_reviews": [{
            "review_id": "old-gap",
            "supervision_need": "continuous_presence",
            "coverage_status": "gap",
            "left_alone_outcome": "unsafe_situation_reported",
        }],
        "current_supervision_reviews": [],
        "follow_ups": [],
    }
    assert incident_resolution_block_reason(incident) is None


def test_environmental_hazard_resolution_requires_verified_current_mitigation_evidence():
    incident = {
        "id": "hazard-resolution",
        "category": "environmental_hazard",
        "status": "monitoring",
        "source_review_state": "linked_sources_current",
        "journal_integrity_status": "current",
        "hazard_mitigation": {
            "status": "reported_complete",
            "verification_evidence_ids": [],
        },
        "follow_ups": [],
    }
    assert "verified mitigation" in incident_resolution_block_reason(incident)
    incident["hazard_mitigation"] = {
        "status": "verified_complete",
        "verification_evidence_ids": ["evidence-1"],
    }
    incident["source_review_state"] = "review_required"
    assert "evidence needs review" in incident_resolution_block_reason(incident)
    incident["source_review_state"] = "linked_sources_current"
    assert incident_resolution_block_reason(incident) is None


def test_supervision_conflicts_use_overlapping_observation_windows_not_nearby_recorded_times():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals

    base = {
        "id": "window-conflict",
        "category": "supervision_or_left_alone",
        "status": "under_review",
        "evidence_ids": [],
        "supervision_reviews": [
            {
                "review_id": "window-a",
                "supervision_need": "continuous_presence",
                "coverage_status": "gap",
                "left_alone_outcome": "unsafe_situation_reported",
                "reported_by_caregiver_id": "caregiver-a",
                "coverage_window_start": "2026-12-01T20:00:00+00:00",
                "coverage_window_end": "2026-12-02T02:00:00+00:00",
            },
            {
                "review_id": "window-b",
                "supervision_need": "periodic_check_ins",
                "coverage_status": "confirmed",
                "left_alone_outcome": "no_concern_reported",
                "reported_by_caregiver_id": "caregiver-b",
                "coverage_window_start": "2026-12-02T00:00:00+00:00",
                "coverage_window_end": "2026-12-02T06:00:00+00:00",
            },
        ],
    }
    signals = build_incident_downstream_signals([base])
    variance = signals["supervision_report_variances"][0]
    assert variance["comparison_basis"] == "overlapping_coverage_windows"
    assert variance["overlap_start"] == "2026-12-02T00:00:00+00:00"
    assert set(variance["review_ids"]) == {"window-a", "window-b"}
    assert variance["automatic_winner_selected"] is False

    base["supervision_reviews"][1]["coverage_window_start"] = "2026-12-02T03:00:00+00:00"
    signals = build_incident_downstream_signals([base])
    assert signals["supervision_report_variances"] == []


def test_exact_event_inside_another_caregivers_supervision_window_is_comparable():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals

    signals = build_incident_downstream_signals([{
        "id": "point-in-window",
        "category": "supervision_or_left_alone",
        "status": "open",
        "evidence_ids": [],
        "supervision_reviews": [
            {
                "review_id": "window",
                "supervision_need": "continuous_presence",
                "coverage_status": "gap",
                "left_alone_outcome": "unsafe_situation_reported",
                "reported_by_caregiver_id": "caregiver-a",
                "coverage_window_start": "2026-12-01T20:00:00+00:00",
                "coverage_window_end": "2026-12-02T06:00:00+00:00",
            },
            {
                "review_id": "point",
                "supervision_need": "periodic_check_ins",
                "coverage_status": "confirmed",
                "left_alone_outcome": "no_concern_reported",
                "reported_by_caregiver_id": "caregiver-b",
                "event_occurred_at": "2026-12-02T01:00:00+00:00",
                "event_time_precision": "exact",
            },
        ],
    }])
    assert signals["supervision_report_variances"][0]["comparison_basis"] == "event_time_within_coverage_window"


def test_date_only_supervision_reports_compare_only_on_the_same_explicit_date():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals

    reviews = [
        {
            "review_id": "date-a", "supervision_need": "continuous_presence",
            "coverage_status": "gap", "left_alone_outcome": "unsafe_situation_reported",
            "reported_by_caregiver_id": "caregiver-a",
            "event_occurred_at": "2026-12-01", "event_time_precision": "date_only",
        },
        {
            "review_id": "date-b", "supervision_need": "periodic_check_ins",
            "coverage_status": "confirmed", "left_alone_outcome": "no_concern_reported",
            "reported_by_caregiver_id": "caregiver-b",
            "event_occurred_at": "2026-12-01", "event_time_precision": "date_only",
        },
    ]
    signals = build_incident_downstream_signals([{
        "id": "date-conflict", "category": "supervision_or_left_alone",
        "status": "open", "evidence_ids": [], "supervision_reviews": reviews,
    }])
    assert signals["supervision_report_variances"][0]["comparison_basis"] == "same_reported_event_date"
    reviews[1]["event_occurred_at"] = "2026-12-02"
    signals = build_incident_downstream_signals([{
        "id": "different-date", "category": "supervision_or_left_alone",
        "status": "open", "evidence_ids": [], "supervision_reviews": reviews,
    }])
    assert signals["supervision_report_variances"] == []


def test_unreconciled_same_caregiver_supervision_reports_can_also_conflict():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals

    signals = build_incident_downstream_signals([{
        "id": "same-reporter-conflict",
        "category": "supervision_or_left_alone",
        "status": "under_review",
        "evidence_ids": [],
        "supervision_reviews": [
            {
                "review_id": "same-a",
                "supervision_need": "continuous_presence",
                "coverage_status": "gap",
                "left_alone_outcome": "unsafe_situation_reported",
                "reported_by_caregiver_id": "caregiver-a",
                "coverage_window_start": "2026-12-01T20:00:00+00:00",
                "coverage_window_end": "2026-12-02T06:00:00+00:00",
            },
            {
                "review_id": "same-b",
                "supervision_need": "periodic_check_ins",
                "coverage_status": "confirmed",
                "left_alone_outcome": "no_concern_reported",
                "reported_by_caregiver_id": "caregiver-a",
                "coverage_window_start": "2026-12-01T21:00:00+00:00",
                "coverage_window_end": "2026-12-02T05:00:00+00:00",
            },
        ],
    }])
    assert len(signals["supervision_report_variances"]) == 1
    assert signals["supervision_report_variances"][0]["automatic_winner_selected"] is False


def test_follow_up_with_withdrawn_or_blocked_evidence_cannot_be_accepted_or_completed():
    stale = {
        "follow_up_id": "follow-stale",
        "status": "awaiting_acceptance",
        "assigned_to": "caregiver-b",
        "source_review_state": "review_required",
    }
    assert "needs review" in follow_up_source_block_reason(stale)
    stale_for_transition = {
        **stale,
        "created_by_caregiver_id": "caregiver-a",
    }
    with pytest.raises(ValueError, match="needs review"):
        validate_follow_up_status_change(
            stale_for_transition, {"status": "accepted"}, "caregiver-b",
        )
    with pytest.raises(ValueError, match="needs review"):
        validate_follow_up_status_change(
            {**stale_for_transition, "status": "in_progress"},
            {"status": "completed", "note": "Tried to finish"},
            "caregiver-b",
        )
    assert follow_up_source_block_reason({
        "follow_up_id": "follow-no-source",
        "status": "awaiting_acceptance",
        "source_review_state": "no_linked_source",
    }) is None


def test_follow_up_with_no_evidence_is_not_blocked_by_source_reassessment():
    follow_up = {
        "follow_up_id": "follow-no-evidence",
        "evidence_ids": [],
        "source_review_state": "no_linked_source",
    }
    assert follow_up_source_block_reason(follow_up) is None


def test_residual_risk_review_requires_evidence_and_preserves_uncertainty():
    with pytest.raises(ValueError):
        validate_residual_risk_review({"outcome": "no_current_hazard_observed", "review_note": "Checked"}, "caregiver-1")
    review = validate_residual_risk_review({
        "outcome": "risk_reduced", "review_note": "The walkway is clearer, but the threshold remains uneven.",
        "evidence_ids": ["evidence-1"],
        "observation_window_start": "2026-12-01T09:00:00+00:00",
        "observation_window_end": "2026-12-02T09:00:00+00:00",
    }, "caregiver-1")["review"]
    assert review["outcome"] == "risk_reduced"
    assert review["risk_automatically_cleared"] is False
    assert review["reviewed_by_caregiver_id"] == "caregiver-1"


def test_residual_risk_review_rejects_naive_or_unbounded_observation_windows():
    with pytest.raises(ValueError):
        validate_residual_risk_review({
            "outcome": "risk_persists", "review_note": "Still present", "evidence_ids": ["e1"],
            "observation_window_start": "2026-12-01T09:00:00",
            "observation_window_end": "2026-12-02T09:00:00+00:00",
        }, "caregiver-1")
    with pytest.raises(ValueError):
        validate_residual_risk_review({
            "outcome": "risk_persists", "review_note": "Still present", "evidence_ids": ["e1"],
            "observation_window_start": "2026-10-01T09:00:00+00:00",
            "observation_window_end": "2026-12-02T09:00:00+00:00",
        }, "caregiver-1")


def test_residual_risk_review_is_replayed_and_retained_as_append_only_history():
    rows = [
        _event("created", payload={"category": "environmental_hazard", "summary": "Uneven threshold", "event_occurred_at": None, "event_time_precision": "unknown", "evidence_ids": []}, minute=0),
        _event("residual_risk_review_recorded", payload={"review": {
            "outcome": "risk_reduced", "review_note": "The mat was secured, but the threshold remains uneven.",
            "evidence_ids": ["evidence-2"], "reviewed_by_caregiver_id": "caregiver-1",
            "reviewed_at": "2026-12-01T12:01:00+00:00", "risk_automatically_cleared": False,
            "observation_window_start": None, "observation_window_end": None,
        }}, minute=1),
    ]
    incident = list_incidents(_DB(rows), "person-1")[0]
    assert incident["residual_risk_reviews"][0]["outcome"] == "risk_reduced"
    assert incident["status"] == "open"
    assert incident["history"][-1]["action"] == "residual_risk_review_recorded"


def test_journal_decoder_rejects_residual_risk_review_without_explicit_non_clearance():
    event = _event("residual_risk_review_recorded", payload={"review": {
        "outcome": "no_current_hazard_observed", "review_note": "Checked",
        "evidence_ids": ["evidence-1"], "reviewed_by_caregiver_id": "caregiver-1",
        "risk_automatically_cleared": True,
    }})
    assert _decode(event) is None


def test_residual_hazard_review_enriches_one_support_candidate_without_clearing_risk():
    from app.services.safety_incident_lifecycle import build_incident_downstream_signals
    result = build_incident_downstream_signals([{
        "id": "hazard-2", "category": "environmental_hazard", "status": "monitoring",
        "evidence_ids": ["base-evidence"], "source_review_state": "linked_sources_current",
        "residual_risk_reviews": [{
            "outcome": "risk_reduced", "review_note": "Threshold remains uneven",
            "evidence_ids": ["review-evidence"], "risk_automatically_cleared": False,
        }],
    }])
    candidates = [item for item in result["adaptation_review_candidates"] if item["incident_id"] == "hazard-2"]
    assert len(candidates) == 1
    assert set(candidates[0]["evidence_ids"]) == {"base-evidence", "review-evidence"}
    assert candidates[0]["latest_residual_risk_review"]["outcome"] == "risk_reduced"
    assert candidates[0]["support_requirement_changed"] is False
    assert result["automatic_adaptation_changes"] == 0
