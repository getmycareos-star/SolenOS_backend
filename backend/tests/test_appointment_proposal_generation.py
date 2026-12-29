from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import appointment_proposals


class FakeQuery:
    def __init__(self, value):
        self.value = value
        self.filters = []

    def filter(self, *conditions):
        self.filters.extend(conditions)
        return self

    def first(self):
        return self.value

    def order_by(self, *columns):
        return self

    def limit(self, count):
        return self

    def all(self):
        if self.value is None:
            return []
        return self.value if isinstance(self.value, list) else [self.value]


class FakeDB:
    def __init__(self, appointment=None, locations=None, appointments=None):
        self.appointment = appointment
        self.appointments = appointments if appointments is not None else ([appointment] if appointment else [])
        self.locations = locations or []
        self.add_calls = 0
        self.commit_calls = 0

    def query(self, model):
        if model is appointment_proposals.Location:
            return FakeQuery(self.locations)
        if model is appointment_proposals.Appointment and self.appointment is not None:
            return FakeQuery(self.appointment)
        return FakeQuery(self.appointments)

    def add(self, value):
        self.add_calls += 1

    def commit(self):
        self.commit_calls += 1


def install_request_auth(monkeypatch):
    session = SimpleNamespace(
        person_id="person-1",
        caregiver_id="caregiver-1",
        id="session-1",
    )
    monkeypatch.setattr(appointment_proposals, "_require_session_scope", lambda *args: session)
    monkeypatch.setattr(appointment_proposals, "_require_full_record_access", lambda request: None)
    monkeypatch.setattr(appointment_proposals, "get_conversation_provider", lambda: SimpleNamespace(capabilities=SimpleNamespace(structured_output=True)))
    monkeypatch.setattr(
        appointment_proposals,
        "require_request_caregiver_permission",
        lambda *args: None,
    )
    return session


def proposal_response(messages, operation="suggest", target_id=None):
    context_message = messages[1]["content"]
    context = json.loads(context_message.split("JSON:\n", 1)[1].split("\nReturn exactly", 1)[0])
    request_ref = context["caregiver_request"]["source_id"]
    source_refs = [request_ref]
    field_refs = {"title": [request_ref]}
    if operation in {"update", "reschedule", "cancel"}:
        target_ref = context["existing_appointment_source_id"]
        source_refs.append(target_ref)
        field_refs["title"] = [target_ref]
    proposal = {
        "contract_version": "solenos.appointment.v1",
        "operation": operation,
        "target_appointment_id": target_id,
        "category": "medical",
        "title": "Neurology consultation",
        "time_precision": "unknown",
        "source_refs": source_refs,
        "field_source_refs": field_refs,
        "unresolved_fields": ["appointment date", "appointment time"],
    }
    return SimpleNamespace(content=json.dumps(proposal))


def test_generation_returns_reviewable_proposal_without_persisting(monkeypatch):
    install_request_auth(monkeypatch)
    observed = {}

    def fake_execute(**kwargs):
        observed.update(kwargs)
        return proposal_response(kwargs["messages"])

    monkeypatch.setattr(appointment_proposals, "execute_conversation_turn", fake_execute)
    db = FakeDB()
    result = appointment_proposals.generate_appointment_proposal(
        appointment_proposals.AppointmentProposalGenerationRequest(
            request_text="Please help arrange a neurology appointment."
        ),
        request=SimpleNamespace(),
        db=db,
    )

    assert result["review_required"] is True
    assert result["persisted"] is False
    assert result["appointment_changed"] is False
    assert result["lcr_written"] is False
    assert result["proposal"]["operation"] == "suggest"
    assert result["proposal"]["time_precision"] == "unknown"
    assert result["provider_resolution"]["candidates"] == []
    assert result["provider_resolution"]["caregiver_selection_required"] is True
    assert result["provider_resolution"]["booking_channel"] == "not_resolved"
    assert observed["requested_model"] is None
    assert observed["response_format"] == "json"
    assert db.add_calls == 0
    assert db.commit_calls == 0


