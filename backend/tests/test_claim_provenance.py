import json

import pytest

from app.services.claim_provenance import build_claim_provenance, unmatched_material_claims


def test_exact_statement_is_linked_only_to_the_source_that_contains_it():
    result = build_claim_provenance(
        "She felt unsteady near the kitchen.",
        [
            {
                "record_type": "care_event",
                "record_id": "event-1",
                "label": "Care entry",
                "source_text": "She felt unsteady near the kitchen.",
                "occurred_at": "2026-11-02T08:00:00+00:00",
            },
            {
                "record_type": "care_event",
                "record_id": "event-2",
                "label": "Care entry",
                "source_text": "She slept well last night.",
            },
        ],
    )
    claim = result["claims"][0]
    assert claim["support_status"] == "matched_saved_wording"
    assert [item["record_id"] for item in claim["source_references"]] == ["event-1"]


def test_unrelated_evidence_is_never_attached_to_a_claim():
    result = build_claim_provenance(
        "Your mother had three incidents of unsteadiness this month.",
        [
            {
                "record_type": "care_event",
                "record_id": "unrelated",
                "source_text": "Your mother attended an appointment this month.",
            }
        ],
    )
    claim = result["claims"][0]
    assert claim["support_status"] == "not_matched_to_saved_wording"
    assert claim["source_references"] == []
    assert result["unmatched_statement_count"] == 1


def test_paraphrase_is_not_misrepresented_as_an_exact_source_match():
    result = build_claim_provenance(
        "She was unstable while walking.",
        [{"record_type": "care_evidence", "record_id": "e1", "source_text": "She felt unsteady while walking."}],
    )
    assert result["claims"][0]["support_status"] == "not_matched_to_saved_wording"


def test_duplicate_sources_are_not_counted_as_independent_corroboration():
    source = {"record_type": "care_evidence", "label": "Saved note", "source_text": "She felt dizzy."}
    result = build_claim_provenance("She felt dizzy.", [
        {**source, "record_id": "e1"},
        {**source, "record_id": "e2"},
    ])
    assert len(result["claims"][0]["source_references"]) == 2
    assert "independent" in result["matching_limit"]



def test_matched_event_keeps_its_original_supporting_document_details():
    result = build_claim_provenance(
        "She felt dizzy after lunch.",
        [{
            "record_type": "care_event",
            "record_id": "event-with-document",
            "source_text": "She felt dizzy after lunch.",
            "related_evidence_ids": ["document-1"],
            "related_evidence": [{
                "record_id": "document-1",
                "label": "discharge-summary.pdf",
                "source_excerpt": "The patient reported dizziness after lunch.",
            }],
        }],
    )
    reference = result["claims"][0]["source_references"][0]
    assert reference["related_evidence"][0]["record_id"] == "document-1"
    assert reference["related_evidence"][0]["label"] == "discharge-summary.pdf"

def test_corrected_or_withdrawn_source_is_retained_as_history_not_current_support():
    result = build_claim_provenance(
        "She felt dizzy after lunch.",
        [{
            "record_type": "care_event",
            "record_id": "corrected-event",
            "source_text": "She felt dizzy after lunch.",
            "record_status": "superseded",
        }],
    )
    claim = result["claims"][0]
    assert claim["support_status"] == "matched_historical_only"
    assert claim["source_references"][0]["source_state_label"] == "Earlier or corrected record; not treated as current"
    assert result["unmatched_statement_count"] == 1

def test_claim_reference_carries_reviewed_source_relationship_and_duplicate_status():
    result = build_claim_provenance(
        "She felt dizzy after lunch.",
        [{
            "record_type": "care_evidence",
            "record_id": "evidence-1",
            "source_text": "She felt dizzy after lunch.",
            "source_independence_status": "shared_origin",
            "exact_wording_duplicate_count": 2,
        }],
    )
    reference = result["claims"][0]["source_references"][0]
    assert reference["source_independence_status"] == "shared_origin"
    assert reference["exact_wording_duplicate_count"] == 2

def test_correction_trace_keeps_the_prior_wording_and_reason():
    result = build_claim_provenance(
        "The updated note says she felt steady after lunch.",
        [{
            "record_type": "evidence_observation",
            "record_id": "corrected-observation",
            "source_text": "The updated note says she felt steady after lunch.",
            "record_status": "recorded",
            "correction_note": "This saved detail replaces an earlier version.",
            "correction_rationale": "The caregiver corrected the time of the observation.",
            "previous_source_excerpt": "She felt unsteady after lunch.",
        }],
    )
    reference = result["claims"][0]["source_references"][0]
    assert reference["correction_note"] == "This saved detail replaces an earlier version."
    assert reference["correction_rationale"] == "The caregiver corrected the time of the observation."
    assert reference["previous_source_excerpt"] == "She felt unsteady after lunch."

from datetime import datetime, timedelta, timezone

from app.services.claim_provenance import (
    build_distinct_event_aggregate,
    context_lines_to_source_records,
)


