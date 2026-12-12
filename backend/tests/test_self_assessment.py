from datetime import datetime, timezone

from app.services.lcr_context import SOURCE_SPECS
from app.services.self_assessment import (
    CAPABILITY_REGISTRY,
    ENGINE_VERSION,
    assess_capability_registry,
    _measurement,
    _evidence_refs,
    QUALITY_METRIC_NAMES,
    QUALITY_METRIC_SOURCES,
    SOURCE_CAPABILITY_DEPENDENCIES,
    merge_incremental_capability_evidence,
    _correction_downstream_converged,
)


def test_registry_contains_all_fifteen_integrated_capabilities():
    assert len(CAPABILITY_REGISTRY) == 15
    assert len({item[0] for item in CAPABILITY_REGISTRY}) == 15


def test_missing_provider_is_unknown_not_failed_or_operational():
    result = assess_capability_registry({}, as_of=datetime(2026, 12, 12, tzinfo=timezone.utc))
    assert result["capability_count"] == 15
    assert result["status"] == "unknown"
    assert all(item["status"] == "unknown" for item in result["capabilities"].values())
    assert all(not item["adequate_evidence"] for item in result["capabilities"].values())


def test_operational_requires_traceable_source_evidence():
    key = CAPABILITY_REGISTRY[0][0]
    result = assess_capability_registry({
        key: {"status": "operational", "exists": True, "integrated": True, "evidence": []}
    }, as_of=datetime(2026, 12, 12, tzinfo=timezone.utc))
    capability = result["capabilities"][key]
    assert capability["status"] == "insufficient_evidence"
    assert capability["reliably_operational"] is False
    assert "operational_status_requires_traceable_evidence" in capability["reasons"]


def test_assessment_retains_evidence_lineage_and_separates_capability_dimensions():
    key = CAPABILITY_REGISTRY[0][0]
    evidence = {
        "source": "person_understanding_projection",
        "ref": "projection:abc123",
        "observed_at": "2026-12-12T00:00:00+00:00",
        "revision": "projection-v3",
    }
    result = assess_capability_registry({
        key: {
            "status": "operational",
            "exists": True,
            "integrated": True,
            "evidence": [evidence],
            "source_revision": "projection-v3",
            "demonstrated_improvement": False,
            "reliability_verified": True,
        }
    }, source_revision="main:7a2c3299", as_of=datetime(2026, 12, 12, tzinfo=timezone.utc))
    capability = result["capabilities"][key]
    assert capability["evidence"] == [evidence]
    assert capability["exists"] is True
    assert capability["integrated"] is True
    assert capability["adequate_evidence"] is True
    assert capability["reliably_operational"] is True
    assert capability["demonstrated_improvement"] is False
    assert result["engine_version"] == ENGINE_VERSION



def test_traceable_rows_alone_cannot_claim_reliable_operation():
    key = CAPABILITY_REGISTRY[0][0]
    result = assess_capability_registry({
        key: {
            "status": "operational",
            "evidence": [{
                "source": "lcr", "ref": "assertion:1",
                "observed_at": "2026-12-12T00:00:00+00:00",
            }],
        }
    }, as_of=datetime(2026, 12, 12, tzinfo=timezone.utc))
    capability = result["capabilities"][key]
    assert capability["status"] == "partial"
    assert capability["adequate_evidence"] is True
    assert capability["reliably_operational"] is False
    assert "operational_status_requires_independent_reliability_verification" in capability["reasons"]


def test_demonstrated_improvement_requires_separate_traceable_improvement_evidence():
    key = CAPABILITY_REGISTRY[0][0]
    evidence = {
        "source": "lcr", "ref": "assertion:1",
        "observed_at": "2026-12-12T00:00:00+00:00",
    }
    result = assess_capability_registry({
        key: {
            "status": "partial",
            "evidence": [evidence],
            "demonstrated_improvement": True,
        }
    }, as_of=datetime(2026, 12, 12, tzinfo=timezone.utc))
    capability = result["capabilities"][key]
    assert capability["demonstrated_improvement"] is False
    assert capability["improvement_evidence"] == []


