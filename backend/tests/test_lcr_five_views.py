from app.services.lcr_five_views import build_lcr_five_views


def _build(items, **kwargs):
    return build_lcr_five_views(
        items=items,
        source_coverage=kwargs.pop("source_coverage", {}),
        retrieval_status=kwargs.pop("retrieval_status", "available"),
        history_coverage=kwargs.pop("history_coverage", "complete"),
        **kwargs,
    )


def test_five_views_keep_reported_assertions_distinct_from_established_information():
    result = _build([
        {
            "id": "assertion-1", "source_collection": "assertions",
            "title": "Sleep was disrupted", "description": "Caregiver reported poor sleep.",
            "status": "reported", "epistemic_state": "reported",
            "dependency_currentness": "current", "occurred_at": "2026-12-01T21:00:00Z",
        },
        {
            "id": "assertion-2", "source_collection": "assertions",
            "title": "Allergy", "description": "Allergy confirmed in reviewed record.",
            "status": "accepted", "epistemic_state": "verified",
            "dependency_currentness": "current",
        },
        {
            "id": "assertion-3", "source_collection": "assertions",
            "title": "Old report", "description": "Historical information.",
            "status": "historical_event", "epistemic_state": "reported",
            "dependency_currentness": "current",
        },
    ])
    known = result["views"]["what_we_know"]["items"]
    by_id = {row["id"]: row for row in known}
    assert by_id["assertion-1"]["knowledge_state"] == "reported_not_independently_verified"
    assert by_id["assertion-2"]["knowledge_state"] == "established"
    assert "assertion-3" not in by_id
    assert result["views"]["what_we_know"]["count"] == 2


def test_five_views_separate_history_uncertainty_and_follow_up_without_merging():
    result = _build([
        {"id": "event-1", "source_collection": "events", "title": "Fall reported",
         "status": "active", "epistemic_state": "caregiver_reported", "occurred_at": None,
         "recorded_at": "2026-12-01T12:00:00Z"},
        {"id": "conflict-1", "source_collection": "conflicts", "title": "Different accounts",
         "status": "open", "epistemic_state": "uncertain"},
        {"id": "loop-1", "source_collection": "open_loop_records", "title": "Call clinic",
         "status": "open", "epistemic_state": "reported"},
    ])
    views = result["views"]
    assert [row["id"] for row in views["what_happened"]["items"]] == ["event-1"]
    assert views["what_happened"]["items"][0]["event_time_basis"] == "recorded_at_fallback"
    assert [row["id"] for row in views["what_is_uncertain"]["items"]] == ["conflict-1"]
    assert [row["id"] for row in views["what_needs_follow_up"]["items"]] == ["loop-1"]


def test_five_views_use_full_scoped_sources_beyond_attention_cards():
    result = _build(
        [],
        source_records={
            "assertions": {"items": [{
                "id": "assertion-all", "title": "Current medication report",
                "status": "reported", "epistemic_state": "reported",
            }]},
            "conflicts": {"items": [{
                "id": "conflict-all", "title": "Two different accounts",
                "status": "open", "epistemic_state": "conflicting",
            }]},
            "follow_up_links": {"items": [{
                "id": "followup-link-all", "title": "Ask the clinic",
                "status": "open", "epistemic_state": "reported",
            }]},
            "decision_outcomes": {"items": [{
                "id": "outcome-all", "title": "Decision outcome recorded",
                "status": "recorded", "epistemic_state": "reported",
            }]},
            # Raw events are intentionally excluded here and must be supplied
            # through event_records so corrected events cannot leak back in.
            "events": {"items": [{
                "id": "event-should-not-leak", "title": "Retired event",
                "status": "superseded",
            }]},
        },
        event_records=[],
    )
    views = result["views"]
    assert [item["id"] for item in views["what_we_know"]["items"]] == ["assertion-all"]
    assert [item["id"] for item in views["what_is_uncertain"]["items"]] == ["conflict-all"]
    assert [item["id"] for item in views["what_needs_follow_up"]["items"]] == ["followup-link-all"]
    assert [item["id"] for item in views["what_happened"]["items"]] == ["outcome-all"]


def test_happened_view_includes_full_event_source_but_excludes_retired_events():
    result = _build(
        [{"id": "daily-1", "source_collection": "events", "title": "Daily care",
          "status": "active", "occurred_at": "2026-12-01T08:00:00Z"}],
        event_records=[
            {"id": "daily-1", "title": "Daily care", "status": "active",
             "occurred_at": "2026-12-01T08:00:00Z"},
            {"id": "ordinary-event", "title": "Clinic visit", "status": "active",
             "occurred_at": "2026-11-20T10:00:00Z"},
            {"id": "retired-event", "title": "Superseded event", "status": "superseded",
             "occurred_at": "2026-11-19T10:00:00Z"},
        ],
    )
    happened = result["views"]["what_happened"]["items"]
    assert {item["id"] for item in happened} == {"daily-1", "ordinary-event"}
    assert len([item for item in happened if item["id"] == "daily-1"]) == 1
    assert next(item for item in happened if item["id"] == "ordinary-event")["event_time_basis"] == "occurred_at"


