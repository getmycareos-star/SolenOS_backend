from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import os
import uuid
from threading import Barrier, current_thread
from urllib.parse import urlparse

import pytest
from sqlalchemy import create_engine, delete, insert, inspect, text
from sqlalchemy.orm import sessionmaker

from app.models.care import CareEvent, Caregiver, Correction, Evidence, Person
from app.models.change import Baseline, Change, Pattern, Situation
from app.models.capture_analysis import CaptureAnalysis
from app.core.change_enums import (
    BaselineType, BaselineConfidence, ChangeType, PatternType,
    PatternStrength, SituationType, SituationState,
)
from app.models.action import Action
from app.models.collaboration import ConversationMessage, ConversationSession
from app.models.care_continuity import CareAssertion, CareContinuityExecutionReceipt, CareRecordRelationship, CareStateRevision, CareDependencyReassessment, EvidenceClaimAssessment, EvidenceClaimDependency, EvidenceObservation, EvidenceReviewRecord, CareDeltaRun, CareActionOutcome, EvidenceFreshnessPolicy, EvidenceFreshnessAssessment, EvidenceCompletenessPolicy, EvidenceCompletenessAssessment
from app.models.uncertainty import Contradiction
from app.models.appointment_workspace import AppointmentWorkspaceRecord, AppointmentWorkspaceRevision
from app.models.privacy_delivery import HandoffDraft, HandoffDraftRevision, HandoffRecord
from app.models.open_loop import OpenLoopRecord
from app.services import care_continuity_execution as execution
from app.services.care_continuity_execution import _handoff_snapshot_dependency_edges
from app.services.care_continuity_execution import _appointment_workspace_revision_dependency_edges
from app.services.care_continuity import get_freshness


class _Query:
    def __init__(self, row):
        self.row = row
        self.limit_value = None
        self.for_update_options = None

    def filter(self, *args):
        return self

    def first(self):
        return self.row

    def all(self):
        if self.row is None:
            return []
        if isinstance(self.row, (list, tuple)):
            rows = list(self.row)
        else:
            rows = [self.row]
        return rows[:self.limit_value] if self.limit_value is not None else rows

    def count(self):
        if self.row is None:
            return 0
        return len(self.row) if isinstance(self.row, (list, tuple)) else 1

    def order_by(self, *args):
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def with_for_update(self, **kwargs):
        self.for_update_options = kwargs
        return self


def _session(rows):
    db = Mock()
    db.query.side_effect = lambda model: _Query(rows.get(model))
    return db



def test_correction_dependency_scan_fails_closed_when_canonical_fact_lineage_schema_is_missing(monkeypatch):
    db = _session({})
    bind = SimpleNamespace(dialect=SimpleNamespace(name=None))
    db.get_bind.return_value = bind

    class Inspector:
        def has_table(self, name):
            return name == "care_facts"

    monkeypatch.setattr(execution, "inspect", lambda _bind: Inspector())

    edges, incomplete = execution._load_correction_dependency_edges(
        db, person_id="person-missing-fact-lineage",
    )

    assert edges == []
    assert incomplete is True


def test_lcr_correction_gates_only_reference_declared_dependency_graph_types():
    from app.services.lcr_context import SOURCE_SPECS, _LCR_SOURCE_DEPENDENCY_TYPES

    assert set(_LCR_SOURCE_DEPENDENCY_TYPES).issubset(set(SOURCE_SPECS))
    assert set(_LCR_SOURCE_DEPENDENCY_TYPES.values()).issubset(
        set(execution._DEPENDENCY_TARGET_TABLES)
    )
    assert _LCR_SOURCE_DEPENDENCY_TYPES["events"] == "care_event"
    assert _LCR_SOURCE_DEPENDENCY_TYPES["evidence"] == "evidence"
    assert _LCR_SOURCE_DEPENDENCY_TYPES["evidence_observations"] == "evidence_observation"
    assert _LCR_SOURCE_DEPENDENCY_TYPES["evidence_reviews"] == "evidence_review_record"


def test_snapshot_fingerprint_changes_when_reviewed_content_changes():
    first = execution._snapshot_fingerprint({"purpose": "neurology", "questions": ["A", "B"]})
    same_content = execution._snapshot_fingerprint({"questions": ["A", "B"], "purpose": "neurology"})
    changed_content = execution._snapshot_fingerprint({"purpose": "neurology", "questions": ["A", "C"]})

    assert first == same_content
    assert first != changed_content


def test_shared_coordinator_validates_lineage_and_leaves_transaction_to_caller(monkeypatch):
    person = SimpleNamespace(id="person-1")
    event = SimpleNamespace(id="event-1", evidence_ids=["evidence-1"])
    evidence = SimpleNamespace(id="evidence-1", person_id="person-1")
    db = _session({Person: person, CareEvent: event, Evidence: evidence})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-1",
        workflow="daily_capture_review",
        source_event_id="event-1",
        source_evidence_id="evidence-1",
    )

    assert result["contract_version"] == "1.1"
    assert result["stages"]["source_preservation"] == "verified"
    assert result["stages"]["evidence"] == "verified"
    assert result["stages"]["reconciliation"] == "completed_in_caller_transaction"
    assert result["transaction_owner"] == "caller"
    reconciled.assert_called_once_with(db, "person-1", None, protected_assertion_ids=None)
    assert db.flush.call_count == 2
    db.commit.assert_not_called()
    db.rollback.assert_not_called()


def test_shared_coordinator_records_degraded_cide_reconciliation_without_false_completion(monkeypatch):
    person = SimpleNamespace(id="person-degraded")
    event = SimpleNamespace(id="event-degraded", evidence_ids=["evidence-degraded"])
    evidence = SimpleNamespace(id="evidence-degraded", person_id="person-degraded")
    db = _session({Person: person, CareEvent: event, Evidence: evidence})
    monkeypatch.setattr(
        execution,
        "reconcile_person_change_intelligence",
        Mock(return_value={
            "status": "degraded",
            "stage_statuses": {
                "event_change_detection": "completed",
                "cide_decision_engine": "failed",
                "proactive_communications": "completed",
            },
        }),
    )

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-degraded",
        workflow="daily_capture_review",
        source_event_id="event-degraded",
        source_evidence_id="evidence-degraded",
    )

    assert result["lifecycle_status"] == "degraded_in_caller_transaction"
    assert result["stages"]["event_change_detection"] == "completed"
    assert result["stages"]["cide_decision_engine"] == "failed"
    assert result["stages"]["reconciliation"] == "degraded_in_caller_transaction"
    receipt = next(
        item for call in db.add.call_args_list
        for item in call.args
        if isinstance(item, CareContinuityExecutionReceipt)
    )
    assert receipt.status == "degraded_in_caller_transaction"
    assert receipt.completed_in_caller_transaction_at is None
    assert receipt.reconciliation_staged_at is None
    db.commit.assert_not_called()


