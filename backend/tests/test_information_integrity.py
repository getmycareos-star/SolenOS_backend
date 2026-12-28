from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
import pytest
import inspect
from datetime import timezone

from app.core.database import Base
from app.main import app  # register the complete ORM metadata before create_all
from app.api.care_continuity import get_information_integrity_overview, get_information_integrity_history_as_of
from app.models.care import Person, Caregiver, Evidence, CareEvent, Correction
from app.models.care_continuity import CareAssertion, CareStateRevision, EvidenceClaimDependency, EvidenceReviewRecord, EvidenceSourceRelationship
from app.models.uncertainty import Contradiction, InformationGap
from app.core.uncertainty_enums import EpistemicState, GapReason, Priority, GapLifecycleStatus
from app.services.information_integrity import build_information_integrity_overview, reconstruct_revision_backed_history_as_of


def _session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, expire_on_commit=False)()


def test_integrity_overview_preserves_reported_uncertainty_and_open_conflict():
    db = _session()
    try:
        person = Person(id="integrity-person", name="Test person")
        caregiver = Caregiver(
            id="integrity-caregiver", name="Reporter",
            relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        evidence = Evidence(
            id="integrity-evidence", person_id=person.id, type="text",
            source_text="I think she may have fallen.",
            uploaded_by_caregiver_id=caregiver.id,
            source_type="caregiver_report",
            original_author="Hospital discharge summary author",
            occurred_at_precision="unknown",
        )
        db.add(evidence)
        db.flush()
        db.add(CareAssertion(
            id="integrity-assertion", person_id=person.id,
            subject_type="person", subject_id=person.id,
            field="possible_fall", asserted_value="may have fallen",
            source_label="Caregiver report", source_text="I think she may have fallen.",
            evidence_ids=[evidence.id], assertion_status="reported",
            epistemic_state="reported", created_by_caregiver_id=caregiver.id,
        ))
        db.add(Contradiction(
            id="integrity-conflict", person_id=person.id,
            subject_type="person", subject_id=person.id, field="fall",
            description="Caregivers disagree about whether a fall occurred.",
            evidence_ids=[evidence.id], resolution_status="unresolved",
        ))
        db.add(InformationGap(
            id="integrity-gap", person_id=person.id,
            subject_type="person", subject_id=person.id, field="event_time",
            description="The event time is not known.",
            epistemic_state=EpistemicState.UNKNOWN, gap_reason=GapReason.NOT_DOCUMENTED,
            priority=Priority.INFORMATIONAL, lifecycle_status=GapLifecycleStatus.OPEN,
            evidence_ids=[evidence.id],
        ))
        db.commit()

        result = build_information_integrity_overview(db, person.id)
        assert result["trust_score"] is None
        assert result["assertions"]["active_unverified_or_nonfactual_states"] == 1
        assert result["assertions"]["active_without_source_anchor"] == 0
        assert result["source_attribution"]["evidence_without_explicit_reporter"] == 1
        assert result["temporal_integrity"]["evidence_with_nonexact_or_legacy_precision"] == 1
        assert result["conflicts"]["active_unresolved_or_partial"] == 1
        assert result["information_gaps"]["open_or_partial"] == 1
        assert result["status"] == "attention_required"
        assert result["is_clinical_assessment"] is False
        assert any("unresolved" in warning for warning in result["warnings"])
    finally:
        db.close()


def test_integrity_overview_flags_missing_source_anchor_and_partial_history():
    db = _session()
    try:
        person = Person(id="integrity-person-2", name="Test person")
        caregiver = Caregiver(
            id="integrity-caregiver-2", name="Reporter",
            relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        db.add(CareAssertion(
            id="integrity-assertion-2", person_id=person.id,
            subject_type="person", subject_id=person.id,
            field="sleep", asserted_value="sleeping poorly",
            source_label="Caregiver report", assertion_status="reported",
            epistemic_state="reported", evidence_ids=[],
            created_by_caregiver_id=caregiver.id,
        ))
        db.commit()

        result = build_information_integrity_overview(db, person.id)
        assert result["assertions"]["active_without_source_anchor"] == 1
        assert result["coverage"]["historical_reconstruction"] == "partial_revision_history_only"
        assert result["trust_score"] is None
        assert result["status"] == "attention_required"
    finally:
        db.close()



def test_integrity_overview_detects_cross_person_evidence_reference_without_exposing_foreign_record():
    db = _session()
    try:
        first = Person(id="integrity-owner", name="Record owner")
        second = Person(id="integrity-other", name="Other person")
        reporter = Caregiver(
            id="integrity-owner-caregiver", name="Reporter",
            relationship="Family", person_id=first.id,
        )
        other_reporter = Caregiver(
            id="integrity-other-caregiver", name="Other reporter",
            relationship="Family", person_id=second.id,
        )
        db.add_all([first, second, reporter, other_reporter])
        db.flush()
        db.add(Evidence(
            id="foreign-evidence-id", person_id=second.id, type="text",
            source_text="Private information belonging to another person.",
            uploaded_by_caregiver_id=other_reporter.id,
        ))
        db.add(CareAssertion(
            id="cross-person-reference-claim", person_id=first.id,
            subject_type="person", subject_id=first.id, field="status",
            asserted_value="reported", source_label="Caregiver report",
            assertion_status="reported", epistemic_state="reported",
            evidence_ids=["foreign-evidence-id"],
            created_by_caregiver_id=reporter.id,
        ))
        db.add(EvidenceReviewRecord(
            id="cross-person-review", evidence_id="foreign-evidence-id",
            person_id=first.id, review_type="source_confidence",
            outcome="verified", rationale="Invalid cross-person review fixture.",
            criteria=["source_identity"], policy_version="test.v1",
            source_attribution_snapshot="{}",
            reviewed_by_caregiver_id=reporter.id,
        ))
        db.commit()

        result = build_information_integrity_overview(db, first.id)
        assert result["assertions"]["missing_or_cross_person_evidence_references"] == 1
        assert result["evidence_reference_integrity"]["unresolvable_references_by_source_family"]["evidence_reviews"] == 1
        assert result["evidence_reviews"]["latest_reviews_by_evidence_and_type"] == 0
        assert "foreign-evidence-id" not in str(result)
    finally:
        db.close()


def test_integrity_overview_flags_dependents_of_withdrawn_upstream_claim():
    db = _session()
    try:
        person = Person(id="integrity-dependency-person", name="Test person")
        caregiver = Caregiver(
            id="integrity-dependency-caregiver", name="Reviewer",
            relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        upstream = CareAssertion(
            id="integrity-upstream", person_id=person.id,
            subject_type="person", subject_id=person.id, field="medication",
            asserted_value="stopped", source_label="Caregiver report",
            assertion_status="withdrawn", epistemic_state="reported",
            created_by_caregiver_id=caregiver.id,
        )
        dependent = CareAssertion(
            id="integrity-dependent", person_id=person.id,
            subject_type="person", subject_id=person.id, field="medication_risk",
            asserted_value="possible interruption", source_label="Derived assessment",
            assertion_status="accepted", epistemic_state="inferred",
            created_by_caregiver_id=caregiver.id,
        )
        db.add_all([upstream, dependent])
        db.flush()
        db.add(EvidenceClaimDependency(
            id="integrity-dependency-edge", person_id=person.id,
            claim_id=dependent.id, depends_on_claim_id=upstream.id,
            dependency_type="derived_from", rationale="The assessment depends on the medication report.",
            created_by_caregiver_id=caregiver.id,
        ))
        db.commit()

        result = build_information_integrity_overview(db, person.id)
        assert result["dependencies"]["dependent_claims_potentially_requiring_reassessment"] == 1
        assert result["dependencies"]["potentially_stale_dependent_claim_ids"] == [dependent.id]
    finally:
        db.close()


def test_integrity_dependency_monitor_respects_supersession_and_alternative_support_edges():
    db = _session()
    try:
        person = Person(id="integrity-edge-person", name="Test person")
        caregiver = Caregiver(
            id="integrity-edge-caregiver", name="Reviewer",
            relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        claims = [
            CareAssertion(
                id="integrity-old-claim", person_id=person.id,
                subject_type="person", subject_id=person.id, field="mobility",
                asserted_value="walks unaided", source_label="Caregiver report",
                assertion_status="withdrawn", epistemic_state="reported",
                created_by_caregiver_id=caregiver.id,
            ),
            CareAssertion(
                id="integrity-replacement-claim", person_id=person.id,
                subject_type="person", subject_id=person.id, field="mobility",
                asserted_value="uses a walking frame", source_label="Caregiver report",
                assertion_status="accepted", epistemic_state="reported",
                created_by_caregiver_id=caregiver.id,
            ),
            CareAssertion(
                id="integrity-support-a", person_id=person.id,
                subject_type="person", subject_id=person.id, field="care_plan",
                asserted_value="support source A", source_label="Caregiver report",
                assertion_status="withdrawn", epistemic_state="reported",
                created_by_caregiver_id=caregiver.id,
            ),
            CareAssertion(
                id="integrity-support-b", person_id=person.id,
                subject_type="person", subject_id=person.id, field="care_plan",
                asserted_value="support source B", source_label="Caregiver report",
                assertion_status="accepted", epistemic_state="reported",
                created_by_caregiver_id=caregiver.id,
            ),
            CareAssertion(
                id="integrity-multi-supported", person_id=person.id,
                subject_type="person", subject_id=person.id, field="care_plan_summary",
                asserted_value="supported summary", source_label="Derived assessment",
                assertion_status="accepted", epistemic_state="inferred",
                created_by_caregiver_id=caregiver.id,
            ),
        ]
        db.add_all(claims)
        db.flush()
        db.add_all([
            EvidenceClaimDependency(
                id="integrity-supersedes-edge", person_id=person.id,
                claim_id="integrity-replacement-claim",
                depends_on_claim_id="integrity-old-claim",
                dependency_type="supersedes", rationale="Replacement history only.",
                created_by_caregiver_id=caregiver.id,
            ),
            EvidenceClaimDependency(
                id="integrity-support-edge-a", person_id=person.id,
                claim_id="integrity-multi-supported",
                depends_on_claim_id="integrity-support-a",
                dependency_type="supports", rationale="Alternative support A.",
                created_by_caregiver_id=caregiver.id,
            ),
            EvidenceClaimDependency(
                id="integrity-support-edge-b", person_id=person.id,
                claim_id="integrity-multi-supported",
                depends_on_claim_id="integrity-support-b",
                dependency_type="supports", rationale="Alternative support B.",
                created_by_caregiver_id=caregiver.id,
            ),
        ])
        db.commit()

        result = build_information_integrity_overview(db, person.id)
        assert result["dependencies"]["dependent_claims_potentially_requiring_reassessment"] == 0
    finally:
        db.close()


def test_integrity_overview_accepts_a_self_contained_attributed_caregiver_report_as_its_source():
    db = _session()
    try:
        person = Person(id="integrity-self-report-person", name="Test person")
        caregiver = Caregiver(
            id="integrity-self-report-caregiver", name="Reporter",
            relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        db.add(CareAssertion(
            id="integrity-self-report-claim", person_id=person.id,
            subject_type="person", subject_id=person.id, field="sleep",
            asserted_value="slept poorly overnight", source_label="Caregiver report",
            source_text="I observed that she slept poorly overnight.",
            assertion_status="accepted", epistemic_state="reported",
            evidence_ids=[], created_by_caregiver_id=caregiver.id,
        ))
        db.commit()

        result = build_information_integrity_overview(db, person.id)
        assert result["assertions"]["active_without_source_anchor"] == 0
        assert result["assertions"]["active_unverified_or_nonfactual_states"] == 1
    finally:
        db.close()


def test_revision_backed_history_uses_first_post_as_of_before_state_and_stays_partial():
    db = _session()
    try:
        first = Person(id="history-person", name="History owner")
        second = Person(id="history-other-person", name="Other owner")
        db.add_all([first, second])
        db.flush()
        as_of = __import__("datetime").datetime(2026, 12, 1, tzinfo=timezone.utc)
        db.add_all([
            CareStateRevision(
                id="history-revision-1", person_id=first.id,
                target_type="care_assertion", target_id="history-claim",
                revision_number=2, change_kind="updated",
                before_state='{"asserted_value":"original report"}',
                after_state='{"asserted_value":"corrected report"}',
                changed_at=__import__("datetime").datetime(2026, 12, 2, tzinfo=timezone.utc),
            ),
            CareStateRevision(
                id="history-revision-2", person_id=first.id,
                target_type="care_assertion", target_id="history-claim",
                revision_number=3, change_kind="updated",
                before_state='{"asserted_value":"corrected report"}',
                after_state='{"asserted_value":"later report"}',
                changed_at=__import__("datetime").datetime(2026, 12, 3, tzinfo=timezone.utc),
            ),
            CareStateRevision(
                id="history-unchanged-created", person_id=first.id,
                target_type="care_events", target_id="unchanged-event",
                revision_number=1, change_kind="created",
                before_state=None, after_state='{"title":"initial event"}',
                changed_at=__import__("datetime").datetime(2026, 11, 29, tzinfo=timezone.utc),
            ),
            CareStateRevision(
                id="history-unchanged-updated", person_id=first.id,
                target_type="care_events", target_id="unchanged-event",
                revision_number=2, change_kind="updated",
                before_state='{"title":"initial event"}', after_state='{"title":"latest before cutoff"}',
                changed_at=__import__("datetime").datetime(2026, 11, 30, tzinfo=timezone.utc),
            ),
            CareStateRevision(
                id="history-revision-created", person_id=first.id,
                target_type="care_events", target_id="created-after-as-of",
                revision_number=1, change_kind="created",
                before_state=None, after_state='{"title":"new event"}',
                changed_at=__import__("datetime").datetime(2026, 12, 2, tzinfo=timezone.utc),
            ),
            CareStateRevision(
                id="history-revision-foreign", person_id=second.id,
                target_type="care_assertions", target_id="foreign-claim",
                revision_number=2, change_kind="updated",
                before_state='{"asserted_value":"foreign private data"}',
                after_state='{"asserted_value":"changed"}',
                changed_at=__import__("datetime").datetime(2026, 12, 2, tzinfo=timezone.utc),
            ),
        ])
        db.commit()

        result = reconstruct_revision_backed_history_as_of(db, first.id, as_of)
        targets = {
            (row["target_type"], row["target_id"]): row
            for row in result["reconstructed_targets"]
        }
        assert result["status"] == "partial"
        assert result["complete_historical_lcr_snapshot"] is False
        assert targets[("care_assertions", "history-claim")]["state_at_as_of"]["asserted_value"] == "original report"
        assert targets[("care_assertions", "history-claim")]["recorded_target_type"] == "care_assertion"
        assert targets[("care_events", "created-after-as-of")]["existence_at_as_of"] == "did_not_exist"
        assert targets[("care_events", "unchanged-event")]["state_at_as_of"]["title"] == "latest before cutoff"
        assert targets[("care_events", "unchanged-event")]["first_change_after_as_of"] is None
        assert result["coverage"]["unchanged_targets_included"] is True
        assert result["coverage"]["targets_without_post_as_of_change"] == 1
        assert "foreign-claim" not in str(result)
    finally:
        db.close()


def test_revision_backed_history_rejects_naive_as_of_time():
    db = _session()
    try:
        person = Person(id="history-naive-person", name="Test person")
        db.add(person)
        db.commit()
        with pytest.raises(ValueError, match="timezone offset"):
            reconstruct_revision_backed_history_as_of(
                db, person.id, __import__("datetime").datetime(2026, 12, 1)
            )
    finally:
        db.close()


def test_integrity_overview_surfaces_corrections_not_fully_applied():
    db = _session()
    try:
        person = Person(id="integrity-correction-person", name="Test person")
        caregiver = Caregiver(
            id="integrity-correction-caregiver", name="Reporter",
            relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        db.add_all([
            Correction(
                id="integrity-correction-failed", person_id=person.id,
                target_type="care_assertion", target_id="claim-a",
                original_text="She stopped the medication.",
                corrected_text="She continued taking the medication.",
                reason="The earlier report was mistaken.",
                caregiver_id=caregiver.id, processing_status="failed",
            ),
            Correction(
                id="integrity-correction-completed", person_id=person.id,
                target_type="care_assertion", target_id="claim-b",
                original_text="She was confused.",
                corrected_text="She was tired.",
                reason="The caregiver clarified the observation.",
                caregiver_id=caregiver.id, processing_status="completed",
            ),
        ])
        db.commit()

        result = build_information_integrity_overview(db, person.id)
        assert result["corrections"]["processing_status_counts"] == {"failed": 1, "completed": 1}
        assert result["corrections"]["queued_processing_failed_or_legacy_unverified"] == 1
        assert result["status"] == "attention_required"
    finally:
        db.close()


def test_integrity_overview_does_not_expose_foreign_claim_ids_from_dependency_edges():
    db = _session()
    try:
        owner = Person(id="dependency-owner-person", name="Owner")
        foreign = Person(id="dependency-foreign-person", name="Foreign")
        owner_caregiver = Caregiver(
            id="dependency-owner-caregiver", name="Owner caregiver",
            relationship="Family", person_id=owner.id,
        )
        foreign_caregiver = Caregiver(
            id="dependency-foreign-caregiver", name="Foreign caregiver",
            relationship="Family", person_id=foreign.id,
        )
        db.add_all([owner, foreign, owner_caregiver, foreign_caregiver])
        db.flush()
        db.add_all([
            CareAssertion(
                id="dependency-owner-claim", person_id=owner.id,
                subject_type="person", subject_id=owner.id, field="status",
                asserted_value="owner report", source_label="Caregiver report",
                assertion_status="accepted", epistemic_state="reported",
                created_by_caregiver_id=owner_caregiver.id,
            ),
            CareAssertion(
                id="dependency-foreign-claim", person_id=foreign.id,
                subject_type="person", subject_id=foreign.id, field="status",
                asserted_value="private foreign report", source_label="Caregiver report",
                assertion_status="withdrawn", epistemic_state="reported",
                created_by_caregiver_id=foreign_caregiver.id,
            ),
        ])
        db.flush()
        db.add(EvidenceClaimDependency(
            id="dependency-cross-person-edge", person_id=owner.id,
            claim_id="dependency-foreign-claim",
            depends_on_claim_id="dependency-owner-claim",
            dependency_type="derived_from", rationale="Invalid cross-person edge.",
            created_by_caregiver_id=owner_caregiver.id,
        ))
        db.add(EvidenceClaimDependency(
            id="dependency-owner-to-foreign-edge", person_id=owner.id,
            claim_id="dependency-owner-claim",
            depends_on_claim_id="dependency-foreign-claim",
            dependency_type="derived_from", rationale="Invalid foreign source must not block owner claim.",
            created_by_caregiver_id=owner_caregiver.id,
        ))
        db.commit()

        result = build_information_integrity_overview(db, owner.id)
        assert result["dependencies"]["invalid_or_cross_person_edges"] == 2
        assert result["dependencies"]["dependent_claims_potentially_requiring_reassessment"] == 0
        assert "dependency-foreign-claim" not in str(result)
    finally:
        db.close()



def test_integrity_routes_derive_person_scope_from_authenticated_session():
    routes = {route.path for route in app.routes}
    assert "/api/v1/care-continuity/information-integrity/overview" in routes
    assert "/api/v1/care-continuity/information-integrity/history" in routes
    assert "person_id" not in inspect.signature(get_information_integrity_overview).parameters
    assert "person_id" not in inspect.signature(get_information_integrity_history_as_of).parameters


def test_integrity_reference_aggregation_is_source_family_scoped_and_reports_missing_links():
    db = _session()
    try:
        person = Person(id="integrity-reference-person", name="Reference owner")
        caregiver = Caregiver(
            id="integrity-reference-caregiver", name="Reporter",
            relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        evidence = Evidence(
            id="integrity-reference-evidence", person_id=person.id,
            type="text", source_text="Caregiver reported a possible change.",
            uploaded_by_caregiver_id=caregiver.id,
        )
        db.add(evidence)
        db.flush()
        db.add_all([
            CareAssertion(
                id="integrity-reference-assertion", person_id=person.id,
                subject_type="person", subject_id=person.id, field="change",
                asserted_value="possible change", source_label="Caregiver report",
                source_text="Caregiver reported a possible change.",
                evidence_ids=[evidence.id], assertion_status="reported",
                epistemic_state="reported", created_by_caregiver_id=caregiver.id,
            ),
            Contradiction(
                id="integrity-reference-conflict", person_id=person.id,
                subject_type="person", subject_id=person.id, field="change",
                description="Conflicting reports need review.",
                evidence_ids=["missing-conflict-evidence"],
                resolution_status="unresolved",
            ),
            InformationGap(
                id="integrity-reference-gap", person_id=person.id,
                subject_type="person", subject_id=person.id, field="event_time",
                description="The event time is unknown.",
                epistemic_state=EpistemicState.UNKNOWN,
                gap_reason=GapReason.NOT_DOCUMENTED,
                priority=Priority.INFORMATIONAL,
                lifecycle_status=GapLifecycleStatus.OPEN,
                evidence_ids=["missing-gap-evidence"],
            ),
        ])
        db.commit()

        result = build_information_integrity_overview(db, person.id)
        integrity = result["evidence_reference_integrity"]
        assert integrity["references_by_source_family"]["assertions"] == 1
        assert integrity["references_by_source_family"]["conflicts"] == 1
        assert integrity["references_by_source_family"]["information_gaps"] == 1
        assert integrity["unresolvable_references_by_source_family"]["assertions"] == 0
        assert integrity["unresolvable_references_by_source_family"]["conflicts"] == 1
        assert integrity["unresolvable_references_by_source_family"]["information_gaps"] == 1
        assert integrity["unresolvable_reference_total_across_families"] == 2
        assert result["trust_score"] is None
        assert result["status"] == "attention_required"
    finally:
        db.close()


def test_integrity_dependency_monitor_propagates_temporal_staleness_transitively_and_respects_alternative_support():
    from datetime import datetime, timedelta, timezone

    db = _session()
    try:
        person = Person(id="integrity-transitive-person", name="Transitive owner")
        caregiver = Caregiver(
            id="integrity-transitive-caregiver", name="Reviewer",
            relationship="Family", person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()

        base = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
        claim_specs = [
            ("transitive-root", "root", base),
            ("transitive-middle", "derived from root", base + timedelta(hours=1)),
            ("transitive-downstream", "derived from middle", base + timedelta(hours=3)),
            ("support-source-stale", "stale support", base),
            ("support-source-current", "current support", base + timedelta(hours=2)),
            ("support-dependent-one-current", "one current support remains", base + timedelta(hours=3)),
            ("support-source-stale-two", "second stale support", base),
            ("support-dependent-all-stale", "all support sources stale", base + timedelta(hours=3)),
        ]
        claims = [
            CareAssertion(
                id=claim_id, person_id=person.id,
                subject_type="person", subject_id=person.id, field=claim_id,
                asserted_value=value, source_label="Caregiver report",
                assertion_status="accepted", epistemic_state="reported",
                created_by_caregiver_id=caregiver.id, recorded_at=recorded_at,
            )
            for claim_id, value, recorded_at in claim_specs
        ]
        db.add_all(claims)
        db.flush()

        # The middle claim was reviewed after its original source, but the root
        # changed again later. The downstream claim is newer than the middle
        # claim's own last revision, so direct-edge-only logic would miss it.
        revisions = [
            CareStateRevision(
                id="transitive-middle-revision", person_id=person.id,
                target_type="care_assertions", target_id="transitive-middle",
                revision_number=2, change_kind="updated",
                before_state='{"asserted_value":"old derived value"}',
                after_state='{"asserted_value":"reviewed derived value"}',
                changed_at=base + timedelta(hours=2),
            ),
            CareStateRevision(
                id="transitive-root-revision", person_id=person.id,
                target_type="care_assertions", target_id="transitive-root",
                revision_number=2, change_kind="updated",
                before_state='{"asserted_value":"old root"}',
                after_state='{"asserted_value":"corrected root"}',
                changed_at=base + timedelta(hours=4),
            ),
            CareStateRevision(
                id="support-stale-revision", person_id=person.id,
                target_type="care_assertions", target_id="support-source-stale",
                revision_number=2, change_kind="updated",
                before_state='{"asserted_value":"old support"}',
                after_state='{"asserted_value":"corrected support"}',
                changed_at=base + timedelta(hours=4),
            ),
            CareStateRevision(
                id="support-stale-two-revision", person_id=person.id,
                target_type="care_assertions", target_id="support-source-stale-two",
                revision_number=2, change_kind="updated",
                before_state='{"asserted_value":"old support"}',
                after_state='{"asserted_value":"corrected support"}',
                changed_at=base + timedelta(hours=4),
            ),
        ]
        db.add_all(revisions)
        db.add_all([
            EvidenceClaimDependency(
                id="transitive-middle-root-edge", person_id=person.id,
                claim_id="transitive-middle", depends_on_claim_id="transitive-root",
                dependency_type="derived_from", rationale="Middle depends on root.",
                created_by_caregiver_id=caregiver.id,
            ),
            EvidenceClaimDependency(
                id="transitive-downstream-middle-edge", person_id=person.id,
                claim_id="transitive-downstream", depends_on_claim_id="transitive-middle",
                dependency_type="derived_from", rationale="Downstream depends on middle.",
                created_by_caregiver_id=caregiver.id,
            ),
            EvidenceClaimDependency(
                id="support-dependent-one-stale-edge", person_id=person.id,
                claim_id="support-dependent-one-current",
                depends_on_claim_id="support-source-stale",
                dependency_type="supports", rationale="One of two alternative supports.",
                created_by_caregiver_id=caregiver.id,
            ),
            EvidenceClaimDependency(
                id="support-dependent-one-current-edge", person_id=person.id,
                claim_id="support-dependent-one-current",
                depends_on_claim_id="support-source-current",
                dependency_type="supports", rationale="Independent current alternative support.",
                created_by_caregiver_id=caregiver.id,
            ),
            EvidenceClaimDependency(
                id="support-dependent-all-stale-edge-a", person_id=person.id,
                claim_id="support-dependent-all-stale",
                depends_on_claim_id="support-source-stale",
                dependency_type="supports", rationale="First alternative support.",
                created_by_caregiver_id=caregiver.id,
            ),
            EvidenceClaimDependency(
                id="support-dependent-all-stale-edge-b", person_id=person.id,
                claim_id="support-dependent-all-stale",
                depends_on_claim_id="support-source-stale-two",
                dependency_type="supports", rationale="Second alternative support.",
                created_by_caregiver_id=caregiver.id,
            ),
        ])
        db.commit()

        result = build_information_integrity_overview(db, person.id)
        stale = set(result["dependencies"]["potentially_stale_dependent_claim_ids"])
        assert "transitive-middle" in stale
        assert "transitive-downstream" in stale
        assert "support-dependent-all-stale" in stale
        assert "support-dependent-one-current" not in stale
        assert result["dependencies"]["dependent_claims_potentially_requiring_reassessment"] == 3
    finally:
        db.close()


def test_integrity_overview_validates_care_event_and_source_relationship_evidence_ownership():
    db = _session()
    try:
        owner = Person(id="integrity-lineage-owner", name="Owner")
        foreign = Person(id="integrity-lineage-foreign", name="Foreign")
        owner_caregiver = Caregiver(
            id="integrity-lineage-owner-caregiver", name="Owner caregiver",
            relationship="Family", person_id=owner.id,
        )
        foreign_caregiver = Caregiver(
            id="integrity-lineage-foreign-caregiver", name="Foreign caregiver",
            relationship="Family", person_id=foreign.id,
        )
        db.add_all([owner, foreign, owner_caregiver, foreign_caregiver])
        db.flush()
        owner_evidence = Evidence(
            id="integrity-lineage-owner-evidence", person_id=owner.id,
            type="text", source_text="Owner evidence.",
            uploaded_by_caregiver_id=owner_caregiver.id,
        )
        foreign_evidence = Evidence(
            id="integrity-lineage-foreign-evidence", person_id=foreign.id,
            type="text", source_text="Private foreign evidence.",
            uploaded_by_caregiver_id=foreign_caregiver.id,
        )
        db.add_all([owner_evidence, foreign_evidence])
        db.flush()
        foreign_event = CareEvent(
            id="integrity-lineage-foreign-event", person_id=foreign.id,
            event_type="daily_observation", title="Foreign private event",
            created_by_caregiver_id=foreign_caregiver.id,
            evidence_ids=[foreign_evidence.id],
        )
        owner_event = CareEvent(
            id="integrity-lineage-owner-event", person_id=owner.id,
            event_type="daily_observation", title="Owner event with invalid evidence link",
            created_by_caregiver_id=owner_caregiver.id,
            evidence_ids=[foreign_evidence.id],
        )
        db.add_all([foreign_event, owner_event])
        db.flush()
        db.add_all([
            CareAssertion(
                id="integrity-lineage-owner-assertion", person_id=owner.id,
                subject_type="person", subject_id=owner.id, field="event",
                asserted_value="reported event", source_label="Caregiver report",
                source_text="A report references another record's event.",
                source_event_id=foreign_event.id, evidence_ids=[owner_evidence.id],
                assertion_status="reported", epistemic_state="reported",
                created_by_caregiver_id=owner_caregiver.id,
            ),
            EvidenceSourceRelationship(
                id="integrity-lineage-cross-person-relationship", person_id=owner.id,
                source_evidence_id=owner_evidence.id,
                related_evidence_id=foreign_evidence.id,
                relationship_type="copied_from",
                source_independence_status="dependent",
                rationale="Invalid cross-person source relationship fixture.",
                reviewed_by_caregiver_id=owner_caregiver.id,
            ),
        ])
        db.commit()

        result = build_information_integrity_overview(db, owner.id)
        integrity = result["evidence_reference_integrity"]
        assert integrity["unresolvable_references_by_source_family"]["care_event_evidence"] == 1
        assert integrity["unresolvable_references_by_source_family"]["source_relationships"] == 1
        assert integrity["assertion_source_event_references"] == 1
        assert integrity["unresolvable_assertion_source_event_references"] == 1
        assert "integrity-lineage-foreign-evidence" not in str(result)
        assert "integrity-lineage-foreign-event" not in str(result)
    finally:
        db.close()
