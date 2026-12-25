from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import (
    JSON, Column, DateTime, MetaData, String, Table, Text, create_engine, insert,
)
from sqlalchemy.orm import Session

from app.services.cide_decision_engine import load_current_cide_decision_context
from app.services.lcr_context import format_lcr_context_for_prompt


def _decision_row(
    decision_id: str, *, person_id: str = "person-a", scope: str = "mobility",
    urgency: str = "prompt", classification: str = "prompt_professional_attention",
    supersedes: str | None = None, truncated: bool = False,
):
    now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    return {
        "id": decision_id,
        "person_id": person_id,
        "decision_scope_key": scope,
        "decision_engine_version": "cide.deterministic.v1",
        "classification": classification,
        "urgency": urgency,
        "title": "Walking has become harder",
        "decision_text": "Recent reports describe more difficulty walking.",
        "recommended_action": "Contact the person's healthcare professional for review.",
        "escalation_reason": "The reported change has continued.",
        "known_information": ["Walking difficulty was reported more than once."],
        "missing_information": ["The cause has not been established."],
        "conflicting_information": [],
        "baseline_comparison": {"previous_state": "walked independently"},
        "temporal_assessment": {"persistence_days": 14},
        "evidence_ids": ["evidence-a"],
        "source_snapshot": {"source_scan_truncated": truncated},
        "created_at": now,
        "supersedes_decision_id": supersedes,
    }


def test_companion_cide_context_returns_only_current_person_scoped_decisions_and_keeps_outcome_lineage():
    engine = create_engine("sqlite://")
    metadata = MetaData()
    decisions = Table(
        "care_decisions", metadata,
        Column("id", String(36), primary_key=True),
        Column("person_id", String(36), nullable=False),
        Column("decision_scope_key", String(180)),
        Column("decision_engine_version", String(64)),
        Column("classification", String(48)),
        Column("urgency", String(24)),
        Column("title", String(240)),
        Column("decision_text", Text),
        Column("recommended_action", Text),
        Column("escalation_reason", Text),
        Column("known_information", JSON),
        Column("missing_information", JSON),
        Column("conflicting_information", JSON),
        Column("baseline_comparison", JSON),
        Column("temporal_assessment", JSON),
        Column("evidence_ids", JSON),
        Column("source_snapshot", JSON),
        Column("created_at", DateTime(timezone=True)),
        Column("supersedes_decision_id", String(36)),
    )
    reassessments = Table(
        "care_dependency_reassessments", metadata,
        Column("id", String(36), primary_key=True),
        Column("person_id", String(36), nullable=False),
        Column("correction_id", String(36), nullable=False),
        Column("changed_record_type", String(80), nullable=False),
        Column("changed_record_id", String(160), nullable=False),
        Column("dependent_type", String(80), nullable=False),
        Column("dependent_id", String(160), nullable=False),
        Column("consumer_kind", String(48), nullable=False),
        Column("dependency_path", JSON, nullable=False),
        Column("prerequisite_revision_vector", JSON, nullable=False),
        Column("outcome_status", String(32), nullable=False),
        Column("supersedes_id", String(36)),
        Column("review_rationale", Text),
        Column("reason_code", String(80), nullable=False),
        Column("created_by_caregiver_id", String(36)),
        Column("created_at", DateTime(timezone=True)),
    )
    outcomes = Table(
        "decision_outcomes", metadata,
        Column("id", String(36), primary_key=True),
        Column("person_id", String(36), nullable=False),
        Column("decision_id", String(36), nullable=False),
        Column("cide_event_type", String(48)),
        Column("outcome_status", String(32)),
        Column("description", Text),
        Column("observed_at", DateTime(timezone=True)),
        Column("created_at", DateTime(timezone=True)),
    )
    metadata.create_all(engine)
    with Session(engine) as db:
        urgent_row = _decision_row(
            "urgent-decision", scope="safety", urgency="immediate",
            classification="immediate_safety_concern",
        )
        urgent_row["title"] = "Possible emergency warning sign"
        db.execute(insert(decisions), [
            _decision_row("old-decision"),
            _decision_row("current-decision", supersedes="old-decision", truncated=True),
            urgent_row,
            _decision_row("stale-decision", scope="medication", urgency="routine"),
            _decision_row("other-person-decision", person_id="person-b"),
        ])
        db.execute(insert(reassessments), [{
            "id": "reassessment-stale-decision",
            "person_id": "person-a",
            "correction_id": "correction-a",
            "changed_record_type": "care_event",
            "changed_record_id": "event-a",
            "dependent_type": "care_decision",
            "dependent_id": "stale-decision",
            "consumer_kind": "decision",
            "dependency_path": [],
            "prerequisite_revision_vector": [],
            "outcome_status": "review_required",
            "supersedes_id": None,
            "reason_code": "prerequisite_corrected",
            "created_by_caregiver_id": "caregiver-a",
            "created_at": datetime(2026, 12, 6, tzinfo=timezone.utc),
        }])
        db.execute(insert(outcomes), [
            {
                "id": "outcome-old", "person_id": "person-a", "decision_id": "old-decision",
                "cide_event_type": "action_taken", "outcome_status": "completed",
                "description": "The caregiver contacted the clinic.",
                "observed_at": None, "created_at": datetime(2026, 12, 5, tzinfo=timezone.utc),
            },
            {
                "id": "outcome-current", "person_id": "person-a", "decision_id": "current-decision",
                "cide_event_type": "outcome_observed", "outcome_status": "improved",
                "description": "Walking was reported to be easier.",
                "observed_at": datetime(2026, 12, 6, tzinfo=timezone.utc),
                "created_at": datetime(2026, 12, 6, tzinfo=timezone.utc),
            },
            {
                "id": "outcome-other", "person_id": "person-b", "decision_id": "other-person-decision",
                "cide_event_type": "outcome_observed", "outcome_status": "worsened",
                "description": "Must never leak across people.",
                "observed_at": None, "created_at": datetime(2026, 12, 6, tzinfo=timezone.utc),
            },
        ])
        db.commit()

        context = load_current_cide_decision_context(db, "person-a")

    assert context["status"] == "available"
    assert context["review_required_decision_count"] == 1
    assert [item["classification"] for item in context["decisions"]][0] == "immediate_safety_concern"
    assert {item["title"] for item in context["decisions"]} == {
        "Walking has become harder", "Possible emergency warning sign",
    }
    walking = next(item for item in context["decisions"] if item["classification"] == "prompt_professional_attention")
    assert walking["source_scan_truncated"] is True
    assert {item["status"] for item in walking["outcomes"]} == {"completed", "improved"}
    assert all("other-person" not in str(item) for item in context["decisions"])
    assert all(item["title"] != "stale-decision" for item in context["decisions"])

    # An incomplete correction graph creates a person-wide barrier. Even
    # decisions with no individual reassessment row must not remain current.
    with Session(engine) as db:
        db.execute(insert(reassessments), [{
            "id": "person-wide-barrier",
            "person_id": "person-a",
            "correction_id": "correction-incomplete",
            "changed_record_type": "care_event",
            "changed_record_id": "event-incomplete",
            "dependent_type": "__all_consumers__",
            "dependent_id": "*",
            "consumer_kind": "person_wide_barrier",
            "dependency_path": [],
            "prerequisite_revision_vector": [],
            "outcome_status": "review_required",
            "supersedes_id": None,
            "reason_code": "dependency_graph_incomplete",
            "created_by_caregiver_id": "caregiver-a",
            "created_at": datetime(2026, 12, 7, tzinfo=timezone.utc),
        }])
        db.commit()
        barrier_context = load_current_cide_decision_context(db, "person-a")
    assert barrier_context["status"] == "dependency_review_required"
    assert barrier_context["person_wide_dependency_barrier"] is True
    assert barrier_context["decisions"] == []
    assert barrier_context["review_required_decision_count"] >= 1
    engine.dispose()


