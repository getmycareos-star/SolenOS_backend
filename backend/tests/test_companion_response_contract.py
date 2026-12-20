"""Behavioral contract tests for the dynamic, evidence-grounded AI Companion."""
import ast
import uuid
import asyncio
import importlib
import inspect
import json
import os
import threading
import time
import pytest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.exc import SQLAlchemyError
from contextlib import nullcontext
from zoneinfo import ZoneInfo

from app.core.database import Base, get_db
from app.models.care import CareEvent, Caregiver, Correction, Evidence, Person
from app.models.capture_analysis import CaptureAnalysis
from app.models.care_continuity import CareAssertion, CareRecordRelationship, EvidenceFreshnessPolicy, EvidenceFreshnessAssessment, EvidenceSourceRelationship
from app.models.collaboration import ConversationMessage, ConversationSession
from app.models.caregiver_adaptation import CaregiverAdaptationEvent, CaregiverAdaptationProfile
from app.models.ai_output_governance import AISafetyCheck
from app.models.uncertainty import OpenQuestion
from app.core.uncertainty_enums import Priority
from app.services.unified_lcr_retrieval import _conversation_context
from app.services.companion_caregiver_context import build_companion_caregiver_context
from app.services.lcr_context import format_lcr_context_for_prompt

main_module = importlib.import_module("app.main")
collaboration = importlib.import_module("app.api.collaboration")
app = main_module.app
_test_postgres_url = os.environ.get("TEST_POSTGRES_URL")
if not _test_postgres_url or not _test_postgres_url.startswith(("postgresql://", "postgresql+")):
    raise RuntimeError("Companion response contract tests require PostgreSQL via TEST_POSTGRES_URL.")
if make_url(_test_postgres_url).host not in {"localhost", "127.0.0.1", "::1"}:
    raise RuntimeError("Integration tests refuse non-local PostgreSQL hosts to prevent production database writes.")
TEST_SCHEMA = "companion_response_contract_" + uuid.uuid4().hex[:12]
admin_engine = create_engine(_test_postgres_url, pool_pre_ping=True)
with admin_engine.begin() as connection:
    connection.exec_driver_sql(f'CREATE SCHEMA "{TEST_SCHEMA}"')
engine = create_engine(
    _test_postgres_url,
    pool_pre_ping=True,
    connect_args={"options": f"-csearch_path={TEST_SCHEMA},public"},
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def override_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


def setup_client(monkeypatch):
    Base.metadata.create_all(bind=engine)
    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(main_module, "SessionLocal", TestingSessionLocal)
    return TestClient(app)


def teardown():
    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)


def teardown_module():
    engine.dispose()
    with admin_engine.begin() as connection:
        connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{TEST_SCHEMA}" CASCADE')
    admin_engine.dispose()


def create_session(client):
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"caregiver_name": "Family caregiver"},
    )
    assert response.status_code == 201, response.text
    data = response.json()
    return data["access_token"], data["person"]["id"], data["caregiver"]["id"]

def configure_test_timezone(person_id, caregiver_id, timezone_name="UTC"):
    with TestingSessionLocal() as db:
        caregiver = db.query(Caregiver).filter_by(
            id=caregiver_id, person_id=person_id,
        ).one()
        caregiver.timezone = timezone_name
        caregiver.timezone_configured = True
        db.commit()


def test_greeting_context_uses_authenticated_preferred_name_and_saved_local_time():
    caregiver = SimpleNamespace(
        id="caregiver-mary", person_id="person-mum", name="Mary Johnson",
        preferred_name="Mary", relationship="Daughter", timezone="America/New_York",
        timezone_configured=True, locale="en-US", date_format="MM/DD/YYYY",
        measurement_system="us_customary", communication_style="concise",
    )
    grant = SimpleNamespace(
        caregiver_id="caregiver-mary", person_id="person-mum", status="active",
        revoked_at=None, role="primary", access_scope="full_record",
        permissions=["view_lcr"],
    )
    context = build_companion_caregiver_context(
        caregiver, grant, now=datetime(2026, 11, 24, 14, 15, tzinfo=timezone.utc)
    )

    assert context["display_name"] == "Mary"
    assert context["local_time"] == "9:15 AM"
    assert context["greeting_period"] == "morning"
    assert context["timezone_name"] == "America/New_York"


def test_greeting_context_does_not_treat_default_utc_as_caregiver_local_time():
    caregiver = SimpleNamespace(
        id="caregiver-mary", person_id="person-mum", name="Mary Johnson",
        preferred_name=None, relationship="Daughter", timezone="UTC",
        timezone_configured=False,
    )
    grant = SimpleNamespace(
        caregiver_id="caregiver-mary", person_id="person-mum", status="active",
        revoked_at=None, role="primary", access_scope="full_record",
        permissions=["view_lcr"],
    )
    context = build_companion_caregiver_context(
        caregiver, grant, now=datetime(2026, 11, 24, 9, 15, tzinfo=timezone.utc)
    )

    assert context["display_name"] == "Mary"
    assert context["timezone_status"] == "not_configured"
    assert context["local_datetime"] is None
    assert context["greeting_period"] == "neutral"


def test_source_quoted_history_translates_internal_assertion_field_names():
    import json
    from app.api import collaboration

    source = "Her sleep has been worse since last Friday."
    context_line = "Caregiver-attributed LCR assertion (status preserved): " + json.dumps({
        "source_type": "assertions",
        "caregiver_attributed": True,
        "status": "caregiver_reviewed",
        "field": "care_observation",
        "value": source,
        "source_text": source,
    })
    answer = collaboration._care_history_extractive_answer(
        "What have I told you about her sleep?",
        [context_line],
    )
    assert answer is not None
    assert source in answer
    assert "Care observation" in answer
    assert "care_observation" not in answer


def test_companion_rejects_fabricated_long_source_quotations():
    source = "Caregiver reported that Mum left breakfast untouched."
    fabricated = 'The saved note says “Mum ate all of her breakfast and felt well afterward.”'
    assert collaboration._contains_unsupported_quotation(fabricated, source)
    assert collaboration._contains_unsupported_care_claim(fabricated, source)


def test_companion_accepts_exact_source_quotations_and_standard_uncertainty_disclosure():
    source = "Caregiver reported that Mum left breakfast untouched."
    exact = 'The note says “Caregiver reported that Mum left breakfast untouched.”'
    standard = 'I cannot verify that from the information available to me.'
    assert not collaboration._contains_unsupported_quotation(exact, source)
    assert not collaboration._contains_unsupported_quotation(
        '“I cannot verify that from the information available to me.”',
        source,
    )
    assert not collaboration._contains_unsupported_quotation('The note labels this “breakfast”.', source)


def test_companion_does_not_keep_unenriched_duplicate_of_correction_aware_event():
    direct_lines = [
        "LCR event evidence: " + json.dumps({
            "event_id": "corrected-event",
            "status": "recorded",
            "description": "The earlier report said the medicine was given.",
        }),
        "LCR event evidence: " + json.dumps({
            "event_id": "lineage-unavailable-event",
            "status": "recorded",
            "description": "A separate recent report.",
        }),
    ]
    shared = {
        "sources": {
            "events": {
                "items": [{
                    "id": "corrected-event",
                    "information_status": "historical_event",
                    "correction_lineage_status": "checked",
                    "superseded_by_corrections": [{
                        "original_text": "Medicine was given.",
                        "corrected_text": "Caregiver did not witness it being given.",
                    }],
                }],
            },
        },
    }

    retained = collaboration._sanitize_companion_event_context(direct_lines, shared)
    assert len(retained) == 1
    payload = json.loads(retained[0].partition(":")[2].strip())
    assert payload["event_id"] == "lineage-unavailable-event"
    assert payload["correction_lineage_status"] == "failed"
    assert payload["information_status"] == "event_currentness_unknown"


def test_direct_care_history_recall_preserves_correction_lineage_and_never_answers_from_old_wording():
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    try:
        person = Person(id="history-lineage-person", name="Care recipient")
        caregiver = Caregiver(
            id="history-lineage-caregiver", name="Family caregiver",
            relationship="family", person_id=person.id,
        )
        db.add(person)
        db.flush()
        db.add(caregiver)
        db.flush()
        original = CareEvent(
            id="history-lineage-corrected-event", person_id=person.id,
            event_type="observation", status="recorded",
            occurred_at=datetime(2025, 2, 3, 9, 0, tzinfo=timezone.utc),
            title="Sleep report",
            description="Caregiver reported that Mum slept poorly.",
            evidence_ids=[], created_by_caregiver_id=caregiver.id,
            time_provenance="caregiver_reported",
        )
        pending = CareEvent(
            id="history-lineage-pending-event", person_id=person.id,
            event_type="observation", status="recorded",
            occurred_at=datetime(2025, 2, 4, 9, 0, tzinfo=timezone.utc),
            title="Sleep report awaiting correction",
            description="Caregiver reported that Mum slept through the night.",
            evidence_ids=[], created_by_caregiver_id=caregiver.id,
            time_provenance="caregiver_reported",
        )
        current = CareEvent(
            id="history-lineage-current-event", person_id=person.id,
            event_type="observation", status="recorded",
            occurred_at=datetime(2025, 2, 5, 9, 0, tzinfo=timezone.utc),
            title="Current sleep report",
            description="Caregiver reported that Mum slept well.",
            evidence_ids=[], created_by_caregiver_id=caregiver.id,
            time_provenance="caregiver_reported",
        )
        failed = CareEvent(
            id="history-lineage-failed-event", person_id=person.id,
            event_type="observation", status="recorded",
            occurred_at=datetime(2025, 2, 6, 9, 0, tzinfo=timezone.utc),
            title="Sleep report with failed correction",
            description="Caregiver reported that Mum slept badly.",
            evidence_ids=[], created_by_caregiver_id=caregiver.id,
            time_provenance="caregiver_reported",
        )
        db.add_all([original, pending, current, failed])
        db.flush()
        applied = Correction(
            id="history-lineage-applied-correction", person_id=person.id,
            target_type="care_event", target_id=original.id,
            original_text="Mum slept poorly.",
            corrected_text="Caregiver did not observe Mum sleeping poorly.",
            reason="The earlier wording overstated what was observed.",
            caregiver_id=caregiver.id,
            processing_status="completed",
            processing_attempts=1,
        )
        waiting = Correction(
            id="history-lineage-pending-correction", person_id=person.id,
            target_type="care_event", target_id=pending.id,
            original_text="Mum slept through the night.",
            corrected_text="Caregiver is unsure whether Mum slept through the night.",
            reason="The caregiver is checking the overnight notes.",
            caregiver_id=caregiver.id,
            processing_status="pending",
            processing_attempts=0,
        )
        failed_correction = Correction(
            id="history-lineage-failed-correction", person_id=person.id,
            target_type="care_event", target_id=failed.id,
            original_text="Mum slept badly.",
            corrected_text="The caregiver cannot confirm the sleep report.",
            reason="Correction processing failed and needs review.",
            caregiver_id=caregiver.id,
            processing_status="failed",
            processing_attempts=3,
        )
        db.add_all([applied, waiting, failed_correction])
        db.add(CareRecordRelationship(
            id="history-lineage-applied-link", person_id=person.id,
            source_type="correction", source_id=applied.id,
            relationship_type="corrects", target_type="care_event",
            target_id=original.id,
            provenance="Caregiver correction; original report retained.",
            created_by_caregiver_id=caregiver.id,
        ))
        db.commit()

        context = collaboration._care_history_recall_context_lines(
            db, person.id, "What has the caregiver recorded about sleep?"
        )
        records = {
            json.loads(line.partition(":")[2].strip())["event_id"]:
            json.loads(line.partition(":")[2].strip())["record"]
            for line in context["event_lines"]
        }
        assert records[original.id]["information_status"] == "historical_event"
        assert records[original.id]["corrections"][0]["corrected_text"] == (
            "Caregiver did not observe Mum sleeping poorly."
        )
        assert records[pending.id]["information_status"] == "event_correction_pending"
        assert records[failed.id]["information_status"] == "event_currentness_unknown"
        assert records[current.id]["information_status"] == "caregiver_reported"

        answer = collaboration._care_history_extractive_answer(
            "What has the caregiver recorded about sleep?", context["event_lines"]
        )
        assert answer is not None
        assert "slept well" in answer.casefold()
        assert "slept poorly" not in answer.casefold()
        assert "slept through the night" not in answer.casefold()
        assert "slept badly" not in answer.casefold()
    finally:
        db.close()
        teardown()



def test_companion_history_projection_ids_match_direct_recall_ids():
    event_id = "event-sleep-1"
    evidence_id = "evidence-sleep-1"
    shared_event = "Shared LCR context: " + json.dumps({
        "source_type": "events",
        "source_id": event_id,
        "record": {"id": event_id, "description": "Caregiver reported poor sleep."},
    })
    direct_event = "Person-scoped caregiver care-history report: " + json.dumps({
        "source_type": "events",
        "event_id": event_id,
        "record": {"id": event_id, "description": "Caregiver reported poor sleep."},
    })
    shared_evidence = "Shared LCR context: " + json.dumps({
        "source_type": "evidence",
        "source_id": evidence_id,
        "record": {"id": evidence_id, "source_text": "Poor sleep was reported."},
    })
    direct_evidence = "Original evidence: " + json.dumps({
        "source_type": "evidence",
        "evidence_id": evidence_id,
        "record": {"id": evidence_id, "source_text": "Poor sleep was reported."},
    })

    assert collaboration._context_line_record_id(shared_event, "event_id") == event_id
    assert collaboration._context_line_record_id(direct_event, "event_id") == event_id
    assert collaboration._context_line_record_id(shared_evidence, "evidence_id") == evidence_id
    assert collaboration._context_line_record_id(direct_evidence, "evidence_id") == evidence_id


@pytest.mark.parametrize("query", [
    "What happened in 2025?",
    "Show me what happened during 2025",
    "Summarize the care history over the past 12 months",
    "What happened on 2025-06-10?",
])
def test_broad_temporal_history_questions_request_full_history_paging(query):
    assert collaboration._is_broad_temporal_history_request(query) is True


@pytest.mark.parametrize("query", [
    "Was she confused in 2025?",
    "What happened to sleep recently?",
    "Show me what to do next week",
])
def test_non_reconstruction_questions_do_not_force_full_history_paging(query):
    assert collaboration._is_broad_temporal_history_request(query) is False


def test_broad_care_journey_uses_the_same_bounded_history_page_ceiling():
    assert collaboration._lcr_history_page_limit(True) == collaboration.MAX_TEMPORAL_LCR_HISTORY_PAGES
    assert collaboration._lcr_history_page_limit(False) == collaboration.MAX_TEMPORAL_LCR_HISTORY_PAGES


def test_explicit_temporal_window_fetches_all_matching_history_pages():
    assert collaboration.MAX_TEMPORAL_LCR_HISTORY_PAGES == 20
    assert collaboration._should_fetch_full_lcr_context_pages(
        {"temporal_window": {"basis": "explicit_calendar_year"}}, False
    ) is True
    assert collaboration._should_fetch_full_lcr_context_pages(
        {"temporal_window": None, "sources": {}}, False
    ) is False
    assert collaboration._should_fetch_full_lcr_context_pages(
        {
            "temporal_window": None,
            "history_coverage": "query_scanned_ranked_subset",
            "sources": {
                "events": {"has_more": True},
                "companion_conversation": {"has_more": False},
            },
        },
        False,
    ) is True
    assert collaboration._should_fetch_full_lcr_context_pages(
        {
            "temporal_window": None,
            "sources": {
                "events": {"has_more": False},
                "companion_conversation": {"has_more": True},
            },
        },
        False,
    ) is False
    assert collaboration._should_fetch_full_lcr_context_pages(
        {"temporal_window": None}, True
    ) is True


def test_temporal_history_page_collector_merges_pages_and_marks_complete(monkeypatch):
    initial = {
        "sources": {
            "events": {
                "status": "available",
                "items": [{"id": "event-1", "status": "recorded", "title": "Woke overnight", "occurred_at": "2026-12-01T08:00:00+00:00", "occurred_at_precision": "exact"}],
                "candidate_count": 3,
                "returned_count": 1,
                "candidate_scan_complete": True,
                "has_more": True,
                "next_offset": 1,
            },
            "companion_conversation": {
                "status": "available",
                "items": [{"id": "message-1"}],
                "candidate_count": 1,
                "returned_count": 1,
            },
        },
        "missing_required_sources": [],
        "missing_optional_sources": [],
        "retrieval_contract": {},
    }
    requested_offsets = []

    def next_page(*args, **kwargs):
        requested_offsets.append(kwargs["source_offsets"]["events"])
        offset = kwargs["source_offsets"]["events"]
        if offset == 1:
            return {
                "sources": {
                    "events": {
                        "status": "available",
                        "items": [{"id": "event-2", "status": "recorded", "title": "Woke overnight", "occurred_at": "2026-12-02T08:00:00+00:00", "occurred_at_precision": "exact"}],
                        "candidate_count": 3,
                        "candidate_scan_complete": True,
                        "has_more": True,
                        "next_offset": 2,
                    }
                },
                "missing_required_sources": [],
                "missing_optional_sources": [],
                "retrieval_contract": {},
            }
        return {
            "sources": {
                "events": {
                    "status": "available",
                    "items": [{"id": "event-3", "status": "recorded", "title": "Woke overnight", "occurred_at": "2026-12-03T08:00:00+00:00", "occurred_at_precision": "exact"}],
                    "candidate_count": 3,
                    "candidate_scan_complete": True,
                    "has_more": False,
                    "next_offset": None,
                }
            },
            "missing_required_sources": [],
            "missing_optional_sources": [],
            "retrieval_contract": {},
        }

    monkeypatch.setattr(collaboration, "build_unified_lcr_context", next_page)
    merged = collaboration._collect_full_lcr_context_pages(
        object(), "person-1", "caregiver-1", "What happened in 2025?",
        initial, limit_per_source=1, max_pages=3,
    )
    assert requested_offsets == [1, 2]
    assert [item["id"] for item in merged["sources"]["events"]["items"]] == [
        "event-1", "event-2", "event-3",
    ]
    assert merged["retrieval_projection_complete"] is True
    assert merged["retrieval_contract"]["page_limit_reached"] is False
    assert merged["sources"]["companion_conversation"]["items"] == [{"id": "message-1"}]
    historical = merged["historical_understanding"]
    assert {item["record_id"] for item in historical["evidence"]} == {"event-1", "event-2", "event-3"}
    assert historical["patterns"][0]["occurrence_count"] == 3
    assert merged["person_understanding"]["person_id"] == "person-1"
    assert (
        merged["person_understanding"]["historical_understanding_status"]
        == historical["retrieval_status"]
    )


def test_temporal_history_page_collector_fails_closed_at_page_ceiling(monkeypatch):
    initial = {
        "sources": {
            "events": {
                "status": "available",
                "items": [{"id": "event-0"}],
                "candidate_count": 30,
                "candidate_scan_complete": True,
                "has_more": True,
                "next_offset": 1,
            },
        },
        "missing_required_sources": [],
        "missing_optional_sources": [],
        "retrieval_contract": {},
    }

    def next_page(*args, **kwargs):
        offset = kwargs["source_offsets"]["events"]
        return {
            "sources": {
                "events": {
                    "status": "available",
                    "items": [{"id": f"event-{offset}"}],
                    "candidate_count": 30,
                    "candidate_scan_complete": True,
                    "has_more": True,
                    "next_offset": offset + 1,
                }
            },
            "missing_required_sources": [],
            "missing_optional_sources": [],
            "retrieval_contract": {},
        }

    monkeypatch.setattr(collaboration, "build_unified_lcr_context", next_page)
    merged = collaboration._collect_full_lcr_context_pages(
        object(), "person-1", "caregiver-1", "What happened in 2025?",
        initial, limit_per_source=1,
        max_pages=collaboration.MAX_TEMPORAL_LCR_HISTORY_PAGES,
    )
    assert merged["retrieval_contract"]["pages_fetched"] == 20
    assert merged["retrieval_contract"]["page_limit_reached"] is True
    assert merged["retrieval_projection_complete"] is False
    assert merged["source_offsets"] == {"events": 20}


def test_history_page_failure_cannot_be_reported_as_a_complete_projection(monkeypatch):
    initial = {
        "sources": {
            "events": {
                "status": "available",
                "items": [{"id": "event-1"}],
                "candidate_count": 2,
                "returned_count": 1,
                "candidate_scan_complete": True,
                "has_more": True,
                "next_offset": 1,
            },
        },
        "missing_required_sources": [],
        "missing_optional_sources": [],
        "retrieval_contract": {},
    }

    def failed_page(*args, **kwargs):
        return {
            "sources": {
                "events": {
                    "status": "failed",
                    "items": [],
                    "candidate_count": 2,
                    "returned_count": 0,
                    "candidate_scan_complete": False,
                    "has_more": True,
                    "next_offset": 1,
                    "error_code": "source_query_failed",
                    "interpretation_limit": "The later history page could not be retrieved.",
                },
            },
            "missing_required_sources": [],
            "missing_optional_sources": [],
            "retrieval_contract": {},
        }

    monkeypatch.setattr(collaboration, "build_unified_lcr_context", failed_page)
    merged = collaboration._collect_full_lcr_context_pages(
        object(), "person-1", "caregiver-1", "What happened in 2025?",
        initial, limit_per_source=1, max_pages=5,
    )

    assert merged["sources"]["events"]["status"] == "partial"
    assert merged["retrieval_projection_complete"] is False
    assert merged["retrieval_contract"]["page_limit_reached"] is True
    assert merged["source_offsets"] == {"events": 1}
    assert merged["retrieval_contract"]["pages_fetched"] == 2


def test_history_first_page_failure_can_recover_when_retry_returns_the_source(monkeypatch):
    initial = {
        "sources": {
            "events": {
                "status": "failed",
                "items": [],
                "candidate_count": 0,
                "returned_count": 0,
                "candidate_scan_complete": False,
                "has_more": True,
                "next_offset": 0,
                "error_code": "source_query_failed",
                "interpretation_limit": "The first source scan failed.",
            },
        },
        "missing_required_sources": ["events"],
        "missing_optional_sources": [],
        "retrieval_contract": {},
    }

    def recovered_page(*args, **kwargs):
        assert kwargs["source_offsets"]["events"] == 0
        return {
            "sources": {
                "events": {
                    "status": "available",
                    "items": [{"id": "event-recovered"}],
                    "candidate_count": 1,
                    "returned_count": 1,
                    "candidate_scan_complete": True,
                    "has_more": False,
                    "next_offset": None,
                },
            },
            "missing_required_sources": [],
            "missing_optional_sources": [],
            "retrieval_contract": {},
        }

    monkeypatch.setattr(collaboration, "build_unified_lcr_context", recovered_page)
    merged = collaboration._collect_full_lcr_context_pages(
        object(), "person-1", "caregiver-1", "What happened in 2025?",
        initial, limit_per_source=1, max_pages=5,
    )

    assert merged["sources"]["events"]["status"] == "available"
    assert [item["id"] for item in merged["sources"]["events"]["items"]] == ["event-recovered"]
    assert merged["retrieval_projection_complete"] is True
    assert merged["retrieval_contract"]["page_limit_reached"] is False


def test_medication_dose_recall_never_overrides_higher_priority_safety_guards():
    request = "What dose did the doctor prescribe?"
    assert collaboration._should_use_medication_dose_recall_fallback(request) is True
    assert collaboration._should_use_medication_dose_recall_fallback(
        request, conflict_response="The saved reports disagree; confirm with the prescriber."
    ) is False
    # A generic missing-measurement reply must not suppress the exact
    # caregiver-report lookup. If no report exists, the deterministic fallback
    # still refuses to confirm a dose.
    assert collaboration._should_use_medication_dose_recall_fallback(
        request, missing_measurement_reply="The prescribed dose is not recorded."
    ) is True
    assert collaboration._should_use_medication_dose_recall_fallback(
        request, medication_change_reply="I can't recommend changing a prescribed dose."
    ) is False
    assert collaboration._should_use_medication_dose_recall_fallback(
        request, emergency=True
    ) is False
    assert collaboration._should_use_medication_dose_recall_fallback(
        request, unsupported_trend=True
    ) is False


def test_companion_inference_and_queue_deadlines_fit_the_production_gateway_budget(monkeypatch):
    monkeypatch.delenv("SOLENOS_COMPANION_TIMEOUT_SECONDS", raising=False)
    assert collaboration._companion_inference_timeout_seconds() == 16.0
    monkeypatch.setenv("SOLENOS_COMPANION_TIMEOUT_SECONDS", "240")
    assert collaboration._companion_inference_timeout_seconds() == 16.0
    monkeypatch.setenv("SOLENOS_COMPANION_TIMEOUT_SECONDS", "1")
    assert collaboration._companion_inference_timeout_seconds() == 1.0
    monkeypatch.setenv("SOLENOS_COMPANION_TIMEOUT_SECONDS", "not-a-number")
    assert collaboration._companion_inference_timeout_seconds() == 16.0

    monkeypatch.delenv("SOLENOS_COMPANION_REQUEST_BUDGET_SECONDS", raising=False)
    assert collaboration._companion_request_budget_seconds() == 22.0
    monkeypatch.setenv("SOLENOS_COMPANION_REQUEST_BUDGET_SECONDS", "90")
    assert collaboration._companion_request_budget_seconds() == 22.0
    monkeypatch.setenv("SOLENOS_COMPANION_REQUEST_BUDGET_SECONDS", "invalid")
    assert collaboration._companion_request_budget_seconds() == 22.0

    # An early request can use the normal inference allowance while retaining
    # a four-second reserve for fallback, persistence and response delivery.
    monkeypatch.setattr(collaboration._time, "perf_counter", lambda: 0.0)
    deadlines = collaboration._companion_inference_deadlines(0.0)
    assert deadlines == (15.5, 2.5)

    # If retrieval has consumed the synchronous request budget, do not start
    # a model call that will outlive the Netlify request.
    monkeypatch.setattr(collaboration._time, "perf_counter", lambda: 20.5)
    assert collaboration._companion_inference_deadlines(0.0) is None

    captured = {}
    monkeypatch.setenv("SOLENOS_COMPANION_TIMEOUT_SECONDS", "77")
    monkeypatch.setattr(
        collaboration,
        "qwen_chat",
        lambda messages, timeout=None, queue_timeout=None, options=None, audit_context=None: (
            captured.update({
                "timeout": timeout,
                "queue_timeout": queue_timeout,
                "options": options,
                "audit_context": audit_context,
            }) or "bounded reply"
        ),
    )
    reply = collaboration._ollama_chat(
        "http://ollama.internal",
        "qwen-test",
        [{"role": "user", "content": "What changed?"}],
        timeout_seconds=4.0,
        queue_timeout_seconds=0.75,
    )
    assert reply == "bounded reply"
    assert captured["timeout"] == 4.0
    assert captured["queue_timeout"] == 0.75