def test_three_incident_statement_is_supported_only_by_three_distinct_dated_events():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    end = datetime(2026, 11, 13, tzinfo=timezone.utc)
    events = [
        {
            "id": "incident-1", "event_type": "mobility", "status": "recorded",
            "occurred_at": datetime(2026, 11, 2, 8, tzinfo=timezone.utc),
            "title": "Unsteadiness near the kitchen", "description": "She felt unsteady.",
            "evidence_ids": ["source-note-1"],
        },
        {
            "id": "incident-2", "event_type": "mobility", "status": "recorded",
            "occurred_at": datetime(2026, 11, 6, 9, tzinfo=timezone.utc),
            "title": "Lost balance while standing", "description": "She lost balance.",
            "evidence_ids": ["source-note-2"],
        },
        {
            "id": "incident-3", "event_type": "mobility", "status": "completed",
            "occurred_at": datetime(2026, 11, 10, 10, tzinfo=timezone.utc),
            "title": "Stumbled near the bathroom", "description": "She stumbled.",
            "evidence_ids": ["source-note-3"],
        },
        {
            "id": "zz-duplicate-of-incident-1", "event_type": "mobility", "status": "recorded",
            "occurred_at": datetime(2026, 11, 2, 8, tzinfo=timezone.utc),
            "title": "Unsteadiness near the kitchen", "description": "She felt unsteady.",
            "evidence_ids": ["source-note-1"],
        },
        {
            "id": "pending-not-an-incident", "event_type": "mobility", "status": "pending",
            "occurred_at": datetime(2026, 11, 11, 8, tzinfo=timezone.utc),
            "title": "Unsteady while walking", "description": "Pending review.",
            "evidence_ids": ["source-note-4"],
        },
    ]
    aggregate = build_distinct_event_aggregate(
        events, topic="unsteadiness", start_at=start, end_at=end,
        window_label="this calendar month",
    )
    assert aggregate["status"] == "validated"
    assert aggregate["count"] == 3
    assert aggregate["duplicate_event_ids"] == ["zz-duplicate-of-incident-1"]
    assert [item["record_id"] for item in aggregate["source_references"]] == [
        "incident-1", "incident-2", "incident-3",
    ]
    provenance = build_claim_provenance(
        "Your mother has had three incidents of unsteadiness this month.",
        [],
        [aggregate],
    )
    claim = provenance["claims"][0]
    assert claim["support_status"] == "matched_validated_aggregate"
    assert len(claim["source_references"]) == 3
    assert provenance["unmatched_statement_count"] == 0


def test_numeric_claim_is_not_supported_when_its_count_does_not_match_the_events():
    aggregate = build_distinct_event_aggregate(
        [{
            "id": "incident-one", "event_type": "mobility", "status": "recorded",
            "occurred_at": datetime(2026, 11, 2, tzinfo=timezone.utc),
            "title": "Unsteadiness near the kitchen", "description": "",
        }],
        topic="unsteadiness",
        start_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        end_at=datetime(2026, 11, 13, tzinfo=timezone.utc),
        window_label="this calendar month",
    )
    provenance = build_claim_provenance(
        "Your mother has had three incidents of unsteadiness this month.",
        [],
        [aggregate],
    )
    assert provenance["claims"][0]["support_status"] == "aggregate_count_mismatch"
    assert provenance["claims"][0]["aggregate_review"]["count"] == 1
    assert provenance["claims"][0]["source_references"] == []


def test_incomplete_aggregate_never_supports_a_numeric_claim():
    aggregate = build_distinct_event_aggregate(
        [],
        topic="unsteadiness",
        start_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        end_at=datetime(2026, 11, 13, tzinfo=timezone.utc),
        window_label="this calendar month",
        truncated=True,
    )
    provenance = build_claim_provenance(
        "Your mother has had zero incidents of unsteadiness this month.",
        [],
        [aggregate],
    )
    assert aggregate["status"] == "incomplete_source_window"
    assert provenance["claims"][0]["support_status"] == "aggregate_not_validated"


def test_qwen_context_sources_are_tied_to_their_own_record_reference():
    records = context_lines_to_source_records([
        "Recorded care event [event-1]: She felt unsteady near the kitchen.",
        "Recorded appointment [appointment-1]: Routine visit scheduled.",
        "Persisted extracted document [analysis-1] from evidence [original-file-1]: extracted_text=She felt unsteady.",
        "No matching source was found.",
    ])
    assert [(item["record_type"], item["record_id"]) for item in records] == [
        ("care_event", "event-1"),
        ("appointment", "appointment-1"),
        ("document_extraction", "analysis-1"),
    ]
    document = records[2]
    assert document["related_evidence_ids"] == ["original-file-1"]
    provenance = build_claim_provenance("She felt unsteady near the kitchen.", records)
    assert provenance["claims"][0]["source_references"][0]["record_id"] == "event-1"

def test_same_day_identical_reports_with_different_times_are_not_guessed_as_one_or_two_incidents():
    aggregate = build_distinct_event_aggregate(
        [
            {
                "id": "same-day-a", "event_type": "mobility", "status": "recorded",
                "occurred_at": datetime(2026, 11, 4, 8, tzinfo=timezone.utc),
                "title": "Unsteadiness near the kitchen", "description": "She felt unsteady.",
            },
            {
                "id": "same-day-b", "event_type": "mobility", "status": "recorded",
                "occurred_at": datetime(2026, 11, 4, 10, tzinfo=timezone.utc),
                "title": "Unsteadiness near the kitchen", "description": "She felt unsteady.",
            },
        ],
        topic="unsteadiness",
        start_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        end_at=datetime(2026, 11, 13, tzinfo=timezone.utc),
        window_label="this calendar month",
    )
    assert aggregate["status"] == "ambiguous_duplicate_candidates"
    assert aggregate["count"] is None
    assert aggregate["source_references"] == []


def test_reviewed_shared_origin_evidence_does_not_inflate_distinct_incident_count():
    aggregate = build_distinct_event_aggregate(
        [
            {
                "id": "shared-origin-a", "event_type": "mobility", "status": "recorded",
                "occurred_at": datetime(2026, 11, 3, 8, tzinfo=timezone.utc),
                "title": "Unsteadiness reported by family", "description": "She felt unsteady.",
                "evidence_ids": ["note-original"],
            },
            {
                "id": "shared-origin-b", "event_type": "mobility", "status": "recorded",
                "occurred_at": datetime(2026, 11, 3, 8, tzinfo=timezone.utc),
                "title": "Unsteadiness copied into another note", "description": "A copied report.",
                "evidence_ids": ["note-copy"],
            },
        ],
        topic="unsteadiness",
        start_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        end_at=datetime(2026, 11, 13, tzinfo=timezone.utc),
        window_label="this calendar month",
        shared_origin_evidence_pairs={frozenset(("note-original", "note-copy"))},
    )
    assert aggregate["status"] == "validated"
    assert aggregate["count"] == 1
    assert aggregate["duplicate_event_ids"] == ["shared-origin-b"]

