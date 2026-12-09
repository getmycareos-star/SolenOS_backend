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
    root_type = str(changed_type or "").strip()
    root_id = str(changed_id or "").strip()
    if not root_type or not root_id:
        raise ValueError("changed_type and changed_id are required")
    if max_nodes < 1 or max_depth < 1:
        raise ValueError("max_nodes and max_depth must be positive")

    reverse = defaultdict(list)
    for edge in relationships:
        rel_type = str(getattr(edge, "relationship_type", "") or "").strip().casefold()
        if rel_type not in DEPENDENCY_RELATIONSHIP_TYPES:
            continue
        source = (str(getattr(edge, "source_type", "") or "").strip(),
                  str(getattr(edge, "source_id", "") or "").strip())
        target = (str(getattr(edge, "target_type", "") or "").strip(),
                  str(getattr(edge, "target_id", "") or "").strip())
        if all(source) and all(target):
            reverse[target].append((source, rel_type, str(getattr(edge, "id", ""))))

    for values in reverse.values():
        values.sort(key=lambda item: (item[0][0], item[0][1], item[1], item[2]))

    queue = deque([(root_type, root_id, 0)])
    visited = {(root_type, root_id)}
    discovered = []
    cycle_detected = False
    depth_truncated = False
    node_truncated = False
    while queue:
        node_type, node_id, depth = queue.popleft()
        children = reverse.get((node_type, node_id), [])
        if children and depth >= max_depth:
            depth_truncated = True
            continue
        for child, rel_type, edge_id in children:
            if child in visited:
                cycle_detected = True
                continue
            if len(visited) >= max_nodes + 1:
                node_truncated = True
                continue
            visited.add(child)
            item = {
                "record_type": child[0],
                "record_id": child[1],
                "dependency_type": rel_type,
                "relationship_id": edge_id,
                "minimum_depth": depth + 1,
            }
            discovered.append(item)
            queue.append((child[0], child[1], depth + 1))

    complete = not (
        incomplete or cycle_detected or depth_truncated or node_truncated
    )
    discovered.sort(key=lambda item: (item["minimum_depth"], item["record_type"], item["record_id"]))
    return {
        "changed_record": {"record_type": root_type, "record_id": root_id},
        "impacted_record_count": len(discovered),
        "impacted_records": discovered,
        "impact_complete": complete,
        "status": "complete" if complete else "incomplete",
        "cycle_detected": cycle_detected,
        "depth_limit_reached": depth_truncated,
        "node_limit_reached": node_truncated,
        "interpretation_limit": (
            "Only explicitly declared dependency relationship types are traversed. "
            "Descriptive links, semantic similarities, and unrecorded workflow dependencies "
            "are not inferred. An incomplete graph cannot be treated as a complete impact set."
        ),
    }