def test_shared_coordinator_does_not_block_saved_care_for_noncritical_notification_failure(monkeypatch):
    person = SimpleNamespace(id="person-notification-failure")
    event = SimpleNamespace(id="event-notification-failure", evidence_ids=["evidence-notification-failure"])
    evidence = SimpleNamespace(id="evidence-notification-failure", person_id="person-notification-failure")
    db = _session({Person: person, CareEvent: event, Evidence: evidence})
    monkeypatch.setattr(
        execution,
        "reconcile_person_change_intelligence",
        Mock(return_value={
            "status": "completed_with_noncritical_failure",
            "stage_statuses": {
                "cide_decision_engine": "completed",
                "proactive_communications": "failed_noncritical",
            },
        }),
    )

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-notification-failure",
        workflow="daily_capture_review",
        source_event_id="event-notification-failure",
        source_evidence_id="evidence-notification-failure",
    )

    assert result["lifecycle_status"] == "completed_in_caller_transaction"
    assert result["stages"]["reconciliation"] == "completed_in_caller_transaction"
    assert result["stages"]["proactive_communications"] == "failed_noncritical"
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_cross_person_source_before_reconciliation(monkeypatch):
    person = SimpleNamespace(id="person-1")
    db = _session({Person: person, CareEvent: None, Evidence: None})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(execution.CareContinuityExecutionError):
        execution.execute_care_continuity_reconciliation(
            db,
            "person-1",
            workflow="document_candidate_review",
            source_evidence_id="evidence-owned-by-another-person",
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_unlinked_event_and_evidence(monkeypatch):
    person = SimpleNamespace(id="person-1")
    event = SimpleNamespace(id="event-1", evidence_ids=["different-evidence"])
    evidence = SimpleNamespace(id="evidence-1", person_id="person-1")
    db = _session({Person: person, CareEvent: event, Evidence: evidence})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(execution.CareContinuityExecutionError, match="not linked"):
        execution.execute_care_continuity_reconciliation(
            db,
            "person-1",
            workflow="daily_capture_review",
            source_event_id="event-1",
            source_evidence_id="evidence-1",
        )

    reconciled.assert_not_called()


def test_shared_coordinator_validates_companion_source_message_and_caregiver(monkeypatch):
    person = SimpleNamespace(id="person-1")
    conversation = SimpleNamespace(
        id="conversation-1",
        person_id="person-1",
        caregiver_id="caregiver-1",
    )
    message = SimpleNamespace(
        id="message-1",
        session_id="conversation-1",
        role="user",
    )
    db = _session({
        Person: person,
        ConversationSession: conversation,
        ConversationMessage: message,
    })
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-1",
        workflow="companion_care_update_review",
        source_caregiver_id="caregiver-1",
        source_message_id="message-1",
        source_conversation_id="conversation-1",
    )

    assert result["stages"]["source_message"] == "verified"
    assert result["stages"]["evidence"] == "not_applicable"
    reconciled.assert_called_once_with(db, "person-1", None, protected_assertion_ids=None)
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_companion_message_from_another_caregiver(monkeypatch):
    person = SimpleNamespace(id="person-1")
    conversation = SimpleNamespace(
        id="conversation-1",
        person_id="person-1",
        source_caregiver_id="different-caregiver",
    )
    db = _session({Person: person, ConversationSession: None, ConversationMessage: None})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(execution.CareContinuityExecutionError, match="conversation"):
        execution.execute_care_continuity_reconciliation(
            db,
            "person-1",
            workflow="companion_care_update_review",
            source_caregiver_id="caregiver-1",
            source_message_id="message-1",
            source_conversation_id="conversation-1",
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_shared_coordinator_blocks_correction_when_dependency_graph_cannot_be_verified(monkeypatch):
    person = SimpleNamespace(id="person-1")
    correction = SimpleNamespace(
        id="correction-1",
        person_id="person-1",
        caregiver_id="caregiver-1",
        target_type="care_event",
        target_id="event-1",
    )
    target_event = SimpleNamespace(id="event-1", person_id="person-1", evidence_ids=[])
    db = _session({Person: person, Correction: correction, CareEvent: target_event})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-1",
        workflow="care_record_correction",
        source_caregiver_id="caregiver-1",
        correction_id="correction-1",
    )

    assert result["correction_id"] == "correction-1"
    assert result["lifecycle_status"] == "blocked_incomplete_dependency_impact"
    assert result["stages"]["typed_dependency_impact"] == "incomplete_fail_closed"
    assert result["stages"]["reconciliation"] == "blocked_incomplete_dependency_impact"
    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_correction_from_another_caregiver(monkeypatch):
    person = SimpleNamespace(id="person-1")
    correction = SimpleNamespace(
        id="correction-1",
        person_id="person-1",
        caregiver_id="different-caregiver",
    )
    db = _session({Person: person, Correction: correction})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(execution.CareContinuityExecutionError, match="authenticated caregiver"):
        execution.execute_care_continuity_reconciliation(
            db,
            "person-1",
            workflow="care_record_correction",
            source_caregiver_id="caregiver-1",
            correction_id="correction-1",
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_shared_coordinator_validates_source_assertion_scope(monkeypatch):
    person = SimpleNamespace(id="person-1")
    assertion = SimpleNamespace(
        id="assertion-1",
        person_id="person-1",
        evidence_ids=[],
        source_event_id=None,
        source_message_id=None,
        source_conversation_id=None,
    )
    db = _session({Person: person, CareAssertion: assertion})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-1",
        workflow="care_assertion_review",
        source_assertion_id="assertion-1",
    )

    assert result["source_assertion_id"] == "assertion-1"
    assert result["stages"]["reconciliation"] == "completed_in_caller_transaction"
    reconciled.assert_called_once_with(db, "person-1", None, protected_assertion_ids=["assertion-1"])
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_assertion_with_cross_person_evidence(monkeypatch):
    person = SimpleNamespace(id="person-1")
    assertion = SimpleNamespace(
        id="assertion-1",
        person_id="person-1",
        evidence_ids=["evidence-from-person-2"],
        source_event_id=None,
        source_message_id=None,
        source_conversation_id=None,
    )
    db = _session({Person: person, CareAssertion: assertion, Evidence: None})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(execution.CareContinuityExecutionError, match="outside this care record"):
        execution.execute_care_continuity_reconciliation(
            db,
            "person-1",
            workflow="care_assertion_review",
            source_assertion_id="assertion-1",
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_evidence_not_in_assertion_lineage(monkeypatch):
    person = SimpleNamespace(id="person-1")
    assertion = SimpleNamespace(
        id="assertion-1",
        person_id="person-1",
        evidence_ids=["evidence-1"],
        source_event_id=None,
        source_message_id=None,
        source_conversation_id=None,
    )
    evidence = SimpleNamespace(id="evidence-2", person_id="person-1")
    db = _session({Person: person, CareAssertion: assertion, Evidence: evidence})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(execution.CareContinuityExecutionError, match="not part of the source assertion"):
        execution.execute_care_continuity_reconciliation(
            db,
            "person-1",
            workflow="care_assertion_review",
            source_assertion_id="assertion-1",
            source_evidence_id="evidence-2",
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_assertion_companion_session_outside_reviewing_caregiver(monkeypatch):
    person = SimpleNamespace(id="person-1")
    assertion = SimpleNamespace(
        id="assertion-1",
        person_id="person-1",
        evidence_ids=[],
        source_event_id=None,
        source_message_id="message-1",
        source_conversation_id="conversation-1",
    )
    message = SimpleNamespace(
        id="message-1",
        session_id="conversation-1",
        role="user",
    )
    db = _session({
        Person: person,
        CareAssertion: assertion,
        ConversationSession: None,
        ConversationMessage: message,
    })
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(execution.CareContinuityExecutionError, match="Companion message"):
        execution.execute_care_continuity_reconciliation(
            db,
            "person-1",
            workflow="care_assertion_review",
            source_caregiver_id="caregiver-1",
            source_assertion_id="assertion-1",
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_assertion_with_cross_person_source_event(monkeypatch):
    person = SimpleNamespace(id="person-1")
    assertion = SimpleNamespace(
        id="assertion-1",
        person_id="person-1",
        evidence_ids=[],
        source_event_id="event-from-person-2",
        source_message_id=None,
        source_conversation_id=None,
    )
    db = _session({Person: person, CareAssertion: assertion, CareEvent: None})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(execution.CareContinuityExecutionError, match="outside this care record"):
        execution.execute_care_continuity_reconciliation(
            db,
            "person-1",
            workflow="care_assertion_review",
            source_assertion_id="assertion-1",
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_assertion_from_another_person(monkeypatch):
    person = SimpleNamespace(id="person-1")
    db = _session({Person: person, CareAssertion: None})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(execution.CareContinuityExecutionError, match="another care record"):
        execution.execute_care_continuity_reconciliation(
            db,
            "person-1",
            workflow="care_assertion_review",
            source_assertion_id="assertion-from-another-person",
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()



def test_shared_coordinator_validates_appointment_workspace_revision_and_keeps_caller_transaction(monkeypatch):
    person = SimpleNamespace(id="person-1")
    workspace = SimpleNamespace(
        id="workspace-1",
        person_id="person-1",
        created_by_caregiver_id="caregiver-1",
        version_number=1,
    )
    revision = SimpleNamespace(
        id="revision-1",
        record_id="workspace-1",
        person_id="person-1",
        changed_by_caregiver_id="caregiver-1",
        revision_number=1,
        payload={"summary": "Reviewed appointment outcome"},
    )
    db = _session({
        Person: person,
        AppointmentWorkspaceRecord: workspace,
        AppointmentWorkspaceRevision: revision,
    })
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-1",
        workflow="appointment_outcome_review",
        source_caregiver_id="caregiver-1",
        source_appointment_workspace_id="workspace-1",
        source_appointment_workspace_revision_id="revision-1",
    )

    assert result["source_appointment_workspace_id"] == "workspace-1"
    assert result["source_appointment_workspace_revision_id"] == "revision-1"
    assert result["stages"]["reconciliation"] == "completed_in_caller_transaction"
    reconciled.assert_called_once_with(db, "person-1", None, protected_assertion_ids=None)
    db.commit.assert_not_called()
    db.rollback.assert_not_called()


def test_shared_coordinator_rejects_superseded_appointment_workspace_revision(monkeypatch):
    person = SimpleNamespace(id="person-1")
    workspace = SimpleNamespace(id="workspace-1", person_id="person-1", version_number=4)
    revision = SimpleNamespace(id="revision-3", record_id="workspace-1", person_id="person-1",
        changed_by_caregiver_id="caregiver-1", revision_number=3)
    db = _session({Person: person, AppointmentWorkspaceRecord: workspace, AppointmentWorkspaceRevision: revision})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)
    with pytest.raises(execution.CareContinuityExecutionError, match="superseded"):
        execution.execute_care_continuity_reconciliation(db, "person-1",
            workflow="appointment_outcome_review", source_caregiver_id="caregiver-1",
            source_appointment_workspace_id="workspace-1",
            source_appointment_workspace_revision_id="revision-3")
    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_appointment_revision_from_another_person(monkeypatch):
    person = SimpleNamespace(id="person-1")
    workspace = SimpleNamespace(id="workspace-1", person_id="person-1")
    db = _session({
        Person: person,
        AppointmentWorkspaceRecord: workspace,
        AppointmentWorkspaceRevision: None,
    })
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(execution.CareContinuityExecutionError, match="another care record"):
        execution.execute_care_continuity_reconciliation(
            db,
            "person-1",
            workflow="appointment_outcome_review",
            source_appointment_workspace_id="workspace-1",
            source_appointment_workspace_revision_id="revision-from-another-person",
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_incomplete_appointment_revision_reference(monkeypatch):
    person = SimpleNamespace(id="person-1")
    db = _session({Person: person})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(execution.CareContinuityExecutionError, match="supplied together"):
        execution.execute_care_continuity_reconciliation(
            db,
            "person-1",
            workflow="appointment_outcome_review",
            source_appointment_workspace_id="workspace-1",
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()



def test_shared_coordinator_validates_multiple_persisted_source_events(monkeypatch):
    person = SimpleNamespace(id="person-1")
    event_one = SimpleNamespace(id="event-1", person_id="person-1", evidence_ids=[])
    event_two = SimpleNamespace(id="event-2", person_id="person-1", evidence_ids=[])
    db = Mock()
    db.query.side_effect = [
        _Query(person),
        _Query(event_one),
        _Query(event_two),
        _Query(None),  # no prior idempotency receipt
    ]
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-1",
        workflow="qwen_assistance_summary_review",
        source_event_ids=["event-1", "event-2"],
    )

    assert result["source_event_id"] is None
    assert result["source_event_ids"] == ["event-1", "event-2"]
    assert result["stages"]["reconciliation"] == "completed_in_caller_transaction"
    reconciled.assert_called_once_with(db, "person-1", None, protected_assertion_ids=None)
    db.commit.assert_not_called()
    db.rollback.assert_not_called()


def test_shared_coordinator_validates_read_only_handoff_draft_without_reconciliation(monkeypatch):
    person = SimpleNamespace(id="person-1")
    draft = SimpleNamespace(
        id="draft-1",
        person_id="person-1",
        caregiver_id="caregiver-1",
        revision_number=3,
    )
    revision = SimpleNamespace(
        id="draft-revision-1",
        draft_id="draft-1",
        person_id="person-1",
        caregiver_id="caregiver-1",
        revision_number=3,
        content={"sections": []},
        source_snapshot={"source_records": []},
    )
    db = _session({Person: person, HandoffDraft: draft, HandoffDraftRevision: revision})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-1",
        workflow="handoff_draft_approval",
        source_caregiver_id="caregiver-1",
        source_handoff_draft_id="draft-1",
        source_handoff_draft_revision_number=3,
        reconcile_lcr=False,
    )

    assert result["stages"]["handoff_draft"] == "verified"
    assert result["stages"]["handoff_draft_revision"] == "verified"
    assert result["stages"]["reconciliation"] == "not_applicable_read_only_output"
    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_superseded_handoff_draft_revision(monkeypatch):
    person = SimpleNamespace(id="person-1")
    draft = SimpleNamespace(id="draft-1", person_id="person-1", caregiver_id="caregiver-1", revision_number=4)
    revision = SimpleNamespace(id="draft-revision-3", draft_id="draft-1", person_id="person-1",
        caregiver_id="caregiver-1", revision_number=3)
    db = _session({Person: person, HandoffDraft: draft, HandoffDraftRevision: revision})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)
    with pytest.raises(execution.CareContinuityExecutionError, match="superseded"):
        execution.execute_care_continuity_reconciliation(db, "person-1",
            workflow="handoff_draft_approval", source_caregiver_id="caregiver-1",
            source_handoff_draft_id="draft-1", source_handoff_draft_revision_number=3,
            reconcile_lcr=False)
    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_handoff_draft_from_another_caregiver(monkeypatch):
    person = SimpleNamespace(id="person-1")
    db = _session({Person: person, HandoffDraft: None, HandoffDraftRevision: None})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(execution.CareContinuityExecutionError, match="another care record or caregiver"):
        execution.execute_care_continuity_reconciliation(
            db,
            "person-1",
            workflow="handoff_draft_approval",
            source_caregiver_id="caregiver-1",
            source_handoff_draft_id="draft-owned-by-another-caregiver",
            source_handoff_draft_revision_number=3,
            reconcile_lcr=False,
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_incomplete_handoff_revision_reference(monkeypatch):
    person = SimpleNamespace(id="person-1")
    db = _session({Person: person})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(execution.CareContinuityExecutionError, match="supplied together"):
        execution.execute_care_continuity_reconciliation(
            db,
            "person-1",
            workflow="handoff_draft_approval",
            source_handoff_draft_id="draft-1",
            reconcile_lcr=False,
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_appointment_revision_from_another_caregiver(monkeypatch):
    person = SimpleNamespace(id="person-1")
    workspace = SimpleNamespace(
        id="workspace-1",
        person_id="person-1",
        created_by_caregiver_id="caregiver-1",
    )
    revision = SimpleNamespace(
        id="revision-1",
        record_id="workspace-1",
        person_id="person-1",
        changed_by_caregiver_id="different-caregiver",
    )
    db = _session({
        Person: person,
        AppointmentWorkspaceRecord: workspace,
        AppointmentWorkspaceRevision: revision,
    })
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(execution.CareContinuityExecutionError, match="authenticated caregiver"):
        execution.execute_care_continuity_reconciliation(
            db,
            "person-1",
            workflow="appointment_outcome_review",
            source_caregiver_id="caregiver-1",
            source_appointment_workspace_id="workspace-1",
            source_appointment_workspace_revision_id="revision-1",
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_shared_coordinator_returns_execution_stage_receipt(monkeypatch):
    person = SimpleNamespace(id="person-1")
    event = SimpleNamespace(
        id="event-1",
        evidence_ids=["evidence-1"],
        created_by_caregiver_id="caregiver-1",
    )
    evidence = SimpleNamespace(
        id="evidence-1",
        person_id="person-1",
        uploaded_by_caregiver_id="caregiver-1",
    )
    db = _session({Person: person, CareEvent: event, Evidence: evidence})
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", Mock())

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-1",
        workflow="daily_capture",
        source_caregiver_id="caregiver-1",
        source_event_id="event-1",
        source_evidence_id="evidence-1",
        stage_statuses={
            "extraction": "available",
            "assessment": "pending",
            "review": "required",
        },
    )

    assert result["stages"]["source_preservation"] == "verified"
    assert result["stages"]["evidence"] == "verified"
    assert result["stages"]["extraction"] == "available"
    assert result["stages"]["assessment"] == "pending"
    assert result["stages"]["review"] == "required"
    # Pending assessment and required caregiver review are hard lifecycle
    # gates: the coordinator must preserve evidence but must not stage LCR
    # reconciliation until both gates are satisfied.
    assert result["stages"]["reconciliation"] == "blocked_pending_source_processing"
    assert result["lifecycle_status"] == "awaiting_source_processing"
    assert result["stages"]["longitudinal_retrieval"] == "not_verified"
    db.commit.assert_not_called()
    db.rollback.assert_not_called()


def test_shared_coordinator_rejects_unknown_execution_stage_before_reconciliation(monkeypatch):
    person = SimpleNamespace(id="person-1")
    event = SimpleNamespace(id="event-1", evidence_ids=[])
    db = _session({Person: person, CareEvent: event})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(execution.CareContinuityExecutionError, match="Unsupported execution stage"):
        execution.execute_care_continuity_reconciliation(
            db,
            "person-1",
            workflow="daily_capture",
            source_event_id="event-1",
            stage_statuses={"unknown": "done"},
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_care_state_lock_order_is_stable_for_reversed_new_record_collections():
    from app.models.care_continuity import _ordered_care_state_candidates

    first = SimpleNamespace(
        __table__=SimpleNamespace(name="care_events"),
        person_id="person-1",
        id="event-a",
    )
    second = SimpleNamespace(
        __table__=SimpleNamespace(name="care_events"),
        person_id="person-1",
        id="event-b",
    )
    third = SimpleNamespace(
        __table__=SimpleNamespace(name="care_assertions"),
        person_id="person-1",
        id="assertion-a",
    )

    forward = _ordered_care_state_candidates([first, second, third])
    reverse = _ordered_care_state_candidates([third, second, first])

    assert forward == reverse
    assert [item.id for item in forward] == [
        "assertion-a", "event-a", "event-b",
    ]


def test_care_state_lock_order_assigns_ids_before_sorting_new_records():
    from app.models.care_continuity import _ordered_care_state_candidates

    first = SimpleNamespace(
        __table__=SimpleNamespace(name="care_events"),
        person_id="person-1",
        id=None,
    )
    second = SimpleNamespace(
        __table__=SimpleNamespace(name="care_events"),
        person_id="person-1",
        id=None,
    )

    ordered = _ordered_care_state_candidates([second, first])

    assert first.id
    assert second.id
    assert first.id != second.id
    assert [item.id for item in ordered] == sorted([first.id, second.id])


@pytest.mark.parametrize("assertion_kind", ["current_state", "time_bound_observation"])
@pytest.mark.parametrize("assertion_status", ["rejected", "superseded", "retracted", "withdrawn"])
def test_terminal_assertion_lifecycle_always_overrides_freshness(
    assertion_kind, assertion_status
):
    assertion = SimpleNamespace(
        id="assertion-1",
        field="sleep_pattern",
        assertion_kind=assertion_kind,
        assertion_status=assertion_status,
        review_after_days=30,
        observed_at=None,
        recorded_at=None,
    )

    result = get_freshness(assertion)

    assert result["status"] == "historical"
    assert "must not be presented as current" in result["explanation"]


def test_accepting_handoff_does_not_mark_responsibility_completed():
    from app.core.caregiver_enums import HandoffAcceptanceStatus
    from app.services.caregiver_intelligence import CaregiverIntelligenceService

    handoff = SimpleNamespace(
        id="handoff-1",
        acceptance_status=HandoffAcceptanceStatus.UNCONFIRMED,
        acceptance_evidence=None,
        is_completed=False,
        completion_evidence=None,
        accepted_by_caregiver_id=None,
        accepted_at=None,
        completed_by_caregiver_id=None,
        completed_at=None,
        updated_by_caregiver_id=None,
    )
    query = Mock()
    query.filter.return_value = query
    query.first.return_value = handoff
    db = Mock()
    db.query.return_value = query

    result = CaregiverIntelligenceService(db).accept_handoff(
        "handoff-1",
        "I have reviewed the handoff.",
        person_id="person-1",
        accepting_caregiver_id="caregiver-b",
    )

    assert result is handoff
    assert handoff.acceptance_status == HandoffAcceptanceStatus.ACCEPTED
    assert handoff.acceptance_evidence == "I have reviewed the handoff."
    assert handoff.is_completed is False
    assert handoff.completion_evidence is None
    assert handoff.accepted_by_caregiver_id == "caregiver-b"
    assert handoff.accepted_at is not None
    db.commit.assert_called_once_with()
    db.refresh.assert_called_once_with(handoff)


def test_handoff_completion_requires_acceptance_and_records_receiver_provenance():
    from app.core.caregiver_enums import HandoffAcceptanceStatus
    from app.services.caregiver_intelligence import CaregiverIntelligenceService

    handoff = SimpleNamespace(
        id="handoff-2",
        person_id="person-1",
        to_caregiver_id="caregiver-b",
        acceptance_status=HandoffAcceptanceStatus.ACCEPTED,
        is_completed=False,
        completion_evidence=None,
        completed_by_caregiver_id=None,
        completed_at=None,
        updated_by_caregiver_id=None,
        provenance=None,
    )
    query = Mock()
    query.filter.return_value = query
    query.first.return_value = handoff
    db = Mock()
    db.query.return_value = query

    result = CaregiverIntelligenceService(db).complete_handoff(
        "handoff-2",
        "The assigned medication pickup was completed; receipt was reviewed.",
        person_id="person-1",
        completing_caregiver_id="caregiver-b",
    )

    assert result is handoff
    assert handoff.acceptance_status == HandoffAcceptanceStatus.EXECUTED
    assert handoff.is_completed is True
    assert handoff.completion_evidence == "The assigned medication pickup was completed; receipt was reviewed."
    assert handoff.completed_by_caregiver_id == "caregiver-b"
    assert handoff.completed_at is not None
    assert handoff.updated_by_caregiver_id == "caregiver-b"
    db.commit.assert_called_once_with()
    db.refresh.assert_called_once_with(handoff)


def test_handoff_completion_is_rejected_before_acceptance():
    from app.core.caregiver_enums import HandoffAcceptanceStatus
    from app.services.caregiver_intelligence import CaregiverIntelligenceService

    handoff = SimpleNamespace(
        id="handoff-3",
        person_id="person-1",
        to_caregiver_id="caregiver-b",
        acceptance_status=HandoffAcceptanceStatus.UNCONFIRMED,
        is_completed=False,
        completion_evidence=None,
        completed_by_caregiver_id=None,
    )
    query = Mock()
    query.filter.return_value = query
    query.first.return_value = handoff
    db = Mock()
    db.query.return_value = query

    with pytest.raises(ValueError, match="Accept this handoff"):
        CaregiverIntelligenceService(db).complete_handoff(
            "handoff-3",
            "Completed.",
            person_id="person-1",
            completing_caregiver_id="caregiver-b",
        )

    db.commit.assert_not_called()


def test_handoff_completion_retry_is_idempotent_for_same_receiver_and_evidence():
    from app.core.caregiver_enums import HandoffAcceptanceStatus
    from app.services.caregiver_intelligence import CaregiverIntelligenceService

    handoff = SimpleNamespace(
        id="handoff-4",
        person_id="person-1",
        to_caregiver_id="caregiver-b",
        acceptance_status=HandoffAcceptanceStatus.EXECUTED,
        is_completed=True,
        completion_evidence="Completed.",
        completed_by_caregiver_id="caregiver-b",
        completed_at=datetime.now(timezone.utc),
    )
    query = Mock()
    query.filter.return_value = query
    query.first.return_value = handoff
    db = Mock()
    db.query.return_value = query

    result = CaregiverIntelligenceService(db).complete_handoff(
        "handoff-4",
        "Completed.",
        person_id="person-1",
        completing_caregiver_id="caregiver-b",
    )

    assert result is handoff
    db.commit.assert_not_called()


def test_handoff_inbox_keeps_accepted_but_uncompleted_responsibilities_visible():
    from app.core.caregiver_enums import HandoffAcceptanceStatus
    from app.services.caregiver_intelligence import CaregiverIntelligenceService

    accepted = SimpleNamespace(
        id="handoff-5",
        acceptance_status=HandoffAcceptanceStatus.ACCEPTED,
        is_completed=False,
    )
    query = Mock()
    query.filter.return_value = query
    query.all.return_value = [accepted]
    db = Mock()
    db.query.return_value = query

    result = CaregiverIntelligenceService(db).get_pending_handoffs(
        "person-1",
        "caregiver-b",
    )

    assert result == [accepted]
    assert query.filter.call_count == 2


def test_shared_coordinator_persists_receipt_and_replays_same_execution_without_reconciling(monkeypatch):
    monkeypatch.setattr(execution, "current_request_id", lambda: "request-trace-test-001")
    from app.models.care_continuity import CareContinuityExecutionReceipt

    person = SimpleNamespace(id="person-1")
    event = SimpleNamespace(id="event-1", evidence_ids=["evidence-1"])
    evidence = SimpleNamespace(id="evidence-1", person_id="person-1")
    first_db = _session({Person: person, CareEvent: event, Evidence: evidence})
    execution_order = []
    first_db.add.side_effect = lambda receipt: execution_order.append("receipt_added")
    reconciled = Mock(side_effect=lambda *args, **kwargs: execution_order.append("reconciled"))
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    first = execution.execute_care_continuity_reconciliation(
        first_db,
        "person-1",
        workflow="daily_capture_review",
        source_event_id="event-1",
        source_evidence_id="evidence-1",
    )

    receipt = first_db.add.call_args.args[0]
    assert isinstance(receipt, CareContinuityExecutionReceipt)
    assert first["execution_receipt_id"] == receipt.id
    assert first["idempotency_key"] == receipt.idempotency_key
    assert receipt.source_refs["trace"] == {"request_id": "request-trace-test-001"}
    assert first["request_id"] == "request-trace-test-001"
    assert first["lifecycle_status"] == "completed_in_caller_transaction"
    assert first["stages"]["reconciliation"] == "completed_in_caller_transaction"
    assert receipt.status == "completed_in_caller_transaction"
    assert receipt.stage_statuses["reconciliation"] == "completed_in_caller_transaction"
    assert execution_order == ["reconciled", "receipt_added"]
    assert first["idempotent_replay"] is False
    reconciled.assert_called_once()

    replay_receipt = SimpleNamespace(
        id=receipt.id,
        person_id=receipt.person_id,
        workflow=receipt.workflow,
        idempotency_key=receipt.idempotency_key,
        request_fingerprint=receipt.request_fingerprint,
        source_refs=receipt.source_refs,
        stage_statuses=receipt.stage_statuses,
        status=receipt.status,
        transaction_owner=receipt.transaction_owner,
        completed_in_caller_transaction_at=receipt.completed_in_caller_transaction_at,
    )
    replay_db = _session({
        Person: person,
        CareEvent: event,
        Evidence: evidence,
        CareContinuityExecutionReceipt: replay_receipt,
    })
    replay_reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", replay_reconciled)

    replay = execution.execute_care_continuity_reconciliation(
        replay_db,
        "person-1",
        workflow="daily_capture_review",
        source_event_id="event-1",
        source_evidence_id="evidence-1",
    )

    assert replay["execution_receipt_id"] == receipt.id
    assert replay["request_id"] == "request-trace-test-001"
    assert replay["idempotent_replay"] is True
    replay_reconciled.assert_not_called()
    replay_db.add.assert_not_called()


def test_failed_extraction_or_assessment_blocks_lcr_reconciliation_and_is_recorded(monkeypatch):
    person = SimpleNamespace(id="person-1")
    event = SimpleNamespace(id="event-1", evidence_ids=["evidence-1"])
    evidence = SimpleNamespace(id="evidence-1", person_id="person-1")
    db = _session({Person: person, CareEvent: event, Evidence: evidence})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-1",
        workflow="daily_capture_review",
        source_event_id="event-1",
        source_evidence_id="evidence-1",
        stage_statuses={"extraction": "failed"},
    )

    receipt = db.add.call_args.args[0]
    assert result["lifecycle_status"] == "blocked_by_failed_source_stage"
    assert result["stages"]["reconciliation"] == "blocked_by_failed_source_stage"
    assert receipt.status == "blocked_by_failed_source_stage"
    reconciled.assert_not_called()
    db.commit.assert_not_called()


def test_execution_fingerprint_is_stable_for_reordered_dictionary_keys():
    from app.services.care_continuity_execution import _execution_fingerprint

    first = _execution_fingerprint({
        "person_id": "person-1",
        "workflow": "daily_capture_review",
        "source_refs": {"source_event_ids": ["event-1", "event-2"]},
        "stage_statuses": {"extraction": "available", "review": "not_required"},
    })
    second = _execution_fingerprint({
        "person_id": "person-1",
        "workflow": "daily_capture_review",
        "source_refs": {"source_event_ids": ["event-1", "event-2"]},
        "stage_statuses": {"review": "not_required", "extraction": "available"},
    })
    assert first == second


def test_postgres_execution_receipt_is_persisted_and_concurrent_retries_are_idempotent(monkeypatch):
    database_url = os.getenv("DATABASE_URL")
    database_name = urlparse(database_url).path.rsplit("/", 1)[-1].lower() if database_url else ""
    if not database_url or not any(token in database_name for token in ("test", "benchmark")):
        pytest.skip("requires a disposable PostgreSQL test database")

    engine = create_engine(database_url, pool_pre_ping=True)
    inspector = inspect(engine)
    if not inspector.has_table("persons") or not inspector.has_table("care_continuity_execution_receipts"):
        engine.dispose()
        pytest.skip("requires the migrated PostgreSQL care schema")
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"receipt-person-{suffix}"
    caregiver_id = f"receipt-caregiver-{suffix}"
    evidence_id = f"receipt-evidence-{suffix}"
    event_id = f"receipt-event-{suffix}"
    monkeypatch.setattr(
        execution, "current_request_id",
        lambda: f"postgres-request-{current_thread().name}-{suffix}",
    )
    barrier = Barrier(2)

    try:
        with Session() as db:
            db.execute(insert(Person.__table__).values(id=person_id, name="Receipt test person"))
            db.execute(insert(Caregiver.__table__).values(
                id=caregiver_id,
                name="Receipt test caregiver",
                relationship="family",
                person_id=person_id,
                timezone="UTC",
                timezone_configured=False,
            ))
            db.execute(insert(Evidence.__table__).values(
                id=evidence_id,
                person_id=person_id,
                type="text",
                source_text="Caregiver recorded a routine observation.",
                uploaded_by_caregiver_id=caregiver_id,
                evidence_status="active",
                source_type="caregiver_report",
            ))
            db.execute(insert(CareEvent.__table__).values(
                id=event_id,
                person_id=person_id,
                event_type="daily_care_observation",
                status="recorded",
                occurred_at=datetime.now(timezone.utc),
                title="Routine observation",
                description="Caregiver recorded a routine observation.",
                evidence_ids=[evidence_id],
                created_by_caregiver_id=caregiver_id,
            ))
            db.commit()

        def execute_retry():
            with Session() as db:
                barrier.wait(timeout=10)
                result = execution.execute_care_continuity_reconciliation(
                    db,
                    person_id,
                    workflow="postgres_receipt_idempotency_test",
                    source_caregiver_id=caregiver_id,
                    source_event_id=event_id,
                    source_evidence_id=evidence_id,
                    reconcile_lcr=False,
                )
                db.commit()
                return result

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(lambda _: execute_retry(), range(2)))

        assert first["execution_receipt_id"] == second["execution_receipt_id"]
        assert {first["idempotent_replay"], second["idempotent_replay"]} == {False, True}
        assert first["lifecycle_status"] == "read_only_output"
        assert second["lifecycle_status"] == "read_only_output"

        with Session() as db:
            receipt_count = db.query(CareContinuityExecutionReceipt).filter(
                CareContinuityExecutionReceipt.person_id == person_id,
                CareContinuityExecutionReceipt.workflow == "postgres_receipt_idempotency_test",
            ).count()
            assert receipt_count == 1
            receipt = db.query(CareContinuityExecutionReceipt).filter(
                CareContinuityExecutionReceipt.person_id == person_id,
                CareContinuityExecutionReceipt.workflow == "postgres_receipt_idempotency_test",
            ).one()
            persisted_request_id = receipt.source_refs["trace"]["request_id"]
            assert persisted_request_id in {first["request_id"], second["request_id"]}
            assert first["request_id"] == second["request_id"] == persisted_request_id
    finally:
        with Session() as db:
            db.execute(delete(CareContinuityExecutionReceipt.__table__).where(CareContinuityExecutionReceipt.person_id == person_id))
            db.execute(delete(CareEvent.__table__).where(CareEvent.id == event_id))
            db.execute(delete(Evidence.__table__).where(Evidence.id == evidence_id))
            db.execute(delete(Caregiver.__table__).where(Caregiver.id == caregiver_id))
            db.execute(delete(Person.__table__).where(Person.id == person_id))
            db.commit()
        engine.dispose()


def test_postgres_dependency_review_supersession_is_same_consumer_and_single_use():
    from sqlalchemy.exc import DBAPIError, IntegrityError

    database_url = os.getenv("DATABASE_URL")
    if not database_url or not database_url.startswith(("postgresql://", "postgresql+psycopg2://", "postgresql+psycopg://")):
        pytest.skip("dependency supersession integrity requires PostgreSQL")
    if urlparse(database_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        pytest.skip("dependency supersession integration writes only to disposable local PostgreSQL")
    database_name = urlparse(database_url).path.rsplit("/", 1)[-1].lower()
    if not any(token in database_name for token in ("test", "benchmark")):
        pytest.skip("dependency supersession integration requires a disposable test database")
    if database_url.startswith("postgresql+psycopg://"):
        database_url = database_url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = "dependency-scope-person-" + suffix
    caregiver_id = "dependency-scope-caregiver-" + suffix
    other_person_id = "dependency-scope-other-person-" + suffix
    other_caregiver_id = "dependency-scope-other-caregiver-" + suffix
    correction_id = "dependency-scope-correction-" + suffix
    pending_id = "dependency-scope-pending-" + suffix
    try:
        with Session() as db:
            db.add_all([
                Person(id=person_id, name="Dependency scope test person"),
                Person(id=other_person_id, name="Other dependency scope person"),
            ])
            db.flush()
            db.add_all([
                Caregiver(
                    id=caregiver_id, name="Dependency scope reviewer",
                    relationship="family", person_id=person_id,
                ),
                Caregiver(
                    id=other_caregiver_id, name="Other dependency scope reviewer",
                    relationship="family", person_id=other_person_id,
                ),
            ])
            db.flush()
            db.add(Correction(
                id=correction_id, person_id=person_id,
                target_type="care_event", target_id="dependency-scope-event-" + suffix,
                original_text="Original event detail.", corrected_text="Corrected event detail.",
                reason="PostgreSQL supersession-scope regression.",
                caregiver_id=caregiver_id,
                idempotency_key="dependency-scope-" + suffix,
                request_sha256=uuid.uuid4().hex + uuid.uuid4().hex,
                processing_status="completed",
            ))
            db.flush()
            db.add(CareDependencyReassessment(
                id=pending_id, person_id=person_id, correction_id=correction_id,
                changed_record_type="care_event", changed_record_id="dependency-scope-event-" + suffix,
                dependent_type="appointment", dependent_id="appointment-a-" + suffix,
                consumer_kind="appointment", dependency_path=[], prerequisite_revision_vector=[],
                outcome_status="review_required", reason_code="prerequisite_corrected",
                created_by_caregiver_id=caregiver_id,
            ))
            db.commit()

            with pytest.raises(DBAPIError, match="correction must belong to the same person"):
                with db.begin_nested():
                    db.add(CareDependencyReassessment(
                        id="cross-person-dependency-" + suffix,
                        person_id=other_person_id,
                        correction_id=correction_id,
                        changed_record_type="care_event",
                        changed_record_id="dependency-scope-event-" + suffix,
                        dependent_type="appointment",
                        dependent_id="appointment-cross-person-" + suffix,
                        consumer_kind="appointment",
                        dependency_path=[], prerequisite_revision_vector=[],
                        outcome_status="review_required",
                        reason_code="prerequisite_corrected",
                        created_by_caregiver_id=other_caregiver_id,
                    ))
                    db.flush()

            with pytest.raises(DBAPIError, match="same person, correction, consumer"):
                with db.begin_nested():
                    db.add(CareDependencyReassessment(
                        id="wrong-scope-review-" + suffix,
                        person_id=person_id, correction_id=correction_id,
                        changed_record_type="care_event", changed_record_id="dependency-scope-event-" + suffix,
                        dependent_type="appointment", dependent_id="appointment-b-" + suffix,
                        consumer_kind="appointment", dependency_path=[], prerequisite_revision_vector=[],
                        outcome_status="reviewed_current", supersedes_id=pending_id,
                        reason_code="caregiver_reviewed_current_output",
                        created_by_caregiver_id=caregiver_id,
                    ))
                    db.flush()

            reviewed_id = "valid-scope-review-" + suffix
            db.add(CareDependencyReassessment(
                id=reviewed_id, person_id=person_id, correction_id=correction_id,
                changed_record_type="care_event", changed_record_id="dependency-scope-event-" + suffix,
                dependent_type="appointment", dependent_id="appointment-a-" + suffix,
                consumer_kind="appointment", dependency_path=[], prerequisite_revision_vector=[],
                outcome_status="reviewed_current", supersedes_id=pending_id,
                reason_code="caregiver_reviewed_current_output",
                created_by_caregiver_id=caregiver_id,
            ))
            db.commit()

            with pytest.raises(IntegrityError):
                with db.begin_nested():
                    db.add(CareDependencyReassessment(
                        id="duplicate-scope-review-" + suffix,
                        person_id=person_id, correction_id=correction_id,
                        changed_record_type="care_event", changed_record_id="dependency-scope-event-" + suffix,
                        dependent_type="appointment", dependent_id="appointment-a-" + suffix,
                        consumer_kind="appointment", dependency_path=[], prerequisite_revision_vector=[],
                        outcome_status="reviewed_corrected", supersedes_id=pending_id,
                        reason_code="caregiver_corrected_dependent_output",
                        created_by_caregiver_id=caregiver_id,
                    ))
                    db.flush()
    finally:
        engine.dispose()



def test_source_lineage_dependency_edges_bind_both_evidence_endpoints():
    from app.services.care_continuity_execution import (
        _DEPENDENCY_TARGET_TABLES,
        _evidence_source_relationship_dependency_edges,
    )

    relationship = SimpleNamespace(
        id="source-link-1",
        source_evidence_id="evidence-a",
        related_evidence_id="evidence-b",
    )
    edges = _evidence_source_relationship_dependency_edges(relationship)

    assert {(edge.source_type, edge.source_id, edge.target_type, edge.target_id) for edge in edges} == {
        ("evidence_source_relationship", "source-link-1", "evidence", "evidence-a"),
        ("evidence_source_relationship", "source-link-1", "evidence", "evidence-b"),
    }
    assert _DEPENDENCY_TARGET_TABLES["evidence_source_relationship"] == "evidence_source_relationships"
    assert _evidence_source_relationship_dependency_edges(SimpleNamespace(id="", source_evidence_id="a", related_evidence_id="b")) == []



def test_care_dependency_review_state_distinguishes_pending_clear_and_unavailable():
    class _ReviewQuery:
        def __init__(self, rows):
            self.rows = rows

        def filter(self, *args):
            return self

        def order_by(self, *args):
            return self

        def limit(self, *args):
            return self

        def all(self):
            return self.rows

    class _ReviewDb:
        def __init__(self, rows=None, fail=False):
            self.rows = rows or []
            self.fail = fail

        def begin_nested(self):
            return nullcontext()

        def query(self, *args):
            if self.fail:
                raise RuntimeError("review ledger unavailable")
            return _ReviewQuery(self.rows)

    pending = SimpleNamespace(
        id="pending-1", dependent_id="source-link-1", supersedes_id=None,
        outcome_status="review_required", dependent_type="evidence_source_relationship",
    )
    pending_state = execution.care_dependency_review_state(
        _ReviewDb([pending]), person_id="person-1",
        dependent_type="evidence_source_relationship", dependent_ids={"source-link-1"},
    )
    assert pending_state == {
        "status": "review_required", "checked": True,
        "blocked_ids": {"source-link-1"},
    }

    clear_state = execution.care_dependency_review_state(
        _ReviewDb([]), person_id="person-1",
        dependent_type="evidence_source_relationship", dependent_ids={"source-link-1"},
    )
    assert clear_state == {"status": "clear", "checked": True, "blocked_ids": set()}

    global_barrier = SimpleNamespace(
        id="global-barrier-1", dependent_id="*", supersedes_id=None,
        outcome_status="review_required", dependent_type="__all_consumers__",
    )
    global_state = execution.care_dependency_review_state(
        _ReviewDb([global_barrier]), person_id="person-1",
        dependent_type="evidence_source_relationship", dependent_ids={"source-link-1", "source-link-2"},
    )
    assert global_state == {
        "status": "review_required", "checked": True,
        "blocked_ids": {"source-link-1", "source-link-2"},
    }

    unavailable_state = execution.care_dependency_review_state(
        _ReviewDb(fail=True), person_id="person-1",
        dependent_type="evidence_source_relationship", dependent_ids={"source-link-1"},
    )
    assert unavailable_state == {
        "status": "unavailable", "checked": False,
        "blocked_ids": {"source-link-1"},
    }


def test_postgres_correction_dependency_graph_includes_baseline_and_its_event_source():
    database_url = os.getenv("DATABASE_URL")
    database_name = urlparse(database_url).path.rsplit("/", 1)[-1].lower() if database_url else ""
    if not database_url or not any(token in database_name for token in ("test", "benchmark")):
        pytest.skip("requires a disposable PostgreSQL test database")

    database_host = urlparse(database_url).hostname
    if database_host not in {"localhost", "127.0.0.1", "::1"}:
        pytest.skip("correction dependency integration tests refuse non-local PostgreSQL hosts")

    engine = create_engine(database_url, pool_pre_ping=True)
    inspector = inspect(engine)
    if not inspector.has_table("persons") or not inspector.has_table("baselines") or not inspector.has_table("handoff_records"):
        engine.dispose()
        pytest.skip("requires the migrated PostgreSQL care and baseline schema")
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"baseline-impact-person-{suffix}"
    caregiver_id = f"baseline-impact-caregiver-{suffix}"
    evidence_id = f"baseline-impact-evidence-{suffix}"
    event_id = f"baseline-impact-event-{suffix}"
    baseline_id = f"baseline-impact-baseline-{suffix}"
    fact_id = f"baseline-impact-fact-{suffix}"
    observation_id = f"baseline-impact-observation-{suffix}"
    delta_run_id = f"baseline-impact-delta-run-{suffix}"
    capture_analysis_id = f"baseline-impact-capture-analysis-{suffix}"
    action_id = f"baseline-impact-action-{suffix}"
    action_outcome_id = f"baseline-impact-action-outcome-{suffix}"
    handoff_record_id = f"baseline-impact-handoff-record-{suffix}"
    correction_id = f"baseline-impact-correction-{suffix}"
    evidence_review_id = f"baseline-impact-evidence-review-{suffix}"
    freshness_policy_id = f"baseline-impact-freshness-policy-{suffix}"
    freshness_assessment_id = f"baseline-impact-freshness-assessment-{suffix}"
    completeness_policy_id = f"baseline-impact-completeness-policy-{suffix}"
    completeness_assessment_id = f"baseline-impact-completeness-assessment-{suffix}"
    change_id = f"baseline-impact-change-{suffix}"
    pattern_id = f"baseline-impact-pattern-{suffix}"
    situation_id = f"baseline-impact-situation-{suffix}"
    now = datetime.now(timezone.utc)

    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Baseline dependency test person"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Baseline dependency test caregiver",
                relationship="family", person_id=person_id,
                timezone="UTC", timezone_configured=False,
            ))
            db.add(Correction(
                id=correction_id, person_id=person_id,
                target_type="care_event", target_id=event_id,
                original_text="The mobility observation was recorded on Monday.",
                corrected_text="The mobility observation was recorded on Sunday.",
                reason="Caregiver checked the original date.", caregiver_id=caregiver_id,
                processing_status="processed",
            ))
            db.add(Evidence(
                id=evidence_id, person_id=person_id, type="text",
                source_text="Caregiver recorded an observed mobility baseline.",
                uploaded_by_caregiver_id=caregiver_id,
                evidence_status="active", source_type="caregiver_report",
            ))
            db.add(HandoffRecord(
                id=handoff_record_id, person_id=person_id,
                created_by=caregiver_id, handoff_status="pending",
                scope_snapshot=["lcr_summary"],
                summary_snapshot={
                    "source_record_ids": [event_id],
                    "source_record_tables": {event_id: ["care_events"]},
                    "source_record_fingerprints": {event_id: "test-fingerprint"},
                },
            ))
            db.add(CareEvent(
                id=event_id, person_id=person_id,
                event_type="daily_care_observation", status="recorded",
                occurred_at=now, title="Mobility observation",
                description="Caregiver recorded an observed mobility baseline.",
                evidence_ids=[evidence_id],
                created_by_caregiver_id=caregiver_id,
            ))
            db.add(Action(
                id=action_id, person_id=person_id,
                source_evidence_id=evidence_id,
                source_passage="Caregiver recorded an observed mobility baseline.",
                source_authority="caregiver", actor_type="caregiver",
                subject_type="patient", action_type="follow_up",
                normalized_action="Review mobility support",
                original_text="Review mobility support",
                modality="informational", status="detected",
                depends_on_event_id=event_id,
                created_by_caregiver_id=caregiver_id,
            ))
            db.add(CareActionOutcome(
                id=action_outcome_id, person_id=person_id,
                action_id=action_id, action_type="follow_up",
                outcome_status="completed", notes="Caregiver recorded completion.",
                evidence_ids=[evidence_id], created_by_caregiver_id=caregiver_id,
            ))
            db.add(EvidenceObservation(
                id=observation_id, person_id=person_id, evidence_id=evidence_id,
                observation_kind="caregiver_report", epistemic_status="reported",
                subject_label="Person", attribute="mobility.assistance_level",
                value_text="Walks independently", normalized_value="independent",
                occurred_at=now, occurred_at_precision="exact",
                observer_label="Family caregiver", observer_caregiver_id=caregiver_id,
                source_passage="Caregiver recorded an observed mobility baseline.",
                source_span_start=0, source_span_end=49,
                extraction_method="structured_daily_capture",
                extraction_version="baseline-impact-test.v1",
                created_by_caregiver_id=caregiver_id,
            ))
            db.add(CareDeltaRun(
                id=delta_run_id, person_id=person_id,
                source="baseline-impact-test", event_date=now,
                source_event_id=event_id, evidence_ids=[evidence_id],
                delta_json="{}", model_name="deterministic-test",
                created_by_caregiver_id=caregiver_id,
            ))
            db.add(CaptureAnalysis(
                id=capture_analysis_id, person_id=person_id,
                caregiver_id=caregiver_id, source_event_id=event_id,
                source_evidence_id=evidence_id,
                source_text="Caregiver recorded an observed mobility baseline.",
                extraction_status="available", candidates=[],
            ))
            db.add(EvidenceReviewRecord(
                id=evidence_review_id, person_id=person_id, evidence_id=evidence_id,
                review_type="source_integrity", outcome="accepted",
                rationale="Test source review.", criteria=["attribution"],
                policy_version="baseline-impact.v1",
                source_attribution_snapshot="{}",
                reviewed_by_caregiver_id=caregiver_id,
            ))
            db.add(EvidenceFreshnessPolicy(
                id=freshness_policy_id, person_id=person_id,
                domain_key="mobility", policy_version="baseline-impact.v1",
                max_age_days=30, rationale="Test freshness policy.",
                created_by_caregiver_id=caregiver_id,
            ))
            db.add(EvidenceFreshnessAssessment(
                id=freshness_assessment_id, person_id=person_id,
                evidence_id=evidence_id, policy_id=freshness_policy_id,
                policy_version="baseline-impact.v1", freshness_status="current",
                source_time=now, source_time_kind="event_occurrence",
                assessed_at=now, age_days=0, rationale="Test assessment.",
                assessed_by_caregiver_id=caregiver_id,
            ))
            db.add(EvidenceCompletenessPolicy(
                id=completeness_policy_id, person_id=person_id,
                domain_key="mobility", purpose_key="appointment_preparation",
                policy_version="baseline-impact.v1", required_fields=["mobility"],
                rationale="Test completeness policy.",
                created_by_caregiver_id=caregiver_id,
            ))
            db.add(EvidenceCompletenessAssessment(
                id=completeness_assessment_id, person_id=person_id,
                policy_id=completeness_policy_id, policy_version="baseline-impact.v1",
                subject_type="care_event", subject_id=event_id,
                assessment_status="complete", required_fields=["mobility"],
                satisfied_fields=["mobility"], missing_fields=[],
                field_evidence_json='{"mobility": ["' + evidence_id + '"]}',
                evidence_ids=[evidence_id], rationale="Test completeness assessment.",
                assessed_by_caregiver_id=caregiver_id, assessed_at=now,
            ))
            db.execute(text("""
                INSERT INTO care_facts (
                    id, person_id, subject_type, subject_id, fact_type,
                    fact_value, epistemic_status, effective_at, recorded_at,
                    created_by_caregiver_id
                ) VALUES (
                    :id, :person_id, 'person', :subject_id, 'mobility',
                    'Uses walking support', 'reported', :effective_at, :recorded_at,
                    :caregiver_id
                )
            """), {
                "id": fact_id, "person_id": person_id, "subject_id": person_id,
                "effective_at": now, "recorded_at": now, "caregiver_id": caregiver_id,
            })
            db.execute(text("""
                INSERT INTO care_fact_evidence (person_id, fact_id, evidence_id, evidence_role)
                VALUES (:person_id, :fact_id, :evidence_id, 'supports')
            """), {"person_id": person_id, "fact_id": fact_id, "evidence_id": evidence_id})
            db.add(Baseline(
                id=baseline_id, person_id=person_id,
                subject_type="activity", subject_id="mobility",
                baseline_type=BaselineType.PERSONAL_HISTORICAL,
                window_start=now - timedelta(days=30), window_end=now,
                event_count=1, confidence=BaselineConfidence.MODERATE,
                is_stable=False, coverage_status="partial",
                history_completeness="partial", analysis_version="baseline-impact-test.v1",
                evidence_ids=[evidence_id],
            ))
            db.add(Change(
                id=change_id, person_id=person_id,
                subject_type="activity", subject_id="mobility",
                change_type=ChangeType.TRANSITION, baseline_id=baseline_id,
                evidence_ids=[evidence_id],
            ))
            db.add(Pattern(
                id=pattern_id, person_id=person_id,
                subject_type="activity", subject_id="mobility",
                pattern_type=PatternType.TREND,
                pattern_strength=PatternStrength.EMERGING,
                event_ids=[event_id], change_ids=[change_id],
                temporal_start=now - timedelta(days=30), temporal_end=now,
                evidence_count=1,
            ))
            db.add(Situation(
                id=situation_id, person_id=person_id,
                situation_type=SituationType.FUNCTIONAL_INSTABILITY,
                state=SituationState.ACTIVE, title="Mobility change review",
                signal_ids=[change_id], signal_types=["change"],
                temporal_start=now - timedelta(days=30), temporal_end=now,
                change_ids=[change_id], pattern_ids=[pattern_id],
            ))
            db.commit()

        with Session() as db:
            edges, truncated = execution._load_correction_dependency_edges(
                db, person_id=person_id,
            )
            assert truncated is False
            impact = execution.build_typed_record_dependency_impact(
                edges, "care_event", event_id,
            )
            impacted = {
                (item["record_type"], item["record_id"])
                for item in impact["impacted_records"]
            }
            assert ("evidence_observation", observation_id) in impacted
            assert ("care_delta_run", delta_run_id) in impacted
            assert ("document_extraction", capture_analysis_id) in impacted
            assert ("evidence_completeness_assessment", completeness_assessment_id) in impacted
            assert ("action", action_id) in impacted
            assert ("care_action_outcome", action_outcome_id) in impacted
            assert ("handoff_record", handoff_record_id) in impacted
            assert ("baseline", baseline_id) in impacted
            assert ("change", change_id) in impacted
            assert ("pattern", pattern_id) in impacted
            assert ("situation", situation_id) in impacted
            assert impact["impact_complete"] is True
            endpoint_validation = execution._validate_typed_dependency_impact_endpoints(
                db, person_id=person_id, impact=impact,
            )
            assert endpoint_validation["complete"] is True
            assert endpoint_validation["verified_impacted_count"] == 11

            correction = db.query(Correction).filter(Correction.id == correction_id).one()
            invalidation = execution._persist_correction_dependency_reassessments(
                db, person_id=person_id, correction=correction, impact=impact,
                caregiver_id=caregiver_id, request_id="baseline-impact-correction-test",
            )
            db.commit()
            assert invalidation["status"] == "review_required"
            assert invalidation["created_count"] == 11
            with Session() as verify_db:
                persisted_reassessments = verify_db.query(CareDependencyReassessment).filter(
                    CareDependencyReassessment.person_id == person_id,
                    CareDependencyReassessment.correction_id == correction_id,
                ).all()
                assert len(persisted_reassessments) == 11
                assert all(row.outcome_status == "review_required" for row in persisted_reassessments)
                assert execution.has_unresolved_care_dependency_reassessment(
                    verify_db, person_id=person_id, dependent_type="handoff_record", dependent_id=handoff_record_id,
                ) is True
                assert execution.has_unresolved_care_dependency_reassessment(
                    verify_db, person_id=person_id, dependent_type="care_action_outcome", dependent_id=action_outcome_id,
                ) is True

            evidence_impact = execution.build_typed_record_dependency_impact(
                edges, "evidence", evidence_id,
            )
            evidence_impacted = {
                (item["record_type"], item["record_id"])
                for item in evidence_impact["impacted_records"]
            }
            assert ("care_fact", fact_id) in evidence_impacted
            assert ("care_event", event_id) in evidence_impacted
            assert ("evidence_observation", observation_id) in evidence_impacted
            assert ("evidence_review_record", evidence_review_id) in evidence_impacted
            assert ("care_delta_run", delta_run_id) in evidence_impacted
            assert ("document_extraction", capture_analysis_id) in evidence_impacted
            assert ("evidence_freshness_assessment", freshness_assessment_id) in evidence_impacted
            assert ("evidence_completeness_assessment", completeness_assessment_id) in evidence_impacted
            assert ("action", action_id) in evidence_impacted
            assert ("care_action_outcome", action_outcome_id) in evidence_impacted
            assert ("handoff_record", handoff_record_id) in evidence_impacted
            assert ("baseline", baseline_id) in evidence_impacted
            assert ("change", change_id) in evidence_impacted
            assert ("pattern", pattern_id) in evidence_impacted
            assert ("situation", situation_id) in evidence_impacted
            assert evidence_impact["impact_complete"] is True
            evidence_endpoint_validation = execution._validate_typed_dependency_impact_endpoints(
                db, person_id=person_id, impact=evidence_impact,
            )
            assert evidence_endpoint_validation["complete"] is True

            observation_impact = execution.build_typed_record_dependency_impact(
                edges, "evidence_observation", observation_id,
            )
            observation_impacted = {
                (item["record_type"], item["record_id"])
                for item in observation_impact["impacted_records"]
            }
            assert ("baseline", baseline_id) in observation_impacted
            assert ("change", change_id) in observation_impacted
            assert ("pattern", pattern_id) in observation_impacted
            assert ("situation", situation_id) in observation_impacted
            assert observation_impact["impact_complete"] is True
            observation_endpoint_validation = execution._validate_typed_dependency_impact_endpoints(
                db, person_id=person_id, impact=observation_impact,
            )
            assert observation_endpoint_validation["complete"] is True
            assert observation_endpoint_validation["verified_impacted_count"] == 4
    finally:
        with Session() as db:
            db.query(Situation).filter(Situation.id == situation_id).delete(synchronize_session=False)
            db.query(Pattern).filter(Pattern.id == pattern_id).delete(synchronize_session=False)
            db.query(Change).filter(Change.id == change_id).delete(synchronize_session=False)
            db.execute(text("DELETE FROM care_fact_evidence WHERE person_id = :person_id"), {"person_id": person_id})
            db.execute(text("DELETE FROM care_facts WHERE id = :fact_id"), {"fact_id": fact_id})
            db.query(Baseline).filter(Baseline.id == baseline_id).delete(synchronize_session=False)
            db.query(EvidenceObservation).filter(EvidenceObservation.id == observation_id).delete(synchronize_session=False)
            db.query(CareDeltaRun).filter(CareDeltaRun.id == delta_run_id).delete(synchronize_session=False)
            db.query(CaptureAnalysis).filter(CaptureAnalysis.id == capture_analysis_id).delete(synchronize_session=False)
            db.query(EvidenceReviewRecord).filter(EvidenceReviewRecord.id == evidence_review_id).delete(synchronize_session=False)
            db.query(EvidenceFreshnessAssessment).filter(EvidenceFreshnessAssessment.id == freshness_assessment_id).delete(synchronize_session=False)
            db.query(EvidenceCompletenessAssessment).filter(EvidenceCompletenessAssessment.id == completeness_assessment_id).delete(synchronize_session=False)
            db.query(EvidenceFreshnessPolicy).filter(EvidenceFreshnessPolicy.id == freshness_policy_id).delete(synchronize_session=False)
            db.query(EvidenceCompletenessPolicy).filter(EvidenceCompletenessPolicy.id == completeness_policy_id).delete(synchronize_session=False)
            db.query(CareDependencyReassessment).filter(CareDependencyReassessment.correction_id == correction_id).delete(synchronize_session=False)
            db.query(Correction).filter(Correction.id == correction_id).delete(synchronize_session=False)
            db.query(HandoffRecord).filter(HandoffRecord.id == handoff_record_id).delete(synchronize_session=False)
            db.query(CareActionOutcome).filter(CareActionOutcome.id == action_outcome_id).delete(synchronize_session=False)
            db.query(Action).filter(Action.id == action_id).delete(synchronize_session=False)
            db.query(CareEvent).filter(CareEvent.id == event_id).delete(synchronize_session=False)
            db.query(Evidence).filter(Evidence.id == evidence_id).delete(synchronize_session=False)
            db.query(Caregiver).filter(Caregiver.id == caregiver_id).delete(synchronize_session=False)
            db.query(Person).filter(Person.id == person_id).delete(synchronize_session=False)
            db.commit()
        engine.dispose()


def test_postgres_coordinator_rejects_case_variant_deleted_source_evidence():
    database_url = os.getenv("DATABASE_URL")
    database_name = urlparse(database_url).path.rsplit("/", 1)[-1].lower() if database_url else ""
    if not database_url or not any(token in database_name for token in ("test", "benchmark")):
        pytest.skip("requires a disposable PostgreSQL test database")
    engine = create_engine(database_url, pool_pre_ping=True)
    inspector = inspect(engine)
    if not inspector.has_table("persons") or not inspector.has_table("care_continuity_execution_receipts"):
        engine.dispose()
        pytest.skip("requires the migrated PostgreSQL care schema")
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id, caregiver_id = f"deleted-source-person-{suffix}", f"deleted-source-caregiver-{suffix}"
    evidence_id, event_id = f"deleted-source-evidence-{suffix}", f"deleted-source-event-{suffix}"
    try:
        with Session() as db:
            db.execute(insert(Person.__table__).values(id=person_id, name="Deleted source test"))
            db.execute(insert(Caregiver.__table__).values(
                id=caregiver_id, name="Test caregiver", relationship="family",
                person_id=person_id, timezone="UTC", timezone_configured=False,
            ))
            db.execute(insert(Evidence.__table__).values(
                id=evidence_id, person_id=person_id, type="text",
                source_text="This source was withdrawn.", uploaded_by_caregiver_id=caregiver_id,
                evidence_status="DELETED_BY_CAREGIVER", source_type="caregiver_report",
            ))
            db.execute(insert(CareEvent.__table__).values(
                id=event_id, person_id=person_id, event_type="daily_care_observation",
                status="recorded", occurred_at=datetime.now(timezone.utc),
                title="Withdrawn source", description="This source was withdrawn.",
                evidence_ids=[evidence_id], created_by_caregiver_id=caregiver_id,
            ))
            db.commit()
        with Session() as db:
            with pytest.raises(execution.CareContinuityExecutionError, match="source evidence is missing or belongs to another care record"):
                execution.execute_care_continuity_reconciliation(
                    db, person_id, workflow="case_insensitive_deleted_source_regression",
                    source_caregiver_id=caregiver_id, source_event_id=event_id,
                    source_evidence_id=evidence_id, reconcile_lcr=False,
                )
            db.rollback()
            assert db.query(CareContinuityExecutionReceipt).filter(
                CareContinuityExecutionReceipt.person_id == person_id,
            ).count() == 0
    finally:
        with Session() as db:
            db.execute(delete(CareContinuityExecutionReceipt.__table__).where(CareContinuityExecutionReceipt.person_id == person_id))
            db.execute(delete(CareEvent.__table__).where(CareEvent.id == event_id))
            db.execute(delete(Evidence.__table__).where(Evidence.id == evidence_id))
            db.execute(delete(Caregiver.__table__).where(Caregiver.id == caregiver_id))
            db.execute(delete(Person.__table__).where(Person.id == person_id))
            db.commit()
        engine.dispose()


def test_reusing_explicit_idempotency_key_for_different_source_is_rejected():
    from app.models.care_continuity import CareContinuityExecutionReceipt
    from app.services.care_continuity_execution import CareContinuityExecutionError

    person = SimpleNamespace(id="person-1")
    event_one = SimpleNamespace(id="event-1", evidence_ids=["evidence-1"])
    evidence_one = SimpleNamespace(id="evidence-1", person_id="person-1")
    first_db = _session({Person: person, CareEvent: event_one, Evidence: evidence_one})
    first = execution.execute_care_continuity_reconciliation(
        first_db,
        "person-1",
        workflow="daily_capture_review",
        source_event_id="event-1",
        source_evidence_id="evidence-1",
        idempotency_key="same-request-key",
        reconcile_lcr=False,
    )
    receipt = first_db.add.call_args.args[0]
    assert first["idempotency_key"] == receipt.idempotency_key

    event_two = SimpleNamespace(id="event-2", evidence_ids=["evidence-2"])
    evidence_two = SimpleNamespace(id="evidence-2", person_id="person-1")
    existing = SimpleNamespace(
        id=receipt.id,
        person_id=receipt.person_id,
        workflow=receipt.workflow,
        idempotency_key=receipt.idempotency_key,
        request_fingerprint=receipt.request_fingerprint,
        source_refs=receipt.source_refs,
        stage_statuses=receipt.stage_statuses,
        status=receipt.status,
        transaction_owner=receipt.transaction_owner,
    )
    replay_db = _session({
        Person: person,
        CareEvent: event_two,
        Evidence: evidence_two,
        CareContinuityExecutionReceipt: existing,
    })
    with pytest.raises(CareContinuityExecutionError, match="different care operation"):
        execution.execute_care_continuity_reconciliation(
            replay_db,
            "person-1",
            workflow="daily_capture_review",
            source_event_id="event-2",
            source_evidence_id="evidence-2",
            idempotency_key="same-request-key",
            reconcile_lcr=False,
        )


def test_shared_coordinator_blocks_reconciliation_until_caregiver_review_is_complete(monkeypatch):
    person = SimpleNamespace(id="person-1")
    event = SimpleNamespace(id="event-1", person_id="person-1", created_by_caregiver_id="caregiver-1", evidence_ids=[])
    db = _session({Person: person, CareEvent: event})
    reconcile = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconcile)

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-1",
        workflow="capture_review",
        source_caregiver_id="caregiver-1",
        source_event_id="event-1",
        stage_statuses={"extraction": "available", "assessment": "available", "review": "pending"},
    )

    receipt = db.add.call_args.args[0]
    assert result["lifecycle_status"] == "awaiting_review"
    assert receipt.stage_statuses["reconciliation"] == "blocked_pending_caregiver_review"
    assert receipt.completed_in_caller_transaction_at is None
    reconcile.assert_not_called()


