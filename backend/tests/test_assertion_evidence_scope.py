from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.models.care import CareEvent, Caregiver, Evidence, Person
from app.models.collaboration import ConversationMessage, ConversationSession
from app.models.ai_output_governance import AIOutputLCRProposal
from app.schemas.care_continuity import CareAssertionCreate
from app.services.care_continuity import create_assertion
from app.services.change_detection import _assertion_dependency_snapshots


engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def setup_function():
    Base.metadata.create_all(bind=engine)


def teardown_function():
    Base.metadata.drop_all(bind=engine)


def test_assertion_evidence_links_must_belong_to_active_care_record():
    db = TestingSessionLocal()
    try:
        for person_id, caregiver_id in (
            ("assertion-person-a", "assertion-caregiver-a"),
            ("assertion-person-b", "assertion-caregiver-b"),
        ):
            db.add(Person(id=person_id, name=person_id))
            db.add(Caregiver(
                id=caregiver_id,
                name=caregiver_id,
                email=f"{caregiver_id}@example.invalid",
                relationship="Family",
                person_id=person_id,
            ))
        db.flush()
        db.add_all([
            Evidence(
                id="assertion-evidence-a",
                person_id="assertion-person-a",
                type="note",
                evidence_kind="caregiver_report",
                epistemic_status="caregiver_reported",
                source_text="Caregiver observed reduced meal intake.",
                uploaded_by_caregiver_id="assertion-caregiver-a",
                reported_by_caregiver_id="assertion-caregiver-a",
                reported_by_label="Caregiver",
                source_type="caregiver_report",
            ),
            Evidence(
                id="assertion-evidence-b",
                person_id="assertion-person-b",
                type="note",
                evidence_kind="caregiver_report",
                epistemic_status="caregiver_reported",
                source_text="Private note from another care record.",
                uploaded_by_caregiver_id="assertion-caregiver-b",
                reported_by_caregiver_id="assertion-caregiver-b",
                reported_by_label="Caregiver",
                source_type="caregiver_report",
            ),
            Evidence(
                id="assertion-evidence-deleted",
                person_id="assertion-person-a",
                type="note",
                evidence_kind="caregiver_report",
                epistemic_status="caregiver_reported",
                source_text="Caregiver-deleted source must not support a new accepted assertion.",
                uploaded_by_caregiver_id="assertion-caregiver-a",
                reported_by_caregiver_id="assertion-caregiver-a",
                reported_by_label="Caregiver",
                source_type="caregiver_report",
                evidence_status="deleted_by_caregiver",
            ),
        ])
        db.commit()

        payload = {
            "person_id": "assertion-person-a",
            "subject_type": "care_recipient",
            "subject_id": "assertion-person-a",
            "field": "meal_intake",
            "assertion_kind": "time_bound_observation",
            "epistemic_state": "observed",
            "asserted_value": "Left half the meal",
            "source_label": "Caregiver observation",
            "source_text": "Half the meal remained after eating.",
            "observed_at": datetime.now(timezone.utc),
        }
        foreign = CareAssertionCreate(**{**payload, "evidence_ids": ["assertion-evidence-b"]})
        with pytest.raises(HTTPException) as error:
            create_assertion(db, foreign)
        assert error.value.status_code == 422
        assert "belong to the same care record" in error.value.detail

        deleted_source = CareAssertionCreate(**{
            **payload, "evidence_ids": ["assertion-evidence-deleted"],
        })
        with pytest.raises(HTTPException) as deleted_error:
            create_assertion(db, deleted_source)
        assert deleted_error.value.status_code == 422
        assert "active" in deleted_error.value.detail

        missing_source = CareAssertionCreate(**{
            **payload, "evidence_ids": ["assertion-evidence-does-not-exist"],
        })
        with pytest.raises(HTTPException) as missing_error:
            create_assertion(db, missing_source)
        assert missing_error.value.status_code == 422
        assert "missing" in missing_error.value.detail.lower()

        accepted = create_assertion(
            db,
            CareAssertionCreate(**{**payload, "evidence_ids": ["assertion-evidence-a"]}),
        )
        assert accepted.epistemic_state == "observed"
        assert accepted.assertion_status == "reported"
        assert accepted.evidence_ids == ["assertion-evidence-a"]
    finally:
        db.close()



