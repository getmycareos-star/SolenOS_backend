from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import os
import pytest

from app.services.semantic_relationship_evaluation import evaluate_semantic_relationship_candidates


def assertion(id, value, **kwargs):
    base = dict(
        id=id, person_id="person-a", subject_type="person", subject_id="patient-1",
        field="breathing", assertion_kind="current_state", asserted_value=value,
        source_text=value, source_context={}, assertion_status="reported",
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        observed_at=None, superseded_by_assertion_id=None,
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_finds_unlinked_alias_relationship_as_review_candidate():
    rows = [
        assertion("a", "shortness of breath"),
        assertion("b", "difficulty breathing"),
    ]
    result = evaluate_semantic_relationship_candidates(rows, person_id="person-a")
    assert result["candidate_count"] == 1
    assert result["candidates"][0]["candidate_relation"] == "possible_same_topic_or_duplicate_report"
    assert result["candidates"][0]["requires_human_review"] is True


def test_negation_difference_is_candidate_contradiction_not_resolution():
    rows = [
        assertion("a", "breathing difficulty"),
        assertion("b", "no breathing difficulty"),
    ]
    result = evaluate_semantic_relationship_candidates(rows, person_id="person-a", minimum_token_overlap=0.2)
    assert result["candidate_count"] == 1
    assert result["candidates"][0]["candidate_relation"] == "possible_contradiction"
    assert result["candidates"][0]["does_not_establish_truth_or_causation"] is True


def test_distinct_event_windows_are_not_collapsed_into_a_current_conflict():
    rows = [
        assertion("a", "poor appetite", occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc)),
        assertion("b", "not eating", occurred_at=datetime(2026, 3, 1, tzinfo=timezone.utc)),
    ]
    result = evaluate_semantic_relationship_candidates(rows, person_id="person-a", minimum_token_overlap=0.1)
    assert result["candidate_count"] == 1
    assert result["candidates"][0]["temporal_status"] == "different_observation_windows"
    assert result["candidates"][0]["candidate_relation"] == "possible_temporal_recurrence_or_change"


def test_cross_person_rows_never_enter_candidate_comparison():
    rows = [
        assertion("a", "confusion"),
        assertion("private", "confusion", person_id="person-b"),
    ]
    result = evaluate_semantic_relationship_candidates(rows, person_id="person-a")
    assert result["assertions_considered"] == 1
    assert result["candidate_count"] == 0


def test_correction_chain_and_retired_assertions_are_not_compared_as_current():
    rows = [
        assertion("old", "confusion", assertion_status="superseded", superseded_by_assertion_id="new"),
        assertion("new", "confusion"),
        assertion("withdrawn", "confusion", assertion_status="withdrawn"),
    ]
    result = evaluate_semantic_relationship_candidates(rows, person_id="person-a")
    assert result["assertions_considered"] == 1
    assert result["candidate_count"] == 0


def test_missing_event_times_are_explicitly_unresolved_and_bound_is_fail_closed():
    rows = [
        assertion("a", "confusion", occurred_at=None),
        assertion("b", "confusion", occurred_at=None),
        assertion("c", "confusion", occurred_at=None),
    ]
    result = evaluate_semantic_relationship_candidates(rows, person_id="person-a", max_pairs=1)
    assert result["status"] == "indeterminate_truncated"
    assert result["truncated"] is True
    assert all(item["temporal_status"] == "event_time_unresolved" for item in result["candidates"])


def test_not_eating_is_a_positive_reduced_intake_report_not_a_negation():
    rows = [
        assertion("a", "poor appetite"),
        assertion("b", "not eating"),
    ]
    result = evaluate_semantic_relationship_candidates(
        rows, person_id="person-a", minimum_token_overlap=0.1,
    )
    assert result["candidate_count"] == 1
    assert result["candidates"][0]["candidate_relation"] != "possible_contradiction"