def test_shared_coordinator_blocks_reconciliation_while_extraction_or_assessment_is_pending(monkeypatch):
    person = SimpleNamespace(id="person-1")
    event = SimpleNamespace(id="event-1", person_id="person-1", created_by_caregiver_id="caregiver-1", evidence_ids=[])
    db = _session({Person: person, CareEvent: event})
    reconcile = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconcile)

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-1",
        workflow="document_extraction",
        source_caregiver_id="caregiver-1",
        source_event_id="event-1",
        stage_statuses={"extraction": "pending", "assessment": "available", "review": "not_required"},
    )

    receipt = db.add.call_args.args[0]
    assert result["lifecycle_status"] == "awaiting_source_processing"
    assert receipt.stage_statuses["reconciliation"] == "blocked_pending_source_processing"
    assert receipt.completed_in_caller_transaction_at is None
    reconcile.assert_not_called()


def test_shared_coordinator_reconciles_only_after_required_stages_are_complete(monkeypatch):
    person = SimpleNamespace(id="person-1")
    event = SimpleNamespace(id="event-1", person_id="person-1", created_by_caregiver_id="caregiver-1", evidence_ids=[])
    db = _session({Person: person, CareEvent: event})
    reconcile = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconcile)

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-1",
        workflow="capture_review",
        source_caregiver_id="caregiver-1",
        source_event_id="event-1",
        stage_statuses={"extraction": "available", "assessment": "available", "review": "completed"},
    )

    receipt = db.add.call_args.args[0]
    assert result["lifecycle_status"] == "completed_in_caller_transaction"
    assert receipt.stage_statuses["reconciliation"] == "completed_in_caller_transaction"
    assert receipt.completed_in_caller_transaction_at is not None
    reconcile.assert_called_once()


