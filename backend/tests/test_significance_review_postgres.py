"""PostgreSQL API and append-only persistence tests for significance review decisions."""
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.database import SessionLocal
from app.main import app
from app.core.change_enums import EvidenceStatus, SignificanceVerdict
from app.models.care import Caregiver, Evidence
from app.models.care_continuity import EvidenceReviewRecord
from app.models.significance import (
    SignificanceAssessment,
    SignificanceAssessmentEvidence,
    SignificanceAssessmentReviewEvent,
)

pytestmark = pytest.mark.skipif(
    SessionLocal.kw["bind"].dialect.name != "postgresql",
    reason="Requires the PostgreSQL migration integration database",
)


def _session(client: TestClient, name: str):
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": name, "caregiver_name": "Family caregiver"},
    )
    assert response.status_code == 201, response.text
    value = response.json()
    return value, {"Authorization": f"Bearer {value['access_token']}"}


def _assessment(person_id: str, source_status: str = "recorded"):
    suffix = uuid.uuid4().hex
    assessment_id = f"sig-review-assessment-{suffix}"
    source_id = f"sig-review-source-{suffix}"
    db = SessionLocal()
    try:
        caregiver = db.query(Caregiver).filter(
            Caregiver.person_id == person_id
        ).order_by(Caregiver.id.asc()).first()
        assert caregiver is not None
        db.add(Evidence(
            id=source_id,
            person_id=person_id,
            type="caregiver_note",
            source_text="A caregiver-reported source used for significance review testing.",
            uploaded_by_caregiver_id=caregiver.id,
            reported_by_caregiver_id=caregiver.id,
            evidence_status=source_status,
            epistemic_status="reported",
        ))
        row = SignificanceAssessment(
            id=assessment_id,
            person_id=person_id,
            subject_type="event",
            subject_id=f"subject-{suffix}",
            target_type="change",
            target_id=f"change-{suffix}",
            verdict=SignificanceVerdict.INSUFFICIENT_EVIDENCE,
            evidence_status=EvidenceStatus.REPORTED,
            significance_confidence=0.1,
            evidence_confidence=0.2,
            dimensions=[],
            possible_context=[],
            reporters=[],
            attention_candidate=False,
            follow_up_candidate=True,
            explanation="The available history is insufficient to establish a reliable change.",
            evidence_ids=[source_id],
            is_active=True,
            version=1,
            algorithm_version="care-significance-review-test-v1",
            evidence_fingerprint="a" * 64,
            source_snapshot={"snapshot_version": "test", "person_id": person_id},
        )
        db.add(row)
        db.flush()
        db.add(SignificanceAssessmentEvidence(
            assessment_id=assessment_id,
            person_id=person_id,
            source_type="evidence",
            source_id=source_id,
            evidence_role="supporting",
            source_status=source_status,
            temporal_precision="exact",
        ))
        db.commit()
        return assessment_id, source_id
    finally:
        db.close()


