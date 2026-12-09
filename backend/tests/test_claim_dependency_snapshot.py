from app.services.claim_dependency_snapshot import dependency_snapshot_covers_source


def test_dependency_snapshot_currentness_requires_complete_exact_source_version():
    snapshot = {
        "schema_version": "claim-dependency-snapshot.v1",
        "complete": True,
        "dependencies": [{
            "claim_id": "source-1",
            "revision_number": 7,
            "assertion_status": "accepted",
        }],
    }
    assert dependency_snapshot_covers_source(snapshot, "source-1", 7, "accepted") is True
    assert dependency_snapshot_covers_source(snapshot, "source-1", 8, "accepted") is False
    assert dependency_snapshot_covers_source(snapshot, "source-1", 7, "superseded") is False
    assert dependency_snapshot_covers_source(snapshot, "missing-source", 7, "accepted") is False
    assert dependency_snapshot_covers_source({**snapshot, "complete": False}, "source-1", 7, "accepted") is False
    assert dependency_snapshot_covers_source({}, "source-1", 7, "accepted") is False
    assert dependency_snapshot_covers_source(
        {**snapshot, "dependencies": [{"claim_id": "source-1", "revision_number": "invalid"}]},
        "source-1", 7, "accepted",
    ) is False
