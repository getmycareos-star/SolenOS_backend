"""Pure adversarial tests for the independent longitudinal interpretation evaluator."""
from types import SimpleNamespace

from app.models.care import CareEvent, Evidence
from app.models.care_continuity import CareAssertion, EvidenceObservation, EvidenceReviewRecord
from app.services.delta_engine import evaluate_longitudinal_interpretations


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return self.rows[0] if self.rows else None

    def all(self):
        return list(self.rows)


class _ScopedDB:
    """Small query double; production scoping remains in SQL expressions."""

    def __init__(self, rows_by_entity):
        self.rows_by_entity = rows_by_entity

    def query(self, *entities):
        return _Rows(self.rows_by_entity.get(entities[0], []))


def _db_rows(**rows):
    return _ScopedDB({
        CareEvent: rows.get("care_events", []),
        Evidence: rows.get("evidence", []),
        EvidenceReviewRecord: rows.get("evidence_reviews", []),
        CareAssertion: rows.get("assertions", []),
        EvidenceObservation: rows.get("observations", []),
        EvidenceObservation.id: rows.get("observation_successors", []),
    })


def _item(**overrides):
    value = {
        "authoritative_change_id": "change-1",
        "domain": "nutrition",
        "name": "eating",
        "change_type": "increase",
        "classification": "potential_worsening",
        "certainty": "candidate",
        "evidence_supported": True,
        "claim_supported": True,
        "source_reference_status": "matched",
        "baseline_coverage_status": "covered",
        "current_coverage_status": "covered",
        "source_record_refs": [
            {"record_type": "care_event", "record_id": "event-1", "source_excerpt": "Ate less at dinner."}
        ],
    }
    value.update(overrides)
    return value


def test_supported_interpretation_requires_linked_evidence_and_complete_coverage():
    item = _item()
    result = evaluate_longitudinal_interpretations([item])
    assert result["overall_status"] == "supported"
    assert item["interpretation_status"] == "supported"
    assert item["interpretation_caregiver_visible"] is True
    assert item["interpretation_supporting_evidence_ids"] == ["event-1"]


def test_missing_source_is_withheld_as_insufficient_evidence():
    item = _item(source_record_refs=[])
    result = evaluate_longitudinal_interpretations([item])
    assert result["overall_status"] == "unsupported"
    assert item["interpretation_status"] == "insufficient_evidence"
    assert item["interpretation_caregiver_visible"] is False
    assert item["interpretation_supporting_evidence_ids"] == []


def test_conflicting_reports_are_preserved_without_selecting_a_winner():
    item = _item(
        change_type="conflicting",
        classification="conflicting",
        source_record_refs=[
            {"record_type": "care_event", "record_id": "report-a"},
            {"record_type": "care_event", "record_id": "report-b"},
        ],
    )
    result = evaluate_longitudinal_interpretations([item])
    assert result["overall_status"] == "conflicting"
    assert item["interpretation_status"] == "conflicting"
    assert item["interpretation_contradictory_evidence_ids"] == ["report-a", "report-b"]
    assert item["interpretation_caregiver_visible"] is True


def test_explicitly_historical_evidence_is_not_presented_as_current():
    item = _item(historical_only=True)
    result = evaluate_longitudinal_interpretations([item])
    assert result["overall_status"] == "stale_evidence"
    assert item["interpretation_status"] == "stale_evidence"
    assert item["interpretation_caregiver_visible"] is False


def test_incomplete_baseline_downgrades_interpretation_to_partial_support():
    item = _item(baseline_coverage_status="unknown")
    result = evaluate_longitudinal_interpretations([item])
    assert result["overall_status"] == "partially_supported"
    assert item["interpretation_status"] == "partially_supported"
    assert item["interpretation_caregiver_visible"] is True


def test_failed_source_verification_is_unsupported_even_with_a_reference():
    item = _item(evidence_supported=False, claim_supported=False)
    result = evaluate_longitudinal_interpretations([item])
    assert result["overall_status"] == "unsupported"
    assert item["interpretation_status"] == "unsupported"
    assert item["interpretation_caregiver_visible"] is False


def test_evaluator_does_not_mutate_source_references_or_create_a_care_record():
    refs = [{"record_type": "care_event", "record_id": "event-original", "source_excerpt": "Original observation."}]
    item = _item(source_record_refs=refs)
    result = evaluate_longitudinal_interpretations([item])
    assert item["source_record_refs"] == refs
    assert result["source_evidence_mutated"] is False
    assert result["creates_competing_care_record"] is False