def test_shared_reconciliation_uses_one_reference_time_for_assertion_and_numeric_assessments(monkeypatch):
    from contextlib import nullcontext
    from app.models.care import CareEvent
    from app.models.change import Change, Baseline
    from app.services import change_intelligence_reconciliation as reconciliation
    from app.services import cide_decision_engine

    # This test isolates the shared reference-time contract. The emergency
    # screen has its own persistence and PostgreSQL integration coverage.
    monkeypatch.setattr(cide_decision_engine, "screen_cide_emergency_safety", Mock())

    class EmptyQuery:
        def filter(self, *args):
            return self

        def distinct(self):
            return self

        def all(self):
            return []

    db = Mock()
    db.deleted = []
    db.query.return_value = EmptyQuery()
    db.begin_nested.return_value = nullcontext()

    assertion_detector = Mock(return_value=[])
    numeric_detector = Mock(return_value=[])
    monkeypatch.setattr(reconciliation, "detect_assertion_changes", assertion_detector)
    monkeypatch.setattr(reconciliation, "detect_numeric_observation_changes", numeric_detector)
    monkeypatch.setattr(reconciliation, "detect_cross_domain_patterns", Mock())
    monkeypatch.setattr(reconciliation, "detect_patterns", Mock())
    monkeypatch.setattr(reconciliation, "reconcile_information_gaps_from_accepted_assertions", Mock())
    monkeypatch.setattr(reconciliation, "next_best_questions", Mock())
    monkeypatch.setattr(reconciliation, "reassess_open_question_lifecycle", Mock())
    monkeypatch.setattr(reconciliation, "create_proactive_care_notifications", Mock())

    reference_time = datetime(2024, 3, 10, 9, 30, tzinfo=timezone.utc)
    reconciliation.reconcile_person_change_intelligence(
        db,
        "person-reference-time",
        reference_time,
    )

    assertion_detector.assert_called_once_with(db, "person-reference-time", reference_time)
    numeric_detector.assert_called_once_with(db, "person-reference-time", reference_time)
    db.commit.assert_not_called()
    db.rollback.assert_not_called()



