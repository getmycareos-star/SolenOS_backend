import json
import hashlib
import uuid
import pytest
from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text, inspect
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.core.database import Base, get_db, SessionLocal as DefaultSessionLocal
from app.main import app
from app.models.care import CareEvent, Caregiver, Correction, Evidence
from app.models.capture_analysis import CaptureAnalysis
from app.models.collaboration import EvidenceUpload
from app.models.action import Action
from app.models.care_continuity import EvidenceFreshnessPolicy, EvidenceFreshnessAssessment, EvidenceReviewRecord, EvidenceClaimAssessment, EvidenceCompletenessPolicy, EvidenceCompletenessAssessment, CareAssertion, CareRecordRelationship
from app.models.caregiver_intelligence import CaregiverProfile, CaregiverRole, CaregiverResponsibility, CaregiverHandoff
from app.models.caregiver_access import CaregiverAccessGrant
from app.core.caregiver_enums import CaregiverRoleType, ResponsibilityStatus, ResponsibilityAcceptanceStatus, HandoffAcceptanceStatus
from app.services.caregiver_profile_identity import ensure_caregiver_profile_for_session
from app.models.time_location import Appointment
from app.models.uncertainty import OpenQuestion
from app.models.open_loop import OpenLoopRecord
from app.models.open_loop_intelligence import OpenLoopIntelligence
import app.api.handoff_drafts as handoff_drafts

engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def override_get_db():
    db = TestSessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def client():
    Base.metadata.create_all(bind=engine)
    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS care_facts (
                id VARCHAR(36) PRIMARY KEY,
                person_id VARCHAR(255) NOT NULL,
                subject_type VARCHAR(80),
                subject_id VARCHAR(255),
                fact_type VARCHAR(100),
                fact_value TEXT,
                epistemic_status VARCHAR(40),
                effective_at DATETIME,
                recorded_at DATETIME,
                created_at DATETIME,
                updated_at DATETIME,
                superseded_by_fact_id VARCHAR(36),
                created_by_caregiver_id VARCHAR(255),
                review_notes TEXT
            )
        """))
    app.dependency_overrides[get_db] = override_get_db
    main_module.SessionLocal = TestSessionLocal
    with TestClient(app) as test_client:
        created = test_client.post(
            "/api/v1/sessions/anonymous",
            json={"name": "Care recipient", "caregiver_name": "Family caregiver"},
        )
        assert created.status_code == 201, created.text
        yield test_client, created.json()
    app.dependency_overrides.clear()
    main_module.SessionLocal = DefaultSessionLocal
    Base.metadata.drop_all(bind=engine)


def test_draft_requires_session(client):
    test_client, _ = client
    response = test_client.post("/api/v1/handoff-drafts/prepare", json={})
    assert response.status_code == 401, response.text


@pytest.mark.parametrize("audience, expected_sections", [
    ("family", {"start_here", "daily_routine", "health_medication", "next_actions", "receipt"}),
    ("professional", {"transition_summary", "provenance", "medication_reconciliation", "action_register", "integrity", "receipt"}),
])
def test_draft_returns_audience_specific_template_and_explicit_unassessed_sections(client, audience, expected_sections):
    test_client, session = client
    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={"purpose": "family_transition", "audience": audience, "window_days": 30},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["audience"] == audience
    sections = {section["key"]: section for section in body["template_sections"]}
    assert expected_sections.issubset(sections)
    assert all(section["required_fields"] for section in body["template_sections"])
    if audience == "family":
        assert "Recorded medication information and review status" in sections["health_medication"]["required_fields"]
        assert "Verified medication list" not in sections["health_medication"]["required_fields"]
    # The canonical medication projection is connected; allergy coverage remains unavailable.
    assert body["source_statuses"]["medications"]["status"] == "empty"
    assert body["source_statuses"]["allergies"]["status"] == "unavailable"
    if audience == "professional":
        assert sections["medication_reconciliation"]["coverage_status"] == "no_records_returned"
    else:
        assert sections["health_medication"]["coverage_status"] == "no_records_returned"
    assert "allergy information is not available from a connected source" in (
        sections["medication_reconciliation"]["coverage_note"]
        if audience == "professional" else sections["health_medication"]["coverage_note"]
    ).lower()
    assert all("still requires review" in section["coverage_note"] for section in body["template_sections"])


def test_professional_audience_draft_cannot_be_approved_for_caregiver_delivery(client):
    from app.models.privacy_delivery import HandoffDraft

    test_client, session = client
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    db = TestSessionLocal()
    try:
        draft_id = str(uuid.uuid4())
        db.add(HandoffDraft(
            id=draft_id,
            person_id=person_id,
            caregiver_id=caregiver_id,
            request_id=f"professional-boundary-{uuid.uuid4()}",
            request_fingerprint="a" * 64,
            purpose="family_transition",
            audience="professional",
            window_days=30,
            structured_content={},
            source_snapshot={},
            generation_metadata={},
            generation_status="generated",
            validation_status="exact_quote_reference_validation_passed",
            review_status="pending_review",
            revision_number=1,
        ))
        db.commit()
    finally:
        db.close()

    response = test_client.post(
        f"/api/v1/handoff-drafts/{draft_id}/approve",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={
            "recipient_caregiver_ids": ["not-a-professional-identity"],
            "scope": ["lcr_summary"],
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        },
    )
    assert response.status_code == 409, response.text
    assert "verified professional recipient identity" in response.json()["detail"].lower()


def test_handoff_withholds_assertions_whose_evidence_was_deleted(client):
    test_client, session = client
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    with TestSessionLocal() as db:
        evidence = Evidence(
            person_id=person_id, type="text", source_text="Withdrawn source text",
            uploaded_by_caregiver_id=caregiver_id,
            evidence_status="deleted_by_caregiver", epistemic_status="reported",
        )
        db.add(evidence)
        db.flush()
        claim = CareAssertion(
            person_id=person_id, subject_type="person", subject_id=person_id,
            field="mobility", asserted_value="Requires two-person support",
            source_label="Caregiver report", evidence_ids=[evidence.id],
            assertion_status="accepted", epistemic_state="reported",
            created_by_caregiver_id=caregiver_id,
        )
        db.add(claim)
        db.commit()
        claim_id = claim.id
    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={"purpose": "family_transition", "window_days": 30},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert all(item["source_id"] != claim_id for item in body["source_references"])
    assert body["source_statuses"]["care_assertions"]["status"] == "partial"
    assert body["source_statuses"]["care_assertions"]["withheld_claims"]["blocked"] >= 1
    assert body["retrieval_complete"] is False


def test_draft_is_read_only_and_only_includes_records_for_session_person(client):
    test_client, session = client
    token = session["access_token"]
    person_id = session["person"]["id"]
    with engine.begin() as connection:
        connection.execute(
            text("""INSERT INTO care_facts
                (id, person_id, subject_type, fact_type, fact_value, epistemic_status, created_at)
                VALUES (:id, :person_id, :subject_type, :fact_type, :fact_value, :status, :created_at)"""),
            {
                "id": "owned-fact",
                "person_id": person_id,
                "subject_type": "care_recipient",
                "fact_type": "caregiver_observation",
                "fact_value": "Breakfast was mostly uneaten",
                "status": "reported",
                "created_at": "2026-10-26 08:00:00",
            },
        )
        connection.execute(
            text("""INSERT INTO care_facts
                (id, person_id, subject_type, fact_type, fact_value, epistemic_status, created_at)
                VALUES (:id, :person_id, :subject_type, :fact_type, :fact_value, :status, :created_at)"""),
            {
                "id": "other-person-fact",
                "person_id": "another-person",
                "subject_type": "care_recipient",
                "fact_type": "private",
                "fact_value": "MUST NOT LEAK",
                "status": "reported",
                "created_at": "2026-10-26 08:00:00",
            },
        )
    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {token}"},
        json={"purpose": "family_transition", "window_days": 90},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["read_only"] is True
    assert body["creates_handoff"] is False
    assert body["updates_lcr"] is False
    assert any(item["source_id"] == "owned-fact" for item in body["source_references"])
    assert all(item["source_id"] != "other-person-fact" for item in body["source_references"])
    assert "MUST NOT LEAK" not in response.text
    assert body["source_statuses"]["community"]["status"] == "not_authorized"
    assert body["retrieval_complete"] is False, "unavailable required schemas must keep the handoff visibly incomplete"
    blocking_limitations = {
        item["source"] for item in body["limitations"]
        if item["status"] in {"unavailable", "failed", "partial"}
    }
    assert blocking_limitations == {"decision_outcomes", "care_timeline_entries", "allergies"}
    assert "community" not in blocking_limitations, "disabled Community is not an authorized care-record source and must not block retrieval"
    assert body["source_statuses"]["documents"]["status"] == "empty"
    with engine.connect() as connection:
        saved = connection.execute(
            text("SELECT fact_value FROM care_facts WHERE id = 'owned-fact'")
        ).scalar_one()
    assert saved == "Breakfast was mostly uneaten"


def test_draft_includes_person_scoped_events_appointments_and_only_actions_from_current_caregivers_evidence(client):
    test_client, session = client
    token = session["access_token"]
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    db = TestSessionLocal()
    try:
        other_caregiver = Caregiver(
            id="other-caregiver-same-person",
            name="Other caregiver",
            relationship="family",
            person_id=person_id,
        )
        db.add(other_caregiver)
        db.flush()
        origin_evidence = Evidence(
            id="handoff-origin-evidence",
            person_id=person_id,
            type="document",
            source_text="Original clinic note",
            uploaded_by_caregiver_id=caregiver_id,
            original_source_reference="clinic-note/hand-off-test",
        )
        db.add(origin_evidence)
        db.flush()
        own_evidence = Evidence(
            id="own-evidence",
            person_id=person_id,
            type="document",
            source_text="Current caregiver's source text",
            uploaded_by_caregiver_id=caregiver_id,
            parent_evidence_id="handoff-origin-evidence",
        )
        sibling_copy = Evidence(
            id="handoff-sibling-copy",
            person_id=person_id,
            type="forwarded_message",
            source_text="Forwarded clinic note",
            uploaded_by_caregiver_id=caregiver_id,
            original_source_reference="clinic-note/hand-off-test",
        )
        other_evidence = Evidence(
            id="other-evidence",
            person_id=person_id,
            type="document",
            source_text="Private source text from another caregiver",
            uploaded_by_caregiver_id=other_caregiver.id,
        )
        db.add_all([own_evidence, sibling_copy, other_evidence])
        db.flush()
        db.add_all([
            Action(
                id="own-action",
                person_id=person_id,
                source_evidence_id=own_evidence.id,
                source_passage="Call the clinic this week",
                source_authority="caregiver",
                normalized_action="Call the clinic this week",
                original_text="Call the clinic this week",
                created_by_caregiver_id=caregiver_id,
                status="pending_confirmation",
                deadline=datetime.now(timezone.utc) + timedelta(days=2),
            ),
            Action(
                id="other-action",
                person_id=person_id,
                source_evidence_id=other_evidence.id,
                source_passage="Private instruction",
                source_authority="caregiver",
                normalized_action="PRIVATE OTHER CAREGIVER ACTION",
                original_text="PRIVATE OTHER CAREGIVER ACTION",
                created_by_caregiver_id=other_caregiver.id,
                status="pending_confirmation",
            ),
        ])
        db.add(CareEvent(
            id="recent-event",
            person_id=person_id,
            event_type="care_observation",
            status="recorded",
            occurred_at=datetime.now(timezone.utc) - timedelta(hours=2),
            title="Recent recorded event",
            description="Reported change to discuss",
            created_by_caregiver_id=caregiver_id,
        ))
        db.add(Appointment(
            id="next-appointment",
            person_id=person_id,
            title="Clinic appointment",
            scheduled_at=datetime.now(timezone.utc) + timedelta(days=2),
            status="scheduled",
            created_by_caregiver_id=caregiver_id,
        ))
        db.commit()
    finally:
        db.close()

    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {token}"},
        json={"purpose": "professional_appointment", "audience": "professional", "window_days": 30, "appointment_id": "next-appointment"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    references = {item["source_id"]: item for item in body["source_references"]}
    assert "recent-event" in references
    assert "next-appointment" in references
    assert "own-action" in references
    assert "other-action" not in references
    assert "PRIVATE OTHER CAREGIVER ACTION" not in response.text
    assert references["recent-event"]["epistemic_status"] == "not_recorded"
    assert references["recent-event"]["record_status"] == "recorded"
    assert references["next-appointment"]["event_at"] is not None
    assert references["next-appointment"]["recorded_at"] is not None
    assert references["next-appointment"]["event_at"] != references["next-appointment"]["recorded_at"]
    assert references["own-action"]["due_at"] is not None
    assert references["own-action"]["record_status"] == "pending_confirmation"
    assert body["source_statuses"]["appointments"]["status"] == "available"
    assert body["source_statuses"]["care_events"]["status"] == "available"
    assert body["source_statuses"]["actions"]["status"] == "available"
    lineage = body["evidence_lineage"]
    assert any(
        group["source_independence_status"] == "shared_origin"
        and "own-evidence" in group["evidence_ids"]
        for group in lineage["groups"]
    ), lineage
    assert lineage["status"] == "assessed"


def test_current_lcr_fact_outside_time_window_is_retained_with_separate_effective_and_recorded_times(client):
    test_client, session = client
    person_id = session["person"]["id"]
    token = session["access_token"]
    with engine.begin() as connection:
        connection.execute(
            text("""INSERT INTO care_facts
                (id, person_id, subject_type, subject_id, fact_type, fact_value,
                 epistemic_status, effective_at, recorded_at, created_at, superseded_by_fact_id)
                VALUES (:id, :person_id, :subject_type, :subject_id, :fact_type, :fact_value,
                        :epistemic_status, :effective_at, :recorded_at, :created_at, NULL)"""),
            {
                "id": "longstanding-current-fact",
                "person_id": person_id,
                "subject_type": "care_recipient",
                "subject_id": person_id,
                "fact_type": "communication_preference",
                "fact_value": "Allow extra time to respond",
                "epistemic_status": "reported",
                "effective_at": "2020-01-01 00:00:00",
                "recorded_at": "2020-01-01 00:00:00",
                "created_at": "2020-01-01 00:00:00",
            },
        )
        connection.execute(
            text("""INSERT INTO care_facts
                (id, person_id, subject_type, subject_id, fact_type, fact_value,
                 epistemic_status, effective_at, recorded_at, created_at, superseded_by_fact_id)
                VALUES (:id, :person_id, :subject_type, :subject_id, :fact_type, :fact_value,
                        :epistemic_status, :effective_at, :recorded_at, :created_at, :superseded_by_fact_id)"""),
            {
                "id": "old-superseded-fact",
                "person_id": person_id,
                "subject_type": "care_recipient",
                "subject_id": person_id,
                "fact_type": "communication_preference",
                "fact_value": "Old communication preference",
                "epistemic_status": "reported",
                "effective_at": "2019-01-01 00:00:00",
                "recorded_at": "2019-01-01 00:00:00",
                "created_at": "2019-01-01 00:00:00",
                "superseded_by_fact_id": "longstanding-current-fact",
            },
        )
    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {token}"},
        json={"purpose": "family_transition", "window_days": 7},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    fact = next(item for item in body["source_references"] if item["source_id"] == "longstanding-current-fact")
    assert all(item["source_id"] != "old-superseded-fact" for item in body["source_references"])
    assert fact["event_at"].startswith("2020-01-01")
    assert fact["recorded_at"].startswith("2020-01-01")
    assert fact["stale_warning"] is True
    assert fact["details"]["fact_lifecycle"] == "current_in_lcr"


@pytest.mark.parametrize("window_days", [0, -1, 91, 999])
def test_draft_rejects_unbounded_time_window(client, window_days):
    test_client, session = client
    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={"window_days": window_days},
    )
    assert response.status_code == 422, response.text


def test_handoff_explicit_evidence_reference_parser_keeps_only_declared_links():
    from app.api.handoff_drafts import _explicit_evidence_ids

    assert _explicit_evidence_ids({
        "evidence_ids": '["evidence-a", "evidence-b"]',
        "source_evidence_id": "evidence-c",
    }) == ["evidence-a", "evidence-b", "evidence-c"]
    assert _explicit_evidence_ids({"evidence_ids": None, "source_evidence_id": None}) == []
    assert _explicit_evidence_ids({"evidence_ids": "evidence-d"}) == ["evidence-d"]
    assert _explicit_evidence_ids({
        "evidence_id": "evidence-e",
        "evidence_links": '[{"evidence_id": "evidence-f", "relationship": "neutral"}]',
    }) == ["evidence-e", "evidence-f"]



def test_professional_handoff_includes_freshness_policy_and_assessment_provenance(client):
    test_client, session = client
    token = session["access_token"]
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    db = TestSessionLocal()
    try:
        source_time = datetime.now(timezone.utc) - timedelta(days=45)
        evidence = Evidence(
            id="handoff-freshness-evidence",
            person_id=person_id,
            type="document",
            source_text="A dated care document",
            uploaded_by_caregiver_id=caregiver_id,
            occurred_at=source_time,
            collected_at=source_time,
        )
        policy = EvidenceFreshnessPolicy(
            id="handoff-freshness-policy",
            person_id=person_id,
            domain_key="document_history",
            policy_version="v1",
            max_age_days=30,
            historical_after_days=180,
            rationale="Explicit caregiver-selected review boundary.",
            created_by_caregiver_id=caregiver_id,
            created_at=source_time,
        )
        assessment = EvidenceFreshnessAssessment(
            id="handoff-freshness-assessment",
            person_id=person_id,
            evidence_id=evidence.id,
            policy_id=policy.id,
            policy_version=policy.policy_version,
            freshness_status="needs_review",
            source_time=source_time,
            source_time_kind="event_occurrence",
            assessed_at=source_time,
            age_days=45,
            rationale="The explicit review boundary has elapsed; re-confirm before relying on currentness.",
            assessed_by_caregiver_id=caregiver_id,
        )
        claim = CareAssertion(
            id="handoff-review-claim",
            person_id=person_id,
            subject_type="care_recipient",
            subject_id=person_id,
            field="hydration",
            assertion_kind="current_state",
            asserted_value="Caregiver reported reduced fluid intake.",
            source_label="Daily Care report",
            source_text="Caregiver reported reduced fluid intake.",
            source_context={
                "kind": "caregiver_reviewed_document_candidate",
                "authority": "caregiver_reviewed_report_not_independently_verified",
                "document_candidate": {"source_attribution": "caregiver_reported", "negation_status": "explicitly_negated", "modality": "tentative", "conditionality": "conditional", "temporal_context": "historical", "statement_kind": "recommendation", "page_number": 3, "source_excerpt": "private raw quote", "source_span_start": 10},
            },
            evidence_ids=[evidence.id],
            assertion_status="reported",
            epistemic_state="reported",
            created_by_caregiver_id=caregiver_id,
            recorded_at=datetime.now(timezone.utc),
        )
        source_review = EvidenceReviewRecord(
            id="handoff-source-review",
            evidence_id=evidence.id,
            person_id=person_id,
            review_type="reliability",
            outcome="unverified",
            rationale="The original author has not yet been independently confirmed.",
            criteria=[
                {"criterion": "source attribution", "result": "incomplete", "rationale": "Author not confirmed."},
                {"criterion": "independent corroboration", "result": "none_linked", "rationale": "No independent source linked."},
                {"criterion": "temporal context", "result": "specified", "rationale": "Document date is present."},
                {"criterion": "evidence freshness", "result": "current", "rationale": "Within the selected review interval."},
                {"criterion": "record completeness", "result": "partial", "rationale": "Some source details are missing."},
            ],
            policy_version="evidence-review-v1",
            source_attribution_snapshot="{}",
            reviewed_by_caregiver_id=caregiver_id,
            created_at=source_time,
        )
        claim_assessment = EvidenceClaimAssessment(
            id="handoff-claim-assessment",
            person_id=person_id,
            claim_id=claim.id,
            claim_version=1,
            status="unverified",
            rationale="The caregiver report is retained but not independently verified.",
            policy_version="claim-assessment-v1",
            evidence_links=[{
                "evidence_id": evidence.id,
                "relationship": "neutral",
                "source_passage": "A dated care document",
                "scope_note": "Source context remains unverified.",
            }],
            reviewed_by_caregiver_id=caregiver_id,
            created_at=source_time,
        )
        completeness_policy = EvidenceCompletenessPolicy(
            id="handoff-completeness-policy",
            person_id=person_id,
            domain_key="document_history",
            purpose_key="professional_handoff",
            policy_version="completeness-v1",
            required_fields=["author", "date"],
            rationale="Required source fields for this briefing purpose.",
            created_by_caregiver_id=caregiver_id,
            created_at=source_time,
        )
        completeness_assessment = EvidenceCompletenessAssessment(
            id="handoff-completeness-assessment",
            person_id=person_id,
            policy_id=completeness_policy.id,
            policy_version=completeness_policy.policy_version,
            subject_type="evidence",
            subject_id=evidence.id,
            assessment_status="partial",
            required_fields=["author", "date"],
            satisfied_fields=["date"],
            missing_fields=["author"],
            field_evidence_json="{}",
            evidence_ids=[evidence.id],
            rationale="The source author is not identified.",
            assessment_basis="linked_source_coverage_only",
            semantic_sufficiency="not_automatically_verified",
            assessed_by_caregiver_id=caregiver_id,
            assessed_at=source_time,
        )
        primary_profile = ensure_caregiver_profile_for_session(
            db,
            person_id=person_id,
            session_caregiver_id=caregiver_id,
            name="Family caregiver",
            relationship="Family",
        )
        backup_caregiver = Caregiver(
            person_id=person_id,
            name="Backup caregiver",
            relationship="Family",
        )
        db.add(backup_caregiver)
        db.flush()
        backup_profile = ensure_caregiver_profile_for_session(
            db,
            person_id=person_id,
            session_caregiver_id=backup_caregiver.id,
            name="Backup caregiver",
            relationship="Family",
        )
        role = CaregiverRole(
            person_id=person_id,
            caregiver_id=primary_profile.id,
            role_type=CaregiverRoleType.APPOINTMENT_COORDINATOR,
            scope="Coordinate appointments and transport.",
            effective_start=datetime.now(timezone.utc),
            is_current=True,
            assignment_source="caregiver_self_reported",
        )
        responsibility = CaregiverResponsibility(
            person_id=person_id,
            caregiver_id=primary_profile.id,
            responsibility_type="appointment_follow_up",
            scope="Confirm the next clinic appointment.",
            effective_start=datetime.now(timezone.utc),
            status=ResponsibilityStatus.ACTIVE,
            acceptance_status=ResponsibilityAcceptanceStatus.EXPLICIT,
            assignment_source="caregiver_self_reported",
        )
        handoff = CaregiverHandoff(
            person_id=person_id,
            from_caregiver_id=primary_profile.id,
            to_caregiver_id=backup_profile.id,
            responsibility_type="appointment_follow_up",
            scope="Confirm the next clinic appointment.",
            timestamp=source_time,
            effective_time=source_time,
            context="The primary caregiver transferred appointment follow-up.",
            acceptance_status=HandoffAcceptanceStatus.ACCEPTED,
            acceptance_evidence="The backup caregiver accepted the transfer.",
            is_completed=False,
            provenance="test:caregiver-responsibility-transfer",
            created_at=source_time,
        )
        db.add_all([role, responsibility, handoff])
        appointment = Appointment(
            id="handoff-freshness-appointment",
            person_id=person_id,
            title="Medication review appointment",
            scheduled_at=datetime.now(timezone.utc) + timedelta(days=4),
            status="scheduled",
            created_by_caregiver_id=caregiver_id,
        )
        db.add_all([evidence, policy, assessment, claim, source_review, claim_assessment, completeness_policy, completeness_assessment, appointment])
        db.commit()
    finally:
        db.close()

    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {token}"},
        json={"purpose": "professional_appointment", "audience": "professional", "window_days": 30, "appointment_id": "handoff-freshness-appointment"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    refs = {item["source_id"]: item for item in body["source_references"]}
    assert "handoff-freshness-assessment" in refs
    assert "handoff-freshness-policy" in refs
    assert refs["handoff-freshness-assessment"]["details"]["freshness_status"] == "needs_review"
    assert refs["handoff-freshness-assessment"]["details"]["policy_version"] == "v1"
    assert refs["handoff-freshness-policy"]["details"]["domain_key"] == "document_history"
    assert refs["handoff-freshness-policy"]["details"]["policy_version"] == "v1"
    assert "handoff-completeness-policy" in refs
    assert refs["handoff-completeness-policy"]["details"]["purpose_key"] == "professional_handoff"
    assert "handoff-completeness-assessment" in refs
    assert refs["handoff-completeness-assessment"]["details"]["assessment_status"] == "partial"
    assert refs["handoff-completeness-assessment"]["details"]["semantic_sufficiency"] == "not_automatically_verified"
    assert body["source_statuses"]["evidence_completeness_policies"]["status"] == "available"
    assert body["source_statuses"]["evidence_completeness_assessments"]["status"] == "available"
    assert "handoff-source-review" in refs
    assert refs["handoff-source-review"]["source_table"] == "evidence_review_records"
    assert refs["handoff-source-review"]["details"]["outcome"] == "unverified"
    assert refs["handoff-review-claim"]["details"]["source_context"]["document_candidate"]["source_attribution"] == "caregiver_reported"
    assert refs["handoff-review-claim"]["details"]["source_context"]["document_candidate"]["conditionality"] == "conditional"
    assert refs["handoff-review-claim"]["details"]["source_context"]["document_candidate"]["source_attribution"] == "caregiver_reported"
    assert "source_excerpt" not in refs["handoff-review-claim"]["details"]["source_context"]["document_candidate"]
    assert "source_span_start" not in refs["handoff-review-claim"]["details"]["source_context"]["document_candidate"]
    safe_document_context = refs["handoff-review-claim"]["details"]["source_context"]["document_candidate"]
    assert safe_document_context["negation_status"] == "explicitly_negated"
    assert safe_document_context["modality"] == "tentative"
    assert safe_document_context["temporal_context"] == "historical"
    assert safe_document_context["statement_kind"] == "recommendation"
    assert safe_document_context["page_number"] == 3
    assert "source_excerpt" not in safe_document_context
    assert "handoff-claim-assessment" in refs
    assert refs["handoff-claim-assessment"]["source_table"] == "evidence_claim_assessments"
    assert refs["handoff-claim-assessment"]["details"]["status"] == "unverified"
    assert body["source_statuses"]["evidence_review_records"]["status"] == "available"
    assert body["source_statuses"]["evidence_claim_assessments"]["status"] == "available"
    assert body["source_statuses"]["evidence_freshness_assessments"]["status"] == "available"
    assert body["source_statuses"]["evidence_freshness_policies"]["status"] == "available"
    assert body["source_statuses"]["caregiver_profiles"]["status"] == "available"
    assert body["source_statuses"]["caregiver_roles"]["status"] == "available"
    assert body["source_statuses"]["caregiver_responsibilities"]["status"] == "available"
    assert body["source_statuses"]["caregiver_handoffs"]["status"] == "available"
    assert any(item["source_table"] == "caregiver_roles" for item in refs.values())
    assert any(item["source_table"] == "caregiver_responsibilities" for item in refs.values())
    accepted_handoff = next(item for item in refs.values() if item["source_table"] == "caregiver_handoffs")
    assert accepted_handoff["details"]["acceptance_status"] == "ACCEPTED"
    assert accepted_handoff["details"]["is_completed"] is False


def test_preparation_response_and_audit_event_share_the_same_draft_id(client):
    from app.models.privacy_delivery import AuditLogEvent

    test_client, session = client
    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={"purpose": "family_transition", "window_days": 30},
    )
    assert response.status_code == 200, response.text
    draft_id = response.json()["draft_id"]

    db = TestSessionLocal()
    try:
        audit = db.query(AuditLogEvent).filter(
            AuditLogEvent.action == "handoff_draft.prepare",
            AuditLogEvent.target_type == "handoff_draft",
            AuditLogEvent.target_id == draft_id,
        ).one()
        assert audit.person_id == session["person"]["id"]
        assert audit.caregiver_id == session["caregiver"]["id"]
    finally:
        db.close()


def test_daily_care_adapter_returns_only_persisted_person_scoped_caregiver_reports(client):
    test_client, session = client
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    db = TestSessionLocal()
    try:
        evidence = Evidence(
            id="daily-care-source-evidence",
            person_id=person_id,
            type="caregiver_observation",
            source_text="Caregiver reported that lunch was only partly eaten.",
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_caregiver_id=caregiver_id,
            reported_by_label="Family caregiver",
        )
        event = CareEvent(
            id="daily-care-source-event",
            person_id=person_id,
            event_type="structured_daily_capture",
            status="recorded",
            occurred_at=datetime.now(timezone.utc) - timedelta(hours=3),
            occurred_at_timezone="Africa/Lagos",
            title="Lunch observation",
            description="Lunch was only partly eaten.",
            evidence_ids=[evidence.id],
            created_by_caregiver_id=caregiver_id,
        )
        db.add_all([evidence, event])
        db.flush()
        db.add_all([
            CaptureAnalysis(
                id="daily-care-review-analysis",
                person_id=person_id,
                caregiver_id=caregiver_id,
                source_evidence_id=evidence.id,
                source_event_id=event.id,
                source_text="Lunch was only partly eaten.",
                extraction_status="available",
                candidates={"kind": "daily_capture_review_v1"},
                review_history=[{
                    "decision": "correct",
                    "original_candidate": {"text": "Lunch was only partly eaten."},
                    "reviewed_candidate": {"text": "Lunch was mostly eaten."},
                    "reviewed_by_caregiver_id": caregiver_id,
                }],
            ),
            CareAssertion(
                id="daily-care-reviewed-assertion",
                person_id=person_id,
                subject_type="person",
                subject_id=person_id,
                field="food_intake",
                assertion_kind="caregiver_reported_observation",
                asserted_value="Lunch was mostly eaten.",
                source_event_id=event.id,
                source_label="Daily Care review",
                source_text="Lunch was mostly eaten.",
                event_time_text=event.occurred_at.isoformat(),
                evidence_ids=[evidence.id],
                assertion_status="caregiver_reviewed",
                observed_at=event.occurred_at,
                created_by_caregiver_id=caregiver_id,
                recorded_at=datetime.now(timezone.utc),
            ),
        ])
        db.commit()
    finally:
        db.close()

    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={"purpose": "family_transition", "window_days": 30},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source_statuses"]["daily_care"]["status"] == "available"
    item = next(
        row for row in body["source_references"]
        if row["source_id"] == "daily-care-source-event"
    )
    assert item["source_type"] == "daily_care_observation"
    assert item["epistemic_status"] == "caregiver_reported"
    assert item["record_status"] == "recorded"
    assert item["details"]["occurred_at_timezone"] == "Africa/Lagos"
    assert item["details"]["review_status"] == "caregiver_reviewed_assertion_exists"
    assert item["evidence_ids"] == ["daily-care-source-evidence"]
    assert item["details"]["accepted_assertion_references"] == ["daily-care-reviewed-assertion"]
    assert item["details"]["capture_analysis_review_history"][0][0]["reviewed_candidate"]["text"] == "Lunch was mostly eaten."


def test_document_adapter_separates_verified_original_upload_from_extracted_text(client):
    import hashlib

    test_client, session = client
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    original = b"Follow-up appointment is scheduled for 12 December."
    digest = hashlib.sha256(original).hexdigest()
    db = TestSessionLocal()
    try:
        document = Evidence(
            id="handoff-document-evidence",
            person_id=person_id,
            type="document",
            source_text="Uploaded document record",
            uploaded_by_caregiver_id=caregiver_id,
            original_source_reference="clinic/letter-12",
        )
        db.add(document)
        db.flush()
        document_id = str(document.id)
        db.add(EvidenceUpload(
            evidence_id=document_id,
            filename="clinic-letter.txt",
            mime_type="text/plain",
            content=original,
            size_bytes=len(original),
            sha256=digest,
        ))
        db.add(Appointment(
            id="handoff-document-appointment",
            person_id=person_id,
            title="Document follow-up visit",
            scheduled_at=datetime.now(timezone.utc) + timedelta(days=5),
            status="scheduled",
            created_by_caregiver_id=caregiver_id,
        ))
        db.add(CaptureAnalysis(
            id="handoff-document-extraction",
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_evidence_id=document_id,
            source_text=original.decode("utf-8"),
            extraction_status="available",
            candidates={
                "kind": "document_extraction_v1",
                "binary_sha256": digest,
                "source_text_sha256": hashlib.sha256(original.decode("utf-8").strip().encode("utf-8")).hexdigest(),
                "extraction_method": "server_utf8_text",
                "page_references": [1],
                "source_quotations": [{"page": 1, "quote": "Follow-up appointment is scheduled for 12 December."}],
            },
            review_history=[],
        ))
        db.commit()
    finally:
        db.close()

    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={"purpose": "professional_appointment", "audience": "professional", "window_days": 30, "appointment_id": "handoff-document-appointment"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source_statuses"]["documents"]["status"] == "available"
    extracted = next(
        row for row in body["source_references"]
        if row["source_id"] == "handoff-document-extraction"
    )
    original_ref = next(
        row for row in body["source_references"]
        if row["source_id"] == "handoff-document-evidence"
    )
    assert extracted["source_type"] == "document_extracted_text"
    assert extracted["details"]["document_id"] == document_id
    assert extracted["details"]["binary_sha256"] == digest
    assert extracted["details"]["page_references"] == [1]
    assert extracted["details"]["source_quotations"][0]["page"] == 1
    assert extracted["epistemic_status"] == "unreviewed_document_extraction"
    assert extracted["record_status"] == "extracted_not_caregiver_reviewed"
    assert original_ref["source_type"] == "uploaded_document"
    assert original_ref["details"]["extraction_status"] == "available"



def test_handoff_withholds_legacy_pdf_text_when_original_has_unprocessed_pages(client):
    import hashlib
    import io
    from pypdf import PdfWriter

    test_client, session = client
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.add_blank_page(width=612, height=792)
    output = io.BytesIO()
    writer.write(output)
    original = output.getvalue()
    digest = hashlib.sha256(original).hexdigest()
    source_text = "[Page 1 OCR]\nFirst page was read."
    db = TestSessionLocal()
    try:
        document = Evidence(
            id="handoff-legacy-pdf-evidence",
            person_id=person_id,
            type="document",
            source_text="Uploaded PDF record",
            uploaded_by_caregiver_id=caregiver_id,
            original_source_reference="clinic/legacy-two-page",
        )
        db.add(document)
        db.flush()
        document_id = str(document.id)
        db.add(EvidenceUpload(
            evidence_id=document_id,
            filename="legacy-discharge.pdf",
            mime_type="application/pdf",
            content=original,
            size_bytes=len(original),
            sha256=digest,
        ))
        db.add(Appointment(
            id="handoff-legacy-pdf-appointment",
            person_id=person_id,
            title="Legacy PDF follow-up",
            scheduled_at=datetime.now(timezone.utc) + timedelta(days=5),
            status="scheduled",
            created_by_caregiver_id=caregiver_id,
        ))
        db.add(CaptureAnalysis(
            id="handoff-legacy-pdf-extraction",
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_evidence_id=document_id,
            source_text=source_text,
            extraction_status="available",
            candidates={
                "kind": "document_extraction_v1",
                "filename": "legacy-discharge.pdf",
                "mime_type": "application/pdf",
                "page_count": 1,
                "binary_sha256": digest,
                "source_text_sha256": hashlib.sha256(source_text.strip().encode("utf-8")).hexdigest(),
                "extraction_method": "server_pdf_text",
                "document_intelligence": {"status": "available", "observations": []},
            },
            review_history=[],
        ))
        db.commit()
    finally:
        db.close()

    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={"purpose": "professional_appointment", "audience": "professional", "window_days": 30, "appointment_id": "handoff-legacy-pdf-appointment"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source_statuses"]["documents"]["status"] == "partial"
    assert not any(row["source_id"] == "handoff-legacy-pdf-extraction" for row in body["source_references"])
    original_ref = next(
        row for row in body["source_references"]
        if row["source_id"] == "handoff-legacy-pdf-evidence"
    )
    assert original_ref["details"]["extraction_status"] == "extraction_incomplete"
    assert original_ref["details"]["page_count"] == 2
    assert original_ref["details"]["page_count_verified"] is True
    assert original_ref["details"]["unprocessed_page_numbers"] == [2]


def test_handoff_withholds_extraction_when_persisted_text_checksum_is_invalid(client):
    import hashlib

    test_client, session = client
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    original = b"Medication list: caregiver should confirm the current dose with the clinic."
    original_text = original.decode("utf-8")
    digest = hashlib.sha256(original).hexdigest()
    source_text_digest = hashlib.sha256(original_text.strip().encode("utf-8")).hexdigest()
    db = TestSessionLocal()
    try:
        document = Evidence(
            id="handoff-tampered-document",
            person_id=person_id,
            type="document",
            source_text="Uploaded document record",
            uploaded_by_caregiver_id=caregiver_id,
            original_source_reference="clinic/tampered-medication-list",
        )
        db.add(document)
        db.flush()
        db.add(EvidenceUpload(
            evidence_id=document.id,
            filename="medication-list.txt",
            mime_type="text/plain",
            content=original,
            size_bytes=len(original),
            sha256=digest,
        ))
        db.add(CaptureAnalysis(
            id="handoff-tampered-extraction",
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_evidence_id=document.id,
            source_text="ALTERED TEXT: take a different dose twice daily.",
            extraction_status="available",
            candidates={
                "kind": "document_extraction_v1",
                "binary_sha256": digest,
                "source_text_sha256": source_text_digest,
                "extraction_method": "server_utf8_text",
            },
            review_history=[],
        ))
        db.add(Appointment(
            id="handoff-tampered-appointment",
            person_id=person_id,
            title="Medication review",
            scheduled_at=datetime.now(timezone.utc) + timedelta(days=5),
            status="scheduled",
            created_by_caregiver_id=caregiver_id,
        ))
        db.commit()
    finally:
        db.close()

    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={
            "purpose": "professional_appointment",
            "audience": "professional",
            "window_days": 30,
            "appointment_id": "handoff-tampered-appointment",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    documents = body["source_statuses"]["documents"]
    assert documents["status"] == "partial"
    assert documents["unavailable_extraction_count"] == 1
    assert not any(
        row["source_id"] == "handoff-tampered-extraction"
        and row["source_type"] == "document_extracted_text"
        for row in body["source_references"]
    )
    original_reference = next(
        row for row in body["source_references"]
        if row["source_id"] == "handoff-tampered-document"
    )
    assert original_reference["source_type"] == "uploaded_document"
    assert original_reference["details"]["extraction_status"] == "extraction_text_checksum_mismatch"
    assert "ALTERED TEXT" not in response.text


def test_document_source_without_extraction_is_reported_as_partial_retrieval(client):
    import hashlib

    test_client, session = client
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    original = b"Uploaded clinical letter without a verified text extraction."
    digest = hashlib.sha256(original).hexdigest()
    db = TestSessionLocal()
    try:
        document = Evidence(
            id="handoff-document-no-extraction",
            person_id=person_id,
            type="document",
            source_text="Uploaded document record",
            uploaded_by_caregiver_id=caregiver_id,
            original_source_reference="clinic/unparsed-letter",
        )
        db.add(document)
        db.flush()
        db.add(EvidenceUpload(
            evidence_id=document.id,
            filename="unparsed-letter.txt",
            mime_type="text/plain",
            content=original,
            size_bytes=len(original),
            sha256=digest,
        ))
        db.commit()
    finally:
        db.close()

    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={"purpose": "family_transition", "audience": "family", "window_days": 30},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    documents = body["source_statuses"]["documents"]
    assert documents["status"] == "partial"
    assert documents["unavailable_extraction_count"] == 1
    assert documents["retrieval_complete"] is False
    assert body["retrieval_complete"] is False
    assert any(
        item["source"] == "documents"
        and item["status"] == "partial"
        and item["reason"] == "some_documents_not_extracted_or_extraction_failed"
        for item in body["limitations"]
    )


@pytest.mark.parametrize("generation_status", ["generated", "source_only_fallback"])
def test_draft_persists_idempotently_and_supports_revision_and_approval(client, monkeypatch, generation_status):
    import app.api.handoff_drafts as handoff_drafts
    from app.models.privacy_delivery import HandoffDraft, HandoffDraftRevision
    from app.models.caregiver_access import CaregiverAccessGrant

    test_client, session = client
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    recipient = Caregiver(
        id="handoff-draft-recipient",
        name="Receiving caregiver",
        relationship="family",
        person_id=person_id,
    )
    recipient_id = str(recipient.id)
    recipient_grant = CaregiverAccessGrant(
        person_id=person_id,
        caregiver_id=recipient_id,
        role="family",
        access_scope="full_record",
        status="active",
        can_manage_members=False,
        granted_by_caregiver_id=caregiver_id,
    )
    db = TestSessionLocal()
    try:
        db.add_all([recipient, recipient_grant])
        db.commit()
    finally:
        db.close()

    with engine.begin() as connection:
        connection.execute(
            text("""INSERT INTO care_facts
                (id, person_id, subject_type, subject_id, fact_type, fact_value, epistemic_status, created_at)
                VALUES (:id, :person_id, :subject_type, :subject_id, :fact_type, :fact_value, :epistemic_status, :created_at)"""),
            {
                "id": "persisted-handoff-fact",
                "person_id": person_id,
            "subject_type": "care_recipient",
            "subject_id": person_id,
                "fact_type": "caregiver_observation",
                "fact_value": "Caregiver reports that she prefers tea.",
                "epistemic_status": "reported",
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    calls = {"count": 0}

    def grounded_generation(records, purpose, audience, audit_context=None):
        calls["count"] += 1
        source = next(row for row in records if row["source_id"] == "persisted-handoff-fact")
        return {
            "status": generation_status,
            "provider": "ollama",
            "model": "qwen-test-fixture",
            "sections": [{
                "section": "Care preferences",
                "source_ref": "care_facts:persisted-handoff-fact",
                "summary": source["text"] if generation_status == "source_only_fallback" else "The caregiver reports a preference for tea.",
                "supporting_quote": source["text"],
                "text": source["text"],
                "epistemic_status": source["epistemic_status"],
                "record_status": source["record_status"],
                "event_at": source["event_at"],
                "recorded_at": source["recorded_at"],
            }],
            **({
                "sources_omitted_from_context_count": 1,
                "sources_omitted_from_context_refs": ["care_events:omitted-event-1"],
            } if generation_status == "generated" else {}),
        }

    monkeypatch.setattr(handoff_drafts, "_generate_grounded_handoff", grounded_generation)
    headers = {
        "Authorization": f"Bearer {session['access_token']}",
        "x-request-id": "handoff-draft-idempotency-001",
    }
    payload = {"purpose": "family_transition", "audience": "family", "window_days": 30}
    prepared = test_client.post("/api/v1/handoff-drafts/prepare", headers=headers, json=payload)
    assert prepared.status_code == 200, prepared.text
    draft_id = prepared.json()["draft_id"]
    assert prepared.json()["generation_status"] == generation_status
    assert prepared.json()["validation_status"] == "exact_quote_reference_validation_passed"
    assert prepared.json()["source_of_truth"] == "living_care_record"
    assert prepared.json()["source_snapshot_id"]
    assert len(prepared.json()["source_snapshot_sha256"]) == 64
    assert prepared.json()["source_freshness"]["status"] == "current"
    if generation_status == "generated":
        assert prepared.json()["generation_evidence_scope"]["model_sources_omitted_count"] == 1
        assert prepared.json()["generation_evidence_scope"]["model_sources_omitted_refs"] == ["care_events:omitted-event-1"]
    listed = test_client.get(
        "/api/v1/handoff-drafts?limit=10",
        headers={"Authorization": f"Bearer {session['access_token']}"},
    )
    assert listed.status_code == 200, listed.text
    assert any(item["draft_id"] == draft_id for item in listed.json()["items"])

    retried = test_client.post("/api/v1/handoff-drafts/prepare", headers=headers, json=payload)
    assert retried.status_code == 200, retried.text
    assert retried.json()["draft_id"] == draft_id
    assert calls["count"] == 1

    retrieved = test_client.get(
        f"/api/v1/handoff-drafts/{draft_id}",
        headers={"Authorization": f"Bearer {session['access_token']}"},
    )
    assert retrieved.status_code == 200, retrieved.text
    assert len(retrieved.json()["revision_history"]) == 1

    edited_content = retrieved.json()
    edited_content = {
        "template_sections": edited_content["template_sections"],
        "sections": edited_content["sections"],
        "generation": edited_content["generation"],
    }
    if generation_status == "generated":
        # Editable presentation metadata must not erase the immutable record
        # of evidence the model did not inspect.
        edited_content["generation"].pop("sources_omitted_from_context_count", None)
        edited_content["generation"].pop("sources_omitted_from_context_refs", None)
    edited_content["generation"]["sections"][0]["section"] = "What the caregiver reported"
    saved = test_client.put(
        f"/api/v1/handoff-drafts/{draft_id}",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={"content": edited_content},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["revision_number"] == 2
    assert saved.json()["review_status"] == "pending_review"

    unreviewed_approval = test_client.post(
        f"/api/v1/handoff-drafts/{draft_id}/approve",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={
            "recipient_caregiver_ids": [recipient_id],
            "scope": ["lcr_summary"],
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
        },
    )
    assert unreviewed_approval.status_code == 422, unreviewed_approval.text

    expiry = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    missing_limitations_ack = test_client.post(
        f"/api/v1/handoff-drafts/{draft_id}/approve",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={
            "recipient_caregiver_ids": [recipient_id],
            "scope": ["lcr_summary"],
            "expires_at": expiry,
            "reviewed_source_refs": [item["source_ref"] for item in prepared.json()["generation"]["sections"]],
            "semantic_review_acknowledged": True,
        },
    )
    assert missing_limitations_ack.status_code == 422, missing_limitations_ack.text

    if generation_status == "generated":
        missing_model_context_ack = test_client.post(
            f"/api/v1/handoff-drafts/{draft_id}/approve",
            headers={"Authorization": f"Bearer {session['access_token']}"},
            json={
                "recipient_caregiver_ids": [recipient_id],
                "scope": ["lcr_summary"],
                "expires_at": expiry,
                "reviewed_source_refs": [item["source_ref"] for item in prepared.json()["generation"]["sections"]],
                "semantic_review_acknowledged": True,
                "incomplete_sources_acknowledged": True,
            },
        )
        assert missing_model_context_ack.status_code == 422, missing_model_context_ack.text

    approved = test_client.post(
        f"/api/v1/handoff-drafts/{draft_id}/approve",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={
            "recipient_caregiver_ids": [recipient_id],
            "scope": ["lcr_summary"],
            "expires_at": expiry,
            "reviewed_source_refs": [item["source_ref"] for item in prepared.json()["generation"]["sections"]],
            "semantic_review_acknowledged": True,
            "incomplete_sources_acknowledged": True,
            "model_context_omissions_acknowledged": True,
        },
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["review_status"] == "approved_for_sharing"
    assert approved.json()["approval"]["approval_revision"] == 2
    assert approved.json()["approval"]["approval_parameters"]["recipient_caregiver_ids"] == [recipient_id]
    assert approved.json()["approval"]["approval_parameters"]["reviewed_source_refs"]
    assert approved.json()["approval"]["approval_parameters"]["semantic_review_acknowledged"] is True
    assert approved.json()["approval"]["approval_parameters"]["incomplete_sources_acknowledged"] is True
    assert approved.json()["approval"]["approval_parameters"]["model_context_omissions_acknowledged"] is True

    db = TestSessionLocal()
    try:
        stored = db.query(HandoffDraft).filter(HandoffDraft.id == draft_id).one()
        revisions = db.query(HandoffDraftRevision).filter(HandoffDraftRevision.draft_id == draft_id).all()
        source_dependency = db.query(CareRecordRelationship).filter_by(
            person_id=session["person"]["id"],
            source_type="handoff_draft",
            source_id=draft_id,
            relationship_type="summarizes",
            target_type="care_fact",
            target_id="persisted-handoff-fact",
        ).one_or_none()
        assert source_dependency is not None, "generated handoff must retain explicit source lineage"
        audit = db.query(__import__("app.models.privacy_delivery", fromlist=["AuditLogEvent"]).AuditLogEvent).filter(
            __import__("app.models.privacy_delivery", fromlist=["AuditLogEvent"]).AuditLogEvent.target_id == draft_id,
            __import__("app.models.privacy_delivery", fromlist=["AuditLogEvent"]).AuditLogEvent.action == "handoff_draft.prepare",
        ).one()
        assert stored.review_status == "approved_for_sharing"
        assert len(revisions) == 2
        assert audit.target_id == draft_id
    finally:
        db.close()

    # Cover the final approval-to-share hop for both Qwen output and the exact-source fallback.
    import app.api.handoffs as handoffs
    monkeypatch.setattr(handoffs, "_has_required_consent", lambda db, scoped_person_id, scoped_caregiver_id: True)
    shared = test_client.post(
        "/api/v1/handoffs",
        headers={"Authorization": "Bearer " + session["access_token"], "x-request-id": "handoff-draft-share-" + generation_status},
        json={
            "person_id": person_id,
            "draft_id": draft_id,
            "recipient_caregiver_ids": [recipient_id],
            "scope": ["lcr_summary"],
            "expires_at": expiry,
        },
    )
    assert shared.status_code == 201, shared.text
    assert shared.json()["id"]
    shared_draft = test_client.get(
        f"/api/v1/handoff-drafts/{draft_id}",
        headers={"Authorization": "Bearer " + session["access_token"]},
    )
    assert shared_draft.status_code == 200, shared_draft.text
    assert shared_draft.json()["review_status"] == "shared"


def test_source_change_after_preparation_marks_draft_stale_and_blocks_approval(client, monkeypatch):
    import app.api.handoff_drafts as handoff_drafts

    test_client, session = client
    person_id = session["person"]["id"]
    with engine.begin() as connection:
        connection.execute(
            text("""INSERT INTO care_facts
                (id, person_id, subject_type, subject_id, fact_type, fact_value, epistemic_status, created_at)
                VALUES (:id, :person_id, :subject_type, :subject_id, :fact_type, :fact_value, :epistemic_status, :created_at)"""),
            {
                "id": "stale-handoff-fact",
                "person_id": person_id,
            "subject_type": "care_recipient",
            "subject_id": person_id,
                "fact_type": "caregiver_observation",
                "fact_value": "Caregiver reports a calm morning.",
                "epistemic_status": "reported",
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    def grounded_generation(records, purpose, audience, audit_context=None):
        source = next(row for row in records if row["source_id"] == "stale-handoff-fact")
        return {
            "status": "generated",
            "provider": "ollama",
            "model": "qwen-test-fixture",
            "sections": [{
                "section": "Recent observations and changes",
                "source_ref": "care_facts:stale-handoff-fact",
                "summary": "The caregiver reports a calm morning.",
                "supporting_quote": source["text"],
                "text": source["text"],
            }],
        }

    monkeypatch.setattr(handoff_drafts, "_generate_grounded_handoff", grounded_generation)
    headers = {"Authorization": f"Bearer {session['access_token']}", "X-Request-ID": "stale-draft-source-001"}
    prepared = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=headers,
        json={"purpose": "family_transition", "window_days": 30},
    )
    assert prepared.status_code == 200, prepared.text
    draft_id = prepared.json()["draft_id"]

    with engine.begin() as connection:
        connection.execute(
            text("UPDATE care_facts SET fact_value = :value WHERE id = :id"),
            {"value": "Caregiver reports a difficult morning.", "id": "stale-handoff-fact"},
        )

    # A retry is the same request even though its source snapshot is now stale.
    # It must return the original draft; freshness validation still blocks use.
    retried = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=headers,
        json={"purpose": "family_transition", "window_days": 30},
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["draft_id"] == draft_id
    assert retried.json()["source_freshness"]["status"] == "stale"
    changed_request = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=headers,
        json={"purpose": "family_transition", "window_days": 14},
    )
    assert changed_request.status_code == 409, changed_request.text

    retrieved = test_client.get(
        f"/api/v1/handoff-drafts/{draft_id}",
        headers={"Authorization": f"Bearer {session['access_token']}"},
    )
    assert retrieved.status_code == 200, retrieved.text
    assert retrieved.json()["source_freshness"]["status"] == "stale"
    approval = test_client.post(
        f"/api/v1/handoff-drafts/{draft_id}/approve",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={
            "recipient_caregiver_ids": ["not-a-real-recipient"],
            "scope": ["lcr_summary"],
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
        },
    )
    assert approval.status_code == 409, approval.text



def test_qwen_appointment_briefing_uses_only_lcr_snapshot_and_appointment_context(monkeypatch):
    import json
    import app.api.handoff_drafts as handoff_drafts

    monkeypatch.setattr(handoff_drafts, "get_ollama_config", lambda: ("http://ollama", "qwen-test", 30))
    observed = {}

    def capture(messages, **kwargs):
        observed["messages"] = messages
        observed.update(kwargs)
        return json.dumps({"items": [{
            "section": "Appointment purpose and context",
            "source_ref": "appointments:visit-1",
            "summary": "A follow-up appointment is recorded for the person.",
            "supporting_quote": "Follow-up visit scheduled.",
        }]})

    monkeypatch.setattr(handoff_drafts, "qwen_chat", capture)
    result = handoff_drafts._generate_grounded_handoff([{
        "source_table": "appointments",
        "source_id": "visit-1",
        "source_type": "appointment",
        "epistemic_status": "recorded",
        "record_status": "active",
        "event_at": "2026-11-20T09:00:00+00:00",
        "recorded_at": "2026-11-10T09:00:00+00:00",
        "text": "Follow-up visit scheduled.",
    }], "professional_appointment", "professional", audit_context={
        "person_id": "person-1",
        "caregiver_id": "caregiver-1",
        "request_id": "handoff-request-1",
        "source_refs": ["appointments:visit-1"],
    })

    system_prompt = observed["messages"][0]["content"]
    request_payload = json.loads(observed["messages"][1]["content"])
    assert result["status"] == "generated"
    assert request_payload["authoritative_source"] == "Living Care Record"
    assert request_payload["sources"][0]["source_ref"] == "appointments:visit-1"
    assert "appointment briefing" in system_prompt.lower()
    assert "no model memory" in system_prompt.lower()
    assert "target: 150 words; hard maximum: 250" in system_prompt
    assert observed["options"]["num_predict"] == 768
    assert observed["audit_context"]["person_id"] == "person-1"
    assert observed["audit_context"]["source_refs"] == ["appointments:visit-1"]
    assert result["sections"][0]["supporting_quote"] == "Follow-up visit scheduled."


def test_qwen_handoff_trims_oldest_optional_sources_to_fit_real_prompt_budget(monkeypatch):
    import json
    import app.api.handoff_drafts as handoff_drafts

    monkeypatch.setattr(handoff_drafts, "get_ollama_config", lambda: ("http://ollama", "qwen3.5:4b", 30))
    observed_counts = []

    def budget(messages, *, options=None):
        payload = json.loads(messages[1]["content"])
        count = len(payload["sources"])
        observed_counts.append(count)
        return {"fits": count <= 2, "estimated_prompt_tokens": count * 1000, "input_token_budget": 2500}

    def generate(messages, **kwargs):
        payload = json.loads(messages[1]["content"])
        source = payload["sources"][0]
        return json.dumps({"items": [{
            "section": "Recent observations",
            "source_ref": source["source_ref"],
            "summary": "The saved record contains this observation.",
            "supporting_quote": source["source_text"],
        }]})

    monkeypatch.setattr(handoff_drafts, "qwen_prompt_context_budget", budget)
    monkeypatch.setattr(handoff_drafts, "qwen_chat", generate)
    records = [
        {
            "source_table": "care_events",
            "source_id": source_id,
            "source_type": "care_event",
            "epistemic_status": "caregiver_reported",
            "record_status": "recorded",
            "event_at": event_at,
            "recorded_at": event_at,
            "text": text,
        }
        for source_id, event_at, text in (
            ("newest", "2026-12-03T10:00:00+00:00", "Caregiver reported a new observation."),
            ("middle", "2026-12-02T10:00:00+00:00", "Caregiver reported a second observation."),
            ("oldest", "2026-12-01T10:00:00+00:00", "Caregiver reported an older observation."),
        )
    ]

    result = handoff_drafts._generate_grounded_handoff(
        records, "family_transition", "family"
    )

    assert result["status"] == "generated"
    assert observed_counts == [3, 2]
    assert result["sources_considered"] == 2
    assert result["sources_omitted_from_context_refs"] == ["care_events:oldest"]
    assert {item["source_ref"] for item in result["sections"]} == {"care_events:newest"}


def test_qwen_handoff_never_splits_required_unresolved_conflict_bundle_for_context_fit(monkeypatch):
    import app.api.handoff_drafts as handoff_drafts

    monkeypatch.setattr(handoff_drafts, "get_ollama_config", lambda: ("http://ollama", "qwen3.5:4b", 30))
    monkeypatch.setattr(
        handoff_drafts,
        "qwen_prompt_context_budget",
        lambda *args, **kwargs: {
            "fits": False,
            "estimated_prompt_tokens": 4000,
            "input_token_budget": 2500,
        },
    )
    model_calls = []
    monkeypatch.setattr(
        handoff_drafts,
        "qwen_chat",
        lambda *args, **kwargs: model_calls.append(True),
    )
    records = [
        {
            "source_table": "contradictions",
            "source_id": "conflict-1",
            "source_type": "care_conflict",
            "epistemic_status": "conflicting",
            "record_status": "open",
            "event_at": "2026-12-03T10:00:00+00:00",
            "recorded_at": "2026-12-03T10:00:00+00:00",
            "details": {
                "resolution_status": "open",
                "source_assertion_ids": ["assertion-a", "assertion-b"],
                "resolution_scope": "Caregiver accounts differ",
                "unresolved_remainder": "The accounts have not been reconciled",
            },
            "text": "Two caregiver accounts differ and remain unresolved.",
        },
        {
            "source_table": "care_assertions",
            "source_id": "assertion-a",
            "source_type": "care_assertion",
            "epistemic_status": "reported",
            "record_status": "accepted",
            "event_at": "2026-12-03T09:00:00+00:00",
            "recorded_at": "2026-12-03T09:00:00+00:00",
            "text": "Caregiver A reports the person slept well.",
        },
        {
            "source_table": "care_assertions",
            "source_id": "assertion-b",
            "source_type": "care_assertion",
            "epistemic_status": "reported",
            "record_status": "accepted",
            "event_at": "2026-12-03T08:00:00+00:00",
            "recorded_at": "2026-12-03T08:00:00+00:00",
            "text": "Caregiver B reports the person woke repeatedly.",
        },
    ]

    result = handoff_drafts._generate_grounded_handoff(
        records, "family_transition", "family"
    )

    assert result["status"] == "source_only_fallback"
    assert result["fallback_reason"] == "required_handoff_context_exceeds_qwen_input_budget"
    assert model_calls == []
    assert {item["source_ref"] for item in result["sections"]} == {
        "contradictions:conflict-1",
        "care_assertions:assertion-a",
        "care_assertions:assertion-b",
    }


def test_qwen_handoff_generation_rejects_fabricated_source_reference(monkeypatch):
    import app.api.handoff_drafts as handoff_drafts

    monkeypatch.setattr(handoff_drafts, "get_ollama_config", lambda: ("http://ollama", "qwen2.5:1.5b", 30))
    monkeypatch.setattr(
        handoff_drafts,
        "qwen_chat",
        lambda *args, **kwargs: __import__("json").dumps({
            "items": [{
                "section": "Recent observations and changes",
                "source_ref": "care_events:invented-id",
                "summary": "A quiet morning was reported.",
                "supporting_quote": "Caregiver reported a quiet morning.",
            }]
        }),
    )
    result = handoff_drafts._generate_grounded_handoff(
        [{
            "source_table": "care_events",
            "source_id": "real-event",
            "source_type": "care_event",
            "epistemic_status": "caregiver_reported",
            "record_status": "recorded",
            "event_at": None,
            "recorded_at": None,
            "text": "Caregiver reported a quiet morning.",
        }],
        "family_transition",
        "family",
    )
    assert result["status"] == "source_only_fallback"
    assert result["generation_contract"] == "exact_source_text_only_no_model_paraphrase"
    assert len(result["sections"]) == 1
    assert result["sections"][0]["source_ref"] == "care_events:real-event"
    assert result["sections"][0]["summary"] == "Caregiver reported a quiet morning."
    assert "invented-id" not in result["sections"][0]["source_ref"]


def test_source_only_document_section_uses_an_allowed_caregiver_label():
    import app.api.handoff_drafts as handoff_drafts

    result = handoff_drafts._source_only_handoff_fallback([{
        "source_table": "evidence_uploads",
        "source_id": "document-1",
        "source_type": "document",
        "epistemic_status": "caregiver_reported",
        "record_status": "recorded",
        "event_at": None,
        "recorded_at": None,
        "text": "The discharge summary records a follow-up appointment.",
    }], "provider_unavailable")
    assert result["sections"][0]["section"] == "Information from documents"
    assert result["sections"][0]["section"] in handoff_drafts.ALLOWED_HANDOFF_SECTION_LABELS


def test_qwen_handoff_generation_rejects_internal_language_and_preserves_original_source(monkeypatch):
    import json
    import app.api.handoff_drafts as handoff_drafts

    monkeypatch.setattr(handoff_drafts, "get_ollama_config", lambda: ("http://ollama", "qwen2.5:1.5b", 30))
    monkeypatch.setattr(handoff_drafts, "qwen_chat", lambda *args, **kwargs: json.dumps({
        "items": [{
            "section": "Recent observations",
            "source_ref": "care_events:real-event",
            "summary": "The LCR Delta Engine found two open loops.",
            "supporting_quote": "Caregiver reported a quiet morning.",
        }]
    }))
    result = handoff_drafts._generate_grounded_handoff([{
        "source_table": "care_events",
        "source_id": "real-event",
        "source_type": "care_event",
        "epistemic_status": "caregiver_reported",
        "record_status": "recorded",
        "event_at": None,
        "recorded_at": None,
        "text": "Caregiver reported a quiet morning.",
    }], "family_transition", "family")
    assert result["status"] == "source_only_fallback"
    assert result["sections"][0]["summary"] == "Caregiver reported a quiet morning."
    assert result["sections"][0]["text"] == "Caregiver reported a quiet morning."


def test_handoff_claim_provenance_explanation_uses_caregiver_language():
    import app.api.handoff_drafts as handoff_drafts
    from app.services.caregiver_language_boundary import contains_internal_caregiver_language

    result = handoff_drafts._handoff_claim_provenance(
        {"generation": {"status": "generated", "sections": []}},
        {"source_records": []},
    )
    assert contains_internal_caregiver_language(result["interpretation_limit"]) is False
    assert "saved care information" in result["interpretation_limit"]


def test_qwen_handoff_generation_attaches_exact_source_text_to_selected_reference(monkeypatch):
    import app.api.handoff_drafts as handoff_drafts

    monkeypatch.setattr(handoff_drafts, "get_ollama_config", lambda: ("http://ollama", "qwen2.5:1.5b", 30))
    monkeypatch.setattr(
        handoff_drafts,
        "qwen_chat",
        lambda *args, **kwargs: __import__("json").dumps({
            "items": [{
                "section": "Recent observations",
                "source_ref": "care_events:real-event",
                "summary": "The caregiver reported a quiet morning.",
                "supporting_quote": "Caregiver reported a quiet morning.",
            }]
        }),
    )
    result = handoff_drafts._generate_grounded_handoff(
        [{
            "source_table": "care_events",
            "source_id": "real-event",
            "source_type": "care_event",
            "epistemic_status": "caregiver_reported",
            "record_status": "recorded",
            "event_at": "2026-11-07T08:00:00+00:00",
            "recorded_at": "2026-11-07T08:05:00+00:00",
            "text": "Caregiver reported a quiet morning.",
        }],
        "family_transition",
        "family",
    )
    assert result["status"] == "generated"
    assert result["provider"] == "ollama"
    assert result["model"] == "qwen2.5:1.5b"
    assert result["sections"][0]["text"] == "Caregiver reported a quiet morning."
    assert result["sections"][0]["summary"] == "The caregiver reported a quiet morning."
    assert result["sections"][0]["supporting_quote"] == "Caregiver reported a quiet morning."
    assert result["authority"] == "living_care_record_source_snapshot"
    assert result["semantic_entailment_status"] == "caregiver_review_required"
    assert result["sections"][0]["semantic_entailment_status"] == "caregiver_review_required"


def test_qwen_handoff_generation_rejects_quote_not_present_in_lcr_source(monkeypatch):
    import json
    import app.api.handoff_drafts as handoff_drafts

    monkeypatch.setattr(handoff_drafts, "get_ollama_config", lambda: ("http://ollama", "qwen2.5:1.5b", 30))
    monkeypatch.setattr(handoff_drafts, "qwen_chat", lambda *args, **kwargs: json.dumps({
        "items": [{
            "section": "Recent observations",
            "source_ref": "care_events:real-event",
            "summary": "The person fell twice.",
            "supporting_quote": "The person fell twice.",
        }]
    }))
    result = handoff_drafts._generate_grounded_handoff([{
        "source_table": "care_events",
        "source_id": "real-event",
        "source_type": "care_event",
        "epistemic_status": "caregiver_reported",
        "record_status": "recorded",
        "event_at": None,
        "recorded_at": None,
        "text": "Caregiver reported a quiet morning.",
    }], "family_transition", "family")
    assert result["status"] == "source_only_fallback"
    assert result["generation_contract"] == "exact_source_text_only_no_model_paraphrase"
    assert result["sections"][0]["summary"] == "Caregiver reported a quiet morning."
    assert "The person fell twice." not in result["sections"][0]["summary"]


def test_qwen_handoff_generation_rejects_unsupported_section_label(monkeypatch):
    import app.api.handoff_drafts as handoff_drafts

    monkeypatch.setattr(handoff_drafts, "get_ollama_config", lambda: ("http://ollama", "qwen2.5:1.5b", 30))
    monkeypatch.setattr(
        handoff_drafts,
        "qwen_chat",
        lambda *args, **kwargs: __import__("json").dumps({
            "items": [{
                "section": "Diagnosis",
                "source_ref": "care_events:real-event",
                "summary": "The caregiver reported a quiet morning.",
                "supporting_quote": "Caregiver reported a quiet morning.",
            }]
        }),
    )
    result = handoff_drafts._generate_grounded_handoff(
        [{
            "source_table": "care_events",
            "source_id": "real-event",
            "source_type": "care_event",
            "epistemic_status": "caregiver_reported",
            "record_status": "recorded",
            "event_at": None,
            "recorded_at": None,
            "text": "Caregiver reported a quiet morning.",
        }],
        "family_transition",
        "family",
    )
    assert result["status"] == "source_only_fallback"
    assert result["generation_contract"] == "exact_source_text_only_no_model_paraphrase"
    assert result["sections"][0]["section"] != "Diagnosis"
    assert result["sections"][0]["summary"] == "Caregiver reported a quiet morning."


def test_document_adapter_preserves_failed_ocr_without_claiming_extraction(client):
    import hashlib

    test_client, session = client
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    original = b"Scanned clinic document; OCR failed."
    digest = hashlib.sha256(original).hexdigest()
    db = TestSessionLocal()
    try:
        document = Evidence(
            id="handoff-failed-ocr-document",
            person_id=person_id,
            type="document",
            source_text="Uploaded document record",
            uploaded_by_caregiver_id=caregiver_id,
            original_source_reference="clinic/scanned-letter",
        )
        db.add(document)
        db.flush()
        document_id = str(document.id)
        db.add(EvidenceUpload(
            evidence_id=document_id,
            filename="scanned-letter.pdf",
            mime_type="application/pdf",
            content=original,
            size_bytes=len(original),
            sha256=digest,
        ))
        db.add(CaptureAnalysis(
            id="handoff-failed-ocr-analysis",
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_evidence_id=document_id,
            source_text="",
            extraction_status="failed",
            candidates={"kind": "document_extraction_v1", "binary_sha256": digest},
            review_history=[],
        ))
        db.commit()
    finally:
        db.close()

    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={"purpose": "family_transition", "audience": "family", "window_days": 30},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source_statuses"]["documents"]["status"] == "partial"
    assert body["source_statuses"]["documents"]["reason"] == "some_documents_not_extracted_or_extraction_failed"
    original_ref = next(row for row in body["source_references"] if row["source_id"] == "handoff-failed-ocr-document")
    assert original_ref["details"]["extraction_status"] == "failed"
    assert not any(row["source_type"] == "document_extracted_text" for row in body["source_references"])
    assert body["generation_status"] != "generated"


def test_failed_daily_care_adapter_is_not_reported_as_empty(client, monkeypatch):
    import app.api.handoff_drafts as handoff_drafts

    test_client, session = client

    def fail_adapter(*args, **kwargs):
        raise RuntimeError("simulated_daily_care_database_failure")

    monkeypatch.setattr(handoff_drafts, "_verified_daily_care_source", fail_adapter)
    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={"purpose": "family_transition", "audience": "family", "window_days": 30},
    )
    assert response.status_code == 200, response.text
    status = response.json()["source_statuses"]["daily_care"]
    assert status["status"] == "failed"
    assert status["reason"] == "daily_care_adapter_failed"
    assert status["count"] == 0


@pytest.mark.parametrize("failure", ["timeout", "authentication", "malformed", "invalid_claim"])
def test_qwen_handoff_generation_reports_real_inference_failures(monkeypatch, failure):
    import app.api.handoff_drafts as handoff_drafts

    monkeypatch.setattr(handoff_drafts, "get_ollama_config", lambda: ("http://ollama", "qwen2.5:1.5b", 30))

    def fail_inference(*args, **kwargs):
        if failure == "timeout":
            raise TimeoutError("simulated inference timeout")
        if failure == "authentication":
            raise PermissionError("simulated model authentication failure")
        if failure == "invalid_claim":
            return json.dumps({"items": [{
                "section": "Recent observations",
                "source_ref": "care_events:real-event",
                "summary": "The person refused breakfast.",
                "supporting_quote": "This sentence is not in the saved source.",
            }]})
        return "not-json"

    monkeypatch.setattr(handoff_drafts, "qwen_chat", fail_inference)
    result = handoff_drafts._generate_grounded_handoff(
        [{
            "source_table": "care_events",
            "source_id": "real-event",
            "source_type": "care_event",
            "epistemic_status": "caregiver_reported",
            "record_status": "recorded",
            "event_at": None,
            "recorded_at": None,
            "text": "Caregiver reported a quiet morning.",
        }],
        "family_transition",
        "family",
    )
    assert result["status"] == "source_only_fallback"
    assert result["provider"] is None
    assert result["sections"]
    assert result["sections"][0]["summary"] == "Caregiver reported a quiet morning."
    assert result["sections"][0]["supporting_quote"] == "Caregiver reported a quiet morning."


def test_new_persisted_source_after_preparation_marks_draft_stale(client, monkeypatch):
    import app.api.handoff_drafts as handoff_drafts

    test_client, session = client
    person_id = session["person"]["id"]
    with engine.begin() as connection:
        connection.execute(
            text("""INSERT INTO care_facts
                (id, person_id, subject_type, subject_id, fact_type, fact_value, epistemic_status, created_at)
                VALUES (:id, :person_id, :subject_type, :subject_id, :fact_type, :fact_value, :epistemic_status, :created_at)"""),
            {
                "id": "handoff-before-new-source",
                "person_id": person_id,
            "subject_type": "care_recipient",
            "subject_id": person_id,
                "fact_type": "caregiver_observation",
                "fact_value": "Caregiver reports a settled morning.",
                "epistemic_status": "reported",
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    def grounded_generation(records, purpose, audience, audit_context=None):
        source = next(row for row in records if row["source_id"] == "handoff-before-new-source")
        return {
            "status": "generated",
            "provider": "ollama",
            "model": "qwen-test-fixture",
            "sections": [{
                "section": "Recent observations and changes",
                "source_ref": "care_facts:handoff-before-new-source",
                "summary": "The caregiver reports a settled morning.",
                "supporting_quote": source["text"],
                "text": source["text"],
            }],
        }

    monkeypatch.setattr(handoff_drafts, "_generate_grounded_handoff", grounded_generation)
    headers = {"Authorization": f"Bearer {session['access_token']}", "X-Request-ID": "new-source-after-prepare-001"}
    prepared = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=headers,
        json={"purpose": "family_transition", "window_days": 30},
    )
    assert prepared.status_code == 200, prepared.text
    draft_id = prepared.json()["draft_id"]

    with engine.begin() as connection:
        connection.execute(
            text("""INSERT INTO care_facts
                (id, person_id, subject_type, subject_id, fact_type, fact_value, epistemic_status, created_at)
                VALUES (:id, :person_id, :subject_type, :subject_id, :fact_type, :fact_value, :epistemic_status, :created_at)"""),
            {
                "id": "handoff-after-new-source",
                "person_id": person_id,
            "subject_type": "care_recipient",
            "subject_id": person_id,
                "fact_type": "caregiver_observation",
                "fact_value": "Caregiver reports a changed afternoon routine.",
                "epistemic_status": "reported",
                "created_at": (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat(),
            },
        )

    retrieved = test_client.get(f"/api/v1/handoff-drafts/{draft_id}", headers=headers)
    assert retrieved.status_code == 200, retrieved.text
    assert retrieved.json()["source_freshness"]["status"] == "stale"


def test_qwen_handoff_generation_uses_cold_start_timeout_and_bounded_output(monkeypatch):
    import json
    import app.api.handoff_drafts as handoff_drafts

    monkeypatch.setattr(handoff_drafts, "get_ollama_config", lambda: ("http://ollama", "qwen3.5:4b", 30))
    observed = {}

    def capture_inference(messages, **kwargs):
        observed["messages"] = messages
        observed.update(kwargs)
        return json.dumps({"items": [{
            "section": "Recent observations and changes",
            "source_ref": "care_events:real-event",
                "summary": "The caregiver reported a quiet morning.",
                "supporting_quote": "Caregiver reported a quiet morning.",
        }]})

    monkeypatch.setattr(handoff_drafts, "qwen_chat", capture_inference)
    result = handoff_drafts._generate_grounded_handoff(
        [{
            "source_table": "care_events",
            "source_id": "real-event",
            "source_type": "care_event",
            "epistemic_status": "caregiver_reported",
            "record_status": "recorded",
            "event_at": None,
            "recorded_at": None,
            "text": "Caregiver reported a quiet morning.",
        }],
        "family_transition",
        "family",
    )

    assert result["status"] == "generated"
    assert observed["timeout"] == 150
    assert observed["options"]["num_predict"] == 768
    assert observed["response_format"]["properties"]["items"]["maxItems"] == 6
    assert "summary" in observed["response_format"]["properties"]["items"]["items"]["required"]
    assert "supporting_quote" in observed["response_format"]["properties"]["items"]["items"]["required"]
    assert observed["response_format"]["properties"]["items"]["items"]["properties"]["source_ref"]["enum"] == ["care_events:real-event"]
    prompt_sources = json.loads(observed["messages"][1]["content"])["sources"]
    assert len(prompt_sources) == 1
    assert len(prompt_sources[0]["source_text"]) <= 600

def test_qwen_handoff_generation_bounds_context_and_attaches_only_selected_source_text(monkeypatch):
    import json
    import app.api.handoff_drafts as handoff_drafts

    monkeypatch.setattr(handoff_drafts, "get_ollama_config", lambda: ("http://ollama", "qwen3.5:4b", 30))
    observed = {}

    def capture_inference(messages, **kwargs):
        observed["messages"] = messages
        observed.update(kwargs)
        return json.dumps({
            "items": [{
                "section": "Recent observations and changes",
                "source_ref": "care_events:event-9",
                "summary": "The source records exact event 9 text.",
                "supporting_quote": "Exact source text for event 9.",
            }]
        })

    monkeypatch.setattr(handoff_drafts, "qwen_chat", capture_inference)
    records = [
        {
            "source_table": "care_events",
            "source_id": f"event-{index}",
            "source_type": "care_event",
            "epistemic_status": "caregiver_reported",
            "record_status": "recorded",
            "event_at": f"2026-11-{index + 1:02d}T08:00:00+00:00",
            "recorded_at": f"2026-11-{index + 1:02d}T08:05:00+00:00",
            "text": f"Exact source text for event {index}. " * 40,
        }
        for index in range(10)
    ]

    result = handoff_drafts._generate_grounded_handoff(
        records,
        "professional_appointment",
        "professional",
    )

    prompt_sources = json.loads(observed["messages"][1]["content"])["sources"]
    assert result["status"] == "generated"
    assert result["sources_available"] == 10
    assert result["sources_considered"] == 8
    assert result["sources_represented"] == 1
    assert result["sources_omitted"] == 9
    assert result["sources_omitted_from_context_count"] == 2
    assert result["sources_considered_but_not_used_count"] == 7
    assert result["sources_omitted_from_context_refs"] == [
        "care_events:event-0", "care_events:event-1"
    ]
    assert result["sources_considered_but_not_used_refs"] == [
        "care_events:event-2", "care_events:event-3", "care_events:event-4",
        "care_events:event-5", "care_events:event-6", "care_events:event-7",
        "care_events:event-8"
    ]
    assert result["source_selection_policy"] == "conflict_bundle_then_recency_v1"
    assert len(prompt_sources) == 8
    assert all(len(item["source_text"]) <= 600 for item in prompt_sources)
    assert prompt_sources[0]["source_ref"] == "care_events:event-9"
    assert prompt_sources[-1]["source_ref"] == "care_events:event-2"
    assert result["sections"][0]["source_ref"] == "care_events:event-9"
    assert result["sections"][0]["text"] == records[9]["text"][:1200]
    assert result["sections"][0]["supporting_quote"] == "Exact source text for event 9."
    assert result["sections"][0]["summary"] == "The source records exact event 9 text."

def test_handoff_claim_provenance_links_each_exact_quote_to_its_own_source():
    from app.api.handoff_drafts import _handoff_claim_provenance

    content = {
        "generation": {
            "sections": [
                {
                    "section": "Recent observations",
                    "text": "Caregiver reported a quiet morning.",
                    "summary": "The caregiver reported a quiet morning.",
                    "supporting_quote": "Caregiver reported a quiet morning.",
                    "source_ref": "care_events:event-1",
                },
                {
                    "section": "Earlier history",
                    "text": "A clinic note mentioned unsteadiness.",
                    "summary": "A clinic note mentioned unsteadiness.",
                    "supporting_quote": "A clinic note mentioned unsteadiness.",
                    "source_ref": "evidence:note-2",
                },
            ]
        }
    }
    snapshot = {
        "source_records": [
            {
                "source_type": "care_event",
                "source_table": "care_events",
                "source_id": "event-1",
                "text": "Caregiver reported a quiet morning.",
                "event_at": "2026-11-10T08:00:00+00:00",
                "recorded_at": "2026-11-10T08:05:00+00:00",
                "stale_warning": False,
                "evidence_ids": ["note-1"],
                "evidence_sources": [{"evidence_id": "note-1", "reported_by_label": "Daughter"}],
            },
            {
                "source_type": "evidence",
                "source_table": "evidence",
                "source_id": "note-2",
                "text": "A clinic note mentioned unsteadiness.",
                "event_at": "2026-10-01T08:00:00+00:00",
                "recorded_at": "2026-10-01T08:05:00+00:00",
                "stale_warning": True,
            },
        ]
    }
    provenance = _handoff_claim_provenance(content, snapshot)
    assert provenance["coverage"] == "all_claims_have_source_quotes"
    assert provenance["claims"][0]["support_status"] == "matched_saved_source_quote"
    assert provenance["claims"][0]["source_references"][0]["record_id"] == "event-1"
    assert provenance["claims"][0]["source_references"][0]["related_evidence"][0]["reported_by_label"] == "Daughter"
    assert provenance["claims"][1]["support_status"] == "matched_historical_only"
    assert provenance["claims"][1]["source_references"][0]["source_state_label"]

def test_observation_correction_marks_prepared_handoff_source_stale(client, monkeypatch):
    from app.api import handoff_drafts
    from app.models.care_continuity import EvidenceObservation

    test_client, session = client
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    now = datetime.now(timezone.utc)
    source_text = "She felt unsteady near the kitchen."
    db = TestSessionLocal()
    try:
        evidence = Evidence(
            id="handoff-corrected-observation-evidence",
            person_id=person_id,
            type="caregiver_report",
            source_text=source_text,
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_label="Daughter",
        )
        event = CareEvent(
            id="handoff-corrected-observation-event",
            person_id=person_id,
            event_type="structured_daily_capture",
            status="recorded",
            occurred_at=now - timedelta(hours=2),
            title="Unsteadiness near the kitchen",
            description=source_text,
            evidence_ids=["handoff-corrected-observation-evidence"],
            created_by_caregiver_id=caregiver_id,
        )
        original = EvidenceObservation(
            id="handoff-corrected-observation-original",
            person_id=person_id,
            evidence_id=evidence.id,
            observation_kind="caregiver_report",
            epistemic_status="reported",
            subject_label="person receiving care",
            attribute="unsteadiness",
            value_text="unsteady",
            source_passage=source_text,
            source_span_start=0,
            source_span_end=len(source_text),
            extraction_method="human_entered",
            extraction_version="test-v1",
            created_by_caregiver_id=caregiver_id,
            recorded_at=now - timedelta(hours=1),
        )
        db.add_all([evidence, event, original])
        db.commit()
        event_id = event.id
        evidence_id = evidence.id
        original_observation_id = original.id
    finally:
        db.close()

    monkeypatch.setattr(
        handoff_drafts,
        "_generate_grounded_handoff",
        lambda *args, **kwargs: {"status": "not_generated_no_eligible_source_text", "provider": "ollama", "model": "test", "sections": []},
    )
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    prepared = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=headers,
        json={"purpose": "family_transition", "window_days": 30},
    )
    assert prepared.status_code == 200, prepared.text
    draft_id = prepared.json()["draft_id"]
    event_reference = next(
        item for item in prepared.json()["source_references"]
        if item["source_id"] == event_id
    )
    assert event_reference["details"]["source_observation_history"]["records"][0]["source_state"] == "current_version"

    db = TestSessionLocal()
    try:
        corrected = EvidenceObservation(
            id="handoff-corrected-observation-current",
            person_id=person_id,
            evidence_id=evidence_id,
            supersedes_observation_id=original_observation_id,
            correction_rationale="The caregiver corrected the original interpretation.",
            observation_kind="caregiver_report",
            epistemic_status="reported",
            subject_label="person receiving care",
            attribute="unsteadiness",
            value_text="steady",
            source_passage=source_text,
            source_span_start=0,
            source_span_end=len(source_text),
            extraction_method="human_entered",
            extraction_version="test-v1",
            created_by_caregiver_id=caregiver_id,
            recorded_at=datetime.now(timezone.utc),
        )
        db.add(corrected)
        db.commit()
    finally:
        db.close()

    retrieved = test_client.get(
        f"/api/v1/handoff-drafts/{draft_id}",
        headers=headers,
    )
    assert retrieved.status_code == 200, retrieved.text
    assert retrieved.json()["source_freshness"]["status"] == "stale"


def test_handoff_includes_only_valid_necessary_open_questions(client):
    test_client, session = client
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    db = TestSessionLocal()
    try:
        source = Evidence(
            person_id=person_id,
            type="note",
            evidence_kind="caregiver_report",
            epistemic_status="caregiver_reported",
            source_text="The current mobility support plan is needed for the handoff decision.",
            uploaded_by_caregiver_id=caregiver_id,
            source_type="caregiver_report",
        )
        db.add(source)
        db.flush()
        db.add_all([
            OpenQuestion(
                id="handoff-necessary-question",
                person_id=person_id,
                question="What mobility support is required for the next handoff?",
                subject_type="person",
                subject_id=person_id,
                status="open",
                necessity="necessary",
                necessity_rationale="The receiving caregiver needs the current support level to safely plan transfers.",
                evidence_ids=[source.id],
                context=[{
                    "source_kind": "document_extraction",
                    "source_id": source.id,
                    "source_record_refs": [{"record_type": "evidence", "record_id": source.id}],
                    "necessity_assessment": {
                        "necessity_rationale": "The receiving caregiver needs the current support level to safely plan transfers.",
                        "decision_dependency": "The receiving caregiver cannot prepare the transfer plan without the current support level.",
                        "evidence_ids": [source.id],
                    },
                }],
            ),
            OpenQuestion(
                id="handoff-unassessed-question",
                person_id=person_id,
                question="What was the colour of the previous care folder?",
                subject_type="person",
                subject_id=person_id,
                status="open",
                necessity="not_assessed",
                evidence_ids=[source.id],
                context=[{"source_kind": "document_extraction"}],
            ),
        ])
        db.commit()
    finally:
        db.close()

    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={"purpose": "family_transition", "audience": "family", "window_days": 30},
    )
    assert response.status_code == 200, response.text
    question_refs = [
        item["source_id"] for item in response.json()["source_references"]
        if item.get("source_table") == "open_questions"
    ]
    assert "handoff-necessary-question" in question_refs
    assert "handoff-unassessed-question" not in question_refs


def test_handoff_paginates_source_history_and_discloses_the_safety_ceiling(client):
    test_client, session = client
    person_id = session["person"]["id"]
    with engine.begin() as connection:
        shared_timestamp = datetime.now(timezone.utc)
        for index in range(501):
            # Identical timestamps exercise the stable primary-key page tie-breaker.
            timestamp = shared_timestamp
            connection.execute(text("""
                INSERT INTO care_facts
                    (id, person_id, subject_type, fact_type, fact_value,
                     epistemic_status, effective_at, recorded_at, created_at, updated_at,
                     created_by_caregiver_id)
                VALUES
                    (:id, :person_id, 'care_recipient', 'caregiver_observation',
                     :value, 'reported', :timestamp, :timestamp, :timestamp, :timestamp,
                     :caregiver_id)
            """), {
                "id": f"handoff-limit-fact-{index}",
                "person_id": person_id,
                "value": f"Caregiver report number {index}",
                "timestamp": timestamp,
                "caregiver_id": session["caregiver"]["id"],
            })

    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={"purpose": "family_transition", "audience": "family", "window_days": 30},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    facts = body["source_statuses"]["care_facts"]
    assert facts["returned_count"] == 500
    fact_refs = [
        item["source_id"] for item in body["source_references"]
        if item.get("source_table") == "care_facts"
    ]
    assert len(fact_refs) == 500
    assert len(set(fact_refs)) == 500
    assert facts["has_more"] is True
    assert facts["retrieval_complete"] is False
    assert body["retrieval_complete"] is False
    assert {"source": "care_facts", "status": "partial",
            "reason": "source_projection_reached_500_record_safety_limit",
            "returned_count": 500} in body["limitations"]
    assert body["partial_sources"] == [{"source": "care_facts", "returned_count": 500, "reason": None}]

def test_draft_includes_caregiver_reviewable_medication_assertions_with_source_lineage(client):
    test_client, session = client
    token = session["access_token"]
    created = test_client.post(
        "/api/v1/care-continuity/medications",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "name": "Example prescribed medicine",
            "dose": "5 mg",
            "note": "Caregiver-reported medication",
            "attributes": {
                "strength": "250 mg per tablet",
                "route": "by mouth",
                "frequency": "once daily",
                "schedule": "with breakfast",
            },
        },
    )
    assert created.status_code == 201, created.text
    created_body = created.json()
    assert created_body["record_status"] == "awaiting_caregiver_review"

    historical_assertion_id = "handoff-historical-medication-assertion"
    historical_at = datetime.now(timezone.utc) - timedelta(days=120)
    history_db = TestSessionLocal()
    try:
        history_db.add(CareAssertion(
            id=historical_assertion_id,
            person_id=session["person"]["id"],
            subject_type="medication",
            subject_id="historical-medication-subject",
            field="status",
            assertion_kind="event",
            asserted_value="discontinued",
            source_label="Caregiver report",
            source_text="Caregiver reported that Example medicine was discontinued four months ago.",
            source_context={},
            evidence_ids=[],
            assertion_status="historical",
            epistemic_state="reported",
            observed_at=historical_at,
            recorded_at=historical_at,
            created_by_caregiver_id=session["caregiver"]["id"],
        ))
        history_db.commit()
    finally:
        history_db.close()

    appointment = Appointment(
        id="handoff-medication-appointment",
        person_id=session["person"]["id"],
        title="Medication review",
        scheduled_at=datetime.now(timezone.utc) + timedelta(days=2),
        status="scheduled",
        created_by_caregiver_id=session["caregiver"]["id"],
    )
    db = TestSessionLocal()
    try:
        db.add(appointment)
        db.commit()
    finally:
        db.close()
    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {token}"},
        json={"purpose": "professional_appointment", "audience": "professional", "window_days": 30, "appointment_id": "handoff-medication-appointment"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source_statuses"]["medications"]["status"] == "available"
    medication_refs = [
        item for item in body["source_references"]
        if item["source_type"] == "medication_assertion"
    ]
    assert len(medication_refs) >= 2, "name and explicit status assertions must both be retained"
    assert all(item["source_table"] == "care_assertions" for item in medication_refs)
    assert all(item["epistemic_status"] == "reported" for item in medication_refs)
    assert all(item["record_status"] in {"reported", "review_required"} for item in medication_refs)
    medication_fields = {item["details"]["medication_field"] for item in medication_refs}
    assert {"name", "status", "dose", "strength", "route", "frequency", "schedule"} <= medication_fields
    assert any(
        item["source_id"] == historical_assertion_id
        and item["record_status"] == "historical"
        for item in body["source_references"]
    ), "latest historical medication assertions must remain visible outside the requested event window"
    assert body["retrieval_complete"] is False, "unavailable allergy evidence must remain an explicit completeness gap"
    assert any(item["source"] == "allergies" for item in body["limitations"])

def test_qwen_unavailable_uses_exact_source_only_briefing_fallback(monkeypatch):
    import app.api.handoff_drafts as handoff_drafts

    def unavailable():
        raise RuntimeError("Qwen is not configured in this test environment")

    monkeypatch.setattr(handoff_drafts, "get_ollama_config", unavailable)
    source_text = "Caregiver reported that breakfast was mostly uneaten."
    result = handoff_drafts._generate_grounded_handoff([{
        "source_table": "care_facts",
        "source_id": "fallback-fact-001",
        "source_type": "lcr_fact",
        "epistemic_status": "reported",
        "record_status": "current",
        "event_at": "2026-11-19T08:00:00+00:00",
        "recorded_at": "2026-11-19T08:10:00+00:00",
        "text": source_text,
    }], "period_summary", "family")

    assert result["status"] == "source_only_fallback"
    assert result["provider"] is None
    assert result["generation_contract"] == "exact_source_text_only_no_model_paraphrase"
    assert result["sections"][0]["summary"] == source_text
    assert result["sections"][0]["supporting_quote"] == source_text
    assert result["sections"][0]["source_ref"] == "care_facts:fallback-fact-001"
    provenance = handoff_drafts._handoff_claim_provenance(
        {"generation": result},
        {"source_records": [{
            "source_table": "care_facts",
            "source_id": "fallback-fact-001",
            "text": source_text,
            "event_at": "2026-11-19T08:00:00+00:00",
            "recorded_at": "2026-11-19T08:10:00+00:00",
        }]},
    )
    assert provenance["claims"][0]["claim_type"] == "source_only_lcr_excerpt"
    assert provenance["claims"][0]["semantic_entailment_status"] == "not_applicable_no_paraphrase"
    snapshot = {"source_records": [{
        "source_table": "care_facts",
        "source_id": "fallback-fact-001",
        "text": source_text,
    }]}
    content = {"generation": result}
    assert handoff_drafts._validate_draft_quotes(content, snapshot) is True
    edited = {"generation": {**result, "sections": [{
        **result["sections"][0],
        "summary": "The person refused breakfast.",
    }]}}
    assert handoff_drafts._validate_draft_quotes(edited, snapshot) is False

def test_appointment_briefing_requires_and_retrieves_one_person_scoped_appointment(client):
    test_client, session = client
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    db = TestSessionLocal()
    try:
        selected = Appointment(
            id="briefing-selected-appointment",
            person_id=person_id,
            title="Primary care follow-up",
            scheduled_at=datetime.now(timezone.utc) + timedelta(days=3),
            provider="Primary care clinician",
            status="scheduled",
            preparation_notes="Review recent sleep and appetite observations.",
            created_by_caregiver_id=caregiver_id,
        )
        unrelated = Appointment(
            id="briefing-unrelated-appointment",
            person_id=person_id,
            title="Dental appointment",
            scheduled_at=datetime.now(timezone.utc) + timedelta(days=10),
            provider="Dental clinic",
            status="scheduled",
            created_by_caregiver_id=caregiver_id,
        )
        db.add_all([selected, unrelated])
        db.commit()
    finally:
        db.close()

    headers = {"Authorization": f"Bearer {session['access_token']}"}
    missing = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=headers,
        json={"purpose": "professional_appointment", "audience": "professional", "window_days": 30},
    )
    assert missing.status_code == 422, missing.text

    available = test_client.get("/api/v1/handoff-drafts/appointments", headers=headers)
    assert available.status_code == 200, available.text
    assert {item["id"] for item in available.json()["items"]} == {
        "briefing-selected-appointment", "briefing-unrelated-appointment"
    }
    assert all(item["dependency_review_status"] == "clear" for item in available.json()["items"])

    prepared = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=headers,
        json={
            "purpose": "professional_appointment",
            "audience": "professional",
            "window_days": 30,
            "appointment_id": "briefing-selected-appointment",
        },
    )
    assert prepared.status_code == 200, prepared.text
    body = prepared.json()
    assert body["appointment_id"] == "briefing-selected-appointment"
    assert body["selected_appointment"]["title"] == "Primary care follow-up"
    appointment_refs = [
        item for item in body["source_references"]
        if item["source_table"] == "appointments"
    ]
    assert [item["source_id"] for item in appointment_refs] == ["briefing-selected-appointment"]

    from app.models.care import Correction
    from app.models.care_continuity import CareDependencyReassessment

    db = TestSessionLocal()
    correction_id = "briefing-correction-" + uuid.uuid4().hex
    try:
        db.add_all([
            CareEvent(
                id="briefing-corrected-event",
                person_id=person_id,
                event_type="fall_report",
                status="recorded",
                occurred_at=datetime.now(timezone.utc),
                title="Synthetic event awaiting correction review",
                description="Synthetic caregiver-reported event for handoff source filtering.",
                created_by_caregiver_id=caregiver_id,
            ),
            CareEvent(
                id="briefing-current-event",
                person_id=person_id,
                event_type="fall_report",
                status="recorded",
                occurred_at=datetime.now(timezone.utc),
                title="Synthetic current care event",
                description="Independent current event retained in the handoff source list.",
                created_by_caregiver_id=caregiver_id,
            ),
        ])
        db.flush()
        db.add(Correction(
            id=correction_id,
            person_id=person_id,
            target_type="care_event",
            target_id="briefing-corrected-event",
            original_text="Original event date.",
            corrected_text="Corrected event date.",
            reason="Handoff appointment picker regression.",
            caregiver_id=caregiver_id,
            idempotency_key=correction_id,
            request_sha256=hashlib.sha256(correction_id.encode()).hexdigest(),
            processing_status="completed",
        ))
        db.flush()
        db.add(CareDependencyReassessment(
            id="briefing-event-review-" + uuid.uuid4().hex,
            person_id=person_id,
            correction_id=correction_id,
            changed_record_type="care_event",
            changed_record_id="briefing-corrected-event",
            dependent_type="care_event",
            dependent_id="briefing-corrected-event",
            consumer_kind="care_event",
            dependency_path=[
                {"record_type": "care_event", "record_id": "briefing-corrected-event"},
            ],
            prerequisite_revision_vector=[],
            outcome_status="review_required",
            reason_code="prerequisite_corrected",
            created_by_caregiver_id=caregiver_id,
        ))
        db.add(CareDependencyReassessment(
            id="briefing-appointment-review-" + uuid.uuid4().hex,
            person_id=person_id,
            correction_id=correction_id,
            changed_record_type="care_event",
            changed_record_id="briefing-corrected-event",
            dependent_type="appointment",
            dependent_id="briefing-selected-appointment",
            consumer_kind="appointment",
            dependency_path=[],
            prerequisite_revision_vector=[],
            outcome_status="review_required",
            reason_code="prerequisite_corrected",
            created_by_caregiver_id=caregiver_id,
        ))
        db.commit()
    finally:
        db.close()

    after_correction = test_client.get("/api/v1/handoff-drafts/appointments", headers=headers)
    assert after_correction.status_code == 200, after_correction.text
    review_status = {
        item["id"]: item["dependency_review_status"]
        for item in after_correction.json()["items"]
    }
    assert review_status["briefing-selected-appointment"] == "review_required"
    assert review_status["briefing-unrelated-appointment"] == "clear"
    assert after_correction.json()["dependency_review_required"] is True
    assert after_correction.json()["withheld_appointment_count"] == 1

    blocked_prepare = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=headers,
        json={
            "purpose": "professional_appointment",
            "audience": "professional",
            "window_days": 30,
            "appointment_id": "briefing-selected-appointment",
        },
    )
    assert blocked_prepare.status_code == 409, blocked_prepare.text

    family_draft = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=headers,
        json={"purpose": "family_transition", "audience": "family", "window_days": 30},
    )
    assert family_draft.status_code == 200, family_draft.text
    family_body = family_draft.json()
    assert all(
        item["source_id"] != "briefing-corrected-event"
        for item in family_body["source_references"]
        if item.get("source_table") == "care_events"
    )
    assert any(
        item["source_id"] == "briefing-current-event"
        for item in family_body["source_references"]
        if item.get("source_table") == "care_events"
    )
    assert family_body["source_statuses"]["care_events"]["dependency_review_status"] == "review_required"
    assert family_body["source_statuses"]["care_events"]["withheld_record_count"] == 1
    assert family_body["retrieval_complete"] is False



def test_handoff_source_dependency_gate_map_matches_declared_graph_targets():
    import ast
    from pathlib import Path
    from app.api.handoff_drafts import SOURCES, HANDOFF_DEPENDENCY_TYPES_BY_TABLE
    from app.services.care_continuity_execution import _DEPENDENCY_TARGET_TABLES

    assert set(HANDOFF_DEPENDENCY_TYPES_BY_TABLE) == set(SOURCES)
    assert all(
        _DEPENDENCY_TARGET_TABLES.get(dependency_type) == table_name
        for table_name, dependency_type in HANDOFF_DEPENDENCY_TYPES_BY_TABLE.items()
    )

    module_path = Path(__file__).parents[1] / "app" / "api" / "handoff_drafts.py"
    syntax_tree = ast.parse(module_path.read_text(encoding="utf-8"))
    sources_assignment = next(
        node for node in ast.walk(syntax_tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "SOURCES" for target in node.targets)
    )
    source_keys = [
        key.value for key in sources_assignment.value.keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    ]
    assert len(source_keys) == len(set(source_keys)), "SOURCES must not silently overwrite duplicate table definitions"


def test_postgres_enum_filter_uses_the_database_responsibility_status_label():
    from app.api.handoff_drafts import SOURCES

    assert SOURCES["caregiver_responsibilities"]["active_status_values"] == ("ACTIVE",)


def test_handoff_reflected_enum_filters_resolve_case_and_fail_closed():
    from types import SimpleNamespace
    from app.api.handoff_drafts import _database_enum_label

    enum_column = SimpleNamespace(type=SimpleNamespace(enums=["ACTIVE", "JOINT", "TEMPORARY"]))
    string_column = SimpleNamespace(type=SimpleNamespace())
    assert _database_enum_label(enum_column, "active") == "ACTIVE"
    assert _database_enum_label(enum_column, "JOINT") == "JOINT"
    assert _database_enum_label(enum_column, "missing") is None
    assert _database_enum_label(string_column, "active") == "active"
    from app.api.handoff_drafts import _database_enum_values
    coverage_gap_column = SimpleNamespace(type=SimpleNamespace(enums=["OPEN", "RESOLVED", "TRANSFERRED"]))
    assert _database_enum_values(coverage_gap_column, ("resolved", "completed", "closed")) == ("RESOLVED",)
    assert _database_enum_values(coverage_gap_column, ("unknown",)) == ()


def test_shared_only_handoff_projection_uses_enum_labels_and_fails_closed_without_schema_proof():
    from sqlalchemy import Boolean, Column, Enum, MetaData, String, Table, select
    from sqlalchemy.dialects import postgresql
    from app.api.handoff_drafts import _shared_only_source_query

    metadata = MetaData()
    enum_table = Table(
        "shared_observations",
        metadata,
        Column("id", String, primary_key=True),
        Column("information_visibility", Enum("PRIVATE", "SHARED", name="informationvisibility")),
    )
    compiled_enum = str(_shared_only_source_query(select(enum_table), enum_table).compile(
        dialect=postgresql.dialect()
    ))
    compiled = _shared_only_source_query(select(enum_table), enum_table).compile(
        dialect=postgresql.dialect()
    )
    assert next(
        value for key, value in compiled.params.items()
        if key.startswith("information_visibility")
    ) == "SHARED"

    promoted_table = Table(
        "promoted_observations",
        metadata,
        Column("id", String, primary_key=True),
        Column("is_promoted_to_shared", Boolean, nullable=False),
    )
    compiled_promoted = str(_shared_only_source_query(select(promoted_table), promoted_table).compile(
        dialect=postgresql.dialect()
    ))
    assert "is_promoted_to_shared IS true" in compiled_promoted

    unscoped_table = Table(
        "unscoped_observations",
        metadata,
        Column("id", String, primary_key=True),
    )
    compiled_unscoped = str(_shared_only_source_query(select(unscoped_table), unscoped_table).compile(
        dialect=postgresql.dialect()
    ))
    assert "WHERE false" in compiled_unscoped

def test_tampered_lcr_snapshot_is_unknown_and_cannot_be_approved(client):
    from app.models.privacy_delivery import HandoffDraft

    test_client, session = client
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    prepared = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=headers,
        json={"purpose": "family_transition", "audience": "family", "window_days": 30},
    )
    assert prepared.status_code == 200, prepared.text
    draft_id = prepared.json()["draft_id"]
    assert prepared.json()["source_freshness"]["status"] == "current"

    db = TestSessionLocal()
    try:
        draft = db.query(HandoffDraft).filter(HandoffDraft.id == draft_id).one()
        tampered_snapshot = dict(draft.source_snapshot)
        assert tampered_snapshot.get("integrity_version") == 2
        tampered_snapshot["caregiver_scope"] = "another-caregiver"
        tampered_snapshot["limitations"] = list(tampered_snapshot.get("limitations") or []) + [{
            "source": "care_facts",
            "status": "available",
            "reason": "tampered snapshot content",
        }]
        draft.source_snapshot = tampered_snapshot
        db.add(draft)
        db.commit()
    finally:
        db.close()

    retrieved = test_client.get(f"/api/v1/handoff-drafts/{draft_id}", headers=headers)
    assert retrieved.status_code == 200, retrieved.text
    assert retrieved.json()["source_freshness"]["status"] == "unknown"
    assert retrieved.json()["source_freshness"]["reason"] == "source_snapshot_integrity_check_failed"

    approval = test_client.post(
        f"/api/v1/handoff-drafts/{draft_id}/approve",
        headers=headers,
        json={
            "recipient_caregiver_ids": ["not-a-real-recipient"],
            "scope": ["lcr_summary"],
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
            "reviewed_source_refs": [],
            "semantic_review_acknowledged": True,
        },
    )
    assert approval.status_code == 409, approval.text


def test_handoff_draft_reads_require_explicit_operation_permissions(client):
    test_client, session = client
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=session["person"]["id"],
            caregiver_id=session["caregiver"]["id"],
        ).one()
        grant.can_manage_members = False
        grant.access_scope = "full_record"
        grant.permissions = ["view_lcr"]
        db.commit()
    finally:
        db.close()

    # LCR visibility alone must not expose handoff appointments or drafts.
    assert test_client.get("/api/v1/handoff-drafts/appointments", headers=headers).status_code == 403
    assert test_client.get("/api/v1/handoff-drafts", headers=headers).status_code == 403


def test_handoff_draft_snapshot_reads_require_document_permission(client):
    test_client, session = client
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    db = TestSessionLocal()
    try:
        grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=session["person"]["id"],
            caregiver_id=session["caregiver"]["id"],
        ).one()
        grant.can_manage_members = False
        grant.access_scope = "full_record"
        grant.permissions = ["view_lcr", "manage_handoffs"]
        db.commit()
    finally:
        db.close()

    # Drafts contain document-derived snapshots; manage_handoffs is insufficient.
    assert test_client.get("/api/v1/handoff-drafts", headers=headers).status_code == 403



def test_qwen_handoff_repairs_total_summary_word_count_and_revalidates(monkeypatch):
    import json
    import app.api.handoff_drafts as handoff_drafts

    monkeypatch.setattr(handoff_drafts, "get_ollama_config", lambda: ("http://ollama", "qwen-test", 30))
    calls = []

    def capture(messages, **kwargs):
        calls.append((messages, kwargs))
        summary = (
            "The caregiver reported a quiet morning with no other detail."
            if len(calls) == 2
            else "supported detail " * 260
        )
        return json.dumps({"items": [{
            "section": "Recent observations and changes",
            "source_ref": "care_events:quiet-morning",
            "summary": summary,
            "supporting_quote": "Caregiver reported a quiet morning.",
        }]})

    monkeypatch.setattr(handoff_drafts, "qwen_chat", capture)
    result = handoff_drafts._generate_grounded_handoff(
        [{
            "source_table": "care_events",
            "source_id": "quiet-morning",
            "source_type": "care_event",
            "epistemic_status": "caregiver_reported",
            "record_status": "recorded",
            "event_at": None,
            "recorded_at": None,
            "text": "Caregiver reported a quiet morning.",
        }],
        "family_transition",
        "family",
    )

    assert result["status"] == "generated"
    assert len(calls) == 2
    assert "total word count" in calls[1][0][-1]["content"].lower()
    assert "Preserve every supported distinction" in calls[1][0][-1]["content"]
    assert result["sections"][0]["summary"] == "The caregiver reported a quiet morning with no other detail."

def test_handoff_snapshot_marks_corrected_and_uncheckable_events_as_historical():
    import app.api.handoff_drafts as handoff_drafts

    records = [{
        "source_table": "care_events",
        "source_id": "corrected-event",
        "source_type": "care_event",
        "text": "The original caregiver report.",
        "details": {},
        "stale_warning": False,
    }, {
        "source_table": "care_events",
        "source_id": "missing-lineage-event",
        "source_type": "care_event",
        "text": "A separate caregiver report.",
        "details": {},
        "stale_warning": False,
    }]
    context = {
        "sources": {
            "events": {
                "items": [{
                    "id": "corrected-event",
                    "correction_lineage_status": "checked",
                    "information_status": "historical_event",
                    "interpretation_limit": "A correction superseded the original report.",
                    "superseded_by_corrections": [{
                        "corrected_text": "The corrected caregiver account.",
                    }],
                }],
            },
        },
    }

    attached = handoff_drafts._attach_event_correction_lineage(records, context)
    by_id = {item["source_id"]: item for item in attached}
    assert by_id["corrected-event"]["information_status"] == "historical_event"
    assert by_id["corrected-event"]["details"]["corrections"][0]["corrected_text"] == (
        "The corrected caregiver account."
    )
    assert by_id["missing-lineage-event"]["information_status"] == "event_currentness_unknown"
    assert by_id["missing-lineage-event"]["stale_warning"] is True

    # A canonical row that says "current" is still not safe when its
    # correction lineage could not be checked.
    incomplete_lineage = handoff_drafts._attach_event_correction_lineage([{
        "source_table": "care_events",
        "source_id": "incomplete-lineage-event",
        "text": "A report whose correction lineage is unavailable.",
        "details": {},
    }], {"sources": {"events": {"items": [{
        "id": "incomplete-lineage-event",
        "information_status": "current",
        "correction_lineage_status": "failed",
        "interpretation_limit": "Correction history unavailable.",
    }]}}})
    assert incomplete_lineage[0]["stale_warning"] is True
    assert handoff_drafts._handoff_event_is_current_for_generation(incomplete_lineage[0]) is False

    provenance = handoff_drafts._handoff_claim_provenance({
        "generation": {
            "status": "generated",
            "sections": [{
                "source_ref": "care_events:corrected-event",
                "summary": "The original caregiver report.",
                "supporting_quote": "The original caregiver report.",
            }],
        },
    }, {"source_records": attached})
    claim = provenance["claims"][0]
    assert claim["support_status"] == "matched_historical_only"
    assert claim["source_references"][0]["information_status"] == "historical_event"
    assert claim["source_references"][0]["corrections"][0]["corrected_text"] == (
        "The corrected caregiver account."
    )



def test_handoff_source_only_fallback_labels_corrected_events_as_history():
    assert handoff_drafts._handoff_fallback_event_section({
        "source_table": "care_events",
        "information_status": "historical_event",
        "correction_lineage_status": "checked",
        "stale_warning": True,
    }) == "Relevant historical context"
    assert handoff_drafts._handoff_fallback_event_section({
        "source_table": "care_events",
        "information_status": "event_currentness_unknown",
        "correction_lineage_status": "failed",
        "stale_warning": True,
    }) == "Relevant historical context"
    assert handoff_drafts._handoff_fallback_event_section({
        "source_table": "care_events",
        "information_status": "current",
        "correction_lineage_status": "checked",
        "stale_warning": False,
    }) == "Recent observations"


def test_handoff_model_excludes_historical_or_unverified_care_events_from_current_narration():
    current = {
        "source_table": "care_events",
        "correction_lineage_status": "checked",
        "information_status": "current",
        "stale_warning": False,
    }
    historical = {
        "source_table": "care_events",
        "correction_lineage_status": "checked",
        "information_status": "historical_event",
        "stale_warning": True,
    }
    pending = {
        "source_table": "care_events",
        "correction_lineage_status": "checked",
        "information_status": "event_correction_pending",
        "stale_warning": True,
    }
    unknown = {
        "source_table": "care_events",
        "correction_lineage_status": "failed",
        "information_status": "event_currentness_unknown",
        "stale_warning": True,
    }
    non_event = {"source_table": "appointments", "stale_warning": True}
    assert handoff_drafts._handoff_event_is_current_for_generation(current) is True
    assert handoff_drafts._handoff_event_is_current_for_generation(historical) is False
    assert handoff_drafts._handoff_event_is_current_for_generation(pending) is False
    assert handoff_drafts._handoff_event_is_current_for_generation(unknown) is False
    assert handoff_drafts._handoff_event_is_current_for_generation(non_event) is True


def test_handoff_generation_receives_correction_status_and_corrected_wording(monkeypatch):
    import app.api.handoff_drafts as handoff_drafts

    captured = []
    monkeypatch.setattr(
        handoff_drafts, "get_ollama_config",
        lambda: ("http://ollama", "qwen-test", 30),
    )

    def capture(messages, **kwargs):
        captured.append(messages)
        return json.dumps({"items": [{
            "section": "Recent observations",
            "source_ref": "care_events:corrected-event",
            "summary": "The earlier report was corrected.",
            "supporting_quote": "Caregiver reported that medicine was given.",
        }]})

    monkeypatch.setattr(handoff_drafts, "qwen_chat", capture)
    result = handoff_drafts._generate_grounded_handoff([{
        "source_table": "care_events",
        "source_id": "corrected-event",
        "source_type": "care_event",
        "epistemic_status": "caregiver_reported",
        "record_status": "recorded",
        "event_at": "2026-11-24T10:00:00+00:00",
        "recorded_at": "2026-11-24T10:05:00+00:00",
        "stale_warning": True,
        "information_status": "historical_event",
        "correction_lineage_status": "checked",
        "interpretation_limit": "The original wording is historical only.",
        "corrections": [{
            "original_text": "Medicine was given.",
            "corrected_text": "The caregiver did not witness medicine being given.",
            "reason": "The earlier report overstated what was observed.",
        }],
        "text": "Caregiver reported that medicine was given.",
    }], "family_transition", "family")

    prompt = captured[0][1]["content"]
    assert result["status"] == "generated"
    assert '"information_status": "historical_event"' in prompt
    assert "The caregiver did not witness medicine being given." in prompt
    assert "must never be described as the current account" in prompt

def test_daily_care_handoff_fingerprint_changes_when_correction_lineage_changes(client):
    import app.api.handoff_drafts as handoff_drafts

    _, session = client
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    now = datetime.now(timezone.utc)
    db = TestSessionLocal()
    try:
        event = CareEvent(
            id="handoff-lineage-fingerprint-event",
            person_id=person_id,
            event_type="observation",
            status="recorded",
            occurred_at=now - timedelta(hours=2),
            title="Medication report",
            description="Caregiver reported that medication was given.",
            evidence_ids=[],
            created_by_caregiver_id=caregiver_id,
            time_provenance="caregiver_reported",
        )
        db.add(event)
        db.flush()

        before_lineage = handoff_drafts._care_event_correction_fingerprint_snapshot(
            db, person_id, event.id,
        )
        before = handoff_drafts._fingerprint(
            handoff_drafts._daily_care_fingerprint_payload(
                event, [], {}, {}, before_lineage,
            )
        )
        assert before_lineage["status"] == "checked"
        assert before_lineage["corrections"] == []

        correction = Correction(
            id=str(uuid.uuid4()),
            person_id=person_id,
            target_type="care_event",
            target_id=event.id,
            original_text="Medication was given.",
            corrected_text="The caregiver did not witness medication being given.",
            reason="The original report overstated what was observed.",
            caregiver_id=caregiver_id,
            processing_status="pending",
            processing_attempts=0,
        )
        db.add(correction)
        db.flush()
        pending_lineage = handoff_drafts._care_event_correction_fingerprint_snapshot(
            db, person_id, event.id,
        )
        pending = handoff_drafts._fingerprint(
            handoff_drafts._daily_care_fingerprint_payload(
                event, [], {}, {}, pending_lineage,
            )
        )
        assert pending != before
        assert pending_lineage["corrections"][0]["processing_status"] == "pending"

        correction.processing_status = "completed"
        correction.processing_attempts = 1
        db.flush()
        db.add(CareRecordRelationship(
            id=str(uuid.uuid4()),
            person_id=person_id,
            source_type="correction",
            source_id=correction.id,
            relationship_type="corrects",
            target_type="care_event",
            target_id=event.id,
            provenance="Caregiver correction; original report retained.",
            created_by_caregiver_id=caregiver_id,
        ))
        db.flush()
        completed_lineage = handoff_drafts._care_event_correction_fingerprint_snapshot(
            db, person_id, event.id,
        )
        completed = handoff_drafts._fingerprint(
            handoff_drafts._daily_care_fingerprint_payload(
                event, [], {}, {}, completed_lineage,
            )
        )
        assert completed != pending
        assert completed_lineage["relationships"][0]["source_id"] == correction.id
    finally:
        db.close()



def test_qwen_handoff_prioritizes_unresolved_conflict_and_both_linked_caregiver_assertions(monkeypatch):
    import app.api.handoff_drafts as handoff_drafts

    captured = []
    monkeypatch.setattr(
        handoff_drafts, "get_ollama_config",
        lambda: ("http://ollama", "qwen-test", 30),
    )

    records = [
        {
            "source_table": "contradictions",
            "source_id": "mobility-conflict",
            "source_type": "care_conflict",
            "epistemic_status": "conflicting",
            "record_status": "not_recorded",
            "event_at": "2026-11-01T09:00:00+00:00",
            "recorded_at": "2026-11-02T09:00:00+00:00",
            "details": {
                "resolution_status": "unresolved",
                "source_assertion_ids": ["daughter-assertion", "son-assertion"],
                "resolution_scope": "mobility support during morning transfers",
                "unresolved_remainder": "The accounts have not been reconciled.",
            },
            "text": "Conflicting care information: family reports differ about mobility support.",
        },
        {
            "source_table": "care_assertions",
            "source_id": "daughter-assertion",
            "source_type": "care_assertion",
            "epistemic_status": "caregiver_reported",
            "record_status": "accepted",
            "event_at": "2026-10-31T08:00:00+00:00",
            "recorded_at": "2026-10-31T09:00:00+00:00",
            "text": "Daughter reported that Mum needed two-person support during morning transfers.",
        },
        {
            "source_table": "care_assertions",
            "source_id": "son-assertion",
            "source_type": "care_assertion",
            "epistemic_status": "caregiver_reported",
            "record_status": "accepted",
            "event_at": "2026-10-31T08:00:00+00:00",
            "recorded_at": "2026-10-31T10:00:00+00:00",
            "text": "Son reported that Mum transferred with one-person support during the same morning period.",
        },
        {
            "source_table": "contradictions",
            "source_id": "nutrition-conflict",
            "source_type": "care_conflict",
            "epistemic_status": "conflicting",
            "record_status": "not_recorded",
            "event_at": "2026-11-03T09:00:00+00:00",
            "recorded_at": "2026-11-03T09:05:00+00:00",
            "details": {
                "resolution_status": "unresolved",
                "source_assertion_ids": ["daughter-food-assertion", "son-food-assertion"],
                "resolution_scope": "breakfast intake",
                "unresolved_remainder": "The reports have not been reconciled.",
            },
            "text": "Conflicting care information: family reports differ about breakfast intake.",
        },
        {
            "source_table": "care_assertions",
            "source_id": "daughter-food-assertion",
            "source_type": "care_assertion",
            "epistemic_status": "caregiver_reported",
            "record_status": "accepted",
            "event_at": "2026-11-02T08:00:00+00:00",
            "recorded_at": "2026-11-02T08:10:00+00:00",
            "text": "Daughter reported that breakfast was mostly eaten.",
        },
        {
            "source_table": "care_assertions",
            "source_id": "son-food-assertion",
            "source_type": "care_assertion",
            "epistemic_status": "caregiver_reported",
            "record_status": "accepted",
            "event_at": "2026-11-02T08:00:00+00:00",
            "recorded_at": "2026-11-02T08:20:00+00:00",
            "text": "Son reported that breakfast was mostly untouched.",
        },
        {
            "source_table": "care_assertions",
            "source_id": "person-voice-assertion",
            "source_type": "care_assertion",
            "epistemic_status": "reported",
            "record_status": "accepted",
            "event_at": "2026-12-02T10:10:00+00:00",
            "recorded_at": "2026-12-02T10:11:00+00:00",
            "details": {
                "source_label": "Person's own words, recorded in a caregiver-reviewed document",
                "epistemic_state": "reported",
                "assertion_status": "accepted",
                "source_context": {
                    "kind": "caregiver_reviewed_document_candidate",
                    "authority": "caregiver_reviewed_report_not_independently_verified",
                    "document_candidate": {"source_attribution": "patient_reported"},
                },
            },
            "text": "The person said they prefer a quiet evening routine.",
        },
        {
            "source_table": "care_events",
            "source_id": "newer-unrelated-event",
            "source_type": "care_event",
            "epistemic_status": "caregiver_reported",
            "record_status": "recorded",
            "event_at": "2026-12-02T10:00:00+00:00",
            "recorded_at": "2026-12-02T10:05:00+00:00",
            "text": "A newer unrelated observation was recorded.",
        },
    ]

    def capture(messages, **kwargs):
        captured.append(messages)
        return json.dumps({"items": [
            {
                "section": "Recent observations",
                "source_ref": "care_assertions:daughter-assertion",
                "summary": "The daughter reported that two-person support was needed.",
                "supporting_quote": "Daughter reported that Mum needed two-person support during morning transfers.",
            },
            {
                "section": "Recent observations",
                "source_ref": "care_assertions:son-assertion",
                "summary": "The son reported that one-person support was used.",
                "supporting_quote": "Son reported that Mum transferred with one-person support during the same morning period.",
            },
            {
                "section": "Care preferences",
                "source_ref": "care_assertions:person-voice-assertion",
                "summary": "The person said they prefer a quiet evening routine.",
                "supporting_quote": "The person said they prefer a quiet evening routine.",
            },
        ]})

    monkeypatch.setattr(handoff_drafts, "qwen_chat", capture)
    result = handoff_drafts._generate_grounded_handoff(
        records, "family_transition", "family"
    )

    assert result["status"] == "generated"
    model_payload = json.loads(captured[0][1]["content"])
    model_sources = {item["source_ref"]: item for item in model_payload["sources"]}
    assert set(model_sources) == {
        "contradictions:mobility-conflict",
        "care_assertions:daughter-assertion",
        "care_assertions:son-assertion",
        "contradictions:nutrition-conflict",
        "care_assertions:daughter-food-assertion",
        "care_assertions:son-food-assertion",
        "care_assertions:person-voice-assertion",
        "care_events:newer-unrelated-event",
    }
    assert "newer-unrelated-event" in json.dumps(model_payload)
    assert model_sources["contradictions:nutrition-conflict"]["conflict_context"]["source_assertion_ids"] == ["daughter-food-assertion", "son-food-assertion"]
    assert model_sources["care_assertions:person-voice-assertion"]["source_attribution"] == {
        "source_label": "Person's own words, recorded in a caregiver-reviewed document",
        "source_attribution": "patient_reported",
        "epistemic_state": "reported",
        "assertion_status": "accepted",
        "event_time_text": None,
        "source_context_kind": "caregiver_reviewed_document_candidate",
    }

    conflict = model_sources["contradictions:mobility-conflict"]["conflict_context"]
    assert conflict["resolution_status"] == "unresolved"
    assert conflict["source_assertion_ids"] == ["daughter-assertion", "son-assertion"]
    assert "never choose a winner" in captured[0][0]["content"]
    assert {item["source_ref"] for item in result["sections"]} == {
        "care_assertions:daughter-assertion",
        "care_assertions:son-assertion",
        "care_assertions:person-voice-assertion",
    }
    person_voice = next(item for item in result["sections"] if item["source_ref"] == "care_assertions:person-voice-assertion")
    assert person_voice["source_attribution"]["source_attribution"] == "patient_reported"


def test_source_only_handoff_fallback_keeps_unresolved_conflict_and_linked_accounts():
    import app.api.handoff_drafts as handoff_drafts

    records = [{
        "source_table": "contradictions",
        "source_id": "fallback-mobility-conflict",
        "source_type": "care_conflict",
        "epistemic_status": "conflicting",
        "record_status": "not_recorded",
        "event_at": "2025-11-01T09:00:00+00:00",
        "recorded_at": "2025-11-02T09:00:00+00:00",
        "details": {
            "resolution_status": "unresolved",
            "source_assertion_ids": ["fallback-daughter", "fallback-son"],
            "resolution_scope": "mobility support",
            "unresolved_remainder": "The family accounts remain different.",
        },
        "text": "Conflicting care information: the family accounts differ.",
    }, {
        "source_table": "care_assertions",
        "source_id": "fallback-daughter",
        "source_type": "care_assertion",
        "epistemic_status": "caregiver_reported",
        "record_status": "accepted",
        "event_at": "2025-10-31T08:00:00+00:00",
        "recorded_at": "2025-10-31T09:00:00+00:00",
        "text": "Daughter reported that two-person support was needed.",
    }, {
        "source_table": "care_assertions",
        "source_id": "fallback-son",
        "source_type": "care_assertion",
        "epistemic_status": "caregiver_reported",
        "record_status": "accepted",
        "event_at": "2025-10-31T08:00:00+00:00",
        "recorded_at": "2025-10-31T10:00:00+00:00",
        "text": "Son reported that one-person support was used.",
    }]
    for index in range(22):
        records.append({
            "source_table": "care_events",
            "source_id": f"newer-event-{index}",
            "source_type": "care_event",
            "epistemic_status": "caregiver_reported",
            "record_status": "recorded",
            "event_at": f"2026-12-{(index % 28) + 1:02d}T10:00:00+00:00",
            "recorded_at": f"2026-12-{(index % 28) + 1:02d}T10:05:00+00:00",
            "text": f"Newer unrelated observation {index}.",
        })

    result = handoff_drafts._source_only_handoff_fallback(
        records, "qwen_configuration_unavailable"
    )
    refs = {item["source_ref"] for item in result["sections"]}

    assert result["status"] == "source_only_fallback"
    assert result["sources_considered"] == 20
    assert {
        "contradictions:fallback-mobility-conflict",
        "care_assertions:fallback-daughter",
        "care_assertions:fallback-son",
    }.issubset(refs)
    conflict = next(
        item for item in result["sections"]
        if item["source_ref"] == "contradictions:fallback-mobility-conflict"
    )
    assert conflict["section"] == "Conflicting care information"
    assert conflict["conflict_context"]["resolution_status"] == "unresolved"
    assert all(item["summary"] == item["supporting_quote"] for item in result["sections"])


def test_handoff_uses_exact_source_fallback_when_unresolved_conflict_has_more_than_two_accounts(monkeypatch):
    import app.api.handoff_drafts as handoff_drafts

    monkeypatch.setattr(
        handoff_drafts, "get_ollama_config",
        lambda: ("http://ollama", "qwen-test", 30),
    )
    monkeypatch.setattr(
        handoff_drafts, "qwen_chat",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("Qwen must not summarize a truncated conflict")),
    )
    assertion_ids = ["caregiver-a", "caregiver-b", "caregiver-c"]
    records = [{
        "source_table": "contradictions",
        "source_id": "multi-account-conflict",
        "source_type": "care_conflict",
        "epistemic_status": "conflicting",
        "record_status": "not_recorded",
        "event_at": "2026-11-01T09:00:00+00:00",
        "recorded_at": "2026-11-02T09:00:00+00:00",
        "details": {
            "resolution_status": "unresolved",
            "source_assertion_ids": assertion_ids,
            "resolution_scope": "support required during transfers",
            "unresolved_remainder": "Three caregiver accounts have not been reconciled.",
        },
        "text": "Three caregiver accounts differ about transfer support.",
    }]
    for index, assertion_id in enumerate(assertion_ids, start=1):
        records.append({
            "source_table": "care_assertions",
            "source_id": assertion_id,
            "source_type": "care_assertion",
            "epistemic_status": "caregiver_reported",
            "record_status": "accepted",
            "event_at": "2026-10-31T08:00:00+00:00",
            "recorded_at": f"2026-10-31T09:0{index}:00+00:00",
            "text": f"Caregiver {index} reported a different transfer support arrangement.",
        })

    result = handoff_drafts._generate_grounded_handoff(
        records, "family_transition", "family"
    )

    assert result["status"] == "source_only_fallback"
    assert result["generation_contract"] == "exact_source_text_only_no_model_paraphrase"
    assert {item["source_ref"] for item in result["sections"]} == {
        "contradictions:multi-account-conflict",
        "care_assertions:caregiver-a",
        "care_assertions:caregiver-b",
        "care_assertions:caregiver-c",
    }
    assert result["unresolved_conflicts_available"] == 1
    assert result["unresolved_conflicts_omitted"] == 0
    assert "Three caregiver accounts have not been reconciled" in result["sections"][0]["conflict_context"]["unresolved_remainder"]


def test_handoff_source_only_fallback_preserves_event_time_precision_and_recording_time():
    from app.api.handoff_drafts import SOURCES, _source_only_handoff_fallback

    assert "occurred_at_precision" in SOURCES["care_events"]["fields"]
    assert "occurred_at_timezone" in SOURCES["care_events"]["fields"]
    result = _source_only_handoff_fallback([{
        "source_table": "care_events",
        "source_id": "date-only-event",
        "source_type": "care_event",
        "epistemic_status": "caregiver_reported",
        "record_status": "recorded",
        "event_at": "2026-12-01T23:00:00+00:00",
        "recorded_at": "2026-12-04T10:00:00+00:00",
        "details": {
            "occurred_at_precision": "date",
            "occurred_at_timezone": "Africa/Lagos",
        },
        "text": "Caregiver reported the event happened on December 1.",
    }], "qwen_unavailable")
    item = result["sections"][0]
    assert item["event_time_precision"] == "date"
    assert item["event_timezone"] == "Africa/Lagos"
    assert item["event_at"].startswith("2026-12-01")
    assert item["recorded_at"].startswith("2026-12-04")

@pytest.mark.parametrize(
    "source_statuses, expected",
    [
        (
            {"appointments": {"status": "empty"}, "medications": {"status": "unavailable"}},
            "unavailable",
        ),
        (
            {"appointments": {"status": "empty"}, "medications": {"status": "failed"}},
            "unavailable",
        ),
        (
            {"appointments": {"status": "empty"}, "medications": {"status": "empty"}},
            "no_records_returned",
        ),
        (
            {"appointments": {"status": "available"}, "medications": {"status": "failed"}},
            "partial",
        ),
    ],
)
def test_handoff_section_does_not_report_no_records_when_a_required_source_failed(source_statuses, expected):
    from app.api.handoff_drafts import _template_coverage

    sections = _template_coverage("family", source_statuses)
    medication_section = next(item for item in sections if item["key"] == "health_medication")

    assert medication_section["coverage_status"] == expected

def test_snapshot_omitted_sources_are_deduplicated_and_fail_closed_when_truncated():
    from app.api.handoff_drafts import _snapshot_omitted_model_source_refs

    assert _snapshot_omitted_model_source_refs({
        "generation_evidence_scope": {
            "model_sources_omitted_count": 3,
            "model_sources_omitted_refs": [
                "care_events:event-1",
                "care_events:event-2",
                "care_events:event-1",
                "",
                None,
            ]
        }
    }) == ["care_events:event-1", "care_events:event-2"]
    assert _snapshot_omitted_model_source_refs({
        "generation_evidence_scope": {"model_sources_omitted_count": 3}
    }) == ["omitted_source_references_not_fully_listed"]
    assert _snapshot_omitted_model_source_refs({
        "generation_evidence_scope": {"model_sources_omitted_count": 0}
    }) == []
    assert _snapshot_omitted_model_source_refs({}) == []



def test_handoff_preserves_person_voice_attribution_and_communication_support():
    from app.api.handoff_drafts import _handoff_source_attribution, _source_only_handoff_fallback

    direct_expression = {
        "source_type": "care_assertion",
        "source_table": "care_assertions",
        "source_id": "person-voice-handoff-1",
        "epistemic_status": "reported",
        "record_status": "reported",
        "event_at": None,
        "recorded_at": "2026-12-05T10:00:00+00:00",
        "stale_warning": False,
        "details": {
            "source_label": "Person's Voice",
            "assertion_status": "reported",
            "epistemic_state": "reported",
            "source_context": {
                "kind": "persons_voice",
                "category": "communication",
                "source_kind": "direct_expression",
                "contributor_label": "Daughter",
                "communication_method": "supported_communication",
                "support_used": "One question at a time and extra response time.",
            },
        },
        "text": "I need one question at a time and more time to answer.",
    }

    attribution = _handoff_source_attribution(direct_expression)
    assert attribution["source_context_kind"] == "persons_voice"
    assert attribution["person_voice_context"] == {
        "category": "communication",
        "source_kind": "direct_expression",
        "attribution_status": "caregiver_recorded_person_expression",
        "contributor_label": "Daughter",
        "communication_method": "supported_communication",
        "support_used": "One question at a time and extra response time.",
        "currentness": "not_established",
        "wording_status": "not_verified_verbatim",
    }

    fallback = _source_only_handoff_fallback([direct_expression], "qwen_unavailable")
    section = fallback["sections"][0]
    assert section["section"] == "Person's perspective and wishes"
    assert section["source_attribution"]["person_voice_context"]["currentness"] == "not_established"
    assert section["source_attribution"]["person_voice_context"]["wording_status"] == "not_verified_verbatim"


def test_handoff_does_not_label_caregiver_interpretation_as_person_voice():
    from app.api.handoff_drafts import _handoff_source_attribution, _source_only_handoff_fallback

    interpretation = {
        "source_type": "care_assertion",
        "source_table": "care_assertions",
        "source_id": "person-voice-handoff-interpretation",
        "epistemic_status": "uncertain",
        "record_status": "reported",
        "event_at": None,
        "recorded_at": "2026-12-05T10:00:00+00:00",
        "stale_warning": False,
        "details": {
            "source_label": "Person's Voice",
            "assertion_status": "reported",
            "epistemic_state": "uncertain",
            "source_context": {
                "kind": "persons_voice",
                "category": "expressed_wishes",
                "source_kind": "caregiver_interpretation",
                "contributor_label": "Daughter",
            },
        },
        "text": "May prefer to remain at home.",
    }

    attribution = _handoff_source_attribution(interpretation)
    assert attribution["person_voice_context"]["attribution_status"] == "caregiver_interpretation_not_person_expression"
    fallback = _source_only_handoff_fallback([interpretation], "qwen_unavailable")
    assert fallback["sections"][0]["section"] == "Conflicting or uncertain information"



def test_handoff_source_only_fallback_reserves_space_for_person_expression():
    from datetime import datetime, timedelta, timezone
    from app.api.handoff_drafts import _source_only_handoff_fallback

    now = datetime.now(timezone.utc)
    records = []
    for index in range(24):
        records.append({
            "source_type": "care_assertion",
            "source_table": "care_assertions",
            "source_id": f"recent-assertion-{index}",
            "epistemic_status": "reported",
            "record_status": "reported",
            "event_at": None,
            "recorded_at": (now - timedelta(minutes=index)).isoformat(),
            "stale_warning": False,
            "details": {
                "source_label": "Caregiver report",
                "source_context": {"kind": "caregiver_report"},
            },
            "text": f"Recent caregiver observation {index}.",
        })
    records.append({
        "source_type": "care_assertion",
        "source_table": "care_assertions",
        "source_id": "older-person-expression",
        "epistemic_status": "reported",
        "record_status": "reported",
        "event_at": None,
        "recorded_at": (now - timedelta(days=180)).isoformat(),
        "stale_warning": False,
        "details": {
            "source_label": "Person's Voice",
            "source_context": {
                "kind": "persons_voice",
                "category": "personal_priorities",
                "source_kind": "direct_expression",
                "contributor_label": "Son",
            },
        },
        "text": "Spending time with family matters most to me.",
    })

    fallback = _source_only_handoff_fallback(records, "qwen_unavailable")
    refs = {item["source_ref"] for item in fallback["sections"]}
    assert "care_assertions:older-person-expression" in refs
    person_section = next(
        item for item in fallback["sections"]
        if item["source_ref"] == "care_assertions:older-person-expression"
    )
    assert person_section["section"] == "Person's perspective and wishes"
    assert person_section["source_attribution"]["person_voice_context"]["currentness"] == "not_established"



def test_handoff_person_voice_context_sanitizer_preserves_only_explicit_attribution_fields():
    from app.api.handoff_drafts import _safe_person_voice_source_context

    context = _safe_person_voice_source_context({
        "kind": "persons_voice",
        "category": "communication",
        "source_kind": "direct_expression",
        "contributor_label": "Daughter",
        "communication_method": "supported_communication",
        "support_used": "One question at a time.",
        "record_kind": "care_decision_participation",
        "decision_under_consideration": "Whether to change the morning routine",
        "decision_context": "The person was offered two options.",
        "participation": "shared_preference",
        "person_expression": "I prefer the current routine.",
        "support_provided": "Picture choices.",
        "outcome": "deferred",
        "relationship_to_wishes": "not_assessed",
        "rationale": "The family will revisit the question.",
        "unresolved_questions": "Whether the preference is consistent.",
        "assent_inferred": False,
        "decision_record_version": "person-voice-decision.v1",
        "supersedes_assertion_id": "internal-id",
        "unrelated_private_field": "must not be copied",
    })
    assert context == {
        "kind": "persons_voice",
        "category": "communication",
        "source_kind": "direct_expression",
        "contributor_label": "Daughter",
        "communication_method": "supported_communication",
        "support_used": "One question at a time.",
        "record_kind": "care_decision_participation",
        "decision_under_consideration": "Whether to change the morning routine",
        "decision_context": "The person was offered two options.",
        "participation": "shared_preference",
        "person_expression": "I prefer the current routine.",
        "support_provided": "Picture choices.",
        "outcome": "deferred",
        "relationship_to_wishes": "not_assessed",
        "rationale": "The family will revisit the question.",
        "unresolved_questions": "Whether the preference is consistent.",
        "assent_inferred": False,
        "decision_record_version": "person-voice-decision.v1",
    }
    assert "supersedes_assertion_id" not in context
    assert "unrelated_private_field" not in context



def test_handoff_attribution_carries_decision_participation_but_never_promotes_it_to_consent():
    from app.api.handoff_drafts import _handoff_source_attribution

    attributed = _handoff_source_attribution({
        "source_type": "care_assertion",
        "details": {
            "source_label": "Person's Voice — decision participation",
            "epistemic_state": "reported",
            "assertion_status": "reported",
            "source_context": {
                "kind": "persons_voice",
                "category": "decision_participation",
                "record_kind": "care_decision_participation",
                "source_kind": "direct_expression",
                "decision_under_consideration": "Whether to change the morning routine",
                "participation": "shared_preference",
                "person_expression": "I prefer the current routine.",
                "outcome": "deferred",
                "relationship_to_wishes": "not_assessed",
                "unresolved_questions": "Whether the preference is consistent.",
                "assent_inferred": False,
            },
        },
    })
    assert attributed is not None
    context = attributed["person_voice_context"]
    assert context["record_kind"] == "care_decision_participation"
    assert context["decision_under_consideration"] == "Whether to change the morning routine"
    assert context["participation"] == "shared_preference"
    assert context["person_expression"] == "I prefer the current routine."
    assert context["outcome"] == "deferred"
    assert context["relationship_to_wishes"] == "not_assessed"
    assert context["assent_inferred"] is False
    assert context["currentness"] == "not_established"


def test_handoff_attribution_does_not_represent_observation_as_person_expression():
    from app.api.handoff_drafts import _handoff_source_attribution

    attributed = _handoff_source_attribution({
        "source_type": "care_assertion",
        "details": {
            "source_context": {
                "kind": "persons_voice",
                "category": "decision_participation",
                "record_kind": "care_decision_participation",
                "source_kind": "caregiver_observation",
                "decision_under_consideration": "Whether to change the morning routine",
                "participation": "unable_to_determine",
                "person_expression": "This must not be promoted.",
                "outcome": "deferred",
            },
        },
    })
    assert attributed is not None
    context = attributed["person_voice_context"]
    assert context["person_expression"] is None
    assert context["source_kind"] == "caregiver_observation"
    assert context["attribution_status"] == "caregiver_observation_not_person_expression"



def test_handoff_attribution_keeps_professional_documentation_distinct_from_person_expression():
    from app.api.handoff_drafts import _handoff_source_attribution

    attributed = _handoff_source_attribution({
        "source_type": "care_assertion",
        "details": {
            "source_context": {
                "kind": "persons_voice",
                "category": "decision_participation",
                "record_kind": "care_decision_participation",
                "source_kind": "professional_documented_assessment",
                "contributor_label": "Occupational therapist report",
                "participation": "unable_to_determine",
                "outcome": "not_recorded",
            },
        },
    })
    assert attributed is not None
    context = attributed["person_voice_context"]
    assert context["source_kind"] == "professional_documented_assessment"
    assert context["attribution_status"] == "caregiver_report_of_professional_documentation"
    assert context["person_expression"] is None



def test_handoff_retrieves_open_responsibility_context_and_expected_outcomes(client, monkeypatch):
    test_client, session = client
    db = TestSessionLocal()
    try:
        loop = OpenLoopRecord(
            person_id=session["person"]["id"],
            caregiver_id=session["caregiver"]["id"],
            loop_type="follow_up",
            title="Confirm the specialist follow-up",
            description="A specialist follow-up was recommended; booking is not confirmed.",
            source_fingerprint="a" * 64,
            status="open",
            source_type="appointment_workspace_follow_up",
            source_id="workspace-123:follow-up-1",
        )
        db.add(loop)
        db.flush()
        plan = OpenLoopIntelligence(
            person_id=session["person"]["id"],
            loop_id=loop.id,
            caregiver_id=session["caregiver"]["id"],
            task_statement="Confirm whether the specialist follow-up was booked.",
            context_note="The recommendation is recorded. Booking remains unknown.",
            context_refs=[],
            expectations=[{
                "id": "booking-confirmed",
                "outcome": "The follow-up is booked and its details are recorded.",
                "acceptance_criteria": ["A date and provider are recorded."],
                "status": "pending",
                "evidence_ids": [],
                "rationale": None,
            }],
            revision=1,
        )
        db.add(plan)
        db.commit()
    finally:
        db.close()

    captured = {}
    def source_only(records, purpose, audience, audit_context=None):
        captured["records"] = records
        return handoff_drafts._source_only_handoff_fallback(records, "task_context_contract_test")

    monkeypatch.setattr(handoff_drafts, "_generate_grounded_handoff", source_only)
    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={"purpose": "family_transition", "audience": "family", "window_days": 30},
    )
    assert response.status_code == 200, response.text
    by_table = {}
    for record in captured["records"]:
        by_table.setdefault(record["source_table"], []).append(record)
    assert "open_loop_records" in by_table
    assert "open_loop_intelligence" in by_table
    contract = next(item for item in by_table["open_loop_intelligence"] if item["source_id"] == plan.id)
    assert contract["text"] == "Confirm whether the specialist follow-up was booked."
    assert contract["details"]["expectations"][0]["outcome"] == "The follow-up is booked and its details are recorded."


def test_deterministic_handoff_supports_365_day_rolling_period(client):
    test_client, session = client
    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={"purpose": "family_transition", "audience": "family", "window_days": 365},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["window"]["days"] == 365
    assert body["generation"]["provider"] == "solenos"
    assert body["generation"]["model"] is None
    assert body["generation"]["window"]["standard_period"] is True
    assert body["generation"]["authority"] == "deterministic_solenos_universal_care_handoff_engine"


def test_deterministic_handoff_fixed_window_uses_its_actual_boundaries(client):
    test_client, session = client
    end = datetime.now(timezone.utc) - timedelta(minutes=1)
    start = end - timedelta(days=119)
    response = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        json={
            "purpose": "period_summary",
            "audience": "professional",
            "window_mode": "fixed",
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["window"]["mode"] == "fixed"
    assert body["window"]["days"] == 119
    assert body["generation"]["window"]["from"] == start.isoformat()
    assert body["generation"]["window"]["to"] == end.isoformat()
    assert body["generation"]["audience_protocol"] == "professional_care_handoff_v1"


def test_fixed_handoff_window_rejects_missing_or_naive_boundaries(client):
    test_client, session = client
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    missing = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=headers,
        json={"window_mode": "fixed"},
    )
    assert missing.status_code == 422
    naive = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=headers,
        json={
            "window_mode": "fixed",
            "window_start": "2026-01-01T00:00:00",
            "window_end": "2026-02-01T00:00:00",
        },
    )
    assert naive.status_code == 422


def test_rolling_request_retry_remains_idempotent(client):
    test_client, session = client
    headers = {
        "Authorization": f"Bearer {session['access_token']}",
        "X-Request-ID": "rolling-handoff-idempotency-test",
    }
    payload = {"purpose": "family_transition", "audience": "family", "window_days": 30}
    first = test_client.post("/api/v1/handoff-drafts/prepare", headers=headers, json=payload)
    second = test_client.post("/api/v1/handoff-drafts/prepare", headers=headers, json=payload)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json()["draft_id"] == second.json()["draft_id"]


def test_fixed_window_boundaries_are_part_of_idempotency_key(client):
    test_client, session = client
    headers = {
        "Authorization": f"Bearer {session['access_token']}",
        "X-Request-ID": "fixed-handoff-idempotency-test",
    }
    end = datetime.now(timezone.utc) - timedelta(minutes=2)
    start = end - timedelta(days=30)
    first = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=headers,
        json={"window_mode":"fixed","window_start":start.isoformat(),"window_end":end.isoformat()},
    )
    changed = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=headers,
        json={"window_mode":"fixed","window_start":(start-timedelta(days=1)).isoformat(),"window_end":end.isoformat()},
    )
    assert first.status_code == 200, first.text
    assert changed.status_code == 409, changed.text


def test_new_draft_reports_comparison_with_prior_same_scope_handoff(client):
    test_client, session = client
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    first = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={**headers, "X-Request-ID":"prior-handoff-first"},
        json={"purpose":"family_transition","audience":"family","window_days":7},
    )
    second = test_client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={**headers, "X-Request-ID":"prior-handoff-second"},
        json={"purpose":"family_transition","audience":"family","window_days":30},
    )
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    comparison = second.json()["generation"]["previous_handoff_comparison"]
    assert comparison["status"] == "compared"
    assert comparison["previous_draft_id"] == first.json()["draft_id"]
    assert "not a rate, trend" in comparison["interpretation_limit"]
