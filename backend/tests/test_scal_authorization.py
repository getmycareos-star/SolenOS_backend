from types import SimpleNamespace
import pytest
from fastapi import HTTPException
from app.services.scal_authorization import SCAL_PERMISSION_CATALOG, evaluate_caregiver_grant
from app.services.caregiver_permissions import CAREGIVER_PERMISSION_KEYS, caregiver_has_permission, require_caregiver_permission

def grant(**kw):
    data = dict(status="active", revoked_at=None, access_scope="full_record", role="family", can_manage_members=False, permissions=["view_lcr", "view_documents"])
    data.update(kw)
    return SimpleNamespace(**data)

def test_closed_catalog_denies_unknown_permission():
    assert "view_lcr" in SCAL_PERMISSION_CATALOG
    assert not evaluate_caregiver_grant(grant(), "admin_everything").allowed

@pytest.mark.parametrize("g", [None, grant(status="revoked"), grant(revoked_at=object()), grant(access_scope="unknown"), grant(permissions=None), grant(permissions={"view_lcr": True}), grant(permissions=[None])])
def test_invalid_membership_or_grant_fails_closed(g):
    assert not evaluate_caregiver_grant(g, "view_lcr").allowed

def test_postgres_transaction_identity_is_reapplied_after_each_transaction():
    from app.core.database import _set_session_rls_identity

    class _Dialect:
        name = "postgresql"

    class _Result:
        def first(self):
            return ("live",)

    class _Connection:
        dialect = _Dialect()
        statements = []

        def execute(self, statement, params):
            self.statements.append((str(statement), params))
            return _Result()

    class _Session:
        info = {
            "scal_person_id": "person-bound-to-session",
            "scal_caregiver_id": "caregiver-bound-to-session",
            "scal_session_id": "session-bound-to-session",
            "scal_request_bound": True,
        }

    connection = _Connection()
    _set_session_rls_identity(_Session(), None, connection)
    assert len(connection.statements) == 3
    grant_sql, grant_params = connection.statements[0]
    session_sql, session_params = connection.statements[1]
    identity_sql, identity_params = connection.statements[2]
    assert "FROM caregiver_access_grants" in grant_sql
    assert "FOR SHARE" in grant_sql
    assert grant_params == {
        "person_id": "person-bound-to-session",
        "caregiver_id": "caregiver-bound-to-session",
    }
    assert "FROM anonymous_sessions" in session_sql
    assert "FOR SHARE" in session_sql
    assert session_params == {
        "session_id": "session-bound-to-session",
        "person_id": "person-bound-to-session",
        "caregiver_id": "caregiver-bound-to-session",
    }
    assert "set_config('app.current_person_id'" in identity_sql
    assert "set_config('app.current_caregiver_id'" in identity_sql
    assert "set_config('app.current_session_id'" in identity_sql
    assert identity_params == {
        "person_id": "person-bound-to-session",
        "caregiver_id": "caregiver-bound-to-session",
        "session_id": "session-bound-to-session",
    }


def test_request_bound_database_session_cannot_switch_person_scope(monkeypatch):
    import app.services.caregiver_permissions as mod
    captured = {}
    monkeypatch.setattr(mod, "persist_policy_decision", lambda db, **kw: captured.update(kw))

    class DB:
        info = {
            "scal_person_id": "person-session-bound",
            "scal_caregiver_id": "caregiver-session-bound",
            "scal_request_bound": True,
        }
        def query(self, model):
            raise AssertionError("A mismatched scope must be denied before membership lookup")

    with pytest.raises(HTTPException) as exc:
        require_caregiver_permission(DB(), "different-person", "caregiver-session-bound", "view_lcr")
    assert exc.value.status_code == 403
    assert captured["reason_code"] == "request_scope_mismatch"


def test_default_family_permissions_include_explicit_record_correction():
    from app.services.caregiver_permissions import DEFAULT_FAMILY_PERMISSIONS
    from app.models.caregiver_access import CaregiverAccessGrant

    assert "correct_records" in DEFAULT_FAMILY_PERMISSIONS
    orm_default = CaregiverAccessGrant.__table__.c.permissions.default.arg()
    assert "correct_records" in orm_default


