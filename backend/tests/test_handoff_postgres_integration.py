"""PostgreSQL-only handoff persistence, approval, sharing, and revocation integration.

The Qwen generator is isolated here; this test proves PostgreSQL persistence and
existing sharing infrastructure, not live model inference. Live Qwen is a separate
image-backed CI gate.
"""
import hashlib
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.core.database import SessionLocal
from app.main import app

from app.models.privacy_delivery import HandoffAcknowledgement
from app.models.caregiver_access import CaregiverAccessGrant

pytestmark = pytest.mark.skipif(
    SessionLocal.kw["bind"].dialect.name != "postgresql",
    reason="Requires the PostgreSQL migration integration job",
)


def _create_session(client, caregiver_name):
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "PostgreSQL handoff test person", "caregiver_name": caregiver_name},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _add_linked_recipient(client, owner):
    suffix = uuid.uuid4().hex[:12]
    email = f"handoff-recipient-{suffix}@example.test"
    headers = {"Authorization": f"Bearer {owner['access_token']}"}
    invitation = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=headers,
        json={"email": email, "expires_in_days": 7},
    )
    assert invitation.status_code == 201, invitation.text
    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invitation.json()["invitation_token"],
            "email": email,
            "password": f"handoff-recipient-{suffix}-password",
            "name": "PostgreSQL receiving caregiver",
        },
    )
    assert accepted.status_code == 201, accepted.text
    return accepted.json()["caregiver_id"], accepted.json()["access_token"]