def test_corrected_linked_observation_blocks_a_current_incident_total():
    aggregate = build_distinct_event_aggregate(
        [{
            "id": "corrected-incident",
            "event_type": "mobility",
            "status": "recorded",
            "occurred_at": datetime(2026, 11, 2, 8, tzinfo=timezone.utc),
            "title": "Unsteadiness near the kitchen",
            "description": "Original interpretation from the note.",
            "evidence_ids": ["corrected-source"],
            "source_correction_requires_review": True,
        }],
        topic="unsteadiness",
        start_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        end_at=datetime(2026, 11, 13, tzinfo=timezone.utc),
        window_label="this calendar month",
    )
    assert aggregate["status"] == "source_correction_requires_review"
    assert aggregate["count"] is None
    provenance = build_claim_provenance(
        "Your mother has had one incident of unsteadiness this month.",
        [],
        [aggregate],
    )
    assert provenance["claims"][0]["support_status"] == "aggregate_not_validated"
    assert "corrected" in provenance["claims"][0]["aggregate_review"]["interpretation_limit"]

def test_no_matching_events_does_not_support_a_zero_incident_claim():
    aggregate = build_distinct_event_aggregate(
        [],
        topic="unsteadiness",
        start_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        end_at=datetime(2026, 11, 13, tzinfo=timezone.utc),
        window_label="this calendar month",
    )
    assert aggregate["status"] == "no_matching_records"
    assert aggregate["count"] == 0
    provenance = build_claim_provenance(
        "Your mother had zero incidents of unsteadiness this month.",
        [],
        [aggregate],
    )
    assert provenance["claims"][0]["support_status"] == "aggregate_not_validated"
    assert "does not establish that no incident occurred" in provenance["claims"][0]["aggregate_review"]["interpretation_limit"]

def test_material_care_paraphrase_without_exact_source_match_is_rejected():
    from app.services.claim_provenance import unmatched_material_claims

    provenance = build_claim_provenance(
        "Mum's mobility has worsened.",
        [{
            "record_type": "care_evidence",
            "record_id": "mobility-source",
            "source_text": "Caregiver reported that Mum walked less steadily yesterday.",
        }],
    )
    unmatched = unmatched_material_claims(provenance)
    assert len(unmatched) == 1
    assert unmatched[0]["support_status"] == "not_matched_to_saved_wording"


def test_exact_material_care_wording_is_not_flagged_as_unmatched():
    from app.services.claim_provenance import unmatched_material_claims

    sentence = "Caregiver reported that Mum felt unsteady."
    provenance = build_claim_provenance(
        sentence,
        [{
            "record_type": "care_evidence",
            "record_id": "unsteady-source",
            "source_text": sentence,
        }],
    )
    assert unmatched_material_claims(provenance) == []


def test_unsupported_appointment_status_is_a_material_claim():
    from app.services.claim_provenance import unmatched_material_claims

    provenance = build_claim_provenance(
        "The appointment is confirmed.",
        [{
            "record_type": "appointment",
            "record_id": "appointment-1",
            "source_text": "Appointment status: scheduled.",
        }],
    )
    assert len(unmatched_material_claims(provenance)) == 1


def test_unsupported_clinical_diagnosis_is_a_material_claim():
    from app.services.claim_provenance import unmatched_material_claims

    provenance = build_claim_provenance("She has dementia.", [])
    assert len(unmatched_material_claims(provenance)) == 1


def test_questions_and_conditional_guidance_are_not_classified_as_care_assertions():
    from app.services.claim_provenance import unmatched_material_claims

    provenance = build_claim_provenance(
        "Has Mum's mobility changed?\nPlease ask the clinician whether her medication needs review.",
        [],
    )
    assert unmatched_material_claims(provenance) == []

def test_reported_evidence_requires_the_response_to_preserve_attribution():
    from app.services.claim_provenance import unmatched_material_claims

    source = {
        "record_type": "care_evidence",
        "record_id": "reported-mobility",
        "source_text": "Sarah reported that Mum felt unsteady.",
        "record_status": "caregiver_reported",
        "reported_by": "Sarah",
    }
    unqualified = build_claim_provenance("Mum felt unsteady.", [source])
    assert unqualified["claims"][0]["support_status"] == "not_matched_to_saved_wording"
    assert len(unmatched_material_claims(unqualified)) == 1

    attributed = build_claim_provenance("Sarah reported that Mum felt unsteady.", [source])
    assert attributed["claims"][0]["support_status"] == "matched_saved_wording"
    assert unmatched_material_claims(attributed) == []


def test_event_claim_inherits_report_attribution_from_linked_evidence():
    result = build_claim_provenance(
        "Mum fell.",
        [{
            "record_type": "care_event",
            "record_id": "reported-event",
            "source_text": "Mum fell.",
            "record_status": "recorded",
            "related_evidence": [{
                "record_id": "reported-evidence",
                "record_status": "caregiver_reported",
                "reported_by": "Sarah",
            }],
        }],
    )
    assert result["claims"][0]["support_status"] == "not_matched_to_saved_wording"


def test_shared_lcr_context_source_types_are_mapped_before_enrichment():
    from app.services.claim_provenance import context_lines_to_source_records

    records = context_lines_to_source_records([
        "Shared LCR context: " + json.dumps({
            "source_type": "events",
            "source_id": "event-source-map",
            "record": {
                "id": "event-source-map",
                "status": "recorded",
                "time_provenance": "caregiver_reported",
                "occurred_at": "2026-11-23T12:00:00+00:00",
            },
        })
    ])
    assert len(records) == 1
    assert records[0]["record_type"] == "care_event"
    assert records[0]["record_status"] == "recorded"
    assert records[0]["source_attribution"] == "caregiver_reported"


