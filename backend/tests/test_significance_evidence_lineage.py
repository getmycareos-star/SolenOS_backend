import json
from types import SimpleNamespace
from unittest.mock import Mock

from app.core.change_enums import EvidenceStatus, SignificanceVerdict
from app.models.care_continuity import EvidenceReviewRecord
from app.services.significance import (
    _eligible_assessment_events,
    _explicit_reporter_by_evidence_id,
    _functional_impact_details,
    _reviewed_independent_corroborated_events,
    _functional_impact,
    _FUNCTIONAL_EVENT_DOMAINS,
    _FUNCTIONAL_IMPACT_EVENT_TYPES,
    _independent_reporter_count,
    _temporally_comparable_events,
    _persistence_measurement,
    _decide_verdict,
)
from app.core.care_taxonomy import (
    FUNCTIONAL_DOMAINS,
    FUNCTIONAL_EVENT_DOMAINS,
    QUICK_CHECK_IN_CARE_AREAS,
    QUICK_CHECK_IN_FUNCTIONAL_DOMAINS,
)
from datetime import datetime, timezone
from app.services.companion_phase4 import _latest_ids_by_scope


def _event(event_id, caregiver_id, evidence_ids=None, **kwargs):
    values = {
        "id": event_id,
        "person_id": "person-a",
        "status": "recorded",
        "occurred_at": None,
        "occurred_at_precision": "unknown",
        "recorded_at": None,
        "evidence_ids": evidence_ids or [],
        "created_by_caregiver_id": caregiver_id,
        "event_type": "fatigue",
    }
    values.update(kwargs)
    return SimpleNamespace(**values)


def test_independent_reporter_map_does_not_use_evidence_uploader_as_reporter():
    rows = [
        SimpleNamespace(id="evidence-uploaded-by-a", reported_by_caregiver_id=None, uploaded_by_caregiver_id="caregiver-a"),
        SimpleNamespace(id="evidence-reported-by-b", reported_by_caregiver_id="caregiver-b", uploaded_by_caregiver_id="caregiver-a"),
    ]
    reporter_by_id = _explicit_reporter_by_evidence_id(rows)
    assert "evidence-uploaded-by-a" not in reporter_by_id
    assert reporter_by_id == {"evidence-reported-by-b": "caregiver-b"}


def test_eligibility_is_person_scoped_deduplicated_and_excludes_retired_or_future():
    now = datetime(2026, 12, 3, tzinfo=timezone.utc)
    accepted = _event("event-1", "caregiver-1")
    duplicate = _event("event-1", "caregiver-1")
    other_person = _event("event-2", "caregiver-2", person_id="person-b")
    withdrawn = _event("event-3", "caregiver-3", status="withdrawn")
    future = _event(
        "event-4", "caregiver-4",
        occurred_at=datetime(2026, 12, 4, tzinfo=timezone.utc),
        occurred_at_precision="exact",
    )
    result = _eligible_assessment_events(
        [accepted, duplicate, other_person, withdrawn, future], "person-a", now
    )
    assert [event.id for event in result] == ["event-1"]


def test_shared_document_is_not_counted_as_independent_corroboration():
    events = [
        _event("event-1", "caregiver-a", ["document-1"]),
        _event("event-2", "caregiver-b", ["document-1"]),
        _event("event-3", "caregiver-c", ["document-1"]),
    ]
    assert _independent_reporter_count(events) == 1


def test_distinct_sources_and_reporters_are_only_candidate_pairs_without_review():
    events = [
        _event("event-1", "caregiver-a", ["source-a"]),
        _event("event-2", "caregiver-b", ["source-b"]),
    ]
    assert _independent_reporter_count(events) == 2


def test_repeated_entries_by_one_caregiver_do_not_increase_corroboration():
    events = [
        _event("event-1", "caregiver-a", ["source-a"]),
        _event("event-2", "caregiver-a", ["source-b"]),
    ]
    assert _independent_reporter_count(events) == 1


