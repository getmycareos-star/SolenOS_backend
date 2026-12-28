from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import hashlib
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base, SessionLocal as DefaultSessionLocal
import app.main as main_module
from app.main import app
from app.models.care import Person, Caregiver, CareEvent, Evidence
from app.models.anonymous_session import AnonymousSession
from app.models.change import Change
from app.core.change_enums import ChangeType, ChangeDirection
from app.models.observation_coverage import ObservationCoverage
from app.models.significance import SignificanceAssessment, SignificanceAssessmentEvidence

from app.core.change_enums import SignificanceVerdict, EvidenceStatus
from app.services.significance import _eligible_assessment_events
from app.services.significance import verify_significance_source_snapshot
from app.services.significance import _contextual_associations

SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"

engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


def setup_db():
    Base.metadata.create_all(bind=engine)
    main_module.SessionLocal = TestingSessionLocal


def teardown_db():
    app.dependency_overrides.clear()
    main_module.SessionLocal = DefaultSessionLocal
    Base.metadata.drop_all(bind=engine)


def _issue_scoped_session(db, person, caregiver):
    token = f"significance-api-token-{person.id}"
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


def _seed_person():
    db = TestingSessionLocal()
    person = Person(id="p-1", name="Test Person")
    caregiver = Caregiver(
        id="cg-1", name="Main Caregiver", email="cg1@example.com",
        relationship="Family", person_id=person.id,
    )
    db.add_all([person, caregiver])
    db.commit()
    return db, person, caregiver


def _add_event(db, person, caregiver, event_type, title, days_ago, evidence_text=None,
               caregiver_obj=None):
    occurred_at = datetime.now(timezone.utc) - timedelta(days=days_ago)
    ev_ids = []
    if evidence_text:
        ev = Evidence(
            person_id=person.id, type="note", source_text=evidence_text,
            uploaded_by_caregiver_id=caregiver_obj.id if caregiver_obj else caregiver.id,
        )
        db.add(ev)
        db.flush()
        ev_ids.append(ev.id)
    event = CareEvent(
        person_id=person.id, event_type=event_type, status="recorded",
        occurred_at=occurred_at, occurred_at_precision="exact", title=title,
        evidence_ids=ev_ids,
        created_by_caregiver_id=caregiver_obj.id if caregiver_obj else caregiver.id,
    )
    db.add(event)
    db.commit()
    return event


def test_assessment_event_eligibility_rejects_case_variant_retired_statuses():
    now = datetime.now(timezone.utc)
    statuses = (
        "INVALIDATED",
        " Superseded ",
        "UNPARSED_RAW",
        "Rejected",
        "WITHDRAWN",
        "DELETED_BY_CAREGIVER",
    )
    retired_events = [
        SimpleNamespace(
            id=f"retired-{index}", person_id="person-1", status=status,
            occurred_at=now - timedelta(days=1), event_type="memory_change",
            evidence_ids=[], ingestion_key=None,
        )
        for index, status in enumerate(statuses)
    ]
    active_event = SimpleNamespace(
        id="active-event", person_id="person-1", status="Recorded",
        occurred_at=now - timedelta(days=1), event_type="memory_change",
        evidence_ids=[], ingestion_key=None,
    )
    eligible = _eligible_assessment_events(
        [*retired_events, active_event], person_id="person-1", now=now,
    )
    assert [event.id for event in eligible] == ["active-event"]


def test_subject_scoped_first_assessment_uses_only_accepted_assertion_source_events():
    setup_db()
    try:
        db, person, caregiver = _seed_person()
        from app.models.care_continuity import CareAssertion
        from app.services.baseline import get_longitudinal_event_counts

        target = _add_event(
            db, person, caregiver, "medication",
            "Caregiver-reviewed medication observation", days_ago=4,
        )
        unrelated = _add_event(
            db, person, caregiver, "medication",
            "Different medication observation", days_ago=3,
        )
        unreviewed = _add_event(
            db, person, caregiver, "medication",
            "Unreviewed medication observation", days_ago=2,
        )
        db.add_all([
            CareAssertion(
                person_id=person.id, subject_type="medication",
                subject_id="medication-a", field="status",
                asserted_value="active", source_event_id=target.id,
                source_label="Caregiver review", assertion_status="accepted",
                epistemic_state="reported",
            ),
            CareAssertion(
                person_id=person.id, subject_type="medication",
                subject_id="medication-b", field="status",
                asserted_value="active", source_event_id=unrelated.id,
                source_label="Caregiver review", assertion_status="accepted",
                epistemic_state="reported",
            ),
            CareAssertion(
                person_id=person.id, subject_type="medication",
                subject_id="medication-a", field="dose",
                asserted_value="unknown", source_event_id=unreviewed.id,
                source_label="Unreviewed capture", assertion_status="review_required",
                epistemic_state="reported",
            ),
        ])
        db.commit()

        counts = get_longitudinal_event_counts(
            db, person.id, "medication", "medication-a",
            datetime.now(timezone.utc),
        )
        assert [row.id for row in counts["all_events"]] == [target.id]
        db.close()
    finally:
        teardown_db()


def test_subject_scoped_patterns_use_accepted_assertion_sources_on_first_run():
    setup_db()
    try:
        db, person, caregiver = _seed_person()
        from app.models.care_continuity import CareAssertion
        target_a = _add_event(
            db, person, caregiver, "medication", "Medication record one", days_ago=8,
        )
        target_b = _add_event(
            db, person, caregiver, "medication", "Medication record two", days_ago=3,
        )
        other_subject = _add_event(
            db, person, caregiver, "medication", "Other medication record", days_ago=2,
        )
        unreviewed = _add_event(
            db, person, caregiver, "medication", "Unreviewed medication record", days_ago=1,
        )
        db.add_all([
            CareAssertion(
                person_id=person.id, subject_type="medication",
                subject_id="medication-a", field="status",
                asserted_value="active", source_event_id=target_a.id,
                source_label="Caregiver accepted", assertion_status="accepted",
                epistemic_state="reported",
            ),
            CareAssertion(
                person_id=person.id, subject_type="medication",
                subject_id="medication-a", field="dose",
                asserted_value="unknown", source_event_id=target_b.id,
                source_label="Caregiver accepted", assertion_status="caregiver_reviewed",
                epistemic_state="reported",
            ),
            CareAssertion(
                person_id=person.id, subject_type="medication",
                subject_id="medication-b", field="status",
                asserted_value="active", source_event_id=other_subject.id,
                source_label="Other subject", assertion_status="accepted",
                epistemic_state="reported",
            ),
            CareAssertion(
                person_id=person.id, subject_type="medication",
                subject_id="medication-a", field="dose",
                asserted_value="unknown", source_event_id=unreviewed.id,
                source_label="Unreviewed", assertion_status="review_required",
                epistemic_state="reported",
            ),
        ])
        db.commit()

        from app.services.pattern_detection import detect_patterns
        patterns = detect_patterns(
            db, person.id, "medication", "medication-a",
            datetime.now(timezone.utc),
        )
        expected = {target_a.id, target_b.id}
        assert patterns, "two dated accepted source events should be pattern candidates"
        assert all(set(pattern.event_ids or []).issubset(expected) for pattern in patterns)
        assert any(set(pattern.event_ids or []) == expected for pattern in patterns)
        db.close()
    finally:
        teardown_db()