def test_documents_only_is_hard_scope_ceiling():
    g = grant(access_scope="documents_only", permissions=["view_documents", "view_lcr"])
    assert evaluate_caregiver_grant(g, "view_documents").allowed
    assert not evaluate_caregiver_grant(g, "view_lcr").allowed
    assert not evaluate_caregiver_grant(g, "manage_handoffs").allowed

def test_relationship_and_member_flag_do_not_grant_family_permissions():
    g = grant(role="family", can_manage_members=True, permissions=["view_documents"])
    assert caregiver_has_permission(g, "view_documents")
    assert not caregiver_has_permission(g, "view_lcr")

def test_primary_membership_admin_does_not_receive_implicit_care_data_permissions():
    primary_admin = grant(role="primary", can_manage_members=True, permissions=[])
    assert evaluate_caregiver_grant(primary_admin, "manage_members").allowed
    assert not evaluate_caregiver_grant(primary_admin, "view_lcr").allowed
    assert not evaluate_caregiver_grant(primary_admin, "view_documents").allowed

    explicitly_granted_primary = grant(
        role="primary", can_manage_members=True, permissions=["view_lcr"]
    )
    assert evaluate_caregiver_grant(explicitly_granted_primary, "view_lcr").allowed
    assert not evaluate_caregiver_grant(explicitly_granted_primary, "view_documents").allowed

    family_with_admin_flag = grant(
        role="family", can_manage_members=True, permissions=["view_lcr"]
    )
    assert not evaluate_caregiver_grant(family_with_admin_flag, "manage_members").allowed

def test_denied_operation_is_generic_and_audited(monkeypatch):
    import app.services.caregiver_permissions as mod
    captured = {}
    monkeypatch.setattr(mod, "persist_policy_decision", lambda db, **kw: captured.update(kw))
    class Query:
        def filter(self, *args): return self
        def populate_existing(self): return self
        def with_for_update(self, **kwargs): return self
        def first(self): return grant(permissions=["view_documents"])
    class DB:
        def query(self, model): return Query()
    with pytest.raises(HTTPException) as exc:
        require_caregiver_permission(DB(), "person-1", "caregiver-1", "view_lcr")
    assert exc.value.status_code == 403
    assert exc.value.detail == "This caregiver is not authorized to perform this operation."
    assert captured["decision"] == "deny"
    assert captured["reason_code"] == "permission_not_granted"

def test_allowed_operation_is_audited(monkeypatch):
    import app.services.caregiver_permissions as mod
    captured = {}
    monkeypatch.setattr(mod, "persist_policy_decision", lambda db, **kw: captured.update(kw))
    class Query:
        def filter(self, *args): return self
        def populate_existing(self): return self
        def with_for_update(self, **kwargs): return self
        def first(self): return grant()
    class DB:
        def query(self, model): return Query()
    result = require_caregiver_permission(DB(), "person-1", "caregiver-1", "view_lcr")
    assert result is not None
    assert captured["decision"] == "allow"
    assert captured["reason_code"] == "explicit_permission_grant"

def test_membership_administration_is_not_delegable_as_a_member_permission():
    assert "manage_members" not in CAREGIVER_PERMISSION_KEYS


def test_membership_administration_is_not_a_generic_primary_permission():
    primary = grant(role="primary", can_manage_members=True, permissions=[])
    family = grant(role="family", can_manage_members=True, permissions=[])
    documents = grant(role="primary", can_manage_members=True, access_scope="documents_only", permissions=[])
    assert evaluate_caregiver_grant(primary, "manage_members").allowed
    assert not evaluate_caregiver_grant(family, "manage_members").allowed
    assert not evaluate_caregiver_grant(documents, "manage_members").allowed


def test_allowed_operation_fails_closed_when_decision_audit_is_unavailable(monkeypatch):
    import app.services.caregiver_permissions as mod
    from app.services.scal_authorization import SCALAuditUnavailable

    class Query:
        def filter(self, *args): return self
        def populate_existing(self): return self
        def with_for_update(self, **kwargs): return self
        def first(self): return grant()

    class DB:
        def query(self, model): return Query()

    def unavailable(*args, **kwargs):
        raise SCALAuditUnavailable("audit database unavailable")

    monkeypatch.setattr(mod, "persist_policy_decision", unavailable)
    with pytest.raises(HTTPException) as exc:
        require_caregiver_permission(DB(), "person-1", "caregiver-1", "view_lcr")
    assert exc.value.status_code == 503
    assert "temporarily unavailable" in exc.value.detail


