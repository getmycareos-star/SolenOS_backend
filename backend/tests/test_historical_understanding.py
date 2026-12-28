from app.services.historical_understanding import build_historical_understanding, _build_longitudinal_attribute_assessments
from app.services.temporal import parse_occurred_at



def test_longitudinal_attribute_assessment_distinguishes_repeated_difference_and_reporting_frequency():
    records = [
        {"record_id": "r1", "subject_type": "person", "subject_id": "p1", "attribute": "mobility_support", "unit": "level", "value": "independent", "event_day": "2026-01-01", "recorded_at": "2026-01-01T09:00:00Z", "reporter_key": "caregiver-a"},
        {"record_id": "r2", "subject_type": "person", "subject_id": "p1", "attribute": "mobility_support", "unit": "level", "value": "needs_help", "event_day": "2026-01-12", "recorded_at": "2026-01-12T09:00:00Z", "reporter_key": "caregiver-a"},
        {"record_id": "r3", "subject_type": "person", "subject_id": "p1", "attribute": "mobility_support", "unit": "level", "value": "needs_help", "event_day": "2026-01-20", "recorded_at": "2026-01-20T09:00:00Z", "reporter_key": "caregiver-b"},
    ]

    result = _build_longitudinal_attribute_assessments(records, history_complete=True)

    assert len(result) == 1
    assert result[0]["observed_state"] == "repeated_reported_difference"
    assert result[0]["persistence_status"] == "new_value_repeated_across_distinct_days"
    assert result[0]["recording_frequency"] == "not_comparable"
    assert result[0]["distinct_event_days"] == 3
    assert result[0]["source_independence_status"] == "not_assessed"
    assert "does not establish clinical improvement" in result[0]["interpretation_limit"]
    assert "not a change in the person's condition" in result[0]["interpretation_limit"]



def test_longitudinal_attribute_assessment_separates_more_reporting_from_value_change():
    days = ["2026-01-01", "2026-01-15", "2026-01-30", "2026-01-31", "2026-02-10", "2026-02-20", "2026-03-01"]
    records = [{
        "record_id": f"same-{index}",
        "subject_type": "person",
        "subject_id": "p1",
        "attribute": "mobility_support",
        "unit": "level",
        "value": "needs_help",
        "event_day": day,
    } for index, day in enumerate(days)]

    result = _build_longitudinal_attribute_assessments(records, history_complete=True)

    assert result[0]["observed_state"] == "same_reported_value_on_multiple_days"
    assert result[0]["recording_frequency"] == "increased"
    assert result[0]["recording_frequency_basis"] == "record_count_per_equal_length_observation_window"
    assert "not a change in the person's condition" in result[0]["interpretation_limit"]



def test_longitudinal_history_reports_internal_recording_gaps_without_claiming_absence():
    records = [
        {"record_id": "gap-1", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "independent", "event_day": "2026-01-01"},
        {"record_id": "gap-2", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "independent", "event_day": "2026-01-02"},
        {"record_id": "gap-3", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "needs_help", "event_day": "2026-03-15"},
        {"record_id": "gap-4", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "needs_help", "event_day": "2026-03-16"},
    ]

    complete = _build_longitudinal_attribute_assessments(
        records, history_complete=True, window_days=30,
    )[0]
    assert complete["observation_gap_status"] == "recording_gaps_present"
    assert complete["observation_gap_candidate_count"] == 1
    assert complete["observation_gaps"][0]["unobserved_calendar_days"] == 71
    assert "not proof that no care events occurred" in complete["interpretation_limit"]

    partial = _build_longitudinal_attribute_assessments(
        records, history_complete=False, window_days=30,
    )[0]
    assert partial["observation_gap_status"] == "unknown_due_to_incomplete_retrieval"
    assert partial["observation_gaps"] == []
    assert partial["observation_gap_candidate_count"] == 1




def test_longitudinal_attribute_assessment_labels_return_to_prior_value_without_claiming_recovery():
    records = [
        {"record_id": "a", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "independent", "event_day": "2026-01-01"},
        {"record_id": "b", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "assistance", "event_day": "2026-01-10"},
        {"record_id": "c", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "independent", "event_day": "2026-01-20"},
    ]

    result = _build_longitudinal_attribute_assessments(records, history_complete=True)

    assert result[0]["observed_state"] == "reported_return_to_prior_value"
    assert result[0]["persistence_status"] == "variation_and_return_reported"
    assert "does not establish clinical improvement" in result[0]["interpretation_limit"]




def test_longitudinal_attribute_assessment_bounds_returned_windows_and_discloses_truncation():
    from datetime import date, timedelta

    start = date(2025, 1, 1)
    records = [{
        "record_id": f"window-{index}",
        "subject_type": "person",
        "subject_id": "p1",
        "attribute": "mobility",
        "value": "independent",
        "event_day": (start + timedelta(days=index * 30)).isoformat(),
    } for index in range(15)]

    result = _build_longitudinal_attribute_assessments(records, history_complete=True)

    assert result[0]["window_count"] == 15
    assert result[0]["windows_returned"] == 12
    assert result[0]["windows_truncated"] is True
    assert len(result[0]["windows"]) == 12
    assert result[0]["windows"][0]["window_start"] == "2025-01-01"
    assert result[0]["windows"][-1]["window_start"] == (start + timedelta(days=14 * 30)).isoformat()



def test_longitudinal_attribute_assessment_preserves_same_day_disagreement():
    records = [
        {"record_id": "a", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "independent", "event_day": "2026-01-01", "reporter_key": "caregiver-a"},
        {"record_id": "b", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "needs_help", "event_day": "2026-01-01", "reporter_key": "caregiver-b"},
        {"record_id": "c", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "needs_help", "event_day": "2026-01-10", "reporter_key": "caregiver-b"},
    ]

    result = _build_longitudinal_attribute_assessments(records, history_complete=True)

    assert result[0]["observed_state"] == "conflicting_reports_on_same_event_day"
    assert result[0]["persistence_status"] == "not_established_due_to_conflicting_reports"
    assert result[0]["conflicting_event_days"] == ["2026-01-01"]





def test_longitudinal_comparison_discloses_truncated_source_lineage_scope():
    records = [
        {"record_id": "a", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "independent", "event_day": "2026-01-01"},
        {"record_id": "b", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "needs_help", "event_day": "2026-01-10"},
    ]

    result = _build_longitudinal_attribute_assessments(
        records,
        history_complete=True,
        source_lineage_scope_truncated=True,
    )

    assert result[0]["source_independence_status"] == "lineage_scope_incomplete"
    assert "lineage scan was incomplete" in result[0]["interpretation_limit"]



def test_longitudinal_comparison_does_not_count_shared_source_copies_as_independent():
    records = [
        {"record_id": "copy-a", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "needs_help", "event_day": "2026-01-01", "source_lineage": [{"evidence_id": "evidence-a", "independence_status": "shared_origin"}]},
        {"record_id": "copy-b", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "needs_help", "event_day": "2026-01-10", "source_lineage": [{"evidence_id": "evidence-b", "independence_status": "shared_origin"}]},
    ]

    result = _build_longitudinal_attribute_assessments(records, history_complete=True)

    assert result[0]["source_independence_status"] == "shared_origin_detected"
    assert result[0]["source_lineage_links_examined"] == 2
    assert "must not be counted as independent confirmations" in result[0]["interpretation_limit"]


def test_longitudinal_comparison_marks_source_independence_unavailable_when_lineage_cannot_be_checked():
    records = [
        {"record_id": "a", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "independent", "event_day": "2026-01-01", "source_lineage": [{"evidence_id": "evidence-a", "independence_status": "lineage_unavailable"}]},
        {"record_id": "b", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "needs_help", "event_day": "2026-01-10"},
    ]

    result = _build_longitudinal_attribute_assessments(records, history_complete=True)

    assert result[0]["source_independence_status"] == "lineage_unavailable"
    assert "independence is not established" in result[0]["interpretation_limit"]




def test_longitudinal_comparison_does_not_treat_pending_lineage_review_as_independence():
    records = [
        {"record_id": "a", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "independent", "event_day": "2026-01-01", "source_lineage": [{"evidence_id": "evidence-a", "independence_status": "lineage_review_required"}]},
        {"record_id": "b", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "needs_help", "event_day": "2026-01-10"},
    ]

    result = _build_longitudinal_attribute_assessments(records, history_complete=True)

    assert result[0]["source_independence_status"] == "lineage_review_required"
    assert "awaiting correction review" in result[0]["interpretation_limit"]
    assert "independence is not established" in result[0]["interpretation_limit"]


def test_longitudinal_attribute_assessment_withholds_persistence_when_history_is_incomplete():
    records = [
        {"record_id": "a", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "independent", "event_day": "2026-01-01"},
        {"record_id": "b", "subject_type": "person", "subject_id": "p1", "attribute": "mobility", "value": "assistance", "event_day": "2026-01-10"},
    ]

    result = _build_longitudinal_attribute_assessments(records, history_complete=False)

    assert result[0]["status"] == "partial_history"
    assert result[0]["persistence_status"] == "not_established_due_to_incomplete_retrieval"
    assert result[0]["recording_frequency"] == "not_comparable_due_to_incomplete_retrieval"
    assert result[0]["recording_frequency_basis"] == "retrieval_incomplete"
    assert all(window["coverage_status"] == "retrieval_incomplete" for window in result[0]["windows"])
    assert "Retrieval was incomplete" in result[0]["interpretation_limit"]




def test_historical_understanding_projects_structured_longitudinal_comparisons():
    rows = []
    for record_id, day, value in (
        ("mobility-1", "2026-01-01", "independent"),
        ("mobility-2", "2026-01-12", "needs_help"),
        ("mobility-3", "2026-01-20", "needs_help"),
    ):
        rows.append({
            "id": record_id,
            "person_id": "person-1",
            "subject_type": "person",
            "subject_id": "person-1",
            "attribute": "mobility_support",
            "value_text": value,
            "normalized_value": value,
            "units": "level",
            "observation_kind": "direct_observation",
            "epistemic_status": "reported",
            "occurred_at": day + "T09:00:00+00:00",
            "occurred_at_precision": "exact",
            "occurred_at_timezone": "UTC",
            "recorded_at": day + "T10:00:00+00:00",
            "observer_caregiver_id": "caregiver-1",
            "source_passage": "Caregiver recorded mobility support.",
        })
    context = {
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "retrieval_contract": {"person_scope": "person-1"},
        "sources": {"evidence_observations": {"status": "available", "items": rows}},
    }

    result = build_historical_understanding(context)

    assessment = result["longitudinal_attribute_assessments"][0]
    assert assessment["attribute"] == "mobility_support"
    assert assessment["observed_state"] == "repeated_reported_difference"
    assert assessment["persistence_status"] == "new_value_repeated_across_distinct_days"
    assert assessment["status"] == "assessed"



def test_delayed_entry_preserves_event_and_recording_times():
    ctx = {"retrieval_scan_complete": True, "retrieval_projection_complete": True, "history_coverage": "complete", "sources": {"events": {"status": "available", "items": [{"id": "late", "status": "recorded", "title": "Refused breakfast", "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact", "occurred_at_timezone": "Africa/Lagos", "time_provenance": "caregiver_reported_event_time", "recorded_at": "2026-12-04T10:00:00+00:00", "created_by_caregiver_id": "caregiver-a"}]}}}
    result = build_historical_understanding(ctx)
    item = result["evidence"][0]
    assert item["event_time"].startswith("2026-12-01") and item["recorded_at"].startswith("2026-12-04")
    assert item["recorded_by"] == "caregiver-a"
    assert item["event_timezone"] == "Africa/Lagos"
    assert item["time_provenance"] == "caregiver_reported_event_time"
    assert result["event_range"]["from"] == "2026-12-01"
    assert result["event_range"]["precision"] == "exact_day_bounds"


def test_unknown_time_never_falls_back_to_recording_time():
    assert parse_occurred_at(None, "unknown", "America/New_York") is None
    ctx = {"retrieval_scan_complete": True, "retrieval_projection_complete": True, "history_coverage": "complete", "sources": {"events": {"status": "available", "items": [{"id": "unknown", "status": "recorded", "title": "Care update", "occurred_at": None, "occurred_at_precision": "unknown", "recorded_at": "2026-12-04T10:00:00+00:00"}]}}}
    result = build_historical_understanding(ctx)
    assert result["evidence"][0]["event_time"] is None
    assert result["evidence"][0]["event_time_precision"] == "unknown"


