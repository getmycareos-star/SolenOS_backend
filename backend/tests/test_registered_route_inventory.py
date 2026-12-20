from scripts.export_registered_routes import build_inventory


def test_runtime_endpoint_inventory_expands_nested_routers_and_matches_product_routes():
    inventory = build_inventory()
    routes = {
        (entry["method"], entry["endpoint"])
        for entry in inventory["routes"]
    }

    # A small count would indicate that only the app's directly registered
    # routes were read and the lazy include_router tree was silently omitted.
    assert inventory["route_count"] > 100
    assert inventory["unique_method_path_count"] == inventory["route_count"], inventory["duplicate_method_paths"]
    assert inventory["duplicate_method_paths"] == {}
    assert ("POST", "/api/v1/sessions/anonymous") in routes
    assert ("POST", "/api/v1/conversation/message") in routes
    assert ("GET", "/api/v1/conversations") in routes
    assert ("GET", "/api/v1/care-network-state") in routes
    assert ("GET", "/api/v1/care-continuity/context") in routes
    assert not any(path == "/api/v1/community" or path.startswith("/api/v1/community/") for _, path in routes)
    assert all(entry["registered"] for entry in inventory["routes"])

    assert any(route["disposition"] == "frontend_product_workflow" for route in inventory["routes"])
    assert any(route["disposition"] == "internal_service_or_operations" for route in inventory["routes"])
    assert inventory["intentionally_unused_count"] >= 3
    intentionally_unused = {
        (route["method"], route["endpoint"])
        for route in inventory["routes"]
        if route["disposition"] == "intentionally_unused"
    }
    assert ("POST", "/api/v1/reasoning-memory") in intentionally_unused
    assert ("GET", "/api/v1/reasoning/{person_id}/summary") in intentionally_unused
    assert ("GET", "/api/v1/learning-events/{person_id}") in intentionally_unused
    assert all(route["authentication"]["disposition"] for route in inventory["routes"])
    assert all("disposition" in route and "consumer" in route and "persistence" in route for route in inventory["routes"])
    # Unresolved consumer/persistence ownership is emitted explicitly as a review item,
    # never silently omitted or described as verified.
    assert all(route["verification"].startswith("runtime registration") for route in inventory["routes"])
    assert all(route["consumer"] != "REVIEW_REQUIRED: no consumer domain mapping" for route in inventory["routes"])
    assert all(route["persistence"] != "REVIEW_REQUIRED: no persistence domain mapping" for route in inventory["routes"])
    assert all(
        route["status"].startswith("intentionally unused; reason documented")
        if route["disposition"] == "intentionally_unused"
        else route["status"] == "registered; consumer and persistence domain mapped; end-to-end verification pending"
        for route in inventory["routes"]
    )
    assert all(
        route["disposition"] in {
            "frontend_product_workflow",
            "internal_service_or_operations",
            "intentionally_unused",
        }
        for route in inventory["routes"]
    )
    assert all("inspect route dependencies" not in route["authentication"]["disposition"] for route in inventory["routes"])



def test_inventory_exposes_conservative_operation_and_resource_review_fields():
    inventory = build_inventory()
    assert inventory["routes"]
    for route in inventory["routes"]:
        assert route["operation_action_class"] in {
            "read",
            "create_or_command",
            "replace_or_command",
            "update_or_command",
            "delete",
            "manual_method_review_required",
        }
        assert route["resource_family"]
        review = route["authorization_review"]
        assert review["manual_review_required"] is True
        assert review["verified_authorized"] is False
        assert review["static_scan_status"] in {
            "permission_helper_detected",
            "no_explicit_permission_helper_detected",
            "source_unavailable",
        }
        assert isinstance(review["permission_helpers_detected"], list)
        assert isinstance(review["literal_permissions_detected"], list)


def test_http_verb_classification_does_not_overclaim_post_semantics():
    from scripts.export_registered_routes import _operation_action_class

    assert _operation_action_class("GET") == "read"
    assert _operation_action_class("POST") == "create_or_command"
    assert _operation_action_class("PATCH") == "update_or_command"
    assert _operation_action_class("DELETE") == "delete"


