"""PostgreSQL integration for full-history functional ability composition in PUE."""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.models.care import CareEvent, Caregiver, Correction, Evidence, Person
from app.models.care_continuity import CareAssertion, CareDependencyReassessment, EvidenceObservation, EvidenceSourceRelationship
from app.models.change import Baseline
from app.models.observation_coverage import ObservationCoverage
from app.core.change_enums import BaselineConfidence, BaselineType
from app.services.functional_independence import build_functional_independence_intelligence
from app.services.assertion_currentness import load_current_assertion_ids
from app.services.functional_independence_retrieval import (
    load_functional_independence_observations,
    load_functional_independence_observations_with_coverage,
    load_functional_independence_baselines,
)
from app.services.lcr_context import build_lcr_context


def _postgres_url() -> str:
    value = (os.environ.get("TEST_POSTGRES_URL") or os.environ.get("DATABASE_URL") or "").strip()
    if value.startswith("postgresql+psycopg://"):
        value = value.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    if not value.startswith(("postgresql://", "postgresql+psycopg2://")):
        pytest.skip("Functional Person Understanding integration requires PostgreSQL")
    if make_url(value).host not in {"localhost", "127.0.0.1", "::1"}:
        pytest.skip("PostgreSQL integration tests are restricted to disposable local databases")
    return value



def test_postgres_pending_source_lineage_review_blocks_assertions_and_functional_observations():
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    evidence_a_id = f"lineage-evidence-a-{suffix}"
    evidence_b_id = f"lineage-evidence-b-{suffix}"
    relationship_id = f"lineage-relationship-{suffix}"
    assertion_id = f"lineage-assertion-{suffix}"
    observation_id = f"lineage-observation-{suffix}"
    correction_id = f"lineage-correction-{suffix}"
    now = datetime.now(timezone.utc).replace(microsecond=0)

    try:
        with SessionLocal() as db:
            db.add(Person(id=person_id, name="Lineage review recipient"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Lineage review caregiver",
                relationship="family", person_id=person_id,
            ))
            db.flush()
            db.add_all([
                Evidence(
                    id=evidence_a_id, person_id=person_id, type="text",
                    source_text="Accepted caregiver-reviewed mobility statement.",
                    uploaded_by_caregiver_id=caregiver_id,
                    evidence_status="active", source_type="caregiver_report",
                ),
                Evidence(
                    id=evidence_b_id, person_id=person_id, type="text",
                    source_text="Forwarded copy of the same underlying statement.",
                    uploaded_by_caregiver_id=caregiver_id,
                    evidence_status="active", source_type="caregiver_report",
                ),
            ])
            db.flush()
            db.add(Correction(
                id=correction_id, person_id=person_id,
                target_type="evidence", target_id=evidence_a_id,
                original_text="Accepted caregiver-reviewed mobility statement.",
                corrected_text="The source relationship is being reviewed.",
                reason="A source detail was corrected.",
                caregiver_id=caregiver_id,
                idempotency_key=f"lineage-review-{suffix}",
                request_sha256=("b" * 64),
                processing_status="completed",
            ))
            db.add(EvidenceSourceRelationship(
                id=relationship_id, person_id=person_id,
                source_evidence_id=evidence_a_id,
                related_evidence_id=evidence_b_id,
                relationship_type="same_origin",
                scope_type="evidence_pair",
                scope_id="",
                source_independence_status="not_independent",
                origin_group_key=f"origin-{suffix}",
                rationale="Both uploads derive from one source.",
                reviewed_by_caregiver_id=caregiver_id,
            ))
            db.add(CareAssertion(
                id=assertion_id, person_id=person_id,
                subject_type="person", subject_id=person_id,
                field="observation", assertion_kind="document_reviewed_observation",
                asserted_value="Mobility assistance was reported.",
                evidence_ids=[evidence_a_id],
                source_label="Caregiver-reviewed source",
                assertion_status="accepted", epistemic_state="reported",
                created_by_caregiver_id=caregiver_id,
            ))
            db.add(EvidenceObservation(
                id=observation_id, person_id=person_id, evidence_id=evidence_a_id,
                observation_kind="caregiver_report", epistemic_status="reported",
                subject_label="Person", attribute="mobility.assistance_level",
                value_text="Walks independently", normalized_value="independent",
                occurred_at=now, occurred_at_precision="exact",
                observer_label="Family caregiver", observer_caregiver_id=caregiver_id,
                source_passage="Caregiver recorded an observed mobility baseline.",
                source_span_start=0, source_span_end=49,
                extraction_method="structured_daily_capture",
                extraction_version="lineage-review-test.v1",
                created_by_caregiver_id=caregiver_id,
            ))
            db.flush()
            db.add(CareDependencyReassessment(
                person_id=person_id, correction_id=correction_id,
                changed_record_type="evidence", changed_record_id=evidence_a_id,
                dependent_type="evidence_source_relationship",
                dependent_id=relationship_id,
                consumer_kind="evidence_lineage",
                dependency_path=[{"record_type": "evidence", "record_id": evidence_a_id}],
                prerequisite_revision_vector=[],
                outcome_status="review_required",
                reason_code="source_lineage_prerequisite_corrected",
                created_by_caregiver_id=caregiver_id,
            ))
            db.flush()

            eligible_ids, currentness_complete = load_current_assertion_ids(db, person_id)
            functional_rows, history_truncated, functional_currentness_complete = (
                load_functional_independence_observations_with_coverage(db, person_id)
            )

            assert currentness_complete is True
            assert assertion_id not in eligible_ids
            assert history_truncated is False
            assert functional_currentness_complete is False
            assert observation_id not in {row["id"] for row in functional_rows}
    finally:
        engine.dispose()