def test_date_precision_uses_caregiver_local_day_boundary():
    assert parse_occurred_at("2026-12-01", "date", "America/New_York").isoformat() == "2026-12-01T05:00:00+00:00"


def test_recurrence_requires_three_observations_on_multiple_days():
    rows = [{"id": f"o{i}", "observation_kind": "direct_observation", "epistemic_status": "reported", "subject_label": "Person", "attribute": "sleep", "value_text": "woke overnight", "occurred_at": d+"T02:00:00+00:00", "occurred_at_precision": "exact", "recorded_at": "2026-12-04T10:00:00+00:00", "source_passage": "Woke overnight"} for i,d in enumerate(("2026-12-01","2026-12-02","2026-12-03"))]
    result = build_historical_understanding({"retrieval_scan_complete": True, "retrieval_projection_complete": True, "history_coverage": "complete", "sources": {"evidence_observations": {"status": "available", "items": rows}}})
    assert result["patterns"][0]["occurrence_count"] == 3


def test_incomplete_history_is_explicit():
    result = build_historical_understanding({"retrieval_scan_complete": False, "retrieval_projection_complete": False, "history_coverage": "partial_source_history", "sources": {"events": {"status": "partial", "items": []}}}, "Has sleep changed?")
    assert result["retrieval_status"] == "insufficient"
    assert any("not completely retrieved" in x for x in result["limitations"])
    assert result["missing_information"]


def test_caregiver_observation_uses_event_time_and_report_time_separately():
    ctx = {
        "retrieval_scan_complete": True, "retrieval_projection_complete": True,
        "sources": {"caregiver_observations": {"status": "available", "items": [{
            "id": "caregiver-observation", "observation_content": "Woke repeatedly overnight",
            "observation_type": "sleep", "event_time": "2026-12-01T02:00:00+00:00",
            "event_time_precision": "exact", "report_time": "2026-12-04T10:00:00+00:00",
            "caregiver_id": "caregiver-a",
        }]}}
    }
    item = build_historical_understanding(ctx)["evidence"][0]
    assert item["event_time"].startswith("2026-12-01")
    assert item["recorded_at"].startswith("2026-12-04")
    assert item["recorded_by"] == "caregiver-a"


def test_correction_source_is_preserved_with_original_and_corrected_text():
    ctx = {"retrieval_scan_complete": True, "retrieval_projection_complete": True,
           "sources": {"corrections": {"status": "available", "items": [{
               "id": "correction-1", "target_type": "care_event", "target_id": "event-1",
               "original_text": "Medication not given", "corrected_text": "Medication was given",
               "reason": "Caregiver checked the medication chart", "processing_status": "processed",
               "caregiver_id": "caregiver-a", "created_at": "2026-12-04T10:00:00+00:00",
           }]}}}
    correction = build_historical_understanding(ctx)["corrections"][0]
    assert correction["original_text"] == "Medication not given"
    assert correction["corrected_text"] == "Medication was given"


def test_caregiver_preference_claim_is_retrieved_as_preference():
    ctx = {"retrieval_scan_complete": True, "retrieval_projection_complete": True,
           "sources": {"caregiver_perspectives": {"status": "available", "items": [{
               "id": "preference-1", "claim_type": "preference", "claim_content": "Prefers tea with breakfast",
               "timestamp": "2026-12-04T10:00:00+00:00", "caregiver_id": "caregiver-a",
           }]}}}
    result = build_historical_understanding(ctx)
    assert result["preferences"][0]["value"] == "Prefers tea with breakfast"



def test_daily_care_events_participate_in_recurrence_candidates():
    rows = [
        {"id": f"event-{i}", "event_type": "daily_observation", "status": "recorded",
         "title": "Refused breakfast", "description": "Declined breakfast",
         "occurred_at": f"2026-12-0{i}T08:00:00+00:00", "occurred_at_precision": "exact",
         "recorded_at": f"2026-12-0{i}T09:00:00+00:00"}
        for i in (1, 2, 3)
    ]
    result = build_historical_understanding({
        "retrieval_scan_complete": True, "retrieval_projection_complete": True,
        "sources": {"events": {"status": "available", "items": rows}},
    })
    assert result["patterns"]
    assert result["patterns"][0]["occurrence_count"] == 3
    assert set(result["patterns"][0]["supporting_record_ids"]) == {"event-1", "event-2", "event-3"}


def test_uncertain_same_day_times_are_not_sorted_as_exact_chronology():
    ctx = {
        "retrieval_scan_complete": True, "retrieval_projection_complete": True,
        "sources": {"events": {"status": "available", "items": [
            {"id": "later-exact", "status": "recorded", "title": "Exact event",
             "occurred_at": "2026-12-01T18:00:00+00:00", "occurred_at_precision": "exact",
             "recorded_at": "2026-12-01T20:00:00+00:00"},
            {"id": "earlier-approx", "status": "recorded", "title": "Approximate event",
             "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "approximate",
             "recorded_at": "2026-12-01T21:00:00+00:00"},
        ]}},
    }
    evidence = build_historical_understanding(ctx)["evidence"]
    assert [item["record_id"] for item in evidence] == ["later-exact", "earlier-approx"]
    assert all(item["chronology_order"] == "date_group_only" for item in evidence)


def test_same_day_different_caregiver_reports_are_preserved_as_conflict():
    rows = [
        {"id": "report-a", "observation_kind": "direct_observation", "epistemic_status": "reported", "subject_label": "Person", "attribute": "breakfast", "value_text": "ate breakfast", "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact", "recorded_at": "2026-12-01T09:00:00+00:00", "observer_caregiver_id": "caregiver-a", "source_passage": "Ate breakfast"},
        {"id": "report-b", "observation_kind": "direct_observation", "epistemic_status": "reported", "subject_label": "Person", "attribute": "breakfast", "value_text": "refused breakfast", "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact", "recorded_at": "2026-12-01T09:15:00+00:00", "observer_caregiver_id": "caregiver-b", "source_passage": "Refused breakfast"},
    ]
    result = build_historical_understanding({"retrieval_scan_complete": True, "retrieval_projection_complete": True, "sources": {"evidence_observations": {"status": "available", "items": rows}}})
    conflict = next(x for x in result["conflicts"] if x["source_type"] == "same_day_caregiver_report_disagreement")
    assert {x["record_id"] for x in conflict["reports"]} == {"report-a", "report-b"}
    assert {x["reported_by"] for x in conflict["reports"]} == {"caregiver-a", "caregiver-b"}
    assert {x["recorded_by"] for x in conflict["reports"]} == {"caregiver-entry"}


def test_different_days_are_change_candidates_not_conflicts():
    rows = [
        {"id": "day-one", "observation_kind": "direct_observation", "epistemic_status": "reported", "subject_label": "Person", "attribute": "breakfast", "value_text": "ate breakfast", "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact", "recorded_at": "2026-12-01T09:00:00+00:00", "observer_caregiver_id": "caregiver-a", "source_passage": "Ate breakfast"},
        {"id": "day-two", "observation_kind": "direct_observation", "epistemic_status": "reported", "subject_label": "Person", "attribute": "breakfast", "value_text": "refused breakfast", "occurred_at": "2026-12-02T08:00:00+00:00", "occurred_at_precision": "exact", "recorded_at": "2026-12-02T09:00:00+00:00", "observer_caregiver_id": "caregiver-b", "source_passage": "Refused breakfast"},
    ]
    result = build_historical_understanding({"retrieval_scan_complete": True, "retrieval_projection_complete": True, "sources": {"evidence_observations": {"status": "available", "items": rows}}})
    assert not any(x["source_type"] == "same_day_caregiver_report_disagreement" for x in result["conflicts"])
    assert any(x.get("source_type") == "observed_value_comparison" for x in result["changes"])


def test_preference_history_keeps_earlier_and_later_statements():
    ctx = {"retrieval_scan_complete": True, "retrieval_projection_complete": True, "sources": {"caregiver_perspectives": {"status": "available", "items": [
        {"id": "pref-old", "claim_type": "preference", "claim_content": "Prefers tea", "timestamp": "2026-12-01T10:00:00+00:00", "caregiver_id": "caregiver-a"},
        {"id": "pref-new", "claim_type": "preference", "claim_content": "Prefers coffee", "timestamp": "2026-12-03T10:00:00+00:00", "caregiver_id": "caregiver-a"},
    ]}}}
    result = build_historical_understanding(ctx)
    history = next(x for x in result["changes"] if x["source_type"] == "documented_preference_history")
    assert history["earlier"]["record_id"] == "pref-old" and history["later"]["record_id"] == "pref-new"
    assert history["earlier"]["recorded_by"] == history["later"]["recorded_by"] == "caregiver-a"
    assert history["earlier"]["source_type"] == "caregiver_perspectives"


def test_person_voice_attribution_survives_historical_evidence_projection():
    record = {
        "id": "identity-observation",
        "field": "persons_voice.identity_individuality",
        "asserted_value": "Gardening and jazz music have been important interests.",
        "source_text": "Her daughter reports that gardening and jazz music have mattered to her for decades.",
        "source_label": "Daughter's account",
        "assertion_status": "reported",
        "epistemic_state": "reported",
        "recorded_at": "2026-12-01T10:00:00+00:00",
        "created_by_caregiver_id": "caregiver-1",
        "source_context": {
            "kind": "persons_voice",
            "category": "identity_individuality",
            "source_kind": "third_party_report",
            "contributor_label": "Daughter",
        },
    }
    superseded = {
        **record,
        "id": "identity-observation-old",
        "assertion_status": "superseded",
        "superseded_by_observation_ids": ["identity-observation"],
        "source_context": {
            "kind": "persons_voice",
            "category": "identity_individuality",
            "source_kind": "caregiver_observation",
            "contributor_label": "Daughter",
            "person_expression": "This must not be treated as her own words.",
        },
    }
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {"assertions": {"status": "available", "items": [record, superseded]}},
    })
    evidence = next(item for item in result["evidence"] if item["record_id"] == "identity-observation")
    correction = next(item for item in result["corrections"] if item["record_id"] == "identity-observation-old")
    attribution = evidence["person_voice_attribution"]
    assert evidence["person_voice_category"] == "identity_individuality"
    assert attribution["source_kind"] == "third_party_report"
    assert attribution["contributor_label"] == "Daughter"
    assert attribution["person_expression"] is None
    assert attribution["currentness"] == "not_established"
    assert "not proof of current wishes" in attribution["interpretation_limit"]
    assert correction["person_voice_category"] == "identity_individuality"
    assert correction["person_voice_attribution"]["source_kind"] == "caregiver_observation"
    assert correction["person_voice_attribution"]["person_expression"] is None

    from app.services.historical_understanding import _person_voice_attribution_from_row
    historical = _person_voice_attribution_from_row({
        "field": "persons_voice.personal_preferences",
        "source_context": {
            "kind": "persons_voice",
            "category": "personal_preferences",
            "source_kind": "historical_person_statement",
            "person_expression": "I always preferred breakfast before getting dressed.",
        },
    })
    assert historical["person_expression"] == "I always preferred breakfast before getting dressed."
    assert historical["currentness"] == "not_established"
    assert "not automatically a current wish" in historical["interpretation_limit"]

    ai_interpretation = _person_voice_attribution_from_row({
        "field": "persons_voice.personal_preferences",
        "source_context": {
            "kind": "persons_voice",
            "category": "personal_preferences",
            "source_kind": "ai_interpretation",
            "person_expression": "This must not be surfaced as the person's own words.",
        },
    })
    assert ai_interpretation["person_expression"] is None
    assert ai_interpretation["wording_status"] == "ai_generated_inference_not_person_expression"
    assert "awaiting caregiver review" in ai_interpretation["interpretation_limit"]


def test_rejected_or_unreviewed_ai_proposals_never_enter_historical_evidence():
    ctx = {"retrieval_scan_complete": True, "retrieval_projection_complete": True, "sources": {"evidence_observations": {"status": "available", "items": [
        {"id": "accepted", "value_text": "Observed", "source_passage": "Observed", "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact", "epistemic_status": "reported"},
        {"id": "rejected", "value_text": "AI guess", "source_passage": "AI guess", "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact", "epistemic_status": "reported", "proposal_status": "rejected"},
        {"id": "pending", "value_text": "Unreviewed AI guess", "source_passage": "Unreviewed AI guess", "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact", "epistemic_status": "reported", "review_status": "pending"},
    ]}}}
    result = build_historical_understanding(ctx)
    assert {x["record_id"] for x in result["evidence"]} == {"accepted"}