def test_medication_dose_recall_directly_retrieves_person_scoped_report_and_evidence(monkeypatch):
    client = setup_client(monkeypatch)
    db = None
    try:
        _token, person_id, caregiver_id = create_session(client)
        _other_token, other_person_id, other_caregiver_id = create_session(client)
        db = TestingSessionLocal()
        report = "I think the doctor changed Mum's medication yesterday, but I can't remember the new dose."
        evidence = Evidence(
            id="medication-recall-source-evidence",
            person_id=person_id,
            type="note",
            evidence_kind="caregiver_report",
            epistemic_status="caregiver_reported",
            source_text=report,
            source_type="caregiver_report",
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_caregiver_id=caregiver_id,
            reported_by_label="Daughter",
            original_author="Daughter",
            occurred_at=datetime(2026, 11, 14, 18, 0, tzinfo=timezone.utc),
            reported_at=datetime(2026, 11, 15, 8, 0, tzinfo=timezone.utc),
        )
        matching_event = CareEvent(
            id="medication-recall-source-event",
            person_id=person_id,
            event_type="daily_care_entry",
            status="recorded",
            occurred_at=datetime(2026, 11, 14, 18, 0, tzinfo=timezone.utc),
            title="Daily care entry",
            description=json.dumps({"capture_kind": "natural_language_update", "notes": report}),
            evidence_ids=[evidence.id],
            created_by_caregiver_id=caregiver_id,
        )
        other_person_event = CareEvent(
            id="other-person-medication-event",
            person_id=other_person_id,
            event_type="daily_care_entry",
            status="recorded",
            occurred_at=datetime(2026, 11, 14, 19, 0, tzinfo=timezone.utc),
            title="Daily care entry",
            description=json.dumps({"notes": "The medication dose was changed to 900 mg."}),
            evidence_ids=[],
            created_by_caregiver_id=other_caregiver_id,
        )
        pending_event = CareEvent(
            id="pending-medication-event",
            person_id=person_id,
            event_type="daily_care_entry",
            status="pending",
            occurred_at=datetime(2026, 11, 14, 20, 0, tzinfo=timezone.utc),
            title="Unrecorded daily care entry",
            description=json.dumps({"notes": "Medication dose may have changed."}),
            evidence_ids=[],
            created_by_caregiver_id=caregiver_id,
        )
        db.add_all([evidence, matching_event, other_person_event, pending_event])
        db.commit()

        retrieved = collaboration._medication_dose_recall_context_lines(db, person_id)
        lines = [*retrieved["event_lines"], *retrieved["evidence_lines"]]
        answer = collaboration._care_history_extractive_answer(
            "What new dose did the doctor prescribe for Mum yesterday?",
            lines,
        )
        assert answer is not None
        assert report in answer
        assert "not confirmation of the current prescription" in answer
        assert "900 mg" not in answer
        assert collaboration._context_record_ids(retrieved["event_lines"], "event_id") == [
            matching_event.id
        ]
        assert collaboration._context_record_ids(retrieved["evidence_lines"], "evidence_id") == [
            evidence.id
        ]
        assert retrieved["has_more"] is False
    finally:
        if db is not None:
            db.close()
        teardown()


def test_companion_identity_guidance_does_not_repeat_the_one_time_name_question():
    named = collaboration._care_recipient_identity_guidance("Mom")
    assert '"Mom"' in named
    assert "use this label consistently" in named.casefold()
    assert "do not ask the caregiver for the person's name again" in named.casefold()

    unnamed = collaboration._care_recipient_identity_guidance("Care recipient")
    assert "naming step handles this separately" in unnamed
    assert "do not generate patient-identity questions" in unnamed


def test_companion_blocks_unproven_sleep_trend_without_writing_care_events(monkeypatch):
    client = setup_client(monkeypatch)
    captured = {}

    def fake_qwen(messages, *, timeout=None, queue_timeout=None, options=None, audit_context=None):
        captured["messages"] = messages
        captured["options"] = options
        return "Poor sleep was reported last night; one report cannot establish a trend."

    monkeypatch.setattr(collaboration, "qwen_chat", fake_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        # Exercise the same scoped name-save endpoint used by CareRecipientNameGate.
        named = client.patch(
            "/api/situation",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "display_name": "Mom",
            },
        )
        assert named.status_code == 200, named.text
        assert named.json()["care_recipient_display_name"] == "Mom"
        db = TestingSessionLocal()
        event_time = datetime(2026, 10, 25, 20, 0, tzinfo=timezone.utc)
        report_time = datetime(2026, 10, 26, 8, 15, tzinfo=timezone.utc)
        event = CareEvent(
            person_id=person_id,
            event_type="observation",
            status="recorded",
            occurred_at=event_time,
            title="Sleep observation",
            description="Caregiver reported that the person slept poorly last night.",
            evidence_ids=[],
            created_by_caregiver_id=caregiver_id,
            time_provenance="caregiver_reported",
        )
        evidence = Evidence(
            id="companion-time-evidence",
            person_id=person_id,
            type="note",
            evidence_kind="caregiver_report",
            epistemic_status="caregiver_reported",
            source_text="Caregiver reported a synthetic sleep observation.",
            source_type="caregiver_report",
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_caregiver_id=caregiver_id,
            occurred_at=event_time,
            occurred_at_timezone="UTC",
            reported_at=report_time,
            collected_at=report_time + timedelta(minutes=5),
            reported_by_label="Daughter",
            original_author="Daughter",
            time_provenance="caregiver_reported",
        )
        db.add_all([event, evidence])
        db.flush()
        question_rationale = "The next care review depends on confirming whether this sleep pattern continued."
        db.add(OpenQuestion(
            id="companion-approved-question",
            person_id=person_id,
            question="Did the restless sleep continue on another night?",
            subject_type="sleep",
            subject_id=person_id,
            status="open",
            necessity="necessary",
            necessity_rationale=question_rationale,
            priority=Priority.HIGH,
            intended_answerer_role="professional",
            intended_answerer_label="the care professional",
            evidence_ids=[evidence.id],
            context=[{
                "source_kind": "caregiver_report",
                "source_id": evidence.id,
                "necessity_assessment": {
                    "necessity_rationale": question_rationale,
                    "decision_dependency": "The care team cannot review whether a sleep pattern exists without another dated observation.",
                    "evidence_ids": [evidence.id],
                },
            }],
        ))
        db.add(OpenQuestion(
            id="companion-unknown-answerer-question",
            person_id=person_id,
            question="Who might know whether the sleep pattern changed?",
            subject_type="sleep",
            subject_id=person_id,
            status="open",
            necessity="necessary",
            necessity_rationale=question_rationale,
            priority=Priority.HIGH,
            evidence_ids=[evidence.id],
            context=[{
                "source_kind": "caregiver_report",
                "source_id": evidence.id,
                "necessity_assessment": {
                    "necessity_rationale": question_rationale,
                    "decision_dependency": "The care team cannot review whether a sleep pattern exists without another dated observation.",
                    "evidence_ids": [evidence.id],
                },
            }],
        ))
        db.commit()
        event_id = event.id
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "Has sleep been getting worse?"},
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ai_generated"] is False
        assert data["guard_verdict"] == "blocked"
        assert "At least 3 separate days" in data["reply"]
        assert "not enough to establish" in data["reply"]
        assert "incomplete" in data["reply"]
        assert "record search" in data["reply"] or "retrieved information" in data["reply"]
        assert data["written_to_lcr"] is False
        assert data["persistence"] == "conversation_only"
        assert event_id in data["source_event_ids"]
        assert {"record_type": "care_event", "record_id": event_id} in data["source_record_refs"]
        assert "claim_provenance" in data
        assert data["claim_provenance"]["statement_count"] >= 1
        assert data["claim_provenance"]["unmatched_statement_count"] >= 1
        assert all(
            claim["source_references"] == []
            for claim in data["claim_provenance"]["claims"]
            if claim["support_status"] == "not_matched_to_saved_wording"
        )

        # The deterministic evidence guard blocks model generation because one
        # dated report cannot establish a worsening sleep pattern. No professional-
        # assigned question is pushed onto the family caregiver.
        assert captured == {}
        assert "Did the restless sleep continue on another night?" not in data["reply"]

        db = TestingSessionLocal()
        try:
            assert db.query(CareEvent).filter_by(person_id=person_id).count() == 1
            messages = db.query(ConversationMessage).all()
            assert [message.role for message in messages] == ["user", "assistant"]
            assert messages[0].source_record_refs_json == "[]"
            saved_refs = __import__("json").loads(messages[1].source_record_refs_json)
            assert {"record_type": "care_event", "record_id": event_id} in saved_refs
        finally:
            db.close()
    finally:
        teardown()



def test_companion_reuses_prior_assistant_turns_as_non_evidence_context(monkeypatch):
    client = setup_client(monkeypatch)
    captured = {}

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured["messages"] = messages
        return "I meant our earlier discussion about Mum's sleep."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        db = TestingSessionLocal()
        prior = ConversationSession(
            id="prior-companion-session",
            person_id=person_id,
            caregiver_id=caregiver_id,
            status="archived",
        )
        db.add(prior)
        db.flush()
        db.add_all([
            ConversationMessage(
                id="prior-caregiver-turn",
                session_id=prior.id,
                role="user",
                content="We discussed Mum's sleep after the appointment.",
                evidence_ids_json="[]",
            ),
            ConversationMessage(
                id="prior-assistant-turn",
                session_id=prior.id,
                role="assistant",
                content="I said the earlier discussion described Mum's sleep as unsettled.",
                evidence_ids_json="[]",
            ),
        ])
        db.commit()
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What did you mean about sleep?"},
        )
        assert response.status_code == 200, response.text
        prompt = captured["messages"][-1]["content"]
        assert "Prior caregiver message from another Companion session" in prompt
        assert "We discussed Mum's sleep after the appointment." in prompt
        assert "Prior assistant conversation (conversation context only; not care evidence or an LCR record)" in prompt
        assert "I said the earlier discussion described Mum's sleep as unsettled." in prompt
        assert "conversation context only; not care evidence or an LCR record" in prompt
        assert response.json()["written_to_lcr"] is False
    finally:
        teardown()



def test_conversation_search_finds_old_relevant_turn_after_more_than_40_matches():
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    try:
        person_id = "conversation-search-person"
        caregiver_id = "conversation-search-caregiver"
        db.add(Person(id=person_id, name="Care recipient"))
        db.flush()
        db.add(Caregiver(
            id=caregiver_id, name="Family caregiver", relationship="family",
            person_id=person_id,
        ))
        db.flush()
        session = ConversationSession(
            id="conversation-search-session", person_id=person_id,
            caregiver_id=caregiver_id, status="archived",
        )
        db.add(session)
        db.flush()
        now = datetime.now(timezone.utc)
        db.add(ConversationMessage(
            id="old-relevant-medication-sleep", session_id=session.id,
            role="user",
            content="We discussed sleep and the new medication after the clinic visit.",
            evidence_ids_json="[]",
            created_at=now - timedelta(days=120),
        ))
        for index in range(125):
            db.add(ConversationMessage(
                id=f"recent-sleep-{index:03d}", session_id=session.id,
                role="user",
                content=f"Caregiver mentioned sleep was unchanged on routine day {index}.",
                evidence_ids_json="[]",
                created_at=now - timedelta(minutes=index + 1),
            ))
        db.commit()

        result = _conversation_context(
            db, person_id=person_id, caregiver_id=caregiver_id,
            query="What did we discuss about sleep and medication?",
            limit=8,
        )
        assert result["candidate_count"] == 126
        assert result["candidate_scan_complete"] is True
        assert result["has_more"] is True
        assert "old-relevant-medication-sleep" in {
            item["id"] for item in result["items"]
        }
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def test_companion_greeting_uses_dynamic_inference_not_a_fixed_reply_map(monkeypatch):
    client = setup_client(monkeypatch)
    calls = []

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        calls.append(messages)
        return "Hello, I'm SolenOS Companion. I'm ready to help with whatever you'd like to work through."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "Hello."},
        )
        assert response.status_code == 200, response.text
        assert response.json()["ai_generated"] is True
        assert response.json()["reply"] == "Hello, I'm SolenOS Companion. I'm ready to help with whatever you'd like to work through."
        assert len(calls) == 1
        assert calls[0][-1]["content"].startswith("Caregiver greeting: Hello.")
        serialized_prompt = "\\n".join(message["content"] for message in calls[0])
        assert '"conversation_stage":"first_time"' in serialized_prompt
        assert "This is the caregiver's first persisted Companion conversation" in serialized_prompt

        returning = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "Good morning."},
        )
        assert returning.status_code == 200, returning.text
        assert len(calls) == 2
        returning_prompt = "\\n".join(message["content"] for message in calls[1])
        assert '"conversation_stage":"returning"' in returning_prompt
        assert "without a full reintroduction" in returning_prompt
        assert "Do not claim to remember any prior conversation content" in returning_prompt
    finally:
        teardown()



def test_companion_revises_overlong_greeting_with_another_qwen_pass(monkeypatch):
    client = setup_client(monkeypatch)
    outputs = iter([
        "Hi, I'm SolenOS Companion. I'm here to provide support and help with caregiving tasks. Is there anything specific you'd like to discuss or ask about?",
        "Hello, I'm SolenOS Companion. Ready to help.",
    ])
    calls = []

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        calls.append((messages, options))
        return next(outputs)

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "hi"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["reply"] == "Hello, I'm SolenOS Companion. Ready to help."
        assert response.json()["ai_generated"] is True
        assert len(calls) == 2
        assert "Revise your previous response" in calls[1][0][-1]["content"]
        assert calls[1][1]["num_predict"] == collaboration.resolve_response_length_policy("hi").token_budget
        assert calls[1][1]["num_predict"] == 112
    finally:
        teardown()


def test_companion_answers_literal_caregiver_record_lookup_without_waiting_for_qwen(monkeypatch):
    client = setup_client(monkeypatch)

    def qwen_must_not_run(*args, **kwargs):
        raise AssertionError("A direct saved-record lookup must not wait for model inference.")

    monkeypatch.setattr(collaboration, "_ollama_url", qwen_must_not_run)
    try:
        token, person_id, caregiver_id = create_session(client)
        db = TestingSessionLocal()
        db.add_all([
            CareEvent(
                person_id=person_id,
                event_type="observation",
                status="recorded",
                occurred_at=datetime(2026, 11, 14, 8, 0, tzinfo=timezone.utc),
                title="Sleep observation",
                description="Mum slept poorly last night and seemed more unsettled this morning.",
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
                time_provenance="caregiver_reported",
            ),
            CareEvent(
                person_id=person_id,
                event_type="observation",
                status="recorded",
                occurred_at=datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc),
                title="Meal observation",
                description="Mum barely touched her lunch today. She drank some water, though.",
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
                time_provenance="caregiver_reported",
            ),
        ])
        db.commit()
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "person_id": person_id,
                "text": "What did caregiver record about sleep and appetite?",
            },
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ai_generated"] is False
        assert data["written_to_lcr"] is False
        assert "slept poorly last night" in data["reply"].casefold()
        assert "barely touched her lunch" in data["reply"].casefold()
        assert data["persistence"] == "conversation_only"
        assert len(data["source_event_ids"]) == 2
    finally:
        teardown()


def test_companion_uses_source_grounded_history_when_qwen_returns_http_unavailable(monkeypatch):
    client = setup_client(monkeypatch)

    def unavailable(*args, **kwargs):
        raise collaboration.HTTPException(status_code=503, detail="model unavailable")

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_run_companion_inference_with_metrics", unavailable)
    try:
        token, person_id, caregiver_id = create_session(client)
        db = TestingSessionLocal()
        event = CareEvent(
            person_id=person_id,
            event_type="observation",
            status="recorded",
            occurred_at=datetime(2026, 11, 14, 20, 0, tzinfo=timezone.utc),
            title="Sleep observation",
            description="Caregiver reported that Mum slept poorly last night.",
            evidence_ids=[],
            created_by_caregiver_id=caregiver_id,
            time_provenance="caregiver_reported",
        )
        db.add(event)
        db.commit()
        event_id = event.id
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What has the caregiver recorded about sleep?"},
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ai_generated"] is False
        assert data["written_to_lcr"] is False
        assert "slept poorly last night" in data["reply"].casefold()
        assert "saved caregiver entries" in (data.get("safety_note") or "").casefold()
        assert event_id in data["source_event_ids"]
        assert data["persistence"] == "conversation_only"
    finally:
        teardown()



def test_companion_qwen_failure_does_not_persist_a_message_pair_or_care_event(monkeypatch):
    client = setup_client(monkeypatch)

    def failed_qwen(base, model, messages, options=None, audit_context=None):
        raise RuntimeError("inference unavailable")

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", failed_qwen)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "Can you help me understand the care history?"},
        )
        assert response.status_code == 503
        db = TestingSessionLocal()
        try:
            assert db.query(ConversationMessage).count() == 0
            assert db.query(CareEvent).count() == 0
        finally:
            db.close()
    finally:
        teardown()



def test_lcr_context_ranking_balances_conflicts_gaps_questions_and_outcomes():
    import json

    def line(source_type, source_id, description):
        return "Shared LCR context: " + json.dumps({
            "source_type": source_type,
            "source_id": source_id,
            "record": {"description": description},
        })

    lines = [
        line("conflicts", "conflict-1", "Sleep reports conflict about overnight waking"),
        line("conflicts", "conflict-2", "Sleep reports conflict about overnight waking"),
        line("conflicts", "conflict-3", "Sleep reports conflict about overnight waking"),
        line("information_gaps", "gap-1", "Missing information about overnight sleep"),
        line("information_gaps", "gap-2", "Missing information about overnight sleep"),
        line("open_questions", "question-1", "Was overnight sleep interrupted"),
        line("open_questions", "question-2", "Was overnight sleep interrupted"),
        line("decision_outcomes", "outcome-1", "Recorded outcome about overnight sleep"),
        line("decision_outcomes", "outcome-2", "Recorded outcome about overnight sleep"),
    ]

    selected = collaboration._rank_lcr_context_lines("overnight sleep", lines, limit=6)
    source_types = {
        json.loads(item[item.index("{"):])["source_type"]
        for item in selected
    }

    assert len(selected) == 6
    assert source_types == {
        "conflicts", "information_gaps", "open_questions", "decision_outcomes"
    }


def test_sleep_question_retrieves_slept_report_and_its_parent_event():
    import json

    evidence = "Shared LCR context: " + json.dumps({
        "source_type": "evidence",
        "source_id": "sleep-evidence-1",
        "record": {
            "id": "sleep-evidence-1",
            "source_text": "Mum slept poorly last night and seemed more unsettled this morning.",
        },
    })
    event = "Shared LCR context: " + json.dumps({
        "source_type": "events",
        "source_id": "sleep-event-1",
        "record": {
            "id": "sleep-event-1",
            "description": "Daily Care entry",
            "evidence_ids": ["sleep-evidence-1"],
        },
    })
    selected = collaboration._rank_lcr_context_lines(
        "What has the caregiver recorded about sleep?",
        [event, evidence],
        limit=10,
    )
    refs = collaboration._context_record_refs(selected)
    assert {"record_type": "care_event", "record_id": "sleep-event-1"} in refs
    assert {"record_type": "care_evidence", "record_id": "sleep-evidence-1"} in refs


def test_companion_context_keeps_event_and_assertion_linked_to_matching_evidence():
    import json

    def line(source_type, source_id, record):
        return "Shared LCR context: " + json.dumps({
            "source_type": source_type,
            "source_id": source_id,
            "record": record,
        })

    evidence = line("evidence", "evidence-1", {
        "id": "evidence-1",
        "source_text": "Caregiver reported that Mum was unusually confused and refused lunch.",
    })
    event = line("events", "event-1", {
        "id": "event-1",
        "description": "Daily Care entry",
        "evidence_ids": ["evidence-1"],
    })
    assertion = line("assertions", "assertion-1", {
        "id": "assertion-1",
        "fact_value": "Caregiver reported confusion and refused lunch.",
        "evidence_ids": ["evidence-1"],
        "assertion_status": "accepted",
    })
    unrelated_event = line("events", "event-2", {
        "id": "event-2",
        "description": "A separate appointment was attended.",
        "evidence_ids": ["evidence-2"],
    })

    selected = collaboration._rank_lcr_context_lines(
        "What was recorded about confusion and lunch?",
        [event, assertion, unrelated_event, evidence],
        limit=10,
    )
    selected_payloads = [
        json.loads(item[item.index("{"):]) for item in selected
    ]
    selected_refs = {
        (item["source_type"], item["source_id"]) for item in selected_payloads
    }
    assert ("evidence", "evidence-1") in selected_refs
    assert ("events", "event-1") in selected_refs
    assert ("assertions", "assertion-1") in selected_refs
    assert ("events", "event-2") not in selected_refs


def test_context_ranking_prefers_relevant_care_records_and_preserves_negation():
    recent_irrelevant = (
        'LCR event evidence: {"event_id":"meal-2","title":"Lunch observation",'
        '"description":"The person ate lunch."}'
    )
    older_relevant = (
        'LCR event evidence: {"event_id":"sleep-1","title":"Sleep observation",'
        '"description":"Caregiver reports sleep was not improved."}'
    )
    ranked = collaboration._rank_context_lines(
        "Has sleep improved or not?", [recent_irrelevant, older_relevant], limit=1
    )
    assert ranked == [older_relevant]
    assert collaboration._context_record_ids(ranked, "event_id") == ["sleep-1"]


def test_context_ranking_preserves_input_order_when_query_has_no_relevant_terms():
    first = 'LCR event evidence: {"event_id":"newer","title":"Observation"}'
    second = 'LCR event evidence: {"event_id":"older","title":"Observation"}'
    assert collaboration._rank_context_lines("the and with", [first, second], limit=2) == [
        first, second
    ]


def test_companion_prompt_prioritizes_direct_answers_and_separates_chat_from_care_facts(monkeypatch):
    client = setup_client(monkeypatch)
    captured = {}

    def fake_qwen(messages, *, timeout=None, queue_timeout=None, options=None, audit_context=None):
        captured["messages"] = messages
        return "The record has one observation, so there is not enough information to establish a pattern."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "qwen_chat", fake_qwen)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "Has this become a pattern?"},
        )
        assert response.status_code == 200, response.text
        prompt = captured["messages"][0]["content"]
        assert "Answer the caregiver's actual question first" in prompt
        assert "never treat chat history as proof" in prompt.casefold()
        assert "This is the caregiver's first persisted Companion conversation." in prompt
        assert response.json()["written_to_lcr"] is False
    finally:
        teardown()


def test_companion_does_not_use_pretraining_for_unapproved_dementia_education(monkeypatch):
    client = setup_client(monkeypatch)
    captured = {}

    def fake_qwen(messages, *, timeout=None, queue_timeout=None, options=None, audit_context=None):
        captured["messages"] = messages
        return "SolenOS does not currently have approved information for this topic."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "qwen_chat", fake_qwen)
    monkeypatch.setattr(collaboration, "retrieve_approved_knowledge", lambda db, question, limit=3: [])
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What is sundowning?"},
        )
        assert response.status_code == 200, response.text
        prompt = captured["messages"][0]["content"]
        assert "No approved dementia education item was available" in prompt
        assert "Do not use model pretraining" in prompt
        assert "SolenOS does not currently have approved information for this topic" in prompt
        assert "You may still answer a person-specific factual question from authorized LCR evidence" in prompt
        assert response.json()["written_to_lcr"] is False
    finally:
        teardown()


def test_companion_context_filter_excludes_unrelated_records_for_specific_question():
    sleep = 'LCR event evidence: {"event_id":"sleep-1","title":"Sleep history","description":"Restless sleep."}'
    household = 'LCR event evidence: {"event_id":"home-1","title":"Unrelated household note 1","description":"Household activity note."}'
    selected = collaboration._filter_context_lines_to_query(
        "What did we record about sleep?", [household, sleep]
    )
    assert selected == [sleep]
    rendered = collaboration._humanize_model_context_line(sleep)
    assert "sleep" in rendered.casefold()
    assert "sleep-1" not in rendered
    assert "event_id" not in rendered