def test_person_understanding_uses_full_scoped_functional_history_not_recent_lcr_slice():
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    foreign_person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).replace(microsecond=0)
    passage = "Caregiver recorded the person's dressing assistance."

    try:
        with SessionLocal() as db:
            person = Person(id=person_id, name="PUE functional recipient")
            foreign_person = Person(id=foreign_person_id, name="Foreign recipient")
            caregiver = Caregiver(
                id=caregiver_id,
                name="PUE functional caregiver",
                relationship="family",
                person_id=person_id,
            )
            foreign_caregiver_id = str(uuid.uuid4())
            foreign_caregiver = Caregiver(
                id=foreign_caregiver_id,
                name="Foreign functional caregiver",
                relationship="family",
                person_id=foreign_person_id,
            )
            db.add_all([person, foreign_person, caregiver, foreign_caregiver])
            db.flush()

            original_evidence = Evidence(
                id=f"pue-ev-orig-{suffix}",
                person_id=person_id,
                type="note",
                source_text=passage,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="active",
            )
            corrected_evidence = Evidence(
                id=f"pue-ev-corr-{suffix}",
                person_id=person_id,
                type="note",
                source_text=passage,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="active",
            )
            later_evidence = Evidence(
                id=f"pue-ev-later-{suffix}",
                person_id=person_id,
                type="note",
                source_text=passage,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="active",
            )
            middle_evidence = Evidence(
                id=f"pue-ev-mid-{suffix}",
                person_id=person_id,
                type="note",
                source_text=passage,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="active",
            )
            retired_evidence = Evidence(
                id=f"pue-ev-ret-{suffix}",
                person_id=person_id,
                type="note",
                source_text=passage,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="withdrawn",
            )
            foreign_evidence = Evidence(
                id=f"pue-ev-for-{suffix}",
                person_id=foreign_person_id,
                type="note",
                source_text=passage,
                uploaded_by_caregiver_id=foreign_caregiver_id,
                reported_by_caregiver_id=foreign_caregiver_id,
                evidence_status="active",
            )
            db.add_all([original_evidence, corrected_evidence, middle_evidence, later_evidence, retired_evidence, foreign_evidence])
            db.flush()

            original = EvidenceObservation(
                id=f"pue-obs-orig-{suffix}",
                person_id=person_id,
                evidence_id=original_evidence.id,
                observation_kind="caregiver_report",
                epistemic_status="reported",
                subject_label="Person",
                attribute="dressing.assistance_level",
                normalized_value="independent",
                context={},
                occurred_at=now - timedelta(days=60),
                occurred_at_precision="exact",
                observer_label="Family caregiver",
                observer_caregiver_id=caregiver_id,
                source_passage=passage,
                source_span_start=0,
                source_span_end=len(passage),
                extraction_method="structured_daily_capture",
                extraction_version="pue-functional-test-v1",
                created_by_caregiver_id=caregiver_id,
            )
            corrected = EvidenceObservation(
                id=f"pue-obs-corr-{suffix}",
                person_id=person_id,
                evidence_id=corrected_evidence.id,
                supersedes_observation_id=original.id,
                observation_kind="caregiver_report",
                epistemic_status="reported",
                subject_label="Person",
                attribute="dressing.assistance_level",
                normalized_value="independent with difficulty",
                context={},
                occurred_at=now - timedelta(days=60),
                occurred_at_precision="exact",
                observer_label="Family caregiver",
                observer_caregiver_id=caregiver_id,
                source_passage=passage,
                source_span_start=0,
                source_span_end=len(passage),
                extraction_method="structured_daily_capture",
                extraction_version="pue-functional-test-v1",
                created_by_caregiver_id=caregiver_id,
            )
            later = EvidenceObservation(
                id=f"pue-obs-later-{suffix}",
                person_id=person_id,
                evidence_id=later_evidence.id,
                observation_kind="caregiver_report",
                epistemic_status="reported",
                subject_label="Person",
                attribute="dressing.assistance_level",
                normalized_value="partial physical assistance",
                context={},
                occurred_at=now - timedelta(days=5),
                occurred_at_precision="exact",
                observer_label="Family caregiver",
                observer_caregiver_id=caregiver_id,
                source_passage=passage,
                source_span_start=0,
                source_span_end=len(passage),
                extraction_method="structured_daily_capture",
                extraction_version="pue-functional-test-v1",
                created_by_caregiver_id=caregiver_id,
            )
            middle = EvidenceObservation(
                id=f"pue-obs-mid-{suffix}",
                person_id=person_id,
                evidence_id=middle_evidence.id,
                observation_kind="caregiver_report",
                epistemic_status="reported",
                subject_label="Person",
                attribute="dressing.assistance_level",
                normalized_value="verbal prompting",
                context={},
                occurred_at=now - timedelta(days=30),
                occurred_at_precision="exact",
                observer_label="Family caregiver",
                observer_caregiver_id=caregiver_id,
                source_passage=passage,
                source_span_start=0,
                source_span_end=len(passage),
                extraction_method="structured_daily_capture",
                extraction_version="pue-functional-test-v1",
                created_by_caregiver_id=caregiver_id,
            )
            retired = EvidenceObservation(
                id=f"pue-obs-ret-{suffix}",
                person_id=person_id,
                evidence_id=retired_evidence.id,
                observation_kind="caregiver_report",
                epistemic_status="reported",
                subject_label="Person",
                attribute="dressing.assistance_level",
                normalized_value="fully dependent",
                context={},
                occurred_at=now - timedelta(days=1),
                occurred_at_precision="exact",
                observer_label="Family caregiver",
                observer_caregiver_id=caregiver_id,
                source_passage=passage,
                source_span_start=0,
                source_span_end=len(passage),
                extraction_method="structured_daily_capture",
                extraction_version="pue-functional-test-v1",
                created_by_caregiver_id=caregiver_id,
            )
            foreign = EvidenceObservation(
                id=f"pue-obs-for-{suffix}",
                person_id=foreign_person_id,
                evidence_id=foreign_evidence.id,
                observation_kind="caregiver_report",
                epistemic_status="reported",
                subject_label="Person",
                attribute="dressing.assistance_level",
                normalized_value="fully dependent",
                context={},
                occurred_at=now - timedelta(days=1),
                occurred_at_precision="exact",
                observer_label="Other caregiver",
                observer_caregiver_id=foreign_caregiver_id,
                source_passage=passage,
                source_span_start=0,
                source_span_end=len(passage),
                extraction_method="structured_daily_capture",
                extraction_version="pue-functional-test-v1",
                created_by_caregiver_id=foreign_caregiver_id,
            )
            # Capture the first source state, then apply a correction and
            # later observations in the same PostgreSQL transaction. The PUE
            # dependency fingerprint must change when the accepted source
            # projection changes; superseded evidence must disappear.
            db.add(original)
            db.flush()
            context_before_correction = build_lcr_context(
                db,
                person_id,
                caregiver_id=caregiver_id,
                limit_per_source=1,
            )
            before_correction_fingerprint = context_before_correction["person_understanding"]["dependency_manifest"]["dependency_snapshot_sha256"]

            db.add_all([corrected, middle, later, retired, foreign])
            db.flush()
            context = build_lcr_context(
                db,
                person_id,
                caregiver_id=caregiver_id,
                limit_per_source=1,
            )
            after_correction_fingerprint = context["person_understanding"]["dependency_manifest"]["dependency_snapshot_sha256"]
            assert after_correction_fingerprint != before_correction_fingerprint
            functional = context["functional_independence"]
            pue_functional = context["person_understanding"]["functional_ability_intelligence"]
            profile = next(
                item for item in functional["profiles"] if item["activity"] == "dressing"
            )

            # The ordinary LCR source slice is deliberately one row. The PUE
            # functional projection must independently load the bounded full
            # history, remove superseded observations and retain person scope.
            assert len(context["sources"]["evidence_observations"]["items"]) <= 1
            assert profile["observation_count"] == 3
            assert profile["baseline"]["level"] == "independent_with_difficulty"
            assert profile["current"]["assistance_required"] == "partial_physical_assistance"
            assert profile["change"] == "increased_assistance"
            assert original_evidence.id not in profile["evidence_ids"]
            assert retired_evidence.id not in profile["evidence_ids"]
            assert foreign_evidence.id not in profile["evidence_ids"]
            from app.services.functional_independence_retrieval import load_functional_independence_observations
            sampled, sample_truncated = load_functional_independence_observations(
                db, person_id, limit=2
            )
            assert sample_truncated is True
            assert {row["id"] for row in sampled} == {corrected.id, later.id}
            assert context["person_understanding"]["dimensions"]["daily_function_independence"]["status"] == "available"
            assert context["person_understanding"]["dimensions"]["daily_function_independence"]["functional_profile_count"] == 1
            assert pue_functional["profiles"][0]["activity"] == "dressing"
            assert pue_functional["profiles"][0]["baseline"]["provisional"] is True
            assert pue_functional["overall_interpretation"]["unobserved_activities_are_unknown"] is True
            assert pue_functional["overall_interpretation"]["causation_assessed"] is False

            # A later source withdrawal must invalidate the derived dependency
            # fingerprint and remove the withdrawn observation from PUE.
            later_evidence.evidence_status = "withdrawn"
            db.flush()
            after_withdrawal = build_lcr_context(
                db,
                person_id,
                caregiver_id=caregiver_id,
                limit_per_source=1,
            )
            assert after_withdrawal["person_understanding"]["dependency_manifest"]["dependency_snapshot_sha256"] != after_correction_fingerprint
            withdrawn_profile = next(
                item for item in after_withdrawal["functional_independence"]["profiles"]
                if item["activity"] == "dressing"
            )
            assert later_evidence.id not in withdrawn_profile["evidence_ids"]

            # A late-arriving report with an older event time still changes the
            # retrieved historical understanding and its dependency vector.
            late_evidence = Evidence(
                id=f"pue-ev-late-{suffix}",
                person_id=person_id,
                type="note",
                source_text=passage,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="active",
            )
            db.add(late_evidence)
            db.flush()
            late_observation = EvidenceObservation(
                id=f"pue-obs-late-{suffix}",
                person_id=person_id,
                evidence_id=late_evidence.id,
                observation_kind="caregiver_report",
                epistemic_status="reported",
                subject_label="Person",
                attribute="dressing.assistance_level",
                normalized_value="verbal prompting",
                context={},
                occurred_at=now - timedelta(days=45),
                occurred_at_precision="exact",
                observer_label="Family caregiver",
                observer_caregiver_id=caregiver_id,
                source_passage=passage,
                source_span_start=0,
                source_span_end=len(passage),
                extraction_method="structured_daily_capture",
                extraction_version="pue-functional-test-v1",
                created_by_caregiver_id=caregiver_id,
            )
            db.add(late_observation)
            db.flush()
            after_late_arrival = build_lcr_context(
                db,
                person_id,
                caregiver_id=caregiver_id,
                limit_per_source=1,
            )
            assert after_late_arrival["person_understanding"]["dependency_manifest"]["dependency_snapshot_sha256"] != after_withdrawal["person_understanding"]["dependency_manifest"]["dependency_snapshot_sha256"]
            late_profile = next(
                item for item in after_late_arrival["functional_independence"]["profiles"]
                if item["activity"] == "dressing"
            )
            assert late_evidence.id in late_profile["evidence_ids"]
            db.rollback()
    finally:
        engine.dispose()



