"""PostgreSQL integration coverage for Daily Care source attribution.

These tests exercise the real API, bearer-session scope, persisted evidence/event
lineage, and append-only attribution history against a disposable local PostgreSQL
database. They deliberately do not use SQLite.
"""
import hashlib
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.database import get_db
from app.main import app
from app.models.anonymous_session import AnonymousSession
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.capture_analysis import CaptureAnalysis
from app.models.care import CareEvent, Caregiver, Evidence, Person


DATABASE_URL = (
    os.getenv("SOLENOS_BENCHMARK_DATABASE_URL")
    or os.getenv("TEST_POSTGRES_URL")
    or os.getenv("DATABASE_URL", "")
)
if DATABASE_URL.startswith("postgresql+psycopg://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)


def _is_disposable_local_postgres(url: str) -> bool:
    try:
        return make_url(url).host in {"localhost", "127.0.0.1", "::1"}
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg2://"))
    or not _is_disposable_local_postgres(DATABASE_URL),
    reason="requires a disposable local PostgreSQL database",
)


def test_daily_capture_attribution_preserves_provenance_and_enforces_record_scope():
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"capture-attr-person-{suffix}"
    caregiver_id = f"capture-attr-caregiver-{suffix}"
    token = f"capture-attr-token-{suffix}"
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    source_text = "My sister noticed Mum was more confused yesterday."
    source_hash = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
    analysis_id = f"capture-attr-analysis-{suffix}"
    event_id = f"capture-attr-event-{suffix}"
    evidence_id = f"capture-attr-evidence-{suffix}"

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        with Session() as db:
            person = Person(id=person_id, name="Attribution integration recipient")
            db.add(person)
            db.flush()
            caregiver = Caregiver(
                id=caregiver_id,
                name="Primary caregiver",
                relationship="family",
                person_id=person_id,
                timezone="America/Los_Angeles",
                timezone_configured=True,
            )
            db.add(caregiver)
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
            evidence = Evidence(
                id=evidence_id,
                person_id=person_id,
                type="daily_care",
                source_text=source_text,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_label=None,
            )
            db.add(evidence)
            db.flush()
            event = CareEvent(
                id=event_id,
                person_id=person_id,
                event_type="daily_care_entry",
                status="recorded",
                occurred_at=None,
                occurred_at_precision="unknown",
                recorded_at=datetime(2026, 12, 24, 20, tzinfo=timezone.utc),
                title="Daily care update",
                description=source_text,
                evidence_ids=[evidence_id],
                created_by_caregiver_id=caregiver_id,
            )
            db.add(event)
            db.add(CaptureAnalysis(
                id=analysis_id,
                person_id=person_id,
                caregiver_id=caregiver_id,
                source_event_id=event_id,
                source_evidence_id=evidence_id,
                source_text=source_text,
                extraction_status="available",
                candidates={
                    "observations": [],
                    "source_attribution": {
                        "reporter_suggestion": "My sister",
                        "reporter_source_phrase": "My sister noticed",
                        "reporter_requires_confirmation": True,
                        "event_time_phrase": "yesterday",
                        "suggested_event_date": "2026-12-23",
                        "event_time_requires_confirmation": True,
                        "timezone_configured": True,
                    },
                },
                review_history=[],
                execution_status={"extraction": "available", "review": "not_required"},
            ))
            db.add(AnonymousSession(
                person_id=person_id,
                caregiver_id=caregiver_id,
                token_hash=token_hash,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
            ))
            db.commit()

        headers = {"Authorization": f"Bearer {token}"}
        with TestClient(app) as client:
            wrong_fingerprint = client.post(
                f"/api/v1/capture/analyses/{analysis_id}/attribution",
                headers=headers,
                json={
                    "expected_source_text_sha256": "0" * 64,
                    "confirm_reporter": True,
                    "reported_by_label": "My sister",
                },
            )
            assert wrong_fingerprint.status_code == 409, wrong_fingerprint.text

            confirmed = client.post(
                f"/api/v1/capture/analyses/{analysis_id}/attribution",
                headers=headers,
                json={
                    "expected_source_text_sha256": source_hash,
                    "confirm_reporter": True,
                    "reported_by_label": "My sister",
                    "confirm_event_date": True,
                    "event_date": "2026-12-23",
                },
            )
            assert confirmed.status_code == 200, confirmed.text
            assert confirmed.json()["source"]["reported_by_label"] == "My sister"
            assert confirmed.json()["source"]["event_time_precision"] == "date"

            current_care = client.get(
                "/api/v1/care-continuity/current-care",
                headers=headers,
            )
            assert current_care.status_code == 200, current_care.text
            projected_event = next(
                item for item in current_care.json()["items"]
                if item["id"] == event_id
            )
            assert projected_event["reported_by_label"] == "My sister"
            # The uploader/recorder is not silently promoted to the reporter.
            assert projected_event["reported_by_caregiver_id"] is None

            with Session() as db:
                evidence = db.query(Evidence).filter_by(id=evidence_id, person_id=person_id).one()
                event = db.query(CareEvent).filter_by(id=event_id, person_id=person_id).one()
                analysis = db.query(CaptureAnalysis).filter_by(id=analysis_id, person_id=person_id).one()
                assert evidence.source_text == source_text
                assert evidence.source_text_sha256 == source_hash
                assert evidence.reported_by_label == "My sister"
                assert evidence.reported_by_caregiver_id is None
                assert event.occurred_at_precision == "date"
                assert event.occurred_at_timezone == "America/Los_Angeles"
                assert event.time_provenance == "caregiver_confirmed_from_original_capture"
                history = analysis.review_history[-1]
                assert history["decision"] == "confirm_source_attribution"
                assert history["source_text_sha256"] == source_hash
                assert history["changes"]["reported_by_label"]["source_phrase"] == "My sister noticed"
                assert history["changes"]["event_date"]["source_phrase"] == "yesterday"
                assert history["changes"]["event_date"]["after"] == "2026-12-23"

            # A valid token for this person cannot read or mutate another
            # person's analysis, even when the analysis identifier is known.
            other_person_id = f"capture-attr-other-person-{suffix}"
            other_caregiver_id = f"capture-attr-other-caregiver-{suffix}"
            other_analysis_id = f"capture-attr-other-analysis-{suffix}"
            with Session() as db:
                db.add(Person(id=other_person_id, name="Other recipient"))
                db.flush()
                db.add(Caregiver(
                    id=other_caregiver_id,
                    name="Other caregiver",
                    relationship="family",
                    person_id=other_person_id,
                ))
                db.flush()
                db.add(CaptureAnalysis(
                    id=other_analysis_id,
                    person_id=other_person_id,
                    caregiver_id=other_caregiver_id,
                    source_event_id=None,
                    source_evidence_id=None,
                    source_text="Private other-person source.",
                    extraction_status="available",
                    candidates={"observations": []},
                    review_history=[],
                ))
                db.commit()

            cross_person = client.get(
                f"/api/v1/capture/analyses/{other_analysis_id}",
                headers=headers,
            )
            assert cross_person.status_code == 404, cross_person.text
    finally:
        with Session() as db:
            db.query(CaptureAnalysis).filter(
                CaptureAnalysis.id.in_([analysis_id, f"capture-attr-other-analysis-{suffix}"])
            ).delete(synchronize_session=False)
            db.query(CareEvent).filter_by(id=event_id).delete(synchronize_session=False)
            db.query(Evidence).filter_by(id=evidence_id).delete(synchronize_session=False)
            db.query(AnonymousSession).filter_by(token_hash=token_hash).delete(synchronize_session=False)
            db.query(CaregiverAccessGrant).filter_by(person_id=person_id).delete(synchronize_session=False)
            db.query(Caregiver).filter(Caregiver.id.in_([caregiver_id, f"capture-attr-other-caregiver-{suffix}"])).delete(synchronize_session=False)
            db.query(Person).filter(Person.id.in_([person_id, f"capture-attr-other-person-{suffix}"])).delete(synchronize_session=False)
            db.commit()
        app.dependency_overrides.clear()
        engine.dispose()
