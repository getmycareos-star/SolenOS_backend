"""Keep legacy endpoint tests focused on route logic; security has dedicated tests.

The scoped-session middleware is exercised end-to-end in test_anonymous_sessions.py.
Older route tests predate bearer sessions and intentionally run without that middleware
so they continue to test service/schema behavior rather than fail at the auth boundary.
"""
import pytest
from sqlalchemy import (
    Column, DateTime, ForeignKey, Integer, JSON, String, Table, Text, UniqueConstraint, func,
)

from app.core.database import Base
from app.main import app


# The production migration creates this legacy-compatible revision projection.
# SQLite create_all() tests must declare it centrally rather than depending on
# test_caregiver_context_routes.py being imported first.
if "care_assertion_revisions" not in Base.metadata.tables:
    Table(
        "care_assertion_revisions",
        Base.metadata,
        Column("id", String(36), primary_key=True),
        Column("person_id", String(36), ForeignKey("persons.id"), nullable=False),
        Column("assertion_id", String(36), ForeignKey("care_assertions.id"), nullable=False),
        Column("revision_number", Integer, nullable=False),
        Column("previous_payload", JSON),
        Column("current_payload", JSON),
        Column("revision_reason", Text),
        Column("provenance_id", String(36)),
        Column("changed_by_caregiver_id", String(36), ForeignKey("caregivers.id")),
        Column("changed_at", DateTime(timezone=True)),
        UniqueConstraint("assertion_id", "revision_number"),
    )


# SQLite create_all() fixtures need the same core LCR tables as the production
# migration chain. These definitions are test-only schema mirrors.
if "living_care_records" not in Base.metadata.tables:
    Table(
        "living_care_records", Base.metadata,
        Column("id", String(36), primary_key=True),
        Column("person_id", String(36), ForeignKey("persons.id"), nullable=False, unique=True),
        Column("record_status", String(32), nullable=False, server_default="active"),
        Column("schema_version", String(40), nullable=False, server_default="lcr.v1"),
        Column("created_at", DateTime(timezone=True)),
        Column("updated_at", DateTime(timezone=True)),
        Column("created_by_caregiver_id", String(36), ForeignKey("caregivers.id")),
    )

if "care_record_versions" not in Base.metadata.tables:
    Table(
        "care_record_versions", Base.metadata,
        Column("id", String(36), primary_key=True),
        Column("care_record_id", String(36), ForeignKey("living_care_records.id"), nullable=False),
        Column("version_number", Integer, nullable=False),
        Column("change_set_id", String(36)),
        Column("record_digest", String(128)),
        Column("snapshot_payload", JSON, nullable=False),
        Column("created_at", DateTime(timezone=True)),
        Column("created_by_caregiver_id", String(36), ForeignKey("caregivers.id")),
        Column("reason", Text),
        UniqueConstraint("care_record_id", "version_number"),
    )

if "care_record_snapshots" not in Base.metadata.tables:
    Table(
        "care_record_snapshots", Base.metadata,
        Column("id", String(36), primary_key=True),
        Column("care_record_id", String(36), ForeignKey("living_care_records.id"), nullable=False),
        Column("version_id", String(36), ForeignKey("care_record_versions.id")),
        Column("as_of", DateTime(timezone=True), nullable=False),
        Column("snapshot_payload", JSON, nullable=False),
        Column("record_digest", String(128)),
        Column("created_at", DateTime(timezone=True)),
        Column("created_by_caregiver_id", String(36), ForeignKey("caregivers.id")),
    )

if "record_provenance" not in Base.metadata.tables:
    Table(
        "record_provenance", Base.metadata,
        Column("id", String(36), primary_key=True),
        Column("person_id", String(36), ForeignKey("persons.id"), nullable=False),
        Column("care_record_id", String(36), ForeignKey("living_care_records.id")),
        Column("source_type", String(80), nullable=False),
        Column("source_id", String(36)),
        Column("author_caregiver_id", String(36), ForeignKey("caregivers.id")),
        Column("author_label", String(240)),
        Column("method", String(80), nullable=False, server_default="manual"),
        Column("recorded_at", DateTime(timezone=True)),
        Column("occurred_at", DateTime(timezone=True)),
        Column("effective_from", DateTime(timezone=True)),
        Column("effective_to", DateTime(timezone=True)),
        Column("reason", Text),
        Column("metadata", JSON),
        Column("created_at", DateTime(timezone=True)),
    )

