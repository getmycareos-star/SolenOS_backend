from types import SimpleNamespace

import pytest
from fastapi import HTTPException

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