def test_document_reviewed_functional_evidence_requires_source_date_and_preserves_attribution(create_cuaf_authorized_assertion):
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    quote = "The patient needs assistance with bathing on 2026-11-30."

    try:
        with SessionLocal() as db:
            person = Person(id=person_id, name="Document functional recipient")
            caregiver = Caregiver(
                id=caregiver_id,
                name="Document reviewer",
                relationship="family",
                person_id=person_id,
            )
            db.add_all([person, caregiver])
            db.flush()

            dated_evidence = Evidence(
                id=f"func-doc-dated-{suffix}",
                person_id=person_id,
                type="document",
                source_text=quote,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="active",
            )
            undated_evidence = Evidence(
                id=f"func-doc-undated-{suffix}",
                person_id=person_id,
                type="document",
                source_text="The patient needs help dressing.",
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="active",
            )
            db.add_all([dated_evidence, undated_evidence])
            db.flush()

            create_cuaf_authorized_assertion(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                field="observation",
                assertion_kind="time_bound_observation",
                asserted_value="The patient needs assistance with bathing.",
                source_label="Occupational therapy assessment",
                source_text=quote,
                source_context={
                    "kind": "caregiver_reviewed_document_candidate",
                    "authority": "caregiver_reviewed_report_not_independently_verified",
                    "review_status": "accepted_by_caregiver",
                    "document_candidate": {
                        "field_type": "observation",
                        "event_date": "2026-11-30",
                        "event_date_precision": "day",
                        "source_attribution": "professional_observed",
                        "page_number": 2,
                        "statement_kind": "functional_assessment",
                    },
                },
                evidence_ids=[dated_evidence.id],
                assertion_status="accepted",
                epistemic_state="reported",
                observed_at=datetime(2026, 11, 30, tzinfo=timezone.utc),
                prevalidated_scope=True,
            )
            create_cuaf_authorized_assertion(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                field="observation",
                assertion_kind="document_reviewed_observation",
                asserted_value="The patient needs help dressing.",
                source_label="Occupational therapy assessment",
                source_text="The patient needs help dressing.",
                source_context={
                    "kind": "caregiver_reviewed_document_candidate",
                    "authority": "caregiver_reviewed_report_not_independently_verified",
                    "review_status": "accepted_by_caregiver",
                    "document_candidate": {
                        "field_type": "observation",
                        "source_attribution": "professional_observed",
                        "page_number": 3,
                    },
                },
                evidence_ids=[undated_evidence.id],
                assertion_status="accepted",
                epistemic_state="reported",
                observed_at=None,
                prevalidated_scope=True,
            )
            create_cuaf_authorized_assertion(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                field="observation",
                assertion_kind="document_reviewed_observation",
                asserted_value="The patient is fully dependent for eating.",
                source_label="Pending document",
                source_text="The patient is fully dependent for eating.",
                source_context={
                    "kind": "caregiver_reviewed_document_candidate",
                    "review_status": "pending_review",
                    "document_candidate": {"field_type": "observation"},
                },
                evidence_ids=[dated_evidence.id],
                assertion_status="reported",
                epistemic_state="reported",
                observed_at=now,
                prevalidated_scope=True,
            )
            rows, truncated = load_functional_independence_observations(db, person_id)
            intelligence = build_functional_independence_intelligence(
                rows, person_id=person_id, as_of=now, truncated=truncated,
            )
            assert len(rows) == 2
            assert {row["source_kind"] for row in rows} == {"caregiver_reviewed_document"}
            assert all(row["observer_caregiver_id"] is None for row in rows)
            profile = next(item for item in intelligence["profiles"] if item["activity"] == "bathing")
            assert profile["current"]["assistance_required"] == "assistance_unspecified"
            assert profile["current"]["observed_at"].startswith("2026-11-30")
            assert profile["reporters"] == ["A healthcare professional observed"]
            assert profile["context_observed"][0]["document_page_number"] == "2"
            assert "dressing" not in {item["activity"] for item in intelligence["profiles"]}
            db.rollback()
    finally:
        engine.dispose()



