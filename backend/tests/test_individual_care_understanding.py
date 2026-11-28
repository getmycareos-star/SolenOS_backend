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