def test_companion_message_provenance_must_resolve_inside_assertion_person_scope():
    db = TestingSessionLocal()
    try:
        db.add_all([
            Person(id="message-scope-person-a", name="Person A"),
            Person(id="message-scope-person-b", name="Person B"),
            Caregiver(
                id="message-scope-caregiver-a", name="Caregiver A",
                email="message-scope-a@example.invalid", relationship="Family",
                person_id="message-scope-person-a",
            ),
            Caregiver(
                id="message-scope-caregiver-b", name="Caregiver B",
                email="message-scope-b@example.invalid", relationship="Family",
                person_id="message-scope-person-b",
            ),
        ])
        db.flush()
        db.add_all([
            ConversationSession(
                id="message-scope-session-a", person_id="message-scope-person-a",
                caregiver_id="message-scope-caregiver-a", status="active",
            ),
            ConversationSession(
                id="message-scope-session-b", person_id="message-scope-person-b",
                caregiver_id="message-scope-caregiver-b", status="active",
            ),
        ])
        db.flush()
        db.add_all([
            ConversationMessage(
                id="message-scope-message-a", session_id="message-scope-session-a",
                role="user", content="Caregiver A's original report.",
            ),
            ConversationMessage(
                id="message-scope-message-b", session_id="message-scope-session-b",
                role="user", content="Private report from Person B.",
            ),
        ])
        db.commit()

        foreign_source = CareAssertionCreate(
            person_id="message-scope-person-a",
            subject_type="person", subject_id="message-scope-person-a",
            field="care_record_note", asserted_value="Private report from Person B",
            source_label="Companion message", source_text="Private report from Person B.",
            source_conversation_id="message-scope-session-b",
            source_message_id="message-scope-message-b",
        )
        with pytest.raises(HTTPException) as error:
            create_assertion(db, foreign_source)
        assert error.value.status_code == 422
        assert "same care record" in error.value.detail

        valid_source = CareAssertionCreate(
            person_id="message-scope-person-a",
            subject_type="person", subject_id="message-scope-person-a",
            field="care_record_note", asserted_value="Caregiver A's original report",
            source_label="Companion message", source_text="Caregiver A's original report.",
            source_conversation_id="message-scope-session-a",
            source_message_id="message-scope-message-a",
        )
        assertion = create_assertion(db, valid_source)
        assert assertion.person_id == "message-scope-person-a"
        assert assertion.source_conversation_id == "message-scope-session-a"
        assert assertion.source_message_id == "message-scope-message-a"
    finally:
        db.close()