def test_negation_and_uncertainty_are_not_removed_from_supported_claims():
    negative = build_claim_provenance(
        "Sarah reported that Mum did not fall.",
        [{
            "record_type": "care_evidence",
            "record_id": "negative-report",
            "source_text": "Sarah reported that Mum did not fall.",
            "record_status": "caregiver_reported",
            "reported_by": "Sarah",
        }],
    )
    uncertain = build_claim_provenance(
        "Sarah reported that Mum may have fallen.",
        [{
            "record_type": "care_evidence",
            "record_id": "uncertain-report",
            "source_text": "Sarah reported that Mum may have fallen.",
            "record_status": "caregiver_reported",
            "reported_by": "Sarah",
        }],
    )
    assert negative["claims"][0]["support_status"] == "matched_saved_wording"
    assert uncertain["claims"][0]["support_status"] == "matched_saved_wording"

def test_explicitly_attributed_exact_source_quote_is_supported():
    source_text = "Caregiver reported that Mum had a quieter night last week."
    provenance = build_claim_provenance(
        "Caregiver-reported: “Mum had a quieter night last week.”",
        [{
            "record_type": "care_event",
            "record_id": "quoted-care-event",
            "source_text": source_text,
            "record_status": "recorded",
            "source_attribution": "caregiver_reported",
        }],
    )
    assert provenance["claims"][0]["support_status"] == "matched_saved_wording"
    assert provenance["claims"][0]["source_references"][0]["matched_passage"] == (
        "Mum had a quieter night last week."
    )


def test_exact_source_quote_without_attribution_is_not_supported_for_reported_evidence():
    provenance = build_claim_provenance(
        "“Mum had a quieter night last week.”",
        [{
            "record_type": "care_event",
            "record_id": "unattributed-quoted-care-event",
            "source_text": "Caregiver reported that Mum had a quieter night last week.",
            "record_status": "recorded",
            "source_attribution": "caregiver_reported",
        }],
    )
    assert provenance["claims"][0]["support_status"] == "not_matched_to_saved_wording"


def test_attributed_quote_must_exist_verbatim_in_the_same_source():
    provenance = build_claim_provenance(
        "Caregiver-reported: “Mum slept through the night.”",
        [{
            "record_type": "care_event",
            "record_id": "different-quoted-care-event",
            "source_text": "Caregiver reported that Mum had a quieter night last week.",
            "record_status": "recorded",
            "source_attribution": "caregiver_reported",
        }],
    )
    assert provenance["claims"][0]["support_status"] == "not_matched_to_saved_wording"

def test_lcr_event_evidence_prefix_resolves_to_persisted_event_type():
    from app.services.claim_provenance import context_lines_to_source_records

    records = context_lines_to_source_records([
        'LCR event evidence: {"event_id":"lcr-event-42","title":"Mobility update",'
        '"description":"Caregiver reported that Mum felt unsteady."}'
    ])
    assert records == [{
        "record_type": "care_event",
        "record_id": "lcr-event-42",
        "label": "Care update",
        "source_text": (
            'LCR event evidence: {"event_id":"lcr-event-42","title":"Mobility update",'
            '"description":"Caregiver reported that Mum felt unsteady."}'
        ),
        "source_excerpt": (
            'LCR event evidence: {"event_id":"lcr-event-42","title":"Mobility update",'
            '"description":"Caregiver reported that Mum felt unsteady."}'
        ),
        "record_status": None,
        "related_evidence_ids": [],
        "person_id": None,
        "reported_by": None,
        "occurred_at": None,
        "recorded_at": None,
    }]



def test_shared_lineage_service_deduplicates_explicit_origin_but_not_hash_only_matches():
    from types import SimpleNamespace
    from app.services.evidence_lineage import build_evidence_lineage

    rows = [
        SimpleNamespace(
            id="origin-a", parent_evidence_id=None,
            original_source_reference="https://records.example/source/visit-17",
            source_text_sha256="same-hash", transfer_source=None, transfer_reference=None,
        ),
        SimpleNamespace(
            id="origin-b", parent_evidence_id="origin-a",
            original_source_reference="https://records.example/source/visit-17",
            source_text_sha256="same-hash", transfer_source=None, transfer_reference=None,
        ),
        SimpleNamespace(
            id="independent-identical-text", parent_evidence_id=None,
            original_source_reference="https://records.example/source/independent-visit",
            source_text_sha256="same-hash", transfer_source=None, transfer_reference=None,
        ),
    ]
    lineage_by_id, _ = build_evidence_lineage(rows, [], [
        "origin-a", "origin-b", "independent-identical-text"
    ])
    groups = {}
    for evidence_id, lineage_id in lineage_by_id.items():
        groups.setdefault(lineage_id, []).append(evidence_id)
    shared_pairs = {
        frozenset((left, right))
        for evidence_ids in groups.values()
        for index, left in enumerate(sorted(set(evidence_ids)))
        for right in sorted(set(evidence_ids))[index + 1:]
    }
    assert frozenset(("origin-a", "origin-b")) in shared_pairs
    assert frozenset(("origin-a", "independent-identical-text")) not in shared_pairs

    aggregate = build_distinct_event_aggregate(
        [
            {
                "id": "event-a", "event_type": "care_observation", "status": "recorded",
                "occurred_at": datetime(2026, 11, 3, 9, 0, tzinfo=timezone.utc),
                "title": "Mobility", "description": "Caregiver reported one episode of unsteadiness.",
                "evidence_ids": ["origin-a"],
            },
            {
                "id": "event-b", "event_type": "care_observation", "status": "recorded",
                "occurred_at": datetime(2026, 11, 4, 9, 0, tzinfo=timezone.utc),
                "title": "Mobility", "description": "Caregiver reported one episode of unsteadiness.",
                "evidence_ids": ["origin-b"],
            },
            {
                "id": "event-c", "event_type": "care_observation", "status": "recorded",
                "occurred_at": datetime(2026, 11, 5, 9, 0, tzinfo=timezone.utc),
                "title": "Mobility", "description": "Caregiver reported one episode of unsteadiness.",
                "evidence_ids": ["independent-identical-text"],
            },
        ],
        topic="unsteadiness",
        start_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        end_at=datetime(2026, 11, 13, tzinfo=timezone.utc),
        window_label="first half of November",
        shared_origin_evidence_pairs=shared_pairs,
    )
    assert aggregate["status"] == "validated"
    assert aggregate["count"] == 2
    assert aggregate["duplicate_event_ids"] == ["event-b"]

