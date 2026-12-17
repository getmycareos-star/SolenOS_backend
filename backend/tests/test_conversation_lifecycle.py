from __future__ import annotations

import asyncio

import pytest

from app.services.conversation_lifecycle import commit_validated_conversation_turn


class FakeRequest:
    def __init__(self, disconnected: bool = False):
        self.disconnected = disconnected

    async def is_disconnected(self):
        return self.disconnected


class FakeDatabase:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0
        self.refreshed = []

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def refresh(self, row):
        self.refreshed.append(row)


def test_lifecycle_service_commits_and_refreshes_the_validated_turn_pair():
    db = FakeDatabase()
    user_message = object()
    assistant_message = object()

    asyncio.run(commit_validated_conversation_turn(
        db,
        FakeRequest(),
        user_message=user_message,
        assistant_message=assistant_message,
    ))

    assert db.commits == 1
    assert db.rollbacks == 0
    assert db.refreshed == [user_message, assistant_message]


def test_lifecycle_service_rolls_back_if_the_caregiver_disconnects_before_commit():
    db = FakeDatabase()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(commit_validated_conversation_turn(
            db,
            FakeRequest(disconnected=True),
            user_message=object(),
            assistant_message=object(),
        ))

    assert db.commits == 0
    assert db.rollbacks == 1
    assert db.refreshed == []



def test_idempotency_lease_key_is_stable_and_person_caregiver_scoped():
    from app.services.conversation_lifecycle import companion_idempotency_lock_key

    first = companion_idempotency_lock_key("person-a", "caregiver-a", "turn-1")
    assert first == companion_idempotency_lock_key("person-a", "caregiver-a", "turn-1")
    assert first != companion_idempotency_lock_key("person-b", "caregiver-a", "turn-1")
    assert first != companion_idempotency_lock_key("person-a", "caregiver-b", "turn-1")
    assert len(first) == len("idempotency:") + 64


def test_lease_acquisition_and_release_are_owned_by_the_lifecycle_service():
    from types import SimpleNamespace

    from app.services.conversation_lifecycle import (
        acquire_companion_turn_lease,
        release_companion_turn_leases,
    )

    class Result:
        def first(self):
            return ("lease-key",)

    class PostgresDatabase(FakeDatabase):
        def __init__(self):
            super().__init__()
            self.executed = []

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def execute(self, statement, params=None):
            self.executed.append((str(statement), params))
            return Result()

    db = PostgresDatabase()
    request = SimpleNamespace(state=SimpleNamespace())
    asyncio.run(acquire_companion_turn_lease(db, request, "lease-key", wait_timeout_seconds=1.0))
    assert db.commits == 1
    assert request.state.companion_turn_leases == ["lease-key"]
    assert request.state.companion_turn_lease_owner

    release_companion_turn_leases(db, request)
    assert db.commits == 2
    assert request.state.companion_turn_leases == []
    assert any("DELETE FROM companion_turn_leases" in statement for statement, _ in db.executed)


def test_lease_acquisition_fails_closed_without_postgresql():
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.services.conversation_lifecycle import acquire_companion_turn_lease

    class NonPostgresDatabase(FakeDatabase):
        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    with pytest.raises(HTTPException) as error:
        asyncio.run(acquire_companion_turn_lease(
            NonPostgresDatabase(),
            SimpleNamespace(state=SimpleNamespace()),
            "lease-key",
            wait_timeout_seconds=1.0,
        ))
    assert error.value.status_code == 503



def test_lease_fence_rejects_a_late_turn_whose_lease_was_lost():
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.services.conversation_lifecycle import ensure_companion_turn_leases_owned

    class Query:
        def filter(self, *args, **kwargs):
            return self

        def with_for_update(self):
            return self

        def first(self):
            return None

    class Database(FakeDatabase):
        def query(self, *args, **kwargs):
            return Query()

    db = Database()
    request = SimpleNamespace(state=SimpleNamespace(
        companion_turn_leases=["lease-key"],
        companion_turn_lease_owner="owner-token",
    ))
    with pytest.raises(HTTPException) as error:
        ensure_companion_turn_leases_owned(db, request)
    assert error.value.status_code == 409
    assert db.rollbacks == 1


def test_lease_fence_allows_a_turn_that_still_owns_its_lease():
    from types import SimpleNamespace

    from app.services.conversation_lifecycle import ensure_companion_turn_leases_owned

    class Query:
        def filter(self, *args, **kwargs):
            return self

        def with_for_update(self):
            return self

        def first(self):
            return ("lease-key",)

    class Database(FakeDatabase):
        def query(self, *args, **kwargs):
            return Query()

    db = Database()
    request = SimpleNamespace(state=SimpleNamespace(
        companion_turn_leases=["lease-key"],
        companion_turn_lease_owner="owner-token",
    ))
    ensure_companion_turn_leases_owned(db, request)
    assert db.rollbacks == 0



