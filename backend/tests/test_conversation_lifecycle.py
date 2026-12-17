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
