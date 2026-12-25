"""Unit tests for Daily Care reporter/recorder separation."""
import uuid

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.api.v1 import _daily_capture_reporter_attribution
from app.core.database import get_db
from app.main import app
from app.models.care import CareEvent, Caregiver, Evidence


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
    SessionFactory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override_get_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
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
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def _postgres_url():
    import os

    value = (
        os.environ.get("SOLENOS_BENCHMARK_DATABASE_URL")
        or os.environ.get("TEST_POSTGRES_URL")
        or os.environ.get("DATABASE_URL", "")
    )
    if value.startswith("postgresql+psycopg://"):
        value = value.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    try:
        parsed = make_url(value)
    except Exception:
        pytest.skip("Reporter attribution integration requires a PostgreSQL test URL")
    if parsed.drivername not in {"postgresql", "postgresql+psycopg2"}:
        pytest.skip("Reporter attribution integration requires PostgreSQL")
    if parsed.host not in {"localhost", "127.0.0.1", "::1"}:
        pytest.skip("Reporter attribution integration is restricted to disposable local PostgreSQL")
    return value
