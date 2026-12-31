"""Real PostgreSQL correction receipt and retry contract.

The test uses the migrated PostgreSQL schema and real HTTP middleware/routes.
Only the expensive downstream coordinator is fault-injected: the first attempt
fails after the correction receipt commits; the retry must recover that same
receipt, not create another correction.
"""
from datetime import datetime, timedelta, timezone
import os
import hashlib
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

import pytest

from app.api import v1 as api_v1
from app.main import app
from app.models.anonymous_session import AnonymousSession
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.care import CareEvent, Caregiver, Correction, Person
from app.models.care_continuity import CareAssertion, CareRecordRelationship, CareContinuityExecutionReceipt
from app.models.open_loop import OpenLoopRecord, OpenLoopEvent

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="requires the real PostgreSQL integration database",
)


def test_postgres_correction_receipt_is_durable_idempotent_retryable_and_scoped(monkeypatch):
    from app.services.learning import LearningEngine

    # The test runner supplies DATABASE_URL; use the same migrated PostgreSQL
    # database as the other integration checks.
    import os
    database_url = os.environ["DATABASE_URL"]
    if database_url.startswith("postgresql+psycopg://"):
        database_url = database_url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    suffix = uuid.uuid4().hex[:8]
    person_id = f"cpg-person-{suffix}"
    caregiver_id = f"cpg-caregiver-{suffix}"
    foreign_person_id = f"cpg-other-person-{suffix}"
    foreign_caregiver_id = f"cpg-other-caregiver-{suffix}"
    event_id = f"cpg-event-{suffix}"
    timeout_event_id = f"cpg-timeout-event-{suffix}"
    raw_token = f"correction-pg-token-{uuid.uuid4().hex}"
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    calls = {"reconciliation": 0}

    def fail_first_reconciliation(*args, **kwargs):
        calls["reconciliation"] += 1
        if calls["reconciliation"] == 1:
            # An empty/ambiguous result must not be mistaken for a committed
            # reconciliation merely because no explicit failure stage exists.
            return {"workflow": "care_record_correction", "stages": {}}
        return {
            "workflow": "care_record_correction",
            "stages": {"reconciliation": "completed_in_caller_transaction"},
            "transaction_owner": "caller",
        }

    # Keep this test focused on the persisted retry boundary. The correction
    # application itself is covered by the domain tests; this test proves the
    # HTTP/SQL transaction and recovery contract on PostgreSQL.
    monkeypatch.setattr(LearningEngine, "apply_correction", lambda self, correction, commit=True: None)
    monkeypatch.setattr(LearningEngine, "record_learning_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(LearningEngine, "after_save", lambda *args, **kwargs: None)
    monkeypatch.setattr(api_v1, "execute_care_continuity_reconciliation", fail_first_reconciliation)

    try:
        with Session() as db:
            db.add_all([
                Person(id=person_id, name="Correction retry integration person"),
                Person(id=foreign_person_id, name="Foreign correction integration person"),
            ])
            db.flush()
            db.add_all([
                Caregiver(id=caregiver_id, name="Correction caregiver", relationship="family", person_id=person_id),
                Caregiver(id=foreign_caregiver_id, name="Foreign caregiver", relationship="family", person_id=foreign_person_id),
            ])
            db.flush()
            db.add(CaregiverAccessGrant(
                person_id=person_id,
                caregiver_id=caregiver_id,
                role="family",
                access_scope="full_record",
                status="active",
                permissions=["view_lcr", "add_evidence", "correct_records"],
            ))
            db.add(CareEvent(
                id=event_id,
                person_id=person_id,
                event_type="caregiver_report",
                status="recorded",
                occurred_at=datetime.now(timezone.utc),
                title="Original caregiver report",
                description="Original report text remains unchanged.",
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
            ))
            db.add(CareEvent(
                id=timeout_event_id,
                person_id=person_id,
                event_type="caregiver_report",
                status="recorded",
                occurred_at=datetime.now(timezone.utc) - timedelta(days=1),
                title="Commit-before-response timeout fixture",
                description="A separate source used to test a lost response after commit.",
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
            ))
            db.add(AnonymousSession(
                person_id=person_id,
                caregiver_id=caregiver_id,
                token_hash=token_hash,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            ))
            db.add(AnonymousSession(
                person_id=foreign_person_id,
                caregiver_id=foreign_caregiver_id,
                token_hash=hashlib.sha256((raw_token + "-foreign").encode("utf-8")).hexdigest(),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            ))
            db.commit()

        client = TestClient(app)
        headers = {"Authorization": f"Bearer {raw_token}"}
        payload = {
            "person_id": person_id,
            "caregiver_id": caregiver_id,
            "target_type": "care_event",
            "target_id": event_id,
            "original_text": "Original report text remains unchanged.",
            "corrected_text": "Caregiver clarifies that the original report was uncertain.",
            "reason": "Correction retry integration test",
            "idempotency_key": f"correction-pg-idempotency-{suffix}",
        }

        first = client.post("/api/v1/corrections", headers=headers, json=payload)
        assert first.status_code == 200, first.text
        first_body = first.json()
        correction_id = first_body["id"]
        assert first_body["processing_status"] == "pending"
        assert first_body["processing_attempts"] == 1
        assert first_body["care_continuity_execution"]["retry_required"] is True
        assert first_body["care_continuity_execution"]["stages"]["reconciliation"] == "pending"

        # Close/reopen the SQLAlchemy session: the pending state must be in
        # PostgreSQL, not merely attached to the request's ORM identity map.
        with Session() as db:
            persisted = db.query(Correction).filter(
                Correction.id == correction_id,
                Correction.person_id == person_id,
            ).one()
            assert persisted.processing_status == "pending"
            assert persisted.processing_attempts == 1
            assert persisted.next_retry_at is not None
            persisted.next_retry_at = datetime.now(timezone.utc) + timedelta(hours=1)
            original = db.query(CareEvent).filter(CareEvent.id == event_id).one()
            assert original.description == "Original report text remains unchanged."
            db.commit()

        # An identical POST is idempotent but must not bypass the persisted
        # backoff. The explicit retry endpoint is the deliberate override.
        pending_replay = client.post("/api/v1/corrections", headers=headers, json=payload)
        assert pending_replay.status_code == 200, pending_replay.text
        assert pending_replay.json()["processing_status"] == "pending"
        assert pending_replay.json()["processing_attempts"] == 1
        assert calls["reconciliation"] == 1

        retry = client.post(
            f"/api/v1/corrections/{person_id}/{correction_id}/retry",
            headers=headers,
        )
        assert retry.status_code == 200, retry.text
        retry_body = retry.json()
        assert retry_body["id"] == correction_id
        assert retry_body["processing_status"] == "completed"
        assert retry_body["processing_attempts"] == 2
        assert retry_body["processed_at"] is not None
        assert retry_body["care_continuity_execution"]["retry_required"] is False
        assert calls["reconciliation"] == 2

        # Replaying the same request returns the original correction and cannot
        # repeat reconciliation or create another correction row.
        replay = client.post("/api/v1/corrections", headers=headers, json=payload)
        assert replay.status_code == 200, replay.text
        assert replay.json()["id"] == correction_id
        assert replay.json()["processing_attempts"] == 2
        assert calls["reconciliation"] == 2

        # Simulate the client losing the HTTP response after PostgreSQL has
        # committed the correction and its completion receipt. A retry with the
        # same idempotency key must return that exact row without processing it
        # a second time or creating a second correction.
        timeout_payload = {
            **payload,
            "target_id": timeout_event_id,
            "original_text": "A separate source used to test a lost response after commit.",
            "corrected_text": "The caregiver clarifies the separate source after commit.",
            "reason": "Lost-response-after-commit integration test",
            "idempotency_key": f"correction-pg-timeout-{suffix}",
        }
        original_process = api_v1._process_persisted_correction
        timeout_calls = {"count": 0}

        def commit_then_lose_response(db, scoped_person_id, scoped_correction_id, **kwargs):
            result = original_process(db, scoped_person_id, scoped_correction_id, **kwargs)
            timeout_calls["count"] += 1
            raise TimeoutError("simulated client-visible timeout after durable commit")

        monkeypatch.setattr(api_v1, "_process_persisted_correction", commit_then_lose_response)
        lost_response_client = TestClient(app, raise_server_exceptions=False)
        lost_response = lost_response_client.post(
            "/api/v1/corrections", headers=headers, json=timeout_payload,
        )
        assert lost_response.status_code == 500, lost_response.text
        assert timeout_calls["count"] == 1

        with Session() as db:
            committed_after_timeout = db.query(Correction).filter(
                Correction.person_id == person_id,
                Correction.idempotency_key == timeout_payload["idempotency_key"],
            ).one()
            assert committed_after_timeout.processing_status == "completed"
            timeout_correction_id = committed_after_timeout.id

        monkeypatch.setattr(api_v1, "_process_persisted_correction", original_process)
        after_timeout_retry = client.post(
            "/api/v1/corrections", headers=headers, json=timeout_payload,
        )
        assert after_timeout_retry.status_code == 200, after_timeout_retry.text
        assert after_timeout_retry.json()["id"] == timeout_correction_id
        assert after_timeout_retry.json()["processing_status"] == "completed"
        assert timeout_calls["count"] == 1

        changed_payload = {**payload, "corrected_text": "Different correction text."}
        conflict = client.post("/api/v1/corrections", headers=headers, json=changed_payload)
        assert conflict.status_code == 409, conflict.text

        # A different caregiver/person capability cannot inspect or retry this
        # correction, even when it knows the correction and person identifiers.
        foreign_token = raw_token + "-foreign"
        foreign_headers = {"Authorization": f"Bearer {foreign_token}"}
        foreign_read = client.get(f"/api/v1/corrections/{person_id}", headers=foreign_headers)
        assert foreign_read.status_code == 403, foreign_read.text
        foreign_retry = client.post(
            f"/api/v1/corrections/{person_id}/{correction_id}/retry",
            headers=foreign_headers,
        )
        assert foreign_retry.status_code == 403, foreign_retry.text

        with Session() as db:
            rows = db.query(Correction).filter(Correction.person_id == person_id).all()
            assert len(rows) == 2
            assert {row.id for row in rows} == {correction_id, timeout_correction_id}
            assert all(row.processing_status == "completed" for row in rows)
            assert db.query(CareEvent).filter(
                CareEvent.id == event_id,
                CareEvent.description == "Original report text remains unchanged.",
            ).count() == 1
    finally:
        with Session() as db:
            db.execute(text("SET LOCAL solenos.privacy_erasure = 'on'"))
            db.query(Correction).filter(Correction.person_id == person_id).delete(synchronize_session=False)
            db.query(CareEvent).filter(CareEvent.id.in_([event_id, timeout_event_id])).delete(synchronize_session=False)
            db.query(AnonymousSession).filter(AnonymousSession.person_id.in_([person_id, foreign_person_id])).delete(synchronize_session=False)
            db.query(Caregiver).filter(Caregiver.person_id.in_([person_id, foreign_person_id])).delete(synchronize_session=False)
            # CareStateRevision is an append-only audit ledger with a restrictive
            # person FK. Keep these uniquely named CI fixture parents rather than
            # deleting a person and violating the immutable history contract.
            db.commit()
        engine.dispose()


def test_postgres_delta_replay_is_invalidated_by_a_later_correction():
    """Repeated identical input reuses one run; a later correction forces a new comparison."""
    from app.models.care_continuity import CareDeltaRun
    from app.models.anonymous_session import AnonymousSession
    from app.models.care import CareEvent, Caregiver, Correction, Person

    import os
    database_url = os.environ["DATABASE_URL"]
    if database_url.startswith("postgresql+psycopg://"):
        database_url = database_url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    suffix = uuid.uuid4().hex[:8]
    person_id = f"dpg-person-{suffix}"
    caregiver_id = f"dpg-caregiver-{suffix}"
    raw_token = f"delta-replay-token-{uuid.uuid4().hex}"
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    event_id = f"dpg-event-{suffix}"
    source_text = "Caregiver reports that overnight waking has increased."
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {raw_token}"}

    with Session() as db:
        db.add(Person(id=person_id, name="Delta replay integration person"))
        db.flush()
        db.add(Caregiver(
            id=caregiver_id,
            name="Delta replay caregiver",
            relationship="family",
            person_id=person_id,
        ))
        db.flush()
        db.add(CaregiverAccessGrant(
            person_id=person_id,
            caregiver_id=caregiver_id,
            role="family",
            access_scope="full_record",
            status="active",
            permissions=["view_lcr", "add_evidence", "correct_records"],
        ))
        event = CareEvent(
            id=event_id,
            person_id=person_id,
            event_type="caregiver_report",
            status="recorded",
            occurred_at=datetime.now(timezone.utc) - timedelta(days=1),
            title="Overnight waking report",
            description=source_text,
            evidence_ids=[],
            created_by_caregiver_id=caregiver_id,
        )
        db.add(event)
        db.add(AnonymousSession(
            person_id=person_id,
            caregiver_id=caregiver_id,
            token_hash=token_hash,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        ))
        db.commit()
        event_date = event.occurred_at.isoformat()

    payload = {
        "person_id": person_id,
        "event_date": event_date,
        "source": "postgres_longitudinal_replay_acceptance",
        "content": source_text,
        "source_event_id": event_id,
        "evidence_ids": [],
        "persist": True,
    }
    first = client.post("/api/v1/care-delta/reconcile", headers=headers, json=payload)
    assert first.status_code == 200, first.text
    first_id = first.json()["provenance"]["delta_run_id"]

    replay = client.post("/api/v1/care-delta/reconcile", headers=headers, json=payload)
    assert replay.status_code == 200, replay.text
    assert replay.json()["provenance"]["delta_run_id"] == first_id

    with Session() as db:
        assert db.query(CareDeltaRun).filter(
            CareDeltaRun.person_id == person_id,
            CareDeltaRun.source_event_id == event_id,
            CareDeltaRun.source == payload["source"],
        ).count() == 1

    correction = client.post("/api/v1/corrections", headers=headers, json={
        "person_id": person_id,
        "caregiver_id": caregiver_id,
        "target_type": "care_event",
        "target_id": event_id,
        "original_text": source_text,
        "corrected_text": "Caregiver corrects the report: the frequency was not confirmed.",
        "reason": "Later clarification of the original report.",
        "idempotency_key": f"delta-replay-correction-{suffix}",
    })
    assert correction.status_code == 200, correction.text
    assert correction.json()["processing_status"] == "completed"

    # The correction is append-only: original source text remains intact. Its
    # revision changes the comparison basis, so the earlier Delta run is stale.
    runs_response = client.get(f"/api/v1/care-delta/runs/{person_id}", headers=headers)
    assert runs_response.status_code == 200, runs_response.text
    prior = next(item for item in runs_response.json() if item["id"] == first_id)
    assert prior["source_freshness"]["status"] == "stale"
    assert prior["source_freshness"]["changed_context_count"] > 0

    refreshed = client.post("/api/v1/care-delta/reconcile", headers=headers, json=payload)
    assert refreshed.status_code == 200, refreshed.text
    second_id = refreshed.json()["provenance"]["delta_run_id"]
    assert second_id != first_id, "a corrected care record must not reuse a Delta run from the earlier comparison basis"

    with Session() as db:
        assert db.query(CareDeltaRun).filter(
            CareDeltaRun.person_id == person_id,
            CareDeltaRun.source_event_id == event_id,
            CareDeltaRun.source == payload["source"],
        ).count() == 2
        original = db.query(CareEvent).filter(CareEvent.id == event_id).one()
        assert original.description == source_text
        assert db.query(Correction).filter(
            Correction.person_id == person_id,
            Correction.target_id == event_id,
        ).count() == 1
    engine.dispose()


def test_postgres_correction_recovery_loop_reclaims_pending_and_expired_processing_rows(monkeypatch):
    """A fresh app worker can recover durable correction receipts after restart."""
    from app.main import process_pending_corrections_once
    from app.services.learning import LearningEngine

    database_url = os.environ["DATABASE_URL"]
    if database_url.startswith("postgresql+psycopg://"):
        database_url = database_url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    person_id = f"recover-person-{suffix}"
    caregiver_id = f"recover-caregiver-{suffix}"
    pending_id = f"recover-pending-{suffix}"
    stale_id = f"recover-stale-{suffix}"
    old_time = datetime(2000, 1, 1, tzinfo=timezone.utc)

    monkeypatch.setattr(LearningEngine, "apply_correction", lambda self, correction, commit=True: None)
    monkeypatch.setattr(LearningEngine, "record_learning_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(LearningEngine, "after_save", lambda *args, **kwargs: None)
    monkeypatch.setattr(api_v1, "_reassess_correction_follow_ups", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        api_v1,
        "execute_care_continuity_reconciliation",
        lambda *args, **kwargs: {
            "workflow": "care_record_correction",
            "stages": {"reconciliation": "completed_in_caller_transaction"},
            "transaction_owner": "caller",
        },
    )

    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Correction recovery integration person"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id,
                name="Correction recovery caregiver",
                relationship="family",
                person_id=person_id,
            ))
            db.flush()
            db.add_all([
                Correction(
                    id=pending_id,
                    person_id=person_id,
                    target_type="care_event",
                    target_id="pending-target",
                    original_text="Pending original",
                    corrected_text="Pending corrected",
                    reason="Recovery test",
                    caregiver_id=caregiver_id,
                    idempotency_key=f"pending-{suffix}",
                    request_sha256=hashlib.sha256(f"pending-{suffix}".encode()).hexdigest(),
                    processing_status="pending",
                    processing_attempts=0,
                    next_retry_at=old_time,
                    created_at=old_time,
                    care_continuity_execution={"status": "pending", "retry_required": True},
                ),
                Correction(
                    id=stale_id,
                    person_id=person_id,
                    target_type="care_event",
                    target_id="stale-target",
                    original_text="Stale original",
                    corrected_text="Stale corrected",
                    reason="Recovery test",
                    caregiver_id=caregiver_id,
                    idempotency_key=f"stale-{suffix}",
                    request_sha256=hashlib.sha256(f"stale-{suffix}".encode()).hexdigest(),
                    processing_status="processing",
                    processing_attempts=1,
                    processing_started_at=old_time,
                    created_at=old_time,
                    care_continuity_execution={"status": "processing", "retry_required": True},
                ),
            ])
            db.commit()

        # This opens fresh database sessions and exercises the same recovery
        # entry point used by the application's lifespan worker after restart.
        result = process_pending_corrections_once(batch_size=1)
        assert result == {"examined": 2, "completed": 2, "pending": 0, "failed": 0}

        with Session() as db:
            pending = db.query(Correction).filter_by(id=pending_id, person_id=person_id).one()
            stale = db.query(Correction).filter_by(id=stale_id, person_id=person_id).one()
            assert pending.processing_status == "completed"
            assert pending.processing_attempts == 1
            assert pending.processed_at is not None
            assert stale.processing_status == "completed"
            assert stale.processing_attempts == 2
            assert stale.processed_at is not None
    finally:
        with Session() as db:
            db.execute(text("SET LOCAL solenos.privacy_erasure = 'on'"))
            db.query(Correction).filter(Correction.id.in_([pending_id, stale_id])).delete(synchronize_session=False)
            db.query(Caregiver).filter_by(id=caregiver_id).delete(synchronize_session=False)
            # Person creation appends an immutable CareStateRevision row. Keep
            # this uniquely named CI fixture parent rather than deleting it
            # and violating the append-only history foreign key.
            db.commit()
        engine.dispose()



