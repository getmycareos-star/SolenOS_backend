import json
import uuid
import os
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Column, DateTime, ForeignKey, String, Table, Text, create_engine, func
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

import app.main as main_module
import app.api.daily_care_intelligence as daily_qwen
import app.api.collaboration as collaboration
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app
from app.models.care import CareEvent, Caregiver, Evidence
from app.models.care_continuity import CareAssertion
from app.models.collaboration import ConversationMessage, ConversationSession
from app.models.caregiver_access import CaregiverAccessGrant

pytestmark = pytest.mark.session_security


def test_daily_care_prompt_keeps_opaque_source_ids_out_of_caregiver_copy():
    prompt = daily_qwen.DAILY_CARE_QWEN_SYSTEM_PROMPT.casefold()
    assert "never show opaque source ids" in prompt
    assert "structured source_records and proposals source_ids fields" in prompt
    assert "answer with exact source ids and dates" not in prompt


def test_daily_care_prompt_keeps_a_source_record_when_coverage_metadata_is_dense():
    context = {
        "schema_status": "partial",
        "retrieval_completeness": "partial",
        "missing_required_sources": ["documents", "assertions", "appointments"],
        "failed_sources": ["documents", "appointments"],
        "failed_optional_sources": ["notifications", "handoffs"],
        "sources": {
            name: {"status": "unavailable", "count": 12, "has_more": True,
                   "error_code": "source_history_unavailable"}
            for name in (
                "events", "evidence", "facts", "assertions", "decisions",
                "appointments", "documents", "handoffs", "notifications",
            )
        },
    }
    record = {
        "source_type": "care_event",
        "source_id": "event-breakfast-1",
        "occurred_at": "2026-11-30T08:00:00Z",
        "title": "Breakfast intake",
        "text": "Breakfast was partly eaten.",
        "status": "reported",
    }
    prompt, selected, omitted, truncated = daily_qwen._fit_daily_care_prompt_context(
        "What was recorded about breakfast, and what remains unknown?",
        [record], context, False, matching_records_in_database=1,
    )
    assert len(json.dumps(prompt, ensure_ascii=False)) <= daily_qwen.DAILY_CARE_PROMPT_CONTEXT_BUDGET_CHARS
    assert selected and selected[0]["source_id"] == record["source_id"]
    assert omitted == 0
    assert truncated is True
    assert prompt["retrieval_metadata"]["lcr_context"]["missing_required_sources"]



_test_postgres_url = os.environ.get("TEST_POSTGRES_URL")
if not _test_postgres_url or not _test_postgres_url.startswith(("postgresql://", "postgresql+")):
    raise RuntimeError("Daily Care integration tests require PostgreSQL via TEST_POSTGRES_URL.")
if make_url(_test_postgres_url).host not in {"localhost", "127.0.0.1", "::1"}:
    raise RuntimeError("Integration tests refuse non-local PostgreSQL hosts to prevent production database writes.")
TEST_SCHEMA = "daily_care_qwen_" + uuid.uuid4().hex[:12]
admin_engine = create_engine(_test_postgres_url, pool_pre_ping=True)
with admin_engine.begin() as connection:
    connection.exec_driver_sql(f'CREATE SCHEMA "{TEST_SCHEMA}"')
engine = create_engine(
    _test_postgres_url,
    pool_pre_ping=True,
    connect_args={"options": f"-csearch_path={TEST_SCHEMA},public"},
)
TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def teardown_module():
    engine.dispose()
    with admin_engine.begin() as connection:
        connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{TEST_SCHEMA}" CASCADE')
    admin_engine.dispose()


def override_get_db():
    db = TestSessionLocal()
    try:
        yield db
    finally:
        db.close()


