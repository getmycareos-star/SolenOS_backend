"""End-to-end decision/outcome/follow-up continuity on disposable PostgreSQL."""
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import get_db
from app.main import app
import app.main as main_module
from app.models.care import CareEvent, Evidence
from app.models.care_continuity import CareStateRevision, CareRecordRelationship
from app.models.care_continuity import CareAssertion, EvidenceObservation
from app.services.lcr_context import build_lcr_context

DATABASE_URL = os.environ.get("TEST_POSTGRES_URL") or os.environ.get("DATABASE_URL", "")
def _is_local_disposable_postgres(url: str) -> bool:
    try:
        return make_url(url).host in {"localhost", "127.0.0.1", "::1"}
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg2://", "postgresql+psycopg://"))
    or not _is_local_disposable_postgres(DATABASE_URL),
    reason="requires the disposable PostgreSQL integration database",
)


def test_decision_outcome_revision_follow_up_fresh_session_and_person_isolation(monkeypatch):
    database_url = DATABASE_URL.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    test_session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_db():
        db = test_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(main_module, "SessionLocal", test_session_local)
    suffix = uuid.uuid4().hex
    try:
        with TestClient(app) as client:
            owner = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "Decision continuity PostgreSQL owner"},
            )
            other = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "Decision continuity other person"},
            )
            assert owner.status_code == 201, owner.text
            assert other.status_code == 201, other.text
            headers = {"Authorization": "Bearer " + owner.json()["access_token"]}
            other_headers = {"Authorization": "Bearer " + other.json()["access_token"]}
            person_id = owner.json()["person"]["id"]
            caregiver_id = owner.json()["caregiver"]["id"]

            created = client.post(
                "/api/v1/care-continuity/decisions",
                headers=headers,
                json={
                    "title": "Synthetic support decision " + suffix,
                    "decision_text": "Family agreed to trial evening home support.",
                    "decision_status": "recorded",
                    "client_reference_id": "decision-" + suffix,
                    "context": "Caregiver reported that evenings had become difficult.",
                    "evidence_ids": [],
                },
            )
            assert created.status_code == 201, created.text
            decision_id = created.json()["id"]
            replayed_create = client.post(
                "/api/v1/care-continuity/decisions",
                headers=headers,
                json={
                    "title": "Synthetic support decision " + suffix,
                    "decision_text": "Family agreed to trial evening home support.",
                    "decision_status": "recorded",
                    "client_reference_id": "decision-" + suffix,
                    "context": "Caregiver reported that evenings had become difficult.",
                    "evidence_ids": [],
                },
            )
            assert replayed_create.status_code == 201, replayed_create.text
            assert replayed_create.json()["id"] == decision_id

            conflicting_replay = client.post(
                "/api/v1/care-continuity/decisions",
                headers=headers,
                json={
                    "title": "Synthetic support decision " + suffix,
                    "decision_text": "Different decision content under the same reference.",
                    "client_reference_id": "decision-" + suffix,
                },
            )
            assert conflicting_replay.status_code == 409, conflicting_replay.text
            changed_reason_replay = client.post(
                "/api/v1/care-continuity/decisions",
                headers=headers,
                json={
                    "title": "Synthetic support decision " + suffix,
                    "decision_text": "Family agreed to trial evening home support.",
                    "decision_status": "recorded",
                    "client_reference_id": "decision-" + suffix,
                    "context": "A different reason must not be silently treated as the original capture.",
                    "evidence_ids": [],
                },
            )
            assert changed_reason_replay.status_code == 409, changed_reason_replay.text

            first_read = client.get("/api/v1/care-continuity/decisions", headers=headers)
            assert first_read.status_code == 200, first_read.text
            assert any(row["id"] == decision_id for row in first_read.json())

            other_decision = client.post(
                "/api/v1/care-continuity/decisions",
                headers=other_headers,
                json={
                    "title": "Other person's synthetic decision " + suffix,
                    "decision_text": "This decision belongs to a separate care record.",
                },
            )
            assert other_decision.status_code == 201, other_decision.text
            cross_person_outcome = client.post(
                "/api/v1/care-continuity/decision-outcomes",
                headers=headers,
                json={
                    "decision_id": other_decision.json()["id"],
                    "outcome_status": "observed",
                    "description": "Must not cross care-record boundaries.",
                },
            )
            assert cross_person_outcome.status_code == 404, cross_person_outcome.text

            source_event_id = str(uuid.uuid4())
            foreign_event_id = str(uuid.uuid4())
            with Session(engine) as db:
                db.add_all([
                    CareEvent(
                        id=source_event_id,
                        person_id=person_id,
                        event_type="caregiver_report",
                        occurred_at=datetime.now(UTC),
                        title="Evening support check-in",
                        description="Caregiver recorded the support visit.",
                        created_by_caregiver_id=caregiver_id,
                    ),
                    CareEvent(
                        id=foreign_event_id,
                        person_id=other.json()["person"]["id"],
                        event_type="caregiver_report",
                        occurred_at=datetime.now(UTC),
                        title="Other person's event",
                        description="Must not be linked across people.",
                        created_by_caregiver_id=other.json()["caregiver"]["id"],
                    ),
                ])
                db.commit()

            outcome = client.post(
                "/api/v1/care-continuity/decision-outcomes",
                headers=headers,
                json={
                    "decision_id": decision_id,
                    "outcome_status": "observed",
                    "observed_at": datetime.now(UTC).isoformat(),
                    "description": "Caregiver later reported that evening support began.",
                    "client_reference_id": "outcome-" + suffix,
                    "evidence_ids": [],
                    "source_event_ids": [source_event_id],
                    "is_intended_outcome": False,
                },
            )
            assert outcome.status_code == 201, outcome.text
            assert outcome.json()["decision_id"] == decision_id
            assert outcome.json()["source_event_ids"] == [source_event_id]
            with Session(bind=engine) as lineage_db:
                decision_dependency = lineage_db.query(CareRecordRelationship).filter_by(
                    person_id=owner.json()["person"]["id"],
                    source_type="decision_outcome",
                    source_id=outcome.json()["id"],
                    relationship_type="depends_on",
                    target_type="care_decision",
                    target_id=decision_id,
                ).one_or_none()
                assert decision_dependency is not None, "decision outcome must persist its parent decision dependency"
            foreign_source_event = client.post(
                "/api/v1/care-continuity/decision-outcomes",
                headers=headers,
                json={
                    "decision_id": decision_id,
                    "outcome_status": "observed",
                    "description": "Must reject a source event from another person.",
                    "source_event_ids": [foreign_event_id],
                },
            )
            assert foreign_source_event.status_code == 404, foreign_source_event.text
            malformed_source_events = client.post(
                "/api/v1/care-continuity/decision-outcomes",
                headers=headers,
                json={
                    "decision_id": decision_id,
                    "outcome_status": "observed",
                    "description": "A source-event reference must be an array.",
                    "source_event_ids": source_event_id,
                },
            )
            assert malformed_source_events.status_code == 422, malformed_source_events.text
            missing_source_event = client.post(
                "/api/v1/care-continuity/decision-outcomes",
                headers=headers,
                json={
                    "decision_id": decision_id,
                    "outcome_status": "observed",
                    "description": "A source-event reference must resolve to a persisted event.",
                    "source_event_ids": [str(uuid.uuid4())],
                },
            )
            assert missing_source_event.status_code == 404, missing_source_event.text
            replayed_outcome = client.post(
                "/api/v1/care-continuity/decision-outcomes",
                headers=headers,
                json={
                    "decision_id": decision_id,
                    "outcome_status": "observed",
                    "observed_at": datetime.now(UTC).isoformat(),
                    "description": "Caregiver later reported that evening support began.",
                    "client_reference_id": "outcome-" + suffix,
                    "evidence_ids": [],
                    "source_event_ids": [source_event_id],
                    "is_intended_outcome": False,
                },
            )
            assert replayed_outcome.status_code == 201, replayed_outcome.text
            assert replayed_outcome.json()["id"] == outcome.json()["id"]
            conflicting_outcome = client.post(
                "/api/v1/care-continuity/decision-outcomes",
                headers=headers,
                json={
                    "decision_id": decision_id,
                    "outcome_status": "observed",
                    "description": "Different content under the same outcome reference.",
                    "client_reference_id": "outcome-" + suffix,
                },
            )
            assert conflicting_outcome.status_code == 409, conflicting_outcome.text
            changed_intent_replay = client.post(
                "/api/v1/care-continuity/decision-outcomes",
                headers=headers,
                json={
                    "decision_id": decision_id,
                    "outcome_status": "observed",
                    "description": "Caregiver later reported that evening support began.",
                    "client_reference_id": "outcome-" + suffix,
                    "evidence_ids": [],
                    "is_intended_outcome": True,
                },
            )
            assert changed_intent_replay.status_code == 409, changed_intent_replay.text

            ambiguous_outcome = client.post(
                "/api/v1/care-continuity/decision-outcomes",
                headers=headers,
                json={"outcome_status": "observed", "description": "Unlinked synthetic observation."},
            )
            assert ambiguous_outcome.status_code == 422, ambiguous_outcome.text

            revised = client.patch(
                f"/api/v1/care-continuity/decisions/{decision_id}",
                headers=headers,
                json={
                    "decision_text": "Family agreed to trial evening home support three days each week.",
                    "context": '{"reason":"Evening coverage was difficult","alternatives":["daytime support"],"context_summary":"Family planning discussion"}',
                },
            )
            assert revised.status_code == 200, revised.text
            assert revised.json()["decision_text"].endswith("three days each week.")
            assert revised.json()["context"]["reason"] == "Evening coverage was difficult"

            # Both the Core-written decision/outcome sources and the legacy
            # decision revision projection must be represented in the unified
            # as-of ledger used by LCR reconstruction and Delta invalidation.
            with Session(engine) as db:
                decision_state_revisions = db.query(CareStateRevision).filter(
                    CareStateRevision.person_id == person_id,
                    CareStateRevision.target_type == "care_decisions",
                    CareStateRevision.target_id == decision_id,
                ).order_by(CareStateRevision.revision_number.asc()).all()
                outcome_state_revisions = db.query(CareStateRevision).filter(
                    CareStateRevision.person_id == person_id,
                    CareStateRevision.target_type == "decision_outcomes",
                    CareStateRevision.target_id == outcome.json()["id"],
                ).all()
                assert [row.revision_number for row in decision_state_revisions] == [1, 2]
                assert decision_state_revisions[0].before_state is None
                assert decision_state_revisions[1].before_state
                assert len(outcome_state_revisions) == 1
                assert outcome_state_revisions[0].revision_number == 1
                assert outcome_state_revisions[0].after_state

            revisions = client.get("/api/v1/care-continuity/decision-revisions", headers=headers)
            assert revisions.status_code == 200, revisions.text
            history = [row for row in revisions.json() if row.get("decision_id") == decision_id]
            assert len(history) >= 2, history
            assert any("trial evening home support." in str(row.get("previous_payload")) for row in history)

            follow_up = client.post(
                "/api/v1/care-continuity/follow-up-links",
                headers=headers,
                json={
                    "source_type": "decision",
                    "source_id": decision_id,
                    "target_type": "decision",
                    "target_id": decision_id,
                    "follow_up_kind": "check_in",
                    "owner_caregiver_id": caregiver_id,
                    "status": "open",
                    "due_at": (datetime.now(UTC) + timedelta(days=3)).isoformat(),
                    "notes": "Check whether the evening support arrangement is working.",
                    "evidence_ids": [],
                },
            )
            assert follow_up.status_code == 201, follow_up.text
            assert follow_up.json()["owner_caregiver_id"] == caregiver_id
            follow_up_id = follow_up.json()["id"]

            rejected_owner = client.patch(
                f"/api/v1/care-continuity/follow-up-links/{follow_up_id}",
                headers=headers,
                json={"owner_caregiver_id": other.json()["caregiver"]["id"]},
            )
            assert rejected_owner.status_code == 404, rejected_owner.text

            rejected_completion = client.patch(
                f"/api/v1/care-continuity/follow-up-links/{follow_up_id}",
                headers=headers,
                json={"status": "completed", "completed_at": datetime.now(UTC).isoformat()},
            )
            assert rejected_completion.status_code == 422, rejected_completion.text

            evidence_id = str(uuid.uuid4())
            now = datetime.now(UTC)
            with Session(engine) as db:
                db.add(Evidence(
                    id=evidence_id,
                    person_id=person_id,
                    type="note",
                    evidence_kind="caregiver_report",
                    epistemic_status="caregiver_reported",
                    source_text="Caregiver recorded that the evening support check-in was completed.",
                    uploaded_by_caregiver_id=caregiver_id,
                    reported_by_caregiver_id=caregiver_id,
                    collected_by_caregiver_id=caregiver_id,
                    reported_by_label="Family caregiver",
                    source_type="caregiver_report",
                    occurred_at=now,
                ))
                db.commit()

            completed = client.patch(
                f"/api/v1/care-continuity/follow-up-links/{follow_up_id}",
                headers=headers,
                json={
                    "status": "completed",
                    "completed_at": now.isoformat(),
                    "evidence_ids": [evidence_id],
                },
            )
            assert completed.status_code == 200, completed.text
            assert completed.json()["status"] == "completed"
            assert completed.json()["evidence_ids"] == [evidence_id]

            # Accepted follow-up lifecycle transitions must be durable in the
            # canonical person-scoped revision ledger; rejected attempts above
            # must not create revisions.
            with Session(engine) as db:
                follow_up_revisions = db.query(CareStateRevision).filter(
                    CareStateRevision.person_id == person_id,
                    CareStateRevision.target_type == "care_follow_up_links",
                    CareStateRevision.target_id == follow_up_id,
                ).order_by(CareStateRevision.revision_number.asc()).all()
                assert [row.revision_number for row in follow_up_revisions] == [1, 2]
                assert follow_up_revisions[0].change_kind == "created"
                assert follow_up_revisions[0].before_state is None
                assert follow_up_revisions[0].after_state
                assert follow_up_revisions[1].change_kind == "updated"
                assert follow_up_revisions[1].before_state
                assert '"status":"completed"' in follow_up_revisions[1].after_state
                assert evidence_id in follow_up_revisions[1].after_state

            hidden = client.get("/api/v1/care-continuity/decisions", headers=other_headers)
            assert hidden.status_code == 200, hidden.text
            assert all(row["id"] != decision_id for row in hidden.json())
            denied_update = client.patch(
                f"/api/v1/care-continuity/decisions/{decision_id}",
                headers=other_headers,
                json={"decision_text": "Unauthorized change"},
            )
            assert denied_update.status_code == 404, denied_update.text

            rotated = client.post("/api/v1/sessions/refresh", headers=headers)
            assert rotated.status_code == 200, rotated.text
            refreshed_headers = {"Authorization": "Bearer " + rotated.json()["access_token"]}
            assert rotated.json()["person_id"] == person_id
            old_token_denied = client.get("/api/v1/care-continuity/decisions", headers=headers)
            assert old_token_denied.status_code == 401, old_token_denied.text

        # A new HTTP client with the rotated server-issued capability retrieves the same PostgreSQL rows.
        with TestClient(app) as refreshed_client:
            fresh_read = refreshed_client.get(
                "/api/v1/care-continuity/decisions",
                headers=refreshed_headers,
            )
            assert fresh_read.status_code == 200, fresh_read.text
            assert any(row["id"] == decision_id for row in fresh_read.json())
            current_care = refreshed_client.get(
                "/api/v1/care-continuity/current-care",
                headers=refreshed_headers,
            )
            assert current_care.status_code == 200, current_care.text
            assert current_care.json()["decision_support"]["status"] == "available"
            assert current_care.json()["decision_support"]["history_complete"] is True
            assert current_care.json()["decision_support"]["follow_up_candidates"] == []
            assert current_care.json()["relationship_understanding"]["history_complete"] is True
            assert any(
                item.get("decision_id") == decision_id
                and item.get("decision_link_status") == "verified_same_person"
                for item in current_care.json()["outcomes"]
            )
            fresh_outcomes = refreshed_client.get(
                "/api/v1/care-continuity/decision-outcomes",
                headers=refreshed_headers,
            )
            assert any(
                row["id"] == outcome.json()["id"] and row["source_event_ids"] == [source_event_id]
                for row in fresh_outcomes.json()
            )
            with Session(engine) as db:
                context = build_lcr_context(
                    db,
                    person_id,
                    caregiver_id=caregiver_id,
                    limit_per_source=50,
                    include_all_history=True,
                    only_sources={"decisions", "decision_outcomes", "events", "evidence"},
                )
                decision_support = context["historical_understanding"]["decision_support"]
                saved_decision = next(
                    row for row in decision_support["decisions"]
                    if row["decision_id"] == decision_id
                )
                saved_outcome = next(
                    row for row in decision_support["outcomes"]
                    if row["outcome_id"] == outcome.json()["id"]
                )
                assert saved_decision["outcome_status"] == "outcome_recorded"
                assert saved_outcome["decision_link_status"] == "verified_same_person"
                assert saved_outcome["source_event_reference_status"] == "verified_same_person"
                assert decision_support["history_complete"] is True
            fresh_followups = refreshed_client.get(
                "/api/v1/care-continuity/follow-up-links",
                headers=refreshed_headers,
            )
            assert any(row["id"] == follow_up_id and row["status"] == "completed" for row in fresh_followups.json())
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()