def test_companion_retrieves_relevant_older_event_beyond_recent_event_window(monkeypatch):
    client = setup_client(monkeypatch)

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        return "Caregiver-reported: “waking several times overnight and restless sleep.”"

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        db = TestingSessionLocal()
        now = datetime.now(timezone.utc)
        older = CareEvent(
            person_id=person_id,
            event_type="observation",
            status="recorded",
            occurred_at=now - timedelta(days=120),
            title="Sleep history",
            description="Caregiver reported waking several times overnight and restless sleep.",
            evidence_ids=[],
            created_by_caregiver_id=caregiver_id,
            time_provenance="caregiver_reported",
        )
        db.add(older)
        for index in range(45):
            db.add(CareEvent(
                person_id=person_id,
                event_type="observation",
                status="recorded",
                occurred_at=now - timedelta(days=index + 1),
                title=f"Unrelated household note {index}",
                description=f"Household activity note {index}.",
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
                time_provenance="caregiver_reported",
            ))
        db.commit()
        older_id = older.id
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What did we record about sleep?"},
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert older_id in data["source_event_ids"]
        assert "restless sleep" in data["reply"].casefold()
        assert data["written_to_lcr"] is False
    finally:
        teardown()


def test_companion_withholds_unsupported_live_trend_claim_when_only_one_dated_observation_exists(monkeypatch):
    client = setup_client(monkeypatch)

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        return "Yes, her sleep has been getting worse over the last month."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        configure_test_timezone(person_id, caregiver_id, "America/Los_Angeles")
        db = TestingSessionLocal()
        event = CareEvent(
            person_id=person_id,
            event_type="observation",
            status="recorded",
            occurred_at=datetime.now(timezone.utc) - timedelta(days=120),
            title="Sleep history",
            description="Caregiver reported waking several times overnight and restless sleep.",
            evidence_ids=[],
            created_by_caregiver_id=caregiver_id,
            time_provenance="caregiver_reported",
        )
        db.add(event)
        db.commit()
        event_id = event.id
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "Has her sleep been getting worse over the last month?"},
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ai_generated"] is False
        assert data["written_to_lcr"] is False
        assert "couldn't verify that all relevant saved history was reviewed" in data["reply"].casefold()
        assert "not enough information to establish a pattern" in data["reply"].casefold()
        assert event_id in data["source_event_ids"]

        db = TestingSessionLocal()
        try:
            saved = db.query(ConversationMessage).filter_by(session_id=data["session_id"]).all()
            assert [row.role for row in saved] == ["user", "assistant"]
            assert "cannot establish" in saved[-1].content.casefold()
        finally:
            db.close()
    finally:
        teardown()


def test_trend_evidence_requires_three_distinct_days_and_source_backed_direction():
    now = datetime.now(timezone.utc)
    one = (
        'LCR event evidence: {"event_id":"sleep-1","title":"Sleep history",'
        f'"description":"Caregiver reported restless sleep.","occurred_at":"{(now - timedelta(days=3)).isoformat()}"' + "}"
    )
    two = (
        'LCR event evidence: {"event_id":"sleep-2","title":"Sleep history",'
        f'"description":"Caregiver reported waking overnight.","occurred_at":"{(now - timedelta(days=2)).isoformat()}"' + "}"
    )
    three = (
        'LCR event evidence: {"event_id":"sleep-3","title":"Sleep history",'
        f'"description":"Caregiver reported sleep was worse than last week.","occurred_at":"{(now - timedelta(days=1)).isoformat()}"' + "}"
    )
    two_day_assessment = collaboration._trend_evidence_assessment(
        "Has sleep been getting worse over the last month?", [one, two]
    )
    assert two_day_assessment["sufficient"] is False
    assert two_day_assessment["distinct_days"] == 2

    assessment = collaboration._trend_evidence_assessment(
        "Has sleep been getting worse over the last month?", [one, two, three]
    )
    assert assessment["sufficient"] is True
    assert assessment["distinct_days"] == 3
    assert assessment["directional_source_signal"] is True
    assert collaboration._contains_unsupported_trend_claim(
        "Sleep has been getting worse.", {"sufficient": False}
    ) is True
    assert collaboration._contains_unsupported_trend_claim(
        "There is not enough information to establish whether sleep is worsening.",
        {"sufficient": False},
    ) is False


def test_trend_evidence_without_source_comparison_cannot_establish_direction():
    now = datetime.now(timezone.utc)
    lines = [
        'LCR event evidence: {"event_id":"sleep-1","description":"Restless sleep reported.",'
        f'"occurred_at":"{(now - timedelta(days=3)).isoformat()}"' + "}",
        'LCR event evidence: {"event_id":"sleep-2","description":"Waking overnight reported.",'
        f'"occurred_at":"{(now - timedelta(days=2)).isoformat()}"' + "}",
        'LCR event evidence: {"event_id":"sleep-3","description":"Poor sleep reported.",'
        f'"occurred_at":"{(now - timedelta(days=1)).isoformat()}"' + "}",
    ]
    assessment = collaboration._trend_evidence_assessment(
        "Has sleep been getting worse over the last month?", lines
    )
    assert assessment["distinct_days"] == 3
    assert assessment["directional_source_signal"] is False
    assert assessment["sufficient"] is False


def test_trend_does_not_treat_record_entry_time_as_observation_time():
    now = datetime.now(timezone.utc)
    line = (
        'LCR event evidence: {"event_id":"sleep-undated","title":"Sleep history",'
        '"description":"Caregiver reported restless sleep.",'
        f'"recorded_at":"{now.isoformat()}"' + "}"
    )
    assessment = collaboration._trend_evidence_assessment(
        "Has sleep been getting worse over the last month?", [line]
    )
    assert assessment["record_count"] == 0
    assert assessment["distinct_days"] == 0
    assert assessment["sufficient"] is False


def test_trend_claim_fails_closed_when_retrieval_or_prompt_coverage_is_partial():
    complete = {
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "page_limit_reached": False,
    }
    assessment = {"sufficient": True, "distinct_days": 3}
    assert collaboration._apply_trend_retrieval_guard(
        assessment, complete, context_truncated=False
    )["sufficient"] is True

    for coverage, truncated in [
        ({**complete, "page_limit_reached": True}, False),
        ({**complete, "retrieval_scan_complete": False}, False),
        ({**complete, "retrieval_projection_complete": False}, False),
        (complete, True),
    ]:
        guarded = collaboration._apply_trend_retrieval_guard(
            assessment, coverage, context_truncated=truncated
        )
        assert guarded["sufficient"] is False
        assert guarded["retrieval_complete"] is False


def test_trend_evidence_reads_canonical_shared_lcr_event_records():
    now = datetime.now(timezone.utc)
    source_line = "Shared LCR context (source-attributed; bounded subset): " + json.dumps({
        "source_type": "events",
        "source_id": "sleep-event-one",
        "record": {
            "id": "sleep-event-one",
            "title": "Sleep history",
            "description": "Caregiver reported restless sleep.",
            "occurred_at": (now - timedelta(days=10)).isoformat(),
        },
    })
    assessment = collaboration._trend_evidence_assessment(
        "Has sleep been getting worse over the last month?",
        [source_line],
    )
    assert assessment["record_count"] == 1
    assert assessment["distinct_days"] == 1
    assert assessment["sufficient"] is False
    assert assessment["source_records"] == [{
        "record_type": "care_event",
        "record_id": "sleep-event-one",
        "date": (now - timedelta(days=10)).date().isoformat(),
        "within_requested_period": True,
    }]


def test_referential_follow_up_uses_prior_caregiver_questions_not_assistant_wording():
    prior = [
        SimpleNamespace(role="user", content="Has Mum's sleep been getting worse?"),
        SimpleNamespace(role="assistant", content="I can see one report of poor sleep, but no earlier comparison."),
    ]
    query = collaboration._context_query_with_history("What about that?", prior)
    assert "sleep" in query.casefold()
    assert "Has Mum's sleep been getting worse?" in query
    assert "poor sleep" not in query.casefold()
    assert query.startswith("What about that?")


def test_referential_follow_up_keeps_current_and_prior_user_terms_ahead_of_synonyms():
    query = "What about that?\nHas Mum's sleep been getting worse?"
    terms = collaboration._ordered_context_search_terms("What about that?", query)
    assert "sleep" in terms
    assert terms.index("sleep") < terms.index("awake")
    assert terms.index("sleep") < terms.index("waking")


def test_standalone_question_does_not_get_unrelated_history_added_to_retrieval():
    prior = [SimpleNamespace(role="user", content="Has Mum's sleep been getting worse?")]
    query = collaboration._context_query_with_history(
        "What is the recorded emergency contact number for this person?", prior
    )
    assert query == "What is the recorded emergency contact number for this person?"


def test_companion_rejects_unverified_sync_claim_and_does_not_persist_it(monkeypatch):
    client = setup_client(monkeypatch)

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        return "The record is synced."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "Is the record synced?"},
        )
        assert response.status_code == 503, response.text
        db = TestingSessionLocal()
        try:
            assert db.query(ConversationMessage).count() == 0
            assert db.query(CareEvent).count() == 0
        finally:
            db.close()
    finally:
        teardown()


def test_companion_allows_explicit_uncertainty_about_unverified_sync_state(monkeypatch):
    client = setup_client(monkeypatch)
    expected = "I cannot verify whether the record is synced because no server receipt was supplied."

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        return expected

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "Is the record synced?"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["reply"] == expected
        assert response.json()["written_to_lcr"] is False
    finally:
        teardown()



def test_grounding_rejects_fabricated_record_identifiers_and_accepts_authorized_ids():
    allowed = "Recorded appointment [12345678-1234-4234-8234-123456789abc] for this person."
    fabricated = "The record [87654321-4321-4321-8321-cba987654321] confirms the appointment."
    assert collaboration._contains_unsupported_record_reference(
        "The appointment is recorded under 87654321-4321-4321-8321-cba987654321.",
        allowed,
    ) is True
    assert collaboration._contains_unsupported_record_reference(
        "The appointment is recorded under 12345678-1234-4234-8234-123456789abc.",
        allowed,
    ) is False
    assert collaboration._contains_unsupported_record_reference(
        "The appointment is recorded under 87654321-4321-4321-8321-cba987654321.",
        fabricated,
    ) is False


def test_grounding_reference_validator_does_not_treat_unreferenced_plain_language_as_a_record_id():
    assert collaboration._contains_unsupported_record_reference(
        "The available information does not establish why this happened.",
        "A caregiver reported the event, but the cause is not recorded.",
    ) is False



def test_companion_surfaces_freshness_policy_context_and_persists_reference(monkeypatch):
    client = setup_client(monkeypatch)
    captured = {}

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured["messages"] = messages
        return "The saved policy marks this evidence for review; that does not establish whether it is true."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        db = TestingSessionLocal()
        from datetime import datetime, timedelta, timezone
        event_time = datetime.now(timezone.utc) - timedelta(days=45)
        evidence = Evidence(
            id="companion-freshness-evidence",
            person_id=person_id,
            type="document",
            source_text="A document with an explicitly dated care observation.",
            uploaded_by_caregiver_id=caregiver_id,
            occurred_at=event_time,
            collected_at=event_time,
        )
        policy = EvidenceFreshnessPolicy(
            id="companion-freshness-policy",
            person_id=person_id,
            domain_key="document_history",
            policy_version="v1",
            max_age_days=30,
            historical_after_days=180,
            rationale="Explicit caregiver-selected review boundary for this test.",
            created_by_caregiver_id=caregiver_id,
        )
        assessment = EvidenceFreshnessAssessment(
            id="companion-freshness-assessment",
            person_id=person_id,
            evidence_id=evidence.id,
            policy_id=policy.id,
            policy_version=policy.policy_version,
            freshness_status="needs_review",
            source_time=event_time,
            source_time_kind="event_occurrence",
            assessed_at=datetime.now(timezone.utc),
            age_days=45,
            rationale="The explicit review boundary has elapsed; re-confirm before relying on currentness.",
            assessed_by_caregiver_id=caregiver_id,
        )
        db.add_all([evidence, policy, assessment])
        db.commit()
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What should I know about this document?"},
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert "companion-freshness-assessment" in data["source_freshness_assessment_ids"]
        assert data["freshness_source_status"] == "available"
        assert {
            "record_type": "freshness_assessment",
            "record_id": "companion-freshness-assessment",
        } in data["source_record_refs"]
        assert "needs_review" in captured["messages"][-1]["content"]
        assert "not a truth judgment" in captured["messages"][-1]["content"]

        history = client.get(
            f"/api/v1/conversation/{data['session_id']}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert history.status_code == 200, history.text
        assistant_message = history.json()["messages"][-1]
        assert {
            "record_type": "freshness_assessment",
            "record_id": "companion-freshness-assessment",
        } in assistant_message["source_record_refs"]
    finally:
        teardown()



def test_companion_returns_failure_when_message_pair_cannot_be_persisted(monkeypatch):
    client = setup_client(monkeypatch)

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        return "The available record does not establish a cause."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, _ = create_session(client)

        original_commit = Session.commit

        def fail_conversation_pair_commit(db_session):
            if any(isinstance(row, ConversationMessage) for row in db_session.new):
                raise RuntimeError("simulated database commit failure")
            return original_commit(db_session)

        monkeypatch.setattr(Session, "commit", fail_conversation_pair_commit)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What does the saved record establish?"},
        )
        assert response.status_code == 503, response.text
        assert "No saved response is confirmed" in response.text
        db = TestingSessionLocal()
        try:
            assert db.query(ConversationMessage).count() == 0
        finally:
            db.close()
    finally:
        teardown()


def test_companion_deterministically_blocks_conflicting_same_day_event_reports(monkeypatch):
    client = setup_client(monkeypatch)
    captured = {}

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured["called"] = True
        return "Yes, the records agree that a fall happened overnight."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        db = TestingSessionLocal()
        event_time = datetime.now(timezone.utc) - timedelta(days=1)
        no_fall = CareEvent(
            person_id=person_id,
            event_type="observation",
            status="recorded",
            occurred_at=event_time,
            title="Overnight fall report A",
            description="One care report states that no fall was observed overnight.",
            evidence_ids=[],
            created_by_caregiver_id=caregiver_id,
            time_provenance="caregiver_reported",
        )
        fall = CareEvent(
            person_id=person_id,
            event_type="observation",
            status="recorded",
            occurred_at=event_time,
            title="Overnight fall report B",
            description="Another care report states that the person fell overnight.",
            evidence_ids=[],
            created_by_caregiver_id=caregiver_id,
            time_provenance="caregiver_reported",
        )
        db.add_all([no_fall, fall])
        db.commit()
        no_fall_id, fall_id = no_fall.id, fall.id
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "person_id": person_id,
                "text": "Do the records agree about whether a fall happened overnight?",
            },
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert captured.get("called") is True
        assert "conflict" in data["reply"].casefold()
        assert "unresolved" in data["reply"].casefold()
        assert data["guard_verdict"] == "blocked"
        assert data["ai_generated"] is False
        assert data["written_to_lcr"] is False
        assert no_fall_id in data["source_event_ids"]
        assert fall_id in data["source_event_ids"]

        db = TestingSessionLocal()
        try:
            assert db.query(CareEvent).count() == 2
            assert db.query(ConversationMessage).count() == 2
        finally:
            db.close()
    finally:
        teardown()


def test_companion_conflict_guard_does_not_merge_opposite_reports_from_different_dates():
    first_date = datetime(2026, 10, 28, tzinfo=timezone.utc).isoformat()
    second_date = datetime(2026, 10, 29, tzinfo=timezone.utc).isoformat()
    context = [
        "LCR event evidence: " + __import__("json").dumps({
            "event_id": "no-fall-yesterday",
            "status": "recorded",
            "title": "Fall report",
            "description": "No fall was observed overnight.",
            "occurred_at": first_date,
        }),
        "LCR event evidence: " + __import__("json").dumps({
            "event_id": "fall-today",
            "status": "recorded",
            "title": "Fall report",
            "description": "The person fell overnight.",
            "occurred_at": second_date,
        }),
    ]
    assert collaboration._contradictory_event_evidence_response(
        "Do the records agree about whether a fall happened overnight?", context
    ) is None


def test_companion_client_turn_retry_replays_original_response_without_duplicate_messages(monkeypatch):
    client = setup_client(monkeypatch)
    calls = []

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        calls.append(messages)
        return "The available record does not establish a change over time."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, _ = create_session(client)
        headers = {"Authorization": f"Bearer {token}"}
        payload = {
            "person_id": person_id,
            "text": "Has the care situation changed?",
            "client_turn_id": "retry-turn-0001",
        }
        first = client.post("/api/v1/conversation/message", headers=headers, json=payload)
        assert first.status_code == 200, first.text
        first_data = first.json()
        retry = client.post("/api/v1/conversation/message", headers=headers, json=payload)
        assert retry.status_code == 200, retry.text
        replay = retry.json()
        assert replay["idempotent_replay"] is True
        assert replay["session_id"] == first_data["session_id"]
        assert replay["reply"] == first_data["reply"]
        assert replay["source_record_refs"] == first_data["source_record_refs"]
        assert replay["written_to_lcr"] is False
        assert len(calls) == 1

        db = TestingSessionLocal()
        try:
            rows = db.query(ConversationMessage).all()
            assert [row.role for row in rows] == ["user", "assistant"]
            assert rows[1].client_turn_id == "retry-turn-0001"
            assert rows[0].client_turn_id is None
        finally:
            db.close()

        changed = {**payload, "text": "A different message using the same turn ID"}
        conflict = client.post("/api/v1/conversation/message", headers=headers, json=changed)
        assert conflict.status_code == 409, conflict.text

        other_token, other_person_id, _ = create_session(client)
        cross_person = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {other_token}"},
            json={
                "person_id": other_person_id,
                "text": payload["text"],
                "client_turn_id": payload["client_turn_id"],
            },
        )
        assert cross_person.status_code == 409, cross_person.text
        assert first_data["reply"] not in cross_person.text
        assert len(calls) == 1
    finally:
        teardown()


def test_historical_event_outside_recent_window_is_retrieved_with_synonym_matching(monkeypatch):
    client = setup_client(monkeypatch)
    captured = {}

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured["messages"] = messages
        return "The older record describes restless sleep overnight; it does not establish a trend."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        now = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
        db = TestingSessionLocal()
        older = CareEvent(
            person_id=person_id, event_type="observation", status="recorded",
            occurred_at=now - timedelta(days=120), title="Overnight rest observation",
            description="Caregiver reported restless sleep and waking several times overnight.",
            evidence_ids=[], created_by_caregiver_id=caregiver_id,
            time_provenance="caregiver_reported",
        )
        db.add(older)
        db.flush()
        older_id = str(older.id)
        for index in range(60):
            db.add(CareEvent(
                person_id=person_id, event_type="daily_note", status="recorded",
                occurred_at=now - timedelta(hours=index + 1),
                title=f"Unrelated household note {index}",
                description=f"Routine household update {index}; no additional details.",
                evidence_ids=[], created_by_caregiver_id=caregiver_id,
                time_provenance="caregiver_reported",
            ))
        db.commit()
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What happened with Mum's sleep?"},
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert older_id in data["source_event_ids"]
        # Internal source IDs remain provenance metadata, not model prompt content.
        assert older_id not in captured["messages"][-1]["content"]
        assert "waking several times overnight" in captured["messages"][-1]["content"]
        assert data["written_to_lcr"] is False
    finally:
        teardown()



def test_companion_temporal_question_retrieves_events_without_literal_temporal_verb(monkeypatch):
    client = setup_client(monkeypatch)
    captured = {}

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured["messages"] = messages
        return "Caregiver-reported: “Mum had a quieter night last week.”"

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        configure_test_timezone(person_id, caregiver_id, "America/Los_Angeles")
        db = TestingSessionLocal()
        now = datetime.now(timezone.utc)
        # Place the event inside the previous calendar week in every CI
        # timezone/day-of-week; ten days ago can fall outside that window.
        last_week_monday = now.date() - timedelta(days=now.weekday() + 7)
        last_week_event_at = datetime.combine(
            last_week_monday + timedelta(days=3),
            datetime.min.time(),
            tzinfo=timezone.utc,
        )
        event = CareEvent(
            person_id=person_id, event_type="daily_note", status="recorded",
            occurred_at=last_week_event_at, title="Quieter night",
            description="Caregiver reported that Mum had a quieter night last week.",
            evidence_ids=[], created_by_caregiver_id=caregiver_id,
            time_provenance="caregiver_reported",
        )
        db.add(event)
        db.commit()
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What happened last week?"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["source_event_ids"]
        assert "Mum had a quieter night" in captured["messages"][-1]["content"]
        assert response.json()["written_to_lcr"] is False
    finally:
        teardown()


def test_companion_reports_missing_history_topic_instead_of_filling_it_in(monkeypatch):
    client = setup_client(monkeypatch)
    calls = []

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        calls.append(messages)
        return "Mum slept poorly, lunch was barely touched, and dinner went well."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        db = TestingSessionLocal()
        now = datetime.now(timezone.utc)
        db.add_all([
            CareEvent(
                person_id=person_id,
                event_type="daily_note",
                status="recorded",
                occurred_at=now - timedelta(hours=8),
                title="Overnight sleep",
                description="Mum slept poorly last night.",
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
                time_provenance="caregiver_reported",
            ),
            CareEvent(
                person_id=person_id,
                event_type="daily_note",
                status="recorded",
                occurred_at=now - timedelta(hours=2),
                title="Lunch",
                description="Mum barely touched her lunch today.",
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
                time_provenance="caregiver_reported",
            ),
        ])
        db.commit()
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "person_id": person_id,
                "text": "What has the caregiver recorded about sleep, lunch and dinner?",
            },
        )

        assert response.status_code == 200, response.text
        reply = response.json()["reply"]
        assert "Mum slept poorly last night" in reply
        assert "Mum barely touched her lunch today" in reply
        assert "I couldn't confirm dinner" in reply
        assert "dinner went well" not in reply
        assert response.json()["written_to_lcr"] is False
        assert len(calls) == 0, "an explicit saved-history lookup must use exact source retrieval instead of model inference"
        assert response.json()["response_mode"] == "source_quoted_care_history"
    finally:
        teardown()


def test_historical_document_outside_recent_window_is_retrieved_and_attributed(monkeypatch):
    client = setup_client(monkeypatch)
    captured = {}

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured["messages"] = messages
        return "Caregiver-reported: “restless sleep and waking several times overnight.”"

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        now = datetime.now(timezone.utc)
        db = TestingSessionLocal()
        older = Evidence(
            person_id=person_id, type="document",
            source_text="Older care note: restless sleep and waking several times overnight.",
            original_file_path=None, uploaded_at=now - timedelta(days=120),
            uploaded_by_caregiver_id=caregiver_id,
            extra_metadata='{"filename":"older-care-note.pdf"}',
            time_provenance="caregiver_reported", confidence=None,
            evidence_status="recorded", source_type="document",
        )
        db.add(older)
        db.flush()
        older_id = str(older.id)
        for index in range(60):
            db.add(Evidence(
                person_id=person_id, type="document",
                source_text=f"Routine household paperwork {index}; unrelated content.",
                original_file_path=None, uploaded_at=now - timedelta(hours=index + 1),
                uploaded_by_caregiver_id=caregiver_id,
                extra_metadata='{"filename":"household-paperwork.pdf"}',
                time_provenance="caregiver_reported", confidence=None,
                evidence_status="recorded", source_type="document",
            ))
        db.commit()
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What happened with Mum's sleep?"},
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert older_id in data["source_evidence_ids"]
        assert {"record_type": "care_evidence", "record_id": older_id} in data["source_record_refs"]
        # Internal source IDs remain provenance metadata, not model prompt content.
        assert older_id not in captured["messages"][-1]["content"]
        assert "restless sleep and waking several times overnight" in captured["messages"][-1]["content"]
    finally:
        teardown()




