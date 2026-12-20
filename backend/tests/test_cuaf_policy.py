from app.services.cuaf import (
    CUAF_POLICY_VERSION,
    OPERATION_POLICIES,
    payload_fingerprint,
)


def test_cuaf_policy_has_non_downgradable_high_risk_operations():
    assert CUAF_POLICY_VERSION == "cuaf.v1"
    for operation in (
        "lcr.assertion.create",
        "lcr.assertion.correct",
        "lcr.record.delete",
        "handoff.send",
        "provider.message.send",
        "medication.change",
    ):
        policy = OPERATION_POLICIES[operation]
        assert policy["approval"] == "explicit"
        assert policy["standing"] is False
        assert policy["risk"] in {"high", "critical"}


def test_module_operations_keep_user_intent_and_high_risk_approval_distinct():
    assert OPERATION_POLICIES["daily.capture"]["approval"] == "user_initiated"
    assert OPERATION_POLICIES["appointment.workspace.save"]["approval"] == "user_initiated"
    assert OPERATION_POLICIES["document.candidate.accept"]["approval"] == "explicit"
    assert OPERATION_POLICIES["handoff.send"]["approval"] == "explicit"
    assert OPERATION_POLICIES["plugin.execute"]["approval"] == "explicit"


def test_standing_permissions_are_limited_to_read_and_import_capabilities():
    standing = {
        operation for operation, policy in OPERATION_POLICIES.items()
        if policy["standing"]
    }
    assert standing == {"calendar.read", "calendar.import"}
    assert all(OPERATION_POLICIES[item]["risk"] in {"low", "medium"} for item in standing)


def test_payload_fingerprint_is_order_independent_and_content_sensitive():
    first = {"recipient": "provider-1", "message": "Please call me"}
    reordered = {"message": "Please call me", "recipient": "provider-1"}
    changed = {"recipient": "provider-2", "message": "Please call me"}
    assert payload_fingerprint(first) == payload_fingerprint(reordered)
    assert payload_fingerprint(first) != payload_fingerprint(changed)
    assert len(payload_fingerprint(first)) == 64


def test_understanding_confirmation_accepts_explicit_subject_confirmation():
    import inspect
    from app.services.cuaf import confirm_understanding

    parameters = inspect.signature(confirm_understanding).parameters
    assert "subject_confirmed" in parameters
    assert parameters["subject_confirmed"].default is False


def test_assertion_mutation_guard_covers_new_dirty_and_deleted_rows():
    from pathlib import Path

    source = Path(__file__).parents[1] / "app" / "services" / "care_continuity.py"
    code = source.read_text(encoding="utf-8")
    guard_start = code.index("def _enforce_cuaf_care_assertion_mutations")
    guard_end = code.index("\ndef create_assertion(", guard_start)
    guard = code[guard_start:guard_end]
    assert "session.new" in guard
    assert "session.dirty" in guard
    assert "session.deleted" in guard
    assert "lcr.assertion.create" in guard
    assert "lcr.assertion.correct" in guard


def test_standing_permission_cannot_be_replaced_by_explicit_action_approval():
    from types import SimpleNamespace
    import pytest
    from fastapi import HTTPException
    from app.services.cuaf import decide_action

    proposal = SimpleNamespace(
        person_id="person-1", caregiver_id="caregiver-1",
        operation="calendar.read", status="awaiting_approval",
    )
    with pytest.raises(HTTPException) as error:
        decide_action(
            None, proposal=proposal, person_id="person-1",
            caregiver_id="caregiver-1", decision="approved",
            approved_payload_sha256="0" * 64,
        )
    assert error.value.status_code == 403


def test_assertion_write_boundary_is_database_enforced_and_payload_bound():
    from pathlib import Path

    root = Path(__file__).parents[1]
    migration = root / "alembic" / "versions" / "20261212_01_cuaf_assertion_database_guard.py"
    source = migration.read_text(encoding="utf-8")
    assert "CREATE TRIGGER trg_care_assertions_cuaf_authorization" in source
    assert "NEW.cuaf_authorization_id" in source
    assert "approved_payload_sha256" in source
    assert "payload_json->>'asserted_value'" in source
    assert "cuaf_assertion_write_receipts" in source
    assert "Care assertions cannot be physically deleted" in source
    assert "BEFORE TRUNCATE ON care_assertions" in source
    assert "BEFORE TRUNCATE ON cuaf_assertion_write_receipts" in source
    assert "pg_trigger_depth() > 1" in source


