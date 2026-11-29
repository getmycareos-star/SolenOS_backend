from types import SimpleNamespace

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
    bind = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    assert main._get_orm_schema_differences(request, bind) == []
    assert main._get_orm_schema_differences(request, bind) == []
    assert len(calls) == 2



def test_postgres_readiness_reuses_startup_table_inventory(monkeypatch):
    calls = []

    class Inspector:
        def get_table_names(self):
            calls.append("reflected")
            return ["care_events", "audit_log_events"]

    monkeypatch.setattr(main, "inspect", lambda bind: Inspector())
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(
            database_table_names=frozenset({"care_events", "audit_log_events"})
        ))
    )
    bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    assert main._get_database_table_names(request, bind) == {
        "care_events", "audit_log_events"
    }
    assert main._get_database_table_names(request, bind) == {
        "care_events", "audit_log_events"
    }
    assert calls == []


def test_postgres_readiness_reflects_and_caches_table_inventory_when_startup_deferred(monkeypatch):
    calls = []

    class Inspector:
        def get_table_names(self):
            calls.append("reflected")
            return ["care_events"]

    monkeypatch.setattr(main, "inspect", lambda bind: Inspector())
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(database_table_names=None))
    )
    bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    assert main._get_database_table_names(request, bind) == {"care_events"}
    assert main._get_database_table_names(request, bind) == {"care_events"}
    assert calls == ["reflected"]
    assert request.app.state.database_table_names == frozenset({"care_events"})


def test_non_postgres_readiness_keeps_direct_table_reflection(monkeypatch):
    calls = []

    class Inspector:
        def get_table_names(self):
            calls.append("reflected")
            return ["local_table"]

    monkeypatch.setattr(main, "inspect", lambda bind: Inspector())
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(database_table_names=frozenset()))
    )
    bind = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    assert main._get_database_table_names(request, bind) == {"local_table"}
    assert main._get_database_table_names(request, bind) == {"local_table"}
    assert calls == ["reflected", "reflected"]
