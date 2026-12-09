"""PostgreSQL integration tests: learning retention, unattended aggregation,
de-identification, reviewer authorization/audit and the experiment lifecycle.

Requires a migrated PostgreSQL DATABASE_URL (no SQLite fallback, no mocks of the database).
"""
import os
import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import make_url

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="requires migrated PostgreSQL DATABASE_URL")

from app.main import app
from app.core.database import SessionLocal, engine
from app.models.learning_system import (
    LearningAggregate, LearningImprovement, LearningMaintenanceRun, LearningSignal,
    ProductFeedback, ProductUsageEvent, LearningReviewerCredential, LearningChangeExecution,
)
from app.models.improvement_training_example import ImprovementTrainingExample
from app.models.learning_decision import LearningDecision
from app.models.privacy_delivery import AuditLogEvent
from app.services import learning_maintenance as maint
from app.services.learning_maintenance import recompute_learning_aggregates
from app.services.learning_decision_engine import assess_learning_decisions
from app.services.learning_deidentification import screen_feedback_detail

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
SHA = "a" * 40


def _assert_safe_postgres_test_target(url, app_env):
    """Refuse destructive integration tests unless the target is an isolated local test DB."""
    parsed = make_url(url)
    if parsed.get_backend_name() != "postgresql":
        raise ValueError("learning maintenance integration tests require PostgreSQL")
    if app_env != "test":
        raise ValueError("refusing destructive learning tests unless APP_ENV=test")
    database = (parsed.database or "").lower()
    if "test" not in database:
        raise ValueError("refusing destructive learning tests: database name must contain 'test'")
    host = (parsed.host or "").lower()
    if host not in {"localhost", "127.0.0.1", "::1", "postgres"}:
        raise ValueError("refusing destructive learning tests against a non-local PostgreSQL host")


def test_learning_maintenance_suite_refuses_unsafe_database_targets():
    for url, app_env in (
        ("sqlite:///production.db", "test"),
        ("postgresql://user:pass@db.example.com/solenos_test", "test"),
        ("postgresql://user:pass@localhost/solenos", "test"),
        ("postgresql://user:pass@localhost/solenos_test", "production"),
    ):
        with pytest.raises(ValueError):
            _assert_safe_postgres_test_target(url, app_env)


@pytest.fixture(autouse=True)
def clean_learning_tables():
    _assert_safe_postgres_test_target(os.environ["DATABASE_URL"], os.getenv("APP_ENV", ""))
    with SessionLocal() as db:
        for table in ("learning_decisions", "learning_change_executions", "learning_improvements", "learning_aggregates", "learning_signals", "product_feedback",
                      "product_usage_events", "improvement_training_examples", "learning_maintenance_runs", "learning_reviewer_credentials"):
            db.execute(text(f"DELETE FROM {table}"))
        db.commit()
    yield


@pytest.fixture
def reviewer(monkeypatch):
    token = "learning-maintenance-reviewer-" + uuid.uuid4().hex
    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_TOKEN", token)
    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_ID", "ci-maintenance-reviewer")
    return {"X-SolenOS-Learning-Reviewer-Token": token}


def _participant(client, consent=True):
    r = client.post("/api/v1/sessions/anonymous", json={"name": "Maint " + uuid.uuid4().hex[:8], "caregiver_name": "Pilot caregiver"})
    assert r.status_code == 201, r.text
    created = r.json()
    headers = {"Authorization": f"Bearer {created['access_token']}"}
    if consent:
        r = client.post("/api/v1/consent", headers=headers, json={
            "person_id": created["person"]["id"], "caregiver_id": created["caregiver"]["id"],
            "medical_disclaimer_acknowledged": True, "privacy_model_acknowledged": True,
            "multi_caregiver_acknowledged": True, "no_advertising_acknowledged": True,
            "data_improvement_consent": True, "accepted_terms_version": "2026-10"})
        assert r.status_code == 200, r.text
    return created, headers


def _insert_event(db, created, received_at, workflow="documents", name="api_write_failed", occurred_at=None):
    db.add(ProductUsageEvent(
        person_id=created["person"]["id"], caregiver_id=created["caregiver"]["id"],
        idempotency_key=uuid.uuid4().hex, event_name=name, workflow=workflow, outcome="failure",
        properties={}, occurred_at=occurred_at or received_at, received_at=received_at))


def _fast_policy(**kw):
    return maint.RetentionPolicy(**kw).validate()


def test_run_all_maintenance_blocks_before_touching_database_when_runtime_gate_fails(monkeypatch):
    monkeypatch.setattr(maint, "maintenance_runtime_ready", lambda: False)

    def forbidden_run(*args, **kwargs):
        raise AssertionError("maintenance job must not execute before activation gates pass")

    monkeypatch.setattr(maint, "run_maintenance_job", forbidden_run)
    results = maint.run_all_maintenance(trigger="preflight-regression", enforce_activation=True)

    assert [result["status"] for result in results] == [
        "blocked_not_ready", "skipped_retention_not_complete",
    ]


@pytest.mark.parametrize("retention_status", ["failed", "skipped_locked"])
def test_run_all_maintenance_blocks_aggregation_until_retention_succeeds(monkeypatch, retention_status):
    calls = []

    def fake_run(job, *, trigger="scheduler", policy=None, enforce_activation=False):
        calls.append(job)
        return {"job": job, "status": retention_status, "counts": {}}

    monkeypatch.setattr(maint, "run_maintenance_job", fake_run)
    results = maint.run_all_maintenance(trigger="regression")

    assert calls == ["retention"]
    assert results[0]["status"] == retention_status
    assert results[1] == {
        "job": "aggregation",
        "status": "skipped_retention_not_complete",
        "counts": {},
        "reason": "retention_not_succeeded",
    }


def test_run_all_maintenance_runs_aggregation_after_successful_retention(monkeypatch):
    calls = []

    def fake_run(job, *, trigger="scheduler", policy=None, enforce_activation=False):
        calls.append(job)
        return {"job": job, "status": "succeeded", "counts": {}}

    monkeypatch.setattr(maint, "run_maintenance_job", fake_run)
    results = maint.run_all_maintenance(trigger="regression")

    assert calls == ["retention", "aggregation"]
    assert [result["status"] for result in results] == ["succeeded", "succeeded"]


@pytest.mark.parametrize("job", ["retention", "aggregation"])
def test_job_rechecks_activation_under_lock_before_writing_a_run(monkeypatch, job):
    monkeypatch.setattr(maint, "maintenance_runtime_ready", lambda: False)
    monkeypatch.setattr(maint, "aggregation_runtime_ready", lambda: False)
    with SessionLocal() as db:
        before = db.query(LearningMaintenanceRun).count()
    result = maint.run_maintenance_job(job, trigger="activation-race-regression", enforce_activation=True)
    with SessionLocal() as db:
        after = db.query(LearningMaintenanceRun).count()
    assert result["status"] == "blocked_not_ready"
    assert before == after


# ---------------- retention ----------------

def test_retention_boundaries_are_exact_and_rerun_is_idempotent():
    client = TestClient(app)
    created, _ = _participant(client)
    policy = _fast_policy()
    cutoff = NOW - timedelta(days=policy.usage_events_days)
    with SessionLocal() as db:
        _insert_event(db, created, cutoff - timedelta(seconds=1))  # expired
        _insert_event(db, created, cutoff)                         # exactly at the cutoff: kept (strictly older purged)
        _insert_event(db, created, cutoff + timedelta(seconds=1))  # kept
        db.commit()
    first = maint.purge_expired_learning_data(policy, NOW)
    assert first["usage_events"] == 1
    again = maint.purge_expired_learning_data(policy, NOW)
    assert all(v == 0 for v in again.values()), again
    with SessionLocal() as db:
        assert db.query(ProductUsageEvent).count() == 2