def test_qwen_daily_suggestions_are_excluded_until_caregiver_accepts_them(create_cuaf_authorized_assertion):
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).replace(microsecond=0)
    try:
        with SessionLocal() as db:
            person = Person(id=person_id, name="Review-gated functional recipient")
            caregiver = Caregiver(
                id=caregiver_id,
                name="Reviewing caregiver",
                relationship="family",
                person_id=person_id,
            )
            db.add_all([person, caregiver])
            db.flush()

            direct_evidence = Evidence(
                id=f"func-review-direct-ev-{suffix}",
                person_id=person_id,
                type="note",
                source_text="Mum dressed independently this morning.",
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="active",
            )
            reviewed_evidence = Evidence(
                id=f"func-review-reviewed-ev-{suffix}",
                person_id=person_id,
                type="note",
                source_text="I had to help her bathe this morning.",
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="active",
            )
            db.add_all([direct_evidence, reviewed_evidence])
            db.flush()

            direct = EvidenceObservation(
                id=f"func-review-direct-obs-{suffix}",
                person_id=person_id,
                evidence_id=direct_evidence.id,
                observation_kind="caregiver_report",
                epistemic_status="reported",
                subject_label="Mum",
                attribute="dressing.assistance_level",
                normalized_value="independent",
                context={"assistance_required": "independent"},
                occurred_at=now - timedelta(days=2),
                occurred_at_precision="exact",
                observer_label="Family caregiver",
                observer_caregiver_id=caregiver_id,
                source_passage="Mum dressed independently this morning.",
                source_span_start=0,
                source_span_end=len("Mum dressed independently this morning."),
                extraction_method="structured_daily_capture",
                extraction_version="functional-review-test-v1",
                created_by_caregiver_id=caregiver_id,
            )
            pending_qwen = EvidenceObservation(
                id=f"func-review-qwen-obs-{suffix}",
                person_id=person_id,
                evidence_id=reviewed_evidence.id,
                observation_kind="caregiver_report",
                epistemic_status="reported",
                subject_label="Mum",
                attribute="bathing.assistance_level",
                normalized_value="substantial_assistance",
                context={"assistance_required": "substantial_assistance"},
                occurred_at=now - timedelta(days=1),
                occurred_at_precision="exact",
                observer_label="Caregiver",
                observer_caregiver_id=caregiver_id,
                source_passage="I had to help her bathe this morning.",
                source_span_start=0,
                source_span_end=len("I had to help her bathe this morning."),
                extraction_method="qwen_source_grounded",
                extraction_version="daily-capture-source-span-v1",
                created_by_caregiver_id=caregiver_id,
            )
            event = CareEvent(
                id=f"functional-review-event-{suffix}",
                person_id=person_id,
                event_type="daily_care_entry",
                status="recorded",
                occurred_at=now - timedelta(days=1),
                occurred_at_precision="exact",
                title="Daily care entry",
                description="I had to help her bathe this morning.",
                evidence_ids=[reviewed_evidence.id],
                created_by_caregiver_id=caregiver_id,
            )
            db.add_all([direct, pending_qwen, event])
            db.flush()
            accepted = create_cuaf_authorized_assertion(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                field="Bathing",
                assertion_kind="time_bound_observation",
                asserted_value="Mum: I had to help her bathe this morning.",
                source_event_id=event.id,
                source_label="Caregiver-reported Daily Care observation; explicitly reviewed",
                source_text="I had to help her bathe this morning.",
                evidence_ids=[reviewed_evidence.id],
                assertion_status="caregiver_reviewed",
                epistemic_state="reported",
                observed_at=event.occurred_at,
                prevalidated_scope=True,
            )
            db.flush()

            rows, truncated = load_functional_independence_observations(db, person_id)
            ids = {row["id"] for row in rows}
            assert direct.id in ids
            assert accepted.id in ids
            assert pending_qwen.id not in ids

            accepted_row = next(row for row in rows if row["id"] == accepted.id)
            assert accepted_row["source_kind"] == "caregiver_reviewed_daily_capture"
            assert accepted_row["occurred_at_precision"] == "exact"
            assert accepted_row["observer_caregiver_id"] == caregiver_id
            assert accepted_row["context"]["caregiver_reviewed"] is True
            assert accepted_row["context"]["accepted_wording_matches_original_source"] is True

            intelligence = build_functional_independence_intelligence(
                rows, person_id=person_id, as_of=now, truncated=truncated,
            )
            bathing = next(item for item in intelligence["profiles"] if item["activity"] == "bathing")
            assert bathing["current"] is None
            assert bathing["latest_help_received"]["label"] == "The note does not say how much help was given"
            assert bathing["change"] == "insufficient_structured_assistance_evidence"
            db.rollback()
    finally:
        engine.dispose()



