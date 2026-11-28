import pytest

from app.services.individual_care_understanding import classify_baseline_candidate


@pytest.mark.parametrize("source", ["evidence_observations"])
def test_ai_extracted_observation_cannot_establish_individual_baseline(source):
    candidate = {
        "is_baseline": True,
        "epistemic_status": "observed",
        "created_by_caregiver_id": "caregiver-1",
    }
    assert classify_baseline_candidate(source, candidate, "observed") == "pending_review"


def test_reported_assertion_marked_as_baseline_still_requires_caregiver_review():
    candidate = {
        "is_baseline": True,
        "created_by_caregiver_id": "caregiver-1",
        "assertion_status": "reported",
    }
    assert classify_baseline_candidate("assertions", candidate, "reported") == "pending_review"


def test_caregiver_accepted_assertion_can_establish_person_specific_baseline():
    candidate = {
        "is_baseline": True,
        "created_by_caregiver_id": "caregiver-1",
        "updated_by_caregiver_id": "caregiver-2",
    }
    assert classify_baseline_candidate("assertions", candidate, "accepted") == "established"


def test_direct_caregiver_observation_can_establish_only_an_explicitly_marked_baseline():
    candidate = {"record_role": "usual_state", "caregiver_id": "profile-1"}
    assert classify_baseline_candidate("caregiver_observations", candidate, "reported") == "established"
    assert classify_baseline_candidate("caregiver_observations", {"caregiver_id": "profile-1"}, "reported") is None


def test_ai_or_unrecognized_source_cannot_establish_baseline():
    candidate = {
        "baseline_confirmed": True,
        "created_by_caregiver_id": "caregiver-1",
        "updated_by_caregiver_id": "caregiver-2",
    }
    assert classify_baseline_candidate("timeline", candidate, "verified") == "pending_review"


def test_closed_or_superseded_baseline_candidate_is_not_active():
    candidate = {
        "is_baseline": True,
        "created_by_caregiver_id": "caregiver-1",
        "updated_by_caregiver_id": "caregiver-2",
    }
    assert classify_baseline_candidate("assertions", candidate, "superseded") is None


def test_accepted_assertion_removes_its_source_observation_from_pending_baseline_review():
    from app.services.individual_care_understanding import (
        reviewed_baseline_observation_ids,
        classify_baseline_candidate,
    )

    accepted_assertions = [{
        "id": "assertion-1",
        "is_baseline": True,
        "assertion_status": "accepted",
        "epistemic_state": "reported",
        "updated_by_caregiver_id": "caregiver-2",
        "source_context": {"source_observation_id": "observation-1"},
    }]
    reviewed_ids = reviewed_baseline_observation_ids(accepted_assertions)
    candidate = {
        "id": "observation-1",
        "is_baseline": True,
        "epistemic_status": "observed",
        "created_by_caregiver_id": "caregiver-1",
    }
    assert classify_baseline_candidate("evidence_observations", candidate, "observed", reviewed_ids) is None


def test_inferred_or_uncertain_assertion_cannot_establish_a_baseline():
    from app.services.individual_care_understanding import classify_baseline_candidate

    candidate = {
        "is_baseline": True,
        "epistemic_state": "inferred",
        "updated_by_caregiver_id": "caregiver-2",
    }
    assert classify_baseline_candidate("assertions", candidate, "accepted") == "pending_review"


def test_rejected_or_superseded_baseline_review_does_not_reopen_source_observation():
    from app.services.individual_care_understanding import (
        reviewed_baseline_observation_ids,
        classify_baseline_candidate,
    )

    reviewed_assertions = [{
        "is_baseline": True,
        "assertion_status": "rejected",
        "updated_by_caregiver_id": "caregiver-2",
        "source_context": {"source_observation_id": "observation-2"},
    }]
    reviewed_ids = reviewed_baseline_observation_ids(reviewed_assertions)
    candidate = {"id": "observation-2", "is_baseline": True}
    assert classify_baseline_candidate("evidence_observations", candidate, "observed", reviewed_ids) is None
    assert classify_baseline_candidate("assertions", {"is_baseline": True}, "rejected") is None


def test_caregiver_approval_promotes_observation_with_original_evidence_lineage():
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app.models.care import Evidence
    from app.models.care_continuity import EvidenceObservation
    from app.schemas.care_continuity import CareAssertionCreate
    from app.services.care_continuity import create_assertion

    now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    observation = SimpleNamespace(
        id="observation-1",
        person_id="person-1",
        evidence_id="evidence-1",
        negated=False,
        epistemic_status="observed",
        hedge_marker=None,
        ambiguity_note=None,
        source_passage="The caregiver recorded that she usually sleeps through the night.",
        observed_at=now,
        occurred_at=now,
        recorded_at=now,
        extraction_method="document_extraction",
    )

    class Query:
        def __init__(self, first=None, rows=None):
            self._first = first
            self._rows = rows or []
        def filter(self, *args):
            return self
        def order_by(self, *args):
            return self
        def first(self):
            return self._first
        def all(self):
            return self._rows

    db = Mock()
    def query(model):
        if model is EvidenceObservation:
            return Query(first=observation)
        if model is Evidence.id:
            return Query(rows=[("evidence-1",)])
        if getattr(model, "__name__", "") == "CareAssertion":
            return Query(rows=[])
        return Query()
    db.query.side_effect = query

    payload = CareAssertionCreate(
        person_id="person-1",
        subject_type="person",
        subject_id="person-1",
        field="dementia_profile.usual_sleep",
        assertion_kind="current_state",
        epistemic_state="reported",
        asserted_value="Usually sleeps through the night",
        source_label="Caregiver-reviewed saved care detail",
        source_observation_id="observation-1",
        created_by_caregiver_id="caregiver-1",
        is_baseline=True,
        review_after_days=30,
    )
    assertion = create_assertion(db, payload, commit=False)

    assert assertion.evidence_ids == ["evidence-1"]
    assert assertion.source_text == observation.source_passage
    assert assertion.observed_at == now
    assert assertion.source_context["source_observation_id"] == "observation-1"
    assert assertion.source_context["source_observation_evidence_id"] == "evidence-1"
    db.commit.assert_not_called()


def test_ambiguous_extracted_observation_cannot_be_promoted_to_baseline():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from fastapi import HTTPException
    from app.models.care_continuity import EvidenceObservation
    from app.schemas.care_continuity import CareAssertionCreate
    from app.services.care_continuity import create_assertion

    observation = SimpleNamespace(
        id="observation-uncertain",
        person_id="person-1",
        evidence_id="evidence-1",
        negated=False,
        epistemic_status="uncertain",
        hedge_marker="possibly",
        ambiguity_note="The source does not establish whether this is usual.",
        source_passage="Possibly sleeps through the night.",
        observed_at=None,
        occurred_at=None,
        recorded_at=None,
        extraction_method="document_extraction",
    )
    class Query:
        def filter(self, *args):
            return self
        def first(self):
            return observation

    db = Mock()
    db.query.return_value = Query()
    payload = CareAssertionCreate(
        person_id="person-1",
        subject_type="person",
        subject_id="person-1",
        field="dementia_profile.usual_sleep",
        assertion_kind="current_state",
        epistemic_state="reported",
        asserted_value="Usually sleeps through the night",
        source_label="Caregiver-reviewed saved care detail",
        source_observation_id="observation-uncertain",
        created_by_caregiver_id="caregiver-1",
        is_baseline=True,
        review_after_days=30,
    )
    with pytest.raises(HTTPException) as error:
        create_assertion(db, payload, commit=False)
    assert error.value.status_code == 422
    db.add.assert_not_called()
