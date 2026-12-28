from types import SimpleNamespace

from app.services.evidence_lineage import assess_corroboration, build_evidence_lineage, find_exact_content_duplicate_candidates



def test_lineage_scope_fails_closed_when_evidence_table_is_unavailable(monkeypatch):
    import sqlalchemy
    from app.services.evidence_lineage import load_evidence_lineage_scope

    class Inspector:
        def get_table_names(self):
            return []

    monkeypatch.setattr(sqlalchemy, "inspect", lambda _bind: Inspector())
    db = SimpleNamespace(get_bind=lambda: object())

    result = load_evidence_lineage_scope(db, "person-lineage-unavailable", ["evidence-1"])

    assert result["evidence_rows"] == []
    assert result["relationships"] == []
    assert result["truncated"] is True
    assert result["has_more"] is True
    assert result["unavailable"] is True
    assert result["reason"] == "evidence_table_unavailable"


def test_parent_evidence_is_shared_origin_even_when_parent_is_not_selected():
    child = SimpleNamespace(id="child", parent_evidence_id="original", original_source_reference=None)
    lineage, independence = build_evidence_lineage([child], [], ["child"])
    assert lineage["child"] == "persisted-lineage:child"
    assert independence["child"] == "shared_origin"


def test_matching_explicit_source_reference_groups_records_without_text_similarity():
    rows = [
        SimpleNamespace(id="a", parent_evidence_id=None, original_source_reference="document://care-plan/7"),
        SimpleNamespace(id="b", parent_evidence_id=None, original_source_reference=" DOCUMENT://CARE-PLAN/7 "),
    ]
    lineage, independence = build_evidence_lineage(rows, [], ["a", "b"])
    assert lineage["a"] == lineage["b"]
    assert independence["a"] == independence["b"] == "shared_origin"