def test_postgres_real_care_event_correction_recovery_preserves_one_append_only_link():
    """Exercise the real correction domain and reconciliation path on PostgreSQL."""
    from app.models.care_continuity import CareRecordRelationship

    database_url = os.environ["DATABASE_URL"]
    if database_url.startswith("postgresql+psycopg://"):
        database_url = database_url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    suffix = uuid.uuid4().hex[:8]
    person_id = f"realcorr-person-{suffix}"
    caregiver_id = f"realcorr-caregiver-{suffix}"
    event_id = f"realcorr-event-{suffix}"
    raw_token = f"real-correction-token-{uuid.uuid4().hex}"
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    original_text = "Caregiver reports that Mum seemed unusually tired this afternoon."

    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Real correction integration person"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id,
                name="Real correction caregiver",
                relationship="family",
                person_id=person_id,
            ))
            db.flush()
            db.add(CaregiverAccessGrant(
                person_id=person_id,
                caregiver_id=caregiver_id,
                role="family",
                access_scope="full_record",
                status="active",
                permissions=["view_lcr", "add_evidence", "correct_records"],
            ))
            db.add(CareEvent(
                id=event_id,
                person_id=person_id,
                event_type="caregiver_report",
                status="recorded",
                occurred_at=datetime.now(timezone.utc),
                title="Afternoon tiredness report",
                description=original_text,
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
            ))
            db.add(AnonymousSession(
                person_id=person_id,
                caregiver_id=caregiver_id,
                token_hash=token_hash,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            ))
            db.commit()

        client = TestClient(app)
        headers = {"Authorization": f"Bearer {raw_token}"}
        payload = {
            "person_id": person_id,
            "caregiver_id": caregiver_id,
            "target_type": "care_event",
            "target_id": event_id,
            "original_text": original_text,
            "corrected_text": "Caregiver clarifies that tiredness was only a possibility and was not confirmed.",
            "reason": "The first description overstated what the caregiver observed.",
            "idempotency_key": f"real-correction-{suffix}",
        }

        response = client.post("/api/v1/corrections", headers=headers, json=payload)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["processing_status"] == "completed", body
        correction_id = body["id"]

        # A fresh database session proves that the source was retained and the
        # correction relationship was committed with the completed receipt.
        with Session() as db:
            original = db.query(CareEvent).filter(
                CareEvent.id == event_id,
                CareEvent.person_id == person_id,
            ).one()
            assert original.description == original_text
            links = db.query(CareRecordRelationship).filter(
                CareRecordRelationship.person_id == person_id,
                CareRecordRelationship.source_type == "correction",
                CareRecordRelationship.source_id == correction_id,
                CareRecordRelationship.relationship_type == "corrects",
                CareRecordRelationship.target_type == "care_event",
                CareRecordRelationship.target_id == event_id,
            ).all()
            assert len(links) == 1
            receipt = db.query(Correction).filter(
                Correction.id == correction_id,
                Correction.person_id == person_id,
            ).one()
            assert receipt.processing_status == "completed"
            assert receipt.processing_attempts == 1

        # The ORM boundary must reject the same mutation before SQL is sent.
        # This is distinct from the PostgreSQL trigger check below: both paths
        # are required because ordinary application writes use SQLAlchemy while
        # bulk SQL / alternate writers bypass mapper events.
        with Session() as db:
            persisted = db.query(Correction).filter(
                Correction.id == correction_id,
                Correction.person_id == person_id,
            ).one()
            persisted.corrected_text = "Attempted ORM rewrite"
            with pytest.raises(ValueError, match="Correction source payload and attribution are immutable"):
                db.flush()
            db.rollback()

        # The retry worker may update processing metadata, but it must never
        # rewrite the caregiver's original wording, target or attribution.
        with Session() as db:
            with pytest.raises(DBAPIError, match="correction source payload is immutable"):
                with db.begin_nested():
                    db.execute(
                        text("UPDATE corrections SET corrected_text = :value WHERE id = :id"),
                        {"value": "Attempted silent rewrite", "id": correction_id},
                    )
            persisted = db.query(Correction).filter(
                Correction.id == correction_id,
                Correction.person_id == person_id,
            ).one()
            assert persisted.corrected_text == payload["corrected_text"]
            assert persisted.processing_status == "completed"

        # Ordinary ORM and direct SQL deletion must both fail. The reviewed
        # privacy-erasure transaction has a separate, transaction-local gate.
        with Session() as db:
            persisted = db.query(Correction).filter(
                Correction.id == correction_id,
                Correction.person_id == person_id,
            ).one()
            db.delete(persisted)
            with pytest.raises(ValueError, match="Correction history is immutable"):
                db.flush()
            db.rollback()

        with Session() as db:
            with pytest.raises(DBAPIError, match="correction history is immutable"):
                with db.begin_nested():
                    db.execute(
                        text("TRUNCATE TABLE corrections CASCADE"),
                    )
            assert db.query(Correction).filter(
                Correction.person_id == person_id,
                Correction.id == correction_id,
            ).count() == 1, "the rejected TRUNCATE must leave original correction history intact"

        # An identical replay must not repeat domain effects or create another
        # correction receipt / relationship.
        replay = client.post("/api/v1/corrections", headers=headers, json=payload)
        assert replay.status_code == 200, replay.text
        assert replay.json()["id"] == correction_id
        assert replay.json()["processing_attempts"] == 1
        with Session() as db:
            assert db.query(Correction).filter(
                Correction.person_id == person_id,
                Correction.idempotency_key == payload["idempotency_key"],
            ).count() == 1
            assert db.query(CareRecordRelationship).filter(
                CareRecordRelationship.person_id == person_id,
                CareRecordRelationship.source_type == "correction",
                CareRecordRelationship.source_id == correction_id,
                CareRecordRelationship.relationship_type == "corrects",
                CareRecordRelationship.target_type == "care_event",
                CareRecordRelationship.target_id == event_id,
            ).count() == 1
    finally:
        # Care-state revisions are append-only and may reference this person;
        # retain the uniquely scoped parent rows rather than deleting history.
        engine.dispose()