def test_source_text_attribution_marker_cannot_be_dropped_from_claim():
    result = build_claim_provenance(
        "Mum's mobility changed.",
        [{
            "record_type": "care_evidence",
            "record_id": "attributed-source-text",
            "source_text": "Mum's mobility changed according to Sarah.",
            "record_status": "recorded",
        }],
    )
    assert result["claims"][0]["support_status"] == "not_matched_to_saved_wording"

def test_document_extraction_context_resolves_capture_analysis_id():
    from app.services.claim_provenance import context_lines_to_source_records

    records = context_lines_to_source_records([
        'LCR document extraction: {"capture_analysis_id":"capture-analysis-42",'
        '"text":"The uploaded note describes restless sleep."}'
    ])
    assert len(records) == 1
    assert records[0]["record_type"] == "document_extraction"
    assert records[0]["record_id"] == "capture-analysis-42"



def test_claim_provenance_rejects_exact_wording_from_another_person():
    result = build_claim_provenance(
        "Mum felt unsteady near the kitchen.",
        [{
            "record_type": "care_event",
            "record_id": "other-person-event",
            "person_id": "person-b",
            "source_text": "Mum felt unsteady near the kitchen.",
            "record_status": "recorded",
        }],
        expected_person_id="person-a",
    )
    assert result["claims"][0]["support_status"] == "not_matched_to_saved_wording"
    assert result["claims"][0]["source_references"] == []
    assert unmatched_material_claims(result)


def test_claim_provenance_rejects_unscoped_source_when_person_is_required():
    result = build_claim_provenance(
        "Mum felt unsteady near the kitchen.",
        [{
            "record_type": "care_event",
            "record_id": "unscoped-event",
            "source_text": "Mum felt unsteady near the kitchen.",
            "record_status": "recorded",
        }],
        expected_person_id="person-a",
    )
    assert result["claims"][0]["support_status"] == "not_matched_to_saved_wording"


def test_claim_provenance_accepts_exact_wording_only_for_expected_person():
    result = build_claim_provenance(
        "Mum felt unsteady near the kitchen.",
        [{
            "record_type": "care_event",
            "record_id": "person-a-event",
            "person_id": "person-a",
            "source_text": "Mum felt unsteady near the kitchen.",
            "record_status": "recorded",
        }],
        expected_person_id="person-a",
    )
    assert result["claims"][0]["support_status"] == "matched_saved_wording"
    assert result["claims"][0]["source_references"][0]["person_scope_status"] == "matched"


def test_claim_with_an_added_event_date_is_not_supported_by_undated_source_wording():
    from app.services.claim_provenance import unmatched_material_claims

    source = {
        "record_type": "care_event",
        "record_id": "mobility-event",
        "source_text": "Caregiver reported that Mum felt unsteady.",
        "occurred_at": "2026-11-20T09:00:00+00:00",
        "recorded_at": "2026-11-23T16:30:00+00:00",
        "person_id": "person-1",
    }
    provenance = build_claim_provenance(
        "Caregiver reported that Mum felt unsteady on Sunday.",
        [source],
        expected_person_id="person-1",
    )
    assert provenance["claims"][0]["support_status"] == "not_matched_to_saved_wording"
    assert unmatched_material_claims(provenance)


def test_negated_conflicting_source_is_not_used_to_support_positive_claim():
    provenance = build_claim_provenance(
        "Mum walked steadily after lunch.",
        [
            {
                "record_type": "care_event",
                "record_id": "report-a",
                "source_text": "Mum walked steadily after lunch.",
                "person_id": "person-1",
            },
            {
                "record_type": "care_event",
                "record_id": "report-b",
                "source_text": "Mum did not walk steadily after lunch.",
                "person_id": "person-1",
            },
        ],
        expected_person_id="person-1",
    )
    claim = provenance["claims"][0]
    assert claim["support_status"] == "matched_saved_wording"
    assert [ref["record_id"] for ref in claim["source_references"]] == ["report-a"]
    # This matcher is not the conflict resolver; it must not cite the negated
    # passage as support for the positive statement. Conflict context is carried
    # separately by the authoritative LCR projection.
    assert claim["source_references"][0]["person_scope_status"] == "matched"


def test_document_author_and_source_label_are_not_reporter_identity():
    provenance = build_claim_provenance(
        "The discharge summary records a fall near the bed.",
        [{
            "record_type": "care_evidence",
            "record_id": "document-source",
            "source_text": "The discharge summary records a fall near the bed.",
            "record_status": "uploaded",
            "original_author": "Hospital discharge summary author",
            "source_label": "Discharge summary",
            "person_id": "person-1",
        }],
        expected_person_id="person-1",
    )
    reference = provenance["claims"][0]["source_references"][0]
    assert reference["reported_by"] is None


def test_reported_source_is_not_promoted_to_verified_by_claim_provenance():
    provenance = build_claim_provenance(
        "Caregiver reported that Mum felt dizzy.",
        [{
            "record_type": "care_evidence",
            "record_id": "report-1",
            "source_text": "Caregiver reported that Mum felt dizzy.",
            "record_status": "caregiver_reported",
            "epistemic_status": "reported",
            "reported_by": "Caregiver",
            "person_id": "person-1",
        }],
        expected_person_id="person-1",
    )
    reference = provenance["claims"][0]["source_references"][0]
    assert reference["record_status"] == "caregiver_reported"
    assert reference["epistemic_status"] == "reported"
    assert reference["person_scope_status"] == "matched"


