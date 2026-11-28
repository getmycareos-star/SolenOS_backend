"""Caregiver-governed rules for establishing person-specific care baselines.

AI extraction can nominate observations for review, but cannot establish what
is usual for a person. Baseline comparisons use only caregiver-approved
assertions or explicitly caregiver-authored records.
"""

from __future__ import annotations

from typing import Any

APPROVED_BASELINE_STATUSES = {"accepted", "caregiver_reviewed", "verified"}
CLOSED_STATUSES = {
    "resolved", "closed", "completed", "answered", "reconciled", "withdrawn",
    "retracted", "superseded", "rejected", "cancelled", "dismissed", "not_applicable", "known",
}
CAREGIVER_AUTHORED_SOURCES = {
    "caregiver_observations",
    "caregiver_contexts",
    "caregiver_perspectives",
}


def _has_baseline_marker(item: dict[str, Any]) -> bool:
    return (
        item.get("is_baseline") is True
        or item.get("baseline_confirmed") is True
        or str(item.get("record_role") or "").lower() in {"baseline", "usual_state", "usual_pattern"}
        or str(item.get("baseline_type") or "").lower() in {"baseline", "usual_state", "usual_pattern"}
    )


def _has_caregiver_actor(item: dict[str, Any]) -> bool:
    return bool(
        item.get("reviewed_by_caregiver_id")
        or item.get("updated_by_caregiver_id")
        or item.get("created_by_caregiver_id")
        or item.get("reported_by_caregiver_id")
        or item.get("caregiver_id")
    )


def reviewed_baseline_observation_ids(assertions: list[dict[str, Any]]) -> set[str]:
    reviewed = set()
    terminal_review_statuses = APPROVED_BASELINE_STATUSES | {
        "superseded", "retracted", "rejected", "withdrawn",
    }
    for item in assertions:
        status = str(item.get("assertion_status") or item.get("status") or "").strip().lower()
        source_context = item.get("source_context") if isinstance(item.get("source_context"), dict) else {}
        source_observation_id = item.get("source_observation_id") or source_context.get("source_observation_id")
        if (
            item.get("is_baseline") is True
            and status in terminal_review_statuses
            and (item.get("reviewed_by_caregiver_id") or item.get("updated_by_caregiver_id") or status in {"superseded", "retracted", "rejected", "withdrawn"})
            and source_observation_id
        ):
            reviewed.add(str(source_observation_id))
    return reviewed


def classify_baseline_candidate(
    source: str,
    item: dict[str, Any],
    status: str,
    accepted_observation_ids: set[str] | None = None,
) -> str | None:
    """Return established, pending_review, or None without inferring a baseline.

    Evidence observations are model-extracted and therefore remain candidates
    even when their extraction metadata contains a baseline-like label.
    Assertions require an explicit caregiver review state and reviewer.
    Other direct caregiver records require both an explicit marker and a
    persisted caregiver actor. Unknown source types never establish a baseline.
    """
    normalized_status = str(status or "").strip().lower()
    if normalized_status in CLOSED_STATUSES or not _has_baseline_marker(item):
        return None

    if source == "evidence_observations":
        return None if str(item.get("id") or "") in (accepted_observation_ids or set()) else "pending_review"

    if source == "assertions":
        if str(item.get("epistemic_state") or "").lower() in {"inferred", "uncertain", "conflicting", "missing"}:
            return "pending_review"
        if (
            normalized_status in APPROVED_BASELINE_STATUSES
            and (item.get("reviewed_by_caregiver_id") or item.get("updated_by_caregiver_id"))
        ):
            return "established"
        return "pending_review"

    if source in CAREGIVER_AUTHORED_SOURCES:
        return "established" if _has_caregiver_actor(item) else "pending_review"

    if source in {"facts", "events"}:
        if (
            normalized_status in APPROVED_BASELINE_STATUSES
            and (item.get("reviewed_by_caregiver_id") or item.get("updated_by_caregiver_id"))
        ):
            return "established"
        return "pending_review"

    return "pending_review"