def test_generation_rejects_model_source_reference_not_supplied_by_server(monkeypatch):
    install_request_auth(monkeypatch)

    def fake_execute(**kwargs):
        invalid = {
            "contract_version": "solenos.appointment.v1",
            "operation": "suggest",
            "category": "medical",
            "title": "Neurology consultation",
            "time_precision": "unknown",
            "source_refs": ["invented-source"],
            "field_source_refs": {"title": ["invented-source"]},
        }
        return SimpleNamespace(content=json.dumps(invalid))

    monkeypatch.setattr(appointment_proposals, "execute_conversation_turn", fake_execute)
    with pytest.raises(HTTPException) as error:
        appointment_proposals.generate_appointment_proposal(
            appointment_proposals.AppointmentProposalGenerationRequest(
                request_text="Please arrange a neurology appointment."
            ),
            request=SimpleNamespace(),
            db=FakeDB(),
        )
    assert error.value.status_code == 502


def test_update_proposal_requires_server_verified_target(monkeypatch):
    session = install_request_auth(monkeypatch)
    target = SimpleNamespace(
        id="appointment-1",
        person_id=session.person_id,
        title="Neurology consultation",
        purpose=None,
        scheduled_at=None,
        scheduled_date=None,
        time_precision="unknown",
        scheduled_at_timezone=None,
        location=None,
        provider_name=None,
        status="scheduled",
    )
    monkeypatch.setattr(
        appointment_proposals,
        "execute_conversation_turn",
        lambda **kwargs: proposal_response(
            kwargs["messages"], operation="reschedule", target_id="appointment-1"
        ),
    )
    result = appointment_proposals.generate_appointment_proposal(
        appointment_proposals.AppointmentProposalGenerationRequest(
            request_text="Please reschedule the neurology appointment.",
            target_appointment_id="appointment-1",
        ),
        request=SimpleNamespace(),
        db=FakeDB(target),
    )
    assert result["proposal"]["target_appointment_id"] == "appointment-1"
    assert result["persisted"] is False


def test_target_appointment_outside_person_scope_is_not_found(monkeypatch):
    install_request_auth(monkeypatch)
    monkeypatch.setattr(
        appointment_proposals,
        "execute_conversation_turn",
        lambda **kwargs: pytest.fail("model must not be called for an out-of-scope target"),
    )
    with pytest.raises(HTTPException) as error:
        appointment_proposals.generate_appointment_proposal(
            appointment_proposals.AppointmentProposalGenerationRequest(
                request_text="Reschedule this appointment.",
                target_appointment_id="foreign-appointment",
            ),
            request=SimpleNamespace(),
            db=FakeDB(None),
        )
    assert error.value.status_code == 404


def test_model_cannot_invent_an_existing_appointment_target(monkeypatch):
    install_request_auth(monkeypatch)

    def fake_execute(**kwargs):
        context_message = kwargs["messages"][1]["content"]
        context = json.loads(context_message.split("JSON:\n", 1)[1].split("\nReturn exactly", 1)[0])
        request_ref = context["caregiver_request"]["source_id"]
        return SimpleNamespace(content=json.dumps({
            "contract_version": "solenos.appointment.v1",
            "operation": "reschedule",
            "target_appointment_id": "invented-appointment",
            "category": "medical",
            "title": "Neurology consultation",
            "time_precision": "unknown",
            "source_refs": [request_ref],
            "field_source_refs": {"title": [request_ref]},
        }))

    monkeypatch.setattr(appointment_proposals, "execute_conversation_turn", fake_execute)
    with pytest.raises(HTTPException) as error:
        appointment_proposals.generate_appointment_proposal(
            appointment_proposals.AppointmentProposalGenerationRequest(
                request_text="Please reschedule the appointment."
            ),
            request=SimpleNamespace(),
            db=FakeDB(),
        )
    assert error.value.status_code == 422



