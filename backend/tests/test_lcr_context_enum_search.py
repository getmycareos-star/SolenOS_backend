"""Regression coverage for PostgreSQL enum columns in shared LCR lexical search."""
from sqlalchemy import Column, Enum as SAEnum, Float, MetaData, String, Text, Table, or_, select
from sqlalchemy.dialects import postgresql

from app.services.lcr_context import _apply_text_search_filter, _text_search_predicates


def test_uncertainty_assessment_enum_is_cast_before_ilike():
    metadata = MetaData()
    table = Table(
        "uncertainty_assessments",
        metadata,
        Column("epistemic_state", SAEnum("known", "uncertain", "missing", name="epistemicstate")),
        Column("gap_reason", SAEnum("absent", "not_provided", name="gapreason")),
        Column("confidence", Float),
    )

    predicates = _text_search_predicates(table, "uncertainty_assessments", ["uncertain"])
    compiled = str(or_(*predicates).compile(dialect=postgresql.dialect()))

    assert "CAST(uncertainty_assessments.epistemic_state AS VARCHAR) ILIKE" in compiled
    assert "CAST(uncertainty_assessments.gap_reason AS VARCHAR) ILIKE" in compiled
    assert "confidence" not in compiled


def test_evidence_observation_enum_is_cast_but_text_fields_remain_searchable():
    metadata = MetaData()
    table = Table(
        "evidence_observations",
        metadata,
        Column("epistemic_status", SAEnum("unverified", "uncertain", "unknown", name="epistemicstatus")),
        Column("source_passage", Text),
    )

    predicates = _text_search_predicates(table, "evidence_observations", ["uncertain"])
    compiled = str(or_(*predicates).compile(dialect=postgresql.dialect()))

    assert "CAST(evidence_observations.epistemic_status AS VARCHAR) ILIKE" in compiled
    assert "evidence_observations.source_passage ILIKE" in compiled

def test_postgresql_native_enum_search_predicate_executes():
    """Execute the casted lexical predicate against a real PostgreSQL ENUM."""
    import os
    import uuid

    import pytest
    from sqlalchemy import create_engine, select

    # CI may expose the disposable PostgreSQL DSN under the benchmark- or
    # test-specific variable while the regular DATABASE_URL is unset or points
    # at a local unit-test adapter. Prefer any explicitly configured PostgreSQL
    # DSN; never silently skip this integration case when one is available.
    candidates = [
        os.environ.get("DATABASE_URL", ""),
        os.environ.get("SOLENOS_BENCHMARK_DATABASE_URL", ""),
        os.environ.get("TEST_POSTGRES_URL", ""),
    ]
    database_url = next(
        (value for value in candidates if value.startswith((
            "postgresql://", "postgresql+psycopg://", "postgresql+psycopg2://",
        ))),
        "",
    )
    if database_url.startswith("postgresql+psycopg://"):
        database_url = database_url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    if not database_url:
        pytest.skip("requires a real PostgreSQL DATABASE_URL, SOLENOS_BENCHMARK_DATABASE_URL, or TEST_POSTGRES_URL")

    suffix = uuid.uuid4().hex[:16]
    metadata = MetaData()
    table = Table(
        f"lcr_enum_search_{suffix}",
        metadata,
        Column(
            "epistemic_state",
            SAEnum("known", "uncertain", "missing", name=f"lcr_epistemicstate_{suffix}"),
        ),
        Column("gap_reason", Text),
    )
    engine = create_engine(database_url, pool_pre_ping=True)
    try:
        metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(table.insert(), [
                {"epistemic_state": "uncertain", "gap_reason": None},
                {"epistemic_state": "known", "gap_reason": "unrelated fixture"},
            ])
            predicates = _text_search_predicates(
                table, "uncertainty_assessments", ["uncertain"]
            )
            matched = connection.execute(
                select(table.c.epistemic_state).where(or_(*predicates))
            ).scalars().all()
            assert matched == ["uncertain"]
    finally:
        metadata.drop_all(engine)
        engine.dispose()



def test_postgres_query_does_not_return_unsearchable_source_rows():
    """A topic query must not receive every row from a source with no searchable fields."""
    import os
    import uuid

    import pytest
    from sqlalchemy import create_engine

    database_url = os.environ.get("DATABASE_URL", "")
    if database_url.startswith("postgresql+psycopg://"):
        database_url = database_url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    if not database_url.startswith(("postgresql://", "postgresql+psycopg2://")):
        pytest.skip("requires a real PostgreSQL DATABASE_URL")

    table_name = f"lcr_unsearchable_source_{uuid.uuid4().hex[:16]}"
    metadata = MetaData()
    table = Table(
        table_name,
        metadata,
        Column("id", String, primary_key=True),
        Column("person_id", String, nullable=False),
        Column("private_payload", Text),
    )
    engine = create_engine(database_url, pool_pre_ping=True)
    try:
        metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(table.insert(), [
                {"id": "unrelated-1", "person_id": "person-a", "private_payload": "unrelated care detail"},
                {"id": "unrelated-2", "person_id": "person-a", "private_payload": "another unrelated detail"},
            ])
            statement = select(table.c.id).where(table.c.person_id == "person-a")
            statement, searchable = _apply_text_search_filter(
                statement, table, "legacy_source_without_search_fields", ["medication"]
            )
            assert searchable is False
            assert connection.execute(statement).scalars().all() == []
    finally:
        metadata.drop_all(engine)
        engine.dispose()



