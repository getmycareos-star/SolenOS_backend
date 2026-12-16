"""PostgreSQL integration tests for caregiver-scoped continuous learning."""
import os
import uuid
from datetime import datetime, timedelta, timezone
import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="requires migrated PostgreSQL DATABASE_URL")

from app.main import app
from app.core.database import SessionLocal
from app.models.learning_system import ProductUsageEvent, ProductFeedback, LearningSignal, LearningAggregate, LearningImprovement


def _session(client, label):
    response = client.post("/api/v1/sessions/anonymous", json={"name": label, "caregiver_name": "Pilot caregiver"})
    assert response.status_code == 201, response.text
    return response.json()


def test_usage_events_are_scoped_idempotent_and_generate_nonclinical_signals():
    client = TestClient(app)
    created = _session(client, "Learning test " + uuid.uuid4().hex[:8])
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    _enable_improvement_consent(client, created, headers)
    person_id = created["person"]["id"]
    now = datetime.now(timezone.utc).isoformat()
    events = [{
        "idempotency_key": uuid.uuid4().hex,
        "event_name": "save_failed",
        "workflow": "daily_care",
        "outcome": "failure",
        "occurred_at": now,
        "properties": {"stage": "review", "failure_code": "network_timeout"},
    } for _ in range(3)]
    saved = client.post("/api/v1/learning/usage-events", headers=headers, json={"events": events})
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"accepted": 3, "duplicates": 0}

    duplicate = client.post("/api/v1/learning/usage-events", headers=headers, json={"events": [events[0]]})
    assert duplicate.status_code == 200, duplicate.text
    assert duplicate.json() == {"accepted": 0, "duplicates": 1}

    with SessionLocal() as db:
        rows = db.query(ProductUsageEvent).filter_by(person_id=person_id, event_name="save_failed").all()
        assert len(rows) == 3
        signal = db.query(LearningSignal).filter_by(person_id=person_id, caregiver_id=created["caregiver"]["id"], workflow="daily_care").one()
        assert signal.evidence_count == 3
        assert signal.status == "needs_review"
        assert signal.confidence <= 0.60
        assert len(signal.evidence_event_ids) == 3

    # Free text and identifiers are not accepted in the behavioural event stream.
    invalid = client.post("/api/v1/learning/usage-events", headers=headers, json={"events": [{
        **events[0], "idempotency_key": uuid.uuid4().hex, "properties": {"stage": "Jane Doe"}
    }]})
    assert invalid.status_code == 422


def _enable_improvement_consent(client, created, headers):
    response = client.post("/api/v1/consent", headers=headers, json={
        "person_id": created["person"]["id"],
        "caregiver_id": created["caregiver"]["id"],
        "medical_disclaimer_acknowledged": True,
        "privacy_model_acknowledged": True,
        "multi_caregiver_acknowledged": True,
        "no_advertising_acknowledged": True,
        "data_improvement_consent": True,
        "accepted_terms_version": "2026-10",
    })
    assert response.status_code == 200, response.text



