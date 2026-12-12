from app.core.database import _bounded_database_pool_timeout_seconds


def test_database_pool_checkout_timeout_defaults_below_http_request_budget(monkeypatch):
    monkeypatch.delenv("DATABASE_POOL_TIMEOUT", raising=False)
    assert _bounded_database_pool_timeout_seconds(None) == 8


def test_database_pool_checkout_timeout_is_clamped_to_safe_bounds():
    assert _bounded_database_pool_timeout_seconds("0") == 1
    assert _bounded_database_pool_timeout_seconds("4") == 4
    assert _bounded_database_pool_timeout_seconds("30") == 10


def test_database_pool_checkout_timeout_uses_safe_default_for_invalid_configuration():
    assert _bounded_database_pool_timeout_seconds("not-a-number") == 8
