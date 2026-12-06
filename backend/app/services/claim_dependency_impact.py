"""Bounded, deterministic downstream impact projection for claim dependencies.

Dependency edges are directed from a dependent claim (claim_id) to the claim it
depends_on (depends_on_claim_id). An evidence change to the latter may require
review of the former. This module never changes claim state or asserts entailment.
"""
from __future__ import annotations

from collections import deque
from typing import Any, Iterable


def _edge_value(edge: Any, key: str) -> str:
    if isinstance(edge, dict):
        value = edge.get(key)
    else:
        value = getattr(edge, key, None)
    return str(value or "").strip()


def build_claim_dependency_impact(
    edges: Iterable[Any],
    changed_claim_id: str,
    *,
    edge_limit_reached: bool = False,
    max_nodes: int = 500,
    max_depth: int = 32,
) -> dict[str, Any]:
    """Return downstream claims that should be reconsidered after a source change.

    The caller must supply edges already restricted to one authenticated person.
    A cycle or any bound hit makes the result indeterminate: a partial traversal
    must never be represented as a complete impact set.
    """
    root = str(changed_claim_id or "").strip()
    if not root:
        raise ValueError("changed_claim_id is required")
    if max_nodes < 1 or max_depth < 1:
        raise ValueError("max_nodes and max_depth must be positive")

    adjacency: dict[str, set[tuple[str, str]]] = {}
    for edge in edges:
        dependent = _edge_value(edge, "claim_id")
        dependency = _edge_value(edge, "depends_on_claim_id")
        kind = _edge_value(edge, "dependency_type")
        if not dependent or not dependency or not kind:
            continue
        # A depends-on edge is traversed in reverse: changed dependency -> dependents.
        adjacency.setdefault(dependency, set()).add((dependent, kind))

    queue = deque([(root, 0, (root,), ())])
    best: dict[str, dict[str, Any]] = {}
    cycle_detected = False
    depth_truncated = False
    node_truncated = False

    while queue:
        current, depth, path, path_types = queue.popleft()
        children = sorted(adjacency.get(current, set()), key=lambda item: (item[0], item[1]))
        if depth >= max_depth and children:
            depth_truncated = True
            continue
        for child, dependency_type in children:
            if child in path:
                cycle_detected = True
                continue
            next_depth = depth + 1
            next_path = path + (child,)
            next_types = path_types + (dependency_type,)
            if child not in best:
                if len(best) >= max_nodes:
                    node_truncated = True
                    break
                best[child] = {
                    "claim_id": child,
                    "minimum_depth": next_depth,
                    "dependency_path": list(next_path),
                    "dependency_types": list(next_types),
                }
                queue.append((child, next_depth, next_path, next_types))
            elif next_depth < best[child]["minimum_depth"]:
                best[child] = {
                    "claim_id": child,
                    "minimum_depth": next_depth,
                    "dependency_path": list(next_path),
                    "dependency_types": list(next_types),
                }
                queue.append((child, next_depth, next_path, next_types))
        if node_truncated:
            break

    # Independently detect cycles in the discovered reachable subgraph. A
    # traversal-path-only check can miss a cycle when both endpoints were
    # already discovered through separate branches of the graph.
    reachable = {root, *best.keys()}
    indegree = {node: 0 for node in reachable}
    for source in reachable:
        for target, _kind in adjacency.get(source, set()):
            if target in reachable:
                indegree[target] += 1
    zero_indegree = deque(sorted(node for node, degree in indegree.items() if degree == 0))
    acyclic_count = 0
    while zero_indegree:
        source = zero_indegree.popleft()
        acyclic_count += 1
        for target, _kind in sorted(adjacency.get(source, set()), key=lambda item: (item[0], item[1])):
            if target not in indegree:
                continue
            indegree[target] -= 1
            if indegree[target] == 0:
                zero_indegree.append(target)
    cycle_detected = cycle_detected or acyclic_count != len(reachable)

    truncated = bool(edge_limit_reached or depth_truncated or node_truncated)
    if cycle_detected:
        status = "indeterminate_cycle"
    elif truncated:
        status = "indeterminate_truncated"
    else:
        status = "complete"

    impacted = sorted(
        best.values(),
        key=lambda item: (item["minimum_depth"], item["claim_id"]),
    )
    return {
        "status": status,
        "impact_complete": status == "complete",
        "cycle_detected": cycle_detected,
        "edge_limit_reached": bool(edge_limit_reached),
        "depth_limit_reached": depth_truncated,
        "node_limit_reached": node_truncated,
        "max_nodes": max_nodes,
        "max_depth": max_depth,
        "impacted_claim_count": len(impacted),
        "impacted_claims": impacted,
        "interpretation_limit": (
            "This is a declared-dependency impact projection. It does not prove semantic "
            "entailment, factual truth, or that every transitive claim is invalid."
        ),
    }
