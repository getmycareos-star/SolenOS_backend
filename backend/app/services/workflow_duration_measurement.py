"""Conservative pairing of consented caregiver workflow timing events.

Only one unambiguous start/completion pair per task instance is a duration
sample. Care text is never inspected; callers must already scope events to one
authorized caregiver and apply the consent policy before calling this module.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any


def pair_workflow_duration_events(
    events: list[Any],
    *,
    max_events: int = 2000,
) -> tuple[dict[tuple[str, str, int], list[tuple[int, datetime, datetime, str, str]]], bool]:
    """Return grouped elapsed-time samples and whether the input was truncated.

    Each sample is (seconds, started_at, completed_at, start_event_id,
    completion_event_id). Duplicate starts/completions, cross-version pairs,
    negative/implausible durations and malformed task identifiers are rejected.
    """
    bounded_limit = max(1, int(max_events))
    truncated = len(events) > bounded_limit
    if truncated:
        return {}, True

    grouped: dict[
        tuple[str, str, str],
        dict[str, list[tuple[datetime, int, str]]],
    ] = defaultdict(lambda: {"starts": [], "completions": []})

    def _event_order(event: Any) -> tuple[datetime, str]:
        occurred_at = getattr(event, "occurred_at", None)
        if not isinstance(occurred_at, datetime):
            occurred_at = datetime.min.replace(tzinfo=timezone.utc)
        elif occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=timezone.utc)
        else:
            occurred_at = occurred_at.astimezone(timezone.utc)
        return occurred_at, str(getattr(event, "id", ""))

    ordered = sorted(events, key=_event_order)
    for event in ordered:
        properties = event.properties if isinstance(getattr(event, "properties", None), dict) else {}
        task_key = properties.get("task_key")
        instance_id = properties.get("task_instance_id")
        version = properties.get("adaptation_version")
        if (
            not isinstance(task_key, str) or not task_key.strip()
            or not isinstance(instance_id, str) or not instance_id.strip()
            or isinstance(version, bool) or not isinstance(version, int) or version < 0
            or not isinstance(getattr(event, "occurred_at", None), datetime)
        ):
            continue
        key = (str(event.workflow), task_key, instance_id)
        item = (event.occurred_at, version, str(event.id))
        if event.event_name == "workflow_started":
            grouped[key]["starts"].append(item)
        elif event.event_name == "workflow_completed":
            grouped[key]["completions"].append(item)

    durations: dict[
        tuple[str, str, int],
        list[tuple[int, datetime, datetime, str, str]],
    ] = defaultdict(list)
    for (workflow, task_key, _instance_id), pair in grouped.items():
        if len(pair["starts"]) != 1 or len(pair["completions"]) != 1:
            continue
        started_at, started_version, start_id = pair["starts"][0]
        completed_at, completed_version, completed_id = pair["completions"][0]
        if completed_version != started_version or completed_at <= started_at:
            continue
        seconds = int((completed_at - started_at).total_seconds())
        if 5 <= seconds <= 14400:
            durations[(workflow, task_key, started_version)].append(
                (seconds, started_at, completed_at, start_id, completed_id)
            )
    return dict(durations), False