def test_no_relevant_evidence_is_explicitly_not_documented():
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"events": {"status": "empty", "items": []}},
    }, "Has appetite changed?")
    assert result["retrieval_status"] == "insufficient"
    assert any(item["status"] == "not_documented" for item in result["missing_information"])
    assert any("does not establish" in item["description"] for item in result["missing_information"])



def test_pending_event_correction_keeps_original_accepted_report_in_historical_evidence():
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {
            "events": {"status": "available", "items": [{
                "id": "event-pending", "status": "recorded",
                "title": "Fall report", "description": "Caregiver reported a fall.",
                "occurred_at": "2026-12-02T08:00:00+00:00",
                "occurred_at_precision": "exact",
                "information_status": "event_correction_pending",
                "pending_corrections": [{"id": "correction-pending", "processing_status": "processing"}],
                "superseded_by_corrections": [{"id": "correction-pending", "processing_status": "processing"}],
            }]},
            "corrections": {"status": "available", "items": [{
                "id": "correction-pending", "target_type": "care_event",
                "target_id": "event-pending", "original_text": "Fall",
                "corrected_text": "Nearly fell", "processing_status": "processing",
                "created_at": "2026-12-02T09:00:00+00:00",
            }]},
        },
    })
    assert any(item["record_id"] == "event-pending" for item in result["evidence"])
    correction = next(item for item in result["corrections"] if item["record_id"] == "correction-pending")
    assert correction["status"] == "processing"
    assert "pending" in correction["interpretation_limit"]



def test_completed_but_unverified_correction_link_does_not_retire_original_event():
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {"events": {"status": "available", "items": [{
            "id": "event-unverified-link", "status": "recorded",
            "title": "Medication report", "description": "Caregiver reported medicine was missed.",
            "occurred_at": "2026-12-02T08:00:00+00:00",
            "occurred_at_precision": "exact",
            "correction_lineage_status": "failed",
            "information_status": "event_currentness_unknown",
            "superseded_by_corrections": [{"id": "orphan-correction", "processing_status": "completed"}],
        }]}},
    })
    assert any(item["record_id"] == "event-unverified-link" for item in result["evidence"])
    assert not any(item.get("record_id") == "event-unverified-link" for item in result["corrections"])


def test_completed_person_linked_event_correction_retires_original_from_current_evidence():
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {
            "events": {"status": "available", "items": [{
                "id": "event-completed", "status": "recorded",
                "title": "Fall report", "description": "Caregiver reported a fall.",
                "occurred_at": "2026-12-02T08:00:00+00:00",
                "occurred_at_precision": "exact",
                "information_status": "historical_event",
                "superseded_by_corrections": [{"id": "correction-completed", "processing_status": "completed"}],
            }]},
            "corrections": {"status": "available", "items": [{
                "id": "correction-completed", "target_type": "care_event",
                "target_id": "event-completed", "original_text": "Fall",
                "corrected_text": "Nearly fell", "processing_status": "completed",
                "created_at": "2026-12-02T09:00:00+00:00",
            }]},
        },
    })
    assert not any(item["record_id"] == "event-completed" for item in result["evidence"])
    retired = next(item for item in result["corrections"] if item.get("record_id") == "event-completed")
    assert retired["status"] == "historical_event"
    assert retired["correction_refs"] == [{"id": "correction-completed", "processing_status": "completed"}]



def test_completed_correction_wording_does_not_claim_target_link_was_verified():
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {"corrections": {"status": "available", "items": [{
            "id": "completed-correction", "target_type": "care_event", "target_id": "unverified-target",
            "original_text": "Original report", "corrected_text": "Corrected report",
            "processing_status": "completed",
        }]}},
    })
    interpretation = result["corrections"][0]["interpretation_limit"].casefold()
    assert "marked as processed" in interpretation
    assert "does not independently verify its target relationship" in interpretation
    assert "linked to its target" not in interpretation


def test_correction_processing_states_are_not_conflated_with_verified_truth():
    rows = [
        {"id": "correction-complete", "target_type": "care_event", "target_id": "event-1",
         "original_text": "Medication not given", "corrected_text": "Medication was given",
         "processing_status": "completed", "created_at": "2026-12-04T10:00:00+00:00",
         "processed_at": "2026-12-04T10:01:00+00:00", "caregiver_id": "caregiver-a"},
        {"id": "correction-pending", "target_type": "care_event", "target_id": "event-2",
         "original_text": "Fell", "corrected_text": "Nearly fell",
         "processing_status": "pending", "created_at": "2026-12-04T11:00:00+00:00",
         "caregiver_id": "caregiver-a"},
        {"id": "correction-failed", "target_type": "care_event", "target_id": "event-3",
         "original_text": "Ate lunch", "corrected_text": "Skipped lunch",
         "processing_status": "failed", "created_at": "2026-12-04T12:00:00+00:00",
         "caregiver_id": "caregiver-a"},
    ]
    result = build_historical_understanding({
        "retrieval_scan_complete": True, "retrieval_projection_complete": True,
        "sources": {"corrections": {"status": "available", "items": rows}},
    })
    corrections = {item["record_id"]: item for item in result["corrections"]}
    assert corrections["correction-complete"]["processed_at"].startswith("2026-12-04")
    assert "not independent verification" in corrections["correction-complete"]["interpretation_limit"]
    assert "pending" in corrections["correction-pending"]["interpretation_limit"]
    assert "failed" in corrections["correction-failed"]["interpretation_limit"]


def test_same_day_disagreement_is_not_reused_as_a_historical_change_signal():
    rows = [
        {"id": "day-one-a", "observation_kind": "direct_observation", "epistemic_status": "reported",
         "subject_label": "Person", "attribute": "breakfast", "value_text": "ate breakfast",
         "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact",
         "recorded_at": "2026-12-01T09:00:00+00:00", "observer_caregiver_id": "caregiver-a", "created_by_caregiver_id": "caregiver-entry",
         "source_passage": "Ate breakfast"},
        {"id": "day-one-b", "observation_kind": "direct_observation", "epistemic_status": "reported",
         "subject_label": "Person", "attribute": "breakfast", "value_text": "refused breakfast",
         "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact",
         "recorded_at": "2026-12-01T09:15:00+00:00", "observer_caregiver_id": "caregiver-b", "created_by_caregiver_id": "caregiver-entry",
         "source_passage": "Refused breakfast"},
        {"id": "day-two", "observation_kind": "direct_observation", "epistemic_status": "reported",
         "subject_label": "Person", "attribute": "breakfast", "value_text": "ate breakfast",
         "occurred_at": "2026-12-02T08:00:00+00:00", "occurred_at_precision": "exact",
         "recorded_at": "2026-12-02T09:00:00+00:00", "observer_caregiver_id": "caregiver-a",
         "source_passage": "Ate breakfast"},
    ]
    result = build_historical_understanding({
        "retrieval_scan_complete": True, "retrieval_projection_complete": True,
        "sources": {"evidence_observations": {"status": "available", "items": rows}},
    })
    assert any(x["source_type"] == "same_day_caregiver_report_disagreement" for x in result["conflicts"])
    assert not any(x.get("source_type") == "observed_value_comparison" for x in result["changes"])


def test_historical_chronology_uses_caregiver_local_calendar_day():
    ctx = {
        "retrieval_scan_complete": True, "retrieval_projection_complete": True,
        "sources": {"events": {"status": "available", "items": [{
            "id": "lagos-date-only", "status": "recorded", "title": "Breakfast observation",
            "occurred_at": "2026-11-30T23:00:00+00:00",
            "occurred_at_precision": "date", "occurred_at_timezone": "Africa/Lagos",
            "recorded_at": "2026-12-04T10:00:00+00:00",
        }]}},
    }
    result = build_historical_understanding(ctx)
    item = result["evidence"][0]
    assert item["event_day"] == "2026-12-01"
    assert result["event_range"]["from"] == "2026-12-01"
    assert item["chronology_order"] == "date_group_only"


def test_two_same_day_observations_do_not_count_as_multi_day_history():
    ctx = {"retrieval_scan_complete": True, "retrieval_projection_complete": True,
           "sources": {"events": {"status": "available", "items": [
               {"id": "same-day-a", "status": "recorded", "title": "Woke once",
                "occurred_at": "2026-12-01T02:00:00+00:00", "occurred_at_precision": "exact"},
               {"id": "same-day-b", "status": "recorded", "title": "Woke again",
                "occurred_at": "2026-12-01T04:00:00+00:00", "occurred_at_precision": "exact"},
           ]}}}
    result = build_historical_understanding(ctx)
    assert any("multiple event days" in item for item in result["limitations"])
    assert result["patterns"] == []


def test_preference_history_never_mixes_event_time_and_recording_time():
    ctx = {
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {
            "assertions": {"status": "available", "items": [
                {"id": "event-dated", "assertion_kind": "preference", "field": "drink",
                 "asserted_value": "tea", "event_time_text": "2026-11-20",
                 "observed_at": "2026-11-20T09:00:00+00:00",
                 "epistemic_state": "reported", "assertion_status": "active"},
            ]},
            "caregiver_perspectives": {"status": "available", "items": [
                {"id": "record-only", "claim_type": "preference", "claim_content": "Prefers coffee",
                 "timestamp": "2026-11-25T09:00:00+00:00", "caregiver_id": "caregiver-a"},
            ]},
        },
    }
    result = build_historical_understanding(ctx)
    assert not any(
        item.get("source_type") == "documented_preference_history"
        for item in result["changes"]
    )


def test_preference_report_sequence_is_not_claimed_as_real_world_change():
    ctx = {
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {"caregiver_perspectives": {"status": "available", "items": [
            {"id": "pref-old", "claim_type": "preference", "claim_content": "Prefers tea",
             "timestamp": "2026-12-01T10:00:00+00:00", "caregiver_id": "caregiver-a"},
            {"id": "pref-new", "claim_type": "preference", "claim_content": "Prefers coffee",
             "timestamp": "2026-12-03T10:00:00+00:00", "caregiver_id": "caregiver-a"},
        ]}},
    }
    result = build_historical_understanding(ctx)
    history = next(
        item for item in result["changes"]
        if item.get("source_type") == "documented_preference_history"
    )
    assert history["ordering_basis"] == "recorded_at"
    assert history["status"] == "documented_preference_report_sequence"
    assert "not proof" in history["interpretation_limit"]


def test_historical_projection_limit_is_disclosed_and_not_reported_complete():
    rows = [
        {
            "id": f"event-{index}",
            "status": "recorded",
            "title": f"Care observation {index}",
            "occurred_at": f"2026-10-{(index % 28) + 1:02d}T08:00:00+00:00",
            "occurred_at_precision": "exact",
            "recorded_at": f"2026-12-03T09:{index % 60:02d}:00+00:00",
            "created_by_caregiver_id": "caregiver-a",
        }
        for index in range(41)
    ]
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"events": {"status": "available", "items": rows}},
    })
    assert len(result["evidence"]) == 40
    assert result["retrieval_status"] == "insufficient"
    assert result["coverage"]["historical_projection_complete"] is False
    assert "evidence" in result["coverage"]["truncated_sections"]
    assert any("presentation limit" in item for item in result["limitations"])


def test_approximate_same_day_preference_reports_do_not_create_a_change_sequence():
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {"assertions": {"status": "available", "items": [
            {
                "id": "preference-tea", "assertion_kind": "preference",
                "field": "drink", "asserted_value": "tea",
                "observed_at": "2026-12-01T08:00:00+00:00",
                "occurred_at_precision": "approximate",
                "epistemic_state": "reported", "assertion_status": "accepted",
            },
            {
                "id": "preference-coffee", "assertion_kind": "preference",
                "field": "drink", "asserted_value": "coffee",
                "observed_at": "2026-12-01T18:00:00+00:00",
                "occurred_at_precision": "approximate",
                "epistemic_state": "reported", "assertion_status": "accepted",
            },
        ]}},
    })
    assert not any(
        item.get("source_type") == "documented_preference_history"
        for item in result["changes"]
    )