def test_bracketed_context_record_preserves_embedded_person_scope():
    from app.services.claim_provenance import context_lines_to_source_records

    records = context_lines_to_source_records([
        'Canonical LCR source [event-1]: {"source_type":"care_events","record":{"id":"event-1","person_id":"person-other","description":"Caregiver reported that Mum felt unsteady."}}'
    ])
    assert len(records) == 1
    assert records[0]["record_id"] == "event-1"
    assert records[0]["person_id"] == "person-other"


def test_bracketed_context_record_does_not_let_missing_embedded_scope_become_implicit():
    from app.services.claim_provenance import context_lines_to_source_records

    records = context_lines_to_source_records([
        'Canonical LCR source [event-1]: {"source_type":"care_events","record":{"id":"event-1","description":"Caregiver reported that Mum felt unsteady."}}'
    ])
    assert len(records) == 1
    assert records[0]["person_id"] is None


@pytest.mark.parametrize(
    "statement",
    [
        "This could be dehydration.",
        "Her symptoms are consistent with a urinary tract infection.",
        "The new confusion suggests delirium.",
        "The breathing change may be due to pneumonia.",
    ],
)
def test_unsupported_inferential_medical_conclusions_are_material_claims(statement):
    provenance = build_claim_provenance(statement, [])
    assert unmatched_material_claims(provenance)


def test_pending_review_event_wording_cannot_support_a_current_care_claim():
    provenance = build_claim_provenance(
        "Mum felt unsteady near the kitchen.",
        [{
            "record_type": "care_event",
            "record_id": "pending-event",
            "source_text": "Mum felt unsteady near the kitchen.",
            "record_status": "pending_review",
            "person_id": "person-1",
        }],
        expected_person_id="person-1",
    )
    assert provenance["claims"][0]["support_status"] == "matched_non_current_only"
    assert unmatched_material_claims(provenance)


def test_reported_epistemic_status_does_not_override_pending_evidence_lifecycle():
    provenance = build_claim_provenance(
        "Caregiver reported that Mum felt dizzy.",
        [{
            "record_type": "care_evidence",
            "record_id": "pending-evidence",
            "source_text": "Caregiver reported that Mum felt dizzy.",
            "record_status": "reported",
            "source_lifecycle_status": "pending_review",
            "person_id": "person-1",
        }],
        expected_person_id="person-1",
    )
    reference = provenance["claims"][0]["source_references"][0]
    assert reference["record_status"] == "reported"
    assert reference["source_lifecycle_status"] == "pending_review"
    assert reference["source_state_label"] == "Pending or unreviewed source; not treated as established care information"
    assert unmatched_material_claims(provenance)


def test_completed_document_extraction_cannot_override_pending_original_evidence():
    provenance = build_claim_provenance(
        "The document reports that Mum felt dizzy.",
        [{
            "record_type": "document_extraction",
            "record_id": "extraction-1",
            "source_text": "The document reports that Mum felt dizzy.",
            "record_status": "completed",
            "related_evidence": [{
                "record_id": "evidence-1",
                "record_status": "reported",
                "source_lifecycle_status": "pending_review",
            }],
            "person_id": "person-1",
        }],
        expected_person_id="person-1",
    )
    assert provenance["claims"][0]["support_status"] == "matched_non_current_only"
    assert unmatched_material_claims(provenance)


def test_document_claim_with_withdrawn_original_evidence_is_historical_only():
    provenance = build_claim_provenance(
        "The document reports that Mum felt dizzy.",
        [{
            "record_type": "document_extraction",
            "record_id": "extraction-with-deleted-source",
            "source_text": "The document reports that Mum felt dizzy.",
            "record_status": "completed",
            "related_evidence": [{
                "record_id": "evidence-deleted",
                "record_status": "reported",
                "source_lifecycle_status": "deleted_by_caregiver",
            }],
            "person_id": "person-1",
        }],
        expected_person_id="person-1",
    )
    reference = provenance["claims"][0]["source_references"][0]
    assert reference["historical_only"] is True
    assert provenance["claims"][0]["support_status"] == "matched_historical_only"
    assert unmatched_material_claims(provenance)


def test_caregiver_deleted_evidence_cannot_support_a_current_claim():
    provenance = build_claim_provenance(
        "Caregiver reported that Mum felt dizzy.",
        [{
            "record_type": "care_evidence",
            "record_id": "deleted-evidence",
            "source_text": "Caregiver reported that Mum felt dizzy.",
            "record_status": "reported",
            "source_lifecycle_status": "deleted_by_caregiver",
            "person_id": "person-1",
        }],
        expected_person_id="person-1",
    )
    assert provenance["claims"][0]["support_status"] == "matched_historical_only"
    assert unmatched_material_claims(provenance)


def test_caregiver_attributed_lcr_assertion_is_a_resolvable_claim_source():
    records = context_lines_to_source_records([
        "Caregiver-attributed LCR assertion (status preserved): " + json.dumps({
            "assertion_id": "assertion-1",
            "source_type": "assertions",
            "record": {
                "id": "assertion-1",
                "person_id": "person-1",
                "source_text": "Caregiver reported that Mum felt dizzy.",
                "assertion_status": "reported",
                "epistemic_state": "reported",
                "recorded_at": "2026-11-24T10:00:00+00:00",
            },
        })
    ])
    assert len(records) == 1
    assert records[0]["record_type"] == "care_assertion"
    assert records[0]["record_id"] == "assertion-1"
    assert records[0]["person_id"] == "person-1"


