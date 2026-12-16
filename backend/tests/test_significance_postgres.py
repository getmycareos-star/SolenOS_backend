"""PostgreSQL acceptance tests for correction-aware care significance lineage."""
import os
from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg2://", "postgresql+psycopg://")),
    reason="requires migrated PostgreSQL DATABASE_URL",
)

from app.models.care import CareEvent, Caregiver, Evidence, Person
from app.models.care_continuity import EvidenceReviewRecord
from app.models.significance import SignificanceAssessment, SignificanceAssessmentEvidence
from app.services.change_detection import detect_event_changes
from app.models.change import Change
from app.core.change_enums import ChangeType, ChangeDirection, EvidenceStatus
from app.services import change_intelligence_reconciliation as reconciliation
from app.services.change_intelligence_reconciliation import reconcile_person_change_intelligence


def test_postgres_assessment_lineage_is_person_scoped_and_retires_after_source_withdrawal():
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"care-significance-person-{suffix}"
    caregiver_id = f"care-significance-caregiver-{suffix}"
    event_id = f"care-significance-event-{suffix}"
    evidence_id = f"care-significance-evidence-{suffix}"
    withdrawn_evidence_id = f"care-significance-withdrawn-evidence-{suffix}"
    retired_evidence_id = f"care-significance-retired-evidence-{suffix}"
    other_person_id = f"care-significance-other-person-{suffix}"
    other_caregiver_id = f"care-significance-other-caregiver-{suffix}"
    other_event_id = f"care-significance-other-event-{suffix}"
    now = datetime.now(timezone.utc)

    try:
        with Session() as db:
            db.add_all([
                Person(id=person_id, name="Significance lineage recipient"),
                Person(id=other_person_id, name="Other recipient"),
            ])
            db.flush()
            db.add_all([
                Caregiver(
                    id=caregiver_id, name="Significance caregiver",
                    relationship="Family", person_id=person_id,
                ),
                Caregiver(
                    id=other_caregiver_id, name="Other caregiver",
                    relationship="Family", person_id=other_person_id,
                ),
            ])
            db.flush()
            db.add_all([
                Evidence(
                    id=evidence_id, person_id=person_id, type="caregiver_note",
                    source_text="The caregiver recorded one fatigue observation.",
                    uploaded_by_caregiver_id=caregiver_id,
                    reported_by_caregiver_id=caregiver_id,
                    occurred_at=now - timedelta(days=1),
                    occurred_at_precision="exact",
                    evidence_status="accepted",
                ),
                Evidence(
                    id=withdrawn_evidence_id, person_id=person_id, type="caregiver_note",
                    source_text="A withdrawn source with an earlier contested reliability review.",
                    uploaded_by_caregiver_id=caregiver_id,
                    reported_by_caregiver_id=caregiver_id,
                    occurred_at=now - timedelta(days=1),
                    occurred_at_precision="exact",
                    evidence_status="deleted_by_caregiver",
                ),
                Evidence(
                    id=retired_evidence_id, person_id=person_id, type="caregiver_note",
                    source_text="A source explicitly withdrawn from current use.",
                    uploaded_by_caregiver_id=caregiver_id,
                    reported_by_caregiver_id=caregiver_id,
                    occurred_at=now - timedelta(days=1),
                    occurred_at_precision="exact",
                    evidence_status="withdrawn",
                ),
                CareEvent(
                    id=event_id, person_id=person_id, event_type="fatigue",
                    status="recorded", occurred_at=now - timedelta(days=1),
                    occurred_at_precision="exact", title="Fatigue observation",
                    description="One caregiver-reported fatigue observation.",
                    evidence_ids=[evidence_id, withdrawn_evidence_id, retired_evidence_id],
                    created_by_caregiver_id=caregiver_id,
                ),
                EvidenceReviewRecord(
                    id=f"care-significance-withdrawn-review-{suffix}",
                    person_id=person_id,
                    evidence_id=withdrawn_evidence_id,
                    review_type="reliability",
                    outcome="contested",
                    rationale="This source was later withdrawn by the caregiver.",
                    criteria=["source_attribution"],
                    policy_version="care-significance-test-v0",
                    source_attribution_snapshot="Withdrawn source",
                    reviewed_by_caregiver_id=caregiver_id,
                    request_fingerprint=f"withdrawn-review-{suffix}",
                    created_at=now - timedelta(seconds=3),
                ),
                EvidenceReviewRecord(
                    id=f"care-significance-review-{suffix}",
                    person_id=person_id,
                    evidence_id=evidence_id,
                    review_type="quality",
                    outcome="limited",
                    rationale="The report is attributable but does not independently verify the observation.",
                    criteria=["attribution", "independent_confirmation"],
                    policy_version="care-significance-test-v1",
                    source_attribution_snapshot="Family caregiver report",
                    reviewed_by_caregiver_id=caregiver_id,
                    request_fingerprint=f"review-request-{suffix}",
                    created_at=now - timedelta(seconds=2),
                ),
                CareEvent(
                    id=other_event_id, person_id=other_person_id,
                    event_type="fatigue", status="recorded",
                    occurred_at=now - timedelta(days=1),
                    occurred_at_precision="exact", title="Other person's fatigue",
                    evidence_ids=[], created_by_caregiver_id=other_caregiver_id,
                ),
            ])
            db.flush()

            changes = detect_event_changes(db, person_id, "fatigue", None, now)
            assert changes
            assessment = db.query(SignificanceAssessment).filter(
                SignificanceAssessment.id == changes[0].significance_assessment_id,
                SignificanceAssessment.person_id == person_id,
            ).one()
            assert assessment.algorithm_version == "care-significance-evidence-v6-conservative-baseline"
            assert len(assessment.evidence_fingerprint or "") == 64
            snapshot = assessment.source_snapshot
            assert snapshot["snapshot_version"] == "care-significance-source-snapshot.v6"
            assert snapshot["functional_domain_registry"]["version"] == "functional-care-domains-v2"
            assert len(snapshot["functional_domain_registry"]["event_domains"]) == 24
            assert len(snapshot["functional_domain_registry"]["registered_domains"]) == 11
            assert set(snapshot["functional_domain_registry"]["quick_check_in_areas"]) == {
                "sleep", "eating_and_drinking", "mobility", "mood_and_behavior",
                "communication", "daily_routine", "personal_care",
            }
            assert snapshot["functional_domain_registry"]["quick_check_in_domains"]["mood_and_behavior"] == "mood_behavior"
            assert snapshot["algorithm_version"] == assessment.algorithm_version
            assert snapshot["person_id"] == person_id
            assert snapshot["source_coverage"]["care_assertions"]["status"] == "available"
            assert isinstance(snapshot["source_coverage"]["care_assertions"]["current_assertions_in_scope"], int)
            assert assessment.evidence_status == EvidenceStatus.REPORTED
            # The withdrawn source remains in the immutable lineage snapshot,
            # but it must not be attached to the assessment's supporting IDs
            # or any scored dimension.
            assert withdrawn_evidence_id not in set(assessment.evidence_ids or [])
            assert retired_evidence_id not in set(assessment.evidence_ids or [])
            assert all(
                withdrawn_evidence_id not in set(dimension.get("evidence_ids") or [])
                for dimension in (assessment.dimensions or [])
            )
            assert any(
                item["id"] == withdrawn_evidence_id
                and item["status"] == "deleted_by_caregiver"
                for item in snapshot["source_records"]
                if item.get("record_type") == "evidence"
            )
            assert any(
                item["id"] == retired_evidence_id
                and item["status"] == "withdrawn"
                for item in snapshot["source_records"]
                if item.get("record_type") == "evidence"
            )
            withdrawn_review_snapshot = next(
                item for item in snapshot["source_records"]
                if item["source_type"] == "evidence_review"
                and item["evidence_id"] == withdrawn_evidence_id
            )
            assert withdrawn_review_snapshot["outcome"] == "contested"
            assert any(
                item["id"] == event_id
                and item["event_type"] == "fatigue"
                and item["description"] == "One caregiver-reported fatigue observation."
                for item in snapshot["events"]
            )
            assert any(
                item["id"] == evidence_id
                and item["source_text_sha256"]
                for item in snapshot["source_records"]
            )
            review_snapshot = next(
                item for item in snapshot["source_records"]
                if item["source_type"] == "evidence_review"
                and item["evidence_id"] == evidence_id
            )
            assert review_snapshot["outcome"] == "limited"
            assert review_snapshot["rationale_sha256"]
            assert review_snapshot["source_attribution_sha256"]
            assert review_snapshot["reviewed_by_caregiver_id"] == caregiver_id
            assert review_snapshot["request_fingerprint"] == f"review-request-{suffix}"

            dependencies = db.query(SignificanceAssessmentEvidence).filter(
                SignificanceAssessmentEvidence.assessment_id == assessment.id,
                SignificanceAssessmentEvidence.person_id == person_id,
            ).all()
            assert any(
                row.source_type == "care_event" and row.source_id == event_id
                for row in dependencies
            )
            assert any(
                row.source_type == "evidence" and row.source_id == evidence_id
                for row in dependencies
            )
            assert any(
                row.source_type == "evidence_review_record"
                and row.evidence_role == "evidence_quality_review"
                for row in dependencies
            )
            assert all(row.person_id != other_person_id for row in dependencies)
            prior_explanation = assessment.explanation
            first_assessment_id = assessment.id
            first_fingerprint = assessment.evidence_fingerprint

            # A later source-quality review changes the assessment dependency
            # graph even when the CareEvent and Evidence IDs remain unchanged.
            db.add(EvidenceReviewRecord(
                id=f"care-significance-review-followup-{suffix}",
                person_id=person_id,
                evidence_id=evidence_id,
                review_type="reliability",
                outcome="contested",
                rationale="The initial report needs additional context before interpretation.",
                criteria=["context_completeness"],
                policy_version="care-significance-test-v2",
                source_attribution_snapshot="Family caregiver report; context incomplete",
                reviewed_by_caregiver_id=caregiver_id,
                request_fingerprint=f"review-followup-{suffix}",
                created_at=now - timedelta(seconds=1),
            ))
            db.flush()
            reviewed_changes = detect_event_changes(db, person_id, "fatigue", None, now)
            # A contested sole source is no longer eligible to support a
            # longitudinal event count. Retire the prior assessment rather
            # than manufacturing a new contradictory occurrence from it.
            assert reviewed_changes == []
            db.refresh(assessment)
            assert assessment.id == first_assessment_id
            assert assessment.is_active is False
            assert assessment.reassessment_reason == "source_evidence_no_longer_eligible"
            prior_explanation = assessment.explanation

            # A later supported reliability review supersedes the earlier
            # contested decision without mutating the old assessment.
            db.add(EvidenceReviewRecord(
                id=f"care-significance-review-supported-{suffix}",
                person_id=person_id,
                evidence_id=evidence_id,
                review_type="reliability",
                outcome="supported",
                rationale="The source attribution was reviewed and supported.",
                criteria=["source_attribution"],
                policy_version="care-significance-test-v3",
                source_attribution_snapshot="Family caregiver report; attribution supported",
                reviewed_by_caregiver_id=caregiver_id,
                request_fingerprint=f"review-supported-{suffix}",
                created_at=now,
            ))
            db.flush()
            supported_changes = detect_event_changes(db, person_id, "fatigue", None, now)
            assert supported_changes
            supported_assessment = db.query(SignificanceAssessment).filter(
                SignificanceAssessment.id == supported_changes[0].significance_assessment_id,
                SignificanceAssessment.person_id == person_id,
            ).one()
            db.refresh(assessment)
            assert supported_assessment.id != assessment.id
            assert supported_assessment.evidence_status == EvidenceStatus.REPORTED
            assert assessment.is_active is False
            assessment = supported_assessment
            prior_explanation = assessment.explanation

            # If every currently eligible source is explicitly reviewed as
            # insufficient, the evidence status must become unknown rather
            # than retaining a reported basis for significance.
            quality_review_time = now + timedelta(seconds=1)
            quality_reference_time = now + timedelta(seconds=2)
            db.add(EvidenceReviewRecord(
                id=f"care-significance-review-insufficient-{suffix}",
                person_id=person_id,
                evidence_id=evidence_id,
                review_type="quality",
                outcome="insufficient",
                rationale="The source does not contain enough reliable detail for assessment.",
                criteria=["record_completeness"],
                policy_version="care-significance-test-v4",
                source_attribution_snapshot="Family caregiver report; insufficient detail",
                reviewed_by_caregiver_id=caregiver_id,
                request_fingerprint=f"review-insufficient-{suffix}",
                created_at=quality_review_time,
            ))
            db.flush()
            insufficient_changes = detect_event_changes(
                db, person_id, "fatigue", None, quality_reference_time
            )
            # Insufficient sole-source evidence is excluded from the comparison
            # population; its earlier assessment remains historical and inactive.
            assert insufficient_changes == []
            db.refresh(assessment)
            assert assessment.is_active is False
            assert assessment.reassessment_reason == "source_evidence_no_longer_eligible"
            prior_explanation = assessment.explanation

            # Withdrawing the only linked evidence source must retire the
            # assessment even when the CareEvent row itself remains recorded.
            source = db.query(Evidence).filter(
                Evidence.id == evidence_id, Evidence.person_id == person_id
            ).one()
            source.evidence_status = "deleted_by_caregiver"
            db.flush()
            assert detect_event_changes(db, person_id, "fatigue", None, quality_reference_time) == []
            db.flush()
            db.refresh(assessment)
            assert assessment.is_active is False
            assert assessment.reassessment_reason == "source_evidence_no_longer_eligible"
            assert assessment.explanation == prior_explanation
            final_dependencies = db.query(SignificanceAssessmentEvidence).filter(
                SignificanceAssessmentEvidence.assessment_id == assessment.id,
                SignificanceAssessmentEvidence.person_id == person_id,
            ).all()
            assert final_dependencies
            assert any(
                row.source_type == "evidence_review_record"
                for row in final_dependencies
            )
            db.rollback()
    finally:
        engine.dispose()