def test_assertion_authorization_id_is_persisted_as_provenance():
    from pathlib import Path

    source = (Path(__file__).parents[1] / "app" / "models" / "care_continuity.py").read_text(encoding="utf-8")
    assert 'cuaf_authorization_id = Column(String(36), ForeignKey("cuaf_authorizations.id"' in source
    service = (Path(__file__).parents[1] / "app" / "services" / "care_continuity.py").read_text(encoding="utf-8")
    assert 'assertion.cuaf_authorization_id = str(permit["authorization_id"])' in service


def test_execution_reloads_and_locks_proposal_before_idempotency_receipt_lookup():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.models.cuaf import CuafActionProposal, CuafAuthorization, CuafExecutionRecord
    from app.services.cuaf import execute_approved_action

    payload = {"asserted_value": "eating less"}
    fingerprint = payload_fingerprint(payload)
    locked_proposal = SimpleNamespace(
        id="proposal-1", person_id="person-1", caregiver_id="caregiver-1",
        status="verified", payload=payload, payload_sha256=fingerprint,
        interaction_id="interaction-1",
    )
    locked_authorization = SimpleNamespace(
        id="authorization-1", proposal_id="proposal-1",
        person_id="person-1", caregiver_id="caregiver-1",
        decision="approved", approved_payload_sha256=fingerprint,
        expires_at=None, authorization_source="explicit", reason=None,
    )
    receipt = SimpleNamespace(payload_sha256=fingerprint, status="verified")
    queries = {}
    for model, value in (
        (CuafActionProposal, locked_proposal),
        (CuafAuthorization, locked_authorization),
        (CuafExecutionRecord, receipt),
    ):
        query = MagicMock()
        query.filter.return_value = query
        query.populate_existing.return_value = query
        query.with_for_update.return_value = query
        query.first.return_value = value
        queries[model] = query

    db = MagicMock()
    db.query.side_effect = lambda model: queries[model]
    result = execute_approved_action(
        db,
        proposal=SimpleNamespace(id="proposal-1", person_id="person-1", caregiver_id="caregiver-1"),
        authorization=SimpleNamespace(id="authorization-1"),
        person_id="person-1",
        caregiver_id="caregiver-1",
        idempotency_key="cuaf-execution:proposal-1",
        handler=lambda _: (_ for _ in ()).throw(AssertionError("idempotent replay must not execute")),
    )

    assert result is receipt
    queries[CuafActionProposal].with_for_update.assert_called_once()
    queries[CuafAuthorization].with_for_update.assert_called_once()
    queries[CuafExecutionRecord].with_for_update.assert_called_once()
    db.begin_nested.assert_not_called()


def test_concurrent_stale_decision_cannot_override_locked_proposal_state():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import pytest
    from fastapi import HTTPException
    from app.models.cuaf import CuafActionProposal
    from app.services.cuaf import decide_action

    locked_proposal = SimpleNamespace(
        id="proposal-locked", person_id="person-1", caregiver_id="caregiver-1",
        operation="handoff.send", status="approved",
        payload={"recipient_ids": ["caregiver-2"], "message": "Reviewed handoff"},
        payload_sha256=payload_fingerprint({"recipient_ids": ["caregiver-2"], "message": "Reviewed handoff"}),
        expires_at=None,
        interaction_id="interaction-1",
    )
    query = MagicMock()
    query.filter.return_value = query
    query.populate_existing.return_value = query
    query.with_for_update.return_value = query
    query.first.return_value = locked_proposal
    db = MagicMock()
    db.query.return_value = query

    stale_proposal = SimpleNamespace(
        id="proposal-locked", person_id="person-1", caregiver_id="caregiver-1",
        operation="handoff.send", status="awaiting_approval",
    )
    with pytest.raises(HTTPException) as error:
        decide_action(
            db, proposal=stale_proposal, person_id="person-1",
            caregiver_id="caregiver-1", decision="rejected",
            approved_payload_sha256=locked_proposal.payload_sha256,
        )

    assert error.value.status_code == 409
    query.with_for_update.assert_called_once()
    db.add.assert_not_called()


def test_context_verification_has_its_own_scoped_immutable_persistence_model():
    from pathlib import Path

    root = Path(__file__).parents[1]
    model = (root / "app" / "models" / "cuaf.py").read_text(encoding="utf-8")
    migration = (root / "alembic" / "versions" / "20261212_02_cuaf_context_verification.py").read_text(encoding="utf-8")
    service = (root / "app" / "services" / "cuaf.py").read_text(encoding="utf-8")
    assert "class CuafContextVerification(Base)" in model
    assert "context_verification = Column" not in model
    assert 'UniqueConstraint("interaction_id", "verification_revision"' in model
    assert "cuaf_context_verifications" in migration
    assert "FORCE ROW LEVEL SECURITY" in migration
    assert "BEFORE UPDATE ON cuaf_context_verifications" in migration
    assert "BEFORE TRUNCATE ON cuaf_context_verifications" in migration
    assert "current.context_verification = verification" not in service
    assert "db.add(CuafContextVerification(" in service