def test_postgres_unsearchable_optional_source_marks_projection_incomplete(monkeypatch):
    """An unsearchable optional source must make the projection incomplete even when no required source is missing."""
    import os
    import uuid

    import pytest
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    import app.services.lcr_context as lcr_context
    from app.services.lcr_context import _load_source_schema, build_lcr_context, format_lcr_context_for_prompt

    database_url = os.environ.get("DATABASE_URL", "")
    if database_url.startswith("postgresql+psycopg://"):
        database_url = database_url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    if not database_url.startswith(("postgresql://", "postgresql+psycopg2://")):
        pytest.skip("requires a real PostgreSQL DATABASE_URL")

    monkeypatch.setattr(
        lcr_context,
        "SOURCE_SPECS",
        {"evidence_reviews": lcr_context.SOURCE_SPECS["evidence_reviews"]},
    )
    schema = "lcr_unsearchable_" + uuid.uuid4().hex[:16]
    engine = create_engine(database_url, pool_pre_ping=True)
    connection = engine.connect()
    try:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        connection.exec_driver_sql(f'SET search_path TO "{schema}"')
        connection.exec_driver_sql(
            "CREATE TABLE evidence_review_records (id VARCHAR PRIMARY KEY, person_id VARCHAR NOT NULL, private_payload TEXT)"
        )
        connection.exec_driver_sql(
            "INSERT INTO evidence_review_records (id, person_id, private_payload) VALUES ('review-a', 'person-a', 'unrelated detail')"
        )
        _load_source_schema.cache_clear()
        with Session(bind=connection) as db:
            context = build_lcr_context(db, "person-a", query="medication")
        assert context["sources"]["evidence_reviews"]["status"] == "unsearchable"
        assert "evidence_reviews" in context["failed_sources"]
        assert "evidence_reviews" in context["failed_optional_sources"]
        assert context["missing_required_sources"] == []
        assert context["missing_optional_sources"] == []
        assert context["retrieval_scan_complete"] is False
        assert context["retrieval_projection_complete"] is False
        assert context["history_coverage"] == "partial_search_coverage"
        prompt_context = format_lcr_context_for_prompt(context)
        assert '"history_coverage":"partial_search_coverage"' in prompt_context
        # Empty source sections are intentionally omitted from the record
        # stream; the metadata header must still expose the source as
        # unsearchable so Companion cannot interpret the empty result as
        # evidence that no matching care information exists.
        assert '"source_type":"evidence_reviews","status":"unsearchable"' in prompt_context
        assert "cannot be searched for this topic" in prompt_context
    finally:
        _load_source_schema.cache_clear()
        connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        connection.close()
        engine.dispose()


def test_written_multi_year_duration_is_not_used_as_a_lexical_care_filter():
    from app.services.lcr_context import _query_search_terms

    assert _query_search_terms(
        "What changed in the last two years?",
        temporal_window={"start": "2024-01-01T00:00:00+00:00", "end": "2026-01-01T00:00:00+00:00"},
    ) == []


def test_multi_year_temporal_search_preserves_actual_care_topic_terms():
    from app.services.lcr_context import _query_search_terms

    assert _query_search_terms(
        "What changed after the fall in the past three years?",
        temporal_window={"start": "2023-01-01T00:00:00+00:00", "end": "2026-01-01T00:00:00+00:00"},
    ) == ["fall"]


def test_unbounded_lexical_query_keeps_ordinary_number_words():
    from app.services.lcr_context import _query_search_terms

    assert _query_search_terms("two falls overnight") == ["two", "falls", "overnight"]


def test_correction_original_and_corrected_text_are_searchable():
    """Historical corrections must be retrievable by either side of the correction."""
    metadata = MetaData()
    table = Table(
        "corrections",
        metadata,
        Column("original_text", Text),
        Column("corrected_text", Text),
        Column("reason", Text),
    )

    predicates = _text_search_predicates(table, "corrections", ["dosage"])
    compiled = str(or_(*predicates).compile(dialect=postgresql.dialect()))

    assert "corrections.original_text ILIKE" in compiled
    assert "corrections.corrected_text ILIKE" in compiled
    assert "corrections.reason ILIKE" in compiled


def test_lcr_context_serializes_python_enum_values_as_stable_strings():
    from enum import Enum
    from app.services.lcr_context import _safe_value

    class GapReason(Enum):
        NOT_PROVIDED = "not_provided"

    class GapStatus(Enum):
        OPEN = "open"

    assert _safe_value(GapReason.NOT_PROVIDED, "gap_reason") == "not_provided"
    assert _safe_value(GapStatus.OPEN, "lifecycle_status") == "open"
