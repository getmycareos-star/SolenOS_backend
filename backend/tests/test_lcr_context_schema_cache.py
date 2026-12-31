from sqlalchemy import Column, MetaData, String, Table, create_engine

from app.services.lcr_context import _load_source_schema


def test_lcr_source_schema_is_cached_per_engine_and_reflects_partial_schema():
    _load_source_schema.cache_clear()
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    Table("living_care_records", metadata, Column("id", String, primary_key=True))
    metadata.create_all(engine)

    try:
        first_tables, first_metadata = _load_source_schema(engine)
        first_cache = _load_source_schema.cache_info()
        second_tables, second_metadata = _load_source_schema(engine)
        second_cache = _load_source_schema.cache_info()

        assert "living_care_records" in first_tables
        assert first_tables == second_tables
        assert first_metadata is second_metadata
        assert second_cache.hits == first_cache.hits + 1
        # Partial schemas are still represented; the cache must not pretend
        # absent required care sources are available.
        assert "care_events" not in second_tables
    finally:
        _load_source_schema.cache_clear()
        engine.dispose()


def test_lcr_context_decodes_persisted_jsonlist_text_without_guessing_plain_text():
    from app.services.lcr_context import _safe_value

    assert _safe_value('["evidence-a", "evidence-b"]', "evidence_ids") == ["evidence-a", "evidence-b"]
    assert _safe_value('{"reported": true}', "context_payload") == {"reported": True}
    assert _safe_value("not-json", "evidence_ids") == "not-json"
    assert _safe_value('["not-a-list-field"]', "source_text") == '["not-a-list-field"]'

def test_lcr_context_includes_only_person_scoped_structured_evidence_observations():
    from sqlalchemy import Integer, Text
    from app.services.lcr_context import build_lcr_context

    _load_source_schema.cache_clear()
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    observations = Table(
        "evidence_observations",
        metadata,
        Column("id", String, primary_key=True),
        Column("person_id", String, nullable=False),
        Column("evidence_id", String, nullable=False),
        Column("attribute", String, nullable=False),
        Column("value_text", Text),
        Column("source_span_start", Integer, nullable=False),
        Column("source_span_end", Integer, nullable=False),
    )
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(observations.insert(), [
            {"id": "owner-observation", "person_id": "person-a", "evidence_id": "evidence-a",
             "attribute": "sleep", "value_text": "reported waking overnight",
             "source_span_start": 10, "source_span_end": 37},
            {"id": "private-observation", "person_id": "person-b", "evidence_id": "evidence-b",
             "attribute": "mobility", "value_text": "private mobility detail",
             "source_span_start": 0, "source_span_end": 24},
        ])

    try:
        from sqlalchemy.orm import Session

        with Session(engine) as db:
            context = build_lcr_context(db, "person-a", limit_per_source=10)
        rows = context["sources"]["evidence_observations"]["items"]
        assert [row["id"] for row in rows] == ["owner-observation"]
        assert rows[0]["evidence_id"] == "evidence-a"
        assert rows[0]["source_span_start"] == 10
        assert "private mobility detail" not in str(context)
    finally:
        _load_source_schema.cache_clear()
        engine.dispose()