def test_signal_evidence_events_outlive_live_signals_and_expire_after_them():
    client = TestClient(app)
    policy = _fast_policy()
    assert policy.usage_events_days >= policy.signals_days + maint.RECURRENCE_WINDOW_DAYS
    pairs = []
    for suffix in ("live", "expired"):
        created, _ = _participant(client)
        signal_age = policy.signals_days if suffix == "live" else policy.signals_days + 1
        signal_at = NOW - timedelta(days=signal_age)
        evidence_at = signal_at - timedelta(days=maint.RECURRENCE_WINDOW_DAYS)
        with SessionLocal() as db:
            _insert_event(db, created, evidence_at, occurred_at=evidence_at)
            db.flush()
            event = db.query(ProductUsageEvent).filter_by(
                person_id=created["person"]["id"],
                caregiver_id=created["caregiver"]["id"],
            ).one()
            signal = LearningSignal(
                person_id=created["person"]["id"],
                caregiver_id=created["caregiver"]["id"],
                signal_type="validation_failed",
                workflow="daily_care",
                fingerprint=uuid.uuid4().hex * 2,
                evidence_count=1,
                confidence=0.0,
                evidence_event_ids=[event.id],
                status="needs_review",
                created_at=signal_at,
            )
            db.add(signal)
            db.commit()
            pairs.append((created["person"]["id"], event.id, signal.id))

    counts = maint.purge_expired_learning_data(policy, NOW)
    assert counts["signals"] == 1
    assert counts["usage_events"] == 1
    with SessionLocal() as db:
        live_person, live_event, live_signal = pairs[0]
        expired_person, expired_event, expired_signal = pairs[1]
        assert db.query(LearningSignal).filter_by(id=live_signal).count() == 1
        assert db.query(ProductUsageEvent).filter_by(id=live_event).count() == 1
        assert db.query(LearningSignal).filter_by(id=expired_signal).count() == 0
        assert db.query(ProductUsageEvent).filter_by(id=expired_event).count() == 0


def test_feedback_detail_is_scrubbed_before_rows_expire_and_training_examples_expire():
    client = TestClient(app)
    created, _ = _participant(client)
    policy = _fast_policy()
    pid, cid = created["person"]["id"], created["caregiver"]["id"]
    with SessionLocal() as db:
        old = NOW - timedelta(days=policy.feedback_detail_days, seconds=1)
        young = NOW - timedelta(days=policy.feedback_detail_days) + timedelta(seconds=1)
        expired = NOW - timedelta(days=policy.feedback_rows_days, seconds=1)
        db.add_all([
            ProductFeedback(person_id=pid, caregiver_id=cid, category="confusing", detail="old detail", resolution_note="old note", created_at=old),
            ProductFeedback(person_id=pid, caregiver_id=cid, category="confusing", detail="young detail", created_at=young),
            ProductFeedback(person_id=pid, caregiver_id=cid, category="other", detail="gone", created_at=expired),
            ImprovementTrainingExample(person_id=pid, caregiver_id=cid, category="x", sample_text="s", consent_version="v",
                consented_at=expired, created_at=expired),
        ])
        db.commit()
    counts = maint.purge_expired_learning_data(policy, NOW)
    assert counts["feedback_rows"] == 1 and counts["training_examples"] == 1
    assert counts["feedback_detail_scrubbed"] >= 1
    with SessionLocal() as db:
        rows = {r.detail is None for r in db.query(ProductFeedback).all()}
        assert db.query(ProductFeedback).count() == 2
        assert db.query(ProductFeedback).filter(ProductFeedback.detail == "young detail").count() == 1
        assert db.query(ProductFeedback).filter(ProductFeedback.resolution_note.isnot(None)).count() == 0
        assert db.query(ImprovementTrainingExample).count() == 0


def test_retention_policy_rejects_unsafe_windows(monkeypatch):
    with pytest.raises(ValueError):
        maint.RetentionPolicy(usage_events_days=30).validate()  # must exceed aggregation window
    with pytest.raises(ValueError):
        maint.RetentionPolicy(usage_events_days=89).validate()  # signals retain 60d plus 30d source evidence
    assert maint.RetentionPolicy().usage_events_days >= (
        maint.RetentionPolicy().signals_days + maint.RECURRENCE_WINDOW_DAYS
    )
    with pytest.raises(ValueError):
        maint.RetentionPolicy(feedback_detail_days=100, feedback_rows_days=50).validate()
    monkeypatch.setenv("SOLENOS_LEARNING_RETAIN_USAGE_DAYS", "abc")
    with pytest.raises(ValueError):
        maint.RetentionPolicy.from_env()


