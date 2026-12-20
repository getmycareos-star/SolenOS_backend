import ast
from types import SimpleNamespace

from scripts.security_enforcement_inventory import (
    AUTH_HELPERS,
    PUBLIC_ROUTE_SET,
    _call_name,
    _classify,
    _source_evidence,
    build_inventory,
)


def test_inventory_never_marks_a_route_as_verified_secure():
    endpoint = lambda: None
    endpoint.__name__ = "unprotected"
    endpoint.__module__ = "tests.fixture"
    route = SimpleNamespace(
        path="/api/v1/example",
        methods={"GET"},
        endpoint=endpoint,
        dependant=SimpleNamespace(call=endpoint, dependencies=[]),
    )
    report = build_inventory(SimpleNamespace(routes=[route]))
    assert report["route_count"] == 1
    assert report["routes"][0]["verified_secure"] is False
    assert report["routes"][0]["review_required"] is True
    assert report["routes"][0]["classification"] == "session_perimeter_only_route_review_required"


def test_public_route_allowlist_is_explicit_and_bootstrap_is_narrow():
    assert ("/api/v1/assistant/status", "GET") in PUBLIC_ROUTE_SET
    assert ("/api/v1/sessions/anonymous", "POST") in PUBLIC_ROUTE_SET
    assert ("/api/v1/persons/{person_id}", "GET") not in PUBLIC_ROUTE_SET


def test_reviewer_routes_are_not_misclassified_as_anonymous_public_routes():
    assert _classify("/api/v1/privacy/requests/reviewer/pending", "GET", []) == (
        "separate_reviewer_credential_review_required"
    )


def test_security_helper_catalog_contains_scoped_authorization_helpers():
    assert "require_caregiver_permission" in AUTH_HELPERS
    assert "_session_scope" in AUTH_HELPERS
    assert "_require_causal_permission" in AUTH_HELPERS
    assert "_require_uncertainty_permission" in AUTH_HELPERS
    assert "_require_change_permission" in AUTH_HELPERS
    assert "_require_safety_permission" in AUTH_HELPERS
    assert "_require_action_scope" in AUTH_HELPERS
    assert "_session_profile" in AUTH_HELPERS
    assert "_assert_person_scope" in AUTH_HELPERS
    assert "_identity" in AUTH_HELPERS


def test_call_name_resolves_direct_and_attribute_calls():
    assert _call_name(ast.parse("require_caregiver_permission(db)").body[0].value) == "require_caregiver_permission"
    assert _call_name(ast.parse("security.require_current_caregiver()").body[0].value) == "require_current_caregiver"


def test_source_inspection_is_conservative_for_unavailable_source():
    helpers, scope = _source_evidence(len)
    assert helpers == []
    assert scope == []


def test_mounted_application_inventory_includes_legacy_and_v1_routes():
    from app.main import app

    report = build_inventory(app)
    assert report["route_count"] > 50
    assert report["routes"]
    assert all(item["review_required"] is True for item in report["routes"])
    assert all(item["verified_secure"] is False for item in report["routes"])
    assert any(item["path"] == "/api/v1/sessions/refresh" for item in report["routes"])
    assert any(item["path"] == "/api/extract" for item in report["routes"])


def test_sensitive_api_responses_are_not_cacheable_and_set_browser_security_headers():
    from fastapi.testclient import TestClient
    from app.main import app

    response = TestClient(app).get("/api/v1/assistant/status")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store, private"
    assert response.headers["pragma"] == "no-cache"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-frame-options"] == "DENY"
    assert "microphone=()" in response.headers["permissions-policy"]


def duplicate_endpoint_name():
    return None


def duplicate_endpoint_name():
    from app.services.caregiver_permissions import require_caregiver_permission
    require_caregiver_permission(None, "person", "caregiver", "view_lcr")


