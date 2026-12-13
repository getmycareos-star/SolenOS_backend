"""Readiness must fail closed when PostgreSQL has stale Alembic heads."""

from starlette.requests import Request
from fastapi import HTTPException
import pytest

from app import main as main_module


class _Result:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def all(self):
        return list(self._rows)


class _Bind:
    class _Dialect:
        name = "postgresql"

    dialect = _Dialect()


class _Database:
    def __init__(self, applied_heads):
        self.applied_heads = applied_heads
        self.executed = []

    def get_bind(self):
        return _Bind()

    def execute(self, statement):
        sql = str(statement).lower()
        self.executed.append(sql)
        if "select version_num from alembic_version" in sql:
            return _Result((head,) for head in self.applied_heads)
        return _Result()


def test_readiness_blocks_database_when_applied_migration_head_is_stale(monkeypatch):
    expected_heads = {"current-repository-head"}
    db = _Database({"older-database-head"})
    request = Request({
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/ready",
        "raw_path": b"/ready",
        "query_string": b"",
        "headers": [],
        "client": ("test", 1234),
        "server": ("test", 80),
        "app": main_module.app,
    })
    monkeypatch.setattr(main_module, "_get_database_table_names", lambda request, bind: set(main_module.Base.metadata.tables))
    monkeypatch.setattr(main_module, "_get_orm_schema_differences", lambda request, bind: [])
    monkeypatch.setattr(main_module, "_expected_alembic_heads", lambda: expected_heads)

    with pytest.raises(HTTPException) as raised:
        main_module.readiness_check(request, db)

    assert raised.value.status_code == 503
    assert raised.value.detail == "Database migrations are not current"
    assert any("select version_num from alembic_version" in sql for sql in db.executed)
