from types import SimpleNamespace

from sqlalchemy import create_engine

from app import main


def _request_with_cached_schema(value):
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(orm_schema_differences=value)
        )
    )


def test_postgres_readiness_reuses_startup_schema_verification(monkeypatch):
    calls = []

    def verify(bind):
        calls.append(bind)
        return ["unexpected schema drift"]

    monkeypatch.setattr(main, "database_schema_differences", verify)
    request = _request_with_cached_schema([])
    bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    assert main._get_orm_schema_differences(request, bind) == []
    assert main._get_orm_schema_differences(request, bind) == []
    assert calls == []


def test_postgres_readiness_retries_and_caches_deferred_schema_verification(monkeypatch):
    calls = []

    def verify(bind):
        calls.append(bind)
        return []

    monkeypatch.setattr(main, "database_schema_differences", verify)
    request = _request_with_cached_schema(None)
    bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    assert main._get_orm_schema_differences(request, bind) == []
    assert main._get_orm_schema_differences(request, bind) == []
    assert len(calls) == 1
    assert request.app.state.orm_schema_differences == []


def test_non_postgres_readiness_keeps_direct_schema_verification(monkeypatch):
    calls = []

    def verify(bind):
        calls.append(bind)
        return []

    monkeypatch.setattr(main, "database_schema_differences", verify)
    request = _request_with_cached_schema(["must not be used"])
    bind = create_engine("sqlite:///:memory:")

    try:
        assert main._get_orm_schema_differences(request, bind) == []
        assert main._get_orm_schema_differences(request, bind) == []
        assert len(calls) == 2
    finally:
        bind.dispose()