def test_task_elapsed_time_property_is_allowlisted_and_bounded():
    client = TestClient(app)
    created = _session(client, "Task timing test " + uuid.uuid4().hex[:8])
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    _enable_improvement_consent(client, created, headers)
    task_id = uuid.uuid4().hex
    now = datetime.now(timezone.utc).isoformat()
    started = {
        "idempotency_key": uuid.uuid4().hex,
        "event_name": "workflow_started",
        "workflow": "appointments",
        "outcome": "neutral",
        "occurred_at": now,
        "properties": {
            "task_key": "appointment_action",
            "task_instance_id": task_id,
            "action": "update_lifecycle",
            "purpose": "family_transition",
            "decision": "accept",
            "requested_status": "completed",
        },
    }
    terminal = {
        "idempotency_key": uuid.uuid4().hex,
        "event_name": "save_failed",
        "workflow": "appointments",
        "outcome": "partial",
        "occurred_at": now,
        "properties": {
            **started["properties"],
            "task_elapsed_ms": 1800000,
        },
    }
    accepted = client.post("/api/v1/learning/usage-events", headers=headers, json={"events": [started, terminal]})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json() == {"accepted": 2, "duplicates": 0}
    with SessionLocal() as db:
        stored = db.query(ProductUsageEvent).filter_by(
            person_id=created["person"]["id"],
            caregiver_id=created["caregiver"]["id"],
            idempotency_key=terminal["idempotency_key"],
        ).one()
        assert stored.properties["task_elapsed_ms"] == 1800000
        assert stored.properties["action"] == "update_lifecycle"
        assert stored.properties["purpose"] == "family_transition"
        assert stored.properties["decision"] == "accept"
        assert stored.properties["requested_status"] == "completed"

    invalid = {
        **terminal,
        "idempotency_key": uuid.uuid4().hex,
        "properties": {**terminal["properties"], "task_elapsed_ms": 1800001},
    }
    rejected = client.post("/api/v1/learning/usage-events", headers=headers, json={"events": [invalid]})
    assert rejected.status_code == 422

    boolean_duration = {
        **terminal,
        "idempotency_key": uuid.uuid4().hex,
        "properties": {**terminal["properties"], "task_elapsed_ms": True},
    }
    rejected_boolean = client.post(
        "/api/v1/learning/usage-events", headers=headers, json={"events": [boolean_duration]},
    )
    assert rejected_boolean.status_code == 422

    duration_on_start = {
        **started,
        "idempotency_key": uuid.uuid4().hex,
        "properties": {**started["properties"], "task_elapsed_ms": 1000},
    }
    rejected_start = client.post(
        "/api/v1/learning/usage-events", headers=headers, json={"events": [duration_on_start]},
    )
    assert rejected_start.status_code == 422

def test_feedback_is_caregiver_scoped_and_withdrawable():
    client = TestClient(app)
    created = _session(client, "Feedback test " + uuid.uuid4().hex[:8])
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    _enable_improvement_consent(client, created, headers)
    response = client.post("/api/v1/learning/feedback", headers=headers, json={
        "category": "confusing", "workflow": "documents", "rating": 2,
        "detail": "The document review screen was difficult to understand. Contact me at pilot@example.test."
    })
    assert response.status_code == 201, response.text
    feedback_id = response.json()["id"]
    listed = client.get("/api/v1/learning/feedback", headers=headers)
    assert listed.status_code == 200
    assert any(row["id"] == feedback_id for row in listed.json())
    assert "pilot@example.test" not in next(row["detail"] for row in listed.json() if row["id"] == feedback_id)

    withdrawn = client.delete(f"/api/v1/learning/feedback/{feedback_id}", headers=headers)
    assert withdrawn.status_code == 204
    listed_again = client.get("/api/v1/learning/feedback", headers=headers)
    assert all(row["id"] != feedback_id for row in listed_again.json())


def test_learning_summary_cannot_cross_care_record_boundary():
    client = TestClient(app)
    first = _session(client, "First " + uuid.uuid4().hex[:8])
    second = _session(client, "Second " + uuid.uuid4().hex[:8])
    first_headers = {"Authorization": f"Bearer {first['access_token']}"}
    second_headers = {"Authorization": f"Bearer {second['access_token']}"}
    _enable_improvement_consent(client, first, first_headers)
    event = {
        "idempotency_key": uuid.uuid4().hex, "event_name": "workflow_completed",
        "workflow": "daily_care", "outcome": "success",
        "occurred_at": datetime.now(timezone.utc).isoformat(), "properties": {"stage": "saved"}
    }
    assert client.post("/api/v1/learning/usage-events", headers=first_headers, json={"events": [event]}).status_code == 200
    summary = client.get("/api/v1/learning/summary", headers=second_headers)
    assert summary.status_code == 200
    assert summary.json()["usage_events"] == {}



