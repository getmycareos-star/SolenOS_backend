from datetime import datetime, timedelta, timezone
import pytest
from sqlalchemy.exc import IntegrityError
import hashlib
import json
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from app.core.change_enums import ChangeType, ChangeDirection, SituationType, SituationState

from app.core.database import Base, SessionLocal as DefaultSessionLocal
import app.main as main_module
from app.main import app
from app.models.care import Person, Caregiver, CareEvent, Evidence, Correction
from app.models.anonymous_session import AnonymousSession
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.care_continuity import CareAssertion, EvidenceObservation
from app.models.care_continuity import EvidenceReviewRecord
from app.models.capture_analysis import CaptureAnalysis, DocumentReviewEvent
from app.models.change import Baseline, Change, Pattern, Situation, ChangeConfirmationEvent
from app.models.significance import SignificanceAssessment
from app.models.observation_coverage import ObservationCoverage

SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"

engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine, expire_on_commit=False)


def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


def setup_db():
    Base.metadata.create_all(bind=engine)
    main_module.SessionLocal = TestingSessionLocal


def issue_scoped_session(db, person, caregiver):
    token = f"change-api-token-{person.id}"
    db.add(
        CaregiverAccessGrant(
            person_id=person.id,
            caregiver_id=caregiver.id,
            role="primary",
            access_scope="full_record",
            status="active",
            can_manage_members=True,
            granted_by_caregiver_id=caregiver.id,
        )
    )
    db.add(
        AnonymousSession(
            id=f"session-{person.id}",
            person_id=person.id,
            caregiver_id=caregiver.id,
            token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        )
    )
    db.commit()
    return token


def teardown_db():
    app.dependency_overrides.clear()
    main_module.SessionLocal = DefaultSessionLocal
    Base.metadata.drop_all(bind=engine)


