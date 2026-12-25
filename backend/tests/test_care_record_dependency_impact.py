from types import SimpleNamespace

from app.services.care_record_dependency_impact import (
    build_typed_record_dependency_impact,
)


def edge(edge_id, source_type, source_id, relationship_type, target_type, target_id):
    return SimpleNamespace(
        id=edge_id,
        source_type=source_type,
        source_id=source_id,
        relationship_type=relationship_type,
        target_type=target_type,
        target_id=target_id,
    )


def test_typed_dependency_impact_walks_transitive_workflow_records_in_stable_order():
    rows = [
        edge("e3", "caregiver_handoff", "handoff-1", "summarizes", "appointment", "appt-1"),
        edge("e4", "handoff_draft", "draft-1", "summarizes", "caregiver_handoff", "handoff-1"),
        edge("e2", "appointment_workspace_record", "workspace-1", "prepared_from", "care_assertion", "claim-1"),
        edge("e1", "appointment", "appt-1", "depends_on", "appointment_workspace_record", "workspace-1"),
        edge("ignored", "caregiver_handoff", "handoff-2", "mentions", "care_assertion", "claim-1"),
    ]
    result = build_typed_record_dependency_impact(rows, "care_assertion", "claim-1")
    assert result["impact_complete"] is True
    assert [
        (item["record_type"], item["record_id"], item["minimum_depth"])
        for item in result["impacted_records"]
    ] == [
        ("appointment_workspace_record", "workspace-1", 1),
        ("appointment", "appt-1", 2),
        ("caregiver_handoff", "handoff-1", 3),
        ("handoff_draft", "draft-1", 4),
    ]


def test_typed_dependency_impact_cycles_fail_closed():
    rows = [
        edge("e1", "appointment", "a", "depends_on", "care_assertion", "root"),
        edge("e2", "care_assertion", "root", "derived_from", "appointment", "a"),
    ]
    result = build_typed_record_dependency_impact(rows, "care_assertion", "root")
    assert result["cycle_detected"] is True
    assert result["impact_complete"] is False


def test_typed_dependency_impact_depth_and_node_limits_fail_closed():
    rows = [
        edge("e1", "appointment", "a", "depends_on", "care_assertion", "root"),
        edge("e2", "caregiver_handoff", "h", "summarizes", "appointment", "a"),
    ]
    depth_limited = build_typed_record_dependency_impact(
        rows, "care_assertion", "root", max_depth=1,
    )
    assert depth_limited["depth_limit_reached"] is True
    assert depth_limited["impact_complete"] is False
    node_limited = build_typed_record_dependency_impact(
        rows, "care_assertion", "root", max_nodes=1,
    )
    assert node_limited["node_limit_reached"] is True
    assert node_limited["impact_complete"] is False


def test_typed_dependency_impact_external_integrity_failure_fails_closed():
    result = build_typed_record_dependency_impact(
        [], "care_assertion", "root", incomplete=True,
    )
    assert result["impact_complete"] is False
    assert result["impacted_records"] == []


def test_typed_dependency_impact_diamond_is_not_misclassified_as_cycle():
    rows = [
        edge("root-a", "appointment_workspace_record", "a", "prepared_from", "care_assertion", "root"),
        edge("root-b", "care_decision", "b", "informed_by", "care_assertion", "root"),
        edge("a-handoff", "handoff_draft", "h", "summarizes", "appointment_workspace_record", "a"),
        edge("b-handoff", "handoff_draft", "h", "summarizes", "care_decision", "b"),
    ]
    result = build_typed_record_dependency_impact(rows, "care_assertion", "root")
    assert result["impact_complete"] is True
    assert result["cycle_detected"] is False
    assert result["impacted_record_count"] == 3
    shared = next(
        item for item in result["impacted_records"]
        if item["record_type"] == "handoff_draft"
    )
    assert shared["record_id"] == "h"
    assert shared["minimum_depth"] == 2
    assert shared["dependency_path"][0] == {
        "record_type": "care_assertion", "record_id": "root",
    }


def test_typed_dependency_impact_self_loop_is_cycle():
    rows = [
        edge("root-a", "appointment", "a", "depends_on", "care_assertion", "root"),
        edge("a-a", "appointment", "a", "derived_from", "appointment", "a"),
    ]
    result = build_typed_record_dependency_impact(rows, "care_assertion", "root")
    assert result["cycle_detected"] is True
    assert result["impact_complete"] is False



def test_typed_dependency_impact_includes_assessments_and_superseding_observations():
    rows = [
        edge("review-source", "evidence_review_record", "review-1", "assesses", "evidence", "source-1"),
        edge("freshness-source", "evidence_freshness_assessment", "freshness-1", "assesses", "evidence", "source-1"),
        edge("observation-source", "evidence_observation", "observation-new", "supersedes", "evidence_observation", "observation-old"),
    ]
    result = build_typed_record_dependency_impact(rows, "evidence", "source-1")
    assert result["impact_complete"] is True
    assert {
        (item["record_type"], item["record_id"])
        for item in result["impacted_records"]
    } == {
        ("evidence_review_record", "review-1"),
        ("evidence_freshness_assessment", "freshness-1"),
    }
    observation_result = build_typed_record_dependency_impact(
        rows, "evidence_observation", "observation-old",
    )
    assert observation_result["impact_complete"] is True
    assert [
        (item["record_type"], item["record_id"])
        for item in observation_result["impacted_records"]
    ] == [("evidence_observation", "observation-new")]
