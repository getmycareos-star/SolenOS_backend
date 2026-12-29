from app.api.handoffs import _plain_language_summary_for_shared_scope


def test_shared_overview_is_kept_when_all_overview_sources_are_in_scope():
    summary, note = _plain_language_summary_for_shared_scope(
        {
            "status": "ready_for_caregiver_review",
            "overview": "A caregiver reported a change in sleep.",
            "overview_source_refs": ["care_events:1"],
            "key_points": [{
                "text": "The caregiver reported poor sleep.",
                "source_refs": ["care_events:1"],
            }],
        },
        {"care_events:1"},
    )
    assert note is None
    assert summary["overview"] == "A caregiver reported a change in sleep."
    assert summary["overview_source_refs"] == ["care_events:1"]
    assert summary["review_required"] is True


def test_shared_overview_is_removed_when_it_mentions_a_source_outside_selected_scope():
    summary, note = _plain_language_summary_for_shared_scope(
        {
            "status": "ready_for_caregiver_review",
            "overview": "The record mentions poor sleep and a clinic visit.",
            "overview_source_refs": ["care_events:1", "appointments:2"],
            "key_points": [],
        },
        {"care_events:1"},
    )
    assert summary is None
    assert "not selected for sharing" in note


def test_key_points_with_unshared_sources_are_not_included():
    summary, note = _plain_language_summary_for_shared_scope(
        {
            "status": "ready_for_caregiver_review",
            "overview": "The caregiver reported a change.",
            "overview_source_refs": ["care_events:1"],
            "key_points": [
                {"text": "The caregiver reported poor sleep.", "source_refs": ["care_events:1"]},
                {"text": "An appointment is scheduled.", "source_refs": ["appointments:2"]},
            ],
        },
        {"care_events:1"},
    )
    assert note is None
    assert len(summary["key_points"]) == 1
    assert summary["key_points"][0]["source_refs"] == ["care_events:1"]


def test_unavailable_overview_is_not_replaced_with_a_fake_summary():
    summary, note = _plain_language_summary_for_shared_scope(
        {"status": "not_available", "reason": "The overview could not be prepared."},
        {"care_events:1"},
    )
    assert summary is None
    assert note == "The overview could not be prepared."