def test_postgres_significance_review_is_person_scoped_append_only_and_idempotent():
    client = TestClient(app)
    owner, owner_headers = _session(client, "Significance review owner")
    foreign, _foreign_headers = _session(client, "Significance review foreign")
    assessment_id, source_id = _assessment(owner["person"]["id"])

    first_payload = {
        "action": "correct",
        "reason": "The assessment omitted the person's usual morning routine.",
        "corrected_interpretation": "The recorded change is uncertain because the comparison period has incomplete coverage.",
        "evidence_ids": [source_id],
        "expected_previous_review_id": None,
    }
    first = client.post(
        f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
        headers=owner_headers,
        json=first_payload,
    )
    assert first.status_code == 201, first.text
    first_body = first.json()
    assert first_body["idempotent_replay"] is False
    review_id = first_body["review"]["id"]

    replay = client.post(
        f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
        headers=owner_headers,
        json=first_payload,
    )
    assert replay.status_code == 201, replay.text
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["review"]["id"] == review_id

    history = client.get(
        f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
        headers=owner_headers,
    )
    assert history.status_code == 200, history.text
    assert history.json()["review_status"] == "correct"
    assert len(history.json()["reviews"]) == 1
    assert history.json()["reviews"][0]["corrected_interpretation"] == first_payload["corrected_interpretation"]

    # A valid session belonging to a different person must not be able to
    # discover the assessment or append a review to its history. An invalid
    # bearer token would test authentication only, not person isolation.
    foreign_read = client.get(
        f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
        headers=_foreign_headers,
    )
    assert foreign_read.status_code == 404, foreign_read.text

    foreign_write = client.post(
        f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
        headers=_foreign_headers,
        json={
            "action": "acknowledge",
            "reason": "Attempted review from a separate care record.",
            "evidence_ids": [source_id],
            "expected_previous_review_id": None,
        },
    )
    assert foreign_write.status_code == 404, foreign_write.text

    db = SessionLocal()
    try:
        stored = db.query(SignificanceAssessmentReviewEvent).filter_by(id=review_id).one()
        assert stored.person_id == owner["person"]["id"]
        assert stored.actor_caregiver_id == owner["caregiver"]["id"]
        assert stored.evidence_ids == [source_id]
        assert stored.sequence_number == 1
        assert db.query(SignificanceAssessmentReviewEvent).filter_by(assessment_id=assessment_id).count() == 1
        truncate_trigger = db.execute(text("""
            SELECT tgtype, tgenabled
            FROM pg_trigger
            WHERE tgrelid = 'significance_assessment_review_events'::regclass
              AND tgname = 'trg_significance_assessment_review_no_truncate'
              AND NOT tgisinternal
        """)).one()
        insert_trigger = db.execute(text("""
            SELECT tgtype, tgenabled
            FROM pg_trigger
            WHERE tgrelid = 'significance_assessment_review_events'::regclass
              AND tgname = 'trg_significance_assessment_review_validate_insert'
              AND NOT tgisinternal
        """)).one()
        # BEFORE (2) + ROW (1) + INSERT (4) = 7.
        assert insert_trigger.tgtype == 7
        assert insert_trigger.tgenabled == "O"
        # BEFORE (2) + statement-level (no ROW bit) + TRUNCATE (32) = 34.
        assert truncate_trigger.tgtype == 34
        assert truncate_trigger.tgenabled == "O"
        assessment = db.query(SignificanceAssessment).filter_by(id=assessment_id).one()
        assert assessment.explanation == "The available history is insufficient to establish a reliable change."
        assert assessment.is_active is True
        with pytest.raises(ValueError, match="append-only"):
            stored.reason = "Tampered history"
            db.flush()
        db.rollback()
        with pytest.raises(DBAPIError) as update_error:
            db.execute(
                text("UPDATE significance_assessment_review_events SET reason = :reason WHERE id = :id"),
                {"reason": "Direct SQL tampering", "id": review_id},
            )
        assert getattr(update_error.value.orig, "pgcode", None) == "55000"
        db.rollback()
        with pytest.raises(DBAPIError) as delete_error:
            db.execute(
                text("DELETE FROM significance_assessment_review_events WHERE id = :id"),
                {"id": review_id},
            )
        assert getattr(delete_error.value.orig, "pgcode", None) == "55000"
        db.rollback()

        # The approved privacy-erasure path uses a transaction-local capability.
        # Prove it can remove a review row, then roll back this isolated test.
        db.execute(text("SET LOCAL solenos.privacy_erasure = 'on'"))
        erased = db.execute(
            text("DELETE FROM significance_assessment_review_events WHERE id = :id"),
            {"id": review_id},
        )
        assert erased.rowcount == 1
        db.rollback()

        # The erasure capability must never authorize bulk truncation.
        db.execute(text("SET LOCAL solenos.privacy_erasure = 'on'"))
        with pytest.raises(DBAPIError) as truncate_error:
            db.execute(text("TRUNCATE TABLE significance_assessment_review_events"))
        assert getattr(truncate_error.value.orig, "pgcode", None) == "55000"
        db.rollback()
    finally:
        db.close()