def test_postgres_replacement_source_supersedes_assessment_without_rewriting_history():
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"care-significance-replacement-person-{suffix}"
    caregiver_id = f"care-significance-replacement-caregiver-{suffix}"
    old_event_id = f"care-significance-old-event-{suffix}"
    new_event_id = f"care-significance-new-event-{suffix}"
    old_evidence_id = f"care-significance-old-evidence-{suffix}"
    new_evidence_id = f"care-significance-new-evidence-{suffix}"
    now = datetime.now(timezone.utc)

    try:
        with Session() as db:
            # Flush the parent care-space row before its caregiver FK.
            # Relying on add_all ordering is not a valid PostgreSQL fixture.
            person = Person(id=person_id, name="Replacement lineage recipient")
            db.add(person)
            db.flush()
            caregiver = Caregiver(
                id=caregiver_id, name="Replacement caregiver",
                relationship="Family", person_id=person_id,
            )
            db.add(caregiver)
            db.flush()
            db.add_all([
                Evidence(
                    id=old_evidence_id, person_id=person_id, type="caregiver_note",
                    source_text="Earlier fatigue report.",
                    uploaded_by_caregiver_id=caregiver_id,
                    reported_by_caregiver_id=caregiver_id,
                    occurred_at=now - timedelta(days=3),
                    occurred_at_precision="exact",
                    evidence_status="accepted",
                ),
                CareEvent(
                    id=old_event_id, person_id=person_id, event_type="fatigue",
                    status="recorded", occurred_at=now - timedelta(days=3),
                    occurred_at_precision="exact", title="Earlier fatigue report",
                    evidence_ids=[old_evidence_id],
                    created_by_caregiver_id=caregiver_id,
                ),
            ])
            db.flush()
            first_changes = detect_event_changes(db, person_id, "fatigue", None, now)
            assert first_changes
            first_assessment = db.query(SignificanceAssessment).filter(
                SignificanceAssessment.id == first_changes[0].significance_assessment_id
            ).one()
            original_explanation = first_assessment.explanation
            first_assessment_id = first_assessment.id

            old_event = db.query(CareEvent).filter(
                CareEvent.id == old_event_id, CareEvent.person_id == person_id
            ).one()
            old_event.status = "superseded"
            db.add_all([
                Evidence(
                    id=new_evidence_id, person_id=person_id, type="caregiver_note",
                    source_text="Corrected fatigue report.",
                    uploaded_by_caregiver_id=caregiver_id,
                    reported_by_caregiver_id=caregiver_id,
                    occurred_at=now - timedelta(days=2),
                    occurred_at_precision="exact",
                    evidence_status="accepted",
                ),
                CareEvent(
                    id=new_event_id, person_id=person_id, event_type="fatigue",
                    status="recorded", occurred_at=now - timedelta(days=2),
                    occurred_at_precision="exact", title="Corrected fatigue report",
                    evidence_ids=[new_evidence_id],
                    created_by_caregiver_id=caregiver_id,
                ),
            ])
            db.flush()
            replacement_changes = detect_event_changes(db, person_id, "fatigue", None, now)
            assert replacement_changes
            replacement = db.query(SignificanceAssessment).filter(
                SignificanceAssessment.id == replacement_changes[0].significance_assessment_id
            ).one()
            db.refresh(first_assessment)

            assert replacement.id != first_assessment_id
            assert first_assessment.is_active is False
            assert first_assessment.superseded_by_assessment_id == replacement.id
            assert first_assessment.explanation == original_explanation
            assert replacement.reassessment_reason == "source_evidence_changed"

            replacement_sources = db.query(SignificanceAssessmentEvidence).filter(
                SignificanceAssessmentEvidence.assessment_id == replacement.id,
                SignificanceAssessmentEvidence.person_id == person_id,
            ).all()
            source_ids = {row.source_id for row in replacement_sources}
            assert new_event_id in source_ids
            assert new_evidence_id in source_ids
            assert old_event_id not in source_ids
            assert old_evidence_id not in source_ids
            db.rollback()
    finally:
        engine.dispose()


