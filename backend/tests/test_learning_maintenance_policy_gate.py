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



def test_aggregation_can_be_enabled_without_retention_policy_signoff(monkeypatch):
    monkeypatch.delenv("SOLENOS_LEARNING_RETENTION_POLICY_APPROVED", raising=False)
    monkeypatch.delenv("SOLENOS_LEARNING_MAINTENANCE_ENABLED", raising=False)
    monkeypatch.setenv("SOLENOS_LEARNING_AGGREGATION_ENABLED", "true")
    monkeypatch.setattr(maintenance, "_database_at_repository_migration_heads", lambda: True)
    assert maintenance.aggregation_enabled() is True
    assert maintenance.aggregation_runtime_ready() is True
    assert maintenance.maintenance_runtime_ready() is False


def test_aggregation_requires_explicit_opt_in_and_current_migration_heads(monkeypatch):
    monkeypatch.setenv("SOLENOS_LEARNING_AGGREGATION_ENABLED", "false")
    monkeypatch.setattr(maintenance, "_database_at_repository_migration_heads", lambda: True)
    assert maintenance.aggregation_runtime_ready() is False
    monkeypatch.setenv("SOLENOS_LEARNING_AGGREGATION_ENABLED", "true")
    monkeypatch.setattr(maintenance, "_database_at_repository_migration_heads", lambda: False)
    assert maintenance.aggregation_runtime_ready() is False



def test_scheduled_maintenance_requires_exact_database_name_confirmation(monkeypatch):
    monkeypatch.delenv("SOLENOS_LEARNING_MAINTENANCE_DATABASE_NAME", raising=False)
    monkeypatch.setattr(maintenance, "_current_database_name", lambda: "solenos_test")
    assert maintenance.maintenance_database_name_confirmation() == (False, "solenos_test", None)
    monkeypatch.setenv("SOLENOS_LEARNING_MAINTENANCE_DATABASE_NAME", "solenos_test")
    assert maintenance.maintenance_database_name_confirmation() == (True, "solenos_test", "solenos_test")
    monkeypatch.setenv("SOLENOS_LEARNING_MAINTENANCE_DATABASE_NAME", "solenos_production")
    assert maintenance.maintenance_database_name_confirmation() == (False, "solenos_test", "solenos_production")
