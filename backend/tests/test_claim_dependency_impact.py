from types import SimpleNamespace

from app.services.claim_dependency_impact import build_claim_dependency_impact


def edge(claim_id, depends_on_claim_id, dependency_type="derived_from"):
    return SimpleNamespace(
        claim_id=claim_id,
        depends_on_claim_id=depends_on_claim_id,
        dependency_type=dependency_type,
    )


def test_impact_walks_transitive_dependents_in_stable_order():
    result = build_claim_dependency_impact([
        edge("summary", "observation"),
        edge("handoff", "summary", "requires"),
        edge("appointment", "observation", "qualifies"),
    ], "observation")

    assert result["status"] == "complete"
    assert result["impact_complete"] is True
    assert [item["claim_id"] for item in result["impacted_claims"]] == [
        "appointment", "summary", "handoff",
    ]
    handoff = next(item for item in result["impacted_claims"] if item["claim_id"] == "handoff")
    assert handoff["dependency_path"] == ["observation", "summary", "handoff"]
    assert handoff["dependency_types"] == ["derived_from", "requires"]


def test_impact_is_empty_when_claim_has_no_dependents():
    result = build_claim_dependency_impact([edge("other", "unrelated")], "observation")
    assert result["status"] == "complete"
    assert result["impacted_claims"] == []


def test_reachable_cycle_makes_impact_indeterminate():
    result = build_claim_dependency_impact([
        edge("summary", "observation"),
        edge("handoff", "summary"),
        edge("summary", "handoff"),
    ], "observation")
    assert result["status"] == "indeterminate_cycle"
    assert result["cycle_detected"] is True
    assert result["impact_complete"] is False


def test_edge_limit_makes_even_a_partial_projection_indeterminate():
    result = build_claim_dependency_impact(
        [edge("summary", "observation")],
        "observation",
        edge_limit_reached=True,
    )
    assert result["status"] == "indeterminate_truncated"
    assert result["impact_complete"] is False
    assert result["edge_limit_reached"] is True


def test_node_limit_never_claims_a_complete_impact_set():
    result = build_claim_dependency_impact([
        edge("a", "root"), edge("b", "root"), edge("c", "root"),
    ], "root", max_nodes=2)
    assert result["status"] == "indeterminate_truncated"
    assert result["node_limit_reached"] is True
    assert result["impact_complete"] is False


def test_depth_limit_never_claims_a_complete_impact_set():
    result = build_claim_dependency_impact([
        edge("a", "root"), edge("b", "a"), edge("c", "b"),
    ], "root", max_depth=2)
    assert result["status"] == "indeterminate_truncated"
    assert result["depth_limit_reached"] is True
    assert result["impact_complete"] is False


def test_dict_edges_are_supported_without_mutating_input():
    source = [{"claim_id": "summary", "depends_on_claim_id": "source", "dependency_type": "supports"}]
    result = build_claim_dependency_impact(source, "source")
    assert result["impacted_claims"][0]["claim_id"] == "summary"
    assert source == [{"claim_id": "summary", "depends_on_claim_id": "source", "dependency_type": "supports"}]


def test_cycle_is_detected_when_both_cycle_nodes_were_discovered_from_separate_branches():
    result = build_claim_dependency_impact([
        edge("a", "root"),
        edge("b", "root"),
        edge("b", "a"),
        edge("a", "b"),
    ], "root")
    assert result["status"] == "indeterminate_cycle"
    assert result["cycle_detected"] is True
    assert result["impact_complete"] is False