def test_execution_fingerprint_is_order_independent_for_set_valued_snapshots():
    left = {"source_ids": {"evidence-b", "evidence-a", "event-c"}}
    right = {"source_ids": {"event-c", "evidence-a", "evidence-b"}}
    assert execution._stable_value(left) == execution._stable_value(right)
    assert execution._snapshot_fingerprint(left) == execution._snapshot_fingerprint(right)

def test_shared_coordinator_validates_and_protects_multiple_source_assertions(monkeypatch):
    person = SimpleNamespace(id="person-multi")
    first = SimpleNamespace(
        id="assertion-a", person_id=person.id, evidence_ids=[],
        source_event_id=None, source_message_id=None, source_conversation_id=None,
        assertion_status="accepted", epistemic_state="reported",
        asserted_value="Needs help with transfers", is_baseline=False,
        updated_by_caregiver_id="caregiver-a", recorded_at=None,
    )
    second = SimpleNamespace(
        id="assertion-b", person_id=person.id, evidence_ids=[],
        source_event_id=None, source_message_id=None, source_conversation_id=None,
        assertion_status="accepted", epistemic_state="reported",
        asserted_value="Transfers independently", is_baseline=False,
        updated_by_caregiver_id="caregiver-b", recorded_at=None,
    )

    class _AssertionSequence:
        def __init__(self, values):
            self.values = list(values)

        def filter(self, *args):
            return self

        def first(self):
            return self.values.pop(0)

    db = _session({Person: person})
    db.query.side_effect = lambda model: (
        _AssertionSequence([first, second])
        if model is CareAssertion else _Query(person if model is Person else None)
    )
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    result = execution.execute_care_continuity_reconciliation(
        db,
        person.id,
        workflow="contradiction_resolution_changed",
        source_assertion_ids=["assertion-b", "assertion-a", "assertion-a"],
    )

    assert result["source_assertion_ids"] == ["assertion-a", "assertion-b"]
    assert result["execution_receipt_id"]
    assert result["stages"]["reconciliation"] == "completed_in_caller_transaction"
    reconciled.assert_called_once_with(
        db, person.id, None,
        protected_assertion_ids=["assertion-b", "assertion-a"],
    )
    db.commit.assert_not_called()
    db.rollback.assert_not_called()

def test_shared_coordinator_binds_conflict_id_and_assertion_lineage(monkeypatch):
    person = SimpleNamespace(id="person-conflict")
    assertion = SimpleNamespace(
        id="assertion-conflict", person_id=person.id, evidence_ids=[],
        source_event_id=None, source_message_id=None, source_conversation_id=None,
        assertion_status="accepted", epistemic_state="reported",
        asserted_value="Needs transfer assistance", is_baseline=False,
        updated_by_caregiver_id="caregiver-1", recorded_at=None,
    )
    conflict_evidence = SimpleNamespace(
        id="conflict-evidence", person_id=person.id,
        evidence_status="active", source_type="caregiver_report",
        uploaded_at=None, recorded_at=None, source_text_sha256="conflict-source-hash",
    )
    conflict = SimpleNamespace(
        id="conflict-1", person_id=person.id,
        source_assertion_ids=["assertion-conflict"], evidence_ids=["conflict-evidence"],
        event_id=None, subject_type="person", subject_id=person.id,
        field="mobility", description="Two reports disagree",
        effective_from=None, effective_to=None, resolution_status="unresolved",
        resolution_notes=None, resolution_scope=None, unresolved_remainder=None,
        resolved_at=None, resolved_by_caregiver_id=None, updated_at=None,
    )
    db = _session({
        Person: person,
        Contradiction: conflict,
        CareAssertion: assertion,
        Evidence: conflict_evidence,
    })
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    result = execution.execute_care_continuity_reconciliation(
        db,
        person.id,
        workflow="contradiction_resolution_changed",
        source_contradiction_id=conflict.id,
        source_assertion_ids=["assertion-conflict"],
    )

    assert result["source_contradiction_id"] == conflict.id
    assert result["source_conflict_evidence_ids"] == ["conflict-evidence"]
    assert result["source_assertion_ids"] == ["assertion-conflict"]
    reconciled.assert_called_once_with(
        db, person.id, None, protected_assertion_ids=["assertion-conflict"],
    )
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_conflict_assertion_lineage_mismatch(monkeypatch):
    person = SimpleNamespace(id="person-conflict")
    conflict = SimpleNamespace(
        id="conflict-1", person_id=person.id,
        source_assertion_ids=["assertion-a", "assertion-b"],
        evidence_ids=[], event_id=None,
    )
    db = _session({Person: person, Contradiction: conflict})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(
        execution.CareContinuityExecutionError,
        match="do not match the conflict's persisted lineage",
    ):
        execution.execute_care_continuity_reconciliation(
            db,
            person.id,
            workflow="contradiction_resolution_changed",
            source_contradiction_id=conflict.id,
            source_assertion_ids=["assertion-a"],
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()

def test_shared_coordinator_validates_registered_action_source_and_captures_status(monkeypatch):
    person = SimpleNamespace(id="person-action")
    evidence = SimpleNamespace(
        id="action-evidence", person_id=person.id, evidence_status="active",
        source_type="caregiver_report", uploaded_at=None, recorded_at=None,
        source_text_sha256="source-hash",
    )
    action = SimpleNamespace(
        id="action-1", person_id=person.id,
        source_evidence_id=evidence.id, source_evidence_ids=[],
        depends_on_event_id=None, status="completed", version=3,
        approved_at=None, completed_at=None, deferred_until=None,
        cancelled_at=None, expired_at=None, updated_at=None,
    )
    db = _session({
        Person: person,
        Action: action,
        Evidence: evidence,
    })
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    result = execution.execute_care_continuity_reconciliation(
        db,
        person.id,
        workflow="registered_action_status_changed",
        source_action_id=action.id,
    )

    assert result["source_action_id"] == action.id
    assert result["stages"]["reconciliation"] == "completed_in_caller_transaction"
    reconciled.assert_called_once_with(db, person.id, None, protected_assertion_ids=None)
    db.commit.assert_not_called()


def test_shared_coordinator_rejects_registered_action_from_another_person(monkeypatch):
    person = SimpleNamespace(id="person-action")
    db = _session({Person: person, Action: None})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    with pytest.raises(
        execution.CareContinuityExecutionError,
        match="missing or belongs to another care record",
    ):
        execution.execute_care_continuity_reconciliation(
            db,
            person.id,
            workflow="registered_action_status_changed",
            source_action_id="foreign-action",
        )

    reconciled.assert_not_called()
    db.commit.assert_not_called()

def test_shared_coordinator_binds_correction_to_its_exact_superseded_event(monkeypatch):
    person = SimpleNamespace(id="person-correction")
    event = SimpleNamespace(
        id="event-correction-target", person_id=person.id,
        event_type="mobility", occurred_at=None, status="superseded",
        evidence_ids=[],
    )
    correction = SimpleNamespace(
        id="correction-1", person_id=person.id, caregiver_id="caregiver-1",
        target_type="care_event", target_id=event.id,
        created_at=None, original_text="Original event", corrected_text="Corrected report",
        reason="Caregiver corrected the date", processing_status="processed",
        processed_at=None, request_sha256="correction-request-hash",
    )
    db = _session({
        Person: person,
        Correction: correction,
        CareEvent: event,
    })
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)
    # Isolate exact correction-to-event binding. The test explicitly supplies
    # a complete, successfully loaded dependency graph with no dependents;
    # graph-unavailable behavior remains covered by separate fail-closed tests.
    monkeypatch.setattr(
        execution,
        "_load_correction_dependency_edges",
        lambda *args, **kwargs: ([], False),
    )
    monkeypatch.setattr(
        execution,
        "_validate_typed_dependency_impact_endpoints",
        lambda *args, **kwargs: {
            "complete": True,
            "verified_impacted_count": 1,
            "invalid_endpoint_count": 0,
            "invalid_impacted_count": 0,
            "invalid_endpoints": [],
        },
    )
    result = execution.execute_care_continuity_reconciliation(
        db,
        person.id,
        workflow="caregiver_correction_applied",
        correction_id=correction.id,
        source_event_id=event.id,
    )
    assert result["correction_id"] == correction.id
    assert result["source_event_id"] == event.id
    reconciled.assert_called_once_with(
        db, person.id, None, protected_assertion_ids=None,
    )
    db.commit.assert_not_called()