def test_source_inspection_uses_actual_function_definition_when_names_repeat():
    helpers, _ = _source_evidence(duplicate_endpoint_name)
    assert helpers == ["require_caregiver_permission"]


def test_scope_helpers_are_counted_as_authorization_evidence():
    assert "_scope" in AUTH_HELPERS
    assert "_caregiver_preferences_scope" in AUTH_HELPERS


def test_care_continuity_read_routes_require_explicit_lcr_permission():
    import inspect
    from app.api import care_continuity

    protected_reads = (
        "get_evidence_source_integrity",
        "list_claim_assessments",
        "get_claim_assessment_impact",
        "list_claim_dependencies",
        "read_lcr_context",
        "current_medication_records",
        "current_care_projection",
        "list_observation_coverage",
        "get_observation_coverage_assessment",
        "get_situation_understanding",
        "situation_understanding_history",
        "get_situation_understanding_snapshot",
        "continuity_summary",
        "list_record_versions",
        "list_record_snapshots",
        "reconstruct_record_snapshot_as_of",
        "list_record_revisions",
        "list_person_assertions",
        "list_person_revisions",
        "list_person_outcomes",
        "list_person_contradictions",
        "list_person_assertion_freshness",
        "list_persisted_next_questions",
        "list_resource",
        "get_fact_evidence_integrity",
        "list_evidence_source_relationships",
        "list_evidence_observations",
        "list_evidence_freshness_policies",
        "list_evidence_freshness_assessments",
        "list_evidence_completeness_policies",
        "list_evidence_completeness_assessments",
    )
    for name in protected_reads:
        source = inspect.getsource(getattr(care_continuity, name))
        assert "require_caregiver_permission" in source, name
        assert '"view_lcr"' in source, name


def test_situation_reassessment_requires_explicit_correction_permission():
    import inspect
    from app.api.care_continuity import reassess_situation_understanding

    source = inspect.getsource(reassess_situation_understanding)
    assert "require_caregiver_permission" in source
    assert '"correct_records"' in source


def test_session_scoped_care_network_summaries_require_lcr_permission():
    import inspect
    from app.api import caregiver_intelligence

    for name in ("get_scoped_multi_caregiver_summary", "get_scoped_care_network_state"):
        source = inspect.getsource(getattr(caregiver_intelligence, name))
        assert "require_caregiver_permission" in source, name
        assert '"view_lcr"' in source, name


def test_companion_locked_permission_helper_uses_central_scal_evaluator():
    import inspect
    from app.api.companion_review import _lock_caregiver_permissions

    source = inspect.getsource(_lock_caregiver_permissions)
    assert "require_caregiver_permission(" in source
    assert "request_id=request_id" in source
    assert "FOR SHARE" in source
    assert ".with_for_update()" not in source


def test_companion_permission_helper_audits_each_capability_via_central_evaluator(monkeypatch):
    from app.api import companion_review

    grant = object()
    calls = []

    def evaluate(db, person_id, caregiver_id, permission, *, request_id=None):
        calls.append((db, person_id, caregiver_id, permission, request_id))
        return grant

    monkeypatch.setattr(companion_review, "require_caregiver_permission", evaluate)
    result = companion_review._lock_caregiver_permissions(
        "db-session", "person-1", "caregiver-1",
        "view_conversations", "add_evidence", request_id="req-1",
    )
    assert result is grant
    assert calls == [
        ("db-session", "person-1", "caregiver-1", "view_conversations", "req-1"),
        ("db-session", "person-1", "caregiver-1", "add_evidence", "req-1"),
    ]


def test_persisted_care_delta_reconciliation_requires_evidence_write_permission():
    import inspect
    from app.api.care_delta import reconcile_care_event

    source = inspect.getsource(reconcile_care_event)
    assert "if payload.persist:" in source
    assert '"add_evidence"' in source


