"""PostgreSQL acceptance for durable, caregiver-isolated adaptation state."""
import os
import uuid
import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="requires migrated PostgreSQL DATABASE_URL")

from app.main import app
from app.models.caregiver_adaptation import CaregiverAdaptationEvent, CaregiverAdaptationProfile, CaregiverAdaptationRevision
from app.models.caregiver_intelligence import CaregiverProfile, CaregiverResponsibility, CaregiverHandoff
from app.models.care import Caregiver
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.anonymous_session import AnonymousSession
from app.core.caregiver_enums import ResponsibilityStatus, ResponsibilityAcceptanceStatus, HandoffAcceptanceStatus
from app.models.collaboration import ConsentRecord
from app.models.learning_system import ProductUsageEvent
from app.services.caregiver_intelligence import CaregiverIntelligenceService

engine = create_engine(DATABASE_URL, pool_pre_ping=True) if DATABASE_URL else None
Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False) if engine else None


def test_adaptation_is_durable_versioned_and_caregiver_scoped():
    inspector = inspect(engine)
    assert inspector.has_table("caregiver_adaptation_profiles")
    assert inspector.has_table("caregiver_adaptation_events")
    assert inspector.has_table("caregiver_adaptation_revisions")
    assert inspector.has_table("caregiver_availability_reports")
    assert inspector.has_table("caregiver_workflow_baselines")
    assert inspector.has_table("caregiver_responsibility_time_estimates")
    assert inspector.has_table("caregiver_appointment_coverage_events")
    handoff_columns = {item["name"] for item in inspector.get_columns("caregiver_handoffs")}
    assert {"handoff_kind", "support_scope", "planned_duration_hours"} <= handoff_columns
    handoff_check_definitions = {
        item["name"]: item.get("sqltext", "")
        for item in inspector.get_check_constraints("caregiver_handoffs")
    }
    handoff_checks = set(handoff_check_definitions)
    assert {"ck_caregiver_handoff_kind", "ck_caregiver_handoff_respite_fields"} <= handoff_checks
    respite_check_sql = handoff_check_definitions["ck_caregiver_handoff_respite_fields"].replace('"', "").lower()
    assert "support_scope is not null" in respite_check_sql
    assert "planned_duration_hours is not null" in respite_check_sql
    appointment_coverage_checks = {
        item["name"] for item in inspector.get_check_constraints("caregiver_appointment_coverage_events")
    }
    assert {"ck_caregiver_appt_coverage_action", "ck_caregiver_appt_coverage_role"} <= appointment_coverage_checks
    assert {"allocation_percent", "intensity_level"} <= {
        item["name"] for item in inspector.get_columns("caregiver_responsibility_time_estimates")
    }
    responsibility_time_checks = {
        item["name"] for item in inspector.get_check_constraints("caregiver_responsibility_time_estimates")
    }
    assert "ck_caregiver_resp_time_intensity" in responsibility_time_checks
    adaptation_event_checks = {
        item["name"]: item.get("sqltext", "")
        for item in inspector.get_check_constraints("caregiver_adaptation_events")
    }
    assert "capacity_check_in_dismissed" in adaptation_event_checks["ck_caregiver_adaptation_event_type"]
    assert {"person_id", "caregiver_id", "version", "preferences", "capacity_state", "adaptation_state", "care_profile_state"} <= {
        item["name"] for item in inspector.get_columns("caregiver_adaptation_profiles")
    }
    with engine.connect() as connection:
        secured = connection.execute(text("""
            SELECT relname, relrowsecurity, relforcerowsecurity
            FROM pg_class
            JOIN pg_namespace ON pg_namespace.oid = pg_class.relnamespace
            WHERE pg_namespace.nspname = current_schema()
              AND relname IN (
                'caregiver_adaptation_profiles',
                'caregiver_adaptation_events',
                'caregiver_adaptation_revisions',
                'caregiver_availability_reports',
                'caregiver_workflow_baselines',
                'caregiver_responsibility_time_estimates',
                'caregiver_appointment_coverage_events'
            )
        """)).all()
        assert len(secured) == 7
        assert all(row.relrowsecurity and row.relforcerowsecurity for row in secured)
        policies = connection.execute(text("""
            SELECT tablename FROM pg_policies
            WHERE schemaname = current_schema()
              AND policyname IN (
                'caregiver_adaptation_profiles_scope_policy',
                'caregiver_adaptation_events_scope_policy',
                'caregiver_adaptation_revisions_scope_policy',
                'caregiver_availability_reports_scope_policy',
                'caregiver_workflow_baselines_scope_policy',
                'caregiver_responsibility_time_estimates_scope',
                'caregiver_appointment_coverage_person_scope'
            )
        """)).scalars().all()
        assert set(policies) == {
            "caregiver_adaptation_profiles",
            "caregiver_adaptation_events",
            "caregiver_adaptation_revisions",
            "caregiver_availability_reports",
            "caregiver_workflow_baselines",
            "caregiver_responsibility_time_estimates",
            "caregiver_appointment_coverage_events",
        }

    suffix = uuid.uuid4().hex[:10]
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": f"Adaptation recipient {suffix}", "caregiver_name": f"Caregiver {suffix}"},
    )
    assert created.status_code == 201, created.text
    first = created.json()
    headers = {"Authorization": f"Bearer {first['access_token']}"}

    family = client.get("/api/v1/caregiver/adaptation/family-capacity", headers=headers)
    assert family.status_code == 200, family.text
    assert family.json()["responsibilities"]["explicitly_accepted"] == 0
    assert family.json()["availability"]["unknown"] == family.json()["caregiver_count"]
    assert "time-bounded report" in family.json()["interpretation"]

    expired_availability = client.post(
        "/api/v1/caregiver/adaptation/family-availability",
        headers=headers,
        json={
            "availability_status": "available", "willingness_status": "willing",
            "support_scope": "general",
            "expires_at": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
        },
    )
    assert expired_availability.status_code == 422
    caller_selected_identity = client.post(
        "/api/v1/caregiver/adaptation/family-availability",
        headers=headers,
        json={
            "caregiver_id": "someone-else",
            "availability_status": "available", "willingness_status": "willing",
            "support_scope": "general",
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
        },
    )
    assert caller_selected_identity.status_code == 422

    availability = client.post(
        "/api/v1/caregiver/adaptation/family-availability",
        headers=headers,
        json={
            "availability_status": "limited",
            "willingness_status": "willing",
            "support_scope": "general",
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
        },
    )
    assert availability.status_code == 201, availability.text
    assert availability.json()["availability_status"] == "limited"
    assert availability.json()["willingness_status"] == "willing"
    family_after_confirmation = client.get("/api/v1/caregiver/adaptation/family-capacity", headers=headers)
    assert family_after_confirmation.status_code == 200, family_after_confirmation.text
    assert family_after_confirmation.json()["availability"]["limited"] == 1
    assert family_after_confirmation.json()["willingness"]["willing"] == 1
    current_reports = client.get("/api/v1/caregiver/adaptation/family-availability", headers=headers)
    assert current_reports.status_code == 200, current_reports.text
    assert any(item["willingness_status"] == "willing" for item in current_reports.json()["items"])
    scoped_confirmation = client.post(
        "/api/v1/caregiver/adaptation/family-availability",
        headers=headers,
        json={
            "availability_status": "available",
            "willingness_status": "willing",
            "support_scope": "appointments",
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
        },
    )
    assert scoped_confirmation.status_code == 201, scoped_confirmation.text

    withdrawn = client.post(
        "/api/v1/caregiver/adaptation/family-availability/withdraw",
        headers=headers,
    )
    assert withdrawn.status_code == 201, withdrawn.text
    after_withdrawal = client.get("/api/v1/caregiver/adaptation/family-availability", headers=headers)
    assert after_withdrawal.status_code == 200, after_withdrawal.text
    assert sum(1 for item in after_withdrawal.json()["items"] if item["is_mine"] and item["report_status"] == "withdrawn") == 2
    assert not any(item["is_mine"] and item["is_current"] for item in after_withdrawal.json()["items"])

    initial = client.get("/api/v1/caregiver/adaptation", headers=headers)
    assert initial.status_code == 200, initial.text
    assert initial.json()["version"] == 0

    saved = client.put(
        "/api/v1/caregiver/adaptation",
        headers=headers,
        json={
            "expected_version": 0,
            "preferences": {"communication_style": "concise", "interaction_density": "reduced"},
            "capacity_state": {"available_time": "limited", "self_reported": True},
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["version"] == 1
    assert saved.json()["preferences"]["communication_style"] == "concise"
    revisions = client.get("/api/v1/caregiver/adaptation/revisions", headers=headers)
    assert revisions.status_code == 200, revisions.text
    assert [item["version"] for item in revisions.json()["items"]] == [1]
    assert revisions.json()["items"][0]["snapshot"]["preferences"]["communication_style"] == "concise"

    stale = client.put(
        "/api/v1/caregiver/adaptation",
        headers=headers,
        json={"expected_version": 0, "preferences": {"communication_style": "detailed"}},
    )
    assert stale.status_code == 409

    event = client.post(
        "/api/v1/caregiver/adaptation/events",
        headers=headers,
        json={
            "event_type": "burden_source_reported",
            "source": "caregiver_report",
            "event_data": {"source": "night_supervision", "intensity": "high"},
            "occurred_at": "2026-12-06T10:00:00+00:00",
        },
    )
    assert event.status_code == 201, event.text
    history = client.get("/api/v1/caregiver/adaptation/events", headers=headers)
    assert history.status_code == 200, history.text
    assert len(history.json()["items"]) == 2
    assert history.json()["items"][0]["event_data"]["source"] == "night_supervision"
    capacity_history = [
        item for item in history.json()["items"]
        if item["event_type"] == "capacity_check_in"
    ]
    assert len(capacity_history) == 1
    assert capacity_history[0]["event_data"] == {
        "capacity": "limited", "available_time": "limited"
    }

    # Re-saving the same capacity value changes preference revision state but
    # must not manufacture a duplicate capacity check-in.
    same_capacity = client.put(
        "/api/v1/caregiver/adaptation",
        headers=headers,
        json={
            "expected_version": 1,
            "preferences": {"communication_style": "concise", "interaction_density": "reduced"},
            "capacity_state": {"available_time": "limited", "self_reported": True},
        },
    )
    assert same_capacity.status_code == 200, same_capacity.text
    unchanged_history = client.get("/api/v1/caregiver/adaptation/events", headers=headers)
    assert sum(item["event_type"] == "capacity_check_in" for item in unchanged_history.json()["items"]) == 1

    # A new authenticated session reads the same persisted profile.
    account_email = f"adaptation-{suffix}@example.test"
    account_password = f"adaptation-password-{suffix}"
    account = client.post("/api/v1/accounts", headers=headers, json={"email": account_email, "password": account_password})
    assert account.status_code == 201, account.text
    login = client.post("/api/v1/accounts/login", json={"email": account_email, "password": account_password})
    assert login.status_code == 200, login.text
    new_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    restored = client.get("/api/v1/caregiver/adaptation", headers=new_headers)
    assert restored.status_code == 200, restored.text
    assert restored.json()["version"] == 2
    assert restored.json()["preferences"] == saved.json()["preferences"]

    care_profile = {
        "roleInCareGraph": "primary_caregiver",
        "careRelationships": {"dependents": [], "sharedCareWith": [], "externalCaregivers": []},
        "conditionSignals": {"medicationReminders": False, "mobilityAssistance": False},
        "workloadIntensity": "MEDIUM",
        "timeSensitivity": "unpredictable",
    }
    care_state = {
        "userId": "untrusted-client-id",
        "currentVersion": 1,
        "profile": care_profile,
        "history": [{
            "version": 1, "profile": care_profile, "updatedAt": "2026-12-06T10:00:00+00:00",
            "updateMode": "USER_CONFIRMED", "confidence": 1.0, "reason": "initial profile",
        }],
        "pendingConflicts": [],
        "inferenceSignalCounts": {},
    }
    care_saved = client.put(
        "/api/v1/caregiver/adaptation/care-profile",
        headers=new_headers,
        json={"expected_version": 0, "care_profile_state": care_state},
    )
    assert care_saved.status_code == 200, care_saved.text
    assert care_saved.json()["version"] == 1
    assert care_saved.json()["care_profile_version"] == 1
    assert care_saved.json()["preference_version"] == 2
    assert care_saved.json()["revision_version"] == 3
    combined_history = client.get("/api/v1/caregiver/adaptation/revisions", headers=new_headers)
    assert [item["version"] for item in combined_history.json()["items"]] == [3, 2, 1]
    assert combined_history.json()["items"][0]["change_source"] == "care_profile_update"
    assert combined_history.json()["items"][0]["preference_version"] == 2
    assert combined_history.json()["items"][0]["care_profile_version"] == 1
    assert care_saved.json()["care_profile_state"]["userId"] == "__caregiver_scoped__"

    # A second caregiver on the same person receives independent adaptation
    # state; shared care facts do not imply shared personal burden/preferences.
    invited_email = f"adaptation-invited-{suffix}@example.test"
    invitation = client.post(
        "/api/v1/caregiver-access/invitations",
        headers=new_headers,
        json={"email": invited_email, "expires_in_days": 7},
    )
    assert invitation.status_code == 201, invitation.text
    accepted = client.post(
        "/api/v1/caregiver-access/invitations/accept",
        json={
            "token": invitation.json()["invitation_token"],
            "email": invited_email,
            "password": f"invited-adaptation-password-{suffix}",
            "name": f"Invited caregiver {suffix}",
        },
    )
    assert accepted.status_code == 201, accepted.text
    invited_headers = {"Authorization": f"Bearer {accepted.json()['access_token']}"}
    invited_care_profile = client.get("/api/v1/caregiver/adaptation/care-profile", headers=invited_headers)
    assert invited_care_profile.status_code == 200
    assert invited_care_profile.json() == {"version": 0, "care_profile_state": None}
    first_care_profile = client.get("/api/v1/caregiver/adaptation/care-profile", headers=new_headers)
    assert first_care_profile.json()["care_profile_state"]["profile"]["roleInCareGraph"] == "primary_caregiver"
    invited_initial = client.get("/api/v1/caregiver/adaptation", headers=invited_headers)
    assert invited_initial.status_code == 200, invited_initial.text
    assert invited_initial.json()["version"] == 0
    invited_saved = client.put(
        "/api/v1/caregiver/adaptation",
        headers=invited_headers,
        json={"expected_version": 0, "preferences": {"communication_style": "detailed"}},
    )
    assert invited_saved.status_code == 200, invited_saved.text
    invited_revisions = client.get("/api/v1/caregiver/adaptation/revisions", headers=invited_headers)
    assert invited_revisions.status_code == 200, invited_revisions.text
    assert [item["version"] for item in invited_revisions.json()["items"]] == [1]
    invited_readback = client.get("/api/v1/caregiver/adaptation", headers=invited_headers)
    assert invited_readback.json()["preferences"]["communication_style"] == "detailed"
    invited_events = client.get("/api/v1/caregiver/adaptation/events", headers=invited_headers)
    assert invited_events.status_code == 200, invited_events.text
    assert invited_events.json()["items"] == []
    first_still_private = client.get("/api/v1/caregiver/adaptation", headers=new_headers)
    assert first_still_private.json()["preferences"]["communication_style"] == "concise"

    # Another care record cannot read this caregiver's adaptation state.
    other = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": f"Other recipient {suffix}", "caregiver_name": f"Other caregiver {suffix}"},
    )
    assert other.status_code == 201, other.text
    other_headers = {"Authorization": f"Bearer {other.json()['access_token']}"}
    isolated = client.get("/api/v1/caregiver/adaptation", headers=other_headers)
    assert isolated.status_code == 200
    assert isolated.json()["version"] == 0
    isolated_events = client.get("/api/v1/caregiver/adaptation/events", headers=other_headers)
    assert isolated_events.status_code == 200
    assert isolated_events.json()["items"] == []

    with Session() as db:
        # Forced RLS returns no adaptation rows until both authenticated scope
        # settings are present, and a mismatched caregiver cannot cross-read.
        assert db.query(CaregiverAdaptationProfile).filter_by(
            person_id=first["person"]["id"], caregiver_id=first["caregiver"]["id"]
        ).count() == 0
        db.execute(text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true)"
        ), {"person_id": first["person"]["id"], "caregiver_id": invited_care_profile.json().get("caregiver_id", "wrong-caregiver")})
        assert db.query(CaregiverAdaptationProfile).filter_by(
            person_id=first["person"]["id"], caregiver_id=first["caregiver"]["id"]
        ).count() == 0
        db.execute(text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true)"
        ), {"person_id": first["person"]["id"], "caregiver_id": first["caregiver"]["id"]})
        row = db.query(CaregiverAdaptationProfile).filter_by(
            person_id=first["person"]["id"], caregiver_id=first["caregiver"]["id"]
        ).one()
        assert row.version == 2
        assert row.care_profile_version == 1
        assert row.revision_version == 3
        revision = db.query(CaregiverAdaptationRevision).filter_by(
            person_id=first["person"]["id"], caregiver_id=first["caregiver"]["id"], version=1
        ).one()
        revision.snapshot = {"tampered": True}
        with pytest.raises(Exception):
            db.commit()
        db.rollback()
        db.execute(text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true)"
        ), {"person_id": first["person"]["id"], "caregiver_id": first["caregiver"]["id"]})
        immutable = db.query(CaregiverAdaptationEvent).filter_by(
            id=event.json()["id"],
            person_id=first["person"]["id"], caregiver_id=first["caregiver"]["id"]
        ).one()
        immutable.event_data = {"source": "appointments"}
        with pytest.raises(Exception):
            db.commit()
        db.rollback()

    with Session() as db:
        db.execute(text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true)"
        ), {"person_id": first["person"]["id"], "caregiver_id": first["caregiver"]["id"]})
        assert db.query(CaregiverAdaptationEvent).filter_by(
            id=event.json()["id"]
        ).one().event_data["source"] == "night_supervision"



