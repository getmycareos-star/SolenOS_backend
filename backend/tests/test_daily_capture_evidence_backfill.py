from types import SimpleNamespace
from unittest.mock import Mock

from app.models.care import CareEvent, Caregiver, Evidence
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