def test_three_falls_is_meaningful_attention_candidate():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db, person, caregiver = _seed_person()
        now = datetime.now(timezone.utc)
        # No falls in the preceding ~8 months; three falls within the last 6 weeks.
        for i in range(3):
            _add_event(db, person, caregiver, "fall", f"Fall {i+1}", days_ago=7 + i * 14)

        from app.services.situation_formation import detect_situations
        situations = detect_situations(db, person.id, now)
        assert len(situations) >= 1
        sit = situations[0]
        assert sit.attention_candidate is True
        assert sit.follow_up_candidate is True
        assert sit.context["significance_verdict"] == SignificanceVerdict.MEANINGFUL_CANDIDATE.value
        # evidence_status stays reported (caregiver report), not upgraded to confirmed
        assert sit.context["evidence_status"] == EvidenceStatus.REPORTED.value
        # baseline is sparse -> uncertainty must be surfaced, not hidden
        assert any("caregiver" in c.lower() for c in (sit.context.get("possible_context") or []))
        # attention candidate's change must carry a significance assessment
        change = db.query(Change).filter(Change.id.in_(sit.change_ids or [])).first()
        assert change is not None
        assert change.significance_verdict == SignificanceVerdict.MEANINGFUL_CANDIDATE
        assert change.significance_assessment_id is not None
        db.close()
    finally:
        teardown_db()


def test_single_tired_today_is_not_meaningful_no_alert():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db, person, caregiver = _seed_person()
        now = datetime.now(timezone.utc)
        event = _add_event(db, person, caregiver, "fatigue", "Mom seemed tired today", days_ago=0)

        from app.services.change_detection import detect_event_changes
        changes = detect_event_changes(db, person.id, "fatigue", None, now)
        assert len(changes) == 1
        assert changes[0].change_type.value == "emergence"
        assert "No comparable prior events" in changes[0].previous_state
        # A single unverified report must NOT be a meaningful-change candidate
        assert changes[0].significance_verdict == SignificanceVerdict.INSUFFICIENT_EVIDENCE
        assert changes[0].attention_candidate is False
        assert changes[0].follow_up_candidate is False
        assessment = db.query(SignificanceAssessment).filter(
            SignificanceAssessment.id == changes[0].significance_assessment_id
        ).one()
        assert assessment.verdict == SignificanceVerdict.INSUFFICIENT_EVIDENCE
        assert assessment.follow_up_candidate is False
        persisted_event = db.query(CareEvent).filter_by(id=event.id).one()
        assert persisted_event.attention_candidate is False
        assert persisted_event.follow_up_candidate is False

        from app.services.situation_formation import detect_situations
        situations = detect_situations(db, person.id, now)
        # No MEANINGFUL change -> no situation of meaningful deterioration
        meaningful = [s for s in situations if s.attention_candidate]
        assert meaningful == []
        db.close()
    finally:
        teardown_db()


def test_ambiguous_input_does_not_invent_specificity():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db, person, caregiver = _seed_person()
        now = datetime.now(timezone.utc)
        _add_event(db, person, caregiver, "altered_mental_status",
                   "Dad wasn't himself today", days_ago=0)

        from app.services.change_detection import detect_event_changes
        changes = detect_event_changes(db, person.id, "altered_mental_status", None, now)
        assert len(changes) == 1
        # Ambiguous observation is detected as a change (honest), but verdict must
        # not be inflated: single unverified report -> insufficient evidence
        assert changes[0].significance_verdict == SignificanceVerdict.INSUFFICIENT_EVIDENCE
        # No diagnosis/cause is attributed
        assert "dementia" not in (changes[0].explanation or "").lower()
        assert "progress" not in (changes[0].explanation or "").lower()
        db.close()
    finally:
        teardown_db()


def test_contradictory_observations_preserved_not_collapsed():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db, person, caregiver = _seed_person()
        cg_b = Caregiver(
            id="cg-2", name="Second Caregiver", email="cg2@example.com",
            relationship="Friend", person_id=person.id,
        )
        db.add(cg_b)
        db.commit()
        now = datetime.now(timezone.utc)
        event_a = _add_event(
            db, person, caregiver, "confusion", "Dad was unusually confused",
            days_ago=1, evidence_text="Dad was unusually confused today.",
            caregiver_obj=caregiver,
        )
        event_b = _add_event(
            db, person, cg_b, "confusion", "Dad seemed completely normal",
            days_ago=1, evidence_text="He seemed completely normal today.",
            caregiver_obj=cg_b,
        )
        from app.models.uncertainty import Contradiction
        db.add(Contradiction(
            person_id=person.id,
            subject_type="confusion",
            subject_id="",
            field="reported_state",
            description="Persisted conflict between two attributed reports.",
            evidence_ids=list(dict.fromkeys((event_a.evidence_ids or []) + (event_b.evidence_ids or []))),
            matching_candidate_ids=[event_a.id, event_b.id],
            source_assertion_ids=[],
            resolution_status="unresolved",
        ))
        db.commit()

        from app.services.change_detection import detect_event_changes
        changes = detect_event_changes(db, person.id, "confusion", None, now)
        assert len(changes) == 1
        change = changes[0]
        # The contradiction is surfaced, not silently resolved
        sig = db.query(SignificanceAssessment).filter(
            SignificanceAssessment.id == change.significance_assessment_id
        ).first()
        assert sig is not None
        assert sig.evidence_status == EvidenceStatus.CONTRADICTORY
        assert sig.verdict == SignificanceVerdict.INSUFFICIENT_EVIDENCE
        assert sig.attention_candidate is False
        # Reporters remain attributable (two distinct caregivers)
        assert len(sig.reporters or []) == 2
        db.close()
    finally:
        teardown_db()


def test_resolved_contradiction_no_longer_blocks_current_significance():
    setup_db()
    try:
        from app.core.database import get_db
        from app.models.uncertainty import Contradiction
        from app.services.change_detection import detect_event_changes

        app.dependency_overrides[get_db] = override_get_db
        db, person, caregiver = _seed_person()
        now = datetime.now(timezone.utc)
        event = _add_event(
            db, person, caregiver, "confusion",
            "Caregiver reported one episode of confusion",
            days_ago=1,
            evidence_text="Caregiver reported one episode of confusion.",
        )
        db.add(Contradiction(
            person_id=person.id,
            subject_type="confusion",
            subject_id="",
            field="reported_state",
            description="Historical conflict that has since been resolved.",
            evidence_ids=list(event.evidence_ids or []),
            matching_candidate_ids=[event.id],
            source_assertion_ids=[],
            resolution_status="resolved",
        ))
        db.commit()

        changes = detect_event_changes(db, person.id, "confusion", None, now)
        assert len(changes) == 1
        assessment = db.query(SignificanceAssessment).filter(
            SignificanceAssessment.id == changes[0].significance_assessment_id
        ).one()
        assert assessment.evidence_status == EvidenceStatus.REPORTED
        assert assessment.verdict == SignificanceVerdict.INSUFFICIENT_EVIDENCE
        assert assessment.follow_up_candidate is False
        db.close()
    finally:
        teardown_db()