def test_profile_update_atomically_persists_structured_burden_report():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Atomic burden recipient", "caregiver_name": "Atomic burden caregiver"},
    )
    assert created.status_code == 201, created.text
    headers = {"Authorization": f"Bearer {created.json()['access_token']}"}

    saved = client.put(
        "/api/v1/caregiver/adaptation",
        headers=headers,
        json={
            "expected_version": 0,
            "preferences": {"response_length": "short"},
            "capacity_state": {"available_time": "limited", "self_reported": True},
            "burden_report": {"source": "night_supervision", "intensity": "high"},
        },
    )
    assert saved.status_code == 200, saved.text
    events = client.get("/api/v1/caregiver/adaptation/events", headers=headers)
    assert events.status_code == 200, events.text
    assert {
        item["event_type"] for item in events.json()["items"]
    } == {"burden_source_reported", "capacity_check_in"}
    burden_event = next(
        item for item in events.json()["items"]
        if item["event_type"] == "burden_source_reported"
    )
    assert burden_event["event_data"] == {
        "source": "night_supervision", "intensity": "high"
    }

    recovery = client.put(
        "/api/v1/caregiver/adaptation",
        headers=headers,
        json={
            "expected_version": 1,
            "preferences": {"response_length": "short"},
            "capacity_state": {"available_time": "some", "self_reported": True},
        },
    )
    assert recovery.status_code == 200, recovery.text
    recovered_events = client.get("/api/v1/caregiver/adaptation/events", headers=headers)
    recovery_event = next(
        item for item in recovered_events.json()["items"]
        if item["event_type"] == "recovery_reported"
    )
    assert recovery_event["event_data"] == {"capacity": "normal"}

    invalid = client.put(
        "/api/v1/caregiver/adaptation",
        headers=headers,
        json={
            "expected_version": 2,
            "preferences": {"response_length": "expanded"},
            "burden_report": {"source": "invented_category", "intensity": "high"},
        },
    )
    assert invalid.status_code == 422
    unchanged = client.get("/api/v1/caregiver/adaptation", headers=headers)
    assert unchanged.json()["version"] == 2
    unchanged_events = client.get("/api/v1/caregiver/adaptation/events", headers=headers)
    assert len(unchanged_events.json()["items"]) == 3


def test_adaptation_rejects_unknown_preferences_and_unbounded_event_payloads():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Validation recipient", "caregiver_name": "Validation caregiver"},
    )
    assert created.status_code == 201, created.text
    headers = {"Authorization": f"Bearer {created.json()['access_token']}"}

    unknown = client.put(
        "/api/v1/caregiver/adaptation",
        headers=headers,
        json={"expected_version": 0, "preferences": {"diagnose_burnout": True}},
    )
    assert unknown.status_code == 422

    invalid_event = client.post(
        "/api/v1/caregiver/adaptation/events",
        headers=headers,
        json={
            "event_type": "burden_source_reported",
            "event_data": {"free_text": "x" * 241},
        },
    )
    assert invalid_event.status_code == 422

    unsupported_source = client.post(
        "/api/v1/caregiver/adaptation/events",
        headers=headers,
        json={
            "event_type": "capacity_check_in",
            "source": "product_observation",
            "event_data": {"capacity": "limited"},
        },
    )
    assert unsupported_source.status_code == 422

    future_event = client.post(
        "/api/v1/caregiver/adaptation/events",
        headers=headers,
        json={
            "event_type": "capacity_check_in",
            "event_data": {"capacity": "limited"},
            "occurred_at": "2099-01-01T00:00:00+00:00",
        },
    )
    assert future_event.status_code == 422

    incomplete_event = client.post(
        "/api/v1/caregiver/adaptation/events",
        headers=headers,
        json={"event_type": "capacity_check_in", "event_data": {"available_time": "limited"}},
    )
    assert incomplete_event.status_code == 422