def test_shared_lcr_context_exposes_provenance_and_explicit_source_lineage():
    from sqlalchemy import Text, DateTime
    from sqlalchemy.orm import Session
    from app.services.lcr_context import build_lcr_context, format_lcr_context_for_prompt

    _load_source_schema.cache_clear()
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    evidence = Table(
        "evidence", metadata,
        Column("id", String, primary_key=True),
        Column("person_id", String, nullable=False),
        Column("type", String),
        Column("source_text", Text),
        Column("original_author", Text),
        Column("original_source_reference", Text),
        Column("parent_evidence_id", String),
        Column("source_text_sha256", String),
        Column("uploaded_at", DateTime),
    )
    links = Table(
        "evidence_source_relationships", metadata,
        Column("id", String, primary_key=True),
        Column("person_id", String, nullable=False),
        Column("source_evidence_id", String, nullable=False),
        Column("related_evidence_id", String, nullable=False),
        Column("relationship_type", String),
        Column("source_independence_status", String),
        Column("origin_group_key", String),
        Column("rationale", Text),
        Column("created_at", DateTime),
    )
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(evidence.insert(), [
            {"id": "evidence-a", "person_id": "person-a", "type": "document",
             "source_text": "First copy of the report.", "original_author": "Clinic",
             "original_source_reference": "clinic-report/42", "parent_evidence_id": None},
            {"id": "evidence-b", "person_id": "person-a", "type": "forwarded_message",
             "source_text": "Forwarded copy of the report.", "original_author": "Family member",
             "original_source_reference": None, "parent_evidence_id": None},
            {"id": "private-evidence", "person_id": "person-b", "type": "document",
             "source_text": "Private record.", "original_author": "Private", "original_source_reference": "private/1", "parent_evidence_id": None},
        ])
        connection.execute(links.insert(), [
            {"id": "link-a-b", "person_id": "person-a", "source_evidence_id": "evidence-b",
             "related_evidence_id": "evidence-a", "relationship_type": "forwarded_from",
             "source_independence_status": "shared_origin", "origin_group_key": "clinic-report-42",
             "rationale": "The message was forwarded from the clinic report."},
            {"id": "private-link", "person_id": "person-b", "source_evidence_id": "private-evidence",
             "related_evidence_id": "evidence-a", "relationship_type": "related_to",
             "source_independence_status": "shared_origin", "origin_group_key": "private",
             "rationale": "Must not leak across people."},
        ])

    try:
        with Session(engine) as db:
            context = build_lcr_context(db, "person-a", limit_per_source=10)
            prompt = format_lcr_context_for_prompt(context)
        rows = context["sources"]["evidence"]["items"]
        assert {row["id"] for row in rows} == {"evidence-a", "evidence-b"}
        assert next(row for row in rows if row["id"] == "evidence-a")["original_author"] == "Clinic"
        lineage = context["evidence_lineage"]
        assert lineage["status"] == "assessed_bounded_subset"
        assert any(set(group["evidence_ids"]) == {"evidence-a", "evidence-b"} for group in lineage["groups"])
        assert "clinic-report-42" in prompt
        assert "Private record." not in prompt
    finally:
        _load_source_schema.cache_clear()
        engine.dispose()


def test_shared_lcr_context_runs_semantic_relationship_review_over_full_person_scoped_assertions():
    from datetime import datetime, timezone, timedelta
    import hashlib
    import json
    from sqlalchemy import DateTime, JSON, Text, Integer
    from sqlalchemy.orm import Session
    from app.services.lcr_context import build_lcr_context

    _load_source_schema.cache_clear()
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    assertions = Table(
        "care_assertions", metadata,
        Column("id", String, primary_key=True),
        Column("person_id", String, nullable=False),
        Column("subject_type", String),
        Column("subject_id", String),
        Column("field", String),
        Column("assertion_kind", String),
        Column("asserted_value", Text),
        Column("source_label", String),
        Column("source_text", Text),
        Column("source_context", JSON),
        Column("epistemic_state", String),
        Column("assertion_status", String),
        Column("observed_at", DateTime(timezone=True)),
        Column("recorded_at", DateTime(timezone=True)),
        Column("event_time_text", Text),
        Column("evidence_ids", JSON),
    )
    dependencies = Table(
        "evidence_claim_dependencies", metadata,
        Column("id", String, primary_key=True),
        Column("person_id", String, nullable=False),
        Column("claim_id", String, nullable=False),
        Column("depends_on_claim_id", String, nullable=False),
        Column("dependency_type", String),
    )
    reassessments = Table(
        "care_dependency_reassessments", metadata,
        Column("id", String, primary_key=True),
        Column("person_id", String, nullable=False),
        Column("dependent_type", String, nullable=False),
        Column("dependent_id", String, nullable=False),
        Column("outcome_status", String, nullable=False),
        Column("supersedes_id", String),
        Column("review_rationale", Text),
        Column("created_at", DateTime(timezone=True)),
    )
    metadata.create_all(engine)
    now = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
    with engine.begin() as connection:
        candidate_id = hashlib.sha256("::".join(sorted(("semantic-a", "semantic-b"))).encode("utf-8")).hexdigest()[:24]
        connection.execute(reassessments.insert(), [{
            "id": "semantic-review-pending", "person_id": "person-a",
            "dependent_type": "semantic_relationship_candidate", "dependent_id": candidate_id,
            "outcome_status": "review_required", "supersedes_id": None,
            "review_rationale": json.dumps({
                "left_assertion_id": "semantic-a", "right_assertion_id": "semantic-b",
                "candidate_relation": "possible_contextual_difference",
                "temporal_status": "within_observation_window",
                "context_status": "context_differs",
                "reporter_relation": "different_reporters",
            }),
            "created_at": now,
        }])
        connection.execute(assertions.insert(), [
            {
                "id": "semantic-a", "person_id": "person-a", "subject_type": "care_recipient",
                "subject_id": "recipient-a", "field": "breathing", "assertion_kind": "time_bound_observation",
                "asserted_value": "shortness of breath", "source_label": "Caregiver One",
                "source_text": "Caregiver reported shortness of breath during the morning.",
                "source_context": {"setting": "home", "activity": "rest"},
                "epistemic_state": "reported", "assertion_status": "reported",
                "observed_at": now - timedelta(days=2), "recorded_at": now,
                "event_time_text": "two days ago", "evidence_ids": [],
            },
            {
                "id": "semantic-b", "person_id": "person-a", "subject_type": "care_recipient",
                "subject_id": "recipient-a", "field": "breathing", "assertion_kind": "time_bound_observation",
                "asserted_value": "difficulty breathing", "source_label": "Caregiver Two",
                "source_text": "A second caregiver noticed difficulty breathing.",
                "source_context": {"setting": "clinic", "activity": "walking"},
                "epistemic_state": "reported", "assertion_status": "reported",
                "observed_at": now - timedelta(days=1), "recorded_at": now + timedelta(hours=3),
                "event_time_text": "yesterday", "evidence_ids": [],
            },
            {
                "id": "semantic-private", "person_id": "person-b", "subject_type": "care_recipient",
                "subject_id": "recipient-a", "field": "breathing", "assertion_kind": "time_bound_observation",
                "asserted_value": "difficulty breathing", "source_label": "Private",
                "source_text": "Must never appear in person A's semantic review.",
                "source_context": {"setting": "home"}, "epistemic_state": "reported",
                "assertion_status": "reported", "observed_at": now, "recorded_at": now,
                "event_time_text": None, "evidence_ids": [],
            },
        ])

    try:
        with Session(engine) as db:
            context = build_lcr_context(db, "person-a", limit_per_source=1)
        evaluation = context["semantic_relationship_evaluation"]
        assert evaluation["status"] == "candidate_evaluation_complete"
        assert evaluation["candidate_count"] == 1
        candidate = evaluation["candidates"][0]
        assert {candidate["left_assertion_id"], candidate["right_assertion_id"]} == {"semantic-a", "semantic-b"}
        assert candidate["reporter_relation"] == "different_reporters"
        assert candidate["context_status"] == "context_differs"
        assert candidate["recording_delay_hours"] == 3.0
        assert candidate["correction_review_status"] == "correction_review_required"
        assert candidate["semantic_relationship_review_required"] is True
        assert all(
            "semantic_relationship_candidates" in row
            for row in context["sources"]["assertions"]["items"]
        )
        assert "semantic-private" not in str(context)
        with Session(engine) as db:
            no_lexical_match = build_lcr_context(
                db, "person-a", limit_per_source=1, query="phrase not present in this record",
            )
        assert no_lexical_match["sources"]["assertions"]["items"] == []
        assert no_lexical_match["semantic_relationship_evaluation"]["candidate_count"] == 1
    finally:
        _load_source_schema.cache_clear()
        engine.dispose()