def test_assessment_fingerprint_includes_metrics_and_is_reproducible_for_same_as_of():
    as_of = datetime(2026, 12, 12, tzinfo=timezone.utc)
    metric = {
        "provenance_coverage": {
            "status": "measurable",
            "numerator": 8,
            "denominator": 10,
            "rate": 0.8,
            "observation_window_days": 30,
            "minimum_evidence_threshold": 5,
            "measurement_source": "lcr.evidence",
            "evaluation_version": "metrics.v1",
            "measured_at": as_of.isoformat(),
            "confidence": "descriptive_only",
            "limitations": ["source_presence_is_not_authenticity"],
        }
    }
    first = assess_capability_registry({}, as_of=as_of, quality_metrics=metric)
    second = assess_capability_registry({}, as_of=as_of, quality_metrics=metric)
    changed = assess_capability_registry({}, as_of=as_of, quality_metrics={
        **metric, "provenance_coverage": {**metric["provenance_coverage"], "numerator": 9, "rate": 0.9}
    })
    assert first["fingerprint"] == second["fingerprint"]
    assert first["fingerprint"] != changed["fingerprint"]
    assert first["quality_metrics"] == metric
    assert "overall_health_score" not in first
    assert "score" not in first


def test_metric_requires_minimum_denominator_and_never_fabricates_zero():
    measured_at = datetime(2026, 12, 12, tzinfo=timezone.utc)
    insufficient = _measurement(
        "handoff_completeness", 0, 2, source="lcr.handoffs",
        minimum=5, measured_at=measured_at,
    )
    assert insufficient["status"] == "insufficient_evidence"
    assert insufficient["numerator"] == 0
    assert insufficient["denominator"] == 2
    assert insufficient["rate"] is None
    assert insufficient["measurement_source"] == "lcr.handoffs"
    assert insufficient["observation_window"]["start"] == "2026-11-12T00:00:00+00:00"


def test_metric_rejects_invalid_numerator_and_denominator():
    result = _measurement(
        "provenance_coverage", 6, 5,
        source="lcr.evidence",
        minimum=5,
        measured_at=datetime(2026, 12, 12, tzinfo=timezone.utc),
    )
    assert result["status"] == "insufficient_evidence"
    assert result["rate"] is None


def test_all_twelve_metrics_have_declared_sources_and_no_missing_ground_truth_is_scored():
    assert len(QUALITY_METRIC_NAMES) == 12
    assert set(QUALITY_METRIC_NAMES) == set(QUALITY_METRIC_SOURCES)
    result = assess_capability_registry({})
    assert set(result["quality_metrics"]) == set()
    assert "overall_health_score" not in result


def test_evidence_references_preserve_source_time_and_exclude_future_or_untimed_rows():
    as_of = datetime(2026, 12, 12, tzinfo=timezone.utc)
    refs = _evidence_refs([
        {"id": "past", "recorded_at": "2026-12-11T10:00:00+00:00"},
        {"id": "future", "recorded_at": "2026-12-13T10:00:00+00:00"},
        {"id": "untimed"},
    ], "care_assertions", as_of)
    assert len(refs) == 1
    assert refs[0]["ref"] == "past"
    assert refs[0]["observed_at"] == "2026-12-11T10:00:00+00:00"


def test_dependency_map_covers_primary_care_and_caregiver_change_sources():
    assert "care_assertions" in SOURCE_CAPABILITY_DEPENDENCIES
    assert "care_state_revisions" in SOURCE_CAPABILITY_DEPENDENCIES
    assert "caregiver_adaptation_events" in SOURCE_CAPABILITY_DEPENDENCIES
    assert "product_usage_events" in SOURCE_CAPABILITY_DEPENDENCIES
    assert "care_continuity" in SOURCE_CAPABILITY_DEPENDENCIES["care_state_revisions"]


