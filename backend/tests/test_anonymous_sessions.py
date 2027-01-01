import os
import uuid
import hashlib
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

import app.main as main_module
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app

pytestmark = pytest.mark.session_security

_test_database_url = os.environ.get("TEST_POSTGRES_URL")
if not _test_database_url or not _test_database_url.startswith(("postgresql://", "postgresql+")):
    raise RuntimeError("Anonymous-session integration tests require PostgreSQL via TEST_POSTGRES_URL.")
if make_url(_test_database_url).host not in {"localhost", "127.0.0.1", "::1"}:
    raise RuntimeError("Integration tests refuse non-local PostgreSQL hosts to prevent production database writes.")
TEST_SCHEMA = "anonymous_sessions_" + uuid.uuid4().hex[:12]
admin_engine = create_engine(_test_database_url, pool_pre_ping=True)
with admin_engine.begin() as connection:
    connection.exec_driver_sql(f'CREATE SCHEMA "{TEST_SCHEMA}"')
engine_options = {"connect_args": {"options": f"-csearch_path={TEST_SCHEMA},public"}}
engine = create_engine(_test_database_url, pool_pre_ping=True, **engine_options)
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
    engine.dispose()


def teardown_module():
    engine.dispose()
    with admin_engine.begin() as connection:
        connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{TEST_SCHEMA}" CASCADE')
    admin_engine.dispose()


def create_session(client, person_name):
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": person_name, "caregiver_name": "Anonymous caregiver"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["person"]["id"]
    assert body["caregiver"]["id"]
    assert body["caregiver"]["profile_id"]
    assert body["access_token"]
    return body


def test_anonymous_session_bootstrap_creates_scoped_record_without_email():
    client = TestClient(app)
    created = create_session(client, "Care recipient")
    assert created["token_type"] == "Bearer"
    assert created["expires_in_seconds"] == 90 * 24 * 60 * 60
    checked_at = datetime.now(timezone.utc)

    from app.models.care import Caregiver, Person
    from app.models.caregiver_intelligence import CaregiverProfile
    from app.models.anonymous_session import AnonymousSession
    import hashlib

    db = TestSessionLocal()
    try:
        caregiver = db.query(Caregiver).filter_by(id=created["caregiver"]["id"]).one()
        session = db.query(AnonymousSession).filter_by(
            token_hash=hashlib.sha256(created["access_token"].encode()).hexdigest()
        ).one()
        person = db.query(Person).filter_by(id=created["person"]["id"]).one()
        profile = db.query(CaregiverProfile).filter_by(id=created["caregiver"]["profile_id"]).one()
        assert profile.person_id == person.id
        assert profile.session_caregiver_id == caregiver.id
        assert profile.email is None
        assert profile.identity_match_confidence.value == "unknown"
        assert caregiver.email is None
        assert caregiver.person_id == person.id
        assert session.person_id == person.id
        assert session.caregiver_id == caregiver.id
        expiry = session.expires_at
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        assert checked_at + timedelta(days=89, hours=23) < expiry
        assert expiry < checked_at + timedelta(days=90, seconds=5)
        assert created["access_token"] not in session.token_hash
    finally:
        db.close()