def test_date_level_preference_history_orders_days_without_claiming_within_day_order():
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {"assertions": {"status": "available", "items": [
            {
                "id": "preference-tea", "assertion_kind": "preference",
                "field": "drink", "asserted_value": "tea",
                "observed_at": "2026-12-01T00:00:00+00:00",
                "occurred_at_precision": "date",
                "epistemic_state": "reported", "assertion_status": "accepted",
            },
            {
                "id": "preference-coffee", "assertion_kind": "preference",
                "field": "drink", "asserted_value": "coffee",
                "observed_at": "2026-12-03T00:00:00+00:00",
                "occurred_at_precision": "date",
                "epistemic_state": "reported", "assertion_status": "accepted",
            },
        ]}},
    })
    history = next(
        item for item in result["changes"]
        if item.get("source_type") == "documented_preference_history"
    )
    assert history["ordering_basis"] == "event_day"
    assert history["earlier"]["record_id"] == "preference-tea"
    assert history["later"]["record_id"] == "preference-coffee"
    assert "exact within-day order is unknown" in history["interpretation_limit"]


def test_approximate_observation_comparison_uses_day_groups_not_clock_order():
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {"evidence_observations": {"status": "available", "items": [
            {
                "id": "sleep-old-a", "observation_kind": "direct_observation",
                "subject_label": "Person", "attribute": "sleep",
                "value_text": "woke once", "source_passage": "Woke once",
                "occurred_at": "2026-12-01T03:00:00+00:00",
                "occurred_at_precision": "approximate",
            },
            {
                "id": "sleep-old-b", "observation_kind": "direct_observation",
                "subject_label": "Person", "attribute": "sleep",
                "value_text": "woke once", "source_passage": "Woke once",
                "occurred_at": "2026-12-01T22:00:00+00:00",
                "occurred_at_precision": "approximate",
            },
            {
                "id": "sleep-new", "observation_kind": "direct_observation",
                "subject_label": "Person", "attribute": "sleep",
                "value_text": "woke repeatedly", "source_passage": "Woke repeatedly",
                "occurred_at": "2026-12-03T12:00:00+00:00",
                "occurred_at_precision": "approximate",
            },
        ]}},
    })
    comparison = next(
        item for item in result["changes"]
        if item.get("source_type") == "observed_value_comparison"
    )
    assert comparison["ordering_basis"] == "event_day"
    assert set(comparison["earlier_record_ids"]) == {"sleep-old-a", "sleep-old-b"}
    assert comparison["later_record_ids"] == ["sleep-new"]
    assert comparison["event_dates"] == ["2026-12-01", "2026-12-03"]


def test_recurrence_candidate_carries_each_supporting_record_epistemic_and_time_provenance():
    rows = [
        {
            "id": f"sleep-{day}", "observation_kind": "direct_observation",
            "epistemic_status": "reported" if day != 3 else "uncertain",
            "subject_label": "Person", "attribute": "sleep",
            "value_text": "woke overnight", "source_passage": "Woke overnight",
            "occurred_at": f"2026-12-0{day}T02:00:00+00:00",
            "occurred_at_precision": "date" if day == 2 else "exact",
            "recorded_at": f"2026-12-04T10:0{day}:00+00:00",
            "observer_caregiver_id": f"caregiver-{day}",
        }
        for day in (1, 2, 3)
    ]
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {"evidence_observations": {"status": "available", "items": rows}},
    })
    pattern = result["patterns"][0]
    assert pattern["occurrence_count"] == 3
    assert pattern["supporting_record_count"] == 3
    assert pattern["supporting_records_truncated"] is False
    assert {item["record_id"] for item in pattern["supporting_records"]} == {
        "sleep-1", "sleep-2", "sleep-3"
    }
    assert "uncertain" in pattern["epistemic_statuses"]
    assert "date" in pattern["event_time_precisions"]
    assert pattern["status"] == "documented_recurrence_candidate"


def test_unreviewed_document_extraction_is_not_accepted_historical_evidence():
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"document_extractions": {"status": "available", "items": [{
            "id": "unreviewed-document-extraction",
            "source_evidence_id": "original-document",
            "source_text": "The discharge document mentions interrupted sleep.",
            "extraction_status": "available",
            "created_at": "2026-12-02T10:00:00+00:00",
            "caregiver_id": "caregiver-a",
            "information_status": "document_extracted_unreviewed",
        }]}},
    })
    assert result["evidence"] == []
    assert result["patterns"] == []
    assert result["retrieval_status"] == "insufficient"
    assert result["document_sources"][0]["record_id"] == "unreviewed-document-extraction"
    assert result["document_sources"][0]["source_evidence_id"] == "original-document"
    assert result["document_sources"][0]["information_status"] == "document_extracted_unreviewed"
    assert any(
        item["status"] == "document_extracted_unreviewed"
        for item in result["missing_information"]
    )


def test_exact_preference_history_orders_absolute_instants_not_iso_offset_strings():
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {"assertions": {"status": "available", "items": [
            {
                "id": "preference-tea", "assertion_kind": "preference",
                "field": "drink", "asserted_value": "tea",
                "observed_at": "2026-12-01T10:00:00+02:00",
                "occurred_at_precision": "exact",
                "epistemic_state": "reported", "assertion_status": "accepted",
            },
            {
                "id": "preference-coffee", "assertion_kind": "preference",
                "field": "drink", "asserted_value": "coffee",
                "observed_at": "2026-12-01T09:00:00+00:00",
                "occurred_at_precision": "exact",
                "epistemic_state": "reported", "assertion_status": "accepted",
            },
        ]}},
    })
    history = next(
        item for item in result["changes"]
        if item.get("source_type") == "documented_preference_history"
    )
    assert history["ordering_basis"] == "event_time"
    assert history["earlier"]["record_id"] == "preference-tea"
    assert history["later"]["record_id"] == "preference-coffee"


def test_exact_clock_without_timezone_is_not_promoted_to_absolute_chronology():
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {"assertions": {"status": "available", "items": [
            {
                "id": "preference-tea", "assertion_kind": "preference",
                "field": "drink", "asserted_value": "tea",
                "observed_at": "2026-12-01T08:00:00",
                "occurred_at_precision": "exact",
                "epistemic_state": "reported", "assertion_status": "accepted",
            },
            {
                "id": "preference-coffee", "assertion_kind": "preference",
                "field": "drink", "asserted_value": "coffee",
                "observed_at": "2026-12-02T08:00:00",
                "occurred_at_precision": "exact",
                "epistemic_state": "reported", "assertion_status": "accepted",
            },
        ]}},
    })
    assert not any(
        item.get("source_type") == "documented_preference_history"
        for item in result["changes"]
    )


def test_exact_event_chronology_compares_timezone_offsets_as_instants():
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {"events": {"status": "available", "items": [
            {
                "id": "event-later", "status": "recorded", "title": "Later event",
                "occurred_at": "2026-12-01T09:00:00+00:00",
                "occurred_at_precision": "exact",
            },
            {
                "id": "event-earlier", "status": "recorded", "title": "Earlier event",
                "occurred_at": "2026-12-01T10:00:00+02:00",
                "occurred_at_precision": "exact",
            },
        ]}},
    })
    assert [item["record_id"] for item in result["evidence"]] == [
        "event-earlier", "event-later"
    ]
    assert all(
        item["chronology_order"] == "exact_timestamp"
        for item in result["evidence"]
    )





def test_preference_report_sequence_compares_recorded_times_as_instants():
    rows = [
        {"id": "later", "observation_kind": "preference", "subject_label": "Person", "attribute": "drink", "value_text": "Tea", "occurred_at": None, "recorded_at": "2026-12-03T10:00:00+02:00", "source_passage": "Prefers tea"},
        {"id": "earlier", "observation_kind": "preference", "subject_label": "Person", "attribute": "drink", "value_text": "Water", "occurred_at": None, "recorded_at": "2026-12-03T09:00:00+00:00", "source_passage": "Prefers water"},
    ]
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {"evidence_observations": {"status": "available", "items": rows}},
    })
    change = next(item for item in result["changes"] if item["source_type"] == "documented_preference_history")
    assert change["ordering_basis"] == "recorded_at"
    assert change["earlier"]["record_id"] == "later"
    assert change["later"]["record_id"] == "earlier"
    assert change["status"] == "documented_preference_report_sequence"

def test_conflict_projection_preserves_resolution_scope_and_append_only_history():
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {
            "contradictions": {"status": "available", "items": [{
                "id": "conflict-1", "person_id": "person-a", "subject_type": "person",
                "subject_id": "person-a", "field": "mobility", "description": "Reports differ on transfer support.",
                "resolution_status": "partially_resolved", "resolution_notes": "Two-person support was confirmed for mornings.",
                "resolution_scope": "Morning transfers only", "unresolved_remainder": "Evening support remains unknown.",
                "source_assertion_ids": ["assertion-a", "assertion-b"],
                "evidence_ids": ["evidence-a", "evidence-b"],
                "resolved_by_caregiver_id": "caregiver-a", "resolved_at": "2026-12-03T12:00:00+00:00",
            }]},
            "contradiction_resolution_events": {"status": "available", "items": [{
                "id": "resolution-event-1", "contradiction_id": "conflict-1", "previous_status": "unresolved",
                "new_status": "partially_resolved", "rationale": "The reports applied to different times of day.",
                "resolution_scope": "Morning transfers only", "unresolved_remainder": "Evening support remains unknown.",
                "evidence_ids": ["evidence-a"], "actor_caregiver_id": "caregiver-a",
                "created_at": "2026-12-03T12:00:00+00:00",
            }]},
        },
    })
    conflict = result["conflicts"][0]
    assert conflict["status"] == "partially_resolved"
    assert conflict["resolution_scope"] == "Morning transfers only"
    assert conflict["unresolved_remainder"] == "Evening support remains unknown."
    assert conflict["source_assertion_ids"] == ["assertion-a", "assertion-b"]
    assert conflict["resolution_history"][0]["new_status"] == "partially_resolved"
    assert conflict["resolution_history"][0]["actor_caregiver_id"] == "caregiver-a"

def test_historical_snapshot_manifest_is_stable_and_content_sensitive_without_exposing_source_text():
    first = {
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {
            "events": {"status": "available", "items": [
                {"id": "event-b", "title": "Private care detail B"},
                {"id": "event-a", "title": "Private care detail A"},
            ]},
        },
    }
    reordered = {
        **first,
        "sources": {
            "events": {"status": "available", "items": list(reversed(first["sources"]["events"]["items"]))},
        },
    }
    changed = {
        **first,
        "sources": {
            "events": {"status": "available", "items": [
                {"id": "event-b", "title": "Private care detail B"},
                {"id": "event-a", "title": "Corrected private care detail A"},
            ]},
        },
    }
    result = build_historical_understanding(first)
    reordered_result = build_historical_understanding(reordered)
    changed_result = build_historical_understanding(changed)
    manifest = result["reproducibility"]
    assert manifest["algorithm_version"] == "historical-understanding.v18-longitudinal-attribute-comparison"
    assert manifest["snapshot_status"] == "complete_retrieved_projection"
    assert manifest["source_snapshot_sha256"] == reordered_result["reproducibility"]["source_snapshot_sha256"]
    assert manifest["source_snapshot_sha256"] != changed_result["reproducibility"]["source_snapshot_sha256"]
    assert "Private care detail" not in str(manifest)
    assert len(manifest["source_manifest"]["events"]["records"]) == 2


def test_historical_snapshot_manifest_marks_partial_retrieval_as_partial():
    result = build_historical_understanding({
        "retrieval_scan_complete": False,
        "retrieval_projection_complete": True,
        "history_coverage": "partial_source_history",
        "sources": {"events": {"status": "partial", "items": [{"id": "event-1", "title": "Care detail"}]}},
    })
    assert result["reproducibility"]["snapshot_status"] == "partial_retrieved_projection"
    assert result["retrieval_status"] == "insufficient"