def test_adaptation_revision_restore_creates_a_new_version_without_rewriting_history():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Restore recipient", "caregiver_name": "Restore caregiver"},
    )
    assert created.status_code == 201, created.text
    headers = {"Authorization": f"Bearer {created.json()['access_token']}"}

    first = client.put(
        "/api/v1/caregiver/adaptation",
        headers=headers,
        json={"expected_version": 0, "preferences": {"communication_style": "concise"}, "capacity_state": {"available_time": "limited", "self_reported": True}},
    )
    assert first.status_code == 200, first.text
    second = client.put(
        "/api/v1/caregiver/adaptation",
        headers=headers,
        json={"expected_version": 1, "preferences": {"communication_style": "detailed"}, "capacity_state": {"available_time": "very_limited", "self_reported": True}},
    )
    assert second.status_code == 200, second.text

    stale_restore = client.post(
        "/api/v1/caregiver/adaptation/revisions/1/restore",
        headers=headers,
        json={"expected_version": 1},
    )
    assert stale_restore.status_code == 409

    restored = client.post(
        "/api/v1/caregiver/adaptation/revisions/1/restore",
        headers=headers,
        json={"expected_version": 2},
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["version"] == 3
    assert restored.json()["preferences"]["communication_style"] == "concise"
    assert restored.json()["capacity_state"]["available_time"] == "very_limited"

    history = client.get("/api/v1/caregiver/adaptation/revisions", headers=headers)
    assert history.status_code == 200, history.text
    assert [item["version"] for item in history.json()["items"]] == [3, 2, 1]
    assert history.json()["items"][0]["change_source"] == "restore"
    assert history.json()["items"][1]["snapshot"]["preferences"]["communication_style"] == "detailed"


def test_adaptation_outcomes_report_caregiver_feedback_without_claiming_causality():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Outcome recipient", "caregiver_name": "Outcome caregiver"},
    )
    assert created.status_code == 201, created.text
    headers = {"Authorization": f"Bearer {created.json()['access_token']}"}
    feedback = client.post(
        "/api/v1/caregiver/adaptation/events",
        headers=headers,
        json={
            "event_type": "adaptation_feedback",
            "source": "caregiver_report",
            "event_data": {"usefulness": "helpful", "effort_change": "a_little_less", "workflow": "daily_care", "adaptation_version": 1},
        },
    )
    assert feedback.status_code == 201, feedback.text
    summary = client.get("/api/v1/caregiver/adaptation/outcomes", headers=headers)
    assert summary.status_code == 200, summary.text
    assert summary.json()["caregiver_reported_feedback_count"] == 1
    assert summary.json()["caregiver_reported_helpful"] == 1
    assert summary.json()["effort_observations_90d"] == 1
    assert summary.json()["effort_change_distribution_90d"]["a_little_less"] == 1
    assert summary.json()["effort_observations"][0]["adaptation_version"] == 2
    assert summary.json()["effort_change_by_adaptation_version_90d"]["2"]["a_little_less"] == 1
    assert summary.json()["workflow_activity"] == {}
    assert summary.json()["workflow_activity_consent"] == "not_enabled"
    assert summary.json()["time_saved_measurement"] == "not_available"
    assert "do not prove" in summary.json()["interpretation"]


def test_outcome_workflow_metrics_require_active_improvement_consent():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Consent metrics recipient", "caregiver_name": "Consent metrics caregiver"},
    )
    assert created.status_code == 201, created.text
    first = created.json()
    headers = {"Authorization": f"Bearer {first['access_token']}"}
    person_id = first["person"]["id"]
    caregiver_id = first["caregiver"]["id"]
    now = datetime.now(timezone.utc)

    with Session() as db:
        db.add(ConsentRecord(
            id=str(uuid.uuid4()),
            person_id=person_id,
            caregiver_id=caregiver_id,
            medical_disclaimer_acknowledged=True,
            privacy_model_acknowledged=True,
            multi_caregiver_acknowledged=True,
            no_advertising_acknowledged=True,
            data_improvement_consent=True,
            accepted_at=now,
        ))
        db.add_all([
            ProductUsageEvent(
                id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
                idempotency_key="adaptation-metrics-start-01",
                event_name="workflow_started", workflow="daily_care",
                outcome="neutral", properties={}, occurred_at=now,
            ),
            ProductUsageEvent(
                id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
                idempotency_key="adaptation-metrics-abandon-01",
                event_name="workflow_abandoned", workflow="daily_care",
                outcome="abandoned", properties={}, occurred_at=now,
            ),
            ProductUsageEvent(
                id=str(uuid.uuid4()), person_id=person_id, caregiver_id=caregiver_id,
                idempotency_key="adaptation-metrics-savefail-01",
                event_name="save_failed", workflow="daily_care",
                outcome="failure", properties={}, occurred_at=now,
            ),
        ])
        db.commit()

    summary = client.get("/api/v1/caregiver/adaptation/outcomes", headers=headers)
    assert summary.status_code == 200, summary.text
    activity = summary.json()["workflow_activity"]["daily_care"]
    assert activity["started"] == 1
    assert activity["abandoned"] == 1
    assert activity["save_failures"] == 1
    assert summary.json()["workflow_activity_consent"] == "active"

    with Session() as db:
        consent = db.query(ConsentRecord).filter_by(
            person_id=person_id, caregiver_id=caregiver_id,
        ).one()
        consent.revoked_at = datetime.now(timezone.utc)
        db.commit()

    after_revoke = client.get("/api/v1/caregiver/adaptation/outcomes", headers=headers)
    assert after_revoke.status_code == 200, after_revoke.text
    assert after_revoke.json()["workflow_activity"] == {}
    assert after_revoke.json()["workflow_activity_consent"] == "not_enabled"



def test_care_profile_inference_state_is_durable_scoped_and_server_identified():
    client = TestClient(app)
    suffix = uuid.uuid4().hex[:10]
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": f"Care profile recipient {suffix}", "caregiver_name": f"Care profile caregiver {suffix}"},
    )
    assert created.status_code == 201, created.text
    headers = {"Authorization": f"Bearer {created.json()['access_token']}"}

    initial = client.get("/api/v1/caregiver/adaptation/care-profile", headers=headers)
    assert initial.status_code == 200, initial.text
    assert initial.json() == {"version": 0, "care_profile_state": None}

    profile = {
        "roleInCareGraph": "primary_caregiver",
        "careRelationships": {"dependents": [], "sharedCareWith": [], "externalCaregivers": []},
        "conditionSignals": {"medicationReminders": False, "mobilityAssistance": False},
        "workloadIntensity": "MEDIUM",
        "timeSensitivity": "unpredictable",
    }
    state = {
        "userId": "client-controlled-id",
        "currentVersion": 1,
        "profile": profile,
        "history": [{
            "version": 1, "profile": profile, "updatedAt": "2026-12-06T10:00:00+00:00",
            "updateMode": "USER_CONFIRMED", "confidence": 1.0, "reason": "initial default profile",
        }],
        "pendingConflicts": [],
        "inferenceSignalCounts": {},
    }
    saved = client.put(
        "/api/v1/caregiver/adaptation/care-profile",
        headers=headers,
        json={"expected_version": 0, "care_profile_state": state},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["version"] == 1
    assert saved.json()["care_profile_state"]["userId"] == "__caregiver_scoped__"

    restored = client.get("/api/v1/caregiver/adaptation/care-profile", headers=headers)
    assert restored.status_code == 200, restored.text
    assert restored.json()["care_profile_state"]["profile"]["roleInCareGraph"] == "primary_caregiver"

    count_only_state = {**state, "inferenceSignalCounts": {"medication:medication reminders": 1}}
    count_update = client.put(
        "/api/v1/caregiver/adaptation/care-profile",
        headers=headers,
        json={"expected_version": 1, "care_profile_state": count_only_state},
    )
    assert count_update.status_code == 200, count_update.text
    assert count_update.json()["version"] == 2
    assert count_update.json()["preference_version"] == 1
    assert count_update.json()["revision_version"] == 1
    revision_history = client.get("/api/v1/caregiver/adaptation/revisions", headers=headers)
    assert [item["version"] for item in revision_history.json()["items"]] == [1]

    stale = client.put(
        "/api/v1/caregiver/adaptation/care-profile",
        headers=headers,
        json={"expected_version": 0, "care_profile_state": state},
    )
    assert stale.status_code == 409

    malformed = {**state, "profile": {**profile, "roleInCareGraph": ["primary_caregiver"]}}
    invalid = client.put(
        "/api/v1/caregiver/adaptation/care-profile",
        headers=headers,
        json={"expected_version": 1, "care_profile_state": malformed},
    )
    assert invalid.status_code == 422

    account_email = f"care-profile-{suffix}@example.test"
    account_password = f"care-profile-password-{suffix}"
    account = client.post("/api/v1/accounts", headers=headers, json={"email": account_email, "password": account_password})
    assert account.status_code == 201, account.text
    login = client.post("/api/v1/accounts/login", json={"email": account_email, "password": account_password})
    assert login.status_code == 200, login.text
    new_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    across_session = client.get("/api/v1/caregiver/adaptation/care-profile", headers=new_headers)
    assert across_session.status_code == 200
    assert across_session.json()["care_profile_state"]["userId"] == "__caregiver_scoped__"
    assert across_session.json()["version"] == 2

    other = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": f"Other care profile recipient {suffix}", "caregiver_name": f"Other care profile caregiver {suffix}"},
    )
    assert other.status_code == 201, other.text
    other_headers = {"Authorization": f"Bearer {other.json()['access_token']}"}
    isolated = client.get("/api/v1/caregiver/adaptation/care-profile", headers=other_headers)
    assert isolated.status_code == 200
    assert isolated.json() == {"version": 0, "care_profile_state": None}


def test_duration_baselines_require_consent_and_are_caregiver_scoped():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Duration baseline recipient", "caregiver_name": "Duration baseline caregiver"},
    )
    assert created.status_code == 201, created.text
    first = created.json()
    headers = {"Authorization": f"Bearer {first['access_token']}"}
    payload = {
        "workflow": "daily_care", "task_key": "record_daily_update",
        "baseline_seconds": 180, "baseline_method": "timed_observation",
        "sample_count": 3,
    }
    denied = client.post("/api/v1/caregiver/adaptation/duration-baselines", headers=headers, json=payload)
    assert denied.status_code == 403

    with Session() as db:
        db.add(ConsentRecord(
            id=str(uuid.uuid4()), person_id=first["person"]["id"],
            caregiver_id=first["caregiver"]["id"],
            medical_disclaimer_acknowledged=True, privacy_model_acknowledged=True,
            multi_caregiver_acknowledged=True, no_advertising_acknowledged=True,
            data_improvement_consent=True, accepted_at=datetime.now(timezone.utc),
        ))
        db.commit()

    saved = client.post("/api/v1/caregiver/adaptation/duration-baselines", headers=headers, json=payload)
    assert saved.status_code == 201, saved.text
    assert saved.json()["baseline_seconds"] == 180
    assert saved.json()["adaptation_version"] == 0
    listed = client.get("/api/v1/caregiver/adaptation/duration-baselines", headers=headers)
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"][0]["task_key"] == "record_daily_update"
    assert listed.json()["items"][0]["baseline_method"] == "timed_observation"
    assert listed.json()["items"][0]["adaptation_version"] == 0