def test_concurrent_purges_do_not_double_delete_or_fail():
    client = TestClient(app)
    created, _ = _participant(client)
    policy = _fast_policy(batch_size=7, max_batches=100)
    old = NOW - timedelta(days=policy.usage_events_days + 5)
    with SessionLocal() as db:
        for i in range(60):
            _insert_event(db, created, old - timedelta(seconds=i))
        db.commit()
    results, errors = [], []
    barrier = threading.Barrier(4)

    def worker():
        try:
            barrier.wait()
            results.append(maint.purge_expired_learning_data(policy, NOW)["usage_events"])
        except Exception as exc:  # pragma: no cover - failure path asserted below
            errors.append(repr(exc))
    threads = [threading.Thread(target=worker) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors, errors
    assert sum(results) == 60
    with SessionLocal() as db:
        assert db.query(ProductUsageEvent).count() == 0


def test_purge_skips_rows_locked_by_an_in_flight_consent_withdrawal():
    client = TestClient(app)
    created, _ = _participant(client)
    policy = _fast_policy()
    old = NOW - timedelta(days=policy.usage_events_days + 1)
    with SessionLocal() as db:
        _insert_event(db, created, old)
        db.commit()
    holder = SessionLocal()
    try:
        holder.execute(text("SELECT id FROM product_usage_events FOR UPDATE"))
        assert maint.purge_expired_learning_data(policy, NOW)["usage_events"] == 0  # does not block or delete
    finally:
        holder.rollback()
        holder.close()
    assert maint.purge_expired_learning_data(policy, NOW)["usage_events"] == 1


def test_withdrawal_then_purge_leaves_care_tables_untouched_and_counts_only_in_audit():
    client = TestClient(app)
    created, headers = _participant(client)
    care_tables = _care_table_counts()
    with SessionLocal() as db:
        _insert_event(db, created, NOW - timedelta(days=400))
        db.commit()
    r = client.post("/api/v1/consent", headers=headers, json={
        "action": "revoke", "person_id": created["person"]["id"], "caregiver_id": created["caregiver"]["id"]})
    assert r.status_code == 200, r.text
    result = maint.run_maintenance_job("retention", trigger="test")
    assert result["status"] == "succeeded"
    care_after = _care_table_counts()
    for table, count in care_tables.items():
        assert care_after[table] >= count, table  # maintenance never deletes care data
    with SessionLocal() as db:
        audit = db.query(AuditLogEvent).filter(AuditLogEvent.action == "learning.maintenance.succeeded").order_by(AuditLogEvent.occurred_at.desc()).first()
        blob = str(audit.record_metadata)
        assert created["person"]["id"] not in blob and created["caregiver"]["id"] not in blob
        assert audit.person_id is None and audit.caregiver_id is None


def _care_table_counts():
    with engine.connect() as conn:
        names = [r[0] for r in conn.execute(text(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='public' "
            "AND (table_name LIKE 'care\\_%' OR table_name IN ('persons','caregivers'))"))]
        return {n: conn.execute(text(f'SELECT count(*) FROM "{n}"')).scalar() for n in names}


# ---------------- singleton / audit / fail-closed ----------------

def test_second_replica_skips_while_lock_is_held_and_runs_are_audited():
    with engine.connect() as holder:
        assert holder.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": maint._LOCK_KEYS["aggregation"]}).scalar()
        holder.commit()
        skipped = maint.run_maintenance_job("aggregation", trigger="test")
        assert skipped["status"] == "skipped_locked"
        holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": maint._LOCK_KEYS["aggregation"]})
        holder.commit()
    ok = maint.run_maintenance_job("aggregation", trigger="test")
    assert ok["status"] == "succeeded"
    with SessionLocal() as db:
        runs = db.query(LearningMaintenanceRun).filter_by(job="aggregation").all()
        assert len(runs) == 1 and runs[0].status == "succeeded" and runs[0].finished_at is not None


def test_failed_run_fails_closed_and_is_recorded(monkeypatch):
    def boom(db, now=None):
        raise RuntimeError("synthetic failure")
    monkeypatch.setattr(maint, "recompute_learning_aggregates", boom)
    result = maint.run_maintenance_job("aggregation", trigger="test")
    assert result["status"] == "failed" and result["error_type"] == "RuntimeError"
    with SessionLocal() as db:
        run = db.query(LearningMaintenanceRun).filter_by(job="aggregation").one()
        assert run.status == "failed" and run.error_type == "RuntimeError"
        assert db.query(LearningAggregate).count() == 0
    # Lock was released: a later run can proceed.
    monkeypatch.undo()
    assert maint.run_maintenance_job("aggregation", trigger="test")["status"] == "succeeded"


# ---------------- aggregation, k-anonymity, invalidation ----------------

def _seed_people(client, n, workflow="handoffs", name="handoff_shared"):
    people = [_participant(client) for _ in range(n)]
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        for created, _ in people:
            _insert_event(db, created, now, workflow=workflow, name=name)
        db.commit()
    return people


def test_k_anonymity_boundary_and_idempotent_recomputation():
    client = TestClient(app)
    _seed_people(client, 4)
    assert maint.run_maintenance_job("aggregation", trigger="test")["counts"]["aggregates_written"] == 0
    with SessionLocal() as db:
        assert db.query(LearningAggregate).count() == 0
    fifth, _ = _participant(client)
    with SessionLocal() as db:
        _insert_event(db, fifth, datetime.now(timezone.utc), workflow="handoffs", name="handoff_shared")
        db.commit()
    first = maint.run_maintenance_job("aggregation", trigger="test")
    assert first["counts"]["aggregates_written"] == 1
    second = maint.run_maintenance_job("aggregation", trigger="test")
    assert second["counts"]["aggregates_written"] == 1
    with SessionLocal() as db:
        agg = db.query(LearningAggregate).one()  # same fingerprint: updated in place, not duplicated
        assert agg.distinct_people == 5 and agg.event_count == 5 and agg.minimum_subject_threshold == 5


def test_withdrawal_invalidates_stale_proposal_and_drops_aggregate_below_k(reviewer):
    client = TestClient(app)
    people = _seed_people(client, 5)
    assert maint.run_maintenance_job("aggregation", trigger="test")["status"] == "succeeded"
    with SessionLocal() as db:
        aggregate_id = db.query(LearningAggregate).one().id
    created = client.post("/api/v1/learning/reviewer/improvements", headers=reviewer, json=_proposal(aggregate_id))
    assert created.status_code == 201, created.text
    created_person, headers = people[0]
    r = client.post("/api/v1/consent", headers=headers, json={
        "action": "revoke", "person_id": created_person["person"]["id"], "caregiver_id": created_person["caregiver"]["id"]})
    assert r.status_code == 200, r.text
    with SessionLocal() as db:
        assert db.query(LearningAggregate).count() == 0       # 4 people < k
        assert db.query(LearningImprovement).count() == 0     # proposal invalidated with it
        assert db.query(AuditLogEvent).filter_by(action="learning.improvements_invalidated").count() >= 1


def test_same_counts_with_changed_subject_membership_invalidates_proposal():
    client = TestClient(app)
    people = _seed_people(client, 5)
    replacement, _ = _participant(client)

    assert maint.run_maintenance_job("aggregation", trigger="test")["status"] == "succeeded"
    with SessionLocal() as db:
        aggregate = db.query(LearningAggregate).one()
        original_digest = aggregate.subject_population_digest
        assert original_digest
        aggregate.status = "verified"
        proposal = LearningImprovement(
            aggregate_id=aggregate.id,
            title="Population integrity regression",
            hypothesis="A replacement subject must invalidate old evidence.",
            reviewer_id="ci-reviewer",
            baseline_metrics={"failure_rate": 10},
        )
        db.add(proposal)
        db.commit()
        original_window_end = aggregate.window_end
        removed_person_id = people[0][0]["person"]["id"]

    # Replace one subject with another while preserving event_count and k=5.
    with SessionLocal() as db:
        deleted = db.query(ProductUsageEvent).filter_by(person_id=removed_person_id).delete()
        assert deleted == 1
        _insert_event(
            db, replacement, original_window_end,
            workflow="handoffs", name="handoff_shared", occurred_at=original_window_end,
        )
        db.commit()

    result = maint.run_maintenance_job("aggregation", trigger="test")
    assert result["status"] == "succeeded"
    with SessionLocal() as db:
        aggregate = db.query(LearningAggregate).one()
        assert aggregate.event_count == 5
        assert aggregate.distinct_people == 5
        assert aggregate.subject_population_digest != original_digest
        assert aggregate.status == "needs_review"
        assert db.query(LearningImprovement).count() == 0


def test_aggregation_never_reads_free_text_feedback(reviewer):
    client = TestClient(app)
    people = [_participant(client) for _ in range(5)]
    for _, headers in people:
        r = client.post("/api/v1/learning/feedback", headers=headers, json={"category": "confusing", "workflow": "documents", "detail": "Hard to find the save button"})
        assert r.status_code == 201, r.text
    assert maint.run_maintenance_job("aggregation", trigger="test")["counts"]["aggregates_written"] == 1
    listed = client.get("/api/v1/learning/reviewer/aggregates", headers=reviewer).text
    assert "save button" not in listed and "person_id" not in listed


# ---------------- de-identification ----------------

REJECTED = [
    "Mum takes 500mg metformin twice daily",
    "She was diagnosed with Alzheimer's last year",
    "m e t f o r m i n in the morning",
    "d1abetes medication was missing",
    "ａｍｌｏｄｉｐｉｎｅ was not listed",            # full-width Unicode
    "a\u200bmlodipine was not listed",                  # zero-width evasion
    "he's on warfarin and it fell off the list",
    "Pt: 84F hx of CHF, c/o dyspnoea",                  # pasted clinical note
    "line one\nline two\nline three\nline four",        # multiline paste
    "I live at 12 Oak Road",
    "my postcode is SW1A 1AA",
    "Mr Jones fell yesterday",
    "my name is Anna and I was confused",
    "Margaret Thompson cannot use it",
    "appointment on 15 March was wrong",
    "she is 84 years old",
    "NHS number 943 476 5919",
    "MRN A1234567 shows wrong data",
    "blood pressure 150/90 was shown",
    "she was admitted to hospital after the fall",
    "x" * 501,
    "Call me on 07700 900123",
    "the rare condition huntington's disease was not found",
]
ACCEPTED = [
    "The document review screen was difficult to understand.",
    "Too many questions during daily care",
    "The Daily Care page is slow to load",
]


@pytest.mark.parametrize("text_value", REJECTED)
def test_risky_feedback_text_is_rejected_with_reason_codes_only(text_value):
    result = screen_feedback_detail(text_value)
    assert result.accepted is False and result.text is None and result.reason_codes
    assert all(code.replace("_", "").isalpha() for code in result.reason_codes)


@pytest.mark.parametrize("text_value", ACCEPTED)
def test_ordinary_usability_feedback_is_accepted(text_value):
    assert screen_feedback_detail(text_value).accepted is True


def test_numeric_dates_and_emails_are_redacted_in_otherwise_acceptable_text():
    out = screen_feedback_detail("Hard to use. Write to a@b.example on 2026-05-31.")
    assert out.accepted and "2026-05-31" not in out.text and "a@b.example" not in out.text


def test_email_is_redacted_and_rejected_feedback_is_never_stored():
    assert screen_feedback_detail("Hard to use, write to a@b.example").text == "Hard to use, write to [redacted email]"
    client = TestClient(app)
    created, headers = _participant(client)
    bad = client.post("/api/v1/learning/feedback", headers=headers, json={"category": "confusing", "detail": "Mum takes 500mg metformin"})
    assert bad.status_code == 422
    body = bad.json()["detail"]
    assert "not saved" in body and "medication" in body and "metformin" not in body
    structured = client.post("/api/v1/learning/feedback", headers=headers, json={"category": "confusing", "rating": 2})
    assert structured.status_code == 201
    with SessionLocal() as db:
        rows = db.query(ProductFeedback).all()
        assert len(rows) == 1 and rows[0].detail is None


# ---------------- reviewer authorization and audit ----------------

def test_individual_reviewer_credentials_support_read_only_and_revocation():
    client = TestClient(app)
    read_token = "solenos-reviewer-read-" + uuid.uuid4().hex
    write_token = "solenos-reviewer-write-" + uuid.uuid4().hex
    revoked_token = "solenos-reviewer-revoked-" + uuid.uuid4().hex
    with SessionLocal() as db:
        db.add_all([
            LearningReviewerCredential(
                reviewer_id="auditor-read-only",
                token_hash=hashlib.sha256(read_token.encode()).hexdigest(),
                role="read_only",
                expires_at=datetime.now(timezone.utc) + timedelta(days=30),
            ),
            LearningReviewerCredential(
                reviewer_id="operator-reviewer",
                token_hash=__import__("hashlib").sha256(write_token.encode()).hexdigest(),
                role="reviewer",
                expires_at=datetime.now(timezone.utc) + timedelta(days=30),
            ),
            LearningReviewerCredential(
                reviewer_id="revoked-reviewer",
                token_hash=__import__("hashlib").sha256(revoked_token.encode()).hexdigest(),
                role="reviewer",
                revoked_at=datetime.now(timezone.utc),
            ),
        ])
        db.commit()

    read_headers = {"X-SolenOS-Learning-Reviewer-Token": read_token}
    write_headers = {"X-SolenOS-Learning-Reviewer-Token": write_token}
    revoked_headers = {"X-SolenOS-Learning-Reviewer-Token": revoked_token}
    assert client.get("/api/v1/learning/reviewer/aggregates", headers=read_headers).status_code == 200
    read_profile = client.get("/api/v1/learning/reviewer/profile", headers=read_headers)
    assert read_profile.status_code == 200 and read_profile.json()["role"] == "read_only"
    assert read_profile.json()["reviewer_id"] == "auditor-read-only"
    assert client.post("/api/v1/learning/reviewer/aggregate", headers=read_headers).status_code == 403
    write_profile = client.get("/api/v1/learning/reviewer/profile", headers=write_headers)
    assert write_profile.status_code == 200 and write_profile.json()["role"] == "reviewer"
    assert client.post("/api/v1/learning/reviewer/aggregate", headers=write_headers).status_code == 200
    assert client.get("/api/v1/learning/reviewer/aggregates", headers=revoked_headers).status_code == 401


def test_reviewer_endpoints_require_credentials_and_are_audited(reviewer, monkeypatch):
    client = TestClient(app)
    for path in ("/aggregates", "/improvements", "/signals", "/feedback"):
        assert client.get(f"/api/v1/learning/reviewer{path}").status_code == 401
        assert client.get(f"/api/v1/learning/reviewer{path}", headers={"X-SolenOS-Learning-Reviewer-Token": "wrong" * 10}).status_code == 401
    # A caregiver bearer token is not a reviewer credential.
    _, caregiver_headers = _participant(client)
    assert client.get("/api/v1/learning/reviewer/aggregates", headers=caregiver_headers).status_code == 401
    with SessionLocal() as db:
        before = db.query(AuditLogEvent).filter_by(action="learning.aggregates_accessed", actor_id="ci-maintenance-reviewer").count()
    ok = client.get("/api/v1/learning/reviewer/aggregates", headers=reviewer)
    assert ok.status_code == 200
    with SessionLocal() as db:
        assert db.query(AuditLogEvent).filter_by(action="learning.aggregates_accessed", actor_id="ci-maintenance-reviewer").count() == before + 1
    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_TOKEN", "short")
    assert client.get("/api/v1/learning/reviewer/aggregates", headers={"X-SolenOS-Learning-Reviewer-Token": "short"}).status_code == 401


def test_reviewer_resolution_notes_reject_clinical_or_identifying_content(reviewer):
    client = TestClient(app)
    created, caregiver_headers = _participant(client)
    feedback_response = client.post(
        "/api/v1/learning/feedback",
        headers=caregiver_headers,
        json={"category": "confusing", "detail": "The navigation labels are confusing."},
    )
    assert feedback_response.status_code == 201, feedback_response.text
    feedback_id = feedback_response.json()["id"]

    rejected = client.patch(
        f"/api/v1/learning/reviewer/feedback/{feedback_id}",
        headers=reviewer,
        json={"status": "resolved", "resolution_note": "The person was diagnosed with dementia."},
    )
    assert rejected.status_code == 422
    with SessionLocal() as db:
        feedback = db.query(ProductFeedback).filter_by(id=feedback_id).one()
        assert feedback.status == "received"
        assert feedback.resolution_note is None

    accepted = client.patch(
        f"/api/v1/learning/reviewer/feedback/{feedback_id}",
        headers=reviewer,
        json={"status": "resolved", "resolution_note": "Navigation labels were clarified in the review."},
    )
    assert accepted.status_code == 200, accepted.text
    with SessionLocal() as db:
        feedback = db.query(ProductFeedback).filter_by(id=feedback_id).one()
        assert feedback.status == "resolved"
        assert feedback.resolution_note == "Navigation labels were clarified in the review."

    signal = LearningSignal(
        person_id=created["person"]["id"],
        caregiver_id=created["caregiver"]["id"],
        signal_type="validation_failed",
        workflow="daily_care",
        fingerprint=uuid.uuid4().hex,
        evidence_count=3,
        confidence=0.0,
        evidence_event_ids=[],
        status="needs_review",
    )
    with SessionLocal() as db:
        db.add(signal)
        db.commit()
        signal_id = signal.id
    signal_rejected = client.patch(
        f"/api/v1/learning/reviewer/signals/{signal_id}",
        headers=reviewer,
        json={"status": "resolved", "resolution_note": "The patient takes 10mg of medication."},
    )
    assert signal_rejected.status_code == 422
    with SessionLocal() as db:
        saved_signal = db.query(LearningSignal).filter_by(id=signal_id).one()
        assert saved_signal.status == "needs_review"
        assert saved_signal.resolution_note is None


# ---------------- experiment lifecycle ----------------

def _proposal(aggregate_id, **overrides):
    start = datetime.now(timezone.utc) - timedelta(hours=1)
    body = {
        "aggregate_id": aggregate_id, "title": "Reduce handoff failures",
        "hypothesis": "Better retry handling reduces repeated handoff failures.",
        "success_criteria": {"failure_rate_reduction_pct": 20}, "baseline_metrics": {"failure_rate_pct": 12},
        "owner": "product-owner", "test_window_start": start.isoformat(),
        "test_window_end": (start + timedelta(days=14)).isoformat(),
        "cohort": {"eligibility": "consented_pilot_caregivers", "min_people": 5},
        "guardrails": {"save_failure_rate_pct": 5}, "stop_conditions": {"error_rate_pct": 15},
        "evaluation_plan": {"artifact": "ci_workflow_run", "method": "before_after"},
    }
    body.update(overrides)
    return body


def _evidence(**overrides):
    ev = {"repository": "getmycareos-star/SolenOS_backend", "commit_sha": SHA, "workflow_name": "Backend tests — main validation",
          "workflow_run_id": 123456789, "run_conclusion": "success",
          "completed_at": datetime.now(timezone.utc).isoformat(),
          "tests": [{"test_id": "backend/tests/test_learning_maintenance_postgres.py::test_experiment_lifecycle", "outcome": "passed"}]}
    ev.update(overrides)
    return ev


def test_experiment_lifecycle_invariants_and_audit(reviewer, monkeypatch):
    from app.api import learning_system
    verification_calls = []

    def fake_github_verification(evidence, required):
        verification_calls.append(evidence.workflow_run_id)
        return {
            "verified": True, "repository": evidence.repository,
            "workflow_name": evidence.workflow_name, "workflow_run_id": evidence.workflow_run_id,
            "commit_sha": evidence.commit_sha, "completed_at": evidence.completed_at.isoformat(),
            "verified_test_count": len(required), "verified_test_ids": required,
        }

    monkeypatch.setattr(learning_system, "verify_github_actions_evidence", fake_github_verification)
    client = TestClient(app)
    _seed_people(client, 5)
    maint.run_maintenance_job("aggregation", trigger="test")
    with SessionLocal() as db:
        aggregate_id = db.query(LearningAggregate).one().id
    base = "/api/v1/learning/reviewer/improvements"

    # Reviewer-authored narratives and metric labels cannot turn governance rows into clinical notes.
    unsafe_hypothesis = client.post(
        base, headers=reviewer,
        json=_proposal(aggregate_id, hypothesis="The person was diagnosed with dementia and needs more help."),
    )
    assert unsafe_hypothesis.status_code == 422
    unsafe_metric = client.post(
        base, headers=reviewer,
        json=_proposal(aggregate_id, baseline_metrics={"case_note": "The patient takes 10mg of medication."}),
    )
    assert unsafe_metric.status_code == 422

    invalid_thresholds = client.post(
        base, headers=reviewer,
        json=_proposal(aggregate_id, guardrails={"save_failure_rate_pct": "low"},
                       stop_conditions={"error_rate_pct": "high"}),
    )
    assert invalid_thresholds.status_code == 201
    assert set(invalid_thresholds.json()["design_gaps"]) == {"guardrails_numeric", "stop_conditions_numeric"}
    assert client.patch(
        f"{base}/{invalid_thresholds.json()['id']}", headers=reviewer,
        json={"status": "approved"},
    ).status_code == 422

    # An incomplete design cannot be approved.
    incomplete = client.post(base, headers=reviewer, json=_proposal(aggregate_id, owner=None, guardrails={}))
    assert incomplete.status_code == 201
    assert set(incomplete.json()["design_gaps"]) == {"owner", "guardrails"}
    blocked = client.patch(f"{base}/{incomplete.json()['id']}", headers=reviewer, json={"status": "approved"})
    assert blocked.status_code == 422 and all(g in blocked.json()["detail"] for g in ("owner", "guardrails"))
    # Missing designs can be completed while proposed, and the baseline hash is stable.
    fixed = client.patch(f"{base}/{incomplete.json()['id']}/design", headers=reviewer, json={"owner": "owner-a", "guardrails": {"save_failure_rate_pct": 5}})
    assert fixed.status_code == 200 and fixed.json()["design_gaps"] == []

    created = client.post(base, headers=reviewer, json=_proposal(aggregate_id))
    pid = created.json()["id"]
    baseline_hash = created.json()["baseline_sha256"]
    assert len(baseline_hash) == 64 and created.json()["design_gaps"] == []
    # Illegal jumps.
    assert client.patch(f"{base}/{pid}", headers=reviewer, json={"status": "testing"}).status_code == 409
    assert client.patch(f"{base}/{pid}", headers=reviewer, json={"status": "verified"}).status_code == 409
    approved = client.patch(f"{base}/{pid}", headers=reviewer, json={"status": "approved"})
    assert approved.status_code == 200, approved.text
    # Design is frozen after approval.
    assert client.patch(f"{base}/{pid}/design", headers=reviewer, json={"owner": "someone-else"}).status_code == 409
    assert client.patch(f"{base}/{pid}", headers=reviewer, json={"status": "testing"}).status_code == 200

    metrics = {"save_failure_rate_pct": 3, "error_rate_pct": 4, "failure_rate_pct": 6}
    note = "Measured against the immutable baseline."
    # A passing CI run cannot compensate for an unmet product success criterion.
    unmet_success = client.patch(
        f"{base}/{pid}", headers=reviewer,
        json={"status": "verified", "result_metrics": {**metrics, "failure_rate_pct": 11},
              "verification_note": note, "verification_evidence": _evidence()},
    )
    assert unmet_success.status_code == 409
    assert "Success criteria" in unmet_success.json()["detail"]
    assert verification_calls == []

    # Sensitive reviewer narratives are rejected before the verifier is called.
    unsafe_note = client.patch(
        f"{base}/{pid}", headers=reviewer,
        json={"status": "verified", "result_metrics": metrics,
              "verification_note": "The person was diagnosed with dementia.",
              "verification_evidence": _evidence()},
    )
    assert unsafe_note.status_code == 422
    assert verification_calls == []
    # Free-form artifact strings are not evidence.
    assert client.patch(f"{base}/{pid}", headers=reviewer, json={"status": "verified", "result_metrics": metrics,
        "verification_note": note, "verification_artifact_ref": "trust me"}).status_code == 422
    for bad in (_evidence(commit_sha="main"), _evidence(run_conclusion="failure"), _evidence(tests=[]),
                _evidence(tests=[{"test_id": "x", "outcome": "passed"}]),
                _evidence(tests=[{"test_id": "backend/tests/a.py::t", "outcome": "failed"}]),
                _evidence(repository="someone/else")):
        r = client.patch(f"{base}/{pid}", headers=reviewer, json={"status": "verified", "result_metrics": metrics, "verification_note": note, "verification_evidence": bad})
        assert r.status_code == 422, bad
    # Guardrail breach and stop condition block verification.
    breach = client.patch(f"{base}/{pid}", headers=reviewer, json={"status": "verified", "result_metrics": {**metrics, "save_failure_rate_pct": 9}, "verification_note": note, "verification_evidence": _evidence()})
    assert breach.status_code == 409
    stop = client.patch(f"{base}/{pid}", headers=reviewer, json={"status": "verified", "result_metrics": {**metrics, "error_rate_pct": 16}, "verification_note": note, "verification_evidence": _evidence()})
    assert stop.status_code == 409
    missing_guardrail = client.patch(f"{base}/{pid}", headers=reviewer, json={"status": "verified", "result_metrics": {"failure_rate_pct": 6}, "verification_note": note, "verification_evidence": _evidence()})
    assert missing_guardrail.status_code == 409
    missing_stop_metric = client.patch(
        f"{base}/{pid}", headers=reviewer,
        json={"status": "verified", "result_metrics": {"save_failure_rate_pct": 3, "failure_rate_pct": 6},
              "verification_note": note, "verification_evidence": _evidence()},
    )
    assert missing_stop_metric.status_code == 409

    verified = client.patch(f"{base}/{pid}", headers=reviewer, json={"status": "verified", "result_metrics": metrics, "verification_note": note, "verification_evidence": _evidence()})
    assert verified.status_code == 200, verified.text
    assert verification_calls == [123456789]
    assert len(verified.json()["evidence_binding_sha256"]) == 64
    # Terminal state.
    assert client.patch(f"{base}/{pid}", headers=reviewer, json={"status": "rejected"}).status_code == 409
    with SessionLocal() as db:
        row = db.query(LearningImprovement).filter_by(id=pid).one()
        assert row.baseline_sha256 == baseline_hash and row.verification_evidence["commit_sha"] == SHA
        assert row.verification_evidence["github_verification"]["verified"] is True
        assert row.approved_by == "ci-maintenance-reviewer" and row.approved_at is not None
        actions = [a.action for a in db.query(AuditLogEvent).filter_by(target_id=pid).all()]
        assert actions.count("learning.improvement_updated") == 3 and "learning.improvement_proposed" in actions
        # The baseline is immutable at the database level, even for direct SQL.
        with pytest.raises(Exception):
            db.execute(text("UPDATE learning_improvements SET baseline_metrics = '{\"x\": 1}' WHERE id = :i"), {"i": pid})
            db.commit()
        db.rollback()


def test_testing_requires_open_window_and_stale_aggregate_blocks_approval(reviewer):
    client = TestClient(app)
    people = _seed_people(client, 5)
    maint.run_maintenance_job("aggregation", trigger="test")
    with SessionLocal() as db:
        aggregate_id = db.query(LearningAggregate).one().id
    base = "/api/v1/learning/reviewer/improvements"
    future = datetime.now(timezone.utc) + timedelta(days=2)
    pid = client.post(base, headers=reviewer, json=_proposal(aggregate_id, test_window_start=future.isoformat(),
        test_window_end=(future + timedelta(days=7)).isoformat())).json()["id"]
    assert client.patch(f"{base}/{pid}", headers=reviewer, json={"status": "approved"}).status_code == 200
    assert client.patch(f"{base}/{pid}", headers=reviewer, json={"status": "testing"}).status_code == 409
    # Window longer than 90 days is an incomplete design.
    long = client.post(base, headers=reviewer, json=_proposal(aggregate_id, test_window_end=(datetime.now(timezone.utc) + timedelta(days=200)).isoformat()))
    assert "test_window" in long.json()["design_gaps"]
    # Evidence population shifts under an approved proposal: withdrawal invalidates it entirely.
    created, headers = people[1]
    client.post("/api/v1/consent", headers=headers, json={"action": "revoke", "person_id": created["person"]["id"], "caregiver_id": created["caregiver"]["id"]})
    assert client.patch(f"{base}/{pid}", headers=reviewer, json={"status": "testing"}).status_code == 404


def test_product_learning_maintenance_does_not_mutate_care_record_tables():
    client = TestClient(app)
    _seed_people(client, 5)
    before = _care_table_counts()
    maint.run_maintenance_job("retention", trigger="test")
    maint.run_maintenance_job("aggregation", trigger="test")
    assert _care_table_counts() == before


def test_verified_improvement_requires_separate_execution_and_release_governance(monkeypatch, reviewer):
    from app.api import learning_system

    client = TestClient(app)
    test_node = "backend/tests/test_learning_maintenance_postgres.py::test_verified_improvement_requires_separate_execution_and_release_governance"
    with SessionLocal() as db:
        aggregate = LearningAggregate(
            workflow="documents", event_name="api_write_failed", event_count=8,
            distinct_people=5, minimum_subject_threshold=5, fingerprint=uuid.uuid4().hex,
            window_start=NOW - timedelta(days=7), window_end=NOW,
            status="needs_review",
        )
        db.add(aggregate)
        db.flush()
        improvement = LearningImprovement(
            aggregate_id=aggregate.id, title="Improve document workflow reliability",
            hypothesis="A bounded retry correction will reduce repeated save failures.",
            status="verified", success_criteria={"failure_rate_reduction_pct": 20},
            baseline_metrics={"failure_rate_pct": 12, "source_event_count": 8, "source_distinct_people": 5},
            result_metrics={"failure_rate_pct": 4}, reviewer_id="ci-maintenance-reviewer",
            verification_note="Verified in PostgreSQL regression testing.",
            verification_evidence={"commit_sha": SHA, "github_verification": {"verified": True}, "tests": [{"test_id": test_node, "outcome": "passed"}]},
            baseline_sha256="b" * 64, verified_at=NOW,
        )
        db.add(improvement)
        db.commit()
        improvement_id = improvement.id

    base = f"/api/v1/learning/reviewer/improvements/{improvement_id}"
    plan = {
        "change_class": "software",
        "root_cause_summary": "The save retry boundary loses the original idempotency context.",
        "affected_components": ["backend/app/api/document_lifecycle.py"],
        "implementation_spec": "Preserve the idempotency context across bounded retry attempts and surface terminal failures.",
        "affected_quality_contracts": ["QG-DOCUMENT-001"],
        "required_test_nodes": [test_node],
        "rollback_plan": "Revert the exact implementation commit and verify document save and retry regression tests.",
    }
    with SessionLocal() as db:
        stored = db.query(LearningImprovement).filter_by(id=improvement_id).one()
        original_evidence = stored.verification_evidence
        stored.verification_evidence = {}
        db.commit()
    missing_verified_evidence = client.post(f"{base}/execution-plan", headers=reviewer, json=plan)
    assert missing_verified_evidence.status_code == 409
    with SessionLocal() as db:
        stored = db.query(LearningImprovement).filter_by(id=improvement_id).one()
        stored.verification_evidence = original_evidence
        db.commit()

    unknown_component = client.post(f"{base}/execution-plan", headers=reviewer, json={
        **plan, "affected_components": ["backend/app/services/not_a_real_component.py"]
    })
    assert unknown_component.status_code == 422
    unknown_contract = client.post(f"{base}/execution-plan", headers=reviewer, json={
        **plan, "affected_quality_contracts": ["QG-NOT-A-REAL-CONTRACT"]
    })
    assert unknown_contract.status_code == 422

    created = client.post(f"{base}/execution-plan", headers=reviewer, json=plan)
    assert created.status_code == 201, created.text
    execution_id = created.json()["id"]

    # A second execution plan is forbidden; no hidden parallel release path exists.
    duplicate = client.post(f"{base}/execution-plan", headers=reviewer, json=plan)
    assert duplicate.status_code == 409

    # Release cannot be authorized before implementation evidence is bound to an exact commit.
    denied = client.post(f"{base}/release-approval", headers=reviewer)
    assert denied.status_code == 409

    evidence = {
        "repository": "getmycareos-star/SolenOS_backend",
        "commit_sha": SHA,
        "workflow_name": "Backend tests — main validation",
        "workflow_run_id": 123456789,
        "run_conclusion": "success",
        "completed_at": NOW.isoformat(),
        "tests": [{"test_id": test_node, "outcome": "passed"}],
    }
    monkeypatch.setattr(
        learning_system, "verify_github_actions_evidence",
        lambda evidence, test_ids: {"verified": True, "commit_sha": evidence.commit_sha},
    )
    implementation = client.post(f"{base}/implementation", headers=reviewer, json={"evidence": evidence})
    assert implementation.status_code == 200, implementation.text
    assert implementation.json()["implementation_commit_sha"] == SHA
    assert implementation.json()["github_verified"] is True

    # The proposer/implementer cannot authorize release.
    self_approval = client.post(f"{base}/release-approval", headers=reviewer)
    assert self_approval.status_code == 409

    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_ID", "independent-release-approver")
    authorized = client.post(f"{base}/release-approval", headers=reviewer)
    assert authorized.status_code == 200, authorized.text
    assert authorized.json()["release_status"] == "authorized"
    assert authorized.json()["deployment_performed"] is False

    premature_rollback = client.patch(f"{base}/rollback", headers=reviewer, json={
        "status": "required", "note": "Post-release regression requires the approved rollback procedure."
    })
    assert premature_rollback.status_code == 409

    same_actor_release_record = client.post(f"{base}/release-record", headers=reviewer, json={
        "commit_sha": SHA, "environment": "production", "deployment_ref": "railway:deployment-same-actor"
    })
    assert same_actor_release_record.status_code == 409
    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_ID", "independent-deployment-operator")
    wrong_commit_release_record = client.post(f"{base}/release-record", headers=reviewer, json={
        "commit_sha": "d" * 40, "environment": "production", "deployment_ref": "railway:deployment-wrong-sha"
    })
    assert wrong_commit_release_record.status_code == 409
    release_record = client.post(f"{base}/release-record", headers=reviewer, json={
        "commit_sha": SHA, "environment": "production", "deployment_ref": "railway:deployment-12345"
    })
    assert release_record.status_code == 200, release_record.text
    assert release_record.json()["deployment_independently_verified"] is False

    required = client.patch(f"{base}/rollback", headers=reviewer, json={
        "status": "required", "note": "Post-release regression requires the approved rollback procedure."
    })
    assert required.status_code == 200, required.text
    assert required.json()["release_status"] == "rollback_required"
    in_progress = client.patch(f"{base}/rollback", headers=reviewer, json={
        "status": "in_progress", "note": "Rollback is being carried out against the recorded implementation commit."
    })
    assert in_progress.status_code == 200, in_progress.text
    missing_rollback_evidence = client.patch(f"{base}/rollback", headers=reviewer, json={
        "status": "verified",
        "note": "Rollback verification evidence confirms the prior behavior is restored.",
    })
    assert missing_rollback_evidence.status_code == 422
    same_actor_rollback = client.patch(f"{base}/rollback", headers=reviewer, json={
        "status": "verified",
        "note": "Rollback verification evidence confirms the prior behavior is restored.",
        "evidence": {**evidence, "commit_sha": "c" * 40, "workflow_run_id": 123456790},
    })
    assert same_actor_rollback.status_code == 409

    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_ID", "independent-rollback-verifier")
    same_commit_rollback = client.patch(f"{base}/rollback", headers=reviewer, json={
        "status": "verified",
        "note": "Rollback verification evidence confirms the prior behavior is restored.",
        "evidence": evidence,
    })
    assert same_commit_rollback.status_code == 409

    rollback_evidence = {
        **evidence,
        "commit_sha": "c" * 40,
        "workflow_run_id": 123456790,
    }
    verified = client.patch(f"{base}/rollback", headers=reviewer, json={
        "status": "verified",
        "note": "Rollback verification evidence confirms the prior behavior is restored.",
        "evidence": rollback_evidence,
    })
    assert verified.status_code == 200, verified.text
    assert verified.json()["release_status"] == "rolled_back"

    detail = client.get(f"{base}/execution-plan", headers=reviewer)
    assert detail.status_code == 200, detail.text
    assert detail.json()["implementation_commit_sha"] == SHA
    assert detail.json()["implementation_evidence"]["github_verification"]["verified"] is True
    assert detail.json()["rollback_verified"] is True
    assert detail.json()["release_status"] == "rolled_back"
    assert detail.json()["rollback_status"] == "verified"
    with SessionLocal() as db:
        row = db.query(LearningChangeExecution).filter_by(id=execution_id).one()
        assert row.release_approved_by == "independent-release-approver"
        assert row.rollback_commit_sha == "c" * 40
        assert row.rollback_evidence["github_verification"]["verified"] is True
        actions = [event.action for event in db.query(AuditLogEvent).filter_by(target_id=execution_id).all()]
        assert "learning.execution_plan_created" in actions
        assert "learning.implementation_evidence_recorded" in actions
        assert "learning.release_authorized" in actions
        assert "learning.rollback_state_changed" in actions



# ---------------- improvement decision layer ----------------

def test_decision_layer_assesses_ranks_and_converts_accepted_decision_to_proposal(reviewer):
    client = TestClient(app)
    _seed_people(client, 7, workflow="documents", name="api_write_failed")
    assert maint.run_maintenance_job("aggregation", trigger="test")["status"] == "succeeded"

    assessed = client.post("/api/v1/learning/decisions/assess", headers=reviewer)
    assert assessed.status_code == 200, assessed.text
    assert assessed.json()["created"] == 0  # scheduled aggregation already created the candidate
    listed = client.get("/api/v1/learning/decisions", headers=reviewer)
    assert listed.status_code == 200, listed.text
    decision = listed.json()["decisions"][0]
    assert decision["priority_score"] > 0
    assert decision["priority_band"] in {"low", "medium", "high", "critical"}
    assert decision["weakness_type"] == "write_reliability"
    assert decision["evidence_quality"] == "limited"
    assert decision["impact_assessment"]["measured_caregiver_impact"] is False
    assert decision["impact_assessment"]["causal_effect_established"] is False
    assert len(decision["strategy_options"]) >= 2
    assert all(option["requires_human_approval"] is True for option in decision["strategy_options"])
    assert "attempt_denominator_missing" in decision["evidence_gaps"]
    assert "population_digest" not in str(decision)

    decision_id = decision["id"]
    disposition = client.patch(
        f"/api/v1/learning/decisions/{decision_id}",
        headers=reviewer,
        json={"status": "accepted", "decision_note": "Prioritize repeated document write failures."},
    )
    assert disposition.status_code == 200, disposition.text
    assert disposition.json()["status"] == "accepted"

    with SessionLocal() as db:
        aggregate = db.query(LearningAggregate).one()
        aggregate_id = aggregate.id
    proposal = client.post(
        f"/api/v1/learning/decisions/{decision_id}/proposal",
        headers=reviewer,
        json=_proposal(aggregate_id),
    )
    assert proposal.status_code == 201, proposal.text
    assert proposal.json()["source_decision_id"] == decision_id
    assert proposal.json()["status"] == "proposed"
    memory = client.get("/api/v1/learning/decisions/memory", headers=reviewer)
    assert memory.status_code == 200, memory.text
    assert len(memory.json()["memory"]) == 1
    assert memory.json()["memory"][0]["outcome_classification"] == "not_yet_verified"
    assert "person_id" not in str(memory.json()) and "caregiver_id" not in str(memory.json())

    with SessionLocal() as db:
        stored = db.query(LearningDecision).filter_by(id=decision_id).one()
        assert stored.status == "proposal_created"
        assert stored.improvement_id == proposal.json()["id"]
        assert db.query(LearningImprovement).filter_by(id=stored.improvement_id).one().status == "proposed"



def test_save_failure_decision_uses_k_anonymous_matched_daily_update_denominator(reviewer):
    client = TestClient(app)
    now = datetime.now(timezone.utc)
    participants = [_participant(client)[0] for _ in range(6)]

    with SessionLocal() as db:
        for index, created in enumerate(participants):
            person_id = created["person"]["id"]
            caregiver_id = created["caregiver"]["id"]
            task_id = f"daily-update-task-{index}"
            shared = {
                "task_key": "record_daily_update",
                "task_instance_id": task_id,
            }
            db.add(ProductUsageEvent(
                person_id=person_id,
                caregiver_id=caregiver_id,
                idempotency_key=uuid.uuid4().hex,
                event_name="workflow_started",
                workflow="daily_care",
                outcome="neutral",
                properties=shared,
                occurred_at=now,
                received_at=now,
            ))
            db.add(ProductUsageEvent(
                person_id=person_id,
                caregiver_id=caregiver_id,
                idempotency_key=uuid.uuid4().hex,
                event_name="save_failed" if index < 5 else "workflow_completed",
                workflow="daily_care",
                outcome="failure" if index < 5 else "success",
                properties=shared,
                occurred_at=now,
                received_at=now,
            ))
        db.commit()

    with SessionLocal() as db:
        recompute_learning_aggregates(db, now=now)
        assessed = assess_learning_decisions(db, now=now)
        db.commit()
    assert assessed["created"] == 1

    listed = client.get("/api/v1/learning/decisions", headers=reviewer)
    assert listed.status_code == 200, listed.text
    decision = listed.json()["decisions"][0]
    snapshot = decision["evidence_snapshot"]
    assert snapshot["event_name"] == "save_failed"
    assert snapshot["attempt_denominator_available"] is True
    assert snapshot["terminal_task_count"] == 6
    assert snapshot["tasks_with_failure"] == 5
    assert snapshot["task_failure_rate_pct"] == 83.33
    assert "attempt_denominator_missing" not in decision["evidence_gaps"]
    assert decision["impact_assessment"]["measured_caregiver_impact"] is False
    assert decision["impact_assessment"]["causal_effect_established"] is False



def test_matched_task_denominators_cover_each_instrumented_workflow_family(reviewer):
    client = TestClient(app)
    now = datetime.now(timezone.utc)
    participants = [_participant(client)[0] for _ in range(6)]
    families = {
        "daily_care": "record_daily_update",
        "documents": "document_upload",
        "appointments": "appointment_action",
        "handoffs": "handoff_action",
        "companion": "companion_action",
    }

    with SessionLocal() as db:
        for workflow, task_key in families.items():
            for index, created in enumerate(participants):
                shared = {
                    "task_key": task_key,
                    "task_instance_id": f"{workflow}-task-{index}",
                }
                start_at = now - timedelta(days=30, minutes=5) if index == 0 else now
                terminal_at = now - timedelta(days=30) + timedelta(minutes=1) if index == 0 else now
                common = {
                    "person_id": created["person"]["id"],
                    "caregiver_id": created["caregiver"]["id"],
                    "properties": shared,
                    "occurred_at": start_at,
                    "received_at": now,
                }
                db.add(ProductUsageEvent(
                    **common,
                    idempotency_key=uuid.uuid4().hex,
                    event_name="workflow_started",
                    workflow=workflow,
                    outcome="neutral",
                ))
                terminal_common = {
                    **common,
                    "properties": {**shared, "task_elapsed_ms": (index + 1) * 1000},
                    "occurred_at": terminal_at,
                }
                db.add(ProductUsageEvent(
                    **terminal_common,
                    idempotency_key=uuid.uuid4().hex,
                    event_name="save_failed" if index < 5 else "workflow_completed",
                    workflow=workflow,
                    outcome="failure" if index < 5 else "success",
                ))
        db.commit()

    with SessionLocal() as db:
        recompute_learning_aggregates(db, now=now)
        assessed = assess_learning_decisions(db, now=now)
        db.commit()
    assert assessed["created"] == len(families)

    listed = client.get("/api/v1/learning/decisions", headers=reviewer)
    assert listed.status_code == 200, listed.text
    decisions = [item for item in listed.json()["decisions"] if item["evidence_snapshot"]["event_name"] == "save_failed"]
    assert len(decisions) == len(families)
    by_workflow = {item["evidence_snapshot"]["workflow"]: item for item in decisions}
    assert set(by_workflow) == set(families)
    for workflow, task_key in families.items():
        snapshot = by_workflow[workflow]["evidence_snapshot"]
        assert snapshot["attempt_denominator_available"] is True
        assert snapshot["task_key"] == task_key
        assert snapshot["terminal_task_count"] == 6
        assert snapshot["tasks_with_failure"] == 5
        assert snapshot["task_failure_rate_pct"] == 83.33
        assert snapshot["attempt_distinct_people"] == 6
        assert snapshot["median_task_elapsed_seconds"] == 3.5
        assert snapshot["elapsed_task_count"] == 6
        assert snapshot["elapsed_measurement"] == "client_wall_clock_elapsed_not_active_effort"


def test_decision_layer_rejects_unsupported_success_events_and_preserves_reviewer_disposition(reviewer):
    client = TestClient(app)
    _seed_people(client, 5, workflow="documents", name="api_write_succeeded")
    assert maint.run_maintenance_job("aggregation", trigger="test")["status"] == "succeeded"
    assessed = client.post("/api/v1/learning/decisions/assess", headers=reviewer)
    assert assessed.status_code == 200, assessed.text
    assert assessed.json()["created"] == 0
    assert client.get("/api/v1/learning/decisions", headers=reviewer).json()["decisions"] == []

    _seed_people(client, 5, workflow="documents", name="api_write_failed")
    assert maint.run_maintenance_job("aggregation", trigger="test")["status"] == "succeeded"
    assessed = client.post("/api/v1/learning/decisions/assess", headers=reviewer)
    assert assessed.status_code == 200, assessed.text
    decision_id = client.get("/api/v1/learning/decisions", headers=reviewer).json()["decisions"][0]["id"]
    deferred = client.patch(
        f"/api/v1/learning/decisions/{decision_id}",
        headers=reviewer,
        json={"status": "deferred", "decision_note": "Need denominator instrumentation first."},
    )
    assert deferred.status_code == 200
    # Maintenance refreshes exact timestamps within the same daily aggregate bucket;
    # that must not invalidate a reviewer disposition when population and date are stable.
    with SessionLocal() as db:
        aggregate = db.query(LearningAggregate).filter_by(event_name="api_write_failed").one()
        aggregate.window_start = aggregate.window_start + timedelta(minutes=1)
        aggregate.window_end = aggregate.window_end + timedelta(minutes=1)
        db.commit()
    refreshed = client.post("/api/v1/learning/decisions/assess", headers=reviewer)
    assert refreshed.status_code == 200
    current = client.get("/api/v1/learning/decisions", headers=reviewer).json()["decisions"][0]
    assert current["status"] == "deferred"



def test_decision_proposal_is_blocked_when_population_digest_changes_without_count_change(reviewer):
    client = TestClient(app)
    _seed_people(client, 5, workflow="documents", name="api_write_failed")
    assert maint.run_maintenance_job("aggregation", trigger="test")["status"] == "succeeded"
    assert client.post("/api/v1/learning/decisions/assess", headers=reviewer).status_code == 200
    decision = client.get("/api/v1/learning/decisions", headers=reviewer).json()["decisions"][0]
    decision_id = decision["id"]
    assert client.patch(
        f"/api/v1/learning/decisions/{decision_id}", headers=reviewer,
        json={"status": "accepted", "decision_note": "Accept for controlled evaluation."},
    ).status_code == 200
    with SessionLocal() as db:
        aggregate = db.query(LearningAggregate).one()
        original_count = aggregate.event_count
        original_people = aggregate.distinct_people
        aggregate.subject_population_digest = "0" * 64
        db.commit()
        assert aggregate.event_count == original_count
        assert aggregate.distinct_people == original_people
    response = client.post(
        f"/api/v1/learning/decisions/{decision_id}/proposal",
        headers=reviewer,
        json=_proposal(decision["aggregate_id"]),
    )
    assert response.status_code == 409, response.text



def test_concurrent_decision_assessments_are_serialized_and_idempotent():
    client = TestClient(app)
    _seed_people(client, 6, workflow="documents", name="api_write_failed")
    with SessionLocal() as db:
        recompute_learning_aggregates(db)
        db.commit()

    def assess_once():
        with SessionLocal() as db:
            counts = assess_learning_decisions(db)
            db.commit()
            return counts

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: assess_once(), range(2)))
    with SessionLocal() as db:
        assert db.query(LearningDecision).count() == 1
    assert sum(item["created"] for item in results) == 1



