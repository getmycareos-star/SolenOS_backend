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
    "retracted", "superseded", "cancelled", "dismissed", "not_applicable", "known",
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


def classify_baseline_candidate(source: str, item: dict[str, Any], status: str) -> str | None:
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
        return "pending_review"

    if source == "assertions":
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