def test_companion_proposal_provenance_must_resolve_inside_assertion_person_scope():
    db = TestingSessionLocal()
    try:
        db.add_all([
            Person(id="proposal-scope-person-a", name="Person A"),
            Person(id="proposal-scope-person-b", name="Person B"),
            Caregiver(
                id="proposal-scope-caregiver-a", name="Caregiver A",
                email="proposal-scope-a@example.invalid", relationship="Family",
                person_id="proposal-scope-person-a",
            ),
            Caregiver(
                id="proposal-scope-caregiver-b", name="Caregiver B",
                email="proposal-scope-b@example.invalid", relationship="Family",
                person_id="proposal-scope-person-b",
            ),
        ])
        db.flush()
        db.add(AIOutputLCRProposal(
            id="proposal-scope-proposal-b",
            person_id="proposal-scope-person-b",
            caregiver_id="proposal-scope-caregiver-b",
            proposal_type="companion_care_observation",
            proposed_change_json={"asserted_value": "Private report from Person B"},
            source_event_ids_json=[],
            source_evidence_ids_json=[],
            uncertainty_json={},
            status="pending_authorization",
        ))
        db.add(ConversationSession(
            id="proposal-scope-session-b",
            person_id="proposal-scope-person-b",
            caregiver_id="proposal-scope-caregiver-b",
            status="active",
        ))
        db.flush()
        db.add(ConversationMessage(
            id="proposal-scope-message-b",
            session_id="proposal-scope-session-b",
            role="user",
            content="Private report from Person B.",
        ))
        db.add(AIOutputLCRProposal(
            id="proposal-scope-misbound-proposal-a",
            person_id="proposal-scope-person-a",
            caregiver_id="proposal-scope-caregiver-a",
            proposal_type="companion_care_observation",
            proposed_change_json={"asserted_value": "Cross-person source"},
            source_event_ids_json=[],
            source_evidence_ids_json=[],
            uncertainty_json={},
            source_conversation_id="proposal-scope-session-b",
            source_message_id="proposal-scope-message-b",
            status="pending_authorization",
        ))
        db.commit()

        foreign_proposal = CareAssertionCreate(
            person_id="proposal-scope-person-a",
            subject_type="person", subject_id="proposal-scope-person-a",
            field="care_record_note", asserted_value="Private report from Person B",
            source_label="Companion proposal", source_text="Private report from Person B.",
            source_proposal_id="proposal-scope-proposal-b",
        )
        with pytest.raises(HTTPException) as error:
            create_assertion(db, foreign_proposal)
        assert error.value.status_code == 422
        assert "source_proposal_id" in error.value.detail

        misbound_proposal = CareAssertionCreate(
            person_id="proposal-scope-person-a",
            subject_type="person", subject_id="proposal-scope-person-a",
            field="care_record_note", asserted_value="Cross-person source",
            source_label="Companion proposal", source_text="Cross-person source.",
            source_proposal_id="proposal-scope-misbound-proposal-a",
        )
        with pytest.raises(HTTPException) as lineage_error:
            create_assertion(db, misbound_proposal)
        assert lineage_error.value.status_code == 422
        assert "original message" in lineage_error.value.detail
    finally:
        db.close()

