from types import SimpleNamespace

import pytest
from unittest.mock import Mock
from fastapi import HTTPException

from app.models.care_continuity import CareDependencyReassessment, CareStateRevision
from app.services.care_continuity_execution import _persist_correction_dependency_reassessments
from app.api.care_continuity import (
    _record_assertion_status_change_correction,
    _require_assertion_transition_applied,
)


def test_assertion_withdrawal_guard_accepts_exactly_one_conditional_update():
    _require_assertion_transition_applied(
        SimpleNamespace(rowcount=1), transition="withdrawing it",
    )


@pytest.mark.parametrize("rowcount", [0, 2, -1, None])
def test_assertion_withdrawal_guard_rejects_stale_or_ambiguous_updates(rowcount):
    with pytest.raises(HTTPException) as exc:
        _require_assertion_transition_applied(
            SimpleNamespace(rowcount=rowcount), transition="withdrawing it",
        )
    assert exc.value.status_code == 409
    assert "changed while it was being reviewed" in exc.value.detail


class _MutationSession:
    def __init__(self):
        self.added = []
        self.flushed = False

    def add(self, value):
        self.added.append(value)

    def flush(self):
        self.flushed = True


def test_assertion_withdrawal_creates_dependency_invalidation_mutation_envelope():
    db = _MutationSession()
    mutation = _record_assertion_status_change_correction(
        db,
        person_id="person-1",
        caregiver_id="caregiver-1",
        assertion_id="assertion-1",
        previous_value="Medication reported as 10 mg",
        status="withdrawn",
        reason="The source report was entered against the wrong person.",
    )

    assert db.flushed is True
    assert db.added == [mutation]
    assert mutation.target_type == "care_assertion"
    assert mutation.target_id == "assertion-1"
    assert mutation.original_text == "Medication reported as 10 mg"
    assert mutation.corrected_text == ""
    assert mutation.processing_status == "completed"
    assert mutation.reason.startswith("Assertion withdrawn:")
    assert len(mutation.request_sha256) == 64
    assert mutation.caregiver_id == "caregiver-1"


def test_withdrawal_mutation_enters_typed_dependency_reassessment_ledger():
    db = Mock()
    revision_query = Mock()
    revision_query.filter.return_value.order_by.return_value.all.return_value = []
    existing_query = Mock()
    existing_query.filter.return_value.first.return_value = None
    barrier_query = Mock()
    barrier_query.filter.return_value.order_by.return_value.all.return_value = []
    db.query.side_effect = [revision_query, existing_query, barrier_query]

    mutation = _record_assertion_status_change_correction(
        db, person_id="person-2", caregiver_id="caregiver-2",
        assertion_id="assertion-withdrawn", previous_value="Reported instruction",
        status="withdrawn", reason="The source report was incorrect.",
    )
    impact = {
        "changed_record": {"record_type": "care_assertion", "record_id": "assertion-withdrawn"},
        "impact_complete": True,
        "impacted_records": [{
            "record_type": "caregiver_handoff", "record_id": "handoff-2",
            "dependency_path": [
                {"record_type": "care_assertion", "record_id": "assertion-withdrawn"},
                {"record_type": "caregiver_handoff", "record_id": "handoff-2"},
            ],
        }],
    }

    result = _persist_correction_dependency_reassessments(
        db, person_id="person-2", correction=mutation, impact=impact,
        caregiver_id="caregiver-2", request_id="withdrawal-test-request",
    )

    assert result["impact_complete"] is True
    assert result["created_count"] == 1
    created = [
        call.args[0] for call in db.add.call_args_list
        if call.args and isinstance(call.args[0], CareDependencyReassessment)
    ]
    assert len(created) == 1
    assert created[0].correction_id == mutation.id
    assert created[0].changed_record_type == "care_assertion"
    assert created[0].changed_record_id == "assertion-withdrawn"
    assert created[0].dependent_type == "caregiver_handoff"
    assert created[0].dependent_id == "handoff-2"
    assert created[0].outcome_status == "review_required"