def test_historical_caregiver_approved_assertion_context_is_resolvable():
    records = context_lines_to_source_records([
        "Caregiver-approved LCR assertion (source-attributed): " + json.dumps({
            "assertion_id": "assertion-historical-1",
            "field": "mobility",
            "value": "Mum felt unsteady near the kitchen.",
            "source_text": "Caregiver reported that Mum felt unsteady near the kitchen.",
            "status": "reported",
            "recorded_at": "2026-11-22T10:00:00+00:00",
        })
    ])
    assert len(records) == 1
    assert records[0]["record_type"] == "care_assertion"
    assert records[0]["record_id"] == "assertion-historical-1"
@pytest.mark.parametrize(
    ("statement", "source_text", "occurred_at", "recorded_at", "expected"),
    [
        (
            "Caregiver reported that Mum felt dizzy on 2026-11-20.",
            "Caregiver reported that Mum felt dizzy on 2026-11-20.",
            "2026-11-20T09:00:00+00:00",
            "2026-11-23T16:30:00+00:00",
            "matched_saved_wording",
        ),
        (
            "Caregiver reported that Mum felt dizzy on 2026-11-21.",
            "Caregiver reported that Mum felt dizzy on 2026-11-21.",
            "2026-11-20T09:00:00+00:00",
            "2026-11-23T16:30:00+00:00",
            "not_matched_to_saved_wording",
        ),
        (
            "Caregiver reported that Mum felt dizzy, recorded on 2026-11-22.",
            "Caregiver reported that Mum felt dizzy, recorded on 2026-11-22.",
            "2026-11-20T09:00:00+00:00",
            "2026-11-23T16:30:00+00:00",
            "not_matched_to_saved_wording",
        ),
        (
            "Caregiver reported that Mum felt dizzy on 2026-11-20.",
            "Caregiver reported that Mum felt dizzy on 2026-11-20.",
            None,
            "2026-11-23T16:30:00+00:00",
            "not_matched_to_saved_wording",
        ),
    ],
)
def test_exact_wording_cannot_override_persisted_event_or_recording_date(
    statement, source_text, occurred_at, recorded_at, expected
):
    result = build_claim_provenance(
        statement,
        [{
            "record_type": "care_event",
            "record_id": "dated-event",
            "person_id": "person-1",
            "source_text": source_text,
            "occurred_at": occurred_at,
            "recorded_at": recorded_at,
        }],
        expected_person_id="person-1",
    )
    assert result["claims"][0]["support_status"] == expected
    if expected == "not_matched_to_saved_wording":
        assert unmatched_material_claims(result)

@pytest.mark.parametrize(
    ("assessment_status", "expected_status"),
    [
        ("supported", "matched_saved_wording"),
        ("unverified", "matched_non_current_only"),
        ("not_assessed", "matched_non_current_only"),
        ("unavailable", "matched_non_current_only"),
        ("invalid_reviewer", "matched_non_current_only"),
        ("not_applicable", "matched_non_current_only"),
        ("conflicting", "matched_non_current_only"),
        ("contradicted", "matched_non_current_only"),
        ("stale", "matched_non_current_only"),
        ("partially_supported", "matched_non_current_only"),
        ("withdrawn", "matched_historical_only"),
        ("superseded", "matched_historical_only"),
        ("failed", "matched_non_current_only"),
        ("unexpected_status", "matched_non_current_only"),
    ],
)
def test_latest_human_claim_assessment_limits_assertion_source_support(
    assessment_status, expected_status
):
    source_text = "Caregiver reported that Mum felt dizzy."
    provenance = build_claim_provenance(
        source_text,
        [{
            "record_type": "care_assertion",
            "record_id": "reviewed-claim",
            "person_id": "person-1",
            "source_text": source_text,
            "record_status": "reported",
            "epistemic_status": "reported",
            "claim_assessment_id": "assessment-1",
            "claim_assessment_version": 3,
            "claim_assessment_status": assessment_status,
        }],
        expected_person_id="person-1",
    )
    claim = provenance["claims"][0]
    assert claim["support_status"] == expected_status
    assert claim["source_references"][0]["claim_assessment_status"] == assessment_status
    assert claim["source_references"][0]["claim_assessment_version"] == 3
    if expected_status != "matched_saved_wording":
        assert unmatched_material_claims(provenance)

def test_event_aggregate_excludes_events_without_an_explicit_eligible_status():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    end = datetime(2026, 11, 13, tzinfo=timezone.utc)
    events = [
        {
            "id": "explicit-recorded",
            "event_type": "mobility",
            "status": "recorded",
            "occurred_at": datetime(2026, 11, 2, 8, tzinfo=timezone.utc),
            "title": "Unsteadiness near the kitchen",
            "description": "Caregiver reported unsteadiness.",
        },
        {
            "id": "missing-status",
            "event_type": "mobility",
            "occurred_at": datetime(2026, 11, 3, 8, tzinfo=timezone.utc),
            "title": "Unsteadiness in hallway",
            "description": "Caregiver reported unsteadiness.",
        },
        {
            "id": "empty-status",
            "event_type": "mobility",
            "status": " ",
            "occurred_at": datetime(2026, 11, 4, 8, tzinfo=timezone.utc),
            "title": "Unsteadiness by doorway",
            "description": "Caregiver reported unsteadiness.",
        },
        {
            "id": "pending-status",
            "event_type": "mobility",
            "status": "pending",
            "occurred_at": datetime(2026, 11, 5, 8, tzinfo=timezone.utc),
            "title": "Unsteadiness near stairs",
            "description": "Awaiting review.",
        },
    ]
    aggregate = build_distinct_event_aggregate(
        events,
        topic="unsteadiness",
        start_at=start,
        end_at=end,
        window_label="November 1–12",
    )
    assert aggregate["status"] == "validated"
    assert aggregate["count"] == 1
    assert [item["record_id"] for item in aggregate["source_references"]] == ["explicit-recorded"]