def test_postgres_significance_review_rejects_foreign_evidence_and_stale_review_version():
    client = TestClient(app)
    owner, headers = _session(client, "Significance review validation owner")
    assessment_id, source_id = _assessment(owner["person"]["id"])

    blank_reason = client.post(
        f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
        headers=headers,
        json={
            "action": "acknowledge",
            "reason": "        ",
            "evidence_ids": [source_id],
            "expected_previous_review_id": None,
        },
    )
    assert blank_reason.status_code == 422, blank_reason.text

    invalid = client.post(
        f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
        headers=headers,
        json={
            "action": "acknowledge",
            "reason": "Reviewed the assessment and its supporting information.",
            "evidence_ids": ["evidence-from-another-assessment"],
            "expected_previous_review_id": None,
        },
    )
    assert invalid.status_code == 422, invalid.text

    first = client.post(
        f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
        headers=headers,
        json={
            "action": "acknowledge",
            "reason": "Reviewed the assessment and its supporting information.",
            "evidence_ids": [source_id],
            "expected_previous_review_id": None,
        },
    )
    assert first.status_code == 201, first.text
    stale = client.post(
        f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
        headers=headers,
        json={
            "action": "follow_up",
            "reason": "A follow-up clarification is still needed.",
            "evidence_ids": [source_id],
            "expected_previous_review_id": None,
        },
    )
    assert stale.status_code == 409, stale.text



def test_postgres_significance_review_rejects_retired_source_links():
    client = TestClient(app)
    owner, headers = _session(client, "Significance review retired source owner")
    assessment_id, source_id = _assessment(owner["person"]["id"], source_status="withdrawn")
    response = client.post(
        f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
        headers=headers,
        json={
            "action": "correct",
            "reason": "This assessment relies on a source that has been withdrawn.",
            "corrected_interpretation": "Do not treat the withdrawn source as current supporting evidence.",
            "evidence_ids": [source_id],
            "expected_previous_review_id": None,
        },
    )
    assert response.status_code == 422, response.text
    db = SessionLocal()
    try:
        assert db.query(SignificanceAssessmentReviewEvent).filter_by(
            assessment_id=assessment_id,
        ).count() == 0
    finally:
        db.close()