def test_unresolved_subject_conflict_is_detected_without_event_evidence_ids():
    setup_db()
    try:
        from app.core.database import get_db
        from app.models.uncertainty import Contradiction
        from app.services.change_detection import detect_event_changes

        app.dependency_overrides[get_db] = override_get_db
        db, person, caregiver = _seed_person()
        now = datetime.now(timezone.utc)
        event = _add_event(
            db, person, caregiver, "confusion",
            "Caregiver reported a change in confusion",
            days_ago=1,
        )
        assert event.evidence_ids == []
        db.add(Contradiction(
            person_id=person.id,
            subject_type="confusion",
            subject_id="",
            field="reported_state",
            description="Unresolved subject-level conflict without linked evidence IDs.",
            evidence_ids=[],
            matching_candidate_ids=[event.id],
            source_assertion_ids=[],
            resolution_status="unresolved",
        ))
        db.commit()

        changes = detect_event_changes(db, person.id, "confusion", None, now)
        assert len(changes) == 1
        assessment = db.query(SignificanceAssessment).filter(
            SignificanceAssessment.id == changes[0].significance_assessment_id
        ).one()
        assert assessment.evidence_status == EvidenceStatus.CONTRADICTORY
        assert assessment.verdict == SignificanceVerdict.INSUFFICIENT_EVIDENCE
        assert assessment.attention_candidate is False
        db.close()
    finally:
        teardown_db()