def test_mixed_independent_and_conflicting_source_reviews_keep_conflict_visible():
    from app.models.care_continuity import EvidenceSourceRelationship

    event = _event(
        "event-mixed-lineage", "caregiver-a",
        ["source-a", "source-b", "source-c"],
    )
    relationships = [
        SimpleNamespace(
            id="review-a-b-independent",
            source_evidence_id="source-a", related_evidence_id="source-b",
            relationship_type="corroborates",
            source_independence_status="independent", origin_group_key=None,
        ),
        SimpleNamespace(
            id="review-a-b-shared",
            source_evidence_id="source-b", related_evidence_id="source-a",
            relationship_type="forwarded_from",
            source_independence_status="shared_origin", origin_group_key="same-forwarded-source",
        ),
        SimpleNamespace(
            id="review-b-c-independent",
            source_evidence_id="source-b", related_evidence_id="source-c",
            relationship_type="corroborates",
            source_independence_status="independent", origin_group_key=None,
        ),
    ]
    evidence = [
        SimpleNamespace(id="source-a", reported_by_caregiver_id="caregiver-a"),
        SimpleNamespace(id="source-b", reported_by_caregiver_id="caregiver-b"),
        SimpleNamespace(id="source-c", reported_by_caregiver_id="caregiver-c"),
    ]
    relationship_query = Mock()
    relationship_query.filter.return_value = relationship_query
    relationship_query.all.return_value = relationships
    evidence_query = Mock()
    evidence_query.filter.return_value = evidence_query
    evidence_query.all.return_value = evidence
    db = Mock()
    db.query.side_effect = [relationship_query, evidence_query]

    result = _reviewed_independent_corroborated_events(
        db, "person-a", [event], {"source-a", "source-b", "source-c"},
    )

    assert len(result) == 1
    assert result[0]["status"] == "independence_conflict_requires_review"
    assert result[0]["pairs"][0]["source_evidence_ids"] == ["source-b", "source-c"]
    assert result[0]["conflicting_pairs"] == [{
        "source_evidence_ids": ["source-a", "source-b"],
        "status": "independence_conflict",
    }]




def test_functional_domain_requires_a_structured_event_type():
    structured = _event("event-1", "caregiver-a", event_type="mobility_assistance_required")
    narrative_only = _event("event-2", "caregiver-a", event_type="caregiver_worried_about_walking")
    details = _functional_impact_details([structured, narrative_only])
    assert len(details) == 1
    assert details[0]["domain"] == "mobility"
    assert details[0]["direction"] == "unknown"



def test_approximate_and_legacy_times_do_not_create_temporal_patterns():
    exact = _event(
        "event-exact", "caregiver-a",
        occurred_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        occurred_at_precision="exact",
    )
    date_only = _event(
        "event-date", "caregiver-b",
        occurred_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
        occurred_at_precision="date",
    )
    approximate = _event(
        "event-approx", "caregiver-c",
        occurred_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
        occurred_at_precision="approximate",
    )
    legacy = _event(
        "event-legacy", "caregiver-d",
        occurred_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
        occurred_at_precision="legacy_unverified",
    )
    assert [event.id for event in _temporally_comparable_events(
        [exact, date_only, approximate, legacy]
    )] == ["event-exact", "event-date"]



def test_duplicate_same_source_occurrence_is_not_counted_twice():
    occurred_at = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    first = _event(
        "event-first", "caregiver-a", ["same-source"],
        event_type="fatigue", occurred_at=occurred_at,
        occurred_at_precision="exact",
    )
    duplicate = _event(
        "event-duplicate", "caregiver-b", ["same-source"],
        event_type="fatigue", occurred_at=occurred_at,
        occurred_at_precision="exact",
    )
    result = _eligible_assessment_events(
        [first, duplicate], "person-a",
        datetime(2026, 12, 3, tzinfo=timezone.utc),
    )
    assert [event.id for event in result] == ["event-first"]



def test_functional_event_taxonomy_has_one_explicit_domain_for_every_registered_type():
    assert _FUNCTIONAL_IMPACT_EVENT_TYPES == frozenset(_FUNCTIONAL_EVENT_DOMAINS)
    assert len(_FUNCTIONAL_EVENT_DOMAINS) == 24
    assert set(_FUNCTIONAL_EVENT_DOMAINS.values()) == {
        "mobility",
        "safety",
        "eating_drinking",
        "personal_care",
        "communication",
        "sleep_daily_routine",
        "medication",
        "orientation_daily_activities",
        "social_engagement",
    }
    events = [
        _event(f"event-{event_type}", "caregiver-a", event_type=event_type)
        for event_type in sorted(_FUNCTIONAL_IMPACT_EVENT_TYPES)
    ]
    details = _functional_impact_details(events)
    assert {item["event_type"] for item in details} == set(_FUNCTIONAL_IMPACT_EVENT_TYPES)
    assert {
        item["event_type"]: item["domain"] for item in details
    } == _FUNCTIONAL_EVENT_DOMAINS


def test_functional_event_taxonomy_does_not_promote_unregistered_narrative_labels():
    unregistered = [
        _event("event-1", "caregiver-a", event_type="caregiver_worried_about_walking"),
        _event("event-2", "caregiver-a", event_type="seems_more_confused"),
        _event("event-3", "caregiver-a", event_type="possibly_not_eating_enough"),
    ]
    assert _functional_impact_details(unregistered) == []

