"""PostgreSQL-only Person's Voice correction, provenance and isolation integration tests."""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import MetaData, Table, select

from app.core.database import SessionLocal
from app.main import app
from app.models.care_continuity import CareAssertion
import app.api.person_voice as person_voice_module


pytestmark = pytest.mark.skipif(
    SessionLocal.kw["bind"].dialect.name != "postgresql",
    reason="Requires the PostgreSQL migration integration database",
)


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
    db = SessionLocal()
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
            review_after_days=90,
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
        "communication_certainty": "clear",
        "support_used": "Picture choices and extra time.",
        "event_time_text": "2026-12-05",
        "review_after_days": 90,
        "correction_reason": "The earlier preference was recorded incorrectly.",
        "expected_assertion_status": "reported",
        "expected_asserted_value": "She prefers breakfast before getting dressed.",
    }


def _revision_table(db):
    return Table("care_assertion_revisions", MetaData(), autoload_with=db.connection())


def test_postgres_person_voice_correction_is_atomic_versioned_and_idempotent():
    client = TestClient(app)
    session, headers = _create_session(client, "PostgreSQL Person Voice correction recipient")
    old_id = _seed_voice_entry(session)

    response = client.post(
        f"/api/v1/person-voice/{old_id}/corrections",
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
    assert replacement["review_after_days"] == 90
    assert replacement["source_context"]["supersedes_assertion_id"] == old_id
    assert replacement["source_context"]["communication_method"] == "supported_communication"
    assert replacement["source_context"]["communication_certainty"] == "clear"
    assert replacement["source_context"]["support_used"] == "Picture choices and extra time."

    db = SessionLocal()
    try:
        old = db.query(CareAssertion).filter_by(id=old_id).one()
        assert old.assertion_status == "superseded"
        assert old.updated_by_caregiver_id == session["caregiver"]["id"]
        assert db.query(CareAssertion).filter_by(
            person_id=session["person"]["id"],
            assertion_status="reported",
            field="persons_voice.personal_preferences",
        ).count() == 1
        revisions_table = _revision_table(db)
        revisions = db.execute(
            select(revisions_table).where(revisions_table.c.assertion_id == old_id)
        ).mappings().all()
        assert len(revisions) == 1
        assert revisions[0]["previous_payload"]["assertion_status"] == "reported"
        assert revisions[0]["current_payload"]["assertion_status"] == "superseded"
        replacement_revisions = db.execute(
            select(revisions_table).where(revisions_table.c.assertion_id == replacement["id"])
        ).mappings().all()
        assert len(replacement_revisions) == 1
        assert replacement_revisions[0]["previous_payload"] is None
        assert replacement_revisions[0]["current_payload"]["asserted_value"] == replacement["asserted_value"]
    finally:
        db.close()

    replay = client.post(
        f"/api/v1/person-voice/{old_id}/corrections",
        headers=headers,
        json=_correction_payload(),
    )
    assert replay.status_code == 201, replay.text
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["replacement_assertion"]["id"] == replacement["id"]

    db = SessionLocal()
    try:
        assert db.query(CareAssertion).filter_by(
            person_id=session["person"]["id"],
            field="persons_voice.personal_preferences",
        ).count() == 2
    finally:
        db.close()


def test_postgres_person_voice_correction_rejects_stale_displayed_content():
    client = TestClient(app)
    session, headers = _create_session(client, "PostgreSQL Person Voice stale correction recipient")
    old_id = _seed_voice_entry(session)
    payload = _correction_payload()
    payload["expected_asserted_value"] = "A stale value from an earlier screen."

    response = client.post(
        f"/api/v1/person-voice/{old_id}/corrections",
        headers=headers,
        json=payload,
    )
    assert response.status_code == 409, response.text

    db = SessionLocal()
    try:
        old = db.query(CareAssertion).filter_by(id=old_id).one()
        assert old.assertion_status == "reported"
        assert db.query(CareAssertion).filter_by(
            person_id=session["person"]["id"],
            field="persons_voice.personal_preferences",
        ).count() == 1
    finally:
        db.close()


def test_postgres_person_voice_correction_rolls_back_all_writes_when_reconciliation_fails(monkeypatch):
    client = TestClient(app)
    session, headers = _create_session(client, "PostgreSQL Person Voice rollback recipient")
    old_id = _seed_voice_entry(session)

    def fail_reconciliation(*args, **kwargs):
        raise RuntimeError("synthetic reconciliation failure")

    monkeypatch.setattr(
        person_voice_module,
        "execute_care_continuity_reconciliation",
        fail_reconciliation,
    )
    response = client.post(
        f"/api/v1/person-voice/{old_id}/corrections",
        headers=headers,
        json=_correction_payload(),
    )
    assert response.status_code == 503, response.text

    db = SessionLocal()
    try:
        old = db.query(CareAssertion).filter_by(id=old_id).one()
        assert old.assertion_status == "reported"
        assert db.query(CareAssertion).filter_by(
            person_id=session["person"]["id"],
            field="persons_voice.personal_preferences",
        ).count() == 1
        revisions_table = _revision_table(db)
        revisions = db.execute(
            select(revisions_table).where(revisions_table.c.assertion_id == old_id)
        ).mappings().all()
        assert revisions == []
    finally:
        db.close()


def test_postgres_person_voice_correction_cannot_cross_care_record_boundaries():
    client = TestClient(app)
    owner_session, owner_headers = _create_session(client, "PostgreSQL Person Voice owner")
    foreign_session, _ = _create_session(client, "PostgreSQL Person Voice foreign")
    foreign_entry_id = _seed_voice_entry(foreign_session)

    response = client.post(
        f"/api/v1/person-voice/{foreign_entry_id}/corrections",
        headers=owner_headers,
        json=_correction_payload(),
    )
    assert response.status_code == 404, response.text

    db = SessionLocal()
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


def test_postgres_person_voice_rejects_forged_supersession_and_certain_interpretation():
    client = TestClient(app)
    session, headers = _create_session(client, "PostgreSQL Person Voice validation recipient")
    person_id = session["person"]["id"]

    forged = client.post(
        "/api/v1/care-continuity/assertions",
        headers=headers,
        json={
            "subject_type": "person",
            "subject_id": person_id,
            "field": "persons_voice.personal_preferences",
            "assertion_kind": "current_state",
            "asserted_value": "A forged replacement.",
            "source_label": "Person's Voice",
            "source_text": "A forged replacement.",
            "source_context": {
                "kind": "persons_voice",
                "category": "personal_preferences",
                "source_kind": "direct_expression",
                "supersedes_assertion_id": str(uuid.uuid4()),
            },
            "epistemic_state": "reported",
        },
    )
    assert forged.status_code == 422, forged.text

    certain_interpretation = client.post(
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
    assert certain_interpretation.status_code == 422, certain_interpretation.text


def test_postgres_person_voice_accepts_daily_routines_and_supported_communication():
    client = TestClient(app)
    session, headers = _create_session(client, "PostgreSQL Person Voice category recipient")
    person_id = session["person"]["id"]
    value = "I prefer a quiet pause before morning activities."
    response = client.post(
        "/api/v1/care-continuity/assertions",
        headers=headers,
        json={
            "subject_type": "person",
            "subject_id": person_id,
            "field": "persons_voice.daily_routines",
            "assertion_kind": "current_state",
            "review_after_days": 90,
            "asserted_value": value,
            "source_label": "Person's Voice",
            "source_text": value,
            "source_context": {
                "kind": "persons_voice",
                "category": "daily_routines",
                "source_kind": "direct_expression",
                "communication_method": "gesture_or_sign",
                "communication_certainty": "uncertain",
                "support_used": "A familiar sign and extra response time.",
            },
            "epistemic_state": "reported",
        },
    )
    assert response.status_code == 201, response.text

    db = SessionLocal()
    try:
        entry = db.query(CareAssertion).filter_by(
            person_id=person_id,
            field="persons_voice.daily_routines",
            asserted_value=value,
        ).one()
        assert entry.source_context["communication_method"] == "gesture_or_sign"
        assert entry.source_context["support_used"] == "A familiar sign and extra response time."
        assert entry.epistemic_state == "reported"
    finally:
        db.close()


def test_postgres_idempotent_correction_replay_rejects_replacement_that_is_no_longer_active():
    client = TestClient(app)
    session, headers = _create_session(client, "PostgreSQL Person Voice withdrawn replay recipient")
    original_id = _seed_voice_entry(session)
    first = client.post(
        f"/api/v1/person-voice/{original_id}/corrections",
        headers=headers,
        json=_correction_payload(),
    )
    assert first.status_code == 201, first.text
    replacement_id = first.json()["replacement_assertion"]["id"]

    db = SessionLocal()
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

    db = SessionLocal()
    try:
        replacements = db.query(CareAssertion).filter(
            CareAssertion.person_id == session["person"]["id"],
            CareAssertion.field == "persons_voice.personal_preferences",
        ).all()
        assert len([row for row in replacements if row.id == replacement_id]) == 1
    finally:
        db.close()



def test_postgres_person_voice_accepts_identity_and_individuality_domain():
    client = TestClient(app)
    session, headers = _create_session(client, "PostgreSQL Person Voice identity recipient")
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    value = "I want people to know I have always loved tending my garden."
    response = client.post(
        "/api/v1/care-continuity/assertions",
        headers=headers,
        json={
            "subject_type": "person",
            "subject_id": person_id,
            "field": "persons_voice.identity_individuality",
            "assertion_kind": "current_state",
            "review_after_days": 365,
            "asserted_value": value,
            "source_label": "Person's Voice",
            "source_text": value,
            "source_context": {
                "kind": "persons_voice",
                "category": "identity_individuality",
                "source_kind": "direct_expression",
                "communication_method": "spoken",
            },
            "epistemic_state": "reported",
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["field"] == "persons_voice.identity_individuality"
    assert body["source_context"]["category"] == "identity_individuality"
    assert body["source_context"]["source_kind"] == "direct_expression"
    assert body["review_after_days"] == 365

    db = SessionLocal()
    try:
        persisted = db.query(CareAssertion).filter_by(
            id=body["id"], person_id=person_id, subject_id=person_id,
        ).one()
        assert persisted.asserted_value == value
        assert persisted.created_by_caregiver_id == caregiver_id
        assert persisted.source_context["category"] == "identity_individuality"
    finally:
        db.close()



def test_postgres_historical_person_voice_entry_requires_and_preserves_original_time():
    client = TestClient(app)
    session, headers = _create_session(client, "Historical Person Voice entry")
    person_id = session["person"]["id"]
    payload = {
        "subject_type": "person",
        "subject_id": person_id,
        "field": "persons_voice.personal_preferences",
        "assertion_kind": "current_state",
        "review_after_days": 365,
        "asserted_value": "I always preferred to have breakfast before getting dressed.",
        "source_label": "Person's historical statement",
        "source_text": "The person said this during a conversation in 2022.",
        "source_context": {
            "kind": "persons_voice",
            "category": "personal_preferences",
            "source_kind": "historical_person_statement",
            "contributor_label": "Daughter recalling a prior conversation",
            "communication_method": "spoken",
        },
        "event_time_text": "A conversation in 2022",
        "epistemic_state": "reported",
    }
    missing_time = client.post(
        "/api/v1/care-continuity/assertions",
        headers=headers,
        json={**payload, "event_time_text": None},
    )
    assert missing_time.status_code == 422, missing_time.text
    missing_review_window = client.post(
        "/api/v1/care-continuity/assertions",
        headers=headers,
        json={**payload, "review_after_days": None},
    )
    assert missing_review_window.status_code == 422, missing_review_window.text

    response = client.post(
        "/api/v1/care-continuity/assertions",
        headers=headers,
        json=payload,
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["event_time_text"] == "A conversation in 2022"
    assert body["review_after_days"] == 365
    assert body["source_context"]["source_kind"] == "historical_person_statement"
    assert body["epistemic_state"] == "reported"


def test_postgres_generic_person_voice_capture_requires_nonverbal_certainty():
    client = TestClient(app)
    session, headers = _create_session(client, "Person Voice nonverbal certainty")
    person_id = session["person"]["id"]
    payload = {
        "subject_type": "person",
        "subject_id": person_id,
        "field": "persons_voice.communication",
        "assertion_kind": "current_state",
        "review_after_days": 90,
        "asserted_value": "The person looked toward the picture board and then away.",
        "source_label": "Person's Voice",
        "source_text": "Caregiver observed the person's gaze toward the picture board.",
        "source_context": {
            "kind": "persons_voice",
            "category": "communication",
            "source_kind": "direct_expression",
            "communication_method": "observable_expression",
            "communication_certainty": "uncertain",
        },
        "epistemic_state": "reported",
    }
    missing_certainty = client.post(
        "/api/v1/care-continuity/assertions",
        headers=headers,
        json=payload,
    )
    assert missing_certainty.status_code == 422, missing_certainty.text

    response = client.post(
        "/api/v1/care-continuity/assertions",
        headers=headers,
        json={
            **payload,
            "source_context": {
                **payload["source_context"],
                "communication_certainty": "uncertain",
            },
        },
    )
    assert response.status_code == 201, response.text
    assert response.json()["source_context"]["communication_certainty"] == "uncertain"
    assert response.json()["review_after_days"] == 90


def test_postgres_person_voice_decision_participation_is_structured_and_never_infers_assent():
    client = TestClient(app)
    session, headers = _create_session(client, "Person Voice decision participation")
    response = client.post(
        "/api/v1/care-continuity/person-voice/decisions",
        headers=headers,
        json={
            "decision_under_consideration": "Whether to change the morning routine",
            "decision_context": "The person was offered time and picture choices.",
            "request_key": "person-voice-decision-001",
            "source_kind": "direct_expression",
            "contributor_label": "Family caregiver",
            "participation": "shared_preference",
            "person_expression": "I would rather get dressed after breakfast.",
            "communication_method": "supported_communication",
            "communication_certainty": "clear",
            "support_provided": "Picture choices and extra time.",
            "outcome": "deferred",
            "relationship_to_wishes": "not_assessed",
            "rationale": "The family wanted to discuss the options further.",
            "unresolved_questions": "Whether this preference remains consistent across the week.",
            "event_time_text": "2026-12-06",
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assertion = body["assertion"]
    context = assertion["source_context"]
    assert assertion["field"] == "persons_voice.decision_participation"
    assert assertion["assertion_status"] == "reported"
    assert assertion["epistemic_state"] == "reported"
    assert context["record_kind"] == "care_decision_participation"
    assert context["participation"] == "shared_preference"
    assert context["person_expression"] == "I would rather get dressed after breakfast."
    assert context["communication_method"] == "supported_communication"
    assert context["communication_certainty"] == "clear"
    assert context["support_provided"] == "Picture choices and extra time."
    assert context["outcome"] == "deferred"
    assert context["assent_inferred"] is False
    assert "does not prove consent" in body["interpretation_limit"]
    assert body["idempotent_replay"] is False

    replay = client.post(
        "/api/v1/care-continuity/person-voice/decisions",
        headers=headers,
        json={
            "decision_under_consideration": "Whether to change the morning routine",
            "decision_context": "The person was offered time and picture choices.",
            "source_kind": "direct_expression",
            "contributor_label": "Family caregiver",
            "participation": "shared_preference",
            "person_expression": "I would rather get dressed after breakfast.",
            "communication_method": "supported_communication",
            "support_provided": "Picture choices and extra time.",
            "outcome": "deferred",
            "relationship_to_wishes": "not_assessed",
            "rationale": "The family wanted to discuss the options further.",
            "unresolved_questions": "Whether this preference remains consistent across the week.",
            "event_time_text": "2026-12-06",
            "request_key": "person-voice-decision-001",
        },
    )
    assert replay.status_code == 201, replay.text
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["assertion"]["id"] == assertion["id"]

    conflicting_replay = client.post(
        "/api/v1/care-continuity/person-voice/decisions",
        headers=headers,
        json={
            "decision_under_consideration": "A different decision",
            "source_kind": "caregiver_observation",
            "participation": "unable_to_determine",
            "outcome": "not_recorded",
            "request_key": "person-voice-decision-001",
        },
    )
    assert conflicting_replay.status_code == 409, conflicting_replay.text

    db = SessionLocal()
    try:
        stored = db.query(CareAssertion).filter_by(id=assertion["id"]).one()
        assert stored.person_id == session["person"]["id"]
        assert stored.created_by_caregiver_id == session["caregiver"]["id"]
        assert stored.source_context["decision_record_version"] == "person-voice-decision.v1"
    finally:
        db.close()


def test_postgres_person_voice_historical_statement_preserves_original_time_and_attribution():
    client = TestClient(app)
    _session, headers = _create_session(client, "Person Voice historical statement")
    response = client.post(
        "/api/v1/care-continuity/person-voice/decisions",
        headers=headers,
        json={
            "decision_under_consideration": "Whether the morning routine should change",
            "decision_context": "The person had previously expressed a preference for the established routine.",
            "source_kind": "historical_person_statement",
            "contributor_label": "Family caregiver recalling a prior conversation",
            "participation": "shared_preference",
            "person_expression": "I have always preferred getting dressed after breakfast.",
            "communication_method": "spoken",
            "outcome": "deferred",
            "relationship_to_wishes": "not_assessed",
            "event_time_text": "A conversation in spring 2024",
        },
    )
    assert response.status_code == 201, response.text
    context = response.json()["assertion"]["source_context"]
    assert context["source_kind"] == "historical_person_statement"
    assert context["person_expression"] == "I have always preferred getting dressed after breakfast."
    assert response.json()["assertion"]["event_time_text"] == "A conversation in spring 2024"


def test_postgres_ai_person_voice_interpretation_is_inferred_and_review_required():
    client = TestClient(app)
    _session, headers = _create_session(client, "Person Voice AI interpretation")
    response = client.post(
        "/api/v1/care-continuity/person-voice/decisions",
        headers=headers,
        json={
            "decision_under_consideration": "Whether the morning routine should change",
            "decision_context": "The available records do not establish the person's own view.",
            "source_kind": "ai_interpretation",
            "contributor_label": "SolenOS AI interpretation",
            "participation": "unable_to_determine",
            "outcome": "not_recorded",
            "relationship_to_wishes": "not_assessed",
            "rationale": "This is an unconfirmed interpretation requiring caregiver review.",
        },
    )
    assert response.status_code == 201, response.text
    assertion = response.json()["assertion"]
    assert assertion["assertion_status"] == "review_required"
    assert assertion["epistemic_state"] == "inferred"
    assert assertion["source_context"]["source_kind"] == "ai_interpretation"
    assert assertion["source_context"]["person_expression"] is None
    assert assertion["source_context"]["assent_inferred"] is False

    accepted = client.patch(
        f"/api/v1/care-continuity/assertions/{assertion['id']}/status",
        headers=headers,
        json={
            "person_id": _session["person"]["id"],
            "assertion_status": "accepted",
            "expected_assertion_status": "review_required",
            "expected_asserted_value": assertion["asserted_value"],
            "review_after_days": 90,
        },
    )
    assert accepted.status_code == 422, accepted.text
    withdrawn = client.patch(
        f"/api/v1/care-continuity/assertions/{assertion['id']}/status",
        headers=headers,
        json={
            "person_id": _session["person"]["id"],
            "assertion_status": "withdrawn",
            "expected_assertion_status": "review_required",
            "expected_asserted_value": assertion["asserted_value"],
            "reason": "This AI interpretation is not supported by the person's own words.",
        },
    )
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["assertion_status"] == "withdrawn"


def test_postgres_person_voice_observable_expression_requires_explicit_certainty():
    client = TestClient(app)
    _session, headers = _create_session(client, "Person Voice observable communication")
    payload = {
        "decision_under_consideration": "Whether to change the morning routine",
        "source_kind": "direct_expression",
        "participation": "unable_to_determine",
        "communication_method": "observable_expression",
        "outcome": "not_recorded",
        "relationship_to_wishes": "not_assessed",
    }
    missing_certainty = client.post(
        "/api/v1/care-continuity/person-voice/decisions",
        headers=headers,
        json=payload,
    )
    assert missing_certainty.status_code == 422, missing_certainty.text

    response = client.post(
        "/api/v1/care-continuity/person-voice/decisions",
        headers=headers,
        json={**payload, "communication_certainty": "uncertain"},
    )
    assert response.status_code == 201, response.text
    context = response.json()["assertion"]["source_context"]
    assert context["communication_method"] == "observable_expression"
    assert context["communication_certainty"] == "uncertain"
    assert context["person_expression"] is None


def test_postgres_person_voice_decision_rejects_assent_inference_from_no_response():
    client = TestClient(app)
    _session, headers = _create_session(client, "Person Voice no response validation")
    response = client.post(
        "/api/v1/care-continuity/person-voice/decisions",
        headers=headers,
        json={
            "decision_under_consideration": "Whether to move the person's bedroom",
            "source_kind": "caregiver_observation",
            "participation": "no_response",
            "person_expression": "Yes, that is fine.",
            "outcome": "decided",
            "relationship_to_wishes": "consistent",
        },
    )
    assert response.status_code == 422, response.text



def test_postgres_person_voice_decision_correction_preserves_decision_context_and_history():
    client = TestClient(app)
    session, headers = _create_session(client, "Person Voice decision correction")
    created = client.post(
        "/api/v1/care-continuity/person-voice/decisions",
        headers=headers,
        json={
            "decision_under_consideration": "Whether to change the morning routine",
            "decision_context": "A family discussion was held.",
            "source_kind": "caregiver_observation",
            "participation": "unable_to_determine",
            "outcome": "deferred",
            "relationship_to_wishes": "unknown",
        },
    )
    assert created.status_code == 201, created.text
    original = created.json()["assertion"]

    corrected = client.post(
        f"/api/v1/care-continuity/person-voice/{original['id']}/corrections",
        headers=headers,
        json={
            "asserted_value": "Decision considered: whether to change the morning routine. Participation: shared preference. Outcome: deferred.",
            "category": "decision_participation",
            "source_kind": "direct_expression",
            "contributor_label": "Family caregiver",
            "communication_method": "supported_communication",
            "support_used": "Picture choices and extra time.",
            "event_time_text": "2026-12-06",
            "correction_reason": "The first entry missed the person's expressed preference.",
            "expected_assertion_status": "reported",
            "expected_asserted_value": original["asserted_value"],
            "decision_under_consideration": "Whether to change the morning routine",
            "decision_context": "The person was offered picture choices.",
            "participation": "shared_preference",
            "person_expression": "I prefer the current routine.",
            "outcome": "deferred",
            "relationship_to_wishes": "not_assessed",
            "rationale": "The family agreed to revisit the question.",
            "unresolved_questions": "Whether the preference changes at other times.",
        },
    )
    assert corrected.status_code == 201, corrected.text
    body = corrected.json()
    assert body["superseded_assertion"]["assertion_status"] == "superseded"
    replacement = body["replacement_assertion"]
    assert replacement["source_context"]["record_kind"] == "care_decision_participation"
    assert replacement["assertion_kind"] == "event"
    assert replacement["source_context"]["person_expression"] == "I prefer the current routine."
    assert replacement["source_context"]["participation"] == "shared_preference"
    assert replacement["source_context"]["assent_inferred"] is False

    db = SessionLocal()
    try:
        old = db.query(CareAssertion).filter_by(id=original["id"]).one()
        new = db.query(CareAssertion).filter_by(id=replacement["id"]).one()
        assert old.assertion_status == "superseded"
        assert new.source_context["decision_under_consideration"] == "Whether to change the morning routine"
    finally:
        db.close()



def test_postgres_person_voice_review_window_requires_fresh_state_and_does_not_verify_source():
    client = TestClient(app)
    session, headers = _create_session(client, "Person Voice review window")
    assertion_id = _seed_voice_entry(session)
    db = SessionLocal()
    try:
        original = db.query(CareAssertion).filter_by(id=assertion_id).one()
        original_recorded_at = original.recorded_at
        original_event_time_text = original.event_time_text
        original_asserted_value = original.asserted_value
    finally:
        db.close()

    unreviewed_freshness = client.get(
        f"/api/v1/care-continuity/freshness/{session['person']['id']}",
        headers=headers,
    )
    assert unreviewed_freshness.status_code == 200, unreviewed_freshness.text
    unreviewed_item = next(item for item in unreviewed_freshness.json() if item["assertion_id"] == assertion_id)
    assert unreviewed_item["status"] == "not_reviewed"
    assert unreviewed_item["reviewed_at"] is None

    stale = client.patch(
        f"/api/v1/care-continuity/assertions/{assertion_id}/status",
        headers=headers,
        json={
            "assertion_status": "accepted",
            "expected_assertion_status": "accepted",
            "review_after_days": 90,
            "force_review": True,
        },
    )
    assert stale.status_code == 409, stale.text

    stale_content = client.patch(
        f"/api/v1/care-continuity/assertions/{assertion_id}/status",
        headers=headers,
        json={
            "assertion_status": "accepted",
            "expected_assertion_status": "reported",
            "expected_asserted_value": "A different value shown on a stale screen.",
            "expected_review_after_days": None,
            "review_after_days": 90,
            "force_review": True,
        },
    )
    assert stale_content.status_code == 409, stale_content.text

    stale_interval = client.patch(
        f"/api/v1/care-continuity/assertions/{assertion_id}/status",
        headers=headers,
        json={
            "assertion_status": "accepted",
            "expected_assertion_status": "reported",
            "expected_asserted_value": original_asserted_value,
            "expected_review_after_days": 30,
            "review_after_days": 90,
            "force_review": True,
        },
    )
    assert stale_interval.status_code == 409, stale_interval.text

    reviewed = client.patch(
        f"/api/v1/care-continuity/assertions/{assertion_id}/status",
        headers=headers,
        json={
            "assertion_status": "accepted",
            "expected_assertion_status": "reported",
            "review_after_days": 90,
            "force_review": True,
        },
    )
    assert reviewed.status_code == 200, reviewed.text
    body = reviewed.json()
    assert body["assertion_status"] == "accepted"
    assert body["epistemic_state"] == "reported"
    assert body["review_after_days"] == 90

    freshness = client.get(
        f"/api/v1/care-continuity/freshness/{session['person']['id']}",
        headers=headers,
    )
    assert freshness.status_code == 200, freshness.text
    freshness_item = next(item for item in freshness.json() if item["assertion_id"] == assertion_id)
    assert freshness_item["status"] == "within_review_window"
    assert freshness_item["reviewed_at"] is not None
    assert freshness_item["review_after_days"] == 90

    db = SessionLocal()
    try:
        stored = db.query(CareAssertion).filter_by(id=assertion_id).one()
        assert stored.assertion_status == "accepted"
        assert stored.epistemic_state == "reported"
        assert stored.review_after_days == 90
        assert stored.recorded_at == original_recorded_at
        assert stored.event_time_text == original_event_time_text == "2026-12-04"
    finally:
        db.close()


def test_postgres_person_voice_rejected_assertion_cannot_be_accepted():
    client = TestClient(app)
    session, headers = _create_session(client, "Person Voice rejected review")
    assertion_id = _seed_voice_entry(session)
    db = SessionLocal()
    try:
        stored = db.query(CareAssertion).filter_by(id=assertion_id).one()
        stored.assertion_status = "rejected"
        db.commit()
    finally:
        db.close()

    response = client.patch(
        f"/api/v1/care-continuity/assertions/{assertion_id}/status",
        headers=headers,
        json={
            "assertion_status": "accepted",
            "expected_assertion_status": "rejected",
            "review_after_days": 30,
            "force_review": True,
        },
    )
    assert response.status_code == 409, response.text



def test_postgres_person_voice_can_preserve_professional_documentation_without_attributing_it_to_the_person():
    client = TestClient(app)
    session, headers = _create_session(client, "Person Voice professional documentation")
    response = client.post(
        "/api/v1/care-continuity/person-voice/decisions",
        headers=headers,
        json={
            "decision_under_consideration": "Whether the morning routine should change",
            "decision_context": "A professional assessment described the person's communication support needs.",
            "source_kind": "professional_documented_assessment",
            "contributor_label": "Occupational therapist report",
            "participation": "unable_to_determine",
            "outcome": "not_recorded",
            "relationship_to_wishes": "not_assessed",
            "rationale": "The document did not record the person's own view on this decision.",
        },
    )
    assert response.status_code == 201, response.text
    context = response.json()["assertion"]["source_context"]
    assert context["source_kind"] == "professional_documented_assessment"
    assert context["person_expression"] is None
    assert context["communication_method"] is None
    assert context["assent_inferred"] is False


def test_decision_correction_replay_compares_all_person_participation_fields():
    from types import SimpleNamespace
    from app.api.person_voice import PersonVoiceCorrection, _same_correction

    payload_data = _correction_payload()
    payload_data.update({
        "category": "decision_participation",
        "asserted_value": "Decision considered: whether to change the morning routine.",
        "decision_under_consideration": "Whether to change the morning routine",
        "decision_context": "The person was offered two options.",
        "participation": "shared_preference",
        "person_expression": "I prefer the current routine.",
        "outcome": "deferred",
        "relationship_to_wishes": "not_assessed",
        "rationale": "The family agreed to revisit the question.",
        "unresolved_questions": "Whether this preference is consistent.",
        "support_used": "Picture choices and extra time.",
    })
    payload = PersonVoiceCorrection(**payload_data)
    context = {
        "supersedes_assertion_id": "prior-decision-assertion",
        "category": "decision_participation",
        "source_kind": payload.source_kind,
        "contributor_label": payload.contributor_label,
        "communication_method": payload.communication_method,
        "support_used": payload.support_used,
        "event_time_text": payload.event_time_text,
        "correction_reason": payload.correction_reason,
        "record_kind": "care_decision_participation",
        "decision_under_consideration": payload.decision_under_consideration,
        "decision_context": payload.decision_context,
        "participation": payload.participation,
        "person_expression": payload.person_expression,
        "support_provided": payload.support_used,
        "outcome": payload.outcome,
        "relationship_to_wishes": payload.relationship_to_wishes,
        "rationale": payload.rationale,
        "unresolved_questions": payload.unresolved_questions,
    }
    replacement = SimpleNamespace(
        assertion_status="reported",
        asserted_value=payload.asserted_value,
        event_time_text=payload.event_time_text,
        source_context=context,
    )
    assert _same_correction(replacement, payload, "prior-decision-assertion") is True

    changed_decision = payload.model_copy(update={
        "decision_under_consideration": "A different care decision",
    })
    assert _same_correction(replacement, changed_decision, "prior-decision-assertion") is False

    changed_expression = payload.model_copy(update={
        "person_expression": "I would rather do this later.",
    })
    assert _same_correction(replacement, changed_expression, "prior-decision-assertion") is False