def test_denial_remains_denied_when_decision_audit_is_unavailable(monkeypatch):
    import app.services.caregiver_permissions as mod
    from app.services.scal_authorization import SCALAuditUnavailable

    class Query:
        def filter(self, *args): return self
        def populate_existing(self): return self
        def with_for_update(self, **kwargs): return self
        def first(self): return grant(permissions=["view_documents"])

    class DB:
        def query(self, model): return Query()

    def unavailable(*args, **kwargs):
        raise SCALAuditUnavailable("audit database unavailable")

    monkeypatch.setattr(mod, "persist_policy_decision", unavailable)
    with pytest.raises(HTTPException) as exc:
        require_caregiver_permission(DB(), "person-1", "caregiver-1", "view_lcr")
    assert exc.value.status_code == 403


def test_own_privacy_request_permission_is_independent_of_record_scope():
    documents_only = grant(
        role="family",
        access_scope="documents_only",
        can_manage_members=False,
        permissions=[],
    )
    assert evaluate_caregiver_grant(documents_only, "manage_own_privacy_requests").allowed
    assert not evaluate_caregiver_grant(documents_only, "view_lcr").allowed
    assert not evaluate_caregiver_grant(documents_only, "correct_records").allowed


def test_postgresql_transaction_identity_context_uses_transaction_local_settings():
    import app.services.caregiver_permissions as mod

    class Dialect:
        name = "postgresql"

    class Bind:
        dialect = Dialect()

    class DB:
        def __init__(self):
            self.statements = []
        def get_bind(self):
            return Bind()
        def execute(self, statement, params):
            self.statements.append((str(statement), params))

    db = DB()
    mod._set_transaction_identity(db, "person-1", "caregiver-1")
    assert len(db.statements) == 1
    statement, params = db.statements[0]
    assert "set_config('app.current_person_id'" in statement
    assert "set_config('app.current_caregiver_id'" in statement
    assert params == {"person_id": "person-1", "caregiver_id": "caregiver-1"}
    assert statement.count("true") == 2


def test_background_session_cannot_switch_care_space_after_establishing_scoped_identity(monkeypatch):
    import app.services.caregiver_permissions as mod
    captured = {}
    monkeypatch.setattr(mod, "persist_policy_decision", lambda db, **kw: captured.update(kw))

    class DB:
        info = {
            "scal_person_id": "worker-person-one",
            "scal_caregiver_id": "worker-caregiver-one",
        }
        def query(self, model):
            raise AssertionError("A worker session must not switch care spaces")

    with pytest.raises(HTTPException) as exc:
        require_caregiver_permission(
            DB(), "worker-person-two", "worker-caregiver-two", "view_lcr"
        )
    assert exc.value.status_code == 403
    assert captured["decision"] == "deny"
    assert captured["person_id"] == "worker-person-one"
    assert captured["caregiver_id"] == "worker-caregiver-one"
    assert captured["reason_code"] == "request_scope_mismatch"


def test_postgres_request_binder_binds_live_bearer_before_active_grant_check(monkeypatch):
    from types import SimpleNamespace
    import app.core.database as database

    class Dialect:
        name = "postgresql"

    class Bind:
        dialect = Dialect()

    class Query:
        def __init__(self, result):
            self.result = result
        def filter(self, *criteria):
            self.criteria = criteria
            return self
        def with_for_update(self, **kwargs):
            self.lock_options = kwargs
            return self
        def first(self):
            return self.result

    person_id = "request-bound-person"
    caregiver_id = "request-bound-caregiver"
    session_row = SimpleNamespace(id="request-bound-session", person_id=person_id, caregiver_id=caregiver_id)
    grant_row = SimpleNamespace(id="active-grant")

    class DB:
        def __init__(self, session_result, grant_result):
            self.info = {}
            self.session_result = session_result
            self.grant_result = grant_result
            self.queries = []
            self.statements = []
        def get_bind(self):
            return Bind()
        def query(self, model):
            self.queries.append(model)
            result = self.session_result if len(self.queries) == 1 else self.grant_result
            return Query(result)
        def execute(self, statement, params):
            self.statements.append((str(statement), params))

    request = SimpleNamespace(headers={"authorization": "Bearer opaque-token"})
    db = DB(session_row, grant_row)
    database._bind_request_rls_identity(db, request)

    assert db.info == {
        "scal_person_id": person_id,
        "scal_caregiver_id": caregiver_id,
        "scal_session_id": "request-bound-session",
        "scal_request_bound": True,
    }
    assert len(db.queries) == 2
    assert len(db.statements) == 2
    lookup_sql, lookup_params = db.statements[0]
    assert "set_config('app.current_session_token_hash'" in lookup_sql
    assert lookup_params == {
        "token_hash": __import__("hashlib").sha256(b"opaque-token").hexdigest()
    }
    identity_sql, identity_params = db.statements[1]
    assert "set_config('app.current_person_id'" in identity_sql
    assert "set_config('app.current_caregiver_id'" in identity_sql
    assert "set_config('app.current_session_id'" in identity_sql
    assert "set_config('app.current_session_token_hash', '', true)" in identity_sql
    assert identity_params == {
        "person_id": person_id,
        "caregiver_id": caregiver_id,
        "session_id": "request-bound-session",
    }

    # Even if the grant has been revoked, the DB session remains bound to the
    # resolved person/caregiver so downstream helpers cannot switch care spaces.
    revoked = DB(session_row, None)
    database._bind_request_rls_identity(revoked, request)
    assert revoked.info == {
        "scal_request_bound": True,
    }
    assert len(revoked.statements) == 2