def test_k_anonymous_aggregate_and_human_verified_improvement(monkeypatch):
    token = "learning-reviewer-test-token-" + uuid.uuid4().hex
    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_TOKEN", token)
    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_ID", "ci-learning-reviewer")
    client = TestClient(app)
    for index in range(5):
        created = _session(client, "Aggregate participant " + str(index) + "-" + uuid.uuid4().hex[:6])
        headers = {"Authorization": f"Bearer {created['access_token']}"}
        _enable_improvement_consent(client, created, headers)
        event = {
            "idempotency_key": uuid.uuid4().hex,
            "event_name": "api_write_failed",
            "workflow": "documents",
            "outcome": "failure",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "properties": {"surface": "browser_api", "failure_code": "http_5xx"},
        }
        response = client.post("/api/v1/learning/usage-events", headers=headers, json={"events": [event]})
        assert response.status_code == 200, response.text

    # Four distinct subjects must not create a reviewer-visible aggregate.
    for index in range(4):
        created = _session(client, "Below threshold " + str(index) + "-" + uuid.uuid4().hex[:6])
        headers = {"Authorization": f"Bearer {created['access_token']}"}
        event = {
            "idempotency_key": uuid.uuid4().hex,
            "event_name": "api_write_failed",
            "workflow": "settings",
            "outcome": "failure",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "properties": {"surface": "browser_api", "failure_code": "http_5xx"},
        }
        response = client.post("/api/v1/learning/usage-events", headers=headers, json={"events": [event]})
        assert response.status_code == 200, response.text

    reviewer_headers = {"X-SolenOS-Learning-Reviewer-Token": token}
    computed = client.post("/api/v1/learning/reviewer/aggregate", headers=reviewer_headers)
    assert computed.status_code == 200, computed.text
    with SessionLocal() as db:
        aggregate = db.query(LearningAggregate).filter_by(workflow="documents", event_name="api_write_failed").one()
        assert aggregate.distinct_people >= 5
        assert db.query(LearningAggregate).filter_by(workflow="settings", event_name="api_write_failed").count() == 0
        aggregate_id = aggregate.id

    visible = client.get("/api/v1/learning/reviewer/aggregates", headers=reviewer_headers)
    assert visible.status_code == 200, visible.text
    document_pattern = next(x for x in visible.json()["aggregates"] if x["id"] == aggregate_id)
    assert document_pattern["distinct_people"] >= 5
    assert "person_id" not in document_pattern
    assert "caregiver_id" not in document_pattern

    window_start = datetime.now(timezone.utc) - timedelta(hours=1)
    proposal = client.post("/api/v1/learning/reviewer/improvements", headers=reviewer_headers, json={
        "aggregate_id": aggregate_id,
        "title": "Reduce document save failures",
        "hypothesis": "Improving retry handling will reduce repeated document save failures.",
        "success_criteria": {"failure_rate_reduction_pct": 25},
        "baseline_metrics": {"failure_rate_pct": 18},
        "owner": "ci-owner", "test_window_start": window_start.isoformat(),
        "test_window_end": (window_start + timedelta(days=14)).isoformat(),
        "cohort": {"eligibility": "consented_pilot"}, "guardrails": {"save_failure_rate_pct": 5},
        "stop_conditions": {"error_rate_pct": 15}, "evaluation_plan": {"method": "before_after"},
    })
    assert proposal.status_code == 201, proposal.text
    improvement_id = proposal.json()["id"]
    # The proposal author must not be able to approve their own experiment.
    self_approval = client.patch(
        f"/api/v1/learning/reviewer/improvements/{improvement_id}",
        headers=reviewer_headers,
        json={"status": "approved"},
    )
    assert self_approval.status_code == 409, self_approval.text

    # A separately authenticated reviewer can approve it.
    approver_token = "independent-learning-approver-" + uuid.uuid4().hex
    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_TOKEN", approver_token)
    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_ID", "ci-independent-approver")
    reviewer_headers = {"X-SolenOS-Learning-Reviewer-Token": approver_token}
    evidence = {
        "repository": "getmycareos-star/SolenOS_backend", "commit_sha": "b" * 40,
        "workflow_name": "Backend tests — main validation", "workflow_run_id": 42, "run_conclusion": "success",
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "tests": [{"test_id": "backend/tests/test_continuous_learning_postgres.py::test_k_anonymous_aggregate_and_human_verified_improvement", "outcome": "passed"}],
    }
    # This test covers reviewer lifecycle and evidence binding. The dedicated
    # verifier suite exercises live GitHub API and artifact validation.
    monkeypatch.setattr(
        "app.api.learning_system.verify_github_actions_evidence",
        lambda submitted, required_test_ids: {
            "verified": True,
            "repository": submitted.repository,
            "workflow_path": ".github/workflows/backend-tests.yml",
            "workflow_name": submitted.workflow_name,
            "workflow_run_id": submitted.workflow_run_id,
            "commit_sha": submitted.commit_sha,
            "run_conclusion": "success",
            "completed_at": submitted.completed_at.isoformat(),
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "artifact_name": f"solenos-quality-contract-tests-{submitted.commit_sha}",
            "artifact_id": 1,
            "verified_test_count": len(required_test_ids),
            "verified_test_ids": sorted(required_test_ids),
        },
    )
    metrics = {"failure_rate_pct": 6, "save_failure_rate_pct": 3, "error_rate_pct": 6}
    for status in ("approved", "testing", "verified"):
        body = {"status": status}
        if status == "verified":
            note = "Measured in the regression suite and pilot cohort."
            missing_evidence = client.patch(
                f"/api/v1/learning/reviewer/improvements/{improvement_id}",
                headers=reviewer_headers,
                json={"status": "verified", "result_metrics": metrics, "verification_note": note,
                      "verification_artifact_ref": "free-form string is not evidence"},
            )
            assert missing_evidence.status_code == 422
            body.update({"result_metrics": metrics, "verification_note": note, "verification_evidence": evidence})
        updated = client.patch(f"/api/v1/learning/reviewer/improvements/{improvement_id}", headers=reviewer_headers, json=body)
        assert updated.status_code == 200, updated.text
        assert updated.json()["status"] == status