def test_same_display_name_does_not_collapse_distinct_caregiver_corroboration():
    setup_db()
    try:
        from app.core.database import get_db
        from app.services.change_detection import detect_event_changes

        app.dependency_overrides[get_db] = override_get_db
        db, person, caregiver = _seed_person()
        second_caregiver = Caregiver(
            id="cg-same-name",
            name=caregiver.name,
            email="same-name-second-caregiver@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add(second_caregiver)
        db.commit()
        now = datetime.now(timezone.utc)
        _add_event(
            db, person, caregiver, "confusion", "First caregiver report",
            days_ago=1, evidence_text="Dad seemed unusually confused.",
        )
        _add_event(
            db, person, caregiver, "confusion", "Second caregiver report",
            days_ago=2, evidence_text="Dad was unusually confused.",
            caregiver_obj=second_caregiver,
        )

        changes = detect_event_changes(db, person.id, "confusion", None, now)
        assert len(changes) == 1
        assessment = db.query(SignificanceAssessment).filter(
            SignificanceAssessment.id == changes[0].significance_assessment_id
        ).one()
        corroboration = next(
            item for item in assessment.dimensions
            if item["name"] == "corroboration"
        )
        assert corroboration["score"] == 0.5
        assert assessment.reporters == [caregiver.name, second_caregiver.name]
        db.close()
    finally:
        teardown_db()


def test_professional_claim_in_source_text_does_not_verify_authority():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db, person, caregiver = _seed_person()
        _add_event(
            db,
            person,
            caregiver,
            "mobility",
            "Doctor confirmed mobility is reduced",
            days_ago=0,
            evidence_text="Doctor confirmed mobility is reduced.",
        )

        from app.services.change_detection import detect_event_changes
        changes = detect_event_changes(db, person.id, "mobility", None, datetime.now(timezone.utc))
        assert len(changes) == 1
        assessment = db.query(SignificanceAssessment).filter(
            SignificanceAssessment.id == changes[0].significance_assessment_id
        ).first()
        assert assessment is not None
        assert assessment.evidence_status == EvidenceStatus.REPORTED
        db.close()
    finally:
        teardown_db()


def test_documentation_density_spike_not_treated_as_real_event():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db, person, caregiver = _seed_person()
        now = datetime.now(timezone.utc)
        # Two documentation events by the SAME reporter within minutes (a
        # documentation cadence spike, not two distinct real events), on a
        # non-functional, low-signal subject, with a sparse baseline.
        _add_event(db, person, caregiver, "appetite", "Appetite lower today", days_ago=0)
        _add_event(db, person, caregiver, "appetite", "Appetite lower today", days_ago=0)

        from app.services.change_detection import detect_event_changes
        changes = detect_event_changes(db, person.id, "appetite", None, now)
        assert len(changes) == 1
        change = changes[0]
        sig = db.query(SignificanceAssessment).filter(
            SignificanceAssessment.id == change.significance_assessment_id
        ).first()
        assert sig is not None
        assert sig.evidence_status == EvidenceStatus.REPORTED
        # Single reporter => low evidence confidence and zero independent corroboration.
        assert sig.evidence_confidence < 0.6
        corroboration = next(d for d in sig.dimensions if d["name"] == "corroboration")
        assert corroboration["score"] == 0.0
        persistence = next(d for d in sig.dimensions if d["name"] == "persistence")
        assert persistence["score"] is None
        assert persistence["measurement_status"] == "unknown"
        # NOT an alert: two same-time reports of a low-signal observation from
        # one reporter do not earn attention, even if flagged for follow-up.
        assert sig.attention_candidate is False
        db.close()
    finally:
        teardown_db()


def test_gradual_decline_detected_via_trend_requires_persisted_evidence_and_comparable_windows():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db, person, caregiver = _seed_person()
        now = datetime.now(timezone.utc)
        from app.core.change_enums import ChangeType, ChangeDirection
        # Six monthly source events and matching assessments; each assessment has
        # its own timestamped comparison window and a direct evidence link.
        magnitudes = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
        for i, magnitude in enumerate(magnitudes):
            event_time = now - timedelta(days=(len(magnitudes) - i) * 30)
            event = _add_event(
                db,
                person,
                caregiver,
                "fall",
                f"Fall occurrence {i + 1}",
                days_ago=(len(magnitudes) - i) * 30,
            )
            db.add(
                Change(
                    person_id=person.id,
                    subject_type="fall",
                    subject_id="",
                    change_type=ChangeType.INCREASE,
                    change_direction=ChangeDirection.INCREASING,
                    previous_state=str(magnitude - 1),
                    current_state=str(magnitude),
                    previous_count=int(magnitude - 1),
                    current_count=int(magnitude),
                    baseline_id=None,
                    comparison_window_start=event_time - timedelta(days=30),
                    comparison_window_end=event_time,
                    confidence=None,
                    evidence_ids=[event.id],
                    magnitude=magnitude,
                    baseline_coverage_status="covered",
                    current_coverage_status="covered",
                    explanation=f"Recorded change magnitude {magnitude}",
                    created_at=event_time,
                )
            )
        db.add(ObservationCoverage(
            id="trend-explicit-coverage",
            person_id=person.id,
            subject_type="fall",
            window_start=now - timedelta(days=220),
            window_end=now,
            coverage_status="covered",
            source_evidence_ids=[],
            rationale="The care domain was explicitly observed throughout the trend comparison span.",
            recorded_by_caregiver_id=caregiver.id,
        ))
        db.commit()
        from app.services.pattern_detection import detect_patterns
        patterns = detect_patterns(db, person.id, "fall", None, now)
        db.commit()
        types = [pattern.pattern_type.value for pattern in patterns]
        assert "trend" in types
        trend = [pattern for pattern in patterns if pattern.pattern_type.value == "trend"][0]
        assert trend.direction.value == "increasing"
        assert trend.evidence_count >= 3
        assert all(pattern.confidence is None for pattern in patterns), "uncalibrated pattern confidence must remain unknown"

        # Without evidence links, a sequence of magnitude values is not enough
        # to create a longitudinal trend.
        unsupported = Change(
            person_id=person.id,
            subject_type="unsupported",
            subject_id="",
            change_type=ChangeType.INCREASE,
            change_direction=ChangeDirection.INCREASING,
            previous_state="1",
            current_state="2",
            previous_count=1,
            current_count=2,
            baseline_id=None,
            comparison_window_start=now - timedelta(days=30),
            comparison_window_end=now,
            confidence=None,
            evidence_ids=[],
            magnitude=1.0,
            explanation="No source evidence",
        )
        db.add(unsupported)
        db.commit()
        no_pattern = detect_patterns(db, person.id, "unsupported", None, now)
        db.commit()
        assert all(pattern.pattern_type.value != "trend" for pattern in no_pattern)
        db.close()
    finally:
        teardown_db()


def test_trend_analysis_never_combines_different_subject_ids():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db, person, caregiver = _seed_person()
        now = datetime.now(timezone.utc)
        from app.core.change_enums import ChangeType, ChangeDirection
        event_ids = []
        for index, (subject_id, magnitude, days_ago) in enumerate(
            (("left", 1.0, 90), ("left", 2.0, 60), ("right", 3.0, 30), ("right", 4.0, 5)),
            start=1,
        ):
            event = _add_event(
                db, person, caregiver, "mobility", f"Mobility observation {index}", days_ago
            )
            event_ids.append(event.id)
            window_end = now - timedelta(days=days_ago)
            db.add(Change(
                person_id=person.id,
                subject_type="mobility",
                subject_id=subject_id,
                change_type=ChangeType.INCREASE,
                change_direction=ChangeDirection.INCREASING,
                previous_state=str(magnitude - 1),
                current_state=str(magnitude),
                previous_count=int(magnitude - 1),
                current_count=int(magnitude),
                baseline_id=None,
                comparison_window_start=window_end - timedelta(days=20),
                comparison_window_end=window_end,
                confidence=None,
                evidence_ids=[event.id],
                magnitude=magnitude,
                explanation="Source-linked assessment",
                created_at=window_end,
            ))
        db.commit()

        from app.services.pattern_detection import detect_patterns
        patterns = detect_patterns(db, person.id, "mobility", None, now)
        db.commit()
        assert all(pattern.pattern_type.value != "trend" for pattern in patterns)
        db.close()
    finally:
        teardown_db()


def test_pattern_source_ids_must_belong_to_requested_person():
    setup_db()
    try:
        db, person, caregiver = _seed_person()
        other = Person(id="p-2", name="Other Person")
        other_caregiver = Caregiver(
            id="cg-2", name="Other Caregiver", email="cg2@example.com",
            relationship="Family", person_id=other.id,
        )
        db.add_all([other, other_caregiver])
        db.commit()
        now = datetime.now(timezone.utc)
        from app.core.change_enums import ChangeType, ChangeDirection
        for index, days_ago in enumerate((90, 60, 30), start=1):
            source_event = _add_event(
                db, other, other_caregiver, "mobility", f"Observation {index}", days_ago
            )
            window_end = now - timedelta(days=days_ago)
            db.add(Change(
                person_id=person.id, subject_type="mobility", subject_id="",
                change_type=ChangeType.INCREASE,
                change_direction=ChangeDirection.INCREASING,
                previous_state=str(index - 1), current_state=str(index),
                previous_count=index - 1, current_count=index,
                baseline_id=None,
                comparison_window_start=window_end - timedelta(days=20),
                comparison_window_end=window_end, confidence=None,
                evidence_ids=[source_event.id], magnitude=float(index),
                explanation="Source event scope test", created_at=window_end,
            ))
        db.commit()
        from app.services.pattern_detection import detect_patterns
        patterns = detect_patterns(db, person.id, "mobility", None, now)
        db.commit()
        assert all(pattern.pattern_type.value != "trend" for pattern in patterns)
        assert all(
            event_id not in {
                row[0] for row in db.query(CareEvent.id).filter(CareEvent.person_id == other.id).all()
            }
            for pattern in patterns for event_id in (pattern.event_ids or [])
        )
        db.close()
    finally:
        teardown_db()


def test_cold_start_no_baseline_no_false_positive():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db, person, caregiver = _seed_person()
        # A person with a single observation and no usable historical baseline.
        _add_event(db, person, caregiver, "fall", "Fall", days_ago=1)
        from app.services.baseline import build_baseline
        baseline = build_baseline(db, person.id, "fall", None, datetime.now(timezone.utc))
        assert baseline is not None
        assert baseline.confidence.value == "low"
        from app.services.change_detection import detect_event_changes
        changes = detect_event_changes(db, person.id, "fall", None, datetime.now(timezone.utc))
        assert len(changes) >= 1
        # Single fall is novel + functional-impact; still a MEANINGFUL_CANDIDATE
        # (first fall matters), with appropriately reduced confidence.
        assert changes[0].significance_verdict == SignificanceVerdict.MEANINGFUL_CANDIDATE
        sig = db.query(SignificanceAssessment).filter(
            SignificanceAssessment.id == changes[0].significance_assessment_id
        ).first()
        assert sig.significance_confidence < 0.9
        assert sig.evidence_status == EvidenceStatus.REPORTED
        # A sparse or uncovered history must not be rendered as a zero baseline,
        # infinite relative change, or a calibrated confidence statement.
        assert "relative change:" not in (sig.explanation or "").lower()
        assert "significance confidence" not in (sig.explanation or "").lower()
        novelty_dimension = next(item for item in sig.dimensions if item["name"] == "novelty")
        assert "prior absence is not established" in novelty_dimension["label"]
        magnitude_dimension = next(item for item in sig.dimensions if item["name"] == "magnitude")
        assert magnitude_dimension["score"] == 0.0
        db.close()
    finally:
        teardown_db()


def test_api_situation_response_exposes_attention_and_significance():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db, person, caregiver = _seed_person()
        for i in range(3):
            _add_event(db, person, caregiver, "fall", f"Fall {i+1}", days_ago=7 + i * 14)
        person_id = person.id
        token = _issue_scoped_session(db, person, caregiver)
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
        top = data[0]
        assert "attention_candidate" in top
        assert "follow_up_candidate" in top
        assert "context" in top
        assert top["context"]["significance_verdict"] == "meaningful_candidate"
        assert top["attention_candidate"] is True
        for c in (top.get("changes") or []):
            assert c["significance_verdict"] is not None
        # No causal / diagnostic language leaks into the system's own output
        blob = (top.get("description") or "") + " " + (top.get("explanation") or "")
        assert "diagnos" not in blob.lower()
        assert "caused by" not in blob.lower()
    finally:
        teardown_db()


def test_observation_preserved_verbatim_from_inference():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        db, person, caregiver = _seed_person()
        raw = "Dad seemed much more confused today."
        now = datetime.now(timezone.utc)
        _add_event(db, person, caregiver, "confusion", raw, days_ago=0,
                   evidence_text=raw)
        ev = db.query(Evidence).filter(Evidence.person_id == person.id).first()
        assert ev.source_text == raw  # original wording preserved
        from app.services.change_detection import detect_event_changes
        changes = detect_event_changes(db, person.id, "confusion", None, now)
        # Observation (title/source_text) stays distinct from the inference (explanation)
        ch = changes[0]
        assert ch.explanation is not None
        assert "confusion" in ch.explanation.lower()
        db.close()
    finally:
        teardown_db()


def test_acceleration_pattern_requires_increasing_deltas_and_full_coverage():
    setup_db()
    try:
        db, person, caregiver = _seed_person()
        now = datetime.now(timezone.utc)
        from app.core.change_enums import ChangeType, ChangeDirection, PatternType
        magnitudes = [1.0, 2.0, 4.0, 8.0]
        for index, magnitude in enumerate(magnitudes):
            event_time = now - timedelta(days=(4 - index) * 20)
            event = CareEvent(
                id=f"acceleration-source-{index}",
                person_id=person.id,
                event_type="mobility",
                status="recorded",
                occurred_at=event_time,
                title=f"Mobility observation {index}",
                created_by_caregiver_id=caregiver.id,
            )
            db.add(event)
            db.flush()
            db.add(Change(
                id=f"acceleration-change-{index}",
                person_id=person.id,
                subject_type="mobility",
                subject_id="",
                change_type=ChangeType.INCREASE,
                change_direction=ChangeDirection.INCREASING,
                previous_state=str(magnitude / 2),
                current_state=str(magnitude),
                previous_count=index,
                current_count=index + 1,
                comparison_window_start=event_time - timedelta(days=10),
                comparison_window_end=event_time,
                confidence=None,
                evidence_ids=[event.id],
                magnitude=magnitude,
                baseline_coverage_status="covered",
                current_coverage_status="covered",
                confirmation_status="detected",
                is_active=(index == 3),
                superseded_by_change_id=(f"acceleration-change-{index + 1}" if index < 3 else None),
                explanation="Source-linked magnitude assessment",
                created_at=event_time,
            ))
        db.add(ObservationCoverage(
            id="acceleration-full-coverage",
            person_id=person.id,
            subject_type="mobility",
            window_start=now - timedelta(days=100),
            window_end=now,
            coverage_status="covered",
            source_evidence_ids=[],
            rationale="The care domain was explicitly observed across the complete comparison span.",
            recorded_by_caregiver_id=caregiver.id,
        ))
        db.commit()

        from app.services.pattern_detection import detect_patterns
        patterns = detect_patterns(db, person.id, "mobility", None, now)
        db.commit()
        acceleration = [item for item in patterns if item.pattern_type == PatternType.ACCELERATION]
        assert len(acceleration) == 1
        assert acceleration[0].evidence_count == 4
        assert acceleration[0].confidence is None
        assert any(item.pattern_type == PatternType.TREND for item in patterns), (
            "Longitudinal patterns must use valid superseded assessments as history."
        )
        assert "not a calibrated forecast" in " ".join(acceleration[0].alternative_interpretations or [])
    finally:
        teardown_db()


def test_decrease_magnitude_is_nonnegative_and_coverage_context_is_accurate():
    setup_db()
    try:
        db, person, caregiver = _seed_person()
        now = datetime.now(timezone.utc)
        for index, days_ago in enumerate((120, 110, 100, 90, 80, 70, 60, 50)):
            _add_event(
                db, person, caregiver, "routine_observation",
                f"Historical routine observation {index + 1}", days_ago=days_ago,
            )
        _add_event(
            db, person, caregiver, "routine_observation",
            "Current routine observation", days_ago=1,
        )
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
        decrease = next(item for item in changes if item.change_type.value == "decrease")
        assessment = db.query(SignificanceAssessment).filter(
            SignificanceAssessment.id == decrease.significance_assessment_id
        ).one()
        magnitude = next(item for item in assessment.dimensions if item["name"] == "magnitude")
        assert 0.0 <= magnitude["score"] <= 1.0
        assert any(
            "Both comparison windows have explicit observation-coverage records" in item
            for item in (assessment.possible_context or [])
        )
    finally:
        teardown_db()


def test_invalidating_last_source_retires_linked_significance_assessment():
    setup_db()
    try:
        db, person, caregiver = _seed_person()
        event = _add_event(
            db, person, caregiver, "fall", "Caregiver-reported fall", days_ago=2,
        )
        from app.services.change_detection import detect_event_changes
        now = datetime.now(timezone.utc)
        changes = detect_event_changes(db, person.id, "fall", None, now)
        db.commit()
        assert changes
        linked = next(
            (item for item in changes if item.significance_assessment_id),
            None,
        )
        assert linked is not None
        assessment = db.query(SignificanceAssessment).filter_by(
            id=linked.significance_assessment_id
        ).one()
        assert assessment.is_active is True

        event.status = "invalidated"
        db.commit()
        assert detect_event_changes(db, person.id, "fall", None, now) == []
        db.commit()

        db.refresh(linked)
        db.refresh(assessment)
        assert linked.is_active is False
        assert assessment.is_active is False
        assert "no eligible source events remain" in assessment.explanation.lower()
    finally:
        db.close()
        teardown_db()


def test_contextual_associations_exclude_invalidated_and_future_records():
    setup_db()
    try:
        db, person, caregiver = _seed_person()
        anchor_event = _add_event(
            db, person, caregiver, "fall", "Reported fall", days_ago=2,
        )
        valid_context = _add_event(
            db, person, caregiver, "medication_change", "Medication changed", days_ago=1,
        )
        db.add_all([
            CareEvent(
                person_id=person.id, event_type="hospitalization",
                status="invalidated",
                occurred_at=datetime.now(timezone.utc) - timedelta(days=1),
                title="Invalidated admission record",
                created_by_caregiver_id=caregiver.id,
            ),
            CareEvent(
                person_id=person.id, event_type="appointment",
                status="recorded",
                occurred_at=datetime.now(timezone.utc) + timedelta(days=3),
                title="Upcoming appointment",
                created_by_caregiver_id=caregiver.id,
            ),
        ])
        db.commit()
        from app.services.significance import _contextual_associations
        rows = _contextual_associations(
            db, person.id, [anchor_event], datetime.now(timezone.utc),
        )
        assert [row["event_type"] for row in rows] == ["medication_change"]
        assert rows[0]["title"] == valid_context.title
        db.close()
    finally:
        teardown_db()


def test_contextual_associations_ignore_events_without_occurrence_timestamps():
    from types import SimpleNamespace
    from app.services.significance import _contextual_associations

    class QueryMustNotRun:
        def query(self, *_args, **_kwargs):
            raise AssertionError("No temporal query is valid without dated events")

    undated_events = [
        SimpleNamespace(occurred_at=None, event_type="fatigue"),
        SimpleNamespace(occurred_at=None, event_type="sleep"),
    ]
    assert _contextual_associations(
        QueryMustNotRun(), "person-1", undated_events,
        datetime.now(timezone.utc),
    ) == []



def test_significance_assessment_detail_is_source_traceable_and_caregiver_can_correct_it():
    setup_db()
    try:
        from app.core.database import get_db
        app.dependency_overrides[get_db] = override_get_db
        from app.models.significance import SignificanceAssessment, SignificanceAssessmentEvidence
        from app.models.care import Correction
        from app.models.care_continuity import CareRecordRelationship
        from app.models.uncertainty import Contradiction

        db, person, caregiver = _seed_person()
        event = _add_event(
            db, person, caregiver, "fall", "Caregiver-reported fall", days_ago=2,
            evidence_text="Caregiver reported a fall yesterday.",
        )
        context_event = _add_event(
            db, person, caregiver, "medication_change",
            "Medication change recorded nearby", days_ago=1,
        )
        change = Change(
            person_id=person.id,
            subject_type="fall",
            subject_id="",
            change_type=ChangeType.EMERGENCE,
            change_direction=ChangeDirection.INCREASING,
            current_state="One fall recorded in the available history.",
            evidence_ids=[event.id],
            explanation="Generated change explanation.",
            confirmation_status="detected",
        )
        db.add(change)
        db.flush()
        assessment = SignificanceAssessment(
            person_id=person.id,
            subject_type="fall",
            subject_id="",
            target_type="change",
            target_id=change.id,
            verdict=SignificanceVerdict.INSUFFICIENT_EVIDENCE,
            evidence_status=EvidenceStatus.REPORTED,
            significance_confidence=0.3,
            evidence_confidence=0.3,
            dimensions=[{"name": "contextual_relevance", "evidence_ids": [context_event.id]}],
            possible_context=["Historical observation coverage is unknown."],
            reporters=[caregiver.name],
            attention_candidate=False,
            follow_up_candidate=True,
            explanation="A fall is recorded, but the available history does not establish a baseline.",
            evidence_ids=[event.id],
        )
        db.add(assessment)
        db.flush()
        contradiction = Contradiction(
            person_id=person.id,
            subject_type="fall",
            subject_id="",
            field="event_interpretation",
            description="Some reports describe a fall; another account describes a near-fall.",
            evidence_ids=[event.id],
            source_assertion_ids=[],
            resolution_status="unresolved",
        )
        correction = Correction(
            id="correction-api-" + person.id,
            person_id=person.id,
            target_type="care_event",
            target_id=event.id,
            original_text="Caregiver-reported fall",
            corrected_text="The caregiver meant a near-fall.",
            reason="The original wording was inaccurate.",
            caregiver_id=caregiver.id,
            processing_status="completed",
        )
        db.add_all([contradiction, correction])
        db.flush()
        db.add_all([
            SignificanceAssessmentEvidence(
                assessment_id=assessment.id,
                person_id=person.id,
                source_type="evidence",
                source_id=event.evidence_ids[0],
                evidence_role="supporting_evidence",
                source_status="reported",
            ),
            SignificanceAssessmentEvidence(
                assessment_id=assessment.id,
                person_id=person.id,
                source_type="contradiction",
                source_id=contradiction.id,
                evidence_role="unresolved_conflict",
                source_status="unresolved",
            ),
            CareRecordRelationship(
                person_id=person.id,
                source_type="correction",
                source_id=correction.id,
                relationship_type="corrects",
                target_type="care_event",
                target_id=event.id,
                provenance="Caregiver correction history.",
                created_by_caregiver_id=caregiver.id,
            ),
        ])
        change.significance_assessment_id = assessment.id
        db.commit()
        person_id, change_id, assessment_id, event_id = person.id, change.id, assessment.id, event.id
        original_title = event.title
        token = _issue_scoped_session(db, person, caregiver)
        db.close()

        client = TestClient(app)
        headers = {"Authorization": f"Bearer {token}"}
        detail = client.get(
            f"/api/v1/change/changes/{person_id}/{change_id}", headers=headers
        )
        assert detail.status_code == 200, detail.text
        projected = detail.json()["significance_assessment"]
        assert projected["id"] == assessment_id
        assert projected["evidence_traceability"] == "complete"
        assert projected["supporting_lcr_record_ids"] == [event_id, context_event.id]
        assert {row["id"] for row in detail.json()["evidence"]} == {event_id, context_event.id}
        assert projected["what_was_identified"]
        assert projected["what_changed"]["current_state"]
        assert projected["what_remains_unknown"]
        assert projected["why_it_may_deserve_attention"]
        assert "caregiver review" in projected["why_it_may_deserve_attention"].lower()
        assert projected["what_the_caregiver_could_clarify"]
        assert any("recorded consistently" in question for question in projected["what_the_caregiver_could_clarify"])
        evidence_source = next(
            item for item in projected["supporting_information"]
            if item["source_name"] == "Original note or document"
        )
        assert evidence_source["status"] == "Reported by a caregiver"
        assert projected["conflicting_reports"][0]["what_disagrees"].startswith("Some reports describe a fall")
        assert projected["conflicting_reports"][0]["status"] == "Still unresolved"
        assert projected["correction_history"][0]["corrected_information"] == "The caregiver meant a near-fall."
        assert projected["reassessment_history"][0]["status"] == "Current assessment"
        assert detail.json()["source_evidence"][0]["id"] == event.evidence_ids[0]
        assert projected["is_diagnosis"] is False

        corrected_text = (
            "The caregiver clarifies that the recorded event was a near-fall, "
            "not a completed fall."
        )
        corrected = client.post(
            f"/api/v1/change/changes/{person_id}/{change_id}/confirmation",
            headers=headers,
            json={
                "status": "corrected",
                "reason": "The generated interpretation omitted relevant context.",
                "corrected_interpretation": corrected_text,
                "evidence_ids": [event_id],
            },
        )
        assert corrected.status_code == 200, corrected.text
        assert corrected.json()["new_status"] == "corrected"

        refreshed = client.get(
            f"/api/v1/change/changes/{person_id}/{change_id}", headers=headers
        )
        assert refreshed.status_code == 200, refreshed.text
        refreshed_body = refreshed.json()
        assert refreshed_body["change"]["explanation"] == "Generated change explanation."
        assert refreshed_body["confirmation_history"][-1]["corrected_interpretation"] == corrected_text
        assert refreshed_body["change"]["confirmation_status"] == "corrected"

        persisted_db = TestingSessionLocal()
        try:
            persisted_event = persisted_db.query(CareEvent).filter_by(id=event_id).one()
            assert persisted_event.title == original_title
            persisted_assessment = persisted_db.query(SignificanceAssessment).filter_by(id=assessment_id).one()
            assert persisted_assessment.explanation == "A fall is recorded, but the available history does not establish a baseline."
        finally:
            persisted_db.close()
    finally:
        teardown_db()



def test_corroboration_requires_reviewed_independent_sources_scoped_to_event():
    setup_db()
    try:
        db, person, caregiver = _seed_person()
        from app.models.care_continuity import EvidenceSourceRelationship
        from app.services.significance import _reviewed_independent_corroborated_events

        second_caregiver = Caregiver(
            id="cg-independent-source-review",
            name="Second caregiver",
            email="independent-source-review@example.com",
            relationship="Family",
            person_id=person.id,
        )
        db.add(second_caregiver)
        db.flush()
        event = _add_event(
            db, person, caregiver, "confusion", "Observed confusion",
            days_ago=1, evidence_text="First source report.",
        )
        first_source_id = event.evidence_ids[0]
        second_source = Evidence(
            person_id=person.id,
            type="note",
            source_text="Independent second source report.",
            uploaded_by_caregiver_id=second_caregiver.id,
            reported_by_caregiver_id=second_caregiver.id,
            occurred_at=datetime.now(timezone.utc) - timedelta(days=1),
            occurred_at_precision="exact",
        )
        db.add(second_source)
        db.flush()
        event.evidence_ids = [first_source_id, second_source.id]
        db.add(EvidenceSourceRelationship(
            person_id=person.id,
            source_evidence_id=first_source_id,
            related_evidence_id=second_source.id,
            relationship_type="corroborates",
            scope_type="event",
            scope_id=event.id,
            source_independence_status="independent",
            origin_group_key=None,
            rationale="Caregiver reviewed the two source origins as independent for this event.",
            reviewed_by_caregiver_id=caregiver.id,
        ))
        db.commit()

        reviewed = _reviewed_independent_corroborated_events(
            db, person.id, [event]
        )
        assert len(reviewed) == 1
        assert reviewed[0]["event_id"] == event.id
        assert reviewed[0]["status"] == "reviewed_independent_sources_scoped_to_event"

        # A later/contradictory shared-origin declaration for the same pair
        # must suppress the earlier positive independent review.
        conflict_event = _add_event(
            db, person, caregiver, "confusion", "Conflicting source lineage review",
            days_ago=1, evidence_text="First conflicting source report.",
        )
        conflict_first_id = conflict_event.evidence_ids[0]
        conflict_second = Evidence(
            person_id=person.id,
            type="note",
            source_text="Second conflicting source report.",
            uploaded_by_caregiver_id=second_caregiver.id,
            reported_by_caregiver_id=second_caregiver.id,
        )
        db.add(conflict_second)
        db.flush()
        conflict_event.evidence_ids = [conflict_first_id, conflict_second.id]
        db.add_all([
            EvidenceSourceRelationship(
                person_id=person.id, source_evidence_id=conflict_first_id,
                related_evidence_id=conflict_second.id, relationship_type="corroborates",
                scope_type="event", scope_id=conflict_event.id,
                source_independence_status="independent", origin_group_key=None,
                rationale="Initial separate-source review.",
                reviewed_by_caregiver_id=caregiver.id,
            ),
            EvidenceSourceRelationship(
                person_id=person.id, source_evidence_id=conflict_second.id,
                related_evidence_id=conflict_first_id, relationship_type="forwarded_from",
                scope_type="event", scope_id=conflict_event.id,
                source_independence_status="shared_origin", origin_group_key="same-forwarded-message",
                rationale="Contradictory review identifies a shared original.",
                reviewed_by_caregiver_id=caregiver.id,
            ),
        ])
        db.commit()
        conflicted = _reviewed_independent_corroborated_events(
            db, person.id, [conflict_event]
        )
        assert len(conflicted) == 1
        assert conflicted[0]["status"] == "independence_conflict_requires_review"
        assert conflicted[0]["pairs"] == []
        assert conflicted[0]["conflicting_pairs"][0]["status"] == "independence_conflict"

        shared_event = _add_event(
            db, person, caregiver, "confusion", "Forwarded report",
            days_ago=2, evidence_text="Forwarded source report.",
        )
        shared_source = Evidence(
            person_id=person.id,
            type="note",
            source_text="The same forwarded report.",
            uploaded_by_caregiver_id=second_caregiver.id,
            reported_by_caregiver_id=second_caregiver.id,
        )
        db.add(shared_source)
        db.flush()
        shared_event.evidence_ids = [shared_event.evidence_ids[0], shared_source.id]
        db.add(EvidenceSourceRelationship(
            person_id=person.id,
            source_evidence_id=shared_event.evidence_ids[0],
            related_evidence_id=shared_source.id,
            relationship_type="forwarded_from",
            scope_type="event",
            scope_id=shared_event.id,
            source_independence_status="shared_origin",
            origin_group_key="forwarded-report-1",
            rationale="Both reports derive from one forwarded source.",
            reviewed_by_caregiver_id=caregiver.id,
        ))
        db.commit()
        assert _reviewed_independent_corroborated_events(
            db, person.id, [shared_event]
        ) == []
    finally:
        db.close()
        teardown_db()


def test_contextual_associations_excludes_case_variant_retired_events():
    setup_db()
    try:
        db, person, caregiver = _seed_person()
        anchor_event = _add_event(
            db, person, caregiver, "confusion", "Current confusion report",
            days_ago=1, evidence_text="Current caregiver report.",
        )
        retired_statuses = [
            "INVALIDATED", " Superseded ", "UNPARSED_RAW",
            "Rejected", "WITHDRAWN", " Deleted_By_Caregiver ",
        ]
        for index, status in enumerate(retired_statuses):
            candidate = _add_event(
                db, person, caregiver, f"other_context_{index}",
                f"Retired contextual event {index}", days_ago=1,
                evidence_text=f"Retired report {index}.",
            )
            candidate.status = status
        active = _add_event(
            db, person, caregiver, "sleep_change", "Active contextual event",
            days_ago=1, evidence_text="Active caregiver report.",
        )
        deleted_source_event = _add_event(
            db, person, caregiver, "medication_change", "Deleted-source context",
            days_ago=1, evidence_text="This source was withdrawn.",
        )
        deleted_source_id = deleted_source_event.evidence_ids[0]
        db.query(Evidence).filter(Evidence.id == deleted_source_id).update(
            {"evidence_status": "DELETED_BY_CAREGIVER"},
            synchronize_session=False,
        )
        db.commit()

        associations = _contextual_associations(
            db, person.id, [anchor_event], datetime.now(timezone.utc)
        )
        associated_types = {item["event_type"] for item in associations}
        assert "sleep_change" in associated_types
        assert "medication_change" not in associated_types
        assert not any(value.startswith("other_context_") for value in associated_types)
        assert all(deleted_source_id not in item["evidence_ids"] for item in associations)
    finally:
        db.close()
        teardown_db()


def test_significance_snapshot_integrity_verification_detects_tampering():
    import json

    payload = {
        "algorithm_version": "care-significance-evidence-v5",
        "person_id": "person-1",
        "events": [{"id": "event-1", "status": "recorded"}],
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"),
                   ensure_ascii=False, allow_nan=False).encode("utf-8")
    ).hexdigest()
    snapshot = {
        "snapshot_version": "care-significance-source-snapshot.v5",
        "algorithm_version": "care-significance-evidence-v5",
        "fingerprint_payload": payload,
        "fingerprint_sha256": digest,
    }

    verified = verify_significance_source_snapshot(snapshot, digest)
    assert verified["status"] == "integrity_verified"
    assert verified["integrity_verified"] is True
    assert verified["algorithm_replay_performed"] is False

    tampered = {
        **snapshot,
        "fingerprint_payload": {
            **payload,
            "events": [{"id": "event-1", "status": "deleted_by_caregiver"}],
        },
    }
    rejected = verify_significance_source_snapshot(tampered, digest)
    assert rejected["status"] == "integrity_mismatch"
    assert rejected["integrity_verified"] is False

    legacy = verify_significance_source_snapshot({
        "snapshot_version": "care-significance-source-snapshot.v2",
        "algorithm_version": "legacy-unversioned",
    })
    assert legacy["status"] == "legacy_unverifiable"
    assert legacy["algorithm_replay_performed"] is False


