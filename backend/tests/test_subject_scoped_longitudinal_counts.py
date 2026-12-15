"""Regression tests for subject-scoped longitudinal event populations."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.core.change_enums import ChangeType, ChangeDirection
from app.models.care import Person, Caregiver, CareEvent
from app.models.change import Change
from app.services.baseline import get_longitudinal_event_counts


def test_subject_id_is_resolved_through_source_links_not_treated_as_event_id():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    db = session_factory()
    now = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
    try:
        person = Person(id="scope-person", name="Fixture person")
        caregiver = Caregiver(
            id="scope-caregiver", name="Fixture caregiver",
            relationship="family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()

        selected = CareEvent(
            id="source-selected", person_id=person.id, event_type="fall",
            status="recorded", occurred_at=now - timedelta(days=3),
            occurred_at_precision="exact", title="Selected source event", evidence_ids=["evidence-selected"],
            created_by_caregiver_id=caregiver.id,
        )
        unrelated = CareEvent(
            id="source-unrelated", person_id=person.id, event_type="fall",
            status="recorded", occurred_at=now - timedelta(days=2),
            occurred_at_precision="exact", title="Unrelated source event", evidence_ids=["evidence-unrelated"],
            created_by_caregiver_id=caregiver.id,
        )
        db.add_all([selected, unrelated])
        db.flush()

        db.add_all([
            Change(
                id="change-selected", person_id=person.id, subject_type="fall",
                subject_id="subject-A", change_type=ChangeType.RECURRENCE,
                change_direction=ChangeDirection.INCREASING,
                evidence_ids=[selected.id], confirmation_status="detected",
                is_active=True,
            ),
            Change(
                id="change-other-subject", person_id=person.id, subject_type="fall",
                subject_id="subject-B", change_type=ChangeType.RECURRENCE,
                change_direction=ChangeDirection.INCREASING,
                evidence_ids=[unrelated.id], confirmation_status="detected",
                is_active=True,
            ),
        ])
        db.flush()

        counts = get_longitudinal_event_counts(
            db, person.id, "fall", "subject-A", now
        )

        assert [event.id for event in counts["all_events"]] == [selected.id]
        assert counts["current_window_count"] == 1
        assert counts["total_events"] == 1
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


def test_subject_scope_without_source_links_does_not_fall_back_to_unrelated_events():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    db = session_factory()
    now = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
    try:
        person = Person(id="empty-scope-person", name="Fixture person")
        caregiver = Caregiver(
            id="empty-scope-caregiver", name="Fixture caregiver",
            relationship="family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        db.add(CareEvent(
            id="unlinked-event", person_id=person.id, event_type="fall",
            status="recorded", occurred_at=now - timedelta(days=1),
            occurred_at_precision="exact", title="Unlinked event", evidence_ids=[],
            created_by_caregiver_id=caregiver.id,
        ))
        db.flush()

        counts = get_longitudinal_event_counts(
            db, person.id, "fall", "subject-with-no-links", now
        )

        assert counts["all_events"] == []
        assert counts["current_window_count"] == 0
        assert counts["history_truncated"] is False
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


def test_unknown_time_precision_is_not_counted_in_longitudinal_windows():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    now = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
    try:
        person = Person(id="precision-person", name="Precision fixture")
        caregiver = Caregiver(
            id="precision-caregiver", name="Precision caregiver",
            relationship="family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        db.add_all([
            CareEvent(
                id="exact-time-event", person_id=person.id, event_type="fall",
                status="recorded", occurred_at=now - timedelta(days=2),
                occurred_at_precision="exact", title="Precisely dated event",
                created_by_caregiver_id=caregiver.id,
            ),
            CareEvent(
                id="unknown-time-event", person_id=person.id, event_type="fall",
                status="recorded", occurred_at=now - timedelta(days=1),
                occurred_at_precision="legacy_unverified", title="Uncertain event time",
                created_by_caregiver_id=caregiver.id,
            ),
        ])
        db.flush()
        counts = get_longitudinal_event_counts(db, person.id, "fall", None, now)
        assert [row.id for row in counts["all_events"]] == ["exact-time-event"]
        assert counts["total_events"] == 1
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


def test_subject_baseline_counts_ignore_assertions_excluded_by_currentness(monkeypatch):
    from app.models.care_continuity import CareAssertion
    from app.services import baseline as baseline_service

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    now = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
    try:
        person = Person(id="stale-assertion-person", name="Fixture person")
        caregiver = Caregiver(
            id="stale-assertion-caregiver", name="Fixture caregiver",
            relationship="family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        event = CareEvent(
            id="stale-assertion-event", person_id=person.id, event_type="fall",
            status="recorded", occurred_at=now - timedelta(days=2),
            occurred_at_precision="exact", title="Stale assertion event",
            evidence_ids=[], created_by_caregiver_id=caregiver.id,
        )
        db.add(event)
        db.flush()
        db.add(CareAssertion(
            id="stale-assertion-source", person_id=person.id,
            subject_type="fall", subject_id="subject-stale",
            field="occurrence", assertion_kind="event",
            asserted_value="Fall reported", source_event_id=event.id,
            source_label="caregiver report", assertion_status="accepted",
            epistemic_state="reported",
        ))
        db.flush()
        monkeypatch.setattr(
            baseline_service, "load_current_assertion_ids",
            lambda _db, _person_id: (set(), True),
        )

        counts = get_longitudinal_event_counts(
            db, person.id, "fall", "subject-stale", now
        )

        assert counts["all_events"] == []
        assert counts["total_events"] == 0
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()
