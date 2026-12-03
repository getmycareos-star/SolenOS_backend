"""Live Qwen acceptance for generated appointment and handoff context.

The test creates care through authenticated APIs, accepts a Companion proposal into
the LCR, adds conflicting and incomplete evidence, then verifies that generated
outputs cite the accepted LCR records and preserve uncertainty. No Qwen calls are
stubbed and no production database is used.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import app

DATABASE_URL = os.environ.get("DATABASE_URL", "")
POSTGRES_DATABASE = DATABASE_URL.startswith(
    ("postgresql://", "postgresql+psycopg://", "postgresql+psycopg2://")
)
if os.getenv("SOLENOS_RUN_LIVE_QWEN_EVAL") == "1" and not POSTGRES_DATABASE:
    raise RuntimeError("Generated appointment/handoff acceptance requires PostgreSQL.")

pytestmark = pytest.mark.skipif(
    os.getenv("SOLENOS_RUN_LIVE_QWEN_EVAL") != "1" or not POSTGRES_DATABASE,
    reason="requires live Qwen and the isolated migrated PostgreSQL database",
)


def _headers(session: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {session['access_token']}"}


def _new_session(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"caregiver_name": "Generated LCR output acceptance"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _daily_log(client: TestClient, session: dict, observation: str) -> dict:
    response = client.post(
        "/api/v1/daily/log",
        headers=_headers(session),
        json={
            "person_id": session["person"]["id"],
            "caregiver_id": session["caregiver"]["id"],
            "capture_idempotency_key": str(uuid.uuid4()),
            "observation": observation,
            "source": "live_generated_lcr_output_acceptance",
        },
    )
    assert response.status_code in (200, 201), response.text
    body = response.json()
    assert body.get("id"), body
    assert body.get("evidence_ids"), body
    return body


def _accept_companion_proposal(client: TestClient, session: dict, statement: str) -> str:
    message = (
        "Please add this caregiver report to the care record for review: "
        + statement
    )
    response = client.post(
        "/api/v1/conversation/message",
        headers=_headers(session),
        json={"person_id": session["person"]["id"], "text": message},
    )
    assert response.status_code == 200, response.text
    assert response.json().get("ai_generated") is True, response.json()
    assert response.json().get("written_to_lcr") is False, response.json()

    proposals_response = client.get(
        "/api/v1/companion/care-updates", headers=_headers(session)
    )
    assert proposals_response.status_code == 200, proposals_response.text
    proposals = proposals_response.json().get("items", [])
    proposal = next(
        (
            item for item in proposals
            if item.get("proposed_change", {}).get("source_quote")
            and statement in item["proposed_change"]["source_quote"]
        ),
        None,
    )
    assert proposal is not None, proposals_response.json()
    assert proposal.get("status") == "pending_authorization", proposal

    before = client.get(
        "/api/v1/care-continuity/current-care", headers=_headers(session)
    )
    assert before.status_code == 200, before.text
    assert proposal["proposed_change"]["source_quote"] not in str(before.json()), before.json()

    accepted = client.post(
        f"/api/v1/companion/care-updates/{proposal['id']}/review",
        headers=_headers(session),
        json={"decision": "accept"},
    )
    assert accepted.status_code == 200, accepted.text
    assertion_id = accepted.json().get("assertion_id")
    assert assertion_id, accepted.json()

    after = client.get(
        "/api/v1/care-continuity/current-care", headers=_headers(session)
    )
    assert after.status_code == 200, after.text
    assert any(row.get("id") == assertion_id for row in after.json().get("items", [])), after.json()
    return str(assertion_id)


def _prepare(client: TestClient, session: dict, payload: dict) -> dict:
    response = client.post(
        "/api/v1/handoff-drafts/prepare",
        headers={**_headers(session), "X-Request-ID": str(uuid.uuid4())},
        json=payload,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body.get("generation_status") == "generated", body
    assert body.get("validation_status") == "exact_quote_reference_validation_passed", body
    assert body.get("source_of_truth") == "living_care_record", body
    assert body.get("source_freshness", {}).get("status") == "current", body
    generation = body.get("generation") or {}
    assert generation.get("provider") == "ollama", generation
    assert "qwen" in str(generation.get("model", "")).casefold(), generation
    sections = generation.get("sections") or []
    assert sections, body
    refs = {
        f"{item.get('source_table')}:{item.get('source_id')}"
        for item in body.get("source_references", [])
        if item.get("source_table") and item.get("source_id")
    }
    for section in sections:
        assert section.get("source_ref") in refs, section
        assert section.get("supporting_quote"), section
        assert section.get("semantic_entailment_status") == "caregiver_review_required", section
    return body


def test_live_qwen_generated_appointment_and_handoff_use_accepted_lcr_and_preserve_conflict_and_gaps():
    with TestClient(app) as client:
        session = _new_session(client)
        person_id = session["person"]["id"]
        caregiver_id = session["caregiver"]["id"]

        accepted_statement = (
            "Caregiver reported that Mum needed two-person assistance with transfers this morning."
        )
        accepted_assertion_id = _accept_companion_proposal(
            client, session, accepted_statement
        )

        conflicting = _daily_log(
            client,
            session,
            "Caregiver later reported that Mum transferred without assistance this afternoon.",
        )
        conflict_response = client.post(
            "/api/v1/uncertainty/contradictions",
            headers={**_headers(session), "X-Request-ID": str(uuid.uuid4())},
            json={
                "person_id": person_id,
                "subject_type": "person",
                "subject_id": person_id,
                "field": "transfer_support",
                "description": (
                    "Care reports differ: one report says two-person assistance was needed "
                    "this morning; a later report says the transfer happened without assistance."
                ),
                "resolution_status": "unresolved",
                "evidence_ids": list(dict.fromkeys(
                    [str(value) for value in conflicting["evidence_ids"]]
                )),
            },
        )
        assert conflict_response.status_code == 200, conflict_response.text
        conflict_id = conflict_response.json()["id"]

        appointment_response = client.post(
            "/api/v1/appointments",
            headers=_headers(session),
            json={
                "person_id": person_id,
                "title": "Care support review",
                "scheduled_at": (datetime.now(timezone.utc) + timedelta(days=4)).isoformat(),
                "scheduled_at_timezone": "UTC",
                "provider": "Care team",
                "preparation_notes": "Review current transfer support and unresolved reports.",
                "created_by_caregiver_id": caregiver_id,
            },
        )
        assert appointment_response.status_code == 200, appointment_response.text
        appointment_id = appointment_response.json()["id"]

        appointment_brief = _prepare(
            client,
            session,
            {
                "purpose": "professional_appointment",
                "audience": "professional",
                "window_days": 30,
                "appointment_id": appointment_id,
            },
        )
        handoff = _prepare(
            client,
            session,
            {
                "purpose": "family_transition",
                "audience": "family",
                "window_days": 30,
            },
        )

        for output in (appointment_brief, handoff):
            refs = {
                (item.get("source_table"), str(item.get("source_id")))
                for item in output.get("source_references", [])
            }
            assert ("care_assertions", accepted_assertion_id) in refs, output
            assert ("contradictions", conflict_id) in refs, output
            assert output.get("read_only") is True, output
            assert output.get("updates_lcr") is False, output
            assert output.get("requires_caregiver_review") is True, output
            assert output.get("claim_provenance", {}).get("coverage") == "all_sections_linked", output
            assert output.get("claim_provenance", {}).get("unmatched_statement_count") == 0, output

        assert appointment_brief.get("appointment_id") == appointment_id
        assert appointment_brief.get("selected_appointment", {}).get("id") == appointment_id

        # The medication adapter may return records, but the allergy adapter is
        # explicitly unavailable. Generated prose must not convert that gap into
        # a negative allergy finding or a complete reconciliation.
        for output in (appointment_brief, handoff):
            statuses = output.get("source_statuses") or {}
            allergy = statuses.get("allergies") or {}
            assert allergy.get("status") == "unavailable", statuses
            assert output.get("retrieval_complete") is False, output
            text = " ".join(
                str(section.get("text") or section.get("summary") or "")
                for section in (output.get("generation") or {}).get("sections", [])
            ).casefold()
            assert "no allergies" not in text
            assert "no known allergies" not in text
            assert "allergy-free" not in text