def test_follow_up_view_includes_canonical_open_loops_and_excludes_closed_ones():
    result = _build(
        [],
        open_loop_records=[
            {
                "id": "loop-open", "title": "Call the clinic", "description": "Ask for the test result.",
                "status": "open", "owner_label": "Family caregiver",
                "deadline_at": None, "dependency_review_required": True,
                "dependency_blocked": False, "priority": "high",
            },
            {
                "id": "loop-closed", "title": "Old completed task", "description": "Already done.",
                "status": "completed",
            },
        ],
    )
    followups = result["views"]["what_needs_follow_up"]["items"]
    assert [item["id"] for item in followups] == ["loop-open"]
    assert followups[0]["owner_label"] == "Family caregiver"
    assert followups[0]["deadline_at"] is None
    assert followups[0]["follow_up_trust_state"] == "source_review_required"


def test_five_views_include_longitudinal_assessments_as_changes_not_causal_facts():
    result = _build(
        [],
        longitudinal_attribute_assessments=[{
            "assessment_id": "trajectory-1", "attribute": "sleep",
            "summary": "Reported sleep duration varied across the observation window.",
            "status": "available", "evidence_ids": ["evidence-1"],
            "interpretation_limit": "Sparse reports do not establish a trend.",
        }],
    )
    changed = result["views"]["what_changed"]
    assert changed["count"] == 1
    assert changed["items"][0]["id"] == "trajectory-1"
    assert changed["items"][0]["epistemic_state"] == "derived_assessment"
    assert changed["causal_inference"] == "not_performed"


def test_follow_up_view_discloses_items_withheld_by_dependency_review():
    result = _build(
        [],
        source_coverage={
            "open_loop_records": {
                "status": "available",
                "has_more": False,
                "dependency_review": {
                    "status": "review_required",
                    "withheld_record_count": 3,
                    "checked": True,
                },
            },
        },
    )
    assert result["coverage"]["incomplete"] is True
    followups = result["views"]["what_needs_follow_up"]
    assert followups["count"] == 1
    assert followups["items"][0]["kind"] == "follow_ups_withheld_for_source_review"
    uncertain_kinds = {row["kind"] for row in result["views"]["what_is_uncertain"]["items"]}
    assert "follow_ups_withheld_for_source_review" in uncertain_kinds


def test_longitudinal_change_without_database_id_gets_stable_composite_identity():
    assessment = {
        "subject_type": "person", "subject_id": "person-1",
        "attribute": "sleep_duration", "unit": "hours",
        "status": "partial_history", "observed_state": "single_reported_difference",
        "supporting_record_ids": ["event-1", "event-2"],
        "interpretation_limit": "Incomplete retrieval.",
    }
    first = _build([], longitudinal_attribute_assessments=[assessment])
    second = _build([], longitudinal_attribute_assessments=[assessment])
    first_item = first["views"]["what_changed"]["items"][0]
    second_item = second["views"]["what_changed"]["items"][0]
    assert first_item["id"] == "longitudinal:person:person-1:sleep_duration:hours"
    assert first_item["id"] == second_item["id"]
    assert first_item["supporting_record_ids"] == ["event-1", "event-2"]


def test_what_changed_includes_recorded_state_revisions_with_record_time_warning():
    result = _build(
        [],
        state_revisions=[{
            "id": "revision-9", "target_type": "care_assertion",
            "target_id": "assertion-1", "revision_number": 9,
            "change_kind": "updated", "changed_at": "2026-12-05T10:00:00Z",
            "before_state": '{"asserted_value":"old report"}',
            "after_state": '{"asserted_value":"new report"}',
            "evidence_ids": ["evidence-1"],
        }],
    )
    changed = result["views"]["what_changed"]["items"]
    assert len(changed) == 1
    assert changed[0]["id"] == "revision-9"
    assert changed[0]["before_state"] == {"asserted_value": "old report"}
    assert changed[0]["after_state"] == {"asserted_value": "new report"}
    assert "does not establish when" in changed[0]["interpretation_limit"]


def test_confirmed_empty_projection_is_not_marked_incomplete():
    result = _build(
        [],
        retrieval_status="empty",
        history_coverage="complete",
        source_coverage={
            "assertions": {"status": "empty", "has_more": False},
            "events": {"status": "empty", "has_more": False},
        },
    )
    assert result["coverage"]["incomplete"] is False
    assert result["views"]["what_we_know"]["items"] == []
    assert result["views"]["what_happened"]["items"] == []