def test_governance_authorizations_and_execution_receipts_require_shared_cuaf_service():
    import pytest
    from sqlalchemy.orm import Session

    from app.models.cuaf import (
        CuafActionProposal, CuafAuthorization, CuafContextVerification,
        CuafExecutionRecord,
    )

    session = Session()
    try:
        session.add_all([
            CuafActionProposal(),
            CuafAuthorization(),
            CuafContextVerification(),
            CuafExecutionRecord(),
        ])
        with pytest.raises(ValueError, match="must be created through the shared CUAF service"):
            session.flush()
    finally:
        session.close()


def test_standing_permission_updates_require_shared_service_permit():
    from unittest.mock import MagicMock

    import pytest
    from app.models.cuaf import (
        CuafPermissionGrant, _cuaf_governed_rows_require_service_permits,
        permit_cuaf_governed_update,
    )

    grant = CuafPermissionGrant(id="permission-1")
    session = MagicMock()
    session.info = {}
    session.new = []
    session.dirty = [grant]
    session.is_modified.return_value = True

    with pytest.raises(ValueError, match="must be renewed or revoked through the shared CUAF service"):
        _cuaf_governed_rows_require_service_permits(session, None, None)

    permit_cuaf_governed_update(session, grant)
    _cuaf_governed_rows_require_service_permits(session, None, None)
    assert id(grant) not in session.info["cuaf_governed_update_permits"]


def test_permission_renewal_revokes_old_grant_and_creates_new_immutable_grant():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.services.cuaf import renew_standing_permission

    old_expiry = datetime.now(timezone.utc) + timedelta(days=10)
    grant = SimpleNamespace(
        id="permission-old", person_id="person-1", caregiver_id="caregiver-1",
        integration="google_calendar", capability="calendar.read",
        resource_scope={"calendar_id": "calendar-1"},
        expires_at=old_expiry, revoked_at=None, revocation_reason=None,
    )
    db = MagicMock()
    db.info = {}

    new_expiry = datetime.now(timezone.utc) + timedelta(days=90)
    renewed = renew_standing_permission(
        db, grant=grant, person_id="person-1", caregiver_id="caregiver-1",
        expires_at=new_expiry,
    )

    assert renewed is not grant
    assert grant.revoked_at is not None
    assert grant.revocation_reason == "permission_regranted"
    assert grant.expires_at == old_expiry
    assert renewed.resource_scope == {"calendar_id": "calendar-1"}
    assert renewed.expires_at == new_expiry


def test_governance_ledgers_reject_direct_deletes_and_truncates():
    from pathlib import Path

    migration = (
        Path(__file__).parents[1] / "alembic" / "versions" /
        "20261210_01_cuaf_foundation.py"
    ).read_text(encoding="utf-8")
    for table in (
        "cuaf_interactions", "cuaf_interpretations", "cuaf_clarifications",
        "cuaf_action_proposals", "cuaf_authorizations", "cuaf_permission_grants",
        "cuaf_execution_records", "cuaf_audit_events",
    ):
        assert f"BEFORE DELETE ON {table}" in migration
        assert f"BEFORE TRUNCATE ON {table}" in migration
    assert "pg_trigger_depth() > 1" in migration


def test_postgres_assertion_trigger_rejects_epistemic_self_certification_and_actor_spoofing():
    from pathlib import Path

    migration = (
        Path(__file__).parents[1] / "alembic" / "versions" /
        "20261212_01_cuaf_assertion_database_guard.py"
    ).read_text(encoding="utf-8")
    assert "NEW.epistemic_state IN ('verified', 'conflicting', 'missing')" in migration
    assert "NEW.is_baseline IS TRUE" in migration
    assert "payload_json->>'is_baseline' IS DISTINCT FROM 'true'" in migration
    assert "NEW.epistemic_state = 'inferred' AND NEW.source_proposal_id IS NULL" in migration
    assert "NEW.epistemic_state = 'observed'" in migration
    assert "NEW.created_by_caregiver_id <> authorization_row.caregiver_id" in migration
    assert "NEW.updated_by_caregiver_id <> authorization_row.caregiver_id" in migration
    assert "NEW.created_by_caregiver_id <> authorization_row.caregiver_id" in migration
    assert "NEW.updated_by_caregiver_id <> authorization_row.caregiver_id" in migration
    assert "payload_json ? 'epistemic_state'" in migration
    assert "payload_json ? 'assertion_status'" in migration
    assert "payload_json ? 'event_time_text'" in migration
    assert "payload_json->>'source_event_id' IS DISTINCT FROM NEW.source_event_id" in migration
    assert "payload_json->>'source_message_id' IS DISTINCT FROM NEW.source_message_id" in migration
    assert "COALESCE(payload_json->>'source_proposal_id', payload_json->>'proposal_id')" in migration
    assert "COALESCE(payload_json->>'source_conversation_id', '')" not in migration
    assert "COALESCE(payload_json->'evidence_ids'" in migration
    companion = (Path(__file__).parents[1] / "app" / "api" / "companion_review.py").read_text(encoding="utf-8")
    assert '"source_conversation_id": str(session.id)' in companion
    assert '"source_proposal_id": companion_proposal_id' in companion
    assert 'id=companion_proposal_id' in companion
    assert 'uuid.uuid5(uuid.NAMESPACE_URL, f"solenos:companion-care-correction:' in companion