def test_shared_coordinator_preserves_related_evidence_status_without_promoting_it_to_active_source():
    person = SimpleNamespace(id="person-related-evidence")
    related = SimpleNamespace(
        id="related-evidence-1", person_id=person.id,
        evidence_status="deleted_by_caregiver", uploaded_at=None,
        recorded_at=None, original_filename=None, source_type="caregiver_report",
        reported_at=None, source_text_sha256="deleted-source-hash",
        origin_channel="daily_care", original_source_reference=None,
        ingestion_request_sha256=None,
    )
    db = _session({Person: person, Evidence: related})
    reconciled = Mock()
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)
        result = execution.execute_care_continuity_reconciliation(
            db,
            person.id,
            workflow="delta_engine_persisted_analysis",
            source_related_evidence_ids=[related.id],
        )
        assert result["source_related_evidence_ids"] == [related.id]
        reconciled.assert_called_once_with(db, person.id, None, protected_assertion_ids=None)
        db.commit.assert_not_called()
    finally:
        monkeypatch.undo()

def test_full_person_reassessment_is_valid_without_arbitrary_source_reference(monkeypatch):
    person = SimpleNamespace(id="person-full-reassessment")
    db = _session({Person: person})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)
    reference_time = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

    result = execution.execute_care_continuity_reconciliation(
        db,
        person.id,
        workflow="explicit_change_reassessment",
        source_caregiver_id="caregiver-full-reassessment",
        reference_time=reference_time,
    )

    assert result["workflow"] == "explicit_change_reassessment"
    assert result["source_event_ids"] == []
    assert result["source_evidence_ids"] == []
    assert result["stages"]["reconciliation"] == "completed_in_caller_transaction"
    reconciled.assert_called_once_with(
        db, person.id, reference_time, protected_assertion_ids=None,
    )
    db.commit.assert_not_called()
    db.rollback.assert_not_called()

def test_pending_situation_capture_receipt_does_not_run_reconciliation(monkeypatch):
    person = SimpleNamespace(id="person-pending-situation")
    event = SimpleNamespace(
        id="event-pending-situation",
        evidence_ids=["evidence-pending-situation"],
        created_by_caregiver_id="caregiver-pending-situation",
    )
    evidence = SimpleNamespace(
        id="evidence-pending-situation",
        person_id=person.id,
        uploaded_by_caregiver_id="caregiver-pending-situation",
    )
    db = _session({Person: person, CareEvent: event, Evidence: evidence})
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    result = execution.execute_care_continuity_reconciliation(
        db,
        person.id,
        workflow="situation_capture_pending",
        source_caregiver_id="caregiver-pending-situation",
        source_event_id=event.id,
        source_evidence_ids=[evidence.id],
        reference_time=datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc),
        stage_statuses={"reconciliation": "pending"},
    )

    assert result["lifecycle_status"] == "awaiting_reconciliation"
    assert result["stages"]["reconciliation"] == "pending"
    assert result["source_event_id"] == event.id
    assert result["source_evidence_ids"] == [evidence.id]
    reconciled.assert_not_called()
    db.flush.assert_called_once()
    db.commit.assert_not_called()


def test_recovery_retries_pending_situation_capture_from_persisted_sources(monkeypatch):
    pending = SimpleNamespace(source_refs={
        "source_caregiver_id": "caregiver-recovery",
        "source_event_ids": ["event-recovery"],
        "source_evidence_ids": ["evidence-recovery"],
    })
    event_time = datetime(2026, 12, 4, 9, 30, tzinfo=timezone.utc)
    event = SimpleNamespace(
        id="event-recovery",
        person_id="person-recovery",
        occurred_at=event_time,
    )
    db = Mock()
    queries = iter([
        _Query([pending]),  # pending count
        _Query([pending]),  # first locked batch
        _Query(event),
        _Query([("evidence-recovery",)]),
        _Query([]),         # no further unvisited markers
    ])
    db.query.side_effect = lambda model: next(queries)
    execution_call = Mock(return_value={
        "execution_receipt_id": "recovered-receipt",
        "idempotent_replay": False,
        "lifecycle_status": "completed_in_caller_transaction",
    })
    monkeypatch.setattr(execution, "execute_care_continuity_reconciliation", execution_call)

    result = execution.recover_pending_situation_captures(db, "person-recovery", limit=25)

    assert result["status"] == "completed"
    assert result["pending_count"] == 1
    assert result["recovered_count"] == 1
    assert result["skipped_count"] == 0
    execution_call.assert_called_once_with(
        db,
        "person-recovery",
        workflow="situation_capture",
        source_caregiver_id="caregiver-recovery",
        source_event_id="event-recovery",
        source_related_evidence_ids=["evidence-recovery"],
        reference_time=event_time,
    )
    db.commit.assert_not_called()


def test_recovery_replays_completed_situation_capture_without_duplicate_reconciliation(monkeypatch):
    pending = SimpleNamespace(
        id="pending-marker-replay",
        source_refs={
            "source_event_ids": ["event-already-reconciled"],
            "source_evidence_ids": ["evidence-already-reconciled"],
        },
    )
    event = SimpleNamespace(
        id="event-already-reconciled",
        person_id="person-recovery",
        occurred_at=datetime(2026, 12, 4, 9, 30, tzinfo=timezone.utc),
    )
    db = Mock()
    queries = iter([
        _Query([pending]),  # pending count
        _Query([pending]),  # first locked batch
        _Query(event),
        _Query([("evidence-already-reconciled",)]),
        _Query([]),         # no further unvisited markers
    ])
    db.query.side_effect = lambda model: next(queries)
    execution_call = Mock(return_value={
        "execution_receipt_id": "existing-completed-receipt",
        "idempotent_replay": True,
        "lifecycle_status": "completed_in_caller_transaction",
    })
    monkeypatch.setattr(execution, "execute_care_continuity_reconciliation", execution_call)

    result = execution.recover_pending_situation_captures(db, "person-recovery")

    assert result["status"] == "completed"
    assert result["recovered_count"] == 1
    assert result["items"][0]["idempotent_replay"] is True
    execution_call.assert_called_once()



def test_shared_coordinator_blocks_reconciliation_when_correction_impact_is_incomplete(monkeypatch):
    person = SimpleNamespace(id="person-correction")
    event = SimpleNamespace(id="event-correction", person_id="person-correction", evidence_ids=[])
    correction = SimpleNamespace(
        id="correction-1",
        person_id="person-correction",
        caregiver_id="caregiver-1",
        target_type="care_event",
        target_id="event-correction",
        original_text="Original report",
        corrected_text="Corrected report",
        reason="Caregiver clarification",
    )
    db = _session({
        Person: person,
        CareEvent: event,
        Correction: correction,
        CareRecordRelationship: [],
    })
    monkeypatch.setattr(
        execution,
        "_validate_typed_dependency_impact_endpoints",
        Mock(return_value={"complete": True, "verified_impacted_count": 1, "invalid_endpoint_count": 0, "invalid_impacted_count": 0, "invalid_endpoints": []}),
    )
    monkeypatch.setattr(
        execution,
        "build_typed_record_dependency_impact",
        Mock(return_value={
            "changed_record": {"record_type": "care_event", "record_id": "event-correction"},
            "impacted_record_count": 1,
            "impacted_records": [{"record_type": "appointment_workspace_record", "record_id": "workspace-1"}],
            "impact_complete": False,
            "status": "incomplete",
            "cycle_detected": False,
            "depth_limit_reached": True,
            "node_limit_reached": False,
        }),
    )
    reconciled = Mock()
    monkeypatch.setattr(execution, "reconcile_person_change_intelligence", reconciled)

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-correction",
        workflow="care_record_correction",
        correction_id="correction-1",
        source_event_id="event-correction",
    )

    assert result["lifecycle_status"] == "blocked_incomplete_dependency_impact"
    assert result["stages"]["typed_dependency_impact"] == "incomplete_fail_closed"
    assert result["stages"]["reconciliation"] == "blocked_incomplete_dependency_impact"
    reconciled.assert_not_called()
    receipt = next(
        item for call in db.add.call_args_list
        for item in call.args
        if isinstance(item, CareContinuityExecutionReceipt)
    )
    assert receipt.status == "blocked_incomplete_dependency_impact"
    assert receipt.completed_in_caller_transaction_at is None
    db.commit.assert_not_called()


