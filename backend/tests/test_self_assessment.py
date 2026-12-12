from datetime import datetime, timezone

from app.services.self_assessment import (
    CAPABILITY_REGISTRY,
    ENGINE_VERSION,
    assess_capability_registry,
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
