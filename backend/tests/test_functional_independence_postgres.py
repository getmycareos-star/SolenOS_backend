"""PostgreSQL integration for full-history functional ability composition in PUE."""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.care import Caregiver, Evidence, Person
from app.models.care_continuity import EvidenceObservation
from app.services.lcr_context import build_lcr_context


def _postgres_url() -> str:
    value = (os.environ.get("DATABASE_URL") or os.environ.get("TEST_POSTGRES_URL") or "").strip()
    if value.startswith("postgresql+psycopg://"):
        value = value.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    if not value.startswith(("postgresql://", "postgresql+psycopg2://")):
        pytest.skip("Functional Person Understanding integration requires PostgreSQL")
    return value


def test_person_understanding_uses_full_scoped_functional_history_not_recent_lcr_slice():
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = f"pue-functional-person-{suffix}"
    foreign_person_id = f"pue-functional-foreign-{suffix}"
    caregiver_id = f"pue-functional-caregiver-{suffix}"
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
            foreign_caregiver_id = f"pue-functional-foreign-caregiver-{suffix}"
            foreign_caregiver = Caregiver(
                id=foreign_caregiver_id,
                name="Foreign functional caregiver",
                relationship="family",
                person_id=foreign_person_id,
            )
            db.add_all([person, foreign_person, caregiver, foreign_caregiver])
            db.flush()

            original_evidence = Evidence(
                id=f"pue-functional-evidence-original-{suffix}",
                person_id=person_id,
                type="note",
                source_text=passage,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="active",
            )
            corrected_evidence = Evidence(
                id=f"pue-functional-evidence-corrected-{suffix}",
                person_id=person_id,
                type="note",
                source_text=passage,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="active",
            )
            later_evidence = Evidence(
                id=f"pue-functional-evidence-later-{suffix}",
                person_id=person_id,
                type="note",
                source_text=passage,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="active",
            )
            middle_evidence = Evidence(
                id=f"pue-functional-evidence-middle-{suffix}",
                person_id=person_id,
                type="note",
                source_text=passage,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="active",
            )
            retired_evidence = Evidence(
                id=f"pue-functional-evidence-retired-{suffix}",
                person_id=person_id,
                type="note",
                source_text=passage,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                evidence_status="withdrawn",
            )
            foreign_evidence = Evidence(
                id=f"pue-functional-evidence-foreign-{suffix}",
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
                id=f"pue-functional-observation-original-{suffix}",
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
                extraction_method="caregiver_recorded",
                extraction_version="pue-functional-test-v1",
                created_by_caregiver_id=caregiver_id,
            )
            corrected = EvidenceObservation(
                id=f"pue-functional-observation-corrected-{suffix}",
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
                extraction_method="caregiver_recorded",
                extraction_version="pue-functional-test-v1",
                created_by_caregiver_id=caregiver_id,
            )
            later = EvidenceObservation(
                id=f"pue-functional-observation-later-{suffix}",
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
                extraction_method="caregiver_recorded",
                extraction_version="pue-functional-test-v1",
                created_by_caregiver_id=caregiver_id,
            )
            middle = EvidenceObservation(
                id=f"pue-functional-observation-middle-{suffix}",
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
                extraction_method="caregiver_recorded",
                extraction_version="pue-functional-test-v1",
                created_by_caregiver_id=caregiver_id,
            )
            retired = EvidenceObservation(
                id=f"pue-functional-observation-retired-{suffix}",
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
                extraction_method="caregiver_recorded",
                extraction_version="pue-functional-test-v1",
                created_by_caregiver_id=caregiver_id,
            )
            foreign = EvidenceObservation(
                id=f"pue-functional-observation-foreign-{suffix}",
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
                extraction_method="caregiver_recorded",
                extraction_version="pue-functional-test-v1",
                created_by_caregiver_id=foreign_caregiver_id,
            )
            db.add_all([original, corrected, middle, later, retired, foreign])
            db.flush()

            context = build_lcr_context(
                db,
                person_id,
                caregiver_id=caregiver_id,
                limit_per_source=1,
            )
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
            db.rollback()
    finally:
        engine.dispose()