def test_shared_lcr_context_hides_handoffs_and_timeline_items_with_pending_correction_review():
    from sqlalchemy import DateTime, JSON, Text
    from sqlalchemy.orm import Session
    from app.services.lcr_context import build_lcr_context

    _load_source_schema.cache_clear()
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    handoffs = Table(
        "caregiver_handoffs", metadata,
        Column("id", String, primary_key=True),
        Column("person_id", String, nullable=False),
        Column("responsibility_type", String),
        Column("scope", Text),
        Column("context", JSON),
        Column("acceptance_status", String),
        Column("timestamp", DateTime(timezone=True)),
        Column("created_at", DateTime(timezone=True)),
    )
    timeline = Table(
        "care_timeline_entries", metadata,
        Column("id", String, primary_key=True),
        Column("person_id", String, nullable=False),
        Column("source_type", String),
        Column("source_id", String),
        Column("entry_type", String),
        Column("title", String),
        Column("summary", Text),
        Column("occurred_at", DateTime(timezone=True)),
        Column("evidence_ids", JSON),
        Column("epistemic_status", String),
        Column("is_projection", String),
        Column("created_at", DateTime(timezone=True)),
    )
    reassessments = Table(
        "care_dependency_reassessments", metadata,
        Column("id", String, primary_key=True),
        Column("person_id", String, nullable=False),
        Column("dependent_type", String, nullable=False),
        Column("dependent_id", String, nullable=False),
        Column("outcome_status", String, nullable=False),
        Column("supersedes_id", String),
    )
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(handoffs.insert(), [
            {"id": "handoff-reviewed", "person_id": "person-a", "responsibility_type": "medication",
             "scope": "morning medication", "context": "reviewed after correction", "acceptance_status": "accepted"},
            {"id": "handoff-pending", "person_id": "person-a", "responsibility_type": "mobility",
             "scope": "walking support", "context": "must not remain current-looking", "acceptance_status": "accepted"},
        ])
        connection.execute(timeline.insert(), [
            {"id": "timeline-reviewed", "person_id": "person-a", "entry_type": "care_change",
             "title": "Reviewed timeline item", "summary": "Rechecked after correction."},
            {"id": "timeline-pending", "person_id": "person-a", "entry_type": "care_change",
             "title": "Pending timeline item", "summary": "Must be withheld pending review."},
        ])
        connection.execute(reassessments.insert(), [
            {"id": "h-review-required", "person_id": "person-a", "dependent_type": "caregiver_handoff",
             "dependent_id": "handoff-reviewed", "outcome_status": "review_required"},
            {"id": "h-in-progress", "person_id": "person-a", "dependent_type": "caregiver_handoff",
             "dependent_id": "handoff-reviewed", "outcome_status": "in_progress", "supersedes_id": "h-review-required"},
            {"id": "h-reviewed", "person_id": "person-a", "dependent_type": "caregiver_handoff",
             "dependent_id": "handoff-reviewed", "outcome_status": "reviewed_current", "supersedes_id": "h-in-progress"},
            {"id": "h-pending", "person_id": "person-a", "dependent_type": "caregiver_handoff",
             "dependent_id": "handoff-pending", "outcome_status": "review_required"},
            {"id": "t-review-required", "person_id": "person-a", "dependent_type": "care_timeline_entry",
             "dependent_id": "timeline-reviewed", "outcome_status": "review_required"},
            {"id": "t-reviewed", "person_id": "person-a", "dependent_type": "care_timeline_entry",
             "dependent_id": "timeline-reviewed", "outcome_status": "reviewed_current", "supersedes_id": "t-review-required"},
            {"id": "t-pending", "person_id": "person-a", "dependent_type": "care_timeline_entry",
             "dependent_id": "timeline-pending", "outcome_status": "review_required"},
        ])

    try:
        with Session(engine) as db:
            context = build_lcr_context(db, "person-a", only_sources={"handoffs", "timeline"})
        assert [item["id"] for item in context["sources"]["handoffs"]["items"]] == ["handoff-reviewed"]
        assert [item["id"] for item in context["sources"]["timeline"]["items"]] == ["timeline-reviewed"]
    finally:
        _load_source_schema.cache_clear()
        engine.dispose()