def test_significance_snapshot_preserves_resolved_conflict_remainder_and_resolution_history():
    setup_db()
    try:
        from app.core.database import get_db
        from app.models.uncertainty import Contradiction, ContradictionResolutionEvent
        from app.services.change_detection import detect_event_changes

        app.dependency_overrides[get_db] = override_get_db
        db, person, caregiver = _seed_person()
        now = datetime.now(timezone.utc)
        event = _add_event(
            db, person, caregiver, "confusion",
            "Caregiver reported a disputed medication-related confusion episode",
            days_ago=1,
            evidence_text="Caregiver report: the timing was clarified, but the dose remains disputed.",
        )
        evidence_ids = list(event.evidence_ids or [])
        conflict = Contradiction(
            person_id=person.id,
            subject_type="confusion",
            subject_id="",
            field="reported_state",
            description="Two caregiver accounts disagree about the medication dose.",
            evidence_ids=evidence_ids,
            matching_candidate_ids=[event.id],
            source_assertion_ids=[],
            resolution_status="resolved",
            resolution_scope="The event date was clarified only.",
            unresolved_remainder="The medication dose remains disputed.",
        )
        db.add(conflict)
        db.flush()
        resolution = ContradictionResolutionEvent(
            contradiction_id=conflict.id,
            person_id=person.id,
            actor_caregiver_id=caregiver.id,
            previous_status="unresolved",
            new_status="resolved",
            rationale="The event date was confirmed; the medication dose was not resolved.",
            resolution_scope="event_date_only",
            unresolved_remainder="The medication dose remains disputed.",
            evidence_ids=evidence_ids,
        )
        db.add(resolution)
        db.commit()

        changes = detect_event_changes(db, person.id, "confusion", None, now)
        assert len(changes) == 1
        assessment = db.query(SignificanceAssessment).filter(
            SignificanceAssessment.id == changes[0].significance_assessment_id
        ).one()
        assert assessment.evidence_status == EvidenceStatus.CONTRADICTORY
        snapshot = assessment.source_snapshot
        assert snapshot["relevant_conflicts"][0]["resolution_status"] == "resolved"
        assert snapshot["relevant_conflicts"][0]["unresolved_remainder"] == (
            "The medication dose remains disputed."
        )
        assert snapshot["conflict_resolution_history"][0]["rationale"] == (
            "The event date was confirmed; the medication dose was not resolved."
        )
        lineage = db.query(SignificanceAssessmentEvidence).filter(
            SignificanceAssessmentEvidence.assessment_id == assessment.id
        ).all()
        assert any(
            row.source_type == "contradiction_resolution_event"
            and row.source_id == resolution.id
            for row in lineage
        )
        db.close()
    finally:
        teardown_db()


