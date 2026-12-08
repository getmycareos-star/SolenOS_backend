"""PostgreSQL integration tests for subject-scoped, append-only observation coverage."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.database import SessionLocal
from app.main import app
from app.models.observation_coverage import ObservationCoverage

pytestmark = pytest.mark.skipif(
    SessionLocal.kw["bind"].dialect.name != "postgresql",
    reason="Requires the PostgreSQL migration integration database",
)


def _session(client: TestClient):
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "PostgreSQL coverage lifecycle", "caregiver_name": "Family caregiver"},
    )
    assert response.status_code == 201, response.text
    value = response.json()
    return value, {"Authorization": f"Bearer {value['access_token']}"}


def test_postgres_subject_coverage_is_scoped_correctable_idempotent_and_append_only():
    client = TestClient(app)
    session, headers = _session(client)
    person_id = session["person"]["id"]
    other_session, other_headers = _session(client)
    other_person_id = other_session["person"]["id"]
    now = datetime.now(timezone.utc).replace(microsecond=0)
    start = (now - timedelta(days=21)).isoformat()
    end = (now - timedelta(days=7)).isoformat()

    domain = client.post(
        "/api/v1/change/coverage",
        headers=headers,
        json={
            "person_id": person_id,
            "subject_type": "daily_activity",
            "window_start": start,
            "window_end": end,
            "coverage_status": "covered",
            "source_evidence_ids": [],
            "rationale": "The caregiver broadly observed daily activities during this period.",
        },
    )
    assert domain.status_code == 201, domain.text

    original = client.post(
        "/api/v1/change/coverage",
        headers=headers,
        json={
            "person_id": person_id,
            "subject_type": "daily_activity",
            "subject_id": "dressing",
            "window_start": start,
            "window_end": end,
            "coverage_status": "covered",
            "source_evidence_ids": [],
            "rationale": "Dressing was observed throughout this period.",
        },
    )
    assert original.status_code == 201, original.text

    correction_payload = {
        "person_id": person_id,
        "subject_type": "daily_activity",
        "subject_id": "dressing",
        "supersedes_coverage_id": original.json()["id"],
        "window_start": start,
        "window_end": end,
        "coverage_status": "uncovered",
        "source_evidence_ids": [],
        "rationale": "Correction: dressing was not observed throughout this period.",
    }
    correction = client.post("/api/v1/change/coverage", headers=headers, json=correction_payload)
    assert correction.status_code == 201, correction.text
    assert correction.json()["supersedes_coverage_id"] == original.json()["id"]

    replay = client.post("/api/v1/change/coverage", headers=headers, json=correction_payload)
    assert replay.status_code == 201, replay.text
    assert replay.json()["id"] == correction.json()["id"]

    second_correction_payload = {
        "person_id": person_id,
        "subject_type": "daily_activity",
        "subject_id": "dressing",
        "supersedes_coverage_id": correction.json()["id"],
        "window_start": start,
        "window_end": end,
        "coverage_status": "partial",
        "source_evidence_ids": [],
        "rationale": "Further correction: only part of the period was actually observed.",
    }
    second_correction = client.post(
        "/api/v1/change/coverage",
        headers=headers,
        json=second_correction_payload,
    )
    assert second_correction.status_code == 201, second_correction.text

    subject_result = client.get(
        f"/api/v1/change/coverage/{person_id}",
        headers=headers,
        params={"subject_type": "daily_activity", "subject_id": "dressing", "window_start": start, "window_end": end},
    )
    assert subject_result.status_code == 200, subject_result.text
    assert subject_result.json()["coverage_status"] == "partial"
    assert [row["id"] for row in subject_result.json()["records"]] == [second_correction.json()["id"]]
    assert [row["id"] for row in subject_result.json()["history_records"]] == [original.json()["id"], correction.json()["id"]]

    domain_result = client.get(
        f"/api/v1/change/coverage/{person_id}",
        headers=headers,
        params={"subject_type": "daily_activity", "window_start": start, "window_end": end},
    )
    assert domain_result.status_code == 200, domain_result.text
    assert domain_result.json()["coverage_status"] == "covered"
    assert [row["id"] for row in domain_result.json()["records"]] == [domain.json()["id"]]

    foreign_read = client.get(
        f"/api/v1/change/coverage/{person_id}",
        headers=other_headers,
        params={"subject_type": "daily_activity", "subject_id": "dressing", "window_start": start, "window_end": end},
    )
    assert foreign_read.status_code in {403, 404}, foreign_read.text
    foreign_write = client.post(
        "/api/v1/change/coverage",
        headers=other_headers,
        json={
            "person_id": person_id,
            "subject_type": "daily_activity",
            "subject_id": "dressing",
            "window_start": start,
            "window_end": end,
            "coverage_status": "covered",
            "source_evidence_ids": [],
            "rationale": "A different caregiver cannot write to this care record.",
        },
    )
    assert foreign_write.status_code in {403, 404}, foreign_write.text
    assert other_person_id != person_id

    db = SessionLocal()
    try:
        rows = db.query(ObservationCoverage).filter(ObservationCoverage.person_id == person_id).all()
        assert len(rows) == 4
        stored_original = db.query(ObservationCoverage).filter_by(id=original.json()["id"]).one()
        assert stored_original.coverage_status == "covered"
        assert stored_original.supersedes_coverage_id is None
        stored_correction = db.query(ObservationCoverage).filter_by(id=correction.json()["id"]).one()
        assert stored_correction.supersedes_coverage_id == stored_original.id
        stored_second_correction = db.query(ObservationCoverage).filter_by(id=second_correction.json()["id"]).one()
        assert stored_second_correction.supersedes_coverage_id == stored_correction.id
        with pytest.raises(DBAPIError):
            db.execute(
                text("UPDATE observation_coverage SET rationale = :value WHERE id = :id"),
                {"value": "Direct SQL tampering", "id": stored_original.id},
            )
        db.rollback()
        with pytest.raises(DBAPIError):
            db.execute(
                text("DELETE FROM observation_coverage WHERE id = :id"),
                {"id": stored_original.id},
            )
        db.rollback()
    finally:
        db.close()