def test_event_and_quick_check_in_taxonomies_share_the_registered_domain_vocabulary():
    assert _FUNCTIONAL_EVENT_DOMAINS is FUNCTIONAL_EVENT_DOMAINS
    assert set(FUNCTIONAL_EVENT_DOMAINS.values()).issubset(FUNCTIONAL_DOMAINS)
    assert set(QUICK_CHECK_IN_FUNCTIONAL_DOMAINS) == set(QUICK_CHECK_IN_CARE_AREAS)
    assert set(QUICK_CHECK_IN_FUNCTIONAL_DOMAINS.values()).issubset(FUNCTIONAL_DOMAINS)
    assert FUNCTIONAL_EVENT_DOMAINS["mobility_assistance_required"] == "mobility"
    assert QUICK_CHECK_IN_FUNCTIONAL_DOMAINS["mood_and_behavior"] == "mood_behavior"

def test_quick_check_in_selected_areas_are_traceable_but_not_functional_change_evidence():
    selected = _event(
        "quick-checkin-selected",
        "caregiver-a",
        event_type="quick_daily_checkin",
        description=json.dumps({
            "quick_check_in": {
                "schema_version": 1,
                "kind": "change",
                "selected_areas": ["mobility", "sleep"],
                "scope": "selected_areas_only",
                "epistemic_status": "caregiver_reported",
            }
        }),
    )
    details = _functional_impact_details([selected])
    assert {item["care_area"] for item in details} == {"mobility", "sleep"}
    assert {item["domain"] for item in details} == {"mobility", "sleep_daily_routine"}
    assert all(item["impact_eligible"] is False for item in details)
    assert all(item["epistemic_status"] == "caregiver_reported" for item in details)
    assert _functional_impact([selected]) is False

    overall_only = _event(
        "quick-checkin-overall",
        "caregiver-a",
        event_type="quick_daily_checkin",
        description=json.dumps({
            "quick_check_in": {
                "schema_version": 1,
                "kind": "uncertain",
                "selected_areas": [],
                "scope": "overall_impression_only",
                "epistemic_status": "caregiver_reported",
            }
        }),
    )
    assert _functional_impact_details([overall_only]) == []

def test_persistence_requires_two_exact_or_date_reports_at_least_fourteen_days_apart():
    reports = [
        _event(
            "persistence-day-1", "caregiver-a",
            occurred_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
            occurred_at_precision="date",
        ),
        _event(
            "persistence-day-8", "caregiver-a",
            occurred_at=datetime(2026, 11, 8, tzinfo=timezone.utc),
            occurred_at_precision="exact",
        ),
        _event(
            "persistence-day-16", "caregiver-a",
            occurred_at=datetime(2026, 11, 16, tzinfo=timezone.utc),
            occurred_at_precision="exact",
        ),
        _event(
            "persistence-approximate", "caregiver-a",
            occurred_at=datetime(2026, 11, 20, tzinfo=timezone.utc),
            occurred_at_precision="approximate",
        ),
    ]
    measured = _persistence_measurement(reports)
    assert measured["score"] == 1.0
    assert measured["status"] == "observed_across_distinct_dates"
    assert measured["span_days"] == 15
    assert measured["minimum_days"] == 14
    assert measured["event_ids"] == [
        "persistence-day-1", "persistence-day-8", "persistence-day-16",
    ]

    short_span = _persistence_measurement(reports[:2])
    assert short_span["score"] == 0.0
    assert short_span["status"] == "observed_but_below_minimum_span"

    same_day = _persistence_measurement([
        _event(
            "same-day-one", "caregiver-a",
            occurred_at=datetime(2026, 11, 1, 8, tzinfo=timezone.utc),
            occurred_at_precision="exact",
        ),
        _event(
            "same-day-two", "caregiver-a",
            occurred_at=datetime(2026, 11, 1, 18, tzinfo=timezone.utc),
            occurred_at_precision="exact",
        ),
    ])
    assert same_day["score"] == 0.0
    assert same_day["status"] == "unknown"

    # These two UTC instants fall on different UTC dates but the same local
    # calendar date for their recorded event timezones. They are not evidence
    # of persistence across distinct days.
    same_local_date = _persistence_measurement([
        _event(
            "kiritimati-local-midnight", "caregiver-a",
            occurred_at=datetime(2026, 11, 30, 10, 30, tzinfo=timezone.utc),
            occurred_at_precision="exact",
            occurred_at_timezone="Pacific/Kiritimati",
        ),
        _event(
            "los-angeles-local-evening", "caregiver-b",
            occurred_at=datetime(2026, 12, 2, 7, 30, tzinfo=timezone.utc),
            occurred_at_precision="exact",
            occurred_at_timezone="America/Los_Angeles",
        ),
    ])
    assert same_local_date["distinct_dates"] == ["2026-12-01"]
    assert same_local_date["score"] == 0.0
    assert same_local_date["status"] == "unknown"