def test_exact_naive_preference_times_use_the_recorded_source_timezone():
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {"assertions": {"status": "available", "items": [
            {
                "id": "preference-tea", "assertion_kind": "preference",
                "field": "drink", "asserted_value": "tea",
                "observed_at": "2026-12-01T08:00:00",
                "occurred_at_precision": "exact",
                "occurred_at_timezone": "Africa/Lagos",
                "epistemic_state": "reported", "assertion_status": "accepted",
            },
            {
                "id": "preference-coffee", "assertion_kind": "preference",
                "field": "drink", "asserted_value": "coffee",
                "observed_at": "2026-12-02T08:00:00",
                "occurred_at_precision": "exact",
                "occurred_at_timezone": "Africa/Lagos",
                "epistemic_state": "reported", "assertion_status": "accepted",
            },
        ]}},
    })
    history = next(
        item for item in result["changes"]
        if item.get("source_type") == "documented_preference_history"
    )
    assert history["ordering_basis"] == "event_time"
    assert history["earlier"]["record_id"] == "preference-tea"
    assert history["later"]["record_id"] == "preference-coffee"


def test_unresolved_conflicts_are_prioritized_and_partial_remainder_survives_prompt_projection():
    from app.services.lcr_context import format_lcr_context_for_prompt

    context = {
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {
            "contradictions": {"status": "available", "items": [
                {"id": "closed", "resolution_status": "resolved", "description": "A previously closed disagreement."},
                {"id": "partial", "resolution_status": "resolved", "description": "Morning support was agreed.",
                 "resolution_scope": "Morning only", "unresolved_remainder": "Evening transfer support is still disputed."},
                {"id": "open", "resolution_status": "open", "description": "The current transfer method remains disputed."},
            ]},
            "contradiction_resolution_events": {"status": "available", "items": [
                {"id": f"event-{i}", "contradiction_id": "partial", "previous_status": "open",
                 "new_status": "partially_resolved", "rationale": f"Review step {i}",
                 "resolution_scope": "Morning only", "unresolved_remainder": "Evening transfer support is still disputed.",
                 "created_at": f"2026-12-{i:02d}T10:00:00+00:00"}
                for i in range(1, 9)
            ]},
        },
    }
    result = build_historical_understanding(context)
    assert [item["record_id"] for item in result["conflicts"]] == ["partial", "open", "closed"]
    partial = result["conflicts"][0]
    assert partial["resolution_attention"] == "unresolved_remainder"
    assert partial["unresolved_remainder"] == "Evening transfer support is still disputed."
    assert partial["resolution_history_count"] == 8
    assert partial["resolution_history_truncated"] is True
    assert len(partial["resolution_history"]) == 5
    prompt = format_lcr_context_for_prompt({**context, "historical_understanding": result})
    assert "Evening transfer support is still disputed." in prompt
    assert '"resolution_attention":"unresolved_remainder"' in prompt
    assert '"resolution_history_count":8' in prompt
    assert '"contradiction_resolution_history_source"' in prompt
    assert "[contradiction_resolution_events;" not in prompt


def test_conflict_resolution_history_does_not_lexically_order_unknown_timezone_timestamps():
    context = {
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {
            "contradictions": {"status": "available", "items": [
                {"id": "conflict-time", "resolution_status": "partially_resolved",
                 "unresolved_remainder": "The evening schedule remains disputed."}
            ]},
            "contradiction_resolution_events": {"status": "available", "items": [
                {"id": "z-event", "contradiction_id": "conflict-time", "created_at": "2026-12-03T09:00:00",
                 "new_status": "partially_resolved"},
                {"id": "a-event", "contradiction_id": "conflict-time", "created_at": "2026-12-03T11:00:00+03:00",
                 "new_status": "partially_resolved"},
            ]},
        },
    }
    result = build_historical_understanding(context)
    history = result["conflicts"][0]["resolution_history"]
    assert [item["event_id"] for item in history] == ["a-event", "z-event"]
    assert {item["chronology_order"] for item in history} == {"recorded_timestamp_timezone_unknown"}


def test_orphaned_conflict_resolution_history_is_reported_as_missing_dependency():
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {
            "contradictions": {"status": "available", "items": []},
            "contradiction_resolution_events": {"status": "available", "items": [{
                "id": "orphan-resolution", "contradiction_id": "not-retrieved",
                "rationale": "Do not present this as a care conclusion.",
                "new_status": "resolved", "created_at": "2026-12-03T10:00:00+00:00",
            }]},
        },
    })
    assert result["conflicts"] == []
    orphan = next(item for item in result["missing_information"]
                  if item["source_type"] == "contradiction_resolution_events")
    assert orphan["record_id"] == "orphan-resolution"
    assert orphan["status"] == "parent_contradiction_not_retrieved"
    assert "parent contradiction" in orphan["description"]


def test_personal_baseline_understanding_unifies_caregiver_review_and_covered_history():
    context = {
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {
            "assertions": {
                "status": "available",
                "items": [{
                    "id": "baseline-assertion",
                    "is_baseline": True,
                    "assertion_status": "accepted",
                    "epistemic_state": "reported",
                    "updated_by_caregiver_id": "caregiver-reviewer",
                    "subject_type": "person",
                    "subject_id": "person-1",
                    "field": "dementia_profile.usual_sleep",
                    "asserted_value": "Usually sleeps through the night",
                    "source_context": {"source_observation_id": "observation-reviewed"},
                    "evidence_ids": ["evidence-1"],
                }],
            },
            "evidence_observations": {
                "status": "available",
                "items": [
                    {
                        "id": "observation-reviewed",
                        "is_baseline": True,
                        "epistemic_status": "observed",
                        "attribute": "sleep",
                        "value_text": "Usually sleeps through the night",
                        "created_by_caregiver_id": "caregiver-reporter",
                    },
                    {
                        "id": "observation-pending",
                        "is_baseline": True,
                        "epistemic_status": "observed",
                        "attribute": "dressing",
                        "value_text": "Dresses independently",
                        "created_by_caregiver_id": "caregiver-reporter",
                    },
                ],
            },
            "baselines": {
                "status": "available",
                "items": [
                    {
                        "id": "baseline-stable",
                        "subject_type": "daily_activity",
                        "subject_id": "dressing",
                        "window_start": "2026-08-01T00:00:00+00:00",
                        "window_end": "2026-10-01T00:00:00+00:00",
                        "event_count": 12,
                        "frequency_per_period": 4.0,
                        "confidence": "high",
                        "is_stable": True,
                        "coverage_status": "covered",
                        "history_completeness": "complete",
                        "observation_density": 1.0,
                        "analysis_version": "longitudinal-baseline-v6-subject-scope-temporal-confidence",
                        "documentation_bias_flag": False,
                        "evidence_ids": ["event-1", "event-2"],
                        "is_active": True,
                    },
                    {
                        "id": "baseline-provisional",
                        "subject_type": "mobility",
                        "subject_id": "walking",
                        "window_start": "2026-08-01T00:00:00+00:00",
                        "window_end": "2026-10-01T00:00:00+00:00",
                        "event_count": 3,
                        "frequency_per_period": None,
                        "confidence": "low",
                        "is_stable": False,
                        "coverage_status": "unknown",
                        "history_completeness": "complete",
                        "observation_density": None,
                        "analysis_version": "longitudinal-baseline-v6-subject-scope-temporal-confidence",
                        "documentation_bias_flag": True,
                        "evidence_ids": ["event-3"],
                        "is_active": True,
                    },
                ],
            },
        },
    }
    result = build_historical_understanding(context)
    understanding = result["personal_baseline_understanding"]

    assert understanding["status"] == "available"
    assert understanding["caregiver_designated"]["established_count"] == 1
    assert understanding["caregiver_designated"]["pending_review_count"] == 1
    assert understanding["caregiver_designated"]["established"][0]["record_id"] == "baseline-assertion"
    assert understanding["caregiver_designated"]["pending_review"][0]["record_id"] == "observation-pending"
    assert understanding["historical_baselines"][0]["baseline_state"] == "established"
    provisional = next(row for row in understanding["historical_baselines"] if row["baseline_id"] == "baseline-provisional")
    assert provisional["baseline_state"] == "provisional"
    assert provisional["frequency_per_period"] is None
    assert understanding["established_historical_baseline_count"] == 1
    assert understanding["provisional_historical_baseline_count"] == 1


def test_relationship_projection_uses_latest_version_and_preserves_retraction_history():
    context = {
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {
            "relationships": {
                "status": "available",
                "returned_history_complete": True,
                "candidate_count": 2,
                "has_more": False,
                "items": [
                    {
                        "id": "relation-v1", "source_type": "situation", "source_id": "s1",
                        "relationship_type": "related_to", "relationship_version": 1,
                        "target_type": "situation", "target_id": "s2",
                        "source_endpoint_status": "verified_same_person",
                        "target_endpoint_status": "verified_same_person",
                        "source_endpoint": {"id": "event-a", "label": "Evening walk", "description": "Caregiver recorded a walk."},
                        "target_endpoint": {"id": "event-b", "label": "Mobility support", "description": "Help was needed after the walk."},
                        "created_at": "2026-12-01T10:00:00+00:00",
                    },
                    {
                        "id": "relation-v2", "source_type": "situation", "source_id": "s1",
                        "relationship_type": "unrelated_to", "relationship_version": 2,
                        "target_type": "situation", "target_id": "s2",
                        "source_endpoint_status": "verified_same_person",
                        "target_endpoint_status": "verified_same_person",
                        "created_at": "2026-12-02T10:00:00+00:00",
                    },
                ],
            },
        },
    }
    result = build_historical_understanding(context)
    relationships = result["relationships"]
    assert relationships["history_complete"] is True
    assert relationships["active_relationship_count"] == 0
    assert relationships["retracted_relationship_count"] == 1
    states = {row["relationship_id"]: row["lifecycle_status"] for row in relationships["history"]}
    assert states == {"relation-v2": "retracted", "relation-v1": "superseded_version"}


def test_active_relationship_requires_both_same_person_endpoints_and_never_establishes_cause():
    context = {
        "sources": {
            "relationships": {
                "status": "available",
                "returned_history_complete": True,
                "candidate_count": 2,
                "has_more": False,
                "items": [
                    {
                        "id": "verified-link", "source_type": "care_event", "source_id": "event-a",
                        "relationship_type": "related_to", "relationship_version": 1,
                        "target_type": "care_event", "target_id": "event-b",
                        "source_endpoint_status": "verified_same_person",
                        "target_endpoint_status": "verified_same_person",
                        "created_at": "2026-12-01T10:00:00+00:00",
                    },
                    {
                        "id": "foreign-link", "source_type": "care_event", "source_id": "event-a",
                        "relationship_type": "possible_contributor", "relationship_version": 1,
                        "target_type": "care_event", "target_id": "other-person-event",
                        "source_endpoint_status": "verified_same_person",
                        "target_endpoint_status": "not_found_in_same_person",
                        "created_at": "2026-12-02T10:00:00+00:00",
                    },
                ],
            },
        },
    }
    result = build_historical_understanding(context)
    relationships = result["relationships"]
    assert relationships["active_relationship_count"] == 1
    assert relationships["active_relationships"][0]["relationship_id"] == "verified-link"
    assert relationships["active_relationships"][0]["causal_interpretation"] == "not_established"
    assert relationships["active_relationships"][0]["source_endpoint"]["label"] == "Evening walk"
    assert relationships["active_relationships"][0]["target_endpoint"]["label"] == "Mobility support"
    foreign = next(row for row in relationships["history"] if row["relationship_id"] == "foreign-link")
    assert foreign["lifecycle_status"] == "endpoint_unverified"


def test_partial_relationship_history_is_never_reported_complete():
    result = build_historical_understanding({
        "sources": {
            "relationships": {
                "status": "partial",
                "returned_history_complete": False,
                "candidate_count": 900,
                "has_more": True,
                "items": [],
            },
        },
    })
    assert result["relationships"]["status"] == "partial"
    assert result["relationships"]["history_complete"] is False
    assert result["relationships"]["has_more"] is True


def test_empty_complete_relationship_history_is_available_not_missing():
    result = build_historical_understanding({
        "sources": {
            "relationships": {
                "status": "empty",
                "returned_history_complete": True,
                "candidate_count": 0,
                "has_more": False,
                "items": [],
            },
        },
    })
    assert result["relationships"]["status"] == "available"
    assert result["relationships"]["history_complete"] is True
    assert result["relationships"]["active_relationship_count"] == 0