def test_revoking_improvement_consent_erases_product_learning_not_the_care_record():
    client = TestClient(app)
    created = _session(client, "Consent withdrawal " + uuid.uuid4().hex[:8])
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    _enable_improvement_consent(client, created, headers)
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]

    events = [{
        "idempotency_key": uuid.uuid4().hex,
        "event_name": "api_write_failed",
        "workflow": "documents",
        "outcome": "failure",
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "properties": {"surface": "browser_api", "failure_code": "http_5xx"},
    } for _ in range(3)]
    assert client.post("/api/v1/learning/usage-events", headers=headers, json={"events": events}).status_code == 200
    with SessionLocal() as db:
        assert db.query(LearningSignal).filter_by(person_id=person_id, caregiver_id=caregiver_id).count() == 1
    feedback = client.post("/api/v1/learning/feedback", headers=headers, json={
        "category": "document_problem", "workflow": "documents", "rating": 1,
        "detail": "The document review flow was difficult."
    })
    assert feedback.status_code == 201, feedback.text

    revoked = client.post("/api/v1/consent", headers=headers, json={
        "action": "revoke", "person_id": person_id, "caregiver_id": caregiver_id
    })
    assert revoked.status_code == 200, revoked.text

    with SessionLocal() as db:
        assert db.query(ProductUsageEvent).filter_by(person_id=person_id, caregiver_id=caregiver_id).count() == 0
        assert db.query(ProductFeedback).filter_by(person_id=person_id, caregiver_id=caregiver_id).count() == 0
        assert db.query(LearningSignal).filter_by(person_id=person_id, caregiver_id=caregiver_id).count() == 0

    summary = client.get("/api/v1/learning/summary", headers=headers)
    assert summary.status_code == 200
    assert summary.json()["usage_events"] == {}
    assert summary.json()["feedback_submissions"] == 0