def test_postgres_claim_assessment_preserves_structured_observation_qualifiers(monkeypatch, create_cuaf_authorized_assertion, correct_cuaf_authorized_assertion):
    """A supported claim cannot erase negation, hedging or ambiguity in its source."""
    database_url = DATABASE_URL.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    test_session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_db():
        db = test_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(main_module, "SessionLocal", test_session_local)
    suffix = uuid.uuid4().hex
    try:
        with TestClient(app) as client:
            owner = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "Claim qualifier PostgreSQL owner"},
            )
            assert owner.status_code == 201, owner.text
            headers = {"Authorization": "Bearer " + owner.json()["access_token"]}
            person_id = owner.json()["person"]["id"]
            caregiver_id = owner.json()["caregiver"]["id"]

            hedge_evidence_id = str(uuid.uuid4())
            hedge_claim_id = str(uuid.uuid4())
            hedge_passage = "Sarah reported that Mum may have fallen."
            negation_evidence_id = str(uuid.uuid4())
            negation_claim_id = str(uuid.uuid4())
            negation_passage = "Sarah reported that Mum did not fall."
            with Session(engine) as db:
                db.add_all([
                    Evidence(
                        id=hedge_evidence_id, person_id=person_id, type="note",
                        evidence_kind="caregiver_report", epistemic_status="reported",
                        source_text=hedge_passage, uploaded_by_caregiver_id=caregiver_id,
                        reported_by_caregiver_id=caregiver_id, collected_by_caregiver_id=caregiver_id,
                        reported_by_label="Sarah", source_type="caregiver_report",
                    ),
                    Evidence(
                        id=negation_evidence_id, person_id=person_id, type="note",
                        evidence_kind="caregiver_report", epistemic_status="reported",
                        source_text=negation_passage, uploaded_by_caregiver_id=caregiver_id,
                        reported_by_caregiver_id=caregiver_id, collected_by_caregiver_id=caregiver_id,
                        reported_by_label="Sarah", source_type="caregiver_report",
                    ),
                ])
                db.flush()
                db.add_all([
                    EvidenceObservation(
                        id=str(uuid.uuid4()), person_id=person_id, evidence_id=hedge_evidence_id,
                        observation_kind="caregiver_report", epistemic_status="reported",
                        subject_label="Mum", attribute="fall", value_text="may have fallen",
                        source_passage=hedge_passage, source_span_start=0, source_span_end=len(hedge_passage),
                        negated=False, hedge_marker="may", ambiguity_note="Exact event time was not stated.",
                        extraction_method="postgresql_regression", extraction_version="test-v1",
                        created_by_caregiver_id=caregiver_id,
                    ),
                    EvidenceObservation(
                        id=str(uuid.uuid4()), person_id=person_id, evidence_id=negation_evidence_id,
                        observation_kind="caregiver_report", epistemic_status="reported",
                        subject_label="Mum", attribute="fall", value_text="did not fall",
                        source_passage=negation_passage, source_span_start=0, source_span_end=len(negation_passage),
                        negated=True, extraction_method="postgresql_regression", extraction_version="test-v1",
                        created_by_caregiver_id=caregiver_id,
                    ),
                ])
                db.flush()
                create_cuaf_authorized_assertion(
                    db, person_id=person_id, caregiver_id=caregiver_id,
                    assertion_id=hedge_claim_id, field="fall",
                    assertion_kind="reported_observation", asserted_value="Mum fell.",
                    source_label="Sarah", source_text=hedge_passage,
                    evidence_ids=[hedge_evidence_id], assertion_status="reported",
                )
                create_cuaf_authorized_assertion(
                    db, person_id=person_id, caregiver_id=caregiver_id,
                    assertion_id=negation_claim_id, field="fall",
                    assertion_kind="reported_observation", asserted_value="Mum fell.",
                    source_label="Sarah", source_text=negation_passage,
                    evidence_ids=[negation_evidence_id], assertion_status="reported",
                )
                db.commit()

            def assessment_payload(evidence_id, passage):
                return {
                    "status": "supported",
                    "rationale": "The linked passage was reviewed against the saved claim.",
                    "policy_version": "claim-assessment-v1",
                    "evidence_links": [{
                        "evidence_id": evidence_id,
                        "relationship": "supports",
                        "source_passage": passage,
                        "source_span_start": 0,
                        "source_span_end": len(passage),
                    }],
                }

            dropped_hedge = client.post(
                f"/api/v1/care-continuity/claims/{hedge_claim_id}/assessments",
                headers=headers,
                json=assessment_payload(hedge_evidence_id, hedge_passage),
            )
            assert dropped_hedge.status_code == 422, dropped_hedge.text
            dropped_negation = client.post(
                f"/api/v1/care-continuity/claims/{negation_claim_id}/assessments",
                headers=headers,
                json=assessment_payload(negation_evidence_id, negation_passage),
            )
            assert dropped_negation.status_code == 422, dropped_negation.text

            with Session(engine) as db:
                hedge_claim = db.query(CareAssertion).filter(CareAssertion.id == hedge_claim_id).one()
                corrected_hedge = correct_cuaf_authorized_assertion(
                    db, hedge_claim, person_id=person_id, caregiver_id=caregiver_id,
                    field="fall", assertion_kind="reported_observation",
                    asserted_value="Mum may have fallen.", source_label="Sarah",
                    source_text=hedge_passage, evidence_ids=[hedge_evidence_id],
                    assertion_status="reported",
                )
                db.commit()
                hedge_claim_id = str(corrected_hedge.id)
            wrong_span_payload = assessment_payload(hedge_evidence_id, hedge_passage)
            wrong_span_payload["evidence_links"][0]["source_span_start"] = 1
            wrong_span_payload["evidence_links"][0]["source_span_end"] = len(hedge_passage) + 1
            wrong_span = client.post(
                f"/api/v1/care-continuity/claims/{hedge_claim_id}/assessments",
                headers=headers, json=wrong_span_payload,
            )
            assert wrong_span.status_code == 422, wrong_span.text

            preserved_qualifiers = client.post(
                f"/api/v1/care-continuity/claims/{hedge_claim_id}/assessments",
                headers=headers,
                json=assessment_payload(hedge_evidence_id, hedge_passage),
            )
            assert preserved_qualifiers.status_code == 201, preserved_qualifiers.text
            saved_link = preserved_qualifiers.json()["evidence_links"][0]
            assert saved_link["source_span_start"] == 0
            assert saved_link["source_span_end"] == len(hedge_passage)

            repeated_evidence_id = str(uuid.uuid4())
            repeated_claim_id = str(uuid.uuid4())
            old_observation_id = str(uuid.uuid4())
            current_observation_id = str(uuid.uuid4())
            repeated_passage = "Mum may have fallen."
            repeated_text = f"Sarah: {repeated_passage} Later: {repeated_passage}"
            first_start = repeated_text.index(repeated_passage)
            second_start = repeated_text.rindex(repeated_passage)
            with Session(engine) as db:
                db.add(Evidence(
                    id=repeated_evidence_id, person_id=person_id, type="note",
                    evidence_kind="caregiver_report", epistemic_status="reported",
                    source_text=repeated_text, uploaded_by_caregiver_id=caregiver_id,
                    reported_by_caregiver_id=caregiver_id, collected_by_caregiver_id=caregiver_id,
                    reported_by_label="Sarah", source_type="caregiver_report",
                ))
                db.flush()
                db.add_all([
                    EvidenceObservation(
                        id=old_observation_id, person_id=person_id, evidence_id=repeated_evidence_id,
                        observation_kind="caregiver_report", epistemic_status="reported",
                        subject_label="Mum", attribute="fall", value_text="may have fallen",
                        source_passage=repeated_passage, source_span_start=first_start,
                        source_span_end=first_start + len(repeated_passage), negated=False,
                        hedge_marker="may", extraction_method="postgresql_regression",
                        extraction_version="test-v1", created_by_caregiver_id=caregiver_id,
                    ),
                    EvidenceObservation(
                        id=current_observation_id, person_id=person_id, evidence_id=repeated_evidence_id,
                        observation_kind="caregiver_report", epistemic_status="reported",
                        subject_label="Mum", attribute="fall", value_text="may have fallen",
                        source_passage=repeated_passage, source_span_start=second_start,
                        source_span_end=second_start + len(repeated_passage), negated=False,
                        hedge_marker="may", supersedes_observation_id=old_observation_id,
                        extraction_method="postgresql_regression", extraction_version="test-v1",
                        created_by_caregiver_id=caregiver_id,
                    ),
                ])
                db.flush()
                repeated_claim = create_cuaf_authorized_assertion(
                    db, person_id=person_id, caregiver_id=caregiver_id,
                    assertion_id=repeated_claim_id, field="fall",
                    assertion_kind="reported_observation",
                    asserted_value="Mum may have fallen.", source_label="Sarah",
                    source_text=repeated_text, evidence_ids=[repeated_evidence_id],
                    assertion_status="reported",
                )
                db.commit()
                repeated_claim_id = str(repeated_claim.id)

            repeated_payload = assessment_payload(repeated_evidence_id, repeated_passage)
            ambiguous_repeat = client.post(
                f"/api/v1/care-continuity/claims/{repeated_claim_id}/assessments",
                headers=headers, json=repeated_payload,
            )
            assert ambiguous_repeat.status_code == 422, ambiguous_repeat.text

            old_span_payload = assessment_payload(repeated_evidence_id, repeated_passage)
            old_span_payload["evidence_links"][0]["source_span_start"] = first_start
            old_span_payload["evidence_links"][0]["source_span_end"] = first_start + len(repeated_passage)
            superseded_source = client.post(
                f"/api/v1/care-continuity/claims/{repeated_claim_id}/assessments",
                headers=headers, json=old_span_payload,
            )
            assert superseded_source.status_code == 422, superseded_source.text

            current_span_payload = assessment_payload(repeated_evidence_id, repeated_passage)
            current_span_payload["evidence_links"][0]["source_span_start"] = second_start
            current_span_payload["evidence_links"][0]["source_span_end"] = second_start + len(repeated_passage)
            current_source = client.post(
                f"/api/v1/care-continuity/claims/{repeated_claim_id}/assessments",
                headers=headers, json=current_span_payload,
            )
            assert current_source.status_code == 201, current_source.text

            cross_old_evidence_id = str(uuid.uuid4())
            cross_correction_evidence_id = str(uuid.uuid4())
            cross_claim_id = str(uuid.uuid4())
            cross_old_observation_id = str(uuid.uuid4())
            cross_correction_observation_id = str(uuid.uuid4())
            cross_old_passage = "Sarah reported that Mum may have fallen."
            cross_correction_passage = "Sarah clarified that Mum did not fall."
            with Session(engine) as db:
                db.add_all([
                    Evidence(
                        id=cross_old_evidence_id, person_id=person_id, type="note",
                        evidence_kind="caregiver_report", epistemic_status="reported",
                        source_text=cross_old_passage, uploaded_by_caregiver_id=caregiver_id,
                        reported_by_caregiver_id=caregiver_id, collected_by_caregiver_id=caregiver_id,
                        reported_by_label="Sarah", source_type="caregiver_report",
                    ),
                    Evidence(
                        id=cross_correction_evidence_id, person_id=person_id, type="note",
                        evidence_kind="caregiver_report", epistemic_status="reported",
                        source_text=cross_correction_passage, uploaded_by_caregiver_id=caregiver_id,
                        reported_by_caregiver_id=caregiver_id, collected_by_caregiver_id=caregiver_id,
                        reported_by_label="Sarah", source_type="caregiver_report",
                    ),
                ])
                db.flush()
                db.add_all([
                    EvidenceObservation(
                        id=cross_old_observation_id, person_id=person_id, evidence_id=cross_old_evidence_id,
                        observation_kind="caregiver_report", epistemic_status="reported",
                        subject_label="Mum", attribute="fall", value_text="may have fallen",
                        source_passage=cross_old_passage, source_span_start=0,
                        source_span_end=len(cross_old_passage), negated=False, hedge_marker="may",
                        extraction_method="postgresql_regression", extraction_version="test-v1",
                        created_by_caregiver_id=caregiver_id,
                    ),
                    EvidenceObservation(
                        id=cross_correction_observation_id, person_id=person_id, evidence_id=cross_correction_evidence_id,
                        observation_kind="caregiver_report", epistemic_status="reported",
                        subject_label="Mum", attribute="fall", value_text="did not fall",
                        source_passage=cross_correction_passage, source_span_start=0,
                        source_span_end=len(cross_correction_passage), negated=True,
                        supersedes_observation_id=cross_old_observation_id,
                        extraction_method="postgresql_regression", extraction_version="test-v1",
                        created_by_caregiver_id=caregiver_id,
                    ),
                ])
                db.flush()
                create_cuaf_authorized_assertion(
                    db, person_id=person_id, caregiver_id=caregiver_id,
                    assertion_id=cross_claim_id, field="fall",
                    assertion_kind="reported_observation",
                    asserted_value="Mum may have fallen.", source_label="Sarah",
                    source_text=cross_old_passage, evidence_ids=[cross_old_evidence_id],
                    assertion_status="reported",
                )
                db.commit()
            cross_evidence_stale_claim = client.post(
                f"/api/v1/care-continuity/claims/{cross_claim_id}/assessments",
                headers=headers,
                json=assessment_payload(cross_old_evidence_id, cross_old_passage),
            )
            assert cross_evidence_stale_claim.status_code == 422, cross_evidence_stale_claim.text
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()
