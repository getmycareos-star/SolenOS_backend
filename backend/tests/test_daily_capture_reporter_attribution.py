"""Unit tests for Daily Care reporter/recorder separation."""
import uuid

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.v1 import _daily_capture_reporter_attribution
from app.main import app
from app.models.care import CareEvent, Caregiver, Evidence, Person
from app.services.daily_capture_evidence_backfill import backfill_daily_capture_evidence


@pytest.fixture
def caregiver():
    return Caregiver(id="caregiver-recorder-1", name="Alex", relationship="daughter", person_id="person-1")


def test_unknown_reporter_does_not_inherit_recorder_identity(caregiver):
    reporter_id, reporter_label = _daily_capture_reporter_attribution({}, caregiver)
    assert reporter_id is None
    assert reporter_label == "Not sure"


def test_self_reporter_is_linked_to_authenticated_caregiver(caregiver):
    reporter_id, reporter_label = _daily_capture_reporter_attribution({"reporter_kind": "self"}, caregiver)
    assert reporter_id == caregiver.id
    assert reporter_label == "Alex"


@pytest.mark.parametrize(
    ("kind", "label", "expected"),
    [
        ("family_member", "Sam", "Sam"),
        ("family_member", None, "Another family member"),
        ("healthcare_professional", "Dr Lee", "Dr Lee"),
        ("other", "Neighbour", "Neighbour"),
        ("unsure", "   ", "Not sure"),
    ],
)
def test_non_self_reporters_remain_unlinked(kind, label, expected, caregiver):
    reporter_id, reporter_label = _daily_capture_reporter_attribution(
        {"reporter_kind": kind, "reporter_label": label}, caregiver
    )
    assert reporter_id is None
    assert reporter_label == expected


@pytest.mark.parametrize("invalid_kind", ["workspace_member", [], {}, None])
def test_invalid_reporter_kind_is_rejected(invalid_kind, caregiver):
    with pytest.raises(HTTPException) as error:
        _daily_capture_reporter_attribution({"reporter_kind": invalid_kind}, caregiver)
    assert error.value.status_code == 422


def test_reporter_label_is_bounded(caregiver):
    with pytest.raises(HTTPException) as error:
        _daily_capture_reporter_attribution({"reporter_kind": "other", "reporter_label": "x" * 121}, caregiver)
    assert error.value.status_code == 422


def test_daily_capture_api_persists_reporter_separately_from_recorder_postgres():
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    cases = [
        ("self", None, None),
        ("family_member", "Aunt Mary", "Aunt Mary"),
        ("unsure", None, "Not sure"),
    ]
    try:
        with TestClient(app) as client:
            receipts = []
            for kind, label, expected_label in cases:
                created = client.post(
                    "/api/v1/sessions/anonymous",
                    json={"caregiver_name": f"Reporter attribution {uuid.uuid4().hex}"},
                )
                assert created.status_code == 201, created.text
                session = created.json()
                caregiver = session["caregiver"]
                person = session["person"]
                expected_label = caregiver["name"] if kind == "self" else expected_label
                response = client.post(
                    "/api/v1/daily-care/entries",
                    headers={"Authorization": f"Bearer {session['access_token']}"},
                    json={
                        "person_id": person["id"],
                        "caregiver_id": caregiver["id"],
                        "capture_kind": "natural_language_update",
                        "capture_idempotency_key": f"reporter-test-{uuid.uuid4().hex}",
                        "notes": f"Reporter attribution integration test: {kind}.",
                        "reporter_kind": kind,
                        "reporter_label": label,
                    },
                )
                assert response.status_code == 200, response.text
                receipt = response.json()
                assert receipt["success"] is True
                receipts.append((receipt, person["id"], caregiver["id"], kind, expected_label))
        with Session(engine) as db:
            for receipt, person_id, caregiver_id, kind, expected_label in receipts:
                event = db.query(CareEvent).filter(
                    CareEvent.id == receipt["id"],
                    CareEvent.person_id == person_id,
                ).one()
                evidence = db.query(Evidence).filter(
                    Evidence.id == receipt["evidence_ids"][0],
                    Evidence.person_id == person_id,
                ).one()
                assert event.created_by_caregiver_id == caregiver_id
                assert evidence.uploaded_by_caregiver_id == caregiver_id
                assert evidence.collected_by_caregiver_id == caregiver_id
                assert evidence.reported_by_label == expected_label
                assert evidence.reported_by_caregiver_id == (
                    caregiver_id if kind == "self" else None
                )
    finally:
        engine.dispose()


def _postgres_url():
    import os

    value = os.environ.get("DATABASE_URL", "")
    if value.startswith("postgresql+psycopg://"):
        value = value.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    if not value.startswith(("postgresql://", "postgresql+psycopg2://")):
        pytest.skip("Reporter attribution integration requires PostgreSQL DATABASE_URL")
    return value


def test_legacy_daily_capture_backfill_does_not_infer_reporter_postgres():
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    event_id = str(uuid.uuid4())
    original = "Legacy Daily Care event; original source text."
    try:
        with Session(engine) as db:
            db.add(Person(id=person_id, name="Legacy attribution test"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Recorder", relationship="daughter", person_id=person_id
            ))
            db.flush()
            db.add(CareEvent(
                id=event_id,
                person_id=person_id,
                event_type="daily_care_entry",
                status="recorded",
                title="Legacy Daily Care entry",
                description=original,
                created_by_caregiver_id=caregiver_id,
                evidence_ids=[],
            ))
            db.commit()
            result = backfill_daily_capture_evidence(db, apply=True, limit=10)
            assert result["created"] == 1
            event = db.query(CareEvent).filter_by(id=event_id, person_id=person_id).one()
            evidence = db.query(Evidence).filter_by(
                person_id=person_id, id=event.evidence_ids[0]
            ).one()
            assert evidence.source_text == original
            assert evidence.uploaded_by_caregiver_id == caregiver_id
            assert evidence.collected_by_caregiver_id == caregiver_id
            assert evidence.reported_by_caregiver_id is None
            assert evidence.reported_by_label == "Not recorded"
            db.delete(evidence)
            db.delete(event)
            db.query(Caregiver).filter_by(id=caregiver_id, person_id=person_id).delete()
            db.query(Person).filter_by(id=person_id).delete()
            db.commit()
    finally:
        engine.dispose()