def test_appointment_outcome_proposals_require_lcr_read_and_evidence_write():
    import inspect
    from app.api.appointment_workspace import (
        create_appointment_outcome_proposals,
        review_appointment_outcome_proposal,
    )

    for handler in (create_appointment_outcome_proposals, review_appointment_outcome_proposal):
        source = inspect.getsource(handler)
        assert '"view_lcr"' in source
        assert '"add_evidence"' in source


def test_appointment_and_delta_permission_decisions_include_request_correlation():
    import inspect
    from app.api.appointment_workspace import _require_appointment_permission
    from app.api.care_delta import reconcile_care_event

    appointment_source = inspect.getsource(_require_appointment_permission)
    delta_source = inspect.getsource(reconcile_care_event)
    assert "request_id=getattr(request.state, \"request_id\", None)" in appointment_source
    assert "request_id=getattr(request.state, \"request_id\", None)" in delta_source


def test_care_delta_reads_require_lcr_permission_even_without_persistence():
    import inspect
    from app.api.care_delta import list_delta_runs, reconcile_care_event

    reconcile_source = inspect.getsource(reconcile_care_event)
    assert '"view_lcr"' in reconcile_source
    assert '"add_evidence"' in reconcile_source
    assert reconcile_source.index('"view_lcr"') < reconcile_source.index('"add_evidence"')

    runs_source = inspect.getsource(list_delta_runs)
    assert "require_caregiver_permission" in runs_source
    assert '"view_lcr"' in runs_source


def test_causal_intelligence_routes_require_lcr_and_mutation_permissions():
    import inspect
    from app.api import causal

    assert '"view_lcr"' in inspect.getsource(causal.get_engine)
    for name in (
        "create_hypothesis", "update_hypothesis", "reassess_hypothesis",
        "add_evidence", "add_alternative_explanation",
        "update_alternative_explanation", "add_confounder",
        "identify_temporal_associations", "assess_relationship", "assess_and_persist",
    ):
        source = inspect.getsource(getattr(causal, name))
        assert "_require_causal_permission" in source, name


def test_uncertainty_intelligence_routes_require_lcr_and_mutation_permissions():
    import inspect
    from app.api import uncertainty

    assert '"view_lcr"' in inspect.getsource(uncertainty.get_engine)
    for name in (
        "create_gap", "update_gap", "create_question", "update_question",
        "review_question_answer", "create_contradiction",
        "update_contradiction", "create_assessment",
        "create_claim_dependency", "analyze_and_persist_uncertainty",
    ):
        source = inspect.getsource(getattr(uncertainty, name))
        assert "_require_uncertainty_permission" in source, name


def test_change_detection_routes_use_central_lcr_and_write_permissions():
    import inspect
    from app.api import change

    scope_source = inspect.getsource(change._require_person_scope)
    assert "_scoped_identity(request, db)" in scope_source
    assert "require_caregiver_permission" in scope_source
    assert '"view_lcr"' in scope_source

    for name in (
        "reassess_changes", "transition_change_confirmation",
        "transition_situation_state", "update_situations_endpoint",
        "record_observation_coverage", "detect_changes",
        "detect_patterns_endpoint", "detect_situations_endpoint",
    ):
        source = inspect.getsource(getattr(change, name))
        assert "_require_change_permission" in source, name


def test_caregiver_facing_safety_routes_require_central_scal_permissions():
    import inspect
    from app.api import safety

    for name in (
        "evaluate_safety", "validate_response", "create_safety_audit",
        "list_safety_audits", "create_escalation", "list_escalations",
        "update_escalation", "create_safety_event", "list_safety_events",
        "create_safety_feedback", "list_safety_feedback", "get_safety_metrics",
    ):
        source = inspect.getsource(getattr(safety, name))
        assert "_require_safety_permission" in source, name
    helper_source = inspect.getsource(safety._require_safety_permission)
    assert "_scoped_identity(request, db)" in helper_source
    assert "require_caregiver_permission" in helper_source