def test_persistence_change_type_is_evaluated_by_significance_verdict_logic():
    change = SimpleNamespace(change_type=SimpleNamespace(value="persistence"))
    verdict, confidence = _decide_verdict(
        change,
        baseline_count=1,
        current_count=2,
        magnitude=0.0,
        recurrence=1.0,
        novelty=0.0,
        persistence=1.0,
        corroboration=0.0,
        contextual=0.0,
        functional=0.0,
        evidence_status=EvidenceStatus.REPORTED,
        evidence_confidence=0.6,
    )
    assert verdict == SignificanceVerdict.MEANINGFUL_CANDIDATE
    assert confidence > 0.0



def test_append_only_review_lineage_uses_latest_event_per_natural_scope():
    document_reviews = [
        SimpleNamespace(id="doc-old", analysis_id="analysis-a", candidate_index=0, decision_version=1),
        SimpleNamespace(id="doc-new", analysis_id="analysis-a", candidate_index=0, decision_version=2),
        SimpleNamespace(id="doc-other-candidate", analysis_id="analysis-a", candidate_index=1, decision_version=1),
    ]
    assert _latest_ids_by_scope(
        document_reviews, ("analysis_id", "candidate_index"), order_field="decision_version",
    ) == {"doc-new", "doc-other-candidate"}

    evidence_reviews = [
        SimpleNamespace(id="evidence-old", evidence_id="evidence-a", review_type="source_attribution",
                        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc)),
        SimpleNamespace(id="evidence-new", evidence_id="evidence-a", review_type="source_attribution",
                        created_at=datetime(2026, 12, 2, tzinfo=timezone.utc)),
        SimpleNamespace(id="evidence-independent", evidence_id="evidence-a", review_type="integrity",
                        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc)),
        SimpleNamespace(id="other-evidence", evidence_id="evidence-b", review_type="source_attribution",
                        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc)),
    ]
    assert _latest_ids_by_scope(
        evidence_reviews, ("evidence_id", "review_type"), order_field="created_at",
    ) == {"evidence-new", "evidence-independent", "other-evidence"}

    conflict_events = [
        SimpleNamespace(id="resolution-old", contradiction_id="conflict-a",
                        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc)),
        SimpleNamespace(id="resolution-new", contradiction_id="conflict-a",
                        created_at=datetime(2026, 12, 2, tzinfo=timezone.utc)),
        SimpleNamespace(id="resolution-other", contradiction_id="conflict-b",
                        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc)),
    ]
    assert _latest_ids_by_scope(
        conflict_events, ("contradiction_id",), order_field="created_at",
    ) == {"resolution-new", "resolution-other"}


def test_latest_event_scope_helper_fails_closed_for_missing_scope_identity_and_timestamp_ties():
    rows = [
        SimpleNamespace(id="missing-scope", analysis_id=None, candidate_index=0, created_at=datetime(2026, 12, 1, tzinfo=timezone.utc)),
        SimpleNamespace(id=None, analysis_id="analysis-a", candidate_index=0, created_at=datetime(2026, 12, 1, tzinfo=timezone.utc)),
        SimpleNamespace(id="tied-one", analysis_id="analysis-b", candidate_index=0, created_at=datetime(2026, 12, 1, tzinfo=timezone.utc)),
        SimpleNamespace(id="tied-two", analysis_id="analysis-b", candidate_index=0, created_at=datetime(2026, 12, 1, tzinfo=timezone.utc)),
        SimpleNamespace(id="valid", analysis_id="analysis-c", candidate_index=0, created_at=datetime(2026, 12, 2, tzinfo=timezone.utc)),
    ]
    assert _latest_ids_by_scope(
        rows, ("analysis_id", "candidate_index"), order_field="created_at",
    ) == {"valid"}

def test_reviewed_corroboration_excludes_sources_marked_insufficient_or_contested():
    now = datetime(2026, 12, 4, tzinfo=timezone.utc)
    event = _event(
        "reviewed-pair-event",
        "caregiver-a",
        ["evidence-adequate", "evidence-insufficient"],
        event_type="mobility",
    )
    review = SimpleNamespace(
        id="insufficient-quality-review",
        evidence_id="evidence-insufficient",
        review_type="quality",
        outcome="insufficient",
        created_at=now,
    )
    review_query = Mock()
    review_query.filter.return_value = review_query
    review_query.order_by.return_value = review_query
    review_query.all.return_value = [review]
    db = Mock()
    db.query.return_value = review_query

    result = _reviewed_independent_corroborated_events(
        db,
        "person-a",
        [event],
        {"evidence-adequate", "evidence-insufficient"},
    )
    assert result == []
    db.query.assert_called_once_with(EvidenceReviewRecord)