def test_postgres_real_care_assertion_correction_recovers_expired_lease_without_duplicate_domain_writes(monkeypatch):
    """Run the real correction domain and coordinator, then recover an expired lease."""
    from app.main import process_pending_corrections_once

    database_url = os.environ["DATABASE_URL"]
    if database_url.startswith("postgresql+psycopg://"):
        database_url = database_url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    suffix = uuid.uuid4().hex[:8]
    person_id = f"real-correction-person-{suffix}"
    caregiver_id = f"real-correction-caregiver-{suffix}"
    assertion_id = f"real-correction-assertion-{suffix}"
    raw_token = f"real-correction-token-{uuid.uuid4().hex}"
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    idempotency_key = f"real-assertion-correction-{suffix}"

    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Real correction integration person"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id,
                name="Real correction integration caregiver",
                relationship="family",
                person_id=person_id,
            ))
            db.flush()
            db.add(CaregiverAccessGrant(
                person_id=person_id,
                caregiver_id=caregiver_id,
                role="family",
                access_scope="full_record",
                status="active",
                permissions=["view_lcr", "add_evidence", "correct_records"],
            ))
            db.add(CareAssertion(
                id=assertion_id,
                person_id=person_id,
                subject_type="symptom",
                subject_id="sleep",
                field="symptom_reported_state",
                assertion_kind="time_bound_observation",
                asserted_value="sleep was poor every night",
                source_label="Caregiver report",
                source_text="Caregiver reported poor sleep each night.",
                evidence_ids=[],
                assertion_status="accepted",
                epistemic_state="reported",
                created_by_caregiver_id=caregiver_id,
                updated_by_caregiver_id=caregiver_id,
            ))
            follow_up_id = f"real-correction-follow-up-{suffix}"
            db.add(OpenLoopRecord(
                id=follow_up_id,
                person_id=person_id,
                caregiver_id=caregiver_id,
                loop_type="unresolved_concern",
                title="Check the reported sleep pattern",
                description="A follow-up created from the original sleep report.",
                status="open",
                dependency_review_required=False,
                dependency_blocked=False,
                outcome_status="outcome_unknown",
                source_type="care_assertion",
                source_id=assertion_id,
                source_fingerprint=hashlib.sha256(
                    f"{person_id}:{assertion_id}:sleep-follow-up".encode("utf-8")
                ).hexdigest(),
                evidence=[{"kind": "caregiver_report", "text": "Check the sleep report."}],
                uncertainty="unknown",
                missing_information=[],
                options=[],
                request_text="Check whether the sleep report is accurate.",
                response_evidence=[],
                action_evidence=[],
                outcome_evidence=[],
                priority="normal",
                priority_reasons=[],
                closure_evidence=[],
                version=1,
            ))
            db.flush()
            # This is an explicit typed dependency, not a text/similarity guess:
            # the follow-up consumes the assertion that is about to be corrected.
            db.add(CareRecordRelationship(
                person_id=person_id,
                source_type="open_loop_record",
                source_id=follow_up_id,
                relationship_type="depends_on",
                target_type="care_assertion",
                target_id=assertion_id,
                provenance="Follow-up was created from this caregiver-reported sleep information.",
                created_by_caregiver_id=caregiver_id,
            ))
            db.add(AnonymousSession(
                person_id=person_id,
                caregiver_id=caregiver_id,
                token_hash=token_hash,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            ))
            db.commit()

        client = TestClient(app)
        headers = {"Authorization": f"Bearer {raw_token}"}
        payload = {
            "person_id": person_id,
            "caregiver_id": caregiver_id,
            "target_type": "care_assertion",
            "target_id": assertion_id,
            "original_text": "sleep was poor every night",
            "corrected_text": "sleep was disrupted only on Tuesday",
            "reason": "The original report overstated the frequency.",
            "idempotency_key": idempotency_key,
        }
        stale_response = client.post(
            "/api/v1/corrections",
            headers=headers,
            json={
                **payload,
                "original_text": "sleep was poor most nights",
                "idempotency_key": f"{idempotency_key}-stale",
            },
        )
        assert stale_response.status_code == 409, stale_response.text
        with Session() as db:
            assert db.query(Correction).filter_by(
                person_id=person_id,
                idempotency_key=f"{idempotency_key}-stale",
            ).count() == 0
            unchanged_assertion = db.query(CareAssertion).filter_by(
                id=assertion_id, person_id=person_id,
            ).one()
            assert unchanged_assertion.assertion_status == "accepted"
            assert unchanged_assertion.asserted_value == payload["original_text"]

        response = client.post("/api/v1/corrections", headers=headers, json=payload)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["processing_status"] == "completed", body
        correction_id = body["id"]

        with Session() as db:
            original = db.query(CareAssertion).filter_by(
                id=assertion_id, person_id=person_id,
            ).one()
            assert original.assertion_status == "superseded"
            replacement_links = db.query(CareRecordRelationship).filter_by(
                person_id=person_id,
                source_type="correction",
                source_id=correction_id,
                relationship_type="corrects",
                target_type="care_assertion",
            ).all()
            assert len(replacement_links) == 1
            replacement_id = replacement_links[0].target_id
            replacement = db.query(CareAssertion).filter_by(
                id=replacement_id, person_id=person_id,
            ).one()
            assert replacement.asserted_value == payload["corrected_text"]
            assert replacement.assertion_status == "reported"
            assert replacement.epistemic_state == "reported"
            assert replacement.evidence_ids == []
            assert db.query(CareRecordRelationship).filter_by(
                person_id=person_id,
                source_type="care_assertion",
                source_id=assertion_id,
                relationship_type="superseded_by",
                target_type="care_assertion",
                target_id=replacement_id,
            ).count() == 1
            invalidated_follow_up = db.query(OpenLoopRecord).filter_by(
                id=follow_up_id, person_id=person_id,
            ).one()
            assert invalidated_follow_up.status == "open"
            assert invalidated_follow_up.dependency_review_required is True
            assert db.query(OpenLoopEvent).filter_by(
                loop_id=follow_up_id,
                person_id=person_id,
                event_type="source_dependency_corrected",
            ).count() == 1
            assert db.query(Correction).filter_by(
                id=correction_id, person_id=person_id,
            ).count() == 1
            execution_receipts = db.query(CareContinuityExecutionReceipt).filter_by(
                person_id=person_id,
            ).all()
            assert len(execution_receipts) == 1, [
                (item.workflow, item.status, item.source_refs)
                for item in execution_receipts
            ]
            assert execution_receipts[0].workflow == "care_record_correction"

            # Simulate a worker process dying after it claimed the correction.
            # The durable receipt is now eligible for recovery after its lease.
            persisted = db.query(Correction).filter_by(
                id=correction_id, person_id=person_id,
            ).with_for_update().one()
            persisted.processing_status = "processing"
            persisted.processing_started_at = datetime.now(timezone.utc) - timedelta(minutes=11)
            persisted.next_retry_at = None
            db.commit()

        recovery = process_pending_corrections_once(batch_size=100)
        assert recovery["examined"] >= 1, recovery
        assert recovery["completed"] >= 1, recovery

        with Session() as db:
            original = db.query(CareAssertion).filter_by(
                id=assertion_id, person_id=person_id,
            ).one()
            replacement = db.query(CareAssertion).filter_by(
                id=replacement_id, person_id=person_id,
            ).one()
            assert original.assertion_status == "superseded"
            assert replacement.asserted_value == payload["corrected_text"]
            assert db.query(CareAssertion).filter(
                CareAssertion.person_id == person_id,
                CareAssertion.subject_type == "symptom",
                CareAssertion.subject_id == "sleep",
            ).count() == 2
            assert db.query(CareRecordRelationship).filter_by(
                person_id=person_id,
                source_type="correction",
                source_id=correction_id,
                relationship_type="corrects",
                target_type="care_assertion",
            ).count() == 1
            assert db.query(CareRecordRelationship).filter_by(
                person_id=person_id,
                source_type="care_assertion",
                source_id=assertion_id,
                relationship_type="superseded_by",
                target_type="care_assertion",
                target_id=replacement_id,
            ).count() == 1
            persisted = db.query(Correction).filter_by(
                id=correction_id, person_id=person_id,
            ).one()
            assert persisted.processing_status == "completed"
            assert persisted.processing_attempts == 2

            # A new database session builds the same authoritative LCR context
            # consumed by Companion. The replacement remains a reported claim;
            # the superseded wording is retained only as historical lineage.
            from app.services.unified_lcr_retrieval import build_unified_lcr_context
            companion_context = build_unified_lcr_context(
                db,
                person_id,
                caregiver_id,
                query="sleep",
                limit_per_source=50,
            )
            assertion_items = companion_context["sources"]["assertions"]["items"]
            original_context = next(
                item for item in assertion_items if item["id"] == assertion_id
            )
            replacement_context = next(
                item for item in assertion_items if item["id"] == replacement_id
            )
            assert original_context["assertion_status"] == "superseded"
            assert replacement_context["assertion_status"] == "reported"
            assert replacement_context["asserted_value"] == payload["corrected_text"]
            assert replacement_context["epistemic_state"] == "reported"

        # The authenticated Care Record API must expose the same corrected
        # projection, not just the Companion retrieval helper.
        current_care = client.get(
            "/api/v1/care-continuity/current-care?limit_per_source=50&source=assertions",
            headers=headers,
        )
        assert current_care.status_code == 200, current_care.text
        current_items = current_care.json()["items"]
        old_projection = next(item for item in current_items if item["id"] == assertion_id)
        new_projection = next(item for item in current_items if item["id"] == replacement_id)
        assert old_projection["assertion_status"] == "superseded"
        assert old_projection["information_status"] != "caregiver_reviewed_report"
        assert new_projection["asserted_value"] == payload["corrected_text"]
        assert new_projection["epistemic_state"] == "reported"

        follow_up_response = client.get(
            f"/api/v1/open-loops/{follow_up_id}",
            headers=headers,
        )
        assert follow_up_response.status_code == 200, follow_up_response.text
        follow_up_projection = follow_up_response.json()["loop"]
        assert follow_up_projection["status"] == "open"
        assert follow_up_projection["dependency_review_required"] is True

        timeline = client.get(
            "/api/v1/daily-care/intelligence/history?limit=100&offset=0",
            headers=headers,
        )
        assert timeline.status_code == 200, timeline.text
        timeline_correction = next(
            item for item in timeline.json()["records"]
            if item["source_type"] == "correction" and item["source_id"] == correction_id
        )
        assert timeline_correction["target_type"] == "care_assertion"
        assert timeline_correction["target_id"] == assertion_id
        assert timeline_correction["original_text"] == payload["original_text"]
        assert timeline_correction["corrected_text"] == payload["corrected_text"]

        # Exercise the real authenticated Companion HTTP route after recovery.
        # Only model inference is deterministic/fake; retrieval, authorization,
        # context assembly, source selection and response persistence are real.
        from app.api import collaboration
        captured_prompts = []

        def deterministic_companion_reply(
            request_id, model, messages, options, retrieval_duration_ms,
            audit_context=None,
        ):
            captured_prompts.append(messages)
            return "The saved report says sleep was disrupted only on Tuesday."

        monkeypatch.setattr(
            collaboration,
            "_run_companion_inference_with_metrics",
            deterministic_companion_reply,
        )
        monkeypatch.setattr(
            collaboration,
            "_ollama_url",
            lambda: ("http://ollama.test", "qwen-test"),
        )
        companion_response = client.post(
            "/api/v1/conversation/message",
            headers=headers,
            json={
                "person_id": person_id,
                "text": "What does the Care Record say about sleep?",
                "client_turn_id": str(uuid.uuid4()),
            },
        )
        assert companion_response.status_code == 200, companion_response.text
        companion_body = companion_response.json()
        assert replacement_id in companion_body.get("source_assertion_ids", [])
        assert companion_body["written_to_lcr"] is False
        assert captured_prompts
        prompt_text = "\\n".join(
            str(message.get("content", "")) for message in captured_prompts[-1]
        )
        assert payload["corrected_text"] in prompt_text
    finally:
        # The immutable care-state revision and dependency audit ledgers retain
        # their synthetic parent scope by design; no production data is touched.
        engine.dispose()