def test_lcr_orientation_retrieval_is_caregiver_scoped_and_authorized():
    import inspect
    from app.main import generate_lcr_orientation, update_situation_display_name

    orientation = inspect.getsource(generate_lcr_orientation)
    assert '"view_lcr"' in orientation
    assert "caregiver_id=str(authorized_session.caregiver_id)" in orientation
    display_name = inspect.getsource(update_situation_display_name)
    assert '"view_lcr"' in display_name
    assert '"correct_records"' in display_name


def test_full_privacy_export_download_requires_document_access_too():
    import inspect
    from app.api.privacy_requests import download_privacy_export

    source = inspect.getsource(download_privacy_export)
    assert '"view_lcr"' in source
    assert '"view_documents"' in source
    assert source.index('"view_lcr"') < source.index('"view_documents"')


def test_inventory_traces_authorization_helpers_inside_nested_fastapi_dependencies():
    from scripts.security_enforcement_inventory import build_inventory

    def scoped_dependency():
        from app.services.caregiver_permissions import require_caregiver_permission
        require_caregiver_permission(None, "person", "caregiver", "view_lcr")

    def endpoint():
        return None

    route = SimpleNamespace(
        path="/api/v1/nested-dependency-test",
        methods={"GET"},
        endpoint=endpoint,
        dependant=SimpleNamespace(
            call=endpoint,
            dependencies=[
                SimpleNamespace(call=scoped_dependency, dependencies=[])
            ],
        ),
    )
    report = build_inventory(SimpleNamespace(routes=[route]))
    item = report["routes"][0]
    assert "require_caregiver_permission" in item["authorization_helpers_detected"]
    assert item["classification"] == "route_level_authorization_detected_scope_review_required"


def test_transparency_access_uses_central_scal_audit_for_lcr_or_document_scope():
    import inspect
    from app.api.transparency import get_transparency_evidence

    source = inspect.getsource(get_transparency_evidence)
    assert "require_caregiver_permission" in source
    assert '"view_lcr"' in source
    assert '"view_documents"' in source
    assert "caregiver_has_permission" not in source


def test_identity_security_routes_revalidate_bearer_and_active_membership():
    import inspect
    from app.api import identity_security

    source = inspect.getsource(identity_security._scope)
    assert "authorization.partition" in source
    assert "AnonymousSession.token_hash" in source
    assert "AnonymousSession.expires_at" in source
    assert "CaregiverAccessGrant.status == \"active\"" in source
    assert "CaregiverAccessGrant.revoked_at.is_(None)" in source
    for name in ("list_devices", "register_device", "revoke_device", "recovery_status"):
        route_source = inspect.getsource(getattr(identity_security, name))
        assert "_scope(request, db)" in route_source, name


def test_document_action_extraction_requires_both_document_read_and_evidence_write():
    import inspect
    from app.api.actions import create_action, extract_actions_from_document

    extract_source = inspect.getsource(extract_actions_from_document)
    assert 'permission="view_documents"' in extract_source
    assert 'permission="add_evidence"' in extract_source

    create_source = inspect.getsource(create_action)
    assert 'permission="add_evidence"' in create_source
    assert 'permission="view_documents"' in create_source
    assert 'source_evidence.type == "document"' in create_source


