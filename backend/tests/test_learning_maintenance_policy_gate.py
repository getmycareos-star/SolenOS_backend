from app.services import learning_maintenance as maintenance


def _approved(monkeypatch):
    monkeypatch.setenv("SOLENOS_LEARNING_RETENTION_POLICY_APPROVED", "true")
    monkeypatch.setenv("SOLENOS_LEARNING_RETENTION_POLICY_APPROVED_BY", "privacy-review-owner")
    monkeypatch.setenv("SOLENOS_LEARNING_RETENTION_POLICY_APPROVED_AT", "2026-12-08T12:00:00+00:00")
    monkeypatch.setenv("SOLENOS_LEARNING_RETENTION_POLICY_VERSION", "pilot-retention-v1")


def test_maintenance_is_disabled_by_default(monkeypatch):
    for key in (
        "SOLENOS_LEARNING_MAINTENANCE_ENABLED",
        "SOLENOS_LEARNING_RETENTION_POLICY_APPROVED",
        "SOLENOS_LEARNING_RETENTION_POLICY_APPROVED_BY",
        "SOLENOS_LEARNING_RETENTION_POLICY_APPROVED_AT",
        "SOLENOS_LEARNING_RETENTION_POLICY_VERSION",
    ):
        monkeypatch.delenv(key, raising=False)
    assert maintenance.maintenance_enabled() is False


def test_maintenance_requires_both_explicit_enablement_and_policy_signoff(monkeypatch):
    _approved(monkeypatch)
    monkeypatch.setenv("SOLENOS_LEARNING_MAINTENANCE_ENABLED", "false")
    assert maintenance.maintenance_enabled() is False
    monkeypatch.setenv("SOLENOS_LEARNING_MAINTENANCE_ENABLED", "true")
    assert maintenance.maintenance_enabled() is True


def test_policy_signoff_requires_actor_version_and_timezone_aware_timestamp(monkeypatch):
    _approved(monkeypatch)
    assert maintenance.retention_policy_approval() == (True, "approved")
    monkeypatch.setenv("SOLENOS_LEARNING_RETENTION_POLICY_APPROVED_BY", "")
    assert maintenance.retention_policy_approval() == (False, "retention_policy_approver_missing")
    _approved(monkeypatch)
    monkeypatch.setenv("SOLENOS_LEARNING_RETENTION_POLICY_APPROVED_AT", "2026-12-08T12:00:00")
    assert maintenance.retention_policy_approval() == (False, "retention_policy_approval_timezone_required")
    _approved(monkeypatch)
    monkeypatch.setenv("SOLENOS_LEARNING_RETENTION_POLICY_APPROVED_AT", "2099-12-08T12:00:00+00:00")
    assert maintenance.retention_policy_approval() == (False, "retention_policy_approval_timestamp_in_future")