def test_postgres_cide_source_eligibility_tracks_latest_quality_and_reliability_reviews():
    from app.services.cide_decision_engine import _load_source_record_lookup

    client = TestClient(app)
    owner, _headers = _session(client, "CIDE live source review integration")
    _assessment_id, source_id = _assessment(owner["person"]["id"])
    db = SessionLocal()
    try:
        base_time = datetime.now(timezone.utc) - timedelta(minutes=3)
        db.add(EvidenceReviewRecord(
            id=f"cide-review-contested-{uuid.uuid4().hex}",
            person_id=owner["person"]["id"],
            evidence_id=source_id,
            review_type="reliability",
            outcome="contested",
            rationale="The source attribution is contested.",
            criteria=["source_attribution"],
            policy_version="cide-review-test-v1",
            source_attribution_snapshot="Family caregiver report",
            reviewed_by_caregiver_id=owner["caregiver"]["id"],
            request_fingerprint=f"cide-review-contested-{uuid.uuid4().hex}",
            created_at=base_time,
        ))
        db.flush()
        blocked = _load_source_record_lookup(db, owner["person"]["id"], [source_id])
        assert blocked[source_id]["eligible"] is False
        assert blocked[source_id]["review_blocked"] is True
        assert blocked[source_id]["latest_source_reviews"]["reliability"]["outcome"] == "contested"

        later_time = base_time + timedelta(minutes=1)
        db.add(EvidenceReviewRecord(
            id=f"cide-review-supported-{uuid.uuid4().hex}",
            person_id=owner["person"]["id"],
            evidence_id=source_id,
            review_type="reliability",
            outcome="supported",
            rationale="A later review supports the source attribution.",
            criteria=["source_attribution"],
            policy_version="cide-review-test-v1",
            source_attribution_snapshot="Family caregiver report",
            reviewed_by_caregiver_id=owner["caregiver"]["id"],
            request_fingerprint=f"cide-review-supported-{uuid.uuid4().hex}",
            created_at=later_time,
        ))
        db.flush()
        eligible = _load_source_record_lookup(db, owner["person"]["id"], [source_id])
        assert eligible[source_id]["eligible"] is True
        assert eligible[source_id]["review_blocked"] is False
        assert eligible[source_id]["latest_source_reviews"]["reliability"]["outcome"] == "supported"

        db.add_all([
            EvidenceReviewRecord(
                id=f"cide-review-tie-a-{uuid.uuid4().hex}",
                person_id=owner["person"]["id"],
                evidence_id=source_id,
                review_type="reliability",
                outcome="supported",
                rationale="One decision in an ambiguous same-time pair.",
                criteria=["source_attribution"],
                policy_version="cide-review-test-v1",
                source_attribution_snapshot="Family caregiver report",
                reviewed_by_caregiver_id=owner["caregiver"]["id"],
                request_fingerprint=f"cide-review-tie-a-{uuid.uuid4().hex}",
                created_at=later_time + timedelta(minutes=1),
            ),
            EvidenceReviewRecord(
                id=f"cide-review-tie-b-{uuid.uuid4().hex}",
                person_id=owner["person"]["id"],
                evidence_id=source_id,
                review_type="reliability",
                outcome="contested",
                rationale="Conflicting same-time decision; chronology is ambiguous.",
                criteria=["source_attribution"],
                policy_version="cide-review-test-v1",
                source_attribution_snapshot="Family caregiver report",
                reviewed_by_caregiver_id=owner["caregiver"]["id"],
                request_fingerprint=f"cide-review-tie-b-{uuid.uuid4().hex}",
                created_at=later_time + timedelta(minutes=1),
            ),
        ])
        db.flush()
        ambiguous = _load_source_record_lookup(db, owner["person"]["id"], [source_id])
        assert ambiguous[source_id]["eligible"] is False
        assert ambiguous[source_id]["review_blocked"] is True
        assert ambiguous[source_id]["latest_source_reviews"]["reliability"]["status"] == "ambiguous_latest_review"
    finally:
        db.rollback()
        db.close()


def test_postgres_significance_review_rechecks_source_withdrawn_after_assessment():
    client = TestClient(app)
    owner, headers = _session(client, "Significance review changed source owner")
    assessment_id, source_id = _assessment(owner["person"]["id"])
    db = SessionLocal()
    try:
        source = db.query(Evidence).filter_by(id=source_id).one()
        source.evidence_status = "withdrawn"
        db.commit()
    finally:
        db.close()

    response = client.post(
        f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
        headers=headers,
        json={
            "action": "acknowledge",
            "reason": "Reviewed the assessment after its source was withdrawn.",
            "evidence_ids": [source_id],
            "expected_previous_review_id": None,
        },
    )
    assert response.status_code == 409, response.text
    assert source_id in response.json()["detail"]["retired_evidence_ids"]