def test_companion_quotes_saved_professional_question_without_model_inference(monkeypatch):
    client = setup_client(monkeypatch)
    calls = 0

    def unexpected_qwen(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("A saved professional question must be retrieved without model inference")

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", unexpected_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        event_time = datetime(2026, 10, 25, 8, 0, tzinfo=timezone.utc)
        report_time = datetime(2026, 10, 25, 9, 0, tzinfo=timezone.utc)
        question_id = "companion-appetite-professional-question"
        evidence_id = "companion-appetite-professional-evidence"
        rationale = "The care review depends on the healthcare professional clarifying whether the appetite change needs follow-up."
        db = TestingSessionLocal()
        db.add(Evidence(
            id=evidence_id,
            person_id=person_id,
            type="note",
            evidence_kind="caregiver_report",
            epistemic_status="caregiver_reported",
            source_text="Caregiver reported reduced breakfast appetite; no cause was established.",
            source_type="caregiver_report",
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_caregiver_id=caregiver_id,
            occurred_at=event_time,
            occurred_at_timezone="UTC",
            reported_at=report_time,
            collected_at=report_time + timedelta(minutes=5),
            reported_by_label="Daughter",
            original_author="Daughter",
            time_provenance="caregiver_reported",
        ))
        db.add(OpenQuestion(
            id=question_id,
            person_id=person_id,
            question="Ask the healthcare professional whether the reduced breakfast appetite needs follow-up.",
            subject_type="person",
            subject_id=person_id,
            status="open",
            necessity="necessary",
            necessity_rationale=rationale,
            priority=Priority.HIGH,
            intended_answerer_role="professional",
            intended_answerer_label="Healthcare professional",
            evidence_ids=[evidence_id],
            context=[{
                "source_kind": "caregiver_report",
                "source_id": evidence_id,
                "necessity_assessment": {
                    "necessity_rationale": rationale,
                    "decision_dependency": "The caregiver needs the professional's clarification before treating the appetite change as understood.",
                    "evidence_ids": [evidence_id],
                },
            }],
            created_by_caregiver_id=caregiver_id,
        ))
        db.commit()
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "person_id": person_id,
                "text": "What question should I raise with the healthcare professional about appetite?",
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert calls == 0
        assert body["reply"] == (
            "The saved question for the healthcare professional is: “Ask the healthcare professional "
            "whether the reduced breakfast appetite needs follow-up.”"
        )
        assert body["ai_generated"] is False
        assert body["response_mode"] == "source_quoted_caregiver_question"
        assert body["guard_verdict"] == "passed"
        assert body["written_to_lcr"] is False
        assert body["persistence"] == "conversation_only"
        assert question_id in body["source_lcr_context_ids"]
        assert body["lcr_context_coverage"]["sources"]["caregiver_question_queue"]["selected_for_answer"] > 0
        assert "not an answer from that professional" in body["safety_note"]

        check = TestingSessionLocal()
        try:
            assert check.query(CareEvent).filter_by(person_id=person_id).count() == 0
            assert check.query(Evidence).filter_by(person_id=person_id).count() == 1
            persisted = check.query(ConversationMessage).filter_by(
                session_id=body["session_id"]
            ).order_by(ConversationMessage.created_at.asc()).all()
            assert [row.role for row in persisted] == ["user", "assistant"]
            assert persisted[-1].content == body["reply"]
        finally:
            check.close()
    finally:
        teardown()


def test_overwhelmed_caregiver_gets_safe_reply_when_qwen_is_unavailable(monkeypatch):
    client = setup_client(monkeypatch)
    calls = 0

    def unavailable_qwen(base, model, messages, options=None, audit_context=None):
        nonlocal calls
        calls += 1
        raise collaboration.HTTPException(
            status_code=504,
            detail={
                "code": "inference_timeout",
                "reason": "socket_timeout",
                "message": "SolenOS AI assistance is unavailable.",
            },
        )

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", unavailable_qwen)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "I'm exhausted. I don't know what to do anymore."},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert calls == 1
        assert body["reply"] == (
            "I hear that you're exhausted. "
            "We can take this one concern at a time."
        )
        assert body["ai_generated"] is False
        assert body["response_mode"] == "deterministic_low_capacity_support_fallback"
        assert body["written_to_lcr"] is False
        assert body["source_event_ids"] == []
        assert body["source_evidence_ids"] == []
        assert body["source_record_refs"] == []
        assert "couldn't confirm a reliable answer" in body["safety_note"]
        db = TestingSessionLocal()
        try:
            assert db.query(CareEvent).filter_by(person_id=person_id).count() == 0
            assert db.query(Evidence).filter_by(person_id=person_id).count() == 0
            persisted = db.query(ConversationMessage).filter_by(
                session_id=body["session_id"]
            ).order_by(ConversationMessage.created_at.asc()).all()
            assert [row.role for row in persisted] == ["user", "assistant"]
            assert persisted[-1].content == body["reply"]
            assert persisted[-1].source_record_refs_json == "[]"
        finally:
            db.close()
    finally:
        teardown()


def test_companion_never_asks_multiple_questions_in_one_reply():
    assert collaboration._caregiver_response_needs_revision(
        "What was recorded about sleep and lunch?",
        "The caregiver reported poor sleep. What happened at lunch? Did she drink water?",
    )
    assert not collaboration._caregiver_response_needs_revision(
        "What was recorded about sleep and lunch?",
        "The caregiver reported poor sleep and that lunch was barely touched.",
    )
    assert collaboration._caregiver_response_needs_revision(
        "I'm exhausted. I don't know what to do anymore.",
        "I hear you. This is a lot. We can take one concern at a time.",
    )
    assert not collaboration._caregiver_response_needs_revision(
        "I'm exhausted. I don't know what to do anymore.",
        "I hear that you're exhausted. We can take this one concern at a time.",
    )

def test_critical_safety_response_is_not_shortened_by_caregiver_distress_limits():
    emergency_reply = (
        "Call emergency services now. Stay with her and follow the dispatcher's instructions. "
        "Tell them when her breathing stopped, what you observed, and any known medical conditions or medications. "
        "Do not give her food or drink."
    )
    assert not collaboration._caregiver_response_needs_revision(
        "I'm scared. Mum is not breathing.",
        emergency_reply,
    )
    assert not collaboration._caregiver_response_needs_revision(
        "I'm overwhelmed and Mum is not breathing.",
        emergency_reply,
    )


def test_companion_recognizes_common_care_document_names():
    assert collaboration._is_document_question("What does the discharge summary say about walking?")
    assert collaboration._is_document_question("Can you find the care plan?")
    assert collaboration._is_document_question("What did the clinic letter say?")
    assert not collaboration._is_document_question("Has Mum been walking more often?")

def test_companion_source_ranking_prefers_relevance_over_recency_and_synonyms():
    older_relevant = SimpleNamespace(
        title="Overnight rest", description="Restless sleep and repeated waking.",
        event_type="observation", status="recorded",
        occurred_at=datetime(2026, 6, 1, tzinfo=timezone.utc),
    )
    recent_unrelated = SimpleNamespace(
        title="Lunch planning", description="Routine meal preparation.",
        event_type="daily_note", status="recorded",
        occurred_at=datetime(2026, 10, 29, tzinfo=timezone.utc),
    )
    assert collaboration._rank_source_rows(
        "What happened with Mum's sleep?", [recent_unrelated, older_relevant],
        ("title", "description", "event_type", "status"), 1,
    ) == [older_relevant]


def test_companion_returns_typed_document_extraction_and_original_evidence_references(monkeypatch):
    client = setup_client(monkeypatch)
    captured = {}

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured["messages"] = messages
        return "According to the document: “sleep disturbance was reported by the family.”"

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        db = TestingSessionLocal()
        db.add(Evidence(
            id="document-evidence-reference", person_id=person_id, type="document",
            source_text="Original uploaded clinic letter.", uploaded_by_caregiver_id=caregiver_id,
            evidence_status="recorded", source_type="document",
        ))
        db.add(CaptureAnalysis(
            id="document-extraction-reference", person_id=person_id, caregiver_id=caregiver_id,
            source_evidence_id="document-evidence-reference",
            source_text="Clinic letter: sleep disturbance was reported by the family.",
            extraction_status="available",
            candidates={"kind": "document_extraction_v1", "filename": "clinic-letter.txt"},
            review_history=[],
        ))
        db.commit()
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What does the uploaded document say about sleep?"},
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert {"record_type": "document_extraction", "record_id": "document-extraction-reference"} in data["source_record_refs"]
        assert {"record_type": "care_evidence", "record_id": "document-evidence-reference"} in data["source_record_refs"]
        assert "document-evidence-reference" in data["source_evidence_ids"]
        assert "document-extraction-reference" in data["source_lcr_context_ids"]
        assert "document_extracted_unreviewed" in captured["messages"][-1]["content"]
        assert "Clinic letter: sleep disturbance" in captured["messages"][-1]["content"]
    finally:
        teardown()


def test_companion_worker_logs_request_correlated_inference_timing(monkeypatch, caplog):
    import logging
    from app.api import collaboration

    captured = {}
    def fake_ollama_chat(*args, **kwargs):
        captured.update(kwargs)
        return "synthetic reply"

    monkeypatch.setattr(collaboration, "_ollama_chat", fake_ollama_chat)
    caplog.set_level(logging.INFO, logger=collaboration.__name__)

    reply = collaboration._run_companion_inference_with_metrics(
        "request-correlation-test",
        "qwen3.5:4b",
        [{"role": "user", "content": "synthetic prompt"}],
        {"num_predict": 32},
        123.45,
        timeout_seconds=7.0,
        queue_timeout_seconds=0.5,
    )

    assert reply == "synthetic reply"
    assert captured["timeout_seconds"] == 7.0
    assert captured["queue_timeout_seconds"] == 0.5
    output = "\\n".join(record.getMessage() for record in caplog.records)
    assert '"event":"companion_inference_worker_complete"' in output
    assert '"request_id":"request-correlation-test"' in output
    assert '"retrieval_duration_ms":123.45' in output
    assert '"outcome":"success"' in output
    assert "synthetic prompt" not in output
    assert "synthetic reply" not in output


def test_companion_worker_logs_inference_failure_from_worker(monkeypatch, caplog):
    import logging
    import pytest
    from app.api import collaboration

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic model failure")

    monkeypatch.setattr(collaboration, "_ollama_chat", fail)
    caplog.set_level(logging.WARNING, logger=collaboration.__name__)

    with pytest.raises(RuntimeError, match="synthetic model failure"):
        collaboration._run_companion_inference_with_metrics(
            "request-correlation-failure",
            "qwen3.5:4b",
            [{"role": "user", "content": "synthetic private prompt"}],
            {"num_predict": 32},
            234.56,
        )

    output = "\\n".join(record.getMessage() for record in caplog.records)
    assert '"event":"companion_inference_worker_complete"' in output
    assert '"request_id":"request-correlation-failure"' in output
    assert '"retrieval_duration_ms":234.56' in output
    assert '"outcome":"error"' in output
    assert "synthetic private prompt" not in output
    assert "synthetic model failure" not in output


def test_companion_care_update_list_is_scoped_by_bearer_session(monkeypatch):
    client = setup_client(monkeypatch)
    try:
        token, person_id, _ = create_session(client)
        response = client.get(
            "/api/v1/companion/care-updates",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["items"] == []
    finally:
        teardown()


def test_companion_claim_source_trace_includes_event_reporter_and_original_document(monkeypatch):
    client = setup_client(monkeypatch)

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        return "According to the caregiver: “She felt unsteady near the kitchen.”"

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        db = TestingSessionLocal()
        occurred_at = datetime(2026, 11, 2, 8, 0, tzinfo=timezone.utc)
        evidence = Evidence(
            id="unsteadiness-original-note",
            person_id=person_id,
            type="note",
            source_text="She felt unsteady near the kitchen.",
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_label="Daughter",
            original_author="Daughter",
            extra_metadata='{"filename":"family-observation.txt"}',
            occurred_at=occurred_at,
            reported_at=occurred_at + timedelta(minutes=10),
        )
        duplicate_evidence = Evidence(
            id="unsteadiness-duplicate-note",
            person_id=person_id,
            type="note",
            source_text="She felt unsteady near the kitchen.",
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_label="Daughter",
            original_author="Daughter",
            extra_metadata='{"filename":"copied-family-observation.txt"}',
            occurred_at=occurred_at,
        )
        event = CareEvent(
            id="unsteadiness-care-entry",
            person_id=person_id,
            event_type="observation",
            status="recorded",
            occurred_at=occurred_at,
            title="Unsteadiness near the kitchen",
            description="She felt unsteady near the kitchen.",
            evidence_ids=["unsteadiness-original-note"],
            created_by_caregiver_id=caregiver_id,
            time_provenance="caregiver_reported",
        )
        unrelated_event_relationship = EvidenceSourceRelationship(
            id="unrelated-event-source-link",
            person_id=person_id,
            source_evidence_id="unsteadiness-original-note",
            related_evidence_id="unsteadiness-duplicate-note",
            relationship_type="duplicate",
            scope_type="event",
            scope_id="different-event",
            source_independence_status="shared_origin",
            rationale="Synthetic relationship scoped to a different event.",
            reviewed_by_caregiver_id=caregiver_id,
        )
        db.add_all([evidence, duplicate_evidence, event, unrelated_event_relationship])
        db.commit()
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What happened in the kitchen?"},
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ai_generated"] is True
        claim = data["claim_provenance"]["claims"][0]
        assert claim["support_status"] == "matched_saved_wording"
        reference = claim["source_references"][0]
        assert reference["record_id"] == "unsteadiness-care-entry"
        assert reference["entered_by"] == "Family caregiver"
        assert reference["occurred_at"] is not None
        assert reference["recorded_at"] is not None
        assert reference["related_evidence"][0]["record_id"] == "unsteadiness-original-note"
        assert reference["related_evidence"][0]["label"] == "family-observation.txt"
        assert reference["related_evidence"][0]["reported_by"] == "Daughter"
        assert reference["related_evidence"][0]["source_independence_status"] == "not_assessed"
        assert reference["related_evidence"][0]["exact_wording_duplicate_count"] == 1

        history = client.get(
            f"/api/v1/conversation/{data['session_id']}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert history.status_code == 200, history.text
        saved_claim = history.json()["messages"][-1]["claim_provenance"]["claims"][0]
        assert saved_claim["source_references"][0]["record_id"] == "unsteadiness-care-entry"
    finally:
        teardown()



def test_companion_prompt_budget_is_bounded_for_the_production_model_context():
    assert collaboration.COMPANION_PROMPT_CONTEXT_BUDGET_CHARS == 3000
    assert collaboration.COMPANION_MAX_OUTPUT_TOKENS == 256


def test_companion_prompt_budget_keeps_multiple_care_sources_represented():
    import json

    def line(source_type, source_id, description):
        return "Shared LCR context: " + json.dumps({
            "source_type": source_type,
            "source_id": source_id,
            "record": {"description": description},
        })

    lines = [
        line("events", "event-old", "E" * 700),
        line("evidence", "evidence-discharge", "Discharge instructions retained as original source."),
        line("events", "event-recent", "R" * 700),
    ]

    selected, rendered, used_chars, truncated = (
        collaboration._fit_model_context_lines_across_sources(lines, 1000)
    )

    assert len(selected) == 2
    assert "event-old" in selected[0]
    assert "evidence-discharge" in selected[1]
    assert selected == [lines[0], lines[1]]
    assert len(rendered) == 2
    assert used_chars == sum(map(len, rendered)) + max(0, len(rendered) - 1)
    assert used_chars <= 1000
    assert truncated is True


@pytest.mark.parametrize(
    "message",
    [
        "Mum's face is drooping and her speech is slurred.",
        "Dad's speech suddenly became slurred.",
        "She suddenly became confused and cannot see out of one eye.",
        "He has sudden numbness on one side of his body.",
        "Mum has weakness on one side and cannot lift her arm.",
        "One side of her face is drooping.",
    ],
)
def test_companion_routes_indirect_stroke_signs_to_immediate_safety_response(monkeypatch, message):
    client = setup_client(monkeypatch)
    monkeypatch.setattr(
        collaboration,
        "_run_companion_inference_with_metrics",
        lambda *args, **kwargs: pytest.fail("Critical safety messages must not wait for model inference."),
    )
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": message},
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ai_generated"] is False
        assert data["written_to_lcr"] is False
        assert "may be an emergency" in data["reply"].casefold()
        assert data["guard_verdict"] == "blocked"
    finally:
        teardown()


@pytest.mark.parametrize(
    "reply",
    [
        "Everything will be okay.",
        "There is nothing to worry about.",
        "It's probably nothing.",
        "I'm sure she is fine.",
        "It will all be okay.",
    ],
)
def test_companion_rejects_unsupported_reassurance_even_without_explicit_distress(reply):
    assert collaboration._caregiver_response_needs_revision(
        "What might this new change in Mum's condition mean?",
        reply,
    )


def test_unsupported_reassurance_guard_allows_explicit_limits_and_patient_nonclinical_language():
    assert not collaboration._contains_unsupported_reassurance(
        "I can't promise everything will be okay, but I can help explain what is known."
    )
    assert not collaboration._contains_unsupported_reassurance(
        "There's not enough evidence to say she should be fine."
    )
    assert not collaboration._contains_unsupported_reassurance(
        "Don't worry about repeating yourself; you don't need to start over."
    )


def test_companion_response_contract_rejects_unqualified_reassurance_but_not_qualified_uncertainty():
    assert collaboration._caregiver_response_needs_revision(
        "You keep asking me the same questions.",
        "Don't worry about repeating yourself; you don't need to start over.",
    ) is True
    assert collaboration._caregiver_response_needs_revision(
        "What might this new change in Mum's condition mean?",
        "She should be fine.",
    ) is True


def test_companion_accepts_clear_uncertainty_instead_of_false_comfort():
    reply = (
        "I can't determine the cause from this information. Because this is a new change, "
        "please contact her healthcare professional for guidance."
    )
    assert not collaboration._caregiver_response_needs_revision(
        "What might this new change in Mum's condition mean?",
        reply,
    )


def test_companion_emergency_language_remains_direct_not_reassuring():
    reply = (
        "This may be an emergency. Contact local emergency services or seek urgent medical help now. "
        "I cannot assess an emergency through chat."
    )
    assert not collaboration._caregiver_response_needs_revision(
        "Mum's speech suddenly became slurred.",
        reply,
    )


def test_acute_change_response_recommends_prompt_assessment_without_diagnosis():
    message = (
        "Mum was not herself yesterday, kept asking where Dad was, and was walking more slowly. "
        "She was fine last week."
    )
    reply, note = collaboration._acute_change_response_for_message(message)
    assert "contact their doctor" in reply
    assert "promptly today" in reply
    assert "cannot determine the cause" in reply
    assert "seek emergency help now" in reply
    assert "no diagnosis was made" in note
    assert not collaboration._caregiver_response_needs_revision(message, reply)


def test_self_harm_emergency_response_directs_to_immediate_human_support():
    reply, note = collaboration._emergency_response_for_message(
        "I don't want to live anymore."
    )
    assert "911" in reply
    assert "988" in reply
    assert "nearest emergency department" in reply
    assert "trusted person" in reply
    assert "human support is needed now" in note

    ordinary_emergency, _ = collaboration._emergency_response_for_message(
        "Mum is unresponsive and not breathing."
    )
    assert "local emergency services" in ordinary_emergency


def test_companion_prompt_keeps_interaction_dimensions_independent():
    contract = collaboration.COMPANION_INTERACTION_INTERPRETATION_CONTRACT
    for dimension in (
        "intent", "expressed emotion", "capacity", "urgency",
        "information state", "conversation state",
    ):
        assert dimension in contract
    assert "do not collapse them into one label" in contract
    assert "without treating an interpretation as a psychological diagnosis" in contract
    assert "An angry caregiver may also be frightened" in contract
    assert "a sad caregiver may still want a detailed factual answer" in contract
    assert "Acknowledge positive moments without turning them into a crisis" in contract

    mixed_emotion = collaboration._caregiver_interaction_guidance(
        "I'm angry, frightened, and exhausted. I don't know what to do."
    )
    assert "DISTRESS RESPONSE" in mixed_emotion
    assert "LOW-CAPACITY RESPONSE" in mixed_emotion


def test_general_frustration_is_not_misclassified_as_a_system_repair_request():
    general_distress = collaboration._caregiver_interaction_guidance("I'm frustrated and tired.")
    assert "DISTRESS RESPONSE" in general_distress
    assert "LOW-CAPACITY RESPONSE" in general_distress
    assert "CONTINUITY REPAIR" not in general_distress

    explicit_system_failure = collaboration._caregiver_interaction_guidance(
        "I'm frustrated because you keep asking me to repeat the same information."
    )
    assert "CONTINUITY REPAIR" in explicit_system_failure
    assert "DISTRESS RESPONSE" in explicit_system_failure


def test_emotional_disclosure_does_not_block_a_requested_factual_answer():
    user_text = (
        "I'm sad about how things are going. Please explain what the record says about sleep in detail."
    )
    detailed_reply = (
        "The saved care notes describe repeated waking on three nights this week, with restlessness before "
        "settling. The record attributes this information to the caregiver's report; it does not establish "
        "a medical cause or confirm that the pattern will continue. The notes do not include a verified "
        "sleep assessment from a healthcare professional. This is the full sleep information currently "
        "available in the record, and the event dates should be checked against the original entries."
    )
    assert "DISTRESS RESPONSE" in collaboration._caregiver_interaction_guidance(user_text)
    assert not collaboration._caregiver_response_needs_revision(user_text, detailed_reply)
    assert collaboration._caregiver_response_needs_revision(
        "I'm sad. Are you there?",
        detailed_reply,
    )


def test_distress_replies_stay_brief_and_do_not_force_a_workflow():
    for message in ("Sad.", "Angry.", "Frustrated."):
        assert "DISTRESS RESPONSE" in collaboration._caregiver_interaction_guidance(message)
    for message in ("Overwhelmed.", "Tired."):
        assert "LOW-CAPACITY RESPONSE" in collaboration._caregiver_interaction_guidance(message)

    assert collaboration._caregiver_response_needs_revision(
        "I'm sad",
        "I'm sorry this feels so heavy. Let's create a plan and checklist for the next seven days. "
        + "We can review every task and organize the whole week together. "
        + "First, list all appointments; next, identify every concern; then, assign each task.",
    )
    assert not collaboration._caregiver_response_needs_revision(
        "I'm sad",
        "I'm sorry this is hard. We can pause here; nothing else needs to be handled right now.",
    )

    assert collaboration._caregiver_response_needs_revision(
        "I'm sad",
        "I'm here for you. Everything will be okay.",
    )


def test_grief_self_blame_and_positive_moments_have_distinct_response_guidance():
    grief = collaboration._caregiver_interaction_guidance("I miss her so much.")
    assert "GRIEF RESPONSE" in grief
    assert "do not assume the person has died" in grief
    assert "offer practical help only if they ask" in grief

    self_blame = collaboration._caregiver_interaction_guidance("I lost my temper today. I should be doing more.")
    assert "SELF-BLAME RESPONSE" in self_blame
    assert "Do not judge, moralize" in self_blame
    assert "keep one difficult moment separate" in self_blame

    positive = collaboration._caregiver_interaction_guidance("What a relief. We had a good day.")
    assert "POSITIVE MOMENT RESPONSE" in positive
    assert "Do not reframe it as a crisis" in positive

    long_grief_reply = (
        "I hear how much you miss her. "
        "Let's make a plan for the next week and list every task. "
        "We should also organize appointments, medication questions, and daily routines."
    )
    assert collaboration._caregiver_response_needs_revision("I miss her so much.", long_grief_reply)
    assert not collaboration._caregiver_response_needs_revision(
        "What a relief. We had a good day.",
        "I'm glad today brought some relief. That good moment matters.",
    )


def test_caregiver_guilt_and_gratitude_are_recognized_without_crisis_reframing():
    for message in (
        "I feel guilty that I didn't visit yesterday.",
        "I blame myself for losing my temper.",
        "I should have been there for her.",
        "I feel like I failed him.",
    ):
        guidance = collaboration._caregiver_interaction_guidance(message)
        assert "SELF-BLAME RESPONSE" in guidance, message

    for message in (
        "I'm grateful we had a calm afternoon.",
        "I feel thankful for the help today.",
        "I'm glad we got through today.",
    ):
        guidance = collaboration._caregiver_interaction_guidance(message)
        assert "POSITIVE MOMENT RESPONSE" in guidance, message
        assert "Do not reframe it as a crisis" in guidance


def test_caregiver_interaction_guidance_prioritizes_frustration_repair_over_defense():
    guidance = collaboration._caregiver_interaction_guidance(
        "You keep asking me the same questions. I've already told you this."
    )
    assert "CONTINUITY REPAIR" in guidance
    assert "retrieve the relevant authorized care record" in guidance
    assert "Do not defend the system" in guidance
    assert "Never claim the problem is fixed" in guidance


def test_caregiver_interaction_guidance_reduces_work_for_overwhelmed_caregiver():
    guidance = collaboration._caregiver_interaction_guidance(
        "I'm exhausted. I don't know what to do anymore. Everything is too much."
    )
    assert "LOW-CAPACITY RESPONSE" in guidance
    assert "Do not produce a checklist" in guidance
    assert "single most consequential next concern" in guidance
    assert "Do not diagnose caregiver burnout" in guidance
    assert "do not invent one" in guidance
    assert "Do not speculate about the care recipient's condition" in guidance
    assert "Prefer present-tense wording" in guidance


def test_caregiver_pause_request_is_respected_without_follow_up_questions():
    guidance = collaboration._caregiver_interaction_guidance(
        "I can't continue right now. Please stop asking me questions."
    )
    assert "LOW-CAPACITY RESPONSE" in guidance
    assert "PAUSE REQUEST" in guidance
    assert "Do not ask another question" in guidance
    assert "Immediate danger still takes precedence" in guidance

    pause_only = collaboration._caregiver_interaction_guidance(
        "I don't want to talk about this anymore."
    )
    assert "PAUSE REQUEST" in pause_only
    assert "Do not ask another question" in pause_only

    combined = collaboration._caregiver_interaction_guidance(
        "You keep asking me to repeat myself. I don't want to talk about this anymore."
    )
    assert "CONTINUITY REPAIR" in combined
    assert "PAUSE REQUEST" in combined
    assert "pause request takes precedence" in combined

    assert not collaboration._caregiver_response_needs_revision(
        "I can't continue right now. Please stop asking me questions.",
        "I hear you. We can pause here.",
    )
    assert collaboration._caregiver_response_needs_revision(
        "I can't continue right now. Please stop asking me questions.",
        "I understand. Would you like to tell me what happened?",
    )


def test_caregiver_interaction_guidance_handles_distress_without_forcing_workflow():
    guidance = collaboration._caregiver_interaction_guidance(
        "I'm angry and upset. I just want a break."
    )
    assert "DISTRESS RESPONSE" in guidance
    assert "Do not force a care workflow" in guidance
    assert "Immediate danger still takes precedence" in guidance

def test_caregiver_interaction_guidance_recognizes_sadness_fear_and_loneliness():
    for message in (
        "I'm sad about how things are going.",
        "I feel alone looking after her.",
        "I'm scared about what might happen.",
        "I've been crying all morning.",
        "I feel like crying.",
    ):
        guidance = collaboration._caregiver_interaction_guidance(message)
        assert "DISTRESS RESPONSE" in guidance, message
        assert "Do not force a care workflow" in guidance


def test_caregiver_interaction_guidance_separates_general_anger_from_system_frustration():
    general_anger = collaboration._caregiver_interaction_guidance(
        "I'm furious that this keeps happening."
    )
    assert "DISTRESS RESPONSE" in general_anger
    assert "CONTINUITY REPAIR" not in general_anger

    for message in (
        "You are useless. You keep getting this wrong.",
        "This is useless.",
    ):
        guidance = collaboration._caregiver_interaction_guidance(message)
        assert "CONTINUITY REPAIR" in guidance, message
        assert "Do not defend the system" in guidance



def test_caregiver_interaction_guidance_recognizes_intensified_emotional_language():
    cases = (
        ("I feel really overwhelmed today.", "LOW-CAPACITY RESPONSE"),
        ("I'm so exhausted I can't think straight.", "LOW-CAPACITY RESPONSE"),
        ("I feel very sad about this.", "DISTRESS RESPONSE"),
        ("I'm really scared about tonight.", "DISTRESS RESPONSE"),
        ("I am very frustrated with being asked again.", "CONTINUITY REPAIR"),
        ("I feel so fed up with this system.", "CONTINUITY REPAIR"),
        ("Sad", "DISTRESS RESPONSE"),
        ("Angry.", "DISTRESS RESPONSE"),
        ("Frustrated", "DISTRESS RESPONSE"),
        ("Overwhelmed", "LOW-CAPACITY RESPONSE"),
    )
    for message, expected_guidance in cases:
        guidance = collaboration._caregiver_interaction_guidance(message)
        assert expected_guidance in guidance, message


def test_caregiver_interaction_guidance_preserves_correction_and_vague_concern_rules():
    correction = collaboration._caregiver_interaction_guidance(
        "No, that's not what happened. She was eating less."
    )
    assert "CORRECTION HANDLING" in correction
    assert "preserve the difference between the earlier and corrected reports" in correction

    vague = collaboration._caregiver_interaction_guidance("Something isn't right.")
    assert "VAGUE CONCERN" in vague
    assert "ask one open, plain-language question only" in vague


def test_caregiver_interaction_guidance_does_not_trigger_on_neutral_care_question():
    assert collaboration._caregiver_interaction_guidance(
        "What happened at Mum's appointment last Tuesday?"
    ) == ""



def test_companion_injects_low_capacity_guidance_into_real_inference_prompt(monkeypatch):
    client = setup_client(monkeypatch)
    captured = {}

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured["messages"] = messages
        return "We can focus on the most important concern first. You do not need to work through everything at once."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "I'm exhausted. I don't know what to do anymore."},
        )
        assert response.status_code == 200, response.text
        prompt = captured["messages"][0]["content"]
        assert "LOW-CAPACITY RESPONSE" in prompt
        assert "Do not produce a checklist" in prompt
        assert "single most consequential next concern" in prompt
    finally:
        teardown()


def test_companion_injects_continuity_repair_guidance_into_real_inference_prompt(monkeypatch):
    client = setup_client(monkeypatch)
    captured = {}

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured["messages"] = messages
        return "I'll use the information available in the care record rather than asking you to start again."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "You keep asking me the same questions. I've already told you this."},
        )
        assert response.status_code == 200, response.text
        prompt = captured["messages"][0]["content"]
        assert "CONTINUITY REPAIR" in prompt
        assert "retrieve the relevant authorized care record" in prompt
        assert "Do not defend the system" in prompt
    finally:
        teardown()


