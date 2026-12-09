"""Capture immutable prerequisite versions considered during a claim review."""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.models.care_continuity import CareAssertion, CareStateRevision, EvidenceClaimDependency


def build_claim_dependency_snapshot(
    db: Session,
    person_id: str,
    claim_id: str,
    *,
    edge_limit: int = 2000,
    max_nodes: int = 500,
    max_depth: int = 32,
) -> dict[str, Any]:
    """Capture the current transitive prerequisite version vector for one claim.

    Any missing/cross-person endpoint or traversal bound makes the snapshot
    incomplete. A caller must not treat an incomplete snapshot as proof that a
    changed prerequisite was considered.
    """
    edges = (
        db.query(EvidenceClaimDependency)
        .filter(EvidenceClaimDependency.person_id == person_id)
        .order_by(EvidenceClaimDependency.created_at.asc(), EvidenceClaimDependency.id.asc())
        .limit(edge_limit + 1)
        .all()
    )
    edge_truncated = len(edges) > edge_limit
    edges = edges[:edge_limit]
    referenced = {
        str(value)
        for edge in edges
        for value in (edge.claim_id, edge.depends_on_claim_id)
        if value
    }
    existing = {
        str(row[0])
        for row in db.query(CareAssertion.id).filter(
            CareAssertion.person_id == person_id,
            CareAssertion.id.in_(list(referenced or {"__none__"})),
        ).all()
    }
    invalid_edges_by_dependent = defaultdict(list)
    valid_edges = []
    for edge in edges:
        dependent_id = str(edge.claim_id)
        prerequisite_id = str(edge.depends_on_claim_id)
        if dependent_id not in existing or prerequisite_id not in existing:
            invalid_edges_by_dependent[dependent_id].append(edge)
            continue
        valid_edges.append(edge)
    adjacency = defaultdict(list)
    for edge in valid_edges:
        adjacency[str(edge.claim_id)].append(str(edge.depends_on_claim_id))
    for values in adjacency.values():
        values.sort()

    visited = {str(claim_id)}
    queue = deque([(str(claim_id), 0)])
    depth_limited = False
    node_limited = False
    cycle_detected = False
    relevant_invalid_edge_count = 0
    dependencies = set()
    while queue:
        current, depth = queue.popleft()
        relevant_invalid_edge_count += len(invalid_edges_by_dependent.get(current, []))
        prerequisites = adjacency.get(current, [])
        if prerequisites and depth >= max_depth:
            depth_limited = True
            continue
        for prerequisite in prerequisites:
            if prerequisite in visited:
                cycle_detected = True
                continue
            if len(dependencies) >= max_nodes:
                node_limited = True
                continue
            visited.add(prerequisite)
            dependencies.add(prerequisite)
            queue.append((prerequisite, depth + 1))

    rows = (
        db.query(CareAssertion)
        .filter(
            CareAssertion.person_id == person_id,
            CareAssertion.id.in_(list(dependencies or {"__none__"})),
        )
        .all()
    )
    claim_by_id = {str(row.id): row for row in rows}
    revisions = (
        db.query(CareStateRevision)
        .filter(
            CareStateRevision.person_id == person_id,
            CareStateRevision.target_type.in_({"care_assertions", "care_assertion"}),
            CareStateRevision.target_id.in_(list(dependencies or {"__none__"})),
        )
        .order_by(CareStateRevision.changed_at.desc(), CareStateRevision.id.desc())
        .all()
    )
    latest_revision = {}
    for revision in revisions:
        latest_revision.setdefault(str(revision.target_id), revision)

    vector = []
    missing = []
    for dependency_id in sorted(dependencies):
        claim = claim_by_id.get(dependency_id)
        if claim is None:
            missing.append(dependency_id)
            continue
        revision = latest_revision.get(dependency_id)
        vector.append({
            "claim_id": dependency_id,
            "assertion_status": str(claim.assertion_status or ""),
            "revision_number": int(revision.revision_number) if revision else 0,
            "changed_at": revision.changed_at.isoformat() if revision and revision.changed_at else None,
        })

    complete = not (
        edge_truncated or relevant_invalid_edge_count > 0 or depth_limited or node_limited
        or cycle_detected or missing
    )
    return {
        "schema_version": "claim-dependency-snapshot.v1",
        "claim_id": str(claim_id),
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "complete": complete,
        "edge_count_examined": len(edges),
        "invalid_or_cross_person_edge_count": relevant_invalid_edge_count,
        "edge_limit_reached": edge_truncated,
        "node_limit_reached": node_limited,
        "depth_limit_reached": depth_limited,
        "cycle_detected": cycle_detected,
        "missing_dependency_claim_ids": missing,
        "dependency_count": len(vector),
        "dependencies": vector,
        "interpretation_limit": (
            "This immutable vector records the transitive declared claim prerequisites "
            "visible at assessment time. It does not prove semantic entailment or clinical truth."
        ),
    }


def dependency_snapshot_covers_source(
    snapshot: Any,
    source_claim_id: str,
    current_revision_number: int,
    current_assertion_status: str,
) -> bool:
    """Return true only when a complete immutable vector matches the live source."""
    if not isinstance(snapshot, dict):
        return False
    if snapshot.get("schema_version") != "claim-dependency-snapshot.v1" or snapshot.get("complete") is not True:
        return False
    dependencies = snapshot.get("dependencies")
    if not isinstance(dependencies, list):
        return False
    source = next(
        (
            item for item in dependencies
            if isinstance(item, dict) and str(item.get("claim_id")) == str(source_claim_id)
        ),
        None,
    )
    if source is None:
        return False
    try:
        recorded_revision = int(source.get("revision_number", -1))
    except (TypeError, ValueError):
        return False
    return (
        recorded_revision == int(current_revision_number)
        and str(source.get("assertion_status") or "") == str(current_assertion_status or "")
    )