def test_postgres_reconciliation_retires_change_when_last_event_row_is_gone(monkeypatch):
    """A source category must remain discoverable from its assessment history."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"care-significance-orphan-person-{suffix}"
    caregiver_id = f"care-significance-orphan-caregiver-{suffix}"

    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Historical assessment recipient"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Historical assessment caregiver",
                relationship="Family", person_id=person_id,
            ))
            db.flush()
            historical_change = Change(
                person_id=person_id,
                subject_type="fatigue",
                subject_id="",
                change_type=ChangeType.EMERGENCE,
                change_direction=ChangeDirection.INCREASING,
                previous_state="No earlier report available",
                current_state="One fatigue report recorded",
                previous_count=None,
                current_count=1,
                evidence_ids=[],
                explanation="Historical fatigue assessment.",
                confirmation_status="detected",
                is_active=True,
            )
            db.add(historical_change)
            db.commit()

            # Keep this acceptance test focused on source-category discovery and
            # retirement. Other derived systems are independently tested.
            monkeypatch.setattr(reconciliation, "detect_patterns", lambda *args, **kwargs: [])
            monkeypatch.setattr(reconciliation, "detect_cross_domain_patterns", lambda *args, **kwargs: [])
            monkeypatch.setattr(reconciliation, "detect_assertion_changes", lambda *args, **kwargs: [])
            monkeypatch.setattr(reconciliation, "detect_numeric_observation_changes", lambda *args, **kwargs: [])
            monkeypatch.setattr(reconciliation, "reconcile_information_gaps_from_accepted_assertions", lambda *args, **kwargs: None)
            monkeypatch.setattr(reconciliation, "next_best_questions", lambda *args, **kwargs: [])
            monkeypatch.setattr(reconciliation, "reassess_open_question_lifecycle", lambda *args, **kwargs: None)
            monkeypatch.setattr(reconciliation, "create_proactive_care_notifications", lambda *args, **kwargs: None)

            reconcile_person_change_intelligence(db, person_id)
            db.flush()
            db.refresh(historical_change)
            assert historical_change.is_active is False
            assert "no eligible source events remain" in historical_change.explanation.lower()
            db.commit()
    finally:
        engine.dispose()


def test_postgres_longitudinal_windows_exclude_events_with_unknown_time_precision():
    from app.services.baseline import get_longitudinal_event_counts

    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"care-significance-time-person-{suffix}"
    caregiver_id = f"care-significance-time-caregiver-{suffix}"
    exact_event_id = f"care-significance-exact-event-{suffix}"
    unknown_event_id = f"care-significance-unknown-event-{suffix}"
    now = datetime.now(timezone.utc)

    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Time precision recipient"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Time precision caregiver",
                relationship="Family", person_id=person_id,
            ))
            db.flush()
            db.add_all([
                CareEvent(
                    id=exact_event_id, person_id=person_id, event_type="fall",
                    status="recorded", occurred_at=now - timedelta(days=3),
                    occurred_at_precision="exact", title="Precisely dated report",
                    evidence_ids=[], created_by_caregiver_id=caregiver_id,
                ),
                CareEvent(
                    id=unknown_event_id, person_id=person_id, event_type="fall",
                    status="recorded", occurred_at=now - timedelta(days=2),
                    occurred_at_precision="legacy_unverified",
                    title="Report with uncertain date", evidence_ids=[],
                    created_by_caregiver_id=caregiver_id,
                ),
            ])
            db.flush()

            result = get_longitudinal_event_counts(
                db, person_id, "fall", None, now
            )

            assert [row.id for row in result["all_events"]] == [exact_event_id]
            assert result["total_events"] == 1
            assert result["current_window_count"] == 1
            db.rollback()
    finally:
        engine.dispose()
