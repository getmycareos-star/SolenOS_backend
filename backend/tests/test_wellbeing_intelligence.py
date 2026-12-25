from datetime import datetime, timedelta, timezone

from app.services.wellbeing_intelligence import (
    build_wellbeing_assessment,
    evaluate_wellbeing_patterns,
    wellbeing_domain_for_attribute,
)


NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)


def observation(
    record_id, attribute, day, *, value=None, units=None, evidence=None,
    person="person-a", epistemic="reported", source="evidence_observations",
    **extra,
):
    row = {
        "id": record_id,
        "person_id": person,
        "source": source,
        "attribute": attribute,
        "epistemic_status": epistemic,
        "occurred_at": (NOW - timedelta(days=day)).isoformat(),
        "recorded_at": NOW.isoformat(),
        "evidence_ids": evidence or [f"evidence-{record_id}"],
        "normalized_value": value,
        "units": units,
    }
    row.update(extra)
    return row


def test_explicit_wellbeing_aliases_are_domain_specific_and_unknowns_stay_unknown():
    assert wellbeing_domain_for_attribute("appetite") == "nutrition"
    assert wellbeing_domain_for_attribute("reduced_oral_intake") == "nutrition"
    assert wellbeing_domain_for_attribute("swallowing_difficulty") == "eating_difficulty"
    assert wellbeing_domain_for_attribute("fluid_intake") == "hydration"
    assert wellbeing_domain_for_attribute("night_waking") == "sleep"
    assert wellbeing_domain_for_attribute("daily_energy") == "energy_fatigue"
    assert wellbeing_domain_for_attribute("constipation") == "bowel_discomfort"
    assert wellbeing_domain_for_attribute("body_weight") == "weight"
    assert wellbeing_domain_for_attribute("unmapped_future_field") is None