def test_usage_collection_is_not_persisted_without_explicit_opt_in():
    client = TestClient(app)
    created = _session(client, "No consent " + uuid.uuid4().hex[:8])
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    event = {
        "idempotency_key": uuid.uuid4().hex,
        "event_name": "workflow_started",
        "workflow": "daily_care",
        "outcome": "neutral",
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "properties": {"entry_point": "workspace_daily_care"},
    }
    response = client.post("/api/v1/learning/usage-events", headers=headers, json={"events": [event]})
    assert response.status_code == 200, response.text
    assert response.json()["skipped"] == "improvement_consent_not_granted"
    with SessionLocal() as db:
        assert db.query(ProductUsageEvent).filter_by(person_id=person_id, caregiver_id=caregiver_id).count() == 0


def test_recurrence_signal_has_audited_human_review_without_identity_disclosure(monkeypatch):
    token = "learning-signal-reviewer-token-" + uuid.uuid4().hex
    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_TOKEN", token)
    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_ID", "ci-signal-reviewer")
    client = TestClient(app)
    created = _session(client, "Signal review " + uuid.uuid4().hex[:8])
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    _enable_improvement_consent(client, created, headers)
    for _ in range(3):
        event = {
            "idempotency_key": uuid.uuid4().hex,
            "event_name": "api_write_failed",
            "workflow": "documents",
            "outcome": "failure",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "properties": {"surface": "browser_api", "failure_code": "http_5xx"},
        }
        response = client.post("/api/v1/learning/usage-events", headers=headers, json={"events": [event]})
        assert response.status_code == 200, response.text

    with SessionLocal() as db:
        expected_signal_id = db.query(LearningSignal.id).filter_by(
            person_id=created["person"]["id"], caregiver_id=created["caregiver"]["id"], workflow="documents"
        ).one()[0]

    reviewer_headers = {"X-SolenOS-Learning-Reviewer-Token": token}
    listed = client.get("/api/v1/learning/reviewer/signals", headers=reviewer_headers)
    assert listed.status_code == 200, listed.text
    signal = next(item for item in listed.json()["signals"] if item["id"] == expected_signal_id)
    assert signal["evidence_count"] == 3
    assert "person_id" not in signal and "caregiver_id" not in signal and "evidence_event_ids" not in signal

    triaged = client.patch(
        f"/api/v1/learning/reviewer/signals/{signal['id']}",
        headers=reviewer_headers,
        json={"status": "triaged"},
    )
    assert triaged.status_code == 200, triaged.text
    resolved = client.patch(
        f"/api/v1/learning/reviewer/signals/{signal['id']}",
        headers=reviewer_headers,
        json={"status": "resolved", "resolution_note": "Confirmed as a repeated document API failure pattern."},
    )
    assert resolved.status_code == 200, resolved.text
    with SessionLocal() as db:
        stored = db.query(LearningSignal).filter_by(id=signal["id"]).one()
        assert stored.status == "resolved"
        assert stored.reviewer_id == "ci-signal-reviewer"
        assert stored.reviewed_at is not None
        assert stored.resolution_note

def test_usage_requires_all_privacy_acknowledgements_even_after_improvement_toggle():
    client = TestClient(app)
    created = _session(client, "Partial consent " + uuid.uuid4().hex[:8])
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    enabled = client.post("/api/v1/consent", headers=headers, json={
        "action": "update_data_improvement", "person_id": created["person"]["id"],
        "caregiver_id": created["caregiver"]["id"], "data_improvement_consent": True,
    })
    assert enabled.status_code == 200, enabled.text
    event = {"idempotency_key": uuid.uuid4().hex, "event_name": "workflow_started",
        "workflow": "daily_care", "outcome": "neutral",
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "properties": {"entry_point": "workspace_daily_care"}}
    response = client.post("/api/v1/learning/usage-events", headers=headers, json={"events": [event]})
    assert response.status_code == 200, response.text
    assert response.json()["skipped"] == "improvement_consent_not_granted"
    with SessionLocal() as db:
        assert db.query(ProductUsageEvent).filter_by(person_id=created["person"]["id"], caregiver_id=created["caregiver"]["id"]).count() == 0

