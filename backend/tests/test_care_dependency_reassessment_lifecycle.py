import pytest

from app.services.care_dependency_reassessment_lifecycle import (
    ReassessmentTransitionError,
    validate_reassessment_transition,
)


from types import SimpleNamespace

from app.services.care_dependency_reassessment_lifecycle import reviewed_reassessment_ancestor_ids


def test_reviewed_outcome_resolves_the_original_invalidation_through_intermediate_states():
    rows = [
        SimpleNamespace(id="root", supersedes_id=None, outcome_status="review_required"),
        SimpleNamespace(id="working", supersedes_id="root", outcome_status="in_progress"),
        SimpleNamespace(id="completed", supersedes_id="working", outcome_status="completed"),
        SimpleNamespace(id="final", supersedes_id="completed", outcome_status="reviewed_current"),
    ]
    assert reviewed_reassessment_ancestor_ids(rows) == {"root"}


def test_generic_lifecycle_cannot_claim_a_dependent_record_was_corrected_without_owning_workspace_revision():
    from types import SimpleNamespace
    from app.services.care_dependency_reassessment_lifecycle import transition_reassessment

    current = SimpleNamespace(outcome_status="in_progress")
    with pytest.raises(ReassessmentTransitionError) as error:
        transition_reassessment(
            None, current,
            target_status="reviewed_corrected",
            caregiver_id="caregiver-a",
            rationale="I corrected the dependent record.",
        )
    assert error.value.code == "correction_requires_owning_workspace"


def test_reviewed_chain_resolver_accepts_dictionary_projection_rows():
    rows = [
        {"id": "root", "supersedes_id": None, "outcome_status": "review_required"},
        {"id": "working", "supersedes_id": "root", "outcome_status": "in_progress"},
        {"id": "final", "supersedes_id": "working", "outcome_status": "reviewed_current"},
    ]
    assert reviewed_reassessment_ancestor_ids(rows) == {"root"}


def test_reviewed_outcome_does_not_resolve_an_unrelated_consumer():
    rows = [
        SimpleNamespace(id="root-a", supersedes_id=None, outcome_status="review_required"),
        SimpleNamespace(id="working-a", supersedes_id="root-a", outcome_status="in_progress"),
        SimpleNamespace(id="root-b", supersedes_id=None, outcome_status="review_required"),
        SimpleNamespace(id="final-a", supersedes_id="working-a", outcome_status="reviewed_rejected"),
    ]
    assert reviewed_reassessment_ancestor_ids(rows) == {"root-a"}


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("pending", "in_progress"),
        ("pending", "review_required"),
        ("pending", "failed"),
        ("in_progress", "completed"),
        ("in_progress", "pending"),
        ("in_progress", "review_required"),
        ("failed", "pending"),
        ("failed", "in_progress"),
        ("review_required", "in_progress"),
        ("review_required", "reviewed_current"),
        ("in_progress", "reviewed_rejected"),
        ("failed", "reviewed_current"),
        ("pending", "reviewed_rejected"),
    ],
)
def test_allowed_reassessment_transitions(current, target):
    validate_reassessment_transition(current, target)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("completed", "in_progress"),
        ("completed", "pending"),
        ("pending", "no_longer_applicable"),
        ("review_required", "no_longer_applicable"),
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