def test_complete_comparison_with_no_emitted_change_is_not_mislabeled_insufficient():
    result = evaluate_longitudinal_interpretations(
        [], history_coverage={"complete": True}
    )
    assert result["overall_status"] == "no_change_detected"
    assert result["caregiver_visible"] is False
    assert result["counts"]["no_change_detected"] == 1

def test_invalid_source_reference_overrides_conflicting_interpretation():
    item = _item(
        change_type="conflicting",
        classification="conflicting",
        source_record_refs=[
            {"record_type": "unknown_source_type", "record_id": "unverifiable-report"},
            {"record_type": "unregistered_source_type", "record_id": "unverifiable-report-2"},
        ],
    )
    result = evaluate_longitudinal_interpretations([item], db=object(), person_id="person-1")
    assert result["overall_status"] == "unsupported"
    assert item["interpretation_status"] == "unsupported"
    assert item["interpretation_caregiver_visible"] is False
    assert item["interpretation_supporting_evidence_ids"] == []
    assert item["interpretation_invalid_source_ids"] == ["unverifiable-report", "unverifiable-report-2"]


def test_adverse_latest_evidence_review_blocks_longitudinal_interpretation():
    evidence = SimpleNamespace(
        evidence_status="active",
        epistemic_status="reported",
    )
    review = SimpleNamespace(
        evidence_id="evidence-contested",
        review_type="reliability",
        outcome="contested",
        created_at=datetime(2026, 12, 8, tzinfo=timezone.utc),
    )
    item = _item(source_record_refs=[
        {"record_type": "evidence", "record_id": "evidence-contested"}
    ])
    result = evaluate_longitudinal_interpretations(
        [item],
        db=_db_rows(evidence=[evidence], evidence_reviews=[review]),
        person_id="person-1",
    )
    assert result["overall_status"] == "stale_evidence"
    assert item["interpretation_status"] == "stale_evidence"
    assert item["interpretation_caregiver_visible"] is False
    assert item["interpretation_review_blocked_evidence_ids"] == ["evidence-contested"]
    assert "source-reliability review" in item["interpretation_uncertainty_justification"]


def test_assertion_interpretation_is_blocked_when_its_upstream_evidence_is_contested():
    assertion = SimpleNamespace(
        assertion_status="accepted",
        epistemic_state="reported",
        evidence_ids=["evidence-assertion-contested"],
        source_event_id=None,
        review_after_days=None,
        observed_at=None,
    )
    evidence = SimpleNamespace(
        evidence_status="active",
        epistemic_status="reported",
    )
    review = SimpleNamespace(
        evidence_id="evidence-assertion-contested",
        review_type="reliability",
        outcome="contested",
        created_at=datetime(2026, 12, 8, tzinfo=timezone.utc),
    )
    item = _item(source_record_refs=[
        {"record_type": "care_assertion", "record_id": "claim-with-contested-source"}
    ])
    result = evaluate_longitudinal_interpretations(
        [item],
        db=_db_rows(
            assertions=[assertion],
            evidence=[evidence],
            evidence_reviews=[review],
        ),
        person_id="person-1",
    )
    assert result["overall_status"] == "stale_evidence"
    assert item["interpretation_review_blocked_evidence_ids"] == ["evidence-assertion-contested"]


def test_event_interpretation_is_blocked_when_its_linked_evidence_is_withdrawn():
    event = SimpleNamespace(status="recorded", evidence_ids=["evidence-event-withdrawn"])
    evidence = SimpleNamespace(
        evidence_status="withdrawn",
        epistemic_status="reported",
    )
    item = _item(source_record_refs=[
        {"record_type": "care_event", "record_id": "event-withdrawn-source"}
    ])
    result = evaluate_longitudinal_interpretations(
        [item],
        db=_db_rows(care_events=[event], evidence=[evidence]),
        person_id="person-1",
    )
    assert result["overall_status"] == "stale_evidence"
    assert item["interpretation_stale_source_ids"] == ["event-withdrawn-source"]


def test_withdrawn_care_assertion_cannot_support_a_longitudinal_interpretation():
    assertion = SimpleNamespace(
        assertion_status="withdrawn",
        epistemic_state="reported",
        evidence_ids=[],
        source_event_id=None,
        review_after_days=None,
        observed_at=None,
    )
    item = _item(source_record_refs=[
        {"record_type": "care_assertion", "record_id": "claim-withdrawn"}
    ])
    result = evaluate_longitudinal_interpretations(
        [item], db=_db_rows(assertions=[assertion]), person_id="person-1"
    )
    assert result["overall_status"] == "stale_evidence"
    assert item["interpretation_status"] == "stale_evidence"
    assert item["interpretation_caregiver_visible"] is False