def _accept_consent(client, person_id, caregiver_id, access_token):
    response = client.post(
        "/api/v1/consent",
        headers={"Authorization": f"Bearer {access_token}"},
        json={
            "person_id": person_id,
            "caregiver_id": caregiver_id,
            "medical_disclaimer_acknowledged": True,
            "privacy_model_acknowledged": True,
            "multi_caregiver_acknowledged": True,
            "no_advertising_acknowledged": True,
            "data_improvement_consent": False,
            "accepted_terms_version": "2026-10",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["verified"] is True


def test_postgres_handoff_sources_persist_approve_share_acknowledge_and_revoke(monkeypatch, create_cuaf_authorized_assertion):
    from app.models.care_continuity import CareAssertion
    import app.api.handoff_drafts as handoff_drafts
    from app.models.care import CareEvent, Evidence
    from app.models.capture_analysis import CaptureAnalysis
    from app.models.collaboration import EvidenceUpload
    from app.models.privacy_delivery import (
        AuditLogEvent,
        HandoffDraft,
        HandoffDraftRevision,
        HandoffRecord,
    )
    from app.models.notifications import CareNotification
    from app.models.uncertainty import OpenQuestion

    client = TestClient(app)
    owner = _create_session(client, "PostgreSQL initiating caregiver")
    recipient_id, recipient_token = _add_linked_recipient(client, owner)
    owner_headers = {"Authorization": f"Bearer {owner['access_token']}"}
    recipient_headers = {"Authorization": f"Bearer {recipient_token}"}
    expiry = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    consent_gate_payload = {
        "person_id": owner["person"]["id"],
        "recipient_caregiver_ids": [recipient_id],
        "scope": ["lcr_summary"],
        "expires_at": expiry,
    }
    sender_without_consent = client.post("/api/v1/handoffs", headers=owner_headers, json=consent_gate_payload)
    assert sender_without_consent.status_code == 403, sender_without_consent.text

    _accept_consent(client, owner["person"]["id"], owner["caregiver"]["id"], owner["access_token"])
    recipient_without_consent = client.post("/api/v1/handoffs", headers=owner_headers, json=consent_gate_payload)
    assert recipient_without_consent.status_code == 403, recipient_without_consent.text
    inbox_without_consent = client.get("/api/v1/handoffs/inbox", headers=recipient_headers)
    assert inbox_without_consent.status_code == 403, inbox_without_consent.text

    _accept_consent(client, owner["person"]["id"], recipient_id, recipient_token)

    observation = "Caregiver reports that lunch was only partly eaten."
    daily_evidence_id = str(uuid.uuid4())
    document_id = str(uuid.uuid4())
    shared_document_id = str(uuid.uuid4())
    event_id = str(uuid.uuid4())
    analysis_id = str(uuid.uuid4())
    shared_analysis_id = str(uuid.uuid4())
    open_question_evidence_id = str(uuid.uuid4())
    open_question_id = str(uuid.uuid4())
    original_document = b"Clinic letter: follow-up appointment date is 12 December."
    shared_original_document = b"Older family caregiver document: current mobility support instructions."
    document_sha = hashlib.sha256(original_document).hexdigest()
    shared_document_sha = hashlib.sha256(shared_original_document).hexdigest()
    db = SessionLocal()
    try:
        db.add_all([
            Evidence(
                id=daily_evidence_id,
                person_id=owner["person"]["id"],
                type="caregiver_observation",
                source_text=observation,
                uploaded_by_caregiver_id=owner["caregiver"]["id"],
                reported_by_caregiver_id=owner["caregiver"]["id"],
                reported_by_label="Family caregiver",
            ),
            Evidence(
                id=document_id,
                person_id=owner["person"]["id"],
                type="document",
                source_text="Uploaded document record; extracted content is stored separately.",
                uploaded_by_caregiver_id=owner["caregiver"]["id"],
                original_source_reference="clinic/letter-12",
            ),
            Evidence(
                id=shared_document_id,
                person_id=owner["person"]["id"],
                type="document",
                source_text="Older family caregiver document; extraction stored separately.",
                uploaded_by_caregiver_id=recipient_id,
                original_source_reference="family/mobility-support",
                uploaded_at=datetime.now(timezone.utc) - timedelta(days=45),
            ),
            Evidence(
                id=open_question_evidence_id,
                person_id=owner["person"]["id"],
                type="caregiver_observation",
                evidence_kind="caregiver_report",
                epistemic_status="caregiver_reported",
                source_text="The caregiver reported that the current transfer support level was not recorded and needs confirmation before the next handoff.",
                source_type="caregiver_report",
                uploaded_by_caregiver_id=owner["caregiver"]["id"],
                reported_by_caregiver_id=owner["caregiver"]["id"],
                reported_by_label="Family caregiver",
            ),
            CareEvent(
                id=event_id,
                person_id=owner["person"]["id"],
                event_type="structured_daily_capture",
                status="recorded",
                occurred_at=datetime.now(timezone.utc) - timedelta(hours=2),
                occurred_at_timezone="Africa/Lagos",
                title="Lunch observation",
                description=observation,
                evidence_ids=[daily_evidence_id],
                created_by_caregiver_id=owner["caregiver"]["id"],
            ),
        ])
        person_voice = create_cuaf_authorized_assertion(
            db,
            person_id=owner["person"]["id"],
            caregiver_id=owner["caregiver"]["id"],
            field="persons_voice.personal_priorities",
            assertion_kind="current_state",
            asserted_value="I want to keep choosing which music I listen to.",
            source_label="Person's Voice",
            source_text="I want to keep choosing which music I listen to.",
            source_context={
                "kind": "persons_voice",
                "category": "personal_priorities",
                "source_kind": "direct_expression",
                "contributor_label": "Daughter",
                "communication_method": "supported_communication",
                "support_used": "One question at a time and extra response time.",
                "correction_reason": "This private correction note must not enter handoff context.",
            },
            recorded_at=datetime.now(timezone.utc) - timedelta(days=180),
        )
        person_voice_id = str(person_voice.id)
        db.flush()
        db.add(OpenQuestion(
            id=open_question_id,
            person_id=owner["person"]["id"],
            question="What transfer support is required for the next handoff? The current transfer support level is not recorded.",
            subject_type="person",
            subject_id=owner["person"]["id"],
            status="open",
            necessity="necessary",
            necessity_rationale="The receiving caregiver needs the current support level to safely plan transfers.",
            evidence_ids=[open_question_evidence_id],
            context=[{
                "source_kind": "caregiver_report",
                "source_id": open_question_evidence_id,
                "source_record_refs": [{"record_type": "evidence", "record_id": open_question_evidence_id}],
                "necessity_assessment": {
                    "necessity_rationale": "The receiving caregiver needs the current support level to safely plan transfers.",
                    "decision_dependency": "The receiving caregiver cannot prepare the transfer plan without the current support level.",
                    "evidence_ids": [open_question_evidence_id],
                },
            }],
        ))
        db.add_all([
            EvidenceUpload(
                evidence_id=document_id,
                filename="clinic-letter.txt",
                mime_type="text/plain",
                content=original_document,
                size_bytes=len(original_document),
                sha256=document_sha,
            ),
            EvidenceUpload(
                evidence_id=shared_document_id,
                filename="mobility-support.txt",
                mime_type="text/plain",
                content=shared_original_document,
                size_bytes=len(shared_original_document),
                sha256=shared_document_sha,
                created_at=datetime.now(timezone.utc) - timedelta(days=45),
            ),
            CaptureAnalysis(
                id=analysis_id,
                person_id=owner["person"]["id"],
                caregiver_id=owner["caregiver"]["id"],
                source_evidence_id=document_id,
                source_text=original_document.decode("utf-8"),
                extraction_status="available",
                candidates={
                    "kind": "document_extraction_v1",
                    "binary_sha256": document_sha,
                    "source_text_sha256": document_sha,
                    "extraction_method": "server_utf8_text",
                },
                review_history=[],
            ),
            CaptureAnalysis(
                id=shared_analysis_id,
                person_id=owner["person"]["id"],
                caregiver_id=recipient_id,
                source_evidence_id=shared_document_id,
                source_text=shared_original_document.decode("utf-8"),
                extraction_status="available",
                candidates={
                    "kind": "document_extraction_v1",
                    "binary_sha256": shared_document_sha,
                    "source_text_sha256": shared_document_sha,
                    "extraction_method": "server_utf8_text",
                },
                review_history=[],
                created_at=datetime.now(timezone.utc) - timedelta(days=45),
            ),
        ])
        db.commit()
    finally:
        db.close()

    def grounded_qwen(records, purpose, audience, audit_context=None):
        daily = next((row for row in records if row["source_type"] == "daily_care_observation"), None)
        document = next((row for row in records if row["source_type"] == "document_extracted_text"), None)
        open_question = next((row for row in records if row["source_type"] == "open_question"), None)
        person_voice = next((
            row for row in records
            if (handoff_drafts._handoff_source_attribution(row) or {}).get("person_voice_context", {}).get("source_kind") == "direct_expression"
        ), None)
        if daily is None or document is None or open_question is None or person_voice is None:
            return {"status": "not_generated_no_fixture_sources", "provider": "ollama", "model": "qwen-postgres-integration-fixture", "sections": []}
        sections = [
            {
                "section": "Daily Care information",
                "source_ref": f"{daily['source_table']}:{daily['source_id']}",
                "summary": "A caregiver observation was recorded in Daily Care.",
                "supporting_quote": daily["text"][: min(120, len(daily["text"]))],
                "text": daily["text"],
                "epistemic_status": daily["epistemic_status"],
                "record_status": daily["record_status"],
                "event_at": daily["event_at"],
                "recorded_at": daily["recorded_at"],
                "stale_warning": daily["stale_warning"],
            },
            {
                "section": "Document-derived information",
                "source_ref": f"{document['source_table']}:{document['source_id']}",
                "summary": "The uploaded document contains care information.",
                "supporting_quote": document["text"][: min(120, len(document["text"]))],
                "text": document["text"],
                "epistemic_status": document["epistemic_status"],
                "record_status": document["record_status"],
                "event_at": document["event_at"],
                "recorded_at": document["recorded_at"],
                "stale_warning": document["stale_warning"],
            },
            {
                "section": "Current concerns and unresolved questions",
                "source_ref": f"{open_question['source_table']}:{open_question['source_id']}",
                "summary": "The transfer support level remains unresolved and needs caregiver confirmation.",
                "supporting_quote": open_question["text"][: min(120, len(open_question["text"]))],
                "text": open_question["text"],
                "epistemic_status": open_question.get("epistemic_status"),
                "record_status": open_question.get("record_status"),
                "event_at": open_question.get("event_at"),
                "recorded_at": open_question.get("recorded_at"),
                "stale_warning": open_question.get("stale_warning"),
            },
            {
                "section": "Person's perspective and wishes",
                "source_ref": f"{person_voice['source_table']}:{person_voice['source_id']}",
                "summary": "A caregiver-recorded report preserves the person's expressed preference about choosing music.",
                "supporting_quote": person_voice["text"],
                "text": person_voice["text"],
                "epistemic_status": person_voice["epistemic_status"],
                "record_status": person_voice["record_status"],
                "event_at": person_voice["event_at"],
                "recorded_at": person_voice["recorded_at"],
                "stale_warning": person_voice["stale_warning"],
                "source_attribution": handoff_drafts._handoff_source_attribution(person_voice),
            },
        ]
        return {
            "status": "generated",
            "provider": "ollama",
            "model": "qwen-postgres-integration-fixture",
            "sections": sections,
        }

    monkeypatch.setattr(handoff_drafts, "_generate_grounded_handoff", grounded_qwen)
    prepare_headers = {**owner_headers, "X-Request-ID": "postgres-handoff-prepare-001"}
    prepared = client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=prepare_headers,
        json={"purpose": "family_transition", "audience": "family", "window_days": 30},
    )
    assert prepared.status_code == 200, prepared.text
    draft_id = prepared.json()["draft_id"]
    assert prepared.json()["draft_persisted"] is True
    assert prepared.json()["read_only"] is True
    assert prepared.json()["updates_lcr"] is False
    outsider = _create_session(client, "Unrelated caregiver")
    outsider_headers = {"Authorization": f"Bearer {outsider['access_token']}"}
    assert client.get(f"/api/v1/handoff-drafts/{draft_id}", headers=outsider_headers).status_code == 404
    assert client.put(f"/api/v1/handoff-drafts/{draft_id}", headers=outsider_headers, json={"content": {}}).status_code == 404
    assert client.post(f"/api/v1/handoff-drafts/{draft_id}/approve", headers=outsider_headers, json={"recipient_caregiver_ids": [owner["caregiver"]["id"]], "scope": ["lcr_summary"], "expires_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()}).status_code == 404
    assert prepared.json()["generation_status"] == "generated"
    assert prepared.json()["source_statuses"]["daily_care"]["status"] == "available"
    assert prepared.json()["source_statuses"]["documents"]["status"] == "available"
    assert prepared.json()["source_statuses"]["care_assertions"]["person_voice_status"] == "available"
    assert prepared.json()["source_statuses"]["care_assertions"]["person_voice_returned_count"] >= 1
    assert prepared.json()["source_references"]
    assert any(row["source_id"] == event_id for row in prepared.json()["source_references"])
    assert any(row["source_id"] == analysis_id for row in prepared.json()["source_references"])
    assert any(row["source_id"] == shared_analysis_id for row in prepared.json()["source_references"])
    assert any(row["source_id"] == shared_document_id for row in prepared.json()["source_references"])
    person_voice_reference = next(
        row for row in prepared.json()["source_references"]
        if row["source_table"] == "care_assertions" and row["source_id"] == person_voice_id
    )
    assert person_voice_reference["source_attribution"]["person_voice_context"]["source_kind"] == "direct_expression"
    assert person_voice_reference["source_attribution"]["person_voice_context"]["communication_method"] == "supported_communication"
    assert person_voice_reference["source_attribution"]["person_voice_context"]["support_used"] == "One question at a time and extra response time."
    assert "correction_reason" not in person_voice_reference["source_attribution"]["person_voice_context"]
    assert "correction_reason" not in person_voice_reference["details"]["source_context"]
    person_voice_section = next(
        section for section in prepared.json()["generation"]["sections"]
        if section.get("source_ref") == f"care_assertions:{person_voice_id}"
    )
    assert person_voice_section["source_attribution"]["person_voice_context"]["currentness"] == "not_established"
    assert any(
        row["source_table"] == "open_questions" and row["source_id"] == open_question_id
        for row in prepared.json()["source_references"]
    )
    assert any(
        section.get("source_ref") == f"open_questions:{open_question_id}"
        for section in prepared.json()["generation"]["sections"]
    )

    # The reporting window changes period events, not older same-person context.
    for window_days in (7, 14, 30):
        period_result = client.post(
            "/api/v1/handoff-drafts/prepare",
            headers=owner_headers,
            json={"purpose": "family_transition", "audience": "family", "window_days": window_days},
        )
        assert period_result.status_code == 200, period_result.text
        period_refs = period_result.json()["source_references"]
        assert any(row["source_id"] == shared_document_id for row in period_refs)
        assert any(row["source_id"] == event_id for row in period_refs)
        assert any(row["source_id"] == person_voice_id for row in period_refs)

    # An unrelated care recipient cannot retrieve the original person's documents.
    unrelated_handoff = client.post(
        "/api/v1/handoff-drafts/prepare",
        headers=outsider_headers,
        json={"purpose": "family_transition", "audience": "family", "window_days": 30},
    )
    assert unrelated_handoff.status_code == 200, unrelated_handoff.text
    assert unrelated_handoff.json()["source_statuses"]["documents"]["status"] == "empty"
    assert all(
        row["source_id"] != shared_document_id
        for row in unrelated_handoff.json()["source_references"]
    )

    # The persisted identity and revision survive a new database session.
    db = SessionLocal()
    try:
        draft = db.query(HandoffDraft).filter_by(id=draft_id).one()
        assert draft.person_id == owner["person"]["id"]
        assert draft.caregiver_id == owner["caregiver"]["id"]
        assert draft.generation_metadata["provider"] == "ollama"
        assert draft.generation_metadata["model"] == "qwen-postgres-integration-fixture"
        assert db.query(HandoffDraftRevision).filter_by(draft_id=draft_id).count() == 1
        prepare_audit = db.query(AuditLogEvent).filter_by(
            action="handoff_draft.prepare", target_id=draft_id,
        ).one()
        assert prepare_audit.person_id == owner["person"]["id"]
    finally:
        db.close()

    retrieved = client.get(f"/api/v1/handoff-drafts/{draft_id}", headers=owner_headers)
    assert retrieved.status_code == 200, retrieved.text
    assert retrieved.json()["source_freshness"]["status"] == "current"
    edited_content = {
        "template_sections": retrieved.json()["template_sections"],
        "sections": retrieved.json()["sections"],
        "generation": retrieved.json()["generation"],
        "caregiver_notes": ["The family will confirm the next appointment date."],
    }
    saved = client.put(
        f"/api/v1/handoff-drafts/{draft_id}",
        headers=owner_headers,
        json={"content": edited_content},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["revision_number"] == 2
    history = client.get(f"/api/v1/handoff-drafts/{draft_id}", headers=owner_headers).json()["revision_history"]
    assert len(history) == 2
    assert history[0]["content"]["generation"]["sections"]
    assert history[0]["content"].get("caregiver_notes") == []
    assert history[1]["content"]["caregiver_notes"][0]["text"] == "The family will confirm the next appointment date."

    expiry = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    approval = client.post(
        f"/api/v1/handoff-drafts/{draft_id}/approve",
        headers=owner_headers,
        json={
            "recipient_caregiver_ids": [recipient_id],
            "scope": ["lcr_summary", "documents"],
            "expires_at": expiry,
            "reviewed_source_refs": [item["source_ref"] for item in retrieved.json()["generation"]["sections"]],
            "semantic_review_acknowledged": True,
            "incomplete_sources_acknowledged": True,
        },
    )
    assert approval.status_code == 200, approval.text
    assert approval.json()["review_status"] == "approved_for_sharing"
    approval_retry = client.post(
        f"/api/v1/handoff-drafts/{draft_id}/approve",
        headers=owner_headers,
        json={
            "recipient_caregiver_ids": [recipient_id],
            "scope": ["lcr_summary", "documents"],
            "expires_at": expiry,
            "reviewed_source_refs": [item["source_ref"] for item in retrieved.json()["generation"]["sections"]],
            "semantic_review_acknowledged": True,
            "incomplete_sources_acknowledged": True,
        },
    )
    assert approval_retry.status_code == 200, approval_retry.text
    assert approval_retry.json()["review_status"] == "approved_for_sharing"

    shared = client.post(
        "/api/v1/handoffs",
        headers={**owner_headers, "X-Request-ID": "postgres-handoff-share-001"},
        json={
            "person_id": owner["person"]["id"],
            "draft_id": draft_id,
            "recipient_caregiver_ids": [recipient_id],
            "scope": ["lcr_summary", "documents"],
            "expires_at": expiry,
        },
    )
    assert shared.status_code == 201, shared.text
    handoff_id = shared.json()["id"]
    shared_retry = client.post(
        "/api/v1/handoffs",
        headers={**owner_headers, "X-Request-ID": "postgres-handoff-share-001"},
        json={
            "person_id": owner["person"]["id"],
            "draft_id": draft_id,
            "recipient_caregiver_ids": [recipient_id],
            "scope": ["lcr_summary", "documents"],
            "expires_at": expiry,
        },
    )
    assert shared_retry.status_code in {200, 201}, shared_retry.text
    assert shared_retry.json()["id"] == handoff_id
    db = SessionLocal()
    try:
        handoff = db.query(HandoffRecord).filter_by(id=handoff_id).one()
        draft = db.query(HandoffDraft).filter_by(id=draft_id).one()
        assert handoff.summary_snapshot["draft_id"] == draft_id
        assert handoff.summary_snapshot["draft_revision"] == 2
        assert handoff.summary_snapshot["review_attestation"] == "server_verified_persisted_draft_approval"
        assert handoff.handoff_status == "pending"
        assert handoff.record_metadata["delivery_status"] == "in_app_notification_enqueued"
        assert draft.review_status == "shared"
        notification = db.query(CareNotification).filter_by(
            person_id=owner["person"]["id"],
            caregiver_id=recipient_id,
            source_event_id=handoff_id,
            category="handoff",
        ).one()
        assert notification.title == "New care handoff"
        assert observation not in notification.body
    finally:
        db.close()

    assert client.get(f"/api/v1/handoffs/{handoff_id}/summary", headers=outsider_headers).status_code == 404
    recipient_summary = client.get(f"/api/v1/handoffs/{handoff_id}/summary", headers=recipient_headers)
    assert recipient_summary.status_code == 200, recipient_summary.text
    assert observation in recipient_summary.json()["summary"]["sections"]["lcr_summary"]
    assert "not independently verified" in recipient_summary.json()["summary"]["sections"]["lcr_summary"].lower()
    shared_snapshot = recipient_summary.json()["summary"]
    assert shared_snapshot["source_coverage"]["daily_care"]["status"] == "available"
    assert shared_snapshot["source_coverage"]["documents"]["status"] == "available"
    assert shared_snapshot["source_coverage"]["allergies"]["status"] == "unavailable"
    assert shared_snapshot["retrieval_complete"] is False
    assert shared_snapshot["incomplete_sources_acknowledged"] is True
    assert any(item["source"] == "allergies" and item["status"] == "unavailable" for item in shared_snapshot["limitations"])
    assert shared_snapshot["partial_sources"] == []
    assert len(shared_snapshot["source_references"]) == 2

    db = SessionLocal()
    try:
        assertions_before_ack = db.query(CareAssertion).filter_by(person_id=owner["person"]["id"]).count()
    finally:
        db.close()

    # A recipient can accept a handoff using the handoff-specific grant;
    # documents-only membership must not imply or require full LCR access.
    db = SessionLocal()
    try:
        recipient_grant = db.query(CaregiverAccessGrant).filter_by(
            person_id=owner["person"]["id"], caregiver_id=recipient_id,
        ).one()
        recipient_grant.permissions = []
        recipient_grant.can_manage_members = False
        recipient_grant.access_scope = "documents_only"
        db.commit()
    finally:
        db.close()

    accepted = client.post(f"/api/v1/handoffs/{handoff_id}/accept", headers=recipient_headers)
    assert accepted.status_code == 200, accepted.text
    recipient_summary_after_restricted_membership = client.get(
        f"/api/v1/handoffs/{handoff_id}/summary", headers=recipient_headers,
    )
    sender_queue_after_acceptance = client.get("/api/v1/open-loops/attention-queue", headers=owner_headers)
    assert sender_queue_after_acceptance.status_code == 200, sender_queue_after_acceptance.text
    accepted_handoff_queue_item = next(
        item for item in sender_queue_after_acceptance.json()["items"]
        if item["source"] == "care_handoff" and item["source_id"] == handoff_id
    )
    assert accepted_handoff_queue_item["attention_state"] == "waiting_for_another_person"
    assert accepted_handoff_queue_item["recipient_access_active"] is True
    assert "acknowledged receipt" in accepted_handoff_queue_item["why"].lower()

    assert recipient_summary_after_restricted_membership.status_code == 200, recipient_summary_after_restricted_membership.text


    # Receipt acknowledgement remains available through the handoff-specific grant,
    # without granting the recipient general LCR access or sender management authority.
    recipient_inbox = client.get("/api/v1/handoffs/inbox", headers=recipient_headers)
    assert recipient_inbox.status_code == 200, recipient_inbox.text
    assert any(item["id"] == handoff_id for item in recipient_inbox.json()["items"])

    acknowledged = client.post(
        f"/api/v1/handoffs/{handoff_id}/acknowledge",
        headers=recipient_headers,
        json={"acknowledgement": "Received the handoff."},
    )
    assert acknowledged.status_code == 200, acknowledged.text
    assert acknowledged.json()["acknowledged"] is True
    acknowledged_again = client.post(
        f"/api/v1/handoffs/{handoff_id}/acknowledge",
        headers=recipient_headers,
        json={"acknowledgement": "Received the handoff."},
    )
    assert acknowledged_again.status_code == 200, acknowledged_again.text
    assert acknowledged_again.json()["acknowledged"] is True
    db = SessionLocal()
    try:
        assert db.query(CareAssertion).filter_by(person_id=owner["person"]["id"]).count() == assertions_before_ack, (
            "handoff acknowledgement must not alter the authoritative LCR"
        )
        assert db.query(HandoffAcknowledgement).filter_by(handoff_id=handoff_id, recipient_id=recipient_id).count() == 1
        persisted_handoff = db.query(HandoffRecord).filter_by(id=handoff_id).one()
        assert persisted_handoff.handoff_status == "accepted", (
            "acceptance is a handoff access state, not a delivery or care-completion outcome"
        )
        assert persisted_handoff.record_metadata["delivery_status"] == "in_app_notification_enqueued"
    finally:
        db.close()

    owner_outbox = client.get("/api/v1/handoffs/outbox", headers=owner_headers)
    assert owner_outbox.status_code == 200, owner_outbox.text
    shared_outbox_item = next(item for item in owner_outbox.json()["items"] if item["id"] == handoff_id)
    recipient_receipt = next(item for item in shared_outbox_item["recipients"] if item["caregiver_id"] == recipient_id)
    assert recipient_receipt["acknowledged"] is True
    assert recipient_receipt["acknowledged_at"] is not None
    assert recipient_receipt["opened_at"] is not None
    assert recipient_receipt["last_opened_at"] is not None
    assert recipient_receipt["open_count"] >= 1

    sender_queue_after_acknowledgement = client.get("/api/v1/open-loops/attention-queue", headers=owner_headers)
    assert sender_queue_after_acknowledgement.status_code == 200, sender_queue_after_acknowledgement.text
    assert not any(
        item["source"] == "care_handoff" and item["source_id"] == handoff_id
        for item in sender_queue_after_acknowledgement.json()["items"]
    ), "acknowledging receipt must resolve the sender-facing handoff attention item without changing the LCR"
    # Exercise the recipient-read versus sender-revocation race using separate
    # HTTP clients/connections. The row lock on HandoffRecord must serialize
    # the operations: the read may linearize before revocation (200) or after
    # it (404), but revocation must succeed and all later reads must be denied.
    race_barrier = Barrier(2)

    def read_summary_during_revoke():
        reader = TestClient(app)
        race_barrier.wait(timeout=15)
        return reader.get(
            f"/api/v1/handoffs/{handoff_id}/summary",
            headers=recipient_headers,
        )

    def revoke_during_read():
        revoker = TestClient(app)
        race_barrier.wait(timeout=15)
        return revoker.post(
            f"/api/v1/handoffs/{handoff_id}/revoke",
            headers=owner_headers,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        read_future = pool.submit(read_summary_during_revoke)
        revoke_future = pool.submit(revoke_during_read)
        raced_read = read_future.result(timeout=45)
        revoked = revoke_future.result(timeout=45)

    assert raced_read.status_code in {200, 404}, raced_read.text
    assert revoked.status_code == 200, revoked.text
    blocked = client.get(f"/api/v1/handoffs/{handoff_id}/summary", headers=recipient_headers)
    assert blocked.status_code == 404

    # Revoking caregiver membership invalidates the already-issued bearer
    # session as well as the previously shared handoff link.
    member_revoked = client.delete(
        f"/api/v1/caregiver-access/members/{recipient_id}",
        headers=owner_headers,
    )
    assert member_revoked.status_code == 200, member_revoked.text
    stale_inbox = client.get("/api/v1/handoffs/inbox", headers=recipient_headers)
    assert stale_inbox.status_code == 401, stale_inbox.text


def test_postgres_handoff_freshness_ignores_unreviewed_daily_extraction_but_detects_new_document_extraction(monkeypatch):
    from types import SimpleNamespace

    import app.api.handoff_drafts as handoff_drafts
    from app.models.care import CareEvent, Evidence
    from app.models.capture_analysis import CaptureAnalysis
    from app.models.collaboration import EvidenceUpload

    client = TestClient(app)
    session = _create_session(client, "PostgreSQL freshness caregiver")
    person_id = session["person"]["id"]
    caregiver_id = session["caregiver"]["id"]
    draft_created_at = datetime.now(timezone.utc)
    source_created_at = draft_created_at - timedelta(minutes=2)

    daily_text = "Caregiver reports Mum ate only part of breakfast."
    daily_evidence_id = str(uuid.uuid4())
    daily_event_id = str(uuid.uuid4())
    document_id = str(uuid.uuid4())
    document_bytes = b"Care plan: current mobility support instructions."
    document_sha = hashlib.sha256(document_bytes).hexdigest()

    db = SessionLocal()
    try:
        daily_evidence = Evidence(
            id=daily_evidence_id,
            person_id=person_id,
            type="caregiver_observation",
            evidence_kind="caregiver_report",
            epistemic_status="caregiver_reported",
            source_text=daily_text,
            source_text_sha256=hashlib.sha256(daily_text.encode("utf-8")).hexdigest(),
            source_type="caregiver_report",
            uploaded_by_caregiver_id=caregiver_id,
            reported_by_caregiver_id=caregiver_id,
            reported_by_label="Family caregiver",
            uploaded_at=source_created_at,
        )
        daily_event = CareEvent(
            id=daily_event_id,
            person_id=person_id,
            event_type="structured_daily_capture",
            status="recorded",
            occurred_at=source_created_at - timedelta(hours=1),
            recorded_at=source_created_at,
            updated_at=source_created_at,
            title="Breakfast observation",
            description=daily_text,
            evidence_ids=[daily_evidence_id],
            created_by_caregiver_id=caregiver_id,
        )
        document = Evidence(
            id=document_id,
            person_id=person_id,
            type="document",
            evidence_kind="uploaded_document",
            epistemic_status="source_document",
            source_text="Uploaded care plan; original file is preserved.",
            source_text_sha256=hashlib.sha256(b"Uploaded care plan; original file is preserved.").hexdigest(),
            source_type="uploaded_document",
            uploaded_by_caregiver_id=caregiver_id,
            original_source_reference="care-plan/freshness-test",
            uploaded_at=source_created_at,
        )
        upload = EvidenceUpload(
            evidence_id=document_id,
            filename="care-plan.txt",
            mime_type="text/plain",
            content=document_bytes,
            storage_backend="postgres",
            size_bytes=len(document_bytes),
            sha256=document_sha,
            created_at=source_created_at,
        )
        db.add_all([daily_evidence, daily_event, document, upload])
        db.flush()

        lineage = handoff_drafts._care_event_correction_fingerprint_snapshot(
            db, person_id, daily_event_id,
        )
        daily_observations = handoff_drafts._evidence_observation_snapshot(
            db, person_id, [daily_evidence_id],
        )
        document_observations = handoff_drafts._evidence_observation_snapshot(
            db, person_id, [document_id],
        )
        daily_fingerprint = handoff_drafts._fingerprint(
            handoff_drafts._daily_care_fingerprint_payload(
                daily_event,
                [daily_evidence],
                {"analyses": [], "assertions": []},
                daily_observations,
                lineage,
            )
        )
        document_fingerprint = handoff_drafts._fingerprint(
            handoff_drafts._document_upload_fingerprint_payload(
                document, upload, [], document_observations,
            )
        )
        source_records = [
            {
                "source_type": "daily_care_observation",
                "source_table": "care_events",
                "source_id": daily_event_id,
                "source_fingerprint": daily_fingerprint,
            },
            {
                "source_type": "uploaded_document",
                "source_table": "evidence_uploads",
                "source_id": document_id,
                "source_fingerprint": document_fingerprint,
            },
        ]
        snapshot = {
            "integrity_version": 2,
            "authority": "living_care_record",
            "person_scope": person_id,
            "source_statuses": {"daily_care": "available", "documents": "available"},
            "source_records": source_records,
            "evidence_lineage": {},
            "limitations": [],
            "retrieval_complete": True,
            "partial_sources": [],
            "window": {"days": 30},
            "appointment_id": None,
            "selected_appointment": None,
            "snapshot_id": str(uuid.uuid4()),
            "snapshot_at": draft_created_at.isoformat(),
            "caregiver_scope": caregiver_id,
        }
        snapshot_hash_payload = {
            key: snapshot.get(key)
            for key in (
                "authority", "person_scope", "source_statuses", "source_records",
                "evidence_lineage", "limitations", "retrieval_complete", "partial_sources",
                "window", "appointment_id", "selected_appointment", "snapshot_id",
                "snapshot_at", "caregiver_scope",
            )
        }
        snapshot["snapshot_sha256"] = handoff_drafts._fingerprint(snapshot_hash_payload)
        draft = SimpleNamespace(
            draft_id=str(uuid.uuid4()),
            revision_number=1,
            person_id=person_id,
            caregiver_id=caregiver_id,
            created_at=draft_created_at,
            source_snapshot=snapshot,
        )

        daily_analysis_time = draft_created_at + timedelta(seconds=1)
        db.add(CaptureAnalysis(
            id=str(uuid.uuid4()),
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_event_id=daily_event_id,
            source_evidence_id=daily_evidence_id,
            source_text=daily_text,
            extraction_status="processing",
            candidates={"observations": [], "open_questions": []},
            review_history=[],
            created_at=daily_analysis_time,
            updated_at=daily_analysis_time,
        ))
        db.flush()

        daily_freshness = handoff_drafts._draft_source_freshness(db, draft)
        assert daily_freshness["status"] == "current", daily_freshness

        # A matching source fingerprint is insufficient after a correction has
        # invalidated the generated draft. The durable dependency gate is part
        # of freshness and must prevent this draft from appearing shareable.
        monkeypatch.setattr(
            handoff_drafts,
            "has_unresolved_care_dependency_reassessment",
            lambda *args, **kwargs: True,
        )
        dependency_freshness = handoff_drafts._draft_source_freshness(db, draft)
        assert dependency_freshness["status"] == "stale", dependency_freshness
        assert dependency_freshness["reason"] == "correction_dependent_review_required"
        monkeypatch.setattr(
            handoff_drafts,
            "has_unresolved_care_dependency_reassessment",
            lambda *args, **kwargs: False,
        )

        document_analysis_time = draft_created_at + timedelta(seconds=2)
        db.add(CaptureAnalysis(
            id=str(uuid.uuid4()),
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_event_id=None,
            source_evidence_id=document_id,
            source_text="Care plan: current mobility support instructions.",
            extraction_status="processing",
            candidates={"kind": "document_extraction_v1"},
            review_history=[],
            created_at=document_analysis_time,
            updated_at=document_analysis_time,
        ))
        db.flush()

        document_freshness = handoff_drafts._draft_source_freshness(db, draft)
        assert document_freshness["status"] == "stale", document_freshness
        assert document_freshness["stale_source_count"] >= 1
    finally:
        db.rollback()
        db.close()

def test_handoff_source_freshness_detects_changed_and_missing_records():
    from app.api.handoffs import (
        _capture_handoff_source_fingerprints,
        _handoff_summary_source_freshness,
    )
    from app.models.care import Evidence

    client = TestClient(app)
    owner = _create_session(client, "Source freshness caregiver")
    source_id = str(uuid.uuid4())
    db = SessionLocal()
    try:
        db.add(Evidence(
            id=source_id,
            person_id=owner["person"]["id"],
            type="caregiver_observation",
            source_text="The person ate half of lunch.",
            uploaded_by_caregiver_id=owner["caregiver"]["id"],
        ))
        db.commit()
        source_tables = {source_id: ["evidence"]}
        fingerprints = _capture_handoff_source_fingerprints(
            db, owner["person"]["id"], source_tables,
        )
        snapshot = {
            "source_record_ids": [source_id],
            "source_record_tables": source_tables,
            "source_record_fingerprints": fingerprints,
        }
        assert _handoff_summary_source_freshness(db, owner["person"]["id"], snapshot)["status"] == "current"

        source = db.query(Evidence).filter_by(id=source_id).one()
        source.source_text = "The person ate almost all of lunch."
        db.commit()
        changed = _handoff_summary_source_freshness(db, owner["person"]["id"], snapshot)
        assert changed["status"] == "stale"
        assert changed["changed_source_ids"] == [source_id]
        assert changed["missing_source_ids"] == []

        db.delete(source)
        db.commit()
        missing = _handoff_summary_source_freshness(db, owner["person"]["id"], snapshot)
        assert missing["status"] == "stale"
        assert missing["missing_source_ids"] == [source_id]
    finally:
        db.close()

def test_postgres_handoff_acceptance_is_blocked_when_source_changes_after_sharing():
    from app.models.care import Evidence
    from app.models.privacy_delivery import HandoffRecipient

    client = TestClient(app)
    owner = _create_session(client, "Freshness sender")
    recipient_id, recipient_token = _add_linked_recipient(client, owner)
    owner_headers = {"Authorization": f"Bearer {owner['access_token']}"}
    recipient_headers = {"Authorization": f"Bearer {recipient_token}"}
    _accept_consent(client, owner["person"]["id"], owner["caregiver"]["id"], owner["access_token"])
    _accept_consent(client, owner["person"]["id"], recipient_id, recipient_token)

    source_id = str(uuid.uuid4())
    db = SessionLocal()
    try:
        db.add(Evidence(
            id=source_id,
            person_id=owner["person"]["id"],
            type="caregiver_observation",
            source_text="The person ate half of lunch.",
            uploaded_by_caregiver_id=owner["caregiver"]["id"],
        ))
        db.commit()
    finally:
        db.close()

    expiry = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    created = client.post(
        "/api/v1/handoffs",
        headers=owner_headers,
        json={
            "person_id": owner["person"]["id"],
            "recipient_caregiver_ids": [recipient_id],
            "scope": ["lcr_summary"],
            "expires_at": expiry,
        },
    )
    assert created.status_code == 201, created.text
    handoff_id = created.json()["id"]
    attached = client.put(
        f"/api/v1/handoffs/{handoff_id}/summary",
        headers=owner_headers,
        json={
            "sections": {"lcr_summary": "The person ate half of lunch, according to a caregiver report."},
            "source_record_ids": [source_id],
            "caregiver_reviewed": True,
        },
    )
    assert attached.status_code == 200, attached.text

    db = SessionLocal()
    try:
        source = db.query(Evidence).filter_by(id=source_id).one()
        source.source_text = "The person ate almost all of lunch."
        db.commit()
    finally:
        db.close()

    inbox = client.get("/api/v1/handoffs/inbox", headers=recipient_headers)
    assert inbox.status_code == 200, inbox.text
    inbox_item = next(item for item in inbox.json()["items"] if item["id"] == handoff_id)
    assert inbox_item["source_freshness"] == "stale"
    assert inbox_item["requires_review"] is True

    summary = client.get(f"/api/v1/handoffs/{handoff_id}/summary", headers=recipient_headers)
    assert summary.status_code == 200, summary.text
    assert summary.json()["source_freshness"]["status"] == "stale"

    accepted = client.post(f"/api/v1/handoffs/{handoff_id}/accept", headers=recipient_headers)
    assert accepted.status_code == 409, accepted.text
    db = SessionLocal()
    try:
        recipient = db.query(HandoffRecipient).filter_by(
            handoff_id=handoff_id,
            recipient_id=recipient_id,
        ).one()
        assert recipient.access_status == "pending"
        assert recipient.accepted_at is None
    finally:
        db.close()

def test_postgres_handoff_acceptance_rejects_a_modified_summary_snapshot():
    from app.models.privacy_delivery import HandoffRecord, HandoffRecipient

    client = TestClient(app)
    owner = _create_session(client, "Integrity sender")
    recipient_id, recipient_token = _add_linked_recipient(client, owner)
    owner_headers = {"Authorization": f"Bearer {owner['access_token']}"}
    recipient_headers = {"Authorization": f"Bearer {recipient_token}"}
    _accept_consent(client, owner["person"]["id"], owner["caregiver"]["id"], owner["access_token"])
    _accept_consent(client, owner["person"]["id"], recipient_id, recipient_token)

    expiry = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    created = client.post(
        "/api/v1/handoffs",
        headers=owner_headers,
        json={
            "person_id": owner["person"]["id"],
            "recipient_caregiver_ids": [recipient_id],
            "scope": ["lcr_summary"],
            "expires_at": expiry,
        },
    )
    assert created.status_code == 201, created.text
    handoff_id = created.json()["id"]
    attached = client.put(
        f"/api/v1/handoffs/{handoff_id}/summary",
        headers=owner_headers,
        json={
            "sections": {"lcr_summary": "A caregiver-reviewed summary."},
            "source_record_ids": [],
            "caregiver_reviewed": True,
        },
    )
    assert attached.status_code == 200, attached.text

    db = SessionLocal()
    try:
        handoff = db.query(HandoffRecord).filter_by(id=handoff_id).one()
        snapshot = dict(handoff.summary_snapshot)
        snapshot["sections"] = {"lcr_summary": "A modified summary that was never reviewed."}
        handoff.summary_snapshot = snapshot
        db.commit()
    finally:
        db.close()

    accepted = client.post(f"/api/v1/handoffs/{handoff_id}/accept", headers=recipient_headers)
    assert accepted.status_code == 409, accepted.text
    assert "could not be verified" in accepted.json()["detail"].lower()
    db = SessionLocal()
    try:
        recipient = db.query(HandoffRecipient).filter_by(
            handoff_id=handoff_id,
            recipient_id=recipient_id,
        ).one()
        assert recipient.access_status == "pending"
        assert recipient.accepted_at is None
    finally:
        db.close()