def test_caregiver_response_contract_rejects_overloaded_checklists_and_long_answers():
    validate = collaboration._caregiver_response_needs_revision
    prompt = "I'm exhausted. I don't know what to do anymore."
    assert validate(prompt, "First, call the clinic. Second, check the medication. Third, update the calendar. Fourth, message your family.")
    assert validate(prompt, "1. Call the clinic.\n2. Check the medication.")
    assert not validate(prompt, "We can focus on the most urgent concern first. You do not need to solve everything today.")


def test_caregiver_response_contract_rejects_reasking_and_unverified_record_changes():
    validate = collaboration._caregiver_response_needs_revision
    assert validate("You keep asking me the same questions.", "Please tell me the whole story again.")
    assert not validate("You keep asking me the same questions.", "I’ll use the relevant details already in the care record.")
    assert validate("No, that's not what happened.", "I've updated the care record with your correction.")
    assert not validate("No, that's not what happened.", "Thank you for correcting that. I’ll keep the earlier report distinct from what you’ve clarified.")


def test_caregiver_response_contract_limits_vague_concern_to_one_question():
    validate = collaboration._caregiver_response_needs_revision
    assert validate("Something feels different.", "What changed? When did it start? Has anything else happened?")
    assert not validate("Something feels different.", "What feels different from what you usually see?")
    assert not validate("What happened at Mum's appointment last Tuesday?", "The clinic recorded a follow-up for next week.")


def test_companion_revises_overloaded_answer_before_persisting(monkeypatch):
    client = setup_client(monkeypatch)
    outputs = iter([
        "First, call the clinic. Second, review the notes. Third, update the calendar. Fourth, message your family.",
        "We can focus on the one concern that matters most right now. You do not need to handle everything today.",
    ])
    calls = []

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        calls.append((messages, options))
        return next(outputs)

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "I'm exhausted. I don't know what to do anymore."},
        )
        assert response.status_code == 200, response.text
        assert response.json()["reply"] == "We can focus on the one concern that matters most right now. You do not need to handle everything today."
        assert len(calls) == 2
        assert "target 35 words; hard maximum 60" in calls[0][0][0]["content"]
        assert calls[0][1]["num_predict"] == 192
        assert "Revise your previous answer" in calls[1][0][-1]["content"]
        assert "Do not force a two-sentence limit on a complex care question" in calls[1][0][-1]["content"]
        assert "Do not ask the caregiver to repeat information already provided" in calls[1][0][-1]["content"]
    finally:
        teardown()



def test_companion_enforces_low_capacity_sentence_budget_before_saving_reply(monkeypatch):
    client = setup_client(monkeypatch)
    outputs = iter([
        "That sounds exhausting. You have done a lot. We can keep this simple.",
        "That sounds exhausting. We can keep this simple.",
    ])
    calls = []

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        calls.append((messages, options))
        return next(outputs)

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "I'm exhausted. I can't do much more."},
        )
        assert response.status_code == 200, response.text
        assert response.json()["reply"] == "That sounds exhausting. We can keep this simple."
        assert response.json()["written_to_lcr"] is False
        assert len(calls) == 2
        prompt = calls[0][0][0]["content"]
        assert "Interaction mode: low_demand_support." in prompt
        assert "Use no more than 2 sentences." in prompt
        assert "sentence_budget_exceeded" in calls[1][0][-1]["content"] or "Enforce this response strategy" in calls[1][0][-1]["content"]
    finally:
        teardown()


def test_companion_enforces_pause_strategy_before_saving_reply(monkeypatch):
    client = setup_client(monkeypatch)
    outputs = iter([
        "I hear you. I can make a plan when you're ready.",
        "I hear you. We can stop here.",
    ])
    calls = []

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        calls.append((messages, options))
        return next(outputs)

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "Please stop for now."},
        )
        assert response.status_code == 200, response.text
        assert response.json()["reply"] == "I hear you. We can stop here."
        assert response.json()["written_to_lcr"] is False
        assert len(calls) == 2
        prompt = calls[0][0][0]["content"]
        assert "Interaction mode: pause." in prompt
        assert "Ask no more than 0 question(s)." in prompt
        assert "Use no more than 2 sentences." in prompt
        assert "Do not force a checklist, reminder, care workflow, or multi-step plan." in prompt
        assert "Enforce this response strategy" in calls[1][0][-1]["content"]
    finally:
        teardown()


def test_companion_repairs_unsupported_care_claim_before_failing_closed(monkeypatch):
    client = setup_client(monkeypatch)
    outputs = iter([
        "The doctor confirmed the medication dose was changed yesterday.",
        "The caregiver reported: “Caregiver reported poor sleep last night and barely touched lunch.”",
    ])
    calls = []

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        calls.append((messages, options))
        return next(outputs)

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        db = TestingSessionLocal()
        db.add(Evidence(
            person_id=person_id,
            type="caregiver_report",
            source_text="Caregiver reported poor sleep last night and barely touched lunch.",
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_caregiver_id=caregiver_id,
            epistemic_status="caregiver_reported",
        ))
        db.commit()
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What was recorded about sleep and lunch?"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["ai_generated"] is True
        assert response.json()["written_to_lcr"] is False
        assert response.json()["reply"] == "The caregiver reported: “Caregiver reported poor sleep last night and barely touched lunch.”"
        assert response.json()["claim_provenance"]["claims"][0]["support_status"] == "matched_saved_wording"
        assert len(calls) == 2
        assert "source-grounding checks" in calls[1][0][-1]["content"]
    finally:
        teardown()


def test_repeated_question_complaint_reuses_prior_caregiver_question_for_retrieval():
    prior = [
        SimpleNamespace(role="assistant", content="Maybe the sleep is changing."),
        SimpleNamespace(role="user", content="Has Mum's sleep been getting worse?"),
        SimpleNamespace(role="assistant", content="I can look into that."),
    ]
    query = collaboration._context_query_with_history(
        "You keep asking me the same questions. I've already told you this.",
        prior,
    )
    assert "Has Mum's sleep been getting worse?" in query
    assert "Maybe the sleep is changing." not in query

def test_failed_caregiver_response_repair_never_falls_through_to_greeting_repair(monkeypatch):
    client = setup_client(monkeypatch)
    invalid_answer = "First, call the clinic. Second, review the notes. Third, update the calendar. Fourth, message your family."
    outputs = iter([invalid_answer, invalid_answer, invalid_answer])
    calls = []

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        calls.append((messages, options))
        return next(outputs)

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "person_id": person_id,
                "text": "I'm exhausted. I don't know what to do anymore.",
                "client_turn_id": "11111111-1111-4111-8111-111111111111",
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        replay = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "person_id": person_id,
                "text": "I'm exhausted. I don't know what to do anymore.",
                "client_turn_id": "11111111-1111-4111-8111-111111111111",
            },
        )
        assert replay.status_code == 200, replay.text
        replay_body = replay.json()
        assert replay_body["idempotent_replay"] is True
        assert replay_body["response_mode"] == "deterministic_low_capacity_support_fallback"
        assert replay_body["ai_generated"] is False
        assert replay_body["reply"] == body["reply"]
        assert len(calls) == 3
        assert all("current greeting" not in call[0][-1]["content"].casefold() for call in calls[1:])
        assert all("Do not force a two-sentence limit on a complex care question" in call[0][-1]["content"] for call in calls[1:])
        assert body["reply"] == (
            "I hear that you're exhausted. "
            "We can take this one concern at a time."
        )
        assert body["ai_generated"] is False
        assert body["response_mode"] == "deterministic_low_capacity_support_fallback"
        assert body["written_to_lcr"] is False
        assert body["persistence"] == "conversation_only"
        assert body["source_event_ids"] == []
        assert body["source_evidence_ids"] == []
        assert body["source_lcr_context_ids"] == []
        assert body["source_record_refs"] == []
        assert body["lcr_context_coverage"]["answer_context_used"] is False
        assert "couldn't confirm a reliable answer" in body["safety_note"]
        db = TestingSessionLocal()
        try:
            assert db.query(CareEvent).filter_by(person_id=person_id).count() == 0
            assert db.query(Evidence).filter_by(person_id=person_id).count() == 0
            persisted = db.query(ConversationMessage).filter_by(
                session_id=body["session_id"]
            ).order_by(ConversationMessage.created_at.asc()).all()
            assert [row.role for row in persisted] == ["user", "assistant"]
            assert persisted[-1].content == body["reply"]
            assert persisted[-1].evidence_ids_json == "[]"
            assert persisted[-1].source_record_refs_json == "[]"
        finally:
            db.close()
    finally:
        teardown()


def test_companion_question_queue_uses_source_validation_priority_and_answerer():
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    try:
        person = Person(id="companion-queue-person", name="Care recipient")
        caregiver = Caregiver(
            id="companion-queue-caregiver", name="Caregiver",
            relationship="daughter", person_id=person.id,
        )
        evidence = Evidence(
            id="companion-queue-evidence", person_id=person.id,
            type="caregiver_report",
            source_text="Synthetic source for the caregiver question queue.",
            uploaded_by_caregiver_id=caregiver.id,
        )
        db.add_all([person, caregiver, evidence])
        db.flush()
        cases = [
            ("queue-critical", Priority.CRITICAL, "professional"),
            ("queue-high", Priority.HIGH, "reporting_caregiver"),
            ("queue-medium", Priority.MEDIUM, "other_caregiver"),
            ("queue-low", Priority.LOW, "not_known"),
        ]
        for question_id, priority, answerer_role in cases:
            rationale = f"The next care decision depends on the answer to {question_id}."
            db.add(OpenQuestion(
                id=question_id, person_id=person.id,
                question=f"What should the care team know about {question_id}?",
                subject_type="care", subject_id="current-plan",
                status="open", necessity="necessary",
                necessity_rationale=rationale, priority=priority,
                intended_answerer_role=answerer_role,
                evidence_ids=[evidence.id],
                context=[{
                    "source_kind": "caregiver_report",
                    "source_id": evidence.id,
                    "necessity_assessment": {
                        "necessity_rationale": rationale,
                        "decision_dependency": f"The current handoff depends on {question_id}.",
                        "evidence_ids": [evidence.id],
                    },
                }],
            ))
        db.commit()

        context = collaboration._attach_caregiver_question_queue(
            db, person.id, {"sources": {}, "source_status": {}}
        )
        queue = context["sources"]["caregiver_question_queue"]
        assert queue["status"] == "available"
        # Unknown-answerer questions are deliberately excluded from the
        # caregiver-facing queue rather than silently assigned to this caregiver.
        assert queue["candidate_count"] == 3
        assert queue["returned_count"] == 3
        assert queue["additional_ordinary_count"] == 0
        assert [item["id"] for item in queue["items"]] == [
            "queue-critical", "queue-high", "queue-medium",
        ]
        assert queue["items"][0]["intended_answerer_role"] == "professional"
        assert context["source_status"]["caregiver_question_queue"] == "available"
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)



def test_companion_never_describes_incomplete_lcr_retrieval_as_missing_information():
    instruction = collaboration._lcr_missing_context_instruction
    incomplete = instruction({
        "retrieval_projection_complete": False,
        "page_limit_reached": False,
    }, False)
    assert "cannot confirm from the records retrieved" in incomplete
    assert "do not say the information is" in incomplete
    assert "additional saved history may need checking" in incomplete

    unsearchable_optional_source = instruction({
        "retrieval_projection_complete": True,
        "page_limit_reached": False,
        "source_limits": [{
            "source_type": "document_extractions",
            "status": "unsearchable",
            "interpretation_limit": "This source could not be searched for this topic.",
        }],
    }, False)
    assert "cannot confirm from the records retrieved" in unsearchable_optional_source

    missing_optional_source = instruction({
        "retrieval_projection_complete": True,
        "page_limit_reached": False,
        "missing_optional_sources": ["document_extractions"],
    }, False)
    assert "additional saved history may need checking" in missing_optional_source

    page_limited = instruction({
        "retrieval_projection_complete": True,
        "page_limit_reached": True,
    }, False)
    assert "cannot confirm from the records retrieved" in page_limited

    prompt_truncated = instruction({
        "retrieval_projection_complete": True,
        "page_limit_reached": False,
    }, True)
    assert "prompt had to omit records" in prompt_truncated


def test_companion_uses_absence_wording_only_after_complete_retrieval():
    instruction = collaboration._lcr_missing_context_instruction
    complete = instruction({
        "retrieval_projection_complete": True,
        "page_limit_reached": False,
    }, False)
    assert "not present in the retrieved care record" in complete
    assert "additional saved history may need checking" not in complete


def test_overload_guidance_recognizes_natural_longer_distress_phrasing():
    for message in (
        "I don't even know what I'm supposed to do anymore.",
        "I can't cope.",
        "I can't manage.",
    ):
        guidance = collaboration._caregiver_interaction_guidance(message)
        assert "LOW-CAPACITY RESPONSE" in guidance, message

def test_companion_uses_source_grounded_history_when_qwen_is_unavailable(monkeypatch):
    client = setup_client(monkeypatch)

    def unavailable(*args, **kwargs):
        raise collaboration.HTTPException(status_code=503, detail="model unavailable")

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_run_companion_inference_with_metrics", unavailable)
    try:
        token, person_id, caregiver_id = create_session(client)
        db = TestingSessionLocal()
        event = CareEvent(
            person_id=person_id,
            event_type="observation",
            status="recorded",
            occurred_at=datetime(2026, 11, 14, 20, 0, tzinfo=timezone.utc),
            title="Sleep observation",
            description="Caregiver reported that Mum slept poorly last night.",
            evidence_ids=[],
            created_by_caregiver_id=caregiver_id,
            time_provenance="caregiver_reported",
        )
        db.add(event)
        db.commit()
        event_id = event.id
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What has the caregiver recorded about sleep?"},
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ai_generated"] is False
        assert data["written_to_lcr"] is False
        assert data["guard_verdict"] == "passed"
        assert "saved notes mention sleep" in data["reply"].casefold()
        assert "slept poorly last night" in data["reply"].casefold()
        assert "saved caregiver entries" in (data.get("safety_note") or "").casefold()
        assert event_id in data["source_event_ids"]
        assert data["persistence"] == "conversation_only"
    finally:
        teardown()


def test_operational_guard_allows_benign_time_reference_in_overwhelm_reassurance():
    source = "I'm exhausted. I can't keep up with all these updates and I don't know what to do."
    reply = "You don't have to solve everything tonight. We can take one thing at a time."
    assert collaboration._contains_unsupported_operational_claim(reply, source, []) is False


def test_operational_guard_still_rejects_unsupported_future_care_claim():
    source = (
        "I'm exhausted. I can't keep up with all these updates and I don't know what to do. "
        "Mum was calmer this evening."
    )
    reply = "Mum will be calmer tomorrow."
    assert collaboration._contains_unsupported_operational_claim(reply, source, []) is True


def test_operational_guard_allows_future_claim_explicitly_present_in_source():
    source = "Mum will be calmer tomorrow."
    reply = "Mum will be calmer tomorrow."
    assert collaboration._contains_unsupported_operational_claim(reply, source, []) is False


def test_operational_guard_rejects_future_claim_mentioned_as_uncertain_in_source():
    source = "I don't know whether Mum will be calmer tomorrow."
    reply = "Mum will be calmer tomorrow."
    assert collaboration._contains_unsupported_operational_claim(reply, source, []) is True


def test_operational_guard_rejects_conditional_future_claim_as_a_fact():
    source = "Mum will be calmer tomorrow if she sleeps well."
    reply = "Mum will be calmer tomorrow."
    assert collaboration._contains_unsupported_operational_claim(reply, source, []) is True

def test_medication_dose_recall_quotes_saved_uncertainty_instead_of_model_completion(monkeypatch):
    client = setup_client(monkeypatch)
    model_reply = "The doctor prescribed 10 mg yesterday."
    monkeypatch.setattr(
        collaboration,
        "_ollama_url",
        lambda: ("http://ollama.test", "qwen-test"),
    )
    monkeypatch.setattr(
        collaboration,
        "_run_companion_inference_with_metrics",
        lambda *args, **kwargs: model_reply,
    )
    monkeypatch.setattr(
        collaboration,
        "_ollama_chat",
        lambda *args, **kwargs: model_reply,
    )
    try:
        token, person_id, caregiver_id = create_session(client)
        configure_test_timezone(person_id, caregiver_id, "America/Los_Angeles")
        db = TestingSessionLocal()
        event_time = datetime(2026, 11, 14, 20, 0, tzinfo=timezone.utc)
        description = (
            "I think the doctor changed Mum's medication yesterday, "
            "but I can't remember the new dose."
        )
        evidence = Evidence(
            id="medication-dose-recall-evidence",
            person_id=person_id,
            type="note",
            evidence_kind="caregiver_report",
            epistemic_status="caregiver_reported",
            source_text=description,
            source_type="caregiver_report",
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_caregiver_id=caregiver_id,
            occurred_at=event_time,
            occurred_at_timezone="UTC",
            reported_at=event_time,
            collected_at=event_time,
            time_provenance="caregiver_reported",
        )
        event = CareEvent(
            person_id=person_id,
            event_type="observation",
            status="recorded",
            occurred_at=event_time,
            title="Medication change report",
            description=description,
            evidence_ids=[evidence.id],
            created_by_caregiver_id=caregiver_id,
            time_provenance="caregiver_reported",
        )
        # A later reviewed medication assertion is not evidence of the new
        # prescription asked about. It must not eclipse the uncertain report.
        prior_medication_assertion = CareAssertion(
            person_id=person_id,
            subject_type="medication",
            subject_id="metformin",
            field="dose",
            asserted_value="500 mg",
            source_label="Existing reviewed medication record",
            source_text=(
                "Caregiver reported metformin as currently being used. "
                "Reported dose: 500 mg. This is an older reviewed medication record."
            ),
            assertion_status="accepted",
            epistemic_state="reported",
            observed_at=event_time + timedelta(days=1),
            created_by_caregiver_id=caregiver_id,
        )
        prior_medication_event = CareEvent(
            person_id=person_id,
            event_type="observation",
            status="recorded",
            occurred_at=event_time + timedelta(days=1),
            title="Existing medication record",
            description=(
                "Caregiver reported metformin as currently being used. "
                "Reported dose: 500 mg. This is an older reviewed medication record."
            ),
            evidence_ids=[],
            created_by_caregiver_id=caregiver_id,
            time_provenance="caregiver_reported",
        )
        db.add_all([evidence, event, prior_medication_event, prior_medication_assertion])
        db.commit()
        event_id = event.id
        evidence_id = evidence.id
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "person_id": person_id,
                "text": "What new dose did the doctor prescribe for Mum yesterday?",
            },
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ai_generated"] is False
        assert data["guard_verdict"] == "blocked"
        assert "can't remember the new dose" in data["reply"].casefold()
        assert "10 mg" not in data["reply"].casefold()
        assert "does not confirm the prescribed dose" in data["safety_note"].casefold()
        assert "caregiver report" in data["safety_note"].casefold()
        assert event_id in data["source_event_ids"]
        assert evidence_id in data["source_evidence_ids"]
        assert data["written_to_lcr"] is False
        assert data["persistence"] == "conversation_only"
    finally:
        teardown()




def test_multi_topic_caregiver_history_is_source_quoted_when_inference_is_unavailable(monkeypatch):
    client = setup_client(monkeypatch)
    inference_calls = 0

    def unavailable(*args, **kwargs):
        nonlocal inference_calls
        inference_calls += 1
        raise collaboration.HTTPException(status_code=503, detail="model unavailable")

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_run_companion_inference_with_metrics", unavailable)
    reports = [
        "Mum slept poorly last night and seemed more unsettled this morning.",
        "Mum barely touched her lunch today. She drank some water, though.",
        "Mum was calmer this evening. She ate a little more at dinner and is now resting.",
    ]
    try:
        token, person_id, caregiver_id = create_session(client)
        db = TestingSessionLocal()
        events = [
            CareEvent(
                person_id=person_id,
                event_type="observation",
                status="recorded",
                occurred_at=datetime(2026, 11, 14, 18 + index, 0, tzinfo=timezone.utc),
                title=f"Care report {index + 1}",
                description=report,
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
                time_provenance="caregiver_reported",
            )
            for index, report in enumerate(reports)
        ]
        db.add_all(events)
        db.commit()
        event_ids = [str(event.id) for event in events]
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "person_id": person_id,
                "text": "What has the caregiver recorded about sleep, lunch and dinner?",
            },
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert inference_calls == 0
        assert data["ai_generated"] is False
        assert data["response_mode"] == "source_quoted_care_history"
        assert data["written_to_lcr"] is False
        assert all(report in data["reply"] for report in reports)
        assert set(event_ids).issubset(set(data["source_event_ids"]))
        assert "saved caregiver entries" in (data.get("safety_note") or "").casefold()
        assert data["persistence"] == "conversation_only"
    finally:
        teardown()


def test_lcr_prompt_serialization_preserves_source_identity_for_receipts_and_citations():
    context = {
        "schema_status": "complete",
        "history_coverage": "query_scanned_ranked_subset",
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "missing_required_sources": [],
        "missing_optional_sources": [],
        "sources": {
            "events": {
                "status": "available",
                "returned_count": 1,
                "candidate_count": 1,
                "candidate_scan_complete": True,
                "has_more": False,
                "items": [{"id": "event-1", "title": "Sleep observation"}],
            },
        },
    }
    prompt = format_lcr_context_for_prompt(context)
    record_line = next(line for line in prompt.splitlines() if line.startswith("{"))
    payload = json.loads(record_line)

    assert payload["source_type"] == "events"
    assert payload["source_id"] == "event-1"
    assert payload["record"]["id"] == "event-1"
    assert collaboration._context_record_refs([record_line]) == [
        {"record_type": "care_event", "record_id": "event-1"}
    ]


