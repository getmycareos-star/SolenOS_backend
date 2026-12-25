from datetime import datetime, timedelta, timezone

from app.api.daily_care_intelligence import _wellbeing_assessment_from_lcr


NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)


def _observation(record_id, day, evidence_id, **extra):
    row = {
        "id": record_id,
        "person_id": "person-a",
        "evidence_id": evidence_id,
        "attribute": "appetite",
        "epistemic_status": "reported",
        "occurred_at": (NOW - timedelta(days=day)).isoformat(),
        "occurred_at_precision": "date",
        "recorded_at": NOW.isoformat(),
        "negated": False,
    }
    row.update(extra)
    return row


def _context(items, **source_overrides):
    source = {
        "status": "available",
        "items": items,
        "candidate_count": len(items),
        "returned_count": len(items),
        "candidate_scan_complete": True,
        "returned_history_complete": True,
        "has_more": False,
    }
    source.update(source_overrides)
    return {"sources": {"evidence_observations": source}}


def test_daily_care_exposes_source_backed_wellbeing_pattern_when_history_is_complete():
    result = _wellbeing_assessment_from_lcr(
        _context([
            _observation("obs-1", 4, "evidence-1"),
            _observation("obs-2", 2, "evidence-2"),
        ]),
        NOW,
    )
    assert result["status"] == "available"
    assert result["history_complete"] is True
    assert result["records_considered"] == 2
    assert result["patterns"][0]["pattern_type"] == "wellbeing_domain_recurrence"
    assert set(result["patterns"][0]["evidence_ids"]) == {"evidence-1", "evidence-2"}


def test_daily_care_marks_bounded_observation_history_partial_even_when_pattern_found():
    result = _wellbeing_assessment_from_lcr(
        _context(
            [
                _observation("obs-1", 4, "evidence-1"),
                _observation("obs-2", 2, "evidence-2"),
            ],
            has_more=True,
            returned_history_complete=False,
            candidate_scan_complete=False,
        ),
        NOW,
    )
    assert result["status"] == "partial"
    assert result["history_complete"] is False
    assert result["patterns"]
    assert "Older or additional records may exist" in result["interpretation_limit"]


def test_daily_care_does_not_treat_retired_source_observations_as_current_patterns():
    result = _wellbeing_assessment_from_lcr(
        _context([
            _observation("obs-1", 4, "evidence-1", evidence_status="deleted_by_caregiver"),
            _observation("obs-2", 2, "evidence-2", evidence_status="deleted_by_caregiver"),
        ]),
        NOW,
    )
    assert result["patterns"] == []


def test_daily_care_reports_unavailable_source_instead_of_claiming_no_wellbeing_changes():
    result = _wellbeing_assessment_from_lcr(
        {"sources": {"evidence_observations": {
            "status": "failed", "items": [], "has_more": True,
        }}},
        NOW,
    )
    assert result["status"] == "unavailable"
    assert result["patterns"] == []
    assert "does not mean that no wellbeing changes were recorded" in result["interpretation_limit"]


def test_daily_care_missing_observation_source_is_unavailable_not_normal():
    result = _wellbeing_assessment_from_lcr({}, NOW)
    assert result["status"] == "unavailable"
    assert "No conclusion can be drawn" in result["interpretation_limit"]



def test_daily_care_never_calls_partial_source_history_complete_even_if_flags_conflict():
    result = _wellbeing_assessment_from_lcr(
        _context(
            [_observation("obs-1", 4, "evidence-1")],
            status="partial",
            candidate_scan_complete=True,
            returned_history_complete=True,
            has_more=False,
        ),
        NOW,
    )
    assert result["status"] == "partial"
    assert result["history_complete"] is False


def test_daily_care_lcr_envelope_marks_missing_metadata_unavailable_and_partial():
    from app.api.daily_care_intelligence import _safe_lcr_context_envelope

    context, sources = _safe_lcr_context_envelope({
        "sources": {
            "events": {"status": "available", "items": [{"id": "event-1"}, None, "bad-row"]},
            "documents": None,
            "appointments": {"status": "failed", "items": "not-a-row-list"},
        },
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
    })

    assert context["schema_status"] == "unavailable"
    assert context["retrieval_scan_complete"] is False
    assert context["retrieval_projection_complete"] is False
    assert "lcr_context_metadata" in context["missing_required_sources"]
    assert sources["events"]["items"] == [{"id": "event-1"}]
    assert sources["appointments"]["items"] == []
    assert "documents" not in sources


def test_daily_care_lcr_envelope_never_promotes_malformed_completeness_flags():
    from app.api.daily_care_intelligence import _safe_lcr_context_envelope

    context, sources = _safe_lcr_context_envelope({
        "schema_status": "complete",
        "sources": {"events": {"status": "available", "items": []}},
        "missing_required_sources": "documents",
        "missing_optional_sources": None,
        "retrieval_scan_complete": "true",
        "retrieval_projection_complete": 1,
    })

    assert context["schema_status"] == "complete"
    assert context["missing_required_sources"] == []
    assert context["missing_optional_sources"] == []
    assert context["retrieval_scan_complete"] is False
    assert context["retrieval_projection_complete"] is False
    assert sources["events"]["items"] == []


def test_daily_care_lcr_envelope_handles_non_object_context():
    from app.api.daily_care_intelligence import _safe_lcr_context_envelope

    context, sources = _safe_lcr_context_envelope(None)

    assert context["schema_status"] == "unavailable"
    assert context["missing_required_sources"] == ["lcr_context_metadata"]
    assert context["retrieval_scan_complete"] is False
    assert context["retrieval_projection_complete"] is False
    assert sources == {}


def test_daily_care_lcr_envelope_requires_source_registry_before_completeness():
    from app.api.daily_care_intelligence import _safe_lcr_context_envelope

    context, sources = _safe_lcr_context_envelope({
        "schema_status": "complete",
        "retrieval_scan_complete": True,
        "retrieval_projection_complete": True,
    })

    assert context["schema_status"] == "unavailable"
    assert "lcr_context_metadata" in context["missing_required_sources"]
    assert context["retrieval_scan_complete"] is False
    assert context["retrieval_projection_complete"] is False
    assert sources == {}
