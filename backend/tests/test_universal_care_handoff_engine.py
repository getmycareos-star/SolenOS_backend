from datetime import datetime, timedelta, timezone
import pytest
from app.services.universal_care_handoff_engine import SUPPORTED_STANDARD_WINDOWS, build_deterministic_handoff, compare_handoff_sources

def record(table, ident, text):
    return {"source_table":table,"source_id":ident,"text":text,"event_at":"2026-12-01T10:00:00+00:00",
        "recorded_at":"2026-12-01T11:00:00+00:00","epistemic_status":"reported","record_status":"recorded",
        "source_attribution":{"reporter":"caregiver-1"},"evidence_ids":["evidence-1"]}

def build(records, audience="family", days=30):
    end=datetime(2026,12,28,tzinfo=timezone.utc)
    return build_deterministic_handoff(records=records,audience=audience,purpose="family_transition",
        window_days=days,window_mode="rolling",window_start=end-timedelta(days=days),window_end=end,
        source_statuses={"care_events":{"status":"available"}},retrieval_complete=True,partial_sources=[])

def test_all_standard_periods_use_one_engine():
    assert SUPPORTED_STANDARD_WINDOWS==(7,30,60,90,120,240,365)
    for days in SUPPORTED_STANDARD_WINDOWS:
        assert build([record("care_events","e1","Reported event.")],days=days)["window"]["standard_period"]

def test_family_and_professional_have_distinct_protocols_and_same_source_lineage():
    rows=[record("care_events","e1","Reported event."),record("appointments","a1","Appointment.")]
    f,p=build(rows,"family"),build(rows,"professional")
    assert {x["source_ref"] for x in f["sections"]}=={x["source_ref"] for x in p["sections"]}
    assert f["audience_protocol"]!=p["audience_protocol"]

def test_conflicts_and_open_loops_remain_individual_items():
    result=build([record("contradictions","c1","Disagreement."),record("open_loop_records","o1","Still open." )],"professional",365)
    assert {x["source_ref"] for x in result["sections"]}=={"contradictions:c1","open_loop_records:o1"}

def test_sparse_records_never_claim_nothing_happened():
    end=datetime(2026,12,28,tzinfo=timezone.utc)
    result=build_deterministic_handoff(records=[],audience="family",purpose="family_transition",window_days=30,
        window_mode="rolling",window_start=end-timedelta(days=30),window_end=end,source_statuses={},
        retrieval_complete=False,partial_sources=["care_events"])
    assert "not evidence of absence" in result["coverage_disclosure"]

def test_model_cannot_change_text_or_provenance():
    item=build([record("care_events","e1","Caregiver reported dizziness.")])["sections"][0]
    assert item["summary"]=="Caregiver reported dizziness."
    assert item["supporting_quote"]==item["summary"]
    assert item["epistemic_status"]=="reported"
    assert item["source_attribution"]["reporter"]=="caregiver-1"

def test_invalid_window_is_rejected():
    with pytest.raises(ValueError): build([],days=366)


def test_longitudinal_timeline_buckets_use_event_time_and_keep_unknown_time_explicitly():
    rows = [
        record("care_events", "jan", "January event."),
        record("care_events", "feb", "February event."),
    ]
    rows[0]["event_at"] = "2026-01-03T09:00:00+00:00"
    rows[1]["event_at"] = "2026-02-11T09:00:00+00:00"
    rows[1]["recorded_at"] = "2026-12-01T09:00:00+00:00"
    result = build(rows, days=365)
    assert [item["period_key"] for item in result["timeline_buckets"]] == ["2026-01", "2026-02"]
    assert all(item["time_basis"] == "event_time" for item in result["timeline_buckets"])


def test_timeline_does_not_substitute_recorded_time_for_missing_event_time():
    row = record("care_events", "unknown-time", "Event with no event timestamp.")
    row["event_at"] = None
    result = build([row], days=365)
    assert result["timeline_buckets"][0]["period_key"] == "event_time_not_recorded"
    assert result["timeline_buckets"][0]["time_basis"] == "unknown"


def test_previous_handoff_comparison_distinguishes_changed_added_and_not_returned():
    previous = [
        {"source_table":"care_events","source_id":"one","source_fingerprint":"old"},
        {"source_table":"care_events","source_id":"two","source_fingerprint":"same"},
        {"source_table":"open_loop_records","source_id":"three","source_fingerprint":"open"},
    ]
    current = [
        {"source_table":"care_events","source_id":"one","source_fingerprint":"new"},
        {"source_table":"care_events","source_id":"two","source_fingerprint":"same"},
        {"source_table":"appointments","source_id":"four","source_fingerprint":"new"},
    ]
    result = compare_handoff_sources(previous, current)
    assert result["changed_source_refs"] == ["care_events:one"]
    assert result["added_source_refs"] == ["appointments:four"]
    assert result["unchanged_source_refs"] == ["care_events:two"]
    assert result["not_returned_in_current_selection_refs"] == ["open_loop_records:three"]
    assert "not evidence that it was deleted" in result["interpretation_limit"]


def test_medication_assertions_are_routed_to_medication_protocol_sections():
    family = record("care_assertions", "med-1", "Caregiver reported a medication.")
    family["details"] = {"field":"medication.current"}
    professional = build([family], "professional")
    family_result = build([family], "family")
    assert family_result["sections"][0]["section_key"] == "health_medication"
    assert professional["sections"][0]["section_key"] == "medication_reconciliation"


def test_long_source_excerpt_is_explicitly_marked_as_truncated():
    long_text = "x" * 1201
    item = build([record("care_events", "long-note", long_text)])["sections"][0]
    assert len(item["summary"]) == 1200
    assert item["source_text_truncated"] is True
    assert item["source_text_length"] == 1201
