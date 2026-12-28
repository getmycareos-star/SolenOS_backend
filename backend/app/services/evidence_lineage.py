"""Conservative source-lineage projection for evidence-grounded assessments.

Shared-source groups come from explicit provenance links or identical uploaded
document bytes (same-person SHA-256). Extracted-text similarity and matching
source text are deliberately excluded: they are not proof of common origin.
"""
from __future__ import annotations

from typing import Any, Iterable


INDEPENDENT_STATUSES = {"independent", "independent_source", "independently_observed"}


def build_evidence_lineage(
    evidence_rows: Iterable[Any],
    relationships: Iterable[Any],
    selected_evidence_ids: Iterable[str],
) -> tuple[dict[str, str], dict[str, str]]:
    """Return stable lineage IDs and independence labels for selected evidence.

    Callers must supply evidence and relationship rows already scoped to one
    authorized person. Parent IDs, original source references, explicit origin
    groups, and reviewed source relationships are provenance links; no content
    similarity is used to assert common origin.
    """
    selected = {str(value) for value in selected_evidence_ids}
    rows = list(evidence_rows)
    # Index every authorized row, not only selected rows. Otherwise a selected
    # derivative and a selected sibling fail to meet at their real parent ID.
    known_ids = {
        str(getattr(row, "id", "") or "")
        for row in rows
        if str(getattr(row, "id", "") or "")
    }
    parent: dict[str, str] = {}

    def find(value: str) -> str:
        parent.setdefault(value, value)
        if parent[value] != value:
            parent[value] = find(parent[value])
        return parent[value]

    def union(left: str, right: str) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            first, second = sorted((left_root, right_root))
            parent[second] = first

    shared_ids: set[str] = set()
    binary_upload_groups: dict[str, list[str]] = {}
    for row in rows:
        evidence_id = str(getattr(row, "id", "") or "")
        if not evidence_id:
            continue
        upload_sha256 = str(getattr(row, "upload_sha256", "") or "").strip().lower()
        if (
            upload_sha256
            and str(getattr(row, "type", "") or "").casefold() == "document"
            and len(upload_sha256) == 64
            and all(char in "0123456789abcdef" for char in upload_sha256)
        ):
            binary_upload_groups.setdefault(upload_sha256, []).append(evidence_id)
        parent_id = str(getattr(row, "parent_evidence_id", "") or "").strip()
        if parent_id:
            # Join to the real parent node when available. Retain an explicit
            # external node when the parent is outside the authorized query.
            union(evidence_id, parent_id if parent_id in known_ids else "parent:" + parent_id)
            if evidence_id in selected:
                shared_ids.add(evidence_id)

        source_ref = str(getattr(row, "original_source_reference", "") or "").strip()
        if source_ref:
            normalized_ref = " ".join(source_ref.split()).casefold()
            if normalized_ref:
                union(evidence_id, "source-ref:" + normalized_ref)
                if evidence_id in selected:
                    shared_ids.add(evidence_id)

        # Explicit transfer metadata is a provenance assertion. Require both
        # transfer source and reference so generic channel labels do not merge
        # unrelated records. This establishes shared lineage, not truth.
        transfer_source = " ".join(str(getattr(row, "transfer_source", "") or "").split()).casefold()
        transfer_reference = " ".join(str(getattr(row, "transfer_reference", "") or "").split()).casefold()
        if transfer_source and transfer_reference:
            union(evidence_id, "transfer-ref:" + transfer_source + ":" + transfer_reference)
            if evidence_id in selected:
                shared_ids.add(evidence_id)

    for evidence_ids in binary_upload_groups.values():
        if len(evidence_ids) < 2:
            continue
        first = min(evidence_ids)
        for evidence_id in evidence_ids:
            union(first, evidence_id)
            if evidence_id in selected:
                shared_ids.add(evidence_id)

    independence: dict[str, str] = {}
    independent_relationship_pairs: set[tuple[str, str]] = set()
    shared_relationship_pairs: set[tuple[str, str]] = set()
    for relationship in relationships:
        left = str(getattr(relationship, "source_evidence_id", "") or "").strip()
        right = str(getattr(relationship, "related_evidence_id", "") or "").strip()
        if not left or not right or left == right:
            continue
        pair = tuple(sorted((left, right)))
        status = str(getattr(relationship, "source_independence_status", "") or "").strip().lower()
        relationship_type = str(getattr(relationship, "relationship_type", "") or "").strip().casefold().replace("-", "_").replace(" ", "_")
        if status in INDEPENDENT_STATUSES:
            independent_relationship_pairs.add(pair)

        # Only explicit provenance/dependency relationships or an explicit
        # shared-origin review establish a shared source. Contradiction,
        # corroboration, generic relatedness, and duplicate-candidate links
        # must not be misread as proof of common origin.
        origin_group_key = str(getattr(relationship, "origin_group_key", "") or "").strip()
        establishes_shared_origin = (
            status in {"shared_origin", "copied_or_same_origin", "dependent", "not_independent"}
            or relationship_type in {"same_origin", "copied_from", "forwarded_from", "derived_from"}
            or bool(origin_group_key)
        )
        if establishes_shared_origin:
            shared_relationship_pairs.add(pair)
            union(left, right)
            for evidence_id in (left, right):
                if evidence_id in selected:
                    shared_ids.add(evidence_id)
            origin_group = str(getattr(relationship, "origin_group_key", "") or "").strip()
            if origin_group:
                node = "origin-group:" + origin_group
                union(left, node)
                union(right, node)

    # Persisted parent/source/binary lineage is also evidence about pair
    # identity. If an explicit independent review claims that two records are
    # separate while the provenance graph connects them to the same origin,
    # treat that exact pair as conflicted rather than letting metadata be
    # silently overridden by the review row.
    for pair in independent_relationship_pairs:
        if find(pair[0]) == find(pair[1]):
            shared_relationship_pairs.add(pair)

    # Independence is a pair-level decision. An evidence item may legitimately
    # be independent of one source and share an origin with another. Mark a
    # conflict only when contradictory reviews address the same unordered pair.
    conflicting_relationship_pairs = independent_relationship_pairs & shared_relationship_pairs
    for evidence_id in selected:
        participates_in_independent = any(evidence_id in pair for pair in independent_relationship_pairs)
        participates_in_shared = any(evidence_id in pair for pair in shared_relationship_pairs)
        participates_in_conflict = any(evidence_id in pair for pair in conflicting_relationship_pairs)
        if participates_in_conflict:
            independence[evidence_id] = "independence_conflict"
        elif participates_in_shared:
            independence[evidence_id] = "shared_origin"
        elif participates_in_independent:
            independence[evidence_id] = "independent"
        else:
            independence[evidence_id] = "independence_not_assessed"

    groups: dict[str, list[str]] = {}
    for evidence_id in selected:
        root = find(evidence_id)
        groups.setdefault(root, []).append(evidence_id)

    lineage = {
        evidence_id: "persisted-lineage:" + min(members)
        for members in groups.values()
        if len(members) > 1
        for evidence_id in members
    }
    # A single selected item with a parent/source reference still carries lineage
    # to a node outside the selected set, and must not be counted as independent.
    for evidence_id in shared_ids:
        if evidence_id in selected:
            # Preserve contradictory reviewed declarations; the lineage edge
            # remains visible, but independence cannot be asserted either way.
            if independence.get(evidence_id) != "independence_conflict":
                independence[evidence_id] = "shared_origin"
            lineage.setdefault(evidence_id, "persisted-lineage:" + evidence_id)

    return lineage, independence