def test_repeated_nutrition_observations_emit_domain_specific_review():
    rows = [
        observation("o1", "appetite", 4),
        observation("o2", "appetite", 2),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    item = next(item for item in result if item["pattern_type"] == "wellbeing_domain_recurrence")
    assert item["wellbeing_domain"] == "nutrition"
    assert item["record_count"] == 2
    assert item["distinct_source_reference_count"] == 2
    assert set(item["evidence_ids"]) == {"evidence-o1", "evidence-o2"}
    assert "do not by themselves show" in item["reason"]


def test_cross_domain_cooccurrence_requires_multiple_days_and_source_linkage():
    rows = [
        observation("o1", "appetite", 5),
        observation("o2", "fluid_intake", 3),
        observation("o3", "sleep_disturbance", 1),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    cluster = next(item for item in result if item["pattern_type"] == "wellbeing_cross_domain_cooccurrence")
    assert set(cluster["wellbeing_domains"]) == {"nutrition", "hydration", "sleep"}
    assert len(cluster["records"]) == 3
    assert cluster["distinct_source_reference_count"] == 3
    assert "does not establish" in cluster["reason"]


def test_cross_domain_does_not_merge_different_people():
    rows = [
        observation("a1", "appetite", 5, person="person-a"),
        observation("b1", "fluid_intake", 3, person="person-b"),
        observation("a2", "sleep", 1, person="person-a"),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    assert not any(item["pattern_type"] == "wellbeing_cross_domain_cooccurrence" for item in result)


def test_uncertain_negated_ambiguous_and_unlinked_records_do_not_create_patterns():
    rows = [
        observation("o1", "appetite", 4, epistemic="uncertain"),
        observation("o2", "appetite", 2, negated=True),
        observation("o3", "appetite", 1, ambiguity_note="unclear who was observed"),
        observation("o4", "appetite", 3, evidence=[]),
    ]
    assert evaluate_wellbeing_patterns(rows, NOW) == []


def test_correction_excludes_superseded_observation_but_keeps_replacement():
    old = observation("old", "appetite", 5)
    replacement = observation(
        "new", "appetite", 2, supersedes_observation_id="old",
        correction_rationale="The earlier date was entered incorrectly.",
    )
    another = observation("other", "appetite", 1)
    result = evaluate_wellbeing_patterns([old, replacement, another], NOW)
    recurrence = next(item for item in result if item["pattern_type"] == "wellbeing_domain_recurrence")
    record_ids = {record["record_id"] for record in recurrence["records"]}
    assert "old" not in record_ids
    assert {"new", "other"} <= record_ids


def test_weight_measurements_normalize_lb_to_kg_and_report_arithmetic_only():
    rows = [
        observation("w1", "body_weight", 14, value="70", units="kg"),
        observation("w2", "body_weight", 1, value="150.0", units="lb"),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    item = next(item for item in result if item["pattern_type"] == "wellbeing_weight_measurement_sequence")
    assert item["first_weight_kg"] == "70.00"
    assert item["latest_weight_kg"] == "68.04"
    assert item["change_percent"].startswith("-2.8")
    assert "not a malnutrition diagnosis" in item["interpretation_limit"]


def test_weight_without_known_units_or_two_separate_dates_is_not_a_trend():
    unknown_units = [
        observation("w1", "weight", 3, value="70", units="stones"),
        observation("w2", "weight", 1, value="69", units="stones"),
    ]
    same_day = [
        observation("w3", "weight", 1, value="70", units="kg"),
        observation("w4", "weight", 1, value="69", units="kg"),
    ]
    assert not any(
        item["pattern_type"] == "wellbeing_weight_measurement_sequence"
        for item in evaluate_wellbeing_patterns(unknown_units + same_day, NOW)
    )


def test_event_time_is_required_and_record_time_is_not_substituted():
    rows = [
        observation("o1", "appetite", 4, occurred_at=None),
        observation("o2", "appetite", 2, occurred_at=None),
    ]
    assert evaluate_wellbeing_patterns(rows, NOW) == []


def test_future_and_out_of_window_observations_are_excluded():
    rows = [
        observation("old", "appetite", 45),
        {
            **observation("future", "appetite", 0),
            "occurred_at": (NOW + timedelta(days=1)).isoformat(),
        },
    ]
    assert evaluate_wellbeing_patterns(rows, NOW) == []


def test_weight_sequence_requires_two_distinct_source_ids():
    rows = [
        observation("w1", "weight", 7, value="70", units="kg", evidence=["same-source"]),
        observation("w2", "weight", 1, value="69", units="kg", evidence=["same-source"]),
    ]
    assert not any(
        item["pattern_type"] == "wellbeing_weight_measurement_sequence"
        for item in evaluate_wellbeing_patterns(rows, NOW)
    )




def test_weight_and_cross_domain_sequences_collapse_reviewed_shared_source_family():
    def shared(record_id, attribute, day, evidence_id, value, units=None):
        return observation(
            record_id, attribute, day, value=value, units=units,
            evidence=[evidence_id],
            source_lineage=[{
                "evidence_id": evidence_id,
                "lineage_id": "same-hospital-document",
                "independence_status": "shared_origin",
            }],
        )

    weight_rows = [
        shared("weight-a", "weight", 7, "weight-evidence-a", "70", "kg"),
        shared("weight-b", "weight", 1, "weight-evidence-b", "69", "kg"),
    ]
    assert not any(
        item["pattern_type"] == "wellbeing_weight_measurement_sequence"
        for item in evaluate_wellbeing_patterns(weight_rows, NOW)
    )

    cross_domain_rows = [
        shared("appetite-a", "appetite", 7, "appetite-evidence", "reduced_appetite_or_intake"),
        shared("fluid-a", "fluid_intake", 4, "fluid-evidence", "500", "ml"),
        shared("sleep-a", "sleep", 1, "sleep-evidence", "5", "hours"),
    ]
    assert not any(
        item["pattern_type"] == "wellbeing_cross_domain_cooccurrence"
        for item in evaluate_wellbeing_patterns(cross_domain_rows, NOW)
    )


def test_cross_domain_cluster_requires_a_bounded_shared_window():
    rows = [
        observation("old-appetite", "appetite", 29),
        observation("recent-fluid", "fluid_intake", 3),
        observation("recent-sleep", "sleep", 1),
    ]
    assert not any(
        item["pattern_type"] == "wellbeing_cross_domain_cooccurrence"
        for item in evaluate_wellbeing_patterns(rows, NOW)
    )


def test_care_attention_exposes_wellbeing_pattern_as_physical_wellbeing():
    from app.services.care_attention_intelligence import build_care_attention_assessment

    rows = [
        observation("a1", "appetite", 5),
        observation("h1", "fluid_intake", 3),
        observation("s1", "sleep_disturbance", 1),
    ]
    assessment = build_care_attention_assessment(
        records=rows,
        open_loops=[],
        uncertainties=[],
        missing_information=[],
        as_of=NOW,
    )
    match = next(
        item for item in assessment["important_to_address"]
        if item.get("pattern_type") == "wellbeing_cross_domain_cooccurrence"
    )
    assert match["attention_category"] == "physical_wellbeing"
    assert match["attention_category_status"] == "classified_from_structured_record"



def test_fluid_volume_sequence_normalizes_litres_to_millilitres_without_claiming_daily_total():
    rows = [
        observation("f1", "fluid_intake", 5, value="500", units="ml"),
        observation("f2", "fluid_intake", 1, value="1", units="litres"),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    item = next(
        item for item in result
        if item["pattern_type"] == "wellbeing_fluid_volume_measurement_sequence"
    )
    assert item["first_volume_ml"] == "500.00"
    assert item["latest_volume_ml"] == "1000.00"
    assert "do not establish total daily fluid intake" in item["reason"]


def test_sleep_duration_sequence_normalizes_hours_to_minutes():
    rows = [
        observation("s1", "sleep_duration", 5, value="6", units="hours"),
        observation("s2", "sleep_duration", 1, value="300", units="minutes"),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    item = next(
        item for item in result
        if item["pattern_type"] == "wellbeing_sleep_duration_measurement_sequence"
    )
    assert item["first_duration_minutes"] == "360.00"
    assert item["latest_duration_minutes"] == "300.00"
    assert item["change_percent"] == "-16.67"


def test_unknown_fluid_and_sleep_units_are_not_normalized():
    rows = [
        observation("f1", "fluid_intake", 5, value="2", units="cups"),
        observation("f2", "fluid_intake", 1, value="1", units="cups"),
        observation("s1", "sleep_duration", 5, value="8", units="sleep_cycles"),
        observation("s2", "sleep_duration", 1, value="7", units="sleep_cycles"),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    assert not any(
        item["pattern_type"] in {
            "wellbeing_fluid_volume_measurement_sequence",
            "wellbeing_sleep_duration_measurement_sequence",
        }
        for item in result
    )



def test_persisted_singular_evidence_id_is_accepted_as_source_lineage():
    rows = [
        observation("singular-1", "appetite", 4, evidence=[], evidence_id="db-evidence-1"),
        observation("singular-2", "appetite", 2, evidence=[], evidence_id="db-evidence-2"),
    ]
    for row in rows:
        row.pop("evidence_ids", None)
    result = evaluate_wellbeing_patterns(rows, NOW)
    item = next(item for item in result if item["pattern_type"] == "wellbeing_domain_recurrence")
    assert set(item["evidence_ids"]) == {"db-evidence-1", "db-evidence-2"}


def test_withdrawn_or_deleted_source_evidence_cannot_form_a_pattern():
    rows = [
        observation("active", "appetite", 4, evidence=["source-active"]),
        observation("withdrawn", "appetite", 2, evidence=["source-withdrawn"],
                    evidence_status="withdrawn"),
    ]
    assert not any(
        item["pattern_type"] == "wellbeing_domain_recurrence"
        for item in evaluate_wellbeing_patterns(rows, NOW)
    )


def test_unverified_legacy_event_time_is_not_used_for_a_pattern():
    rows = [
        observation("verified-time", "appetite", 4),
        observation("legacy-time", "appetite", 2, occurred_at_precision="legacy_unverified"),
    ]
    assert not any(
        item["pattern_type"] == "wellbeing_domain_recurrence"
        for item in evaluate_wellbeing_patterns(rows, NOW)
    )


def test_rejected_assertion_projection_is_not_used_for_a_pattern():
    rows = [
        observation("accepted", "appetite", 4),
        observation("rejected", "appetite", 2, assertion_status="rejected"),
    ]
    assert not any(
        item["pattern_type"] == "wellbeing_domain_recurrence"
        for item in evaluate_wellbeing_patterns(rows, NOW)
    )



def test_explicit_qualitative_state_change_is_surfaced_without_severity_claim():
    rows = [
        observation("reduced", "nutrition", 5, value="reduced_appetite_or_intake"),
        observation("usual", "nutrition", 1, value="usual_or_good_appetite"),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    item = next(
        item for item in result
        if item["pattern_type"] == "wellbeing_reported_state_sequence"
    )
    assert item["reported_states"] == [
        "reduced_appetite_or_intake", "usual_or_good_appetite"
    ]
    assert "not a validated clinical scale" in item["interpretation_limit"]


def test_repeated_same_qualitative_state_does_not_claim_a_state_change():
    rows = [
        observation("reduced-1", "nutrition", 5, value="reduced_appetite_or_intake"),
        observation("reduced-2", "nutrition", 1, value="reduced_appetite_or_intake"),
    ]
    assert not any(
        item["pattern_type"] == "wellbeing_reported_state_sequence"
        for item in evaluate_wellbeing_patterns(rows, NOW)
    )



def test_retired_missing_or_unverifiable_document_sources_are_excluded():
    rows = [
        observation("retired", "appetite", 5, evidence=["retired-source"],
                    evidence_status="deleted_by_caregiver"),
        observation("missing", "appetite", 3, evidence=["missing-source"],
                    source_status="missing_source"),
        observation("unknown", "appetite", 1, evidence=["unknown-source"],
                    source_status="source_status_unknown"),
    ]
    assert evaluate_wellbeing_patterns(rows, NOW) == []



def test_reported_eating_difficulty_state_changes_are_not_clinical_severity_scores():
    rows = [
        observation("chewing", "eating_difficulty", 5, value="chewing_difficulty_reported"),
        observation("swallowing", "eating_difficulty", 2, value="swallowing_difficulty_reported"),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    item = next(
        item for item in result
        if item["pattern_type"] == "wellbeing_reported_state_sequence"
    )
    assert item["reported_states"] == [
        "chewing_difficulty_reported", "swallowing_difficulty_reported"
    ]
    assert "not a validated clinical scale" in item["interpretation_limit"]



def test_source_quality_or_reliability_review_blocks_wellbeing_patterns():
    rows = [
        observation("reviewed-1", "appetite", 5, evidence=["source-1"],
                    source_status="source_review_blocked"),
        observation("reviewed-2", "appetite", 2, evidence=["source-2"]),
    ]
    assert evaluate_wellbeing_patterns(rows, NOW) == []



def test_lcr_marked_superseded_observation_cannot_remain_in_wellbeing_pattern():
    rows = [
        observation("old", "appetite", 5, superseded_by_observation_ids=["replacement"]),
        observation("current", "appetite", 2),
    ]
    assert evaluate_wellbeing_patterns(rows, NOW) == []



def test_reports_about_different_subject_labels_do_not_merge_within_one_person_record():
    rows = [
        observation("mother-appetite", "appetite", 5, person="person-a", subject_label="Mother"),
        observation("father-fluid", "fluid_intake", 3, person="person-a", subject_label="Father"),
        observation("mother-sleep", "sleep", 1, person="person-a", subject_label="Mother"),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    assert not any(
        item["pattern_type"] == "wellbeing_cross_domain_cooccurrence"
        for item in result
    )



def test_source_review_block_overrides_active_document_lifecycle_status():
    rows = [
        observation("review-blocked", "appetite", 5, evidence=["source-1"],
                    evidence_status="active", source_status="source_review_blocked"),
        observation("other", "appetite", 2, evidence=["source-2"],
                    evidence_status="active"),
    ]
    assert evaluate_wellbeing_patterns(rows, NOW) == []


def test_unknown_source_review_status_blocks_even_when_document_is_active():
    rows = [
        observation("unknown-review", "appetite", 5, evidence=["source-1"],
                    evidence_status="active", source_status="source_status_unknown"),
        observation("other", "appetite", 2, evidence=["source-2"],
                    evidence_status="active"),
    ]
    assert evaluate_wellbeing_patterns(rows, NOW) == []



def test_reported_weight_change_is_included_without_becoming_a_numeric_weight_measurement():
    rows = [
        observation("weight-change-1", "reported_weight_change", 5,
                    value="possible weight loss", evidence=["source-1"]),
        observation("weight-change-2", "reported_weight_change", 2,
                    value="possible weight loss", evidence=["source-2"]),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    recurrence = next(
        item for item in result
        if item["pattern_type"] == "wellbeing_domain_recurrence"
    )
    assert recurrence["wellbeing_domain"] == "weight"
    assert not any(
        item["pattern_type"] == "wellbeing_weight_measurement_sequence"
        for item in result
    )



def test_shared_assessment_marks_complete_empty_source_as_available_without_claiming_normality():
    result = build_wellbeing_assessment({
        "status": "empty",
        "lineage_scope_status": "assessed",
        "items": [],
        "candidate_scan_complete": True,
        "returned_history_complete": True,
        "has_more": False,
        "candidate_count": 0,
        "returned_count": 0,
    }, NOW)
    assert result["status"] == "available"
    assert result["history_complete"] is True
    assert result["patterns"] == []
    assert "not a clinical screening result" in result["interpretation_limit"]


def test_shared_assessment_marks_partial_source_as_partial_even_if_no_patterns_found():
    result = build_wellbeing_assessment({
        "status": "partial",
        "lineage_scope_status": "assessed",
        "items": [],
        "candidate_scan_complete": True,
        "returned_history_complete": True,
        "has_more": False,
    }, NOW)
    assert result["status"] == "partial"
    assert result["history_complete"] is False
    assert "no pattern found here does not establish" in result["interpretation_limit"]



def test_fluid_measurement_sequence_excludes_days_with_multiple_unreconciled_measurements():
    rows = [
        observation("drink-a", "fluid_intake", 4, value="200", units="ml", evidence=["source-a"]),
        observation("drink-b", "fluid_intake", 4, value="300", units="ml", evidence=["source-b"]),
        observation("drink-c", "fluid_intake", 2, value="450", units="ml", evidence=["source-c"]),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    assert not any(
        item["pattern_type"] == "wellbeing_fluid_volume_measurement_sequence"
        for item in result
    )


def test_sleep_measurement_sequence_excludes_overlapping_same_day_intervals():
    rows = [
        observation("sleep-a", "sleep_duration", 5, value="2", units="hours", evidence=["source-a"]),
        observation("sleep-b", "sleep_duration", 5, value="3", units="hours", evidence=["source-b"]),
        observation("sleep-c", "sleep_duration", 1, value="6", units="hours", evidence=["source-c"]),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    assert not any(
        item["pattern_type"] == "wellbeing_sleep_duration_measurement_sequence"
        for item in result
    )



def test_shared_assessment_preserves_single_eligible_observation_without_inventing_a_pattern():
    row = observation("single", "fluid_intake", 2, value="250", units="ml", evidence=["source-1"])
    result = build_wellbeing_assessment({
        "status": "available",
        "lineage_scope_status": "assessed",
        "items": [row],
        "candidate_scan_complete": True,
        "returned_history_complete": True,
        "has_more": False,
    }, NOW)
    assert result["patterns"] == []
    assert result["eligible_observations_count"] == 1
    assert result["observations"][0]["record_id"] == "single"
    assert result["observations"][0]["evidence_ids"] == ["source-1"]
    assert result["observations"][0]["value"] == "250"



def test_shared_assessment_unavailable_source_keeps_empty_observation_schema():
    result = build_wellbeing_assessment({
        "status": "unavailable",
        "lineage_scope_status": "assessed",
        "items": [],
    }, NOW)
    assert result["status"] == "unavailable"
    assert result["observations"] == []
    assert result["eligible_observations_count"] == 0
    assert result["history_complete"] is False



def test_weight_sequence_excludes_multiple_unreconciled_same_day_weigh_ins():
    rows = [
        observation("weight-a", "weight", 5, value="70", units="kg", evidence=["source-a"]),
        observation("weight-b", "weight", 5, value="71", units="kg", evidence=["source-b"]),
        observation("weight-c", "weight", 1, value="69", units="kg", evidence=["source-c"]),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    assert not any(
        item["pattern_type"] == "wellbeing_weight_measurement_sequence"
        for item in result
    )



def test_wellbeing_pattern_preserves_source_subject_label():
    rows = [
        observation("mother-1", "appetite", 4, evidence=["source-1"], subject_label="Mother"),
        observation("mother-2", "appetite", 2, evidence=["source-2"], subject_label="Mother"),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    recurrence = next(
        item for item in result
        if item["pattern_type"] == "wellbeing_domain_recurrence"
    )
    assert recurrence["subject_label"] == "Mother"
    assert all(record["subject_label"] == "Mother" for record in recurrence["records"])



def test_reported_state_sequence_does_not_choose_between_conflicting_same_day_reports():
    rows = [
        observation("appetite-a", "appetite", 3, value="reduced_appetite_or_intake", evidence=["source-a"]),
        observation("appetite-b", "appetite", 3, value="usual_or_good_appetite", evidence=["source-b"]),
        observation("appetite-c", "appetite", 1, value="usual_or_good_appetite", evidence=["source-c"]),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    assert not any(
        item["pattern_type"] == "wellbeing_reported_state_sequence"
        for item in result
    )



def test_fluid_measurement_sequence_converts_fluid_ounces_to_millilitres():
    rows = [
        observation("fluid-ounce", "fluid_intake", 4, value="8", units="fl_oz", evidence=["source-a"]),
        observation("fluid-ml", "fluid_intake", 2, value="500", units="ml", evidence=["source-b"]),
    ]
    result = evaluate_wellbeing_patterns(rows, NOW)
    sequence = next(
        item for item in result
        if item["pattern_type"] == "wellbeing_fluid_volume_measurement_sequence"
    )
    assert sequence["measurement_unit"] == "mL"
    assert sequence["first_volume_ml"] == "236.59"
    assert sequence["latest_volume_ml"] == "500.00"



def test_copied_source_family_is_not_counted_as_multiple_wellbeing_sources():
    first = observation(
        "copied-a", "appetite", 5, value="reduced_appetite_or_intake",
        evidence=["evidence-a"],
        source_lineage=[{
            "evidence_id": "evidence-a", "lineage_id": "hospital-document-family",
            "independence_status": "shared_origin",
        }],
    )
    second = observation(
        "copied-b", "appetite", 2, value="reduced_appetite_or_intake",
        evidence=["evidence-b"],
        source_lineage=[{
            "evidence_id": "evidence-b", "lineage_id": "hospital-document-family",
            "independence_status": "shared_origin",
        }],
    )
    source = {
        "status": "available", "items": [first, second],
        "candidate_scan_complete": True, "returned_history_complete": True,
        "has_more": False, "candidate_count": 2, "returned_count": 2,
    }

    result = build_wellbeing_assessment(source, as_of=NOW)

    assert result["history_complete"] is True
    assert result["eligible_observations_count"] == 2
    assert result["patterns"] == []



def test_wellbeing_patterns_are_withheld_when_document_lineage_permission_was_not_requested():
    rows = [
        observation("permission-a", "appetite", 5, evidence=["evidence-a"]),
        observation("permission-b", "appetite", 2, evidence=["evidence-b"]),
    ]
    source = {
        "status": "available", "items": rows,
        "lineage_scope_status": "not_requested_permission",
        "candidate_scan_complete": True, "returned_history_complete": True,
        "has_more": False, "candidate_count": 2, "returned_count": 2,
    }

    result = build_wellbeing_assessment(source, as_of=NOW)

    assert result["status"] == "partial"
    assert result["history_complete"] is False
    assert result["eligible_observations_count"] == 0
    assert result["patterns"] == []
    assert "document-provenance permission" in result["interpretation_limit"]


def test_wellbeing_history_is_partial_when_source_lineage_is_pending_or_unavailable():
    pending = observation(
        "pending-lineage", "appetite", 5, value="reduced_appetite_or_intake",
        evidence=["evidence-pending"],
        source_lineage=[{
            "evidence_id": "evidence-pending", "lineage_id": None,
            "independence_status": "lineage_review_required",
        }],
    )
    unavailable = observation(
        "unavailable-lineage", "appetite", 2, value="reduced_appetite_or_intake",
        evidence=["evidence-unavailable"],
        source_lineage=[{
            "evidence_id": "evidence-unavailable", "lineage_id": None,
            "independence_status": "lineage_unavailable",
        }],
    )
    source = {
        "status": "available", "items": [pending, unavailable],
        "candidate_scan_complete": True, "returned_history_complete": True,
        "has_more": False, "candidate_count": 2, "returned_count": 2,
    }

    result = build_wellbeing_assessment(source, as_of=NOW)

    assert result["status"] == "partial"
    assert result["history_complete"] is False
    assert result["eligible_observations_count"] == 0
    assert result["patterns"] == []
    assert result["source_lineage_review_required_count"] == 1
    assert result["source_lineage_unavailable_count"] == 1
    assert "awaiting correction review" in result["interpretation_limit"]
    assert "lineage could not be checked" in result["interpretation_limit"]