def test_session_revalidation_binds_the_live_bearer_to_the_authenticated_caregiver():
    from types import SimpleNamespace

    from app.services.conversation_lifecycle import resolve_anonymous_session_id

    session = SimpleNamespace(id="session-1")

    class Query:
        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return session

    class Database:
        def query(self, *args, **kwargs):
            return Query()

    request = SimpleNamespace(
        headers={"authorization": "Bearer caregiver-session-token"},
        state=SimpleNamespace(anonymous_session_id="session-1"),
    )
    assert resolve_anonymous_session_id(
        request, Database(), "person-1", "caregiver-1"
    ) == "session-1"
    assert request.state.anonymous_session_id == "session-1"


def test_session_revalidation_rejects_a_changed_bearer_identity():
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.services.conversation_lifecycle import resolve_anonymous_session_id

    session = SimpleNamespace(id="session-2")

    class Query:
        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return session

    class Database:
        def query(self, *args, **kwargs):
            return Query()

    request = SimpleNamespace(
        headers={"authorization": "Bearer caregiver-session-token"},
        state=SimpleNamespace(anonymous_session_id="session-1"),
    )
    with pytest.raises(HTTPException) as error:
        resolve_anonymous_session_id(request, Database(), "person-1", "caregiver-1")
    assert error.value.status_code == 401



def test_text_and_voice_share_one_conversation_path_with_voice_only_transcript_caution():
    from app.services.conversation_lifecycle import build_input_channel_note

    assert build_input_channel_note("text") == ""
    low_confidence = build_input_channel_note("voice", 0.42)
    high_confidence = build_input_channel_note("voice", 0.98)
    missing_confidence = build_input_channel_note("voice", None)

    assert "may contain mistakes" in low_confidence
    assert "not a guarantee of accuracy" in high_confidence
    assert "not a guarantee of accuracy" in missing_confidence
    for note in (low_confidence, high_confidence, missing_confidence):
        assert "medication names" in note
        assert "one short question" in note



def test_replay_access_revalidation_rechecks_membership_documents_sources_and_bearer(monkeypatch):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.services import conversation_lifecycle

    assistant_row = SimpleNamespace(id="assistant-1")

    class Query:
        def __init__(self, value):
            self.value = value

        def filter(self, *args, **kwargs):
            return self

        def populate_existing(self):
            return self

        def with_for_update(self):
            return self

        def first(self):
            return self.value

    class Database:
        def __init__(self):
            self.values = [object(), assistant_row, object()]
            self.index = 0

        def query(self, *args, **kwargs):
            value = self.values[self.index]
            self.index += 1
            return Query(value)

    checked_permissions = []

    def permission_check(db, person_id, caregiver_id, permission):
        checked_permissions.append(permission)
        if permission == "view_documents":
            raise HTTPException(status_code=403, detail="No document access")

    monkeypatch.setattr(conversation_lifecycle, "require_caregiver_permission", permission_check)
    document_checks = []
    history_checks = []
    replay = {
        "session_id": "session-1",
        "_assistant_message_id": "assistant-1",
        "reply": "The appointment was moved to Tuesday.",
        "source_document_analysis_ids": [],
        "source_record_refs": [],
        "source_evidence_ids": [],
        "evidence_ids": [],
    }

    conversation_lifecycle.revalidate_companion_replay_access(
        Database(),
        person_id="person-1",
        caregiver_id="caregiver-1",
        bearer_session_id="bearer-1",
        response_requires_document_permission=lambda db, **kwargs: document_checks.append(kwargs) or False,
        history_source_restrictions=lambda db, person_id, rows: history_checks.append((person_id, rows)) or set(),
        replay_response=replay,
    )

    assert checked_permissions == ["view_lcr", "view_conversations", "view_documents"]
    assert len(document_checks) == 1
    assert history_checks == [("person-1", [assistant_row])]
    assert "_assistant_message_id" not in replay
    assert replay["reply"] == "The appointment was moved to Tuesday."


def test_replay_access_revalidation_blocks_saved_document_content_without_document_permission(monkeypatch):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.services import conversation_lifecycle

    class Query:
        def filter(self, *args, **kwargs):
            return self

        def populate_existing(self):
            return self

        def with_for_update(self):
            return self

        def first(self):
            return object()

    class Database:
        def query(self, *args, **kwargs):
            return Query()

    def permission_check(db, person_id, caregiver_id, permission):
        if permission == "view_documents":
            raise HTTPException(status_code=403, detail="No document access")

    monkeypatch.setattr(conversation_lifecycle, "require_caregiver_permission", permission_check)
    with pytest.raises(HTTPException) as error:
        conversation_lifecycle.revalidate_companion_replay_access(
            Database(),
            person_id="person-1",
            caregiver_id="caregiver-1",
            bearer_session_id="bearer-1",
            response_requires_document_permission=lambda db, **kwargs: True,
            history_source_restrictions=lambda db, person_id, rows: set(),
            replay_response={
                "session_id": "session-1",
                "source_document_analysis_ids": ["document-1"],
            },
        )
    assert error.value.status_code == 403
