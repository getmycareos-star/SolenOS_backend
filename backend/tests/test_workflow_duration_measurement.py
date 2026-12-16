from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.services.workflow_duration_measurement import pair_workflow_duration_events


def _event(event_id, name, at, *, version=1, instance="task-1"):
    return SimpleNamespace(
        id=event_id,
        event_name=name,
        workflow="daily_care",
        occurred_at=at,
        properties={
            "task_key": "record_daily_update",
            "task_instance_id": instance,
            "adaptation_version": version,
        },
    )


def test_pairs_only_one_unambiguous_same_version_start_and_completion():
    start = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
    events = [
        _event("complete", "workflow_completed", start + timedelta(seconds=90)),
        _event("start", "workflow_started", start),
        SimpleNamespace(
            id="malformed-timestamp",
            event_name="workflow_started",
            workflow="daily_care",
            occurred_at=None,
            properties={
                "task_key": "record_daily_update",
                "task_instance_id": "malformed",
                "adaptation_version": 1,
            },
        ),
    ]

    durations, truncated = pair_workflow_duration_events(events)

    assert truncated is False
    assert durations == {
        ("daily_care", "record_daily_update", 1): [
            (90, start, start + timedelta(seconds=90), "start", "complete")
        ]
    }


def test_rejects_duplicate_starts_instead_of_overwriting_the_first():
    start = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
    events = [
        _event("start-a", "workflow_started", start),
        _event("start-b", "workflow_started", start + timedelta(seconds=2)),
        _event("complete", "workflow_completed", start + timedelta(seconds=100)),
    ]

    durations, truncated = pair_workflow_duration_events(events)

    assert truncated is False
    assert durations == {}


def test_rejects_cross_version_and_non_positive_pairs():
    start = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
    events = [
        _event("start-old", "workflow_started", start, version=1, instance="cross-version"),
        _event("complete-new", "workflow_completed", start + timedelta(seconds=60), version=2, instance="cross-version"),
        _event("start-late", "workflow_started", start + timedelta(seconds=90), instance="negative"),
        _event("complete-early", "workflow_completed", start + timedelta(seconds=80), instance="negative"),
    ]

    durations, _ = pair_workflow_duration_events(events)

    assert durations == {}


def test_suppresses_all_samples_when_event_window_is_truncated():
    start = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
    events = [
        _event(f"start-{index}", "workflow_started", start + timedelta(minutes=index), instance=str(index))
        for index in range(3)
    ]

    durations, truncated = pair_workflow_duration_events(events, max_events=2)

    assert truncated is True
    assert durations == {}