def test_production_direct_proposal_path_requires_accepted_decision_route(reviewer, monkeypatch):
    client = TestClient(app)
    _seed_people(client, 5, workflow="documents", name="api_write_failed")
    assert maint.run_maintenance_job("aggregation", trigger="test")["status"] == "succeeded"
    with SessionLocal() as db:
        aggregate_id = db.query(LearningAggregate).one().id
        token = "production-decision-reviewer-" + uuid.uuid4().hex
        db.add(LearningReviewerCredential(
            reviewer_id="production-reviewer",
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            role="reviewer",
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        ))
        db.commit()
    monkeypatch.setenv("APP_ENV", "production")
    response = client.post(
        "/api/v1/learning/reviewer/improvements",
        headers={"X-SolenOS-Learning-Reviewer-Token": token},
        json=_proposal(aggregate_id),
    )
    assert response.status_code == 409
    assert "accepted Improvement Decision" in response.json()["detail"]



def test_k_anonymous_recurrence_signals_feed_decision_assessment():
    client = TestClient(app)
    people = _seed_people(client, 5, workflow="documents", name="api_write_failed")
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        for created, _ in people:
            _insert_event(db, created, now + timedelta(seconds=1), workflow="documents", name="api_write_failed")
            _insert_event(db, created, now + timedelta(seconds=2), workflow="documents", name="api_write_failed")
        db.commit()

    result = maint.run_maintenance_job("aggregation", trigger="recurrence-decision-test")
    assert result["status"] == "succeeded", result
    with SessionLocal() as db:
        aggregate = db.query(LearningAggregate).filter_by(
            workflow="documents", event_name="recurrence_api_write_failed",
        ).one()
        assert aggregate.distinct_people == 5
        assert aggregate.event_count == 15
        base_aggregate = db.query(LearningAggregate).filter_by(
            workflow="documents", event_name="api_write_failed",
        ).one()
        decision = db.query(LearningDecision).filter_by(aggregate_id=base_aggregate.id).one()
        assert decision.weakness_type == "write_reliability"
        assert decision.evidence_snapshot["source_kind"] == "usage_or_feedback_aggregate"
        assert decision.impact_assessment["measured_caregiver_impact"] is False
        assert db.query(LearningDecision).filter_by(aggregate_id=aggregate.id).count() == 0