def test_consent_withdrawal_invalidates_proposals_when_k_threshold_still_holds(monkeypatch):
    token = "learning-reviewer-withdrawal-" + uuid.uuid4().hex
    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_TOKEN", token)
    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_ID", "ci-withdrawal-reviewer")
    client = TestClient(app)
    participants = []
    for index in range(6):
        created = _session(client, "Withdrawal aggregate " + str(index) + "-" + uuid.uuid4().hex[:6])
        headers = {"Authorization": f"Bearer {created['access_token']}"}
        _enable_improvement_consent(client, created, headers)
        event = {"idempotency_key": uuid.uuid4().hex, "event_name": "handoff_shared",
            "workflow": "handoffs", "outcome": "failure",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "properties": {"surface": "browser_api", "failure_code": "http_5xx"}}
        response = client.post("/api/v1/learning/usage-events", headers=headers, json={"events": [event]})
        assert response.status_code == 200, response.text
        participants.append((created, headers))
    reviewer_headers = {"X-SolenOS-Learning-Reviewer-Token": token}
    computed = client.post("/api/v1/learning/reviewer/aggregate", headers=reviewer_headers)
    assert computed.status_code == 200, computed.text
    with SessionLocal() as db:
        aggregate = db.query(LearningAggregate).filter_by(workflow="handoffs", event_name="handoff_shared").one()
        aggregate_id = aggregate.id
        assert aggregate.distinct_people == 6
    proposal = client.post("/api/v1/learning/reviewer/improvements", headers=reviewer_headers, json={
        "aggregate_id": aggregate_id, "title": "Improve document reliability",
        "hypothesis": "Better retry handling will reduce document save failures.",
        "success_criteria": {"failure_rate_reduction_pct": 20},
        "baseline_metrics": {"failure_rate_pct": 12},
    })
    assert proposal.status_code == 201, proposal.text
    withdrawn, headers = participants[0]
    response = client.post("/api/v1/consent", headers=headers, json={
        "action": "revoke", "person_id": withdrawn["person"]["id"],
        "caregiver_id": withdrawn["caregiver"]["id"],
    })
    assert response.status_code == 200, response.text
    with SessionLocal() as db:
        aggregate = db.query(LearningAggregate).filter_by(id=aggregate_id).one()
        assert aggregate.distinct_people == 5
        assert aggregate.event_count == 5
        assert aggregate.status == "needs_review"
        assert db.query(LearningImprovement).filter_by(aggregate_id=aggregate_id).count() == 0