def test_incremental_capability_recomposition_converges_with_full_assessment():
    as_of = datetime(2026, 12, 12, tzinfo=timezone.utc)
    first_key = CAPABILITY_REGISTRY[0][0]
    second_key = CAPABILITY_REGISTRY[1][0]
    prior_evidence = {
        first_key: {
            "status": "partial", "exists": True, "integrated": True,
            "evidence": [{"source": "lcr.assertions", "ref": "a1", "observed_at": as_of.isoformat()}],
            "source_revision": "capability-revision-1",
        },
        second_key: {
            "status": "partial", "exists": True, "integrated": True,
            "evidence": [{"source": "lcr.baselines", "ref": "b1", "observed_at": as_of.isoformat()}],
            "source_revision": "unchanged-baseline-revision",
        },
    }
    prior_snapshot = assess_capability_registry(
        prior_evidence, source_revision="global-revision-1", as_of=as_of,
    )
    current_evidence = {
        first_key: {
            **prior_evidence[first_key],
            "evidence": [
                {"source": "lcr.assertions", "ref": "a2", "observed_at": as_of.isoformat()},
            ],
            "source_revision": "capability-revision-2",
        },
        second_key: prior_evidence[second_key],
    }
    incremental_evidence = merge_incremental_capability_evidence(
        prior_snapshot, current_evidence, [first_key],
    )
    incremental = assess_capability_registry(
        incremental_evidence,
        source_revision="global-revision-2",
        as_of=as_of,
        evidence_context={"refresh_scope": {"mode": "incremental_recompute", "events": [{"id": "evt-1"}]}},
    )
    full = assess_capability_registry(
        current_evidence,
        source_revision="global-revision-2",
        as_of=as_of,
        evidence_context={"refresh_scope": {"mode": "full_rebuild", "events": []}},
    )
    assert incremental["fingerprint"] == full["fingerprint"]
    assert incremental["capabilities"] == full["capabilities"]


def test_every_lcr_context_source_has_a_capability_invalidation_mapping():
    lcr_tables = {spec["table"] for spec in SOURCE_SPECS.values()}
    assert lcr_tables.issubset(set(SOURCE_CAPABILITY_DEPENDENCIES))

from types import SimpleNamespace


def _correction_receipt(*, impact_complete=True, endpoint_complete=True, impacted=None,
                        dependency_status="review_required", reconciliation="completed_in_caller_transaction"):
    return SimpleNamespace(
        id="receipt-1",
        status="completed_with_dependent_review_required" if dependency_status == "review_required" else "completed_in_caller_transaction",
        transaction_owner="caller",
        completed_in_caller_transaction_at=datetime(2026, 12, 12, tzinfo=timezone.utc),
        reconciliation_requested=True,
        stage_statuses={
            "reconciliation": reconciliation,
            "typed_dependency_impact": "complete" if impact_complete and endpoint_complete else "incomplete",
            "dependent_reassessment": dependency_status,
        },
        source_refs={
            "correction_id": "correction-1",
            "correction_dependency_impact": {
                "impact_complete": impact_complete and endpoint_complete,
                "endpoint_integrity_complete": endpoint_complete,
                "invalid_endpoint_count": 0 if endpoint_complete else 1,
                "invalid_impacted_records": [] if endpoint_complete else [
                    {"record_type": "open_loop_record", "record_id": "loop-1", "reason": "endpoint_missing"},
                ],
                "discovered_impacted_record_count": len(impacted) if impacted is not None else 1,
                "impacted_record_count": len(impacted) if impacted is not None else 1,
                "impacted_records": impacted if impacted is not None else [
                    {"record_type": "open_loop_record", "record_id": "loop-1"},
                ],
            },
        },
    )


def test_correction_propagation_requires_every_downstream_consumer_to_be_reviewed():
    receipt = _correction_receipt()
    pending = SimpleNamespace(
        correction_id="correction-1", dependent_type="open_loop_record",
        dependent_id="loop-1", outcome_status="review_required", id="reassessment-1",
        supersedes_id=None, created_at=datetime(2026, 12, 12, tzinfo=timezone.utc),
    )
    assert _correction_downstream_converged(receipt, [pending]) is False

    reviewed = SimpleNamespace(
        correction_id="correction-1", dependent_type="open_loop_record",
        dependent_id="loop-1", outcome_status="reviewed_current", id="review-1",
        supersedes_id="reassessment-1", created_at=datetime(2026, 12, 12, tzinfo=timezone.utc),
    )
    assert _correction_downstream_converged(receipt, [pending, reviewed]) is True