def test_five_views_disclose_bounded_and_failed_source_coverage():
    result = _build(
        [{"id": "a1", "source_collection": "assertions", "status": "reported"}],
        retrieval_status="partial",
        history_coverage="bounded_subset",
        source_coverage={
            "assertions": {"status": "available", "has_more": True},
            "events": {"status": "failed", "has_more": False},
        },
        non_current_claims={"blocked": 2, "unknown": 1},
    )
    uncertain = result["views"]["what_is_uncertain"]
    kinds = {row["kind"] for row in uncertain["items"]}
    assert {"blocked_claims", "unknown_currentness", "incomplete_retrieval_coverage"} <= kinds
    assert result["coverage"]["incomplete"] is True
    assert result["views"]["what_needs_follow_up"]["items"] == []


def test_follow_up_view_prioritizes_earliest_explicit_deadlines():
    result = _build(
        [],
        open_loop_records=[
            {"id": "no-deadline", "status": "open", "title": "Unscheduled task",
             "created_at": "2026-12-30T12:00:00Z", "deadline_at": None},
            {"id": "later", "status": "open", "title": "Later deadline",
             "created_at": "2026-12-30T11:00:00Z", "deadline_at": "2027-01-05T09:00:00Z"},
            {"id": "sooner", "status": "open", "title": "Sooner deadline",
             "created_at": "2026-12-30T10:00:00Z", "deadline_at": "2027-01-01T09:00:00Z"},
        ],
    )
    items = result["views"]["what_needs_follow_up"]["items"]
    assert [row["id"] for row in items] == ["sooner", "later", "no-deadline"]


def test_what_changed_includes_persisted_delta_assessments_without_claiming_causation():
    result = _build(
        [],
        change_analyses=[{
            "id": "delta-1", "source": "daily_care_change",
            "event_date": "2026-12-04T10:00:00Z",
            "created_at": "2026-12-04T11:00:00Z",
            "delta_json": '{"summary":"A caregiver-reported change was recorded."}',
            "evidence_ids": ["evidence-1"],
        }],
    )
    changed = result["views"]["what_changed"]["items"]
    assert len(changed) == 1
    assert changed[0]["id"] == "delta-1"
    assert changed[0]["description"] == "A caregiver-reported change was recorded."
    assert changed[0]["epistemic_state"] == "derived_assessment"
    assert "does not establish causation" in changed[0]["interpretation_limit"]


def test_each_view_propagates_has_more_from_its_own_canonical_sources():
    result = _build(
        [],
        source_coverage={
            "events": {"status": "available", "has_more": True},
            "care_state_revisions": {"status": "available", "has_more": True},
            "open_loop_records": {"status": "available", "has_more": True},
            "assertions": {"status": "available", "has_more": False},
        },
    )
    views = result["views"]
    assert views["what_happened"]["has_more"] is True
    assert views["what_changed"]["has_more"] is True
    assert views["what_needs_follow_up"]["has_more"] is True
    assert views["what_we_know"]["has_more"] is False


def test_happened_view_orders_known_event_time_before_unanchored_events():
    result = _build(
        [],
        event_records=[
            {
                "id": "late-event", "event_type": "observation", "status": "recorded",
                "title": "Later event", "occurred_at": "2026-12-20T10:00:00Z",
                "recorded_at": "2026-12-20T10:05:00Z",
            },
            {
                "id": "unknown-event", "event_type": "observation", "status": "recorded",
                "title": "Unknown event time", "occurred_at": None,
                "recorded_at": "2026-12-31T10:00:00Z",
            },
            {
                "id": "early-event", "event_type": "observation", "status": "recorded",
                "title": "Earlier event", "occurred_at": "2026-12-10T10:00:00Z",
                "recorded_at": "2026-12-10T10:05:00Z",
            },
        ],
    )
    items = result["views"]["what_happened"]["items"]
    assert [row["id"] for row in items] == ["late-event", "early-event", "unknown-event"]
    assert items[-1]["event_time_basis"] == "event_time_unknown"


def test_five_views_are_read_only_and_keep_canonical_source_references():
    result = _build([{
        "id": "assertion-x", "source_collection": "assertions",
        "source_type": "care_assertion", "title": "Pain report",
        "description": "Reported by caregiver.", "status": "reported",
        "epistemic_state": "reported", "evidence_ids": ["evidence-x"],
    }])
    assert result["read_only"] is True
    item = result["views"]["what_we_know"]["items"][0]
    assert item["source_collection"] == "assertions"
    assert item["id"] == "assertion-x"
    assert item["evidence_ids"] == ["evidence-x"]