def test_baseline_selection_uses_longest_stable_window():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db

        db = TestingSessionLocal()
        person = Person(id="person-1", name="Test Person")
        caregiver = Caregiver(
            id="caregiver-1",
            name="Test Caregiver",
            email="test@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        for i in range(5):
            event = CareEvent(
                person_id=person.id,
                event_type="fall",
                status="recorded",
                occurred_at=now - timedelta(days=200 + i * 30),
                title=f"Fall {i+1}",
                created_by_caregiver_id=caregiver.id,
            )
            db.add(event)
        db.commit()
        from app.services.baseline import build_baseline
        baseline = build_baseline(db, person.id, "fall", None, now)
        assert baseline is not None
        assert baseline.event_count == 5
        assert baseline.confidence.value == "low"
        assert baseline.is_stable is False
        assert baseline.observation_density is None
        assert baseline.documentation_bias_flag is True
        assert baseline.coverage_status == "unknown"
        assert baseline.analysis_version == "longitudinal-baseline-v6-subject-scope-temporal-confidence"
        assert baseline.history_completeness == "complete"
        db.close()
    finally:
        teardown_db()


def test_change_detection_onset():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db

        db = TestingSessionLocal()
        person = Person(id="person-2", name="Test Person 2")
        caregiver = Caregiver(
            id="caregiver-2",
            name="Test Caregiver 2",
            email="test2@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        for i in range(3):
            event = CareEvent(
                person_id=person.id,
                event_type="fall",
                status="recorded",
                occurred_at=now - timedelta(days=7 + i * 7),
                occurred_at_precision="exact",
                title=f"Fall {i+1}",
                created_by_caregiver_id=caregiver.id,
            )
            db.add(event)
        db.commit()
        from app.services.change_detection import detect_event_changes
        changes = detect_event_changes(db, person.id, "fall", None, now)
        assert len(changes) == 1
        assert changes[0].change_type.value == "emergence"
        assert "No comparable prior events" in changes[0].previous_state
        # No explicit coverage record exists for the baseline window, so a
        # zero prior count would incorrectly turn missing observation into absence.
        assert changes[0].previous_count is None
        assert changes[0].baseline_coverage_status == "unknown"
        assert changes[0].current_coverage_status == "unknown"
        assert changes[0].current_count == 3
        assert changes[0].related_observation_count == 3
        assert changes[0].first_observed_at == now - timedelta(days=21)
        assert changes[0].last_observed_at == now - timedelta(days=7)
        # The records establish a dated observation span, not whether the
        # real-world change was sudden or gradual.
        assert changes[0].reported_timing is None
        db.close()
    finally:
        teardown_db()


def test_pattern_detection_recurrence_uses_persisted_events_and_is_idempotent():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db

        db = TestingSessionLocal()
        person = Person(id="person-3", name="Test Person 3")
        caregiver = Caregiver(
            id="caregiver-3",
            name="Test Caregiver 3",
            email="test3@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        from app.core.change_enums import ChangeType, ChangeDirection, PatternType
        from app.services.pattern_detection import detect_patterns
        event_ids = []
        for i in range(3):
            days_ago = 30 + i * 30
            event = CareEvent(
                person_id=person.id,
                event_type="fall",
                status="recorded",
                occurred_at=now - timedelta(days=days_ago),
                title=f"Persisted fall event {i + 1}",
                created_by_caregiver_id=caregiver.id,
            )
            db.add(event)
            db.flush()
            event_ids.append(event.id)
            db.add(
                Change(
                    person_id=person.id,
                    subject_type="fall",
                    subject_id="",
                    change_type=ChangeType.INCREASE,
                    change_direction=ChangeDirection.INCREASING,
                    previous_state="Recorded rate before comparison",
                    current_state="Recorded rate after comparison",
                    previous_count=1,
                    current_count=2 + i,
                    confidence=None,
                    evidence_ids=[event.id],
                    created_at=now - timedelta(days=days_ago),
                )
            )
        db.commit()

        patterns = detect_patterns(db, person.id, "fall", None, now)
        db.commit()
        assert len(patterns) == 1
        pattern = patterns[0]
        assert pattern.pattern_type.value == "recurrence"
        assert set(pattern.event_ids) == set(event_ids)
        assert pattern.evidence_count == 3
        assert pattern.confidence is None
        assert pattern.rate_per_period is None
        assert any(
            "observation coverage" in note.lower() and "withheld" in note.lower()
            for note in (pattern.alternative_interpretations or [])
        )

        repeated = detect_patterns(db, person.id, "fall", None, now)
        db.commit()
        assert [item.id for item in repeated] == [pattern.id]
        assert (
            db.query(Pattern)
            .filter(
                Pattern.person_id == person.id,
                Pattern.subject_type == "fall",
                Pattern.is_active.is_(True),
            )
            .count()
            == 1
        )

        # New persisted evidence must supersede the prior pattern rather than
        # creating a second active pattern for the same subject.
        new_event = CareEvent(
            person_id=person.id,
            event_type="fall",
            status="recorded",
            occurred_at=now - timedelta(days=1),
            title="Persisted fall event 3",
            created_by_caregiver_id=caregiver.id,
        )
        db.add(new_event)
        db.commit()
        updated_patterns = detect_patterns(db, person.id, "fall", None, now)
        db.commit()
        active_recurrence = [
            item for item in updated_patterns
            if item.pattern_type.value == "recurrence" and item.is_active
        ]
        assert len(active_recurrence) == 1
        assert active_recurrence[0].id != pattern.id
        old_pattern = db.query(Pattern).filter(Pattern.id == pattern.id).one()
        assert old_pattern.is_active is False
        assert old_pattern.superseded_by_pattern_id == active_recurrence[0].id

        duplicate_active = Pattern(
            person_id=person.id,
            subject_type="fall",
            subject_id="",
            pattern_type=PatternType.RECURRENCE,
            pattern_strength=active_recurrence[0].pattern_strength,
            event_ids=list(active_recurrence[0].event_ids),
            change_ids=list(active_recurrence[0].change_ids or []),
            temporal_start=active_recurrence[0].temporal_start,
            temporal_end=active_recurrence[0].temporal_end,
            evidence_count=active_recurrence[0].evidence_count,
            is_active=True,
        )
        db.add(duplicate_active)
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()

        assert (
            db.query(Pattern)
            .filter(
                Pattern.person_id == person.id,
                Pattern.subject_type == "fall",
                Pattern.is_active.is_(True),
                Pattern.pattern_type == PatternType.RECURRENCE,
            )
            .count()
            == 1
        )
        db.close()
    finally:
        teardown_db()



def test_situation_temporal_bounds_use_source_event_time_not_assessment_time():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-temporal-bounds", name="Temporal Bounds Person")
        caregiver = Caregiver(
            id="caregiver-temporal-bounds",
            name="Temporal Bounds Caregiver",
            email="temporal-bounds@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()

        from app.core.change_enums import (
            ChangeDirection,
            ChangeType,
            SignificanceVerdict,
        )
        from app.services.situation_formation import _form_change_situation

        now = datetime.now(timezone.utc)
        earlier_event_time = now - timedelta(days=21)
        later_event_time = now - timedelta(days=4)
        earlier_event = CareEvent(
            person_id=person.id,
            event_type="mobility",
            status="recorded",
            occurred_at=earlier_event_time,
            title="Needed help standing",
            created_by_caregiver_id=caregiver.id,
        )
        later_event = CareEvent(
            person_id=person.id,
            event_type="mobility",
            status="recorded",
            occurred_at=later_event_time,
            title="Needed help walking",
            created_by_caregiver_id=caregiver.id,
        )
        earlier_evidence = Evidence(
            id="evidence-temporal-earlier",
            person_id=person.id,
            type="note",
            source_text="Needed help standing.",
            uploaded_by_caregiver_id=caregiver.id,
            occurred_at=earlier_event_time,
        )
        later_evidence = Evidence(
            id="evidence-temporal-later",
            person_id=person.id,
            type="note",
            source_text="Needed help walking.",
            uploaded_by_caregiver_id=caregiver.id,
            occurred_at=later_event_time,
        )
        db.add_all([earlier_event, later_event, earlier_evidence, later_evidence])
        db.flush()

        assessment = Change(
            person_id=person.id,
            subject_type="mobility",
            subject_id="",
            change_type=ChangeType.INCREASE,
            change_direction=ChangeDirection.INCREASING,
            previous_state="Earlier mobility observations",
            current_state="More recent mobility assistance reported",
            comparison_window_start=now - timedelta(days=60),
            comparison_window_end=now,
            evidence_ids=[earlier_evidence.id, later_evidence.id],
            explanation="Synthetic regression fixture; not a clinical conclusion.",
            significance_verdict=SignificanceVerdict.MEANINGFUL_CANDIDATE,
            attention_candidate=True,
            follow_up_candidate=True,
            created_at=now,
        )
        db.add(assessment)
        db.flush()

        situation = _form_change_situation(
            db=db,
            person_id=person.id,
            changes=[assessment],
            patterns=[],
            now=now,
        )
        assert situation is not None
        actual_start = situation.temporal_start
        actual_end = situation.temporal_end
        if actual_start.tzinfo is None:
            actual_start = actual_start.replace(tzinfo=timezone.utc)
        if actual_end.tzinfo is None:
            actual_end = actual_end.replace(tzinfo=timezone.utc)
        assert actual_start == earlier_event_time
        assert actual_end == later_event_time
        assert actual_start != now, "analysis time must not replace source-event time"
        db.close()
    finally:
        teardown_db()



def test_situation_type_preserves_mixed_and_unknown_directions():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-situation-directions", name="Situation Direction Person")
        caregiver = Caregiver(
            id="caregiver-situation-directions",
            name="Situation Direction Caregiver",
            email="situation-directions@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()

        from app.core.change_enums import (
            ChangeDirection,
            ChangeType,
            SituationType,
        )
        from app.services.situation_formation import _form_change_situation

        now = datetime.now(timezone.utc)

        def make_change(subject_type, direction, change_type):
            change = Change(
                person_id=person.id,
                subject_type=subject_type,
                subject_id="",
                change_type=change_type,
                change_direction=direction,
                previous_state="Previous observations",
                current_state="Current observations",
                evidence_ids=[],
                explanation="Synthetic direction-classification fixture.",
                attention_candidate=True,
                follow_up_candidate=True,
                created_at=now,
            )
            db.add(change)
            db.flush()
            return change

        cases = [
            (
                "fall",
                [make_change("fall", ChangeDirection.INCREASING, ChangeType.INCREASE)],
                SituationType.FUNCTIONAL_INSTABILITY,
            ),
            (
                "decreasing_without_recovery_proof",
                [make_change("mobility", ChangeDirection.DECREASING, ChangeType.DECREASE)],
                SituationType.UNKNOWN,
            ),
            (
                "mixed_directions",
                [
                    make_change("nutrition", ChangeDirection.INCREASING, ChangeType.INCREASE),
                    make_change("nutrition", ChangeDirection.DECREASING, ChangeType.DECREASE),
                ],
                SituationType.FLUCTUATING_STATE,
            ),
            (
                "explicit_stabilization",
                [make_change("sleep", ChangeDirection.STABLE, ChangeType.STABILIZATION)],
                SituationType.STABLE_STATE,
            ),
        ]

        for subject, changes, expected in cases:
            situation = _form_change_situation(
                db=db,
                person_id=person.id,
                changes=changes,
                patterns=[],
                now=now,
            )
            assert situation is not None
            assert situation.situation_type == expected, (
                f"{subject}: expected {expected.value}, got {situation.situation_type.value}"
            )
        db.close()
    finally:
        teardown_db()



def test_situation_candidate_flags_use_assessment_values_not_object_truthiness():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-significance-flags", name="Significance Flags Person")
        caregiver = Caregiver(
            id="caregiver-significance-flags",
            name="Significance Flags Caregiver",
            email="significance-flags@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()

        from app.core.change_enums import (
            ChangeDirection,
            ChangeType,
            SignificanceVerdict,
        )
        from app.services.situation_formation import _form_change_situation

        now = datetime.now(timezone.utc)

        def make_situation(case_id, assessment_flags, change_flags):
            assessment_id = None
            if assessment_flags is not None:
                assessment = SignificanceAssessment(
                    person_id=person.id,
                    subject_type="mobility",
                    subject_id=case_id,
                    verdict=SignificanceVerdict.MEANINGFUL_CANDIDATE,
                    dimensions=[],
                    evidence_ids=[],
                    attention_candidate=assessment_flags[0],
                    follow_up_candidate=assessment_flags[1],
                )
                db.add(assessment)
                db.flush()
                assessment_id = assessment.id

            change = Change(
                person_id=person.id,
                subject_type="mobility",
                subject_id=case_id,
                change_type=ChangeType.INCREASE,
                change_direction=ChangeDirection.INCREASING,
                previous_state="Earlier mobility observations",
                current_state="More mobility assistance reported",
                comparison_window_start=now - timedelta(days=30),
                comparison_window_end=now,
                evidence_ids=[],
                explanation="Synthetic candidate-flag regression fixture.",
                significance_assessment_id=assessment_id,
                significance_verdict=SignificanceVerdict.MEANINGFUL_CANDIDATE,
                attention_candidate=change_flags[0],
                follow_up_candidate=change_flags[1],
                created_at=now,
            )
            db.add(change)
            db.flush()
            return _form_change_situation(db, person.id, [change], [], now)

        assessed_false = make_situation("assessed-false", (False, False), (True, True))
        assert assessed_false is not None
        assert assessed_false.attention_candidate is False
        assert assessed_false.follow_up_candidate is False

        no_assessment = make_situation("no-assessment", None, (True, True))
        assert no_assessment is not None
        assert no_assessment.attention_candidate is True
        assert no_assessment.follow_up_candidate is True

        assessed_true = make_situation("assessed-true", (True, True), (False, False))
        assert assessed_true is not None
        assert assessed_true.attention_candidate is True
        assert assessed_true.follow_up_candidate is True
        db.close()
    finally:
        teardown_db()


def test_situation_formation_from_changes():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db

        db = TestingSessionLocal()
        person = Person(id="person-4", name="Test Person 4")
        caregiver = Caregiver(
            id="caregiver-4",
            name="Test Caregiver 4",
            email="test4@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        from app.services.situation_formation import detect_situations
        for i in range(3):
            event = CareEvent(
                person_id=person.id,
                event_type="fall",
                status="recorded",
                occurred_at=now - timedelta(days=7 + i * 7),
                title=f"Fall {i+1}",
                created_by_caregiver_id=caregiver.id,
            )
            db.add(event)
        db.commit()
        situations = detect_situations(db, person.id, now)
        assert len(situations) >= 1
        db.close()
    finally:
        teardown_db()


def test_situation_update_on_new_event():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db

        db = TestingSessionLocal()
        person = Person(id="person-5", name="Test Person 5")
        caregiver = Caregiver(
            id="caregiver-5",
            name="Test Caregiver 5",
            email="test5@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        from app.services.situation_formation import detect_situations, update_situations
        from app.services.change_detection import detect_event_changes
        for i in range(3):
            event = CareEvent(
                person_id=person.id,
                event_type="fall",
                status="recorded",
                occurred_at=now - timedelta(days=7 + i * 7),
                title=f"Fall {i+1}",
                created_by_caregiver_id=caregiver.id,
            )
            db.add(event)
        db.commit()
        detect_event_changes(db, person.id, "fall", None, now)
        situations = detect_situations(db, person.id, now)
        assert len(situations) >= 1
        new_event = CareEvent(
            person_id=person.id,
            event_type="fall",
            status="recorded",
            occurred_at=now,
            title="Fall 4",
            created_by_caregiver_id=caregiver.id,
        )
        db.add(new_event)
        db.commit()
        updated = update_situations(db, person.id, new_event, now)
        assert len(updated) >= 1
        if (updated[0].context or {}).get("type") == "situation_understanding":
            assert new_event.id in (updated[0].context or {}).get("event_ids", [])
            assert new_event.id not in (updated[0].signal_ids or [])
        else:
            assert new_event.id in (updated[0].signal_ids or [])
        db.close()
    finally:
        teardown_db()


def test_duplicate_events_not_counted_as_multiple_falls():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db

        db = TestingSessionLocal()
        person = Person(id="person-6", name="Test Person 6")
        caregiver = Caregiver(
            id="caregiver-6",
            name="Test Caregiver 6",
            email="test6@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        event_time = now - timedelta(days=3)
        db.add_all([
            Evidence(
                id="evidence-1", person_id=person.id, type="caregiver_report",
                source_text="First persisted source for the fall report.",
                uploaded_by_caregiver_id=caregiver.id, evidence_status="active",
            ),
            Evidence(
                id="evidence-2", person_id=person.id, type="caregiver_report",
                source_text="Second persisted source for the fall report.",
                uploaded_by_caregiver_id=caregiver.id, evidence_status="active",
            ),
        ])
        db.flush()
        event = CareEvent(
            person_id=person.id,
            event_type="fall",
            status="recorded",
            occurred_at=event_time,
            title="Fall",
            created_by_caregiver_id=caregiver.id,
            evidence_ids=["evidence-1", "evidence-2"],
        )
        db.add(event)
        db.flush()
        # A second persisted row linked to exactly the same source evidence is
        # duplicate documentation, not an independent occurrence.
        db.add(CareEvent(
            person_id=person.id,
            event_type="fall",
            status="recorded",
            occurred_at=event_time,
            title="Fall duplicate record",
            created_by_caregiver_id=caregiver.id,
            evidence_ids=["evidence-1", "evidence-2"],
        ))
        db.commit()
        from app.services.baseline import get_longitudinal_event_counts
        counts = get_longitudinal_event_counts(db, person.id, "fall", None, now)
        assert counts["total_events"] == 1
        db.close()
    finally:
        teardown_db()


def test_insufficient_baseline_low_confidence():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db

        db = TestingSessionLocal()
        person = Person(id="person-7", name="Test Person 7")
        caregiver = Caregiver(
            id="caregiver-7",
            name="Test Caregiver 7",
            email="test7@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        event = CareEvent(
            person_id=person.id,
            event_type="fall",
            status="recorded",
            occurred_at=now,
            title="Fall",
            created_by_caregiver_id=caregiver.id,
        )
        db.add(event)
        db.commit()
        from app.services.baseline import build_baseline
        baseline = build_baseline(db, person.id, "fall", None, now)
        assert baseline is not None
        assert baseline.confidence.value == "low"
        assert baseline.analysis_version == "longitudinal-baseline-v6-subject-scope-temporal-confidence"

        # A matching subject-specific observation window may establish this
        # baseline; domain-wide coverage above must never be borrowed.
        db.add(ObservationCoverage(
            id="subject-baseline-exact-coverage",
            person_id=person.id,
            subject_type="fall",
            subject_id="specific-fall-concern",
            window_start=baseline.window_start,
            window_end=baseline.window_end,
            coverage_status="covered",
            source_evidence_ids=[],
            rationale="The specific fall concern was explicitly observed throughout this interval.",
            recorded_by_caregiver_id=caregiver.id,
        ))
        db.commit()
        updated_baseline = build_baseline(
            db, person.id, "fall", "specific-fall-concern", now
        )
        assert updated_baseline is not None
        assert updated_baseline.id != baseline.id
        assert updated_baseline.coverage_status == "covered"
        assert updated_baseline.is_stable is True
        assert updated_baseline.frequency_per_period is not None
        assert updated_baseline.analysis_version == "longitudinal-baseline-v6-subject-scope-temporal-confidence"
        db.refresh(baseline)
        assert baseline.is_active is False
        assert updated_baseline.is_active is True
        db.close()
    finally:
        teardown_db()


def test_api_detect_changes():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db

        db = TestingSessionLocal()
        person = Person(id="person-8", name="Test Person 8")
        caregiver = Caregiver(
            id="caregiver-8",
            name="Test Caregiver 8",
            email="test8@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        for i in range(3):
            event = CareEvent(
                person_id=person.id,
                event_type="fall",
                status="recorded",
                occurred_at=now - timedelta(days=7 + i * 7),
                title=f"Fall {i+1}",
                created_by_caregiver_id=caregiver.id,
            )
            db.add(event)
        db.commit()
        person_id = person.id
        token = issue_scoped_session(db, person, caregiver)
        db.close()

        client = TestClient(app)
        response = client.get(
            "/api/v1/change/changes/detect",
            params={"person_id": person_id, "event_type": "fall"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200
        data = response.json()
        assert len(data) >= 1
    finally:
        teardown_db()



def test_reassessment_persists_recurrence_pattern_from_real_care_events():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db

        db = TestingSessionLocal()
        person = Person(id="person-pattern-api", name="Pattern API Person")
        caregiver = Caregiver(
            id="caregiver-pattern-api",
            name="Pattern API Caregiver",
            email="pattern-api@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        for index, days_ago in enumerate((28, 14, 2), start=1):
            db.add(
                CareEvent(
                    person_id=person.id,
                    event_type="fall",
                    status="recorded",
                    occurred_at=now - timedelta(days=days_ago),
                    title=f"Persisted fall observation {index}",
                    created_by_caregiver_id=caregiver.id,
                )
            )
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        person_id = person.id
        db.close()

        client = TestClient(app)
        response = client.post(
            "/api/v1/change/changes/reassess",
            params={"person_id": person_id},
            headers={"Authorization": f"Bearer {token}"},
            json={},
        )
        assert response.status_code == 200, response.text

        from app.models.care_continuity import CareContinuityExecutionReceipt
        receipt_db = TestingSessionLocal()
        receipt = receipt_db.query(CareContinuityExecutionReceipt).filter(
            CareContinuityExecutionReceipt.person_id == person_id,
            CareContinuityExecutionReceipt.workflow == "explicit_change_reassessment",
        ).one()
        assert receipt.status == "completed_in_caller_transaction"
        assert receipt.stage_statuses["reconciliation"] == "completed_in_caller_transaction"
        receipt_db.close()

        persisted = client.get(
            f"/api/v1/change/patterns/{person_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert persisted.status_code == 200, persisted.text
        recurrence = [
            item for item in persisted.json()
            if item["pattern_type"] == "recurrence" and item["is_active"]
        ]
        assert len(recurrence) == 1
        assert recurrence[0]["evidence_count"] == 3
        assert recurrence[0]["confidence"] is None
        recurrence_limitations = " ".join(
            recurrence[0].get("alternative_interpretations") or []
        ).lower()
        assert "observation coverage across the event span is not explicitly complete" in recurrence_limitations
        assert "no complete observation-coverage record" in recurrence_limitations
    finally:
        teardown_db()


def test_api_detect_situations():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db

        db = TestingSessionLocal()
        person = Person(id="person-9", name="Test Person 9")
        caregiver = Caregiver(
            id="caregiver-9",
            name="Test Caregiver 9",
            email="test9@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        for i in range(3):
            event = CareEvent(
                person_id=person.id,
                event_type="fall",
                status="recorded",
                occurred_at=now - timedelta(days=7 + i * 7),
                title=f"Fall {i+1}",
                created_by_caregiver_id=caregiver.id,
            )
            db.add(event)
        db.commit()
        person_id = person.id
        token = issue_scoped_session(db, person, caregiver)
        db.close()

        client = TestClient(app)
        response = client.get(
            "/api/v1/change/situations/detect",
            params={"person_id": person_id},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200
        data = response.json()
        assert len(data) >= 1
    finally:
        teardown_db()

def test_change_detection_is_idempotent_for_unchanged_persisted_evidence():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-idempotency", name="Persisted Person")
        caregiver = Caregiver(
            id="caregiver-idempotency",
            name="Persisted Caregiver",
            email="idempotency@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()

        now = datetime.now(timezone.utc)
        for index in range(3):
            db.add(
                CareEvent(
                    person_id=person.id,
                    event_type="fall",
                    status="recorded",
                    occurred_at=now - timedelta(days=7 + index * 7),
                    title=f"Persisted event {index + 1}",
                    created_by_caregiver_id=caregiver.id,
                )
            )
        db.commit()

        from app.services.change_detection import detect_event_changes

        first = detect_event_changes(db, person.id, "fall", None, now)
        db.commit()
        first_ids = [change.id for change in first]
        assert len(first_ids) == 1

        second = detect_event_changes(db, person.id, "fall", None, now)
        db.commit()
        second_ids = [change.id for change in second]
        stored = (
            db.query(Change)
            .filter(
                Change.person_id == person.id,
                Change.subject_type == "fall",
                Change.is_active.is_(True),
            )
            .all()
        )

        assert second_ids == first_ids
        assert len(stored) == 1
        assert (
            db.query(Baseline)
            .filter(
                Baseline.person_id == person.id,
                Baseline.subject_type == "fall",
                Baseline.is_active.is_(True),
            )
            .count()
            == 1
        )
        assert set(stored[0].evidence_ids) == {
            event.id
            for event in db.query(CareEvent).filter(CareEvent.person_id == person.id).all()
        }
        db.close()
    finally:
        teardown_db()

def test_higher_normalized_rate_is_detected_even_when_raw_counts_are_lower():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-normalized-rate", name="Rate comparison recipient")
        caregiver = Caregiver(
            id="caregiver-normalized-rate",
            name="Rate comparison caregiver",
            email="rate-comparison@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()

        now = datetime.now(timezone.utc)
        for index in range(6):
            db.add(
                CareEvent(
                    person_id=person.id,
                    event_type="mobility_observation",
                    status="recorded",
                    occurred_at=now - timedelta(days=70 + index * 20),
                    title=f"Historical mobility event {index + 1}",
                    created_by_caregiver_id=caregiver.id,
                )
            )
        for index in range(3):
            db.add(
                CareEvent(
                    person_id=person.id,
                    event_type="mobility_observation",
                    status="recorded",
                    occurred_at=now - timedelta(days=7 + index * 10),
                    title=f"Recent mobility event {index + 1}",
                    created_by_caregiver_id=caregiver.id,
                )
            )
        db.commit()

        from app.services.change_detection import detect_event_changes

        changes_without_coverage = detect_event_changes(db, person.id, "mobility_observation", None, now)
        assert not any(change.change_type.value == "increase" for change in changes_without_coverage), (
            "A higher recorded rate is not an occurrence-rate increase without complete coverage."
        )

        from app.services.baseline import build_baseline
        baseline = build_baseline(db, person.id, "mobility_observation", None, now)
        assert baseline is not None
        db.add_all([
            ObservationCoverage(
                id="mobility-baseline-coverage", person_id=person.id,
                subject_type="mobility_observation",
                window_start=baseline.window_start, window_end=baseline.window_end,
                coverage_status="covered", source_evidence_ids=[],
                rationale="The domain was explicitly observed throughout the baseline window.",
                recorded_by_caregiver_id=caregiver.id,
            ),
            ObservationCoverage(
                id="mobility-current-coverage", person_id=person.id,
                subject_type="mobility_observation",
                window_start=now - timedelta(days=42), window_end=now,
                coverage_status="covered", source_evidence_ids=[],
                rationale="The domain was explicitly observed throughout the current window.",
                recorded_by_caregiver_id=caregiver.id,
            ),
        ])
        db.commit()

        changes = detect_event_changes(db, person.id, "mobility_observation", None, now)
        assert any(change.change_type.value == "increase" for change in changes)
        increase = next(change for change in changes if change.change_type.value == "increase")
        assert increase.previous_count == 6
        assert increase.current_count == 3
        assert "per 30 days" in increase.previous_state
        db.close()
    finally:
        teardown_db()


def test_no_recent_events_do_not_create_a_cessation_claim_without_coverage():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-no-coverage", name="Observation coverage recipient")
        caregiver = Caregiver(
            id="caregiver-no-coverage",
            name="Observation coverage caregiver",
            email="coverage@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()

        now = datetime.now(timezone.utc)
        for index in range(3):
            db.add(
                CareEvent(
                    person_id=person.id,
                    event_type="routine_observation",
                    status="recorded",
                    occurred_at=now - timedelta(days=70 + index * 20),
                    title=f"Historical routine observation {index + 1}",
                    created_by_caregiver_id=caregiver.id,
                )
            )
        db.commit()

        from app.services.change_detection import detect_event_changes

        changes = detect_event_changes(db, person.id, "routine_observation", None, now)
        assert all(change.change_type.value != "cessation" for change in changes)
        db.close()
    finally:
        teardown_db()

def test_new_evidence_supersedes_prior_active_change_without_erasing_history():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-supersession", name="Supersession recipient")
        caregiver = Caregiver(
            id="caregiver-supersession",
            name="Supersession caregiver",
            email="supersession@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)

        for index in range(3):
            db.add(
                CareEvent(
                    person_id=person.id,
                    event_type="mobility_observation",
                    status="recorded",
                    occurred_at=now - timedelta(days=7 + index * 7),
                    title=f"Recorded mobility observation {index + 1}",
                    created_by_caregiver_id=caregiver.id,
                )
            )
        db.commit()

        from app.services.change_detection import detect_event_changes

        initial = detect_event_changes(db, person.id, "mobility_observation", None, now)
        db.commit()
        assert initial
        old_ids = {change.id for change in initial}

        db.add(
            CareEvent(
                person_id=person.id,
                event_type="mobility_observation",
                status="recorded",
                occurred_at=now - timedelta(days=1),
                title="Additional recorded mobility observation",
                created_by_caregiver_id=caregiver.id,
            )
        )
        db.commit()

        updated = detect_event_changes(db, person.id, "mobility_observation", None, now)
        db.commit()
        assert updated
        active = (
            db.query(Change)
            .filter(
                Change.person_id == person.id,
                Change.subject_type == "mobility_observation",
                Change.is_active.is_(True),
            )
            .all()
        )
        historical = (
            db.query(Change)
            .filter(
                Change.person_id == person.id,
                Change.id.in_(old_ids),
            )
            .all()
        )

        assert len(active) == 1
        assert active[0].id not in old_ids
        assert historical
        assert all(not item.is_active for item in historical)
        assert all(item.superseded_by_change_id == active[0].id for item in historical)
        assert len(set(active[0].evidence_ids)) == len(active[0].evidence_ids)
        db.close()
    finally:
        teardown_db()

def test_change_detail_returns_persisted_source_evidence_and_blocks_cross_person_access():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="person-change-detail", name="Change detail recipient")
        caregiver = Caregiver(
            id="caregiver-change-detail",
            name="Change detail caregiver",
            email="change-detail@example.com",
            relationship="Family",
            person_id=person.id,
        )
        other_person = Person(id="person-change-detail-other", name="Other recipient")
        other_caregiver = Caregiver(
            id="caregiver-change-detail-other",
            name="Other caregiver",
            email="change-detail-other@example.com",
            relationship="Family",
            person_id=other_person.id,
        )
        db.add_all([person, caregiver, other_person, other_caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        for index in range(3):
            db.add(
                CareEvent(
                    person_id=person.id,
                    event_type="fall",
                    status="recorded",
                    occurred_at=now - timedelta(days=7 + index * 7),
                    title=f"Persisted fall observation {index + 1}",
                    description="Recorded source observation.",
                    time_provenance="caregiver_reported",
                    created_by_caregiver_id=caregiver.id,
                )
            )
        db.commit()
        from app.services.change_detection import detect_event_changes
        changes = detect_event_changes(db, person.id, "fall", None, now)
        db.commit()
        assert changes
        change_id = changes[0].id
        person_id = person.id
        token = issue_scoped_session(db, person, caregiver)
        other_token = issue_scoped_session(db, other_person, other_caregiver)
        db.close()

        client = TestClient(app)
        response = client.get(
            f"/api/v1/change/changes/{person_id}/{change_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["change"]["id"] == change_id
        assert payload["change"]["person_id"] == person_id
        assert payload["evidence"]
        assert all(item["id"] in payload["change"]["evidence_ids"] for item in payload["evidence"])
        assert all(item["title"].startswith("Persisted fall observation") for item in payload["evidence"])

        forbidden = client.get(
            f"/api/v1/change/changes/{person_id}/{change_id}",
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert forbidden.status_code == 403
    finally:
        teardown_db()

def test_change_confirmation_lifecycle_persists_actor_reason_and_transition_history():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="person-confirmation", name="Confirmation recipient")
        caregiver = Caregiver(
            id="caregiver-confirmation",
            name="Confirmation caregiver",
            email="confirmation@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        for index in range(3):
            db.add(
                CareEvent(
                    person_id=person.id,
                    event_type="fall",
                    status="recorded",
                    occurred_at=now - timedelta(days=7 + index * 7),
                    title=f"Persisted fall evidence {index + 1}",
                    created_by_caregiver_id=caregiver.id,
                )
            )
        db.commit()
        from app.services.change_detection import detect_event_changes
        changes = detect_event_changes(db, person.id, "fall", None, now)
        db.commit()
        assert changes
        person_id = person.id
        caregiver_id = caregiver.id
        change_id = changes[0].id
        evidence_id = changes[0].evidence_ids[0]
        token = issue_scoped_session(db, person, caregiver)
        db.close()

        client = TestClient(app)
        url = f"/api/v1/change/changes/{person_id}/{change_id}/confirmation"
        missing_evidence = client.post(
            url,
            json={"status": "confirmed", "reason": "Caregiver reviewed the linked observations.", "evidence_ids": []},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert missing_evidence.status_code == 422

        missing_rationale = client.post(
            url,
            json={"status": "confirmed", "evidence_ids": [evidence_id]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert missing_rationale.status_code == 422

        response = client.post(
            url,
            json={"status": "confirmed", "reason": "Caregiver reviewed the linked observations.", "evidence_ids": [evidence_id]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["previous_status"] == "detected"
        assert payload["new_status"] == "confirmed"
        assert payload["actor_caregiver_id"] == caregiver_id
        assert payload["change"]["confirmation_status"] == "confirmed"

        db = TestingSessionLocal()
        saved = db.query(Change).filter(Change.id == change_id, Change.person_id == person_id).one()
        transitions = db.query(ChangeConfirmationEvent).filter(ChangeConfirmationEvent.change_id == change_id).all()
        assert saved.confirmation_status == "confirmed"
        assert len(transitions) == 1
        assert transitions[0].actor_caregiver_id == caregiver_id
        assert transitions[0].reason == "Caregiver reviewed the linked observations."
        assert transitions[0].evidence_ids == [evidence_id]
        db.close()

        exact_retry = client.post(
            url,
            json={"status": "confirmed", "reason": "Caregiver reviewed the linked observations.", "evidence_ids": [evidence_id]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert exact_retry.status_code == 200, exact_retry.text
        assert exact_retry.json()["transition_id"] == payload["transition_id"]
        db = TestingSessionLocal()
        assert db.query(ChangeConfirmationEvent).filter(ChangeConfirmationEvent.change_id == change_id).count() == 1
        db.close()

        invalid_repeat = client.post(
            url,
            json={"status": "confirmed", "reason": "Repeated confirmation.", "evidence_ids": [evidence_id]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert invalid_repeat.status_code == 409

        missing_reason = client.post(
            url,
            json={"status": "rejected", "evidence_ids": []},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert missing_reason.status_code == 422

        ask_for_confirmation = client.post(
            url,
            json={"status": "awaiting_confirmation", "evidence_ids": [evidence_id]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert ask_for_confirmation.status_code == 200, ask_for_confirmation.text
        assert ask_for_confirmation.json()["new_status"] == "awaiting_confirmation"

        could_not_confirm = client.post(
            url,
            json={"status": "inconclusive", "reason": "The caregiver does not have enough information to confirm this change.", "evidence_ids": [evidence_id]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert could_not_confirm.status_code == 200, could_not_confirm.text
        assert could_not_confirm.json()["new_status"] == "inconclusive"

        dispute = client.post(
            url,
            json={"status": "rejected", "reason": "The caregiver disputes this interpretation; the original reports remain unchanged.", "evidence_ids": [evidence_id]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert dispute.status_code == 200, dispute.text
        assert dispute.json()["new_status"] == "rejected"

        refreshed = client.get(
            f"/api/v1/change/changes/{person_id}/{change_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert refreshed.status_code == 200, refreshed.text
        refreshed_evidence_ids = refreshed.json()["change"]["evidence_ids"]
        assert evidence_id in refreshed_evidence_ids
        assert len(refreshed_evidence_ids) == len(set(refreshed_evidence_ids))
        detail = refreshed.json()
        returned_source_ids = {
            item["id"]
            for key in ("evidence", "assertions", "observations", "source_evidence")
            for item in detail.get(key, [])
        }
        assert returned_source_ids == set(refreshed_evidence_ids)
        history = refreshed.json()["confirmation_history"]
        assert [item["new_status"] for item in history] == [
            "confirmed", "awaiting_confirmation", "inconclusive", "rejected",
        ]
        assert history[-1]["reason"].startswith("The caregiver disputes this interpretation")
        db = TestingSessionLocal()
        persisted = db.query(Change).filter(Change.id == change_id, Change.person_id == person_id).one()
        transitions = db.query(ChangeConfirmationEvent).filter(ChangeConfirmationEvent.change_id == change_id).all()
        assert persisted.confirmation_status == "rejected"
        assert len(transitions) == 4
        assert any((item.reason or "").startswith("The caregiver disputes this interpretation") for item in transitions)
        db.close()
    finally:
        teardown_db()





def test_situation_reassessment_backfills_older_structured_daily_capture_details_idempotently():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="person-lcr-backfill", name="Backfill recipient")
        caregiver = Caregiver(
            id="caregiver-lcr-backfill",
            name="Backfill caregiver",
            email="backfill@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        detail = {
            "capture_idempotency_key": "legacy-capture-key",
            "capture_request_fingerprint": "legacy-fingerprint",
            "notes": "she's loosing weight",
            "medications": [],
            "scales": [{
                "axis": "mood", "note": "she's sad",
                "observed_at": "2026-11-11T21:10:00.000Z", "score": 5,
            }],
            "vitals": [{
                "measured_at": "2026-11-11T21:10:00.000Z", "note": "yes",
                "unit": "mmHg", "value": 10, "vital_type": "bp_systolic",
            }],
        }
        source_text = json.dumps(
            {"original_capture": {
                key: value for key, value in detail.items()
                if key not in {"capture_idempotency_key", "capture_request_fingerprint"}
            }},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        evidence = Evidence(
            person_id=person.id,
            type="note",
            source_text=source_text,
            uploaded_by_caregiver_id=caregiver.id,
            occurred_at=datetime.now(timezone.utc),
        )
        db.add(evidence)
        db.flush()
        event = CareEvent(
            person_id=person.id,
            event_type="structured_daily_capture",
            status="recorded",
            occurred_at=datetime.now(timezone.utc),
            recorded_at=datetime.now(timezone.utc),
            title="Daily care update",
            description=json.dumps(detail, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            evidence_ids=[evidence.id],
            created_by_caregiver_id=caregiver.id,
        )
        db.add(event)
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        person_id = person.id
        evidence_id = evidence.id
        db.close()

        client = TestClient(app)
        url = "/api/v1/care-continuity/situation-understanding/reassess"
        headers = {"Authorization": f"Bearer {token}"}
        first = client.post(url, headers=headers)
        assert first.status_code == 200, first.text

        db = TestingSessionLocal()
        details = db.query(EvidenceObservation).filter_by(
            person_id=person_id,
            evidence_id=evidence_id,
            extraction_method="structured_daily_capture",
        ).all()
        assert {item.attribute for item in details} == {
            "caregiver_note", "mood", "blood_pressure_systolic", "reported_weight_change",
        }
        assert all(item.epistemic_status == "reported" for item in details)
        assert all(source_text[item.source_span_start:item.source_span_end] == item.source_passage for item in details)
        db.close()

        second = client.post(url, headers=headers)
        assert second.status_code == 200, second.text
        db = TestingSessionLocal()
        assert db.query(EvidenceObservation).filter_by(
            person_id=person_id,
            evidence_id=evidence_id,
            extraction_method="structured_daily_capture",
        ).count() == 4
        db.close()
    finally:
        teardown_db()


def test_change_confirmation_accepts_same_person_saved_evidence_and_rejects_other_person_evidence():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="person-confirm-evidence", name="Evidence recipient")
        caregiver = Caregiver(
            id="caregiver-confirm-evidence",
            name="Evidence caregiver",
            email="evidence@example.com",
            relationship="Family",
            person_id=person.id,
        )
        other_person = Person(id="person-confirm-evidence-other", name="Other recipient")
        other_caregiver = Caregiver(
            id="caregiver-confirm-evidence-other",
            name="Other caregiver",
            email="evidence-other@example.com",
            relationship="Family",
            person_id=other_person.id,
        )
        db.add_all([person, caregiver, other_person, other_caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        own_evidence = Evidence(
            person_id=person.id,
            type="note",
            source_text="Caregiver reported a change.",
            uploaded_by_caregiver_id=caregiver.id,
            occurred_at=now,
        )
        other_evidence = Evidence(
            person_id=other_person.id,
            type="note",
            source_text="Unrelated source.",
            uploaded_by_caregiver_id=other_caregiver.id,
            occurred_at=now,
        )
        db.add_all([own_evidence, other_evidence])
        db.flush()
        change = Change(
            id="change-confirm-evidence",
            person_id=person.id,
            subject_type="care_recipient",
            subject_id=person.id,
            change_type=ChangeType.INCREASE,
            change_direction=ChangeDirection.INCREASING,
            previous_state="Earlier information",
            current_state="New caregiver report",
            evidence_ids=[own_evidence.id],
            explanation="Source-linked change candidate.",
            confirmation_status="detected",
            is_active=True,
        )
        db.add(change)
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        change_id = change.id
        own_id = own_evidence.id
        other_id = other_evidence.id
        db.close()

        client = TestClient(app)
        url = f"/api/v1/change/changes/{person.id}/{change_id}/confirmation"
        denied = client.post(
            url,
            json={"status": "confirmed", "reason": "Reviewed source.", "evidence_ids": [other_id]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert denied.status_code == 422
        detail = client.get(
            f"/api/v1/change/changes/{person.id}/{change_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert detail.status_code == 200, detail.text
        assert [item["id"] for item in detail.json()["source_evidence"]] == [own_id]

        accepted = client.post(
            url,
            json={"status": "confirmed", "reason": "Reviewed source.", "evidence_ids": [own_id]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["change"]["confirmation_status"] == "confirmed"
    finally:
        teardown_db()

def test_structured_assertion_transition_is_persisted_idempotently_and_returns_source_assertions():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="person-assertion-transition", name="Assertion transition recipient")
        caregiver = Caregiver(
            id="caregiver-assertion-transition",
            name="Assertion transition caregiver",
            email="assertion-transition@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        observations = [
            ("independent", 10),
            ("needs assistance", 3),
            ("needs assistance", 1),
        ]
        assertion_ids = []
        for index, (value, days_ago) in enumerate(observations):
            event = CareEvent(
                person_id=person.id,
                event_type="functional_observation",
                status="recorded",
                occurred_at=now - timedelta(days=days_ago),
                title=f"Structured functional observation {index + 1}",
                created_by_caregiver_id=caregiver.id,
            )
            db.add(event)
            db.flush()
            assertion = CareAssertion(
                person_id=person.id,
                subject_type="functional",
                subject_id="daily_activity",
                field="assistance_level",
                assertion_kind="time_bound_observation",
                asserted_value=value,
                source_event_id=event.id,
                source_label="caregiver_record",
                source_text=None,
                evidence_ids=[],
                assertion_status="reported",
                observed_at=now - timedelta(days=days_ago),
                created_by_caregiver_id=caregiver.id,
            )
            db.add(assertion)
            db.flush()
            assertion_ids.append(assertion.id)
        db.commit()

        from app.services.change_detection import detect_assertion_changes
        first = detect_assertion_changes(db, person.id, now)
        db.commit()
        assert len(first) == 1
        change_id = first[0].id
        assert first[0].previous_state == "independent"
        assert first[0].current_state == "needs assistance"
        assert first[0].change_direction.value == "unknown"
        assert first[0].significance_verdict.value == "insufficient_evidence"
        assert first[0].persistence_days is None
        assert "not treated as continuous persistence" in first[0].explanation
        assert first[0].is_persistent is None
        assert first[0].related_observation_count == 3
        assert first[0].first_observed_at == now - timedelta(days=10)
        assert first[0].last_observed_at == now - timedelta(days=1)
        assert first[0].reported_timing is None
        assert set(first[0].evidence_ids) == set(assertion_ids)

        second = detect_assertion_changes(db, person.id, now)
        db.commit()
        assert [item.id for item in second] == [change_id]
        token = issue_scoped_session(db, person, caregiver)
        person_id = person.id
        db.close()

        response = TestClient(app).get(
            f"/api/v1/change/changes/{person_id}/{change_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert {item["id"] for item in payload["assertions"]} == set(assertion_ids)
        assert payload["change"]["confirmation_status"] == "detected"
    finally:
        teardown_db()



def test_recurrence_rate_requires_complete_explicit_observation_coverage():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-coverage-rate", name="Coverage rate test")
        caregiver = Caregiver(
            id="caregiver-coverage-rate",
            name="Coverage Rate Caregiver",
            email="coverage-rate@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        earlier = now - timedelta(days=60)
        later = now - timedelta(days=30)
        for i, occurred_at in enumerate((earlier, later)):
            db.add(CareEvent(
                person_id=person.id,
                event_type="fall",
                status="recorded",
                occurred_at=occurred_at,
                title=f"Covered recurrence event {i + 1}",
                created_by_caregiver_id=caregiver.id,
            ))
        db.add(ObservationCoverage(
            id="coverage-rate-window",
            person_id=person.id,
            subject_type="fall",
            window_start=now - timedelta(days=90),
            window_end=now,
            coverage_status="covered",
            source_evidence_ids=[],
            rationale="The caregiver explicitly recorded observation coverage for this interval.",
            recorded_by_caregiver_id=caregiver.id,
        ))
        db.commit()

        from app.services.pattern_detection import detect_patterns, _build_recurrence_pattern
        persisted_events = db.query(CareEvent).filter(
            CareEvent.person_id == person.id,
            CareEvent.event_type == "fall",
            CareEvent.status == "recorded",
        ).all()
        assert len(persisted_events) == 2, "the recurrence fixture must persist both source events"
        # Pattern detection now scans the bounded full source history rather
        # than silently dropping events behind a fixed lookback window.
        query_now = now
        eligible_events = db.query(CareEvent).filter(
            CareEvent.person_id == person.id,
            CareEvent.event_type == "fall",
            CareEvent.status.notin_(("invalidated", "superseded", "unparsed_raw")),
            CareEvent.occurred_at <= query_now,
        ).all()
        assert len(eligible_events) == 2, {
            "eligible_count": len(eligible_events),
            "window_start": "full bounded source history",
            "now": query_now.isoformat(),
            "events": [(event.id, event.status, event.occurred_at.isoformat()) for event in persisted_events],
        }
        assert max(event.occurred_at for event in persisted_events) - min(
            event.occurred_at for event in persisted_events
        ) >= timedelta(days=1), "the recurrence fixture must span distinct reporting periods"
        direct_recurrence = _build_recurrence_pattern(
            db, person.id, "fall", "", persisted_events, [], now
        )
        assert direct_recurrence is not None, "two persisted events across 30 days must form a recurrence candidate"
        patterns = detect_patterns(db, person.id, "fall", None, now)
        db.commit()
        assert patterns, {
            "event_rows": [(event.id, event.event_type, event.status, event.occurred_at) for event in db.query(CareEvent).filter(CareEvent.person_id == person.id).all()],
            "now": now.isoformat(),
            "window_start": (now - timedelta(days=365)).isoformat(),
            "direct_recurrence_id": direct_recurrence.id,
        }
        recurrence = next(item for item in patterns if item.pattern_type.value == "recurrence")
        assert recurrence.rate_per_period is not None
        assert recurrence.rate_per_period == pytest.approx(2.0 / 3.0)
        assert not any(
            "rate is withheld" in note.lower()
            for note in (recurrence.alternative_interpretations or [])
        )
        db.close()
    finally:
        teardown_db()


def test_trend_and_instability_patterns_require_persisted_coverage_provenance():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-pattern-coverage", name="Pattern coverage test")
        caregiver = Caregiver(
            id="caregiver-pattern-coverage",
            name="Pattern Coverage Caregiver",
            email="pattern-coverage@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        from app.core.change_enums import ChangeType, ChangeDirection, PatternType
        from app.services.pattern_detection import detect_patterns
        directions = (
            ChangeDirection.INCREASING,
            ChangeDirection.DECREASING,
            ChangeDirection.INCREASING,
        )
        for i, direction in enumerate(directions):
            event_time = now - timedelta(days=30 - i * 10)
            event = CareEvent(
                id=f"pattern-coverage-event-{i}",
                person_id=person.id,
                event_type="mobility",
                status="recorded",
                occurred_at=event_time,
                title=f"Recorded mobility event {i}",
                created_by_caregiver_id=caregiver.id,
            )
            db.add(event)
            db.flush()
            db.add(Change(
                id=f"pattern-coverage-change-{i}",
                person_id=person.id,
                subject_type="mobility",
                subject_id="",
                change_type=ChangeType.INCREASE,
                change_direction=direction,
                previous_state="Prior recorded state",
                current_state="Current recorded state",
                magnitude=10.0,
                previous_count=1,
                current_count=2,
                comparison_window_start=event_time - timedelta(days=7),
                comparison_window_end=event_time,
                confidence=None,
                evidence_ids=[event.id],
                baseline_coverage_status=None,
                current_coverage_status=None,
                created_at=event_time,
            ))
        db.commit()

        patterns = detect_patterns(db, person.id, "mobility", None, now)
        db.commit()
        pattern_types = {item.pattern_type for item in patterns}
        assert PatternType.TREND not in pattern_types
        assert PatternType.INSTABILITY not in pattern_types
        db.close()
    finally:
        teardown_db()


def test_coverage_assessment_api_rejects_naive_query_timestamps():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="coverage-api-person", name="Coverage API test")
        caregiver = Caregiver(
            id="coverage-api-caregiver",
            name="Coverage API Caregiver",
            email="coverage-api@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        person_id = person.id
        db.close()

        client = TestClient(app)
        response = client.get(
            f"/api/v1/change/coverage/{person_id}",
            params={
                "subject_type": "mobility",
                "window_start": "2026-10-01T00:00:00",
                "window_end": "2026-10-02T00:00:00",
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 422
        assert "explicit timezone offsets" in response.text
    finally:
        teardown_db()


def test_baseline_confidence_and_stability_require_complete_observation_coverage():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-covered-baseline", name="Covered baseline test")
        caregiver = Caregiver(
            id="caregiver-covered-baseline",
            name="Covered Baseline Caregiver",
            email="covered-baseline@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        window_start = now - timedelta(days=320)
        window_end = now - timedelta(days=42)
        for i in range(5):
            db.add(CareEvent(
                person_id=person.id,
                event_type="fall",
                status="recorded",
                occurred_at=now - timedelta(days=200 + i * 30),
                title=f"Covered baseline fall {i + 1}",
                created_by_caregiver_id=caregiver.id,
            ))
        db.add(ObservationCoverage(
            id="complete-baseline-coverage",
            person_id=person.id,
            subject_type="fall",
            window_start=window_start,
            window_end=window_end,
            coverage_status="covered",
            source_evidence_ids=[],
            rationale="The domain was actively observed throughout the baseline interval.",
            recorded_by_caregiver_id=caregiver.id,
        ))
        db.commit()
        from app.services.baseline import build_baseline
        baseline = build_baseline(db, person.id, "fall", None, now)
        assert baseline is not None
        assert baseline.confidence.value == "high"
        assert baseline.is_stable is True
        assert baseline.observation_density == pytest.approx(1.0)
        assert baseline.documentation_bias_flag is False
        db.close()
    finally:
        teardown_db()


def test_baseline_is_revised_when_observation_coverage_becomes_known():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-baseline-revision", name="Baseline revision test")
        caregiver = Caregiver(
            id="caregiver-baseline-revision",
            name="Baseline Revision Caregiver",
            email="baseline-revision@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        for i in range(5):
            db.add(CareEvent(
                id=f"baseline-revision-event-{i}",
                person_id=person.id,
                event_type="fall",
                status="recorded",
                occurred_at=now - timedelta(days=200 + i * 30),
                title=f"Baseline revision fall {i + 1}",
                created_by_caregiver_id=caregiver.id,
            ))
        db.commit()
        from app.services.baseline import build_baseline
        original = build_baseline(db, person.id, "fall", None, now)
        assert original is not None
        assert original.is_stable is False
        assert original.confidence.value == "low"

        db.add(ObservationCoverage(
            id="baseline-revision-coverage",
            person_id=person.id,
            subject_type="fall",
            window_start=original.window_start,
            window_end=original.window_end,
            coverage_status="covered",
            source_evidence_ids=[],
            rationale="The caregiver explicitly confirms observation throughout the historical interval.",
            recorded_by_caregiver_id=caregiver.id,
        ))
        db.commit()
        revised = build_baseline(db, person.id, "fall", None, now)
        assert revised is not None
        assert revised.id != original.id
        assert revised.is_stable is True
        assert revised.confidence.value == "high"
        assert original.is_active is False
        assert original.superseded_by_baseline_id == revised.id
        assert db.query(Baseline).filter(
            Baseline.person_id == person.id, Baseline.is_active.is_(True)
        ).count() == 1
        db.close()
    finally:
        teardown_db()


def test_zero_baseline_rate_is_explained_without_infinite_percentage():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-zero-baseline", name="Zero baseline test")
        caregiver = Caregiver(
            id="caregiver-zero-baseline",
            name="Zero Baseline Caregiver",
            email="zero-baseline@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        for i, days_ago in enumerate((7, 14)):
            db.add(CareEvent(
                id=f"zero-baseline-event-{i}",
                person_id=person.id,
                event_type="fall",
                status="recorded",
                occurred_at=now - timedelta(days=days_ago),
                title=f"Recorded fall {i + 1}",
                created_by_caregiver_id=caregiver.id,
            ))
        db.add_all([
            ObservationCoverage(
                id="zero-baseline-covered",
                person_id=person.id,
                subject_type="fall",
                window_start=now - timedelta(days=180),
                window_end=now - timedelta(days=42),
                coverage_status="covered",
                source_evidence_ids=[],
                rationale="The domain was actively observed throughout the baseline interval.",
                recorded_by_caregiver_id=caregiver.id,
            ),
            ObservationCoverage(
                id="zero-current-covered",
                person_id=person.id,
                subject_type="fall",
                window_start=now - timedelta(days=42),
                window_end=now,
                coverage_status="covered",
                source_evidence_ids=[],
                rationale="The domain was actively observed throughout the current interval.",
                recorded_by_caregiver_id=caregiver.id,
            ),
        ])
        db.commit()
        from app.services.change_detection import detect_event_changes
        changes = detect_event_changes(db, person.id, "fall", None, now)
        emergence = next(item for item in changes if item.change_type.value == "emergence")
        assert "Relative change is undefined because the baseline rate was zero" in emergence.explanation
        assert "inf%" not in emergence.explanation.lower()
        db.close()
    finally:
        teardown_db()


def test_pattern_detection_finds_short_window_cluster_from_distinct_events():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-cluster", name="Cluster Test Person")
        caregiver = Caregiver(
            id="caregiver-cluster",
            name="Cluster Test Caregiver",
            email="cluster@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        for index, days_ago in enumerate((50, 5, 4, 3), start=1):
            db.add(Evidence(
                id=f"evidence-cluster-{index}",
                person_id=person.id,
                type="caregiver_report",
                source_text=f"Persisted fall source {index}.",
                uploaded_by_caregiver_id=caregiver.id,
                evidence_status="active",
            ))
            db.add(CareEvent(
                person_id=person.id,
                event_type="fall",
                status="recorded",
                occurred_at=now - timedelta(days=days_ago),
                title=f"Source fall event {index}",
                created_by_caregiver_id=caregiver.id,
                evidence_ids=[f"evidence-cluster-{index}"],
            ))
        db.commit()

        from app.services.pattern_detection import detect_patterns
        patterns = detect_patterns(db, person.id, "fall", None, now)
        clusters = [item for item in patterns if item.pattern_type.value == "clustering"]
        assert len(clusters) == 1
        assert len(clusters[0].event_ids) == 3
        assert clusters[0].confidence is None
        assert "does not establish a cause" in " ".join(clusters[0].alternative_interpretations or [])
    finally:
        db.close()
        teardown_db()


def test_same_session_capture_burst_is_not_longitudinal_recurrence_or_cluster():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-same-session-burst", name="Same-session burst person")
        caregiver = Caregiver(
            id="caregiver-same-session-burst",
            name="Same-session burst caregiver",
            email="same-session-burst@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        for index, seconds_ago in enumerate((120, 60, 0)):
            db.add(Evidence(
                id=f"same-session-source-{index}",
                person_id=person.id,
                type="caregiver_report",
                source_text=f"Same-session report {index}.",
                uploaded_by_caregiver_id=caregiver.id,
                evidence_status="active",
            ))
            db.add(CareEvent(
                id=f"same-session-burst-{index}",
                person_id=person.id,
                event_type="mood_and_behavior",
                status="recorded",
                occurred_at=now - timedelta(seconds=seconds_ago),
                title="Caregiver mood and behavior update",
                created_by_caregiver_id=caregiver.id,
                evidence_ids=[f"same-session-source-{index}"],
            ))
        db.commit()

        from app.core.change_enums import PatternType
        from app.services.pattern_detection import detect_patterns
        patterns = detect_patterns(db, person.id, "mood_and_behavior", None, now)
        assert not any(
            item.pattern_type in {PatternType.RECURRENCE, PatternType.CLUSTERING}
            for item in patterns
        ), "Three captures in a two-minute burst must remain separate reports, not a longitudinal pattern"
    finally:
        db.close()
        teardown_db()


def test_pattern_detail_returns_only_same_person_source_events():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="pattern-detail-person", name="Pattern detail person")
        caregiver = Caregiver(
            id="pattern-detail-caregiver", name="Pattern detail caregiver",
            email="pattern-detail@example.com", relationship="Family", person_id=person.id,
        )
        other = Person(id="pattern-detail-other", name="Other person")
        other_caregiver = Caregiver(
            id="pattern-detail-other-caregiver", name="Other caregiver",
            email="pattern-detail-other@example.com", relationship="Family", person_id=other.id,
        )
        db.add_all([person, caregiver, other, other_caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        own_event = CareEvent(
            id="pattern-detail-own-event", person_id=person.id, event_type="mobility",
            status="recorded", occurred_at=now - timedelta(days=10), title="Own mobility observation",
            created_by_caregiver_id=caregiver.id, evidence_ids=["own-evidence"],
        )
        foreign_event = CareEvent(
            id="pattern-detail-foreign-event", person_id=other.id, event_type="mobility",
            status="recorded", occurred_at=now - timedelta(days=9), title="Foreign mobility observation",
            created_by_caregiver_id=other_caregiver.id, evidence_ids=["foreign-evidence"],
        )
        db.add_all([own_event, foreign_event])
        from app.core.change_enums import PatternType, PatternStrength, ChangeDirection
        pattern = Pattern(
            id="pattern-detail-id", person_id=person.id, subject_type="mobility", subject_id="",
            pattern_type=PatternType.RECURRENCE, pattern_strength=PatternStrength.EMERGING,
            event_ids=[own_event.id, foreign_event.id], change_ids=[],
            temporal_start=now - timedelta(days=10), temporal_end=now - timedelta(days=9),
            direction=ChangeDirection.UNKNOWN, confidence=None, evidence_count=2,
            alternative_interpretations=["Only same-person source records should be returned."],
        )
        db.add(pattern)
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        person_id = person.id
        db.close()

        response = TestClient(app).get(
            f"/api/v1/change/patterns/{person_id}/pattern-detail-id",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["pattern"]["id"] == "pattern-detail-id"
        assert [event["id"] for event in payload["events"]] == ["pattern-detail-own-event"]
        assert all(event["id"] != "pattern-detail-foreign-event" for event in payload["events"])
    finally:
        teardown_db()


def test_observation_coverage_api_persists_and_enforces_person_scope():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="coverage-api-person", name="Coverage API Person")
        caregiver = Caregiver(
            id="coverage-api-caregiver", name="Coverage API Caregiver",
            relationship="Family", person_id=person.id,
        )
        other = Person(id="coverage-api-other", name="Other Care Recipient")
        other_caregiver = Caregiver(
            id="coverage-api-other-caregiver", name="Other Caregiver",
            relationship="Family", person_id=other.id,
        )
        db.add_all([person, caregiver, other, other_caregiver])
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        other_token = issue_scoped_session(db, other, other_caregiver)
        db.close()

        client = TestClient(app)
        end = datetime.now(timezone.utc) - timedelta(hours=1)
        start = end - timedelta(days=7)
        payload = {
            "person_id": person.id,
            "subject_type": "mobility",
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "coverage_status": "covered",
            "source_evidence_ids": [],
            "rationale": "Caregiver explicitly observed mobility throughout this interval.",
        }
        created = client.post(
            "/api/v1/change/coverage",
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
        )
        assert created.status_code == 201, created.text
        assert created.json()["coverage_status"] == "covered"
        assert created.json()["person_id"] == person.id
        assert created.json()["window_start"].endswith("+00:00") or created.json()["window_start"].endswith("Z")
        assert created.json()["window_end"].endswith("+00:00") or created.json()["window_end"].endswith("Z")

        assessed = client.get(
            f"/api/v1/change/coverage/{person.id}",
            params={
                "subject_type": "mobility",
                "window_start": start.isoformat(),
                "window_end": end.isoformat(),
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert assessed.status_code == 200, assessed.text
        assert assessed.json()["coverage_status"] == "covered"
        assert assessed.json()["coverage_fraction"] == 1.0

        forbidden = client.get(
            f"/api/v1/change/coverage/{person.id}",
            params={
                "subject_type": "mobility",
                "window_start": start.isoformat(),
                "window_end": end.isoformat(),
            },
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert forbidden.status_code == 403, forbidden.text

        unauthenticated = client.get(
            f"/api/v1/change/coverage/{person.id}",
            params={
                "subject_type": "mobility",
                "window_start": start.isoformat(),
                "window_end": end.isoformat(),
            },
        )
        assert unauthenticated.status_code == 401, unauthenticated.text
    finally:
        teardown_db()


def test_pattern_detection_does_not_mix_source_events_across_subjects():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-pattern-scope", name="Pattern scope test")
        caregiver = Caregiver(
            id="caregiver-pattern-scope",
            name="Pattern scope caregiver",
            email="pattern-scope@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        subject_a_ids = {"scope-a-1", "scope-a-2", "scope-a-3"}
        subject_b_ids = {"scope-b-1", "scope-b-2"}
        from app.core.change_enums import ChangeType, ChangeDirection
        for event_id, subject_id, days_ago in (
            ("scope-a-1", "subject-a", 20),
            ("scope-a-2", "subject-a", 10),
            ("scope-a-3", "subject-a", 5),
            ("scope-b-1", "subject-b", 18),
            ("scope-b-2", "subject-b", 3),
        ):
            db.add(CareEvent(
                id=event_id,
                person_id=person.id,
                event_type="mobility_change",
                status="recorded",
                occurred_at=now - timedelta(days=days_ago),
                title=f"Recorded mobility event {event_id}",
                created_by_caregiver_id=caregiver.id,
                evidence_ids=[],
            ))
            db.add(Change(
                id=f"change-{event_id}",
                person_id=person.id,
                subject_type="mobility_change",
                subject_id=subject_id,
                change_type=ChangeType.INCREASE,
                change_direction=ChangeDirection.INCREASING,
                previous_state="Earlier recorded state",
                current_state="Later recorded state",
                evidence_ids=[event_id],
            ))
        db.commit()
        from app.services.pattern_detection import detect_patterns
        patterns = detect_patterns(db, person.id, "mobility_change", "subject-a", now)
        assert patterns, "Two linked source events should allow a scoped recurrence assessment"
        assert all(set(pattern.event_ids).issubset(subject_a_ids) for pattern in patterns)
        assert all(not set(pattern.event_ids).intersection(subject_b_ids) for pattern in patterns)
        db.close()
    finally:
        teardown_db()


def test_observation_coverage_api_persists_and_assesses_across_requests():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="coverage-api-person", name="Coverage API person")
        caregiver = Caregiver(
            id="coverage-api-caregiver",
            name="Coverage API caregiver",
            email="coverage-api@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        db.close()

        now = datetime.now(timezone.utc)
        start = now - timedelta(days=14)
        end = now - timedelta(minutes=1)
        client = TestClient(app)
        created = client.post(
            "/api/v1/change/coverage",
            json={
                "person_id": person.id,
                "subject_type": "mobility",
                "window_start": start.isoformat(),
                "window_end": end.isoformat(),
                "coverage_status": "covered",
                "source_evidence_ids": [],
                "rationale": "Caregiver explicitly observed mobility throughout this interval.",
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert created.status_code == 201, created.text
        saved = created.json()
        assert saved["person_id"] == person.id
        assert saved["recorded_by_caregiver_id"] == caregiver.id

        assessed = client.get(
            f"/api/v1/change/coverage/{person.id}",
            params={
                "subject_type": "mobility",
                "window_start": start.isoformat(),
                "window_end": end.isoformat(),
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert assessed.status_code == 200, assessed.text
        body = assessed.json()
        assert body["coverage_status"] == "covered"
        assert body["coverage_fraction"] == 1.0
        assert any(record["id"] == saved["id"] for record in body["records"])
    finally:
        teardown_db()


def test_observation_coverage_api_enforces_bearer_person_scope():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person_a = Person(id="coverage-scope-person-a", name="Person A")
        caregiver_a = Caregiver(
            id="coverage-scope-caregiver-a",
            name="Caregiver A",
            email="coverage-scope-a@example.com",
            relationship="Family",
            person_id=person_a.id,
        )
        person_b = Person(id="coverage-scope-person-b", name="Person B")
        caregiver_b = Caregiver(
            id="coverage-scope-caregiver-b",
            name="Caregiver B",
            email="coverage-scope-b@example.com",
            relationship="Family",
            person_id=person_b.id,
        )
        db.add_all([person_a, caregiver_a, person_b, caregiver_b])
        db.commit()
        token_a = issue_scoped_session(db, person_a, caregiver_a)
        db.close()

        now = datetime.now(timezone.utc)
        client = TestClient(app)
        unauthorized = client.get(
            f"/api/v1/change/coverage/{person_a.id}",
            params={
                "subject_type": "mobility",
                "window_start": (now - timedelta(days=2)).isoformat(),
                "window_end": (now - timedelta(days=1)).isoformat(),
            },
        )
        assert unauthorized.status_code == 401

        cross_person_read = client.get(
            f"/api/v1/change/coverage/{person_b.id}",
            params={
                "subject_type": "mobility",
                "window_start": (now - timedelta(days=2)).isoformat(),
                "window_end": (now - timedelta(days=1)).isoformat(),
            },
            headers={"Authorization": f"Bearer {token_a}"},
        )
        assert cross_person_read.status_code == 403

        cross_person_write = client.post(
            "/api/v1/change/coverage",
            json={
                "person_id": person_b.id,
                "subject_type": "mobility",
                "window_start": (now - timedelta(days=2)).isoformat(),
                "window_end": (now - timedelta(days=1)).isoformat(),
                "coverage_status": "covered",
                "source_evidence_ids": [],
                "rationale": "This write must be rejected for a different care record.",
            },
            headers={"Authorization": f"Bearer {token_a}"},
        )
        assert cross_person_write.status_code == 403
    finally:
        teardown_db()


def test_future_dated_events_are_not_counted_as_occurrences_yet():
    setup_db()
    try:
        from app.services.baseline import get_longitudinal_event_counts

        db = TestingSessionLocal()
        person = Person(id="future-event-person", name="Future event test")
        caregiver = Caregiver(
            id="future-event-caregiver", name="Future event caregiver",
            email="future-event@example.com", relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        db.add_all([
            CareEvent(
                id="past-event", person_id=person.id, event_type="mobility",
                status="recorded", occurred_at=now - timedelta(days=100),
                title="Past mobility event", created_by_caregiver_id=caregiver.id,
            ),
            CareEvent(
                id="future-event", person_id=person.id, event_type="mobility",
                status="recorded", occurred_at=now + timedelta(days=2),
                title="Future scheduled item", created_by_caregiver_id=caregiver.id,
            ),
        ])
        db.commit()
        counts = get_longitudinal_event_counts(db, person.id, "mobility", None, now)
        assert [event.id for event in counts["all_events"]] == ["past-event"]
        assert counts["current_window_count"] == 0
        assert counts["historical_count"] == 1
        db.close()
    finally:
        teardown_db()


def test_longitudinal_history_is_fetched_in_batches_without_truncation(monkeypatch):
    setup_db()
    try:
        import app.services.baseline as baseline_service

        # A tiny fetch batch proves the batch size is not a historical row cap.
        monkeypatch.setattr(baseline_service, "LONGITUDINAL_FETCH_BATCH_SIZE", 2)
        db = TestingSessionLocal()
        person = Person(id="bounded-history-person", name="Bounded history test")
        caregiver = Caregiver(
            id="bounded-history-caregiver", name="Bounded history caregiver",
            email="bounded-history@example.com", relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        for event_id, days_ago in (
            ("bounded-old-event", 150),
            ("bounded-baseline-event", 100),
            ("bounded-current-event", 5),
        ):
            db.add(CareEvent(
                id=event_id, person_id=person.id, event_type="mobility",
                status="recorded", occurred_at=now - timedelta(days=days_ago),
                title=event_id, created_by_caregiver_id=caregiver.id,
            ))
        db.add(ObservationCoverage(
            id="bounded-history-coverage", person_id=person.id, subject_type="mobility",
            window_start=now - timedelta(days=100), window_end=now - timedelta(days=42),
            coverage_status="covered", source_evidence_ids=[],
            rationale="The included baseline interval was explicitly observed.",
            recorded_by_caregiver_id=caregiver.id,
        ))
        db.commit()
        counts = baseline_service.get_longitudinal_event_counts(db, person.id, "mobility", None, now)
        assert counts["history_truncated"] is False
        assert {event.id for event in counts["all_events"]} == {
            "bounded-old-event", "bounded-baseline-event", "bounded-current-event"
        }
        baseline = baseline_service.build_baseline(db, person.id, "mobility", None, now)
        assert baseline is not None
        assert baseline.history_completeness == "complete"
        assert baseline.state_value is None
        # Complete source history does not imply complete observation coverage.
        assert baseline.confidence.value == "low"
        assert baseline.is_stable is False
        assert baseline.frequency_per_period is None
        assert baseline.documentation_bias_flag is True
        db.close()
    finally:
        teardown_db()


def test_pattern_detection_reads_full_history_in_bounded_fetch_batches(monkeypatch):
    setup_db()
    try:
        import app.services.pattern_detection as pattern_service

        monkeypatch.setattr(pattern_service, "PATTERN_SOURCE_FETCH_BATCH_SIZE", 2)
        db = TestingSessionLocal()
        person = Person(id="bounded-pattern-person", name="Bounded pattern test")
        caregiver = Caregiver(
            id="bounded-pattern-caregiver", name="Bounded pattern caregiver",
            email="bounded-pattern@example.com", relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        for event_id, days_ago in (
            ("bounded-pattern-event-1", 420),
            ("bounded-pattern-event-2", 200),
            ("bounded-pattern-event-3", 1),
        ):
            db.add(CareEvent(
                id=event_id, person_id=person.id, event_type="fall",
                status="recorded", occurred_at=now - timedelta(days=days_ago),
                title=event_id, created_by_caregiver_id=caregiver.id,
            ))
        db.add(ObservationCoverage(
            id="bounded-pattern-coverage", person_id=person.id, subject_type="fall",
            window_start=now - timedelta(days=500), window_end=now,
            coverage_status="covered", source_evidence_ids=[],
            rationale="The full benchmark interval was explicitly observed.",
            recorded_by_caregiver_id=caregiver.id,
        ))
        db.commit()
        patterns = pattern_service.detect_patterns(db, person.id, "fall", None, now)
        recurrence = next(item for item in patterns if item.pattern_type.value == "recurrence")
        assert recurrence.evidence_count == 3
        assert recurrence.pattern_metrics["source_history_truncated"] is False
        assert not any("denominator may be incomplete" in note for note in recurrence.alternative_interpretations or [])
        assert recurrence.temporal_start <= now - timedelta(days=420)
        db.close()
    finally:
        teardown_db()


def test_complete_baseline_history_can_identify_emergence_when_coverage_exists(monkeypatch):
    setup_db()
    try:
        from app.services.change_detection import detect_event_changes
        import app.services.baseline as baseline_service

        monkeypatch.setattr(baseline_service, "LONGITUDINAL_FETCH_BATCH_SIZE", 2)
        db = TestingSessionLocal()
        person = Person(id="bounded-emergence-person", name="Bounded emergence test")
        caregiver = Caregiver(
            id="bounded-emergence-caregiver", name="Bounded emergence caregiver",
            email="bounded-emergence@example.com", relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        for event_id, days_ago in (
            ("bounded-emergence-event-1", 20),
            ("bounded-emergence-event-2", 10),
            ("bounded-emergence-event-3", 1),
        ):
            db.add(CareEvent(
                id=event_id, person_id=person.id, event_type="mobility",
                status="recorded", occurred_at=now - timedelta(days=days_ago),
                title=event_id, created_by_caregiver_id=caregiver.id,
            ))
        db.add(ObservationCoverage(
            id="bounded-emergence-coverage", person_id=person.id, subject_type="mobility",
            window_start=now - timedelta(days=180), window_end=now - timedelta(days=42),
            coverage_status="covered", source_evidence_ids=[],
            rationale="The stated historical interval was explicitly observed.",
            recorded_by_caregiver_id=caregiver.id,
        ))
        db.commit()
        changes = detect_event_changes(db, person.id, "mobility", None, now)
        emergence_changes = [change for change in changes if change.change_type.value == "emergence"]
        assert emergence_changes
        assert emergence_changes[0].previous_count == 0
        assert emergence_changes[0].current_count == 3
        assert emergence_changes[0].baseline_coverage_status == "covered"
        baseline = baseline_service.build_baseline(db, person.id, "mobility", None, now)
        assert baseline is not None
        assert baseline.history_completeness == "complete"
        db.close()
    finally:
        teardown_db()


def test_observation_coverage_api_persists_and_assesses_scoped_intervals():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="coverage-api-person", name="Coverage API Person")
        caregiver = Caregiver(
            id="coverage-api-caregiver", name="Coverage API Caregiver",
            email="coverage-api@example.com", relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        db.close()

        client = TestClient(app)
        end = datetime.now(timezone.utc) - timedelta(hours=1)
        start = end - timedelta(days=7)
        payload = {
            "person_id": person.id,
            "subject_type": "mobility",
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "coverage_status": "covered",
            "source_evidence_ids": [],
            "rationale": "Caregiver explicitly observed this domain during the interval.",
        }
        saved = client.post(
            "/api/v1/change/coverage",
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
        )
        assert saved.status_code == 201, saved.text
        assert saved.json()["coverage_status"] == "covered"
        assert saved.json()["recorded_by_caregiver_id"] == caregiver.id

        assessed = client.get(
            f"/api/v1/change/coverage/{person.id}",
            params={
                "subject_type": "mobility",
                "window_start": start.isoformat(),
                "window_end": end.isoformat(),
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert assessed.status_code == 200, assessed.text
        assert assessed.json()["coverage_status"] == "covered"
        assert assessed.json()["coverage_fraction"] == 1.0
        assert len(assessed.json()["records"]) == 1

        forbidden = client.get(
            "/api/v1/change/coverage/another-person",
            params={
                "subject_type": "mobility",
                "window_start": start.isoformat(),
                "window_end": end.isoformat(),
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert forbidden.status_code == 403
    finally:
        teardown_db()


def test_observation_coverage_api_rejects_future_or_invalid_windows():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="coverage-window-person", name="Coverage Window Person")
        caregiver = Caregiver(
            id="coverage-window-caregiver", name="Coverage Window Caregiver",
            email="coverage-window@example.com", relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        db.close()

        client = TestClient(app)
        now = datetime.now(timezone.utc)
        future_payload = {
            "person_id": person.id,
            "subject_type": "mobility",
            "window_start": now.isoformat(),
            "window_end": (now + timedelta(hours=1)).isoformat(),
            "coverage_status": "covered",
            "source_evidence_ids": [],
            "rationale": "Attempted future coverage.",
        }
        future = client.post(
            "/api/v1/change/coverage",
            json=future_payload,
            headers={"Authorization": f"Bearer {token}"},
        )
        assert future.status_code == 422

        invalid = client.get(
            f"/api/v1/change/coverage/{person.id}",
            params={
                "subject_type": "mobility",
                "window_start": now.isoformat(),
                "window_end": (now - timedelta(hours=1)).isoformat(),
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert invalid.status_code == 422
    finally:
        teardown_db()


def test_cross_domain_cooccurrence_uses_real_events_and_makes_no_causal_claim():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="cross-domain-person", name="Cross-domain test person")
        caregiver = Caregiver(
            id="cross-domain-caregiver", name="Cross-domain test caregiver",
            email="cross-domain@example.com", relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        events = [
            CareEvent(
                person_id=person.id, event_type="mobility_observation", status="recorded",
                occurred_at=now - timedelta(days=2), title="Recorded mobility observation",
                created_by_caregiver_id=caregiver.id,
            ),
            CareEvent(
                person_id=person.id, event_type="sleep_disruption", status="recorded",
                occurred_at=now - timedelta(days=1), title="Recorded sleep observation",
                created_by_caregiver_id=caregiver.id,
            ),
            CareEvent(
                person_id=person.id, event_type="routine_disruption", status="recorded",
                occurred_at=now - timedelta(hours=2), title="Recorded routine observation",
                created_by_caregiver_id=caregiver.id,
            ),
        ]
        db.add_all(events)
        db.commit()

        from app.services.pattern_detection import detect_cross_domain_patterns
        patterns = detect_cross_domain_patterns(db, person.id, now)
        db.commit()
        assert len(patterns) == 1
        pattern = patterns[0]
        assert pattern.subject_type == "cross_domain"
        assert pattern.pattern_type.value == "convergence"
        assert set(pattern.event_ids) == {event.id for event in events}
        assert pattern.pattern_metrics["distinct_domain_count"] == 3
        assert pattern.pattern_metrics["normalized_rate_available"] is False
        explanation = " ".join(pattern.alternative_interpretations).lower()
        assert "does not establish a shared cause" in explanation
        assert pattern.confidence is None
        db.close()
    finally:
        teardown_db()


def test_cross_domain_pattern_retires_only_after_complete_scan_no_longer_supports_it():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="cross-domain-retire-person", name="Cross-domain lifecycle person")
        caregiver = Caregiver(
            id="cross-domain-retire-caregiver", name="Cross-domain lifecycle caregiver",
            email="cross-domain-retire@example.com", relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        events = [
            CareEvent(
                person_id=person.id, event_type=kind, status="recorded",
                occurred_at=now - timedelta(hours=offset), title=f"Recorded {kind}",
                created_by_caregiver_id=caregiver.id,
            )
            for kind, offset in (
                ("mobility_observation", 48),
                ("sleep_disruption", 24),
                ("routine_disruption", 2),
            )
        ]
        db.add_all(events)
        db.commit()

        from app.services.pattern_detection import detect_cross_domain_patterns
        first = detect_cross_domain_patterns(db, person.id, now)
        db.commit()
        assert len(first) == 1
        pattern_id = first[0].id

        for event in events:
            event.status = "invalidated"
        db.commit()
        second = detect_cross_domain_patterns(db, person.id, now)
        db.commit()
        assert second == []
        retired = db.query(Pattern).filter(Pattern.id == pattern_id).one()
        assert retired.is_active is False
        assert any("does not prove" in note for note in retired.alternative_interpretations)
        db.close()
    finally:
        teardown_db()

def test_authenticated_reassessment_persists_cross_domain_convergence():
    setup_db()
    try:
        from app.core.database import get_db
        from app.core.change_enums import PatternType
        app.dependency_overrides[get_db] = override_get_db

        db = TestingSessionLocal()
        person = Person(id="cross-domain-api-person", name="Cross-domain API person")
        caregiver = Caregiver(
            id="cross-domain-api-caregiver", name="Cross-domain API caregiver",
            email="cross-domain-api@example.com", relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        now = datetime.now(timezone.utc)
        for event_id, event_type, days_ago in (
            ("cross-domain-api-fall", "fall", 5),
            ("cross-domain-api-sleep", "sleep_disruption", 4),
            ("cross-domain-api-mobility", "mobility", 2),
        ):
            db.add(CareEvent(
                id=event_id, person_id=person.id, event_type=event_type,
                status="recorded", occurred_at=now - timedelta(days=days_ago),
                title=f"Recorded {event_type} event", created_by_caregiver_id=caregiver.id,
                evidence_ids=[],
            ))
        db.commit()
        db.close()

        response = TestClient(app).post(
            f"/api/v1/change/changes/reassess?person_id={person.id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text

        db = TestingSessionLocal()
        convergence = (
            db.query(Pattern)
            .filter(
                Pattern.person_id == person.id,
                Pattern.subject_type == "cross_domain",
                Pattern.pattern_type == PatternType.CONVERGENCE,
                Pattern.is_active.is_(True),
            )
            .one()
        )
        assert set(convergence.event_ids) == {
            "cross-domain-api-fall", "cross-domain-api-sleep", "cross-domain-api-mobility"
        }
        assert convergence.confidence is None
        assert any(
            "does not establish" in note.lower()
            for note in (convergence.alternative_interpretations or [])
        )
        db.close()
    finally:
        teardown_db()

def test_invalidating_last_source_event_retires_active_emergence_assessment():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="invalidated-source-person", name="Invalidated source test")
        caregiver = Caregiver(
            id="invalidated-source-caregiver", name="Invalidated source caregiver",
            email="invalidated-source@example.com", relationship="Family", person_id=person.id,
        )
        source = Evidence(
            id="source-evidence", person_id=person.id, type="caregiver_report",
            source_text="Caregiver report for the recorded fall.",
            uploaded_by_caregiver_id=caregiver.id, evidence_status="active",
        )
        event = CareEvent(
            id="invalidated-source-event", person_id=person.id, event_type="fall",
            status="recorded", occurred_at=datetime.now(timezone.utc) - timedelta(days=2),
            title="Recorded fall", created_by_caregiver_id=caregiver.id, evidence_ids=["source-evidence"],
        )
        db.add_all([person, caregiver, source, event])
        db.commit()

        from app.services.change_detection import detect_event_changes
        changes = detect_event_changes(db, person.id, "fall", None)
        emergence = next(change for change in changes if change.change_type.value == "emergence")
        db.commit()
        assert emergence.is_active is True

        event.status = "invalidated"
        db.commit()
        assert detect_event_changes(db, person.id, "fall", None) == []
        db.commit()

        historical = db.query(Change).filter_by(id=emergence.id).one()
        assert historical.is_active is False
        assert "no eligible source events remain" in historical.explanation.lower()
        db.close()
    finally:
        teardown_db()



def test_numeric_observation_change_requires_comparable_source_bound_measurements():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="numeric-change-person", name="Numeric change person")
        caregiver = Caregiver(
            id="numeric-change-caregiver", name="Numeric change caregiver",
            email="numeric-change@example.com", relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        source_rows = [
            Evidence(
                id="numeric-evidence-prior", person_id=person.id, type="measurement",
                source_text="Instrument recorded 10 kg.", uploaded_by_caregiver_id=caregiver.id,
            ),
            Evidence(
                id="numeric-evidence-current", person_id=person.id, type="measurement",
                source_text="Instrument recorded 12 kg.", uploaded_by_caregiver_id=caregiver.id,
            ),
        ]
        db.add_all(source_rows)
        db.flush()
        prior = EvidenceObservation(
            id="numeric-observation-prior", person_id=person.id, evidence_id=source_rows[0].id,
            observation_kind="instrument_measurement", epistemic_status="observed",
            subject_label="Person", attribute="weight", value_text="10 kg",
            normalized_value="10", units="kg", observed_at=now - timedelta(days=7),
            occurred_at_precision="exact",
            source_passage="10 kg", source_span_start=20, source_span_end=25,
            extraction_method="manual", extraction_version="test-v1",
            created_by_caregiver_id=caregiver.id,
        )
        current = EvidenceObservation(
            id="numeric-observation-current", person_id=person.id, evidence_id=source_rows[1].id,
            observation_kind="instrument_measurement", epistemic_status="observed",
            subject_label="Person", attribute="weight", value_text="12 kg",
            normalized_value="12", units="kg", observed_at=now,
            occurred_at_precision="exact",
            source_passage="12 kg", source_span_start=20, source_span_end=25,
            extraction_method="manual", extraction_version="test-v1",
            created_by_caregiver_id=caregiver.id,
        )
        db.add_all([prior, current])
        db.commit()

        from app.services.change_detection import detect_numeric_observation_changes
        changes = detect_numeric_observation_changes(db, person.id, now)
        db.commit()
        assert len(changes) == 1
        change = changes[0]
        assert change.change_type.value == "transition"
        assert change.change_direction.value == "unknown"
        assert change.previous_state == "10 kg"
        assert change.current_state == "12 kg"
        assert change.magnitude == pytest.approx(20.0)
        assert change.confidence is None
        assert change.related_observation_count == 2
        assert change.first_observed_at == now - timedelta(days=7)
        assert change.last_observed_at == now
        assert change.reported_timing is None
        assert set(change.evidence_ids) == {prior.id, current.id}
        assert "does not establish" in change.explanation

        repeated = detect_numeric_observation_changes(db, person.id, now)
        db.commit()
        assert [row.id for row in repeated] == [change.id]
        db.close()
    finally:
        teardown_db()


def test_simultaneous_latest_numeric_observations_retire_prior_transition():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="numeric-simultaneous-person", name="Numeric simultaneous person")
        caregiver = Caregiver(
            id="numeric-simultaneous-caregiver", name="Numeric simultaneous caregiver",
            email="numeric-simultaneous@example.com", relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        evidence_rows = [
            Evidence(
                id=f"numeric-simultaneous-evidence-{index}",
                person_id=person.id,
                type="measurement",
                source_text=f"Instrument measurement {index}",
                uploaded_by_caregiver_id=caregiver.id,
                evidence_status="active",
            )
            for index in range(3)
        ]
        db.add_all(evidence_rows)
        db.flush()
        prior_time = now - timedelta(days=7)
        latest_time = now - timedelta(days=1)
        observations = [
            EvidenceObservation(
                id="numeric-simultaneous-observation-a",
                person_id=person.id,
                evidence_id=evidence_rows[0].id,
                observation_kind="instrument_measurement",
                epistemic_status="observed",
                subject_label="Person",
                attribute="weight",
                normalized_value="70",
                units="kg",
                observed_at=prior_time,
                occurred_at_precision="exact",
                source_passage="70 kg",
                source_span_start=0,
                source_span_end=5,
                extraction_method="test",
                extraction_version="test-v1",
                created_by_caregiver_id=caregiver.id,
            ),
            EvidenceObservation(
                id="numeric-simultaneous-observation-b",
                person_id=person.id,
                evidence_id=evidence_rows[1].id,
                observation_kind="instrument_measurement",
                epistemic_status="observed",
                subject_label="Person",
                attribute="weight",
                normalized_value="72",
                units="kg",
                observed_at=latest_time,
                occurred_at_precision="exact",
                source_passage="72 kg",
                source_span_start=0,
                source_span_end=5,
                extraction_method="test",
                extraction_version="test-v1",
                created_by_caregiver_id=caregiver.id,
            ),
        ]
        db.add_all(observations)
        db.commit()

        from app.services.change_detection import detect_numeric_observation_changes
        detected = detect_numeric_observation_changes(db, person.id, now)
        db.flush()
        assert len(detected) == 1
        prior_transition = detected[0]
        assert prior_transition.is_active is True

        # A second measurement at the same latest instant is not a later
        # reading. The old 70-to-72 transition must no longer remain active.
        db.add(EvidenceObservation(
            id="numeric-simultaneous-observation-c",
            person_id=person.id,
            evidence_id=evidence_rows[2].id,
            observation_kind="instrument_measurement",
            epistemic_status="observed",
            subject_label="Person",
            attribute="weight",
            normalized_value="71",
            units="kg",
            observed_at=latest_time,
            occurred_at_precision="exact",
            source_passage="71 kg",
            source_span_start=0,
            source_span_end=5,
            extraction_method="test",
            extraction_version="test-v1",
            created_by_caregiver_id=caregiver.id,
        ))
        db.commit()

        reassessed = detect_numeric_observation_changes(db, person.id, now)
        db.flush()
        assert reassessed == []
        db.refresh(prior_transition)
        assert prior_transition.is_active is False
        assert "share the same observation time" in prior_transition.explanation
        db.close()
    finally:
        teardown_db()


def test_numeric_observation_change_with_zero_prior_value_has_no_relative_ratio():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="numeric-zero-person", name="Numeric zero person")
        caregiver = Caregiver(
            id="numeric-zero-caregiver", name="Numeric zero caregiver",
            email="numeric-zero@example.com", relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        rows = []
        for idx, (value, days_ago) in enumerate((("0", 2), ("5", 0))):
            evidence = Evidence(
                id=f"numeric-zero-evidence-{idx}", person_id=person.id, type="measurement",
                source_text=f"Instrument recorded {value} units.", uploaded_by_caregiver_id=caregiver.id,
            )
            db.add(evidence)
            db.flush()
            observation = EvidenceObservation(
                id=f"numeric-zero-observation-{idx}", person_id=person.id, evidence_id=evidence.id,
                observation_kind="instrument_measurement", epistemic_status="observed",
                subject_label="Person", attribute="score", value_text=f"{value} units",
                normalized_value=value, units="units", observed_at=now - timedelta(days=days_ago),
                occurred_at_precision="exact",
                source_passage=f"{value} units", source_span_start=20, source_span_end=30,
                extraction_method="manual", extraction_version="test-v1",
                created_by_caregiver_id=caregiver.id,
            )
            db.add(observation)
            rows.append(observation)
        db.commit()

        from app.services.change_detection import detect_numeric_observation_changes
        changes = detect_numeric_observation_changes(db, person.id, now)
        db.commit()
        assert len(changes) == 1
        assert changes[0].magnitude is None
        assert "Relative change is undefined" in changes[0].explanation
        assert set(changes[0].evidence_ids) == {row.id for row in rows}
        db.close()
    finally:
        teardown_db()


def test_cessation_candidate_requires_complete_coverage_and_retains_historical_evidence():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-cessation-coverage", name="Cessation coverage recipient")
        caregiver = Caregiver(
            id="caregiver-cessation-coverage",
            name="Cessation coverage caregiver",
            email="cessation-coverage@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        historical_events = []
        for index, days_ago in enumerate((130, 100, 70)):
            event = CareEvent(
                person_id=person.id,
                event_type="routine_observation",
                status="recorded",
                occurred_at=now - timedelta(days=days_ago),
                title=f"Historical routine observation {index + 1}",
                created_by_caregiver_id=caregiver.id,
            )
            db.add(event)
            historical_events.append(event)
        db.flush()
        db.add_all([
            ObservationCoverage(
                person_id=person.id,
                subject_type="routine_observation",
                window_start=now - timedelta(days=180),
                window_end=now - timedelta(days=42),
                coverage_status="covered",
                source_evidence_ids=[],
                rationale="The historical observation interval was explicitly covered.",
                recorded_by_caregiver_id=caregiver.id,
            ),
            ObservationCoverage(
                person_id=person.id,
                subject_type="routine_observation",
                window_start=now - timedelta(days=42),
                window_end=now,
                coverage_status="covered",
                source_evidence_ids=[],
                rationale="The current observation interval was explicitly covered.",
                recorded_by_caregiver_id=caregiver.id,
            ),
        ])
        db.commit()

        from app.services.change_detection import detect_event_changes
        changes = detect_event_changes(db, person.id, "routine_observation", None, now)
        db.commit()

        cessation = next(change for change in changes if change.change_type.value == "cessation")
        assert cessation.previous_count == 3
        assert cessation.current_count == 0
        assert cessation.baseline_coverage_status == "covered"
        assert cessation.current_coverage_status == "covered"
        assert set(cessation.evidence_ids) == {event.id for event in historical_events}
        assert cessation.confirmation_status == "detected"
        assert "not proof" in cessation.explanation.lower()
        db.close()
    finally:
        teardown_db()


def test_caregiver_can_confirm_only_a_fully_covered_cessation_as_resolved():
    setup_db()
    try:
        from app.core.database import get_db
        from app.core.change_enums import ChangeDirection, ChangeType
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="person-resolved-transition", name="Resolved transition recipient")
        caregiver = Caregiver(
            id="caregiver-resolved-transition",
            name="Resolved transition caregiver",
            email="resolved-transition@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        event = CareEvent(
            id="resolved-transition-event",
            person_id=person.id,
            event_type="fall",
            status="recorded",
            occurred_at=datetime.now(timezone.utc) - timedelta(days=60),
            title="Earlier recorded fall",
            created_by_caregiver_id=caregiver.id,
        )
        db.add(event)
        db.flush()
        cessation = Change(
            id="resolved-transition-change",
            person_id=person.id,
            subject_type="fall",
            subject_id="",
            change_type=ChangeType.CESSATION,
            change_direction=ChangeDirection.DECREASING,
            previous_state="Three recorded falls in the historical window",
            current_state="No falls recorded in the fully covered current window",
            previous_count=3,
            current_count=0,
            baseline_coverage_status="covered",
            current_coverage_status="covered",
            evidence_ids=[event.id],
            explanation="Cessation candidate for caregiver review.",
            confirmation_status="detected",
            is_active=True,
        )
        db.add(cessation)
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        db.close()

        client = TestClient(app)
        url = f"/api/v1/change/changes/{person.id}/{cessation.id}/confirmation"
        response = client.post(
            url,
            json={
                "status": "resolved",
                "reason": "The caregiver confirmed the previously recurring issue has resolved.",
                "evidence_ids": [event.id],
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["new_status"] == "resolved"

        db = TestingSessionLocal()
        saved = db.query(Change).filter(Change.id == cessation.id).one()
        transition = db.query(ChangeConfirmationEvent).filter(
            ChangeConfirmationEvent.change_id == cessation.id
        ).one()
        assert saved.confirmation_status == "resolved"
        assert transition.new_status == "resolved"
        assert transition.actor_caregiver_id == caregiver.id
        db.close()
    finally:
        teardown_db()


def test_increase_assessment_cannot_be_marked_resolved():
    setup_db()
    try:
        from app.core.database import get_db
        from app.core.change_enums import ChangeDirection, ChangeType
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="person-not-cessation", name="Not cessation recipient")
        caregiver = Caregiver(
            id="caregiver-not-cessation",
            name="Not cessation caregiver",
            email="not-cessation@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        event = CareEvent(
            id="not-cessation-event",
            person_id=person.id,
            event_type="fall",
            status="recorded",
            occurred_at=datetime.now(timezone.utc) - timedelta(days=2),
            title="Recent recorded fall",
            created_by_caregiver_id=caregiver.id,
        )
        db.add(event)
        db.flush()
        change = Change(
            id="not-cessation-change",
            person_id=person.id,
            subject_type="fall",
            subject_id="",
            change_type=ChangeType.INCREASE,
            change_direction=ChangeDirection.INCREASING,
            previous_state="Earlier recorded falls",
            current_state="More recorded falls",
            previous_count=1,
            current_count=3,
            baseline_coverage_status="covered",
            current_coverage_status="covered",
            evidence_ids=[event.id],
            explanation="Increase candidate.",
            confirmation_status="detected",
            is_active=True,
        )
        db.add(change)
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        db.close()

        client = TestClient(app)
        response = client.post(
            f"/api/v1/change/changes/{person.id}/{change.id}/confirmation",
            json={
                "status": "resolved",
                "reason": "The caregiver says the issue resolved.",
                "evidence_ids": [event.id],
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 422
    finally:
        teardown_db()

def test_resolution_rejects_unrelated_same_person_evidence():
    setup_db()
    try:
        from app.core.database import get_db
        from app.core.change_enums import ChangeDirection, ChangeType
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="person-resolution-lineage", name="Resolution lineage recipient")
        caregiver = Caregiver(
            id="caregiver-resolution-lineage",
            name="Resolution lineage caregiver",
            email="resolution-lineage@example.com",
            relationship="Family",
            person_id=person.id,
        )
        linked_event = CareEvent(
            id="resolution-linked-event",
            person_id=person.id,
            event_type="fall",
            status="recorded",
            occurred_at=datetime.now(timezone.utc) - timedelta(days=60),
            title="Earlier event linked to cessation",
            created_by_caregiver_id=caregiver.id,
        )
        unrelated_event = CareEvent(
            id="resolution-unrelated-event",
            person_id=person.id,
            event_type="sleep_observation",
            status="recorded",
            occurred_at=datetime.now(timezone.utc) - timedelta(days=2),
            title="Unrelated event from the same care record",
            created_by_caregiver_id=caregiver.id,
        )
        db.add_all([person, caregiver, linked_event, unrelated_event])
        db.flush()
        change = Change(
            id="resolution-lineage-change",
            person_id=person.id,
            subject_type="fall",
            subject_id="",
            change_type=ChangeType.CESSATION,
            change_direction=ChangeDirection.DECREASING,
            previous_state="Earlier recorded falls",
            current_state="No falls recorded in a fully covered window",
            previous_count=3,
            current_count=0,
            baseline_coverage_status="covered",
            current_coverage_status="covered",
            evidence_ids=[linked_event.id],
            explanation="Cessation candidate.",
            confirmation_status="detected",
            is_active=True,
        )
        db.add(change)
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        db.close()

        response = TestClient(app).post(
            f"/api/v1/change/changes/{person.id}/{change.id}/confirmation",
            json={
                "status": "resolved",
                "reason": "The caregiver confirms resolution.",
                "evidence_ids": [unrelated_event.id],
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 422, response.text
        assert "source records linked to this change assessment" in response.text
    finally:
        teardown_db()



def test_caregiver_confirmed_situation_trajectory_states_are_scoped_and_audited():
    setup_db()
    try:
        from app.core.database import get_db
        from app.core.change_enums import SituationState, SituationType
        from app.models.change import Situation
        from app.models.care_continuity import CareStateRevision

        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="person-situation-trajectory", name="Situation trajectory recipient")
        caregiver = Caregiver(
            id="caregiver-situation-trajectory",
            name="Situation trajectory caregiver",
            email="situation-trajectory@example.com",
            relationship="Family",
            person_id=person.id,
        )
        other_person = Person(id="person-situation-trajectory-other", name="Other recipient")
        other_caregiver = Caregiver(
            id="caregiver-situation-trajectory-other",
            name="Other caregiver",
            email="situation-trajectory-other@example.com",
            relationship="Family",
            person_id=other_person.id,
        )
        db.add_all([person, caregiver, other_person, other_caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        source = CareEvent(
            id="situation-trajectory-source",
            person_id=person.id,
            event_type="fall",
            status="recorded",
            occurred_at=now - timedelta(days=3),
            title="Recorded fall observation",
            created_by_caregiver_id=caregiver.id,
        )
        other_source = CareEvent(
            id="situation-trajectory-other-source",
            person_id=other_person.id,
            event_type="fall",
            status="recorded",
            occurred_at=now - timedelta(days=3),
            title="Other person's fall observation",
            created_by_caregiver_id=other_caregiver.id,
        )
        situation = Situation(
            id="situation-trajectory-record",
            person_id=person.id,
            situation_type=SituationType.UNKNOWN,
            state=SituationState.ACTIVE,
            title="Recorded mobility concern",
            description="A situation linked to recorded fall observations.",
            signal_ids=[source.id],
            signal_types=["fall"],
            temporal_start=now - timedelta(days=7),
            temporal_end=now - timedelta(days=3),
            change_ids=[],
            pattern_ids=[],
            context={},
        )
        other_situation = Situation(
            id="situation-trajectory-other-record",
            person_id=other_person.id,
            situation_type=SituationType.UNKNOWN,
            state=SituationState.ACTIVE,
            title="Other person's mobility concern",
            signal_ids=[other_source.id],
            signal_types=["fall"],
            temporal_start=now - timedelta(days=7),
            temporal_end=now - timedelta(days=3),
            change_ids=[],
            pattern_ids=[],
            context={},
        )
        db.add_all([source, other_source, situation, other_situation])
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        person_id = person.id
        situation_id = situation.id
        db.close()

        client = TestClient(app)
        url = f"/api/v1/change/situations/{person_id}/{situation_id}/state"
        states = ["worsening", "improving", "resolved", "active", "unknown"]
        reasons = [
            "The caregiver reports the situation has worsened based on the linked record.",
            "The caregiver reports improvement based on the linked record.",
            "The caregiver confirms the situation has resolved.",
            "The caregiver is reopening the situation for continued review.",
            "The caregiver cannot determine the current trajectory.",
        ]
        for state, reason in zip(states, reasons):
            response = client.post(
                url,
                json={"state": state, "reason": reason, "evidence_ids": [source.id]},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert response.status_code == 200, response.text
            assert response.json()["new_state"] == state

        final = client.get(
            f"/api/v1/change/situations/{person_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert final.status_code == 200, final.text
        saved = next(item for item in final.json() if item["id"] == situation_id)
        assert saved["state"] == "unknown"
        history = saved["context"]["state_history"]
        assert [item["new_state"] for item in history] == states
        assert all(item["source"] == "caregiver_confirmed" for item in history)
        assert all(item["evidence_ids"] == [source.id] for item in history)

        db = TestingSessionLocal()
        revisions = db.query(CareStateRevision).filter(
            CareStateRevision.person_id == person_id,
            CareStateRevision.target_type == "situations",
            CareStateRevision.target_id == situation_id,
        ).all()
        assert len(revisions) == 6  # create plus five caregiver-confirmed transitions
        db.close()

        cross_person = client.post(
            f"/api/v1/change/situations/{other_person.id}/{other_situation.id}/state",
            json={
                "state": "resolved",
                "reason": "Attempt to update another person's situation.",
                "evidence_ids": [other_source.id],
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert cross_person.status_code == 403

        unlinked_evidence = client.post(
            url,
            json={
                "state": "improving",
                "reason": "Attempt to use another person's source record.",
                "evidence_ids": [other_source.id],
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert unlinked_evidence.status_code == 422

        empty_reason = client.post(
            url,
            json={
                "state": "active",
                "reason": "   ",
                "evidence_ids": [source.id],
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert empty_reason.status_code == 422
        assert "non-empty reason" in empty_reason.text
    finally:
        teardown_db()


def test_situation_detail_returns_linked_source_records_with_person_scope():
    setup_db()
    try:
        from app.core.database import get_db
        from app.core.change_enums import SituationState, SituationType
        from app.models.change import Situation

        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="person-situation-detail", name="Situation detail recipient")
        caregiver = Caregiver(
            id="caregiver-situation-detail",
            name="Situation detail caregiver",
            email="situation-detail@example.com",
            relationship="Family",
            person_id=person.id,
        )
        other_person = Person(id="person-situation-detail-other", name="Other situation recipient")
        other_caregiver = Caregiver(
            id="caregiver-situation-detail-other",
            name="Other situation caregiver",
            email="situation-detail-other@example.com",
            relationship="Family",
            person_id=other_person.id,
        )
        db.add_all([person, caregiver, other_person, other_caregiver])
        db.flush()
        evidence = Evidence(
            id="situation-detail-evidence",
            person_id=person.id,
            type="care_note",
            source_text="The caregiver recorded a mobility observation for review.",
            uploaded_by_caregiver_id=caregiver.id,
            reported_by_label="Family caregiver",
            evidence_status="verified",
            occurred_at=datetime.now(timezone.utc) - timedelta(days=2),
        )
        event = CareEvent(
            id="situation-detail-event",
            person_id=person.id,
            event_type="mobility",
            status="recorded",
            occurred_at=datetime.now(timezone.utc) - timedelta(days=2),
            title="Mobility observation",
            description="A caregiver-recorded mobility observation.",
            evidence_ids=[evidence.id],
            created_by_caregiver_id=caregiver.id,
        )
        other_event = CareEvent(
            id="situation-detail-other-event",
            person_id=other_person.id,
            event_type="mobility",
            status="recorded",
            occurred_at=datetime.now(timezone.utc) - timedelta(days=2),
            title="Other person's mobility observation",
            created_by_caregiver_id=other_caregiver.id,
        )
        situation = Situation(
            id="situation-detail-record",
            person_id=person.id,
            situation_type=SituationType.UNKNOWN,
            state=SituationState.ACTIVE,
            title="Mobility situation",
            description="A saved situation linked to the mobility observation.",
            signal_ids=[event.id],
            signal_types=["mobility"],
            temporal_start=datetime.now(timezone.utc) - timedelta(days=3),
            temporal_end=datetime.now(timezone.utc) - timedelta(days=2),
            change_ids=[],
            pattern_ids=[],
            context={},
        )
        other_situation = Situation(
            id="situation-detail-other-record",
            person_id=other_person.id,
            situation_type=SituationType.UNKNOWN,
            state=SituationState.ACTIVE,
            title="Other mobility situation",
            description="Other person's saved situation.",
            signal_ids=[other_event.id],
            signal_types=["mobility"],
            temporal_start=datetime.now(timezone.utc) - timedelta(days=3),
            temporal_end=datetime.now(timezone.utc) - timedelta(days=2),
            change_ids=[],
            pattern_ids=[],
            context={},
        )
        db.add_all([evidence, event, other_event, situation, other_situation])
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        person_id = person.id
        situation_id = situation.id
        other_person_id = other_person.id
        other_situation_id = other_situation.id
        db.close()

        client = TestClient(app)
        response = client.get(
            f"/api/v1/change/situations/{person_id}/{situation_id}/detail",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text
        detail = response.json()
        source_ids = {record["id"] for record in detail["source_records"]}
        assert event.id in source_ids
        assert evidence.id in source_ids
        assert any(record["title"] == "Mobility observation" for record in detail["source_records"])
        assert any("caregiver recorded a mobility observation" in (record["excerpt"] or "") for record in detail["source_records"])

        cross_person = client.get(
            f"/api/v1/change/situations/{other_person_id}/{other_situation_id}/detail",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert cross_person.status_code == 403
    finally:
        teardown_db()

def test_numeric_observation_change_excludes_cross_person_source_evidence():
    setup_db()
    try:
        db = TestingSessionLocal()
        owner = Person(id="numeric-owner-person", name="Observation owner")
        other = Person(id="numeric-other-person", name="Other person")
        owner_caregiver = Caregiver(
            id="numeric-owner-caregiver", name="Owner caregiver",
            email="numeric-owner@example.com", relationship="Family", person_id=owner.id,
        )
        other_caregiver = Caregiver(
            id="numeric-other-caregiver", name="Other caregiver",
            email="numeric-other@example.com", relationship="Family", person_id=other.id,
        )
        db.add_all([owner, other, owner_caregiver, other_caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        owner_evidence = Evidence(
            id="numeric-owner-evidence", person_id=owner.id, type="measurement",
            source_text="Instrument recorded 10 kg.", uploaded_by_caregiver_id=owner_caregiver.id,
        )
        other_evidence = Evidence(
            id="numeric-other-evidence", person_id=other.id, type="measurement",
            source_text="Instrument recorded 90 kg.", uploaded_by_caregiver_id=other_caregiver.id,
        )
        db.add_all([owner_evidence, other_evidence])
        db.flush()
        valid_prior = EvidenceObservation(
            id="numeric-owner-prior-observation", person_id=owner.id,
            evidence_id=owner_evidence.id, observation_kind="instrument_measurement",
            epistemic_status="observed", subject_label="Person", attribute="weight",
            normalized_value="10", units="kg", observed_at=now - timedelta(days=7),
            source_passage="10 kg", source_span_start=20, source_span_end=25,
            extraction_method="manual", extraction_version="test-v1",
            created_by_caregiver_id=owner_caregiver.id,
        )
        invalid_cross_person = EvidenceObservation(
            id="numeric-cross-person-observation", person_id=owner.id,
            evidence_id=other_evidence.id, observation_kind="instrument_measurement",
            epistemic_status="observed", subject_label="Person", attribute="weight",
            normalized_value="90", units="kg", observed_at=now,
            source_passage="90 kg", source_span_start=20, source_span_end=25,
            extraction_method="manual", extraction_version="test-v1",
            created_by_caregiver_id=owner_caregiver.id,
        )
        db.add_all([valid_prior, invalid_cross_person])
        db.commit()

        from app.services.change_detection import detect_numeric_observation_changes
        changes = detect_numeric_observation_changes(db, owner.id, now)
        assert changes == []
        assert db.query(Change).filter(
            Change.person_id == owner.id,
            Change.subject_type == "numeric_measurement",
        ).count() == 0
        db.close()
    finally:
        teardown_db()

def test_numeric_observation_history_bound_applies_after_superseded_versions_are_excluded():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="numeric-lineage-person", name="Lineage recipient")
        caregiver = Caregiver(
            id="numeric-lineage-caregiver", name="Lineage caregiver",
            email="numeric-lineage@example.com", relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        evidence_rows = []
        for index, value in enumerate(("10", "12", "14")):
            evidence = Evidence(
                id=f"numeric-lineage-evidence-{index}", person_id=person.id,
                type="measurement", source_text=f"Instrument recorded {value} kg.",
                uploaded_by_caregiver_id=caregiver.id,
            )
            db.add(evidence)
            evidence_rows.append(evidence)
        db.flush()
        prior = EvidenceObservation(
            id="z-obsolete-observation", person_id=person.id, evidence_id=evidence_rows[0].id,
            observation_kind="instrument_measurement", epistemic_status="observed",
            subject_label="Person", attribute="weight", normalized_value="10", units="kg",
            observed_at=now - timedelta(days=1), source_passage="10 kg",
            source_span_start=0, source_span_end=5, extraction_method="manual",
            extraction_version="test-v1", created_by_caregiver_id=caregiver.id,
        )
        correction = EvidenceObservation(
            id="a-corrected-observation", person_id=person.id, evidence_id=evidence_rows[1].id,
            supersedes_observation_id=prior.id, correction_rationale="Caregiver corrected the value.",
            observation_kind="instrument_measurement", epistemic_status="observed",
            subject_label="Person", attribute="weight", normalized_value="12", units="kg",
            observed_at=now - timedelta(days=1), source_passage="12 kg",
            source_span_start=0, source_span_end=5, extraction_method="manual",
            extraction_version="test-v1", created_by_caregiver_id=caregiver.id,
        )
        current = EvidenceObservation(
            id="b-current-observation", person_id=person.id, evidence_id=evidence_rows[2].id,
            observation_kind="instrument_measurement", epistemic_status="observed",
            subject_label="Person", attribute="weight", normalized_value="14", units="kg",
            observed_at=now, source_passage="14 kg", source_span_start=0, source_span_end=5,
            extraction_method="manual", extraction_version="test-v1",
            created_by_caregiver_id=caregiver.id,
        )
        db.add_all([prior, correction, current])
        db.commit()

        from app.services.change_detection import detect_numeric_observation_changes
        changes = detect_numeric_observation_changes(db, person.id, now, max_observations=2)
        assert len(changes) == 1
        assert changes[0].previous_state == "12 kg"
        assert changes[0].current_state == "14 kg"
        assert set(changes[0].evidence_ids) == {correction.id, current.id}
        db.close()
    finally:
        teardown_db()

def test_subject_change_assessment_does_not_borrow_domain_coverage():
    from app.services.change_detection import _assess_change_coverage
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="subject-coverage-change-person", name="Subject coverage")
        caregiver = Caregiver(
            id="subject-coverage-change-caregiver", name="Coverage caregiver",
            email="subject-coverage-change@example.com", relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        db.add(ObservationCoverage(
            id="subject-coverage-change-domain-record",
            person_id=person.id, subject_type="fall",
            window_start=now - timedelta(days=180), window_end=now,
            coverage_status="covered", source_evidence_ids=[],
            rationale="Domain-wide observation coverage only.",
            recorded_by_caregiver_id=caregiver.id,
        ))
        db.commit()

        domain_scope = _assess_change_coverage(
            db, person.id, "fall", None, now - timedelta(days=180), now
        )
        subject_scope = _assess_change_coverage(
            db, person.id, "fall", "specific-fall-concern",
            now - timedelta(days=180), now,
        )
        assert domain_scope["coverage_status"] == "covered"
        assert subject_scope["coverage_status"] == "unknown"
        assert subject_scope["coverage_fraction"] is None
        assert subject_scope["records"] == []
        assert "Subject-level observation coverage is not recorded" in subject_scope["limitations"][0]
        db.close()
    finally:
        teardown_db()

def test_subject_baseline_does_not_use_domain_wide_coverage_as_its_denominator():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="subject-baseline-coverage-person", name="Subject baseline")
        caregiver = Caregiver(
            id="subject-baseline-coverage-caregiver", name="Baseline caregiver",
            email="subject-baseline-coverage@example.com", relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        events = []
        for index, days_ago in enumerate((180, 150, 120, 90, 60)):
            event = CareEvent(
                id=f"subject-baseline-event-{index}", person_id=person.id,
                event_type="fall", status="recorded",
                occurred_at=now - timedelta(days=days_ago),
                title=f"Subject fall {index}", created_by_caregiver_id=caregiver.id,
            )
            db.add(event)
            events.append(event)
        db.flush()
        for index, event in enumerate(events):
            db.add(CareAssertion(
                id=f"subject-baseline-assertion-{index}", person_id=person.id,
                subject_type="fall", subject_id="specific-fall-concern",
                field="occurrence", assertion_kind="event",
                asserted_value=f"Fall occurrence {index}", source_event_id=event.id,
                source_label="caregiver report", assertion_status="accepted",
                epistemic_state="reported",
            ))
        db.add(ObservationCoverage(
            id="subject-baseline-domain-coverage", person_id=person.id,
            subject_type="fall", window_start=now - timedelta(days=200),
            window_end=now - timedelta(days=42), coverage_status="covered",
            source_evidence_ids=[], rationale="Domain coverage only.",
            recorded_by_caregiver_id=caregiver.id,
        ))
        db.commit()

        from app.services.baseline import build_baseline
        baseline = build_baseline(
            db, person.id, "fall", "specific-fall-concern", now
        )
        assert baseline is not None
        assert baseline.coverage_status == "unknown"
        assert baseline.observation_density is None
        assert baseline.is_stable is False
        assert baseline.frequency_per_period is None
        assert baseline.confidence.value == "low"
        db.close()
    finally:
        teardown_db()



def test_longitudinal_source_fingerprint_tracks_evidence_linked_assertions_observations_and_reviews(monkeypatch):
    setup_db()
    try:
        from app.services.change_detection import _change_source_snapshot_fingerprint

        db = TestingSessionLocal()
        person = Person(id="fingerprint-person", name="Fingerprint Person")
        caregiver = Caregiver(
            id="fingerprint-caregiver",
            name="Fingerprint Caregiver",
            email="fingerprint@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        evidence = Evidence(
            id="fingerprint-evidence",
            person_id=person.id,
            type="document",
            source_text="A caregiver supplied source document.",
            uploaded_by_caregiver_id=caregiver.id,
            evidence_status="active",
        )
        event = CareEvent(
            id="fingerprint-event",
            person_id=person.id,
            event_type="mobility",
            status="recorded",
            title="Needed help standing",
            evidence_ids=[evidence.id],
            created_by_caregiver_id=caregiver.id,
        )
        db.add_all([evidence, event])
        db.flush()

        fingerprint = _change_source_snapshot_fingerprint(
            db, person.id, [event], "mobility", None
        )

        # Document assertions are often evidence-linked without a CareEvent FK.
        # They must still invalidate a derived assessment when their state changes.
        assertion = CareAssertion(
            id="fingerprint-assertion",
            person_id=person.id,
            subject_type="person",
            subject_id=person.id,
            field="mobility",
            asserted_value="Needs one-person assistance",
            source_label="Care document",
            evidence_ids=[evidence.id],
            assertion_status="accepted",
            epistemic_state="reported",
            created_by_caregiver_id=caregiver.id,
        )
        db.add(assertion)
        db.flush()
        assertion_fingerprint = _change_source_snapshot_fingerprint(
            db, person.id, [event], "mobility", None
        )
        assert assertion_fingerprint != fingerprint
        fingerprint = assertion_fingerprint

        observation = EvidenceObservation(
            id="fingerprint-observation",
            person_id=person.id,
            evidence_id=evidence.id,
            observation_kind="mobility",
            epistemic_status="reported",
            subject_label="Person",
            attribute="mobility",
            value_text="Needs one-person assistance",
            source_passage="The person needs one-person assistance.",
            source_span_start=0,
            source_span_end=45,
            extraction_method="test",
            extraction_version="test-v1",
            created_by_caregiver_id=caregiver.id,
        )
        db.add(observation)
        db.flush()
        observation_fingerprint = _change_source_snapshot_fingerprint(
            db, person.id, [event], "mobility", None
        )
        assert observation_fingerprint != fingerprint
        fingerprint = observation_fingerprint

        review = EvidenceReviewRecord(
            id="fingerprint-evidence-review",
            person_id=person.id,
            evidence_id=evidence.id,
            review_type="quality",
            outcome="adequate",
            rationale="The source is legible.",
            criteria=["legibility"],
            policy_version="test-v1",
            source_attribution_snapshot="Care document supplied by caregiver",
            reviewed_by_caregiver_id=caregiver.id,
        )
        analysis = CaptureAnalysis(
            id="fingerprint-analysis",
            person_id=person.id,
            caregiver_id=caregiver.id,
            source_evidence_id=evidence.id,
            source_text=evidence.source_text,
            extraction_status="completed",
            candidates=[],
        )
        db.add_all([review, analysis])
        db.flush()
        document_review = DocumentReviewEvent(
            id="fingerprint-document-review",
            analysis_id=analysis.id,
            person_id=person.id,
            caregiver_id=caregiver.id,
            source_evidence_id=evidence.id,
            candidate_index=0,
            decision_version=1,
            decision="accept",
            rationale="Caregiver accepted the grounded candidate.",
            before_state={"status": "pending"},
            after_state={"status": "accepted"},
            resulting_assertion_id=assertion.id,
        )
        db.add(document_review)
        db.flush()
        reviewed_fingerprint = _change_source_snapshot_fingerprint(
            db, person.id, [event], "mobility", None
        )
        assert reviewed_fingerprint != fingerprint
        fingerprint = reviewed_fingerprint

        correction = Correction(
            id="fingerprint-assertion-correction",
            person_id=person.id,
            target_type="care_assertion",
            target_id=assertion.id,
            original_text="Needs one-person assistance",
            corrected_text="Needs two-person assistance",
            reason="The caregiver corrected the number of people needed.",
            caregiver_id=caregiver.id,
            processing_status="completed",
            processed_at=datetime.now(timezone.utc),
        )
        db.add(correction)
        db.flush()
        correction_fingerprint = _change_source_snapshot_fingerprint(
            db, person.id, [event], "mobility", None
        )
        assert correction_fingerprint != fingerprint
        fingerprint = correction_fingerprint

        # Changing the registered domain vocabulary/version is itself a
        # semantic assessment input and must force a new source fingerprint.
        monkeypatch.setattr(
            "app.services.change_detection.FUNCTIONAL_DOMAIN_REGISTRY_VERSION",
            "functional-care-domains-test-v2",
        )
        taxonomy_fingerprint = _change_source_snapshot_fingerprint(
            db, person.id, [event], "mobility", None
        )
        assert taxonomy_fingerprint != fingerprint
        db.close()
    finally:
        teardown_db()


def test_numeric_observation_assessment_is_retired_when_its_source_evidence_is_deleted():
    setup_db()
    try:
        from app.services.change_detection import detect_numeric_observation_changes

        db = TestingSessionLocal()
        person = Person(id="numeric-retirement-person", name="Numeric Retirement Person")
        caregiver = Caregiver(
            id="numeric-retirement-caregiver",
            name="Numeric Retirement Caregiver",
            email="numeric-retirement@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        evidence = Evidence(
            id="numeric-retirement-evidence",
            person_id=person.id,
            type="measurement_record",
            source_text="Two dated measurements.",
            uploaded_by_caregiver_id=caregiver.id,
            evidence_status="active",
        )
        db.add(evidence)
        db.flush()
        db.add_all([
            EvidenceObservation(
                id="numeric-retirement-observation-1",
                person_id=person.id,
                evidence_id=evidence.id,
                observation_kind="instrument_measurement",
                epistemic_status="observed",
                subject_label="Person",
                attribute="weight",
                normalized_value="70",
                units="kg",
                observed_at=datetime.now(timezone.utc) - timedelta(days=14),
                source_passage="Weight: 70 kg",
                source_span_start=0,
                source_span_end=13,
                extraction_method="test",
                extraction_version="test-v1",
                created_by_caregiver_id=caregiver.id,
            ),
            EvidenceObservation(
                id="numeric-retirement-observation-2",
                person_id=person.id,
                evidence_id=evidence.id,
                observation_kind="instrument_measurement",
                epistemic_status="observed",
                subject_label="Person",
                attribute="weight",
                normalized_value="72",
                units="kg",
                observed_at=datetime.now(timezone.utc) - timedelta(days=7),
                source_passage="Weight: 72 kg",
                source_span_start=0,
                source_span_end=13,
                extraction_method="test",
                extraction_version="test-v1",
                created_by_caregiver_id=caregiver.id,
            ),
        ])
        db.commit()

        detected = detect_numeric_observation_changes(db, person.id)
        db.flush()
        assert len(detected) == 1
        prior_assessment = detected[0]
        assert prior_assessment.is_active is True
        assert prior_assessment.source_snapshot_fingerprint

        # The measurement IDs and numeric values have not changed, but a new
        # evidence review must still produce a new reproducible assessment version.
        db.add(EvidenceReviewRecord(
            id="numeric-retirement-review",
            person_id=person.id,
            evidence_id=evidence.id,
            review_type="quality",
            outcome="limited",
            rationale="The measurement source is only partially complete.",
            criteria=["record_completeness"],
            policy_version="test-v1",
            source_attribution_snapshot="Measurement document",
            reviewed_by_caregiver_id=caregiver.id,
        ))
        db.commit()
        after_review = detect_numeric_observation_changes(db, person.id)
        db.flush()
        assert len(after_review) == 1
        assert after_review[0].id != prior_assessment.id
        assert after_review[0].source_snapshot_fingerprint != prior_assessment.source_snapshot_fingerprint
        db.refresh(prior_assessment)
        assert prior_assessment.is_active is False
        prior_assessment = after_review[0]

        evidence.evidence_status = "deleted_by_caregiver"
        db.commit()

        after_deletion = detect_numeric_observation_changes(db, person.id)
        db.flush()
        assert after_deletion == []
        db.refresh(prior_assessment)
        assert prior_assessment.is_active is False
        assert "source observations are no longer eligible" in prior_assessment.explanation
        db.close()
    finally:
        teardown_db()


@pytest.mark.parametrize(
    "review_type,outcome",
    [("reliability", "contested"), ("quality", "insufficient")],
)
def test_numeric_assessment_retires_when_latest_source_review_blocks_measurement(review_type, outcome):
    setup_db()
    try:
        from app.services.change_detection import detect_numeric_observation_changes

        db = TestingSessionLocal()
        person = Person(id="numeric-review-gate-person", name="Numeric Review Gate Person")
        caregiver = Caregiver(
            id="numeric-review-gate-caregiver",
            name="Numeric Review Gate Caregiver",
            email="numeric-review-gate@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        evidence = Evidence(
            id="numeric-review-gate-evidence",
            person_id=person.id,
            type="measurement_record",
            source_text="Two source-bound numeric readings.",
            uploaded_by_caregiver_id=caregiver.id,
            evidence_status="active",
        )
        db.add(evidence)
        db.flush()
        now = datetime.now(timezone.utc)
        db.add_all([
            EvidenceObservation(
                id="numeric-review-gate-observation-a",
                person_id=person.id,
                evidence_id=evidence.id,
                observation_kind="instrument_measurement",
                epistemic_status="observed",
                subject_label="Person",
                attribute="weight",
                normalized_value="70",
                units="kg",
                observed_at=now - timedelta(days=7),
                occurred_at_precision="exact",
                source_passage="70 kg",
                source_span_start=0,
                source_span_end=5,
                extraction_method="test",
                extraction_version="test-v1",
                created_by_caregiver_id=caregiver.id,
            ),
            EvidenceObservation(
                id="numeric-review-gate-observation-b",
                person_id=person.id,
                evidence_id=evidence.id,
                observation_kind="instrument_measurement",
                epistemic_status="observed",
                subject_label="Person",
                attribute="weight",
                normalized_value="72",
                units="kg",
                observed_at=now,
                occurred_at_precision="exact",
                source_passage="72 kg",
                source_span_start=0,
                source_span_end=5,
                extraction_method="test",
                extraction_version="test-v1",
                created_by_caregiver_id=caregiver.id,
            ),
        ])
        db.commit()

        initial = detect_numeric_observation_changes(db, person.id, now)
        db.flush()
        assert len(initial) == 1
        prior_transition = initial[0]
        assert prior_transition.is_active is True

        db.add(EvidenceReviewRecord(
            id=f"numeric-review-gate-{review_type}",
            person_id=person.id,
            evidence_id=evidence.id,
            review_type=review_type,
            outcome=outcome,
            rationale="The source cannot support a current numeric comparison.",
            criteria=["source_reliability"],
            policy_version="test-v1",
            source_attribution_snapshot="Caregiver review",
            reviewed_by_caregiver_id=caregiver.id,
        ))
        db.commit()

        reassessed = detect_numeric_observation_changes(db, person.id, now)
        db.flush()
        assert reassessed == []
        db.refresh(prior_transition)
        assert prior_transition.is_active is False
        assert "fewer than two eligible" in prior_transition.explanation

        # A later append-only review can restore eligibility without mutating
        # or reactivating the historical transition.
        recovery_outcome = "supported" if review_type == "reliability" else "sufficient"
        db.add(EvidenceReviewRecord(
            id=f"numeric-review-gate-{review_type}-recovery",
            person_id=person.id,
            evidence_id=evidence.id,
            review_type=review_type,
            outcome=recovery_outcome,
            rationale="A later review supports use of the source for descriptive comparison.",
            criteria=["source_reliability"],
            policy_version="test-v2",
            source_attribution_snapshot="Caregiver follow-up review",
            reviewed_by_caregiver_id=caregiver.id,
            created_at=now + timedelta(seconds=1),
        ))
        db.commit()
        restored = detect_numeric_observation_changes(db, person.id, now)
        db.flush()
        assert len(restored) == 1
        assert restored[0].id != prior_transition.id
        assert restored[0].is_active is True
        db.refresh(prior_transition)
        assert prior_transition.is_active is False
        db.close()
    finally:
        teardown_db()


def test_assertion_transition_is_retired_when_latest_source_assertion_is_withdrawn():
    setup_db()
    try:
        from app.services.change_detection import detect_assertion_changes

        db = TestingSessionLocal()
        person = Person(id="assertion-retirement-person", name="Assertion Retirement Person")
        caregiver = Caregiver(
            id="assertion-retirement-caregiver",
            name="Assertion Retirement Caregiver",
            email="assertion-retirement@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        earlier = CareAssertion(
            id="assertion-retirement-earlier",
            person_id=person.id,
            subject_type="person",
            subject_id=person.id,
            field="mobility",
            assertion_kind="time_bound_observation",
            asserted_value="Walked independently",
            source_label="Caregiver report",
            assertion_status="accepted",
            epistemic_state="reported",
            observed_at=now - timedelta(days=14),
            created_by_caregiver_id=caregiver.id,
            evidence_ids=[],
        )
        later = CareAssertion(
            id="assertion-retirement-later",
            person_id=person.id,
            subject_type="person",
            subject_id=person.id,
            field="mobility",
            assertion_kind="time_bound_observation",
            asserted_value="Needs one-person assistance",
            source_label="Caregiver report",
            assertion_status="accepted",
            epistemic_state="reported",
            observed_at=now - timedelta(days=7),
            created_by_caregiver_id=caregiver.id,
            evidence_ids=[],
        )
        db.add_all([earlier, later])
        db.commit()

        detected = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert len(detected) == 1
        prior_transition = detected[0]
        assert prior_transition.is_active is True
        assert prior_transition.source_snapshot_fingerprint

        later.assertion_status = "withdrawn"
        db.commit()

        reassessed = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert reassessed == []
        db.refresh(prior_transition)
        assert prior_transition.is_active is False
        assert "does not reproduce it" in prior_transition.explanation
        db.close()
    finally:
        teardown_db()


def test_assertion_transition_reassesses_when_any_linked_evidence_observation_or_review_changes():
    setup_db()
    try:
        from app.models.capture_analysis import CaptureAnalysis, DocumentReviewEvent
        from app.services.change_detection import detect_assertion_changes

        db = TestingSessionLocal()
        person = Person(id="assertion-dependency-person", name="Assertion Dependency Person")
        caregiver = Caregiver(
            id="assertion-dependency-caregiver",
            name="Assertion Dependency Caregiver",
            email="assertion-dependency@example.com",
            relationship="Family",
            person_id=person.id,
        )
        evidence = Evidence(
            id="assertion-dependency-evidence",
            person_id=person.id,
            type="document",
            source_text="The person needed help standing.",
            uploaded_by_caregiver_id=caregiver.id,
            evidence_status="active",
        )
        db.add_all([person, caregiver, evidence])
        db.flush()
        now = datetime.now(timezone.utc)
        assertions = []
        for index, (value, days_ago) in enumerate((
            ("Walked independently", 14),
            ("Needed one-person assistance", 7),
        )):
            event = CareEvent(
                id=f"assertion-dependency-event-{index}",
                person_id=person.id,
                event_type="mobility",
                status="recorded",
                occurred_at=now - timedelta(days=days_ago),
                occurred_at_precision="exact",
                title=f"Mobility report {index}",
                evidence_ids=[evidence.id],
                created_by_caregiver_id=caregiver.id,
            )
            db.add(event)
            db.flush()
            assertion = CareAssertion(
                id=f"assertion-dependency-claim-{index}",
                person_id=person.id,
                subject_type="person",
                subject_id=person.id,
                field="mobility",
                assertion_kind="time_bound_observation",
                asserted_value=value,
                source_event_id=event.id,
                source_label="Care document",
                evidence_ids=[evidence.id],
                assertion_status="accepted",
                epistemic_state="reported",
                observed_at=now - timedelta(days=days_ago),
                created_by_caregiver_id=caregiver.id,
            )
            db.add(assertion)
            assertions.append(assertion)
        db.commit()

        first = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert len(first) == 1
        active_change = first[0]

        # A correction receipt is part of the assertion's lineage even when
        # the assertion's visible text has not yet changed in this fixture.
        db.add(Correction(
            id="assertion-dependency-correction",
            person_id=person.id,
            target_type="care_assertion",
            target_id=assertions[1].id,
            original_text="Needed one-person assistance",
            corrected_text="Needed two-person assistance",
            reason="Caregiver corrected the assistance level.",
            caregiver_id=caregiver.id,
            processing_status="completed",
            processed_at=now,
        ))
        db.flush()
        after_correction_receipt = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert len(after_correction_receipt) == 1
        assert after_correction_receipt[0].id != active_change.id
        db.refresh(active_change)
        assert active_change.is_active is False
        active_change = after_correction_receipt[0]

        observation = EvidenceObservation(
            id="assertion-dependency-observation",
            person_id=person.id,
            evidence_id=evidence.id,
            observation_kind="mobility",
            epistemic_status="reported",
            subject_label="Person",
            attribute="mobility",
            value_text="Needs one-person assistance",
            source_passage="The person needed help standing.",
            source_span_start=0,
            source_span_end=34,
            extraction_method="test",
            extraction_version="test-v1",
            created_by_caregiver_id=caregiver.id,
        )
        db.add(observation)
        db.flush()
        after_observation = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert len(after_observation) == 1
        assert after_observation[0].id != active_change.id
        db.refresh(active_change)
        assert active_change.is_active is False
        active_change = after_observation[0]

        db.add(EvidenceReviewRecord(
            id="assertion-dependency-evidence-review",
            person_id=person.id,
            evidence_id=evidence.id,
            review_type="quality",
            outcome="adequate",
            rationale="Source reviewed.",
            criteria=["source_identity"],
            policy_version="test-v1",
            source_attribution_snapshot="Care document",
            reviewed_by_caregiver_id=caregiver.id,
            created_at=now - timedelta(seconds=3),
        ))
        db.flush()
        after_evidence_review = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert len(after_evidence_review) == 1
        assert after_evidence_review[0].id != active_change.id
        db.refresh(active_change)
        assert active_change.is_active is False
        active_change = after_evidence_review[0]

        db.add(EvidenceReviewRecord(
            id="assertion-dependency-reliability-contested",
            person_id=person.id,
            evidence_id=evidence.id,
            review_type="reliability",
            outcome="contested",
            rationale="The linked source reliability was challenged.",
            criteria=["source_attribution"],
            policy_version="test-v1",
            source_attribution_snapshot="Contested source attribution",
            reviewed_by_caregiver_id=caregiver.id,
            created_at=now - timedelta(seconds=2),
        ))
        db.flush()
        after_reliability_contest = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert after_reliability_contest == []
        db.refresh(active_change)
        assert active_change.is_active is False

        db.add(EvidenceReviewRecord(
            id="assertion-dependency-reliability-supported",
            person_id=person.id,
            evidence_id=evidence.id,
            review_type="reliability",
            outcome="supported",
            rationale="The source attribution was reviewed and supported.",
            criteria=["source_attribution"],
            policy_version="test-v2",
            source_attribution_snapshot="Supported source attribution",
            reviewed_by_caregiver_id=caregiver.id,
            created_at=now - timedelta(seconds=1),
        ))
        db.flush()
        after_reliability_support = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert len(after_reliability_support) == 1
        assert after_reliability_support[0].id != active_change.id
        db.refresh(active_change)
        assert active_change.is_active is False
        active_change = after_reliability_support[0]

        db.add(EvidenceReviewRecord(
            id="assertion-dependency-quality-insufficient",
            person_id=person.id,
            evidence_id=evidence.id,
            review_type="quality",
            outcome="insufficient",
            rationale="The source lacks enough detail to support this assertion.",
            criteria=["record_completeness"],
            policy_version="test-v2",
            source_attribution_snapshot="Insufficient source detail",
            reviewed_by_caregiver_id=caregiver.id,
            created_at=now - timedelta(seconds=1),
        ))
        db.flush()
        after_quality_insufficient = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert after_quality_insufficient == []
        db.refresh(active_change)
        assert active_change.is_active is False

        db.add(EvidenceReviewRecord(
            id="assertion-dependency-quality-adequate",
            person_id=person.id,
            evidence_id=evidence.id,
            review_type="quality",
            outcome="adequate",
            rationale="The source contains sufficient detail for this report.",
            criteria=["record_completeness"],
            policy_version="test-v3",
            source_attribution_snapshot="Adequate source detail",
            reviewed_by_caregiver_id=caregiver.id,
            created_at=now,
        ))
        db.flush()
        after_quality_adequate = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert len(after_quality_adequate) == 1
        assert after_quality_adequate[0].id != active_change.id
        db.refresh(active_change)
        assert active_change.is_active is False
        active_change = after_quality_adequate[0]

        analysis = CaptureAnalysis(
            id="assertion-dependency-analysis",
            person_id=person.id,
            caregiver_id=caregiver.id,
            source_evidence_id=evidence.id,
            source_text=evidence.source_text,
            extraction_status="completed",
            candidates=[],
        )
        db.add(analysis)
        db.flush()
        db.add(DocumentReviewEvent(
            id="assertion-dependency-document-review",
            analysis_id=analysis.id,
            person_id=person.id,
            caregiver_id=caregiver.id,
            source_evidence_id=evidence.id,
            candidate_index=0,
            decision_version=1,
            decision="accept",
            rationale="Caregiver accepted the candidate.",
            before_state={"status": "pending"},
            after_state={"status": "accepted"},
            resulting_assertion_id=assertions[1].id,
        ))
        db.flush()
        after_document_review = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert len(after_document_review) == 1
        assert after_document_review[0].id != active_change.id
        db.refresh(active_change)
        assert active_change.is_active is False
        active_change = after_document_review[0]

        # "Correct" leaves a candidate pending approval; it must invalidate
        # an earlier acceptance until a new explicit acceptance is recorded.
        db.add(DocumentReviewEvent(
            id="assertion-dependency-document-correction",
            analysis_id=analysis.id,
            person_id=person.id,
            caregiver_id=caregiver.id,
            source_evidence_id=evidence.id,
            candidate_index=0,
            decision_version=2,
            decision="correct",
            rationale="The candidate was corrected and awaits approval.",
            before_state={"status": "accepted"},
            after_state={"status": "corrected_pending_approval"},
            resulting_assertion_id=None,
        ))
        db.flush()
        after_document_correction = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert after_document_correction == []
        db.refresh(active_change)
        assert active_change.is_active is False

        # A subsequent explicit acceptance reactivates the source lineage.
        db.add(DocumentReviewEvent(
            id="assertion-dependency-document-reacceptance",
            analysis_id=analysis.id,
            person_id=person.id,
            caregiver_id=caregiver.id,
            source_evidence_id=evidence.id,
            candidate_index=0,
            decision_version=3,
            decision="accept",
            rationale="The corrected candidate was explicitly accepted.",
            before_state={"status": "corrected_pending_approval"},
            after_state={"status": "accepted"},
            resulting_assertion_id=assertions[1].id,
        ))
        db.flush()
        after_document_reacceptance = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert len(after_document_reacceptance) == 1
        assert after_document_reacceptance[0].id != active_change.id
        active_change = after_document_reacceptance[0]

        # A later rejection has no resulting_assertion_id but must still
        # invalidate the assertion produced by the earlier acceptance.
        db.add(DocumentReviewEvent(
            id="assertion-dependency-document-rejection",
            analysis_id=analysis.id,
            person_id=person.id,
            caregiver_id=caregiver.id,
            source_evidence_id=evidence.id,
            candidate_index=0,
            decision_version=4,
            decision="reject",
            rationale="The previously accepted candidate was rejected on re-review.",
            before_state={"status": "accepted"},
            after_state={"status": "rejected"},
            resulting_assertion_id=None,
        ))
        db.flush()
        after_document_rejection = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert after_document_rejection == []
        db.refresh(active_change)
        assert active_change.is_active is False

        evidence.evidence_status = "deleted_by_caregiver"
        db.commit()
        after_withdrawal = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert after_withdrawal == []
        db.refresh(active_change)
        assert active_change.is_active is False
        assert "does not reproduce it" in active_change.explanation
        db.close()
    finally:
        teardown_db()


def test_unresolved_conflict_suppresses_assertion_transition_until_explicit_resolution():
    setup_db()
    try:
        from app.models.uncertainty import Contradiction, ContradictionResolutionEvent
        from app.services.change_detection import detect_assertion_changes

        db = TestingSessionLocal()
        person = Person(id="assertion-conflict-person", name="Assertion Conflict Person")
        caregiver = Caregiver(
            id="assertion-conflict-caregiver",
            name="Assertion Conflict Caregiver",
            email="assertion-conflict@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        claims = []
        for index, (value, days_ago) in enumerate((
            ("Walked independently", 14),
            ("Needed one-person assistance", 7),
        )):
            claim = CareAssertion(
                id=f"assertion-conflict-claim-{index}",
                person_id=person.id,
                subject_type="person",
                subject_id=person.id,
                field="mobility",
                assertion_kind="time_bound_observation",
                asserted_value=value,
                source_label="Caregiver report",
                assertion_status="accepted",
                epistemic_state="reported",
                observed_at=now - timedelta(days=days_ago),
                created_by_caregiver_id=caregiver.id,
                evidence_ids=[],
            )
            db.add(claim)
            claims.append(claim)
        db.commit()

        initial = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert len(initial) == 1
        original_change = initial[0]

        conflict = Contradiction(
            id="assertion-conflict-record",
            person_id=person.id,
            subject_type="person",
            subject_id=person.id,
            field="mobility",
            description="Two source assertions conflict about the person's mobility.",
            source_assertion_ids=[claim.id for claim in claims],
            evidence_ids=[],
            resolution_status="unresolved",
        )
        db.add(conflict)
        db.commit()

        while_conflicted = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert while_conflicted == []
        db.refresh(original_change)
        assert original_change.is_active is False

        # "qualified" remains an unresolved conflict state in the canonical
        # uncertainty workflow and must not re-enable a transition.
        conflict.resolution_status = "qualified"
        db.commit()
        while_qualified = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert while_qualified == []

        # A resolved label cannot erase an explicitly recorded unresolved
        # remainder; significance must continue treating the evidence as contested.
        conflict.resolution_status = "resolved"
        conflict.unresolved_remainder = "The reports still disagree about transfer assistance."
        db.commit()
        while_remainder_open = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert while_remainder_open == []

        conflict.unresolved_remainder = None
        conflict.resolution_notes = "Caregiver reviewed both reports and resolved the conflict."
        conflict.resolved_at = now
        conflict.resolved_by_caregiver_id = caregiver.id
        db.add(ContradictionResolutionEvent(
            id="assertion-conflict-resolution-event",
            contradiction_id=conflict.id,
            person_id=person.id,
            actor_caregiver_id=caregiver.id,
            previous_status="unresolved",
            new_status="resolved",
            rationale="Caregiver reviewed source chronology.",
            resolution_scope="The later report is retained as the current report.",
            unresolved_remainder=None,
            evidence_ids=[],
        ))
        db.commit()

        after_resolution = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert len(after_resolution) == 1
        assert after_resolution[0].id != original_change.id
        assert after_resolution[0].is_active is True
        db.refresh(original_change)
        assert original_change.is_active is False

        # Conflict rows created before explicit assertion-ID linkage must
        # still gate the matching subject/field scope.
        unlinked_conflict = Contradiction(
            id="assertion-conflict-unlinked-record",
            person_id=person.id,
            subject_type="person",
            subject_id=person.id,
            field="mobility",
            description="An unlinked conflict record still disputes mobility.",
            source_assertion_ids=[],
            evidence_ids=[],
            resolution_status="unresolved",
        )
        db.add(unlinked_conflict)
        db.commit()
        while_unlinked_conflicted = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert while_unlinked_conflicted == []
        db.refresh(after_resolution[0])
        assert after_resolution[0].is_active is False

        unlinked_conflict.resolution_status = "resolved"
        unlinked_conflict.resolution_notes = "The caregiver reviewed the mobility reports."
        unlinked_conflict.resolved_at = now
        unlinked_conflict.resolved_by_caregiver_id = caregiver.id
        db.commit()
        after_unlinked_resolution = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert len(after_unlinked_resolution) == 1
        assert after_unlinked_resolution[0].id != after_resolution[0].id

        # A conflict explicitly scoped to a disjoint historical interval must
        # not suppress later assertions on the same subject and field.
        historical_conflict = Contradiction(
            id="assertion-conflict-historical-window",
            person_id=person.id,
            subject_type="person",
            subject_id=person.id,
            field="mobility",
            description="Historical mobility reports conflicted in an earlier period.",
            source_assertion_ids=[],
            evidence_ids=[],
            effective_from=now - timedelta(days=60),
            effective_to=now - timedelta(days=30),
            resolution_status="unresolved",
        )
        db.add(historical_conflict)
        db.commit()
        after_historical_conflict = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert len(after_historical_conflict) == 1
        assert after_historical_conflict[0].id == after_unlinked_resolution[0].id
        assert after_historical_conflict[0].is_active is True
        db.close()
    finally:
        teardown_db()

def test_event_assessment_distinguishes_multiweek_persistence_from_short_recurrence():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-persistence-boundary", name="Persistence boundary")
        caregiver = Caregiver(
            id="caregiver-persistence-boundary",
            name="Persistence caregiver",
            email="persistence-boundary@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        baseline_event = CareEvent(
            id="persistence-baseline-event",
            person_id=person.id,
            event_type="night_waking",
            status="recorded",
            occurred_at=now - timedelta(days=80),
            occurred_at_precision="exact",
            title="Earlier night waking report",
            created_by_caregiver_id=caregiver.id,
            evidence_ids=[],
        )
        first_current = CareEvent(
            id="persistence-current-one",
            person_id=person.id,
            event_type="night_waking",
            status="recorded",
            occurred_at=now - timedelta(days=30),
            occurred_at_precision="exact",
            title="Night waking reported",
            created_by_caregiver_id=caregiver.id,
            evidence_ids=[],
        )
        second_current = CareEvent(
            id="persistence-current-two",
            person_id=person.id,
            event_type="night_waking",
            status="recorded",
            occurred_at=now - timedelta(days=5),
            occurred_at_precision="exact",
            title="Night waking reported again",
            created_by_caregiver_id=caregiver.id,
            evidence_ids=[],
        )
        db.add_all([baseline_event, first_current, second_current])
        db.commit()

        from app.services.change_detection import detect_event_changes
        initial = detect_event_changes(db, person.id, "night_waking", None, now)
        persistence = next(item for item in initial if item.change_type == ChangeType.PERSISTENCE)
        assert persistence.change_direction == ChangeDirection.UNKNOWN
        assert persistence.persistence_days == 25
        assert persistence.is_persistent is True
        assert "minimum persistence threshold 14 days" in persistence.current_state
        assert "across at least 14 days" in persistence.explanation
        assert "does not prove the issue was continuously present" in persistence.explanation
        assert set(persistence.evidence_ids) == {
            first_current.id, second_current.id,
        }

        # When the same source reports are corrected to a shorter interval,
        # the old persistence classification must retire and be replaced by
        # recurrence; it must not remain active under stale temporal semantics.
        first_current.occurred_at = now - timedelta(days=10)
        second_current.occurred_at = now - timedelta(days=2)
        db.flush()
        revised = detect_event_changes(db, person.id, "night_waking", None, now)
        recurrence = next(item for item in revised if item.change_type == ChangeType.RECURRENCE)
        db.refresh(persistence)
        assert persistence.is_active is False
        assert recurrence.is_active is True
        assert recurrence.persistence_days == 8
        assert recurrence.is_persistent is False
        assert not any(
            item.is_active and item.change_type == ChangeType.PERSISTENCE
            for item in db.query(Change).filter(Change.person_id == person.id).all()
        )
        db.commit()
    finally:
        db.close()
        teardown_db()

def test_unchanged_source_is_reassessed_when_significance_algorithm_version_changes():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-significance-version", name="Significance version")
        caregiver = Caregiver(
            id="caregiver-significance-version",
            name="Significance version caregiver",
            email="significance-version@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        db.add_all([
            CareEvent(
                id="significance-version-baseline",
                person_id=person.id,
                event_type="night_waking",
                status="recorded",
                occurred_at=now - timedelta(days=80),
                occurred_at_precision="exact",
                title="Earlier night waking report",
                created_by_caregiver_id=caregiver.id,
                evidence_ids=[],
            ),
            CareEvent(
                id="significance-version-current-one",
                person_id=person.id,
                event_type="night_waking",
                status="recorded",
                occurred_at=now - timedelta(days=30),
                occurred_at_precision="exact",
                title="Night waking report",
                created_by_caregiver_id=caregiver.id,
                evidence_ids=[],
            ),
            CareEvent(
                id="significance-version-current-two",
                person_id=person.id,
                event_type="night_waking",
                status="recorded",
                occurred_at=now - timedelta(days=5),
                occurred_at_precision="exact",
                title="Night waking report again",
                created_by_caregiver_id=caregiver.id,
                evidence_ids=[],
            ),
        ])
        db.commit()

        from app.services.change_detection import detect_event_changes
        first = detect_event_changes(db, person.id, "night_waking", None, now)
        first_change = next(item for item in first if item.change_type == ChangeType.PERSISTENCE)
        first_assessment = db.query(SignificanceAssessment).filter(
            SignificanceAssessment.id == first_change.significance_assessment_id,
            SignificanceAssessment.person_id == person.id,
        ).one()
        assert first_assessment.algorithm_version == "care-significance-evidence-v6-conservative-baseline"

        first_assessment.algorithm_version = "care-significance-evidence-v1"
        db.flush()
        second = detect_event_changes(db, person.id, "night_waking", None, now)
        second_change = next(item for item in second if item.change_type == ChangeType.PERSISTENCE)
        second_assessment = db.query(SignificanceAssessment).filter(
            SignificanceAssessment.id == second_change.significance_assessment_id,
            SignificanceAssessment.person_id == person.id,
        ).one()

        assert second_change.id != first_change.id
        assert second_assessment.algorithm_version == "care-significance-evidence-v6-conservative-baseline"
        db.refresh(first_change)
        assert first_change.is_active is False
        assert second_change.is_active is True
    finally:
        db.close()
        teardown_db()

def test_numeric_transition_retires_when_latest_source_evidence_is_withdrawn():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="numeric-withdrawn-person", name="Numeric withdrawn person")
        caregiver = Caregiver(
            id="numeric-withdrawn-caregiver", name="Numeric withdrawn caregiver",
            email="numeric-withdrawn@example.com", relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        sources = [
            Evidence(
                id="numeric-withdrawn-source-prior", person_id=person.id,
                type="measurement", source_text="Instrument recorded 10 kg.",
                uploaded_by_caregiver_id=caregiver.id, evidence_status="active",
            ),
            Evidence(
                id="numeric-withdrawn-source-current", person_id=person.id,
                type="measurement", source_text="Instrument recorded 12 kg.",
                uploaded_by_caregiver_id=caregiver.id, evidence_status="active",
            ),
        ]
        db.add_all(sources)
        db.flush()
        observations = [
            EvidenceObservation(
                id="numeric-withdrawn-observation-prior", person_id=person.id,
                evidence_id=sources[0].id, observation_kind="instrument_measurement",
                epistemic_status="observed", subject_label="Person", attribute="weight",
                value_text="10 kg", normalized_value="10", units="kg",
                observed_at=now - timedelta(days=7), occurred_at_precision="exact",
                source_passage="10 kg", source_span_start=0, source_span_end=5,
                extraction_method="manual", extraction_version="test-v1",
                created_by_caregiver_id=caregiver.id,
            ),
            EvidenceObservation(
                id="numeric-withdrawn-observation-current", person_id=person.id,
                evidence_id=sources[1].id, observation_kind="instrument_measurement",
                epistemic_status="observed", subject_label="Person", attribute="weight",
                value_text="12 kg", normalized_value="12", units="kg",
                observed_at=now, occurred_at_precision="exact",
                source_passage="12 kg", source_span_start=0, source_span_end=5,
                extraction_method="manual", extraction_version="test-v1",
                created_by_caregiver_id=caregiver.id,
            ),
        ]
        db.add_all(observations)
        db.commit()

        from app.services.change_detection import detect_numeric_observation_changes
        detected = detect_numeric_observation_changes(db, person.id, now)
        assert len(detected) == 1
        transition = detected[0]
        db.commit()

        sources[1].evidence_status = "withdrawn"
        db.commit()
        assert detect_numeric_observation_changes(db, person.id, now) == []
        db.commit()
        db.refresh(transition)
        assert transition.is_active is False
        assert "fewer than two eligible" in transition.explanation.lower()
        db.close()
    finally:
        teardown_db()

def test_assertion_transition_retires_when_latest_linked_evidence_is_withdrawn():
    setup_db()
    try:
        from app.services.change_detection import detect_assertion_changes

        db = TestingSessionLocal()
        person = Person(id="assertion-evidence-retirement-person", name="Assertion Evidence Retirement Person")
        caregiver = Caregiver(
            id="assertion-evidence-retirement-caregiver",
            name="Assertion Evidence Retirement Caregiver",
            email="assertion-evidence-retirement@example.com",
            relationship="Family",
            person_id=person.id,
        )
        sources = [
            Evidence(
                id="assertion-evidence-retirement-prior", person_id=person.id,
                type="caregiver_report", source_text="Walked independently.",
                uploaded_by_caregiver_id=caregiver.id, evidence_status="active",
            ),
            Evidence(
                id="assertion-evidence-retirement-current", person_id=person.id,
                type="caregiver_report", source_text="Needed one-person assistance.",
                uploaded_by_caregiver_id=caregiver.id, evidence_status="active",
            ),
        ]
        db.add_all([person, caregiver, *sources])
        db.flush()
        now = datetime.now(timezone.utc)
        assertions = [
            CareAssertion(
                id="assertion-evidence-retirement-earlier", person_id=person.id,
                subject_type="person", subject_id=person.id, field="mobility",
                assertion_kind="time_bound_observation",
                asserted_value="Walked independently", source_label="Caregiver report",
                assertion_status="accepted", epistemic_state="reported",
                observed_at=now - timedelta(days=14),
                created_by_caregiver_id=caregiver.id, evidence_ids=[sources[0].id],
            ),
            CareAssertion(
                id="assertion-evidence-retirement-later", person_id=person.id,
                subject_type="person", subject_id=person.id, field="mobility",
                assertion_kind="time_bound_observation",
                asserted_value="Needs one-person assistance", source_label="Caregiver report",
                assertion_status="accepted", epistemic_state="reported",
                observed_at=now - timedelta(days=7),
                created_by_caregiver_id=caregiver.id, evidence_ids=[sources[1].id],
            ),
        ]
        db.add_all(assertions)
        db.commit()

        detected = detect_assertion_changes(db, person.id, now)
        assert len(detected) == 1
        transition = detected[0]
        db.commit()

        sources[1].evidence_status = "withdrawn"
        db.commit()
        assert detect_assertion_changes(db, person.id, now) == []
        db.commit()
        db.refresh(transition)
        assert transition.is_active is False
        assert "does not reproduce it" in transition.explanation
        db.close()
    finally:
        teardown_db()

def test_assertion_transition_retires_when_linked_source_event_is_withdrawn():
    setup_db()
    db = TestingSessionLocal()
    try:
        from app.services.change_detection import detect_assertion_changes

        person = Person(id="assertion-withdrawn-event-person", name="Withdrawn event lineage")
        caregiver = Caregiver(
            id="assertion-withdrawn-event-caregiver",
            name="Withdrawn event caregiver",
            email="assertion-withdrawn-event@example.com",
            relationship="Family",
            person_id=person.id,
        )
        earlier_event = CareEvent(
            id="assertion-withdrawn-event-earlier",
            person_id=person.id,
            event_type="mobility_observation",
            status="recorded",
            occurred_at=datetime.now(timezone.utc) - timedelta(days=14),
            title="Earlier mobility report",
            created_by_caregiver_id=caregiver.id,
            evidence_ids=[],
        )
        later_event = CareEvent(
            id="assertion-withdrawn-event-later",
            person_id=person.id,
            event_type="mobility_observation",
            status="recorded",
            occurred_at=datetime.now(timezone.utc) - timedelta(days=7),
            title="Later mobility report",
            created_by_caregiver_id=caregiver.id,
            evidence_ids=[],
        )
        db.add_all([person, caregiver, earlier_event, later_event])
        db.flush()
        now = datetime.now(timezone.utc)
        db.add_all([
            CareAssertion(
                id="assertion-withdrawn-event-earlier-claim",
                person_id=person.id,
                subject_type="person",
                subject_id=person.id,
                field="mobility",
                assertion_kind="time_bound_observation",
                asserted_value="Walked independently",
                source_label="Caregiver report",
                source_event_id=earlier_event.id,
                assertion_status="accepted",
                epistemic_state="reported",
                observed_at=now - timedelta(days=14),
                created_by_caregiver_id=caregiver.id,
                evidence_ids=[],
            ),
            CareAssertion(
                id="assertion-withdrawn-event-later-claim",
                person_id=person.id,
                subject_type="person",
                subject_id=person.id,
                field="mobility",
                assertion_kind="time_bound_observation",
                asserted_value="Needs one-person assistance",
                source_label="Caregiver report",
                source_event_id=later_event.id,
                assertion_status="accepted",
                epistemic_state="reported",
                observed_at=now - timedelta(days=7),
                created_by_caregiver_id=caregiver.id,
                evidence_ids=[],
            ),
        ])
        db.commit()

        detected = detect_assertion_changes(db, person.id, now)
        assert len(detected) == 1
        transition = detected[0]
        db.commit()
        assert transition.is_active is True

        later_event.status = "withdrawn"
        db.commit()
        assert detect_assertion_changes(db, person.id, now) == []
        db.commit()
        db.refresh(transition)
        assert transition.is_active is False
        assert "does not reproduce it" in transition.explanation
    finally:
        db.close()
        teardown_db()



def test_assertion_transition_fails_closed_when_latest_evidence_review_timestamp_ties():
    setup_db()
    db = TestingSessionLocal()
    try:
        from app.services.change_detection import detect_assertion_changes

        person = Person(id="review-tie-person", name="Review Tie Person")
        caregiver = Caregiver(
            id="review-tie-caregiver",
            name="Review Tie Caregiver",
            email="review-tie@example.com",
            relationship="Family",
            person_id=person.id,
        )
        evidence = Evidence(
            id="review-tie-evidence",
            person_id=person.id,
            type="document",
            source_text="Mobility assistance was reported.",
            uploaded_by_caregiver_id=caregiver.id,
            evidence_status="active",
        )
        db.add_all([person, caregiver, evidence])
        db.flush()
        now = datetime.now(timezone.utc)
        for index, (value, days_ago) in enumerate((
            ("Walked independently", 14),
            ("Needed one-person assistance", 7),
        )):
            event = CareEvent(
                id=f"review-tie-event-{index}",
                person_id=person.id,
                event_type="mobility",
                status="recorded",
                occurred_at=now - timedelta(days=days_ago),
                title=f"Mobility report {index}",
                evidence_ids=[evidence.id],
                created_by_caregiver_id=caregiver.id,
            )
            db.add(event)
            db.flush()
            db.add(CareAssertion(
                id=f"review-tie-assertion-{index}",
                person_id=person.id,
                subject_type="person",
                subject_id=person.id,
                field="mobility",
                assertion_kind="time_bound_observation",
                asserted_value=value,
                source_event_id=event.id,
                source_label="Caregiver report",
                evidence_ids=[evidence.id],
                assertion_status="accepted",
                epistemic_state="reported",
                observed_at=now - timedelta(days=days_ago),
                created_by_caregiver_id=caregiver.id,
            ))

        review_time = now - timedelta(minutes=1)
        db.add_all([
            EvidenceReviewRecord(
                id="a-review-tie-contested",
                person_id=person.id,
                evidence_id=evidence.id,
                review_type="reliability",
                outcome="contested",
                rationale="The source needs clarification.",
                criteria=["source_attribution"],
                policy_version="test-v1",
                source_attribution_snapshot="caregiver report",
                reviewed_by_caregiver_id=caregiver.id,
                created_at=review_time,
            ),
            EvidenceReviewRecord(
                id="z-review-tie-supported",
                person_id=person.id,
                evidence_id=evidence.id,
                review_type="reliability",
                outcome="supported",
                rationale="The source appears consistent.",
                criteria=["source_attribution"],
                policy_version="test-v1",
                source_attribution_snapshot="caregiver report",
                reviewed_by_caregiver_id=caregiver.id,
                created_at=review_time,
            ),
        ])
        db.commit()

        assert detect_assertion_changes(db, person.id, now) == []
    finally:
        db.close()
        teardown_db()

def test_assertion_transition_preserves_all_same_time_corroborating_assertions():
    setup_db()
    db = TestingSessionLocal()
    try:
        person = Person(id="assertion-same-time-person", name="Same time assertion reports")
        caregiver_a = Caregiver(
            id="assertion-same-time-caregiver-a",
            name="Caregiver A",
            email="assertion-same-time-a@example.com",
            relationship="Family",
            person_id=person.id,
        )
        caregiver_b = Caregiver(
            id="assertion-same-time-caregiver-b",
            name="Caregiver B",
            email="assertion-same-time-b@example.com",
            relationship="Family",
            person_id=person.id,
        )
        prior_at = datetime(2026, 11, 1, 9, tzinfo=timezone.utc)
        current_at = datetime(2026, 11, 8, 9, tzinfo=timezone.utc)
        events = [
            CareEvent(
                id=event_id,
                person_id=person.id,
                event_type="mobility_observation",
                status="recorded",
                occurred_at=observed_at,
                occurred_at_precision="exact",
                title=event_id,
                created_by_caregiver_id=caregiver_id,
                evidence_ids=[],
            )
            for event_id, observed_at, caregiver_id in [
                ("assertion-same-time-event-prior-a", prior_at, caregiver_a.id),
                ("assertion-same-time-event-prior-b", prior_at, caregiver_b.id),
                ("assertion-same-time-event-current-a", current_at, caregiver_a.id),
                ("assertion-same-time-event-current-b", current_at, caregiver_b.id),
            ]
        ]
        db.add_all([person, caregiver_a, caregiver_b, *events])
        db.flush()
        assertions = [
            CareAssertion(
                id=assertion_id,
                person_id=person.id,
                subject_type="person",
                subject_id=person.id,
                field="mobility",
                assertion_kind="time_bound_observation",
                asserted_value=value,
                source_label="Caregiver report",
                source_event_id=event_id,
                assertion_status="accepted",
                epistemic_state="reported",
                observed_at=observed_at,
                created_by_caregiver_id=caregiver_id,
                evidence_ids=[],
            )
            for assertion_id, event_id, value, observed_at, caregiver_id in [
                ("assertion-same-time-prior-a", events[0].id, "Walked independently", prior_at, caregiver_a.id),
                ("assertion-same-time-prior-b", events[1].id, "Walked independently", prior_at, caregiver_b.id),
                ("assertion-same-time-current-a", events[2].id, "Needs one-person assistance", current_at, caregiver_a.id),
                ("assertion-same-time-current-b", events[3].id, "Needs one-person assistance", current_at, caregiver_b.id),
            ]
        ]
        db.add_all(assertions)
        db.commit()

        changes = detect_assertion_changes(db, person.id, current_at + timedelta(days=1))
        assert len(changes) == 1
        change = changes[0]
        assert set(change.evidence_ids) == {
            "assertion-same-time-prior-a",
            "assertion-same-time-prior-b",
            "assertion-same-time-current-a",
            "assertion-same-time-current-b",
        }
        assert "1 distinct observation time(s)" in change.explanation
        assert "2 source assertion(s)" in change.explanation
    finally:
        db.close()
        teardown_db()

def test_explicit_change_reassessment_pages_through_entire_daily_capture_backfill(monkeypatch):
    setup_db()
    try:
        from app.core.database import get_db
        from app.services import capture_review, care_continuity_execution
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="person-backfill-pages", name="Backfill pages")
        caregiver = Caregiver(
            id="caregiver-backfill-pages",
            name="Backfill pages caregiver",
            email="backfill-pages@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        db.close()

        calls = []
        def fake_backfill(session, *, person_id, limit, offset=0):
            calls.append((person_id, limit, offset))
            return {
                "events_scanned": 200 if offset == 0 else 17,
                "observations_available": 0,
                "evidence_missing": 0,
                "truncated": offset == 0,
            }
        monkeypatch.setattr(
            capture_review,
            "backfill_structured_daily_capture_observations",
            fake_backfill,
        )
        reconciliations = []
        monkeypatch.setattr(
            care_continuity_execution,
            "execute_care_continuity_reconciliation",
            lambda session, person_id, **kwargs: reconciliations.append((person_id, kwargs)),
        )

        client = TestClient(app)
        response = client.post(
            "/api/v1/change/changes/reassess",
            params={"person_id": person.id},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text
        assert calls == [
            (person.id, 200, 0),
            (person.id, 200, 200),
        ]
        assert len(reconciliations) == 1
        assert reconciliations[0][0] == person.id
        assert reconciliations[0][1]["workflow"] == "explicit_change_reassessment"
    finally:
        teardown_db()

def test_on_demand_situation_update_runs_shared_reconciliation(monkeypatch):
    setup_db()
    try:
        from app.core.database import get_db
        from app.services import care_continuity_execution
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="person-situation-update-reconcile", name="Situation update")
        caregiver = Caregiver(
            id="caregiver-situation-update-reconcile",
            name="Situation update caregiver",
            email="situation-update@example.com",
            relationship="Family",
            person_id=person.id,
        )
        event = CareEvent(
            id="event-situation-update-reconcile",
            person_id=person.id,
            event_type="mobility_observation",
            status="recorded",
            occurred_at=datetime.now(timezone.utc),
            title="Mobility update",
            created_by_caregiver_id=caregiver.id,
        )
        db.add_all([person, caregiver, event])
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        db.close()

        calls = []
        monkeypatch.setattr(
            care_continuity_execution,
            "execute_care_continuity_reconciliation",
            lambda session, person_id, **kwargs: calls.append((person_id, kwargs)),
        )
        client = TestClient(app)
        response = client.post(
            "/api/v1/change/situations/update",
            params={"person_id": person.id, "event_id": event.id},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text
        assert calls == [(
            person.id,
            {
                "workflow": "on_demand_situation_update",
                "source_event_id": event.id,
                "reference_time": calls[0][1]["reference_time"],
            },
        )]
        assert isinstance(calls[0][1]["reference_time"], datetime)
    finally:
        teardown_db()

def test_recurrence_pattern_retires_when_all_linked_evidence_is_withdrawn():
    setup_db()
    try:
        from app.core.change_enums import PatternType
        from app.services.pattern_detection import detect_patterns
        db = TestingSessionLocal()
        person = Person(id="person-pattern-withdrawn", name="Pattern withdrawn sources")
        caregiver = Caregiver(
            id="caregiver-pattern-withdrawn",
            name="Pattern withdrawn caregiver",
            email="pattern-withdrawn@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        source_ids = []
        for index, days_ago in enumerate((60, 30, 2), start=1):
            evidence = Evidence(
                id=f"pattern-withdrawn-evidence-{index}",
                person_id=person.id,
                type="caregiver_report",
                source_text=f"Caregiver report {index}.",
                uploaded_by_caregiver_id=caregiver.id,
                evidence_status="active",
            )
            db.add(evidence)
            db.flush()
            source_ids.append(evidence.id)
            db.add(CareEvent(
                id=f"pattern-withdrawn-event-{index}",
                person_id=person.id,
                event_type="fall",
                status="recorded",
                occurred_at=now - timedelta(days=days_ago),
                occurred_at_precision="exact",
                recorded_at=now - timedelta(days=days_ago),
                title=f"Fall report {index}",
                evidence_ids=[evidence.id],
                created_by_caregiver_id=caregiver.id,
            ))
        db.commit()

        initial = detect_patterns(db, person.id, "fall", None, now)
        recurrence = next(item for item in initial if item.pattern_type == PatternType.RECURRENCE)
        assert recurrence.is_active is True
        assert set(recurrence.event_ids) == {
            "pattern-withdrawn-event-1",
            "pattern-withdrawn-event-2",
            "pattern-withdrawn-event-3",
        }

        for index, evidence_id in enumerate(source_ids, start=1):
            db.add(EvidenceReviewRecord(
                id=f"pattern-withdrawn-quality-insufficient-{index}",
                person_id=person.id,
                evidence_id=evidence_id,
                review_type="quality",
                outcome="insufficient",
                rationale="The source does not contain enough detail to support recurrence.",
                criteria=["record_completeness"],
                policy_version="pattern-test-v1",
                source_attribution_snapshot="Caregiver source review",
                reviewed_by_caregiver_id=caregiver.id,
                created_at=now + timedelta(seconds=1),
            ))
        db.flush()
        blocked = detect_patterns(db, person.id, "fall", None, now + timedelta(seconds=2))
        assert not any(item.is_active for item in blocked)
        db.refresh(recurrence)
        assert recurrence.is_active is False

        # A later sufficient review restores eligibility as a new assessment;
        # it must not reactivate the old historical pattern.
        for index, evidence_id in enumerate(source_ids, start=1):
            db.add(EvidenceReviewRecord(
                id=f"pattern-withdrawn-quality-sufficient-{index}",
                person_id=person.id,
                evidence_id=evidence_id,
                review_type="quality",
                outcome="adequate",
                rationale="A later review confirms adequate detail for descriptive recurrence analysis.",
                criteria=["record_completeness"],
                policy_version="pattern-test-v2",
                source_attribution_snapshot="Caregiver follow-up review",
                reviewed_by_caregiver_id=caregiver.id,
                created_at=now + timedelta(seconds=3),
            ))
        db.flush()
        restored = detect_patterns(db, person.id, "fall", None, now + timedelta(seconds=4))
        new_recurrence = next(item for item in restored if item.pattern_type == PatternType.RECURRENCE)
        assert new_recurrence.id != recurrence.id
        assert new_recurrence.is_active is True
        db.refresh(recurrence)
        assert recurrence.is_active is False

        db.query(Evidence).filter(
            Evidence.person_id == person.id,
            Evidence.id.in_(source_ids),
        ).update({"evidence_status": "deleted_by_caregiver"}, synchronize_session=False)
        db.flush()
        reassessed = detect_patterns(db, person.id, "fall", None, now + timedelta(seconds=5))
        assert not any(item.is_active for item in reassessed)
        db.refresh(new_recurrence)
        assert new_recurrence.is_active is False
        assert new_recurrence.superseded_by_pattern_id is None
        assert "no longer supported by the latest eligible source evidence" in " ".join(
            new_recurrence.alternative_interpretations or []
        )
        db.close()
    finally:
        teardown_db()

def test_on_demand_pattern_detection_runs_shared_reconciliation(monkeypatch):
    setup_db()
    try:
        from app.core.database import get_db
        from app.services import care_continuity_execution, pattern_detection
        app.dependency_overrides[get_db] = override_get_db
        db = TestingSessionLocal()
        person = Person(id="person-pattern-detect-reconcile", name="Pattern detect")
        caregiver = Caregiver(
            id="caregiver-pattern-detect-reconcile",
            name="Pattern detect caregiver",
            email="pattern-detect@example.com",
            relationship="Family",
            person_id=person.id,
        )
        event = CareEvent(
            id="event-pattern-detect-reconcile",
            person_id=person.id,
            event_type="fall",
            status="recorded",
            occurred_at=datetime.now(timezone.utc),
            title="Recorded fall",
            created_by_caregiver_id=caregiver.id,
            evidence_ids=[],
        )
        db.add_all([person, caregiver, event])
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        db.close()

        calls = []
        monkeypatch.setattr(
            care_continuity_execution,
            "execute_care_continuity_reconciliation",
            lambda session, person_id, **kwargs: calls.append((person_id, kwargs)),
        )
        detector_calls = []
        monkeypatch.setattr(
            pattern_detection,
            "detect_patterns",
            lambda session, person_id, event_type, subject_id, ref_time: detector_calls.append(
                (person_id, event_type, subject_id, ref_time)
            ) or [],
        )
        response = TestClient(app).get(
            "/api/v1/change/patterns/detect",
            params={"person_id": person.id, "event_type": "fall"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text
        assert response.json() == []
        assert len(calls) == 1
        assert calls[0][0] == person.id
        assert calls[0][1]["workflow"] == "on_demand_pattern_detection"
        assert calls[0][1]["source_event_id"] == event.id
        assert len(detector_calls) == 1
        assert detector_calls[0][0:3] == (person.id, "fall", None)
    finally:
        teardown_db()

def test_longitudinal_baseline_excludes_latest_insufficient_and_contested_source_reviews():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="person-baseline-review-gate", name="Baseline review gate")
        caregiver = Caregiver(
            id="caregiver-baseline-review-gate",
            name="Baseline review caregiver",
            email="baseline-review@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        for index, days_ago in enumerate((90, 60, 30, 5), start=1):
            evidence_id = f"baseline-review-evidence-{index}"
            db.add(Evidence(
                id=evidence_id,
                person_id=person.id,
                type="caregiver_report",
                source_text=f"Persisted fall source {index}.",
                uploaded_by_caregiver_id=caregiver.id,
                evidence_status="active",
            ))
            db.add(CareEvent(
                id=f"baseline-review-event-{index}",
                person_id=person.id,
                event_type="fall",
                status="recorded",
                occurred_at=now - timedelta(days=days_ago),
                occurred_at_precision="exact",
                title=f"Recorded fall {index}",
                evidence_ids=[evidence_id],
                created_by_caregiver_id=caregiver.id,
            ))
        db.add_all([
            Evidence(
                id="baseline-review-evidence-5",
                person_id=person.id,
                type="caregiver_report",
                source_text="A caregiver-deleted event source.",
                uploaded_by_caregiver_id=caregiver.id,
                evidence_status="active",
            ),
            CareEvent(
                id="baseline-review-event-5",
                person_id=person.id,
                event_type="fall",
                status="DELETED_BY_CAREGIVER",
                occurred_at=now - timedelta(days=3),
                occurred_at_precision="exact",
                title="Deleted fall report",
                evidence_ids=["baseline-review-evidence-5"],
                created_by_caregiver_id=caregiver.id,
            ),
            EvidenceReviewRecord(
                id="baseline-review-insufficient",
                person_id=person.id,
                evidence_id="baseline-review-evidence-1",
                review_type="quality",
                outcome="insufficient",
                rationale="The source lacks sufficient detail for longitudinal comparison.",
                criteria=["record_completeness"],
                policy_version="evidence-review-v1",
                source_attribution_snapshot="Caregiver report",
                reviewed_by_caregiver_id=caregiver.id,
                created_at=now - timedelta(seconds=2),
            ),
            EvidenceReviewRecord(
                id="baseline-review-contested",
                person_id=person.id,
                evidence_id="baseline-review-evidence-2",
                review_type="reliability",
                outcome="contested",
                rationale="The source reliability was explicitly contested.",
                criteria=["source_attribution"],
                policy_version="evidence-review-v1",
                source_attribution_snapshot="Caregiver report",
                reviewed_by_caregiver_id=caregiver.id,
                created_at=now - timedelta(seconds=1),
            ),
        ])
        db.commit()

        from app.services.baseline import get_longitudinal_event_counts
        counts = get_longitudinal_event_counts(db, person.id, "fall", None, now)
        assert counts["total_events"] == 2
        assert {event.id for event in counts["all_events"]} == {
            "baseline-review-event-3",
            "baseline-review-event-4",
        }
        db.close()
    finally:
        teardown_db()

def test_active_baseline_is_retired_when_all_linked_evidence_is_withdrawn():
    setup_db()
    try:
        from app.services.baseline import build_baseline
        db = TestingSessionLocal()
        person = Person(id="person-baseline-retired", name="Baseline retirement")
        caregiver = Caregiver(
            id="caregiver-baseline-retired",
            name="Baseline retirement caregiver",
            email="baseline-retired@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        now = datetime.now(timezone.utc)
        evidence_ids = []
        for index, days_ago in enumerate((120, 90, 60, 5), start=1):
            evidence_id = f"baseline-retired-evidence-{index}"
            evidence_ids.append(evidence_id)
            db.add(Evidence(
                id=evidence_id,
                person_id=person.id,
                type="caregiver_report",
                source_text=f"Persisted source {index}.",
                uploaded_by_caregiver_id=caregiver.id,
                evidence_status="active",
            ))
            db.add(CareEvent(
                id=f"baseline-retired-event-{index}",
                person_id=person.id,
                event_type="mobility",
                status="recorded",
                occurred_at=now - timedelta(days=days_ago),
                title=f"Mobility report {index}",
                evidence_ids=[evidence_id],
                created_by_caregiver_id=caregiver.id,
            ))
        db.flush()
        baseline = build_baseline(db, person.id, "mobility", None, now)
        assert baseline is not None
        assert baseline.is_active is True

        db.query(Evidence).filter(
            Evidence.person_id == person.id,
            Evidence.id.in_(evidence_ids),
        ).update({"evidence_status": "deleted_by_caregiver"}, synchronize_session=False)
        db.flush()
        assert build_baseline(db, person.id, "mobility", None, now + timedelta(seconds=1)) is None
        db.refresh(baseline)
        assert baseline.is_active is False
        assert baseline.superseded_by_baseline_id is None
        db.close()
    finally:
        teardown_db()

def test_situation_reassessment_discovers_event_domains_with_only_late_arriving_history():
    setup_db()
    try:
        from app.services.situation_formation import _get_recent_event_types
        db = TestingSessionLocal()
        person = Person(id="person-late-situation-domain", name="Late situation domain")
        caregiver = Caregiver(
            id="caregiver-late-situation-domain",
            name="Late situation caregiver",
            email="late-situation@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.add(CareEvent(
            id="late-situation-domain-event",
            person_id=person.id,
            event_type="mobility_observation",
            status="recorded",
            occurred_at=datetime.now(timezone.utc) - timedelta(days=120),
            occurred_at_precision="exact",
            title="Historical mobility report entered late",
            created_by_caregiver_id=caregiver.id,
            evidence_ids=[],
        ))
        for subject_type in ("fall", "assertion:person.mobility", "numeric_measurement"):
            db.add(Change(
                id=f"late-situation-domain-change-{subject_type}",
                person_id=person.id,
                subject_type=subject_type,
                subject_id=person.id,
                change_type=ChangeType.TRANSITION,
                change_direction=ChangeDirection.UNKNOWN,
                evidence_ids=[],
                confirmation_status="detected",
                is_active=True,
            ))
        db.commit()
        domains = _get_recent_event_types(db, person.id, datetime.now(timezone.utc))
        assert domains == ["fall", "mobility_observation"]
        db.close()
    finally:
        teardown_db()

def test_situation_reassessment_upserts_same_source_thread_without_resetting_caregiver_state():
    setup_db()
    try:
        from app.services.situation_formation import _upsert_situation
        db = TestingSessionLocal()
        person = Person(id="person-situation-upsert", name="Situation upsert")
        db.add(person)
        db.flush()
        now = datetime.now(timezone.utc)
        existing = Situation(
            id="situation-upsert-existing",
            person_id=person.id,
            situation_type=SituationType.FUNCTIONAL_INSTABILITY,
            state=SituationState.WORSENING,
            title="Existing mobility situation",
            description="Earlier evidence-derived description.",
            signal_ids=["source-evidence-1", "source-evidence-2"],
            signal_types=["fall"],
            temporal_start=now - timedelta(days=10),
            temporal_end=now - timedelta(days=1),
            pattern_ids=["pattern-1"],
            change_ids=["change-1"],
            context={"type": "situation_understanding"},
            attention_candidate=True,
            follow_up_candidate=False,
            explanation="Earlier explanation.",
            is_active=True,
        )
        db.add(existing)
        db.flush()

        candidate = Situation(
            person_id=person.id,
            situation_type=SituationType.FUNCTIONAL_INSTABILITY,
            state=SituationState.ACTIVE,
            title="Updated mobility situation",
            description="Reassessed evidence-derived description.",
            signal_ids=["source-evidence-2", "source-evidence-3"],
            signal_types=["fall"],
            temporal_start=now - timedelta(days=12),
            temporal_end=now,
            pattern_ids=["pattern-2"],
            change_ids=["change-2"],
            context={"type": "situation_understanding", "source_reviewed": True},
            attention_candidate=False,
            follow_up_candidate=True,
            explanation="Reassessed explanation.",
            is_active=True,
        )
        result = _upsert_situation(db, candidate)
        assert result.id == existing.id
        assert result.description == "Reassessed evidence-derived description."
        assert result.signal_ids == ["source-evidence-2", "source-evidence-3"]
        assert result.pattern_ids == ["pattern-2"]
        assert result.change_ids == ["change-2"]
        assert result.state == SituationState.WORSENING
        assert result.is_active is True
        assert db.query(Situation).filter(Situation.person_id == person.id).count() == 1
        db.close()
    finally:
        teardown_db()

def test_unsupported_active_situation_is_retired_as_history_not_resolved():
    setup_db()
    try:
        from app.services.situation_formation import _retire_unsupported_situations
        db = TestingSessionLocal()
        person = Person(id="person-situation-retirement", name="Situation retirement")
        db.add(person)
        db.flush()
        now = datetime.now(timezone.utc)
        situation = Situation(
            id="situation-unsupported-source",
            person_id=person.id,
            situation_type=SituationType.FUNCTIONAL_INSTABILITY,
            state=SituationState.WORSENING,
            title="Previously supported mobility situation",
            description="Earlier source-backed situation.",
            signal_ids=["withdrawn-source-evidence"],
            signal_types=["fall"],
            temporal_start=now - timedelta(days=20),
            temporal_end=now - timedelta(days=2),
            pattern_ids=["retired-pattern-id"],
            change_ids=["retired-change-id"],
            context={"type": "situation_understanding"},
            explanation="Earlier evidence-derived explanation.",
            is_active=True,
        )
        db.add(situation)
        db.flush()

        retired_count = _retire_unsupported_situations(db, person.id, now)
        db.refresh(situation)
        assert retired_count == 1
        assert situation.is_active is False
        assert situation.state == SituationState.HISTORICAL
        assert situation.superseded_by_situation_id is None
        assert "does not establish that the underlying care condition resolved" in situation.explanation
        db.close()
    finally:
        teardown_db()

def test_shared_reconciliation_never_runs_event_detector_for_assertion_or_numeric_namespaces(monkeypatch):
    setup_db()
    try:
        from app.services import change_intelligence_reconciliation as reconciliation
        from app.services import cide_decision_engine as cide
        db = TestingSessionLocal()
        person = Person(id="person-reconcile-namespaces", name="Reconciliation namespaces")
        db.add(person)
        db.flush()
        for subject_type in ("fall", "assertion:person.mobility", "numeric_measurement"):
            db.add(Change(
                id=f"namespace-change-{subject_type}",
                person_id=person.id,
                subject_type=subject_type,
                subject_id="person-subject",
                change_type=ChangeType.TRANSITION,
                change_direction=ChangeDirection.UNKNOWN,
                previous_state="Earlier recorded state",
                current_state="Later recorded state",
                evidence_ids=[],
                confirmation_status="detected",
                is_active=True,
            ))
        db.flush()

        event_types = []
        monkeypatch.setattr(
            reconciliation,
            "detect_event_changes",
            lambda session, person_id, event_type, subject_id, reference_time: event_types.append(event_type) or [],
        )
        monkeypatch.setattr(reconciliation, "detect_patterns", lambda *args, **kwargs: [])
        monkeypatch.setattr(reconciliation, "detect_cross_domain_patterns", lambda *args, **kwargs: [])
        monkeypatch.setattr(reconciliation, "detect_assertion_changes", lambda *args, **kwargs: [])
        monkeypatch.setattr(reconciliation, "detect_numeric_observation_changes", lambda *args, **kwargs: [])
        monkeypatch.setattr(reconciliation, "reconcile_information_gaps_from_accepted_assertions", lambda *args, **kwargs: [])
        monkeypatch.setattr(reconciliation, "next_best_questions", lambda *args, **kwargs: [])
        monkeypatch.setattr(reconciliation, "reassess_open_question_lifecycle", lambda *args, **kwargs: [])
        monkeypatch.setattr(reconciliation, "create_proactive_care_notifications", lambda *args, **kwargs: [])
        monkeypatch.setattr(cide, "screen_cide_emergency_safety", lambda *args, **kwargs: [])
        monkeypatch.setattr(cide, "evaluate_cide_for_person", lambda *args, **kwargs: {"status": "completed"})

        result = reconciliation.reconcile_person_change_intelligence(
            db, person.id, datetime.now(timezone.utc)
        )
        assert result["status"] == "completed"
        assert result["stage_statuses"]["cide_decision_engine"] == "completed"
        assert result["stage_statuses"]["proactive_communications"] == "completed"
        assert event_types == ["fall"]
        assert db.query(Change).filter(
            Change.person_id == person.id,
            Change.subject_type == "assertion:person.mobility",
            Change.is_active.is_(True),
        ).count() == 1
        assert db.query(Change).filter(
            Change.person_id == person.id,
            Change.subject_type == "numeric_measurement",
            Change.is_active.is_(True),
        ).count() == 1
        db.close()
    finally:
        teardown_db()



def test_shared_reconciliation_reports_cide_failure_as_degraded_not_completed(monkeypatch):
    setup_db()
    try:
        from app.services import change_intelligence_reconciliation as reconciliation
        from app.services import cide_decision_engine as cide
        db = TestingSessionLocal()
        person = Person(id="person-reconcile-cide-failure", name="CIDE failure visibility")
        db.add(person)
        db.flush()
        monkeypatch.setattr(reconciliation, "detect_event_changes", lambda *args, **kwargs: [])
        monkeypatch.setattr(reconciliation, "detect_patterns", lambda *args, **kwargs: [])
        monkeypatch.setattr(reconciliation, "detect_cross_domain_patterns", lambda *args, **kwargs: [])
        monkeypatch.setattr(reconciliation, "detect_assertion_changes", lambda *args, **kwargs: [])
        monkeypatch.setattr(reconciliation, "detect_numeric_observation_changes", lambda *args, **kwargs: [])
        monkeypatch.setattr(reconciliation, "reconcile_information_gaps_from_accepted_assertions", lambda *args, **kwargs: [])
        monkeypatch.setattr(reconciliation, "next_best_questions", lambda *args, **kwargs: [])
        monkeypatch.setattr(reconciliation, "reassess_open_question_lifecycle", lambda *args, **kwargs: [])
        monkeypatch.setattr(reconciliation, "create_proactive_care_notifications", lambda *args, **kwargs: [])
        monkeypatch.setattr(cide, "screen_cide_emergency_safety", lambda *args, **kwargs: [])
        def fail_cide(*args, **kwargs):
            raise RuntimeError("synthetic CIDE persistence failure")
        monkeypatch.setattr(cide, "evaluate_cide_for_person", fail_cide)

        result = reconciliation.reconcile_person_change_intelligence(
            db, person.id, datetime.now(timezone.utc)
        )
        assert result["status"] == "degraded"
        assert result["stage_statuses"]["cide_decision_engine"] == "failed"
        assert result["stage_statuses"]["proactive_communications"] == "completed"
        db.close()
    finally:
        teardown_db()


def test_subject_scoped_observation_coverage_api_persists_and_reads_exact_scope():
    setup_db()
    try:
        db = TestingSessionLocal()
        person = Person(id="coverage-subject-api-person", name="Subject coverage API")
        caregiver = Caregiver(
            id="coverage-subject-api-caregiver",
            name="Subject coverage caregiver",
            email="coverage-subject-api@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.commit()
        token = issue_scoped_session(db, person, caregiver)
        person_id = person.id
        db.close()
        client = TestClient(app)
        headers = {"Authorization": f"Bearer {token}"}
        start = "2026-10-01T00:00:00+00:00"
        end = "2026-10-08T00:00:00+00:00"
        created = client.post(
            "/api/v1/change/coverage",
            headers=headers,
            json={
                "person_id": person_id,
                "subject_type": "daily_activity",
                "subject_id": "dressing",
                "window_start": start,
                "window_end": end,
                "coverage_status": "covered",
                "source_evidence_ids": [],
                "rationale": "Dressing was explicitly observed throughout this interval.",
            },
        )
        assert created.status_code == 201, created.text
        assert created.json()["subject_id"] == "dressing"

        exact = client.get(
            f"/api/v1/change/coverage/{person_id}",
            headers=headers,
            params={"subject_type": "daily_activity", "subject_id": "dressing", "window_start": start, "window_end": end},
        )
        assert exact.status_code == 200, exact.text
        assert exact.json()["coverage_status"] == "covered"
        assert exact.json()["subject_id"] == "dressing"

        invalid_scope_correction = client.post(
            "/api/v1/change/coverage",
            headers=headers,
            json={
                "person_id": person_id,
                "subject_type": "daily_activity",
                "subject_id": "mobility",
                "supersedes_coverage_id": created.json()["id"],
                "window_start": start,
                "window_end": end,
                "coverage_status": "uncovered",
                "source_evidence_ids": [],
                "rationale": "A correction cannot change the care subject.",
            },
        )
        assert invalid_scope_correction.status_code == 409, invalid_scope_correction.text

        corrected = client.post(
            "/api/v1/change/coverage",
            headers=headers,
            json={
                "person_id": person_id,
                "subject_type": "daily_activity",
                "subject_id": "dressing",
                "supersedes_coverage_id": created.json()["id"],
                "window_start": start,
                "window_end": end,
                "coverage_status": "uncovered",
                "source_evidence_ids": [],
                "rationale": "Correction: dressing was not observed throughout this period.",
            },
        )
        assert corrected.status_code == 201, corrected.text
        assert corrected.json()["supersedes_coverage_id"] == created.json()["id"]

        correction_replay = client.post(
            "/api/v1/change/coverage",
            headers=headers,
            json={
                "person_id": person_id,
                "subject_type": "daily_activity",
                "subject_id": "dressing",
                "supersedes_coverage_id": created.json()["id"],
                "window_start": start,
                "window_end": end,
                "coverage_status": "uncovered",
                "source_evidence_ids": [],
                "rationale": "Correction: dressing was not observed throughout this period.",
            },
        )
        assert correction_replay.status_code == 201, correction_replay.text
        assert correction_replay.json()["id"] == corrected.json()["id"]

        exact_after_correction = client.get(
            f"/api/v1/change/coverage/{person_id}",
            headers=headers,
            params={"subject_type": "daily_activity", "subject_id": "dressing", "window_start": start, "window_end": end},
        )
        assert exact_after_correction.status_code == 200, exact_after_correction.text
        assert exact_after_correction.json()["coverage_status"] == "uncovered"
        assert [item["id"] for item in exact_after_correction.json()["records"]] == [corrected.json()["id"]]
        assert [item["id"] for item in exact_after_correction.json()["history_records"]] == [created.json()["id"]]

        duplicate_correction = client.post(
            "/api/v1/change/coverage",
            headers=headers,
            json={
                "person_id": person_id,
                "subject_type": "daily_activity",
                "subject_id": "dressing",
                "supersedes_coverage_id": created.json()["id"],
                "window_start": start,
                "window_end": end,
                "coverage_status": "partial",
                "source_evidence_ids": [],
                "rationale": "A second correction to the same original is not allowed.",
            },
        )
        assert duplicate_correction.status_code == 409, duplicate_correction.text

        domain = client.get(
            f"/api/v1/change/coverage/{person_id}",
            headers=headers,
            params={"subject_type": "daily_activity", "window_start": start, "window_end": end},
        )
        assert domain.status_code == 200, domain.text
        assert domain.json()["coverage_status"] == "unknown"
        assert domain.json()["records"] == []
    finally:
        teardown_db()


def test_same_time_conflicting_caregiver_reports_are_not_averaged_into_a_change():
    setup_db()
    try:
        from app.services.change_detection import detect_assertion_changes

        db = TestingSessionLocal()
        person = Person(id="assertion-conflict-person", name="Assertion Conflict Person")
        caregiver_a = Caregiver(
            id="assertion-conflict-caregiver-a",
            name="Caregiver A",
            email="conflict-a@example.com",
            relationship="Family",
            person_id=person.id,
        )
        caregiver_b = Caregiver(
            id="assertion-conflict-caregiver-b",
            name="Caregiver B",
            email="conflict-b@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver_a, caregiver_b])
        db.flush()
        now = datetime.now(timezone.utc)
        source_rows = [
            (caregiver_a, "conflict-prior", "Walked independently", now - timedelta(days=14)),
            (caregiver_a, "conflict-current-a", "Needs help walking", now - timedelta(days=1)),
            (caregiver_b, "conflict-current-b", "Walked independently", now - timedelta(days=1)),
        ]
        for caregiver, event_id, value, observed_at in source_rows:
            event = CareEvent(
                id=event_id,
                person_id=person.id,
                event_type="mobility_observation",
                status="recorded",
                occurred_at=observed_at,
                occurred_at_precision="exact",
                title="Caregiver mobility observation",
                created_by_caregiver_id=caregiver.id,
            )
            db.add(event)
            db.flush()
            db.add(CareAssertion(
                id=f"assertion-{event_id}",
                person_id=person.id,
                subject_type="person",
                subject_id=person.id,
                field="mobility",
                assertion_kind="time_bound_observation",
                asserted_value=value,
                source_event_id=event.id,
                source_label="Caregiver report",
                source_text=value,
                evidence_ids=[],
                assertion_status="accepted",
                epistemic_state="reported",
                observed_at=observed_at,
                created_by_caregiver_id=caregiver.id,
            ))
        db.commit()

        changes = detect_assertion_changes(db, person.id, now)
        db.flush()
        assert changes == []
        assert db.query(CareAssertion).filter(
            CareAssertion.person_id == person.id,
        ).count() == 3
        db.close()
    finally:
        teardown_db()