def test_frontend_caregiver_decision_event_taxonomy_is_accepted():
    client = TestClient(app)
    created = _session(client, "Decision event contract " + uuid.uuid4().hex[:8])
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    _enable_improvement_consent(client, created, headers)
    names = [
        "ai_suggestion_accepted", "ai_suggestion_corrected", "ai_suggestion_rejected",
        "document_review_corrected", "retrieval_empty", "workflow_started",
        "duplicate_entry_detected", "duplicate_entry_candidate", "repeated_information_requested",
        "history_reexplained", "unnecessary_clarification",
        "manual_reconciliation_required", "context_reuse_succeeded",
        "context_reuse_failed",
    ]
    events = [{
        "idempotency_key": uuid.uuid4().hex,
        "event_name": name,
        "workflow": (
            "documents" if name == "document_review_corrected"
            else "companion" if name in {
                "repeated_information_requested", "history_reexplained",
                "unnecessary_clarification", "manual_reconciliation_required",
                "context_reuse_succeeded", "context_reuse_failed",
            }
            else "daily_care"
        ),
        "outcome": "partial" if name in {
            "ai_suggestion_corrected", "ai_suggestion_rejected", "document_review_corrected",
            "retrieval_empty", "duplicate_entry_detected", "duplicate_entry_candidate", "repeated_information_requested",
            "history_reexplained", "unnecessary_clarification", "manual_reconciliation_required",
            "context_reuse_failed",
        } else "success" if name in {"ai_suggestion_accepted", "context_reuse_succeeded"} else "neutral",
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "properties": {
            "stage": "caregiver_review",
            **({"correction_kind": "caregiver_correction"} if name in {"ai_suggestion_corrected", "document_review_corrected"} else {}),
            **({"reuse_result": "matched"} if name == "context_reuse_succeeded" else {"reuse_result": "not_found"} if name == "context_reuse_failed" else {}),
            **({"detection_scope": "same_component_session"} if name in {"duplicate_entry_detected", "duplicate_entry_candidate"} else {}),
            **({"response_latency_ms": 1250 if name == "context_reuse_succeeded" else 3000} if name in {"context_reuse_succeeded", "context_reuse_failed"} else {}),
        },
    } for name in names]
    events.extend({
        "idempotency_key": uuid.uuid4().hex,
        "event_name": "duplicate_entry_candidate",
        "workflow": "daily_care",
        "outcome": "partial",
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "properties": {"detection_scope": "same_component_session"},
    } for _ in range(3))
    response = client.post("/api/v1/learning/usage-events", headers=headers, json={"events": events})
    assert response.status_code == 200, response.text
    assert response.json() == {"accepted": len(events), "duplicates": 0}
    with SessionLocal() as db:
        successful_reuse = db.query(ProductUsageEvent).filter_by(
            person_id=created["person"]["id"],
            caregiver_id=created["caregiver"]["id"],
            event_name="context_reuse_succeeded",
        ).one()
        failed_reuse = db.query(ProductUsageEvent).filter_by(
            person_id=created["person"]["id"],
            caregiver_id=created["caregiver"]["id"],
            event_name="context_reuse_failed",
        ).one()
        assert successful_reuse.properties["response_latency_ms"] == 1250
        assert failed_reuse.properties["response_latency_ms"] == 3000
        assert db.query(LearningSignal).filter_by(
            person_id=created["person"]["id"],
            caregiver_id=created["caregiver"]["id"],
            signal_type="duplicate_entry_candidate",
        ).count() == 0

    invalid_event_type = {
        "idempotency_key": uuid.uuid4().hex,
        "event_name": "duplicate_entry_candidate",
        "workflow": "daily_care",
        "outcome": "partial",
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "properties": {"response_latency_ms": 1200},
    }
    rejected_wrong_event = client.post(
        "/api/v1/learning/usage-events", headers=headers, json={"events": [invalid_event_type]},
    )
    assert rejected_wrong_event.status_code == 422

    wrong_workflow = {
        **invalid_event_type,
        "idempotency_key": uuid.uuid4().hex,
        "event_name": "context_reuse_succeeded",
        "workflow": "daily_care",
        "outcome": "success",
        "properties": {"response_latency_ms": 1200},
    }
    rejected_wrong_workflow = client.post(
        "/api/v1/learning/usage-events", headers=headers, json={"events": [wrong_workflow]},
    )
    assert rejected_wrong_workflow.status_code == 422

    invalid_duration = {
        **invalid_event_type,
        "idempotency_key": uuid.uuid4().hex,
        "event_name": "context_reuse_succeeded",
        "properties": {"response_latency_ms": 1800001},
    }
    rejected_duration = client.post(
        "/api/v1/learning/usage-events", headers=headers, json={"events": [invalid_duration]},
    )
    assert rejected_duration.status_code == 422
