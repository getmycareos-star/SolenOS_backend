"""Bounded impact traversal for explicitly declared typed care-record dependencies.

Edges point from a dependent record (source) to the prerequisite it consumes
(target). This module never infers dependencies from matching text or timestamps.
"""
from __future__ import annotations

from collections import defaultdict, deque
from typing import Any, Iterable

DEPENDENCY_RELATIONSHIP_TYPES = frozenset({
    "depends_on",
    "derived_from",
    "summarizes",
    "prepared_from",
    "informed_by",
    "supports_decision",
    "supports_assessment",
    "uses_as_evidence",
    # Assessment and supersession are explicit dependency edges too: changing
    # the assessed source or superseded observation invalidates the consumer.
    "assesses",
    "supersedes",
})

def build_typed_record_dependency_impact(
    relationships: Iterable[Any],
    changed_type: str,
    changed_id: str,
    *,
    incomplete: bool = False,
    max_nodes: int = 500,
    max_depth: int = 32,
) -> dict[str, Any]:
    """Return every reachable dependent record within explicit safety bounds.

    A repeated visit is not a cycle: DAGs commonly converge when two records
    consume the same prerequisite. Cycle detection therefore runs separately
    over the complete discovered subgraph using Kahn's algorithm.
    """
    root_type = str(changed_type or "").strip()
    root_id = str(changed_id or "").strip()
    if not root_type or not root_id:
        raise ValueError("changed_type and changed_id are required")
    if max_nodes < 1 or max_depth < 1:
        raise ValueError("max_nodes and max_depth must be positive")

    reverse: dict[tuple[str, str], list[tuple[tuple[str, str], str, str]]] = defaultdict(list)
    for edge in relationships:
        rel_type = str(getattr(edge, "relationship_type", "") or "").strip().casefold()
        if rel_type not in DEPENDENCY_RELATIONSHIP_TYPES:
            continue
        source = (
            str(getattr(edge, "source_type", "") or "").strip(),
            str(getattr(edge, "source_id", "") or "").strip(),
        )
        target = (
            str(getattr(edge, "target_type", "") or "").strip(),
            str(getattr(edge, "target_id", "") or "").strip(),
        )
        if all(source) and all(target):
            reverse[target].append((
                source, rel_type, str(getattr(edge, "id", "") or ""),
            ))

    for values in reverse.values():
        values.sort(key=lambda item: (item[0][0], item[0][1], item[1], item[2]))

    root = (root_type, root_id)
    queue = deque([(root, 0)])
    shortest_depth = {root: 0}
    predecessor: dict[tuple[str, str], tuple[tuple[str, str], str, str]] = {}
    depth_truncated = False
    node_truncated = False

    while queue:
        node, depth = queue.popleft()
        children = reverse.get(node, [])
        if children and depth >= max_depth:
            depth_truncated = True
            continue
        for child, rel_type, edge_id in children:
            if child in shortest_depth:
                # A second route to an already discovered node is normal in a
                # DAG. It is deliberately not classified as a cycle here.
                continue
            if len(shortest_depth) - 1 >= max_nodes:
                node_truncated = True
                continue
            shortest_depth[child] = depth + 1
            predecessor[child] = (node, rel_type, edge_id)
            queue.append((child, depth + 1))

    # Detect cycles only inside the reachable subgraph. Repeated incoming
    # edges and diamond-shaped dependency graphs are valid; Kahn's algorithm
    # distinguishes those from a directed cycle.
    indegree = {node: 0 for node in shortest_depth}
    for target in shortest_depth:
        for source, _rel_type, _edge_id in reverse.get(target, []):
            if source in indegree:
                indegree[source] += 1
    ready = deque(sorted(
        (node for node, degree in indegree.items() if degree == 0),
        key=lambda node: (node[0], node[1]),
    ))
    removed = 0
    while ready:
        node = ready.popleft()
        removed += 1
        for child, _rel_type, _edge_id in reverse.get(node, []):
            if child not in indegree:
                continue
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    cycle_detected = removed != len(indegree)

    discovered = []
    for node, depth in shortest_depth.items():
        if node == root:
            continue
        parent, rel_type, edge_id = predecessor[node]
        discovered.append({
            "record_type": node[0],
            "record_id": node[1],
            "dependency_type": rel_type,
            "relationship_id": edge_id,
            "minimum_depth": depth,
            "dependency_path": [
                {"record_type": item[0], "record_id": item[1]}
                for item in _reconstruct_dependency_path(node, predecessor, root)
            ],
        })
    discovered.sort(key=lambda item: (
        item["minimum_depth"], item["record_type"], item["record_id"],
    ))

    complete = not (
        incomplete or cycle_detected or depth_truncated or node_truncated
    )
    return {
        "changed_record": {"record_type": root_type, "record_id": root_id},
        "impacted_record_count": len(discovered),
        "impacted_records": discovered,
        "impact_complete": complete,
        "status": "complete" if complete else "incomplete",
        "cycle_detected": cycle_detected,
        "depth_limit_reached": depth_truncated,
        "node_limit_reached": node_truncated,
        "max_nodes": max_nodes,
        "max_depth": max_depth,
        "interpretation_limit": (
            "Only explicitly declared dependency relationship types are traversed. "
            "Descriptive links, semantic similarities, and unrecorded workflow dependencies "
            "are not inferred. An incomplete graph cannot be treated as a complete impact set."
        ),
    }


def _reconstruct_dependency_path(
    node: tuple[str, str],
    predecessor: dict[tuple[str, str], tuple[tuple[str, str], str, str]],
    root: tuple[str, str],
) -> list[tuple[str, str]]:
    """Return the deterministic shortest-path node sequence for one result."""
    path = [node]
    current = node
    while current != root:
        previous = predecessor.get(current)
        if previous is None:
            break
        current = previous[0]
        path.append(current)
    path.reverse()
    return path