def test_person_voice_inference_is_explicitly_approved_and_remains_review_required():
    from pathlib import Path
    root = Path(__file__).parents[1]
    route = (root / "app" / "api" / "person_voice.py").read_text(encoding="utf-8")
    migration = (root / "alembic" / "versions" / "20261212_01_cuaf_assertion_database_guard.py").read_text(encoding="utf-8")
    assert '"epistemic_state": (' in route
    assert '"assertion_status": "review_required" if payload.source_kind == "ai_interpretation" else "reported"' in route
    assert "payload_json->>'source_kind' = 'ai_interpretation'" in migration
    assert "NEW.assertion_status = 'review_required'" in migration
    assert "payload_json ? 'expected_assertion_status'" in migration
    learning = (root / "app" / "services" / "learning.py").read_text(encoding="utf-8")
    assert '"expected_assertion_status": str(original.assertion_status)' in learning
def test_caregiver_correction_approval_binds_both_assertion_rows():
    from pathlib import Path

    source = (Path(__file__).parents[1] / "app" / "services" / "learning.py").read_text(encoding="utf-8")
    payload_start = source.index("cuaf_correction_payload = {")
    payload_end = source.index("\n            }", payload_start)
    payload = source[payload_start:payload_end]
    for key in (
        '"previous_assertion_id"', '"expected_asserted_value"', '"asserted_value"',
        '"subject_id"', '"subject_type"', '"field"', '"assertion_kind"',
    ):
        assert key in payload



def test_user_initiated_operation_flushes_staged_authorization_before_lookup(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import app.services.cuaf as cuaf
    from app.models.cuaf import CuafActionProposal, CuafAuthorization, CuafExecutionRecord

    proposal = SimpleNamespace(
        id="proposal-user-initiated",
        status="approved",
        payload_sha256=payload_fingerprint({"capture_id": "synthetic-capture-1"}),
    )
    authorization = SimpleNamespace(
        id="authorization-user-initiated",
        decision="approved",
        authorization_source="user_initiated",
    )
    execution = SimpleNamespace(status="verified")

    existing_query = MagicMock()
    existing_query.with_for_update.return_value = existing_query
    existing_query.first.return_value = None
    authorization_query = MagicMock()
    authorization_query.filter.return_value = authorization_query
    authorization_query.order_by.return_value = authorization_query
    authorization_query.first.return_value = authorization
    execution_query = MagicMock()
    execution_query.filter.return_value = execution_query
    execution_query.order_by.return_value = execution_query
    execution_query.first.return_value = None

    db = MagicMock()
    db.info = {}

    def query(model):
        if model is CuafActionProposal:
            return existing_query
        if model is CuafAuthorization:
            assert db.flush.call_count >= 3
            return authorization_query
        if model is CuafExecutionRecord:
            return execution_query
        raise AssertionError(f"Unexpected CUAF query model: {model}")

    db.query.side_effect = query
    monkeypatch.setattr(cuaf, "create_action_proposal", lambda *_args, **_kwargs: proposal)
    monkeypatch.setattr(cuaf, "execute_approved_action", lambda *_args, **_kwargs: execution)
    monkeypatch.setattr(cuaf, "_discard_unused_assertion_permit", lambda *_args: None)
    monkeypatch.setattr(cuaf, "audit", lambda *_args, **_kwargs: None)

    result = cuaf.record_caregiver_authored_operation(
        db,
        person_id="person-1",
        caregiver_id="caregiver-1",
        channel="daily_care",
        intent="record_care_update",
        operation="daily.capture",
        source_text="Caregiver recorded a synthetic daily care update.",
        payload={"capture_id": "synthetic-capture-1"},
        idempotency_key="daily-capture-user-initiated-1",
        result={"capture_id": "synthetic-capture-1"},
    )

    assert result["authorization"] is authorization
    assert result["execution"] is execution
    authorization_query.filter.assert_called_once()
