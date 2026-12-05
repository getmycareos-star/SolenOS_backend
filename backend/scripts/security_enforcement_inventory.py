#!/usr/bin/env python3
"""Generate a conservative inventory of mounted FastAPI routes and security evidence.

This tool is a coverage detector, not a security certifier. A detected helper
call does not prove that every object query or indirect data path is protected.
"""
from __future__ import annotations

import argparse
import ast
import inspect
import json
import re
import sys
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

AUTH_HELPERS = {
    "require_caregiver_permission",
    "require_request_caregiver_permission",
    "_session_scope",
    "require_current_caregiver",
    "require_authenticated_caregiver",
    "authorize_resource_access",
    "_scope",
    "_caregiver_preferences_scope",
    "_privacy_reviewer",
    "_privacy_deletion_reviewer",
    "_require_causal_permission",
    "_require_uncertainty_permission",
    "_require_change_permission",
    "_require_safety_permission",
    "_require_action_scope",
    "_identity",
    "_session_profile",
    "_assert_person_scope",
    "_resolve_scoped_session",
}
SCOPE_MARKERS = {
    "scoped_person_id",
    "scoped_caregiver_id",
    "person_id",
    "caregiver_id",
    "caregiver_access_grant_id",
}
PUBLIC_ROUTE_SET = {
    ("/api/v1/assistant/status", "GET"),
    ("/api/v1/assistant/installation", "GET"),
    ("/api/v1/assistant/readiness", "GET"),
    ("/api/v1/assistant/evaluate-production", "POST"),
    ("/api/v1/time/now", "GET"),
    ("/api/v1/time/ago", "POST"),
    ("/api/v1/time/until", "POST"),
    ("/api/v1/accounts/login", "POST"),
    ("/api/v1/caregiver-access/invitations/accept", "POST"),
    ("/api/v1/accounts/recover", "POST"),
    ("/api/v1/identity/recovery-requests", "POST"),
    ("/api/v1/sessions/anonymous", "POST"),
}
REVIEWER_ROUTE_PATTERNS = (
    re.compile(r"^/api/v1/privacy/requests/reviewer/pending$"),
    re.compile(r"^/api/v1/privacy/requests/[^/]+/(?:review|fulfil-export|fulfil-correction|fulfil-deletion)$"),
)


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _source_evidence(endpoint: Any) -> tuple[list[str], list[str]]:
    """Return statically detected helper calls and scope markers for one endpoint."""
    try:
        # inspect.getsource resolves the actual function object by code location.
        # Parsing the entire module and selecting by name can silently inspect a
        # different handler when modules contain repeated function names.
        source = inspect.getsource(endpoint)
        tree = ast.parse(source)
    except (OSError, SyntaxError, TypeError, IndentationError):
        return [], []

    target = next(
        (
            node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ),
        None,
    )
    if target is None:
        return [], []

    calls: set[str] = set()
    names: set[str] = set()
    for node in ast.walk(target):
        if isinstance(node, ast.Call):
            name = _call_name(node)
            if name:
                calls.add(name)
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    return sorted(calls & AUTH_HELPERS), sorted(names & SCOPE_MARKERS)


def _dependency_authorization_evidence(dependant: Any) -> list[str]:
    """Inspect nested FastAPI dependencies, not just the route's own source."""
    helpers: set[str] = set()
    seen: set[int] = set()

    def visit(item: Any) -> None:
        if item is None or id(item) in seen:
            return
        seen.add(id(item))
        call = getattr(item, "call", None)
        if call is not None:
            detected, _scope = _source_evidence(call)
            helpers.update(detected)
        for child in getattr(item, "dependencies", []) or []:
            visit(child)

    visit(dependant)
    return sorted(helpers)


def _dependency_names(dependant: Any) -> list[str]:
    names: set[str] = set()
    seen: set[int] = set()

    def visit(item: Any) -> None:
        if item is None or id(item) in seen:
            return
        seen.add(id(item))
        call = getattr(item, "call", None)
        if call is not None:
            names.add(getattr(call, "__name__", call.__class__.__name__))
        for child in getattr(item, "dependencies", []) or []:
            visit(child)

    visit(dependant)
    return sorted(names)


def _classify(path: str, method: str, evidence: list[str]) -> str:
    if (path, method) in PUBLIC_ROUTE_SET:
        return "explicit_public_allowlist_review_required"
    if any(pattern.fullmatch(path) for pattern in REVIEWER_ROUTE_PATTERNS):
        return "separate_reviewer_credential_review_required"
    if path.startswith("/api/v1/"):
        return (
            "route_level_authorization_detected_scope_review_required"
            if evidence else "session_perimeter_only_route_review_required"
        )
    return "non_v1_route_manual_security_review_required"


def build_inventory(app: Any) -> dict[str, Any]:
    routes: list[dict[str, Any]] = []
    for route in getattr(app, "routes", []):
        path = getattr(route, "path", None)
        methods = sorted(getattr(route, "methods", None) or [])
        endpoint = getattr(route, "endpoint", None)
        if not path or not methods or endpoint is None:
            continue
        helper_calls, scope_markers = _source_evidence(endpoint)
        dependency = getattr(route, "dependant", None)
        dependency_names = _dependency_names(dependency)
        dependency_auth = sorted(
            set(dependency_names) & AUTH_HELPERS
            | set(_dependency_authorization_evidence(dependency))
        )
        evidence = sorted(set(helper_calls + dependency_auth))
        for method in methods:
            if method in {"HEAD", "OPTIONS"}:
                continue
            routes.append({
                "method": method,
                "path": path,
                "module": getattr(endpoint, "__module__", "unknown"),
                "handler": getattr(endpoint, "__name__", "unknown"),
                "authorization_helpers_detected": evidence,
                "scope_markers_detected": scope_markers,
                "dependency_chain": dependency_names,
                "classification": _classify(path, method, evidence),
                "verified_secure": False,
                "review_required": True,
            })
    routes.sort(key=lambda item: (item["path"], item["method"], item["module"], item["handler"]))
    counts: dict[str, int] = {}
    for item in routes:
        key = item["classification"]
        counts[key] = counts.get(key, 0) + 1
    return {
        "schema_version": "solenos-security-route-inventory-v1",
        "purpose": "Coverage discovery only; this output is not a security certification.",
        "route_count": len(routes),
        "classification_counts": dict(sorted(counts.items())),
        "routes": routes,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Write JSON to this path instead of stdout")
    args = parser.parse_args()
    from app.main import app

    report = build_inventory(app)
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
