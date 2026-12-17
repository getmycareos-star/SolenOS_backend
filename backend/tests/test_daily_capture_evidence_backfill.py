from types import SimpleNamespace
from unittest.mock import Mock
from datetime import datetime, timezone
import os
import uuid
from urllib.parse import urlparse

import pytest
from sqlalchemy import create_engine, delete, insert, inspect
from sqlalchemy.orm import sessionmaker

from app.models.care import CareEvent, Caregiver, Evidence, Person
from app.services.daily_capture_evidence_backfill import backfill_daily_capture_evidence


class Query:
    def __init__(self, rows=None, count=None):
        self.rows = list(rows or [])
        self.count_value = len(self.rows) if count is None else count
        self.limit_value = None
        self.lock_options = None

    def filter(self, *args):
        return self

    def count(self):
        return self.count_value

    def order_by(self, *args):
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def with_for_update(self, **kwargs):
        self.lock_options = kwargs
        return self

    def all(self):
        return self.rows[:self.limit_value] if self.limit_value is not None else self.rows

    def first(self):
        return self.rows[0] if self.rows else None


def _event():
    return SimpleNamespace(
        id="legacy-event-1",
        person_id="person-1",
        event_type="daily_care_entry",
        recorded_at=None,
        occurred_at=None,
        time_provenance="server_recorded_at",
        description="Caregiver reported that breakfast was eaten.",
        evidence_ids=[],
        created_by_caregiver_id="caregiver-1",
    )


def _db(event_rows, candidate_count=None):
    event_query = Query(event_rows, count=candidate_count)
    caregiver_query = Query([SimpleNamespace(id="caregiver-1", person_id="person-1")])
    evidence_query = Query([])
    db = Mock()
    db.query.side_effect = lambda model: (
        event_query if model is CareEvent
        else caregiver_query if model is Caregiver
        else evidence_query
    )
    db._event_query = event_query
    db._evidence_query = evidence_query
    return db


def test_backfill_apply_locks_source_events_and_persists_deterministic_evidence():
    event = _event()
    db = _db([event])

    result = backfill_daily_capture_evidence(db, apply=True)

    assert result["status"] == "completed"
    assert result["created"] == 1
    assert result["claimed_elsewhere"] == 0
    assert db._event_query.lock_options == {"skip_locked": True}
    evidence = next(call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], Evidence))
    assert evidence.person_id == "person-1"
    assert evidence.source_text == event.description
    assert evidence.ingestion_key == "legacy-daily-capture:legacy-event-1"
    assert event.evidence_ids == [evidence.id]
    db.commit.assert_called_once()
    db.rollback.assert_not_called()


def test_backfill_relinks_only_existing_evidence_with_matching_source_and_uploader():
    event = _event()
    existing = SimpleNamespace(
        id="existing-evidence-1",
        source_text=event.description,
        uploaded_by_caregiver_id=event.created_by_caregiver_id,
    )
    db = _db([event])
    db._evidence_query.rows = [existing]

    result = backfill_daily_capture_evidence(db, apply=True)

    assert result["relinked_existing"] == 1
    assert result["skipped_existing_key_conflict"] == 0
    assert event.evidence_ids == ["existing-evidence-1"]
    db.add.assert_not_called()
    db.commit.assert_called_once()


def test_backfill_refuses_existing_key_when_immutable_source_does_not_match():
    event = _event()
    existing = SimpleNamespace(
        id="conflicting-evidence-1",
        source_text="Different source text",
        uploaded_by_caregiver_id=event.created_by_caregiver_id,
    )
    db = _db([event])
    db._evidence_query.rows = [existing]

    result = backfill_daily_capture_evidence(db, apply=True)

    assert result["skipped_existing_key_conflict"] == 1
    assert result["relinked_existing"] == 0
    assert event.evidence_ids == []
    db.add.assert_not_called()
    db.commit.assert_called_once()


def test_backfill_refuses_existing_key_when_uploader_does_not_match():
    event = _event()
    existing = SimpleNamespace(
        id="foreign-uploader-evidence",
        source_text=event.description,
        uploaded_by_caregiver_id="different-caregiver",
    )
    db = _db([event])
    db._evidence_query.rows = [existing]

    result = backfill_daily_capture_evidence(db, apply=True)

    assert result["skipped_existing_key_conflict"] == 1
    assert event.evidence_ids == []
    db.add.assert_not_called()