def test_generation_uses_only_person_scoped_existing_provider_context(monkeypatch):
    install_request_auth(monkeypatch)
    location = SimpleNamespace(
        id="location-1",
        person_id="person-1",
        provider="Dr. Rivera",
        healthcare_org="Northside Neurology",
        name="Northside Clinic",
        address="12 Main Street",
        city="Austin",
        state="TX",
        country="US",
        specialists=["neurology"],
    )
    home_location = SimpleNamespace(
        id="home-location",
        person_id="person-1",
        provider=None,
        healthcare_org=None,
        name="Home",
        location_type="home",
        address="99 Private Road",
        city="Austin",
        state="TX",
        country="US",
        specialists=[],
        timezone="America/Chicago",
    )
    observed = {}

    def fake_execute(**kwargs):
        context_message = kwargs["messages"][1]["content"]
        context = json.loads(context_message.split("JSON:\n", 1)[1].split("\nReturn exactly", 1)[0])
        observed["context"] = context
        request_ref = context["caregiver_request"]["source_id"]
        provider = context["known_provider_candidates"][0]
        proposal = {
            "contract_version": "solenos.appointment.v1",
            "operation": "suggest",
            "category": "medical",
            "title": "Neurology consultation",
            "provider_name": provider["provider_name"],
            "time_precision": "unknown",
            "source_refs": [request_ref, provider["source_id"]],
            "field_source_refs": {
                "title": [request_ref],
                "provider_name": [provider["source_id"]],
            },
            "unresolved_fields": ["appointment date", "appointment time"],
        }
        return SimpleNamespace(content=json.dumps(proposal))

    monkeypatch.setattr(appointment_proposals, "execute_conversation_turn", fake_execute)
    result = appointment_proposals.generate_appointment_proposal(
        appointment_proposals.AppointmentProposalGenerationRequest(
            request_text="Please arrange a neurology appointment."
        ),
        request=SimpleNamespace(),
        db=FakeDB(locations=[home_location, location]),
    )

    assert len(observed["context"]["known_provider_candidates"]) == 1
    assert observed["context"]["known_provider_candidates"][0]["provider_name"] == "Dr. Rivera"
    assert result["proposal"]["provider_name"] == "Dr. Rivera"
    assert result["provider_resolution"]["caregiver_selection_required"] is False
    assert result["provider_resolution"]["selected_candidate_source_id"] == "care_location_provider:location-1"
    assert result["provider_resolution"]["provider_name_source"] == "existing_care_record"
    assert result["provider_resolution"]["candidates"][0]["facility_name"] == "Northside Neurology"
    assert result["provider_resolution"]["booking_channel"] == "not_resolved"
    assert result["persisted"] is False



def test_generation_rejects_provider_name_that_does_not_match_cited_record(monkeypatch):
    install_request_auth(monkeypatch)
    location = SimpleNamespace(
        id="location-2",
        person_id="person-1",
        provider="Dr. Rivera",
        healthcare_org="Northside Neurology",
        name="Northside Clinic",
        address="12 Main Street",
        city="Austin",
        state="TX",
        country="US",
        specialists=["neurology"],
    )

    def fake_execute(**kwargs):
        context_message = kwargs["messages"][1]["content"]
        context = json.loads(context_message.split("JSON:\n", 1)[1].split("\nReturn exactly", 1)[0])
        request_ref = context["caregiver_request"]["source_id"]
        provider = context["known_provider_candidates"][0]
        return SimpleNamespace(content=json.dumps({
            "contract_version": "solenos.appointment.v1",
            "operation": "suggest",
            "category": "medical",
            "title": "Neurology consultation",
            "provider_name": "Dr. Invented",
            "time_precision": "unknown",
            "source_refs": [request_ref, provider["source_id"]],
            "field_source_refs": {
                "title": [request_ref],
                "provider_name": [provider["source_id"]],
            },
        }))

    monkeypatch.setattr(appointment_proposals, "execute_conversation_turn", fake_execute)
    with pytest.raises(HTTPException) as error:
        appointment_proposals.generate_appointment_proposal(
            appointment_proposals.AppointmentProposalGenerationRequest(
                request_text="Please arrange a neurology appointment."
            ),
            request=SimpleNamespace(),
            db=FakeDB(locations=[location]),
        )
    assert error.value.status_code == 502
