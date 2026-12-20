"""Least-privilege regression tests for the generic care-continuity evidence API."""
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app
from app.models.care import Caregiver, Evidence
from app.models.caregiver_intelligence import (
    CaregiverContext, CaregiverObservation, CaregiverPerspective, CaregiverProfile,
)
from app.core.caregiver_enums import ClaimType, InformationVisibility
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



def test_generic_caregiver_resources_preserve_private_owner_scope_and_explicit_sharing():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Care recipient", "caregiver_name": "Primary caregiver"},
    )
    assert created.status_code == 201, created.text
    session = created.json()

    db = TestSessionLocal()
    try:
        peer = Caregiver(
            id="peer-caregiver-for-private-resource-test",
            person_id=session["person"]["id"],
            name="Peer caregiver",
            relationship="family",
        )
        db.add(peer)
        db.flush()
        own_profile = CaregiverProfile(
            person_id=session["person"]["id"],
            session_caregiver_id=session["caregiver"]["id"],
            name="Primary caregiver",
            relationship="family",
        )
        peer_profile = CaregiverProfile(
            person_id=session["person"]["id"],
            session_caregiver_id=peer.id,
            name="Peer caregiver",
            relationship="family",
        )
        db.add_all([own_profile, peer_profile])
        db.flush()

        db.add_all([
            CaregiverPerspective(
                id="own-private-perspective",
                person_id=session["person"]["id"],
                caregiver_id=own_profile.id,
                claim_type=ClaimType.OBSERVATION,
                claim_content="My private perspective.",
                information_visibility=InformationVisibility.PRIVATE,
                is_promoted_to_shared=False,
            ),
            CaregiverPerspective(
                id="peer-private-perspective",
                person_id=session["person"]["id"],
                caregiver_id=peer_profile.id,
                claim_type=ClaimType.OBSERVATION,
                claim_content="Peer private perspective must not leak.",
                information_visibility=InformationVisibility.PRIVATE,
                is_promoted_to_shared=False,
            ),
            CaregiverPerspective(
                id="peer-shared-perspective",
                person_id=session["person"]["id"],
                caregiver_id=peer_profile.id,
                claim_type=ClaimType.OBSERVATION,
                claim_content="Peer perspective explicitly shared.",
                information_visibility=InformationVisibility.SHARED,
                is_promoted_to_shared=True,
            ),
            CaregiverObservation(
                id="own-private-observation",
                person_id=session["person"]["id"],
                caregiver_id=own_profile.id,
                observation_content="My private observation.",
                information_visibility=InformationVisibility.PRIVATE,
                is_promoted_to_shared=False,
            ),
            CaregiverObservation(
                id="peer-private-observation",
                person_id=session["person"]["id"],
                caregiver_id=peer_profile.id,
                observation_content="Peer private observation must not leak.",
                information_visibility=InformationVisibility.PRIVATE,
                is_promoted_to_shared=False,
            ),
            CaregiverObservation(
                id="peer-shared-observation",
                person_id=session["person"]["id"],
                caregiver_id=peer_profile.id,
                observation_content="Peer observation explicitly shared.",
                information_visibility=InformationVisibility.SHARED,
                is_promoted_to_shared=True,
            ),
            CaregiverContext(
                id="own-caregiver-context",
                person_id=session["person"]["id"],
                caregiver_id=own_profile.id,
                reported_by_caregiver_id=session["caregiver"]["id"],
                availability_notes="My private availability note.",
            ),
            CaregiverContext(
                id="peer-caregiver-context",
                person_id=session["person"]["id"],
                caregiver_id=peer_profile.id,
                reported_by_caregiver_id=peer.id,
                availability_notes="Peer private availability note must not leak.",
            ),
        ])
        db.commit()
    finally:
        db.close()

    headers = {"Authorization": f"Bearer {session['access_token']}"}
    perspectives = client.get(
        "/api/v1/care-continuity/caregiver-perspectives", headers=headers
    )
    observations = client.get(
        "/api/v1/care-continuity/caregiver-observations", headers=headers
    )
    contexts = client.get(
        "/api/v1/care-continuity/caregiver-contexts", headers=headers
    )
    assert perspectives.status_code == 200, perspectives.text
    assert observations.status_code == 200, observations.text
    assert contexts.status_code == 200, contexts.text

    perspective_ids = {row["id"] for row in perspectives.json()}
    observation_ids = {row["id"] for row in observations.json()}
    context_ids = {row["id"] for row in contexts.json()}
    assert perspective_ids == {"own-private-perspective", "peer-shared-perspective"}
    assert observation_ids == {"own-private-observation", "peer-shared-observation"}
    assert context_ids == {"own-caregiver-context"}
    assert "Peer private perspective must not leak." not in perspectives.text
    assert "Peer private observation must not leak." not in observations.text
    assert "Peer private availability note must not leak." not in contexts.text



