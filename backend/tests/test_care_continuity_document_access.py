"""Least-privilege regression tests for the generic care-continuity evidence API."""
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app
from app.models.care import Evidence
from app.models.caregiver_access import CaregiverAccessGrant


engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def override_get_db():
    db = TestSessionLocal()
    try:
        yield db
    finally:
        db.close()


def setup_function():
    Base.metadata.create_all(bind=engine)
    app.dependency_overrides[get_db] = override_get_db
    main_module.SessionLocal = TestSessionLocal


def teardown_function():
    app.dependency_overrides.clear()
    main_module.SessionLocal = DefaultSessionLocal
    Base.metadata.drop_all(bind=engine)


def test_generic_evidence_resource_requires_document_permission_for_document_rows():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Care recipient", "caregiver_name": "Caregiver"},
    )
    assert created.status_code == 201, created.text
    session = created.json()

    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=session["person"]["id"],
            caregiver_id=session["caregiver"]["id"],
        ).one()
        # This member can read the care record and ordinary evidence but has
        # no permission to read original document material.
        grant.permissions = ["view_lcr", "add_evidence", "correct_records"]
        document = Evidence(
            person_id=session["person"]["id"],
            type="document",
            evidence_kind="uploaded_document",
            source_type="caregiver_upload",
            source_text="PRIVATE_DISCHARGE_SOURCE_TEXT_7f4c",
            uploaded_by_caregiver_id=session["caregiver"]["id"],
        )
        misclassified_document = Evidence(
            person_id=session["person"]["id"],
            type="care_note",
            evidence_kind="document_extraction",
            source_type="document",
            source_text="PRIVATE_MISCLASSIFIED_DOCUMENT_TEXT_8b2a",
            uploaded_by_caregiver_id=session["caregiver"]["id"],
        )
        ordinary = Evidence(
            person_id=session["person"]["id"],
            type="care_note",
            evidence_kind="caregiver_report",
            source_type="caregiver_report",
            source_text="Ordinary caregiver evidence remains available.",
            uploaded_by_caregiver_id=session["caregiver"]["id"],
        )
        db.add_all([document, misclassified_document, ordinary])
        db.commit()
        ordinary_id = str(ordinary.id)
        document_id = str(document.id)
        misclassified_id = str(misclassified_document.id)
    finally:
        db.close()

    response = client.get(
        "/api/v1/care-continuity/evidence",
        headers={"Authorization": f"Bearer {session['access_token']}"},
    )
    assert response.status_code == 200, response.text
    rows = response.json()
    visible_ids = {row["id"] for row in rows}
    assert visible_ids == {ordinary_id}
    assert document_id not in visible_ids
    assert misclassified_id not in visible_ids
    assert "PRIVATE_DISCHARGE_SOURCE_TEXT_7f4c" not in response.text
    assert "PRIVATE_MISCLASSIFIED_DOCUMENT_TEXT_8b2a" not in response.text