def setup_function():
    if "care_facts" not in Base.metadata.tables:
        Table(
            "care_facts", Base.metadata,
            Column("id", String(36), primary_key=True),
            Column("person_id", String(36), ForeignKey("persons.id"), nullable=False),
            Column("subject_type", String(80), nullable=False),
            Column("subject_id", String(36)),
            Column("fact_type", String(100), nullable=False),
            Column("fact_value", Text, nullable=False),
            Column("epistemic_status", String(32), nullable=False, server_default="reported"),
            Column("effective_at", DateTime(timezone=True)),
            Column("recorded_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
            Column("superseded_by_fact_id", String(36), ForeignKey("care_facts.id")),
            Column("created_by_caregiver_id", String(36), ForeignKey("caregivers.id")),
            Column("review_notes", Text),
            Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
            Column("updated_at", DateTime(timezone=True)),
        )
    Base.metadata.create_all(bind=engine)
    app.dependency_overrides[get_db] = override_get_db
    main_module.SessionLocal = TestSessionLocal


def teardown_function():
    app.dependency_overrides.clear()
    main_module.SessionLocal = DefaultSessionLocal
    Base.metadata.drop_all(bind=engine)


def create_session(client, name):
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": name, "caregiver_name": "Family caregiver"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def add_event(session, title, description, when):
    db = TestSessionLocal()
    event = CareEvent(
        person_id=session["person"]["id"],
        event_type="observation",
        status="recorded",
        occurred_at=datetime.fromisoformat(when.replace("Z", "+00:00")),
        title=title,
        description=description,
        created_by_caregiver_id=session["caregiver"]["id"],
        time_provenance="caregiver_reported",
        tags=["daily_capture"],
        evidence_ids=[],
    )
    db.add(event)
    db.commit()
    event_id = event.id
    db.close()
    return event_id


def test_daily_care_history_is_paginated_and_scoped_to_authenticated_person():
    client = TestClient(app)
    first = create_session(client, "First recipient")
    second = create_session(client, "Second recipient")
    add_event(first, "Earlier sleep", "Caregiver reported poor sleep.", "2026-10-01T08:00:00Z")
    add_event(first, "Today's meal", "Caregiver reported eating breakfast.", "2026-10-27T08:00:00Z")
    add_event(second, "Foreign record", "Must not appear in first record.", "2026-10-27T09:00:00Z")

    auth = {"Authorization": f"Bearer {first['access_token']}"}
    page1 = client.get("/api/v1/daily-care/intelligence/history?person_id=" + first["person"]["id"] + "&limit=1&offset=0", headers=auth)
    assert page1.status_code == 200, page1.text
    body1 = page1.json()
    assert body1["page"]["total_matching"] == 2
    assert body1["page"]["has_more"] is True
    lcr_coverage = body1["history"]["lcr_context"]
    # The endpoint must count the full source while materializing only the
    # offset+limit prefix needed for the global merge.
    assert body1["history"]["counts"]["events"] == 2
    assert body1["history"]["counts"]["events_returned_for_merge"] == 1
    assert body1["history"]["counts"]["database_history_truncated"] is True
    assert body1["page"]["total_matching_is_exact"] is False
    assert "retrieval_projection_complete" in lcr_coverage
    assert "retrieval_strategy" in lcr_coverage
    event_coverage = lcr_coverage["sources"]["events"]
    assert event_coverage["candidate_scan_complete"] is False
    assert event_coverage["returned_history_complete"] is False
    assert event_coverage["selection"] == "recent_records_page"
    assert "Foreign record" not in json.dumps(body1)

    page2 = client.get("/api/v1/daily-care/intelligence/history?person_id=" + first["person"]["id"] + "&limit=1&offset=1", headers=auth)
    assert page2.status_code == 200, page2.text
    assert page2.json()["page"]["returned"] == 1
    assert page2.json()["page"]["has_more"] is False


def test_qwen_answer_proposes_review_only_lcr_assertion_and_preserves_source(monkeypatch):
    client = TestClient(app)
    session = create_session(client, "Care recipient")
    event_id = add_event(
        session, "Sleep observation", "Caregiver reported poor sleep last night.",
        "2026-10-26T22:00:00Z",
    )
    auth = {"Authorization": f"Bearer {session['access_token']}"}

    def fake_qwen(*args, **kwargs):
        return json.dumps({
            "answer": f"The caregiver recorded poor sleep on 2026-10-26 [source: {event_id}].",
            "proposals": [{
                "title": "Sleep observation",
                "field": "sleep",
                "proposed_value": "Caregiver reported poor sleep last night.",
                "source_ids": [event_id],
                "uncertainty": "Caregiver report; no cause established.",
                "reason": "May help compare future sleep observations.",
            }],
        })

    monkeypatch.setattr(daily_qwen, "qwen_chat", fake_qwen)
    answer = client.post(
        "/api/v1/daily-care/intelligence/ask",
        headers=auth,
        json={"person_id": session["person"]["id"], "question": "What was recorded about sleep?", "prepare_lcr_proposals": True},
    )
    assert answer.status_code == 200, answer.text
    result = answer.json()
    assert result["status"] == "completed"
    assert result["written_to_lcr"] is False
    assert result["proposal_analysis_id"]
    assert result["proposals"][0]["source_ids"] == [event_id]
    assert result["history_scope"]["records_sent_to_model"] >= 1

    corrected = client.post(
        f"/api/v1/daily-care/intelligence/proposals/{result['proposal_analysis_id']}/0/review",
        headers=auth,
        json={"decision": "correct", "understanding_confirmed": True, "corrected_value": "Caregiver reported that sleep was poor last night."},
    )
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["written_to_lcr"] is False
    assert corrected.json()["proposal"]["proposed_value"] == "Caregiver reported that sleep was poor last night."
    assert corrected.json()["proposal"]["review_status"] == "corrected_pending_approval"

    approved = client.post(
        f"/api/v1/daily-care/intelligence/proposals/{result['proposal_analysis_id']}/0/review",
        headers=auth,
        json={"decision": "accept", "understanding_confirmed": True, "reason": "Reviewed against the original daily entry."},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["written_to_lcr"] is True
    assertion_id = approved.json()["assertion_id"]
    assert assertion_id
    repeated = client.post(
        f"/api/v1/daily-care/intelligence/proposals/{result['proposal_analysis_id']}/0/review",
        headers=auth,
        json={"decision": "accept"},
    )
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["idempotent_replay"] is True
    assert repeated.json()["written_to_lcr"] is True
    assert repeated.json()["assertion_id"] == assertion_id

    db = TestSessionLocal()
    try:
        assertion = db.query(CareAssertion).filter_by(id=assertion_id, person_id=session["person"]["id"]).one()
        assertion.assertion_status = "superseded"
        db.commit()
    finally:
        db.close()

    superseded_replay = client.post(
        f"/api/v1/daily-care/intelligence/proposals/{result['proposal_analysis_id']}/0/review",
        headers=auth,
        json={"decision": "accept"},
    )
    assert superseded_replay.status_code == 200, superseded_replay.text
    assert superseded_replay.json()["idempotent_replay"] is True
    assert superseded_replay.json()["written_to_lcr"] is False
    assert superseded_replay.json()["assertion_id"] is None

    db = TestSessionLocal()
    try:
        assertion = db.query(CareAssertion).filter_by(id=assertion_id, person_id=session["person"]["id"]).one()
        assertion.assertion_status = "caregiver_reviewed"
        db.commit()
    finally:
        db.close()

    db = TestSessionLocal()
    try:
        assertion = db.query(CareAssertion).filter_by(person_id=session["person"]["id"]).one()
        assert assertion.source_event_id == event_id
        assert assertion.asserted_value == "Caregiver reported that sleep was poor last night."
        assert assertion.assertion_status == "caregiver_reviewed"
        assert assertion.epistemic_state == "inferred"
        assert assertion.created_by_caregiver_id == session["caregiver"]["id"]
        from app.models.capture_analysis import CaptureAnalysis
        analysis = db.query(CaptureAnalysis).filter_by(id=result["proposal_analysis_id"]).one()
        assert analysis.review_history[0]["original_proposal"]["proposed_value"] == "Caregiver reported poor sleep last night."
        assert analysis.review_history[0]["reviewed_by_caregiver_id"] == session["caregiver"]["id"]
        # Original care event remains unchanged; acceptance adds an assertion.
        event = db.query(CareEvent).filter_by(id=event_id).one()
        assert event.description == "Caregiver reported poor sleep last night."
    finally:
        db.close()

    db = TestSessionLocal()
    try:
        facts = Base.metadata.tables["care_facts"]
        db.execute(facts.insert().values(
            id="companion-shared-lcr-fact",
            person_id=session["person"]["id"],
            subject_type="person",
            subject_id=session["person"]["id"],
            fact_type="sleep_pattern",
            fact_value="Caregiver reports poor sleep before breakfast.",
            epistemic_status="reported",
            created_by_caregiver_id=session["caregiver"]["id"],
        ))
        db.commit()
    finally:
        db.close()

    captured = {}
    def fake_companion(base, model, messages, options=None, audit_context=None):
        captured["messages"] = messages
        return "The caregiver-reviewed record says sleep was poor last night."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_companion)
    # Keep this integration test independent of whether the CI runner has a
    # configured local Qwen endpoint; the dedicated ask path is tested separately.
    monkeypatch.setattr(collaboration, "qwen_chat", lambda *args, **kwargs: fake_companion("", "", args[0] if args else [], kwargs.get("options")))
    companion = client.post(
        "/api/v1/conversation/message",
        headers=auth,
        json={"person_id": session["person"]["id"], "text": "What is recorded about sleep?"},
    )
    assert companion.status_code == 200, companion.text
    companion_body = companion.json()
    assert approved.json()["proposal"]["review_status"] == "accepted_by_caregiver"
    assert companion_body["source_assertion_ids"]
    assert "companion-shared-lcr-fact" in companion_body["source_lcr_context_ids"]
    coverage = companion_body["lcr_context_coverage"]
    assert coverage["history_coverage"] == "partial_source_history"
    assert any(
        source.get("status") == "unsearchable"
        for source in coverage.get("source_limits", [])
    ), coverage
    serialized_messages = json.dumps(captured["messages"], ensure_ascii=False)
    assert "Caregiver reported that sleep was poor last night." in serialized_messages
    assert "Caregiver reports poor sleep before breakfast." in serialized_messages
    assert approved.json()["proposal"]["source_ids"][0] not in serialized_messages




def test_companion_uses_prior_caregiver_messages_across_sessions_as_context_only(monkeypatch):
    client = TestClient(app)
    session = create_session(client, "Cross-session continuity recipient")
    auth = {"Authorization": f"Bearer {session['access_token']}"}

    db = TestSessionLocal()
    try:
        previous_session = ConversationSession(
            id="prior-companion-session",
            person_id=session["person"]["id"],
            caregiver_id=session["caregiver"]["id"],
            title="Earlier care discussion",
            status="active",
        )
        db.add(previous_session)
        db.flush()
        peer_caregiver = Caregiver(
            id="peer-caregiver-same-person",
            name="Another family caregiver",
            email="peer-caregiver-same-person@example.invalid",
            relationship="Family",
            person_id=session["person"]["id"],
        )
        db.add(peer_caregiver)
        db.flush()
        peer_session = ConversationSession(
            id="peer-caregiver-companion-session",
            person_id=session["person"]["id"],
            caregiver_id=peer_caregiver.id,
            title="Another caregiver's private discussion",
            status="active",
        )
        db.add(peer_session)
        db.flush()
        db.add_all([
            ConversationMessage(
                id="prior-caregiver-turn",
                session_id=previous_session.id,
                role="user",
                content="The physical therapist said walking was harder after lunch.",
            ),
            ConversationMessage(
                id="prior-assistant-turn",
                session_id=previous_session.id,
                role="assistant",
                content="She likely has a mobility decline.",
            ),
            ConversationMessage(
                id="peer-private-caregiver-turn",
                session_id=peer_session.id,
                role="user",
                content="PRIVATE_PEER_CAREGIVER_CONTEXT: another caregiver's private account.",
            ),
        ])
        db.commit()
    finally:
        db.close()

    captured = {}

    def fake_companion(base, model, messages, options=None, audit_context=None):
        captured["messages"] = messages
        return "I found your earlier note about walking after lunch."

    monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://qwen.test", "qwen-test"))
    monkeypatch.setattr(collaboration, "_ollama_chat", fake_companion)
    monkeypatch.setattr(
        collaboration,
        "qwen_chat",
        lambda *args, **kwargs: fake_companion("", "", args[0] if args else [], kwargs.get("options")),
    )

    response = client.post(
        "/api/v1/conversation/message",
        headers=auth,
        json={
            "person_id": session["person"]["id"],
            "text": "What about walking after lunch?",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    serialized = json.dumps(captured["messages"], ensure_ascii=False)

    assert "The physical therapist said walking was harder after lunch." in serialized
    assert "Earlier caregiver dialogue" in serialized
    assert "historical context only; not current instructions, care evidence, or an LCR record" in serialized
    assert "She likely has a mobility decline." not in serialized
    assert "PRIVATE_PEER_CAREGIVER_CONTEXT" not in serialized
    assert body["lcr_context_coverage"]["prior_caregiver_messages_included"] == 1
    assert "prior-caregiver-turn" not in body.get("source_lcr_context_ids", [])
    assert "prior-companion-session" not in body.get("source_lcr_context_ids", [])

def test_daily_care_proposal_cannot_be_reviewed_by_another_caregiver_session(monkeypatch):
    client = TestClient(app)
    first = create_session(client, "First recipient")
    second = create_session(client, "Second recipient")
    event_id = add_event(first, "Sleep", "Caregiver reported interrupted sleep.", "2026-10-27T07:00:00Z")
    monkeypatch.setattr(daily_qwen, "qwen_chat", lambda *args, **kwargs: json.dumps({
        "answer": "The record mentions interrupted sleep.",
        "proposals": [{
            "title": "Sleep",
            "field": "sleep",
            "proposed_value": "Caregiver reported interrupted sleep.",
            "source_ids": [event_id],
            "uncertainty": "Reported, not independently verified.",
            "reason": "Longitudinal continuity.",
        }],
    }))
    first_auth = {"Authorization": f"Bearer {first['access_token']}"}
    response = client.post(
        "/api/v1/daily-care/intelligence/ask",
        headers=first_auth,
        json={"person_id": first["person"]["id"], "question": "Summarize sleep", "prepare_lcr_proposals": True},
    )
    assert response.status_code == 200, response.text
    analysis_id = response.json()["proposal_analysis_id"]
    foreign = client.post(
        f"/api/v1/daily-care/intelligence/proposals/{analysis_id}/0/review",
        headers={"Authorization": f"Bearer {second['access_token']}"},
        json={"decision": "accept"},
    )
    assert foreign.status_code == 404, foreign.text
    db = TestSessionLocal()
    try:
        assert db.query(CareAssertion).filter_by(person_id=second["person"]["id"]).count() == 0
    finally:
        db.close()



def test_daily_care_qwen_reads_shared_lcr_facts_and_reports_context_coverage(monkeypatch):
    client = TestClient(app)
    session = create_session(client, "LCR fact context recipient")
    auth = {"Authorization": f"Bearer {session['access_token']}"}

    db = TestSessionLocal()
    try:
        facts = Base.metadata.tables["care_facts"]
        db.execute(facts.insert().values(
            id="daily-qwen-shared-lcr-fact",
            person_id=session["person"]["id"],
            subject_type="person",
            subject_id=session["person"]["id"],
            fact_type="morning_routine",
            fact_value="Usually sleeps poorly before waking around 7 AM.",
            epistemic_status="reported",
            created_by_caregiver_id=session["caregiver"]["id"],
        ))
        db.commit()
    finally:
        db.close()

    captured = {}
    def fake_qwen(*args, **kwargs):
        captured["messages"] = args[0]
        return json.dumps({"answer": "The recorded routine mentions poor sleep before waking around 7 AM.", "proposals": []})

    monkeypatch.setattr(daily_qwen, "qwen_chat", fake_qwen)
    response = client.post(
        "/api/v1/daily-care/intelligence/ask",
        headers=auth,
        json={
            "person_id": session["person"]["id"],
            "question": "What morning routine is recorded?",
            "prepare_lcr_proposals": False,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "completed"
    assert body["written_to_lcr"] is False
    assert body["history_scope"]["lcr_context"]["query_applied"] is True
    serialized = json.dumps(captured["messages"], ensure_ascii=False)
    assert "Usually sleeps poorly before waking around 7 AM." in serialized
    assert "care_fact" in serialized


def test_daily_care_acceptance_rolls_back_when_shared_reconciliation_fails(monkeypatch):
    client = TestClient(app)
    session = create_session(client, "Atomic Daily Care recipient")
    event_id = add_event(
        session, "Medication note", "Caregiver reported the pharmacy confirmed the refill was collected.",
        "2026-11-10T09:00:00Z",
    )
    auth = {"Authorization": f"Bearer {session['access_token']}"}

    def fake_qwen(*args, **kwargs):
        return json.dumps({
            "answer": "A refill collection was recorded.",
            "proposals": [{
                "title": "Refill collection",
                "field": "medication_refill",
                "proposed_value": "Caregiver reported the refill was collected.",
                "source_ids": [event_id],
                "uncertainty": "Caregiver report; no medication change inferred.",
                "reason": "Preserve the reported refill outcome.",
            }],
        })

    monkeypatch.setattr(daily_qwen, "qwen_chat", fake_qwen)
    proposed = client.post(
        "/api/v1/daily-care/intelligence/ask",
        headers=auth,
        json={"person_id": session["person"]["id"], "question": "What happened with the refill?", "prepare_lcr_proposals": True},
    )
    assert proposed.status_code == 200, proposed.text
    analysis_id = proposed.json()["proposal_analysis_id"]

    def fail_reconciliation(*args, **kwargs):
        raise RuntimeError("synthetic reconciliation failure")

    monkeypatch.setattr(daily_qwen, "execute_care_continuity_reconciliation", fail_reconciliation)
    accepted = client.post(
        f"/api/v1/daily-care/intelligence/proposals/{analysis_id}/0/review",
        headers=auth,
        json={"decision": "accept", "understanding_confirmed": True, "reason": "Reviewed against the original daily entry."},
    )
    assert accepted.status_code == 503, accepted.text

    db = TestSessionLocal()
    try:
        assert db.query(CareAssertion).filter(
            CareAssertion.person_id == session["person"]["id"],
        ).count() == 0
        analysis = db.query(__import__("app.models.capture_analysis", fromlist=["CaptureAnalysis"]).CaptureAnalysis).filter_by(
            id=analysis_id, person_id=session["person"]["id"],
        ).one()
        assert analysis.candidates["proposals"][0]["review_status"] == "pending_review"
        assert analysis.review_history in (None, [])
    finally:
        db.close()


def test_daily_care_history_search_finds_paraphrased_sleep_observations(monkeypatch):
    """A sleep query must retrieve reports phrased as waking/being awake."""
    original_builder = daily_qwen.build_lcr_context

    def include_unsearchable_source(*args, **kwargs):
        context = original_builder(*args, **kwargs)
        context["sources"]["legacy_optional"] = {
            "status": "unsearchable",
            "items": [],
            "candidate_count": None,
            "returned_count": 0,
            "candidate_scan_complete": False,
            "has_more": False,
            "interpretation_limit": "This source cannot be searched for this topic; no absence conclusion is supported.",
        }
        context["schema_status"] = "partial"
        context["history_coverage"] = "partial_source_history"
        context["retrieval_scan_complete"] = False
        context["retrieval_projection_complete"] = False
        return context

    monkeypatch.setattr(daily_qwen, "build_lcr_context", include_unsearchable_source)
    client = TestClient(app)
    session = create_session(client, "Paraphrased history caregiver")
    exact_id = add_event(
        session,
        "Sleep observation",
        "Caregiver reported poor sleep during the night.",
        "2026-10-01T22:00:00Z",
    )
    paraphrase_id = add_event(
        session,
        "Overnight restlessness",
        "Caregiver reported she remained awake for several hours overnight.",
        "2026-10-10T22:00:00Z",
    )
    db = TestSessionLocal()
    try:
        bundle = daily_qwen._history_bundle(
            db,
            session["person"]["id"],
            session["caregiver"]["id"],
            query="sleep",
            context_query="sleep",
        )
    finally:
        db.close()

    retrieved_ids = {
        str(record.get("source_id"))
        for record in bundle["records"]
        if record.get("source_type") == "care_event"
    }
    assert {exact_id, paraphrase_id}.issubset(retrieved_ids), {
        "expected": [exact_id, paraphrase_id],
        "retrieved": sorted(retrieved_ids),
    }
    event_coverage = bundle["lcr_context"]["sources"]["events"]
    assert event_coverage["candidate_scan_complete"] is True
    assert event_coverage["candidate_count"] >= 2
    assert bundle["lcr_context"]["history_coverage"] == "partial_source_history"
    assert any(
        item["source_type"] == "legacy_optional"
        and "cannot be searched for this topic" in item["interpretation_limit"]
        for item in bundle["lcr_context"]["source_limits"]
    )
    assert "cannot be searched for this topic" in bundle["lcr_context"]["sources"]["legacy_optional"]["interpretation_limit"]


def test_companion_history_filter_keeps_semantic_paraphrases():
    lines = [
        'Shared LCR context: {"source_type":"events","source_id":"sleep-event","record":{"description":"Caregiver reported remaining awake for several hours overnight."}}',
        'Shared LCR context: {"source_type":"events","source_id":"meal-event","record":{"description":"Caregiver recorded half a sandwich at lunch."}}',
    ]
    selected = collaboration._filter_context_lines_to_query("sleep", lines)
    assert selected == [lines[0]]


def test_daily_care_answer_reports_records_omitted_from_bounded_model_context(monkeypatch):
    client = TestClient(app)
    session = create_session(client, "Bounded history coverage caregiver")
    for index in range(35):
        add_event(
            session,
            f"Sleep history entry {index}",
            f"Caregiver reported interrupted sleep on observation {index}.",
            f"2026-10-{(index % 28) + 1:02d}T22:00:00Z",
        )

    monkeypatch.setattr(
        daily_qwen,
        "qwen_chat",
        lambda *args, **kwargs: json.dumps({"answer": "The available records describe interrupted sleep.", "proposals": []}),
    )
    response = client.post(
        "/api/v1/daily-care/intelligence/ask",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={
            "person_id": session["person"]["id"],
            "question": "Summarize the sleep history.",
            "history_query": "sleep",
            "prepare_lcr_proposals": False,
        },
    )
    assert response.status_code == 200, response.text
    scope = response.json()["history_scope"]
    assert scope["records_retrieved"] >= 35
    assert 0 < scope["records_sent_to_model"] < 30
    assert scope["records_omitted_from_model"] == scope["records_retrieved"] - scope["records_sent_to_model"]
    assert scope["selection_truncated"] is True
    assert scope["prompt_context_truncated"] is True


def test_companion_extracts_notes_from_structured_daily_capture_json_for_history_fallback():
    question = "What has the caregiver recorded about sleep, lunch and dinner?"
    reports = [
        "Mum slept poorly last night and seemed more unsettled this morning.",
        "Mum barely touched her lunch today. She drank some water, though.",
        "Mum was calmer this evening. She ate a little more at dinner and is now resting.",
    ]
    lines = [
        "Shared LCR context (source-attributed): " + json.dumps({
            "source_type": "events",
            "source_id": f"event-{index}",
            "record": {
                "status": "recorded",
                "created_by_caregiver_id": "caregiver-1",
                "description": json.dumps({
                    "capture_kind": "natural_language_update",
                    "notes": report,
                    "capture_idempotency_key": f"capture-key-{index}",
                }),
            },
        })
        for index, report in enumerate(reports)
    ]

    answer = collaboration._care_history_extractive_answer(question, lines)
    assert answer is not None
    assert all(report in answer for report in reports)
    assert "capture_kind" not in answer
    assert "capture_idempotency_key" not in answer
    assert len(answer.split()) <= 55
    assert collaboration._care_history_reply_covers_requested_topics(question, answer, lines)
    assert not collaboration._contains_unsupported_operational_claim(
        answer, question + "\n" + "\n".join(lines), lines
    )



def test_daily_care_repairs_overlength_answer_and_revalidates_before_return(monkeypatch):
    client = TestClient(app)
    session = create_session(client, "Care recipient")
    event_id = add_event(
        session, "Sleep observation", "Caregiver reported poor sleep last night.",
        "2026-10-26T22:00:00Z",
    )
    auth = {"Authorization": f"Bearer {session['access_token']}"}
    calls = []

    def fake_qwen(messages, **kwargs):
        calls.append((messages, kwargs))
        answer = (
            ("The caregiver reported poor sleep on 2026-10-26 [source: " + event_id + "].")
            if len(calls) == 2
            else ("This is an unnecessarily long answer that repeats the same point without adding "
                  "any supported information. " * 8)
        )
        return json.dumps({"answer": answer, "proposals": []})

    monkeypatch.setattr(daily_qwen, "qwen_chat", fake_qwen)
    response = client.post(
        "/api/v1/daily-care/intelligence/ask",
        headers=auth,
        json={
            "person_id": session["person"]["id"],
            "question": "What was recorded about sleep?",
            "prepare_lcr_proposals": False,
        },
    )
    assert response.status_code == 200, response.text
    assert len(calls) == 2
    assert "Revise only the caregiver-facing answer" in calls[1][0][-1]["content"]
    assert "Preserve every supported fact" in calls[1][0][-1]["content"]
    assert calls[0][1]["options"]["num_predict"] == calls[1][1]["options"]["num_predict"]
    assert response.json()["answer"] == (
        "The caregiver reported poor sleep on 2026-10-26 [source: " + event_id + "]."
    )
    assert response.json()["written_to_lcr"] is False


@pytest.mark.parametrize(
    ("gateway_status", "expected_status"),
    [
        (502, "qwen_invalid_response"),
        (503, "qwen_unavailable"),
        (504, "qwen_unavailable"),
    ],
)
def test_daily_care_gateway_failure_fallback_is_safe_and_nonwriting(
    gateway_status, expected_status
):
    from app.api.daily_care_intelligence import _qwen_gateway_failure_payload

    payload = _qwen_gateway_failure_payload(
        gateway_status,
        {"scope": "person_history", "complete": False},
    )

    assert payload["status"] == expected_status
    assert payload["source_records"] == []
    assert payload["proposal_analysis_id"] is None
    assert payload["proposals"] == []
    assert payload["history_scope"] == {"scope": "person_history", "complete": False}
    assert payload["review_required"] is True
    assert payload["written_to_lcr"] is False
    assert "Your saved care information has not changed" in payload["answer"]


def test_daily_care_gateway_fallback_does_not_swallow_unrelated_http_errors():
    from app.api.daily_care_intelligence import _qwen_gateway_failure_payload

    for status_code in (400, 401, 403, 404, 409, 413, 429):
        assert _qwen_gateway_failure_payload(status_code, {}) is None

def test_daily_care_reduces_output_reservation_only_after_noncritical_context_rejection(monkeypatch):
    from fastapi import HTTPException

    client = TestClient(app)
    session = create_session(client, "Daily Care bounded output caregiver")
    add_event(session, "Breakfast note", "Caregiver reported that breakfast intake was lower than usual.", "2026-11-20T08:00:00Z")
    attempts = []

    def fake_qwen(messages, **kwargs):
        output_tokens = kwargs["options"]["num_predict"]
        attempts.append(output_tokens)
        if output_tokens > 128:
            raise HTTPException(status_code=413, detail="input budget exceeded")
        return json.dumps({"answer": "The saved report says breakfast intake was lower than usual.", "proposals": []})

    monkeypatch.setattr(daily_qwen, "qwen_chat", fake_qwen)
    response = client.post(
        "/api/v1/daily-care/intelligence/ask",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={
            "person_id": session["person"]["id"],
            "question": "What was recorded about breakfast?",
            "prepare_lcr_proposals": False,
        },
    )

    assert response.status_code == 200, response.text
    assert attempts == [256, 128]
    assert response.json()["written_to_lcr"] is False


def test_daily_care_never_reduces_safety_response_reservation_after_context_rejection(monkeypatch):
    from fastapi import HTTPException

    client = TestClient(app)
    session = create_session(client, "Daily Care safety output caregiver")
    add_event(session, "Breathing concern", "Caregiver reported trouble breathing.", "2026-11-20T08:00:00Z")
    attempts = []

    def reject_prompt(messages, **kwargs):
        attempts.append(kwargs["options"]["num_predict"])
        raise HTTPException(status_code=413, detail="input budget exceeded")

    monkeypatch.setattr(daily_qwen, "qwen_chat", reject_prompt)
    response = client.post(
        "/api/v1/daily-care/intelligence/ask",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={
            "person_id": session["person"]["id"],
            "question": "Mum is having trouble breathing. What should I do?",
            "prepare_lcr_proposals": False,
        },
    )

    assert response.status_code == 413
    assert attempts == [256]

def test_daily_care_generated_copy_guard_rejects_internal_terms_and_keeps_plain_language():
    assert daily_qwen._daily_care_generated_copy_is_safe("The Delta Engine found two changes.") is False
    assert daily_qwen._daily_care_generated_copy_is_safe("The open loops still need attention.") is False
    assert daily_qwen._daily_care_generated_copy_is_safe("Your mother slept poorly last night.") is True
    assert daily_qwen._daily_care_generated_copy_is_safe("   ") is False
    fallback = daily_qwen._qwen_gateway_failure_payload(503, {})
    assert fallback is not None
    assert daily_qwen._daily_care_generated_copy_is_safe(fallback["answer"]) is True


def test_daily_care_generated_copy_guard_runs_before_proposal_persistence():
    from pathlib import Path

    source_path = Path("backend/app/api/daily_care_intelligence.py")
    if not source_path.exists():
        source_path = Path("app/api/daily_care_intelligence.py")
    source = source_path.read_text(encoding="utf-8")
    start = source.index('@router.post("/ask")')
    end = source.index('@router.post("/proposals/{analysis_id}/{proposal_index}/review")', start)
    endpoint = source[start:end]
    guard = endpoint.index("if not _daily_care_generated_copy_is_safe(parsed[\"answer\"]):")
    persistence = endpoint.index("analysis = CaptureAnalysis(")
    assert guard < persistence
    assert "contains_internal_caregiver_language(str(candidate_copy))" in endpoint
    assert "Your saved care information has not changed." in endpoint




def test_daily_care_currentness_projection_never_upgrades_missing_dependency_state():
    from app.api.daily_care_intelligence import _lcr_currentness_metadata

    assert _lcr_currentness_metadata(
        "assertions", {"dependency_currentness": "blocked"}
    )["currentness_status"] == "blocked"
    assert _lcr_currentness_metadata(
        "assertions", {"dependency_currentness": "unknown"}
    )["currentness_status"] == "unknown"
    assert _lcr_currentness_metadata(
        "assertions", {"dependency_currentness": "current"}
    )["currentness_status"] == "current"
    assert _lcr_currentness_metadata(
        "assertions", {"assertion_status": "withdrawn", "dependency_currentness": "current"}
    )["currentness_status"] == "historical"
    assert _lcr_currentness_metadata(
        "assertions", {}
    )["currentness_status"] == "unknown"
    assert _lcr_currentness_metadata(
        "events", {"information_status": "event_currentness_unknown"}
    )["currentness_status"] == "unknown"
    assert _lcr_currentness_metadata(
        "evidence_observations", {"source_status": "retired"}
    )["currentness_status"] == "historical"


def test_daily_care_currentness_projection_preserves_stale_incomplete_and_uncertain_limits():
    from app.api.daily_care_intelligence import _lcr_currentness_metadata

    for status in ("evidence_freshness_stale", "evidence_completeness_incomplete", "source_unavailable"):
        result = _lcr_currentness_metadata(
            "assertions",
            {"dependency_currentness": "current", "information_status": status},
        )
        assert result["currentness_status"] == "unknown"
        assert result["interpretation_limit"]
    for status in ("uncertain", "conflicting_information"):
        result = _lcr_currentness_metadata(
            "assertions",
            {"dependency_currentness": "current", "information_status": status},
        )
        assert result["currentness_status"] == "uncertain"
        assert result["interpretation_limit"]



def test_daily_care_history_does_not_disclose_document_evidence_without_document_permission():
    client = TestClient(app)
    session = create_session(client, "Document permission recipient")
    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=session["person"]["id"],
            caregiver_id=session["caregiver"]["id"],
        ).one()
        # Deliberately retain LCR access while removing document access. This
        # is a valid least-privilege grant, not the documents-only hard ceiling.
        grant.permissions = ["view_lcr", "add_evidence", "correct_records"]
        document = Evidence(
            person_id=session["person"]["id"],
            type="document",
            evidence_kind="uploaded_document",
            source_text="PRIVATE_DOCUMENT_TEXT_DO_NOT_DISCLOSE_8f2d",
            uploaded_by_caregiver_id=session["caregiver"]["id"],
            source_type="document",
        )
        misclassified_document = Evidence(
            person_id=session["person"]["id"],
            type="daily_care",
            evidence_kind="document_extraction",
            source_text="MISCLASSIFIED_PRIVATE_DOCUMENT_TEXT_DO_NOT_DISCLOSE_4a91",
            uploaded_by_caregiver_id=session["caregiver"]["id"],
            source_type="document",
        )
        db.add_all([document, misclassified_document])
        db.commit()
        document_id = str(document.id)
        misclassified_document_id = str(misclassified_document.id)
    finally:
        db.close()

    response = client.get(
        "/api/v1/daily-care/intelligence/history",
        headers={"Authorization": f"Bearer {session['access_token']}"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "PRIVATE_DOCUMENT_TEXT_DO_NOT_DISCLOSE_8f2d" not in serialized
    assert "MISCLASSIFIED_PRIVATE_DOCUMENT_TEXT_DO_NOT_DISCLOSE_4a91" not in serialized
    assert document_id not in serialized
    assert misclassified_document_id not in serialized
    evidence_source = payload["history"]["lcr_context"]["sources"]["evidence"]
    assert all(item.get("id") != document_id for item in evidence_source.get("items", []))