def assess_corroboration(
    evidence_rows: Iterable[Any],
    relationships: Iterable[Any],
    selected_evidence_ids: Iterable[str],
    *,
    lineage_truncated: bool = False,
) -> dict[str, Any]:
    """Return explicit, conservative corroboration state for selected evidence."""
    rows = list(evidence_rows)
    links = list(relationships)
    selected = sorted({str(value).strip() for value in selected_evidence_ids if str(value).strip()})
    if lineage_truncated:
        return {"status": "indeterminate_due_to_truncated_lineage", "evidence_ids_considered": selected,
                "independent_source_pairs": [], "shared_origin_pairs": [], "failed_corroboration_pairs": [],
                "independent_evidence_record_count": None,
                "independent_evidence_count_status": "unavailable_due_to_truncated_lineage",
                "pairwise_independence_complete": False,
                "independent_corroboration_established": False, "review_required": True,
                "interpretation_limit": "The bounded provenance closure was truncated; absence of a relationship cannot be treated as proof of independence or no corroboration."}
    if not selected:
        return {"status": "no_evidence", "evidence_ids_considered": [], "independent_source_pairs": [],
                "shared_origin_pairs": [], "failed_corroboration_pairs": [],
                "independent_evidence_record_count": 0,
                "independent_evidence_count_status": "no_evidence",
                "pairwise_independence_complete": False,
                "independent_corroboration_established": False, "review_required": False,
                "interpretation_limit": "No evidence was supplied for this assessment."}

    selected_set = set(selected)
    lineage_by_id, independence = build_evidence_lineage(rows, links, selected)
    independent_pairs: set[tuple[str, str]] = set()
    shared_pairs: set[tuple[str, str]] = set()
    unassessed_pairs: set[tuple[str, str]] = set()
    failed_pairs: set[tuple[str, str]] = set()
    corroborating_pairs: set[tuple[str, str]] = set()
    independent_relationship_pairs: set[tuple[str, str]] = set()
    shared_relationship_pairs: set[tuple[str, str]] = set()
    shared_origin_statuses = {"shared_origin", "copied_or_same_origin"}
    shared_origin_types = {"same_origin", "copied_from", "forwarded_from", "derived_from"}
    failed_types = {"corroboration_attempt_failed", "not_corroborating", "does_not_corroborate"}
    corroboration_types = {"corroborates", "corroborates_claim", "corroborates_detail", "independently_corroborates"}

    for link in links:
        left = str(getattr(link, "source_evidence_id", "") or "").strip()
        right = str(getattr(link, "related_evidence_id", "") or "").strip()
        if left not in selected_set or right not in selected_set or left == right:
            continue
        pair = tuple(sorted((left, right)))
        source_status = str(getattr(link, "source_independence_status", "") or "").strip().casefold()
        kind = str(getattr(link, "relationship_type", "") or "").strip().casefold().replace("-", "_").replace(" ", "_")
        if kind in failed_types:
            failed_pairs.add(pair)
            continue
        is_independent = source_status in INDEPENDENT_STATUSES
        is_shared_origin = (
            source_status in shared_origin_statuses
            or kind in shared_origin_types
            or bool(getattr(link, "origin_group_key", None))
        )
        if is_independent:
            independent_relationship_pairs.add(pair)
            if kind in corroboration_types:
                corroborating_pairs.add(pair)
        if is_shared_origin:
            shared_relationship_pairs.add(pair)
        if not is_independent and not is_shared_origin:
            unassessed_pairs.add(pair)

    # Explicit provenance lineage (parent/source references, transfer
    # metadata, or identical uploaded bytes) is a shared-origin signal even
    # without a separate relationship row. It also contradicts an independent
    # review for that exact pair.
    for index, left in enumerate(selected):
        left_lineage = lineage_by_id.get(left)
        if not left_lineage:
            continue
        for right in selected[index + 1:]:
            if lineage_by_id.get(right) == left_lineage:
                shared_relationship_pairs.add(tuple(sorted((left, right))))

    # Conflicting reviewed declarations about the same pair cannot be resolved
    # by row order. Remove the pair from both positive classifications.
    conflicting_pairs = independent_relationship_pairs & shared_relationship_pairs
    independent_pairs = independent_relationship_pairs - conflicting_pairs
    shared_pairs = shared_relationship_pairs - conflicting_pairs
    # Missing pairwise review is unknown, not independent. A collection of
    # three records needs an explicit decision for all three pairs before a
    # numeric independent-source count can be reported.
    all_possible_pairs = {
        tuple(sorted((left, right)))
        for index, left in enumerate(selected)
        for right in selected[index + 1:]
    }
    unassessed_pairs.update(
        pair for pair in all_possible_pairs
        if pair not in independent_pairs
        and pair not in shared_pairs
        and pair not in conflicting_pairs
    )
    pairwise_independence_complete = bool(all_possible_pairs) and (
        independent_pairs == all_possible_pairs
        and not shared_pairs
        and not conflicting_pairs
        and not unassessed_pairs
    )
    for left, right in conflicting_pairs:
        independence[left] = "independence_conflict"
        independence[right] = "independence_conflict"

    # Evidence-to-evidence relationships do not carry a claim identifier in
    # this contract. Even a reviewed "corroborates" label therefore cannot
    # establish support for the free-text claim currently being assessed.
    if failed_pairs:
        status, established, review_required = "attempted_but_not_corroborated", False, True
    elif conflicting_pairs:
        status, established, review_required = "conflicting_source_relationships", False, True
    elif shared_pairs and not independent_pairs and not unassessed_pairs:
        status, established, review_required = "shared_origin_only", False, True
    elif independent_pairs:
        status, established, review_required = "independent_sources_reviewed_claim_support_unassessed", False, True
    elif unassessed_pairs:
        status, established, review_required = "independence_not_assessed", False, True
    else:
        status, established, review_required = "corroboration_not_assessed", False, True

    return {"status": status, "evidence_ids_considered": selected,
            "independent_source_pairs": [list(pair) for pair in sorted(independent_pairs)],
            "shared_origin_pairs": [list(pair) for pair in sorted(shared_pairs)],
            "unassessed_relationship_pairs": [list(pair) for pair in sorted(unassessed_pairs)],
            "conflicting_relationship_pairs": [list(pair) for pair in sorted(conflicting_pairs)],
            "failed_corroboration_pairs": [list(pair) for pair in sorted(failed_pairs)],
            "relationship_labelled_corroborates_pairs": [list(pair) for pair in sorted(corroborating_pairs - conflicting_pairs)],
            "independent_evidence_record_count": len(selected) if pairwise_independence_complete else None,
            "independent_evidence_count_status": (
                "pairwise_source_independence_reviewed"
                if pairwise_independence_complete else
                "requires_source_independence_review"
                if len(selected) > 1 else "not_established_for_single_source"
            ),
            "pairwise_independence_complete": pairwise_independence_complete,
            "independent_corroboration_established": established, "review_required": review_required,
            "source_independence_by_evidence_id": {key: independence[key] for key in sorted(independence)},
            "interpretation_limit": "A numeric independent-source count is returned only when every pair has an explicit independent review. Source independence does not prove claim truth; corroboration must be explicitly linked to the particular claim or detail."}