def test_postgres_same_time_functional_reports_remain_conflicting_after_fresh_session():
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    caregiver_a_id = str(uuid.uuid4())
    caregiver_b_id = str(uuid.uuid4())
    occurred = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    try:
        with SessionLocal() as db:
            person = Person(id=person_id, name="Synthetic functional conflict recipient")
            caregivers = [
                Caregiver(
                    id=caregiver_a_id, name="Synthetic caregiver A",
                    relationship="family", person_id=person_id,
                ),
                Caregiver(
                    id=caregiver_b_id, name="Synthetic caregiver B",
                    relationship="family", person_id=person_id,
                ),
            ]
            db.add_all([person, *caregivers])
            db.flush()
            evidence_rows = [
                Evidence(
                    id=f"func-conf-ev-a-{suffix}",
                    person_id=person_id, type="caregiver_report",
                    source_text="Caregiver A reports verbal prompting for bathing.",
                    uploaded_by_caregiver_id=caregiver_a_id,
                    reported_by_caregiver_id=caregiver_a_id,
                    reported_by_label="Caregiver A", evidence_status="active",
                ),
                Evidence(
                    id=f"func-conf-ev-b-{suffix}",
                    person_id=person_id, type="caregiver_report",
                    source_text="Caregiver B reports substantial assistance for bathing.",
                    uploaded_by_caregiver_id=caregiver_b_id,
                    reported_by_caregiver_id=caregiver_b_id,
                    reported_by_label="Caregiver B", evidence_status="active",
                ),
            ]
            db.add_all(evidence_rows)
            db.flush()
            observations = [
                EvidenceObservation(
                    id=f"func-conf-obs-a-{suffix}",
                    person_id=person_id, evidence_id=evidence_rows[0].id,
                    observation_kind="caregiver_report", epistemic_status="reported",
                    subject_label="Person", attribute="bathing.assistance_level",
                    normalized_value="verbal prompting", context={},
                    occurred_at=occurred, occurred_at_precision="exact",
                    observer_label="Caregiver A", observer_caregiver_id=caregiver_a_id,
                    source_passage="Caregiver A reports verbal prompting for bathing.",
                    source_span_start=0, source_span_end=48,
                    extraction_method="structured_daily_capture",
                    extraction_version="functional-conflict-test-v1",
                    created_by_caregiver_id=caregiver_a_id,
                ),
                EvidenceObservation(
                    id=f"func-conf-obs-b-{suffix}",
                    person_id=person_id, evidence_id=evidence_rows[1].id,
                    observation_kind="caregiver_report", epistemic_status="reported",
                    subject_label="Person", attribute="bathing.assistance_level",
                    normalized_value="substantial assistance", context={},
                    occurred_at=occurred, occurred_at_precision="exact",
                    observer_label="Caregiver B", observer_caregiver_id=caregiver_b_id,
                    source_passage="Caregiver B reports substantial assistance for bathing.",
                    source_span_start=0, source_span_end=56,
                    extraction_method="structured_daily_capture",
                    extraction_version="functional-conflict-test-v1",
                    created_by_caregiver_id=caregiver_b_id,
                ),
            ]
            db.add_all(observations)
            db.commit()

        # A fresh session proves the conflict is reconstructed from PostgreSQL,
        # not retained in request memory or a test-local projection.
        with SessionLocal() as db:
            rows, truncated = load_functional_independence_observations(db, person_id)
            assert truncated is False
            projection = build_functional_independence_intelligence(
                rows, person_id=person_id, as_of=occurred + timedelta(days=1),
            )
            profile = next(item for item in projection["profiles"] if item["activity"] == "bathing")
            assert profile["change"] == "conflicting_reports"
            assert profile["current"] is None
            assert profile["baseline"] is None
            assert set(profile["same_time_disagreements"][0]["evidence_ids"]) == {
                f"func-conf-ev-a-{suffix}",
                f"func-conf-ev-b-{suffix}",
            }
            assert set(profile["reporters"]) == {"Caregiver A", "Caregiver B"}
    finally:
        engine.dispose()