def test_duration_baseline_uses_preference_version_not_total_profile_revision():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Versioned baseline recipient", "caregiver_name": "Versioned baseline caregiver"},
    )
    assert created.status_code == 201, created.text
    data = created.json()
    headers = {"Authorization": "Bearer " + data["access_token"]}

    with Session() as db:
        db.execute(text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true)"
        ), {"person_id": data["person"]["id"], "caregiver_id": data["caregiver"]["id"]})
        db.add(ConsentRecord(
            id=str(uuid.uuid4()), person_id=data["person"]["id"],
            caregiver_id=data["caregiver"]["id"],
            medical_disclaimer_acknowledged=True, privacy_model_acknowledged=True,
            multi_caregiver_acknowledged=True, no_advertising_acknowledged=True,
            data_improvement_consent=True, accepted_at=datetime.now(timezone.utc),
        ))
        db.add(CaregiverAdaptationProfile(
            id=str(uuid.uuid4()), person_id=data["person"]["id"],
            caregiver_id=data["caregiver"]["id"], version=4,
            care_profile_version=3, revision_version=4,
            preferences={"communication_style": "concise"},
            capacity_state={}, adaptation_state={}, care_profile_state={"version": 3},
        ))
        db.add(CaregiverAdaptationRevision(
            id=str(uuid.uuid4()), person_id=data["person"]["id"],
            caregiver_id=data["caregiver"]["id"], version=4,
            preference_version=1, care_profile_version=3,
            snapshot={"preferences": {"communication_style": "concise"}, "care_profile_state": {"version": 3}},
            change_source="care_profile_update",
        ))
        db.commit()

    saved = client.post(
        "/api/v1/caregiver/adaptation/duration-baselines",
        headers=headers,
        json={
            "workflow": "daily_care", "task_key": "record_daily_update",
            "baseline_seconds": 180, "baseline_method": "caregiver_estimate",
            "sample_count": 1,
        },
    )
    assert saved.status_code == 201, saved.text
    # Profile revision 4 includes three care-profile revisions; only one
    # explicit preference revision has occurred and is the event cohort key.
    assert saved.json()["adaptation_version"] == 1

    def post_task_samples(version: int, prefix: str, seconds: tuple[int, int, int]):
        now = datetime.now(timezone.utc)
        events = []
        for index, duration in enumerate(seconds):
            instance = f"{prefix}-instance-{index}"
            started = now + timedelta(seconds=index * 60)
            for event_name, suffix, occurred_at in (
                ("workflow_started", "start", started),
                ("workflow_completed", "complete", started + timedelta(seconds=duration)),
            ):
                events.append({
                    "idempotency_key": f"{prefix}-{index}-{suffix}-event",
                    "event_name": event_name,
                    "workflow": "daily_care",
                    "outcome": "success" if suffix == "complete" else "neutral",
                    "properties": {
                        "task_key": "record_daily_update",
                        "task_instance_id": instance,
                        "adaptation_version": version,
                    },
                    "occurred_at": occurred_at.isoformat(),
                })
        response = client.post(
            "/api/v1/learning/usage-events", headers=headers,
            json={"events": list(reversed(events))},
        )
        assert response.status_code == 200, response.text

    # A care-profile revision alone must not create a false post-preference cohort.
    post_task_samples(1, "care-profile-only", (90, 95, 100))
    unchanged = client.get("/api/v1/caregiver/adaptation/outcomes", headers=headers)
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["duration_comparisons"] == []

    adapted = client.put(
        "/api/v1/caregiver/adaptation",
        headers=headers,
        json={
            "expected_version": 4,
            "preferences": {"communication_style": "concise", "response_length": "short"},
        },
    )
    assert adapted.status_code == 200, adapted.text
    assert adapted.json()["version"] == 5

    post_task_samples(2, "preference-change", (120, 100, 110))
    # A duplicate start makes this task instance ambiguous. It must not add
    # another duration sample or overwrite the original start timestamp.
    ambiguous_started_at = datetime.now(timezone.utc)
    ambiguous_events = []
    for event_name, suffix, occurred_at in (
        ("workflow_started", "start-a", ambiguous_started_at),
        ("workflow_started", "start-b", ambiguous_started_at + timedelta(seconds=2)),
        ("workflow_completed", "complete", ambiguous_started_at + timedelta(seconds=100)),
    ):
        ambiguous_events.append({
            "idempotency_key": f"ambiguous-duration-{suffix}",
            "event_name": event_name,
            "workflow": "daily_care",
            "outcome": "success" if suffix == "complete" else "neutral",
            "properties": {
                "task_key": "record_daily_update",
                "task_instance_id": "ambiguous-duration-instance",
                "adaptation_version": 2,
            },
            "occurred_at": occurred_at.isoformat(),
        })
    ambiguous_ingest = client.post(
        "/api/v1/learning/usage-events", headers=headers,
        json={"events": ambiguous_events},
    )
    assert ambiguous_ingest.status_code == 200, ambiguous_ingest.text

    changed = client.get("/api/v1/caregiver/adaptation/outcomes", headers=headers)
    assert changed.status_code == 200, changed.text
    comparison = changed.json()["duration_comparisons"]
    assert len(comparison) == 1
    assert comparison[0]["baseline_adaptation_version"] == 1
    assert comparison[0]["adaptation_version"] == 2
    assert comparison[0]["observed_median_seconds"] == 110
    assert comparison[0]["observed_sample_count"] == 3
    assert changed.json()["duration_sample_truncated"] is False
    assert changed.json()["time_saved_measurement"] == "not_established"
    assert changed.json()["workflow_elapsed_measurement"] == "matched_task_start_to_completion_wall_clock"
    assert "not active caregiver effort" in changed.json()["duration_interpretation_limit"]


def test_duration_baseline_is_opt_in_and_persisted():
    client = TestClient(app)
    response = client.post("/api/v1/sessions/anonymous", json={
        "name": "Baseline recipient", "caregiver_name": "Baseline caregiver",
    })
    assert response.status_code == 201, response.text
    data = response.json()
    headers = {"Authorization": "Bearer " + data["access_token"]}
    payload = {
        "workflow": "daily_care", "task_key": "record_daily_update",
        "baseline_seconds": 180, "baseline_method": "timed_observation",
        "sample_count": 3,
    }
    denied = client.post("/api/v1/caregiver/adaptation/duration-baselines", headers=headers, json=payload)
    assert denied.status_code == 403
    with Session() as db:
        db.add(ConsentRecord(
            id=str(uuid.uuid4()), person_id=data["person"]["id"],
            caregiver_id=data["caregiver"]["id"],
            medical_disclaimer_acknowledged=True, privacy_model_acknowledged=True,
            multi_caregiver_acknowledged=True, no_advertising_acknowledged=True,
            data_improvement_consent=True, accepted_at=datetime.now(timezone.utc),
        ))
        db.commit()
    saved = client.post("/api/v1/caregiver/adaptation/duration-baselines", headers=headers, json=payload)
    assert saved.status_code == 201, saved.text
    now = datetime.now(timezone.utc)
    pre_change_events = []
    for index, seconds in enumerate((90, 95, 100)):
        task_instance = "baseline-version-instance-" + str(index).zfill(4)
        start = now - timedelta(minutes=30 - index * 4)
        for event_name, suffix, at in (
            ("workflow_started", "start", start),
            ("workflow_completed", "complete", start + timedelta(seconds=seconds)),
        ):
            pre_change_events.append({
                "idempotency_key": "baseline-version-" + str(index) + "-" + suffix,
                "event_name": event_name,
                "workflow": "daily_care",
                "outcome": "success" if suffix == "complete" else "neutral",
                "properties": {"task_key": "record_daily_update", "task_instance_id": task_instance, "adaptation_version": 0},
                "occurred_at": at.isoformat(),
            })
    pre_change_ingested = client.post(
        "/api/v1/learning/usage-events", headers=headers,
        json={"events": pre_change_events},
    )
    assert pre_change_ingested.status_code == 200, pre_change_ingested.text
    pre_change_outcome = client.get("/api/v1/caregiver/adaptation/outcomes", headers=headers)
    assert pre_change_outcome.status_code == 200, pre_change_outcome.text
    assert pre_change_outcome.json()["duration_comparisons"] == []

    cross_version_start_at = datetime.now(timezone.utc)
    cross_version_start = client.post(
        "/api/v1/learning/usage-events", headers=headers,
        json={"events": [{
            "idempotency_key": "cross-version-task-start-0001",
            "event_name": "workflow_started",
            "workflow": "daily_care",
            "outcome": "neutral",
            "properties": {
                "task_key": "record_daily_update",
                "task_instance_id": "cross-version-instance-0001",
                "adaptation_version": 0,
            },
            "occurred_at": cross_version_start_at.isoformat(),
        }]},
    )
    assert cross_version_start.status_code == 200, cross_version_start.text

    adapted = client.put(
        "/api/v1/caregiver/adaptation",
        headers=headers,
        json={
            "expected_version": 0,
            "preferences": {"communication_style": "concise"},
        },
    )
    assert adapted.status_code == 200, adapted.text
    assert adapted.json()["version"] == 1
    forged_version = client.post(
        "/api/v1/learning/usage-events",
        headers=headers,
        json={"events": [{
            "idempotency_key": "forged-adaptation-version-0001",
            "event_name": "workflow_started",
            "workflow": "daily_care",
            "outcome": "neutral",
            "properties": {
                "task_key": "record_daily_update",
                "task_instance_id": "forged-instance-0001",
                "adaptation_version": 0,
            },
            "occurred_at": datetime.now(timezone.utc).isoformat(),
        }]},
    )
    assert forged_version.status_code == 422
    terminal_version_time = datetime.now(timezone.utc) + timedelta(seconds=1)
    forged_terminal_version = client.post(
        "/api/v1/learning/usage-events", headers=headers,
        json={"events": [{
            "idempotency_key": "cross-version-task-forged-terminal-0001",
            "event_name": "workflow_completed",
            "workflow": "daily_care",
            "outcome": "success",
            "properties": {
                "task_key": "record_daily_update",
                "task_instance_id": "cross-version-instance-0001",
                "adaptation_version": 1,
            },
            "occurred_at": terminal_version_time.isoformat(),
        }]},
    )
    assert forged_terminal_version.status_code == 422
    cross_version_completion = client.post(
        "/api/v1/learning/usage-events", headers=headers,
        json={"events": [{
            "idempotency_key": "cross-version-task-complete-0001",
            "event_name": "workflow_completed",
            "workflow": "daily_care",
            "outcome": "success",
            "properties": {
                "task_key": "record_daily_update",
                "task_instance_id": "cross-version-instance-0001",
                "adaptation_version": 0,
            },
            "occurred_at": terminal_version_time.isoformat(),
        }]},
    )
    assert cross_version_completion.status_code == 200, cross_version_completion.text
    with Session() as db:
        completed_event = db.query(ProductUsageEvent).filter_by(
            person_id=data["person"]["id"],
            caregiver_id=data["caregiver"]["id"],
            idempotency_key="cross-version-task-complete-0001",
        ).one()
        assert completed_event.properties["adaptation_version"] == 0
    now = datetime.now(timezone.utc)
    measured_events = []
    for index, seconds in enumerate((120, 100, 110)):
        task_instance = "baseline-instance-" + str(index).zfill(4)
        start = now + timedelta(seconds=index * 50)
        for event_name, suffix, at in (
            ("workflow_started", "start", start),
            ("workflow_completed", "complete", start + timedelta(seconds=seconds)),
        ):
            measured_events.append({
                "idempotency_key": "baseline-" + str(index) + "-" + suffix + "-event",
                "event_name": event_name,
                "workflow": "daily_care",
                "outcome": "success" if suffix == "complete" else "neutral",
                "properties": {"task_key": "record_daily_update", "task_instance_id": task_instance, "adaptation_version": 1},
                "occurred_at": at.isoformat(),
            })
    ingested = client.post(
        "/api/v1/learning/usage-events", headers=headers,
        json={"events": list(reversed(measured_events))},
    )
    assert ingested.status_code == 200, ingested.text
    assert ingested.json()["accepted"] == 6
    outcome = client.get("/api/v1/caregiver/adaptation/outcomes", headers=headers)
    assert outcome.status_code == 200, outcome.text
    comparison = outcome.json()["duration_comparisons"][0]
    assert comparison["observed_median_seconds"] == 110
    assert comparison["observed_sample_count"] == 3
    assert comparison["adaptation_version"] == 1
    assert comparison["baseline_adaptation_version"] == 0
    assert comparison["difference_seconds"] == 70
    listed = client.get("/api/v1/caregiver/adaptation/duration-baselines", headers=headers)
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"][0]["baseline_seconds"] == 180