def test_complete_reenumeration_supersedes_global_barrier_with_original_lineage():
    barrier = SimpleNamespace(
        id="global-barrier-original",
        person_id="person-global-recovery",
        correction_id="correction-original",
        changed_record_type="care_event",
        changed_record_id="event-original",
        dependent_type="__all_consumers__",
        dependent_id="*",
        consumer_kind="global",
        dependency_path={"record_type": "care_event", "record_id": "event-original"},
        prerequisite_revision_vector=[],
        outcome_status="review_required",
        correction_revision_sha256="original-correction-hash",
    )
    correction = SimpleNamespace(
        id="correction-original",
        target_type="care_event",
        target_id="event-original",
        request_sha256="a" * 64,
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    db = _session({
        CareStateRevision: [],
        CareDependencyReassessment: [barrier],
    })

    result = execution._persist_correction_dependency_reassessments(
        db,
        person_id="person-global-recovery",
        correction=correction,
        impact={
            "changed_record": {"record_type": "care_event", "record_id": "event-original"},
            "impact_complete": True,
            "impacted_records": [],
        },
        caregiver_id="caregiver-global-recovery",
        request_id="request-global-recovery",
    )

    assert result["created_count"] == 1
    review = next(
        item for call in db.add.call_args_list
        for item in call.args
        if isinstance(item, CareDependencyReassessment)
    )
    assert review.supersedes_id == barrier.id
    assert review.correction_id == barrier.correction_id
    assert review.changed_record_type == barrier.changed_record_type
    assert review.changed_record_id == barrier.changed_record_id
    assert review.dependent_type == barrier.dependent_type
    assert review.dependent_id == barrier.dependent_id
    assert review.consumer_kind == barrier.consumer_kind
    assert review.correction_revision_sha256 == barrier.correction_revision_sha256


def test_correction_dependency_outcomes_capture_consumer_and_prerequisite_revision_vector():
    person = SimpleNamespace(id="person-vector")
    correction = SimpleNamespace(
        id="correction-vector", target_type="care_event", target_id="event-vector",
    )
    impact = {
        "changed_record": {"record_type": "care_event", "record_id": "event-vector"},
        "impact_complete": True,
        "impacted_records": [{
            "record_type": "appointment_workspace_record",
            "record_id": "workspace-vector",
            "dependency_path": [
                {"record_type": "care_event", "record_id": "event-vector"},
                {"record_type": "appointment_workspace_record", "record_id": "workspace-vector"},
            ],
        }],
    }
    revisions = [
        SimpleNamespace(target_type="care_events", target_id="event-vector", revision_number=4),
        SimpleNamespace(target_type="appointment_workspace_records", target_id="workspace-vector", revision_number=2),
    ]
    db = _session({
        CareStateRevision: revisions,
        CareDependencyReassessment: None,
    })

    result = execution._persist_correction_dependency_reassessments(
        db,
        person_id="person-vector",
        correction=correction,
        impact=impact,
        caregiver_id="caregiver-vector",
        request_id="request-correction-vector",
    )

    assert result == {
        "status": "review_required",
        "created_count": 1,
        "existing_count": 0,
        "impacted_count": 1,
        "impact_complete": True,
        "semantic_review_created_count": 0,
        "semantic_review_existing_count": 0,
        "trace": {
            "request_id": "request-correction-vector",
            "correction_revision_sha256": result["trace"]["correction_revision_sha256"],
        },
    }
    assert len(result["trace"]["correction_revision_sha256"]) == 64
    outcome = next(
        item for call in db.add.call_args_list
        for item in call.args
        if isinstance(item, CareDependencyReassessment)
    )
    assert outcome.consumer_kind == "appointment"
    assert outcome.outcome_status == "review_required"
    assert outcome.dependency_path == impact["impacted_records"][0]["dependency_path"]
    assert outcome.prerequisite_revision_vector[0]["revision_number"] == 4
    assert outcome.prerequisite_revision_vector[1]["revision_number"] == 2
    assert outcome.request_id == "request-correction-vector"
    assert len(outcome.correction_revision_sha256) == 64


def test_dependent_output_review_appends_superseding_event_only_when_prerequisites_match():
    pending = SimpleNamespace(
        id="reassessment-pending",
        correction_id="correction-review",
        changed_record_type="care_event",
        changed_record_id="event-review",
        dependent_type="appointment_workspace_record",
        dependent_id="workspace-review",
        consumer_kind="appointment",
        dependency_path=[
            {"record_type": "care_event", "record_id": "event-review"},
            {"record_type": "appointment_workspace_record", "record_id": "workspace-review"},
        ],
        prerequisite_revision_vector=[
            {
                "record_type": "care_event",
                "record_id": "event-review",
                "revision_table": "care_events",
                "revision_number": 7,
                "revision_status": "known",
            },
            {
                "record_type": "appointment_workspace_record",
                "record_id": "workspace-review",
                "revision_table": "appointment_workspace_records",
                "revision_number": 3,
                "revision_status": "known",
            },
        ],
        outcome_status="review_required",
        supersedes_id=None,
    )
    in_progress = SimpleNamespace(
        id="reassessment-in-progress",
        supersedes_id="reassessment-pending",
        outcome_status="in_progress",
    )
    db = _session({
        CareDependencyReassessment: [pending, in_progress],
        CareStateRevision: [
            SimpleNamespace(target_type="care_events", target_id="event-review", revision_number=7),
            SimpleNamespace(target_type="appointment_workspace_records", target_id="workspace-review", revision_number=3),
        ],
    })

    result = execution.record_care_dependency_reassessment_review(
        db,
        person_id="person-review",
        dependent_type="appointment_workspace_record",
        dependent_id="workspace-review",
        caregiver_id="caregiver-review",
        review_outcome="reviewed_current",
    )

    assert result == {"status": "reviewed_current", "reviewed_count": 1}
    review = next(
        item for call in db.add.call_args_list
        for item in call.args
        if isinstance(item, CareDependencyReassessment)
    )
    assert review.outcome_status == "reviewed_current"
    assert review.supersedes_id == "reassessment-in-progress"
    assert review.reason_code == "caregiver_reviewed_current_output"


def test_dependent_output_review_refuses_when_prerequisite_revision_changed():
    pending = SimpleNamespace(
        id="reassessment-pending-stale",
        correction_id="correction-review-stale",
        changed_record_type="care_event",
        changed_record_id="event-review-stale",
        dependent_type="appointment_workspace_record",
        dependent_id="workspace-review-stale",
        consumer_kind="appointment",
        dependency_path=[],
        prerequisite_revision_vector=[{
            "record_type": "care_event",
            "record_id": "event-review-stale",
            "revision_table": "care_events",
            "revision_number": 7,
            "revision_status": "known",
        }],
        outcome_status="review_required",
        supersedes_id=None,
    )
    db = _session({
        CareDependencyReassessment: [pending],
        CareStateRevision: [
            SimpleNamespace(target_type="care_events", target_id="event-review-stale", revision_number=8),
        ],
    })

    with pytest.raises(execution.CareContinuityExecutionError, match="prerequisite changed"):
        execution.record_care_dependency_reassessment_review(
            db,
            person_id="person-review-stale",
            dependent_type="appointment_workspace_record",
            dependent_id="workspace-review-stale",
            caregiver_id="caregiver-review-stale",
        )
    db.add.assert_not_called()


def test_correction_dependency_loader_builds_only_explicit_assertion_assessment_and_evidence_edges():
    assertion = SimpleNamespace(
        id="assertion-dependent",
        source_event_id="event-root",
        evidence_ids=["evidence-a"],
        recorded_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    event = SimpleNamespace(
        id="event-root",
        evidence_ids=["evidence-b"],
        recorded_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    baseline = SimpleNamespace(
        id="baseline-dependent", evidence_ids=["evidence-b"],
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    change = SimpleNamespace(
        id="change-dependent", baseline_id="baseline-dependent",
        subject_type="care_event", subject_id="event-root", evidence_ids=[],
        created_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
    )
    claim_dependency = SimpleNamespace(
        id="claim-dependency-1",
        claim_id="assertion-dependent",
        depends_on_claim_id="assertion-root",
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    assessment = SimpleNamespace(
        id="assessment-1",
        claim_id="assertion-dependent",
        evidence_links=[{"evidence_id": "evidence-c"}],
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    workspace_record = SimpleNamespace(
        id="workspace-record-dependent",
        person_id="person-edge-loader",
        appointment_id="appointment-dependent",
        payload={
            "healthcareInteraction": {
                "source_document_id": "evidence-workspace-nested",
            },
        },
    )
    workspace_revision = SimpleNamespace(
        id="workspace-revision-dependent",
        record_id="workspace-record-dependent",
        person_id="person-edge-loader",
        changed_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        payload={
            "attachedEvidenceIds": ["evidence-workspace", "evidence-workspace-stale"],
            "healthcareInteraction": {
                "source_document_id": "evidence-workspace-nested",
                "investigations": [{"id": "lab-1", "evidence_ids": ["evidence-workspace-nested-2"]}],
            },
        },
    )
    follow_up_loop = SimpleNamespace(
        id="follow-up-loop-dependent",
        source_type="appointment_workspace_follow_up",
        source_id="workspace-record-dependent:follow-up-1",
        evidence=[{
            "record_type": "appointment_workspace",
            "record_id": "workspace-record-dependent",
            "workspace_revision_id": "workspace-revision-dependent",
            "appointment_id": "appointment-dependent",
            "source_type": "appointment_workspace_follow_up",
            "evidence_ids": ["evidence-follow-up"],
        }],
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    workspace_event_dependency = SimpleNamespace(
        id="workspace-event-dependency",
        source_type="appointment_workspace_record",
        source_id="workspace-record-dependent",
        relationship_type="depends_on",
        target_type="care_event",
        target_id="event-root",
    )
    stale_workspace_evidence_dependency = SimpleNamespace(
        id="workspace-stale-evidence-dependency",
        source_type="appointment_workspace_record",
        source_id="workspace-record-dependent",
        relationship_type="uses_as_evidence",
        target_type="evidence",
        target_id="evidence-workspace-stale",
    )
    db = _session({
        CareRecordRelationship: [workspace_event_dependency, stale_workspace_evidence_dependency],
        AppointmentWorkspaceRecord: [workspace_record],
        CareAssertion: [assertion],
        EvidenceClaimDependency: [claim_dependency],
        EvidenceClaimAssessment: [assessment],
        CareEvent: [event],
        Baseline: [baseline],
        Change: [change],
        AppointmentWorkspaceRevision: [workspace_revision],
        OpenLoopRecord: [follow_up_loop],
    })

    edges, truncated = execution._load_correction_dependency_edges(
        db, person_id="person-edge-loader",
    )

    assert truncated is False
    pairs = {
        (
            edge.source_type, edge.source_id, edge.relationship_type,
            edge.target_type, edge.target_id,
        )
        for edge in edges
    }
    assert (
        "care_assertion", "assertion-dependent", "derived_from",
        "care_event", "event-root",
    ) in pairs
    assert (
        "care_assertion", "assertion-dependent", "depends_on",
        "care_assertion", "assertion-root",
    ) in pairs
    assert (
        "evidence_claim_assessment", "assessment-1", "supports_assessment",
        "care_assertion", "assertion-dependent",
    ) in pairs
    assert (
        "evidence_claim_assessment", "assessment-1", "uses_as_evidence",
        "evidence", "evidence-c",
    ) in pairs
    assert (
        "care_event", "event-root", "uses_as_evidence",
        "evidence", "evidence-b",
    ) in pairs
    assert (
        "baseline", "baseline-dependent", "uses_as_evidence",
        "evidence", "evidence-b",
    ) in pairs
    assert (
        "baseline", "baseline-dependent", "derived_from",
        "care_event", "event-root",
    ) in pairs
    assert (
        "change", "change-dependent", "derived_from",
        "baseline", "baseline-dependent",
    ) in pairs
    assert (
        "appointment_workspace_revision", "workspace-revision-dependent", "derived_from",
        "appointment_workspace_record", "workspace-record-dependent",
    ) in pairs
    assert (
        "appointment_workspace_revision", "workspace-revision-dependent", "uses_as_evidence",
        "evidence", "evidence-workspace",
    ) in pairs
    assert (
        "appointment_workspace_revision", "workspace-revision-dependent", "uses_as_evidence",
        "evidence", "evidence-workspace-nested",
    ) in pairs
    assert (
        "appointment_workspace_revision", "workspace-revision-dependent", "uses_as_evidence",
        "evidence", "evidence-workspace-nested-2",
    ) in pairs
    assert (
        "appointment_workspace_revision", "workspace-revision-dependent", "uses_as_evidence",
        "evidence", "evidence-workspace-stale",
    ) in pairs
    assert not (
        "appointment_workspace_record", "workspace-record-dependent", "uses_as_evidence",
        "evidence", "evidence-workspace-stale",
    ) in pairs
    assert (
        "appointment_workspace_record", "workspace-record-dependent", "uses_as_evidence",
        "evidence", "evidence-workspace-nested",
    ) in pairs
    assert (
        "appointment_workspace_record", "workspace-record-dependent", "depends_on",
        "appointment", "appointment-dependent",
    ) in pairs
    assert (
        "open_loop_record", "follow-up-loop-dependent", "informed_by",
        "appointment_workspace_revision", "workspace-revision-dependent",
    ) in pairs
    assert (
        "open_loop_record", "follow-up-loop-dependent", "informed_by",
        "appointment_workspace_record", "workspace-record-dependent",
    ) in pairs
    assert (
        "open_loop_record", "follow-up-loop-dependent", "informed_by",
        "appointment", "appointment-dependent",
    ) in pairs
    assert (
        "open_loop_record", "follow-up-loop-dependent", "uses_as_evidence",
        "evidence", "evidence-follow-up",
    ) in pairs
    impact = execution.build_typed_record_dependency_impact(
        edges, "care_event", "event-root",
    )
    impacted_pairs = {
        (item["record_type"], item["record_id"])
        for item in impact["impacted_records"]
    }
    assert ("appointment_workspace_record", "workspace-record-dependent") in impacted_pairs
    assert ("appointment_workspace_revision", "workspace-revision-dependent") in impacted_pairs
    assert ("open_loop_record", "follow-up-loop-dependent") in impacted_pairs
    assert ("baseline", "baseline-dependent") in impacted_pairs
    assert ("change", "change-dependent") in impacted_pairs
    assert impact["impact_complete"] is True

    nested_evidence_impact = execution.build_typed_record_dependency_impact(
        edges, "evidence", "evidence-workspace-nested",
    )
    nested_impacted_pairs = {
        (item["record_type"], item["record_id"])
        for item in nested_evidence_impact["impacted_records"]
    }
    assert ("appointment_workspace_record", "workspace-record-dependent") in nested_impacted_pairs
    assert ("appointment_workspace_revision", "workspace-revision-dependent") in nested_impacted_pairs
    assert ("open_loop_record", "follow-up-loop-dependent") in nested_impacted_pairs
    assert ("baseline", "baseline-dependent") in nested_impacted_pairs
    assert ("change", "change-dependent") in nested_impacted_pairs
    assert nested_evidence_impact["impact_complete"] is True

    historical_evidence_impact = execution.build_typed_record_dependency_impact(
        edges, "evidence", "evidence-workspace-stale",
    )
    historical_impacted_pairs = {
        (item["record_type"], item["record_id"])
        for item in historical_evidence_impact["impacted_records"]
    }
    assert ("appointment_workspace_revision", "workspace-revision-dependent") in historical_impacted_pairs
    assert ("appointment_workspace_record", "workspace-record-dependent") not in historical_impacted_pairs
    assert historical_evidence_impact["impact_complete"] is True


def test_completed_correction_reports_downstream_review_required_without_claiming_consumers_are_reassessed(monkeypatch):
    person = SimpleNamespace(id="person-complete-review")
    event = SimpleNamespace(id="event-complete-review", person_id="person-complete-review", evidence_ids=[])
    correction = SimpleNamespace(
        id="correction-complete-review",
        person_id="person-complete-review",
        caregiver_id="caregiver-complete-review",
        target_type="care_event",
        target_id="event-complete-review",
    )
    db = _session({
        Person: person,
        CareEvent: event,
        Correction: correction,
        CareRecordRelationship: [],
        CareStateRevision: [],
        CareDependencyReassessment: None,
    })
    monkeypatch.setattr(
        execution,
        "_validate_typed_dependency_impact_endpoints",
        Mock(return_value={"complete": True, "verified_impacted_count": 1, "invalid_endpoint_count": 0, "invalid_impacted_count": 0, "invalid_endpoints": []}),
    )
    monkeypatch.setattr(
        execution,
        "build_typed_record_dependency_impact",
        Mock(return_value={
            "changed_record": {"record_type": "care_event", "record_id": "event-complete-review"},
            "impacted_record_count": 1,
            "impacted_records": [{
                "record_type": "care_decision",
                "record_id": "decision-complete-review",
                "dependency_path": [
                    {"record_type": "care_event", "record_id": "event-complete-review"},
                    {"record_type": "care_decision", "record_id": "decision-complete-review"},
                ],
            }],
            "impact_complete": True,
            "status": "complete",
            "cycle_detected": False,
            "depth_limit_reached": False,
            "node_limit_reached": False,
        }),
    )
    monkeypatch.setattr(
        execution, "reconcile_person_change_intelligence",
        Mock(return_value={"status": "completed"}),
    )

    result = execution.execute_care_continuity_reconciliation(
        db,
        "person-complete-review",
        workflow="care_record_correction",
        correction_id="correction-complete-review",
        source_event_id="event-complete-review",
    )

    assert result["lifecycle_status"] == "completed_with_dependent_review_required"
    assert result["stages"]["reconciliation"] == "completed_in_caller_transaction"
    assert result["stages"]["dependent_reassessment"] == "review_required"
    receipt = next(
        item for call in db.add.call_args_list
        for item in call.args
        if isinstance(item, CareContinuityExecutionReceipt)
    )
    assert receipt.status == "completed_with_dependent_review_required"
    assert receipt.completed_in_caller_transaction_at is not None


def test_explicitly_regenerated_output_review_supersedes_with_current_revision_vector():
    pending = SimpleNamespace(
        id="reassessment-refresh-vector",
        correction_id="correction-refresh-vector",
        changed_record_type="care_event",
        changed_record_id="event-refresh-vector",
        dependent_type="daily_intelligence",
        dependent_id="summary-refresh-vector",
        consumer_kind="summary",
        dependency_path=[
            {"record_type": "care_event", "record_id": "event-refresh-vector"},
            {"record_type": "daily_intelligence", "record_id": "summary-refresh-vector"},
        ],
        prerequisite_revision_vector=[{
            "record_type": "care_event",
            "record_id": "event-refresh-vector",
            "revision_table": "care_events",
            "revision_number": 4,
            "revision_status": "known",
        }],
        outcome_status="review_required",
        supersedes_id=None,
    )
    db = _session({
        CareDependencyReassessment: [pending],
        CareStateRevision: [
            SimpleNamespace(target_type="care_events", target_id="event-refresh-vector", revision_number=6),
        ],
    })

    result = execution.record_care_dependency_reassessment_review(
        db,
        person_id="person-refresh-vector",
        dependent_type="daily_intelligence",
        dependent_id="summary-refresh-vector",
        caregiver_id="caregiver-refresh-vector",
        review_outcome="reviewed_current",
        review_rationale="The daily summary was regenerated from the current event and appointment set.",
        refresh_prerequisite_revision_vector=True,
    )

    assert result == {"status": "reviewed_current", "reviewed_count": 1}
    review = next(
        item for call in db.add.call_args_list
        for item in call.args
        if isinstance(item, CareDependencyReassessment)
    )
    assert review.prerequisite_revision_vector[0]["revision_number"] == 6
    assert review.review_rationale.startswith("The daily summary was regenerated")


def test_incomplete_correction_dependency_graph_persists_person_wide_consumer_barrier():
    correction = SimpleNamespace(
        id="correction-incomplete-barrier",
        target_type="care_event",
        target_id="event-incomplete-barrier",
    )
    db = _session({
        CareStateRevision: [],
        CareDependencyReassessment: None,
    })
    result = execution._persist_correction_dependency_reassessments(
        db,
        person_id="person-incomplete-barrier",
        correction=correction,
        impact={
            "changed_record": {"record_type": "care_event", "record_id": "event-incomplete-barrier"},
            "impact_complete": False,
            "impacted_records": [],
        },
        caregiver_id="caregiver-incomplete-barrier",
    )
    barrier = next(
        item for call in db.add.call_args_list
        for item in call.args
        if isinstance(item, CareDependencyReassessment)
    )
    assert result["status"] == "blocked_incomplete_impact"
    assert barrier.dependent_type == "__all_consumers__"
    assert barrier.dependent_id == "*"
    assert barrier.reason_code == "dependency_graph_incomplete"
    assert barrier.outcome_status == "review_required"


def test_global_correction_barrier_blocks_all_consumer_types_until_superseded():
    pending = SimpleNamespace(
        id="global-barrier-pending",
        outcome_status="review_required",
        supersedes_id=None,
    )
    reviewed = SimpleNamespace(
        id="global-barrier-reviewed",
        outcome_status="reviewed_current",
        supersedes_id="global-barrier-pending",
    )
    db_pending = _session({CareDependencyReassessment: [pending]})
    db_pending.begin_nested.return_value = nullcontext()
    assert execution.has_unresolved_care_dependency_reassessment(
        db_pending,
        person_id="person-global-barrier",
        dependent_type="appointment",
        dependent_id="appointment-any",
    ) is True

    db_reviewed = _session({CareDependencyReassessment: [pending, reviewed]})
    db_reviewed.begin_nested.return_value = nullcontext()
    assert execution.has_unresolved_care_dependency_reassessment(
        db_reviewed,
        person_id="person-global-barrier",
        dependent_type="caregiver_handoff",
        dependent_id="handoff-any",
    ) is False


def test_bulk_dependency_lookup_returns_only_pending_requested_consumers():
    pending_a = SimpleNamespace(
        id="pending-a", person_id="person-bulk", dependent_type="appointment",
        dependent_id="appointment-a", outcome_status="review_required", supersedes_id=None,
    )
    pending_b = SimpleNamespace(
        id="pending-b", person_id="person-bulk", dependent_type="appointment",
        dependent_id="appointment-b", outcome_status="review_required", supersedes_id=None,
    )
    reviewed_a = SimpleNamespace(
        id="reviewed-a", person_id="person-bulk", dependent_type="appointment",
        dependent_id="appointment-a", outcome_status="reviewed_current", supersedes_id="pending-a",
    )
    db = _session({CareDependencyReassessment: [pending_a, reviewed_a, pending_b]})
    db.begin_nested.return_value = nullcontext()

    result = execution.unresolved_care_dependency_ids(
        db,
        person_id="person-bulk",
        dependent_type="appointment",
        dependent_ids={"appointment-a", "appointment-b", "appointment-not-returned"},
    )

    assert result == {"appointment-b"}
    db.rollback.assert_not_called()


def test_bulk_dependency_lookup_person_wide_barrier_withholds_every_requested_consumer():
    barrier = SimpleNamespace(
        id="global-pending", person_id="person-bulk-global",
        dependent_type="__all_consumers__", dependent_id="*",
        outcome_status="review_required", supersedes_id=None,
    )
    db = _session({CareDependencyReassessment: [barrier]})
    db.begin_nested.return_value = nullcontext()

    result = execution.unresolved_care_dependency_ids(
        db,
        person_id="person-bulk-global",
        dependent_type="appointment",
        dependent_ids={"appointment-a", "appointment-b"},
    )

    assert result == {"appointment-a", "appointment-b"}


def test_bulk_dependency_lookup_fails_closed_for_all_requested_consumers():
    db = Mock()
    db.begin_nested.return_value = nullcontext()
    db.query.side_effect = RuntimeError("simulated dependency ledger outage")

    result = execution.unresolved_care_dependency_ids(
        db,
        person_id="person-bulk-failure",
        dependent_type="appointment",
        dependent_ids={"appointment-a", "appointment-b"},
    )

    assert result == {"appointment-a", "appointment-b"}
    db.rollback.assert_not_called()


def test_dependency_freshness_ledger_read_is_bounded_and_fails_closed(monkeypatch):
    pending = SimpleNamespace(
        id="bounded-review-pending", outcome_status="review_required",
        supersedes_id=None,
    )
    db = _session({CareDependencyReassessment: [pending, pending, pending]})
    db.begin_nested.return_value = nullcontext()
    monkeypatch.setattr(execution, "MAX_CARE_DEPENDENCY_REASSESSMENTS_FOR_FRESHNESS", 2)

    assert execution.has_unresolved_care_dependency_reassessment(
        db, person_id="person-bounded-review",
        dependent_type="appointment", dependent_id="appointment-bounded",
    ) is True


def test_dependency_freshness_read_failure_does_not_rollback_callers_transaction():
    db = Mock()
    db.begin_nested.return_value = nullcontext()
    db.query.side_effect = RuntimeError("simulated ledger read failure")

    assert execution.has_unresolved_care_dependency_reassessment(
        db, person_id="person-ledger-failure",
        dependent_type="handoff_draft", dependent_id="draft-ledger-failure",
    ) is True
    db.rollback.assert_not_called()


def test_person_wide_incomplete_dependency_barrier_cannot_be_manually_reviewed():
    with pytest.raises(
        execution.CareContinuityExecutionError,
        match="complete correction dependency re-enumeration",
    ):
        execution.record_care_dependency_reassessment_review(
            Mock(),
            person_id="person-global",
            dependent_type="__all_consumers__",
            dependent_id="*",
            caregiver_id="caregiver-global",
            review_outcome="reviewed_current",
        )


def test_correction_semantic_scan_keeps_superseded_source_only_as_review_candidate():
    corrected = SimpleNamespace(
        id="assertion-corrected", person_id="person-semantic",
        subject_type="care_recipient", subject_id="recipient-semantic",
        field="breathing", assertion_kind="time_bound_observation",
        asserted_value="shortness of breath", source_text="Reported shortness of breath.",
        source_context={"setting": "home"}, assertion_status="superseded",
        observed_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        recorded_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
        source_label="Caregiver A", created_by_caregiver_id="caregiver-a",
        superseded_by_assertion_id="assertion-replacement",
    )
    related = SimpleNamespace(
        id="assertion-related", person_id="person-semantic",
        subject_type="care_recipient", subject_id="recipient-semantic",
        field="breathing", assertion_kind="time_bound_observation",
        asserted_value="difficulty breathing", source_text="Caregiver noticed difficulty breathing.",
        source_context={"setting": "clinic"}, assertion_status="reported",
        observed_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
        recorded_at=datetime(2026, 12, 3, tzinfo=timezone.utc),
        source_label="Caregiver B", created_by_caregiver_id="caregiver-b",
        superseded_by_assertion_id=None,
    )
    db = _session({CareAssertion: [corrected, related]})
    correction = SimpleNamespace(target_type="care_assertion", target_id="assertion-corrected")
    result = execution._load_semantic_correction_review_candidates(
        db, person_id="person-semantic", correction=correction,
    )
    assert result["complete"] is True
    assert len(result["candidates"]) == 1
    candidate = result["candidates"][0]
    assert candidate["related_assertion_id"] == "assertion-related"
    assert candidate["review_only"] is True
    assert candidate["automatic_relationship_write"] is False


def test_correction_semantic_scan_truncation_blocks_completeness_claim():
    rows = [
        SimpleNamespace(
            id=f"assertion-{index}", person_id="person-semantic-bound",
            subject_type="care_recipient", subject_id="recipient-semantic",
            field="breathing", assertion_kind="time_bound_observation",
            asserted_value="shortness of breath", source_text="Reported breathing difficulty.",
            source_context={}, assertion_status="reported",
            observed_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
            recorded_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
            source_label="Caregiver", created_by_caregiver_id="caregiver-a",
            superseded_by_assertion_id=None,
        )
        for index in range(3)
    ]
    db = _session({CareAssertion: rows})
    result = execution._load_semantic_correction_review_candidates(
        db,
        person_id="person-semantic-bound",
        correction=SimpleNamespace(target_type="care_assertion", target_id="assertion-0"),
        max_pairs=1,
    )
    assert result["complete"] is False
    assert result["truncated"] is True
    assert result["status"] == "indeterminate_truncated"


def test_semantic_relationship_candidate_is_persisted_as_review_only_not_dependency_edge():
    correction = SimpleNamespace(
        id="correction-semantic-review",
        target_type="care_assertion",
        target_id="assertion-corrected",
    )
    db = _session({
        CareStateRevision: [],
        CareDependencyReassessment: None,
    })
    result = execution._persist_correction_dependency_reassessments(
        db,
        person_id="person-semantic-review",
        correction=correction,
        impact={
            "changed_record": {"record_type": "care_assertion", "record_id": "assertion-corrected"},
            "impact_complete": True,
            "impacted_records": [],
            "semantic_review_candidates": [{
                "candidate_id": "semantic-candidate-1",
                "left_assertion_id": "assertion-corrected",
                "right_assertion_id": "assertion-related",
                "changed_assertion_ids": ["assertion-corrected"],
                "related_assertion_id": "assertion-related",
                "candidate_relation": "possible_contradiction",
                "temporal_status": "overlapping_observation_windows",
                "context_status": "context_differs",
                "reporter_relation": "different_reporters",
                "uncertainty_present": False,
                "negation_mismatch": True,
            }],
        },
        caregiver_id="caregiver-semantic-review",
    )
    review = next(
        item for call in db.add.call_args_list
        for item in call.args
        if isinstance(item, CareDependencyReassessment)
        and item.dependent_type == "semantic_relationship_candidate"
    )
    assert result["status"] == "review_required"
    assert result["semantic_review_created_count"] == 1
    assert review.dependent_id == "semantic-candidate-1"
    assert review.consumer_kind == "semantic_review"
    assert review.reason_code == "semantic_relationship_candidate"
    assert review.outcome_status == "review_required"
    assert review.dependency_path == [
        {"record_type": "care_assertion", "record_id": "assertion-corrected"},
        {"record_type": "care_assertion", "record_id": "assertion-related"},
    ]
    assert "automatic_relationship_write" in review.review_rationale


def test_dependent_output_review_refuses_when_prerequisite_revision_is_unavailable():
    pending = SimpleNamespace(
        id="reassessment-pending-unknown",
        correction_id="correction-review-unknown",
        changed_record_type="care_event",
        changed_record_id="event-review-unknown",
        dependent_type="appointment_workspace_record",
        dependent_id="workspace-review-unknown",
        consumer_kind="appointment",
        dependency_path=[],
        prerequisite_revision_vector=[{
            "record_type": "care_event",
            "record_id": "event-review-unknown",
            "revision_table": "care_events",
            "revision_number": None,
            "revision_status": "no_revision_record",
        }],
        outcome_status="review_required",
        supersedes_id=None,
    )
    db = _session({
        CareDependencyReassessment: [pending],
        CareStateRevision: [],
    })
    with pytest.raises(execution.CareContinuityExecutionError, match="revision is unavailable"):
        execution.record_care_dependency_reassessment_review(
            db,
            person_id="person-review-unknown",
            dependent_type="appointment_workspace_record",
            dependent_id="workspace-review-unknown",
            caregiver_id="caregiver-review-unknown",
        )
    db.add.assert_not_called()


def test_handoff_snapshot_sources_become_typed_correction_dependencies():
    edges, incomplete = _handoff_snapshot_dependency_edges(
        {
            "source_records": [
                {"source_table": "care_events", "source_id": "event-1"},
                {"source_table": "care_assertions", "source_id": "assertion-1"},
                {"source_table": "evidence", "source_id": "evidence-1"},
            ],
        },
        dependent_type="handoff_draft",
        dependent_id="draft-1",
        edge_prefix="test-handoff",
    )

    assert incomplete is False
    assert {
        (edge.source_type, edge.source_id, edge.relationship_type, edge.target_type, edge.target_id)
        for edge in edges
    } == {
        ("handoff_draft", "draft-1", "prepared_from", "care_event", "event-1"),
        ("handoff_draft", "draft-1", "prepared_from", "care_assertion", "assertion-1"),
        ("handoff_draft", "draft-1", "prepared_from", "evidence", "evidence-1"),
    }


def test_handoff_snapshot_unknown_or_omitted_sources_fail_closed():
    unknown_edges, unknown_incomplete = _handoff_snapshot_dependency_edges(
        {"source_records": [{"source_table": "future_unmapped_table", "source_id": "source-1"}]},
        dependent_type="handoff_draft",
        dependent_id="draft-2",
        edge_prefix="test-handoff",
    )
    omitted_edges, omitted_incomplete = _handoff_snapshot_dependency_edges(
        {"source_records": [], "model_context_omitted_source_count": 2},
        dependent_type="handoff_draft",
        dependent_id="draft-3",
        edge_prefix="test-handoff",
    )
    missing_list_edges, missing_list_incomplete = _handoff_snapshot_dependency_edges(
        {"model_context_omitted_source_count": 1},
        dependent_type="handoff_draft",
        dependent_id="draft-4",
        edge_prefix="test-handoff",
    )
    legacy_edges, legacy_incomplete = _handoff_snapshot_dependency_edges(
        {"legacy_snapshot": True},
        dependent_type="handoff_draft",
        dependent_id="draft-5",
        edge_prefix="test-handoff",
    )
    partial_edges, partial_incomplete = _handoff_snapshot_dependency_edges(
        {
            "source_records": [{"source_table": "care_events", "source_id": "event-partial"}],
            "retrieval_complete": False,
            "partial_sources": [{"source": "care_events", "reason": "page_limit"}],
        },
        dependent_type="handoff_draft",
        dependent_id="draft-6",
        edge_prefix="test-handoff",
    )

    assert unknown_edges == []
    assert unknown_incomplete is True
    assert omitted_edges == []
    assert omitted_incomplete is True
    assert missing_list_edges == []
    assert missing_list_incomplete is True
    assert legacy_edges == []
    assert legacy_incomplete is True
    assert len(partial_edges) == 1
    assert partial_incomplete is True



def test_recovery_claims_only_a_bounded_skip_locked_batch():
    pending = [
        SimpleNamespace(source_refs={"source_event_ids": []})
        for _ in range(5)
    ]
    pending_count_query = _Query(pending)
    completed_query = _Query([])
    first_batch = _Query(pending[:2])
    second_batch = _Query(pending[2:4])
    third_batch = _Query(pending[4:])
    empty_batch = _Query([])
    queries = iter([
        pending_count_query,
        first_batch,
        second_batch,
        third_batch,
        empty_batch,
    ])
    db = Mock()
    db.query.side_effect = lambda model: next(queries)

    result = execution.recover_pending_situation_captures(db, "person-bounded", limit=2)

    assert result["pending_count"] == 5
    assert result["recovered_count"] == 0
    assert result["skipped_count"] == 5
    for batch, expected_limit in zip(
        (first_batch, second_batch, third_batch),
        (100, 98, 96),
    ):
        assert batch.limit_value == expected_limit
        assert batch.for_update_options == {"skip_locked": True}

def test_recovery_stops_after_bounded_scan_budget_when_markers_are_unrecoverable():
    pending = [
        SimpleNamespace(
            id=f"unrecoverable-marker-{index}",
            source_refs={"source_event_ids": []},
        )
        for index in range(150)
    ]
    db = Mock()
    queries = iter([
        _Query(pending),       # exact pending count
        _Query(pending[:100]), # bounded first scan page
        _Query([]),            # next page not available in this pass
    ])
    db.query.side_effect = lambda model: next(queries)

    result = execution.recover_pending_situation_captures(
        db, "person-scan-bound", limit=1,
    )

    assert result["status"] == "scan_limit_reached"
    assert result["pending_count"] == 150
    assert result["scanned_count"] == 100
    assert result["scan_limit"] == 100
    assert result["skipped_count"] == 100
    assert result["recovered_count"] == 0


def test_appointment_workspace_revision_tracks_parent_and_validated_evidence():
    revision = SimpleNamespace(
        id="workspace-revision-1",
        record_id="workspace-1",
        payload={
            "attachedEvidenceIds": ["evidence-1", "evidence-2"],
            "healthcareInteraction": {
                "source_document_id": "evidence-3",
                "investigations": [{"id": "lab-1", "evidence_ids": ["evidence-4"]}],
            },
            "unrelatedMetadata": {"evidence_ids": ["evidence-not-a-source"]},
        },
    )

    edges, incomplete = _appointment_workspace_revision_dependency_edges(revision)

    assert incomplete is False
    assert {
        (edge.source_type, edge.source_id, edge.relationship_type, edge.target_type, edge.target_id)
        for edge in edges
    } == {
        ("appointment_workspace_revision", "workspace-revision-1", "derived_from", "appointment_workspace_record", "workspace-1"),
        ("appointment_workspace_revision", "workspace-revision-1", "uses_as_evidence", "evidence", "evidence-1"),
        ("appointment_workspace_revision", "workspace-revision-1", "uses_as_evidence", "evidence", "evidence-2"),
        ("appointment_workspace_revision", "workspace-revision-1", "uses_as_evidence", "evidence", "evidence-3"),
        ("appointment_workspace_revision", "workspace-revision-1", "uses_as_evidence", "evidence", "evidence-4"),
    }
    assert not any(edge.target_id == "evidence-not-a-source" for edge in edges)


def test_decision_outcome_lineage_survives_older_schema_without_event_ids():
    edges = execution._decision_outcome_dependency_edges([{
        "id": "outcome-legacy",
        "decision_id": "decision-legacy",
        "evidence_ids": ["evidence-legacy"],
    }])
    assert {
        (edge.source_type, edge.source_id, edge.relationship_type, edge.target_type, edge.target_id)
        for edge in edges
    } == {
        ("decision_outcome", "outcome-legacy", "informed_by", "care_decision", "decision-legacy"),
        ("decision_outcome", "outcome-legacy", "uses_as_evidence", "evidence", "evidence-legacy"),
    }


def test_appointment_workspace_revision_malformed_sources_fail_closed():
    malformed_payload = SimpleNamespace(
        id="workspace-revision-2",
        record_id="workspace-2",
        payload={"attachedEvidenceIds": "not-a-list"},
    )
    malformed_nested = SimpleNamespace(
        id="workspace-revision-nested-malformed",
        record_id="workspace-4",
        payload={"healthcareInteraction": {"investigations": [{"evidence_ids": "not-a-list"}]}},
    )
    missing_parent = SimpleNamespace(
        id="workspace-revision-3",
        record_id=None,
        payload={"attachedEvidenceIds": []},
    )

    edges, incomplete = _appointment_workspace_revision_dependency_edges(malformed_payload)
    nested_edges, nested_incomplete = _appointment_workspace_revision_dependency_edges(malformed_nested)
    missing_edges, missing_incomplete = _appointment_workspace_revision_dependency_edges(missing_parent)

    assert len(edges) == 1
    assert incomplete is True
    assert len(nested_edges) == 1
    assert nested_incomplete is True
    assert missing_edges == []
    assert missing_incomplete is True

def test_handoff_source_allowlist_has_complete_typed_dependency_mappings():
    expected_source_tables = {
        "care_facts", "open_loop_records", "open_loop_intelligence",
        "decision_outcomes", "care_action_outcomes", "contradictions",
        "contradiction_resolution_events", "care_assertions",
        "uncertainty_assessments", "care_decisions", "open_questions",
        "information_gaps", "care_timeline_entries", "care_events",
        "care_transitions", "caregiver_profiles", "caregiver_roles",
        "caregiver_responsibilities", "caregiver_handoffs", "caregiver_contexts",
        "caregiver_activities", "caregiver_observations", "caregiver_perspectives",
        "care_network_relationships", "responsibility_gaps", "perspective_conflicts",
        "duplicate_actions", "appointments", "actions", "baselines",
        "evidence_freshness_assessments", "evidence_review_records",
        "evidence_claim_assessments", "evidence_completeness_policies",
        "evidence_completeness_assessments", "evidence_freshness_policies",
    }

    assert expected_source_tables.issubset(execution._HANDOFF_SOURCE_TABLE_TYPES)
    for source_table in expected_source_tables:
        record_type = execution._HANDOFF_SOURCE_TABLE_TYPES[source_table]
        assert record_type in execution._DEPENDENCY_TARGET_TABLES

