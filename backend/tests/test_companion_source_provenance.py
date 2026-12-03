"""Tests for evidence links carried by selected Companion context records."""

import json

from app.api.collaboration import _context_linked_evidence_ids
from app.services.lcr_context import format_lcr_context_for_prompt


def test_selected_context_preserves_linked_evidence_ids_across_record_types():
    selected_lines = [
        "LCR event evidence: " + json.dumps({
            "event_id": "event-1",
            "evidence_ids": ["evidence-1", "evidence-2"],
        }),
        "Caregiver-reviewed assertion: " + json.dumps({
            "source_type": "assertions",
            "record": {
                "id": "assertion-1",
                "evidence_ids": ["evidence-2", "evidence-3"],
            },
        }),
        "Verified document extraction: " + json.dumps({
            "source_type": "document_extractions",
            "record": {"source_evidence_id": "evidence-4"},
        }),
        "Legacy event evidence: " + json.dumps({
            "event_id": "event-2",
            "evidence_ids": '["evidence-5"]',
        }),
    ]

    assert _context_linked_evidence_ids(selected_lines) == [
        "evidence-1",
        "evidence-2",
        "evidence-3",
        "evidence-4",
        "evidence-5",
    ]


def test_selected_context_ignores_malformed_or_unlinked_records():
    selected_lines = [
        "Not a JSON context line",
        "Malformed context: {not-json}",
        "Care event: " + json.dumps({"event_id": "event-3", "evidence_ids": []}),
        "Care assertion: " + json.dumps({"source_type": "assertions", "record": {"id": "assertion-2"}}),
    ]

    assert _context_linked_evidence_ids(selected_lines) == []


def test_companion_prompt_metadata_preserves_assertion_conflicts():
    prompt = format_lcr_context_for_prompt({
        "schema_status": "available",
        "sources": {},
        "entity_resolution": {
            "assertion_conflicts": [{
                "conflict_type": "assertion_value_disagreement",
                "subject_type": "medication",
                "subject_id": "medication-1",
                "field": "dose",
                "assertion_kind": "current_state",
                "values": [
                    {
                        "value": "5 mg",
                        "assertions": [{
                            "assertion_id": "assertion-1",
                            "evidence_ids": ["evidence-1"],
                            "event_time_text": "Monday",
                        }],
                    },
                    {
                        "value": "10 mg",
                        "assertions": [{
                            "assertion_id": "assertion-2",
                            "evidence_ids": ["evidence-2"],
                            "event_time_text": "Tuesday",
                        }],
                    },
                ],
                "interpretation": "Saved reports disagree; do not choose a value.",
            }],
        },
    })

    assert '"assertion_conflicts"' in prompt
    assert '"field":"dose"' in prompt
    assert '"value":"5 mg"' in prompt
    assert '"value":"10 mg"' in prompt
    assert '"evidence-1"' in prompt
    assert '"event_time_text":"Tuesday"' in prompt


def test_companion_prompt_preserves_historical_projection_incompleteness():
    prompt = format_lcr_context_for_prompt({
        "schema_status": "available",
        "sources": {},
        "historical_understanding": {
            "retrieval_status": "insufficient",
            "event_range": {"from": "2026-11-01", "to": "2026-12-03", "precision": "date_bounds_only_or_mixed"},
            "coverage": {
                "history_coverage": "partial_source_history",
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": False,
                "truncated_sections": ["evidence", "conflicts"],
                "projection_counts": {"evidence": 51, "conflicts": 24},
                "projection_limits": {"evidence": 40, "conflicts": 20},
                "missing_required_sources": ["events"],
                "missing_optional_sources": ["documents"],
            },
            "limitations": ["Additional historical evidence was not included in the context."],
            "interpretation_boundary": "Missing documentation is not evidence that an event did not occur.",
        },
    })
    assert '"retrieval_status":"insufficient"' in prompt
    assert '"historical_projection_complete":false' in prompt
    assert '"truncated_sections":["evidence","conflicts"]' in prompt
    assert '"projection_counts":{"evidence":51,"conflicts":24}' in prompt
    assert '"missing_required_sources":["events"]' in prompt
    assert "Missing documentation is not evidence" in prompt


def test_companion_prompt_labels_document_extractions_as_unreviewed_sources():
    prompt = format_lcr_context_for_prompt({
        "schema_status": "available",
        "sources": {},
        "historical_understanding": {
            "retrieval_status": "insufficient",
            "document_sources": [{
                "record_id": "extraction-1",
                "source_evidence_id": "document-1",
                "source_type": "document_extractions",
                "extraction_status": "available",
                "information_status": "document_extracted_unreviewed",
                "content": "Discharge summary mentions interrupted sleep.",
                "interpretation_limit": "Unreviewed source material, not an accepted care fact.",
            }],
            "coverage": {"historical_projection_complete": True},
        },
    })
    assert '"record_id":"extraction-1"' in prompt
    assert '"information_status":"document_extracted_unreviewed"' in prompt
    assert "not an accepted care fact" in prompt
