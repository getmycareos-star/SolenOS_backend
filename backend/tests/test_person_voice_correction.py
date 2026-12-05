from fastapi.testclient import TestClient
from sqlalchemy import (
    Column, DateTime, ForeignKey, Integer, JSON, String, Table, Text,
    UniqueConstraint, create_engine, func,
)
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app
from app.models.care_continuity import CareAssertion
import app.api.person_voice as person_voice_module

engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)

if "care_assertion_revisions" not in Base.metadata.tables:
    Table(
        "care_assertion_revisions",
        Base.metadata,
        Column("id", String(36), primary_key=True),
        Column("person_id", String(36), ForeignKey("persons.id"), nullable=False),
        Column("assertion_id", String(36), ForeignKey("care_assertions.id"), nullable=False),
        Column("revision_number", Integer, nullable=False),
        Column("previous_payload", JSON),
        Column("current_payload", JSON),
        Column("revision_reason", Text),
        Column("provenance_id", String(36)),
        Column("changed_by_caregiver_id", String(36)),
        Column("changed_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
        UniqueConstraint("assertion_id", "revision_number"),
    )

TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


def setup_function():
    Base.metadata.create_all(bind=engine)
    app.dependency_overrides[get_db] = override_get_db
    main_module.SessionLocal = TestingSessionLocal


def teardown_function():
    app.dependency_overrides.clear()
    main_module.SessionLocal = DefaultSessionLocal
    Base.metadata.drop_all(bind=engine)


def _create_session(client: TestClient, name: str):
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": name, "caregiver_name": "Family caregiver"},
    )
    assert response.status_code == 201, response.text
    session = response.json()
    return session, {"Authorization": f"Bearer {session['access_token']}"}


def _seed_voice_entry(session: dict) -> str:
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    db = TestingSessionLocal()
    try:
        entry = CareAssertion(
            person_id=person_id,
            subject_type="person",
            subject_id=person_id,
            field="persons_voice.personal_preferences",
            assertion_kind="current_state",
            asserted_value="She prefers breakfast before getting dressed.",
            source_label="Person's Voice",
            source_text="She prefers breakfast before getting dressed.",
            source_context={
                "kind": "persons_voice",
                "category": "personal_preferences",
                "source_kind": "direct_expression",
                "contributor_label": None,
            },
            event_time_text="2026-12-04",
            assertion_status="reported",
            epistemic_state="reported",
            created_by_caregiver_id=caregiver_id,
        )
        db.add(entry)
        db.commit()
        db.refresh(entry)
        return str(entry.id)
    finally:
        db.close()


def _correction_payload():
    return {
        "asserted_value": "She prefers breakfast after getting dressed.",
        "category": "personal_preferences",
        "source_kind": "direct_expression",
        "contributor_label": None,
        "communication_method": "supported_communication",
        "support_used": "Picture choices and extra time.",
        "event_time_text": "2026-12-05",
        "correction_reason": "The earlier preference was recorded incorrectly.",
        "expected_assertion_status": "reported",
        "expected_asserted_value": "She prefers breakfast before getting dressed.",
    }


