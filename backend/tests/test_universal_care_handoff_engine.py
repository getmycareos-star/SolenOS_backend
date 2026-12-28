from datetime import datetime, timedelta, timezone
import pytest
from app.services.universal_care_handoff_engine import SUPPORTED_STANDARD_WINDOWS, build_deterministic_handoff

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
