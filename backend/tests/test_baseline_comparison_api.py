"""PostgreSQL-backed baseline comparison API isolation and provenance tests."""

import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.core.database import SessionLocal
from app.main import app
from app.models.anonymous_session import AnonymousSession
from app.models.care import CareEvent, Caregiver, Person, Evidence, Correction
from app.models.change import Baseline, Change
from app.core.change_enums import BaselineConfidence, BaselineType, ChangeType

pytestmark = pytest.mark.skipif(
    SessionLocal.kw["bind"].dialect.name != "postgresql",
    reason="Requires the PostgreSQL integration database; SQLite is not an accepted persistence substitute.",
)


def test_baseline_comparison_returns_only_same_person_linked_source_records():
    suffix = uuid.uuid4().hex
    person_id, caregiver_id = f"baseline-person-{suffix}", f"baseline-caregiver-{suffix}"
    other_person_id, other_caregiver_id = f"baseline-other-person-{suffix}", f"baseline-other-caregiver-{suffix}"
    token, other_token = f"baseline-comparison-{suffix}", f"baseline-comparison-other-{suffix}"
    session_id, other_session_id = f"baseline-session-{suffix}", f"baseline-other-session-{suffix}"
    source_id, event_id = f"baseline-source-{suffix}", f"baseline-event-{suffix}"
    other_event_id, current_event_id = f"baseline-other-event-{suffix}", f"baseline-current-event-{suffix}"
    baseline_id, prior_baseline_id = f"baseline-active-{suffix}", f"baseline-prior-{suffix}"
    unknown_baseline_id = f"baseline-unmapped-{suffix}"
    change_id, correction_id = f"baseline-change-{suffix}", f"baseline-correction-{suffix}"
    now = datetime.now(timezone.utc)
    db = SessionLocal()
    try:
        db.add_all([
            Person(id=person_id, name="Baseline test person"),
            Person(id=other_person_id, name="Other baseline test person"),
        ])
        db.flush()
        db.add_all([
            Caregiver(id=caregiver_id, name="Baseline test caregiver", email=f"baseline-{suffix}@example.test", relationship="Family", person_id=person_id),
            Caregiver(id=other_caregiver_id, name="Other baseline test caregiver", email=f"baseline-other-{suffix}@example.test", relationship="Family", person_id=other_person_id),
        ])
        db.flush()
        db.add_all([
            AnonymousSession(id=session_id, person_id=person_id, caregiver_id=caregiver_id, token_hash=hashlib.sha256(token.encode()).hexdigest(), expires_at=now + timedelta(days=1)),
            AnonymousSession(id=other_session_id, person_id=other_person_id, caregiver_id=other_caregiver_id, token_hash=hashlib.sha256(other_token.encode()).hexdigest(), expires_at=now + timedelta(days=1)),
            Evidence(id=source_id, person_id=person_id, type="caregiver_note", source_text="The caregiver reports a usual bedtime around 9 pm.", uploaded_by_caregiver_id=caregiver_id, reported_by_label="Family caregiver", source_type="caregiver_report"),
            CareEvent(id=event_id, person_id=person_id, event_type="sleep", status="recorded", occurred_at=now - timedelta(days=90), title="Usual sleep observation", description="Reported usual bedtime", created_by_caregiver_id=caregiver_id, evidence_ids=[source_id]),
            CareEvent(id=other_event_id, person_id=other_person_id, event_type="sleep", status="recorded", occurred_at=now - timedelta(days=90), title="Other person's private observation", created_by_caregiver_id=other_caregiver_id),
            CareEvent(id=current_event_id, person_id=person_id, event_type="mobility", status="recorded", occurred_at=now - timedelta(days=2), title="Recent mobility observation", created_by_caregiver_id=caregiver_id),
        ])
        db.flush()
        db.add_all([
            Change(id=change_id, person_id=person_id, subject_type="mobility", subject_id="", change_type=ChangeType.INCREASE, previous_state="Earlier mobility record", current_state="More support recorded", previous_count=2, current_count=5, baseline_coverage_status="covered", current_coverage_status="partial", baseline_coverage_fraction=1.0, current_coverage_fraction=0.5, time_provenance="observed_at_from_source_assertions", source_snapshot_fingerprint="a" * 64, evidence_ids=[current_event_id], confirmation_status="awaiting_confirmation", is_active=True, attention_candidate=True),
            Baseline(id=baseline_id, person_id=person_id, subject_type="sleep", subject_id="", baseline_type=BaselineType.PERSONAL_HISTORICAL, window_start=now - timedelta(days=120), window_end=now - timedelta(days=60), event_count=1, confidence=BaselineConfidence.LOW, is_stable=False, coverage_status="unknown", history_completeness="complete", analysis_version="postgres-baseline-test", documentation_bias_flag=True, evidence_ids=[event_id], is_active=True),
            Baseline(id=prior_baseline_id, person_id=person_id, subject_type="sleep", subject_id="", baseline_type=BaselineType.PERSONAL_HISTORICAL, window_start=now - timedelta(days=180), window_end=now - timedelta(days=120), event_count=1, confidence=BaselineConfidence.LOW, is_stable=False, coverage_status="unknown", history_completeness="complete", analysis_version="postgres-baseline-test-legacy", documentation_bias_flag=True, evidence_ids=[event_id], is_active=False, superseded_by_baseline_id=baseline_id, created_at=now - timedelta(days=10)),
            Baseline(id=unknown_baseline_id, person_id=person_id, subject_type="future_unmapped_subject", subject_id="", baseline_type=BaselineType.PERSONAL_HISTORICAL, window_start=now - timedelta(days=60), window_end=now - timedelta(days=42), event_count=1, confidence=BaselineConfidence.LOW, is_stable=False, coverage_status="unknown", history_completeness="unknown", analysis_version="postgres-baseline-test", documentation_bias_flag=False, evidence_ids=[], is_active=True),
            Correction(id=correction_id, person_id=person_id, target_type="evidence", target_id=source_id, original_text="usual bedtime around 8 pm", corrected_text="usual bedtime around 9 pm", reason="Caregiver corrected the original time", caregiver_id=caregiver_id),
        ])
        db.commit()

        client = TestClient(app)
        response = client.get(f"/api/v1/change/baselines/{person_id}/comparison", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["person_id"] == person_id
        assert payload["read_only"] is True
        assert {item["id"] for item in payload["baselines"]} == {baseline_id, prior_baseline_id, unknown_baseline_id}
        sleep_baseline = next(item for item in payload["baselines"] if item["id"] == baseline_id)
        assert sleep_baseline["monitoring_dimensions"] == ["physical_condition"]
        unknown_baseline = next(item for item in payload["baselines"] if item["id"] == unknown_baseline_id)
        assert unknown_baseline["monitoring_dimensions"] == []
        prior = next(item for item in payload["baselines"] if item["id"] == prior_baseline_id)
        assert prior["is_active"] is False and prior["superseded_by_baseline_id"] == baseline_id
        assert change_id in {item["id"] for item in payload["changes"]}
        projected_change = next(item for item in payload["changes"] if item["id"] == change_id)
        assert projected_change["attention_candidate"] is True
        assert projected_change["previous_count"] == 2
        assert projected_change["current_count"] == 5
        assert projected_change["baseline_coverage_status"] == "covered"
        assert projected_change["current_coverage_status"] == "partial"
        assert projected_change["baseline_coverage_fraction"] == 1.0
        assert projected_change["current_coverage_fraction"] == 0.5
        assert projected_change["time_provenance"] == "observed_at_from_source_assertions"
        assert projected_change["monitoring_dimensions"] == ["mobility"]
        assert {event["id"] for event in payload["events"]} >= {event_id, current_event_id}
        assert [item["id"] for item in payload["source_evidence"]] == [source_id]
        assert payload["source_evidence"][0]["source_text"].startswith("The caregiver reports")
        assert payload["source_evidence"][0]["reported_by_label"] == "Family caregiver"
        assert [item["id"] for item in payload["corrections"]] == [correction_id]
        assert payload["corrections"][0]["corrected_text"] == "usual bedtime around 9 pm"
        assert other_event_id not in {item["id"] for item in payload["events"]}
        forbidden = client.get(f"/api/v1/change/baselines/{person_id}/comparison", headers={"Authorization": f"Bearer {other_token}"})
        assert forbidden.status_code == 403
    finally:
        # The PostgreSQL integration database is disposable per CI run. UUID-scoped
        # fixtures prevent collisions across retries and parallel workers.
        db.close()