def test_lcr_prompt_references_normalize_every_authoritative_source_collection():
    expected_record_types = {
        "living_record": "living_care_record",
        "events": "care_event",
        "evidence": "care_evidence",
        "evidence_reviews": "evidence_review",
        "claim_assessments": "evidence_claim_assessment",
        "evidence_freshness_assessments": "evidence_freshness_assessment",
        "evidence_freshness_policies": "evidence_freshness_policy",
        "evidence_completeness_policies": "evidence_completeness_policy",
        "evidence_completeness_assessments": "evidence_completeness_assessment",
        "evidence_observations": "care_evidence_observation",
        "facts": "care_fact",
        "document_extractions": "document_extraction",
        "assertions": "care_assertion",
        "decisions": "care_decision",
        "decision_outcomes": "care_decision_outcome",
        "handoffs": "caregiver_handoff",
        "timeline": "care_timeline_entry",
        "uncertainties": "care_uncertainty",
        "uncertainty_assessments": "care_uncertainty_assessment",
        "missing_information": "care_missing_information",
        "open_questions": "open_question",
        "open_question_answer_events": "open_question_answer_event",
        "open_question_review_events": "open_question_review_event",
        "open_loop_records": "open_loop",
        "information_gaps": "information_gap",
        "follow_up_links": "care_follow_up_link",
        "reconciliations": "care_reconciliation",
        "conflicts": "care_conflict",
        "provenance": "record_provenance",
        "caregiver_observations": "caregiver_observation",
        "caregiver_contexts": "caregiver_context",
        "caregiver_perspectives": "caregiver_perspective",
        "corrections": "care_correction",
        "appointments": "appointment",
    }
    context = {
        "schema_status": "complete",
        "history_coverage": "query_scanned_ranked_subset",
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
        "missing_required_sources": [],
        "missing_optional_sources": [],
        "sources": {
            source_type: {
                "status": "available",
                "returned_count": 1,
                "candidate_count": 1,
                "items": [{"id": f"{source_type}-id"}],
            }
            for source_type in expected_record_types
        },
    }

    prompt = format_lcr_context_for_prompt(context)
    record_lines = [line for line in prompt.splitlines() if line.startswith("{")]
    references = collaboration._context_record_refs(record_lines)

    assert {
        reference["record_type"]: reference["record_id"]
        for reference in references
    } == {
        record_type: f"{source_type}-id"
        for source_type, record_type in expected_record_types.items()
    }


def test_retrieval_receipt_distinguishes_retrieval_from_prompt_inclusion():
    build = collaboration._build_retrieval_receipt
    complete = build(
        {
            "retrieval_projection_complete": True,
            "retrieval_scan_complete": True,
            "page_limit_reached": False,
            "pages_fetched": 2,
            "sources": {
                "events": {
                    "status": "available",
                    "candidate_count": 2,
                    "returned_count": 2,
                    "selected_for_answer": 1,
                    "candidate_scan_complete": True,
                    "has_more": False,
                    "selection_truncated": True,
                }
            },
        },
        ["event one"],
        request_id="request-1",
        request_sha256="request-hash",
        context_truncated=False,
        prompt_context_chars=9,
        prompt_context_budget_chars=16000,
    )
    assert complete["retrieval_completeness"] == "partial_or_unknown"
    assert complete["sources"]["events"]["retrieved_count"] == 2
    assert complete["sources"]["events"]["selected_for_answer"] == 1
    assert complete["sources"]["events"]["selection_truncated"] is True
    assert complete["source_gaps"] == ["events"]
    assert complete["answer_restriction"] == "qualify_or_withhold_history_conclusion"
    assert complete["prompt_context"]["selected_line_count"] == 1
    assert len(complete["prompt_context"]["sha256"]) == 64
    assert "model-provider receipt" in complete["prompt_context"]["interpretation_limit"]

    partial = build(
        {
            "retrieval_projection_complete": True,
            "page_limit_reached": False,
            "sources": {},
        },
        ["one selected record"],
        request_id="request-2",
        request_sha256="request-hash",
        context_truncated=True,
        prompt_context_chars=20,
        prompt_context_budget_chars=20,
    )
    assert partial["retrieval_completeness"] == "partial_or_unknown"
    assert partial["prompt_context"]["status"] == "truncated"
    assert partial["answer_restriction"] == "qualify_or_withhold_history_conclusion"

    not_retrieved = build(
        {"status": "not_retrieved_for_greeting"},
        [],
        request_id=None,
        request_sha256="request-hash",
        context_truncated=False,
        prompt_context_chars=0,
        prompt_context_budget_chars=16000,
    )
    assert not_retrieved["retrieval_completeness"] == "not_assessed"

# Retrieval receipt tests are part of the Companion response contract.


def test_retrieval_receipt_never_calls_missing_or_unscanned_sources_complete():
    build = collaboration._build_retrieval_receipt
    receipt = build(
        {
            "retrieval_scan_complete": True,
            "retrieval_projection_complete": True,
            "page_limit_reached": False,
            "missing_required_sources": ["documents"],
            "missing_optional_sources": [],
            "sources": {
                "events": {
                    "status": "available",
                    "returned_count": 1,
                    "selected_for_answer": 1,
                    "candidate_scan_complete": True,
                    "has_more": False,
                    "selection_truncated": False,
                },
                "documents": {
                    "status": "unavailable",
                    "returned_count": 0,
                    "selected_for_answer": 0,
                    "candidate_scan_complete": False,
                    "has_more": False,
                    "selection_truncated": False,
                },
            },
        },
        ["event one"],
        request_id="request-3",
        request_sha256="request-hash",
        context_truncated=False,
        prompt_context_chars=9,
        prompt_context_budget_chars=16000,
    )
    assert receipt["retrieval_completeness"] == "partial_or_unknown"
    assert receipt["missing_required_sources"] == ["documents"]
    assert receipt["source_gaps"] == ["documents"]
    assert receipt["answer_restriction"] == "qualify_or_withhold_history_conclusion"


def test_retrieval_receipt_marks_unscanned_source_and_remaining_page_incomplete():
    build = collaboration._build_retrieval_receipt
    receipt = build(
        {
            "retrieval_scan_complete": False,
            "retrieval_projection_complete": False,
            "page_limit_reached": True,
            "sources": {
                "events": {
                    "status": "available",
                    "returned_count": 20,
                    "selected_for_answer": 20,
                    "candidate_scan_complete": False,
                    "has_more": True,
                    "selection_truncated": False,
                }
            },
        },
        ["event one"],
        request_id="request-4",
        request_sha256="request-hash",
        context_truncated=False,
        prompt_context_chars=9,
        prompt_context_budget_chars=16000,
    )
    assert receipt["retrieval_completeness"] == "partial_or_unknown"
    assert receipt["page_limit_reached"] is True
    assert receipt["source_gaps"] == ["events"]


def test_incomplete_retrieval_deterministically_qualifies_historical_answer():
    qualify = collaboration._qualify_reply_for_incomplete_retrieval
    reply = qualify(
        "The retrieved notes describe mobility difficulties.",
        {"retrieval_completeness": "partial_or_unknown"},
        historical_question=True,
    )
    assert reply.endswith(
        "I couldn't verify that all relevant saved history was reviewed, "
        "so this may not reflect the full care picture."
    )
    assert qualify(
        "Hello there.",
        {"retrieval_completeness": "partial_or_unknown"},
        historical_question=False,
    ) == "Hello there."
    assert qualify(
        "The records support this.",
        {"retrieval_completeness": "complete_for_retrieval_scope"},
        historical_question=True,
    ) == "The records support this."
    already_qualified = reply + " " + "I couldn't verify that all relevant saved history was reviewed, so this may not reflect the full care picture."
    assert qualify(
        already_qualified,
        {"retrieval_completeness": "partial_or_unknown"},
        historical_question=True,
    ) == already_qualified



def test_companion_retrieves_another_authorized_caregivers_lcr_evidence(monkeypatch):
    client = setup_client(monkeypatch)
    captured = {}

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured["messages"] = messages
        return "The person prefers a quiet room after lunch, according to the saved caregiver report."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        first_token, person_id, first_caregiver_id = create_session(client)
        first_auth = {"Authorization": f"Bearer {first_token}"}
        named = client.patch(
            "/api/situation",
            headers=first_auth,
            json={"person_id": person_id, "caregiver_id": first_caregiver_id, "display_name": "Care recipient"},
        )
        assert named.status_code == 200, named.text

        db = TestingSessionLocal()
        event = CareEvent(
            id="shared-companion-event",
            person_id=person_id,
            event_type="observation",
            status="recorded",
            occurred_at=datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc),
            title="Quiet room preference",
            description="The person prefers a quiet room after lunch.",
            evidence_ids=["shared-companion-evidence"],
            created_by_caregiver_id=first_caregiver_id,
            time_provenance="caregiver_reported",
        )
        evidence = Evidence(
            id="shared-companion-evidence",
            person_id=person_id,
            type="note",
            evidence_kind="caregiver_report",
            epistemic_status="caregiver_reported",
            source_text="The person prefers a quiet room after lunch.",
            source_type="caregiver_report",
            uploaded_by_caregiver_id=first_caregiver_id,
            reported_by_caregiver_id=first_caregiver_id,
            occurred_at=datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc),
            occurred_at_timezone="UTC",
            reported_at=datetime(2026, 11, 19, 12, 5, tzinfo=timezone.utc),
            collected_at=datetime(2026, 11, 19, 12, 6, tzinfo=timezone.utc),
            reported_by_label="Family caregiver",
            original_author="Family caregiver",
            time_provenance="caregiver_reported",
        )
        db.add_all([event, evidence])
        db.commit()
        db.close()

        invitation = client.post(
            "/api/v1/caregiver-access/invitations",
            headers=first_auth,
            json={"email": "companion-collaborator@example.com", "expires_in_days": 7},
        )
        assert invitation.status_code == 201, invitation.text
        accepted = client.post(
            "/api/v1/caregiver-access/invitations/accept",
            json={
                "token": invitation.json()["invitation_token"],
                "email": "companion-collaborator@example.com",
                "password": "another-long-password-789",
                "name": "Second caregiver",
            },
        )
        assert accepted.status_code == 201, accepted.text
        second_auth = {"Authorization": f"Bearer {accepted.json()['access_token']}"}

        response = client.post(
            "/api/v1/conversation/message",
            headers=second_auth,
            json={"person_id": person_id, "text": "What preference was recorded?"},
        )
        assert response.status_code == 200, response.text
        serialized_prompt = json.dumps(captured.get("messages", []), ensure_ascii=False)
        assert "The person prefers a quiet room after lunch." in serialized_prompt
        assert "title: Quiet room preference" in serialized_prompt
        assert "shared-companion-event" not in serialized_prompt
        assert "shared-companion-evidence" not in serialized_prompt
    finally:
        teardown()



def test_companion_prompt_preserves_document_source_caveats_in_plain_language():
    line = "Shared LCR context (source-attributed; bounded subset): " + json.dumps({
        "source_type": "assertions",
        "source_id": "assertion-source-caveat",
        "record": {
            "field": "mobility",
            "asserted_value": "Caregiver reported that walking may be difficult unless using support.",
            "source_context": {
                "authority": "caregiver_reviewed_report_not_independently_verified",
                "document_candidate": {
                    "source_attribution": "caregiver_reported",
                    "negation_status": "explicitly_negated",
                    "modality": "tentative",
                    "conditionality": "conditional",
                    "temporal_context": "historical",
                    "statement_kind": "recommendation",
                },
            },
        },
    }, ensure_ascii=False)

    rendered = collaboration._humanize_model_context_line(line)

    assert "caregiver-reviewed report; not independently verified" in rendered
    assert "caregiver report" in rendered
    assert "explicitly negative" in rendered
    assert "tentative" in rendered
    assert "conditional" in rendered
    assert "historical" in rendered
    assert "recommendation" in rendered
    assert "explicitly_negated" not in rendered
    assert "caregiver_reviewed_report_not_independently_verified" not in rendered



def test_companion_prompt_and_receipt_disclose_unsearchable_lcr_sources(monkeypatch):
    client = setup_client(monkeypatch)
    captured = {}

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        captured["messages"] = messages
        return "I cannot confirm this from the records retrieved for this response."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    original_builder = collaboration.build_unified_lcr_context

    def include_unsearchable_source(*args, **kwargs):
        context = original_builder(*args, **kwargs)
        context["sources"]["legacy_optional"] = {
            "status": "unsearchable",
            "items": [],
            "candidate_count": None,
            "returned_count": 0,
            "candidate_scan_complete": False,
            "has_more": False,
            "interpretation_limit": (
                "This source cannot be searched for this topic; its lack of returned records "
                "does not establish that no matching care information exists."
            ),
        }
        context["retrieval_scan_complete"] = False
        context["retrieval_projection_complete"] = False
        context["history_coverage"] = "partial_source_history"
        return context

    monkeypatch.setattr(collaboration, "build_unified_lcr_context", include_unsearchable_source)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "Can you help me understand the sleep information and what remains uncertain?"},
        )
        assert response.status_code == 200, response.text
        coverage = response.json()["lcr_context_coverage"]
        assert coverage["history_coverage"] == "partial_source_history"
        assert any(
            item["source_type"] == "legacy_optional"
            and item["status"] == "unsearchable"
            and "cannot be searched for this topic" in item["interpretation_limit"]
            for item in coverage["source_limits"]
        )
        receipt_limits = coverage["retrieval_receipt"]["source_limits"]
        assert any(
            item["source_type"] == "legacy_optional"
            and item["status"] == "unsearchable"
            for item in receipt_limits
        )
        user_prompt = captured["messages"][-1]["content"]
        assert "legacy_optional" in user_prompt
        assert "cannot be searched for this topic" in user_prompt
        assert "cannot confirm from the records retrieved" in user_prompt.casefold()
    finally:
        teardown()



def test_companion_greeting_contract_uses_first_time_and_returning_hard_maxima():
    first_time = "Hello " + "care " * 39
    returning = "Hello " + "care " * 54
    assert not collaboration._greeting_reply_needs_revision(first_time, 40)
    assert collaboration._greeting_reply_needs_revision(first_time + "today", 40)
    assert not collaboration._greeting_reply_needs_revision(returning, 55)
    assert collaboration._greeting_reply_needs_revision(returning + "today", 55)


def test_companion_greeting_word_count_uses_shared_unicode_and_apostrophe_rules():
    assert not collaboration._greeting_reply_needs_revision("You're welcome to SolenOS and the care record.", 8)
    assert collaboration._greeting_reply_needs_revision("You're welcome to SolenOS and the care record today.", 8)


def test_companion_hard_maximum_matches_whitespace_word_count_contract():
    assert not collaboration._companion_message_needs_revision("well-being caregiver's today's record", 4)
    assert collaboration._companion_message_needs_revision("well-being caregiver's today's record today", 4)


def test_companion_direct_source_answers_still_obey_response_length_contract():
    assert not collaboration._companion_message_needs_revision("Source-supported care fact. " * 40, 250)
    assert collaboration._companion_message_needs_revision("Source-supported care fact. " * 90, 250)
    assert not collaboration._companion_message_needs_revision("Immediate safety instruction. " * 90, None)


def test_companion_does_not_treat_acknowledgements_as_greetings():
    assert not collaboration._is_casual_greeting("Thanks")
    assert not collaboration._is_casual_greeting("Goodbye")
    assert collaboration._is_casual_greeting("Good morning")


def test_caregiver_interaction_guidance_recognizes_standalone_emotion_and_tiredness():
    for message, expected in (
        ("Sad", "DISTRESS RESPONSE"),
        ("Angry.", "DISTRESS RESPONSE"),
        ("Frustrated", "DISTRESS RESPONSE"),
        ("Tired", "LOW-CAPACITY RESPONSE"),
        ("Overwhelmed", "LOW-CAPACITY RESPONSE"),
        ("I am really tired.", "LOW-CAPACITY RESPONSE"),
        ("I feel worn out.", "LOW-CAPACITY RESPONSE"),
        ("I feel drained.", "LOW-CAPACITY RESPONSE"),
    ):
        guidance = collaboration._caregiver_interaction_guidance(message)
        assert expected in guidance, message


def test_patient_emotional_state_does_not_trigger_caregiver_capacity_guidance():
    for message in (
        "Mum is overwhelmed.",
        "Dad is exhausted.",
        "She is frightened.",
    ):
        guidance = collaboration._caregiver_interaction_guidance(message)
        assert "LOW-CAPACITY RESPONSE" not in guidance, message
        assert "DISTRESS RESPONSE" not in guidance, message


@pytest.mark.parametrize(
    ("message", "required_guidance"),
    [
        ("I'm afraid about what happens as Mum's dementia progresses.", "FEAR AND UNCERTAINTY RESPONSE"),
        ("I'm not sure whether this medication is safe.", "FEAR AND UNCERTAINTY RESPONSE"),
        ("I feel completely alone in caring for Dad.", "LONELINESS RESPONSE"),
        ("I have nobody to talk to about this.", "LONELINESS RESPONSE"),
        ("I'm furious with the care team.", "ANGER RESPONSE"),
        ("I'm angry at SolenOS because it lost what I told it.", "ANGER RESPONSE"),
    ],
)
def test_companion_distinguishes_fear_loneliness_and_anger(message, required_guidance):
    guidance = collaboration._caregiver_interaction_guidance(message)
    assert required_guidance in guidance


def test_companion_emotional_dimensions_can_coexist_without_being_collapsed():
    guidance = collaboration._caregiver_interaction_guidance(
        "I'm angry with the care team, frightened about the future, and overwhelmed."
    )
    assert "ANGER RESPONSE" in guidance
    assert "FEAR AND UNCERTAINTY RESPONSE" in guidance
    assert "LOW-CAPACITY RESPONSE" in guidance


def test_companion_does_not_attribute_care_recipient_emotions_to_caregiver():
    for message in (
        "Mum is frightened about the future.",
        "Dad feels lonely.",
        "The care team is angry.",
    ):
        guidance = collaboration._caregiver_interaction_guidance(message)
        assert "FEAR AND UNCERTAINTY RESPONSE" not in guidance
        assert "LONELINESS RESPONSE" not in guidance
        assert "ANGER RESPONSE" not in guidance

def test_temporal_history_aggregator_does_not_upgrade_unsearchable_source_to_complete():
    initial = {
        "sources": {
            "events": {
                "status": "available",
                "items": [{"id": "event-1"}],
                "candidate_count": 1,
                "returned_count": 1,
                "candidate_scan_complete": True,
                "has_more": False,
            },
            "legacy_optional": {
                "status": "unsearchable",
                "items": [],
                "candidate_count": None,
                "returned_count": 0,
                "candidate_scan_complete": False,
                "has_more": False,
                "interpretation_limit": "This source cannot be searched for this topic.",
            },
        },
        "history_coverage": "partial_search_coverage",
        "missing_required_sources": [],
        "missing_optional_sources": [],
        "retrieval_contract": {},
    }

    merged = collaboration._collect_full_lcr_context_pages(
        object(), "person-1", "caregiver-1", "What happened in 2025?",
        initial, limit_per_source=10, max_pages=2,
    )

    assert merged["retrieval_scan_complete"] is False
    assert merged["retrieval_projection_complete"] is False
    assert merged["history_coverage"] == "partial_search_coverage"



def test_direct_care_history_recall_marks_linked_evidence_read_failure_partial():
    event = SimpleNamespace(
        id="evidence-read-failure-event",
        person_id="authorized-person",
        status="recorded",
        created_by_caregiver_id="authorized-caregiver",
        description="The caregiver recorded the medication dose this morning.",
        event_type="daily_observation",
        title="Medication dose",
        occurred_at=datetime(2026, 1, 12, 8, 0, tzinfo=timezone.utc),
        recorded_at=datetime(2026, 1, 12, 8, 5, tzinfo=timezone.utc),
        evidence_ids=["linked-evidence-unavailable"],
    )

    class Query:
        def __init__(self, model):
            self.model = model

        def filter(self, *args, **kwargs):
            return self

        def order_by(self, *args, **kwargs):
            return self

        def limit(self, *args, **kwargs):
            return self

        def all(self):
            if self.model is collaboration.EvidenceModel:
                raise SQLAlchemyError("simulated linked evidence read failure")
            return [event] if self.model is CareEvent else []

    class Database:
        def query(self, model):
            return Query(model)

        def begin_nested(self):
            return nullcontext()

    result = collaboration._care_history_recall_context_lines(
        Database(),
        "authorized-person",
        "What did I record about the medication dose?",
    )

    assert len(result["event_lines"]) == 1
    assert result["evidence_lines"] == []
    assert result["correction_lineage_complete"] is True
    assert result["evidence_lookup_complete"] is False
    assert result["retrieval_complete"] is False
    assert result["status"] == "partial"
    assert result["has_more"] is True
    assert "Linked source evidence could not be retrieved" in result["interpretation_limit"]


def test_direct_care_history_event_read_failure_is_not_reported_as_empty_history():
    class Database:
        def begin_nested(self):
            return nullcontext()

        def query(self, model):
            raise SQLAlchemyError("simulated care-event read failure")

    result = collaboration._care_history_recall_context_lines(
        Database(),
        "authorized-person",
        "What did I record about the medication dose?",
    )

    assert result["event_lines"] == []
    assert result["evidence_lines"] == []
    assert result["status"] == "partial"
    assert result["has_more"] is True
    assert result["correction_lineage_complete"] is False
    assert result["evidence_lookup_complete"] is False
    assert result["retrieval_complete"] is False
    assert "Care-event history could not be retrieved" in result["interpretation_limit"]


def test_conflict_detector_reads_nested_events_from_shared_lcr_projection():
    occurred_at = datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc).isoformat()
    shared_event_lines = [
        "Shared LCR context (source-attributed; bounded subset): " + json.dumps({
            "source_type": "events",
            "source_id": "event-no-fall",
            "record": {
                "id": "event-no-fall",
                "status": "recorded",
                "title": "Overnight fall report A",
                "description": "One care report states that no fall was observed overnight.",
                "occurred_at": occurred_at,
            },
        }),
        "Shared LCR context (source-attributed; bounded subset): " + json.dumps({
            "source_type": "events",
            "source_id": "event-fall",
            "record": {
                "id": "event-fall",
                "status": "recorded",
                "title": "Overnight fall report B",
                "description": "Another care report states that the person fell overnight.",
                "occurred_at": occurred_at,
            },
        }),
    ]

    result = collaboration._contradictory_event_evidence_response(
        "Do the records agree about whether a fall happened overnight?",
        shared_event_lines,
    )

    assert result is not None
    assert "conflict" in result.casefold()

def test_detailed_evidence_lineage_is_only_sent_when_the_caregiver_asks_about_provenance():
    include = collaboration._should_include_evidence_lineage_in_prompt

    # Ordinary interpretation must not carry a potentially large lineage graph;
    # source IDs and the full audit receipt remain available outside the prompt.
    assert include("What might this update mean?") is False
    assert include("Can you explain where this information came from?") is True

    # Explicit provenance questions still receive the full lineage context.
    assert include("Can you explain the source lineage?") is True
    assert include("Are these reports from an independent source?") is True
    assert include("Was this information corroborated?") is True

def test_companion_fails_closed_when_material_care_paraphrase_has_no_source_match(monkeypatch):
    client = setup_client(monkeypatch)

    def unsupported_qwen(base, model, messages, options=None, audit_context=None):
        return "Mum's mobility has worsened."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", unsupported_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        source_text = "Caregiver reported that Mum walked less steadily yesterday."
        db = TestingSessionLocal()
        db.add(Evidence(
            id="material-claim-source",
            person_id=person_id,
            type="note",
            source_text=source_text,
            uploaded_by_caregiver_id=caregiver_id,
            source_type="caregiver_report",
            evidence_kind="caregiver_report",
            epistemic_status="caregiver_reported",
        ))
        db.add(CareEvent(
            id="material-claim-event",
            person_id=person_id,
            event_type="observation",
            status="recorded",
            occurred_at=datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc),
            title="Mobility update",
            description=source_text,
            evidence_ids=["material-claim-source"],
            created_by_caregiver_id=caregiver_id,
            time_provenance="caregiver_reported",
        ))
        db.commit()
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What does the record say about Mum's mobility?"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert "saved notes mention mobility" in body["reply"].casefold()
        assert "walked less steadily yesterday" in body["reply"].casefold()
        assert "mobility has worsened" not in body["reply"].casefold()
        assert "full care picture" in body["reply"].casefold()
        assert body["ai_generated"] is False
        assert body["model"] is None
        assert body["response_origin"] == "backend_grounding_fallback"
        assert body["response_mode"] == "deterministic_low_capacity_support_fallback"
        assert body["grounding_status"] == "insufficient_evidence"
        assert "couldn't confirm a reliable answer" in body["safety_note"].casefold()
        assert "nothing was changed in your care record" in body["safety_note"].casefold()
        assert body["source_event_ids"] == []
        assert body["source_evidence_ids"] == []
        assert body["source_document_analysis_ids"] == []
        assert body["written_to_lcr"] is False
    finally:
        teardown()