def test_legacy_person_evidence_list_does_not_bypass_document_permission():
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
        grant.permissions = ["view_lcr", "add_evidence", "correct_records"]
        document = Evidence(
            person_id=session["person"]["id"],
            type="document",
            evidence_kind="uploaded_document",
            source_type="caregiver_upload",
            source_text="LEGACY_LIST_PRIVATE_DOCUMENT_TEXT_9c31",
            uploaded_by_caregiver_id=session["caregiver"]["id"],
        )
        ordinary = Evidence(
            person_id=session["person"]["id"],
            type="care_note",
            evidence_kind="caregiver_report",
            source_type="caregiver_report",
            source_text="Ordinary evidence is visible.",
            uploaded_by_caregiver_id=session["caregiver"]["id"],
        )
        db.add_all([document, ordinary])
        db.commit()
        document_id = str(document.id)
        ordinary_id = str(ordinary.id)
    finally:
        db.close()

    headers = {"Authorization": f"Bearer {session['access_token']}"}
    response = client.get(
        f"/api/v1/evidence/{session['person']['id']}",
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert {row["id"] for row in response.json()} == {ordinary_id}
    assert document_id not in response.text
    assert "LEGACY_LIST_PRIVATE_DOCUMENT_TEXT_9c31" not in response.text

    targeted = client.get(
        f"/api/v1/evidence/{session['person']['id']}",
        params={"ids": document_id},
        headers=headers,
    )
    assert targeted.status_code == 404, targeted.text
    assert "LEGACY_LIST_PRIVATE_DOCUMENT_TEXT_9c31" not in targeted.text



def test_shared_document_predicate_catches_all_legacy_document_markers():
    from sqlalchemy import Column, MetaData, String, Table, create_engine, insert, select
    from app.services.document_access import document_evidence_predicate

    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    evidence = Table(
        "evidence_probe",
        metadata,
        Column("id", String, primary_key=True),
        Column("type", String),
        Column("source_type", String),
        Column("evidence_kind", String),
    )
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(insert(evidence), [
            {"id": "type-document", "type": "Document", "source_type": "caregiver_upload", "evidence_kind": None},
            {"id": "source-document", "type": "care_note", "source_type": "DOCUMENT", "evidence_kind": None},
            {"id": "kind-upload", "type": "care_note", "source_type": "caregiver_upload", "evidence_kind": "uploaded_document"},
            {"id": "kind-extraction", "type": "care_note", "source_type": "caregiver_upload", "evidence_kind": "document_extraction"},
            {"id": "ordinary", "type": "care_note", "source_type": "caregiver_report", "evidence_kind": "caregiver_report"},
        ])
        visible = connection.execute(
            select(evidence.c.id).where(~document_evidence_predicate(evidence))
        ).scalars().all()
    engine.dispose()
    assert set(visible) == {"ordinary"}



def test_shared_document_predicate_hides_all_rows_when_classification_schema_is_incomplete():
    from sqlalchemy import Column, MetaData, String, Table, create_engine, insert, select
    from app.services.document_access import document_evidence_predicate

    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    incomplete_evidence = Table(
        "incomplete_evidence_probe",
        metadata,
        Column("id", String, primary_key=True),
        Column("type", String),
    )
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(insert(incomplete_evidence), [
            {"id": "row-a", "type": "care_note"},
            {"id": "row-b", "type": "document"},
        ])
        visible = connection.execute(
            select(incomplete_evidence.c.id).where(
                ~document_evidence_predicate(incomplete_evidence)
            )
        ).scalars().all()
    engine.dispose()
    assert visible == []
