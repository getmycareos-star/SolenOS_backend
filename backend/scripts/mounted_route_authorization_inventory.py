#!/usr/bin/env python3
"""Generate a review-required authorization inventory from the mounted FastAPI app.

This is deliberately a discovery aid, not a security proof. It records the
actual mounted routes and their dependency call graph so reviewers can verify
that every route has an explicit, correct authorization boundary.
"""
from __future__ import annotations

import argparse
import inspect
import json
from collections import deque
from typing import Any

from fastapi.routing import APIRoute

from app.main import app, PUBLIC_V1_ENDPOINTS

AUTH_MARKERS = (
    "require_caregiver_permission",
    "require_request_caregiver_permission",
    "_require_session_scope",
    "_require_bound_session_scope",
    "_require_action_scope",
    "_session_scope",
    "_scope",
    "_identity",
    "_session_profile",
    "verify_privacy_reviewer",
)
PUBLIC_MARKERS = (
    "PUBLIC_V1_ENDPOINTS",
    "public",
    "bootstrap",
    "health",
)


def _callable_name(value: Any) -> str:
    module = getattr(value, "__module__", type(value).__module__)
    name = getattr(value, "__qualname__", getattr(value, "__name__", type(value).__name__))
    return f"{module}.{name}"


def _source(value: Any) -> str:
    try:
        return inspect.getsource(value)
    except (OSError, TypeError):
        return ""


def _dependency_graph(route: APIRoute) -> list[dict[str, Any]]:
    queue = deque(route.dependant.dependencies)
    seen: set[int] = set()
    result = []
    while queue:
        dependant = queue.popleft()
        call = dependant.call
        if call is None or id(call) in seen:
            continue
        seen.add(id(call))
        source = _source(call)
        result.append({
            "callable": _callable_name(call),
            "authorization_markers": [marker for marker in AUTH_MARKERS if marker in source],
        })
        queue.extend(dependant.dependencies)
    return result


def build_route_inventory(application=app) -> dict[str, Any]:
    routes = []
    public_allowlist = set(PUBLIC_V1_ENDPOINTS)
    for route in application.routes:
        if not isinstance(route, APIRoute):
            continue
        endpoint_source = _source(route.endpoint)
        dependencies = _dependency_graph(route)
        methods = sorted(method for method in (route.methods or set()) if method not in {"HEAD", "OPTIONS"})
        for method in methods:
            path = route.path
            explicit_public = (path, method) in public_allowlist
            endpoint_markers = [marker for marker in AUTH_MARKERS if marker in endpoint_source]
            dependency_markers = sorted({
                marker
                for dependency in dependencies
                for marker in dependency["authorization_markers"]
            })
            routes.append({
                "method": method,
                "path": path,
                "handler": _callable_name(route.endpoint),
                "endpoint_authorization_markers": endpoint_markers,
                "dependency_graph": dependencies,
                "dependency_authorization_markers": dependency_markers,
                "public_allowlist_match": explicit_public,
                "static_boundary_signal": (
                    "explicit_public_allowlist" if explicit_public
                    else "authorization_signal_detected" if endpoint_markers or dependency_markers
                    else "NO_STATIC_AUTH_SIGNAL_REVIEW_REQUIRED"
                ),
                "review_required": True,
                "review_note": (
                    "Static source markers do not prove correct identity binding, "
                    "resource ownership, permission semantics, or indirect disclosure safety."
                ),
            })
    routes.sort(key=lambda row: (row["path"], row["method"], row["handler"]))
    return {
        "schema_version": "solenos-mounted-route-authorization-inventory-v1",
        "application": getattr(application, "title", "FastAPI application"),
        "route_count": len(routes),
        "routes_without_static_authorization_signal": sum(
            row["static_boundary_signal"] == "NO_STATIC_AUTH_SIGNAL_REVIEW_REQUIRED"
            for row in routes
        ),
        "public_allowlist_route_count": sum(row["public_allowlist_match"] for row in routes),
        "all_routes_require_human_review": True,
        "routes": routes,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", help="Write JSON to this path instead of stdout.")
    args = parser.parse_args()
    rendered = json.dumps(build_route_inventory(), indent=2, sort_keys=True) + "\n"
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(rendered)
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