def test_missing_or_malformed_baseline_confidence_fails_closed():
    from app.core.change_enums import BaselineConfidence
    from app.services.significance import _baseline_confidence

    assert _baseline_confidence(None) == BaselineConfidence.INSUFFICIENT
    assert _baseline_confidence("not-a-confidence-level") == BaselineConfidence.INSUFFICIENT
    assert _baseline_confidence("low") == BaselineConfidence.LOW


def test_personal_baseline_confidence_requires_observations_across_multiple_days():
    from app.core.change_enums import BaselineConfidence
    from app.services.baseline import _baseline_confidence_for_history

    assert _baseline_confidence_for_history(
        coverage_complete=True, history_truncated=False,
        event_count=8, distinct_observation_days=1,
    ) == BaselineConfidence.LOW
    assert _baseline_confidence_for_history(
        coverage_complete=True, history_truncated=False,
        event_count=2, distinct_observation_days=2,
    ) == BaselineConfidence.MODERATE
    assert _baseline_confidence_for_history(
        coverage_complete=True, history_truncated=False,
        event_count=5, distinct_observation_days=3,
    ) == BaselineConfidence.HIGH
    assert _baseline_confidence_for_history(
        coverage_complete=False, history_truncated=False,
        event_count=20, distinct_observation_days=10,
    ) == BaselineConfidence.LOW
    assert _baseline_confidence_for_history(
        coverage_complete=True, history_truncated=True,
        event_count=20, distinct_observation_days=10,
    ) == BaselineConfidence.LOW


def test_baseline_comparison_preserves_caregiver_coverage_limitations():
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from app.core.change_enums import BaselineConfidence
    from app.services.baseline import compare_to_baseline

    baseline = SimpleNamespace(
        window_start=datetime(2025, 1, 1, tzinfo=timezone.utc),
        window_end=datetime(2025, 6, 1, tzinfo=timezone.utc),
        event_count=8,
        frequency_per_period=2.0,
        confidence=BaselineConfidence.HIGH,
        is_stable=True,
        observation_density=1.0,
        coverage_status="covered",
        history_completeness="complete",
        analysis_version="longitudinal-baseline-v6-subject-scope-temporal-confidence",
    )
    comparison = compare_to_baseline(baseline, current_count=3)
    assert comparison["baseline_coverage_status"] == "covered"
    assert comparison["baseline_history_completeness"] == "complete"
    assert comparison["baseline_analysis_version"] == baseline.analysis_version
    assert any("recorded by a caregiver" in value for value in comparison["baseline_coverage_limitations"])
