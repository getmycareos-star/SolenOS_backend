"""PostgreSQL integration coverage for explicit Open Loop responsibility assignment.

This suite intentionally refuses SQLite: assignment eligibility is a persisted
membership/authorization invariant and must be exercised on PostgreSQL.
"""
import hashlib
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import get_db
from app.main import app
from app.models.anonymous_session import AnonymousSession
from app.models.care import Caregiver
from app.models.caregiver_access import CaregiverAccessGrant


def _postgres_url():
    value = os.environ.get("SOLENOS_BENCHMARK_DATABASE_URL") or os.environ.get("TEST_POSTGRES_URL", "")
    if value.startswith("postgresql+psycopg://"):
        value = value.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    try:
        parsed = make_url(value)
    except Exception:
        pytest.skip("Open Loop assignment integration requires a PostgreSQL test URL")
    if parsed.drivername not in {"postgresql", "postgresql+psycopg2"}:
        pytest.skip("Open Loop assignment integration requires PostgreSQL")
    if parsed.host not in {"localhost", "127.0.0.1", "::1"}:
        pytest.skip("Open Loop assignment integration is restricted to disposable local PostgreSQL")
    return value


def test_open_loop_assignment_is_explicit_and_membership_scoped_postgres():
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override_get_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as client:
            created_session = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": f"Assignment test {uuid.uuid4().hex}"},
            )
            assert created_session.status_code == 201, created_session.text
            session = created_session.json()
            person_id = session["person"]["id"]
            creator_id = session["caregiver"]["id"]
            headers = {"Authorization": f"Bearer {session['access_token']}"}

            # A second caregiver is eligible only because an active,
            # full-record grant exists for this exact person.
            assignee_id = f"assignment-target-{uuid.uuid4().hex}"
            with Session(engine) as db:
                db.add(Caregiver(
                    id=assignee_id,
                    name="Explicitly assigned caregiver",
                    relationship="Family",
                    person_id=person_id,
                ))
                db.add(CaregiverAccessGrant(
                    person_id=person_id,
                    caregiver_id=assignee_id,
                    role="family",
                    access_scope="full_record",
                    status="active",
                    permissions=["view_lcr", "manage_responsibilities"],
                    granted_by_caregiver_id=creator_id,
                ))
                viewer_id = f"assignment-viewer-{uuid.uuid4().hex}"
                db.add(Caregiver(
                    id=viewer_id,
                    name="View-only caregiver",
                    relationship="Family",
                    person_id=person_id,
                ))
                db.add(CaregiverAccessGrant(
                    person_id=person_id,
                    caregiver_id=viewer_id,
                    role="family",
                    access_scope="full_record",
                    status="active",
                    permissions=["view_lcr"],
                    granted_by_caregiver_id=creator_id,
                ))
                second_token = f"assignment-viewer-{uuid.uuid4().hex}"
                db.add(AnonymousSession(
                    person_id=person_id,
                    caregiver_id=viewer_id,
                    token_hash=hashlib.sha256(second_token.encode("utf-8")).hexdigest(),
                    expires_at=datetime.now(timezone.utc) + timedelta(days=1),
                ))
                db.commit()

            payload = {
                "loop_type": "follow_up",
                "title": "Confirm the clinic callback",
                "description": "The callback has not yet been confirmed.",
            }
            unassigned = client.post("/api/v1/open-loops", headers=headers, json=payload)
            assert unassigned.status_code == 201, unassigned.text
            assert unassigned.json()["caregiver_id"] == creator_id
            assert unassigned.json()["assigned_caregiver_id"] is None

            assigned = client.post(
                "/api/v1/open-loops",
                headers=headers,
                json={
                    **payload,
                    "title": "Ask the clinic to resend the appointment letter",
                    "assigned_caregiver_id": assignee_id,
                },
            )
            assert assigned.status_code == 201, assigned.text
            assert assigned.json()["assigned_caregiver_id"] == assignee_id
            board = client.get("/api/v1/open-loops/intelligence/board", headers=headers)
            assert board.status_code == 200, board.text
            assigned_board_item = next(
                item for item in board.json()["items"]
                if item["responsibility"]["id"] == assigned.json()["id"]
            )
            assert assigned_board_item["responsibility"]["owner_name"] == "Explicitly assigned caregiver"
            assert assigned_board_item["responsibility"]["owner_assignment_active"] is True

            # Assignment does not hide the shared care record from another
            # authorised caregiver. Read permission is distinct from mutation
            # permission, so this member can inspect but cannot edit the loop.
            viewer_headers = {"Authorization": f"Bearer {second_token}"}
            shared_list = client.get("/api/v1/open-loops", headers=viewer_headers)
            assert shared_list.status_code == 200, shared_list.text
            visible_ids = {item["id"] for item in shared_list.json()["items"]}
            assert {unassigned.json()["id"], assigned.json()["id"]}.issubset(visible_ids)
            shared_detail = client.get(
                f"/api/v1/open-loops/{assigned.json()['id']}", headers=viewer_headers
            )
            assert shared_detail.status_code == 200, shared_detail.text
            denied_mutation = client.patch(
                f"/api/v1/open-loops/{assigned.json()['id']}",
                headers=viewer_headers,
                json={"description": "A view-only member must not edit this."},
            )
            assert denied_mutation.status_code == 403, denied_mutation.text

            # The creator can explicitly remove an assignment; omission on a
            # later patch does not silently clear it.
            cleared = client.patch(
                f"/api/v1/open-loops/{assigned.json()['id']}",
                headers=headers,
                json={"assigned_caregiver_id": None},
            )
            assert cleared.status_code == 200, cleared.text
            assert cleared.json()["assigned_caregiver_id"] is None
            assignment_history = client.get(
                f"/api/v1/open-loops/{assigned.json()['id']}/history",
                headers=headers,
            )
            assert assignment_history.status_code == 200, assignment_history.text
            history_states = [
                event.get("after_state", {}).get("assigned_caregiver_id")
                for event in assignment_history.json()
                if event.get("event_type") in {"created", "updated"}
            ]
            assert assignee_id in history_states
            assert history_states[-1] is None

            insufficient_permission = client.post(
                "/api/v1/open-loops",
                headers=headers,
                json={
                    **payload,
                    "title": "Reject a view-only caregiver as owner",
                    "assigned_caregiver_id": viewer_id,
                },
            )
            assert insufficient_permission.status_code == 409, insufficient_permission.text

            foreign_assignment = client.post(
                "/api/v1/open-loops",
                headers=headers,
                json={
                    **payload,
                    "title": "Reject a caregiver outside this record",
                    "assigned_caregiver_id": f"not-a-member-{uuid.uuid4().hex}",
                },
            )
            assert foreign_assignment.status_code == 404, foreign_assignment.text
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()
