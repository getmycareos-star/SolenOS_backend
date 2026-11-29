"""PostgreSQL route acceptance for person-scoped deterministic care attention."""
import hashlib
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import get_db
from app.main import app
import app.main as main_module
from app.models.anonymous_session import AnonymousSession
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.care import Caregiver, Evidence, Person
from app.models.care_continuity import EvidenceObservation


pytestmark = pytest.mark.session_security


def _postgres_url() -> str:
    value = (os.environ.get("DATABASE_URL") or os.environ.get("TEST_POSTGRES_URL") or "").strip()
    if value.startswith("postgresql+psycopg://"):
        value = value.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    if not value.startswith(("postgresql://", "postgresql+psycopg2://")):
        pytest.skip("Care attention API acceptance requires PostgreSQL")
    return value


def test_care_attention_api_reads_postgres_sources_and_enforces_person_scope():
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = f"care-attention-person-{suffix}"
    other_person_id = f"care-attention-other-person-{suffix}"
    caregiver_id = f"care-attention-caregiver-{suffix}"
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)

    try:
        with SessionLocal() as db:
            db.add_all([
                Person(id=person_id, name="Care attention recipient"),
                Person(id=other_person_id, name="Other care recipient"),
            ])
            db.flush()
            db.add(Caregiver(
                id=caregiver_id,
                name="Care attention caregiver",
                relationship="family",
                person_id=person_id,
            ))
            db.flush()
            db.add(CaregiverAccessGrant(
                person_id=person_id,
                caregiver_id=caregiver_id,
                role="primary",
                access_scope="full_record",
                status="active",
                can_manage_members=True,
                granted_by_caregiver_id=caregiver_id,
            ))
            first_text = "Caregiver reported that Mum woke twice overnight."
            second_text = "Caregiver reported that Mum slept through the night."
            evidence_rows = [
                Evidence(
                    id=f"care-attention-evidence-one-{suffix}",
                    person_id=person_id,
                    type="note",
                    source_text=first_text,
                    uploaded_by_caregiver_id=caregiver_id,
                    reported_by_caregiver_id=caregiver_id,
                    evidence_status="active",
                ),
                Evidence(
                    id=f"care-attention-evidence-two-{suffix}",
                    person_id=person_id,
                    type="note",
                    source_text=second_text,
                    uploaded_by_caregiver_id=caregiver_id,
                    reported_by_caregiver_id=caregiver_id,
                    evidence_status="active",
                ),
            ]
            db.add_all(evidence_rows)
            db.flush()
            db.add_all([
                EvidenceObservation(
                    id=f"care-attention-observation-one-{suffix}",
                    person_id=person_id,
                    evidence_id=evidence_rows[0].id,
                    observation_kind="care_observation",
                    epistemic_status="reported",
                    subject_label="Mum",
                    attribute="sleep",
                    value_text="woke twice overnight",
                    occurred_at=now - timedelta(days=2),
                    source_passage=first_text,
                    source_span_start=0,
                    source_span_end=len(first_text),
                    extraction_method="caregiver_report",
                    extraction_version="test-v1",
                    created_by_caregiver_id=caregiver_id,
                ),
                EvidenceObservation(
                    id=f"care-attention-observation-two-{suffix}",
                    person_id=person_id,
                    evidence_id=evidence_rows[1].id,
                    observation_kind="care_observation",
                    epistemic_status="reported",
                    subject_label="Mum",
                    attribute="sleep",
                    value_text="slept through the night",
                    occurred_at=now - timedelta(days=1),
                    source_passage=second_text,
                    source_span_start=0,
                    source_span_end=len(second_text),
                    extraction_method="caregiver_report",
                    extraction_version="test-v1",
                    created_by_caregiver_id=caregiver_id,
                ),
            ])
            db.add(AnonymousSession(
                id=f"care-attention-session-{suffix}",
                person_id=person_id,
                caregiver_id=caregiver_id,
                token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
                expires_at=now + timedelta(hours=1),
            ))
            db.commit()

        previous_session_local = main_module.SessionLocal
        main_module.SessionLocal = SessionLocal

        def override_get_db():
            db = SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        try:
            with TestClient(app) as client:
                headers = {"Authorization": f"Bearer {token}"}
                response = client.get(
                    f"/api/v1/change/attention/{person_id}",
                    headers=headers,
                )
                assert response.status_code == 200, response.text
                body = response.json()
                assert body["status"] == "bounded_evidence_assessment"
                assert "evidence_observations" in body["source_coverage"]["source_tables_checked"]
                assert any(
                    item.get("pattern_type") == "repeated_attribute_with_changed_values"
                    for item in body["important_to_address"]
                )

                cross_record = client.get(
                    f"/api/v1/change/attention/{other_person_id}",
                    headers=headers,
                )
                assert cross_record.status_code == 403, cross_record.text
        finally:
            app.dependency_overrides.pop(get_db, None)
            main_module.SessionLocal = previous_session_local
    finally:
        engine.dispose()