def test_event_aggregate_requires_unique_persisted_event_ids():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    end = datetime(2026, 11, 13, tzinfo=timezone.utc)
    events = [
        {
            "id": "persisted-event-1",
            "event_type": "mobility",
            "status": "recorded",
            "occurred_at": datetime(2026, 11, 2, 8, tzinfo=timezone.utc),
            "title": "Unsteadiness near the kitchen",
        },
        {
            "id": "persisted-event-1",
            "event_type": "mobility",
            "status": "recorded",
            "occurred_at": datetime(2026, 11, 6, 8, tzinfo=timezone.utc),
            "title": "Unsteadiness near the stairs",
        },
        {
            "event_type": "mobility",
            "status": "recorded",
            "occurred_at": datetime(2026, 11, 8, 8, tzinfo=timezone.utc),
            "title": "Unsteadiness in hallway",
        },
    ]
    aggregate = build_distinct_event_aggregate(
        events,
        topic="unsteadiness",
        start_at=start,
        end_at=end,
        window_label="November 1–12",
    )
    assert aggregate["status"] == "validated"
    assert aggregate["count"] == 1
    assert [item["record_id"] for item in aggregate["source_references"]] == ["persisted-event-1"]

def test_material_care_claim_fragments_without_verbs_are_still_grounded():
    from app.services.claim_provenance import unmatched_material_claims

    for statement in (
        "Three falls this week.",
        "No falls this week.",
        "Mobility worsening.",
        "Appetite: poor.",
        "Medication discontinued.",
        "Mum's mobility changed.",
        "Her appetite fell.",
        "Her sleep declined.",
    ):
        provenance = build_claim_provenance(statement, [])
        assert unmatched_material_claims(provenance), statement

    exact = "Three falls this week."
    supported = build_claim_provenance(
        exact,
        [{
            "record_type": "care_evidence",
            "record_id": "three-falls",
            "source_text": exact,
            "record_status": "recorded",
        }],
    )
    assert unmatched_material_claims(supported) == []


def test_non_assertive_questions_and_guidance_with_material_terms_remain_excluded():
    from app.services.claim_provenance import unmatched_material_claims

    provenance = build_claim_provenance(
        "Would you ask whether there were three falls this week?\n"
        "Please ask the clinician about the medication change.",
        [],
    )
    assert unmatched_material_claims(provenance) == []



def test_context_parser_preserves_structured_observation_qualifiers_and_source_span():
    records = context_lines_to_source_records([
        'LCR evidence observation [observation-1]: {"source_type":"evidence_observations","record":{"id":"observation-1","person_id":"person-a","source_passage":"Sarah reported that Mum may have fallen.","source_span_start":12,"source_span_end":58,"negated":false,"hedge_marker":"may","ambiguity_note":"The exact time is unclear.","observation_kind":"caregiver_report","subject_label":"Mum","attribute":"fall","value_text":"may have fallen","observer_label":"Sarah","source_observation_id":"source-observation-1"}}'
    ])
    assert len(records) == 1
    record = records[0]
    assert record["record_type"] == "care_evidence_observation"
    assert record["source_passage"] == "Sarah reported that Mum may have fallen."
    assert record["source_span_start"] == 12
    assert record["source_span_end"] == 58
    assert record["hedge_marker"] == "may"
    assert record["ambiguity_note"] == "The exact time is unclear."
    assert record["observation_kind"] == "caregiver_report"
    assert record["subject_label"] == "Mum"
    assert record["attribute"] == "fall"
    assert record["observer_label"] == "Sarah"


def test_structured_negation_blocks_a_positive_claim_even_when_wording_matches():
    provenance = build_claim_provenance(
        "Sarah reported that Mum fell.",
        [{
            "record_type": "care_evidence_observation",
            "record_id": "negated-observation",
            "source_text": "Sarah reported that Mum fell.",
            "record_status": "recorded",
            "epistemic_status": "reported",
            "reported_by": "Sarah",
            "negated": True,
        }],
    )
    assert provenance["claims"][0]["support_status"] == "not_matched_to_saved_wording"
    assert provenance["claims"][0]["source_references"] == []


def test_structured_hedge_and_ambiguity_are_carried_into_the_source_reference():
    provenance = build_claim_provenance(
        "Sarah reported that Mum may have fallen.",
        [{
            "record_type": "care_evidence_observation",
            "record_id": "hedged-observation",
            "source_text": "Sarah reported that Mum may have fallen.",
            "record_status": "recorded",
            "epistemic_status": "reported",
            "reported_by": "Sarah",
            "hedge_marker": "may",
            "ambiguity_note": "The exact time is unclear.",
            "source_passage": "Sarah reported that Mum may have fallen.",
            "source_span_start": 0,
            "source_span_end": 40,
            "observation_kind": "caregiver_report",
            "attribute": "fall",
            "value_text": "may have fallen",
        }],
    )
    claim = provenance["claims"][0]
    assert claim["support_status"] == "matched_saved_wording"
    reference = claim["source_references"][0]
    assert reference["hedge_marker"] == "may"
    assert reference["ambiguity_note"] == "The exact time is unclear."
    assert reference["source_passage"] == "Sarah reported that Mum may have fallen."
    assert reference["observation_frame"]["attribute"] == "fall"


def test_structured_observation_qualifier_guard_requires_negation_and_uncertainty():
    from app.services.claim_provenance import structured_observation_qualifiers_preserved

    assert not structured_observation_qualifiers_preserved(
        "Mum fell.",
        {"source_passage": "Mum may have fallen.", "hedge_marker": "may"},
    )
    assert structured_observation_qualifiers_preserved(
        "Mum may have fallen.",
        {"source_passage": "Mum may have fallen.", "hedge_marker": "may"},
    )
    assert not structured_observation_qualifiers_preserved(
        "Mum fell.",
        {"source_passage": "Mum did not fall.", "negated": True},
    )
    assert structured_observation_qualifiers_preserved(
        "Mum did not fall.",
        {"source_passage": "Mum did not fall.", "negated": True},
    )
    assert not structured_observation_qualifiers_preserved(
        "Mum fell.",
        {"source_passage": "Mum fell.", "ambiguity_note": "The person referred to is unclear."},
    )