@pytest.mark.skipif(
    not (os.environ.get("DATABASE_URL") or os.environ.get("TEST_POSTGRES_URL") or os.environ.get("SOLENOS_BENCHMARK_DATABASE_URL")),
    reason="requires the migrated PostgreSQL integration database",
)
def test_postgres_adversarial_person_scope_conflict_correction_and_partial_retrieval():
    import uuid
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.models.care import Person
    from app.models.care_continuity import CareAssertion

    database_url = (os.environ.get("DATABASE_URL") or os.environ.get("TEST_POSTGRES_URL") or os.environ["SOLENOS_BENCHMARK_DATABASE_URL"])
    if database_url.startswith("postgresql+psycopg://"):
        database_url = database_url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:10]
    person_a, person_b = f"sem-a-{suffix}", f"sem-b-{suffix}"
    ids = [f"sem-{label}-{suffix}" for label in ("old", "current", "conflict", "foreign", "partial")]
    try:
        with Session() as db:
            db.add_all([Person(id=person_a, name="Semantic test A"), Person(id=person_b, name="Semantic test B")])
            db.flush()
            db.add_all([
                CareAssertion(
                    id=ids[0], person_id=person_a, subject_type="person", subject_id=person_a,
                    field="breathing", assertion_kind="current_state", asserted_value="breathing difficulty",
                    source_label="Caregiver A", assertion_status="superseded", epistemic_state="reported",
                    source_context={"setting": "home"},
                ),
                CareAssertion(
                    id=ids[1], person_id=person_a, subject_type="person", subject_id=person_a,
                    field="breathing", assertion_kind="current_state", asserted_value="breathing difficulty",
                    source_label="Caregiver A", assertion_status="reported", epistemic_state="reported",
                    source_context={"setting": "home"},
                ),
                CareAssertion(
                    id=ids[2], person_id=person_a, subject_type="person", subject_id=person_a,
                    field="breathing", assertion_kind="current_state", asserted_value="no breathing difficulty",
                    source_label="Caregiver B", assertion_status="reported", epistemic_state="reported",
                    source_context={"setting": "clinic"},
                ),
                CareAssertion(
                    id=ids[3], person_id=person_b, subject_type="person", subject_id=person_b,
                    field="breathing", assertion_kind="current_state", asserted_value="breathing difficulty",
                    source_label="Caregiver C", assertion_status="reported", epistemic_state="reported",
                    source_context={"setting": "home"},
                ),
                CareAssertion(
                    id=ids[4], person_id=person_a, subject_type="person", subject_id=person_a,
                    field="breathing", assertion_kind="current_state", asserted_value="breathing difficulty",
                    source_label="Caregiver A", assertion_status="reported", epistemic_state="reported",
                    source_context={"setting": "home"},
                ),
            ])
            db.commit()

        # New session proves the candidates are built from durable PostgreSQL rows.
        with Session() as db:
            persisted = db.query(CareAssertion).filter(CareAssertion.id.in_(ids)).all()
            result = evaluate_semantic_relationship_candidates(
                persisted, person_id=person_a, minimum_token_overlap=0.1, max_pairs=1,
            )
            assert result["status"] == "indeterminate_truncated"
            assert result["truncated"] is True
            assert result["assertions_considered"] == 4
            assert all(item["left_assertion_id"] != ids[3] and item["right_assertion_id"] != ids[3]
                       for item in result["candidates"])
            assert ids[0] not in {item["left_assertion_id"] for item in result["candidates"]}
            assert ids[0] not in {item["right_assertion_id"] for item in result["candidates"]}
    finally:
        with Session() as db:
            db.query(CareAssertion).filter(CareAssertion.id.in_(ids)).delete(synchronize_session=False)
            db.query(Person).filter(Person.id.in_([person_a, person_b])).delete(synchronize_session=False)
            db.commit()
        engine.dispose()


def test_overlapping_observation_windows_are_distinguished_from_separate_reports():
    rows = [
        assertion(
            "window-a", "shortness of breath",
            occurred_at=None,
            observed_at=None,
            source_context={
                "observation_window_start": "2026-01-01T08:00:00Z",
                "observation_window_end": "2026-01-01T12:00:00Z",
                "setting": "home",
            },
        ),
        assertion(
            "window-b", "difficulty breathing",
            occurred_at=None,
            observed_at=None,
            source_context={
                "observation_window_start": "2026-01-01T11:00:00Z",
                "observation_window_end": "2026-01-01T14:00:00Z",
                "setting": "clinic",
            },
        ),
    ]
    result = evaluate_semantic_relationship_candidates(
        rows, person_id="person-a", minimum_token_overlap=0.1,
    )
    candidate = result["candidates"][0]
    assert candidate["temporal_status"] == "overlapping_observation_windows"
    assert candidate["event_gap_days"] == 0
    assert candidate["context_status"] == "context_differs"


def test_recording_time_is_reported_but_never_substituted_for_missing_event_time():
    rows = [
        assertion("delayed-a", "confusion", occurred_at=None, observed_at=None,
                  recorded_at=datetime(2026, 1, 1, tzinfo=timezone.utc)),
        assertion("delayed-b", "confusion", occurred_at=None, observed_at=None,
                  recorded_at=datetime(2026, 1, 2, tzinfo=timezone.utc)),
    ]
    result = evaluate_semantic_relationship_candidates(rows, person_id="person-a")
    candidate = result["candidates"][0]
    assert candidate["temporal_status"] == "event_time_unresolved"
    assert candidate["recording_delay_hours"] == 24


def test_iso_event_time_text_is_parsed_but_relative_free_text_stays_unresolved():
    rows = [
        assertion("event-text-a", "confusion", occurred_at=None, observed_at=None,
                  event_time_text="2026-01-01T09:00:00Z"),
        assertion("event-text-b", "confusion", occurred_at=None, observed_at=None,
                  event_time_text="2026-01-02T09:00:00+00:00"),
    ]
    parsed = evaluate_semantic_relationship_candidates(rows, person_id="person-a")
    assert parsed["candidates"][0]["temporal_status"] == "within_observation_window"

    unresolved_rows = [
        assertion("relative-a", "confusion", occurred_at=None, observed_at=None,
                  event_time_text="two days before discharge"),
        assertion("relative-b", "confusion", occurred_at=None, observed_at=None,
                  event_time_text="the following morning"),
    ]
    unresolved = evaluate_semantic_relationship_candidates(unresolved_rows, person_id="person-a")
    assert unresolved["candidates"][0]["temporal_status"] == "event_time_unresolved"


def test_same_field_alone_does_not_manufacture_semantic_relationship():
    rows = [
        assertion("unrelated-a", "shortness of breath"),
        assertion("unrelated-b", "leg swelling"),
    ]
    result = evaluate_semantic_relationship_candidates(
        rows, person_id="person-a", minimum_token_overlap=0.12,
    )
    assert result["candidate_count"] == 0
