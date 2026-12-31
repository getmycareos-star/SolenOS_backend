import pytest

from app.services.care_dependency_reassessment_lifecycle import (
    ReassessmentTransitionError,
    validate_reassessment_transition,
)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("pending", "in_progress"),
        ("pending", "review_required"),
        ("pending", "failed"),
        ("pending", "no_longer_applicable"),
        ("in_progress", "completed"),
        ("in_progress", "pending"),
        ("in_progress", "review_required"),
        ("failed", "pending"),
        ("failed", "in_progress"),
        ("review_required", "in_progress"),
        ("review_required", "no_longer_applicable"),
    ],
)
def test_allowed_reassessment_transitions(current, target):
    validate_reassessment_transition(current, target)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("completed", "in_progress"),
        ("completed", "pending"),
        ("no_longer_applicable", "in_progress"),
        ("no_longer_applicable", "completed"),
        ("review_required", "completed"),
        ("pending", "completed"),
        ("unknown", "pending"),
        ("pending", "unknown"),
    ],
)
def test_terminal_or_unreviewed_transitions_are_rejected(current, target):
    with pytest.raises(ReassessmentTransitionError):
        validate_reassessment_transition(current, target)
