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