def test_person_wide_incomplete_dependency_barrier_withholds_every_handoff_projection():
    from datetime import datetime, timezone
    from sqlalchemy import DateTime, JSON, Text
    from sqlalchemy.orm import Session
    from app.services.lcr_context import build_lcr_context

    _load_source_schema.cache_clear()
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    handoffs = Table(
        "caregiver_handoffs", metadata,
        Column("id", String, primary_key=True),
        Column("person_id", String, nullable=False),
        Column("responsibility_type", String),
        Column("scope", Text),
        Column("context", Text),
        Column("acceptance_status", String),
    )
    daily = Table(
        "daily_intelligence", metadata,
        Column("id", String, primary_key=True),
        Column("person_id", String, nullable=False),
        Column("intelligence_date", DateTime(timezone=True)),
        Column("daily_summary", Text),
        Column("source_revision_vector", JSON),
        Column("generated_at", DateTime(timezone=True)),
    )
    reassessments = Table(
        "care_dependency_reassessments", metadata,
        Column("id", String, primary_key=True),
        Column("person_id", String, nullable=False),
        Column("dependent_type", String, nullable=False),
        Column("dependent_id", String, nullable=False),
        Column("outcome_status", String, nullable=False),
        Column("supersedes_id", String),
    )
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(handoffs.insert(), [
            {"id": "handoff-must-be-withheld", "person_id": "person-a",
             "responsibility_type": "care", "scope": "daily support",
             "context": "dependency graph incomplete", "acceptance_status": "accepted"},
        ])
        connection.execute(daily.insert(), [
            {"id": "daily-summary-must-be-withheld", "person_id": "person-a",
             "intelligence_date": datetime(2026, 12, 1, tzinfo=timezone.utc),
             "daily_summary": "Summary built before dependency graph was complete.",
             "source_revision_vector": []},
        ])
        connection.execute(reassessments.insert(), [
            {"id": "global-pending", "person_id": "person-a",
             "dependent_type": "__all_consumers__", "dependent_id": "*",
             "outcome_status": "review_required"},
        ])
    try:
        with Session(engine) as db:
            context = build_lcr_context(db, "person-a", only_sources={"handoffs", "daily_intelligence"})
        assert context["sources"]["handoffs"]["items"] == []
        assert context["sources"]["handoffs"]["returned_count"] == 0
        assert context["sources"]["daily_intelligence"]["items"] == []
        assert context["sources"]["daily_intelligence"]["returned_count"] == 0
    finally:
        _load_source_schema.cache_clear()
        engine.dispose()
