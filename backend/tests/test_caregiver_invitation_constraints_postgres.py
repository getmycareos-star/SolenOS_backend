"""PostgreSQL invitation lifecycle and uniqueness regression tests."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL")
DATABASE_NAME = urlparse(DATABASE_URL).path.rsplit("/", 1)[-1].lower() if DATABASE_URL else ""
pytestmark = pytest.mark.skipif(
    not DATABASE_URL
    or not any(marker in DATABASE_NAME for marker in ("test", "benchmark", "recovery")),
    reason="requires a disposable migrated PostgreSQL database",
)

from app.main import app
from app.models.caregiver_access import CaregiverInvitation

engine = create_engine(DATABASE_URL, pool_pre_ping=True) if DATABASE_URL else None
Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False) if engine else None


def test_expired_invitation_is_transitioned_before_same_recipient_is_reinvited():
    suffix = uuid.uuid4().hex
    email = f"reinvite-{suffix}@example.test"
    with TestClient(app) as client:
        anonymous = client.post(
            "/api/v1/sessions/anonymous",
            json={"name": f"Invitation recipient {suffix}", "caregiver_name": "Primary caregiver"},
        )
        assert anonymous.status_code == 201, anonymous.text
        person_id = anonymous.json()["person"]["id"]
        caregiver_id = anonymous.json()["caregiver"]["id"]
        headers = {"Authorization": f"Bearer {anonymous.json()['access_token']}"}

        first = client.post(
            "/api/v1/caregiver-access/invitations",
            headers=headers,
            json={"email": email, "expires_in_days": 7},
        )
        assert first.status_code == 201, first.text
        first_id = first.json()["invitation_id"]

        with Session() as db:
            row = db.query(CaregiverInvitation).filter_by(id=first_id).one()
            row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()

        second = client.post(
            "/api/v1/caregiver-access/invitations",
            headers=headers,
            json={"email": email, "expires_in_days": 7},
        )
        assert second.status_code == 201, second.text
        second_id = second.json()["invitation_id"]
        assert second_id != first_id

        with Session() as db:
            first_row = db.query(CaregiverInvitation).filter_by(id=first_id).one()
            second_row = db.query(CaregiverInvitation).filter_by(id=second_id).one()
            assert first_row.status == "expired"
            assert second_row.status == "pending"
            assert second_row.person_id == person_id
            assert second_row.email_normalized == email
            assert db.query(CaregiverInvitation).filter_by(
                person_id=person_id,
                email_normalized=email,
                status="pending",
            ).count() == 1

            # Bypass the HTTP route deliberately: the database must still
            # reject a second pending invitation for the same person/email.
            duplicate = CaregiverInvitation(
                person_id=person_id,
                email_normalized=email,
                token_hash=uuid.uuid4().hex + uuid.uuid4().hex,
                invited_by_caregiver_id=caregiver_id,
                role="family",
                permissions=[],
                status="pending",
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            )
            db.add(duplicate)
            rejected = False
            try:
                db.commit()
            except IntegrityError as exc:
                db.rollback()
                rejected = True
                assert "uq_caregiver_invitation_pending_recipient" in str(exc.orig), str(exc)
            assert rejected, "PostgreSQL allowed a duplicate pending invitation for the same recipient"