def test_correction_propagation_fails_closed_for_incomplete_or_unverified_dependency_graphs():
    pending = SimpleNamespace(
        correction_id="correction-1", dependent_type="open_loop_record",
        dependent_id="loop-1", outcome_status="review_required", id="reassessment-1",
        supersedes_id=None, created_at=datetime(2026, 12, 12, tzinfo=timezone.utc),
    )
    reviewed = SimpleNamespace(
        correction_id="correction-1", dependent_type="open_loop_record",
        dependent_id="loop-1", outcome_status="reviewed_current", id="review-1",
        supersedes_id="reassessment-1", created_at=datetime(2026, 12, 12, tzinfo=timezone.utc),
    )
    assert _correction_downstream_converged(
        _correction_receipt(impact_complete=False), [pending, reviewed],
    ) is False
    assert _correction_downstream_converged(
        _correction_receipt(endpoint_complete=False), [pending, reviewed],
    ) is False
    assert _correction_downstream_converged(
        _correction_receipt(), [reviewed],
    ) is False
    inconsistent_stage = _correction_receipt(dependency_status="no_declared_dependents")
    assert _correction_downstream_converged(
        inconsistent_stage, [pending, reviewed],
    ) is False


def test_correction_without_declared_dependents_requires_complete_graph_proof():
    receipt = _correction_receipt(
        impacted=[], dependency_status="no_declared_dependents",
    )
    assert _correction_downstream_converged(receipt, []) is True
    incomplete = _correction_receipt(
        impact_complete=False, impacted=[], dependency_status="no_declared_dependents",
    )
    assert _correction_downstream_converged(incomplete, []) is False


def test_correction_propagation_does_not_count_reconciliation_without_completion_receipt():
    receipt = _correction_receipt(reconciliation="staged_in_caller_transaction")
    pending = SimpleNamespace(
        correction_id="correction-1", dependent_type="open_loop_record",
        dependent_id="loop-1", outcome_status="review_required", id="reassessment-1",
        supersedes_id=None, created_at=datetime(2026, 12, 12, tzinfo=timezone.utc),
    )
    reviewed = SimpleNamespace(
        correction_id="correction-1", dependent_type="open_loop_record",
        dependent_id="loop-1", outcome_status="reviewed_current", id="review-1",
        supersedes_id="reassessment-1", created_at=datetime(2026, 12, 12, tzinfo=timezone.utc),
    )
    assert _correction_downstream_converged(receipt, [pending, reviewed]) is False

def test_correction_propagation_requires_a_committed_reconciliation_request():
    receipt = _correction_receipt()
    receipt.reconciliation_requested = False
    pending = SimpleNamespace(
        correction_id="correction-1", dependent_type="open_loop_record",
        dependent_id="loop-1", outcome_status="review_required", id="reassessment-1",
        supersedes_id=None, created_at=datetime(2026, 12, 12, tzinfo=timezone.utc),
    )
    reviewed = SimpleNamespace(
        correction_id="correction-1", dependent_type="open_loop_record",
        dependent_id="loop-1", outcome_status="reviewed_current", id="review-1",
        supersedes_id="reassessment-1", created_at=datetime(2026, 12, 12, tzinfo=timezone.utc),
    )
    assert _correction_downstream_converged(receipt, [pending, reviewed]) is False


def test_correction_propagation_rejects_dependency_count_mismatch():
    receipt = _correction_receipt()
    receipt.source_refs["correction_dependency_impact"]["discovered_impacted_record_count"] = 2
    pending = SimpleNamespace(
        correction_id="correction-1", dependent_type="open_loop_record",
        dependent_id="loop-1", outcome_status="review_required", id="reassessment-1",
        supersedes_id=None, created_at=datetime(2026, 12, 12, tzinfo=timezone.utc),
    )
    reviewed = SimpleNamespace(
        correction_id="correction-1", dependent_type="open_loop_record",
        dependent_id="loop-1", outcome_status="reviewed_current", id="review-1",
        supersedes_id="reassessment-1", created_at=datetime(2026, 12, 12, tzinfo=timezone.utc),
    )
    assert _correction_downstream_converged(receipt, [pending, reviewed]) is False