def test_resource_family_classifier_covers_sensitive_domains_without_authorizing_them():
    from scripts.export_registered_routes import _resource_family

    assert _resource_family("/api/v1/documents/analyses/{analysis_id}") == "document"
    assert _resource_family("/api/v1/conversation/message") == "conversation_or_ai"
    assert _resource_family("/api/v1/caregiver-access/invitations") == "caregiver_access"
    assert _resource_family("/api/v1/handoffs/{handoff_id}") == "handoff_or_sharing"
    assert _resource_family("/api/v1/appointments/{appointment_id}") == "appointment"
    assert _resource_family("/api/v1/persons/{person_id}") == "identity_or_session"
    assert _resource_family("/api/v1/care-continuity/context") == "care_record_or_evidence"
    assert _resource_family("/api/v1/security-incidents") == "security_operations"
    assert _resource_family("/api/v1/privacy/requests") == "privacy"
    assert _resource_family("/api/v1/learning-events/{person_id}") == "learning_or_feedback"



def test_every_registered_operation_has_an_explicit_authentication_perimeter_class():
    inventory = build_inventory()
    allowed = {
        "public_health_probe",
        "legacy_handler_bearer",
        "workflow_credential",
        "privacy_reviewer_credential",
        "explicit_public_allowlist",
        "anonymous_session_bootstrap",
        "share_token_bootstrap",
        "share_token_read",
        "global_bearer_session_middleware",
        "legacy_route_manual_boundary",
        "non_api_route_manual_boundary",
    }
    assert inventory["routes"]
    for route in inventory["routes"]:
        auth = route["authentication"]
        assert auth["boundary_class"] in allowed, (route["method"], route["endpoint"], auth)
        assert auth["requires_operation_authorization_review"] is True
        if auth["boundary_class"] in {
            "public_health_probe",
            "legacy_handler_bearer",
            "workflow_credential",
            "privacy_reviewer_credential",
            "explicit_public_allowlist",
            "anonymous_session_bootstrap",
            "share_token_bootstrap",
            "share_token_read",
        }:
            assert auth["exception_reason"], (route["method"], route["endpoint"])
        else:
            assert auth["exception_reason"] is None


def test_authentication_exception_classification_is_not_an_operation_permission_grant():
    from scripts.export_registered_routes import (
        _authentication_boundary_class,
        _authentication_exception_reason,
    )

    boundary = _authentication_boundary_class("/api/v1/sessions/anonymous", "POST")
    assert boundary == "anonymous_session_bootstrap"
    assert _authentication_exception_reason(
        "/api/v1/sessions/anonymous", "POST", boundary
    )
    # All classifications require the separate operation-level SCAL review.
    inventory = build_inventory()
    assert all(
        route["authentication"]["requires_operation_authorization_review"] is True
        for route in inventory["routes"]
    )



def test_sensitive_action_candidates_are_emitted_without_claiming_business_authority():
    from scripts.export_registered_routes import _operation_action_candidates

    share = _operation_action_candidates(
        "POST", "/api/v1/handoffs/{handoff_id}/share",
        {"operationId": "shareHandoff", "summary": "Share care handoff"},
    )
    assert {"create_or_command", "share"} <= set(share["candidates"])
    assert share["verified_business_action"] is False
    assert share["manual_handler_review_required"] is True

    binary = _operation_action_candidates(
        "GET", "/api/v1/documents/{document_id}/download",
        {"operationId": "downloadDocument", "summary": "Download document"},
    )
    assert {"read", "binary_content"} <= set(binary["candidates"])
    assert binary["verified_business_action"] is False

    export = _operation_action_candidates(
        "POST", "/api/v1/privacy/requests/{request_id}/fulfil-export",
        {"operationId": "fulfilPrivacyExport", "summary": "Fulfil privacy export"},
    )
    assert {"create_or_command", "export", "review_or_approval", "command_or_transition"} <= set(export["candidates"])


def test_full_runtime_inventory_contains_action_review_for_every_route_method():
    inventory = build_inventory()
    assert inventory["routes"]
    for route in inventory["routes"]:
        review = route["action_review"]
        assert review["candidates"]
        assert review["verified_business_action"] is False
        assert review["manual_handler_review_required"] is True