def test_relationship_presentation_limit_downgrades_completeness():
    rows = [
        {
            "id": f"relationship-{index}",
            "source_type": "care_event",
            "source_id": f"event-a-{index}",
            "relationship_type": "related_to",
            "relationship_version": 1,
            "target_type": "care_event",
            "target_id": f"event-b-{index}",
            "source_endpoint_status": "verified_same_person",
            "target_endpoint_status": "verified_same_person",
            "created_at": f"2026-12-{(index % 28) + 1:02d}T10:00:00+00:00",
        }
        for index in range(81)
    ]
    result = build_historical_understanding({
        "sources": {
            "relationships": {
                "status": "available",
                "returned_history_complete": True,
                "candidate_count": 81,
                "has_more": False,
                "items": rows,
            },
        },
    })
    assert result["relationships"]["status"] == "partial"
    assert result["relationships"]["history_complete"] is False
    assert result["relationships"]["history_truncated"] is True
    assert result["relationships"]["has_more"] is True
    assert len(result["relationships"]["history"]) == 80


def test_decision_outcomes_are_attached_only_to_verified_same_person_decisions():
    context = {
        "sources": {
            "decisions": {
                "status": "available",
                "returned_history_complete": True,
                "items": [
                    {
                        "id": "decision-a",
                        "title": "Trial evening support",
                        "decision_text": "Family agreed to trial evening support.",
                        "decision_status": "recorded",
                        "decided_at": "2026-12-01T10:00:00+00:00",
                        "created_at": "2026-12-01T10:05:00+00:00",
                        "evidence_ids": ["evidence-a"],
                        "evidence_reference_status": "verified_same_person",
                    },
                    {
                        "id": "decision-b",
                        "title": "Review transport",
                        "decision_text": "Family will review transport arrangements.",
                        "decision_status": "recorded",
                        "created_at": "2026-12-02T10:00:00+00:00",
                        "evidence_ids": [],
                    },
                ],
            },
            "decision_outcomes": {
                "status": "available",
                "returned_history_complete": True,
                "items": [
                    {
                        "id": "outcome-a",
                        "decision_id": "decision-a",
                        "decision_link_status": "verified_same_person",
                        "outcome_status": "observed",
                        "description": "Caregiver reported that evening support began.",
                        "observed_at": "2026-12-03T10:00:00+00:00",
                        "created_at": "2026-12-03T10:05:00+00:00",
                        "is_intended_outcome": False,
                        "evidence_ids": [],
                        "source_event_ids": ["event-a"],
                        "source_event_reference_status": "verified_same_person",
                    },
                    {
                        "id": "outcome-foreign",
                        "decision_id": "decision-b",
                        "decision_link_status": "not_found_in_same_person",
                        "outcome_status": "observed",
                        "description": "This outcome must not be attached.",
                        "created_at": "2026-12-04T10:00:00+00:00",
                    },
                ],
            },
        },
    }
    result = build_historical_understanding(context)["decision_support"]
    by_id = {row["decision_id"]: row for row in result["decisions"]}
    assert result["status"] == "available"
    assert by_id["decision-a"]["outcome_status"] == "outcome_recorded"
    assert by_id["decision-a"]["outcome_ids"] == ["outcome-a"]
    assert by_id["decision-b"]["outcome_status"] == "no_outcome_recorded_in_complete_retrieval"
    assert result["unlinked_outcome_count"] == 1
    assert all(row["decision_id"] != "decision-b" for row in result["outcomes"] if row["decision_link_status"] == "verified_same_person")
    assert result["follow_up_candidate_count"] == 1


def test_incomplete_decision_history_does_not_create_missing_outcome_followups():
    result = build_historical_understanding({
        "sources": {
            "decisions": {
                "status": "partial",
                "returned_history_complete": False,
                "has_more": True,
                "items": [{"id": "decision-a", "decision_text": "Review support", "decision_status": "recorded"}],
            },
            "decision_outcomes": {
                "status": "empty",
                "returned_history_complete": True,
                "items": [],
            },
        },
    })["decision_support"]
    assert result["history_complete"] is False
    assert result["decisions"][0]["outcome_status"] == "outcome_not_returned_or_history_incomplete"
    assert result["follow_up_candidate_count"] == 0


def test_incomplete_outcome_history_does_not_create_a_missing_outcome_conclusion():
    result = build_historical_understanding({
        "sources": {
            "decisions": {
                "status": "available",
                "returned_history_complete": True,
                "items": [{"id": "decision-a", "decision_text": "Review support", "decision_status": "recorded"}],
            },
            "decision_outcomes": {
                "status": "partial",
                "returned_history_complete": False,
                "has_more": True,
                "items": [],
            },
        },
    })["decision_support"]
    assert result["history_complete"] is False
    assert result["decisions"][0]["outcome_status"] == "outcome_not_returned_or_history_incomplete"
    assert result["follow_up_candidate_count"] == 0


def test_closed_or_withdrawn_decisions_do_not_create_missing_outcome_followups():
    result = build_historical_understanding({
        "sources": {
            "decisions": {
                "status": "available",
                "returned_history_complete": True,
                "items": [
                    {"id": "completed", "decision_text": "Completed decision", "decision_status": "completed"},
                    {"id": "cancelled", "decision_text": "Cancelled decision", "decision_status": "cancelled"},
                    {"id": "proposed", "decision_text": "Proposed decision", "decision_status": "proposed"},
                ],
            },
            "decision_outcomes": {
                "status": "empty",
                "returned_history_complete": True,
                "items": [],
            },
        },
    })["decision_support"]
    states = {row["decision_id"]: row["lifecycle_status"] for row in result["decisions"]}
    assert states["completed"] == "closed"
    assert states["cancelled"] == "closed"
    assert states["proposed"] == "proposed_or_unreviewed"
    assert result["follow_up_candidate_count"] == 0


def test_shared_caregiver_perspectives_remain_attributed_and_are_not_resolved_into_consensus():
    result = build_historical_understanding({
        "sources": {
            "caregiver_perspectives": {
                "status": "available",
                "returned_history_complete": True,
                "items": [
                    {
                        "id": "perspective-a", "caregiver_id": "caregiver-a",
                        "claim_type": "support_preference",
                        "claim_content": "She prefers help in the morning.",
                        "context": "morning support routine",
                        "is_promoted_to_shared": True,
                        "timestamp": "2026-12-01T09:00:00+00:00",
                    },
                    {
                        "id": "perspective-b", "caregiver_id": "caregiver-b",
                        "claim_type": "support_preference",
                        "claim_content": "She prefers help later in the day.",
                        "context": "morning support routine",
                        "is_promoted_to_shared": True,
                        "timestamp": "2026-12-02T09:00:00+00:00",
                    },
                    {
                        "id": "perspective-private", "caregiver_id": "caregiver-c",
                        "claim_type": "support_preference",
                        "claim_content": "Private perspective must not be exposed here.",
                        "is_promoted_to_shared": False,
                    },
                ],
            },
        },
    })["caregiver_perspectives"]
    assert result["status"] == "available"
    assert result["history_complete"] is True
    assert result["private_perspective_count_not_included"] == 1
    assert result["different_perspective_count"] == 1
    difference = result["differences"][0]
    assert difference["status"] == "different_shared_perspectives"
    assert {item["caregiver_id"] for item in difference["statements"]} == {"caregiver-a", "caregiver-b"}
    assert {item["record_id"] for item in difference["statements"]} == {"perspective-a", "perspective-b"}
    assert "does not decide which account is correct" in difference["interpretation_limit"]
    assert all("Private perspective" not in item["content"] for item in result["statements"])


def test_incomplete_shared_perspective_history_is_not_reported_complete():
    result = build_historical_understanding({
        "sources": {
            "caregiver_perspectives": {
                "status": "partial",
                "returned_history_complete": False,
                "has_more": True,
                "items": [
                    {
                        "id": "perspective-a", "caregiver_id": "caregiver-a",
                        "claim_type": "support_preference", "claim_content": "Morning support.",
                        "is_promoted_to_shared": True,
                    },
                ],
            },
        },
    })["caregiver_perspectives"]
    assert result["history_complete"] is False
    assert result["status"] == "partial"
    assert result["has_more"] is True


def test_different_claims_without_shared_context_are_not_assumed_to_conflict():
    result = build_historical_understanding({
        "sources": {
            "caregiver_perspectives": {
                "status": "available",
                "returned_history_complete": True,
                "items": [
                    {
                        "id": "perspective-a", "caregiver_id": "caregiver-a",
                        "claim_type": "support_preference", "claim_content": "Morning support.",
                        "is_promoted_to_shared": True,
                    },
                    {
                        "id": "perspective-b", "caregiver_id": "caregiver-b",
                        "claim_type": "support_preference", "claim_content": "Evening support.",
                        "is_promoted_to_shared": True,
                    },
                ],
            },
        },
    })["caregiver_perspectives"]
    assert result["statement_count"] == 2
    assert result["different_perspective_count"] == 0


def test_has_more_overrides_inconsistent_complete_flags_for_decision_history():
    result = build_historical_understanding({
        "sources": {
            "decisions": {
                "status": "available",
                "returned_history_complete": True,
                "has_more": True,
                "items": [{"id": "decision-a", "decision_text": "Review support", "decision_status": "recorded"}],
            },
            "decision_outcomes": {
                "status": "empty",
                "returned_history_complete": True,
                "has_more": False,
                "items": [],
            },
        },
    })["decision_support"]
    assert result["history_complete"] is False
    assert result["decisions"][0]["outcome_status"] == "outcome_not_returned_or_history_incomplete"
    assert result["follow_up_candidate_count"] == 0



def test_multi_day_trajectory_groups_same_subject_records_and_keeps_direction_unknown():
    rows = [
        {
            "id": "sleep-day-1", "event_type": "sleep", "status": "recorded",
            "title": "Sleeping more than usual", "description": "Unusually tired",
            "subject_type": "person", "subject_id": "person-a",
            "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact",
            "recorded_at": "2026-12-01T09:00:00+00:00",
            "reported_by": "private-caregiver-account-id",
        },
        {
            "id": "appetite-day-2", "event_type": "appetite", "status": "recorded",
            "title": "Ate very little", "description": "Barely ate lunch",
            "subject_type": "person", "subject_id": "person-a",
            "occurred_at": "2026-12-02T12:00:00+00:00", "occurred_at_precision": "exact",
            "recorded_at": "2026-12-02T13:00:00+00:00",
            "reported_by": "another-private-caregiver-account-id",
        },
        {
            "id": "mobility-other-person", "event_type": "mobility", "status": "recorded",
            "title": "Walking became difficult", "description": "Needed help walking",
            "subject_type": "person", "subject_id": "person-b",
            "occurred_at": "2026-12-03T12:00:00+00:00", "occurred_at_precision": "exact",
            "recorded_at": "2026-12-03T13:00:00+00:00",
        },
    ]
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"events": {"status": "available", "items": rows}},
    })
    trajectories = result["trajectory_candidates"]
    assert len(trajectories) == 1
    trajectory = trajectories[0]
    assert trajectory["subject_id"] == "person-a"
    assert trajectory["start_event_day"] == "2026-12-01"
    assert trajectory["end_event_day"] == "2026-12-02"
    assert trajectory["distinct_attributes"] == ["appetite", "sleep"]
    assert set(trajectory["supporting_record_ids"]) == {"sleep-day-1", "appetite-day-2"}
    assert trajectory["direction"] == "not_established"
    assert trajectory["relationship_established"] is False
    assert trajectory["causation_established"] is False
    assert trajectory["supporting_records"][0]["reporter_attributed"] is True
    assert [item["reporter_label"] for item in trajectory["supporting_records"]] == [
        "Caregiver 1", "Caregiver 2",
    ]
    assert "private-caregiver-account-id" not in str(trajectory)
    assert "another-private-caregiver-account-id" not in str(trajectory)