def find_exact_content_duplicate_candidates(
    evidence_rows: Iterable[Any],
    selected_evidence_ids: Iterable[str],
) -> list[dict[str, Any]]:
    """Find identical stored source-text candidates without claiming common origin.

    A stored SHA-256 fingerprint is only a duplicate-content signal. It cannot
    establish who copied whom, whether two reports are independent witnesses,
    or whether the content is true. Independence remains unassessed until a
    source relationship has been reviewed.
    """
    selected = {str(value).strip() for value in selected_evidence_ids if str(value).strip()}
    by_digest: dict[str, list[str]] = {}
    for row in evidence_rows:
        evidence_id = str(getattr(row, "id", "") or "").strip()
        if evidence_id not in selected:
            continue
        digest = str(getattr(row, "source_text_sha256", "") or "").strip().lower()
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            continue
        by_digest.setdefault(digest, []).append(evidence_id)

    candidates = []
    for digest, evidence_ids in sorted(by_digest.items()):
        unique_ids = sorted(set(evidence_ids))
        if len(unique_ids) < 2:
            continue
        candidates.append({
            "status": "exact_content_duplicate_candidate",
            "evidence_ids": unique_ids,
            "source_text_sha256": digest,
            "basis": "matching_stored_source_text_sha256",
            "common_origin_established": False,
            "independent_corroboration_established": False,
            "review_required": True,
            "interpretation_limit": (
                "Identical source text does not prove common origin or independence. "
                "Do not count these records as independent corroboration until source relationships are reviewed."
            ),
        })
    return candidates