def test_capacity_check_in_dismissal_uses_server_owned_escalating_cooldown():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Dismissal recipient", "caregiver_name": "Dismissal caregiver"},
    )
    assert created.status_code == 201, created.text
    headers = {"Authorization": f"Bearer {created.json()['access_token']}"}
    cooldowns = []
    for _ in range(3):
        response = client.post(
            "/api/v1/caregiver/adaptation/events",
            headers=headers,
            json={
                "event_type": "capacity_check_in_dismissed",
                "source": "caregiver_report",
                "event_data": {"cooldown_days": 7},
            },
        )
        assert response.status_code == 201, response.text
        history = client.get(
            "/api/v1/caregiver/adaptation/events?event_type=capacity_check_in_dismissed",
            headers=headers,
        )
        assert history.status_code == 200, history.text
        item = next(row for row in history.json()["items"] if row["id"] == response.json()["id"])
        cooldowns.append(item["event_data"]["cooldown_until"])
    from datetime import datetime, timedelta, timezone
    parsed = [datetime.fromisoformat(value) for value in cooldowns]
    assert timedelta(days=6, hours=23) < parsed[0] - datetime.now(timezone.utc) < timedelta(days=7, minutes=1)
    assert timedelta(days=6, hours=23) < parsed[1] - datetime.now(timezone.utc) < timedelta(days=7, minutes=1)
    assert timedelta(days=29, hours=23) < parsed[2] - datetime.now(timezone.utc) < timedelta(days=30, minutes=1)


def test_caregiver_capacity_reports_are_private_correctable_and_withdrawable():
    client = TestClient(app)
    first_created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Capacity recipient one", "caregiver_name": "Capacity caregiver one"},
    )
    second_created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Capacity recipient two", "caregiver_name": "Capacity caregiver two"},
    )
    assert first_created.status_code == second_created.status_code == 201
    first_headers = {"Authorization": f"Bearer {first_created.json()['access_token']}"}
    second_headers = {"Authorization": f"Bearer {second_created.json()['access_token']}"}

    report = client.post(
        "/api/v1/caregiver/adaptation/events",
        headers=first_headers,
        json={
            "event_type": "capacity_check_in",
            "source": "caregiver_report",
            "event_data": {
                "capacity": "unknown",
                "emotional_exhaustion": "high",
                "sleep": "severely_disrupted",
                "respite_need": "needed",
            },
        },
    )
    assert report.status_code == 201, report.text
    report_id = report.json()["id"]

    first_session = first_created.json()
    responsibility = client.post(
        "/api/v1/caregiver-responsibilities",
        headers=first_headers,
        json={
            "person_id": first_session["person"]["id"],
            "caregiver_id": first_session["caregiver"]["id"],
            "responsibility_type": "Daily medication support",
            "scope": "Caregiver-reported schedule",
            "effective_start": datetime.now(timezone.utc).isoformat(),
            "status": "active",
            "acceptance_status": "explicit",
            "assignment_source": "caregiver_self_reported",
            "is_joint": False,
        },
    )
    assert responsibility.status_code == 200, responsibility.text
    responsibility_id = responsibility.json()["id"]
    time_estimate = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates",
        headers=first_headers,
        json={
            "estimated_minutes_per_occurrence": 20,
            "estimated_occurrences_per_week": 7,
            "supervision_hours_per_week": 4,
            "timezone": "America/Chicago",
        },
    )
    assert time_estimate.status_code == 201, time_estimate.text
    assert time_estimate.json()["estimated_weekly_minutes"] == 140
    assert time_estimate.json()["supervision_hours_per_week"] == 4
    assert time_estimate.json()["allocation_percent"] == 100
    assert time_estimate.json()["allocated_weekly_minutes"] == 140

    second_joint_token = "joint-caregiver-" + uuid.uuid4().hex
    second_joint_caregiver_id = str(uuid.uuid4())
    second_joint_profile_id = str(uuid.uuid4())
    second_joint_session_id = str(uuid.uuid4())
    second_joint_db = Session()
    try:
        second_joint_db.add(Caregiver(
            id=second_joint_caregiver_id,
            name="Second joint caregiver",
            relationship="Family member",
            person_id=first_session["person"]["id"],
        ))
        second_joint_db.flush()
        second_joint_db.add(CaregiverProfile(
            id=second_joint_profile_id,
            person_id=first_session["person"]["id"],
            session_caregiver_id=second_joint_caregiver_id,
            name="Second joint caregiver",
            relationship="Family member",
        ))
        second_joint_db.add(CaregiverAccessGrant(
            id=str(uuid.uuid4()),
            person_id=first_session["person"]["id"],
            caregiver_id=second_joint_caregiver_id,
            caregiver_profile_id=second_joint_profile_id,
            role="family",
            access_scope="full_record",
            status="active",
            can_manage_members=False,
            permissions=["view_lcr", "manage_responsibilities"],
        ))
        second_joint_db.add(AnonymousSession(
            id=second_joint_session_id,
            person_id=first_session["person"]["id"],
            caregiver_id=second_joint_caregiver_id,
            token_hash=hashlib.sha256(second_joint_token.encode("utf-8")).hexdigest(),
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        ))
        second_joint_db.commit()
    finally:
        second_joint_db.close()
    second_joint_headers = {"Authorization": f"Bearer {second_joint_token}"}

    joint_responsibility = client.post(
        "/api/v1/caregiver-responsibilities",
        headers=first_headers,
        json={
            "person_id": first_session["person"]["id"],
            "caregiver_id": first_session["caregiver"]["id"],
            "responsibility_type": "Shared evening supervision",
            "scope": "Shared with another caregiver",
            "effective_start": datetime.now(timezone.utc).isoformat(),
            "status": "joint",
            "acceptance_status": "explicit",
            "assignment_source": "caregiver_self_reported",
            "is_joint": True,
            "joint_with_caregiver_id": second_joint_profile_id,
        },
    )
    assert joint_responsibility.status_code == 200, joint_responsibility.text
    joint_id = joint_responsibility.json()["id"]
    missing_joint_allocation = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{joint_id}/time-estimates",
        headers=first_headers,
        json={
            "estimated_minutes_per_occurrence": 30,
            "estimated_occurrences_per_week": 7,
            "timezone": "America/Chicago",
        },
    )
    assert missing_joint_allocation.status_code == 422
    joint_estimate = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{joint_id}/time-estimates",
        headers=first_headers,
        json={
            "estimated_minutes_per_occurrence": 30,
            "estimated_occurrences_per_week": 7,
            "allocation_percent": 40,
            "timezone": "America/Chicago",
        },
    )
    assert joint_estimate.status_code == 201, joint_estimate.text
    assert joint_estimate.json()["estimated_weekly_minutes"] == 210
    assert joint_estimate.json()["allocated_weekly_minutes"] == 84

    second_joint_estimate = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{joint_id}/time-estimates",
        headers=second_joint_headers,
        json={
            "estimated_minutes_per_occurrence": 30,
            "estimated_occurrences_per_week": 7,
            "allocation_percent": 60,
            "timezone": "America/Chicago",
        },
    )
    assert second_joint_estimate.status_code == 201, second_joint_estimate.text
    assert second_joint_estimate.json()["allocated_weekly_minutes"] == 126
    second_joint_items = client.get(
        "/api/v1/caregiver/adaptation/responsibility-time-estimates",
        headers=second_joint_headers,
    )
    assert second_joint_items.status_code == 200, second_joint_items.text
    second_joint_item = next(row for row in second_joint_items.json()["items"] if row["responsibility_id"] == joint_id)
    assert second_joint_item["estimate"]["allocation_percent"] == 60
    second_joint_capacity = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence",
        headers=second_joint_headers,
    )
    assert second_joint_capacity.status_code == 200, second_joint_capacity.text
    second_joint_load = second_joint_capacity.json()["care_coordination"]["authenticated_caregiver_responsibilities"]
    assert second_joint_load["joint_assignments"] == 1
    assert second_joint_load["known_task_weekly_minutes"] == 126
    itemized = client.get(
        "/api/v1/caregiver/adaptation/responsibility-time-estimates",
        headers=first_headers,
    )
    assert itemized.status_code == 200, itemized.text
    item = next(row for row in itemized.json()["items"] if row["responsibility_id"] == responsibility_id)
    assert item["estimate_status"] == "reported"
    assert item["estimate"]["estimated_weekly_minutes"] == 140
    assert item["estimate"]["supervision_hours_per_week"] == 4
    assert item["joint_allocation"] == "not_applicable"
    with pytest.raises(DBAPIError):
        with engine.begin() as connection:
            connection.execute(
                text(
                    "SELECT set_config('app.current_person_id', :person_id, true), "
                    "set_config('app.current_caregiver_id', :caregiver_id, true)"
                ),
                {"person_id": first_session["person"]["id"], "caregiver_id": first_session["caregiver"]["id"]},
            )
            connection.execute(
                text("UPDATE caregiver_responsibility_time_estimates SET provenance = 'tampered' WHERE id = :id"),
                {"id": time_estimate.json()["id"]},
            )
    estimate_assessment = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence", headers=first_headers,
    )
    assert estimate_assessment.status_code == 200, estimate_assessment.text
    estimate_load = estimate_assessment.json()["care_coordination"]["authenticated_caregiver_responsibilities"]
    assert estimate_load["estimated_responsibilities"] == 2
    assert estimate_load["known_task_weekly_minutes"] == 224
    assert estimate_load["known_supervision_hours_weekly"] == 4
    demand_reconciliation = estimate_assessment.json()["care_demand_reconciliation"]
    assert demand_reconciliation["scope"] == "caregiver_scoped_reports_plus_person_level_coordination"
    assert demand_reconciliation["explicitly_accepted_responsibilities"] == 2
    assert demand_reconciliation["potential_mismatch"] is True

    cross_scope_estimate = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates",
        headers=second_headers,
        json={
            "estimated_minutes_per_occurrence": 30,
            "estimated_occurrences_per_week": 5,
            "timezone": "America/Chicago",
        },
    )
    assert cross_scope_estimate.status_code == 404
    second_caregiver_estimates = client.get(
        "/api/v1/caregiver/adaptation/responsibility-time-estimates",
        headers=second_headers,
    )
    assert second_caregiver_estimates.status_code == 200, second_caregiver_estimates.text
    assert second_caregiver_estimates.json()["items"] == []

    withdrawn_estimate = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates/withdraw",
        headers=first_headers,
        json={},
    )
    assert withdrawn_estimate.status_code == 201, withdrawn_estimate.text
    duplicate_estimate_withdrawal = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates/withdraw",
        headers=first_headers,
        json={},
    )
    assert duplicate_estimate_withdrawal.status_code == 409
    withdrawn_assessment = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence", headers=first_headers,
    )
    assert withdrawn_assessment.status_code == 200
    withdrawn_load = withdrawn_assessment.json()["care_coordination"]["authenticated_caregiver_responsibilities"]
    assert withdrawn_load["estimated_responsibilities"] == 0
    assert withdrawn_load["unquantified_responsibilities"] == 1
    withdrawn_itemized = client.get(
        "/api/v1/caregiver/adaptation/responsibility-time-estimates",
        headers=first_headers,
    )
    assert withdrawn_itemized.status_code == 200, withdrawn_itemized.text
    withdrawn_item = next(row for row in withdrawn_itemized.json()["items"] if row["responsibility_id"] == responsibility_id)
    assert withdrawn_item["estimate_status"] == "withdrawn"
    assert withdrawn_item["estimate"] is None

    non_caregiver_marker = client.post(
        "/api/v1/caregiver/adaptation/events",
        headers=first_headers,
        json={
            "event_type": "capacity_check_in",
            "source": "product_observation",
            "event_data": {
                "capacity": "unknown",
                "report_action": "withdraw",
                "target_event_id": report_id,
            },
        },
    )
    assert non_caregiver_marker.status_code == 422

    first_assessment = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence", headers=first_headers,
    )
    assert first_assessment.status_code == 200, first_assessment.text
    assert first_assessment.json()["state"] == "increasing_strain"
    assert "emotional_exhaustion" in first_assessment.json()["pressure_dimensions"]
    assert "care_coordination" in first_assessment.json()

    cross_scope = client.post(
        "/api/v1/caregiver/adaptation/events",
        headers=second_headers,
        json={
            "event_type": "capacity_check_in",
            "source": "caregiver_report",
            "event_data": {
                "capacity": "unknown",
                "report_action": "withdraw",
                "target_event_id": report_id,
            },
        },
    )
    assert cross_scope.status_code == 404
    second_assessment = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence", headers=second_headers,
    )
    assert second_assessment.status_code == 200
    assert second_assessment.json()["state"] == "insufficient_information"

    correction = client.post(
        "/api/v1/caregiver/adaptation/events",
        headers=first_headers,
        json={
            "event_type": "capacity_check_in",
            "source": "caregiver_report",
            "event_data": {
                "capacity": "unknown",
                "report_action": "correct",
                "target_event_id": report_id,
                "emotional_exhaustion": "none",
                "sleep": "adequate",
                "respite_need": "not_needed",
            },
        },
    )
    assert correction.status_code == 201, correction.text
    corrected_assessment = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence", headers=first_headers,
    )
    assert corrected_assessment.status_code == 200
    assert corrected_assessment.json()["state"] == "no_current_pressure_reported"

    duplicate_correction = client.post(
        "/api/v1/caregiver/adaptation/events",
        headers=first_headers,
        json={
            "event_type": "capacity_check_in",
            "source": "caregiver_report",
            "event_data": {
                "capacity": "unknown",
                "report_action": "correct",
                "target_event_id": report_id,
                "emotional_exhaustion": "high",
            },
        },
    )
    assert duplicate_correction.status_code == 409

    withdrawal = client.post(
        "/api/v1/caregiver/adaptation/events",
        headers=first_headers,
        json={
            "event_type": "capacity_check_in",
            "source": "caregiver_report",
            "event_data": {
                "capacity": "unknown",
                "report_action": "withdraw",
                # The server resolves this correction back to the root report.
                "target_event_id": correction.json()["id"],
            },
        },
    )
    assert withdrawal.status_code == 201, withdrawal.text
    withdrawn_history = client.get("/api/v1/caregiver/adaptation/events", headers=first_headers)
    withdrawal_marker = next(
        item for item in withdrawn_history.json()["items"]
        if item["id"] == withdrawal.json()["id"]
    )
    assert withdrawal_marker["event_data"]["target_event_id"] == report_id
    withdrawn_assessment = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence", headers=first_headers,
    )
    assert withdrawn_assessment.status_code == 200
    assert withdrawn_assessment.json()["state"] == "insufficient_information"

    history = client.get("/api/v1/caregiver/adaptation/events", headers=first_headers)
    assert history.status_code == 200
    assert {item["id"] for item in history.json()["items"]} >= {
        report_id, correction.json()["id"], withdrawal.json()["id"],
    }

    # Dedicated capacity history must not be crowded out by unrelated adaptation
    # feedback and must retain the bounded correction chain needed by the UI.
    client.post(
        "/api/v1/caregiver/adaptation/events",
        headers=first_headers,
        json={
            "event_type": "adaptation_feedback",
            "source": "caregiver_report",
            "event_data": {"usefulness": "helpful"},
        },
    )
    capacity_history = client.get(
        "/api/v1/caregiver/adaptation/events?limit=250&event_type=capacity_check_in",
        headers=first_headers,
    )
    assert capacity_history.status_code == 200, capacity_history.text
    assert capacity_history.json()["items"]
    assert all(item["event_type"] == "capacity_check_in" for item in capacity_history.json()["items"])
    invalid_filter = client.get(
        "/api/v1/caregiver/adaptation/events?event_type=unknown_event",
        headers=first_headers,
    )
    assert invalid_filter.status_code == 422



