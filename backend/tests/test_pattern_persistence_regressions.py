"""Database-backed pattern lifecycle regression tests."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.models.care import Person, Caregiver, CareEvent
from app.models.care_continuity import CareAssertion
from app.models.change import Pattern
from app.services.pattern_detection import detect_patterns

REFERENCE_TIME = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def seed_person(db, suffix):
    person = Person(id=f"persist-person-{suffix}", name="Synthetic fixture")
    caregiver = Caregiver(id=f"persist-caregiver-{suffix}", name="Synthetic caregiver", relationship="family", person_id=person.id)
    db.add_all([person, caregiver])
    db.flush()
    for event_id, days in ((f"event-a-{suffix}", 30), (f"event-b-{suffix}", 12), (f"event-c-{suffix}", 3)):
        db.add(CareEvent(id=event_id, person_id=person.id, event_type="fall", status="recorded",
                         occurred_at=REFERENCE_TIME - timedelta(days=days), title="Synthetic event",
                         evidence_ids=[], created_by_caregiver_id=caregiver.id))
    db.flush()
    return person.id


def test_patterns_survive_new_session_and_reassessment_is_idempotent():
    Base.metadata.create_all(bind=engine)
    try:
        with Session() as db:
            person_id = seed_person(db, "restart")
            first = detect_patterns(db, person_id, "fall", None, REFERENCE_TIME)
            db.commit()
            first_ids = {p.id for p in first}
            assert first_ids
        with Session() as restarted:
            before = {p.id for p in restarted.query(Pattern).filter_by(person_id=person_id, is_active=True).all()}
            assert before == first_ids
            second = detect_patterns(restarted, person_id, "fall", None, REFERENCE_TIME)
            restarted.commit()
            after = {p.id for p in restarted.query(Pattern).filter_by(person_id=person_id, is_active=True).all()}
            assert {p.id for p in second} == first_ids
            assert after == first_ids
    finally:
        Base.metadata.drop_all(bind=engine)


def test_invalidated_source_retires_pattern_without_deleting_history():
    Base.metadata.create_all(bind=engine)
    try:
        with Session() as db:
            person_id = seed_person(db, "correction")
            patterns = detect_patterns(db, person_id, "fall", None, REFERENCE_TIME)
            db.commit()
            original_ids = {p.id for p in patterns}
            assert original_ids
            db.query(CareEvent).filter_by(person_id=person_id, event_type="fall").update(
                {"status": "invalidated"}, synchronize_session=False
            )
            db.flush()
            detect_patterns(db, person_id, "fall", None, REFERENCE_TIME)
            db.commit()
            rows = db.query(Pattern).filter_by(person_id=person_id).all()
            assert original_ids <= {row.id for row in rows}
            assert all(not row.is_active for row in rows)
    finally:
        Base.metadata.drop_all(bind=engine)


def test_pattern_reconciliation_isolated_between_people():
    Base.metadata.create_all(bind=engine)
    try:
        with Session() as db:
            person_a = seed_person(db, "isolation-a")
            person_b = seed_person(db, "isolation-b")
            patterns_a = detect_patterns(db, person_a, "fall", None, REFERENCE_TIME)
            patterns_b = detect_patterns(db, person_b, "fall", None, REFERENCE_TIME)
            db.commit()
            assert patterns_a and patterns_b
            assert all(p.person_id == person_a for p in patterns_a)
            assert all(p.person_id == person_b for p in patterns_b)
            assert not ({p.id for p in patterns_a} & {p.id for p in patterns_b})
    finally:
        Base.metadata.drop_all(bind=engine)

def test_empty_subject_id_is_scoped_and_does_not_include_other_subject_patterns():
    Base.metadata.create_all(bind=engine)
    try:
        with Session() as db:
            person_id = seed_person(db, "empty-subject")
            events = db.query(CareEvent).filter_by(person_id=person_id, event_type="fall").all()
            for index, event in enumerate(events):
                db.add(CareAssertion(
                    id=f"empty-subject-assertion-{index}",
                    person_id=person_id,
                    subject_type="fall",
                    subject_id="medication-subject-A",
                    field="occurrence",
                    assertion_kind="event",
                    asserted_value=f"Fall event {index}",
                    source_event_id=event.id,
                    source_label="caregiver report",
                    assertion_status="accepted",
                    epistemic_state="reported",
                ))
            db.commit()

            # Empty string is a real, explicit unassigned-subject scope. It
            # must not be treated like None (all subjects).
            patterns = detect_patterns(db, person_id, "fall", "", REFERENCE_TIME)
            db.commit()
            assert patterns == []
            assert db.query(Pattern).filter_by(
                person_id=person_id, subject_type="fall", subject_id="", is_active=True
            ).count() == 0
    finally:
        Base.metadata.drop_all(bind=engine)

def test_subject_pattern_does_not_borrow_domain_wide_observation_coverage():
    from app.models.observation_coverage import ObservationCoverage
    Base.metadata.create_all(bind=engine)
    try:
        with Session() as db:
            person_id = seed_person(db, "subject-coverage")
            caregiver = db.query(Caregiver).filter_by(person_id=person_id).one()
            events = db.query(CareEvent).filter_by(person_id=person_id, event_type="fall").all()
            for index, event in enumerate(events):
                db.add(CareAssertion(
                    id=f"subject-coverage-assertion-{index}",
                    person_id=person_id, subject_type="fall",
                    subject_id="specific-care-subject", field="occurrence",
                    assertion_kind="event", asserted_value=f"Occurrence {index}",
                    source_event_id=event.id, source_label="caregiver report",
                    assertion_status="accepted", epistemic_state="reported",
                ))
            db.add_all([
                ObservationCoverage(
                    id="subject-coverage-prior", person_id=person_id, subject_type="fall",
                    window_start=REFERENCE_TIME - timedelta(days=60),
                    window_end=REFERENCE_TIME - timedelta(days=30),
                    coverage_status="covered", source_evidence_ids=[],
                    rationale="Domain-level coverage only.",
                    recorded_by_caregiver_id=caregiver.id,
                ),
                ObservationCoverage(
                    id="subject-coverage-current", person_id=person_id, subject_type="fall",
                    window_start=REFERENCE_TIME - timedelta(days=30),
                    window_end=REFERENCE_TIME,
                    coverage_status="covered", source_evidence_ids=[],
                    rationale="Domain-level coverage only.",
                    recorded_by_caregiver_id=caregiver.id,
                ),
            ])
            db.commit()
            patterns = detect_patterns(
                db, person_id, "fall", "specific-care-subject", REFERENCE_TIME
            )
            db.commit()
            assert not any(
                pattern.pattern_type.value in {"frequency_increase", "frequency_decrease"}
                for pattern in patterns
            )
            recurrence = next(
                pattern for pattern in patterns if pattern.pattern_type.value == "recurrence"
            )
            assert recurrence.pattern_metrics["normalized_rate_available"] is False
            assert recurrence.pattern_metrics["observation_coverage_status"] == "unknown"
    finally:
        Base.metadata.drop_all(bind=engine)

def test_unscoped_pattern_detection_partitions_distinct_subjects():
    Base.metadata.create_all(bind=engine)
    try:
        with Session() as db:
            person_id = seed_person(db, "partitioned-subjects")
            caregiver = db.query(Caregiver).filter_by(person_id=person_id).one()
            events = db.query(CareEvent).filter_by(person_id=person_id, event_type="fall").order_by(CareEvent.id).all()
            extra = CareEvent(
                id="event-d-partitioned-subjects", person_id=person_id,
                event_type="fall", status="recorded",
                occurred_at=REFERENCE_TIME - timedelta(days=1),
                title="Synthetic event D", evidence_ids=[],
                created_by_caregiver_id=caregiver.id,
            )
            db.add(extra)
            db.flush()
            events.append(extra)
            for index, event in enumerate(events):
                subject = "subject-A" if index < 2 else "subject-B"
                db.add(CareAssertion(
                    id=f"partition-assertion-{index}", person_id=person_id,
                    subject_type="fall", subject_id=subject, field="occurrence",
                    assertion_kind="event", asserted_value=f"Occurrence {index}",
                    source_event_id=event.id, source_label="caregiver report",
                    assertion_status="accepted", epistemic_state="reported",
                ))
            db.commit()

            patterns = detect_patterns(db, person_id, "fall", None, REFERENCE_TIME)
            db.commit()
            recurrence_patterns = [
                pattern for pattern in patterns if pattern.pattern_type.value == "recurrence"
            ]
            assert {pattern.subject_id for pattern in recurrence_patterns} == {
                "subject-A", "subject-B"
            }
            assert all(len(pattern.event_ids) == 2 for pattern in recurrence_patterns)
            assert not any(pattern.subject_id == "" for pattern in recurrence_patterns)
    finally:
        Base.metadata.drop_all(bind=engine)

def test_partial_source_correction_supersedes_pattern_with_remaining_evidence():
    Base.metadata.create_all(bind=engine)
    try:
        with Session() as db:
            person_id = seed_person(db, "partial-correction")
            original = detect_patterns(db, person_id, "fall", None, REFERENCE_TIME)
            db.commit()
            original_recurrence = next(
                pattern for pattern in original if pattern.pattern_type.value == "recurrence"
            )
            original_event_ids = set(original_recurrence.event_ids)
            assert len(original_event_ids) == 3

            withdrawn_event_id = sorted(
                db.query(CareEvent.id).filter_by(
                    person_id=person_id, event_type="fall"
                ).all()
            )[-1][0]
            db.query(CareEvent).filter_by(id=withdrawn_event_id).update(
                {"status": "invalidated"}, synchronize_session=False
            )
            db.flush()

            revised = detect_patterns(db, person_id, "fall", None, REFERENCE_TIME)
            db.commit()
            revised_recurrence = next(
                pattern for pattern in revised if pattern.pattern_type.value == "recurrence"
            )
            db.refresh(original_recurrence)
            assert original_recurrence.is_active is False
            assert original_recurrence.superseded_by_pattern_id == revised_recurrence.id
            assert set(revised_recurrence.event_ids) == original_event_ids - {withdrawn_event_id}
            assert withdrawn_event_id not in revised_recurrence.event_ids
            assert revised_recurrence.is_active is True
    finally:
        Base.metadata.drop_all(bind=engine)


def test_unreviewed_assertion_does_not_steal_event_from_unassigned_partition():
    Base.metadata.create_all(bind=engine)
    try:
        with Session() as db:
            person_id = seed_person(db, "unreviewed-attribution")
            events = db.query(CareEvent).filter_by(
                person_id=person_id, event_type="fall"
            ).order_by(CareEvent.id).all()
            for index, event in enumerate(events):
                db.add(CareAssertion(
                    id=f"unreviewed-attribution-assertion-{index}",
                    person_id=person_id, subject_type="fall",
                    subject_id="provisional-subject", field="occurrence",
                    assertion_kind="event",
                    asserted_value=f"Provisional occurrence {index}",
                    source_event_id=event.id,
                    source_label="unreviewed caregiver report",
                    assertion_status="review_required",
                    epistemic_state="reported",
                ))
            db.commit()
            patterns = detect_patterns(db, person_id, "fall", None, REFERENCE_TIME)
            db.commit()
            recurrence = [
                pattern for pattern in patterns
                if pattern.pattern_type.value == "recurrence"
            ]
            assert recurrence
            assert all(pattern.subject_id == "" for pattern in recurrence)
            assert set(recurrence[0].event_ids) == {event.id for event in events}
            assert db.query(Pattern).filter_by(
                person_id=person_id, subject_type="fall",
                subject_id="provisional-subject", is_active=True,
            ).count() == 0
    finally:
        Base.metadata.drop_all(bind=engine)


def test_pattern_subject_attribution_ignores_assertions_excluded_by_currentness(monkeypatch):
    Base.metadata.create_all(bind=engine)
    try:
        with Session() as db:
            person_id = seed_person(db, "stale-assertion")
            event = db.query(CareEvent).filter_by(
                person_id=person_id, event_type="fall"
            ).first()
            db.add(CareAssertion(
                id="stale-pattern-assertion",
                person_id=person_id,
                subject_type="fall",
                subject_id="stale-subject",
                field="occurrence",
                assertion_kind="event",
                asserted_value="Reported fall",
                source_event_id=event.id,
                source_label="caregiver report",
                assertion_status="accepted",
                epistemic_state="reported",
            ))
            db.flush()
            monkeypatch.setattr(
                "app.services.pattern_detection.load_current_assertion_ids",
                lambda _db, _person_id: (set(), True),
            )
            patterns = detect_patterns(
                db, person_id, "fall", "stale-subject", REFERENCE_TIME
            )
            assert patterns == []
    finally:
        Base.metadata.drop_all(bind=engine)