def test_caregiver_intelligence_specialized_reads_require_resource_permissions():
    import inspect
    from app.api import caregiver_intelligence

    expected = {
        "list_caregiver_profiles": "manage_responsibilities",
        "get_caregiver_profile": "manage_responsibilities",
        "list_caregiver_roles": "manage_responsibilities",
        "list_responsibilities": "manage_responsibilities",
        "get_responsibility_history": "manage_responsibilities",
        "list_handoffs": "manage_handoffs",
        "list_activities": "manage_responsibilities",
        "list_communications": "view_communications",
        "list_network_relationships": "manage_responsibilities",
        "list_responsibility_gaps": "manage_responsibilities",
        "get_scoped_care_network_state": "manage_responsibilities",
        "get_care_network_state": "manage_responsibilities",
        "get_multi_caregiver_summary": "manage_responsibilities",
        "get_scoped_multi_caregiver_summary": "manage_responsibilities",
        "get_caregiver_by_email": "manage_members",
        "get_caregivers_by_name": "manage_members",
        "list_duplicate_actions": "manage_responsibilities",
    }
    for name, permission in expected.items():
        source = inspect.getsource(getattr(caregiver_intelligence, name))
        assert "_require_caregiver_intelligence_permission" in source, name
        assert f'"{permission}"' in source, name


def test_caregiver_context_listing_excludes_other_caregivers_private_rows():
    import inspect
    from app.api.caregiver_intelligence import list_contexts, list_scoped_contexts

    for handler in (list_contexts, list_scoped_contexts):
        source = inspect.getsource(handler)
        assert "CaregiverContextModel.caregiver_id.is_(None)" in source
        assert "CaregiverContextModel.caregiver_id == current_profile.id" in source
        assert "CaregiverContextModel.person_id ==" in source


def test_caregiver_intelligence_writes_use_operation_specific_permissions():
    import inspect
    from app.api import caregiver_intelligence

    expected = {
        "update_care_recipient_profile": "correct_records",
        "complete_handoff": "manage_handoffs",
        "create_communication": "add_evidence",
        "resolve_perspective_conflict": "correct_records",
        "create_duplicate_action": "manage_responsibilities",
    }
    for name, permission in expected.items():
        source = inspect.getsource(getattr(caregiver_intelligence, name))
        assert f'"{permission}"' in source, name



def test_lcr_document_retrieval_is_default_denied_and_each_document_capable_route_is_explicit():
    import inspect
    from app.services.lcr_context import build_lcr_context
    from app.services.unified_lcr_retrieval import build_unified_lcr_context
    from app.api import daily_care_intelligence, appointment_workspace, document_intelligence
    from app.main import generate_lcr_orientation

    assert inspect.signature(build_lcr_context).parameters["can_view_documents"].default is False
    assert inspect.signature(build_unified_lcr_context).parameters["can_view_documents"].default is False

    # These caregiver-facing routes can return document-derived material only
    # after a separate SCAL view_documents decision, not merely view_lcr.
    daily_source = inspect.getsource(daily_care_intelligence._history_bundle)
    assert '"view_documents"' in daily_source
    assert "can_view_documents=can_view_documents" in daily_source

    appointment_source = inspect.getsource(appointment_workspace.get_appointment_preparation_brief)
    assert '"view_documents"' in appointment_source
    assert "can_view_documents=can_view_documents" in appointment_source

    orientation_source = inspect.getsource(generate_lcr_orientation)
    assert '"view_documents"' in orientation_source
    assert "can_view_documents=can_view_documents" in orientation_source

    # Document review endpoints explicitly opt in only after _identity()
    # enforces view_documents for the authenticated person/caregiver pair.
    document_source = inspect.getsource(document_intelligence)
    assert 'require_caregiver_permission(db, str(person_id), str(caregiver_id), "view_documents")' in document_source
    assert document_source.count("can_view_documents=True") >= 2



def test_every_legacy_evidence_projection_uses_the_shared_document_classifier():
    import inspect
    from app.api import daily_care_intelligence, appointment_workspace, care_continuity, v1

    surfaces = {
        "daily_care_history": inspect.getsource(daily_care_intelligence._history_bundle),
        "appointment_preparation": inspect.getsource(appointment_workspace.get_appointment_preparation_brief),
        "generic_care_continuity_resource": inspect.getsource(care_continuity.list_resource),
        "legacy_person_evidence_list": inspect.getsource(v1.list_evidence),
    }
    for name, source in surfaces.items():
        assert "document_evidence_predicate" in source, name
