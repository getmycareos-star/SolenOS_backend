"""Correction-aware currentness gate regression tests."""
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.models.care import Caregiver, CareEvent, Correction, Evidence, Person
from app.models.care_continuity import CareAssertion, CareDependencyReassessment
from app.services.assertion_currentness import (
    load_current_assertion_ids,
    load_unresolved_dependent_ids,
)


def test_pending_event_and_evidence_corrections_block_dependent_assertions():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        person = Person(id="currentness-person", name="Currentness fixture")
        caregiver = Caregiver(
            id="currentness-caregiver", name="Currentness caregiver",
            relationship="family", person_id=person.id,
        )
        event = CareEvent(
            id="currentness-event", person_id=person.id, event_type="fall",
            status="recorded", title="Reported fall", evidence_ids=[],
            created_by_caregiver_id=caregiver.id,
        )
        evidence = Evidence(
            id="currentness-evidence", person_id=person.id, type="note",
            source_text="Caregiver report", uploaded_by_caregiver_id=caregiver.id,
            evidence_status="active",
        )
        db.add_all([person, caregiver])
        db.flush()
        db.add_all([event, evidence])
        db.flush()
        db.add_all([
            CareAssertion(
                id="currentness-event-assertion", person_id=person.id,
                subject_type="person", subject_id=person.id,
                field="care_observation", assertion_kind="time_bound_observation",
                asserted_value="A fall was reported", source_event_id=event.id,
                evidence_ids=[], source_label="Caregiver report",
                assertion_status="accepted", epistemic_state="reported",
                created_by_caregiver_id=caregiver.id,
            ),
            CareAssertion(
                id="currentness-evidence-assertion", person_id=person.id,
                subject_type="person", subject_id=person.id,
                field="care_observation", assertion_kind="current_state",
                asserted_value="Caregiver report", evidence_ids=[evidence.id],
                source_label="Caregiver report", assertion_status="accepted",
                epistemic_state="reported", created_by_caregiver_id=caregiver.id,
            ),
        ])
        db.flush()
        event_correction = Correction(
            id="currentness-event-correction", person_id=person.id,
            target_type="care_event", target_id=event.id,
            original_text="Reported fall", corrected_text="Event details are being corrected",
            caregiver_id=caregiver.id, processing_status="completed",
        )
        evidence_correction = Correction(
            id="currentness-evidence-correction", person_id=person.id,
            target_type="evidence", target_id=evidence.id,
            original_text="Caregiver report", corrected_text="Source details are being corrected",
            caregiver_id=caregiver.id, processing_status="completed",
        )
        db.add_all([event_correction, evidence_correction])
        db.flush()
        db.add_all([
            CareDependencyReassessment(
                id="currentness-event-review", person_id=person.id,
                correction_id=event_correction.id, changed_record_type="care_event",
                changed_record_id=event.id, dependent_type="care_event",
                dependent_id=event.id, consumer_kind="test",
                dependency_path=[], prerequisite_revision_vector=[],
                outcome_status="review_required", reason_code="prerequisite_corrected",
            ),
            CareDependencyReassessment(
                id="currentness-evidence-review", person_id=person.id,
                correction_id=evidence_correction.id, changed_record_type="evidence",
                changed_record_id=evidence.id, dependent_type="evidence",
                dependent_id=evidence.id, consumer_kind="test",
                dependency_path=[], prerequisite_revision_vector=[],
                outcome_status="review_required", reason_code="prerequisite_corrected",
            ),
        ])
        db.commit()

        current_ids, established = load_current_assertion_ids(db, person.id)
        pending_events, event_ledger_established = load_unresolved_dependent_ids(
            db, person.id, "care_event"
        )
        pending_evidence, evidence_ledger_established = load_unresolved_dependent_ids(
            db, person.id, "evidence"
        )

        assert established is True
        assert event_ledger_established is True
        assert evidence_ledger_established is True
        assert pending_events == {event.id}
        assert pending_evidence == {evidence.id}
        assert "currentness-event-assertion" not in current_ids
        assert "currentness-evidence-assertion" not in current_ids

        db.add_all([
            CareDependencyReassessment(
                id="currentness-event-in-progress", person_id=person.id,
                correction_id=event_correction.id, changed_record_type="care_event",
                changed_record_id=event.id, dependent_type="care_event",
                dependent_id=event.id, consumer_kind="test",
                dependency_path=[], prerequisite_revision_vector=[],
                outcome_status="in_progress", supersedes_id="currentness-event-review",
            ),
            CareDependencyReassessment(
                id="currentness-event-reviewed", person_id=person.id,
                correction_id=event_correction.id, changed_record_type="care_event",
                changed_record_id=event.id, dependent_type="care_event",
                dependent_id=event.id, consumer_kind="test",
                dependency_path=[], prerequisite_revision_vector=[],
                outcome_status="reviewed_current", supersedes_id="currentness-event-in-progress",
            ),
        ])
        db.commit()
        current_ids_after_review, established_after_review = load_current_assertion_ids(db, person.id)
        pending_events_after_review, event_ledger_after_review = load_unresolved_dependent_ids(
            db, person.id, "care_event"
        )
        assert established_after_review is True
        assert event_ledger_after_review is True
        assert pending_events_after_review == set()
        assert "currentness-event-assertion" in current_ids_after_review
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()