def test_postgres_only_returns_qualified_activity_specific_baselines():
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    evidence_id = f"func-base-ev-{suffix}"
    retired_evidence_id = f"func-base-ret-ev-{suffix}"
    valid_id = f"functional-baseline-valid-{suffix}"
    wrong_scope_id = f"func-base-wrong-{suffix}"
    incomplete_id = f"func-base-inc-{suffix}"
    retired_id = f"functional-baseline-retired-{suffix}"
    try:
        with SessionLocal() as db:
            person = Person(id=person_id, name="Functional baseline recipient")
            caregiver = Caregiver(
                id=caregiver_id, name="Functional baseline caregiver",
                relationship="family", person_id=person_id,
            )
            evidence = Evidence(
                id=evidence_id, person_id=person_id, type="assessment",
                source_text="A reviewed historical functional baseline.",
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="active",
            )
            retired_evidence = Evidence(
                id=retired_evidence_id, person_id=person_id, type="assessment",
                source_text="A withdrawn functional baseline source.",
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="withdrawn",
            )
            db.add_all([person, caregiver, evidence, retired_evidence])
            db.flush()
            common = {
                "person_id": person_id,
                "baseline_type": BaselineType.PERSONAL_HISTORICAL,
                "window_start": now - timedelta(days=60),
                "window_end": now - timedelta(days=30),
                "event_count": 8,
                "state_value": "independent",
                "confidence": BaselineConfidence.HIGH,
                "is_stable": True,
                "observation_density": 0.8,
                "coverage_status": "covered",
                "history_completeness": "complete",
                "analysis_version": "functional-activity-baseline-test-v1",
                "documentation_bias_flag": False,
                "evidence_ids": [evidence_id],
                "is_active": True,
            }
            valid = Baseline(
                id=valid_id, subject_type="functional_activity",
                subject_id="bathing:assistance_required", **common,
            )
            wrong_scope = Baseline(
                id=wrong_scope_id, subject_type="daily_function_independence",
                subject_id="person", **common,
            )
            incomplete = Baseline(
                id=incomplete_id, subject_type="functional_activity",
                subject_id="dressing:assistance_required",
                **{**common, "coverage_status": "partial"},
            )
            retired_source_baseline = Baseline(
                id=retired_id, subject_type="functional_activity",
                subject_id="mobility:assistance_required",
                **{**common, "evidence_ids": [retired_evidence_id]},
            )
            db.add_all([valid, wrong_scope, incomplete, retired_source_baseline])
            db.commit()

        with SessionLocal() as db:
            baselines = load_functional_independence_baselines(
                db, person_id, as_of=now,
            )
            assert len(baselines) == 1
            assert baselines[0]["baseline_id"] == valid_id
            assert baselines[0]["activity"] == "bathing"
            assert baselines[0]["measure"] == "assistance_required"
            assert baselines[0]["level"] == "independent"
            assert baselines[0]["qualification"] == "coverage_qualified_personal_historical_baseline"
    finally:
        engine.dispose()