def test_four_day_caregiver_scenario_reconstructs_one_uncertain_care_journey():
    rows = [
        {
            "id": "day-1-fatigue", "event_type": "energy", "status": "recorded",
            "title": "Unusually tired", "description": "Mum has been unusually tired today.",
            "subject_type": "person", "subject_id": "person-a",
            "occurred_at": "2026-12-01T10:00:00+00:00", "occurred_at_precision": "exact",
            "recorded_at": "2026-12-01T19:00:00+00:00",
        },
        {
            "id": "day-2-appetite", "event_type": "appetite", "status": "recorded",
            "title": "Barely ate", "description": "She barely ate anything today.",
            "subject_type": "person", "subject_id": "person-a",
            "occurred_at": "2026-12-02T13:00:00+00:00", "occurred_at_precision": "exact",
            "recorded_at": "2026-12-03T08:00:00+00:00",
        },
        {
            "id": "day-2-sleep", "event_type": "sleep", "status": "recorded",
            "title": "Slept most of afternoon", "description": "She spent most of the afternoon sleeping.",
            "subject_type": "person", "subject_id": "person-a",
            "occurred_at": "2026-12-02T15:00:00+00:00", "occurred_at_precision": "exact",
            "recorded_at": "2026-12-03T08:05:00+00:00",
        },
        {
            "id": "day-3-mobility", "event_type": "mobility", "status": "recorded",
            "title": "Difficulty getting out of bed", "description": "She did not want to get out of bed and remained weak.",
            "subject_type": "person", "subject_id": "person-a",
            "occurred_at": "2026-12-03T08:00:00+00:00", "occurred_at_precision": "exact",
            "recorded_at": "2026-12-03T09:00:00+00:00",
        },
        {
            "id": "day-4-appetite", "event_type": "appetite", "status": "recorded",
            "title": "Appetite still reduced", "description": "She seems a little better today but is still not eating properly.",
            "subject_type": "person", "subject_id": "person-a",
            "occurred_at": "2026-12-04T12:00:00+00:00", "occurred_at_precision": "exact",
            "recorded_at": "2026-12-04T18:00:00+00:00",
        },
    ]
    result = build_historical_understanding({
        "retrieval_contract": {"person_scope": "person-a"},
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"events": {"status": "available", "items": rows}},
    })

    assert len(result["trajectory_candidates"]) == 1
    trajectory = result["trajectory_candidates"][0]
    assert trajectory["subject_id"] == "person-a"
    assert trajectory["start_event_day"] == "2026-12-01"
    assert trajectory["end_event_day"] == "2026-12-04"
    assert trajectory["distinct_event_days"] == 4
    assert trajectory["distinct_attributes"] == ["appetite", "energy", "mobility", "sleep"]
    assert set(trajectory["supporting_record_ids"]) == {
        "day-1-fatigue", "day-2-appetite", "day-2-sleep",
        "day-3-mobility", "day-4-appetite",
    }
    assert trajectory["direction"] == "not_established"
    assert trajectory["directional_event_day_count"] == 1
    assert trajectory["direction_sequence"] == [
        {"event_day": "2026-12-04", "reported_directions": ["improvement"]},
    ]
    assert trajectory["relationship_established"] is False
    assert trajectory["causation_established"] is False
    assert result["evidence"][0]["event_time"] != result["evidence"][0]["recorded_at"]

def test_daily_care_events_use_authenticated_lcr_person_scope_when_event_schema_has_no_subject_columns():
    rows = [
        {
            "id": "daily-sleep", "event_type": "sleep", "status": "recorded",
            "title": "Sleeping much more", "description": "Caregiver recorded increased sleep.",
            "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact",
            "recorded_at": "2026-12-01T09:00:00+00:00",
        },
        {
            "id": "daily-appetite", "event_type": "appetite", "status": "recorded",
            "title": "Ate very little", "description": "Caregiver recorded reduced food intake.",
            "occurred_at": "2026-12-02T12:00:00+00:00", "occurred_at_precision": "exact",
            "recorded_at": "2026-12-02T13:00:00+00:00",
        },
    ]
    result = build_historical_understanding({
        "retrieval_contract": {"person_scope": "authenticated-person-1"},
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"events": {"status": "available", "items": rows}},
    })
    assert len(result["trajectory_candidates"]) == 1
    trajectory = result["trajectory_candidates"][0]
    assert trajectory["subject_type"] == "person"
    assert trajectory["subject_id"] == "authenticated-person-1"
    assert set(trajectory["supporting_record_ids"]) == {"daily-sleep", "daily-appetite"}



def test_same_person_unrelated_events_remain_cooccurrence_only_not_a_relationship():
    rows = [
        {
            "id": "headache-monday", "event_type": "headache", "status": "recorded",
            "title": "Reported a headache", "description": "Mother mentioned a headache.",
            "subject_type": "person", "subject_id": "person-a",
            "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact",
        },
        {
            "id": "glasses-tuesday", "event_type": "personal_item", "status": "recorded",
            "title": "Glasses misplaced", "description": "Her glasses could not be found.",
            "subject_type": "person", "subject_id": "person-a",
            "occurred_at": "2026-12-02T08:00:00+00:00", "occurred_at_precision": "exact",
        },
        {
            "id": "lunch-wednesday", "event_type": "appetite", "status": "recorded",
            "title": "Refused lunch", "description": "She did not want lunch.",
            "subject_type": "person", "subject_id": "person-a",
            "occurred_at": "2026-12-03T12:00:00+00:00", "occurred_at_precision": "exact",
        },
    ]
    result = build_historical_understanding({
        "retrieval_contract": {"person_scope": "person-a"},
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"events": {"status": "available", "items": rows}},
    })

    assert len(result["trajectory_candidates"]) == 1
    candidate = result["trajectory_candidates"][0]
    assert set(candidate["supporting_record_ids"]) == {
        "headache-monday", "glasses-tuesday", "lunch-wednesday",
    }
    assert candidate["relationship_established"] is False
    assert candidate["causation_established"] is False
    assert "does not show that the notes are connected" in candidate["interpretation_limit"]

def test_multi_day_trajectory_does_not_invent_links_for_same_day_or_undated_records():
    rows = [
        {
            "id": "same-day-sleep", "event_type": "sleep", "status": "recorded",
            "title": "Slept more", "subject_type": "person", "subject_id": "person-a",
            "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact",
        },
        {
            "id": "same-day-food", "event_type": "appetite", "status": "recorded",
            "title": "Ate less", "subject_type": "person", "subject_id": "person-a",
            "occurred_at": "2026-12-01T12:00:00+00:00", "occurred_at_precision": "exact",
        },
        {
            "id": "undated-mobility", "event_type": "mobility", "status": "recorded",
            "title": "Walking was difficult", "subject_type": "person", "subject_id": "person-a",
            "occurred_at": None, "occurred_at_precision": "unknown",
            "recorded_at": "2026-12-02T12:00:00+00:00",
        },
    ]
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"events": {"status": "available", "items": rows}},
    })
    assert result["trajectory_candidates"] == []


def test_trajectory_candidate_limit_is_reported_as_incomplete_projection_coverage():
    from datetime import date, timedelta

    rows = []
    start = date(2026, 1, 1)
    for index in range(13):
        day = start + timedelta(days=index * 30)
        next_day = day + timedelta(days=1)
        rows.extend([
            {
                "id": f"trajectory-{index}-sleep", "event_type": "sleep",
                "status": "recorded", "title": "Sleeping more",
                "description": "Unusually tired.",
                "occurred_at": f"{day.isoformat()}T08:00:00+00:00",
                "occurred_at_precision": "exact",
                "recorded_at": f"{day.isoformat()}T09:00:00+00:00",
            },
            {
                "id": f"trajectory-{index}-appetite", "event_type": "appetite",
                "status": "recorded", "title": "Eating less",
                "description": "Ate very little.",
                "occurred_at": f"{next_day.isoformat()}T12:00:00+00:00",
                "occurred_at_precision": "exact",
                "recorded_at": f"{next_day.isoformat()}T13:00:00+00:00",
            },
        ])
    result = build_historical_understanding({
        "retrieval_contract": {"person_scope": "authenticated-person-1"},
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"events": {"status": "available", "items": rows}},
    })
    assert len(result["trajectory_candidates"]) == 12
    assert result["coverage"]["projection_counts"]["trajectory_candidates"] == 13
    assert result["coverage"]["projection_limits"]["trajectory_candidates"] == 12
    assert "trajectory_candidates" in result["coverage"]["truncated_sections"]
    assert result["coverage"]["historical_projection_complete"] is False


def test_same_day_trajectory_support_orders_exact_event_time_not_recorded_time():
    rows = [
        {
            "id": "same-day-late-report", "event_type": "sleep", "status": "recorded",
            "title": "Sleeping more", "description": "Caregiver report was entered later.",
            "occurred_at": "2026-12-01T08:00:00+00:00",
            "occurred_at_precision": "exact", "occurred_at_timezone": "UTC",
            "recorded_at": "2026-12-01T15:00:00+00:00",
            "confidence": 0.82,
        },
        {
            "id": "same-day-early-report", "event_type": "mobility", "status": "recorded",
            "title": "Difficulty standing", "description": "Caregiver report was entered earlier.",
            "occurred_at": "2026-12-01T17:00:00+00:00",
            "occurred_at_precision": "exact", "occurred_at_timezone": "UTC",
            "recorded_at": "2026-12-01T09:00:00+00:00",
            "confidence": float("nan"),
        },
        {
            "id": "next-day-appetite", "event_type": "appetite", "status": "recorded",
            "title": "Ate very little", "description": "Reduced food intake.",
            "occurred_at": "2026-12-02T09:00:00+00:00",
            "occurred_at_precision": "exact", "occurred_at_timezone": "UTC",
            "recorded_at": "2026-12-02T10:00:00+00:00",
        },
    ]
    result = build_historical_understanding({
        "retrieval_contract": {"person_scope": "authenticated-person-1"},
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"events": {"status": "available", "items": rows}},
    })
    assert len(result["trajectory_candidates"]) == 1
    assert result["evidence"][0]["confidence"] == 0.82
    assert result["evidence"][1]["confidence"] is None
    support = result["trajectory_candidates"][0]["supporting_records"]
    same_day = [item for item in support if item["event_day"] == "2026-12-01"]
    assert [item["record_id"] for item in same_day] == [
        "same-day-late-report", "same-day-early-report",
    ]
    assert [item["chronology_order"] for item in same_day] == [
        "exact_timestamp", "exact_timestamp",
    ]
    assert same_day[0]["event_time"] < same_day[1]["event_time"]
    assert same_day[0]["recorded_at"] > same_day[1]["recorded_at"]
    assert same_day[0]["confidence"] == 0.82
    assert same_day[1]["confidence"] is None
    assert same_day[0]["source_status"] == "recorded"


def test_multi_week_trajectory_uses_adjacent_event_gaps_not_total_fourteen_day_span():
    rows = [
        {
            "id": "week-1-sleep", "event_type": "sleep", "status": "recorded",
            "title": "Sleeping much more than usual", "description": "Unusually tired.",
            "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact",
            "recorded_at": "2026-12-12T09:00:00+00:00",
        },
        {
            "id": "week-2-appetite", "event_type": "appetite", "status": "recorded",
            "title": "Eating very little", "description": "Barely ate lunch.",
            "occurred_at": "2026-12-11T12:00:00+00:00", "occurred_at_precision": "exact",
            "recorded_at": "2026-12-11T13:00:00+00:00",
        },
        {
            "id": "week-3-mobility", "event_type": "mobility", "status": "recorded",
            "title": "Difficulty getting out of bed", "description": "Still weak.",
            "occurred_at": "2026-12-21T08:00:00+00:00", "occurred_at_precision": "exact",
            "recorded_at": "2026-12-21T09:00:00+00:00",
        },
    ]
    result = build_historical_understanding({
        "retrieval_contract": {"person_scope": "authenticated-person-1"},
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"events": {"status": "available", "items": rows}},
    })
    assert len(result["trajectory_candidates"]) == 1
    trajectory = result["trajectory_candidates"][0]
    assert trajectory["start_event_day"] == "2026-12-01"
    assert trajectory["end_event_day"] == "2026-12-21"
    assert trajectory["event_day_span"] == 20
    assert trajectory["maximum_adjacent_gap_days"] == 14
    assert trajectory["maximum_window_span_days"] == 90
    assert trajectory["distinct_attributes"] == ["appetite", "mobility", "sleep"]
    first_support = trajectory["supporting_records"][0]
    second_support = trajectory["supporting_records"][1]
    assert first_support["event_time"].startswith("2026-12-01T08:00")
    assert first_support["recorded_at"].startswith("2026-12-12T09:00")
    assert second_support["event_time"].startswith("2026-12-11T12:00")
    assert second_support["recorded_at"].startswith("2026-12-11T13:00")
    assert first_support["event_time"] < second_support["event_time"]
    assert first_support["recorded_at"] > second_support["recorded_at"]
    assert trajectory["direction"] == "not_established"
    assert trajectory["relationship_established"] is False
    assert trajectory["causation_established"] is False