def test_companion_caregiver_report_proposal_stays_reported_while_qwen_summary_stays_inferred():
    db = TestingSessionLocal()
    try:
        person = Person(id="proposal-epistemic-person", name="Care recipient")
        caregiver = Caregiver(
            id="proposal-epistemic-caregiver",
            name="Caregiver",
            email="proposal-epistemic@example.invalid",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        session = ConversationSession(
            id="proposal-epistemic-session",
            person_id=person.id,
            caregiver_id=caregiver.id,
            status="active",
        )
        db.add(session)
        db.flush()
        message = ConversationMessage(
            id="proposal-epistemic-message",
            session_id=session.id,
            role="user",
            content="She ate less at breakfast today.",
        )
        event = CareEvent(
            id="proposal-epistemic-event",
            person_id=person.id,
            event_type="daily_observation",
            status="recorded",
            title="Caregiver report",
            description="Caregiver reported reduced breakfast intake.",
            evidence_ids=[],
            created_by_caregiver_id=caregiver.id,
        )
        db.add_all([message, event])
        db.flush()
        caregiver_proposal = AIOutputLCRProposal(
            id="proposal-epistemic-caregiver-proposal",
            person_id=person.id,
            caregiver_id=caregiver.id,
            proposal_type="companion_care_observation",
            proposed_change_json={"asserted_value": "She ate less at breakfast today."},
            source_event_ids_json=[],
            source_evidence_ids_json=[],
            uncertainty_json={},
            source_conversation_id=session.id,
            source_message_id=message.id,
            status="pending_authorization",
        )
        qwen_proposal = AIOutputLCRProposal(
            id="proposal-epistemic-qwen-proposal",
            person_id=person.id,
            caregiver_id=caregiver.id,
            proposal_type="qwen_assistance_summary",
            proposed_change_json={"asserted_value": "The saved record describes reduced breakfast intake."},
            source_event_ids_json=[event.id],
            source_evidence_ids_json=[],
            uncertainty_json={},
            status="pending_authorization",
        )
        db.add_all([caregiver_proposal, qwen_proposal])
        db.commit()

        caregiver_assertion = create_assertion(
            db,
            CareAssertionCreate(
                person_id=person.id,
                subject_type="person",
                subject_id=person.id,
                field="meal_intake",
                assertion_kind="time_bound_observation",
                epistemic_state="reported",
                asserted_value="She ate less at breakfast today.",
                source_label="Caregiver-reviewed Companion report",
                source_text="She ate less at breakfast today.",
                source_conversation_id=session.id,
                source_message_id=message.id,
                source_proposal_id=caregiver_proposal.id,
                created_by_caregiver_id=caregiver.id,
            ),
            commit=False,
        )
        assert caregiver_assertion.epistemic_state == "reported"

        qwen_assertion = create_assertion(
            db,
            CareAssertionCreate(
                person_id=person.id,
                subject_type="person",
                subject_id=person.id,
                field="care_record_summary",
                assertion_kind="ai_assisted_summary",
                epistemic_state="reported",
                asserted_value="The saved record describes reduced breakfast intake.",
                source_label="Caregiver-approved Qwen summary",
                source_text="AI-generated interpretation approved by caregiver.",
                source_event_id=event.id,
                source_proposal_id=qwen_proposal.id,
                created_by_caregiver_id=caregiver.id,
            ),
            commit=False,
        )
        assert qwen_assertion.epistemic_state == "inferred"
    finally:
        db.close()

def test_assertion_change_lineage_tracks_companion_message_and_proposal_lifecycle():
    db = TestingSessionLocal()
    try:
        person = Person(id="proposal-lineage-person", name="Care recipient")
        caregiver = Caregiver(
            id="proposal-lineage-caregiver",
            name="Caregiver",
            email="proposal-lineage@example.invalid",
            relationship="Family",
            person_id=person.id,
        )
        db.add_all([person, caregiver])
        db.flush()
        session = ConversationSession(
            id="proposal-lineage-session",
            person_id=person.id,
            caregiver_id=caregiver.id,
            status="active",
        )
        db.add(session)
        db.flush()
        message = ConversationMessage(
            id="proposal-lineage-message",
            session_id=session.id,
            role="user",
            content="She needed help standing this morning.",
        )
        proposal = AIOutputLCRProposal(
            id="proposal-lineage-proposal",
            person_id=person.id,
            caregiver_id=caregiver.id,
            proposal_type="companion_care_observation",
            proposed_change_json={"asserted_value": "She needed help standing this morning."},
            source_event_ids_json=[],
            source_evidence_ids_json=[],
            source_conversation_id=session.id,
            source_message_id=message.id,
            status="accepted",
        )
        db.add_all([message, proposal])
        db.flush()
        assertion = create_assertion(
            db,
            CareAssertionCreate(
                person_id=person.id,
                subject_type="person",
                subject_id=person.id,
                field="mobility",
                assertion_kind="time_bound_observation",
                epistemic_state="reported",
                asserted_value="She needed help standing this morning.",
                source_label="Caregiver-reviewed Companion report",
                source_text="She needed help standing this morning.",
                source_conversation_id=session.id,
                source_message_id=message.id,
                source_proposal_id=proposal.id,
                observed_at=datetime.now(timezone.utc),
                created_by_caregiver_id=caregiver.id,
            ),
            commit=False,
        )
        db.flush()

        snapshots, eligible = _assertion_dependency_snapshots(db, person.id, [assertion])
        assert assertion.id in eligible
        assert snapshots[assertion.id]["source_message"]["content_sha256"]
        assert snapshots[assertion.id]["source_proposal"]["status"] == "accepted"

        proposal.status = "rejected"
        db.flush()
        rejected_snapshots, rejected_eligible = _assertion_dependency_snapshots(
            db, person.id, [assertion]
        )
        assert assertion.id not in rejected_eligible
        assert rejected_snapshots[assertion.id]["lineage_valid"] is False

        proposal.status = "accepted"
        message.role = "assistant"
        db.flush()
        changed_message_snapshots, changed_message_eligible = _assertion_dependency_snapshots(
            db, person.id, [assertion]
        )
        assert assertion.id not in changed_message_eligible
        assert changed_message_snapshots[assertion.id]["lineage_valid"] is False
    finally:
        db.close()