def test_joint_responsibility_time_is_allocated_only_from_explicit_personal_share():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Joint workload recipient", "caregiver_name": "Joint workload caregiver"},
    )
    assert created.status_code == 201, created.text
    session = created.json()
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    responsibility = client.post(
        "/api/v1/caregiver-responsibilities",
        headers=headers,
        json={
            "person_id": session["person"]["id"],
            "caregiver_id": session["caregiver"]["id"],
            "responsibility_type": "Joint daily supervision",
            "scope": "Shared daily supervision",
            "effective_start": datetime.now(timezone.utc).isoformat(),
            "status": "joint",
            "acceptance_status": "explicit",
            "assignment_source": "caregiver_self_reported",
            "is_joint": True,
        },
    )
    assert responsibility.status_code == 200, responsibility.text
    responsibility_id = responsibility.json()["id"]
    endpoint = f"/api/v1/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates"
    missing_share = client.post(
        endpoint,
        headers=headers,
        json={
            "estimated_minutes_per_occurrence": 40,
            "estimated_occurrences_per_week": 7,
            "timezone": "America/Chicago",
        },
    )
    assert missing_share.status_code == 422
    future_estimate = client.post(
        endpoint,
        headers=headers,
        json={
            "estimated_minutes_per_occurrence": 40,
            "estimated_occurrences_per_week": 7,
            "allocation_percent": 50,
            "timezone": "America/Chicago",
            "effective_from": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        },
    )
    assert future_estimate.status_code == 422

    saved = client.post(
        endpoint,
        headers=headers,
        json={
            "estimated_minutes_per_occurrence": 40,
            "estimated_occurrences_per_week": 7,
            "allocation_percent": 50,
            "timezone": "America/Chicago",
        },
    )
    assert saved.status_code == 201, saved.text
    assert saved.json()["estimated_weekly_minutes"] == 280
    assert saved.json()["allocation_percent"] == 50
    assert saved.json()["allocated_weekly_minutes"] == 140

    itemized = client.get(
        "/api/v1/caregiver/adaptation/responsibility-time-estimates",
        headers=headers,
    )
    assert itemized.status_code == 200, itemized.text
    item = next(row for row in itemized.json()["items"] if row["responsibility_id"] == responsibility_id)
    assert item["joint_allocation"] == "reported"
    assert item["estimate"]["allocation_percent"] == 50
    assert item["estimate"]["allocated_weekly_minutes"] == 140

    assessment = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence",
        headers=headers,
    )
    assert assessment.status_code == 200, assessment.text
    workload = assessment.json()["care_coordination"]["authenticated_caregiver_responsibilities"]
    assert workload["known_task_weekly_minutes"] == 140
    assert workload["task_time_estimated_responsibilities"] == 1


def test_stale_responsibility_time_estimates_are_visible_but_excluded_from_current_totals():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Stale estimate recipient", "caregiver_name": "Stale estimate caregiver"},
    )
    assert created.status_code == 201, created.text
    session = created.json()
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    responsibility = client.post(
        "/api/v1/caregiver-responsibilities",
        headers=headers,
        json={
            "person_id": session["person"]["id"],
            "caregiver_id": session["caregiver"]["id"],
            "responsibility_type": "Daily care",
            "scope": "Daily care",
            "effective_start": (datetime.now(timezone.utc) - timedelta(days=60)).isoformat(),
            "status": "active",
            "acceptance_status": "explicit",
            "assignment_source": "caregiver_self_reported",
            "is_joint": False,
        },
    )
    assert responsibility.status_code == 200, responsibility.text
    estimate = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{responsibility.json()['id']}/time-estimates",
        headers=headers,
        json={
            "estimated_minutes_per_occurrence": 30,
            "estimated_occurrences_per_week": 7,
            "timezone": "America/Chicago",
            "effective_from": (datetime.now(timezone.utc) - timedelta(days=46)).isoformat(),
        },
    )
    assert estimate.status_code == 201, estimate.text
    listed = client.get(
        "/api/v1/caregiver/adaptation/responsibility-time-estimates",
        headers=headers,
    )
    item = next(row for row in listed.json()["items"] if row["responsibility_id"] == responsibility.json()["id"])
    assert item["estimate_status"] == "stale"
    assessment = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence",
        headers=headers,
    )
    workload = assessment.json()["care_coordination"]["authenticated_caregiver_responsibilities"]
    assert workload["known_task_weekly_minutes"] is None
    assert workload["stale_time_estimates"] == 1
    assert workload["task_time_unquantified_responsibilities"] == 1