def test_direction_sequence_keeps_earliest_and_latest_days_when_bounded():
    rows = []
    for index in range(20):
        day = index + 1
        rows.append({
            "id": f"direction-{day}",
            "event_type": "sleep" if index % 2 == 0 else "appetite",
            "status": "recorded",
            "title": "Mum is getting better." if index % 2 == 0 else "Mum is getting worse.",
            "description": "Mum is getting better." if index % 2 == 0 else "Mum is getting worse.",
            "subject_type": "person",
            "subject_id": "person-a",
            "occurred_at": f"2026-12-{day:02d}T08:00:00+00:00",
            "occurred_at_precision": "exact",
            "occurred_at_timezone": "UTC",
            "recorded_at": f"2026-12-{day:02d}T09:00:00+00:00",
        })
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"events": {"status": "available", "items": rows}},
    })
    trajectory = result["trajectory_candidates"][0]
    sequence = trajectory["direction_sequence"]
    assert trajectory["direction_sequence_count"] == 20
    assert trajectory["direction_sequence_truncated"] is True
    assert len(sequence) == 12
    assert [item["event_day"] for item in sequence] == [
        "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04",
        "2026-12-05", "2026-12-06", "2026-12-15", "2026-12-16",
        "2026-12-17", "2026-12-18", "2026-12-19", "2026-12-20",
    ]


def test_trajectory_direction_requires_explicit_wording_on_multiple_event_days():
    def project(day_one, day_two):
        rows = [
            {
                "id": "day-1-sleep", "event_type": "sleep", "status": "recorded",
                "title": day_one, "description": day_one,
                "subject_type": "person", "subject_id": "person-a",
                "occurred_at": "2026-12-01T08:00:00+00:00",
                "occurred_at_precision": "exact",
            },
            {
                "id": "day-1-appetite", "event_type": "appetite", "status": "recorded",
                "title": "Appetite note", "description": "Caregiver recorded appetite changes.",
                "subject_type": "person", "subject_id": "person-a",
                "occurred_at": "2026-12-01T12:00:00+00:00",
                "occurred_at_precision": "exact",
            },
            {
                "id": "day-2-mobility", "event_type": "mobility", "status": "recorded",
                "title": day_two, "description": day_two,
                "subject_type": "person", "subject_id": "person-a",
                "occurred_at": "2026-12-02T08:00:00+00:00",
                "occurred_at_precision": "exact",
            },
        ]
        return build_historical_understanding({
            "retrieval_scan_complete": True,
            "retrieval_projection_complete": True,
            "history_coverage": "complete",
            "sources": {"events": {"status": "available", "items": rows}},
        })["trajectory_candidates"][0]

    worsening = project("Mum is getting worse.", "She is deteriorating.")
    assert worsening["direction"] == "explicitly_reported_worsening"
    assert worsening["directional_event_day_count"] == 2
    assert worsening["direction_basis"] == "same_explicit_direction_on_multiple_event_days"

    improvement = project("Mum is getting better.", "She is improving.")
    assert improvement["direction"] == "explicitly_reported_improvement"
    reported_improvement = project("Mum has shown some improvement.", "She has improved.")
    assert reported_improvement["direction"] == "explicitly_reported_improvement"

    mixed = project("Mum is getting worse.", "She is getting better.")
    assert mixed["direction"] == "mixed_or_uncertain"
    assert mixed["direction_basis"] == "explicit_direction_changed_over_time"
    assert mixed["direction_sequence"] == [
        {"event_day": "2026-12-01", "reported_directions": ["worsening"]},
        {"event_day": "2026-12-02", "reported_directions": ["improvement"]},
    ]

    improved_then_worsened = project("Mum is getting better.", "She is getting worse.")
    assert improved_then_worsened["direction_basis"] == "explicit_direction_changed_over_time"
    assert improved_then_worsened["direction_sequence"] == [
        {"event_day": "2026-12-01", "reported_directions": ["improvement"]},
        {"event_day": "2026-12-02", "reported_directions": ["worsening"]},
    ]

    negated = project("Mum is not getting worse.", "She is not improving.")
    assert negated["direction"] == "not_established"

    for phrase in (
        "Mum is no longer getting worse.",
        "There is no evidence of worsening.",
        "She is not fully recovered.",
        "There is little improvement.",
        "She has shown no improvement.",
        "There is not much improvement.",
        "She has not yet improved.",
        "She is not back to normal.",
    ):
        candidate = project(phrase, "Her appetite was recorded today.")
        assert candidate["direction"] == "not_established", phrase
        assert candidate["directional_event_day_count"] == 0, phrase


def test_authenticated_trajectory_projection_excludes_other_people_before_candidate_limits():
    rows = []
    for subject_id, start_day in (("person-1", 1), ("person-2", 10)):
        for day, domain in ((start_day, "sleep"), (start_day + 1, "appetite")):
            rows.append({
                "id": f"{subject_id}-{domain}", "event_type": domain,
                "status": "recorded", "title": f"{domain} observation",
                "subject_type": "person", "subject_id": subject_id,
                "occurred_at": f"2026-12-{day:02d}T08:00:00+00:00",
                "occurred_at_precision": "exact",
                "recorded_at": f"2026-12-{day:02d}T09:00:00+00:00",
            })
    result = build_historical_understanding({
        "retrieval_contract": {"person_scope": "person-1"},
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"events": {"status": "available", "items": rows}},
    })
    assert len(result["trajectory_candidates"]) == 1
    assert result["trajectory_candidates"][0]["subject_type"] == "person"
    assert result["trajectory_candidates"][0]["subject_id"] == "person-1"
    assert result["coverage"]["projection_counts"]["trajectory_candidates"] == 1
    assert result["coverage"]["truncated_sections"] == []


def test_trajectory_candidates_prioritize_most_recent_windows():
    rows = []
    for subject_id, start_day in (("older-person", 1), ("current-person", 10)):
        for day, domain in ((start_day, "sleep"), (start_day + 1, "appetite")):
            rows.append({
                "id": f"{subject_id}-{domain}", "event_type": domain, "status": "recorded",
                "title": f"{domain} observation", "subject_type": "person",
                "subject_id": subject_id,
                "occurred_at": f"2026-12-{day:02d}T08:00:00+00:00",
                "occurred_at_precision": "exact",
                "recorded_at": f"2026-12-{day:02d}T09:00:00+00:00",
            })
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"events": {"status": "available", "items": rows}},
    })
    assert [item["subject_id"] for item in result["trajectory_candidates"]] == [
        "current-person", "older-person",
    ]


def test_trajectory_candidates_are_bounded_and_report_presentation_truncation():
    rows = []
    for i in range(15):
        for day, domain in ((1, "sleep"), (2, "appetite")):
            rows.append({
                "id": f"person-{i}-{domain}", "event_type": domain, "status": "recorded",
                "title": f"{domain} observation", "subject_type": "person",
                "subject_id": f"person-{i}",
                "occurred_at": f"2026-12-{day:02d}T08:00:00+00:00",
                "occurred_at_precision": "exact",
                "recorded_at": f"2026-12-{day:02d}T09:00:00+00:00",
            })
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"events": {"status": "available", "items": rows}},
    })
    assert len(result["trajectory_candidates"]) == 12
    assert result["coverage"]["projection_counts"]["trajectory_candidates"] == 15
    assert "trajectory_candidates" in result["coverage"]["truncated_sections"]


def test_temporal_cooccurrence_candidates_respect_person_scope():
    from app.services.historical_understanding import _build_temporal_cooccurrence_candidates

    evidence = [
        {"subject_type": "person", "subject_id": "person-a", "record_id": "a-1", "event_day": "2026-12-01", "field": "mobility", "content": "Used a walker"},
        {"subject_type": "person", "subject_id": "person-a", "record_id": "a-2", "event_day": "2026-12-02", "field": "sleep", "content": "Woke overnight"},
        {"subject_type": "person", "subject_id": "person-b", "record_id": "b-1", "event_day": "2026-12-01", "field": "mobility", "content": "Walked with help"},
        {"subject_type": "person", "subject_id": "person-b", "record_id": "b-2", "event_day": "2026-12-02", "field": "sleep", "content": "Slept poorly"},
    ]

    scoped = _build_temporal_cooccurrence_candidates(
        evidence,
        subject_scope=("person", "person-a"),
    )

    assert scoped
    assert all(
        record["record_id"].startswith("a-")
        for candidate in scoped
        for record in candidate["supporting_records"]
    )


def test_recorder_is_not_inferred_to_be_reporter_in_multi_day_trajectory():
    ctx = {
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "history_coverage": "complete",
        "sources": {"events": {"status": "available", "items": [
            {
                "id": "sleep-day-one", "event_type": "sleep", "status": "recorded",
                "title": "Restless night", "description": "Mum was restless overnight.",
                "subject_type": "person", "subject_id": "person-a",
                "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact",
                "recorded_at": "2026-12-01T09:00:00+00:00",
                "created_by_caregiver_id": "recorder-account-a",
                "source_label": "Caregiver",
            },
            {
                "id": "appetite-day-two", "event_type": "appetite", "status": "recorded",
                "title": "Ate very little", "description": "Mum ate very little at lunch.",
                "subject_type": "person", "subject_id": "person-a",
                "occurred_at": "2026-12-02T12:00:00+00:00", "occurred_at_precision": "exact",
                "recorded_at": "2026-12-02T13:00:00+00:00",
                "created_by_caregiver_id": "recorder-account-b",
                "source_label": "Caregiver",
            },
        ]}},
    }
    result = build_historical_understanding(ctx)
    trajectory = result["trajectory_candidates"][0]
    assert all(item["reporter_attributed"] is False for item in trajectory["supporting_records"])
    assert all(item["reporter_label"] == "Reporter not identified" for item in trajectory["supporting_records"])
    assert all(item["recorded_by_attributed"] is True for item in trajectory["supporting_records"])
    assert "recorder-account-a" not in str(trajectory)
    assert "recorder-account-b" not in str(trajectory)


def test_different_recorders_do_not_create_a_multi_reporter_conflict_without_reporter_attribution():
    rows = [
        {
            "id": "recorded-by-a", "observation_kind": "direct_observation",
            "epistemic_status": "reported", "subject_label": "Person",
            "attribute": "breakfast", "value_text": "ate breakfast",
            "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact",
            "recorded_at": "2026-12-01T09:00:00+00:00",
            "created_by_caregiver_id": "recorder-a", "source_passage": "Ate breakfast",
        },
        {
            "id": "recorded-by-b", "observation_kind": "direct_observation",
            "epistemic_status": "reported", "subject_label": "Person",
            "attribute": "breakfast", "value_text": "refused breakfast",
            "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact",
            "recorded_at": "2026-12-01T09:15:00+00:00",
            "created_by_caregiver_id": "recorder-b", "source_passage": "Refused breakfast",
        },
    ]
    result = build_historical_understanding({
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "sources": {"evidence_observations": {"status": "available", "items": rows}},
    })
    assert not any(
        item["source_type"] == "same_day_caregiver_report_disagreement"
        for item in result["conflicts"]
    )


def test_longitudinal_comparison_withholds_independence_when_source_reviews_conflict():
    records = [
        {
            "record_id": "conflicted-a", "subject_type": "person", "subject_id": "p1",
            "attribute": "mobility", "value": "independent", "event_day": "2026-01-01",
            "source_lineage": [{"evidence_id": "evidence-a", "independence_status": "independence_conflict"}],
        },
        {
            "record_id": "conflicted-b", "subject_type": "person", "subject_id": "p1",
            "attribute": "mobility", "value": "needs_help", "event_day": "2026-01-10",
            "source_lineage": [{"evidence_id": "evidence-b", "independence_status": "independence_conflict"}],
        },
    ]

    result = _build_longitudinal_attribute_assessments(records, history_complete=True)

    assert result[0]["source_independence_status"] == "independence_conflict_requires_review"
    assert "reviews disagree" in result[0]["interpretation_limit"].lower()
    assert "not counted as independent" in result[0]["interpretation_limit"].lower()