def test_person_voice_correction_supersedes_old_entry_and_preserves_revision():
    client = TestClient(app)
    session, headers = _create_session(client, "Person Voice correction recipient")
    old_id = _seed_voice_entry(session)

    response = client.post(
        f"/api/v1/care-continuity/person-voice/{old_id}/corrections",
        headers=headers,
        json=_correction_payload(),
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["idempotent_replay"] is False
    assert body["superseded_assertion"]["assertion_status"] == "superseded"
    replacement = body["replacement_assertion"]
    assert replacement["asserted_value"] == "She prefers breakfast after getting dressed."
    assert replacement["assertion_status"] == "reported"
    assert replacement["source_context"]["supersedes_assertion_id"] == old_id
    assert replacement["source_context"]["communication_method"] == "supported_communication"
    assert replacement["source_context"]["support_used"] == "Picture choices and extra time."

    db = TestingSessionLocal()
    try:
        old = db.query(CareAssertion).filter_by(id=old_id).one()
        assert old.assertion_status == "superseded"
        assert old.updated_by_caregiver_id == session["caregiver"]["id"]
        assert db.query(CareAssertion).filter_by(
            person_id=session["person"]["id"],
            assertion_status="reported",
            field="persons_voice.personal_preferences",
        ).count() == 1
        revisions = db.execute(
            Base.metadata.tables["care_assertion_revisions"].select().where(
                Base.metadata.tables["care_assertion_revisions"].c.assertion_id == old_id
            )
        ).mappings().all()
        assert len(revisions) == 1
        assert revisions[0]["previous_payload"]["assertion_status"] == "reported"
        assert revisions[0]["current_payload"]["assertion_status"] == "superseded"
        replacement_revisions = db.execute(
            Base.metadata.tables["care_assertion_revisions"].select().where(
                Base.metadata.tables["care_assertion_revisions"].c.assertion_id == replacement["id"]
            )
        ).mappings().all()
        assert len(replacement_revisions) == 1
        assert replacement_revisions[0]["previous_payload"] is None
        assert replacement_revisions[0]["current_payload"]["asserted_value"] == replacement["asserted_value"]
    finally:
        db.close()

    replay = client.post(
        f"/api/v1/care-continuity/person-voice/{old_id}/corrections",
        headers=headers,
        json=_correction_payload(),
    )
    assert replay.status_code == 201, replay.text
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["replacement_assertion"]["id"] == replacement["id"]


def test_person_voice_correction_rejects_stale_displayed_content():
    client = TestClient(app)
    session, headers = _create_session(client, "Person Voice stale correction recipient")
    old_id = _seed_voice_entry(session)
    payload = _correction_payload()
    payload["expected_asserted_value"] = "A stale value from an earlier screen."

    response = client.post(
        f"/api/v1/care-continuity/person-voice/{old_id}/corrections",
        headers=headers,
        json=payload,
    )
    assert response.status_code == 409, response.text

    db = TestingSessionLocal()
    try:
        old = db.query(CareAssertion).filter_by(id=old_id).one()
        assert old.assertion_status == "reported"
        assert db.query(CareAssertion).filter_by(
            person_id=session["person"]["id"],
            field="persons_voice.personal_preferences",
        ).count() == 1
    finally:
        db.close()


def test_person_voice_correction_rolls_back_both_records_when_reconciliation_fails(monkeypatch):
    client = TestClient(app)
    session, headers = _create_session(client, "Person Voice rollback recipient")
    old_id = _seed_voice_entry(session)

    def fail_reconciliation(*args, **kwargs):
        raise RuntimeError("synthetic reconciliation failure")

    monkeypatch.setattr(person_voice_module, "execute_care_continuity_reconciliation", fail_reconciliation)
    response = client.post(
        f"/api/v1/care-continuity/person-voice/{old_id}/corrections",
        headers=headers,
        json=_correction_payload(),
    )
    assert response.status_code == 503, response.text

    db = TestingSessionLocal()
    try:
        old = db.query(CareAssertion).filter_by(id=old_id).one()
        assert old.assertion_status == "reported"
        assert db.query(CareAssertion).filter_by(
            person_id=session["person"]["id"],
            field="persons_voice.personal_preferences",
        ).count() == 1
        revision_count = db.execute(
            Base.metadata.tables["care_assertion_revisions"].select().where(
                Base.metadata.tables["care_assertion_revisions"].c.assertion_id == old_id
            )
        ).fetchall()
        assert revision_count == []
    finally:
        db.close()



def test_generic_person_voice_create_rejects_fake_supersession_metadata():
    client = TestClient(app)
    session, headers = _create_session(client, "Person Voice fake supersession recipient")
    person_id = session["person"]["id"]
    response = client.post(
        "/api/v1/care-continuity/assertions",
        headers=headers,
        json={
            "subject_type": "person",
            "subject_id": person_id,
            "field": "persons_voice.personal_preferences",
            "assertion_kind": "current_state",
            "asserted_value": "She prefers breakfast after dressing.",
            "source_label": "Person's Voice",
            "source_text": "She prefers breakfast after dressing.",
            "source_context": {
                "kind": "persons_voice",
                "category": "personal_preferences",
                "source_kind": "direct_expression",
                "supersedes_assertion_id": "arbitrary-old-id",
            },
            "epistemic_state": "reported",
        },
    )
    assert response.status_code == 422, response.text
    assert "atomic correction workflow" in response.text


def test_person_voice_accepts_new_person_centred_categories_and_communication_provenance():
    client = TestClient(app)
    session, headers = _create_session(client, "Person Voice communication recipient")
    person_id = session["person"]["id"]
    response = client.post(
        "/api/v1/care-continuity/assertions",
        headers=headers,
        json={
            "subject_type": "person",
            "subject_id": person_id,
            "field": "persons_voice.daily_routines",
            "assertion_kind": "current_state",
            "asserted_value": "I prefer a quiet pause before morning activities.",
            "source_label": "Person's Voice",
            "source_text": "I prefer a quiet pause before morning activities.",
            "source_context": {
                "kind": "persons_voice",
                "category": "daily_routines",
                "source_kind": "direct_expression",
                "communication_method": "gesture_or_sign",
                "support_used": "The caregiver offered the person's usual picture choices.",
            },
            "epistemic_state": "reported",
        },
    )
    assert response.status_code == 201, response.text
    db = TestingSessionLocal()
    try:
        saved = db.query(CareAssertion).filter_by(
            person_id=person_id,
            field="persons_voice.daily_routines",
        ).one()
        assert saved.source_context["category"] == "daily_routines"
        assert saved.source_context["communication_method"] == "gesture_or_sign"
        assert saved.source_context["support_used"] == "The caregiver offered the person's usual picture choices."
    finally:
        db.close()



def test_person_voice_correction_cannot_cross_care_record_boundaries():
    client = TestClient(app)
    owner_session, owner_headers = _create_session(client, "Person Voice owner")
    foreign_session, _ = _create_session(client, "Person Voice foreign")
    foreign_entry_id = _seed_voice_entry(foreign_session)

    response = client.post(
        f"/api/v1/care-continuity/person-voice/{foreign_entry_id}/corrections",
        headers=owner_headers,
        json=_correction_payload(),
    )
    assert response.status_code == 404, response.text

    db = TestingSessionLocal()
    try:
        foreign_entry = db.query(CareAssertion).filter_by(id=foreign_entry_id).one()
        assert foreign_entry.person_id == foreign_session["person"]["id"]
        assert foreign_entry.assertion_status == "reported"
        assert db.query(CareAssertion).filter_by(
            person_id=owner_session["person"]["id"],
            field="persons_voice.personal_preferences",
        ).count() == 0
    finally:
        db.close()



def test_person_voice_caregiver_interpretation_cannot_be_recorded_as_certain():
    client = TestClient(app)
    session, headers = _create_session(client, "Person Voice interpretation certainty recipient")
    person_id = session["person"]["id"]
    response = client.post(
        "/api/v1/care-continuity/assertions",
        headers=headers,
        json={
            "subject_type": "person",
            "subject_id": person_id,
            "field": "persons_voice.expressed_wishes",
            "assertion_kind": "current_state",
            "asserted_value": "She may prefer to stay at home.",
            "source_label": "Person's Voice",
            "source_text": "She may prefer to stay at home.",
            "source_context": {
                "kind": "persons_voice",
                "category": "expressed_wishes",
                "source_kind": "caregiver_interpretation",
            },
            "epistemic_state": "reported",
        },
    )
    assert response.status_code == 422, response.text
    assert "must remain uncertain" in response.text



def test_idempotent_correction_replay_rejects_replacement_that_is_no_longer_active():
    client = TestClient(app)
    session, headers = _create_session(client, "Person Voice withdrawn replay recipient")
    original_id = _seed_voice_entry(session)
    first = client.post(
        f"/api/v1/person-voice/{original_id}/corrections",
        headers=headers,
        json=_correction_payload(),
    )
    assert first.status_code == 201, first.text
    replacement_id = first.json()["replacement_assertion"]["id"]

    db = TestingSessionLocal()
    try:
        replacement = db.query(CareAssertion).filter(
            CareAssertion.id == replacement_id,
            CareAssertion.person_id == session["person"]["id"],
        ).one()
        replacement.assertion_status = "withdrawn"
        db.commit()
    finally:
        db.close()

    replay = client.post(
        f"/api/v1/person-voice/{original_id}/corrections",
        headers=headers,
        json=_correction_payload(),
    )
    assert replay.status_code == 409, replay.text
    assert "already been corrected" in replay.text

    db = TestingSessionLocal()
    try:
        replacements = db.query(CareAssertion).filter(
            CareAssertion.person_id == session["person"]["id"],
            CareAssertion.field == "persons_voice.personal_preferences",
        ).all()
        assert len([row for row in replacements if row.id == replacement_id]) == 1
    finally:
        db.close()