if "record_provenance_links" not in Base.metadata.tables:
    Table(
        "record_provenance_links", Base.metadata,
        Column("id", String(36), primary_key=True),
        Column("person_id", String(36), ForeignKey("persons.id"), nullable=False),
        Column("provenance_id", String(36), ForeignKey("record_provenance.id"), nullable=False),
        Column("target_type", String(100), nullable=False),
        Column("target_id", String(36), nullable=False),
        Column("relationship", String(40), nullable=False, server_default="originates"),
        Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    )

if "care_record_status_history" not in Base.metadata.tables:
    Table(
        "care_record_status_history", Base.metadata,
        Column("id", String(36), primary_key=True),
        Column("person_id", String(36), ForeignKey("persons.id"), nullable=False),
        Column("care_record_id", String(36), ForeignKey("living_care_records.id"), nullable=False),
        Column("previous_status", String(32)),
        Column("new_status", String(32), nullable=False),
        Column("reason", Text),
        Column("changed_by_caregiver_id", String(36), ForeignKey("caregivers.id")),
        Column("provenance_id", String(36), ForeignKey("record_provenance.id")),
        Column("changed_at", DateTime(timezone=True)),
    )

if "care_decisions" not in Base.metadata.tables:
    Table(
        "care_decisions", Base.metadata,
        Column("id", String(36), primary_key=True),
        Column("person_id", String(36), ForeignKey("persons.id"), nullable=False),
        Column("title", String(240), nullable=False),
        Column("decision_text", Text, nullable=False),
        Column("decision_status", String(40), nullable=False, server_default="proposed"),
        Column("decided_at", DateTime(timezone=True)),
        Column("context", JSON),
        Column("evidence_ids", JSON),
        Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
        Column("created_by_caregiver_id", String(36), ForeignKey("caregivers.id")),
    )