def load_evidence_lineage_scope(
    db: Any,
    person_id: str,
    seed_evidence_ids: Iterable[str],
    *,
    max_depth: int = 12,
    max_nodes: int = 250,
    max_relationships: int = 450,
) -> dict[str, Any]:
    """Load a bounded, same-person provenance closure for workflow evidence.

    Uses reflected columns so legacy/partial schemas remain explicitly usable.
    The visible LCR rows are not the lineage boundary: an older unselected
    ancestor may establish that two visible records share an origin. Explicit
    parent/source references, persisted relationships, and exact uploaded
    document bytes can establish shared lineage; extracted-text similarity cannot.
    """
    from types import SimpleNamespace
    from sqlalchemy import MetaData, Table, func, or_, select

    seeds = {str(value).strip() for value in seed_evidence_ids if str(value).strip()}
    if not seeds:
        return {"evidence_rows": [], "relationships": [], "has_more": False, "truncated": False}

    bind = db.get_bind()
    available_tables = set(__import__("sqlalchemy").inspect(bind).get_table_names())
    if "evidence" not in available_tables:
        return {
            "evidence_rows": [], "relationships": [], "has_more": True, "truncated": True,
            "unavailable": True, "reason": "evidence_table_unavailable",
        }
    metadata = MetaData()
    metadata.reflect(bind=bind, only=[
        name for name in ("evidence", "evidence_source_relationships", "evidence_uploads")
        if name in available_tables
    ])
    evidence = metadata.tables["evidence"]
    links = metadata.tables.get("evidence_source_relationships")
    if "id" not in evidence.c or "person_id" not in evidence.c:
        return {
            "evidence_rows": [], "relationships": [], "has_more": True, "truncated": True,
            "unavailable": True, "reason": "evidence_lineage_schema_incomplete",
        }

    evidence_fields = [
        name for name in (
            "id", "person_id", "type", "parent_evidence_id", "original_source_reference",
            "source_text_sha256", "transfer_source", "transfer_reference",
        )
        if name in evidence.c
    ]
    evidence_by_id: dict[str, Any] = {}
    relationships_by_id: dict[str, Any] = {}
    frontier = set(seeds)
    has_more = False
    truncated = False
    depth_limit = max(1, min(max_depth, 20))
    node_limit = max(1, min(max_nodes, 1000))
    relationship_limit = max(1, min(max_relationships, 2000))

    for _depth in range(depth_limit):
        if not frontier or len(evidence_by_id) >= node_limit:
            break
        pending = frontier - set(evidence_by_id)
        available = node_limit - len(evidence_by_id)
        statement = select(*(evidence.c[name] for name in evidence_fields)).where(
            evidence.c.person_id == str(person_id),
            evidence.c.id.in_(sorted(pending)),
        ).limit(available + 1) if pending else None
        found = [dict(row) for row in db.execute(statement).mappings().all()] if statement is not None else []
        if len(found) > available:
            has_more = True
            truncated = True
            found = found[:available]
        for row in found:
            evidence_by_id[str(row["id"])] = SimpleNamespace(**row)

        if len(evidence_by_id) >= node_limit:
            has_more = True
            truncated = True
            break

        current_ids = set(evidence_by_id)
        next_ids: set[str] = set()
        source_refs: set[str] = set()
        transfer_refs: set[tuple[str, str]] = set()
        expansion_rows = [evidence_by_id[evidence_id] for evidence_id in sorted(frontier) if evidence_id in evidence_by_id]
        for row in expansion_rows:
            parent_id = str(getattr(row, "parent_evidence_id", "") or "").strip()
            if parent_id and parent_id not in evidence_by_id:
                next_ids.add(parent_id)
            source_ref = " ".join(str(getattr(row, "original_source_reference", "") or "").split()).casefold()
            if source_ref:
                source_refs.add(source_ref)
            transfer_source = " ".join(str(getattr(row, "transfer_source", "") or "").split()).casefold()
            transfer_reference = " ".join(str(getattr(row, "transfer_reference", "") or "").split()).casefold()
            if transfer_source and transfer_reference:
                transfer_refs.add((transfer_source, transfer_reference))

        if source_refs and "original_source_reference" in evidence.c:
            available = node_limit - len(evidence_by_id)
            if available <= 0:
                has_more = True
                truncated = True
                break
            ref_statement = select(*(evidence.c[name] for name in evidence_fields)).where(
                evidence.c.person_id == str(person_id),
                evidence.c.original_source_reference.isnot(None),
                func.lower(func.trim(evidence.c.original_source_reference)).in_(sorted(source_refs)),
            ).limit(available + 1)
            ref_rows = [dict(row) for row in db.execute(ref_statement).mappings().all()]
            if len(ref_rows) > available:
                has_more = True
                truncated = True
                ref_rows = ref_rows[:available]
            for row in ref_rows:
                evidence_id = str(row["id"])
                if evidence_id not in evidence_by_id:
                    evidence_by_id[evidence_id] = SimpleNamespace(**row)
                    next_ids.add(evidence_id)

        if transfer_refs and {"transfer_source", "transfer_reference"}.issubset(evidence.c.keys()):
            available = node_limit - len(evidence_by_id)
            if available <= 0:
                has_more = True
                truncated = True
                break
            transfer_conditions = [
                (func.lower(func.trim(evidence.c.transfer_source)) == source_name)
                & (func.lower(func.trim(evidence.c.transfer_reference)) == source_reference)
                for source_name, source_reference in sorted(transfer_refs)
            ]
            transfer_statement = select(*(evidence.c[name] for name in evidence_fields)).where(
                evidence.c.person_id == str(person_id),
                evidence.c.transfer_source.isnot(None),
                evidence.c.transfer_reference.isnot(None),
                or_(*transfer_conditions),
            ).limit(available + 1)
            transfer_rows = [dict(row) for row in db.execute(transfer_statement).mappings().all()]
            if len(transfer_rows) > available:
                has_more = True
                truncated = True
                transfer_rows = transfer_rows[:available]
            for row in transfer_rows:
                evidence_id = str(row["id"])
                if evidence_id not in evidence_by_id:
                    evidence_by_id[evidence_id] = SimpleNamespace(**row)
                    next_ids.add(evidence_id)

        if links is not None and {"person_id", "source_evidence_id", "related_evidence_id"}.issubset(links.c.keys()):
            relationship_fields = [
                name for name in (
                    "id", "person_id", "source_evidence_id", "related_evidence_id",
                    "source_independence_status", "origin_group_key", "relationship_type",
                    "rationale", "created_at",
                ) if name in links.c
            ]
            remaining = relationship_limit - len(relationships_by_id)
            if remaining <= 0:
                has_more = True
                truncated = True
                break
            link_statement = select(*(links.c[name] for name in relationship_fields)).where(
                links.c.person_id == str(person_id),
                or_(
                    links.c.source_evidence_id.in_(sorted(current_ids)),
                    links.c.related_evidence_id.in_(sorted(current_ids)),
                ),
            ).limit(remaining + 1)
            link_rows = [dict(row) for row in db.execute(link_statement).mappings().all()]
            if len(link_rows) > remaining:
                has_more = True
                truncated = True
                link_rows = link_rows[:remaining]
            for row in link_rows:
                key = str(row.get("id") or (
                    str(row.get("source_evidence_id")) + ":" + str(row.get("related_evidence_id"))
                    + ":" + str(row.get("relationship_type"))
                ))
                relationships_by_id[key] = SimpleNamespace(**row)
                for linked_id in (row.get("source_evidence_id"), row.get("related_evidence_id")):
                    linked_id = str(linked_id or "").strip()
                    if linked_id and linked_id not in evidence_by_id:
                        next_ids.add(linked_id)
        frontier = next_ids

    if frontier - set(evidence_by_id):
        has_more = True
        truncated = True

    # Include edges between discovered nodes while preserving the hard cap.
    discovered = sorted(evidence_by_id)
    if links is not None and discovered and len(relationships_by_id) < relationship_limit:
        relationship_fields = [
            name for name in (
                "id", "person_id", "source_evidence_id", "related_evidence_id",
                "source_independence_status", "origin_group_key", "relationship_type",
                "rationale", "created_at",
            ) if name in links.c
        ]
        remaining = relationship_limit - len(relationships_by_id)
        statement = select(*(links.c[name] for name in relationship_fields)).where(
            links.c.person_id == str(person_id),
            links.c.source_evidence_id.in_(discovered),
            links.c.related_evidence_id.in_(discovered),
        ).limit(remaining + 1)
        extra = [dict(row) for row in db.execute(statement).mappings().all()]
        if len(extra) > remaining:
            has_more = True
            truncated = True
            extra = extra[:remaining]
        for row in extra:
            key = str(row.get("id") or (
                str(row.get("source_evidence_id")) + ":" + str(row.get("related_evidence_id"))
                + ":" + str(row.get("relationship_type"))
            ))
            relationships_by_id[key] = SimpleNamespace(**row)

    # Discover siblings that are byte-identical uploaded documents. This is
    # stronger than matching extracted text and remains scoped to one person.
    uploads = metadata.tables.get("evidence_uploads")
    if uploads is not None and {"evidence_id", "sha256"}.issubset(uploads.c.keys()) and "type" in evidence.c:
        discovered_ids = sorted(evidence_by_id)
        upload_hashes: dict[str, str] = {}
        if discovered_ids:
            upload_rows = db.execute(
                select(uploads.c.evidence_id, uploads.c.sha256).where(
                    uploads.c.evidence_id.in_(discovered_ids)
                )
            ).all()
            upload_hashes = {
                str(row.evidence_id): str(row.sha256).strip().lower()
                for row in upload_rows if row.sha256
            }
        for evidence_id, row in evidence_by_id.items():
            if evidence_id in upload_hashes:
                setattr(row, "upload_sha256", upload_hashes[evidence_id])
        document_hashes = sorted({
            upload_hashes[evidence_id]
            for evidence_id, row in evidence_by_id.items()
            if str(getattr(row, "type", "") or "").casefold() == "document"
            and evidence_id in upload_hashes
        })
        if document_hashes:
            available = node_limit - len(evidence_by_id)
            if available <= 0:
                has_more = True
                truncated = True
            else:
                sibling_statement = (
                    select(
                        *(evidence.c[name] for name in evidence_fields),
                        uploads.c.sha256.label("upload_sha256"),
                    )
                    .select_from(evidence.join(uploads, evidence.c.id == uploads.c.evidence_id))
                    .where(
                        evidence.c.person_id == str(person_id),
                        evidence.c.type == "document",
                        uploads.c.sha256.in_(document_hashes),
                    )
                    .order_by(evidence.c.id.asc())
                    .limit(available + 1)
                )
                sibling_rows = [dict(row) for row in db.execute(sibling_statement).mappings().all()]
                if len(sibling_rows) > available:
                    has_more = True
                    truncated = True
                    sibling_rows = sibling_rows[:available]
                for row in sibling_rows:
                    evidence_id = str(row.get("id") or "")
                    if evidence_id and evidence_id not in evidence_by_id:
                        evidence_by_id[evidence_id] = SimpleNamespace(**row)

    return {
        "evidence_rows": list(evidence_by_id.values()),
        "relationships": list(relationships_by_id.values()),
        "has_more": has_more,
        "truncated": truncated,
    }

