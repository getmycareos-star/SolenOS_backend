from scripts.mounted_route_authorization_inventory import build_route_inventory


def test_mounted_route_inventory_covers_actual_application_and_requires_review():
    report = build_route_inventory()
    assert report["route_count"] > 0
    assert report["all_routes_require_human_review"] is True
    assert all(row["review_required"] is True for row in report["routes"])
    assert all(row["method"] and row["path"] and row["handler"] for row in report["routes"])
    keys = [(row["method"], row["path"], row["handler"]) for row in report["routes"]]
    assert len(keys) == len(set(keys))


def test_mounted_route_inventory_does_not_treat_static_markers_as_security_proof():
    report = build_route_inventory()
    assert all(
        "Static source markers do not prove" in row["review_note"]
        for row in report["routes"]
    )