def test_backfill_reports_when_all_candidate_events_are_locked_elsewhere():
    db = _db([], candidate_count=3)

    result = backfill_daily_capture_evidence(db, apply=True, limit=10)

    assert result["status"] == "work_claimed_elsewhere"
    assert result["candidate_count"] == 3
    assert result["scanned"] == 0
    assert result["claimed_elsewhere"] == 3
    assert db._event_query.lock_options == {"skip_locked": True}
    db.add.assert_not_called()
    db.commit.assert_called_once()


def test_backfill_does_not_guess_lock_contention_from_a_partial_limited_page():
    db = _db([_event()], candidate_count=15)

    result = backfill_daily_capture_evidence(db, apply=True, limit=10)

    assert result["scanned"] == 1
    assert result["claimed_elsewhere"] is None


def test_backfill_dry_run_never_locks_or_writes():
    db = _db([_event()])

    result = backfill_daily_capture_evidence(db, apply=False)

    assert result["mode"] == "dry_run"
    assert result["status"] == "completed"
    assert result["would_create"] == 1
    assert db._event_query.lock_options is None
    db.add.assert_not_called()
    db.commit.assert_not_called()
    db.rollback.assert_called_once()

def test_postgres_backfill_skips_locked_source_and_creates_one_evidence_after_release():
    database_url = os.getenv("DATABASE_URL")
    database_name = urlparse(database_url).path.rsplit("/", 1)[-1].lower() if database_url else ""
    if not database_url or not any(token in database_name for token in ("test", "benchmark")):
        pytest.skip("requires a disposable PostgreSQL test database")

    engine = create_engine(database_url, pool_pre_ping=True)
    if not inspect(engine).has_table("care_events") or not inspect(engine).has_table("evidence"):
        engine.dispose()
        pytest.skip("requires the migrated PostgreSQL care schema")
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"backfill-person-{suffix}"
    caregiver_id = f"backfill-caregiver-{suffix}"
    event_id = f"backfill-event-{suffix}"
    ingestion_key = f"legacy-daily-capture:{event_id}"[:128]

    try:
        with Session() as setup:
            setup.execute(insert(Person.__table__).values(
                id=person_id, name="Daily capture backfill test",
            ))
            setup.execute(insert(Caregiver.__table__).values(
                id=caregiver_id, name="Backfill test caregiver",
                relationship="family", person_id=person_id,
                timezone="UTC", timezone_configured=False,
            ))
            setup.execute(insert(CareEvent.__table__).values(
                id=event_id, person_id=person_id,
                event_type="daily_care_entry", status="recorded",
                occurred_at=datetime.now(timezone.utc),
                time_provenance="server_recorded_at",
                title="Legacy daily care entry",
                description="Caregiver reported a completed morning routine.",
                evidence_ids=[], created_by_caregiver_id=caregiver_id,
            ))
            setup.commit()

        with Session() as locker, Session() as worker:
            locked_event = locker.query(CareEvent).filter(
                CareEvent.id == event_id,
                CareEvent.person_id == person_id,
            ).with_for_update().first()
            assert locked_event is not None

            skipped = backfill_daily_capture_evidence(
                worker, apply=True, limit=10,
            )
            assert skipped["status"] == "work_claimed_elsewhere"
            assert skipped["scanned"] == 0
            assert skipped["claimed_elsewhere"] == 1
            locker.rollback()

        with Session() as worker:
            completed = backfill_daily_capture_evidence(
                worker, apply=True, limit=10,
            )
            assert completed["status"] == "completed"
            assert completed["created"] == 1

        with Session() as verify:
            event = verify.query(CareEvent).filter(CareEvent.id == event_id).one()
            assert len(event.evidence_ids or []) == 1
            evidence_rows = verify.query(Evidence).filter(
                Evidence.person_id == person_id,
                Evidence.ingestion_key == ingestion_key,
            ).all()
            assert len(evidence_rows) == 1
            assert evidence_rows[0].source_text == "Caregiver reported a completed morning routine."
    finally:
        with Session() as cleanup:
            cleanup.execute(delete(Evidence.__table__).where(Evidence.person_id == person_id))
            cleanup.execute(delete(CareEvent.__table__).where(CareEvent.id == event_id))
            cleanup.execute(delete(Caregiver.__table__).where(Caregiver.id == caregiver_id))
            cleanup.execute(delete(Person.__table__).where(Person.id == person_id))
            cleanup.commit()
        engine.dispose()
