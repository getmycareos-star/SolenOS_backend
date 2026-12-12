import asyncio
import json

from app.api import cuaf as cuaf_api


def test_understanding_proposal_preserves_source_and_separates_report_from_diagnosis(monkeypatch):
    captured = {}

    def fake_qwen(messages, **kwargs):
        captured["messages"] = messages
        captured["kwargs"] = kwargs
        return json.dumps({
            "summary": "You noticed your mother eating less than usual over three days.",
            "subject_reference": "your mother",
            "subject_is_explicit": True,
            "observations": [{
                "statement": "Eating less than usual",
                "field": "appetite",
                "asserted_value": "eating less than usual",
                "duration": "three days",
                "event_time": None,
            }],
            "intent": "report_observation",
            "ambiguities": [],
            "missing_context": [],
            "uncertainties": [],
            "needs_clarification": False,
        })

    monkeypatch.setattr(cuaf_api, "qwen_chat", fake_qwen)
    original = "My mother hasn't been eating properly for the past three days."
    interpretation, status, ambiguities, missing = asyncio.run(
        cuaf_api._propose_caregiver_understanding(
            original, person_id="person-1", caregiver_id="caregiver-1",
            request_id="request-1",
        )
    )

    assert status == "understood"
    assert ambiguities == []
    assert missing == []
    assert interpretation["original_statement"] == original
    assert interpretation["observations"][0]["epistemic_status"] == "reported"
    assert interpretation["observations"][0]["field"] == "appetite"
    assert interpretation["observations"][0]["asserted_value"] == "eating less than usual"
    assert "diagnosis" not in interpretation["summary"].casefold()
    assert "SolenOS_workflow_id: care_understanding" in captured["messages"][0]["content"]
    assert captured["kwargs"]["response_format"] == {"type": "json_object"}


def test_understanding_proposal_does_not_silently_resolve_ambiguous_subject(monkeypatch):
    def fake_qwen(messages, **kwargs):
        return json.dumps({
            "summary": "A person has been eating less.",
            "subject_reference": None,
            "subject_is_explicit": False,
            "observations": [{"statement": "Eating less", "duration": None, "event_time": None}],
            "ambiguities": [],
            "missing_context": [],
            "uncertainties": [],
            "needs_clarification": False,
        })

    monkeypatch.setattr(cuaf_api, "qwen_chat", fake_qwen)
    interpretation, status, ambiguities, _ = asyncio.run(
        cuaf_api._propose_caregiver_understanding(
            "They haven't been eating well.", person_id="person-1",
            caregiver_id="caregiver-1", request_id="request-2",
        )
    )

    assert status == "ambiguous"
    assert ambiguities
    assert interpretation["subject_is_explicit"] is False


def test_understanding_model_failure_is_uncertain_not_confident(monkeypatch):
    def fail_qwen(*args, **kwargs):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(cuaf_api, "qwen_chat", fail_qwen)
    interpretation, status, ambiguities, _ = asyncio.run(
        cuaf_api._propose_caregiver_understanding(
            "My mother has been eating less.", person_id="person-1",
            caregiver_id="caregiver-1", request_id="request-3",
        )
    )

    assert status == "uncertain"
    assert ambiguities
    assert interpretation["interpretation_source"] == "verbatim_fallback_after_interpretation_failure"
    assert "could not confidently interpret" in interpretation["summary"].casefold()


def test_prepopulated_subject_id_does_not_bypass_explicit_subject_confirmation():
    from types import SimpleNamespace
    import pytest
    from fastapi import HTTPException
    from app.services.cuaf import confirm_understanding

    interpretation = SimpleNamespace(
        id="interpretation-1", interaction_id="interaction-1",
        person_id="person-1", understanding_status="understood",
        ambiguity_items=[], missing_context=[], conflicts=[],
        revision=1,
    )

    class Query:
        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return interpretation

    class FakeDB:
        def query(self, model):
            return Query()

    interaction = SimpleNamespace(
        id="interaction-1", person_id="person-1", caregiver_id="caregiver-1",
        state="awaiting_understanding_confirmation",
        current_interpretation_id="interpretation-1",
        intent="save_as_care_note", subject_id="person-1",
    )
    with pytest.raises(HTTPException) as error:
        confirm_understanding(
            FakeDB(), interaction=interaction, person_id="person-1",
            caregiver_id="caregiver-1", confirmed=True, subject_confirmed=False,
        )
    assert error.value.status_code == 409