def test_replacement_observation_is_not_stale_merely_because_it_supersedes_an_older_observation():
    observation = SimpleNamespace(
        epistemic_status="reported",
        supersedes_observation_id="observation-old",
        evidence_id="evidence-1",
    )
    parent_evidence = SimpleNamespace(evidence_status="active")
    item = _item(source_record_refs=[
        {"record_type": "evidence_observation", "record_id": "observation-new"}
    ])
    result = evaluate_longitudinal_interpretations(
        [item],
        db=_db_rows(observations=[observation], evidence=[parent_evidence]),
        person_id="person-1",
    )
    assert result["overall_status"] == "supported"
    assert item["interpretation_status"] == "supported"


def test_observation_with_a_later_successor_is_not_current_longitudinal_support():
    observation = SimpleNamespace(
        epistemic_status="reported",
        supersedes_observation_id=None,
        evidence_id="evidence-1",
    )
    parent_evidence = SimpleNamespace(evidence_status="active")
    item = _item(source_record_refs=[
        {"record_type": "evidence_observation", "record_id": "observation-old"}
    ])
    result = evaluate_longitudinal_interpretations(
        [item],
        db=_db_rows(
            observations=[observation],
            evidence=[parent_evidence],
            observation_successors=[object()],
        ),
        person_id="person-1",
    )
    assert result["overall_status"] == "stale_evidence"
    assert item["interpretation_status"] == "stale_evidence"


def test_care_assertion_with_missing_upstream_evidence_is_unsupported():
    assertion = SimpleNamespace(
        assertion_status="accepted",
        epistemic_state="reported",
        evidence_ids=["missing-evidence"],
        source_event_id=None,
        review_after_days=None,
        observed_at=None,
    )
    item = _item(source_record_refs=[
        {"record_type": "care_assertion", "record_id": "claim-with-missing-source"}
    ])
    result = evaluate_longitudinal_interpretations(
        [item], db=_db_rows(assertions=[assertion]), person_id="person-1"
    )
    assert result["overall_status"] == "unsupported"
    assert item["interpretation_status"] == "unsupported"
    assert item["interpretation_invalid_source_ids"] == ["claim-with-missing-source"]


def test_malformed_care_assertion_source_lineage_is_not_treated_as_unlinked_support():
    assertion = SimpleNamespace(
        assertion_status="accepted",
        epistemic_state="reported",
        evidence_ids="{not-valid-json",
        source_event_id=None,
        review_after_days=None,
        observed_at=None,
    )
    item = _item(source_record_refs=[
        {"record_type": "care_assertion", "record_id": "claim-malformed-lineage"}
    ])
    result = evaluate_longitudinal_interpretations(
        [item], db=_db_rows(assertions=[assertion]), person_id="person-1"
    )
    assert result["overall_status"] == "unsupported"
    assert item["interpretation_invalid_source_ids"] == ["claim-malformed-lineage"]


def test_care_assertion_with_missing_source_event_is_unsupported():
    assertion = SimpleNamespace(
        assertion_status="accepted",
        epistemic_state="reported",
        evidence_ids=[],
        source_event_id="missing-event",
        review_after_days=None,
        observed_at=None,
    )
    item = _item(source_record_refs=[
        {"record_type": "care_assertion", "record_id": "claim-orphaned-event"}
    ])
    result = evaluate_longitudinal_interpretations(
        [item], db=_db_rows(assertions=[assertion]), person_id="person-1"
    )
    assert result["overall_status"] == "unsupported"
    assert item["interpretation_invalid_source_ids"] == ["claim-orphaned-event"]



def test_historical_conflicting_reports_are_retained_but_not_presented_as_current_conflict():
    historical_event = SimpleNamespace(status="historical")
    item = _item(
        change_type="conflicting",
        classification="conflicting",
        source_record_refs=[
            {"record_type": "care_event", "record_id": "report-a"},
            {"record_type": "care_event", "record_id": "report-b"},
        ],
    )
    result = evaluate_longitudinal_interpretations(
        [item], db=_db_rows(care_events=[historical_event]), person_id="person-1"
    )
    assert result["overall_status"] == "stale_evidence"
    assert item["interpretation_status"] == "stale_evidence"
    assert item["interpretation_caregiver_visible"] is False
    assert item["interpretation_has_conflicting_sources"] is True
    assert item["interpretation_contradictory_evidence_ids"] == ["report-a", "report-b"]
    assert item["interpretation_stale_source_ids"] == ["report-a", "report-b"]
