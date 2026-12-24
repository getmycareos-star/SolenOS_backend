from types import SimpleNamespace

from app.services.qwen_background_worker import _should_reuse_daily_capture_candidates


def _analysis(*, extraction_status="processing", observations=None):
    return SimpleNamespace(
        extraction_status=extraction_status,
        candidates={"observations": observations if observations is not None else []},
    )


def test_completed_extraction_is_reused_even_before_any_caregiver_decision():
    analysis = _analysis(
        extraction_status="available",
        observations=[{
            "source_quote": "Mum was restless last night.",
            "review_status": "pending_review",
        }],
    )
    assert _should_reuse_daily_capture_candidates(analysis) is True


def test_accepted_candidate_is_never_reset_by_a_processing_retry():
    analysis = _analysis(
        extraction_status="processing",
        observations=[{
            "source_quote": "Mum was restless last night.",
            "review_status": "accepted_by_caregiver",
            "accepted_by_caregiver_id": "caregiver-1",
        }],
    )
    assert _should_reuse_daily_capture_candidates(analysis) is True


def test_rejected_candidate_is_never_reintroduced_by_a_processing_retry():
    analysis = _analysis(
        extraction_status="processing",
        observations=[{
            "source_quote": "Mum was restless last night.",
            "review_status": "rejected_by_caregiver",
        }],
    )
    assert _should_reuse_daily_capture_candidates(analysis) is True


def test_caregiver_correction_waiting_for_approval_survives_retry():
    analysis = _analysis(
        extraction_status="processing",
        observations=[{
            "source_quote": "Mum was restless last night.",
            "observation": "Mum was restless last night.",
            "corrected_observation": "Mum seemed unsettled last night.",
            "review_status": "corrected_pending_approval",
        }],
    )
    assert _should_reuse_daily_capture_candidates(analysis) is True


def test_corrected_and_accepted_candidate_states_survive_retry():
    analysis = _analysis(
        extraction_status="processing",
        observations=[{
            "review_status": "corrected_by_caregiver",
            "corrected_observation": "Mum seemed unsettled last night.",
        }],
    )
    assert _should_reuse_daily_capture_candidates(analysis) is True


def test_unfinished_unreviewed_extraction_can_be_retried():
    analysis = _analysis(
        extraction_status="processing",
        observations=[{
            "source_quote": "Mum was restless last night.",
            "review_status": "pending_review",
        }],
    )
    assert _should_reuse_daily_capture_candidates(analysis) is False


def test_not_applicable_extraction_is_reused():
    analysis = _analysis(extraction_status="not_applicable", observations=[])
    assert _should_reuse_daily_capture_candidates(analysis) is True


def test_missing_or_malformed_analysis_is_not_reused():
    assert _should_reuse_daily_capture_candidates(None) is False
    assert _should_reuse_daily_capture_candidates(SimpleNamespace(
        extraction_status="available", candidates=None
    )) is False
    assert _should_reuse_daily_capture_candidates(SimpleNamespace(
        extraction_status="available", candidates={"observations": None}
    )) is False