def test_context_verification_appends_snapshot_without_mutating_interpretation(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.models.cuaf import CuafContextVerification, CuafInteraction, CuafInterpretation
    from app.services import lcr_context
    from app.services.cuaf import verify_interaction_context

    interaction = SimpleNamespace(
        id="interaction-1", person_id="person-1", caregiver_id="caregiver-1",
        current_interpretation_id="interpretation-1",
        source_text="Mother ate less than usual yesterday.",
        context_status="not_checked",
    )
    interpretation = SimpleNamespace(
        id="interpretation-1", interaction_id="interaction-1",
        person_id="person-1", interpretation={"observations": []},
        context_verification={"must_remain": "unchanged"},
    )
    queries = {}
    for model, value in (
        (CuafInteraction, interaction),
        (CuafInterpretation, interpretation),
        (CuafContextVerification, None),
    ):
        query = MagicMock()
        query.filter.return_value = query
        query.populate_existing.return_value = query
        query.with_for_update.return_value = query
        query.order_by.return_value = query
        query.first.return_value = value
        queries[model] = query

    monkeypatch.setattr(
        lcr_context,
        "build_lcr_context",
        lambda *args, **kwargs: {
            "sources": {"assertions": {
                "status": "available", "items": [],
                "candidate_scan_complete": True,
                "returned_history_complete": True,
                "has_more": False, "returned_count": 0, "candidate_count": 0,
            }},
            "source_snapshot_sha256": "a" * 64,
        },
    )
    db = MagicMock()
    db.query.side_effect = lambda model: queries[model]
    persisted = []
    db.add.side_effect = persisted.append

    result = verify_interaction_context(
        db, interaction=interaction, person_id="person-1",
        caregiver_id="caregiver-1", can_view_documents=False,
    )

    snapshots = [row for row in persisted if isinstance(row, CuafContextVerification)]
    assert result["status"] == "retrieved_complete"
    assert len(snapshots) == 1
    assert snapshots[0].verification_revision == 1
    assert snapshots[0].interpretation_id == "interpretation-1"
    assert snapshots[0].source_snapshot_sha256 == "a" * 64
    assert interpretation.context_verification == {"must_remain": "unchanged"}
    assert interaction.context_status == "retrieved_complete"


def test_context_verification_never_calls_a_paged_lcr_source_complete(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.models.cuaf import CuafContextVerification, CuafInteraction, CuafInterpretation
    from app.services import lcr_context
    from app.services.cuaf import verify_interaction_context

    interaction = SimpleNamespace(
        id="interaction-paged", person_id="person-1", caregiver_id="caregiver-1",
        current_interpretation_id="interpretation-paged",
        source_text="Mother ate less than usual yesterday.",
        context_status="not_checked",
    )
    interpretation = SimpleNamespace(
        id="interpretation-paged", interaction_id="interaction-paged",
        person_id="person-1", interpretation={"observations": []},
        context_verification={},
    )
    queries = {}
    for model, value in (
        (CuafInteraction, interaction),
        (CuafInterpretation, interpretation),
        (CuafContextVerification, None),
    ):
        query = MagicMock()
        query.filter.return_value = query
        query.populate_existing.return_value = query
        query.with_for_update.return_value = query
        query.order_by.return_value = query
        query.first.return_value = value
        queries[model] = query

    monkeypatch.setattr(
        lcr_context,
        "build_lcr_context",
        lambda *args, **kwargs: {
            "sources": {"assertions": {
                "status": "available", "items": [{"record_id": "assertion-1"}],
                "candidate_scan_complete": True,
                "returned_history_complete": False,
                "has_more": True, "returned_count": 1, "candidate_count": 9,
            }},
            "source_snapshot_sha256": "b" * 64,
        },
    )
    db = MagicMock()
    db.query.side_effect = lambda model: queries[model]
    persisted = []
    db.add.side_effect = persisted.append

    result = verify_interaction_context(
        db, interaction=interaction, person_id="person-1",
        caregiver_id="caregiver-1", can_view_documents=False,
    )

    assert result["status"] == "retrieved_partial"
    assert result["partial_sources"] == ["assertions"]
    assert result["source_coverage_details"]["assertions"]["has_more"] is True
    snapshot = next(row for row in persisted if isinstance(row, CuafContextVerification))
    assert snapshot.status == "retrieved_partial"