def test_postgres_derives_functional_baseline_only_with_exact_subject_coverage():
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    historical = [
        datetime(2026, 9, 1, 8, tzinfo=timezone.utc),
        datetime(2026, 9, 1, 9, tzinfo=timezone.utc),
        datetime(2026, 9, 10, 8, tzinfo=timezone.utc),
        datetime(2026, 9, 10, 9, tzinfo=timezone.utc),
        datetime(2026, 9, 20, 8, tzinfo=timezone.utc),
    ]
    current = [
        datetime(2026, 11, 15, 8, tzinfo=timezone.utc),
        datetime(2026, 11, 30, 8, tzinfo=timezone.utc),
    ]
    evidence_ids = [f"functional-derived-evidence-{index}-{suffix}" for index in range(7)]
    observation_ids = [f"functional-derived-observation-{index}-{suffix}" for index in range(7)]
    coverage_id = f"func-der-cov-{suffix}"
    try:
        with SessionLocal() as db:
            person = Person(id=person_id, name="Derived functional baseline recipient")
            caregiver = Caregiver(
                id=caregiver_id, name="Derived functional baseline caregiver",
                relationship="family", person_id=person_id,
            )
            db.add_all([person, caregiver])
            db.flush()
            all_times = historical + current
            all_values = ["independent"] * len(historical) + ["verbal prompting"] * len(current)
            evidence_rows = []
            observation_rows = []
            for index, (occurred, value) in enumerate(zip(all_times, all_values)):
                passage = f"Caregiver reports bathing assistance level: {value}."
                evidence = Evidence(
                    id=evidence_ids[index], person_id=person_id, type="caregiver_report",
                    source_text=passage, uploaded_by_caregiver_id=caregiver_id,
                    reported_by_caregiver_id=caregiver_id, evidence_status="active",
                )
                evidence_rows.append(evidence)
                observation_rows.append(EvidenceObservation(
                    id=observation_ids[index], person_id=person_id,
                    evidence_id=evidence_ids[index],
                    observation_kind="caregiver_report", epistemic_status="reported",
                    subject_label="Person", attribute="bathing.assistance_level",
                    normalized_value=value, context={}, occurred_at=occurred,
                    occurred_at_precision="exact", observer_label="Family caregiver",
                    observer_caregiver_id=caregiver_id, source_passage=passage,
                    source_span_start=0, source_span_end=len(passage),
                    extraction_method="structured_daily_capture",
                    extraction_version="functional-baseline-derivation-test-v1",
                    created_by_caregiver_id=caregiver_id,
                ))
            db.add_all([*evidence_rows, *observation_rows])
            db.commit()

            source_rows, truncated = load_functional_independence_observations(db, person_id)
            assert truncated is False
            # A domain-wide declaration cannot establish coverage for bathing.
            db.add(ObservationCoverage(
                id=f"func-dom-cov-{suffix}",
                person_id=person_id, subject_type="functional_activity",
                subject_id=None,
                window_start=datetime(2026, 8, 31, tzinfo=timezone.utc),
                window_end=datetime(2026, 10, 25, tzinfo=timezone.utc),
                coverage_status="covered", source_evidence_ids=evidence_ids[:5],
                rationale="Caregiver recorded general functional observation coverage.",
                recorded_by_caregiver_id=caregiver_id,
            ))
            db.commit()
            assert load_functional_independence_baselines(
                db, person_id, as_of=now, source_rows=source_rows,
                history_truncated=truncated,
            ) == []

            # Exact activity-and-measure coverage qualifies the stable baseline.
            db.add(ObservationCoverage(
                id=coverage_id, person_id=person_id,
                subject_type="functional_activity",
                subject_id="bathing:assistance_required",
                window_start=datetime(2026, 8, 31, tzinfo=timezone.utc),
                window_end=datetime(2026, 10, 25, tzinfo=timezone.utc),
                coverage_status="covered", source_evidence_ids=evidence_ids[:5],
                rationale="Caregiver confirms bathing was observed throughout this period.",
                recorded_by_caregiver_id=caregiver_id,
            ))
            db.commit()
            baselines = load_functional_independence_baselines(
                db, person_id, as_of=now, source_rows=source_rows,
                history_truncated=truncated,
            )
            assert len(baselines) == 1
            assert load_functional_independence_baselines(
                db, person_id, as_of=now, source_rows=source_rows,
                history_truncated=True,
            ) == []
            baseline = baselines[0]
            assert baseline["baseline_id"] is None
            assert baseline["baseline_source"] == "derived_read_only_from_accepted_lcr_observations"
            assert baseline["provisional"] is True
            assert baseline["documentation_bias_assessed"] is False
            assert baseline["level"] == "independent"
            assert baseline["event_count"] == 5
            assert baseline["distinct_observation_days"] == 3
            assert set(baseline["evidence_ids"]) == set(evidence_ids[:5])

            projection = build_functional_independence_intelligence(
                source_rows, person_id=person_id, as_of=now,
                activity_baselines=baselines,
            )
            profile = next(item for item in projection["profiles"] if item["activity"] == "bathing")
            assert profile["baseline"]["provisional"] is True
            assert profile["baseline"]["qualification"] == "provisional_coverage_qualified_historical_reference"
            assert profile["baseline"]["level"] == "independent"
            assert profile["review_flags"] == []
            assert profile["current"]["assistance_required"] == "verbal_prompting"
            assert profile["change"] == "increased_assistance"

            # The real CIDE evaluator must consume the same derived reference,
            # persist only its advisory decision, and never write accepted LCR facts.
            from app.services.cide_decision_engine import evaluate_cide_for_person
            cide_result = evaluate_cide_for_person(
                db, person_id, now, include_emergency=False,
            )
            assert cide_result["candidate_count"] >= 1
            assert cide_result["decision_ids"]
            assert cide_result["care_record_writes"] == 0
            assert cide_result["automatic_actions_taken"] == []
            decision_rows = db.execute(text(
                "SELECT decision_scope_key, source_snapshot, evidence_ids "
                "FROM care_decisions WHERE person_id = :person_id"
            ), {"person_id": person_id}).mappings().all()
            functional_decisions = [
                row for row in decision_rows
                if str(row["decision_scope_key"] or "").startswith("functional_independence:bathing:")
            ]
            assert functional_decisions
            decision_snapshot = functional_decisions[0]["source_snapshot"]
            assert decision_snapshot["baseline"]["provisional"] is True
            assert decision_snapshot["baseline"]["documentation_bias_assessed"] is False
            assert set(evidence_ids[:5]).issubset(set(decision_snapshot["source_evidence_ids"]))
            assert set(evidence_ids[:5]).issubset(set(functional_decisions[0]["evidence_ids"]))
            assert {
                record["source_id"] for record in decision_snapshot["source_records"]
            } == set(evidence_ids)
            assert decision_snapshot["source_records_status"] == "resolved"

            assert db.query(Baseline).filter(
                Baseline.person_id == person_id,
                Baseline.subject_type == "functional_activity",
            ).count() == 0

            # A later different historical level makes the reference unstable;
            # the same coverage declaration must no longer qualify it.
            unstable_evidence_id = f"func-unstable-ev-{suffix}"
            unstable_passage = "Caregiver reports bathing assistance level: verbal prompting."
            db.add(Evidence(
                id=unstable_evidence_id, person_id=person_id,
                type="caregiver_report", source_text=unstable_passage,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id, evidence_status="active",
            ))
            db.flush()
            db.add(EvidenceObservation(
                id=f"func-unstable-obs-{suffix}",
                person_id=person_id, evidence_id=unstable_evidence_id,
                observation_kind="caregiver_report", epistemic_status="reported",
                subject_label="Person", attribute="bathing.assistance_level",
                normalized_value="verbal prompting", context={},
                occurred_at=datetime(2026, 9, 25, 8, tzinfo=timezone.utc),
                occurred_at_precision="exact", observer_label="Family caregiver",
                observer_caregiver_id=caregiver_id, source_passage=unstable_passage,
                source_span_start=0, source_span_end=len(unstable_passage),
                extraction_method="structured_daily_capture",
                extraction_version="functional-baseline-derivation-test-v1",
                created_by_caregiver_id=caregiver_id,
            ))
            db.commit()
            updated_rows, updated_truncated = load_functional_independence_observations(db, person_id)
            assert updated_truncated is False
            assert load_functional_independence_baselines(
                db, person_id, as_of=now, source_rows=updated_rows,
                history_truncated=updated_truncated,
            ) == []
    finally:
        engine.dispose()