def test_lcr_retrieval_cannot_switch_established_request_identity():
    from app.services.lcr_context import build_lcr_context

    class DB:
        info = {
            "scal_request_bound": True,
            "scal_person_id": "person-bound",
            "scal_caregiver_id": "caregiver-bound",
        }
        def get_bind(self):
            raise AssertionError("Scope mismatch must fail before retrieval touches the database")

    with pytest.raises(PermissionError, match="SCAL LCR retrieval scope"):
        build_lcr_context(
            DB(), "different-person", caregiver_id="caregiver-bound"
        )


def test_lcr_retrieval_requires_caregiver_scope_when_database_session_is_pinned():
    from app.services.lcr_context import build_lcr_context

    class DB:
        info = {
            "scal_person_id": "person-bound",
            "scal_caregiver_id": "caregiver-bound",
        }
        def get_bind(self):
            raise AssertionError("Missing caregiver scope must fail before retrieval")

    with pytest.raises(PermissionError, match="SCAL LCR retrieval scope"):
        build_lcr_context(DB(), "person-bound")


def test_rls_identity_listener_covers_independent_sessionmaker_factories():
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from app.core.database import _set_session_rls_identity

    # Every default or independently constructed sessionmaker uses the same
    # Session class. A listener attached only to SessionLocal leaves custom
    # request/worker factories unscoped after their first transaction.
    assert event.contains(Session, "after_begin", _set_session_rls_identity)



def test_postgres_request_binder_uses_only_middleware_validated_upload_capability_scope():
    import app.core.database as database
    from types import SimpleNamespace

    class Dialect:
        name = "postgresql"

    class Bind:
        dialect = Dialect()

    class Query:
        def filter(self, *criteria):
            return self
        def with_for_update(self, **kwargs):
            return self
        def first(self):
            return SimpleNamespace(id="upload-session-or-grant")

    class DB:
        def __init__(self):
            self.info = {}
            self.statements = []
        def get_bind(self):
            return Bind()
        def query(self, model):
            return Query()
        def execute(self, statement, params):
            self.statements.append((str(statement), params))

    request = SimpleNamespace(
        headers={"authorization": "Bearer one-use-upload-capability"},
        state=SimpleNamespace(
            authentication_source="upload_capability",
            scoped_person_id="upload-person",
            scoped_caregiver_id="upload-caregiver",
            anonymous_session_id="upload-parent-session",
        ),
    )
    db = DB()
    database._bind_request_rls_identity(db, request)

    assert db.info == {
        "scal_person_id": "upload-person",
        "scal_caregiver_id": "upload-caregiver",
        "scal_session_id": "upload-parent-session",
        "scal_request_bound": True,
    }
    assert len(db.statements) == 1
    statement, params = db.statements[0]
    assert "set_config('app.current_person_id'" in statement
    assert "set_config('app.current_caregiver_id'" in statement
    assert "set_config('app.current_session_id'" in statement
    assert params == {
        "person_id": "upload-person",
        "caregiver_id": "upload-caregiver",
        "session_id": "upload-parent-session",
    }