if "care_facts" not in Base.metadata.tables:
    Table(
        "care_facts", Base.metadata,
        Column("id", String(36), primary_key=True),
        Column("person_id", String(36), ForeignKey("persons.id"), nullable=False),
        Column("subject_type", String(80), nullable=False),
        Column("subject_id", String(36)),
        Column("fact_type", String(100), nullable=False),
        Column("fact_value", Text, nullable=False),
        Column("epistemic_status", String(32), nullable=False, server_default="reported"),
        Column("effective_at", DateTime(timezone=True)),
        Column("recorded_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
        Column("superseded_by_fact_id", String(36), ForeignKey("care_facts.id")),
        Column("created_by_caregiver_id", String(36), ForeignKey("caregivers.id")),
        Column("review_notes", Text),
        Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
        Column("updated_at", DateTime(timezone=True)),
    )

if "care_record_change_sets" not in Base.metadata.tables:
    Table(
        "care_record_change_sets", Base.metadata,
        Column("id", String(36), primary_key=True),
        Column("person_id", String(36), ForeignKey("persons.id"), nullable=False),
        Column("care_record_id", String(36)),
        Column("operation", String(60), nullable=False),
        Column("status", String(32), nullable=False, server_default="committed"),
        Column("reason", Text),
        Column("author_caregiver_id", String(36), ForeignKey("caregivers.id")),
        Column("provenance_id", String(36)),
        Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    )

if "care_record_change_items" not in Base.metadata.tables:
    Table(
        "care_record_change_items", Base.metadata,
        Column("id", String(36), primary_key=True),
        Column("person_id", String(36), ForeignKey("persons.id"), nullable=False),
        Column("change_set_id", String(36), ForeignKey("care_record_change_sets.id"), nullable=False),
        Column("target_type", String(100), nullable=False),
        Column("target_id", String(36), nullable=False),
        Column("operation", String(32), nullable=False),
        Column("before_value", JSON),
        Column("after_value", JSON),
        Column("provenance_id", String(36)),
        Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    )


@pytest.fixture(autouse=True)
def legacy_route_tests_without_session_middleware(request):
    if request.node.get_closest_marker("session_security"):
        yield
        return

    original_middleware = list(app.user_middleware)
    filtered = []
    for middleware in original_middleware:
        dispatch = middleware.kwargs.get("dispatch") if hasattr(middleware, "kwargs") else None
        if getattr(dispatch, "__name__", "") == "enforce_scoped_anonymous_session":
            continue
        filtered.append(middleware)

    app.user_middleware = filtered
    app.middleware_stack = None
    try:
        yield
    finally:
        app.user_middleware = original_middleware
        app.middleware_stack = None


@pytest.fixture
def create_cuaf_authorized_assertion():
    """Seed real PostgreSQL assertions through the same CUAF write path as the app."""
    import uuid

    from app.schemas.care_continuity import CareAssertionCreate
    from app.services.caregiver_permissions import require_caregiver_permission
    from app.services.care_continuity import create_assertion
    from app.services.cuaf import record_caregiver_authored_operation

    def create(
        db,
        *,
        person_id,
        caregiver_id,
        field,
        assertion_id=None,
        asserted_value,
        source_label,
        source_text=None,
        subject_type="person",
        subject_id=None,
        assertion_kind="current_state",
        source_context=None,
        evidence_ids=None,
        source_event_id=None,
        source_message_id=None,
        source_conversation_id=None,
        source_proposal_id=None,
        event_time_text=None,
        observed_at=None,
        review_after_days=None,
        epistemic_state="reported",
        assertion_status="reported",
        recorded_at=None,
        is_baseline=False,
        prevalidated_scope=False,
    ):
        person_id = str(person_id)
        caregiver_id = str(caregiver_id)
        subject_id = str(subject_id or person_id)
        evidence_ids = list(evidence_ids or [])
        source_text = source_text if source_text is not None else str(asserted_value)

        bound_person = db.info.get("scal_person_id")
        bound_caregiver = db.info.get("scal_caregiver_id")
        if bound_person is None and bound_caregiver is None:
            if prevalidated_scope:
                # Retrieval-only fixtures may not create a membership table.
                # Bind their synthetic tenant explicitly, but still obtain a
                # real CUAF proposal, approval, and one-use database write receipt.
                from sqlalchemy import text
                db.info["scal_person_id"] = person_id
                db.info["scal_caregiver_id"] = caregiver_id
                db.execute(
                    text(
                        "SELECT set_config('app.current_person_id', :person_id, true), "
                        "set_config('app.current_caregiver_id', :caregiver_id, true)"
                    ),
                    {"person_id": person_id, "caregiver_id": caregiver_id},
                )
            else:
                require_caregiver_permission(
                    db, person_id, caregiver_id, "correct_records",
                )
        elif (
            str(bound_person) != person_id
            or str(bound_caregiver) != caregiver_id
        ):
            if not prevalidated_scope or db.info.get("scal_request_bound"):
                raise AssertionError("A request-bound test session cannot switch caregiver scopes")
            from sqlalchemy import text
            db.info["scal_person_id"] = person_id
            db.info["scal_caregiver_id"] = caregiver_id
            db.execute(
                text(
                    "SELECT set_config('app.current_person_id', :person_id, true), "
                    "set_config('app.current_caregiver_id', :caregiver_id, true)"
                ),
                {"person_id": person_id, "caregiver_id": caregiver_id},
            )
        db.info["cuaf_enforcement_enabled"] = True

        assertion_payload = CareAssertionCreate(
            person_id=person_id,
            subject_type=subject_type,
            subject_id=subject_id,
            field=field,
            assertion_kind=assertion_kind,
            epistemic_state=epistemic_state,
            asserted_value=asserted_value,
            source_event_id=source_event_id,
            source_label=source_label,
            source_text=source_text,
            evidence_ids=evidence_ids,
            observed_at=observed_at,
            review_after_days=review_after_days,
            created_by_caregiver_id=caregiver_id,
            updated_by_caregiver_id=caregiver_id,
            source_conversation_id=source_conversation_id,
            source_message_id=source_message_id,
            source_proposal_id=source_proposal_id,
            event_time_text=event_time_text,
        )
        approved_payload = {
            "subject_id": subject_id,
            "subject_type": subject_type,
            "field": field,
            "assertion_kind": assertion_kind,
            "asserted_value": asserted_value,
            "source_event_id": source_event_id,
            "source_message_id": source_message_id,
            "source_conversation_id": source_conversation_id,
            "source_proposal_id": source_proposal_id,
            "evidence_ids": evidence_ids,
            "epistemic_state": epistemic_state,
            "assertion_status": assertion_status,
            "event_time_text": event_time_text,
            "source_kind": "caregiver_report",
            "is_baseline": bool(is_baseline),
        }
        action_key = "test-fixture-assertion:" + uuid.uuid4().hex
        action_args = {
            "person_id": person_id,
            "caregiver_id": caregiver_id,
            "channel": "integration_test",
            "intent": "seed_cuaf_governed_assertion",
            "operation": "lcr.assertion.create",
            "source_text": "Synthetic integration fixture approved by the caregiver.",
            "payload": approved_payload,
            "idempotency_key": action_key,
            "context_status": "retrieved_partial",
            "execute_now": False,
        }
        record_caregiver_authored_operation(db, **action_args)
        assertion = create_assertion(
            db,
            assertion_payload,
            commit=False,
            source_context=source_context,
            assertion_status=assertion_status,
        )
        if assertion_id is not None:
            assertion.id = str(assertion_id)
        if is_baseline:
            assertion.is_baseline = True
        if recorded_at is not None:
            assertion.recorded_at = recorded_at
        db.flush()
        record_caregiver_authored_operation(
            db,
            **{
                **action_args,
                "execute_now": True,
                "result": {"assertion_id": str(assertion.id)},
            },
        )
        return assertion

    return create


@pytest.fixture
def withdraw_cuaf_authorized_assertion():
    """Withdraw an assertion through a real CUAF proposal, approval and receipt."""
    import uuid

    from sqlalchemy import text

    from app.services.caregiver_permissions import require_caregiver_permission
    from app.services.cuaf import record_caregiver_authored_operation

    def withdraw(db, assertion, *, person_id, caregiver_id, prevalidated_scope=False):
        person_id = str(person_id)
        caregiver_id = str(caregiver_id)
        bound_person = db.info.get("scal_person_id")
        bound_caregiver = db.info.get("scal_caregiver_id")
        if bound_person is None and bound_caregiver is None:
            if prevalidated_scope:
                db.info["scal_person_id"] = person_id
                db.info["scal_caregiver_id"] = caregiver_id
                db.execute(
                    text(
                        "SELECT set_config('app.current_person_id', :person_id, true), "
                        "set_config('app.current_caregiver_id', :caregiver_id, true)"
                    ),
                    {"person_id": person_id, "caregiver_id": caregiver_id},
                )
            else:
                require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
        elif (str(bound_person), str(bound_caregiver)) != (person_id, caregiver_id):
            if not prevalidated_scope or db.info.get("scal_request_bound"):
                raise AssertionError("A request-bound test session cannot switch caregiver scopes")
            db.info["scal_person_id"] = person_id
            db.info["scal_caregiver_id"] = caregiver_id
            db.execute(
                text(
                    "SELECT set_config('app.current_person_id', :person_id, true), "
                    "set_config('app.current_caregiver_id', :caregiver_id, true)"
                ),
                {"person_id": person_id, "caregiver_id": caregiver_id},
            )
        db.info["cuaf_enforcement_enabled"] = True
        action_key = "test-fixture-assertion-withdrawal:" + uuid.uuid4().hex
        action_args = {
            "person_id": person_id,
            "caregiver_id": caregiver_id,
            "channel": "integration_test",
            "intent": "withdraw_test_assertion",
            "operation": "lcr.assertion.withdraw",
            "source_text": "Synthetic integration fixture caregiver withdrawal.",
            "payload": {
                "assertion_id": str(assertion.id),
                "expected_asserted_value": str(assertion.asserted_value),
            },
            "idempotency_key": action_key,
            "context_status": "retrieved_partial",
            "execute_now": False,
        }
        record_caregiver_authored_operation(db, **action_args)
        assertion.assertion_status = "withdrawn"
        assertion.updated_by_caregiver_id = caregiver_id
        db.flush()
        record_caregiver_authored_operation(
            db,
            **{
                **action_args,
                "execute_now": True,
                "result": {"assertion_id": str(assertion.id)},
            },
        )
        return assertion

    return withdraw


@pytest.fixture
def correct_cuaf_authorized_assertion():
    """Correct a persisted assertion using the two-write CUAF correction grant."""
    import uuid

    from sqlalchemy import text

    from app.schemas.care_continuity import CareAssertionCreate
    from app.services.caregiver_permissions import require_caregiver_permission
    from app.services.care_continuity import create_assertion
    from app.services.cuaf import record_caregiver_authored_operation

    def correct(
        db,
        previous_assertion,
        *,
        person_id,
        caregiver_id,
        field,
        asserted_value,
        source_label,
        source_text,
        subject_type=None,
        subject_id=None,
        assertion_kind=None,
        source_context=None,
        evidence_ids=None,
        source_event_id=None,
        source_message_id=None,
        source_conversation_id=None,
        source_proposal_id=None,
        event_time_text=None,
        observed_at=None,
        review_after_days=None,
        epistemic_state="reported",
        assertion_status="accepted",
        recorded_at=None,
        prevalidated_scope=False,
    ):
        person_id = str(person_id)
        caregiver_id = str(caregiver_id)
        bound_person = db.info.get("scal_person_id")
        bound_caregiver = db.info.get("scal_caregiver_id")
        if bound_person is None and bound_caregiver is None:
            if prevalidated_scope:
                db.info["scal_person_id"] = person_id
                db.info["scal_caregiver_id"] = caregiver_id
                db.execute(
                    text(
                        "SELECT set_config('app.current_person_id', :person_id, true), "
                        "set_config('app.current_caregiver_id', :caregiver_id, true)"
                    ),
                    {"person_id": person_id, "caregiver_id": caregiver_id},
                )
            else:
                require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
        elif (str(bound_person), str(bound_caregiver)) != (person_id, caregiver_id):
            if not prevalidated_scope or db.info.get("scal_request_bound"):
                raise AssertionError("A request-bound test session cannot switch caregiver scopes")
            db.info["scal_person_id"] = person_id
            db.info["scal_caregiver_id"] = caregiver_id
            db.execute(
                text(
                    "SELECT set_config('app.current_person_id', :person_id, true), "
                    "set_config('app.current_caregiver_id', :caregiver_id, true)"
                ),
                {"person_id": person_id, "caregiver_id": caregiver_id},
            )
        db.info["cuaf_enforcement_enabled"] = True

        subject_type = str(subject_type or previous_assertion.subject_type)
        subject_id = str(subject_id or previous_assertion.subject_id)
        assertion_kind = str(assertion_kind or previous_assertion.assertion_kind)
        evidence_ids = list(evidence_ids or [])
        replacement_id = str(uuid.uuid4())
        approved_payload = {
            "previous_assertion_id": str(previous_assertion.id),
            "expected_asserted_value": str(previous_assertion.asserted_value),
            "expected_assertion_status": str(previous_assertion.assertion_status),
            "subject_type": subject_type,
            "subject_id": subject_id,
            "field": field,
            "assertion_kind": assertion_kind,
            "asserted_value": asserted_value,
            "source_event_id": source_event_id,
            "source_message_id": source_message_id,
            "source_conversation_id": source_conversation_id,
            "source_proposal_id": source_proposal_id,
            "evidence_ids": evidence_ids,
            "epistemic_state": epistemic_state,
            "assertion_status": assertion_status,
            "event_time_text": event_time_text,
            "source_kind": "caregiver_report",
            "is_baseline": False,
        }
        action_args = {
            "person_id": person_id,
            "caregiver_id": caregiver_id,
            "channel": "integration_test",
            "intent": "correct_test_assertion",
            "operation": "lcr.assertion.correct",
            "source_text": "Synthetic integration fixture caregiver correction.",
            "payload": approved_payload,
            "idempotency_key": "test-fixture-assertion-correction:" + uuid.uuid4().hex,
            "context_status": "retrieved_partial",
            "execute_now": False,
        }
        record_caregiver_authored_operation(db, **action_args)
        previous_assertion.assertion_status = "superseded"
        previous_assertion.updated_by_caregiver_id = caregiver_id
        db.flush()

        replacement_payload = CareAssertionCreate(
            person_id=person_id,
            subject_type=subject_type,
            subject_id=subject_id,
            field=field,
            assertion_kind=assertion_kind,
            epistemic_state=epistemic_state,
            asserted_value=asserted_value,
            source_event_id=source_event_id,
            source_label=source_label,
            source_text=source_text,
            evidence_ids=evidence_ids,
            observed_at=observed_at,
            review_after_days=review_after_days,
            created_by_caregiver_id=caregiver_id,
            updated_by_caregiver_id=caregiver_id,
            source_conversation_id=source_conversation_id,
            source_message_id=source_message_id,
            source_proposal_id=source_proposal_id,
            event_time_text=event_time_text,
        )
        replacement = create_assertion(
            db,
            replacement_payload,
            commit=False,
            source_context=source_context,
            assertion_status=assertion_status,
        )
        replacement.id = replacement_id
        if recorded_at is not None:
            replacement.recorded_at = recorded_at
        db.flush()
        record_caregiver_authored_operation(
            db,
            **{
                **action_args,
                "execute_now": True,
                "result": {
                    "previous_assertion_id": str(previous_assertion.id),
                    "assertion_id": replacement_id,
                },
            },
        )
        return replacement

    return correct