def test_explicit_independent_review_does_not_union_sources():
    rows = [
        SimpleNamespace(id="a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="b", parent_evidence_id=None, original_source_reference=None),
    ]
    relationship = SimpleNamespace(
        source_evidence_id="a",
        related_evidence_id="b",
        source_independence_status="independent",
        origin_group_key=None,
    )
    lineage, independence = build_evidence_lineage(rows, [relationship], ["a", "b"])
    assert lineage == {}
    assert independence == {"a": "independent", "b": "independent"}


def test_non_independent_reviewed_relationship_unifies_lineage_and_overrides_independence():
    rows = [
        SimpleNamespace(id="a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="b", parent_evidence_id=None, original_source_reference=None),
    ]
    relationship = SimpleNamespace(
        source_evidence_id="a",
        related_evidence_id="b",
        source_independence_status="shared_origin",
        origin_group_key="forwarded-message-42",
    )
    lineage, independence = build_evidence_lineage(rows, [relationship], ["a", "b"])
    assert lineage["a"] == lineage["b"]
    assert independence == {"a": "shared_origin", "b": "shared_origin"}


def test_lineage_summary_exposes_explicit_origin_and_limits():
    from app.services.evidence_lineage import summarize_evidence_lineage

    evidence = [
        SimpleNamespace(id="a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="b", parent_evidence_id=None, original_source_reference=None),
    ]
    link = SimpleNamespace(
        source_evidence_id="b",
        related_evidence_id="a",
        source_independence_status="shared_origin",
        origin_group_key="forwarded-note-9",
    )
    result = summarize_evidence_lineage(evidence, [link], ["a", "b"])
    assert result["status"] == "assessed"
    assert len(result["groups"]) == 1
    assert result["groups"][0]["evidence_ids"] == ["a", "b"]
    assert result["groups"][0]["origin_group_keys"] == ["forwarded-note-9"]
    assert "does not prove" in result["interpretation_limit"]


def test_lineage_summary_keeps_reviewed_independent_sources_separate_from_shared_origin():
    from app.services.evidence_lineage import summarize_evidence_lineage

    evidence = [
        SimpleNamespace(id="independent-a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="independent-b", parent_evidence_id=None, original_source_reference=None),
    ]
    link = SimpleNamespace(
        source_evidence_id="independent-a",
        related_evidence_id="independent-b",
        source_independence_status="independent",
        origin_group_key=None,
    )
    result = summarize_evidence_lineage(evidence, [link], ["independent-a", "independent-b"])
    assert len(result["groups"]) == 1
    assert result["groups"][0]["source_independence_status"] == "independent"
    assert result["groups"][0]["basis"] == "explicit_independence_review"
    assert "does not prove" in result["groups"][0]["interpretation_limit"]


def test_selected_siblings_join_through_real_unselected_parent_and_multi_hop_lineage():
    rows = [
        SimpleNamespace(id="root", parent_evidence_id=None, original_source_reference=""),
        SimpleNamespace(id="middle", parent_evidence_id="root", original_source_reference=""),
        SimpleNamespace(id="child-a", parent_evidence_id="middle", original_source_reference=""),
        SimpleNamespace(id="child-b", parent_evidence_id="root", original_source_reference=""),
    ]
    lineage, independence = build_evidence_lineage(
        rows, [], ["child-a", "child-b"]
    )
    assert lineage["child-a"] == lineage["child-b"]
    assert independence == {"child-a": "shared_origin", "child-b": "shared_origin"}


def test_source_reference_on_unselected_ancestor_connects_selected_derivative():
    rows = [
        SimpleNamespace(id="source", parent_evidence_id=None, original_source_reference="record://shared/1"),
        SimpleNamespace(id="derivative", parent_evidence_id="source", original_source_reference=None),
        SimpleNamespace(id="other-copy", parent_evidence_id=None, original_source_reference=" RECORD://SHARED/1 "),
    ]
    lineage, independence = build_evidence_lineage(
        rows, [], ["derivative", "other-copy"]
    )
    assert lineage["derivative"] == lineage["other-copy"]
    assert independence["derivative"] == independence["other-copy"] == "shared_origin"

def test_lineage_scope_follows_unselected_ancestor_source_reference_and_stays_person_scoped():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.core.database import Base
    from app.models.care import Caregiver, Evidence, Person
    from app.models.care_continuity import EvidenceSourceRelationship
    from app.services.evidence_lineage import load_evidence_lineage_scope, summarize_evidence_lineage

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            db.add_all([
                Person(id="lineage-person-a", name="Person A"),
                Person(id="lineage-person-b", name="Person B"),
            ])
            db.flush()
            db.add_all([
                Caregiver(id="lineage-caregiver-a", name="Caregiver A", relationship="family",
                          person_id="lineage-person-a"),
                Caregiver(id="lineage-caregiver-b", name="Caregiver B", relationship="family",
                          person_id="lineage-person-b"),
            ])
            db.flush()
            db.add_all([
                Evidence(id="old-source", person_id="lineage-person-a", type="document",
                         source_text="Original care document", uploaded_by_caregiver_id="lineage-caregiver-a",
                         original_source_reference="  clinic / report / 9  "),
                Evidence(id="selected-derivative", person_id="lineage-person-a", type="summary",
                         source_text="Summary copied from source", uploaded_by_caregiver_id="lineage-caregiver-a",
                         parent_evidence_id="old-source"),
                Evidence(id="sibling-copy", person_id="lineage-person-a", type="forwarded_message",
                         source_text="Forwarded report", uploaded_by_caregiver_id="lineage-caregiver-a",
                         original_source_reference="clinic / report / 9"),
                Evidence(id="private-copy", person_id="lineage-person-b", type="document",
                         source_text="Private unrelated record", uploaded_by_caregiver_id="lineage-caregiver-b",
                         original_source_reference="clinic / report / 9"),
            ])
            db.flush()
            db.add(EvidenceSourceRelationship(
                id="lineage-link", person_id="lineage-person-a",
                source_evidence_id="selected-derivative", related_evidence_id="sibling-copy",
                relationship_type="forwarded_from", source_independence_status="shared_origin",
                origin_group_key="clinic-report-9", rationale="Explicit source lineage",
                reviewed_by_caregiver_id="lineage-caregiver-a",
            ))
            db.commit()

            scope = load_evidence_lineage_scope(db, "lineage-person-a", ["selected-derivative"])
            ids = {row.id for row in scope["evidence_rows"]}
            assert {"old-source", "selected-derivative", "sibling-copy"} <= ids
            assert "private-copy" not in ids
            summary = summarize_evidence_lineage(
                scope["evidence_rows"], scope["relationships"], ["selected-derivative", "sibling-copy"]
            )
            shared = [group for group in summary["groups"] if group["source_independence_status"] == "shared_origin"]
            assert shared
            assert any(set(group["evidence_ids"]) == {"selected-derivative", "sibling-copy"} for group in shared)
            assert scope["truncated"] is False
    finally:
        engine.dispose()



def test_exact_content_duplicates_are_candidates_not_proof_of_shared_origin():
    digest = "a" * 64
    rows = [
        SimpleNamespace(id="copy-a", source_text_sha256=digest),
        SimpleNamespace(id="copy-b", source_text_sha256=digest),
        SimpleNamespace(id="different", source_text_sha256="b" * 64),
        SimpleNamespace(id="invalid-hash", source_text_sha256="not-a-hash"),
    ]
    candidates = find_exact_content_duplicate_candidates(
        rows, ["copy-a", "copy-b", "different", "invalid-hash"]
    )
    assert len(candidates) == 1
    assert candidates[0]["evidence_ids"] == ["copy-a", "copy-b"]
    assert candidates[0]["common_origin_established"] is False
    assert candidates[0]["independent_corroboration_established"] is False
    assert candidates[0]["review_required"] is True


def test_explicit_transfer_source_and_reference_establish_shared_lineage():
    rows = [
        SimpleNamespace(
            id="transfer-a", parent_evidence_id=None, original_source_reference=None,
            transfer_source="family-messaging", transfer_reference="message:884",
        ),
        SimpleNamespace(
            id="transfer-b", parent_evidence_id=None, original_source_reference=None,
            transfer_source=" FAMILY-MESSAGING ", transfer_reference=" MESSAGE:884 ",
        ),
        SimpleNamespace(
            id="transfer-c", parent_evidence_id=None, original_source_reference=None,
            transfer_source="family-messaging", transfer_reference="message:885",
        ),
    ]
    lineage, independence = build_evidence_lineage(rows, [], ["transfer-a", "transfer-b", "transfer-c"])
    assert lineage["transfer-a"] == lineage["transfer-b"]
    assert independence["transfer-a"] == independence["transfer-b"] == "shared_origin"
    # A lone explicit transfer reference still points to an external source
    # family, but must not be grouped with the unrelated message:885 family.
    assert lineage["transfer-c"] != lineage["transfer-a"]
    assert independence["transfer-c"] == "shared_origin"


def test_lineage_scope_discovers_same_person_transfer_family_without_cross_person_leakage():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.core.database import Base
    from app.models.care import Caregiver, Evidence, Person
    from app.services.evidence_lineage import load_evidence_lineage_scope

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            db.add_all([
                Person(id="transfer-person-a", name="Person A"),
                Person(id="transfer-person-b", name="Person B"),
            ])
            db.flush()
            db.add_all([
                Caregiver(id="transfer-caregiver-a", name="Caregiver A", relationship="family", person_id="transfer-person-a"),
                Caregiver(id="transfer-caregiver-b", name="Caregiver B", relationship="family", person_id="transfer-person-b"),
            ])
            db.flush()
            db.add_all([
                Evidence(
                    id="transfer-seed", person_id="transfer-person-a", type="message",
                    source_text="Forwarded account", uploaded_by_caregiver_id="transfer-caregiver-a",
                    transfer_source="family-messaging", transfer_reference="message:884",
                ),
                Evidence(
                    id="transfer-sibling", person_id="transfer-person-a", type="message",
                    source_text="Same forwarded account", uploaded_by_caregiver_id="transfer-caregiver-a",
                    transfer_source=" FAMILY-MESSAGING ", transfer_reference=" MESSAGE:884 ",
                ),
                Evidence(
                    id="transfer-private", person_id="transfer-person-b", type="message",
                    source_text="Other person's private account", uploaded_by_caregiver_id="transfer-caregiver-b",
                    transfer_source="family-messaging", transfer_reference="message:884",
                ),
            ])
            db.commit()
            scope = load_evidence_lineage_scope(db, "transfer-person-a", ["transfer-seed"])
            ids = {row.id for row in scope["evidence_rows"]}
            assert {"transfer-seed", "transfer-sibling"} <= ids
            assert "transfer-private" not in ids
    finally:
        engine.dispose()


def test_corroboration_state_does_not_confuse_independence_with_claim_support():
    from app.services.evidence_lineage import assess_corroboration
    rows = [SimpleNamespace(id="a", parent_evidence_id=None, original_source_reference=None),
            SimpleNamespace(id="b", parent_evidence_id=None, original_source_reference=None)]
    link = SimpleNamespace(source_evidence_id="a", related_evidence_id="b",
        source_independence_status="independent", relationship_type="related", origin_group_key=None)
    result = assess_corroboration(rows, [link], ["a", "b"])
    assert result["status"] == "independent_sources_reviewed_claim_support_unassessed"
    assert result["independent_corroboration_established"] is False
    assert result["review_required"] is True


def test_corroboration_state_requires_explicit_claim_or_detail_relationship():
    from app.services.evidence_lineage import assess_corroboration
    rows = [SimpleNamespace(id="a", parent_evidence_id=None, original_source_reference=None),
            SimpleNamespace(id="b", parent_evidence_id=None, original_source_reference=None)]
    link = SimpleNamespace(source_evidence_id="a", related_evidence_id="b",
        source_independence_status="independent", relationship_type="corroborates", origin_group_key=None)
    result = assess_corroboration(rows, [link], ["a", "b"])
    assert result["status"] == "independent_sources_reviewed_claim_support_unassessed"
    assert result["relationship_labelled_corroborates_pairs"] == [["a", "b"]]
    assert result["independent_corroboration_established"] is False
    assert result["review_required"] is True


def test_corroboration_state_distinguishes_failed_attempt_from_no_assessment():
    from app.services.evidence_lineage import assess_corroboration
    rows = [SimpleNamespace(id="a", parent_evidence_id=None, original_source_reference=None),
            SimpleNamespace(id="b", parent_evidence_id=None, original_source_reference=None)]
    link = SimpleNamespace(source_evidence_id="a", related_evidence_id="b",
        source_independence_status="related", relationship_type="corroboration_attempt_failed",
        origin_group_key="shared-message")
    result = assess_corroboration(rows, [link], ["a", "b"])
    assert result["status"] == "attempted_but_not_corroborated"
    assert result["failed_corroboration_pairs"] == [["a", "b"]]
    assert result["independent_corroboration_established"] is False

    provenance_only = assess_corroboration(rows, [], ["origin-parent", "origin-child"])
    assert provenance_only["status"] == "shared_origin_only"
    assert provenance_only["shared_origin_pairs"] == [["origin-child", "origin-parent"]]
    assert provenance_only["independent_corroboration_established"] is False


def test_corroboration_state_is_indeterminate_when_lineage_is_truncated():
    from app.services.evidence_lineage import assess_corroboration
    result = assess_corroboration([], [], ["a"], lineage_truncated=True)
    assert result["status"] == "indeterminate_due_to_truncated_lineage"
    assert result["review_required"] is True


def test_contradiction_and_generic_related_links_do_not_prove_shared_origin():
    from app.services.evidence_lineage import build_evidence_lineage

    rows = [
        SimpleNamespace(id="a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="b", parent_evidence_id=None, original_source_reference=None),
    ]
    for relationship_type in ("contradicts", "corroborates", "related_to", "duplicates"):
        link = SimpleNamespace(
            source_evidence_id="a",
            related_evidence_id="b",
            source_independence_status="unknown",
            relationship_type=relationship_type,
            origin_group_key=None,
        )
        lineage, independence = build_evidence_lineage(rows, [link], ["a", "b"])
        assert "a" not in lineage and "b" not in lineage, relationship_type
        assert independence["a"] == "independence_not_assessed", relationship_type
        assert independence["b"] == "independence_not_assessed", relationship_type


def test_explicit_shared_origin_status_and_forwarded_from_relationship_group_sources():
    from app.services.evidence_lineage import build_evidence_lineage

    rows = [
        SimpleNamespace(id="a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="b", parent_evidence_id=None, original_source_reference=None),
    ]
    link = SimpleNamespace(
        source_evidence_id="a", related_evidence_id="b",
        source_independence_status="shared_origin", relationship_type="related_to",
        origin_group_key=None,
    )
    lineage, independence = build_evidence_lineage(rows, [link], ["a", "b"])
    assert lineage["a"] == lineage["b"]
    assert independence["a"] == independence["b"] == "shared_origin"

def test_conflicting_independence_reviews_are_order_independent_in_lineage_projection():
    from app.services.evidence_lineage import build_evidence_lineage

    rows = [
        SimpleNamespace(id="a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="b", parent_evidence_id=None, original_source_reference=None),
    ]
    independent = SimpleNamespace(
        source_evidence_id="a", related_evidence_id="b",
        source_independence_status="independent", relationship_type="related",
        origin_group_key=None,
    )
    shared = SimpleNamespace(
        source_evidence_id="b", related_evidence_id="a",
        source_independence_status="shared_origin", relationship_type="forwarded_from",
        origin_group_key="same-message",
    )

    for relationships in ([independent, shared], [shared, independent]):
        lineage, independence = build_evidence_lineage(rows, relationships, ["a", "b"])
        assert lineage["a"] == lineage["b"]
        assert independence == {"a": "independence_conflict", "b": "independence_conflict"}


def test_copied_or_same_origin_status_unifies_lineage():
    rows = [
        SimpleNamespace(id="copied-a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="copied-b", parent_evidence_id=None, original_source_reference=None),
    ]
    relationship = SimpleNamespace(
        source_evidence_id="copied-a",
        related_evidence_id="copied-b",
        source_independence_status="copied_or_same_origin",
        relationship_type="related",
        origin_group_key="copied-source-family",
    )
    lineage, independence = build_evidence_lineage(rows, [relationship], ["copied-a", "copied-b"])
    assert lineage["copied-a"] == lineage["copied-b"]
    assert independence == {"copied-a": "shared_origin", "copied-b": "shared_origin"}

def test_corroboration_does_not_mislabel_generic_relationships_as_shared_origin():
    from app.services.evidence_lineage import assess_corroboration

    rows = [
        SimpleNamespace(id="a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="b", parent_evidence_id=None, original_source_reference=None),
    ]
    link = SimpleNamespace(
        source_evidence_id="a",
        related_evidence_id="b",
        source_independence_status="related",
        relationship_type="contradicts",
        origin_group_key=None,
    )
    result = assess_corroboration(rows, [link], ["a", "b"])
    assert result["status"] == "independence_not_assessed"
    assert result["shared_origin_pairs"] == []
    assert result["unassessed_relationship_pairs"] == [["a", "b"]]
    assert result["independent_source_pairs"] == []
    assert result["independent_corroboration_established"] is False


def test_corroboration_rejects_conflicting_independent_and_shared_origin_reviews():
    from app.services.evidence_lineage import assess_corroboration

    rows = [
        SimpleNamespace(id="a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="b", parent_evidence_id=None, original_source_reference=None),
    ]
    links = [
        SimpleNamespace(
            source_evidence_id="a",
            related_evidence_id="b",
            source_independence_status="independent",
            relationship_type="corroborates",
            origin_group_key=None,
        ),
        SimpleNamespace(
            source_evidence_id="b",
            related_evidence_id="a",
            source_independence_status="shared_origin",
            relationship_type="forwarded_from",
            origin_group_key="same-message",
        ),
    ]
    result = assess_corroboration(rows, links, ["a", "b"])
    assert result["status"] == "conflicting_source_relationships"
    assert result["independent_source_pairs"] == []
    assert result["shared_origin_pairs"] == []
    assert result["conflicting_relationship_pairs"] == [["a", "b"]]
    assert result["source_independence_by_evidence_id"] == {
        "a": "independence_conflict",
        "b": "independence_conflict",
    }
    assert result["independent_corroboration_established"] is False


def test_corroboration_marks_only_explicit_origin_relationships_as_shared():
    from app.services.evidence_lineage import assess_corroboration

    rows = [
        SimpleNamespace(id="a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="b", parent_evidence_id=None, original_source_reference=None),
    ]
    link = SimpleNamespace(
        source_evidence_id="a",
        related_evidence_id="b",
        source_independence_status="shared_origin",
        relationship_type="related",
        origin_group_key="same-document",
    )
    result = assess_corroboration(rows, [link], ["a", "b"])
    assert result["status"] == "shared_origin_only"
    assert result["shared_origin_pairs"] == [["a", "b"]]
    assert result["unassessed_relationship_pairs"] == []
    assert result["independent_corroboration_established"] is False


 

def test_identical_uploaded_document_bytes_share_source_family_even_when_extraction_differs():
    digest = "a" * 64
    rows = [
        SimpleNamespace(
            id="document-upload-a", type="document",
            source_text_sha256="1" * 64, upload_sha256=digest,
        ),
        SimpleNamespace(
            id="document-upload-b", type="document",
            source_text_sha256="2" * 64, upload_sha256=digest,
        ),
    ]
    lineage, independence = build_evidence_lineage(
        rows, [], ["document-upload-a", "document-upload-b"],
    )
    assert lineage["document-upload-a"] == lineage["document-upload-b"]
    assert independence["document-upload-a"] == "shared_origin"
    assert independence["document-upload-b"] == "shared_origin"


def test_matching_extracted_text_or_non_document_upload_hash_does_not_merge_sources():
    digest = "b" * 64
    rows = [
        SimpleNamespace(
            id="document-a", type="document",
            source_text_sha256="c" * 64, upload_sha256=digest,
        ),
        SimpleNamespace(
            id="document-b", type="document",
            source_text_sha256="c" * 64, upload_sha256="d" * 64,
        ),
        SimpleNamespace(
            id="caregiver-report", type="caregiver_report",
            upload_sha256=digest,
        ),
    ]
    lineage, independence = build_evidence_lineage(
        rows, [], ["document-a", "document-b", "caregiver-report"],
    )
    assert "document-a" not in lineage
    assert "document-b" not in lineage
    assert "caregiver-report" not in lineage
    assert independence == {
        "document-a": "independence_not_assessed",
        "document-b": "independence_not_assessed",
        "caregiver-report": "independence_not_assessed",
    }



def test_lineage_scope_discovers_identical_uploaded_document_bytes_without_cross_person_leakage():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.core.database import Base
    from app.models.care import Caregiver, Evidence, Person
    from app.models.collaboration import EvidenceUpload
    from app.services.evidence_lineage import load_evidence_lineage_scope, summarize_evidence_lineage

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    digest = "e" * 64
    try:
        with Session(engine) as db:
            db.add_all([
                Person(id="binary-person-a", name="Person A"),
                Person(id="binary-person-b", name="Person B"),
            ])
            db.flush()
            db.add_all([
                Caregiver(id="binary-caregiver-a", name="Caregiver A", relationship="family", person_id="binary-person-a"),
                Caregiver(id="binary-caregiver-b", name="Caregiver B", relationship="family", person_id="binary-person-b"),
            ])
            db.flush()
            db.add_all([
                Evidence(id="binary-seed", person_id="binary-person-a", type="document",
                         source_text="Extraction version one", uploaded_by_caregiver_id="binary-caregiver-a"),
                Evidence(id="binary-sibling", person_id="binary-person-a", type="document",
                         source_text="Different extraction text", uploaded_by_caregiver_id="binary-caregiver-a"),
                Evidence(id="binary-private", person_id="binary-person-b", type="document",
                         source_text="Private document", uploaded_by_caregiver_id="binary-caregiver-b"),
            ])
            db.flush()
            db.add_all([
                EvidenceUpload(evidence_id="binary-seed", filename="discharge.pdf", mime_type="application/pdf",
                               size_bytes=128, sha256=digest),
                EvidenceUpload(evidence_id="binary-sibling", filename="copy.pdf", mime_type="application/pdf",
                               size_bytes=128, sha256=digest),
                EvidenceUpload(evidence_id="binary-private", filename="private.pdf", mime_type="application/pdf",
                               size_bytes=128, sha256=digest),
            ])
            db.commit()

            scope = load_evidence_lineage_scope(db, "binary-person-a", ["binary-seed"])
            ids = {row.id for row in scope["evidence_rows"]}
            assert {"binary-seed", "binary-sibling"} <= ids
            assert "binary-private" not in ids
            summary = summarize_evidence_lineage(
                scope["evidence_rows"], scope["relationships"], ["binary-seed", "binary-sibling"],
            )
            assert len(summary["groups"]) == 1
            assert summary["groups"][0]["source_independence_status"] == "shared_origin"
    finally:
        engine.dispose()


def test_lineage_summary_never_exports_conflicting_reviews_as_independent():
    from types import SimpleNamespace
    from app.services.evidence_lineage import summarize_evidence_lineage

    rows = [
        SimpleNamespace(id="summary-a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="summary-b", parent_evidence_id=None, original_source_reference=None),
    ]
    relationships = [
        SimpleNamespace(
            source_evidence_id="summary-a", related_evidence_id="summary-b",
            source_independence_status="independent", relationship_type="corroborates",
            origin_group_key=None,
        ),
        SimpleNamespace(
            source_evidence_id="summary-b", related_evidence_id="summary-a",
            source_independence_status="shared_origin", relationship_type="forwarded_from",
            origin_group_key="same-message",
        ),
    ]

    summary = summarize_evidence_lineage(rows, relationships, ["summary-a", "summary-b"])

    assert summary["status"] == "review_required"
    assert summary["review_required"] is True
    assert summary["groups"]
    assert all(
        group["source_independence_status"] != "independent"
        for group in summary["groups"]
    )
    lineage_groups = [
        group for group in summary["groups"]
        if group["basis"] == "persisted_provenance_or_identical_uploaded_document"
    ]
    assert len(lineage_groups) == 1
    assert lineage_groups[0]["source_independence_status"] == "independence_conflict"
    assert not any(group["basis"] == "explicit_independence_review" for group in summary["groups"])


def test_independence_conflict_is_scoped_to_the_same_evidence_pair():
    from types import SimpleNamespace
    from app.services.evidence_lineage import build_evidence_lineage

    rows = [
        SimpleNamespace(id="pair-a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="pair-b", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="pair-c", parent_evidence_id=None, original_source_reference=None),
    ]
    relationships = [
        SimpleNamespace(
            source_evidence_id="pair-a", related_evidence_id="pair-b",
            source_independence_status="independent", relationship_type="corroborates",
            origin_group_key=None,
        ),
        SimpleNamespace(
            source_evidence_id="pair-a", related_evidence_id="pair-c",
            source_independence_status="shared_origin", relationship_type="forwarded_from",
            origin_group_key="source-family-c",
        ),
    ]

    _, independence = build_evidence_lineage(rows, relationships, ["pair-a", "pair-b", "pair-c"])

    assert independence["pair-a"] == "shared_origin"
    assert independence["pair-b"] == "independent"
    assert independence["pair-c"] == "shared_origin"
    assert "independence_conflict" not in independence.values()


def test_explicit_independence_review_cannot_override_shared_parent_provenance():
    from types import SimpleNamespace
    from app.services.evidence_lineage import build_evidence_lineage

    rows = [
        SimpleNamespace(id="parent-source", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="derived-source", parent_evidence_id="parent-source", original_source_reference=None),
    ]
    relationship = SimpleNamespace(
        source_evidence_id="parent-source",
        related_evidence_id="derived-source",
        source_independence_status="independent",
        relationship_type="corroborates",
        origin_group_key=None,
    )

    from app.services.evidence_lineage import summarize_evidence_lineage

    lineage, independence = build_evidence_lineage(
        rows, [relationship], ["parent-source", "derived-source"],
    )
    summary = summarize_evidence_lineage(
        rows, [relationship], ["parent-source", "derived-source"],
    )

    assert lineage["parent-source"] == lineage["derived-source"]
    assert independence == {
        "parent-source": "independence_conflict",
        "derived-source": "independence_conflict",
    }
    assert not any(
        group["basis"] == "explicit_independence_review"
        for group in summary["groups"]
    )


def test_corroboration_rejects_independent_review_contradicted_by_parent_lineage():
    from types import SimpleNamespace
    from app.services.evidence_lineage import assess_corroboration

    rows = [
        SimpleNamespace(id="origin-parent", type="note", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="origin-child", type="note", parent_evidence_id="origin-parent", original_source_reference=None),
    ]
    relationship = SimpleNamespace(
        source_evidence_id="origin-parent",
        related_evidence_id="origin-child",
        source_independence_status="independent",
        relationship_type="corroborates",
        origin_group_key=None,
    )

    result = assess_corroboration(rows, [relationship], ["origin-parent", "origin-child"])

    assert result["status"] == "conflicting_source_relationships"
    assert result["independent_source_pairs"] == []
    assert result["shared_origin_pairs"] == []
    assert result["conflicting_relationship_pairs"] == [["origin-child", "origin-parent"]]
    assert result["source_independence_by_evidence_id"] == {
        "origin-child": "independence_conflict",
        "origin-parent": "independence_conflict",
    }
    assert result["independent_corroboration_established"] is False


def test_independent_status_with_origin_group_key_is_not_independent():
    from types import SimpleNamespace
    from app.services.evidence_lineage import assess_corroboration, build_evidence_lineage

    rows = [
        SimpleNamespace(id="origin-key-a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="origin-key-b", parent_evidence_id=None, original_source_reference=None),
    ]
    relationship = SimpleNamespace(
        source_evidence_id="origin-key-a",
        related_evidence_id="origin-key-b",
        source_independence_status="independent",
        relationship_type="corroborates",
        origin_group_key="same-origin-family",
    )

    lineage, independence = build_evidence_lineage(rows, [relationship], ["origin-key-a", "origin-key-b"])
    result = assess_corroboration(rows, [relationship], ["origin-key-a", "origin-key-b"])

    assert lineage["origin-key-a"] == lineage["origin-key-b"]
    assert independence == {
        "origin-key-a": "independence_conflict",
        "origin-key-b": "independence_conflict",
    }
    assert result["status"] == "conflicting_source_relationships"
    assert result["independent_corroboration_established"] is False


def test_independent_source_count_requires_complete_pairwise_review():
    rows = [
        SimpleNamespace(id="source-a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="source-b", parent_evidence_id=None, original_source_reference=None),
    ]
    independent = SimpleNamespace(
        source_evidence_id="source-a",
        related_evidence_id="source-b",
        relationship_type="independent_of",
        source_independence_status="independent",
        origin_group_key=None,
    )
    reviewed = assess_corroboration(rows, [independent], ["source-a", "source-b"])
    assert reviewed["pairwise_independence_complete"] is True
    assert reviewed["independent_evidence_record_count"] == 2
    assert reviewed["independent_evidence_count_status"] == "pairwise_source_independence_reviewed"

    unreviewed = assess_corroboration(rows, [], ["source-a", "source-b"])
    assert unreviewed["pairwise_independence_complete"] is False
    assert unreviewed["independent_evidence_record_count"] is None
    assert unreviewed["unassessed_relationship_pairs"] == [["source-a", "source-b"]]


def test_three_records_require_review_of_every_pair_before_independent_count():
    rows = [
        SimpleNamespace(id="source-a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="source-b", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="source-c", parent_evidence_id=None, original_source_reference=None),
    ]
    relationships = [
        SimpleNamespace(
            source_evidence_id="source-a", related_evidence_id="source-b",
            relationship_type="independent_of", source_independence_status="independent",
            origin_group_key=None,
        ),
        SimpleNamespace(
            source_evidence_id="source-b", related_evidence_id="source-c",
            relationship_type="independent_of", source_independence_status="independent",
            origin_group_key=None,
        ),
    ]
    result = assess_corroboration(rows, relationships, ["source-a", "source-b", "source-c"])
    assert result["independent_source_pairs"] == [["source-a", "source-b"], ["source-b", "source-c"]]
    assert result["unassessed_relationship_pairs"] == [["source-a", "source-c"]]
    assert result["independent_evidence_record_count"] is None
    assert result["pairwise_independence_complete"] is False


def test_three_family_forwards_from_one_document_are_one_shared_source_family():
    rows = [
        SimpleNamespace(id="hospital-original", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="family-copy-a", parent_evidence_id="hospital-original", original_source_reference=None),
        SimpleNamespace(id="family-copy-b", parent_evidence_id="hospital-original", original_source_reference=None),
        SimpleNamespace(id="family-copy-c", parent_evidence_id="hospital-original", original_source_reference=None),
    ]
    result = assess_corroboration(
        rows, [], ["family-copy-a", "family-copy-b", "family-copy-c"],
    )
    assert result["status"] == "shared_origin_only"
    assert result["shared_origin_pairs"] == [
        ["family-copy-a", "family-copy-b"],
        ["family-copy-a", "family-copy-c"],
        ["family-copy-b", "family-copy-c"],
    ]
    assert result["independent_evidence_record_count"] is None
    assert result["pairwise_independence_complete"] is False




def test_conflicting_source_lineage_reviews_never_produce_independent_count():
    rows = [
        SimpleNamespace(id="source-a", parent_evidence_id=None, original_source_reference=None),
        SimpleNamespace(id="source-b", parent_evidence_id=None, original_source_reference=None),
    ]
    relationships = [
        SimpleNamespace(
            source_evidence_id="source-a", related_evidence_id="source-b",
            relationship_type="corroborates", source_independence_status="independent",
            origin_group_key=None,
        ),
        SimpleNamespace(
            source_evidence_id="source-b", related_evidence_id="source-a",
            relationship_type="forwarded_from", source_independence_status="shared_origin",
            origin_group_key="same-origin",
        ),
    ]
    result = assess_corroboration(rows, relationships, ["source-a", "source-b"])
    assert result["status"] == "conflicting_source_relationships"
    assert result["independent_evidence_record_count"] is None
    assert result["pairwise_independence_complete"] is False
    assert result["conflicting_relationship_pairs"] == [["source-a", "source-b"]]