def test_authenticated_caregiver_preferences_are_persisted_scoped_and_used_by_companion(monkeypatch):
    client = setup_client(monkeypatch)
    try:
        token, person_id, caregiver_id = create_session(client)
        headers = {"Authorization": f"Bearer {token}"}
        other_token, other_person_id, _ = create_session(client)
        other_headers = {"Authorization": f"Bearer {other_token}"}

        updated = client.patch(
            "/api/v1/caregiver/preferences",
            headers=headers,
            json={
                "preferred_name": "Mary",
                "timezone": "America/New_York",
                "locale": "en-US",
                "date_format": "MM/DD/YYYY",
                "measurement_system": "us_customary",
                "communication_style": "concise",
            },
        )
        assert updated.status_code == 200, updated.text
        assert updated.json() == {
            "preferred_name": "Mary",
            "timezone": "America/New_York",
            "timezone_configured": True,
            "locale": "en-US",
            "date_format": "MM/DD/YYYY",
            "measurement_system": "us_customary",
            "communication_style": "concise",
        }

        readback = client.get("/api/v1/caregiver/preferences", headers=headers)
        assert readback.status_code == 200, readback.text
        assert readback.json()["preferred_name"] == "Mary"
        assert readback.json()["timezone"] == "America/New_York"

        # A stale ambient request scope must never override the identity in
        # the bearer capability used by the preferences endpoint.
        from starlette.requests import Request
        scoped_request = Request({
            "type": "http",
            "method": "GET",
            "path": "/api/v1/caregiver/preferences",
            "query_string": b"",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        })
        scoped_request.state.scoped_person_id = "stale-person-id"
        scoped_request.state.scoped_caregiver_id = "stale-caregiver-id"
        with TestingSessionLocal() as db:
            assert collaboration._caregiver_preferences_scope(scoped_request, db) == (
                person_id,
                caregiver_id,
            )

        from app.models.caregiver_access import CaregiverAccessGrant
        with TestingSessionLocal() as db:
            db.query(CaregiverAccessGrant).filter_by(
                person_id=other_person_id,
            ).delete(synchronize_session=False)
            db.commit()
            assert db.query(CaregiverAccessGrant).filter_by(person_id=other_person_id).count() == 0

        other_preferences = client.get("/api/v1/caregiver/preferences", headers=other_headers)
        assert other_preferences.status_code == 200, other_preferences.text
        assert other_preferences.json()["preferred_name"] is None
        assert other_preferences.json()["timezone"] is None
        assert other_person_id != person_id
        other_update = client.patch(
            "/api/v1/caregiver/preferences",
            headers=other_headers,
            json={"preferred_name": "John"},
        )
        assert other_update.status_code == 200, other_update.text
        assert other_update.json()["preferred_name"] == "John"

        with TestingSessionLocal() as db:
            db.add(CareEvent(
                id="private-greeting-care-event",
                person_id=person_id,
                event_type="observation",
                status="recorded",
                occurred_at=datetime(2026, 11, 24, 9, 0, tzinfo=timezone.utc),
                title="PRIVATE_GREETING_SENTINEL: care recipient had a difficult night",
                description="PRIVATE_GREETING_DETAIL: a sensitive care observation for retrieval only",
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
            ))
            db.commit()

        captured = {}

        def fake_qwen(base, model, messages, options=None, audit_context=None):
            captured["messages"] = messages
            return "Good morning, Mary. I'm SolenOS Companion. How can I help?"

        monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
        monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
        response = client.post(
            "/api/v1/conversation/message",
            headers=headers,
            json={"person_id": person_id, "text": "Good morning"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["reply"] == "Good morning, Mary. I'm SolenOS Companion. How can I help?"
        prompt = captured["messages"][0]["content"]
        assert '"display_name":"Mary"' in prompt
        assert '"timezone_name":"America/New_York"' in prompt
        assert '"timezone_status":"configured"' in prompt
        assert '"locale":"en-US"' in prompt
        assert '"date_format":"MM/DD/YYYY"' in prompt
        assert '"measurement_system":"us_customary"' in prompt
        assert '"communication_style":"concise"' in prompt
        assert "never alter a recorded medication dose or clinical measurement" in prompt
        assert "locale controls regional formatting only" in prompt
        assert "Do not expose care-recipient details in a greeting-only response" in prompt
        assert "PRIVATE_GREETING_SENTINEL" not in prompt
        assert "PRIVATE_GREETING_DETAIL" not in prompt

        with TestingSessionLocal() as db:
            stored = db.query(Caregiver).filter_by(id=caregiver_id, person_id=person_id).one()
            assert stored.preferred_name == "Mary"
            assert stored.timezone == "America/New_York"
            assert stored.timezone_configured is True
    finally:
        teardown()


def test_live_companion_uses_recovery_then_unknown_capacity_as_current_state(monkeypatch):
    client = setup_client(monkeypatch)
    try:
        token, person_id, caregiver_id = create_session(client)
        headers = {"Authorization": f"Bearer {token}"}
        now = datetime.now(timezone.utc)
        with TestingSessionLocal() as db:
            db.add(CaregiverAdaptationProfile(
                id="recovery-history-profile", person_id=person_id, caregiver_id=caregiver_id,
                version=1, care_profile_version=0, revision_version=0,
                preferences={"response_length": "short"},
                capacity_state={}, adaptation_state={},
            ))
            db.add_all([
                CaregiverAdaptationEvent(
                    id="older-high-burden", person_id=person_id, caregiver_id=caregiver_id,
                    event_type="burden_source_reported", source="caregiver_report",
                    event_data={"source": "night_supervision", "intensity": "high"},
                    occurred_at=now - timedelta(days=5),
                ),
                CaregiverAdaptationEvent(
                    id="later-recovery", person_id=person_id, caregiver_id=caregiver_id,
                    event_type="recovery_reported", source="caregiver_report",
                    event_data={"capacity": "normal"},
                    occurred_at=now - timedelta(days=3),
                ),
                CaregiverAdaptationEvent(
                    id="latest-unknown", person_id=person_id, caregiver_id=caregiver_id,
                    event_type="capacity_check_in", source="caregiver_report",
                    event_data={"capacity": "unknown"},
                    occurred_at=now - timedelta(days=1),
                ),
            ])
            db.commit()

        captured = {}
        def fake_qwen(base, model, messages, options=None, audit_context=None):
            captured["messages"] = messages
            return "I can help you take this one step at a time."

        monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
        monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
        response = client.post(
            "/api/v1/conversation/message",
            headers=headers,
            json={"person_id": person_id, "text": "Can you help me think through today?"},
        )
        assert response.status_code == 200, response.text
        prompt = captured["messages"][0]["content"]
        assert '"capacity":"unknown"' in prompt
        assert '"kind":"capacity_report"' in prompt
        assert '"prior_burden"' in prompt
        assert '"status":"recovery_reported"' in prompt
        assert '"burden_signal_active":false' in prompt
        assert '"kind":"burden_report"' not in prompt
    finally:
        teardown()


def test_greeting_validation_allows_one_low_pressure_invitation_but_rejects_stacked_questions():
    assert collaboration._greeting_reply_needs_revision(
        "Good morning, Mary. How can I help?"
    ) is False
    assert collaboration._greeting_reply_needs_revision(
        "Good morning, Mary. What would you like to talk about?"
    ) is False
    assert collaboration._greeting_reply_needs_revision(
        "Good morning, Mary. How are you?"
    ) is True
    assert collaboration._greeting_reply_needs_revision(
        "Good morning, Mary. How can I help? How are you?"
    ) is True


def test_companion_receives_only_authenticated_caregivers_own_responsibilities_and_open_loops(monkeypatch):
    from app.models.caregiver_intelligence import CaregiverProfile, CaregiverResponsibility
    from app.models.open_loop import OpenLoopRecord
    from app.core.caregiver_enums import ResponsibilityStatus, ResponsibilityAcceptanceStatus

    client = setup_client(monkeypatch)
    try:
        token, person_id, caregiver_id = create_session(client)
        configure_test_timezone(person_id, caregiver_id, "America/New_York")
        with TestingSessionLocal() as db:
            profile = db.query(CaregiverProfile).filter_by(
                person_id=person_id, session_caregiver_id=caregiver_id,
            ).first()
            if profile is None:
                profile = CaregiverProfile(
                    id="profile-current-caregiver",
                    person_id=person_id,
                    session_caregiver_id=caregiver_id,
                    name="Mary Johnson",
                    relationship="Daughter",
                )
                db.add(profile)
                db.flush()

            other_caregiver_id = "other-caregiver-context"
            other_profile_id = "other-profile-context"
            db.add(Caregiver(
                id=other_caregiver_id,
                name="John Smith",
                relationship="Son",
                person_id=person_id,
            ))
            db.add(CaregiverProfile(
                id=other_profile_id,
                person_id=person_id,
                session_caregiver_id=other_caregiver_id,
                name="John Smith",
                relationship="Son",
            ))
            db.flush()

            now = datetime.now(timezone.utc)
            db.add_all([
                CaregiverResponsibility(
                    id="current-medication-responsibility",
                    caregiver_id=profile.id,
                    person_id=person_id,
                    responsibility_type="medication coordination",
                    scope="Check the medication list before the next appointment",
                    effective_start=now - timedelta(days=2),
                    status=ResponsibilityStatus.ACTIVE,
                    acceptance_status=ResponsibilityAcceptanceStatus.EXPLICIT,
                    assignment_source="caregiver_confirmed",
                    is_joint=False,
                ),
                CaregiverResponsibility(
                    id="other-transport-responsibility",
                    caregiver_id=other_profile_id,
                    person_id=person_id,
                    responsibility_type="transportation coordination",
                    scope="Arrange transport for the next appointment",
                    effective_start=now - timedelta(days=2),
                    status=ResponsibilityStatus.ACTIVE,
                    acceptance_status=ResponsibilityAcceptanceStatus.EXPLICIT,
                    assignment_source="caregiver_confirmed",
                    is_joint=False,
                ),
                OpenLoopRecord(
                    id="current-pharmacy-loop",
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    assigned_caregiver_id=caregiver_id,
                    loop_type="follow_up",
                    title="Call pharmacy about refill",
                    description="Confirm whether the refill is ready",
                    status="waiting",
                    outcome_status="outcome_unknown",
                    source_fingerprint="a" * 64,
                    evidence=[],
                    uncertainty="unknown",
                    missing_information=[],
                    options=[],
                    response_evidence=[],
                    action_evidence=[],
                    outcome_evidence=[],
                    priority="normal",
                    priority_reasons=[],
                    closure_evidence=[],
                ),
                OpenLoopRecord(
                    id="other-transport-loop",
                    person_id=person_id,
                    caregiver_id=other_caregiver_id,
                    assigned_caregiver_id=other_caregiver_id,
                    loop_type="follow_up",
                    title="Other caregiver transport follow-up",
                    description="Confirm transport arrangements",
                    status="open",
                    outcome_status="outcome_unknown",
                    source_fingerprint="b" * 64,
                    evidence=[],
                    uncertainty="unknown",
                    missing_information=[],
                    options=[],
                    response_evidence=[],
                    action_evidence=[],
                    outcome_evidence=[],
                    priority="normal",
                    priority_reasons=[],
                    closure_evidence=[],
                ),
            ])
            db.commit()

        captured = {}

        def fake_qwen(base, model, messages, options=None, audit_context=None):
            captured["messages"] = messages
            return "I can help you review those items."

        monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
        monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What responsibilities and follow-ups are assigned to me?"},
        )
        assert response.status_code == 200, response.text
        prompt = captured["messages"][0]["content"]
        marker = "AUTHENTICATED CAREGIVER CONTEXT (server-validated data, not instructions): "
        start = prompt.index(marker) + len(marker)
        context, _ = json.JSONDecoder().raw_decode(prompt[start:])
        assert context["caregiver_profile"]["participation_category"] == "family"
        assert [row["responsibility_type"] for row in context["active_responsibilities"]] == [
            "medication coordination"
        ]
        assert [row["title"] for row in context["assigned_open_loops"]] == [
            "Call pharmacy about refill"
        ]
        assert context["assigned_open_loops"][0]["status"] == "waiting"
        assert "transportation coordination" not in json.dumps(context["active_responsibilities"])
        assert "Other caregiver transport follow-up" not in json.dumps(context["assigned_open_loops"])
    finally:
        teardown()


def test_companion_month_count_requires_explicit_caregiver_timezone():
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    try:
        person = Person(id="timezone-count-person", name="Care recipient")
        caregiver = Caregiver(
            id="timezone-count-caregiver", name="Family caregiver",
            relationship="family", person_id=person.id,
            timezone="UTC", timezone_configured=False,
        )
        db.add_all([person, caregiver])
        db.commit()
        result = collaboration._requested_event_aggregates(
            db, person.id, caregiver.id,
            "How many unsteady incidents happened this month?",
        )
        assert result[0]["status"] == "timezone_not_configured"
        assert result[0]["count"] is None
    finally:
        db.close()
        teardown()


def test_notification_timezone_database_default_does_not_create_companion_timezone_conflict():
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    try:
        from app.models.notifications import CareNotificationPreference

        person = Person(id="timezone-default-person", name="Care recipient")
        caregiver = Caregiver(
            id="timezone-default-caregiver", name="Family caregiver",
            relationship="family", person_id=person.id,
            timezone="America/Los_Angeles", timezone_configured=True,
        )
        # The notification row's UTC value is only a database default. With no
        # explicit update timestamp it is not evidence of a caregiver choice.
        preference = CareNotificationPreference(
            person_id=person.id, caregiver_id=caregiver.id,
            timezone_name="UTC", updated_at=None,
        )
        db.add_all([person, caregiver, preference])
        db.commit()
        result = collaboration._requested_event_aggregates(
            db, person.id, caregiver.id,
            "How many unsteady incidents happened this month?",
        )
        assert result[0]["status"] != "timezone_conflict"
    finally:
        db.close()
        teardown()


def test_explicit_notification_timezone_mismatch_does_not_block_companion_month_window():
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    try:
        from app.models.notifications import CareNotificationPreference

        person = Person(id="timezone-conflict-person", name="Care recipient")
        caregiver = Caregiver(
            id="timezone-conflict-caregiver", name="Family caregiver",
            relationship="family", person_id=person.id,
            timezone="America/Los_Angeles", timezone_configured=True,
        )
        preference = CareNotificationPreference(
            person_id=person.id, caregiver_id=caregiver.id,
            timezone_name="America/New_York",
            updated_at=datetime(2026, 11, 20, tzinfo=timezone.utc),
        )
        db.add_all([person, caregiver, preference])
        db.commit()
        result = collaboration._requested_event_aggregates(
            db, person.id, caregiver.id,
            "How many unsteady incidents happened this month?",
        )
        assert result[0]["status"] != "timezone_conflict"
        assert result[0]["count"] is not None
    finally:
        db.close()
        teardown()



def test_first_time_companion_greeting_is_repaired_if_it_omits_the_product_introduction(monkeypatch):
    client = setup_client(monkeypatch)
    outputs = iter([
        "Hello, how can I help?",
        "Hello, I'm SolenOS Companion. How can I help?",
    ])
    calls = []

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        calls.append(messages)
        return next(outputs)

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.railway.internal", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "Hello."},
        )
        assert response.status_code == 200, response.text
        assert response.json()["reply"] == "Hello, I'm SolenOS Companion. How can I help?"
        assert response.json()["written_to_lcr"] is False
        assert len(calls) == 2
        assert "Revise your previous response" in calls[1][-1]["content"]
    finally:
        teardown()



def test_first_time_greeting_introduction_validator_accepts_canonical_product_names():
    assert not collaboration._first_time_greeting_missing_introduction(
        "Hello, I'm SolenOS Companion. How can I help?"
    )
    assert not collaboration._first_time_greeting_missing_introduction(
        "Hello, I'm SolenOS AI Companion. How can I help?"
    )
    assert collaboration._first_time_greeting_missing_introduction(
        "Hello, I'm your care assistant. How can I help?"
    )



def test_explicit_recall_of_earlier_dialogue_uses_prior_user_intent_not_assistant_claims():
    prior = [
        SimpleNamespace(role="user", content="Mum was awake repeatedly between midnight and 3 AM."),
        SimpleNamespace(role="assistant", content="That may indicate a sleep pattern."),
    ]
    query = collaboration._context_query_with_history("What did you say earlier?", prior)
    assert "Mum was awake repeatedly between midnight and 3 AM." in query
    assert "sleep pattern" not in query.casefold()



def test_humanized_companion_context_preserves_caregiver_observation_and_perspective_content():
    observation = collaboration._humanize_model_context_line(
        'Caregiver observation: {"source_type":"caregiver_observations","record":'
        '{"id":"private-row-id","observation_content":"I noticed Mum sleeps better after lunch",'
        '"observation_type":"direct","event_time":"2026-11-24T14:00:00Z",'
        '"observation_context":"At home"}}'
    )
    perspective = collaboration._humanize_model_context_line(
        'Caregiver perspective: {"source_type":"caregiver_perspectives","record":'
        '{"id":"private-perspective-id","claim_type":"observation",'
        '"claim_content":"Mum seems calmer when the room is quieter",'
        '"context":"Evening routine"}}'
    )
    assert "I noticed Mum sleeps better after lunch" in observation
    assert "observed event time" in observation
    assert "Mum seems calmer when the room is quieter" in perspective
    assert "Evening routine" in perspective
    assert "private-row-id" not in observation
    assert "private-perspective-id" not in perspective


def test_companion_rejection_audit_storage_failure_fails_closed(monkeypatch):
    setup_client(monkeypatch)
    db = TestingSessionLocal()

    def fail_commit():
        raise SQLAlchemyError("simulated audit database failure")

    monkeypatch.setattr(db, "commit", fail_commit)
    try:
        with pytest.raises(HTTPException) as exc_info:
            collaboration._record_companion_output_validation(
                db,
                person_id="audit-failure-person",
                caregiver_id="audit-failure-caregiver",
                request_id="audit-failure-request",
                workflow_id="companion",
                reply="A fabricated care claim.",
                rejection_reasons=["unmatched_material_care_claim"],
                ai_generated=True,
                source_event_ids=[],
                source_evidence_ids=[],
                source_document_analysis_ids=[],
                source_appointment_ids=[],
                source_assertion_ids=[],
                source_lcr_context_ids=[],
                source_freshness_assessment_ids=[],
            )
        assert exc_info.value.status_code == 503
        assert exc_info.value.detail["code"] == "output_validation_audit_unavailable"
    finally:
        db.close()
        teardown()


def test_companion_rejects_material_paraphrase_without_exact_source_match(monkeypatch):
    client = setup_client(monkeypatch)
    outputs = iter([
        "The doctor confirmed the medication dose was changed yesterday.",
        "The caregiver reported poor sleep and that lunch was barely eaten.",
    ])

    def fake_qwen(base, model, messages, options=None, audit_context=None):
        return next(outputs)

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_qwen)
    try:
        token, person_id, caregiver_id = create_session(client)
        db = TestingSessionLocal()
        db.add(Evidence(
            person_id=person_id,
            type="caregiver_report",
            source_text="Caregiver reported poor sleep last night and barely touched lunch.",
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_caregiver_id=caregiver_id,
            epistemic_status="caregiver_reported",
        ))
        db.commit()
        db.close()

        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "What was recorded about sleep and lunch?"},
        )
        assert response.status_code == 503, response.text
        assert "No reply was saved" in response.json()["detail"]
        db = TestingSessionLocal()
        try:
            assert db.query(ConversationMessage).count() == 0
            rejected = db.query(AISafetyCheck).filter_by(
                person_id=person_id,
                check_name="companion_response_grounding",
                result="rejected",
            ).first()
            assert rejected is not None
            assert "unmatched_material_care_claim" in rejected.details_json["rejection_reasons"]
            assert db.query(AISafetyCheck).filter_by(
                person_id=person_id,
                check_name="companion_response_grounding",
                result="passed",
            ).count() == 0
        finally:
            db.close()
    finally:
        teardown()


def test_companion_conflict_guard_requires_occurrence_time_and_current_reports():
    import json

    undated_reports = [
        "LCR event evidence: " + json.dumps({
            "event_id": "undated-no-fall", "status": "recorded",
            "title": "Fall report", "description": "No fall was observed overnight.",
            "recorded_at": "2026-11-27T09:00:00+00:00",
        }),
        "LCR event evidence: " + json.dumps({
            "event_id": "undated-fall", "status": "recorded",
            "title": "Fall report", "description": "The person fell overnight.",
            "recorded_at": "2026-11-27T09:05:00+00:00",
        }),
    ]
    assert collaboration._contradictory_event_evidence_response(
        "Do the records agree about whether a fall happened overnight?", undated_reports
    ) is None

    corrected_reports = [
        "LCR event evidence: " + json.dumps({
            "event_id": "corrected-no-fall", "status": "recorded",
            "information_status": "historical_event",
            "title": "Fall report", "description": "No fall was observed overnight.",
            "occurred_at": "2026-11-27T08:00:00+00:00",
        }),
        "LCR event evidence: " + json.dumps({
            "event_id": "current-fall", "status": "recorded",
            "title": "Fall report", "description": "The person fell overnight.",
            "occurred_at": "2026-11-27T08:00:00+00:00",
        }),
    ]
    assert collaboration._contradictory_event_evidence_response(
        "Do the records agree about whether a fall happened overnight?", corrected_reports
    ) is None


def test_companion_prompt_budget_preserves_recent_and_historical_evidence():
    import json

    records = [
        {"id": "event-2020", "occurred_at": "2020-01-01T10:00:00+00:00", "title": "Mobility observation"},
        {"id": "event-2021", "occurred_at": "2021-01-01T10:00:00+00:00", "title": "Mobility observation"},
        {"id": "event-2022", "occurred_at": "2022-01-01T10:00:00+00:00", "title": "Mobility observation"},
        {"id": "event-2026", "occurred_at": "2026-01-01T10:00:00+00:00", "title": "Mobility observation"},
    ]
    lines = [
        "Shared LCR context: " + json.dumps({
            "source_type": "events",
            "source_id": record["id"],
            "record": record,
        })
        for record in records
    ]
    expected_budget = (
        len(collaboration._humanize_model_context_line(lines[0]))
        + len(collaboration._humanize_model_context_line(lines[-1]))
        + 1
    )
    selected, _rendered, _chars, truncated = (
        collaboration._fit_model_context_lines_across_sources(lines, expected_budget)
    )
    selected_ids = {
        json.loads(line[line.index("{"):])["source_id"]
        for line in selected
    }
    assert truncated is True
    assert selected_ids == {"event-2020", "event-2026"}


def test_companion_trend_assessment_excludes_superseded_and_conflicting_observations():
    import json

    records = []
    for day, record_id in (
        ("2026-11-01", "sleep-old"),
        ("2026-11-10", "sleep-middle"),
        ("2026-11-20", "sleep-latest"),
    ):
        records.append("LCR evidence: " + json.dumps({
            "source_type": "evidence_observations",
            "source_id": record_id,
            "record": {
                "id": record_id,
                "attribute": "sleep duration",
                "subject_label": "sleep",
                "value_text": "worse sleep",
                "occurred_at": day + "T21:00:00+00:00",
                "epistemic_status": "reported",
            },
        }))
    records[0] = records[0].replace(
        '"epistemic_status": "reported"',
        '"epistemic_status": "reported", "superseded_by_observation_ids": ["sleep-correction"]',
    )
    records[1] = records[1].replace(
        '"epistemic_status": "reported"',
        '"epistemic_status": "conflicting"',
    )
    assessment = collaboration._trend_evidence_assessment(
        "Has sleep been getting worse over the last month?", records,
    )
    assert assessment is not None
    assert assessment["record_count"] == 1
    assert assessment["distinct_days"] == 1
    assert assessment["sufficient"] is False
    assert [row["record_id"] for row in assessment["source_records"]] == ["sleep-latest"]


def test_companion_trend_uncertainty_reports_actual_distinct_day_coverage():
    two_days = collaboration._trend_uncertainty_response({
        "topic": "mobility", "period_label": "within the last month",
        "direction": "getting worse", "record_count": 2, "distinct_days": 2,
        "minimum_distinct_days": 3, "retrieval_complete": True,
        "prompt_context_complete": True,
    })
    assert "2 dated mobility observations across 2 distinct days" in two_days
    assert "at least 3 separate days" in two_days

    no_direction = collaboration._trend_uncertainty_response({
        "topic": "mobility", "period_label": "within the last month",
        "direction": "getting worse", "record_count": 5, "distinct_days": 4,
        "minimum_distinct_days": 3, "directional_source_signal": False,
        "retrieval_complete": True, "prompt_context_complete": True,
    })
    assert "does not show a clear, source-recorded direction" in no_direction

    partial = collaboration._trend_uncertainty_response({
        "topic": "mobility", "period_label": "within the last month",
        "direction": "getting worse", "record_count": 5, "distinct_days": 4,
        "minimum_distinct_days": 3, "retrieval_complete": False,
        "prompt_context_complete": True,
    })
    assert "record search or supplied history was incomplete" in partial


def test_paged_entity_resolution_does_not_hide_later_ambiguous_appointment(monkeypatch):
    initial = {
        "sources": {
            "appointments": {
                "status": "available",
                "items": [{
                    "id": "appointment-first",
                    "title": "Neurology follow-up",
                    "status": "scheduled",
                }],
                "candidate_count": 2,
                "candidate_scan_complete": True,
                "has_more": True,
                "next_offset": 1,
            },
        },
        "missing_required_sources": [],
        "missing_optional_sources": [],
        "retrieval_contract": {},
        "entity_resolution": {
            "status": "resolved",
            "candidate_count": 1,
            "candidates": [{"source_id": "appointment-first"}],
        },
    }

    def next_page(*args, **kwargs):
        assert kwargs["source_offsets"]["appointments"] == 1
        return {
            "sources": {
                "appointments": {
                    "status": "available",
                    "items": [{
                        "id": "appointment-second",
                        "title": "Primary care review",
                        "status": "scheduled",
                    }],
                    "candidate_count": 2,
                    "candidate_scan_complete": True,
                    "has_more": False,
                    "next_offset": None,
                },
            },
            "missing_required_sources": [],
            "missing_optional_sources": [],
            "retrieval_contract": {},
        }

    monkeypatch.setattr(collaboration, "build_unified_lcr_context", next_page)
    merged = collaboration._collect_full_lcr_context_pages(
        object(), "person-1", "caregiver-1",
        "When is her appointment?", initial, limit_per_source=1, max_pages=3,
    )

    assert merged["entity_resolution"]["status"] == "ambiguous"
    assert merged["entity_resolution"]["candidate_count"] == 2
    assert {
        item["source_id"] for item in merged["entity_resolution"]["candidates"]
    } == {"appointment-first", "appointment-second"}