def test_joint_responsibility_partner_can_report_and_withdraw_own_share():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Joint partner recipient", "caregiver_name": "Joint partner caregiver"},
    )
    assert created.status_code == 201, created.text
    session = created.json()
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    owner_profile_id = str(uuid.uuid4())
    responsibility_id = str(uuid.uuid4())
    with Session() as db:
        db.execute(text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true)"
        ), {"person_id": session["person"]["id"], "caregiver_id": session["caregiver"]["id"]})
        db.add(CaregiverProfile(
            id=owner_profile_id,
            person_id=session["person"]["id"],
            session_caregiver_id=None,
            name="Other family caregiver",
            relationship="family",
        ))
        db.flush()
        db.add(CaregiverResponsibility(
            id=responsibility_id,
            person_id=session["person"]["id"],
            caregiver_id=owner_profile_id,
            responsibility_type="Shared evening supervision",
            scope="Shared evening supervision",
            effective_start=datetime.now(timezone.utc),
            status=ResponsibilityStatus.JOINT,
            acceptance_status=ResponsibilityAcceptanceStatus.EXPLICIT,
            assignment_source="caregiver_self_reported",
            is_joint=True,
            joint_with_caregiver_id=session["caregiver"]["profile_id"],
        ))
        db.commit()

    endpoint = f"/api/v1/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates"
    saved = client.post(
        endpoint,
        headers=headers,
        json={
            "estimated_minutes_per_occurrence": 60,
            "estimated_occurrences_per_week": 5,
            "allocation_percent": 35,
            "timezone": "America/Chicago",
        },
    )
    assert saved.status_code == 201, saved.text
    assert saved.json()["allocated_weekly_minutes"] == 105

    listed = client.get(
        "/api/v1/caregiver/adaptation/responsibility-time-estimates",
        headers=headers,
    )
    assert listed.status_code == 200, listed.text
    item = next(row for row in listed.json()["items"] if row["responsibility_id"] == responsibility_id)
    assert item["joint_allocation"] == "reported"
    assert item["estimate"]["allocation_percent"] == 35

    withdrawn = client.post(
        endpoint + "/withdraw",
        headers=headers,
        json={},
    )
    assert withdrawn.status_code == 201, withdrawn.text
    listed_after_withdrawal = client.get(
        "/api/v1/caregiver/adaptation/responsibility-time-estimates",
        headers=headers,
    )
    item_after_withdrawal = next(
        row for row in listed_after_withdrawal.json()["items"]
        if row["responsibility_id"] == responsibility_id
    )
    assert item_after_withdrawal["estimate_status"] == "withdrawn"


def test_respite_request_is_structured_private_and_unconfirmed_until_recipient_accepts():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Respite recipient", "caregiver_name": "Respite requester"},
    )
    assert created.status_code == 201, created.text
    session = created.json()
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    target_caregiver_id = str(uuid.uuid4())
    target_profile_id = str(uuid.uuid4())
    with Session() as db:
        db.execute(text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true)"
        ), {"person_id": session["person"]["id"], "caregiver_id": session["caregiver"]["id"]})
        db.add(Caregiver(
            id=target_caregiver_id,
            person_id=session["person"]["id"],
            name="Backup caregiver",
            relationship="family",
            timezone="America/Chicago",
        ))
        db.flush()
        db.add(CaregiverProfile(
            id=target_profile_id,
            person_id=session["person"]["id"],
            session_caregiver_id=target_caregiver_id,
            name="Backup caregiver",
            relationship="family",
        ))
        db.flush()
        db.add(CaregiverAccessGrant(
            id=str(uuid.uuid4()),
            person_id=session["person"]["id"],
            caregiver_id=target_caregiver_id,
            caregiver_profile_id=target_profile_id,
            role="family",
            access_scope="full_record",
            status="active",
            can_manage_members=False,
            permissions=["view_lcr", "manage_handoffs"],
            granted_by_caregiver_id=session["caregiver"]["id"],
        ))
        db.commit()

    effective_time = datetime.now(timezone.utc) - timedelta(minutes=1)
    request_payload = {
        "caregiver_profile_id": target_profile_id,
        "support_scope": "night_supervision",
        "planned_duration_hours": 8,
        "effective_time": effective_time.isoformat(),
    }
    requested = client.post("/api/v1/caregiver/adaptation/respite-requests", headers=headers, json=request_payload)
    assert requested.status_code == 201, requested.text
    assert requested.json()["handoff_kind"] == "respite"
    assert requested.json()["support_scope"] == "night_supervision"
    assert requested.json()["planned_duration_hours"] == 8
    assert requested.json()["acceptance_status"] == "unconfirmed"
    assert "person_id" not in requested.json()
    assert "from_caregiver_id" not in requested.json()

    # A second request that overlaps the first pending commitment must be
    # rejected. Pending is deliberately reserved so two families cannot both
    # rely on the same caregiver's unconfirmed availability.
    overlapping_request = client.post(
        "/api/v1/caregiver/adaptation/respite-requests",
        headers=headers,
        json=request_payload,
    )
    assert overlapping_request.status_code == 409, overlapping_request.text
    conflict = overlapping_request.json()["detail"]
    assert conflict["code"] == "respite_availability_conflict"
    assert conflict["availability_verified"] is False
    assert requested.json()["id"] in conflict["conflicting_request_ids"]

    expired_handoff_id = str(uuid.uuid4())
    failed_handoff_id = str(uuid.uuid4())
    with Session() as db:
        db.execute(text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true)"
        ), {"person_id": session["person"]["id"], "caregiver_id": session["caregiver"]["id"]})
        db.add(CaregiverHandoff(
            id=expired_handoff_id,
            person_id=session["person"]["id"],
            from_caregiver_id=session["caregiver"]["profile_id"],
            to_caregiver_id=target_profile_id,
            responsibility_type="respite_support",
            handoff_kind="respite",
            support_scope="night_supervision",
            planned_duration_hours=2,
            scope="night_supervision",
            effective_time=datetime.now(timezone.utc) - timedelta(hours=3),
            context="Caregiver-requested temporary respite support. Acceptance is required before treating this as planned coverage.",
            provenance="caregiver_capacity_respite_request",
            timestamp=datetime.now(timezone.utc),
            acceptance_status=HandoffAcceptanceStatus.UNCONFIRMED,
        ))
        db.add(CaregiverHandoff(
            id=str(uuid.uuid4()),
            person_id=session["person"]["id"],
            from_caregiver_id=session["caregiver"]["profile_id"],
            to_caregiver_id=target_profile_id,
            responsibility_type="respite_support",
            handoff_kind="respite",
            support_scope="daily_care",
            planned_duration_hours=2,
            scope="daily_care",
            effective_time=datetime.now(timezone.utc) - timedelta(hours=4),
            context="Caregiver-requested temporary respite support. Acceptance is required before treating this as planned coverage.",
            provenance="caregiver_capacity_respite_request",
            timestamp=datetime.now(timezone.utc),
            acceptance_status=HandoffAcceptanceStatus.REJECTED,
        ))
        db.add(CaregiverHandoff(
            id=failed_handoff_id,
            person_id=session["person"]["id"],
            from_caregiver_id=session["caregiver"]["profile_id"],
            to_caregiver_id=target_profile_id,
            responsibility_type="respite_support",
            handoff_kind="respite",
            support_scope="personal_care",
            planned_duration_hours=3,
            scope="personal_care",
            effective_time=datetime.now(timezone.utc) - timedelta(hours=5),
            context="Caregiver-requested temporary respite support.",
            provenance="caregiver_capacity_respite_request",
            timestamp=datetime.now(timezone.utc),
            acceptance_status=HandoffAcceptanceStatus.FAILED,
            failure_reason="Recipient reports the replacement caregiver did not arrive.",
            failed_by_caregiver_id=target_profile_id,
            failed_at=datetime.now(timezone.utc),
        ))
        db.commit()

    coordination = client.get(
        "/api/v1/caregiver/adaptation/appointment-coverage/coordination",
        headers=headers,
    )
    assert coordination.status_code == 200, coordination.text
    respite = next(row for row in coordination.json()["respite_requests"] if row["id"] == requested.json()["id"])
    assert respite["direction"] == "outgoing"
    assert respite["status"] == "unconfirmed"
    assert respite["planned_duration_hours"] == 8
    assert respite["can_respond"] is False
    assert respite["is_completed"] is False
    expired_respite = next(row for row in coordination.json()["respite_requests"] if row["id"] == expired_handoff_id)
    assert expired_respite["is_expired"] is True
    assert expired_respite["can_respond"] is False
    declined_respite = next(
        row for row in coordination.json()["respite_requests"]
        if row["status"] == "rejected"
    )
    assert declined_respite["is_expired"] is False
    failed_respite = next(
        row for row in coordination.json()["respite_requests"]
        if row["id"] == failed_handoff_id
    )
    assert failed_respite["status"] == "failed"
    assert failed_respite["outcome"] == "recipient_reported_not_delivered"
    assert failed_respite["failure_reason"] == "Recipient reports the replacement caregiver did not arrive."
    assert failed_respite["is_completed"] is False
    assert failed_respite["failed_by_current_caregiver"] is False
    capacity = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence",
        headers=headers,
    )
    assert capacity.status_code == 200, capacity.text
    care_coordination = capacity.json()["care_coordination"]
    assert care_coordination["respite_support"]["outgoing_pending"] == 1
    assert care_coordination["respite_support"]["expired_uncompleted"] == 1
    assert care_coordination["respite_support"]["declined"] == 1
    assert care_coordination["handoffs"]["pending_outgoing"] == 0
    assert capacity.json()["care_demand_reconciliation"]["respite_support"]["outgoing_pending"] == 1

    with Session() as db:
        db.execute(text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true)"
        ), {"person_id": session["person"]["id"], "caregiver_id": target_caregiver_id})
        service = CaregiverIntelligenceService(db)
        accepted = service.accept_handoff(
            requested.json()["id"],
            person_id=session["person"]["id"],
            accepting_caregiver_id=target_profile_id,
        )
        assert accepted is not None
        assert accepted.acceptance_status == HandoffAcceptanceStatus.ACCEPTED
        completed = service.complete_handoff(
            requested.json()["id"],
            "The assigned caregiver reports the planned respite support was provided.",
            person_id=session["person"]["id"],
            completing_caregiver_id=target_profile_id,
            completing_session_caregiver_id=target_caregiver_id,
        )
        assert completed is not None
        assert completed.is_completed is True
    completed_coordination = client.get(
        "/api/v1/caregiver/adaptation/appointment-coverage/coordination",
        headers=headers,
    )
    completed_respite = next(
        row for row in completed_coordination.json()["respite_requests"]
        if row["id"] == requested.json()["id"]
    )
    assert completed_respite["is_completed"] is True
    completed_capacity = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence",
        headers=headers,
    )
    assert completed_capacity.json()["care_coordination"]["respite_support"]["outgoing_completed_reported"] == 1

    self_request = client.post(
        "/api/v1/caregiver/adaptation/respite-requests",
        headers=headers,
        json={
            **request_payload,
            "caregiver_profile_id": session["caregiver"]["profile_id"],
        },
    )
    assert self_request.status_code == 422

    past_request = client.post(
        "/api/v1/caregiver/adaptation/respite-requests",
        headers=headers,
        json={
            **request_payload,
            "effective_time": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        },
    )
    assert past_request.status_code == 422

    with Session() as db:
        db.execute(text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true)"
        ), {"person_id": session["person"]["id"], "caregiver_id": session["caregiver"]["id"]})
        target_grant = db.query(CaregiverAccessGrant).filter(
            CaregiverAccessGrant.person_id == session["person"]["id"],
            CaregiverAccessGrant.caregiver_id == target_caregiver_id,
        ).first()
        target_grant.permissions = ["view_lcr"]
        db.commit()
    target_without_handoff_permission = client.post(
        "/api/v1/caregiver/adaptation/respite-requests",
        headers=headers,
        json=request_payload,
    )
    assert target_without_handoff_permission.status_code == 404