def test_same_session_can_read_its_person_identity():
    client = TestClient(app)
    created = create_session(client, "Care recipient identity read")
    response = client.get(
        f"/api/v1/evidence/{created['person']['id']}",
        headers={"Authorization": f"Bearer {created['access_token']}"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["id"] == created["person"]["id"]
    assert response.json()["name"] == "Care recipient identity read"


def test_care_data_requires_server_issued_bearer_token():
    client = TestClient(app)
    created = create_session(client, "Care recipient")
    response = client.get(f"/api/v1/evidence/{created['person']['id']}")
    assert response.status_code == 401, response.text


def test_expired_anonymous_session_cannot_read_person_identity():
    from datetime import datetime, timedelta, timezone
    import hashlib
    from app.models.anonymous_session import AnonymousSession

    client = TestClient(app)
    created = create_session(client, "Expired caregiver session")
    db = TestSessionLocal()
    try:
        token_hash = hashlib.sha256(created["access_token"].encode()).hexdigest()
        row = db.query(AnonymousSession).filter_by(token_hash=token_hash).one()
        row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()
    finally:
        db.close()

    response = client.get(
        f"/api/v1/evidence/{created['person']['id']}",
        headers={"Authorization": f"Bearer {created['access_token']}"},
    )
    assert response.status_code == 401, response.text


def test_session_cannot_read_another_person_evidence():
    client = TestClient(app)
    first = create_session(client, "First person")
    second = create_session(client, "Second person")
    response = client.get(
        f"/api/v1/evidence/{first['person']['id']}",
        headers={"Authorization": f"Bearer {second['access_token']}"},
    )
    assert response.status_code == 403, response.text




def test_concurrent_session_refresh_rotates_exactly_once_on_postgres():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    created = create_session(TestClient(app), "Concurrent refresh recipient")
    old_token = created["access_token"]
    barrier = Barrier(2)

    def refresh_once():
        client = TestClient(app)
        barrier.wait(timeout=10)
        return client.post(
            "/api/v1/sessions/refresh",
            headers={"Authorization": f"Bearer {old_token}"},
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda _index: refresh_once(), range(2)))

    statuses = sorted(response.status_code for response in responses)
    assert statuses == [200, 401], [response.text for response in responses]

    successful = next(response for response in responses if response.status_code == 200)
    new_token = successful.json()["access_token"]
    assert new_token and new_token != old_token

    replay = TestClient(app).post(
        "/api/v1/sessions/refresh",
        headers={"Authorization": f"Bearer {old_token}"},
    )
    assert replay.status_code == 401, replay.text

    current = TestClient(app).get(
        "/api/v1/sessions/current",
        headers={"Authorization": f"Bearer {new_token}"},
    )
    assert current.status_code == 200, current.text
    assert current.json()["session_id"] == created["session_id"]

def test_session_cannot_write_daily_care_into_another_person_scope():
    client = TestClient(app)
    actor = create_session(client, "Authorised care recipient")
    foreign = create_session(client, "Foreign care recipient")

    response = client.post(
        "/api/v1/daily-care/entries",
        headers={"Authorization": f"Bearer {actor['access_token']}"},
        json={
            "person_id": foreign["person"]["id"],
            "caregiver_id": actor["caregiver"]["id"],
            "mood": "Calm",
        },
    )
    assert response.status_code == 403, response.text

    # The foreign owner can still read their own empty evidence collection;
    # the rejected cross-tenant write must not have created a care record.
    foreign_evidence = client.get(
        f"/api/v1/evidence/{foreign['person']['id']}",
        headers={"Authorization": f"Bearer {foreign['access_token']}"},
    )
    assert foreign_evidence.status_code == 200, foreign_evidence.text
    assert foreign_evidence.json() == []

def test_same_session_read_ignores_legacy_caregiver_query_but_keeps_person_scope():
    client = TestClient(app)
    created = create_session(client, "Care recipient")
    response = client.get(
        f"/api/v1/evidence/{created['person']['id']}?caregiver_id=legacy-client-local-key",
        headers={"Authorization": f"Bearer {created['access_token']}"},
    )
    assert response.status_code == 200, response.text
    assert response.json() == []



def test_session_cannot_upload_a_document_into_another_person_scope():
    client = TestClient(app)
    actor = create_session(client, "Document uploader")
    foreign = create_session(client, "Foreign document owner")

    response = client.post(
        "/api/v1/upload",
        headers={"Authorization": f"Bearer {actor['access_token']}"},
        data={
            "person_id": foreign["person"]["id"],
            "caregiver_id": actor["caregiver"]["id"],
            "evidence_type": "document",
        },
        files={
            "file": (
                "foreign-care-note.txt",
                b"Synthetic test document; must not be attached to another family.",
                "text/plain",
            )
        },
    )
    assert response.status_code == 403, response.text

    foreign_evidence = client.get(
        f"/api/v1/evidence/{foreign['person']['id']}",
        headers={"Authorization": f"Bearer {foreign['access_token']}"},
    )
    assert foreign_evidence.status_code == 200, foreign_evidence.text
    assert foreign_evidence.json() == []

def test_session_cannot_spoof_another_caregiver_attribution():
    client = TestClient(app)
    first = create_session(client, "First person")
    second = create_session(client, "Second person")
    response = client.post(
        "/api/v1/daily-care/entries",
        headers={"Authorization": f"Bearer {first['access_token']}"},
        json={
            "person_id": first["person"]["id"],
            "caregiver_id": second["caregiver"]["id"],
            "mood": "Calm",
        },
    )
    assert response.status_code == 403, response.text


def test_situation_capture_uses_server_bound_person_and_caregiver():
    client = TestClient(app)
    created = create_session(client, "Care recipient")
    response = client.post(
        "/api/situation",
        headers={"Authorization": f"Bearer {created['access_token']}"},
        json={
            "raw_input": "Caregiver-reported observation",
            "caregiver_id": "client-generated-not-an-identity",
            "care_session_id": "client-generated-session",
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["person_id"] == created["person"]["id"]
    assert result["care_key"] == "client-generated-not-an-identity"

    from app.models.care import CareEvent, Evidence
    db = TestSessionLocal()
    try:
        event = db.query(CareEvent).filter_by(id=result["care_event_id"]).one()
        evidence = db.query(Evidence).filter_by(id=result["evidence_id"]).one()
        assert event.person_id == created["person"]["id"]
        assert event.created_by_caregiver_id == created["caregiver"]["id"]
        assert evidence.uploaded_by_caregiver_id == created["caregiver"]["id"]
    finally:
        db.close()


def test_legacy_situation_capture_queues_analysis_after_saving_original_source():
    client = TestClient(app)
    created = create_session(client, "Queued situation capture")
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    original_note = "Mum was awake several times overnight and seemed tired this morning."

    response = client.post(
        "/api/situation",
        headers=headers,
        json={
            "raw_input": original_note,
            "caregiver_id": "client-care-key",
            "care_session_id": "queued-situation-capture",
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["qwen_extraction_status"] == "queued"
    assert payload["qwen_job_id"]
    assert payload["qwen_analysis_id"]
    assert payload["qwen_written_to_lcr"] is False
    assert payload["care_continuity_execution"]["stages"]["extraction"] == "queued"
    assert payload["care_continuity_execution"]["stages"]["reconciliation"] == "pending"

    from app.models.care import CareEvent, Evidence
    from app.models.capture_analysis import CaptureAnalysis
    from app.models.qwen_background_job import QwenBackgroundJob, QwenJobEvent

    db = TestSessionLocal()
    try:
        event = db.query(CareEvent).filter_by(id=payload["care_event_id"]).one()
        evidence = db.query(Evidence).filter_by(id=payload["evidence_id"]).one()
        analysis = db.query(CaptureAnalysis).filter_by(id=payload["qwen_analysis_id"]).one()
        job = db.query(QwenBackgroundJob).filter_by(id=payload["qwen_job_id"]).one()
        queued_event = db.query(QwenJobEvent).filter_by(job_id=job.id).one()

        assert event.person_id == created["person"]["id"]
        assert evidence.person_id == created["person"]["id"]
        assert evidence.source_text == original_note
        assert analysis.source_text == original_note
        assert analysis.extraction_status == "queued"
        assert job.status == "queued"
        assert job.workflow == "daily_capture_extraction"
        assert job.source_event_ids_json == f'["{event.id}"]'
        assert job.source_evidence_ids_json == f'["{evidence.id}"]'
        assert queued_event.event_type == "job_queued"
        assert queued_event.metadata_json["source_preserved"] is True
    finally:
        db.close()


def test_refresh_rotates_token_without_changing_record_scope():
    client = TestClient(app)
    created = create_session(client, "Care recipient")
    refreshed_response = client.post(
        "/api/v1/sessions/refresh",
        headers={"Authorization": f"Bearer {created['access_token']}"},
    )
    assert refreshed_response.status_code == 200, refreshed_response.text
    refreshed = refreshed_response.json()
    assert refreshed["person_id"] == created["person"]["id"]
    assert refreshed["caregiver_id"] == created["caregiver"]["id"]
    assert refreshed["expires_in_seconds"] == 90 * 24 * 60 * 60
    assert refreshed["access_token"] != created["access_token"]

    old_token_response = client.get(
        f"/api/v1/evidence/{created['person']['id']}",
        headers={"Authorization": f"Bearer {created['access_token']}"},
    )
    assert old_token_response.status_code == 401, old_token_response.text

    new_token_response = client.get(
        f"/api/v1/evidence/{created['person']['id']}",
        headers={"Authorization": f"Bearer {refreshed['access_token']}"},
    )
    assert new_token_response.status_code == 200, new_token_response.text

    from app.models.privacy_delivery import AuditLogEvent
    db = TestSessionLocal()
    try:
        actions = db.query(AuditLogEvent.action).filter(
            AuditLogEvent.target_type == "anonymous_session",
            AuditLogEvent.target_id == refreshed["session_id"],
        ).all()
        assert "anonymous_session.created" in {row[0] for row in actions}
        assert "anonymous_session.refreshed" in {row[0] for row in actions}
    finally:
        db.close()


def test_rotated_anonymous_token_cannot_be_replayed_for_another_refresh():
    client = TestClient(app)
    created = create_session(client, "Refresh replay recipient")
    headers = {"Authorization": f"Bearer {created['access_token']}"}

    first_refresh = client.post("/api/v1/sessions/refresh", headers=headers)
    assert first_refresh.status_code == 200, first_refresh.text
    rotated = first_refresh.json()

    replay = client.post("/api/v1/sessions/refresh", headers=headers)
    assert replay.status_code == 401, replay.text

    current_refresh = client.post(
        "/api/v1/sessions/refresh",
        headers={"Authorization": f"Bearer {rotated['access_token']}"},
    )
    assert current_refresh.status_code == 200, current_refresh.text
    assert current_refresh.json()["access_token"] != rotated["access_token"]



def test_concurrent_refresh_of_same_bearer_has_exactly_one_winner():
    """PostgreSQL row locking must serialize two refreshes of one capability."""
    created = create_session(TestClient(app), "Concurrent refresh recipient")
    original_token = created["access_token"]
    barrier = Barrier(2)

    def refresh_once():
        client = TestClient(app)
        barrier.wait(timeout=10)
        return client.post(
            "/api/v1/sessions/refresh",
            headers={"Authorization": f"Bearer {original_token}"},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _index: refresh_once(), range(2)))

    assert sorted(response.status_code for response in responses) == [200, 401], [
        (response.status_code, response.text) for response in responses
    ]
    winner = next(response for response in responses if response.status_code == 200)
    rotated_token = winner.json()["access_token"]
    assert rotated_token != original_token

    old_token = TestClient(app).get(
        f"/api/v1/evidence/{created['person']['id']}",
        headers={"Authorization": f"Bearer {original_token}"},
    )
    assert old_token.status_code == 401, old_token.text

    current_token = TestClient(app).get(
        f"/api/v1/evidence/{created['person']['id']}",
        headers={"Authorization": f"Bearer {rotated_token}"},
    )
    assert current_token.status_code == 200, current_token.text

    db = TestSessionLocal()
    try:
        from app.models.anonymous_session import AnonymousSession
        persisted = db.query(AnonymousSession).filter_by(
            id=created["session_id"]
        ).one()
        assert persisted.revoked_at is None
        assert persisted.token_hash == hashlib.sha256(
            rotated_token.encode("utf-8")
        ).hexdigest()
    finally:
        db.close()


def test_stale_token_cannot_revoke_a_rotated_session_after_middleware_authentication():
    from types import SimpleNamespace
    from fastapi import HTTPException
    import pytest
    from app.api.anonymous_sessions import revoke_anonymous_session
    from app.models.anonymous_session import AnonymousSession

    client = TestClient(app)
    created = create_session(client, "Revocation race recipient")
    refreshed = client.post(
        "/api/v1/sessions/refresh",
        headers={"Authorization": f"Bearer {created['access_token']}"},
    )
    assert refreshed.status_code == 200, refreshed.text
    current = refreshed.json()

    # Simulate a request that passed middleware using the old bearer and was
    # delayed until after another request rotated the session token.
    request = SimpleNamespace(
        state=SimpleNamespace(anonymous_session_id=current["session_id"]),
        headers={"authorization": f"Bearer {created['access_token']}"},
    )
    db = TestSessionLocal()
    try:
        with pytest.raises(HTTPException) as exc:
            revoke_anonymous_session(request, db)
        assert exc.value.status_code == 401
        session = db.query(AnonymousSession).filter_by(id=current["session_id"]).one()
        assert session.revoked_at is None
    finally:
        db.close()

    still_valid = client.get(
        f"/api/v1/evidence/{created['person']['id']}",
        headers={"Authorization": f"Bearer {current['access_token']}"},
    )
    assert still_valid.status_code == 200, still_valid.text


def test_session_revocation_is_audited_and_old_token_is_denied():
    client = TestClient(app)
    created = create_session(client, "Revocation recipient")
    revoked = client.post(
        "/api/v1/sessions/revoke",
        headers={"Authorization": f"Bearer {created['access_token']}"},
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["revoked"] is True
    assert revoked.json()["care_record_retained"] is True

    denied = client.get(
        f"/api/v1/evidence/{created['person']['id']}",
        headers={"Authorization": f"Bearer {created['access_token']}"},
    )
    assert denied.status_code == 401, denied.text

    from app.models.privacy_delivery import AuditLogEvent
    db = TestSessionLocal()
    try:
        event = db.query(AuditLogEvent).filter_by(
            action="anonymous_session.revoked",
            target_type="anonymous_session",
        ).one()
        assert event.actor_id == created["caregiver"]["id"]
        assert event.subject_id == created["person"]["id"]
        assert event.person_id == created["person"]["id"]
        assert event.outcome == "success"
        assert created["access_token"] not in str(event.record_metadata)
    finally:
        db.close()


def test_situation_hydration_returns_only_persisted_records_for_session_scope():
    client = TestClient(app)
    created = create_session(client, "Care recipient")
    token_headers = {"Authorization": f"Bearer {created['access_token']}"}

    write = client.post(
        "/api/situation",
        headers=token_headers,
        json={
            "raw_input": "Caregiver reports that breakfast was left mostly uneaten.",
            "caregiver_id": "client-durable-care-key",
            "care_session_id": "interaction-session",
        },
    )
    assert write.status_code == 200, write.text
    written = write.json()
    assert written["care_key"] == "client-durable-care-key"
    assert written["care_recipient_id"] == created["person"]["id"]
    assert written["has_context_root"] is True
    assert written["total_events"] == 1
    assert len(written["active_care_situation"]["observations"]) == 1
    assert written["active_care_situation"]["observations"][0]["raw_text"] == (
        "Caregiver reports that breakfast was left mostly uneaten."
    )
    assert written["analysis_status"] in {"complete", "partial"}

    read = client.get(
        "/api/situation?caregiver_id=client-durable-care-key&care_session_id=interaction-session&offer_return_invite=0",
        headers=token_headers,
    )
    assert read.status_code == 200, read.text
    data = read.json()
    assert data["care_recipient_id"] == created["person"]["id"]
    assert data["care_key"] == "client-durable-care-key"
    assert data["has_context_root"] is True
    assert data["total_events"] == 1
    assert len(data["active_care_situation"]["observations"]) == 1
    observation = data["active_care_situation"]["observations"][0]
    assert observation["raw_text"] == "Caregiver reports that breakfast was left mostly uneaten."
    assert observation["human_fact"] == observation["raw_text"]
    assert observation["event_ids"] == [write.json()["care_event_id"]]
    assert data["active_care_situation_turn"]["what_seems_happening"] is None


def test_situation_hydration_requires_session_and_ignores_spoofed_person_query():
    client = TestClient(app)
    first = create_session(client, "First person")
    second = create_session(client, "Second person")

    no_token = client.get("/api/situation")
    assert no_token.status_code == 401, no_token.text

    response = client.get(
        f"/api/situation?person_id={first['person']['id']}&caregiver_id={second['caregiver']['id']}",
        headers={"Authorization": f"Bearer {second['access_token']}"},
    )
    assert response.status_code == 403, response.text


def test_care_recipient_name_update_is_scoped_to_session():
    client = TestClient(app)
    first = create_session(client, "First person")
    second = create_session(client, "Second person")

    denied = client.patch(
        "/api/situation",
        headers={"Authorization": f"Bearer {first['access_token']}"},
        json={
            "person_id": second["person"]["id"],
            "caregiver_id": second["caregiver"]["id"],
            "display_name": "Not allowed",
        },
    )
    assert denied.status_code == 403, denied.text

    allowed = client.patch(
        "/api/situation",
        headers={"Authorization": f"Bearer {first['access_token']}"},
        json={
            "person_id": first["person"]["id"],
            "caregiver_id": first["caregiver"]["id"],
            "display_name": "Preferred label",
        },
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["care_recipient_display_name"] == "Preferred label"

    from app.models.care import Person
    db = TestSessionLocal()
    try:
        assert db.query(Person).filter_by(id=first["person"]["id"]).one().name == "Preferred label"
        assert db.query(Person).filter_by(id=second["person"]["id"]).one().name == "Second person"
    finally:
        db.close()


def test_done_for_now_pauses_interaction_without_resolving_or_deleting_care_reality():
    client = TestClient(app)
    created = create_session(client, "Pause verification recipient")
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    interaction_id = "interaction-pause-verification"

    write = client.post(
        "/api/situation",
        headers=headers,
        json={
            "raw_input": "Caregiver reports breakfast was mostly uneaten.",
            "caregiver_id": created["caregiver"]["id"],
            "care_session_id": interaction_id,
        },
    )
    assert write.status_code == 200, write.text

    before = client.get(
        f"/api/situation?caregiver_id={created['caregiver']['id']}&care_session_id={interaction_id}&offer_return_invite=0",
        headers=headers,
    )
    assert before.status_code == 200, before.text
    before_data = before.json()

    pause = client.post(
        "/api/situation",
        headers=headers,
        json={
            "action": "pause_active_care_situation",
            "caregiver_id": created["caregiver"]["id"],
            "care_session_id": interaction_id,
        },
    )
    assert pause.status_code == 200, pause.text
    pause_data = pause.json()
    assert pause_data["action"] == "pause_active_care_situation"
    assert pause_data["interaction_session_id"] == interaction_id
    assert pause_data["paused_at"]
    assert pause_data["care_reality_preserved"] is True

    after = client.get(
        f"/api/situation?caregiver_id={created['caregiver']['id']}&care_session_id={interaction_id}&offer_return_invite=0",
        headers=headers,
    )
    assert after.status_code == 200, after.text
    after_data = after.json()
    assert after_data["care_recipient_id"] == before_data["care_recipient_id"]
    assert after_data["total_events"] == before_data["total_events"] == 1
    assert after_data["active_care_situation"]["observations"] == before_data["active_care_situation"]["observations"]


def test_done_for_now_cannot_pause_another_session_scope():
    client = TestClient(app)
    first = create_session(client, "First pause recipient")
    second = create_session(client, "Second pause recipient")

    denied = client.post(
        "/api/situation",
        headers={"Authorization": f"Bearer {first['access_token']}"},
        json={
            "action": "pause_active_care_situation",
            "person_id": second["person"]["id"],
            "caregiver_id": second["caregiver"]["id"],
            "care_session_id": "interaction-spoofed-pause",
        },
    )
    assert denied.status_code == 403, denied.text


def _accept_required_privacy_terms(client, created, *, improvement=False):
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    response = client.post(
        "/api/v1/consent",
        headers=headers,
        json={
            "person_id": created["person"]["id"],
            "caregiver_id": created["caregiver"]["id"],
            "medical_disclaimer_acknowledged": True,
            "privacy_model_acknowledged": True,
            "multi_caregiver_acknowledged": True,
            "no_advertising_acknowledged": True,
            "data_improvement_consent": improvement,
            "accepted_terms_version": "2026-10",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["verified"] is True
    return headers


def test_optional_improvement_preference_can_be_toggled_without_required_acknowledgement():
    client = TestClient(app)
    created = create_session(client, "Independent improvement preference recipient")
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    url = "/api/v1/consent"

    initial = client.get(url, params={"person_id": created["person"]["id"]}, headers=headers)
    assert initial.status_code == 200, initial.text
    assert initial.json()["required"] is True
    assert initial.json()["verified"] is False

    for enabled in (True, False, True, False):
        saved = client.post(
            url,
            headers=headers,
            json={
                "person_id": created["person"]["id"],
                "caregiver_id": created["caregiver"]["id"],
                "action": "update_data_improvement",
                "data_improvement_consent": enabled,
            },
        )
        assert saved.status_code == 200, saved.text
        body = saved.json()
        assert body["profile"]["data_improvement_consent"] is enabled
        # The optional choice must not silently accept the required terms.
        assert body["verified"] is False
        assert body["required"] is True

        reread = client.get(
            url, params={"person_id": created["person"]["id"]}, headers=headers
        )
        assert reread.status_code == 200, reread.text
        assert reread.json()["profile"]["data_improvement_consent"] is enabled
        assert reread.json()["required"] is True


def test_consent_isolation_prevents_cross_caregiver_read_and_write():
    client = TestClient(app)
    first = create_session(client, "Consent isolation first recipient")
    second = create_session(client, "Consent isolation second recipient")
    first_headers = {"Authorization": f"Bearer {first['access_token']}"}
    second_headers = {"Authorization": f"Bearer {second['access_token']}"}

    # Caregiver one accepts terms for their own person/caregiver scope.
    accepted = _accept_required_privacy_terms(client, first, improvement=True)
    assert accepted == first_headers

    # A different caregiver cannot read the first caregiver's consent by
    # supplying the first person's ID, even with their own valid bearer token.
    cross_read = client.get(
        f"/api/v1/consent?person_id={first['person']['id']}",
        headers=second_headers,
    )
    assert cross_read.status_code == 403, cross_read.text

    # Nor can caregiver two submit a consent mutation attributed to caregiver one.
    cross_write = client.post(
        "/api/v1/consent",
        headers=second_headers,
        json={
            "person_id": first["person"]["id"],
            "caregiver_id": first["caregiver"]["id"],
            "action": "update_data_improvement",
            "data_improvement_consent": False,
        },
    )
    assert cross_write.status_code == 403, cross_write.text

    # The legitimate owner retains their acceptance and optional preference.
    owner_read = client.get("/api/v1/consent", headers=first_headers)
    assert owner_read.status_code == 200, owner_read.text
    assert owner_read.json()["verified"] is True
    assert owner_read.json()["profile"]["data_improvement_consent"] is True

    # Caregiver two remains unaccepted; no cross-scope mutation was created.
    other_read = client.get("/api/v1/consent", headers=second_headers)
    assert other_read.status_code == 200, other_read.text
    assert other_read.json()["verified"] is False
    assert other_read.json()["profile"]["data_improvement_consent"] is False


def test_required_privacy_and_optional_improvement_choice_persist_per_session():
    client = TestClient(app)
    created = create_session(client, "Consent persistence recipient")
    headers = {"Authorization": f"Bearer {created['access_token']}"}

    initial = client.get(
        f"/api/v1/consent?person_id={created['person']['id']}",
        headers=headers,
    )
    assert initial.status_code == 200, initial.text
    assert initial.json()["verified"] is False
    assert initial.json()["required"] is True

    _accept_required_privacy_terms(client, created, improvement=False)
    saved_off = client.get(
        f"/api/v1/consent?person_id={created['person']['id']}",
        headers=headers,
    )
    assert saved_off.status_code == 200, saved_off.text
    assert saved_off.json()["verified"] is True
    assert saved_off.json()["profile"]["data_improvement_consent"] is False

    opted_in = client.post(
        "/api/v1/consent",
        headers=headers,
        json={
            "person_id": created["person"]["id"],
            "caregiver_id": created["caregiver"]["id"],
            "action": "update_data_improvement",
            "data_improvement_consent": True,
        },
    )
    assert opted_in.status_code == 200, opted_in.text
    assert opted_in.json()["profile"]["data_improvement_consent"] is True

    opted_out = client.post(
        "/api/v1/consent",
        headers=headers,
        json={
            "person_id": created["person"]["id"],
            "caregiver_id": created["caregiver"]["id"],
            "action": "update_data_improvement",
            "data_improvement_consent": False,
        },
    )
    assert opted_out.status_code == 200, opted_out.text
    reread = client.get(
        f"/api/v1/consent?person_id={created['person']['id']}",
        headers=headers,
    )
    assert reread.status_code == 200, reread.text
    assert reread.json()["profile"]["data_improvement_consent"] is False


def test_improvement_feedback_requires_session_and_explicit_saved_opt_in():
    client = TestClient(app)
    created = create_session(client, "Feedback consent recipient")
    other = create_session(client, "Other feedback recipient")
    query = {
        "person_id": created["person"]["id"],
        "caregiver_id": created["caregiver"]["id"],
        "category": "help_improve",
        "detail": "Deliberately submitted feedback for the opt-in route. Contact caregiver@example.com on 2026-05-31."
    }

    no_session = client.post("/api/v1/feedback", json=query)
    assert no_session.status_code == 401, no_session.text

    headers = {"Authorization": f"Bearer {created['access_token']}"}
    opt_out = client.post("/api/v1/feedback", json=query, headers=headers)
    assert opt_out.status_code == 403, opt_out.text

    _accept_required_privacy_terms(client, created, improvement=False)
    still_opted_out = client.post("/api/v1/feedback", json=query, headers=headers)
    assert still_opted_out.status_code == 403, still_opted_out.text

    enabled = client.post(
        "/api/v1/consent",
        headers=headers,
        json={
            "person_id": created["person"]["id"],
            "caregiver_id": created["caregiver"]["id"],
            "action": "update_data_improvement",
            "data_improvement_consent": True,
        },
    )
    assert enabled.status_code == 200, enabled.text

    legacy_query_only = client.post("/api/v1/feedback", params=query, headers=headers)
    assert legacy_query_only.status_code == 422, legacy_query_only.text

    recorded = client.post("/api/v1/feedback", json=query, headers=headers)
    assert recorded.status_code == 200, recorded.text
    assert recorded.json()["event_type"] == "feedback"
    assert recorded.json()["source_type"] == "feedback"

    # The learning-event read route must inherit the bearer session scope in
    # middleware, then independently enforce its explicit person_id path.
    learning_events = client.get(
        f"/api/v1/learning-events/{created['person']['id']}",
        headers=headers,
    )
    assert learning_events.status_code == 200, learning_events.text
    assert any(
        item["event_type"] == "feedback" and item["source_type"] == "feedback"
        for item in learning_events.json()
    )
    cross_person_read = client.get(
        f"/api/v1/learning-events/{created['person']['id']}",
        headers={"Authorization": f"Bearer {other['access_token']}"},
    )
    assert cross_person_read.status_code == 403, cross_person_read.text

    from app.models.improvement_training_example import ImprovementTrainingExample
    from app.models.memory import LearningEvent, ReasoningMemory
    db = TestSessionLocal()
    try:
        staged = db.query(ImprovementTrainingExample).filter_by(
            person_id=created["person"]["id"], caregiver_id=created["caregiver"]["id"]
        ).all()
        assert len(staged) == 1
        assert staged[0].status == "pending_review"
        assert "caregiver@example.com" not in staged[0].sample_text
        assert "2026-05-31" not in staged[0].sample_text
        assert "[redacted email]" in staged[0].sample_text
        assert "[redacted date]" in staged[0].sample_text

        # Consent-gated product-improvement staging and personal learning memory
        # are distinct stores with different retention rules.
        memories = db.query(ReasoningMemory).filter_by(
            person_id=created["person"]["id"], memory_type="feedback"
        ).all()
        events = db.query(LearningEvent).filter_by(
            person_id=created["person"]["id"], event_type="feedback"
        ).all()
        assert len(memories) == 1
        assert "Deliberately submitted feedback" in str(memories[0].value)
        assert len(events) == 1
        assert events[0].caregiver_id == created["caregiver"]["id"]
        assert "help_improve" in events[0].detail
    finally:
        db.close()

    # Opting out purges staged improvement data while retaining personal memory.
    disabled = client.post(
        "/api/v1/consent",
        headers=headers,
        json={
            "person_id": created["person"]["id"],
            "caregiver_id": created["caregiver"]["id"],
            "action": "update_data_improvement",
            "data_improvement_consent": False,
        },
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["profile"]["data_improvement_consent"] is False
    blocked = client.post("/api/v1/feedback", json=query, headers=headers)
    assert blocked.status_code == 403, blocked.text

    db = TestSessionLocal()
    try:
        assert db.query(ImprovementTrainingExample).filter_by(
            person_id=created["person"]["id"], caregiver_id=created["caregiver"]["id"]
        ).count() == 0
        assert db.query(ReasoningMemory).filter_by(
            person_id=created["person"]["id"], memory_type="feedback"
        ).count() == 1
        assert db.query(LearningEvent).filter_by(
            person_id=created["person"]["id"], event_type="feedback"
        ).count() == 1
    finally:
        db.close()

def test_change_detection_reads_require_a_scoped_bearer_session():
    client = TestClient(app)
    created = create_session(client, "Change API recipient")

    unauthenticated = client.get(f"/api/v1/change/changes/{created['person']['id']}")
    assert unauthenticated.status_code == 401, unauthenticated.text

    authorized = client.get(
        f"/api/v1/change/changes/{created['person']['id']}",
        headers={"Authorization": f"Bearer {created['access_token']}"},
    )
    assert authorized.status_code == 200, authorized.text
    assert authorized.json() == []


def test_change_detection_rejects_cross_person_access():
    client = TestClient(app)
    first = create_session(client, "First change recipient")
    second = create_session(client, "Second change recipient")

    response = client.get(
        f"/api/v1/change/changes/{first['person']['id']}",
        headers={"Authorization": f"Bearer {second['access_token']}"},
    )
    assert response.status_code == 403, response.text


def test_clients_cannot_write_unsupported_baseline_values():
    client = TestClient(app)
    created = create_session(client, "Baseline recipient")

    response = client.post(
        "/api/v1/change/baselines",
        headers={"Authorization": f"Bearer {created['access_token']}"},
        json={
            "person_id": created["person"]["id"],
            "subject_type": "fall",
            "subject_id": "",
            "window_start": "2026-01-01T00:00:00Z",
            "window_end": "2026-02-01T00:00:00Z",
            "event_count": 999,
            "frequency_per_period": 999,
            "evidence_ids": [],
        },
    )
    assert response.status_code == 405, response.text

def test_change_reassessment_persists_results_from_real_care_events_and_is_idempotent():
    client = TestClient(app)
    created = create_session(client, "Change reassessment recipient")
    from datetime import datetime, timedelta, timezone
    from app.models.care import CareEvent
    from app.models.change import Baseline, Change

    now = datetime.now(timezone.utc)
    db = TestSessionLocal()
    try:
        for index in range(3):
            db.add(
                CareEvent(
                    person_id=created["person"]["id"],
                    event_type="mobility_observation",
                    status="recorded",
                    occurred_at=now - timedelta(days=7 + index * 7),
                    title=f"Persisted mobility observation {index + 1}",
                    created_by_caregiver_id=created["caregiver"]["id"],
                )
            )
        db.commit()
    finally:
        db.close()

    headers = {"Authorization": f"Bearer {created['access_token']}"}
    path = f"/api/v1/change/changes/reassess?person_id={created['person']['id']}"
    first = client.post(path, headers=headers, json={})
    assert first.status_code == 200, first.text
    assert first.json()

    second = client.post(path, headers=headers, json={})
    assert second.status_code == 200, second.text
    assert [item["id"] for item in second.json()] == [item["id"] for item in first.json()]

    db = TestSessionLocal()
    try:
        assert db.query(Change).filter_by(person_id=created["person"]["id"], is_active=True).count() == 1
        assert db.query(Baseline).filter_by(person_id=created["person"]["id"], is_active=True).count() == 1
    finally:
        db.close()



def _create_scoped_evidence(client, session, text):
    response = client.post(
        "/api/v1/evidence",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={
            "person_id": session["person"]["id"],
            "uploaded_by_caregiver_id": session["caregiver"]["id"],
            "type": "document",
            "evidence_kind": "documented_record",
            "epistemic_status": "unverified",
            "source_text": text,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_evidence_id_filter_is_bounded_deduplicated_and_person_scoped():
    client = TestClient(app)
    owner = create_session(client, "Evidence filter owner")
    other = create_session(client, "Evidence filter other person")
    first = _create_scoped_evidence(client, owner, "Owner evidence one")
    second = _create_scoped_evidence(client, owner, "Owner evidence two")
    private = _create_scoped_evidence(client, other, "Other person's private evidence")
    headers = {"Authorization": f"Bearer {owner['access_token']}"}
    path = f"/api/v1/evidence/{owner['person']['id']}"

    filtered = client.get(
        path,
        params=[("ids", first["id"]), ("ids", first["id"]), ("ids", second["id"])],
        headers=headers,
    )
    assert filtered.status_code == 200, filtered.text
    assert {item["id"] for item in filtered.json()} == {first["id"], second["id"]}
    assert len(filtered.json()) == 2, "duplicate requested IDs must not duplicate returned evidence"
    assert all(item["person_id"] == owner["person"]["id"] for item in filtered.json())
    assert "Other person's private evidence" not in filtered.text

    too_many = client.get(
        path,
        params=[("ids", f"untrusted-id-{index}") for index in range(101)],
        headers=headers,
    )
    assert too_many.status_code == 422, too_many.text

    # An explicitly empty filter must not degrade into an unfiltered history read.
    empty = client.get(path, params={"ids": ""}, headers=headers)
    assert empty.status_code == 200, empty.text
    assert empty.json() == []

    # A valid ID belonging to another person is indistinguishable from a missing
    # ID; the endpoint does not disclose the existence of cross-person evidence.
    cross_person_id = client.get(
        path,
        params={"ids": private["id"]},
        headers=headers,
    )
    assert cross_person_id.status_code == 404, cross_person_id.text
    assert "Other person's private evidence" not in cross_person_id.text

    # The bearer session still controls the person path even when an ID filter is supplied.
    wrong_session = client.get(
        f"/api/v1/evidence/{owner['person']['id']}",
        params={"ids": first["id"]},
        headers={"Authorization": f"Bearer {other['access_token']}"},
    )
    assert wrong_session.status_code == 403, wrong_session.text

    # Legacy unfiltered reads remain compatible for existing clients.
    legacy = client.get(path, headers=headers)
    assert legacy.status_code == 200, legacy.text
    assert {item["id"] for item in legacy.json()} >= {first["id"], second["id"]}


def test_revoking_anonymous_session_is_durable_audited_and_preserves_care_record():
    client = TestClient(app)
    created = create_session(client, "Revocation audit recipient")
    headers = {"Authorization": f"Bearer {created['access_token']}"}

    revoked = client.post("/api/v1/sessions/revoke", headers=headers)
    assert revoked.status_code == 200, revoked.text
    assert revoked.json() == {"revoked": True, "care_record_retained": True}

    denied = client.get(
        f"/api/v1/evidence/{created['person']['id']}",
        headers=headers,
    )
    assert denied.status_code == 401, denied.text

    from app.models.anonymous_session import AnonymousSession
    from app.models.privacy_delivery import AuditLogEvent
    import hashlib

    db = TestSessionLocal()
    try:
        session = db.query(AnonymousSession).filter_by(
            token_hash=hashlib.sha256(created["access_token"].encode()).hexdigest()
        ).one()
        assert session.revoked_at is not None

        event = db.query(AuditLogEvent).filter_by(
            action="anonymous_session.revoked",
            target_type="anonymous_session",
            target_id=session.id,
        ).one()
        assert event.actor_id == created["caregiver"]["id"]
        assert event.person_id == created["person"]["id"]
        assert event.caregiver_id == created["caregiver"]["id"]
        assert event.outcome == "success"
        assert event.record_metadata == {"reason": "self_service_revocation"}
    finally:
        db.close()



def test_consent_survives_database_engine_restart_and_is_visible_to_another_instance():
    """Exercise durable consent across independent engines in an isolated PostgreSQL schema."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.models.collaboration import ConsentRecord

    # Reuse this module's isolated PostgreSQL schema across independent
    # engines so the restart assertion never creates or drops public tables.
    database_url = _test_database_url
    engine_options = {
        "connect_args": {"options": f"-csearch_path={TEST_SCHEMA},public"}
    }

    engine_a = create_engine(database_url, pool_pre_ping=True, **engine_options)
    factory_a = sessionmaker(autocommit=False, autoflush=False, bind=engine_a)
    Base.metadata.create_all(bind=engine_a)

    original_factory = main_module.SessionLocal
    active_factory = {"value": factory_a}

    def override_restart_db():
        db = active_factory["value"]()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_restart_db
    main_module.SessionLocal = factory_a
    try:
        client = TestClient(app)
        created = create_session(client, "Consent restart recipient")
        headers = {"Authorization": f"Bearer {created['access_token']}"}
        accepted = client.post(
            "/api/v1/consent",
            headers=headers,
            json={
                "person_id": created["person"]["id"],
                "caregiver_id": created["caregiver"]["id"],
                "medical_disclaimer_acknowledged": True,
                "privacy_model_acknowledged": True,
                "multi_caregiver_acknowledged": True,
                "no_advertising_acknowledged": True,
                "data_improvement_consent": True,
                "accepted_terms_version": "2026-10",
            },
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["verified"] is True

        from app.models.learning_system import ProductFeedback, ProductUsageEvent
        from app.models.memory import LearningEvent
        feedback_db = factory_a()
        feedback_db.add(ProductFeedback(
            person_id=created["person"]["id"],
            caregiver_id=created["caregiver"]["id"],
            category="help_improve",
            workflow="settings",
            status="received",
        ))
        feedback_db.add(ProductUsageEvent(
            person_id=created["person"]["id"],
            caregiver_id=created["caregiver"]["id"],
            idempotency_key="consent-withdrawal-test-" + uuid.uuid4().hex,
            event_name="api_write_succeeded",
            workflow="daily_care",
            outcome="success",
            properties={"surface": "browser_api"},
            occurred_at=datetime.now(timezone.utc),
        ))
        feedback_db.add(LearningEvent(
            person_id=created["person"]["id"],
            caregiver_id=created["caregiver"]["id"],
            event_type="product_pipeline:daily_care_saved",
            detail="Workflow event: daily_care_saved",
            source_type="product_usage",
            source_id=None,
        ))
        feedback_db.commit()
        feedback_db.close()

        # Dispose the first engine and create a separate engine, modelling a new
        # application process/worker with no shared Python objects or in-memory state.
        engine_a.dispose()
        engine_b = create_engine(database_url, pool_pre_ping=True, **engine_options)
        factory_b = sessionmaker(autocommit=False, autoflush=False, bind=engine_b)
        active_factory["value"] = factory_b
        main_module.SessionLocal = factory_b

        after_restart = client.get("/api/v1/consent", headers=headers)
        assert after_restart.status_code == 200, after_restart.text
        body = after_restart.json()
        assert body["verified"] is True
        assert body["profile"]["data_improvement_consent"] is True
        assert body["consent"]["accepted_at"]

        # A write through worker B must be immediately visible through worker A.
        opted_out = client.post(
            "/api/v1/consent",
            headers=headers,
            json={
                "person_id": created["person"]["id"],
                "caregiver_id": created["caregiver"]["id"],
                "action": "update_data_improvement",
                "data_improvement_consent": False,
            },
        )
        assert opted_out.status_code == 200, opted_out.text
        check_feedback_db = factory_a()
        try:
            assert check_feedback_db.query(ProductFeedback).filter_by(
                person_id=created["person"]["id"], caregiver_id=created["caregiver"]["id"]
            ).count() == 0
            assert check_feedback_db.query(ProductUsageEvent).filter_by(
                person_id=created["person"]["id"], caregiver_id=created["caregiver"]["id"]
            ).count() == 0
            assert check_feedback_db.query(LearningEvent).filter_by(
                person_id=created["person"]["id"], caregiver_id=created["caregiver"]["id"],
                source_type="product_usage"
            ).count() == 0
        finally:
            check_feedback_db.close()
        active_factory["value"] = factory_a
        main_module.SessionLocal = factory_a
        from_worker_a = client.get("/api/v1/consent", headers=headers)
        assert from_worker_a.status_code == 200, from_worker_a.text
        assert from_worker_a.json()["profile"]["data_improvement_consent"] is False

        # Full withdrawal is durable and must disable both required and optional consent.
        revoked = client.post(
            "/api/v1/consent",
            headers=headers,
            json={
                "person_id": created["person"]["id"],
                "caregiver_id": created["caregiver"]["id"],
                "action": "revoke",
            },
        )
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["verified"] is False
        assert revoked.json()["profile"]["data_improvement_consent"] is False
        active_factory["value"] = factory_b
        main_module.SessionLocal = factory_b
        after_revoke = client.get("/api/v1/consent", headers=headers)
        assert after_revoke.status_code == 200, after_revoke.text
        assert after_revoke.json()["verified"] is False
        assert after_revoke.json()["consent"]["revoked_at"]

        db = factory_b()
        try:
            row = db.query(ConsentRecord).filter_by(
                person_id=created["person"]["id"],
                caregiver_id=created["caregiver"]["id"],
            ).one()
            assert row.revoked_at is not None
            assert row.data_improvement_consent is False
            from app.models.privacy_delivery import AuditLogEvent
            audit_actions = {
                event.action
                for event in db.query(AuditLogEvent).filter_by(
                    target_type="caregiver_consent", target_id=row.id
                ).all()
            }
            assert "consent.accepted" in audit_actions
            assert "consent.data_improvement.update" in audit_actions
            assert "consent.revoked" in audit_actions
        finally:
            db.close()
        engine_b.dispose()
    finally:
        app.dependency_overrides.clear()
        main_module.SessionLocal = original_factory
        engine_a.dispose()


def test_expired_anonymous_session_cannot_be_refreshed():
    """An expired bearer capability must never be revived by the refresh endpoint."""
    from datetime import datetime, timedelta, timezone
    import hashlib
    from app.models.anonymous_session import AnonymousSession

    client = TestClient(app)
    created = create_session(client, "Expired refresh recipient")
    db = TestSessionLocal()
    try:
        token_hash = hashlib.sha256(created["access_token"].encode()).hexdigest()
        row = db.query(AnonymousSession).filter_by(token_hash=token_hash).one()
        row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()
    finally:
        db.close()

    response = client.post(
        "/api/v1/sessions/refresh",
        headers={"Authorization": f"Bearer {created['access_token']}"},
    )
    assert response.status_code == 401, response.text
    assert response.json()["detail"] == "Anonymous session is invalid or expired"
    assert response.headers.get("www-authenticate") == "Bearer"


def test_revoked_anonymous_session_cannot_be_refreshed():
    """Revocation is terminal for the current bearer capability."""
    client = TestClient(app)
    created = create_session(client, "Revoked refresh recipient")
    headers = {"Authorization": f"Bearer {created['access_token']}"}

    revoked = client.post("/api/v1/sessions/revoke", headers=headers)
    assert revoked.status_code == 200, revoked.text

    refreshed = client.post("/api/v1/sessions/refresh", headers=headers)
    assert refreshed.status_code == 401, refreshed.text
    assert refreshed.json()["detail"] == "Anonymous session is invalid or expired"
    assert refreshed.headers.get("www-authenticate") == "Bearer"

def test_active_bearer_cannot_be_refreshed_after_caregiver_membership_revocation():
    from app.models.caregiver_access import CaregiverAccessGrant

    client = TestClient(app)
    created = create_session(client, "Revoked membership refresh recipient")
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=created["person"]["id"],
            caregiver_id=created["caregiver"]["id"],
        ).one()
        grant.status = "suspended"
        grant.revoked_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        db.close()

    refreshed = client.post("/api/v1/sessions/refresh", headers=headers)
    assert refreshed.status_code == 403, refreshed.text


def test_situation_display_name_update_requires_server_issued_session():
    client = TestClient(app)
    created = create_session(client, "Original recipient name")
    response = client.patch(
        "/api/situation",
        json={
            "person_id": created["person"]["id"],
            "caregiver_id": created["caregiver"]["id"],
            "display_name": "Unauthenticated change",
        },
    )
    assert response.status_code == 401, response.text

    from app.models.care import Person
    db = TestSessionLocal()
    try:
        persisted = db.query(Person).filter_by(id=created["person"]["id"]).one()
        assert persisted.name == "Original recipient name"
    finally:
        db.close()


def test_situation_display_name_update_rejects_spoofed_record_and_caregiver():
    client = TestClient(app)
    owner = create_session(client, "Owner recipient")
    other = create_session(client, "Other recipient")
    assert owner["person"]["id"] != other["person"]["id"]
    assert owner["caregiver"]["id"] != other["caregiver"]["id"], (
        "Separate anonymous care records must not share a caregiver identity"
    )
    assert owner["access_token"] != other["access_token"]
    headers = {"Authorization": f"Bearer {owner['access_token']}"}

    wrong_person = client.patch(
        "/api/situation",
        headers=headers,
        json={
            "person_id": other["person"]["id"],
            "caregiver_id": owner["caregiver"]["id"],
            "display_name": "Spoofed recipient",
        },
    )
    assert wrong_person.status_code == 403, wrong_person.text

    wrong_caregiver = client.patch(
        "/api/situation",
        headers=headers,
        json={
            "person_id": owner["person"]["id"],
            "caregiver_id": other["caregiver"]["id"],
            "display_name": "Spoofed caregiver",
        },
    )
    assert wrong_caregiver.status_code == 403, wrong_caregiver.text

    from app.models.care import Person
    db = TestSessionLocal()
    try:
        persisted = db.query(Person).filter_by(id=owner["person"]["id"]).one()
        assert persisted.name == "Owner recipient"
    finally:
        db.close()


def test_situation_display_name_update_persists_for_the_authenticated_owner():
    client = TestClient(app)
    created = create_session(client, "Original recipient name")
    response = client.patch(
        "/api/situation",
        headers={"Authorization": f"Bearer {created['access_token']}"},
        json={
            "person_id": created["person"]["id"],
            "caregiver_id": created["caregiver"]["id"],
            "display_name": "Updated recipient name",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["care_recipient_display_name"] == "Updated recipient name"

    from app.models.care import Person
    db = TestSessionLocal()
    try:
        persisted = db.query(Person).filter_by(id=created["person"]["id"]).one()
        assert persisted.name == "Updated recipient name"
    finally:
        db.close()

def test_legacy_care_timeline_reads_require_a_scoped_session():
    client = TestClient(app)
    created = create_session(client, "Protected timeline recipient")
    person_id = created["person"]["id"]

    paths = [
        f"/api/v1/daily-intelligence/{person_id}",
        f"/api/v1/appointments/{person_id}",
        f"/api/v1/locations/{person_id}",
        f"/api/v1/locations/{person_id}/enriched",
        f"/api/v1/timezones/{person_id}",
        f"/api/v1/care-windows/{person_id}",
        f"/api/v1/transitions/{person_id}",
        f"/api/v1/temporal-relationships/{person_id}",
        f"/api/v1/time-patterns/{person_id}",
        f"/api/v1/temporal/facts/{person_id}",
        f"/api/v1/temporal/relations/{person_id}",
        f"/api/v1/temporal/reference-frames/{person_id}",
        f"/api/v1/temporal/conflicts/{person_id}",
        f"/api/v1/temporal/view/{person_id}?point_in_time=2026-11-20T00:00:00Z",
    ]
    for path in paths:
        response = client.get(path)
        assert response.status_code == 401, f"{path}: {response.status_code} {response.text}"


def test_legacy_care_timeline_rejects_cross_person_session_access():
    client = TestClient(app)
    owner = create_session(client, "Timeline owner")
    other = create_session(client, "Timeline other person")
    headers = {"Authorization": f"Bearer {owner['access_token']}"}

    for path in [
        f"/api/v1/daily-intelligence/{other['person']['id']}",
        f"/api/v1/appointments/{other['person']['id']}",
        f"/api/v1/locations/{other['person']['id']}",
        f"/api/v1/timezones/{other['person']['id']}",
        f"/api/v1/temporal/facts/{other['person']['id']}",
    ]:
        response = client.get(path, headers=headers)
        assert response.status_code == 403, f"{path}: {response.status_code} {response.text}"


def test_timezone_context_write_requires_session_and_binds_caregiver():
    client = TestClient(app)
    created = create_session(client, "Timezone owner")
    params = {
        "person_id": created["person"]["id"],
        "caregiver_id": created["caregiver"]["id"],
        "timezone_id": "America/New_York",
        "is_primary": "true",
    }
    unauthenticated = client.post("/api/v1/timezones", params=params)
    assert unauthenticated.status_code == 401, unauthenticated.text

    wrong_caregiver = client.post(
        "/api/v1/timezones",
        params={**params, "caregiver_id": "caregiver-from-another-record"},
        headers={"Authorization": f"Bearer {created['access_token']}"},
    )
    assert wrong_caregiver.status_code == 403, wrong_caregiver.text

    accepted = client.post(
        "/api/v1/timezones",
        params=params,
        headers={"Authorization": f"Bearer {created['access_token']}"},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["person_id"] == created["person"]["id"]
    assert accepted.json()["caregiver_id"] == created["caregiver"]["id"]


def test_daily_intelligence_refresh_updates_one_persisted_projection():
    client = TestClient(app)
    created = create_session(client, "Daily intelligence owner")
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    path = f"/api/v1/daily-intelligence/{created['person']['id']}"

    first = client.get(path, headers=headers)
    second = client.get(path, headers=headers)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json()["id"] == second.json()["id"]

    from app.models.time_location import DailyIntelligence
    db = TestSessionLocal()
    try:
        rows = db.query(DailyIntelligence).filter_by(person_id=created["person"]["id"]).all()
        assert len(rows) == 1
    finally:
        db.close()

def test_appointment_remains_successful_after_secondary_learning_failure(monkeypatch):
    import app.api.v1 as api_v1_module
    from app.models.time_location import Appointment

    client = TestClient(app)
    created = create_session(client, "Appointment persistence owner")

    def fail_learning(*args, **kwargs):
        raise RuntimeError("simulated optional learning outage")

    monkeypatch.setattr(api_v1_module, "_log_and_learn", fail_learning)
    response = client.post(
        "/api/v1/appointments",
        headers={"Authorization": f"Bearer {created['access_token']}"},
        json={
            "person_id": created["person"]["id"],
            "title": "Neurology follow-up",
            "scheduled_at": "2026-12-01T10:00:00Z",
            "scheduled_at_timezone": "America/New_York",
            "created_by_caregiver_id": created["caregiver"]["id"],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["title"] == "Neurology follow-up"

    db = TestSessionLocal()
    try:
        rows = db.query(Appointment).filter_by(person_id=created["person"]["id"]).all()
        assert len(rows) == 1
        assert rows[0].title == "Neurology follow-up"
    finally:
        db.close()


def test_care_transition_remains_successful_after_secondary_learning_failure(monkeypatch):
    import app.api.v1 as api_v1_module
    from app.models.time_location import CareTransition

    client = TestClient(app)
    created = create_session(client, "Transition persistence owner")

    def fail_learning(*args, **kwargs):
        raise RuntimeError("simulated optional learning outage")

    monkeypatch.setattr(api_v1_module, "_log_and_learn", fail_learning)
    response = client.post(
        "/api/v1/transitions",
        headers={"Authorization": f"Bearer {created['access_token']}"},
        json={
            "person_id": created["person"]["id"],
            "from_location": "Home",
            "to_location": "Hospital",
            "transition_type": "unknown",
            "occurred_at": "2026-11-20T09:00:00Z",
            "created_by_caregiver_id": created["caregiver"]["id"],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["to_location"] == "Hospital"

    db = TestSessionLocal()
    try:
        rows = db.query(CareTransition).filter_by(person_id=created["person"]["id"]).all()
        assert len(rows) == 1
        assert rows[0].to_location == "Hospital"
    finally:
        db.close()

def test_location_write_uses_the_authenticated_caregiver_as_author():
    client = TestClient(app)
    created = create_session(client, "Location ownership recipient")
    response = client.post(
        "/api/v1/locations",
        headers={"Authorization": f"Bearer {created['access_token']}"},
        json={
            "person_id": created["person"]["id"],
            "name": "Primary home",
            "location_type": "home",
            "city": "Lagos",
            "country": "NG",
            "is_primary": True,
        },
    )
    assert response.status_code == 200, response.text
    from app.models.time_location import Location
    db = TestSessionLocal()
    try:
        location = db.query(Location).filter_by(id=response.json()["id"]).one()
        assert location.person_id == created["person"]["id"]
        assert location.created_by_caregiver_id == created["caregiver"]["id"]
    finally:
        db.close()

def test_document_only_access_scope_cannot_read_or_write_non_document_care_data():
    from starlette.requests import Request
    from fastapi import HTTPException
    from app.api.v1 import _require_full_record_access

    request = Request({"type": "http", "headers": [], "method": "GET", "path": "/api/v1/appointments"})
    request.state.caregiver_access_scope = "documents_only"
    with pytest.raises(HTTPException) as denied:
        _require_full_record_access(request)
    assert denied.value.status_code == 403

    request.state.caregiver_access_scope = "full_record"
    _require_full_record_access(request)

def test_direct_care_event_write_is_idempotent_and_rejects_changed_replay():
    from app.models.care import CareEvent

    client = TestClient(app)
    created = create_session(client, "Idempotent event recipient")
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    payload = {
        "person_id": created["person"]["id"],
        "event_type": "care_observation",
        "occurred_at": "2026-11-20T10:15:00Z",
        "title": "Morning observation",
        "description": "Caregiver reported a quieter morning.",
        "evidence_ids": [],
        "created_by_caregiver_id": created["caregiver"]["id"],
        "ingestion_key": "event-retry-20261120-001",
    }

    first = client.post("/api/v1/events", headers=headers, json=payload)
    replay = client.post("/api/v1/events", headers=headers, json=payload)
    assert first.status_code == 200, first.text
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == first.json()["id"]

    changed = {**payload, "description": "A different report using the same retry key."}
    conflict = client.post("/api/v1/events", headers=headers, json=changed)
    assert conflict.status_code == 409, conflict.text

    db = TestSessionLocal()
    try:
        rows = db.query(CareEvent).filter_by(
            person_id=created["person"]["id"],
            ingestion_key=payload["ingestion_key"],
        ).all()
        assert len(rows) == 1
        assert rows[0].description == payload["description"]
        assert rows[0].ingestion_request_sha256
    finally:
        db.close()


def test_direct_care_event_rejects_evidence_references_outside_its_person_scope():
    client = TestClient(app)
    owner = create_session(client, "Event evidence owner")
    other = create_session(client, "Foreign evidence owner")
    from app.models.care import Evidence

    db = TestSessionLocal()
    try:
        foreign = Evidence(
            person_id=other["person"]["id"],
            type="note",
            source_text="Private evidence belonging to another person.",
            uploaded_by_caregiver_id=other["caregiver"]["id"],
        )
        db.add(foreign)
        db.commit()
        foreign_id = foreign.id
    finally:
        db.close()

    response = client.post(
        "/api/v1/events",
        headers={"Authorization": f"Bearer {owner['access_token']}"},
        json={
            "person_id": owner["person"]["id"],
            "event_type": "care_observation",
            "occurred_at": "2026-11-20T10:15:00Z",
            "title": "Invalid linked observation",
            "description": "This must not reference another person's evidence.",
            "evidence_ids": [foreign_id],
            "created_by_caregiver_id": owner["caregiver"]["id"],
            "ingestion_key": "event-foreign-evidence-001",
        },
    )
    assert response.status_code == 422, response.text

    from app.models.care import CareEvent
    db = TestSessionLocal()
    try:
        assert db.query(CareEvent).filter_by(person_id=owner["person"]["id"]).count() == 0
    finally:
        db.close()




def test_temporal_fact_rejects_foreign_evidence_and_spoofed_caregiver_attribution():
    from app.models.care import Evidence

    client = TestClient(app)
    owner = create_session(client, "Temporal fact owner")
    other = create_session(client, "Temporal evidence owner")
    db = TestSessionLocal()
    try:
        foreign = Evidence(
            person_id=other["person"]["id"],
            type="note",
            source_text="Private evidence belonging to another person.",
            uploaded_by_caregiver_id=other["caregiver"]["id"],
        )
        deleted = Evidence(
            person_id=owner["person"]["id"],
            type="note",
            source_text="This evidence was deleted by the caregiver.",
            uploaded_by_caregiver_id=owner["caregiver"]["id"],
            evidence_status="deleted_by_caregiver",
        )
        db.add_all([foreign, deleted])
        db.commit()
        foreign_evidence_id = foreign.id
        deleted_evidence_id = deleted.id
    finally:
        db.close()

    headers = {"Authorization": f"Bearer {owner['access_token']}"}
    base = {
        "person_id": owner["person"]["id"],
        "subject_type": "care_event",
        "subject_id": "temporal-scope-test",
        "evidence_ids": [],
    }
    foreign_evidence = client.post(
        "/api/v1/temporal/facts",
        headers=headers,
        json={**base, "evidence_ids": [foreign_evidence_id]},
    )
    assert foreign_evidence.status_code == 422, foreign_evidence.text

    deleted_evidence = client.post(
        "/api/v1/temporal/facts",
        headers=headers,
        json={**base, "evidence_ids": [deleted_evidence_id]},
    )
    assert deleted_evidence.status_code == 422, deleted_evidence.text

    spoofed_author = client.post(
        "/api/v1/temporal/facts",
        headers=headers,
        json={**base, "created_by_caregiver_id": other["caregiver"]["id"]},
    )
    assert spoofed_author.status_code == 403, spoofed_author.text

    valid = client.post(
        "/api/v1/temporal/facts",
        headers=headers,
        json={**base, "created_by_caregiver_id": owner["caregiver"]["id"]},
    )
    assert valid.status_code == 200, valid.text
    assert valid.json()["created_by_caregiver_id"] == owner["caregiver"]["id"]


def test_temporal_relations_contradictions_and_reference_frames_reject_foreign_fact_links():
    client = TestClient(app)
    owner = create_session(client, "Temporal relation owner")
    other = create_session(client, "Foreign temporal fact owner")

    def create_fact(session, subject_id):
        response = client.post(
            "/api/v1/temporal/facts",
            headers={"Authorization": f"Bearer {session['access_token']}"},
            json={
                "person_id": session["person"]["id"],
                "subject_type": "care_event",
                "subject_id": subject_id,
                "evidence_ids": [],
            },
        )
        assert response.status_code == 200, response.text
        return response.json()["id"]

    owner_fact = create_fact(owner, "owner-fact")
    foreign_fact = create_fact(other, "foreign-fact")
    headers = {"Authorization": f"Bearer {owner['access_token']}"}

    foreign_event = client.post(
        "/api/v1/events",
        headers={"Authorization": f"Bearer {other['access_token']}"},
        json={
            "person_id": other["person"]["id"],
            "event_type": "care_observation",
            "occurred_at": "2026-11-20T10:15:00Z",
            "title": "Foreign temporal source event",
            "description": "This event belongs to another person's record.",
            "evidence_ids": [],
            "created_by_caregiver_id": other["caregiver"]["id"],
            "ingestion_key": "foreign-temporal-frame-event",
        },
    )
    assert foreign_event.status_code == 200, foreign_event.text

    relation = client.post(
        "/api/v1/temporal/relations",
        headers=headers,
        json={
            "person_id": owner["person"]["id"],
            "fact_a_id": owner_fact,
            "fact_b_id": foreign_fact,
            "relation_type": "before",
        },
    )
    assert relation.status_code == 422, relation.text

    contradiction = client.post(
        "/api/v1/temporal/contradictions",
        headers=headers,
        json={
            "person_id": owner["person"]["id"],
            "subject_type": "care_event",
            "subject_id": "cross-person",
            "fact_a_id": owner_fact,
            "fact_b_id": foreign_fact,
        },
    )
    assert contradiction.status_code == 422, contradiction.text

    reference_frame = client.post(
        "/api/v1/temporal/reference-frames",
        headers=headers,
        json={
            "person_id": owner["person"]["id"],
            "name": "Foreign fact reference",
            "source_fact_id": foreign_fact,
        },
    )
    assert reference_frame.status_code == 422, reference_frame.text

    foreign_event_frame = client.post(
        "/api/v1/temporal/reference-frames",
        headers=headers,
        json={
            "person_id": owner["person"]["id"],
            "name": "Foreign event reference",
            "source_event_id": foreign_event.json()["id"],
        },
    )
    assert foreign_event_frame.status_code == 422, foreign_event_frame.text


def test_temporal_fact_and_relationship_updates_reject_foreign_evidence_references():
    from app.models.care import Evidence

    client = TestClient(app)
    owner = create_session(client, "Temporal evidence patch owner")
    other = create_session(client, "Temporal evidence patch foreign owner")
    db = TestSessionLocal()
    try:
        foreign = Evidence(
            person_id=other["person"]["id"],
            type="note",
            source_text="Foreign source must never be linked.",
            uploaded_by_caregiver_id=other["caregiver"]["id"],
        )
        db.add(foreign)
        db.commit()
        foreign_evidence_id = foreign.id
    finally:
        db.close()

    owner_headers = {"Authorization": f"Bearer {owner['access_token']}"}
    created_fact = client.post(
        "/api/v1/temporal/facts",
        headers=owner_headers,
        json={
            "person_id": owner["person"]["id"],
            "subject_type": "care_event",
            "subject_id": "temporal-evidence-patch",
            "evidence_ids": [],
        },
    )
    assert created_fact.status_code == 200, created_fact.text
    fact_id = created_fact.json()["id"]

    patched_fact = client.patch(
        f"/api/v1/temporal/facts/{fact_id}",
        headers=owner_headers,
        json={"evidence_ids": [foreign_evidence_id]},
    )
    assert patched_fact.status_code == 422, patched_fact.text

    relation = client.post(
        "/api/v1/temporal/relations",
        headers=owner_headers,
        json={
            "person_id": owner["person"]["id"],
            "fact_a_id": fact_id,
            "fact_b_id": fact_id,
            "relation_type": "simultaneous",
            "evidence_ids": [foreign_evidence_id],
        },
    )
    assert relation.status_code == 422, relation.text

    contradiction = client.post(
        "/api/v1/temporal/contradictions",
        headers=owner_headers,
        json={
            "person_id": owner["person"]["id"],
            "subject_type": "care_event",
            "subject_id": "temporal-evidence-patch",
            "fact_a_id": fact_id,
            "fact_b_id": fact_id,
            "evidence_ids": [foreign_evidence_id],
        },
    )
    assert contradiction.status_code == 422, contradiction.text


def test_partial_temporal_contradiction_update_preserves_resolver_attribution():
    client = TestClient(app)
    owner = create_session(client, "Temporal resolver attribution")
    headers = {"Authorization": f"Bearer {owner['access_token']}"}
    fact = client.post(
        "/api/v1/temporal/facts",
        headers=headers,
        json={
            "person_id": owner["person"]["id"],
            "subject_type": "care_event",
            "subject_id": "resolver-attribution",
            "evidence_ids": [],
        },
    )
    assert fact.status_code == 200, fact.text
    fact_id = fact.json()["id"]

    contradiction = client.post(
        "/api/v1/temporal/contradictions",
        headers=headers,
        json={
            "person_id": owner["person"]["id"],
            "subject_type": "care_event",
            "subject_id": "resolver-attribution",
            "fact_a_id": fact_id,
            "fact_b_id": fact_id,
            "resolved_by_caregiver_id": owner["caregiver"]["id"],
        },
    )
    assert contradiction.status_code == 200, contradiction.text
    contradiction_id = contradiction.json()["id"]

    updated = client.patch(
        f"/api/v1/temporal/contradictions/{contradiction_id}",
        headers=headers,
        json={"resolution_notes": "Reviewed with the caregiver."},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["resolved_by_caregiver_id"] == owner["caregiver"]["id"]


def test_direct_event_write_preserves_unknown_event_time_without_entry_time_fallback():
    from app.models.care import CareEvent

    client = TestClient(app)
    created = create_session(client, "Unknown event time recipient")
    response = client.post("/api/v1/events", headers={"Authorization": f"Bearer {created['access_token']}"}, json={
        "person_id": created["person"]["id"], "event_type": "care_observation",
        "title": "Uncertain date report", "description": "Caregiver cannot recall the date.",
        "created_by_caregiver_id": created["caregiver"]["id"], "evidence_ids": [],
    })
    assert response.status_code == 200, response.text
    assert response.json()["occurred_at"] is None
    assert response.json()["occurred_at_precision"] == "unknown"
    db = TestSessionLocal()
    try:
        saved = db.query(CareEvent).filter_by(id=response.json()["id"]).one()
        assert saved.occurred_at is None
        assert saved.occurred_at_precision == "unknown"
        assert saved.time_provenance == "unknown"
    finally:
        db.close()


def test_direct_event_write_normalizes_date_precision_to_caregiver_timezone():
    from datetime import datetime, timezone
    from app.models.care import CareEvent

    client = TestClient(app)
    created = create_session(client, "Date precision recipient")
    response = client.post("/api/v1/events", headers={"Authorization": f"Bearer {created['access_token']}"}, json={
        "person_id": created["person"]["id"], "event_type": "care_observation",
        "occurred_at": "2026-12-01",
        "occurred_at_timezone": "Africa/Lagos", "title": "Breakfast report",
        "description": "Caregiver remembers the date, not the time.",
        "created_by_caregiver_id": created["caregiver"]["id"], "evidence_ids": [],
    })
    assert response.status_code == 200, response.text
    db = TestSessionLocal()
    try:
        saved = db.query(CareEvent).filter_by(id=response.json()["id"]).one()
        saved_time = saved.occurred_at
        if saved_time.tzinfo is None:
            saved_time = saved_time.replace(tzinfo=timezone.utc)
        assert saved_time == datetime(2026, 11, 30, 23, 0, tzinfo=timezone.utc)
        assert saved.occurred_at_precision == "date"
        assert saved.occurred_at_timezone == "Africa/Lagos"
        assert saved.time_provenance == "caregiver_reported_date"
    finally:
        db.close()


def test_direct_event_write_rejects_unknown_precision_with_a_supplied_event_time():
    client = TestClient(app)
    created = create_session(client, "Invalid event precision recipient")
    response = client.post("/api/v1/events", headers={"Authorization": f"Bearer {created['access_token']}"}, json={
        "person_id": created["person"]["id"], "event_type": "care_observation",
        "occurred_at": "2026-12-01T08:00:00Z", "occurred_at_precision": "unknown",
        "title": "Invalid unknown time", "created_by_caregiver_id": created["caregiver"]["id"],
        "evidence_ids": [],
    })
    assert response.status_code == 422, response.text


def test_direct_event_write_uses_shared_reconciliation_with_persisted_lineage(monkeypatch):
    from app.models.care import Evidence, CareEvent
    import app.api.v1 as api_v1

    client = TestClient(app)
    created = create_session(client, "Coordinated event recipient")
    db = TestSessionLocal()
    try:
        evidence = Evidence(
            person_id=created["person"]["id"],
            type="note",
            source_text="A caregiver-reported source note.",
            uploaded_by_caregiver_id=created["caregiver"]["id"],
            evidence_status="active",
        )
        db.add(evidence)
        db.commit()
        evidence_id = evidence.id
    finally:
        db.close()

    calls = []

    def coordinator_spy(db, person_id, **kwargs):
        persisted = db.query(CareEvent).filter(
            CareEvent.id == kwargs["source_event_id"],
            CareEvent.person_id == person_id,
        ).one()
        assert evidence_id in (persisted.evidence_ids or [])
        calls.append({"person_id": person_id, **kwargs})
        return {"stages": {"reconciliation": "staged_in_caller_transaction"}}

    monkeypatch.setattr(api_v1, "execute_care_continuity_reconciliation", coordinator_spy)
    response = client.post(
        "/api/v1/events",
        headers={"Authorization": f"Bearer {created['access_token']}"},
        json={
            "person_id": created["person"]["id"],
            "event_type": "care_observation",
            "occurred_at": "2026-11-20T10:15:00Z",
            "title": "Coordinated source event",
            "description": "The caregiver recorded a source-backed observation.",
            "evidence_ids": [evidence_id],
            "created_by_caregiver_id": created["caregiver"]["id"],
            "ingestion_key": "event-coordinator-20261120-001",
        },
    )

    assert response.status_code == 200, response.text
    assert len(calls) == 1
    assert calls[0]["person_id"] == created["person"]["id"]
    assert calls[0]["workflow"] == "care_event_recorded"
    # Do not force event author == evidence uploader: shared care records may
    # legitimately link sources contributed by different caregivers.
    assert "source_caregiver_id" not in calls[0]
    assert calls[0]["source_event_id"] == response.json()["id"]
    assert calls[0]["source_evidence_ids"] == [evidence_id]
    assert calls[0]["reference_time"].isoformat() == "2026-11-20T10:15:00+00:00"


def test_temporal_identifier_routes_never_resolve_foreign_facts_before_session_scope():
    client = TestClient(app)
    owner = create_session(client, "Temporal identifier owner")
    other = create_session(client, "Temporal identifier foreign owner")

    def create_fact(session, subject):
        response = client.post(
            "/api/v1/temporal/facts",
            headers={"Authorization": f"Bearer {session['access_token']}"},
            json={
                "person_id": session["person"]["id"],
                "subject_type": "care_event",
                "subject_id": subject,
                "evidence_ids": [],
            },
        )
        assert response.status_code == 200, response.text
        return response.json()["id"]

    owner_fact = create_fact(owner, "owner-fact")
    foreign_fact = create_fact(other, "foreign-fact")
    foreign_headers = {"Authorization": f"Bearer {other['access_token']}"}

    # A foreign resource ID must be indistinguishable from a missing ID.
    for method, path, kwargs in [
        ("patch", f"/api/v1/temporal/facts/{owner_fact}", {"json": {"evidence_ids": []}}),
        ("post", f"/api/v1/temporal/facts/{owner_fact}/supersede", {"params": {"new_fact_id": foreign_fact}}),
        ("get", "/api/v1/temporal/check-conflict", {"params": {"fact_a_id": owner_fact, "fact_b_id": foreign_fact}}),
        ("get", f"/api/v1/temporal/duration/{owner_fact}", {}),
        ("get", f"/api/v1/temporal/status/{owner_fact}", {}),
    ]:
        response = getattr(client, method)(path, headers=foreign_headers, **kwargs)
        assert response.status_code == 404, f"{method.upper()} {path}: {response.status_code} {response.text}"

    # The owning caregiver retains access after the identifier-first paths are scoped.
    owner_headers = {"Authorization": f"Bearer {owner['access_token']}"}
    response = client.get(f"/api/v1/temporal/status/{owner_fact}", headers=owner_headers)
    assert response.status_code == 200, response.text



def test_postgres_login_throttle_bucket_serializes_concurrent_attempt_increments():
    """The unique-key upsert plus row lock must not lose concurrent failures."""
    from app.api.accounts import _get_or_create_locked_attempt_limit
    from app.models.identity_security import LoginAttemptLimit

    key_hash = hashlib.sha256(("concurrent-throttle:" + uuid.uuid4().hex).encode()).hexdigest()
    workers = 8
    barrier = Barrier(workers)
    now = datetime.now(timezone.utc)

    def record_failed_attempt(_index):
        db = TestSessionLocal()
        try:
            barrier.wait(timeout=15)
            limit = _get_or_create_locked_attempt_limit(db, key_hash, now)
            limit.attempts = int(limit.attempts or 0) + 1
            limit.updated_at = datetime.now(timezone.utc)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(record_failed_attempt, range(workers)))

    verification = TestSessionLocal()
    try:
        rows = verification.query(LoginAttemptLimit).filter_by(key_hash=key_hash).all()
        assert len(rows) == 1
        assert rows[0].attempts == workers
    finally:
        verification.close()


def test_concurrent_recovery_code_rotations_leave_exactly_one_unused_code():
    """Account-row locking must serialize rotations, including the empty-set race."""
    import hashlib
    from app.models.caregiver_account import CaregiverAccount
    from app.models.identity_security import RecoveryCodeSet

    client = TestClient(app)
    session = create_session(client, "Recovery rotation recipient")
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    created = client.post(
        "/api/v1/accounts",
        headers=headers,
        json={
            "email": "concurrent-recovery-rotation@example.test",
            "password": "concurrent-recovery-password-123",
        },
    )
    assert created.status_code == 201, created.text
    account_id = created.json()["account"]["id"]
    barrier = Barrier(2)

    def rotate_once(_index):
        worker_client = TestClient(app)
        barrier.wait(timeout=10)
        return worker_client.post("/api/v1/accounts/recovery-code", headers=headers)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(rotate_once, range(2)))

    assert [response.status_code for response in responses] == [200, 200], [
        (response.status_code, response.text) for response in responses
    ]
    returned_hashes = {
        hashlib.sha256(response.json()["recovery_code"].encode("utf-8")).hexdigest()
        for response in responses
    }

    db = TestSessionLocal()
    try:
        account = db.query(CaregiverAccount).filter_by(id=account_id).one()
        active_codes = db.query(RecoveryCodeSet).filter(
            RecoveryCodeSet.account_id == account.id,
            RecoveryCodeSet.used_at.is_(None),
        ).all()
        assert len(active_codes) == 1
        assert active_codes[0].code_hash in returned_hashes
    finally:
        db.close()