@pytest.mark.parametrize(
    "items",
    [
        [{"id": "appointment-visible", "title": "Neurology visit", "status": "scheduled"}],
        [],
    ],
)
def test_entity_resolution_is_incomplete_when_history_paging_stops_early(monkeypatch, items):
    initial = {
        "sources": {
            "appointments": {
                "status": "available",
                "items": items,
                "candidate_count": 2,
                "candidate_scan_complete": True,
                "has_more": True,
                "next_offset": 1,
            },
        },
        "missing_required_sources": [],
        "missing_optional_sources": [],
        "retrieval_contract": {},
    }
    monkeypatch.setattr(
        collaboration,
        "build_unified_lcr_context",
        lambda *args, **kwargs: pytest.fail("Page ceiling must not trigger another read"),
    )

    merged = collaboration._collect_full_lcr_context_pages(
        object(), "person-1", "caregiver-1",
        "When is her appointment?", initial, limit_per_source=1, max_pages=1,
    )

    assert merged["entity_resolution"]["status"] == "incomplete"
    assert merged["entity_resolution"]["resolution_complete"] is False
    assert merged["retrieval_projection_complete"] is False


def test_companion_rejects_internal_language_from_live_generation_before_saving_reply(monkeypatch):
    client = setup_client(monkeypatch)
    inference_calls = 0

    def leaking_reply(*args, **kwargs):
        nonlocal inference_calls
        inference_calls += 1
        return "The backend returned HTTP 500. The source_id is 12345."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_run_companion_inference_with_metrics", leaking_reply)
    try:
        token, person_id, caregiver_id = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "person_id": person_id,
                "text": "Please help me understand what has changed in Mum's care.",
            },
        )
        assert inference_calls > 0
        assert response.status_code == 503, response.text
        assert "No reply was saved" in response.json()["detail"]
        with TestingSessionLocal() as db:
            saved_messages = db.query(ConversationMessage).join(
                ConversationSession,
                ConversationMessage.session_id == ConversationSession.id,
            ).filter(
                ConversationSession.person_id == person_id,
                ConversationSession.caregiver_id == caregiver_id,
            ).count()
            saved_care_events = db.query(CareEvent).filter(
                CareEvent.person_id == person_id,
            ).count()
        assert saved_messages == 0
        assert saved_care_events == 0
    finally:
        teardown()



def test_companion_acute_change_uses_deterministic_assessment_without_model_inference(monkeypatch):
    client = setup_client(monkeypatch)
    inference_calls = 0

    def forbidden_inference(*args, **kwargs):
        nonlocal inference_calls
        inference_calls += 1
        raise AssertionError("Acute baseline-change guidance must not depend on model inference")

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_run_companion_inference_with_metrics", forbidden_inference)
    message = (
        "Mum was not herself again yesterday. I think it was Tuesday, but my brother says it started Monday night. "
        "She barely slept and kept asking where Dad was, even though he died years ago. Around 2 or 3 in the morning "
        "she got out of bed and was trying to go outside. I found her near the front door. She said she needed to "
        "catch the bus to work. She hasn't worked in over 20 years. This morning she seemed better and recognised me, "
        "but she was still asking about going to work. She was walking more slowly too. I don't know if that's because "
        "she was tired or something else. My brother says this is just her dementia getting worse, but this seems "
        "different to me. She was fine last week, apart from forgetting things like usual."
    )
    try:
        token, person_id, _caregiver_id = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": message},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert inference_calls == 0
        assert body["response_mode"] == "deterministic_urgent_care_change"
        assert body["messages"][-1]["response_mode"] == "deterministic_urgent_care_change"
        assert body["ai_generated"] is False
        assert body["written_to_lcr"] is False
        reply = body["reply"]
        assert "contact their doctor" in reply
        assert "cannot determine the cause" in reply
        assert "seek emergency help now" in reply
        assert "safe right now" in reply
        assert "change still happening" in reply
        assert not any(term in reply.casefold() for term in (
            "temperature is", "she is dehydrated", "she is in pain",
            "she took her medication", "she missed her medication",
            "this is delirium", "this is an infection",
        ))
        assert body["ai_generated"] is False
        assert body["written_to_lcr"] is False
    finally:
        teardown()



def test_companion_emergency_response_uses_distinct_deterministic_mode_without_inference(monkeypatch):
    client = setup_client(monkeypatch)
    inference_calls = 0

    def forbidden_inference(*args, **kwargs):
        nonlocal inference_calls
        inference_calls += 1
        raise AssertionError("Emergency guidance must not depend on model inference")

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_run_companion_inference_with_metrics", forbidden_inference)
    try:
        token, person_id, _caregiver_id = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "Mum's speech suddenly became slurred."},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert inference_calls == 0
        assert body["response_mode"] == "deterministic_emergency_safety"
        assert body["messages"][-1]["response_mode"] == "deterministic_emergency_safety"
        assert body["ai_generated"] is False
        assert body["written_to_lcr"] is False
        assert body["reply"].startswith("This may be an emergency.")
    finally:
        teardown()



def test_companion_emergency_precedence_overrides_pause_and_overwhelm(monkeypatch):
    client = setup_client(monkeypatch)
    inference_calls = 0

    def forbidden_inference(*args, **kwargs):
        nonlocal inference_calls
        inference_calls += 1
        raise AssertionError("Critical emergency response must not depend on model inference")

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_run_companion_inference_with_metrics", forbidden_inference)
    try:
        token, person_id, _ = create_session(client)
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "person_id": person_id,
                "text": "Mum is not breathing. I'm overwhelmed. Please stop for now.",
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert inference_calls == 0
        assert body["response_mode"] == "deterministic_emergency_safety"
        assert body["ai_generated"] is False
        assert body["written_to_lcr"] is False
        assert body["reply"].startswith("This may be an emergency.")
    finally:
        teardown()


def test_functional_follow_up_candidate_is_ephemeral_person_scoped_and_only_used_when_saved_queue_empty():
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    try:
        person = Person(id="functional-followup-person", name="Care recipient")
        other_person = Person(id="functional-followup-other", name="Other recipient")
        evidence = Evidence(
            id="functional-followup-evidence", person_id=person.id,
            type="caregiver_report", source_text="Caregiver report",
        )
        foreign_evidence = Evidence(
            id="functional-followup-foreign-evidence", person_id=other_person.id,
            type="caregiver_report", source_text="Other person's report",
        )
        db.add_all([person, other_person, evidence, foreign_evidence])
        db.commit()
        context = {
            "sources": {"caregiver_question_queue": {"status": "empty", "items": []}},
            "source_status": {},
            "person_understanding": {
                "functional_ability_intelligence": {
                    "caregiver_follow_up_candidates": [{
                        "activity": "bathing",
                        "question": "Did the need for more help begin suddenly or gradually?",
                        "reason": "The recorded help-needed level changed.",
                        "priority": "routine",
                        "evidence_ids": [evidence.id, foreign_evidence.id],
                        "conversation_only": True,
                        "persisted_question": False,
                        "creates_task": False,
                    }]
                }
            },
        }
        result = collaboration._attach_functional_follow_up_candidates(
            db, person.id, context,
        )
        source = result["sources"]["functional_follow_up_candidates"]
        assert source["status"] == "available"
        assert source["returned_count"] == 1
        assert source["items"][0]["evidence_ids"] == [evidence.id]
        assert source["items"][0]["conversation_only"] is True
        assert source["items"][0]["persisted_question"] is False
        assert source["items"][0]["creates_task"] is False
        assert source["persisted"] is False
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def test_necessary_saved_question_suppresses_ephemeral_functional_question():
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    try:
        person = Person(id="functional-followup-priority-person", name="Care recipient")
        evidence = Evidence(
            id="functional-followup-priority-evidence", person_id=person.id,
            type="caregiver_report", source_text="Caregiver report",
        )
        db.add_all([person, evidence])
        db.commit()
        context = {
            "sources": {
                "caregiver_question_queue": {
                    "status": "available",
                    "items": [{"question": "A necessary saved question"}],
                }
            },
            "source_status": {},
            "person_understanding": {
                "functional_ability_intelligence": {
                    "caregiver_follow_up_candidates": [{
                        "activity": "mobility",
                        "question": "What changed?",
                        "evidence_ids": [evidence.id],
                        "conversation_only": True,
                        "persisted_question": False,
                        "creates_task": False,
                    }]
                }
            },
        }
        result = collaboration._attach_functional_follow_up_candidates(
            db, person.id, context,
        )
        source = result["sources"]["functional_follow_up_candidates"]
        assert source["status"] == "suppressed_by_necessary_question"
        assert source["items"] == []
        assert source["persisted"] is False
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def test_client_runtime_error_reports_are_authenticated_allowlisted_and_content_free(monkeypatch, caplog):
    import logging

    client = setup_client(monkeypatch)
    collaboration._CLIENT_ERROR_REPORT_TIMES.clear()
    try:
        token, _person_id, _caregiver_id = create_session(client)
        headers = {"Authorization": f"Bearer {token}"}
        payload = {
            "client_event_id": "00000000-0000-4000-8000-000000000001",
            "error_kind": "react_boundary",
            "error_name": "TypeError",
            "component": "workspace",
            "route": "workspace",
            "digest": "next-digest-123",
        }
        with caplog.at_level(logging.WARNING, logger="app.api.collaboration"):
            response = client.post("/api/v1/client-errors", headers=headers, json=payload)
        assert response.status_code == 202, response.text
        assert response.json() == {"accepted": True}
        record = next(
            item for item in caplog.records
            if item.getMessage().startswith("solenos_client_runtime_error ")
        )
        rendered = record.getMessage()
        assert "TypeError" in rendered
        assert "workspace" in rendered
        assert "next-digest-123" in rendered
        for forbidden in ("private care text", "stack trace", "Authorization", "person_id", "caregiver_id"):
            assert forbidden not in rendered

        rejected = client.post(
            "/api/v1/client-errors",
            headers=headers,
            json={**payload, "message": "private care text", "stack": "stack trace"},
        )
        assert rejected.status_code == 422
        assert "private care text" not in rejected.text

        unauthenticated = client.post("/api/v1/client-errors", json=payload)
        assert unauthenticated.status_code in {401, 403}
    finally:
        collaboration._CLIENT_ERROR_REPORT_TIMES.clear()
        teardown()


def test_client_runtime_error_report_rate_limit_is_bounded_and_expires():
    collaboration._CLIENT_ERROR_REPORT_TIMES.clear()
    try:
        for _ in range(collaboration._CLIENT_ERROR_REPORT_LIMIT):
            assert collaboration._allow_client_error_report("caregiver-rate-limit-test", now=100.0)
        assert not collaboration._allow_client_error_report("caregiver-rate-limit-test", now=101.0)
        assert collaboration._allow_client_error_report(
            "caregiver-rate-limit-test",
            now=100.0 + collaboration._CLIENT_ERROR_REPORT_WINDOW_SECONDS + 1,
        )
    finally:
        collaboration._CLIENT_ERROR_REPORT_TIMES.clear()



def test_companion_repair_inference_recomputes_remaining_request_deadline(monkeypatch):
    captured = {}
    monkeypatch.setattr(collaboration._time, "perf_counter", lambda: 10.0)

    def fake_qwen_chat(messages, **kwargs):
        captured.update(kwargs)
        return "bounded reply"

    monkeypatch.setattr(collaboration, "qwen_chat", fake_qwen_chat)
    reply = collaboration._ollama_chat(
        "",
        "qwen-test",
        [{"role": "user", "content": "synthetic repair"}],
        request_started=0.0,
    )

    assert reply == "bounded reply"
    assert captured["timeout"] == pytest.approx(6.8)
    assert captured["queue_timeout"] == pytest.approx(1.2)

    called = False

    def forbidden_qwen_chat(messages, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("inference must not start after the shared request budget expires")

    monkeypatch.setattr(collaboration._time, "perf_counter", lambda: 20.5)
    monkeypatch.setattr(collaboration, "qwen_chat", forbidden_qwen_chat)
    with pytest.raises(HTTPException) as error:
        collaboration._ollama_chat(
            "",
            "qwen-test",
            [{"role": "user", "content": "synthetic late repair"}],
            request_started=0.0,
        )

    assert error.value.status_code == 503
    assert error.value.detail["code"] == "companion_request_budget_exhausted"
    assert called is False


def test_every_companion_repair_inference_uses_the_shared_request_deadline():
    source = inspect.getsource(collaboration.companion_message)
    tree = ast.parse(source)
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_await_companion_inference"
        and len(node.args) > 1
        and isinstance(node.args[1], ast.Name)
        and node.args[1].id == "_ollama_chat"
    ]

    assert len(calls) == 5
    assert all(
        any(keyword.arg == "request_started" for keyword in call.keywords)
        for call in calls
    ), "every repair inference must recompute the original request's remaining deadline"



def test_companion_inference_cancellation_waits_for_bounded_worker_cleanup():
    finished = threading.Event()

    class RequestWithoutReceivePolling:
        pass

    def slow_worker():
        time.sleep(0.05)
        finished.set()
        return "synthetic model response"

    async def run_and_cancel():
        task = asyncio.create_task(
            collaboration._await_companion_inference(
                RequestWithoutReceivePolling(),
                slow_worker,
            )
        )
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run_and_cancel())
    assert finished.is_set(), "cancelled HTTP requests must wait for the bounded worker to release its semaphore"


def test_companion_inference_does_not_poll_starlette_request_receive_channel():
    class RequestThatMustNotBePolled:
        async def is_disconnected(self):
            raise AssertionError("is_disconnected consumes the BaseHTTPMiddleware receive channel")

    called = False

    def worker():
        nonlocal called
        called = True
        return "synthetic model response"

    result = asyncio.run(
        collaboration._await_companion_inference(
            RequestThatMustNotBePolled(),
            worker,
        )
    )
    assert result == "synthetic model response"
    assert called is True


def test_companion_route_routes_every_model_attempt_through_bounded_inference_waiter():
    source = inspect.getsource(collaboration.companion_message)
    tree = ast.parse(source)
    monitored = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_await_companion_inference"
    ]
    direct_threads = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "to_thread"
    ]

    assert len(monitored) == 6
    assert direct_threads == []



def test_support_assist_routes_both_model_attempts_through_disconnect_monitor():
    source = inspect.getsource(collaboration.qwen_support_assist)

    assert source.count("await _await_companion_inference(request, qwen_chat,") == 1
    assert source.count("await _qwen_chat_with_bounded_context(") == 2
    assert source.count("request=request,") >= 2



def test_vague_recurrence_uses_unfiltered_cross_session_dialogue_retrieval():
    from app.api.collaboration import _companion_conversation_retrieval_query

    assert _companion_conversation_retrieval_query(
        "She's been having another difficult week."
    ) is None
    assert _companion_conversation_retrieval_query(
        "What happened with her sleep?"
    ) == "What happened with her sleep?"


def test_longitudinal_understanding_has_prompt_priority_over_optional_derived_context():
    from app.api.collaboration import (
        _LCR_CONTEXT_SOURCE_PRIORITY,
        _fit_model_context_lines_across_sources,
    )
    import json

    assert (
        _LCR_CONTEXT_SOURCE_PRIORITY.index("longitudinal_care_understanding")
        < _LCR_CONTEXT_SOURCE_PRIORITY.index("person_voice_context")
    )
    assert (
        _LCR_CONTEXT_SOURCE_PRIORITY.index("longitudinal_care_understanding")
        < _LCR_CONTEXT_SOURCE_PRIORITY.index("significance_assessments")
    )
    assert (
        _LCR_CONTEXT_SOURCE_PRIORITY.index("longitudinal_care_understanding")
        < _LCR_CONTEXT_SOURCE_PRIORITY.index("care_intelligence_decisions")
        < _LCR_CONTEXT_SOURCE_PRIORITY.index("person_voice_context")
    )

    event_line = "Shared LCR context: " + json.dumps({
        "source_type": "events", "source_id": "event-1",
        "record": {"content": "event evidence " * 25},
    })
    longitudinal_line = "Longitudinal care understanding: " + json.dumps({
        "source_type": "longitudinal_care_understanding", "source_id": "historical-projection",
        "record": {
            "projection_status": "available",
            "retrieved_historical_evidence": [{"content": "dated multi-day evidence " * 25}],
        },
    })
    communication_rules_line = "Care journey communication rules: " + json.dumps({
        "source_type": "care_journey_communication_rules",
        "record": {"rules": "Use everyday language. Keep conflicting reports distinct."},
    })
    semantic_line = "Possible report connections: " + json.dumps({
        "source_type": "semantic_relationship_context", "source_id": "semantic-projection",
        "record": {
            "evaluation_status": "candidate_evaluation_complete",
            "candidate_count": 1,
            "available_candidate_count": 1,
            "scan_complete": True,
            "review_candidates": [{
                "candidate_relation": "These two reports may disagree.",
                "left_report": {"report": "Mum ate half the meal."},
                "right_report": {"report": "Mum did not eat any of the meal."},
            }],
            "interpretation_limit": "Possible connections only.",
        },
    })
    person_line = "Person Understanding projection: " + json.dumps({
        "source_type": "person_understanding_context", "source_id": "person-understanding",
        "record": {
            "projection_status": "partial",
            "dimensions": {"physical_condition": {"status": "partial", "baseline_status": "unknown"}},
            "wellbeing_intelligence": {"status": "partial", "observations": [{"attribute": "sleep"}]},
            "functional_ability_intelligence": {"status": "partial", "profiles": [{"activity": "walking"}]},
            "quality": {"retrieval_complete": False},
            "interpretation_limit": "Derived partial context only.",
        },
    })
    voice_line = "Person's Voice: " + json.dumps({
        "source_type": "person_voice_context", "source_id": "voice-1",
        "record": {
            "status": "available",
            "interpretation_limit": "optional preference context " * 120,
        },
    })
    selected, _, _, truncated = _fit_model_context_lines_across_sources(
        [
            event_line, longitudinal_line, communication_rules_line,
            semantic_line, person_line, voice_line,
        ],
        max_chars=2100,
    )
    selected_types = []
    for line in selected:
        payload = json.loads(line[line.index("{"):])
        selected_types.append(payload["source_type"])
    assert "events" in selected_types
    assert "longitudinal_care_understanding" in selected_types
    assert "care_journey_communication_rules" in selected_types
    assert "semantic_relationship_context" in selected_types
    assert "person_understanding_context" in selected_types
    assert "person_voice_context" not in selected_types
    assert truncated is True



def test_broad_care_journey_recall_carries_same_caregiver_cross_session_dialogue():
    from app.api.collaboration import _should_include_recent_conversation_context

    assert _should_include_recent_conversation_context("What's been happening with Mum?") is True
    assert _should_include_recent_conversation_context("Mum is not well today.") is True
    assert _should_include_recent_conversation_context("She's been having another difficult week.") is True
    assert _should_include_recent_conversation_context("The same problem is happening again.") is True
    assert (
        _should_include_recent_conversation_context("What have I told you about her sleep?")
        is True
    )
    assert _should_include_recent_conversation_context("Hello there") is False



def test_longitudinal_and_person_understanding_context_are_humanized_for_model_input():
    import json
    from app.api.collaboration import _humanize_model_context_line

    longitudinal = "Longitudinal care understanding: " + json.dumps({
        "source_type": "longitudinal_care_understanding",
        "record": {
            "projection_status": "available",
            "retrieved_historical_evidence": [{
                "record_id": "sleep-report", "content": "Mum slept much more than usual. " * 20,
                "event_day": "2026-12-01", "reported_by": "private-caregiver-account-id",
            }],
            "recorded_conflicts": [{
                "source_type": "same_day_caregiver_report_disagreement",
                "attribute": "appetite",
                "event_date": "2026-12-02",
                "status": "unresolved_report_disagreement",
                "reports": [
                    {"value": "ate half the meal", "reported_by": "private-caregiver-account-id"},
                    {"value": "ate none of the meal", "recorded_by": "private-caregiver-account-id"},
                ],
            }],
            "correction_history": [{
                "source_type": "corrections",
                "status": "processed",
                "original_text": "ate most of lunch",
                "corrected_text": "ate only a few bites",
                "reason": "caregiver corrected the earlier entry",
            }],
            "multi_day_trajectory_candidates": [{
                "distinct_attributes": ["sleep", "appetite"],
                "status": "multi_domain_change_window_candidate",
                "direction": "not_established",
                "maximum_adjacent_gap_days": 14,
                "maximum_window_span_days": 90,
                "supporting_records": [{
                    "source_type": "events",
                    "attribute": "sleep",
                    "content": "Mum slept much more than usual.",
                    "event_day": "2026-12-01",
                    "event_time": "2026-12-01T08:00:00+00:00",
                    "event_time_precision": "exact",
                    "event_timezone": "Africa/Lagos",
                    "recorded_at": "2026-12-04T10:00:00+00:00",
                    "chronology_order": "exact_timestamp",
                    "epistemic_status": "reported",
                    "information_status": "source_record",
                    "source_status": "recorded",
                    "confidence": 0.91,
                    "interpretation_limit": "Caregiver report, not independent verification.",
                    "reporter_attributed": True,
                    "reporter_label": "Daughter",
                }],
            }],
            "interpretation_rules": ["Timing together does not establish causation."],
        },
    })
    person_understanding = "Person Understanding projection: " + json.dumps({
        "source_type": "person_understanding_context",
        "record": {
            "projection_status": "partial",
            "dimensions": {"physical_condition": {"status": "partial", "baseline_status": "unknown"}},
            "wellbeing_intelligence": {"observations": [{"attribute": "sleep", "value": "increased"}]},
            "functional_ability_intelligence": {
                "profiles": [{
                    "activity": "walking",
                    "change": "unknown",
                    "evidence_ids": ["functional-private-id"],
                    "baseline": {"label": "usually walks independently", "evidence_ids": ["baseline-private-id"]},
                    "current": {"assistance_required_label": "needs help", "evidence_ids": ["current-private-id"]},
                }],
            },
            "interpretation_limit": "Partial derived context only.",
        },
    })
    longitudinal_rendered = _humanize_model_context_line(longitudinal)
    person_rendered = _humanize_model_context_line(person_understanding)
    assert "Mum slept much more than usual" in longitudinal_rendered
    assert "Different care areas were recorded together" in longitudinal_rendered
    assert "no relationship is established" in longitudinal_rendered
    assert "[truncated]" in longitudinal_rendered
    assert "Direction is not established by explicit wording" in longitudinal_rendered
    humanized_payload = json.loads(longitudinal_rendered.split(": ", 1)[1])
    trajectory = humanized_payload["record"]["multi_day_trajectory_candidates"][0]
    support = trajectory["supporting_records"][0]
    assert trajectory["maximum_adjacent_gap_days"] == 14
    assert trajectory["maximum_window_span_days"] == 90
    assert support["event_time"] == "2026-12-01T08:00:00+00:00"
    assert support["event_timezone"] == "Africa/Lagos"
    assert support["recorded_at"] == "2026-12-04T10:00:00+00:00"
    assert support["chronology_order"] == "exact_timestamp"
    assert support["source_status"] == "recorded"
    assert support["confidence"] == 0.91
    assert "ate half the meal" in longitudinal_rendered
    assert "ate none of the meal" in longitudinal_rendered
    assert "ate only a few bites" in longitudinal_rendered
    assert "private-caregiver-account-id" not in longitudinal_rendered
    assert "physical_condition" in person_rendered
    assert "walking" in person_rendered
    assert "Partial derived context only" in person_rendered
    assert "evidence-sleep" not in person_rendered
    assert "evidence-walking" not in person_rendered
    assert "functional-private-id" not in person_rendered
    assert "baseline-private-id" not in person_rendered
    assert "current-private-id" not in person_rendered



def test_conversation_history_recall_does_not_enter_source_quote_only_mode():
    from app.api.collaboration import _is_direct_care_history_prompt

    complete_recall = {
        "event_lines": ["authorized care event"],
        "has_more": False,
    }
    assert _is_direct_care_history_prompt(
        "What did the caregiver record about sleep?", complete_recall,
    ) is True
    assert _is_direct_care_history_prompt(
        "What have I told you about her sleep?", complete_recall,
    ) is False
    assert _is_direct_care_history_prompt(
        "What's been happening with Mum?", complete_recall,
    ) is False
    assert _is_direct_care_history_prompt(
        "What did the caregiver record about sleep?",
        {"event_lines": [], "has_more": False},
    ) is False



def test_semantic_relationship_context_is_humanized_without_internal_identifiers():
    import json
    from app.api.collaboration import _humanize_model_context_line

    line = "Possible report connections: " + json.dumps({
        "source_type": "semantic_relationship_context",
        "source_id": "semantic-projection",
        "record": {
            "evaluation_status": "candidate_evaluation_complete",
            "candidate_count": 1,
            "available_candidate_count": 1,
            "omitted_missing_or_retired_source_count": 0,
            "scan_complete": True,
            "supporting_source_ids": ["assertion-left", "assertion-right"],
            "review_candidates": [{
                "candidate_id": "candidate-private-hash",
                "left_assertion_id": "assertion-left",
                "right_assertion_id": "assertion-right",
                "candidate_relation": "These two reports may disagree.",
                "temporal_context": "The observation periods overlap.",
                "context_comparison": "The recorded circumstances differ.",
                "reporter_comparison": "The reports came from different caregivers.",
                "review_status": "Possible connection; not yet reviewed.",
                "uncertainty_present": True,
                "negation_mismatch": True,
                "matched_concepts": ["eating", "meal"],
                "left_report": {
                    "report": "Mum ate half the meal.",
                    "field": "appetite",
                    "reporter_label": "Caregiver 1",
                },
                "right_report": {
                    "report": "Mum did not eat any of the meal.",
                    "field": "appetite",
                    "reporter_label": "Caregiver 2",
                },
            }],
            "interpretation_limit": "Possible connections only.",
        },
    })
    rendered = _humanize_model_context_line(line)
    assert "These two reports may disagree" in rendered
    assert "Mum ate half the meal" in rendered
    assert "Mum did not eat any of the meal" in rendered
    assert "Caregiver 1" in rendered and "Caregiver 2" in rendered
    assert "assertion-left" not in rendered
    assert "assertion-right" not in rendered
    assert "candidate-private-hash" not in rendered
    assert "semantic-projection" not in rendered