def summarize_evidence_lineage(
    evidence_rows: Iterable[Any],
    relationships: Iterable[Any],
    selected_evidence_ids: Iterable[str],
) -> dict[str, Any]:
    """Human/audit-readable lineage summary for any LCR-facing workflow."""
    evidence_rows = list(evidence_rows)
    relationships = list(relationships)
    selected = sorted({str(value) for value in selected_evidence_ids})
    lineage_by_id, independence_by_id = build_evidence_lineage(
        evidence_rows, relationships, selected
    )
    grouped: dict[str, list[str]] = {}
    for evidence_id, lineage_id in lineage_by_id.items():
        grouped.setdefault(lineage_id, []).append(evidence_id)

    origin_keys: dict[str, set[str]] = {}
    for relationship in relationships:
        origin_key = str(getattr(relationship, "origin_group_key", "") or "").strip()
        if not origin_key:
            continue
        for evidence_id in (
            str(getattr(relationship, "source_evidence_id", "") or ""),
            str(getattr(relationship, "related_evidence_id", "") or ""),
        ):
            if evidence_id in selected:
                origin_keys.setdefault(lineage_by_id.get(evidence_id, ""), set()).add(origin_key)

    groups = []
    for lineage_id, evidence_ids in sorted(grouped.items()):
        ids = sorted(evidence_ids)
        groups.append({
            "lineage_id": lineage_id,
            "evidence_ids": ids,
            "origin_group_keys": sorted(origin_keys.get(lineage_id, set())),
            "source_independence_status": (
                "independence_conflict"
                if any(independence_by_id.get(eid) == "independence_conflict" for eid in ids)
                else "shared_origin"
                if any(independence_by_id.get(eid) == "shared_origin" for eid in ids)
                else "independence_not_assessed"
            ),
            "basis": "persisted_provenance_or_identical_uploaded_document",
            "interpretation_limit": "A source-lineage relationship does not establish that a claim is true.",
        })
    # Report explicit independent-source reviews separately. They are not
    # merged into shared-origin groups and do not establish factual truth.
    independent_pairs: set[tuple[str, str]] = set()
    shared_pairs: set[tuple[str, str]] = set()
    for relationship in relationships:
        status = str(getattr(relationship, "source_independence_status", "") or "").strip().lower()
        relationship_type = str(getattr(relationship, "relationship_type", "") or "").strip().casefold().replace("-", "_").replace(" ", "_")
        left = str(getattr(relationship, "source_evidence_id", "") or "").strip()
        right = str(getattr(relationship, "related_evidence_id", "") or "").strip()
        if left not in selected or right not in selected or left == right:
            continue
        pair = tuple(sorted((left, right)))
        if status in INDEPENDENT_STATUSES:
            independent_pairs.add(pair)
        if (
            status in {"shared_origin", "copied_or_same_origin", "dependent", "not_independent"}
            or relationship_type in {"same_origin", "copied_from", "forwarded_from", "derived_from"}
            or bool(getattr(relationship, "origin_group_key", None))
        ):
            shared_pairs.add(pair)
    # Contradictory reviews or persisted provenance lineage must not be
    # exported as a positive independent pair.
    independent_pairs.difference_update(independent_pairs & shared_pairs)
    independent_pairs = {
        pair for pair in independent_pairs
        if not (
            lineage_by_id.get(pair[0])
            and lineage_by_id.get(pair[0]) == lineage_by_id.get(pair[1])
        )
    }
    for left, right in sorted(independent_pairs):
        groups.append({
            "lineage_id": "reviewed-independent-pair:" + left + ":" + right,
            "evidence_ids": [left, right],
            "origin_group_keys": [],
            "source_independence_status": "independent",
            "basis": "explicit_independence_review",
            "interpretation_limit": "The recorded independence review does not prove either claim is factually true.",
        })
    groups.sort(key=lambda group: (group["source_independence_status"], group["lineage_id"]))
    has_independence_conflict = any(
        status == "independence_conflict" for status in independence_by_id.values()
    )
    return {
        "status": (
            "review_required" if has_independence_conflict
            else "assessed" if selected else "not_assessed"
        ),
        "review_required": has_independence_conflict,
        "evidence_ids_considered": selected,
        "groups": groups,
        "interpretation_limit": (
            "Only explicit parent/source references, persisted reviewed relationships, and exact "
            "same-person uploaded-document SHA-256 matches are used. Extracted-text similarity "
            "does not prove copying, common origin, or independence."
        ),
    }
