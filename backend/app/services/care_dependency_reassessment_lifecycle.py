"""Append-only lifecycle for correction-dependent care reassessment work.

Each transition creates a new row linked to the previous row. Historical
outcomes are never overwritten, and only one successor may supersede a row.
"""
from __future__ import annotations

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.care_continuity import CareDependencyReassessment

REASSESSMENT_STATES = frozenset({
    "pending", "in_progress", "completed", "review_required", "failed",
    "no_longer_applicable", "reviewed_current", "reviewed_rejected", "reviewed_corrected",
})

_ALLOWED_TRANSITIONS = {
    "pending": frozenset({
        "in_progress", "review_required", "failed", "no_longer_applicable",
        "reviewed_current", "reviewed_rejected", "reviewed_corrected",
    }),
    "in_progress": frozenset({
        "pending", "completed", "review_required", "failed", "no_longer_applicable",
        "reviewed_current", "reviewed_rejected", "reviewed_corrected",
    }),
    "failed": frozenset({
        "pending", "in_progress", "review_required", "no_longer_applicable",
        "reviewed_current", "reviewed_rejected", "reviewed_corrected",
    }),
    "review_required": frozenset({
        "in_progress", "no_longer_applicable",
        "reviewed_current", "reviewed_rejected", "reviewed_corrected",
    }),
    "completed": frozenset({"reviewed_current", "reviewed_rejected", "reviewed_corrected"}),
    "no_longer_applicable": frozenset(),
}


def reviewed_reassessment_ancestor_ids(rows) -> set[str]:
    """Return every review_required ancestor resolved by a reviewed_* leaf.

    Reassessment workflow transitions may contain pending/in_progress/
    completed states between the original invalidation and the final reviewed
    outcome. Currentness consumers must follow the full supersession chain,
    not just inspect the reviewed row's immediate parent.
    """
    def field(row, name: str):
        if isinstance(row, dict):
            return row.get(name)
        try:
            return row[name]
        except (TypeError, KeyError, IndexError):
            return getattr(row, name, None)

    materialized = list(rows or [])
    by_id: dict[str, object] = {}
    for row in materialized:
        row_id = str(field(row, "id") or "")
        if row_id:
            by_id[row_id] = row
    resolved: set[str] = set()
    terminal_review_statuses = {"reviewed_current", "reviewed_rejected", "reviewed_corrected"}
    for row in materialized:
        if str(field(row, "outcome_status") or "") not in terminal_review_statuses:
            continue
        cursor = str(field(row, "supersedes_id") or "")
        visited: set[str] = set()
        while cursor and cursor not in visited:
            visited.add(cursor)
            ancestor = by_id.get(cursor)
            if ancestor is None:
                break
            if str(field(ancestor, "outcome_status") or "") == "review_required":
                resolved.add(cursor)
            cursor = str(field(ancestor, "supersedes_id") or "")
    return resolved


class ReassessmentTransitionError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def validate_reassessment_transition(current_status: str, target_status: str) -> None:
    current = str(current_status or "").strip().casefold()
    target = str(target_status or "").strip().casefold()
    if current not in REASSESSMENT_STATES or target not in REASSESSMENT_STATES:
        raise ReassessmentTransitionError("unknown_state", "The reassessment state is not supported.")
    if target not in _ALLOWED_TRANSITIONS[current]:
        raise ReassessmentTransitionError(
            "transition_not_allowed",
            f"A reassessment cannot move from {current} to {target}.",
        )


def transition_reassessment(
    db: Session,
    current: CareDependencyReassessment,
    *,
    target_status: str,
    caregiver_id: str,
    rationale: str,
) -> CareDependencyReassessment:
    """Append a successor state; never mutate the current reassessment row."""
    target = str(target_status or "").strip().casefold()
    rationale = str(rationale or "").strip()
    validate_reassessment_transition(current.outcome_status, target)
    if len(rationale) < 8:
        raise ReassessmentTransitionError(
            "rationale_required",
            "Provide at least eight characters explaining this reassessment transition.",
        )
    successor = CareDependencyReassessment(
        person_id=current.person_id,
        correction_id=current.correction_id,
        changed_record_type=current.changed_record_type,
        changed_record_id=current.changed_record_id,
        dependent_type=current.dependent_type,
        dependent_id=current.dependent_id,
        consumer_kind=current.consumer_kind,
        dependency_path=list(current.dependency_path or []),
        prerequisite_revision_vector=list(current.prerequisite_revision_vector or []),
        outcome_status=target,
        supersedes_id=current.id,
        review_rationale=rationale[:2000],
        reason_code="caregiver_reassessment_transition",
        request_id=current.request_id,
        correction_revision_sha256=current.correction_revision_sha256,
        created_by_caregiver_id=caregiver_id,
    )
    try:
        with db.begin_nested():
            db.add(successor)
            db.flush()
    except IntegrityError as exc:
        raise ReassessmentTransitionError(
            "transition_race",
            "This reassessment was already advanced by another caregiver. Refresh its current state.",
        ) from exc
    return successor