def test_functional_retrieval_reports_currentness_failure_separately_from_history_truncation(monkeypatch):
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    try:
        with SessionLocal() as db:
            db.add(Person(id=person_id, name="Currentness failure fixture"))
            db.flush()
            monkeypatch.setattr(
                "app.services.functional_independence_retrieval.load_current_assertion_ids",
                lambda _db, _person_id: (set(), False),
            )
            rows, history_truncated, currentness_complete = (
                load_functional_independence_observations_with_coverage(
                    db, person_id, limit=20,
                )
            )
            assert rows == []
            assert history_truncated is False
            assert currentness_complete is False

            # Existing callers keep the stricter two-value contract: any
            # unavailable dependency check still makes the overall result
            # incomplete, even though the history row bound was not reached.
            legacy_rows, incomplete = load_functional_independence_observations(
                db, person_id, limit=20,
            )
            assert legacy_rows == []
            assert incomplete is True
    finally:
        engine.dispose()

def test_lcr_retrieval_reports_and_withholds_baselines_pending_correction_review():
    """A filtered derived source must expose why its history is incomplete."""
    from app.core.change_enums import BaselineConfidence, BaselineType
    from app.services.lcr_context import build_lcr_context, format_lcr_context_for_prompt

    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    correction_id = str(uuid.uuid4())
    baseline_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).replace(microsecond=0)

    try:
        with SessionLocal() as db:
            db.add(Person(id=person_id, name="LCR dependency review recipient"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="LCR dependency review caregiver",
                relationship="family", person_id=person_id,
            ))
            db.flush()
            correction = Correction(
                id=correction_id, person_id=person_id,
                target_type="care_event", target_id=f"event-{suffix}",
                original_text="Mobility observation occurred Monday.",
                corrected_text="Mobility observation occurred Sunday.",
                reason="The caregiver checked the original date.",
                caregiver_id=caregiver_id,
                idempotency_key=f"lcr-review-{suffix}",
                request_sha256=("a" * 64),
            )
            baseline = Baseline(
                id=baseline_id, person_id=person_id,
                subject_type="activity", subject_id="mobility",
                baseline_type=BaselineType.PERSONAL_HISTORICAL,
                window_start=now - timedelta(days=30), window_end=now,
                event_count=2, confidence=BaselineConfidence.MODERATE,
                is_stable=False, coverage_status="partial",
                history_completeness="partial", analysis_version="lcr-review-test.v1",
                evidence_ids=[],
            )
            db.add_all([correction, baseline])
            db.flush()
            pending = CareDependencyReassessment(
                person_id=person_id, correction_id=correction_id,
                changed_record_type="care_event", changed_record_id=f"event-{suffix}",
                dependent_type="baseline", dependent_id=baseline_id,
                consumer_kind="person_understanding",
                dependency_path=[{"record_type": "care_event", "record_id": f"event-{suffix}"}],
                prerequisite_revision_vector=[],
                outcome_status="review_required",
                reason_code="prerequisite_corrected",
                created_by_caregiver_id=caregiver_id,
            )
            global_pending = CareDependencyReassessment(
                person_id=person_id, correction_id=correction_id,
                changed_record_type="care_event", changed_record_id=f"event-{suffix}",
                dependent_type="__all_consumers__", dependent_id="*",
                consumer_kind="person_understanding",
                dependency_path=[{"record_type": "care_event", "record_id": f"event-{suffix}"}],
                prerequisite_revision_vector=[],
                outcome_status="review_required",
                reason_code="dependency_graph_incomplete",
                created_by_caregiver_id=caregiver_id,
            )
            db.add_all([pending, global_pending])
            db.commit()

        with SessionLocal() as db:
            context = build_lcr_context(db, person_id, only_sources={"baselines"})
            source = context["sources"]["baselines"]
            assert source["items"] == []
            assert source["dependency_review"] == {
                "status": "review_required",
                "withheld_record_count": 1,
                "person_wide_barrier": True,
                "checked": True,
            }
            prompt = format_lcr_context_for_prompt(context)
            assert "dependency_review=review_required" in prompt
            assert "withheld=1" in prompt

        with SessionLocal() as db:
            db.add(CareDependencyReassessment(
                person_id=person_id, correction_id=correction_id,
                changed_record_type="care_event", changed_record_id=f"event-{suffix}",
                dependent_type="baseline", dependent_id=baseline_id,
                consumer_kind="person_understanding",
                dependency_path=[{"record_type": "care_event", "record_id": f"event-{suffix}"}],
                prerequisite_revision_vector=[],
                outcome_status="reviewed_current",
                supersedes_id=pending.id,
                review_rationale="Caregiver reviewed the baseline against the corrected source.",
                reason_code="caregiver_reviewed_current",
                created_by_caregiver_id=caregiver_id,
            ))
            db.add(CareDependencyReassessment(
                person_id=person_id, correction_id=correction_id,
                changed_record_type="care_event", changed_record_id=f"event-{suffix}",
                dependent_type="__all_consumers__", dependent_id="*",
                consumer_kind="person_understanding",
                dependency_path=[{"record_type": "care_event", "record_id": f"event-{suffix}"}],
                prerequisite_revision_vector=[],
                outcome_status="reviewed_current",
                supersedes_id=global_pending.id,
                review_rationale="The complete dependency graph was reviewed.",
                reason_code="caregiver_reviewed_global_impact",
                created_by_caregiver_id=caregiver_id,
            ))
            db.commit()

        with SessionLocal() as db:
            context = build_lcr_context(db, person_id, only_sources={"baselines"})
            source = context["sources"]["baselines"]
            assert [item["id"] for item in source["items"]] == [baseline_id]
            assert source["dependency_review"]["status"] == "clear"
            assert source["dependency_review"]["withheld_record_count"] == 0
    finally:
        with SessionLocal() as db:
            db.query(CareDependencyReassessment).filter(
                CareDependencyReassessment.person_id == person_id,
            ).delete(synchronize_session=False)
            db.query(Baseline).filter(Baseline.id == baseline_id).delete(synchronize_session=False)
            db.execute(text("SET LOCAL solenos.privacy_erasure = 'on'"))
            db.query(Correction).filter(Correction.id == correction_id).delete(synchronize_session=False)
            db.query(Caregiver).filter(Caregiver.id == caregiver_id).delete(synchronize_session=False)
            db.query(Person).filter(Person.id == person_id).delete(synchronize_session=False)
            db.commit()
        engine.dispose()