def test_companion_prompt_receives_cide_guardrails_and_decision_summary():
    context = {
        "sources": {
            "dependency_reassessments": {
                "status": "available",
                "items": [{
                    "id": "reassessment-1",
                    "dependent_type": "care_decision",
                    "dependent_id": "decision-1",
                    "outcome_status": "review_required",
                    "reason_code": "prerequisite_corrected",
                }],
            },
        },
        "care_intelligence_decisions": {
            "status": "available",
            "source_scan_truncated": False,
            "interpretation_limit": "Advisory decisions, not diagnoses or accepted LCR facts.",
            "decisions": [{
                "classification": "immediate_safety_concern",
                "urgency": "immediate",
                "title": "Possible emergency warning sign",
                "finding": "A report may describe a time-critical symptom.",
                "recommended_action": "If this is happening now, call local emergency services.",
                "known_information": ["A caregiver report was recorded."],
                "missing_information": ["Whether the symptom is happening now."],
                "outcomes": [],
            }],
        },
    }
    prompt = format_lcr_context_for_prompt(context)
    assert "care_intelligence_decisions" in prompt
    assert "immediate_safety_concern" in prompt
    assert "call local emergency services" in prompt
    assert "review_required" in prompt
    assert "This dependent output was invalidated by a correction" in prompt


def test_handoff_prompt_attributes_cide_as_advisory_and_preserves_safety_boundaries():
    handoff_source = (
        Path(__file__).resolve().parents[1] / "app" / "api" / "handoff_drafts.py"
    ).read_text(encoding="utf-8")
    assert "advisory SolenOS care assessment" in handoff_source
    assert "never present them as a healthcare professional's decision" in handoff_source
    assert "A positive_change decision is not proof of recovery" in handoff_source
    assert "A later recorded outcome is not proof that the recommendation caused it" in handoff_source
    assert "Never expose internal engine versions or decision-scope identifiers" in handoff_source
    assert "cide_urgent_decisions =" in handoff_source
    assert "cide_prompt_decisions =" in handoff_source
    assert '"details": item.get("details")' in handoff_source