def test_postgres_significance_review_rejects_latest_reliability_contested_source():
    client = TestClient(app)
    owner, headers = _session(client, "Significance review contested source owner")
    assessment_id, source_id = _assessment(owner["person"]["id"])
    db = SessionLocal()
    try:
        source = db.query(Evidence).filter_by(id=source_id).one()
        caregiver = db.query(Caregiver).filter_by(person_id=owner["person"]["id"]).first()
        db.add(EvidenceReviewRecord(
            id=f"sig-review-contested-{uuid.uuid4().hex}",
            person_id=owner["person"]["id"],
            evidence_id=source_id,
            review_type="reliability",
            outcome="contested",
            rationale="The source attribution was challenged after the assessment.",
            criteria=["source_attribution"],
            policy_version="significance-review-test-v1",
            source_attribution_snapshot="Family caregiver report",
            reviewed_by_caregiver_id=caregiver.id,
            request_fingerprint=f"sig-review-contested-{uuid.uuid4().hex}",
            created_at=datetime.now(timezone.utc),
        ))
        db.commit()
    finally:
        db.close()

    response = client.post(
        f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
        headers=headers,
        json={
            "action": "acknowledge",
            "reason": "Reviewed the assessment with the current source reliability state.",
            "evidence_ids": [source_id],
            "expected_previous_review_id": None,
        },
    )
    assert response.status_code == 409, response.text
    assert source_id in response.json()["detail"]["review_blocked_evidence_ids"]


