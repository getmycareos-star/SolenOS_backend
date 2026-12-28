import os
import uuid
from datetime import datetime, timezone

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
    admin_engin
…[1 chars truncated — re-run with head/grep/tail for full output]…
outside_its_person_scope():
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