def test_appointment_coverage_requires_explicit_proposal_and_caregiver_acceptance():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Appointment coverage recipient", "caregiver_name": "Appointment caregiver"},
    )
    assert created.status_code == 201, created.text
    session = created.json()
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    appointment = client.post(
        "/api/v1/appointments",
        headers=headers,
        json={
            "person_id": session["person"]["id"],
            "title": "Specialist visit",
            "scheduled_at": None,
            "created_by_caregiver_id": session["caregiver"]["id"],
        },
    )
    assert appointment.status_code == 200, appointment.text
    appointment_id = appointment.json()["id"]
    assert appointment.json()["status"] == "date_unknown"
    before_assignment = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence", headers=headers,
    )
    assert before_assignment.status_code == 200, before_assignment.text
    assert before_assignment.json()["care_coordination"]["appointment_coverage"]["in_scope"] == 0
    coordination_before = client.get(
        "/api/v1/caregiver/adaptation/appointment-coverage/coordination",
        headers=headers,
    )
    assert coordination_before.status_code == 200, coordination_before.text
    appointment_before = next(row for row in coordination_before.json()["items"] if row["appointment_id"] == appointment_id)
    assert appointment_before["coverage_status"] == "no_explicit_coverage_record"
    assert any(option["caregiver_profile_id"] == session["caregiver"]["profile_id"] for option in coordination_before.json()["caregiver_options"])

    future_proposal = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage",
        headers=headers,
        json={
            "caregiver_profile_id": session["caregiver"]["profile_id"],
            "coverage_role": "attend",
            "timezone": "America/Chicago",
            "effective_from": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        },
    )
    assert future_proposal.status_code == 422

    proposed = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage",
        headers=headers,
        json={
            "caregiver_profile_id": session["caregiver"]["profile_id"],
            "coverage_role": "attend",
            "timezone": "America/Chicago",
        },
    )
    assert proposed.status_code == 201, proposed.text
    assert proposed.json()["status"] == "proposed"

    before_acceptance = client.get(
        "/api/v1/caregiver/adaptation/appointment-coverage", headers=headers,
    )
    assert before_acceptance.status_code == 200, before_acceptance.text
    item = next(row for row in before_acceptance.json()["items"] if row["appointment_id"] == appointment_id)
    assert item["status"] == "proposed"
    assert item["scheduled_at"] is None
    pending_capacity = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence", headers=headers,
    )
    assert pending_capacity.status_code == 200
    assert pending_capacity.json()["care_coordination"]["appointment_coverage"]["pending"] == 1
    assert pending_capacity.json()["care_coordination"]["appointment_coverage"]["accepted"] == 0
    pending_demand = pending_capacity.json()["care_demand_reconciliation"]
    assert pending_demand["pending_appointment_coverage"] == 1
    assert pending_demand["unresolved_coverage_signal"] is True
    pending_coordination = client.get(
        "/api/v1/caregiver/adaptation/appointment-coverage/coordination",
        headers=headers,
    )
    pending_item = next(row for row in pending_coordination.json()["items"] if row["appointment_id"] == appointment_id)
    assert pending_item["coverage_status"] == "awaiting_confirmation"
    assert pending_item["coverage_records"][0]["status"] == "proposed"

    accepted = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage/{proposed.json()['id']}/respond",
        headers=headers,
        json={"decision": "accepted", "timezone": "America/Chicago"},
    )
    assert accepted.status_code == 201, accepted.text
    capacity = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence", headers=headers,
    )
    assert capacity.status_code == 200, capacity.text
    appointment_summary = capacity.json()["care_coordination"]["appointment_coverage"]
    assert appointment_summary["accepted"] == 1
    assert appointment_summary["pending"] == 0
    accepted_demand = capacity.json()["care_demand_reconciliation"]
    assert accepted_demand["accepted_appointment_coverage_count_as_demand"] == 1
    assert appointment_summary["appointments_with_unknown_time"] == 1
    accepted_coordination = client.get(
        "/api/v1/caregiver/adaptation/appointment-coverage/coordination",
        headers=headers,
    )
    accepted_item = next(row for row in accepted_coordination.json()["items"] if row["appointment_id"] == appointment_id)
    assert accepted_item["coverage_status"] == "some_coverage_accepted"
    assert accepted_item["coverage_records"][0]["status"] == "accepted"

    transport_proposed = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage",
        headers=headers,
        json={
            "caregiver_profile_id": session["caregiver"]["profile_id"],
            "coverage_role": "transport",
            "timezone": "America/Chicago",
        },
    )
    assert transport_proposed.status_code == 201, transport_proposed.text
    transport_accepted = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage/{transport_proposed.json()['id']}/respond",
        headers=headers,
        json={"decision": "accepted", "timezone": "America/Chicago"},
    )
    assert transport_accepted.status_code == 201, transport_accepted.text
    transport_completed = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage/{transport_accepted.json()['id']}/complete",
        headers=headers,
        json={},
    )
    assert transport_completed.status_code == 201, transport_completed.text
    assert transport_completed.json()["completion_evidence_status"] == "caregiver_reported_not_independently_verified"
    duplicate_completion = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage/{transport_accepted.json()['id']}/complete",
        headers=headers,
        json={},
    )
    assert duplicate_completion.status_code == 409
    completed_coordination = client.get(
        "/api/v1/caregiver/adaptation/appointment-coverage/coordination",
        headers=headers,
    )
    completed_item = next(row for row in completed_coordination.json()["items"] if row["appointment_id"] == appointment_id)
    assert any(row["status"] == "completed" for row in completed_item["coverage_records"])

    future_appointment = client.post(
        "/api/v1/appointments",
        headers=headers,
        json={
            "person_id": session["person"]["id"],
            "title": "Future specialist visit",
            "scheduled_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
            "scheduled_at_timezone": "UTC",
            "created_by_caregiver_id": session["caregiver"]["id"],
        },
    )
    assert future_appointment.status_code == 200, future_appointment.text
    future_appointment_id = future_appointment.json()["id"]
    future_role = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{future_appointment_id}/coverage",
        headers=headers,
        json={
            "caregiver_profile_id": session["caregiver"]["profile_id"],
            "coverage_role": "attend",
            "timezone": "America/Chicago",
        },
    )
    assert future_role.status_code == 201, future_role.text
    future_accepted = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{future_appointment_id}/coverage/{future_role.json()['id']}/respond",
        headers=headers,
        json={"decision": "accepted", "timezone": "America/Chicago"},
    )
    assert future_accepted.status_code == 201, future_accepted.text
    premature_completion = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{future_appointment_id}/coverage/{future_accepted.json()['id']}/complete",
        headers=headers,
        json={},
    )
    assert premature_completion.status_code == 409

    withdrawn = client.post(
        f"/api/v1/caregiver/adaptation/appointments/{appointment_id}/coverage/{accepted.json()['id']}/withdraw",
        headers=headers,
        json={},
    )
    assert withdrawn.status_code == 201, withdrawn.text
    after_withdrawal = client.get(
        "/api/v1/caregiver/adaptation/appointment-coverage", headers=headers,
    )
    assert after_withdrawal.status_code == 200, after_withdrawal.text
    withdrawn_item = next(row for row in after_withdrawal.json()["items"] if row["appointment_id"] == appointment_id)
    assert withdrawn_item["status"] == "withdrawn"

    with pytest.raises(DBAPIError):
        with engine.begin() as connection:
            connection.execute(
                text(
                    "SELECT set_config('app.current_person_id', :person_id, true), "
                    "set_config('app.current_caregiver_id', :caregiver_id, true)"
                ),
                {"person_id": session["person"]["id"], "caregiver_id": session["caregiver"]["id"]},
            )
            connection.execute(
                text("UPDATE caregiver_appointment_coverage_events SET provenance = 'tampered' WHERE id = :id"),
                {"id": proposed.json()["id"]},
            )


def test_joint_responsibility_requires_explicit_personal_time_allocation():
    client = TestClient(app)
    created = client.post(
        "/api/v1/sessions/anonymous",
        json={"name": "Joint workload recipient", "caregiver_name": "Joint workload caregiver"},
    )
    assert created.status_code == 201, created.text
    session = created.json()
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    responsibility = client.post(
        "/api/v1/caregiver-responsibilities",
        headers=headers,
        json={
            "person_id": session["person"]["id"],
            "caregiver_id": session["caregiver"]["id"],
            "responsibility_type": "Shared evening supervision",
            "effective_start": datetime.now(timezone.utc).isoformat(),
            "status": "joint",
            "acceptance_status": "explicit",
            "assignment_source": "caregiver_self_reported",
            "is_joint": True,
        },
    )
    assert responsibility.status_code == 200, responsibility.text
    responsibility_id = responsibility.json()["id"]
    base_payload = {
        "estimated_minutes_per_occurrence": 60,
        "estimated_occurrences_per_week": 7,
        "intensity_level": "high",
        "timezone": "America/Chicago",
    }
    missing_allocation = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates",
        headers=headers,
        json=base_payload,
    )
    assert missing_allocation.status_code == 422
    invalid_intensity = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates",
        headers=headers,
        json={**base_payload, "allocation_percent": 25, "intensity_level": "extreme"},
    )
    assert invalid_intensity.status_code == 422
    invalid_allocation = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates",
        headers=headers,
        json={**base_payload, "allocation_percent": 125},
    )
    assert invalid_allocation.status_code == 422
    allocated = client.post(
        f"/api/v1/caregiver/adaptation/responsibilities/{responsibility_id}/time-estimates",
        headers=headers,
        json={**base_payload, "allocation_percent": 25},
    )
    assert allocated.status_code == 201, allocated.text
    assert allocated.json()["estimated_weekly_minutes"] == 420
    assert allocated.json()["allocation_percent"] == 25
    assert allocated.json()["allocated_weekly_minutes"] == 105
    assert allocated.json()["intensity_level"] == "high"
    itemized = client.get(
        "/api/v1/caregiver/adaptation/responsibility-time-estimates",
        headers=headers,
    )
    assert itemized.status_code == 200, itemized.text
    item = next(row for row in itemized.json()["items"] if row["responsibility_id"] == responsibility_id)
    assert item["joint_allocation"] == "reported"
    assert item["estimate"]["allocated_weekly_minutes"] == 105
    assessment = client.get(
        "/api/v1/caregiver/adaptation/capacity-intelligence",
        headers=headers,
    )
    assert assessment.status_code == 200, assessment.text
    capacity_load = assessment.json()["care_coordination"]["authenticated_caregiver_responsibilities"]
    assert capacity_load["known_task_weekly_minutes"] == 105
    assert capacity_load["reported_intensity_responsibilities"] == 1
    assert capacity_load["reported_intensity_by_level"]["high"] == 1
    assert capacity_load["reported_intensity_weekly_task_minutes_by_level"]["high"] == 105