def test_postgres_significance_review_history_returns_latest_page_and_true_current_status():
    client = TestClient(app)
    owner, headers = _session(client, "Significance review bounded history owner")
    assessment_id, _source_id = _assessment(owner["person"]["id"])
    base_time = datetime.now(timezone.utc) - timedelta(minutes=5)
    db = SessionLocal()
    try:
        db.add_all([
            SignificanceAssessmentReviewEvent(
                id=f"sig-review-history-{index}-{uuid.uuid4().hex}",
                assessment_id=assessment_id,
                person_id=owner["person"]["id"],
                actor_caregiver_id=owner["caregiver"]["id"],
                action="acknowledge" if index < 204 else "follow_up",
                reason=f"Historical review decision number {index}.",
                evidence_ids=[],
                expected_previous_review_id=None,
                request_fingerprint=f"{index:064x}",
                sequence_number=index + 1,
                created_at=base_time + timedelta(seconds=index),
            )
            for index in range(205)
        ])
        db.commit()
    finally:
        db.close()

    response = client.get(
        f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["review_history_truncated"] is True
    assert len(body["reviews"]) == 200
    assert body["reviews"][0]["reason"] == "Historical review decision number 5."
    assert body["reviews"][-1]["reason"] == "Historical review decision number 204."
    assert body["reviews"][0]["sequence_number"] == 6
    assert body["reviews"][-1]["sequence_number"] == 205
    assert body["review_status"] == "follow_up"

def test_postgres_approved_privacy_erasure_removes_significance_review_history(monkeypatch):
    """The real erasure path must remove review history without disabling TRUNCATE protection."""
    from app.api.privacy_requests import (
        PrivacyDeletionFulfilment,
        fulfil_approved_deletion,
    )

    monkeypatch.setenv("SOLENOS_PRIVACY_REVIEWER_TOKEN", "p" * 40)
    monkeypatch.setenv("SOLENOS_PRIVACY_REVIEWER_ID", "primary-privacy-reviewer")
    client = TestClient(app)
    owner, owner_headers = _session(client, "Significance review erasure owner")
    assessment_id, source_id = _assessment(owner["person"]["id"])

    review = client.post(
        f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
        headers=owner_headers,
        json={
            "action": "acknowledge",
            "reason": "Reviewed the generated assessment and its source evidence.",
            "evidence_ids": [source_id],
            "expected_previous_review_id": None,
        },
    )
    assert review.status_code == 201, review.text
    review_id = review.json()["review"]["id"]

    submitted = client.post(
        "/api/v1/privacy/requests",
        headers=owner_headers,
        json={
            "request_type": "deletion",
            "authority_basis": "self",
            "authority_attested": True,
        },
    )
    assert submitted.status_code == 201, submitted.text
    request_id = submitted.json()["id"]

    approved = client.post(
        f"/api/v1/privacy/requests/{request_id}/review",
        headers={"X-SolenOS-Privacy-Reviewer-Token": "p" * 40},
        json={
            "decision": "approve",
            "review_basis": "Reviewed the synthetic identity and authority evidence.",
            "authority_evidence_checked": "Synthetic CI identity and authority fixture.",
        },
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved_pending_fulfilment_assessment"

    deletion_db = SessionLocal()
    try:
        result = fulfil_approved_deletion(
            request_id,
            PrivacyDeletionFulfilment(
                backup_erasure_verified=True,
                backup_retention_evidence=(
                    "Synthetic CI fixture is isolated and absent from retained backups."
                ),
            ),
            "independent-erasure-reviewer",
            deletion_db,
        )
        assert result["status"] == "fulfilled"
    finally:
        deletion_db.close()

    verification_db = SessionLocal()
    try:
        assert verification_db.query(SignificanceAssessmentReviewEvent).filter_by(
            id=review_id
        ).count() == 0
        assert verification_db.query(SignificanceAssessment).filter_by(
            id=assessment_id
        ).count() == 0
        assert verification_db.query(SignificanceAssessmentEvidence).filter_by(
            assessment_id=assessment_id
        ).count() == 0
    finally:
        verification_db.close()

def test_postgres_significance_review_database_rejects_invalid_direct_writes():
    client = TestClient(app)
    owner, _headers = _session(client, "Significance review database constraint owner")
    foreign, _foreign_headers = _session(client, "Significance review database foreign owner")
    assessment_id, _source_id = _assessment(owner["person"]["id"])
    db = SessionLocal()
    try:
        common = {
            "id": str(uuid.uuid4()),
            "assessment_id": assessment_id,
            "person_id": owner["person"]["id"],
            "actor_caregiver_id": owner["caregiver"]["id"],
            "action": "acknowledge",
            "reason": "A sufficiently detailed review reason.",
            "corrected_interpretation": None,
            "evidence_ids": "[]",
            "expected_previous_review_id": None,
            "sequence_number": 1,
            "request_fingerprint": "b" * 64,
        }
        insert_sql = text("""
            INSERT INTO significance_assessment_review_events
                (id, assessment_id, person_id, actor_caregiver_id, action, reason,
                 corrected_interpretation, evidence_ids, expected_previous_review_id,
                 sequence_number, request_fingerprint)
            VALUES
                (:id, :assessment_id, :person_id, :actor_caregiver_id, :action, :reason,
                 :corrected_interpretation, :evidence_ids, :expected_previous_review_id,
                 :sequence_number, :request_fingerprint)
        """)

        invalid_cases = [
            ("unknown-action", {"action": "silently_accept"}),
            ("blank-reason", {"reason": "        "}),
            ("wrong-correction-shape", {"action": "correct", "corrected_interpretation": None}),
            ("non-array-evidence", {"evidence_ids": "{\"unexpected\":\"object\"}"}),
            ("malformed-fingerprint", {"request_fingerprint": "not-a-sha256"}),
            ("unlinked-evidence", {"evidence_ids": '["evidence-not-linked-to-assessment"]'}),
            ("duplicate-evidence", {"evidence_ids": '["source-a","source-a"]'}),
            ("blank-evidence", {"evidence_ids": '["   "]'}),
        ]
        for label, override in invalid_cases:
            values = {**common, **override, "id": f"{label}-{uuid.uuid4().hex}"}
            with pytest.raises(DBAPIError) as error:
                db.execute(insert_sql, values)
                db.flush()
            assert getattr(error.value.orig, "pgcode", None) == "23514", (
                label,
                getattr(error.value.orig, "pgcode", None),
            )
            db.rollback()

        # Direct SQL cannot skip the predecessor chain or bind the review to
        # a different person's identity, even if all scalar fields are valid.
        stale_values = {
            **common,
            "id": f"stale-sequence-{uuid.uuid4().hex}",
            "sequence_number": 2,
        }
        with pytest.raises(DBAPIError) as stale_error:
            db.execute(insert_sql, stale_values)
        assert getattr(stale_error.value.orig, "pgcode", None) == "23514"
        db.rollback()

        foreign_values = {
            **common,
            "id": f"foreign-person-{uuid.uuid4().hex}",
            "person_id": foreign["person"]["id"],
        }
        with pytest.raises(DBAPIError) as foreign_error:
            db.execute(insert_sql, foreign_values)
        assert getattr(foreign_error.value.orig, "pgcode", None) == "23514"
        db.rollback()
    finally:
        db.close()

@pytest.mark.parametrize("source_failure", ["withdrawn", "reliability_contested", "epistemic_inferred"])
def test_postgres_review_trigger_rejects_live_ineligible_evidence(source_failure):
    client = TestClient(app)
    owner, _headers = _session(client, f"Significance database evidence guard {source_failure}")
    assessment_id, source_id = _assessment(owner["person"]["id"])
    db = SessionLocal()
    try:
        source = db.query(Evidence).filter_by(id=source_id).one()
        if source_failure == "withdrawn":
            source.evidence_status = "withdrawn"
        elif source_failure == "epistemic_inferred":
            source.evidence_status = "active"
            source.epistemic_status = "inferred"
        else:
            caregiver = db.query(Caregiver).filter_by(
                person_id=owner["person"]["id"]
            ).first()
            db.add(EvidenceReviewRecord(
                id=f"sig-review-db-contested-{uuid.uuid4().hex}",
                person_id=owner["person"]["id"],
                evidence_id=source_id,
                review_type="reliability",
                outcome="contested",
                rationale="Direct database guard fixture for contested reliability.",
                criteria=["source_attribution"],
                policy_version="significance-review-db-guard-v1",
                source_attribution_snapshot="Family caregiver report",
                reviewed_by_caregiver_id=caregiver.id,
                request_fingerprint=f"sig-review-db-contested-{uuid.uuid4().hex}",
            ))
        db.flush()
        with pytest.raises(DBAPIError) as error:
            db.execute(text("""
                INSERT INTO significance_assessment_review_events
                    (id, assessment_id, person_id, actor_caregiver_id, action, reason,
                     corrected_interpretation, evidence_ids, expected_previous_review_id,
                     sequence_number, request_fingerprint)
                VALUES
                    (:id, :assessment_id, :person_id, :actor_caregiver_id, 'acknowledge',
                     'A sufficiently detailed direct database review reason.', NULL,
                     :evidence_ids, NULL, 1, :request_fingerprint)
            """), {
                "id": f"sig-review-db-guard-{uuid.uuid4().hex}",
                "assessment_id": assessment_id,
                "person_id": owner["person"]["id"],
                "actor_caregiver_id": owner["caregiver"]["id"],
                "evidence_ids": f'["{source_id}"]',
                "request_fingerprint": uuid.uuid4().hex + "a" * 32,
            })
        assert getattr(error.value.orig, "pgcode", None) == "23514", (
            source_failure, getattr(error.value.orig, "pgcode", None)
        )
        db.rollback()
    finally:
        db.close()


def test_postgres_significance_review_serializes_concurrent_stale_writers():
    client = TestClient(app)
    owner, headers = _session(client, "Significance review concurrent writer")
    assessment_id, source_id = _assessment(owner["person"]["id"])
    barrier = Barrier(2)

    def submit(action: str):
        barrier.wait(timeout=10)
        return client.post(
            f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
            headers=headers,
            json={
                "action": action,
                "reason": f"Concurrent caregiver review decision: {action}.",
                "evidence_ids": [source_id],
                "expected_previous_review_id": None,
            },
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(submit, "acknowledge"),
            executor.submit(submit, "follow_up"),
        ]
        responses = [future.result(timeout=30) for future in futures]

    assert sorted(response.status_code for response in responses) == [201, 409], [
        (response.status_code, response.text) for response in responses
    ]
    history = client.get(
        f"/api/v1/change/significance-assessments/{assessment_id}/reviews",
        headers=headers,
    )
    assert history.status_code == 200, history.text
    body = history.json()
    assert len(body["reviews"]) == 1
    assert body["reviews"][0]["sequence_number"] == 1
    assert body["review_status"] in {"acknowledge", "follow_up"}
